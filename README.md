# airgradient-alarm

An audible alarm for an [AirGradient](https://www.airgradient.com/) air quality
monitor, loosely modelled on a fire alarm. It runs in the background, polls the
monitor's API, and makes noise when the air gets bad:

| State | When | Sound |
|---|---|---|
| **Green** | every monitored value at or below its orange threshold | nothing |
| **Orange** (non-urgent) | any value above its orange threshold | a two-tone warning beep when it goes orange, repeated every 5 minutes (`--warning-interval`) while it stays orange |
| **Red** (urgent) | any value above its red threshold | a continuous Temporal-Three alarm (beep-beep-beep, pause), the same pattern as a fire alarm, until the value drops |
| **Fault** | the monitor can't be reached for 5 polls in a row (`--fault-after`) | a short chirp every 10 minutes (`--fault-interval`), like a smoke alarm with a flat battery, so a silent alarm is never mistaken for clean air |

Things go up straight away. To come down, the reading must stay at the lower
level for `--clear-after` polls in a row (default 2). This stops the alarm
flapping when a value hovers around a threshold.

It needs only the Python standard library (3.10+), so it runs on a Raspberry Pi,
Linux, macOS or Windows.

## Monitored values and thresholds

| Field | Label | Orange above | Red above |
|---|---|---|---|
| `pm02_corrected` | PM2.5 (µg/m³) | 35.4 | 55.4 |
| `rco2_corrected` | CO2 (ppm) | 1000 | 2000 |
| `tvocIndex` | TVOC Index | 250 | 400 |
| `noxIndex` | NOx Index | 20 | 100 |

These defaults come from AirGradient's documentation. To override them, pass a
JSON file with `--thresholds FILE`; see
[`thresholds.example.json`](thresholds.example.json). Overrides are merged into
the defaults, so you only need to list what you're changing:

```json
{
  "rco2_corrected": {"orange": 800},
  "noxIndex": null,
  "pm10_corrected": {"orange": 154, "red": 254, "label": "PM10"}
}
```

`null` stops monitoring a value, and new fields can be added. If a field is
missing from the response, the alarm tries each name in its `aliases` list (for
example `pm02Compensated` and `rco2`, which some local firmware uses). A value
that is still missing, or null, is reported as `n/a` and ignored.

## Configuration

The alarm needs **either** a serial number (local access) **or** a location ID
and API token (cloud access):

| Access | URL used |
|---|---|
| local | `http://airgradient_<serial>.local/measures/current` |
| remote | `https://api.airgradient.com/public/api/v1/locations/<locationId>/measures/current?token=<token>` |

```sh
# Local, on the same network as the monitor
python airgradient_alarm.py --serial 84fce6xxxxxx

# Remote, with the token from the environment (recommended)
export AIRGRADIENT_TOKEN=...            # PowerShell: $env:AIRGRADIENT_TOKEN = "..."
python airgradient_alarm.py --location-id 12345

# Or any URL that returns the same JSON
python airgradient_alarm.py --url http://192.168.1.50/measures/current
```

Every option can also be set through an environment variable:
`AIRGRADIENT_MODE`, `AIRGRADIENT_SERIAL`, `AIRGRADIENT_LOCATION_ID`,
`AIRGRADIENT_TOKEN` and `AIRGRADIENT_URL`. Command-line options take priority.
The mode (`--mode local|remote`) is worked out from what you supply unless you
set it explicitly.

> **Keep the token secret.** Pass it with `AIRGRADIENT_TOKEN` or `--token-file`.
> `--token` works, but other users on the machine can see it in the process
> list. The token is masked (`token=***`) in all log output. The repository
> holds no real tokens, location IDs or serial numbers, and `.gitignore`
> excludes the usual local secret files.

Run `python airgradient_alarm.py --help` to see every option: poll and
warning intervals, fault behaviour, custom WAV files (`--warning-sound`,
`--urgent-sound`, `--fault-sound`), a custom player command, and logging.

### Sound playback

The default sounds are generated at startup, so no audio files need to be
shipped. They are played with:

- **Windows:** `winsound` (built in)
- **macOS:** `afplay`
- **Linux:** the first of `pw-play`, `paplay`, `aplay` or `ffplay` that is
  installed (`sudo apt install alsa-utils` provides `aplay`)

If your player isn't detected, use `--player-command "mpv --really-quiet {file}"`.

## Testing

### Unit tests

```sh
python -m unittest -v
```

The tests cover URL building and validation, token redaction, merging and
validating thresholds, evaluating readings, the alarm state machine (driven by a
fake clock), sound rendering and the playback thread, HTTP fetching and error
handling, and the CLI. The integration tests run against a real HTTP server on
localhost. GitHub Actions runs the suite on Linux and Windows for every push
and pull request. macOS runners often queue for a long time, so the macOS
workflow only runs when started by hand: **Actions → tests (macOS) → Run
workflow**.

### Live testing

1. **Check the sounds** (to set your volume):
   ```sh
   python airgradient_alarm.py --test-sound warning
   python airgradient_alarm.py --test-sound urgent
   python airgradient_alarm.py --test-sound fault
   ```

2. **Check the connection to your real monitor.** This fetches once, prints the
   readings and exits with 0/1/2 for green/orange/red, or 3 on error. It makes no
   sound:
   ```sh
   python airgradient_alarm.py --serial 84fce6xxxxxx --once
   ```
   If a value shows `n/a`, your firmware uses a different field name. Add it as an
   `alias` in a thresholds file.

3. **Run the whole alarm against a fake monitor** whose values you control.
   In one terminal:
   ```sh
   python tools/fake_airgradient.py --scenario --step 30
   ```
   This cycles green → orange → red → orange → green every 30 s. Leave out
   `--scenario` to drive it by hand:
   ```sh
   curl "http://localhost:8080/preset/orange"         # green | orange | red
   curl "http://localhost:8080/set?pm02_corrected=60" # any field(s)
   curl "http://localhost:8080/fail?count=6"          # next 6 polls fail -> fault
   ```
   In a second terminal, point the alarm at it with short intervals:
   ```sh
   python airgradient_alarm.py --url http://localhost:8080/measures/current \
       --poll-interval 5 --warning-interval 20 --fault-after 3 --fault-interval 15 -v
   ```

## Running at startup

Sound needs access to a user's audio session, so run the alarm as **your user**,
not as a system service.

### Linux / Raspberry Pi (systemd user service)

Follow the instructions at the top of
[`deploy/airgradient-alarm.service`](deploy/airgradient-alarm.service). Settings
go in a private env file copied from
[`deploy/airgradient-alarm.env.example`](deploy/airgradient-alarm.env.example).

### Windows (Task Scheduler, at logon)

```powershell
# Store settings as user environment variables (not in the task itself)
[Environment]::SetEnvironmentVariable("AIRGRADIENT_SERIAL", "84fce6xxxxxx", "User")
# or AIRGRADIENT_LOCATION_ID + AIRGRADIENT_TOKEN for remote access

$py   = (Get-Command pythonw).Source          # pythonw = no console window
$repo = "C:\path\to\airgradient-alarm"
$action  = New-ScheduledTaskAction -Execute $py -WorkingDirectory $repo `
           -Argument "airgradient_alarm.py --log-file `"$env:LOCALAPPDATA\airgradient-alarm.log`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -RestartCount 999 `
            -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
Register-ScheduledTask -TaskName "AirGradient Alarm" -Action $action -Trigger $trigger -Settings $settings
```

To remove it: `Unregister-ScheduledTask -TaskName "AirGradient Alarm"`.

### macOS

Use a `launchd` LaunchAgent in `~/Library/LaunchAgents` with `RunAtLoad` and
`KeepAlive` set, and the same environment variables.

## Licence

[MIT](LICENSE)
