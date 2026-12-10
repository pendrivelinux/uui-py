"""Windows: safely remove the USB device behind a drive letter.

Explorer's "Eject" verb only works for drives Windows treats as removable;
for USB SSDs, many fast flash drives and NVMe enclosures (shown as "Local
Disk") it silently does nothing. This does what "Safely Remove Hardware"
does instead: find the disk's parent USB device and ask Windows' device
manager to eject it (CM_Request_Device_Eject). When Windows refuses, it says
why - often naming the program that has a file open - and that goes into
the message.

Only a parent whose device ID starts with USB\\ is ever ejected, so an
internal disk's controller can't be. eject_letter() returns None when this
path doesn't apply (not a USB device, or the lookup failed), so the caller
can fall back to Explorer's verb.
"""
import os
import time

from .errlog import ignored

CR_SUCCESS = 0
_VETO_REASON = {
    1: "a legacy device is in the way",
    2: "files on it are still being closed",
    3: "a program is using it",
    4: "a Windows service is using it",
    5: "a file on it is open",
    6: "another device depends on it",
    7: "a driver is using it",
    8: "Windows rejected the request",
    9: "it would cut power to another device",
    10: "Windows can't disable it",
    11: "a legacy driver is using it",
    12: "it needs administrator rights",
    13: "it was already removed",
}


def disk_device_id(disk_num: str, run) -> str:
    """Device instance ID of physical disk `disk_num` (e.g. USBSTOR\\DISK&...)."""
    try:
        ps = ("(Get-CimInstance Win32_DiskDrive -Filter 'Index=%d').PNPDeviceID"
              % int(disk_num))
        r = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=20)
        lines = (r.stdout or "").strip().splitlines()
        return lines[0].strip() if lines else ""
    except Exception:
        ignored()
        return ""


class _ConfigManager:
    """The few cfgmgr32 calls needed, through ctypes (Windows only)."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self._c = ctypes
        self._w = wintypes
        self._dll = ctypes.WinDLL("cfgmgr32")

    def locate(self, device_id: str):
        inst = self._w.DWORD(0)
        r = self._dll.CM_Locate_DevNodeW(self._c.byref(inst), self._c.c_wchar_p(device_id), 0)
        return inst.value if r == CR_SUCCESS else None

    def parent(self, inst: int):
        par = self._w.DWORD(0)
        r = self._dll.CM_Get_Parent(self._c.byref(par), self._w.DWORD(inst), 0)
        return par.value if r == CR_SUCCESS else None

    def device_id(self, inst: int) -> str:
        buf = self._c.create_unicode_buffer(512)
        r = self._dll.CM_Get_Device_IDW(self._w.DWORD(inst), buf, 512, 0)
        return buf.value if r == CR_SUCCESS else ""

    def eject(self, inst: int):
        """(configret, veto type, veto name)"""
        veto = self._c.c_int(0)
        name = self._c.create_unicode_buffer(260)
        r = self._dll.CM_Request_Device_EjectW(self._w.DWORD(inst), self._c.byref(veto),
                                               name, 260, 0)
        return r, veto.value, name.value


def _program_name(veto_name: str) -> str:
    """A readable program name from a veto name, or "" if it isn't one."""
    base = os.path.basename((veto_name or "").replace("/", "\\").split("\\")[-1])
    if not base.lower().endswith(".exe"):
        return ""
    if base.lower() == "explorer.exe":
        return "a File Explorer window"
    return base


def eject_letter(letter: str, disk_num: str, run, cfg=None, exists=os.path.exists,
                 wait_s: float = 10.0):
    """Safely remove the USB device holding drive `letter` ("E:"), on disk
    `disk_num`. Returns (ok, message), or None when this method doesn't apply
    (the caller then uses Explorer's Eject verb). Never raises."""
    try:
        dev_id = disk_device_id(disk_num, run)
        if not dev_id:
            return None
        cfg = cfg or _ConfigManager()
        inst = cfg.locate(dev_id)
        if inst is None:
            return None
        par = cfg.parent(inst)
        par_id = cfg.device_id(par) if par is not None else ""
        if not par_id.upper().startswith("USB\\"):
            return None                 # not a USB device: never eject a controller
        r, veto, veto_name = cfg.eject(par)
        if r != CR_SUCCESS or veto:
            prog = _program_name(veto_name) if veto in (3, 5) else ""
            if prog:
                why = f"{prog} is using it"
            else:
                why = _VETO_REASON.get(veto, "Windows refused the request")
            return False, (f"Windows didn't eject {letter} because {why}. "
                           "Close any windows or programs using the drive and try again.")
        deadline = time.monotonic() + wait_s
        while exists(letter + "\\") and time.monotonic() < deadline:
            time.sleep(0.5)
        return True, f"{letter} was ejected - it's safe to unplug the drive."
    except Exception:
        ignored()
        return None


def leave_drive(letter: str) -> None:
    """If this process's current folder is on `letter`, move it off - an open
    current folder is enough to stop Windows from ejecting the drive."""
    try:
        if os.getcwd()[:2].upper() == letter[:2].upper():
            os.chdir(os.environ.get("SystemRoot") or os.path.expanduser("~"))
    except Exception:
        ignored()
