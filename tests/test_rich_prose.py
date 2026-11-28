"""Richer prose without new errors (feat/rich-prose, 2026-11-28): set dressing from held
facts, length by the beat's weight, and a demonstration library.

What each test holds, and the measurement behind it:

  * the Branford bridge's whole record is "Over the water, and tolled either way.", and no
    brief section ever printed a place's own `about`: the sheet carries it now;
  * the first live probe put the bridge's whole sheet on the goodbye slot before the walk
    and left the arrival slot bare: on an arrival the walking act is dressed;
  * the probe's daylight line "the shadows short" came back "midday sun beats down" —
    weather the engine does not hold; and an indoor inn saw the town's stilt-houses
    "against the midday sky": daylight and the town's look only under an open sky;
  * Vormoor's "Daily life" is "guild rank determining status more than birth", offered as
    a look on the probe: only the keys that can be seen;
  * a "busy" sound (prices called, a hammer on the anvil) puts people in an empty place:
    only with a crowd or somebody there;
  * the weight is the engine's: a first visit, a stranger first seen, a fight ended or a
    find make a full beat; a revisit is usual; a beat of refusals stays brief;
  * the library: every passage parses, every WORDS entry is on its own PROSE (or the leak
    check can never fire), no digits and no names (a name shown becomes a person who does
    not exist, `intimate._CAPITAL`), and every PROSE is in the echo index.
"""
from __future__ import annotations

import re

from gm import narration, passages, planned, prompts, set_dressing
from rules.engine import Outcome

from _a_truth import MARKET, VORMOOR, WORLD, scene_at

BRANFORD = WORLD.by_name("Branford", kind="CITY")
BRIDGE = f"{BRANFORD.id}~urban:the-bridge"


def _run(engine, ops):
    return engine.run(engine.validate(ops, origin="author:test")).outcomes


def test_the_bridge_says_what_its_own_record_says():
    """"Over the water, and tolled either way." never reached the narrator; the slot
    wrote "a long drop" around it (the owner's 2026-11-27 game)."""
    agent, _ = scene_at(BRIDGE, location=BRANFORD)
    lines = set_dressing.sheet(agent.engine, "", "usual")
    assert "this spot in its own words: Over the water, and tolled either way." in lines


def test_a_brief_beat_gets_no_sheet():
    agent, _ = scene_at(BRIDGE, location=BRANFORD)
    assert set_dressing.sheet(agent.engine, "", "brief") == []


def test_daylight_names_no_weather_and_stays_outdoors():
    """"the shadows short" came back "midday sun beats down"; the indoor inn saw the sky."""
    for line in set_dressing.table()["daylight"].values():
        assert not re.search(r"\b(sun|cloud|rain|shadows?|clear|overcast)\b", line), line
    agent, _ = scene_at(f"{VORMOOR.id}~urban:the-inn")
    agent.engine.scene.clock_minutes = 13 * 60
    brief = "  Architecture: coral and driftwood stilt-housing"
    lines = set_dressing.sheet(agent.engine, brief, "full")
    assert not any(x.startswith(("the daylight", "how the settlement looks")) for x in lines)
    agent, _ = scene_at(MARKET)
    agent.engine.scene.clock_minutes = 13 * 60
    lines = set_dressing.sheet(agent.engine, brief, "full")
    assert "the daylight: broad daylight" in lines or len(lines) > 1


def test_only_a_seen_key_is_offered_as_the_settlements_look():
    brief = ("  Daily life: guild rank determining status more than birth\n"
             "  Architecture: coral and driftwood stilt-housing")
    assert set_dressing._looks_facts(brief) == ["coral and driftwood stilt-housing"]


def test_busy_sounds_need_people():
    """A busy line in an empty place is a person the engine never put there."""
    agent, _ = scene_at(BRIDGE, location=BRANFORD)
    scene = agent.engine.scene
    _kind, row = set_dressing.kind_of(agent.engine.here())
    busy = set(row["busy"])
    from rules import crowds

    assert not any(not a.is_pc for a in scene.actors.values())
    assert crowds.standing(scene, scene.at) is None
    for _ in range(12):
        lines = set_dressing.sheet(agent.engine, "", "full")
        assert not any(x.split(": ", 1)[-1] in busy for x in lines), lines


def test_a_first_visit_weighs_full_and_a_revisit_usual():
    """Inform's room description in full on the first visit, brief after."""
    agent, _ = scene_at(MARKET)
    e = agent.engine
    first = _run(e, [{"op": "travel", "actor": "pc", "params": {"place": "the well"}}])
    assert planned.first_visit(first), first[0].effects
    assert planned.beat_weight(e, first, []) == "full"
    _run(e, [{"op": "travel", "actor": "pc", "params": {"place": "the market"}}])
    again = _run(e, [{"op": "travel", "actor": "pc", "params": {"place": "the well"}}])
    assert not planned.first_visit(again)
    assert planned.beat_weight(e, again, []) == "usual"
    assert planned.beat_kind(e, again, []) == "arrival"


def test_refusals_and_nothing_decided_stay_brief():
    agent, _ = scene_at(MARKET)
    e = agent.engine
    refused = [Outcome(intent_id="i1", op="travel", status="refused", tell="No such place.")]
    assert planned.beat_weight(e, refused, []) == "brief"
    assert planned.beat_weight(e, [], []) == "brief"


def test_a_find_and_a_first_meeting_weigh_full():
    agent, _ = scene_at(MARKET)
    e = agent.engine
    found = [Outcome(intent_id="i1", op="check", tell="You find a hatch.",
                     effects=[{"kind": "knows_where", "ref": "x"}])]
    assert planned.beat_weight(e, found, []) == "full"
    assert planned.beat_kind(e, found, []) == "discovery"
    said = [Outcome(intent_id="i1", op="say", tell="You greet them.")]
    assert planned.beat_weight(e, said, [{"key": "reply", "meets": "c1"}]) == "full"


def test_the_arrival_slot_is_the_one_dressed():
    """The probe dressed the goodbye ("You turn your back on Ashla …"), not the walk."""
    agent, _ = scene_at(MARKET)
    e = agent.engine
    out = [Outcome(intent_id="i1", op="leave_talk", tell="You take your leave of them."),
           *_run(e, [{"op": "travel", "actor": "pc", "params": {"place": "the well"}}])]
    slots = [{"key": "fact1", "want": 220, "say": "x", "tells": [out[0].tell]},
             {"key": "fact2", "want": 220, "say": "y", "tells": [out[1].tell]}]
    planned.see_slot(slots, "", e, "full", "arrival", out)
    assert "see" not in slots[0] and slots[1].get("full"), slots


def test_every_passage_parses_and_carries_its_own_leak_words():
    lib = passages.library()
    kinds = {b["kind"] for b in lib}
    assert kinds == set(passages.KINDS), kinds
    assert {b["length"] for b in lib if b["kind"] == "arrival"} == {"long", "short"}
    for b in lib:
        assert b["words"], b["facts"][:60]
        for w in b["words"]:
            assert narration_has(b["prose"] + " " + b["facts"], w), (w, b["prose"][:60])
        assert not re.search(r"\d", b["prose"]), b["prose"]


def narration_has(text: str, word: str) -> bool:
    """Present by the leak check's own reading (a leak is a word present on the page)."""
    return bool(planned.demo_leak(text, [word], ""))


def test_no_passage_holds_a_name():
    """A capitalised word mid-sentence is most likely a name, and a name shown to the
    narrator becomes a person who does not exist (`intimate._CAPITAL`)."""
    from gm import intimate

    for b in passages.library():
        names = [m for m in intimate._CAPITAL.findall(b["prose"])
                 if m not in intimate._NOT_NAMES]
        assert not names, (names, b["prose"][:80])


def test_every_passage_is_in_the_echo_index():
    """A copied passage is caught like any demonstration (tests/test_demonstration_echoes)."""
    index = narration.demonstration_index()
    for b in passages.library():
        assert narration.copied_sentences(b["prose"], index) or len(b["prose"].split()) < 10, \
            b["prose"][:60]
    names = [n for n, _ in prompts.demonstrations() if n.startswith("PASSAGES[")]
    assert len(names) == len(passages.library())


def test_padding_is_found_and_a_held_weather_word_is_not():
    """28 first-visit arrivals asked for a full passage: a weather word on 14 (2 before),
    a mood sentence on 11 (1 before) — "The midday sun beats down", "the weight of the
    village's social structure … is felt in the hushed, solemn atmosphere"."""
    text = ("You reach the bridge. The midday sun beats down on the span. Here, the weight "
            "of the village's social structure is felt in the hushed atmosphere. Water "
            "moves under the span.")
    bad = planned.padded(text, "underfoot: a span")
    assert len(bad) == 2 and "midday sun" in bad[0] and "atmosphere" in bad[1], bad
    assert planned.padded("Fog lies on the water.", "the land: fog on the coast") == []


def test_a_padding_reask_that_talks_about_the_prompt_is_refused():
    """v2 replay: one padding re-ask of 31 came back "The final prompt asks to ensure the
    description of the floor being lower than the room below is kept…"."""
    replies = iter(['{"text": "The final prompt asks to ensure the floor is kept."}'])

    class _Out:
        calls = [{}]
        notes: list = []

    def fake_ask(*a, **kw):
        import json as _j
        t = _j.loads(next(replies))["text"]
        return t, {"text": t}

    real = planned._ask
    planned._ask = fake_ask
    try:
        text, _ = planned._not_padded(
            _Out(), [{"content": ""}, {"content": ""}], [{}], 0, [], None, {"key": "fact1"},
            "You climb the stair. The midday sun pours in.", {}, final=False, lift=None,
            core=True)
    finally:
        planned._ask = real
    assert text == "You climb the stair.", text


def test_a_full_passage_needs_the_facts_to_fill_it():
    """The library's upper floor had two concrete lines, was asked for four to six
    sentences, and padded: sun, "palpable", and the settlement's priest-scribes turned
    into a person (7 of 28 replayed arrivals). Too few lines and the slot is asked as
    usual; the settlement's social sentence never rides a full passage."""
    assert set_dressing.concrete(["the hour: midday", "the place in its own words: x",
                                  "underfoot: a floor", "a smell: dust"]) == 2
    agent, _ = scene_at(MARKET)
    e = agent.engine
    out = _run(e, [{"op": "travel", "actor": "pc", "params": {"place": "the well"}}])
    thin = [{"key": "fact1", "want": 220, "say": "x", "tells": [out[0].tell]}]
    planned.see_slot(thin, "THE PLACE, IN ITS OWN WORDS: guild rank rules here.", e,
                     "full", "arrival", out)
    assert "the place in its own words" not in thin[0].get("see", "")


def test_a_floor_of_a_place_reads_as_that_place_indoors():
    kind, row = set_dressing.kind_of(type("P", (), {"name": "the upper floor of the library",
                                                    "terrain": "urban", "id": ""})())
    assert kind == "the library" and row["open"] is False


def test_a_passage_is_never_shown_twice_running():
    said: dict = {}
    picks = [passages.pick("arrival", "long", said)["prose"] for _ in range(4)]
    assert all(a != b for a, b in zip(picks, picks[1:])), picks


# --- what a person wears and carries (owner, 2026-11-28) -------------------------------

def _guard():
    agent, _ = scene_at(MARKET, [("the watch officer", "guard-officer")])
    scene = agent.engine.scene
    return scene, next(a for a in scene.actors.values() if a.name == "the watch officer")


def test_a_guard_wears_her_printed_plate_and_carries_her_guisarme():
    """Her stat block prints "full plate, masterwork guisarme, javelin, nets (2), sap";
    none of it had ever reached the page."""
    from gm import person_look

    scene, guard = _guard()
    seen = person_look.seen(guard, scene)
    assert "full plate" in seen and "guisarme" in seen, seen


def test_gear_is_read_live_so_a_disarmed_guard_carries_nothing():
    from gm import person_look

    scene, guard = _guard()
    guard.weapons = []
    guard.kit_pending = {}
    seen = person_look.seen(guard, scene)
    assert "guisarme" not in seen and "full plate" not in seen, seen


def test_charisma_says_only_its_ends():
    """PF1e Charisma includes appearance (CRB p.17); its middle says nothing."""
    from gm import person_look

    scene, guard = _guard()
    for cha, has in ((4, True), (10, False), (17, True)):
        guard.abilities["cha"] = cha
        assert ("looks:" in person_look.seen(guard, scene)) is has, cha


def test_a_creature_gets_no_person_line():
    from gm import person_look

    agent, _ = scene_at(MARKET, [("the wolf", "wolf")])
    wolf = next(a for a in agent.engine.scene.actors.values() if a.name == "the wolf")
    assert person_look.seen(wolf, agent.engine.scene) == ""


def test_the_first_sight_sentence_carries_the_gear_written_by_code():
    """In the brief alone the narrator used the gear on 0 of 12 probe pages; the sentence
    beside the face is written from the sheet, so it is on the page and cannot be
    invented: weapons in the same place said together, nothing the sheet lacks."""
    from gm import person_look

    scene, guard = _guard()
    text = person_look.sentence(guard, scene)
    assert text.startswith(("They wear", "She wears", "He wears")) and "full plate" in text, text
    assert "guisarme" in text and text.count("at the belt") <= 1, text
    guard.weapons, guard.kit_pending = [], {}
    assert "guisarme" not in person_look.sentence(guard, scene)


def test_a_hidden_person_named_on_the_page_is_not_described_as_standing_there():
    """Her inn, replayed: Drenn Ironvale stood there hidden, out of PEOPLE HERE NOW, and
    the open matter's sentence named him ("the innkeeper mentions Drenn Ironvale is in
    need of more Glowvine"); the first-sight backstop then appended his face and gear —
    a man nobody could see, described as standing there. Seen, he is owed a face."""
    from gm import judgement
    from rules.activeeffect import ActiveEffect

    agent, _ = scene_at(MARKET, [("Drenn Ironvale", "guildhand")])
    scene = agent.engine.scene
    drenn = next(a for a in scene.actors.values() if a.name == "Drenn Ironvale")
    drenn.appearance, drenn.described = "Orc: Powerfully built.", False
    beat = "The innkeeper mutters that Drenn Ironvale is in need of more Glowvine."
    drenn.apply_effect(ActiveEffect(name="hidden", kind="condition", key="hidden",
                                    source="test", duration="until-dismissed",
                                    tags=("state.hidden",)))
    assert drenn.ref not in judgement.settle_descriptions(scene, beat)
    drenn.effects = [e for e in drenn.effects if "state.hidden" not in (e.tags or ())]
    assert drenn.ref in judgement.settle_descriptions(scene, beat)
