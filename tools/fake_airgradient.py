#!/usr/bin/env python3
"""A fake AirGradient API for testing the alarm live, without real bad air.

Serves the same JSON shape as the real monitor on both the local path
(``/measures/current``) and the cloud path
(``/public/api/v1/locations/<id>/measures/current``). Values can be changed
while it runs:

    curl "http://localhost:8080/set?pm02_corrected=60"      # set any field(s)
    curl "http://localhost:8080/preset/orange"               # green/orange/red
    curl "http://localhost:8080/fail?count=6"                # next 6 requests 503

or with ``--scenario`` it cycles green -> orange -> red -> green on its own.

Point the alarm at it with:

    python airgradient_alarm.py --url http://localhost:8080/measures/current \
        --poll-interval 5 --warning-interval 20 -v
"""

from __future__ import annotations

import argparse
import itertools
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GREEN = {"pm02_corrected": 5.0, "rco2_corrected": 600, "tvocIndex": 100, "noxIndex": 1}
PRESETS = {
    "green": GREEN,
    "orange": {**GREEN, "rco2_corrected": 1200},
    "red": {**GREEN, "pm02_corrected": 80.0},
}


def base_payload() -> dict:
    """A realistic payload with placeholder identifiers."""
    return {
        "locationId": 0, "locationName": "Fake monitor", "locationType": "indoor",
        "latitude": None, "longitude": None,
        "pm01": 3, "pm02": 5, "pm10": 6, "pm01_corrected": 3, "pm02_corrected": 5.0,
        "pm10_corrected": 6, "pm003Count": 500, "atmp": 20.0, "rhum": 45, "rco2": 600,
        "atmp_corrected": 20.0, "rhum_corrected": 45, "rco2_corrected": 600, "wifi": -50,
        "timestamp": None, "serialno": "fake", "model": "fake", "firmwareVersion": "0",
        "tvoc": 50.0, "tvocIndex": 100, "noxIndex": 1,
        "batteryVoltage": None, "panelVoltage": None,
    }


class FakeState:
    def __init__(self):
        self._lock = threading.Lock()
        self.payload = base_payload()
        self.fail_remaining = 0

    def update(self, values: dict) -> dict:
        with self._lock:
            self.payload.update(values)
            return dict(self.payload)

    def snapshot(self) -> dict:
        with self._lock:
            payload = dict(self.payload)
        payload["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        return payload

    def take_failure(self) -> bool:
        with self._lock:
            if self.fail_remaining > 0:
                self.fail_remaining -= 1
                return True
            return False


def _coerce(value: str):
    if value.lower() in ("null", "none"):
        return None
    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            return value


def make_handler(state: FakeState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quieter than the default
            pass

        def _send(self, code: int, body: dict | str):
            data = (json.dumps(body) if isinstance(body, dict) else body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/")
            params = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            if path == "/measures/current" or (
                    path.startswith("/public/api/v1/locations/")
                    and path.endswith("/measures/current")):
                if state.take_failure():
                    self._send(503, {"error": "simulated failure"})
                else:
                    self._send(200, state.snapshot())
            elif path == "/set":
                self._send(200, state.update({k: _coerce(v) for k, v in params.items()}))
            elif path.startswith("/preset/") and path[len("/preset/"):] in PRESETS:
                self._send(200, state.update(PRESETS[path[len("/preset/"):]]))
            elif path == "/fail":
                state.fail_remaining = int(params.get("count", 1))
                self._send(200, {"fail_remaining": state.fail_remaining})
            else:
                self._send(404, {"error": "not found"})

    return Handler


def make_server(host: str = "127.0.0.1", port: int = 8080,
                state: FakeState | None = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(state or FakeState()))
    server.daemon_threads = True
    return server


def run_scenario(state: FakeState, step_seconds: float, stop: threading.Event) -> None:
    for name in itertools.cycle(["green", "orange", "red", "orange", "green"]):
        state.update(PRESETS[name])
        print(f"[scenario] now {name.upper()}", flush=True)
        if stop.wait(step_seconds):
            return


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--scenario", action="store_true",
                        help="cycle green/orange/red/orange/green automatically")
    parser.add_argument("--step", type=float, default=60.0,
                        help="seconds per scenario step (default 60)")
    args = parser.parse_args(argv)

    state = FakeState()
    server = make_server(args.host, args.port, state)
    print(f"Fake AirGradient on http://{args.host}:{args.port}/measures/current", flush=True)
    stop = threading.Event()
    if args.scenario:
        threading.Thread(target=run_scenario, args=(state, args.step, stop), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
