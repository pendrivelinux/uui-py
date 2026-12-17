"""
uui_engine/distros.py — distro catalog data loader for UUI-Python.

Loads load_distros() / load_iso_sources() / match_distro_by_filename()
plus the module-level CATEGORIES/DISTROS/ISO_SOURCES globals built from
them. distros.json and iso_sources.json are diffed field-for-field
against UUI.nsi's own DistroList.nsh (all 131 real distro entries, all 7
SetISOFileNames fields) and kept byte-identical - see iso_resolver.py's
module docstring for more on the catalog data pipeline.

Deliberately Tk-free, like drives.py — this only loads/queries the
catalog; GUI-layer concerns (category icon glyphs, colors, listbox
rendering) are wired up separately by the GUI module.
"""

from __future__ import annotations

import fnmatch
import json
import re
import sys
from pathlib import Path
from typing import Optional, Tuple


# ── Paths ────────────────────────────────────────────────────────────────
# Same PyInstaller _MEIPASS / Nuitka --onefile handling as drives.py's
# _get_base_dir() (see that module's own comment for why _MEIPASS
# matters), duplicated here rather than imported, to keep this module
# independently usable without a hard dependency on drives.py.
def _get_base_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    # See drives.py's _get_base_dir() for the full explanation. Short
    # version: neither sys.argv[0] nor __compiled__.containing_dir point
    # at the --onefile extraction dir - both resolve to the original
    # exe's on-disk location instead. sys.modules["__main__"].__file__ is
    # what actually lands at the extraction root (uui_py.py is the entry
    # script and sits directly at that root, unlike this module which is
    # nested under uui_engine/).
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if main_file:
        return Path(main_file).resolve().parent
    return Path(sys.argv[0]).resolve().parent


BASE_DIR = _get_base_dir()


def load_distros() -> Tuple[dict, list]:
    """Load distros.json (expected alongside the script/exe). Returns
    (categories, distros); both empty if the file isn't present."""
    p = BASE_DIR / "distros.json"
    if p.exists():
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("categories", {}), data.get("distros", [])
    return {}, []


CATEGORIES, DISTROS = load_distros()


# ── Load iso_sources.json (separate from distros.json - see iso_resolver.py) ──
try:
    from . import iso_resolver
except ImportError:
    try:
        import iso_resolver  # type: ignore  # fallback for flat (non-package) layout
    except ImportError:
        iso_resolver = None


def load_iso_sources() -> dict:
    p = BASE_DIR / "iso_sources.json"
    if p.exists() and iso_resolver is not None:
        with open(p, encoding="utf-8") as f:
            return json.load(f).get("entries", {})
    return {}


ISO_SOURCES = load_iso_sources()


_CATCH_ALL_RE = re.compile(r"^\*+(\.[a-z0-9]+)?$")

# Windows installer ISOs have no fixed naming, so their distros.json entries use a
# bare "*.iso" (fine for the Browse filter). For detecting a file's distro from its
# name those catch-alls are skipped; these name checks recognise the usual
# Microsoft / Media Creation Tool names instead ("Win11_24H2_English_x64.iso",
# "Windows10.iso", "en-us_windows_11_consumer_editions_...iso").
_WINDOWS_NAME_HINTS = (
    (re.compile(r"(^|[^a-z])win(dows)?[ _.-]*11([^0-9]|$)"), "Windows 11 Installer ISO"),
    (re.compile(r"(^|[^a-z])win(dows)?[ _.-]*10([^0-9]|$)"), "Windows 10 Installer ISO"),
)


def _is_catch_all(pattern: str) -> bool:
    """'*.iso', '*.img', '*' - a pattern that matches any file of a type and so
    says nothing about which distro a file is."""
    return bool(_CATCH_ALL_RE.match(pattern.strip().lower()))


def match_distro_by_filename(filename: str) -> Optional[dict]:
    """Return the first distros.json entry whose ';'-separated glob
    `pattern` matches filename, or None if nothing matches. Pure/stateless
    so it can be reused for both a manual Browse flow and a queued/
    multi-file flow.

    Catch-all patterns ("*.iso") are skipped: they belong to entries like
    "Windows 11 Installer ISO" and "Try an Unlisted ISO/IMG" that accept any
    file in the Browse dialog, and matching them made every unrecognised ISO
    (Alpine, say) come out as a Windows 11 installer. Windows installers are
    recognised by name instead (_WINDOWS_NAME_HINTS)."""
    fname = filename.lower()
    for d in DISTROS:
        for pat in d.get("pattern", "").split(";"):
            pat = pat.strip().lower()
            if pat and not _is_catch_all(pat) and fnmatch.fnmatch(fname, pat):
                return d
    if fname.endswith(".iso"):
        for rx, name in _WINDOWS_NAME_HINTS:
            if rx.search(fname):
                d = distro_by_name(name)
                if d:
                    return d
    return None


def distro_by_name(name: str) -> Optional[dict]:
    """Exact-name lookup — the NSIS side keyed everything off $DistroName
    (UUI.nsi's Checker/SetISOFileNames flow), so this is the direct
    equivalent for the ported install/remove pipeline."""
    for d in DISTROS:
        if d.get("name") == name:
            return d
    return None


def category_label(cat: str) -> str:
    return CATEGORIES.get(cat, {}).get("label", cat)


def has_resolvable_source(name: str) -> bool:
    """True only if iso_sources.json has an entry for this distro AND
    that entry's resolver type is actually implemented. 71 of the 131
    entries are deliberately {"type": "unsupported", "reason": ...} -
    e.g. distros whose official distribution channel is a marketing page
    with no stable underlying path (see iso_resolver.py's own module
    docstring) - so a plain `distros.ISO_SOURCES.get(name)` truthiness
    check is NOT enough to gate a Download button: the dict itself is
    still non-empty for those 71, it just can't actually resolve to
    anything. Calling iso_resolver.resolve() on one of those raises
    ResolveError("No resolver implemented for type='unsupported'") -
    exactly the error a Download button should prevent the user from
    ever seeing, by simply not being clickable for that distro."""
    entry = ISO_SOURCES.get(name)
    return bool(entry) and entry.get("type") != "unsupported"


# Category used for the small set of distros that install as a bootable
# VHDX (Windows-To-Go style) instead of a plain ISO copy - currently just
# "Windows X-Lite" and "Phoenix LiteOS", both from the windowsxlite.com
# project. See is_windows_on_vhd() below for why this is the gating
# condition for that install mode, not a GUI checkbox.
WINDOWS_ON_VHD_CATEGORY = "Windows-On-VHD"


def is_windows_on_vhd(distro: Optional[dict]) -> bool:
    """True for distros.json entries in the Windows-On-VHD category.

    This is the ENTIRE gating condition for Windows-To-Go (bootable VHDX)
    install mode - there is no separate user-facing toggle. UUI.nsi's own
    InstallDistro.nsh only ever took that code path for two hardcoded
    distro names ("Phoenix LiteOS", "Windows X-Lite") - an allowlist tied
    to UUI's own catalog entries, not a general "any Windows ISO"
    capability, and not something the original ever exposed as a
    checkbox either. An earlier pass of this port had briefly turned it
    into a manual "Install as Windows To Go instead of a plain ISO copy"
    checkbox available for any Windows-looking ISO - reverted back to
    matching the original's actual behavior, just expressed through this
    distros.json category field instead of a second hardcoded name list
    living in the GUI, so a future third VHD-based distro only needs a
    catalog entry, not a code change here.

    See uui_engine/wintogo.py's module docstring for the install
    pipeline itself, which still independently re-verifies the chosen
    ISO actually contains install.wim/install.esd before doing anything -
    this function only decides which pipeline (plain ISO copy vs. VHD
    apply) a given distro selection routes to."""
    return bool(distro) and distro.get("cat") == WINDOWS_ON_VHD_CATEGORY
