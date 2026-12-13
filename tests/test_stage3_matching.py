import tempfile
import unittest
from pathlib import Path

from feature_store import FeatureStore
from matching import discovery_rank
from vibe_matching import (
    VIBE_RULES_VERSION,
    cached_compatibility,
    compatibility_score,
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


if __name__ == "__main__":
    unittest.main()
