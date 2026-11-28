"""Picking somebody out of the room or the crowd: the engine answers, never a model's guess.

Playtest 2026-11-27 (her Vormoor game, PLAN.md class G). Vormoor is a village, and
`rules/crowds.busy` gave villages no crowd, so the market at two in the afternoon held
nobody but Pipsen; "punch the person nearest to me" (P32) was asked of a list of one and
landed on him, and no crowd member could be addressed at all (P8, P24, P59), while the
narrator spoke of "the crowd" in 7 of her 31 beats. The owner's card of 2026-11-28: every
busy place has a crowd, villages too, and anyone addressed or acted on becomes real
automatically, with a face. The question (`interpret.confirm_picked`) is stubbed here with
the answer shape it gives; `acts_to_ops.picked_out` does the measuring and the making.
"""
from __future__ import annotations

from gm import acts_to_ops, interpret
from rules import crowds
from rules.bestiary import instantiate
from rules.dice import Dice
from rules.engine import Engine, Scene
from world.loader import load_cached

WORLD = load_cached("fixtures/aurvantis-campaign.json")
VORMOOR = "bde94b038cba"          # a village
AFTERNOON = 14 * 60


def _market(clock=AFTERNOON):
    s = Scene(location_id=VORMOOR)
    s.at = f"{VORMOOR}~urban:the-market"
    s.clock_minutes = clock
    pc = instantiate("guildhand", scene=s, name="Purple Stapler")
    pc.kind = "pc"
    s.add(pc, zone="near")
    e = Engine(s, Dice(seed=3), world=WORLD)
    e.lay_the_ground()
    e._crowd_settle(quiet=True)
    return s, e, pc


def _frame(act, target):
    return {"actions": [{"act": act, "target": target, "span": f"{act} {target}"}]}


def _rows(frame):
    return [acts_to_ops.Row(index=0, act=frame["actions"][0]["act"])]


def _answer(meant, picks):
    return lambda span, words, people, shown="": {"meant": meant, "picks": picks}


def test_a_village_market_in_the_afternoon_holds_a_thinner_crowd():
    """Her market at 14:06 had no crowd at all (the village rule). Now it does, on fewer
    squares than a town's (`SHARE_BY_SCALE`)."""
    s, e, pc = _market()
    crowd = crowds.standing(s)
    assert crowd is not None and crowd.squares
    town = crowds.squares(s.grid, s.at, "town")
    assert len(crowd.squares) < len(town)
    assert not crowds.busy(s.at, "village", 23 * 60)


def test_the_person_nearest_steps_out_of_the_crowd_when_the_crowd_is_nearer():
    """P32: Pipsen thirty feet off, the crowd around her. The blow goes to somebody who
    steps out of the nearest crowd square — a real person with a pool name, a work, a want
    and a face, standing on that square — not to Pipsen."""
    s, e, pc = _market()
    pipsen = s.add(instantiate("guildhand", scene=s, name="Pipsen Duskwatch"))
    near = crowds.nearest_square(s)
    me = s.positions[pc.ref]
    s.positions[pipsen.ref] = (me[0] + 6 if me[0] + 6 < s.grid.width else me[0] - 6, me[1])
    assert near[1] < s.distance_between(pc.ref, pipsen.ref)
    frame = _frame("attack", "the person nearest to me")
    rows = _rows(frame)
    notes = acts_to_ops.picked_out(rows, frame, s, world=WORLD, turn=32,
                                   ask=_answer([pipsen.ref, interpret.OTHER], "nearest"))
    ref = rows[0].stepped
    assert ref and ref != pipsen.ref, notes
    who = s.actors[ref]
    assert tuple(s.positions[ref][:2]) == near[0]
    assert who.true_name and who.appearance
    rec = next(r for r in s.population.values() if r.get("ref") == ref)
    assert rec["life"]["work"] and rec["life"]["wants"]
    assert frame["actions"][0]["target"] in (who.name, ref)
    assert acts_to_ops.person(s, frame["actions"][0]["target"]) == ref


def test_somebody_standing_beside_you_beats_the_crowd():
    s, e, pc = _market()
    pipsen = s.add(instantiate("guildhand", scene=s, name="Pipsen Duskwatch"))
    me = s.positions[pc.ref]
    s.positions[pipsen.ref] = (me[0] + 1, me[1])
    frame = _frame("attack", "the person nearest to me")
    rows = _rows(frame)
    acts_to_ops.picked_out(rows, frame, s, world=WORLD,
                           ask=_answer([pipsen.ref, interpret.OTHER], "nearest"))
    assert not rows[0].stepped
    assert acts_to_ops.person(s, frame["actions"][0]["target"]) == pipsen.ref


def test_a_fishwife_is_made_from_the_crowd_under_the_players_words():
    s, e, pc = _market()
    frame = _frame("talk", "a fishwife")
    rows = _rows(frame)
    acts_to_ops.picked_out(rows, frame, s, world=WORLD,
                           ask=_answer([interpret.OTHER], "described"))
    who = s.actors[rows[0].stepped]
    assert who.name == "the fishwife"
    rec = next(r for r in s.population.values() if r.get("ref") == who.ref)
    assert rec["life"]["work"] == "fisher"


def test_two_people_the_words_fit_are_asked_which_one():
    """Infocom's "Which do you mean", in the story: two guards, "the guard"."""
    s, e, pc = _market()
    a = s.add(instantiate("watchman", scene=s, name="the sergeant"))
    b = s.add(instantiate("watchman", scene=s, name="a spearman of the watch"))
    frame = _frame("talk", "the guard")
    rows = _rows(frame)
    acts_to_ops.picked_out(rows, frame, s, world=WORLD,
                           ask=_answer([a.ref, b.ref], "described"))
    held = acts_to_ops.which_one(rows, frame)
    assert held and held["question"].startswith("Which do you mean: ")
    assert "the sergeant" in held["question"] and "spearman" in held["question"]
    assert not rows[0].stepped and len(s.actors) == 3


def test_no_crowd_makes_only_somebody_the_page_recorded():
    """"I talk to the king" in a quiet place: the model's "somebody the story showed" is
    held to the engine's own record of who the page showed here (seen-people's population
    record with no body), and no king is minted. The old woman the page showed, recorded
    and over the seen cap, is given her body on the player's first words to her."""
    from rules import population

    s, e, pc = _market(clock=23 * 60)
    assert crowds.standing(s) is None
    frame = _frame("talk", "the king")
    rows = _rows(frame)
    before = len(s.actors)
    acts_to_ops.picked_out(rows, frame, s, world=WORLD, shown=["The king's road is empty."],
                           ask=_answer([interpret.OTHER], "described"))
    assert len(s.actors) == before
    rec = population.note(s, "an old woman by the well", turn=3)
    frame = _frame("talk", "the old woman by the well")
    rows = _rows(frame)
    acts_to_ops.picked_out(rows, frame, s, world=WORLD,
                           shown=["An old woman draws water at the well."],
                           ask=_answer([interpret.OTHER], "described"))
    assert rows[0].stepped and rec["ref"] == rows[0].stepped


def test_the_crowd_as_a_whole_makes_nobody():
    """"I call out to the crowd": nobody in particular steps out of it."""
    s, e, pc = _market()
    frame = _frame("talk", "the crowd")
    rows = _rows(frame)
    before = len(s.actors)
    acts_to_ops.picked_out(rows, frame, s, world=WORLD,
                           ask=_answer([interpret.EVERYONE], "described"))
    assert len(s.actors) == before and not rows[0].stepped


def test_a_held_which_one_makes_nobody_from_an_earlier_clause():
    """"I hail a fishwife and then talk to the guard": the turn is held on the guard, and
    the fishwife is not left minted in the save for a line that never ran."""
    s, e, pc = _market()
    a = s.add(instantiate("watchman", scene=s, name="the sergeant"))
    b = s.add(instantiate("watchman", scene=s, name="a spearman of the watch"))
    frame = {"actions": [{"act": "talk", "target": "a fishwife", "span": "hail a fishwife"},
                         {"act": "talk", "target": "the guard", "span": "talk to the guard"}]}
    rows = [acts_to_ops.Row(index=0, act="talk"), acts_to_ops.Row(index=1, act="talk")]
    answers = iter([{"meant": [interpret.OTHER], "picks": "described"},
                    {"meant": [a.ref, b.ref], "picks": "described"}])
    acts_to_ops.picked_out(rows, frame, s, world=WORLD,
                           ask=lambda *x, **k: next(answers))
    assert acts_to_ops.which_one(rows, frame)
    assert len(s.actors) == 3 and not rows[0].stepped


def test_a_tie_goes_to_the_one_you_are_talking_with():
    from rules import states

    s, e, pc = _market()
    a = s.add(instantiate("watchman", scene=s, name="the sergeant"))
    b = s.add(instantiate("watchman", scene=s, name="a spearman of the watch"))
    e.join_talk(b, how="test")
    assert b.has_state(states.TALKING)
    frame = _frame("talk", "the guard")
    rows = _rows(frame)
    acts_to_ops.picked_out(rows, frame, s, world=WORLD,
                           ask=_answer([a.ref, b.ref], "described"))
    assert not acts_to_ops.which_one(rows, frame)
    assert acts_to_ops.person(s, frame["actions"][0]["target"]) == b.ref


def test_without_the_reader_nobody_is_made():
    s, e, pc = _market()
    frame = _frame("talk", "a fishwife")
    rows = _rows(frame)
    before = len(s.actors)
    assert acts_to_ops.picked_out(rows, frame, s, world=WORLD, ask=None) == []
    assert len(s.actors) == before
