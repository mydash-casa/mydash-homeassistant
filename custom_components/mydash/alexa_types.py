"""Which devices Alexa takes for lights: its "turn on the lights" only switches devices of type Light."""
import re

from types import SimpleNamespace

from homeassistant.components.alexa.entities import ENTITY_ADAPTERS
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er

from .const import CONF_ALEXA_TYPES, CONF_AS_LIGHTS, CONF_EXPOSED

_SAYS_LIGHT = re.compile(r"\blights?\b", re.IGNORECASE)


def switches(entity_ids) -> list[str]:
    return sorted(entity_id for entity_id in entity_ids if entity_id.startswith("switch."))


def lights_by_name(hass: HomeAssistant, entity_ids) -> set[str]:
    """Switches whose name says they control lights, the default until the owner chooses."""
    named = set()
    for entity_id in switches(entity_ids):
        if _SAYS_LIGHT.search(entity_name(hass, entity_id)):
            named.add(entity_id)
    return named


def entity_name(hass: HomeAssistant, entity_id: str) -> str:
    """The shown name, from the registry when the entity has no state yet (integrations still loading)."""
    state = hass.states.get(entity_id)
    if state is not None:
        return state.name
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return ""
    return er.async_get_full_entity_name(hass, entry)


# Lights choose too: some integrations (Govee's cloud) show smart plugs as lights.
TYPE_CHOICES = {domain: ('LIGHT', 'SWITCH', 'SMARTPLUG') for domain in ('switch', 'light')}


def default_type(hass: HomeAssistant, entity_id: str) -> str | None:
    """The type a device gets until the owner picks one; None while Home Assistant cannot name it yet."""
    if entity_id in lights_by_name(hass, [entity_id]):
        return 'LIGHT'
    return home_assistant_type(hass, entity_id)


def home_assistant_type(hass: HomeAssistant, entity_id: str) -> str | None:
    """What Home Assistant's own Alexa support calls the entity (an outlet is a plug), from its state or registry."""
    state = hass.states.get(entity_id) or _registry_state(hass, entity_id)
    if state is None:
        return None
    adapter = ENTITY_ADAPTERS[state.domain](hass, SimpleNamespace(entity_config={}), state)
    return (adapter.default_display_categories() or [None])[0]


def _registry_state(hass: HomeAssistant, entity_id: str) -> State | None:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return None
    return State(entity_id, 'unknown', {'device_class': entry.device_class or entry.original_device_class})


def migrate_types(hass, options):
    """Freeze legacy choices once, including explicit choices to keep switches as switches."""
    migrated = dict(options)
    chosen = dict(options.get(CONF_ALEXA_TYPES, {}))
    for entity_id in options.get(CONF_EXPOSED, []):
        # Only switches had a type before 0.4.0; a light's default is always Light, so there is nothing to freeze.
        if not entity_id.startswith('switch.') or entity_id in chosen:
            continue
        category = _legacy_type(hass, options, entity_id)
        if category is not None:
            chosen[entity_id] = category
    migrated[CONF_ALEXA_TYPES] = chosen
    migrated.pop(CONF_AS_LIGHTS, None)
    return migrated


def _legacy_type(hass: HomeAssistant, options, entity_id: str) -> str | None:
    """The type 0.3.0 sent: the owner's light choice, else Home Assistant's own."""
    if CONF_AS_LIGHTS not in options:
        return default_type(hass, entity_id)
    if entity_id in options[CONF_AS_LIGHTS]:
        return 'LIGHT'
    return home_assistant_type(hass, entity_id)
