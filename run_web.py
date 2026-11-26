import json
import os
import socket
import sys
import urllib.request

from config import settings


def port_in_use(host, port):
    """True if something already answers on host:port (Windows lets two servers share a port)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1" if host == "0.0.0.0" else host, port)) == 0


def is_this_dashboard(port):
    """True if the program on the port is this dashboard (same database), not another mine's."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
            return json.load(r).get("database_name") == settings.DB_NAME
    except Exception:
        return False


if __name__ == "__main__":
    port = settings.WEB_PORT
    if port_in_use(settings.WEB_HOST, port):
        if is_this_dashboard(port):
            sys.exit(f"This dashboard is already running on port {port}. Stop it first (Shift+F5).")
        # Another program (e.g. another mine's dashboard) has the port: use the next free one.
        busy = port
        while port_in_use(settings.WEB_HOST, port) and port < busy + 20:
            port += 1
        print(f"Port {busy} is used by another program, so this dashboard runs on port {port}.", flush=True)
    from waitress import serve
    from web.app import app
    # VS Code opens the browser when it sees this line (launch.json serverReadyAction).
    print(f" * Running on http://127.0.0.1:{port}", flush=True)
    serve(app, host=settings.WEB_HOST, port=port, threads=8)
