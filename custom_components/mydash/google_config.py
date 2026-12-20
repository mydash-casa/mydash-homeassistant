"""Google answers built by Home Assistant's own Google Assistant handler, the same one Home Assistant Cloud uses.

Following homeassistant/components/cloud/google_config.py: a config object decides what Google may see, and
async_handle_message does the rest. Google sees the same entities chosen for Alexa: there is one list.
"""
import copy
from collections.abc import Awaitable, Callable, Collection
from http import HTTPStatus
from typing import Any

from homeassistant.components.google_assistant import SOURCE_CLOUD
from homeassistant.components.google_assistant.helpers import AbstractConfig
from homeassistant.components.google_assistant.smart_home import async_handle_message
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er


class MyDashGoogleConfig(AbstractConfig):
    """Google sees exactly the entities chosen in the integration's options."""

    def __init__(self, hass: HomeAssistant, exposed: set[str], agent_user_id: str) -> None:
        super().__init__(hass)
        self._exposed = set(exposed)
        # The platform keys Google's home graph on the MyDash account; this id only names the home's side of it.
        self.agent_user_id = agent_user_id
        # Replaced by the platform connection's sender; state reports and sync requests go up the home's connection.
        self.send: Callable[[dict], Awaitable[None]] = _drop
        self._unsub_registry = hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_updated)

    async def async_update_exposed(self, exposed: set[str]) -> None:
        changed = set(exposed) != self._exposed
        self._exposed = set(exposed)
        if changed:
            self.async_list_changed()

    @callback
    def _registry_updated(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        # A rename, a new area or an entity created late changes what Google knows, so it needs the list again.
        if self.should_expose(event.data["entity_id"]):
            self.async_list_changed()

    @callback
    def async_list_changed(self) -> None:
        self.async_schedule_google_sync_all()
        # Home Assistant's reporter follows changes only if its first report found an entity, so a list that was
        # empty (or not loaded yet) then would never report: restarting runs that first report again.
        if self._unsub_report_state is not None:
            self.async_disable_report_state()
            self.async_enable_report_state()

    @callback
    def async_stop_listening(self) -> None:
        self._unsub_registry()
        self.async_disable_report_state()

    @property
    def enabled(self) -> bool:
        return True

    @property
    def entity_config(self) -> dict[str, Any]:
        return {}

    @property
    def secure_devices_pin(self) -> str | None:
        # No PIN, so with should_2fa Google can lock or close secure devices but never unlock, open or disarm them.
        return None

    @property
    def should_report_state(self) -> bool:
        # Reports go up the home's connection; the platform holds the HomeGraph credentials and tells Google.
        return True

    def get_local_user_id(self, webhook_id: Any) -> None:
        return None

    def get_local_webhook_id(self, agent_user_id: Any) -> None:
        # The local SDK would need Google to reach the house directly; MyDash only uses the outbound connection.
        return None

    def get_agent_user_id_from_context(self, context: Any) -> str:
        return self.agent_user_id

    def get_agent_user_id_from_webhook(self, webhook_id: str) -> None:
        return None

    @callback
    def should_expose(self, entity_id: str) -> bool:
        return entity_id in self._exposed

    def should_2fa(self, state: State) -> bool:
        # Home Assistant Cloud's default: opening locks, garage doors and alarms needs a PIN, and none is set.
        return True

    async def async_report_state(self, message: dict[str, Any], agent_user_id: str, event_id: str | None = None) -> HTTPStatus:
        # Event notifications (doorbells) carry no states and are not relayed: Google still hears the state change.
        states = message.get("devices", {}).get("states")
        if states:
            await self.send({"type": "google_report_state", "states": states})
        return HTTPStatus.OK

    async def _async_request_sync_devices(self, agent_user_id: str) -> int:
        await self.send({"type": "google_request_sync"})
        return HTTPStatus.OK

    async def async_connect_agent_user(self, agent_user_id: str) -> None:
        return None

    async def async_disconnect_agent_user(self, agent_user_id: str) -> None:
        return None

    @callback
    def async_get_agent_users(self) -> Collection[str]:
        # The platform drops reports for accounts that never linked Google, so the home always has its one user.
        return (self.agent_user_id,)


async def _drop(frame: dict) -> None:
    return None


NOT_FOUND = {"status": "ERROR", "errorCode": "deviceNotFound"}


async def async_handle_google_intent(hass: HomeAssistant, config: MyDashGoogleConfig, message: dict[str, Any]) -> dict[str, Any]:
    """Answer one Google smart home request the platform relayed.

    Home Assistant's handler acts on any entity id Google names: Cloud relies on Google naming only synced ones.
    The platform cannot vouch for that, so ids outside the chosen list are removed before Home Assistant sees them
    and answered as unknown devices.
    """
    hidden = _hidden_ids(config, message)
    answer = await async_handle_message(hass, config, config.agent_user_id, None, _without(message, hidden), SOURCE_CLOUD)
    return _with_not_found(answer, message, hidden)


def _inputs(message: dict[str, Any]) -> list[dict[str, Any]]:
    inputs = message.get("inputs")
    return inputs if isinstance(inputs, list) else []


def _device_lists(message: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """Every list of devices a QUERY or EXECUTE names: QUERY has one, each EXECUTE command has its own."""
    lists = []
    for entry in _inputs(message):
        payload = entry.get("payload") if isinstance(entry, dict) else None
        if not isinstance(payload, dict):
            continue
        lists.append(payload.get("devices"))
        lists.extend(command.get("devices") for command in payload.get("commands") or [] if isinstance(command, dict))
    return [devices for devices in lists if isinstance(devices, list)]


def _hidden_ids(config: MyDashGoogleConfig, message: dict[str, Any]) -> set[str]:
    named = {device.get("id") for devices in _device_lists(message) for device in devices if isinstance(device, dict)}
    return {entity_id for entity_id in named if isinstance(entity_id, str) and not config.should_expose(entity_id)}


def _without(message: dict[str, Any], hidden: set[str]) -> dict[str, Any]:
    if not hidden:
        return message
    trimmed = copy.deepcopy(message)
    for devices in _device_lists(trimmed):
        devices[:] = [device for device in devices if not (isinstance(device, dict) and device.get("id") in hidden)]
    return trimmed


def _with_not_found(answer: dict[str, Any], message: dict[str, Any], hidden: set[str]) -> dict[str, Any]:
    payload = answer.get("payload") if isinstance(answer, dict) else None
    if not hidden or not isinstance(payload, dict):
        return answer
    intent = _inputs(message)[0].get("intent") if _inputs(message) else None
    if intent == "action.devices.QUERY":
        payload.setdefault("devices", {}).update({entity_id: dict(NOT_FOUND) for entity_id in sorted(hidden)})
    if intent == "action.devices.EXECUTE":
        payload.setdefault("commands", []).append({"ids": sorted(hidden), **NOT_FOUND})
    return answer
