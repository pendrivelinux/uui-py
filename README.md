# UUI Py (Universal USB Installer)

Bootable USB creator from [PendriveLinux](https://pendrivelinux.com), for Windows and Linux.

- `uui_py.py`: the app (UI)
- `uui_engine/`: non-UI code; keep it next to `uui_py.py`
- `UUI4Windows/`, `UUI4Linux/`: files the app copies to the drive, plus Windows tools
- `OS-side/`: PendriveLinux OS boot-stub and first-boot files
- `build-onefile.bat` / `build-standalone.bat`: Windows builds
- `build-onefile.sh` / `build-manylinux2014.sh`: Linux builds

Ventoy is downloaded at build time by `fetch_ventoy.py`, so its archives are not kept in the repo.

See `CHANGELOG.md` for release notes, `UUI-Readme.txt` for background, and `license.txt` / `UUI-Copying.txt` for licensing.
