# UUI Py (Universal USB Installer)

**Universal USB Installer (UUI)** is a free bootable USB creator from [PendriveLinux](https://pendrivelinux.com). UUI Py is the cross-platform version: one Python codebase that runs natively on Windows and Linux.

Pick a distribution or ISO, pick a USB drive, and UUI makes it bootable (UEFI and BIOS).

**Official page and downloads:** [pendrivelinux.com/universal-usb-installer-easy-as-1-2-3](https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/)

## Features

- Linux live USBs, Windows installers and rescue tools from ISO files
- Persistence for supported Linux distributions
- Add several ISOs at once and manage what's installed
- Install [PendriveLinux OS](https://pendrivelinux.com/os/) from the OS Image tab
- Test boot the drive without restarting
- Drive safety: disks with an operating system are hidden, and erasing one requires typing ERASE

## Repository layout

| Path | What it is |
|---|---|
| `uui_py.py` | The app (UI) |
| `uui_engine/` | Non-UI code; keep it next to `uui_py.py` |
| `distros.json`, `iso_sources.json` | Distribution list and download sources |
| `UUI4Windows/` | Windows tools and files copied to the drive |
| `UUI4Linux/UUIFILES/` | Boot menu theme and files copied to the drive |
| `OS-side/` | PendriveLinux OS boot stub and first-boot service |
| `images/` | App icons |
| `build-*.bat`, `build-*.sh` | Build scripts |

## Running from source

Requires Python 3 with Tkinter. The build scripts list and install the other packages UUI uses.

```
python3 uui_py.py        # Linux
py uui_py.py             # Windows
```

UUI writes to disks, so it needs administrator (Windows) or root (Linux) rights.

## Building

- **Windows:** `build-onefile.bat` (single .exe) or `build-standalone.bat` (folder)
- **Linux:** `build-onefile.sh`, or `build-manylinux2014.sh` for the legacy build that runs on older distributions

Ventoy is downloaded at build time by `fetch_ventoy.py`, so it is not stored in this repository.

## Bug reports and feedback

This repository doesn't take issues or pull requests. For bug reports and feedback, please use the [official page](https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/).

## Credits and license

UUI is licensed under the GNU GPL v2 (see `license.txt` and `UUI-Copying.txt`). It uses the official, unmodified [Ventoy](https://github.com/ventoy/Ventoy) boot engine. Background and credits: `UUI-Readme.txt`.

Release notes: [CHANGELOG.md](CHANGELOG.md)
