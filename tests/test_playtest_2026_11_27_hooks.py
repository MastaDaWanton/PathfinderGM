"""Hooks paced, shown and chosen for what she wants: the playtest of 2026-11-27 (Purple
Stapler, 0.6.0, Vormoor; report-1127/audit/audit.md §4) and the owner's cards 3 and 4 of
2026-11-28. Her complaint: the hooks "were not interesting and felt forced, felt like NPC
talk". Four of her beats — a victory lap (P8), two loots (P11, P45) and a week's wage (P75)
— carried a hook, a rumour or a notice about fines; nothing held what she said she wanted.
"""
from __future__ import annotations

from gm import planned, watcher
from rules import cards
from rules.dice import Dice
from rules.engine import Engine, Outcome, Scene
from rules.sheet import from_dict, load_pc

ABILITIES = {k: 10 for k in ("str", "dex", "con", "int", "wis", "cha")}
TOWN = "bde94b038cba"
MARKET = TOWN + "~urban:the-market"


def _scene():
    s = Scene(location_id=TOWN)
    s.at = MARKET
    s.add(load_pc("fixtures/pc-kesst.json"))
    return s


def _person(s, ref, name):
    return s.add(from_dict({"name": name, "kind": "npc", "hp": 8, "hp_max": 8,
                            "abilities": dict(ABILITIES)}, ref=ref))


def _strain(s):
    cards.open_card(s, cards.Card(
        id="town-strain", title="Ongoing friction over water rights",
        facts=["Ongoing friction over water rights.", "Simmering, not yet at open conflict.",
               "The root of the trouble is water rights, a dispute old enough that most "
               "residents have learned to live around it."],
        keys=cards.keys_from("Ongoing friction over water rights", "trade disputes"),
        tags=(cards.TAG_WORLD,), place=TOWN, clock_max=4))


def _rumour(s):
    cards.open_card(s, cards.Card(
        id="rumour-1", title="What the town says of the tower off the badlands",
        facts=["They still leave a light for somebody who went down into the tower."],
        keys=["tower", "badlands", "light"], tags=(cards.TAG_RUMOUR,),
        place=TOWN + "~ruins:the-badlands/the-tower", clock_max=6))


def _did(s, *ops):
    return [Outcome(intent_id=f"i{n}", op=op, actor=s.pc().ref, tell=f"something {op}")
            for n, op in enumerate(ops)]


def _pc_ref(s):
    return s.pc().ref


def test_a_loot_beat_carries_no_town_trouble_and_a_lull_does():
    """P45: looting Pipsen, the beat gained "A crudely painted sign on a nearby crate warns
    that unauthorized water usage will be met with immediate fines". A town's trouble is a
    push: it waits for LULL_BEATS quiet turns in a row, never comes mid-loot."""
    s = _scene()
    _strain(s)
    pulls = []
    for n, ops in enumerate([("loot",), ("advance_time",), ("advance_time",),
                             ("advance_time",)]):
        outs = _did(s, *ops)
        pulls.append(cards.thread_to_pull(s, recent=["water rights friction"],
                                          turn=2 + 2 * n, outcomes=outs))
    assert pulls[:3] == [None, None, None]
    assert pulls[3] is not None and pulls[3]["id"] == "town-strain"
    assert s.pace["pushed"] == 8 and s.pace["quiet"] == 0


def test_a_lull_lets_the_towns_trouble_happen_though_nothing_points_at_it():
    """Owner card 4: on a lull "make something interesting happen". With no word of it in
    the last beats, the town's trouble still comes as an incident after the quiet turns."""
    s = _scene()
    _strain(s)
    pulls = [cards.thread_to_pull(s, recent=[], turn=2 + 2 * n,
                                  outcomes=_did(s, "advance_time")) for n in range(3)]
    # The third quiet turn in a row is the lull.
    assert pulls[:2] == [None, None] and pulls[2]["id"] == "town-strain"
    assert "lull" in pulls[2]["why"]


def test_the_worlds_bookkeeping_is_no_event_but_a_scheme_step_is():
    """Live 2026-11-28 on her save: a wait whose outcomes also held the residents going
    home (`comings`) and the crowd thinning counted as busy, so no lull ever came; the
    scheme's news of a death on the same kind of wait is an event, and is busy."""
    s = _scene()
    wait = Outcome(intent_id="i", op="advance_time", actor=s.pc().ref, tell="waits")
    home = Outcome(intent_id="j", op="comings", tell="the keeper goes home")
    news = Outcome(intent_id="k", op="scheme", tell="word of a death")
    assert cards.beat_kind(s, [wait, home]) == (True, False)
    assert cards.beat_kind(s, [wait, news])[0] is False
    walk = Outcome(intent_id="m", op="travel", tell="you walk to the inn")
    assert cards.beat_kind(s, [walk]) == (True, True)


def test_asked_twice_the_next_matter_answers():
    """Live 2026-11-28: asked twice, the clerk told the same trouble twice."""
    s = _scene()
    _strain(s)
    _rumour(s)
    keeper = _person(s, "c4", "the innkeeper")
    Engine(s, Dice(seed=1)).join_talk(keeper, how="you spoke to them")
    first = cards.thread_to_pull(s, recent=[], turn=2, outcomes=[], news=True)
    second = cards.thread_to_pull(s, recent=[], turn=4, outcomes=[], news=True)
    assert {first["id"], second["id"]} == {"town-strain", "rumour-1"}


def test_one_rest_across_every_card():
    """Per-card rests let one card after another take the beat; after a push, nothing else
    pushes for PUSH_REST transcript entries, whatever card."""
    s = _scene()
    _strain(s)
    s.pace = {"turn": 0, "quiet": 5, "pushed": 0}
    out = Outcome(intent_id="i", op="advance_time", actor=_pc_ref(s), tell="time passes")
    assert cards.thread_to_pull(s, recent=["water rights friction"], turn=10,
                                outcomes=[out]) is None
    assert cards.thread_to_pull(s, recent=["water rights friction"],
                                turn=cards.PUSH_REST + 2, outcomes=[out]) is not None


def _known_carrier(s):
    gardener = _person(s, "c25", "the gardener")
    from rules import population

    population.keep_as_resident(s, gardener, s.at)
    engine = Engine(s, Dice(seed=1))
    engine.join_talk(gardener, how="you spoke to them")
    engine.end_talk(who=gardener)
    return gardener


def test_talk_in_town_comes_on_arriving_resting_or_eating_never_mid_loot():
    """P11: "loot the Orc before going over to Pipsen to collect my earnings" — the beat
    gained Pipsen saying "They say they still keep a light lit for that old keeper …
    tower off the badlands". Talk reaches the player at a natural moment (Blades' news in
    downtime; PF1e gathers rumours in taverns and markets), through somebody they know."""
    s = _scene()
    _rumour(s)
    _known_carrier(s)
    loot = Outcome(intent_id="i", op="loot", actor=_pc_ref(s), tell="loots the orc")
    assert cards.thread_to_pull(s, recent=[], turn=2, outcomes=[loot]) is None
    eat = Outcome(intent_id="i", op="eat", actor=_pc_ref(s), tell="eats a meal")
    got = cards.thread_to_pull(s, recent=[], turn=4, outcomes=[eat])
    assert got is not None and got["id"] == "rumour-1"
    assert got["carrier"]["ref"] == "c25"
    # Brought up as the carrier's own concern, never "mentions in passing".
    say = planned.matter_slot(got)["say"]
    assert "mentions in passing" not in say and "worries or interests" in say


def test_what_is_going_on_here_always_answers_even_mid_conversation():
    """P53-P73 and the owner's "ask around": asking somebody what is going on had no answer
    path — a conversation with anybody but a card's giver made the scene busy and the pull
    yielded. Asked (`gm.news`), the town's matter is told by the person asked, folded into
    their reply, whatever the pace."""
    s = _scene()
    _strain(s)
    keeper = _person(s, "c4", "the innkeeper")
    Engine(s, Dice(seed=1)).join_talk(keeper, how="you spoke to them")
    talk = Outcome(intent_id="i", op="say", actor=_pc_ref(s), tell="asks the innkeeper")
    assert cards.thread_to_pull(s, recent=[], turn=2, outcomes=[talk]) is None
    got = cards.thread_to_pull(s, recent=[], turn=4, outcomes=[talk], news=True)
    assert got["approach"] == "told" and got["carrier"]["ref"] == "c4"
    slot = planned.matter_slot(got)
    assert slot["approach"] == "told" and slot["carrier_ref"] == "c4"
    assert "water rights" in slot["say"]


def test_the_players_own_quest_waits_for_a_quiet_beat_not_three():
    """A push gate must not starve the player's own taken matter (the critic's pass on the
    design): it comes on any quiet beat, and never in a beat about something else."""
    s = _scene()
    cards.open_card(s, cards.Card(
        id="q", title="Win the purse at the bout", facts=["The purse pays a month's rent."],
        tags=(cards.TAG_QUEST, cards.TAG_PLAY), place=MARKET, kind="quest",
        objectives=[{"text": "Win the bout", "done": False}], known="taken"))
    loot = Outcome(intent_id="i", op="loot", actor=_pc_ref(s), tell="loots")
    assert cards.thread_to_pull(s, recent=[], turn=2, outcomes=[loot]) is None
    wait = Outcome(intent_id="i", op="advance_time", actor=_pc_ref(s), tell="waits")
    assert (cards.thread_to_pull(s, recent=[], turn=4, outcomes=[wait]) or {}).get("id") == "q"


def test_a_loot_tell_never_lands_on_the_towns_trouble():
    """P45: "Purple Stapler strips Pipsen Duskwatch: … a cracked ceramic water jug …" hit
    two loose keys of Vormoor's water-rights card and was filed as the town's trouble, so
    the looter's and the looted's names became its identity words. A world trouble is
    touched only by its own identity words."""
    s = _scene()
    _strain(s)
    tell = ("Kesst strips Pipsen Duskwatch: dagger, a cracked ceramic water jug, flint and "
            "steel, trail rations, during the trade disputes.")
    o = Outcome(intent_id="i", op="loot", actor=_pc_ref(s), tell=tell)
    assert "town-strain" not in cards.touch_from_outcomes(s, [o], turn=3)


def test_a_goal_from_play_ranks_the_hook_that_serves_it_first():
    """She said "I want to become the champion" and nothing kept it (owner card 3: goals
    read from play only). A card a goal is served by is ranked first and may be pushed on
    a lull though nothing else points at it."""
    s = _scene()
    _strain(s)
    cards.open_card(s, cards.Card(
        id="bouts", title="Bouts at the bookmaker's ring", facts=["Bouts are run nightly."],
        tags=(cards.TAG_WORLD,), place=TOWN, clock_max=4))
    cards.set_goals(s, [{"goal": "become the pit-fighting champion",
                         "quote": "I want to become the champion", "serves": ["bouts"]}])
    ranked = cards.salience(s, recent=["water rights friction"], turn=40)
    assert ranked[0][2].id == "bouts" and "goal" in ranked[0][1]


def test_goals_rest_on_the_players_own_words():
    """No model authors what the player wants: the quote must be the player's own line,
    no digits, ids from the cards shown."""
    job = {"lines": ["can you line up another fight for me? I want to become the champion."],
           "cards": [{"id": "bouts", "title": "Bouts"}], "goals": [], "known": set()}
    got = watcher._valid_goals([
        {"goal": "become the champion", "quote": "I want to become the champion",
         "serves": ["bouts", "made-up"]},
        {"goal": "rule the guild", "quote": "I want to rule the guild", "serves": []},
        {"goal": "win 3 fights", "quote": "line up another fight", "serves": []},
    ], job)
    assert got == [{"goal": "become the champion", "quote": "I want to become the champion",
                    "serves": ["bouts"]}]
    # All refused keeps what was held, rather than wiping it.
    assert watcher._valid_goals([{"goal": "rule the guild", "quote": "never said",
                                  "serves": []}], job) is None


def test_goals_are_saved():
    """Kept as tracked objects: a reload that dropped them would forget what she wants."""
    from play import campaign as campaign_mod

    src = open(campaign_mod.__file__, encoding="utf-8").read()
    assert '"goals": [dict(g) for g in self.scene.goals]' in src
    assert '"pace": dict(self.scene.pace)' in src
    assert 'pace=dict(s.get("pace") or {})' in src


def test_a_trouble_is_an_incident_never_a_notice():
    """Both her water-rights beats came back as a notice about fines; the slot offered "a
    notice". The owner (card 4): "a verbal spat ends with one person walking away; the one
    who stays looks exasperated, worn out, and leans on a nearby crate". The slot asks for
    an incident with people in it, and a notice in what came back is detected and asked
    again."""
    slot = planned.matter_slot({"title": "Ongoing friction over water rights",
                                "fact": "", "standing": "situation", "ambient": True,
                                "shown": [], "stage": cards.STAGE_WORDS[0]})
    assert "HAPPENING" in slot["say"] and "Not a notice" in slot["say"]
    assert "walks off" in slot["say"] or "stalks off" in slot["say"]
    assert slot["want"] > planned.MATTER_WANT
    hers = ("A notice pinned to a nearby pillar lists the strict quotas and fines for "
            "unauthorized water usage. A crudely painted sign on a nearby crate warns of "
            "fines.")
    assert len(planned.shown_on_a_notice(hers)) == 2
    assert planned.shown_on_a_notice("He shows no sign of hearing her.") == []


def test_a_towns_trouble_moves_offscreen_and_stops_short_of_its_end():
    """Town trouble as a situation with a clock (Blades, Dungeon World's portents): one step
    every STAGE_DAYS of the world's days, never settled by the clock."""
    s = _scene()
    _strain(s)
    c = cards.find(s, "town-strain")
    s.clock_minutes = c.opened_at
    assert cards.stage_of(s, c) == cards.STAGE_WORDS[0]
    s.clock_minutes = c.opened_at + cards.STAGE_DAYS * 24 * 60
    assert cards.stage_of(s, c) == cards.STAGE_WORDS[1]
    s.clock_minutes = c.opened_at + 100 * 24 * 60
    assert cards.stage_of(s, c) == cards.STAGE_WORDS[c.clock_max - 1]
    assert cards.find(s, "town-strain").live
