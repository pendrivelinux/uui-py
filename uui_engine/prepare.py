"""
uui_engine/prepare.py — Ventoy bootloader install/update pipeline for
UUI-Python.

Covers both the Windows half (Ventoy2Disk.exe's VTOYCLI invocation,
done_file/log_file polling, post-install drive-letter-reassignment
handling) and the Linux half (shelling out to Ventoy's own, unmodified
Ventoy2Disk.sh, then udisksctl/manual-mount handling to deploy the UUI
theme/config onto the freshly written partition).

Stock Ventoy: both halves run Ventoy's official, unmodified release
files. To update Ventoy, drop the new official
ventoy-<version>-windows.zip into UUI4Windows/tools/ and the new official
ventoy-<version>-linux.tar.gz into UUI4Linux/ (delete the old ones) - the
highest version of each is picked automatically. Nothing in either
archive is hand-edited, so there is no UUI2Disk.sh/UUIWorker.sh to
re-fork on every Ventoy release.

Payload layout:
  UUI4Windows/
    AutoUnattend.xml, tools/ (mke2fs.exe,
    persistence zips, ventoy-*-windows.zip, tools/wimlib/) - all
    Windows-only, see drives.py's TOOLS_DIR.
  UUI4Linux/
    ventoy-<version>-linux.tar.gz - Ventoy's own official Linux release,
      kept exactly as downloaded. The build scripts unpack (and slim) it
      at build time; running from source unpacks it on first use (next to
      the tarball, or into ~/.cache/uui-python/ if that is read-only). An
      already-extracted ventoy-<version>/ folder also works. Either way
      the app runs Ventoy's own Ventoy2Disk.sh directly.
    UUIFILES/
      ventoy/  - uncompressed UUI theme + ventoy.json, shared by Linux AND
        Windows (one copy, no theme.7z) - copied recursively once the
        freshly-Ventoy'd partition is mounted. (The PendriveLinux boot
        stub, PendriveLinux-boot.iso, is not bundled: osimage.install_stub()
        downloads it onto the drive when needed.)
      UUI/     - empty skeleton (Installed.txt, Linux-ISOs/) mirroring
        what a freshly-prepared drive's UUI/ folder should look like.
        Copied onto a freshly prepared drive by _run_prepare_linux()
        (only when the drive has no organizing folder yet) - everything
        the old forked UUI2Disk.sh used to copy onto the drive is now
        done by this app instead, so Ventoy's script stays stock.

SAFETY: every Prepare is gated by guard.guard_job_target() against
body["fingerprint"] - the fingerprint of the drive the user confirmed
(disk number, size, model, serial / disk signature when exposed, bus,
partition count; see guard.py). It runs on both platforms, works without a
serial number, is fail-closed (no fingerprint in the body = refuse), also
refuses the system disk / the disk UUI-Python runs from / a drive with a
UUIDRV, YUMIDRV or APPND marker (for an erase), and is repeated immediately
before Ventoy is launched. On Linux the root script also re-checks
size/serial/WWN/disk signature after the pkexec/sudo prompt
(guard.inject_linux_guard). After an UPDATE the partition table is read back
and must be identical to what it was before (guard.update_layout_verdict).

Windows and Linux both deploy the theme and ventoy.json from the same
uncompressed UUI4Linux/UUIFILES/ folder with a plain recursive copy (no
theme.7z, no py7zr).

UUI used to ship UUI2Disk.sh/UUIWorker.sh - hand-rebranded forks of
Ventoy2Disk.sh/VentoyWorker.sh - which had to be re-forked for every
Ventoy release. Everything those forks did beyond cosmetic text (answering
the confirmation prompts, copying the UUI theme/UUI folder onto the new
partition) is now done here in _run_prepare_linux(), so Ventoy's own
Ventoy2Disk.sh runs untouched. (An older hand-modified UUI2Disk.sh in an
extracted ventoy-<version>/ folder is still honored as a fallback.)
Ventoy's Linux CLI (this version) has no filesystem-choice flag the way
the Windows VTOYCLI's /FS: does - the Linux installer always formats
the data partition as exFAT, so run_prepare()'s `fs` field is
Windows-only and silently ignored (with a log line) on Linux.
"""

from __future__ import annotations
from .errlog import ignored

import json
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import List, Optional, Tuple

from . import drives, guard, protect

IS_WINDOWS = drives.IS_WINDOWS
BASE_DIR = drives.BASE_DIR
TOOLS_DIR = drives.TOOLS_DIR
WIN_ASSETS_DIR = BASE_DIR / "UUI4Windows"

# ── Linux Ventoy payload location ───────────────────────────────────────
UUI4LINUX = BASE_DIR / "UUI4Linux"
# On Windows the Linux payload is never used, so only look at it (never
# unpack the tarball just to import this module).
VENTOY_DIR = drives._find_linux_ventoy_dir(UUI4LINUX, unpack=not IS_WINDOWS)
VENTOY2DISK = drives._find_linux_ventoy_script(VENTOY_DIR)   # Ventoy's own Ventoy2Disk.sh
UUIFILES = UUI4LINUX / "UUIFILES"

_VENTOY_PAYLOAD_VERSION_RE = re.compile(r"ventoy-([\d.]+)", re.IGNORECASE)


def packaged_ventoy_version() -> Optional[str]:
    """Ventoy version bundled with this UUI-Python build - parsed from
    the payload file/dir name (Ventoy's own official release names carry
    the version; the name is the only source of truth we need).
    Windows: UUI4Windows/tools/ventoy-<version>-windows.zip (see
    drives._find_windows_ventoy_zip()). Linux: the extracted
    UUI4Linux/ventoy-<version>/ folder (see drives._find_linux_ventoy_dir(),
    VENTOY_DIR above), falling back to the official
    ventoy-<version>-linux.tar.gz's name if it could not be unpacked.
    Returns None if the payload is missing or was renamed to something that
    doesn't match the expected ventoy-<version> pattern - this is a
    diagnostic display value, not something to raise over."""
    if IS_WINDOWS:
        zip_path = drives._find_windows_ventoy_zip(TOOLS_DIR)
        name = zip_path.name if zip_path else ""
    else:
        name = VENTOY_DIR.name
        if not _VENTOY_PAYLOAD_VERSION_RE.search(name):
            tb = drives._find_linux_ventoy_tarball(UUI4LINUX)
            name = tb.name if tb else ""
    m = _VENTOY_PAYLOAD_VERSION_RE.search(name)
    return m.group(1) if m else None


# ── Windows theme/config deployment ─────────────────────────────────────

def _extract_theme(drive_path: Path, log) -> None:
    """Copy the UUI theme (UUIFILES/ventoy/theme/) to <drive>/ventoy/theme/ if
    it isn't already there - the same files, from the same folder, as the
    Linux path uses. Matches UUI.nsi's ${IfNot} ${FileExists}
    "$BootDir\\ventoy\\theme\\UUI\\theme.txt" guard."""
    theme_marker = drive_path / "ventoy" / "theme" / "UUI" / "theme.txt"
    if theme_marker.exists():
        return
    src = UUIFILES / "ventoy" / "theme"
    if not src.is_dir():
        log(f"UUI theme not found at {src} - skipping theme install.", "warn")
        return
    dest = drive_path / "ventoy" / "theme"
    log("Copying UUI theme files ...")
    try:
        shutil.copytree(src, dest, dirs_exist_ok=True)
        log("UUI theme copied.", "success")
    except Exception as e:
        log(f"Theme copy warning: {e}", "warn")


def _deploy_ventoy_json(drive_path: Path, log) -> None:
    dest = drive_path / "ventoy" / "ventoy.json"
    if dest.exists():
        return
    src = UUIFILES / "ventoy" / "ventoy.json"
    if not src.exists():
        log(f"ventoy.json not found at {src} - skipping.", "warn")
        return
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        log("ventoy.json deployed.", "success")
    except Exception as e:
        log(f"ventoy.json deploy warning: {e}", "warn")


def _add_lock_marker(drive_path: Path, log) -> None:
    """After a successful Prepare / Update of a UUI drive: write the UUIDRV file that
    protects it from being erased (Prepare and Wipe Disk refuse a drive that has one),
    unless a marker is already there. A failure only warns - the drive itself is fine,
    it just isn't protected. Drives prepared by an older build get it on their next Update."""
    state, detail = protect.write_lock_marker(str(drive_path))
    if state == "written":
        log(f"Added a {protect.LOCK_MARKER_NAME} file to the drive. It protects the drive "
            "from being erased by Prepare or Wipe Disk - delete it if you ever want to "
            "erase the drive.", "success")
    elif state == "failed":
        log(f"Couldn't add the {protect.LOCK_MARKER_NAME} protection file ({detail}). "
            "The drive works, but Wipe Disk is not locked.", "warn")


def lock_marker_shell(mount_expr: str) -> str:
    """Shell (sh) that writes the UUIDRV protection file into the directory `mount_expr`
    (e.g. "$UDRIVE_MOUNTPOINT") unless a UUIDRV / YUMIDRV / APPND file is already there,
    and says what it did. Never fails the script: an unwritable drive only prints a warning."""
    name = protect.LOCK_MARKER_NAME
    text = shlex.quote(protect.LOCK_MARKER_TEXT.rstrip("\n"))
    return (
        f'        if ls -1 "{mount_expr}" 2>/dev/null | tr \'A-Z\' \'a-z\' | '
        f"grep -qxE 'uuidrv(\\.txt)?|yumidrv(\\.txt)?|appnd(\\.txt)?'; then\n"
        f'            echo "Drive already has a protection file - leaving it as it is."\n'
        f'        elif printf \'%s\\n\' {text} > "{mount_expr}/{name}" 2>/dev/null; then\n'
        f'            echo "Added a {name} file to the drive. It protects the drive from being '
        f'erased by Prepare or Wipe Disk - delete it if you ever want to erase the drive."\n'
        f'        else\n'
        f'            echo "Could not add the {name} protection file - the drive works, but '
        f'Wipe Disk is not locked."\n'
        f'        fi')


def _data_partition(device: str) -> str:
    """First partition of a whole-disk device node. Names that end in a digit
    (mmcblk0, nvme0n1, loop0) take a "p" before the number."""
    return f"{device}p1" if device[-1:].isdigit() else f"{device}1"


def _plan_line(requested: str, resolved: str, probe_state, target: str,
               live_fp: Optional[dict] = None) -> str:
    """One log line recording what was asked, what was found on the drive and
    what is about to run - so a bug report shows YUMI/UUI's own decision, not
    only Ventoy's output."""
    probe = {True: "found", False: "not found", None: "unreadable"}.get(probe_state, str(probe_state))
    what = ("update (does not erase)" if resolved == "update"
            else "fresh install (ERASES the whole disk)")
    shown = f"{target} = {guard.describe_target(live_fp)}" if live_fp else target
    return (f"Plan: requested={requested}; existing UUI/Ventoy on drive: {probe}; "
            f"will run: {what}; target {shown}")


def run_prepare(body: dict, q, ask_password_callback=None):
    """body: device ('E:' / raw \\\\.\\PhysicalDriveN on Windows, '/dev/sdX'
    on Linux), phys_drive (Windows-only, int, set only for unformatted/raw
    disks), mode ('install'/'update'), label, nosb (bool), fs
    ('EXFAT'/'NTFS'/... - Windows-only, ignored on Linux), reserve_mb."""
    if IS_WINDOWS:
        return _run_prepare_windows(body, q)
    return _run_prepare_linux(body, q, ask_password_callback)


# ── Finding the data partition after Ventoy has run (Windows) ─────────────
#
# Ventoy deletes and recreates every partition, and Windows hands out drive
# letters again as the new volumes appear: the letter the user picked may now
# belong to the little VTOYEFI partition, to nothing yet, or to another drive.
# The physical disk number does not change while the stick stays plugged in
# (and it was re-verified right before Ventoy ran), so the data partition is
# found by disk number instead: the volume on that disk that is partition 1,
# sits at the start of the disk, is mounted, is not VTOYEFI and (after a fresh
# install) has the filesystem Prepare formatted. Nothing qualifies within the
# timeout -> None, and the caller skips the theme/label/lock writes rather
# than guess.

_DATA_PART_MAX_OFFSET = 16 * 1024 * 1024    # used only when the disk layout can't be read


def _windows_present_letters() -> List[str]:
    try:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
    except Exception:
        return []
    return [f"{chr(65 + i)}:" for i in range(26) if mask & (1 << i)]


def _windows_volume_fs_label(letter: str) -> Tuple[str, str]:
    """(filesystem, label) of a mounted volume, ("", "") if not readable yet."""
    try:
        import ctypes
        fs_buf = ctypes.create_unicode_buffer(64)
        lbl_buf = ctypes.create_unicode_buffer(261)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            letter.rstrip("\\") + "\\", lbl_buf, 261, None, None, None, fs_buf, 64)
        if ok:
            return fs_buf.value.strip(), lbl_buf.value.strip()
    except Exception:
        ignored()
    return "", ""


def find_data_partition_windows(disk_num: int, expected_fs: Optional[str] = None,
                                timeout: float = 20.0, log=None, *,
                                letters_fn=None, info_fn=None, volinfo_fn=None,
                                layout_fn=None, sleep=time.sleep, clock=time.time
                                ) -> Optional[str]:
    """Drive letter ("F:") of Ventoy's data partition on physical disk
    `disk_num`, waiting up to `timeout` seconds for Windows to mount it.
    None if no volume qualifies. The *_fn hooks exist for the unit tests."""
    from . import winnative
    letters_fn = letters_fn or _windows_present_letters
    info_fn = info_fn or winnative.letter_partition_info
    volinfo_fn = volinfo_fn or _windows_volume_fs_label
    layout_fn = layout_fn or winnative.partition_layout
    want_fs = (expected_fs or "").strip().upper() or None
    disk_num = int(disk_num)
    deadline = clock() + timeout
    waited_logged = False
    last_seen = ""
    while True:
        layout = None
        try:
            layout = layout_fn(disk_num)
        except Exception:
            layout = None
        first_start = min(st for st, _ln in layout) if layout else None
        seen = []
        for letter in letters_fn():
            try:
                info = info_fn(letter)
            except Exception:
                info = None
            if not info or int(info.get("disk", -1)) != disk_num:
                continue
            fs, label = volinfo_fn(letter)
            seen.append(f"{letter} partition {info.get('partition')} "
                        f"{fs or 'not mounted'}{' ' + label if label else ''}")
            if int(info.get("partition", 0)) != 1:
                continue
            offset = int(info.get("offset", -1))
            if first_start is not None:
                if offset != first_start:
                    continue
            elif not (0 <= offset <= _DATA_PART_MAX_OFFSET):
                continue
            if label.upper() == "VTOYEFI":
                continue
            if not fs:
                continue                       # not mounted yet - keep waiting
            if want_fs and fs.upper() != want_fs:
                continue
            return letter
        last_seen = "; ".join(seen) or "no volumes"
        if clock() >= deadline:
            if log:
                log(f"Disk {disk_num} volumes seen: {last_seen}.", "log")
            return None
        if log and not waited_logged:
            log(f"Waiting for Windows to mount the new partition on Disk {disk_num} ...")
            waited_logged = True
        sleep(1)


def _run_prepare_windows(body: dict, q):
    device = body.get("device", "")
    phys_drive = body.get("phys_drive")
    mode = body.get("mode", "install")
    requested_mode = mode      # an "update" request must never become an install below
    probe_state = None         # what resolve_prepare_mode_ex() saw (lettered drives)
    live_fp = None             # live fingerprint of the target, for the decision log
    layout_before = None       # partition layout before an UPDATE, to prove it was left alone
    label = body.get("label", "UUI")
    nosb = bool(body.get("nosb", False))
    fs = str(body.get("fs", "EXFAT")).upper()
    reserve_mb = str(body.get("reserve_mb", "0")).strip()

    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    if not drives.is_elevated():
        log("Administrator privileges are required for Ventoy install/update.", "error")
        log("Restart as Administrator: right-click uui_py.exe -> Run as administrator.", "warn")
        q.put({"type": "done", "rc": 1})
        return

    ventoy_zip = drives._find_windows_ventoy_zip(TOOLS_DIR)
    if not ventoy_zip:
        log(f"No ventoy-*-windows.zip found in {TOOLS_DIR}.", "error")
        q.put({"type": "done", "rc": 1})
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix="uui-ventoy-"))
    try:
        log(f"Extracting {ventoy_zip.name} ...")
        with zipfile.ZipFile(ventoy_zip) as zf:
            zf.extractall(tmp_dir)

        v2d = drives.find_ventoy2disk(tmp_dir)
        if not v2d:
            log("Ventoy2Disk.exe not found in zip.", "error")
            q.put({"type": "done", "rc": 1})
            return

        if phys_drive is not None:
            if mode == "update":
                # Contradictory request: update was chosen for a disk we can't read
                # a filesystem on. Never convert that into an erase on our own - the
                # user was not shown an erase confirmation for an update.
                log(f"Disk {phys_drive} has no accessible filesystem, so it can't be updated. "
                    "Nothing was changed. Choose Prepare again to set it up as a new drive "
                    "(you will be asked to confirm the erase).", "error")
                q.put({"type": "done", "rc": 1})
                return

            # phys_drive was captured when the drive list was last scanned, which can
            # be a while before Ventoy opens the handle (zip extraction, confirm
            # dialogs, ...). If a drive was unplugged/replugged in the meantime,
            # physical disk numbers can shift and /PhyDrive:N would hit a different
            # disk. The fingerprint check (disk number, size, model, serial or
            # signature, bus, partition count) replaces the older size/serial-only
            # verify_windows_phys_drive(). Fail-closed, and it works with or
            # without a serial number.
            live_fp = guard.guard_job_target(body, q, disk_num=phys_drive, erase=True)
            if live_fp is None:
                return
            probe_state = "n/a"

            drive_letter = None
            drive_path = None
            pre_org_root_name = None
            log(f"Targeting Disk {phys_drive} directly (no drive letter yet - unformatted).")
        else:
            drive_letter = device.rstrip("/\\")
            if not drive_letter.endswith(":"):
                drive_letter += ":"

            # Last-second re-check, mirroring the unformatted path above: the
            # fingerprint the user confirmed (disk number, size, model, serial /
            # signature when exposed, bus) + system-disk / running-from /
            # marker protection. Zip extraction happens between the confirm
            # dialog closing and this point. Fail-closed: it does NOT silently
            # skip when the bridge chip exposes no serial number.
            live_fp = guard.guard_job_target(body, q, letter=drive_letter,
                                             erase=(requested_mode != "update"))
            if live_fp is None:
                return

            drive_path = Path(drive_letter + "\\")
            # Live check, right before the write, of which organizing
            # folder (if any) is already on this drive - lets an update
            # on a drive prepared by another tool (currently just YUMI
            # Py's YUMI/) leave that drive's own theme/config/label
            # alone instead of overwriting them with UUI's own.
            pre_org_root = drives._find_existing_org_root(drive_path)
            pre_org_root_name = pre_org_root.name if pre_org_root else None
            resolved, probe_state = drives.resolve_prepare_mode_ex(drive_path, mode)
            if resolved == "abort":
                log(f"Could not confirm the existing UUI/Ventoy install on {drive_letter} "
                    "(the drive may be asleep or briefly unreadable). Update cancelled - "
                    "NOTHING was changed and no data was erased.", "error")
                log("Unplug and replug the drive (or wait a few seconds), refresh the drive "
                    "list and try again.", "warn")
                q.put({"type": "done", "rc": 1})
                return
            if resolved != mode:
                if resolved == "install":
                    log("No existing UUI/Ventoy detected - using fresh install (/I).", "warn")
                    log("WARNING: Fresh install will repartition the whole disk and erase everything on it!", "warn")
                else:
                    log("Existing UUI/Ventoy detected - using update mode (/U).", "log")
                mode = resolved

        vtoy_dir = v2d.parent
        done_file = vtoy_dir / "cli_done.txt"
        log_file = vtoy_dir / "cli_log.txt"
        done_file.unlink(missing_ok=True)
        log_file.unlink(missing_ok=True)

        flag = "/U" if mode == "update" else "/I"
        if requested_mode == "update" and flag != "/U":
            # Defence in depth: whatever happened above, an update request must
            # never reach Ventoy as a destructive install.
            log("Internal safety check: refusing to run a fresh install (/I) for an "
                "update request. Nothing was changed.", "error")
            q.put({"type": "done", "rc": 1})
            return
        # Re-verify IMMEDIATELY before launching Ventoy: the probe, option
        # handling and any retry above can take a while, and Ventoy resolves the
        # drive itself from the moment it starts.
        live_fp = guard.guard_job_target(
            body, q,
            **({"disk_num": phys_drive} if phys_drive is not None else {"letter": drive_letter}),
            erase=(requested_mode != "update"))
        if live_fp is None:
            return
        if mode == "update":
            layout_before = guard.windows_partition_layout(int(live_fp["disk"]))
        log(_plan_line(requested_mode, mode, probe_state,
                       drive_letter or f"Disk {phys_drive}", live_fp))
        if phys_drive is not None:
            cmd_parts = [str(v2d), "VTOYCLI", flag, f"/PhyDrive:{phys_drive}", "/NOUSBCheck"]
        else:
            cmd_parts = [str(v2d), "VTOYCLI", flag, f"/Drive:{drive_letter}", "/NOUSBCheck"]

        if nosb:
            cmd_parts.append("/NOSB")
            log("Secure Boot support disabled (/NOSB)")

        if mode != "update":
            if fs and fs != "EXFAT":
                cmd_parts.append(f"/FS:{fs}")
                log(f"Storage filesystem: {fs}")
            else:
                log("Storage filesystem: EXFAT (default)")
            if reserve_mb and reserve_mb != "0":
                try:
                    int(reserve_mb)
                    cmd_parts.append(f"/R:{reserve_mb}")
                    log(f"Reserving {reserve_mb} MB at end of disk")
                except ValueError:
                    log(f"Invalid reserve value '{reserve_mb}' - ignored", "warn")
        else:
            log("Update mode - filesystem/reserve options apply to fresh install only.")

        log(f"Running: {' '.join(cmd_parts)}")

        proc = drives._popen(
            cmd_parts, cwd=str(vtoy_dir),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )

        def _reader():
            for ln in proc.stdout:
                ln = ln.rstrip()
                if ln:
                    q.put({"type": "log", "text": ln})

        reader = threading.Thread(target=_reader, daemon=True)
        reader.start()

        deadline = time.time() + 300
        last_size = 0
        while time.time() < deadline:
            time.sleep(1)
            if log_file.exists():
                try:
                    txt = log_file.read_text(errors="replace")
                    lines_txt = txt.splitlines()
                    for ln in lines_txt[last_size:]:
                        if ln.strip():
                            q.put({"type": "log", "text": ln})
                    last_size = len(lines_txt)
                except Exception:
                    ignored()
            if done_file.exists():
                time.sleep(0.5)
                break
            if proc.poll() is not None:
                time.sleep(0.5)
                break
        else:
            log("Ventoy timed out after 300 s.", "error")
            proc.kill()
            q.put({"type": "done", "rc": 1})
            return

        reader.join(timeout=5)
        proc.wait()
        rc_proc = proc.returncode

        if done_file.exists():
            try:
                done_txt = done_file.read_text(errors="replace").strip()
                rc = int(done_txt) if done_txt.lstrip("-").isdigit() else rc_proc
            except Exception:
                rc = rc_proc
            done_file.unlink(missing_ok=True)
        else:
            rc = rc_proc

        if rc == 0 and mode == "update":
            # An update only rewrites the boot partition's contents; the partition
            # table must come out exactly as it went in.
            _kind, _msg = guard.update_layout_verdict(
                layout_before, guard.windows_partition_layout(int(live_fp["disk"])))
            if _kind:
                log(_msg, _kind)
            if _kind == "error":
                rc = 1

        if rc == 0:
            if phys_drive is not None:
                log(f"Ventoy installed on Disk {phys_drive}.", "success")
            else:
                log(f"Ventoy {'updated' if mode == 'update' else 'installed'} on {drive_letter}.", "success")

            if mode == "update" and pre_org_root_name not in (None, "UUI"):
                log(f"Drive is already organized under {pre_org_root_name}/ "
                    f"(not a UUI drive) - leaving its theme and "
                    f"volume label untouched. Only the Ventoy bootloader "
                    f"itself was updated.", "log")
            else:
                # Find the data partition by disk number - never by the old
                # letter, never VTOYEFI, and skip rather than guess.
                target_disk = int(live_fp["disk"]) if live_fp and live_fp.get("disk") not in (None, "") \
                    else int(phys_drive)
                found = find_data_partition_windows(
                    target_disk, expected_fs=(fs if mode != "update" else None), log=log)
                if found:
                    if drive_letter is None:
                        log(f"Drive letter assigned: {found}", "success")
                    elif found.upper() != drive_letter.upper():
                        log(f"Drive letter reassigned by Windows: {drive_letter} -> {found}", "warn")
                    drive_letter = found
                    drive_path = Path(drive_letter + "\\")
                    drives.uui_root(drive_path).mkdir(exist_ok=True)
                    _extract_theme(drive_path, log)
                    _deploy_ventoy_json(drive_path, log)
                    try:
                        drives._run(["cmd", "/c", "label", drive_letter, label],
                                     capture_output=True, text=True, timeout=15)
                        log(f"Volume label set to {label}.", "success")
                    except Exception as e:
                        log(f"Label warning: {e}", "warn")
                    _add_lock_marker(drive_path, log)
                else:
                    drive_letter = None
                    drive_path = None
                    log(f"Ventoy {'updated' if mode == 'update' else 'installed'} on Disk {target_disk}, "
                        "but Windows hasn't mounted its data partition yet, so the theme, "
                        "volume label and UUIDRV lock were NOT written (rather than risk "
                        "writing them to the wrong partition). Unplug and replug the "
                        "drive, then run Update to add them.", "warn")
        else:
            log(f"Ventoy reported failure (exit code {rc}).", "error")
            if log_file.exists():
                try:
                    tail = log_file.read_text(errors="replace").strip().splitlines()
                    for ln in tail[-8:]:
                        if ln.strip():
                            log(ln, "error")
                except Exception:
                    ignored()
            hint = ("Update failed - the drive may not be prepared yet. Try a fresh install first."
                    if mode == "update"
                    else "Try running as Administrator if not already.")
            log(hint, "warn")

        if rc == 0:
            # Windows may hand the little VTOYEFI partition a drive letter, which makes it show up in
            # Explorer. Nothing needs it - take the letter away again.
            try:
                from . import osimage_win
                osimage_win.hide_vtoyefi_letters(log)
            except Exception:
                ignored()
        q.put({"type": "done", "rc": rc, "device": drive_letter})
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _run_prepare_linux(body: dict, q, ask_password_callback=None):
    device = body.get("device", "")
    mode = body.get("mode", "install")
    requested_mode = mode      # an "update" request must never become an install below
    probe_state = None
    label = body.get("label", "UUI")
    nosb = bool(body.get("nosb", False))
    fs = str(body.get("fs", "EXFAT")).upper()
    reserve_mb = str(body.get("reserve_mb", "0")).strip()

    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    if not device or not device.startswith("/dev/"):
        log(f"Invalid or missing device: {device!r} - expected a whole-disk "
            "path like /dev/sdb, not a partition or mountpoint.", "error")
        q.put({"type": "done", "rc": 1})
        return

    if not VENTOY2DISK.exists():
        log(f"Ventoy2Disk.sh not found in {VENTOY_DIR}", "error")
        log(f"Put Ventoy's official, unmodified ventoy-<version>-linux.tar.gz "
            f"(from https://github.com/ventoy/Ventoy/releases) in {UUI4LINUX}.", "warn")
        q.put({"type": "done", "rc": 1})
        return

    if protect.device_is_boot_backing(device):
        log(f"{device} is the drive this system is running from - refusing to touch it.", "error")
        q.put({"type": "done", "rc": 1})
        return

    # Same-disk pin + protection, fail-closed: /dev/sdX can be a different disk
    # after a replug. (The root script below re-checks size/serial/WWN again
    # after the password prompt.)
    live_fp = guard.guard_job_target(body, q, device=device, erase=(requested_mode != "update"))
    if live_fp is None:
        return

    # Same mode-resolution safety net as the Windows path: re-check what's
    # actually on the disk right now rather than trusting the GUI's
    # possibly-stale "prepared" flag from the last drive scan. Probe by
    # trying to mount the 1st partition (drive_root() handles the
    # udisksctl/manual-mount fallbacks itself); an unformatted/brand-new
    # disk has no partition 1 yet, so this naturally falls through to
    # "install" the same way an unformatted Windows disk does.
    data_part = _data_partition(device)
    existing_root = drives.drive_root(data_part)
    if not existing_root and mode == "update":
        # A drive that was just (re)plugged can take a few seconds to become
        # mountable - give it a chance before concluding anything.
        for _delay in (1.5, 3.0):
            time.sleep(_delay)
            existing_root = drives.drive_root(data_part)
            if existing_root:
                break
    pre_org_root_name = None
    if existing_root:
        # Captured before drive_root_cleanup() unmounts it, so an update
        # can tell whether this drive is already organized under
        # something other than UUI/ (currently just YUMI Py's YUMI/)
        # and, if so, leave its theme/config/label alone below.
        pre_org_dir = drives._find_existing_org_root(existing_root)
        pre_org_root_name = pre_org_dir.name if pre_org_dir else None
        resolved, probe_state = drives.resolve_prepare_mode_ex(existing_root, mode)
        drives.drive_root_cleanup(existing_root)
        if resolved == "abort":
            log(f"Could not confirm the existing UUI/Ventoy install on {device} "
                "(the drive may be briefly unreadable). Update cancelled - NOTHING was "
                "changed and no data was erased.", "error")
            log("Unplug and replug the drive (or wait a few seconds), refresh the drive "
                "list and try again.", "warn")
            q.put({"type": "done", "rc": 1})
            return
        if resolved != mode:
            if resolved == "install":
                log("No existing UUI/Ventoy detected - using fresh install.", "warn")
                log("WARNING: Fresh install will repartition the whole disk and erase everything on it!", "warn")
            else:
                log("Existing UUI/Ventoy detected - using update mode.", "log")
            mode = resolved
    elif mode == "update":
        # Used to fall back to a fresh install here - i.e. erase the drive
        # because a mount failed. An update that can't be confirmed is cancelled.
        log(f"Could not mount the existing partition on {device} to check it, so the "
            "update was cancelled - NOTHING was changed and no data was erased.", "error")
        log("Unplug and replug the drive (or wait a few seconds), refresh the drive "
            "list and try again.", "warn")
        q.put({"type": "done", "rc": 1})
        return

    # Ventoy2Disk.sh's own CLI (per its usage text / tool/VentoyWorker.sh):
    #   -r SIZE_MiB   preserve space at the bottom of the disk (only for install)
    #   -s/-S         enable/disable secure boot support (default is enabled) -
    #                 unlike -r/-g/-n this is NOT install-only, it applies on
    #                 update too (the VTOYEFI boot partition gets rewritten
    #                 either way).
    # There is no filesystem-select flag at all on Linux - Ventoy always uses
    # exFAT for the 1st partition here; per Ventoy's own docs the only way to
    # change that is to reformat manually after install/update.
    extra_flags: List[str] = []
    if nosb:
        extra_flags.append("-S")
        log("Secure Boot support disabled (-S)")

    if mode != "update":
        if reserve_mb and reserve_mb != "0":
            try:
                int(reserve_mb)
                extra_flags += ["-r", reserve_mb]
                log(f"Reserving {reserve_mb} MB at end of disk")
            except ValueError:
                log(f"Invalid reserve value '{reserve_mb}' - ignored", "warn")
        if fs and fs != "EXFAT":
            log("Storage filesystem: Ventoy2Disk.sh has no filesystem option "
                f"on Linux - the partition will be exFAT. Reformat it to {fs} "
                "manually afterward if you need that.", "warn")
    elif reserve_mb and reserve_mb != "0":
        log("Update mode - reserved space applies to fresh install only.")

    flag = "-u" if mode == "update" else "-I"
    if requested_mode == "update" and flag != "-u":
        log("Internal safety check: refusing to run a fresh install (-I) for an "
            "update request. Nothing was changed.", "error")
        q.put({"type": "done", "rc": 1})
        return
    log(_plan_line(requested_mode, mode, probe_state, device, live_fp))
    qextra = " ".join(extra_flags)
    qdev = json.dumps(device)
    qlabel = json.dumps(label)
    qscript = json.dumps(str(VENTOY2DISK))
    qdir = json.dumps(str(VENTOY_DIR))
    v2d_name = VENTOY2DISK.name
    quuifiles = json.dumps(str(UUIFILES))
    lockshell = lock_marker_shell("$UDRIVE_MOUNTPOINT")

    # See the pre_org_root_name capture above - an update on a drive
    # that's already organized under something other than UUI/
    # (currently just YUMI Py's YUMI/) should leave that drive's
    # existing theme/config alone rather than overwriting it
    # with UUI's own. (Label is a non-issue here already: Ventoy only
    # applies -L during the format step, which update mode never runs.)
    foreign_update = (mode == "update"
                       and pre_org_root_name not in (None, "UUI"))
    qforeign = "1" if foreign_update else "0"

    log(f"WARNING: {'everything on the whole disk' if mode != 'update' else 'the Ventoy install on'} "
        f"{device} will be {'ERASED, including any other partitions on it' if mode != 'update' else 'updated'}.",
        "warn")
    log(f"Running: {v2d_name} {flag} {qextra} -L {label} {device}")

    # The mount-detection sequence here (udisksctl w/ SUDO_USER/PKEXEC_UID
    # session-bus handling, then a persistent named-mount fallback) is
    # real-world-tested edge-case handling - see this module's docstring.
    script = f"""\
set -uo pipefail
# A synchronous, verified unmount matters here: Ventoy's update
# path writes the ENTIRE VTOYEFI partition (grub.cfg included) via a raw
# `dd` straight to the block device, bypassing the filesystem layer
# entirely. If the partition is still mounted (or a desktop automounter -
# GVFS/udisks2 on GNOME/KDE - re-mounts it moments later, which is common
# for a plugged-in USB drive already open in a file manager) while the
# raw write happens, the mounted view's cache has no reason to know the
# underlying blocks changed underneath it - so a re-check right after an
# update can read back stale cached data even though the write itself
# succeeded. A plain lazy `umount -l` only detaches the VFS mountpoint
# from the namespace; it doesn't guarantee the mount is actually torn
# down or stop an automounter from remounting it.
#
# So: try udisksctl first (properly tells udisks2 the device is meant to
# be unmounted, so it doesn't try to "helpfully" remount it back), fall
# back to plain umount, retry a few times on EBUSY, and confirm via
# /proc/mounts that it's actually gone before moving on - not just that
# the umount command returned.
_unmount_verified() {{
    local PART="$1"
    for _try in 1 2 3 4 5; do
        if ! grep -qs "^$PART " /proc/mounts; then
            return 0
        fi
        if command -v udisksctl &>/dev/null; then
            udisksctl unmount --block-device "$PART" --no-user-interaction &>/dev/null || true
        fi
        if grep -qs "^$PART " /proc/mounts; then
            umount "$PART" &>/dev/null || true
        fi
        grep -qs "^$PART " /proc/mounts || return 0
        sleep 0.5
    done
    # Still mounted after 5 tries - last resort, lazy unmount (better than
    # nothing) but log so it's visible this partition may still be racing
    # with an automounter.
    echo "WARNING: $PART would not unmount cleanly after 5 tries - using lazy unmount as a last resort."
    umount -l "$PART" &>/dev/null || true
    return 1
}}
for PART in {device}[0-9]* {device}p[0-9]* {device}; do
    [ -b "$PART" ] || continue
    _unmount_verified "$PART"
done
if [ "{flag}" = "-I" ]; then
    # Fresh install: clear the WHOLE old partition table first (as Wipe Disk
    # does), so no old partition - hidden ones included, and the backup GPT
    # at the end of the disk - survives next to Ventoy's new layout.
    echo "Clearing the old partition table on {device} ..."
    for PART in $(lsblk -lnpo NAME {qdev} 2>/dev/null | tail -n +2); do
        wipefs -a "$PART" >/dev/null 2>&1 || true
    done
    if command -v wipefs >/dev/null 2>&1; then
        wipefs -a {qdev} >/dev/null 2>&1 || true
    fi
    dd if=/dev/zero of={qdev} bs=1M count=1 conv=fsync 2>/dev/null || true
    DSIZE=$(blockdev --getsize64 {qdev} 2>/dev/null || echo 0)
    if [ "$DSIZE" -gt 2097152 ] 2>/dev/null; then
        dd if=/dev/zero of={qdev} bs=1M count=1 seek=$(( DSIZE/1048576 - 1 )) conv=fsync 2>/dev/null || true
    fi
    sync
    blockdev --rereadpt {qdev} 2>/dev/null || partprobe {qdev} 2>/dev/null || true
    command -v udevadm >/dev/null 2>&1 && udevadm settle 2>/dev/null || true
fi
cd {qdir}
echo "Running: {v2d_name} {flag} {qextra} -L {label} {device}"
# Ventoy asks "Continue? (y/n)" then "Double-check. Continue? (y/n)" (update:
# just the first) - the GUI already confirmed with the user, so answer both.
printf 'y\\ny\\n' | bash {qscript} {flag} {qextra} -L {qlabel} {qdev} 2>&1
STATUS=$?
# Flush pending writes to the underlying device (VentoyWorker.sh's own dd
# calls already use conv=fsync per-call, this is a final catch-all).
sync

# `sync` flushes writes, but does nothing to tell the kernel its own
# cached view of the partition table/device is now stale. partprobe (or
# blockdev --rereadpt as a fallback where partprobe isn't installed)
# forces the kernel to re-read the partition table off the device and
# re-emit udev events for it; udevadm settle then waits for udev to
# finish processing those events before this script returns control to
# Python. Without this, a mount attempted immediately afterward -
# including our own fresh self-managed mount in
# drives._installed_ventoy_version_linux() - can still race the kernel's
# own asynchronous re-scan and see a stale/inconsistent view, even
# though the write itself already completed correctly on disk.
partprobe {qdev} 2>/dev/null || blockdev --rereadpt {qdev} 2>/dev/null || true
udevadm settle --timeout=5 2>/dev/null || true

[ $STATUS -eq 0 ] && echo "Ventoy {'updated' if mode == 'update' else 'installed'} on {device}." \\
                  || {{ echo "ERROR: {v2d_name} exited $STATUS" >&2; exit $STATUS; }}

FOREIGN_UPDATE={qforeign}

partprobe {qdev} 2>/dev/null || blockdev --rereadpt {qdev} 2>/dev/null || true
udevadm settle --timeout=5 2>/dev/null || true

PART=""
for CANDIDATE in {qdev}1 {qdev}p1; do
    [ -b "$CANDIDATE" ] && PART="$CANDIDATE" && break
done
[ -z "$PART" ] && PART={qdev}

UDRIVE_MOUNTPOINT=""
_UUI_DID_MOUNT=0

if [ -b "$PART" ]; then
    # 1. Wait up to 5 s for udev/automounter to mount it
    for _WAIT in 1 2 3 4 5; do
        UDRIVE_MOUNTPOINT=$(lsblk -no MOUNTPOINT "$PART" 2>/dev/null | grep -v '^$' | head -1 || true)
        [ -n "$UDRIVE_MOUNTPOINT" ] && break
        sleep 1
        udevadm settle --timeout=2 2>/dev/null || true
    done

    # 2. Try udisksctl so the desktop automounter owns the mountpoint
    if [ -z "$UDRIVE_MOUNTPOINT" ] && command -v udisksctl >/dev/null 2>&1; then
        # $SUDO_USER is only set when elevation happened via classic `sudo`
        # (e.g. the whole app was launched with `sudo ./uui_py`, which sets
        # it once at the top and every child process inherits it). When the
        # app is run normally and this one operation got elevated via the
        # pkexec GUI password prompt instead, $SUDO_USER is never set at all
        # - pkexec sets $PKEXEC_UID instead. Falling back to "root" here (the
        # naive approach) means udisksctl tries to mount using root's own
        # (nonexistent) session bus, which fails, and the script falls
        # through to a root-owned ad-hoc mount at /mnt/uui-drive-* that the
        # desktop doesn't recognize as the same drive - hence needing a
        # physical replug to get a normal automount afterward.
        _REAL_USER="${{SUDO_USER:-}}"
        if [ -z "$_REAL_USER" ] && [ -n "${{PKEXEC_UID:-}}" ]; then
            _REAL_USER=$(id -un "${{PKEXEC_UID}}" 2>/dev/null || true)
        fi
        _REAL_UID=$(id -u "${{_REAL_USER:-root}}" 2>/dev/null || echo 0)
        _UDISKS_OUT=$(DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$_REAL_UID/bus" \\
                      sudo -u "${{_REAL_USER:-root}}" \\
                      udisksctl mount --block-device "$PART" --no-user-interaction 2>&1 || true)
        echo "$_UDISKS_OUT"
        UDRIVE_MOUNTPOINT=$(echo "$_UDISKS_OUT" | grep -oP '(?<=at ).*' | head -1 | tr -d '.' || true)
    fi

    # 3. Persistent named mount - stays mounted after script exits so the GUI sees it
    if [ -z "$UDRIVE_MOUNTPOINT" ]; then
        _DEVNAME=$(basename "$PART")
        UDRIVE_MOUNTPOINT="/mnt/uui-drive-$_DEVNAME"
        mkdir -p "$UDRIVE_MOUNTPOINT"
        if mount "$PART" "$UDRIVE_MOUNTPOINT" 2>/dev/null; then
            echo "Mounted $PART at $UDRIVE_MOUNTPOINT (persistent)"
            _UUI_DID_MOUNT=1
        else
            echo "Could not mount $PART -- skipping theme copy" >&2
            rmdir "$UDRIVE_MOUNTPOINT" 2>/dev/null || true
            UDRIVE_MOUNTPOINT=""
        fi
    fi
fi

if [ -n "$UDRIVE_MOUNTPOINT" ]; then
    if [ "$FOREIGN_UPDATE" = "1" ]; then
        echo "Drive is already organized under a non-UUI folder (not a UUI drive) - leaving its theme untouched. Only the Ventoy bootloader itself was updated."
    else
        echo "Copying UUI theme files to $UDRIVE_MOUNTPOINT/ventoy/ ..."
        mkdir -p "$UDRIVE_MOUNTPOINT/ventoy/theme"
        cp -r {quuifiles}/ventoy/. "$UDRIVE_MOUNTPOINT/ventoy/" 2>/dev/null || true
        # Only create a fresh UUI/ folder if this drive doesn't already
        # have an organizing folder - a drive already prepared by YUMI
        # Py keeps its existing YUMI/ folder instead of getting an
        # empty UUI/ alongside it.
        if [ ! -d "$UDRIVE_MOUNTPOINT/UUI" ] && [ ! -d "$UDRIVE_MOUNTPOINT/YUMI" ]; then
            mkdir -p "$UDRIVE_MOUNTPOINT/UUI"
            # The empty UUI/ skeleton (Installed.txt).
            [ -d {quuifiles}/UUI ] && cp -r {quuifiles}/UUI/. "$UDRIVE_MOUNTPOINT/UUI/" 2>/dev/null || true
        fi
        echo "UUI theme copied."
{lockshell}
    fi
    echo "UUI_MOUNT=$UDRIVE_MOUNTPOINT"
fi
# Intentionally NOT unmounting - drive stays mounted so the GUI detects it immediately.
"""
    script = guard.inject_linux_guard(script, device, body.get("fingerprint"))
    layout_before = guard.linux_partition_layout(device) if mode == "update" else None
    rc = drives.sudo_script(script, q, ask_password_callback)
    if rc == 0 and mode == "update":
        _kind, _msg = guard.update_layout_verdict(layout_before, guard.linux_partition_layout(device))
        if _kind:
            log(_msg, _kind)
        if _kind == "error":
            rc = 1
    q.put({"type": "done", "rc": rc, "device": device})
