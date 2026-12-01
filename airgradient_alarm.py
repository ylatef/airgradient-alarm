#!/usr/bin/env python3
"""Audible alarm for an AirGradient air quality monitor.

Polls the AirGradient API (local or cloud) and sounds an alarm in the spirit
of a fire alarm:

* ORANGE (non-urgent): a short two-tone warning beep when a value first goes
  orange, repeated every ``--warning-interval`` seconds while it stays orange.
* RED (urgent): a continuous Temporal-Three (T3) alarm pattern for as long as
  any value is red.
* FAULT: if the monitor cannot be reached for ``--fault-after`` consecutive
  polls, a short chirp every ``--fault-interval`` seconds (like a smoke alarm
  with a flat battery), so a silent alarm is never mistaken for clean air.

Only the Python standard library is used, so the script can run on anything
from a Raspberry Pi to a Windows desktop.
"""

from __future__ import annotations

import argparse
import enum
import json
import logging
import math
import os
import queue
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Sequence

__version__ = "0.1.0"

log = logging.getLogger("airgradient_alarm")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Thresholds from AirGradient's documentation. A value strictly greater than
# "orange" is orange; strictly greater than "red" is red. "aliases" are
# alternative field names tried in order if the primary key is missing (the
# local API on some firmware versions uses different names to the cloud API).
DEFAULT_THRESHOLDS: dict[str, dict] = {
    "pm02_corrected": {"orange": 35.4, "red": 55.4, "label": "PM2.5",
                       "aliases": ["pm02Compensated"]},
    "rco2_corrected": {"orange": 1000, "red": 2000, "label": "CO2",
                       "aliases": ["rco2"]},
    "tvocIndex":      {"orange": 250,  "red": 400,  "label": "TVOC Index"},
    "noxIndex":       {"orange": 20,   "red": 100,  "label": "NOx Index"},
}

LOCAL_URL_TEMPLATE = "http://airgradient_{serial}.local/measures/current"
REMOTE_URL_TEMPLATE = (
    "https://api.airgradient.com/public/api/v1/locations/{location_id}/measures/current"
)

ENV_MODE = "AIRGRADIENT_MODE"
ENV_SERIAL = "AIRGRADIENT_SERIAL"
ENV_LOCATION_ID = "AIRGRADIENT_LOCATION_ID"
ENV_TOKEN = "AIRGRADIENT_TOKEN"
ENV_URL = "AIRGRADIENT_URL"

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class ConfigError(ValueError):
    """Raised for invalid or incomplete configuration."""


class FetchError(RuntimeError):
    """Raised when measurements cannot be fetched or parsed."""


class Level(enum.IntEnum):
    GREEN = 0
    ORANGE = 1
    RED = 2


@dataclass(frozen=True)
class Threshold:
    key: str
    label: str
    orange: float
    red: float
    aliases: tuple[str, ...] = ()

    def level_for(self, value: float) -> Level:
        if value > self.red:
            return Level.RED
        if value > self.orange:
            return Level.ORANGE
        return Level.GREEN


def _validate_identifier(name: str, value: str | None) -> str:
    if value is None or not str(value).strip():
        raise ConfigError(f"{name} is required")
    value = str(value).strip()
    if not _IDENTIFIER_RE.match(value):
        raise ConfigError(f"{name} may only contain letters, digits, '-' and '_'")
    return value


def build_url(mode: str | None, serial: str | None = None,
              location_id: str | None = None, token: str | None = None) -> str:
    """Build the measures URL for local (serial) or remote (location + token) access."""
    if mode == "local":
        serial = _validate_identifier("serial number", serial)
        return LOCAL_URL_TEMPLATE.format(serial=serial)
    if mode == "remote":
        location_id = _validate_identifier("location ID", location_id)
        if not token or not token.strip():
            raise ConfigError("an API token is required for remote access")
        query = urllib.parse.urlencode({"token": token.strip()})
        return REMOTE_URL_TEMPLATE.format(location_id=location_id) + "?" + query
    raise ConfigError("mode must be 'local' or 'remote'")


def redact(text: str) -> str:
    """Hide API tokens in URLs or messages before they are logged."""
    return re.sub(r"(token=)[^&\s'\"]+", r"\1***", text)


def load_thresholds(overrides: Mapping[str, Mapping | None] | None = None) -> dict[str, Threshold]:
    """Merge threshold overrides onto the defaults and validate the result.

    ``overrides`` maps a measurement key to a (partial) threshold dict. A value
    of ``None`` disables that measurement. New keys must supply orange and red.
    """
    merged: dict[str, dict] = {k: dict(v) for k, v in DEFAULT_THRESHOLDS.items()}
    for key, override in (overrides or {}).items():
        if override is None:
            merged.pop(key, None)
            continue
        if not isinstance(override, Mapping):
            raise ConfigError(f"threshold for {key!r} must be an object or null")
        merged.setdefault(key, {}).update(override)

    result: dict[str, Threshold] = {}
    for key, spec in merged.items():
        try:
            orange = float(spec["orange"])
            red = float(spec["red"])
        except KeyError as exc:
            raise ConfigError(f"threshold for {key!r} is missing {exc.args[0]!r}") from None
        except (TypeError, ValueError):
            raise ConfigError(f"thresholds for {key!r} must be numbers") from None
        if not (math.isfinite(orange) and math.isfinite(red)):
            raise ConfigError(f"thresholds for {key!r} must be finite")
        if orange >= red:
            raise ConfigError(f"orange threshold for {key!r} must be below red")
        aliases = spec.get("aliases", ())
        if isinstance(aliases, str) or not all(isinstance(a, str) for a in aliases):
            raise ConfigError(f"aliases for {key!r} must be a list of strings")
        result[key] = Threshold(key=key, label=str(spec.get("label", key)),
                                orange=orange, red=red, aliases=tuple(aliases))
    if not result:
        raise ConfigError("at least one measurement must be monitored")
    return result


def load_thresholds_file(path: str) -> dict[str, Threshold]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        raise ConfigError(f"cannot read thresholds file {path!r}: {exc}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"thresholds file {path!r} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError("thresholds file must contain a JSON object")
    return load_thresholds(data)


# ---------------------------------------------------------------------------
# Fetching and evaluating measurements
# ---------------------------------------------------------------------------

def fetch_measures(url: str, timeout: float = 10.0,
                   opener: Callable = urllib.request.urlopen) -> dict:
    """Fetch the current measures as a dict, raising FetchError on any failure."""
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "User-Agent": f"airgradient-alarm/{__version__}",
    })
    try:
        with opener(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise FetchError(f"HTTP {exc.code} from monitor") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise FetchError(redact(f"cannot reach monitor: {exc}")) from None
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise FetchError("monitor returned invalid JSON") from None
    # Some endpoints return a list of locations; take the first.
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        raise FetchError("monitor returned an unexpected payload")
    return data


@dataclass(frozen=True)
class Reading:
    key: str
    label: str
    value: float | None
    level: Level | None  # None when the value is unavailable

    def describe(self) -> str:
        if self.value is None:
            return f"{self.label}: n/a"
        return f"{self.label}: {self.value:g} ({self.level.name})"


def _extract_value(measures: Mapping, threshold: Threshold) -> float | None:
    for name in (threshold.key, *threshold.aliases):
        value = measures.get(name)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            return number
    return None


def evaluate(measures: Mapping, thresholds: Mapping[str, Threshold]) -> list[Reading]:
    readings = []
    for threshold in thresholds.values():
        value = _extract_value(measures, threshold)
        level = None if value is None else threshold.level_for(value)
        readings.append(Reading(threshold.key, threshold.label, value, level))
    return readings


def overall_level(readings: Iterable[Reading]) -> Level:
    levels = [r.level for r in readings if r.level is not None]
    return max(levels, default=Level.GREEN)


# ---------------------------------------------------------------------------
# Alarm state machine (pure logic, no I/O, driven by an injected clock)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Actions:
    urgent: bool = False   # urgent alarm should be sounding
    warn: bool = False     # play one warning beep now
    fault: bool = False    # play one fault chirp now


class AlarmController:
    """Decide what to sound given a stream of levels and fetch failures.

    * Escalation is immediate; de-escalation requires ``clear_after``
      consecutive lower readings (stops flapping near a threshold).
    * Entering ORANGE beeps immediately, then every ``warning_interval`` s.
    * RED keeps the urgent alarm on continuously.
    * After ``fault_after`` consecutive fetch failures the alarm enters FAULT:
      the urgent alarm is silenced and a chirp sounds every ``fault_interval``
      seconds. ``fault_after=0`` disables fault chirps entirely.
    """

    def __init__(self, warning_interval: float = 300.0, clear_after: int = 2,
                 fault_after: int = 5, fault_interval: float = 600.0):
        if warning_interval <= 0:
            raise ConfigError("warning interval must be positive")
        if clear_after < 1:
            raise ConfigError("clear-after must be at least 1")
        if fault_after < 0 or fault_interval <= 0:
            raise ConfigError("fault settings must be non-negative / positive")
        self.warning_interval = warning_interval
        self.fault_after = fault_after
        self.fault_interval = fault_interval
        self._recent: deque[Level] = deque(maxlen=clear_after)
        self.level = Level.GREEN
        self.failures = 0
        self.in_fault = False
        self._last_warning: float | None = None
        self._last_fault: float | None = None

    def update(self, raw_level: Level, now: float) -> Actions:
        """Feed a successful reading's overall level."""
        self.failures = 0
        self.in_fault = False
        self._last_fault = None
        self._recent.append(raw_level)
        previous = self.level
        self.level = max(self._recent)

        if self.level is Level.RED:
            self._last_warning = None
            return Actions(urgent=True)
        if self.level is Level.ORANGE:
            entered = previous is not Level.ORANGE
            due = (self._last_warning is None
                   or now - self._last_warning >= self.warning_interval)
            if entered or due:
                self._last_warning = now
                return Actions(warn=True)
            return Actions()
        self._last_warning = None
        return Actions()

    def failure(self, now: float) -> Actions:
        """Record a failed fetch."""
        self.failures += 1
        if self.fault_after == 0 or self.failures < self.fault_after:
            # Transient failure: hold the current state.
            return Actions(urgent=self.level is Level.RED)
        if not self.in_fault:
            self.in_fault = True
            self.level = Level.GREEN
            self._recent.clear()
            self._last_warning = None
        if self._last_fault is None or now - self._last_fault >= self.fault_interval:
            self._last_fault = now
            return Actions(fault=True)
        return Actions()


# ---------------------------------------------------------------------------
# Sound
# ---------------------------------------------------------------------------

SAMPLE_RATE = 22050

# (frequency Hz or 0 for silence, duration s)
Pattern = Sequence[tuple[float, float]]
WARNING_PATTERN: Pattern = [(880, 0.25), (0, 0.05), (660, 0.45)]
# Temporal-Three: three 0.5 s tones separated by 0.5 s, then 1.5 s silence.
URGENT_PATTERN: Pattern = [(3100 / 3, 0.5), (0, 0.5), (3100 / 3, 0.5), (0, 0.5),
                           (3100 / 3, 0.5), (0, 1.5)]
FAULT_PATTERN: Pattern = [(2500, 0.08)]

SOUNDS = ("warning", "urgent", "fault")
_PATTERNS = {"warning": WARNING_PATTERN, "urgent": URGENT_PATTERN, "fault": FAULT_PATTERN}


def render_wav(path: str, pattern: Pattern, volume: float = 0.6,
               sample_rate: int = SAMPLE_RATE) -> None:
    """Write a mono 16-bit WAV of the given tone pattern."""
    fade = int(sample_rate * 0.005)  # 5 ms fade avoids clicks
    frames = bytearray()
    for freq, duration in pattern:
        n = int(sample_rate * duration)
        for i in range(n):
            if freq <= 0:
                sample = 0.0
            else:
                envelope = min(1.0, i / fade if fade else 1.0, (n - i) / fade if fade else 1.0)
                sample = volume * envelope * math.sin(2 * math.pi * freq * i / sample_rate)
            frames += struct.pack("<h", int(sample * 32767))
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(bytes(frames))


Player = Callable[[str], None]


def default_player(command: str | None = None) -> Player:
    """Return a blocking function that plays a WAV file on this platform."""
    if command:
        template = shlex.split(command, posix=os.name != "nt")
        if not any("{file}" in part for part in template):
            template.append("{file}")

        def play_custom(path: str) -> None:
            subprocess.run([p.replace("{file}", path) for p in template], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return play_custom

    if sys.platform == "win32":
        import winsound

        def play_windows(path: str) -> None:
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_NODEFAULT)
        return play_windows

    candidates = [["afplay"], ["pw-play"], ["paplay"], ["aplay", "-q"],
                  ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"]]
    for candidate in candidates:
        if shutil.which(candidate[0]):
            def play_external(path: str, _cmd=candidate) -> None:
                subprocess.run([*_cmd, path], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return play_external

    log.warning("no audio player found (tried afplay, pw-play, paplay, aplay, ffplay); "
                "falling back to the terminal bell")

    def play_bell(path: str) -> None:
        sys.stdout.write("\a")
        sys.stdout.flush()
    return play_bell


def prepare_sounds(directory: str, custom: Mapping[str, str | None] | None = None) -> dict[str, str]:
    """Return a path per sound name, rendering built-in WAVs unless overridden."""
    custom = custom or {}
    paths = {}
    for name in SOUNDS:
        if custom.get(name):
            if not os.path.isfile(custom[name]):
                raise ConfigError(f"{name} sound file not found: {custom[name]}")
            paths[name] = custom[name]
        else:
            paths[name] = os.path.join(directory, f"{name}.wav")
            render_wav(paths[name], _PATTERNS[name])
    return paths


class Sounder:
    """Plays sounds on a background thread so polling is never blocked.

    The urgent alarm loops until switched off; one-shot sounds requested while
    the urgent alarm is on are dropped (the urgent alarm supersedes them).
    """

    def __init__(self, sounds: Mapping[str, str], player: Player):
        self._sounds = dict(sounds)
        self._player = player
        self._urgent = threading.Event()
        self._stop = threading.Event()
        self._queue: queue.Queue[str] = queue.Queue(maxsize=4)
        self._thread = threading.Thread(target=self._run, name="sounder", daemon=True)
        self._thread.start()

    @property
    def urgent(self) -> bool:
        return self._urgent.is_set()

    def apply(self, actions: Actions) -> None:
        self.set_urgent(actions.urgent)
        if actions.warn:
            self.play("warning")
        if actions.fault:
            self.play("fault")

    def set_urgent(self, on: bool) -> None:
        if on and not self._urgent.is_set():
            log.info("urgent alarm ON")
            self._urgent.set()
        elif not on and self._urgent.is_set():
            log.info("urgent alarm OFF")
            self._urgent.clear()

    def play(self, name: str) -> None:
        try:
            self._queue.put_nowait(name)
        except queue.Full:
            log.debug("sound queue full; dropping %s", name)

    def close(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._urgent.clear()
        self._thread.join(timeout)

    def _safe_play(self, name: str) -> None:
        try:
            self._player(self._sounds[name])
        except Exception:  # never let a broken audio device kill the alarm
            log.exception("failed to play %s sound", name)
            self._stop.wait(1.0)

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._urgent.is_set():
                self._drain()
                self._safe_play("urgent")
                continue
            try:
                name = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if not self._urgent.is_set() and not self._stop.is_set():
                self._safe_play(name)

    def _drain(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def poll_once(fetch: Callable[[], dict], thresholds: Mapping[str, Threshold],
              controller: AlarmController, now: float) -> tuple[Actions, list[Reading] | None]:
    try:
        measures = fetch()
    except FetchError as exc:
        actions = controller.failure(now)
        log.warning("fetch failed (%d in a row): %s", controller.failures, exc)
        if controller.in_fault and actions.fault:
            log.error("monitor unreachable; FAULT chirp")
        return actions, None
    readings = evaluate(measures, thresholds)
    previous = controller.level
    actions = controller.update(overall_level(readings), now)
    summary = ", ".join(r.describe() for r in readings)
    if controller.level != previous:
        log.warning("level %s -> %s: %s", previous.name, controller.level.name, summary)
    else:
        log.debug("level %s: %s", controller.level.name, summary)
    if actions.warn:
        log.info("warning beep")
    return actions, readings


def run(fetch: Callable[[], dict], thresholds: Mapping[str, Threshold],
        controller: AlarmController, sounder: Sounder, poll_interval: float,
        stop: threading.Event, clock: Callable[[], float] = time.monotonic,
        max_polls: int | None = None) -> None:
    polls = 0
    while not stop.is_set():
        actions, _ = poll_once(fetch, thresholds, controller, clock())
        sounder.apply(actions)
        polls += 1
        if max_polls is not None and polls >= max_polls:
            break
        stop.wait(poll_interval)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Audible alarm for an AirGradient air quality monitor.",
        epilog=f"Settings can also come from the environment: {ENV_MODE}, {ENV_SERIAL}, "
               f"{ENV_LOCATION_ID}, {ENV_TOKEN}, {ENV_URL}. Prefer {ENV_TOKEN} or "
               "--token-file over --token, which is visible in the process list.")
    src = p.add_argument_group("monitor")
    src.add_argument("--mode", choices=["local", "remote"],
                     help="local (serial number) or remote (location ID + token); "
                          "inferred from the other options if omitted")
    src.add_argument("--serial", help="device serial number, for local access")
    src.add_argument("--location-id", help="location ID, for remote access")
    src.add_argument("--token", help="API token, for remote access")
    src.add_argument("--token-file", help="file containing the API token")
    src.add_argument("--url", help="full measures URL (overrides mode/serial/location)")
    src.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout, s (default 10)")

    alarm = p.add_argument_group("alarm")
    alarm.add_argument("--thresholds", metavar="FILE",
                       help="JSON file of threshold overrides (see thresholds.example.json)")
    alarm.add_argument("--poll-interval", type=float, default=60.0,
                       help="seconds between polls (default 60)")
    alarm.add_argument("--warning-interval", type=float, default=300.0,
                       help="seconds between warning beeps while orange (default 300)")
    alarm.add_argument("--clear-after", type=int, default=2,
                       help="consecutive lower readings needed to de-escalate (default 2)")
    alarm.add_argument("--fault-after", type=int, default=5,
                       help="consecutive fetch failures before fault chirps; 0 disables "
                            "(default 5)")
    alarm.add_argument("--fault-interval", type=float, default=600.0,
                       help="seconds between fault chirps (default 600)")

    snd = p.add_argument_group("sound")
    snd.add_argument("--warning-sound", metavar="WAV", help="custom warning sound")
    snd.add_argument("--urgent-sound", metavar="WAV", help="custom urgent sound (looped)")
    snd.add_argument("--fault-sound", metavar="WAV", help="custom fault chirp")
    snd.add_argument("--player-command",
                     help="command to play a WAV, with {file} as placeholder "
                          "(default: auto-detect)")

    misc = p.add_argument_group("testing and logging")
    misc.add_argument("--once", action="store_true",
                      help="fetch once, print readings and exit with 0/1/2 for "
                           "green/orange/red, 3 on error; no sound")
    misc.add_argument("--test-sound", choices=SOUNDS, help="play a sound and exit")
    misc.add_argument("--log-file", help="also log to this file")
    misc.add_argument("-v", "--verbose", action="store_true", help="log every reading")
    misc.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def resolve_url(args: argparse.Namespace, env: Mapping[str, str] = os.environ) -> str:
    url = args.url or env.get(ENV_URL)
    if url:
        return url
    serial = args.serial or env.get(ENV_SERIAL)
    location_id = args.location_id or env.get(ENV_LOCATION_ID)
    token = args.token
    if not token and args.token_file:
        try:
            with open(args.token_file, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError as exc:
            raise ConfigError(f"cannot read token file: {exc}") from None
    token = token or env.get(ENV_TOKEN)
    mode = args.mode or env.get(ENV_MODE)
    if not mode:
        if serial:
            mode = "local"
        elif location_id:
            mode = "remote"
        else:
            raise ConfigError("specify --serial (local) or --location-id and a token (remote), "
                              "or --url")
    return build_url(mode, serial=serial, location_id=location_id, token=token)


def setup_logging(verbose: bool, log_file: str | None) -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # None under pythonw.exe
        handlers.append(logging.StreamHandler())
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        handlers=handlers or [logging.NullHandler()], force=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.verbose, args.log_file)

    try:
        if args.poll_interval <= 0:
            raise ConfigError("poll interval must be positive")
        custom_sounds = {"warning": args.warning_sound, "urgent": args.urgent_sound,
                         "fault": args.fault_sound}
        if args.test_sound:
            with tempfile.TemporaryDirectory(prefix="airgradient-alarm-") as tmp:
                sounds = prepare_sounds(tmp, custom_sounds)
                player = default_player(args.player_command)
                print(f"Playing {args.test_sound} sound...")
                for _ in range(2 if args.test_sound == "urgent" else 1):
                    player(sounds[args.test_sound])
            return 0

        url = resolve_url(args)
        thresholds = (load_thresholds_file(args.thresholds) if args.thresholds
                      else load_thresholds())
        controller = AlarmController(args.warning_interval, args.clear_after,
                                     args.fault_after, args.fault_interval)
    except ConfigError as exc:
        parser.error(str(exc))  # exits with status 2

    fetch = lambda: fetch_measures(url, timeout=args.timeout)  # noqa: E731

    if args.once:
        try:
            readings = evaluate(fetch(), thresholds)
        except FetchError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 3
        level = overall_level(readings)
        for reading in readings:
            print(reading.describe())
        print(f"Overall: {level.name}")
        return int(level)

    log.info("airgradient-alarm %s polling %s every %gs", __version__, redact(url),
             args.poll_interval)
    stop = threading.Event()

    def handle_signal(signum, _frame):
        log.info("received signal %s, shutting down", signum)
        stop.set()

    signal.signal(signal.SIGINT, handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_signal)

    with tempfile.TemporaryDirectory(prefix="airgradient-alarm-") as tmp:
        try:
            sounds = prepare_sounds(tmp, custom_sounds)
        except ConfigError as exc:
            parser.error(str(exc))
        sounder = Sounder(sounds, default_player(args.player_command))
        try:
            run(fetch, thresholds, controller, sounder, args.poll_interval, stop)
        finally:
            sounder.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
