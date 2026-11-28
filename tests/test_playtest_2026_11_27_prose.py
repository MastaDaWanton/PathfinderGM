"""Lane pt-prose: the shape and order of the page, from the 2026-11-27 playtests (0.6.0).

Her game (Purple Stapler, Vormoor) and the owner's (Shadow, Branford); the audit is
pgm-work/report-1127 (classes K, N, P; owner notes 4, 5, 6 and the wording of 3).
"""
from __future__ import annotations

from types import SimpleNamespace

from django.test import override_settings

from gm import narration, planned
from play import campaign as cm
from rules import lives, places
from world.loader import load_cached

AURVANTIS = "fixtures/aurvantis-campaign.json"
BRANFORD = "fffcb34e546e"


# --- P: "What do you do?" removed entirely (owner card 5, 2026-11-28) ---------------

def test_a_beat_ends_on_the_scene_never_on_the_stock_question():
    """29 of her 29 prose beats and 52 of the owner's 55 ended "What do you do?", added
    by `ensure_hand_back` whenever the model had not asked. Now nothing is added, and a
    closing question the narrator wrote goes; a question somebody asks aloud stays."""
    beat = "The challenger lies still in the dirt."
    assert narration.end_on_the_scene(beat) == (beat, "")
    text, gone = narration.end_on_the_scene(
        "The challenger lies still in the dirt. What do you do?")
    assert text == "The challenger lies still in the dirt." and gone == "What do you do?"
    spoken = "Pipsen looks up. 'Another bout?'"
    assert narration.end_on_the_scene(spoken) == (spoken, "")
    assert narration.end_on_the_scene("What now?") == ("What now?", ""), \
        "never down to nothing"


def test_no_worked_example_teaches_the_stock_question():
    """Demonstration volume beats instruction volume: while every example ended on the
    question, the model wrote it itself on the beats the backstop did not reach."""
    from pathlib import Path

    assert "What do you do" not in Path("gm/prompts.py").read_text(encoding="utf-8")


def test_reply_tags_are_walked_and_the_adverb_rides_one_in_three():
    """11 of her 31 beats ended "'…,' X says <adverb>." ("gruffly" four times), the one
    shape `compose_reply` wrote. The shape is walked now, least recently used first:
    tag after, tag before, tag after with the manner."""
    said = {}
    scene = SimpleNamespace(said=said)
    engine = SimpleNamespace(scene=scene)
    shapes = [planned.reply_tag(engine) for _ in range(3)]
    assert sorted(shapes) == [0, 1, 2], shapes
    lines = [planned.compose_reply({"speaker": "c2", "speaker_name": "Pipsen", "tag": t},
                                   "The purse is paid at dusk.", "gruffly") for t in shapes]
    assert sum("gruffly" in x for x in lines) == 1, lines
    assert any(x.startswith("Pipsen says, ") for x in lines), lines
    before = next(x for x in lines if x.startswith("Pipsen says, "))
    assert before.endswith("'The purse is paid at dusk.'</say>"), before


def test_a_tag_before_reply_is_cut_inside_its_words():
    """`cut_slot_sentence` cuts a composed reply inside its quotation and keeps the
    speaker; the tag-before shape must keep that, or a cut loses who said it."""
    line = "Pipsen says, 'The fight is done. The purse is paid at dusk.'"
    assert planned.cut_slot_sentence(line, "The purse is paid at dusk.'") == \
        "Pipsen says, 'The fight is done.'"


# --- K: the face line, never the rote frame ---------------------------------------------

def test_a_face_after_the_first_of_their_people_is_a_sentence_about_them():
    """7 of her 31 beats carried "<name> is of the Orc people: <details>." — every
    person in Vormoor is an Orc. The people is named with its body line, once; after
    that the person's own details are a sentence about them."""
    line = narration.a_face_for(
        "the challenger", "Orc: Old enough to have stopped counting; the marks of an old "
                          "pox across the cheeks; clothes good once.")
    assert line == ("The challenger is old enough to have stopped counting, with the "
                    "marks of an old pox across the cheeks and clothes good once."), line
    assert "people" not in line
    first = narration.a_face_for(
        "the challenger", "Orc: Powerfully built. Somewhere in the middle of life; a "
                          "shaved head, nicked in two places by the razor; clothes good once.")
    assert first.startswith("The challenger is somewhere in the middle of life, with a "
                            "shaved head, nicked in two places by the razor and clothes")
    assert first.endswith("They have the look of the Orc people: Powerfully built."), first


# --- N: one identity -------------------------------------------------------------------

def test_a_role_the_start_gave_is_the_lifes_work(settings):
    """Pipsen Duskwatch was the opening's "the bookmaker", and "bookmaker" named no
    work in occupations.json, so his life was rolled a caravan guard (her save,
    population p1) beside the world's "smuggler-broker": three trades for one man."""
    assert lives.roll("x|p1", phrase="the bookmaker").work_name == "bookmaker"
    assert lives.roll("x|p1", phrase="the informant").work_name == "fixer"
    assert lives.roll("x|p1", phrase="the boatman").work_name == "sailor"
    assert lives.roll("x|p1", phrase="the sergeant").work_name == "town guard"
    named_only = {o["id"] for o in lives.tables()["occupations"] if o.get("named_only")}
    drawn = {lives.roll(f"x|p{i}").work for i in range(400)}
    assert not drawn & named_only, "a role-only work is never a random draw"


# --- owner note 5: the crowd check removes only its words -----------------------------

TOLD = ["The way there ran through the library (where the records are kept) and the "
        "market (where the stalls are). You are at the shrine now. The shrine: somewhere "
        "to be quiet. It takes a few minutes' walk."]
WALKED = ["the library", "the market", "the shrine"]


def test_a_crowd_word_goes_and_the_route_sentence_stays():
    """T530 "I go to the shrine": the beat's one route sentence was cut whole for
    "bustling", and the page kept only the arrival."""
    beat = ("You walk through the library and past the bustling market stalls, eventually "
            "reaching the shrine. The quiet room offers a moment of peace.")
    text, touched = narration.cut_crowd_from_nowhere(beat, False, TOLD[0], told=TOLD,
                                                     places=WALKED)
    assert touched
    assert text == ("You walk through the library and past the market stalls, eventually "
                    "reaching the shrine. The quiet room offers a moment of peace.")


def test_a_crowd_sentence_cut_gives_back_the_engines_route():
    beat = "The crowd presses close around the market stalls. You reach the shrine."
    text, _ = narration.cut_crowd_from_nowhere(beat, False, TOLD[0], told=TOLD,
                                               places=WALKED)
    assert "crowd" not in text
    assert text.startswith("The way there ran through the library and the market."), text


# --- owner note 6: an entrance says its own on the way in ------------------------------

def test_coming_into_branford_at_the_bridge_says_the_bridge_and_its_tolls(tmp_path):
    """T400 "I go to the bridge" from the outskirts: the tell said "You are at the bridge
    now" and nothing else, so the page invented "a wide span over a long drop". The
    world has "Over the water, and tolled either way" and Branford's toll dispute."""
    with override_settings(CAMPAIGN_DIR=str(tmp_path / "c")):
        c = cm.new_campaign("bridge", seed=4, world_source=AURVANTIS, start_town=BRANFORD)
    eng = c.engine()
    world = load_cached(AURVANTIS)
    town = world.get(BRANFORD)
    bridge = next(p for p in eng.places() if p.name == "the bridge")
    out = next((p for p in eng.places() if places.setting_of(p.id) == "outside"), None)
    assert out is not None
    c.scene.at = out.id
    res = eng.run(eng.validate([{"op": "travel", "because": "the player",
                                 "params": {"place": bridge.id}}]))
    tell = " ".join(o.tell for o in res.outcomes)
    assert "You come back into Branford." in tell, tell
    assert "The bridge: " in tell and str(bridge.about).rstrip(".") in tell, tell
    known = places.facts_naming(town, bridge)
    assert known and all("toll" in f for f in known), known
    assert f"Of the bridge and Branford: {'; '.join(known)}." in tell, tell


# --- owner note 3, the wording: a bite is never carried -------------------------------

def test_a_natural_weapon_is_never_at_your_side():
    """Her opening: "You wear a traveler's outfit of leather and carry a bite at your
    side." A body's own attack is not a thing it carries."""
    from play import opening
    from rules.sheet import load_pc

    pc = load_pc("fixtures/pc-kesst.json")
    pc.equipped, pc.armour = "rapier", "none"
    assert opening.carrying(pc) == "with a rapier at your side"
    biter = SimpleNamespace(equipped="bite", armour="leather armor",
                            natural_weapon=lambda k: {"name": "bite"} if k == "bite" else None)
    assert opening.carrying(biter) == "in leather armor"
    assert pc.natural_weapon("rapier") is None


# --- owner note 4: a blow put back goes in the engine's order -------------------------

def test_the_blow_is_read_without_its_result():
    """Her first beat (her turn-log row 4): the fist's tell "You hit the challenger. the
    challenger is unconscious and dying." was one deed, the reader matched only the
    result sentence and said `after`, and the fist was written again at the front."""
    from gm.agent import GMAgent

    assert GMAgent._blow_alone("You hit the challenger. the challenger is unconscious "
                               "and dying.") == "You hit the challenger."


def test_a_missing_blow_goes_after_the_blow_before_it():
    """Engine order was bite (16, badly hurt) then fist (dying); the page showed the
    bite, and the fist's repair went to position 0 — "dying" before the bite."""
    from gm.agent import GMAgent

    page = ("You sink your teeth into the Orc's flesh with a brutal bite. The challenger "
            "staggers.")
    bite = {"tell": "You hit the challenger with the bite.",
            "seen": "You sink your teeth into the Orc's flesh with a brutal bite."}
    fist = {"tell": "You hit the challenger. the challenger is unconscious and dying.",
            "seen": ""}
    at = GMAgent._blow_at(page, [bite, fist], fist)
    assert page[:at].endswith("brutal bite."), page[:at]
    assert GMAgent._blow_at(page, [fist, bite], fist) == 0, \
        "before the first later blow, which here opens the page"
    assert GMAgent._blow_at(page, [{"tell": "x", "seen": ""}, fist], fist) == 0
