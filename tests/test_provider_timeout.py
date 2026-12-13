"""Tests for the time limit of one model call: per provider, with the review default as fallback."""
from __future__ import annotations

import unittest

from peer_review.adapters import AdapterError, _effective_timeout, invoke_model
from peer_review.config import default_config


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


if __name__ == "__main__":
    unittest.main()
