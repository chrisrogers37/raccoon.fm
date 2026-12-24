"""A made-up large collection: many playlists with similar names, one of them 555 songs long with repeats.

large_collection_gate.py adds it to Alice's seeded library in the fake
Spotify. Every name is invented, and the songs are the fake's own generated
catalogue.
"""

from harness.fake_spotify.store import spotify_id

OWNER = "alice"
NAME = "Late Drive"
SONGS = 555

# Three playlists are called exactly NAME, and ten more differ from it by a word or two.
LONG = spotify_id("playlist", "large-long")
SHORT = spotify_id("playlist", "large-short")
OTHER = spotify_id("playlist", "large-other")

_FAMILIES = (
    NAME, "Sunday Kitchen", "Rainy Commute", "Gym Warm Up", "Dinner With Friends",
    "Focus Hours", "Road Snacks", "Porch Evenings", "Slow Morning", "House Party",
)
_VARIANTS = (
    "{}", "{} 2", "{} 3", "{} (Live Versions)", "{} (Extended)", "{} - Quiet Half", "{} - Loud Half",
    "New {}", "Old {}", "{} for Two",
    "{} (Do Not Delete, Final Order, Version With the Long Intro and the Better Ending)",
)


def long_rows():
    """555 rows of 370 songs. Every third row repeats an earlier song, so the beginning, the middle and
    the end all hold repeats, and every thirtieth row repeats the song right above it."""
    rows = []
    for position in range(SONGS):
        group, place = divmod(position, 3)
        if place < 2:
            rows.append(group * 2 + place)
        elif group % 10 == 0:
            rows.append(group * 2 + 1)
        else:
            rows.append(group * 2 // 3)
    return rows


def playlists():
    """The specs POST /_fake/playlists takes. The long playlist comes two thirds of the way down."""

    def spec(key, name, rows):
        return {"key": key, "owner": OWNER, "name": name, "rows": rows}

    # From an empty playlist to 83 songs. The first family's plain name is left to the three below.
    specs = [
        spec(f"large-{f}-{v}", variant.format(family),
             [(f * 31 + v * 7 + row) % 384 for row in range((f * 29 + v * 13) % 84)])
        for f, family in enumerate(_FAMILIES) for v, variant in enumerate(_VARIANTS) if (f, v) != (0, 0)
    ]
    third = len(specs) // 3
    specs.insert(third, spec("large-short", NAME, list(range(40, 58))))
    specs.insert(2 * third, spec("large-long", NAME, long_rows()))
    specs.append(spec("large-other", NAME, list(range(60, 91))))
    return specs
