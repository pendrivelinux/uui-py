"""Record errors that the code deliberately ignores.

Many places catch an error and carry on on purpose: best-effort cleanup, a
drive that vanished mid-scan, a window that's already closed. Calling
ignored() in the except block (instead of `pass`) keeps that behavior but
notes what happened, so a real failure isn't invisible:

    try:
        risky()
    except OSError:
        ignored()

Each entry has the time, file:line, function and the error. Entries go to
errors.log in the app's data folder once set_log_file() has been called
(until then they wait in memory), and the latest ones are kept in memory for
diagnostics (recent()). Each spot is written at most MAX_PER_SITE times per
run, so a loop that fails every few seconds doesn't flood the file.

ignored() never raises: whatever goes wrong while recording is dropped.
Standard library only, and imports nothing from the app.
"""
import collections
import os
import sys
import threading
import time

MAX_PER_SITE = 3                  # entries written per code location per run
MAX_FILE_BYTES = 256 * 1024       # errors.log is rolled to errors.log.1 past this

_lock = threading.RLock()     # re-entrant: _chown may itself call ignored()
_counts = collections.Counter()   # (file, line) -> times seen this run
_recent = collections.deque(maxlen=50)
_pending = []                     # entries waiting for set_log_file()
_log_path = None
_chown = None


def ignored(note: str = "") -> None:
    """Record the exception being handled, then return. Call only inside an
    except block. `note` adds context, e.g. the drive or file involved."""
    try:
        exc = sys.exc_info()[1]
        frame = sys._getframe(1)
        code = frame.f_code
        site = (os.path.basename(code.co_filename), frame.f_lineno)
        with _lock:
            _counts[site] += 1
            n = _counts[site]
            if n > MAX_PER_SITE + 1:
                return
            what = f"{type(exc).__name__}: {exc}" if exc is not None else "(no exception)"
            if n == MAX_PER_SITE + 1:
                what = f"(happens repeatedly - not logging more from here this run) {what}"
            line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {site[0]}:{site[1]} "
                    f"{code.co_name}: {what}" + (f"  [{note}]" if note else ""))
            line = " ".join(line.split())          # one line, however long the message
            _recent.append(line)
            if _log_path is None:
                _pending.append(line)
                del _pending[:-200]
            else:
                _write([line])
    except BaseException:
        pass


def set_log_file(path, chown=None) -> None:
    """Start writing to `path` (and write what was recorded so far).
    `chown(path)` is called after creating the file - used when running
    elevated so the file belongs to the real user."""
    global _log_path, _chown
    try:
        with _lock:
            _log_path, _chown = str(path), chown
            if _pending:
                _write(_pending[:])
                _pending.clear()
    except BaseException:
        pass


def recent(limit: int = 20) -> list:
    """The latest recorded lines, oldest first (for diagnostics)."""
    try:
        with _lock:
            return list(_recent)[-limit:]
    except BaseException:
        return []


def _write(lines) -> None:
    # Caller holds _lock.
    try:
        new = not os.path.exists(_log_path)
        if not new and os.path.getsize(_log_path) > MAX_FILE_BYTES:
            os.replace(_log_path, _log_path + ".1")
            new = True
        with open(_log_path, "a", encoding="utf-8") as f:
            f.write("".join(l + "\n" for l in lines))
        if new and _chown is not None:
            _chown(_log_path)
    except BaseException:
        pass
