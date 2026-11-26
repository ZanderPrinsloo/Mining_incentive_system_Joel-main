"""Production entry point for the Joel Stoping Analysis dashboard.

Serves the Flask app with Waitress on all network interfaces so colleagues on the intranet can open
http://<server-hostname>:5005 in a browser. Pressing F5 in VS Code (run_web.py) uses Waitress too.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from waitress import serve

from web.app import app

HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "5005"))
THREADS = int(os.getenv("WEB_THREADS", "8"))

if __name__ == "__main__":
    print(f"Dashboard serving on http://{HOST}:{PORT}", flush=True)
    serve(app, host=HOST, port=PORT, threads=THREADS)
