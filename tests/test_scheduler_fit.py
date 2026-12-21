"""Tests for the scheduler fit: personal FSRS parameters (app/services/optimizer.py).

torch is optional and not needed here: py-fsrs's Optimizer is replaced by fakes
that return chosen parameters, so what is tested is the app's side (gating, the
held-out comparison, storage, and that stored parameters are actually used).
Run: python -m unittest discover tests
"""

import math
import random
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import fsrs as ref

from app.api import scheduler as scheduler_api
from app.core.fsrs import DEFAULT_WEIGHTS, retrievability
from app.db import fsrs_params
from app.db.database import Database, to_iso
from app.db.repository import Repository
from app.services import optimizer



def _variant(first_stability_scale: float, growth: float) -> tuple:
    w = [round(x * first_stability_scale, 4) if i < 4 else x for i, x in enumerate(DEFAULT_WEIGHTS)]
    w[8] = growth          # how fast stability grows on a successful review (default 1.87)
    return tuple(w)


# A learner who forgets faster than the defaults assume.
FAST_FORGETTER = _variant(0.25, 0.6)
# Parameters that are wrong in the other direction (far too optimistic).
TOO_OPTIMISTIC = _variant(4, 2.6)
SIM_END = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)   # fixed, so the data is reproducible


def simulate_reviews(db: Database, true_weights, cards: int = 60, days: int = 240,
                     seed: int = 8) -> int:
    """Fill `db` with the review history of a learner whose memory follows
    `true_weights`, scheduled by the app's defaults. Returns the review count."""
    rng = random.Random(seed)
    truth = ref.Scheduler(parameters=true_weights, enable_fuzzing=False)
    app = ref.Scheduler(enable_fuzzing=False)
    now = SIM_END
    start = now - timedelta(days=days)
    lid = db.execute(
        "INSERT INTO learnings (title, content, created_at) VALUES ('sim', 'sim', ?)", (to_iso(start),))
    n = 0
    for i in range(cards):
        qid = db.execute(
            "INSERT INTO questions (learning_id, question, answer, created_at) VALUES (?, ?, 'a', ?)",
            (lid, f"q{i}", to_iso(start)))
        when = start + timedelta(days=rng.uniform(0, 30))
        real, planned = ref.Card(card_id=qid, due=when), ref.Card(card_id=qid, due=when)
        while when < now:
            if real.last_review is None:
                rating = rng.choice([2, 3, 3, 3, 4])
            else:
                p = truth.get_card_retrievability(real, when)
                rating = rng.choice([2, 3, 3, 3, 4]) if rng.random() < p else 1
            db.execute("INSERT INTO reviews (question_id, rating, reviewed_at) VALUES (?, ?, ?)",
                       (qid, rating, to_iso(when.astimezone().replace(tzinfo=None))))
            n += 1
            real, _ = truth.review_card(real, ref.Rating(rating), review_datetime=when)
            planned, _ = app.review_card(planned, ref.Rating(rating), review_datetime=when)
            # reviewed when due, give or take; never the same day twice
            when = max(planned.due, when + timedelta(days=1)) + timedelta(hours=rng.uniform(0, 30))
    return n


def fake_optimizer(weights, seen: list = None):
    """A stand-in for fsrs.Optimizer that 'fits' to fixed parameters."""
    class Fake:
        def __init__(self, review_logs):
            if seen is not None:
                seen.extend(review_logs)

        def compute_optimal_parameters(self, verbose: bool = False):
            return list(weights)
    return Fake


class FitCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "test.db")
        self.db.initialize()
        self.repo = Repository(db=self.db)
        optimizer._job.update(running=False, error=None)

    def tearDown(self):
        self._tmp.cleanup()

    def add_review(self, qid: int, rating: int, when: datetime) -> None:
        self.db.execute("INSERT INTO reviews (question_id, rating, reviewed_at) VALUES (?, ?, ?)",
                        (qid, rating, to_iso(when)))

    def new_card(self, title: str = "T") -> int:
        lid = self.repo.create_learning(title, "content")
        return self.repo.create_question(lid, f"{title} q", "a")


class TestCountingAndLogLoss(FitCase):
    def test_only_repeat_reviews_a_day_apart_are_scored(self):
        qid = self.new_card()
        t0 = datetime(2026, 3, 1, 9, 0)
        self.add_review(qid, 3, t0)                          # first review: nothing to predict
        self.add_review(qid, 3, t0 + timedelta(hours=2))     # same day: not scored
        self.add_review(qid, 3, t0 + timedelta(days=3))      # scored
        self.add_review(qid, 1, t0 + timedelta(days=9))      # scored
        self.assertEqual(optimizer.count_scored(optimizer.review_history(self.db)), 2)

    def test_log_loss_matches_the_curve_by_hand(self):
        qid = self.new_card()
        t0 = datetime(2026, 3, 1, 9, 0)
        self.add_review(qid, 3, t0)
        self.add_review(qid, 1, t0 + timedelta(days=5))      # forgot after 5 days
        history = optimizer.review_history(self.db)
        loss, n = optimizer.log_loss(history, DEFAULT_WEIGHTS)
        p = retrievability(DEFAULT_WEIGHTS[2], 5)            # stability after a first Good
        self.assertEqual(n, 1)
        self.assertAlmostEqual(loss, -math.log(1 - p), places=9)
        # the same history, recalled instead: loss is -ln(p)
        self.db.execute("UPDATE reviews SET rating = 3 WHERE reviewed_at = ?",
                        (to_iso(t0 + timedelta(days=5)),))
        loss, _ = optimizer.log_loss(optimizer.review_history(self.db), DEFAULT_WEIGHTS)
        self.assertAlmostEqual(loss, -math.log(p), places=9)

    def test_log_loss_since_scores_only_the_newest(self):
        qid = self.new_card()
        t0 = datetime(2026, 3, 1, 9, 0)
        for d in (0, 3, 10, 30):
            self.add_review(qid, 3, t0 + timedelta(days=d))
        history = optimizer.review_history(self.db)
        self.assertEqual(optimizer.log_loss(history, DEFAULT_WEIGHTS)[1], 3)
        self.assertEqual(optimizer.log_loss(history, DEFAULT_WEIGHTS, since=history[-1][2])[1], 1)
        self.assertEqual(optimizer.log_loss([], DEFAULT_WEIGHTS), (None, 0))

    def test_true_parameters_score_better_than_wrong_ones(self):
        simulate_reviews(self.db, FAST_FORGETTER)
        history = optimizer.review_history(self.db)
        truth = optimizer.log_loss(history, FAST_FORGETTER)[0]
        self.assertLess(truth, optimizer.log_loss(history, DEFAULT_WEIGHTS)[0])
        self.assertLess(truth, optimizer.log_loss(history, TOO_OPTIMISTIC)[0])


class TestGating(FitCase):
    def test_too_few_reviews(self):
        qid = self.new_card()
        t0 = datetime(2026, 3, 1, 9, 0)
        for d in range(0, 60, 3):
            self.add_review(qid, 3, t0 + timedelta(days=d))
        st = optimizer.status(self.db)
        self.assertEqual((st["reviews"], st["min_reviews"], st["enough"]), (19, optimizer.MIN_REVIEWS, False))
        with self.assertRaises(optimizer.NotEnoughReviews):
            optimizer.fit(self.db, fake_optimizer(FAST_FORGETTER))
        with mock.patch.object(optimizer, "available", return_value=True):
            self.assertEqual(optimizer.start_fit(self.db), "not_enough_reviews")
        self.assertIsNone(self.repo.get_fsrs_weights())

    def test_without_torch_it_reports_not_installed_and_the_app_still_schedules(self):
        simulate_reviews(self.db, FAST_FORGETTER)
        with mock.patch.object(optimizer, "available", return_value=False):
            st = optimizer.status(self.db)
            self.assertFalse(st["available"])
            self.assertTrue(st["enough"])
            self.assertEqual(st["source"], "default")
            self.assertEqual(optimizer.start_fit(self.db), "not_installed")
            with self.assertRaises(optimizer.OptimizerUnavailable):
                optimizer.fit(self.db)
        res = self.repo.apply_review(self.repo.get_question(self.new_card()), rating=3)
        self.assertAlmostEqual(res.stability, DEFAULT_WEIGHTS[2], places=6)

    def test_optimizer_class_is_none_when_dependencies_are_missing(self):
        with mock.patch.object(optimizer, "available", return_value=False):
            self.assertIsNone(optimizer.optimizer_class())


class TestKeepOnlyIfBetter(FitCase):
    def setUp(self):
        super().setUp()
        self.total = simulate_reviews(self.db, FAST_FORGETTER)
        self.assertGreaterEqual(optimizer.count_scored(optimizer.review_history(self.db)),
                                optimizer.MIN_REVIEWS)

    def test_better_parameters_are_stored_with_their_metrics(self):
        seen = []
        attempt = optimizer.fit(self.db, fake_optimizer(FAST_FORGETTER, seen))
        self.assertEqual(attempt["outcome"], "kept")
        self.assertLess(attempt["logloss_fitted"], attempt["logloss_default"])
        fit = fsrs_params.load_fit(self.db)
        self.assertEqual(tuple(fit["weights"]), FAST_FORGETTER)
        self.assertEqual(fit["reviews"], attempt["reviews"])
        self.assertEqual((fit["logloss_default"], fit["logloss_fitted"]),
                         (attempt["logloss_default"], attempt["logloss_fitted"]))
        self.assertTrue(fit["fitted_at"])
        self.assertEqual(self.repo.get_fsrs_weights(), FAST_FORGETTER)
        st = optimizer.status(self.db)
        self.assertEqual(st["source"], "fitted")
        self.assertEqual(st["fit"]["logloss_fitted"], attempt["logloss_fitted"])

    def test_the_optimizer_never_sees_the_held_out_reviews(self):
        seen = []
        attempt = optimizer.fit(self.db, fake_optimizer(FAST_FORGETTER, seen))
        history = optimizer.review_history(self.db)
        cutoff = optimizer.holdout_cutoff(history)
        self.assertTrue(seen)
        self.assertLess(len(seen), self.total)
        self.assertLess(max(log.review_datetime for log in seen), cutoff)
        self.assertIsInstance(seen[0], ref.ReviewLog)
        self.assertEqual(seen[0].review_datetime.utcoffset(), timedelta(0))
        # about a fifth of the scored reviews judge the fit
        share = attempt["held_out"] / attempt["reviews"]
        self.assertGreater(share, 0.15)
        self.assertLess(share, 0.25)

    def test_worse_parameters_are_discarded(self):
        attempt = optimizer.fit(self.db, fake_optimizer(TOO_OPTIMISTIC))
        self.assertEqual(attempt["outcome"], "not_better")
        self.assertGreater(attempt["logloss_fitted"], attempt["logloss_default"])
        self.assertIsNone(self.repo.get_fsrs_weights())
        st = optimizer.status(self.db)
        self.assertEqual(st["source"], "default")
        self.assertEqual(st["last_attempt"]["outcome"], "not_better")

    def test_unchanged_or_invalid_parameters_are_discarded(self):
        self.assertEqual(optimizer.fit(self.db, fake_optimizer(DEFAULT_WEIGHTS))["outcome"], "not_better")
        self.assertEqual(optimizer.fit(self.db, fake_optimizer([float("nan")] * 21))["outcome"], "not_better")
        self.assertEqual(optimizer.fit(self.db, fake_optimizer([1.0] * 5))["outcome"], "not_better")
        self.assertIsNone(self.repo.get_fsrs_weights())

    def test_a_losing_fit_leaves_an_earlier_winner_in_place(self):
        optimizer.fit(self.db, fake_optimizer(FAST_FORGETTER))
        optimizer.fit(self.db, fake_optimizer(TOO_OPTIMISTIC))
        self.assertEqual(self.repo.get_fsrs_weights(), FAST_FORGETTER)
        self.assertEqual(optimizer.status(self.db)["last_attempt"]["outcome"], "not_better")


class TestWeightsAreUsed(FitCase):
    def fitted(self) -> list:
        w = list(DEFAULT_WEIGHTS)
        w[2] = 10.0      # first-Good stability
        w[20] = 0.5      # curve decay
        return w

    def store(self):
        fsrs_params.save_fit(self.db, {"weights": self.fitted(), "fitted_at": "2026-12-01T10:00:00",
                                       "reviews": 300, "logloss_default": 0.4, "logloss_fitted": 0.3})

    def test_reviews_are_scheduled_with_the_stored_parameters(self):
        self.store()
        res = self.repo.apply_review(self.repo.get_question(self.new_card()), rating=3)
        self.assertAlmostEqual(res.stability, 10.0, places=6)

    def test_rating_previews_use_them_too(self):
        from app.api import review
        self.store()
        q = self.repo.get_question(self.new_card())
        plain = review._serialize(q, "T", 0.9)["intervals"]
        fitted = review._serialize(q, "T", 0.9, weights=self.repo.get_fsrs_weights())["intervals"]
        self.assertNotEqual(plain["good"], fitted["good"])

    def test_recall_estimates_use_the_stored_curve(self):
        qid = self.new_card()
        now = datetime.now()
        self.db.execute(
            "UPDATE questions SET state = 2, stability = 10, difficulty = 5, "
            "last_reviewed_at = ?, next_review_at = ? WHERE id = ?",
            (to_iso(now - timedelta(days=60)), to_iso(now - timedelta(days=50)), qid))
        before = self.repo.at_risk_cards()[0]["retrievability"]
        self.store()
        after = self.repo.at_risk_cards()[0]["retrievability"]
        self.assertAlmostEqual(before, retrievability(10, 60), places=2)
        self.assertAlmostEqual(after, retrievability(10, 60, self.fitted()), places=2)
        self.assertNotEqual(before, after)

    def test_fitting_and_resetting_never_move_existing_due_dates(self):
        qids = [self.new_card(f"T{i}") for i in range(3)]
        for qid in qids:
            self.repo.apply_review(self.repo.get_question(qid), rating=3)
        snapshot = lambda: [(q.next_review_at, q.stability, q.difficulty)        # noqa: E731
                            for q in map(self.repo.get_question, qids)]
        before = snapshot()
        self.store()
        self.assertEqual(snapshot(), before)
        optimizer.reset(self.db)
        self.assertEqual(snapshot(), before)

    def test_reset_returns_to_defaults(self):
        self.store()
        fsrs_params.save_last_attempt(self.db, {"outcome": "kept"})
        optimizer.reset(self.db)
        self.assertIsNone(self.repo.get_fsrs_weights())
        st = optimizer.status(self.db)
        self.assertEqual((st["source"], st["fit"], st["last_attempt"]), ("default", None, None))
        res = self.repo.apply_review(self.repo.get_question(self.new_card()), rating=3)
        self.assertAlmostEqual(res.stability, DEFAULT_WEIGHTS[2], places=6)

    def test_unusable_stored_parameters_are_ignored(self):
        for bad in ("not json", '{"weights": [1, 2, 3]}', '{"weights": "x"}', "[1]"):
            self.repo.set_setting(fsrs_params.FIT_KEY, bad)
            self.assertIsNone(self.repo.get_fsrs_weights())
        with self.assertRaises(ValueError):
            fsrs_params.save_fit(self.db, {"weights": [1.0] * 3})


class TestRealReviewsAreFuzzed(FitCase):
    def test_same_card_same_rating_can_land_on_different_days(self):
        due = []
        for draw in (0.0, 0.999):
            qid = self.new_card(f"T{draw}")
            now = datetime.now()
            self.db.execute(
                "UPDATE questions SET state = 2, stability = 60, difficulty = 5, "
                "last_reviewed_at = ?, next_review_at = ? WHERE id = ?",
                (to_iso(now - timedelta(days=60)), to_iso(now), qid))
            with mock.patch("fsrs.scheduler.random", return_value=draw):
                due.append(self.repo.apply_review(self.repo.get_question(qid), rating=3).interval_days)
        self.assertGreater(due[1] - due[0], 5)


class TestApi(FitCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(scheduler_api, "Repository", return_value=self.repo)
        patcher.start()
        self.addCleanup(patcher.stop)

    def wait(self) -> dict:
        for _ in range(400):
            st = scheduler_api.fit_status()
            if not st["running"]:
                return st
            time.sleep(0.05)
        self.fail("fit did not finish")

    def test_status_shape(self):
        st = scheduler_api.fit_status()
        for key in ("available", "install_hint", "reviews", "min_reviews", "enough", "running",
                    "error", "source", "fit", "last_attempt"):
            self.assertIn(key, st)
        self.assertEqual(st["source"], "default")

    def test_run_is_refused_cleanly_when_not_installed_or_too_few(self):
        with mock.patch.object(optimizer, "available", return_value=False):
            resp = scheduler_api.run_fit()
            self.assertEqual(resp.status_code, 501)
        with mock.patch.object(optimizer, "available", return_value=True):
            resp = scheduler_api.run_fit()
            self.assertEqual(resp.status_code, 409)

    def test_run_fits_in_the_background_then_reset(self):
        simulate_reviews(self.db, FAST_FORGETTER)
        with mock.patch.object(optimizer, "available", return_value=True), \
                mock.patch.object(optimizer, "optimizer_class",
                                  return_value=fake_optimizer(FAST_FORGETTER)):
            resp = scheduler_api.run_fit()
            self.assertEqual(resp.status_code, 202)
            st = self.wait()
        self.assertIsNone(st["error"])
        self.assertEqual(st["source"], "fitted")
        self.assertEqual(st["last_attempt"]["outcome"], "kept")
        self.assertEqual(scheduler_api.reset_fit()["source"], "default")

    def test_a_crashing_fit_is_reported_not_raised(self):
        simulate_reviews(self.db, FAST_FORGETTER)

        class Boom:
            def __init__(self, review_logs):
                raise RuntimeError("boom")

        with mock.patch.object(optimizer, "available", return_value=True), \
                mock.patch.object(optimizer, "optimizer_class", return_value=Boom):
            scheduler_api.run_fit()
            st = self.wait()
        self.assertEqual(st["error"], "boom")
        self.assertEqual(st["source"], "default")


if __name__ == "__main__":
    unittest.main()
