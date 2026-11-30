"""Tests for selection.pinned_models: a user pin overrides the cost rule for one creator's seat."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from peer_review.config import default_config, load_config, normalize_pinned_models
from peer_review.lineup_store import LineupStore
from peer_review.models import BenchmarkSnapshot, Lineup, SeatConfig, VariantRecord
from peer_review.selector import PIN_OVERRIDE_REASON, evaluate_selection, resolve_pinned_models
from peer_review.smoke_test import SmokeTestResult
from peer_review.updater import run_lineup_update

SRC = "https://artificialanalysis.ai/agents/coding-agents"


def _v(vid: str, creator: str, release: str, effort: str, score: float | None, cost: float | None) -> VariantRecord:
    return VariantRecord(
        variant_id=vid,
        creator_slug=creator,
        creator_name=creator.capitalize(),
        model_release=release,
        model_version=f"{release} ({effort.capitalize()})",
        agent_slug="cli",
        agent_name="CLI",
        effort=effort,
        coding_agent_index=score,
        cost_per_task_usd=cost,
        index_version="v2.1",
        source_url=SRC,
        fetched_at_utc="2026-11-26T00:00:00Z",
        eval_count=3,
        index_component_count=3,
    )


def _entry(creator: str, release: str, model_id: str, efforts: list[str]) -> dict:
    return {
        "creator_slug": creator,
        "match_model_release": release,
        "efforts": efforts,
        "provider": creator,
        "backend": "cli",
        "model_id": model_id,
        "context_window": 200000,
        "capabilities": ["coding", "reasoning"],
    }


def _snap(variants: list[VariantRecord]) -> BenchmarkSnapshot:
    return BenchmarkSnapshot(
        index_version="v2.1",
        source_url=SRC,
        fetched_at_utc="2026-11-26T00:00:00Z",
        variants=variants,
    )


def _seat(seat_id: str, v: VariantRecord, model_id: str) -> SeatConfig:
    return SeatConfig(
        seat_id, v.creator_slug, v.creator_name, v.creator_slug, "cli", model_id,
        v.model_version, v.effort, "CLI", v.variant_id, v.coding_agent_index, v.cost_per_task_usd, "v2.1",
    )


def _lineup(seats: list[SeatConfig]) -> Lineup:
    return Lineup(
        schema_version="1.0",
        revision=1,
        activated_at_utc="2026-11-25T00:00:00Z",
        index_version="v2.1",
        source_url=SRC,
        k_cost_doubling=5.0,
        quality_buffer=3.0,
        seats=seats,
    )


# Alpha-1 is cheap and nearly as good as Alpha-2: the cost rule (K = 5) keeps Alpha-1.
A1_MAX = _v("a1-max", "alpha", "Alpha-1", "max", 52.16, 1.51)
A2_HIGH = _v("a2-high", "alpha", "Alpha-2", "high", 52.28, 2.37)
A2_XHIGH = _v("a2-xhigh", "alpha", "Alpha-2", "xhigh", 53.12, 3.20)
A2_MAX = _v("a2-max", "alpha", "Alpha-2", "max", 53.47, 5.12)
A_MINI = _v("a-mini", "alpha", "Alpha-Mini", "high", 40.0, 0.10)
B1 = _v("b1-high", "beta", "Beta-1", "high", 58.24, 7.51)
G1 = _v("g1-high", "gamma", "Gamma-1", "high", 58.64, 6.86)
ALL = [A1_MAX, A2_HIGH, A2_XHIGH, A2_MAX, A_MINI, B1, G1]

CATALOG = [
    _entry("alpha", "Alpha-1", "alpha-1", ["max"]),
    _entry("alpha", "Alpha-2", "alpha-2", ["high", "xhigh", "max"]),
    _entry("alpha", "Alpha-Mini", "alpha-mini", ["high"]),
    _entry("beta", "Beta-1", "beta-1", ["high"]),
    _entry("gamma", "Gamma-1", "gamma-1", ["high"]),
]


def _cfg(pins: dict | None = None, catalog: list[dict] | None = None) -> dict:
    cfg = default_config()
    cfg["catalog"] = list(catalog if catalog is not None else CATALOG)
    if pins is not None:
        cfg["selection"]["pinned_models"] = pins
    return cfg


def _active() -> Lineup:
    return _lineup([_seat("seat-1", A1_MAX, "alpha-1"), _seat("seat-2", B1, "beta-1"), _seat("seat-3", G1, "gamma-1")])


class PinnedSelectionTest(unittest.TestCase):
    def test_without_pin_cost_rule_keeps_cheaper_model(self) -> None:
        res = evaluate_selection(_snap(ALL), _cfg(), active_lineup=_active())
        self.assertFalse(res.incomplete)
        self.assertEqual(res.selected_by_creator["alpha"].variant.variant_id, "a1-max")
        self.assertEqual([p for p in res.proposed_changes if p.should_switch], [])
        self.assertFalse(any(p.pinned for p in res.proposed_changes))
        self.assertFalse(any(d.kind == "hold_pin_unavailable" for d in res.decisions))

    def test_empty_pins_behave_like_no_pins(self) -> None:
        plain = evaluate_selection(_snap(ALL), _cfg(), active_lineup=_active())
        empty = evaluate_selection(_snap(ALL), _cfg({}), active_lineup=_active())
        self.assertEqual(
            {k: v.variant.variant_id for k, v in plain.selected_by_creator.items()},
            {k: v.variant.variant_id for k, v in empty.selected_by_creator.items()},
        )
        self.assertEqual(plain.frontier_floor, empty.frontier_floor)
        self.assertEqual(len(plain.decisions), len(empty.decisions))

    def test_pin_with_effort_forces_switch_despite_negative_advantage(self) -> None:
        cfg = _cfg({"alpha": {"model_release": "Alpha-2", "effort": "xhigh"}})
        res = evaluate_selection(_snap(ALL), cfg, active_lineup=_active())
        self.assertFalse(res.incomplete)
        switches = [p for p in res.proposed_changes if p.should_switch]
        self.assertEqual(len(switches), 1)
        sw = switches[0]
        self.assertEqual(sw.seat_id, "seat-1")
        self.assertEqual(sw.candidate.variant.variant_id, "a2-xhigh")
        self.assertTrue(sw.pinned)
        self.assertEqual(sw.reason, PIN_OVERRIDE_REASON)
        self.assertIsNotNone(sw.advantage)
        self.assertLess(sw.advantage or 0.0, 0.0)  # cost rule alone would have rejected it
        # The pin does not move the Frontier floor (still computed on all usable variants).
        self.assertAlmostEqual(res.frontier_reference_score or 0.0, 53.47)
        # Only one variant is selectable for alpha, so no rejected_peak is reported for it.
        self.assertFalse(any(d.kind == "rejected_peak" and d.creator_name == "Alpha" for d in res.decisions))

    def test_pin_without_effort_lets_cost_rule_pick_effort_inside_release(self) -> None:
        cfg = _cfg({"alpha": {"model_release": "Alpha-2"}})
        res = evaluate_selection(_snap(ALL), cfg, active_lineup=_active())
        switches = [p for p in res.proposed_changes if p.should_switch]
        self.assertEqual(len(switches), 1)
        self.assertEqual(switches[0].candidate.variant.variant_id, "a2-high")
        self.assertTrue(switches[0].pinned)
        rejected = [d for d in res.decisions if d.kind == "rejected_peak" and d.creator_name == "Alpha"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].active_model, "Alpha-2")
        self.assertEqual(rejected[0].candidate_model, "Alpha-2")
        self.assertEqual(rejected[0].candidate_effort, "max")

    def test_seat_already_on_pinned_release_uses_normal_cost_rule(self) -> None:
        cfg = _cfg({"alpha": {"model_release": "Alpha-2"}})
        active = _lineup([_seat("seat-1", A2_MAX, "alpha-2"), _seat("seat-2", B1, "beta-1"), _seat("seat-3", G1, "gamma-1")])
        res = evaluate_selection(_snap(ALL), cfg, active_lineup=active)
        switches = [p for p in res.proposed_changes if p.should_switch]
        self.assertEqual(len(switches), 1)
        self.assertEqual(switches[0].candidate.variant.variant_id, "a2-high")
        self.assertFalse(switches[0].pinned)  # decided by positive economic advantage, not by the pin
        self.assertGreater(switches[0].advantage or 0.0, 0.0)

    def test_seat_already_matching_pin_stays_untouched(self) -> None:
        cfg = _cfg({"alpha": {"model_release": "Alpha-2", "effort": "xhigh"}})
        active = _lineup([_seat("seat-1", A2_XHIGH, "alpha-2"), _seat("seat-2", B1, "beta-1"), _seat("seat-3", G1, "gamma-1")])
        res = evaluate_selection(_snap(ALL), cfg, active_lineup=active)
        self.assertEqual([p for p in res.proposed_changes if p.should_switch], [])

    def test_unsatisfiable_pin_missing_release_holds_active_seat(self) -> None:
        cfg = _cfg({"alpha": {"model_release": "Alpha-9"}})
        res = evaluate_selection(_snap(ALL), cfg, active_lineup=_active())
        self.assertFalse(res.incomplete)
        self.assertNotIn("alpha", res.selected_by_creator)  # never falls back to Alpha-1 / Alpha-2
        self.assertEqual([p for p in res.proposed_changes if p.seat_id == "seat-1"], [])
        holds = [d for d in res.decisions if d.kind == "hold_pin_unavailable"]
        self.assertEqual(len(holds), 1)
        self.assertEqual(holds[0].seat_id, "seat-1")
        self.assertEqual(holds[0].active_model, "Alpha-1 (Max)")
        self.assertEqual(holds[0].candidate_model, "Alpha-9")
        self.assertTrue(holds[0].pinned)
        self.assertTrue(any("Alpha-9" in g and "no usable benchmark variant" in g for g in res.data_gaps))

    def test_unsatisfiable_pin_below_frontier_floor_holds_active_seat(self) -> None:
        cfg = _cfg({"alpha": {"model_release": "Alpha-Mini"}})
        res = evaluate_selection(_snap(ALL), cfg, active_lineup=_active())
        self.assertFalse(res.incomplete)
        self.assertEqual([p for p in res.proposed_changes if p.should_switch], [])
        holds = [d for d in res.decisions if d.kind == "hold_pin_unavailable"]
        self.assertEqual(len(holds), 1)
        self.assertIn("below the Frontier floor", holds[0].reason)

    def test_unsatisfiable_pin_with_data_gap_holds_active_seat(self) -> None:
        gap = _v("a2-xhigh", "alpha", "Alpha-2", "xhigh", 53.12, None)  # cost missing
        cfg = _cfg({"alpha": {"model_release": "Alpha-2", "effort": "xhigh"}})
        res = evaluate_selection(_snap([A1_MAX, A2_HIGH, gap, A2_MAX, B1, G1]), cfg, active_lineup=_active())
        self.assertEqual([p for p in res.proposed_changes if p.should_switch], [])
        self.assertEqual(len([d for d in res.decisions if d.kind == "hold_pin_unavailable"]), 1)

    def test_held_seat_of_unsatisfiable_pin_is_not_given_to_new_creator(self) -> None:
        delta = _v("d1-high", "delta", "Delta-1", "high", 59.0, 1.00)
        catalog = CATALOG + [_entry("delta", "Delta-1", "delta-1", ["high"])]
        cfg = _cfg({"alpha": {"model_release": "Alpha-9"}}, catalog)
        res = evaluate_selection(_snap(ALL + [delta]), cfg, active_lineup=_active())
        self.assertFalse(res.incomplete)
        switches = [p for p in res.proposed_changes if p.should_switch]
        self.assertTrue(switches)
        self.assertTrue(all(p.seat_id != "seat-1" for p in switches))
        self.assertTrue(all(p.candidate.variant.creator_slug == "delta" for p in switches))

    def test_pinned_seat_is_reserved_against_new_creator(self) -> None:
        a = _v("a1", "alpha", "Alpha-1", "high", 80.0, 4.00)  # weakest selection value (70)
        b = _v("b1", "beta", "Beta-1", "high", 82.0, 1.50)
        g = _v("g1", "gamma", "Gamma-1", "high", 80.0, 1.20)
        d = _v("d1", "delta", "Delta-1", "high", 81.0, 1.00)
        catalog = [
            _entry("alpha", "Alpha-1", "alpha-1", ["high"]),
            _entry("beta", "Beta-1", "beta-1", ["high"]),
            _entry("gamma", "Gamma-1", "gamma-1", ["high"]),
            _entry("delta", "Delta-1", "delta-1", ["high"]),
        ]
        active = _lineup([_seat("seat-1", a, "alpha-1"), _seat("seat-2", b, "beta-1"), _seat("seat-3", g, "gamma-1")])

        unpinned = evaluate_selection(_snap([a, b, g, d]), _cfg(None, catalog), active_lineup=active)
        sw = [p for p in unpinned.proposed_changes if p.should_switch]
        self.assertEqual([(p.seat_id, p.candidate.variant.creator_slug) for p in sw], [("seat-1", "delta")])

        pinned = evaluate_selection(
            _snap([a, b, g, d]), _cfg({"alpha": {"model_release": "Alpha-1"}}, catalog), active_lineup=active
        )
        sw = [p for p in pinned.proposed_changes if p.should_switch]
        self.assertEqual([(p.seat_id, p.candidate.variant.creator_slug) for p in sw], [("seat-3", "delta")])
        self.assertFalse(sw[0].pinned)

    def test_pinned_new_creator_takes_weakest_seat_despite_negative_advantage(self) -> None:
        a = _v("a1", "alpha", "Alpha-1", "high", 84.0, 1.00)
        b = _v("b1", "beta", "Beta-1", "high", 82.0, 1.00)
        g = _v("g1", "gamma", "Gamma-1", "high", 81.0, 1.00)  # weakest seat
        d = _v("d1", "delta", "Delta-1", "high", 80.0, 8.00)  # poor value, but pinned
        catalog = [
            _entry("alpha", "Alpha-1", "alpha-1", ["high"]),
            _entry("beta", "Beta-1", "beta-1", ["high"]),
            _entry("gamma", "Gamma-1", "gamma-1", ["high"]),
            _entry("delta", "Delta-1", "delta-1", ["high"]),
        ]
        active = _lineup([_seat("seat-1", a, "alpha-1"), _seat("seat-2", b, "beta-1"), _seat("seat-3", g, "gamma-1")])
        res = evaluate_selection(
            _snap([a, b, g, d]), _cfg({"delta": {"model_release": "Delta-1"}}, catalog), active_lineup=active
        )
        sw = [p for p in res.proposed_changes if p.should_switch]
        self.assertEqual([(p.seat_id, p.candidate.variant.creator_slug) for p in sw], [("seat-3", "delta")])
        self.assertTrue(sw[0].pinned)
        self.assertLess(sw[0].advantage or 0.0, 0.0)

    def test_initial_staffing_seats_pinned_creator_first(self) -> None:
        a = _v("a1", "alpha", "Alpha-1", "high", 84.0, 1.00)
        b = _v("b1", "beta", "Beta-1", "high", 82.0, 1.00)
        g = _v("g1", "gamma", "Gamma-1", "high", 81.0, 1.00)
        d = _v("d1", "delta", "Delta-1", "high", 80.0, 8.00)  # 4th by value without a pin
        catalog = [
            _entry("alpha", "Alpha-1", "alpha-1", ["high"]),
            _entry("beta", "Beta-1", "beta-1", ["high"]),
            _entry("gamma", "Gamma-1", "gamma-1", ["high"]),
            _entry("delta", "Delta-1", "delta-1", ["high"]),
        ]
        plain = evaluate_selection(_snap([a, b, g, d]), _cfg(None, catalog))
        self.assertNotIn("delta", [s.creator_slug for s in plain.top_frontier_seats])
        res = evaluate_selection(_snap([a, b, g, d]), _cfg({"delta": {"model_release": "Delta-1"}}, catalog))
        seated = [p.candidate.variant.creator_slug for p in res.proposed_changes]
        self.assertEqual(seated[0], "delta")
        self.assertEqual(sorted(seated), ["alpha", "beta", "delta"])
        self.assertTrue(res.proposed_changes[0].pinned)

    def test_initial_staffing_with_unsatisfiable_pin_leaves_creator_out_and_reports(self) -> None:
        res = evaluate_selection(_snap(ALL), _cfg({"alpha": {"model_release": "Alpha-9"}}))
        self.assertTrue(res.incomplete)  # only beta + gamma remain; alpha is never silently substituted
        self.assertIn("Alpha-9", res.incomplete_reason)
        self.assertEqual(len([d for d in res.decisions if d.kind == "hold_pin_unavailable"]), 1)


class PinnedConfigValidationTest(unittest.TestCase):
    def test_valid_pins_are_normalized(self) -> None:
        cfg = _cfg({"Alpha": {"model_release": " Alpha-2 ", "effort": "XHigh"}, "beta": {"model_release": "Beta-1"}})
        self.assertEqual(
            normalize_pinned_models(cfg),
            {
                "alpha": {"model_release": "Alpha-2", "effort": "xhigh"},
                "beta": {"model_release": "Beta-1", "effort": None},
            },
        )
        pins = resolve_pinned_models(cfg)
        self.assertEqual(pins["alpha"].label, "Alpha-2 (xhigh)")
        self.assertEqual(pins["beta"].label, "Beta-1")

    def test_absent_or_empty_pins_are_allowed(self) -> None:
        self.assertEqual(normalize_pinned_models(_cfg()), {})
        self.assertEqual(normalize_pinned_models(_cfg({})), {})
        cfg = _cfg()
        cfg["selection"]["pinned_models"] = None
        self.assertEqual(normalize_pinned_models(cfg), {})

    def test_invalid_pins_raise_clear_errors(self) -> None:
        bad_inputs = [
            (["alpha"], "must be an object"),
            ({"omega": {"model_release": "Omega-1"}}, "unknown creator_slug"),
            ({"alpha": "Alpha-2"}, "must be an object with model_release"),
            ({"alpha": {"model_release": ""}}, "model_release must be a non-empty string"),
            ({"alpha": {"model_release": "   "}}, "model_release must be a non-empty string"),
            ({"alpha": {"effort": "high"}}, "model_release must be a non-empty string"),
            ({"alpha": {"model_release": "Alpha-2", "effort": "turbo"}}, "effort"),
            ({"alpha": {"model_release": "Alpha-2", "effort": 3}}, "effort must be a string"),
            ({"alpha": {"model_release": "Alpha-2", "efort": "high"}}, "unknown key"),
            ({"alpha": {"model_release": "Alpha\n2"}}, "model_release must be a non-empty string"),
        ]
        for pins, fragment in bad_inputs:
            with self.subTest(pins=pins):
                with self.assertRaises(ValueError) as ctx:
                    normalize_pinned_models(_cfg(pins))  # type: ignore[arg-type]
                self.assertIn(fragment, str(ctx.exception))
                with self.assertRaises(ValueError):
                    evaluate_selection(_snap(ALL), _cfg(pins), active_lineup=_active())  # type: ignore[arg-type]

    def test_more_than_three_pins_rejected(self) -> None:
        catalog = CATALOG + [_entry("delta", "Delta-1", "delta-1", ["high"])]
        pins = {c: {"model_release": "X"} for c in ("alpha", "beta", "gamma", "delta")}
        with self.assertRaises(ValueError) as ctx:
            normalize_pinned_models(_cfg(pins, catalog))
        self.assertIn("at most 3", str(ctx.exception))

    def test_load_config_validates_and_normalizes_pins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            good = base / "good.json"
            good.write_text(
                json.dumps({
                    "state_dir": str(base / "state"),
                    "catalog": CATALOG,
                    "selection": {"pinned_models": {"ALPHA": {"model_release": "Alpha-2", "effort": "xhigh"}}},
                }),
                encoding="utf-8",
            )
            good.chmod(0o600)
            cfg = load_config(good)
            self.assertEqual(
                cfg["selection"]["pinned_models"], {"alpha": {"model_release": "Alpha-2", "effort": "xhigh"}}
            )
            # Normalized output must stay valid input (selector re-validates on every run).
            self.assertEqual(resolve_pinned_models(cfg)["alpha"].effort, "xhigh")

            bad = base / "bad.json"
            bad.write_text(
                json.dumps({
                    "state_dir": str(base / "state"),
                    "catalog": CATALOG,
                    "selection": {"pinned_models": {"omega": {"model_release": "Omega-1"}}},
                }),
                encoding="utf-8",
            )
            bad.chmod(0o600)
            with self.assertRaises(ValueError):
                load_config(bad)


class PinnedUpdaterTest(unittest.TestCase):
    def _cfg(self, state_dir: str, pins: dict | None = None) -> dict:
        cfg = _cfg(pins)
        cfg["state_dir"] = state_dir
        cfg["notifications"]["language"] = "de"
        return cfg

    def test_pin_switch_is_smoke_tested_activated_and_notified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok = lambda seat, c: SmokeTestResult(True, "ok", "abc123")
            out1 = run_lineup_update(self._cfg(tmp), snapshot=_snap(ALL), smoke_tester=ok)
            self.assertTrue(out1.ok and out1.changed)
            store = LineupStore(tmp)
            first = store.load_active()
            assert first is not None
            self.assertEqual([s for s in first.seats if s.creator_slug == "alpha"][0].model_id, "alpha-1")

            pinned_cfg = self._cfg(tmp, {"alpha": {"model_release": "Alpha-2", "effort": "xhigh"}})

            # Smoke test stays mandatory: a failing pinned model must not be activated.
            fail_a2 = lambda seat, c: SmokeTestResult(seat.model_id != "alpha-2", "403 model rejected", "def456")
            out_fail = run_lineup_update(pinned_cfg, snapshot=_snap(ALL), smoke_tester=fail_a2)
            self.assertTrue(out_fail.ok)
            self.assertFalse(out_fail.changed)
            self.assertTrue(any(n["kind"] == "hold_smoke_failed" for n in out_fail.emitted_notifications))
            held = store.load_active()
            assert held is not None
            self.assertEqual([s for s in held.seats if s.creator_slug == "alpha"][0].model_id, "alpha-1")

            tested: list[str] = []

            def ok_recording(seat, c):
                tested.append(f"{seat.model_id}:{seat.effort}")
                return SmokeTestResult(True, "ok", "abc123")

            out2 = run_lineup_update(pinned_cfg, snapshot=_snap(ALL), smoke_tester=ok_recording)
            self.assertTrue(out2.ok and out2.changed)
            self.assertEqual(tested, ["alpha-2:xhigh"])
            active = store.load_active()
            assert active is not None
            self.assertEqual(active.revision, first.revision + 1)
            alpha = [s for s in active.seats if s.creator_slug == "alpha"][0]
            first_alpha_seat_id = [s for s in first.seats if s.creator_slug == "alpha"][0].seat_id
            self.assertEqual((alpha.seat_id, alpha.model_id, alpha.effort), (first_alpha_seat_id, "alpha-2", "xhigh"))
            others_before = {s.creator_slug: s.variant_id for s in first.seats if s.creator_slug != "alpha"}
            others_after = {s.creator_slug: s.variant_id for s in active.seats if s.creator_slug != "alpha"}
            self.assertEqual(others_before, others_after)

            switches = [n for n in out2.emitted_notifications if n["kind"] == "switch"]
            self.assertEqual(len(switches), 1)
            self.assertIn("Feste Vorgabe (selection.pinned_models)", switches[0]["message"])
            self.assertIn("Kostenregel ist für diesen Platz übersteuert", switches[0]["message"])
            self.assertTrue(switches[0]["decision"]["pinned"])

            # Identical re-run: nothing changes, nothing is notified again.
            out3 = run_lineup_update(pinned_cfg, snapshot=_snap(ALL), smoke_tester=ok)
            self.assertTrue(out3.ok)
            self.assertFalse(out3.changed)
            self.assertEqual(out3.emitted_notifications, [])

            # Removing the pin hands the seat back to the cost rule (Alpha-1 wins again).
            out4 = run_lineup_update(self._cfg(tmp), snapshot=_snap(ALL), smoke_tester=ok)
            self.assertTrue(out4.ok and out4.changed)
            back = store.load_active()
            assert back is not None
            self.assertEqual([s for s in back.seats if s.creator_slug == "alpha"][0].model_id, "alpha-1")
            unpinned_switch = [n for n in out4.emitted_notifications if n["kind"] == "switch"][0]
            self.assertNotIn("Feste Vorgabe", unpinned_switch["message"])

    def test_unsatisfiable_pin_keeps_lineup_and_notifies_in_german(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok = lambda seat, c: SmokeTestResult(True, "ok", "abc123")
            run_lineup_update(self._cfg(tmp), snapshot=_snap(ALL), smoke_tester=ok)
            store = LineupStore(tmp)
            before = store.load_active()
            assert before is not None

            cfg = self._cfg(tmp, {"alpha": {"model_release": "Alpha-9"}})
            out = run_lineup_update(cfg, snapshot=_snap(ALL), smoke_tester=ok)
            self.assertTrue(out.ok)
            self.assertFalse(out.changed)
            after = store.load_active()
            assert after is not None
            self.assertEqual(after.revision, before.revision)
            self.assertEqual([s.variant_id for s in after.seats], [s.variant_id for s in before.seats])
            holds = [n for n in out.emitted_notifications if n["kind"] == "hold_pin_unavailable"]
            self.assertEqual(len(holds), 1)
            self.assertIn("Feste Vorgabe nicht erfüllbar", holds[0]["message"])
            self.assertIn("Alpha-1 (Max) (max) bleibt aktiv", holds[0]["message"])
            self.assertIn("Alpha-9", holds[0]["message"])
            self.assertTrue(any("Alpha-9" in g for g in out.data_gaps))

            # English wording for the same decision.
            cfg_en = self._cfg(tmp, {"alpha": {"model_release": "Alpha-9", "effort": "max"}})
            cfg_en["notifications"]["language"] = "en"
            out_en = run_lineup_update(cfg_en, snapshot=_snap(ALL), smoke_tester=ok)
            holds_en = [n for n in out_en.emitted_notifications if n["kind"] == "hold_pin_unavailable"]
            self.assertEqual(len(holds_en), 1)
            self.assertIn("Pinned model not selectable", holds_en[0]["message"])
            self.assertIn("stays active", holds_en[0]["message"])

    def test_initial_staffing_fallback_stays_inside_pinned_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp, {"alpha": {"model_release": "Alpha-2"}})
            # Cost rule picks Alpha-2 high first; its smoke test fails -> only other Alpha-2 efforts may follow.
            tested: list[str] = []

            def tester(seat, c):
                tested.append(f"{seat.model_id}:{seat.effort}")
                return SmokeTestResult(not (seat.model_id == "alpha-2" and seat.effort == "high"), "detail", "abc123")

            out = run_lineup_update(cfg, snapshot=_snap(ALL), smoke_tester=tester)
            self.assertTrue(out.ok and out.changed)
            active = LineupStore(tmp).load_active()
            assert active is not None
            alpha = [s for s in active.seats if s.creator_slug == "alpha"][0]
            self.assertEqual(alpha.model_id, "alpha-2")
            self.assertNotEqual(alpha.effort, "high")
            self.assertNotIn("alpha-1:max", tested)
            self.assertNotIn("alpha-mini:high", tested)

    def test_dry_run_with_pin_changes_nothing_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok = lambda seat, c: SmokeTestResult(True, "ok", "abc123")
            run_lineup_update(self._cfg(tmp), snapshot=_snap(ALL), smoke_tester=ok)
            store = LineupStore(tmp)
            before = store.load_active()
            assert before is not None
            cfg = self._cfg(tmp, {"alpha": {"model_release": "Alpha-2", "effort": "xhigh"}})
            out = run_lineup_update(cfg, snapshot=_snap(ALL), dry_run=True, skip_smoke_test=True)
            self.assertTrue(out.ok and out.changed)
            self.assertEqual(out.emitted_notifications, [])
            after = store.load_active()
            assert after is not None
            self.assertEqual(after.revision, before.revision)


if __name__ == "__main__":
    unittest.main()
