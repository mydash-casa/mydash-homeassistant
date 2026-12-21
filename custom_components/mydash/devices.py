"""Admin sidebar and its options-backed WebSocket API."""
import hashlib
from pathlib import Path
from types import SimpleNamespace

import voluptuous as vol
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.alexa.entities import ENTITY_ADAPTERS
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import callback
from homeassistant.helpers import area_registry, device_registry, entity_registry

from .alexa_types import TYPE_CHOICES, default_type, entity_name
from .const import CONF_ALEXA_TYPES, CONF_EXPOSED, DOMAIN, PANEL_PATH

PANEL_URL = '/mydash_static/mydash-panel.js'
PANEL_FILE = Path(__file__).with_name('mydash-panel.js')


def panel_version() -> str:
    # Browsers cache the module by URL; the content hash makes every changed page load fresh.
    return hashlib.sha256(PANEL_FILE.read_bytes()).hexdigest()[:12]


async def async_setup_panel(hass, entry):
    data = hass.data.setdefault('mydash_panel', {})
    if not data.get('registered'):
        # Claimed before the first await: accounts set up together on start would each register the same route.
        data['registered'] = True
        await hass.http.async_register_static_paths([
            StaticPathConfig(PANEL_URL, str(PANEL_FILE), False)])
        register_commands(hass)
    entries = data.setdefault('entries', set())
    already_visible = bool(entries)
    entries.add(entry.entry_id)
    if already_visible:
        return
    await panel_custom.async_register_panel(hass, frontend_url_path=PANEL_PATH,
        webcomponent_name='mydash-panel', sidebar_title='MyDash',
        sidebar_icon='mdi:home-assistant', module_url=f'{PANEL_URL}?v={await hass.async_add_executor_job(panel_version)}', require_admin=True)


@callback
def remove_panel(hass, entry):
    data = hass.data.get('mydash_panel', {})
    entries = data.get('entries', set())
    entries.discard(entry.entry_id)
    if not entries:
        frontend.async_remove_panel(hass, PANEL_PATH)


@callback
def register_commands(hass):
    websocket_api.async_register_command(hass, list_devices)
    websocket_api.async_register_command(hass, update_device)
    websocket_api.async_register_command(hass, bulk_update)


def loaded_entries(hass):
    return [entry for entry in hass.config_entries.async_entries(DOMAIN) if getattr(entry, 'runtime_data', None) is not None]


def chosen_entry(hass, msg):
    """The MyDash account the page works on: the one it names, else the first; each account has its own devices."""
    entries = loaded_entries(hass)
    if 'entry_id' not in msg:
        return next(iter(entries), None)
    return next((entry for entry in entries if entry.entry_id == msg['entry_id']), None)


def entity_area(hass, entity_id):
    entity = entity_registry.async_get(hass).async_get(entity_id)
    if entity is None:
        return ''
    device = device_registry.async_get(hass).async_get(entity.device_id) if entity.device_id else None
    area_id = entity.area_id or (device.area_id if device else None)
    area = area_registry.async_get(hass).async_get_area(area_id) if area_id else None
    return area.name if area else ''


def device_row(hass, entry, entity_id):
    """A device as the page shows it; one that left Home Assistant still shows, so it can be taken out of Alexa."""
    state = hass.states.get(entity_id)
    offered = state is not None and alexa_can_use(hass, state)
    return {'entity_id': entity_id, 'name': state.name if state else entity_name(hass, entity_id) or entity_id,
            'area': entity_area(hass, entity_id), 'domain': entity_id.split('.')[0],
            'exposed': entity_id in entry.options.get(CONF_EXPOSED, []), 'available': offered,
            'type': device_type(hass, entry, state) if offered else '',
            'types': list(TYPE_CHOICES.get(state.domain, ())) if offered else []}


def device_type(hass, entry, state):
    chosen = entry.options.get(CONF_ALEXA_TYPES, {}).get(state.entity_id)
    if state.domain in TYPE_CHOICES:
        return chosen or default_type(hass, state.entity_id) or 'SWITCH'
    adapter = ENTITY_ADAPTERS[state.domain](hass, SimpleNamespace(entity_config={}), state)
    return (adapter.default_display_categories() or [state.domain.upper()])[0]


# Alexa itself always answers these two; a device needs at least one more to be controllable or readable.
GENERIC_INTERFACES = {'Alexa', 'Alexa.EndpointHealth'}


def reaches_alexa(hass, state):
    """Whether Alexa gets something to control or read from the entity."""
    if state.domain not in ENTITY_ADAPTERS:
        return False
    adapter = ENTITY_ADAPTERS[state.domain](hass, SimpleNamespace(entity_config={}), state)
    return any(capability.name() not in GENERIC_INTERFACES for capability in adapter.interfaces())


def alexa_can_use(hass, state):
    """Whether the page offers the entity: Alexa can use it and the owner did not tuck it away."""
    entity = entity_registry.async_get(hass).async_get(state.entity_id)
    if entity is not None and (entity.hidden_by or entity.entity_category):
        return False
    return reaches_alexa(hass, state)


def used_slots(hass, entry):
    """Exposed entities Alexa actually gets, as the platform counts them: a deleted one takes no slot."""
    states = (hass.states.get(entity_id) for entity_id in entry.options.get(CONF_EXPOSED, []))
    return sum(1 for state in states if state is not None and reaches_alexa(hass, state))


def entry_or_error(hass, connection, msg):
    entry = chosen_entry(hass, msg)
    if entry is None:
        connection.send_error(msg['id'], 'not_ready', 'MyDash is not connected yet.')
    return entry


@websocket_api.websocket_command({vol.Required('type'): 'mydash/devices', vol.Optional('entry_id'): str})
@websocket_api.require_admin
@callback
def list_devices(hass, connection, msg):
    entry = entry_or_error(hass, connection, msg)
    if entry is None:
        return
    offered = {state.entity_id for state in hass.states.async_all() if alexa_can_use(hass, state)}
    rows = [device_row(hass, entry, entity_id) for entity_id in offered | set(entry.options.get(CONF_EXPOSED, []))]
    connection.send_result(msg['id'], {'devices': sorted(rows, key=lambda row: (row['area'], row['name'])),
        'limit': entry.runtime_data.connection.alexa_limit, 'exposed_count': used_slots(hass, entry),
        'entry_id': entry.entry_id,
        'entries': [{'entry_id': item.entry_id, 'title': item.title} for item in loaded_entries(hass)]})


# The envelope's type names the command; the device type belongs inside the update.
@websocket_api.websocket_command({vol.Required('type'): 'mydash/devices/update', vol.Optional('entry_id'): str,
    vol.Required('update'): {vol.Required('entity_id'): str, vol.Optional('exposed'): bool, vol.Optional('type'): str}})
@websocket_api.require_admin
@callback
def update_device(hass, connection, msg):
    entry = entry_or_error(hass, connection, msg)
    if entry is None:
        return
    update = msg['update']
    entity_id = update['entity_id']
    exposed = set(entry.options.get(CONF_EXPOSED, []))
    if update.get('exposed') is False:
        # Taking a device out never depends on it still being usable: it may have left Home Assistant.
        exposed.discard(entity_id)
        save_options(hass, entry, exposed, dict(entry.options.get(CONF_ALEXA_TYPES, {})))
        connection.send_result(msg['id'], device_row(hass, entry, entity_id))
        return
    state = hass.states.get(entity_id)
    if state is None or not alexa_can_use(hass, state):
        connection.send_error(msg['id'], 'not_supported', 'This entity is not supported by Alexa.')
        return
    if 'type' in update and update['type'] not in TYPE_CHOICES.get(state.domain, ()):
        connection.send_error(msg['id'], 'bad_type', 'Choose an available Alexa type.')
        return
    limit = entry.runtime_data.connection.alexa_limit
    if update.get('exposed') and entity_id not in exposed and limit is not None and used_slots(hass, entry) >= limit:
        connection.send_error(msg['id'], 'limit_reached', 'Your plan has no free Alexa slots. Visit https://app.mydash.casa/account/billing/plans')
        return
    if update.get('exposed'):
        exposed.add(entity_id)
    chosen = dict(entry.options.get(CONF_ALEXA_TYPES, {}))
    freeze_type(hass, chosen, state, update.get('type'))
    save_options(hass, entry, exposed, chosen)
    connection.send_result(msg['id'], device_row(hass, entry, entity_id))


@websocket_api.websocket_command({vol.Required('type'): 'mydash/devices/bulk', vol.Optional('entry_id'): str,
    vol.Required('entity_ids'): [str], vol.Required('exposed'): bool})
@websocket_api.require_admin
@callback
def bulk_update(hass, connection, msg):
    """Adds or removes a room, or the whole page, in one save."""
    entry = entry_or_error(hass, connection, msg)
    if entry is None:
        return
    exposed = set(entry.options.get(CONF_EXPOSED, []))
    chosen = dict(entry.options.get(CONF_ALEXA_TYPES, {}))
    if not msg['exposed']:
        removed = exposed & set(msg['entity_ids'])
        save_options(hass, entry, exposed - removed, chosen)
        connection.send_result(msg['id'], {'changed': len(removed)})
        return
    adding = [state for state in map(hass.states.get, dict.fromkeys(msg['entity_ids']))
              if state is not None and state.entity_id not in exposed and alexa_can_use(hass, state)]
    limit = entry.runtime_data.connection.alexa_limit
    free = None if limit is None else max(limit - used_slots(hass, entry), 0)
    # All or nothing: half a room in Alexa would surprise the owner more than a clear refusal.
    if free is not None and len(adding) > free:
        connection.send_error(msg['id'], 'limit_reached', f'Only {free} of these {len(adding)} devices fit in your plan, so none were added. '
                              'Visit https://app.mydash.casa/account/billing/plans')
        return
    for state in adding:
        freeze_type(hass, chosen, state, None)
    save_options(hass, entry, exposed | {state.entity_id for state in adding}, chosen)
    connection.send_result(msg['id'], {'changed': len(adding)})


def freeze_type(hass, chosen, state, requested):
    """Stores a switch's type when it goes to Alexa, so later name changes never retype it."""
    if state.domain not in TYPE_CHOICES:
        return
    category = requested or chosen.get(state.entity_id) or default_type(hass, state.entity_id)
    if category:
        chosen[state.entity_id] = category


# No await between a check and this write: concurrent commands always see the previous write.
@callback
def save_options(hass, entry, exposed, chosen):
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_EXPOSED: sorted(exposed), CONF_ALEXA_TYPES: chosen})
