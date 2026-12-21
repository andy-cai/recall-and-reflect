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

import uvicorn

from app.config import HOST, PORT


def _open_browser() -> None:
    """Open the app once the server is actually listening, so a slow start
    never lands the browser on "refused to connect"."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((HOST, PORT), timeout=0.5):
                break
        except OSError:
            time.sleep(0.3)
    else:
        return   # the server never came up; its error is in the console window
    webbrowser.open(f"http://{HOST}:{PORT}")


if __name__ == "__main__":
    threading.Thread(target=_open_browser, daemon=True).start()
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False, log_level="info")
