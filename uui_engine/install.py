"""
uui_engine/install.py — ISO install/remove pipeline for UUI-Python.

Covers scan_installed()/scan_installed_details() (what is on the drive -
the drive's UUI/<category>/ folders are the record), sync_installed_txt()
(writes Installed.txt from that for the original UUI; never read to decide
anything), casper_label()/
backend_filename()/create_zero_filled_file(), run_install(),
_finalize_install_entry(), and run_remove(). This is the Python
equivalent of UUI.nsi's InstallDistro.nsh + RemoveDistro.nsh +
CasperScript.nsh, plus the Windows Auto-Download flow: run_download_iso()
calls iso_resolver.resolve() and streams the result straight onto the
drive, then joins the same _finalize_install_entry tail run_install()
uses.
"""

from __future__ import annotations
from .errlog import ignored

import json
import os
import queue
import re
import shutil
import subprocess
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import drives
from . import guard
from . import iso_resolver

IS_WINDOWS = drives.IS_WINDOWS
BASE_DIR = drives.BASE_DIR
TOOLS_DIR = drives.TOOLS_DIR

# A job's "done" message carries this rc when the user cancelled it. The caller
# passes body["cancelEvent"] (a threading.Event); the copy/download loops check
# it every chunk, delete the partial file and finish with this rc.
CANCELLED_RC = 130


class _Cancelled(Exception):
    pass


def _fmt_size(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def _rate_suffix(done: int, total: int, t0: float) -> str:
    """' - 42 MB/s - 1m 05s left' once there are a couple of seconds of data."""
    elapsed = time.monotonic() - t0
    if elapsed < 2 or done <= 0:
        return ""
    speed = done / elapsed
    out = f" - {speed / (1024 * 1024):.0f} MB/s"
    if total > done:
        eta = _format_eta((total - done) / speed)
        if eta:
            out += f" - {eta} left"
    return out


def _not_enough_space(dest_dir: Path, need: int, replacing: int = 0) -> str:
    """'' if the drive has room for `need` bytes (minus a file being replaced),
    else a user-facing error. Never blocks on a check that itself fails."""
    try:
        free = shutil.disk_usage(dest_dir).free
    except OSError:
        return ""
    need = max(0, need - replacing)
    if free >= need:
        return ""
    return (f"Not enough free space on the drive: {_fmt_size(need)} needed, "
            f"{_fmt_size(free)} free. Remove something first (Manage Installed tab).")


def _check_cancel(body: dict) -> None:
    ev = body.get("cancelEvent")
    if ev is not None and ev.is_set():
        raise _Cancelled()


def _call_cancellable(body: dict, fn, *args):
    """Run a blocking call (URL resolving) in a helper thread and wait for it
    in short slices, so Cancel is noticed within ~0.2 s instead of after the
    network timeout. If cancelled, the helper thread is abandoned (it's a
    daemon and ends by itself when its own timeout fires)."""
    box: dict = {}

    def run():
        try:
            box["value"] = fn(*args)
        except BaseException as exc:      # re-raised in the caller below
            box["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    while t.is_alive():
        t.join(0.2)
        _check_cancel(body)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _is_cancelled(body: dict) -> bool:
    ev = body.get("cancelEvent")
    return ev is not None and ev.is_set()


_ISO_LIKE_EXT = (".iso", ".img", ".vhd", ".vhdx", ".zip", ".gz", ".xz", ".zst", ".7z", ".bz2")


def _name_from_response(resp, url: str) -> str:
    """Best filename for a download: Content-Disposition first, else the last
    non-trivial path segment of the final URL (SourceForge ends its URLs in
    '/download', which is not a file name)."""
    cd = resp.headers.get("Content-Disposition", "") or ""
    m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)"?', cd, re.I)
    if m:
        name = urllib.parse.unquote(m.group(1).strip().strip('"'))
        name = os.path.basename(name.replace("\\", "/"))
        if name:
            return name
    parts = [urllib.parse.unquote(p) for p in urllib.parse.urlsplit(url).path.split("/") if p]
    while parts and parts[-1].lower() in ("download", "latest"):
        parts.pop()
    return parts[-1] if parts else ""


# ── Linux dd/mke2fs progress parsing ──────────────────────────────────────

def _format_eta(seconds: float) -> str:
    """Format a seconds count as a short human string ('45s', '3m 12s',
    '1h 05m'), or '' for a nonsensical/negative/NaN input."""
    if seconds != seconds or seconds < 0:  # NaN guard
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {sec}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


# Also captures dd's own transfer rate ("... copied, 12.3 s, 98.4 MB/s") so
# our progress label can show throughput and an ETA instead of just bytes -
# dd already computed the rate, no reason to make the user do the math.
_DD_BYTES_RE    = re.compile(r"^\s*(\d+)\s+bytes\b")
_DD_PROGRESS_RE = re.compile(
    r"^\s*(\d+)\s+bytes\b.*copied,\s*[\d.]+\s*s,\s*([\d.]+)\s*([kKmMgG]?)B/s")

def _make_dd_progress_callback(q: "queue.Queue", total_bytes: int,
                                label_prefix: str = "Copying",
                                pct_range: Tuple[int, int] = (0, 100)):
    """line_callback for sudo_script() that turns GNU dd's status=progress
    lines ("1234567890 bytes ... copied, 12 s, 98 MB/s") into proper
    {"type": "progress"} messages instead of raw log text, computing a
    percentage against a known total size plus a rate/ETA using dd's own
    reported throughput. Lines that don't match dd's progress format are
    just logged as-is.

    pct_range lets a caller confine this dd's share of the bar to a
    sub-range (e.g. (0, 90)) instead of the full 0-100%, for scripts that
    run dd as just one step among several - see
    _make_persistence_progress_callback() for why that matters."""
    lo, hi = pct_range
    def callback(line: str):
        m = _DD_PROGRESS_RE.match(line)
        rate_bps = 0.0
        if m:
            copied = int(m.group(1))
            unit_mult = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}
            rate_bps = float(m.group(2)) * unit_mult.get(m.group(3).upper(), 1)
        else:
            m2 = _DD_BYTES_RE.match(line)
            if not m2:
                if line.strip():
                    q.put({"type": "log", "text": line})
                return
            copied = int(m2.group(1))
        done_mb  = copied // (1024 * 1024)
        rate_str = f" ({rate_bps / (1024*1024):.0f} MB/s)" if rate_bps else ""
        if total_bytes > 0:
            frac = max(0.0, min(1.0, copied / total_bytes))
            pct  = lo + int(frac * (hi - lo))
            total_mb = total_bytes // (1024 * 1024)
            eta_str = ""
            if rate_bps:
                eta_str = f", {_format_eta((total_bytes - copied) / rate_bps)} left"
            q.put({"type": "progress", "pct": pct,
                   "label": f"{label_prefix} ... {done_mb}/{total_mb} MB{rate_str}{eta_str}"})
        else:
            q.put({"type": "progress", "pct": lo,
                   "label": f"{label_prefix} ... {done_mb} MB{rate_str}"})
    return callback


# mke2fs, when its stdout isn't a real terminal (as here - we capture it
# through a pipe), skips its fancy in-place spinner and just prints one
# plain "<stage>: done" line per stage - no byte-level or percentage
# progress is available from it at all, unlike dd. So these stages just
# advance the bar by a fixed step each, rather than tracking real progress
# within a stage.
_MKE2FS_STAGES = (
    "Allocating group tables",
    "Writing inode tables",
    "Creating journal",
    "Writing superblocks and filesystem accounting information",
)
_MKE2FS_STAGE_RE = re.compile(
    r"^(" + "|".join(re.escape(s) for s in _MKE2FS_STAGES) + r")\b.*\bdone\b",
    re.IGNORECASE)


def _make_persistence_progress_callback(q: "queue.Queue", total_bytes: int,
                                         label_prefix: str = "Creating persistence file"):
    """line_callback for sudo_script() covering the whole Linux persistence
    pipeline (dd zero-fill, then mke2fs) in one pass, as a single bar that
    only ever moves forward.

    dd's byte-accurate progress is scaled into 0-90% of the bar via
    _make_dd_progress_callback's pct_range. mke2fs's four stage-completion
    lines fill the remaining 90-100% in fixed 2.5%-wide steps, since
    mke2fs itself gives no finer-grained progress to work with here.
    Confining dd to 0-90% (rather than letting it reach 100% and then
    having mke2fs's stages restart from 90%) is what keeps the bar
    monotonic - dd finishing at 100% and then formatting appearing to
    "rewind" to 90% would look like the operation had gone backwards.
    """
    dd_cb = _make_dd_progress_callback(q, total_bytes, label_prefix, pct_range=(0, 90))
    stage_count = [0]
    def callback(line: str):
        if _DD_PROGRESS_RE.match(line) or _DD_BYTES_RE.match(line):
            dd_cb(line)
            return
        stripped = line.strip()
        if _MKE2FS_STAGE_RE.match(stripped):
            stage_count[0] = min(stage_count[0] + 1, len(_MKE2FS_STAGES))
            pct = 90 + int(stage_count[0] / len(_MKE2FS_STAGES) * 10)
            q.put({"type": "progress", "pct": pct,
                   "label": f"Formatting as ext4 ... step {stage_count[0]}/{len(_MKE2FS_STAGES)}"})
            return
        if stripped:
            q.put({"type": "log", "text": line})
    return callback


# ── Installed.txt ───────────────────────────────────────────────────────

def org_prefix(drive: Path) -> str:
    """Drive-relative prefix Ventoy sees for this drive's organizing folder
    ("/UUI", or "/YUMI" on a drive prepared by YUMI Py). ventoy.json
    persistence entries must use the folder the files were actually
    written to - drives.uui_root() already picks that folder for the file
    copies, so this keeps the ventoy.json paths in step with it."""
    return "/" + drives.uui_root(drive).name


def installed_txt(drive: Path) -> Path:
    return drives.uui_root(drive) / "Installed.txt"


def read_installed(drive: Path) -> List[str]:
    p = installed_txt(drive)
    if not p.exists():
        return []
    return [l.strip() for l in p.read_text(encoding="utf-8", errors="replace")
            .splitlines() if l.strip()]


def write_installed(drive: Path, lines: List[str]):
    p = installed_txt(drive)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\r\n".join(lines) + ("\r\n" if lines else ""), encoding="utf-8")


# What counts as an installed file in UUI/<category>/ (any case: Ubuntu.ISO too).
INSTALLED_EXTS = (".iso", ".img", ".vhd", ".vhdx")
# A copy is written under this suffix and renamed when it is complete, so a file
# with a real name in a category folder is always a whole file (downloads use
# ".part" the same way - see run_download_iso).
COPY_TMP_SUFFIX = ".copying"

# Large copies to the USB drive (ISOs, VHDX) are flushed every FLUSH_EVERY_BYTES
# instead of once at the end. Otherwise the OS accepts the writes into memory
# much faster than a USB stick can store them: the progress bar and MB/s race to
# 100%, then "flushing" sits there for minutes while gigabytes drain to the stick
# (Linux can hold several GB unwritten). Flushing as it goes makes the progress
# and speed show what the stick is really doing, and the final flush quick. The
# total time is about the same.
FLUSH_EVERY_BYTES = 32 * 1024 * 1024


class ChunkedFlusher:
    """Call wrote(n) after each write and flush() once at the end."""

    def __init__(self, f, every: int = FLUSH_EVERY_BYTES):
        self.f = f
        self.every = every
        self.pending = 0
        self.can_sync = True

    def wrote(self, n: int):
        self.pending += n
        if self.pending >= self.every:
            self.flush()

    def flush(self):
        self.pending = 0
        self.f.flush()
        if not self.can_sync:
            return
        try:
            os.fsync(self.f.fileno())
        except OSError:
            self.can_sync = False         # file system without fsync: plain flush only
            return
        # What's on the stick no longer needs to sit in memory (Linux).
        if hasattr(os, "posix_fadvise"):
            try:
                os.posix_fadvise(self.f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            except OSError:
                ignored()



def scan_installed(drive: Path) -> List[str]:
    """What is on the drive, as 'Category\\file' lines: every complete
    ISO/IMG/VHD(x) in UUI/<category>/. The drive itself is the record - files
    added or deleted outside UUI show up / disappear on their own, and a file
    still being copied or downloaded (.copying / .part) never counts.

    Installed.txt is not trusted for this (it can list files that were deleted
    elsewhere). It is only used for the order: files it lists come first, in its
    order (the order they were added), then any others by name."""
    uui = drives.uui_root(drive)
    found: List[str] = []
    try:
        if not uui.is_dir():
            return []
        for cat_dir in sorted(uui.iterdir(), key=lambda p: p.name.lower()):
            if not cat_dir.is_dir():
                continue
            for f in sorted(cat_dir.iterdir(), key=lambda p: p.name.lower()):
                if (f.suffix.lower() in INSTALLED_EXTS and not f.name.startswith("._")
                        and f.is_file()):
                    found.append(f"{cat_dir.name}\\{f.name}")
    except OSError:
        ignored()
    try:
        order = {l.lower().replace("/", "\\"): i for i, l in enumerate(read_installed(drive))}
    except OSError:
        order = {}
    found.sort(key=lambda l: (0, order[l.lower()], "") if l.lower() in order else (1, 0, l.lower()))
    return found


def sync_installed_txt(drive: Path, log=None) -> bool:
    """Rewrite Installed.txt from what is on the drive (scan_installed). UUI
    never reads it to decide anything; it is kept, in the same format as ever
    ('Category\\file' lines, CRLF), for the original UUI, which still uses it.
    Only writes when the content changes. Returns True if it wrote."""
    try:
        with _DRIVE_META_LOCK:
            lines = scan_installed(drive)
            if installed_txt(drive).exists() and read_installed(drive) == lines:
                return False
            write_installed(drive, lines)
        if log:
            log("Installed.txt updated (kept for the original UUI).", "log")
        return True
    except OSError as e:
        if log:
            log(f"Couldn't update Installed.txt: {e}", "warn")
        return False


def _ventoy_persistence_backends(drive: Path) -> Dict[str, str]:
    """Map ventoy.json image path -> backend filename."""
    out: Dict[str, str] = {}
    try:
        vjp = drives.ventoy_json_path(drive)
        if not vjp.exists():
            return out
        data = json.loads(vjp.read_text(encoding="utf-8", errors="replace"))
        for entry in data.get("persistence", []):
            if not isinstance(entry, dict):
                continue
            image = entry.get("image", "")
            backend = entry.get("backend", "")
            if image and backend:
                out[image.replace("\\", "/")] = backend.rsplit("/", 1)[-1]
    except Exception:
        ignored()
    return out


def scan_installed_details(drive: Path) -> List[dict]:
    """Installed entries enriched with on-disk persistence sidecar detection."""
    persist_map = _ventoy_persistence_backends(drive)
    results: List[dict] = []
    for line in scan_installed(drive):
        norm = line.replace("/", "\\")
        parts = norm.split("\\", 1)
        cat = parts[0] if len(parts) == 2 else "Linux-ISOs"
        fname = parts[1] if len(parts) == 2 else parts[0]
        stem = Path(fname).stem
        backend = ""
        cat_dir = drives.uui_root(drive) / cat
        for ext in (".rw", ".persistence"):
            sidecar = cat_dir / f"{stem}{ext}"
            if sidecar.is_file():
                backend = f"{stem}{ext}"
                break
        if not backend:
            vimg = f"{org_prefix(drive)}/{cat}/{fname}"
            backend = persist_map.get(vimg, "")
        try:
            mtime = (cat_dir / fname).stat().st_mtime
        except OSError:
            mtime = 0
        results.append({
            "installedLine": norm,
            "category": cat,
            "filename": fname,
            "mtime": mtime,
            "persist": bool(backend),
            "backendFile": backend,
        })
    return results


# Sorting for the installed list (Manage Installed / Installed tab).
INSTALLED_SORTS = (
    ("name", "Name (A\u2013Z)"),
    ("name_desc", "Name (Z\u2013A)"),
    ("category", "Category"),
    ("newest", "Newest first"),
)


def _natural_name_key(s: str) -> list:
    """Case-insensitive, numbers compared as numbers: ubuntu-9 before ubuntu-10."""
    return [(0, int(t)) if t.isdigit() else (1, t)
            for t in re.split(r"(\d+)", (s or "").casefold()) if t != ""]


def sort_installed(items: List[dict], mode: str) -> List[dict]:
    """A sorted copy of scan_installed_details() entries. mode: one of the
    INSTALLED_SORTS keys; anything else sorts by name."""
    by_name = lambda e: (_natural_name_key(e.get("filename", "")),
                         _natural_name_key(e.get("category", "")))
    items = list(items)
    if mode == "name_desc":
        return sorted(items, key=by_name, reverse=True)
    if mode == "category":
        return sorted(items, key=lambda e: (_natural_name_key(e.get("category", "")),
                                            _natural_name_key(e.get("filename", ""))))
    if mode == "newest":
        items.sort(key=by_name)
        return sorted(items, key=lambda e: e.get("mtime") or 0, reverse=True)
    return sorted(items, key=by_name)


def filter_installed(items: List[dict], query: str) -> List[dict]:
    """Entries whose file name or folder contains every word of the query
    (letter case ignored). An empty query keeps everything."""
    words = (query or "").casefold().split()
    if not words:
        return list(items)
    out = []
    for e in items:
        hay = f"{e.get('filename', '')} {e.get('category', '')}".casefold()
        if all(w in hay for w in words):
            out.append(e)
    return out


# ── Persistence helpers ─────────────────────────────────────────────────
LEGACY_UBUNTU = ["buntu-16", "buntu-17", "buntu-18", "buntu-19"]
LEGACY_MINT = ["mint-16", "mint-17", "mint-18", "mint-19"]


def casper_label(distro_name: str, iso_name: str) -> str:
    if distro_name in ("Ubuntu", "Linux Lite"):
        return "casper-rw" if any(m in iso_name for m in LEGACY_UBUNTU) else "writable"
    if distro_name == "Linux Mint":
        return "casper-rw" if any(m in iso_name for m in LEGACY_MINT) else "writable"
    if distro_name in ("Kaspersky Rescue Disk (Antivirus Scanner)", "Zorin OS"):
        return "casper-rw"
    if distro_name == "MX Linux":
        return "MX-Persist"
    if distro_name in ("Debian Live", "Raspberry Pi Desktop",
                        "Clonezilla (Backup + Clone Tool)",
                        "Kali Linux (Penetration Testing)", "Linux Mint Debian"):
        return "persistence"
    if distro_name in ("Archlinux", "Fedora"):
        return "vtoycow"
    return "writable"


def backend_filename(iso_name: str, label: str) -> str:
    base = Path(iso_name).stem
    return f"{base}.persistence" if label == "persistence" else f"{base}.rw"


def create_zero_filled_file(path: Path, size_mb: int, q=None) -> None:
    """Create a non-sparse zero-filled file (Windows persistence; replaces dd)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    chunk = 1024 * 1024
    with open(path, "wb") as fp:
        for i in range(size_mb):
            fp.write(b"\x00" * chunk)
            if q is not None:
                pct = int((i + 1) / size_mb * 100)
                q.put({"type": "progress", "pct": pct,
                       "label": f"Writing persistence file ... {i+1}/{size_mb} MB"})


# ── Download ISO ────────────────────────────────────────────────────────

def _open_resume(body: dict, url: str, offset: int):
    """Ask the server for the rest of a file from `offset` on. Returns
    (response, full_size) when it answers 206 Partial Content starting exactly
    at `offset`, else None (the caller starts over)."""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": iso_resolver.user_agent_for(url),
            "Range": f"bytes={int(offset)}-"})
        r = _call_cancellable(body, urllib.request.urlopen, req, None, iso_resolver.DEFAULT_TIMEOUT)
    except _Cancelled:
        raise
    except Exception:
        return None
    try:
        cr = r.headers.get("Content-Range", "") or ""
        m = re.match(r"\s*bytes\s+(\d+)-(\d+)/(\d+|\*)", cr)
        if getattr(r, "status", None) == 206 and m and int(m.group(1)) == int(offset):
            full = int(m.group(3)) if m.group(3).isdigit() else 0
            return r, full
    except Exception:
        ignored()
    try:
        r.close()
    except Exception:
        ignored()
    return None


def _keep_or_drop_partial(tmp_iso, log) -> None:
    """After a stopped or failed download: keep a non-empty .part so the next
    try continues from it (Retry Failed in Add Multiple, or downloading the same
    distro again); an empty one is just removed."""
    try:
        if tmp_iso is None or not tmp_iso.exists():
            log("Download stopped.", "warn")
            return
        size = tmp_iso.stat().st_size
        if size <= 0:
            tmp_iso.unlink()
            log("Download stopped.", "warn")
            return
        log(f"Download stopped at {size // (1024 * 1024)} MB. The partial file is kept on "
            "the drive, so trying again continues from there (removing it from the queue "
            "deletes it).", "warn")
    except OSError:
        ignored()


def delete_partial(path: str) -> bool:
    """Remove a kept .part download (the queue row it belonged to was removed)."""
    try:
        p = Path(path)
        if p.name.endswith(".part") and p.is_file():
            p.unlink()
            return True
    except OSError:
        ignored()
    return False


def run_download_iso(body: dict, q, ask_password_callback=None):
    """body: drive, category, distroName, persistMb, sourceEntry,
    forceReplace (bool).

    sourceEntry is one value from iso_sources.json's "entries" map (see
    iso_resolver.resolve()). Resolves it to a live URL, streams it straight
    onto the drive under <drive>/UUI/<category>/<resolved filename>, then
    finishes with the same Installed.txt/persistence/ventoy.json tail
    run_install() uses via _finalize_install_entry."""
    drive_path = body.get("drive", "")
    category = body.get("category", "Linux-ISOs")
    distro_name = body.get("distroName", "")
    persist_mb = int(body.get("persistMb", 0))
    source_entry = body.get("sourceEntry")
    force_replace = bool(body.get("forceReplace"))

    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    drive = drives.drive_root(drive_path)
    if not drive:
        log(f"Drive path not found or not mounted: {drive_path}", "error")
        q.put({"type": "done", "rc": 1})
        return

    if not guard.same_drive_or_stop(body, drive, q):
        return

    if not source_entry:
        log("No automatic download source is configured for this distro.", "error")
        q.put({"type": "done", "rc": 1})
        return

    log("Resolving download URL ...")
    q.put({"type": "progress", "pct": 0, "label": f"Finding the download for {distro_name or 'ISO'} ..."})
    try:
        url = _call_cancellable(body, iso_resolver.resolve, source_entry)
    except _Cancelled:
        log("Cancelled.", "warn")
        q.put({"type": "done", "rc": CANCELLED_RC})
        return
    except iso_resolver.ResolveError as e:
        log(f"Could not resolve a download URL: {e}", "error")
        q.put({"type": "done", "rc": 1})
        return
    log(f"Resolved: {url}", "success")

    dest_dir = drives.uui_root(drive) / category
    if not drives._ensure_drive_writable(dest_dir, drive, q, ask_password_callback):
        q.put({"type": "done", "rc": 1})
        return

    q.put({"type": "progress", "pct": 0, "label": "Connecting to the download server ..."})
    log("Connecting ...")
    tmp_iso = None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": iso_resolver.user_agent_for(url)})
        resp = _call_cancellable(body, urllib.request.urlopen, req, None, iso_resolver.DEFAULT_TIMEOUT)
        with resp:
            ctype = (resp.headers.get_content_type() or "").lower()
            if ctype in ("text/html", "application/xhtml+xml"):
                log("The server sent a web page instead of the ISO (content type "
                    f"{ctype}). The mirror may be showing a download countdown page or the "
                    "link is out of date. Use the distro's Download Page link and Browse... instead.",
                    "error")
                q.put({"type": "done", "rc": 1})
                return

            iso_name = _name_from_response(resp, resp.geturl() or url)
            if not iso_name:
                log(f"Couldn't determine a filename from {url}", "error")
                q.put({"type": "done", "rc": 1})
                return
            if not iso_name.lower().endswith(_ISO_LIKE_EXT):
                log(f"Note: the file is called '{iso_name}', which doesn't look like an ISO. "
                    "Check it after the download.", "warn")
            # Let the caller see the resolved filename after the job finishes -
            # the lambda that invoked us closes over this same dict.
            body["isoName"] = iso_name

            dest_iso = dest_dir / iso_name
            if dest_iso.exists() and not force_replace:
                log(f"{category}\\{iso_name} is already on the drive. Remove it first!", "error")
                q.put({"type": "done", "rc": 1})
                return
            tmp_iso = dest_dir / (iso_name + ".part")
            total = resp.length or int(resp.headers.get("Content-Length", 0) or 0)

            # Resume: a .part from an earlier, interrupted try of this same file is
            # continued with an HTTP Range request when the server allows it;
            # otherwise the download starts over.
            stream, mode, start_at = resp, "wb", 0
            try:
                part = tmp_iso.stat().st_size if tmp_iso.exists() else 0
            except OSError:
                part = 0
            if part > 0 and (total <= 0 or part < total):
                resumed = _open_resume(body, resp.geturl() or url, part)
                if resumed is not None:
                    stream, full = resumed
                    mode, start_at = "ab", part
                    total = full or total
                    log(f"Resuming {iso_name} from {part // (1024 * 1024)} MB ...", "success")
                else:
                    log("The server can't continue the earlier partial download - "
                        "starting it again.", "warn")
            elif part > 0 and total > 0 and part > total:
                log("The earlier partial download is larger than the file - starting again.",
                    "warn")
            q.put({"type": "partial", "path": str(tmp_iso)})
            if mode == "wb":
                log(f"Downloading {iso_name} ...")

            # read1() returns as soon as *some* data has arrived (read(n) waits for all n
            # bytes), so Cancel is noticed within a fraction of a second while data flows.
            chunk = 256 * 1024
            downloaded = start_at
            t0 = time.monotonic()
            last_ui = 0.0
            if total > 0:
                _old = dest_iso.stat().st_size if dest_iso.exists() else 0
                space_err = _not_enough_space(
                    dest_dir, (total - start_at) + max(0, int(body.get("persistMb", 0) or 0)) * 1024 * 1024
                    + 16 * 1024 * 1024, _old)
                if space_err:
                    if stream is not resp:
                        stream.close()
                    log(space_err, "error")
                    q.put({"type": "done", "rc": 1})
                    return
            try:
                with open(tmp_iso, mode) as dst:
                    while True:
                        _check_cancel(body)
                        try:
                            buf = stream.read1(chunk)
                        except (socket.timeout, TimeoutError):
                            if _is_cancelled(body):
                                raise _Cancelled()
                            raise
                        if not buf:
                            break
                        dst.write(buf)
                        downloaded += len(buf)
                        now = time.monotonic()
                        if now - last_ui >= 0.25:          # don't flood the UI queue
                            last_ui = now
                            done_mb = downloaded // (1024 * 1024)
                            if total > 0:
                                pct = int(downloaded / total * 100)
                                total_mb = total // (1024 * 1024)
                                q.put({"type": "progress", "pct": pct,
                                       "label": f"Downloading {iso_name} ... {done_mb}/{total_mb} MB"
                                                + _rate_suffix(downloaded - start_at,
                                                               total - start_at, t0)})
                            else:
                                q.put({"type": "progress", "pct": 0,
                                       "label": f"Downloading {iso_name} ... {done_mb} MB"})
            finally:
                if stream is not resp:
                    try:
                        stream.close()
                    except Exception:
                        ignored()
            if total > 0 and downloaded < total:
                raise OSError(f"connection closed early ({downloaded} of {total} bytes)")
        # A long download: make sure it's still the same drive before the
        # final writes (moving the file into place, Installed.txt, ventoy.json).
        if not guard.same_drive_or_stop(body, drive, q):
            return
        if dest_iso.exists():
            dest_iso.unlink()
        tmp_iso.replace(dest_iso)
        log(f"Downloaded {iso_name} -> {dest_iso}", "success")
    except _Cancelled:
        _keep_or_drop_partial(tmp_iso, log)
        q.put({"type": "done", "rc": CANCELLED_RC})
        return
    except (urllib.error.URLError, OSError) as e:
        if _is_cancelled(body):
            _keep_or_drop_partial(tmp_iso, log)
            q.put({"type": "done", "rc": CANCELLED_RC})
            return
        log(f"Download failed: {e}", "error")
        _keep_or_drop_partial(tmp_iso, log)
        q.put({"type": "done", "rc": 1})
        return

    _finalize_install_entry(drive, dest_dir, category, iso_name, distro_name,
                             persist_mb, q, ask_password_callback, body=body)


# ── Install ──────────────────────────────────────────────────────────────

def run_install(body: dict, q, ask_password_callback=None):
    """body: drive, isoName, category, distroName, persistMb, isoPath,
    forceReplace (bool)."""
    drive_path = body.get("drive", "")
    iso_name = body.get("isoName", "")
    category = body.get("category", "Linux-ISOs")
    distro_name = body.get("distroName", "")
    persist_mb = int(body.get("persistMb", 0))
    iso_source = body.get("isoPath", "")

    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    drive = drives.drive_root(drive_path)
    if not drive:
        log(f"Drive path not found or not mounted: {drive_path}", "error")
        q.put({"type": "done", "rc": 1})
        return

    if not guard.same_drive_or_stop(body, drive, q):
        return

    dest_dir = drives.uui_root(drive) / category
    if not drives._ensure_drive_writable(dest_dir, drive, q, ask_password_callback):
        q.put({"type": "done", "rc": 1})
        return
    dest_iso = dest_dir / iso_name

    if dest_iso.exists() and not body.get("forceReplace"):
        log(f"{category}\\{iso_name} is already on the drive. Remove it first!", "error")
        q.put({"type": "done", "rc": 1})
        return

    if not iso_source or not Path(iso_source).is_file():
        log(f"ISO source not found at: {iso_source}", "error")
        q.put({"type": "done", "rc": 1})
        return

    try:
        _need = Path(iso_source).stat().st_size + max(0, persist_mb) * 1024 * 1024 + 16 * 1024 * 1024
        _old = dest_iso.stat().st_size if dest_iso.exists() else 0
    except OSError:
        _need, _old = 0, 0
    space_err = _not_enough_space(dest_dir, _need, _old)
    if space_err:
        log(space_err, "error")
        q.put({"type": "done", "rc": 1})
        return

    log(f"Copying {iso_name} to {dest_dir} ...")
    # Written as <name>.copying and renamed once complete: an interrupted copy
    # (unplugged drive, crash) never leaves a truncated file under the real name.
    tmp_copy = dest_dir / (iso_name + COPY_TMP_SUFFIX)
    try:
        src_size = Path(iso_source).stat().st_size
        chunk = 4 * 1024 * 1024
        copied = 0
        t0 = time.monotonic()
        with open(iso_source, "rb") as src, open(tmp_copy, "wb") as dst:
            flusher = ChunkedFlusher(dst)
            while True:
                _check_cancel(body)
                buf = src.read(chunk)
                if not buf:
                    break
                dst.write(buf)
                flusher.wrote(len(buf))
                copied += len(buf)
                if src_size > 0:
                    pct = int(copied / src_size * 100)
                    copied_mb = copied // (1024 * 1024)
                    total_mb = src_size // (1024 * 1024)
                    q.put({"type": "progress", "pct": pct,
                           "label": f"Copying ISO ... {copied_mb}/{total_mb} MB" + _rate_suffix(copied, src_size, t0)})
            # Make sure the data is really on the stick before we say "Done".
            q.put({"type": "progress", "pct": 100, "label": "Flushing to the drive ..."})
            flusher.flush()
        try:
            shutil.copystat(iso_source, tmp_copy)
        except OSError:
            ignored()
        if dest_iso.exists():                 # forceReplace
            dest_iso.unlink()
        tmp_copy.replace(dest_iso)
        log(f"Copied {iso_name} -> {dest_iso}", "success")
    except _Cancelled:
        try:
            tmp_copy.unlink()
        except OSError:
            ignored()
        log("Cancelled - the partial file was removed from the drive.", "warn")
        q.put({"type": "done", "rc": CANCELLED_RC})
        return
    except Exception as e:
        try:
            tmp_copy.unlink()
        except OSError:
            ignored()
        log(f"Copy failed: {e}", "error")
        q.put({"type": "done", "rc": 1})
        return

    _finalize_install_entry(drive, dest_dir, category, iso_name, distro_name,
                             persist_mb, q, ask_password_callback, body=body)


# The two shared files a finishing item updates - Installed.txt and ventoy.json -
# are read-modify-write. The queue runs one item at a time, but a single
# Download / Create can still finish while it runs, so those short blocks take
# this lock; the long-running part (creating the persistence file) stays outside.
_DRIVE_META_LOCK = threading.Lock()


def _finalize_install_entry(drive: Path, dest_dir: Path, category: str, iso_name: str,
                             distro_name: str, persist_mb: int, q,
                             ask_password_callback=None, body: Optional[dict] = None):
    """Shared tail end of 'get an ISO onto the drive': refresh Installed.txt
    (for the original UUI), then create persistence + update ventoy.json if
    requested."""
    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    # Re-check before the final writes: copying/downloading can take a long
    # time, and the drive could have been swapped in the meantime.
    if body is not None and not guard.same_drive_or_stop(body, drive, q):
        return

    sync_installed_txt(drive, log)

    if persist_mb > 0:
        label = casper_label(distro_name, iso_name)
        backend = backend_filename(iso_name, label)
        persist_path = dest_dir / backend

        try:
            if IS_WINDOWS:
                mke2fs_exe = TOOLS_DIR / "mke2fs.exe"
                if not mke2fs_exe.exists():
                    _exe_dir = Path(sys.executable).resolve().parent
                    for _fb in (_exe_dir / "tools" / "mke2fs.exe", _exe_dir / "mke2fs.exe"):
                        if _fb.exists():
                            mke2fs_exe = _fb
                            break

                if label == "persistence":
                    # Debian-style: extract pre-made ext4 image from zip.
                    # Matches CasperScript.nsh: pick the smallest zip that
                    # fits the requested size, extract, rename.
                    if persist_mb <= 8192:
                        zip_name, zip_label = "8gpersistence.zip", "8 GB"
                    elif persist_mb <= 16384:
                        zip_name, zip_label = "16gpersistence.zip", "16 GB"
                    else:
                        zip_name, zip_label = "32gpersistence.zip", "32 GB"

                    zip_path = TOOLS_DIR / zip_name
                    if not zip_path.exists():
                        log(f"{zip_name} not found at {zip_path} - cannot create persistence.",
                            "error")
                        raise FileNotFoundError(zip_path)

                    log(f"Extracting {zip_label} persistence image ({zip_name}) ...")
                    q.put({"type": "progress", "pct": 0,
                           "label": f"Extracting {zip_label} persistence image ..."})
                    with zipfile.ZipFile(zip_path) as zf:
                        inner = zf.namelist()[0]
                        total_bytes = zf.getinfo(inner).file_size
                        extracted = 0
                        chunk = 4 * 1024 * 1024
                        with zf.open(inner) as src, open(persist_path, "wb") as dst:
                            while True:
                                buf = src.read(chunk)
                                if not buf:
                                    break
                                dst.write(buf)
                                extracted += len(buf)
                                if total_bytes > 0:
                                    pct = int(extracted / total_bytes * 100)
                                    done_mb = extracted // (1024 * 1024)
                                    total_mb = total_bytes // (1024 * 1024)
                                    q.put({"type": "progress", "pct": pct,
                                           "label": f"Extracting persistence ... {done_mb}/{total_mb} MB"})
                    log(f"Persistence image extracted: {persist_path}", "success")

                else:
                    # casper-rw / writable / MX-Persist / vtoycow: zero-filled
                    # file, then format with mke2fs.exe.
                    abs_path = str(persist_path.resolve())
                    log(f"Creating {persist_mb} MB persistence file ...")
                    try:
                        create_zero_filled_file(persist_path, persist_mb, q)
                        log(f"Raw file created: {abs_path}", "success")
                    except Exception as fe:
                        log(f"Persistence file creation failed: {fe}", "error")
                        raise

                    if mke2fs_exe.exists():
                        log(f"Formatting as ext4 with label {label!r} ...")
                        mk_proc = drives._popen(
                            [str(mke2fs_exe), "-t", "ext4", "-F", "-L", label, abs_path],
                            cwd=str(TOOLS_DIR),
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1,
                        )
                        mk_proc.stdin.write("\n")
                        mk_proc.stdin.close()
                        for line in mk_proc.stdout:
                            line = line.rstrip()
                            if line:
                                log(line)
                        mk_proc.wait()
                        if mk_proc.returncode == 0:
                            log(f"Formatted {abs_path}", "success")
                        else:
                            log(f"mke2fs exited {mk_proc.returncode}", "warn")
                    else:
                        log(f"mke2fs.exe not found - file created but not formatted as ext4. "
                            f"Expected at: {TOOLS_DIR / 'mke2fs.exe'}", "warn")

            else:  # Linux
                script = f"""\
set -uo pipefail
echo "Creating {persist_mb} MiB persistence ({label}) ..."
dd if=/dev/zero of={json.dumps(str(persist_path))} bs=1M count={persist_mb} status=progress 2>&1
mke2fs -t ext4 -F -L {json.dumps(label)} {json.dumps(str(persist_path))} 2>&1
"""
                if label == "persistence":
                    script += f"""\
PTMP=$(mktemp -d)
mount -o loop {json.dumps(str(persist_path))} "$PTMP"
echo "/ union" > "$PTMP/persistence.conf"
umount "$PTMP"; rmdir "$PTMP"
"""
                script += 'echo "Persistence ready."\n'
                # See _make_persistence_progress_callback()'s docstring near
                # the top of this file - turns dd/mke2fs's raw output into
                # real {"type": "progress"} messages instead of the plain
                # {"type": "log"} lines sudo_script() would otherwise emit,
                # so the bar moves while the script runs.
                progress_cb = _make_persistence_progress_callback(
                    q, persist_mb * 1024 * 1024, label_prefix="Creating persistence file")
                rc = drives.sudo_script(script, q, ask_password_callback,
                                         line_callback=progress_cb)
                if rc != 0:
                    log(f"Persistence script exited {rc}", "warn")

            # Update ventoy.json (after a persistence file, which can take
            # minutes to create - check the drive again first).
            if body is not None and not guard.same_drive_or_stop(body, drive, q):
                return
            try:
                with _DRIVE_META_LOCK:
                    vjp = drives.ventoy_json_path(drive)
                    data = None
                    if vjp.exists():
                        raw = vjp.read_text(encoding="utf-8", errors="replace").strip()
                        if raw:
                            try:
                                data = json.loads(raw)
                            except json.JSONDecodeError:
                                log("ventoy.json is malformed - resetting to defaults.", "warn")
                    if data is None:
                        data = {"persistence": [{"": ""}, {}]}
                    pers = data.setdefault("persistence", [{"": ""}, {}])
                    image = f"{org_prefix(drive)}/{category}/{iso_name}"
                    bk_path = f"{org_prefix(drive)}/{category}/{backend}"
                    pers = [p for p in pers if not (
                        isinstance(p, dict) and p.get("image") == image)]
                    pers.append({"image": image, "backend": bk_path})
                    data["persistence"] = pers
                    vjp.parent.mkdir(parents=True, exist_ok=True)
                    vjp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    log("Updated ventoy.json", "success")
            except Exception as e:
                log(f"ventoy.json update failed: {e}", "warn")

        except Exception as e:
            log(f"Persistence error: {e}", "warn")

    log("Done.", "success")
    q.put({"type": "done", "rc": 0})


# ── Remove ───────────────────────────────────────────────────────────────

def run_remove(body: dict, q, ask_password_callback=None):
    """body: drive, entry ('Category\\name.iso'), distroName,
    removePersist (bool, default True)."""
    drive_path = body.get("drive", "")
    entry = body.get("entry", "")
    remove_persist = bool(body.get("removePersist", True))

    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    drive = drives.drive_root(drive_path)
    if not drive:
        log(f"Drive not found: {drive_path}", "error")
        q.put({"type": "done", "rc": 1})
        return

    if not guard.same_drive_or_stop(body, drive, q):
        return

    if not drives._ensure_drive_writable(drives.uui_root(drive), drive, q, ask_password_callback):
        q.put({"type": "done", "rc": 1})
        return

    rel = entry.replace("\\", os.sep)
    target = drives.uui_root(drive) / rel
    if target.exists():
        target.unlink()
        log(f"Removed {target}", "success")
    else:
        log(f"File not found (may already be removed): {target}", "warn")

    sync_installed_txt(drive, log)

    parts = entry.replace("/", "\\").split("\\")
    if len(parts) == 2:
        cat, iso = parts
        label = casper_label(body.get("distroName", ""), iso)
        backend = backend_filename(iso, label)
        persist = drives.uui_root(drive) / cat / backend
        alt_backend = Path(iso).stem + (".rw" if backend.endswith(".persistence") else ".persistence")
        alt_persist = drives.uui_root(drive) / cat / alt_backend

        removed_backend = None
        for p_path, p_name in [(persist, backend), (alt_persist, alt_backend)]:
            if p_path.exists():
                if remove_persist:
                    p_path.unlink()
                    log(f"Removed sidecar {p_path}", "success")
                    removed_backend = p_name
                else:
                    log(f"Sidecar left on disk: {p_path}", "warn")

        if removed_backend and remove_persist:
            try:
                vjp = drives.ventoy_json_path(drive)
                if vjp.exists():
                    data = json.loads(vjp.read_text(encoding="utf-8"))
                    image = f"{org_prefix(drive)}/{cat}/{iso}"
                    bk_path = f"{org_prefix(drive)}/{cat}/{removed_backend}"
                    pers = [p for p in data.get("persistence", [])
                            if not (p.get("image") == image and
                                    p.get("backend") == bk_path)]
                    data["persistence"] = pers or [{"": ""}, {}]
                    vjp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    log("Updated ventoy.json", "success")
            except Exception as e:
                log(f"ventoy.json update failed: {e}", "warn")

    q.put({"type": "done", "rc": 0})
