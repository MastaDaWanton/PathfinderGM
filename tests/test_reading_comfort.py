"""Reading comfort: the story's text size and width are the player's (owner note 7,
playtest 2026-11-27: "a way to make the central panel and the font bigger").

Before this the story was fixed at 18px and 58ch inside an 880px column whatever the
screen; hiding the sheet only centred it (the book stayed 880px of a 984px stage at
1024x700). Measured live after the change, Text size 26 and Widest with the sheet hidden:
the book 984px and a line 886px at 1024x700, the book 996px and a line 878px at 1600x900,
and the hit test clean (nothing covered, nothing unreachable, no sideways scroll) at
1024x700, 800x600 and 375x812 in table and map modes.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PREFS = (ROOT / "play" / "static" / "js" / "prefs.js").read_text(encoding="utf-8")
SHELL = (ROOT / "play" / "static" / "js" / "table" / "12-shell.js").read_text(encoding="utf-8")
TABLE = (ROOT / "play" / "templates" / "play" / "table.html").read_text(encoding="utf-8")
HOME = (ROOT / "play" / "templates" / "play" / "home.html").read_text(encoding="utf-8")


def test_the_story_reads_its_size_and_measure_from_variables_with_the_old_defaults():
    """The defaults are the old fixed values, so a player who never opens Settings sees the
    table exactly as before; and no 58ch or fixed story size is left behind to ignore the
    preference (the beat, its fix-it line and the GM record all followed 58ch)."""
    assert ":root { --col-max: 880px; --story-size: 18px; --measure: 58ch;" in TABLE
    assert "font-size: var(--story-size); line-height: 1.7;" in TABLE
    assert "calc(var(--story-size) - 1px)" in TABLE   # the phone's 17px, one under
    css = TABLE[:TABLE.index("</style>", TABLE.index(":root { --col-max"))]
    assert not re.search(r"max-width:\s*58ch", TABLE), "a measure still fixed at 58ch"
    assert css.count("var(--measure)") >= 3


def test_the_table_writes_the_variables_and_follows_a_change_live():
    assert 'PGMPrefs.on("story.size", apply)' in SHELL and 'PGMPrefs.on("story.width", apply)' in SHELL
    for var in ("--story-size", "--measure", "--col-max"):
        assert f'setProperty("{var}"' in SHELL


def test_settings_offers_both_and_mute_leaves_the_text_size_alone():
    """Mute greyed out every `input[type=range][data-pref]`; the text size slider is one,
    so muting the sound would have locked the text size. Mute now takes the sound ones."""
    assert 'data-pref="story.size"' in HOME and 'data-pref="story.width"' in HOME
    assert "input[type=range][data-pref^=\"sound.\"]" in HOME
    assert "input[type=range][data-pref]').forEach(r => { r.disabled" not in HOME


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on this machine")
def test_the_preferences_are_clamped_to_what_the_layout_was_checked_at(tmp_path):
    """The hit test was run at 26px, the largest; a hand-edited 40 or a slider's string
    must not reach the page past it, and an unknown width falls back to Normal."""
    probe = ("const store = {}; const window = { addEventListener() {}, localStorage: {"
             " getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } } };\n"
             + PREFS + r"""
    const P = window.PGMPrefs, out = {};
    out.d = [P.get("story.size"), P.get("story.width")];
    out.big = P.set("story.size", 40); out.small = P.set("story.size", "12");
    out.str = P.set("story.size", "21"); out.junk = P.set("story.size", "huge");
    out.wide = P.set("story.width", "widest"); out.bad = P.set("story.width", "giant");
    console.log(JSON.stringify(out));""")
    f = tmp_path / "prefs_probe.js"
    f.write_text(probe, encoding="utf-8")
    done = subprocess.run([shutil.which("node"), str(f)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr[:2000]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out == {"d": [18, "normal"], "big": 26, "small": 16, "str": 21, "junk": 18,
                   "wide": "widest", "bad": "normal"}, out
