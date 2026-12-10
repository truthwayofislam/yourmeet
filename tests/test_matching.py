import unittest

from matching import is_compatible, normalize_gender, parse_preferences


class MatchingTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
