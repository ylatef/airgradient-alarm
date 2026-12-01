import unittest

import airgradient_alarm as ag
from airgradient_alarm import Level

SAMPLE = {
    "locationId": 0, "locationName": "x", "locationType": "indoor",
    "pm01": 19, "pm02": 30, "pm10": 32.7, "pm02_corrected": 20.1,
    "rco2": 594, "rco2_corrected": 594, "tvoc": 81.8, "tvocIndex": 87, "noxIndex": 1,
    "batteryVoltage": None,
}


class LevelTests(unittest.TestCase):
    def setUp(self):
        self.t = ag.load_thresholds()["pm02_corrected"]  # orange 35.4, red 55.4

    def test_boundaries_are_strictly_greater_than(self):
        cases = [(0, Level.GREEN), (35.4, Level.GREEN), (35.5, Level.ORANGE),
                 (55.4, Level.ORANGE), (55.5, Level.RED), (1000, Level.RED)]
        for value, expected in cases:
            self.assertIs(self.t.level_for(value), expected, value)


class EvaluateTests(unittest.TestCase):
    def setUp(self):
        self.thresholds = ag.load_thresholds()

    def by_key(self, measures):
        return {r.key: r for r in ag.evaluate(measures, self.thresholds)}

    def test_sample_payload_is_green(self):
        readings = ag.evaluate(SAMPLE, self.thresholds)
        self.assertEqual(len(readings), 4)
        self.assertTrue(all(r.level is Level.GREEN for r in readings))
        self.assertIs(ag.overall_level(readings), Level.GREEN)

    def test_uses_corrected_value_not_raw(self):
        # raw pm02 would be orange, corrected is green
        r = self.by_key({**SAMPLE, "pm02": 40, "pm02_corrected": 20})
        self.assertEqual(r["pm02_corrected"].value, 20)
        self.assertIs(r["pm02_corrected"].level, Level.GREEN)

    def test_each_metric_can_trigger(self):
        for key, orange_value, red_value in [("pm02_corrected", 40, 60),
                                              ("rco2_corrected", 1500, 2500),
                                              ("tvocIndex", 300, 450),
                                              ("noxIndex", 50, 150)]:
            orange = ag.evaluate({**SAMPLE, key: orange_value}, self.thresholds)
            red = ag.evaluate({**SAMPLE, key: red_value}, self.thresholds)
            self.assertIs(ag.overall_level(orange), Level.ORANGE, key)
            self.assertIs(ag.overall_level(red), Level.RED, key)

    def test_overall_is_worst(self):
        readings = ag.evaluate({**SAMPLE, "rco2_corrected": 1500, "noxIndex": 150},
                               self.thresholds)
        self.assertIs(ag.overall_level(readings), Level.RED)

    def test_missing_null_and_garbage_values_are_unavailable(self):
        measures = {**SAMPLE, "tvocIndex": None, "noxIndex": "n/a", "pm02_corrected": True}
        del measures["rco2_corrected"]
        del measures["rco2"]
        r = self.by_key(measures)
        for key in ("tvocIndex", "noxIndex", "pm02_corrected", "rco2_corrected"):
            self.assertIsNone(r[key].value, key)
            self.assertIsNone(r[key].level, key)
        self.assertIs(ag.overall_level(r.values()), Level.GREEN)
        self.assertEqual(r["tvocIndex"].describe(), "TVOC Index: n/a")

    def test_non_finite_values_are_unavailable(self):
        r = self.by_key({**SAMPLE, "noxIndex": float("inf")})
        self.assertIsNone(r["noxIndex"].level)

    def test_numeric_strings_are_accepted(self):
        r = self.by_key({**SAMPLE, "noxIndex": "150"})
        self.assertIs(r["noxIndex"].level, Level.RED)

    def test_aliases_used_when_primary_missing(self):
        local_style = {"pm02Compensated": 60, "rco2": 1500, "tvocIndex": 10, "noxIndex": 1}
        r = self.by_key(local_style)
        self.assertIs(r["pm02_corrected"].level, Level.RED)
        self.assertIs(r["rco2_corrected"].level, Level.ORANGE)

    def test_primary_preferred_over_alias(self):
        r = self.by_key({**SAMPLE, "rco2_corrected": 500, "rco2": 5000})
        self.assertEqual(r["rco2_corrected"].value, 500)

    def test_empty_readings_are_green(self):
        self.assertIs(ag.overall_level([]), Level.GREEN)

    def test_describe(self):
        r = self.by_key({**SAMPLE, "rco2_corrected": 1500})
        self.assertEqual(r["rco2_corrected"].describe(), "CO2: 1500 (ORANGE)")


if __name__ == "__main__":
    unittest.main()
