#!/usr/bin/env python3
"""Video Stabilizer — Mac desktop launcher (PyInstaller entrypoint).

Starts the Flask app (web_app) on a local port in a background thread,
opens it in the default browser once it's answering, and shows a small
Tk control window: status, "Open in browser", and "Quit".

Stdlib + Flask (via web_app) only. No extra dependencies.
Version is NOT 1.0 until Keith says the app is done / flawless.
"""
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

# Frozen apps: make sure our own directory / _MEIPASS is importable.
if getattr(sys, "frozen", False):
    _here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    if _here not in sys.path:
        sys.path.insert(0, _here)

import web_app  # noqa: E402

VERSION = web_app.VERSION  # "0.1.0"
PREFERRED_PORT = int(os.environ.get("STABILIZER_PORT", "5003"))


def pick_free_port(preferred=PREFERRED_PORT):
    """Use the preferred port if free, else let the OS pick one."""
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", preferred))
        s.close()
        return preferred
    except OSError:
        s.close()
        s2 = socket.socket()
        s2.bind(("127.0.0.1", 0))
        port = s2.getsockname()[1]
        s2.close()
        return port


def wait_for_server(url, timeout=20):
    # Use the certifi-backed context helper for any HTTPS (none expected on
    # localhost, but keep the frozen-app guard consistent with web_app).
    for _ in range(int(timeout * 5)):
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


def main():
    # If the bundled ffmpeg won't run (missing dylibs etc.), fall back to a
    # system ffmpeg from PATH / Homebrew and say so in the status line.
    ffmpeg_used = web_app.ensure_working_ffmpeg()
    ffmpeg_ok = web_app.ffmpeg_works(ffmpeg_used)
    ffmpeg_note = ffmpeg_used if ffmpeg_ok else f"NOT WORKING: {ffmpeg_used}"

    port = pick_free_port()
    url = f"http://127.0.0.1:{port}/"

    from werkzeug.serving import make_server
    server = make_server("127.0.0.1", port, web_app.app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    # --- Tk control window -------------------------------------------------
    import tkinter as tk

    root = tk.Tk()
    root.title(f"Video Stabilizer v{VERSION}")
    root.geometry("420x210")
    root.resizable(False, False)

    status_var = tk.StringVar(
        value=f"Starting server on port {port}…\nffmpeg: {ffmpeg_note}")
    tk.Label(root, text=f"Video Stabilizer v{VERSION}",
             font=("Helvetica", 16, "bold")).pack(pady=(14, 4))
    tk.Label(root, textvariable=status_var, wraplength=390,
             justify="center").pack(pady=4)
    tk.Label(root, text=url, fg="#555555").pack()

    def open_browser():
        webbrowser.open(url)

    def quit_app():
        try:
            server.shutdown()
        except Exception:
            pass
        root.destroy()
        # Flask/werkzeug threads are daemons; exit the process cleanly.
        os._exit(0)

    btns = tk.Frame(root)
    btns.pack(pady=12)
    tk.Button(btns, text="Open in browser", command=open_browser,
              width=16).pack(side="left", padx=6)
    tk.Button(btns, text="Quit", command=quit_app, width=10).pack(side="left", padx=6)
    root.protocol("WM_DELETE_WINDOW", quit_app)

    # Poll for readiness on Tk's main thread (no cross-thread UI updates).
    _checks = {"n": 0}

    def poll_ready():
        _checks["n"] += 1
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                ready = r.status == 200
        except Exception:
            ready = False
        if ready:
            status_var.set(
                f"Running — open your browser if it didn't open.\nffmpeg: {ffmpeg_note}")
            webbrowser.open(url)
        elif _checks["n"] < 100:  # ~20 s
            root.after(200, poll_ready)
        else:
            status_var.set(
                f"Server did not respond on {url}\nffmpeg: {ffmpeg_note}")

    root.after(300, poll_ready)
    root.mainloop()


if __name__ == "__main__":
    main()
