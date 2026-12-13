"""Tests for the time limit of one model call: per provider, with the review default as fallback."""
from __future__ import annotations

import unittest

from peer_review.adapters import AdapterError, _effective_timeout, invoke_model
from peer_review.config import default_config, validate_timeouts


class EffectiveTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.cfg = default_config()
        self.cfg["review"]["timeout_seconds"] = 600

    def test_review_default_applies_without_a_provider_value(self):
        self.assertEqual(_effective_timeout(None, "google", {}, self.cfg), 600)

    def test_provider_value_applies_to_that_provider_only(self):
        self.assertEqual(_effective_timeout(None, "google", {"timeout_seconds": 900}, self.cfg), 900)
        self.assertEqual(_effective_timeout(None, "openai", {}, self.cfg), 600)

    def test_explicit_argument_wins(self):
        self.assertEqual(_effective_timeout(120, "google", {"timeout_seconds": 900}, self.cfg), 120)

    def test_invalid_provider_values_are_refused(self):
        for bad in (0, -5, 3601, "900", 12.5, True):
            with self.assertRaises(AdapterError, msg=repr(bad)):
                _effective_timeout(None, "google", {"timeout_seconds": bad}, self.cfg)

    def test_invoke_model_refuses_an_invalid_provider_value_before_any_call(self):
        self.cfg["providers"] = {"google": {"cli_type": "agy", "binary": "/nonexistent/agy", "timeout_seconds": "soon"}}
        with self.assertRaisesRegex(AdapterError, "providers.google.timeout_seconds"):
            invoke_model(
                provider="google", backend="cli", model_id="gemini-4-neon", effort="high", prompt="hi", config=self.cfg
            )


class LoadTimeCheckTests(unittest.TestCase):
    def test_valid_values_pass(self):
        cfg = default_config()
        cfg["providers"] = {"google": {"timeout_seconds": 900}, "openai": {}}
        validate_timeouts(cfg)

    def test_invalid_provider_values_are_refused_at_load_time(self):
        for bad in (0, 3601, "900", 12.5, True):
            cfg = default_config()
            cfg["providers"] = {"google": {"timeout_seconds": bad}}
            with self.assertRaisesRegex(ValueError, "providers.google.timeout_seconds", msg=repr(bad)):
                validate_timeouts(cfg)

    def test_invalid_review_default_is_refused_at_load_time(self):
        for bad in (0, -1, "600", 600.5, True):
            cfg = default_config()
            cfg["review"]["timeout_seconds"] = bad
            with self.assertRaisesRegex(ValueError, "review.timeout_seconds", msg=repr(bad)):
                validate_timeouts(cfg)

    def test_load_config_runs_the_check(self):
        import json
        import os
        import tempfile
        from pathlib import Path

        from peer_review.config import load_config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"providers": {"google": {"timeout_seconds": "soon"}}}), encoding="utf-8")
            os.chmod(path, 0o600)
            with self.assertRaisesRegex(ValueError, "providers.google.timeout_seconds"):
                load_config(path)


if __name__ == "__main__":
    unittest.main()
