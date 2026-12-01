import unittest

import airgradient_alarm as ag
from airgradient_alarm import Actions, Level

G, O, R = Level.GREEN, Level.ORANGE, Level.RED
SILENT = Actions()
WARN = Actions(warn=True)
URGENT = Actions(urgent=True)
FAULT = Actions(fault=True)


class ControllerTests(unittest.TestCase):
    def make(self, **kwargs):
        kwargs.setdefault("warning_interval", 300)
        kwargs.setdefault("clear_after", 1)
        kwargs.setdefault("fault_after", 3)
        kwargs.setdefault("fault_interval", 600)
        return ag.AlarmController(**kwargs)

    def feed(self, controller, steps):
        """steps: list of (time, level-or-'fail')."""
        out = []
        for now, level in steps:
            out.append(controller.failure(now) if level == "fail" else controller.update(level, now))
        return out

    def test_green_is_silent(self):
        c = self.make()
        self.assertEqual(self.feed(c, [(0, G), (60, G), (120, G)]), [SILENT] * 3)

    def test_orange_beeps_on_entry_then_every_interval(self):
        c = self.make()
        actions = self.feed(c, [(0, G), (60, O), (120, O), (359, O), (360, O), (420, O),
                                (659, O), (660, O)])
        self.assertEqual(actions, [SILENT, WARN, SILENT, SILENT, WARN, SILENT, SILENT, WARN])

    def test_starting_orange_beeps(self):
        self.assertEqual(self.make().update(O, 0), WARN)

    def test_red_is_continuous(self):
        c = self.make()
        self.assertEqual(self.feed(c, [(0, R), (60, R), (120, R)]), [URGENT] * 3)

    def test_orange_to_red_to_green(self):
        c = self.make()
        actions = self.feed(c, [(0, O), (60, R), (120, G)])
        self.assertEqual(actions, [WARN, URGENT, SILENT])

    def test_red_to_orange_beeps_immediately(self):
        c = self.make()
        self.assertEqual(self.feed(c, [(0, O), (10, R), (20, O)]), [WARN, URGENT, WARN])

    def test_reentering_orange_beeps_immediately(self):
        c = self.make()
        self.assertEqual(self.feed(c, [(0, O), (60, G), (120, O)]), [WARN, SILENT, WARN])

    def test_clear_after_delays_deescalation_only(self):
        c = self.make(clear_after=3)
        actions = self.feed(c, [(0, G), (60, R), (120, G), (180, G), (240, G)])
        # Escalation is immediate; red holds for two more green readings.
        self.assertEqual(actions, [SILENT, URGENT, URGENT, URGENT, SILENT])
        self.assertIs(c.level, G)

    def test_clear_after_red_to_orange(self):
        c = self.make(clear_after=2)
        actions = self.feed(c, [(0, R), (60, O), (120, O)])
        self.assertEqual(actions, [URGENT, URGENT, WARN])

    def test_clear_after_suppresses_flapping(self):
        c = self.make(clear_after=2)
        actions = self.feed(c, [(0, O), (60, G), (120, O), (180, G), (240, O)])
        self.assertEqual(actions, [WARN, SILENT, SILENT, SILENT, SILENT])
        self.assertIs(c.level, O)

    def test_transient_failures_hold_state(self):
        c = self.make(fault_after=3)
        actions = self.feed(c, [(0, R), (60, "fail"), (120, "fail"), (180, R)])
        self.assertEqual(actions, [URGENT, URGENT, URGENT, URGENT])
        self.assertEqual(c.failures, 0)

    def test_transient_failures_while_green_are_silent(self):
        c = self.make(fault_after=3)
        self.assertEqual(self.feed(c, [(0, G), (60, "fail"), (120, "fail")]), [SILENT] * 3)
        self.assertFalse(c.in_fault)

    def test_fault_chirps_and_silences_urgent(self):
        c = self.make(fault_after=3, fault_interval=600)
        actions = self.feed(c, [(0, R), (60, "fail"), (120, "fail"), (180, "fail"),
                                (240, "fail"), (779, "fail"), (780, "fail")])
        self.assertEqual(actions, [URGENT, URGENT, URGENT, FAULT, SILENT, SILENT, FAULT])
        self.assertTrue(c.in_fault)

    def test_recovery_from_fault(self):
        c = self.make(fault_after=1)
        actions = self.feed(c, [(0, "fail"), (60, O), (120, "fail"), (180, "fail")])
        self.assertEqual(actions, [FAULT, WARN, FAULT, SILENT])

    def test_fault_disabled(self):
        c = self.make(fault_after=0)
        actions = self.feed(c, [(0, G)] + [(t, "fail") for t in range(60, 6000, 60)])
        self.assertTrue(all(a == SILENT for a in actions))
        self.assertFalse(c.in_fault)

    def test_invalid_settings(self):
        for kwargs in ({"warning_interval": 0}, {"clear_after": 0}, {"fault_after": -1},
                       {"fault_interval": 0}):
            with self.assertRaises(ag.ConfigError, msg=kwargs):
                self.make(**kwargs)


if __name__ == "__main__":
    unittest.main()
