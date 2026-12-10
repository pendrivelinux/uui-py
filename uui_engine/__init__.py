"""uui_engine — UI-framework-agnostic engine modules for UUI-Python.

Submodules:
  drives.py       — cross-platform drive detection/listing/status.
  distros.py      — distro catalog (distros.json/iso_sources.json)
                    loading and lookup.
  iso_resolver.py — resolves an iso_sources.json entry into a live
                    direct download URL.
  install.py      — ISO install/remove, Installed.txt, persistence.
  prepare.py      — Ventoy bootloader install/update.
  wipe.py         — full-disk wipe/reformat.
  testboot.py     — QEMU test-boot support.
  wintogo.py      — Windows-To-Go (bootable VHDX) install support.
"""
