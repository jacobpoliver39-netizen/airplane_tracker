"""
Start both tiers: the internal tracker server on the loopback interface
and the public DMZ server, sharing a fresh random service token.

    python run_servers.py                 # DMZ on :8000, internal on 127.0.0.1:8001
    python run_servers.py --dmz-port 9000

Set JACOBSKY_API_KEY (and the same value as VITE_API_KEY for the
dashboard) to allow switching between live data and replays.
JACOBSKY_INTERNAL_TOKEN, if set, is used instead of a random token.
Settings can also go in a .env file next to this script (KEY=value
lines); variables already set in the shell take precedence.
Ctrl+C stops both.
"""

import argparse
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent / ".env"


def load_env_file(path=ENV_FILE, environ=os.environ):
    """Copy KEY=value lines from `path` into `environ` without
    overriding variables that are already set. Blank lines and lines
    starting with # are skipped; an optional `export ` prefix and
    matching surrounding quotes are removed. A missing file is ignored."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return

    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").lstrip()
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not name.isidentifier():
            raise ValueError(f"{path}:{number}: expected KEY=value")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        environ.setdefault(name, value)


def _stop_on_sigterm(signum, frame):
    # Treat `kill` like Ctrl+C, so both servers are stopped either way.
    raise KeyboardInterrupt


def main():
    # config reads the environment when imported, so load .env first.
    # Both happen here rather than at module level so that importing
    # this module (in tests) doesn't change the environment.
    load_env_file()
    import config

    signal.signal(signal.SIGTERM, _stop_on_sigterm)

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dmz-host", default="127.0.0.1")
    parser.add_argument("--dmz-port", type=int, default=8000)
    args = parser.parse_args()

    env = dict(os.environ)
    env["JACOBSKY_INTERNAL_TOKEN"] = config.INTERNAL_TOKEN or secrets.token_urlsafe(32)
    env["JACOBSKY_INTERNAL_URL"] = config.INTERNAL_URL

    uvicorn = [sys.executable, "-m", "uvicorn"]
    internal = subprocess.Popen(
        uvicorn + [
            "internal_server:app",
            "--host", config.INTERNAL_HOST,
            "--port", str(config.INTERNAL_PORT),
        ],
        env=env,
    )
    dmz = subprocess.Popen(
        uvicorn + [
            "dmz_server:app",
            "--host", args.dmz_host,
            "--port", str(args.dmz_port),
        ],
        env=env,
    )
    processes = {"internal": internal, "dmz": dmz}

    print(f"Internal server: {config.INTERNAL_URL} (token required)")
    print(f"DMZ server:      http://{args.dmz_host}:{args.dmz_port}")

    if not config.DMZ_API_KEY:
        print("JACOBSKY_API_KEY is not set: source switching is disabled")

    try:
        # Stop everything if either server exits.
        while all(process.poll() is None for process in processes.values()):
            time.sleep(0.5)

        for name, process in processes.items():
            if process.poll() is not None:
                print(f"The {name} server exited with code {process.returncode}")
    except KeyboardInterrupt:
        pass
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.terminate()

        for process in processes.values():
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    main()
