"""Group Yahoo Finance sectors and industries into a few Nordic oriented sector groups.

Yahoo's classification is US oriented. On Oslo Børs, salmon farmers sit under
"Farm Products" and most tanker owners under "Oil & Gas Midstream", so a handful
of industries are moved to the groups a Nordic reader expects.
"""

from __future__ import annotations

UNKNOWN = "Unknown"

# Checked first: industry substrings that decide the group on their own.
INDUSTRY_GROUPS: list[tuple[str, str]] = [
    ("marine shipping", "Shipping & transport"),
    ("shipping", "Shipping & transport"),
    ("oil & gas midstream", "Shipping & transport"),
    ("airlines", "Shipping & transport"),
    ("airports", "Shipping & transport"),
    ("trucking", "Shipping & transport"),
    ("railroads", "Shipping & transport"),
    ("integrated freight", "Shipping & transport"),
    ("farm products", "Seafood"),
    ("aquaculture", "Seafood"),
    ("seafood", "Seafood"),
]

SECTOR_GROUPS: dict[str, str] = {
    "energy": "Energy",
    "utilities": "Energy",
    "financial services": "Finance",
    "financial": "Finance",
    "real estate": "Real estate",
    "technology": "Technology",
    "communication services": "Technology",
    "healthcare": "Health",
    "consumer cyclical": "Consumer",
    "consumer defensive": "Consumer",
    "industrials": "Industry",
    "basic materials": "Materials",
}

GROUPS = [
    "Energy", "Shipping & transport", "Seafood", "Finance", "Industry", "Technology",
    "Health", "Consumer", "Materials", "Real estate", UNKNOWN,
]


def sector_group(sector: str | None, industry: str | None) -> str:
    ind = (industry or "").lower()
    for needle, group in INDUSTRY_GROUPS:
        if needle in ind:
            return group
    return SECTOR_GROUPS.get((sector or "").lower().strip(), UNKNOWN)
