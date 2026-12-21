"""MyDash Casa: Alexa and Google reach this home through an outbound connection, so no token or port leaves the house."""
import asyncio
import logging
from dataclasses import dataclass
from functools import partial

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import issue_registry as ir

from . import const
from .alexa_types import migrate_types
from .devices import async_setup_panel, remove_panel
from .alexa_config import MyDashAlexaConfig, async_handle_directive
from .google_config import MyDashGoogleConfig, async_handle_google_intent
from .connection import PlatformConnection
from .identity import CONF_HOME_PRIVATE_KEY, async_home_identity
from .remote import RemoteRelay
from .remote_security import UnsafeRemoteAccess, create_policy


@dataclass
class MyDashRuntime:
    connection: PlatformConnection
    alexa_config: MyDashAlexaConfig


type MyDashConfigEntry = ConfigEntry[MyDashRuntime]


async def async_setup_entry(hass: HomeAssistant, entry: MyDashConfigEntry) -> bool:
    stored_key = entry.data.get(CONF_HOME_PRIVATE_KEY)
    identity = await async_home_identity(hass, entry.title or entry.data[const.CONF_HOME_ID], stored_key)
    if not stored_key:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOME_PRIVATE_KEY: identity.private_key})
    options = migrate_types(hass, entry.options)
    if options != entry.options:
        hass.config_entries.async_update_entry(entry, options=options)
    exposed: set[str] = set(entry.options.get(const.CONF_EXPOSED, []))
    alexa_config = MyDashAlexaConfig(
        hass, exposed=exposed, user_identifier=entry.data[const.CONF_HOME_ID],
        integration_token=entry.data[const.CONF_TOKEN], identity=identity, alexa_types=options[const.CONF_ALEXA_TYPES],
    )
    await alexa_config.async_initialize()
    # One list of chosen entities serves both assistants.
    google_config = MyDashGoogleConfig(hass, exposed=exposed, agent_user_id=entry.data[const.CONF_HOME_ID])
    google_config.update_secure_devices_pin(entry.options.get(const.CONF_GOOGLE_PIN))

    async def handle(directive: dict) -> dict:
        return await async_handle_directive(hass, alexa_config, directive)

    async def handle_google(intent: dict) -> dict:
        return await async_handle_google_intent(hass, google_config, intent)

    @callback
    def token_refused() -> None:
        entry.async_start_reauth(hass)

    async def options_changed(hass: HomeAssistant, changed: ConfigEntry) -> None:
        await alexa_config.async_update_exposed(set(changed.options.get(const.CONF_EXPOSED, [])), dict(changed.options.get(const.CONF_ALEXA_TYPES, {})))
        await google_config.async_update_exposed(set(changed.options.get(const.CONF_EXPOSED, [])))
        google_config.update_secure_devices_pin(changed.options.get(const.CONF_GOOGLE_PIN))
        nonlocal remote_enabled
        enabled = changed.options.get(const.CONF_REMOTE_ACCESS, False)
        if enabled == remote_enabled:
            return
        remote_enabled = enabled
        await configure_remote_from_options(hass, changed, connection)

    async def remote_disabled() -> None:
        nonlocal remote_enabled
        remote_enabled = False
        # Reflect a cloud stop in options so the next local toggle is an explicit enable.
        hass.config_entries.async_update_entry(entry, options={**entry.options, const.CONF_REMOTE_ACCESS: False})

    async def remote_enable() -> None:
        nonlocal remote_enabled
        remote_enabled = True
        # Persist the option before configuring the relay, including when policy resolution fails.
        hass.config_entries.async_update_entry(entry, options={**entry.options, const.CONF_REMOTE_ACCESS: True})
        await configure_remote_from_options(hass, entry, connection, source="dashboard")

    connection = PlatformConnection(async_get_clientsession(hass), f"{const.PLATFORM_URL}/integration/connect",
                                    entry.data[const.CONF_TOKEN], handle, token_refused, identity=identity,
                                    on_connected=alexa_config.async_connected, on_remote_disabled=remote_disabled,
                                    on_remote_enable=remote_enable, handle_google=handle_google,
                                    on_google_refresh=google_config.async_list_changed)
    remote_enabled = entry.options.get(const.CONF_REMOTE_ACCESS, False)
    await configure_remote(hass, entry, connection)
    alexa_config._publish_endpoints = connection.set_alexa_endpoints
    await alexa_config.async_publish_endpoints()
    await alexa_config.async_start_reporting()
    google_config.send = connection.send_google
    google_config.async_enable_report_state()
    entry.async_on_unload(google_config.async_stop_listening)
    entry.runtime_data = MyDashRuntime(connection, alexa_config)
    await async_setup_panel(hass, entry)
    entry.async_on_unload(entry.add_update_listener(options_changed))
    entry.async_create_background_task(hass, connection.run(), "mydash_platform_connection")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MyDashConfigEntry) -> bool:
    remove_panel(hass, entry)
    await entry.runtime_data.alexa_config.async_stop_reporting()
    await entry.runtime_data.connection.stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: MyDashConfigEntry) -> None:
    """Revoke the credential even when an entry was never loaded."""
    try:
        session = async_get_clientsession(hass)
        async with session.post(
            f"{const.PLATFORM_URL}/integration/revoke",
            headers={"Authorization": f"Bearer {entry.data[const.CONF_TOKEN]}"},
            timeout=aiohttp.ClientTimeout(total=5),
        ) as response:
            response.raise_for_status()
    except Exception as error:
        # Local removal must remain possible while the platform is unavailable.
        logging.getLogger(__name__).warning("Token revocation failed: %s", type(error).__name__)


async def configure_remote(hass, entry, connection):
    async with connection.remote_lock:
        await _configure_remote(hass, entry, connection.set_remote)


async def configure_remote_from_options(hass, entry, connection, *, source="options"):
    async with connection.remote_lock:
        # One explicit announcement avoids racing a rejected reconnect-style announcement.
        await _configure_remote(hass, entry, partial(connection.enable_remote, source=source))


async def _configure_remote(hass, entry, set_remote):
    issue_id = f"remote_access_{entry.entry_id}"
    if not entry.options.get(const.CONF_REMOTE_ACCESS, False):
        await set_remote(None)
        ir.async_delete_issue(hass, const.DOMAIN, issue_id)
        return
    try:
        policy = await asyncio.wait_for(create_policy(hass), 10)
        if not entry.options.get(const.CONF_REMOTE_ACCESS, False):
            await set_remote(None)
            ir.async_delete_issue(hass, const.DOMAIN, issue_id)
            return
        await set_remote(RemoteRelay(policy))
    except Exception as error:
        await set_remote(None)
        logging.getLogger(__name__).warning("Remote access unavailable: %s", type(error).__name__)
        translation_key = "local_server_unresolved" if isinstance(error, UnsafeRemoteAccess) and str(error) == "local_server_unresolved" else "unsafe_remote_access"
        ir.async_create_issue(hass, const.DOMAIN, issue_id, is_fixable=False,
                              severity=ir.IssueSeverity.ERROR, translation_key=translation_key)
        return
    ir.async_delete_issue(hass, const.DOMAIN, issue_id)
