"""The first thing the player reads, and the rule about first-level hit points.

The old opening was one hard-coded sentence — a shut guild yard, after dark, in a town
named by a literal entity id out of the shipped fixture. It told a wizard, a paladin
and a Blood Bender the same thing, gave them nothing to do and nobody to do it with,
and any world that was not Pangrella began nowhere at all.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from play import opening
from rules import creation


# --- first level takes the maximum ---------------------------------------------------

def test_first_level_takes_the_whole_die_and_never_rolls_it():
    """"2d8 is a roll that should be made to get my actual health (2d8 +Con) however
    lvl 1 should get Max HP (16 + Con)". First level is the kind rule in 1e: you do
    not roll, you take the top of the die. For 2d8 the top is 16."""
    assert creation.max_hit_die("2d8") == 16
    built, problems = creation.build({
        "name": "Full Health", "race": "half-orc", "bonus_ability": "con",
        "class": "blood bending",
        "pronouns": "she/her",
        "abilities": {"str": 10, "dex": 10, "con": 14, "int": 10, "wis": 10, "cha": 10},
        "skills": [], "feats": [], "paths": ["coagulator"],
    })
    assert problems == [], problems
    # Con 14 +2 half-orc = 16, a +3 modifier. 16 from the dice, and no dice were rolled.
    # Constitution on EACH of the two Hit Dice (CRB p.30, "add your Constitution modifier
    # to each roll"), as the sheet itemises it ("Con x 2 HD"): until 2026-11-01 the forge
    # added +3 once and the stored roll came out 13, three short of the 16 the dice show.
    # And the favoured class's hit point, the forge's default (CRB p.31).
    assert built["sheet"]["abilities"]["con"] == 16
    assert built["sheet"]["hp"] == 16 + 3 * 2 + 1 == built["sheet"]["hp_max"]
    from rules.sheet import from_dict
    assert from_dict(built["sheet"]).hp_base == 16


@pytest.mark.parametrize("cid,die", [
    ("barbarian", 12), ("fighter", 10), ("rogue", 8), ("wizard", 6),
])
def test_the_core_classes_take_their_own_die_whole(cid, die):
    built, problems = creation.build({
        "name": f"Max {cid}", "race": "human", "bonus_ability": "str", "class": cid, "pronouns": "she/her",
        "abilities": {"str": 10, "dex": 10, "con": 10, "int": 10, "wis": 10, "cha": 10},
        "skills": [], "feats": [],
        "spellbook": creation.starter_spells(cid),
    })
    assert problems == []
    # Con 10 is no modifier either way; +1 is the favoured class's hit point (CRB p.31).
    assert built["sheet"]["hp"] == die + 1


# --- the opening reads off any world -------------------------------------------------

@dataclass
class FakeEntity:
    id: str
    kind: str
    name: str
    summary: str = ""
    scale: str | None = None
    facts: dict = field(default_factory=dict)
    sections: list = field(default_factory=list)

    def fact(self, key, default=""):
        return self.facts.get(key, default)


@dataclass
class FakeWorld:
    name: str
    premise: dict
    entities: dict

    def get(self, eid):
        return self.entities.get(eid)


def a_world(**over):
    town = FakeEntity("t1", "CITY", "Averthorn", scale="town", facts={
        "Architecture": "Turf roofs and low stone walls",
        "Social Classes": "Reeve, freeholders, and bonded labour",
        "Daily Norms": "Market on the eighth day",
        "Tension": "The reeve's tithe is two years unpaid",
    })
    world = FakeWorld(name="Elsewhere",
                      premise={"setting": "A drowned coast", "tone": "Bleak"},
                      entities={"t1": town})
    for k, v in over.items():
        setattr(world, k, v)
    return world, town


def test_nothing_in_the_opening_names_the_shipped_fixture():
    """The whole table is common nouns. A proper noun here would be this app writing
    a place into somebody's world that World Bible never wrote."""
    import re

    for s in opening.SITUATIONS:
        for text in (s.when, s.where, s.doing, s.who, s.edge):
            stray = re.findall(r"(?<![.!?] )(?<!^)\b[A-Z][a-z]{2,}", text)
            assert not stray, (text, stray)


def test_every_situation_starts_somewhere_alive():
    """"Puts the player somewhere alive" — every opening is among people, in daylight
    or lamplight, doing something ordinary. None of them is a locked door at midnight,
    which is what the old one was for everybody."""
    for s in opening.SITUATIONS:
        assert s.who, s
        assert "night" not in s.when.lower(), s
        assert s.doing.startswith("You "), s


def test_the_starting_place_is_found_not_named():
    world, town = a_world()
    assert opening.starting_place(world) is town


def test_the_best_described_settlement_wins():
    """Ranking by scale started the game in whichever hamlet sorted first, which was
    reliably the place the export had nothing to say about."""
    world, rich = a_world()
    bare = FakeEntity("t2", "CITY", "Aaronsholt", scale="hamlet")
    world.entities["t2"] = bare
    assert opening.starting_place(world) is rich


def test_a_world_with_no_settlements_still_starts_somewhere():
    world, _ = a_world()
    world.entities = {"c1": FakeEntity("c1", "CONTINENT", "The Long Shelf")}
    assert opening.starting_place(world).name == "The Long Shelf"


def test_a_world_describing_almost_nothing_still_opens():
    """Shorter, never broken. A world written by a different run of World Bible will
    not carry the same fact names, and every lookup here may legitimately miss."""
    world = FakeWorld(name="Sparse", premise={}, entities={})
    assert opening.what_you_know(world, None) == ""
    assert opening.starting_place(world) is None


def test_writing_instructions_are_not_things_the_character_knows():
    """The shipped export carries `tone: Evocative`, and it turned up in the opening
    as something everybody here takes for granted."""
    world, town = a_world()
    known = opening.what_you_know(world, town)
    assert "Bleak" not in known
    assert "a drowned coast" in known


def test_the_worlds_own_names_are_never_restyled():
    """`_clause` lower-cased its first letter to make the litany read better, and
    turned "Khy'vyr-centric clans" into "khy'vyr-centric clans" — the app quietly
    respelling a people that every other page spells correctly."""
    assert opening._clause("Khy'vyr-centric clans.") == "Khy'vyr-centric clans"


def test_the_roll_is_stable_for_a_game_and_varies_between_games():
    """Written into the transcript once, so it must not change under the player on a
    restart — `hash()` is salted per process and would have done exactly that."""
    assert opening.roll("alpha") == opening.roll("alpha")
    assert len({opening.roll(f"game-{n}") for n in range(40)}) > 1


def _game(world, town, cls: str = "ranger", seed=None, weapon: str = "",
          worn: str = ""):
    @dataclass
    class FakePC:
        name: str = "Averil Stane"
        char_class: str = cls
        equipped: str = weapon
        armour: str = worn

    @dataclass
    class FakeScene:
        actors = {}

        def pc(self):
            return FakePC()

    class FakeCampaign:
        id = "four-beats"
        scene = FakeScene()

    game = FakeCampaign()
    game.world, game.location, game.seed = world, town, seed
    return game


def test_the_opening_says_who_where_and_what_is_going_on():
    """Nelson's overture, on the opening of *Trinity* (*The Craft of Adventure*, 2nd
    ed., §"The Overture"): "Already you know: who you are …; exactly where you are …;
    and what is going on". All three, in the order a person orients — where, why and
    who, what, now. Two verdicts set it: 2026-09-04, "opens with distant lore" and
    buries the tension; 2026-09-05, of the tension-first order that replaced it, "I
    have no idea what is going on or where i am. hardly even know what i am supposed
    to be doing" — Emily Short's oldest note, that a player needs "an obvious
    starting problem". Where comes first; the errand is on the screen."""
    world, town = a_world()
    text = opening.compose(_game(world, town), "a stranger here")
    body = text.split("\n\n")
    assert len(body) == 4, body
    assert body[0].split()[0] in ("Mid-morning", "Just", "Late", "Early", "Morning",
                                  "Midday", "Afternoon", "Evening", "Dusk")
    assert "Averthorn" in body[0]                                 # exactly where, first
    # The fact's own words joined into English, and since 2026-09-28 said as what the
    # player sees round the spot rather than quoted as a label (the owner: "we need
    # descriptions of what the room looks like") — so the field's capital goes.
    assert "The buildings round about are turf roofs and low stone walls" in body[0]
    assert body[1].startswith("You are Averil Stane")            # who, and why
    assert "You came" in body[1]
    assert "has stopped to watch." in body[2]                    # what is going on
    assert body[3].startswith("You could ") and body[3].endswith("."), "beats end on the scene (owner, 2026-11-28)"
    assert "The reeve" not in text, "the strain is the GM's note, not the first screen"


def test_every_situation_carries_an_errand_the_player_can_act_on():
    for s in opening.SITUATIONS:
        assert s.errand.startswith("You came"), s.errand
        assert s.errand.endswith("."), s.errand
    assert len({s.errand for s in opening.SITUATIONS}) == len(opening.SITUATIONS)
    could = opening.suggestions_for(opening.SITUATIONS[0])
    assert len(could) == 3 and could[0].startswith("Ask the woman at the bread stall")


def test_something_is_already_happening_when_the_game_picks_up():
    """The player used to arrive beside a man in a doorway with nothing in motion:
    "You are watching a thing being made that you half know how to make. The
    apprentice minding the door is close enough to speak to. What do you do?"

    Dungeon World's rule for a first session (SRD, "First Session") is to "start the
    session with a group of player characters … in a tense situation", and Nelson's
    overture has to carry "what is going on" as well as who and where. Every situation
    now opens on something already moving, and it is never explained: the explanation
    is the GM's private note, and asking is the player's first turn.
    """
    world, town = a_world()
    for s in opening.SITUATIONS:
        assert s.edge, s
        assert s.edge.rstrip().endswith("."), s
    text = opening.compose(_game(world, town), "a stranger here")
    assert "close enough to speak to" not in text
    assert "has stopped to watch." in text


def test_the_role_is_what_you_carry_not_a_label():
    """The first cut put the class in the question after Infocom's *Witness* — "What
    should you, the detective, do now?" — and on the sentence: "You are Borin
    Achereth, a Fighter." The player named both as the failure, 2026-09-04: "replace
    game labels with immersive flavor", and their own revision showed the fighter as
    "hand near your blade". The sheet already knows what is at the hip; the word for
    the class appears nowhere on the first screen."""
    world, town = a_world()
    text = opening.compose(_game(world, town), "a stranger here")
    assert not text.rstrip().endswith("?"), "beats end on the scene (owner, 2026-11-28)"
    import re

    assert not re.search(r"ranger", text, re.I), text     # "stranger" is not a class
    blooded = opening.compose(_game(world, town, cls="blood bending"), "a stranger here")
    assert "Blood Bend" not in blooded
    # And what they carry does the showing, from the sheet, never invented.
    armed = opening.compose(_game(world, town, weapon="longsword", worn="chain shirt"),
                            "a stranger here")
    assert "with a longsword at your side and in chain shirt" in armed
    assert "at your side" not in text, "an unarmed character is not handed a weapon"


def test_the_opening_is_striking_and_concise():
    """Nelson: the opening "ought to be striking and concise (not an effort to sit
    through, like the title page of `Beyond Zork')". His model does it in two
    paragraphs and 83 words. Measured across all twelve situations on 2026-09-03 this
    runs 79 to 91 words; the old one ran past 200, most of it the export's premise.

    A ceiling rather than an exact count, because a world with a longer place name or
    a longer architecture fact legitimately costs a few words.
    """
    world, town = a_world()
    counts = []
    for s in opening.SITUATIONS:
        game = _game(world, town)
        text = _with_situation(s, lambda: opening.compose(game, "a stranger here"))
        counts.append(len(text.split()))
    # 150 since 2026-09-05: the errand ("You came for a day's paid work…") and the
    # "You could…" line each cost a sentence, on the player's own finding that the
    # screen said neither why they were there nor what they might do about it.
    # 190 since 2026-09-28: the first paragraph describes the spot itself — its
    # buildings, its light, a sound and a smell — on the owner's ruling that an opening
    # naming the architecture instead of the room "tells the player nothing".
    assert max(counts) <= 190, counts
    assert min(counts) >= 60, counts


def _with_situation(situation, fn):
    """Compose against one named situation rather than whichever the seed rolls."""
    original = opening.situation_for
    opening.situation_for = lambda _campaign: situation
    try:
        return fn()
    finally:
        opening.situation_for = original


def test_the_first_screen_is_not_a_list_of_promises():
    """D.G. Jerz, *Exposition in Interactive Fiction*: "Casual details like these are
    often found enriching ordinary prose narratives, but when they appear in the
    opening screen of an IF game, they take on a great deal of prominence" — every
    noun on the first screen reads as a thing the player may touch.

    Measured on the user's own world, 2026-09-03: the opening's first paragraph was
    sixteen comma-separated facts joined by semicolons, read straight out of the
    export's `premise`, which is the set of dials World Bible generated the world
    with — "varying by region" appeared three times and one value carried its own
    typo. Nobody was born knowing that, and none of it could be touched.
    """
    world, town = a_world()
    text = opening.compose(_game(world, town), "a stranger here")
    assert text.count(";") == 0, text
    assert "A drowned coast" not in text, "the premise is the generator's dials"
    assert "What you know" not in text


def test_the_narrator_never_decides_for_the_player():
    """Jerz, same essay, on an opening that says "you realize", "you can't bear" and
    "you decide": "The player doesn't get the chance to respond emotionally to the
    scene, and to decide upon a course of action accordingly." He calls "something
    tells you" a "narrative cop-out". Detected rather than remembered, which is this
    repo's own rule about prompt rules versus mechanical checks."""
    import re

    banned = re.compile(r"you reali[sz]e|you decide|you can't bear|"
                        r"something tells you|you feel that", re.I)
    world, town = a_world()
    for s in opening.SITUATIONS:
        game = _game(world, town)
        text = _with_situation(s, lambda: opening.compose(game, "a stranger here"))
        found = banned.findall(text)
        assert not found, (s.where, found)


def test_the_person_beside_you_is_not_watching_themselves():
    """The edge is about the world and the watcher is about the person, and the first
    cut mixed them: the crier's situation read "The crier has stopped in the middle of
    a notice … The crier working through the notices has stopped to watch." Three of
    the twelve did this. The edge may not name the person it is being watched by."""
    for s in opening.SITUATIONS:
        # The person-word itself: the first real word after "the" — "crier",
        # "foreman", "watchman". Not every long word in the phrase, or "the woman at
        # the bread stall" would forbid an edge about a stall.
        words = [w for w in s.who.lower().split() if w != "the" and len(w) > 3]
        assert words, s.who
        assert words[0] not in s.edge.lower(), (s.who, s.edge)


def test_the_world_is_introduced_from_the_place_not_the_dials():
    """The preface the first cut of this rewrite threw out with the bathwater.

    Reported at the table: "the intro to the world is missing". Deleting the premise
    was right — it is the set of knobs World Bible generated with — but the settlement
    carries what its author actually wrote, and that only ever needed to be a sentence
    instead of a field.

    Each sentence reads its own keys, because the fact has to fit the sentence. The
    first cut shared one list and produced "Vyrakon keeps to merchants, artisans,
    farmers and herders" (a rule that is a list of trades) and "The day here is mixed
    economy with market-driven trade" (a day that is an economy).
    """
    world, town = a_world()
    town.facts["Formal Power"] = "matriarchal clan law"
    town.facts["Daily Norms"] = "morning markets, evening prayers"
    said = opening.the_world_here(town)
    # The frames changed 2026-09-28, when the owner's screenshot read "Zhilvarnia
    # keeps to Council of Elders advises on land use and trade" and "The day here is
    # Daily markets, …": a clause stands alone, a noun phrase gets a frame that fits it.
    assert said == ("Averthorn answers to matriarchal clan law. "
                    "Days here are shaped by morning markets and evening prayers.")

    # A place that describes its people and not its government still gets a preface,
    # and the clock still names the place, because that preface does not.
    del town.facts["Formal Power"]
    text = opening.compose(_game(world, town), "a stranger here")
    # "Reeve" is the field's capital, not a name the world uses, so it is lowered
    # (`opening._lower_common`, 2026-09-28).
    assert "Its people are reeve, freeholders and bonded labour." in text
    assert "Averthorn" in text, "the one thing the overture may not drop"


def test_an_oxford_comma_does_not_become_two_conjunctions():
    """"merchants, artisans, farmers, and herders" is a field with the conjunction
    already on the last item, and joining it again read "farmers and and herders"."""
    assert opening._listed("merchants, artisans, farmers, and herders") == \
        "merchants, artisans, farmers and herders"
    assert opening._listed("wooden buildings, thatched roofs") == \
        "wooden buildings and thatched roofs"
    assert opening._listed("matriarchal clan law") == "matriarchal clan law"


def test_a_world_that_describes_nothing_still_opens_and_still_names_the_place():
    """The preface is what the place says about itself, so a place that says nothing
    simply has none — and then the clock carries the name, as it always did.

    And it still says what KIND of place it is, because the scale is a FIELD the export
    has carried since 1.0 and not one of the facts an author may or may not have
    written. A world that describes nothing still tells the player whether they are in
    a village or a city."""
    world, town = a_world()
    town.facts.clear()
    assert opening.the_world_here(town) == ""
    text = opening.compose(_game(world, town), "a stranger here")
    assert "in Averthorn," in text
    assert "a town of some thousands of people" in text
