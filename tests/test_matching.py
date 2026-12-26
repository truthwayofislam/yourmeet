import sqlite3
import unittest

from matching import (
    DISCOVERY_FILTER_THRESHOLD,
    candidate_accepts_age,
    discovery_filters_enabled,
    has_location_coordinates,
    discovery_rank,
    interest_overlap_count,
    is_compatible,
    normalize_gender,
    parse_discovery_filters,
    parse_preferences,
)


class MatchingTests(unittest.TestCase):
    def test_discovery_filters_switch_only_above_eligible_profile_threshold(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute(
            """CREATE TABLE users (
                is_approved INTEGER,
                is_blocked INTEGER,
                is_rejected INTEGER,
                age INTEGER
            )"""
        )
        db.executemany(
            "INSERT INTO users VALUES (1,0,0,25)",
            [() for _ in range(DISCOVERY_FILTER_THRESHOLD)],
        )
        db.execute("INSERT INTO users VALUES (1,0,0,17)")
        db.execute("INSERT INTO users VALUES (1,1,0,25)")
        self.assertFalse(discovery_filters_enabled(db))

        db.execute("INSERT INTO users VALUES (1,0,0,25)")
        self.assertTrue(discovery_filters_enabled(db))

    def test_location_coordinates_handle_zero_axis_and_unknown_origin_sentinel(self):
        self.assertTrue(has_location_coordinates(0, 1))
        self.assertTrue(has_location_coordinates(1, 0))
        self.assertFalse(has_location_coordinates(0, 0))
        self.assertFalse(has_location_coordinates(None, None))

    def test_legacy_gender_and_preference_values_remain_compatible(self):
        self.assertEqual(normalize_gender("female"), "woman")
        self.assertTrue(is_compatible("male", "female", "female", "male"))

    def test_matching_requires_mutual_preferences(self):
        self.assertTrue(
            is_compatible("woman", '["man"]', "man", '["woman"]')
        )
        self.assertFalse(
            is_compatible("woman", '["man"]', "man", '["man"]')
        )

    def test_everyone_includes_all_supported_gender_codes(self):
        self.assertEqual(
            parse_preferences('["everyone"]'),
            {"man", "woman", "nonbinary", "self_describe"},
        )
        self.assertTrue(
            is_compatible(
                "self_describe",
                ["everyone"],
                "nonbinary",
                ["everyone"],
            )
        )

    def test_invalid_or_empty_preferences_do_not_match(self):
        self.assertFalse(is_compatible("man", "", "woman", ["man"]))
        self.assertFalse(is_compatible("unknown", ["everyone"], "woman", ["everyone"]))

    def test_candidate_age_preferences_are_reciprocal_and_unset_is_unlimited(self):
        self.assertTrue(candidate_accepts_age(25, 25, 35))
        self.assertFalse(candidate_accepts_age(20, 25, 35))
        self.assertFalse(candidate_accepts_age(36, 25, 35))
        self.assertTrue(candidate_accepts_age(20, 0, 0))

    def test_discovery_filters_reject_underage_and_malformed_values(self):
        self.assertEqual(parse_discovery_filters("18", "35", "50"), (18, 35, 50))
        self.assertEqual(parse_discovery_filters("0", 0, "0"), (0, 0, 0))
        for values in (
            (17, 0, 0),
            (0, 17, 0),
            (35, 25, 0),
            (True, 0, 0),
            ("25.5", 0, 0),
            (0, 0, 501),
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                parse_discovery_filters(*values)

    def test_discovery_rank_preserves_priority_then_activity_then_interest(self):
        boosted_but_inactive = discovery_rank(0, 1, "", 0)
        recent_nonboosted = discovery_rank(1, 0, "2026-12-10 10:00:00", 3)
        recent_shared = discovery_rank(2, 0, "2026-12-10 10:00:00", 1)
        recent_unshared = discovery_rank(2, 0, "2026-12-10 11:00:00", 0)

        self.assertLess(boosted_but_inactive, recent_nonboosted)
        self.assertLess(recent_shared, recent_unshared)
        self.assertEqual(interest_overlap_count(["Coffee", "Books"], '["books","Running"]'), 1)


if __name__ == "__main__":
    unittest.main()
