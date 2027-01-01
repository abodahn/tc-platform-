"""
TC Platform — entry point.

    python run.py

For developers; a server runs serve.py. Reads host/port from .env (defaults:
0.0.0.0:7000, or 127.0.0.1 when TC_DEBUG is on and TC_HOST is not set). Creates and seeds the
SQLite metadata database on first run. Never modifies existing T&C systems.
"""
import os

from app import create_app
from config import Config

app = create_app()
app.config["PUSH_DISPATCHER"] = True   # Web Push dispatcher (app/services/push.py)

if __name__ == "__main__":
    print("=" * 60)
    print("  TC Platform — T&C Digital Operations Platform")
    print(f"  Running on http://127.0.0.1:{Config.PORT}  (env={Config.ENV})")
    print(f"  Default login: {Config.ADMIN_USER} / (see .env)")
    print("=" * 60)
    # The debugger runs code for whoever reaches it: this PC only, unless TC_HOST says otherwise.
    host = "127.0.0.1" if Config.DEBUG and not os.getenv("TC_HOST") else Config.HOST
    app.run(host=host, port=Config.PORT, debug=Config.DEBUG)
