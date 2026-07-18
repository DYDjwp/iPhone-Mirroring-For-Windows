#!/usr/bin/env python3
"""IMFW BLE HID + Apple Media Service backend"""
import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import dbus
import dbus.exceptions
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib
from pathlib import Path
LOGGER = logging.getLogger('imfw')
_LOGGING_READY = False
_EARLY_LOGS = []


def _format_log_message(values):
    return ' '.join(str(value) for value in values)


def log_info(*values):
    message = _format_log_message(values)
    if _LOGGING_READY:
        LOGGER.info(message)
    else:
        _EARLY_LOGS.append(('info', message))


def log_warning(*values):
    message = _format_log_message(values)
    if _LOGGING_READY:
        LOGGER.warning(message)
    else:
        _EARLY_LOGS.append(('warning', message))


def log_error(*values):
    message = _format_log_message(values)
    if _LOGGING_READY:
        LOGGER.error(message)
    else:
        _EARLY_LOGS.append(('error', message))


def setup_logging(log_path: str) -> None:
    """Configure file-only logging for headless operation."""
    global _LOGGING_READY
    path = Path(log_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(threadName)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
    LOGGER.handlers.clear()
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    _LOGGING_READY = True

    for level, message in _EARLY_LOGS:
        getattr(LOGGER, level)(message)
    _EARLY_LOGS.clear()

    def exception_hook(exc_type, exc_value, exc_traceback):
        LOGGER.critical('Unhandled exception', exc_info=(exc_type, exc_value, exc_traceback))
    sys.excepthook = exception_hook
    if hasattr(threading, 'excepthook'):

        def thread_exception_hook(args):
            LOGGER.critical('Unhandled thread exception', exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        threading.excepthook = thread_exception_hook
    LOGGER.info('Logging initialized: %s', path)
import math
BLUEZ_SERVICE_NAME = 'org.bluez'
ADAPTER_PATH = '/org/bluez/hci0'
DBUS_OM_IFACE = 'org.freedesktop.DBus.ObjectManager'
DBUS_PROP_IFACE = 'org.freedesktop.DBus.Properties'
GATT_MANAGER_IFACE = 'org.bluez.GattManager1'
LE_ADVERTISING_MANAGER_IFACE = 'org.bluez.LEAdvertisingManager1'
ADAPTER_IFACE = 'org.bluez.Adapter1'
GATT_SERVICE_IFACE = 'org.bluez.GattService1'
GATT_CHRC_IFACE = 'org.bluez.GattCharacteristic1'
GATT_DESC_IFACE = 'org.bluez.GattDescriptor1'
LE_ADVERTISEMENT_IFACE = 'org.bluez.LEAdvertisement1'
DEVICE_IFACE = 'org.bluez.Device1'
AMS_SERVICE_UUID = '89d3502b-0f36-433a-8ef4-c502ad55f8dc'
AMS_REMOTE_COMMAND_UUID = '9b3c81d8-57b1-4a8a-b8df-0e56f7ca51c2'
AMS_ENTITY_UPDATE_UUID = '2f7cabce-808d-411f-9a0c-bb92ba96c102'
AMS_ENTITY_ATTRIBUTE_UUID = 'c6b2f38c-23ab-46d8-a6ab-a3a870bbd5d7'
BOOT_MOUSE_INPUT_UUID = '00002a33-0000-1000-8000-00805f9b34fb'
BATTERY_SERVICE_UUID = '0000180f-0000-1000-8000-00805f9b34fb'
BATTERY_LEVEL_UUID = '00002a19-0000-1000-8000-00805f9b34fb'
MAINLOOP = None
BUS = None
GATT_MANAGER = None
AD_MANAGER = None
APP = None
ADV = None
ARGS = None
AMS_MANAGER = None
mouse_report_char = None
boot_mouse_char = None
protocol_mode_char = None
keyboard_report_char = None
consumer_report_char = None
button_state = 0
shutdown_started = False
tcp_server_stop = threading.Event()

def byte_array(values):
    return dbus.Array([dbus.Byte(v & 255) for v in values], signature='y')

def dbus_options():
    return dbus.Dictionary({}, signature='sv')


def read_controller_transport_state():
    """Return btmgmt controller state used to prove this run is LE-only."""
    try:
        result = subprocess.run(
            ['btmgmt', 'info'],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
            check=False,
        )
        output = (result.stdout or '').strip()
    except Exception as exc:
        return {'ok': False, 'error': str(exc), 'raw': ''}

    current_settings = ''
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith('current settings:'):
            current_settings = stripped.split(':', 1)[1].strip().lower()
            break

    tokens = set(current_settings.split())
    try:
        connections_result = subprocess.run(
            ['btmgmt', 'con'],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
            check=False,
        )
        connections_raw = (connections_result.stdout or '').strip()
    except Exception as exc:
        connections_raw = f'btmgmt con failed: {exc}'

    return {
        'ok': result.returncode == 0 and bool(current_settings),
        'returncode': result.returncode,
        'current_settings': current_settings,
        'le_enabled': 'le' in tokens,
        'bredr_enabled': 'br/edr' in tokens,
        'connections_raw': connections_raw,
        'raw': output,
    }


def require_le_only_controller():
    state = read_controller_transport_state()
    if not state.get('ok'):
        raise RuntimeError(
            'Unable to verify controller transport with btmgmt info: '
            + (state.get('error') or state.get('raw') or 'unknown error')
        )
    if not state.get('le_enabled') or state.get('bredr_enabled'):
        raise RuntimeError(
            'BLE HID + AMS requires LE enabled and BR/EDR disabled. '
            f"Current settings: {state.get('current_settings', '(unknown)')}"
        )
    log_info('[transport] verified LE-only controller for HID + AMS:', state.get('current_settings'))
    return state

def clamp_i8(v):
    v = int(v)
    if v < -127:
        return -127
    if v > 127:
        return 127
    return v
REPORT_MAP = [5, 1, 9, 2, 161, 1, 133, 1, 9, 1, 161, 0, 5, 9, 25, 1, 41, 3, 21, 0, 37, 1, 149, 3, 117, 1, 129, 2, 149, 1, 117, 5, 129, 3, 5, 1, 9, 48, 9, 49, 9, 56, 21, 129, 37, 127, 117, 8, 149, 3, 129, 6, 192, 192, 5, 1, 9, 6, 161, 1, 133, 2, 5, 7, 25, 224, 41, 231, 21, 0, 37, 1, 117, 1, 149, 8, 129, 2, 149, 1, 117, 8, 129, 3, 149, 6, 117, 8, 21, 0, 37, 101, 5, 7, 25, 0, 41, 101, 129, 0, 192, 5, 12, 9, 1, 161, 1, 133, 3, 21, 0, 38, 255, 3, 25, 0, 42, 255, 3, 117, 16, 149, 1, 129, 0, 192]

class InvalidArgsException(dbus.exceptions.DBusException):
    _dbus_error_name = 'org.freedesktop.DBus.Error.InvalidArgs'

class NotSupportedException(dbus.exceptions.DBusException):
    _dbus_error_name = 'org.bluez.Error.NotSupported'

class Application(dbus.service.Object):

    def __init__(self, bus):
        self.path = '/com/imfw/hid'
        self.services = []
        dbus.service.Object.__init__(self, bus, self.path)
        self.add_service(HIDService(bus, 0))
        self.add_service(BatteryService(bus, 1))

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def add_service(self, service):
        self.services.append(service)

    @dbus.service.method(DBUS_OM_IFACE, out_signature='a{oa{sa{sv}}}')
    def GetManagedObjects(self):
        response = {}
        for service in self.services:
            response[service.get_path()] = service.get_properties()
            for chrc in service.get_characteristics():
                response[chrc.get_path()] = chrc.get_properties()
                for desc in chrc.get_descriptors():
                    response[desc.get_path()] = desc.get_properties()
        return response

class Service(dbus.service.Object):
    PATH_BASE = '/com/imfw/hid/service'

    def __init__(self, bus, index, uuid, primary):
        self.path = self.PATH_BASE + str(index)
        self.bus = bus
        self.uuid = uuid
        self.primary = primary
        self.characteristics = []
        dbus.service.Object.__init__(self, bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {GATT_SERVICE_IFACE: {'UUID': dbus.String(self.uuid), 'Primary': dbus.Boolean(self.primary), 'Characteristics': dbus.Array([c.get_path() for c in self.characteristics], signature='o')}}

    def add_characteristic(self, characteristic):
        self.characteristics.append(characteristic)

    def get_characteristics(self):
        return self.characteristics

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface):
        if interface != GATT_SERVICE_IFACE:
            raise InvalidArgsException()
        return self.get_properties()[GATT_SERVICE_IFACE]

class Characteristic(dbus.service.Object):

    def __init__(self, bus, index, uuid, flags, service):
        self.path = service.path + '/char' + str(index)
        self.bus = bus
        self.uuid = uuid
        self.flags = flags
        self.service = service
        self.descriptors = []
        dbus.service.Object.__init__(self, bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {GATT_CHRC_IFACE: {'Service': self.service.get_path(), 'UUID': dbus.String(self.uuid), 'Flags': dbus.Array(self.flags, signature='s'), 'Descriptors': dbus.Array([d.get_path() for d in self.descriptors], signature='o')}}

    def add_descriptor(self, descriptor):
        self.descriptors.append(descriptor)

    def get_descriptors(self):
        return self.descriptors

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface):
        if interface != GATT_CHRC_IFACE:
            raise InvalidArgsException()
        return self.get_properties()[GATT_CHRC_IFACE]

    @dbus.service.method(GATT_CHRC_IFACE, in_signature='a{sv}', out_signature='ay')
    def ReadValue(self, options):
        raise NotSupportedException()

    @dbus.service.method(GATT_CHRC_IFACE, in_signature='aya{sv}')
    def WriteValue(self, value, options):
        raise NotSupportedException()

    @dbus.service.method(GATT_CHRC_IFACE)
    def StartNotify(self):
        raise NotSupportedException()

    @dbus.service.method(GATT_CHRC_IFACE)
    def StopNotify(self):
        raise NotSupportedException()

    @dbus.service.signal(DBUS_PROP_IFACE, signature='sa{sv}as')
    def PropertiesChanged(self, interface, changed, invalidated):
        pass

class Descriptor(dbus.service.Object):

    def __init__(self, bus, index, uuid, flags, characteristic):
        self.path = characteristic.path + '/desc' + str(index)
        self.bus = bus
        self.uuid = uuid
        self.flags = flags
        self.characteristic = characteristic
        dbus.service.Object.__init__(self, bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {GATT_DESC_IFACE: {'Characteristic': self.characteristic.get_path(), 'UUID': dbus.String(self.uuid), 'Flags': dbus.Array(self.flags, signature='s')}}

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface):
        if interface != GATT_DESC_IFACE:
            raise InvalidArgsException()
        return self.get_properties()[GATT_DESC_IFACE]

    @dbus.service.method(GATT_DESC_IFACE, in_signature='a{sv}', out_signature='ay')
    def ReadValue(self, options):
        raise NotSupportedException()

class HIDService(Service):
    UUID = '00001812-0000-1000-8000-00805f9b34fb'

    def __init__(self, bus, index):
        super().__init__(bus, index, self.UUID, True)

        # Keep this exact order aligned with the previously verified iOS-working
        # implementation. Some iOS versions appear to initialize HOGP devices
        # differently when Boot Mouse is missing or the characteristic layout
        # changes substantially.
        self.add_characteristic(HIDInformationCharacteristic(bus, 0, self))
        self.add_characteristic(ReportMapCharacteristic(bus, 1, self))
        self.add_characteristic(HIDControlPointCharacteristic(bus, 2, self))
        global protocol_mode_char
        protocol_mode_char = ProtocolModeCharacteristic(bus, 3, self)
        self.add_characteristic(protocol_mode_char)

        global mouse_report_char, boot_mouse_char, keyboard_report_char, consumer_report_char
        mouse_report_char = MouseInputReportCharacteristic(bus, 4, self)
        boot_mouse_char = BootMouseInputReportCharacteristic(bus, 5, self)
        keyboard_report_char = KeyboardInputReportCharacteristic(bus, 6, self)
        consumer_report_char = ConsumerControlReportCharacteristic(bus, 7, self)

        self.add_characteristic(mouse_report_char)
        self.add_characteristic(boot_mouse_char)
        self.add_characteristic(keyboard_report_char)
        self.add_characteristic(consumer_report_char)

class ProtocolModeCharacteristic(Characteristic):
    UUID = '00002a4e-0000-1000-8000-00805f9b34fb'

    def __init__(self, bus, index, service):
        super().__init__(bus, index, self.UUID, ['read', 'write-without-response'], service)
        self.value = byte_array([1])

    def ReadValue(self, options):
        return self.value

    def WriteValue(self, value, options):
        if value:
            self.value = byte_array([int(value[0])])
            log_info(f'Protocol mode set to {int(value[0])}')

class ReportMapCharacteristic(Characteristic):
    UUID = '00002a4b-0000-1000-8000-00805f9b34fb'

    def __init__(self, bus, index, service):
        super().__init__(bus, index, self.UUID, ['read'], service)
        self.value = byte_array(REPORT_MAP)

    def ReadValue(self, options):
        return self.value

class HIDInformationCharacteristic(Characteristic):
    UUID = '00002a4a-0000-1000-8000-00805f9b34fb'

    def __init__(self, bus, index, service):
        super().__init__(bus, index, self.UUID, ['read'], service)
        # bcdHID 1.11, country code 0, Normally Connectable flag only.
        self.value = byte_array([0x11, 0x01, 0x00, 0x02])

    def ReadValue(self, options):
        return self.value

class HIDControlPointCharacteristic(Characteristic):
    UUID = '00002a4c-0000-1000-8000-00805f9b34fb'

    def __init__(self, bus, index, service):
        super().__init__(bus, index, self.UUID, ['write-without-response'], service)

    def WriteValue(self, value, options):
        log_info(f'HID Control Point write: {[int(x) for x in value]}')

class MouseInputReportCharacteristic(Characteristic):
    UUID = '00002a4d-0000-1000-8000-00805f9b34fb'

    def __init__(self, bus, index, service):
        super().__init__(bus, index, self.UUID, ['read', 'notify'], service)
        self.value = byte_array([0, 0, 0, 0])
        self.notifying = False
        self.add_descriptor(ReportReferenceDescriptor(bus, 0, self, 1, 1))

    def ReadValue(self, options):
        return self.value

    def StartNotify(self):
        if self.notifying:
            return
        self.notifying = True
        log_info('iPhone subscribed to mouse input report.')

    def StopNotify(self):
        if not self.notifying:
            return
        self.notifying = False
        log_info('iPhone unsubscribed from mouse input report.')

    def send_mouse(self, buttons, dx, dy, wheel):
        buttons = int(buttons) & 7
        dx = clamp_i8(dx)
        dy = clamp_i8(dy)
        wheel = clamp_i8(wheel)
        self.value = byte_array([buttons, dx & 255, dy & 255, wheel & 255])
        mode = 1
        if protocol_mode_char is not None and protocol_mode_char.value:
            mode = int(protocol_mode_char.value[0])

        sent = False
        # Protocol Mode 0 is Boot Protocol; 1 is Report Protocol. Never emit the
        # same motion through both characteristics because iOS may subscribe to
        # both and otherwise apply every movement twice.
        if mode == 0 and boot_mouse_char is not None and boot_mouse_char.notifying:
            boot_mouse_char.send_boot(buttons, dx, dy, wheel)
            sent = True
        elif mode != 0 and self.notifying:
            self.PropertiesChanged(GATT_CHRC_IFACE, {'Value': self.value}, [])
            sent = True
            log_info(f'sent: buttons={buttons} dx={dx} dy={dy} wheel={wheel}')
        elif self.notifying:
            self.PropertiesChanged(GATT_CHRC_IFACE, {'Value': self.value}, [])
            sent = True
        elif boot_mouse_char is not None and boot_mouse_char.notifying:
            boot_mouse_char.send_boot(buttons, dx, dy, wheel)
            sent = True

        if not sent:
            log_info('mouse report dropped because the active mouse report is not subscribed')

class BootMouseInputReportCharacteristic(Characteristic):
    UUID = BOOT_MOUSE_INPUT_UUID

    def __init__(self, bus, index, service):
        super().__init__(bus, index, self.UUID, ['read', 'notify'], service)
        # Match the verified working implementation, including its wheel byte.
        self.value = byte_array([0, 0, 0, 0])
        self.notifying = False

    def ReadValue(self, options):
        return self.value

    def StartNotify(self):
        if self.notifying:
            return
        self.notifying = True
        log_info('iPhone subscribed to BOOT mouse input report.')

    def StopNotify(self):
        if not self.notifying:
            return
        self.notifying = False
        log_info('iPhone unsubscribed from BOOT mouse input report.')

    def send_boot(self, buttons, dx, dy, wheel):
        buttons = int(buttons) & 7
        dx = clamp_i8(dx)
        dy = clamp_i8(dy)
        wheel = clamp_i8(wheel)
        self.value = byte_array([buttons, dx & 255, dy & 255, wheel & 255])
        if not self.notifying:
            return False
        self.PropertiesChanged(GATT_CHRC_IFACE, {'Value': self.value}, [])
        log_info(f'boot sent: buttons={buttons} dx={dx} dy={dy} wheel={wheel}')
        return True

class KeyboardInputReportCharacteristic(Characteristic):
    UUID = '00002a4d-0000-1000-8000-00805f9b34fb'

    def __init__(self, bus, index, service):
        super().__init__(bus, index, self.UUID, ['read', 'notify'], service)
        self.value = byte_array([0, 0, 0, 0, 0, 0, 0, 0])
        self.notifying = False
        self.add_descriptor(ReportReferenceDescriptor(bus, 0, self, 2, 1))

    def ReadValue(self, options):
        return self.value

    def StartNotify(self):
        if self.notifying:
            return
        self.notifying = True
        log_info('iPhone subscribed to keyboard input report.')

    def StopNotify(self):
        if not self.notifying:
            return
        self.notifying = False
        log_info('iPhone unsubscribed from keyboard input report.')

    def send_keyboard(self, modifier, keys):
        modifier = int(modifier) & 255
        keys = [int(k) & 255 for k in keys[:6]]
        while len(keys) < 6:
            keys.append(0)
        self.value = byte_array([modifier, 0] + keys)
        if not self.notifying:
            log_info(f'not subscribed, dropped keyboard: modifier={modifier} keys={keys}')
            return
        self.PropertiesChanged(GATT_CHRC_IFACE, {'Value': self.value}, [])
        log_info(f'sent keyboard: modifier={modifier} keys={keys}')

class ConsumerControlReportCharacteristic(Characteristic):
    UUID = '00002a4d-0000-1000-8000-00805f9b34fb'

    def __init__(self, bus, index, service):
        super().__init__(bus, index, self.UUID, ['read', 'notify'], service)
        self.value = byte_array([0, 0])
        self.notifying = False
        self.add_descriptor(ReportReferenceDescriptor(bus, 0, self, 3, 1))

    def ReadValue(self, options):
        return self.value

    def StartNotify(self):
        if self.notifying:
            return
        self.notifying = True
        log_info('iPhone subscribed to consumer control input report.')

    def StopNotify(self):
        if not self.notifying:
            return
        self.notifying = False
        log_info('iPhone unsubscribed from consumer control input report.')

    def send_consumer(self, usage):
        usage = int(usage) & 65535
        self.value = byte_array([usage & 255, usage >> 8 & 255])
        if not self.notifying:
            log_info(f'not subscribed, dropped consumer: usage=0x{usage:04x}')
            return
        self.PropertiesChanged(GATT_CHRC_IFACE, {'Value': self.value}, [])
        log_info(f'sent consumer: usage=0x{usage:04x}')

class ReportReferenceDescriptor(Descriptor):
    UUID = '00002908-0000-1000-8000-00805f9b34fb'

    def __init__(self, bus, index, characteristic, report_id, report_type):
        super().__init__(bus, index, self.UUID, ['read'], characteristic)
        self.value = byte_array([report_id, report_type])

    def ReadValue(self, options):
        return self.value

class BatteryService(Service):
    UUID = BATTERY_SERVICE_UUID

    def __init__(self, bus, index):
        super().__init__(bus, index, self.UUID, True)
        self.add_characteristic(BatteryLevelCharacteristic(bus, 0, self))

class BatteryLevelCharacteristic(Characteristic):
    UUID = BATTERY_LEVEL_UUID

    def __init__(self, bus, index, service):
        super().__init__(bus, index, self.UUID, ['read'], service)
        self.value = byte_array([100])

    def ReadValue(self, options):
        return self.value

class Advertisement(dbus.service.Object):
    PATH_BASE = '/com/imfw/hid/advertisement'

    def __init__(self, bus, index):
        self.path = self.PATH_BASE + str(index)
        self.ad_type = 'peripheral'
        self.local_name = 'My BLE Mouse'
        self.service_uuids = [HIDService.UUID]
        self.appearance = dbus.UInt16(962)
        dbus.service.Object.__init__(self, bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {LE_ADVERTISEMENT_IFACE: {'Type': self.ad_type, 'ServiceUUIDs': dbus.Array(self.service_uuids, signature='s'), 'LocalName': dbus.String(self.local_name), 'Appearance': self.appearance, 'Includes': dbus.Array(['tx-power'], signature='s')}}

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface):
        if interface != LE_ADVERTISEMENT_IFACE:
            raise InvalidArgsException()
        return self.get_properties()[LE_ADVERTISEMENT_IFACE]

    @dbus.service.method(LE_ADVERTISEMENT_IFACE, in_signature='', out_signature='')
    def Release(self):
        log_info('Advertisement released.')
def dbus_to_python(value):
    """Convert dbus-python values into JSON-safe Python values."""
    if isinstance(value, dbus.Dictionary):
        return {str(k): dbus_to_python(v) for k, v in value.items()}
    if isinstance(value, (dbus.Array, list, tuple)):
        return [dbus_to_python(v) for v in value]
    if isinstance(value, dbus.ObjectPath):
        return str(value)
    if isinstance(value, dbus.String):
        return str(value)
    if isinstance(value, dbus.Boolean):
        return bool(value)
    if isinstance(value, (dbus.Byte, dbus.Int16, dbus.UInt16, dbus.Int32, dbus.UInt32, dbus.Int64, dbus.UInt64)):
        return int(value)
    if isinstance(value, dbus.Double):
        return float(value)
    return value


def normalize_uuid(value):
    return str(value or '').strip().lower()


def decode_ams_text(values):
    return bytes(int(v) & 0xFF for v in values).decode('utf-8', errors='replace').rstrip('\x00')


AMS_ENTITY_NAMES = {0: 'player', 1: 'queue', 2: 'track'}
AMS_ATTRIBUTE_NAMES = {
    0: {0: 'name', 1: 'playback_info', 2: 'volume'},
    1: {0: 'index', 1: 'count', 2: 'shuffle_mode', 3: 'repeat_mode'},
    2: {0: 'artist', 1: 'album', 2: 'title', 3: 'duration'},
}
AMS_SUBSCRIPTIONS = (
    (0, (0, 1, 2)),
    (1, (0, 1, 2, 3)),
    (2, (0, 1, 2, 3)),
)
AMS_REMOTE_COMMANDS = {
    'play': 0,
    'pause': 1,
    'toggle': 2,
    'toggle_play_pause': 2,
    'next': 3,
    'next_track': 3,
    'previous': 4,
    'prev': 4,
    'previous_track': 4,
    'volume_up': 5,
    'volume_down': 6,
    'repeat': 7,
    'advance_repeat_mode': 7,
    'shuffle': 8,
    'advance_shuffle_mode': 8,
    'skip_forward': 9,
    'skip_backward': 10,
    'like': 11,
    'like_track': 11,
    'dislike': 12,
    'dislike_track': 12,
    'bookmark': 13,
    'bookmark_track': 13,
}
AMS_REMOTE_COMMAND_NAMES = {
    0: 'play', 1: 'pause', 2: 'toggle_play_pause', 3: 'next_track',
    4: 'previous_track', 5: 'volume_up', 6: 'volume_down',
    7: 'advance_repeat_mode', 8: 'advance_shuffle_mode',
    9: 'skip_forward', 10: 'skip_backward', 11: 'like_track',
    12: 'dislike_track', 13: 'bookmark_track',
}
PLAYBACK_STATE_NAMES = {
    0: 'paused', 1: 'playing', 2: 'rewinding', 3: 'fast-forwarding',
}
SHUFFLE_MODE_NAMES = {0: 'off', 1: 'one', 2: 'all'}
REPEAT_MODE_NAMES = {0: 'off', 1: 'one', 2: 'all'}


class AppleMediaServiceMonitor:
    """Discover and consume the iPhone Apple Media Service over the HID LE link."""

    def __init__(self, bus, rescan_seconds=2):
        self.bus = bus
        self.lock = threading.RLock()
        self.rescan_seconds = max(1, int(rescan_seconds))
        self.started = False
        self.rescan_source_id = 0
        self.setup_source_id = 0
        self.track_probe_source_id = 0
        self.signal_matches = []
        self.setup_in_progress = False
        self.track_probe_in_progress = False
        self.track_probe_count = 0
        self.setup_complete = False
        self.service_path = ''
        self.device_path = ''
        self.characteristics = {
            'remote_command': '',
            'entity_update': '',
            'entity_attribute': '',
        }
        self.characteristic_flags = {}
        self.entity_update_notifying = False
        self.remote_command_notifying = False
        self.supported_command_ids = set()
        self.values = {
            'player': {'name': '', 'playback_info': '', 'volume': ''},
            'queue': {'index': '', 'count': '', 'shuffle_mode': '', 'repeat_mode': ''},
            'track': {'artist': '', 'album': '', 'title': '', 'duration': ''},
        }
        self.playback = {
            'state_id': None,
            'state': 'unknown',
            'rate': 0.0,
            'elapsed_seconds': 0.0,
            'received_monotonic': 0.0,
        }
        self.last_nonempty_track = {}
        self.last_update_unix = 0.0
        self.entity_update_notification_count = 0
        self.remote_command_notification_count = 0
        self.last_entity_update_raw = []
        self.last_entity_update = {}
        self.last_track_probe_unix = 0.0
        self.last_track_probe_error = ''
        self.last_error = ''
        self.last_setup_message = ''
        self.pending_full_reads = set()
        self.known_remote_services = {}
        self.known_devices = {}
        self.last_discovery_signature = None

    def start(self):
        if self.started:
            return
        self.started = True
        self.signal_matches.append(self.bus.add_signal_receiver(
            self._interfaces_added,
            dbus_interface=DBUS_OM_IFACE,
            signal_name='InterfacesAdded',
            bus_name=BLUEZ_SERVICE_NAME,
            path='/',
        ))
        self.signal_matches.append(self.bus.add_signal_receiver(
            self._interfaces_removed,
            dbus_interface=DBUS_OM_IFACE,
            signal_name='InterfacesRemoved',
            bus_name=BLUEZ_SERVICE_NAME,
            path='/',
        ))
        # PropertiesChanged is emitted from each characteristic's own object
        # path, so this receiver intentionally has no path filter.
        self.signal_matches.append(self.bus.add_signal_receiver(
            self._properties_changed,
            dbus_interface=DBUS_PROP_IFACE,
            signal_name='PropertiesChanged',
            bus_name=BLUEZ_SERVICE_NAME,
            path_keyword='path',
        ))
        self.rescan_source_id = GLib.timeout_add_seconds(
            self.rescan_seconds, self._periodic_rescan
        )
        self.track_probe_source_id = GLib.timeout_add_seconds(
            2, self._periodic_track_probe
        )
        self.rescan('startup')
        log_info('[ams] monitor started; waiting for iPhone AMS on the existing LE connection')

    def stop(self):
        self.started = False
        for source_id in (
            self.rescan_source_id, self.setup_source_id, self.track_probe_source_id
        ):
            if source_id:
                try:
                    GLib.source_remove(source_id)
                except Exception:
                    pass
        self.rescan_source_id = 0
        self.setup_source_id = 0
        self.track_probe_source_id = 0
        for match in self.signal_matches:
            try:
                match.remove()
            except Exception:
                pass
        self.signal_matches.clear()

    def _periodic_rescan(self):
        if not self.started:
            return False
        self.rescan('periodic')
        return True

    def _periodic_track_probe(self):
        if not self.started:
            return False
        with self.lock:
            ready = (
                self.setup_complete
                and bool(self.characteristics.get('entity_attribute'))
                and not self.track_probe_in_progress
            )
            if ready:
                self.track_probe_in_progress = True
        if not ready:
            return True
        try:
            self.refresh_track(force=False, reason='periodic-probe')
        except Exception as exc:
            with self.lock:
                self.last_track_probe_error = str(exc)
            log_warning(f'[ams] periodic track probe failed: {exc}')
        finally:
            with self.lock:
                self.track_probe_in_progress = False
        return True

    def _schedule_rescan(self, reason='signal'):
        if not self.started:
            return

        def run():
            self.rescan(reason)
            return False

        GLib.idle_add(run)

    def _schedule_setup(self, delay_ms=0):
        if not self.started or self.setup_complete or self.setup_in_progress:
            return
        if self.setup_source_id:
            return

        def run():
            self.setup_source_id = 0
            self._ensure_setup()
            return False

        if delay_ms > 0:
            self.setup_source_id = GLib.timeout_add(delay_ms, run)
        else:
            self.setup_source_id = GLib.idle_add(run)

    def _managed_objects(self):
        manager_obj = self.bus.get_object(BLUEZ_SERVICE_NAME, '/')
        manager = dbus.Interface(manager_obj, DBUS_OM_IFACE)
        return manager.GetManagedObjects()

    def rescan(self, reason='manual'):
        if not self.started:
            return self.status()
        try:
            managed = self._managed_objects()
            services = []
            device_props = {}
            characteristic_props = {}
            known_remote_services = {}
            for raw_path, raw_interfaces in managed.items():
                path = str(raw_path)
                interfaces = dbus_to_python(raw_interfaces)
                if DEVICE_IFACE in interfaces:
                    device_props[path] = dict(interfaces[DEVICE_IFACE])
                service = interfaces.get(GATT_SERVICE_IFACE)
                if service and service.get('Device'):
                    known_remote_services[path] = {
                        'uuid': normalize_uuid(service.get('UUID')),
                        'device_path': str(service.get('Device', '')),
                        'primary': bool(service.get('Primary', False)),
                    }
                if service and normalize_uuid(service.get('UUID')) == AMS_SERVICE_UUID:
                    services.append((path, dict(service)))
                characteristic = interfaces.get(GATT_CHRC_IFACE)
                if characteristic:
                    characteristic_props[path] = dict(characteristic)

            with self.lock:
                self.known_remote_services = known_remote_services
                self.known_devices = {
                    path: {
                        'name': str(props.get('Name', props.get('Alias', ''))),
                        'alias': str(props.get('Alias', '')),
                        'connected': bool(props.get('Connected', False)),
                        'paired': bool(props.get('Paired', False)),
                        'trusted': bool(props.get('Trusted', False)),
                        'services_resolved': bool(props.get('ServicesResolved', False)),
                    }
                    for path, props in device_props.items()
                }

            selected = None
            for service_path, service in services:
                device_path = str(service.get('Device', ''))
                props = device_props.get(device_path, {})
                score = (
                    1 if bool(props.get('Connected')) else 0,
                    1 if bool(props.get('ServicesResolved')) else 0,
                    service_path,
                )
                if selected is None or score > selected[0]:
                    selected = (score, service_path, device_path)

            if selected is None:
                with self.lock:
                    had_service = bool(self.service_path)
                    self.service_path = ''
                    self.device_path = ''
                    self.characteristics = {
                        'remote_command': '',
                        'entity_update': '',
                        'entity_attribute': '',
                    }
                    self.characteristic_flags = {}
                    self.entity_update_notifying = False
                    self.remote_command_notifying = False
                    self.setup_complete = False
                signature = tuple(sorted((v['uuid'], v['device_path']) for v in known_remote_services.values()))
                if had_service:
                    log_info('[ams] service disappeared; waiting for iOS to publish it again')
                elif signature != self.last_discovery_signature:
                    uuids = sorted({v['uuid'] for v in known_remote_services.values()})
                    log_info(f'[ams] service not published yet; remote service UUIDs={uuids}')
                self.last_discovery_signature = signature
                return self.status()

            _, service_path, device_path = selected
            found = {
                'remote_command': '',
                'entity_update': '',
                'entity_attribute': '',
            }
            flags = {}
            notifying = {}
            for path, props in characteristic_props.items():
                if str(props.get('Service', '')) != service_path:
                    continue
                uuid = normalize_uuid(props.get('UUID'))
                role = None
                if uuid == AMS_REMOTE_COMMAND_UUID:
                    role = 'remote_command'
                elif uuid == AMS_ENTITY_UPDATE_UUID:
                    role = 'entity_update'
                elif uuid == AMS_ENTITY_ATTRIBUTE_UUID:
                    role = 'entity_attribute'
                if role:
                    found[role] = path
                    flags[path] = [str(v) for v in props.get('Flags', [])]
                    notifying[path] = bool(props.get('Notifying', False))

            with self.lock:
                changed_service = service_path != self.service_path
                changed_paths = found != self.characteristics
                self.service_path = service_path
                self.device_path = device_path
                self.characteristics = found
                self.characteristic_flags = flags
                self.entity_update_notifying = notifying.get(found['entity_update'], False)
                self.remote_command_notifying = notifying.get(found['remote_command'], False)
                if changed_service or changed_paths or not self.entity_update_notifying:
                    self.setup_complete = False
                self.last_error = ''

            if changed_service or changed_paths:
                log_info(
                    f"[ams] {reason}: service={service_path} device={device_path} "
                    f"characteristics={found}"
                )
            if found['entity_update']:
                self._schedule_setup(0)
            return self.status()
        except Exception as exc:
            message = str(exc)
            with self.lock:
                changed = message != self.last_error
                self.last_error = message
            if changed:
                log_warning(f'[ams] rescan failed: {message}')
            return self.status()

    def _get_characteristic(self, path):
        obj = self.bus.get_object(BLUEZ_SERVICE_NAME, path)
        return dbus.Interface(obj, GATT_CHRC_IFACE)

    def _read_notifying(self, path):
        if not path:
            return False
        try:
            obj = self.bus.get_object(BLUEZ_SERVICE_NAME, path)
            props = dbus.Interface(obj, DBUS_PROP_IFACE)
            return bool(props.Get(GATT_CHRC_IFACE, 'Notifying'))
        except Exception:
            return False

    def _start_notify(self, path, label):
        if not path:
            return False
        if self._read_notifying(path):
            return True
        try:
            self._get_characteristic(path).StartNotify()
            log_info(f'[ams] subscribed to {label} notifications')
            return True
        except dbus.exceptions.DBusException as exc:
            name = exc.get_dbus_name() or ''
            message = str(exc)
            if name.endswith('.InProgress') or 'already' in message.lower():
                return self._read_notifying(path)
            raise

    def _write(self, path, values, write_type='request'):
        if not path:
            raise RuntimeError('AMS characteristic is unavailable')
        options = dbus.Dictionary({'type': dbus.String(write_type)}, signature='sv')
        self._get_characteristic(path).WriteValue(byte_array(values), options)

    def _ensure_setup(self):
        with self.lock:
            if self.setup_complete or self.setup_in_progress or not self.started:
                return
            paths = dict(self.characteristics)
            self.setup_in_progress = True
        try:
            if not paths.get('entity_update'):
                raise RuntimeError('AMS Entity Update characteristic has not appeared yet')

            entity_ready = self._start_notify(paths['entity_update'], 'Entity Update')
            if not entity_ready:
                raise RuntimeError('Entity Update notifications are not active')

            remote_ready = False
            if paths.get('remote_command'):
                try:
                    remote_ready = self._start_notify(paths['remote_command'], 'Remote Command')
                except Exception as exc:
                    log_warning(f'[ams] Remote Command notification setup warning: {exc}')

            for entity_id, attribute_ids in AMS_SUBSCRIPTIONS:
                self._write(paths['entity_update'], [entity_id, *attribute_ids], 'request')
                log_info(
                    f'[ams] registered entity {entity_id} attributes '
                    f'{list(attribute_ids)}'
                )

            with self.lock:
                self.entity_update_notifying = True
                self.remote_command_notifying = remote_ready
                self.setup_complete = True
                self.last_error = ''
                self.last_setup_message = 'AMS subscribed and attribute requests registered'
            log_info('[ams] setup complete; metadata notifications are active')
        except Exception as exc:
            message = str(exc)
            with self.lock:
                self.setup_complete = False
                self.last_error = message
                self.last_setup_message = message
            log_warning(f'[ams] setup not ready: {message}')
            retry = True
        else:
            retry = False
        finally:
            with self.lock:
                self.setup_in_progress = False
        if retry:
            self._schedule_setup(1500)

    def _interfaces_added(self, object_path, interfaces):
        path = str(object_path)
        names = {str(v) for v in interfaces.keys()}
        if (
            path.startswith(ADAPTER_PATH + '/dev_')
            and names.intersection({DEVICE_IFACE, GATT_SERVICE_IFACE, GATT_CHRC_IFACE})
        ):
            self._schedule_rescan('interfaces-added')

    def _interfaces_removed(self, object_path, interfaces):
        path = str(object_path)
        names = {str(v) for v in interfaces}
        with self.lock:
            relevant = (
                path == self.service_path
                or path == self.device_path
                or path in self.characteristics.values()
            )
        if relevant or names.intersection({DEVICE_IFACE, GATT_SERVICE_IFACE, GATT_CHRC_IFACE}):
            self._schedule_rescan('interfaces-removed')

    def _properties_changed(self, interface, changed, invalidated, path=None):
        path = str(path or '')
        interface = str(interface)
        changed = dbus_to_python(changed)
        if interface == DEVICE_IFACE:
            with self.lock:
                relevant = not self.device_path or path == self.device_path
            if relevant and any(k in changed for k in ('Connected', 'ServicesResolved', 'UUIDs')):
                self._schedule_rescan('device-properties')
            return
        if interface != GATT_CHRC_IFACE:
            return

        with self.lock:
            entity_path = self.characteristics.get('entity_update', '')
            remote_path = self.characteristics.get('remote_command', '')

        if path == entity_path:
            if 'Notifying' in changed:
                with self.lock:
                    self.entity_update_notifying = bool(changed['Notifying'])
                    if not self.entity_update_notifying:
                        self.setup_complete = False
                if not bool(changed['Notifying']):
                    self._schedule_setup(1000)
            if 'Value' in changed:
                self._handle_entity_update(changed['Value'])
        elif path == remote_path:
            if 'Notifying' in changed:
                with self.lock:
                    self.remote_command_notifying = bool(changed['Notifying'])
            if 'Value' in changed:
                self._handle_supported_commands(changed['Value'])

    def _handle_supported_commands(self, raw_value):
        command_ids = {int(v) & 0xFF for v in raw_value}
        with self.lock:
            self.supported_command_ids = command_ids
            self.remote_command_notification_count += 1
            self.last_update_unix = time.time()
        names = [AMS_REMOTE_COMMAND_NAMES.get(v, f'unknown_{v}') for v in sorted(command_ids)]
        log_info(f'[ams] supported remote commands: {names}')

    def _handle_entity_update(self, raw_value):
        data = [int(v) & 0xFF for v in raw_value]
        if len(data) < 3:
            log_warning(f'[ams] malformed Entity Update notification: {data}')
            return
        entity_id, attribute_id, flags = data[0], data[1], data[2]
        value = decode_ams_text(data[3:])
        with self.lock:
            self.entity_update_notification_count += 1
            self.last_entity_update_raw = list(data)
            self.last_entity_update = {
                'entity_id': entity_id,
                'attribute_id': attribute_id,
                'flags': flags,
                'value': value,
                'received_unix': time.time(),
            }
        self._apply_entity_value(entity_id, attribute_id, value, flags)
        if flags & 0x01:
            key = (entity_id, attribute_id)
            with self.lock:
                if key in self.pending_full_reads:
                    return
                self.pending_full_reads.add(key)
            GLib.idle_add(self._fetch_full_value, entity_id, attribute_id)

    def _read_entity_attribute(self, entity_id, attribute_id):
        with self.lock:
            path = self.characteristics.get('entity_attribute', '')
        if not path:
            raise RuntimeError('Entity Attribute characteristic is unavailable')
        self._write(path, [entity_id, attribute_id], 'request')
        values = self._get_characteristic(path).ReadValue(dbus_options())
        return decode_ams_text(values)

    def refresh_track(self, force=True, reason='manual'):
        # Entity Update remains the primary live path. This low-rate probe is a
        # fallback for BlueZ/iOS combinations that occasionally fail to deliver
        # subsequent PropertiesChanged signals after the initial AMS snapshot.
        title = self._read_entity_attribute(2, 2)
        with self.lock:
            previous_title = str(self.values['track'].get('title', ''))
            self.track_probe_count += 1
            periodic_full = self.track_probe_count % 8 == 0
        changed = title != previous_title
        full_refresh = bool(force or changed or not previous_title or periodic_full)
        self._apply_entity_value(2, 2, title, 0)

        refreshed = {'title': title}
        if full_refresh:
            for attribute_id, name in ((0, 'artist'), (1, 'album'), (3, 'duration')):
                try:
                    value = self._read_entity_attribute(2, attribute_id)
                except dbus.exceptions.DBusException as exc:
                    # AMS 0xA2 means the current attribute is absent. Keep an
                    # empty value rather than failing the whole refresh.
                    if '0xA2' in str(exc) or 'Absent Attribute' in str(exc):
                        value = ''
                    else:
                        raise
                self._apply_entity_value(2, attribute_id, value, 0)
                refreshed[name] = value

        now = time.time()
        with self.lock:
            self.last_track_probe_unix = now
            self.last_track_probe_error = ''
        if changed:
            log_info(
                f'[ams] track change detected by Entity Attribute probe: '
                f'{previous_title!r} -> {title!r}'
            )
        return {
            'reason': reason,
            'changed': changed,
            'full_refresh': full_refresh,
            'track': self._track_locked(),
            'values': refreshed,
            'refreshed_unix': now,
        }

    def _fetch_full_value(self, entity_id, attribute_id):
        key = (entity_id, attribute_id)
        try:
            value = self._read_entity_attribute(entity_id, attribute_id)
            self._apply_entity_value(entity_id, attribute_id, value, 0)
            log_info(
                f'[ams] loaded full value for entity={entity_id} attribute={attribute_id}'
            )
        except Exception as exc:
            log_warning(
                f'[ams] full-value read failed for entity={entity_id} '
                f'attribute={attribute_id}: {exc}'
            )
        finally:
            with self.lock:
                self.pending_full_reads.discard(key)
        return False

    def _apply_entity_value(self, entity_id, attribute_id, value, flags=0):
        entity_name = AMS_ENTITY_NAMES.get(entity_id)
        attribute_name = AMS_ATTRIBUTE_NAMES.get(entity_id, {}).get(attribute_id)
        if not entity_name or not attribute_name:
            log_info(
                f'[ams] ignored unknown entity/attribute: '
                f'{entity_id}/{attribute_id} value={value!r}'
            )
            return

        with self.lock:
            self.values[entity_name][attribute_name] = value
            self.last_update_unix = time.time()
            if entity_id == 0 and attribute_id == 1:
                parts = value.split(',', 2)
                try:
                    state_id = int(parts[0])
                except (ValueError, IndexError):
                    state_id = None
                try:
                    rate = float(parts[1])
                except (ValueError, IndexError):
                    rate = 0.0
                try:
                    elapsed = float(parts[2])
                except (ValueError, IndexError):
                    elapsed = 0.0
                self.playback = {
                    'state_id': state_id,
                    'state': PLAYBACK_STATE_NAMES.get(state_id, 'unknown'),
                    'rate': rate,
                    'elapsed_seconds': max(0.0, elapsed),
                    'received_monotonic': time.monotonic(),
                }
            track = self._track_locked()
            if any(str(track.get(k, '')).strip() for k in ('Title', 'Artist', 'Album')):
                self.last_nonempty_track = dict(track)

        truncated = bool(flags & 0x01)
        log_info(
            f'[ams] {entity_name}.{attribute_name}={value!r}'
            + (' (truncated)' if truncated else '')
        )

    def _track_locked(self):
        track = self.values['track']
        duration = self._to_float(track.get('duration'))
        duration_ms = int(duration * 1000) if duration is not None else None
        title = str(track.get('title', ''))
        artist = str(track.get('artist', ''))
        album = str(track.get('album', ''))
        return {
            'Title': title,
            'Artist': artist,
            'Album': album,
            'Duration': duration_ms,
            'DurationSeconds': duration,
            'title': title,
            'artist': artist,
            'album': album,
            'duration_seconds': duration,
        }

    @staticmethod
    def _to_int(value):
        try:
            return int(str(value))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _to_float(value):
        try:
            return float(str(value))
        except (TypeError, ValueError):
            return None

    def _current_elapsed_locked(self):
        elapsed = float(self.playback.get('elapsed_seconds') or 0.0)
        received = float(self.playback.get('received_monotonic') or 0.0)
        rate = float(self.playback.get('rate') or 0.0)
        if received > 0 and rate != 0:
            elapsed += max(0.0, time.monotonic() - received) * rate
        duration = self._to_float(self.values['track'].get('duration'))
        if duration is not None and duration >= 0:
            elapsed = min(elapsed, duration)
        return max(0.0, elapsed)

    def status(self):
        with self.lock:
            track = self._track_locked()
            elapsed = self._current_elapsed_locked()
            queue = self.values['queue']
            shuffle_id = self._to_int(queue.get('shuffle_mode'))
            repeat_id = self._to_int(queue.get('repeat_mode'))
            supported_ids = sorted(self.supported_command_ids)
            return {
                'enabled': self.started,
                'available': bool(self.service_path),
                'ready': bool(self.setup_complete),
                'source': 'apple-media-service',
                'transport': 'BLE',
                'service_uuid': AMS_SERVICE_UUID,
                'device_path': self.device_path,
                'service_path': self.service_path,
                'characteristics': dict(self.characteristics),
                'entity_update_notifying': self.entity_update_notifying,
                'remote_command_notifying': self.remote_command_notifying,
                'player_name': str(self.values['player'].get('name', '')),
                'status': str(self.playback.get('state', 'unknown')),
                'playback_state_id': self.playback.get('state_id'),
                'playback_rate': float(self.playback.get('rate') or 0.0),
                'elapsed_seconds': elapsed,
                'position_ms': int(elapsed * 1000),
                'volume': self._to_float(self.values['player'].get('volume')),
                'queue': {
                    'index': self._to_int(queue.get('index')),
                    'count': self._to_int(queue.get('count')),
                    'shuffle_mode_id': shuffle_id,
                    'shuffle_mode': SHUFFLE_MODE_NAMES.get(shuffle_id, 'unknown'),
                    'repeat_mode_id': repeat_id,
                    'repeat_mode': REPEAT_MODE_NAMES.get(repeat_id, 'unknown'),
                },
                'track': track,
                'last_nonempty_track': dict(self.last_nonempty_track),
                'supported_command_ids': supported_ids,
                'supported_commands': [
                    AMS_REMOTE_COMMAND_NAMES.get(v, f'unknown_{v}')
                    for v in supported_ids
                ],
                'cover_art': None,
                'cover_art_available': False,
                'last_update_unix': self.last_update_unix,
                'entity_update_notification_count': self.entity_update_notification_count,
                'remote_command_notification_count': self.remote_command_notification_count,
                'last_entity_update_raw': list(self.last_entity_update_raw),
                'last_entity_update': dict(self.last_entity_update),
                'track_probe_count': self.track_probe_count,
                'last_track_probe_unix': self.last_track_probe_unix,
                'last_track_probe_error': self.last_track_probe_error,
                'last_error': self.last_error,
                'last_setup_message': self.last_setup_message,
                'known_devices': dict(self.known_devices),
                'known_remote_services': dict(self.known_remote_services),
                'known_remote_service_uuids': sorted({
                    item.get('uuid', '')
                    for item in self.known_remote_services.values()
                    if item.get('uuid')
                }),
            }

    def command(self, action):
        action = str(action or '').strip().lower().replace('-', '_').replace(' ', '_')
        command_id = AMS_REMOTE_COMMANDS.get(action)
        if command_id is None:
            raise ValueError(f'unsupported AMS media action: {action}')
        with self.lock:
            path = self.characteristics.get('remote_command', '')
            supported = set(self.supported_command_ids)
            flags = set(self.characteristic_flags.get(path, []))
        if not path:
            raise RuntimeError('AMS Remote Command characteristic is unavailable')
        if supported and command_id not in supported:
            raise RuntimeError(
                f'AMS action {action!r} is not reported as supported by the active media app'
            )
        write_type = 'request' if 'write' in flags else 'command'
        self._write(path, [command_id], write_type)
        log_info(f'[ams] remote command sent: {action} ({command_id})')
        return {
            'action': action,
            'command_id': command_id,
            'write_type': write_type,
        }

MODIFIERS = {'ctrl': 1, 'control': 1, 'shift': 2, 'alt': 4, 'option': 4, 'gui': 8, 'win': 8, 'cmd': 8, 'command': 8, 'meta': 8, 'rctrl': 16, 'rshift': 32, 'ralt': 64, 'rgui': 128}
KEYS = {**{chr(ord('a') + i): 4 + i for i in range(26)}, '1': 30, '2': 31, '3': 32, '4': 33, '5': 34, '6': 35, '7': 36, '8': 37, '9': 38, '0': 39, 'enter': 40, 'return': 40, 'esc': 41, 'escape': 41, 'backspace': 42, 'delete': 76, 'tab': 43, 'space': 44, 'minus': 45, '-': 45, 'equal': 46, '=': 46, 'leftbracket': 47, '[': 47, 'rightbracket': 48, ']': 48, 'backslash': 49, '\\': 49, 'semicolon': 51, ';': 51, 'quote': 52, "'": 52, 'grave': 53, '`': 53, 'comma': 54, ',': 54, 'dot': 55, 'period': 55, '.': 55, 'slash': 56, '/': 56, 'left': 80, 'right': 79, 'up': 82, 'down': 81, 'home': 74, 'end': 77, 'pageup': 75, 'pagedown': 78}
for n in range(1, 13):
    KEYS[f'f{n}'] = 57 + n
CHAR_MAP = {}
for ch in 'abcdefghijklmnopqrstuvwxyz':
    CHAR_MAP[ch] = (0, KEYS[ch])
for ch in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
    CHAR_MAP[ch] = (MODIFIERS['shift'], KEYS[ch.lower()])
for ch, key in {'1': '1', '2': '2', '3': '3', '4': '4', '5': '5', '6': '6', '7': '7', '8': '8', '9': '9', '0': '0', ' ': 'space', '\n': 'enter', '\t': 'tab', '-': 'minus', '=': 'equal', '[': 'leftbracket', ']': 'rightbracket', '\\': 'backslash', ';': 'semicolon', "'": 'quote', '`': 'grave', ',': 'comma', '.': 'dot', '/': 'slash'}.items():
    CHAR_MAP[ch] = (0, KEYS[key])
for ch, key in {'!': '1', '@': '2', '#': '3', '$': '4', '%': '5', '^': '6', '&': '7', '*': '8', '(': '9', ')': '0', '_': 'minus', '+': 'equal', '{': 'leftbracket', '}': 'rightbracket', '|': 'backslash', ':': 'semicolon', '"': 'quote', '~': 'grave', '<': 'comma', '>': 'dot', '?': 'slash'}.items():
    CHAR_MAP[ch] = (MODIFIERS['shift'], KEYS[key])
CONSUMER_USAGES = {'volume_up': 233, 'volup': 233, 'vup': 233, 'volume_down': 234, 'voldown': 234, 'vdown': 234, 'mute': 226, 'play_pause': 205, 'playpause': 205, 'play': 205, 'pause': 205, 'next': 181, 'next_track': 181, 'prev': 182, 'previous': 182, 'previous_track': 182, 'stop': 183}

def parse_key_combo(spec):
    modifier = 0
    key = None
    for part in str(spec).replace('-', '+').split('+'):
        name = part.strip().lower()
        if not name:
            continue
        if name in MODIFIERS:
            modifier |= MODIFIERS[name]
        elif name in KEYS:
            key = KEYS[name]
        elif len(name) == 1 and name in CHAR_MAP:
            ch_mod, ch_key = CHAR_MAP[name]
            modifier |= ch_mod
            key = ch_key
        else:
            raise ValueError(f'unknown key: {part}')
    if key is None:
        raise ValueError('no non-modifier key in combo')
    return (modifier, key)

def tap_keyboard(modifier, key, hold_ms=50):
    keyboard_report_char.send_keyboard(modifier, [key])
    GLib.timeout_add(int(hold_ms), lambda: (keyboard_report_char.send_keyboard(0, []), False)[1])

def type_text(text, interval_ms=70, hold_ms=40):
    delay = 0
    for ch in str(text):
        if ch not in CHAR_MAP:
            log_info(f'skip unsupported char: {repr(ch)}')
            continue
        modifier, key = CHAR_MAP[ch]
        GLib.timeout_add(delay, lambda m=modifier, k=key: (keyboard_report_char.send_keyboard(m, [k]), False)[1])
        GLib.timeout_add(delay + hold_ms, lambda: (keyboard_report_char.send_keyboard(0, []), False)[1])
        delay += interval_ms
    return delay

def tap_consumer(usage, hold_ms=80):
    consumer_report_char.send_consumer(int(usage))
    GLib.timeout_add(int(hold_ms), lambda: (consumer_report_char.send_consumer(0), False)[1])

def release_all_inputs():
    global button_state
    button_state = 0
    try:
        if mouse_report_char:
            mouse_report_char.send_mouse(0, 0, 0, 0)
    except Exception as e:
        log_info(f'cleanup mouse release failed: {e}')
    try:
        if keyboard_report_char:
            keyboard_report_char.send_keyboard(0, [])
    except Exception as e:
        log_info(f'cleanup keyboard release failed: {e}')
    try:
        if consumer_report_char:
            consumer_report_char.send_consumer(0)
    except Exception as e:
        log_info(f'cleanup consumer release failed: {e}')

def sh(cmd, timeout=2, log=False):
    try:
        p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout)
        if log and p.stdout.strip():
            for line in p.stdout.strip().splitlines():
                log_info(f'[imfw-restore] {line}')
        return (p.returncode, p.stdout)
    except Exception as e:
        if log:
            log_info(f'[imfw-restore] command failed: {cmd}: {e}')
        return (999, str(e))

def windows_usbipd_detach():
    if not (ARGS and getattr(ARGS, 'usbipd_detach_on_quit', True)):
        return
    busid = getattr(ARGS, 'usbipd_busid', '1-10') if ARGS else '1-10'
    if not busid:
        return
    log_info(f'[imfw] trying to detach USB busid {busid} back to Windows...')
    commands = [f'powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "usbipd detach --busid {busid}"', f'/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "usbipd detach --busid {busid}"', f'cmd.exe /c usbipd detach --busid {busid}']
    for cmd in commands:
        rc, out = sh(cmd, timeout=8, log=True)
        if rc == 0:
            log_info('[imfw] usbipd detach complete; Bluetooth should return to Windows.')
            return
    log_info('[imfw] usbipd detach did not complete from WSL. Run on Windows if needed:')
    log_info(f'       usbipd detach --busid {busid}')

def restore_system_state():
    if ARGS and getattr(ARGS, 'no_restore_on_quit', False):
        return
    log_info('[imfw] restoring Bluetooth/HID system state...')
    release_all_inputs()
    try:
        if BUS is not None:
            adapter_obj = BUS.get_object(BLUEZ_SERVICE_NAME, ADAPTER_PATH)
            props = dbus.Interface(adapter_obj, DBUS_PROP_IFACE)
            props.Set(ADAPTER_IFACE, 'Discoverable', dbus.Boolean(False))
            props.Set(ADAPTER_IFACE, 'Pairable', dbus.Boolean(False))
            log_info('[imfw] adapter Discoverable/Pairable off')
    except Exception as e:
        log_info(f'[imfw] adapter D-Bus restore warning: {e}')
    pid_file = os.environ.get('IMFW_AGENT_PID_FILE', '/run/imfw-bluetooth-agent.pid')
    try:
        if os.path.exists(pid_file):
            with open(pid_file, 'r', encoding='utf-8') as f:
                pid = f.read().strip()
            if pid.isdigit():
                sh(f'kill {pid}')
                sh(f'kill -9 {pid}')
            os.remove(pid_file)
    except Exception as e:
        log_info(f'[imfw] agent pid cleanup warning: {e}')
    sh('pkill -f /run/imfw-bluetooth-agent.expect')
    sh('pkill -f /run/imfw-trust-device.py')
    sh('pkill -x bluetoothctl')
    log_info('[imfw] external bluetoothctl agent/helper stopped')
    sh('bluetoothctl disconnect', timeout=4)
    sh('bluetoothctl discoverable off', timeout=3)
    sh('bluetoothctl pairable off', timeout=3)
    sh('btmgmt discov off', timeout=3)
    sh('btmgmt connectable off', timeout=3)
    sh('btmgmt bondable off', timeout=3)
    sh('btmgmt power off', timeout=4)
    sh('btmgmt bredr on', timeout=4)
    sh('btmgmt le on', timeout=4)
    sh('hciconfig hci0 down', timeout=3)
    log_info('[imfw] controller reset: pairing closed, BR/EDR restored, hci0 down')
    if not (ARGS and getattr(ARGS, 'keep_bluetoothd_on_quit', False)):
        sh('pkill -x bluetoothd')
        sh('pkill -9 -x bluetoothd')
        log_info('[imfw] bluetoothd stopped')
    windows_usbipd_detach()
    log_info('[imfw] restore complete')

def schedule_quit():
    global shutdown_started
    if shutdown_started:
        return {'quitting': True, 'already_started': True}
    shutdown_started = True
    release_all_inputs()
    GLib.timeout_add(150, lambda: (MAINLOOP.quit(), False)[1])
    return {'quitting': True}

def register_app_cb():
    log_info('GATT HID application registered.')

def register_app_error_cb(error):
    log_error(f'Failed to register GATT application: {error}')
    if MAINLOOP:
        MAINLOOP.quit()

def register_ad_cb():
    log_info('Advertisement registered.')
    log_info('Open iPhone Bluetooth and connect to: My BLE Mouse')

def register_ad_error_cb(error):
    log_error(f'Failed to register advertisement: {error}')
    if MAINLOOP:
        MAINLOOP.quit()

def handle_command(line):
    global button_state
    parts = line.strip().split()
    if not parts:
        return True
    cmd = parts[0].lower()
    try:
        if cmd in ('quit', 'exit', 'shutdown'):
            schedule_quit()
            return False
        elif cmd == 'report' and len(parts) == 5:
            button_state = int(parts[1]) & 7
            mouse_report_char.send_mouse(
                button_state, int(parts[2]), int(parts[3]), int(parts[4])
            )
        elif cmd == 'move' and len(parts) == 3:
            # Legacy command: one report only. Queued/timer-based replay causes
            # the phone cursor to continue moving after the physical mouse stops.
            mouse_report_char.send_mouse(
                button_state, int(parts[1]), int(parts[2]), 0
            )
        elif cmd == 'holdmove' and len(parts) == 3:
            button_state = 1
            mouse_report_char.send_mouse(1, int(parts[1]), int(parts[2]), 0)
        elif cmd == 'wheel' and len(parts) == 2:
            mouse_report_char.send_mouse(button_state, 0, 0, int(parts[1]))
        elif cmd == 'down':
            button_state = 1
            mouse_report_char.send_mouse(1, 0, 0, 0)
        elif cmd == 'up':
            button_state = 0
            mouse_report_char.send_mouse(0, 0, 0, 0)
        elif cmd == 'button' and len(parts) == 2:
            button_state = 1 if parts[1].lower() in ('1', 'true', 'yes', 'down', 'on') else 0
            mouse_report_char.send_mouse(button_state, 0, 0, 0)
        elif cmd == 'click':
            hold_ms = int(parts[1]) if len(parts) == 2 else 80
            button_state = 1
            mouse_report_char.send_mouse(1, 0, 0, 0)

            def release_click():
                global button_state
                button_state = 0
                mouse_report_char.send_mouse(0, 0, 0, 0)
                return False
            GLib.timeout_add(hold_ms, release_click)
        elif cmd == 'drag' and len(parts) in (3, 4):
            total_dx = int(parts[1])
            total_dy = int(parts[2])
            if len(parts) == 4:
                steps = max(1, int(parts[3]))
            else:
                steps = max(1, min(80, max(abs(total_dx), abs(total_dy)) // 20))
            step_dx = total_dx / steps
            step_dy = total_dy / steps
            button_state = 1
            mouse_report_char.send_mouse(1, 0, 0, 0)

            def send_drag_step(i=0, last_x=0, last_y=0):
                global button_state
                if i >= steps:
                    button_state = 0
                    mouse_report_char.send_mouse(0, 0, 0, 0)
                    return False
                cur_x = round((i + 1) * step_dx)
                cur_y = round((i + 1) * step_dy)
                dx = max(-127, min(127, cur_x - last_x))
                dy = max(-127, min(127, cur_y - last_y))
                mouse_report_char.send_mouse(1, dx, dy, 0)
                GLib.timeout_add(20, lambda: send_drag_step(i + 1, cur_x, cur_y))
                return False
            GLib.timeout_add(80, lambda: send_drag_step(0, 0, 0))
        elif cmd == 'corner':
            count = int(parts[1]) if len(parts) == 2 else 30
            for i in range(count):
                GLib.timeout_add(i * 10, lambda: (mouse_report_char.send_mouse(0, -127, -127, 0), False)[1])
        elif cmd == 'key' and len(parts) == 2:
            modifier, key = parse_key_combo(parts[1])
            tap_keyboard(modifier, key)
        elif cmd == 'combo' and len(parts) == 2:
            modifier, key = parse_key_combo(parts[1])
            tap_keyboard(modifier, key)
        elif cmd in ('text', 'type'):
            text = line.strip()[len(parts[0]):].lstrip()
            type_text(text)
        elif cmd == 'consumer' and len(parts) == 2:
            name = parts[1].lower()
            usage = CONSUMER_USAGES.get(name)
            if usage is None:
                usage = int(name, 16) if name.startswith('0x') else int(name)
            tap_consumer(usage)
        elif cmd in CONSUMER_USAGES:
            tap_consumer(CONSUMER_USAGES[cmd])
        elif cmd in ('ams', 'media'):
            log_info(AMS_MANAGER.status() if AMS_MANAGER else {'enabled': False})
        elif cmd == 'ams_rescan':
            log_info(AMS_MANAGER.rescan('stdin') if AMS_MANAGER else {'enabled': False})
        elif cmd in ('media_play', 'media_pause', 'media_toggle', 'media_next', 'media_previous', 'media_prev', 'volume_up', 'volume_down'):
            if not AMS_MANAGER:
                raise RuntimeError('AMS monitor is unavailable')
            log_info(AMS_MANAGER.command(cmd.removeprefix('media_')))
        elif cmd == 'status':
            log_info(tcp_status())
        else:
            log_warning('Unknown or malformed command')
    except Exception as e:
        log_error(f'command error: {e}')
    return True

def stdin_cb(fd, condition):
    if condition & GLib.IO_IN:
        line = sys.stdin.readline()
        if line:
            handle_command(line)
        return True
    if condition & GLib.IO_HUP:
        return False
    return True

def main_thread_call(func, *args, timeout=8):
    done = threading.Event()
    result = {}

    def wrapper():
        try:
            result['value'] = func(*args)
        except Exception as e:
            result['error'] = str(e)
            result['traceback'] = traceback.format_exc()
        finally:
            done.set()
        return False
    GLib.idle_add(wrapper)
    if not done.wait(timeout):
        raise TimeoutError('main thread command timeout')
    if 'error' in result:
        raise RuntimeError(result['error'])
    return result.get('value')

def recvall(conn, n):
    data = b''
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data

def read_json_frame(conn):
    header = recvall(conn, 4)
    if header is None:
        return None
    length = struct.unpack('>I', header)[0]
    if length <= 0 or length > 1024 * 1024:
        raise ValueError(f'invalid frame length: {length}')
    payload = recvall(conn, length)
    if payload is None:
        return None
    obj = json.loads(payload.decode('utf-8'))
    if not isinstance(obj, dict):
        raise ValueError('request is not a JSON object')
    return obj

def write_json_frame(conn, obj):
    data = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    conn.sendall(struct.pack('>I', len(data)) + data)

def tcp_status():
    mouse_notifying = bool(mouse_report_char and mouse_report_char.notifying)
    boot_notifying = bool(boot_mouse_char and boot_mouse_char.notifying)
    keyboard_notifying = bool(keyboard_report_char and keyboard_report_char.notifying)
    consumer_notifying = bool(consumer_report_char and consumer_report_char.notifying)
    ams_state = AMS_MANAGER.status() if AMS_MANAGER else {
        'enabled': False,
        'available': False,
        'ready': False,
        'source': 'apple-media-service',
    }
    return {
        "shutdown_started": shutdown_started,
        "button_state": button_state,
        "hid": {
            "mouse_report_notifying": mouse_notifying,
            "boot_mouse_notifying": boot_notifying,
            "keyboard_notifying": keyboard_notifying,
            "consumer_notifying": consumer_notifying,
            "input_subscription_ready": mouse_notifying or boot_notifying,
            "battery_level": 100,
            "hid_information": [0x11, 0x01, 0x00, 0x02],
        },
        "controller_transport": read_controller_transport_state(),
        "ams": ams_state,
    }

def request_to_line(req):
    cmd = str(req.get('cmd', '')).lower()
    if cmd == 'mouse_report':
        return (
            f"report {int(req.get('buttons', 0))} {int(req.get('dx', 0))} "
            f"{int(req.get('dy', 0))} {int(req.get('wheel', 0))}"
        )
    if cmd == 'move':
        return f"move {int(req.get('dx', 0))} {int(req.get('dy', 0))}"
    if cmd == 'holdmove':
        return f"holdmove {int(req.get('dx', 0))} {int(req.get('dy', 0))}"
    if cmd == 'wheel':
        return f"wheel {int(req.get('ticks', req.get('delta', 0)))}"
    if cmd in ('down', 'up', 'corner'):
        return cmd
    if cmd == 'button':
        return 'button true' if bool(req.get('down')) else 'button false'
    if cmd == 'click':
        return f"click {int(req.get('hold_ms', 80))}"
    if cmd == 'drag':
        dx = int(req.get('dx', 0))
        dy = int(req.get('dy', 0))
        steps = req.get('steps')
        return f'drag {dx} {dy}' if steps is None else f'drag {dx} {dy} {int(steps)}'
    if cmd == 'key':
        return f"key {req.get('key', '')}"
    if cmd == 'combo':
        return f"combo {req.get('keys', req.get('combo', ''))}"
    if cmd in ('text', 'type'):
        return 'text ' + str(req.get('text', req.get('value', '')))
    if cmd == 'consumer':
        return f"consumer {req.get('usage', req.get('key', ''))}"
    if cmd in CONSUMER_USAGES:
        return cmd
    if cmd in ('quit', 'shutdown', 'exit'):
        return 'quit'
    if cmd == 'raw':
        return str(req.get('line', ''))
    raise ValueError(f'unknown tcp cmd: {cmd}')

def handle_tcp_request(req):
    cmd = str(req.get('cmd', '')).lower()
    if cmd == 'status':
        return tcp_status()
    if cmd in ('ams_status', 'media_status'):
        return AMS_MANAGER.status() if AMS_MANAGER else {'enabled': False}
    if cmd in ('ams_rescan', 'media_rescan'):
        if not AMS_MANAGER:
            raise RuntimeError('AMS monitor is unavailable')
        return AMS_MANAGER.rescan('tcp-manual')
    if cmd in ('ams_refresh', 'media_refresh'):
        if not AMS_MANAGER:
            raise RuntimeError('AMS monitor is unavailable')
        return AMS_MANAGER.refresh_track(force=True, reason='tcp-manual')
    direct_actions = {
        'media_play': 'play',
        'media_pause': 'pause',
        'media_toggle': 'toggle_play_pause',
        'media_next': 'next_track',
        'media_previous': 'previous_track',
        'media_prev': 'previous_track',
        'media_volume_up': 'volume_up',
        'media_volume_down': 'volume_down',
        'media_repeat': 'advance_repeat_mode',
        'media_shuffle': 'advance_shuffle_mode',
        'media_skip_forward': 'skip_forward',
        'media_skip_backward': 'skip_backward',
        'media_like': 'like_track',
        'media_dislike': 'dislike_track',
        'media_bookmark': 'bookmark_track',
    }
    if cmd in direct_actions:
        if not AMS_MANAGER:
            raise RuntimeError('AMS monitor is unavailable')
        return AMS_MANAGER.command(direct_actions[cmd])
    if cmd in ('ams_command', 'media_command'):
        if not AMS_MANAGER:
            raise RuntimeError('AMS monitor is unavailable')
        return AMS_MANAGER.command(req.get('action', ''))
    line = request_to_line(req)
    handle_command(line)
    if line == 'quit':
        return {'line': line, 'quitting': True}
    return {'line': line}

def tcp_client_thread(conn, addr, token):
    log_info(f'TCP client connected: {addr}')
    authed = not bool(token)
    try:
        with conn:
            while not tcp_server_stop.is_set():
                req = read_json_frame(conn)
                if req is None:
                    break
                req_id = req.get('id')
                cmd = str(req.get('cmd', '')).lower()
                if not authed:
                    if cmd == 'auth' and req.get('token') == token:
                        authed = True
                        write_json_frame(conn, {'ok': True, 'id': req_id, 'result': {'auth': True}})
                    else:
                        write_json_frame(conn, {'ok': False, 'id': req_id, 'error': 'auth required'})
                    continue
                if cmd == 'auth':
                    write_json_frame(conn, {'ok': True, 'id': req_id, 'result': {'auth': True}})
                    continue
                try:
                    result = main_thread_call(handle_tcp_request, req)
                    write_json_frame(conn, {'ok': True, 'id': req_id, 'result': result or {}})
                    if cmd in ('quit', 'shutdown', 'exit'):
                        break
                except Exception as e:
                    write_json_frame(conn, {'ok': False, 'id': req_id, 'error': str(e)})
    except Exception as e:
        log_error(f'TCP client error {addr}: {e}')
    finally:
        log_info(f'TCP client disconnected: {addr}')

def tcp_server_thread(host, port, token):
    log_info(f'TCP server listening on {host}:{port} token_required={bool(token)}')
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, port))
    server.listen(8)
    server.settimeout(1.0)
    try:
        while not tcp_server_stop.is_set():
            try:
                conn, addr = server.accept()
            except socket.timeout:
                continue
            t = threading.Thread(target=tcp_client_thread, args=(conn, addr, token), daemon=True)
            t.start()
    finally:
        server.close()

def start_tcp_server(host, port, token):
    t = threading.Thread(target=tcp_server_thread, args=(host, port, token), daemon=True)
    t.start()
    return t

def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument('--host', default=os.environ.get('IMFW_BLE_HOST', '127.0.0.1'))
    p.add_argument('--port', type=int, default=int(os.environ.get('IMFW_BLE_PORT', '8765')))
    p.add_argument('--token', default=os.environ.get('IMFW_BLE_TOKEN', 'devtoken'))
    p.add_argument('-logPath', '--log-path', dest='log_path', default=os.environ.get('IMFW_LOG_PATH', '/var/log/imfw/backend.log'), help='File used for headless backend logs')
    p.add_argument('--no-auth', action='store_true')
    p.add_argument('--ams-rescan-seconds', type=int, default=int(os.environ.get('IMFW_AMS_RESCAN_SECONDS', '2')), help='Seconds between AMS service discovery retries')
    p.add_argument('--no-restore-on-quit', action='store_true')
    p.add_argument('--keep-bluetoothd-on-quit', action='store_true')
    p.add_argument('--usbipd-busid', default=os.environ.get('IMFW_USBIPD_BUSID', '1-10'))
    p.add_argument('--usbipd-detach-on-quit', dest='usbipd_detach_on_quit', action='store_true', default=True)
    p.add_argument('--no-usbipd-detach-on-quit', dest='usbipd_detach_on_quit', action='store_false')
    return p.parse_args()


def main():
    global MAINLOOP, BUS, GATT_MANAGER, AD_MANAGER, APP, ADV, ARGS, AMS_MANAGER
    ARGS = parse_args()
    setup_logging(ARGS.log_path)
    token = '' if ARGS.no_auth else ARGS.token
    require_le_only_controller()
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    BUS = dbus.SystemBus()
    APP = Application(BUS)
    ADV = Advertisement(BUS, 0)
    adapter_obj = BUS.get_object(BLUEZ_SERVICE_NAME, ADAPTER_PATH)
    GATT_MANAGER = dbus.Interface(adapter_obj, GATT_MANAGER_IFACE)
    AD_MANAGER = dbus.Interface(adapter_obj, LE_ADVERTISING_MANAGER_IFACE)
    GATT_MANAGER.RegisterApplication(APP.get_path(), dbus_options(), reply_handler=register_app_cb, error_handler=register_app_error_cb)
    AD_MANAGER.RegisterAdvertisement(ADV.get_path(), dbus_options(), reply_handler=register_ad_cb, error_handler=register_ad_error_cb)
    AMS_MANAGER = AppleMediaServiceMonitor(BUS, ARGS.ams_rescan_seconds)
    AMS_MANAGER.start()
    start_tcp_server(ARGS.host, ARGS.port, token)
    GLib.io_add_watch(sys.stdin, GLib.IO_IN | GLib.IO_HUP, stdin_cb)
    MAINLOOP = GLib.MainLoop()
    try:
        MAINLOOP.run()
    finally:
        tcp_server_stop.set()
        if AMS_MANAGER:
            AMS_MANAGER.stop()
        try:
            release_all_inputs()
        except Exception:
            pass
        try:
            if AD_MANAGER and ADV:
                AD_MANAGER.UnregisterAdvertisement(ADV.get_path())
                log_info('Advertisement unregistered.')
        except Exception as e:
            log_info(f'Advertisement unregister warning: {e}')
        try:
            if GATT_MANAGER and APP:
                GATT_MANAGER.UnregisterApplication(APP.get_path())
                log_info('GATT application unregistered.')
        except Exception as e:
            log_info(f'GATT unregister warning: {e}')
        if shutdown_started:
            restore_system_state()
if __name__ == '__main__':
    main()