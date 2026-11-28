"""Doing what the player said: the 2026-11-27 playtest (Purple Stapler, 0.6.0, Vormoor).

Lanes 1 and 2 of report-1127/FULL-PLAN.md, classes A, B, D, E and L of its PLAN.md:

* A — places she named were not found: "the tavern" in a village with an inn and no
  tavern (P22, P28, P30), "the guild hall" for the guildhall (P63), "the stalls" for the
  market (P57). Owner ruling 2026-11-28, card 1: a missing place is ASKED about first —
  "Vormoor has no tavern. Go to the inn instead?" — and her answer is acted on.
* B — "continue past the Orc and walk toward the tavern" (P28) left her in the
  conversation, unmoved.
* D — "search for a stall that sells food" (P59) had its forage overruled by the reading
  and put back by `inject_forage`, then refused on her page.
* E — "go outside to search the stalls for breakfast" (P57) was a Perception search of the
  well.
* L — "Ask about the pay." (P73) became a haggle she failed by one.

No model is called: readings are the reader's, handed in through `interpret.remember`.
"""
from __future__ import annotations

import json

import pytest
from django.test import Client, override_settings

from gm import acts_to_ops, interpret, judgement
from rules import places as places_mod
from rules.dice import Dice
from rules.engine import Engine, Scene
from rules.sheet import load_pc
from world.loader import load_cached

WORLD = load_cached("fixtures/aurvantis-campaign.json")
VORMOOR = WORLD.by_name("Vormoor", kind="CITY").id
MARKET = f"{VORMOOR}~urban:the-market"


def _vormoor(at: str = MARKET):
    s = Scene(location_id=VORMOOR)
    s.add(load_pc("fixtures/pc-kesst.json"))
    e = Engine(s, Dice(seed=3), world=WORLD)
    e.place_party(at)
    return s, e


# --- A: place words -------------------------------------------------------------------------

def test_the_guild_hall_and_the_stalls_are_the_places_vormoor_has():
    """P63: "go to the guild hall" found nowhere (the place is "the guildhall") and the
    turn stood still; P57: "the stalls" found nowhere and Perception searched the well."""
    s, e = _vormoor()
    places = e.places()
    assert places_mod.find(places, "the guild hall").name == "the guildhall"
    assert places_mod.find(places, "the Guild-Hall").name == "the guildhall"
    assert places_mod.find(places, "the stalls").name == "the market"
    assert places_mod.find(places, "the marketplace").name == "the market"


def test_the_bar_and_the_shop_are_never_walked_to_a_kind_by_find():
    """"Sit at the bar" in an inn is its counter (`fixtures.held_to_words`): `find` must not
    walk "the bar" to a tavern on its own, nor "the shop" to the workshops."""
    s, e = _vormoor()
    assert places_mod.find(e.places(), "the bar") is None
    assert places_mod.find(e.places(), "the shop") is None


def test_a_tavern_in_a_village_with_an_inn_is_offered_the_inn():
    """Vormoor is drawn with an inn and no tavern; "the tavern", "a pub" and "the bar" are
    each the inn, offered."""
    s, e = _vormoor()
    for said in ("the tavern", "a pub", "the bar", "the local tavern"):
        got = places_mod.stands_in(e.places(), said, near=s.at)
        assert got is not None and got[0] == "tavern" and got[1].name == "the inn", said
    assert places_mod.stands_in(e.places(), "the inn", near=s.at) is None
    assert places_mod.stands_in(e.places(), "the quarters", near=s.at) is None


READ_TAVERN = {"question": False, "claims": [], "actions": [
    {"act": "go", "place": "the tavern", "span": "go to the tavern"},
    {"act": "buy", "object": "an ale", "span": "order an ale"}]}


def test_the_walk_to_a_missing_tavern_is_held_and_asked():
    """P28/P30: the walk was nowhere, and the plan walked her to the market or nowhere.
    Now the row carries the offer and its question, and nothing is built."""
    s, e = _vormoor()
    frame = json.loads(json.dumps(READ_TAVERN))
    rows = acts_to_ops.table(frame, s, places=e.places())
    asked = acts_to_ops.offered(rows)
    assert asked["question"] == "Vormoor has no tavern. Go to the inn instead?"
    assert asked["place"] == "the inn" and asked["asked"] == "the tavern"
    assert not rows[0].intents and not rows[0].ops


def test_standing_in_the_inn_the_tavern_is_here_and_nothing_is_asked():
    """Asking "go to the tavern" from inside the inn asks nothing: the inn is where she
    stands, and the rest of the line is done here."""
    s, e = _vormoor(f"{VORMOOR}~urban:the-inn")
    rows = acts_to_ops.table(json.loads(json.dumps(READ_TAVERN)), s, places=e.places())
    assert acts_to_ops.offered(rows) == {} and rows[0].nowhere == ""


def test_plan_turn_holds_the_line_and_asks_without_a_model(monkeypatch):
    """Through the real `plan_turn`: the line is held before any model call, the question
    is the plan's, and the scene remembers what was asked."""
    from gm import agent as agent_mod
    from gm.agent import GMAgent

    s, e = _vormoor()
    said = "I go to the tavern and order an ale."
    interpret.remember(said, json.loads(json.dumps(READ_TAVERN)))

    def no_model(*a, **k):
        raise AssertionError("no model is asked on a held turn")

    monkeypatch.setattr(agent_mod.client, "chat", no_model)
    plan = GMAgent(WORLD, e).plan_turn(said, history=[])
    assert plan.asked == "Vormoor has no tavern. Go to the inn instead?"
    assert [i.op for i in plan.intents] == ["narrate_only"]
    assert s.offered == {"asked": "the tavern", "place": "the inn", "sentence": said}


def test_the_taken_offer_runs_the_held_line_at_the_inn():
    assert interpret.offer_taken({"asked": "the tavern", "place": "the inn",
                                  "sentence": "I go to The Tavern and order an ale."}) \
        == "I go to the inn and order an ale."
    # The reader's words not in the line as written: the walk alone.
    assert interpret.offer_taken({"asked": "the tavern", "place": "the inn",
                                  "sentence": "I head for a drink."}) == "I go to the inn."


@pytest.fixture
def in_vormoor(tmp_path):
    with override_settings(CAMPAIGN_DIR=str(tmp_path / "campaigns")):
        from play import campaign as cm
        from play import concurrency

        cm._LIVE.clear()
        concurrency.reset_for_tests()
        c = cm.begin_with(load_pc("fixtures/pc-kesst.json"),
                          world_source="fixtures/aurvantis-campaign.json")
        c.scene.location_id = VORMOOR
        c.scene.clock_minutes = 10 * 60
        if c.scene.in_encounter:
            c.scene.end_encounter()
        c.engine().place_party(MARKET)
        c.save()
        yield cm
        cm._LIVE.clear()


def _say(text):
    return Client().post("/api/say", data=json.dumps({"text": text}),
                         content_type="application/json")


def test_the_question_is_her_story_and_yes_runs_the_line(in_vormoor, monkeypatch):
    """The page, end to end: the question is the GM's line, nothing moves; "Yes" then runs
    the held line with the inn put in, and the offer is gone."""
    from gm import client as gm_client
    from gm.agent import TurnPlan
    from play import views

    said = "I go to the tavern and order an ale."
    interpret.remember(said, json.loads(json.dumps(READ_TAVERN)))
    monkeypatch.setattr(gm_client, "chat", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("no model on the held turn")))
    r = _say(said)
    assert r.status_code == 200, r.content
    c = in_vormoor.current()
    assert c.transcript[-1]["who"] == "gm"
    assert c.transcript[-1]["text"] == "Vormoor has no tavern. Go to the inn instead?"
    assert c.scene.at == MARKET and c.scene.offered["place"] == "the inn"
    assert c.suggestions[0] == "Yes, I go to the inn."

    ran = {}

    def plan(agent, text, *a, **kw):
        ran["text"] = text
        agent.last_said = []
        return TurnPlan(narration="", intents=agent.engine.validate(
            [{"op": "narrate_only", "because": "t"}]))

    monkeypatch.setattr(views, "_offer_reply", lambda text, q: "takes it")
    monkeypatch.setattr(views.GMAgent, "plan_turn", plan)
    monkeypatch.setattr(gm_client, "chat", lambda *a, **k: gm_client.Reply(json.dumps(
        {"narration": "You make your way across. " * 8}), 0.1, "stub"))
    _say("Yes.")
    assert ran["text"] == "I go to the inn and order an ale."
    c = in_vormoor.current()
    assert c.scene.offered == {}
    assert any(b.get("who") == "player" and b.get("text") == "Yes." for b in c.transcript)


def test_any_other_line_lets_the_offer_go(in_vormoor, monkeypatch):
    from play import views

    c = in_vormoor.current()
    c.scene.offered = {"asked": "the tavern", "place": "the inn", "sentence": "x"}
    monkeypatch.setattr(views, "_offer_reply", lambda text, q: "something else")
    assert views._offer_answered(c, "I look around.") == "I look around."
    assert c.scene.offered == {}


def test_the_offer_survives_a_reload(in_vormoor):
    c = in_vormoor.current()
    c.scene.offered = {"asked": "the tavern", "place": "the inn", "sentence": "x"}
    c.save()
    in_vormoor._LIVE.clear()
    assert in_vormoor.current().scene.offered["place"] == "the inn"


# --- B: walking away leaves the conversation ------------------------------------------------

def test_a_walk_that_found_nowhere_still_takes_her_leave(monkeypatch):
    """P28: the walk found no place and the talk with the brawler stayed open. A `go` the
    reader read as going elsewhere ends the conversation even when it went nowhere."""
    from rules import states

    s, e = _vormoor()
    made = e._bring_in("guildhand", name="the commoner")
    who = s.people[made[0]["ref"]]
    e.join_talk(who)
    assert who.has_state(states.TALKING)
    frame = {"question": False, "claims": [], "actions": [
        {"act": "go", "place": "the old mill", "span": "walk toward the old mill"}]}
    raw = [{"op": "narrate_only", "because": "t",
            "params": {"not_here": "You don't know of anywhere called \"the old mill\"."}}]
    kept = judgement.leave_before_leaving(raw, "I walk toward the old mill.", s, frame)
    assert [r["op"] for r in kept] == ["narrate_only"]
    out = judgement.leave_before_leaving(raw, "I walk toward the old mill.", s, frame,
                                         walked_off=True)
    assert [r["op"] for r in out] == ["narrate_only", "leave_talk"]
    e.run(e.validate(out))
    assert not who.has_state(states.TALKING)


def test_the_readings_walk_to_the_guild_hall_is_not_a_walk_across_the_room():
    """Live on this branch, her save: "I go to the guild hall and approach the counter" was
    read `go: the guild hall` (found: the guildhall), the plan travelled to "the
    guildhall", and the within-the-room filter dropped it because the words say "guild
    hall". The reading's own walk keeps the travel."""
    s, e = _vormoor()
    known = tuple(e.places())
    said = "I go to the guild hall and approach the counter."
    reading = {"actions": [
        {"act": "go", "place": "the guild hall", "span": "go to the guild hall"},
        {"act": "go", "place": "the counter", "within_place": True, "fixture": "counter",
         "span": "approach the counter"}]}
    raw = [{"op": "travel", "actor": "pc", "params": {"place": "the guildhall"},
            "because": "t"}]
    assert judgement.keep_movement_in_the_scene(raw, said, s, known=known) != raw
    assert judgement.keep_movement_in_the_scene(raw, said, s, known=known,
                                                reading=reading) == raw


def test_a_travel_spent_on_the_counter_walks_to_the_guildhall_instead():
    """Live on this branch, her save: the plan's only travel went to "the counter" (the
    fixture) instead of the guildhall the table owed, the walk-inside filter dropped it,
    and she stood in the market. The travel goes where the words walk."""
    s, e = _vormoor()
    frame = {"question": False, "claims": [], "actions": [
        {"act": "go", "place": "the guild hall", "span": "go to the guild hall"},
        {"act": "go", "place": "the counter", "within_place": True, "fixture": "counter",
         "span": "approach the counter"}]}
    rows = acts_to_ops.table(frame, s, places=e.places())
    raw = [{"op": "travel", "actor": "pc", "params": {"place": "the counter"},
            "because": "t"}]
    notes: list = []
    out = acts_to_ops.walk_in_place(raw, rows, frame, s, e.places(), notes=notes)
    assert [(r["op"], r["params"]["place"]) for r in out if r["op"] == "travel"] == [
        ("travel", "the guildhall")], (out, notes)


# --- D/E: shopping, never foraging -----------------------------------------------------------

def test_a_search_for_food_to_buy_in_town_is_a_walk_and_a_purchase():
    """P57: "go outside to search the stalls for breakfast" was a search, so Perception of
    the well. The closed question says it is shopping: the walk to the stalls (the market)
    comes first, then the purchase that opens the counter."""
    frame = {"question": False, "claims": [], "actions": [
        {"act": "leave", "span": "go outside"},
        {"act": "search", "object": "breakfast", "place": "the stalls", "where": "elsewhere",
         "span": "search the stalls for breakfast"}]}
    got = interpret.browsed(frame, ask=lambda span: "browse", in_town=True)
    assert got == ["search the stalls for breakfast"]
    assert [a["act"] for a in frame["actions"]] == ["leave", "go", "buy"]
    assert frame["actions"][1]["place"] == "the stalls"
    assert interpret.bought(frame) == "breakfast"


def test_out_of_town_a_search_is_never_asked_as_shopping():
    frame = {"question": False, "claims": [], "actions": [
        {"act": "search", "object": "food", "span": "search for food"}]}
    asked = []
    interpret.browsed(frame, ask=lambda span: asked.append(span) or "browse")
    assert asked == [] and frame["actions"][0]["act"] == "search"


class _Reply:
    """The planner's reply, stubbed: no model is called."""

    def __init__(self, plan):
        self.text = json.dumps({"narration": "", "intents": plan})
        self.seconds, self.model = 0.0, "stub"
        self.prompt_tokens = self.reply_tokens = 0
        self.done_reason = "stop"

    def json(self):
        return json.loads(self.text)


@pytest.mark.parametrize("overruled", [["forage"], []])
def test_no_forage_stands_on_a_reading_without_one_in_town(monkeypatch, overruled):
    """P59: `overruled: ["forage"]`, and `inject_forage` (gm/agent.py) still ran — "No
    foraging happens. You are with the challenger…" on her page. Live on this branch the
    same line, read as shopping, overruled nothing and the planner wrote a forage anyway.
    In town, a reading with no `gather` keeps no forage, the plan's or the injector's."""
    from gm import agent as agent_mod
    from gm.agent import GMAgent

    s, e = _vormoor()
    said = "I search for a stall that sells food."
    interpret.remember(said, {"question": False, "claims": [], "overruled": overruled,
                              "actions": [{"act": "buy", "object": "a stall that sells food",
                                           "span": "search for a stall that sells food",
                                           "was": "search"}]})
    plan = [{"op": "forage", "actor": "pc", "params": {}, "because": "looking for food"}]
    monkeypatch.setattr(agent_mod.client, "chat", lambda *a, **k: _Reply(plan))
    got = GMAgent(WORLD, e).plan_turn(said, history=[])
    assert "forage" not in [i.op for i in got.intents]


# --- L: ask, request, haggle -----------------------------------------------------------------

def test_asking_about_the_pay_is_worded_apart_from_haggling():
    """P73: "Ask about the pay." came back "asks for more pay" — the answer sharing her
    word — and a request she never made failed by one. The two answers no longer share a
    word, and her own line's shape is among the asking demonstrations."""
    assert "pay" not in interpret.HAGGLES.split() and "more" not in interpret.ASKS_ABOUT
    asks = [d[0] for d in interpret._JOB_DEMOS if d[3] == interpret.ASKS_ABOUT]
    assert "Ask about the wages." in asks


def test_a_request_beyond_doubt_is_granted_without_a_die(monkeypatch):
    """Requesting rolls only when the answer is in doubt (the owner's plan): out of danger
    a character who cannot miss on a 10 is not handed the popup."""
    from rules.dice import Modifier

    s, e = _vormoor()
    made = e._bring_in("guildhand", name="the carter")
    who = s.people[made[0]["ref"]]
    pc = s.pc()
    dc = 15
    assert e._request_sure(pc, who, [Modifier(5, "test")], dc)
    assert e._request_sure(pc, who, [Modifier(4, "test")], dc) == ""
    monkeypatch.setattr(Scene, "in_encounter", property(lambda self: True))
    assert e._request_sure(pc, who, [Modifier(5, "test")], dc) == ""
    assert e._request_sure(pc, who, [Modifier(14, "test")], dc)
