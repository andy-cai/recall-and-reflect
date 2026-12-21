"""Launch Recall & Reflect locally and open it in your browser.

    python run.py
"""

import socket
import sys
import threading
import time
import webbrowser

if sys.version_info < (3, 10):
    sys.exit("Recall & Reflect needs Python 3.10 or newer (found "
             f"{sys.version.split()[0]}). Install a current Python from python.org; "
             "on Windows, delete the venv folder and run run.bat again.")

import urllib.request

import uvicorn

from app import config

HOST = config.HOST


def _ours(port: int) -> bool:
    """Is Recall & Reflect already serving on this port?"""
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/manifest.json", timeout=1.5) as r:
            return b"Recall" in r.read(4096)
    except Exception:
        return False


def _can_bind(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((HOST, port))
        return True
    except OSError:
        return False


def _pick_port(preferred: int) -> int:
    """The preferred port, or the next one that can be bound. Windows reserves
    shifting port ranges for Hyper-V/WSL/Docker (bind fails with WinError
    10013), and another program may simply hold the port."""
    for port in range(preferred, preferred + 30):
        if _can_bind(port):
            return port
    sys.exit(f"No free port between {preferred} and {preferred + 29}. "
             "Set RR_PORT to a free port and try again.")


def _open_browser(port: int) -> None:
    """Open the app once the server is actually listening, so a slow start
    never lands the browser on "refused to connect"."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((HOST, port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.3)
    else:
        return   # the server never came up; its error is in the console window
    webbrowser.open(f"http://{HOST}:{port}")


if __name__ == "__main__":
    if _ours(config.PORT):   # already running: just show it
        webbrowser.open(f"http://{HOST}:{config.PORT}")
        sys.exit(0)
    port = _pick_port(config.PORT)
    if port != config.PORT:
        print(f"Port {config.PORT} is not available on this machine; using {port} instead.")
        config.PORT = port   # set before app.main is imported, so reminders link to it
    threading.Thread(target=_open_browser, args=(port,), daemon=True).start()
    uvicorn.run("app.main:app", host=HOST, port=port, reload=False, log_level="info")
