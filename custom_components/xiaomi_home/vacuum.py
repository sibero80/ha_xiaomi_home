# -*- coding: utf-8 -*-
"""
Copyright (C) 2024 Xiaomi Corporation.

The ownership and intellectual property rights of Xiaomi Home Assistant
Integration and related Xiaomi cloud service API interface provided under this
license, including source code and object code (collectively, "Licensed Work"),
are owned by Xiaomi. Subject to the terms and conditions of this License, Xiaomi
hereby grants you a personal, limited, non-exclusive, non-transferable,
non-sublicensable, and royalty-free license to reproduce, use, modify, and
distribute the Licensed Work only for your use of Home Assistant for
non-commercial purposes. For the avoidance of doubt, Xiaomi does not authorize
you to use the Licensed Work for any other purpose, including but not limited
to use Licensed Work to develop applications (APP), Web services, and other
forms of software.

You may reproduce and distribute copies of the Licensed Work, with or without
modifications, whether in source or object form, provided that you must give
any other recipients of the Licensed Work a copy of this License and retain all
copyright and disclaimers.

Xiaomi provides the Licensed Work on an "AS IS" BASIS, WITHOUT WARRANTIES OR
CONDITIONS OF ANY KIND, either express or implied, including, without
limitation, any warranties, undertakes, or conditions of TITLE, NO ERROR OR
OMISSION, CONTINUITY, RELIABILITY, NON-INFRINGEMENT, MERCHANTABILITY, or
FITNESS FOR A PARTICULAR PURPOSE. In any event, you are solely responsible
for any direct, indirect, special, incidental, or consequential damages or
losses arising from the use or inability to use the Licensed Work.

Xiaomi reserves all rights not expressly granted to you in this License.
Except for the rights expressly granted by Xiaomi under this License, Xiaomi
does not authorize you in any form to use the trademarks, copyrights, or other
forms of intellectual property rights of Xiaomi and its affiliates, including,
without limitation, without obtaining other written permission from Xiaomi, you
shall not use "Xiaomi", "Mijia" and other words related to Xiaomi or words that
may make the public associate with Xiaomi in any form to publicize or promote
the software or hardware devices that use the Licensed Work.

Xiaomi has the right to immediately terminate all your authorization under this
License in the event:
1. You assert patent invalidation, litigation, or other claims against patents
or other intellectual property rights of Xiaomi or its affiliates; or,
2. You make, have made, manufacture, sell, or offer to sell products that knock
off Xiaomi or its affiliates' products.

Vacuum entities for Xiaomi Home.
"""
from __future__ import annotations
import asyncio
from typing import Any, Optional
import json
import re
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.components.vacuum import (StateVacuumEntity,
                                             VacuumEntityFeature)

from .miot.const import DOMAIN
from .miot.miot_device import MIoTDevice, MIoTServiceEntity, MIoTEntityData
from .miot.miot_spec import (MIoTSpecAction, MIoTSpecProperty)

try:  # VacuumActivity is introduced in HA core 2025.1.0
    from homeassistant.components.vacuum import VacuumActivity
    HA_CORE_HAS_ACTIVITY = True
except ImportError:
    HA_CORE_HAS_ACTIVITY = False

try:  # Segment / CLEAN_AREA are introduced in HA core 2025.6
    from homeassistant.components.vacuum import Segment
    HA_CORE_HAS_CLEAN_AREA = bool(
        getattr(VacuumEntityFeature, 'CLEAN_AREA', None))
except ImportError:
    Segment = None  # type: ignore[assignment,misc]
    HA_CORE_HAS_CLEAN_AREA = False

_LOGGER = logging.getLogger(__name__)

# Models whose room cleaning has been mapped. `room-information` and
# `start-vacuum-room-sweep` are not part of the generic vacuum device map, so
# they are addressed by their raw spec ids. Verified against the MIoT spec of
# xiaomi.vacuum.ov42gl only; add a model here after checking its spec.
ROOM_CLEAN_MODELS = {'xiaomi.vacuum.ov42gl'}
ROOM_INFO_SIID = 2
ROOM_INFO_PIID = 16
ROOM_SWEEP_SIID = 2
ROOM_SWEEP_AIID = 16
ROOM_SWEEP_PIID = 15
# On ov42gl, stop-sweeping (2/2) stops active cleaning/paused tasks, whereas
# stop-working (2/51) only cancels return-to-charge (otherwise sends resume).
STOP_SWEEPING_SIID = 2
STOP_SWEEPING_AIID = 2
STOP_WORKING_SIID = 2
STOP_WORKING_AIID = 51


def _coerce_action_param(
    prop: MIoTSpecProperty | None, value: Any
) -> Any:
    """Coerce action input value to match the MIoT spec property type.

    Home Assistant's native Jinja typing turns numeric strings like ``"9"``
    into ``int`` when scripts pass templated single-room ids to
    ``vacuum.send_command``. Sending an ``int`` to a ``str`` MIoT parameter
    causes ov42gl firmware's miio_client to crash and restart.
    """
    if (
        prop is not None
        and getattr(prop, 'format_', None) is str
        and value is not None
        and not isinstance(value, str)
    ):
        return str(value)
    return value


def _format_action_in_list(
    action: MIoTSpecAction, params: Any
) -> list[dict[str, Any]]:
    """Format action input params as [{'piid': int, 'value': Any}].

    `miot_client.action_async` expects dict entries with `piid` and `value`
    (see `notify.py` and `miot_cloud.py`).
    """
    if params is None:
        return []
    if isinstance(params, dict):
        if 'piid' in params and 'value' in params:
            props_by_iid = {prop.iid: prop for prop in action.in_}
            return [{
                **params,
                'value': _coerce_action_param(
                    props_by_iid.get(params['piid']), params['value']),
            }]
        raise ValueError(
            f'invalid action param dict for {action.name}: {params}')
    if isinstance(params, (list, tuple)):
        if not params:
            return []
        if all(
            isinstance(item, dict) and 'piid' in item and 'value' in item
            for item in params
        ):
            props_by_iid = {prop.iid: prop for prop in action.in_}
            return [
                {
                    **item,
                    'value': _coerce_action_param(
                        props_by_iid.get(item['piid']), item['value']),
                }
                for item in params
            ]
        if len(params) != len(action.in_):
            raise ValueError(
                f'{action.name} expects {len(action.in_)} params '
                f'({[p.name for p in action.in_]}), got {len(params)}')
        return [
            {'piid': prop.iid, 'value': _coerce_action_param(prop, val)}
            for prop, val in zip(action.in_, params)
        ]
    if len(action.in_) == 1:
        prop = action.in_[0]
        return [{'piid': prop.iid, 'value': _coerce_action_param(prop, params)}]
    raise ValueError(
        f'{action.name} expects {len(action.in_)} params '
        f'({[p.name for p in action.in_]}), got {type(params).__name__}')


class _RawAction:
    """A MIoT action addressed by siid/aiid.

    Used for actions that exist on the device but are not attached to the
    vacuum entity by specv2entity (they are not in the vacuum device map).
    """

    __slots__ = ('siid', 'aiid')

    def __init__(self, siid: int, aiid: int) -> None:
        self.siid = siid
        self.aiid = aiid


def _parse_rooms(value: Any) -> list[dict]:
    """Normalise a `room-information` payload into [{'id', 'name'}].

    A robot without a saved map answers `{"rooms": [], "map_uid": 0}`. The
    per-room key names have not been observed yet (that needs a mapping run),
    so the plausible spellings are accepted and unknown shapes yield [].
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if not isinstance(value, dict):
        return []
    rooms = value.get('rooms') or value.get('room_list') or []
    if not isinstance(rooms, list):
        return []
    parsed = []
    for room in rooms:
        if not isinstance(room, dict):
            continue
        room_id = None
        for key in ('id', 'room_id', 'roomId', 'roomID'):
            if room.get(key) is not None:
                room_id = room[key]
                break
        if room_id is None:
            continue
        name = None
        for key in ('name', 'room_name', 'roomName', 'description'):
            if room.get(key):
                name = room[key]
                break
        parsed.append({'id': room_id, 'name': name or f'Room {room_id}'})
    return parsed


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    device_list: list[MIoTDevice] = hass.data[DOMAIN]['devices'][
        config_entry.entry_id]
    new_entities = []
    for miot_device in device_list:
        for data in miot_device.entity_list.get('vacuum', []):
            new_entities.append(
                Vacuum(miot_device=miot_device, entity_data=data))
    if new_entities:
        async_add_entities(new_entities)


class Vacuum(MIoTServiceEntity, StateVacuumEntity):
    """Vacuum entities for Xiaomi Home."""
    # pylint: disable=unused-argument
    _prop_status: Optional[MIoTSpecProperty]
    _prop_fan_level: Optional[MIoTSpecProperty]
    _prop_status_cleaning: Optional[list[int]]
    _prop_status_docked: Optional[list[int]]
    _prop_status_paused: Optional[list[int]]
    _prop_status_returning: Optional[list[int]]
    _prop_status_error: Optional[list[int]]

    _action_start_sweep: Optional[MIoTSpecAction]
    _action_stop_sweeping: Optional[MIoTSpecAction]
    _action_pause_sweeping: Optional[MIoTSpecAction]
    _action_continue_sweep: Optional[MIoTSpecAction]
    _action_stop_and_gocharge: Optional[MIoTSpecAction]
    _action_identify: Optional[MIoTSpecAction]

    _status_map: Optional[dict[int, str]]
    _fan_level_map: Optional[dict[int, str]]

    _action_map: dict[str, MIoTSpecAction]
    _room_clean: bool

    _device_name: str

    def __init__(self, miot_device: MIoTDevice,
                 entity_data: MIoTEntityData) -> None:
        super().__init__(miot_device=miot_device, entity_data=entity_data)
        self._device_name = miot_device.name
        self._attr_supported_features = VacuumEntityFeature(0)

        self._prop_status = None
        self._prop_fan_level = None
        self._prop_status_cleaning = []
        self._prop_status_docked = []
        self._prop_status_paused = []
        self._prop_status_returning = []
        self._prop_status_error = []
        self._action_start_sweep = None
        self._action_stop_sweeping = None
        self._action_pause_sweeping = None
        self._action_continue_sweep = None
        self._action_stop_and_gocharge = None
        self._action_identify = None
        self._status_map = None
        self._fan_level_map = None

        # properties
        for prop in entity_data.props:
            if prop.name == 'status':
                if not prop.value_list:
                    _LOGGER.error('invalid status value_list, %s',
                                  self.entity_id)
                    continue
                self._status_map = prop.value_list.to_map()
                self._attr_supported_features |= VacuumEntityFeature.STATE
                self._prop_status = prop
                for item in prop.value_list.items:
                    item_str: str = item.name
                    item_name: str = re.sub(r'[^a-z]', '', item_str)
                    if item_name in {
                            'charging', 'charged', 'chargingcompleted',
                            'fullcharge', 'fullpower', 'findchargerpause',
                            'drying', 'washing', 'wash', 'inthewash',
                            'inthedry', 'stationworking', 'dustcollecting',
                            'upgrade', 'upgrading', 'updating',
                            'multitaskstationworking', 'multitaskrecharge',
                            'stationassistingcleaned'
                    }:
                        self._prop_status_docked.append(item.value)
                    elif item_name in {'paused', 'pause', 'mappingpause'}:
                        self._prop_status_paused.append(item.value)
                    elif item_name in {
                            'gocharging', 'cleancompletegocharging',
                            'findchargewash', 'backtowashmop', 'gowash',
                            'gowashing', 'summon', 'gochargebuildingmap',
                            'gochargeinstationassistingcleaning'
                    }:
                        self._prop_status_returning.append(item.value)
                    elif item_name in {
                            'error', 'breakcharging', 'gochargebreak',
                            'washbreak'
                    }:
                        self._prop_status_error.append(item.value)
                    elif (item_name.find('sweeping') != -1) or (
                            item_name.find('mopping') != -1) or (item_name in {
                                'cleaning', 'remoteclean', 'continuesweep',
                                'busy', 'building', 'buildingmap', 'mapping',
                                'remote', 'stationassistingcleaning'
                            }):
                        self._prop_status_cleaning.append(item.value)
            elif prop.name == 'fan-level':
                if not prop.value_list:
                    _LOGGER.error('invalid fan-level value_list, %s',
                                  self.entity_id)
                    continue
                self._fan_level_map = prop.value_list.to_map()
                self._attr_fan_speed_list = list(self._fan_level_map.values())
                self._attr_supported_features |= VacuumEntityFeature.FAN_SPEED
                self._prop_fan_level = prop
        # action
        for action in entity_data.actions:
            if action.name == 'start-sweep':
                self._attr_supported_features |= VacuumEntityFeature.START
                self._action_start_sweep = action
            elif action.name == 'stop-sweeping':
                self._attr_supported_features |= VacuumEntityFeature.STOP
                self._action_stop_sweeping = action
            elif action.name == 'pause-sweeping':
                self._attr_supported_features |= VacuumEntityFeature.PAUSE
                self._action_pause_sweeping = action
            elif action.name == 'continue-sweep':
                self._action_continue_sweep = action
            elif action.name == 'stop-and-gocharge':
                self._attr_supported_features |= VacuumEntityFeature.RETURN_HOME
                self._action_stop_and_gocharge = action
            elif action.name == 'identify':
                self._attr_supported_features |= VacuumEntityFeature.LOCATE
                self._action_identify = action

        # Use start-charge from battery service as fallback
        # if stop-and-gocharge is not available
        if self._action_stop_and_gocharge is None:
            for action in entity_data.actions:
                if action.name == 'start-charge':
                    self._attr_supported_features |= (
                        VacuumEntityFeature.RETURN_HOME)
                    self._action_stop_and_gocharge = action
                    break

        self._action_map = {action.name: action
                            for action in entity_data.actions}
        spec_instance = getattr(self.miot_device, 'spec_instance', None)
        if spec_instance is not None:
            for service in getattr(spec_instance, 'services', ()):
                for action in getattr(service, 'actions', ()):
                    self._action_map.setdefault(action.name, action)

        # ov42gl exposes `stop-working` where the device map expects
        # `stop-sweeping`; without this fallback STOP is simply not offered.
        self._action_stop_sweeping = (
            self._action_stop_sweeping or self._action_map.get('stop-working'))
        if self._action_stop_sweeping is not None:
            self._attr_supported_features |= VacuumEntityFeature.STOP

        if self._action_map:
            self._attr_supported_features |= VacuumEntityFeature.SEND_COMMAND

        self._room_clean = (
            HA_CORE_HAS_CLEAN_AREA
            and (getattr(self.miot_device, 'model', None)
                 or getattr(self.miot_device, '_model', '')) in ROOM_CLEAN_MODELS)
        if self._room_clean:
            self._attr_supported_features |= VacuumEntityFeature.CLEAN_AREA

    async def async_start(self) -> None:
        """Start or resume the cleaning task."""
        if self._prop_status is not None:
            status = self.get_prop_value(prop=self._prop_status)
            if (status in self._prop_status_paused
               ) and self._action_continue_sweep:
                await self._run_action(self._action_continue_sweep)
                return
        await self._run_action(self._action_start_sweep)

    def _resolve_stop_action(
        self
    ) -> Optional[MIoTSpecAction | _RawAction]:
        """Pick the right stop action for the current vacuum state."""
        if (self._prop_status is not None
                and self.get_prop_value(prop=self._prop_status)
                in self._prop_status_returning):
            return (
                self._action_map.get('stop-working')
                or (self._action_stop_sweeping if not self._room_clean
                    else _RawAction(siid=STOP_WORKING_SIID,
                                    aiid=STOP_WORKING_AIID)))
        return self._action_stop_sweeping

    async def _async_stop_if_active(self) -> None:
        """Stop and wait before starting a room clean from a non-docked state."""
        if self._prop_status is None:
            return
        cur_status = self.get_prop_value(prop=self._prop_status)
        if cur_status is not None and cur_status not in self._prop_status_docked:
            stop_action = (
                self._resolve_stop_action()
                or _RawAction(siid=STOP_SWEEPING_SIID, aiid=STOP_SWEEPING_AIID))
            await self._run_action(stop_action)
            await asyncio.sleep(4)

    async def async_stop(self, **kwargs: Any) -> None:
        """Stop the vacuum cleaner, do not return to base."""
        await self._run_action(self._resolve_stop_action())

    async def async_pause(self) -> None:
        """Pause the cleaning task."""
        await self._run_action(self._action_pause_sweeping)

    async def async_return_to_base(self, **kwargs: Any) -> None:
        """Set the vacuum cleaner to return to the dock."""
        await self._run_action(self._action_stop_and_gocharge)

    async def async_locate(self, **kwargs: Any) -> None:
        """Locate the vacuum cleaner."""
        await self._run_action(self._action_identify)

    async def _run_action(
        self, action: Optional[MIoTSpecAction | _RawAction],
        in_list: Optional[list] = None
    ) -> Optional[list]:
        """Run an action from the entity list or a raw siid/aiid pair."""
        if action is None:
            raise RuntimeError(
                f'action failed, action is None, {self.entity_id}, {self.name}')
        if isinstance(action, _RawAction):
            return await self.miot_device.miot_client.action_async(
                did=self.miot_device.did, siid=action.siid,
                aiid=action.aiid, in_list=in_list or [])
        return await self.action_async(action=action, in_list=in_list)

    async def async_send_command(
        self, command: list[str] | str, params: Any = None, **kwargs: Any
    ) -> None:
        """Send a raw MIoT action by name.

        Example: `send_command('start-vacuum-room-sweep', ['4,7'])`.
        Names come from the MIoT spec actions attached to this device; a list
        of commands is executed in order.
        """
        commands = command if isinstance(command, (list, tuple)) else [command]
        for cmd in commands:
            action = self._action_map.get(cmd)
            if action is None:
                raise RuntimeError(
                    f'unknown command {cmd}, {self.entity_id}, {self.name}, '
                    f'available: {sorted(self._action_map)}')
            if (cmd == 'start-vacuum-room-sweep' and self._room_clean):
                await self._async_stop_if_active()
            in_list = _format_action_in_list(action, params)
            await self._run_action(action, in_list=in_list)

    async def async_get_segments(self) -> list:
        """Return the rooms of the last saved map, if any."""
        if not self._room_clean or Segment is None:
            return []
        rooms = await self._async_get_rooms()
        return [Segment(id=str(room['id']), name=str(room['name']))
                for room in rooms]

    async def async_clean_segments(
        self, segment_ids: list[str], **kwargs: Any
    ) -> None:
        """Clean the given room ids, as one comma separated cleanup."""
        if not self._room_clean:
            raise NotImplementedError('room cleaning is not supported')
        await self._async_stop_if_active()
        room_ids = ','.join(str(segment) for segment in segment_ids)
        await self._run_action(
            _RawAction(siid=ROOM_SWEEP_SIID, aiid=ROOM_SWEEP_AIID),
            in_list=[{'piid': ROOM_SWEEP_PIID, 'value': room_ids}])

    async def _async_get_rooms(self) -> list[dict]:
        try:
            value = await self.miot_device.miot_client.get_prop_async(
                did=self.miot_device.did, siid=ROOM_INFO_SIID,
                piid=ROOM_INFO_PIID)
        except Exception as err:  # pylint: disable=broad-exception-caught
            _LOGGER.warning('failed to read room information, %s, %s',
                            self.entity_id, err)
            return []
        return _parse_rooms(value)

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        """Set fan speed."""
        fan_level_value = self.get_map_key(map_=self._fan_level_map,
                                           value=fan_speed)
        await self.set_property_async(prop=self._prop_fan_level,
                                      value=fan_level_value)

    @property
    def name(self) -> Optional[str]:
        """Name of the vacuum entity."""
        return self._device_name

    @property
    def fan_speed(self) -> Optional[str]:
        """The current fan speed of the vacuum cleaner."""
        return self.get_map_value(
            map_=self._fan_level_map,
            key=self.get_prop_value(prop=self._prop_fan_level))

    if HA_CORE_HAS_ACTIVITY:

        @property
        def activity(self) -> Optional[str]:
            """The current vacuum activity.
        To fix the HA warning below:
            Detected that custom integration 'xiaomi_home' is setting state
            directly.Entity XXX(<class 'custom_components.xiaomi_home.vacuum
            .Vacuum'>)should implement the 'activity' property and return
            its state using the VacuumActivity enum.This will stop working in
            Home Assistant 2026.1.

        Refer to
        https://developers.home-assistant.io/blog/2024/12/08/new-vacuum-state-property

        There are only 6 states in VacuumActivity enum. To be compatible with
        more constants, try get matching VacuumActivity enum first, return state
        string as before if there is no match. In Home Assistant 2026.1, every
        state should map to a VacuumActivity enum.
            """
            status = self.get_prop_value(prop=self._prop_status)
            if status is None:
                return None
            if status in self._prop_status_cleaning:
                return VacuumActivity.CLEANING
            if status in self._prop_status_docked:
                return VacuumActivity.DOCKED
            if status in self._prop_status_paused:
                return VacuumActivity.PAUSED
            if status in self._prop_status_returning:
                return VacuumActivity.RETURNING
            if status in self._prop_status_error:
                return VacuumActivity.ERROR
            return VacuumActivity.IDLE

    else:

        @property
        def state(self) -> Optional[str]:
            """The current state of the vacuum."""
            status = self.get_prop_value(prop=self._prop_status)
            return None if (status is None) else self.get_map_value(
                map_=self._status_map, key=status)
