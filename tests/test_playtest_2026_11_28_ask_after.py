"""Asking after somebody: PF1e gather information, answered with where the engine has them.

Owner's list 2026-11-28 #9 (his 0.6.0 Shadow game in Branford). His quest was "Find
Cordran Ironvale", and the save held Cordran `at` the inn the whole time. He tracked him,
asked around, asked the clerk three times, Soren, Mokra, Ruska and the harbourmaster, and
waited eight game hours in the market. He never heard "the inn":

  * row 831, "I ask around for the location of his home or his current location", was
    read `seek` with no target and "his" in the place slot; the table built `ops: []`,
    the plan's invented say was dropped, and the turn was `narrate_only`;
  * rows 862, 1039, 1070, 1083: "ask X about Cordran" were bare says, and the replies
    were made up — "He is often found near the market" (T459), "at the market or heading
    toward the docks" (T537), "start at the docks or the guildhall" (T543).

Replayed here on the fixture's own Pangrella and its own Ariniel Thorne standing in for
Cordran (the fix is world-agnostic; the owner's save lives outside the repo)."""
from __future__ import annotations

import copy

from gm import acts_to_ops, planned
from rules import attitude, cards
from rules.dice import Dice
from rules.engine import Engine, Scene
from rules.sheet import load_pc
from world.loader import load_cached

WORLD = load_cached("fixtures/pangrella-campaign.json")
PANGRELLA = WORLD.by_name("Pangrella", kind="CITY").id
ARINIEL = next(e.id for e in WORLD.entities.values()
               if e.kind == "CHARACTER" and e.name == "Ariniel Thorne")

# Row 831's reading, as the save's turn_log recorded it.
ROW_831 = {"question": False, "claims": [], "actions": [
    {"act": "seek", "place": "the location of his home or his current location",
     "span": "ask around for the location of his home or his current location"}]}


def _town():
    """The market, a stallholder beside the player, Ariniel Thorne elsewhere in town, and
    the player's own quest to find her — the shape of the owner's save."""
    s = Scene(location_id=PANGRELLA)
    s.add(load_pc("fixtures/pc-kesst.json"))
    s.clock_minutes = 9604
    e = Engine(s, Dice(seed=3), world=WORLD)
    e.place_party()
    market = next(p for p in e.places() if p.name == "the market")
    if s.at != market.id:
        e.run(e.validate([{"op": "travel", "params": {"place": market.name}}],
                         origin="author:test"))
    made = e._bring_in("guildhand", name="Ariniel Thorne", from_entity_id=ARINIEL)
    her = s.people[made[0]["ref"]]
    there = next(p for p in e.places() if p.id != s.at and p.name != "the market")
    s.move(her.ref, there.id)
    near = e._bring_in("guildhand", name="Tamsin Reed")
    clerk = s.people[near[0]["ref"]]
    cards.open_quest(s, title="Collect what Ariniel Thorne owes", objectives=[
        "Find Ariniel Thorne", "Settle the debt one way or the other"], known="taken")
    return s, e, her, there, clerk


def _turn(e, frame, plan=None):
    frame = copy.deepcopy(frame)
    rows = acts_to_ops.table(frame, e.scene, places=e.places(), engine=e)
    raw = acts_to_ops.apply(list(plan or [{"op": "narrate_only"}]), rows, frame, e.scene,
                            notes=[])
    return rows, raw, e.run(e.validate(raw))


def test_asking_around_for_his_whereabouts_says_where_the_engine_has_them():
    """Row 831: `seek`, no target, "his" in the place slot. Before, `ops: []` and a bare
    narrate_only; now the quest says whom "his" means, the table builds `ask_after`, 1d4
    hours pass, and the tell names the place she actually stands in."""
    s, e, her, there, _clerk = _town()
    before = s.clock_minutes
    rows, raw, out = _turn(e, ROW_831, plan=[
        {"op": "introduce", "params": {"who": "a dockhand"}}, {"op": "narrate_only"}])
    assert [b["op"] for r in rows for b in r.intents] == ["ask_after"], \
        [r.record() for r in rows]
    assert not any(r.get("op") == "introduce" for r in raw), raw
    asked = next(o for o in out.outcomes if o.op == "ask_after")
    assert asked.verdict == "success", asked.tell
    assert there.name in asked.tell, asked.tell
    assert 60 <= s.clock_minutes - before <= 4 * 60 + 60, s.clock_minutes - before
    pc = s.pc()
    assert pc.has_state("knows.whereabouts"), [x.key for x in pc.effects]
    quest = next(c for c in cards.quests(s) if c.title.startswith("Collect"))
    assert any(there.name in f for f in quest.facts), quest.facts


def test_asking_again_while_they_are_still_there_costs_no_hours():
    """Gather information may be retried (CRB), but a place already learned is known: the
    second ask after the same person, still where she was, spends no time."""
    s, e, her, there, _clerk = _town()
    _turn(e, ROW_831)
    before = s.clock_minutes
    _rows, _raw, out = _turn(e, {"question": False, "claims": [], "actions": [
        {"act": "seek", "target": "Ariniel Thorne", "span": "ask around for Ariniel Thorne"}]})
    asked = next(o for o in out.outcomes if o.op == "ask_after")
    assert asked.tell.startswith("You already know"), asked.tell
    assert s.clock_minutes == before


def test_a_stranger_of_a_trade_or_nobody_named_is_not_asked_after():
    """"Flag down a porter" is the plan's newcomer, a seek naming nobody with no pronoun
    in it names nobody, and a seek with a place is a walk: none builds an ask after (the
    critic pass on this lane found the third costing 1d4 hours beside the walk)."""
    s, e, *_ = _town()
    for a in ({"act": "seek", "target": "a porter", "span": "flag down a porter"},
              {"act": "seek", "place": "the market", "span": "look around the market"},
              # A seek with its own place is the walk there (`_walks_first`), not hours.
              {"act": "seek", "target": "Ariniel Thorne", "place": "the market",
               "span": "go to the market to find Ariniel Thorne"}):
        rows = acts_to_ops.table({"actions": [a]}, s, places=e.places(), engine=e)
        assert not any(b["op"] == "ask_after" for r in rows for b in r.intents), a


def test_somebody_asked_answers_from_where_the_engine_has_them():
    """T459/T537/T543: the clerk, Mokra and the harbourmaster each named a place Cordran
    was not. The reply's speaker now knows the engine's line (`known_to`, read back by
    `_knowledge_kept`), and an ill-disposed one will not say."""
    s, e, her, there, clerk = _town()
    told = [k for k in planned.known_to(e, clerk.ref) if "Ariniel Thorne" in k]
    assert told and there.name in told[0] and "no other place" in told[0], told
    attitude.set_regard(clerk, 5, "test")
    told = [k for k in planned.known_to(e, clerk.ref) if "Ariniel Thorne" in k]
    assert told and "will not tell" in told[0] and there.name not in told[0], told


def test_somebody_in_hiding_is_not_common_knowledge():
    """1e's DC 20 for what is secret: a person under `state.hidden` is not where any
    neighbour would say, and somebody asked does not know."""
    s, e, her, there, clerk = _town()
    from rules.activeeffect import ActiveEffect

    her.apply_effect(ActiveEffect(name="gone to ground", kind="state", key="hiding",
                                  tags=("state.hidden",)))
    assert her.has_state("state.hidden")
    _place, _line, dc = e._whereabouts(e._callee_of_body(her))
    assert dc == e.ASK_AFTER_HIDDEN_DC
    told = [k for k in planned.known_to(e, clerk.ref) if "Ariniel Thorne" in k]
    assert told and "does not know" in told[0], told


def test_a_thing_of_theirs_is_not_the_person_sought():
    """`cards.sought` reads the quest's own objectives: "Find Ariniel Thorne's ledger"
    names her ledger, not her."""
    s, e, her, *_ = _town()
    for c in cards.quests(s):
        c.objectives = [{"text": "Find Ariniel Thorne's ledger", "done": False}]
        cards._store(s, c)
    assert cards.sought(s) == []


def test_nobody_here_knows_where_somebody_in_another_town_is():
    """Critic pass: a body standing in another town was given to every reply here as
    common knowledge, and asked after at DC 10. 1e canvasses the local taverns and
    markets; somebody elsewhere is the secret DC, and the people here do not know."""
    s, e, her, there, clerk = _town()
    away = next(x.id for x in WORLD.entities.values()
                if x.kind in ("CITY", "TOWN", "VILLAGE") and x.id != PANGRELLA)
    s.move(her.ref, f"{away}~urban:the-market")
    _place, _line, dc = e._whereabouts(e._callee_of_body(her))
    assert dc == e.ASK_AFTER_HIDDEN_DC
    told = [k for k in planned.known_to(e, clerk.ref) if "Ariniel Thorne" in k]
    assert told and "does not know" in told[0], told
