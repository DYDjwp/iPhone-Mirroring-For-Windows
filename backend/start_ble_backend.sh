#!/usr/bin/env bash

set -Eeuo pipefail

TOKEN="${1:-devtoken}"
LOG_PATH="${2:-${IMFW_LOG_PATH:-/var/log/imfw/backend.log}}"

if [[ "$LOG_PATH" =~ ^[A-Za-z]:[\\/].* ]] && command -v wslpath >/dev/null 2>&1; then
    LOG_PATH="$(wslpath -u "$LOG_PATH")"
fi

mkdir -p "$(dirname "$LOG_PATH")"
touch "$LOG_PATH"
chmod 600 "$LOG_PATH"

exec >>"$LOG_PATH" 2>&1
HOST="${IMFW_BLE_HOST:-127.0.0.1}"
BLUETOOTH_NAME="${IMFW_BLUETOOTH_NAME:-IMFW}"
PORT="${IMFW_BLE_PORT:-8765}"
BACKEND="${IMFW_BLE_BACKEND:-/opt/imfw/imfw_ble_hid_backend.py}"
PAIRING_OPEN="${IMFW_PAIRING_OPEN:-1}"
AGENT_CAPABILITY="${IMFW_AGENT_CAPABILITY:-KeyboardDisplay}"
TRUST_EXISTING="${IMFW_TRUST_EXISTING:-1}"
BTD_LOG="${IMFW_BLUETOOTHD_LOG:-/var/log/imfw-bluetoothd.log}"
AGENT_LOG="${IMFW_AGENT_LOG:-/var/log/imfw-bluetooth-agent.log}"
AGENT_EXPECT="${IMFW_AGENT_EXPECT:-/run/imfw-bluetooth-agent.expect}"
AGENT_PID_FILE="${IMFW_AGENT_PID_FILE:-/run/imfw-bluetooth-agent.pid}"
TRUST_HELPER="${IMFW_TRUST_HELPER:-/run/imfw-trust-device.py}"

log() {
    printf '[imfw] %s\n' "$*"
}

fail() {
    printf '[imfw] ERROR: %s\n' "$*" >&2
    exit 1
}

require_command() {
    command -v "$1" >/dev/null 2>&1 || fail "Required command not found: $1"
}

stop_old_processes() {
    log "stopping old IMFW agent/backend processes..."

    if [[ -f "$AGENT_PID_FILE" ]]; then
        local old_pid
        old_pid="$(cat "$AGENT_PID_FILE" 2>/dev/null || true)"
        if [[ "$old_pid" =~ ^[0-9]+$ ]] && kill -0 "$old_pid" 2>/dev/null; then
            kill "$old_pid" 2>/dev/null || true
            sleep 0.3
            kill -9 "$old_pid" 2>/dev/null || true
        fi
        rm -f "$AGENT_PID_FILE"
    fi

    pkill -f '/run/imfw-bluetooth-agent.expect' 2>/dev/null || true
    pkill -x bluetoothctl 2>/dev/null || true
    pkill -f '/opt/imfw/imfw_ble_hid_backend.py' 2>/dev/null || true
}

cleanup_on_error() {
    local status=$?
    if (( status != 0 )); then
        log "startup failed; recent bluetoothd log:"
        tail -n 50 "$BTD_LOG" 2>/dev/null || true
        log "recent agent log:"
        tail -n 80 "$AGENT_LOG" 2>/dev/null || true
    fi
}
trap cleanup_on_error EXIT

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
    fail "Run this script as root, for example: sudo $0 devtoken"
fi

require_command python3
require_command bluetoothctl
require_command btmgmt
require_command expect
require_command pgrep
require_command pkill

[[ -f "$BACKEND" ]] || fail "BLE backend not found: $BACKEND"

log "starting D-Bus..."
service dbus start >/dev/null 2>&1 || true

BTD="$(command -v bluetoothd || true)"
if [[ -z "$BTD" && -x /usr/lib/bluetooth/bluetoothd ]]; then
    BTD="/usr/lib/bluetooth/bluetoothd"
fi
[[ -n "$BTD" ]] || fail "bluetoothd not found; install the bluez package"

stop_old_processes

log "stopping distro Bluetooth service and old bluetoothd..."
service bluetooth stop >/dev/null 2>&1 || true
pkill -x bluetoothd >/dev/null 2>&1 || true
sleep 0.5
pkill -9 -x bluetoothd >/dev/null 2>&1 || true

: >"$BTD_LOG"
log "starting bluetoothd with --experimental..."
"$BTD" --experimental --noplugin=sap >>"$BTD_LOG" 2>&1 &
BT_PID=$!
sleep 0.5
kill -0 "$BT_PID" >/dev/null 2>&1 || fail "bluetoothd exited immediately"

log "waiting for hci0 and checking GATT/advertising interfaces..."
python3 - <<'PY'
import sys
import time
import dbus

BLUEZ = "org.bluez"
ROOT = "/"
ADAPTER = "/org/bluez/hci0"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"

required_ifaces = {
    "org.bluez.Adapter1",
    "org.bluez.GattManager1",
    "org.bluez.LEAdvertisingManager1",
}

bus = dbus.SystemBus()
last_error = None
missing = sorted(required_ifaces)

for attempt in range(120):
    try:
        root_obj = bus.get_object(BLUEZ, ROOT)
        manager = dbus.Interface(root_obj, OM_IFACE)
        managed = manager.GetManagedObjects()

        interfaces = managed.get(dbus.ObjectPath(ADAPTER), {})
        names = {str(name) for name in interfaces.keys()}
        missing = sorted(required_ifaces - names)

        if not missing:
            adapter_obj = bus.get_object(BLUEZ, ADAPTER)
            dbus.Interface(adapter_obj, "org.bluez.GattManager1")
            dbus.Interface(adapter_obj, "org.bluez.LEAdvertisingManager1")
            print(
                f"[imfw] BlueZ adapter/GATT/advertising interfaces OK "
                f"after {attempt + 1} check(s)"
            )
            break

        last_error = RuntimeError(
            "interfaces not ready: " + ", ".join(missing)
        )
    except Exception as exc:
        last_error = exc

    time.sleep(0.25)
else:
    print("[imfw] hci0 interfaces did not become ready:", last_error)
    print("[imfw] still missing:", ", ".join(missing))

    try:
        root_obj = bus.get_object(BLUEZ, ROOT)
        manager = dbus.Interface(root_obj, OM_IFACE)
        managed = manager.GetManagedObjects()
        print("[imfw] BlueZ objects currently visible:")
        for path, interfaces in managed.items():
            if str(path).startswith("/org/bluez/hci"):
                print(" ", path, "=>", ", ".join(str(x) for x in interfaces.keys()))
    except Exception as exc:
        print("[imfw] diagnostic GetManagedObjects failed:", exc)

    sys.exit(3)
PY

log "configuring strict LE-only Bluetooth controller for HID + AMS..."
rfkill unblock bluetooth >/dev/null 2>&1 || true

btmgmt power off >/dev/null 2>&1 || true
btmgmt bredr off || fail "Could not disable BR/EDR"
btmgmt le on || fail "Could not enable LE"
btmgmt connectable on || fail "Could not enable connectable mode"
btmgmt bondable on || fail "Could not enable bondable mode"
btmgmt power on || fail "Could not power on controller"
btmgmt name "$BLUETOOTH_NAME" "$BLUETOOTH_NAME" >/dev/null 2>&1 \
    || log "warning: btmgmt could not set controller name"
bluetoothctl system-alias "$BLUETOOTH_NAME" >/dev/null 2>&1 \
    || fail "Could not set Bluetooth name to $BLUETOOTH_NAME"
log "Bluetooth name set to: $BLUETOOTH_NAME"

CONTROLLER_INFO="$(btmgmt info 2>&1)"
printf '%s\n' "$CONTROLLER_INFO"
CURRENT_SETTINGS="$(printf '%s\n' "$CONTROLLER_INFO" | sed -n 's/^[[:space:]]*[Cc]urrent settings:[[:space:]]*//p' | head -n 1 | tr '[:upper:]' '[:lower:]')"
[[ -n "$CURRENT_SETTINGS" ]] || fail "Could not read current controller settings"
case " $CURRENT_SETTINGS " in
    *" le "*) ;;
    *) fail "LE is not enabled: $CURRENT_SETTINGS" ;;
esac
case " $CURRENT_SETTINGS " in
    *" br/edr "*) fail "BR/EDR is still enabled: $CURRENT_SETTINGS" ;;
    *) ;;
esac
log "verified strict LE-only mode: $CURRENT_SETTINGS"

cat >"$TRUST_HELPER" <<'PY'
#!/usr/bin/env python3
import re
import sys
import time
import dbus

BLUEZ = "org.bluez"
DBUS_PROP = "org.freedesktop.DBus.Properties"
DEVICE_IFACE = "org.bluez.Device1"
ADAPTER_IFACE = "org.bluez.Adapter1"
ADAPTER_PATH = "/org/bluez/hci0"

if len(sys.argv) < 2:
    print("[imfw-trust] missing MAC address", flush=True)
    raise SystemExit(2)

mac = sys.argv[1].upper()
pairing_open = sys.argv[2] if len(sys.argv) >= 3 else "1"

if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", mac):
    print(f"[imfw-trust] invalid MAC: {mac}", flush=True)
    raise SystemExit(2)

path = ADAPTER_PATH + "/dev_" + mac.replace(":", "_")
bus = dbus.SystemBus()
last_error = None

for _ in range(40):
    try:
        obj = bus.get_object(BLUEZ, path)
        props = dbus.Interface(obj, DBUS_PROP)
        props.Set(DEVICE_IFACE, "Trusted", dbus.Boolean(True))
        trusted = bool(props.Get(DEVICE_IFACE, "Trusted"))
        print(f"[imfw-trust] {mac} Trusted={trusted}", flush=True)
        break
    except Exception as exc:
        last_error = exc
        time.sleep(0.25)
else:
    print(f"[imfw-trust] failed to trust {mac}: {last_error}", flush=True)
    raise SystemExit(1)

if pairing_open != "1":
    time.sleep(1.0)
    try:
        adapter_obj = bus.get_object(BLUEZ, ADAPTER_PATH)
        adapter_props = dbus.Interface(adapter_obj, DBUS_PROP)
        adapter_props.Set(ADAPTER_IFACE, "Discoverable", dbus.Boolean(False))
        adapter_props.Set(ADAPTER_IFACE, "Pairable", dbus.Boolean(False))
        print("[imfw-trust] new-device pairing closed", flush=True)
    except Exception as exc:
        print(f"[imfw-trust] warning: could not close pairing: {exc}", flush=True)
PY
chmod 700 "$TRUST_HELPER"

cat >"$AGENT_EXPECT" <<'EXPECT'
#!/usr/bin/expect -f

set timeout -1
set last_mac ""

set pairing_open "1"
if {[info exists env(IMFW_PAIRING_OPEN)]} {
    set pairing_open $env(IMFW_PAIRING_OPEN)
}

set agent_capability "KeyboardDisplay"
if {[info exists env(IMFW_AGENT_CAPABILITY)]} {
    set agent_capability $env(IMFW_AGENT_CAPABILITY)
}

set bluetooth_name "IMFW"
if {[info exists env(IMFW_BLUETOOTH_NAME)]} {
    set bluetooth_name $env(IMFW_BLUETOOTH_NAME)
}

set trust_helper "/run/imfw-trust-device.py"
if {[info exists env(IMFW_TRUST_HELPER)]} {
    set trust_helper $env(IMFW_TRUST_HELPER)
}

set agent_log "/var/log/imfw-bluetooth-agent.log"
if {[info exists env(IMFW_AGENT_LOG)]} {
    set agent_log $env(IMFW_AGENT_LOG)
}

log_user 1
spawn -noecho bluetoothctl

proc startup_command {command} {
    send -- "$command\r"
    after 350
}

startup_command "power on"
startup_command "system-alias $bluetooth_name"
startup_command "pairable on"
startup_command "discoverable-timeout 0"
startup_command "discoverable on"
startup_command "agent $agent_capability"
startup_command "default-agent"

expect {
    -re {(?i)\[CHG\][[:space:]]+Device[[:space:]]+([[:xdigit:]]{2}:[[:xdigit:]]{2}:[[:xdigit:]]{2}:[[:xdigit:]]{2}:[[:xdigit:]]{2}:[[:xdigit:]]{2})[[:space:]]+(Paired|Bonded):[[:space:]]+yes} {
        set last_mac [string toupper $expect_out(1,string)]
        puts "\n\[imfw-agent\] paired/bonded device detected: $last_mac"

        set cmd [format {"%s" "%s" "%s" >>"%s" 2>&1} $trust_helper $last_mac $pairing_open $agent_log]
        exec /bin/sh -c $cmd &
        exp_continue
    }

    -re {(?i)Device[[:space:]]+([[:xdigit:]]{2}:[[:xdigit:]]{2}:[[:xdigit:]]{2}:[[:xdigit:]]{2}:[[:xdigit:]]{2}:[[:xdigit:]]{2})} {
        set last_mac [string toupper $expect_out(1,string)]
        exp_continue
    }

    -re {(?i)\(yes/no\):} {
        if {$last_mac ne ""} {
            puts "\n\[imfw-agent\] yes for $last_mac"
        } else {
            puts "\n\[imfw-agent\] yes for pairing/service request"
        }
        send -- "yes\r"
        exp_continue
    }

    -re {(?i)(confirm passkey|authorize service|accept pairing).*yes/no} {
        send -- "yes\r"
        exp_continue
    }

    eof {
        puts "\[imfw-agent\] bluetoothctl exited"
        exit 1
    }

    timeout {
        exp_continue
    }
}
EXPECT
chmod 700 "$AGENT_EXPECT"

: >"$AGENT_LOG"
log "starting hidden persistent bluetoothctl default agent..."
IMFW_PAIRING_OPEN="$PAIRING_OPEN" \
IMFW_AGENT_CAPABILITY="$AGENT_CAPABILITY" \
IMFW_BLUETOOTH_NAME="$BLUETOOTH_NAME" \
IMFW_TRUST_HELPER="$TRUST_HELPER" \
IMFW_AGENT_LOG="$AGENT_LOG" \
    nohup "$(command -v expect)" "$AGENT_EXPECT" \
    >>"$AGENT_LOG" 2>&1 </dev/null &
AGENT_PID=$!
echo "$AGENT_PID" >"$AGENT_PID_FILE"
sleep 2.5

kill -0 "$AGENT_PID" >/dev/null 2>&1 || fail "bluetoothctl agent exited during startup"
pgrep -x bluetoothctl >/dev/null 2>&1 || fail "bluetoothctl child process is not running"

log "agent status excerpt:"
tail -n 40 "$AGENT_LOG" || true

if [[ "$TRUST_EXISTING" == "1" ]]; then
    log "checking already paired devices..."

    mapfile -t EXISTING_MACS < <(
        bluetoothctl devices Paired 2>/dev/null \
            | awk '/^Device[[:space:]]+[0-9A-Fa-f:]{17}[[:space:]]/ {print toupper($2)}'
    )

    if (( ${#EXISTING_MACS[@]} == 0 )); then
        mapfile -t EXISTING_MACS < <(
            bluetoothctl paired-devices 2>/dev/null \
                | awk '/^Device[[:space:]]+[0-9A-Fa-f:]{17}[[:space:]]/ {print toupper($2)}'
        )
    fi

    for mac in "${EXISTING_MACS[@]}"; do
        [[ -n "$mac" ]] || continue
        log "trusting existing device $mac via D-Bus"
        "$TRUST_HELPER" "$mac" "1" >>"$AGENT_LOG" 2>&1 || true
    done
fi

log "controller status:"
bluetoothctl show || true

log "starting BLE HID + Apple Media Service backend: $BACKEND"
log "AMS discovery and metadata subscription will start automatically after iPhone service discovery"
log "command endpoint: $HOST:$PORT"
export PYTHONUNBUFFERED=1
export IMFW_BLUETOOTH_NAME="$BLUETOOTH_NAME"

exec python3 "$BACKEND" \
    --host "$HOST" \
    --port "$PORT" \
    --token "$TOKEN" \
    --log-path "$LOG_PATH" \
    --ams-rescan-seconds "${IMFW_AMS_RESCAN_SECONDS:-2}"