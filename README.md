# Universal USB Installer (UUI Py)

**Universal USB Installer (UUI)** is a free, open-source bootable USB creator from PendriveLinux. Put Linux live systems, Windows installers and rescue tools on one USB drive, keep your changes with persistence, and add more ISOs whenever you like. UUI Py is the cross-platform version: one Python codebase that runs natively on Windows and Linux.

**Download and user guide: [pendrivelinux.com/universal-usb-installer-easy-as-1-2-3](https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/)**

<img src="https://pendrivelinux.com/wp-content/uploads/uui_py.webp" alt="UUI Py with a USB drive selected in step 1, CAINE chosen as the distribution in step 2, and its ISO downloading in step 3" width="440">

## Easy as 1, 2, 3

1. **Prepare your USB drive**: pick the drive. Disks with an operating system are hidden, and erasing one needs you to type ERASE.
2. **Choose a distro and its ISO**: pick from the list and browse to the ISO, or let UUI download it.
3. **Boot and pick**: start the computer from the drive and choose from the boot menu (UEFI and BIOS, Secure Boot included).

Then add more ISOs any time, with persistence for supported Linux distributions.

## Features

- Linux live USBs, Windows installers and rescue tools from ISO files
- Persistence for supported Linux distributions
- Add several ISOs at once, and manage what's installed
- Test boot the drive in a window without restarting
- Install [PendriveLinux OS](https://pendrivelinux.com/os/) next to your ISOs from the OS Image tab
- Windows and Linux, with built-in ISO downloads

## Screenshots

| Choose a distro | Add several ISOs at once |
|---|---|
| <img src="https://pendrivelinux.com/wp-content/uploads/UUI-Py-Choose-a-Distro.webp" alt="UUI Py step 2: choosing a distribution to add, with a Browse button for its ISO and a download option" width="360"> | <img src="https://pendrivelinux.com/wp-content/uploads/UUI_PY_Add_Multiple_ISO.webp" alt="UUI Py Add Multiple tab with several ISO files queued to be added to the USB drive" width="360"> |
| **Test boot without restarting** | **Prepare the drive your way** |
| <img src="https://pendrivelinux.com/wp-content/uploads/UUI_PY_Test_Boot_USB_Without_Restarting.webp" alt="UUI Py Test Boot starting the prepared USB drive in a QEMU virtual machine" width="360"> | <img src="https://pendrivelinux.com/wp-content/uploads/uui-prepare-drive.webp" alt="UUI Py Prepare / Update window with the storage filesystem, reserved space and Secure Boot options" width="360"> |

## Download

Get the latest UUI Py for Windows and Linux, with its release notes, from the [download section](https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/#download).

## Which tool?

| | Universal USB Installer | PendriveLinux Image Writer |
|---|---|---|
| What it does | Puts several ISOs on one drive, with a guided setup and a boot menu | Copies one image onto the whole drive, exactly |
| Best for | Windows installers, Linux ISOs and repair tools on one drive | PendriveLinux OS, Raspberry Pi and SD card images, a single Linux ISO |
| The drive afterwards | Room for more ISOs | Holds the image only |

Just one image to write? Use [PendriveLinux Image Writer](https://pendrivelinux.com/image-writer/) ([source on GitHub](https://github.com/pendrivelinux/image-writer)).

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

**On GitHub:** `.github/workflows/build.yml` runs the same scripts on every change to `main`, on every `v*` tag, and from **Actions > build > Run workflow**. Get the builds from the run's **Artifacts**: the **release** artifact holds all three with a `SHA256SUMS` file, ready to upload to pendrivelinux.com.

## Bug reports and feedback

This repository doesn't take issues or pull requests. For bug reports and feedback, please use the [official UUI page](https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/). More free tools at [pendrivelinux.com](https://pendrivelinux.com/).

## Credits and license

UUI is licensed under the GNU GPL v2 (see `license.txt` and `UUI-Copying.txt`). It uses the official, unmodified [Ventoy](https://github.com/ventoy/Ventoy) boot engine. Background and credits: `UUI-Readme.txt`.

Release notes: [CHANGELOG.md](CHANGELOG.md)
