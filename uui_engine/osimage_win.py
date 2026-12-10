"""
uui_engine/osimage_win.py - Windows half of the OS Image install.

Windows can't read or write ext4, so nothing is mounted or rsynced here.
Instead the image's PLX-ROOT partition is copied as raw bytes:

  1. unpack the image (.zst / .xz / .gz) to a temp file (a plain .img is
     used in place),
  2. read its MBR/GPT in plain Python and find the partition whose ext4
     label is PLX-ROOT,
  3. create a Linux-typed partition of that size after Ventoy's VTOYEFI
     partition with diskpart (or replace the one from an earlier install),
  4. write the bytes into it through the partition's device and read them
     back to verify a SHA-256,
  5. add the Ventoy menu entry + APPND marker (osimage.finish_install - the
     same code the Linux install uses; plain files on the exFAT partition).

Because nothing inside the copied system can be edited from Windows, the
system must recognise by itself that it lives on a Ventoy drive. The menu
entry adds `plx.ventoy=1` to the kernel command line for that (see
OS-side/README.txt for the first-boot script the OS image needs).

The menu entry assumes Debian/Ubuntu's /vmlinuz and /initrd.img symlinks
(they follow kernel updates by themselves); older kernels aren't listed.

Needs Administrator. Untested against real hardware - try a spare stick.
"""

from __future__ import annotations
from .errlog import ignored

import gzip
import hashlib
import json
import lzma
import os
import queue
import shutil
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from . import drives, guard

MIB = 1024 * 1024
CHUNK = 4 * MIB
ALIGN = 4096                       # pad the last chunk to this (covers 512e and 4Kn disks)
EXT_MAGIC = 0xEF53
LINUX_GPT_GUID = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
MBR_LINUX_ID = "83"
ROOT_LABEL = "PLX-ROOT"
TITLE = "PendriveLinux"
TAIL_MARGIN = 2 * MIB              # keep clear of the GPT backup table at the disk's end


# ──────────────────────────────────────────────────────────────────────────
# Image: unpack + find the root partition (pure Python, testable anywhere)
# ──────────────────────────────────────────────────────────────────────────

def _open_decompressed(src: str):
    """(file-like, cleanup) for a .gz/.xz/.zst/.zstd file."""
    low = src.lower()
    if low.endswith(".gz"):
        f = gzip.open(src, "rb")
        return f, f.close
    if low.endswith(".xz"):
        f = lzma.open(src, "rb")
        return f, f.close
    # zstd: the module if present, else a zstd executable
    try:
        import zstandard  # type: ignore
        raw = open(src, "rb")
        rd = zstandard.ZstdDecompressor().stream_reader(raw)

        def _close():
            rd.close()
            raw.close()
        return rd, _close
    except ImportError:
        pass
    exe = shutil.which("zstd")
    if not exe:
        for cand in (Path(drives.TOOLS_DIR) / "zstd.exe", Path(drives.BASE_DIR) / "zstd.exe"):
            if cand.is_file():
                exe = str(cand)
                break
    if not exe:
        raise RuntimeError("Unpacking .zst needs the 'zstandard' Python module (pip install zstandard) "
                           "or zstd.exe next to UUI-Py.")
    proc = drives._popen([exe, "-dc", src], stdout=subprocess.PIPE)

    def _close():
        try:
            proc.stdout.close()
        finally:
            proc.wait()
    return proc.stdout, _close


def prepare_image(src: str, tmp_dir: str, progress: Callable[[str], None]) -> Tuple[str, bool]:
    """Returns (path_of_raw_image, is_temp_copy)."""
    if not src.lower().endswith((".gz", ".xz", ".zst", ".zstd")):
        return src, False
    out = os.path.join(tmp_dir, "os-image.img")
    fobj, close = _open_decompressed(src)
    done = 0
    try:
        with open(out, "wb") as dst:
            while True:
                buf = fobj.read(CHUNK)
                if not buf:
                    break
                dst.write(buf)
                done += len(buf)
                progress(f"Unpacking the image ... {done // MIB} MB")
    finally:
        close()
    return out, True


def _read_at(f, off: int, n: int) -> bytes:
    f.seek(off)
    return f.read(n)


def image_partitions(f) -> List[Tuple[int, int]]:
    """(start_bytes, size_bytes) of every partition in a disk image (GPT, else MBR)."""
    for ss in (512, 4096):
        hdr = _read_at(f, ss, 92)
        if hdr[:8] == b"EFI PART":
            entries_lba = struct.unpack_from("<Q", hdr, 72)[0]
            count = struct.unpack_from("<I", hdr, 80)[0]
            esize = struct.unpack_from("<I", hdr, 84)[0]
            raw = _read_at(f, entries_lba * ss, count * esize)
            out = []
            for i in range(count):
                e = raw[i * esize:(i + 1) * esize]
                if len(e) < 48 or e[:16] == b"\0" * 16:
                    continue
                first, last = struct.unpack_from("<QQ", e, 32)
                if last >= first:
                    out.append((first * ss, (last - first + 1) * ss))
            return out
    mbr = _read_at(f, 0, 512)
    out = []
    if mbr[510:512] == b"\x55\xaa":
        for i in range(4):
            e = mbr[446 + 16 * i:446 + 16 * (i + 1)]
            ptype = e[4]
            lba, sectors = struct.unpack_from("<II", e, 8)
            if sectors and ptype not in (0x00, 0x05, 0x0F, 0x85, 0xEE):
                out.append((lba * 512, sectors * 512))
    return out


def ext_label(f, start: int) -> Optional[str]:
    """Volume label of an ext2/3/4 filesystem starting at `start`, else None."""
    sb = _read_at(f, start + 1024, 264)
    if len(sb) < 264 or struct.unpack_from("<H", sb, 0x38)[0] != EXT_MAGIC:
        return None
    return sb[0x78:0x88].split(b"\0")[0].decode("utf-8", "replace")


def find_root_partition(img_path: str, label: str = ROOT_LABEL) -> Optional[Tuple[int, int]]:
    with open(img_path, "rb") as f:
        for start, size in image_partitions(f):
            if ext_label(f, start) == label:
                return start, size
    return None


# ──────────────────────────────────────────────────────────────────────────
# Target disk: layout, inspection (PowerShell) - parsing is testable
# ──────────────────────────────────────────────────────────────────────────

def _ps_json(script: str, timeout: int = 20):
    out = drives._check_output(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        text=True, errors="replace", timeout=timeout).strip()
    return json.loads(out) if out else None


def parse_layout(payload: dict) -> dict:
    """Normalise Get-Disk/Get-Partition JSON into
    {"style","size","partitions":[{"number","offset","size","type"}] sorted by offset}."""
    parts = payload.get("Partitions") or []
    if isinstance(parts, dict):
        parts = [parts]
    norm = []
    for p in parts:
        norm.append({"number": int(p.get("PartitionNumber")), "offset": int(p.get("Offset")),
                     "size": int(p.get("Size")),
                     "type": str(p.get("GptType") or p.get("MbrType") or p.get("Type") or "")})
    norm.sort(key=lambda p: p["offset"])
    return {"style": str(payload.get("Style") or ""), "size": int(payload.get("Size") or 0),
            "sector": int(payload.get("LogicalSectorSize") or 512), "partitions": norm}


def get_layout(disk_num: int) -> dict:
    n = int(disk_num)
    script = (f"$d = Get-Disk -Number {n}; "
              f"$p = Get-Partition -DiskNumber {n} | Select-Object PartitionNumber,Offset,Size,Type,GptType,MbrType; "
              "[pscustomobject]@{Style=$d.PartitionStyle.ToString();Size=$d.Size;"
              "LogicalSectorSize=$d.LogicalSectorSize;Partitions=@($p)} | ConvertTo-Json -Depth 4 -Compress")
    payload = _ps_json(script)
    if not isinstance(payload, dict):
        raise RuntimeError(f"Could not read the layout of Disk {n}.")
    return parse_layout(payload)


def _disk_path(disk_num: int) -> str:
    return rf"\\.\PhysicalDrive{int(disk_num)}"


def _read_raw(disk_num: int, offset: int, length: int) -> bytes:
    """Read `length` bytes (sector-aligned) from the physical disk (needs Administrator)."""
    with open(_disk_path(disk_num), "rb", buffering=0) as f:
        f.seek(offset)
        return f.read(length)


def _is_vtoyefi(disk_num: int, part: dict) -> bool:
    try:
        sec = _read_raw(disk_num, part["offset"], ALIGN)
    except OSError:
        return False
    return b"VTOYEFI" in sec[:128]


def find_vtoyefi(disk_num: int, layout: dict) -> Optional[dict]:
    for p in reversed(layout["partitions"]):
        if 16 * MIB <= p["size"] <= 128 * MIB and _is_vtoyefi(disk_num, p):
            return p
    return None


def inspect_disk(disk_num: int) -> dict:
    """Same shape as osimage.inspect_drive() (Linux), plus free_bytes. "node" is the
    Windows partition number as a string."""
    info = {"vtoyefi": False, "after": [], "pttype": "", "free_bytes": 0}
    try:
        layout = get_layout(disk_num)
        info["pttype"] = layout["style"].lower()
        efi = find_vtoyefi(disk_num, layout)
    except Exception:
        return info
    if not efi:
        return info
    info["vtoyefi"] = True
    efi_end = efi["offset"] + efi["size"]
    for p in layout["partitions"]:
        if p["offset"] <= efi["offset"]:
            continue
        label, fstype = "", ""
        try:
            sec = _read_raw(disk_num, p["offset"], 2 * ALIGN)      # the ext superblock is at +1024
            sb = sec[1024:1024 + 264]
            if len(sb) >= 264 and struct.unpack_from("<H", sb, 0x38)[0] == EXT_MAGIC:
                fstype = "ext4"
                label = sb[0x78:0x88].split(b"\0")[0].decode("utf-8", "replace")
        except OSError:
            ignored()
        info["after"].append({"node": str(p["number"]), "label": label, "fstype": fstype, "size": p["size"]})
    info["free_bytes"] = max(0, layout["size"] - efi_end - TAIL_MARGIN)
    return info


# ──────────────────────────────────────────────────────────────────────────
# diskpart + raw writing (Windows only)
# ──────────────────────────────────────────────────────────────────────────

def _diskpart(lines: List[str], log) -> int:
    fd, path = tempfile.mkstemp(suffix=".txt", prefix="uui-dp-")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write("\n".join(lines) + "\n")
        proc = drives._run(["diskpart", "/s", path], capture_output=True, text=True, timeout=180)
        for ln in (proc.stdout or "").splitlines():
            if ln.strip():
                log(ln.strip())
        return proc.returncode
    finally:
        try:
            os.remove(path)
        except OSError:
            ignored()


class _RawDev:
    """A Windows device opened with CreateFileW for sector-aligned reads/writes."""

    def __init__(self, path: str, base: int = 0):
        import ctypes
        from ctypes import wintypes
        self._c = ctypes
        # own instance with use_last_error, so error codes are the real ones from each call
        self._k = k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                                ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        k.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        k.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong,
                                       ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD]
        k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                      wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                      wintypes.LPVOID]
        self._wt = wintypes
        h = k.CreateFileW(path, 0xC0000000, 3, None, 3, 0, None)      # R/W, share R+W, OPEN_EXISTING
        if h in (None, wintypes.HANDLE(-1).value):
            err = ctypes.get_last_error()
            raise OSError(err, f"cannot open {path}: {ctypes.FormatError(err)}")
        self.h, self.base = h, base

    def ioctl(self, code: int) -> bool:
        ret = self._wt.DWORD(0)
        return bool(self._k.DeviceIoControl(self.h, code, None, 0, None, 0, self._c.byref(ret), None))

    def lock_and_dismount(self) -> Tuple[bool, bool]:
        locked = self.ioctl(0x00090018)    # FSCTL_LOCK_VOLUME     (failure is fine: nothing is mounted)
        dism = self.ioctl(0x00090020)      # FSCTL_DISMOUNT_VOLUME
        return locked, dism

    def seek(self, pos: int) -> None:
        self._k.SetFilePointerEx(self.h, self.base + pos, None, 0)

    def write(self, data: bytes) -> None:
        n = self._wt.DWORD(0)
        if not self._k.WriteFile(self.h, data, len(data), self._c.byref(n), None):
            err = self._c.get_last_error()
            raise OSError(err, f"WriteFile failed: {self._c.FormatError(err)}")
        if n.value != len(data):
            raise OSError(f"short write ({n.value} of {len(data)} bytes)")

    def read(self, size: int) -> bytes:
        buf = self._c.create_string_buffer(size)
        n = self._wt.DWORD(0)
        if not self._k.ReadFile(self.h, buf, size, self._c.byref(n), None):
            err = self._c.get_last_error()
            raise OSError(err, f"ReadFile failed: {self._c.FormatError(err)}")
        return buf.raw[:n.value]

    def close(self) -> None:
        self._k.CloseHandle(self.h)


# WriteFile errors that mean Windows' view of the disk is stuck after the partition
# was deleted and re-created while the drive stayed plugged in (seen: "Incorrect
# function" through both the partition device and the physical disk). Unplugging
# and replugging the drive clears it.
STALE_WRITE_ERRS = {1, 6, 21, 1006, 1617}


def _update_disk_properties(disk_num: int) -> None:
    """IOCTL_DISK_UPDATE_PROPERTIES: make Windows re-read the partition table now."""
    try:
        dev = _RawDev(_disk_path(disk_num))
    except OSError:
        return
    try:
        dev.ioctl(0x00070140)
    finally:
        dev.close()


def _open_target(disk_num: int, part: dict, log, wait: int = 20) -> "_RawDev":
    """The new partition's device (partition-relative offsets); falls back to the physical disk."""
    ppath = rf"\\?\GLOBALROOT\Device\Harddisk{int(disk_num)}\Partition{part['number']}"
    last = None
    for _ in range(wait):
        try:
            return _RawDev(ppath)
        except OSError as exc:
            last = exc
            time.sleep(1)
    log(f"Could not open the partition device ({last}); trying the physical disk instead.", "warn")
    return _RawDev(_disk_path(disk_num), base=part["offset"])


def _write_partition(dev: "_RawDev", img: str, start: int, size: int, progress) -> str:
    """Copy [start, start+size) of the image to the target's offset 0; returns its sha256."""
    h = hashlib.sha256()
    done = 0
    dev.seek(0)
    with open(img, "rb") as f:
        f.seek(start)
        while done < size:
            buf = f.read(min(CHUNK, size - done))
            if not buf:
                raise OSError("The image ended early.")
            h.update(buf)
            done += len(buf)
            pad = (-len(buf)) % ALIGN
            at = done - len(buf)
            try:
                dev.write(buf + b"\0" * pad if pad else buf)
            except OSError as exc:
                raise OSError(exc.errno, f"{exc.strerror or exc} (at {at // MIB} MB of {size // MIB} MB, "
                                         f"byte offset {dev.base + at} on the target)") from exc
            progress(done, size)
    return h.hexdigest()


def _verify_partition(dev: "_RawDev", size: int, want: str, progress) -> bool:
    h = hashlib.sha256()
    done = 0
    dev.seek(0)
    while done < size:
        n = min(CHUNK, size - done)
        buf = dev.read(n + (-n) % ALIGN)[:n]
        if len(buf) < n:
            return False
        h.update(buf)
        done += n
        progress(done, size)
    return h.hexdigest() == want


# ──────────────────────────────────────────────────────────────────────────
# The job
# ──────────────────────────────────────────────────────────────────────────

def hide_vtoyefi_letters(log=None) -> int:
    """Remove the drive letter Windows may have given a VTOYEFI partition, so it doesn't show up
    in Explorer (nothing needs it). Returns how many letters were removed. Never raises."""
    script = (
        "$n=0; Get-Volume | Where-Object { $_.FileSystemLabel -eq 'VTOYEFI' -and $_.DriveLetter } | "
        "ForEach-Object { $dl=[string]$_.DriveLetter; $p=Get-Partition -DriveLetter $dl; "
        "Remove-PartitionAccessPath -DiskNumber $p.DiskNumber -PartitionNumber $p.PartitionNumber "
        "-AccessPath ($dl + ':\\'); $n++ }; Write-Output $n")
    try:
        out = drives._check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            text=True, errors="replace", timeout=30).strip()
        n = int(out.splitlines()[-1]) if out else 0
    except Exception:
        return 0
    if n and log:
        log(f"Hid the drive letter of the VTOYEFI partition ({n}).")
    return n


def _protected_disks() -> set:
    fn = getattr(drives, "_windows_protected_disk_nums", None)
    try:
        return {int(x) for x in (fn() if fn else [])}
    except Exception:
        return set()


def run_install(body: dict, q: "queue.Queue", ask_password_callback=None) -> None:
    """body: disk_num (int), data_path (e.g. 'E:\\'), image, label, replace_part
    ('' or the partition number to erase), fingerprint (the confirmed drive's
    identity - see guard.py; the job is refused without it)."""
    from . import osimage

    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    def prog(pct, label):
        q.put({"type": "progress", "pct": int(pct), "label": label, "text": ""})

    def done(rc):
        q.put({"type": "done", "rc": rc})

    try:
        disk = int(body.get("disk_num"))
    except (TypeError, ValueError):
        log("Could not tell which physical disk this is.", "error"); done(1); return
    data_path = str(body.get("data_path", ""))
    image = body.get("image", "")
    label = body.get("label") or ROOT_LABEL
    replace = str(body.get("replace_part") or "")

    if not drives.is_elevated():
        log("Administrator rights are required - restart UUI-Py as Administrator.", "error"); done(1); return
    # Identity + protection, fail-closed, from the fingerprint the user confirmed
    # (works without a serial number). erase=False: the install adds a partition
    # after UUI's, so an APPND marker from an earlier install doesn't block it.
    live_fp = guard.guard_job_target(body, q, disk_num=disk, erase=False)
    if live_fp is None:
        return
    if disk in _protected_disks():
        log(f"Disk {disk} is the system disk - refusing to touch it.", "error"); done(1); return
    if not (image and os.path.isfile(image)):
        log("Image file not found.", "error"); done(1); return
    if not (data_path and os.path.isdir(data_path)):
        log("The drive's main partition isn't available.", "error"); done(1); return
    log(f"Install target: {guard.describe_target(live_fp)}")
    if not drives._ensure_drive_writable(Path(data_path) / "ventoy", Path(data_path), q):
        done(1); return

    tmp = tempfile.mkdtemp(prefix="uui-osimg-")
    try:
        # 1. unpack
        log(f"Preparing {os.path.basename(image)} ...")
        try:
            img, _temp = prepare_image(image, tmp, lambda m: prog(5, m))
        except Exception as exc:
            log(f"Could not unpack the image: {exc}", "error"); done(1); return
        root = find_root_partition(img, ROOT_LABEL)
        if not root:
            log(f"No partition labeled {ROOT_LABEL} inside the image - this doesn't look like a "
                "PendriveLinux OS image.", "error"); done(1); return
        r_start, r_size = root
        log(f"Root partition in the image: {r_size // MIB} MB.")
        prog(10, "Checking the drive")

        # 2. target layout
        layout = get_layout(disk)
        efi = find_vtoyefi(disk, layout)
        if not efi:
            log("This disk has no Ventoy (VTOYEFI) partition - prepare it with UUI first.", "error")
            done(1); return
        efi_end = efi["offset"] + efi["size"]
        after = [p for p in layout["partitions"] if p["offset"] > efi["offset"]]
        if after:
            if not replace or not any(str(p["number"]) == replace for p in after) or len(after) != 1:
                log("A partition after Ventoy's already exists and wasn't confirmed for replacement "
                    "(or there is more than one) - nothing was changed.", "error"); done(1); return
        new_offset = (efi_end + MIB - 1) // MIB * MIB
        free = layout["size"] - new_offset - TAIL_MARGIN
        if free < r_size:
            log(f"Not enough room: {max(free, 0) // MIB} MB free after Ventoy's partitions, "
                f"{r_size // MIB} MB needed. Prepare the drive again with a larger 'Reserve (GB)' "
                "(this erases the whole disk).", "error"); done(1); return

        # 3. (re)create the partition
        size_mb = (r_size + MIB - 1) // MIB
        ptype = LINUX_GPT_GUID if layout["style"].upper() == "GPT" else MBR_LINUX_ID
        script = [f"select disk {disk}"]
        if after:
            script += [f"select partition {replace}", "delete partition override"]
        script += [f"create partition primary offset={new_offset // 1024} size={size_mb}",
                   f"set id={ptype} override"]
        log("Creating the partition ...")
        prog(12, "Creating the partition")
        rc = _diskpart(script, log)
        # Make Windows re-read the partition table now, then wait for the new partition
        # to show up (the old one's volume can linger briefly).
        _update_disk_properties(disk)
        new = None
        for _ in range(10):
            time.sleep(1)
            for p in get_layout(disk)["partitions"]:
                if p["offset"] > efi["offset"] and p["size"] >= r_size:
                    new = p
            if new:
                break
        time.sleep(2)   # let PnP finish replacing the old volume device
        if rc != 0 or not new:
            log("diskpart could not create the partition (see messages above).", "error"); done(1); return

        # 4. write + verify
        dev = _open_target(disk, new, log)
        try:
            locked, dism = dev.lock_and_dismount()
            log(f"Partition {new['number']} at {new['offset']} ({new['size'] // MIB} MB): "
                f"lock {'ok' if locked else 'not taken'}, dismount {'ok' if dism else 'not needed'}.")
            log("Copying the system (this can take a while) ...")
            want = _write_partition(
                dev, img, r_start, r_size,
                lambda d, t: prog(15 + 75 * d / t, f"Copying the system ... {int(100 * d / t)}%"))
            log("Verifying what was written ...")
            ok = _verify_partition(
                dev, r_size, want,
                lambda d, t: prog(90 + 9 * d / t, f"Verifying ... {int(100 * d / t)}%"))
        finally:
            dev.close()
        if not ok:
            log("Verification failed - the data read back does not match. The new partition is not "
                "usable; try again (or use a different USB port/stick).", "error"); done(1); return
    except Exception as exc:
        log(f"OS image install failed: {type(exc).__name__}: {exc}", "error")
        if isinstance(exc, OSError) and exc.errno in STALE_WRITE_ERRS:
            log("Windows refused to write to the drive. Unplug the drive, plug it back in, "
                "and run the install again.", "error")
        done(1); return
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 5. menu entry + marker
    log("Finishing up: writing the boot menu entry ...")
    if not osimage.finish_install(data_path, TITLE, label, image, [], True, q):
        done(1); return
    hide_vtoyefi_letters(log)
    log(f"Installed {TITLE} on Disk {disk}, partition {new['number']}.", "success")
    osimage.log_install_hints(q)
    done(0)
