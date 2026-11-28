"""The street brawl is a real fight with a winner: playtest 2026-11-27, her turns 22-28
(report-1127 audit class H, lane pt-brawl).

Measured in her save: the on-the-way `squabble` brought in two commoners (c5, c6) and a tell,
"Two of them are going at each other ... Met there by the commoner and the second commoner:
the crowd round them will not part". Nothing held a fight. The narrator stood both brawlers
"among the spectators", "watch the brawl and yell 'I wish to fight the winner!'" opened a calm
conversation with c5, and five turns later there was still no winner and nobody hurt.
docs/research/2026-11-28-pt-brawl.md has the sources and the calls.
"""
from __future__ import annotations

from gm import acts_to_ops
from rules import states
from rules.dice import Dice
from tests.test_the_way_there import _Certain, _far_side, _party, _travel


def _stopped_by_a_brawl(seed=3):
    s, e, pc = _party(seed=seed)
    far = _far_side(e)
    real = e.dice
    e.dice = _Certain(real, band=30)                 # the squabble band
    out = _travel(e, pc, far.name)
    e.dice = real
    pair = e._brawl_here()
    assert pair is not None, "the squabble's two are brawling"
    return s, e, pc, pair, out


def _player(e, raw):
    """The player's own batch: no origin, as `GMAgent` validates a turn."""
    return e.run(e.validate(raw)).outcomes


def test_the_squabble_is_two_people_fighting_each_other():
    """Her turn 22: the two met were told as onlookers ("a commoner and a second commoner
    stand among the spectators"). Now both hold the brawl, each with the other, and the
    tell says they are the two fighting."""
    s, e, pc, (a, b), out = _stopped_by_a_brawl()
    tell = " ".join(o.tell for o in out.outcomes)
    assert "they are the two going at each other" in tell
    assert a.has_state(states.BRAWLING) and b.has_state(states.BRAWLING)
    assert not s.in_encounter, "the player is not in it: they get to choose"


def test_the_next_turn_fights_it_out_and_someone_wins():
    """Her turn 24, "watch the brawl": the engine fights it out with each one's unarmed
    strike through the attack op (nonlethal by the book), and one is left standing."""
    for seed in range(6):
        s, e, pc, (a, b), _ = _stopped_by_a_brawl(seed)
        out = _player(e, [{"op": "look", "actor": pc.ref, "params": {},
                           "because": "she watches"}])
        brawl = next(o for o in out if o.op == "brawl")
        assert out[0].op == "brawl", "fought out at the head of her turn"
        assert e._brawl_here() is None and not s.in_encounter
        winner = e._brawl_winner_here()
        fx = brawl.effects[0]
        if winner is not None:
            loser = s.actors[fx["loser"]]
            assert loser.is_down and not loser.has_state("state.down.dead"), \
                "fists knock out, they do not kill"
            assert loser.nonlethal > 0
            assert "the brawl is won" in brawl.tell
        else:
            assert "neither of them beaten" in brawl.tell
        assert brawl.rolls, "every blow rolled by the engine"


def test_ill_fight_the_winner_sets_up_a_knockout_bout():
    """Her turn 24, "I wish to fight the winner!": the `bout` op fights the brawl out if it is
    still on, then stages a bout with the winner, every blow pulled (`bond.in-a-bout`), no
    house and no purse."""
    for seed in range(8):
        s, e, pc, (a, b), _ = _stopped_by_a_brawl(seed)
        out = _player(e, [{"op": "bout", "actor": pc.ref, "params": {},
                           "because": "she asks to fight the winner"}])
        bout = next(o for o in out if o.op == "bout")
        if bout.status == "refused":
            continue
        foe = s.actors[bout.effects[0]["against"]] if "against" in bout.effects[0] \
            else next(x for x in (a, b) if x.has_state(states.IN_A_BOUT))
        assert s.in_encounter and pc.has_state(states.IN_A_BOUT)
        assert foe.has_state(states.IN_A_BOUT) and not foe.is_down
        assert "every blow pulled" in bout.tell
        return
    raise AssertionError("no seed in eight gave the brawl a winner")


def test_a_blow_at_one_brawler_joins_the_brawl():
    """Joining is the player's ordinary attack: the fight it opens is with the one struck,
    and the other brawler, who was fighting them already, comes in on her side."""
    s, e, pc, (a, b), _ = _stopped_by_a_brawl()
    _player(e, [{"op": "attack", "actor": pc.ref, "target": a.ref,
                 "params": {"weapon": "unarmed"}, "because": "she joins in"}])
    assert s.in_encounter
    mine = next(refs for refs in s.sides.values() if pc.ref in refs)
    assert b.ref in mine and a.ref not in mine
    assert not a.has_state(states.BRAWLING) and not b.has_state(states.BRAWLING)


def test_breaking_it_up_is_the_players_intimidate():
    """A house call (the book has no rule for parting two others): one Intimidate check on
    the player's own die against the higher brawler DC. Beaten, they break off unhurt."""
    from rules import attitude

    s, e, pc, (a, b), _ = _stopped_by_a_brawl()
    dc = max(attitude.intimidate_dc(a), attitude.intimidate_dc(b))
    res = e.run(e.validate([{"op": "brawl", "actor": pc.ref, "params": {"do": "part"},
                             "because": "she shouts them apart"}]))
    assert res.awaiting and res.awaiting["dc"] == dc, "the player rolls it"
    done = e.resume(20)
    part = next(o for o in done.outcomes if o.op == "brawl")
    assert part.effects[0].get("parted")
    assert e._brawl_here() is None and not a.is_down and not b.is_down


def test_the_reader_closed_question_builds_the_winner_bout():
    """"watch the brawl and yell 'I wish to fight the winner!'" was read `look` + `talk`;
    with a brawl here one closed question per act turns the asking into the `bout`."""
    s, e, pc, (a, b), _ = _stopped_by_a_brawl()
    frame = {"actions": [
        {"act": "look", "span": "watch the brawl", "object": "the brawl"},
        {"act": "talk", "span": "yell 'I wish to fight the winner!'"}]}
    answers = {"watch the brawl": "", "yell 'I wish to fight the winner!'": "winner"}
    raw = acts_to_ops.brawl_spoken([{"op": "say", "actor": pc.ref, "params": {}}], frame, s,
                                   ask=answers.get)
    assert [r["op"] for r in raw] == ["say", "bout"]
    raw = acts_to_ops.brawl_spoken([], {"actions": [{"act": "other", "span": "break it up"}]},
                                   s, ask=lambda span: "part")
    assert raw == [{"op": "brawl", "actor": pc.ref, "params": {"do": "part"},
                    "because": "the player tries to break up the fight"}]
    assert acts_to_ops.brawl_spoken([], frame, s, ask=None) == []
