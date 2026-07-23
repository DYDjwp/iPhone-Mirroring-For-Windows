# iPhone Mirroring for Windows (IMFW)

[![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D4)](https://www.microsoft.com/windows)
[![Python](https://img.shields.io/badge/python-3.12%2B-3776AB)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-GPL--3.0--or--later-blue)](LICENSE)

IMFW is an experimental, open-source iPhone mirroring and control application for Windows. It combines a modified UxPlay receiver with a native Windows interface and a BlueZ backend running in WSL 2.

It supports AirPlay screen mirroring, audio, mouse and keyboard input, media controls, screenshots, zoom, rotation-aware input, song status, and customizable hotkeys.

> [!WARNING]
> IMFW is still under active development. Expect bugs, hardware-specific behavior, and breaking changes.

## Features

- AirPlay mirroring from iPhone and iPad to Windows
- H.264 video decoding with selectable resolution and frame rate
- Low-latency and synchronized playback modes
- Mouse, keyboard, wheel, and media-control input over Bluetooth LE
- Portrait and landscape orientation handling
- Screenshots and adjustable zoom
- Customizable local hotkeys and key combinations
- Apple Media Service song metadata and playback controls
- Configurable UxPlay, MSYS2, WSL distribution, and screenshot paths
- File-based diagnostics for the receiver, decoder, and WSL backend

## How It Works

IMFW uses three main components:

1. **Windows application** — provides the interface, video decoding, input capture, hotkeys, screenshots, and diagnostics.
2. **Modified UxPlay receiver** — receives the AirPlay audio and video stream from the iPhone.
3. **WSL 2 BlueZ backend** — exposes Bluetooth LE HID and Apple Media Service functionality for mouse, keyboard, and media control.

The Windows application generates a random authentication token when starting the WSL backend. The same token is used by the local Windows client and the Linux backend.

## Requirements

### General

- Windows 10 or Windows 11, 64-bit
- An iPhone or iPad with AirPlay support
- The iPhone and Windows computer connected to the same local network
- A Bluetooth adapter that can be attached to WSL through `usbipd-win`
- Administrator access for Bluetooth USB binding and attachment

### Windows application

- Python 3.12 or newer recommended
- Git
- Dependencies listed in `requirements.txt`

### UxPlay receiver build

- [MSYS2](https://www.msys2.org/) using the UCRT64 environment
- CMake
- Ninja
- MinGW-w64 GCC
- OpenSSL and libplist development packages
- [Bonjour SDK for Windows](https://developer.apple.com/download/all/) for DNS-SD support

### Bluetooth backend

- WSL 2
- A Debian-based WSL distribution named `IMFW`
- [usbipd-win](https://github.com/dorssel/usbipd-win)
- BlueZ, D-Bus, Python D-Bus bindings, PyGObject, Expect, and related Linux utilities

---

## Installation from a Release

> [!NOTE]
> Version **1.0.0** will be released soon. Release builds are not available yet, so this installation method cannot currently be used. Please build IMFW from source for now.

This will be the recommended installation method for most users once the first release is available.

1. Open the repository's **Releases** page.
2. Download `IMFW.zip` from the latest release.
3. Extract the archive to a normal writable folder.
4. Run:

```bat
setup.bat
```

5. After setup finishes, start IMFW with:

```bat
run.bat
```

6. In **Path Settings**, select the WSL distribution named `IMFW` and verify the receiver and MSYS2 paths.
7. Click **Start WSL Backend**, then click **Start Receiver**.
8. On the iPhone, pair with the Bluetooth device named **IMFW** when input control is required.
9. Open Control Center, choose **Screen Mirroring**, and select **IMFW**.

---

## Building from Source

### 1. Clone the repository

Open PowerShell, Command Prompt, Git Bash, or an MSYS2 shell:

```bash
git clone https://github.com/DYDjwp/iPhone-Mirroring-For-Windows.git
cd iPhone-Mirroring-For-Windows
```

### 2. Prepare the MSYS2 UCRT64 toolchain

Open the **MSYS2 UCRT64** terminal and install the required build tools if they are not already installed:

```bash
pacman -Syu
pacman -S --needed \
  git \
  mingw-w64-ucrt-x86_64-gcc \
  mingw-w64-ucrt-x86_64-cmake \
  mingw-w64-ucrt-x86_64-ninja \
  mingw-w64-ucrt-x86_64-openssl \
  mingw-w64-ucrt-x86_64-libplist
```

Install the Bonjour SDK for Windows before configuring the receiver because this build enables DNS-SD.

### 3. Build the modified UxPlay receiver

From the repository's `UxPlay` directory, run:

```bash
cd UxPlay

cmake -S . -B build/receiver -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DIMFW_RECEIVER=ON \
  -DUSE_DNS_SD=ON \
  -DNO_MARCH_NATIVE=ON \
  -DNO_X11_DEPS=ON

cmake --build build/receiver --parallel
```

After a successful build, the receiver should be located under:

```text
UxPlay/build/receiver/
```

In IMFW, open **Path Settings** and select the generated receiver executable if it is not detected automatically.

### 4. Create the WSL distribution

Open an elevated PowerShell window and update WSL:

```powershell
wsl --update
wsl --set-default-version 2
```

Install a new Debian distribution named `IMFW`:

```powershell
wsl --install -d Debian --name IMFW
```

Confirm that it is running as WSL 2:

```powershell
wsl --list --verbose
```

If necessary:

```powershell
wsl --set-version IMFW 2
```

### 5. Install the Linux backend dependencies

Open the distribution:

```powershell
wsl -d IMFW
```

Inside Debian, run:

```bash
sudo apt update
sudo apt install -y \
  dbus \
  bluez \
  usbutils \
  kmod \
  procps \
  iproute2 \
  python3 \
  python3-dbus \
  python3-gi \
  rfkill \
  expect
```

Create the backend directory:

```bash
sudo mkdir -p /opt/imfw
```

Copy the two files from the repository's `backend` directory into `/opt/imfw`. Replace `/mnt/c/path/to/...` with the real Windows path to the cloned repository:

```bash
sudo cp /mnt/c/path/to/iPhone-Mirroring-For-Windows/backend/imfw_ble_hid_backend.py /opt/imfw/
sudo cp /mnt/c/path/to/iPhone-Mirroring-For-Windows/backend/start_ble_backend.sh /opt/imfw/

sudo chmod 755 /opt/imfw/imfw_ble_hid_backend.py
sudo chmod 755 /opt/imfw/start_ble_backend.sh
```

The final Linux layout should be:

```text
/opt/imfw/
├── imfw_ble_hid_backend.py
└── start_ble_backend.sh
```

### 6. Install the Windows Python dependencies and run

The simplest method is:

```bat
run.bat
```

`run.bat` creates a local virtual environment, installs or updates the packages from `requirements.txt`, and starts the application.

For a manual environment:

```bat
py -3.12 -m venv .venv_v5
.venv_v5\Scripts\python.exe -m pip install --upgrade pip
.venv_v5\Scripts\python.exe -m pip install -r requirements.txt
.venv_v5\Scripts\python.exe main.py
```

---

## Using IMFW

1. Start IMFW with `run.bat`.
2. Open **Path Settings**.
3. Verify the following values:
   - UxPlay receiver executable
   - MSYS2 installation path
   - WSL distribution: `IMFW`
   - Screenshot folder
4. Click **Start WSL Backend**.
5. Pair the iPhone with the Bluetooth device named **IMFW** if it has not already been paired.
6. Click **Start Receiver**.
7. On the iPhone, open Control Center → **Screen Mirroring** → **IMFW** and open Setting → Accessibility → Touch → AssistiveTouch on
8. Adjust resolution, latency mode, input sensitivity, zoom, and hotkeys as needed.

## Diagnostics

Runtime and diagnostic files are written under:

```text
diagnostics/
```

Important files may include:

```text
wsl_backend_runtime.log
ble_backend.log
uxplay_host_*.log
uxplay_host_*_decoder_stacks_*.log
```

When reporting a problem, include the relevant logs, the Windows version, the iPhone model and iOS version, the selected resolution, and whether the phone was in portrait or landscape orientation.

## Known Issues

- Some applications may have no audio during the first part of a video.
- Windows Bluetooth is temporarily unavailable while the Bluetooth adapter is attached to WSL. It becomes available again after the adapter is detached and Windows reclaims it.
- Mouse movement may behave incorrectly while the iPhone is in landscape orientation. Similar behavior was reproduced with a physical mouse on tested iPhone 14, iPhone 15, and iPhone 16 devices; the root cause is still unknown.
- `Ctrl+C` and `Ctrl+V` are currently not functional.
- Bluetooth, AirPlay, firewall, network, and driver behavior may vary between computers.

## Work in Progress

- Shared clipboard between iPhone and Windows
- Bluetooth-device migration from the Windows Bluetooth stack to BlueZ
- Native Windows Classic Bluetooth HID peripheral support to control iPhone without attaching the Bluetooth adapter to WSL through `usbipd-win`

## Contributing

Bug reports, logs, testing results, and pull requests are welcome. For useful bug reports, include clear reproduction steps and remove private information from diagnostic logs before uploading them.

## License

IMFW is licensed under the **GNU General Public License v3.0 or later**.

This project is based on and includes modified components from [UxPlay](https://github.com/FDH2/UxPlay). UxPlay and its bundled third-party components remain subject to their original licenses and copyright notices.

See [`LICENSE`](LICENSE) and the license files included with the relevant third-party components for details.

## Acknowledgements

- [UxPlay](https://github.com/FDH2/UxPlay)
- [BlueZ](http://www.bluez.org/)
- [usbipd-win](https://github.com/dorssel/usbipd-win)
- PySide6, PyAV, pywin32, and Zeroconf contributors

## Disclaimer

IMFW is an independent open-source project. It is not affiliated with, sponsored by, or endorsed by Apple Inc. AirPlay, iPhone, iPad, and Apple are trademarks of Apple Inc.