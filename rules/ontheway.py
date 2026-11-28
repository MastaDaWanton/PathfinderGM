"""What happens on the way there.

Asked for 2026-09-22, in the player's own words: *"if it is 4 places i move through there
should be some kind of NPC encounter table that rolls for chance encounters, perhaps my
journey is stopped short because as im moving through the streets a child pickpockets me
or I get blocked by a pedestrian squabble. these should not happen every time but
occasionally. the chance should roll for every movement and it should roll on the table
for the respective area im moving through and stop rolling if an encounter hits."*

That is the wandering-monster check, which every tradition has and this app had in exactly
one place: `rules/gathering.py` rolls it once per foraging expedition, because Ultimate
Wilderness says to. Crossing a city — measured below at two to four hops — rolled nothing
at all. This module is the same check for the other two kinds of movement, and the shape
is deliberately gathering's: bands on a d100, the engine's own hidden dice, and a creature
drawn from the shipped bestiary rather than invented.

THE NUMBERS, and where each comes from.

  Published: "check for encounters four times per day — at dawn, noon, dusk and midnight,
  with a 20% chance of an encounter each time" (Archives of Nethys, GM rules, Step 4:
  Create Random Encounter Tables). That is the road's number and it is used verbatim: a
  watch is six hours, and each watch is a 20% check.

  Measured, for the street: across the 76 settlements the two shipped worlds contain,
  10,792 pairs of places have a route between them and the mean route is **2.726 hops**
  (histogram 1:3144, 2:2954, 3:2824, 4:5338; 40 pairs have no route at all). Rolling the
  published 20% per HOP would interrupt 60% of crossings, which is the thing the source
  itself warns about — "too many random encounters can slow down the progression of your
  plot and can frustrate players". So the per-hop chance is set so that a crossing of
  average length comes to the published 20%:

      1 - 0.8 ** (1 / 2.726) = 0.0786

  Eight percent. One step across the square is 8%, a four-hop city crossing is 28%, and
  the longer way across town is genuinely the riskier one, which is the whole reason the
  check is per movement rather than per journey.

THE STREET TABLE is authored to the temper of the AD&D 1e DMG's city encounters, which is
the oldest published version of this table and still the only one that is mostly *not* a
fight: beggars (and its own rule that alms bring nine more), pickpockets, brawls, and the
watch. Four bands in a hundred are somebody who means harm. At 20% a crossing that is
about one street fight in every 125 times you cross town, which is the "occasionally" the
request asked for and is not a number anybody would have arrived at by feel.

Nobody in either table is invented. The street's people are grounded through `npcs.choose`
against the 7,133 loaded stat blocks, the same door `rules/roster.py` uses; the road's are
drawn from the bestiary by the ground's own biome, a creature and a count whose total XP
spends the party's encounter budget (`rules/encounter_budget.py`, the one budget every
picker spends). A model is never asked who is in the way.

PASSING AND STOPPING (owner's ruling C1, 2026-09-30). "I should be able to go anywhere but
if it would take me through a place the journey through that place should be described and
encounters should roll once for each place and a low chance of encounters stopping the
travel." Until then every hit stopped the walk: replayed on the owner's own save, the
gate → back streets → Velvet Veil walk met something in 23.7% of 300 walks, and every one
of those was a stop. The chance of a meeting is unchanged — one roll per place, at the
measured rate above — and what changed is what most meetings DO:

  passing   told in the hop's line and left behind; nobody is brought into the scene and
            the walk goes on, still rolling for the places after it. The hawker, the
            beggar, the cart in the press, the watch going by a clean (or merely
            suspected) name, travellers on the road, a creature that lets you be.
  stopping  what the code always did: the walk ends at that place and whoever it was is
            there. A squabble blocking the way, a cutpurse, trouble, the watch for a
            WANTED name, a creature that comes at you, weather, and a toll (a toll is a
            decision, pay or go round, and a toll that let you by would be no toll).

Sources. Pathfinder 2e's hexploration rolls one check a day and, when it hits, rolls the
kind: "Harmless" 1–5, "Hazard" 6–7, "Creature" 8–10 (Gamemastery Guide, Random Encounters,
2e.aonprd.com/Rules.aspx?ID=3114) — half of everything met is harmless, which is the shape
here. Necropraxis's "Overloading the encounter die" (necropraxis.com/2014/02/03/
overloading-the-encounter-die/) rolls once per area entered and makes most faces something
other than a fight — a percept, a spoor, a sign that something is near — which is what a
passing meeting is: it happened, it is told, it does not take the turn. And Inform's
*Approaches* (GO TO a known room, walked in one command, stopped only by the rules) is the
walk this all happens on. The target the plan set was "about 8–10% stopping on a 3-hop
walk"; `test_on_the_way.py` measures it over 300 seeded walks.

To land there the street table moved five points from the press to the squabble (press
1–17, squabble 18–42): with the squabble, the cutpurse and trouble stopping a clean name,
39% of hits stop — 8% × 39% = 3.1% a hop, 1 − 0.969³ = 9.1% on three hops; a wanted name,
whom the patrol also stops, 53% of hits and 12.0%. Measured over 300 seeded three-hop
walks (seeds 0–299): 24 stopped, 8.0%, against 66 that met anything (22%); with the old
bands and every meeting a stop, those 66 were all stops. The violence band (trouble, 4 in
100) is untouched. (Over the same seeds the 2-point move gave 7.7% — the low edge of the
plan's target — which is why it is five.)
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import npcs
from . import words as english

# The published road check, unchanged: four a day, 20% each (AoN, Step 4: Create Random
# Encounter Tables). Six hours is a watch, so an eight-hour walking day is one full check
# and part of a second — which is right, because the other sixteen hours are camp and the
# camp has its own machinery in `survival`.
WATCH_HOURS = 6
ROAD_PERCENT = 20

# The street, derived above from the road's number and the measured route length.
STREET_PERCENT = 8

# The bands, low to high, on a d100 rolled only once the check above has already hit.
#   key, hi, who they are (words `npcs.choose` grounds against), how many
STREET = (
    ("press", 17, ("drover", "carter", "laborer"), 1),
    ("squabble", 42, ("commoner", "townsfolk"), 2),
    ("hawker", 58, ("peddler", "merchant", "trader"), 1),
    ("beggar", 72, ("beggar", "commoner"), 1),
    ("patrol", 86, ("guard", "watch"), 2),
    ("cutpurse", 96, ("urchin", "thief", "rogue"), 1),
    ("trouble", 100, ("thug", "bravo", "footpad"), 1),
)

# The road's four bands. Two of them are people or things; two of them are the road
# itself, and both of those were added only once there was something real behind them —
# an authored line with no teeth is worse than no line, which is why the table shipped
# with two bands and a note rather than four and a bluff.
#
#   creature     what the ground actually holds, from the bestiary
#   travellers   people using the same road you are
#   weather      the road turns against you: hours the clock and the body both pay
#   toll         somebody is charging for the crossing, and the coin is the player's to
#                hand over — a `give`, never a deduction the engine makes for them
ROAD = (
    ("creature", 45),
    ("travellers", 75),
    ("weather", 90),
    ("toll", 100),
)

# What weather costs when it stops you: hours spent going nowhere, charged to the body
# like any other hours on the road. Two to five, so it is a lost afternoon and never a
# lost week.
WEATHER_HOURS = "1d4+1"

# What a crossing costs, in copper. A toll is small: the point of it is the decision,
# not the sum.
TOLL_DICE = "2d10+20"

# Creature types that come at you on sight: `gathering`'s, named here rather than imported
# so that changing the foraging table does not silently change what walks up to you on a
# road. What they may cost is `encounter_budget`'s, the one budget every picker spends
# (the per-creature window BELOW, ABOVE = 2, 1 that stood here let two CR 1s at a lone
# first-level PC, 2026-11-13).
AGGRESSIVE = frozenset({"animal", "vermin", "magical beast", "ooze", "plant"})

# What the cutpurse is trying: "Sleight of Hand DC 20 to lift a small object from another
# person", opposed by the mark's Perception (Core Rulebook, Sleight of Hand). The thief
# rolls, the mark rolls, and the coin only moves when the thief wins — there is no flat
# chance anywhere in this.
LIFT_DC = 20
# How much a street thief gets: a handful of small coin, not the purse. Twelve to thirty
# copper, which is a couple of silver — enough to be worth saying and never enough to be
# the reason a character cannot buy armour.
LIFT_DICE = "2d10+10"


@dataclass(frozen=True)
class Meeting:
    """Somebody, or something, between you and where you were going."""

    kind: str
    roll: int
    words: tuple[str, ...] = ()
    count: int = 1
    template: str = ""
    creature: dict | None = None
    aggressive: bool = False
    # Which hop, or which watch, it happened on. The caller stops there.
    after: int = 0
    # A toll's price in copper (`TOLL_DICE`), rolled with the meeting: playtest 2026-11-17
    # #21, asked "How much?", the toll-keeper said "a few silver pieces" — the engine's
    # meeting carried no figure, and `TOLL_DICE` was defined and never rolled.
    price_cp: int = 0
    # A journey's stretches (`road_stretches`, `sea_stretches`): the day it happened on
    # (1 = the first day out), and on a road the hours on the road behind the party when
    # it did, which `hours_walked` reads instead of `after`'s watches.
    day: int = 0
    at_hours: int = 0
    # Who else comes with the people met: (template, count, name) — a caravan's guards.
    also: tuple = ()
    # The name the people met are minted under ("Bandit", "Survivor"), when the table
    # gives one.
    name: str = ""


def _band(table, roll: int) -> str:
    for key, hi, *_ in table:
        if roll <= hi:
            return key
    return table[-1][0]


# The bands a place's danger moves (`rules/volatility.py`, owner 2026-11-13: "monsters/
# bandits/catastrophe"). The street's thieves and its trouble are the bandits; the road's
# creature is the monster and its weather the catastrophe. The rest — the press, the
# hawker, the watch, travellers, a toll — are how busy a place is, not how dangerous.
STREET_DANGER = frozenset({"cutpurse", "trouble"})
ROAD_DANGER = frozenset({"creature", "weather"})
# (The journey table's own danger bands are marked in content/rules/journey-events.json.)
# The meetings whose count the encounter budget set (`encounter_budget.choose` for a
# creature, `most_of` for the watch): the engine marks who they bring as priced.
PRICED = frozenset({"creature", "patrol", "bandits"})


def _weighed(table, danger: float, hostile) -> tuple[list, float]:
    """The table with its hostile bands' widths multiplied by `danger`, and its new total
    out of the old hundred. The check's chance is multiplied by the same total, so each
    hostile band's own chance moves by exactly `danger` and every other band's stays as
    it was. At 1.0 it is the table unchanged, to the roll."""
    out, lo, top = [], 0, 0.0
    for key, hi, *_ in table:
        top += (hi - lo) * (float(danger) if key in hostile else 1.0)
        lo = hi
        out.append((key, top))
    return out, top


def _weighed_band(table, top: float, roll: int) -> str:
    return _band(table, roll * top / 100)


def street(dice, level: int = 1, *, apl: int | None = None,
           danger: float = 1.0) -> Meeting | None:
    """One hop of a town. None most of the time, which is the point.

    Two rolls and not one: the check decides *whether*, the table decides *what*. Kept
    apart because they answer to different sources — the chance is derived from a
    published rate and a measurement, and the table is authored — and a single d100 with
    the quiet band at the bottom would have tangled them into one number nobody could
    argue with separately.

    `danger` is the place's (`volatility.scale`, against a town's settled default): it
    moves the cutpurse and the trouble, nobody else (`_weighed`).
    """
    table, top = _weighed(STREET, danger, STREET_DANGER)
    if dice.roll("1d100", label="the street",
                 visibility="hidden").total > STREET_PERCENT * top / 100:
        return None
    r = dice.roll("1d100", label="who is in the way", visibility="hidden").total
    kind = _weighed_band(table, top, r)
    row = next(x for x in STREET if x[0] == kind)
    got = npcs.choose(list(row[2]), max(1, int(level or 1))) or {}
    count = row[3]
    if kind == "patrol":
        # The watch is the one band that turns into a fight (a wanted name), and two of
        # them were the measured death: two CR 1 guards at a lone first-level PC, an
        # 800 XP encounter, CR 3 against an APL of -1 (2026-11-13). Priced as a guard's
        # fight may be (`encounter_budget.MIX["guarded"]`), never fewer than one.
        from . import bestiary
        from . import encounter_budget as eb

        party = eb.apl([level]) if apl is None else int(apl)
        each = eb.xp_of(bestiary.lookup(str(got.get("id") or "")) or got)
        hard = dice.roll("1d100", label="how hard the watch is", visibility="hidden").total
        count = eb.most_of(each, count, party, hard, kind="guarded")
    return Meeting(kind=kind, roll=r, words=row[2], count=count,
                   template=str(got.get("id") or "guildhand"),
                   aggressive=(kind == "trouble"))


def road(dice, hours: int, biome: str, level: int = 1, *,
         minutes: int | None = None, apl: int | None = None,
         danger: float = 1.0, climates=()) -> Meeting | None:
    """The march, checked once a watch until something happens or the road runs out.

    Stops rolling at the first hit, as asked, which is also what the published procedure
    does with a day's four checks in practice: the party is no longer travelling.

    `minutes` is a step shorter than an hour — a half-mile hop between the outskirts and
    the fields (`rules/outskirts.py`) — checked at its share of a watch, never less than
    one in a hundred.

    `danger` is the ground's (`volatility.scale`): it moves the creature and the weather,
    never the travellers or a toll (`_weighed`).
    """
    table, top = _weighed(ROAD, danger, ROAD_DANGER)
    # A part-watch gets a part-share of the check, pro rata. The alternative — rounding
    # every stub of a walk up to a whole watch — makes stepping outside the walls for an
    # hour as dangerous as a dawn-to-noon march, and that step is the most common move
    # in the game: `_op_travel` charges exactly one hour for it.
    if minutes is not None:
        shares = [max(1, round(ROAD_PERCENT * max(0, int(minutes))
                               / (WATCH_HOURS * 60)))]
    else:
        full, rest = divmod(max(0, int(hours)), WATCH_HOURS)
        shares = [ROAD_PERCENT] * full
        if rest or not full:
            shares.append(max(1, round(ROAD_PERCENT * (rest or int(hours)) / WATCH_HOURS)))
    for w, chance in enumerate(shares, start=1):
        if dice.roll("1d100", label="the road",
                     visibility="hidden").total > chance * top / 100:
            continue
        r = dice.roll("1d100", label="what is on the road", visibility="hidden").total
        kind = _weighed_band(table, top, r)
        if kind == "creature":
            got = _the_land(dice, biome, level, apl, climates=climates)
            if got is not None:
                row = got.row
                return Meeting(kind="creature", roll=r, creature=row,
                               template=str(row.get("id") or ""),
                               count=got.count, after=w,
                               aggressive=row.get("creature_type") in AGGRESSIVE)
            # Ground the book does not stock still has a road through it, and the
            # check HIT: what is met is other travellers, never a None that would
            # make a hit say nothing (`test_ground_the_book_does_not_stock_is_not_
            # silently_empty`). This comment said the opposite until 2026-09-23.
            kind = "travellers"
        if kind == "weather":
            # Nobody arrives. The road itself is the meeting, so no template is drawn
            # and the caller brings nobody in.
            return Meeting(kind="weather", roll=r, count=0, after=w)
        if kind == "toll":
            got = npcs.choose(["toll", "guard", "warden"],
                              max(1, int(level or 1))) or {}
            price = dice.roll(TOLL_DICE, label="the toll", visibility="hidden").total
            return Meeting(kind="toll", roll=r, words=("toll-keeper", "warden"),
                           count=1, template=str(got.get("id") or "guildhand"), after=w,
                           price_cp=price)
        got = npcs.choose(["merchant", "guard", "traveler"],
                          max(1, int(level or 1))) or {}
        return Meeting(kind="travellers", roll=r, words=("merchant", "guard"), count=2,
                       template=str(got.get("id") or "guildhand"), after=w)
    return None


def night(dice, hours: int, biome: str, level: int = 1, *,
          scale: float = 1.0, apl: int | None = None,
          danger: float = 1.0, climates=()) -> Meeting | None:
    """The camp's check, watch by watch over the hours slept: the road's own procedure
    ("four times per day ... with a 20% chance of an encounter each time"), because a
    night in the open is the sixteen hours this module's road check leaves to the camp.

    Asked for 2026-10-01 — "a tent should decrease the chance of being attacked in my
    sleep" — and until then there was nothing to decrease: `rest` rolled no check at all,
    so a night on the open ground was as safe as one in the inn. `scale` is what the
    camp's gear multiplies each watch's chance by (a tent's row in content/rules/
    gear.json: one half), never below one in a hundred; `danger` is the ground's
    (`volatility.scale`), on top of it — a tent halves a lawless night, it does not
    make it a calm one.

    Only the creature band is drawn at night. Travellers, a toll and the weather are the
    road's: nobody collects a toll at a sleeping camp, and what the weather does to a
    sleeper is the cold rule's. A watch that hits on ground the bestiary does not stock
    meets nothing — a quiet night, not travellers in the dark."""
    full, rest = divmod(max(0, int(hours)), WATCH_HOURS)
    shares = [ROAD_PERCENT] * full
    if rest or not full:
        shares.append(max(1, round(ROAD_PERCENT * (rest or int(hours)) / WATCH_HOURS)))
    shares = [max(1, round(s * float(scale) * float(danger))) for s in shares]
    for w, chance in enumerate(shares, start=1):
        if dice.roll("1d100", label="the night", visibility="hidden").total > chance:
            continue
        got = _the_land(dice, biome, level, apl, climates=climates)
        if got is None:
            return None
        row = got.row
        return Meeting(kind="creature", roll=chance, creature=row,
                       template=str(row.get("id") or ""), count=got.count, after=w,
                       aggressive=row.get("creature_type") in AGGRESSIVE)
    return None


# --- the sea -----------------------------------------------------------------------------
#
# A day at sea, checked once (`Engine._sail`, after the weather), researched 2026-11-13.
# Superseded 2026-11-16 by the journey table (`sea_stretches`, content/rules/
# journey-events.json); the reasoning stands, and SEA_PERCENT is still the cruise's rate:
#
#   How often. Ultimate Wilderness p.127 (AoN Rules ID 2388) checks the land four times a
#   day at 20%; no Pathfinder 1e book I could read prints a rate for open water (the
#   Skull & Shackles volumes and 3.5's Stormwrack could not be read, and are not claimed).
#   Pathfinder 2e's Gamemastery Guide rolls one check a DAY of travel and, on a hit, the
#   kind: harmless 1-5, hazard 6-7, creature 8-10 (2e.aonprd.com Rules ID 3114). Here: one
#   check a day at the published 20% — a ship keeps one course on empty water, and a road's
#   four checks would put something on most days of every crossing.
#
#   What. The Bestiary's Ocean table (Bestiary pp.324-327, legacy.aonprd.com/bestiary/
#   encounterTables.html) is creatures only, sharks to a kraken, so the creature band draws
#   from the bestiary by the same budget the road spends. Ships on the water are the older
#   tables' (AD&D's salt-water surface tables list merchant and pirate men among the
#   monsters, 1eonline.info/6mm2/aret.htm, unsourced to a page); their widths here are the
#   app's, shaped to 2e's half-harmless split: half the hits are a sail that passes.
#
#   merchant   a trader on her own course: hailed, passed               (harmless)
#   naval      a warship on patrol looks her over and lets her go        (harmless)
#   pirates    a sail that comes about to close: the ship-to-ship bands  (danger)
#   creature   something out of the water, budgeted (wandering)          (danger)
#
# The two danger bands move with the waters' volatility (`_weighed`), the merchant and the
# patrol never do: a lawless sea is not busier, it is worse.
SEA_PERCENT = ROAD_PERCENT

# What the open sea stocks: a creature whose own Environment line names salt water. The
# bestiary's `water` biome is fresh and salt together (an otter, a poison frog, a kappa),
# and a river-boat's creatures have no business at a ship's rail in mid-ocean.
_SALT = re.compile(r"\b(oceans?|seas?|saltwater)\b")
_FRESH_ONLY = re.compile(r"\b(fresh ?water|plane of)\b")
# "Aquatic" alone is the book's water terrain, salt or fresh: the dragon turtle's
# "temperate aquatic" and the elasmosaurus's "warm aquatic" are the sea's, the poison
# frog's "warm marshes and aquatic" is a pond's. Named beside inland water, it is inland.
_AQUATIC = re.compile(r"\baquatic\b")
_INLAND = re.compile(r"\b(marsh(?:es)?|swamps?|lakes?|rivers?|ponds?)\b")
# A swim speed in the stat block's movement line ("10 ft., swim 40 ft.").
_SWIMS = re.compile(r"\bswim\s+\d")


def open_water(row: dict) -> bool:
    """Whether a creature can be met at sea (owner ruling 2026-11-21: "at sea, only
    aquatic creatures and ships"): its Environment line puts it in salt water (an ocean
    or sea, or "aquatic" with no inland water beside it), AND its body is in the water:
    a swim speed or the aquatic subtype. Either half alone is wrong, measured on the
    shipped book: by the line alone the living mirage ("any deserts or oceans", fly 20
    ft., no swim) was one of the 74 creatures the sea could draw; by the body alone,
    every otter, frog and crocodile with a swim speed would be."""
    env = str(row.get("environment") or "").lower()
    if _FRESH_ONLY.search(env):
        return False
    salt = bool(_SALT.search(env)) or (bool(_AQUATIC.search(env))
                                        and not _INLAND.search(env))
    moves = " ".join(str(row.get(k) or "") for k in ("speed_note", "speed")).lower()
    body = bool(_SWIMS.search(moves)) or "aquatic" in str(row.get("subtype") or "").lower()
    return salt and body


# Sizes a creature may be and still come at a Medium traveller on its own deck: the same
# size or bigger. Playtest 2026-11-15 #89: a Small penguin (bite 1d3-1, CR 1/3) came up
# at the rail and bit at a human aboard a sailing ship. A swarm is many and keeps its bite.
# shortcut: Medium is assumed for the party; a Small party would want its own size here.
_COMES_AT_YOU = ("medium", "large", "huge", "gargantuan", "colossal")


def comes_at_you(row: dict) -> bool:
    """Whether a creature met on the water comes at the party (the road's aggressive
    types, `AGGRESSIVE`), or only surfaces and looks. A beast smaller than the people it
    meets does not pick a fight with them: the app's temperament rule, read off the stat
    block's own size and subtype, never its name."""
    if row.get("creature_type") not in AGGRESSIVE:
        return False
    return (str(row.get("size") or "medium").lower() in _COMES_AT_YOU
            or "swarm" in str(row.get("subtype") or "").lower())


def in_climate(row: dict, climates) -> bool:
    """Whether a creature lives in waters of this climate: its stat block's `climates`
    (parsed from its Environment line, `biomes.parse_environment`) meet the waters', or
    either is unrestricted (empty). #89: a penguin ("cold oceans") was met on a crossing.
    The one test is `bestiary.in_climate`, which every wild draw now uses."""
    from . import bestiary

    return bestiary.in_climate(row, climates)


# --- the long way: a journey in stretches ------------------------------------------------
#
# The owner, 2026-11-16: "I dont want it to go day by day when travel could be a month long
# but instead every few days you can roll an event on the ship either an attack or you see
# an island and a crew member wants to stop, someone spots a wreck or a survivor on the
# water ... this concept i believe is applied to over land travel". So a journey of days is
# cut into stretches of `stretch_days` (content/rules/journey-events.json); each stretch
# rolls ONE check, a quiet stretch passes in a line, and a hit stops the journey on a day
# inside the stretch (a hidden die) with an event off the table, which the engine makes a
# real scene. Researched 2026-11-16, and what each tradition kept and dropped:
#
#   Oregon Trail. R. Philip Bouchard's 1985 MECC design (philipbouchard.com/oregon-trail/
#   imagining-design.html) ran the trail on its own with a status line, and stopped only for
#   landmarks and serious events; he measured and REJECTED both halting every day ("150
#   halts in a typical 5-month journey") and halting every fifty miles or four days. The
#   1971 original's two-week turns were dropped too. That is this design: no halt without
#   an event, and the quiet days told in one line.
#   The One Ring 2e. The Guide's marching test sets how far the company gets before the
#   next event: 2 hexes (a day each) on a failure in spring and summer, 3 on a success,
#   and every event is a scene with a role's roll (summaries: rancourt.substack.com/p/a-
#   survey-of-overland-travel; theroleplayersguild.com/articles/the-one-ring-rpg/journeys-
#   travel). 1e's per-stretch fatigue tests were dropped for the seven-event table
#   (mephitjamesblog.wordpress.com/2022/05/10/the-one-ring-2e-part-two/). Three days a
#   stretch is TOR 2e's successful march; unlike TOR, a stretch may pass with nothing.
#   Pathfinder 1e. Ultimate Wilderness p.127 (aonprd Rules ID 2388) checks four times a day
#   at 20% and says "limit random encounters to one per day", and "a short table of a half
#   dozen or so potential encounters is enough". Its rate on a fortnight's voyage is an
#   event most days, which is the tedium asked away; it stays the rate for the hops round
#   a town (`road`) and a ship hunting sails (`Engine._cruise`).
#   The Angry GM's "Tension on the Road" rolls a day's pool once at dawn and places the
#   complication himself, having abandoned his first per-segment Time Pool as "clunky";
#   Knave 2e's six hazard rolls a day were measured at 127 rolls for one trip and called
#   "so heavy" (rancourt.substack.com/p/analysis-knave-2e). Hence one roll a stretch.
#   FTL makes every beacon an event, and keeps its empty ones honest by the rebel fleet's
#   advance (fan wiki; the developers' own view could not be sourced). Sunless Sea's
#   real-time voyages drained fuel and supplies by the second; Failbetter called its death
#   rules "too punishing" and gave Sunless Skies more frequent discoveries for "little
#   downtime" (failbettergames.com/news/sunless-sea-vs-sunless-skies-death-legacies-and-
#   repetition). Skull & Shackles' sea encounter rate could not be read and is not claimed.
#
# The 40% a stretch is the app's: a three-week passage (the floor since 2026-11-21) is seven
# stretches, so it meets one thing (a voyage stops at the first) on all but 0.6^7 = 3% of
# them; a fortnight's, five, passed clean 8% of the time; the shortest road (three days)
# is one stretch, 40%. Most bands are scenes and not fights (TOR's seven events are all one
# hero's roll, PF2e's GMG splits hits half harmless).
_EVENTS: dict | None = None
# The voyage bands `Engine._voyage_scene` makes into scenes (the rest are the older sea
# table's ships and creatures, and the weather).
VOYAGE_SCENES = frozenset({"island", "wreck", "survivor", "stowaway", "sickness", "mutiny"})


def events() -> dict:
    """content/rules/journey-events.json, read once."""
    global _EVENTS
    if _EVENTS is None:
        import json
        from pathlib import Path

        from django.conf import settings

        path = Path(settings.BASE_DIR) / "content" / "rules" / "journey-events.json"
        _EVENTS = json.loads(path.read_text(encoding="utf-8"))
    return _EVENTS


def stretches(days: int, every: int | None = None) -> list[int]:
    """A journey of `days` cut into stretches: 14 days at 3 is [3, 3, 3, 3, 2]."""
    every = max(1, int(every or events()["stretch_days"]))
    days = max(0, int(days))
    out = [every] * (days // every)
    if days % every:
        out.append(days % every)
    return out


def _bands(table: str, danger: float, waters: str = "") -> tuple[list, float]:
    """The table's bands as (kind, cumulative weight) with the danger bands widened by
    `danger`, and the chance multiplier the widening adds (`_weighed`'s shape: each danger
    band's own chance moves by exactly `danger`, every other band's stays). `waters`
    keeps only the sea bands that happen on that water."""
    rows = [b for b in events()[table]["bands"]
            if not waters or waters in (b.get("waters") or (waters,))]
    base = sum(int(b["weight"]) for b in events()[table]["bands"])
    out, top = [], 0.0
    for b in rows:
        top += int(b["weight"]) * (float(danger) if b.get("danger") else 1.0)
        out.append((b["kind"], top))
    return out, top / max(1, base)


def _event_day(dice, days: int, chance: float, every: int | None = None,
               label: str = "the road") -> int:
    """The day (1 = the first day out) the first event of a journey falls on, or 0 for a
    journey with none. One hidden check a stretch, its chance pro rata for a short last
    stretch; on a hit a hidden die picks the day inside it. `label` is the hops' own
    ("the road", "the sea"): one name for one kind of check, whatever its span."""
    from .gathering import pick_index

    every = max(1, int(every or events()["stretch_days"]))
    gone = 0
    for span in stretches(days, every):
        if dice.roll("1d100", label=label,
                     visibility="hidden").total > chance * span / every:
            gone += span
            continue
        return gone + 1 + pick_index(dice, span, "which day of it")
    return 0


def _pick_band(dice, bands: list, label: str) -> tuple[str, int]:
    r = dice.roll("1d100", label=label, visibility="hidden").total
    want = r * bands[-1][1] / 100
    return next((k for k, hi in bands if want <= hi), bands[-1][0]), r


def _people(dice, kind: str, level: int, apl: int | None) -> dict:
    """The table's people for a band: a codex template, how many, and their name."""
    row = events()["people"][kind]
    got = npcs.choose(list(row["words"]), max(1, int(level or 1))) or {}
    count = int(row.get("count", 1))
    if kind == "bandits":
        # Priced as a road's wandering fight may be, never fewer than one: the patrol's
        # rule (`street`), since three CR 1 bandits at a lone first-level PC is the
        # 2026-11-13 measured death again.
        from . import bestiary
        from . import encounter_budget as eb

        party = eb.apl([level]) if apl is None else int(apl)
        each = eb.xp_of(bestiary.lookup(str(got.get("id") or "")) or got)
        hard = dice.roll("1d100", label="how hard the bandits are", visibility="hidden").total
        count = eb.most_of(each, count, party, hard)
    also = ()
    if row.get("guards"):
        g = row["guards"]
        guard = npcs.choose(list(g["words"]), max(1, int(level or 1))) or {}
        also = ((str(guard.get("id") or "guildhand"), int(g.get("count", 1)),
                 str(g.get("name") or "")),)
    return {"template": str(got.get("id") or "guildhand"), "count": max(1, count),
            "name": str(row.get("name") or ""), "words": tuple(row["words"]), "also": also}


def road_stretches(dice, hours: int, biome: str, level: int = 1, *,
                   apl: int | None = None, danger: float = 1.0,
                   climates=()) -> Meeting | None:
    """A road of `hours` on the road (eight a day, `journey.HOURS_PER_DAY`) in stretches:
    None for a quiet road, else the first thing met, its `at_hours` the hours walked when
    it was (midday of the day the die picked, never past the road's end)."""
    from . import journey as journey_mod

    per_day = journey_mod.HOURS_PER_DAY
    days = max(1, -(-max(1, int(hours)) // per_day))
    bands, top = _bands("road", danger)
    day = _event_day(dice, days, events()["road"]["percent"] * top)
    if not day:
        return None
    kind, r = _pick_band(dice, bands, "what is on the road")
    at = min(int(hours), (day - 1) * per_day + per_day // 2)
    level = max(1, int(level or 1))
    if kind == "creature":
        got = _the_land(dice, biome, level, apl, climates=climates)
        if got is not None:
            row = got.row
            return Meeting(kind="creature", roll=r, creature=row,
                           template=str(row.get("id") or ""), count=got.count,
                           aggressive=row.get("creature_type") in AGGRESSIVE,
                           day=day, at_hours=max(1, at))
        kind = "travellers"         # ground the book does not stock still has a road
    if kind in ("weather", "ruin", "bridge"):
        return Meeting(kind=kind, roll=r, count=0, day=day, at_hours=max(1, at))
    if kind == "toll":
        got = npcs.choose(["toll", "guard", "warden"], level) or {}
        # Its price rolled with it, as `road`'s is (playtest 2026-11-17 #21).
        price = dice.roll(TOLL_DICE, label="the toll", visibility="hidden").total
        return Meeting(kind="toll", roll=r, words=("toll-keeper", "warden"), count=1,
                       template=str(got.get("id") or "guildhand"), day=day,
                       at_hours=max(1, at), price_cp=price)
    if kind in ("bandits", "caravan"):
        p = _people(dice, kind, level, apl)
        return Meeting(kind=kind, roll=r, words=p["words"], count=p["count"],
                       template=p["template"], also=p["also"], name=p["name"],
                       aggressive=(kind == "bandits"), day=day, at_hours=max(1, at))
    got = npcs.choose(["merchant", "guard", "traveler"], level) or {}
    return Meeting(kind="travellers", roll=r, words=("merchant", "guard"), count=2,
                   template=str(got.get("id") or "guildhand"), day=day,
                   at_hours=max(1, at))


def sea_stretches(dice, days: int, level: int = 1, *, apl: int | None = None,
                  danger: float = 1.0, climates=(), river: bool = False,
                  every: int | None = None, percent: float | None = None
                  ) -> Meeting | None:
    """A passage of `days` in stretches (or, with `every=1` and `percent`, a ship hunting
    sails day by day, `Engine._cruise`): None for a quiet one, else the first thing met,
    its `day` the day out it was met on."""
    bands, top = _bands("sea", danger, "river" if river else "sea")
    if not bands:
        return None
    chance = (events()["sea"]["percent"] if percent is None else float(percent)) * top
    day = _event_day(dice, days, chance, every, label="the sea")
    if not day:
        return None
    kind, r = _pick_band(dice, bands, "what is on the water")
    met = _sea_meeting(dice, kind, r, max(1, int(level or 1)), apl, climates)
    return Meeting(**{**met.__dict__, "day": day})


def _sea_meeting(dice, kind: str, r: int, level: int, apl, climates) -> Meeting:
    if kind == "creature":
        got = _the_land(dice, "water", level, apl, keep=open_water, climates=climates)
        if got is not None:
            row = got.row
            return Meeting(kind="creature", roll=r, creature=row,
                           template=str(row.get("id") or ""), count=got.count,
                           aggressive=comes_at_you(row))
        kind = "merchant"           # a sea the book stocks nothing for still has ships
    if kind == "pirates":
        got = npcs.choose(["pirate", "sailor"], level) or {}
        return Meeting(kind="pirates", roll=r, words=("pirate",), count=0,
                       template=str(got.get("id") or "thug"), aggressive=True)
    if kind in ("survivor", "stowaway"):
        p = _people(dice, kind, level, apl)
        return Meeting(kind=kind, roll=r, words=p["words"], count=p["count"],
                       template=p["template"], name=p["name"])
    return Meeting(kind=kind, roll=r, count=0)


def _the_land(dice, biome: str, level: int, apl: int | None, keep=None, climates=()):
    """What the ground holds, at the party's budget (`encounter_budget.choose`): a creature
    and how many, or None for ground that stocks nothing the party could fairly meet.

    `apl` is the party's (`encounter_budget.party_apl`); without it the walker is taken to
    be alone at `level`, which is the cautious answer — a lone PC's APL is the lowest one.
    Only the ground's own creatures (`bestiary.ground_stated`), never an adventure's named
    somebody whose ground was guessed for them. `keep` narrows the rows further (the sea's
    `open_water`), and `climates` last (`bestiary.of_the_climate`, the land's bands)."""
    from . import bestiary
    from . import encounter_budget as eb
    from .gathering import pick_index

    party = eb.apl([level]) if apl is None else int(apl)
    rows = [x for x in bestiary.search(biome=biome, cr_max=eb.highest_cr(party),
                                       stated=True, limit=5000)
            if x.get("cr_value") is not None and (keep is None or keep(x))]
    rows = bestiary.of_the_climate(rows, climates)
    if not rows:
        return None
    hard = dice.roll("1d100", label="how hard it is", visibility="hidden").total
    # `pick_index`: one of one is not rolled ("1d1" is refused notation).
    return eb.choose(rows, party, hard, lambda n: pick_index(dice, n, "what lives out here"))


def brawl_on(scene) -> bool:
    """Whether a street brawl is on at the party's place, or was just won there with its
    winner still up (`Engine._start_brawl`'s `bond.brawling`, `bond.won-a-brawl`): the
    reader's door asks this before its closed question (`acts_to_ops.brawl_spoken`)."""
    from . import states

    at = str(getattr(scene, "at", "") or "")
    return any(str((e.payload or {}).get("at") or "") == at
               for a in (getattr(scene, "actors", {}) or {}).values() if not a.is_down
               for e in a.effects
               if states.BRAWLING in (e.tags or ()) or states.WON_A_BRAWL in (e.tags or ()))


def walk_cut(scene, actor=None) -> dict | None:
    """The walk `actor` (the player by default) still means to finish from where they
    stand — {"to", "name", "at", "by", "kind"} — read off their `states.MAKING_FOR`
    effect (granted by `Engine._mark_the_walk_cut`), or None. Only from the place it was
    cut at: a walker who has gone anywhere since has lifted it, and a save loaded
    elsewhere does not resume a walk from somewhere they are not."""
    from . import states

    if actor is None and scene is not None and hasattr(scene, "pc"):
        actor = scene.pc()
    if actor is None or scene is None:
        return None
    for e in getattr(actor, "effects", ()) or ():
        if e.source == states.MAKING_FOR_SOURCE and states.MAKING_FOR in (e.tags or ()):
            pay = dict(e.payload or {})
            if pay.get("at") == getattr(scene, "at", None) and pay.get("to"):
                return pay
    return None


def hours_walked(meeting: "Meeting | None", hours: int) -> int:
    """How far along the road the party got before it stopped.

    A watch is six hours and the check is made at its end, so a hit on watch two is
    twelve hours of road behind them — capped at the whole journey, since the last watch
    of a march is usually a part-watch.
    """
    if meeting is not None and meeting.at_hours:
        return min(int(hours), int(meeting.at_hours))
    if meeting is None or not meeting.after:
        return int(hours)
    return min(int(hours), int(meeting.after) * WATCH_HOURS)


# Why each kind of stop is a stop, in a clause. Said beside who it was (`describe`'s
# `who`), because a tell that says only "You get no further" left the prose free to turn
# the stop into scenery: on 2026-09-28 the patrol that stopped Bobby at the way in came
# back as "the watchmen are making their rounds" (docs/playtest-2026-09-28.md, 16).
WHY = {
    "press": "the cart is across the way and will not shift",
    # The two named ARE the fight, said in so many words: "Met there by the commoner and
    # the second commoner: the crowd round them will not part" became "a commoner and a
    # second commoner stand among the spectators" (playtest 2026-11-27, turn 22).
    "squabble": "they are the two going at each other, and the crowd round them will "
                "not part",
    "hawker": "they want a sale out of you",
    "beggar": "they want alms",
    "patrol": "they are looking at faces, yours among them",
    "cutpurse": "they want your purse",
    "trouble": "they were waiting for somebody, and you will do",
    "travellers": "they have stopped where you are",
    "toll": "they want paying before you pass",
    "creature": "it is in the way",
    "bandits": "they want what you carry",
    "caravan": "their wagons are drawn up across the road",
}


def _names(who) -> str:
    who = [str(w) for w in (who or ()) if str(w)]
    if len(who) <= 1:
        return "".join(who)
    return ", ".join(who[:-1]) + " and " + who[-1]


# The kinds that are told and left behind (owner's ruling C1; the module docstring says
# why each side is where it is). The patrol and the creature are each one or the other by
# what the engine knows: the warrant, and whether the creature is one that comes at you.
PASSING = frozenset({"press", "hawker", "beggar", "travellers"})


def stops(meeting: Meeting, law: str = "") -> bool:
    """Does this meeting end the walk where it happened? `law` is the town's standing
    with the walker (`states.standing_with_the_law`): only a WANTED name is stopped by
    the watch; a suspected one is looked at twice and let by, as at the gate."""
    if meeting.kind == "patrol":
        return law == "wanted"
    if meeting.kind == "creature":
        return bool(meeting.aggressive)
    return meeting.kind not in PASSING


def _of_them(n: int) -> str:
    """" two of them," — the watch's number as the sentence says it."""
    from .openings import _NUMBER_WORDS

    n = max(1, int(n or 1))
    return " one of them alone," if n == 1 else f" {_NUMBER_WORDS.get(n, 'several')} of them,"


def _looker(n: int) -> str:
    return "One of them" if int(n or 1) > 1 else "The watchman"


def _creatures(meeting: Meeting) -> tuple[str, bool]:
    """"a wolf" or "two wolves", and whether it is more than one: the budget may send a
    group (`encounter_budget.choose`), and a tell that said one would be a number the
    narrator was told wrong."""
    from . import bestiary
    from .openings import group_phrase

    name = bestiary.kind_word(meeting.creature) or "something"
    n = max(1, int(meeting.count or 1))
    if n == 1:
        return f"{english.article(name)} {name}", False
    return group_phrase(name, n), True


def passing(meeting: Meeting, where: str = "", law: str = "") -> str:
    """The sentence for a meeting the walk goes on through, said as part of that hop.

    In the engine's voice and naming nobody, like the stopping sentences: nobody is
    brought into the scene for it, so there is nobody to name, and the narrator is told
    in so many words that the walk went on — "you walk on" — so the prose cannot make it
    the stop it is not."""
    at = f"At {where}, " if where else ""
    if meeting.kind == "press":
        lead = "a cart is across the way and a drover is arguing with it"
        tail = "you squeeze past it and walk on"
    elif meeting.kind == "hawker":
        lead = "somebody decides you are buying and walks beside you a while"
        tail = "they give up, and you walk on"
    elif meeting.kind == "beggar":
        # Said plainly: playtest 2026-11-17b #28, "a hand comes out, and the mouth above
        # it knows your face is new; you are past it before the asking is done" named no
        # beggar and no alms, and the page made it "a hand reaches out to greet you, but
        # you pass the question before it can be finished". A tell is a fact to dress.
        lead = "a beggar holds out a hand for a coin, seeing a stranger's face"
        tail = "you walk on past before the begging is done"
    elif meeting.kind == "patrol":
        lead = f"the watch comes by,{_of_them(meeting.count)} looking at faces"
        tail = (f"{_looker(meeting.count).lower()} looks at yours twice, and lets you go on"
                if law == "suspected" else "they go on their way, and so do you")
    elif meeting.kind == "travellers":
        lead = "there are others on the road"
        tail = "you pass them, and walk on"
    elif meeting.kind == "creature" and meeting.creature:
        who, many = _creatures(meeting)
        lead = f"{who} {'are' if many else 'is'} near the way"
        tail = f"{'they let' if many else 'it lets'} you pass, and you walk on"
    else:
        return ""
    sentence = f"{at}{lead}; {tail}."
    return sentence[:1].upper() + sentence[1:]


# The stop's last words, said only where the walk was cut short. A meeting on the LAST hop
# happened at the destination, and "You get no further" there told the player they had
# not arrived where they had: 24 of the 71 stops in the item-9 replay (300 walks to the
# Velvet Veil) fell on that last hop.
NO_FURTHER = " You get no further."


def describe(meeting: Meeting, where: str = "", law: str = "", who=(),
             arrived: bool = False) -> str:
    """The tell's clause: what stopped you, and — when the caller knows them — who.

    `who` is the names of the people the engine just brought in for this meeting. With
    them the tell ends "Stopped by Guard and second Guard: they are looking at faces", so
    a stop names who and why and cannot be read as background.

    `arrived` is a meeting at the place the walk was going to: it is said, and who is
    there is said, but nobody was stopped from getting anywhere.
    """
    said = _describe(meeting, where, law)
    if arrived and said.endswith(NO_FURTHER):
        said = said[:-len(NO_FURTHER)]
    names = _names(who)
    if said and names and meeting.kind in WHY:
        said += (f" Met there by {names}: {WHY[meeting.kind]}." if arrived else
                 f" Stopped by {names}: {WHY[meeting.kind]}.")
    return said


def _describe(meeting: Meeting, where: str = "", law: str = "") -> str:
    """The tell's clause: what stopped you, in the engine's own voice.

    `law` is what this town's watch holds against the player (`states.standing_with_the_law`),
    and only the patrol band reads it: a warrant changes what meeting the watch IS.

    The people are named as what they are and not by name — the engine has just created
    them and the narrator is the one who gets to introduce them. What this sentence owes
    the player is the mechanical fact: the walk ended here, and this is why.
    """
    at = f" at {where}" if where else ""
    if meeting.kind == "press":
        return (f"The way is blocked{at}: a cart across the road and a drover arguing "
                f"with it. You get no further.")
    if meeting.kind == "squabble":
        return (f"Two of them are going at each other in the middle of the road{at}, and "
                f"the crowd has stopped to watch. You get no further.")
    if meeting.kind == "hawker":
        return (f"Somebody has decided you are buying{at} and has stepped into your "
                f"path to prove it. You get no further.")
    if meeting.kind == "beggar":
        return (f"A hand comes out{at}, and the mouth above it knows your face is new. "
                f"You get no further.")
    if meeting.kind == "patrol":
        # The watch reads the warrant, which is the one thing this band was missing when
        # it shipped: a wanted character met the patrol, was told they were looking at
        # faces, and nothing followed. The gate is still where a warrant is ENFORCED
        # (docs/wanted.md, reader one) — this is the second reader, and what it adds is
        # that the street stops being safe once your name is on the list.
        # How many is the engine's (`street`'s budget), and the sentence says that many.
        them = _of_them(meeting.count)
        if law == "wanted":
            return (f"The watch comes down the road{at},{them} looking at faces "
                    f"— and they have yours. They are coming straight for you.")
        if law == "suspected":
            return (f"The watch comes down the road{at},{them} looking at faces. "
                    f"{_looker(meeting.count)} looks at yours twice. You get no further.")
        return (f"The watch comes down the road{at},{them} looking at faces. "
                f"You get no further.")
    if meeting.kind == "cutpurse":
        return f"Somebody comes in hard against your side{at}."
    if meeting.kind == "trouble":
        return (f"Somebody has been waiting for somebody, and you will do{at}. "
                f"You get no further.")
    if meeting.kind == "creature" and meeting.creature:
        who, many = _creatures(meeting)
        on = f"{who} {'are' if many else 'is'} on it, and {'they have' if many else 'it has'}"
        return (f"The road is not empty: {on} seen you." if meeting.aggressive else
                f"The road is not empty: {on} not moved.")
    if meeting.kind == "travellers":
        return "There are others on this road, and they have stopped where you are."
    if meeting.kind == "weather":
        return ("The road turns against you — there is no walking through this. You "
                "get off it and wait.")
    if meeting.kind == "toll":
        return ("Somebody is charging for this crossing, and they are standing in the "
                "middle of it. Pay them or find another way.")
    # The journey table's own bands (content/rules/journey-events.json).
    if meeting.kind == "bandits":
        return ("Somebody steps out onto the road ahead with a blade out, and more come "
                "out of cover behind: bandits, and they have seen you.")
    if meeting.kind == "caravan":
        return ("A merchant caravan has stopped on the road ahead, its wagons drawn up "
                "and its guards watching the verges.")
    if meeting.kind == "ruin":
        return ("Off the road stands a ruin: broken walls, and a way in. Go into the "
                "ruins, or walk on.")
    if meeting.kind == "bridge":
        detour = int(events().get("bridge_detour_hours", 8))
        return (f"The bridge ahead is down, its timbers in the water. The long way round "
                f"costs {'a day' if detour >= 8 else f'{detour} hours'} more on the road; "
                f"or find a way across.")
    return ""


def quiet_days(days: int, start: str, *, sea: bool = False, further: bool = False) -> str:
    """ "Eleven quiet days out of Mirabalos" — the stretch of a journey nothing happened
    on, in one line (the owner's own words for it, 2026-11-16). "" for none. `further`:
    a journey taken up again after a stop, whose quiet days are not counted from the
    start ("two quiet days more on the road")."""
    days = int(days)
    if days < 1:
        return ""
    lead = "A quiet day" if days == 1 else f"{english.number(days).capitalize()} quiet days"
    if further:
        return f"{lead} more {'at sea' if sea else 'on the road'}"
    return f"{lead} {'at sea ' if sea else 'on the road '}out of {start or 'port'}"
