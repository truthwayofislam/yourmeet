import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from feature_store import FeatureStore
from matching import discovery_rank
from vibe_matching import (
    DAILY_QUESTION_SLOTS,
    VIBE_RULES_VERSION,
    cached_compatibility,
    compatibility_score,
    daily_question_for_date,
)


class Stage3MatchingTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.store = FeatureStore(
            path=root / "features.db",
            local_primary_path=root / "primary.db",
        )
        self.store.initialize()
        self.store.seed_profile_vibe_questions([
            {
                "question_id": "connect",
                "version": 1,
                "prompt": "How do you connect?",
                "answer_options": [
                    {"key": "deep", "tags": ["deep_talk"]},
                    {"key": "memes", "tags": ["humor"]},
                ],
                "tags": ["deep_talk", "humor"],
            }
        ])

    def tearDown(self):
        self.tempdir.cleanup()

    def test_vibe_score_is_deterministic_and_requires_matching_versions(self):
        same = {
            "connect": {
                "version": 1,
                "answer_key": "deep",
                "tags": ["deep_talk"],
            }
        }
        different = {
            "connect": {
                "version": 1,
                "answer_key": "memes",
                "tags": ["humor"],
            }
        }
        outdated = {
            "connect": {
                "version": 2,
                "answer_key": "deep",
                "tags": ["deep_talk"],
            }
        }

        self.assertEqual(compatibility_score(same, same), (100, ["deep_talk"]))
        self.assertEqual(compatibility_score(same, different), (0, []))
        self.assertEqual(compatibility_score(same, outdated), (0, []))

    def test_cached_vibe_score_is_pair_order_independent_and_versioned(self):
        self.store.save_profile_vibe_answer(
            1, "connect", 1, "deep", ["deep_talk"], "answer-1"
        )
        self.store.save_profile_vibe_answer(
            2, "connect", 1, "deep", ["deep_talk"], "answer-2"
        )

        self.assertEqual(cached_compatibility(self.store, 1, 2), (100, ["deep_talk"]))
        self.assertEqual(
            self.store.get_compatibility(2, 1, VIBE_RULES_VERSION),
            {"score": 100.0, "highlights": ["deep_talk"]},
        )

    def test_compatibility_only_breaks_ties_after_existing_discovery_rules(self):
        same_base_low_vibe = discovery_rank(2, 0, "2026-12-10 10:00:00", 1, 20)
        same_base_high_vibe = discovery_rank(2, 0, "2026-12-10 10:00:00", 1, 80)
        more_interests = discovery_rank(2, 0, "2026-12-10 09:00:00", 2, 0)
        lower_priority = discovery_rank(1, 0, "2026-12-10 10:00:00", 0, 100)

        self.assertLess(same_base_high_vibe, same_base_low_vibe)
        self.assertLess(more_interests, same_base_high_vibe)
        self.assertLess(lower_priority, same_base_high_vibe)

    def test_reachability_adjustment_is_small_and_only_breaks_remaining_ties(self):
        same_base_low_reachability = discovery_rank(
            2, 0, "2026-12-10 10:00:00", 1, 50, -2
        )
        same_base_high_reachability = discovery_rank(
            2, 0, "2026-12-10 10:00:00", 1, 50, 2
        )
        higher_priority = discovery_rank(
            1, 1, "2026-12-10 10:00:00", 0, 0, -2
        )
        clamped = discovery_rank(
            2, 0, "2026-12-10 10:00:00", 1, 50, 100
        )
        capped = discovery_rank(
            2, 0, "2026-12-10 10:00:00", 1, 50, 2
        )

        self.assertLess(same_base_high_reachability, same_base_low_reachability)
        self.assertLess(higher_priority, same_base_high_reachability)
        self.assertEqual(clamped, capped)

    def test_daily_question_catalog_rotates_across_all_requested_categories(self):
        start = date(2026, 12, 14)
        questions = [
            daily_question_for_date(start + timedelta(days=offset))
            for offset in range(len(DAILY_QUESTION_SLOTS))
        ]

        self.assertEqual(
            {question["category"] for question in questions},
            {
                "personality_values",
                "humor_vibe",
                "communication_style",
                "lifestyle",
                "fun_scenario",
            },
        )
        self.assertEqual(
            len({question["concept_id"] for question in questions}),
            len(DAILY_QUESTION_SLOTS),
        )

    def test_daily_cross_language_answers_feed_cached_discovery_compatibility(self):
        for user_id, partner_id, match_id, answer_key, language in (
            (21, 22, 501, "security", "hi"),
            (22, 21, 501, "security", "es"),
            (23, 21, 502, "growth", "fr"),
        ):
            result = self.store.record_daily_match_vibe_answer(
                user_id=user_id,
                partner_id=partner_id,
                match_id=match_id,
                utc_date="2026-12-14",
                concept_id="values_security_growth",
                version=1,
                answer_key=answer_key,
                tags=(
                    ["security", "stability"]
                    if answer_key == "security"
                    else ["growth", "curiosity"]
                ),
                language=language,
                event_id=f"vibe:{user_id}:{match_id}",
            )
            if user_id == 22:
                self.assertTrue(result["matched"])

        self.assertEqual(cached_compatibility(self.store, 21, 22), (100, ["security", "stability"]))
        self.assertEqual(cached_compatibility(self.store, 21, 23), (0, []))
        self.assertLess(
            discovery_rank(2, 0, "2026-12-10 10:00:00", 1, 100),
            discovery_rank(2, 0, "2026-12-10 10:00:00", 1, 0),
        )


if __name__ == "__main__":
    unittest.main()
