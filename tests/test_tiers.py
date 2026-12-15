"""Rank tiers must match the game's as_rank (utils/tiers.py)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.tiers import TIER_NAMES, tier_name, tier_of  # noqa: E402


class TestTiers(unittest.TestCase):
    def test_bands_at_111_players(self):
        # place ranges at 111 ranked players, as as_rank gives them
        expected = [("Legend", 1, 1), ("Diamond III", 2, 6), ("Diamond II", 7, 11), ("Diamond I", 12, 16),
                    ("Gold III", 17, 25), ("Gold II", 26, 35), ("Gold I", 36, 44),
                    ("Silver III", 45, 55), ("Silver II", 56, 66), ("Silver I", 67, 77),
                    ("Bronze III", 78, 88), ("Bronze II", 89, 99), ("Bronze I", 100, 111)]
        for name, first, last in expected:
            for place in range(first, last + 1):
                self.assertEqual(tier_name(tier_of(place, 111, 30, 30)), name, place)

    def test_unranked_before_min_rounds(self):
        self.assertEqual(tier_of(1, 111, 29, 30), 0)
        self.assertEqual(tier_name(0), "Unranked")

    def test_nobody_ranked_yet(self):
        self.assertEqual(tier_of(1, 0, 40, 30), 0)

    def test_place_past_the_end_is_lowest(self):
        self.assertEqual(tier_name(tier_of(12, 10, 30, 30)), "Bronze I")

    def test_thirteen_names(self):
        self.assertEqual(len(TIER_NAMES), 13)
        self.assertEqual(TIER_NAMES[-1], "Legend")


if __name__ == "__main__":
    unittest.main()
