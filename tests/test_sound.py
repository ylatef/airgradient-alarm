import os
import sys
import tempfile
import threading
import time
import unittest
import wave
from unittest import mock

import airgradient_alarm as ag


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class RecordingPlayer:
    def __init__(self, duration=0.0, fail=False):
        self.calls = []
        self.duration = duration
        self.fail = fail
        self.lock = threading.Lock()

    def __call__(self, path):
        with self.lock:
            self.calls.append(os.path.basename(path))
        if self.fail:
            raise OSError("no audio device")
        time.sleep(self.duration)

    def names(self):
        with self.lock:
            return list(self.calls)


SOUNDS = {"warning": "warning.wav", "urgent": "urgent.wav", "fault": "fault.wav"}


class RenderTests(unittest.TestCase):
    def test_render_wav_duration_and_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.wav")
            ag.render_wav(path, [(440, 0.1), (0, 0.2)], sample_rate=8000)
            with wave.open(path, "rb") as wav:
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getsampwidth(), 2)
                self.assertEqual(wav.getnframes(), 2400)

    def test_urgent_pattern_is_temporal_three(self):
        tones = [d for f, d in ag.URGENT_PATTERN if f > 0]
        self.assertEqual(tones, [0.5, 0.5, 0.5])
        self.assertAlmostEqual(sum(d for _, d in ag.URGENT_PATTERN), 4.0)

    def test_prepare_sounds_renders_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = ag.prepare_sounds(tmp)
            self.assertEqual(set(paths), set(ag.SOUNDS))
            for path in paths.values():
                self.assertTrue(os.path.getsize(path) > 44)

    def test_prepare_sounds_custom(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom = os.path.join(tmp, "mine.wav")
            open(custom, "wb").close()
            paths = ag.prepare_sounds(tmp, {"urgent": custom})
            self.assertEqual(paths["urgent"], custom)
            with self.assertRaises(ag.ConfigError):
                ag.prepare_sounds(tmp, {"warning": os.path.join(tmp, "missing.wav")})


class PlayerTests(unittest.TestCase):
    def test_custom_command_with_placeholder(self):
        with mock.patch.object(ag.subprocess, "run") as run:
            ag.default_player("myplayer --vol 5 {file}")("a.wav")
        self.assertEqual(run.call_args.args[0], ["myplayer", "--vol", "5", "a.wav"])

    def test_custom_command_appends_file(self):
        with mock.patch.object(ag.subprocess, "run") as run:
            ag.default_player("myplayer")("a.wav")
        self.assertEqual(run.call_args.args[0], ["myplayer", "a.wav"])

    @unittest.skipIf(sys.platform == "win32", "Windows uses winsound")
    def test_auto_detects_first_available_player(self):
        def which(name):
            return "/usr/bin/aplay" if name == "aplay" else None
        with mock.patch.object(ag.shutil, "which", side_effect=which), \
                mock.patch.object(ag.subprocess, "run") as run:
            ag.default_player()("a.wav")
        self.assertEqual(run.call_args.args[0], ["aplay", "-q", "a.wav"])

    @unittest.skipIf(sys.platform == "win32", "Windows uses winsound")
    def test_falls_back_to_bell(self):
        with mock.patch.object(ag.shutil, "which", return_value=None), \
                mock.patch.object(ag.sys, "stdout") as stdout, \
                self.assertLogs("airgradient_alarm", "WARNING"):
            ag.default_player()("a.wav")
        stdout.write.assert_called_with("\a")


class SounderTests(unittest.TestCase):
    def setUp(self):
        self.sounders = []

    def tearDown(self):
        for s in self.sounders:
            s.close()

    def make(self, player):
        s = ag.Sounder(SOUNDS, player)
        self.sounders.append(s)
        return s

    def test_one_shot_sounds(self):
        player = RecordingPlayer()
        s = self.make(player)
        s.apply(ag.Actions(warn=True))
        s.apply(ag.Actions(fault=True))
        self.assertTrue(wait_for(lambda: player.names() == ["warning.wav", "fault.wav"]))

    def test_urgent_loops_until_switched_off(self):
        player = RecordingPlayer(duration=0.02)
        s = self.make(player)
        s.apply(ag.Actions(urgent=True))
        self.assertTrue(s.urgent)
        self.assertTrue(wait_for(lambda: player.names().count("urgent.wav") >= 3))
        s.apply(ag.Actions())
        self.assertFalse(s.urgent)
        time.sleep(0.1)
        count = len(player.names())
        time.sleep(0.2)
        self.assertEqual(len(player.names()), count)

    def test_urgent_supersedes_one_shots(self):
        player = RecordingPlayer(duration=0.02)
        s = self.make(player)
        s.apply(ag.Actions(urgent=True, warn=True))
        self.assertTrue(wait_for(lambda: len(player.names()) >= 3))
        self.assertNotIn("warning.wav", player.names())

    def test_player_errors_do_not_kill_the_thread(self):
        player = RecordingPlayer(fail=True)
        s = self.make(player)
        with self.assertLogs("airgradient_alarm", "ERROR"):
            s.play("warning")
            self.assertTrue(wait_for(lambda: len(player.names()) == 1))
        player.fail = False
        s.play("fault")
        self.assertTrue(wait_for(lambda: "fault.wav" in player.names()))

    def test_close_stops_urgent(self):
        player = RecordingPlayer(duration=0.02)
        s = self.make(player)
        s.set_urgent(True)
        self.assertTrue(wait_for(lambda: len(player.names()) >= 1))
        s.close()
        count = len(player.names())
        time.sleep(0.1)
        self.assertEqual(len(player.names()), count)


if __name__ == "__main__":
    unittest.main()
