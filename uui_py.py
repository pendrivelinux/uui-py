#!/usr/bin/env python3
"""
This file is part of Universal USB Installer (UUI)

It is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 2 of the License, or
any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU General Public License for more details. You should have received
a copy of the GNU General Public License along with it. If not, see
<https://www.gnu.org/licenses/>.
Copyright https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/
(See UUI-Copying.txt for more information, Credits, and Licensing)

uui_py.py - Universal USB Installer (UUI): the Tkinter user interface.

The work is done by the uui_engine package: drives (detection and status),
distros (catalog), install (add / remove ISOs), prepare (Ventoy install /
update), wipe, wintogo (Windows-on-VHD), osimage, testboot, protect and guard
(drive identity checks). Changes by version: CHANGELOG.md.

Threading: engine jobs run on a worker thread and report through a
queue.Queue of dict messages ({"type": "log" / "progress" / "error" /
"done", ...}). The Tk main thread polls the queue with after() and is the
only thread that touches widgets.

Run: python3 uui_py.py
Requires: Python 3.9+ with tkinter.
"""

from __future__ import annotations
from uui_engine.errlog import ignored

import json
import re
import math
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Dict, List, Tuple
from tkinter import (
    BooleanVar, END, IntVar, StringVar, Toplevel, filedialog, messagebox, ttk,
)
import tkinter as tk
import tkinter.font as tkfont

from uui_engine import drives, distros, install, prepare, wipe, wintogo, testboot, osimage, protect, guard
from uui_engine import oscheck, dragdrop

# Kept in step with UUI.nsi's !define VERSION - bump both together.
VERSION = "1.0.0.7"

# ── Version / update check (same as YUMI Py) ─────────────────────────────
# UPDATE_CHECK_URL is a plain text file holding just the latest version
# string (e.g. "1.0.0.7"). Bump it on the site when a release goes out.
UPDATE_CHECK_URL = "https://pendrivelinux.com/downloads/uuipyversion.txt"
UPDATE_DOWNLOAD_URL = "https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/#download-uui-py"
# Quiet check at startup: says nothing unless a newer version is out, and asks
# only once per new version. The user can turn it off in the About tab
# (setting "check_updates_at_startup"); Check for Updates always works.
AUTO_CHECK_FOR_UPDATES = True


def _parse_version(v: str) -> tuple:
    """'1.0.0.10' -> (1, 0, 0, 10) for a numeric comparison; stops at the first
    part that isn't a number, so junk compares as an empty tuple."""
    out = []
    for part in re.split(r"[._-]", (v or "").strip()):
        if part.isdigit():
            out.append(int(part))
        else:
            break
    return tuple(out)


def _fetch_latest_version(timeout: int = 6) -> str:
    """The latest version string from UPDATE_CHECK_URL, or "" on any failure
    (offline, timeout, 404, an HTML error page ...)."""
    try:
        req = urllib.request.Request(UPDATE_CHECK_URL,
                                     headers={"User-Agent": "UUI-Py-Update-Check"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(256).decode("utf-8", errors="ignore")
        first = raw.strip().splitlines()[0].strip() if raw.strip() else ""
        return first if _parse_version(first) else ""
    except Exception:
        return ""

IS_WINDOWS = drives.IS_WINDOWS

# Add Multiple: how many queue items run at once (selector on that tab).

# Step 1 layout: fixed sizes so the drive picker + right-hand options
# panel render at a stable size regardless of which drive is selected,
# instead of growing/shrinking the window on every selection change.
# STEP1_RIGHT_W fits the "UUI Drive Options" box (Wipe Disk / Update). The
# prepare options (Secure Boot, filesystem, reserve) are in PrepareDriveDialog.
STEP1_STATUS_WRAP = 349   # px - wraplength for drive_status_lbl (365 minus the
                          # status_spinner's ~16px reserved slot - see status_row)
STEP1_LEFT_W = 380        # px - fixed width for the left column
STEP1_LEFT_H = 99         # px - fixed height for the left column (includes
                           # the drive usage bar/percent row below the status label)
STEP1_RIGHT_W = 175        # px - fixed width for the right column
STEP1_RIGHT_H = 150        # px - fixed height for the right column

STEP1_PADY = (8, 4)        # px - space above / below Step 1 inside the card
CARD_PADX = 10             # px - left/right inset for step1_frame and body inside the card

# Color palette - flat white dialog, plain Windows-style buttons (button-
# face gray, not accent-filled). "accent" is hyperlink blue. "success"/
# "danger"/"warn" color the ISO path text, log tags, and status labels.
C = {
    "bg": "#ffffff", "text": "#000000", "muted": "#4d4d4d",
    "accent": "#0067c0",
    "success": "#1a8f3c", "danger": "#c42b1c", "warn": "#b36b00",
    "entry_bg": "#ffffff",
    "btn_bg": "#f3f3f3", "btn_active": "#e8e8e8",
    # progress_bg: black terminal backdrop for the log Text widget.
    # progress_trough: the Progressbar's own trough/border color - kept
    # separate from progress_bg since some ttk themes (e.g. "clam") paint
    # troughcolor and would otherwise render the trough solid black.
    "progress_bg": "#000000", "progress_fg": "#00ff00", "progress_muted": "#00cc00",
    "progress_trough": "#e6e6e6",
    # Tab strip + card wrapping Step 1 / the swapped view body.
    "card_border": "#e0e0e0", "tab_inactive_bg": "#f3f3f3",
    "tab_hover_bg": "#e9e9e9",
    # "Get this drive ready" card (unprepared drive): soft tinted panel,
    # filled primary button, amber erase notice.
    "panel": "#f9f9f9", "primary": "#0067c0", "primary_hover": "#1975c5",
    "primary_fg": "#ffffff", "warn_bg": "#fff5e0", "warn_text": "#7a4a00",
    # Disabled filled buttons go flat gray-blue (a faded blue with white text
    # still reads as clickable), and the destructive variant is a red fill.
    "primary_off_bg": "#e0e0e0", "primary_off_fg": "#9a9a9a",
    "danger_hover": "#d13c30",
    # The outlined/"quiet" primary button: light blue fill, so it still reads as a button.
    "quiet_bg": "#e3eefa", "quiet_hover": "#d0e3f6",
    "success_dark": "#0f6b2a",
    # Drive status chip + finish card tints.
    "chip_ok_bg": "#e3f4e8", "chip_idle_bg": "#f0f0f0", "chip_idle_fg": "#4d4d4d",
    "res_ok_bg": "#eef8f1", "res_ok_edge": "#b9dcc4",
    "res_bad_bg": "#fdf0f0", "res_bad_edge": "#f1c5c7",
    "res_idle_bg": "#f7f7f7",
    # Slider track: a visible gray-blue with a 1px outline (it was near-white on white).
    "slider_trough": "#cdd6e2", "slider_edge": "#9aa7b8",
    # Secondary (everyday) buttons: a light blue-gray face (not white - the window is
    # white) with a blue-gray outline, and a light-blue hover.
    "sec_bg": "#f3f3f3", "sec_border": "#d1d1d1", "sec_hover_bg": "#e9e9e9",
    "sec_off_bg": "#f3f5f8", "sec_off_border": "#dde2ea", "sec_off_fg": "#9aa3b0",
}


# Display scaling. Fonts are in points, so Tk scales them with the display's DPI on its
# own; every fixed pixel size has to follow, or text outgrows its boxes at 125% / 150%.
# _UI_SCALE is 1.0 at 100% (96 dpi) and 1.5 at 150%; S(px) converts a size drawn for
# 100%. Set once per Tk root by _init_ui_scale().
_UI_SCALE = 1.0


def S(px):
    """A pixel size designed for 100% display scaling, scaled to this display."""
    return int(round(px * _UI_SCALE))


def _enable_dpi_awareness():
    """Windows: ask for real (not bitmap-stretched) DPI, so text and shapes stay sharp at
    125% / 150%. Must run before the first Tk window exists; a no-op elsewhere, and
    harmless if the process already declared its awareness."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)      # per-monitor
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        ignored()


def _init_ui_scale(root):
    """Reads the display scaling Tk detected for `root` (pixels per point; 96 dpi is
    1.333) into _UI_SCALE. Never scales below 100%."""
    global _UI_SCALE
    try:
        _UI_SCALE = max(1.0, float(root.tk.call("tk", "scaling")) / (96.0 / 72.0))
    except Exception:
        _UI_SCALE = 1.0


def UF(size=10, weight="normal"):
    return ("Segoe UI" if IS_WINDOWS else "DejaVu Sans", size, weight)


def _open_url(url: str):
    """Opens a link in the user's browser.

    Plain webbrowser.open() is fine on Windows/macOS or when running as
    a normal user, but fails SILENTLY on Linux when the app was launched
    with `sudo ./uui_py-...` (or via pkexec): the browser would be
    started as root, and browsers like Chrome/Chromium refuse to run as
    root without --no-sandbox, Firefox refuses to attach to the user's
    profile, and root usually has no access to the user's D-Bus session
    bus / XDG_RUNTIME_DIR / Xauthority. The PyInstaller bundle's
    LD_LIBRARY_PATH leaking into the child can also break the system
    browser. So when elevated, hand the URL to xdg-open as the ORIGINAL
    user (SUDO_UID / PKEXEC_UID) with a cleaned-up environment, the same
    way prepare.py's udisksctl step does it.
    """
    if not url:
        return
    if IS_WINDOWS or sys.platform == "darwin":
        webbrowser.open(url)
        return
    threading.Thread(target=_open_url_linux, args=(url,), daemon=True).start()


def _open_url_linux(target: str):
    env = drives._clean_subprocess_env() or os.environ.copy()
    popen_kw = {}
    owner = drives._original_uid_gid()   # None unless root via sudo/pkexec
    if owner:
        import pwd
        uid, gid = owner
        try:
            pw = pwd.getpwuid(uid)
            groups = os.getgrouplist(pw.pw_name, gid)
        except Exception:
            pw, groups = None, [gid]
        runtime = f"/run/user/{uid}"
        if pw:
            env["HOME"] = pw.pw_dir
            env["USER"] = env["LOGNAME"] = pw.pw_name
            xauth = os.path.join(pw.pw_dir, ".Xauthority")
            if not env.get("XAUTHORITY") and os.path.exists(xauth):
                env["XAUTHORITY"] = xauth
        env["XDG_RUNTIME_DIR"] = runtime
        if os.path.exists(f"{runtime}/bus"):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
        # Drop root: user/group/extra_groups need Python 3.9+.
        popen_kw = dict(user=uid, group=gid, extra_groups=groups)
        # A root-only cwd (e.g. the onefile extraction dir) would be
        # unreadable for the unprivileged browser.
        popen_kw["cwd"] = "/"

    for cmd in (["xdg-open", target], ["gio", "open", target],
                ["sensible-browser", target], ["x-www-browser", target]):
        if not shutil.which(cmd[0], path=env.get("PATH")):
            continue
        try:
            proc = subprocess.Popen(
                cmd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, **popen_kw)
        except Exception:
            continue
        try:
            if proc.wait(timeout=3) == 0:
                return
            # non-zero exit: try the next opener
        except subprocess.TimeoutExpired:
            return   # opener is still running (browser launching) - success
    if not owner:
        try:
            webbrowser.open(target)
        except Exception:
            ignored()


def _ventoy_cmp(a, b):
    """-1/0/1 comparing two Ventoy version strings (e.g. "1.0.99"), or None when
    either is missing or has no digits."""
    def parts(v):
        nums = re.findall(r"\d+", v or "")
        return tuple(int(n) for n in nums) if nums else None
    pa, pb = parts(a), parts(b)
    if pa is None or pb is None:
        return None
    n = max(len(pa), len(pb))
    pa, pb = pa + (0,) * (n - len(pa)), pb + (0,) * (n - len(pb))
    return (pa > pb) - (pa < pb)


# ── Buttons ───────────────────────────────────────────────────────────────
# One button class for the whole app: a flat, rounded, anti-aliased button drawn on
# a small Canvas (Tk's native Button can't round its corners, and its border/relief
# looks different on every platform). Three looks, one shape:
#   primary    solid blue (red when danger=True) - the single next step on screen
#   tonal      soft blue fill, blue text - available, but not the thing to do
#   secondary  white face, thin light-gray outline - everything else (red text when
#              danger=True, for buttons that erase something)
# Hover, pressed, keyboard-focus and disabled states are all drawn; the shape is a
# pre-rendered image (cached), so adding buttons costs nothing noticeable.
BTN = {
    "face": "#fdfdfd",
    "border": "#d6d6d6", "border_hover": "#c4c4c4", "face_hover": "#f5f5f5",
    "face_press": "#ececec", "off_face": "#f7f7f7", "off_border": "#ebebeb",
    "off_fg": "#a0a0a0", "off_fill": "#e6e6e6",
    "press_primary": "#3183ca", "press_danger": "#dc5a4f",
    "tonal": "#e3eefa", "tonal_hover": "#d0e3f6", "tonal_press": "#bfd8f1",
    "danger_border": "#e8c3c5", "danger_face_hover": "#fdf1f0", "danger_face_press": "#f8dddb",
    "focus": "#6aa3e8",
}

_BTN_COVER: dict = {}


def _btn_corner_cover(r: int):
    """Anti-aliased coverage of one top-left corner (r x r px): the outer shape and the
    shape inset by the 1px outline. Pure arithmetic, shared by every button."""
    got = _BTN_COVER.get(r)
    if got:
        return got
    ss = 4

    def cover(radius):
        grid = []
        for y in range(r):
            row = []
            for x in range(r):
                hit = 0
                for sy in range(ss):
                    for sx in range(ss):
                        px, py = x + (sx + 0.5) / ss, y + (sy + 0.5) / ss
                        if math.hypot(px - r, py - r) <= radius:
                            hit += 1
                row.append(hit / (ss * ss))
            grid.append(row)
        return grid

    got = (cover(r), cover(r - 1))
    _BTN_COVER[r] = got
    return got


def _btn_mix(a, b, t):
    return (round(a[0] + (b[0] - a[0]) * t), round(a[1] + (b[1] - a[1]) * t),
            round(a[2] + (b[2] - a[2]) * t))


def _btn_image(root, w: int, h: int, r: int, fill: str, border, bg: str):
    """A w x h rounded rectangle as a PhotoImage (cached per Tk root). The corners are
    blended into `bg`, the color of whatever the button sits on."""
    cache = root.__dict__.setdefault("_uui_btn_images", {})
    key = (w, h, r, fill, border, bg)
    img = cache.get(key)
    if img is not None:
        return img
    outer, inner = _btn_corner_cover(r)
    f, b_rgb, g = _hex_to_rgb(fill), (_hex_to_rgb(border) if border else None), _hex_to_rgb(bg)
    edge_rgb = b_rgb or f

    def hx(c):
        return f"#{c[0]:02x}{c[1]:02x}{c[2]:02x}"

    solid_fill, solid_edge = hx(f), hx(edge_rgb)
    rows = []
    for y in range(h):
        ty = y if y < r else (h - 1 - y if y >= h - r else None)
        row = []
        for x in range(w):
            tx = x if x < r else (w - 1 - x if x >= w - r else None)
            if tx is not None and ty is not None:
                c = _btn_mix(g, edge_rgb, outer[ty][tx])
                if b_rgb:
                    c = _btn_mix(c, f, inner[ty][tx])
                row.append(hx(c))
            elif b_rgb and (x == 0 or x == w - 1 or y == 0 or y == h - 1):
                row.append(solid_edge)
            else:
                row.append(solid_fill)
        rows.append(row)
    img = tk.PhotoImage(width=w, height=h)
    img.put(rows)
    cache[key] = img
    return img


class _RoundButton(tk.Canvas):
    """See the block comment above. API-compatible with the tk.Button it replaces:
    configure/config(text=, state=, command=), cget("text"/"state"), invoke(), pack()...
    kind: "primary" | "tonal" | "secondary"; size: "md" (a button bar) | "lg" (inside a
    card); danger=True turns primary red / secondary's text red."""

    def __init__(self, parent, text, command, kind="secondary", size="md", width=None,
                 state="normal", danger=False):
        self._kind, self._danger, self._size = kind, bool(danger), size
        self._text, self._command = text, command
        self._state, self._width_chars = str(state), width
        self._hover = self._pressed = self._focused = False
        big = (size == "lg")
        bold = kind in ("primary", "tonal")
        self._font = UF(11 if big else 9, "bold" if bold else "normal")
        self._fobj = tkfont.Font(font=self._font)
        self._padx = 32 if big else 14
        self._r = S(6) if big else S(5)
        self._min_h = 44 if big else 32
        super().__init__(parent, highlightthickness=0, bd=0, takefocus=True,
                         bg=self._parent_bg())
        self._img_id = self.create_image(0, 0, anchor="nw")
        self._txt_id = self.create_text(0, 0, text=text, font=self._font)
        self._bw = self._bh = 0
        self._layout()
        self.bind("<Enter>", lambda _e: self._set(hover=True))
        self.bind("<Leave>", lambda _e: self._set(hover=False, pressed=False))
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<FocusIn>", lambda _e: self._set(focused=True))
        self.bind("<FocusOut>", lambda _e: self._set(focused=False))
        self.bind("<space>", self._on_key)
        self.bind("<Return>", self._on_key)
        self.bind("<Map>", lambda _e: self._draw())

    # ── look ──────────────────────────────────────────────────────────────
    def _parent_bg(self):
        try:
            return self.master.cget("bg")
        except Exception:
            return C["bg"]

    def _colors(self):
        """(face, outline-or-None, text color) for the current state."""
        k, red = self._kind, self._danger
        if self._state == "disabled":
            if k == "secondary":
                return BTN["off_face"], BTN["off_border"], BTN["off_fg"]
            return BTN["off_fill"], None, BTN["off_fg"]
        hov, prs = self._hover, self._pressed
        if k == "primary":
            face = (BTN["press_danger"] if red else BTN["press_primary"]) if prs else \
                   ((C["danger_hover"] if red else C["primary_hover"]) if hov else
                    (C["danger"] if red else C["primary"]))
            edge = BTN["focus"] if self._focused else None
            return face, edge, "#ffffff"
        if k == "tonal":
            face = BTN["tonal_press"] if prs else (BTN["tonal_hover"] if hov else BTN["tonal"])
            return face, (C["primary"] if self._focused else None), C["primary"]
        # secondary
        if red:
            face = BTN["danger_face_press"] if prs else (BTN["danger_face_hover"] if hov else BTN["face"])
            edge = C["danger"] if (hov or self._focused) else BTN["danger_border"]
            return face, edge, C["danger"]
        face = BTN["face_press"] if prs else (BTN["face_hover"] if hov else BTN["face"])
        edge = C["primary"] if self._focused else (BTN["border_hover"] if hov else BTN["border"])
        return face, edge, C["text"]

    def _layout(self):
        text_w = self._fobj.measure(self._text)
        min_w = 0
        if self._width_chars:
            min_w = self._fobj.measure("0") * int(self._width_chars) + 20
        self._bw = max(text_w + 2 * self._padx, min_w, 2 * self._r + 2)
        self._bh = max(self._min_h, self._fobj.metrics("linespace") + (18 if self._size == "lg" else 14))
        super().configure(width=self._bw, height=self._bh)
        self.coords(self._txt_id, self._bw / 2, self._bh / 2)
        self._draw()

    def _draw(self):
        bg = self._parent_bg()
        super().configure(bg=bg, cursor="arrow" if self._state == "disabled" else "hand2")
        face, edge, fg = self._colors()
        img = _btn_image(self._root(), self._bw, self._bh, self._r, face, edge, bg)
        self.itemconfigure(self._img_id, image=img)
        self.itemconfigure(self._txt_id, text=self._text, fill=fg)

    def _set(self, **kw):
        if "hover" in kw:
            self._hover = kw["hover"]
        if "pressed" in kw:
            self._pressed = kw["pressed"]
        if "focused" in kw:
            self._focused = kw["focused"]
        self._draw()

    # ── behavior ──────────────────────────────────────────────────────────
    def _on_press(self, _e):
        if self._state != "disabled":
            self._set(pressed=True)

    def _on_release(self, e):
        was = self._pressed
        self._set(pressed=False)
        if was and 0 <= e.x < self._bw and 0 <= e.y < self._bh:
            self.invoke()

    def _on_key(self, _e):
        self.invoke()
        return "break"

    def invoke(self):
        if self._state == "disabled" or not self._command:
            return None
        return self._command()

    def set_quiet(self, quiet: bool):
        """Quiet = tonal (soft blue) instead of solid: the same action, presented as
        available rather than as the thing to do next."""
        self._kind = "tonal" if quiet else "primary"
        self._draw()

    # ── tk.Button-compatible configure/cget ────────────────────────────────
    def configure(self, cnf=None, **kw):
        if isinstance(cnf, dict):
            kw = {**cnf, **kw}
        elif cnf is not None:            # configure("option") query
            return super().configure(cnf)
        if not kw:
            return super().configure()
        relayout = False
        if "text" in kw:
            self._text = str(kw.pop("text"))
            relayout = True
        if "state" in kw:
            self._state = str(kw.pop("state"))
            if self._state == "disabled":
                self._hover = self._pressed = False
        if "command" in kw:
            self._command = kw.pop("command")
        if "width" in kw:
            self._width_chars = kw.pop("width")
            relayout = True
        kw.pop("font", None)
        res = super().configure(**kw) if kw else None
        if relayout:
            self._layout()
        else:
            self._draw()
        return res

    config = configure

    def cget(self, key):
        if key == "text":
            return self._text
        if key == "state":
            return self._state
        if key == "command":
            return self._command
        return super().cget(key)


def _win_button(parent, text, command, width=None, state="normal", danger=False):
    """The standard (non-primary) button - flat white, thin outline, rounded."""
    return _RoundButton(parent, text, command, kind="secondary", size="md", width=width,
                        state=state, danger=danger)


def _primary_button(parent, text, command, state="normal", size="lg", danger=False):
    """The filled call-to-action button: one per screen at most. size "lg" is the
    big one inside a card, "md" fits a button bar."""
    return _RoundButton(parent, text, command, kind="primary", size=size, state=state,
                        danger=danger)


def _notice(parent, text="", wrap=520):
    """The amber "heads up" strip (colored bar + tinted text) used for anything that
    erases or is easy to get wrong. The text label is .text_lbl."""
    f = tk.Frame(parent, bg=C["warn_bg"])
    tk.Frame(f, bg=C["warn"], width=4).pack(side="left", fill="y")
    f.text_lbl = tk.Label(f, text=text, bg=C["warn_bg"], fg=C["warn_text"], font=UF(9),
                          anchor="w", justify="left", wraplength=wrap)
    f.text_lbl.pack(side="left", padx=10, pady=8)
    return f


def _os_notice(parent, text="", wrap=520):
    """The red strip that says what is already on a drive about to be erased (an
    installed Windows/macOS/Linux, encrypted partitions - see oscheck.py)."""
    f = tk.Frame(parent, bg=C["res_bad_bg"])
    tk.Frame(f, bg=C["danger"], width=4).pack(side="left", fill="y")
    f.text_lbl = tk.Label(f, text=text, bg=C["res_bad_bg"], fg=C["danger"], font=UF(9, "bold"),
                          anchor="w", justify="left", wraplength=wrap)
    f.text_lbl.pack(side="left", padx=10, pady=8)
    return f


def _card(parent, bg=None, padx=18, pady=(12, 14)):
    """A soft tinted panel with a 1px border - the "card" look of the Step 2 prepare
    card, for any group of related content. Returns (outer, inner): pack/grid
    `outer` where the card goes, build the content in `inner`."""
    bg = bg or C["panel"]
    outer = tk.Frame(parent, bg=C["card_border"])
    face = tk.Frame(outer, bg=bg)
    face.pack(fill="both", expand=True, padx=1, pady=1)
    inner = tk.Frame(face, bg=bg)
    inner.pack(fill="both", expand=True, padx=padx, pady=pady)
    return outer, inner


def _elide_middle(text: str, font, max_px: int) -> str:
    """text, shortened in the middle with an ellipsis so it measures at most
    max_px in `font` - keeps the start and the end (the version and extension of
    an ISO name are usually what tells files apart)."""
    if font.measure(text) <= max_px:
        return text
    ell = "\u2026"
    lo, hi = 0, len(text)
    while lo < hi:                          # most characters that still fit
        mid = (lo + hi + 1) // 2
        head = (mid + 1) // 2
        cand = text[:head] + ell + text[len(text) - (mid - head):]
        if font.measure(cand) <= max_px:
            lo = mid
        else:
            hi = mid - 1
    head = (lo + 1) // 2
    return text[:head] + ell + text[len(text) - (lo - head):] if lo else ell


def _heading(parent, eyebrow="", title="", sub="", bg=None, size=13, wrap=540):
    """The shared heading block: a small blue all-caps eyebrow (where you are), a bold
    title (what this is) and an optional muted line (what it does). Any part may be
    left out. The labels are exposed as .eyebrow_lbl / .title_lbl / .sub_lbl so a
    screen can change its wording later."""
    bg = bg or parent.cget("bg")
    f = tk.Frame(parent, bg=bg)
    f.eyebrow_lbl = f.title_lbl = f.sub_lbl = None
    if eyebrow:
        f.eyebrow_lbl = tk.Label(f, text=eyebrow, bg=bg, fg=C["primary"],
                                 font=UF(8, "bold"), anchor="w")
        f.eyebrow_lbl.pack(anchor="w")
    if title:
        f.title_lbl = tk.Label(f, text=title, bg=bg, fg=C["text"], font=UF(size, "bold"),
                               anchor="w", justify="left", wraplength=wrap)
        f.title_lbl.pack(anchor="w", pady=(2 if eyebrow else 0, 0))
    if sub:
        f.sub_lbl = tk.Label(f, text=sub, bg=bg, fg=C["muted"], font=UF(9), anchor="w",
                             justify="left", wraplength=wrap)
        f.sub_lbl.pack(anchor="w", pady=(3, 0))
    return f


def _flow_chip(parent, number: int, text: str, active: bool, bg: str):
    """A numbered step marker for the 'what happens next' row: a filled
    circle for the step you are on, an outlined one for those still ahead."""
    f = tk.Frame(parent, bg=bg)
    cv = tk.Canvas(f, width=22, height=22, bg=bg, highlightthickness=0)
    cv.pack(side="left")
    if active:
        cv.create_oval(1, 1, 21, 21, fill=C["primary"], outline=C["primary"])
        num_fg = "#ffffff"
    else:
        cv.create_oval(1, 1, 21, 21, fill=bg, outline="#9aa7b8", width=1)
        num_fg = "#6b7788"
    cv.create_text(11, 11, text=str(number), fill=num_fg, font=UF(9, "bold"))
    tk.Label(f, text=text, bg=bg, fg=C["text"] if active else "#6b7788",
             font=UF(9, "bold" if active else "normal")).pack(side="left", padx=(6, 0))
    return f


# Whether hover tooltips show at all - toggled by the "Enable tooltips"
# checkbox on the About tab (see _build_about_view()). Read by
# _Tooltip._schedule(). A plain module-level flag rather than a Tk
# BooleanVar since _Tooltip instances (attached via _add_tooltip()
# throughout _build_ui()) are plentiful and cheap - they just check this
# each time the mouse enters, rather than each needing its own trace on
# a shared Var. Session-only by design: defaults to disabled on every
# launch and is never persisted to disk.
TOOLTIPS_ENABLED = False

# Every live _Tooltip instance, so _set_tooltips_enabled() can immediately
# hide any tooltip currently on screen when the user unchecks the box,
# rather than leaving it up until the next mouse-leave.
_ALL_TOOLTIPS: list["_Tooltip"] = []


def _set_tooltips_enabled(enabled: bool):
    """Flips the global tooltip switch for the current session, and
    immediately hides any tooltip currently on screen."""
    global TOOLTIPS_ENABLED
    TOOLTIPS_ENABLED = enabled
    if not enabled:
        for tip in _ALL_TOOLTIPS:
            tip._hide()



def _norm_letter(x) -> str:
    x = str(x or "").rstrip("\\/").upper()
    return x if x.endswith(":") else x + ":"


class _Tooltip:
    """Small delayed hover tooltip - a borderless Toplevel positioned just
    below the cursor, shown after a short pause and torn down on <Leave>
    or <Button-1>. Attached via _add_tooltip() rather than instantiated
    directly. Gated on the module-level TOOLTIPS_ENABLED flag."""

    _DELAY_MS = 500

    def __init__(self, widget, text: str):
        self.widget = widget
        self.text = text
        self._after_id = None
        self._tip: tk.Toplevel | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<Button-1>", self._hide, add="+")
        _ALL_TOOLTIPS.append(self)

    def _schedule(self, _event=None):
        if not TOOLTIPS_ENABLED:
            return
        self._cancel()
        self._after_id = self.widget.after(self._DELAY_MS, self._show)

    def _cancel(self):
        if self._after_id is not None:
            self.widget.after_cancel(self._after_id)
            self._after_id = None

    def _show(self):
        if self._tip is not None or not self.widget.winfo_exists():
            return
        x = self.widget.winfo_rootx() + 12
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        self._tip = tk.Toplevel(self.widget)
        self._tip.wm_overrideredirect(True)
        self._tip.wm_geometry(f"+{x}+{y}")
        try:
            self._tip.wm_attributes("-topmost", True)
        except Exception:
            ignored()
        tk.Label(self._tip, text=self.text, bg="#ffffe0", fg="#000000",
                 font=UF(8), relief="solid", bd=1, wraplength=280,
                 justify="left", padx=6, pady=3).pack()

    def _hide(self, _event=None):
        self._cancel()
        if self._tip is not None:
            self._tip.destroy()
            self._tip = None


def _add_tooltip(widget, text: str):
    """Attaches a hover tooltip with the given text to widget. Used on the
    important, not-entirely-self-explanatory controls throughout the app -
    see each call site for what it's explaining. Returns the tooltip, whose .text can
    be changed later (the Wipe Disk link does, to say why it is greyed out)."""
    return _Tooltip(widget, text)


def _setup_cross_platform_ttk_style(root):
    """Pins ttk to the "clam" theme on every OS (instead of native
    "vista"/"winnative" on Windows). "clam" is a pure-Tcl theme, not a
    wrapper around native widget drawing, so it paints identically
    regardless of platform - this is what makes Combobox/Progressbar/
    Scrollbar match pixel-for-pixel across Windows and Linux, rather than
    each OS rendering its own theme's borders/padding/arrows.

    Called once per Tk interpreter (UUIApp's own root in __init__). ttk
    themes/styles are per-interpreter and don't carry over between
    separate Tk() roots, so any future dialog that adds its own ttk
    widgets on a separate root would need to call this too. Wrapped
    defensively - a missing/renamed theme should never prevent the app
    from starting."""
    try:
        style = ttk.Style(root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("TCombobox", fieldbackground=C["entry_bg"],
                         background=C["btn_bg"], foreground=C["text"],
                         arrowcolor=C["text"], bordercolor=C["card_border"],
                         lightcolor=C["entry_bg"], darkcolor=C["card_border"])
        style.map("TCombobox", fieldbackground=[("readonly", C["entry_bg"])])
        style.configure("Progress.Horizontal.TProgressbar",
                         background=C["progress_fg"],
                         troughcolor=C["progress_trough"],
                         bordercolor=C["card_border"],
                         lightcolor=C["progress_fg"],
                         darkcolor=C["progress_fg"])
        # Plain tk.Scrollbar draws using each OS's native scrollbar look
        # (thin flat Windows-style vs. wider Motif/X11-style on Linux) -
        # styled here and used everywhere via _v_scrollbar() so scrollbars
        # match across platforms too.
        style.configure("Vertical.TScrollbar", background=C["btn_bg"],
                         troughcolor=C["bg"], bordercolor=C["card_border"],
                         arrowcolor=C["text"], gripcount=0, relief="flat")
        style.map("Vertical.TScrollbar", background=[("active", C["btn_active"])])
    except Exception:
        ignored()


def _v_scrollbar(parent, command=None):
    """A vertical ttk.Scrollbar pinned to the cross-platform-styled
    "Vertical.TScrollbar" look (see _setup_cross_platform_ttk_style()) -
    used everywhere in place of a bare tk.Scrollbar so scrollbars render
    the same on Windows and Linux instead of each OS's native style."""
    return ttk.Scrollbar(parent, orient="vertical", command=command,
                          style="Vertical.TScrollbar")


# ── Anti-aliased icon rendering (search icon, breathing-dot spinner) ───────
# Ported from yumi_py's yumi_gui.py. Renders small glyphs (a magnifier, a
# pulsing dot) via manual sub-pixel coverage rasterization fed into a
# tk.PhotoImage, rather than either raw Tk Canvas primitives (create_oval/
# create_line - not anti-aliased at all, visibly jagged at this size) or
# Pillow (this file's own former approach for the search icon - correct,
# but an extra dependency that none of this app's three build scripts
# actually installs, so it silently fell back to the plain-Canvas jagged
# path in every real build anyway; see the manylinux2014 build's own
# libjpeg-turbo-devel story in yumi_py's build script for why an optional-
# at-runtime Pillow dependency is more of a build liability than it looks).
# This is pure stdlib Tkinter - nothing to install, nothing to compile, no
# wheel-availability concerns on any target, including older-glibc Linux
# builds.
def _hex_to_rgb(h: str) -> Tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _dist_point_to_segment(px: float, py: float, x1: float, y1: float,
                            x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    if dx == 0 and dy == 0:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    nx, ny = x1 + t * dx, y1 + t * dy
    return math.hypot(px - nx, py - ny)


def _render_coverage(size: int, hit_test, supersample: int = 6):
    """Rasterizes hit_test(x, y) -> bool (in 0..size icon-space
    coordinates) at `supersample`x resolution, then box-filters back
    down to `size`x`size`, producing a per-pixel 0.0-1.0 coverage grid.
    That downsample step is the anti-aliasing."""
    ss = size * supersample
    mask = [[False] * ss for _ in range(ss)]
    for j in range(ss):
        y = (j + 0.5) / supersample
        row = mask[j]
        for i in range(ss):
            x = (i + 0.5) / supersample
            row[i] = hit_test(x, y)
    cov = [[0.0] * size for _ in range(size)]
    total_sub = supersample * supersample
    for oy in range(size):
        base_j = oy * supersample
        for ox in range(size):
            base_i = ox * supersample
            hit_count = 0
            for sy in range(supersample):
                row = mask[base_j + sy]
                for sx in range(supersample):
                    if row[base_i + sx]:
                        hit_count += 1
            cov[oy][ox] = hit_count / total_sub
    return cov


def _coverage_to_photoimage(cov, fg_hex: str, bg_hex: str) -> tk.PhotoImage:
    """Colors a coverage grid from _render_coverage into a PhotoImage,
    blending fg/bg per-pixel by that pixel's coverage fraction."""
    fg = _hex_to_rgb(fg_hex)
    bg = _hex_to_rgb(bg_hex)
    rows = []
    for cov_row in cov:
        hex_row = []
        for t in cov_row:
            r = round(bg[0] + (fg[0] - bg[0]) * t)
            g = round(bg[1] + (fg[1] - bg[1]) * t)
            b = round(bg[2] + (fg[2] - bg[2]) * t)
            hex_row.append(f"#{r:02x}{g:02x}{b:02x}")
        rows.append(hex_row)
    img = tk.PhotoImage(width=len(cov[0]) if cov else 0, height=len(cov))
    img.put(rows)
    return img


def _make_search_icon_hit_test(size: int = 16):
    """Magnifying-glass layout: same proportions as this app's original
    hand-drawn/Pillow version (lens in the upper-left, handle reaching
    to the bottom-right corner), just expressed as a hit-test for
    _render_coverage instead of Canvas/Pillow drawing calls."""
    cx, cy = size * 0.40, size * 0.40
    lens_r = size * 0.30
    stroke = max(1.5, size * 0.075)
    half = stroke / 2
    hx1, hy1 = cx + lens_r * 0.70, cy + lens_r * 0.70
    hx2, hy2 = size * 0.86, size * 0.86

    def hit(x, y):
        if abs(math.hypot(x - cx, y - cy) - lens_r) <= half:
            return True
        return _dist_point_to_segment(x, y, hx1, hy1, hx2, hy2) <= half

    return hit


_BREATH_FRAMES = 30  # frames per full grow-and-fade-then-shrink-and-dim breath
_breath_coverage_cache: Dict[int, List] = {}


def _build_breath_coverage_frames(size: int, supersample: int = 6,
                                   breath_frames: int = _BREATH_FRAMES,
                                   min_r_frac: float = 0.14, max_r_frac: float = 0.34):
    """One full "breath" cycle - a dot growing and brightening, then
    shrinking and dimming, sine-eased - as a list of anti-aliased
    coverage grids. Precomputes the one per-pixel quantity that's
    expensive and frame-invariant (squared distance from center) once,
    then each frame only does a cheap threshold compare against that.
    Brightness is folded in by scaling each frame's coverage by that
    frame's own `t` (0..1..0), so the dot fades toward the background
    at the same time it shrinks, not just at the very edge."""
    ss = size * supersample
    cx = cy = ss / 2
    total_sub = supersample * supersample

    dist2 = []
    for j in range(ss):
        dy = (j + 0.5) - cy
        dy2 = dy * dy
        for i in range(ss):
            dx = (i + 0.5) - cx
            dist2.append((i, j, dx * dx + dy2))

    frames = []
    for f in range(breath_frames):
        t = (math.sin(2 * math.pi * f / breath_frames) + 1) / 2
        r = size * (min_r_frac + (max_r_frac - min_r_frac) * t) * supersample
        r2 = r * r
        counts: Dict[Tuple[int, int], int] = {}
        for i, j, d2 in dist2:
            if d2 <= r2:
                ox, oy = i // supersample, j // supersample
                if 0 <= ox < size and 0 <= oy < size:
                    counts[(ox, oy)] = counts.get((ox, oy), 0) + 1
        cov = [[0.0] * size for _ in range(size)]
        for (ox, oy), c in counts.items():
            cov[oy][ox] = min(1.0, (c / total_sub) * t)
        frames.append(cov)

    return frames


def _get_breath_coverage_frames(size: int):
    """Coverage grids for one full breath cycle, cached per icon size -
    purely geometric, so the same frames are reused across every
    Spinner instance of that size; only _coverage_to_photoimage's
    per-pixel color blend needs redoing if the color/bg ever change."""
    if size not in _breath_coverage_cache:
        _breath_coverage_cache[size] = _build_breath_coverage_frames(size)
    return _breath_coverage_cache[size]


class _LinkButton(tk.Label):
    """A text link that acts like a button: underlined, hand cursor, hover colour, a focus
    ring and Tab / Enter / Space support (a plain Label has none of these), and a real
    disabled state - configure(state="disabled") greys it, drops the hand cursor, takes it
    out of the Tab order and makes clicks do nothing, so callers can treat it like the
    buttons it replaces. danger=True is the red look for an erasing action."""

    _HOVER = {"accent": "#004f93", "danger": "#9f2014"}

    def __init__(self, parent, text, command, danger=False, **kw):
        bg = parent.cget("bg")
        self._kind = "danger" if danger else "accent"
        self._command = command
        self._enabled = True
        self._hover = False
        super().__init__(parent, text=text, bg=bg, fg=C[self._kind], font=UF(9, "underline"),
                         cursor="hand2", takefocus=1, bd=0, padx=1, pady=1,
                         highlightthickness=1, highlightbackground=bg,
                         highlightcolor=C[self._kind], **kw)
        self.bind("<Button-1>", self._invoke, add="+")
        self.bind("<Return>", self._invoke, add="+")
        self.bind("<KP_Enter>", self._invoke, add="+")
        self.bind("<space>", self._invoke, add="+")
        self.bind("<Enter>", lambda _e: self._set_hover(True), add="+")
        self.bind("<Leave>", lambda _e: self._set_hover(False), add="+")

    def _set_hover(self, on: bool):
        self._hover = on
        self._restyle()

    def _restyle(self):
        if not self._enabled:
            fg = C["muted"]
        elif self._hover:
            fg = self._HOVER[self._kind]
        else:
            fg = C[self._kind]
        tk.Label.configure(self, fg=fg, cursor="hand2" if self._enabled else "arrow",
                           takefocus=1 if self._enabled else 0)

    def _invoke(self, _event=None):
        if self._enabled and self._command:
            self._command()
        return "break"

    def configure(self, cnf=None, **kw):
        if "state" in kw:
            self._enabled = kw.pop("state") != "disabled"
            self._restyle()
        if cnf or kw:
            return tk.Label.configure(self, cnf, **kw)
    config = configure


class Spinner(tk.Canvas):
    """A small, fixed-footprint "busy" indicator: a dot that breathes -
    growing and brightening, then shrinking and fading back toward the
    background, on a smooth sine wave. Pure Tkinter, no Pillow.

    Fixed canvas size regardless of idle/spinning state, so nothing
    beside it ever gets bumped. Fully blank while idle/stopped.

    Usage: create once, pack/place it wherever a spinner is needed, then
    call start()/stop() around the background work.
    """

    TICK_MS = 35

    def __init__(self, parent, size: int = 14, color: str = None,
                 bg: str = None, **kw):
        self._size = size
        bg_color = bg or C["bg"]
        super().__init__(parent, width=size, height=size,
                          bg=bg_color, highlightthickness=0, **kw)
        self._color = color or C["accent"]
        self._bg_color = bg_color
        self._after_id = None
        self._frame_idx = 0
        self._frames: List = []
        self._frame_colors = None
        self._image_id = None

    def start(self):
        """Idempotent - safe to call again while already spinning."""
        if self._after_id is not None:
            return
        colors = (self._color, self._bg_color)
        if not self._frames or self._frame_colors != colors:
            coverage_frames = _get_breath_coverage_frames(self._size)
            self._frames = [_coverage_to_photoimage(cov, *colors) for cov in coverage_frames]
            self._frame_colors = colors
        self._frame_idx = 0
        self._tick()

    def _tick(self):
        if self._image_id is None:
            self._image_id = self.create_image(
                self._size / 2, self._size / 2, image=self._frames[0])
        self.itemconfig(self._image_id, image=self._frames[self._frame_idx])
        self._frame_idx = (self._frame_idx + 1) % len(self._frames)
        self._after_id = self.after(self.TICK_MS, self._tick)

    def stop(self):
        if self._after_id is not None:
            self.after_cancel(self._after_id)
            self._after_id = None
        if self._image_id is not None:
            self.delete(self._image_id)
            self._image_id = None


def _round_rect_points(x0, y0, x1, y1, r):
    """Point list for a rounded rectangle drawn as a smooth polygon."""
    r = max(0, min(r, (x1 - x0) / 2, (y1 - y0) / 2))
    return [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
            x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]


class DropZone(tk.Canvas):
    """A place to drop files (and click to browse): a dashed rounded outline with a
    small "into the tray" arrow. Two sizes:

      big=False - a pill sized to its text, for a heading row or a toolbar;
      big=True  - a roomy empty-state area with a title and a muted second line.

    States: idle (dashed, quiet), hover (mouse over it: solid blue edge, light blue
    fill - it is clickable), active (files are being dragged over it, where the
    platform reports that), and flash() (a short highlight after a drop, so the
    drop is seen to have landed). command() runs on click."""

    IDLE_EDGE = "#9fb3cc"
    IDLE_FILL = "#f7faff"

    def __init__(self, parent, text, sub="", command=None, big=False, bg=None,
                 height=None, min_width=0):
        bg = bg or parent.cget("bg")
        self._big = big
        h = S(height or (96 if big else 26))
        super().__init__(parent, height=h, bg=bg, highlightthickness=0, bd=0,
                         cursor="hand2" if command else "")
        self._text, self._sub, self._cmd = text, sub, command
        self._hover = self._active = False
        self._flash_after = None
        self._min_w = S(min_width)
        self._f_main = tkfont.Font(font=UF(10, "bold") if big else UF(9, "bold"))
        self._f_sub = tkfont.Font(font=UF(9))
        if not big:
            self._fit_width()
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        if command:
            self.bind("<Button-1>", lambda e: command())

    # -- public --
    def set_text(self, text, sub=None):
        self._text = text
        if sub is not None:
            self._sub = sub
        if not self._big:
            self._fit_width()
        self._draw()

    def set_active(self, on: bool):
        if bool(on) != self._active:
            self._active = bool(on)
            self._draw()

    def flash(self, ms=700):
        self.set_active(True)
        if self._flash_after:
            try:
                self.after_cancel(self._flash_after)
            except Exception:
                ignored()
        self._flash_after = self.after(ms, lambda: self.set_active(False))

    # -- drawing --
    def _fit_width(self):
        w = S(12) + S(14) + S(8) + self._f_main.measure(self._text) + S(14)
        self.configure(width=max(w, self._min_w))

    def _set_hover(self, on):
        self._hover = on
        self._draw()

    def _draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 4 or h < 4:
            w, h = int(self.cget("width")), int(self.cget("height"))
        lit = self._hover or self._active
        edge = C["primary"] if lit else self.IDLE_EDGE
        fill = C["quiet_bg"] if lit else self.IDLE_FILL
        r = S(12) if self._big else (h - 2) // 2
        self.create_polygon(_round_rect_points(1, 1, w - 2, h - 2, r), smooth=True,
                            fill=fill, outline=edge, width=max(1, S(1.4) if lit else S(1)),
                            dash=() if lit else (5, 3))
        fg = C["primary"]
        if self._big:
            cy = h // 2 - S(14)
            self._icon(w // 2, cy, S(11), fg)
            self.create_text(w // 2, cy + S(24), text=self._text, font=self._f_main,
                             fill=C["text"])
            if self._sub:
                self.create_text(w // 2, cy + S(42), text=self._sub, font=self._f_sub,
                                 fill=C["muted"])
        else:
            x = S(12) + S(7)
            self._icon(x, h // 2, S(7), fg)
            self.create_text(x + S(7) + S(8), h // 2, text=self._text, anchor="w",
                             font=self._f_main, fill=fg)

    def _icon(self, cx, cy, r, color):
        """A down arrow into an open tray, centred on (cx, cy), half-size r."""
        lw = max(1, S(1.6))
        self.create_line(cx, cy - r, cx, cy + r * 0.25, fill=color, width=lw, capstyle="round")
        self.create_line(cx - r * 0.45, cy - r * 0.2, cx, cy + r * 0.25, cx + r * 0.45, cy - r * 0.2,
                         fill=color, width=lw, capstyle="round", joinstyle="round")
        self.create_line(cx - r, cy + r * 0.2, cx - r, cy + r * 0.8, cx + r, cy + r * 0.8,
                         cx + r, cy + r * 0.2, fill=color, width=lw, capstyle="round",
                         joinstyle="round")


class ThinProgress(tk.Frame):
    """Slim determinate progress bar built the same way as the drive-capacity bar
    (a trough Frame with a fill Frame placed at relwidth=value/100). ttk's clam theme
    can't be made this thin reliably across platforms. Supports the only API the app
    uses on a progress bar: bar["value"] = 0..100 (and reading it back)."""

    def __init__(self, master, height: int = 5, **kw):
        super().__init__(master, bg=C["progress_trough"], height=height,
                         highlightthickness=0, bd=0, **kw)
        self.pack_propagate(False)
        self._fill = tk.Frame(self, bg=C["progress_fg"], highlightthickness=0, bd=0)
        self._fill.place(x=0, y=0, relheight=1, relwidth=0)
        self._value = 0.0

    def _set(self, v):
        try:
            v = max(0.0, min(100.0, float(v)))
        except (TypeError, ValueError):
            v = 0.0
        self._value = v
        self._fill.place_configure(relwidth=v / 100.0)

    def __setitem__(self, key, val):
        if key == "value":
            self._set(val)
        else:
            super().__setitem__(key, val)

    def __getitem__(self, key):
        if key == "value":
            return self._value
        return super().__getitem__(key)

    def configure(self, cnf=None, **kw):
        if "value" in kw:
            self._set(kw.pop("value"))
        if cnf or kw:
            return super().configure(cnf, **kw)

    config = configure


# ── Saying what an erase covers ─────────────────────────────────────────
# Prepare and Wipe Disk erase the whole physical disk, not just the drive letter /
# mount point that was picked - so every message about them names the disk and its
# volumes. Adding or removing ISOs only touches files on the picked volume.

# What else an erase takes with it, in each platform's own words: Windows users
# know volumes (drive letters); Linux users know partitions.
ERASE_ALSO = ("including any other volumes or partitions on it" if IS_WINDOWS
              else "including any other partitions on it")


def drive_mounted_roots(d) -> list:
    """Mounted letters (Windows) / folders (Linux) of every partition on drive d's
    disk. Does real I/O (per-letter disk queries / lsblk) - call it right before a
    confirmation, not on every redraw."""
    if not d:
        return []
    out: list = []
    try:
        if IS_WINDOWS:
            num = d.get("disk_num") if d.get("disk_num") not in (None, "") else d.get("phys_drive")
            letters = list(d.get("letters") or [])
            if num not in (None, ""):
                letters += guard.windows_letters_on_disk(num)
            for l in letters:
                l = str(l)
                if len(l) >= 2 and l[1] == ":" and f"{l[0].upper()}:" not in out:
                    out.append(f"{l[0].upper()}:")
        else:
            dev = d.get("device") or ""
            if dev.startswith("/dev/"):
                out = guard._linux_mountpoints(dev)
            if d.get("path") and d["path"] not in out:
                out.append(d["path"])
    except Exception:
        ignored()
    return out


def drive_erase_scope(d, roots=None) -> str:
    """The physical disk an erase covers, the way people can recognise it:
    "Disk 2 (E:, F:)" on Windows, "/dev/sdb (/media/lance/USB)" on Linux. Without
    `roots` (drive_mounted_roots) only what the drive dict already lists is named."""
    if not d:
        return "this drive"
    if IS_WINDOWS:
        num = d.get("disk_num") if d.get("disk_num") not in (None, "") else d.get("phys_drive")
        disk = f"Disk {num}" if num not in (None, "") else ""
        if roots is None:
            roots = list(d.get("letters") or []) or [str(d.get("device") or d.get("path") or "")]
        vols = []
        for r in roots:
            r = str(r)
            if len(r) >= 2 and r[1] == ":" and r[0].isalpha() and f"{r[0].upper()}:" not in vols:
                vols.append(f"{r[0].upper()}:")
    else:
        dev = str(d.get("device") or "")
        disk = dev if dev.startswith("/dev/") else ""
        if roots is None:
            roots = [d["path"]] if d.get("path") else []
        vols = list(dict.fromkeys(str(r) for r in roots if r))
    if vols:
        shown = ", ".join(vols[:4]) + (f", +{len(vols) - 4} more" if len(vols) > 4 else "")
        return f"{disk} ({shown})" if disk else shown
    return disk or "this drive"


def disk_erase_words(d, roots=None) -> str:
    """'everything on Disk 2 (E:, F:), including any other volumes or partitions on it'."""
    return f"everything on {drive_erase_scope(d, roots)}, {ERASE_ALSO}"


def drive_volume_name(d) -> str:
    """The volume ISOs are added to / removed from: 'E:' on Windows, the mount point
    on Linux - the only part of the disk those actions touch."""
    if not d:
        return "the drive"
    if IS_WINDOWS:
        r = str(d.get("device") or d.get("path") or "")
        return f"{r[0].upper()}:" if len(r) >= 2 and r[1] == ":" and r[0].isalpha() else "the drive"
    return str(d.get("path") or d.get("device") or "the drive")


class PrepareDriveDialog(tk.Toplevel):
    """Modal "Prepare this drive" (fresh install, erases the drive) or "Update the
    UUI bootloader" (leaves the data partition alone) window.

    It replaces the old always-visible "Boot Prep Options" box in the Step 1
    sidebar and the stacked yes/no prompts: the options now sit in the same place
    as the confirmation, so they are seen right before the drive is erased.

    `vars_` holds the app's shared Tk variables (keys: nosb, fs, reserve). The
    dialog edits local copies and only writes them back when the user confirms, so
    Cancel changes nothing. `result` is True once confirmed.
    """

    FS_HELP = {
        "EXFAT": "Works on Windows, macOS and Linux with no 4 GB file limit. Best for most people.",
        "NTFS": "Windows-native and no 4 GB file limit. Some older BIOS/UEFI firmware won't boot from it.",
    }
    PRESET_GB = (4, 8, 16, 32, 64, 128)
    BOOT_PART_GB = 0.032          # Ventoy's VTOYEFI partition
    # What must stay for ISOs: the hard floor fits one large ISO (Windows ~5-7 GB) with
    # headroom for a second small one; below WARN_DATA_GB the drive holds only a couple.
    MIN_DATA_GB = 8.0
    WARN_DATA_GB = 16.0
    AVG_ISO_GB = 4.5

    def __init__(self, parent, mode: str, name: str, detail: str, total_gb: float,
                 vars_: dict, removable: bool = True, confirm_token: str = "",
                 unreadable: bool = False, version_text: str = "", note_text: str = "",
                 action_text: str = "", install_note: str = "", os_warning: str = "",
                 must_type: bool = False, erase_scope: str = "this drive"):
        super().__init__(parent)
        self.result = False
        self._vars = vars_
        self._install = (mode == "install")
        self._total = float(total_gb or 0)
        # ERASE is typed when the drive doesn't look like removable USB, or
        # when it appears to hold an installed OS / encrypted partitions (must_type).
        self._token = ((confirm_token or "").strip()
                       if (self._install and (not removable or must_type)) else "")

        reinstall = (not self._install) and action_text == "Reinstall"
        self.title("Prepare this drive" if self._install else
                   ("Reinstall the UUI bootloader" if reinstall else "Update the UUI bootloader"))
        self.configure(bg=C["bg"])
        self.resizable(False, False)
        try:
            self.transient(parent)
        except Exception:
            ignored()
        wrap = 520
        panel = C["panel"]

        self.v_fs = StringVar(value=vars_["fs"].get())
        self.v_res = StringVar(value=(vars_["reserve"].get() or "0"))
        self.v_sb = BooleanVar(value=not vars_["nosb"].get())     # checked = Secure Boot supported
        self.v_confirm = StringVar()
        # Largest reserve that still leaves MIN_DATA_GB for ISOs (0 when the drive size is unknown).
        self._maxgb = (float(max(0, int(self._total - self.BOOT_PART_GB - self.MIN_DATA_GB)))
                       if self._total else 0.0)
        self._synced = 0.0       # slider position we last set from code (see _on_scale)
        try:   # a remembered reserve from a bigger drive must not carry over
            if self._total and float(self.v_res.get() or 0) > self._maxgb:
                self.v_res.set("0")
        except ValueError:
            self.v_res.set("0")

        def label(parent_, text, fg=None, bold=False, size=9, pady=(0, 0), padx=20, **kw):
            lb = tk.Label(parent_, text=text, bg=parent_.cget("bg"), fg=fg or C["text"],
                          font=UF(size, "bold") if bold else UF(size), justify="left",
                          anchor="w", wraplength=wrap, **kw)
            lb.pack(fill="x", padx=padx, pady=pady)
            return lb

        def section(text, pady=(14, 2)):
            # Small blue caps, the same eyebrow style as the headings in the main window.
            tk.Label(self, text=text, bg=C["bg"], fg=C["primary"], font=UF(8, "bold"),
                     anchor="w").pack(fill="x", padx=20, pady=pady)

        _heading(self, "PREPARE DRIVE" if self._install else
                 ("REINSTALL BOOTLOADER" if reinstall else "UPDATE BOOTLOADER"),
                 "Prepare this drive for UUI" if self._install else
                 ("Reinstall the UUI bootloader" if reinstall else "Update the UUI bootloader"),
                 size=14, bg=C["bg"]).pack(fill="x", padx=20, pady=(16, 8))

        # ── What drive is this? ───────────────────────────────────────────────
        card_outer, card = _card(self, padx=0, pady=(0, 0))
        card_outer.pack(fill="x", padx=20)
        label(card, name, bold=True, size=10, pady=(8, 0), padx=12)
        if detail:
            label(card, detail, fg=C["muted"], padx=12)
        if self._install:
            if install_note:
                label(card, install_note, padx=12, pady=(4, 0))
            warn_txt = [f"Everything on {erase_scope} will be erased, {ERASE_ALSO}. "
                        "This cannot be undone."]
            if unreadable:
                warn_txt.append("UUI-Python can't read a filesystem on this drive, but it may "
                                "still hold data (for example, an image written to it).")
            if not removable:
                warn_txt.append("This doesn't look like a removable USB drive. Make sure it "
                                "isn't an internal or system disk.")
            if os_warning:
                _os_notice(card, os_warning, wrap=wrap - 50).pack(fill="x", padx=12, pady=(8, 0))
            _notice(card, "\n".join(warn_txt), wrap=wrap - 50).pack(
                fill="x", padx=12, pady=(8, 0))
        else:
            if version_text:
                label(card, version_text, padx=12, pady=(2, 0))
            label(card, "Your ISOs and persistence files are not touched.", fg=C["muted"], padx=12)
            if note_text:
                label(card, note_text, fg=C["muted"], padx=12)
        tk.Frame(card, bg=panel, height=8).pack()

        # ── Options (fresh install only) ──────────────────────────────────────
        if self._install:
            section("STORAGE FILESYSTEM")
            frow = tk.Frame(self, bg=C["bg"])
            frow.pack(fill="x", padx=20)
            # Ventoy2Disk.sh has no filesystem option, so on Linux the partition is always exFAT.
            fs_values = ["EXFAT", "NTFS"] if IS_WINDOWS else ["EXFAT"]
            if self.v_fs.get() not in fs_values:
                self.v_fs.set("EXFAT")
            self.fs_menu = ttk.Combobox(frow, textvariable=self.v_fs, state="readonly", width=8,
                                        font=UF(9), values=fs_values)
            self.fs_menu.pack(side="left")
            self.fs_help = tk.Label(frow, text="", bg=C["bg"], fg=C["muted"], font=UF(9),
                                    justify="left", anchor="w", wraplength=wrap - 100)
            self.fs_help.pack(side="left", padx=(10, 0), fill="x", expand=True)
            if not IS_WINDOWS:
                label(self, "On Linux the storage partition is always formatted exFAT; reformat it "
                            "afterward if you need something else.", fg=C["muted"], pady=(2, 0))

            section("RESERVED SPACE", pady=(14, 0))
            label(self, "Set aside space at the end of the drive that isn't used for ISOs - for "
                        "example for the PendriveLinux OS (OS Image tab). You can't change this "
                        "later without erasing the drive.", fg=C["muted"], pady=(0, 4))
            rrow = tk.Frame(self, bg=C["bg"])
            rrow.pack(fill="x", padx=20)
            vcmd = (self.register(
                lambda s: re.fullmatch(r"\d{0,4}(\.\d{0,2})?", s) is not None), "%P")
            self.res_entry = tk.Entry(rrow, textvariable=self.v_res, width=6, bg=C["entry_bg"],
                                      fg=C["text"], insertbackground=C["text"], relief="solid",
                                      bd=1, font=UF(10), validate="key", validatecommand=vcmd)
            self.res_entry.pack(side="left", ipady=2)
            tk.Label(rrow, text="GB", bg=C["bg"], fg=C["muted"], font=UF(9)).pack(
                side="left", padx=(4, 10))
            presets = [("None", "0")]
            presets += [(f"{g} GB", str(g)) for g in self.PRESET_GB
                        if not self._maxgb or g <= self._maxgb][:4]
            if self._maxgb >= 32:
                presets.append(("Half", f"{int(self._maxgb // 2)}"))
            for txt, val in presets:
                _win_button(rrow, txt, lambda v=val: self.v_res.set(v)).pack(
                    side="left", padx=(0, 4))
            self.res_scale = None
            if self._maxgb >= 2:
                step = 1 if self._maxgb <= 256 else (4 if self._maxgb <= 1024 else 16)
                top = int(self._maxgb // step * step)    # Tk rounds "to" up to a multiple of the step
                self.res_scale = tk.Scale(
                    self, from_=0, to=top, resolution=step, orient="horizontal",
                    showvalue=False, bg=C["bg"], fg=C["text"],
                    troughcolor=C["slider_trough"], activebackground=C["accent"],
                    highlightthickness=1, highlightbackground=C["slider_edge"],
                    highlightcolor=C["accent"], bd=0, command=self._on_scale)
                self.res_scale.pack(fill="x", padx=20, pady=(6, 0))
                ends = tk.Frame(self, bg=C["bg"])
                ends.pack(fill="x", padx=20)
                tk.Label(ends, text="0", bg=C["bg"], fg=C["muted"], font=UF(8)).pack(side="left")
                tk.Label(ends, text=f"{top} GB (or type any size)", bg=C["bg"], fg=C["muted"],
                         font=UF(8)).pack(side="right")
            self.layout_lbl = label(self, "", pady=(6, 0))
            self.data_lbl = label(self, "", fg=C["muted"])
            self.err_lbl = label(self, "", fg=C["danger"], bold=True)
            self._err_anchor = tk.Frame(self, bg=C["bg"], height=0)
            self._err_anchor.pack(fill="x")

        # ── Secure Boot (install and update) ──────────────────────────────────
        section("SECURE BOOT", pady=(14, 0))
        tk.Checkbutton(self, text="Support Secure Boot (recommended)", variable=self.v_sb,
                       bg=C["bg"], fg=C["text"], activebackground=C["bg"],
                       activeforeground=C["text"], selectcolor=C["bg"], font=UF(9), bd=0,
                       highlightthickness=0).pack(anchor="w", padx=18)
        if reinstall:
            label(self, "Reinstalling applies the choice below to this drive.", fg=C["muted"],
                  pady=(0, 2))
        label(self, "On: the drive can boot PCs that have Secure Boot enabled (you may be asked to "
                    "enroll a key on first boot). Off: it only boots when Secure Boot is turned "
                    "off in the PC's firmware.", fg=C["muted"])

        # ── Type-to-confirm for drives that don't look like removable USB ─────
        self.confirm_entry = None
        if self._token:
            label(self, f"This drive holds a system or encrypted data, or isn't a removable "
                        f"USB drive. To erase it, type  {self._token}  below:",
                  fg=C["warn"], bold=True, pady=(14, 2))
            self.confirm_entry = tk.Entry(self, textvariable=self.v_confirm, width=24,
                                          bg=C["entry_bg"], fg=C["text"],
                                          insertbackground=C["text"], relief="solid", bd=1,
                                          font=UF(10))
            self.confirm_entry.pack(anchor="w", padx=20, ipady=2)

        # ── Buttons ───────────────────────────────────────────────────────────
        btns = tk.Frame(self, bg=C["bg"])
        btns.pack(fill="x", padx=20, pady=(16, 16))
        # Erasing is the red variant; updating is the normal blue one.
        self.go_btn = _primary_button(btns, "Erase and prepare" if self._install
                                      else (action_text or "Update"), self._go,
                                      size="md", danger=self._install)
        self.go_btn.pack(side="right")
        self.cancel_btn = _win_button(btns, "Cancel", self._cancel, width=10)
        self.cancel_btn.pack(side="right", padx=(0, 8))

        for var in (self.v_fs, self.v_res, self.v_confirm):
            var.trace_add("write", self._refresh)
        self.bind("<Escape>", lambda _e: self._cancel())
        self.bind("<Return>", self._on_return)
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self._refresh()

        self.update_idletasks()
        try:
            rx = parent.winfo_rootx() + parent.winfo_width() // 2 - self.winfo_width() // 2
            ry = parent.winfo_rooty() + parent.winfo_height() // 2 - self.winfo_height() // 2
            self.geometry(f"+{max(0, rx)}+{max(0, ry)}")
        except Exception:
            ignored()
        try:
            self.grab_set()
        except Exception:
            ignored()
        # Destructive: focus starts on Cancel. Non-destructive update: on the action.
        try:
            (self.confirm_entry or (self.cancel_btn if self._install else self.go_btn)).focus_set()
        except Exception:
            ignored()

    def _on_scale(self, val):
        # Tk runs a Scale's command later (at idle), also for programmatic set() calls, so a
        # flag can't tell "user dragged it" from "we moved it to match the typed number".
        # Compare with the position we last set from code instead: a typed 41 on a 4 GB-step
        # slider (which rests at 40) must not be overwritten by the slider's own rounding.
        v = float(val)
        if v == self._synced:
            return
        self._synced = v
        self.v_res.set(str(int(v)))

    def _reserve_gb(self):
        raw = self.v_res.get().strip()
        if raw in ("", "."):
            return 0.0
        try:
            return max(0.0, float(raw))
        except ValueError:
            return None

    def _refresh(self, *_):
        ok = True
        if self._install:
            self.fs_help.configure(text=self.FS_HELP.get(self.v_fs.get(), ""))
            gb = self._reserve_gb()
            err = ""
            if gb is None:
                err, gb = "Enter the reserved space as a number of GB.", 0.0
            elif self._total and gb > self._maxgb + 1e-9:
                err = (f"Keep at least {self.MIN_DATA_GB:g} GB for your ISOs - "
                       f"the most you can reserve on this drive is {int(self._maxgb)} GB.")
            if self._total:
                data = max(0.0, self._total - gb - self.BOOT_PART_GB)
                layout = (f"ISOs and files: about {data:.1f} GB   ·   Reserved: {gb:g} GB   "
                          f"·   Boot: 32 MB")
            else:
                layout = f"Reserved: {gb:g} GB at the end of the drive."
            self.layout_lbl.configure(text=layout)
            if self._total:
                n = int(data // self.AVG_ISO_GB)
                if data < self.WARN_DATA_GB:
                    self.data_lbl.configure(
                        text=f"Only room for about {n} typical ISO{'s' if n != 1 else ''}"
                             + (" - consider reserving less." if gb > 0 else " (small drive)."),
                        fg=C["warn"])
                else:
                    self.data_lbl.configure(
                        text=f"Room for roughly {n} typical ISOs (about {self.AVG_ISO_GB:g} GB each).",
                        fg=C["muted"])
            else:
                self.data_lbl.configure(text="")
            if getattr(self, "res_scale", None) is not None:
                self.res_scale.set(min(gb, self._maxgb))
                self._synced = float(self.res_scale.get())
            self.err_lbl.configure(text=err)
            if err and not self.err_lbl.winfo_manager():
                self.err_lbl.pack(fill="x", padx=20, before=self._err_anchor)
            elif not err and self.err_lbl.winfo_manager():
                self.err_lbl.pack_forget()
            ok = not err
        if self._token and self.v_confirm.get().strip().upper() != self._token.upper():
            ok = False
        try:
            self.go_btn.configure(state="normal" if ok else "disabled")
        except Exception:
            ignored()

    def _on_return(self, _e=None):
        w = self.focus_get()
        if isinstance(w, (tk.Button, _RoundButton)):
            w.invoke()

    def _cancel(self):
        self.result = False
        self.destroy()

    def _go(self):
        if str(self.go_btn.cget("state")) == "disabled":
            return
        v = self._vars
        v["nosb"].set(not self.v_sb.get())
        if self._install:
            v["fs"].set(self.v_fs.get())
            v["reserve"].set(self.v_res.get().strip() or "0")
        self.result = True
        self.destroy()


# ── Wording for the status chip, the finish card and the job phases ───────────
# Kept as plain functions/tables so the words can be tested without a window.

def _plain_lock(d) -> bool:
    """True for a prepared drive whose only protection is the UUIDRV / YUMIDRV lock file
    UUI writes after Prepare / Update. Such a drive is an ordinary prepared drive that
    just can't be erased - it must not be shown as "Protected" (that word is for the
    running system and for drives holding an installed OS image)."""
    return bool(d and d.get("protected") == "marker" and d.get("lock_only")
                and d.get("prepared"))


def _protected_note(d) -> str:
    """Why a drive can't be erased, as a clause for the Wipe Disk tooltip / messages;
    "" for an unprotected drive."""
    prot = (d or {}).get("protected")
    if not prot:
        return ""
    if prot == "running":
        return "this is the drive the system is running from"
    name = d.get("protected_by") or protect.LOCK_MARKER_NAME
    if d.get("lock_only"):
        return f"this drive has a {name} file in its main partition"
    return f"this drive holds an installed OS image (it has a {name} file in its main partition)"


def _wipe_tip(d, busy=False, default="") -> str:
    """Hover text for Wipe Disk: the normal description, or - when it is greyed out -
    what to do about it."""
    if busy:
        return "Wipe Disk is unavailable while another job is running."
    why = _protected_note(d)
    if not why:
        return default
    if (d or {}).get("protected") == "running":
        return "Wipe Disk is turned off because this is the drive the system is running from."
    return (f"Wipe Disk is turned off because {why}. "
            f"Delete the {d.get('protected_by') or protect.LOCK_MARKER_NAME} file to turn it back on.")


def _drive_chip_spec(d, busy=False):
    """(text, fg, bg) for the small status chip beside "STEP 1", or None for no drive.
    While a job runs it reads "Working..." - the drive can't be changed until it ends."""
    if not d:
        return None
    if busy:
        return ("Working\u2026", C["primary"], C["quiet_hover"])
    if d.get("protected") and not _plain_lock(d):
        return ("Protected", C["warn_text"], C["warn_bg"])
    if d.get("prepared"):
        org = d.get("org_root")
        text = "Prepared \u2713" if (not org or org == "UUI") else f"Prepared \u00b7 {org}"
        return (text, C["success_dark"], C["chip_ok_bg"])
    return ("Not set up", C["chip_idle_fg"], C["chip_idle_bg"])


def _result_summary(kind: str, rc: int, cancelled: bool, took: str, label: str = ""):
    """What the finish card says: (title, sub-line, tone, actions).
    tone is "ok" / "bad" / "idle"; actions is a tuple drawn from
    "again" (add another / add a distro), "open" and "eject"."""
    if cancelled:
        sub = ("Nothing was left half-copied on the drive." if kind == "add"
               else "Stopped before it finished.")
        return ("Cancelled", sub, "idle", ())
    if rc != 0:
        return ("That didn't work", "The details below say why.", "bad", ())
    safe = "Eject the drive before unplugging it."
    if kind == "add":
        return (label or "Added to the drive", f"Finished in {took}. {safe}", "ok",
                ("again", "open", "eject"))
    if kind == "prepare":
        return ("The drive is ready for UUI",
                f"Finished in {took}. Steps 2-4 are open - pick a distro to add.", "ok",
                ("again",))
    if kind == "update":
        return ("Bootloader updated", f"Finished in {took}. Your ISOs were not touched.",
                "ok", ())
    if kind == "wipe":
        return ("Drive wiped", "Reformatted as exFAT. Prepare it again if you want to use "
                               "it with UUI.", "ok", ())
    if kind == "osimage":
        return ("OS image installed", f"It's in the UUI menu now. {safe}", "ok",
                ("open", "eject"))
    if kind == "remove":
        return ("Removed from the drive", f"Finished in {took}.", "ok", ())
    return (f"Finished in {took}", "", "ok", ())


# What the progress line says while a job with no percentage of its own runs. The
# intro appears at once; a phase replaces it when the job's log reaches that point.
_JOB_INTRO = {
    "prepare": "Preparing the drive - keep it plugged in until this finishes.",
    "update": "Updating the bootloader - keep the drive plugged in.",
    "wipe": "Wiping and reformatting the drive - keep it plugged in.",
    "osimage": "Installing the OS image - this takes several minutes. Keep the drive plugged in.",
}
_PREPARE_PHASES = (
    ("Extracting", "Unpacking the bootloader..."),
    ("Running:", "Installing the bootloader - this is the slow part..."),
    ("Ventoy installed on", "Finishing up..."),
    ("Ventoy updated on", "Finishing up..."),
    ("Copying UUI theme", "Adding the UUI theme..."),
    ("ventoy.json", "Adding the UUI menu settings..."),
    ("Volume label", "Finishing up..."),
)
_JOB_PHASES = {"prepare": _PREPARE_PHASES, "update": _PREPARE_PHASES}


def _phase_for(kind: str, line: str):
    """The progress-line text for a log line of a job of this kind, or None."""
    for needle, text in _JOB_PHASES.get(kind, ()):
        if needle in (line or ""):
            return text
    return None


class EraseConfirmDialog(tk.Toplevel):
    """Modal confirmation for an action that erases a whole drive (Wipe Disk): which
    drive, what will happen, and a red button that says so. A drive that doesn't look
    like removable USB also needs its name typed. Same look as PrepareDriveDialog.
    `result` is True once confirmed; Cancel and Esc change nothing."""

    def __init__(self, parent, eyebrow: str, title: str, name: str, detail: str,
                 warning: str, button_text: str, removable: bool = True,
                 confirm_token: str = "", os_warning: str = "", must_type: bool = False):
        super().__init__(parent)
        self.result = False
        self._token = (confirm_token or "").strip() if (not removable or must_type) else ""
        self.title(title)
        self.configure(bg=C["bg"])
        self.resizable(False, False)
        try:
            self.transient(parent)
        except Exception:
            ignored()
        _heading(self, eyebrow, title, size=14, bg=C["bg"]).pack(
            fill="x", padx=20, pady=(16, 8))
        outer, card = _card(self, padx=12, pady=(8, 10))
        outer.pack(fill="x", padx=20)
        tk.Label(card, text=name, bg=C["panel"], fg=C["text"], font=UF(10, "bold"),
                 anchor="w", justify="left", wraplength=470).pack(fill="x")
        if detail:
            tk.Label(card, text=detail, bg=C["panel"], fg=C["muted"], font=UF(9),
                     anchor="w", justify="left", wraplength=470).pack(fill="x")
        if os_warning:
            _os_notice(self, os_warning, wrap=450).pack(fill="x", padx=20, pady=(10, 0))
        _notice(self, warning, wrap=450).pack(fill="x", padx=20, pady=(10, 0))
        self.v_confirm = StringVar()
        self.confirm_entry = None
        if self._token:
            tk.Label(self, text=f"This drive holds a system or encrypted data, or isn't a "
                                f"removable USB drive. To erase it, type  {self._token}  below:",
                     bg=C["bg"], fg=C["warn"], font=UF(9, "bold"), anchor="w",
                     wraplength=470, justify="left").pack(fill="x", padx=20, pady=(12, 2))
            self.confirm_entry = tk.Entry(self, textvariable=self.v_confirm, width=24,
                                          bg=C["entry_bg"], fg=C["text"],
                                          insertbackground=C["text"], relief="solid", bd=1,
                                          font=UF(10))
            self.confirm_entry.pack(anchor="w", padx=20, ipady=2)
        btns = tk.Frame(self, bg=C["bg"])
        btns.pack(fill="x", padx=20, pady=(16, 16))
        self.go_btn = _primary_button(btns, button_text, self._go, size="md", danger=True)
        self.go_btn.pack(side="right")
        self.cancel_btn = _win_button(btns, "Cancel", self._cancel, width=10)
        self.cancel_btn.pack(side="right", padx=(0, 8))
        self.v_confirm.trace_add("write", self._refresh)
        self.bind("<Escape>", lambda _e: self._cancel())
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self._refresh()
        self.update_idletasks()
        try:
            rx = parent.winfo_rootx() + parent.winfo_width() // 2 - self.winfo_width() // 2
            ry = parent.winfo_rooty() + parent.winfo_height() // 2 - self.winfo_height() // 2
            self.geometry(f"+{max(0, rx)}+{max(0, ry)}")
        except Exception:
            ignored()
        try:
            self.grab_set()
        except Exception:
            ignored()
        try:   # destructive: focus starts on Cancel (or on the confirmation box)
            (self.confirm_entry or self.cancel_btn).focus_set()
        except Exception:
            ignored()

    def _refresh(self, *_):
        ok = (not self._token) or self.v_confirm.get().strip().upper() == self._token.upper()
        try:
            self.go_btn.configure(state="normal" if ok else "disabled")
        except Exception:
            ignored()

    def _cancel(self):
        self.result = False
        self.destroy()

    def _go(self):
        if str(self.go_btn.cget("state")) == "disabled":
            return
        self.result = True
        self.destroy()


class UUIApp(tk.Tk):
    def __init__(self):
        # className sets X11's WM_CLASS, which GNOME/KDE docks and
        # taskbars key their displayed app name off of (title() only sets
        # the titlebar text). Without this, tk.Tk()'s default WM_CLASS is
        # "Tk"/"Tk". Matches the className= used on the disclaimer
        # dialog's own separate Tk() root - see _show_disclaimer_dialog().
        super().__init__(className="UUI-Python")
        _init_ui_scale(self)
        self.title(f"Universal USB Installer UUI_Py v{VERSION}")
        self.configure(bg=C["bg"])
        self._set_window_icon()
        _setup_cross_platform_ttk_style(self)

        self._drives: list = []
        self.selected_drive: dict | None = None
        self.selected_distro: dict | None = None
        self.iso_path: str = ""
        self._job_q: "queue.Queue | None" = None
        self._job_running = False
        # Cancel / close handling (see _on_cancel_btn / _on_window_close).
        self._job_cancel = None          # threading.Event of a cancellable job, else None
        self._job_accepts_queue = False  # True while an ISO add/download runs: Browse then queues files
        self._auto_start_queue = False   # files were queued during a single add -> start them after it
        self._job_label = ""             # what the result banner calls the job
        self._job_started = 0.0
        self._cancelling = False
        self._close_after_job = False
        self._multi_stop = False
        self._multi_cancel_ev = None
        self._multi_stats = {"ok": 0, "fail": 0}
        # True while _reselect_after_job() is waiting for a just-wiped
        # drive to reappear - keeps the idle poller from re-picking a
        # different default drive in the meantime.
        self._reselecting = False
        # True only while do_download_iso()'s job is running - narrower
        # than _job_running (which also covers Create/Wipe/Update/Remove)
        # since it's specifically what _update_step3_label() checks to
        # show "Downloading and adding..." instead of the usual PENDING/
        # ready text. See do_download_iso()/_after_download_iso().
        self._downloading_iso = False
        self._view_mode = StringVar(value="install")  # "install" | "manage"
        # Guards _start_async_drive_scan() against overlapping scans -
        # see that method's docstring.
        self._poll_in_flight = False
        # Baseline for detecting drive connect/disconnect between scans -
        # see _apply_drive_scan()'s change-detection block near its end.
        # None until the first scan completes, specifically so that
        # first scan doesn't fire a "connected" toast for every drive
        # already plugged in when the app starts.
        self._known_drive_idents: set[str] | None = None
        self._known_drive_labels: dict[str, str] = {}
        self._active_toasts: list[tk.Toplevel] = []

        self._build_ui()
        # Async: list_drives() can start PowerShell on Windows, and the window
        # shouldn't wait for it to appear. _autosize_to_content() doesn't need the scan result
        # first - the drive combo has a fixed width regardless of
        # content, and it already has its own runtime backstop
        # (_grow_window_to_fit()) for anything that changes height once
        # a drive/distro gets selected after the scan completes.
        self._start_status_spinner("Scanning for drives...")
        self._start_async_drive_scan(preserve_selection=False)
        self._autosize_to_content()
        self._ui_built = True
        self.after(3000, self._poll_drive_changes)
        # Quiet new-version check a few seconds after the window opens (the
        # first-run disclaimer has already been answered by then).
        if AUTO_CHECK_FOR_UPDATES and _load_persisted_settings().get("check_updates_at_startup", True):
            self.after(3000, lambda: self.check_for_updates(manual=False))
        # Drag and drop of ISO files (see uui_engine/dragdrop.py): once the window
        # exists on screen. Without it the Browse buttons work as before.
        self._dnd_backend = ""
        self.after(400, self._enable_drag_and_drop)

    # ── Drag and drop of ISO files onto Step 2 / Add Multiple ────────────
    def _enable_drag_and_drop(self, attempt: int = 1):
        self._dnd_backend = dragdrop.install(self, self._on_files_dropped,
                                             on_hover=self._on_drag_hover)
        if not self._dnd_backend:
            # On Windows the frame window may not exist yet this early - try again.
            if IS_WINDOWS and attempt < 5:
                self.after(600, lambda: self._enable_drag_and_drop(attempt + 1))
            return
        try:
            self._step2_drop.pack(side="right", anchor="e")
            self._step2_hint.configure(text="Select from the list below, or drag & drop \u2192")
            self._multi_browse_zone.set_text("Browse or drop files\u2026")
            self._multi_empty_lbl.set_text(
                "Drop ISO, IMG or VHD(x) files here",
                sub="or click to browse - you can pick several at once")
        except Exception:
            ignored()

    def _drop_zones(self):
        return [z for z in (getattr(self, "_step2_drop", None),
                            getattr(self, "_multi_browse_zone", None),
                            getattr(self, "_multi_empty_lbl", None)) if z is not None]

    def _zone_at(self, x, y):
        for z in self._drop_zones():
            try:
                if not z.winfo_ismapped():
                    continue
                zx, zy = z.winfo_rootx(), z.winfo_rooty()
                if zx <= x < zx + z.winfo_width() and zy <= y < zy + z.winfo_height():
                    return z
            except Exception:
                continue
        return None

    def _view_drop_zone(self):
        """The zone that stands for "this tab" when a drop lands anywhere on it."""
        view = self._view_mode.get()
        if view == "install":
            return getattr(self, "_step2_drop", None)
        if view == "addmulti":
            ez = getattr(self, "_multi_empty_lbl", None)
            return ez if (ez is not None and ez.winfo_ismapped()) else getattr(
                self, "_multi_browse_zone", None)
        return None

    def _on_drag_hover(self, x=None, y=None):
        """Files are being dragged over the window (where the platform reports it -
        Linux; Windows' drop message for elevated windows has no hover): light up
        the zone that would take them - the one under the pointer, else the tab's."""
        target = None
        if x is not None:
            target = self._zone_at(x, y) or self._view_drop_zone()
        # The file manager reports the pointer many times a second while dragging:
        # repaint only when the lit zone changes.
        if target is getattr(self, "_dnd_lit", None) and x is not None:
            return
        self._dnd_lit = target
        for z in self._drop_zones():
            try:
                z.set_active(z is target)
            except Exception:
                ignored()

    def _pick_and_add_files(self):
        """Clicking the Step 2 drop pill: pick files, then the same as dropping them."""
        paths = filedialog.askopenfilenames(
            title="Select ISO/IMG/VHD(x) files",
            filetypes=[("Bootable images", " ".join(self._ci_glob(p) for p in
                                                    ("*.iso", "*.img", "*.vhd", "*.vhdx"))),
                       ("All files", "*.*")])
        if paths:
            self._on_files_dropped(list(paths) if not isinstance(paths, str) else [paths])

    def _on_files_dropped(self, paths, x_root=None, y_root=None):
        """Files dropped on the window (or picked with the Step 2 pill).

        Add Multiple tab: queued; Add starts them, as with Browse.
        Install tab: queued and started on the selected (prepared) drive - but only
        when every file was recognised. If any wasn't, nothing starts: Add Multiple
        opens with those rows asking for a distro, so nothing lands in the wrong
        folder unseen. Either way the toast says what each file was detected as."""
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
        except Exception:
            ignored()
        self._on_drag_hover()          # clear any hover highlight
        view = self._view_mode.get()
        files, other = dragdrop.split_dropped(paths)
        if view not in ("install", "addmulti"):
            self._show_toast("Drop ISO files on the Install tab or the Add Multiple tab.",
                             kind="info")
            return
        if not files:
            messagebox.showinfo(
                "UUI-Python",
                "Only .iso, .img, .vhd and .vhdx files can be added. Folders and other "
                "files are skipped.")
            return
        d = self.selected_drive
        if view == "install":
            if not d:
                messagebox.showwarning("UUI-Python", "Please select a USB drive first (Step 1).")
                return
            if not d.get("prepared"):
                messagebox.showinfo(
                    "UUI-Python",
                    "This drive isn't set up for UUI, so files can't be added to it yet. "
                    "Prepare it first, or choose a different drive.")
                return
            if self._job_running and not self._job_accepts_queue:
                messagebox.showinfo("UUI-Python",
                                    "Another job is running. Try again when it has finished.")
                return
        zone = (self._zone_at(x_root, y_root) if x_root is not None else None) \
            or self._view_drop_zone()
        if zone is not None:
            try:
                zone.flash()
            except Exception:
                ignored()
        new_items: list = []
        try:
            added = self._queue_multi_files(files, collect=new_items)
        except Exception as exc:
            messagebox.showerror("UUI-Python", f"Could not queue the dropped files: {exc}")
            return
        if not added:
            return
        skipped = f" {len(other)} other item(s) skipped." if other else ""
        unknown = [it for it in new_items if it.get("needs_distro")]
        known = [it for it in new_items if not it.get("needs_distro")]

        def detected(items, limit=3):
            parts = [f"{it['distro']['name']} \u2192 {distros.category_label(it['category'])}"
                     for it in items[:limit]]
            more = f", +{len(items) - limit} more" if len(items) > limit else ""
            return ", ".join(parts) + more

        if view == "addmulti":
            self._multi_summary_lbl.configure(
                text=f"{added} file(s) queued{' - ' + str(len(unknown)) + ' to choose a distro for' if unknown else ''}",
                fg=C["muted"])
            if known:
                self._show_toast(f"Queued: {detected(known)}.{skipped}", kind="info")
            return
        if unknown:
            self.switch_view("addmulti")
            try:
                self._scroll_multi_to(unknown[0])
            except Exception:
                ignored()
            self._show_toast(
                f"{len(unknown)} file(s) weren't recognised - choose a distro in their row, "
                f"then press Add. Nothing has started yet.{skipped}", kind="info")
            return
        if self._job_running and self._job_accepts_queue:
            self._auto_start_queue = True      # starts when the current add finishes
            self._show_toast(f"Queued after the current file: {detected(known)}.{skipped}",
                             kind="info")
        elif self._multi_processing:
            self._show_toast(f"Queued: {detected(known)}.{skipped}", kind="info")
        else:
            self._process_multi_queue()
            if self._multi_processing:
                self._show_toast(f"Adding {detected(known)}.{skipped} Open Add Multiple to "
                                 "see or stop them.", kind="info")

    # ── Fit-to-screen: the card scrolls instead of the window outgrowing the display ──
    def _screen_cap(self):
        """(width, height) the window may use: the screen's work area (Windows) or the
        screen minus a taskbar/title-bar allowance, less room for the window frame."""
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        if IS_WINDOWS:
            try:
                import ctypes
                from ctypes import wintypes
                rect = wintypes.RECT()
                if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                    sw, sh = rect.right - rect.left, rect.bottom - rect.top
            except Exception:
                ignored()
            return sw - 16, sh - 48          # title bar + borders
        return sw - 16, sh - 90              # panel / dock + title bar

    def _sync_card_size(self):
        """Sizes the scroll canvas to the card's content, but never so tall that the
        window would not fit the screen. Call before measuring the window."""
        cv = getattr(self, "card_canvas", None)
        if cv is None:
            return
        self.update_idletasks()
        content_h = self.card.winfo_reqheight()
        content_w = self.card.winfo_reqwidth()
        other_h = self.winfo_reqheight() - cv.winfo_reqheight()
        _cap_w, cap_h = self._screen_cap()
        allowed = max(S(150), cap_h - other_h - 6)
        h = min(content_h, allowed)
        # cget() can return Tk distance strings such as '7c', so compare pixels instead
        if cv.winfo_reqheight() != h or cv.winfo_reqwidth() != content_w:
            cv.configure(width=content_w, height=h)
        self._card_content_h = content_h
        self._place_card_window()

    def _fit_prepare_card(self, _e=None):
        """Fit the Step 2 prepare card to the width the window gives it. The window is
        a fixed width (see _autosize_to_content), and the card sits in a canvas that
        is never narrower than what the card asks for - so a card that asks for more
        (fixed wrap widths, three step chips side by side) ran off the right edge.
        Text now wraps to the visible width, and the steps go one per line when they
        don't fit side by side."""
        inner = getattr(self, "_prep_inner", None)
        cv = getattr(self, "card_canvas", None)
        if inner is None:
            return
        try:
            avail = cv.winfo_width() if cv is not None else 0
            if avail <= 1:
                avail = getattr(self, "_base_w", 0) or self.winfo_width()
            if avail <= 1:
                return
            # The card's own side margins: from the card's left edge to its text, both sides.
            margin = 2 * max(0, inner.winfo_rootx() - self.card.winfo_rootx())
            if margin <= 0 or margin > avail // 2:
                margin = S(56) + 2 * S(24)      # before it is mapped: card padding + border
            w = max(S(220), avail - margin - S(8))
            self._prep_title.configure(wraplength=w)
            self._prepare_prompt_msg.configure(wraplength=w)
            self._prep_warn.configure(wraplength=max(S(160), w - S(30)))   # bar + padding
            items = getattr(self, "_prep_flow_items", [])
            row_w = sum(c.winfo_reqwidth() + (s.winfo_reqwidth() + 20 if s is not None else 0)
                        for s, c in items)
            vertical = row_w > w
            if vertical != self._prep_flow_vertical:
                self._prep_flow_vertical = vertical
                for s_, c in items:
                    c.pack_forget()
                    if s_ is not None:
                        s_.pack_forget()
                for s_, c in items:
                    if vertical:
                        c.pack(anchor="w", pady=(0, 4))
                    else:
                        if s_ is not None:
                            s_.pack(side="left", padx=10)
                        c.pack(side="left")
        except Exception:
            ignored()

    def _place_card_window(self):
        """Keeps the card the canvas's width (and at least as tall as the canvas, so its
        expanding lists still use extra room when the window is enlarged), and shows
        the scrollbar only while the content is taller than the canvas."""
        cv = self.card_canvas
        cw, ch = cv.winfo_width(), cv.winfo_height()
        if cw <= 1:
            return
        if getattr(self, "_prep_fit_w", None) != cw:
            self._prep_fit_w = cw
            self._fit_prepare_card()
        content_h = getattr(self, "_card_content_h", self.card.winfo_reqheight())
        cv.itemconfigure(self._card_win, width=max(cw, self.card.winfo_reqwidth()),
                         height=max(ch, content_h))
        cv.configure(scrollregion=(0, 0, cw, max(ch, content_h)))
        need = content_h > ch + 1
        if need != self._card_scrolls:
            self._card_scrolls = need
            if need:
                self.card_vsb.place(relx=1.0, x=-1, y=0, relheight=1.0, anchor="ne")
            else:
                self.card_vsb.place_forget()
                cv.yview_moveto(0)

    @staticmethod
    def _wheel_step(e) -> int:
        """-1 (up) or +1 (down) for a mouse-wheel event on Windows/macOS (delta) or X11 (Button-4/5)."""
        if getattr(e, "num", 0) == 4:
            return -1
        if getattr(e, "num", 0) == 5:
            return 1
        return -1 if e.delta > 0 else 1

    def _wheel_over_multi_list(self, e) -> bool:
        """The Add Multiple queue list scrolls with the wheel anywhere over it (rows included),
        not only when the scrollbar is grabbed. Returns True if it handled the event; False
        when the pointer is elsewhere or the whole list already fits (then the page scrolls)."""
        mc = getattr(self, "_multi_canvas", None)
        if mc is None:
            return False
        try:
            w = e.widget
            if w is not mc and not str(w).startswith(str(mc) + "."):
                return False
            if isinstance(w, (tk.Listbox, tk.Text, ttk.Combobox, tk.Scale)):
                return False
            top, bottom = mc.yview()
            if top <= 0.0 and bottom >= 1.0:
                return False
            mc.yview_scroll(self._wheel_step(e) * 2, "units")
            return True
        except Exception:
            return False

    def _on_card_wheel(self, e):
        if self._wheel_over_multi_list(e):
            return
        if not self._card_scrolls:
            return
        w = e.widget
        try:
            if w.winfo_toplevel() is not self:
                return
            # Lists, the log and drop-downs scroll themselves; the card scrolls
            # everywhere else (and when such a widget is already at its end).
            if isinstance(w, (tk.Listbox, tk.Text, ttk.Combobox, tk.Scale)):
                return
            if w is not self.card_canvas and not str(w).startswith(str(self.card_canvas)):
                return
        except Exception:
            return
        if getattr(e, "num", 0) == 4:
            step = -1
        elif getattr(e, "num", 0) == 5:
            step = 1
        else:
            step = -1 if e.delta > 0 else 1
        self.card_canvas.yview_scroll(step * 3, "units")

    def _autosize_to_content(self):
        """Sizes the window to exactly fit everything built in _build_ui()
        on startup, instead of guessing a fixed WxH that may clip content
        or leave excess dead space depending on font metrics/OS theme.
        Also pins minsize to that fitted size so the layout can't be
        shrunk into overlap, while still allowing the user to enlarge it.

        Measures with every optional/collapsible section (the Step 4
        persistence slider) temporarily shown, even though it isn't
        visible yet at startup - pack() doesn't grow an already-mapped
        Tk window on its own, so sizing only for the bare initial state
        would mean picking a distro that reveals the slider later just
        clips it against the pinned minsize instead of the window
        growing. It's pack_forget()'d again immediately after measuring,
        so the true
        startup layout (nothing selected yet) is unaffected - only the
        reserved window size is. (The Ventoy prep-options row and the
        prepared-drive-only tabs are separate, similarly variable-height
        sections - _grow_window_to_fit() is the runtime backstop that
        covers those, and anything else this upfront pass doesn't
        anticipate.)"""
        self.update_idletasks()
        self._step4_frame.pack(fill="x", pady=(0, 8))
        self._sync_card_size()
        self.update_idletasks()
        req_w = self.winfo_reqwidth()
        req_h = self.winfo_reqheight()
        self._step4_frame.pack_forget()
        # Small margin so window-manager decorations/borders don't cause
        # the very first paint to clip a pixel or two off the edges.
        req_w += 4
        req_h += 4
        # One fixed width for every tab and selection (the startup width plus
        # a little slack: no tab asks for more). Heights still follow the
        # content; the width never changes by itself.
        req_w += 8
        self._base_w = req_w
        self.geometry(f"{req_w}x{req_h}")
        self.minsize(req_w, req_h)
        # Marks this as an auto-set size (see _grow_window_to_fit) so the
        # very first resize after this is still free to shrink, not just
        # grow, if the real startup state needs less room than this
        # worst-case measurement pass reserved.
        self._auto_size = (req_w, req_h)

    def _load_header_logo(self):
        """Loads the usb-logo-nsis image (converted to PNG - Tk's
        PhotoImage doesn't read BMP natively without PIL) if it's present
        next to this script. Returns None if not found, so callers can
        fall back to a text header instead of crashing on startup.

        Uses uui_engine.drives.BASE_DIR rather than Path(__file__) - see
        that module's _get_base_dir() docstring for why: __file__ does
        not reliably resolve to Nuitka's onefile extraction directory at
        runtime, only sys.__nuitka_data_dir__ (or sys._MEIPASS on the
        PyInstaller/Linux build) does."""
        png_path = drives.BASE_DIR / "images" / "usb-logo-nsis.png"
        if not png_path.is_file():
            return None
        try:
            return tk.PhotoImage(file=str(png_path))
        except Exception:
            return None

    def _set_window_icon(self):
        """Sets the taskbar/title-bar icon on both Windows and Linux.

        Always loads images/uui.png via iconphoto() first, on every
        platform - that's what populates the _NET_WM_ICON X11 property
        GNOME/KDE docks and taskbars read on Linux, and gives Windows a
        base icon too. Then, Windows only, also calls
        iconbitmap(default=...) from images/uui.ico - with the default=
        keyword rather than passing the path positionally: plain
        iconbitmap(path) only sets this one window's own icon, while
        iconbitmap(default=path) goes through the Tk-on-Windows code path
        that actually registers the icon where the taskbar reads it from.

        Uses drives.BASE_DIR, not Path(__file__) - see _load_header_logo()
        above for why plain __file__ silently fails to find the bundled
        images on a Nuitka onefile build."""
        own_dir = drives.BASE_DIR
        try:
            png_path = own_dir / "images" / "uui.png"
            if png_path.is_file():
                # Keep a reference on self - PhotoImage has no persistent
                # reference of its own and gets garbage-collected (and the
                # icon silently vanishes) if nothing holds onto it.
                self._icon_img = tk.PhotoImage(file=str(png_path))
                self.iconphoto(True, self._icon_img)
            if IS_WINDOWS:
                ico_path = own_dir / "images" / "uui.ico"
                if ico_path.is_file():
                    self.iconbitmap(default=str(ico_path))
        except Exception:
            ignored()

    # ── UI construction ───────────────────────────────────────────────
    def _build_ui(self):
        outer = dict(padx=10)

        # ── Header: title + subtitle on the left, logo top-right ──────
        header = tk.Frame(self, bg=C["bg"])
        header.pack(fill="x", **outer, pady=(8, 0))

        title_col = tk.Frame(header, bg=C["bg"])
        title_col.pack(side="left", fill="x", expand=True)
        # Whole header (title, subtitle, and logo) links out to the UUI
        # product page on pendrivelinux.com - see _open_url().
        header_url = "https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/"
        title_lbl = tk.Label(title_col, text="Universal USB Installer",
                 bg=C["bg"], fg=C["text"], font=UF(15, "bold"), cursor="hand2")
        title_lbl.pack(anchor="w")
        subtitle_lbl = tk.Label(title_col, text="Turn any USB drive into a multiboot Linux toolkit - no reformatting between distros.",
                 bg=C["bg"], fg=C["muted"], font=UF(9), cursor="hand2")
        subtitle_lbl.pack(anchor="w", pady=(2, 0))
        title_lbl.bind("<Button-1>", lambda e: _open_url(header_url))
        subtitle_lbl.bind("<Button-1>", lambda e: _open_url(header_url))

        logo_col = tk.Frame(header, bg=C["bg"])
        # anchor="s" (not "n") - title_col's two lines of text (title +
        # subtitle) can be taller than the logo image, which sets the
        # header row's overall height; bottom-anchoring the logo instead
        # of top-anchoring it means it always sits flush with the
        # header's bottom edge (and thus the separator line right below
        # it - see pady=(14, 0)/pady=0 below) regardless of which side
        # ends up taller, instead of leaving whitespace under a
        # shorter-than-title_col image.
        logo_col.pack(side="right", anchor="s")
        self._header_logo_img = self._load_header_logo()
        if self._header_logo_img is not None:
            logo_lbl = tk.Label(logo_col, image=self._header_logo_img, bg=C["bg"], cursor="hand2")
            logo_lbl.pack(anchor="e")
            logo_lbl.bind("<Button-1>", lambda e: _open_url(header_url))
        else:
            # Fallback if images/usb-logo-nsis.png isn't present next to
            # the script - same text either way, just no bitmap/penguin.
            fallback_title = tk.Label(logo_col, text="USB Installer", bg=C["bg"], fg=C["text"],
                      font=UF(13, "bold"), cursor="hand2")
            fallback_title.pack(anchor="e")
            fallback_sub = tk.Label(logo_col, text="Pendrivelinux.com", bg=C["bg"],
                      fg=C["accent"], font=UF(10), cursor="hand2")
            fallback_sub.pack(anchor="e")
            fallback_title.bind("<Button-1>", lambda e: _open_url(header_url))
            fallback_sub.bind("<Button-1>", lambda e: _open_url(header_url))

        tk.Frame(self, bg="#d9d9d9", height=1).pack(fill="x", **outer)

        # View tabs: Install / Manage Installed / About. Real browser/
        # notebook-style tabs drawn on a Canvas, sitting under the header.
        # Each tab is a rounded-top-corner pill; the bottom edge is a
        # single baseline drawn across the strip, skipped under the
        # active tab's span so it visually "opens" into the card below
        # (see _draw_tabs).
        #
        # Add Multiple / Test Boot / Manage Installed only make sense
        # once there's a prepared UUI + Ventoy drive selected -
        # _visible_tab_defs() filters this list down to just Install/
        # About otherwise. See _update_tabs_visibility(), called from
        # _apply_selected_drive() whenever the selection or its prepared
        # status changes.
        self._osimage_reserve_cache: dict = {}     # drive key -> (checked_at, has_reserve)
        self._osimage_reserve_pending: set = set()
        self._all_tab_defs = [("install", "Install"),
                               ("addmulti", "Add Multiple"),
                               ("manage", "Manage Installed"),
                               ("osimage", "OS Image"),
                               ("testboot", "Test Boot"),
                               ("about", "About")]
        self._tab_font = UF(9)
        self._tab_font_bold = UF(9, "bold")
        self._tab_hit_areas: list = []
        self._hover_tab = None
        TAB_H = 32
        self.tabs_canvas = tk.Canvas(self, height=TAB_H, bg=C["bg"], highlightthickness=0)
        self.tabs_canvas.pack(fill="x", **outer, pady=(6, 0))
        self.tabs_canvas.bind("<Configure>", lambda e: self._draw_tabs())
        self.tabs_canvas.bind("<Button-1>", self._on_tabs_click)
        self.tabs_canvas.bind("<Motion>", self._on_tabs_motion)
        self.tabs_canvas.bind("<Leave>", lambda e: self._set_hover(None))

        # ── Card: a bordered container (left/right/bottom only - the top
        # is the tab strip's own baseline, above) that wraps Step 1 and
        # the swapped view body, giving the whole tab+content block a
        # single rounded, boxed look.
        card_border = tk.Frame(self, bg=C["card_border"])
        card_border.pack(fill="both", expand=True, **outer, pady=(0, 0))
        # The card lives in a Canvas so it can scroll: _sync_card_size() caps the
        # canvas's height to what the screen allows (after everything else in the
        # window has taken its share), so at any display scaling or screen size the
        # tabs, progress strip and Close / Add ISO bar stay on screen and only this
        # middle part scrolls. When everything fits, nothing scrolls.
        self.card_canvas = tk.Canvas(card_border, bg=C["bg"], highlightthickness=0, bd=0)
        self.card_canvas.pack(fill="both", expand=True, padx=(1, 1), pady=(0, 1))
        self.card = tk.Frame(self.card_canvas, bg=C["bg"])
        self._card_win = self.card_canvas.create_window((0, 0), window=self.card, anchor="nw")
        self.card_vsb = _v_scrollbar(self.card_canvas, command=self.card_canvas.yview)
        self.card_canvas.configure(yscrollcommand=self.card_vsb.set)
        self._card_scrolls = False
        self.card_canvas.bind("<Configure>", lambda e: self._place_card_window())
        self.bind_all("<MouseWheel>", self._on_card_wheel, add="+")
        self.bind_all("<Button-4>", self._on_card_wheel, add="+")
        self.bind_all("<Button-5>", self._on_card_wheel, add="+")

        # ── Step 1: drive + right-hand checkbox column - shared by the
        # Install and Manage tabs, hidden on About (see switch_view). ────
        self.step1_frame = tk.Frame(self.card, bg=C["bg"])
        self.step1_frame.pack(fill="x", padx=CARD_PADX, pady=STEP1_PADY)
        step1 = self.step1_frame

        step1_left = tk.Frame(step1, bg=C["bg"], width=STEP1_LEFT_W, height=STEP1_LEFT_H)
        # pack_propagate(False): a short "Prepared..." status message
        # would otherwise let this column's natural width shrink back
        # down below the wraplength on drive_status_lbl (wraplength only
        # caps the width, it doesn't pad short text back out to it) -
        # same width-varies-with-selection problem as the label on its
        # own, just visible at the column level instead. Fixing both the
        # label's wraplength AND this column's outer width is what
        # actually locks it down for every possible status message.
        step1_left.pack_propagate(False)
        step1_left.pack(side="left", fill="x", expand=True)
        step1_head = tk.Frame(step1_left, bg=C["bg"])
        step1_head.pack(fill="x")
        self.step1_lbl = tk.Label(step1_head, text="STEP 1  \u00b7  CHOOSE A DRIVE",
                                   bg=C["bg"], fg=C["primary"], font=UF(8, "bold"), anchor="w")
        self.step1_lbl.pack(side="left")
        # State of the selected drive at a glance (Prepared / Not set up / Protected).
        # Not packed until a drive is selected - see _set_drive_chip().
        self.drive_chip = tk.Label(step1_head, text="", font=UF(8, "bold"), padx=7, pady=0)
        self.drive_var = StringVar()
        # The picker and, at its right, a refresh icon. The list also updates by
        # itself every few seconds, but a drive just formatted elsewhere, or one that
        # didn't mount the first time, shouldn't need waiting for (or a restart).
        drive_row = tk.Frame(step1_left, bg=C["bg"])
        drive_row.pack(fill="x", pady=(2, 0))
        # A plain icon, no button frame: muted, darker on hover, grayed while a job runs.
        self.refresh_btn = tk.Label(drive_row, text="\u21bb", bg=C["bg"], fg=C["muted"],
                                    font=UF(12), cursor="hand2", padx=2, pady=0)
        self.refresh_btn.pack(side="right", padx=(6, 0))
        self._refresh_enabled = True
        self.refresh_btn.bind("<Button-1>", lambda e: self._manual_refresh())
        self.refresh_btn.bind("<Enter>", lambda e: self._refresh_enabled
                              and self.refresh_btn.configure(fg=C["primary"]))
        self.refresh_btn.bind("<Leave>", lambda e: self.refresh_btn.configure(
            fg=C["muted"] if self._refresh_enabled else C["card_border"]))
        _add_tooltip(self.refresh_btn, "Look for drives again now.")
        self.drive_combo = ttk.Combobox(drive_row, textvariable=self.drive_var, state="readonly")
        self.drive_combo.pack(side="left", fill="x", expand=True)
        self.drive_combo.bind("<<ComboboxSelected>>", self.on_select_drive)
        # No tooltip on this combobox: drive_status_lbl below already
        # surfaces per-drive state (prepared/not, filesystem, used
        # space), so a second explanation here would just duplicate it.
        #
        # Fixed wraplength + a 2-line reserved height, rather than sizing
        # off whatever text is current: status messages vary noticeably
        # in length (e.g. "Not prepared yet..." vs "Prepared..."), and
        # left unconstrained that was enough to grow/shrink the whole
        # window's width depending on which drive was selected.
        # anchor="nw" so a 1-line message sits at the top of the
        # reserved space rather than being vertically centered.
        #
        # status_row wraps the label together with a small Spinner (see
        # _start_status_spinner below) in its own fixed slot to the label's
        # left; anchor="n" keeps it at the top when the label wraps to 2 lines.
        status_row = tk.Frame(step1_left, bg=C["bg"])
        status_row.pack(fill="x", pady=(2, 0))
        self.status_spinner = Spinner(status_row, size=12, bg=C["bg"])
        self.status_spinner.pack(side="left", anchor="n", padx=(0, 4), pady=(1, 0))
        self.drive_status_lbl = tk.Label(status_row, text="No drive selected.",
                                          bg=C["bg"], fg=C["muted"], font=UF(8),
                                          anchor="nw", justify="left",
                                          wraplength=STEP1_STATUS_WRAP, height=2)
        self.drive_status_lbl.pack(side="left", fill="both", expand=True)

        # Used/capacity progress bar: a bg-colored trough Frame with a
        # foreground Frame placed via relwidth=pct, rather than a
        # ttk.Progressbar - this themes trivially with this file's own
        # C[] palette and needs no ttk style setup. Always packed (not
        # conditionally shown/hidden) so this row's height is always
        # part of STEP1_LEFT_H's fixed reservation. Blanked to
        # relwidth=0/"" rather than unpacked when no drive is selected
        # (see refresh_drives()), so its presence never changes window
        # height. height=16 + pack_propagate(False) pins this row to a
        # fixed, tight height instead of sizing off the label's natural
        # font line-height. Both usage_bar_bg and the pct label are centered
        # within that fixed band by pack's default behavior.
        usage_row = tk.Frame(step1_left, bg=C["bg"], height=16)
        usage_row.pack_propagate(False)
        usage_row.pack(fill="x", pady=(1, 0))
        usage_bar_bg = tk.Frame(usage_row, bg=C["card_border"], height=4)
        usage_bar_bg.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._usage_trough = usage_bar_bg
        self.drive_bar = tk.Frame(usage_bar_bg, bg=C["accent"], height=4)
        self.drive_bar.place(x=0, y=0, relheight=1, relwidth=0)
        self.drive_pct_var = StringVar(value="")
        tk.Label(usage_row, textvariable=self.drive_pct_var, bg=C["bg"],
                 fg=C["muted"], font=UF(8)).pack(side="left")

        # Fixed width AND height (pack_propagate(False) below), so selecting
        # a different drive - which shows the UUI Drive Options box
        # (Wipe Disk/Update) only for prepared drives, see
        # _update_action_buttons() - never resizes the window. The empty
        # space when it is hidden is the deliberate trade-off for that
        # stability, matching the same reasoning behind the drive-status
        # label's fixed wraplength/height just above.
        step1_right = tk.Frame(step1, bg=C["bg"], width=STEP1_RIGHT_W, height=STEP1_RIGHT_H)
        step1_right.pack_propagate(False)
        step1_right.pack(side="left", padx=(16, 0), anchor="n")
        self._step1_right = step1_right

        # UUI Drive Options - Wipe Disk / Update are checkboxes that fire
        # the instant they're checked - they don't wait for Create, and
        # don't need Step 2/3 filled in, matching how the separate buttons
        # in the original UUI.nsi dialog worked. They auto-uncheck once
        # the job finishes (or immediately if the confirm dialog is
        # declined) since they represent a momentary action, not a
        # persisted state - the drive's actual prepared/wiped status is
        # what drive_status_lbl already reports.
        #
        # Only ever shown once a PREPARED drive is selected - Wipe Disk and
        # Update apply under the exact same condition, so this box
        # (and everything in it) toggles as a single unit; see
        # _update_action_buttons().
        self.drive_opts = tk.LabelFrame(step1_right, text="UUI Drive Options",
                                         bg=C["bg"], fg=C["muted"], font=UF(8, "bold"),
                                         relief="groove", bd=2, labelanchor="nw")
        # Stacked (each on its own row) rather than side-by-side - an
        # inline "Wipe Disk   Update" row was the widest single thing in
        # this box, wider than anything in Boot Prep Options, so it was
        # what set this box's (and therefore step1_right's/the window's)
        # width. Stacking drops that to whichever single label is widest,
        # letting STEP1_RIGHT_W shrink further - see its comment above.
        self.action_btn_row = tk.Frame(self.drive_opts, bg=C["bg"])
        # side="bottom": the erasing action sits below the version / Update controls.
        self.action_btn_row.pack(side="bottom", anchor="w", pady=(3, 1))
        # Wipe Disk only makes sense for a drive that already has
        # something on it worth wiping (a prepared UUI + Ventoy drive, or
        # one being converted back to plain storage) - a never-prepared
        # drive doesn't need it since Create already formats it fresh as
        # part of the normal install. State toggles disabled/normal while
        # a job runs (see _run_job()/_update_action_buttons()), but the
        # checkbox itself is always packed here - the whole drive_opts
        # box is what's shown/hidden, not this individually.
        # A quiet red link rather than a button: it is rare and irreversible, so it should
        # not carry the same weight as the everyday actions above it (the confirmation
        # window is what protects the drive). Greys out like a disabled button.
        self.wipe_btn = _LinkButton(self.action_btn_row, "Wipe Disk\u2026", self.do_wipe_disk,
                                    danger=True)
        self.wipe_btn.pack(anchor="w")
        self._wipe_tip_default = (
            "Erases the whole disk this drive is on - every volume or partition on "
            "it - and reformats it as plain storage, removing UUI and every ISO "
            "installed on it. Opens a confirmation window first; "
            "nothing is erased until you confirm there.")
        # The tooltip text changes when the link is greyed out (see _update_action_buttons):
        # a locked drive says which file to delete, a busy app says to wait.
        self._wipe_tooltip = _add_tooltip(self.wipe_btn, self._wipe_tip_default)
        # Bootloader status for a PREPARED drive, like YUMI's: the version on the drive
        # next to the bundled one, an Update button only when the drive's copy is
        # OLDER, and otherwise a "Reinstall / Secure Boot..." link that opens the same
        # window (repair, or switch Secure Boot support on or off). See
        # _apply_vtoy_version_ui(). reinstall_var is only the "an update was asked
        # for" flag do_reinstall_update() checks; nothing is shown for it.
        self.reinstall_var = BooleanVar(value=False)
        self.vtoy_ver_lbl = tk.Label(self.drive_opts, text="", bg=C["bg"], fg=C["text"],
                                     font=UF(9), anchor="w", justify="left", wraplength=150)
        self.vtoy_ver_lbl.pack(anchor="w", pady=(2, 0))
        self.reinstall_chk = _win_button(self.drive_opts, "Update", self._start_update)
        _add_tooltip(self.reinstall_chk,
                     "Updates the bootloader on this drive to the version bundled with "
                     "UUI-Python. Your ISOs and persistence files are not touched.")
        self.vtoy_reinstall_lbl = _LinkButton(self.drive_opts, "Reinstall / Secure Boot\u2026",
                                              self._start_update)
        _add_tooltip(self.vtoy_reinstall_lbl,
                     "Rewrites the bootloader on this drive (your ISOs are not touched) - "
                     "for repairs, or to switch Secure Boot support on or off.")
        self.vtoy_retry_lbl = _LinkButton(self.drive_opts, "Retry reading version",
                                          self._retry_vtoy_version)
        # Installed-version cache: key -> (version or None, expiry). Cleared whenever a
        # job starts (a prepare/update/wipe changes what is on the drive).
        self._vtoy_ver_cache = {}
        self._vtoy_ver_inflight = set()
        self._vtoy_ver_gen = 0
        # Ventoy version bundled with this build (prepare.
        # packaged_ventoy_version() - cheap, parsed from the payload
        # dir/zip name, no I/O). The on-drive version means real I/O (a
        # PowerShell round-trip on Windows, a mount on Linux), so it is read
        # once per selected drive on a worker thread, cached for a few
        # minutes, never read while a job runs, and re-read by
        # do_reinstall_update() when Update is actually used.
        self.packaged_ventoy_ver = prepare.packaged_ventoy_version()
        # Not packed here; _update_action_buttons() packs/forgets the
        # whole box.

        # (Secure Boot / filesystem / reserved space are chosen in PrepareDriveDialog,
        # opened by Prepare Drive and Update, right where the drive is confirmed.
        # The values are kept in
        # the shared variables below and remembered between runs.)
        self.vtoy_nosb_var = BooleanVar(value=False)     # False = Secure Boot support ON (default)
        _persisted = _load_persisted_settings()
        _fs0 = str(_persisted.get("prep_fs", "EXFAT")).upper()
        self.vtoy_fs_var = StringVar(value=_fs0 if _fs0 in ("EXFAT", "NTFS") else "EXFAT")
        _r0 = str(_persisted.get("prep_reserve_gb", "0"))
        self.vtoy_reserve_var = StringVar(
            value=_r0 if _r0 and re.fullmatch(r"\d{0,4}(\.\d{0,2})?", _r0) else "0")

        # ── Container that swaps between Install / Manage / About views,
        # living inside the same bordered card as Step 1 above it. ──────
        self.body = tk.Frame(self.card, bg=C["bg"])
        self.body.pack(fill="both", expand=True, padx=CARD_PADX, pady=(0, 8))

        self._build_install_view()
        self._build_addmulti_view()
        self._build_testboot_view()
        self._build_manage_view()
        self._build_osimage_view()
        self._build_about_view()
        self.switch_view("install")


        # ── Progress bar (normal page bg) + log (black bg, green text) ─
        self.progress_frame = tk.Frame(self, bg=C["bg"])
        self.progress_frame.pack(fill="x", **outer, pady=(6, 0))
        self.progress_bar = ThinProgress(self.progress_frame, height=5)
        self.progress_bar.pack(fill="x", pady=(2, 4))
        # One row: progress text + elapsed on the left, the Create / Close buttons on
        # the right (the version is in the title bar and About). The queue status has
        # its own line below, so it never takes room from the progress text.
        prow = tk.Frame(self.progress_frame, bg=C["bg"])
        prow.pack(fill="x")
        self._btn_host = tk.Frame(prow, bg=C["bg"])
        self._btn_host.pack(side="right", anchor="center")
        lblrow = tk.Frame(prow, bg=C["bg"])
        lblrow.pack(side="left", fill="x", expand=True)
        # width=1: the label takes whatever room the row has and clips long text,
        # instead of a long progress line widening the whole window.
        self.progress_lbl = tk.Label(lblrow, text="Idle.", bg=C["bg"],
                                      fg=C["muted"], font=UF(9), anchor="w", width=1)
        self.progress_lbl.pack(side="left", fill="x", expand=True)
        self._log_visible = True          # the details log is always shown
        # Elapsed time of the running job (m:ss), right of the progress text. Hidden when idle.
        self.elapsed_lbl = tk.Label(lblrow, text="", bg=C["bg"], fg=C["muted"], font=UF(9))
        self._elapsed_after = None
        self._multi_drive = ""
        self._multi_fp = None          # fingerprint the queue run checks against
        self._multi_copy_bytes = 0
        self._multi_copy_secs = 0.0
        self._remove_drive = ""
        self._remove_fp = None
        self._job_kind = ""
        self._job_progress_seen = False
        # Second line, always shown: what the queue is doing (on EVERY tab, whenever
        # files are waiting or being added - see _update_queue_status). (No "View
        # queue" link: the Add Multiple tab is right there in the tab bar, with a
        # badge counting what's still to go. No "Show details" either: the details
        # log below is always shown.)
        self.queue_row = tk.Frame(self.progress_frame, bg=C["bg"])
        self.queue_row.pack(fill="x", pady=(2, 0))
        # width=1, like the progress text: a long queue line is clipped, never widens the window.
        self.queue_lbl = tk.Label(self.queue_row, text="", bg=C["bg"], fg=C["text"],
                                   font=UF(9, "bold"), anchor="w", justify="left", width=1)
        self.queue_lbl.pack(side="left", fill="x", expand=True)

        # Result banner: hidden until a job finishes (see _show_result_banner).
        self._banner_kw = dict(outer)
        # Finish card: tinted by outcome (green / red / gray), a bold title, one line of
        # what happens next, and the next-step buttons (see _result_summary()).
        self.result_frame = tk.Frame(self, bg=C["card_border"])
        self._result_face = tk.Frame(self.result_frame, bg=C["res_ok_bg"])
        self._result_face.pack(fill="both", expand=True, padx=1, pady=1)
        self._result_inner = tk.Frame(self._result_face, bg=C["res_ok_bg"])
        self._result_inner.pack(fill="x", padx=12, pady=(7, 8))
        self._result_text = tk.Frame(self._result_inner, bg=C["res_ok_bg"])
        self._result_text.pack(side="left", fill="x", expand=True)
        self.result_lbl = tk.Label(self._result_text, text="", bg=C["res_ok_bg"], fg=C["text"],
                                    font=UF(10, "bold"), anchor="w", justify="left")
        self.result_lbl.pack(fill="x")
        self.result_sub_lbl = tk.Label(self._result_text, text="", bg=C["res_ok_bg"],
                                       fg=C["muted"], font=UF(9), anchor="w", justify="left",
                                       wraplength=520)
        self.result_eject_btn = _win_button(self._result_inner, "Eject", self._eject_drive, width=8)
        self.result_open_btn = _win_button(self._result_inner, "Open drive", self._open_drive_folder, width=11)
        self.result_again_btn = _win_button(self._result_inner, "Add another",
                                            self._result_add_another, width=12)

        log_wrap = tk.Frame(self, bg=C["progress_bg"])
        log_wrap.pack(fill="both", expand=True, **outer, pady=(4, 0))
        self.log_text = tk.Text(log_wrap, height=5, bg=C["progress_bg"], fg=C["progress_fg"],
                                 font=("Consolas" if IS_WINDOWS else "monospace", 9),
                                 relief="flat", wrap="word", state="disabled",
                                 insertbackground=C["progress_fg"])
        sb = tk.Scrollbar(log_wrap, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.pack(side="left", fill="both", expand=True, padx=(2, 0), pady=2)
        sb.pack(side="right", fill="y", pady=2)
        self.log_text.tag_configure("error", foreground=C["danger"])
        self.log_text.tag_configure("warn", foreground=C["warn"])
        self.log_text.tag_configure("success", foreground=C["success"])
        # Always shown.
        self._log_wrap = log_wrap

        # ── Create / Close: on the progress row (see above) ───────────
        tk.Frame(self, bg=C["bg"], height=S(10)).pack(side="bottom", fill="x")   # bottom margin
        btns = tk.Frame(self._btn_host, bg=C["bg"])
        btns.pack(side="right", padx=(8, 0))
        self.create_btn = _primary_button(btns, "Create", self.do_create, state="disabled", size="md")
        self.create_btn.pack(side="left", padx=(0, 6))
        _add_tooltip(self.create_btn,
                     "Copies the selected distro's ISO to this drive. "
                     "Hidden until the drive is prepared - preparing a "
                     "blank drive is done via the \"Prepare this "
                     "drive...\" button on the card that takes the place "
                     "of Steps 2-4 until then.")
        # "Close" when idle; becomes a real "Cancel" while a cancellable copy or
        # download runs (see _refresh_cancel_btn / _on_cancel_btn).
        self._cancel_btn = _win_button(btns, "Close", self._on_cancel_btn, width=12)
        self._cancel_btn.pack(side="left")
        self.bottom_btns_frame = btns
        self.protocol("WM_DELETE_WINDOW", self._on_window_close)

    def _build_install_view(self):
        self.install_view = tk.Frame(self.body, bg=C["bg"])

        # ── Prepare-drive prompt: shown IN PLACE OF Steps 2-4 whenever
        # the selected drive isn't prepared yet (see _update_step_gating()
        # below). Greying Steps 2-4 out on top of the still-fully-visible
        # step content was one option, but a not-yet-prepared drive can't
        # actually use any of them - it has no distro to pick a matching
        # ISO pattern for, no bootloader for Download ISO to target - so
        # showing the fields at all (even disabled) suggested there was
        # something to look at there. Swapping them out for a single
        # explanatory prompt + button makes "prepare this drive" the only
        # thing to do next, rather than a disabled wizard sitting in the
        # way of it.
        #
        # Laid out as one soft card, top to bottom: what this step is, what
        # it does for you, what comes after (so the wizard feels short), an
        # erase notice, and the single button to press. Everything except
        # the button lives in the always-visible card; _refresh_prepare_card()
        # fills in the wording for the selected drive.
        P = C["panel"]
        prep_prompt = tk.Frame(self.install_view, bg=C["bg"])
        card_edge, inner = _card(prep_prompt, padx=24, pady=(14, 16))
        card_edge.pack(fill="x", pady=(2, 0))
        head = _heading(inner, "STEP 2  \u00b7  PREPARE", "", bg=P)
        head.pack(anchor="w")
        self._prep_eyebrow = head.eyebrow_lbl
        self._prep_title = tk.Label(inner, text="", bg=P, fg=C["text"],
                                    font=UF(15, "bold"), anchor="w", justify="left",
                                    wraplength=420)
        self._prep_title.pack(anchor="w", pady=(2, 0))
        self._prepare_prompt_msg = tk.Label(
            inner, text="", bg=P, fg=C["muted"], font=UF(10),
            anchor="w", justify="left", wraplength=420)
        self._prepare_prompt_msg.pack(anchor="w", pady=(4, 12))
        # Only for a drive that can actually be prepared (see _refresh_prepare_card).
        # Worded as "if you do this", never "you need to": a drive that looks
        # unprepared may simply not be meant for UUI, so nothing here is a next step
        # you are expected to take - the chips are all outlined for the same reason.
        self._prep_detail = tk.Frame(inner, bg=P)
        tk.Label(self._prep_detail, text="If you set it up", bg=P, fg=C["muted"],
                 font=UF(9, "bold"), anchor="w").pack(anchor="w", pady=(0, 6))
        flow = tk.Frame(self._prep_detail, bg=P)
        flow.pack(anchor="w", pady=(0, 12))
        # (separator or None, chip): laid out side by side, or one per line when the
        # card is too narrow for that - see _fit_prepare_card().
        self._prep_flow_items = []
        for i, step_text in enumerate(("Prepare the drive", "Choose a distro", "Add it to the drive")):
            sep = None
            if i:
                sep = tk.Label(flow, text="\u203a", bg=P, fg="#9aa7b8", font=UF(12))
            chip = _flow_chip(flow, i + 1, step_text, False, P)
            self._prep_flow_items.append((sep, chip))
        self._prep_flow_vertical = None
        warn = _notice(self._prep_detail, wrap=420)
        warn.pack(fill="x", pady=(0, 14))
        self._prep_warn = warn.text_lbl
        self._prep_inner = inner
        self._prep_warn_box = warn
        self._prep_btn_row = tk.Frame(inner, bg=P)
        self._prep_btn_row.pack(fill="x")
        self._prepare_prompt_btn = _primary_button(self._prep_btn_row, "Prepare this drive\u2026",
                                                   self.do_create)
        # Not packed here: _update_step_gating() shows it, inside this card, whenever
        # the selected drive isn't prepared.
        _add_tooltip(self._prepare_prompt_btn,
                     "Opens a window where you choose the options and confirm. "
                     "Preparing erases the whole disk this drive is on - every volume or "
                     "partition on it - and installs the UUI + Ventoy bootloader; nothing "
                     "is changed until you confirm "
                     "there. Once it finishes, Steps 2-4 unlock so you can add a distro.")
        prep_prompt.pack_forget()
        self._prepare_prompt_frame = prep_prompt
        self._fit_prepare_card()

        # Step 2: distro (type-to-search list)
        step2 = tk.Frame(self.install_view, bg=C["bg"])
        step2.pack(fill="x", pady=(0, 8))
        self._step2_frame = step2
        # One line, like Steps 1 and 3: the eyebrow on the left and, where drag and drop
        # works, a "Drop ISO files here" pill on the right (it also opens a file picker).
        s2head = tk.Frame(step2, bg=C["bg"])
        s2head.pack(fill="x")
        self._step2_heading = _heading(s2head, "STEP 2  \u00b7  CHOOSE A DISTRO", "")
        self._step2_heading.pack(side="left", anchor="s", pady=(0, 2))
        # The two ways to fill Step 2, said in one short line; the arrow points at the
        # drop pill (its wording changes in _enable_drag_and_drop).
        self._step2_hint = tk.Label(s2head, text="Select one from the list below.",
                                    bg=C["bg"], fg=C["muted"], font=UF(9), anchor="w")
        self._step2_hint.pack(side="left", anchor="s", padx=(12, 6), pady=(0, 2))
        self._step2_drop = DropZone(s2head, "Drop ISO files here", command=self._pick_and_add_files)
        _add_tooltip(self._step2_drop,
                     "Drag ISO files here from your file manager (or click to pick them). "
                     "Each file's distro is detected from its name and it is added to the "
                     "drive straight away. Files that aren't recognised wait in Add "
                     "Multiple for you to choose their distro.")
        self._all_distro_names = sorted(d["name"] for d in distros.DISTROS)
        self.distro_var = StringVar()
        # A bordered wrapper frame holding a small magnifying-glass icon
        # + a borderless Entry, rather than a plain Entry on its own -
        # reads as a single search field with the icon signaling "type
        # here to search" the way a browser/app search box would, since
        # nothing else about a bare text box makes that obvious. The
        # icon is hand-drawn on a small Canvas (see _draw_search_icon())
        # rather than a Unicode/emoji glyph in a Label - a drawn shape
        # renders identically on every platform/font, where an emoji
        # character depends on the OS having a matching emoji font
        # installed and can silently show as a blank box ("tofu") if not.
        search_wrap = tk.Frame(step2, bg=C["entry_bg"], highlightthickness=1,
                                highlightbackground="#d9d9d9", highlightcolor="#d9d9d9")
        search_wrap.pack(fill="x", pady=(2, 0))
        search_icon = tk.Canvas(search_wrap, width=16, height=16, bg=C["entry_bg"],
                                 highlightthickness=0)
        search_icon.pack(side="left", padx=(6, 2), pady=4)
        self._draw_search_icon(search_icon)
        self.distro_search_entry = tk.Entry(search_wrap, textvariable=self.distro_var,
                                             bg=C["entry_bg"], fg=C["text"],
                                             relief="flat", bd=0, font=UF(10))
        self.distro_search_entry.pack(side="left", fill="x", expand=True, padx=(0, 6), pady=4)
        self.distro_search_entry.bind("<KeyRelease>", self._filter_distro_list)
        self.distro_search_entry.bind("<Down>", self._focus_distro_list)
        self.distro_search_entry.bind("<Return>", self._select_first_distro_match)

        distro_list_frame = tk.Frame(step2, bg=C["bg"], highlightthickness=1,
                                      highlightbackground="#d9d9d9")
        distro_list_frame.pack(fill="x", pady=(2, 0))
        self.distro_listbox = tk.Listbox(distro_list_frame, height=5, bg=C["entry_bg"],
                                          fg=C["text"], relief="flat",
                                          selectbackground=C["accent"],
                                          selectforeground="#ffffff",
                                          font=UF(10), activestyle="none",
                                          exportselection=False, selectmode="extended")
        self.distro_listbox.pack(side="left", fill="both", expand=True, padx=(2, 0), pady=2)
        dsb = tk.Scrollbar(distro_list_frame, command=self.distro_listbox.yview)
        self.distro_listbox.configure(yscrollcommand=dsb.set)
        dsb.pack(side="right", fill="y", pady=2)
        _add_tooltip(self.distro_listbox,
                     "The distro/OS to install. Picking one here sets the "
                     "category UUI files it under and, where supported, "
                     "unlocks the Download ISO shortcut below instead of "
                     "needing a local file. Ctrl-click or Shift-click to pick "
                     "several: Download then queues them all in Add Multiple.")
        self.distro_listbox.bind("<<ListboxSelect>>", self._on_distro_list_select)
        self.distro_listbox.bind("<Double-Button-1>", self._on_distro_list_select)
        self._distro_list_names = list(self._all_distro_names)
        for n in self._distro_list_names:
            self.distro_listbox.insert(END, n)

        # ── Distro detail panel: description + category + Homepage/
        # Download links, populated on selection by _apply_distro_selection.
        # dl (Download2Get) and hp (Homepage) are two DIFFERENT fields in
        # distros.json/UUI.nsi's DistroList.nsh - dl is where to actually
        # get the ISO, hp is the project's own homepage - so both get
        # their own link rather than collapsing into one.
        detail_frame = tk.Frame(step2, bg=C["bg"])
        detail_frame.pack(fill="x", pady=(4, 0))
        self.distro_desc_lbl = tk.Label(detail_frame, text="", bg=C["bg"],
                                         fg=C["muted"], font=UF(9), anchor="w",
                                         justify="left", wraplength=560)
        self.distro_desc_lbl.pack(fill="x", anchor="w")
        link_row = tk.Frame(detail_frame, bg=C["bg"])
        link_row.pack(fill="x", pady=(2, 0))
        self.distro_hp_link = tk.Label(link_row, text="", bg=C["bg"], fg=C["accent"],
                                        font=UF(9, "underline"), cursor="hand2")
        self.distro_hp_link.pack(side="left")
        self.distro_hp_link.bind("<Button-1>", lambda e: _open_url(self._distro_hp_url))
        self.distro_dl_link = tk.Label(link_row, text="", bg=C["bg"], fg=C["accent"],
                                        font=UF(9, "underline"), cursor="hand2")
        self.distro_dl_link.pack(side="left", padx=(16, 0))
        self.distro_dl_link.bind("<Button-1>", lambda e: _open_url(self._distro_dl_url))
        self._distro_hp_url = ""
        self._distro_dl_url = ""

        # ── Step 3: ISO / ZIP file ──────────────────────────────────────
        step3 = tk.Frame(self.install_view, bg=C["bg"])
        step3.pack(fill="x", pady=(0, 8))
        self._step3_frame = step3
        _heading(step3, "STEP 3  \u00b7  CHOOSE THE FILE").pack(anchor="w", pady=(2, 0))
        row3top = tk.Frame(step3, bg=C["bg"])
        row3top.pack(fill="x", pady=(2, 0))
        self.step3_lbl = tk.Label(row3top, text="Browse to your ISO/ZIP file.",
                                    bg=C["bg"], fg=C["warn"], font=UF(9, "bold"), anchor="w")
        self.step3_lbl.pack(side="left")
        self.show_all_iso_var = BooleanVar(value=False)
        self.show_all_chk = tk.Checkbutton(row3top, text="Show All ISOs?", variable=self.show_all_iso_var,
                        bg=C["bg"], fg=C["text"], selectcolor=C["bg"],
                        activebackground=C["bg"], font=UF(9), bd=0,
                        highlightthickness=0)
        self.show_all_chk.pack(side="right")
        _add_tooltip(self.show_all_chk,
                     "When browsing for a file, show every file instead "
                     "of filtering the picker to just ISO/ZIP files that "
                     "match the selected distro.")

        row3 = tk.Frame(step3, bg=C["bg"])
        row3.pack(fill="x", pady=(3, 0))
        self.iso_lbl = tk.Label(row3, text="No ISO selected", bg=C["bg"], fg=C["muted"],
                                  font=("Consolas" if IS_WINDOWS else "monospace", 9),
                                  anchor="w")
        self.iso_lbl.pack(side="left", fill="x", expand=True)
        # Kept as self.browse_btn (not an anonymous local) so it can be
        # disabled while a job is running - most importantly while
        # Download ISO is fetching straight to the drive, since Browse
        # picking a *local* file mid-download would be confusing (which
        # one does Create end up using?). Disabled/re-enabled the same
        # place the other Step 1/3 controls are: _run_job() /
        # _update_action_buttons() below.
        self.browse_btn = _win_button(row3, "Browse...", self.browse_iso, width=10)
        self.browse_btn.pack(side="right")
        _add_tooltip(self.browse_btn,
                     "Pick a local ISO/ZIP file from disk to install. "
                     "Filtered to file types matching the selected distro "
                     "unless \"Show All ISOs?\" is checked.")
        # Auto-fetches the ISO straight to the drive, resolved via
        # iso_resolver.py/iso_sources.json (see install.run_download_iso).
        # Hidden entirely (not just disabled) unless the selected distro
        # has a working resolver AND the drive is prepared -
        # see _update_download_btn_state(). 71 of 131 distros.json entries
        # are {"type": "unsupported"} in iso_sources.json (no verified
        # download path exists at all for those), so showing a disabled
        # button for most distros would be the normal state, not the
        # exception - hiding it is less noisy than a button that's
        # greyed out more often than not.
        self.download_btn = _win_button(row3, "Download ISO", self.do_download_iso,
                                         width=16, state="disabled")
        _add_tooltip(self.download_btn,
                     "Fetches the ISO for the selected distro straight to "
                     "the drive, skipping the need to download it "
                     "yourself first. Only shown for distros with a "
                     "known, working download source. With several distros "
                     "selected (Ctrl/Shift-click) they all go into the Add "
                     "Multiple queue and download one after another.")
        # Not packed here - _update_download_btn_state() packs/forgets it.

        # ── Step 4: persistence (optional) ──────────────────────────────
        step4 = tk.Frame(self.install_view, bg=C["bg"])
        # Retitled dynamically by _update_step4_label(): the slider does
        # double duty (regular Ventoy persistence file size for Linux
        # distros, VHD disk size for Windows To Go), and "Persistent file
        # size" reads as nonsense once you've checked "Windows To Go" -
        # there's no persistence file involved there, just the VHD itself.
        self.step4_head = _heading(step4, "STEP 4", "")
        self.step4_head.pack(anchor="w", pady=(2, 0))
        self.step4_lbl = tk.Label(step4, text="", bg=C["bg"], fg=C["text"],
                                   font=UF(9, "bold"), anchor="w")
        self.step4_lbl.pack(anchor="w", pady=(2, 0))
        self._update_step4_label()
        persist_row = tk.Frame(step4, bg=C["bg"])
        persist_row.pack(fill="x", pady=(2, 0))
        # persist_slider_var is whatever the Scale widget itself holds -
        # a raw MB value in continuous mode, or a 0..3 step index in
        # stepped mode (see _apply_persist_mode). persist_mb_var is
        # always the final MB value that actually gets sent to the
        # install job, so callers never need to know which mode is active.
        self.persist_slider_var = IntVar(value=0)
        self.persist_mb_var = IntVar(value=0)
        self.persist_scale = tk.Scale(persist_row, from_=0, to=32768,
                                       orient="horizontal", variable=self.persist_slider_var,
                                       bg=C["bg"], fg=C["text"], troughcolor=C["slider_trough"],
                                       activebackground=C["accent"], highlightthickness=1,
                                       highlightbackground=C["slider_edge"],
                                       highlightcolor=C["accent"], bd=0,
                                       command=self._on_persist_slide,
                                       length=420, showvalue=False)
        self.persist_scale.pack(side="left", fill="x", expand=True)
        _add_tooltip(self.persist_scale,
                     "How much space (in MB) to set aside so changes "
                     "persist between boots on this distro - or, for "
                     "Windows To Go, the total size of the VHD itself. "
                     "0/None skips it.")
        self.persist_lbl = tk.Label(persist_row, text="None", bg=C["bg"],
                                     fg=C["muted"], font=UF(9), width=16)
        self.persist_lbl.pack(side="left", padx=8)
        step4.pack_forget()  # shown only once a distro with a persist type is picked
        self._step4_frame = step4
        self._persist_stepped = False

    # ── Test Boot (QEMU only - VirtualBox and LAN/browser share are
    # intentionally out of scope for this tab). Operates on whatever drive
    # is selected in Step 1 - no separate drive/disk picker needed here;
    # _drive_path_str()/_selected_disk_identifier() already know both. ──
    def _build_testboot_view(self):
        self.testboot_view = tk.Frame(self.body, bg=C["bg"])

        hdr = tk.Frame(self.testboot_view, bg=C["bg"])
        hdr.pack(fill="x")
        _heading(hdr, "TEST BOOT", "Try an ISO without restarting",
                 "Boots an ISO from the selected drive in QEMU, right here on this PC.",
                 size=11).pack(side="left")
        _win_button(hdr, "Refresh ISOs", self._refresh_testboot_isos,
                    width=13).pack(side="right", anchor="n")

        list_frame = tk.Frame(self.testboot_view, bg=C["bg"], highlightthickness=1,
                               highlightbackground="#d9d9d9")
        list_frame.pack(fill="both", expand=True, pady=(6, 8))
        self.testboot_listbox = tk.Listbox(list_frame, bg=C["entry_bg"], fg=C["text"],
                                            relief="flat", selectbackground=C["accent"],
                                            font=UF(9))
        tb_scroll = tk.Scrollbar(list_frame, command=self.testboot_listbox.yview)
        tb_scroll.pack(side="right", fill="y")
        self.testboot_listbox.pack(side="left", fill="both", expand=True)
        self.testboot_listbox.configure(yscrollcommand=tb_scroll.set)
        _add_tooltip(self.testboot_listbox,
                     "ISOs found on the selected drive. Pick one and click "
                     "Test Boot Selected ISO to boot it in QEMU without "
                     "restarting your PC.")

        iso_row = tk.Frame(self.testboot_view, bg=C["bg"])
        iso_row.pack(fill="x")
        _primary_button(iso_row, "Test Boot Selected ISO", self._do_test_boot_iso,
                        size="md").pack(side="left")

        # Whole-drive section: only ever shown for a drive that already has
        # Ventoy's own "ventoy" folder at its root (i.e. it's actually been
        # prepared for Ventoy boot, regardless of whether that was done via
        # UUI, YUMI, or plain Ventoy2Disk - is_ventoy_prepared_drive() only
        # checks for that folder, nothing UUI-specific). Hidden entirely -
        # not just disabled - for anything else, since whole-drive boot has
        # no meaning on a drive that was never set up for it.
        # Writes are automatic (no checkbox) whenever this section is even
        # showing: Ventoy needs write access to actually boot properly (its
        # own env/state, not just persistence), so a plain USB-hardware-
        # equivalent read-only mode isn't something worth offering here -
        # _do_test_boot_drive() always passes allow_write=True.
        self.testboot_whole_frame, _wf = _card(self.testboot_view, padx=14, pady=(10, 12))
        _heading(_wf, "WHOLE DRIVE", "Boot the drive itself",
                 "Starts the drive the same way real hardware would.",
                 bg=C["panel"], size=10).pack(anchor="w")
        _win_button(_wf, "Test Boot Whole Drive", self._do_test_boot_drive,
                    width=22).pack(anchor="w", pady=(8, 0))
        _add_tooltip(self.testboot_whole_frame,
                     "Boots the entire drive in QEMU exactly as real "
                     "hardware would - the boot menu and everything on "
                     "it, not just a single ISO.")
        # Not packed here - _refresh_testboot_isos() packs/forgets it based
        # on whether the selected drive is actually Ventoy-prepared.

    def _refresh_testboot_isos(self):
        if not hasattr(self, "testboot_listbox"):
            return
        self.testboot_listbox.delete(0, END)
        drive_path_str = self._drive_path_str()
        if not drive_path_str:
            self.testboot_whole_frame.pack_forget()
            return
        # list_isos_on_drive()/is_ventoy_prepared_drive() both do plain
        # filesystem lookups (.iterdir(), "<drive>/ventoy") - they need the
        # MOUNTED filesystem root, not the raw device/path from
        # _drive_path_str() (e.g. "/dev/sdb1" on Linux). Passing the raw
        # device silently no-ops both calls (OSError -> swallowed -> empty
        # list / False), which is why this list looked empty on Linux.
        # Same device-vs-mount-root split the Manage Installed tab already
        # makes via drives.drive_root() - see refresh_installed().
        drive_root = drives.drive_root(drive_path_str)
        if drive_root:
            drive_root = Path(drive_root)
            for iso in testboot.list_isos_on_drive(drive_root):
                self.testboot_listbox.insert(END, str(iso))
        if drive_root and testboot.is_ventoy_prepared_drive(drive_root):
            self.testboot_whole_frame.pack(fill="x", pady=(10, 0))
        else:
            self.testboot_whole_frame.pack_forget()

    def _ensure_qemu_then(self, drive_path: Path, on_ready):
        """Runs on_ready() once qemu-system-x86_64 is confirmed available
        for drive_path - either right away, or (Windows only) after
        walking the user through downloading it. This is an on-demand
        prompt rather than a standalone "Download QEMU" button, so it
        only appears when a boot is actually attempted and QEMU is
        actually missing.

        Windows and Linux diverge here on purpose, not just in wording:
        on Windows there's a real "Download QEMU" action to offer
        (testboot.run_download_portableemu() actually fetches and
        installs a portable build). On Linux there is nothing to
        download - see testboot.py's module docstring for why a portable
        Linux QEMU build isn't practical to redistribute the way the
        Windows one is - so this shows testboot._qemu_install_hint()'s
        distro-aware install command directly instead of a Yes/No
        "download it?" prompt that would do nothing useful on Yes."""
        if testboot.find_qemu_binary(drive_path):
            on_ready()
            return

        if not IS_WINDOWS:
            messagebox.showwarning(
                "QEMU not found",
                "No qemu-system-x86_64 was found on your PATH or on the "
                "selected drive.\n\n" + testboot._qemu_install_hint())
            return

        if not messagebox.askyesno(
            "QEMU not found",
            "No qemu-system-x86_64 was found on your PATH or on the "
            "selected drive.\n\n"
            f"Download QEMU (~150 MB) and install it to "
            f"{drive_path}\\PortableEMU\\qemu-windows now?",
        ):
            return

        def _on_download_done(rc):
            # Re-check rather than trust rc: this just decides whether to
            # auto-continue into the boot, the job itself already logged
            # the specific failure reason (if any) to the shared log.
            if testboot.find_qemu_binary(drive_path):
                on_ready()

        self._run_job(lambda q: testboot.run_download_portableemu(drive_path, q),
                       on_done=_on_download_done)

    def _do_test_boot_iso(self):
        sel = self.testboot_listbox.curselection()
        if not sel:
            messagebox.showinfo("Test Boot", "Select an ISO from the list first.")
            return
        iso_path = Path(self.testboot_listbox.get(sel[0]))
        drive_path_str = self._drive_path_str()
        # find_qemu_binary()/run_test_boot_iso_qemu() only ever use
        # drive_path for the "<drive>/PortableEMU/..." filesystem lookup -
        # same device-vs-mount-root distinction as _refresh_testboot_isos()
        # above, so this needs the mount root too, not the raw device.
        drive_root = drives.drive_root(drive_path_str) if drive_path_str else None
        drive_path = Path(drive_root) if drive_root else None

        def _boot():
            self._run_job(lambda q: testboot.run_test_boot_iso_qemu(iso_path, drive_path, q),
                           on_done=lambda rc: None)

        if drive_path:
            self._ensure_qemu_then(drive_path, _boot)
        else:
            _boot()

    def _do_test_boot_drive(self):
        drive_path_str = self._drive_path_str()
        if not drive_path_str:
            messagebox.showwarning("No drive", "Please select a drive first.")
            return
        disk_id = self._selected_disk_identifier()
        if disk_id is None:
            messagebox.showwarning("Test Boot",
                                    "Couldn't determine the physical disk for "
                                    "this drive - try clicking Refresh on Step 1 first.")
            return
        # disk_id (raw device/physical-disk number) is what actually goes to
        # QEMU's -drive for the whole-disk boot and to is_system_disk() -
        # that part stays a device identifier, unchanged. drive_path here is
        # ONLY used for the "<drive>/PortableEMU/..." filesystem lookup
        # inside find_qemu_binary(), so - same as _do_test_boot_iso() above -
        # it needs the mount root, not the raw device.
        drive_root = drives.drive_root(drive_path_str)
        drive_path = Path(drive_root) if drive_root else None

        def _boot():
            self._run_job(
                lambda q: testboot.run_test_boot_drive_qemu(disk_id, drive_path, True, q),
                on_done=lambda rc: None)

        self._ensure_qemu_then(drive_path, _boot)

    def _build_manage_view(self):
        self.manage_view = tk.Frame(self.body, bg=C["bg"])
        _heading(self.manage_view, "MANAGE INSTALLED", "Installed on this drive",
                 "Select one or more to remove them from the drive.",
                 size=11).pack(anchor="w")
        # One line above the list: Search at the left, Sort by at the right. It
        # takes its height from the list, so the window doesn't grow.
        tools = tk.Frame(self.manage_view, bg=C["bg"])
        tools.pack(fill="x", pady=(4, 0))
        self._build_installed_search(tools)
        # Sort: remembered between runs (uui_settings.json "installed_sort").
        sort_box = tk.Frame(tools, bg=C["bg"])
        sort_box.pack(side="right")
        self._sort_labels = dict(install.INSTALLED_SORTS)
        saved = _load_persisted_settings().get("installed_sort", "name")
        if saved not in self._sort_labels:
            saved = "name"
        self._installed_sort = saved
        self.installed_sort_var = StringVar(value=self._sort_labels[saved])
        tk.Label(sort_box, text="Sort by", bg=C["bg"], fg=C["muted"],
                 font=UF(9)).pack(side="left", padx=(0, 4))
        self.installed_sort_combo = ttk.Combobox(
            sort_box, textvariable=self.installed_sort_var, state="readonly",
            values=list(self._sort_labels.values()),
            width=max(len(v) for v in self._sort_labels.values()))
        self.installed_sort_combo.pack(side="left")
        self.installed_sort_combo.bind("<<ComboboxSelected>>", self._on_installed_sort)
        list_frame = tk.Frame(self.manage_view, bg=C["bg"], highlightthickness=1,
                               highlightbackground="#d9d9d9")
        list_frame.pack(fill="both", expand=True, pady=(4, 0))
        self.installed_listbox = tk.Listbox(list_frame, bg=C["entry_bg"], fg=C["text"],
                                             relief="flat", selectbackground=C["accent"],
                                             selectforeground="#ffffff", selectmode="extended",
                                             font=UF(10), activestyle="none",
                                             exportselection=False)
        self.installed_listbox.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        isb = tk.Scrollbar(list_frame, command=self.installed_listbox.yview)
        self.installed_listbox.configure(yscrollcommand=isb.set)
        isb.pack(side="right", fill="y", pady=4)
        self._installed_items: list = []     # what the list shows, in order
        self._installed_all: list = []       # everything on the drive
        _add_tooltip(self.installed_listbox,
                     "Everything currently installed on this drive. "
                     "Ctrl/Shift-click to select more than one, then "
                     "Remove Selected to delete them together.")

        row = tk.Frame(self.manage_view, bg=C["bg"])
        row.pack(fill="x", pady=(6, 0))
        self.remove_persist_var = BooleanVar(value=True)
        remove_persist_chk = tk.Checkbutton(row, text="Also remove persistence file",
                        variable=self.remove_persist_var, bg=C["bg"], fg=C["text"],
                        selectcolor=C["bg"], activebackground=C["bg"],
                        font=UF(9), bd=0, highlightthickness=0)
        remove_persist_chk.pack(side="left")
        _add_tooltip(remove_persist_chk,
                     "When removing a distro that has a persistence file, "
                     "delete that file too instead of leaving it behind "
                     "on the drive.")
        self.remove_selected_btn = _win_button(row, "Remove Selected", self.do_remove,
                                               danger=True)
        self.remove_selected_btn.pack(side="right")
        _add_tooltip(self.remove_selected_btn,
                     "Permanently deletes whatever is selected above from "
                     "the drive. Select multiple to remove them in one go.")

    # Add Multiple: Browse, plus drag and drop where available (see
    # uui_engine/dragdrop.py and _on_files_dropped()).
    def _build_addmulti_view(self):
        self.addmulti_view = tk.Frame(self.body, bg=C["bg"])
        self._multi_queue: list = []
        self._multi_processing = False

        hdr = tk.Frame(self.addmulti_view, bg=C["bg"])
        hdr.pack(fill="x")
        # Eyebrow + title only: the drop area / Browse pill says what to do, and the
        # rows say where each file goes (keeps this tab short).
        # Browse pill packed first so it keeps its size; the title wraps beside it.
        self._multi_browse_zone = DropZone(hdr, "Browse for files\u2026",
                                           command=self._browse_multiple_isos, min_width=150)
        self._multi_browse_zone.pack(side="right", anchor="n", pady=(2, 0))
        multi_head = _heading(hdr, "ADD MULTIPLE", "Queue several files, then add them in one go",
                              size=11, wrap=300)
        multi_head.pack(side="left", fill="x", expand=True)
        self._multi_head = multi_head
        _add_tooltip(self._multi_browse_zone,
                     "Pick one or more ISO/IMG/VHD(x) files to queue up (or drag them "
                     "here). Nothing is copied to the drive until \"Add to Drive\" "
                     "is clicked.")

        # Transient dark-red notice for files skipped at queue time because
        # they're already on the drive - shown instead of adding a row with
        # its own Remove button (that's what Manage Installed is for).
        # Hidden by default; shown/hidden per-browse by
        # _show_multi_already_installed_notice().
        self._multi_notice_lbl = tk.Label(
            self.addmulti_view, text="", bg=C["bg"], fg=C["danger"],
            font=UF(9), anchor="w", justify="left", wraplength=400)

        list_frame = tk.Frame(self.addmulti_view, bg=C["bg"], highlightthickness=1,
                               highlightbackground="#d9d9d9")
        list_frame.pack(fill="both", expand=True, pady=(6, 0))
        self._multi_canvas = tk.Canvas(list_frame, bg=C["bg"], highlightthickness=0,
                                       yscrollincrement=20)
        multi_scroll = tk.Scrollbar(list_frame, command=self._multi_canvas.yview)
        multi_scroll.pack(side="right", fill="y")
        self._multi_canvas.pack(side="left", fill="both", expand=True)
        self._multi_canvas.configure(yscrollcommand=multi_scroll.set)
        self._multi_rows_inner = tk.Frame(self._multi_canvas, bg=C["bg"])
        multi_window_id = self._multi_canvas.create_window(
            (0, 0), window=self._multi_rows_inner, anchor="nw")
        self._multi_rows_inner.bind(
            "<Configure>",
            lambda e: self._multi_canvas.configure(scrollregion=self._multi_canvas.bbox("all")))
        # Canvas windows don't inherit the canvas's width on their own - the
        # inner frame otherwise just shrinks to fit its own content, leaving
        # rows narrow with empty space beside them. Re-stretch the
        # window item to match the canvas any time the canvas is resized.
        self._multi_canvas.bind(
            "<Configure>",
            lambda e: self._multi_canvas.itemconfig(multi_window_id, width=e.width))
        # Empty state: a big drop / click area (see DropZone). Its wording changes to
        # mention dropping once drag and drop is known to work (_enable_drag_and_drop).
        self._multi_empty_lbl = DropZone(
            self._multi_rows_inner, "No files queued yet",
            sub="Click here to pick ISO, IMG or VHD(x) files - you can select several at once.",
            command=self._browse_multiple_isos, big=True)
        self._multi_empty_lbl.pack(fill="x", padx=S(10), pady=S(10))


        # Two lines so the tab fits the window's fixed width (set from the Install
        # tab at startup): the main actions and the summary, then the tidy-up buttons.
        bottom = tk.Frame(self.addmulti_view, bg=C["bg"])
        bottom.pack(fill="x", pady=(8, 0))
        self._multi_bottom = bottom
        self.multi_add_all_btn = _primary_button(bottom, "Add All to Drive",
                                                  self._start_queue_clicked, state="disabled",
                                                  size="md")
        self.multi_add_all_btn.pack(side="left")
        _add_tooltip(self.multi_add_all_btn,
                     "Copies the queued files to the selected drive, one at a time "
                     "in the order shown (one write at a time is fastest on a USB "
                     "drive and keeps each file in one piece). Files added while "
                     "this runs are picked up automatically.")
        self.multi_stop_btn = _win_button(bottom, "Stop", lambda: self._on_cancel_btn(),
                                           width=8, state="disabled")
        self.multi_stop_btn.pack(side="left", padx=(6, 0))
        _add_tooltip(self.multi_stop_btn,
                     "Stops after cancelling the files being copied right now. Finished files "
                     "stay on the drive; the rest stay queued.")
        self._multi_summary_lbl = tk.Label(bottom, text="", bg=C["bg"], fg=C["muted"],
                                            font=UF(9, "bold"), anchor="w", justify="left",
                                            wraplength=200)
        self._multi_summary_lbl.pack(side="left", padx=(12, 0), fill="x", expand=True)

        tidy = tk.Frame(self.addmulti_view, bg=C["bg"])
        tidy.pack(fill="x", pady=(6, 0))
        clear_queue_btn = _win_button(tidy, "Clear Queue", self._clear_multi_queue,
                    width=12)
        clear_queue_btn.pack(side="left")
        _add_tooltip(clear_queue_btn,
                     "Drops every queued file without copying them - "
                     "doesn't touch anything already on the drive.")
        self.multi_clear_finished_btn = _win_button(tidy, "Clear Finished",
                                                     self._clear_finished_multi, width=13,
                                                     state="disabled")
        self.multi_clear_finished_btn.pack(side="left", padx=(6, 0))
        self.multi_retry_btn = _win_button(tidy, "Retry Failed", self._retry_failed_multi,
                                            width=12, state="disabled")
        self.multi_retry_btn.pack(side="left", padx=(6, 0))
        _add_tooltip(self.multi_retry_btn,
                     "Puts the files that failed or were stopped back in the queue so \"Add to Drive\" tries them again.")

        # Text that wraps (title, notice, summary) follows the tab's real width.
        self.addmulti_view.bind("<Configure>", self._fit_addmulti, add="+")
        self._update_multi_buttons()

    def _kick_multi_queue(self):
        """If a run is in progress, let it start more items now (a free slot,
        or just-queued files) instead of waiting for the next item to finish.
        No-op when no run is active or it is being stopped."""
        if getattr(self, "_multi_processing", False) and not self._multi_stop \
                and not self._cancelling:
            self._run_next_multi_item()

    # ── Close / Cancel button, result banner, eject ─────────────────────
    def _refresh_cancel_btn(self):
        if self._cancelling:
            text, state = "Cancelling...", "disabled"
        elif (self._job_running and self._job_cancel is not None) or self._multi_processing:
            text, state = "Cancel", "normal"
        else:
            text, state = "Close", "normal"
        self._cancel_btn.configure(text=text, state=state)

    def _request_cancel(self) -> None:
        """Ask the running cancellable job (or the multi queue) to stop."""
        self._cancelling = True
        self.progress_lbl.configure(text="Cancelling - stopping the transfer and removing the partial file ...")
        if self._multi_processing:
            self._multi_stop = True
            if self._multi_cancel_ev is not None:
                self._multi_cancel_ev.set()
            for it in self._multi_queue:
                ev = it.get("cancel_ev")
                if it.get("state") == "running" and ev is not None:
                    ev.set()
        elif self._job_cancel is not None:
            self._job_cancel.set()
        self._refresh_cancel_btn()
        self._update_multi_buttons()

    def _cancellable_running(self) -> bool:
        return self._multi_processing or (self._job_running and self._job_cancel is not None)

    def _on_cancel_btn(self):
        if not (self._job_running or self._multi_processing):
            self.destroy()
            return
        if self._cancelling:
            return
        if self._cancellable_running():
            if messagebox.askyesno("Cancel", "Stop now? Any file still being copied is removed from the "
                                              "drive, and anything already finished stays."):
                self._request_cancel()
            return
        if messagebox.askyesno("Job in progress",
                               "This job can't be cancelled safely. Closing now may leave the "
                               "drive incomplete.\n\nClose anyway?", icon="warning"):
            self.destroy()

    def _on_window_close(self):
        if not (self._job_running or self._multi_processing):
            self.destroy()
            return
        if self._cancellable_running():
            if messagebox.askyesno("Close", "A copy is still running. Stop it and close? The "
                                             "partial file is removed from the drive."):
                self._close_after_job = True
                self._request_cancel()
            return
        if messagebox.askyesno("Job in progress",
                               "A job is still running and can't be cancelled safely. Closing "
                               "now may leave the drive incomplete.\n\nClose anyway?", icon="warning"):
            self.destroy()

    def _hide_result_banner(self):
        if self.result_frame.winfo_manager():
            self.result_frame.pack_forget()

    def _show_result_banner(self, rc: int, cancelled: bool = False):
        secs = int(max(0, time.monotonic() - self._job_started))
        took = f"{secs // 60}:{secs % 60:02d}"
        kind = getattr(self, "_job_kind", "")
        title, sub, tone, actions = _result_summary(kind, rc, cancelled, took, self._job_label)
        if tone == "bad":
            self._toggle_log(True)
        face, edge, title_fg, sub_fg = {
            "ok": (C["res_ok_bg"], C["res_ok_edge"], C["success_dark"], C["muted"]),
            "bad": (C["res_bad_bg"], C["res_bad_edge"], C["danger"], C["muted"]),
            "idle": (C["res_idle_bg"], C["card_border"], C["text"], C["muted"]),
        }[tone]
        self.result_frame.configure(bg=edge)
        for w in (self._result_face, self._result_inner, self._result_text):
            w.configure(bg=face)
        self.result_lbl.configure(text=("\u2714  " if tone == "ok" else "") + title,
                                  bg=face, fg=title_fg)
        self.result_sub_lbl.configure(text=sub, bg=face, fg=sub_fg)
        if sub:
            if not self.result_sub_lbl.winfo_manager():
                self.result_sub_lbl.pack(fill="x", pady=(2, 0))
        elif self.result_sub_lbl.winfo_manager():
            self.result_sub_lbl.pack_forget()
        self.result_again_btn.configure(text="Add a distro" if kind == "prepare" else "Add another")
        # Packed right-to-left, so Eject ends up rightmost.
        for name, btn in (("eject", self.result_eject_btn), ("open", self.result_open_btn),
                          ("again", self.result_again_btn)):
            if name in actions:
                if name != "again":
                    btn.configure(state="normal", text=btn.cget("text").replace("Ejecting...", "Eject"))
                btn.pack_forget()
                btn.pack(side="right", padx=(0, 0) if name == "eject" else (0, 6))
            else:
                btn.pack_forget()
        self.result_frame.pack(fill="x", pady=(4, 0), after=self.progress_frame, **self._banner_kw)

    def _result_add_another(self):
        """Finish-card next step: back to the distro picker, ready to type."""
        self._hide_result_banner()
        self.switch_view("install")
        try:
            self.distro_search_entry.focus_set()
        except Exception:
            ignored()

    def _open_drive_folder(self):
        root = drives.drive_root(self._drive_path_str()) if self.selected_drive else None
        if not root:
            messagebox.showwarning("UUI-Python", "The drive is no longer available.")
            return
        try:
            if IS_WINDOWS:
                os.startfile(str(root))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(root)])
            else:
                threading.Thread(target=_open_url_linux, args=(str(root),), daemon=True).start()
        except Exception as exc:
            messagebox.showwarning("UUI-Python", f"Could not open the drive: {exc}")

    def _eject_drive(self):
        if not self.selected_drive:
            return
        path = self._drive_path_str()
        self.result_eject_btn.configure(state="disabled", text="Ejecting...")
        # No background drive scans while ejecting: a scan reading the drive
        # at that moment is enough for Windows to refuse.
        self._ejecting = True

        def work():
            ok, msg = drives.eject_drive(path)
            self.after(0, lambda: finish(ok, msg))

        def finish(ok, msg):
            self._ejecting = False
            self.result_eject_btn.configure(state="normal", text="Eject")
            (messagebox.showinfo if ok else messagebox.showwarning)("Eject", msg)
            if ok:
                self.refresh_drives()

        threading.Thread(target=work, daemon=True).start()

    # ── Add Multiple: button states ──────────────────────────────────────
    def _update_multi_buttons(self):
        if not hasattr(self, "_multi_summary_lbl"):
            return          # Add Multiple tab not fully built yet
        self._update_queue_status()
        self._refresh_multi_arrows()
        self._refresh_tab_badge()
        queued = sum(1 for it in self._multi_queue if it["state"] == "queued")
        finished = any(it["state"] in ("done", "error", "stopped") for it in self._multi_queue)
        failed = any(it["state"] in ("error", "stopped") for it in self._multi_queue)
        self.multi_retry_btn.configure(
            state="normal" if (failed and not self._multi_processing) else "disabled")
        if self._multi_processing:
            self.multi_add_all_btn.configure(text="Adding...", state="disabled")
            self.multi_stop_btn.configure(state="disabled" if self._cancelling else "normal")
            self.multi_clear_finished_btn.configure(state="disabled")
        else:
            self.multi_add_all_btn.configure(
                text=f"Add {queued} to Drive" if queued else "Add All to Drive",
                state="normal" if queued else "disabled")
            self.multi_stop_btn.configure(state="disabled")
            self.multi_clear_finished_btn.configure(state="normal" if finished else "disabled")

    def _retry_failed_multi(self):
        for item in self._multi_queue:
            if item["state"] in ("error", "stopped"):
                item["state"] = "queued"
                item["stopping"] = False
                item["last_error"] = ""
                item["progress"]["value"] = 0
                item["status_lbl"].configure(text="Queued", fg=C["muted"])
        self._multi_stats = {"ok": 0, "fail": 0}
        self._multi_summary_lbl.configure(text="")
        self._update_multi_buttons()
        self._update_queue_status()

    def _scroll_multi_to(self, item: dict):
        """Keep the file being copied in view when the queue is longer than the window."""
        try:
            self.update_idletasks()
            inner_h = max(1, self._multi_rows_inner.winfo_height())
            canvas_h = self._multi_canvas.winfo_height()
            y, h = item["row"].winfo_y(), item["row"].winfo_height()
            top_frac, bot_frac = self._multi_canvas.yview()
            if y < top_frac * inner_h or y + h > bot_frac * inner_h:
                self._multi_canvas.yview_moveto(max(0.0, (y - 4) / inner_h))
        except Exception:
            ignored()

    def _clear_finished_multi(self):
        for item in list(self._multi_queue):
            if item["state"] in ("done", "error", "stopped"):
                self._drop_partial(item)
                item["row"].destroy()
                self._multi_queue.remove(item)
        self._multi_summary_lbl.configure(text="")
        self._update_multi_empty_hint()

    def _finish_multi_run(self):
        stopped = self._multi_stop
        self._multi_drive = ""
        self._multi_fp = None
        self._multi_processing = False
        self._multi_stop = False
        self._multi_cancel_ev = None
        self._cancelling = False
        ok, fail = self._multi_stats["ok"], self._multi_stats["fail"]
        n_stopped = self._multi_stats.get("stopped", 0)
        left = sum(1 for it in self._multi_queue if it["state"] == "queued")
        parts = []
        if ok:
            parts.append(f"{ok} added")
        if fail:
            parts.append(f"{fail} failed")
        if n_stopped:
            parts.append(f"{n_stopped} stopped")
        text = ", ".join(parts) or "Nothing was added"
        if stopped:
            text = "Stopped - " + text + (f", {left} still queued" if left else "")
        self.progress_lbl.configure(text=text + ".")
        if ok and not fail and not stopped:
            self.progress_bar["value"] = 100
        self._multi_summary_lbl.configure(
            text=("\u2714 " if (ok and not fail and not stopped) else "") + text,
            fg=C["danger"] if fail else C["success"] if ok else C["muted"])
        self._refresh_cancel_btn()
        self._update_multi_buttons()
        self._update_action_buttons()
        self.refresh_drives()
        try:
            if self._view_mode.get() == "manage":
                self.refresh_installed()
            # Same finish card a single add always had (Open drive / Eject / Add another).
            if ok or fail or n_stopped or stopped:
                self._job_label = f"{ok} file(s) added" if ok > 1 else "Added to the drive"
                if fail:
                    self._show_result_banner(1)
                elif ok and not stopped:
                    self._show_result_banner(0)
                else:
                    self._show_result_banner(install.CANCELLED_RC, cancelled=True)
        except Exception:
            ignored()
        if self._close_after_job:
            self.destroy()

    def _browse_multiple_isos(self):
        paths = filedialog.askopenfilenames(
            title="Select ISO/IMG/VHD(x) files",
            filetypes=[("Bootable images", "*.iso *.img *.vhd *.vhdx"), ("All files", "*.*")],
        )
        if paths:
            self._queue_multi_files(paths)

    def _queue_multi_files(self, paths, forced_distro=None, persist_mb=0, collect=None):
        valid_ext = {".iso", ".img", ".vhd", ".vhdx"}
        added, skipped, already_installed = 0, 0, []
        for raw in paths:
            path = Path(raw)
            if not path.is_file() or path.suffix.lower() not in valid_ext:
                skipped += 1
                continue
            if any(item["path"] == str(path) for item in self._multi_queue):
                continue
            # Check "already on the drive" here, before a row ever gets
            # built, rather than queueing a row just to immediately style
            # it as done with its own Remove button - see
            # _show_multi_already_installed_notice().
            distro = forced_distro or distros.match_distro_by_filename(path.name)
            category = distro.get("cat", "Linux-ISOs") if distro else "Linux-ISOs"
            if self._iso_already_on_drive(path.name, category):
                already_installed.append(path.name)
                continue
            self._add_multi_row(path, forced_distro=forced_distro, persist_mb=persist_mb)
            if collect is not None:
                collect.append(self._multi_queue[-1])
            added += 1
        if added and self._multi_empty_lbl.winfo_manager():
            self._multi_empty_lbl.pack_forget()
        if added:
            self._multi_summary_lbl.configure(text="")
        self._update_multi_buttons()
        if added:
            self._kick_multi_queue()
        self._show_multi_already_installed_notice(already_installed)
        if skipped:
            messagebox.showwarning(
                "Some files skipped",
                f"{skipped} selected item(s) weren't .iso/.img/.vhd/.vhdx files "
                "and were skipped.")
        return added

    def _queue_downloads(self, targets, no_source=(), while_busy=False, stay=False):
        """Several distros picked on the Install tab: each becomes a download entry in the
        Add Multiple queue, and the queue starts (the click on Download is the go-ahead) -
        unless older, never-started entries are already waiting, which are left for the
        user to start."""
        # Drop distros that are already on the drive before any row is built or any
        # mirror is contacted (same idea as _queue_multi_files for local files).
        _installed = self._installed_distro_names()
        already_installed = [d["name"] for d in targets if d["name"] in _installed]
        targets = [d for d in targets if d["name"] not in _installed]
        if not targets:
            if while_busy or stay:
                self._show_toast("Already installed on this drive - use Manage Installed "
                                 "to remove it first.", kind="info")
            else:
                self._show_multi_already_installed_notice(already_installed)
                messagebox.showinfo(
                    "Already on the drive",
                    ", ".join(already_installed) + (" is" if len(already_installed) == 1 else " are")
                    + " already installed on this drive.\n\n"
                    "Use Manage Installed to remove it first if you want to download it again.")
            return
        had_waiting = any(it["state"] == "queued" for it in self._multi_queue)
        persist_mb = self._step4_persist_mb()
        if not while_busy and not stay:
            self.switch_view("addmulti")      # build the rows while the tab is on screen
            self.update_idletasks()
        added, dup = 0, []
        try:
            for d in targets:
                key = "download:" + d["name"]
                if any(it["path"] == key and it["state"] in ("queued", "running")
                       for it in self._multi_queue):
                    dup.append(d["name"])
                    continue
                self._add_multi_row(Path(d["name"]), forced_distro=d, persist_mb=persist_mb,
                                    source_entry=distros.ISO_SOURCES[d["name"]])
                added += 1
        except Exception as exc:
            messagebox.showerror("UUI-Python", f"Could not queue the downloads: {exc}")
            return
        if added and self._multi_empty_lbl.winfo_manager():
            self._multi_empty_lbl.pack_forget()
        notes = []
        if dup:
            notes.append(f"{len(dup)} already queued")
        if already_installed:
            notes.append(f"{len(already_installed)} skipped (already installed)")
        if no_source:
            notes.append(f"{len(no_source)} skipped (no automatic download: use Browse...)")
        self._multi_summary_lbl.configure(
            text=(f"{added} download(s) queued" + (" - " + ", ".join(notes) if notes else "")),
            fg=C["muted"])
        self._update_multi_buttons()
        self._show_multi_already_installed_notice(already_installed)
        if added:
            self._kick_multi_queue()
        if while_busy:
            if added and not self._multi_processing:
                self._auto_start_queue = True   # starts when the current add/download finishes
            if added:
                self._show_toast(f"{added} download(s) queued - see the queue line under the progress bar.",
                                 kind="info")
            elif dup:
                self._show_toast("Already queued.", kind="info")
            self._update_queue_status()
            return
        if stay:
            # One distro picked on the Install tab and Download clicked: go, and stay on this
            # tab so another can be picked right away.
            if added:
                self._reset_install_steps()
                if not self._multi_processing and not self._job_running:
                    self._process_multi_queue()
                self._show_toast(
                    "Download started - open Add Multiple to see it or stop it."
                    + (" Files already waiting in the queue start too." if had_waiting else ""),
                    kind="info")
            elif dup:
                self._show_toast("Already queued.", kind="info")
            return
        if added and not had_waiting and not self._multi_processing and not self._job_running:
            self._process_multi_queue()
        elif added and had_waiting:
            self._show_toast("Added to the queue - older files are still waiting, "
                             "click \"Add to Drive\" to run everything.", kind="info")

    def _show_multi_already_installed_notice(self, names: list):
        """Shows/hides the dark-red inline notice for files skipped this
        browse because they're already on the drive. Re-evaluated on every
        call (including with an empty list) so a clean subsequent browse
        clears out a stale notice from an earlier one."""
        if not names:
            if self._multi_notice_lbl.winfo_manager():
                self._multi_notice_lbl.pack_forget()
            return
        if len(names) == 1:
            text = (f'"{names[0]}" is already installed - use Manage '
                     'Installed if you want to remove it.')
        else:
            joined = ", ".join(f'"{n}"' for n in names)
            text = (f'{joined} are already installed - use Manage '
                     'Installed if you want to remove them.')
        self._multi_notice_lbl.configure(text=text)
        if not self._multi_notice_lbl.winfo_manager():
            self._multi_notice_lbl.pack(fill="x", pady=(4, 0))

    def _add_multi_row(self, path: Path, forced_distro=None, persist_mb=0, source_entry=None):
        distro = forced_distro or distros.match_distro_by_filename(path.name)
        category = distro.get("cat", "Linux-ISOs") if distro else "Linux-ISOs"
        is_vhd = path.suffix.lower() in (".vhd", ".vhdx") or category == "Windows-On-VHD"
        # Uses the same stepped-vs-continuous split as the main Step 4
        # slider (_is_debian_family) so the two stay consistent.
        supports_persist = bool(distro) and distro.get("persist", "NULL") != "NULL" and not is_vhd
        stepped = supports_persist and self._is_debian_family(distro)

        item = {
            "path": ("download:" + path.name) if source_entry else str(path),
            "name": path.name, "distro": distro, "source_entry": source_entry,
            "category": category, "is_vhd": is_vhd,
            "persist_var": BooleanVar(value=False),
            "persist_size_var": StringVar(value="16384" if stepped else "4096"),
            "state": "queued",
            "already_installed": False,
            # Not recognised from its name: waits for a distro to be chosen in its
            # row (or for Add, which accepts Linux-ISOs) - see _run_next_multi_item.
            "needs_distro": (not distro) and not source_entry,
            "size": 0,
        }
        if not source_entry:
            try:
                item["size"] = int(path.stat().st_size)
            except OSError:
                ignored()
        if persist_mb and supports_persist:
            item["persist_var"].set(True)
            item["persist_size_var"].set(str(int(persist_mb)))

        row = tk.Frame(self._multi_rows_inner, bg=C["bg"],
                        pady=2, highlightthickness=1, highlightbackground="#d9d9d9")
        row.pack(fill="x", pady=1, padx=2)
        row_bg = row["bg"]

        # Line 1: file name (bold, shortened in the middle when it doesn't fit - the
        # full name is in its tooltip), the move arrows and the x on the right.
        # Line 2: "category - matched distro - size" (or the distro chooser) on the
        # left, persistence options on the right. Line 3: progress and status.
        # Kept to the window's fixed width: nothing on a line is wider than it.
        top = tk.Frame(row, bg=row_bg)
        top.pack(fill="x", padx=8)
        close_btn = tk.Button(top, text="\u2715", command=lambda: self._remove_multi_row(item),
                               bg=row_bg, fg=C["danger"], activebackground=row_bg,
                               activeforeground=C["danger"], disabledforeground=C["muted"],
                               relief="flat", bd=0, highlightthickness=0,
                               font=UF(9, "bold"), cursor="hand2", padx=4, pady=0)
        close_btn.pack(side="right")
        # Move up / down: the queue runs top to bottom, one at a time.
        arrows = tk.Frame(top, bg=row_bg)
        arrows.pack(side="right", padx=(0, 2))
        for glyph, delta, key in (("\u25b2", -1, "up_btn"), ("\u25bc", 1, "down_btn")):
            b = tk.Button(arrows, text=glyph, command=lambda d=delta: self._move_multi_item(item, d),
                          bg=row_bg, fg=C["muted"], activebackground=row_bg,
                          activeforeground=C["primary"], disabledforeground="#cfcfcf",
                          relief="flat", bd=0, highlightthickness=0, font=UF(7),
                          cursor="hand2", padx=2, pady=0)
            b.pack(side="left")
            item[key] = b
        mid = tk.Frame(row, bg=row_bg)
        mid.pack(fill="x", padx=8)
        if supports_persist:
            opts = tk.Frame(mid, bg=row_bg)
            opts.pack(side="right", padx=(6, 0))
            tk.Checkbutton(opts, text="Persistence", variable=item["persist_var"],
                            bg=row_bg, fg=C["text"], activebackground=row_bg,
                            selectcolor=row_bg, font=UF(9), bd=0, pady=0,
                            highlightthickness=0).pack(side="left")
            size_opts = ("8192", "16384", "32768") if stepped else \
                        ("1024", "2048", "4096", "8192", "16384", "32768")
            size_menu = ttk.Combobox(opts, textvariable=item["persist_size_var"],
                                      values=size_opts, width=6, state="readonly", font=UF(9))
            size_menu.pack(side="left", padx=(4, 0))
            tk.Label(opts, text="MB", bg=row_bg, fg=C["muted"], font=UF(9)).pack(
                side="left", padx=(3, 0))
        cat_label = distros.category_label(category)
        match_txt = distro["name"] if distro else "Not recognised"
        if source_entry:
            size_txt = " \u00b7 download"
        else:
            try:
                _sz = path.stat().st_size
                size_txt = f"{_sz / 1024**3:.1f} GB" if _sz >= 1024**3 else f"{_sz / 1024**2:.0f} MB"
                size_txt = f" \u00b7 {size_txt}"
            except OSError:
                size_txt = ""
        name_lbl = tk.Label(top, text=path.name, bg=row_bg, fg=C["text"], font=UF(9, "bold"),
                             anchor="w")
        name_lbl.pack(side="left", fill="x", expand=True)
        item["name_lbl"] = name_lbl
        item["full_name"] = path.name
        item["name_tip"] = _add_tooltip(name_lbl, path.name)
        top.bind("<Configure>", lambda e, it=item: self._fit_multi_name(it), add="+")
        info_lbl = tk.Label(mid, text=f"{cat_label} \u00b7 {match_txt}{size_txt}", bg=row_bg,
                            fg=C["muted"], font=UF(8), anchor="w")
        item["info_lbl"] = info_lbl
        item["size_txt"] = size_txt
        if item["needs_distro"]:
            # Choose the distro here; until then the row waits (amber).
            pick = tk.Frame(mid, bg=row_bg)
            pick.pack(side="left")
            tk.Label(pick, text="Not recognised \u2013 choose:", bg=row_bg, fg=C["warn"],
                     font=UF(8, "bold")).pack(side="left")
            var = StringVar(value="")
            combo = ttk.Combobox(pick, textvariable=var, state="readonly", width=20, font=UF(8),
                                 values=[self.OTHER_DISTRO_CHOICE] + self._all_distro_names)
            combo.pack(side="left", padx=(4, 0))
            combo.bind("<<ComboboxSelected>>",
                       lambda e, it=item, v=var: self._choose_multi_distro(it, v.get()))
            item["pick_frame"] = pick
            row.configure(highlightbackground=C["warn"])
        else:
            info_lbl.pack(side="left", fill="x", expand=True)
        item["top"] = top
        item["close_btn"] = close_btn

        # Line 2: thin progress bar with the status text beside it.
        prog_row = tk.Frame(row, bg=row_bg)
        prog_row.pack(fill="x", padx=8, pady=(1, 0))
        status_lbl = tk.Label(prog_row, text="Queued", bg=row_bg, fg=C["muted"],
                                font=UF(8), anchor="w", justify="left", width=30, wraplength=220)
        status_lbl.pack(side="right", padx=(8, 0))
        prog = ThinProgress(prog_row, height=5)
        prog.pack(side="left", fill="x", expand=True, pady=(3, 0))

        item.update({"row": row, "progress": prog, "status_lbl": status_lbl})
        if item["needs_distro"]:
            status_lbl.configure(text="Waiting for a distro to be chosen", fg=C["warn"])
        self._multi_queue.append(item)
        self._refresh_multi_arrows()

    OTHER_DISTRO_CHOICE = "Other (keep in Linux-ISOs)"

    def _fit_multi_name(self, item: dict):
        """Show a queue row's file name in full, or shortened in the middle
        ("ubuntu-24.04.1-desk...amd64.iso") when it doesn't fit beside the arrows
        and x - so a long ISO name never makes the tab wider than the window."""
        lbl, full = item.get("name_lbl"), item.get("full_name", "")
        top = item.get("top")
        if lbl is None or top is None:
            return
        try:
            avail = top.winfo_width()
            if avail <= 1:
                return
            for w in top.winfo_children():
                if w is not lbl:
                    avail -= w.winfo_reqwidth()
            avail -= 12
            font = tkfont.Font(font=lbl.cget("font"))
            lbl.configure(text=_elide_middle(full, font, max(60, avail)))
            tip = item.get("name_tip")
            if tip is not None and hasattr(tip, "text"):
                tip.text = full
        except Exception:
            ignored()

    def _fit_addmulti(self, e=None):
        """Wrap the Add Multiple tab's text to its real width."""
        try:
            w = self.addmulti_view.winfo_width()
            if w <= 1:
                return
            zone_w = self._multi_browse_zone.winfo_reqwidth()
            for lbl in (self._multi_head.title_lbl, self._multi_head.sub_lbl):
                if lbl is not None:
                    lbl.configure(wraplength=max(160, w - zone_w - 20))
            self._multi_notice_lbl.configure(wraplength=max(200, w - 10))
            used = (self.multi_add_all_btn.winfo_reqwidth()
                    + self.multi_stop_btn.winfo_reqwidth() + 24)
            self._multi_summary_lbl.configure(wraplength=max(120, w - used))
        except Exception:
            ignored()

    def _choose_multi_distro(self, item: dict, name: str):
        """A distro was chosen for a row whose file wasn't recognised."""
        if item.get("state") != "queued":
            return
        d = None if name == self.OTHER_DISTRO_CHOICE else distros.distro_by_name(name)
        category = d.get("cat", "Linux-ISOs") if d else "Linux-ISOs"
        if self._iso_already_on_drive(item["name"], category):
            messagebox.showinfo("UUI-Python",
                                f"{item['name']} is already on the drive in "
                                f"{distros.category_label(category)}.")
            return
        item["distro"], item["category"] = d, category
        item["is_vhd"] = item["is_vhd"] or category == "Windows-On-VHD"
        item["needs_distro"] = False
        try:
            item["pick_frame"].destroy()
        except Exception:
            ignored()
        item["info_lbl"].configure(
            text=f"{distros.category_label(category)} \u00b7 "
                 f"{d['name'] if d else 'Other'}{item.get('size_txt', '')}")
        item["info_lbl"].pack(side="left", fill="x", expand=True)
        item["row"].configure(highlightbackground="#d9d9d9")
        item["status_lbl"].configure(text="Queued", fg=C["muted"])
        self._update_multi_buttons()
        self._kick_multi_queue()

    def _move_multi_item(self, item: dict, delta: int):
        """Move a waiting row up or down; the queue runs top to bottom."""
        q = self._multi_queue
        if item.get("state") != "queued" or item not in q:
            return
        i = q.index(item)
        j = i + delta
        if not (0 <= j < len(q)) or q[j].get("state") != "queued":
            return
        q[i], q[j] = q[j], q[i]
        for it in q:
            it["row"].pack_forget()
        for it in q:
            it["row"].pack(fill="x", pady=1, padx=2)
        self._refresh_multi_arrows()

    def _refresh_multi_arrows(self):
        q = getattr(self, "_multi_queue", [])
        for i, it in enumerate(q):
            if "up_btn" not in it:
                continue
            waiting = it.get("state") == "queued"
            up_ok = waiting and i > 0 and q[i - 1].get("state") == "queued"
            down_ok = waiting and i + 1 < len(q) and q[i + 1].get("state") == "queued"
            try:
                it["up_btn"].configure(state="normal" if up_ok else "disabled")
                it["down_btn"].configure(state="normal" if down_ok else "disabled")
            except Exception:
                ignored()

    def _iso_already_on_drive(self, name: str, category: str) -> bool:
        """Whether a file with this name/category already exists on the
        currently selected drive - the exact same path run_install()/
        _finalize_install_entry() check, so this matches what would
        otherwise make a fresh "Add All to Drive" pass on this item fail
        with "already on the drive" instead. Called from
        _queue_multi_files() before a row is ever built for the file - see
        _show_multi_already_installed_notice()."""
        drive_path_str = self._drive_path_str()
        if not drive_path_str:
            return False
        drive_root = drives.drive_root(drive_path_str)
        if not drive_root:
            return False
        dest = drives.uui_root(Path(drive_root)) / category / name
        return dest.is_file()

    def _installed_distro_names(self) -> set:
        """Names of the distros that already have a file on the selected drive.

        Used to catch "already installed" BEFORE a download is queued: the exact
        filename isn't known until the mirror URL is resolved, so this matches by
        distro (same filename-pattern matching the Browse/Add Multiple flows use)
        instead of by path. A convenience pre-check only - run_download_iso() still
        guards the real destination when the job actually starts."""
        drive_path_str = self._drive_path_str()
        if not drive_path_str:
            return set()
        try:
            drive_root = drives.drive_root(drive_path_str)
            if not drive_root:
                return set()
            names = set()
            for line in install.scan_installed(Path(drive_root)):
                fname = line.replace("/", "\\").rsplit("\\", 1)[-1]
                d = distros.match_distro_by_filename(fname)
                if d:
                    names.add(d["name"])
            return names
        except Exception:
            return set()

    @staticmethod
    def _drop_partial(item: dict):
        """A download row that is removed takes its kept .part file with it."""
        part = item.get("part_path")
        if part and item.get("state") != "done":
            install.delete_partial(part)

    def _remove_multi_row(self, item: dict):
        if item.get("state") in ("running", "removing"):
            return  # don't yank a row out from under an in-progress copy/remove
        self._drop_partial(item)
        item["row"].destroy()
        self._multi_queue.remove(item)
        self._update_multi_empty_hint()

    def _clear_multi_queue(self):
        if any(item.get("state") in ("running", "removing") for item in self._multi_queue):
            messagebox.showwarning("Busy", "Wait for the current copy/remove to finish first.")
            return
        for item in list(self._multi_queue):
            self._drop_partial(item)
            item["row"].destroy()
        self._multi_queue.clear()
        self._multi_processing = False
        self._update_multi_empty_hint()

    def _update_multi_empty_hint(self):
        self._update_multi_buttons()
        if not self._multi_queue and not self._multi_empty_lbl.winfo_manager():
            self._multi_empty_lbl.pack(fill="x", padx=S(10), pady=S(10))

    def _start_queue_clicked(self):
        """The Add button: files still waiting for a distro go in as Linux-ISOs
        (after asking), then the queue starts."""
        waiting = [it for it in self._multi_queue
                   if it["state"] == "queued" and it.get("needs_distro")]
        if waiting:
            names = "\n".join(f"  \u2022 {it['name']}" for it in waiting[:6])
            more = f"\n  ... and {len(waiting) - 6} more" if len(waiting) > 6 else ""
            if not messagebox.askyesno(
                    "Add Multiple",
                    f"{len(waiting)} file(s) weren't recognised:\n{names}{more}\n\n"
                    "Add them to the Linux-ISOs folder? (Choose No to pick a distro "
                    "for each in its row first.)"):
                return
            for it in waiting:
                self._choose_multi_distro(it, self.OTHER_DISTRO_CHOICE)
        self._process_multi_queue()

    def _queue_space_check(self) -> bool:
        """Before the queue starts: do the waiting files fit on the drive? Asks
        before starting when they don't (each file is still checked when it runs)."""
        try:
            root = drives.drive_root(self._drive_path_str())
            if not root:
                return True
            free = shutil.disk_usage(str(root)).free
        except Exception:
            return True
        need, n_files, n_dl = 0, 0, 0
        for it in self._multi_queue:
            if it["state"] != "queued" or it.get("needs_distro"):
                continue
            if it.get("source_entry"):
                n_dl += 1
                continue
            n_files += 1
            need += int(it.get("size") or 0) + 16 * 1024 * 1024
            try:
                if it["persist_var"].get():
                    need += int(it["persist_size_var"].get()) * 1024 * 1024
            except Exception:
                ignored()
        if not n_files or need <= free:
            return True
        dl = f" (plus {n_dl} download(s) whose size isn't known yet)" if n_dl else ""
        return messagebox.askyesno(
            "Not enough space for everything",
            f"The {n_files} queued file(s) need about {need / 1024**3:.1f} GB{dl}, but the "
            f"drive has {free / 1024**3:.1f} GB free.\n\nThe files that don't fit will "
            "fail. Start anyway?", icon="warning")

    def _process_multi_queue(self):
        if not self.selected_drive:
            messagebox.showwarning("No drive", "Please select a drive first.")
            return
        if self._multi_processing:
            # Already running - newly-queued items get picked up
            # automatically, see _run_next_multi_item().
            return
        if self._job_running:
            # A single add/download is still going. Starting the queue now
            # would put two jobs on one drive and - the visible part - have
            # two pollers fighting over the one progress bar/label, which
            # then flickers between them. Run the queue when that job ends
            # instead (_maybe_start_queue), as files queued meanwhile do.
            if self._job_accepts_queue:
                self._auto_start_queue = True
                self._show_toast("The current add/download is still running - the queue "
                                 "starts automatically when it finishes.", kind="info")
            else:
                messagebox.showinfo("Add Multiple",
                                    "Another job is running. Try again when it has finished.")
            return
        if not any(it["state"] == "queued" for it in self._multi_queue):
            messagebox.showinfo("Add Multiple", "Nothing queued to add.")
            return
        if not self._queue_space_check():
            return
        # Queued items attach to the drive selected when the run starts, and
        # each one checks it is still that drive before it writes.
        fp = self._fp_for_pick()
        if not self._require_fingerprint({"fingerprint": fp}):
            return
        self._multi_processing = True
        # Every item of this run goes to the drive the run started on, whatever is
        # selected later (the picker is locked meanwhile; this is the second lock).
        self._multi_drive = self._drive_path_str()
        self._multi_fp = fp
        self._hide_result_banner()      # its Eject button must not sit there during a copy
        self._multi_stop = False
        self._cancelling = False
        self._multi_stats = {"ok": 0, "fail": 0}
        self._multi_copy_bytes = 0        # local files copied this run, and how long that took -
        self._multi_copy_secs = 0.0       # the queue line's "time left" estimate (_queue_eta_text)
        self._job_started = time.monotonic()
        self._job_kind = "add"
        # One cancel event for the whole run, shared by every item running
        # at once - Stop/Cancel sets it and they all wind down together.
        self._multi_cancel_ev = threading.Event()
        self._multi_summary_lbl.configure(text="")
        self._refresh_cancel_btn()
        self._update_multi_buttons()
        self._update_action_buttons()   # lock Add ISO / Wipe / Download for the whole queue run
        self._run_next_multi_item()

    def _run_next_multi_item(self):
        """Runs the queue one item at a time, in the order shown: starts the next
        queued item when nothing is running, and finishes the run once nothing is
        running and nothing more will start. Called when a run begins, whenever an
        item ends, and when files are queued during a run - safe to call repeatedly.
        A file whose distro wasn't recognised waits until one is chosen for it (or
        until Add is pressed, which accepts Linux-ISOs).

        Pulls the next item straight from self._multi_queue each time, so files
        queued (or moved up) while a batch is running are picked up in order."""
        if not self._multi_processing:
            return          # run already finished (a late callback from the last item)
        running = any(it["state"] == "running" for it in self._multi_queue)
        if not running and not self._multi_stop:
            item = next((it for it in self._multi_queue
                         if it["state"] == "queued" and not it.get("needs_distro")), None)
            if item is not None:
                self._start_multi_item(item)
                running = True
        if not running:
            self._finish_multi_run()

    def _start_multi_item(self, item: dict):
        item["t0"] = time.monotonic()
        item["state"] = "running"
        self._refresh_tab_badge()
        item["stopping"] = False
        item["cancel_ev"] = threading.Event()        # this file only; _request_cancel sets them all
        self._update_queue_status()
        item["close_btn"].configure(text="Stop", state="normal",
                                     command=lambda it=item: self._stop_multi_item(it))
        item["status_lbl"].configure(text="Starting...", fg=C["muted"])
        self._log(f"--- {item['name']} ---")
        self._scroll_multi_to(item)

        distro = item["distro"]
        body = {
            "drive": getattr(self, "_multi_drive", "") or self._drive_path_str(),
            "fingerprint": getattr(self, "_multi_fp", None),
            "isoName": item["name"],
            "category": item["category"],
            "distroName": distro["name"] if distro else Path(item["name"]).stem,
            "isoPath": item["path"],
            "persistMb": int(item["persist_size_var"].get())
                         if item["persist_var"].get() else 0,
            "forceReplace": False,
        }
        if item.get("source_entry"):
            body.pop("isoName", None)          # the real file name is found while downloading
            body.pop("isoPath", None)
            body["sourceEntry"] = item["source_entry"]
        item["body"] = body
        body["cancelEvent"] = item["cancel_ev"]

        job_q: "queue.Queue" = queue.Queue()

        def worker():
            try:
                if body.get("sourceEntry"):
                    install.run_download_iso(body, job_q)
                else:
                    install.run_install(body, job_q)
            except Exception as exc:
                job_q.put({"type": "error", "text": f"Unexpected error: {exc}"})
                job_q.put({"type": "done", "rc": 1})

        threading.Thread(target=worker, daemon=True).start()
        self._poll_multi_item(item, job_q)

    def _stop_multi_item(self, item: dict):
        """Stop just this file (its row's Stop button). The engine removes its partial
        file; the other files keep going. The row ends as 'Stopped' and is not restarted
        by the queue - Retry Failed (or removing the row) is the way on from there."""
        if item.get("state") != "running" or item.get("stopping"):
            return
        item["stopping"] = True
        ev = item.get("cancel_ev")
        if ev is not None:
            ev.set()
        item["close_btn"].configure(state="disabled")
        item["status_lbl"].configure(
            text=("Stopping - keeping the partial download..." if item.get("source_entry")
                  else "Stopping - removing the partial file..."), fg=C["muted"])

    def _update_multi_overall_progress(self, item: dict, pct: int, label):
        """The shared bar and the line under it follow the running file (the queue
        runs one file at a time), with its speed and time remaining."""
        if self._cancelling or self._job_running:
            return
        # The bar and line follow the running file, with its speed and time remaining;
        # the queue line below gets the whole queue's time left (once a second).
        now = time.monotonic()
        if now - getattr(self, "_queue_line_t", 0.0) >= 1.0:
            self._queue_line_t = now
            self._update_queue_status()
        self.progress_bar["value"] = pct
        self.progress_lbl.configure(
            text=f"{item['name']}: " + self._progress_text(pct, label))

    def _poll_multi_item(self, item: dict, job_q: "queue.Queue"):
        try:
            while True:
                msg = job_q.get_nowait()
                t = msg.get("type")
                _real = (item.get("body") or {}).get("isoName")
                if item.get("source_entry") and _real and not item.get("resolved"):
                    item["resolved"] = True
                    if item.get("name_lbl"):
                        item["full_name"] = _real
                        self._fit_multi_name(item)
                # Everything the engine says goes to the details pane too (before this,
                # Add Multiple only handled progress/error/done, so "Show details" stayed
                # empty). _log() opens the pane by itself on a warning or error.
                if t in ("log", "success", "warn", "error"):
                    self._log(msg.get("text", ""), "" if t == "log" else t)
                if t == "partial":
                    item["part_path"] = msg.get("path") or ""
                if t == "progress":
                    pct = max(0, min(100, msg.get("pct", 0)))
                    item["pct"] = pct
                    item["progress"]["value"] = pct
                    item["status_lbl"].configure(text=msg.get("label", f"{pct}%"), fg=C["muted"])
                    self._update_multi_overall_progress(item, pct, msg.get("label"))
                elif t == "error":
                    item["last_error"] = msg.get("text", "").strip()
                    item["status_lbl"].configure(text=msg.get("text", "Error"), fg=C["danger"])
                elif t == "done":
                    rc = msg.get("rc", 1)
                    ok = rc == 0
                    cancelled = rc == install.CANCELLED_RC
                    stopped_one = bool(cancelled and item.get("stopping"))
                    item["state"] = ("done" if ok else "stopped" if stopped_one
                                     else "queued" if cancelled else "error")
                    item["stopping"] = False
                    self._refresh_tab_badge()
                    item["pct"] = 0
                    if ok:
                        item["progress"]["value"] = 100
                        item["already_installed"] = True
                        self._multi_stats["ok"] += 1
                        if not item.get("source_entry") and item.get("size") and item.get("t0"):
                            self._multi_copy_bytes += int(item["size"])
                            self._multi_copy_secs += max(0.0, time.monotonic() - item["t0"])
                    elif stopped_one:
                        self._multi_stats["stopped"] = self._multi_stats.get("stopped", 0) + 1
                    elif not cancelled:
                        self._multi_stats["fail"] += 1
                    fail_text = item.get("last_error") or "Failed (no error message reported)"
                    resumable = bool(item.get("source_entry") and item.get("part_path"))
                    if cancelled:
                        item["progress"]["value"] = 0
                        item["status_lbl"].configure(
                            text=(("Stopped - Retry continues the download" if resumable
                                   else "Stopped") if stopped_one
                                  else "Cancelled - still queued"), fg=C["muted"])
                    else:
                        if not ok and resumable:
                            fail_text += " - Retry continues the download"
                        item["status_lbl"].configure(
                            text="Done" if ok else fail_text,
                            fg=C["success"] if ok else C["danger"])
                    item["close_btn"].configure(
                        text="\u2715", state="normal",
                        command=lambda it=item: self._remove_multi_row(it))
                    self._update_queue_status()
                    # _run_next_multi_item() re-reads self._multi_queue itself
                    # now, rather than being handed a fixed "rest" list - see
                    # its docstring.
                    self.after(300, self._run_next_multi_item)
                    return
        except queue.Empty:
            pass
        self.after(100, lambda: self._poll_multi_item(item, job_q))

    # ── OS Image tab (Linux): PendriveLinux OS -> partition after Ventoy's ──
    def _build_osimage_view(self):
        self.osimage_view = tk.Frame(self.body, bg=C["bg"])
        v = self.osimage_view
        P = C["panel"]

        def lbl(parent, text, muted=False, pady=(0, 0), size=9):
            w = tk.Label(parent, text=text, bg=parent.cget("bg"),
                         fg=C["muted"] if muted else C["text"], font=UF(size),
                         justify="left", anchor="w", wraplength=530)
            w.pack(fill="x", pady=pady)
            return w

        # Kept short on purpose. The details that are
        # only needed sometimes (Windows admin note, what auto-start does) are tooltips.
        _heading(v, "OS IMAGE", "PendriveLinux OS on this drive",
                 "Copies the PendriveLinux system from a disk image (.img, .img.zst, "
                 ".img.xz or .img.gz) into its own partition after the UUI partitions "
                 "and adds it to the UUI menu. Reserve free space when preparing the "
                 "drive.", size=11, wrap=560).pack(anchor="w", pady=(0, 6))

        # Card 1: what is on the drive now + the one action, side by side.
        c1, ci = _card(v, padx=14, pady=(8, 10))
        c1.pack(fill="x")
        row = tk.Frame(ci, bg=P)
        row.pack(fill="x")
        self.osimage_btn = _primary_button(row, "Install OS Image...", self.on_install_os_image,
                                           size="md")
        self.osimage_btn.pack(side="right", anchor="n", padx=(12, 0))
        self.osimage_status_lbl = tk.Label(row, text="", bg=P, fg=C["text"], font=UF(10),
                                           justify="left", anchor="w", wraplength=380)
        self.osimage_status_lbl.pack(side="left", fill="x", expand=True)
        _add_tooltip(self.osimage_btn,
                     "Pick the PendriveLinux OS image. Its system is copied to a new "
                     "partition after the UUI partitions (or replaces the one from an earlier "
                     "install) - your UUI partitions and ISOs are not touched.")
        # Windows only; shown/hidden by _refresh_osimage_view().
        self.osimage_win_lbl = lbl(
            ci,
            "Run UUI-Py as Administrator. The system is written as raw data and checked "
            "afterwards, so it takes several minutes.", muted=True, pady=(4, 0))

        # Card 2: boot behavior - one row of choices, then Apply.
        c2, cj = _card(v, padx=14, pady=(8, 10))
        c2.pack(fill="x", pady=(8, 0))
        _heading(cj, "BOOT BEHAVIOR", "When this drive boots", bg=P, size=10).pack(anchor="w")
        self.osimage_boot_var = StringVar(value=osimage.BOOT_MENU)
        self.osimage_timeout_var = IntVar(value=osimage.DEFAULT_BOOT_TIMEOUT)
        opts = tk.Frame(cj, bg=P)
        opts.pack(fill="x", pady=(4, 0))
        self.osimage_menu_rb = tk.Radiobutton(
            opts, text="Show the UUI menu", variable=self.osimage_boot_var,
            value=osimage.BOOT_MENU, bg=P, fg=C["text"], selectcolor=C["bg"],
            activebackground=P, font=UF(9), anchor="w", bd=0, highlightthickness=0)
        self.osimage_menu_rb.pack(side="left")
        self.osimage_os_rb = tk.Radiobutton(
            opts, text="Start the OS automatically after", variable=self.osimage_boot_var,
            value=osimage.BOOT_OS, bg=P, fg=C["text"], selectcolor=C["bg"],
            activebackground=P, font=UF(9), anchor="w", bd=0, highlightthickness=0)
        self.osimage_os_rb.pack(side="left", padx=(16, 0))
        self.osimage_timeout_sp = tk.Spinbox(
            opts, from_=1, to=60, width=3, textvariable=self.osimage_timeout_var, font=UF(9))
        self.osimage_timeout_sp.pack(side="left", padx=(2, 4))
        tk.Label(opts, text="seconds", bg=P, fg=C["text"], font=UF(9)).pack(side="left")
        self.osimage_apply_btn = _win_button(opts, "Apply", self.on_apply_boot_default)
        self.osimage_apply_btn.pack(side="right")
        _add_tooltip(self.osimage_os_rb,
                     "With auto-start on, the drive counts down at boot and starts the OS. "
                     "Press any key during the countdown to stop it and pick something else "
                     "from the normal UUI menu - the OS is listed there too (and in the "
                     "F6 menu).")

    def _refresh_osimage_view(self):
        d = self.selected_drive
        path = (d.get("path") or "") if d else ""
        have_path = bool(path) and os.path.isdir(path)
        info = osimage.read_appnd(path) if have_path else None
        bd = osimage.get_boot_default(path) if have_path else None

        if not d:
            text = "Select a drive in Step 1."
        elif info is not None and bd and bd["entry"]:
            text = (f"Installed: {info.get('title') or bd['entry']}"
                    f" (from {info.get('image', '?')}, {info.get('installed', '')}).")
        elif info is not None:
            text = "An APPND marker is on this drive, but no OS menu entry was found."
        else:
            text = "No OS image installed on this drive yet."
        installed = info is not None and bool(bd and bd["entry"])
        self.osimage_status_lbl.configure(
            text=text, fg=C["success_dark"] if installed else C["text"],
            font=UF(10, "bold" if installed else "normal"))

        can_install = (bool(d) and d.get("protected") != "running"
                       and not (self._job_running or getattr(self, "_multi_processing", False)))
        self.osimage_btn.configure(state="normal" if can_install else "disabled")
        if IS_WINDOWS:
            if self.osimage_win_lbl.winfo_manager() != "pack":
                self.osimage_win_lbl.pack(fill="x", pady=(4, 0))
        elif self.osimage_win_lbl.winfo_manager() == "pack":
            self.osimage_win_lbl.pack_forget()

        can_set = bool(bd and bd["can_set"])
        st = "normal" if can_set else "disabled"
        for w in (self.osimage_menu_rb, self.osimage_os_rb, self.osimage_timeout_sp,
                  self.osimage_apply_btn):
            w.configure(state=st)
        if bd:
            self.osimage_boot_var.set(bd["mode"])
            self.osimage_timeout_var.set(bd["timeout"])

    def _refuse_if_protected(self, action: str, running_only: bool = False) -> bool:
        """True (after telling the user why) if `action` must not run on the
        selected drive. running_only=True only refuses the drive the system
        is running from; otherwise a drive holding an installed OS image
        (APPND marker) is refused too."""
        d = self.selected_drive or {}
        prot = d.get("protected")
        if not prot or (running_only and prot != "running"):
            return False
        if prot == "running":
            msg = (f"{action} is blocked: this is the drive the system is running from.")
        elif d.get("lock_only"):
            name = d.get("protected_by") or protect.LOCK_MARKER_NAME
            msg = (f"{action} is blocked: this drive has a {name} file in its main partition, "
                   "which protects it from being erased.\n\n"
                   "Adding and removing ISOs and updating the bootloader still work. Delete "
                   f"the {name} file if you really want to erase the drive.")
        else:
            msg = (f"{action} is blocked: this drive holds an installed OS image "
                   f"(it has a {d.get('protected_by') or 'APPND'} file in its main partition).\n\n"
                   "Adding and removing ISOs still works. Delete that file if you really "
                   "want to erase the drive.")
        messagebox.showwarning("UUI-Python", msg)
        return True

    def on_install_os_image(self):
        d = self.selected_drive
        if not d:
            messagebox.showwarning("UUI-Python", "Please select a USB drive first (Step 1).")
            return
        if d.get("protected") == "running":
            messagebox.showwarning("UUI-Python",
                                   "This is the drive the system is running from - it can't be changed here.")
            return
        if IS_WINDOWS:
            if not drives.is_elevated():
                messagebox.showwarning(
                    "UUI-Python",
                    "Installing the OS image needs Administrator rights - close UUI-Py and start it with "
                    "right-click > Run as administrator.")
                return
            device = self._selected_disk_identifier()
            if not isinstance(device, int):
                messagebox.showwarning("UUI-Python", "Could not tell which physical disk this drive is. "
                                       "Refresh the drive list and try again.")
                return
        else:
            device = d.get("device") or ""
        path = d.get("path") or ""
        if IS_WINDOWS and path:
            path = path.rstrip("\\/") + "\\"        # "E:" alone would mean E:'s current directory
        if (not IS_WINDOWS and not str(device).startswith("/dev/")) or not d.get("has_ventoy"):
            messagebox.showwarning("UUI-Python", "Prepare this drive with UUI first.")
            return
        if not (path and os.path.isdir(path)):
            messagebox.showwarning(
                "UUI-Python",
                "The drive's main partition isn't mounted - open the drive in your file manager "
                "(or re-select it) and try again.")
            return
        info = osimage.inspect_drive(device)
        if not info["vtoyefi"]:
            messagebox.showwarning("UUI-Python", "This drive has no UUI (VTOYEFI) partition - prepare it first.")
            return

        after = info["after"]
        replace_part = ""
        if after:
            target = next((p for p in after if p["label"] == osimage.OSIMG_DEFAULT_LABEL), None)
            if target is None:
                if len(after) != 1:
                    listing = "\n".join(f"  {p['node']}  {p['label'] or '(no label)'}  {p['fstype']}"
                                        for p in after)
                    messagebox.showwarning(
                        "UUI-Python",
                        "There is more than one partition after the UUI partitions and none is labeled "
                        f"{osimage.OSIMG_DEFAULT_LABEL}:\n\n{listing}\n\n"
                        "Remove the ones you don't need (for example with GParted) and try again.")
                    return
                target = after[0]
            size_gb = target["size"] / (1024 ** 3)
            if not messagebox.askyesno(
                    "UUI-Python",
                    f"{target['node']} ({target['label'] or 'no label'}, {target['fstype'] or '?'}, "
                    f"{size_gb:.1f} GB) already exists after the UUI partitions.\n\n"
                    "It will be ERASED and replaced with the new OS image. Continue?",
                    icon="warning"):
                return
            replace_part = target["node"]

        image = filedialog.askopenfilename(
            title="Select the PendriveLinux OS image",
            filetypes=[("PendriveLinux OS image", osimage.IMAGE_PATTERNS), ("All files", "*.*")])
        if not image:
            return
        if not replace_part and not messagebox.askyesno(
                "UUI-Python",
                f"Install {os.path.basename(image)} onto {device}?\n\n"
                "A new partition is created in the free space after the UUI partitions "
                "(your UUI partitions and ISOs are not touched) and the OS is copied into it. "
                "This can take several minutes."):
            return
        body = {"device": device, "data_path": path, "image": image,
                "label": osimage.OSIMG_DEFAULT_LABEL, "replace_part": replace_part}
        if IS_WINDOWS:
            body["disk_num"] = device
            warning = ("THE EXISTING PARTITION AFTER VENTOY'S WILL BE ERASED AND REPLACED." if replace_part
                       else "A new partition is created in the free space after the UUI partitions. "
                            "Your UUI partitions and ISOs are not touched.")
            confirmed, dn, serial = self._confirm_exact_drive_windows_by_letter(
                path.rstrip("\\/"), d.get("disk_num"),
                "install the PendriveLinux OS image after the UUI partitions",
                extra_lines=[f"Image: {os.path.basename(image)}"],
                data_loss_warning=warning)
            if not confirmed:
                return
            body["expectedSerial"] = serial
            if isinstance(dn, int):
                body["disk_num"] = dn
        body["fingerprint"] = (self._fp_for_letter(path) if IS_WINDOWS else self._fp_for_drive(d))
        if not self._require_fingerprint(body):
            return
        self._run_job(lambda q: osimage.run_osimage_install(body, q), kind="osimage",
                      on_done=lambda rc: self._after_osimage_install(rc))

    def _after_osimage_install(self, rc: int):
        self.refresh_drives(preserve_selection=True)
        self._refresh_osimage_view()

    def on_apply_boot_default(self):
        d = self.selected_drive
        path = (d.get("path") or "") if d else ""
        if not (path and os.path.isdir(path)):
            messagebox.showwarning("UUI-Python", "The drive's main partition isn't mounted.")
            return
        try:
            timeout = int(self.osimage_timeout_var.get())
        except Exception:
            timeout = osimage.DEFAULT_BOOT_TIMEOUT
        body = {"data_path": path, "mode": self.osimage_boot_var.get(), "timeout": timeout,
                "fingerprint": self._fp_for_pick(d)}
        if not self._require_fingerprint(body):
            return
        self._run_job(lambda q: osimage.run_set_boot_default(body, q),
                      on_done=lambda rc: self._refresh_osimage_view())

    def _build_about_view(self):
        self.about_view = tk.Frame(self.body, bg=C["bg"])
        P = C["panel"]

        _heading(self.about_view, "ABOUT", f"Universal USB Installer (UUI)  v{VERSION}",
                 "UUI can be used to create multiboot USB drives. "
                 "Pick a drive, pick a distro (with homepage and download links), "
                 "browse to its ISO, and optionally set a persistence size to "
                 "save changes across reboots.",
                 size=13, wrap=560).pack(anchor="w", pady=(0, 10))

        # Card: when elevated rights are needed.
        perm_card, pc = _card(self.about_view, padx=16, pady=(10, 12))
        perm_card.pack(fill="x")
        tk.Label(pc, text="Running as Administrator / root is required for:", bg=P,
                 fg=C["text"], font=UF(9, "bold"), anchor="w").pack(fill="x")
        if IS_WINDOWS:
            admin_steps = (
                "\u2022 Preparing (installing/updating) the boot files on the drive",
                "\u2022 Installing distros and creating persistence files",
                "\u2022 Wiping/formatting a drive",
            )
            how = ("Right-click uui_py.exe \u2192 Run as administrator, "
                   "or restart the app when prompted.")
        else:
            admin_steps = (
                "\u2022 Mounting drives and creating persistence files",
                "\u2022 Wiping/formatting a drive",
                "\u2022 Preparing the boot files",
            )
            how = ("UUI asks for your password once when it starts (pkexec, or sudo "
                   "if it's already unlocked) and runs as root from then on.")
        for step in admin_steps:
            tk.Label(pc, text=step, bg=P, fg=C["muted"],
                     font=UF(9), justify="left", anchor="w",
                     wraplength=520).pack(fill="x", pady=(2, 0))
        tk.Label(pc, text=how, bg=P, fg=C["text"],
                 font=UF(9, "italic"), justify="left", anchor="w",
                 wraplength=520).pack(fill="x", pady=(6, 0))

        self.tooltips_enabled_var = BooleanVar(value=TOOLTIPS_ENABLED)
        tk.Checkbutton(
            self.about_view, text="Enable tooltips",
            variable=self.tooltips_enabled_var,
            command=lambda: _set_tooltips_enabled(self.tooltips_enabled_var.get()),
            bg=C["bg"], fg=C["text"], selectcolor=C["bg"],
            activebackground=C["bg"], font=UF(9), anchor="w", bd=0,
            highlightthickness=0,
        ).pack(anchor="w", pady=(12, 0))

        # Version / update check (same as YUMI's About tab).
        ver_row = tk.Frame(self.about_view, bg=C["bg"])
        ver_row.pack(fill="x", pady=(12, 0))
        tk.Label(ver_row, text=f"Version {VERSION}", bg=C["bg"], fg=C["muted"],
                 font=UF(9)).pack(side="left")
        self._update_check_btn = _win_button(ver_row, "Check for Updates",
                                             lambda: self.check_for_updates(manual=True))
        self._update_check_btn.pack(side="left", padx=(10, 0))
        _add_tooltip(self._update_check_btn, "See whether a newer UUI Py is available.")
        self._check_updates_var = BooleanVar(
            value=bool(_load_persisted_settings().get("check_updates_at_startup", True)))
        tk.Checkbutton(
            self.about_view, text="Check for a new version when UUI starts",
            variable=self._check_updates_var,
            command=lambda: self._save_setting(
                check_updates_at_startup=bool(self._check_updates_var.get())),
            bg=C["bg"], fg=C["text"], selectcolor=C["bg"],
            activebackground=C["bg"], font=UF(9), anchor="w", bd=0,
            highlightthickness=0,
        ).pack(anchor="w", pady=(6, 0))

        _heading(self.about_view, "LINKS", "", bg=C["bg"]).pack(anchor="w", pady=(12, 4))
        for text, url in [
            ("Project Page", "https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/"),
            ("Recommended Flash Drives", "https://pendrivelinux.com/fastest-usb-flash-drives/"),
            # Placeholder - no real donate/support page yet. url="" is
            # deliberate: _open_url() no-ops on a falsy url (see its
            # definition above), so this renders as a normal link-styled
            # row but silently does nothing when clicked until a real
            # URL is filled in here.
            #("Support / Donate", ""),
        ]:
            row = tk.Frame(self.about_view, bg=C["bg"])
            row.pack(fill="x", pady=(0, 2))
            link = tk.Label(row, text=text, bg=C["bg"], fg=C["accent"],
                             font=UF(9, "underline"), cursor="hand2")
            link.pack(side="left")
            link.bind("<Button-1>", lambda e, u=url: _open_url(u))

        # Licenses: the full license text, viewable in-app (same idea as
        # the "Licenses:" row on YUMI's About tab). THIRD_PARTY_NOTICES.txt
        # is listed too if a build ships one; each button only appears when
        # its file is actually bundled, so a missing file never leaves a
        # dead button.
        lic_row = tk.Frame(self.about_view, bg=C["bg"])
        lic_row.pack(fill="x", pady=(12, 0))
        tk.Label(lic_row, text="Licenses:", bg=C["bg"], fg=C["muted"],
                 font=UF(9)).pack(side="left")
        for _label, _fname in (("UUI license", "UUI-Copying.txt"),
                               ("Third-party notices", "THIRD_PARTY_NOTICES.txt")):
            if (drives.BASE_DIR / _fname).is_file():
                _win_button(
                    lic_row, _label,
                    lambda n=_fname: self._show_text_file(drives.BASE_DIR / n, n),
                ).pack(side="left", padx=(10, 0))

    # ── Update check ─────────────────────────────────────────────────────
    @staticmethod
    def _save_setting(**updates):
        data = _load_persisted_settings()
        data.update(updates)
        _save_persisted_settings(data)

    def check_for_updates(self, manual: bool = False):
        """Ask the site for the latest UUI Py version.
        manual=True (Check for Updates): always reports - up to date, newer
        version, or that the check failed. manual=False (startup): says
        nothing unless a newer version is out, and asks once per version."""
        if manual and getattr(self, "_update_check_btn", None) is not None:
            try:
                self._update_check_btn.configure(state="disabled", text="Checking\u2026")
            except Exception:
                ignored()

        def worker():
            latest = _fetch_latest_version()
            try:
                self.after(0, lambda: self._on_update_check_result(latest, manual))
            except Exception:
                ignored()          # window closed meanwhile

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_check_result(self, latest: str, manual: bool):
        if manual and getattr(self, "_update_check_btn", None) is not None:
            try:
                self._update_check_btn.configure(state="normal", text="Check for Updates")
            except Exception:
                ignored()
        if not latest:
            if manual:
                messagebox.showwarning(
                    "Update check failed",
                    "Could not check for the latest version.\n\n"
                    "Please check your internet connection and try again.")
            return
        if _parse_version(latest) <= _parse_version(VERSION):
            if manual:
                messagebox.showinfo(
                    "Up to date",
                    f"You're using the most recent version of UUI Py ({VERSION}).")
            return
        if not manual:
            # Startup: once per new version, and never on top of a running job
            # (then it asks on a later start instead).
            if _load_persisted_settings().get("update_prompted_version") == latest:
                return
            if self._job_running or getattr(self, "_multi_processing", False):
                return
            self._save_setting(update_prompted_version=latest)
        go = messagebox.askyesno(
            "Update available",
            f"You're using UUI Py {VERSION}.\n\n"
            f"UUI Py {latest} is available.\n\n"
            "Open the download page now?"
            + ("" if manual else "\n\n(You won't be asked again about this version. "
                                 "Check for Updates in the About tab always works.)"))
        if go:
            _open_url(UPDATE_DOWNLOAD_URL)

    def _show_text_file(self, path, title):
        """Read-only viewer for a bundled text file (e.g. UUI-Copying.txt),
        rendered in-app rather than handed to an external opener - same
        reasoning as the first-run disclaimer's license viewer: under
        sudo/pkexec the bundled file can live in a root-only temp dir
        (the onefile extraction dir) that an unprivileged xdg-open can't
        read, whereas this process can."""
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            messagebox.showerror(title, f"Could not read {title}:\n{e}")
            return

        win = Toplevel(self)
        win.title(title)
        win.configure(bg=C["bg"])
        win.geometry("680x500")

        frame = tk.Frame(win, bg=C["bg"])
        frame.pack(fill="both", expand=True, padx=10, pady=10)

        scrollbar = tk.Scrollbar(frame)
        scrollbar.pack(side="right", fill="y")

        txt_widget = tk.Text(frame, wrap="word", bg=C["entry_bg"], fg=C["text"],
                             font=UF(9), yscrollcommand=scrollbar.set,
                             relief="flat", bd=0, padx=10, pady=10)
        txt_widget.insert("1.0", text)
        txt_widget.configure(state="disabled")
        txt_widget.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=txt_widget.yview)

        _win_button(win, "Close", win.destroy).pack(pady=(0, 10))
        win.transient(self)

    def switch_view(self, tab: str):
        self._view_mode.set(tab)
        self._draw_tabs()

        self.step1_frame.pack_forget()
        self.install_view.pack_forget()
        self.addmulti_view.pack_forget()
        self.testboot_view.pack_forget()
        self.manage_view.pack_forget()
        self.osimage_view.pack_forget()
        self.about_view.pack_forget()

        # Guarded: on the very first call (during initial _build_ui()), the
        # bottom Create/Cancel bar hasn't been built yet, since switch_view()
        # runs before that section of _build_ui().
        if tab == "install":
            self.step1_frame.pack(fill="x", padx=CARD_PADX, pady=STEP1_PADY, before=self.body)
            self.install_view.pack(fill="both", expand=True)
            if hasattr(self, "bottom_btns_frame"):
                self.bottom_btns_frame.pack(side="right", padx=(8, 0))
        elif tab == "addmulti":
            self.step1_frame.pack(fill="x", padx=CARD_PADX, pady=STEP1_PADY, before=self.body)
            self.addmulti_view.pack(fill="both", expand=True)
            if hasattr(self, "bottom_btns_frame"):
                self.bottom_btns_frame.pack_forget()
        elif tab == "testboot":
            self.step1_frame.pack(fill="x", padx=CARD_PADX, pady=STEP1_PADY, before=self.body)
            self.testboot_view.pack(fill="both", expand=True)
            if hasattr(self, "bottom_btns_frame"):
                self.bottom_btns_frame.pack_forget()
            self._refresh_testboot_isos()
        elif tab == "osimage":
            self.step1_frame.pack(fill="x", padx=CARD_PADX, pady=STEP1_PADY, before=self.body)
            self.osimage_view.pack(fill="both", expand=True)
            if hasattr(self, "bottom_btns_frame"):
                self.bottom_btns_frame.pack_forget()
            self._refresh_osimage_view()
        elif tab == "manage":
            self.step1_frame.pack(fill="x", padx=CARD_PADX, pady=STEP1_PADY, before=self.body)
            self.manage_view.pack(fill="both", expand=True)
            if hasattr(self, "bottom_btns_frame"):
                self.bottom_btns_frame.pack_forget()
            self.refresh_installed()
        else:  # about - no drive bar needed here
            self.about_view.pack(fill="both", expand=True)
            if hasattr(self, "bottom_btns_frame"):
                self.bottom_btns_frame.pack_forget()

        # About hides step1_frame + the Install/Manage/etc. body entirely,
        # which is narrower than any of those views - resize immediately
        # rather than waiting for the next background drive poll
        # (_poll_drive_changes, up to 3s later) to call
        # _grow_window_to_fit() on its own. Guarded the same way the
        # branches above are: on the very first call (during initial
        # _build_ui()), later sections of the window haven't been built
        # yet, so there's nothing real to size to.
        if hasattr(self, "bottom_btns_frame"):
            self._grow_window_to_fit()

    # ── Tab strip drawing (Canvas-based rounded/bordered tabs) ──────────
    def _rounded_top_points(self, x0, y0, x1, y1, r):
        """Point path for a rectangle with only its TOP two corners
        rounded, traced left-bottom -> up the left edge -> top-left arc
        -> across the top -> top-right arc -> down the right edge ->
        right-bottom. Used both as a closed fill (create_polygon, which
        auto-closes the bottom edge) and as an open stroke
        (create_line, which does NOT auto-close) - the latter is how a
        tab gets a border on three sides but never its bottom."""
        pts = [(x0, y1)]
        steps = 8
        cx, cy = x0 + r, y0 + r
        for i in range(steps + 1):
            ang = math.radians(180 + (90 * i / steps))
            pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
        pts.append((x1 - r, y0))
        cx, cy = x1 - r, y0 + r
        for i in range(steps + 1):
            ang = math.radians(270 + (90 * i / steps))
            pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
        pts.append((x1, y1))
        return pts

    def _visible_tab_defs(self):
        """Add Multiple / Test Boot / Manage Installed require a prepared
        UUI drive to do anything useful - filtered out until one's
        selected, leaving just Install/About. The OS Image tab needs more
        than that: the drive must also have reserve space prepared (a
        partition after Ventoy's, or free space behind it) - see
        _update_osimage_reserve()."""
        prepared = bool(self.selected_drive and self.selected_drive.get("prepared"))
        if not prepared:
            return [t for t in self._all_tab_defs if t[0] in ("install", "about")]
        if self._osimage_reserve_ok():
            return self._all_tab_defs
        return [t for t in self._all_tab_defs if t[0] != "osimage"]

    def _osimage_reserve_ok(self) -> bool:
        """Cached answer for the selected drive (False until the probe has run)."""
        d = self.selected_drive
        if not d:
            return False
        ent = self._osimage_reserve_cache.get(self._osimage_reserve_key(d))
        return bool(ent and ent[1])

    @staticmethod
    def _osimage_reserve_key(d: dict):
        return (d.get("device") or d.get("path") or "", str(d.get("disk_num", "")),
                d.get("total_gb", 0))

    def _update_osimage_reserve(self):
        """Probes the selected drive's partition layout on a worker thread (lsblk /
        PowerShell are too slow for the Tk thread) and redraws the tabs when the answer
        for that drive changes. Results are cached for a short while, because the drive
        poller re-applies the selection every few seconds; refresh_drives() clears the
        cache after any prepare / wipe / install job."""
        d = self.selected_drive
        if not d or not d.get("prepared") or not d.get("has_ventoy"):
            return
        key = self._osimage_reserve_key(d)
        ent = self._osimage_reserve_cache.get(key)
        if (ent and time.time() - ent[0] < 30) or key in self._osimage_reserve_pending:
            return
        device = self._selected_disk_identifier()
        if device is None or (not IS_WINDOWS and not str(device).startswith("/dev/")):
            self._osimage_reserve_cache[key] = (time.time(), False)
            return
        self._osimage_reserve_pending.add(key)

        def worker():
            try:
                ok = bool(osimage.has_reserve_space(device))
            except Exception:
                ok = False

            def apply():
                self._osimage_reserve_pending.discard(key)
                prev = self._osimage_reserve_cache.get(key)
                self._osimage_reserve_cache[key] = (time.time(), ok)
                cur = self.selected_drive
                if cur and self._osimage_reserve_key(cur) == key and (prev is None or prev[1] != ok):
                    self._update_tabs_visibility()
            self.after(0, apply)

        threading.Thread(target=worker, daemon=True).start()

    def _update_tabs_visibility(self):
        """Called whenever the selected drive (or its prepared status)
        changes. If the currently-active tab just got filtered out by
        _visible_tab_defs() - e.g. the user was on Manage Installed and
        then picked an unprepared drive - falls back to Install rather
        than leaving an invisible tab "active"; otherwise just redraws
        the strip so the tab set on screen is current."""
        visible_keys = {k for k, _ in self._visible_tab_defs()}
        if self._view_mode.get() not in visible_keys:
            self.switch_view("install")
        else:
            self._draw_tabs()

    def _queue_badge(self):
        """The Add Multiple tab's badge: how many files are still to go (waiting
        or being added) - blue, or amber while some wait for a distro to be
        chosen. None when the queue has nothing left to do."""
        q = getattr(self, "_multi_queue", [])
        pending = [it for it in q if it.get("state") in ("queued", "running")]
        if not pending:
            return None
        n = len(pending)
        text = str(n) if n < 100 else "99+"
        color = C["warn"] if any(it.get("needs_distro") for it in pending) else C["primary"]
        return text, color

    def _refresh_tab_badge(self):
        """Redraw the tabs when the badge would change (called on queue changes)."""
        b = self._queue_badge()
        if b != getattr(self, "_last_tab_badge", None):
            self._last_tab_badge = b
            self._draw_tabs()

    def _draw_tabs(self):
        cv = self.tabs_canvas
        cv.delete("all")
        w = cv.winfo_width()
        if w <= 1:
            return
        H, R, GAP = int(cv.cget("height")), 8, 5     # the strip's own height (TAB_H)
        baseline_y = H - 1
        active = self._view_mode.get()
        tab_defs = self._visible_tab_defs()
        badge = self._queue_badge()                   # (text, color) for Add Multiple, or None
        bfont = tkfont.Font(font=UF(8, "bold"))
        bw = (bfont.measure(badge[0]) + S(12)) if badge else 0

        # Left-to-right x positions, sized to each label's text width -
        # computed before the baseline so we know the active tab's span
        # and can skip drawing the baseline under it entirely (see below).
        positions = {}
        x = 2
        for key, text in tab_defs:
            font = self._tab_font_bold if key == active else self._tab_font
            tw = tkfont.Font(font=font).measure(text)
            tab_w = tw + 30 + ((bw + S(6)) if (badge and key == "addmulti") else 0)
            positions[key] = (x, x + tab_w)
            x += tab_w + GAP

        self._tab_hit_areas = [(x0, x1, key) for key, (x0, x1) in
                                ((k, positions[k]) for k, _ in tab_defs)]

        # One continuous baseline across the strip - the bottom border of
        # every inactive tab and the top border of the card below - EXCEPT
        # under the active tab's own span, which is simply left un-drawn.
        # Painting the active tab's fill over a drawn baseline can leave a
        # hairline showing through (antialiasing); never drawing that segment
        # in the first place guarantees a seamless join every time.
        active_x0, active_x1 = positions[active]
        if active_x0 > 0:
            cv.create_line(0, baseline_y, active_x0, baseline_y, fill=C["card_border"])
        if active_x1 < w:
            cv.create_line(active_x1, baseline_y, w, baseline_y, fill=C["card_border"])

        # Draw inactive tabs first, active tab last, so if the active
        # tab's rounded corners happen to overlap a neighboring tab's
        # edge in the gap between them, the active one wins visually.
        draw_order = [t for t in tab_defs if t[0] != active] + \
                     [t for t in tab_defs if t[0] == active]
        for key, text in draw_order:
            x0, x1 = positions[key]
            is_active = (key == active)
            is_hover = (key == self._hover_tab and not is_active)
            y_top = 3
            y_bottom = baseline_y if is_active else baseline_y - 1
            pts = self._rounded_top_points(x0, y_top, x1, y_bottom, R)
            flat = [c for p in pts for c in p]
            if is_active:
                fill = C["bg"]
            elif is_hover:
                fill = C["tab_hover_bg"]
            else:
                fill = C["tab_inactive_bg"]
            cv.create_polygon(*flat, fill=fill, outline="")
            cv.create_line(*flat, fill=C["card_border"])
            if not is_active:
                cv.create_line(x0, baseline_y, x1, baseline_y, fill=C["card_border"])
            font = self._tab_font_bold if is_active else self._tab_font
            fg = C["text"] if is_active else C["muted"]
            cy = (y_top + y_bottom) / 2 + 1
            if badge and key == "addmulti":
                # Label, then a small rounded count badge: files still to go.
                tw = tkfont.Font(font=font).measure(text)
                lx = x0 + 15
                cv.create_text(lx, cy, text=text, font=font, fill=fg, anchor="w")
                bx0 = lx + tw + S(6)
                bh = S(16)
                cv.create_polygon(_round_rect_points(bx0, cy - bh / 2, bx0 + bw, cy + bh / 2, bh / 2),
                                  smooth=True, fill=badge[1], outline="")
                cv.create_text(bx0 + bw / 2, cy, text=badge[0], font=bfont, fill="#ffffff")
            else:
                cv.create_text((x0 + x1) / 2, cy, text=text, font=font, fill=fg)

    def _on_tabs_click(self, event):
        for x0, x1, key in self._tab_hit_areas:
            if x0 <= event.x <= x1:
                self.switch_view(key)
                return

    def _on_tabs_motion(self, event):
        for x0, x1, key in self._tab_hit_areas:
            if x0 <= event.x <= x1:
                self.tabs_canvas.configure(cursor="hand2")
                self._set_hover(key)
                return
        self.tabs_canvas.configure(cursor="")
        self._set_hover(None)

    def _set_hover(self, key):
        if key != self._hover_tab:
            self._hover_tab = key
            self._draw_tabs()

    # ── Log/progress helpers ────────────────────────────────────────────
    def _toggle_log(self, show=None):
        """The details log is always shown now; kept so older call sites
        (errors, a failed job) still work."""
        return

    def _log(self, text: str, tag: str = ""):
        self.log_text.configure(state="normal")
        self.log_text.insert(END, text + "\n", tag if tag else ())
        self.log_text.see(END)
        self.log_text.configure(state="disabled")

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", END)
        self.log_text.configure(state="disabled")
        self.progress_bar["value"] = 0
        self.progress_lbl.configure(text="Idle.")

    # ── Drives ───────────────────────────────────────────────────────────
    def refresh_drives(self, preserve_selection: bool = False):
        """Lists ALL disks (not just removable ones) - list_drives(all_drives=True)
        - since fixed/internal disks are useful to see (even if you'd never
        pick one), and this matches what the original UUI.nsi tool showed.
        With preserve_selection=True (used after a wipe/prepare job), tries
        to keep whatever disk was already selected instead of jumping back
        to index 0, matching on the underlying device/disk number rather
        than the display label since the label (free space, [UUI] tag) can
        change between scans.

        Synchronous/blocking by design: several call sites (see
        _after_prepare_drive(), _after_standalone_wipe()) run this
        immediately before reading self.selected_drive back, e.g. to kick
        off an install job right after - those need the freshly-rescanned
        drive info (a wipe/format can change the assigned letter) to
        actually be in self._drives before they continue, not whatever a
        background scan happens to deliver moments later. The periodic
        idle poller is the one call site that does NOT need this to
        block - see _poll_drive_changes(), which runs the scan on a
        worker thread instead of calling this directly, specifically to
        avoid freezing the UI every few seconds. On Windows, list_drives()
        can mean one or more powershell.exe/wmic spawns per call - a few
        hundred ms up to a couple seconds depending on the machine - which
        is fine for a one-off action but not for something ticking in the
        background."""
        self._user_files_cache = {}       # see _drive_has_user_files
        # Layout may have changed (prepare / wipe / install): mark every cached answer stale so
        # it is re-probed, but keep the value meanwhile so the OS Image tab doesn't flicker
        # away (or bounce the user off it) while the new probe runs.
        self._osimage_reserve_cache = {k: (0, v[1]) for k, v in self._osimage_reserve_cache.items()}
        try:
            drive_list = drives.list_drives(all_drives=True)
            error = None
        except Exception as e:
            drive_list = []
            error = str(e)
        self._apply_drive_scan(drive_list, error, preserve_selection)

    def _apply_drive_scan(self, drive_list: list, error: str | None,
                           preserve_selection: bool):
        self._apply_drive_scan_inner(drive_list, error, preserve_selection)
        self._sync_drive_combo()

    def _sync_drive_combo(self):
        """Make the picker show the selected drive's current label, whatever
        path the scan took (a label left over from the last scan - free space or
        tags changed - matched nothing in the new list). Only ever selects an
        entry of the list; never touches the field's cursor or scroll."""
        sel = self.selected_drive
        if sel is not None:
            key = self._drive_identity(sel)
            for i, d in enumerate(self._drives):
                if self._drive_identity(d) == key:
                    try:
                        if self.drive_combo.current() != i:
                            self.drive_combo.current(i)
                    except tk.TclError:
                        pass
                    break

    def _manual_refresh(self):
        """Refresh link next to Step 1: scan now. Also forgets what the drive
        checks remembered for this session (Windows disks seen, automounts that
        failed), so a disk just erased or fixed elsewhere is looked at afresh."""
        if (not getattr(self, "_refresh_enabled", True) or self._job_running
                or getattr(self, "_multi_processing", False) or self._reselecting):
            return
        # Show it's working right away. If the background check is already
        # scanning, its answer may predate the click: queue a fresh scan to start
        # the moment it ends (its own result is dropped) instead of waiting
        # silently for it.
        self._start_status_spinner("Looking for drives...")
        if self._poll_in_flight:
            self._refresh_queued = True
            return
        self._start_manual_scan()

    def _start_manual_scan(self):
        self._refresh_queued = False
        try:
            drives.forget_session_memory()   # only between scans, never under one
        except Exception:
            ignored()
        self._user_files_cache = {}
        self._start_async_drive_scan(preserve_selection=True)

    def _apply_drive_scan_inner(self, drive_list: list, error: str | None,
                                preserve_selection: bool):
        """The Tk-widget-touching half of refresh_drives() - building the
        combobox labels and updating selection state from an already-
        fetched drive_list. Split out from refresh_drives() so
        _poll_drive_changes() can fetch drive_list on a background thread
        (pure I/O, no Tk calls) and only hop back onto the main thread for
        this part, which is cheap and must run there."""
        self._stop_status_spinner()
        prev_key = self._drive_identity(self.selected_drive) if preserve_selection else None
        if error is not None:
            self._drives = []
            self._log(f"Drive scan failed: {error}", "error")
        else:
            # Filtered out here, not just skipped later when building
            # `labels` - list_drives() can return a bare {"error": ...}
            # entry for one specific disk it couldn't read (a plausible
            # transient during a remove/reinsert - see drives.py's
            # per-device try/except), and every index used below
            # (drive_combo.current(i), self._drives[idx] in
            # on_select_drive()) is an index into self._drives itself.
            # Leaving errored entries in self._drives while skipping them
            # only when building the combobox's visible list meant those
            # two index spaces silently drifted apart by however many
            # errored entries came before a given drive - the combobox
            # could show one drive highlighted while self.selected_drive
            # (and therefore Step 1's status text, and whatever an
            # install/wipe job actually operates on) was a different one
            # entirely. Filtering here instead keeps every index used
            # anywhere in perfect alignment with what's displayed.
            good = []
            for d in drive_list:
                if d.get("error"):
                    self._log(f"Skipped a drive during scan: {d['error']}", "error")
                    continue
                good.append(d)
            self._drives = good
        labels = []
        for d in self._drives:
            letters = d.get("letters") or [d.get("device", d.get("path", ""))]
            ident = "/".join(letters) if letters else d.get("device", "")
            # "(Disk N)" - Windows only (Linux's ident is already a stable
            # /dev/sdX path with no separate numbering concept - see
            # drives.py's list_drives(), which never sets "disk_num" on
            # the Linux branch). Windows disk numbers can renumber on
            # replug, so showing which one a drive letter currently maps
            # to is genuinely useful, not just decorative.
            disk_num = d.get("disk_num", "") if IS_WINDOWS else ""
            ident = f"{ident} (Disk {disk_num})" if disk_num else ident
            size = d.get("total_gb", 0)
            org = d.get("org_root")
            prep = f" [{org}]" if d.get("prepared") and org else (" [UUI]" if d.get("prepared") else "")
            if d.get("protected") and not _plain_lock(d):
                prep += " [protected]"
            # Double-space alone reads as a clear field break, no
            # separate " - " separator needed after ident.
            labels.append(f"{ident}  {d.get('label','')}  ({size} GB){prep}")
        self.drive_combo["values"] = labels

        self._notify_drive_changes()

        if not labels:
            self.drive_var.set("")
            self.selected_drive = None
            self._set_drive_chip(None)
            self.drive_status_lbl.configure(text="No disks found.")
            self._reset_drive_bar()
            self._update_create_state()
            self._update_tabs_visibility()
            self._grow_window_to_fit()
            return

        if prev_key is not None:
            for i, d in enumerate(self._drives):
                if self._drive_identity(d) == prev_key:
                    self.drive_combo.current(i)
                    # refresh_manage=False: this is the poller re-affirming
                    # the same drive is still plugged in, not a fresh user
                    # pick - must not disturb an in-progress selection in
                    # the Manage/Remove listbox.
                    self._apply_selected_drive(d, refresh_manage=False)
                    return
            # The previously-selected disk is gone (unplugged). Clear it
            # and fall through to the same "pick a default" logic just
            # below instead of returning here and leaving Step 1 blank -
            # _notify_drive_changes() already surfaced the removal via its
            # own toast, and labels is guaranteed non-empty at this point
            # (the "if not labels" check above already handled the
            # nothing-left-at-all case), so there's always another real
            # drive sitting right there to land on rather than forcing a
            # manual re-pick every time.
            self.drive_var.set("")
            self.selected_drive = None
            self._set_drive_chip(None)
            self._reset_drive_bar()

        if not self.drive_var.get():
            # Three-tier default, in priority order:
            #   1. A drive already organized as UUI (org_root == "UUI") -
            #      resuming with the drive you were last actively working
            #      on beats landing on whatever happens to enumerate
            #      first (often the system's own boot drive).
            #   2. Failing that, a drive prepared under YUMI's folder, or
            #      a bare Ventoy install with no organizing folder at all
            #      (org_root is None but prepared is still True - see
            #      drives.py's ORG_ROOT_NAMES/_find_existing_org_root) -
            #      still usable, just not UUI-Python's own.
            #   3. Failing THAT, whatever's first on the list at all,
            #      prepared or not - the previous, only behavior.
            default_idx = next((i for i, d in enumerate(self._drives)
                                 if d.get("prepared") and d.get("org_root") == "UUI"), None)
            if default_idx is None:
                default_idx = next((i for i, d in enumerate(self._drives)
                                     if d.get("prepared")), None)
            if default_idx is None:
                default_idx = 0
            self.drive_combo.current(default_idx)
            self.on_select_drive()

    def _drive_identity(self, d: dict | None) -> str | None:
        """Stable key for matching the 'same' physical disk across a
        refresh - drive letters/labels can change (e.g. after Ventoy
        reassigns a letter, or after a wipe/reformat picks a different
        free letter for the reformatted volume) but the underlying disk
        number/device path doesn't, so prefer those.

        disk_num is checked FIRST, not last: on Windows, "device" is the
        drive letter itself (e.g. "D:", set in drives._append_windows_
        drive()), which is exactly the thing a wipe/reformat can change -
        keying off it first defeats the whole point of this method and is
        why preserve_selection could silently lose the drive right after
        a wipe. disk_num is the physical disk index, which a
        clean/format doesn't touch. On Linux disk_num is never set, so
        this falls through to "device" (already a stable /dev/sdX path)
        exactly as before."""
        if not d:
            return None
        return str(d.get("disk_num") or d.get("device") or d.get("path") or "")

    def _notify_drive_changes(self):
        """Compares this scan's drives against the previous scan's, and
        pops a toast for anything that appeared or disappeared since.
        The periodic poller runs invisibly by design (see
        _start_status_spinner()'s docstring for why) - this is the one
        thing that surfaces a plug/unplug event to the user without them
        needing to be looking at Step 1's status line at that exact
        moment.

        Skips notifying on the very first scan (self._known_drive_idents
        is still None) - otherwise every drive already plugged in when
        the app starts would fire a spurious "connected" toast.

        When something did change, schedules one extra scan shortly
        after (rather than waiting out the rest of the normal 3-second
        poll cadence) with a visible spinner while it runs - catches a
        second device change landing right behind the first (e.g.
        swapping one USB drive for another) without a multi-second gap
        where the UI hasn't caught up yet. The spinner start is itself
        deferred via self.after(0, ...) so it runs after the rest of
        this scan's own status-label update below, rather than being
        immediately overwritten by it."""
        current: dict[str, str] = {}
        for d in self._drives:
            ident = self._drive_identity(d)
            if not ident:
                continue
            size = d.get("total_gb", 0)
            current[ident] = f"{d.get('label') or '(no label)'} ({size} GB)"

        if self._known_drive_idents is None:
            self._known_drive_idents = set(current.keys())
            self._known_drive_labels = current
            return

        added = current.keys() - self._known_drive_idents
        removed = self._known_drive_idents - current.keys()

        for ident in added:
            self._show_toast(f"USB drive connected: {current[ident]}", kind="success")
        for ident in removed:
            label = self._known_drive_labels.get(ident, "drive")
            self._show_toast(f"USB drive removed: {label}", kind="warn")

        self._known_drive_idents = set(current.keys())
        self._known_drive_labels = current

        if added or removed:
            self.after(0, lambda: self._start_status_spinner("Drive change detected - rechecking..."))
            self.after(750, lambda: self._start_async_drive_scan(preserve_selection=True))

    def _show_toast(self, message: str, kind: str = "info"):
        """Small, non-modal, auto-dismissing notification banner in the
        top-right corner of the main window - used by
        _notify_drive_changes() above. overrideredirect + no grab_set:
        it never takes focus or blocks interaction with the main window,
        unlike messagebox. Click anywhere on it to dismiss early.
        Stacks downward if more than one is showing at once (e.g. several
        drives changed within the same poll)."""
        color = {"success": C["success"], "warn": C["warn"]}.get(kind, C["accent"])

        toast = tk.Toplevel(self)
        toast.overrideredirect(True)
        try:
            toast.attributes("-topmost", True)
        except tk.TclError:
            pass
        toast.configure(bg=color)

        lbl = tk.Label(toast, text=message, bg=color, fg="#ffffff",
                        font=UF(9, "bold"), padx=14, pady=10,
                        wraplength=280, justify="left")
        lbl.pack()

        toast.update_idletasks()
        w, h = toast.winfo_reqwidth(), toast.winfo_reqheight()
        margin = 16
        stack_offset = sum(t.winfo_reqheight() + 8 for t in self._active_toasts)
        # Top-right (stacking downward), over the header: the bottom-right
        # corner holds the Add ISO / Close buttons, which a toast would cover.
        x = self.winfo_rootx() + self.winfo_width() - w - margin
        y = self.winfo_rooty() + 8 + stack_offset
        toast.geometry(f"{w}x{h}+{x}+{y}")

        self._active_toasts.append(toast)

        def dismiss(_event=None):
            if toast in self._active_toasts:
                self._active_toasts.remove(toast)
            try:
                toast.destroy()
            except tk.TclError:
                pass

        toast.after(3500, dismiss)
        lbl.bind("<Button-1>", dismiss)
        toast.bind("<Button-1>", dismiss)

    def _start_status_spinner(self, message: str):
        """Sets drive_status_lbl's text once (statically) and starts
        status_spinner (a small breathing-dot Canvas in its own reserved
        slot to the label's left - see status_row above) while something
        happens in the background, so the window doesn't just sit there
        looking stalled - used for the startup drive scan and the Update
        button's version/identity check (see __init__ and
        do_reinstall_update()).

        Used to animate by rewriting the label's own text with an ASCII
        "|/-\\" suffix on every tick - that's what status_spinner (a
        separate widget with a fixed footprint) replaces; the label's
        text now only changes once per call, not on every animation
        frame, so it can't cause any layout shift on its own either.

        Deliberately NOT used for the periodic drive-change poller -
        flashing a spinner over the real drive status every 3 seconds
        while the app just sits idle would be more distracting than the
        lag it's meant to hide. See _apply_drive_scan(), which
        unconditionally stops this the moment real status text is ready
        to replace it, whichever caller's wait that result came from."""
        self.drive_status_lbl.configure(text=message)
        self.status_spinner.start()

    def _stop_status_spinner(self):
        self.status_spinner.stop()

    def _start_async_drive_scan(self, preserve_selection: bool):
        """Runs drives.list_drives() on a worker thread and applies the
        result back on the main thread via _apply_drive_scan(). Shared by
        the initial startup scan (see __init__) and the periodic poller
        (_poll_drive_changes) below - both need the same off-thread I/O +
        on-thread apply pattern. list_drives() on Windows means one or
        more powershell.exe/wmic spawns - commonly a few hundred ms,
        sometimes well over a second - so keeping it off the Tk main
        thread matters both for startup (this used to block the window
        from appearing at all) and for the poller (this used to freeze
        the whole UI every 3 seconds while the app just sat idle).

        _poll_in_flight guards against overlapping scans - a slow scan
        still running when the next poll fires, or the startup scan
        still running when the first poll fires - which could otherwise
        apply results out of order and clobber fresher data with a
        stale one. Re-checking _job_running inside apply() (not just
        wherever this is called from) matters because a job can start
        after the scan was kicked off but before it finishes."""
        self._poll_in_flight = True

        def worker():
            try:
                drive_list = drives.list_drives(all_drives=True)
                error = None
            except Exception as e:
                drive_list = []
                error = str(e)

            def apply():
                self._poll_in_flight = False
                if getattr(self, "_refresh_queued", False):
                    # A Refresh click came in while this scan ran: start the fresh
                    # one now; this result may predate the click.
                    if (not self._job_running and not getattr(self, "_multi_processing", False)
                            and not self._reselecting):
                        self._start_manual_scan()
                        return
                    self._refresh_queued = False
                    self._stop_status_spinner()
                # Not while a queue run is writing to the drive either: a drive under heavy
                # writes can drop out of a scan for a moment, which showed up as
                # "drive removed / connected" toasts that kept repeating during a download.
                if (not self._job_running and not getattr(self, "_multi_processing", False)
                        and not self._reselecting):
                    self._apply_drive_scan(drive_list, error, preserve_selection)

            self.after(0, apply)

        threading.Thread(target=worker, daemon=True).start()

    def _poll_drive_changes(self):
        """Periodically re-scans disks so a newly inserted or removed USB
        drive shows up without the user having to do anything. Skipped
        while a wipe/prepare/install job is running, or while a scan is
        already in flight, so a rescan can't pull the selected drive out
        from under an in-progress operation or stack up overlapping
        scans."""
        if (not self._job_running and not getattr(self, "_multi_processing", False)
                and not self._poll_in_flight and not self._reselecting
                and not getattr(self, "_ejecting", False)):
            self._start_async_drive_scan(preserve_selection=True)
        self.after(3000, self._poll_drive_changes)

    def on_select_drive(self, event=None):
        idx = self.drive_combo.current()
        if idx < 0 or idx >= len(self._drives):
            return
        d = self._drives[idx]
        self._apply_selected_drive(d, refresh_manage=True)

    def _set_drive_chip(self, d):
        busy = self._job_running or getattr(self, "_multi_processing", False)
        spec = _drive_chip_spec(d, busy=busy)
        if spec is None:
            if self.drive_chip.winfo_manager():
                self.drive_chip.pack_forget()
            return
        text, fg, bg = spec
        self.drive_chip.configure(text=text, fg=fg, bg=bg)
        if not self.drive_chip.winfo_manager():
            self.drive_chip.pack(side="right")

    def _reset_drive_bar(self):
        """Blanks the usage bar/pct label - see the usage_row comment in
        _build_ui() for why this is a reset rather than an unpack."""
        self.drive_bar.place(relwidth=0)
        self.drive_pct_var.set("")
        self._usage_trough.configure(bg=C["bg"])

    def _apply_selected_drive(self, d: dict, refresh_manage: bool):
        """Shared by the drive dropdown's own selection handler and by
        refresh_drives()'s poll-triggered reselect. refresh_manage=False
        is what the periodic drive poller uses when it's just re-affirming
        the same drive is still there - it must NOT touch the installed-
        distros listbox, or an in-progress selection in Manage view gets
        wiped out every few seconds while the user is still deciding what
        to remove."""
        self.selected_drive = d
        self._set_drive_chip(d)
        prepared = d.get("prepared")
        org = d.get("org_root")
        # The chip above already says Prepared / Not set up; this line adds the detail.
        if prepared and org and org != "UUI":
            status = f"Running {org} (manageable with UUI) - Update will leave it as-is."
        elif prepared:
            status = "Ready to add distros."
        else:
            status = "Nothing changes unless you choose to set it up."
        if d.get("protected") == "running":
            status += " [protected: running system]"
        elif _plain_lock(d):
            status += f" Locked against erasing ({d.get('protected_by') or 'UUIDRV'} file)."
        elif d.get("protected"):
            status += f" [protected: {d.get('protected_by') or 'marker'}]"
        self.drive_status_lbl.configure(
            text=f"{status}  Filesystem: {d.get('fs','?')}")
        total = d.get("total_gb", 0) or 0
        used = d.get("used_gb", 0) or 0
        pct = (used / total) if total else 0
        self.drive_bar.place(relwidth=min(max(pct, 0), 1.0))
        if not prepared and not self._drive_has_user_files(d):
            # An empty, unprepared drive: a "0.0 / 32 GB (0%)" bar says nothing
            # (the size is already in the drive list), so leave it blank.
            self._reset_drive_bar()
        else:
            self._usage_trough.configure(bg=C["card_border"])
            self.drive_pct_var.set(
                f"{used:.1f} / {total:.1f} GB ({int(pct*100)}%)" if total else "-")
        self._update_action_buttons()
        self._update_tabs_visibility()
        self._update_osimage_reserve()
        self._grow_window_to_fit()
        if refresh_manage and self._view_mode.get() == "manage":
            self.refresh_installed()
        if refresh_manage and self._view_mode.get() == "testboot":
            self._refresh_testboot_isos()
        if refresh_manage and self._view_mode.get() == "osimage":
            self._refresh_osimage_view()

    def _drive_path_str(self) -> str:
        """The identifier to actually operate on (pass to drive_root(),
        run_install/run_prepare/run_wipe, etc).

        IMPORTANT: this must read "device"/"path" first, NOT "letters".
        "letters" only exists on entries _dedupe_by_disk() built (see
        drives.py) to list every drive letter sharing one physical disk
        (e.g. the tiny VTOYEFI system partition alongside the real UUI
        data partition) - it's populated in whatever order Windows'
        CIM/WMI enumeration happened to return, which is NOT guaranteed
        to put the correct data partition first. "device"/"path" are
        already the correct one: _dedupe_by_disk()'s _rank() picks it
        deliberately (deprioritizing EFI-labeled partitions, preferring
        an existing UUI install, then larger size). Using
        letters[0] here could silently target the 32MB EFI partition
        instead of the actual drive - this was the drive-targeting bug."""
        if not self.selected_drive:
            return ""
        return self.selected_drive.get("device") or self.selected_drive.get("path", "")

    def _selected_disk_identifier(self) -> "int | str | None":
        """Physical-disk identifier for the selected drive, in whatever
        shape each platform actually needs it in - Windows numbers disks
        (an int); Linux has no equivalent numbering, the block device
        path itself (e.g. '/dev/sdb', already sitting in "device" - see
        _drive_path_str()'s own comment on why "device" is always the
        right field to read) already identifies the disk directly, so
        there's nothing to convert. testboot.py's
        is_system_disk()/run_test_boot_drive_qemu() both accept either
        shape - see their docstrings.

        On Windows this still unifies the two different shapes drives.py
        can return the number in: raw/unformatted disks
        (_list_windows_raw_disks) already set "phys_drive" as an int;
        mounted drives instead have "disk_num" as a numeric STRING (from
        _windows_disk_num_map())."""
        d = self.selected_drive
        if not d:
            return None
        if not IS_WINDOWS:
            device = d.get("device") or d.get("path")
            return device if device else None
        phys = d.get("phys_drive")
        if isinstance(phys, int):
            return phys
        raw = d.get("disk_num")
        if raw not in (None, ""):
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None
        return None

    def _update_action_buttons(self):
        have_drive = bool(self.selected_drive)
        prepared = bool(self.selected_drive.get("prepared")) if have_drive else False
        # While anything is running, nothing here may start a second job (two jobs
        # would share one progress bar and write to the same drive at once).
        busy = self._job_running or getattr(self, "_multi_processing", False)
        # While anything runs the drive cannot be changed under it: the picker is locked
        # and the chip says so. Everything that starts a job is locked with it.
        # (getattr: this also runs while the window is still being built.)
        if hasattr(self, "drive_combo"):
            self.drive_combo.configure(state="disabled" if busy else "readonly")
        if hasattr(self, "refresh_btn"):
            self._refresh_enabled = not busy
            self.refresh_btn.configure(fg=C["card_border"] if busy else C["muted"],
                                       cursor="" if busy else "hand2")
        if hasattr(self, "drive_chip"):
            self._set_drive_chip(self.selected_drive)
        if hasattr(self, "remove_selected_btn"):
            self.remove_selected_btn.configure(state="disabled" if busy else "normal")
        _d = self.selected_drive
        if hasattr(self, "osimage_btn"):
            self.osimage_btn.configure(
                state="normal" if (_d and _d.get("protected") != "running" and not busy)
                else "disabled")
        # The bottom button only ever does "Add ISO" now - preparing a
        # blank drive is the "Prepare Drive" button inside the panel that
        # replaces Steps 2-4 (see _update_step_gating()), so there's
        # nothing for this one to do until the drive is prepared, and it
        # stays hidden rather than duplicating that action under a
        # "Create" label.
        if prepared:
            if self.create_btn.winfo_manager() != "pack":
                self.create_btn.pack(side="left", padx=(0, 6), before=self._cancel_btn)
            self.create_btn.configure(text="Add ISO",
                                       state="normal" if (self.iso_path and not self._job_running) else "disabled")
        else:
            if self.create_btn.winfo_manager() == "pack":
                self.create_btn.pack_forget()
        self._update_step_gating(have_drive, prepared)
        self._refresh_prepare_card()
        # UUI Drive Options (Wipe Disk + Update) only makes sense once a
        # drive is already prepared - nothing worth wiping or updating on
        # one that isn't, Create already formats a fresh drive as part of
        # the normal install. Both checkboxes apply under the same
        # condition, so the whole box toggles as one unit here
        # (winfo_manager() pack/pack_forget).
        #
        # Gate on winfo_manager() ("was pack() ever called for this
        # widget"), NOT winfo_ismapped() ("is this widget actually being
        # drawn right now") - the latter also depends on every ancestor
        # being mapped by the window manager, which can be false in
        # normal situations (window not yet drawn on the first call,
        # headless/no-WM test harness, etc.), so it's not a reliable
        # pack()/pack_forget() guard.
        # The right-hand column only exists for a prepared drive (it holds Drive
        # Options). Without one it is dropped entirely so the drive picker can use
        # the full width and no empty column is left beside it.
        if prepared:
            if self._step1_right.winfo_manager() != "pack":
                self._step1_right.pack(side="left", padx=(16, 0), anchor="n")
        elif self._step1_right.winfo_manager() == "pack":
            self._step1_right.pack_forget()
        if prepared:
            if self.drive_opts.winfo_manager() != "pack":
                self.drive_opts.pack(anchor="w", ipadx=4, ipady=3)
            _prot = self.selected_drive.get("protected")
            self.wipe_btn.configure(state="disabled" if (_prot or busy) else "normal")
            self._wipe_tooltip.text = _wipe_tip(self.selected_drive, busy=busy,
                                            default=self._wipe_tip_default)
            self._refresh_vtoy_version_ui(self.selected_drive)
        else:
            if self.drive_opts.winfo_manager() == "pack":
                self.drive_opts.pack_forget()
        self._update_download_btn_state()
        self._update_queue_status()

    def _update_step_gating(self, have_drive: bool, prepared: bool):
        """Wizard-style progression, enforced by swapping whole panels
        rather than just disabling widgets inside them:

        - No drive selected, or a drive selected that isn't prepared yet:
          Steps 2-4 are replaced entirely by a single "Prepare Drive"
          prompt (self._prepare_prompt_frame). A not-yet-prepared drive
          has no distro to pick a matching ISO pattern for and no
          bootloader for Download ISO to target, so there's genuinely
          nothing for Steps 2-4 to do yet - showing them at all (even
          disabled) suggested otherwise. The prompt's own message/button
          differ slightly depending on whether a drive is selected at
          all, since "prepare this drive" doesn't apply until one is.
        - A prepared drive: the prompt is replaced back with the real
          Steps 2-4, Step 3 additionally staying disabled until Step 2
          actually has a distro picked (filtering-by-pattern and
          Download ISO both depend on which one).

        Note this only swaps/locks the WIDGETS - it doesn't clear
        selected_distro/iso_path itself. A drive that drops back to
        "not prepared" (unplugged mid-session, wiped) simply re-shows the
        prompt on top of whatever was already picked; nothing here needs
        to reset that state, and _reset_install_steps() (called after a
        successful add) already handles clearing it out."""
        if prepared:
            if self._prepare_prompt_frame.winfo_manager() == "pack":
                self._prepare_prompt_frame.pack_forget()
            if self._step2_frame.winfo_manager() != "pack":
                self._step2_frame.pack(fill="x", pady=(0, 8))
            if self._step3_frame.winfo_manager() != "pack":
                self._step3_frame.pack(fill="x", pady=(0, 8))
            # Browse stays usable while an ISO add runs (it queues the files); it is
            # locked only for jobs that can't take a queue (prepare, wipe, Windows-To-Go).
            blocked = self._job_running and not self._job_accepts_queue
            step3_state = "normal" if (self.selected_distro and not blocked) else "disabled"
            self.browse_btn.configure(state=step3_state)
            self.show_all_chk.configure(state=step3_state)
            # download_btn's own visibility (_update_download_btn_state,
            # called separately in _update_action_buttons) already
            # requires prepared + a distro with a resolvable source, so
            # it doesn't need repeating here.
        else:
            if self._step2_frame.winfo_manager() == "pack":
                self._step2_frame.pack_forget()
            if self._step3_frame.winfo_manager() == "pack":
                self._step3_frame.pack_forget()
            self._step4_frame.pack_forget()
            # The wording is _refresh_prepare_card()'s (run right after this by
            # _update_action_buttons); only the button's state is decided here.
            _busy = self._job_running or getattr(self, "_multi_processing", False)
            self._prepare_prompt_btn.configure(
                state="normal" if (have_drive and not _busy) else "disabled")
            if self._prepare_prompt_frame.winfo_manager() != "pack":
                self._prepare_prompt_frame.pack(fill="x", pady=(0, 8))
                # Its side margins can only be measured once it is on screen.
                def _refit():
                    self._fit_prepare_card()
                    self._grow_window_to_fit()      # wrapped text may be taller now
                self.after_idle(_refit)
        # Prepare Drive is the card's one call to action: shown only for a
        # selected drive that isn't prepared yet.
        if have_drive and not prepared:
            if self._prepare_prompt_btn.winfo_manager() != "pack":
                self._prepare_prompt_btn.pack(anchor="w")
        elif self._prepare_prompt_btn.winfo_manager() == "pack":
            self._prepare_prompt_btn.pack_forget()

    # ── Does the drive hold anything of the user's? ─────────────────────────
    # Used space only when the drive can't be looked at: a freshly formatted file
    # system already "uses" space for itself (NTFS's file table and journal are
    # often 100-300 MB, ext4's journal 128 MB+), so this has to be well above that.
    _USED_MEANS_FILES_GB = 0.5

    def _drive_has_user_files(self, d: dict) -> bool:
        """True when the drive appears to hold the user's own files. Looks at its
        top folder (ignoring what Windows / macOS / Linux create there by
        themselves); a freshly formatted drive is empty however much space its
        file system uses. Cached per drive and used-space figure."""
        if not d or d.get("unformatted"):
            return False
        path = d.get("path") or ""
        used = float(d.get("used_gb", 0) or 0)
        cache = self.__dict__.setdefault("_user_files_cache", {})
        key = (path, d.get("device"), used)
        if key in cache:
            return cache[key]
        result = drives.root_has_user_files(path) if path else None
        if result is None:
            result = used >= self._USED_MEANS_FILES_GB
        cache[key] = result
        return result

    # ── "What's already on this drive?" (see oscheck.py) ────────────────────
    @staticmethod
    def _os_scan_key(d: dict) -> tuple:
        fp = d.get("fp") or {}
        return (str(d.get("device") or d.get("path") or ""), str(d.get("disk_num") or ""),
                str(fp.get("signature") or ""), d.get("total_gb"), d.get("used_gb"))

    def _os_findings_cached(self, d: dict):
        """Findings for the Step 2 card. The first call for a drive starts a
        background scan and returns [] (the card is refreshed when it finishes);
        later calls return the cached result."""
        cache = self.__dict__.setdefault("_os_scan_cache", {})
        key = self._os_scan_key(d)
        if key in cache:
            return cache[key] or []
        if key in self.__dict__.setdefault("_os_scan_pending", set()):
            return []
        self._os_scan_pending.add(key)
        result = {}

        def work():
            result["f"] = oscheck.inspect_drive(dict(d))

        t = threading.Thread(target=work, daemon=True)
        t.start()

        def poll():
            if t.is_alive():
                self.after(200, poll)
                return
            self._os_scan_pending.discard(key)
            cache[key] = result.get("f") or []
            sel = self.selected_drive
            if sel and self._os_scan_key(sel) == key and cache[key]:
                self._refresh_prepare_card()
        self.after(200, poll)
        return []

    def _os_findings_now(self, d: dict):
        """(warning text, must type ERASE) for the Prepare / Wipe confirmations,
        from a fresh scan right before the window opens. Findings are also logged."""
        with self._busy_status("Checking what's on this drive - please wait..."):
            findings = oscheck.inspect_drive(d)
        self.__dict__.setdefault("_os_scan_cache", {})[self._os_scan_key(d)] = findings
        for f in findings:
            self._log(f"This drive appears to contain {f['text']}.", "warn")
        return oscheck.describe(findings), oscheck.needs_typed_confirm(findings)

    def _refresh_prepare_card(self):
        """Words for the Step 2 card, per selected drive. The tone is an open door,
        not a push: a drive that looks unprepared may be somebody's storage drive, so
        the card states what UUI can do, says plainly that choosing another drive (or
        doing nothing) is fine, and never calls setup "needed".

        - nothing selected -> a gentle nudge to plug one in;
        - a protected drive -> says it will not be erased and drops the button;
        - an empty / unformatted removable drive -> an invitation with the filled
          button;
        - a drive that already holds files, or isn't removable USB -> the same offer,
          but it first says the drive may not be the one you want, and the button turns
          outlined so it doesn't pull the eye."""
        if not hasattr(self, "_prep_title"):
            return
        d = self.selected_drive
        show_detail = False
        if not d:
            self._prep_title.configure(text="Choose a drive to get started")
            self._prepare_prompt_msg.configure(
                text="Insert a USB drive, then choose it above. Nothing is changed until "
                     "you confirm.")
        elif d.get("protected"):
            self._prep_title.configure(text="This drive is protected")
            if d.get("protected") == "running":
                why = "It's the drive your system is running from, so UUI won't erase it."
            elif d.get("lock_only"):
                why = (f"It has a {d.get('protected_by') or 'UUIDRV'} file in its main "
                       "partition, so UUI won't erase it.")
            else:
                why = "It holds an installed OS image, so UUI won't erase it."
            self._prepare_prompt_msg.configure(
                text=why + " Choose a different USB drive above.")
            if self._prepare_prompt_btn.winfo_manager() == "pack":
                self._prepare_prompt_btn.pack_forget()
        else:
            show_detail = True
            used = d.get("used_gb", 0) or 0
            has_files = self._drive_has_user_files(d)
            removable = bool(d.get("removable", True))
            findings = self._os_findings_cached(d)
            part_f = next((f for f in findings if f["kind"] == "partitions"), None)
            os_f = [f for f in findings if f["kind"] != "partitions"]
            self._prep_title.configure(text="This drive isn't set up for UUI")
            # Everything that suggests it may be the wrong drive, in one sentence:
            # an OS / encryption / image, the user's files, other (hidden) partitions.
            reasons = []
            if os_f:
                reasons.append("appears to contain " + ", ".join(f["text"] for f in os_f))
            if has_files:
                reasons.append("may already have files on it")
            if part_f:
                reasons.append(f"has {part_f.get('detail') or part_f['text']} that may hold files")
            if reasons:
                body_txt = reasons[0] if len(reasons) == 1 else (
                    ", ".join(reasons[:-1]) + " and " + reasons[-1])
                self._prepare_prompt_msg.configure(
                    text=f"This drive {body_txt}, so make sure it's the one you want. Setting "
                         "it up is optional - choose a different drive above if you'd "
                         "rather leave it as it is.")
            elif not removable:
                self._prepare_prompt_msg.configure(
                    text="This might not be a removable USB drive, so make sure it's the "
                         "one you want. Setting it up is optional - choose a different drive "
                         "above if you'd rather leave it as it is.")
            else:
                self._prepare_prompt_msg.configure(
                    text="Want to boot Linux distros from it? UUI can set it up. If this "
                         "drive isn't the one you want to use, choose another one above - nothing "
                         "changes until you confirm.")
            # Cheap scope (letters / mount point already in the drive dict): this runs
            # on every redraw. The Prepare window names every volume on the disk.
            words = disk_erase_words(d)
            if findings:
                warn = (f"Setting it up erases {words} - including what's listed above. "
                        "Copy anything you want to keep first.")
            elif has_files:
                warn = (f"Setting it up erases {words} ({used:.1f} GB of files on this "
                        "drive). Copy anything you want to keep first.")
            else:
                warn = f"Setting it up erases {words}."
            self._prep_warn.configure(text=warn)
            # Filled only for an empty removable drive; outlined otherwise.
            self._prepare_prompt_btn.set_quiet(has_files or not removable or bool(findings))
        if show_detail:
            if self._prep_detail.winfo_manager() != "pack":
                self._prep_detail.pack(fill="x", before=self._prep_btn_row)
        elif self._prep_detail.winfo_manager() == "pack":
            self._prep_detail.pack_forget()

    # Old name kept as an alias since a couple of call sites still use it.
    _update_create_state = _update_action_buttons

    def _update_download_btn_state(self):
        """Download ISO is hidden entirely unless a distro with a known,
        resolvable source (see distros.has_resolvable_source()) is picked
        AND the drive is already prepared - it writes straight onto the
        drive itself, there's no local file to Create from afterward, so
        an unprepared drive has nowhere for it to land. Hidden rather
        than just disabled: most distros (71/131) have no resolver at
        all, so a permanently-greyed-out button would be the common case
        rather than an edge case.

        Gated on winfo_manager(), not winfo_ismapped() - see the longer
        comment in _update_action_buttons() for why."""
        have_drive = bool(self.selected_drive and self.selected_drive.get("prepared"))
        _ok, _no = self._selected_download_distros()
        has_source = bool(_ok)
        if have_drive and has_source:
            self.download_btn.configure(
                text="Download ISO" if len(_ok) == 1 else f"Download {len(_ok)} ISOs")
            if self.download_btn.winfo_manager() != "pack":
                self.download_btn.pack(side="right", padx=(0, 6))
            # Stays usable while an ISO add/download runs: extra picks are queued.
            blocked = self._job_running and not self._job_accepts_queue
            self.download_btn.configure(state="disabled" if blocked else "normal")
        else:
            if self.download_btn.winfo_manager() == "pack":
                self.download_btn.pack_forget()

    # ── Distro combobox (filter-as-you-type, single field) ─────────────
    def _draw_search_icon(self, cv: tk.Canvas):
        """Magnifying-glass icon for the Step 2 search box - a drawn shape
        rather than a Unicode/emoji glyph in a Label, since the latter
        depends on the OS having a matching emoji font installed and can
        silently render as a blank "tofu" box if it doesn't.

        Rendered via _render_coverage/_coverage_to_photoimage (manual
        sub-pixel anti-aliasing, pure Tkinter) rather than the previous
        Pillow-based approach - same visual design, but Pillow was never
        actually installed by any of this app's three build scripts, so
        it silently fell back to the plain, jagged Canvas draw in every
        real build anyway. This way it's actually crisp everywhere,
        with nothing new to install or compile."""
        size = 16  # on-screen icon size, matches the Canvas widget's own size
        photo = _coverage_to_photoimage(
            _render_coverage(size, _make_search_icon_hit_test(size)),
            C["muted"], C["entry_bg"])
        # Keep a reference on the widget itself - PhotoImage has no other
        # owner and would otherwise get garbage-collected the moment this
        # method returns, leaving a blank canvas.
        cv._search_icon_img = photo
        cv.create_image(size // 2, size // 2, image=photo)

    def _find_distro_by_name(self, name: str):
        return next((d for d in distros.DISTROS if d.get("name") == name), None)

    def _filter_distro_list(self, event=None):
        if event is not None and event.keysym in ("Up", "Down", "Return", "Tab"):
            return
        query = self.distro_var.get().lower().strip()
        names = self._all_distro_names if not query else \
            [n for n in self._all_distro_names if query in n.lower()]
        self.distro_listbox.delete(0, END)
        for n in names:
            self.distro_listbox.insert(END, n)
        self._distro_list_names = names

    def _focus_distro_list(self, event=None):
        """Lets 'type to search, then press Down' hand off from the entry
        to the list."""
        if self._distro_list_names:
            self.distro_listbox.focus_set()
            self.distro_listbox.selection_clear(0, END)
            self.distro_listbox.selection_set(0)
            self.distro_listbox.activate(0)
        return "break"

    def _select_first_distro_match(self, event=None):
        if self._distro_list_names:
            self._apply_distro_selection(self._distro_list_names[0])

    def _on_distro_list_select(self, event=None):
        sel = self.distro_listbox.curselection()
        if not sel:
            self._update_download_btn_state()      # everything was deselected
            return
        # With several selected, show the one clicked last (the "active" row).
        try:
            active = self.distro_listbox.index("active")
        except Exception:
            active = sel[0]
        idx = active if active in sel else sel[0]
        if idx >= len(self._distro_list_names):
            return
        self._apply_distro_selection(self._distro_list_names[idx])
        self._update_download_btn_state()

    def _selected_download_distros(self):
        """(distros that can be downloaded automatically, names that can't) for the
        rows selected in Step 2; falls back to the single selected distro."""
        sel = self.distro_listbox.curselection()
        names = [self._distro_list_names[i] for i in sel if i < len(self._distro_list_names)]
        if not names and self.selected_distro:
            names = [self.selected_distro.get("name", "")]
        ok, no = [], []
        for n in names:
            d = self._find_distro_by_name(n)
            if d and distros.has_resolvable_source(n):
                ok.append(d)
            else:
                no.append(n)
        return ok, no

    def _grow_window_to_fit(self):
        """Called after anything that can add OR remove variable-height
        content below the fold - selecting a distro (which can reveal
        Step 4's persistence/VHD-size slider AND wrap its description
        onto a second line), toggling Windows To Go, switching between a
        prepared and not-yet-prepared drive (Boot Prep Options), etc.
        _autosize_to_content() at startup already reserves room for the
        tallest rows it knows about up front, but it can't know a
        specific distro's description length ahead of time, so this is
        the runtime backstop: re-measure and resize the window (and
        re-pin minsize) to match.

        Grows freely. Only shrinks back down if the window is still at
        the size *we* last auto-set it to (self._auto_size) - i.e. the
        user hasn't manually resized it since. That distinction matters:
        without it, going from a not-yet-prepared drive (taller, Boot
        Prep Options showing) to a prepared one (shorter) left the window
        stuck at the taller size, showing as stale blank space at the
        bottom of the Install tab - since content is packed from the top
        and this is deliberately the only widget allowed to change the
        window's outer size, that stale space could only ever be fixed
        here. Shrinking unconditionally would instead fight a manual
        resize the user made on purpose, so it's gated on that check."""
        self._sync_card_size()
        self.update_idletasks()
        req_w = self.winfo_reqwidth() + 4
        req_h = self.winfo_reqheight() + 4
        cur_w = self.winfo_width()
        cur_h = self.winfo_height()
        auto_w, auto_h = getattr(self, "_auto_size", (cur_w, cur_h))
        user_resized = (cur_w, cur_h) != (auto_w, auto_h)
        base_w = getattr(self, "_base_w", None)
        if base_w:
            req_w = base_w            # width stays at the smallest fitting size on every tab
        if user_resized:
            new_w, new_h = max(cur_w, req_w), max(cur_h, req_h)
        else:
            new_w, new_h = req_w, req_h
        if (new_w, new_h) != (cur_w, cur_h):
            self.geometry(f"{new_w}x{new_h}")
        self.minsize(req_w, req_h)
        self._auto_size = (new_w, new_h)

    def _apply_distro_selection(self, name: str):
        self.distro_var.set(name)
        match = self._find_distro_by_name(name)
        self.selected_distro = match
        self._apply_persist_mode(match)
        persist_type = match.get("persist", "NULL") if match else "NULL"
        if persist_type and persist_type != "NULL":
            self._step4_frame.pack(fill="x", pady=(0, 8))
        else:
            self._step4_frame.pack_forget()
        self._update_step3_label()
        self._update_distro_detail(match)
        # Picking a distro is what unlocks Step 3 (see
        # _update_step_gating()) - _update_action_buttons() covers that
        # plus download_btn's own visibility in one call.
        self._update_action_buttons()
        self._grow_window_to_fit()

    def _update_distro_detail(self, distro: dict | None):
        if not distro:
            self.distro_desc_lbl.configure(text="")
            self.distro_hp_link.configure(text="")
            self.distro_dl_link.configure(text="")
            self._distro_hp_url = ""
            self._distro_dl_url = ""
            return

        cat_label = distros.category_label(distro.get("cat", ""))
        desc = distro.get("description", "").strip()
        summary = f"[{cat_label}]  {desc}" if desc else f"Category: {cat_label}"
        self.distro_desc_lbl.configure(text=summary)

        hp = (distro.get("hp") or "").strip()
        self._distro_hp_url = hp if hp.lower().startswith(("http://", "https://")) else ""
        self.distro_hp_link.configure(
            text=f"\u2197 {distro.get('official') or distro['name']} Homepage" if self._distro_hp_url else "")

        dl = (distro.get("dl") or "").strip()
        self._distro_dl_url = dl if dl.lower().startswith(("http://", "https://")) else ""
        self.distro_dl_link.configure(text="\u2913 Download Page" if self._distro_dl_url else "")

    # ── Step 4: persistence slider (continuous, or fixed 8/16/32GB for
    # Debian-family distros) ────────────────────────────────────────────
    DEBIAN_PERSIST_STEPS_MB = [0, 8192, 16384, 32768]  # None, 8GB, 16GB, 32GB

    def _is_debian_family(self, distro: dict | None) -> bool:
        """Distros whose persistence uses the Debian live-boot
        persistence.conf overlay (a fixed-size ext4 image) rather than an
        arbitrary casper-rw/writable/MX-Persist/vtoycow raw file get
        static 8/16/32GB choices instead of a free slider.
        install.casper_label() is the actual code that decides the
        backend type at install time (currently: Debian Live, Raspberry
        Pi Desktop, Clonezilla, Kali Linux, Linux Mint Debian) - checking
        it directly here means this can't silently drift out of sync with
        the real install logic the way a separate guess at a distros.json
        field could."""
        if not distro:
            return False
        name = distro.get("name", "")
        if not name:
            return False
        return install.casper_label(name, "") == "persistence"

    # ── Windows-To-Go VHD size: reuses the Step 4 slider, but unlike
    # regular persistence (which can validly be "None"/0), a VHD has a
    # hard minimum it must be to hold a Windows install at all. 30 GB
    # is that floor (same size the original NSIS installer always used
    # unconditionally). This is applied automatically the moment a
    # Windows-On-VHD distro (distros.is_windows_on_vhd) is selected - see
    # _apply_persist_mode() - not via any user toggle. No ISO mount is
    # needed to show this floor; run_install_windows_to_go() still
    # re-checks against the actually-chosen edition's real size once the
    # ISO is mounted for the real install, and raises the request
    # further only if that ever exceeds 30 GB.
    WINTOGO_MIN_VHD_MB = 30000

    def _apply_persist_mode(self, distro: dict | None):
        """Reconfigures the Step 4 slider for whichever of three things
        the selected distro needs - called on every distro selection
        change (_apply_distro_selection), not on any user toggle:
          - Windows-On-VHD distros (distros.is_windows_on_vhd): the
            slider becomes a VHD-size control with a 30GB floor - see
            WINTOGO_MIN_VHD_MB above.
          - Debian-family distros (_is_debian_family): fixed 8/16/32GB
            persistence steps.
          - everything else: a free 0-32GB persistence slider, 0 = none.
        _wintogo_mode is stashed on self so _update_step4_label() and
        _start_install_job() don't each need to re-derive it."""
        self._wintogo_mode = distros.is_windows_on_vhd(distro)
        self._persist_stepped = False if self._wintogo_mode else self._is_debian_family(distro)

        if self._wintogo_mode:
            min_mb = self.WINTOGO_MIN_VHD_MB
            ceiling = max(65536, min_mb * 2)
            self.persist_scale.configure(from_=min_mb, to=ceiling, resolution=1, state="normal")
            self.persist_slider_var.set(min_mb)
            self.persist_mb_var.set(min_mb)
            gb = min_mb / 1024
            self.persist_lbl.configure(text=f"{min_mb} MB (~{gb:.0f} GB) minimum")
        elif self._persist_stepped:
            self.persist_scale.configure(from_=0, to=len(self.DEBIAN_PERSIST_STEPS_MB) - 1,
                                          resolution=1)
            self.persist_slider_var.set(0)
            self.persist_mb_var.set(0)
            self.persist_lbl.configure(text="None")
        else:
            self.persist_scale.configure(from_=0, to=32768, resolution=1)
            self.persist_slider_var.set(0)
            self.persist_mb_var.set(0)
            self.persist_lbl.configure(text="None")
        self._update_step4_label()

    def _update_step4_label(self):
        """Step 4's header text - swaps between the regular Ventoy
        persistence wording and Windows-To-Go's VHD-size wording
        depending on whether the selected distro is in the
        Windows-On-VHD category (distros.is_windows_on_vhd), since the
        same slider means something different in each case (see the
        widget's own comment)."""
        if getattr(self, "_wintogo_mode", False):
            eyebrow = "STEP 4  \u00b7  WINDOWS TO GO DISK SIZE"
            text = "Set the Windows To Go bootable VHD disk size."
        else:
            eyebrow = "STEP 4  \u00b7  PERSISTENCE (OPTIONAL)"
            text = "Set a persistent file size for storing changes."
        self.step4_head.eyebrow_lbl.configure(text=eyebrow)
        self.step4_lbl.configure(text=text)

    def _on_persist_slide(self, val):
        if self._persist_stepped:
            idx = max(0, min(len(self.DEBIAN_PERSIST_STEPS_MB) - 1, int(float(val))))
            mb = self.DEBIAN_PERSIST_STEPS_MB[idx]
        else:
            mb = self.persist_slider_var.get()
        self.persist_mb_var.set(mb)
        gb = mb / 1024
        self.persist_lbl.configure(text=f"{mb} MB (~{gb:.0f} GB)" if gb >= 1 else "None")

    # ── Step 3 label helper ─────────────────────────────────────────────
    def _update_step3_label(self):
        if self._downloading_iso:
            self.step3_lbl.configure(text="Downloading and adding...",
                                      fg=C["accent"])
            return
        pending = not bool(self.iso_path)
        pattern_hint = "ISO/ZIP"
        if self.selected_distro and self.selected_distro.get("pattern"):
            pattern_hint = self.selected_distro["pattern"].split(";")[0].strip()
        if pending:
            self.step3_lbl.configure(text=f"Browse to your {pattern_hint} file.",
                                      fg=C["warn"])
        else:
            self.step3_lbl.configure(text="Your ISO/ZIP file:", fg=C["text"])

    # ── Reset Steps 2/3/4 after a successful add ────────────────────────
    def _reset_install_steps(self):
        """Clears the distro (Step 2), ISO (Step 3), and persistence
        (Step 4) selections. Each add is a one-off pick for that
        particular ISO - without this, _start_install_job()'s on_done
        left selected_distro/iso_path/persist_mb_var holding the just-
        added distro's values, so the next Add silently reused the
        previous choices (and could even offer to write the same ISO
        again) instead of starting from a clean Step 2/3/4 the way a
        fresh add should."""
        self.selected_distro = None
        self.distro_var.set("")
        self.distro_listbox.selection_clear(0, END)
        self._filter_distro_list()
        self.iso_path = ""
        self.iso_lbl.configure(text="No ISO selected", fg=C["muted"])
        self._step4_frame.pack_forget()
        self.persist_mb_var.set(0)
        self._update_step3_label()
        self._update_distro_detail(None)
        self._update_create_state()

    # ── ISO browse ───────────────────────────────────────────────────────
    def _ci_glob(self, pattern: str) -> str:
        """Expands each letter in a glob pattern into a [lL] bracket
        class, e.g. "*.iso" -> "*.[iI][sS][oO]", so the file-picker's own
        filter matches a file regardless of case (ISOFILE.ISO, isofile.iso,
        IsoFile.Iso, ...).

        Windows-only no-op: NTFS/FAT filenames are already case-
        insensitive, so a plain "*.iso" filter already matches
        "FILE.ISO" there without any help - and worse, Windows' native
        file dialog doesn't support bracket-class globs at all, so
        passing one would make the filter match nothing instead of
        helping. Linux's Tk/GTK file chooser is the one that actually
        needs this - its filter is case-sensitive by default and does
        support bracket classes."""
        if IS_WINDOWS:
            return pattern
        return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in pattern)

    def browse_iso(self):
        if not self.show_all_iso_var.get() and self.selected_distro and self.selected_distro.get("pattern"):
            patterns = " ".join(self._ci_glob(p.strip())
                                 for p in self.selected_distro["pattern"].split(";") if p.strip())
            filetypes = [(f"{self.selected_distro['name']} files", patterns), ("All files", "*.*")]
        else:
            patterns = " ".join(self._ci_glob(p) for p in ("*.iso", "*.img"))
            filetypes = [("ISO images", patterns), ("All files", "*.*")]
        paths = filedialog.askopenfilenames(title="Select ISO file(s)", filetypes=filetypes)
        if not paths:
            return
        if isinstance(paths, str):
            paths = [paths]
        paths = list(paths)
        prepared = bool(self.selected_drive and self.selected_drive.get("prepared"))
        if prepared and ((self._job_running and self._job_accepts_queue) or self._multi_processing):
            # Something is already being added: don't start a second job - queue these.
            # They start by themselves when the current add finishes (_maybe_start_queue).
            added = self._queue_multi_files(paths, forced_distro=self.selected_distro,
                                             persist_mb=self._step4_persist_mb())
            if added and not self._multi_processing:
                self._auto_start_queue = True
            if added:
                self._show_toast(f"{added} file(s) queued - see the queue line under the progress bar.",
                                 kind="info")
            self.iso_lbl.configure(
                text=(f"{added} file(s) queued - they are added automatically after the current one"
                      if added else "Already queued, or already on the drive"),
                fg=C["muted"])
            return
        if len(paths) > 1:
            # Several files: they go straight into the Add Multiple queue, so
            # there is no need to know about that tab to add more than one ISO.
            if self.selected_drive and self.selected_drive.get("prepared"):
                # Open the tab FIRST so the queue is built while it is on screen -
                # exactly as when "Browse for files..." is clicked on that tab.
                self.switch_view("addmulti")
                self.update_idletasks()
                try:
                    added = self._queue_multi_files(paths, forced_distro=self.selected_distro,
                                                     persist_mb=self._step4_persist_mb())
                except Exception as exc:  # a Tk callback error would otherwise vanish silently
                    messagebox.showerror("UUI-Python", f"Could not queue the selected files: {exc}")
                    return
                if added:
                    self._multi_summary_lbl.configure(
                        text=f"{added} file(s) queued from the Install tab", fg=C["muted"])
                return
            messagebox.showinfo("UUI-Python",
                                "Prepare the drive first to add several ISOs at once. "
                                "Using only the first file you picked.")
            paths = paths[:1]
        self._select_iso_path(paths[0])

    def _queue_eta_text(self) -> str:
        """' - about 4m 10s left' for the files still to copy in this run, from the
        speed seen so far; downloads (size unknown until they start) are counted
        separately ('+ 2 downloads')."""
        try:
            now = time.monotonic()
            items = self._multi_queue
            cur = next((it for it in items if it.get("state") == "running"), None)
            cur_b = cur_t = 0.0
            remaining = 0.0
            if cur is not None and not cur.get("source_entry") and cur.get("size"):
                cur_b = cur["size"] * (cur.get("pct", 0) / 100.0)
                cur_t = now - cur.get("t0", now)
                remaining += cur["size"] - cur_b
            n_dl = 0
            for it in items:
                if it.get("state") != "queued" or it.get("needs_distro"):
                    continue
                if it.get("source_entry"):
                    n_dl += 1
                else:
                    remaining += int(it.get("size") or 0)
            done_b = getattr(self, "_multi_copy_bytes", 0) + cur_b
            done_t = getattr(self, "_multi_copy_secs", 0.0) + cur_t
            parts = []
            if remaining > 0 and done_t >= 3 and done_b >= 8 * 1024 * 1024:
                eta = install._format_eta(remaining / (done_b / done_t))
                if eta:
                    parts.append(f"about {eta} left")
            if n_dl:
                parts.append(f"+ {n_dl} download{'s' if n_dl != 1 else ''}")
            return ("  \u00b7  " + " ".join(parts)) if parts else ""
        except Exception:
            return ""

    def _update_queue_status(self):
        """One line under the progress bar, on every tab: what the queue is doing right now."""
        if not hasattr(self, "queue_row"):
            return
        items = getattr(self, "_multi_queue", [])
        waiting = [it for it in items if it.get("state") == "queued"]
        running_all = [it for it in items if it.get("state") == "running"]
        running = running_all[0] if running_all else None
        processing = getattr(self, "_multi_processing", False)
        if processing and len(running_all) > 1:
            n_done = self._multi_stats["ok"] + self._multi_stats["fail"]
            text = (f"Queue: adding {len(running_all)} at once - {n_done} done, "
                    f"{len(waiting)} waiting")
        elif processing and running:
            n_done = self._multi_stats["ok"] + self._multi_stats["fail"]
            text = (f"Queue: adding {running['name']} ({n_done + 1} of {n_done + 1 + len(waiting)})"
                    + self._queue_eta_text())
        elif processing and waiting:
            text = f"Queue: {len(waiting)} waiting"
        elif waiting and self._job_running and self._job_accepts_queue:
            text = (f"{len(waiting)} file(s) queued - they are added automatically "
                    "after the current one")
        elif waiting:
            text = f"{len(waiting)} file(s) in the queue - not started yet"
        else:
            text = ""
        # The line itself always stays; only the text comes
        # and goes, so the window height doesn't jump.
        self.queue_lbl.configure(text=text)

    def _step4_persist_mb(self) -> int:
        """The Step 4 persistence size, but only when Step 4 is actually showing."""
        try:
            if self._step4_frame.winfo_manager() == "pack":
                return int(self.persist_mb_var.get())
        except Exception:
            ignored()
        return 0

    def _maybe_start_queue(self, rc: int):
        """After a single ISO add: run the files queued meanwhile. Only if they were queued
        during this add (so an old, never-started Add Multiple queue isn't launched by surprise)."""
        if not self._auto_start_queue:
            return
        self._auto_start_queue = False
        if not any(it["state"] == "queued" for it in self._multi_queue):
            return
        if rc != 0:
            self._show_toast("The queued files were not started because the last add didn't finish. "
                             "Open Add Multiple to run them.", kind="warn")
            return
        self._process_multi_queue()

    def _select_iso_path(self, path: str):
        self.iso_path = path
        name = Path(path).name
        self.iso_lbl.configure(text=name, fg=C["success"])
        if not self.selected_distro:
            match = distros.match_distro_by_filename(name)
            if match:
                self._apply_distro_selection(match["name"])
        self._update_step3_label()
        self._update_create_state()

    # Download ISO: fetches straight to the drive - resolves
    # iso_sources.json's entry for the selected distro to a live URL
    # (iso_resolver.py), streams it directly into <drive>/UUI/<category>/,
    # and records it in Installed.txt/persistence/ventoy.json itself
    # (install.run_download_iso ends with the same _finalize_install_entry
    # Browse+Create uses) - so there's nothing left for Create to do
    # afterward for this ISO.
    def do_download_iso(self):
        if not self.selected_drive:
            messagebox.showwarning("UUI-Python", "Please select a USB drive first (Step 1).")
            return
        if not self.selected_drive.get("prepared"):
            messagebox.showwarning(
                "UUI-Python",
                "Prepare/Update the drive first (Step 1) before downloading a distro onto it.")
            return
        _targets, _no_source = self._selected_download_distros()
        if (self._job_running and self._job_accepts_queue) or self._multi_processing:
            # A download/add is already running: queue these instead of starting a second job.
            if not _targets:
                messagebox.showwarning(
                    "UUI-Python",
                    "No automatic download source is configured for the selected distro.\n"
                    "Use Browse... instead, or the distro's Download Page link.")
                return
            self._queue_downloads(_targets, _no_source, while_busy=True)
            return
        if len(_targets) > 1:
            self._queue_downloads(_targets, _no_source)
            return
        d = self.selected_distro
        if not d:
            messagebox.showwarning("UUI-Python", "Please select a distro first (Step 2).")
            return
        if not distros.has_resolvable_source(d.get("name", "")):
            messagebox.showwarning(
                "UUI-Python",
                f"No automatic download source is configured for {d['name']}.\n"
                "Use Browse... instead, or the distro's Download Page link.")
            return
        if d["name"] in self._installed_distro_names():
            messagebox.showinfo(
                "Already on the drive",
                f"{d['name']} is already installed on this drive.\n\n"
                "Use Manage Installed to remove it first if you want to download it again.")
            return
        if not self._job_running:
            # Same idea as _start_install_job(): the download becomes a queue row, so it can
            # be stopped on its own and other adds can run beside it.
            self._queue_downloads([d], stay=True)
            return
        entry = distros.ISO_SOURCES[d["name"]]
        body = {
            "drive": self._drive_path_str(),
            "category": d.get("cat", "Linux-ISOs"),
            "distroName": d.get("name", ""),
            "persistMb": self.persist_mb_var.get(),
            "sourceEntry": entry,
            "forceReplace": False,
            "fingerprint": self._fp_for_pick(),
        }
        if not self._require_fingerprint(body):
            return
        # Step 3 still reads PENDING/"Browse to your..." at this point,
        # which reads as an outstanding instruction rather than "a
        # download is already under way" - swap it for the duration of
        # the job so it doesn't look like Step 3 is still waiting on the
        # user. Reverted in _after_download_iso() once the job finishes.
        self._downloading_iso = True
        self._update_step3_label()
        ev = threading.Event()
        body["cancelEvent"] = ev
        self._run_job(lambda q: install.run_download_iso(body, q), on_done=self._after_download_iso,
                      kind="add", cancel_event=ev, label=f"{d.get('name', 'ISO')} downloaded and added")

    def _after_download_iso(self, rc: int):
        self._downloading_iso = False
        if rc == 0:
            # Same reset as the regular Create/_after_install_job() path -
            # this is just another way an ISO gets added to the drive, so
            # Step 2/3/4 shouldn't behave differently afterward. There's no
            # iso_path for Create to point at, so the result is a toast, not
            # something that lingers in Step 3.
            self._show_toast("ISO downloaded and added to the drive.", kind="success")
            self._reset_install_steps()
        else:
            self._update_step3_label()
        self._maybe_start_queue(rc)
        if self._view_mode.get() == "manage":
            self.refresh_installed()

    # ── Create: two distinct actions sharing one button ─────────────────
    # Not-yet-prepared drive: Create's baseline job is just to format +
    # install the UUI/Ventoy bootloader - it does NOT also add a distro
    # unless one was already picked (see and_install below). Steps 2-4
    # are locked (see _update_step_gating()) until the drive comes back
    # prepared, so normally there's nothing to add yet anyway.
    # Already-prepared drive: Create becomes "Add ISO" and behaves
    # exactly as before - Steps 2/3 required, straight to
    # _start_install_job(), no prepare step involved.
    def do_create(self):
        if not self.selected_drive:
            messagebox.showwarning("UUI-Python", "Please select a USB drive first (Step 1).")
            return
        if self.selected_drive.get("prepared"):
            if not self.iso_path:
                messagebox.showwarning("UUI-Python", "Please browse to an ISO/ZIP file first (Step 3).")
                return
            self._start_install_job()
        else:
            # Fast path: Steps 2/3 are normally locked on a blank drive
            # (see _update_step_gating()), but a distro+ISO can already
            # be sitting there from before this drive was selected (e.g.
            # switching from an already-prepared drive to a blank one
            # without clearing Step 2/3 first). Rather than silently
            # discarding that pick and forcing a second visit to Create
            # once prepare finishes, ask once whether to do both in one
            # confirmed step.
            and_install = bool(self.selected_distro and self.iso_path)
            self._prepare_drive(and_install=and_install)

    def _prepare_drive_dialog(self, d: dict, mode: str, installed=None, packaged=None,
                              and_distro: str = "", foreign_org: str = "") -> bool:
        """Show PrepareDriveDialog for `d`. True when the user confirmed; the chosen
        options are then in the shared vtoy_* variables (and remembered)."""
        dev = d.get("device") or d.get("path") or ""
        if IS_WINDOWS and d.get("unformatted") and d.get("phys_drive") not in (None, ""):
            dev = f"Disk {d.get('phys_drive')}"
        total = d.get("total_gb", 0) or 0
        label = (d.get("label") or "").strip()
        name = f"{dev}  \"{label}\"" if label else dev
        # Secure Boot support always starts at its default (on) - the choice is per
        # run, never carried over from a previous drive or session.
        self.vtoy_nosb_var.set(False)
        vars_ = {"nosb": self.vtoy_nosb_var, "fs": self.vtoy_fs_var,
                 "reserve": self.vtoy_reserve_var}
        if mode == "install":
            bits = [f"{total:.1f} GB" if total else ""]
            if not d.get("unformatted"):
                bits.append(f"{(d.get('used_gb', 0) or 0):.1f} GB used")
            os_warning, must_type = self._os_findings_now(d)
            dlg = PrepareDriveDialog(
                self, "install", name, "   \u00b7   ".join(b for b in bits if b), total, vars_,
                removable=bool(d.get("removable", True)), confirm_token="ERASE",
                unreadable=bool(d.get("unformatted")),
                os_warning=os_warning, must_type=must_type,
                erase_scope=drive_erase_scope(d, drive_mounted_roots(d)),
                install_note=(f"{and_distro} is added to the drive once it is prepared."
                              if and_distro else ""))
        else:
            if installed and packaged and installed != packaged:
                vt = f"Installed: {installed}   \u2192   Bundled: {packaged}"
            elif installed and packaged:
                vt = f"Installed: {installed} (already matches the bundled {packaged})"
            elif installed:
                vt = f"Installed: {installed}"
            elif packaged:
                vt = f"Version on drive could not be read.   Bundled: {packaged}"
            else:
                vt = ""
            note = (f"This updates only the Ventoy bootloader. The drive's {foreign_org}/ theme, "
                    "config and label are left as they are."
                    if foreign_org else "The UUI theme and config files are refreshed too.")
            dlg = PrepareDriveDialog(
                self, "update", name, "   \u00b7   ".join(b for b in (f"{total:.1f} GB" if total else "",) if b),
                total, vars_, version_text=vt, note_text=note,
                action_text=("Reinstall" if installed and packaged and installed == packaged
                             else "Update"))
        self.wait_window(dlg)
        if not dlg.result:
            return False
        if mode == "install":
            try:
                data = _load_persisted_settings()
                data["prep_fs"] = self.vtoy_fs_var.get()
                data["prep_reserve_gb"] = self.vtoy_reserve_var.get()
                _save_persisted_settings(data)
            except Exception:
                ignored()
        return True

    def _prepare_drive(self, and_install: bool = False):
        d = self.selected_drive
        if self._refuse_if_protected("Prepare"):
            return
        distro_name = self.selected_distro.get("name", "") if and_install and self.selected_distro else ""
        # The options window is the confirmation (it states that the drive will be erased and,
        # for a drive that isn't removable USB, asks for the device name to be typed).
        if not self._prepare_drive_dialog(d, "install", and_distro=distro_name):
            return
        action_desc = (f"erase, prepare, and install {distro_name} on this drive"
                       if and_install else "erase and prepare this drive")
        # Live re-verified confirm on Windows, same pattern as
        # do_wipe_disk()/do_reinstall_update() - re-query the disk right
        # now rather than trusting the last scan, and thread the
        # confirmed identity through to run_prepare() so it can re-check
        # again immediately before writing. Which helper to use depends
        # on whether the drive is still raw/unformatted (phys_drive, an
        # int) or already has a filesystem/letter. silent_if_usb: the
        # window above already asked; the disk is only asked about again
        # when it is NOT positively on a USB bus.
        expected_serial = ""
        phys_drive_gb = 0
        phys_drive_had_partitions = False
        if IS_WINDOWS:
            # Visible status-label feedback - see _busy_status()'s
            # docstring for why a cursor swap isn't reliable here.
            with self._busy_status("Verifying drive - please wait..."):
                phys = d.get("phys_drive")
                if isinstance(phys, int):
                    confirmed, expected_serial = self._confirm_exact_drive_windows(
                        phys, d.get("total_gb", 0), action_desc, silent_if_usb=True)
                    phys_drive_gb = d.get("total_gb", 0)
                    phys_drive_had_partitions = bool(d.get("has_partition_table", False))
                else:
                    confirmed, _disk_num, expected_serial = self._confirm_exact_drive_windows_by_letter(
                        self._drive_path_str(), d.get("disk_num", ""), action_desc,
                        silent_if_usb=True)
            if not confirmed:
                return
        on_done = (lambda rc: self._after_prepare_drive(rc, and_install=True)) if and_install \
            else self._after_prepare_drive
        self._run_prepare_job("install", on_done,
                               expected_serial=expected_serial,
                               phys_drive_gb=phys_drive_gb,
                               phys_drive_had_partitions=phys_drive_had_partitions)

    def _reserve_mb(self) -> str:
        """The 'Reserve (GB)' field (may be fractional) as the whole number of MB the engine expects."""
        try:
            gb = float(self.vtoy_reserve_var.get().strip() or "0")
        except ValueError:
            gb = 0.0
        return str(max(0, int(round(gb * 1024))))

    def _run_prepare_job(self, mode: str, on_done, expected_serial: str = "",
                          phys_drive_gb: float = 0, phys_drive_had_partitions: bool = False):
        d = self.selected_drive
        body = {
            "device": self._drive_path_str(),
            "phys_drive": d.get("phys_drive"),
            "mode": mode,
            "label": "UUI",
            "nosb": self.vtoy_nosb_var.get(),
            "fs": self.vtoy_fs_var.get(),
            "reserve_mb": self._reserve_mb(),
            # Threaded through to prepare.run_prepare()'s own last-second
            # re-check right before VTOYCLI runs - see prepare.py's module
            # docstring. Empty/0/False (the defaults) mean "caller didn't
            # verify" and the engine-side check is skipped rather than
            # refused, so callers that haven't been updated to confirm
            # first still work exactly as before.
            "expectedSerial": expected_serial,
            "phys_drive_gb": phys_drive_gb,
            "phys_drive_had_partitions": phys_drive_had_partitions,
            # The identity of the drive the user confirmed (see guard.py): the
            # worker re-verifies it - fail-closed, with or without a serial
            # number - right before it writes anything.
            "fingerprint": self._fp_for_drive(d),
        }
        if not self._require_fingerprint(body):
            # The Update/Reinstall checkbox is a momentary action: release it.
            self.reinstall_var.set(False)
            return
        self._run_job(lambda q: prepare.run_prepare(body, q), on_done=on_done,
                      kind="update" if mode == "update" else "prepare")

    def _after_prepare_drive(self, rc: int, and_install: bool = False):
        # refresh_drives() below re-applies the now-prepared drive, which
        # is what _update_step_gating() (called from _apply_selected_
        # drive() via _update_action_buttons()) uses to unlock Steps 2-4.
        # and_install=True is the do_create() fast path - a distro/ISO
        # was already picked, so chain straight into adding it instead of
        # making the user click Add ISO separately. Otherwise this is the
        # plain prepare-only case: nothing more to do until they pick one.
        self.refresh_drives(preserve_selection=True)
        if rc == 0:
            if and_install:
                self._start_install_job()
            else:
                self._log("Drive prepared. Select a distro (Step 2) to add one.")

    def _start_install_job(self):
        d = self.selected_distro
        category = d.get("cat", "Linux-ISOs") if d else "Linux-ISOs"
        distro_name = d.get("name", "") if d else ""
        if distros.is_windows_on_vhd(d):
            body = {
                "drive": self._drive_path_str(),
                "isoPath": self.iso_path,
                "category": category,
                "distroName": distro_name or Path(self.iso_path).stem,
                # 0 = auto-fit to the actual Windows image (see
                # wintogo.estimate_min_vhd_size_mb); a slider value smaller
                # than the chosen edition needs is raised by the engine.
                "vhdSizeMb": self.persist_mb_var.get(),
                "fingerprint": self._fp_for_pick(),
            }
            if not self._require_fingerprint(body):
                return
            self._run_job(
                lambda q: wintogo.run_install_windows_to_go(
                    body, q, ask_index_callback=self._ask_wim_index),
                on_done=self._after_install_job, kind="add")
            return
        body = {
            "drive": self._drive_path_str(),
            "isoName": Path(self.iso_path).name,
            "category": category,
            "distroName": distro_name,
            "persistMb": self.persist_mb_var.get(),
            "isoPath": self.iso_path,
            "forceReplace": False,
        }
        # A plain ISO/IMG add goes through the Add Multiple queue, like several files
        # picked with Browse always have: it shows as a row there, can be stopped on its
        # own, and runs alongside whatever else is queued. Anything else (no distro
        # picked, other file types, a job already running) keeps the single-job path.
        if (d and not self._job_running
                and Path(self.iso_path).suffix.lower() in (".iso", ".img", ".vhd", ".vhdx")):
            was_running = self._multi_processing
            added = self._queue_multi_files([self.iso_path], forced_distro=d,
                                             persist_mb=self._step4_persist_mb())
            if not added:
                messagebox.showinfo("UUI-Python",
                                    f"{Path(self.iso_path).name} is already queued or already on the drive.")
                return
            self._reset_install_steps()
            if not self._multi_processing:
                self._process_multi_queue()
            self._show_toast(
                ("Added to the queue - it starts as soon as a slot is free. " if was_running
                 else "Adding to the drive. ")
                + "Open Add Multiple to see it or stop it.", kind="info")
            return
        body["fingerprint"] = self._fp_for_pick()
        if not self._require_fingerprint(body):
            return
        ev = threading.Event()
        body["cancelEvent"] = ev
        self._run_job(lambda q: install.run_install(body, q), on_done=self._after_install_job,
                      kind="add", cancel_event=ev, label=f"{Path(self.iso_path).name} added")

    def _after_install_job(self, rc: int):
        """The 'add is done' step Create/_start_install_job() was
        missing - both its jobs used to finish with on_done=lambda rc:
        None, so Step 2 (distro), Step 3 (ISO), and Step 4 (persistence)
        just sat there holding the ISO that was already added. Reset
        them so the next Add starts clean, same as _after_download_iso()
        already does for the Download ISO path."""
        if rc == 0:
            self._reset_install_steps()
        if self._view_mode.get() == "manage":
            self.refresh_installed()
        self._maybe_start_queue(rc)

    def _ask_wim_index(self, images: list) -> "int | None":
        """Modal picker for which Windows edition (WIM/ESD image index) to
        apply. wintogo.py calls this from the WORKER thread, but Tk
        widgets can only be created/touched on the main thread - so this
        schedules the actual dialog via self.after(0, ...) and blocks the
        calling (worker) thread on a threading.Event until the main
        thread's dialog closes and sets it, rather than building the
        dialog directly here."""
        result = {"index": None}
        done = threading.Event()

        def _show_dialog():
            try:
                dlg = Toplevel(self)
                dlg.title("Choose a Windows edition")
                dlg.configure(bg=C["bg"])
                dlg.transient(self)
                dlg.grab_set()
                _heading(dlg, "WINDOWS IMAGE", "Choose an edition",
                         "This image contains more than one edition - choose which one "
                         "to install:", size=12, bg=C["bg"], wrap=380).pack(
                    padx=16, pady=(14, 8), anchor="w")
                listbox = tk.Listbox(dlg, width=50, height=min(8, len(images)))
                for idx, name in images:
                    listbox.insert(END, f"{idx}: {name}")
                listbox.selection_set(0)
                listbox.pack(padx=16, pady=(0, 10), fill="both", expand=True)

                def _ok():
                    sel = listbox.curselection()
                    if sel:
                        result["index"] = images[sel[0]][0]
                    dlg.destroy()
                    done.set()

                def _cancel():
                    dlg.destroy()
                    done.set()

                btn_row = tk.Frame(dlg, bg=C["bg"])
                btn_row.pack(pady=(0, 14))
                _primary_button(btn_row, "OK", _ok, size="md").pack(side="left", padx=4)
                _win_button(btn_row, "Cancel", _cancel, width=10).pack(side="left", padx=4)
                dlg.protocol("WM_DELETE_WINDOW", _cancel)
            except Exception:
                done.set()

        self.after(0, _show_dialog)
        done.wait()
        return result["index"]

    # Last-moment drive identity confirmation - Windows only. Re-queries
    # the disk right now rather than trusting whatever was in
    # self.selected_drive from the last scan, shows the user model/size/
    # serial/interface before anything destructive happens, and returns
    # the live serial so the caller can pass it through as
    # body["expectedSerial"] for run_wipe()/run_prepare()'s own re-check
    # right before they actually write - two checkpoints (here, and again
    # immediately before the write) since a job can sit in the queue for
    # a bit between this dialog closing and the worker thread picking it up.

    # Visible "please wait" indicator for the blocking WMI/PowerShell
    # round trips below - not a cursor="watch" change. On Windows, a
    # cursor swap only repaints once the OS processes a WM_SETCURSOR
    # message, which normally fires on mouse movement; since these calls
    # block the whole Tk event loop, the "watch" cursor could sit
    # un-rendered the entire time. drive_status_lbl's text, by contrast,
    # is a real Tk widget redraw - update_idletasks() reliably flushes it
    # to screen before the blocking call starts.
    def _busy_status(self, message: str):
        """Context manager: temporarily replaces drive_status_lbl's text
        with `message`, forces it to actually paint, and restores the
        previous text on exit (success or exception)."""
        lbl = self.drive_status_lbl
        prev_text = lbl.cget("text")

        class _Ctx:
            def __enter__(_self):
                lbl.configure(text=message)
                self.update_idletasks()
                return _self

            def __exit__(_self, *exc):
                lbl.configure(text=prev_text)
                self.update_idletasks()
                return False

        return _Ctx()

    # Default warning for the Windows "Confirm drive" window: the whole disk is erased.
    # "{disk}" is filled in with "DISK n" once the disk number is known.
    _DISK_ERASE_WARNING = ("EVERYTHING ON {disk} WILL BE PERMANENTLY ERASED, INCLUDING ANY "
                           "OTHER VOLUMES OR PARTITIONS ON IT. THIS CANNOT BE UNDONE.")

    def _confirm_exact_drive_windows(self, disk_num, cached_gb, action_desc,
                                      extra_lines=None,
                                      data_loss_warning=_DISK_ERASE_WARNING,
                                      silent: bool = False,
                                      silent_if_usb: bool = False):
        """Returns (confirmed, serial). serial is "" if the disk doesn't
        expose one (some USB bridge chips don't) - that no longer weakens the
        check: what the user confirms is pinned as a full fingerprint (disk
        number, size, model, serial/signature when exposed, bus, partition
        count) that is handed to the worker, which re-verifies it right before
        anything is written (see guard.check_target).

        silent: skip the interactive dialog (Update mode, nothing destructive).
        silent_if_usb: the caller already showed its own confirmation; only
        repeat the prompt when the disk is NOT positively on a USB bus
        (MSFT_Disk BusType, so a USB SSD in UASP mode - InterfaceType "SCSI" -
        counts as USB), so an internal disk is never waved through on the
        strength of the first dialog alone.
        The system disk / the disk UUI-Python runs from is refused outright for
        every action, including a silent Update."""
        if disk_num is None:
            return False, ""
        identity = drives._windows_disk_identity_by_index(disk_num)
        if identity is None:
            messagebox.showerror(
                "Could not verify drive",
                f"Could not re-check Disk {disk_num} right now. Refusing "
                "to proceed for safety - refresh the drive list and try again.")
            return False, ""
        if cached_gb and identity["size_gb"] and abs(identity["size_gb"] - cached_gb) > max(0.5, cached_gb * 0.05):
            messagebox.showerror(
                "Drive numbering changed",
                f"Disk {disk_num} is now {identity['size_gb']:.1f} GB, but "
                f"the drive you selected was {cached_gb:.1f} GB. The disk "
                "numbering appears to have shifted - refresh the drive "
                "list and try again.")
            return False, ""
        # What the user is confirming, pinned: handed to the worker.
        fp = guard.fingerprint_from_identity(identity, disk_num)
        prot = guard.target_protection_windows(disk_num, fp, erase=False)
        if prot in ("running", "unknown"):
            messagebox.showerror("Drive is protected",
                                 guard.PROTECTION_TEXT[prot] + "\n\nNothing was changed.")
            return False, ""

        def _accept():
            self.__dict__.setdefault("_confirm_fps", {})[str(disk_num)] = fp
            return True, identity["serial"]

        if silent:
            return _accept()
        if silent_if_usb and guard.identity_is_usb(identity):
            return _accept()
        bus = guard.identity_bus(identity)
        confirm_lines = list(extra_lines) if extra_lines else []
        confirm_lines += [
            f"Disk {disk_num}: {identity['model'] or '(unknown model)'}",
            "Size: " + f"{identity['size_gb']:.1f} GB"
            + (f"   Connection: {bus}" if bus else
               (f"   Interface: {identity['interface']}" if identity["interface"] else "")),
        ]
        if identity["serial"]:
            confirm_lines.append(f"Serial: {identity['serial']}")
        note = guard.identity_transport_note(identity)
        if note:
            confirm_lines.append("\n" + note)
        if data_loss_warning:
            data_loss_warning = data_loss_warning.replace("{disk}", f"DISK {disk_num}")
            confirm_lines.append(f"\n\u26a0 {data_loss_warning}")
        ok = messagebox.askyesno(
            "Confirm drive",
            f"About to {action_desc}:\n\n"
            + "\n".join(confirm_lines) +
            "\n\nIs this the correct drive?\n\nReady to Proceed?",
            icon="warning",
        )
        if not ok:
            return False, identity["serial"]
        return _accept()

    def _confirm_exact_drive_windows_by_letter(self, letter, cached_disk_num,
                                                action_desc, extra_lines=None,
                                                data_loss_warning=_DISK_ERASE_WARNING,
                                                silent: bool = False,
                                                precomputed=None,
                                                silent_if_usb: bool = False):
        """Same as _confirm_exact_drive_windows, but starting from a drive
        letter - resolves it to a physical disk index live first (never
        trusts disk_num captured at an earlier scan), then confirms that
        disk. Returns (confirmed, disk_num, serial).

        precomputed: optional (disk_num, identity) tuple already fetched
        via drives._windows_disk_identity_by_letter() - e.g. from a
        background thread run concurrently with some other independent
        blocking lookup (do_reinstall_update() runs this alongside
        installed_ventoy_version() that way, since neither depends on the
        other's result). The WMI query itself is thread-safe (no Tk
        state), but everything below it in this method shows message
        boxes and must stay on the main thread - so callers fetch on a
        worker thread, join, then call this with the result rather than
        this method spawning its own thread internally. Skips the live
        query entirely when supplied."""
        if precomputed is not None:
            disk_num, identity = precomputed
        else:
            disk_num, identity = drives._windows_disk_identity_by_letter(letter)
        if disk_num is None or identity is None:
            messagebox.showerror(
                "Could not verify drive",
                f"Could not re-check {letter} right now. Refusing to "
                "proceed for safety - refresh the drive list and try again.")
            return False, None, ""
        try:
            cached_num = int(cached_disk_num) if cached_disk_num not in (None, "") else None
        except (TypeError, ValueError):
            cached_num = None
        if cached_num is not None and cached_num != disk_num:
            messagebox.showerror(
                "Drive numbering changed",
                f"{letter} is now on Disk {disk_num}, but it was on Disk "
                f"{cached_num} when the drive list was last scanned. The "
                "disk numbering appears to have shifted - refresh the "
                "drive list and try again.")
            return False, None, ""
        confirmed, serial = self._confirm_exact_drive_windows(
            disk_num, 0, action_desc, extra_lines=extra_lines,
            data_loss_warning=data_loss_warning, silent=silent,
            silent_if_usb=silent_if_usb)
        if confirmed:
            fp = self.__dict__.get("_confirm_fps", {}).get(str(disk_num))
            if fp:
                self.__dict__.setdefault("_confirm_fps_by_letter", {})[_norm_letter(letter)] = fp
        return confirmed, disk_num, serial

    # ── Fingerprints of the drive the user confirmed (handed to the workers) ──
    def _fp_for_disk(self, disk_num):
        return self.__dict__.get("_confirm_fps", {}).get(str(disk_num))

    def _fp_for_letter(self, letter):
        return self.__dict__.get("_confirm_fps_by_letter", {}).get(_norm_letter(letter))

    def _fp_for_drive(self, d=None):
        """Fingerprint for a drive dict (Prepare/Wipe/OS image). Windows: the
        one captured by the confirm step; Linux: the one captured at scan time
        (it must still describe the device that is about to be written)."""
        d = d or self.selected_drive or {}
        if not IS_WINDOWS:
            fp = d.get("fp")
            device = str(d.get("device") or "")
            return fp if fp and str(fp.get("disk") or "") == device else None
        phys = d.get("phys_drive")
        if isinstance(phys, int):
            return self._fp_for_disk(phys)
        return self._fp_for_letter(d.get("device") or d.get("path") or "")

    def _fp_for_pick(self, d=None):
        """Fingerprint of the drive the user picked, for writes that don't erase
        anything (adding, downloading and removing ISOs, queue items, Windows on
        VHD). The workers check it right before they write and again before
        their final writes, and stop if the drive at that letter / mount point
        was swapped, reformatted or prepared again. Taken from the drive scan;
        on Windows, captured live only if the scan couldn't read it natively,
        and then only if it is still the disk the scan saw."""
        d = d or self.selected_drive or {}
        if not IS_WINDOWS:
            return self._fp_for_drive(d)
        fp = d.get("fp")
        dnum = str(d.get("disk_num") or "")
        if fp and dnum and str(fp.get("disk") or "") == dnum:
            return fp
        letter = str(d.get("device") or d.get("path") or "")[:2]
        try:
            live = guard.windows_fingerprint(letter=letter)
        except Exception:
            live = None
        if live and (not dnum or str(live.get("disk") or "") == dnum):
            return live
        return None

    def _require_fingerprint(self, body: dict) -> bool:
        """Never start a job that changes a drive without a record of exactly
        which drive the user confirmed - the worker would refuse it anyway."""
        if body.get("fingerprint"):
            return True
        messagebox.showerror(
            "UUI-Python",
            "UUI-Python couldn't identify this drive well enough to change it safely, so "
            "nothing was changed.\n\nRefresh the drive list and try again.")
        return False

    # ── Wipe Disk / Reinstall or Update: standalone buttons ─────────────
    # These run on their own the moment they're clicked (they don't wait
    # for Create, and don't need Step 2/3 filled in) - same as the
    # separate buttons in the original UUI.nsi dialog.
    def do_wipe_disk(self):
        if not self.selected_drive:
            messagebox.showwarning("UUI-Python", "Please select a USB drive first (Step 1).")
            return
        d = self.selected_drive
        if self._job_running or getattr(self, "_multi_processing", False):
            messagebox.showinfo("UUI-Python", "Another job is running. Try again when it has finished.")
            return
        if self._refuse_if_protected("Wipe Disk"):
            return
        ident = self._drive_path_str()
        # The window is the confirmation: which drive, what happens, a red button, and
        # (for a drive that isn't removable USB) ERASE typed.
        dev = d.get("device") or d.get("path") or ident
        label = (d.get("label") or "").strip()
        total = d.get("total_gb", 0) or 0
        used = d.get("used_gb", 0) or 0
        detail = "   \u00b7   ".join(b for b in (
            f"{total:.1f} GB" if total else "",
            f"{used:.1f} GB used" if used >= 0.05 else "") if b)
        os_warning, must_type = self._os_findings_now(d)
        dlg = EraseConfirmDialog(
            self, "WIPE DISK", "Wipe this drive?",
            f"{dev}  \"{label}\"" if label else dev, detail,
            f"Everything on {drive_erase_scope(d, drive_mounted_roots(d))} will be "
            f"irrecoverably erased, {ERASE_ALSO} (even hidden ones), and the disk is "
            "reformatted as one exFAT drive. This removes UUI and every ISO on it.",
            "Wipe drive", removable=bool(d.get("removable", True)), confirm_token="ERASE",
            os_warning=os_warning, must_type=must_type)
        self.wait_window(dlg)
        if not dlg.result:
            return
        # Live re-verified confirm on Windows (model/size/serial re-queried right now, not
        # trusted from the last scan). The returned serial is threaded through as
        # body["expectedSerial"] so run_wipe() can re-check it again immediately before
        # diskpart runs. Linux has no disk-numbering drift (ident is a stable /dev/sdX).
        # silent_if_usb: the window above already asked, so on a disk that is positively
        # on a USB bus the repeat dialog is skipped; any other bus still gets it.
        expected_serial = ""
        if IS_WINDOWS:
            with self._busy_status("Verifying drive - please wait..."):
                confirmed, _disk_num, expected_serial = self._confirm_exact_drive_windows_by_letter(
                    ident, d.get("disk_num", ""), "wipe and reformat this drive",
                    data_loss_warning=(
                        "EVERYTHING ON {disk} WILL BE IRRECOVERABLY ERASED, INCLUDING "
                        "ANY OTHER VOLUMES OR PARTITIONS ON IT (EVEN HIDDEN ONES), THEN "
                        "REFORMATTED AS EXFAT."),
                    silent_if_usb=True)
            if not confirmed:
                return
        # Labeled "USB" rather than "UUI" here - a freshly wiped drive
        # isn't a UUI drive yet, just a reformatted USB drive. Wipe Disk's
        # own tooltip says exactly this and nothing more ("reformats it
        # as plain storage") - it does NOT promise to reinstall UUI, so
        # _after_standalone_wipe() must stop there. Putting the bootloader
        # back on is what the separate "Update" checkbox
        # (do_reinstall_update) is for, complete with its own
        # confirmation dialog - auto-chaining into that here duplicated
        # it without asking.
        body = {"device": ident, "diskNum": d.get("disk_num", ""), "label": "USB", "fs": "exFAT",
                "expectedSerial": expected_serial,
                "fingerprint": self._fp_for_drive(d)}
        if not self._require_fingerprint(body):
            return
        # Remember which physical disk this was so it can be found again
        # (and re-selected) once the wipe has finished - see
        # _reselect_after_job().
        wiped = {"disk_num": str(d.get("disk_num") or ""),
                 "device": d.get("device") or "",
                 "letters": [str(x).upper() for x in (d.get("letters") or [])]}
        self._run_job(lambda q: wipe.run_wipe(body, q), kind="wipe",
                      on_done=lambda rc: self._after_standalone_wipe(rc, wiped))

    def _after_standalone_wipe(self, rc: int, wiped: dict | None = None):
        def _finished(found: bool):
            if rc == 0:
                self._log("Drive wiped and reformatted. You can use \"Prepare this drive\" to install UUI on it.")
                if not found:
                    self._log("The wiped drive hasn't reappeared yet - re-select it from the "
                              "Step 1 list once it shows up.", "warn")
        if wiped:
            self._reselect_after_job(wiped, _finished)
        else:
            self.refresh_drives(preserve_selection=True)
            _finished(True)

    @staticmethod
    def _matches_wiped(d: dict, t: dict) -> bool:
        """Is scanned drive `d` the same physical disk as `t` (captured
        before the wipe)? Disk number first (stable across a reformat on
        Windows), then device path (stable /dev/sdX on Linux; on Windows
        it's the drive letter), then any shared drive letter."""
        if t.get("disk_num") and str(d.get("disk_num") or "") == t["disk_num"]:
            return True
        if t.get("device") and not IS_WINDOWS and d.get("device") == t["device"]:
            return True
        if t.get("device") and IS_WINDOWS and not d.get("disk_num") and d.get("device") == t["device"]:
            return True
        mine = {str(x).upper() for x in (d.get("letters") or [])}
        return bool(mine & set(t.get("letters") or []))

    def _reselect_after_job(self, target: dict, on_done=None, attempt: int = 0):
        """After a wipe the freshly formatted volume can take a few
        seconds to show up (new drive letter / auto-mount), so a single
        immediate rescan could miss it - leaving Step 1 with no drive (or a
        different one) selected. Rescans every 1.5s for up to ~20s until
        the same physical disk is back, then selects it explicitly."""
        max_attempts = 14
        if attempt == 0:
            self._reselecting = True
            try:
                drives.forget_ventoy_memory()    # the job changed what's on the drive
            except Exception:
                ignored()
            self._start_status_spinner("Re-detecting drive...")

        def worker():
            try:
                drive_list = drives.list_drives(all_drives=True)
                error = None
            except Exception as e:
                drive_list, error = [], str(e)

            def apply():
                found = None
                if error is None:
                    found = next((d for d in drive_list
                                  if not d.get("error") and self._matches_wiped(d, target)), None)
                if found is None and attempt < max_attempts - 1:
                    self.after(1500, lambda: self._reselect_after_job(target, on_done, attempt + 1))
                    return
                self._reselecting = False
                self._apply_drive_scan(drive_list, error, preserve_selection=True)
                if found is not None:
                    for i, d in enumerate(self._drives):
                        if self._matches_wiped(d, target):
                            self.drive_combo.current(i)
                            self._apply_selected_drive(d, refresh_manage=True)
                            break
                if on_done:
                    on_done(found is not None)

            self.after(0, apply)

        threading.Thread(target=worker, daemon=True).start()

    # ── Installed-bootloader readout (prepared drives) ─────────────────────
    _VTOY_VER_TTL_OK = 300      # seconds a successful read is trusted
    _VTOY_VER_TTL_FAIL = 20     # a failed read is retried sooner

    def _vtoy_ver_key(self, d: dict) -> tuple:
        return (d.get("device") or d.get("path") or "", d.get("total_gb"))

    def _set_vtoy_widgets(self, label: str, button: bool = False, reinstall: bool = False,
                          retry: bool = False):
        self.vtoy_ver_lbl.configure(text=label)
        for w, show, kw in ((self.reinstall_chk, button, {"anchor": "w", "pady": (3, 0)}),
                            (self.vtoy_reinstall_lbl, reinstall, {"anchor": "w", "pady": (1, 0)}),
                            (self.vtoy_retry_lbl, retry, {"anchor": "w", "pady": (1, 0)})):
            if show and not w.winfo_manager():
                w.pack(**kw)
            elif not show and w.winfo_manager():
                w.pack_forget()

    def _refresh_vtoy_version_ui(self, d: dict):
        """Show the bootloader version of the selected prepared drive. A cached read is
        used when fresh; otherwise it is read on a worker thread (never on the Tk
        thread, never while a job runs)."""
        key = self._vtoy_ver_key(d)
        ent = self._vtoy_ver_cache.get(key)
        if ent and time.time() < ent[1]:
            self._apply_vtoy_version_ui(d, ent[0])
            return
        busy = self._job_running or getattr(self, "_multi_processing", False)
        if busy:
            self._set_vtoy_widgets("Bootloader version:\nchecking after the current task")
            return
        self._set_vtoy_widgets("Checking bootloader\u2026")
        if key in self._vtoy_ver_inflight:
            return
        self._vtoy_ver_inflight.add(key)
        gen = self._vtoy_ver_gen

        def worker():
            try:
                installed = drives.installed_ventoy_version(d)
            except Exception:
                installed = None
            try:
                self.after(0, self._vtoy_ver_done, key, gen, installed)
            except Exception:
                ignored()            # window closed meanwhile

        threading.Thread(target=worker, daemon=True).start()

    def _vtoy_ver_done(self, key: tuple, gen: int, installed):
        self._vtoy_ver_inflight.discard(key)
        if gen != self._vtoy_ver_gen:
            return              # a job started meanwhile - the result may be stale
        ttl = self._VTOY_VER_TTL_OK if installed else self._VTOY_VER_TTL_FAIL
        self._vtoy_ver_cache[key] = (installed, time.time() + ttl)
        cur = self.selected_drive
        if cur and cur.get("prepared") and self._vtoy_ver_key(cur) == key:
            self._apply_vtoy_version_ui(cur, installed)

    def _apply_vtoy_version_ui(self, d: dict, installed):
        """Older than bundled: version + Update button. Same: version + "up to date" +
        the reinstall link. Newer: version + the reinstall link. Unreadable: no Update
        (it can't be confirmed there is a bootloader to update), a retry link, and the
        reinstall link for repair."""
        packaged = self.packaged_ventoy_ver
        cmp = _ventoy_cmp(installed, packaged)
        _prot = d.get("protected")
        blocked = bool(_prot == "running" or self._job_running
                       or getattr(self, "_multi_processing", False))
        if installed and (not packaged or (cmp is not None and cmp >= 0)):
            if not packaged:
                status = ""
            elif cmp == 0:
                status = "\n\u2713 up to date"
            else:
                status = f"\nnewer than bundled {packaged}"
            self._set_vtoy_widgets(f"Bootloader {installed}{status}", reinstall=True)
            self.vtoy_reinstall_lbl.configure(state="disabled" if blocked else "normal")
            return
        if installed and cmp is not None and cmp < 0:
            self._set_vtoy_widgets(f"Bootloader {installed}\n{packaged} available", button=True)
            self.reinstall_chk.configure(state="disabled" if blocked else "normal")
            return
        self._set_vtoy_widgets("Bootloader version\nunknown", reinstall=True, retry=True)
        self.vtoy_reinstall_lbl.configure(state="disabled" if blocked else "normal")
        self.vtoy_retry_lbl.configure(state="disabled" if blocked else "normal")

    def _retry_vtoy_version(self):
        d = self.selected_drive
        if not d or not d.get("prepared"):
            return
        self._vtoy_ver_cache.pop(self._vtoy_ver_key(d), None)
        self._refresh_vtoy_version_ui(d)

    def _start_update(self):
        """Update button / reinstall link: same flow the old Update checkbox started."""
        if self._job_running or getattr(self, "_multi_processing", False):
            return
        self.reinstall_var.set(True)
        self.do_reinstall_update()

    def do_reinstall_update(self):
        # Same as do_wipe_disk: only the check (True) transition should
        # fire the action; unchecking must be a no-op.
        if not self.reinstall_var.get():
            return
        if not self.selected_drive:
            messagebox.showwarning("UUI-Python", "Please select a USB drive first (Step 1).")
            self.reinstall_var.set(False)
            return
        d = self.selected_drive
        already_prepared = bool(d.get("prepared"))
        if self._refuse_if_protected("Update" if already_prepared else "Install",
                                      running_only=already_prepared):
            self.reinstall_var.set(False)
            return
        mode = "update" if already_prepared else "install"
        verb = "Update" if already_prepared else "Install"
        org = d.get("org_root")
        foreign = already_prepared and org and org != "UUI"
        if foreign:
            update_desc = (f"This updates only the Ventoy bootloader. The drive's "
                            f"existing {org}/ theme, config, and label are left as-is.")
        else:
            update_desc = "This updates the UUI theme/config and bootloader files."

        # These two calls are independent (version-on-drive vs. disk
        # identity) - nothing about one depends on the other's result.
        # Running them concurrently on worker threads (both are pure
        # subprocess I/O, no Tk state touched) instead of one after
        # another cuts the wall-clock wait roughly in half. Neither
        # thread shows any dialogs itself - _confirm_exact_drive_windows_
        # by_letter's own messagebox calls happen afterward, back on the
        # main thread, using the precomputed identity fetched here (see
        # that method's docstring for why the split is necessary:
        # messageboxes are main-thread-only, the WMI query itself isn't).
        #
        # drive_path_str is captured here, on the main thread, rather
        # than having _t_identity() call self._drive_path_str() itself:
        # this doesn't block (see the .is_alive() poll below), so
        # self.selected_drive could change while a worker thread runs
        # (e.g. the drive poller firing); reading it once avoids that race.
        drive_path_str = self._drive_path_str()
        results = {}
        # _stop_status_spinner() only cancels the animation - it doesn't
        # restore whatever drive_status_lbl said before (unlike the old
        # _busy_status() context manager, which restored on __exit__).
        # Captured here so _continue_reinstall_update() can put it back;
        # otherwise a cancelled confirm dialog would leave the label
        # stuck on "Verifying drive - please wait..." permanently.
        prev_status_text = self.drive_status_lbl.cget("text")

        def _t_version():
            if already_prepared:
                results["installed"] = drives.installed_ventoy_version(d)

        def _t_identity():
            if IS_WINDOWS:
                results["identity"] = drives._windows_disk_identity_by_letter(drive_path_str)

        self._start_status_spinner("Verifying drive - please wait...")
        t1 = threading.Thread(target=_t_version, daemon=True)
        t2 = threading.Thread(target=_t_identity, daemon=True)
        t1.start()
        t2.start()

        def poll():
            # Not self.after(0, ...)-driven like the drive scan - this
            # polls .is_alive() every 100ms instead, since there are two
            # threads to wait on rather than one worker function that
            # can just call back when it's done.
            if t1.is_alive() or t2.is_alive():
                self.after(100, poll)
                return
            self._stop_status_spinner()
            self._continue_reinstall_update(
                d, mode, verb, foreign, update_desc, already_prepared,
                drive_path_str, results, prev_status_text)

        self.after(100, poll)

    def _continue_reinstall_update(self, d, mode, verb, foreign, update_desc,
                                    already_prepared, drive_path_str, results,
                                    prev_status_text):
        """The rest of do_reinstall_update() - everything that used to run
        right after t1.join()/t2.join(). Split out into its own method so
        do_reinstall_update() can return immediately after kicking off the
        version/identity threads, instead of blocking the Tk main loop
        (and therefore the spinner, and the whole UI) until they finish."""
        self.drive_status_lbl.configure(text=prev_status_text)
        # Live re-verified confirm on Windows - see do_wipe_disk()/
        # _prepare_drive() for the same pattern. Update mode isn't
        # destructive to the data partition (only the small boot partition
        # is rewritten), so it uses silent=True: the disk-number re-check
        # still runs and still blocks on a mismatch, there's just no
        # separate "are you sure" dialog on top of the one shown below
        # (PrepareDriveDialog, with the installed/bundled versions) for
        # something that isn't actually erasing anything.
        expected_serial = ""
        confirmed = True
        if IS_WINDOWS:
            confirmed, _disk_num, expected_serial = self._confirm_exact_drive_windows_by_letter(
                drive_path_str, d.get("disk_num", ""),
                "" if already_prepared else "erase and prepare this drive",
                data_loss_warning=None if already_prepared else self._DISK_ERASE_WARNING,
                silent=already_prepared,
                precomputed=results.get("identity"),
                # A fresh install is followed by its own "ERASE ALL DATA" prompt
                # below, so on a disk that is positively on a USB bus this
                # dialog isn't repeated; any other bus still gets the full one.
                silent_if_usb=True)

        if not confirmed:
            self.reinstall_var.set(False)
            return
        # The window shows what is on the drive vs. bundled, what the action does, and the
        # Secure Boot (and, for a fresh install, filesystem / reserve) choices.
        if not self._prepare_drive_dialog(
                d, mode, results.get("installed"), self.packaged_ventoy_ver,
                foreign_org=(d.get("org_root") if foreign else "")):
            self.reinstall_var.set(False)
            return
        self._run_prepare_job(mode, self._after_standalone_prepare, expected_serial=expected_serial)

    def _after_standalone_prepare(self, rc: int):
        self.reinstall_var.set(False)
        self.refresh_drives(preserve_selection=True)

    # ── Job runner (shared by prepare / install / wipe / remove) ────────
    def _run_job(self, target, on_done=None, cancel_event=None, label="", kind=""):
        """cancel_event: a threading.Event the job checks (only the ISO copy and
        download honour it); label: what the finish card calls the job; kind: "add",
        "prepare", "update", "wipe", "osimage" or "remove" - picks the finish card's
        words and, for jobs with no percentage of their own, the progress line."""
        if getattr(self, "_multi_processing", False):
            # The queue owns the progress bar, log and drive while it runs; a
            # job started now would reset the bar (_clear_log) and fight the
            # queue for it.
            messagebox.showinfo("UUI-Python",
                                "The Add Multiple queue is running. Wait for it to finish "
                                "(or press Stop), then try again.")
            return
        if self._job_running:
            # One job at a time: they share one progress bar, log and finish card, and
            # the first to end would mark the app idle while the other still runs.
            messagebox.showinfo("UUI-Python",
                                "Another job is still running. Wait for it to finish "
                                "(or cancel it), then try again.")
            return
        self._clear_log()
        self._hide_result_banner()
        self._job_cancel = cancel_event
        self._job_label = label
        self._job_kind = kind
        self._job_progress_seen = False
        self._job_started = time.monotonic()
        self._cancelling = False
        if _JOB_INTRO.get(kind):
            self.progress_lbl.configure(text=_JOB_INTRO[kind])
        self._start_elapsed()
        job_q: "queue.Queue" = queue.Queue()
        self.create_btn.configure(state="disabled")
        self.wipe_btn.configure(state="disabled")
        self.reinstall_chk.configure(state="disabled")
        self.vtoy_reinstall_lbl.configure(state="disabled")
        self._vtoy_ver_gen += 1            # what is on the drive is about to change
        self._vtoy_ver_cache.clear()
        self._job_accepts_queue = cancel_event is not None
        self.download_btn.configure(state="normal" if self._job_accepts_queue else "disabled")
        self.browse_btn.configure(state="normal" if self._job_accepts_queue else "disabled")
        self._job_running = True
        self._update_action_buttons()   # keeps Add ISO / Wipe / Download locked for the whole job
        self._refresh_cancel_btn()

        def worker():
            try:
                target(job_q)
            except Exception as exc:
                job_q.put({"type": "error", "text": f"Unexpected error: {exc}"})
                job_q.put({"type": "done", "rc": 1})

        threading.Thread(target=worker, daemon=True).start()
        self._poll_job(job_q, on_done)

    def _start_elapsed(self):
        if self._elapsed_after is not None:
            try:
                self.after_cancel(self._elapsed_after)
            except Exception:
                ignored()
            self._elapsed_after = None
        if not self.elapsed_lbl.winfo_manager():
            self.elapsed_lbl.pack(side="right", padx=(8, 0))
        self._tick_elapsed()

    def _tick_elapsed(self):
        secs = int(max(0, time.monotonic() - self._job_started))
        self.elapsed_lbl.configure(text=f"{secs // 60}:{secs % 60:02d}")
        self._elapsed_after = self.after(1000, self._tick_elapsed)

    def _stop_elapsed(self):
        if self._elapsed_after is not None:
            try:
                self.after_cancel(self._elapsed_after)
            except Exception:
                ignored()
            self._elapsed_after = None
        if self.elapsed_lbl.winfo_manager():
            self.elapsed_lbl.pack_forget()

    @staticmethod
    def _progress_text(pct: int, label=None) -> str:
        """Text shown beside the bar: overall percentage first, then the
        current step's own label, e.g. "46%  Copying the system ... 55%".
        The first number is the whole job (what the bar shows); a number
        inside the label, if any, is that step only. Without a label it is
        just the overall percentage. If the label already contains the
        same percentage (e.g. "Applying image ... 45%" at 45%) it isn't
        repeated."""
        if not label:
            return f"{pct}%"
        if f"{pct}%" in label:
            return label
        return f"{pct}%  {label}"

    def _phase_from_log(self, text: str):
        """Jobs with no percentage of their own (prepare, update) get a plain-words phase
        in the progress line as their log reaches each stage."""
        if self._job_progress_seen or self._cancelling:
            return
        phase = _phase_for(getattr(self, "_job_kind", ""), text)
        if phase:
            self.progress_lbl.configure(text=phase)

    def _poll_job(self, job_q: "queue.Queue", on_done=None):
        try:
            while True:
                msg = job_q.get_nowait()
                t = msg.get("type")
                if t == "log":
                    self._log(msg.get("text", ""))
                    self._phase_from_log(msg.get("text", ""))
                elif t == "success":
                    self._log(msg.get("text", ""), "success")
                    self._phase_from_log(msg.get("text", ""))
                elif t == "warn":
                    self._log(msg.get("text", ""), "warn")
                elif t == "error":
                    self._log(msg.get("text", ""), "error")
                elif t == "progress":
                    self._job_progress_seen = True
                    pct = max(0, min(100, msg.get("pct", 0)))
                    self.progress_bar["value"] = pct
                    if not self._cancelling:      # keep the "Cancelling ..." text visible
                        self.progress_lbl.configure(text=self._progress_text(pct, msg.get("label")))
                elif t == "done":
                    rc = msg.get("rc", 1)
                    cancelled = (rc == install.CANCELLED_RC)
                    self.progress_bar["value"] = 100 if rc == 0 else self.progress_bar["value"]
                    self.progress_lbl.configure(
                        text="Done." if rc == 0 else ("Cancelled." if cancelled else f"Failed (exit {rc})."))
                    self._job_running = False
                    self._job_cancel = None
                    self._job_accepts_queue = False
                    self._cancelling = False
                    self._stop_elapsed()
                    self._refresh_cancel_btn()
                    self._update_create_state()
                    self._show_result_banner(rc, cancelled)
                    if on_done:
                        on_done(rc)
                    if self._close_after_job:
                        self.destroy()
                    return
        except queue.Empty:
            pass
        self.after(100, lambda: self._poll_job(job_q, on_done))

    # ── Manage / Remove ──────────────────────────────────────────────────
    def refresh_installed(self):
        self.installed_listbox.delete(0, END)
        self._installed_items = []
        self._installed_all = []
        self._update_search_count()
        if not self.selected_drive:
            return
        drive_root = drives.drive_root(self._drive_path_str())
        if not drive_root:
            return
        try:
            details = install.scan_installed_details(drive_root)
        except Exception as e:
            self._log(f"Could not scan installed distros: {e}", "error")
            return
        self._installed_all = details
        self._fill_installed_list()

    def _fill_installed_list(self, keep_selection=None):
        """(Re)draw the list in the chosen order. Sorted by name, each line is the
        file name with its folder after it, so the names line up alphabetically;
        sorted by category it's Folder\\file, grouping each folder together."""
        mode = getattr(self, "_installed_sort", "name")
        self._installed_all = install.sort_installed(self._installed_all, mode)
        query = self.installed_search_var.get() if hasattr(self, "installed_search_var") else ""
        # Remove acts on what's shown: a selected item the search hides is let go.
        self._installed_items = install.filter_installed(self._installed_all, query)
        self._update_search_count()
        self.installed_listbox.delete(0, END)
        keep = set(keep_selection or ())
        for i, entry in enumerate(self._installed_items):
            flag = "   *persist" if entry.get("persist") else ""
            if mode == "category":
                text = f"  {entry['installedLine']}{flag}"
            else:
                text = f"  {entry['filename']}   ({entry['category']}){flag}"
            self.installed_listbox.insert(END, text)
            if entry["installedLine"] in keep:
                self.installed_listbox.selection_set(i)

    def _build_installed_search(self, parent):
        """Search box: narrows the list to entries whose name or folder holds
        every word typed. Esc or the \u2715 clears it. Kept across refreshes and
        drive changes in this session, not saved."""
        box = tk.Frame(parent, bg=C["bg"])
        box.pack(side="left")
        tk.Label(box, text="Search", bg=C["bg"], fg=C["muted"],
                 font=UF(9)).pack(side="left", padx=(0, 4))
        self.installed_search_var = StringVar()
        ent = tk.Entry(box, textvariable=self.installed_search_var, width=18,
                       bg=C["entry_bg"], fg=C["text"], relief="solid", bd=1,
                       highlightthickness=0, font=UF(9), insertbackground=C["text"])
        ent.pack(side="left", ipady=1)
        self.installed_search_entry = ent
        self._search_clear = tk.Label(box, text="\u2715", bg=C["bg"], fg=C["muted"],
                                      font=UF(9), cursor="hand2", padx=3)
        self._search_clear.bind("<Button-1>", lambda e: self._clear_installed_search())
        ent.bind("<Escape>", lambda e: self._clear_installed_search())
        self._search_count = tk.Label(box, text="", bg=C["bg"], fg=C["muted"], font=UF(9))
        self._search_count.pack(side="left", padx=(6, 0))
        self.installed_search_var.trace_add("write", lambda *a: self._on_installed_search())
        _add_tooltip(ent, "Type part of a name or folder to show only matching items.")

    def _clear_installed_search(self):
        if self.installed_search_var.get():
            self.installed_search_var.set("")

    def _update_search_count(self):
        """'3 of 12' while a search narrows the list; 'No matches' when it hides
        everything; nothing otherwise."""
        if not hasattr(self, "_search_count"):
            return
        q = self.installed_search_var.get().strip()
        total, shown = len(self._installed_all), len(self._installed_items)
        if not q or not total:
            text = ""
        elif not shown:
            text = "No matches"
        else:
            text = f"{shown} of {total}"
        self._search_count.configure(text=text)

    def _on_installed_search(self):
        q = self.installed_search_var.get()
        if q.strip():
            if not self._search_clear.winfo_manager():
                self._search_clear.pack(side="left", before=self._search_count)
        else:
            self._search_clear.pack_forget()
        selected = [self._installed_items[i]["installedLine"]
                    for i in self.installed_listbox.curselection()
                    if i < len(self._installed_items)]
        self._fill_installed_list(keep_selection=selected)

    def _on_installed_sort(self, event=None):
        label = self.installed_sort_var.get()
        mode = next((k for k, v in self._sort_labels.items() if v == label), "name")
        if mode == self._installed_sort:
            return
        self._installed_sort = mode
        selected = [self._installed_items[i]["installedLine"]
                    for i in self.installed_listbox.curselection()
                    if i < len(self._installed_items)]
        self._fill_installed_list(keep_selection=selected)
        try:
            data = _load_persisted_settings()
            data["installed_sort"] = mode
            _save_persisted_settings(data)
        except Exception:
            ignored()

    def do_remove(self):
        sel = self.installed_listbox.curselection()
        entries = [self._installed_items[i] for i in sel if i < len(self._installed_items)]
        if not entries:
            messagebox.showwarning("UUI-Python", "Select one or more installed distros to remove.")
            return
        vol = drive_volume_name(self.selected_drive)
        if len(entries) == 1:
            prompt = (f"Remove {entries[0]['installedLine']} from {vol}?\n\nOnly this file "
                      "(and its persistence file, if it has one) is deleted. Your other ISOs "
                      "and files stay as they are.")
        else:
            names = "\n".join(f"  \u2022 {e['installedLine']}" for e in entries)
            prompt = (f"Remove these {len(entries)} items from {vol}?\n\n{names}\n\nOnly "
                      "these files (and their persistence files) are deleted. Your other ISOs "
                      "and files stay as they are.")
        if not messagebox.askyesno("UUI-Python", prompt):
            return
        # Removed sequentially through the same _run_job()/_poll_job() the
        # single-item path always used - one at a time by "installedLine"
        # identity (not listbox index, which would go stale as earlier
        # items are removed and the list shrinks). refresh_installed() only
        # runs once at the end rather than after every item, so the list
        # doesn't visibly reshuffle mid-batch.
        fp = self._fp_for_pick()
        if not self._require_fingerprint({"fingerprint": fp}):
            return
        # The whole batch goes to the drive it started on, checked against
        # the fingerprint taken now.
        self._remove_drive = self._drive_path_str()
        self._remove_fp = fp
        self._remove_queue = entries
        self._remove_next_selected()

    def _remove_next_selected(self):
        if not self._remove_queue:
            self._remove_drive = ""
            self._remove_fp = None
            self.refresh_installed()
            return
        entry = self._remove_queue.pop(0)
        body = {
            "drive": getattr(self, "_remove_drive", "") or self._drive_path_str(),
            "entry": entry["installedLine"],
            "removePersist": self.remove_persist_var.get(),
            "fingerprint": getattr(self, "_remove_fp", None),
        }
        self._run_job(lambda q: install.run_remove(body, q), kind="remove",
                       on_done=lambda rc: self._remove_next_selected())


SETTINGS_PATH = drives.PERSISTENT_DIR / "uui_settings.json"


def _load_persisted_settings() -> dict:
    """Best-effort read of a small JSON file in drives.PERSISTENT_DIR
    (%LOCALAPPDATA%\\UUI-Python on Windows, ~/.config/uui-python on Linux,
    or <exe folder>/uui_py_data in portable mode - see drives.py's
    _get_persistent_dir()). Currently holds
    disclaimer_dont_show_again and the Prepare options (an old
    concurrent_operations key is ignored); deliberately NOT used for tooltips_enabled or
    anything else that's fine staying session-only - see
    _set_tooltips_enabled()'s docstring for why that one stays in-memory
    only. Missing file, first run, or a corrupt/foreign JSON file all
    just fall back to {} rather than raising - this is a small
    convenience file, not something worth failing startup over."""
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_persisted_settings(data: dict):
    """Atomic best-effort save: write to a temp file in the same folder,
    flush it to disk, then os.replace() it over the real file. A crash,
    power loss or unplugged USB drive mid-write (portable mode) leaves
    either the old file or the new one, never a truncated one. Same
    folder matters: os.replace() is only atomic within one filesystem."""
    tmp_path = SETTINGS_PATH.with_name(SETTINGS_PATH.name + ".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, SETTINGS_PATH)
        drives.reclaim_ownership(SETTINGS_PATH)  # no-op unless elevated via sudo/pkexec
    except Exception:
        try:
            tmp_path.unlink()
        except Exception:
            ignored()


def _show_disclaimer_dialog() -> bool:
    """Shows the disclaimer before the main app opens on EVERY launch;
    Accept is required to continue. It is skipped only if the user
    previously ticked "Don't show this again" before accepting, which
    stores disclaimer_dont_show_again in SETTINGS_PATH. (The older
    disclaimer_accepted key is deliberately ignored.) The dialog stays
    short, with a "View full license" link to the full text
    (UUI-Copying.txt) rather than forcing a scroll-to-bottom read.

    Uses a separate, short-lived Tk() root, shown and destroyed before
    UUIApp() is created: Tkinter only wants one true Tk() root alive at
    a time, so this has to be sequential (show disclaimer -> destroy ->
    create the real app), not two windows coexisting.

    Styled with this app's plain-button convention (_win_button) to
    match the rest of the classic-installer look. Returns True if the
    user clicks Accept (or already accepted previously), False if they
    decline/close.
    """
    if _load_persisted_settings().get("disclaimer_dont_show_again"):
        return True

    _enable_dpi_awareness()
    root = tk.Tk(className="UUI-Python")
    _init_ui_scale(root)
    root.title("Universal USB Installer")
    # drives.BASE_DIR, not Path(__file__) - see UUIApp._load_header_logo()
    # for why plain __file__ silently fails to find bundled files on a
    # Nuitka onefile build.
    own_dir = drives.BASE_DIR
    # Same icon-setting approach as UUIApp._set_window_icon(): iconphoto()
    # from the PNG first (this dialog is short-lived, but it's still its
    # own separate dock/taskbar entry while it's up), then Windows-only
    # also iconbitmap(default=...) from the .ico - the default= keyword
    # is what actually reaches the taskbar on Windows, not just the
    # title bar; a plain positional iconbitmap(path) does not.
    try:
        png_path = own_dir / "images" / "uui.png"
        if png_path.is_file():
            root._icon_img = tk.PhotoImage(file=str(png_path))
            root.iconphoto(True, root._icon_img)
        if IS_WINDOWS:
            ico_path = own_dir / "images" / "uui.ico"
            if ico_path.is_file():
                root.iconbitmap(default=str(ico_path))
    except Exception:
        ignored()
    root.geometry("480x320")
    root.configure(bg=C["bg"])
    root.resizable(False, False)

    accepted = {"value": False}

    body = tk.Frame(root, bg=C["bg"])
    body.pack(fill="both", expand=True, padx=24, pady=20)

    _heading(body, "BEFORE YOU START", "Universal USB Installer - Disclaimer",
             size=13, bg=C["bg"]).pack(anchor="w")

    notice = (
        "This tool is provided as-is, with no warranty of any kind. "
        "By continuing, you accept full responsibility for any data "
        "loss or damage that may result from its use - including "
        "accidentally wiping the wrong drive.\n\n"
        "Universal USB Installer is free, open-source software. It "
        "bundles Ventoy, 7-Zip, mke2fs, dd, and wimlib, each under "
        "their own open-source license."
    )
    tk.Label(body, text=notice, bg=C["bg"], fg=C["text"], font=UF(10),
             justify="left", wraplength=430).pack(anchor="w", pady=(12, 0))

    license_path = own_dir / "UUI-Copying.txt"
    if license_path.is_file():
        def _show_license_text():
            try:
                text = license_path.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                messagebox.showerror("License", f"Could not read license file:\n{e}")
                return

            win = Toplevel(root)
            win.title("UUI-Copying.txt")
            win.configure(bg=C["bg"])
            win.geometry("640x480")

            frame = tk.Frame(win, bg=C["bg"])
            frame.pack(fill="both", expand=True, padx=10, pady=10)

            scrollbar = tk.Scrollbar(frame)
            scrollbar.pack(side="right", fill="y")

            txt_widget = tk.Text(frame, wrap="word", bg=C["entry_bg"], fg=C["text"],
                                  font=UF(9), yscrollcommand=scrollbar.set,
                                  relief="flat", bd=0, padx=10, pady=10)
            txt_widget.insert("1.0", text)
            txt_widget.configure(state="disabled")
            txt_widget.pack(side="left", fill="both", expand=True)
            scrollbar.configure(command=txt_widget.yview)

            _win_button(win, "Close", win.destroy).pack(pady=(0, 10))
            win.transient(root)
            win.grab_set()

        link = tk.Button(
            body, text="View full license (UUI-Copying.txt)",
            bg=C["bg"], fg=C["accent"], activeforeground=C["accent"],
            relief="flat", bd=0, highlightthickness=0, cursor="hand2",
            font=UF(9, "underline"), command=_show_license_text,
        )
        link.pack(anchor="w", pady=(10, 0))

    btn_row = tk.Frame(body, bg=C["bg"])
    btn_row.pack(fill="x", side="bottom", pady=(20, 0))

    dont_show_var = tk.BooleanVar(root, value=False)
    tk.Checkbutton(
        body, text="Don't show this again", variable=dont_show_var,
        bg=C["bg"], fg=C["text"], selectcolor=C["bg"],
        activebackground=C["bg"], activeforeground=C["text"],
        font=UF(9), anchor="w", bd=0, highlightthickness=0,
    ).pack(anchor="w", pady=(10, 0))

    def _on_accept():
        accepted["value"] = True
        # Only remember the choice when the box is ticked; otherwise
        # nothing is written and the disclaimer shows again next launch.
        if dont_show_var.get():
            settings = _load_persisted_settings()
            settings["disclaimer_dont_show_again"] = True
            _save_persisted_settings(settings)
        root.destroy()

    _primary_button(btn_row, "Accept", _on_accept, size="md").pack(side="right")
    _win_button(btn_row, "Cancel", root.destroy).pack(side="right", padx=(0, 8))

    root.protocol("WM_DELETE_WINDOW", root.destroy)  # closing = decline

    # Resize to whatever the widgets actually need once laid out, so the
    # buttons can never end up clipped outside a stale fixed-size window
    # if a particular font/OS renders larger than the 480x320 default.
    root.update_idletasks()
    req_w = max(480, root.winfo_reqwidth() + 16)
    req_h = max(320, root.winfo_reqheight() + 16)
    req_w = min(req_w, root.winfo_screenwidth() - 40)
    req_h = min(req_h, root.winfo_screenheight() - 80)
    root.geometry(f"{req_w}x{req_h}")

    root.eval("tk::PlaceWindow . center")
    root.mainloop()

    return accepted["value"]


# ── Windows admin helpers ──────────────────────────────────────────────────────
def _is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _relaunch_as_admin() -> None:
    import ctypes
    params = " ".join(f'"{a}"' for a in sys.argv)
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
    if rc <= 32:
        messagebox.showwarning(
            "Elevation failed",
            f"UAC elevation failed (code {rc}). Try right-clicking and choosing "
            "'Run as administrator'.",
        )
    sys.exit(0)


def _is_root() -> bool:
    try:
        return os.geteuid() == 0
    except AttributeError:
        return False


def _relaunch_cmd() -> List[str]:
    """The argv to re-invoke this same running program with.

    PyInstaller --onefile builds set sys.executable to the frozen binary
    itself (not a separate interpreter), so re-running
    [sys.executable, *sys.argv[1:]] is correct there.

    Nuitka --onefile builds are different and need their own branch:
    sys.executable is unreliable under Nuitka onefile - it can point at
    the *temp-extracted* python3 interpreter inside this specific
    process's private onefile cache dir (e.g.
    /tmp/onefile_<pid>_<random>/python3), which is torn down as soon as
    this process exits and was never meant to be invoked directly (see
    https://github.com/Nuitka/Nuitka/issues/3672). Using it to relaunch
    produces exactly "env: '/tmp/onefile_.../python3': No such file or
    directory" the moment the original process goes away - e.g. right
    after os.execvp hands off to sudo/pkexec below. Nuitka's own docs
    recommend sys.argv[0] as the reliable way to locate "this onefile
    binary" - and since a Nuitka onefile binary is fully self-contained,
    it can just be re-executed directly with no interpreter in front of
    it, the same way the PyInstaller branch above does.

    Plain (unfrozen, non-Nuitka) execution needs the interpreter path
    plus the script path added explicitly, since sys.executable there is
    genuinely just the interpreter.
    """
    if getattr(sys, "frozen", False):
        return [sys.executable] + sys.argv[1:]
    if "__compiled__" in globals():
        return [os.path.abspath(sys.argv[0])] + sys.argv[1:]
    return [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]


def _relaunch_as_root_linux() -> None:
    """Re-exec the whole app as root, prompting for a password exactly once
    up front so nothing later in the session (drive prep, permission
    fixes, etc.) needs to ask again.

    Elevation strategy, in order:
      1. Cached/passwordless sudo (NOPASSWD rule or already-cached
         credentials) - silent, no dialog at all.
      2. pkexec - shows a native graphical password dialog. This is the
         important path for a desktop app: it works whether UUI was
         launched from a terminal or by double-clicking a desktop icon,
         since it doesn't depend on a controlling terminal the way sudo's
         own prompt does.
      3. Plain sudo - falls back to sudo's own TTY password prompt. Only
         useful if there's a controlling terminal (e.g. launched via
         `./uui_py` from a shell); if launched from a desktop icon with
         neither pkexec nor a cached sudo credential available, sudo has
         nowhere to prompt and will simply fail, same as it always would.

    os.execvp replaces this process outright in every case - there's no
    Python process left afterward to layer any additional prompting on
    top of sudo's/pkexec's own, and no risk of asking for the password
    twice.

    Both sudo and pkexec commonly reset $HOME to /root for the elevated
    process (sudo does this by default via the "always_set_home" sudoers
    setting even when -E is passed; pkexec always does it). Tk/X11 look
    up the X authentication cookie at $XAUTHORITY, falling back to
    $HOME/.Xauthority if that's unset - so once $HOME becomes /root,
    that fallback silently points at a file that doesn't exist, the X11
    connection is refused, and Tk throws trying to open its root window.
    The practical symptom is exactly "enter password, then it instantly
    closes with no visible error" (there's no console attached to a
    desktop-launched binary to show one). The fix is to explicitly
    forward the real DISPLAY/XAUTHORITY values into the elevated
    process ourselves rather than relying on HOME-relative fallbacks.
    """
    has_sudo = bool(shutil.which("sudo"))
    has_pkexec = bool(shutil.which("pkexec"))

    if not has_sudo and not has_pkexec:
        messagebox.showerror(
            "Elevation tool not found",
            "UUI needs to run as root and requires sudo or pkexec to be "
            "installed.\n\nInstall one of them, or run UUI manually as root.",
        )
        sys.exit(1)

    cmd = _relaunch_cmd()

    # Capture the *current* (pre-elevation) DISPLAY/XAUTHORITY so we can
    # hand them to the elevated process explicitly, regardless of what
    # HOME gets reset to. If XAUTHORITY isn't set at all, fall back to
    # the conventional ~/.Xauthority path for the real (pre-elevation)
    # user - root can read it fine (root bypasses file permissions), the
    # problem is only ever locating it once HOME points at /root instead.
    display = os.environ.get("DISPLAY", "")
    xauth = os.environ.get("XAUTHORITY") or str(Path.home() / ".Xauthority")

    # Best-effort extra safety net: explicitly allow the root user to
    # connect to this X session. Harmless no-op if xhost isn't installed
    # (e.g. a minimal/Wayland-only system) or the session doesn't use X11.
    if display and shutil.which("xhost"):
        try:
            drives._run(["xhost", "+SI:localuser:root"], capture_output=True, timeout=3)
        except Exception:
            ignored()

    def _env_wrap(base_cmd: List[str]) -> List[str]:
        """Prefix a command with `env DISPLAY=... XAUTHORITY=...` so the
        elevated process gets the real values no matter how HOME/env
        gets reset by sudo or pkexec."""
        assignments = []
        if display:
            assignments.append(f"DISPLAY={display}")
        if xauth:
            assignments.append(f"XAUTHORITY={xauth}")
        if not assignments:
            return base_cmd
        return ["env"] + assignments + base_cmd

    # 1. Passwordless sudo (cached credentials or a NOPASSWD rule) - no
    #    dialog needed at all.
    if has_sudo:
        try:
            test = drives._run(["sudo", "-n", "true"], capture_output=True, timeout=3)
        except Exception:
            test = None
        if test is not None and test.returncode == 0:
            try:
                os.execvp("sudo", ["sudo", "-E"] + _env_wrap(cmd))
            except OSError:
                ignored()  # fall through to the other strategies below

    # 2. pkexec - native GUI password dialog, no controlling terminal
    #    required. Preferred over sudo's TTY prompt for a desktop app.
    if has_pkexec:
        try:
            os.execvp("pkexec", ["pkexec"] + _env_wrap(cmd))
        except OSError:
            ignored()  # fall through to plain sudo below

    # 3. Plain sudo - relies on sudo's own TTY prompt, exactly like the
    #    user typing `sudo ./uui_py` themselves in a terminal.
    if has_sudo:
        try:
            os.execvp("sudo", ["sudo"] + _env_wrap(cmd))
        except OSError as e:
            messagebox.showerror("Elevation failed", f"Could not run sudo: {e}")
            sys.exit(1)

    messagebox.showerror(
        "Elevation failed",
        "Could not elevate to root using pkexec or sudo.",
    )
    sys.exit(1)


def main():
    _enable_dpi_awareness()      # before any Tk window exists
    # Ask for elevation once, up front, the way YUMI Py does - so the person never
    # has to think about "Run as administrator" / sudo, and nothing that needs it
    # (reading raw disks for the "what's on this drive" check, looking inside
    # unmounted partitions, preparing / wiping) quietly fails or asks again later.
    # Windows: the built .exe already asks (--windows-uac-admin); this covers
    # running from source.
    if IS_WINDOWS and not _is_admin():
        if messagebox.askyesno(
                "Administrator required",
                "UUI needs Administrator privileges to prepare and wipe drives and to "
                "check what's on them.\n\nRestart as Administrator now?"):
            _relaunch_as_admin()
            return
        # Declined: carry on unelevated (copying ISOs to a prepared drive still works).
    elif not IS_WINDOWS and not _is_root():
        # Linux: always relaunch as root (cached sudo, else pkexec's own password
        # dialog, else sudo in the terminal). No UUI message first - pkexec / sudo
        # already say that elevated rights are being asked for.
        _relaunch_as_root_linux()
        return
    if not _show_disclaimer_dialog():
        sys.exit(0)
    app = UUIApp()
    app.mainloop()


if __name__ == "__main__":
    main()