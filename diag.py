"""Logging and crash diagnostics.

Every run writes a log to %LOCALAPPDATA%\\Recovery\\logs (or ~/.recovery/logs). If the tool
crashes, a diagnostic report (version, system, command, traceback, recent log lines) is
saved next to it so the user can attach it to a bug report. Nothing is ever uploaded.
"""
import logging
import os
import platform
import sys
import time
import traceback
from logging.handlers import RotatingFileHandler

VERSION = "2.0.0"
log = logging.getLogger("recovery")
log.addHandler(logging.NullHandler())       # library use (tests): stay quiet unless set up
log.propagate = False


def log_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".recovery")
    d = os.path.join(base, "Recovery", "logs")
    os.makedirs(d, exist_ok=True)
    return d


def setup_logging():
    if any(isinstance(h, RotatingFileHandler) for h in log.handlers):
        return os.path.join(log_dir(), "recovery.log")
    path = os.path.join(log_dir(), "recovery.log")
    try:
        h = RotatingFileHandler(path, maxBytes=5 << 20, backupCount=3, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
    except OSError:
        log.addHandler(logging.NullHandler())
    log.setLevel(logging.INFO)
    log.info("start v%s python %s %s args=%s", VERSION, platform.python_version(),
             platform.platform(), sys.argv[1:])
    return path


def write_report(exc, context=""):
    """Save a diagnostic report for an unexpected error; returns its path."""
    path = os.path.join(log_dir(), f"crash_{time.strftime('%Y%m%d_%H%M%S')}.txt")
    try:
        with open(os.path.join(log_dir(), "recovery.log"), encoding="utf-8", errors="replace") as f:
            recent = f.readlines()[-200:]
    except OSError:
        recent = []
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"Recovery tool v{VERSION} diagnostic report\n")
        f.write(f"time: {time.ctime()}\npython: {sys.version}\nos: {platform.platform()}\n")
        f.write(f"command: {sys.argv}\ncontext: {context}\n\n")
        f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
        f.write("\n--- recent log ---\n")
        f.writelines(recent)
    log.error("crash report written to %s", path)
    return path
