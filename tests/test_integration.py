"""Tests that exercise real HTTP against the fake AirGradient server."""

import contextlib
import io
import json
import threading
import unittest
import urllib.request

import airgradient_alarm as ag
from airgradient_alarm import Level
from tools import fake_airgradient as fake


class FakeServerCase(unittest.TestCase):
    def setUp(self):
        self.state = fake.FakeState()
        self.server = fake.make_server("127.0.0.1", 0, self.state)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.url = self.base + "/measures/current"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as resp:
            return json.loads(resp.read())


class FakeServerTests(FakeServerCase):
    def test_serves_local_and_remote_paths(self):
        self.assertIn("pm02_corrected", self.get("/measures/current"))
        self.assertIn("pm02_corrected",
                      self.get("/public/api/v1/locations/1/measures/current?token=x"))

    def test_set_and_presets(self):
        self.get("/set?noxIndex=150&tvocIndex=null")
        data = self.get("/measures/current")
        self.assertEqual(data["noxIndex"], 150)
        self.assertIsNone(data["tvocIndex"])
        self.get("/preset/red")
        self.assertEqual(self.get("/measures/current")["pm02_corrected"], 80.0)

    def test_payload_has_no_real_identifiers(self):
        data = fake.base_payload()
        self.assertEqual(data["locationId"], 0)
        self.assertEqual(data["serialno"], "fake")

    def test_presets_produce_expected_levels(self):
        thresholds = ag.load_thresholds()
        for name, expected in [("green", Level.GREEN), ("orange", Level.ORANGE),
                               ("red", Level.RED)]:
            payload = {**fake.base_payload(), **fake.PRESETS[name]}
            self.assertIs(ag.overall_level(ag.evaluate(payload, thresholds)), expected, name)


class FetchTests(FakeServerCase):
    def test_fetch_success(self):
        self.assertEqual(ag.fetch_measures(self.url)["rco2_corrected"], 600)

    def test_http_error(self):
        self.get("/fail?count=1")
        with self.assertRaisesRegex(ag.FetchError, "503"):
            ag.fetch_measures(self.url)
        ag.fetch_measures(self.url)  # recovered

    def test_not_found(self):
        with self.assertRaisesRegex(ag.FetchError, "404"):
            ag.fetch_measures(self.base + "/nope")

    def test_connection_refused_hides_token(self):
        import socket
        with socket.socket() as sock:  # find a port nothing is listening on
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with self.assertRaises(ag.FetchError) as ctx:
            ag.fetch_measures(f"http://127.0.0.1:{port}/x?token=s3cr3t", timeout=2)
        self.assertNotIn("s3cr3t", str(ctx.exception))

    def test_invalid_json_and_payload_shapes(self):
        def opener_returning(body):
            class Resp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False
            return lambda request, timeout: Resp(body)

        for body in (b"not json", b"42", b"[]", b'"x"'):
            with self.assertRaises(ag.FetchError, msg=body):
                ag.fetch_measures("http://x", opener=opener_returning(body))
        data = ag.fetch_measures("http://x", opener=opener_returning(b'[{"noxIndex": 3}]'))
        self.assertEqual(data, {"noxIndex": 3})


class RunLoopTests(FakeServerCase):
    def test_end_to_end_loop_drives_sounder(self):
        """Fake server -> fetch -> evaluate -> controller -> sounder, one poll per step."""
        thresholds = ag.load_thresholds()
        controller = ag.AlarmController(warning_interval=300, clear_after=1, fault_after=2)
        applied = []

        class FakeSounder:
            def apply(self, actions):
                applied.append(actions)

        clock = iter(range(0, 10_000, 60))
        steps = ["green", "orange", "orange", "red", "green", "fail", "fail"]
        for step in steps:
            if step == "fail":
                self.get("/fail?count=1")
            else:
                self.get(f"/preset/{step}")
            ag.run(lambda: ag.fetch_measures(self.url, timeout=5), thresholds, controller,
                   FakeSounder(), 0, threading.Event(), clock=lambda: next(clock), max_polls=1)

        self.assertEqual(applied, [
            ag.Actions(), ag.Actions(warn=True), ag.Actions(), ag.Actions(urgent=True),
            ag.Actions(), ag.Actions(), ag.Actions(fault=True)])

    def test_run_stops_on_event(self):
        stop = threading.Event()
        stop.set()
        calls = []
        ag.run(lambda: calls.append(1) or {}, ag.load_thresholds(), ag.AlarmController(),
               type("S", (), {"apply": lambda self, a: None})(), 60, stop)
        self.assertEqual(calls, [])


class CliOnceTests(FakeServerCase):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ag.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_exit_codes_reflect_level(self):
        for preset, expected in [("green", 0), ("orange", 1), ("red", 2)]:
            self.get(f"/preset/{preset}")
            code, out, _ = self.run_main("--url", self.url, "--once")
            self.assertEqual(code, expected, preset)
            self.assertIn(f"Overall: {Level(expected).name}", out)

    def test_once_fetch_error(self):
        self.get("/fail?count=1")
        code, _, err = self.run_main("--url", self.url, "--once")
        self.assertEqual(code, 3)
        self.assertIn("503", err)

    def test_once_with_threshold_file(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"rco2_corrected": {"orange": 500, "red": 550}}, fh)
            code, out, _ = self.run_main("--url", self.url, "--once", "--thresholds", path)
        self.assertEqual(code, 2)
        self.assertIn("CO2: 600 (RED)", out)

    def test_config_errors_exit_with_usage(self):
        for argv in ([], ["--location-id", "1"], ["--serial", "bad/serial"],
                     ["--url", self.url, "--poll-interval", "0"],
                     ["--url", self.url, "--warning-interval", "0"]):
            with self.assertRaises(SystemExit) as ctx:
                self.run_main(*argv)
            self.assertEqual(ctx.exception.code, 2, argv)


if __name__ == "__main__":
    unittest.main()
