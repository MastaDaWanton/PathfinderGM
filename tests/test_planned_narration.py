"""The narrator switch: Free (the narrator as it always wrote) or Planned (gm/planned.py).

Measured 2026-10-09 on the owner's gemma-4-12B heretic, three live runs hand-scored against
the engine's facts: the free narrator made ~10 errors in 12 town beats, ~8 in 10
conversation beats and ~8-9 in 8 fight beats (invented people, inns and institutions, a
window escape written when the engine said only "battle is joined"); the engine-planned
beat, its slots written one call at a time, ~4, ~3 and ~2. Each test names what it holds:

  * the switch is a house rule that defaults to free, round-trips, and refuses nonsense —
    the content switch's own history (a key `set_active` wrote and `active` dropped);
  * the v2 slots: no closing slot (it came back "…stretches out before you" every beat),
    the player's line on the FIRST tell (a slot each said it twice), a "doing" slot only when
    the engine decided nothing, a reply only out of fights;
  * one act, one slot: a goodbye of three tells gave three farewell sentences;
  * one call per slot, each shown what is already written — the variant that beat writing
    every slot at once (a model asked for N things answers in parallel);
  * the "still" slot copying the beat before: 12 of 16 shared a five-word run, 6 of 16
    near-verbatim; named once, then dropped;
  * the 800-character floor never fires on a planned beat (its repair is free prose);
  * an intimate beat is always free; a failed slot hands the beat to free, never a blank;
  * "That's wrong" records which narrator wrote the beat and every slot call;
  * the brief's looks line no longer reads "Korvu: …", which models took for a NAME.
"""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from gm import agent as agent_mod
from gm import planned, prompts
from rules import houserules
from rules.bestiary import instantiate
from rules.dice import Dice
from rules.engine import Engine, Outcome, Scene
from rules.sheet import load_pc

LAST_BEAT = ("The smith works the bellows without looking up. The forge breathes orange "
             "light across the scarred anvil and the racks of half-finished blades.")
SLOT_TEXT = {
    "still": "The bellows wheeze on, the anvil still waiting under its glow.",
    "fact1": "You ask the smith about the ore, and he hears you out.",
    "fact2": "He sets the tongs down on the bench.",
    "doing": "You lean on the doorframe and watch him work.",
    "keeps": "You keep watching the street.",
    "matter": "The debt you carry sits at the back of your mind.",
    "reply": {"words": "Ore comes up from the pits on the third day.",
              "manner": "without looking up"},
    "aside": "Jarek turns the blade in the coals.",
}


class FakeWorld:
    name = "Testholme"
    secret = ""
    premise: dict = {}
    entities: dict = {}
    unwritten: list = []
    chronology: list = []
    factions: list = []

    def ancestors(self, _):
        return []


class FakeReply:
    def __init__(self, text, model="stub-12b"):
        self.text, self.seconds, self.model = text, 0.4, model
        self.done_reason, self.prompt_tokens, self.reply_tokens = "stop", 0, 0

    def json(self):
        return json.loads(self.text)


@pytest.fixture
def rules_dir(tmp_path, settings):
    settings.CAMPAIGN_DIR = str(tmp_path / "campaigns")
    return tmp_path


def _scene(*, fighting=False):
    s = Scene(location_id="5bbd0c40345f")
    s.add(load_pc("fixtures/pc-kesst.json"))
    smith = instantiate("guildhand", scene=s, name="Jarek")
    smith.appearance = ("Korvu: Four-limbed and heavy-browed. Grey-streaked and unbothered "
                        "by it; a scar through one eyebrow.")
    s.add(smith)
    if fighting:
        s.initiative = [(r, 10) for r in s.actors]
        s.turn = 0
    return s, Engine(s, Dice(seed=3))


def _fake(calls, *, slot_text=None, free="", fail_slots=False):
    """`client.chat` as the tests see it: a slot reply for a slot schema, the free
    narration for a prose schema, and nothing else answered (the readers are off)."""
    texts = dict(SLOT_TEXT, **(slot_text or {}))

    def chat(messages, model, host, **kw):
        schema = kw.get("schema") or {}
        calls.append({"messages": messages, "schema": schema, "model": model})
        props = schema.get("properties") or {}
        if "text" in props or "words" in props:
            if fail_slots:
                raise RuntimeError("the model wrote nothing usable")
            key = re.findall(r'Now write slot \d+, "(\w+)"', messages[-1]["content"])[-1]
            said = texts[key]
            if isinstance(said, list):
                said = said.pop(0) if len(said) > 1 else said[0]
            body = dict(said) if isinstance(said, dict) else {"text": said}
            return FakeReply(json.dumps({**body,
                                         "suggestions": ["Ask about the pits",
                                                         "Leave the forge"]}))
        if "narration" in props:
            return FakeReply(json.dumps({"narration": free}))
        raise RuntimeError("not answered in this test")

    return chat


# --- the switch --------------------------------------------------------------------------

def test_the_switch_defaults_to_planned_round_trips_and_refuses_nonsense(rules_dir):
    """Planned is the default since 2026-10-18 (the owner, on the blind fight bench of
    2026-10-17: Free 0.59 errors a beat with 67% of fight turns wrong, Planned 0.04 and 7%).
    Free can still be chosen, and the file must read back what it wrote: the content switch
    shipped once as a key `set_active` wrote and the whitelist in `active` dropped, so it
    could be pressed and never held."""
    assert houserules.narration() == "planned"
    rules, problems = houserules.set_active({"narration": "free"})
    assert not problems and rules["narration"] == "free"
    assert houserules.narration() == "free"
    rules, problems = houserules.set_active({"narration": "poetic"})
    assert problems and "'free' or 'planned'" in problems[0]
    assert houserules.narration() == "free", "a refused change leaves the rule alone"


def test_an_inherited_free_moves_to_planned_and_a_chosen_free_stays(rules_dir):
    """Every save of any house rule writes the whole set, so a file from before 2026-10-18
    says "free" for anybody who ever saved a setting — a point-buy tier, the content
    switch — whether or not they ever touched the narrator. That "free" was the old default
    written back, and it gives way to Planned; a Free picked in Settings is kept, and so is
    a choice made after this change."""
    import json

    path = houserules._path()
    # An older file: some other rule was saved, and the old default came along with it.
    path.write_text(json.dumps({"point_buy": 25, "narration": "free"}), encoding="utf-8")
    assert houserules.narration() == "planned"
    assert houserules.active()["point_buy"] == 25, "the rule that was chosen still holds"
    # Saving another rule now writes the new default back, not the old one.
    houserules.set_active({"content": "fade"})
    assert houserules.narration() == "planned"
    # Free chosen in Settings holds, through later saves of other rules.
    houserules.set_active({"narration": "free"})
    houserules.set_active({"point_buy": 20})
    assert houserules.narration() == "free"
    # And a file that already recorded a chosen Free keeps it.
    path.write_text(json.dumps({"narration": "free", "narration_chosen": True}),
                    encoding="utf-8")
    assert houserules.narration() == "free"


def test_the_switch_is_served_and_set_through_the_house_rules_endpoint(rules_dir):
    """The Settings card posts to /api/homebrew/rules like every other switch."""
    from django.test import Client

    web = Client()
    r = web.post("/api/homebrew/rules", data=json.dumps({"narration": "planned"}),
                 content_type="application/json")
    assert r.status_code == 200 and r.json()["rules"]["narration"] == "planned"
    r = web.post("/api/homebrew/rules", data=json.dumps({"narration": "loud"}),
                 content_type="application/json")
    assert r.status_code == 400 and r.json()["rules"]["narration"] == "planned"


# --- the plan ----------------------------------------------------------------------------

def _asked(engine, words="about the ore"):
    """The player's own `say`, put to Jarek, as the engine writes it."""
    smith = next(r for r, a in engine.scene.actors.items() if not a.is_pc)
    return Outcome("i1", "say", tell=f"Kesst Vayr speaks to Jarek, to the effect that {words}",
                   effects=[{"kind": "said", "who": "pc", "to": smith, "words": words}])


def test_the_v2_slots_carry_the_players_line_on_the_first_tell_and_never_close():
    """Bench run 1 (2026-10-09, 12 beats): the player's line and the tell each had a slot
    and said the same thing twice, and a closing slot came back "…stretches out before
    you" on every beat. Now: the line rides the first tell, and there is no close."""
    s, engine = _scene()
    outcomes = [Outcome("i1", "check", tell="Kesst Vayr makes the diplomacy check by 4."),
                Outcome("i2", "attack", tell="Kesst Vayr's attack misses Jarek.")]
    slots = planned.build_plan(engine, "I ask about the ore.", outcomes,
                               last_beat=LAST_BEAT)
    keys = [x["key"] for x in slots]
    assert keys == ["fact1", "fact2", "aside"]
    assert '"I ask about the ore."' in slots[0]["say"]
    assert "I ask about the ore." not in slots[1]["say"]
    assert not any(k in ("close", "closing", "deed", "doing") for k in keys)
    talk = [x["key"] for x in planned.build_plan(engine, "I ask about the ore.",
                                                  [_asked(engine)], last_beat=LAST_BEAT)]
    assert talk == ["fact1", "reply"]


def test_the_aside_never_goes_to_somebody_another_slot_already_shows():
    """0.3.2, 2026-11-13: the harbourmaster "leans in" and a sentence later "ignores you".
    On the 2026-11 diagnosis corpus (1,462 distinct planned beats) 12 beats had the matter
    slot's go-between ("The gnome innkeeper mentions in passing…") then the aside picking
    the same innkeeper ("…ignores your presence"): the aside was free to choose anybody
    here. It now chooses only among people no other slot of the beat shows."""
    s, engine = _scene()
    smith = next(r for r, a in s.actors.items() if not a.is_pc)
    pull = {"title": "Fetch Glowvine for Peleth", "standing": "unheard",
            "approach": "go_between", "giver": {"name": "Peleth", "ref": "c99"},
            "carrier": {"name": "Jarek", "ref": smith}}
    keys = [x["key"] for x in planned.build_plan(engine, "I wait.", [], pull=pull,
                                                  last_beat=LAST_BEAT)]
    assert "matter" in keys and "aside" not in keys, keys
    # Nor the one an act of the engine's was about: the smith sold, then "ignores you".
    sold = Outcome("i1", "sell", tell="Jarek sells Kesst Vayr a hammer.", actor="pc",
                   about=(smith,))
    keys = [x["key"] for x in planned.build_plan(engine, "I buy a hammer.", [sold],
                                                  last_beat=LAST_BEAT)]
    assert "aside" not in keys, keys
    # A bystander is still offered, and only the bystander.
    other = instantiate("guildhand", scene=s, name="Orla")
    s.add(other)
    aside = [x for x in planned.build_plan(engine, "I buy a hammer.", [sold],
                                           last_beat=LAST_BEAT) if x["key"] == "aside"]
    assert aside and "Orla" in aside[0]["say"] and "Jarek" not in aside[0]["say"]


def test_a_doing_slot_only_when_the_engine_decided_nothing_and_a_reply_only_out_of_fights():
    """With no tells the player's deed gets its own slot (the bench's talk run, beat 1); in
    a fight the people answer with their turns, never with a reply slot."""
    s, engine = _scene()
    keys = [x["key"] for x in planned.build_plan(engine, "I greet the smith.", [],
                                                  last_beat=LAST_BEAT)]
    assert keys == ["still", "doing", "aside"]
    s2, fight = _scene(fighting=True)
    keys = [x["key"] for x in planned.build_plan(
        fight, "I punch him.", [Outcome("i1", "attack", tell="Kesst Vayr hits Jarek.")],
        last_beat=LAST_BEAT)]
    assert keys == ["fact1", "ground"]


def test_one_act_is_one_slot_however_many_tells_it_made():
    """Flaw (b): "I say goodbye and walk on" came as three tells — leave Jarek, leave
    Arinthal, speak to Jarek — and the slots wrote three farewell sentences. Aggregated by
    the engine's own ops (Reiter & Dale's aggregation), never by the words."""
    s, engine = _scene()
    goodbye = [Outcome("i1", "leave_talk", tell="You take your leave of Jarek."),
               Outcome("i2", "leave_talk", tell="You take your leave of Arinthal."),
               Outcome("i3", "say", tell="Kesst Vayr speaks to Jarek, to the effect that "
                                         "goodbye")]
    slots = planned.build_plan(engine, "I say goodbye and walk on.", goodbye,
                               last_beat=LAST_BEAT)
    facts = [x for x in slots if x["key"].startswith("fact")]
    assert len(facts) == 1 and len(facts[0]["tells"]) == 3
    assert "ONE moment" in facts[0]["say"]
    # The step a blow needs is the blow's: the engine derives its id ("i1-close").
    blow = planned.acts([Outcome("i1-close", "move", tell="Kesst closes 10 ft to strike."),
                         Outcome("i1", "attack", tell="Kesst hits the guard.")])
    assert len(blow) == 1
    # Somebody the world made for the act is part of it: live 2026-10-10, an introduced
    # guard and the question put to him were two slots and the question came twice.
    met = planned.acts([Outcome("i1", "introduce", tell="In the scene: the guard (c5)."),
                        Outcome("i2", "say", tell="Kesst speaks to the guard."),
                        Outcome("i3", "narrate_only", tell="The watch is elsewhere.")])
    assert [len(g) for g in met] == [2, 1]
    # Separate acts stay separate: a check and a blow are two moments.
    two = planned.acts([Outcome("a", "check", tell="x"), Outcome("b", "attack", tell="y")])
    assert len(two) == 2


def test_a_fight_declared_and_not_struck_is_not_shown_landing():
    """The first live planned fight (2026-10-10): the slot said "show the player doing
    it", the tell said "nothing has landed yet", and the model landed the punch; the truth
    pass cut it and the beat lost the declaration. Read off the engine's own
    `battle_joined` effect, the slot asks for the squaring-up and nothing after it."""
    s, engine = _scene()
    joined = Outcome("i1", "attack", tell="Battle is joined: Kesst Vayr squares off "
                     "against Jarek. Nothing has landed yet.",
                     effects=[{"kind": "battle_joined", "ref": "pc", "target": "c1"}])
    def first_act(outcomes):
        return next(x["say"] for x in planned.build_plan(engine, "I punch him.", outcomes,
                                                          last_beat=LAST_BEAT)
                    if x["key"] == "fact1")

    say = first_act([joined])
    assert "no blow lands" in say and "doing it and what came of it" not in say
    # And the player's own words stay out of it when the engine moved nobody: live
    # 2026-10-16, "I walk over to the packing trader and punch him" came back "You stride
    # toward the packing trader", the refused-move check cut the beat, and the page read
    # "You are still at the market."
    assert "I punch him." not in say and "nobody moves" in say
    struck = Outcome("i1", "attack", tell="Kesst Vayr hits Jarek.")
    say = first_act([struck])
    assert "Show the player doing what the engine decided" in say


def test_a_walk_the_engine_did_not_make_is_not_written_as_one():
    """Measured 2026-10-16 on the planned town bench: "I walk back into town" came with no
    tell at all, the "doing" slot was asked to show "exactly that", and the beat read "You
    turn away from the desert and walk back toward the gate" with the party still on the
    outskirts. The interpreter's reading says the player meant to go; the engine moved
    nobody; so the slot says they are still here, and the player's words stay out of it."""
    s, engine = _scene()
    going = {"question": False, "actions": [{"act": "go", "place": "town"}], "claims": []}
    slot = next(x for x in planned.build_plan(engine, "I walk back into town.", [],
                                              last_beat=LAST_BEAT, reading=going)
                if x["key"] == "doing")
    assert "moved nobody" in slot["say"] and "I walk back into town." not in slot["say"]
    seeking = {"question": False, "actions": [{"act": "seek", "object": "bread"}]}
    slot = next(x for x in planned.build_plan(engine, "I look for bread.", [],
                                              last_beat=LAST_BEAT, reading=seeking)
                if x["key"] == "doing")
    assert '"I look for bread."' in slot["say"], "looking for something is done in place"


def test_an_arrival_has_no_still_slot():
    """Arriving somewhere, there is no "what was going on" to keep: the engine's travel
    outcome says so by its biome effect, not by the words of its tell."""
    s, engine = _scene()
    walk = Outcome("i1", "travel", tell="You are at the forge now.",
                   effects=[{"kind": "biome", "place": "forge", "was_place": "market"}])
    keys = [x["key"] for x in planned.build_plan(engine, "I walk to the forge.", [walk],
                                                  last_beat=LAST_BEAT)]
    assert keys[0] == "fact1"


def test_the_people_are_named_with_their_people_said_as_a_people():
    """"Korvu looks up from his work": the people's name taken for the person's, in both
    narrators. PEOPLE HERE says what Korvu is."""
    s, engine = _scene()
    people = planned.present(engine)
    msgs = planned.plan_messages("BRIEF", [{"key": "doing", "say": "x", "max": 10}], people,
                                 "the forge")
    assert "Jarek (c" in msgs[1]["content"]
    assert "one of the Korvu people; Korvu is their people, not their name" in \
        msgs[1]["content"]


# --- one call at a time ------------------------------------------------------------------

def test_each_slot_is_its_own_call_shown_the_plan_and_what_is_already_written(monkeypatch):
    """The Text-Blueprint iterative variant, which beat batch realisation in the bench:
    every slot is a call of its own, each opening with the same plan bytes and shown the
    slots already written, asked for one slot alone."""
    s, engine = _scene()
    calls: list = []
    monkeypatch.setattr(planned.client, "chat", _fake(calls))
    out = planned.write(engine, brief="BRIEF", player_input="I ask about the ore.",
                        outcomes=[_asked(engine)],
                        who=("stub-12b", "http://x", "ollama", ""), last_beat=LAST_BEAT)
    assert [x["key"] for x in out.slots] == ["fact1", "reply"]
    assert len(calls) == 2
    plan_bytes = out.messages[1]["content"]
    for c in calls:
        assert c["messages"][0] == out.messages[0]
        assert c["messages"][1]["content"].startswith(plan_bytes)
    assert "WRITTEN SO FAR" not in calls[0]["messages"][1]["content"]
    assert SLOT_TEXT["fact1"] in calls[1]["messages"][1]["content"]
    assert out.suggestions == ["Ask about the pits", "Leave the forge"], \
        "the last slot carries the chips, or the page keeps last beat's"


def test_a_still_slot_that_copies_the_last_beat_is_named_once_then_dropped(monkeypatch):
    """Flaw (a), measured on the bench's two runs: 12 of 16 still slots shared a five-word
    run with the beat before, 6 of 16 near-verbatim. Detected in code, asked once more
    with the copied words named, and dropped if it copies again — it changes nothing."""
    s, engine = _scene()
    copy = "The forge breathes orange light across the scarred anvil."
    calls: list = []
    monkeypatch.setattr(planned.client, "chat", _fake(calls, slot_text={"still": copy}))
    out = planned.write(engine, brief="BRIEF", player_input="I wait.", outcomes=[],
                        who=("stub-12b", "http://x", "ollama", ""), last_beat=LAST_BEAT)
    assert planned.copied_from(copy, LAST_BEAT)
    still_calls = [c for c in calls if '"still", and only' in c["messages"][1]["content"]]
    assert len(still_calls) == 2
    assert "reuses words from the last thing you wrote" in \
        still_calls[1]["messages"][1]["content"]
    assert copy not in out.text
    assert any("dropped" in n for n in out.notes)
    # A still slot in new words is kept as written.
    assert not planned.copied_from(SLOT_TEXT["still"], LAST_BEAT)


def test_speech_in_two_pairs_of_quotes_keeps_one():
    """Live, 2026-10-10: the reply slot came back with double quotes round the tagged
    speech, and the page read "'Best? Provisions for the long haul…' "."""
    said = "She shrugs. \"'Best? Provisions for the long haul.' \" She turns away."
    assert planned._unwrap_quotes(said) == \
        "She shrugs. 'Best? Provisions for the long haul.' She turns away."
    plain = "She says 'no' and then \"yes\"."
    assert planned._unwrap_quotes(plain) == plain


# --- through narrate_turn ----------------------------------------------------------------

def _agent(engine):
    return agent_mod.GMAgent(FakeWorld(), engine)


def test_the_length_floor_never_fires_on_a_planned_beat(rules_dir, monkeypatch):
    """A planned beat runs 380-580 characters by design (the bench) and the 800-character
    scene floor's repair is a whole-beat free-prose rewrite — the very prose the switch
    turns off. So no polish on a planned beat; on a free beat as short, it fires."""
    houserules.set_active({"narration": "planned"})
    s, engine = _scene()
    calls: list = []
    polished: list = []
    monkeypatch.setattr(agent_mod.client, "chat", _fake(calls, free="Short. " * 20))
    real_polish = agent_mod.GMAgent.polish

    def spy(self, text, *a, **k):
        polished.append(k.get("min_chars"))
        return real_polish(self, text, *a, **k)

    monkeypatch.setattr(agent_mod.GMAgent, "polish", spy)
    gm = _agent(engine)
    text, repairs, attempts = gm.narrate_turn(
        [_asked(engine)], "I ask about the ore.", "BRIEF", earlier=[LAST_BEAT])
    assert gm.last_narration == "planned"
    assert len(text) < 800 and SLOT_TEXT["fact1"] in text
    assert polished == [], "no whole-beat rewrite on a planned beat"
    assert not any("too-short" in r for r in repairs)
    assert {a.kind for a in attempts} >= {"plan-slot"}
    assert not text.rstrip().endswith("?"), "beats end on the scene (owner, 2026-11-28)"
    # The control: the same short beat from the free narrator meets the floor.
    houserules.set_active({"narration": "free"})
    gm2 = _agent(engine)
    gm2.narrate_turn([], "I wait.", "BRIEF", earlier=[LAST_BEAT])
    assert polished and polished[-1] == 800


def test_an_intimate_beat_is_always_free(rules_dir, monkeypatch):
    """The planned path has no briefing, no demonstrations and no 3,000-character budget
    for an intimate scene; with Planned on, an intimate beat still goes to free."""
    houserules.set_active({"narration": "planned"})
    s, engine = _scene()
    calls: list = []
    monkeypatch.setattr(agent_mod.client, "chat", _fake(calls, free="Long. " * 160))
    monkeypatch.setattr(agent_mod.GMAgent, "_intimate_beat", lambda self: True)
    gm = _agent(engine)
    gm.narrate_turn([], "I kiss her.", "BRIEF", earlier=[LAST_BEAT])
    assert gm.last_narration == "free"
    assert not any("text" in (c["schema"].get("properties") or {}) for c in calls)


def test_a_failing_slot_hands_the_beat_to_the_free_narrator_and_says_why(rules_dir,
                                                                        monkeypatch):
    """Never an empty page: a slot call that fails gives the beat to the free narrator,
    with the reason in the repairs and the failed call in the attempts."""
    houserules.set_active({"narration": "planned"})
    s, engine = _scene()
    calls: list = []
    free = ("The smith looks up from the anvil and wipes his hands on his apron. " * 14
            + "What do you do?")
    monkeypatch.setattr(agent_mod.client, "chat", _fake(calls, free=free, fail_slots=True))
    gm = _agent(engine)
    text, repairs, attempts = gm.narrate_turn([], "I wait.", "BRIEF", earlier=[LAST_BEAT])
    assert gm.last_narration == "free"
    assert text.startswith("The smith looks up")
    assert repairs and repairs[0].startswith("planned narration failed")
    assert any(a.kind == "plan-slot" and "failed" in a.note for a in attempts)


def test_a_reply_with_narration_in_its_quotes_is_asked_again(rules_dir, monkeypatch):
    """The first live planned beat (2026-10-10): asked who keeps order, the master of the
    market answered "…but the master of the market maintains the order of these stalls",
    `narration-in-quotes` cut the whole answer, and the question went unanswered. The same
    check now judges the reply slot as it is written, and the slot is asked once more
    with the fault named."""
    houserules.set_active({"narration": "planned"})
    s, engine = _scene()
    bad = {"words": "Jarek keeps order here, and Jarek alone.", "manner": ""}
    good = {"words": "I keep order here.", "manner": "not looking up"}
    calls: list = []
    monkeypatch.setattr(agent_mod.client, "chat",
                        _fake(calls, slot_text={"reply": [bad, good]}))
    gm = _agent(engine)
    text, repairs, attempts = gm.narrate_turn(
        [_asked(engine, "who keeps order")], "I ask who keeps order.", "BRIEF",
        earlier=[LAST_BEAT])
    replies = [c for c in calls if '"reply", and only' in c["messages"][1]["content"]]
    assert len(replies) == 2
    assert "narration, not speech" in replies[1]["messages"][1]["content"]
    assert "I keep order here" in text and "Jarek alone" not in text
    assert [r["line"] for r in gm.last_said] == ["I keep order here,"], \
        "the first answer's line is not booked as said"


# --- the rough edges (2026-10-16) ----------------------------------------------------------

def test_the_still_slot_is_a_state_and_never_rides_a_body_act():
    """Rough edge 1, measured live 2026-10-10: the still slot was asked where the last
    beat's situation stood, the last beat was an action, and it restated the action —
    "your fist inches from the Korvu's face" before the move that put it there. It is
    gone from fights, arrivals and every turn whose act is a deed of the body, and where
    it stays it is asked for a state from THE SCENE NOW, nobody acting in it."""
    s, engine = _scene()
    body = [Outcome("i1", "give", tell="Kesst Vayr takes the apple from Jarek.")]
    assert "still" not in [x["key"] for x in planned.build_plan(
        engine, "I take the apple.", body, last_beat=LAST_BEAT)]
    s2, fight = _scene(fighting=True)
    assert "still" not in [x["key"] for x in planned.build_plan(
        fight, "I wait.", [], last_beat=LAST_BEAT)]
    # Nor on a talk turn: on the 2026-10-16 talk bench it gave the same sentence on 7 of
    # 9 talk beats ("The tension of the theft remains palpable").
    assert "still" not in [x["key"] for x in planned.build_plan(
        engine, "I ask about the ore.", [_asked(engine)], last_beat=LAST_BEAT)]
    still = planned.build_plan(engine, "I wait.", [], last_beat=LAST_BEAT)[0]
    assert still["key"] == "still"
    assert "A state, not an event" in still["say"] and "THE SCENE NOW" in still["say"]


def test_who_answers_is_the_engines_and_code_writes_them_in():
    """Rough edge 2, live 2026-10-15: "'I have not seen that particular face before
    today…' What do you do?" — nobody said it. The reply slot's schema has no speaker in
    it: the engine names who was spoken to (the `say` effect's `to`), the model gives the
    words and how they are said, and code writes the line with the speaker's own name and
    the speaker tag, so the line is booked to them."""
    s, engine = _scene()
    smith = next(r for r, a in s.actors.items() if not a.is_pc)
    assert planned.addressee(engine, [_asked(engine)]) == smith
    assert planned.addressee(engine, []) == "", "spoken to nobody: nobody answers"
    schema = planned.slot_schema(240, reply=True)
    assert set(schema["properties"]) == {"words", "manner"}
    # How it is said is one word from a closed set the grammar enforces: as free text, of
    # 9 manners on the 2026-10-16 benches one was a second attribution and four actions.
    assert schema["properties"]["manner"]["enum"] == list(planned.MANNERS)
    slot = {"key": "reply", "speaker": smith, "speaker_name": "Jarek"}
    line = planned.compose_reply(slot, "'I keep order here.'", "Flatly")
    assert line == f"<say who={smith} to=you>'I keep order here,'</say> Jarek says flatly."
    assert planned.compose_reply(slot, "Go.", "the Korvu official says, gravelly") == \
        f"<say who={smith} to=you>'Go,'</say> Jarek says.", "outside the set: left off"
    # Not the manner the last beat gave them: one fishmonger said "dryly" on 9 of 9 beats.
    again = next(x for x in planned.build_plan(
        engine, "I ask.", [_asked(engine)],
        last_beat="'Fish,' Jarek says dryly. What do you do?") if x["key"] == "reply")
    assert again["not_manner"] == ["dryly"]
    assert "dryly" not in planned.slot_schema(240, reply=True,
                                              not_manner=["dryly"])["properties"]["manner"]["enum"]
    assert planned.compose_reply(again, "No.", "dryly").endswith("Jarek says.")
    assert planned.compose_reply(slot, "Who's asking?", "") == \
        f"<say who={smith} to=you>'Who's asking?'</say> Jarek says."
    descriptor = {"key": "reply", "speaker": "c9", "speaker_name": "master of the market"}
    assert "</say> the master of the market says." in \
        planned.compose_reply(descriptor, "No.", "")


def test_the_market_master_answers_only_when_the_house_says_he_hears(monkeypatch):
    """The 2026-10-16 talk bench: the engine's `say` went to the market's master as the
    only person in conversation, the reply slot answered as him, and the master-approaches
    check cut his answer on 7 of 10 beats — he answers only a player who turned to him or
    has grounds. The reply slot now follows that same test (`audience.addressed`,
    `audience.grounds`): unheard, there is no answer from him to cut."""
    from rules import audience, keepers, places

    s, engine = _scene()
    smith = next(a for a in s.actors.values() if not a.is_pc)
    monkeypatch.setattr(keepers, "master_here", lambda scene: smith)
    monkeypatch.setattr(places, "has_a_master", lambda scale: True)
    monkeypatch.setattr(audience, "addressed", lambda *a, **k: False)
    monkeypatch.setattr(audience, "grounds", lambda *a, **k: [])
    keys = [x["key"] for x in planned.build_plan(engine, "I ask their name.",
                                                  [_asked(engine)], last_beat=LAST_BEAT)]
    assert "reply" not in keys and "aside" in keys
    monkeypatch.setattr(audience, "addressed", lambda *a, **k: True)
    keys = [x["key"] for x in planned.build_plan(engine, "I ask the master his name.",
                                                  [_asked(engine)], last_beat=LAST_BEAT)]
    assert "reply" in keys


def test_a_persons_own_name_is_not_the_briefs_wording():
    """Measured 2026-10-16 on the benches: the market's master goes by "the master of the
    market", the brief's scaffold holds "is the master of the market", and the brief-wording
    repair rewrote every sentence naming him — "the merchant" (he sells nothing), or "You
    walk the rows, checking the weight of the starweave": 11 of 40 town and talk beats."""
    from gm.checks import brief_verbatim

    line = "The master of the market walks the rows, checking the weight of the bolts."
    assert brief_verbatim.flagged(line, ["the master of the market"]) == []
    s, engine = _scene()
    smith = next(a for a in s.actors.values() if not a.is_pc)
    smith.name = "the master of the market"
    assert "the master of the market" in brief_verbatim._names(s)


def test_the_matter_slot_is_given_the_engines_fact_and_never_the_instruction(rules_dir,
                                                                             monkeypatch):
    """Rough edge 3, live 2026-10-10: the matter slot was handed the pull's whole
    rendering, whose head is an instruction to the free narrator ("STILL OPEN, NEAREST TO
    HAND … never to resolve for the player"), and wrote "…fueled by the fact that and few
    guards can restrain…". It is given the matter's title and fact, nothing else."""
    houserules.set_active({"narration": "planned"})
    s, engine = _scene()
    calls: list = []
    monkeypatch.setattr(agent_mod.client, "chat", _fake(calls))
    pull = {"title": "The bounty", "fact": "the wanted one is still in the market",
            "text": "STILL OPEN, NEAREST TO HAND (one matter the engine keeps — a fact to "
                    "let show where it fits, never to resolve for the player): The bounty."}
    _agent(engine).narrate_turn([], "I wait.", "BRIEF", earlier=[LAST_BEAT], pull=pull)
    plan = calls[0]["messages"][1]["content"]
    assert "The bounty — the wanted one is still in the market" in plan
    assert "STILL OPEN" not in plan and "never to resolve" not in plan


def test_a_slot_the_page_checks_find_broken_is_asked_once_then_dropped(monkeypatch):
    """Rough edge 3's backstop: the house's own page checks (`ends_unfinished`, the schema
    bleed) run on each slot as it is written. A broken slot is asked once more with the
    fault named; one outside the acts that is still broken is dropped, never shipped."""
    s, engine = _scene()
    broken = "The tension between the winged and the flightless, fueled by the fact that and"
    calls: list = []
    monkeypatch.setattr(planned.client, "chat",
                        _fake(calls, slot_text={"matter": [broken, broken]}))
    out = planned.write(engine, brief="BRIEF", player_input="I wait.",
                        outcomes=[], pull="The bounty",
                        who=("stub-12b", "http://x", "ollama", ""), last_beat=LAST_BEAT)
    matter = [c for c in calls if '"matter", and only' in c["messages"][1]["content"]]
    assert len(matter) == 2
    assert "stops before it is finished" in matter[1]["messages"][1]["content"]
    assert broken not in out.text and any('"matter" slot' in n for n in out.notes)
    assert planned.page_fault("He nods.") == ""


def test_the_beat_is_held_to_a_budget_by_priority_never_mid_sentence():
    """Rough edge 4, live 2026-10-10: the gate beat ran to 900 characters across six
    slots. The beat has a budget (850 since the richer-prose bench of 2026-11-21, or the
    free narrator's own fight ceiling in a fight); the acts and the answer are written, then the state, the matter and an aside
    as they fit, and a slot that does not fit goes whole — no sentence is cut mid-way."""
    s, engine = _scene()
    assert planned.budget_for(engine) == planned.BEAT_BUDGET == 850
    s2, fight = _scene(fighting=True)
    from gm import narration

    assert planned.budget_for(fight) == narration.MAX_COMBAT_CHARS
    many = [Outcome(f"i{n}", op, tell=f"tell {n}")
            for n, op in enumerate(("check", "attack", "give"), 1)]
    slots = planned.build_plan(engine, "I do three things.", many, pull="The bounty",
                               last_beat=LAST_BEAT)
    kept, dropped = planned.allocate(slots, 650)
    assert [x["key"] for x in kept] == ["fact1", "fact2", "fact3"]
    assert set(dropped) == {"matter", "aside"}
    assert sum(x["max"] for x in kept) <= 660
    idle, dropped = planned.allocate(planned.build_plan(engine, "I wait.", [],
                                                        pull="The bounty",
                                                        last_beat=LAST_BEAT), 650)
    assert [x["key"] for x in idle] == ["still", "doing", "matter"] and dropped == ["aside"], \
        "the state and the matter before an aside when not all of them fit"
    long = "One sentence that runs on for a while. " * 6 + "The end."
    fitted = planned._fit(long, 120)
    assert len(fitted) <= 120 and fitted.endswith(".") and fitted in long
    assert planned._fit("A single sentence far longer than its share of the beat is.", 20) \
        == "A single sentence far longer than its share of the beat is."


def test_a_remake_of_a_planned_beat_asks_again_only_the_slot_the_player_marked(monkeypatch):
    """Rough edge 5, live 2026-10-15: "That's wrong" on a three-sentence planned miss went
    through the whole-beat repair call and came back as four sentences of free prose. A
    planned beat is remade the planned way: the slot that wrote the picked sentence is
    asked again — its own kept call, the player's note as the complaint — and every
    other slot's sentence stays on the page exactly as it was."""
    first = "The Korvu stands by the anvil, tongs in hand."
    second = "You ask the smith about the ore, and he hears you out."
    entry = {"narration": "planned", "slots": [
        {"key": "still", "wrote": first, "max": 140,
         "messages": [{"role": "system", "content": "PLAN"},
                      {"role": "user", "content": 'Now write slot 1, "still", and only'}],
         "reply": json.dumps({"text": first})},
        {"key": "fact1", "wrote": second, "max": 220,
         "messages": [{"role": "system", "content": "PLAN"},
                      {"role": "user", "content": 'Now write slot 2, "fact1", and only'}],
         "reply": json.dumps({"text": second})}]}
    page = f"{first} {second} What do you do?"
    calls: list = []
    monkeypatch.setattr(planned.client, "chat",
                        _fake(calls, slot_text={"fact1": "You ask about the ore."}))
    text, made, _secs, now = planned.remake(page, entry, [second], "He never heard me.",
                                            ("stub-12b", "http://x", "ollama", ""))
    assert text == f"{first} You ask about the ore. What do you do?"
    assert [c["key"] for c in made] == ["fact1"] and len(calls) == 1
    assert "He never heard me." in calls[0]["messages"][-1]["content"]
    assert now == {"still": first, "fact1": "You ask about the ore."}
    calls.clear()
    text, made, _secs, _now = planned.remake(page, entry, [], "",
                                             ("stub-12b", "http://x", "ollama", ""))
    assert [c["key"] for c in made] == ["still", "fact1"], "nothing picked: every slot"
    # Live 2026-10-16: a refused-move cut had left the page as backstop text only ("You
    # are still at the market. What do you do?"), the remade slot was appended after the
    # question, and the page asked "What do you do?" twice. With no slot's text left on
    # the page, the remake is the slots again.
    text, made, _secs, _now = planned.remake("You are still at the market. What do you do?",
                                             entry, [], "",
                                             ("stub-12b", "http://x", "ollama", ""))
    assert text.count("What do you do?") == 0 and text.endswith("You ask about the ore.")


def test_the_corrections_log_keeps_a_planned_remakes_slot_calls(rules_dir, monkeypatch):
    """The That's-wrong record of a planned remake carries the slot calls it made as its
    `repair_messages`, and the exporter turns them into the planned repair set — each
    call its own prompt — never into the free repair call's set."""
    from play import corrections
    from tools.corrections_to_pairs import convert

    beat = "You ask the smith about the ore, and he hears you out. What do you do?"
    c = SimpleNamespace(id="plan-remake", turn_log=[], ended=False, history=[],
                        scene=SimpleNamespace(awaiting=None, conversation_log=[]),
                        transcript=[{"who": "player", "text": "I ask about the ore."},
                                    {"who": "gm", "kind": "setup", "text": beat}],
                        save=lambda: None)
    slots = [{"key": "fact1", "wrote": "You ask the smith about the ore, and he hears you out.",
              "max": 220, "reply": "{}",
              "messages": [{"role": "user", "content": 'Now write slot 1, "fact1", and only'}]}]
    agent = SimpleNamespace(last_narration="planned", last_prose_slots=slots,
                            last_prose_messages=[{"role": "system", "content": "PLAN"}],
                            last_prose_model="stub-12b", last_prose_draft=beat,
                            prose_model="stub-12b", _intimate_beat=lambda: False)
    corrections.remember_input(c, 1, agent=agent, player_input="I ask about the ore.",
                               brief="BRIEF", facts=[])
    s, engine = _scene()
    real = _agent(engine)
    monkeypatch.setattr(agent_mod.client, "chat",
                        _fake([], slot_text={"fact1": "You ask about the ore."}))
    monkeypatch.setattr(corrections, "_apply", lambda c, i, v: None)
    rec = corrections.remake(c, 1, [slots[0]["wrote"]], "he never heard me", agent=real)
    v = rec["versions"][-1]
    assert v["by"] == "remake" and v.get("narration") == "planned"
    assert v["text"].startswith("You ask about the ore.")
    assert [x["key"] for x in v["repair_messages"]] == ["fact1"]
    v["verdict"] = "wrong"
    sets = convert([rec])
    assert sets["repair.kto.jsonl"] == []
    assert sets["repair.planned.kto.jsonl"][0]["meta"]["slot"] == "fact1"


# --- planned fights, richer from the engine (2026-10-16) ---------------------------------

def _hit(engine, severity="solid", left="hurt", *, crit=False, nonlethal=False):
    smith = next(r for r, a in engine.scene.actors.items() if not a.is_pc)
    return Outcome("i1", "attack", verdict="hit", tell="Kesst Vayr hits Jarek.",
                   blows=[{"result": "hit", "ref": smith, "weapon": "rapier",
                           "type": "piercing", "nonlethal": nonlethal, "critical": crit,
                           "severity": severity, "left": left}])


def _miss(how):
    return Outcome("i1", "attack", verdict="miss", tell="Kesst Vayr's attack misses Jarek.",
                   blows=[{"result": "miss", "how": how}])


def test_the_engine_bands_a_blow_against_the_one_struck():
    """tbaMUD's `dam_message` chose its nine messages by ABSOLUTE damage (`dam <= 2` … `> 23`),
    so a blow read the same against a rat and a dragon. The engine bands it against the
    target's own maximum, the one struck by its own state, and a miss by how far short it
    fell (Dungeon Crawl Stone Soup's `evasion_margin_adverb` scales a miss by its margin)."""
    from rules import engine as eng

    assert eng.blow_severity(5, 60) == "glancing" and eng.blow_severity(5, 8) == "brutal"
    assert [eng.blow_severity(n, 20) for n in (1, 3, 7, 12)] == \
        ["glancing", "solid", "heavy", "brutal"]
    assert eng.miss_how(1, False) == "close" and eng.miss_how(9, False) == "wide"
    assert eng.miss_how(4, True) == "cover" and eng.miss_how(4, False) == "plain"
    s, engine = _scene(fighting=True)
    smith = next(a for a in s.actors.values() if not a.is_pc)
    smith.hp_max, smith.hp = 20, 5
    assert eng.left_after(smith) == "badly hurt"
    smith.hp, smith.nonlethal = 10, 6
    assert eng.left_after(smith) == "reeling"


def test_the_ground_clause_is_said_one_fight_beat_in_three_by_aspect():
    """Measured on the 2026-10-16 fight bench: asked every beat for "the floor, the light,
    what already stands about", the ground clause came back as the same tables, benches and
    hearth on every fight beat. It is now asked for one aspect a beat, walked
    least-recently-used — and on the rerun still named the tavern's one UNDERFOOT phrase on
    4 of 5 beats, since the slot may not invent past it. So it is said on one beat in three."""
    s, engine = _scene(fighting=True)
    s.said = {}
    asks = []
    for _ in range(9):
        slots = planned.build_plan(engine, "I stab him.", [_hit(engine)], last_beat=LAST_BEAT)
        ground = [x["say"] for x in slots if x["key"] == "ground"]
        asks.append(ground[0] if ground else None)
    assert asks.count(None) == 6
    assert len({a for a in asks if a}) == 3
    assert all(asks[i] is None or asks[i - 1] is None for i in range(1, 9))


def test_each_creature_blow_is_asked_to_begin_somewhere_new():
    """Measured on the 2026-10-16 fight rerun: 17 of 21 creature beats opened "The figure
    behind the bar lunges forward, swinging a heavy sap" — the ask was walked in its own
    order every time. A creature's blow passage is now told where to begin, least recently
    used. The player's act slot is not: asked to begin on the weapon, the live check's
    killing blow "The rapier lunges forward … strikes deep into the cutpurse" was cut whole
    by the dead-men-walking backstop, which spares a sentence the player leads."""
    from gm import narration, prompts

    s, engine = _scene(fighting=True)
    s.said = {}
    starts = [planned.blow_opening(s.said) for _ in range(len(planned._OPENING))]
    assert len(set(starts)) == len(planned._OPENING)
    opening = planned.blow_opening(s.said)
    msgs = prompts.call_two_messages("", ["Jarek hits you."], [], "", acting="Jarek",
                                     pc_name="Kesst Vayr", blows=["HIT — weapon: sap"],
                                     blow_start=opening)
    assert opening in msgs[-1]["content"]
    # Measured on the live check: "…, not on the attacker's name" came back without the
    # attacker named at all, and the wrong-actor backstop rewrote the beat.
    assert "name the attacker in the passage" in opening
    say = planned.build_plan(engine, "I stab him.", [_hit(engine)],
                             last_beat=LAST_BEAT)[0]["say"]
    assert "Begin on" not in say
    # The measured sentence and its player-led twin, against the backstop itself.
    led_by_weapon = ("The rapier lunges forward, delivering a brutal piercing blow that "
                     "strikes deep into the cutpurse.")
    led_by_you = "You lunge forward, and your rapier strikes deep into the cutpurse."
    assert narration.cut_dead_men_walking(led_by_weapon, ["the cutpurse"])[1]
    assert not narration.cut_dead_men_walking(led_by_you, ["the cutpurse"])[1]


def test_a_blow_that_drops_them_is_banded_down_before_the_state_lands():
    """Measured on the planned fight bench, 2026-10-16: a sap that knocked the player out
    was banded "barely upright" — the blow is banded as it falls, and the unconscious tag
    lands after it. The band reads the numbers too (CRB: non-lethal damage past current hit
    points is unconscious; at or below 0 is disabled or dying; dead at -Con)."""
    from rules import engine as eng

    s, engine = _scene(fighting=True)
    smith = next(a for a in s.actors.values() if not a.is_pc)
    smith.hp_max, smith.hp, smith.nonlethal = 10, 6, 7
    assert eng.left_after(smith) == "down"
    smith.nonlethal = 6
    assert eng.left_after(smith) == "staggering"
    smith.nonlethal, smith.hp = 0, -50
    assert eng.left_after(smith) == "dead"


def test_a_blow_that_leaves_them_on_nothing_says_disabled_as_the_condition_line_does():
    """Playtest 2026-11-20 #24, shadow-0073: the blow said "the ghoran after it: down" beside
    the condition line "disabled: still standing". The band read its own ladder (`hp <= 0`
    is down) while `Actor.apply_hp_state` wrote `disabled` at exactly 0 (CRB, Disabled (0
    Hit Points): staggered, one move or standard action a turn — not down)."""
    from rules import engine as eng

    s, engine = _scene(fighting=True)
    smith = next(a for a in s.actors.values() if not a.is_pc)
    smith.hp_max, smith.hp = 10, 0
    left = eng.left_after(smith)
    assert left == "disabled"
    smith.apply_hp_state()
    assert smith.has_condition("disabled") and not smith.is_down
    hit = Outcome(intent_id="i1", op="attack", actor="pc",
                  blows=[{"result": "hit", "ref": smith.ref, "weapon": "unarmed strike",
                          "type": "bludgeoning", "severity": "brutal", "left": left}])
    line = planned.blow_facts([hit], engine)[0]
    assert "after it: disabled: still standing" in line and "after it: down" not in line
    smith.hp = -1
    assert eng.left_after(smith) == "down"


def test_a_body_destroyed_at_zero_is_banded_dead_at_zero():
    """The same second ladder read dead at -Con alone: an undead or a troop at 0 is
    destroyed (`Actor.death_floor` 0), and was banded "down"."""
    from rules import engine as eng
    from rules.bestiary import instantiate

    s, _ = _scene(fighting=True)
    bones = instantiate("skeleton", scene=s)
    s.add(bones)
    assert bones.death_floor() == 0
    bones.hp = 0
    assert eng.left_after(bones) == "dead"


def test_a_miss_names_the_weapon_and_the_wind_up_does_not_reach_the_page(rules_dir):
    """Measured on the planned fight bench, 2026-10-16: the creature's plan call wound up by
    drawing a weapon it did not have on 6 of 7 of its turns ("pulls a heavy crossbow" — it
    swung a sap), and the consequence call, told only "it misses" and shown the wind-up,
    wrote "the heavy bolt whistles past". A miss now names its weapon, and a turn that
    struck or missed is told from its blows alone — on BOTH narrators since the 2026-10-16
    report (fix/fight-beats-true): under Free the wind-up drew the same crossbow on 4 of 6
    turns and split one attack into two beats, which the player read as the creature
    taking several turns."""
    from play import views
    from rules.engine import Resolution

    s, engine = _scene(fighting=True)
    miss = Outcome("i1", "attack", verdict="miss", tell="Jarek's attack misses you.",
                   blows=[{"result": "miss", "how": "wide", "weapon": "sap"}])
    assert "weapon: sap" in planned.blow_facts([miss], engine, said={})[0]
    houserules.set_active({"narration": "planned"})
    assert views._told_by_its_blows(Resolution(outcomes=[miss]))
    assert not views._told_by_its_blows(Resolution(outcomes=[Outcome("i1", "say",
                                                                     tell="Jarek speaks.")]))
    houserules.set_active({"narration": "free"})
    assert views._told_by_its_blows(Resolution(outcomes=[miss]))


def test_a_real_swing_carries_its_blow_on_the_outcome():
    """End to end through the engine's own attack: the swing's bands ride on
    `Outcome.blows`, the tell's structured twin, in words — and the record carries no
    number, so nothing read off it can put one on the page."""
    from rules.intents import parse

    s, engine = _scene(fighting=True)
    smith = next(r for r, a in s.actors.items() if not a.is_pc)
    res = engine.run([parse({"op": "attack", "actor": "pc", "target": smith,
                             "because": "a test swing"})])
    outcomes = list(res.outcomes)
    for face in (15, 4, 3, 2, 2, 2):
        if not res.awaiting:
            break
        res = engine.resume(face)
        outcomes += list(res.outcomes)
    blows = [b for o in outcomes for b in getattr(o, "blows", []) or []]
    assert blows, [o.tell for o in outcomes]
    for b in blows:
        assert b["result"] in ("hit", "miss")
        assert not any(isinstance(v, (int, float)) and not isinstance(v, bool)
                       for v in b.values())


def test_a_blow_is_told_from_the_engines_facts_and_never_a_number():
    """Measured 2026-10-16 on the fight benches: planned fight beats were accurate (5
    errors in 21) and one sentence, 120-190 characters, because the slot had a tell and
    "show it". The slot is now handed THE BLOW: the weapon and its wound, the engine's
    severity, a confirmed critical, how the one struck is left — and no digit."""
    s, engine = _scene(fighting=True)
    facts = planned.blow_facts([_hit(engine, "brutal", "badly hurt", crit=True)], engine,
                               said={})
    assert len(facts) == 1 and facts[0].startswith("HIT")
    assert "rapier (piercing)" in facts[0] and "critical" in facts[0]
    assert facts[0].split("; ")[1] in planned._SEVERITY["brutal"]
    assert any(c in facts[0] for c in planned._LEFT["badly hurt"])
    assert not any(ch.isdigit() for ch in facts[0])
    bruise = planned.blow_facts([_hit(engine, nonlethal=True, left="shaken")], engine,
                                said={})[0]
    assert any(n in bruise for n in planned._NONLETHAL)
    for how in planned._MISS:
        text = planned.blow_facts([_miss(how)], engine, said={})[0]
        assert text.startswith("MISS") and any(p in text for p in planned._MISS[how])


def test_the_same_tier_is_not_worded_the_same_twice_running():
    """The "dryly" lesson (the 2026-10-16 talk bench: one fishmonger said "dryly" on 9 of 9
    beats): a model shown the same phrase writes it. Each band has three wordings, walked
    least-recently-used on the scene's own memory of what was said."""
    s, engine = _scene(fighting=True)
    said: dict = {}
    seen = [planned.blow_facts([_hit(engine, "heavy")], engine, said=said)[0].split("; ")[1]
            for _ in range(3)]
    assert len(set(seen)) == 3


def test_a_fight_beat_gets_the_blow_a_ground_clause_and_the_fight_budget():
    """The act slot is handed THE BLOW and asked for two or three sentences of it; the
    fight gets one clause of its ground from the brief's own place words; the budget is the
    free narrator's fight ceiling; and the still slot stays out of fights."""
    s, engine = _scene(fighting=True)
    slots = planned.build_plan(engine, "I stab him.", [_hit(engine)], last_beat=LAST_BEAT)
    assert [x["key"] for x in slots] == ["fact1", "ground"]
    assert "THE BLOW (engine facts" in slots[0]["say"]
    assert "two or three sentences" in slots[0]["say"]
    assert slots[0]["want"] == planned.BLOW_WANT
    kept, dropped = planned.allocate(slots, planned.budget_for(engine))
    assert [x["key"] for x in kept] == ["fact1", "ground"] and not dropped
    from gm import narration

    assert planned.budget_for(engine) == narration.MAX_COMBAT_CHARS


def test_the_enemys_blow_gets_the_same_facts_with_the_planned_narrator(rules_dir,
                                                                       monkeypatch):
    """A creature's turn is written by the consequence call, which the planned slots never
    reach; with Planned on it is handed the same blow facts, the player as "you". Free
    keeps its call as it was."""
    from gm import prompts as p

    msgs = p.call_two_messages("", ["Jarek hits Kesst Vayr."], [], "Jarek acts",
                               acting="Jarek", pc_name="Kesst Vayr",
                               blows=["HIT — weapon: sap; Kesst Vayr after it: shaken"])
    assert "THE BLOW (engine facts" in msgs[-1]["content"]
    assert "you after it: shaken" in msgs[-1]["content"]
    s, engine = _scene(fighting=True)
    seen: list = []
    monkeypatch.setattr(agent_mod.client, "chat",
                        lambda m, *a, **k: seen.append(m) or FakeReply("Jarek swings."))
    gm = _agent(engine)
    houserules.set_active({"narration": "planned"})
    gm.narrate_outcome("", [_hit(engine)], "Jarek acts", rewrite=False,
                       acting="Jarek")
    assert "THE BLOW (engine facts" in seen[-1][-1]["content"]
    houserules.set_active({"narration": "free"})
    gm.narrate_outcome("", [_hit(engine)], "Jarek acts", rewrite=False,
                       acting="Jarek")
    assert "THE BLOW" not in seen[-1][-1]["content"]


# --- That's wrong ------------------------------------------------------------------------

def test_thats_wrong_records_which_narrator_wrote_the_beat_and_every_slot_call(rules_dir):
    """Training data and comparisons must know which narrator wrote a beat. A planned
    beat's input is the plan and every slot call as it was sent; the record says
    "planned", and the exporter keeps those episodes out of the free narrator's sets."""
    from play import corrections
    from tools.corrections_to_pairs import convert

    beat = "You ask the smith about the ore. What do you do?"
    c = SimpleNamespace(id="plan-test", turn_log=[], ended=False,
                        scene=SimpleNamespace(awaiting=None),
                        transcript=[{"who": "player", "text": "I ask about the ore."},
                                    {"who": "gm", "kind": "setup", "text": beat}])
    slot_calls = [{"key": "fact1", "messages": [{"role": "user", "content": "slot 1"}],
                   "reply": '{"text": "You ask."}', "note": ""}]
    agent = SimpleNamespace(last_narration="planned", last_prose_slots=slot_calls,
                            last_prose_messages=[{"role": "system", "content": "PLAN"}],
                            last_prose_model="stub-12b", last_prose_draft=beat,
                            prose_model="stub-12b", _intimate_beat=lambda: False)
    corrections.remember_input(c, 1, agent=agent, player_input="I ask about the ore.",
                               brief="BRIEF", facts=["Kesst asks."])
    assert not c.turn_log, c.turn_log
    rec = corrections.mark(c, 1, [], "he never said that")
    assert rec["narration"] == "planned"
    assert rec["input"]["narration"] == "planned"
    assert rec["input"]["slots"] == slot_calls
    assert rec["input"]["messages"] == [{"role": "system", "content": "PLAN"}]
    sets = convert([rec])
    assert sets["examples.kto.jsonl"] == []
    assert sets["examples.planned.kto.jsonl"][0]["meta"]["narration"] == "planned"


# --- the looks line ----------------------------------------------------------------------

def test_the_looks_line_says_what_a_people_is_not_a_name():
    """Seen in BOTH narrators on 2026-10-09: the brief's "Looks (fact — …): Korvu:
    Grey-streaked…" was read as the person's name ("Korvu looks up from his work"), on
    beats where they had one. Said at the source as what it is."""
    from gm.brief import faces as brief_faces
    from rules import faces

    assert faces.for_a_model("Korvu: Grey-streaked and unbothered by it.") == \
        "one of the Korvu people: Grey-streaked and unbothered by it."
    assert faces.for_a_model("favors plain dress") == "favors plain dress"
    s, engine = _scene()
    smith = next(a for a in s.actors.values() if not a.is_pc)
    smith.described = True
    smith.described_as = ["A heavy-browed smith."]
    text, _ = brief_faces.section(SimpleNamespace(scene=s))
    assert "one of the Korvu people: Four-limbed" in text
    assert "| Korvu:" not in text


def test_the_scene_briefs_looks_line_reads_one_of_the_people():
    """The same, through the whole brief the narrator reads."""
    from gm import prompts as p
    from play import campaign as cm

    world = cm.load_cached(cm._resolve_world_source("fixtures/aurvantis-campaign.json"))
    s = Scene(location_id=world.by_name("Vormoor", kind="CITY").id)
    s.add(load_pc("fixtures/pc-kesst.json"))
    smith = instantiate("guildhand", scene=s, name="Jarek")
    smith.appearance = "Korvu: Four-limbed and heavy-browed. Grey-streaked."
    s.add(smith)
    brief = p.scene_brief(world, s, None, [])
    assert "keeps to it): one of the Korvu people:" in brief
    assert "keeps to it): Korvu:" not in brief


@pytest.mark.parametrize("raw", ['{"text": "The smith', '["The smith nods."]'])
def test_a_malformed_slot_reply_is_kept_and_logged(monkeypatch, caplog, raw):
    """Ponytail audit 2026-11-07 (smaller finding): a slot reply that would not parse was
    logged with `raw: ""` (`call_slot` raised before the caller held the reply), and one
    that parsed to a list died in `realise` on `.get`, logged nowhere."""
    import logging

    from gm import client

    s, engine = _scene()
    monkeypatch.setattr(planned.client, "chat",
                        lambda *a, **k: client.Reply(raw, 0.1, "stub-12b"))
    caplog.set_level(logging.WARNING, logger="pathfindergm")
    with pytest.raises(planned.PlanFailed) as exc:
        planned.write(engine, brief="BRIEF", player_input="I ask about the ore.",
                      outcomes=[_asked(engine)],
                      who=("stub-12b", "http://x", "ollama", ""), last_beat=LAST_BEAT)
    calls = getattr(exc.value, "calls", None) or []
    assert calls and calls[0]["raw"] == raw, calls
    assert "malformed reply" in caplog.text and "The smith" in caplog.text
