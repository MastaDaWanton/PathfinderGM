"""Lane pt-schemes (playtest 2026-11-27, PLAN class M, audit §4.2): the world's schemes
were cast from anywhere, timed from clock 0, and spoke about quests nobody had offered.

Measured on her Vormoor game and the owner's Branford game the same day:
- the same Morsel Duskwatch (a Moldwarren resident) was A Small Favour's victim in both
  towns, the patron was "a faction within Ashgate Reach" (the world's first conflict) in
  both, and five named strangers from elsewhere were stood in her market;
- `since(campaign) >= 24h` counted from clock 0, and her game began at 18:00 (1080), so
  the errand opened 12 hours 4 minutes into her play;
- the witness's aside ("names Morsel Duskwatch as one Ashgate Reach would sooner see gone")
  fired on the open tick, before anybody had put the errand to her. The rest of that
  half (no aside before the errand is put to them) is pinned in test_a_small_favour.py
  and test_new_schemes.py.
"""
from __future__ import annotations

import pytest

from rules import cards, maps, schemes
from rules.dice import Dice
from rules.engine import Engine, Scene
from rules.sheet import load_pc
from world import loader

WORLD = loader.load_cached("fixtures/aurvantis-campaign.json")
VORMOOR = "bde94b038cba"


@pytest.fixture(autouse=True)
def schemes_on(monkeypatch):
    monkeypatch.setattr(schemes, "ENABLED", True)


def _vormoor(clock: int, began: int = 0):
    s = Scene(location_id=VORMOOR)
    s.add(load_pc("fixtures/pc-kesst.json"))
    s.clock_minutes = clock
    s.began = began
    e = Engine(s, Dice(seed=3), world=WORLD)
    e.place_party(schemes._place_for(e, "market", {})["id"])
    return s, e


def _opens_now(e, sid: str) -> bool:
    doc = schemes.shipped()[sid]
    probe = {"scheme": sid, "opened_at": 0, "fired": {}, "visited": [], "news": [],
             "slots": {n: schemes._place_for(e, sp["place"], sp)
                       for n, sp in doc["slots"].items() if sp.get("place")}}
    return all(schemes._criterion_holds(e, probe, doc, c, []) for c in doc["opens"])


def test_since_campaign_counts_from_the_campaigns_first_minute():
    """Her game began at 1080 and the 24-hour errand opened at 1804: twelve hours in."""
    _s, e = _vormoor(clock=1080 + 12 * 60, began=1080)
    assert not _opens_now(e, "a-small-favour")
    _s, e = _vormoor(clock=1080 + 24 * 60, began=1080)
    assert _opens_now(e, "a-small-favour")


def test_a_new_campaign_records_its_first_minute_and_a_save_keeps_it(tmp_path, settings):
    from play import campaign as campaign_mod

    settings.CAMPAIGN_DIR = str(tmp_path / "campaigns")
    campaign_mod._LIVE.clear()
    c = campaign_mod.new_campaign("pt-schemes", seed=7)
    assert c.scene.began == c.scene.clock_minutes
    path = c.save()
    assert campaign_mod.Campaign.load(path).scene.began == c.scene.began


def test_a_scheme_casts_only_the_towns_own_people():
    """Two schemes open in Vormoor, wanting six people of a town that has four in the
    export. Every world person cast lives in Vormoor; the rest are the town's own minted
    people, a descriptor on the page and a name from the town's pool behind it."""
    s, e = _vormoor(clock=3 * 24 * 60)
    docs = schemes.shipped()
    for sid in ("a-small-favour", "the-lost-thing"):
        schemes.open_scheme(e, docs[sid], turn=1)
    homes = {str(c["id"]): str(c.get("home_id")) for c in WORLD.play["cast"]}
    cast = [sl for inst in s.schemes for sl in inst["slots"].values()
            if sl.get("kind") == "actor"]
    assert len(cast) >= 5
    for sl in cast:
        if sl["entity"]:
            assert homes.get(sl["entity"]) == VORMOOR, sl
        else:
            actor = s.people[sl["ref"]]
            assert actor.name in schemes._ON_THE_PAGE.values() and actor.true_name, sl
    assert "Morsel Duskwatch" not in {sl["name"] for sl in cast}


def test_the_patron_is_a_conflict_of_the_towns_own_nation():
    s, e = _vormoor(clock=3 * 24 * 60)
    inst = schemes.open_scheme(e, schemes.shipped()["a-small-favour"], turn=1)
    nation = WORLD.get(maps.nation_of(WORLD, VORMOOR)).name
    assert inst["slots"]["patron"]["holds"] == nation
    assert inst["slots"]["patron"]["name"] != "a faction within Ashgate Reach"


def test_a_background_tie_may_still_be_from_anywhere():
    """The past is not this town: `place=False` keeps the whole world's cast."""
    s, e = _vormoor(clock=0)
    spoken = set()
    names = set()
    for i in range(12):
        got = schemes._role_for(e, f"tie{i}", {"role": "healer"}, {}, spoken, place=False)
        names.add(got["entity"])
    homes = {str(c["id"]): str(c.get("home_id")) for c in WORLD.play["cast"]}
    assert any(homes.get(n) != VORMOOR for n in names if n)


def test_an_untold_storys_ending_says_nothing_and_leaves_no_card_waiting():
    """A Small Favour ended (`exposed`) for an errand nobody put to the player:
    silent, and the card resolved at once rather than held for a line that would name it."""
    s, e = _vormoor(clock=3 * 24 * 60)
    inst = schemes.open_scheme(e, schemes.shipped()["a-small-favour"], turn=1)
    assert schemes._nobody_told(s, inst)
    inst["_silent_step"] = True
    schemes._outcome(e, inst, schemes.shipped()["a-small-favour"], "exposed", 1)
    errand = cards.find(s, inst["cards"]["errand"])
    assert not errand.live and "pending_resolve" not in inst
