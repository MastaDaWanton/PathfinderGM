"""A body's natural attacks are never held in a hand, and ride a full attack as secondaries.

Playtest 2026-11-27 (her goblin, Purple Stapler, owner note 3). The forge wrote
`"equipped": weapons[0]`, and a world goblin's first weapon is its bite, so she started
with the bite "in hand". Her first full attack (turn-log row 9) rolled `Attack with bite`
carrying `two-weapon fighting (primary hand, light off-hand weapon) -4`, the fist beside
it as the off hand at -8: the combat bar had offered the fist as the bite's off hand.

The book (CRB, Combat, Natural Attacks; d20pfsrd.com/gamemastering/combat/): natural
attacks combine "with attacks made with a melee weapon and unarmed strikes, so long as a
different limb is used for each attack ... all of your natural attacks are treated as
secondary natural attacks, using your base attack bonus minus 5 and adding only 1/2 of
your Strength modifier on damage rolls". No two-weapon penalty: they are no hand's.
Multiattack (Bestiary) makes the -5 a -2.
"""
from __future__ import annotations

import copy
import json

from rules import creation, races
from rules.dice import Dice
from rules.engine import Engine, Scene
from rules.sheet import from_dict, load_pc, to_dict
from rules.bestiary import instantiate
from tests._board import face_to_face

WORLD = "aurvantis-campaign"
BITE = {"key": "bite", "name": "bite", "type": "piercing", "count": 1,
        "damage": {"small": "1d4", "medium": "1d6"}}
CLAWS = {"key": "claws", "name": "claws", "type": "slashing", "count": 2,
         "damage": {"small": "1d3", "medium": "1d4"}}


def _goblin() -> dict:
    built, problems = creation.build({
        "name": "Purple", "race": "goblin", "class": "fighter", "world": WORLD,
        "pronouns": "she/her", "choices": ["str", "int", "cha"], "skills": [], "feats": [],
        "abilities": {"str": 16, "dex": 14, "con": 14, "int": 10, "wis": 10, "cha": 10}})
    assert problems == [], problems
    return built["sheet"]


def _with(monkeypatch, *weapons):
    """Kesst (a fixture PC) with these natural attacks on her race document."""
    pc = load_pc("fixtures/pc-kesst.json")
    real = races.all_races()
    doc = copy.deepcopy(real[pc.race])
    doc["weapons"] = [dict(w) for w in weapons]
    monkeypatch.setattr(races, "all_races", lambda: {**real, pc.race: doc})
    pc.equipped = "unarmed"
    return pc


def test_the_forge_puts_the_fist_in_hand_and_keeps_the_bite_on_the_body():
    """Her goblin started holding its bite; it now starts with empty hands."""
    sheet = _goblin()
    assert sheet["equipped"] == "unarmed"
    assert "bite" in sheet["weapons"]
    actor = from_dict(sheet, ref="pc")
    assert actor.natural_weapon("bite") is not None


def test_a_save_with_the_bite_in_hand_loads_with_the_fist():
    """Every goblin, orc, half-orc, tengu and catfolk forged before 2026-11-28 held its
    natural attack; on load it goes back to the body."""
    sheet = dict(_goblin(), equipped="bite")
    actor = from_dict(json.loads(json.dumps(sheet)), ref="pc")
    assert actor.equipped == "unarmed"
    # A beast's bite is still its own default swing.
    beast = from_dict(dict(sheet, kind="npc"), ref="c1")
    assert beast.equipped == "bite"


def test_a_full_attack_with_the_fist_ends_with_the_bite_as_a_secondary():
    actor = from_dict(_goblin(), ref="pc")
    plan = actor.attack_plan("unarmed", True)
    assert plan[-1] == ("bite", 0)
    assert actor.attack_plan("unarmed", False) == [("unarmed", 0)], "a single attack is one"
    mods = actor.attack_modifiers("bite", 0, beside_weapons=actor.natural_beside(
        "unarmed", "bite"))
    said = {m.source: m.value for m in mods}
    assert said["bite, secondary natural attack"] == -5
    assert not any("two-weapon" in s for s in said)
    str_mod = actor.ability_mod("str")
    dmg = {m.source: m.value for m in actor.damage_modifiers("bite", beside_weapons=True)}
    assert dmg.get("Str") == str_mod // 2


def test_the_bite_is_offered_in_no_hand():
    """The combat bar's off-hand list is the engine's own rule (`_off_hand_refusal`)."""
    actor = from_dict(_goblin(), ref="pc")
    assert "not held in a hand" in Engine._off_hand_refusal(actor, "unarmed", "bite")
    assert "not held in a hand" in Engine._off_hand_refusal(actor, "bite", "unarmed")


def test_claws_give_way_to_what_the_hands_hold(monkeypatch):
    """"You cannot make a claw attack and also use that hand to make attacks with a
    longsword" (CRB). Rake is a grapple's, never an ordinary full attack's."""
    pc = _with(monkeypatch, BITE, CLAWS, {**CLAWS, "key": "rake", "name": "rake"})
    assert pc.natural_tail("unarmed") == ["bite", "claws", "claws"]
    assert pc.natural_tail("longsword") == ["bite", "claws"]
    assert pc.natural_tail("greatsword") == ["bite"]
    assert pc.natural_tail("longsword", "dagger") == ["bite"]
    assert pc.natural_tail("bite") == [], "a natural full attack is the body's own"


def test_multiattack_makes_the_secondary_penalty_two(monkeypatch):
    pc = _with(monkeypatch, BITE, CLAWS)
    before = {m.source: m.value for m in pc.attack_modifiers("bite", 0, beside_weapons=True)}
    pc.feats = list(pc.feats) + ["multiattack"]
    after = {m.source: m.value for m in pc.attack_modifiers("bite", 0, beside_weapons=True)}
    assert before["bite, secondary natural attack"] == -5
    assert after["bite, secondary natural attack"] == -2


def _turn(e, foe, *params):
    raws = [{"op": "attack", "actor": "pc", "target": foe.ref, "because": "t",
             "params": p} for p in params]
    res = e.run(e.validate(raws, origin="author:test"))
    seen = list(res.outcomes)
    for _ in range(30):
        if res.awaiting is None:
            break
        res = e.resume(face=1)
        seen += [o for o in res.outcomes if o not in seen]
    return seen


def test_the_engine_rolls_the_bite_as_a_secondary_with_no_two_weapon_penalty(monkeypatch):
    """Her row 9's shape, with the fist in hand and in the off hand refused: the swings
    are the fist and then the bite at -5, and nothing says two-weapon."""
    pc = _with(monkeypatch, BITE)
    s = Scene(location_id="t")
    s.add(pc)
    foe = instantiate("guildhand", scene=s, name="the thug")
    foe.hp = foe.hp_base = 200
    s.add(foe)
    e = Engine(s, Dice(seed=4), world=None)
    e.run(e.validate([{"op": "begin_encounter", "actor": "pc", "because": "t",
                       "params": {"sides": {"us": ["pc"], "them": [foe.ref]}}}],
                     origin="author:test"))
    face_to_face(s, "pc", foe.ref)
    seen = _turn(e, foe, {"full_attack": True, "weapon": "unarmed"}, {"weapon": "bite"})
    labels = [r for o in seen for r in (o.rolls or [])
              if r.label.startswith("Attack with")]
    assert "Attack with bite" in [r.label for r in labels], [r.label for r in labels]
    bite = next(r for r in labels if r.label == "Attack with bite")
    sources = {m.source: m.value for m in bite.modifiers}
    assert sources.get("bite, secondary natural attack") == -5
    assert not any("two-weapon" in k for k in sources)
    # The bite op after it in the same turn is refused rather than rolled twice.
    assert [r.label for r in labels].count("Attack with bite") == 1
    assert any(o.status == "refused" and "already struck" in str(o.tell or o.because)
               for o in seen), [(o.op, o.status, o.tell) for o in seen]


def test_a_round_trip_keeps_the_fist_in_hand():
    actor = from_dict(_goblin(), ref="pc")
    again = from_dict(json.loads(json.dumps(to_dict(actor))), ref="pc")
    assert again.equipped == "unarmed" and again.natural_weapon("bite") is not None
