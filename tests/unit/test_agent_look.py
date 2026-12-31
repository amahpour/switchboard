"""An agent's look (#1281, DESIGN.md §29.12): the one pure parser of a colour and letters, and the colours the
stylesheet gives them in the light and the dark theme."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from switchboard.models import LOOK_COLORS, look_field, one_look, parse_look

CSS = Path(__file__).resolve().parents[2] / "src" / "switchboard" / "web" / "static" / "style.css"
EIGHT = ("blue", "teal", "green", "olive", "orange", "red", "pink", "violet")


def test_the_colours_are_the_eight() -> None:
    """The list is fixed, and the page, the parser and the stylesheet share it. Fails if a colour is added or
    dropped in one place alone (the contrast test below reads this list)."""
    assert LOOK_COLORS == EIGHT


@pytest.mark.parametrize("colour", EIGHT)
def test_every_colour_with_one_or_two_letters_parses_stored_or_sent(colour: str) -> None:
    """Both forms give the stored one, letters in upper case. Fails if lower case is refused or kept."""
    for letters, kept in (("d", "D"), ("Dl", "DL"), ("c1", "C1"), ("7", "7"), ("42", "42")):
        assert parse_look(f"{colour}:{letters}") == f"{colour}:{kept}"
        assert parse_look({"color": colour, "letters": letters}) == f"{colour}:{kept}"
        assert look_field(f"{colour}:{letters}") == {"look": {"color": colour, "letters": kept}}


@pytest.mark.parametrize(
    "value",
    [
        None, "", 3, [], {}, "teal", "teal:", ":DL", "teal:DLX", "gold:DL", "Teal:DL", "teal :DL", "teal:D L",
        "teal:<b", "<img>:A", "teal:é", "teal:①", "teal:DL:x", "teal:D\n",
        {"color": "teal"}, {"letters": "DL"}, {"color": "teal", "letters": ""},
        {"color": "teal", "letters": "DLX"}, {"color": "teal", "letters": 1},
        {"color": "#fff", "letters": "A"}, {"color": ["teal"], "letters": "A"},
    ],
)  # fmt: skip
def test_anything_else_is_no_look_and_no_error(value: object) -> None:
    """Fail closed: a third letter, an unknown colour, markup, nothing, the wrong types. Fails if a value the
    page can't draw gets through, or raises."""
    assert parse_look(value) is None
    assert look_field(value) == {}


# ------------------------------------------------------------------ the stylesheet's colours
def _blocks() -> dict[str, str]:
    """The three theme blocks: light, the system's dark, and the saved Dark theme."""
    css = re.sub(r"/\*.*?\*/", "", CSS.read_text(encoding="utf-8"), flags=re.S)
    out = {}
    for name, head in (
        ("light", ":root {"),
        ("system-dark", ':root:not([data-theme="light"]) {'),
        ("dark", ':root[data-theme="dark"] {'),
    ):
        start = css.index(head)
        out[name] = css[start : css.index("}", start)]
    return out


def _luminance(colour: str) -> float:
    def lin(v: int) -> float:
        c = v / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (int(colour[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


@pytest.mark.parametrize("theme", ["light", "system-dark", "dark"])
def test_the_letters_read_on_every_colour_in_every_theme(theme: str) -> None:
    """White or near-black letters on each of the eight colours have a contrast of at least 4.5:1, computed
    from the stylesheet's own values, in all three theme cases. Fails if a colour is missing from a theme (a
    tile would then keep the light one's on a dark page) or too close to its letters."""
    block = _blocks()[theme]
    values = dict(re.findall(r"--look-([a-z]+):\s*(#[0-9a-f]{6})\s*;", block))
    assert set(values) == {"fg", *EIGHT}
    fg = values.pop("fg")
    assert fg in ("#ffffff", "#111114")
    for name, bg in values.items():
        hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
        ratio = (hi + 0.05) / (lo + 0.05)
        assert ratio >= 4.5, f"{theme} {name}: {ratio:.2f}"


def test_each_colour_has_its_class() -> None:
    """``.c-<name>`` picks the colour for a tile and a swatch. Fails if a colour has no rule."""
    css = CSS.read_text(encoding="utf-8")
    for name in EIGHT:
        assert f".c-{name} {{ --look-bg: var(--look-{name}); }}" in css


@pytest.mark.parametrize(
    ("rooms", "shown"),
    [
        ((), None),
        ((None,), None),
        (("teal:DL",), "teal:DL"),
        (("teal:DL", "teal:dl"), "teal:DL"),
        (("teal:DL", "pink:DL"), None),
        (("teal:DL", "teal:DX"), None),
        (("teal:DL", None), "teal:DL"),
        ((None, "teal:DL"), "teal:DL"),
        (("teal:DL", "pink:DL", "teal:DL"), None),
        (("nonsense", "teal:DL"), "teal:DL"),
    ],
)
def test_a_row_of_several_rooms_wears_the_look_they_gave_it(
    rooms: tuple[str | None, ...], shown: str | None
) -> None:
    """A row that folds an agent's rooms (§29.12) shows the one look they gave it; a room with none doesn't
    count, two that differ give the harness's icon whatever comes after, and a value nobody knows is no look.
    Fails if the first or last room wins, or a room without a look hides another's."""
    assert one_look(rooms) == shown
