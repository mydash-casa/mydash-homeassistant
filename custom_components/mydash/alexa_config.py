"""Alexa answers built by Home Assistant's own Alexa handler, the same one Home Assistant Cloud uses.

Following homeassistant/components/cloud/alexa_config.py: a config object decides what Alexa may see, and
async_handle_message does the rest. HA's Expose screen cannot drive this: it only knows its built-in assistants.
"""
import asyncio
import copy
from contextlib import suppress
from contextvars import ContextVar
from datetime import timedelta
import logging
import math
from typing import Any

import aiohttp

from homeassistant.components.alexa import entities as alexa_entities
from homeassistant.components.alexa import state_report as alexa_state_report
from homeassistant.components.alexa.config import AbstractConfig
from homeassistant.components.alexa.const import API_CHANGE, CONF_DISPLAY_CATEGORIES, Cause
from homeassistant.components.alexa.errors import NoTokenAvailable, RequireRelink
from homeassistant.components.alexa.smart_home import async_handle_message
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util.dt import utcnow

from .alexa_types import TYPE_CHOICES, default_type, migrate_types
from .const import PLATFORM_URL
from .identity import HomeIdentity, IdentityRefused, alexa_token_headers

_LOGGER = logging.getLogger(__name__)

# Most commands land within a few hundred milliseconds; Alexa allows 8 s for the whole round trip.
SETTLE_SECONDS = 1.0
QUERY_NAMESPACES = {"Alexa.Discovery", "Alexa.Authorization"}


class MyDashAlexaConfig(AbstractConfig):
    """Alexa sees exactly the entities chosen in the integration's options."""

    def __init__(self, hass: HomeAssistant, exposed: set[str], user_identifier: str, *, integration_token: str = "",
                 identity: HomeIdentity | None = None, alexa_types: dict[str, str] | None = None) -> None:
        super().__init__(hass)
        self._exposed = set(exposed)
        self._alexa_types = dict(alexa_types) if alexa_types is not None else migrate_types(hass, {"exposed_entities": exposed})["alexa_types"]
        self._user_identifier = user_identifier
        self._integration_token = integration_token
        self._identity = identity
        self._exposure_store = None
        self._publish_endpoints = None
        self._token: str | None = None
        self._request_token: ContextVar[str] = ContextVar("mydash_alexa_request_token")
        self._token_valid = None
        self._rejected_token: str | None = None
        self._endpoint: str | None = None
        self._has_grant = False
        self._stopped = False
        self._token_lock = asyncio.Lock()
        self._reporting_lock = asyncio.Lock()
        self._synced_exposed = set(exposed)
        self._reported_exposed: set[str] = set()
        # Added endpoints still waiting for their first state: Alexa calls them unresponsive until it arrives.
        self._state_owed: set[str] = set()
        self._initial_sync_pending = True
        self._connectivity_pending = False
        self._reporting_reschedule = False
        self._discovery_retry: asyncio.Task | None = None

    async def async_initialize(self) -> None:
        await super().async_initialize()
        self._exposure_store = Store(self.hass, 1, f"mydash.alexa.{self._user_identifier}", atomic_writes=True)
        saved = await self._exposure_store.async_load()
        if saved is not None:
            self._synced_exposed = set(saved["entities"])
        await self._async_save_exposed()

    async def _async_save_exposed(self) -> None:
        if self._exposure_store is not None:
            await self._exposure_store.async_save({"entities": sorted(self._synced_exposed)})

    async def set_authorized(self, authorized: bool) -> None:
        # HA calls this for every directive; only the background task may contact the event gateway.
        self._store.set_authorized(authorized)
        if not authorized:
            await self.async_disable_proactive_mode()
            return
        if self.should_report_state != self.is_reporting_states:
            self.async_schedule_reporting()

    def reportable_entities(self):
        return [entity for entity in alexa_entities.async_get_entities(self.hass, self)
                if self.should_expose(entity.entity_id)]

    @staticmethod
    def supports_endpoint_health(entity) -> bool:
        return any(interface.name() == "Alexa.EndpointHealth" for interface in entity.interfaces())

    async def async_publish_endpoints(self) -> None:
        await self._async_publish_entities(self.reportable_entities())

    async def _async_publish_entities(self, entities) -> None:
        if self._publish_endpoints is None:
            return
        await self._publish_endpoints(
            [entity.alexa_id() for entity in entities if self.supports_endpoint_health(entity)],
            [entity.alexa_id() for entity in entities],
        )

    @callback
    def async_connected(self) -> None:
        # Only HA knows whether a recovered home's individual entities are available.
        self._connectivity_pending = True
        self._reporting_reschedule = True
        self.async_schedule_reporting()

    async def _async_report_connectivity(self) -> None:
        if not self._connectivity_pending:
            return
        self._connectivity_pending = False
        try:
            # An older removal may have settled before the snapshot acknowledgement.
            # Consume the request before discovery so reconnects during it trigger another pass.
            self._initial_sync_pending = True
            reported = await self._async_sync_exposed()
            await self._async_report_states(
                {entity.entity_id for entity in self.reportable_entities()} - reported)
        except Exception:
            self._connectivity_pending = True
            raise

    @property
    def supports_auth(self) -> bool:
        return bool(self._integration_token)

    async def async_accept_grant(self, code: str) -> None:
        # Older workers forward AcceptGrant to HA; the platform owns the grant exchange.
        return None

    @property
    def should_report_state(self) -> bool:
        return self._has_grant and self.authorized and not self._stopped

    @property
    def endpoint(self) -> str | None:
        return self._endpoint

    @property
    def locale(self) -> str:
        return "en-US"

    @callback
    def user_identifier(self) -> str:
        return self._user_identifier

    @callback
    def should_expose(self, entity_id: str) -> bool:
        return entity_id in self._exposed

    @property
    def entity_config(self) -> dict[str, Any]:
        typed = {entity_id: self._alexa_types.get(entity_id) or default_type(self.hass, entity_id)
                 for entity_id in self._exposed if entity_id.split('.')[0] in TYPE_CHOICES}
        return {entity_id: {CONF_DISPLAY_CATEGORIES: category} for entity_id, category in typed.items() if category}

    @callback
    def async_invalidate_access_token(self) -> None:
        # HA gets and invalidates the token in the same task, without passing it back.
        if self._request_token.get(self._token) != self._token:
            return
        # A rejected relay credential must be replaced by the platform.
        self._rejected_token = self._token
        self._token_valid = None

    async def async_get_access_token(self) -> str:
        async with self._token_lock:
            if not self._integration_token or self._stopped:
                raise NoTokenAvailable
            if self._token_valid is None or self._token_valid <= utcnow():
                await self._async_fetch_access_token()
            self._request_token.set(self._token)
            return self._token

    async def _async_fetch_access_token(self) -> str:
        body = {"relay": True}
        if self._rejected_token is not None:
            body = {"relay": True, "force_refresh": True, "rejected_access_token": self._rejected_token}
        session = async_get_clientsession(self.hass)
        try:
            if self._identity is None:
                raise NoTokenAvailable
            headers = await alexa_token_headers(session, f"{PLATFORM_URL}/integration/alexa-token",
                                                self._integration_token, self._identity)
            async with session.post(
                f"{PLATFORM_URL}/integration/alexa-token",
                headers=headers,
                json=body, timeout=aiohttp.ClientTimeout(total=10), allow_redirects=False,
            ) as response:
                if response.status in (404, 409):
                    self._has_grant = False
                    self._token = None
                    self._token_valid = None
                    await self.async_disable_proactive_mode()
                    raise NoTokenAvailable
                if response.status != 200:
                    raise NoTokenAvailable
                details = await response.json()
        except (IdentityRefused, aiohttp.ClientError, TimeoutError, ValueError) as error:
            raise NoTokenAvailable from error
        if not isinstance(details, dict):
            raise NoTokenAvailable
        token = details.get("access_token")
        expires_in = details.get("expires_in")
        endpoint = details.get("event_endpoint")
        if not isinstance(token, str) or not token:
            raise NoTokenAvailable
        if not isinstance(expires_in, (int, float)) or isinstance(expires_in, bool) or not math.isfinite(expires_in) or expires_in <= 0:
            raise NoTokenAvailable
        if endpoint not in (f"{PLATFORM_URL}/integration/alexa-events", "https://api.amazonalexa.com/v3/events"):
            raise NoTokenAvailable
        self._token = token
        self._endpoint = endpoint
        self._token_valid = utcnow() + timedelta(seconds=max(0, expires_in - 60))
        self._rejected_token = None
        self._has_grant = True
        return token

    async def async_start_reporting(self) -> None:
        self._on_deinitialize.append(self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._async_entity_changed, event_filter=self._entity_membership_changed))
        self._on_deinitialize.append(async_track_time_interval(
            self.hass, self.async_schedule_reporting, timedelta(minutes=30)))
        # Setup must not wait on the platform's token endpoint: the home connects even when reporting is unavailable.
        self.async_schedule_reporting()

    @callback
    def _entity_membership_changed(self, data) -> bool:
        return data["entity_id"] in self._exposed and (
            data.get("old_state") is None or data.get("new_state") is None)

    async def _async_entity_changed(self, event: Event) -> None:
        if self._stopped or event.data["entity_id"] not in self._exposed:
            return
        entities = self.reportable_entities()
        await self._async_publish_entities(entities)
        if {entity.entity_id for entity in entities} != self._reported_exposed:
            self.async_schedule_reporting()

    @callback
    def async_schedule_reporting(self, _now=None) -> None:
        if self._stopped or not self._integration_token:
            return
        if self._discovery_retry is not None and not self._discovery_retry.done():
            return
        # Discovery shares Alexa's short directive deadline; event gateway work must not delay its answer.
        self._reporting_reschedule = False
        self._discovery_retry = self.hass.async_create_background_task(
            self.async_retry_reporting(), "mydash_alexa_reporting")
        self._discovery_retry.add_done_callback(self._reporting_finished)

    @callback
    def _reporting_finished(self, task) -> None:
        # A reconnect can arrive after the drain loop but before the task becomes done.
        # Only a new request reschedules: a gateway failure must not create a retry spin.
        if task is not self._discovery_retry or not self._connectivity_pending or not self._reporting_reschedule:
            return
        self.async_schedule_reporting()

    async def async_retry_reporting(self, _now=None) -> None:
        async with self._reporting_lock:
            if self._stopped or not self._integration_token:
                return
            try:
                await self.async_get_access_token()
                self._store.set_authorized(True)
                await self.async_enable_proactive_mode()
                if not self._connectivity_pending:
                    await self._async_sync_exposed()
                while self._connectivity_pending:
                    await self._async_report_connectivity()
            except (NoTokenAvailable, RequireRelink, aiohttp.ClientError, TimeoutError):
                _LOGGER.debug("Alexa reporting unavailable; retrying on discovery or the next scheduled check")
            except Exception as error:
                # Exception messages may contain tokens or response bodies.
                _LOGGER.warning("Alexa reporting failed: %s", type(error).__name__)

    async def async_update_exposed(self, exposed: set[str], alexa_types: dict[str, str]) -> None:
        changed = {entity_id for entity_id in self._exposed & exposed
                   if self._alexa_types.get(entity_id) != alexa_types.get(entity_id)}
        # Exposure applies at once: a device the owner turned off must stop answering even while a report runs.
        self._exposed = set(exposed)
        self._alexa_types = dict(alexa_types)
        async with self._reporting_lock:
            # An in-flight add must finish before invalidation or it would erase the retype.
            self._reported_exposed.difference_update(changed)
        await self.async_publish_endpoints()
        await self.async_retry_reporting()

    async def _async_sync_exposed(self) -> set[str]:
        """Sends Alexa the endpoint changes; returns the entities whose state it reported."""
        exposed = {entity.entity_id for entity in self.reportable_entities()}
        added = sorted(exposed if self._initial_sync_pending else exposed - self._reported_exposed)
        removed = sorted(self._synced_exposed - self._exposed)
        # Keep intent durably before Amazon can accept it, including a process killed before the reply.
        self._synced_exposed.update(added)
        await self._async_save_exposed()
        add_ok = await self._async_try_send_entities(alexa_state_report.async_send_add_or_update_message, added)
        self._initial_sync_pending = not add_ok
        if add_ok:
            self._reported_exposed.update(added)
            self._state_owed.update(added)
        delete_ok = await self._async_try_send_entities(alexa_state_report.async_send_delete_message, removed)
        if delete_ok:
            self._synced_exposed.difference_update(removed)
            self._reported_exposed.difference_update(removed)
            self._state_owed.difference_update(removed)
            await self._async_save_exposed()
        # After the removals, so a failing report cannot hold them back; what it misses stays owed for the next pass.
        return await self._async_report_states(set(self._state_owed))

    async def _async_report_states(self, entity_ids: set[str]) -> set[str]:
        reported = set()
        for entity in self.reportable_entities():
            if entity.entity_id not in entity_ids:
                continue
            if not self.supports_endpoint_health(entity):
                # Scenes and scripts have no state for Alexa to keep.
                self._state_owed.discard(entity.entity_id)
                continue
            if not await self._async_send_state(entity):
                continue
            reported.add(entity.entity_id)
            self._state_owed.discard(entity.entity_id)
        return reported

    async def _async_send_state(self, entity) -> bool:
        """Sends the entity's ChangeReport; True only once Amazon's gateway accepted it.

        HA's own sender swallows timeouts and error replies, so a state owed to a new endpoint could be lost silently.
        """
        payload = {API_CHANGE: {"cause": {"type": Cause.APP_INTERACTION}, "properties": list(entity.serialize_properties())}}
        message = alexa_state_report.AlexaResponse(name="ChangeReport", namespace="Alexa", payload=payload)
        for attempt in range(2):
            token = await self.async_get_access_token()
            message.set_endpoint_full(token, entity.alexa_id())
            try:
                # The session HA's senders use, so every event to the gateway leaves the same way.
                async with asyncio.timeout(15):
                    response = await alexa_state_report.async_get_clientsession(self.hass).post(
                        self.endpoint, headers={"Authorization": f"Bearer {token}"}, json=message.serialize())
            except (TimeoutError, aiohttp.ClientError):
                return False
            if response.status == 401 and attempt == 0:
                self.async_invalidate_access_token()
                continue
            return response.status == 202
        return False

    async def _async_try_send_entities(self, send, entity_ids: list[str]) -> bool:
        if not entity_ids:
            return True
        try:
            return await self._async_send_entities(send, entity_ids)
        except Exception as error:
            # A failed addition must not prevent removals; response text may contain credentials.
            _LOGGER.warning("Alexa exposure sync failed: %s", type(error).__name__)
            return False

    async def _async_send_entities(self, send, entity_ids: list[str]) -> bool:
        for attempt in range(2):
            async with asyncio.timeout(15):
                async with await send(self.hass, self, entity_ids) as response:
                    status = response.status
            if status == 401 and attempt == 0:
                self.async_invalidate_access_token()
                continue
            return 200 <= status < 300
        return False

    async def async_stop_reporting(self) -> None:
        self._stopped = True
        self.async_deinitialize()
        if self._discovery_retry is not None:
            self._discovery_retry.cancel()
            await asyncio.gather(self._discovery_retry, return_exceptions=True)
        async with self._reporting_lock:
            await self.async_disable_proactive_mode()


async def async_handle_directive(hass: HomeAssistant, config: MyDashAlexaConfig, message: dict[str, Any]) -> dict[str, Any]:
    """Answer one Alexa directive the platform relayed, reporting the state the command left behind.

    Home Assistant's handler reads the entity before it acts, so its answer carries the state from before the
    command and the Alexa app would show a light just turned on as still off.
    """
    if message.get("directive", {}).get("header", {}).get("namespace") == "Alexa.Discovery":
        config.async_schedule_reporting()
    entity_id = _command_entity_id(message)
    if entity_id is None:
        return await _answer(hass, config, message)
    changed = asyncio.Event()

    @callback
    def state_changed(event: Event) -> None:
        changed.set()

    unsubscribe = async_track_state_change_event(hass, [entity_id], state_changed)
    try:
        answer = await _answer(hass, config, message)
        if answer.get("event", {}).get("header", {}).get("name") != "Response":
            return answer
        with suppress(TimeoutError):
            await asyncio.wait_for(changed.wait(), SETTLE_SECONDS)
    finally:
        unsubscribe()
    return await _with_current_state(hass, config, message, answer)


async def _answer(hass: HomeAssistant, config: MyDashAlexaConfig, message: dict[str, Any]) -> dict[str, Any]:
    answer = await async_handle_message(hass, config, message, context=Context(), enabled=True)
    if config.should_report_state or answer.get("event", {}).get("header", {}).get("name") != "Discover.Response":
        return answer
    for endpoint in answer.get("event", {}).get("payload", {}).get("endpoints", []):
        endpoint["capabilities"] = [capability for capability in endpoint["capabilities"]
                                    if capability["interface"] != "Alexa.EndpointHealth"]
        for capability in endpoint["capabilities"]:
            if "properties" in capability:
                capability["properties"]["proactivelyReported"] = False
    return answer


def _command_entity_id(message: dict[str, Any]) -> str | None:
    """The entity a state-changing directive targets; None for queries and directives without an endpoint."""
    directive = message.get("directive") or {}
    header = directive.get("header") or {}
    if header.get("namespace") in QUERY_NAMESPACES or header.get("name") == "ReportState":
        return None
    endpoint_id = (directive.get("endpoint") or {}).get("endpointId")
    if not isinstance(endpoint_id, str):
        return None
    # Same mapping Home Assistant's AlexaDirective uses to find the entity.
    return endpoint_id.replace("#", ".")


async def _with_current_state(hass: HomeAssistant, config: MyDashAlexaConfig, message: dict[str, Any],
                              answer: dict[str, Any]) -> dict[str, Any]:
    """Replace the answer's state properties with a fresh ReportState from Home Assistant itself."""
    query = copy.deepcopy(message)
    query["directive"]["header"].update({"namespace": "Alexa", "name": "ReportState"})
    query["directive"]["payload"] = {}
    report = await _answer(hass, config, query)
    properties = report.get("context", {}).get("properties")
    if report.get("event", {}).get("header", {}).get("name") != "StateReport" or not properties:
        return answer
    answer.setdefault("context", {})["properties"] = properties
    return answer
