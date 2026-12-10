"""
uui_engine/dragdrop.py - drag and drop of files from the desktop / file manager.

Tk has no drag and drop of its own, so this adds it per platform and hands the
app one simple callback: on_drop(paths, x_root, y_root), called on the Tk main
thread with the dropped file paths and the screen position of the drop. The app
decides from the position which area (Install tab Step 2, Add Multiple) got it.

Windows - why not OLE / tkinterdnd2: UUI runs as Administrator, and Windows'
User Interface Privilege Isolation (UIPI) blocks OLE drag and drop from a normal
(non-elevated) Explorer window into an elevated one. Nothing arrives, which is
why an earlier attempt didn't work. The older shell mechanism - DragAcceptFiles()
+ WM_DROPFILES - can be let through UIPI with ChangeWindowMessageFilterEx() for
WM_DROPFILES, WM_COPYDATA and WM_COPYGLOBALDATA (0x0049). That is what this
does, with ctypes only (no extra files to bundle): the Tk toplevel's frame
window accepts files, and its window procedure is subclassed to pick up
WM_DROPFILES. The window procedure never calls into Tcl; drops are queued and a
short after() poll delivers them, so Tk is never re-entered from the wndproc.

Linux - XDND through tkinterdnd2 (the tkdnd Tcl extension) when it is installed
/ bundled; the build scripts bundle it. Without it, drag and drop is simply not
available and the app keeps its Browse buttons (install() returns "").

install(root, on_drop) -> "windows" | "tkdnd" | "" (not available).
"""

from __future__ import annotations
from .errlog import ignored

import os
import sys
import time
from typing import Callable, List

IS_WINDOWS = sys.platform.startswith("win")

DropCallback = Callable[[List[str], int, int], None]

WM_DROPFILES = 0x0233
WM_COPYDATA = 0x004A
WM_COPYGLOBALDATA = 0x0049
MSGFLT_ALLOW = 1
GWLP_WNDPROC = -4

_keep_alive: list = []      # ctypes callbacks / state that must outlive install()


def install(root, on_drop: DropCallback, on_hover=None) -> str:
    """on_hover(x_root, y_root) while files are dragged over the window and
    on_hover() (no arguments) when they leave or are dropped - only where the
    platform reports it (tkdnd); the Windows drop message has no hover."""
    try:
        if IS_WINDOWS:
            return "windows" if _install_windows(root, on_drop) else ""
        return "tkdnd" if _install_tkdnd(root, on_drop, on_hover) else ""
    except Exception:
        return ""


# ── Windows: WM_DROPFILES, allowed through UIPI ──────────────────────────

def _install_windows(root, on_drop: DropCallback) -> bool:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM)

    user32.CallWindowProcW.restype = LRESULT
    user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                       wintypes.WPARAM, wintypes.LPARAM]
    try:
        setlong = user32.SetWindowLongPtrW
    except AttributeError:                   # 32-bit Windows only exports SetWindowLongW
        setlong = user32.SetWindowLongW
    setlong.restype = ctypes.c_void_p
    setlong.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
    user32.ChangeWindowMessageFilterEx.restype = wintypes.BOOL
    user32.ChangeWindowMessageFilterEx.argtypes = [wintypes.HWND, wintypes.UINT,
                                                   wintypes.DWORD, ctypes.c_void_p]
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
    shell32.DragQueryFileW.restype = wintypes.UINT
    shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT,
                                       wintypes.LPWSTR, wintypes.UINT]
    shell32.DragQueryPoint.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]
    shell32.DragFinish.argtypes = [ctypes.c_void_p]

    root.update_idletasks()
    hwnd = int(root.wm_frame(), 16)          # the toplevel's frame window (owns the title bar)
    if not hwnd:
        return False

    # Let the drop messages through UIPI (they come from a lower-integrity Explorer).
    for msg in (WM_DROPFILES, WM_COPYDATA, WM_COPYGLOBALDATA):
        user32.ChangeWindowMessageFilterEx(hwnd, msg, MSGFLT_ALLOW, None)
    shell32.DragAcceptFiles(hwnd, True)

    pending: list = []
    state = {"old": None}

    def wndproc(h, msg, wparam, lparam):
        if msg == WM_DROPFILES:
            try:
                hdrop = ctypes.c_void_p(wparam)
                n = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                paths = []
                for i in range(n):
                    ln = shell32.DragQueryFileW(hdrop, i, None, 0)
                    buf = ctypes.create_unicode_buffer(ln + 1)
                    shell32.DragQueryFileW(hdrop, i, buf, ln + 1)
                    paths.append(buf.value)
                pt = wintypes.POINT()
                shell32.DragQueryPoint(hdrop, ctypes.byref(pt))      # client coords of h
                user32.ClientToScreen(h, ctypes.byref(pt))
                pending.append((paths, pt.x, pt.y))
            except Exception:
                ignored()
            finally:
                try:
                    shell32.DragFinish(ctypes.c_void_p(wparam))
                except Exception:
                    ignored()
            return 0
        return user32.CallWindowProcW(state["old"], h, msg, wparam, lparam)

    proc = WNDPROC(wndproc)
    old = setlong(hwnd, GWLP_WNDPROC, ctypes.cast(proc, ctypes.c_void_p))
    if not old:
        shell32.DragAcceptFiles(hwnd, False)
        return False
    state["old"] = old
    _keep_alive.extend([proc, state, pending])

    def poll():
        while pending:
            paths, x, y = pending.pop(0)
            try:
                on_drop(paths, x, y)
            except Exception:
                ignored()
        try:
            root.after(120, poll)
        except Exception:
            ignored()
    root.after(120, poll)
    return True


# ── Linux (and anything else with tkdnd): XDND via tkinterdnd2 ───────────

def _dnd_debug(*parts):
    """Drag-and-drop tracing for bug reports: set UUI_DND_DEBUG=1 before starting the
    app and every XDND event is printed to the terminal (stderr)."""
    if os.environ.get("UUI_DND_DEBUG"):
        try:
            print("[dnd]", *parts, file=sys.stderr, flush=True)
        except Exception:
            ignored()


def _install_tkdnd(root, on_drop: DropCallback, on_hover=None) -> bool:
    """XDND via the tkdnd extension that tkinterdnd2 bundles.

    Bound the way tkdnd expects a drop target to be: <<DropEnter>> and
    <<DropPosition>> both answer "copy" (without an Enter handler the first
    answer to the file manager depends on tkdnd's default and some file
    managers then treat the window as refusing the drop until the pointer
    moves again), the drop is handled on both <<Drop:DND_Files>> and the
    generic <<Drop>> (tkdnd uses the first one that matches the type the file
    manager offered), and the drop callback runs on the next turn of the
    event loop - not "when idle", which a busy window (progress updates
    during a copy) can put off."""
    try:
        from tkinterdnd2 import TkinterDnD
    except Exception as e:
        _dnd_debug("tkinterdnd2 not available:", e)
        return False
    try:
        TkinterDnD._require(root)          # loads the bundled tkdnd into this Tk
    except Exception as e:
        _dnd_debug("tkdnd failed to load:", e)
        return False
    try:
        ver = root.tk.call("package", "present", "tkdnd")
    except Exception:
        ver = "?"
    _dnd_debug(f"tkdnd {ver} loaded; session={os.environ.get('XDG_SESSION_TYPE', '?')}, "
               f"WAYLAND_DISPLAY={'set' if os.environ.get('WAYLAND_DISPLAY') else 'unset'}")

    def hover(x=None, y=None):
        if on_hover is not None:
            try:
                if x is None:
                    on_hover()
                else:
                    on_hover(int(float(x)), int(float(y)))
            except Exception:
                ignored()
        return "copy"          # the action shown to the file manager while hovering

    def enter(x=None, y=None):
        _dnd_debug("enter", x, y)
        return hover(x, y)

    def leave():
        _dnd_debug("leave")
        return hover()

    last = {"data": None, "t": 0.0}

    def dropped(data, x, y):
        _dnd_debug("drop", repr(data)[:300], x, y)
        hover()
        # Both drop bindings are set (see above); should tkdnd ever run both for
        # one drop, the second is the same data within moments - ignore it.
        now = time.monotonic()
        if data == last["data"] and now - last["t"] < 0.5:
            _dnd_debug("duplicate drop ignored")
            return "copy"
        last["data"], last["t"] = data, now
        try:
            paths = [str(p) for p in root.tk.splitlist(data)]
            xi, yi = int(float(x)), int(float(y))
            root.after(1, lambda: on_drop(paths, xi, yi))
        except Exception as e:
            _dnd_debug("drop data not understood:", e)
        return "copy"

    cmd = root.register(dropped)
    hcmd = root.register(hover)
    ecmd = root.register(enter)
    lcmd = root.register(leave)
    w = root._w
    root.tk.call("tkdnd::drop_target", "register", w, "DND_Files")
    root.tk.call("bind", w, "<<DropEnter>>", f"{ecmd} %X %Y")
    root.tk.call("bind", w, "<<DropPosition>>", f"{hcmd} %X %Y")
    root.tk.call("bind", w, "<<DropLeave>>", f"{lcmd}")
    root.tk.call("bind", w, "<<Drop:DND_Files>>", f"{cmd} %D %X %Y")
    root.tk.call("bind", w, "<<Drop>>", f"{cmd} %D %X %Y")
    _keep_alive.extend([cmd, hcmd, ecmd, lcmd])
    return True


def split_dropped(paths: List[str], exts=(".iso", ".img", ".vhd", ".vhdx")) -> tuple:
    """(files to queue, everything else) - folders are not walked."""
    import os
    keep, other = [], []
    for p in paths or []:
        if os.path.isfile(p) and os.path.splitext(p)[1].lower() in exts:
            keep.append(p)
        else:
            other.append(p)
    return keep, other
