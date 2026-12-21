"""Sign in with the MyDash account; the platform answers with this home's connection token."""
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.instance_id import async_get as async_get_instance_id
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .identity import CONF_HOME_PRIVATE_KEY, async_home_identity
from .const import CONF_GOOGLE_PIN, CONF_HOME_ID, CONF_REMOTE_ACCESS, CONF_TOKEN, DOMAIN, PANEL_PATH, PLATFORM_URL

LOGIN_SCHEMA = vol.Schema({vol.Required(CONF_EMAIL): str, vol.Required(CONF_PASSWORD): str})
LOGIN_ERRORS = {401: "invalid_auth", 429: "too_many_attempts", 409: "instance_mismatch"}


class LoginFailed(Exception):
    """The platform refused the login; the reason is a translation key for the form."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MyDashConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a home by signing in; reauth signs in again for the same home."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=LOGIN_SCHEMA)
        email = user_input[CONF_EMAIL].strip().lower()
        # Only a verified account matches; legacy titles are editable.
        if any(str(entry.data.get(CONF_EMAIL, "")).strip().lower() == email
               for entry in self._async_current_entries()):
            return self.async_abort(reason="already_configured")
        try:
            login = await self._login(user_input)
        except LoginFailed as failure:
            return self.async_show_form(step_id="user", data_schema=LOGIN_SCHEMA, errors={"base": failure.reason})
        await self.async_set_unique_id(login[CONF_HOME_ID])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=user_input[CONF_EMAIL].strip().lower(), data=login)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm", data_schema=LOGIN_SCHEMA)
        try:
            login = await self._login(user_input)
        except LoginFailed as failure:
            return self.async_show_form(step_id="reauth_confirm", data_schema=LOGIN_SCHEMA, errors={"base": failure.reason})
        await self.async_set_unique_id(login[CONF_HOME_ID])
        # Signing in to another account would silently move this Home Assistant to another home.
        self._abort_if_unique_id_mismatch(reason="wrong_account")
        return self.async_update_reload_and_abort(self._get_reauth_entry(), data=login)

    async def _login(self, user_input: dict[str, Any]) -> dict[str, str]:
        identity = await self._identity(user_input[CONF_EMAIL])
        credentials = {"public_key": identity.public_key, "email": user_input[CONF_EMAIL].strip().lower(), "password": user_input[CONF_PASSWORD], "instance_id": await async_get_instance_id(self.hass)}
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(f"{PLATFORM_URL}/integration/login", json={**credentials, "action": "challenge"},
                                    timeout=aiohttp.ClientTimeout(total=15)) as answer:
                if answer.status != 200:
                    raise LoginFailed(LOGIN_ERRORS.get(answer.status, "cannot_connect"))
                challenge = await answer.json()
            await self._confirm_account(challenge.get("home_id"), credentials["email"])
            proof = {**credentials, "nonce": challenge["nonce"], "signature": identity.sign("login", challenge["nonce"])}
            async with session.post(f"{PLATFORM_URL}/integration/login", json=proof,
                                    timeout=aiohttp.ClientTimeout(total=15)) as answer:
                if answer.status != 200:
                    raise LoginFailed(LOGIN_ERRORS.get(answer.status, "cannot_connect"))
                body = await answer.json()
        except (aiohttp.ClientError, TimeoutError) as error:
            raise LoginFailed("cannot_connect") from error
        return {CONF_EMAIL: user_input[CONF_EMAIL].strip().lower(), CONF_HOME_ID: body["home_id"], CONF_TOKEN: body["token"], CONF_HOME_PRIVATE_KEY: identity.private_key}

    async def _confirm_account(self, home_id, email):
        if not home_id:
            return
        await self.async_set_unique_id(home_id)
        reauth = self.context.get("source") == "reauth"
        entries = [self._get_reauth_entry()] if reauth else self._async_current_entries()
        for entry in entries:
            if entry.data.get(CONF_HOME_ID) != home_id:
                continue
            # Password-authenticated account data repairs legacy entries before token rotation.
            self.hass.config_entries.async_update_entry(entry, unique_id=home_id,
                                                       data={**entry.data, CONF_EMAIL: email})
        if reauth:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return
        self._abort_if_unique_id_configured()

    async def _identity(self, email):
        if self.context.get("source") != "reauth":
            return await async_home_identity(self.hass, email)
        entry = self._get_reauth_entry()
        identity = await async_home_identity(self.hass, entry.title or email, entry.data.get(CONF_HOME_PRIVATE_KEY))
        if CONF_HOME_PRIVATE_KEY not in entry.data:
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOME_PRIVATE_KEY: identity.private_key})
        return identity

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return MyDashOptionsFlow()


class MyDashOptionsFlow(OptionsFlow):
    """Remote access and the Google PIN stay in options; the sidebar owns Alexa choices."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=self._options_from(user_input))
        options = self.config_entry.options
        schema = vol.Schema({
            vol.Optional(CONF_REMOTE_ACCESS, default=options.get(CONF_REMOTE_ACCESS, False)): bool,
            # A suggested value, not a default, so emptying the field clears the PIN instead of restoring it.
            vol.Optional(CONF_GOOGLE_PIN, description={"suggested_value": options.get(CONF_GOOGLE_PIN)}):
                TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        })
        return self.async_show_form(step_id="init", data_schema=schema,
            description_placeholders={"devices_url": f"/{PANEL_PATH}"})

    def _options_from(self, user_input: dict[str, Any]) -> dict[str, Any]:
        options = {key: value for key, value in self.config_entry.options.items() if key != CONF_GOOGLE_PIN}
        options[CONF_REMOTE_ACCESS] = user_input.get(CONF_REMOTE_ACCESS, False)
        pin = (user_input.get(CONF_GOOGLE_PIN) or "").strip()
        if not pin:
            return options
        return {**options, CONF_GOOGLE_PIN: pin}
