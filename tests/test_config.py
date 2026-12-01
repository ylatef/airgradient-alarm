import argparse
import json
import os
import tempfile
import unittest

import airgradient_alarm as ag


class BuildUrlTests(unittest.TestCase):
    def test_local(self):
        self.assertEqual(ag.build_url("local", serial="abc123"),
                         "http://airgradient_abc123.local/measures/current")

    def test_local_strips_whitespace(self):
        self.assertEqual(ag.build_url("local", serial=" abc123 \n"),
                         "http://airgradient_abc123.local/measures/current")

    def test_remote(self):
        self.assertEqual(
            ag.build_url("remote", location_id="42", token="tok"),
            "https://api.airgradient.com/public/api/v1/locations/42/measures/current?token=tok")

    def test_remote_token_is_url_encoded(self):
        url = ag.build_url("remote", location_id="42", token="a b&c=d")
        self.assertTrue(url.endswith("?token=a+b%26c%3Dd"))

    def test_local_requires_serial(self):
        for serial in (None, "", "   "):
            with self.assertRaises(ag.ConfigError):
                ag.build_url("local", serial=serial)

    def test_remote_requires_location_and_token(self):
        with self.assertRaises(ag.ConfigError):
            ag.build_url("remote", location_id=None, token="tok")
        with self.assertRaises(ag.ConfigError):
            ag.build_url("remote", location_id="42", token=None)
        with self.assertRaises(ag.ConfigError):
            ag.build_url("remote", location_id="42", token="  ")

    def test_rejects_identifiers_that_could_alter_the_url(self):
        for bad in ("evil.com/x", "a b", "1?x=y", "../1", "x@y"):
            with self.assertRaises(ag.ConfigError, msg=bad):
                ag.build_url("local", serial=bad)
            with self.assertRaises(ag.ConfigError, msg=bad):
                ag.build_url("remote", location_id=bad, token="t")

    def test_invalid_mode(self):
        for mode in (None, "", "cloud"):
            with self.assertRaises(ag.ConfigError):
                ag.build_url(mode, serial="abc")


class RedactTests(unittest.TestCase):
    def test_redacts_token(self):
        self.assertEqual(ag.redact("https://x/y?token=secret&a=1"), "https://x/y?token=***&a=1")

    def test_redacts_token_inside_message(self):
        msg = ag.redact("<urlopen error for https://x?token=s3cr3t> failed")
        self.assertNotIn("s3cr3t", msg)

    def test_leaves_other_text(self):
        self.assertEqual(ag.redact("http://airgradient_1.local/measures/current"),
                         "http://airgradient_1.local/measures/current")


class ThresholdTests(unittest.TestCase):
    def test_defaults_match_documented_values(self):
        t = ag.load_thresholds()
        self.assertEqual(set(t), {"pm02_corrected", "rco2_corrected", "tvocIndex", "noxIndex"})
        self.assertEqual((t["pm02_corrected"].orange, t["pm02_corrected"].red), (35.4, 55.4))
        self.assertEqual((t["rco2_corrected"].orange, t["rco2_corrected"].red), (1000, 2000))
        self.assertEqual((t["tvocIndex"].orange, t["tvocIndex"].red), (250, 400))
        self.assertEqual((t["noxIndex"].orange, t["noxIndex"].red), (20, 100))
        self.assertEqual(t["rco2_corrected"].label, "CO2")

    def test_partial_override_keeps_other_fields(self):
        t = ag.load_thresholds({"rco2_corrected": {"orange": 800}})
        self.assertEqual(t["rco2_corrected"].orange, 800)
        self.assertEqual(t["rco2_corrected"].red, 2000)
        self.assertEqual(t["rco2_corrected"].label, "CO2")

    def test_override_does_not_mutate_defaults(self):
        ag.load_thresholds({"rco2_corrected": {"orange": 800}})
        self.assertEqual(ag.DEFAULT_THRESHOLDS["rco2_corrected"]["orange"], 1000)

    def test_null_disables_measurement(self):
        t = ag.load_thresholds({"noxIndex": None})
        self.assertNotIn("noxIndex", t)

    def test_new_measurement(self):
        t = ag.load_thresholds({"pm10_corrected": {"orange": 154, "red": 254, "label": "PM10"}})
        self.assertEqual(t["pm10_corrected"].label, "PM10")

    def test_new_measurement_label_defaults_to_key(self):
        t = ag.load_thresholds({"pm10_corrected": {"orange": 1, "red": 2}})
        self.assertEqual(t["pm10_corrected"].label, "pm10_corrected")

    def test_invalid_overrides(self):
        bad = [
            {"pm10_corrected": {"orange": 1}},               # missing red
            {"rco2_corrected": {"orange": 3000}},            # orange above red
            {"rco2_corrected": {"orange": 2000}},            # orange equal to red
            {"rco2_corrected": {"orange": "high"}},          # not a number
            {"rco2_corrected": {"orange": float("nan")}},    # not finite
            {"rco2_corrected": 5},                           # not an object
            {"rco2_corrected": {"aliases": "rco2"}},         # aliases not a list
            {k: None for k in ag.DEFAULT_THRESHOLDS},        # nothing left
        ]
        for overrides in bad:
            with self.assertRaises(ag.ConfigError, msg=overrides):
                ag.load_thresholds(overrides)

    def test_file_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"tvocIndex": {"orange": 150}}, fh)
            self.assertEqual(ag.load_thresholds_file(path)["tvocIndex"].orange, 150)

            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            with self.assertRaises(ag.ConfigError):
                ag.load_thresholds_file(path)

            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[]")
            with self.assertRaises(ag.ConfigError):
                ag.load_thresholds_file(path)

        with self.assertRaises(ag.ConfigError):
            ag.load_thresholds_file(os.path.join(tmp, "missing.json"))

    def test_example_file_is_valid(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        t = ag.load_thresholds_file(os.path.join(root, "thresholds.example.json"))
        self.assertIn("pm02_corrected", t)


class ResolveUrlTests(unittest.TestCase):
    def parse(self, *argv):
        return ag.build_parser().parse_args(list(argv))

    def test_infers_local_from_serial(self):
        url = ag.resolve_url(self.parse("--serial", "abc"), env={})
        self.assertEqual(url, "http://airgradient_abc.local/measures/current")

    def test_infers_remote_from_location(self):
        url = ag.resolve_url(self.parse("--location-id", "7", "--token", "t"), env={})
        self.assertIn("/locations/7/", url)

    def test_environment_variables(self):
        env = {"AIRGRADIENT_LOCATION_ID": "7", "AIRGRADIENT_TOKEN": "envtok"}
        url = ag.resolve_url(self.parse(), env=env)
        self.assertTrue(url.endswith("/locations/7/measures/current?token=envtok"))

    def test_cli_overrides_environment(self):
        env = {"AIRGRADIENT_SERIAL": "envserial"}
        url = ag.resolve_url(self.parse("--serial", "cliserial"), env=env)
        self.assertIn("airgradient_cliserial", url)

    def test_explicit_mode_wins_over_inference(self):
        args = self.parse("--mode", "remote", "--serial", "abc", "--location-id", "7",
                          "--token", "t")
        self.assertIn("api.airgradient.com", ag.resolve_url(args, env={}))

    def test_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "token")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("filetok\n")
            args = self.parse("--location-id", "7", "--token-file", path)
            self.assertTrue(ag.resolve_url(args, env={}).endswith("token=filetok"))
        with self.assertRaises(ag.ConfigError):
            ag.resolve_url(self.parse("--location-id", "7", "--token-file", path), env={})

    def test_url_override(self):
        args = self.parse("--url", "http://localhost:1/measures/current", "--serial", "x")
        self.assertEqual(ag.resolve_url(args, env={}), "http://localhost:1/measures/current")

    def test_nothing_configured(self):
        with self.assertRaises(ag.ConfigError):
            ag.resolve_url(self.parse(), env={})

    def test_remote_without_token(self):
        with self.assertRaises(ag.ConfigError):
            ag.resolve_url(self.parse("--location-id", "7"), env={})

    def test_no_secret_defaults(self):
        args = self.parse()
        for name in ("serial", "location_id", "token", "token_file", "url"):
            self.assertIsNone(getattr(args, name), name)


if __name__ == "__main__":
    unittest.main()
