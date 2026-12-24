"""Google answers built by Home Assistant's own Google Assistant handler, the same one Home Assistant Cloud uses.

Following homeassistant/components/cloud/google_config.py: a config object decides what Google may see, and
async_handle_message does the rest. Google sees the entities chosen for Alexa, one list for both, except scenes.
"""
import copy
import itertools
from collections.abc import Awaitable, Callable, Collection
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any

from homeassistant.components.google_assistant import SOURCE_CLOUD
from homeassistant.components.google_assistant.const import DOMAIN_TO_GOOGLE_TYPES, TYPE_SCENE
from homeassistant.components.google_assistant.helpers import AbstractConfig
from homeassistant.components.google_assistant.error import SmartHomeError
from homeassistant.components.google_assistant.smart_home import async_handle_message
from homeassistant.components.google_assistant.trait import FanSpeedTrait, OpenCloseTrait, _get_fan_speed, _verify_pin_challenge
from homeassistant.core import Event, HomeAssistant, State, callback, split_entity_id
from homeassistant.helpers import entity_registry as er


class MyDashGoogleConfig(AbstractConfig):
    """Google sees the entities chosen in the integration's options, except what it calls a scene."""

    def __init__(self, hass: HomeAssistant, exposed: set[str], agent_user_id: str) -> None:
        super().__init__(hass)
        self._exposed = set(exposed)
        self._secure_devices_pin: str | None = None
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
        # Without the owner's PIN, Google can lock or close secure devices but never unlock, open or disarm them.
        return self._secure_devices_pin

    def update_secure_devices_pin(self, pin: str | None) -> None:
        self._secure_devices_pin = pin or None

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
        # Google certifies scenes only with videos of each one, so they stay out until they are certified.
        return entity_id in self._exposed and DOMAIN_TO_GOOGLE_TYPES.get(split_entity_id(entity_id)[0]) != TYPE_SCENE

    def should_2fa(self, state: State) -> bool:
        # Home Assistant Cloud's default: opening locks, garage doors and alarms needs a PIN, and none is set.
        return True

    async def async_report_state(self, message: dict[str, Any], agent_user_id: str, event_id: str | None = None) -> HTTPStatus:
        # Event notifications (doorbells) carry no states and are not relayed: Google still hears the state change.
        states = message.get("devices", {}).get("states")
        if states:
            await self.send({"type": "google_report_state", "states": _with_named_fan_speeds(self.hass, self, states)})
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
NOT_SUPPORTED = {"status": "ERROR", "errorCode": "notSupported"}

# Google certifies a fan only if it lists named speeds, and Home Assistant leaves them out of fans set in percent.
# These are Home Assistant's own names for a three-speed fan, so its Low, Medium and High words come with them.
PERCENT_FAN_SPEEDS = ["1/3", "2/3", "3/3"]


async def async_handle_google_intent(hass: HomeAssistant, config: MyDashGoogleConfig, message: dict[str, Any]) -> dict[str, Any]:
    """Answer one Google smart home request the platform relayed.

    Home Assistant's handler acts on any entity id Google names: Cloud relies on Google naming only synced ones.
    The platform cannot vouch for that, so ids outside the chosen list are removed before Home Assistant sees them
    and answered as unknown devices.
    """
    hidden = _hidden_ids(config, message)
    shown = _without(message, hidden)
    # Only shown devices are asked for a PIN: a question about a hidden one would tell Google it exists.
    refused = {**_closings_refused_without_pin(hass, config, shown), **_unknown_fan_speeds(hass, config, shown)}
    kept = _with_fan_percentages(hass, config, _without(shown, set(refused)))
    answer = await async_handle_message(hass, config, config.agent_user_id, None, kept, SOURCE_CLOUD)
    return _with_query_status(_with_refused(_with_not_found(_with_fan_speeds(hass, config, answer), message, hidden), refused))


def _executions(message: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Every (device, execution) pair of an EXECUTE, as Home Assistant's handler pairs them."""
    pairs = []
    for entry in _inputs(message):
        payload = entry.get("payload") if isinstance(entry, dict) else None
        commands = payload.get("commands") if isinstance(payload, dict) else None
        for command in commands if isinstance(commands, list) else []:
            if not isinstance(command, dict):
                continue
            devices = [device.get("id") for device in command.get("devices") or [] if isinstance(device, dict)]
            executions = [execution for execution in command.get("execution") or [] if isinstance(execution, dict)]
            pairs.extend((entity_id, execution) for entity_id, execution in itertools.product(devices, executions) if isinstance(entity_id, str))
    return pairs


def _closes(execution: dict[str, Any]) -> bool:
    params = execution.get("params") or {}
    if execution.get("command") == "action.devices.commands.OpenClose":
        return params.get("openPercent") == 0
    if execution.get("command") == "action.devices.commands.OpenCloseRelative":
        return (params.get("openRelativePercent") or 0) < 0
    return False


def _closings_refused_without_pin(hass: HomeAssistant, config: MyDashGoogleConfig, message: dict[str, Any]) -> dict[str, dict]:
    """Google certifies doors, garages and gates only if their PIN guards closing too; Home Assistant guards opening.

    Only an owner who set a PIN gets the extra question: without one, closing stays as open as Home Assistant has it.
    The check itself is Home Assistant's, so a missing or wrong PIN gets the same answer as when opening.
    """
    if not config.secure_devices_pin:
        return {}
    refused = {}
    for entity_id, execution in _executions(message):
        state = hass.states.get(entity_id)
        if state is None or not _closes(execution):
            continue
        if state.attributes.get("device_class") not in OpenCloseTrait.COVER_2FA:
            continue
        try:
            _verify_pin_challenge(SimpleNamespace(config=config), state, execution.get("challenge") or {})
        except SmartHomeError as error:
            refused[entity_id] = {"ids": [entity_id], "status": "ERROR", **error.to_response()}
    return refused


def _named_fan_speed(execution: dict[str, Any]) -> str | None:
    if execution.get("command") != "action.devices.commands.SetFanSpeed":
        return None
    return (execution.get("params") or {}).get("fanSpeed")


def _percent_fan_steps(hass: HomeAssistant, config: MyDashGoogleConfig, entity_id: str) -> int | None:
    """How many speeds a fan set in percent really has; None for every other device."""
    state = hass.states.get(entity_id)
    if state is None or state.domain != "fan":
        return None
    # Home Assistant decides which fans are set in percent; asking it keeps this right if its limit changes.
    if not FanSpeedTrait(hass, state, config).sync_attributes()["supportsFanSpeedPercent"]:
        return None
    return round(100 / (state.attributes.get("percentage_step") or 1.0))


def _named_steps(steps: int) -> dict[str, int]:
    """The fan's own step behind each name.

    A fan moves to one of its steps and reports that one, so a fixed 33% on an eight-speed fan would come back as 37%
    and read as Medium. Naming steps instead of percentages keeps what was asked and what is reported the same.
    """
    return {name: steps * position // len(PERCENT_FAN_SPEEDS) for position, name in enumerate(PERCENT_FAN_SPEEDS, 1)}


def _unknown_fan_speeds(hass: HomeAssistant, config: MyDashGoogleConfig, message: dict[str, Any]) -> dict[str, dict]:
    """Home Assistant would call the fan with no percentage at all and still answer that it worked."""
    return {
        entity_id: {"ids": [entity_id], **NOT_SUPPORTED}
        for entity_id, execution in _executions(message)
        if _named_fan_speed(execution) not in (None, *PERCENT_FAN_SPEEDS) and _percent_fan_steps(hass, config, entity_id)
    }


def _with_fan_percentages(hass: HomeAssistant, config: MyDashGoogleConfig, message: dict[str, Any]) -> dict[str, Any]:
    """Add the percentage of each named speed Google sets on a fan set in percent.

    One command can name several fans with different steps, so each device gets a command of its own first; Home
    Assistant treats both forms alike.
    """
    if not any(_named_fan_speed(execution) and _percent_fan_steps(hass, config, entity_id) for entity_id, execution in _executions(message)):
        return message
    translated = copy.deepcopy(message)
    for entry in _inputs(translated):
        payload = entry["payload"]
        payload["commands"] = [
            {**copy.deepcopy(command), "devices": [device]} for command in payload["commands"] for device in command["devices"]]
    for entity_id, execution in _executions(translated):
        speed = _named_fan_speed(execution)
        steps = _percent_fan_steps(hass, config, entity_id)
        if speed and steps:
            execution["params"]["fanSpeedPercent"] = _named_steps(steps)[speed] * 100 // steps
    return translated


def _with_named_fan_speeds(hass: HomeAssistant, config: MyDashGoogleConfig, states: dict[str, Any]) -> dict[str, Any]:
    """Name the speed of every state that only has a percentage: Home Assistant sends one or the other."""
    return {entity_id: _with_named_fan_speed(hass, config, entity_id, state) for entity_id, state in states.items()}


def _with_named_fan_speed(hass: HomeAssistant, config: MyDashGoogleConfig, entity_id: str, state: Any) -> Any:
    percentage = state.get("currentFanSpeedPercent") if isinstance(state, dict) else None
    steps = _percent_fan_steps(hass, config, entity_id)
    if percentage is None or steps is None:
        return state
    # The nearest step, since integrations round a step's percentage up or down.
    step = round(percentage * steps / 100)
    name = next((name for name, highest in _named_steps(steps).items() if step <= highest), PERCENT_FAN_SPEEDS[-1])
    return {"currentFanSpeedSetting": name, **state}


def _with_fan_speeds(hass: HomeAssistant, config: MyDashGoogleConfig, answer: dict[str, Any]) -> dict[str, Any]:
    """Give fans set in percent their named speeds in every answer: the device list, the states and the commands."""
    payload = answer.get("payload") if isinstance(answer, dict) else None
    if not isinstance(payload, dict):
        return answer
    devices = payload.get("devices")
    if isinstance(devices, dict):
        payload["devices"] = _with_named_fan_speeds(hass, config, devices)
    for device in devices if isinstance(devices, list) else []:
        attributes = device.get("attributes") or {}
        if attributes.get("supportsFanSpeedPercent"):
            attributes["availableFanSpeeds"] = {"speeds": [_get_fan_speed(speed) for speed in PERCENT_FAN_SPEEDS], "ordered": True}
    for command in payload.get("commands") or []:
        if "states" in command:
            # Home Assistant answers each device on its own when it reports states.
            command["states"] = _with_named_fan_speed(hass, config, command["ids"][0], command["states"])
    return answer


def _with_refused(answer: dict[str, Any], refused: dict[str, dict]) -> dict[str, Any]:
    payload = answer.get("payload") if isinstance(answer, dict) else None
    if not refused or not isinstance(payload, dict):
        return answer
    payload.setdefault("commands", []).extend(refused.values())
    return answer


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


def _with_query_status(answer: dict[str, Any]) -> dict[str, Any]:
    """Mark every online device of a QUERY answer as a success.

    Google requires a per-device status. Home Assistant leaves it out, and Google tolerates that only when it asks
    the house live: an answer it serves from its own cache then fails with function_not_supported. Offline devices
    keep Home Assistant's answer, which Google's offline checks accept.
    """
    payload = answer.get("payload") if isinstance(answer, dict) else None
    devices = payload.get("devices") if isinstance(payload, dict) else None
    if not isinstance(devices, dict):
        return answer
    for device in devices.values():
        if isinstance(device, dict) and device.get("online") is True:
            device.setdefault("status", "SUCCESS")
    return answer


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
