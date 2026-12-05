import unittest

import translator


class ValidateCommandTest(unittest.TestCase):
    def test_keeps_only_fields_the_intent_needs(self):
        raw = {"intent": "status", "seconds": 99, "metric": "humidity_pct"}
        self.assertEqual(translator.validate_command(raw), {"intent": "status"})

    def test_threshold_is_accepted_inside_limits(self):
        raw = {"intent": "set_threshold", "metric": "temperature_c", "bound": "high", "value": 30}
        self.assertEqual(translator.validate_command(raw),
                         {"intent": "set_threshold", "metric": "temperature_c", "bound": "high", "value": 30.0})

    def test_rejects_what_the_allowlist_does_not_cover(self):
        bad = [
            "not a dict",
            {"intent": "reboot_server"},
            {"intent": "set_threshold", "metric": "temperature_c", "bound": "high"},
            {"intent": "set_threshold", "metric": "temperature_c", "bound": "high", "value": 500},
            {"intent": "set_threshold", "metric": "vibration_g", "bound": "low", "value": 0.1},
            {"intent": "set_threshold", "metric": "cpu_load", "bound": "high", "value": 50},
            {"intent": "set_threshold", "metric": "temperature_c", "bound": "high", "value": True},
            {"intent": "mute_alarm"},
            {"intent": "mute_alarm", "minutes": 10000},
            {"intent": "set_interval", "seconds": 1},
            {"intent": "set_interval", "seconds": 5.5},
            {"intent": "locate", "seconds": 0},
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    translator.validate_command(raw)

    def test_locate_defaults_to_ten_seconds(self):
        self.assertEqual(translator.validate_command({"intent": "locate"}),
                         {"intent": "locate", "seconds": 10})


class ParseRulesTest(unittest.TestCase):
    def test_examples(self):
        cases = {
            "status please": {"intent": "status"},
            "how humid is it": {"intent": "status"},
            "temperature high 30": {"intent": "set_threshold", "metric": "temperature_c",
                                    "bound": "high", "value": 30.0},
            "humidity below 35": {"intent": "set_threshold", "metric": "humidity_pct",
                                  "bound": "low", "value": 35.0},
            "mute 15 min": {"intent": "mute_alarm", "minutes": 15},
            "unmute": {"intent": "mute_alarm", "minutes": 0},
            "blink 20": {"intent": "locate", "seconds": 20},
            "report every 10 seconds": {"intent": "set_interval", "seconds": 10},
            "tell me a joke": {"intent": "none"},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(translator.parse_rules(text), expected)


class TranslateFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_unreachable_llm_falls_back_to_rules(self):
        # Port 9 (discard) has nothing listening, so the request fails fast.
        result = await translator.translate("mute 5 min", "http://127.0.0.1:9", "any-model")
        self.assertEqual(result["source"], "rule_fallback")
        self.assertEqual(result["raw"], {"intent": "mute_alarm", "minutes": 5})


if __name__ == "__main__":
    unittest.main()
