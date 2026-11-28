"""Pit fights and the bout opening's purse: playtest 2026-11-27 (report-1127 audit class J,
owner-list note 1; owner card 8, 2026-11-28; lane pt-pitfights).

Measured in her save (Purple Stapler, Vormoor): the pit-fighter start `the-bout-tonight`
said "the one standing gets paid"; she put the challenger down, looted, asked for her
earnings, and `/gm have I been paid?` answered "no work taken or offered: the engine holds
no wage owed to you". `scene.cards` held the opening's situation card and no job. Asked to
"line up another fight", the bookmaker said "I can certainly find you an opponent", and
`_op_bout` refused every place but an arena. docs/research/2026-11-28-pt-pitfights.md has
the sources and the calls.
"""
from __future__ import annotations

import pytest

from gm import acts_to_ops
from play import gm_answers
from rules import arena, cards, deeds, goods, jobs, keepers, openings, states
from rules.bestiary import instantiate
from rules.dice import Dice
from rules.engine import Engine, Scene
from rules.sheet import load_pc

TOWN = "town1"
TAVERN = f"{TOWN}~urban:the-tavern"
MARKET = f"{TOWN}~urban:the-market"
ARENA = f"{TOWN}~urban:the-arena"


def _staged_bout(world, seed=7):
    """`the-bout-tonight` staged as `new_campaign` stages it, in the first settlement it fits."""
    doc = openings.get("the-bout-tonight")
    for row in world.play.get("settlements") or []:
        s = Scene(location_id=row["id"])
        s.add(load_pc("fixtures/pc-kesst.json"))
        s.clock_minutes = 18 * 60
        e = Engine(s, Dice(seed=seed), world=world)
        e.place_party()
        openings.stage(e, doc, story_seed=seed)
        if s.start.get("jobs"):
            return s, e
    pytest.skip("the bout start staged nowhere in this world")


def _bout_job(s):
    return next(c for c in jobs.jobs(s) if c.job.get("work") == "bout")


def _knock_out(who):
    who.take_damage(who.hp + 5, lethality="nonlethal")
    who.apply_nonlethal_state()


class _C:
    def __init__(self, s):
        self.scene, self.turn_log = s, []


def test_the_bout_opening_is_a_taken_job_with_a_purse(worlds):
    """Her /gm answer was "no work taken or offered". Now the start opens a TAKEN job, the
    purse the engine's number (Table 12-5 at the challenger's CR), and `/gm` reads it."""
    s, e = _staged_bout(worlds)
    card = _bout_job(s)
    lead, foe = s.start["slots"]["lead"], s.start["slots"]["challenger"]
    assert cards.standing(card) == cards.OWN and card.giver == lead
    assert card.job["against"] == foe and jobs.total_cp(card) > 0
    pay = "\n".join(gm_answers._pay(_C(s), e))
    assert "taken, not yet done" in pay and "no work taken" not in pay


def test_fists_only_is_the_bouts_state_on_both_fighters(worlds):
    """"Fists only", and her bite left the challenger dying: nothing held the bout. Both
    fighters now hold `bond.in-a-bout`, so every blow between them is pulled."""
    s, e = _staged_bout(worlds)
    pc, foe = s.pc(), s.people[s.start["slots"]["challenger"]]
    assert pc.has_state(states.IN_A_BOUT) and foe.has_state(states.IN_A_BOUT)
    hp = foe.hp
    for _ in range(6):
        e.run(e.validate([{"op": "attack", "actor": pc.ref, "target": foe.ref,
                           "params": {}}], origin="author:test"))
    assert foe.hp == hp, "every blow nonlethal: hit points untouched"


def test_the_challenger_down_pays_the_purse_through_the_job(worlds):
    """She won and was never paid. The result is written when the fight ends, and the
    job-completion path pays it once, closes the card and answers the start's errand."""
    s, e = _staged_bout(worlds)
    pc, foe = s.pc(), s.people[s.start["slots"]["challenger"]]
    card = _bout_job(s)
    before = goods.in_copper(pc.purse)
    _knock_out(foe)
    line = e._settle_xp()
    s.end_encounter()
    assert "purse" in line, "paid in the beat the bout ends"
    assert goods.in_copper(pc.purse) - before == jobs.total_cp(card)
    card = cards.find(s, card.id)
    assert card.job["state"] == "paid" and "won the bout" in card.facts[-1]
    assert not jobs.settle(e), "paid once"
    opening = cards.find(s, "opening")
    assert opening is None or not opening.live
    assert "Nothing more is owed" in "\n".join(gm_answers._pay(_C(s), e))


def test_the_purse_is_judged_when_the_bout_ends_not_later(worlds):
    """A payout keyed to who is down LATER (Skyrim's brawls lost their 100 gold that way): a
    challenger who comes round before the next batch still lost the bout."""
    s, e = _staged_bout(worlds)
    pc, foe = s.pc(), s.people[s.start["slots"]["challenger"]]
    before = goods.in_copper(pc.purse)
    _knock_out(foe)
    e._settle_xp()
    s.end_encounter()
    foe.nonlethal = 0                                  # back on their feet
    jobs.settle(e)
    assert goods.in_copper(pc.purse) > before


def test_a_lost_bout_closes_the_job_unpaid(worlds):
    s, e = _staged_bout(worlds)
    pc = s.pc()
    before = goods.in_copper(pc.purse)
    _knock_out(pc)
    e._settle_bout()
    s.end_encounter()
    jobs.settle(e)
    card = _bout_job(s)
    assert card.job["state"] == "lapsed" and goods.in_copper(pc.purse) == before
    assert "lost the bout" in card.facts[-1]


def test_the_start_document_refuses_a_bout_against_nobody():
    doc = dict(openings.get("the-bout-tonight"))
    doc["jobs"] = [{"work": "bout", "employer": "$lead", "against": "$nobody"}]
    assert any("against" in p for p in openings.validate(doc))
    assert not openings.validate(openings.get("the-bout-tonight"))


# --- pit bouts away from an arena ----------------------------------------------------------


def _party(at):
    s = Scene(location_id=TOWN)
    s.at = at
    s.clock_minutes = 20 * 60
    pc = instantiate("guildhand", scene=s, name="Vesna")
    pc.kind = "pc"
    s.add(pc)
    return s, Engine(s, Dice(seed=3)), pc


def _keeper(s, place, name):
    k = instantiate("guildhand", scene=s, name=name)
    k.world_entity_id = keepers.entity_id(place)
    s.add(k)
    return k


def _run(e, raw):
    return e.run(e.validate(raw, origin="author:test")).outcomes


def test_the_tavern_keeper_runs_a_smaller_bout():
    """Owner card 8: any tavern or inn runs bouts. Easier than the arena's (an Easy fight,
    CR APL-1) and so a smaller purse, the same Table 12-5 row read at that CR; once a day."""
    s, e, pc = _party(TAVERN)
    _keeper(s, TAVERN, "the one behind the bar")
    out = _run(e, [{"op": "bout", "actor": pc.ref, "params": {}}])
    assert out[0].status != "refused", out[0].tell
    fx = out[0].effects[0]
    assert fx["arena"] is False and fx["purse_cp"] == arena.purse_cp(fx["cr"])
    assert s.in_encounter and pc.has_state(states.IN_A_BOUT)
    s.end_encounter()
    again = _run(e, [{"op": "bout", "actor": pc.ref, "params": {}}])
    assert again[0].status == "refused" and "tomorrow" in again[0].tell


def test_a_bookmaker_in_the_market_runs_a_bout():
    """Her "line up another fight" to the bookmaker in Vormoor's market: a bookmaker by the
    population's own label stages it there."""
    s, e, pc = _party(MARKET)
    bookie = instantiate("guildhand", scene=s, name="Ossa")
    s.add(bookie)
    s.population = {"p1": {"id": "p1", "ref": bookie.ref, "phrase": "the bookmaker",
                           "home": TOWN, "life": {}}}
    assert arena.pit_house(s) is bookie
    out = _run(e, [{"op": "bout", "actor": pc.ref, "params": {}}])
    assert out[0].status != "refused", out[0].tell
    assert out[0].effects[0]["house"] == bookie.ref


def test_no_house_no_bout():
    s, e, pc = _party(MARKET)
    out = _run(e, [{"op": "bout", "actor": pc.ref, "params": {}}])
    assert out[0].status == "refused" and "tavern" in out[0].tell


def test_an_arena_bout_is_bigger_and_carries_renown_a_pit_does_not():
    """Owner card 8: the arena's bout is the Average fight, and a win there is a seen deed
    of renown; a pit's win is not."""
    s, e, pc = _party(ARENA)
    _keeper(s, ARENA, "the master of the games")
    s.clock_minutes = 12 * 60
    out = _run(e, [{"op": "bout", "actor": pc.ref, "params": {}}])
    assert out[0].effects[0]["arena"] is True
    _knock_out(s.actors[out[0].effects[0]["against"]])
    assert "know" in e._settle_xp()
    assert deeds.of(pc, "deed.renown")
    s2, e2, pc2 = _party(TAVERN)
    _keeper(s2, TAVERN, "the one behind the bar")
    out2 = _run(e2, [{"op": "bout", "actor": pc2.ref, "params": {}}])
    _knock_out(s2.actors[out2[0].effects[0]["against"]])
    e2._settle_xp()
    assert not deeds.of(pc2, "deed.renown")


def test_words_asking_for_a_bout_at_a_pit_are_asked():
    """The closed question is asked at a pit now, as at an arena; nowhere else."""
    frame = {"actions": [{"act": "talk", "target": "the one behind the bar",
                          "span": "ask if there's a fight tonight I can get into"}]}
    s, e, pc = _party(TAVERN)
    _keeper(s, TAVERN, "the one behind the bar")
    raw = acts_to_ops.bout_spoken([], frame, s, ask=lambda span: "bout")
    assert [r["op"] for r in raw] == ["bout"]
    s, e, pc = _party(MARKET)
    asked = []
    assert acts_to_ops.bout_spoken([], frame, s, ask=lambda sp: asked.append(sp)) == []
    assert not asked


def test_a_challenger_who_runs_from_the_bout_has_lost_it(worlds):
    """Live 2026-11-28 on her own character: the challenger broke and ran at the first
    punch, the bout was scored "nobody down" and no purse paid, and the challenger kept
    `bond.in-a-bout` at home. Running from a knockout bout is giving it up."""
    s, e = _staged_bout(worlds)
    pc, foe = s.pc(), s.people[s.start["slots"]["challenger"]]
    before = goods.in_copper(pc.purse)
    s.move(foe.ref, f"{s.location_id}~offstage:home-{foe.ref}")
    line = e._settle_xp()
    assert "gives up the bout" in line or "purse" in line
    assert goods.in_copper(pc.purse) - before == jobs.total_cp(_bout_job(s))
    assert not foe.has_state(states.IN_A_BOUT) and not pc.has_state(states.IN_A_BOUT)


def test_at_a_tavern_its_keeper_is_the_house_before_a_bookmaker():
    """Live 2026-11-28: the start's bookmaker had walked into the inn with her, and "I ask
    the innkeeper to put me in a fight tonight" was staged and paid by the bookmaker."""
    s, e, pc = _party(TAVERN)
    keeper = _keeper(s, TAVERN, "the one behind the bar")
    bookie = instantiate("guildhand", scene=s, name="Ossa")
    s.add(bookie)
    s.population = {"p1": {"id": "p1", "ref": bookie.ref, "phrase": "the bookmaker",
                           "home": TOWN, "life": {}}}
    assert arena.pit_house(s) is keeper


def test_a_promised_fight_is_keepable_from_a_pit_house():
    """pt-promises keeps an NPC's promised fight only where `arena.bout_place` says the
    speaker stages bouts. Her bookmaker's "I can certainly find you an opponent" (P18) was
    nobody's to keep; a bookmaker and a taverner both stage bouts now."""
    s, e, pc = _party(TAVERN)
    keeper = _keeper(s, TAVERN, "the one behind the bar")
    assert arena.bout_place(s, keeper) == TAVERN
    s, e, pc = _party(MARKET)
    bookie = instantiate("guildhand", scene=s, name="Ossa")
    s.add(bookie)
    s.population = {"p1": {"id": "p1", "ref": bookie.ref, "phrase": "the bookmaker",
                           "home": TOWN, "life": {}}}
    assert arena.bout_place(s, bookie) == MARKET
    nobody = instantiate("guildhand", scene=s, name="Pell")
    s.add(nobody)
    assert arena.bout_place(s, nobody) == ""


def test_a_bout_asked_of_the_house_is_the_houses_not_the_brawl_winners():
    """pt-promises measured "find me a worthy opponent" said to the arena's master start a
    fistfight with a street brawl's winner. Asked of the house, the house stages it."""
    from rules.activeeffect import ActiveEffect

    s, e, pc = _party(ARENA)
    s.clock_minutes = 12 * 60
    master = _keeper(s, ARENA, "the master of the games")
    champ = instantiate("guildhand", scene=s, name="the brawler")
    s.add(champ)
    champ.apply_effect(ActiveEffect(
        name="won a brawl", kind="situation", key="brawl-won", source="brawl:street",
        origin="brawl:street", duration="until-dismissed", tags=(states.WON_A_BRAWL,),
        payload={"over": "", "at": ARENA}))
    out = _run(e, [{"op": "bout", "actor": pc.ref, "target": master.ref, "params": {}}])
    assert out[0].status != "refused", out[0].tell
    assert out[0].effects[0].get("house") == master.ref
    s.end_encounter()
    s2, e2, pc2 = _party(ARENA)
    champ2 = instantiate("guildhand", scene=s2, name="the brawler")
    s2.add(champ2)
    champ2.apply_effect(ActiveEffect(
        name="won a brawl", kind="situation", key="brawl-won", source="brawl:street",
        origin="brawl:street", duration="until-dismissed", tags=(states.WON_A_BRAWL,),
        payload={"over": "", "at": ARENA}))
    out2 = _run(e2, [{"op": "bout", "actor": pc2.ref, "params": {}}])
    assert champ2.has_state(states.IN_A_BOUT), "unaddressed, it is still the winner's"
