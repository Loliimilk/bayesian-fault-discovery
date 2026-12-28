"""Budget, evidence and adaptation checks on synthetic search histories."""
import unittest
from unittest.mock import patch

from fault_discovery.acquisition import rank_candidates
from fault_discovery.fault_space import DelaySpace
from fault_discovery.gaussian_process import GPParameters, predict
from fault_discovery.search import ClientSearch, permutation
from test_gaussian_process import HEALTHY, trial
from test_gp_reference import store_space


STORE = store_space()
PARAMS = GPParameters(STORE)
FILTER = ("order", "catalog", "inventory", "pricing")
SMALL = GPParameters(DelaySpace("small", ("a", "b")))


def advance(search, *responses):
    for value in responses:
        decision = search.suggest()
        search.observe(decision.command, value, run_id=f"run-{len(search.attempts) + 1}")


def receipt(search, *, missing=False):
    command = search.suggest().command
    result, archive = trial(browse=None if missing else HEALTHY, command=command)
    result.update(C=command.cost, control_pass=None)
    archive["telemetry_problems"] = []
    return result, archive


class SearchState(unittest.TestCase):
    def test_seeded_order_covers_registry_without_replacement(self):
        order = permutation(STORE, seed=42)
        self.assertEqual(len(order), 1430)
        self.assertEqual(set(order), set(STORE.commands()))
        self.assertEqual(order, permutation(STORE, seed=42))
        self.assertNotEqual(order, permutation(STORE, seed=43))
        self.assertEqual(order[0].delays_ms, (0, 0, 0, 0, 800, 0, 50, 0, 0, 0, 0))

    def test_filter_preserves_shared_tie_order_and_full_dimensions(self):
        allowed = set(STORE.commands(FILTER))
        expected = tuple(c for c in permutation(STORE, seed=0) if c in allowed)
        search = ClientSearch(PARAMS, seed=0, budget=170, targets=FILTER[::-1])
        self.assertEqual(search.order, expected)
        self.assertEqual(len(search.order), 170)
        advance(search, 0, 0)
        self.assertEqual(search.suggest().command, expected[2])
        self.assertEqual(search.suggest().ties, 168)
        self.assertEqual(set(search.first_model.order), set(expected[2:]))

    def test_invalid_budget_seed_or_selection(self):
        for seed in (True, -1, 0.1, 2**32):
            with self.assertRaises(ValueError):
                ClientSearch(SMALL, seed=seed, budget=2)
        for budget in (True, 0, 1.5, 6):
            with self.assertRaises(ValueError):
                ClientSearch(SMALL, seed=0, budget=budget, targets=("a",))
        for targets in ([], ["other"], ["a", "a"]):
            with self.assertRaises(ValueError):
                ClientSearch(SMALL, seed=0, budget=1, targets=targets)

    def test_suggest_is_stable_and_free_even_after_initialization(self):
        search = ClientSearch(SMALL, seed=2**32 - 1, budget=4)
        for i in range(4):
            pending = search.suggest()
            self.assertIs(search.suggest(), pending)
            self.assertEqual(len(search.attempts), i)
            self.assertEqual(pending.remaining, len(search.order) - i)
            advance(search, 0.1)
            self.assertIs(search.attempts[-1].decision, pending)
        self.assertIsNone(search.suggest())
        self.assertTrue(search.remaining)

    def test_two_usable_responses_required_even_after_a_breach(self):
        search = ClientSearch(SMALL, seed=4, budget=6)
        with patch("fault_discovery.search.predict", side_effect=AssertionError):
            advance(search, None, 0.5, None)
            self.assertEqual(search.suggest().phase, "start")
            self.assertEqual(search.suggest().best_cost, search.order[1].cost)
            advance(search, -0.5)
        self.assertEqual(tuple(a.decision.command for a in search.attempts), search.order[:4])
        first = search.suggest()
        self.assertEqual(first.training, (2, 4))
        self.assertEqual(first.selected, first.shadow)
        self.assertEqual(first.command, first.frozen)
        self.assertEqual(set(search.first_model.order), set(search.order[4:]))

    def test_missing_after_fit_charges_budget_and_preserves_posterior(self):
        search = ClientSearch(SMALL, seed=8, budget=4)
        advance(search, -0.2, 0.2)
        third = search.suggest()
        initial = search.first_model
        advance(search, None)
        fourth = search.suggest()
        self.assertEqual(fourth.training, (1, 2))
        self.assertNotIn(third.command, search.remaining)
        self.assertIs(search.first_model, initial)
        self.assertEqual(fourth.selected, fourth.shadow)
        advance(search, None)
        self.assertEqual(len(search.observations), 2)
        self.assertIsNone(search.suggest())

    def test_all_missing_exhausts_pool_without_a_model(self):
        search = ClientSearch(SMALL, seed=0, budget=5, targets=["b"])
        advance(search, *([None] * 5))
        self.assertEqual(search.remaining, ())
        self.assertEqual(search.observations, ())
        self.assertIsNone(search.first_model)
        self.assertIsNone(search.suggest())
        with self.assertRaises(ValueError):
            search.observe(search.order[0], 0, run_id="extra")

    def test_exact_budget_consumes_each_command_once_even_after_early_breach(self):
        search = ClientSearch(SMALL, seed=7, budget=5, targets=["a"])
        advance(search, 0.1, 0.2, 0.3, 0.4, 0.5)
        self.assertEqual({a.decision.command for a in search.attempts}, set(search.order))
        self.assertEqual(len(search.observations), 5)
        self.assertEqual(search.remaining, ())
        self.assertIsNone(search.suggest())

    def test_rejects_unsolicited_replayed_or_malformed_outcomes_atomically(self):
        search = ClientSearch(SMALL, seed=7, budget=3)
        with self.assertRaises(ValueError):
            search.observe(search.order[0], 0, run_id="early")
        advance(search, 0)
        pending = search.suggest()
        for other in (SMALL.space.control, search.order[0], search.order[-1]):
            with self.assertRaises(ValueError):
                search.observe(other, 0, run_id="other")
        for value, name in ((0, "run-1"), (1, " "), (False, "x"), (100, "x"), (float("nan"), "x")):
            with self.assertRaises(ValueError):
                search.observe(pending.command, value, run_id=name)
        self.assertIs(search.suggest(), pending)
        self.assertEqual(len(search.attempts), 1)


class Adaptation(unittest.TestCase):
    def test_only_third_response_changes_unique_fourth_winner(self):
        branches = []
        for response in (-0.9, -0.05):
            search = ClientSearch(PARAMS, seed=42, budget=5)
            advance(search, 0.5, 0.1, response)
            third = search.attempts[2].decision
            fourth = search.suggest()
            self.assertEqual((third.phase, fourth.phase), ("improve", "improve"))
            self.assertEqual((third.ties, fourth.ties), (1, 1))
            self.assertEqual(fourth.eligible, 538)
            self.assertEqual(fourth.training, (1, 2, 3))
            self.assertEqual(fourth.best_cost, third.best_cost)
            self.assertEqual(fourth.frozen, fourth.shadow.prediction.command)
            self.assertNotEqual(fourth.command, fourth.frozen)
            branches.append((search, fourth))
        (left, a), (right, b) = branches
        self.assertEqual(left.remaining, right.remaining)
        self.assertEqual(left.first_model, right.first_model)
        self.assertEqual(a.shadow, b.shadow)
        self.assertEqual(a.command.delays_ms, (0, 0, 0, 0, 800, 0, 0, 0, 0, 0, 0))
        self.assertEqual(b.command.delays_ms, (0, 0, 0, 0, 400, 0, 0, 0, 0, 0, 0))

    def test_shadow_uses_current_cap_while_frozen_keeps_original_goal(self):
        search = ClientSearch(PARAMS, seed=42, budget=5)
        advance(search, -0.6, -0.25, 0.5)
        decision = search.suggest()
        self.assertEqual(search.attempts[-1].decision.phase, "first")
        self.assertEqual(decision.phase, "cap")
        self.assertFalse(decision.frozen.within_cap)
        self.assertTrue(decision.shadow.prediction.command.within_cap)
        self.assertTrue(decision.command.within_cap)
        self.assertEqual(decision.eligible, 879)

    def test_first_order_appends_initially_ineligible_points_by_latent_variance(self):
        search = ClientSearch(SMALL, seed=42, budget=6)
        advance(search, 1, 0.1)
        decision = search.suggest()
        self.assertLess(decision.eligible, decision.remaining)
        model = search.first_model
        head = model.order[:decision.eligible]
        self.assertEqual(head[0], decision.command)
        tail = [p for p in model.predictions if p.command not in head]
        tail.sort(key=lambda p: -round(p.latent_variance, 12))
        self.assertEqual(model.order, head + tuple(p.command for p in tail))
        self.assertEqual(set(model.order), set(search.remaining))

    def test_each_update_matches_fresh_fit_and_two_row_reference(self):
        params = GPParameters(SMALL.space, lengths=(0.2, 0.8), noise_variance=0.03)
        search = ClientSearch(params, seed=91, budget=9)
        advance(search, None, -0.2, 0)
        for value in (1, None, 0.4, -0.7, 0, None):
            pick = search.suggest()
            rows, pool = search.observations, search.remaining
            expected = rank_candidates(rows, predict(rows, pool, params))
            shadow = rank_candidates(rows, predict(rows[:2], pool, params))
            self.assertEqual(pick.command, expected.winner.prediction.command)
            self.assertEqual(pick.shadow.prediction.command, shadow.winner.prediction.command)
            self.assertEqual(pick.phase, shadow.phase)
            self.assertEqual(pick.eligible, len(expected.ordered))
            self.assertEqual(pick.frozen, next(c for c in search.first_model.order if c in pool))
            advance(search, value)
        self.assertIsNone(search.suggest())


class TrialBoundary(unittest.TestCase):
    def setUp(self):
        self.search = ClientSearch(SMALL, seed=11, budget=5)

    def test_receipt_records_confirmed_debit_and_run_identity(self):
        result, archive = receipt(self.search)
        self.search.observe_trial(result, archive)
        self.assertEqual(self.search.attempts[0].run_id, result["run_id"])
        self.assertEqual(self.search.observations[0].deviation, result["D"])
        self.assertEqual(self.search.suggest().phase, "start")
        with self.assertRaises(ValueError):
            self.search.observe_trial(*receipt(self.search))
        self.assertEqual(len(self.search.attempts), 1)

    def test_confirmed_unusable_or_flagged_receipt_counts_and_stops(self):
        for missing in (True, False):
            search = ClientSearch(SMALL, seed=11, budget=5)
            result, archive = receipt(search, missing=missing)
            if not missing:
                archive["telemetry_problems"] = ["missing sample"]
                result["review_required"] = True
            search.observe_trial(result, archive)
            self.assertEqual(len(search.attempts), 1)
            self.assertTrue(search.attempts[0].review_required)
            self.assertEqual(search.observations, ())
            self.assertIsNone(search.suggest())

    def test_unresolved_and_mismatched_receipts_cannot_advance_search(self):
        result, archive = receipt(self.search)
        original = self.search.suggest()
        for change in (dict(start="unknown"), dict(recovered=False), dict(budget_units=0),
                       dict(budget_units=True), dict(C=0), dict(control_pass=True), dict(review_required=True),
                       dict(command_id="foreign"), dict(run_id="foreign"), dict(archive_sha256="wrong")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.search.observe_trial({**result, **change}, archive)
        self.assertEqual(self.search.attempts, ())
        self.assertIs(self.search.suggest(), original)
