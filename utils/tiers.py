"""Rank tiers (Preseason): the game's as_rank tiers, from the account_tiers view.

A player gets a tier after min_rounds rounds this season. The tier comes from the
place among those players (same order as the server rank): Legend is the top 1%,
then Diamond 14%, Gold 25%, Silver 30% and Bronze 30%. Each band but Legend is
cut in thirds: III is the best third, I the lowest. Keep this in step with
GetTierName in the game server's as_rank.sma.
"""

# Tier numbers: 0 = Unranked, 1 = Bronze I .. 12 = Diamond III, 13 = Legend.
TIER_NAMES = [
    "Bronze I", "Bronze II", "Bronze III",
    "Silver I", "Silver II", "Silver III",
    "Gold I", "Gold II", "Gold III",
    "Diamond I", "Diamond II", "Diamond III",
    "Legend",
]
UNRANKED = "Unranked"

# Share of ranked players down to the end of each band, best band first.
_BAND_TOPS = (0.01, 0.15, 0.40, 0.70, 1.0)
# First tier number of each band after Legend (Diamond, Gold, Silver, Bronze).
_BAND_FIRST_TIER = (10, 7, 4, 1)


def tier_of(place, ranked, rounds, min_rounds):
    """Tier number (0 = Unranked) from the place among `ranked` players."""
    if rounds < min_rounds or ranked <= 0 or place <= 0:
        return 0
    top = min(place / ranked, 1.0)
    if top <= _BAND_TOPS[0]:
        return 13
    i = 1
    while i < len(_BAND_TOPS) - 1 and top > _BAND_TOPS[i]:
        i += 1
    pos = (top - _BAND_TOPS[i - 1]) / (_BAND_TOPS[i] - _BAND_TOPS[i - 1])
    step = 2 if pos <= 1 / 3 else 1 if pos <= 2 / 3 else 0   # III, II, I
    return _BAND_FIRST_TIER[i - 1] + step


def tier_name(tier):
    return TIER_NAMES[tier - 1] if 1 <= tier <= len(TIER_NAMES) else UNRANKED


def row_tier(row):
    """Tier number of an account_tiers row."""
    return tier_of(int(row["place"]), int(row["ranked"]), int(row["rounds"]), int(row["min_rounds"]))
