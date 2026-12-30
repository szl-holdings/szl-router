"""Offline regressions for the attempt trail (inert, disclosure-only evidence).

Hermetic: pure stdlib, real temp directories, no network, no keys.
Authored by kimi-k3.1-pro (owner-directed coding brain), cleaned and
extended by the estate agent (UTF-8 corruption regression).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

from szl_router import attempt_trail


class AttemptTrailTests(unittest.TestCase):
    def setUp(self):
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary_directory.cleanup)
        self.trail_path = os.path.join(
            self._temporary_directory.name, "trail.jsonl"
        )

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "szl_router.attempt_trail", self.trail_path, *args],
            capture_output=True, text=True, timeout=10,
        )

    def test_module_cli_matches_the_jsonl_reader(self):
        for outcome, seconds in [(True, 0.2), (False, 0.1), (True, None)]:
            attempt_trail.record(self.trail_path, "local", "model", outcome, seconds, ts=1)
        with open(self.trail_path, "a", encoding="utf-8") as stream:
            stream.write("broken JSON\n")
        result = self.run_cli("--latency-budget-s", "0.2", "--window-s", "0", "--min-samples", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), attempt_trail.scorecard_from_trail(
            self.trail_path, latency_budget_s=0.2, window_s=0, min_samples=2))
        default = self.run_cli()
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertEqual(json.loads(default.stdout), attempt_trail.scorecard_from_trail(self.trail_path))

    def test_module_cli_distinguishes_missing_from_empty_trail(self):
        missing = self.run_cli()
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout, "")
        self.assertIn("No such file", missing.stderr)
        with open(self.trail_path, "wb"):
            pass
        empty = self.run_cli()
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(json.loads(empty.stdout)["cards"], {})

    def test_module_cli_rejects_invalid_options(self):
        with open(self.trail_path, "wb"):
            pass
        for option, value in [("--latency-budget-s", "-1"), ("--latency-budget-s", "NaN"),
                              ("--window-s", "Infinity"), ("--window-s", "-1"),
                              ("--min-samples", "0"), ("--min-samples", "1.5")]:
            with self.subTest(option=option, value=value):
                error = self.run_cli(option, value)
                self.assertEqual(error.returncode, 2)
                self.assertEqual(error.stdout, "")
                self.assertNotIn("Traceback", error.stderr)

    def test_record_read_roundtrip(self):
        self.trail_path = os.path.join(
            self._temporary_directory.name, "nested", "trail.jsonl"
        )
        expected = [
            {"provider": "alpha", "model": "m1", "ok": True,
             "latency_s": 0.2, "ts": 100.0},
            {"provider": "beta", "model": "m2", "ok": False,
             "latency_s": None, "ts": 101.0},
            {"provider": "alpha", "model": "m1", "ok": True,
             "latency_s": 0.3, "ts": 102.0},
        ]
        for item in expected:
            returned = attempt_trail.record(
                self.trail_path, item["provider"], item["model"],
                item["ok"], item["latency_s"], ts=item["ts"],
            )
            self.assertEqual(returned, item)

        result = attempt_trail.read(self.trail_path)
        disclosure = result["disclosure"]
        self.assertEqual(result["records"], expected)
        self.assertEqual(disclosure["lines"], 3)
        self.assertEqual(disclosure["kept"], 3)
        self.assertEqual(disclosure["corrupt"], 0)
        self.assertEqual(disclosure["schema"], "szl.router.attempt_trail/v1")

    def test_defaults_and_validation(self):
        import time as _time
        first = attempt_trail.record(
            self.trail_path, "alpha", "m", True, 0.1
        )
        # Auto ts is the wall clock: sanity-window it, never compare two
        # wall-clock reads (NTP steps would flake a monotonic assertion).
        self.assertIsInstance(first["ts"], float)
        self.assertLess(abs(first["ts"] - _time.time()), 60.0)

        for ts in (float("nan"), float("inf")):
            with self.subTest(ts=ts):
                with self.assertRaises(ValueError):
                    attempt_trail.record(
                        self.trail_path, "alpha", "m", True, 0.1, ts=ts,
                    )

        for latency in (float("nan"), float("inf")):
            with self.subTest(latency=latency):
                with self.assertRaises(ValueError):
                    attempt_trail.record(
                        self.trail_path, "alpha", "m", True,
                        latency, ts=1.0,
                    )

        # ok must be an exact bool, not a truthy int.
        with self.assertRaises(ValueError):
            attempt_trail.record(
                self.trail_path, "alpha", "m", 1, 0.1, ts=1.0
            )

        for provider in ("", " \t "):
            with self.subTest(provider=provider):
                with self.assertRaises(ValueError):
                    attempt_trail.record(
                        self.trail_path, provider, "m", True,
                        0.1, ts=1.0,
                    )

        with self.assertRaises(ValueError):
            attempt_trail.record(
                self.trail_path, "bad\nprovider", "m", True,
                0.1, ts=1.0,
            )

        # Model identifiers are validated exactly like providers.
        for model in ("", "bad\nmodel", None):
            with self.subTest(model=model):
                with self.assertRaises(ValueError):
                    attempt_trail.record(
                        self.trail_path, "alpha", model, True,
                        0.1, ts=1.0,
                    )

    def test_deterministic_bytes_no_crlf(self):
        # Binary single-syscall append: on-disk bytes are platform-identical.
        attempt_trail.record(self.trail_path, "alpha", "m", True, 0.1, ts=1.0)
        with open(self.trail_path, "rb") as handle:
            raw = handle.read()
        expected = ('{"latency_s":0.1,"model":"m","ok":true,'
                    '"provider":"alpha","ts":1.0}\n').encode("utf-8")
        self.assertEqual(raw, expected)
        self.assertNotIn(b"\r", raw)

    def test_json_edge_lines_are_corrupt(self):
        # Non-dict JSON, extra-key objects, NaN/Infinity literals (which
        # json.loads happily accepts) and unicode bombs never reach the
        # statistics: every one of them counts as corrupt.
        attempt_trail.record(self.trail_path, "alpha", "m", True, 0.1, ts=1.0)
        with open(self.trail_path, "ab") as handle:
            handle.write(b"[1,2]\n")
            handle.write(b'"a string"\n')
            handle.write(b"42\n")
            handle.write(b'{"provider":"a","model":"m","ok":true,'
                         b'"latency_s":NaN,"ts":5}\n')
            handle.write(b'{"provider":"a","model":"m","ok":true,'
                         b'"latency_s":0.1,"ts":5,"extra":1}\n')
            handle.write(b'{"provider":"a","model":"m","ok":true,'
                         b'"latency_s":Infinity,"ts":5}\n')
        attempt_trail.record(self.trail_path, "beta", "m", True, 0.2, ts=2.0)

        result = attempt_trail.read(self.trail_path)
        self.assertEqual(len(result["records"]), 2)
        self.assertEqual(result["disclosure"]["lines"], 8)
        self.assertEqual(result["disclosure"]["kept"], 2)
        self.assertEqual(result["disclosure"]["corrupt"], 6)

    def test_deep_nesting_and_oversize_lines_never_crash(self):
        # Mistral-review regression: a JSON bomb must be counted corrupt,
        # never raise RecursionError; an oversize line is corrupt by cap.
        with open(self.trail_path, "wb") as handle:
            handle.write(b"[" * 50000 + b"]" * 50000 + b"\n")
            handle.write(b"a" * (2 << 20) + b"\n")
        result = attempt_trail.read(self.trail_path)
        self.assertEqual(result["records"], [])
        self.assertEqual(result["disclosure"]["corrupt"], 2)
        self.assertEqual(result["disclosure"]["lines"], 2)

    def test_missing_file_is_not_error(self):
        result = attempt_trail.read(self.trail_path)
        self.assertEqual(result["records"], [])
        self.assertEqual(result["disclosure"]["lines"], 0)
        self.assertEqual(result["disclosure"]["kept"], 0)
        self.assertEqual(result["disclosure"]["corrupt"], 0)
        self.assertEqual(
            result["disclosure"]["note"],
            "direct records only; corrupt lines skipped and counted, "
            "never repaired",
        )

    def test_corrupt_lines_skipped_and_disclosed(self):
        first = attempt_trail.record(
            self.trail_path, "alpha", "m", True, 0.1, ts=1.0
        )
        second = attempt_trail.record(
            self.trail_path, "alpha", "m", False, None, ts=2.0
        )
        with open(self.trail_path, "a", encoding="utf-8") as handle:
            handle.write("this is not json\n")
            handle.write(json.dumps({
                "provider": "alpha", "model": "m",
                "ok": True, "latency_s": 0.2,
            }) + "\n")
        third = attempt_trail.record(
            self.trail_path, "beta", "m", True, 0.3, ts=3.0
        )

        result = attempt_trail.read(self.trail_path)
        self.assertEqual(result["records"], [first, second, third])
        self.assertEqual(result["disclosure"]["lines"], 5)
        self.assertEqual(result["disclosure"]["kept"], 3)
        self.assertEqual(result["disclosure"]["corrupt"], 2)

    def test_invalid_utf8_line_is_corrupt_not_fatal(self):
        # Regression (agent cleanup fix): a line with bytes that are not
        # valid UTF-8 must be counted as corrupt, never crash the read.
        attempt_trail.record(self.trail_path, "alpha", "m", True, 0.1, ts=1.0)
        with open(self.trail_path, "ab") as handle:
            handle.write(b'\xff\xfe{"provider":"x"}\n')
        attempt_trail.record(self.trail_path, "beta", "m", True, 0.2, ts=2.0)

        result = attempt_trail.read(self.trail_path)
        self.assertEqual(len(result["records"]), 2)
        self.assertEqual(result["disclosure"]["lines"], 3)
        self.assertEqual(result["disclosure"]["kept"], 2)
        self.assertEqual(result["disclosure"]["corrupt"], 1)
        self.assertEqual(result["records"][0]["provider"], "alpha")
        self.assertEqual(result["records"][1]["provider"], "beta")

    def test_scorecard_from_trail(self):
        attempt_trail.record(
            self.trail_path, "alpha", "m", True, 0.1, ts=1000.0
        )
        attempt_trail.record(
            self.trail_path, "alpha", "m", False, None, ts=1100.0
        )
        attempt_trail.record(
            self.trail_path, "alpha", "m", True, 0.2, ts=1200.0
        )
        attempt_trail.record(
            self.trail_path, "beta", "m", True, 0.3, ts=1200.0
        )

        result = attempt_trail.scorecard_from_trail(
            self.trail_path, window_s=150.0, min_samples=1
        )
        self.assertIn("cards", result)
        self.assertEqual(
            result["trail"], {"lines": 4, "kept": 4, "corrupt": 0}
        )
        self.assertEqual(result["window_s"], 150.0)
        self.assertEqual(result["min_samples"], 1)
        self.assertEqual(len(result["cards"]), 2)
        # alpha:m keeps its two freshest rows (window per card); beta:m one.
        self.assertEqual(
            sorted(card["samples"] for card in result["cards"].values()),
            [1, 2],
        )

    def test_budget_uses_each_cards_window_and_retains_corrupt_count(self):
        for args in [("a", "m", False, 0.01, 9), ("a", "m", True, None, 10),
                     ("a", "m", True, -1.0, 10), ("a", "m", True, 0.20, 10),
                     ("b", "m", False, None, 4), ("b", "m", True, 0.30, 4)]:
            attempt_trail.record(self.trail_path, *args)
        with open(self.trail_path, "a", encoding="utf-8") as handle:
            handle.write("invalid JSON\n")

        result = attempt_trail.scorecard_from_trail(
            self.trail_path, window_s=0, latency_budget_s=0.20)
        self.assertEqual(result["trail"], {"lines": 7, "kept": 6, "corrupt": 1})
        cards = result["latency_budget"]["cards"]
        self.assertEqual(cards["a:m"]["attempts"], 3)
        self.assertEqual(cards["a:m"]["successes_within_budget"], 1)
        self.assertEqual(cards["a:m"]["successes_without_valid_latency"], 2)
        self.assertEqual(cards["a:m"]["confirmed_share"], 1 / 3)
        self.assertEqual(cards["a:m"]["possible_share"], 1)
        self.assertEqual(cards["b:m"]["attempts"], 2)
        self.assertEqual(cards["b:m"]["possible_share"], 0)

    def test_scorecard_from_trail_empty(self):
        result = attempt_trail.scorecard_from_trail(self.trail_path)
        self.assertEqual(result["cards"], {})
        self.assertEqual(
            result["trail"], {"lines": 0, "kept": 0, "corrupt": 0}
        )

    def test_window_zero_passes_through_to_scorecard(self):
        attempt_trail.record(self.trail_path, "alpha", "m", True, 0.1, ts=100.0)
        attempt_trail.record(self.trail_path, "alpha", "m", True, 0.2, ts=101.0)
        result = attempt_trail.scorecard_from_trail(
            self.trail_path, window_s=0, min_samples=1
        )
        self.assertEqual(result["window_s"], 0)
        # Exact-latest only: the ts=101 row survives, ts=100 is dropped.
        self.assertEqual(result["cards"]["alpha:m"]["samples"], 1)

    def test_doctrine_never_qualifies(self):
        attempt_trail.record(
            self.trail_path, "alpha", "m", True, 0.1, ts=1.0
        )
        result = attempt_trail.scorecard_from_trail(
            self.trail_path, min_samples=1
        )
        self.assertIn("qualifies nothing", result["note"])
        self.assertTrue(result["cards"])
        for card in result["cards"].values():
            for key in ("qualified", "armed", "actionable"):
                self.assertNotIn(key, card)

    def test_corrupt_trail_never_invents_records(self):
        with open(self.trail_path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "provider": "alpha", "model": "m", "ok": True,
                "latency_s": 0.1, "ts": "abc",
            }) + "\n")

        trail = attempt_trail.read(self.trail_path)
        self.assertEqual(trail["records"], [])
        self.assertEqual(trail["disclosure"]["corrupt"], 1)

        result = attempt_trail.scorecard_from_trail(self.trail_path)
        self.assertEqual(result["cards"], {})
        self.assertEqual(
            result["trail"], {"lines": 1, "kept": 0, "corrupt": 1}
        )


if __name__ == "__main__":
    unittest.main()