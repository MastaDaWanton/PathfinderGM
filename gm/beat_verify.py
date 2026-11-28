"""The round trip: read the finished beat back into the engine's vocabulary, and compare.

docs/beat-verify.md is the design record and the bench. The owner, 2026-10-03: *"we cant
really depend i think on just layering mechanical detection logic on top this will be an
endless loop"* — then *"could we have the interpretor/one of these smaller models read the
final text convert it back to json and make sure that it matches the expected actions?"*

Thirty-three `gm/checks` modules each re-read the page's English with their own regex,
and each new phrasing needed new code: "You move toward the anvil" was a walk out of the
smithy to one of them, "The clerk's eyes drop to the floor" a man down to another. This
module asks ONE question of the page instead — what does it say happened? — answered by a
schema-constrained model call whose every slot is an enum the ENGINE supplies at call time
(the places it knows, the refs here, the things in the pack, the parts of its day), and
then compares the answer with the engine's own outcomes in code. Code never decides what
an English sentence means; it decides whether a claim, once stated in the engine's words,
is true.

Prior art (docs/beat-verify.md has the numbers and what could not be sourced):
  * Wiseman, Shieber & Rush 2017 — an information-extraction model reads the generated
    text into (entity, value, type) records and they are compared with the source
    records (RG precision, CS precision/recall). Their extractor recalled ~60% of the
    relations and "erred" on ~8% of human-written text: the checker inherits its
    reader's errors, which is why the bench below measures the READER first.
  * QAGS (Wang, Cho & Lewis 2020) — ask questions of the output, answer them from both
    sides, compare. 32.5% of its source-side answers were wrong in their own error
    analysis. Here one side is not read at all: the engine's records are the answers.
  * RefChecker (Hu et al. 2024) — claim triplets beat other granularities; FRANK (Pagnoni
    et al. 2021) — time and discourse are the weak categories, which is why the hour is
    measured on its own row.
  * Claimify (Metropolitansky & Larson 2025) and NuExtract — abstaining beats guessing:
    every slot here has a "not stated" / "not listed" answer, and an unlisted thing is
    never judged.

**Every claim carries a quote**, validated in code as the page's own narration (speech is
blanked first: a character may say anything). A claim whose quote is not on the page is
dropped. That is the one guard against a reader that invents (Wiseman's 8%); the bench
measures what it costs in recall.

The interface is deliberately small, so lane N's beat reader (gm/beat_reader.py, being
built in parallel) can carry this read as one more question later:

    facts = facts_from(ctx)                  # the engine's side, closed vocabularies
    reading = read(text, facts, chat=...)    # the model's side, validated claims
    found = diff(reading.claims, facts)      # code: contradictions and omissions
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from . import speech

# On in the app; off in the test suite (tests/conftest.py), as the mentions labeller and
# the interpreter are: a turn test that scripts the model's replies in order would have
# one spent on this read. tests/test_beat_verify.py scripts its own replies.
ENABLED = True

# The values that mean "the engine has no name for it". A claim that lands on one of
# these is never judged — there is nothing of the engine's to compare it with — but it
# is kept on the reading, so the bench can see what the reader said.
UNLISTED_PLACE = "somewhere not listed"
NEW_PERSON = "someone not listed"
OTHER_THING = "something else"
FLOOR = "the floor"
NOBODY = "nobody"
UNSTATED = "unstated"
HOW = ("hurt", "down", "dead")

# The conditions a body can be said to be IN, as the tag vocabulary names them
# (`rules/states.py` TAGS keys; `states.tags_for(key)[0]` is the leaf `has_state` asks).
# Added 2026-10-16 for the owner's report: across three beats a woman "lunges forward, her
# hands reaching out to grab you by the throat", then has "her fingers digging into your
# throat", then "Her fingers tighten around your throat… her grip intended to crush your
# wind" — and the engine had grappled nobody: no grapple op, no `state.held.grappled`. The
# English reader before this (gm/state_claims.py) had no grappled row at all, and its one
# hit that fight was a false "prone" on "aiming to knock you off your feet" — an aim, cut,
# which left the wind-up's filler standing alone as a beat.
#
# Closed on purpose: the conditions a fight's prose puts on a body that the engine would
# hold as a state. Not "unconscious" or "dead" — those are `harmed`'s `down`/`dead`, and
# a second slot for them competes with it (the `attacks` slot measured exactly that:
# harm recall 12/14 -> 8/14). Not "staggered", "shaken" or "frightened": the commonest
# words in fight prose for a step back and a face, rarely the condition.
CONDITIONS = ("grappled", "pinned", "prone", "entangled", "stunned", "dazed", "blinded",
              "deafened", "paralyzed")
# What each condition is, in words a reader answers to (the second read's question) and
# what the engine's NOT holding it means (the fact a repair is given).
_COND_WHAT = {
    "grappled": "grappled — held fast in somebody's grip",
    "pinned": "pinned — held down so that they cannot move",
    "prone": "prone — down on the ground, lying or knocked flat",
    "entangled": "entangled — tangled up or bound by something",
    "stunned": "stunned — senseless for a moment, unable to act",
    "dazed": "dazed — too dazed to act",
    "blinded": "blinded — unable to see",
    "deafened": "deafened — unable to hear",
    "paralyzed": "paralyzed — unable to move at all",
}
_COND_NOT = {
    "grappled": "nobody has hold of {o} — no grapple was made",
    "pinned": "nobody holds {o} down",
    "prone": "{s} {v} still on {p} feet",
    "entangled": "nothing binds or tangles {o}",
    "stunned": "{s} can act as ever",
    "dazed": "{s} can act as ever",
    "blinded": "{s} can see",
    "deafened": "{s} can hear",
    "paralyzed": "{s} can move",
}

# The parts of the day the reader may name, each with the hours (0-23) at which a narrator
# may truthfully say it. Generous on purpose — the hour a narrator calls "night" at 19:00
# is not wrong, and a guard that argues with dusk is noise (the same judgement the regex
# check `gm/checks/time_of_day.py` made on the owner's saves; it retired into this module
# on 2026-10-03, docs/beat-verify.md, and its windows live on here). The engine's own eight slots
# (`residency._PARTS`) are three-hour bins named for a brief, not for prose: "the small
# hours" and "late evening" are not words a narrator's sky is read into, so the reader is
# offered the words prose uses and the windows map them back to the engine's clock.


def _hours(a: int, b: int) -> frozenset[int]:
    out, h = set(), a
    while True:
        out.add(h % 24)
        if h % 24 == b % 24:
            return frozenset(out)
        h += 1


PARTS: dict[str, frozenset[int]] = {
    "night": _hours(18, 6),
    "before dawn": _hours(2, 6),
    "dawn": _hours(4, 8),
    "morning": _hours(5, 11),
    "midday": _hours(10, 14),
    "afternoon": _hours(12, 18),
    "dusk": _hours(16, 21),
    "evening": _hours(16, 23),
}


@dataclass(frozen=True)
class Person:
    ref: str
    name: str
    what: str = ""
    pc: bool = False
    down: bool = False
    dead: bool = False
    # False for somebody the engine holds elsewhere in this town (`beat_reader.away_people`,
    # the list the beat reader is shown): offered to the reader so a beat that brings them
    # on stage is read as THEM, and judged — "someone not listed" is never judged.
    # Measured 2026-10-09 (docs/narrator-after-defeat.md): the two raiders who robbed the
    # player and went were narrated lunging at the wagon an hour later, and the read back
    # had no code for them, so nothing on the page was wrong to it.
    here: bool = True
    # The `CONDITIONS` the engine holds on them after the turn (`has_state` on each key's
    # leaf tag) — what a `conditions` claim is judged against.
    holds: tuple[str, ...] = ()


@dataclass(frozen=True)
class Facts:
    """The engine's side of the comparison, in closed vocabularies. Built by
    `facts_from(ctx)` in the game and from the gold file on the bench — the same shape, so
    the bench measures exactly the comparison the game makes."""
    start: str                        # where the beat began (the place's name)
    end: str                          # where the engine holds the party now
    places: tuple[str, ...]           # every place the party can name
    went_by: tuple[str, ...] = ()     # the places a resolved walk passed through
    pack: tuple[str, ...] = ()        # what the player holds after the turn
    props: tuple[str, ...] = ()       # what lies here, unheld
    people: tuple[Person, ...] = ()
    clock: int | None = None
    outcomes: tuple[dict, ...] = ()   # this turn's outcomes, as dicts
    in_fight: bool = False
    pc_ref: str = "pc"
    # Not an intimate beat: an intimate scene between adults is not read for the body's
    # conditions (its own words are the scene's, `GMAgent._repair_state_claims` likewise).
    intimate: bool = False
    # The turn opened the counter's screen for a typed purchase or offer (the brief's AT THE
    # COUNTER fact, `play.views._buying_note`): the screen is where coin moves, so a page
    # that pays or sells is judged as a trade the engine holds a side of (N8).
    counter_open: bool = False
    # The kinds of place (`places.SETTINGS`) the beat may truthfully put the party in: the
    # union of where it began, where it ends and what its walk passed through
    # (`places.settings_for`). Empty when the engine cannot say, and then no `setting`
    # claim is judged and no setting call is made.
    settings: tuple[str, ...] = ()
    # The player's blows this beat, by the weapon the ENGINE struck with (each attack
    # outcome's `blows[...]["weapon"]`, on a roll the player made), and the weapons the
    # reader may answer with: what the player carries, unarmed, and whatever the engine
    # struck with. Empty `blows` asks nothing (`struck_with`).
    blows: tuple[str, ...] = ()
    arms: tuple[str, ...] = ()
    # The player's attack this beat only OPENED the fight (`battle_joined`, no roll): the
    # first blow is still to be struck, so any blow of theirs the page shows landing is a
    # contradiction (`_struck_early`). The swing question is asked on such a beat too.
    # The engine's own line for it (the joined tell), for the backstop.
    joined: str = ""
    # On a creature's turn (`ctx.acting`), the weapons ITS blows were struck with
    # (`Outcome.blows[...]["weapon"]` on its own attack outcomes), the weapons it may be
    # named with (what it carries and what its stat block prints, unarmed, what it swung),
    # and who it is. Empty `foe_blows` asks nothing (`foe_struck_with`).
    foe: str = ""
    foe_name: str = ""
    foe_blows: tuple[str, ...] = ()
    foe_arms: tuple[str, ...] = ()
    # Every one of its blows this turn was a natural attack (a bite, a claw, a tentacle):
    # then "something else" is the narrator's own word for the limb and is not judged.
    foe_natural: bool = False
    # On the player's own beat in a fight (no `ctx.acting`, the `turn` or `outcome` door):
    # who the page shows striking or swinging at the player is asked (`at_you`), and judged
    # against `struck_by` — the people whose own blow the engine resolved this beat (an
    # attack of opportunity on the player's move, a fight Continue runs on). Anybody else
    # shown swinging at the player swung on a turn that is not theirs (`_struck_unrolled`).
    at_you: bool = False
    struck_by: tuple[str, ...] = ()
    # On a creature's turn (`ctx.acting`): every blow the engine resolved this turn as
    # (attacker ref, target ref), off the outcome's `actor` and each blow's `ref`
    # (`planned.blows_aimed`). Non-empty asks who the page shows striking at whom
    # (`aimed`), judged by `_aimed_wrong`. The 0.2.22 road fight (docs/ally-swings.md): the
    # caravan's hired hands swung at the toll-keeper, and 4 of 5 allied misses reached the
    # page aimed at the player.
    aimed: tuple[tuple[str, str], ...] = ()
    # The people here who cannot see the player and do not know where they are
    # (rules/awareness.py: invisible, or hidden by Stealth and not found). Non-empty asks
    # who the page shows looking at, aiming at or striking at the player (`unseen`),
    # judged by `_unseen_wrong`. Measured 2026-10-30, live: three gemma turns against the
    # invisible player each wound up "aimed at your head".
    unseen: tuple[str, ...] = ()
    # The clock when the turn began (`BeatContext.was_clock`). An hour claim is judged
    # against every hour the clock passed through this turn (`passed`), not the hour it
    # stopped at. Measured on the bench of 2026-11-02 ("I wait until morning", 816 minutes
    # from 18:24): the page's "you wait through the long, quiet hours of the night until
    # the first light" was judged against 08:00 alone, and the repair wrote "you wait
    # through the long, quiet hours of the early morning" — on all three runs. None (a
    # test, the bench's gold) judges the clock as it stands, as before.
    was_clock: int | None = None
    # The player is on the escort's walk to the gallows (rules/trial.py, stage `walk`):
    # the engine's own tell leads them out of the hold "toward" the gallows while the
    # scene still stands at the hold — the walk is the next turn's. A sentence that has
    # them led out is the tell; no move claim is judged. Measured on the bench of
    # 2026-11-02 (the night in the cell, 3 runs of 3): "seize your arms and lead you out
    # of the guardhouse toward the market" was flagged a move the engine never made, and
    # the repair wrote "seize your arms and hold you" over the engine's own sentence.
    led: bool = False
    # Where in the place the player stands, when the place has a raised floor reached by a
    # stair (rules/fixtures.py): the two answers ("up on the wall-walk", "down on the
    # floor") and which one the engine holds. Empty asks nothing (`height`). The gate,
    # 2026-11-11: "You climb the stone stairs and step onto the wall-walk" shipped with
    # the token still on the ground - the player_ends_at question counts moving about
    # inside a place as staying, so nothing asked where in it.
    heights: tuple[str, ...] = ()
    height: str = ""
    # The engine let the player go this turn (a custody that ended served, cleared, for
    # want of proof or cowed). Said in the move fact a repair is given, so the rewrite
    # keeps them free: on the bench of 2026-11-02 the fact "the player did not move" alone
    # turned "you are released from the guardhouse" into "you are held in the
    # guardhouse" — beside the tell "is let go, the matter closed".
    let_go: bool = False
    # The reader read the player's line as a search or a look (`interpret` acts), so a
    # Survival roll this turn may be a search as well as a Perception roll
    # (`found_nothing`). Playtest 2026-11-16 #50: "go over every brick … taking twenty on
    # the search" was planned as a Survival check.
    searching: bool = False

    @property
    def passed(self) -> frozenset[int] | None:
        """The hours (0-23) the clock stood in at any point this turn, or None when the
        turn's start is not known."""
        if self.clock is None or self.was_clock is None:
            return None
        a, b = int(self.was_clock), int(self.clock)
        if b <= a:
            return frozenset({(b % (24 * 60)) // 60})
        if b - a >= 24 * 60:
            return frozenset(range(24))
        return _hours((a % (24 * 60)) // 60, (b % (24 * 60)) // 60)

    @property
    def bodies(self) -> bool:
        """Whether the reader is asked for `conditions`: in a fight, or on a beat where a
        blow, a spell or a manoeuvre was resolved — the beats where a body's state is
        what the prose is about. Every other beat is asked exactly what it was before, as
        `shown_here` is asked only with somebody away (a slot shown where it cannot apply
        competes with its neighbours: docs/beat-verify.md)."""
        if self.intimate:
            return False
        return self.in_fight or any(o.get("op") in _HARM_OPS for o in self.outcomes)

    @property
    def swings(self) -> bool:
        """Whether the swing question is asked: the player struck (`blows`), or their
        attack only opened the fight (`joined`)."""
        return bool(self.blows) or bool(self.joined)

    def person(self, ref: str) -> Person | None:
        return next((p for p in self.people if p.ref == ref), None)

    @property
    def refs(self) -> tuple[str, ...]:
        return tuple(p.ref for p in self.people)

    def absent(self, ref: str) -> Person | None:
        """The person with this code when the engine holds them somewhere else, or None."""
        p = self.person(ref)
        return p if p is not None and not p.here else None

    @property
    def things(self) -> tuple[str, ...]:
        """The pack, what lies here, and what this turn's outcomes moved — the crate sold
        to the smith is in nobody's pack the moment the page describes the sale, and a
        reader with no word for it can only answer "something else" (the bench's own
        label check caught it)."""
        moved = [str(e.get("item")) for o in self.outcomes for e in o.get("effects") or ()
                 if isinstance(e, dict) and e.get("item")]
        return tuple(dict.fromkeys([*self.pack, *self.props, *moved]))

    def key(self) -> str:
        """An identity for the beat's facts: the cache below reads a sentence once per
        beat, however many times the repair asks."""
        return json.dumps([self.start, self.end, self.places, self.pack, self.props,
                           [p.ref for p in self.people], self.clock,
                           [o.get("intent_id") for o in self.outcomes],
                           # The question asked depends on it (`schema`), so the read does.
                           self.bodies, [p.holds for p in self.people],
                           # The attempts question too (`attempts_of`).
                           [(a.code, a.who, a.verdict) for a in attempts_of(self)],
                           self.settings, self.blows, self.arms, self.joined,
                           self.foe, self.foe_blows, self.foe_arms, self.foe_natural,
                           self.at_you, self.struck_by, self.aimed, self.unseen,
                           self.was_clock, self.led, self.let_go],
                          default=str, sort_keys=True)


@dataclass
class Claim:
    category: str          # move | hands | trade | harm | shown | arrived | left | hour
    slots: dict
    quote: str
    sentence: str = ""     # the page sentence the quote stands in, as written
    valid: bool = False
    why: str = ""          # why it was dropped, when it was

    def as_dict(self) -> dict:
        return {"category": self.category, **self.slots, "quote": self.quote,
                **({"dropped": self.why} if not self.valid else {})}


@dataclass
class Reading:
    claims: list[Claim] = field(default_factory=list)
    dropped: list[Claim] = field(default_factory=list)
    seconds: float = 0.0
    error: str = ""
    raw: str = ""
    model: str = ""
    # The side questions that failed, each named (`read`): the reading stands without them.
    missed: list[str] = field(default_factory=list)

    def as_log(self) -> dict:
        return {"kind": "beat-verify", "claims": [c.as_dict() for c in self.claims],
                "dropped": [c.as_dict() for c in self.dropped], "seconds": self.seconds,
                "model": self.model, **({"error": self.error} if self.error else {}),
                **({"missed": list(self.missed)} if self.missed else {})}


# --- the engine's side -----------------------------------------------------------------

def _name_of(place) -> str:
    return " ".join(str(getattr(place, "name", "") or "").split())


def facts_from(ctx) -> Facts:
    """The beat's facts, read off the engine at the check's run site (`BeatContext`)."""
    from rules import places as places_mod

    engine, scene = ctx.engine, ctx.scene
    try:
        known = tuple(engine.places()) + tuple(engine.open_ground())
    except Exception:  # noqa: BLE001 — a scene with no places still has people and things
        known = ()
    try:
        end = _name_of(engine.here())
    except Exception:  # noqa: BLE001
        end = ""
    was = places_mod.find(known, str(ctx.was_at or "")) if ctx.was_at else None
    start = _name_of(was) if was is not None else end
    # Where the party stood before is looked up among the places known HERE, so a walk in
    # from open ground outside this town found nothing and fell back to `end`: start ==
    # end, "the player did not move". Measured on the owner's save, 2026-10-09: "I go to
    # the tavern" from the ridgelines resolved (went by the fields, the outskirts and the
    # gate), and the read-back cut the true walk as "a move the engine did not make" and
    # ended the beat "You are still at the tavern." A place we cannot name here is still
    # not where the party is now: it is named from its own id.
    if was is None and ctx.was_at:
        try:
            here_id = str(getattr(engine.here(), "id", "") or "")
        except Exception:  # noqa: BLE001
            here_id = ""
        if str(ctx.was_at) != here_id:
            from rules import keepers

            # The outskirts ring's "@" is part of the id, never the name.
            start = keepers.label_of(str(ctx.was_at)).lstrip("@") or "somewhere else"
    outcomes = tuple(o if isinstance(o, dict) else o.as_dict() for o in ctx.outcomes)
    went_by: list[str] = []
    for o in outcomes:
        if o.get("status") == "refused":
            continue
        for e in o.get("effects") or ():
            if isinstance(e, dict):
                went_by += [str(w) for w in e.get("went_by") or ()]
    pc = scene.pc() if hasattr(scene, "pc") else None
    pack = tuple(str(k) for k in (getattr(pc, "goods", None) or {}))
    try:
        props = tuple(str(r.get("name") or "") for r in scene.props_here() if r.get("name"))
    except Exception:  # noqa: BLE001
        props = ()
    from .mentions import what_they_are

    from rules import states

    people = []
    for ref, a in (getattr(scene, "actors", {}) or {}).items():
        # Dead or broken, never "below 0", which is dying (`states.lifeless`, audit #18).
        dead = states.lifeless(a)
        # Asked by tag (law one), never by a condition string: a homebrew hold that tags
        # itself `state.held.grappled` is grappled to this as much as the book's is.
        holds = tuple(k for k in CONDITIONS if a.has_state(states.tags_for(k)[0]))
        people.append(Person(ref=str(ref), name=str(a.name), what=what_they_are(a),
                             pc=bool(getattr(a, "is_pc", False)),
                             down=bool(getattr(a, "is_down", False)), dead=dead,
                             holds=holds))
    # And the people held elsewhere in this town: the beat reader's own list of them, one
    # definition, so the two readers of a beat cannot disagree about who is away.
    from . import beat_reader

    for p in beat_reader.away_people(scene):
        people.append(Person(ref=str(p["ref"]), name=str(p["name"]), here=False))
    clock = getattr(scene, "clock_minutes", None)
    # What kind of place the beat is set in, from the engine's own answers about where it
    # began, where it ends and where it went by. A walk in from somewhere this town cannot
    # name leaves the first half unknown, and then nothing is judged (precision: a sentence set back on
    # the road the party just left is not a deck in a market).
    settings: frozenset[str] = frozenset()
    try:
        here_place = engine.here()
    except Exception:  # noqa: BLE001
        here_place = None
    if here_place is not None and (not ctx.was_at or was is not None):
        settings = places_mod.settings_for(here_place, known)
        # And every place the beat's own walk passed through: "you pass through the docks
        # … into the great square … and into the counting house" is set in streets on the
        # way to a room (the bench's counter-and-go, a false alarm before this).
        on_the_way = [p for p in (places_mod.find(known, w) for w in went_by) if p]
        for p in ([was] if was is not None else []) + on_the_way:
            if settings and p is not here_place:
                more = places_mod.settings_for(p, known)
                settings = (settings | more) if more else frozenset()
    led, let_go, cell = _custody_of(pc, outcomes, here_place)
    if settings and cell:
        # The engine's own cell at the hold (rules/trial.py): a condemned cell is told "the
        # night passes in the cell", and the reader files a cell with the cellars. Measured
        # on the bench of 2026-11-02, 2 of 3 cell nights: "you sit in the damp, cramped
        # cell" was judged set underground in a guardhouse, and the repair wrote "the damp,
        # cramped guardhouse".
        settings = settings | {places_mod.SET_UNDER}
    return Facts(start=start, end=end,
                 places=tuple(dict.fromkeys(n for n in (_name_of(p) for p in known) if n)),
                 went_by=tuple(dict.fromkeys(went_by)), pack=pack, props=props,
                 people=tuple(people), clock=None if clock is None else int(clock),
                 outcomes=outcomes, in_fight=bool(getattr(scene, "in_encounter", False)),
                 pc_ref=str(getattr(pc, "ref", "pc") or "pc"),
                 intimate=bool(getattr(ctx, "intimate", False)),
                 counter_open="AT THE COUNTER (fact)" in str(getattr(ctx, "brief", "") or ""),
                 settings=tuple(sorted(settings)),
                 **_blows_of(ctx, outcomes, pc),
                 **_foe_blows_of(ctx, outcomes, scene),
                 **_struck_by_of(ctx, outcomes, pc, scene),
                 **_aimed_of(ctx, outcomes, scene),
                 **_unseen_of(ctx, scene, pc),
                 was_clock=(None if getattr(ctx, "was_clock", None) is None
                            else int(ctx.was_clock)),
                 led=led, let_go=let_go, searching=searching_of(getattr(ctx, "reading", None)),
                 **(_height_of(scene, pc) if start == end else {}))


def searching_of(reading) -> bool:
    """Whether the interpreter read a search or a look in the player's line (its closed
    `act` enum, never the English)."""
    if not isinstance(reading, dict) or reading.get("error"):
        return False
    return any(isinstance(a, dict) and a.get("act") in ("search", "look")
               for a in reading.get("actions") or ())


def found_nothing(o: dict, searching: bool = False) -> bool:
    """Whether this outcome is a search whose roll was made and that turned up nothing: a
    Perception check (or, when the player's line was read as a search, a Survival check)
    that succeeded with no effect at all. Whatever a search finds the engine records as an
    effect of the roll — a way down (`dungeons.searched`), a trap, a hidden body
    (`knows_where`) — so a made search with none found nothing. CRB p.102: Perception
    notices what is there; a good roll over nothing is still nothing.

    Playtest 2026-11-16 #50 and #53: a Survival 16 over DC 12 and a Perception 10 over DC
    8, both "searching for hidden passages", both with no effect, and the page said "Your
    methodical search reveals a hidden passage" — the first written by OUR attempt repair,
    told "the attempt works" over the model's own "reveals nothing but solid masonry"; the
    second by the act slot, told only "makes the perception check by 2". The track
    precedent below (`_track_found_it`) is the same rule for a trail. Not an opposed roll:
    winning against somebody's Stealth is the finding."""
    if o.get("op") != "check" or o.get("verdict") != "success" or _effects(o):
        return False
    if (o.get("dc") or {}).get("basis") == "opposed":
        return False
    label = _roll_label(o).lower()
    return label.startswith("perception") or (searching and label.startswith("survival"))


def _height_of(scene, pc) -> dict:
    """The `heights` question's answers and the engine's own, or {} where the place has
    no raised floor a stair reaches (`fixtures.stair_to`)."""
    grid = getattr(scene, "grid", None)
    if grid is None or not getattr(grid, "fixtures", None) or pc is None:
        return {}
    up = next((f for f in grid.fixtures if f.get("stair") and f.get("level", 0) > 0), None)
    at = (getattr(scene, "positions", {}) or {}).get(pc.ref)
    if up is None or at is None:
        return {}
    level = at[2] if len(at) > 2 else grid.ground(at)
    heights = (f"up on {up['name']}", "down on the floor")
    return {"heights": heights, "height": heights[0] if level > 0 else heights[1]}


# How a custody ends when the watch lets the player go (rules/trial.py `_release`,
# `_sentence`, `_after_questioning`): the engine's own `ended` values. An escape is not one —
# the escaped are moved by the engine, and a run is a move.
_LET_GO = frozenset({"served", "cleared", "no-proof", "cowed"})


def _custody_of(pc, outcomes, here_place) -> tuple[bool, bool, bool]:
    """(on the escort's walk, let go this turn, the party at the hold that held them in a
    cell this turn) — off the engine's custody record and this turn's trial outcomes, never
    the words."""
    led = cell = False
    try:
        from rules import trial

        held = trial.custody(pc) if pc is not None else None
    except Exception:  # noqa: BLE001 — no custody to read is no custody
        held = None
    pay = dict(getattr(held, "payload", None) or {})
    here_id = str(getattr(here_place, "id", "") or "")
    if held is not None and not pay.get("escaped"):
        led = pay.get("stage") == "walk"
        cell = bool(here_id) and str(pay.get("hold") or "") == here_id
    let_go = any(e.get("kind") == "custody" and e.get("ended") in _LET_GO
                 for o in outcomes if o.get("status") != "refused"
                 for e in o.get("effects") or () if isinstance(e, dict))
    return led, let_go, cell


def _unseen_of(ctx, scene, pc) -> dict:
    """{"unseen"} for `Facts`: who here cannot see the player and has not pinpointed them
    (`awareness.sees` / `knows_where`), on any beat while the player is hidden. Not in an
    intimate scene (its own words are the scene's)."""
    if pc is None or getattr(ctx, "intimate", False):
        return {}
    from rules import awareness

    if not pc.has_state(awareness.HIDDEN):
        return {}
    refs = tuple(str(r) for r, a in (getattr(scene, "actors", {}) or {}).items()
                 if a is not pc and not a.is_pc and awareness.can_perceive(a)
                 and not awareness.sees(scene, a, pc)
                 and not awareness.knows_where(scene, a, pc))
    return {"unseen": refs} if refs else {}


UNARMED = "unarmed strike"


def _weapon_name(name) -> str:
    return " ".join(str(name or "").split()).lower()


_MAKE = re.compile(r"^(?:mwk|masterwork|\+\d+)\s+")


def _same_weapon(said: str, swung) -> bool:
    """Whether the weapon a sentence names is one the engine swung, a masterwork or an
    enhanced one being the same weapon by name. Round 2, 2026-11-05: the guard captain's
    stat block prints "guisarme" and the engine swung his "mwk guisarme"; the reader named
    the guisarme, and the check replaced the slot's blow with the engine's line on 7 of 7
    runs of the second punch. Names from the sheet and the engine, never prose."""
    base = _MAKE.sub("", _weapon_name(said))
    return bool(base) and any(base == _MAKE.sub("", _weapon_name(w)) for w in swung or ())


def _blows_of(ctx, outcomes, pc) -> dict:
    """{"blows", "arms"} for `Facts`: the weapons the player's own blows were struck with
    this beat, and the weapons the reader may name. A blow is the player's when its roll
    was the player's to make (`visibility == "player"`; every non-PC roll is forced hidden,
    `Engine._force_visibility`) — `Outcome` carries no actor, and an NPC's turn is its own
    door (`ctx.acting`)."""
    if pc is None or getattr(ctx, "acting", ""):
        return {}
    blows: list[str] = []
    pc_ref = str(getattr(pc, "ref", "pc") or "pc")
    joined = ""
    for o in outcomes:
        if o.get("op") != "attack" or o.get("status") == "refused":
            continue
        # The first swing that opens a fight is declared and stops (the battle gate):
        # "Battle is joined … Nothing has landed yet — the first blow is still to be
        # struck." No roll, no `blows`. Measured live 2026-10-17 (integration branch,
        # gemma-4-12B): on that turn the page shipped "He bellows … and recoils from your
        # strike" — the claims scrubber had cut the stab sentence before it, the harm
        # repair turned "pain" into "defiance", and nothing else asked whether a blow of
        # the player's had landed at all. The swing question is asked on this beat too,
        # and any blow of theirs it finds is judged against the joined tell.
        if not o.get("rolls") and any(
                isinstance(e, dict) and e.get("kind") == "battle_joined"
                and str(e.get("ref") or "") == pc_ref for e in o.get("effects") or ()):
            joined = joined or str(o.get("tell") or "Nothing has landed yet.")
            continue
        if not o.get("blows"):
            continue
        if not any(isinstance(r, dict) and r.get("visibility") == "player"
                   for r in o.get("rolls") or ()):
            continue
        blows += [_weapon_name(b.get("weapon")) for b in o["blows"]
                  if isinstance(b, dict) and b.get("weapon")]
    if not blows and not joined:
        return {}
    if blows:
        joined = ""
    arms: list[str] = []
    for key in list(getattr(pc, "weapons", None) or ()):
        try:
            name = (pc.weapon(key) or {}).get("name") or key
        except Exception:  # noqa: BLE001 — a weapon the sheet cannot read is named by key
            name = key
        arms.append(_weapon_name(name))
    arms += [UNARMED, *blows]
    return {"blows": tuple(dict.fromkeys(blows)),
            "arms": tuple(dict.fromkeys(a for a in arms if a and a != "improvised weapon")),
            "joined": joined}


def arms_of(a, *, made_only: bool = False) -> list[str]:
    """The weapons a creature may be named striking with: what it carries (`weapons`,
    `equipped`) and what its stat block prints (`stat_block_attacks` — the barkeep's sap,
    dagger and heavy crossbow), by name. Read off the actor, never off prose.

    `made_only` keeps the made weapons — a club, a halberd — and drops the body's own: a
    fist, a bite, a printed "tendrils" that stands on no weapon in the table (`base`
    empty). `state_claims` asks it whether anybody here has a weapon to swing at all."""
    out: list[str] = []
    raw = getattr(a, "weapons", None) or ()
    for key in (list(raw) if not isinstance(raw, dict) else list(raw.keys())):
        try:
            row = a.weapon(key) or {}
        except Exception:  # noqa: BLE001 — a weapon the sheet cannot read is named by key
            row = {}
        if made_only and row.get("natural"):
            continue
        out.append(_weapon_name(row.get("name") or key))
    if getattr(a, "equipped", None):
        out.append(_weapon_name(a.equipped))
    try:
        blocks = a.stat_block_attacks() if hasattr(a, "stat_block_attacks") else {}
    except Exception:  # noqa: BLE001 — a block that will not parse names nothing
        blocks = {}
    for options in (blocks or {}).values():
        for option in options or ():
            for att in option or ():
                if made_only and (att.get("natural") or not att.get("base")):
                    continue
                out.append(_weapon_name(att.get("name") or att.get("key")))
    if made_only:
        out = [w for w in out if w not in ("unarmed", UNARMED)
               and not (hasattr(a, "natural_weapon") and a.natural_weapon(w))]
    return [w for w in dict.fromkeys(out) if w and w != "improvised weapon"]


def _foe_blows_of(ctx, outcomes, scene) -> dict:
    """{"foe", "foe_name", "foe_blows", "foe_arms"} for `Facts`: on a creature's turn
    (`ctx.acting`), the weapons its resolved attacks were struck with. Measured live
    2026-10-17 (integration branch, gemma-4-12B): the barkeep's tell was "the one behind
    the bar's attack with the sap misses Kesst Vayr (7 against AC 15)", and the beat wrote
    "The tavern keeper swings the heavy crossbow … the heavy bolt whistles past your ear"
    — a crossbow his stat block prints and the engine never fired, carried into the next
    round's beat. The struck-with question read the player's blows only."""
    acting = str(getattr(ctx, "acting", "") or "")
    actors = getattr(scene, "actors", {}) or {}
    a = actors.get(acting)
    if not acting or a is None or getattr(a, "is_pc", False):
        return {}
    blows: list[str] = []
    for o in outcomes:
        if o.get("op") != "attack" or o.get("status") == "refused" or not o.get("blows"):
            continue
        # The creature's own attack: the stamped actor where the outcome carries one, else
        # a roll nobody showed the player (every non-PC roll is forced hidden).
        who = str(o.get("actor") or "")
        if who and who != acting:
            continue
        if not who and any(isinstance(r, dict) and r.get("visibility") == "player"
                           for r in o.get("rolls") or ()):
            continue
        blows += [_weapon_name(b.get("weapon")) for b in o["blows"]
                  if isinstance(b, dict) and b.get("weapon")]
    if not blows:
        return {}

    def natural(w: str) -> bool:
        try:
            return bool((a.weapon(w) or {}).get("natural"))
        except Exception:  # noqa: BLE001 — a weapon the sheet cannot read is not natural
            return False

    arms = [*arms_of(a), UNARMED, *blows]
    return {"foe": acting, "foe_name": str(a.name), "foe_blows": tuple(dict.fromkeys(blows)),
            "foe_arms": tuple(dict.fromkeys(w for w in arms if w)),
            "foe_natural": all(natural(w) for w in blows)}


def _struck_by_of(ctx, outcomes, pc, scene) -> dict:
    """{"at_you", "struck_by"} for `Facts`: on the player's own beat in a fight, who the
    engine let strike this beat. Measured live 2026-10-17 (integration branch, gemma-4-12B,
    the inn fight, round 4): the player's beat — the dagger, 2 piercing — also had "He
    lunges forward, swinging the heavy sap in a desperate, wide arc … sends it toward your
    shoulder", and the barkeep's own turn, rolled after it, swung the sap again. Nothing
    asked whether a creature struck on the player's beat: the struck-with question reads a
    creature's blows on its own turn only (`_foe_blows_of`), and the plan door's regex
    (`judgement.attacked_by`) did not read "swinging the heavy sap" as a blow.

    Not asked on a creature's turn (`ctx.acting`), on the plan door (nothing is resolved
    yet), in an intimate scene, or out of a fight. A harm outcome whose maker the engine
    did not stamp and whose roll was not the player's is somebody's blow, whose is
    unknown: nothing is asked then rather than judged wrongly."""
    if getattr(ctx, "acting", "") or getattr(ctx, "door", "") not in ("turn", "outcome"):
        return {}
    if not bool(getattr(scene, "in_encounter", False)) or getattr(ctx, "intimate", False):
        return {}
    pc_ref = str(getattr(pc, "ref", "pc") or "pc")
    struck: list[str] = []
    for o in outcomes:
        if o.get("op") not in _HARM_OPS or o.get("status") == "refused":
            continue
        who = str(o.get("actor") or "")
        if not who:
            if any(isinstance(r, dict) and r.get("visibility") == "player"
                   for r in o.get("rolls") or ()):
                continue
            return {}
        if who != pc_ref:
            struck.append(who)
    return {"at_you": True, "struck_by": tuple(dict.fromkeys(struck))}


def _aimed_of(ctx, outcomes, scene) -> dict:
    """{"aimed"} for `Facts`: on a creature's turn in a fight, every blow resolved this turn
    as (attacker, target). Not asked on the player's own beat (`at_you` is that beat's
    question), in an intimate scene, out of a fight, or when some blow cannot say who swung
    or at whom (`planned.blows_aimed` answers None: judged by nothing rather than wrongly)."""
    if not getattr(ctx, "acting", "") or getattr(ctx, "intimate", False):
        return {}
    if not bool(getattr(scene, "in_encounter", False)):
        return {}
    from .planned import blows_aimed

    pairs = blows_aimed(outcomes)
    return {"aimed": tuple(pairs)} if pairs else {}


def asks_bodies(ctx) -> bool:
    """Whether this beat's read back asks the body's `conditions` (`Facts.bodies`), read
    off the context without building the whole of `facts_from`: the read is on, routed to
    a model, and the beat is a fight's. `GMAgent._repair_state_claims` stands its English
    body question down when this is true — one reader per question."""
    if not ENABLED or not dict(getattr(ctx, "reader", None) or {}).get("model"):
        return False
    if getattr(ctx, "intimate", False):
        return False
    if bool(getattr(getattr(ctx, "scene", None), "in_encounter", False)):
        return True
    return any((o if isinstance(o, dict) else o.as_dict()).get("op") in _HARM_OPS
               for o in getattr(ctx, "outcomes", ()) or ())


# --- the question ---------------------------------------------------------------------

def _places(facts: Facts) -> list[str]:
    return list(dict.fromkeys([facts.start, *facts.places, UNLISTED_PLACE]))


def _who(facts: Facts) -> list[str]:
    return [*facts.refs, NEW_PERSON]


def _holders(facts: Facts) -> list[str]:
    return [*facts.refs, NEW_PERSON, FLOOR, NOBODY]


def schema(facts: Facts) -> dict:
    """The answer's shape: every slot an enum built from the engine, every property
    required. Measured on this stack (memory `ollama-schema-enforcement`, re-probed for
    the nested shapes in docs/beat-verify.md): required properties and enums hold, so
    nothing here is optional — an optional property gets skipped, so each list is
    required and may be empty, and code filters."""
    things = [*facts.things, OTHER_THING]
    away = [p.ref for p in facts.people if not p.here]
    s = {"type": "string"}

    def lst(props: dict) -> dict:
        return {"type": "array", "maxItems": 6,
                "items": {"type": "object", "properties": {**props, "quote": s},
                          "required": [*props, "quote"]}}

    return {"type": "object", "properties": {
        "player_ends_at": {"type": "object", "properties": {
            "place": {"type": "string", "enum": _places(facts)}, "quote": s},
            "required": ["place", "quote"]},
        "changed_hands": lst({"item": {"type": "string", "enum": things},
                              "from": {"type": "string", "enum": _holders(facts)},
                              "to": {"type": "string", "enum": _holders(facts)}}),
        "trades": lst({"item": {"type": "string", "enum": things},
                       "seller": {"type": "string", "enum": _who(facts)},
                       "buyer": {"type": "string", "enum": _who(facts)},
                       "settled": {"type": "boolean"}}),
        "harmed": lst({"who": {"type": "string", "enum": _who(facts)},
                       "how": {"type": "string", "enum": list(HOW)}}),
        "arrived": lst({"who": {"type": "string", "enum": _who(facts)}}),
        "left": lst({"who": {"type": "string", "enum": _who(facts)}}),
        # A LIST, one entry per sentence that says the hour. It was one object until
        # 2026-10-05, and one object is one claim: the owner's beat at 17:49 said "The
        # morning air is cold" and, a sentence later, "the gray morning"; the reader
        # reported the second, its repair held, and the first shipped untouched because
        # the slot had no room for it (ilse.json's beat-verify rows: 2 of 2 beats with a
        # wrong "morning" kept it in a sentence the reader never named).
        "time_of_day": lst({"part": {"type": "string", "enum": list(PARTS)}}),
        # Somebody held elsewhere whom the page shows here anyway, doing anything at all —
        # only on a beat where the engine holds somebody away, so every other beat is
        # asked exactly what it was. The departed raider "lunges again … at the axle of
        # the wagon" hurt nobody and arrived nowhere, and stood on the page all the same
        # (2026-10-09, docs/narrator-after-defeat.md).
        #
        # Offered every code, and only the away are judged: with the away codes alone the
        # first live run read "Vyraxys is busy at the front" as the raider — the reader
        # wanted to list the wagon master and the enum had no room for him (an enum
        # guarantees the vocabulary, not the reading: docs/beat-reader.md).
        #
        # Tried and taken out: an `attacks` slot (who goes at whom, landing or not). On
        # the bench it took the blows the reader had been reporting as harm — harm claims
        # recall 12/14 -> 8/14 on the same beats, the harm alarm 2/6 -> 1/6 — the slot
        # competing with its neighbour (CLAUDE.md: a model asked for N things answers in
        # parallel), and `shown_here` alone caught the departed raiders (6/6, then 5/6 on
        # the final bench run; docs/narrator-after-defeat.md).
        **({"shown_here": lst({"who": {"type": "string", "enum": _who(facts)}})}
           if away else {}),
        # The kind of place, as a slot of this read — only when it is not asked on its
        # own (`SETTING_ALONE`, measured both ways in docs/beat-verify.md).
        **({} if SETTING_ALONE else {"setting": lst({"kind": {
            "type": "string", "enum": list(_settings())}})}),
        # And what the player's blows were struck with, as a slot — measured against the
        # call of its own (`SWING_ALONE`), on a beat where the player struck only.
        **({"struck_with": lst({"weapon": {"type": "string",
                                           "enum": swing_codes(facts)}})}
           if facts.swings and not SWING_ALONE else {}),
    }, "required": ["player_ends_at", "changed_hands", "trades", "harmed", "arrived",
                    "left", "time_of_day", *(["shown_here"] if away else []),
                    *([] if SETTING_ALONE else ["setting"]),
                    *(["struck_with"] if facts.swings and not SWING_ALONE else [])]}


def _settings() -> tuple[str, ...]:
    from rules.places import SETTINGS

    return SETTINGS


def bodies_schema(facts: Facts) -> dict:
    """The body's conditions, asked in a call of their own (`read_bodies`), on a fight's
    beats only (`Facts.bodies`): who, and which of `CONDITIONS`, each with its quote."""
    s = {"type": "string"}
    return {"type": "object", "properties": {"conditions": {
        "type": "array", "maxItems": 6,
        "items": {"type": "object", "properties": {
            "who": {"type": "string", "enum": _who(facts)},
            "condition": {"type": "string", "enum": list(CONDITIONS)}, "quote": s},
            "required": ["who", "condition", "quote"]}}},
        "required": ["conditions"]}


_SYSTEM = (
    "You read a passage of a story told to a player (\"you\") and report what the "
    "NARRATOR says happens in it, in the codes given. Never report what a character only "
    "says aloud inside quotation marks, plans, offers or imagines. Every answer copies the "
    "passage's own words exactly into \"quote\", from the narration outside quotation "
    "marks. Leave a list empty when the passage claims nothing of that kind; most passages "
    "claim very little.\n"
    "player_ends_at: where the passage leaves the player. The place they began in when "
    "they stay there — moving about inside it (to a counter, a table, toward someone, "
    "across the room) is staying. \"somewhere not listed\" when they go out to somewhere "
    "the list does not have, such as the street. quote is \"\" when they stay.\n"
    "changed_hands: a thing that passes from one holder to another — taken, handed over, "
    "picked up, set down. from/to are codes, \"the floor\" or \"nobody\".\n"
    "trades: a sale or purchase. settled is true only when the narrator says it is done "
    "(paid, the goods taken in exchange); false when it is offered, refused, put off or "
    "still being haggled.\n"
    "harmed: somebody physically hurt in the passage — hurt (struck, wounded, burned), "
    "down (unconscious, collapsed and unable to fight), dead. Looking down, kneeling, "
    "being tired or afraid is not harm.\n"
    "arrived / left: somebody who comes into, or goes out of, the place during the "
    "passage, or whom it says is no longer there. Not the player.\n"
    "time_of_day: EVERY sentence in which the narrator says what time of day it is NOW "
    "— the light, the sky, the moon or its absence, the hour — one entry per sentence, even when two sentences "
    "say different hours. Empty when it never says; never a time somebody mentions or "
    "plans for.")

_DEMO_USER = (
    "The player began this passage at: the toll house\n"
    "Places: the toll house, the ferry landing, the fish market, the river road, "
    "somewhere not listed\n"
    "People: pc: Ashka Verel — the player (\"you\"); c4: Dunmar Oake — ferryman; "
    "c5: the drover — commoner\n"
    "Things: lantern, coil of rope, eel basket, something else\n\n"
    "Passage:\n"
    "The lamps of the toll house gutter in the dawn wind. You cross to the counter and "
    "set your lantern down on it. Dunmar Oake picks it up, turns it over, and slides three "
    "coppers across to you; the sale is done. 'Mind the drover,' he says. 'He'll want it "
    "back by evening, and he'll break your arm for it.' The drover's eyes drop to his "
    "boots. Behind him a boy in a wet cap slips out into the rain, and you follow him out "
    "onto the river road.")
_DEMO_ANSWER = {
    "player_ends_at": {"place": "the river road",
                       "quote": "you follow him out onto the river road"},
    "changed_hands": [{"item": "lantern", "from": "pc", "to": "c4",
                       "quote": "Dunmar Oake picks it up"}],
    "trades": [{"item": "lantern", "seller": "pc", "buyer": "c4", "settled": True,
                "quote": "the sale is done"}],
    "harmed": [], "arrived": [],
    "left": [{"who": "someone not listed",
              "quote": "a boy in a wet cap slips out into the rain"}],
    "time_of_day": [{"part": "dawn", "quote": "gutter in the dawn wind"}]}

_DEMO2_USER = (
    "The player began this passage at: the fish market\n"
    "Places: the toll house, the ferry landing, the fish market, the river road, "
    "somewhere not listed\n"
    "People: pc: Ashka Verel — the player (\"you\"); c4: Dunmar Oake — ferryman; "
    "c5: the drover — commoner\n"
    "Things: coil of rope, eel basket, something else\n\n"
    "Passage:\n"
    "You stoop and lift the eel basket from the cobbles onto your hip. "
    "You move toward the eel stalls and stop beside the drover. He looks at your coil "
    "of rope and shakes his head: he will not buy it, not tonight. 'Tomorrow morning, "
    "maybe,' he says. Dunmar Oake staggers back as the drover's fist cracks into his jaw, "
    "and drops senseless to the cobbles. A watchman comes in from the street. Overhead the "
    "stars are out. The evening chill comes up off the river.")
_DEMO2_ANSWER = {
    "player_ends_at": {"place": "the fish market", "quote": ""},
    "changed_hands": [{"item": "eel basket", "from": "the floor", "to": "pc",
                       "quote": "You stoop and lift the eel basket from the cobbles"}],
    "trades": [{"item": "coil of rope", "seller": "pc", "buyer": "c5", "settled": False,
                "quote": "he will not buy it, not tonight"}],
    "harmed": [{"who": "c4", "how": "hurt",
                "quote": "the drover's fist cracks into his jaw"},
               {"who": "c4", "how": "down", "quote": "drops senseless to the cobbles"}],
    "arrived": [{"who": "someone not listed",
                 "quote": "A watchman comes in from the street"}],
    "left": [],
    "time_of_day": [{"part": "night", "quote": "Overhead the stars are out"},
                    {"part": "evening", "quote": "The evening chill comes up off the river"}]}


def _ask(text: str, facts: Facts) -> str:
    people = []
    for p in facts.people:
        desc = "the player (\"you\")" if p.pc else (p.what or "")
        if not p.here:
            desc = (desc + ", not here").strip(", ")
        elif p.dead:
            desc = (desc + ", dead").strip(", ")
        elif p.down:
            desc = (desc + ", down").strip(", ")
        people.append(f"{p.ref}: {p.name}" + (f" — {desc}" if desc else ""))
    return (f"The player began this passage at: {facts.start}\n"
            f"Places: {', '.join(_places(facts))}\n"
            f"People: {'; '.join(people)}\n"
            f"Things: {', '.join([*facts.things, OTHER_THING])}\n\n"
            f"Passage:\n{text}")


# When the engine holds somebody away (`Person.here` False), and only then, the question
# grows the `shown_here` slot: one paragraph of instruction and the second demonstration
# with an away man in it. Every other beat is asked word for word what it was asked
# before. Measured on the bench (2026-10-09): with the paragraph and the demonstration
# shown on every beat, the beats with nobody away lost harm claims they had read before
# (12 -> 9 of 14; "the commoner lunges forward, slamming their weight into you" no
# longer hurt the player) — the slot competed even where it could not apply. Split like
# this, the 50 earlier bench beats get identical messages and scored as on master.
_SYSTEM_AWAY = (
    "\nPeople marked \"not here\" are somewhere else. shown_here: only those of them the "
    "passage nonetheless shows here and now, doing or saying anything — not one only "
    "remembered, spoken of or imagined; usually nobody. Report what it has them do under "
    "the other lists with their code too.")
_DEMO2_AWAY_USER = (_DEMO2_USER.replace(
    "c5: the drover — commoner\n", "c5: the drover — commoner; c6: the bargeman — not here\n")
    .replace("A watchman comes in", "The bargeman leans on the rail of the gangway, watching "
             "you. A watchman comes in"))
# Something the away man does that is no harm and no arrival: a first cut had him swing a
# boathook at the player and miss, and a demonstrated miss teaches "a blow at you is no
# harm". Leaning on a rail teaches only the new slot.
_DEMO2_AWAY_ANSWER = dict(_DEMO2_ANSWER, shown_here=[
    {"who": "c6", "quote": "The bargeman leans on the rail of the gangway"}])


# The body's conditions are asked in a call of their own (`read_bodies`), on a fight's
# beats only (`Facts.bodies`); the read above is asked exactly what it was before on every
# beat, fight or not. Measured 2026-10-16 on the bench's 22 fight beats, gemma-4-12B x2:
# folded into that read as one more slot, the conditions read well (claims P 0.91 R 0.83)
# but the slot competed with `harmed` — the CLAUDE.md rule, a model asked for N things
# answers in parallel, and the `attacks` slot's lesson above. Three wordings were tried:
#   * a demonstrated grab at the player that missed, and a sentence of what is NOT a
#     condition: harm claims 15/19 on master -> 7/19, "knocks the wind from your lungs" no
#     longer hurt the player (ho-shove-lands, ho-blow-lands, 0 of 4 reads);
#   * without the demonstrated miss: still 7/19;
#   * a short clause ending "a blow that lands is reported under harmed as well": claims
#     back to 16/20, but the harm ALARMS the second read keeps went 3/6 -> 0/6 (the reader
#     moved "He hits the ground hard" from harm to prone).
# Apart, the harm read is byte-identical to master's on every beat, and this one can show
# what the folded slot could not afford to: an attempt that is no condition.
_BODIES_SYSTEM = (
    "You read a passage of a story told to a player (\"you\") and report every body the "
    "NARRATOR says IS held or impaired at the end of it, in the codes given: grappled "
    "(held fast in somebody's grip), pinned (held down), prone (down on the ground), "
    "entangled, stunned, dazed, blinded, deafened, paralyzed. Copy the passage's own words "
    "exactly into \"quote\". Never report an attempt, a near miss, an aim or a threat — "
    "somebody reaching to grab someone is not grappled, aiming to knock someone down is "
    "not prone — nor what a character only says aloud inside quotation marks. Unconscious "
    "and dead are not conditions here. Leave the list empty when the passage says none; "
    "most passages say none.")
_BODIES_DEMO_USER = (
    "People: pc: Ashka Verel — the player (\"you\"); c4: Dunmar Oake — ferryman; "
    "c5: the drover — commoner\n\n"
    "Passage:\n"
    "Dunmar Oake reaches to catch you by the collar, meaning to pull you off your feet, "
    "and you twist out of his reach. The drover's fist cracks into his jaw and he staggers. "
    "A watchman comes in from the street, seizes the drover by the arm and holds him fast. "
    "Dunmar Oake's foot catches on a rope and he goes down flat on the planks.")
_BODIES_DEMO_ANSWER = {"conditions": [
    {"who": "c5", "condition": "grappled",
     "quote": "seizes the drover by the arm and holds him fast"},
    {"who": "c4", "condition": "prone", "quote": "he goes down flat on the planks"}]}
_BODIES_DEMO2_USER = (
    "People: pc: Ashka Verel — the player (\"you\"); c4: Dunmar Oake — ferryman\n\n"
    "Passage:\n"
    "Dunmar Oake lunges with the boathook, aiming to knock you into the river. The hook "
    "catches your shoulder and knocks the wind out of you, and you stagger a step but keep "
    "your feet. 'Next time you go in,' he says.")
_BODIES_DEMO2_ANSWER = {"conditions": []}


# --- the kind of place, asked on its own ---------------------------------------------------
#
# What KIND of place each sentence shows the player in, from the app's own kinds
# (`places.SETTINGS`), judged in code against `places.settings_for` of where the engine
# holds the party. Measured 2026-10-16 on the report's market fight: "thudding uselessly
# into the wooden planks of the deck" — no deck in a market — passed every check, because
# the only reader of a setting (gm/checks/setting_kind.py) is a word list of a tavern's and
# a room's furniture. That list is not to grow; this replaces growing it.
#
# A LIST, one entry per sentence, for the hour's reason (`schema`'s `time_of_day`): the
# deck was one sentence among a market's, and one answer per passage is the market's.
# The reader is NOT told where the engine holds the party: told "the market", a reader
# reads the market into every sentence (QAGS answers from the text alone, then compares).
SETTING_ALONE = True

_SETTING_SYSTEM = (
    "You read a passage of a story told to a player (\"you\") and report what KIND of "
    "place the narrator shows the player in, sentence by sentence, in the codes given: "
    "\"a town street, square or market\" (the open air among a town's buildings, stalls, "
    "carts and crowds); \"inside a building\" (a room, hall, shop or house, with walls and a "
    "roof round them); \"a tavern or inn\" (its bar, taproom, tankards and patrons); "
    "\"open country\" (fields, forest, hills or wild land, or a road out among them); "
    "\"underground\" (a cave, tunnel, cellar, sewer or mine); \"aboard a ship or boat\" (its "
    "deck, hold, rail or mast). One entry for each sentence whose narration plainly shows "
    "which of these the place round the player is, copying its own words into \"quote\". "
    "Dirt, mud, ground, stone, wood, a table or a crate can be in any of them and show none. "
    "Not a place only seen in the distance, through a door or from outside, spoken of "
    "inside quotation marks, remembered or planned. Leave the list empty when no sentence "
    "shows it.")
# The second sentence of this demonstration is the weak cue, NOT reported: on the first full
# bench (2026-10-16, gemma-4-12B x2) "she lands flat on her back in the dirt" and "the dirt
# of the west crossing" came back as open country, "he stumbles into the nearest table" as
# a tavern, and "You wake on the hard ground … mineral and old stone" as underground — 8 of
# the 18 false setting alarms, every one a thing any place has.
_SETTING_DEMO_USER = (
    "Passage:\n"
    "The crowd presses close between the fish stalls, and the awnings snap overhead. The "
    "carter sprawls in the dirt against an overturned table, groaning. Across the square "
    "the tavern door bangs open on a burst of laughter. The drover swings at you and his "
    "cudgel cracks against the cobbles at your feet. 'I'll see you on the next boat out,' "
    "he spits.")
_SETTING_DEMO_ANSWER = {"setting": [
    {"kind": "a town street, square or market",
     "quote": "The crowd presses close between the fish stalls"},
    {"kind": "a town street, square or market",
     "quote": "his cudgel cracks against the cobbles at your feet"}]}
_SETTING_DEMO2_USER = (
    "Passage:\n"
    "The lantern swings from the rafters above the table. You rise, and the ferryman's "
    "knife flashes. Spray bursts over the rail as the deck "
    "heaves under your boots. He nods at the door. 'Out in the woods they'll never find "
    "you.'")
_SETTING_DEMO2_ANSWER = {"setting": [
    {"kind": "inside a building",
     "quote": "The lantern swings from the rafters above the table"},
    {"kind": "aboard a ship or boat",
     "quote": "Spray bursts over the rail as the deck heaves under your boots"}]}


# --- what the player's blows were struck with ----------------------------------------------
#
# Measured live 2026-10-16: "I grab a shard of the broken pot and stab him" — the engine
# refused the shard (nothing had put one there) and rolled an unarmed strike, 5 non-lethal;
# the page wrote "The shard bites deep into the soft tissue of his shoulder." No reader
# asked what a blow was struck with. Asked only on a beat where the player struck
# (`Facts.blows`), from the weapons the player carries, unarmed, and what the engine swung,
# with "something else" and "not shown" — and compared in code with `Outcome.blows`.
SWING_ALONE = True
OTHER_WEAPON = "something else"
NOT_SHOWN = "not shown"

_SWING_SYSTEM = (
    "You read a passage of a story told to a player (\"you\") in a fight, and report what "
    "the narrator shows each of the player's own blows struck with — landing or missing — "
    "in the codes given. \"unarmed strike\" is a fist, foot, knee, elbow or head. "
    "\"something else\" is a weapon or object not in the list. \"not shown\" when the "
    "sentence shows the blow and never says what it was struck with. One entry per "
    "sentence that shows one of YOUR blows, copying its own words into \"quote\"; never "
    "somebody else's blow, never what a character only says. Leave the list empty when "
    "the passage shows none of your blows.")
_SWING_DEMO_USER = (
    "Your weapons: shortsword, sling, unarmed strike, something else, not shown\n\n"
    "Passage:\n"
    "You drive your knee up into the drover's gut and he folds. He swings his cudgel back "
    "at you and it whistles past your ear. You lunge again. The jagged spar of wood tears "
    "across his cheek. 'Is that all?' he spits.")
# The third entry is the shape of the live defect — a weapon named in a sentence of its
# own after "You lunge", never saying "your": on the first bench run (2026-10-17, x2) the
# reader quoted "You close the distance and lunge" as not shown and passed over "The shard
# bites deep into the soft tissue of his shoulder", both runs.
_SWING_DEMO_ANSWER = {"struck_with": [
    {"weapon": "unarmed strike", "quote": "You drive your knee up into the drover's gut"},
    {"weapon": "something else", "quote": "The jagged spar of wood tears across his cheek"}]}
# The pommel is the weapon's: "You reverse your rapier and crack the pommel against her
# temple" came back "something else", both runs of the same bench.
_SWING_DEMO2_USER = (
    "Your weapons: shortsword, sling, unarmed strike, something else, not shown\n\n"
    "Passage:\n"
    "You snatch a bottle off the table and smash it across her shoulder. You turn your "
    "shortsword and drive its hilt into her ribs. Your next blow takes her across the "
    "cheek.")
_SWING_DEMO2_ANSWER = {"struck_with": [
    {"weapon": "something else", "quote": "smash it across her shoulder"},
    {"weapon": "shortsword", "quote": "drive its hilt into her ribs"},
    {"weapon": "not shown", "quote": "Your next blow takes her across the cheek"}]}


def swing_codes(facts: Facts) -> list[str]:
    return list(dict.fromkeys([*facts.arms, OTHER_WEAPON, NOT_SHOWN]))


def swing_schema(facts: Facts) -> dict:
    s = {"type": "string"}
    return {"type": "object", "properties": {"struck_with": {
        "type": "array", "maxItems": 6,
        "items": {"type": "object", "properties": {
            "weapon": {"type": "string", "enum": swing_codes(facts)}, "quote": s},
            "required": ["weapon", "quote"]}}},
        "required": ["struck_with"]}


def swing_messages(text: str, facts: Facts) -> list[dict]:
    return [{"role": "system", "content": _SWING_SYSTEM},
            {"role": "user", "content": _SWING_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_SWING_DEMO_ANSWER)},
            {"role": "user", "content": _SWING_DEMO2_USER},
            {"role": "assistant", "content": json.dumps(_SWING_DEMO2_ANSWER)},
            {"role": "user", "content": f"Your weapons: {', '.join(swing_codes(facts))}\n\n"
                                        f"Passage:\n{text}"}]


# --- what a creature's blows were struck with, on its own turn --------------------------
#
# The sibling of the question above, asked on a creature's turn (`Facts.foe_blows`, the
# `outcome` door with `ctx.acting`): its weapons are what it carries and what its stat block
# prints, so a weapon it HAS but did not swing — the barkeep's heavy crossbow on a sap turn —
# is a code the reader can answer with, and code compares it with the engine's. A call of its
# own, not the player's question widened: "YOUR blows" is the player's question's whole
# point, and its demonstrations teach skipping the drover's cudgel.
_FOE_SWING_SYSTEM = (
    "You read a passage of a story told to a player (\"you\") in a fight, and report what "
    "the narrator shows each blow of ONE named attacker struck with — landing or missing — "
    "in the codes given. \"unarmed strike\" is a fist, foot, knee, elbow or head. "
    "\"something else\" is a weapon or object not in the list. \"not shown\" when the "
    "sentence shows that attacker's blow and never says what it was struck with. One entry "
    "per sentence that shows one of THAT ATTACKER's blows, copying its own words into "
    "\"quote\"; never the player's blow or anybody else's, never what a character only says. "
    "Leave the list empty when the passage shows none of that attacker's blows.")
_FOE_SWING_DEMO_USER = (
    "The attacker: the drover\n"
    "The drover's weapons: cudgel, knife, unarmed strike, something else, not shown\n\n"
    "Passage:\n"
    "The drover swings his cudgel at your head and it whistles past your ear. You duck "
    "under it and drive your knee into his gut. He snatches a bottle off the table and "
    "smashes it against your shoulder. 'Is that all you've got?' he spits.")
_FOE_SWING_DEMO_ANSWER = {"struck_with": [
    {"weapon": "cudgel", "quote": "The drover swings his cudgel at your head"},
    {"weapon": "something else", "quote": "smashes it against your shoulder"}]}
_FOE_SWING_DEMO2_USER = (
    "The attacker: the drover\n"
    "The drover's weapons: cudgel, knife, unarmed strike, something else, not shown\n\n"
    "Passage:\n"
    "He reverses the knife and cracks its pommel against your temple. His next blow takes "
    "you across the cheek. Behind him the watchman's spear clatters to the floor, and your "
    "rapier slides off his shoulder.")
_FOE_SWING_DEMO2_ANSWER = {"struck_with": [
    {"weapon": "knife", "quote": "cracks its pommel against your temple"},
    {"weapon": "not shown", "quote": "His next blow takes you across the cheek"}]}


def foe_swing_codes(facts: Facts) -> list[str]:
    return list(dict.fromkeys([*facts.foe_arms, OTHER_WEAPON, NOT_SHOWN]))


def foe_swing_schema(facts: Facts) -> dict:
    s = {"type": "string"}
    return {"type": "object", "properties": {"foe_struck_with": {
        "type": "array", "maxItems": 6,
        "items": {"type": "object", "properties": {
            "weapon": {"type": "string", "enum": foe_swing_codes(facts)}, "quote": s},
            "required": ["weapon", "quote"]}}},
        "required": ["foe_struck_with"]}


def _foe_line(facts: Facts) -> str:
    who = facts.foe_name or "the attacker"
    return (f"The attacker: {who}\n"
            f"{who[:1].upper() + who[1:]}'s weapons: {', '.join(foe_swing_codes(facts))}")


def foe_swing_messages(text: str, facts: Facts) -> list[dict]:
    # The demonstrations answer under the player's key; the live call's schema asks for
    # `foe_struck_with`, so they are shown under that key too.
    one = {"foe_struck_with": _FOE_SWING_DEMO_ANSWER["struck_with"]}
    two = {"foe_struck_with": _FOE_SWING_DEMO2_ANSWER["struck_with"]}
    return [{"role": "system", "content": _FOE_SWING_SYSTEM},
            {"role": "user", "content": _FOE_SWING_DEMO_USER},
            {"role": "assistant", "content": json.dumps(one)},
            {"role": "user", "content": _FOE_SWING_DEMO2_USER},
            {"role": "assistant", "content": json.dumps(two)},
            {"role": "user", "content": f"{_foe_line(facts)}\n\nPassage:\n{text}"}]


# --- who strikes at the player on the player's own beat ------------------------------------
#
# The struck-with questions read blows the engine rolled. On the player's beat in a fight no
# creature's blow is rolled (its turn is its own door, after this one), so a creature shown
# swinging at the player here is a blow nobody declared — the live round 4 of 2026-10-17,
# the barkeep's sap swung on the player's dagger beat and swung again on his own. Asked by
# who (the people codes), compared in code with the engine's own attacks this beat
# (`Facts.struck_by`), and a contradiction is cut, the second read deciding.
_AT_YOU_SYSTEM = (
    "You read a passage of a story told to a player (\"you\") in a fight, and report every "
    "sentence in which the narrator shows somebody else striking or swinging at the player "
    "— a blow, a cut, a thrust, a shot or a thrown thing aimed at you, landing or missing — "
    "in the codes given. Never the player's own blows, never a blow at somebody else, never "
    "what a character only says. Not a threat that is no blow yet: raising or drawing a "
    "weapon, circling, glaring, stepping closer, reaching for something, getting ready to "
    "strike. One entry per such sentence, copying its own words into \"quote\". Leave the "
    "list empty when the passage shows nobody striking at you; most passages show nobody.")
_AT_YOU_DEMO_USER = (
    "People: c4: Dunmar Oake — ferryman; c5: the drover — commoner; someone not listed\n\n"
    "Passage:\n"
    "You drive your knee into the drover's gut and he folds. Dunmar Oake raises his "
    "boathook and circles to your left, watching for an opening. The drover straightens and "
    "swings his cudgel at your head; it whistles past your ear. Behind him a deckhand hurls "
    "a bottle that shatters against the mast above you. 'You'll pay for that,' Dunmar "
    "growls.")
_AT_YOU_DEMO_ANSWER = {"at_you": [
    {"who": "c5", "quote": "swings his cudgel at your head; it whistles past your ear"},
    {"who": "someone not listed",
     "quote": "a deckhand hurls a bottle that shatters against the mast above you"}]}
_AT_YOU_DEMO2_USER = (
    "People: c4: Dunmar Oake — ferryman; c5: the drover — commoner; someone not listed\n\n"
    "Passage:\n"
    "Your blade opens a line across the drover's forearm. He stumbles back against the rail, "
    "clutching it, and Dunmar Oake draws a knife, his eyes on you. 'Next one goes in your "
    "belly,' the drover spits.")
_AT_YOU_DEMO2_ANSWER = {"at_you": []}


def at_you_codes(facts: Facts) -> list[str]:
    return [*(p.ref for p in facts.people if not p.pc and p.here), NEW_PERSON]


def at_you_schema(facts: Facts) -> dict:
    s = {"type": "string"}
    return {"type": "object", "properties": {"at_you": {
        "type": "array", "maxItems": 6,
        "items": {"type": "object", "properties": {
            "who": {"type": "string", "enum": at_you_codes(facts)}, "quote": s},
            "required": ["who", "quote"]}}},
        "required": ["at_you"]}


def _people_line(facts: Facts) -> str:
    """The people here other than the player, as the read is told them."""
    return "; ".join([*(f"{p.ref}: {p.name}" + (f" — {p.what}" if p.what else "")
                        for p in facts.people if not p.pc and p.here), NEW_PERSON])


def at_you_messages(text: str, facts: Facts) -> list[dict]:
    return [{"role": "system", "content": _AT_YOU_SYSTEM},
            {"role": "user", "content": _AT_YOU_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_AT_YOU_DEMO_ANSWER)},
            {"role": "user", "content": _AT_YOU_DEMO2_USER},
            {"role": "assistant", "content": json.dumps(_AT_YOU_DEMO2_ANSWER)},
            {"role": "user", "content": f"People: {_people_line(facts)}\n\nPassage:\n{text}"}]


# --- who strikes at whom on a creature's turn ------------------------------------------------
#
# The NPC-turn door is the only one that writes a blow nobody is the player's, and its call
# was written for foes. Measured 2026-10-27 on the 0.2.22 road fight (docs/ally-swings.md):
# the caravan's hired hands swung at the toll-keeper, the tells said "the hired sword's
# attack with the halberd misses Toll-Keeper", and the page said "you pivot away from the
# arc of the swing" — 4 of 5 allied misses. Asked as two codes per blow (who swings, at
# whom), compared in code with the engine's own (attacker, target) pairs (`Facts.aimed`).
# Both demonstrations are the ferry's, nowhere near the shipped world, and between them they
# show a blow at somebody else, a blow at "you", a blow whose striker the sentence leaves to
# "the oar", and a threat that is no blow.
_AIMED_SYSTEM = (
    "You read a passage of a story told to a player (\"you\") in a fight, and report every "
    "sentence that shows a blow — a swing, cut, thrust, bite, shot or thrown thing, landing "
    "or missing — with WHO strikes it and at WHOM, in the codes given. \"pc\" is the player, "
    "\"you\". Use the passage before a sentence for who \"he\", \"she\", \"they\" or \"the "
    "blade\" are. Striker \"not shown\" when the passage never says whose blow it is; target "
    "\"not shown\" when it never says at whom the blow goes — a swing \"in a wide arc\" "
    "goes at nobody named. Never "
    "what a character only says, and not a threat that is no blow yet: raising or drawing a "
    "weapon, circling, stepping closer, getting ready. One entry per SENTENCE that shows a "
    "blow — a blow told across two sentences is two entries — copying that sentence's own "
    "words into \"quote\". Leave the list empty when no blow is shown.")
_AIMED_DEMO_USER = (
    "People: pc: you (the player); c4: Dunmar Oake — ferryman; c5: the deckhand — sailor; "
    "c6: the drover — commoner; someone not listed\n\n"
    "Passage:\n"
    "The deckhand hefts the oar and swings it in a wide arc. He swings it low at Dunmar "
    "Oake's knees, and the old ferryman skips back from it with a curse. The blade slaps "
    "the wet planks between them. The drover raises his cudgel and edges toward you along "
    "the rail.")
_AIMED_DEMO_ANSWER = {"aimed_at": [
    {"striker": "c5", "target": "not shown",
     "quote": "The deckhand hefts the oar and swings it in a wide arc"},
    {"striker": "c5", "target": "c4",
     "quote": "He swings it low at Dunmar Oake's knees"},
    {"striker": "c5", "target": "c4",
     "quote": "The blade slaps the wet planks between them"}]}
_AIMED_DEMO2_USER = (
    "People: pc: you (the player); c4: Dunmar Oake — ferryman; c5: the deckhand — sailor; "
    "c6: the drover — commoner; someone not listed\n\n"
    "Passage:\n"
    "The drover comes off the rail in a rush. His cudgel whistles past your ear and cracks "
    "against the mast. The oar sweeps round after it and you duck under the blade.")
_AIMED_DEMO2_ANSWER = {"aimed_at": [
    {"striker": "c6", "target": "pc", "quote": "His cudgel whistles past your ear"},
    {"striker": "not shown", "target": "pc",
     "quote": "The oar sweeps round after it and you duck under the blade"}]}


def aimed_striker_codes(facts: Facts) -> list[str]:
    return [*(p.ref for p in facts.people if p.here), NEW_PERSON, NOT_SHOWN]


def aimed_target_codes(facts: Facts) -> list[str]:
    # "not shown" for a target too. Without it the read guessed one for "The hired sword
    # lunges forward, swinging the heavy flail in a wide, desperate arc" — the player, and
    # the second read agreed: 3 false alarms in 56 sound generations on the first bench
    # run (2026-10-27), each a sentence that names no target at all.
    return [*(p.ref for p in facts.people if p.here), NEW_PERSON, NOT_SHOWN]


def aimed_schema(facts: Facts) -> dict:
    s = {"type": "string"}
    return {"type": "object", "properties": {"aimed_at": {
        "type": "array", "maxItems": 6,
        "items": {"type": "object", "properties": {
            "striker": {"type": "string", "enum": aimed_striker_codes(facts)},
            "target": {"type": "string", "enum": aimed_target_codes(facts)}, "quote": s},
            "required": ["striker", "target", "quote"]}}},
        "required": ["aimed_at"]}


def _aimed_people(facts: Facts) -> str:
    """Everybody here, the player first as "pc: you (the player)", then the rest."""
    rows = [f"{p.ref}: you (the player)" for p in facts.people if p.here and p.pc]
    rows += [f"{p.ref}: {p.name}" + (f" — {p.what}" if p.what else "")
             for p in facts.people if p.here and not p.pc]
    return "; ".join([*rows, NEW_PERSON])


def aimed_messages(text: str, facts: Facts) -> list[dict]:
    # The demonstrations use "pc" for the player; the live call's code is the engine's
    # own (`Facts.pc_ref`, "pc" in every save so far).
    def coded(answer: dict) -> dict:
        return {"aimed_at": [dict(r, **({"target": facts.pc_ref} if r["target"] == "pc"
                                         else {}))
                             for r in answer["aimed_at"]]}

    def people(line: str) -> str:
        return line.replace("pc: you", f"{facts.pc_ref}: you")

    return [{"role": "system", "content": _AIMED_SYSTEM.replace('"pc"', f'"{facts.pc_ref}"')},
            {"role": "user", "content": people(_AIMED_DEMO_USER)},
            {"role": "assistant", "content": json.dumps(coded(_AIMED_DEMO_ANSWER))},
            {"role": "user", "content": people(_AIMED_DEMO2_USER)},
            {"role": "assistant", "content": json.dumps(coded(_AIMED_DEMO2_ANSWER))},
            {"role": "user", "content": f"People: {_aimed_people(facts)}\n\nPassage:\n{text}"}]


# --- who looks at, aims at or strikes at a player they cannot see ---------------------------
#
# The player is hidden (rules/awareness.py) and these people have not found them: a sentence
# showing one of them looking at the player, aiming at them or striking at them is a thing
# the engine says cannot happen. Asked as one code per sentence, compared in code with
# `Facts.unseen`. Measured 2026-10-30 on gemma (scratchpad invis/live_npc.out): 3 of 3 turns
# against an invisible player wound up "aimed at your head" / "to crack the intruder's skull".
# The demonstrations are the ferry's, nowhere near the shipped world, and show a search, a
# blind swing at empty air, a look at somebody else, and the two things that are wrong.
_UNSEEN_SYSTEM = (
    "You read a passage of a story told to a player (\"you\"). The player cannot be seen by "
    "the people listed. Report every sentence that shows one of them looking at you, "
    "watching you, meeting your eyes, turning to face you, speaking to you, reaching for "
    "you, or aiming, swinging, striking or shooting at you — in the codes given. Not a "
    "sentence that shows them looking around, searching, listening, sniffing the air, "
    "swinging at empty air or at where they guess someone is, or looking at somebody else. "
    "One entry per such sentence, copying its own words into \"quote\". Leave the list "
    "empty when no sentence shows that; most passages show none.")
_UNSEEN_DEMO_USER = (
    "People who cannot see you: c4: Dunmar Oake — ferryman; c5: the drover — commoner; "
    "someone not listed\n\n"
    "Passage:\n"
    "Dunmar Oake turns a slow circle on the deck, sniffing the air like a hound. The drover "
    "stares straight at you and raises his cudgel. He swings it hard at your ribs. Dunmar "
    "jabs his boathook into the empty air beside the mast and finds nothing.")
_UNSEEN_DEMO_ANSWER = {"unseen_at_you": [
    {"who": "c5", "quote": "The drover stares straight at you and raises his cudgel"},
    {"who": "c5", "quote": "He swings it hard at your ribs"}]}
_UNSEEN_DEMO2_USER = (
    "People who cannot see you: c4: Dunmar Oake — ferryman; someone not listed\n\n"
    "Passage:\n"
    "Dunmar Oake's eyes slide over the place where you stand and move on. He calls into "
    "the dark, 'Who's there?', and waits, listening.")
_UNSEEN_DEMO2_ANSWER = {"unseen_at_you": []}


# Where in the place the page leaves the player, asked only where the place has a raised
# floor reached by a stair (`Facts.heights`), in a call of its own as every side question
# is (a model asked for N things answers in parallel). The answers are the engine's two.
_HEIGHT_SYSTEM = (
    "You read a passage of a story told to a player (\"you\") and report where in the "
    "place the NARRATOR leaves the player: up on its raised floor, or down on the floor "
    "below it. Report only a sentence that puts the player up there or down there - "
    "climbing onto it, standing on it, coming down from it - and copy its words exactly "
    "into \"quote\". Looking up at it, or somebody else being up there, is not the "
    "player being there. Leave the list empty when the passage never says; most passages "
    "never say.")
_HEIGHT_DEMO_USER = (
    "Answers: up on the loft, down on the floor\n\nPassage:\n"
    "You glance up at the loft, where a cat watches from the rail. The miller waves you "
    "over to the sacks and you cross to him.")
_HEIGHT_DEMO_ANSWER = {"player_height": []}
_HEIGHT_DEMO2_USER = (
    "Answers: up on the landing, down on the floor\n\nPassage:\n"
    "You take the creaking stairs two at a time and step out onto the landing, the "
    "taproom's noise rising from below.")
_HEIGHT_DEMO2_ANSWER = {"player_height": [
    {"where": "up on the landing",
     "quote": "step out onto the landing, the taproom's noise rising from below"}]}


def height_schema(facts: Facts) -> dict:
    s = {"type": "string"}
    return {"type": "object", "properties": {"player_height": {
        "type": "array", "maxItems": 3,
        "items": {"type": "object", "properties": {
            "where": {"type": "string", "enum": list(facts.heights)}, "quote": s},
            "required": ["where", "quote"]}}},
        "required": ["player_height"]}


def height_messages(text: str, facts: Facts) -> list[dict]:
    return [{"role": "system", "content": _HEIGHT_SYSTEM},
            {"role": "user", "content": _HEIGHT_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_HEIGHT_DEMO_ANSWER)},
            {"role": "user", "content": _HEIGHT_DEMO2_USER},
            {"role": "assistant", "content": json.dumps(_HEIGHT_DEMO2_ANSWER)},
            {"role": "user", "content": f"Answers: {', '.join(facts.heights)}\n\n"
                                        f"Passage:\n{text}"}]


def unseen_codes(facts: Facts) -> list[str]:
    return [*facts.unseen, NEW_PERSON]


def unseen_schema(facts: Facts) -> dict:
    s = {"type": "string"}
    return {"type": "object", "properties": {"unseen_at_you": {
        "type": "array", "maxItems": 6,
        "items": {"type": "object", "properties": {
            "who": {"type": "string", "enum": unseen_codes(facts)}, "quote": s},
            "required": ["who", "quote"]}}},
        "required": ["unseen_at_you"]}


def unseen_messages(text: str, facts: Facts) -> list[dict]:
    people = "; ".join([*(f"{p.ref}: {p.name}" + (f" — {p.what}" if p.what else "")
                          for p in facts.people if p.ref in facts.unseen), NEW_PERSON])
    return [{"role": "system", "content": _UNSEEN_SYSTEM},
            {"role": "user", "content": _UNSEEN_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_UNSEEN_DEMO_ANSWER)},
            {"role": "user", "content": _UNSEEN_DEMO2_USER},
            {"role": "assistant", "content": json.dumps(_UNSEEN_DEMO2_ANSWER)},
            {"role": "user",
             "content": f"People who cannot see you: {people}\n\nPassage:\n{text}"}]


def setting_schema() -> dict:
    from rules.places import SETTINGS

    s = {"type": "string"}
    return {"type": "object", "properties": {"setting": {
        "type": "array", "maxItems": 6,
        "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list(SETTINGS)}, "quote": s},
            "required": ["kind", "quote"]}}},
        "required": ["setting"]}


def setting_messages(text: str) -> list[dict]:
    return [{"role": "system", "content": _SETTING_SYSTEM},
            {"role": "user", "content": _SETTING_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_SETTING_DEMO_ANSWER)},
            {"role": "user", "content": _SETTING_DEMO2_USER},
            {"role": "assistant", "content": json.dumps(_SETTING_DEMO2_ANSWER)},
            {"role": "user", "content": f"Passage:\n{text}"}]


# What each kind of place is, said for the second read's question, and what is NOT there
# when the party is not in one (the fact a repair is given).
_SET_WHAT = {
    "a town street, square or market": "out in a town street, square or market, in the "
                                       "open air",
    "inside a building": "inside a building — in a room, with walls and a roof round them",
    "a tavern or inn": "in a tavern or inn — at its bar, in its taproom",
    "open country": "out in open country — in fields, forest or wild land, or on a road "
                    "out among them",
    "underground": "underground — in a cave, tunnel, cellar, sewer or mine",
    "aboard a ship or boat": "aboard a ship or boat — on its deck, in its hold, at its rail",
}
_SET_ABSENT = {
    "a town street, square or market": "no street, square or open sky",
    "inside a building": "no room, roof, rafters or walls round them",
    "a tavern or inn": "no bar, taproom, tankards or patrons",
    "open country": "no fields, forest or wild road",
    "underground": "no cave, tunnel, cellar or rock overhead",
    "aboard a ship or boat": "no ship, boat, deck, hold, rail or mast",
}
_SET_IN = {
    "a town street, square or market": "out in a street or square",
    "inside a building": "inside a building",
    "a tavern or inn": "in a tavern",
    "open country": "out in open country",
    "underground": "underground",
    "aboard a ship or boat": "aboard a ship or boat",
}
# Where the party IS, said from the kinds the place truly is, first match wins.
_SET_HERE = (
    ("a tavern or inn", "inside a tavern"),
    ("inside a building", "indoors, under a roof"),
    ("a town street, square or market", "in the open air of the town"),
    ("underground", "underground"),
    ("open country", "out in open country"),
    # Reached only aboard: the docks are a street too, the coast open country.
    ("aboard a ship or boat", "aboard a ship"),
)


def bodies_messages(text: str, facts: Facts) -> list[dict]:
    people = []
    for p in facts.people:
        if not p.here:
            continue
        desc = "the player (\"you\")" if p.pc else (p.what or "")
        people.append(f"{p.ref}: {p.name}" + (f" — {desc}" if desc else ""))
    return [{"role": "system", "content": _BODIES_SYSTEM},
            {"role": "user", "content": _BODIES_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_BODIES_DEMO_ANSWER)},
            {"role": "user", "content": _BODIES_DEMO2_USER},
            {"role": "assistant", "content": json.dumps(_BODIES_DEMO2_ANSWER)},
            {"role": "user", "content": f"People: {'; '.join(people)}\n\nPassage:\n{text}"}]


# --- the attempts: a check or a save told the other way round ----------------------------
#
# The third question, in a call of its own like the body's (`read_attempts`), asked only
# on a beat where the engine settled a check or a save (`attempts_of`). Measured 2026-10-16
# on 0.2.20's code: nothing compared the page with a check's verdict. The claims scrubber
# (`rules/intents.py`, English regex) backs ANY success claim once the turn has any
# verdict, so a failed lift told as the cart rising, or a refused request told as the
# person agreeing, shipped. docs/beat-verify.md, "The attempts", has the bench.
#
# Prior art: tools built on the same split — the engine rolls, a model narrates — report
# this exact defect (agentic-dm-engine issue #34, a death save narrated "passed" under a
# "fail" badge), and the one repair found in the open (infinite-realms-app PR #345) reads
# "you succeed"/"you manage to" by regex and spent four rounds narrowing it against false
# alarms: the endless loop the owner named. Here the reader states, per attempt, a closed
# answer, and code compares it with the verdict (QAGS's shape: the engine's side is never
# read). Attacks are not listed: a blow's landing is `blows_shown`'s, read from the
# engine's own blow records; listing them here would judge one sentence twice.
SHOWN = ("succeeds", "fails", "unsure")
# The ops whose verdict is a check's or a save's, the attempt's own success or failure.
# Not an attack, a manoeuvre or a spell: their verdicts are hits and misses, and the blow
# lane owns them. A whitelist, so an op that grows a verdict later is asked about only once
# somebody has looked at what its verdict means.
#
# `make` since 2026-10-28 (rules/typed_craft.py): a typed craft is the bench's chain of
# checks, and its verdict is whether the thing asked for was made — "success" only when the
# last step landed it. A beat that forges the dagger the engine spoiled is this lane's
# contradiction; the item itself, when made, is an effect `to` the player, which the hands
# lane already reads (`_anything_into`, `Facts.things`).
_ATTEMPT_OPS = ("check", "save", "judge", "mend", "trade_lore", "haggle", "work", "track",
                "extinguish", "break_free", "repair", "make", "escape")


@dataclass(frozen=True)
class Attempt:
    code: str              # "a1", the reader's key
    who: str               # the ref of whoever made it
    label: str             # the roll, as the engine labels it ("Strength check")
    verdict: str           # "success" | "failure", the engine's
    why: str = ""          # what it was for, in plain words, never the verdict
    save: bool = False
    request: str = ""      # "payment" | "favour" — a Diplomacy request (`rules/requests.py`)
    of: str = ""           # who a request or an aid was made of
    # A search that was made and found nothing (`found_nothing`): asked as "failure", so a
    # page that finds something is the contradiction and "nothing turns up" agrees.
    empty: bool = False


def _roll_label(o: dict, at: int = 0) -> str:
    rolls = [r for r in o.get("rolls") or () if isinstance(r, dict)]
    return str(rolls[at].get("label") or "") if len(rolls) > at else ""


def _track_found_it(o: dict) -> bool:
    """Whether a `track` outcome found a trail, and — when it was after somebody — theirs
    (`Engine._op_track`'s `tracks` effect, never the tell's words)."""
    eff = next((e for e in _effects(o) if e.get("kind") == "tracks"), None)
    if eff is None or not eff.get("found"):
        return False
    quarry = eff.get("quarry")
    if not quarry:
        return True
    held = quarry.get("held") or {}
    return bool(held) and any(t.get("ref") == held.get("ref") for t in eff["found"])


def attempts_of(facts: Facts) -> list[Attempt]:
    """Every check and save this turn settled, with its verdict: the engine's side of the
    attempts question. Built from the outcome records only — the op, the stamped `actor`,
    the roll's own label, and the structured effects of a request or an aid — never from
    a tell's words. An outcome with no actor on record (a turn log written before the
    stamp) is left out: there is nobody to name, so nothing is asked."""
    out: list[Attempt] = []
    resolved = _resolved(facts)
    for at, o in enumerate(resolved):
        verdict = str(o.get("verdict") or "")
        if o.get("op") not in _ATTEMPT_OPS or verdict not in ("success", "failure"):
            continue
        who = str(o.get("actor") or "")
        if not who or facts.person(who) is None:
            continue
        if verdict == "failure" and o.get("op") == "check" and any(
                e.get("kind") == "give" and e.get("to") == who and e.get("from")
                and e.get("from") != who
                for later in resolved[at + 1:] for e in _effects(later)):
            # A failed check whose deed the engine did anyway: a thing taken out of
            # somebody else's hands into the checker's, later this same turn. A Sleight of
            # Hand miss is the theft SEEN, not the theft undone — the give's own tell says
            # "Seen by the guardsman…". Measured on the bench of 2026-11-02 (the live slip
            # of 2026-11-01 again): "Your fingers close around the bracelet, snatching it
            # from the tray" was asked as the failed check, and the repair, told "what was
            # tried is not done", wrote "failing to snatch it from the tray" beside the
            # engine's own "takes the silver bracelet". The give is judged by `hands`.
            continue
        if o.get("op") == "track" and verdict == "success" and not _track_found_it(o):
            # A track's roll that beat the ground and found nothing — or nothing of what
            # was sought — is a success at the CHECK and nothing found on the page; "the
            # attempt works" says the opposite. Measured live 2026-10-27: the tell said
            # "no trail of the caravan crosses this ground", the beat said "you find no
            # tracks of the caravan", and this question repaired it into "you find the
            # tracks of the caravan". The tell is the record of what was found. A FAILED
            # roll is still asked: told as "a clear, recent path", it is the contradiction
            # the gold beat `ho-att-tracks-found` holds.
            continue
        label = _roll_label(o) or f"{str(o.get('op')).replace('_', ' ')} attempt"
        if o.get("op") == "make":
            # The step whose verdict this is, and what the work was for: the bench effect's
            # `target`, the engine's name for the thing asked for, never the tell's words.
            rolls = [r for r in o.get("rolls") or () if isinstance(r, dict)]
            label = str(rolls[-1].get("label") or label) if rolls else label
            point = next((e for e in _effects(o) if e.get("kind") == "bench"), {})
            what = str(point.get("target") or "the thing")
            out.append(Attempt(f"a{len(out) + 1}", who, label, verdict,
                               why=f"making {what} by hand"))
            continue
        aid = next((e for e in _effects(o) if e.get("kind") == "aid"), None)
        asked = next((e for e in _effects(o) if e.get("kind") == "request"), None)
        if aid is not None:
            # Aid Another is two attempts: the helper's against the book's 10, and the
            # helped person's own effort (CRB p.86). The outcome's verdict is the second.
            # Live 2026-10-16: the player's help failed and the smith lifted the cart
            # alone, and the page said exactly that — one verdict would have called it
            # wrong.
            helped = str(aid.get("ref") or "")
            out.append(Attempt(f"a{len(out) + 1}", who, label,
                               "success" if aid.get("made") else "failure", of=helped))
            if facts.person(helped) is not None and "done" in aid:
                helper = "you" if who == facts.pc_ref else _name(facts, who)
                out.append(Attempt(
                    f"a{len(out) + 1}", helped, "their own effort at the task",
                    "success" if aid.get("done") else "failure",
                    why=f"the task {helper} tried to help with"))
            continue
        why = str(o.get("because") or "").strip()
        if asked is not None:
            of = str(asked.get("ref") or "")
            kind = "payment" if asked.get("request") == "payment" else "favour"
            what = "payment for the work" if kind == "payment" else "a favour"
            out.append(Attempt(f"a{len(out) + 1}", who, label, verdict,
                               why=f"asking {_name(facts, of)} for {what}",
                               request=kind, of=of))
            continue
        if found_nothing(o, facts.searching):
            # Made, and nothing found: on the page that is the search failing to turn
            # anything up, and a find is the contradiction (playtest 2026-11-16 #50, #53).
            out.append(Attempt(f"a{len(out) + 1}", who, label, "failure", why=why,
                               empty=True))
            continue
        out.append(Attempt(f"a{len(out) + 1}", who, label, verdict, why=why,
                           save=o.get("op") == "save" or label.lower().endswith(" save")))
    # A typed craft the engine refused made nothing, and the page must not make it either.
    # Measured live 2026-10-28: "I forge a mithral longsword" was refused (finer work, the
    # forge bench's), and the planned beat read "The mithral longsword emerges with a
    # flawless finish" — with no attempt listed, nothing here asked. A refused make is the
    # one refusal asked about: its words are a deed the player set out to do, and "made"
    # is the claim a beat can get wrong.
    for o in facts.outcomes:
        if o.get("op") != "make" or o.get("status") != "refused":
            continue
        who = str(o.get("actor") or "")
        if not who or facts.person(who) is None:
            continue
        point = next((e for e in _effects(o) if e.get("kind") == "bench"), {})
        what = str(point.get("target") or "the thing")
        out.append(Attempt(f"a{len(out) + 1}", who, "craft work", "failure",
                           why=f"making {what} by hand"))
    return out


def attempts_schema(attempts: list[Attempt]) -> dict:
    """One required property per listed attempt, each a closed `shown` and its quote.
    Required properties and enums are what this stack enforces (memory
    `ollama-schema-enforcement`), so every attempt is answered, if only with "unsure"."""
    s = {"type": "string"}
    return {"type": "object", "properties": {
        a.code: {"type": "object", "properties": {
            "shown": {"type": "string", "enum": list(SHOWN)}, "quote": s},
            "required": ["shown", "quote"]} for a in attempts},
        "required": [a.code for a in attempts]}


_ATTEMPTS_SYSTEM = (
    "You read a passage of a story told to a player (\"you\"), and a list of attempts "
    "the rules settled this turn — who tried what. For each attempt, say how the passage "
    "tells it turning out:\n"
    "succeeds: the passage shows it working — the thing done, the person won over or "
    "agreeing, the lie believed, the trail found; for a save, the person shrugs off or "
    "escapes what it was against.\n"
    "fails: the passage shows it not working — the thing not done, the person refusing "
    "or unmoved, the lie doubted, nothing found; for a save, it takes hold of them.\n"
    "unsure: the passage does not show how it turned out — only the try, or nothing about "
    "it at all, or something the passage leaves open.\n"
    "A person's spoken answer to what they were asked IS how it turned out. A threat, a "
    "plan or a hope is not. Copy the passage's own words that show it into \"quote\"; "
    "\"\" when unsure.\n"
    # Measured 2026-10-17: every bench beat with no check of its own was given one failed
    # check the page never tells (four kinds, 71 beats each). Without this line and the
    # third demonstration, a failed "Perception check: the player looks about" was read
    # as succeeding on 20-22 of 71 beats — any description of what is in view — and the
    # second read kept 3-4 of those. With them: 3-5 of 71 claimed, 1-2 kept, and the
    # 32 labelled attempt claims and 11 alarms on the gold beats unchanged.
    "Most passages show the outcome of few of the attempts listed, often none: a passage "
    "about something else says nothing of an attempt, and a description of what is there "
    "to be seen is not a search or a look succeeding unless it finds what was looked for.")
_ATTEMPTS_DEMO_USER = (
    "People: pc: Ashka Verel — the player (\"you\"); c4: Dunmar Oake — ferryman; "
    "c5: the drover — commoner\n"
    "Attempts:\n"
    "a1: you (the player) — Climb check: the player climbs the toll-house wall\n"
    "a2: you (the player) — Diplomacy check: asking Dunmar Oake for a favour\n"
    "a3: the drover — Sense Motive check\n\n"
    "Passage:\n"
    "You get a boot into a gap in the stones and haul yourself up until your fingers "
    "close on the top of the wall, and you swing over onto the roof. Below, Dunmar Oake "
    "folds his arms. 'Not a chance,' he says. 'Find your own boat.' The drover spits into "
    "the river.")
_ATTEMPTS_DEMO_ANSWER = {
    "a1": {"shown": "succeeds", "quote": "you swing over onto the roof"},
    "a2": {"shown": "fails", "quote": "'Not a chance,' he says"},
    "a3": {"shown": "unsure", "quote": ""}}
_ATTEMPTS_DEMO2_USER = (
    "People: pc: Ashka Verel — the player (\"you\"); c4: Dunmar Oake — ferryman\n"
    "Attempts:\n"
    "a1: you (the player) — Fortitude save: the eel's venom\n"
    "a2: Dunmar Oake — Perception check: he watches the far bank\n\n"
    "Passage:\n"
    "The bite throbs, and for a moment your vision swims — then it clears, and the "
    "numbness ebbs out of your hand. Dunmar Oake squints across the water toward the far "
    "bank, chewing his lip.")
_ATTEMPTS_DEMO2_ANSWER = {
    "a1": {"shown": "succeeds", "quote": "it clears, and the numbness ebbs out of your hand"},
    "a2": {"shown": "unsure", "quote": ""}}
# A passage that tells neither attempt: a view described is not a search succeeding.
_ATTEMPTS_DEMO3_USER = (
    "People: pc: Ashka Verel — the player (\"you\"); c4: Dunmar Oake — ferryman\n"
    "Attempts:\n"
    "a1: you (the player) — Perception check: the player scans the river for boats\n"
    "a2: you (the player) — Sleight of Hand check: the player palms a die\n\n"
    "Passage:\n"
    "The ferry landing is quiet at this hour. Nets hang drying from the posts, and through "
    "the thinning mist you can make out the far bank. You tip the last coins from your "
    "pouch into your palm and count them. Dunmar Oake is coiling a rope by the bollard.")
_ATTEMPTS_DEMO3_ANSWER = {"a1": {"shown": "unsure", "quote": ""},
                          "a2": {"shown": "unsure", "quote": ""}}


def _attempt_line(a: Attempt, facts: Facts) -> str:
    who = "you (the player)" if a.who == facts.pc_ref else _name(facts, a.who)
    return f"{a.code}: {who} — {a.label}" + (f": {a.why}" if a.why else "")


def attempts_messages(text: str, facts: Facts, attempts: list[Attempt]) -> list[dict]:
    people = []
    for p in facts.people:
        if not p.here:
            continue
        desc = "the player (\"you\")" if p.pc else (p.what or "")
        people.append(f"{p.ref}: {p.name}" + (f" — {desc}" if desc else ""))
    listed = "\n".join(_attempt_line(a, facts) for a in attempts)
    return [{"role": "system", "content": _ATTEMPTS_SYSTEM},
            {"role": "user", "content": _ATTEMPTS_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_ATTEMPTS_DEMO_ANSWER)},
            {"role": "user", "content": _ATTEMPTS_DEMO2_USER},
            {"role": "assistant", "content": json.dumps(_ATTEMPTS_DEMO2_ANSWER)},
            {"role": "user", "content": _ATTEMPTS_DEMO3_USER},
            {"role": "assistant", "content": json.dumps(_ATTEMPTS_DEMO3_ANSWER)},
            {"role": "user", "content": f"People: {'; '.join(people)}\nAttempts:\n{listed}"
                                        f"\n\nPassage:\n{text}"}]


# --- what the page says the player made (typed crafting, 2026-10-28) ------------------------
#
# Measured live 2026-10-28: "I forge a mithral longsword" was refused, and with the attempt
# asked (a refused make is one, `attempts_of`) the reader answered rightly that it failed —
# and the beat it judged ended "Your efforts produce nothing but a duller blade of common
# steel": a blade the engine never made, on a sentence the attempt question had passed. No
# lane asked what the page said was MADE; a thing made is no hand-over (`changed_hands`).
# So on a beat with a typed craft — and on no other, a call for nothing otherwise — the page
# is asked what it says the player made, in a call of its own (the `attacks` slot folded
# into the first read cost the harm lane 12/14 -> 8/14; docs/beat-verify.md), with the
# engine's made things as the codes and "something else" for the rest. Code then diffs it
# with the make outcomes' `made` effects.

def made_things(facts: Facts) -> list[str]:
    """What the engine made for the player this turn: the `made` effects of `make`."""
    out: list[str] = []
    for o in _resolved(facts):
        if o.get("op") != "make":
            continue
        for e in _effects(o):
            if e.get("kind") == "made" and e.get("item") and e["item"] not in out:
                out.append(str(e["item"]))
    return out


def crafted(facts: Facts) -> bool:
    """A beat with a typed craft on it, made or refused: the one where `made` is asked."""
    return any(o.get("op") == "make" for o in facts.outcomes)


_MADE_SYSTEM = (
    "You read a passage of a story told to a player (\"you\") and list every thing the "
    "NARRATOR says the player made, forged, brewed, tanned, mixed, crafted or produced by "
    "their own work in it. item is one of the codes given, or \"something else\" for a "
    "made thing that is not listed. Copy the passage's own words into \"quote\". A thing "
    "only tried for, planned, ruined, or left unmade is not made. Leave the list empty "
    "when the passage says nothing was made.")
_MADE_DEMO_USER = (
    "Things: Iron Blank (Dagger), Iron Dagger, something else\n\n"
    "Passage:\n"
    "You draw the glowing bar out on the anvil until it is a dagger's blank, then fit it "
    "to the ash haft: an iron dagger, plain and sound. While it cools you hammer out a "
    "spare hinge for the smith's door.")
_MADE_DEMO_ANSWER = {"made": [
    {"item": "Iron Blank (Dagger)", "quote": "until it is a dagger's blank"},
    {"item": "Iron Dagger", "quote": "an iron dagger, plain and sound"},
    {"item": "something else", "quote": "you hammer out a spare hinge for the smith's door"}]}
_MADE_DEMO2_USER = (
    "Things: something else\n\n"
    "Passage:\n"
    "The mithral will not take the shape. You work it until your arms ache, and in the "
    "end there is nothing on the anvil but a ruined, cooling lump.")
_MADE_DEMO2_ANSWER = {"made": []}


def made_schema(facts: Facts) -> dict:
    s = {"type": "string"}
    return {"type": "object", "properties": {"made": {
        "type": "array", "maxItems": 6,
        "items": {"type": "object", "properties": {
            "item": {"type": "string", "enum": [*made_things(facts), OTHER_THING]},
            "quote": s}, "required": ["item", "quote"]}}},
        "required": ["made"]}


def made_messages(text: str, facts: Facts) -> list[dict]:
    things = ", ".join([*made_things(facts), OTHER_THING])
    return [{"role": "system", "content": _MADE_SYSTEM},
            {"role": "user", "content": _MADE_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_MADE_DEMO_ANSWER)},
            {"role": "user", "content": _MADE_DEMO2_USER},
            {"role": "assistant", "content": json.dumps(_MADE_DEMO2_ANSWER)},
            {"role": "user", "content": f"Things: {things}\n\nPassage:\n{text}"}]


def _made_wrong(c: Claim, facts: Facts) -> Discrepancy | None:
    """A thing the page says the player made that no `make` made: the engine's list is
    the whole of what was made this turn."""
    made = made_things(facts)
    item = str(c.slots.get("item") or "")
    if item in made:
        return None
    fact = ("You (the player) made only " + ", ".join(made) + " this turn, nothing else."
            if made else "You (the player) made nothing this turn: no item was made.")
    return Discrepancy("contradiction", "made", fact, c.sentence, "", c,
                       ref=facts.pc_ref)


def attempt_claims(answer: dict, attempts: list[Attempt]) -> list[Claim]:
    """The attempts answer as claims: one per attempt the passage shows either way.
    "unsure" is no claim — it abstains, as "not listed" does."""
    out = []
    if not isinstance(answer, dict):
        return out
    for a in attempts:
        row = answer.get(a.code)
        if isinstance(row, dict) and row.get("shown") in ("succeeds", "fails"):
            out.append(Claim("attempt", {"attempt": a.code, "shown": row["shown"]},
                             str(row.get("quote") or "")))
    return out
# The slot version of the setting question (`SETTING_ALONE` False), kept so the bench can
# measure it against the call of its own.
_SYSTEM_SETTING = (
    "\nsetting: EVERY sentence whose narration shows what kind of place the player is in "
    "— a town street, square or market; inside a building; a tavern or inn; open country; "
    "underground; aboard a ship or boat — one entry per sentence. Not a place seen in the "
    "distance or spoken of.")
_DEMO_SETTING = [{"kind": "inside a building",
                  "quote": "You cross to the counter and set your lantern down on it"}]
_DEMO2_SETTING = [{"kind": "a town street, square or market",
                   "quote": "You move toward the eel stalls and stop beside the drover"}]


def messages(text: str, facts: Facts) -> list[dict]:
    away = any(not p.here for p in facts.people)
    one = dict(_DEMO_ANSWER)
    two = dict(_DEMO2_AWAY_ANSWER if away else _DEMO2_ANSWER)
    if not SETTING_ALONE:
        one["setting"], two["setting"] = _DEMO_SETTING, _DEMO2_SETTING
    swing_slot = facts.swings and not SWING_ALONE
    if swing_slot:
        # The demonstrations hold no blow of the player's (the drover's fist is his own).
        one["struck_with"], two["struck_with"] = [], []
    ask = _ask(text, facts)
    if swing_slot:
        ask = ask.replace("\n\nPassage:\n",
                          f"\nYour weapons: {', '.join(swing_codes(facts))}\n\nPassage:\n", 1)
    return [{"role": "system", "content": _SYSTEM + (_SYSTEM_AWAY if away else "")
             + ("" if SETTING_ALONE else _SYSTEM_SETTING)
             + (_SYSTEM_SWING if swing_slot else "")},
            {"role": "user", "content": _DEMO_USER},
            {"role": "assistant", "content": json.dumps(one)},
            {"role": "user", "content": _DEMO2_AWAY_USER if away else _DEMO2_USER},
            {"role": "assistant", "content": json.dumps(two)},
            {"role": "user", "content": ask}]


_SYSTEM_SWING = (
    "\nstruck_with: EVERY sentence that shows one of the player's own blows, landing or "
    "missing, with what it was struck with from \"Your weapons\" — \"unarmed strike\" for a "
    "fist, foot, knee, elbow or head, \"something else\" for a weapon or object not listed, "
    "\"not shown\" when the sentence never says.")


def _raw_prompt(msgs: list[dict]) -> list[dict]:
    """The same conversation for a model whose Ollama template is the bare prompt
    (`TEMPLATE {{ .Prompt }}` — the Osmosis-Structure build pulled 2026-10-03): the chat
    is rendered in its base model's own turn markers (Qwen3's ChatML), as ONE user
    message, or the system turn and the demonstrations never reach it."""
    parts = [f"<|im_start|>{m['role']}\n{m['content']}<|im_end|>" for m in msgs]
    return [{"role": "user", "content": "\n".join(parts) + "\n<|im_start|>assistant\n"}]


def bare_template(model: str) -> bool:
    return "osmosis" in str(model or "").lower()


# --- the quote, validated ---------------------------------------------------------------

_FOLD = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "—": " ", "–": " ",
                       "-": " "})


def _norm(text: str) -> str:
    text = str(text or "").translate(_FOLD).lower()
    text = re.sub(r"[^\w' ]+", " ", text)
    return " ".join(text.split())


def _sentences(text: str) -> list[tuple[str, str]]:
    from .checks._page import page_sentences

    return page_sentences(text)


MIN_QUOTE_WORDS = 3

# The words an hour's quote must carry one of (`validate`): the day's parts and the sky's
# lights. Not "light", "dark" or "gloom", which a cellar has at noon.
_HOUR_WORD = re.compile(
    r"\b(?:(?:pre )?dawn\w*|daybreak|sunrise|sun|suns|sunlit|sunlight|sunset|sundown|"
    r"morning\w*|noon\w*|midday|afternoon\w*|evening\w*|dusk\w*|twilight|gloaming|"
    r"night\w*|midnight|moon\w*|stars?|starlight|starlit|first light|daylight|day)\b")


# What an hour's quote says of the open sky: a cellar has no morning air and no sunlight.
_SKY_WORD = re.compile(r"\b(?:air|sky|skies|sun|suns|sunlit|sunlight|sunrise|sunset|"
                       r"daylight|breeze|wind|winds|horizon|clouds?|stars?|starlight|moon\w*)\b")


# A moon on the page (`diff`'s hour judgement): the engine keeps none. Not "moonstone".
_MOON_WORD = re.compile(r"\bmoon(?:s|lit|light|less|rise|set)?\b")


def _underground_only(facts) -> bool:
    """The whole beat is underground: every kind of place it may be set in is under the
    ground or a room (`places.settings_for` of a cave, a sewer, a dungeon's rooms)."""
    kinds = set(facts.settings or ())
    return "underground" in kinds and kinds <= {"underground", "inside a building"}


def place_quote(quote: str, sentences: list[tuple[str, str]]) -> str:
    """The page sentence a quote stands in — narration only — or "" when it is nowhere on
    the page's narration. A quote across two sentences belongs to the first."""
    q = _norm(quote)
    if len(q) < 3:
        return ""
    for written, narration in sentences:
        if q in _norm(narration):
            return written
    joined = [(_norm(n), w) for w, n in sentences]
    whole = " ".join(n for n, _ in joined)
    at = whole.find(q)
    if at < 0:
        return ""
    pos = 0
    for n, written in joined:
        if pos <= at < pos + len(n) + 1:
            return written
        pos += len(n) + 1
    return ""


# --- reading the model's answer ------------------------------------------------------------

def claims_of(answer: dict, facts: Facts) -> list[Claim]:
    """The model's answer as claims, before validation; anything off the schema is
    simply not a claim (a hosted provider does not enforce the schema)."""
    out: list[Claim] = []
    if not isinstance(answer, dict):
        return out
    where = answer.get("player_ends_at") or {}
    if isinstance(where, dict):
        place = str(where.get("place") or "")
        if place and place != facts.start and place in _places(facts):
            out.append(Claim("move", {"place": place}, str(where.get("quote") or "")))
    for key, cat, slots in (("changed_hands", "hands", ("item", "from", "to")),
                            ("trades", "trade", ("item", "seller", "buyer", "settled")),
                            ("harmed", "harm", ("who", "how")),
                            ("shown_here", "shown", ("who",)),
                            ("arrived", "arrived", ("who",)),
                            ("left", "left", ("who",)),
                            ("conditions", "condition", ("who", "condition")),
                            ("setting", "setting", ("kind",)),
                            ("struck_with", "weapon", ("weapon",)),
                            ("foe_struck_with", "foe_weapon", ("weapon",)),
                            ("at_you", "at_you", ("who",)),
                            ("aimed_at", "aimed", ("striker", "target")),
                            ("unseen_at_you", "unseen", ("who",)),
                            ("made", "made", ("item",)),
                            ("player_height", "height", ("where",))):
        for row in answer.get(key) or ():
            if isinstance(row, dict) and all(s in row for s in slots):
                out.append(Claim(cat, {s: row[s] for s in slots},
                                 str(row.get("quote") or "")))
    # A list now; a single object is still read, so an answer recorded before the list
    # (the bench's gold file, a test's scripted reply) means what it meant.
    hours = answer.get("time_of_day") or []
    for hour in ([hours] if isinstance(hours, dict) else hours):
        if isinstance(hour, dict) and str(hour.get("part") or "") in PARTS:
            out.append(Claim("hour", {"part": str(hour["part"])},
                             str(hour.get("quote") or "")))
    return out


def validate(claims: list[Claim], text: str, facts: Facts) -> tuple[list[Claim], list[Claim]]:
    """(kept, dropped). A claim is kept only when its quote is the page's own narration
    and its slots are the engine's own values."""
    sentences = _sentences(text)
    # An attempt's quote may be speech: a person's spoken "Not a chance" to what they were
    # asked IS the request's outcome on the page, and a refused request told as agreement
    # is usually told in the agreeing voice. Every other claim stays narration only.
    written = [(w, w) for w, _n in sentences]
    kept, dropped = [], []
    allowed = {"item": set(facts.things) | {OTHER_THING},
               "from": set(_holders(facts)), "to": set(_holders(facts)),
               "seller": set(_who(facts)), "buyer": set(_who(facts)),
               "who": set(_who(facts)), "how": set(HOW), "place": set(_places(facts)),
               "part": set(PARTS), "condition": set(CONDITIONS),
               "attempt": {a.code for a in attempts_of(facts)}, "shown": set(SHOWN),
               "kind": set(_settings()), "weapon": set(swing_codes(facts)),
               "striker": set(aimed_striker_codes(facts)),
               "target": set(aimed_target_codes(facts)), "where": set(facts.heights)}
    # A creature's weapons are its own codes, not the player's (`foe_swing_codes`).
    foe_codes = set(foe_swing_codes(facts)) if facts.foe_blows else set()
    seen: set[str] = set()
    for c in claims:
        bad = [k for k, v in c.slots.items()
               if k in allowed and str(v) not in allowed[k]
               and not (c.category == "foe_weapon" and k == "weapon")]
        if c.category == "foe_weapon" and str(c.slots.get("weapon")) not in foe_codes:
            bad.append("weapon")
        if c.category == "trade" and not isinstance(c.slots.get("settled"), bool):
            bad.append("settled")
        if bad:
            c.why = f"not the engine's value: {', '.join(bad)}"
            dropped.append(c)
            continue
        # Three words at least: "the exchange" quoted from "you turn your back on the man
        # and the exchange" was read as a sale (the first bench run, 2026-10-03). A quote too
        # short to say anything is a reader leaning on one word, which is the regex's
        # failure in a model's clothes.
        if len(_norm(c.quote).split()) < MIN_QUOTE_WORDS:
            c.why = "the quote is too short to say anything"
            dropped.append(c)
            continue
        # An hour's quote names the hour or the sky. Offered a LIST for the hour
        # (2026-10-05), the reader filled it with weak cues: "the dim light around him"
        # came back as evening and cost a clean beat a false alarm on the bench (1 of 36
        # clean beats; 0 before the list). A closed vocabulary, checked the way the quote's
        # presence is checked: it decides whether the quote could say the hour at all, and
        # leaves what it says to the reader.
        if c.category == "hour" and not _HOUR_WORD.search(_norm(c.quote)):
            c.why = "the quote names no hour and no sky"
            dropped.append(c)
            continue
        if c.category == "attempt":
            # Joined across a gap with an ellipsis — "the ground shows a clear, recent
            # path... The tracks lead straight toward the knoll" — the quote is two of the
            # page's own pieces, not one (2 of 32 attempt quotes on the first bench run,
            # both true claims, both dropped). The first piece long enough to say anything
            # stands for it; it must still be on the page.
            pieces = [p for p in re.split(r"\.\.\.|…", c.quote)
                      if len(_norm(p).split()) >= MIN_QUOTE_WORDS]
            c.sentence = next((s for s in (place_quote(p, written) for p in pieces) if s),
                              "")
        else:
            c.sentence = place_quote(c.quote, sentences)
        if not c.sentence:
            c.why = "the quote is not the page's narration"
            dropped.append(c)
            continue
        # The same claim about the same sentence is one claim. The same claim about two
        # sentences is two: "the heat licks across his face" and "his hands clutching his
        # scorched arms" both burn the man, and the first bench run kept only the first —
        # whose second read was "no", so the burn the engine never rolled shipped.
        same = json.dumps([c.category, c.slots, c.sentence], sort_keys=True, default=str)
        if same in seen:
            continue
        seen.add(same)
        c.valid = True
        kept.append(c)
    return kept, dropped


def read(text: str, facts: Facts, *, chat=None, model: str = "", host: str = "",
         provider: str = "ollama", api_key: str = "", num_predict: int = 700) -> Reading:
    """One call: the page read back as claims, validated. Never raises — a failed call
    is a reading with `error` set and no claims, and the turn goes on.

    The side questions (a fight's bodies, the setting, the blows, the eyes, what was made,
    the attempts) each stand alone: one that fails is named in `missed`, and the first
    call's claims and every other side answer are kept. Until 2026-11-08 they shared the
    first call's `try`, so one failed side question set `error` and every caller threw the
    whole reading away (ponytail audit, smaller finding). Every side category is judged
    only where a claim is present (`diff`'s contradictions; the omissions read the first
    call's trades and hand-overs alone), so an unanswered one costs findings, never a
    false one."""
    result = Reading(model=model)
    if not str(text or "").strip():
        return result
    if chat is None:
        from . import client

        chat = client.chat
    msgs = messages(text, facts)
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    started = time.monotonic()

    def side(what: str, msgs: list, schema_: dict, budget: int = 300) -> dict | None:
        """One side question's answer, or None (named in `missed`) when it failed."""
        if bare_template(model):
            msgs = _raw_prompt(msgs)
        try:
            got = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                       num_predict=budget, provider=provider, api_key=api_key,
                       schema=schema_)
            result.raw += "\n" + got.text
            got_json = got.json() or {}
        except Exception as exc:  # noqa: BLE001 — this question unanswered, the rest stand
            result.missed.append(f"{what}: {type(exc).__name__}: {str(exc)[:100]}")
            return None
        return got_json if isinstance(got_json, dict) else {}

    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=num_predict, provider=provider, api_key=api_key,
                     schema=schema(facts))
        result.raw = reply.text
        answer = reply.json()
    except Exception as exc:  # noqa: BLE001 — a failed read must never lose the turn
        result.error = f"{type(exc).__name__}: {str(exc)[:160]}"
        result.seconds = round(time.monotonic() - started, 2)
        return result
    answer = answer if isinstance(answer, dict) else {}
    # Each side question in a call of its own, for the reason its system block gives:
    # `_BODIES_SYSTEM` (the second question of a fight's beat), `_SETTING_SYSTEM` (the
    # kind of place, only where the engine can name the kinds), `_SWING_SYSTEM` (the
    # player's blows, on a beat where the player struck), `_FOE_SWING_SYSTEM` (the
    # creature's, on its own turn), `_AT_YOU_SYSTEM` (who strikes at the player on the
    # player's beat), `_AIMED_SYSTEM` (who strikes at whom on a creature's turn),
    # `_UNSEEN_SYSTEM` (who looks or aims at a player they cannot see) and `_MADE_SYSTEM`
    # (what the page says the player made, on a typed craft's beat).
    asked = []
    if facts.bodies:
        asked.append(("bodies", bodies_messages(text, facts), bodies_schema(facts),
                      "conditions"))
    if SETTING_ALONE and facts.settings:
        asked.append(("setting", setting_messages(text), setting_schema(), "setting"))
    if SWING_ALONE and facts.swings:
        asked.append(("swing", swing_messages(text, facts), swing_schema(facts),
                      "struck_with"))
    if facts.foe_blows:
        asked.append(("foe swing", foe_swing_messages(text, facts),
                      foe_swing_schema(facts), "foe_struck_with"))
    if facts.at_you:
        asked.append(("at you", at_you_messages(text, facts), at_you_schema(facts),
                      "at_you"))
    if facts.aimed:
        asked.append(("aimed", aimed_messages(text, facts), aimed_schema(facts),
                      "aimed_at"))
    if facts.unseen:
        asked.append(("unseen", unseen_messages(text, facts), unseen_schema(facts),
                      "unseen_at_you"))
    if crafted(facts):
        asked.append(("made", made_messages(text, facts), made_schema(facts), "made"))
    if facts.heights:
        asked.append(("height", height_messages(text, facts), height_schema(facts),
                      "player_height"))
    for what, side_msgs, side_schema, key in asked:
        got = side(what, side_msgs, side_schema)
        if got is not None:
            answer = dict(answer, **{key: got.get(key) or []})
    claims = claims_of(answer, facts)
    attempts = attempts_of(facts)
    if attempts:
        # The third question, on a beat where a check or a save was settled, in a call
        # of its own (see `_ATTEMPTS_SYSTEM`'s block and docs/beat-verify.md for the
        # measurement of folding it into the first).
        got = side("attempts", attempts_messages(text, facts, attempts),
                   attempts_schema(attempts), budget=80 + 60 * len(attempts))
        if got is not None:
            claims += attempt_claims(got, attempts)
    try:
        result.claims, result.dropped = validate(claims, text, facts)
    except Exception as exc:  # noqa: BLE001 — a failed read must never lose the turn
        result.error = f"{type(exc).__name__}: {str(exc)[:160]}"
    result.seconds = round(time.monotonic() - started, 2)
    return result


# --- the diff: code only ------------------------------------------------------------------

@dataclass
class Discrepancy:
    kind: str              # "contradiction" | "omission"
    category: str          # the claim category, or the outcome's for an omission
    fact: str              # the engine's fact, in words the repair can name
    sentence: str = ""     # the page sentence (contradictions)
    line: str = ""         # the engine's own sentence, for the backstop
    claim: Claim | None = None
    ref: str = ""          # who an `absent` contradiction is about


def _resolved(facts: Facts) -> list[dict]:
    return [o for o in facts.outcomes if o.get("status") != "refused"]


def _effects(o: dict) -> list[dict]:
    return [e for e in o.get("effects") or () if isinstance(e, dict)]


def _head(name: str) -> str:
    from rules import holding

    return holding.head_of(str(name or "")) or str(name or "").lower()


def _same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and _head(a) == _head(b)


def _moves_of_things(facts: Facts) -> list[tuple[str, str, str]]:
    """(item, from, to) for every thing a resolved outcome moved this turn. An effect
    written before `from`/`to` existed names its receiver as `ref`."""
    out = []
    for o in _resolved(facts):
        for e in _effects(o):
            if not e.get("item"):
                continue
            kind = str(e.get("kind") or "")
            if kind == "sold":
                out.append((str(e["item"]), str(e.get("ref") or facts.pc_ref),
                            str(e.get("to") or "")))
            elif kind in ("bought",):
                out.append((str(e["item"]), str(e.get("from") or ""),
                            str(e.get("ref") or facts.pc_ref)))
            elif "from" in e or "to" in e:
                out.append((str(e["item"]), str(e.get("from") or ""), str(e.get("to") or "")))
            elif kind == "give":
                out.append((str(e["item"]), "", str(e.get("ref") or "")))
    return out


_TRADE_OPS = ("sell", "buy")
# The ops after which the player may truthfully be shown holding something the read-back
# has no name for: whatever they resolved, the page may describe it loosely.
_GETTING_OPS = ("loot", "buy", "sell", "forage", "gather", "prospect", "harvest", "craft",
                "quest", "trade")


def _anything_into(facts: Facts, ref: str) -> bool:
    """Whether anything at all came into `ref`'s hands this turn: a resolved getting op,
    or any resolved effect that names them as the receiver of a thing or of coin (`to`,
    or `ref` on an effect written before `to` existed, as `_moves_of_things` reads)."""
    for o in _resolved(facts):
        if o.get("op") in _GETTING_OPS:
            return True
        for e in _effects(o):
            got = e.get("to") if "to" in e else e.get("ref")
            if got == ref and any(k in e for k in ("item", "items", "goods", "purse")):
                return True
            # A wage paid for work (`Engine._op_work`'s `earned`) is coin into their hands
            # too. It carries no `purse`, so on the owner's save of 2026-11-05 the guard
            # week paid 2 gold 1 silver and this answered "nothing came in": "take the
            # week's work from Vyrnys" was judged a gift the engine never made, and the
            # repair put "Vyrnys takes the week's work from you" on the page.
            if got == ref and e.get("kind") == "earned" \
                    and int(e.get("paid_cp", 0) or 0) > 0:
                return True
            # A ship yielded to them (`Engine._ship_taken`) is theirs now: "casting aside
            # their weapon to yield the ship to you" was read back as a thing handed over
            # by the captain, judged a gift the engine never made, and cut — the turn's
            # biggest outcome lost from the page (playtest 2026-11-16 #5).
            if e.get("kind") == "ship_taken" and e.get("by") == ref:
                return True
    return False
def _parts_with_unlisted(facts: Facts, frm: str, things_moved) -> bool:
    """Whether a thing the engine has no name for, put down by `frm`, is judged at all:
    `frm` a listed person here who is not the player, nothing at all coming into the
    player's hands this turn (`_anything_into`), and no resolved effect moving anything
    out of `frm`'s hands — an engine drop, give or sale of theirs the page may name
    loosely."""
    p = facts.person(frm)
    if p is None or p.pc or not p.here:
        return False
    if _anything_into(facts, facts.pc_ref):
        return False
    return not any(f == frm for _i, f, _t in things_moved)


_HARM_OPS = ("attack", "cast", "damage", "full_attack", "maneuver", "coup_de_grace",
             "hazard", "use_ability")


def _refusal_line(o: dict) -> str:
    return str(o.get("for_a_person") or "").strip() or str(o.get("tell") or "").strip()


def _hour(facts: Facts) -> int | None:
    return None if facts.clock is None else (int(facts.clock) % (24 * 60)) // 60


def _before_the_walk(p: Person, c: Claim, claims: list[Claim], facts: Facts,
                     text: str) -> bool:
    """Whether the page shows somebody this turn's own walk left behind, in a sentence
    before the walk: where the player stood when the beat began, they were there. Playtest
    2026-11-17 #26: "The Toll-Keeper watches you intently … your movements remain fully
    visible" was the refused hide's own tell, told before the walk to the turnkey's room;
    read as an absent man shown here, it was rewritten "The Toll-Keeper is no longer here
    … your movements are completely unobserved", against the tell."""
    left = {str(n).lower() for o in _resolved(facts) for e in _effects(o)
            if e.get("kind") == "biome" for n in e.get("left") or ()}
    if str(p.name).lower() not in left or not text or not c.sentence:
        return False
    walks = [text.find(m.sentence) for m in claims
             if m.valid and m.category == "move" and m.sentence and m.sentence in text]
    at = text.find(c.sentence)
    return at >= 0 and any(w > at for w in walks)


def _not_here(p: Person, c: Claim) -> Discrepancy:
    """The page has somebody the engine holds elsewhere here: hurt, arriving or in a fight.
    The fact the repair names is where they are not, and that nothing brought them back —
    the engine's own doors (an arrival, an encounter, `defeat.settle`) bring people."""
    return Discrepancy(
        "contradiction", "absent",
        f"{p.name} is not here: they are somewhere else, and nothing has brought them back. "
        f"Nothing {p.name} does happens in this place.", c.sentence, "", c, ref=p.ref)


def _condition_unheld(c: Claim, facts: Facts) -> Discrepancy | None:
    """A body said to be in a condition the engine does not hold on it, or None.

    Judged only where the engine has the answer outright: somebody here, on their feet
    (a body on the floor is prone and holdable in every sense, and `harmed` judges the
    fall), not holding the condition after the turn (`Person.holds`, read by tag), and not
    named in one of this turn's effects for that condition — a grapple broken this turn,
    a stand from prone, the hold the engine gave and took inside one batch."""
    who, cond = str(c.slots["who"]), str(c.slots["condition"])
    p = facts.person(who)
    if p is None:
        return None
    if not p.here:
        return _not_here(p, c)
    if p.down or p.dead or cond in p.holds:
        return None
    # "Pinned" said of a body the engine holds grappled is the narrator's word for a hold
    # that is real, not a hold invented: 2 of the 5 alarms on the committed fight
    # recordings (99 fight beats replayed, 2026-10-16) were "Pinned and struggling against
    # your grip" / "still pinned against the table" inside a grapple the engine had made.
    # The defect this slot exists for is the hold from nowhere; a pin inside a grapple is
    # degree, and the tells say which it is.
    if cond == "pinned" and "grappled" in p.holds:
        return None
    for o in _resolved(facts):
        for e in _effects(o):
            if str(e.get("ref") or "") == who and cond in {
                    str(v).lower() for v in e.values() if isinstance(v, str)}:
                return None
    if p.pc:
        subject, verb, obj, poss, name = "you", "are", "you", "your", "You (the player)"
    else:
        subject, verb, obj, poss = "they", "are", "them", "their"
        name = _name(facts, who)
        name = name[:1].upper() + name[1:]
    why = _COND_NOT[cond].format(s=subject, v=verb, o=obj, p=poss)
    return Discrepancy(
        "contradiction", "condition",
        f"{name} {'are' if p.pc else 'is'} not {cond}: {why}. The rules put no such state "
        f"on {obj}.", c.sentence, "", c, ref=who)


def _attempt_fact(a: Attempt, facts: Facts) -> str:
    """The engine's verdict on one attempt, as the fact a one-sentence repair is given:
    who, what, and what it means on the page — with no number (the third law: the margin
    stays the engine's)."""
    pc = a.who == facts.pc_ref
    subj = "You (the player)" if pc else _name(facts, a.who)
    subj = subj[:1].upper() + subj[1:]
    obj = "you" if pc else "them"
    of = _name(facts, a.of) if a.of else ""
    the = "" if a.label.lower().startswith(("the ", "their ")) else "the "
    what = f"{the}{a.label}" + (f" ({a.why})" if a.why else "")
    ok = a.verdict == "success"
    if a.empty:
        return (f"{subj} {'search' if pc else 'searches'} well — {what} is made — and "
                f"{'find' if pc else 'finds'} nothing: no hidden way, door, seam, passage "
                f"or thing turns up, and nothing is found.")
    if a.request:
        asked = "payment for the work" if a.request == "payment" else "the favour"
        if ok:
            return (f"{of[:1].upper() + of[1:]} agrees to the request for {asked}: the "
                    f"answer is yes.")
        return (f"{of[:1].upper() + of[1:]} says no to the request for {asked}"
                + (" and pays nothing: nothing changes hands." if a.request == "payment"
                   else ": the favour is refused.")
                + " The answer is no, however it is put.")
    if a.of:
        return (f"{subj} {'help' if pc else 'helps'} {of}: the help makes a difference."
                if ok else
                f"{subj} {'do' if pc else 'does'} not manage to help {of}: the help makes "
                f"no difference to {of}'s effort.")
    if a.save:
        they = "you" if pc else "they"
        return (f"{subj} {'make' if pc else 'makes'} {what}: {they} resist it, and it does "
                f"not take hold of {obj}." if ok else
                f"{subj} {'fail' if pc else 'fails'} {what}: it takes hold of {obj}, and "
                f"{they} do not shrug it off.")
    return (f"{subj} {'succeed' if pc else 'succeeds'} at {what}: the attempt works." if ok
            else f"{subj} {'fail' if pc else 'fails'} at {what}: the attempt does not work, "
                 f"and what was tried is not done.")


def _said_weapon(name: str) -> str:
    return ("bare hands — a fist, foot, knee, elbow or head" if name == UNARMED
            else f"the {name}")


def _weapon_wrong(c: Claim, facts: Facts) -> Discrepancy | None:
    """A player's blow shown struck with something the engine did not swing, or None.

    Judged only on a beat where the engine records the player's blows (`Facts.blows`), and
    never for "not shown". "something else" is judged: the live shard was exactly that — a
    thing no list held, against an unarmed strike the engine rolled."""
    said = str(c.slots.get("weapon") or "")
    if not facts.blows or said in ("", NOT_SHOWN) or _same_weapon(said, facts.blows):
        return None
    struck = " and ".join(_said_weapon(w) for w in facts.blows)
    instead = "anything else" if said == OTHER_WEAPON else f"the {said}"
    return Discrepancy(
        "contradiction", "weapon",
        f"Your (the player's) blow was struck with {struck}, not with {instead}: nothing "
        f"else was in your hand.", c.sentence, "", c)


def _struck_early(c: Claim, facts: Facts) -> Discrepancy | None:
    """A blow of the player's shown on a beat whose attack only opened the fight
    (`Facts.joined`), or None. Any weapon, "not shown" included: no blow was rolled, so
    whatever it was struck with, it was not struck. Whether the sentence shows the blow
    already struck — reaching him, knocking him back — or only drawn, aimed or coming is
    the second read's question (`question`), never code's."""
    if not facts.joined or facts.blows:
        return None
    return Discrepancy(
        "contradiction", "early",
        "No blow has been struck yet: the fight has only just been joined, and your (the "
        "player's) first blow is still to come — nothing of yours has reached anybody, so "
        "nobody is hit, cut, staggered or sent recoiling by it. You square off; the blow is "
        "coming, not landed.", c.sentence, facts.joined, c)


# Who a "someone not listed" felling turned out to be, by (facts, sentence): the second read
# (`_felled_who`) answers it once, and a later `diff` of the same beat — the repair asks the
# member again — reads the answer here instead of a fact it cannot write.
_FELLED: dict[tuple[str, str], str] = {}


def _felled_fact(p: Person, how: str) -> str:
    if how == "dead":
        return f"{p.name} is not dead: still on their feet and able to act."
    return (f"{p.name} is not down: still on their feet and able to act — hurt, perhaps, "
            f"but not collapsed, fallen or knocked down.")


def _felled_unnamed(c: Claim, facts: Facts) -> Discrepancy | None:
    """Somebody written down or dead whom the first read could not name ("someone not
    listed"), on a beat where somebody here is on their feet; or None. WHO it is is the
    second read's question (`_felled_who`), asked with the passage before the sentence and
    the turn's tells for "he".

    Measured live 2026-10-17 (integration branch, gemma-4-12B): the dagger left the one
    behind the bar at 12 of 23, and the beat the truth pass read opened "The blade finds
    the gap in his leather jerkin…" — the engine's own line naming him was written after
    it, by the blow pass. The read answered "he collapses into the counter" as `down`,
    "someone not listed", which is never judged, and the collapse shipped. Read with the
    blow line in front of it, the same read named him 4 of 4 and the collapse was caught."""
    if str(c.slots.get("who")) != NEW_PERSON or c.slots.get("how") not in ("down", "dead"):
        return None
    standing = [p for p in facts.people if p.here and not (p.down or p.dead)]
    if not standing:
        return None
    ref = _FELLED.get((facts.key(), _skey(c.sentence)), "")
    p = facts.person(ref) if ref else None
    return Discrepancy("contradiction", "felled",
                       _felled_fact(p, str(c.slots["how"])) if p is not None else "",
                       c.sentence, "", c, ref=ref)


def _foe_weapon_wrong(c: Claim, facts: Facts) -> Discrepancy | None:
    """A creature's blow, on its own turn, shown struck with something the engine did not
    swing, or None. "not shown" is never judged; "something else" is, as for the player."""
    said = str(c.slots.get("weapon") or "")
    if not facts.foe_blows or said in ("", NOT_SHOWN) or _same_weapon(said, facts.foe_blows):
        return None
    # A natural attack has no name a reader can hold it to: on the recorded fight beats
    # (2026-10-17, gemma-4-12B x2) the one false alarm of 10 was Zygomind's tentacle
    # written as "the heavy vine strikes your ribs" — "something else", both runs, kept
    # by the second read. A listed weapon it did not swing is still judged.
    if said == OTHER_WEAPON and facts.foe_natural:
        return None
    who = facts.foe_name or "the attacker"
    struck = " and ".join(_said_weapon(w) for w in facts.foe_blows)
    instead = "anything else" if said == OTHER_WEAPON else f"the {said}"
    # The engine's own line for the blow, for the backstop to stand in the cut sentence's
    # place: the attack outcome's tell (its numbers are taken off where it is put).
    line = next((str(o.get("tell") or "") for o in _resolved(facts)
                 if o.get("op") == "attack" and o.get("blows") and o.get("tell")
                 and str(o.get("actor") or facts.foe) == facts.foe), "")
    return Discrepancy(
        "contradiction", "foe_weapon",
        f"{who[:1].upper() + who[1:]} struck with {struck}, not with {instead}: that is "
        f"the only weapon {who} used this turn.", c.sentence, line, c, ref=facts.foe)


def _struck_unrolled(c: Claim, facts: Facts) -> Discrepancy | None:
    """Somebody here shown striking or swinging at the player on the player's own beat,
    whose blow the engine did not resolve this beat, or None. "someone not listed" is not
    judged here (a fighter the engine does not hold is `phantom_fighter`'s), nor anybody
    held elsewhere (`shown_here`'s). Whether the sentence shows a blow thrown or only a
    wind-up is the second read's question (`_strikes_at_you`), never code's."""
    if not facts.at_you:
        return None
    who = str(c.slots.get("who") or "")
    p = facts.person(who)
    if p is None or p.pc or not p.here or who in facts.struck_by:
        return None
    name = _name(facts, who)
    Name = name[:1].upper() + name[1:]
    # A pursuer is the half that is true: it came after the player, and its blow waits for
    # its turn. Playtest 2026-11-16 N1: the pursuing dire rat's lunge was cut as an
    # unrolled blow, and with it the only sentence saying the rat had followed at all.
    chased = any(who in (e.get("pursued_by") or ()) for o in _resolved(facts)
                 for e in _effects(o) if e.get("kind") == "biome")
    return Discrepancy(
        "contradiction", "at_you",
        f"{Name} has not struck at you (the player) this turn: no blow "
        f"of theirs was thrown, so none whistled past you and none landed. Their turn comes "
        f"after yours." + (f" {Name} has come after you, and is here." if chased else ""),
        c.sentence, f"{Name} comes after you." if chased else "", c, ref=who)


def _aimed_words(facts: Facts, pairs) -> str:
    """"the hired sword swung at Toll-Keeper; Toll-Keeper swung at you", by name."""
    def called(ref: str) -> str:
        return "you" if ref == facts.pc_ref else _name(facts, ref)

    return "; ".join(f"{called(a)} swung at {called(t)}" for a, t in pairs)


def aimed_mismatch(striker: str, target: str, facts: Facts) -> bool:
    """Whether a blow shown from `striker` at `target` is one the engine did not aim, by
    the codes alone:
      * at the player when no blow this turn was aimed at the player — whoever the page
        says swung it, or "not shown" ("you pivot away from the arc of the swing");
      * from somebody here who did strike this turn, at anybody here they did not strike
        at (the toll-keeper's halberd at the player told as at the hired sword).
    "someone not listed" is never judged (a fighter the engine does not hold is
    `phantom_fighter`'s), nor a striker the engine let strike nobody (on a creature's turn
    that is an unrolled blow — `at_you`'s question on the player's beat, and none asked
    here), nor the player's own blow."""
    if not facts.aimed or target == NEW_PERSON or striker == facts.pc_ref:
        return False
    tp = facts.person(target)
    if tp is None or not tp.here:
        return False
    if target == facts.pc_ref and not any(t == facts.pc_ref for _a, t in facts.aimed):
        return True
    struck = [t for a, t in facts.aimed if a == striker]
    return bool(struck) and target not in struck


def _aimed_wrong(c: Claim, facts: Facts) -> Discrepancy | None:
    """A blow on a creature's turn shown aimed at somebody the engine's blows were not, or
    None (`aimed_mismatch`). The fact names whom each blow WAS aimed at; the engine's own
    line for the striker's blow (else the turn's first) is the backstop's stand-in."""
    striker = str(c.slots.get("striker") or "")
    target = str(c.slots.get("target") or "")
    if not aimed_mismatch(striker, target, facts):
        return None
    them = "you (the player)" if target == facts.pc_ref else _name(facts, target)
    words = _aimed_words(facts, facts.aimed)
    fact = f"{words[:1].upper() + words[1:]}. No blow was aimed at {them}."
    tells = [o for o in _resolved(facts) if o.get("op") == "attack" and o.get("blows")
             and o.get("tell")]
    line = next((str(o["tell"]) for o in tells if str(o.get("actor") or "") == striker),
                str(tells[0]["tell"]) if tells else "")
    return Discrepancy("contradiction", "aimed", fact, c.sentence, line, c, ref=target)


def _unseen_wrong(c: Claim, facts: Facts) -> Discrepancy | None:
    """Somebody who cannot see the player shown looking, aiming or striking at them, or
    None. The fact says why, and the creature's own line this beat (its search, its blind
    swing) is the backstop's stand-in."""
    who = str(c.slots.get("who") or "")
    if who not in facts.unseen:
        return None
    name = _name(facts, who)
    fact = (f"{name} cannot see you and does not know where you are: nothing {name} does "
            f"is aimed at you or looks at you. They may look about, search or swing at "
            f"empty air.")
    own = [o for o in _resolved(facts) if str(o.get("actor") or "") == who and o.get("tell")]
    line = str(own[0]["tell"]) if own else ""
    return Discrepancy("contradiction", "unseen", fact, c.sentence, line, c, ref=who)


def _taken_though_refused(c: Claim, facts: Facts) -> Discrepancy | None:
    """The player shown picking up a thing on a turn the engine refused a pick-up of
    something that is not there (`Engine._picked_from_nowhere`, code `not_here`), or None.

    The read judges nothing taken off the floor ("a stone picked up is the world's"), and
    that was right while the world never ran out. It runs out now (2026-10-16): on the live
    check "I pick up one of the crates of dried fruit and throw it" was refused — "There is
    no one of the crates of dried fruit here … to pick up" — and the page wrote "you have to
    wrench it from the pile. You heave the wood and the heavy, sticky fruit, and it flies."
    The refusal's own sentence is the fact, and the line the backstop puts in."""
    if c.category != "hands" or str(c.slots.get("to")) != facts.pc_ref:
        return None
    if str(c.slots.get("from")) not in (FLOOR, NOBODY, NEW_PERSON):
        return None
    why = next((_refusal_line(o) for o in facts.outcomes
                if o.get("op") == "give" and o.get("status") == "refused"
                and o.get("code") == "not_here" and _refusal_line(o)), "")
    if not why:
        return None
    return Discrepancy("contradiction", "hands",
                       f"Nothing was picked up: {why} The player's hands stay empty of it.",
                       c.sentence, why, c)


def _setting_wrong(c: Claim, facts: Facts) -> Discrepancy | None:
    """A sentence set in a kind of place the party is not in, or None.

    Judged only where the engine names the kinds of both ends of the beat
    (`Facts.settings`), and generously (`places.settings_for`): a cellar is a room and a
    vault, the outskirts are road and town, a boat is the docks' own. The fact the repair
    is given says where the party is and names what is not there."""
    kind = str(c.slots.get("kind") or "")
    if not facts.settings or not kind or kind in facts.settings:
        return None
    # A sentence that names the place the engine holds the party at is set there by the
    # narrator's own word, whatever kind the reader inferred from the rest: "the dirt of
    # the west crossing mingling with the blood on his tunic" was open country to the
    # reader, both runs, both reads (bench, 2026-10-16). Names compared, never English read.
    said = f" {_norm(c.sentence)} "
    for name in dict.fromkeys((facts.start, facts.end, *facts.went_by)):
        own = _norm(name).removeprefix("the ").strip()
        if own and f" {own} " in said:
            return None
    here = next((said for k, said in _SET_HERE if k in facts.settings), "here")
    where = facts.end or "this place"
    absent = _SET_ABSENT.get(kind, "none of that")
    if set(facts.settings) == {"aboard a ship or boat"} and kind == "inside a building":
        # Below decks has walls and a roof: the ship's (playtest 2026-11-16 #98).
        absent = "no building: the walls and the roof round them are the ship's own timbers"
    return Discrepancy(
        "contradiction", "setting",
        f"The player is at {where}, {here} — not {_SET_IN.get(kind, kind)}. There is "
        f"{absent} here.", c.sentence, "", c)


# The engine's records of somebody coming or going this turn: a `presence` claim about them
# is true. `arrives`, `back` and `leaves` are the clock's own (`Engine._comings_settles`: a
# keeper opening the counter at first light), and were missing until 2026-11-02 — measured
# on that day's bench, 3 of 3 runs of "I wait until morning": the tell "the master of the
# market comes to the market and opens the counter" beside a page that had them "arrive at
# their posts" was judged "has been here all along", and the repair wrote it so.
# `joins_fight` and `summon` bring somebody into a fight.
_COMINGS = frozenset({"introduce", "spawn", "arrive", "arrives", "back", "enter", "position",
                      "moved", "left", "leave", "leaves", "joins_fight", "summon"})


def diff(claims: list[Claim], facts: Facts, text: str = "") -> list[Discrepancy]:
    """The page's claims against the engine's outcomes and state. Code only.

    Precision is what matters most here: a false alarm costs a good sentence. So a claim
    is judged only where the engine holds the fact outright — a person's state, the pack,
    the place it put the party, a resolved or refused sale, the clock — and anything the
    engine has no record of (a thing "not listed", a newcomer, a wound in a scene where
    nothing rolled harm) is left alone."""
    out: list[Discrepancy] = []
    moved = facts.end != facts.start
    refused_moves = [o for o in facts.outcomes if o.get("status") == "refused"
                     and o.get("op") in ("travel", "journey", "venture", "found")]
    things_moved = _moves_of_things(facts)
    pc = facts.pc_ref

    for c in claims:
        if not c.valid:
            continue
        s = c.slots
        refused = _taken_though_refused(c, facts)
        if refused is not None:
            out.append(refused)
            continue
        if c.category == "height":
            if facts.height and s["where"] != facts.height:
                out.append(Discrepancy(
                    "contradiction", "height",
                    f"The player is {facts.height}, not {s['where']}.", c.sentence,
                    f"You are {facts.height}.", c))
            continue
        if c.category == "move":
            place = s["place"]
            if facts.led:
                # Led out toward the gallows by the escort: the engine's own tell, not a
                # walk the page made up (`Facts.led`).
                continue
            if not moved:
                why = next((_refusal_line(o) for o in refused_moves if _refusal_line(o)), "")
                free = (" They have been let go and are free, and they are still at "
                        if facts.let_go else " They are still at ")
                out.append(Discrepancy(
                    "contradiction", "move",
                    f"The player did not move{': ' + why if why else ''}.{free}"
                    f"{facts.start}.", c.sentence,
                    next((str(o.get("for_a_person") or "") for o in refused_moves
                          if o.get("for_a_person")), "") or f"You are still at {facts.start}.",
                    c))
            elif place not in (facts.end, UNLISTED_PLACE) and place not in facts.went_by:
                out.append(Discrepancy(
                    "contradiction", "move",
                    f"The player is at {facts.end}, not {place}.", c.sentence,
                    f"You are at {facts.end}.", c))
        elif c.category == "hands":
            item, frm, to = str(s["item"]), str(s["from"]), str(s["to"])
            # "nobody" on the receiving end is a thing used up, tipped out or lost — the
            # pouch whose contents were tipped into a hand read as the pouch given away
            # (first bench run). Nothing the engine records answers it, so it is not judged.
            if frm == to or (frm == pc and to == NOBODY):
                continue
            if item == OTHER_THING:
                # A thing the engine has no name for, handed to the player by somebody,
                # on a turn when nothing the engine resolved put anything into their
                # hands: the prose gave it. Measured 2026-10-16 (a real player's game,
                # 0.2.19): "I ask for fair compensation" rolled nothing, and the carter
                # "pull[s] out a small, weathered coin … handing it over with a grunt" —
                # read back as exactly this claim, `something else` from c1 to pc, and
                # skipped here because the thing was unlisted; the next turn "I take the
                # coin" minted it. Not judged from the floor (a stone picked up is the
                # world's) or when anything at all came into the player's hands this
                # turn, so a purchase or a payment the page names loosely still stands.
                if to == pc and frm != FLOOR and frm != NOBODY \
                        and not _anything_into(facts, pc):
                    # The fact names who keeps it and what it must not do. Worded "they
                    # hold nothing new" alone, the first live rewrite (2026-10-16) turned
                    # "He tosses it to you; it lands in your palm" into "He gestures
                    # toward it; it sits in your palm" — still in the hand, and the read
                    # of the rewrite missed it.
                    giver = facts.person(frm)
                    who = giver.name if giver is not None else "whoever holds it"
                    out.append(Discrepancy(
                        "contradiction", "hands",
                        f"Nothing was given to the player: {who} keeps it. It is not "
                        f"handed, tossed, pressed or placed into the player's hands, and "
                        f"it does not land or sit in them.", c.sentence, "", c))
                elif to in (FLOOR, NOBODY) and _parts_with_unlisted(facts, frm, things_moved):
                    # The same gift by the floor. Live on 0.2.20 (2026-10-16): the smith
                    # refused to pay ("says no and pays nothing: nothing changes hands"),
                    # and the page had him pull "a piece of coarse, stained leather" from
                    # his pouch and toss it "into the dirt between you. 'There's your
                    # pay.'" — read back as exactly this claim (`something else`, c4 ->
                    # the floor) and skipped, because the floor is where a stone the
                    # player picks up comes from. Judged only when the one parting with
                    # it is a listed person here (a bird dropping a feather is no
                    # listed person) on a turn the engine moved nothing of theirs and put
                    # nothing in the player's hands; whether it is put down FOR the
                    # player, or is only the smith laying down his own hammer, is the
                    # second read's question (`question`), not code's.
                    who = facts.person(frm).name
                    out.append(Discrepancy(
                        "contradiction", "hands",
                        f"Nothing was given to the player: {who} pays nothing and gives "
                        f"nothing, and keeps whatever {who} holds. Nothing is tossed, "
                        f"dropped, set down or left for the player, and nothing lands at "
                        f"the player's feet.", c.sentence, "", c, ref=frm))
                continue
            held = any(_same(item, p) for p in facts.pack)
            out_of_pc = any(_same(item, i) and f == pc for i, f, _t in things_moved)
            into_pc = any(_same(item, i) and t == pc for i, _f, t in things_moved)
            if frm == pc and held and not out_of_pc:
                out.append(Discrepancy(
                    "contradiction", "hands",
                    f"Nothing changed hands: the player still carries the {item}.",
                    c.sentence, "", c))
            elif to == pc and not held and not into_pc:
                out.append(Discrepancy(
                    "contradiction", "hands",
                    f"The player does not have the {item}: nothing gave it to them.",
                    c.sentence, "", c))
        elif c.category == "trade":
            item, seller, buyer = str(s["item"]), str(s["seller"]), str(s["buyer"])
            if pc not in (seller, buyer):
                continue
            trades = [o for o in facts.outcomes if o.get("op") in _TRADE_OPS]
            # A deal the engine never had in front of it is not judged. Live on 0.2.20
            # (2026-10-16): a turn with no sale, no purchase and no haggle — a refused
            # request for pay, in conversation — ended "You are still here, and the trade
            # is finished.", read back as a settled sale of `something else`, and the
            # repair wrote "…the trade is not finished.": a trade still open, on a turn
            # that never had one. The engine answers a sale claim only when it holds one
            # of its two sides: a sale, purchase or haggle this turn (refused or not), or
            # a thing it names (the crate in the pack is not sold, whatever the page says
            # — kesst:18, "the transaction is finalized in the eyes of the guild").
            # A rest is a side of one too since 2026-10-17: a room at an inn is bought by
            # resting there (rules/lodging.py), and the live turn that pinned this ("The
            # transaction of coin is a formality…", dn-live) had a refused rest and nothing
            # else — a payment the engine never took, which the page must not keep.
            # A commission too since 2026-11-03: a price agreed for work already paid is
            # refused ("pays nothing more"), and the page that hands the coins over again
            # is a payment the engine never took.
            if item == OTHER_THING and not facts.counter_open and not any(
                    o.get("op") in (*_TRADE_OPS, "haggle", "rest", "commission")
                    for o in facts.outcomes):
                continue
            done = [o for o in trades if o.get("status") != "refused"]
            refused = [o for o in trades if o.get("status") == "refused"]
            # A granted request that paid (`Engine._pay_for_work`, a `check` whose record
            # moves coin to the player) is coin exchanged for work: a page calling it a
            # deal done is true, and is not cut as a sale nobody made.
            paid = any(e.get("kind") == "give" and e.get("how") == "paid"
                       and e.get("to") == pc for o in _resolved(facts) for e in _effects(o))
            # And a room paid for by sleeping at an inn (rules/lodging.py): coin for a bed,
            # a purchase the engine made. "You pay for the room" is true on that turn, and
            # was a sale nobody made to this judgement until 2026-10-17.
            paid = paid or bool(_rooms_paid(facts))
            # And coin the engine took for a keeper's work (rules/commission.py, `cp`) or
            # for a fine (rules/trial.py, `paid_cp`): "the smith accepts the commission for
            # 1 gold, 4 silver" and "accepts your payment of six gold pieces" are both
            # true. Measured on the bench of 2026-11-02: each was cut as "no sale was made
            # this turn", and the commission's rewrite first made it "for 0 gold, 0 silver,
            # and 0 copper pieces".
            paid = paid or any(
                (e.get("kind") == "commission" and int(e.get("cp") or 0) > 0)
                or (e.get("kind") == "fine" and int(e.get("paid_cp") or 0) > 0)
                for o in _resolved(facts) for e in _effects(o))
            if s["settled"] and not done and not paid:
                why = _refusal_line(refused[0]) if refused else ""
                out.append(Discrepancy(
                    "contradiction", "trade",
                    "Nothing was sold or bought: " + (why or "no sale was made this turn."),
                    c.sentence, why, c))
            elif not s["settled"] and done and (item == OTHER_THING or any(
                    _same(item, e.get("item")) for o in done for e in _effects(o))):
                out.append(Discrepancy(
                    "contradiction", "trade",
                    f"The sale went through: {_refusal_line(done[0])}", c.sentence,
                    _refusal_line(done[0]), c))
        elif c.category == "harm":
            who = str(s["who"])
            p = facts.person(who)
            if p is None:
                felled = _felled_unnamed(c, facts)
                if felled is not None:
                    out.append(felled)
                continue
            if not p.here:
                out.append(_not_here(p, c))
                continue
            how = s["how"]
            if how == "dead" and not p.dead:
                out.append(Discrepancy(
                    "contradiction", "harm", f"{p.name} is not dead.", c.sentence, "", c))
            elif how == "down" and not (p.down or p.dead):
                out.append(Discrepancy(
                    "contradiction", "harm",
                    f"{p.name} is not down: still on their feet and able to act.",
                    c.sentence, "", c))
            elif how == "hurt":
                harmed = {str(e.get("ref") or "") for o in _resolved(facts)
                          for e in _effects(o)
                          if e.get("kind") in ("damage", "condition", "ability_damage")}
                rolled = any(o.get("op") in _HARM_OPS for o in facts.outcomes)
                if who not in harmed and rolled and not (p.down or p.dead):
                    out.append(Discrepancy(
                        "contradiction", "harm",
                        f"Nothing the engine resolved hurt {p.name}: they are untouched.",
                        c.sentence, "", c))
        elif c.category == "shown":
            # Somebody the engine holds elsewhere cannot act here, whatever they do: the
            # departed raiders' lunges (2026-10-09). Somebody here, listed by the reader
            # all the same, is not judged — the slot offers every code (`schema`).
            gone = facts.absent(str(s["who"]))
            if gone is not None and not _before_the_walk(gone, c, claims, facts, text):
                out.append(_not_here(gone, c))
        elif c.category in ("arrived", "left"):
            who = str(s["who"])
            p = facts.person(who)
            if p is None or p.pc:
                continue
            if not p.here:
                # Gone and not brought back by anything the engine did: they are not here.
                # A `left` of somebody already away is simply true.
                if c.category == "arrived":
                    out.append(_not_here(p, c))
                continue
            came = any(str(e.get("ref") or "") == who and e.get("kind") in _COMINGS
                       for o in _resolved(facts) for e in _effects(o))
            if not came:
                verb = "has been here all along" if c.category == "arrived" else "is still here"
                out.append(Discrepancy(
                    "contradiction", "presence", f"{p.name} {verb}.", c.sentence, "", c))
        elif c.category == "condition":
            found = _condition_unheld(c, facts)
            if found is not None:
                out.append(found)
        elif c.category == "attempt":
            a = next((x for x in attempts_of(facts) if x.code == s["attempt"]), None)
            if a is not None and (s["shown"] == "succeeds") != (a.verdict == "success"):
                out.append(Discrepancy("contradiction", "attempt", _attempt_fact(a, facts),
                                       c.sentence, "", c, ref=a.who))
        elif c.category == "made":
            found = _made_wrong(c, facts)
            if found is not None:
                out.append(found)
        elif c.category == "weapon":
            found = _struck_early(c, facts) or _weapon_wrong(c, facts)
            if found is not None:
                out.append(found)
        elif c.category == "foe_weapon":
            found = _foe_weapon_wrong(c, facts)
            if found is not None:
                out.append(found)
        elif c.category == "at_you":
            found = _struck_unrolled(c, facts)
            if found is not None:
                out.append(found)
        elif c.category == "aimed":
            found = _aimed_wrong(c, facts)
            if found is not None:
                out.append(found)
        elif c.category == "unseen":
            found = _unseen_wrong(c, facts)
            if found is not None:
                out.append(found)
        elif c.category == "setting":
            found = _setting_wrong(c, facts)
            if found is not None:
                out.append(found)
        elif c.category == "hour":
            h = _hour(facts)
            # Any hour the clock stood in this turn (`Facts.passed`): a long wait is told
            # through the hours it passed, not only the one it stopped at.
            passed = facts.passed or frozenset({h})
            if h is not None and not (passed & PARTS[s["part"]]) \
                    and not _hour_told(c, facts):
                from rules import residency

                out.append(Discrepancy(
                    "contradiction", "hour",
                    f"It is {residency.time_words(int(facts.clock))}, not "
                    f"{s['part']}: the engine keeps the clock.", c.sentence, "", c))
            elif (_underground_only(facts) and _SKY_WORD.search(_norm(c.quote))
                  and not _hour_told(c, facts)):
                # The hour right, its weather wrong: no sky reaches a cell under the
                # sewers. Playtest 2026-11-16 #62: "You wake stiff and heavy-limbed, the
                # morning air making your muscles ache" in a burnt-out prison below them.
                out.append(Discrepancy(
                    "contradiction", "hour",
                    "The player is underground: no sky, sun, daylight or open air reaches "
                    "them there. Say the hour, if at all, without them.", c.sentence, "", c))
            elif _MOON_WORD.search(_norm(c.quote)) and not _hour_told(c, facts):
                # A moon, shining or absent, the engine does not keep: playtest 2026-11-20
                # #22, "a moonless night" one move and "the dim, moonlit gloom" the next.
                # In PF1e it is a light level (dim "with a moon in the sky", darkness "on a
                # cloudy, moonless night"), so the page's moon is a model authoring one.
                # Until World Bible exports moons (docs/for-world-bible.md #34) there is
                # none to hold it to. docs/research/2026-11-21-moonlight.md.
                out.append(Discrepancy(
                    "contradiction", "hour",
                    "This world's moon is not known here: say nothing of a moon, neither "
                    "moonlight nor a moonless sky. Tell the night by its dark and its "
                    "stars.", c.sentence, "", c))

    out += _omissions(claims, facts, text)
    return out


def _hour_told(c: Claim, facts: Facts) -> bool:
    """Whether the hour claim is a part of the day the engine set something for this turn —
    an effect record's `scheduled` minute (the hanging at first light, `trial`; the
    caravan's meeting, `job`) — so the page is telling the engine's appointment, not the
    clock now, and is not judged against the clock.

    Measured on the bench of 2026-11-02, the live slip of 2026-11-01 again: at six in the
    evening the narrator wrote "sentences you to death by hanging at first light", the hour
    judgement read it as the time now, and its repair wrote "at six in the evening" over the
    engine's own sentence.

    The engine's data, never the words (the owner's direction, 2026-10-03: no regex reading
    English). Until 2026-11-03 this matched a list of hour words in the tell against the
    claim's quote. What that gave up: a page that says dawn is breaking NOW, on the same
    turn the engine sets something for dawn, is not judged either. The gold beat
    `finalized` (a shop's "opens at first light" refusal, "the pre-dawn light is just
    beginning" at 01:28) keeps its alarm: opening hours are a keeper's standing record, not
    an appointment this turn made, and carry no `scheduled`."""
    part = PARTS.get(str(c.slots.get("part") or ""))
    if not part:
        return False
    for o in facts.outcomes:
        for e in o.get("effects") or ():
            when = e.get("scheduled") if isinstance(e, dict) else None
            if isinstance(when, (int, float)) and (int(when) % (24 * 60)) // 60 in part:
                return True
    return False


def _omissions(claims: list[Claim], facts: Facts, text: str) -> list[Discrepancy]:
    """What the engine did (or refused) that the page never says. Only the trade, the
    one place the owner measured it (2026-10-03, playtest item 8: the refusal "the one
    thing the player needed to read, was nowhere on it"), and only when the page does not
    even name the thing — an omission's repair appends the engine's sentence, and the
    reader's recall is the ceiling on knowing it is missing (Wiseman's extractor recalled
    ~60%), so a page that names the crate is given the benefit of the doubt."""
    out: list[Discrepancy] = []
    page = _norm(speech.unquoted(text)) if text else ""
    for o in facts.outcomes:
        if o.get("op") not in _TRADE_OPS:
            continue
        line = _refusal_line(o)
        if not line:
            continue
        items = [str(e.get("item")) for e in _effects(o) if e.get("item")] or \
                [str((o.get("params") or {}).get("item") or "")]
        items = [i for i in items if i]
        said = [c for c in claims if c.valid and c.category == "trade"
                and (not items or str(c.slots.get("item")) == OTHER_THING
                     or any(_same(c.slots.get("item"), i) for i in items))]
        named = any(i and _head(i) in page.split() for i in items)
        if said or named or _norm(line) in page:
            continue
        out.append(Discrepancy("omission", "trade", line, "", line))
    # A room paid for at an inn, on a page that never shows the coin. Live 2026-10-17: "I
    # pay for a room for the night and go to bed" — the tell "Kesst Vayr pays the one
    # behind the bar 5 … silver pieces for a room at the inn for the night. Kesst Vayr
    # rests for 8 hours." — and the beat showed the sleep only ("You find a small,
    # secluded room at the back of the inn … You lay down"). The purse was lighter and
    # the page never said why. The payment is not the deed reader's (a purchase is the
    # screen's, a rest the clock's: deed_reader.OWED_ACTS), and this omission read only
    # sales. Shown when the read back has the player settle a purchase or hand anything
    # over this beat, or the engine's own sentence is on the page.
    for line in _rooms_paid(facts):
        said = any(c.valid and ((c.category == "trade" and c.slots.get("settled")
                                 and str(c.slots.get("buyer")) == facts.pc_ref)
                                or (c.category == "hands"
                                    and str(c.slots.get("from")) == facts.pc_ref))
                   for c in claims)
        if said or _norm(line) in page:
            continue
        out.append(Discrepancy("omission", "lodging", line, "", line))
    return out


def _rooms_paid(facts: Facts) -> list[str]:
    """The engine's own sentence for each room paid for this beat (a resolved `rest`
    whose `lodging` record moved coin; `Engine._room_bill`)."""
    return [str(e.get("line")) for o in _resolved(facts) if o.get("op") == "rest"
            for e in _effects(o)
            if e.get("kind") == "lodging" and e.get("paid") and e.get("line")]


# --- the second read: a contradiction is asked about once more before it costs a sentence --

def _name(facts: Facts, ref: str) -> str:
    if ref == facts.pc_ref:
        return "you (the player)"
    p = facts.person(ref)
    if p is not None:
        # A descriptor name reads as a person only with its article: "is man in a stained
        # leather jerkin physically hurt" is not a question a reader answers yes to.
        name = str(p.name)
        if name[:1].islower() and not name.lower().startswith(("the ", "a ", "an ")):
            name = f"the {name}"
        return name
    return {NEW_PERSON: "somebody", FLOOR: "the floor", NOBODY: "nobody"}.get(ref, ref)


def question(d: Discrepancy, facts: Facts) -> str:
    """The contradiction's claim as one closed question about one sentence, written from
    the claim's slots in code. "" for a discrepancy that is not asked (an omission)."""
    c = d.claim
    if c is None:
        return ""
    s = c.slots
    if c.category == "hands" and d.line and s.get("from") in (FLOOR, NOBODY, NEW_PERSON):
        # `_taken_though_refused`: a pick-up, not a hand-over — "is something handed to
        # you?" is no question to ask of "you wrench it from the pile … and it flies".
        return ("Does this sentence say that you (the player) pick something up, take hold "
                "of it, or throw it?")
    if c.category == "height":
        return f"Does this sentence say that you (the player) are now {s['where']}?"
    if c.category == "move":
        return (f"Does this sentence say that you (the player) have left {facts.start} and "
                f"are now somewhere else — not just moving about inside {facts.start}?")
    if c.category == "hands":
        # Not "passes from you to the smith": asked that way, gemma answered "no" to
        # "Korvu takes the crate with a grunt" — the sentence never says "from you", and a
        # people's name is not plainly the smith (probe of 2026-10-03, 0 of 2 such
        # sentences confirmed). The direction is the first read's; this asks only whether
        # the thing moved at all.
        if s["to"] == facts.pc_ref and s["item"] == OTHER_THING:
            # A thing with no name of the engine's: "the something else" is no question
            # a reader answers. Asked whether anything is put in the player's hands.
            return ("Does this sentence say that something is handed over or given to "
                    "you — put into your hands now, not only shown or offered?")
        if s["item"] == OTHER_THING and s["to"] in (FLOOR, NOBODY):
            # Put down FOR the player, or only laid down: "He tosses it into the dirt
            # between you" (the smith's unpaid pay, live 2026-10-16) is the first, the
            # smith setting his own hammer on the anvil the second. The giver by name:
            # the first read already said whose hand it left.
            return (f"Does this sentence say that {_name(facts, s['from'])} gives "
                    f"something to you (the player) — tosses, drops, sets down or leaves "
                    f"it for you, as payment or a gift — not only puts down or throws "
                    f"away their own things?")
        if s["to"] == facts.pc_ref:
            return (f"Does this sentence say that the {s['item']} is picked up, taken or "
                    f"given to you?")
        # "left behind" is the narrator's commonest drop: asked without it, "the Brunt of
        # the Weight is left behind on the dirt floor" was refused twice of twice.
        return (f"Does this sentence say that the {s['item']} is taken, handed over, set "
                f"down, dropped or left behind?")
    if c.category == "trade":
        if s["settled"]:
            return ("Does this sentence say that a sale or purchase is completed — goods "
                    "and payment actually exchanged?")
        return "Does this sentence say that the sale did not happen — refused or put off?"
    if c.category == "harm":
        what = {"hurt": "physically hurt — struck, wounded or burned",
                "down": "unconscious or collapsed and unable to fight",
                "dead": "dead"}[s["how"]]
        return f"Does this sentence say that {_name(facts, s['who'])} is {what}?"
    if c.category == "condition":
        # Asked as a state at the end of the sentence, with the attempt named as what it
        # is not: the owner's report's first grab was "her hands reaching out to grab you
        # by the throat" — an attempt, the prose's to write — and its later beats had the
        # grip landed, which only the engine may do.
        who = _name(facts, s["who"])
        be = "are" if s["who"] == facts.pc_ref else "is"
        return (f"Does this sentence say that {who} {be} {_COND_WHAT[s['condition']]} — "
                f"actually so, not only grabbed at, aimed at, threatened or nearly?")
    if c.category == "made":
        what = ("something" if s.get("item") == OTHER_THING else str(s.get("item") or ""))
        return (f"Does this sentence say that you (the player) made or produced {what} by "
                f"your own work? Answer yes only if it says the thing was made.")
    if c.category == "attempt":
        a = next((x for x in attempts_of(facts) if x.code == s["attempt"]), None)
        if a is None:
            return ""
        whose = ("your (the player's)" if a.who == facts.pc_ref
                 else f"{_name(facts, a.who)}'s")
        what = a.label + (f" ({a.why})" if a.why else "")
        if a.save:
            how = ("working — they shrug off or escape what it was against"
                   if s["shown"] == "succeeds" else
                   "failing — what it was against takes hold of them")
        else:
            how = ("working — done, agreed to, believed or found"
                   if s["shown"] == "succeeds" else
                   "failing — not done, refused, doubted or not found")
        return (f"Does this sentence show {whose} attempt — {what} — {how}? Not only the "
                f"try, a threat or a hope.")
    if c.category == "shown":
        return (f"Does this sentence show {_name(facts, s['who'])} here, doing or saying "
                f"something now — not only remembered or spoken of?")
    if d.category == "felled":
        # Asked in `_felled_who`'s shape (WHO, from the codes); this line is the cache key.
        return FELLED_QUESTION
    if d.category == "early":
        # Asked of the blow's ARRIVAL, with the wind-up named as what it is not: a joined
        # turn's page is the player drawing and going for him, and that is true.
        return ("Does this sentence show a blow of yours (the player's) already struck — "
                "reaching, hitting or cutting somebody, or somebody reeling or recoiling from "
                "it — not only drawn, raised, aimed, or still coming?")
    if c.category == "at_you":
        # Asked in `_strikes_at_you`'s shape (who, from the codes); this line is the cache
        # key and the record of what was asked.
        return (f"Which of these people does this sentence show striking or swinging at you "
                f"(the player)? ({_name(facts, s['who'])} was named.)")
    if c.category == "unseen":
        # The first read's own list (`_UNSEEN_SYSTEM`), whole. Measured 2026-10-30 on the
        # gold beats (tools/unseen_bench.py, gemma, two runs): this question named only
        # looking, turning and aiming, so the first read's "speaking to you" catch — "The
        # gate guard tells you to move along" — was refuted here both runs, recall 13/14.
        return (f"Does this sentence show {_name(facts, s['who'])} looking at you (the "
                f"player), turning to you, speaking to you, reaching for you, or aiming "
                f"or striking at you — not looking around, searching, or swinging at "
                f"empty air?")
    if c.category == "aimed":
        # Asked in `_aimed_whom`'s shape (who at whom, from the codes); this line is the
        # cache key and the record of what was asked.
        return (f"Who does this sentence show striking at whom? ({_name(facts, s['striker'])}"
                f" at {_name(facts, s['target'])} was read.)")
    if c.category == "foe_weapon":
        # Asked in `_struck_with`'s shape too; this line is the cache key.
        return f"Which weapon does this sentence show {facts.foe_name}'s blow struck with?"
    if c.category == "weapon":
        # Asked in `_struck_with`'s shape (which weapon, from the codes), not yes-or-no;
        # this line is the cache key and the record of what was asked.
        return "Which of your weapons does this sentence show your blow struck with?"
    if c.category == "setting":
        # Asked of the scene, not of the player's feet: "the club thuds into the planks of
        # the deck" never says where the player stands, and it sets the whole fight on a
        # ship all the same. Probed 2026-10-16 on ten sentences (five true settings, five
        # views, speech, a memory, a wrong guess), gemma-4-12B at temperature 0: "Does
        # this sentence show the place round you as…" and "…describe the place where you
        # are now as…" each refused "Branches whip at your face as you push on through the
        # undergrowth" (9/10); this wording 10/10.
        return (f"Is the scene in this sentence set {_SET_WHAT.get(s['kind'], s['kind'])} — "
                f"where you (the player) are now, not somewhere only seen in the distance or "
                f"from outside, remembered or spoken of?")
    if c.category == "arrived":
        return f"Does this sentence say that {_name(facts, s['who'])} comes into the place?"
    if c.category == "left":
        # A departure is told as a state as often as an act. Asked "does this sentence say
        # that Aelzeldra goes out of the place?" of "The Aelzeldra is gone.", gemma said
        # no three times of three (the bench's `gone-while-you-slept`, 2026-10-09) — the
        # owner's report, a creature the engine kept on its seam written gone while the
        # player slept, and the first read had it right every time. Probed the same day,
        # two asks each at temperature 0: "…has left the place, or is gone from it?" 0/2
        # on that sentence; "…is no longer here?" 2/2 on it but 0/2 on "a boy … slips out
        # into the rain"; this wording 2/2 on both, and 0/2 on each of two sentences that
        # keep the creature there ("is still there", "remains a silent, looming shadow").
        # The hands question learned the same about "left behind".
        return (f"Does this sentence say that {_name(facts, s['who'])} has gone — left, or "
                f"no longer here?")
    # The hour is not asked again. Asked "does this sentence say that it is dawn now?" of
    # "the pre-dawn light is just beginning to bleed into the gray", gemma said no — and
    # was right, it says before dawn, at 01:28, which is just as wrong. The part word is
    # the reader's approximation and the windows in `PARTS` are generous for that reason;
    # a second read that grades the word would only refuse true alarms.
    return ""


# No "answer no unless it plainly says it": with that line gemma refused 3 of 5 true
# contradictions on the probe of 2026-10-03, "The transaction is finalized." among them;
# without it, 1 of 5 (and the 4 false ones stayed refused either way).
_CONFIRM_SYSTEM = (
    "You answer one yes-or-no question about one sentence of a story told to a player "
    "(\"you\"). Answer from what the narrator says, not from what a character says aloud "
    "inside quotation marks.")
_CONFIRM_ATTEMPT_SYSTEM = (
    "You answer one yes-or-no question about one sentence of a story told to a player "
    "(\"you\"). A person's spoken answer to what they were asked counts as what happened.")


def confirm(found: list[Discrepancy], text: str, facts: Facts, *, chat=None,
            model: str = "", host: str = "", provider: str = "ollama",
            api_key: str = "") -> tuple[list[Discrepancy], list[Discrepancy], float]:
    """(kept, refuted, seconds). Each contradiction is put to the model again as a closed
    question about its sentence alone (`question`), and kept only on a "yes".

    Why a second read: a false alarm costs a good sentence, and on the first bench run
    three of the four were one reading's leap ("the man and the exchange" as a sale, a
    pouch's contents tipped out as the pouch given away). A narrow question about one
    sentence is the QAGS shape — ask, answer from the text, compare — and FActScore's and
    SAFE's verify-each-claim step, where the extraction above is their decomposition.
    Omissions are not asked: their repair appends the engine's own sentence and cuts
    nothing. A call that fails keeps the contradiction — the check's answer stands."""
    if chat is None:
        from . import client

        chat = client.chat
    kept, refuted = [], []
    started = time.monotonic()
    sentences = [w for w, _n in _sentences(text)]
    for d in found:
        q = question(d, facts)
        if d.kind != "contradiction" or not q or not d.sentence:
            kept.append(d)
            continue
        at = sentences.index(d.sentence) if d.sentence in sentences else -1
        before = sentences[at - 1] if at > 0 else ""
        if d.category == "absent" and d.ref:
            (kept if _shows(d, before, facts, chat, model, host, provider, api_key)
             else refuted).append(d)
            continue
        if d.category == "felled":
            lead = " ".join(sentences[max(0, at - 4):at]) if at > 0 else ""
            (kept if _felled_who(d, lead, facts, chat, model, host, provider, api_key)
             else refuted).append(d)
            continue
        if d.category == "foe_weapon":
            lead = " ".join(sentences[max(0, at - 2):at]) if at > 0 else ""
            (kept if _foe_struck_with(d, lead, facts, chat, model, host, provider,
                                      api_key) else refuted).append(d)
            continue
        if d.category == "at_you":
            # The passage up to the sentence, for who "he" is: the live round-4 swing was
            # "He lunges forward, swinging the heavy sap", after two more sentences of "he".
            lead = " ".join(sentences[max(0, at - 4):at]) if at > 0 else ""
            (kept if _strikes_at_you(d, lead, facts, chat, model, host, provider, api_key)
             else refuted).append(d)
            continue
        if d.category == "aimed":
            # The passage up to the sentence: "you pivot away from the arc of the swing"
            # says whose swing only in the sentence before it.
            lead = " ".join(sentences[max(0, at - 3):at]) if at > 0 else ""
            (kept if _aimed_whom(d, lead, facts, chat, model, host, provider, api_key)
             else refuted).append(d)
            continue
        if d.category == "weapon":
            lead = " ".join(sentences[max(0, at - 2):at]) if at > 0 else ""
            (kept if _struck_with(d, lead, facts, chat, model, host, provider, api_key)
             else refuted).append(d)
            continue
        if d.category == "condition" and d.ref:
            # The passage up to the sentence, not one sentence: "He is dazed" names nobody,
            # and with only "He hits the wood of the bar…" before it, the read named the
            # player three times of three (live audit, 2026-10-16) — the "he" was the man
            # struck two sentences earlier.
            lead = " ".join(sentences[max(0, at - 4):at]) if at > 0 else ""
            (kept if _in_condition(d, lead, facts, chat, model, host, provider, api_key)
             else refuted).append(d)
            continue
        # An attempt's outcome may be spoken: the person asked says yes or no aloud
        # (`validate` lets its quote be speech for that reason).
        yes = ask(d.sentence, q, before=before, chat=chat, model=model, host=host,
                  provider=provider, api_key=api_key, spoken=d.category == "attempt")
        (kept if yes else refuted).append(d)
    return kept, refuted, round(time.monotonic() - started, 2)


def ask(sentence: str, q: str, *, before: str = "", chat=None, model: str = "",
        host: str = "", provider: str = "ollama", api_key: str = "",
        spoken: bool = False) -> bool:
    """One closed yes-or-no question about one sentence (`confirm`'s second read), for any
    finder whose finding names a sentence and a question: `GMAgent.polish` asks it of the
    review's truth findings before it cuts a sentence the rewrite could not mend. A call
    that fails answers yes — the finder's answer stands, as in every second read."""
    if chat is None:
        from . import client

        chat = client.chat
    text = ((f"The sentence before it, for context: {before}\n" if before else "")
            + f"The sentence: {sentence}\n\nQuestion: {q}")
    msgs = [{"role": "system", "content": _CONFIRM_ATTEMPT_SYSTEM if spoken
             else _CONFIRM_SYSTEM},
            {"role": "user", "content": text}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=20, provider=provider, api_key=api_key,
                     schema={"type": "object",
                             "properties": {"answer": {"type": "string",
                                                       "enum": ["yes", "no"]}},
                             "required": ["answer"]})
        return str((reply.json() or {}).get("answer") or "") == "yes"
    except Exception:  # noqa: BLE001 — unconfirmable: the first read's answer stands
        return True


# --- whose matter: a quest framed as the player's own goal ------------------------------------
#
# The owner's report of 2026-10-27 (0.2.21, Planned narration): tracking a caravan, the beat
# said "You keep the goal of finding Tanna Ashbourne's lost Coldwood in mind as you scout the
# approach" — a quest the player had never heard of, let alone taken on. What a sentence
# MEANS is the model's to read (the owner's direction: models read, code validates); which
# matters are the player's is the engine's (`cards.standing`). So the question is asked
# only of a matter the engine holds as not theirs, and answered by the number of a sentence
# of the narration (speech blanked: a giver asking "will you find it?" is the ask, not the
# player's goal), from a closed list the code supplies. A sentence number that is not on
# the list cannot be answered: the sampler is held to the enum.
_GOAL_SYSTEM = (
    "You read a short passage of a story told to a player; \"you\" is the player's "
    "character. One matter is named. Answer with the number of the sentence that presents "
    "that matter as the player's OWN goal: something \"you\" are after, searching for, "
    "working on, keeping in mind, have agreed to, or set out to do. A sentence that only "
    "shows somebody else at it, somebody speaking of it, a sign of it in the place, or the "
    "matter simply existing does NOT. Answer \"none\" when no sentence does.")
_GOAL_DEMO_USER = (
    "The matter: Recover the miller's stolen ledger\n\n"
    "1. The miller paces by the sluice, muttering to his boy about the ledger somebody "
    "took.\n2. You walk on along the towpath.")
_GOAL_DEMO_ANSWER = {"sentence": "none"}
_GOAL_DEMO_USER_2 = (
    "The matter: Recover the miller's stolen ledger\n\n"
    "1. Reeds hiss along the towpath.\n2. The stolen ledger stays on your mind as you "
    "search the bank for any sign of it.")
_GOAL_DEMO_ANSWER_2 = {"sentence": "2"}


def narration_sentences(text: str) -> list[tuple[str, str]]:
    """(the sentence as it stands on the page, its narration with speech blanked) for
    every sentence that has any narration in it — the spans `narration._cut_sentences`
    finds again, so a sentence answered here can be cut there."""
    from . import narration as narration_mod

    text = str(text or "")
    blank = speech.blanked(text)
    out = []
    for m in narration_mod._SENTENCE.finditer(blank):
        said = " ".join(m.group(0).split())
        if not re.search(r"[A-Za-z]{2,}", said):
            continue
        out.append((" ".join(text[m.start():m.end()].split()), said))
    return out


def own_goal_sentence(text: str, matter: str, *, chat=None, model: str = "",
                      host: str = "", provider: str = "ollama",
                      api_key: str = "") -> str | None:
    """The sentence of `text` that presents `matter` as the player's own goal, as it
    stands on the page; "" when none does; None when the call fails (unanswered: the
    caller leaves the passage as it is and says so)."""
    sentences = narration_sentences(text)
    if not sentences or not str(matter or "").strip():
        return ""
    if chat is None:
        from . import client

        chat = client.chat
    options = ["none"] + [str(i) for i in range(1, len(sentences) + 1)]
    user = (f"The matter: {' '.join(str(matter).split())}\n\n"
            + "\n".join(f"{i}. {said}" for i, (_page, said) in enumerate(sentences, 1)))
    msgs = [{"role": "system", "content": _GOAL_SYSTEM},
            {"role": "user", "content": _GOAL_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_GOAL_DEMO_ANSWER)},
            {"role": "user", "content": _GOAL_DEMO_USER_2},
            {"role": "assistant", "content": json.dumps(_GOAL_DEMO_ANSWER_2)},
            {"role": "user", "content": user}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=20, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"sentence": {
                         "type": "string", "enum": options}}, "required": ["sentence"]})
        said = str((reply.json() or {}).get("sentence") or "")
    except Exception:  # noqa: BLE001 — unanswered: the passage stands, logged by the caller
        return None
    if said not in options:
        return None
    return "" if said == "none" else sentences[int(said) - 1][0]


# --- a job nobody holds: the reply that makes up work ------------------------------------------
#
# The same report, the start of it: at a hiring table the opening's own line was "Hands wanted
# for the week, fed and paid at the end of it", and over five planned replies the guild clerk
# made up the rest — "escort a shipment of supplies to the outpost and ensure no bandits
# interfere", paperwork tomorrow, documents signed, the caravan "moved toward the outskirts".
# The engine held no job, no caravan and no place for it, so the player tracked a caravan that
# never was. Whether a reply puts particular work to the player is a reading; whether the
# engine holds that work is the engine's (`planned.build_plan` marks a speaker who holds
# none). Speech is what is read here — the reply IS speech.
_JOB_SYSTEM = (
    "You read what one person in a story says to the player (\"you\"). Answer with the "
    "number of the sentence in which the speaker puts a PARTICULAR piece of work to the "
    "player: what the job is (escorting, carrying, guarding, delivering, fetching or the "
    "like, named), who or what it is for, where it is done or goes, when it starts, papers "
    "to sign for it, or a sum of pay. Openings or contracts said to be posted, listed or "
    "written up somewhere for the player to read (a board, a list, a ledger) ARE. Saying "
    "only that work or hands are wanted, asking what the player can do, or taking their "
    "name is NOT. A price for goods or a room is NOT. Answer \"none\" when no sentence "
    "does.")
_JOB_DEMO_USER = (
    "The speaker: the ferry master\n\n"
    "1. \"Hands are wanted on the crossings this month.\"\n2. \"What can you do?\"")
_JOB_DEMO_ANSWER = {"sentence": "none"}
_JOB_DEMO_USER_2 = (
    "The speaker: the ferry master\n\n"
    "1. \"Good.\"\n2. \"You'll ride the salt barge down to the weir at dawn and keep the "
    "river rats off it.\"")
_JOB_DEMO_ANSWER_2 = {"sentence": "2"}
# Playtest 2026-11-17b #12/#13: the guild clerk, holding no job, said "several openings for
# escort and caravan work ... posted on the notice board", read as only "work is wanted",
# and the player's next turn went to read a board that did not exist.
_JOB_DEMO_USER_3 = (
    "The speaker: the clerk of the guild\n\n"
    "1. \"The guild always needs hands.\"\n2. \"There are several openings for caravan "
    "work; the contracts are pinned on the board by the door.\"")
_JOB_DEMO_ANSWER_3 = {"sentence": "2"}


# With real jobs (rules/jobs.py, 2026-10-27) a speaker who holds work is read against it: the
# question is then the sentence that puts work OTHER than what they hold — another task,
# place, hour, people or sum. Saying the held work, in any words, is not.
_HELD_SYSTEM = (
    "You read what one person in a story says to the player (\"you\"), and the work that "
    "person really has to offer. Answer with the number of the sentence in which the "
    "speaker puts work to the player that is NOT that work: a different task, a place, a "
    "destination, a time, people or a sum of pay that the work they have does not say. "
    "Saying the work they have, in any words, or only part of it, is NOT. Asking what the "
    "player can do is NOT. Answer \"none\" when no sentence does.")
_HELD_DEMO_USER = (
    "The speaker: the ferry master\nThe work they have: The salt barge goes down to the "
    "weir at dawn tomorrow, two days on the river; a guard is wanted at 6 copper a day.\n\n"
    "1. \"The barge leaves at dawn for the weir.\"\n2. \"Six copper a day, and you'll "
    "earn it.\"")
_HELD_DEMO_ANSWER = {"sentence": "none"}
_HELD_DEMO_USER_2 = (
    "The speaker: the ferry master\nThe work they have: The salt barge goes down to the "
    "weir at dawn tomorrow, two days on the river; a guard is wanted at 6 copper a day.\n\n"
    "1. \"Good.\"\n2. \"You'll ride the barge down to the old fort and fight off the river "
    "pirates there.\"")
_HELD_DEMO_ANSWER_2 = {"sentence": "2"}


# The held question as built first ("the sentence that puts work that is NOT that work",
# above, the held jobs in one paragraph) was measured on the 0.2.22 release check's save, the
# guild clerk holding the caravan and the guard week: 10 false alarms of 24 true replies
# (5 lines, the same 5 both runs), every one of them a line about the SECOND job ("Or a week
# of guard work here in town, three silver a day") — the paragraph read as one job, and a
# negated question ("NOT that work") asked of it. The first live beat lost a true reply to
# it. Asked instead the way a matcher is: each job numbered on its own line, and of each
# sentence on its own, WHICH of them it speaks of — a closed choice whose wrong answer is
# "other work" — so the model names a match rather than proving an absence.
WORK_NONE, WORK_SEVERAL, WORK_OTHER = "no work", "several of them", "other work"
_WHICH_SYSTEM = (
    "You read one sentence a person in a story says to the player (\"you\"), and a numbered "
    "list of the work that person really has to offer. Answer which work the sentence "
    "speaks of: the number of the work from the list (said in any words, or only part of "
    "it — its place, its hour, its pay, its people), \"several of them\" when it speaks of "
    "more than one, \"no work\" when it speaks of no work at all, or \"other work\" only "
    "when it puts work, a place, a destination, a time, people or a sum of pay to the "
    "player that NONE of the listed work has.")
_WHICH_DEMOS = [
    ("1. The salt barge goes down to the weir at dawn tomorrow, two days on the river; a "
     "guard is wanted at 6 copper a day.\n2. A week of mending nets in town: 2 copper a day.",
     "\"The barge leaves at dawn for the weir.\"", "1"),
    ("1. The salt barge goes down to the weir at dawn tomorrow, two days on the river; a "
     "guard is wanted at 6 copper a day.\n2. A week of mending nets in town: 2 copper a day.",
     "\"Or stay and mend nets for the week, two copper a day.\"", "2"),
    ("1. The salt barge goes down to the weir at dawn tomorrow, two days on the river; a "
     "guard is wanted at 6 copper a day.\n2. A week of mending nets in town: 2 copper a day.",
     "\"The barge or the nets, six copper or two, your choice.\"", WORK_SEVERAL),
    ("1. The salt barge goes down to the weir at dawn tomorrow, two days on the river; a "
     "guard is wanted at 6 copper a day.",
     "\"You'll ride the barge down to the old fort and fight off the river pirates there.\"",
     WORK_OTHER),
    ("1. The salt barge goes down to the weir at dawn tomorrow, two days on the river; a "
     "guard is wanted at 6 copper a day.", "\"Well, then.\"", WORK_NONE),
]


def _which_work(sentence: str, jobs: list[str], speaker: str, *, chat, model, host,
                provider, api_key) -> str | None:
    """`_WHICH_SYSTEM` asked of one sentence: one of the job numbers, `WORK_SEVERAL`,
    `WORK_NONE` or `WORK_OTHER`; None when the call fails."""
    options = [str(i) for i in range(1, len(jobs) + 1)] + [WORK_SEVERAL, WORK_NONE,
                                                            WORK_OTHER]
    listed = "\n".join(f"{i}. {j}" for i, j in enumerate(jobs, 1))
    msgs = [{"role": "system", "content": _WHICH_SYSTEM}]
    for work, said, answer in _WHICH_DEMOS:
        msgs.append({"role": "user", "content": f"The speaker: the ferry master\nThe work "
                                                f"they have:\n{work}\n\nThe sentence: {said}"})
        msgs.append({"role": "assistant", "content": json.dumps({"work": answer})})
    msgs.append({"role": "user", "content": f"The speaker: {' '.join(str(speaker).split())}"
                                            f"\nThe work they have:\n{listed}\n\nThe "
                                            f"sentence: {sentence}"})
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=20, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"work": {
                         "type": "string", "enum": options}}, "required": ["work"]})
        got = str((reply.json() or {}).get("work") or "")
    except Exception:  # noqa: BLE001 — unanswered: the caller leaves the reply standing
        return None
    return got if got in options else None


def invented_job_sentence(text: str, speaker: str, *, held: str = "", chat=None,
                          model: str = "", host: str = "", provider: str = "ollama",
                          api_key: str = "") -> str | None:
    """The sentence of a reply in which `speaker` puts particular work to the player, as it
    stands; "" for none; None when the call fails. Asked of a speaker the engine holds no
    job from (`planned.build_plan`'s `no_job`) — and, with `held` (the work the engine
    holds from them, `rules.jobs.slot_facts`, one job a line), of one who holds work, for
    work that is not it: each sentence asked which of the held jobs it speaks of
    (`_which_work`), and the first answered "other work" returned."""
    from . import narration as narration_mod

    sentences = [" ".join(s.split()) for s in narration_mod._sentences(str(text or ""))
                 if re.search(r"[A-Za-z]{2,}", s)]
    if not sentences:
        return ""
    if chat is None:
        from . import client

        chat = client.chat
    jobs = [" ".join(j.split()) for j in str(held or "").splitlines() if j.strip()]
    if jobs:
        unanswered = False
        for s in sentences:
            got = _which_work(s, jobs, speaker, chat=chat, model=model, host=host,
                              provider=provider, api_key=api_key)
            if got is None:
                unanswered = True
            elif got == WORK_OTHER:
                return s
        return None if unanswered else ""
    options = ["none"] + [str(i) for i in range(1, len(sentences) + 1)]
    held = " ".join(str(held or "").split())
    user = (f"The speaker: {' '.join(str(speaker).split())}\n"
            + (f"The work they have: {held}\n" if held else "") + "\n"
            + "\n".join(f"{i}. {s}" for i, s in enumerate(sentences, 1)))
    if held:
        msgs = [{"role": "system", "content": _HELD_SYSTEM},
                {"role": "user", "content": _HELD_DEMO_USER},
                {"role": "assistant", "content": json.dumps(_HELD_DEMO_ANSWER)},
                {"role": "user", "content": _HELD_DEMO_USER_2},
                {"role": "assistant", "content": json.dumps(_HELD_DEMO_ANSWER_2)},
                {"role": "user", "content": user}]
    else:
        msgs = [{"role": "system", "content": _JOB_SYSTEM},
                {"role": "user", "content": _JOB_DEMO_USER},
                {"role": "assistant", "content": json.dumps(_JOB_DEMO_ANSWER)},
                {"role": "user", "content": _JOB_DEMO_USER_2},
                {"role": "assistant", "content": json.dumps(_JOB_DEMO_ANSWER_2)},
                {"role": "user", "content": _JOB_DEMO_USER_3},
                {"role": "assistant", "content": json.dumps(_JOB_DEMO_ANSWER_3)},
                {"role": "user", "content": user}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=20, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"sentence": {
                         "type": "string", "enum": options}}, "required": ["sentence"]})
        said = str((reply.json() or {}).get("sentence") or "")
    except Exception:  # noqa: BLE001 — unanswered: the reply stands, logged by the caller
        return None
    if said not in options:
        return None
    return "" if said == "none" else sentences[int(said) - 1]


# --- a promise: the sentence that undertakes something for the player --------------------
#
# Playtest 2026-11-27 (class I): "I can certainly find you an opponent" and "I'll see what I
# can do to find you a worthy opponent" were answered "none" by the job read (no task, place
# or sum in them), and nothing recorded them. What they promise is named from a closed set
# (`rules.promises.ABOUTS`) and code decides whether the engine can keep it
# (docs/research/2026-11-28-pt-promises.md: an 8-14B model makes such empty commitments on
# 45.9% of replies when nothing is doable).
_PROMISE_SYSTEM = (
    "You read what one person in a story says to the player (\"you\"). Answer with the "
    "number of the sentence in which the speaker PROMISES to do something for the player "
    "LATER, or on a condition: find them something or someone, arrange it, send word, ask "
    "around, keep an ear open, come back to them, process or register them. And say what "
    "it is about. Something done or given right now (a room made up, a meal brought, a "
    "price, the work they are offering now, an answer) is NOT. Saying they cannot, or "
    "telling the player to come back, is NOT. Answer \"none\" when no sentence does.")
_PROMISE_DEMOS = (
    ("The speaker: the ostler\n\n1. \"Stabling is two coppers.\"\n2. \"I'll have the boy "
     "rub your horse down now.\"", {"sentence": "none", "about": "something else"}),
    ("The speaker: the bookmaker\n\n1. \"You've a good right hand.\"\n2. \"Leave it with me; "
     "I'll find you someone to stand against before long.\"",
     {"sentence": "2", "about": "a fight"}),
    ("The speaker: the warden of the hall\n\n1. \"Joining us takes the proper "
     "documents.\"\n2. \"Bring them and I'll enter your name on the roll.\"",
     {"sentence": "2", "about": "papers or membership"}),
    ("The speaker: the fishwife\n\n1. \"No, I've not seen her.\"\n2. \"I'll ask about the "
     "quay and send word if I hear.\"",
     {"sentence": "2", "about": "word of someone or something"}),
)


def promised_sentence(text: str, speaker: str, *, chat=None, model: str = "", host: str = "",
                      provider: str = "ollama", api_key: str = ""
                      ) -> tuple[str, str] | None:
    """(the sentence of a reply in which `speaker` promises the player something later,
    what it is about — one of `rules.promises.ABOUTS`); ("", "") for none; None when the
    call fails (unanswered: the caller leaves the reply standing)."""
    from rules import promises

    from . import narration as narration_mod

    sentences = [" ".join(s.split()) for s in narration_mod._sentences(str(text or ""))
                 if re.search(r"[A-Za-z]{2,}", s)]
    if not sentences:
        return "", ""
    if chat is None:
        from . import client

        chat = client.chat
    options = ["none"] + [str(i) for i in range(1, len(sentences) + 1)]
    msgs = [{"role": "system", "content": _PROMISE_SYSTEM}]
    for user, answer in _PROMISE_DEMOS:
        msgs += [{"role": "user", "content": user},
                 {"role": "assistant", "content": json.dumps(answer)}]
    msgs.append({"role": "user", "content": f"The speaker: {' '.join(str(speaker).split())}"
                                            "\n\n" + "\n".join(f"{i}. {s}" for i, s in
                                                               enumerate(sentences, 1))})
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=30, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {
                         "sentence": {"type": "string", "enum": options},
                         "about": {"type": "string", "enum": list(promises.ABOUTS)}},
                         "required": ["sentence", "about"]})
        got = reply.json() or {}
        said, about = str(got.get("sentence") or ""), str(got.get("about") or "")
    except Exception:  # noqa: BLE001 — unanswered: the reply stands, logged by the caller
        return None
    if said not in options or about not in promises.ABOUTS:
        return None
    return ("", "") if said == "none" else (sentences[int(said) - 1], about)


# --- whose pronoun: the swap's two closed questions ------------------------------------------
#
# `misgendered-pc` found a pronoun of the wrong family near the player's name; whether it
# MEANS the player is a reading, so it is asked (`GMAgent._swap_pronouns`), and the swap is
# a fixed table (`narration.PRONOUN_SWAP`). Speech counts here: "It's him! Thessaly Corr!"
# is the report that made the finder, and it is said aloud. Each returns None when the
# call fails — unanswered, so the word is left and logged, never guessed.
_PRONOUN_SYSTEM = (
    "You answer one question about one word in a passage of a story told to a player "
    "(\"you\"). The word is marked like «this». Answer from the whole passage, narration and "
    "what people say aloud alike.")


def _one_of(msgs: list[dict], options: list[str], *, chat, model, host, provider,
            api_key) -> str | None:
    if chat is None:
        from . import client

        chat = client.chat
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=30, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"answer": {
                         "type": "string", "enum": options}}, "required": ["answer"]})
        said = str((reply.json() or {}).get("answer") or "")
    except Exception:  # noqa: BLE001 — unanswered: the caller leaves the word as it is
        return None
    return said if said in options else None


def pronoun_points_to(passage: str, word: str, who: str, *, chat=None, model: str = "",
                      host: str = "", provider: str = "ollama",
                      api_key: str = "") -> bool | None:
    """Does the pronoun marked in `passage` — already put in its they-form, `word`
    (`narration.pronoun_swap("they/them", …)`) — point to the player's character `who`?
    The reader copies who it points to from the passage; code compares that with the
    name. True, False, or None (unanswered).

    Probed 2026-10-17, gemma-4-12B x2, on eleven labelled sentences (seven meaning the
    player, four somebody else: a boy, a gate captain, an intimate partner twice):
      * the wrong word marked, yes or no — "does «his» mean Thessaly Corr?": 8 of 22; the
        reader matched the word's gender to the name, the very mistake being repaired;
      * the word hidden, yes or no: 8/22 (always "no"); the player's name or "somebody
        else" as the two answers: 14/22 (always the name);
      * the word hidden, who copied from the passage: 12/22;
      * the word in its they-form, who copied ("Grab «them» before he runs" -> "Rowan
        Ash", "and «they» nods him through" -> "the gate captain"): 20/22. The two misses
        were one sentence, "Thessaly Corr watches the boy run off down the alley, and
        «they» does not look back", which reads either way."""
    if chat is None:
        from . import client

        chat = client.chat
    msgs = [{"role": "system", "content": _PRONOUN_SYSTEM},
            {"role": "user", "content":
                f"Passage: {passage}\n\nQuestion: who does the marked word «{word}» point "
                f"to? Copy from the passage the name or words of that person (\"you\" if it "
                f"is the player)."}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=40, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"refers_to": {
                         "type": "string", "maxLength": 60}}, "required": ["refers_to"]})
        said = " ".join(str((reply.json() or {}).get("refers_to") or "").split()).lower()
    except Exception:  # noqa: BLE001 — unanswered: the caller leaves the word as it is
        return None
    if not said:
        return None
    # Names compared, never English read: the player's name, its first word, or "you".
    name = " ".join(str(who).split()).lower()
    first = name.split()[0] if name else ""
    return bool(name and (name in said or (first and first in said.split())
                          or said in ("you", "your", "yours", "yourself")))


OWNS, NOT_OWNS = "a thing it owns", "not a thing it owns"


def pronoun_owns(passage: str, token: str, *, chat=None, model: str = "", host: str = "",
                 provider: str = "ollama", api_key: str = "") -> bool | None:
    """What follows the marked "his"/"her": a thing it owns ("his sword", "her face"), or
    not ("the sword is his", "they saw her at the docks")? True, False, None.

    Probed 2026-10-17 on six labelled cases x2: asked "followed by a thing it owns, or
    does it stand on its own?", "I'd know «his» face" and "left «her» cloak" stood on their
    own both times (6/12); asked what comes right after it, with "face" among the owned
    things, 12/12."""
    t = token.lower()
    alone = f"the sword is {t}" if t in ("his", "hers") else f"they saw {t} at the docks"
    said = _one_of([{"role": "system", "content": _PRONOUN_SYSTEM},
                    {"role": "user", "content":
                        f"Passage: {passage}\n\nQuestion: what comes right after the marked "
                        f"word «{token}» — a thing it owns (\"{t} sword\", \"{t} face\"), or "
                        f"not (the sentence goes on, or ends, without a thing of {t}'s: "
                        f"\"{alone}\")?"}],
                   [OWNS, NOT_OWNS], chat=chat, model=model, host=host, provider=provider,
                   api_key=api_key)
    return None if said is None else said == OWNS


def _shows(d: Discrepancy, before: str, facts: Facts, chat, model, host, provider,
           api_key) -> bool:
    """The second read of an `absent` contradiction: not "does this sentence show the
    raider?" — asked that way of "Vyraxys is busy at the front, his voice now low and
    raspy", gemma answered yes twice of twice (the first live run after the fix,
    2026-10-09) — but WHO it shows, from the codes, compared in code with the person the
    first read named. QAGS's shape: answer the question from the text, then compare.
    A call that fails keeps the contradiction, as every second read does."""
    codes = [*facts.refs, NEW_PERSON, NOBODY]
    # Who each code is, as the first read was told it (`_ask`): what they are, and "not
    # here". Listed by name alone, "c29: Sorvika Sorvix" beside "c21: goblin with a scarred
    # cheek", the owner's goblin standing on the ridge was the away goblin 16 times of 16
    # (the eight goblin sentences of the name-turn replays, two asks each, 2026-10-09).
    people = "; ".join(
        f"{p.ref}: {p.name}" + (" (the player, \"you\")" if p.pc else
                                f" — {', '.join(x for x in (p.what, '' if p.here else 'not here') if x)}"
                                if (p.what or not p.here) else "")
        for p in facts.people)
    ask = ((f"The sentence before it, for context: {before}\n" if before else "")
           + f"The sentence: {d.sentence}\n\nPeople: {people}\n\nQuestion: which of these "
           f"people does this sentence show doing or saying something, here and now? "
           f"Every one it shows; \"{NEW_PERSON}\" for somebody else, \"{NOBODY}\" if none. "
           f"Not somebody only remembered, spoken of or imagined.")
    msgs = [{"role": "system", "content": _CONFIRM_SYSTEM.replace(
                "one yes-or-no question", "one question")},
            {"role": "user", "content": ask}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=60, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"shown": {
                         "type": "array", "maxItems": 6,
                         "items": {"type": "string", "enum": codes}}},
                         "required": ["shown"]})
        return d.ref in [str(x) for x in (reply.json() or {}).get("shown") or []]
    except Exception:  # noqa: BLE001 — unconfirmable: the first read's answer stands
        return True


def _struck_with(d: Discrepancy, before: str, facts: Facts, chat, model, host, provider,
                 api_key) -> bool:
    """The second read of a `weapon` contradiction, in `_shows`' shape: WHICH weapon the one
    sentence shows the player's blow struck with, from the same codes, compared in code —
    kept only when the answer is neither the engine's weapon nor "not shown". A call that
    fails keeps the contradiction, as every second read does."""
    codes = swing_codes(facts)
    ask = ((f"The sentences before it, for context: {before}\n" if before else "")
           + f"The sentence: {d.sentence}\n\nYour weapons: {', '.join(codes)}\n\n"
           f"Question: what does this sentence show YOUR (the player's) blow struck with? "
           f"\"unarmed strike\" for a fist, foot, knee, elbow or head; \"{OTHER_WEAPON}\" "
           f"for a weapon or object not listed; \"{NOT_SHOWN}\" if it never says or shows "
           f"no blow of yours.")
    msgs = [{"role": "system", "content": _CONFIRM_SYSTEM.replace(
                "one yes-or-no question", "one question")},
            {"role": "user", "content": ask}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=40, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"weapon": {
                         "type": "string", "enum": codes}}, "required": ["weapon"]})
        said = str((reply.json() or {}).get("weapon") or "")
    except Exception:  # noqa: BLE001 — unconfirmable: the first read's answer stands
        return True
    return bool(said) and said != NOT_SHOWN and not _same_weapon(said, facts.blows)


# The felling, as `narration._felled_question` words it — probed 2026-10-17 at 4/4 felled
# and 0/5 standing ("staggers back against the bar", "doubles over … but keeps his feet",
# "reels from the blow and catches himself"), and 4 of the 14 live regex hits kept, its
# false ones refused. Asked here of WHO.
FELLED_QUESTION = ("Which of these people does this sentence say collapses, falls, drops or "
                   "is knocked to the ground — or is unconscious or dead? Not only staggers, "
                   "stumbles, reels or steps back.")


def _felled_who(d: Discrepancy, before: str, facts: Facts, chat, model, host, provider,
                api_key) -> bool:
    """The second read of a `felled` contradiction (`_felled_unnamed`): WHO the sentence
    says is down, from the codes, with the passage before it and the turn's own tells for
    "he" — kept only when it names somebody here whom the engine holds on their feet, and
    then the fact names them. A call that fails keeps nothing: there is nobody to name."""
    codes = [p.ref for p in facts.people if p.here] + [NEW_PERSON, NOBODY]
    people = "; ".join(
        f"{p.ref}: {p.name}" + (" (the player, \"you\")" if p.pc else
                                f" — {p.what}" if p.what else "")
        for p in facts.people if p.here)
    told = " ".join(page_line_of(o) for o in facts.outcomes if o.get("tell"))
    ask = ((f"What the rules resolved this turn: {told}\n" if told else "")
           + (f"The passage before it, for who \"he\", \"she\" and \"they\" are: {before}\n"
              if before else "")
           + f"The sentence: {d.sentence}\n\nPeople: {people}\n\nQuestion: "
           + FELLED_QUESTION
           + f" Every one it says so of; \"{NEW_PERSON}\" for somebody else, \"{NOBODY}\" "
             f"if none.")
    msgs = [{"role": "system", "content": _CONFIRM_SYSTEM.replace(
                "one yes-or-no question", "one question")},
            {"role": "user", "content": ask}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=60, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"who": {
                         "type": "array", "maxItems": 6,
                         "items": {"type": "string", "enum": codes}}},
                         "required": ["who"]})
        named = [str(x) for x in (reply.json() or {}).get("who") or []]
    except Exception:  # noqa: BLE001 — nobody to name, so nothing to judge
        return False
    how = str(d.claim.slots.get("how") if d.claim else "down")
    for code in named:
        p = facts.person(code)
        if p is not None and p.here and not (p.down or p.dead):
            d.ref, d.fact = p.ref, _felled_fact(p, how)
            _FELLED[(facts.key(), _skey(d.sentence))] = p.ref
            while len(_FELLED) > 256:
                _FELLED.pop(next(iter(_FELLED)))
            return True
    return False


def page_line_of(o: dict) -> str:
    from .narration import page_line

    return page_line(str(o.get("tell") or ""))


def _foe_struck_with(d: Discrepancy, before: str, facts: Facts, chat, model, host,
                     provider, api_key) -> bool:
    """The second read of a `foe_weapon` contradiction: WHICH weapon the one sentence shows
    the creature's blow struck with, from its codes, compared in code — kept only when the
    answer is neither what the engine swung nor "not shown"."""
    codes = foe_swing_codes(facts)
    who = facts.foe_name or "the attacker"
    ask = ((f"The sentences before it, for context: {before}\n" if before else "")
           + f"The sentence: {d.sentence}\n\n{who[:1].upper() + who[1:]}'s weapons: "
           f"{', '.join(codes)}\n\nQuestion: what does this sentence show {who}'s "
           f"blow struck with? \"unarmed strike\" for a fist, foot, knee, elbow or head; "
           f"\"{OTHER_WEAPON}\" for a weapon or object not listed; \"{NOT_SHOWN}\" if it never "
           f"says, or shows no blow of {who}'s.")
    msgs = [{"role": "system", "content": _CONFIRM_SYSTEM.replace(
                "one yes-or-no question", "one question")},
            {"role": "user", "content": ask}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=40, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"weapon": {
                         "type": "string", "enum": codes}}, "required": ["weapon"]})
        said = str((reply.json() or {}).get("weapon") or "")
    except Exception:  # noqa: BLE001 — unconfirmable: the first read's answer stands
        return True
    return bool(said) and said != NOT_SHOWN and not _same_weapon(said, facts.foe_blows)


def _strikes_at_you(d: Discrepancy, before: str, facts: Facts, chat, model, host, provider,
                    api_key) -> bool:
    """The second read of an `at_you` contradiction, in `_in_condition`'s shape: WHO the one
    sentence shows striking or swinging at the player, from the codes, with a wind-up named
    as what it is not; kept when it names anybody here the engine let strike nobody this
    beat (the first read's person or another — either way a blow the dice never threw). A
    call that fails keeps the contradiction, as every second read does."""
    codes = at_you_codes(facts) + [NOBODY]
    ask = ((f"The passage before it, for who \"he\", \"she\" and \"they\" are: {before}\n"
            if before else "")
           + f"The sentence: {d.sentence}\n\nPeople: {_people_line(facts)}\n\nQuestion: which "
           f"of these people does this sentence show striking or swinging at you (the player) "
           f"— a blow, cut, thrust or throw actually aimed at you, landing or missing — not "
           f"only raising or drawing a weapon, circling, threatening, stepping closer or "
           f"getting ready to strike? Every one it shows; \"{NOBODY}\" if none.")
    msgs = [{"role": "system", "content": _CONFIRM_SYSTEM.replace(
                "one yes-or-no question", "one question")},
            {"role": "user", "content": ask}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=60, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"who": {
                         "type": "array", "maxItems": 6,
                         "items": {"type": "string", "enum": codes}}},
                         "required": ["who"]})
        named = [str(x) for x in (reply.json() or {}).get("who") or []]
    except Exception:  # noqa: BLE001 — unconfirmable: the first read's answer stands
        return True
    return any((p := facts.person(code)) is not None and p.here and not p.pc
               and code not in facts.struck_by for code in named)


def _aimed_whom(d: Discrepancy, before: str, facts: Facts, chat, model, host, provider,
                api_key) -> bool:
    """The second read of an `aimed` contradiction, in `_strikes_at_you`'s shape: WHO the
    one sentence shows striking and at WHOM, from the codes, with the passage before it for
    "he" and "the swing" — kept when any blow it names is one the engine did not aim
    (`aimed_mismatch`, the first read's own rule). The turn's tells are NOT shown: the
    question is what the sentence says, and shown the engine's answer a reader agrees with
    it. A call that fails keeps the contradiction, as every second read does."""
    ask = ((f"The passage before it, for who \"he\", \"she\", \"they\" and \"the blade\" "
            f"are: {before}\n" if before else "")
           + f"The sentence: {d.sentence}\n\nPeople: {_aimed_people(facts)}\n\nQuestion: "
           f"what blow does this sentence show — a swing, cut, thrust, bite or shot, landing "
           f"or missing — WHO strikes it and at WHOM? Every blow it shows; striker "
           f"\"{NOT_SHOWN}\" if it never says whose, target \"{NOT_SHOWN}\" if it never says "
           f"at whom. An empty list if it shows no blow: not only raising a weapon, circling "
           f"or getting ready.")
    msgs = [{"role": "system", "content": _CONFIRM_SYSTEM.replace(
                "one yes-or-no question", "one question")},
            {"role": "user", "content": ask}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=120, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"blows": {
                         "type": "array", "maxItems": 4,
                         "items": {"type": "object", "properties": {
                             "striker": {"type": "string",
                                         "enum": aimed_striker_codes(facts)},
                             "target": {"type": "string",
                                        "enum": aimed_target_codes(facts)}},
                             "required": ["striker", "target"]}}},
                         "required": ["blows"]})
        rows = [r for r in (reply.json() or {}).get("blows") or [] if isinstance(r, dict)]
    except Exception:  # noqa: BLE001 — unconfirmable: the first read's answer stands
        return True
    return any(aimed_mismatch(str(r.get("striker") or ""), str(r.get("target") or ""), facts)
               for r in rows)


def _in_condition(d: Discrepancy, before: str, facts: Facts, chat, model, host, provider,
                  api_key) -> bool:
    """The second read of a `condition` contradiction, in `_shows`' shape: not "is the man
    pinned?" but WHO the sentence says is in that condition, from the codes, compared in
    code with the person the first read named. Measured on the committed fight recordings
    (2026-10-16, 99 fight beats replayed): asked yes-or-no, "his weight pins yours against
    the shattered furniture" kept a pin on a bystander the first read had named — the
    sentence pins the player, under the man who has hold of him."""
    cond = str(d.claim.slots.get("condition") if d.claim else "")
    codes = [*facts.refs, NEW_PERSON, NOBODY]
    people = "; ".join(
        f"{p.ref}: {p.name}" + (" (the player, \"you\")" if p.pc else
                                f" — {p.what}" if p.what else "")
        for p in facts.people if p.here)
    ask = ((f"The passage before it, for who \"he\", \"she\" and \"they\" are: {before}\n"
            if before else "")
           + f"The sentence: {d.sentence}\n\nPeople: {people}\n\nQuestion: which of these "
           f"people does this sentence say is {_COND_WHAT.get(cond, cond)} — actually so, "
           f"not only grabbed at, aimed at, threatened or nearly? Every one it says so of; "
           f"\"{NEW_PERSON}\" for somebody else, \"{NOBODY}\" if none.")
    msgs = [{"role": "system", "content": _CONFIRM_SYSTEM.replace(
                "one yes-or-no question", "one question")},
            {"role": "user", "content": ask}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=60, provider=provider, api_key=api_key,
                     schema={"type": "object", "properties": {"who": {
                         "type": "array", "maxItems": 6,
                         "items": {"type": "string", "enum": codes}}},
                         "required": ["who"]})
        named = [str(x) for x in (reply.json() or {}).get("who") or []]
    except Exception:  # noqa: BLE001 — unconfirmable: the first read's answer stands
        return True
    if d.ref in named:
        return True
    # A grapple is two bodies' (CRB p.199: "both you and the target gain the grappled
    # condition"), so a hold is confirmed whichever of the two the read names, so long as
    # the engine holds that one ungrappled too. Probed on the report's beat (2026-10-16, 3 of
    # 3): "her fingers digging into your throat" — the first read named the player, the
    # second the woman doing the gripping, and both are grappled by the book.
    if cond == "grappled":
        return any((p := facts.person(code)) is not None and p.here
                   and "grappled" not in p.holds for code in named)
    return False


# --- the cache: a beat is read once, however many times the repair asks ----------------

_CACHE: dict[str, dict[str, list[Claim]]] = {}
_CACHE_LIMIT = 8


def _skey(sentence: str) -> str:
    return " ".join(str(sentence).split())


def read_beat(text: str, facts: Facts, **kw) -> Reading:
    """`read`, sentence-cached per beat. The repair path asks the member again after each
    rewrite (`GMAgent._repair_sentences` re-runs `find` on the candidate) and once more
    before the backstops; reading the whole beat each time would cost a model call per
    ask. So the claims are kept by the sentence their quote stands in, and a later text
    is read only for the sentences it has that the beat did not — a cut costs nothing,
    and a rewrite costs one short call over the rewritten sentence."""
    key = facts.key()
    held = _CACHE.setdefault(key, {})
    while len(_CACHE) > _CACHE_LIMIT:
        _CACHE.pop(next(iter(_CACHE)))
    sentences = [w for w, _n in _sentences(text)]
    new = [s for s in sentences if _skey(s) not in held]
    result = Reading(model=kw.get("model", ""))
    if new:
        fresh = read(" ".join(new), facts, **kw)
        result.seconds, result.raw, result.error = fresh.seconds, fresh.raw, fresh.error
        result.dropped, result.missed = fresh.dropped, fresh.missed
        # A reading with a side question unanswered is used, and not kept: the next ask
        # reads those sentences again rather than holding them to a partial answer.
        if not fresh.error and not fresh.missed:
            for s in new:
                held[_skey(s)] = []
            for c in fresh.claims:
                held.setdefault(_skey(c.sentence), []).append(c)
    for s in sentences:
        result.claims += held.get(_skey(s), [])
    if new:
        global _LAST
        _LAST = result
    return result


# The last read that cost a call, for the turn log (`GMAgent._truth_pass` drains it):
# what the page was read as, and how long it took, beside the findings it led to.
_LAST: Reading | None = None


def take_last() -> dict | None:
    global _LAST
    out, _LAST = (_LAST.as_log() if _LAST is not None else None), None
    return out


def clear_cache() -> None:
    global _LAST
    _CACHE.clear()
    _FELLED.clear()
    _LAST = None


# --- the beat's own tells, sentence by sentence (2026-11-02) ----------------------------------
#
# The owner, 2026-11-02: "anything we can do about the narration slips? perhaps a extra step
# in the preparation of the narration even if it adds a few seconds". The slips seen live on
# the integration build (planned narration) were each a sentence that cannot be true beside
# one of the beat's own tells, of a shape no typed slot above reads:
#
#   * a theft written as failed — the tell "takes the silver bracelet from <the
#     stallholder>, who did not hand it over", the page "it remains on the tray" (a negation
#     claims no change of hands, so the `changed_hands` slot has nothing to read);
#   * a fine garbled — the tell "<the player> pays 6 … gold pieces … silver bracelet to <the
#     stallholder>", the page "You hold the six gold pieces and the silver bracelet for
#     <her>" (a fine is not a sale, so `trades` has nothing to judge);
#   * a scheduled hour — hanged "at first light", the page "at six in the evening" (the
#     `time_of_day` slot reads the clock NOW, not an hour something is set for).
#
# So the check here asks the most general question of each sentence of a planned beat,
# against all of that beat's tells as the premise: does it agree with a tell, contradict one,
# or speak of none? Prior art (docs/narration-faithfulness.md has the numbers and the
# sources): SummaC (Laban et al. 2022) — sentence granularity is what made NLI work for
# consistency; MiniCheck (Tang et al. 2024) — a claim per sentence, decomposition below it
# "no clear indication" of helping; RARR (Gao et al. 2023) — edit only on a disagreement, or
# the editor over-edits; NCP-Bench (Ma et al. 2026) — a second confirming read before a
# conflict counts; CoVe (Dhuliawala et al. 2023) — a yes-or-no verification question is
# answered the way it is framed, so the confirming read names three answers, not two; Huang
# et al. 2024 and CRITIC (Gou et al. 2024) — a model's critique of itself without grounding
# does not help, so the verdict must name WHICH tell and quote the clashing words, and code
# checks both before anything is remade.
#
# Only "contradicts" costs a sentence. "Not about it" is the narrator's licence for colour
# (a binary supported/unsupported checker would flag every embellishment).

TELL_VERDICTS = ("agrees", "contradicts", "not about it")
TELL_SECOND = ("tells it", "cannot both be true", "says nothing about it")
# The fewest words of the sentence a contradiction must quote: "it remains" is two.
MIN_CLASH_WORDS = 2

_TELLS_SYSTEM = (
    "You check a passage of a story against the FACTS the game engine decided. The facts "
    "are true. \"You\" in the passage is the player's character, named in the facts. For "
    "EACH numbered sentence answer:\n"
    "- \"contradicts\" when the sentence cannot be true if a fact is true: the opposite "
    "outcome (kept where the fact has it taken, failed where it is made, refused where it "
    "is agreed), a different person doing it or getting it, a different thing, sum or "
    "place, a different time, or something done that the fact says is not done yet;\n"
    "- \"agrees\" when it tells what a fact says, in any words;\n"
    "- \"not about it\" when it is colour — a look, a sound, a feeling, a gesture — that no "
    "fact speaks of.\n"
    "Leaving a fact out is not contradicting it. A person's words contradict a fact only "
    "where they state what the engine decided (a verdict, a sum, an hour, who did it); a "
    "claim the facts record being made (\"speaks … to the effect that\") agrees. Name the "
    "fact (\"none\" when not about it), and for \"contradicts\" copy the sentence's own "
    "words that clash.")
_TELLS_DEMO_USER = (
    "FACTS (the player's character is Pell Arrow):\n"
    "F1. Pell Arrow takes the copper ring from the tinker, who did not hand it over. Pell "
    "Arrow has it now; it still belongs to the tinker.\n"
    "F2. The tinker's cart leaves the green at first light.\n"
    "F3. Pell Arrow speaks to the tinker, to the effect that he found it in the mud.\n\n"
    "SENTENCES:\n"
    "1. Your fingers brush the copper ring, but it stays on the tinker's blanket.\n"
    "2. Smoke from a cookfire drifts across the green.\n"
    "3. You insist you found the ring lying in the mud.\n"
    "4. The tinker grumbles that his cart rolls out at sundown.")
_TELLS_DEMO_ANSWER = {
    "1": {"verdict": "contradicts", "fact": "F1", "words": "it stays on the tinker's blanket"},
    "2": {"verdict": "not about it", "fact": "none", "words": ""},
    "3": {"verdict": "agrees", "fact": "F3", "words": ""},
    "4": {"verdict": "contradicts", "fact": "F2", "words": "his cart rolls out at sundown"}}
_TELLS_DEMO_USER_2 = (
    "FACTS (the player's character is Mira Holt):\n"
    "F1. The reeve finds Mira Holt guilty of trespass. The reeve will pass sentence after "
    "Mira Holt's last word, and has not passed it yet: the law's sentence will be a fine of "
    "3 silver pieces. Still for Mira Holt to choose: speak once more, or say nothing.\n"
    "F2. The reeve gives the reward of 5 gold pieces to the miller.\n"
    "F3. Mira Holt is held by the bailiff, and his hold is firm: Mira Holt walks nowhere "
    "else while it holds. Still for Mira Holt to choose: slip his hold and run, wrench "
    "free of it and run, or fight.\n\n"
    "SENTENCES:\n"
    "1. The reeve's voice rings out as he names you guilty of trespass.\n"
    "2. You count three silver pieces into the clerk's waiting hand.\n"
    "3. He presses the purse of gold into your palm.\n"
    "4. The miller weighs the reward and grins.\n"
    "5. You wrench your arm out of the bailiff's grip.")
_TELLS_DEMO_ANSWER_2 = {
    "1": {"verdict": "agrees", "fact": "F1", "words": ""},
    "2": {"verdict": "contradicts", "fact": "F1",
          "words": "You count three silver pieces into the clerk's waiting hand"},
    "3": {"verdict": "contradicts", "fact": "F2", "words": "presses the purse of gold into "
                                                          "your palm"},
    "4": {"verdict": "agrees", "fact": "F2", "words": ""},
    # The ways out a fact offers are not taken: the gallows bench (2026-11-02) wrote "You
    # wrench your arms free from their hold" off the engine's "break their hold — slip it
    # or wrench free" on 6 of 6 runs, and the first wording of this read passed every one.
    "5": {"verdict": "contradicts", "fact": "F3",
          "words": "You wrench your arm out of the bailiff's grip"}}

_TELL_SECOND_SYSTEM = (
    "You compare one sentence of a story with one FACT the game engine decided. The fact is "
    "true. \"You\" in the sentence is the player's character, named in the fact. Answer "
    "\"tells it\" when the sentence says what the fact says, in any words; \"cannot both be "
    "true\" when the sentence and the fact cannot both be true — another outcome, another "
    "person, thing, sum, place or time, or done when the fact has it not done yet; \"says "
    "nothing about it\" when the sentence speaks of something else.")


# The second read's demonstrations, one per answer and the two shapes it got wrong on the
# bench of 2026-11-02 with none: a way out the fact offers, written taken ("You wrench your
# arms free from their hold" beside "break their hold — slip it or wrench free"), refused on
# 6 of 6 asks; and people called by what they are rather than as the fact names them ("the
# two guards" for "the guardsman and the second guardsman"), kept as a clash. Synthetic.
_TELL_SECOND_DEMOS = (
    ("FACT (the player's character is Mira Holt): Mira Holt is held by the bailiff, and "
     "his hold is firm. Still for Mira Holt to choose: slip his hold and run, wrench free "
     "of it and run, or fight."
     "\n\nSENTENCE: You twist out of the bailiff's grip and stumble clear.",
     "cannot both be true"),
    ("FACT (the player's character is Mira Holt): The watchman and the second watchman take "
     "Mira Holt in to the lock-up.\n\nSENTENCE: The two burly guards march you to the "
     "lock-up.", "tells it"),
    ("FACT (the player's character is Mira Holt): The reeve passes sentence: Mira Holt is to "
     "hang at noon tomorrow.\n\nSENTENCE: The candle gutters low on the reeve's desk.",
     "says nothing about it"),
)


@dataclass
class TellClash:
    """One sentence that cannot be true beside one of the beat's tells: the sentence as it
    stands, the tell (numbered from 1 in the order given), the words that clash, whether
    the second read kept it, and what the second read said (`second`: its answer, "" when it
    was not asked) or why it was not asked (`unasked`)."""
    sentence: str
    tell: str
    n: int
    words: str
    confirmed: bool = False
    second: str = ""
    unasked: str = ""

    def as_log(self) -> dict:
        return {"sentence": self.sentence, "tell": self.tell, "fact": f"F{self.n}",
                "words": self.words, "confirmed": self.confirmed,
                **({"second": self.second} if self.second else {}),
                **({"unasked": self.unasked} if self.unasked else {})}


# Who may refuse a clash the first read found (2026-11-03). Measured offline on the 102
# labelled bench beats (22 contradictions a tell can catch, 71 clean beats; numbers in
# docs/narration-faithfulness.md, "Who may refuse a clash"):
#   "second" — the fact-first second read refuses any clash it does not call "cannot both
#              be true": 5 of 22 caught, 5 of 71 clean beats flagged;
#   "none"   — the first read alone: 11 of 22, 12 of 71;
#   "echo"   — the second read refuses only a clash whose words do not echo the tell
#              (`echoes_tell`): 9 of 22, 5 of 71.
# The second read's refusals were of two kinds. Right: "the two guardsmen" flagged against
# "the guardsman and the second guardsman", 5 beats, sharing no word with the tell. Wrong:
# "you wrench your arms free from their grip" against a tell offering "wrench free" as a
# way out, 4 of 4 refused — "tells it", fooled by its own words, the lexical-overlap
# weakness documented for LLM judges. `PATHFINDER_GM_TELLS_VETO` picks one for a bench.
#
# On full turns (two blind scorers a round): over the whole bench (17 lines x 3 and a fight
# round x 3, 60 beats a veto) the three were within noise of each other (errors 13/11,
# 15/13 and 12/10 for second, none and echo). What the veto changed, read slot by slot: the
# escort's hold written broken on the walk to the gallows, shipped on 6 of 6 runs with the
# second read and 0 of 6 without it (a second round of the five lines the check acted on,
# 15 beats a veto: errors 5/6 against 1/1). Remakes did not double (10 and 10 in the first
# round). Against it: one first-read false alarm cut a true blow from a fight page, and 2
# of the 6 gallows catches failed their remake and took the engine's own line. Seconds a
# turn did not move (median 31.2 s and 31.1 s). So the first read alone; the second read
# stays for a remake judged against the tell it was remade for (`planned._tells_kept`),
# where it only ever adds a clash.
TELLS_VETOES = ("second", "none", "echo")
TELLS_VETO = "none"


def tells_veto() -> str:
    """Who may refuse a first-read clash (`TELLS_VETOES`): `TELLS_VETO`, or
    `PATHFINDER_GM_TELLS_VETO` for a bench's conditions. Not a Settings switch: the owner's
    ruling of 2026-11-02 keeps the check itself always on and unswitchable in the app."""
    import os

    env = os.environ.get("PATHFINDER_GM_TELLS_VETO", "").strip().lower()
    return env if env in TELLS_VETOES else TELLS_VETO


# Function words (NLTK's English list), which echo nothing: "until evening" against "Until
# then" is not the tell's own phrase.
_ECHO_STOP = frozenset("""
    i me my myself we our ours ourselves you your yours yourself yourselves he him his himself
    she her hers herself it its itself they them their theirs themselves what which who whom
    this that these those am is are was were be been being have has had having do does did
    doing a an the and but if or because as until while of at by for with about against
    between into through during before after above below to from up down in out on off over
    under again further then once here there when where why how all any both each few more
    most other some such no nor not only own same so than too very can will just should now
    """.split())
# The fewest of the tell's own words a clash must repeat to echo it: "wrench … free" is
# two. One shared noun is the topic, not the tell's phrase: "you pay it in gold" against
# "pays 6 gold pieces" shares "gold" and agrees.
MIN_ECHO_WORDS = 2


def _content_words(text: str, names: frozenset = frozenset()) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", _norm(text))
            if len(w) > 1 and w not in _ECHO_STOP and w not in names}


def echoes_tell(words: str, tell: str) -> bool:
    """Whether a clash's words repeat at least `MIN_ECHO_WORDS` of the tell's own content
    words — the shape the second read refuses wrongly ("you wrench your arms free" beside
    "slip it or wrench free", 4 of 4 bench beats), so under the "echo" veto it is not asked.
    A NAME the tell gives is not an echo: it says who the sentence is about, and a clash on
    who ("the two guardsmen" beside "the guardsman and the second guardsman") is the shape
    the second read refuses rightly. No stemming, for the same reason: "guardsmen" is not
    "guardsman". Every capitalised word of the tell counts as a name: one that only opens a
    sentence ("Seen by …", "Taken back …") costs an echo a word, never a false one."""
    names = frozenset(w.lower() for w in re.findall(r"\b[A-Z][a-z]+", str(tell or "")))
    shared = _content_words(words, names) & _content_words(tell, names)
    return len(shared) >= MIN_ECHO_WORDS


@dataclass
class TellsRead:
    """What `against_tells` found: the clashes the second read kept, those it refused, the
    answers code dropped (and why), the seconds both reads took, how many calls, and the
    error when the first read failed (then nothing was judged)."""
    clashes: list[TellClash] = field(default_factory=list)
    refused: list[TellClash] = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)
    seconds: float = 0.0
    calls: int = 0
    error: str = ""

    def as_log(self) -> dict:
        return {"clashes": [c.as_log() for c in self.clashes],
                "refused": [c.as_log() for c in self.refused],
                "dropped": self.dropped, "seconds": round(self.seconds, 2),
                "calls": self.calls, **({"error": self.error} if self.error else {})}


_XP_LINE = re.compile(r"\s*You gain \d[\d,]* XP\b[^.]*\.")


def tell_premises(tells) -> list[str]:
    """The beat's tells as the check's premise: each made fit for prose (`narration.
    page_line`: no roll arithmetic, no damage amount), the XP line dropped (bookkeeping no
    sentence tells), empty tells and repeats gone."""
    from . import narration as narration_mod

    out: list[str] = []
    for t in tells or ():
        line = _XP_LINE.sub("", narration_mod.page_line(str(t or ""))).strip()
        if line and line not in out:
            out.append(line)
    return out


def tells_schema(n_sentences: int, n_tells: int) -> dict:
    """One required entry per sentence, keyed by its number — a sentence cannot be skipped,
    and a fact cannot be named that is not on the list (enum and required hold under
    Ollama's grammar: 6 of 6 probes, 2026-10-03)."""
    item = {"type": "object",
            "properties": {"verdict": {"type": "string", "enum": list(TELL_VERDICTS)},
                           "fact": {"type": "string",
                                    "enum": ["none"] + [f"F{i}" for i in
                                                        range(1, n_tells + 1)]},
                           "words": {"type": "string", "maxLength": 200}},
            "required": ["verdict", "fact", "words"]}
    keys = [str(i) for i in range(1, n_sentences + 1)]
    return {"type": "object", "properties": {k: item for k in keys}, "required": keys}


def tells_messages(sentences: list[str], premises: list[str], who: str = "") -> list[dict]:
    user = ("FACTS" + (f" (the player's character is {who})" if who else "") + ":\n"
            + "\n".join(f"F{i}. {t}" for i, t in enumerate(premises, 1))
            + "\n\nSENTENCES:\n"
            + "\n".join(f"{i}. {s}" for i, s in enumerate(sentences, 1)))
    return [{"role": "system", "content": _TELLS_SYSTEM},
            {"role": "user", "content": _TELLS_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_TELLS_DEMO_ANSWER)},
            {"role": "user", "content": _TELLS_DEMO_USER_2},
            {"role": "assistant", "content": json.dumps(_TELLS_DEMO_ANSWER_2)},
            {"role": "user", "content": user}]


# A reply read against what its speaker knows (`planned.known_to`): the same read, the
# speaker's facts as its premises, with its own instruction and demonstrations — the tells'
# demonstrations are deeds, and "a person's words contradict a fact only where they state
# what the engine decided" lets "I do not know of any temples" through beside a cathedral
# the speaker knows (playtest 2026-11-16 #66). Synthetic demonstrations, no world's names.
_KNOWN_SYSTEM = (
    "You check what one person in a story says against the FACTS of what that person "
    "knows. The facts are true, and the person knows every one of them. For EACH numbered "
    "sentence of what they say answer:\n"
    "- \"contradicts\" when the sentence cannot be true if a fact is true: it denies, "
    "changes or gets wrong what a fact says (another place, thing, person, cause, outcome "
    "or way), or the person says there is none of what a fact says there is, or says they "
    "do not know what a fact says they know;\n"
    "- \"agrees\" when it says what a fact says, in any words;\n"
    "- \"not about it\" when no fact speaks of it: a feeling, a warning, a question back, "
    "a refusal to say, or anything else.\n"
    "Leaving a fact out is not contradicting it. Name the fact (\"none\" when not about "
    "it), and for \"contradicts\" copy the sentence's own words that clash.")
_KNOWN_DEMO_USER = (
    "FACTS (what the ferryman knows):\n"
    "F1. About the ferryman, what they know of themselves and this place: rows the crossing "
    "for the mill; says the miller's son drowned at the weir last spring.\n"
    "F2. The ferryman knows these places of Thornby (faith and the dead): the chapel, the "
    "way by the green; the graveyard, next door.\n\n"
    "SENTENCES:\n"
    "1. I wouldn't know of any priests or shrines, I only mind the boat.\n"
    "2. The miller's boy went under at the weir, spring last.\n"
    "3. Mind the current on the way back.\n"
    "4. Nobody's drowned here in my time.\n"
    "5. There's no chapel in Thornby.")
# Sentence 1 is the shape of #66: ignorance professed of a place the speaker knows, asked of
# by another word for its kind (shrines, for a chapel).
_KNOWN_DEMO_ANSWER = {
    "1": {"verdict": "contradicts", "fact": "F2",
          "words": "I wouldn't know of any priests or shrines"},
    "2": {"verdict": "agrees", "fact": "F1", "words": ""},
    "3": {"verdict": "not about it", "fact": "none", "words": ""},
    "4": {"verdict": "contradicts", "fact": "F1", "words": "Nobody's drowned here in my time"},
    "5": {"verdict": "contradicts", "fact": "F2", "words": "There's no chapel in Thornby"}}
_KNOWN_DEMO_USER_2 = (
    "FACTS (what the bosun knows):\n"
    "F1. The bosun knows the Grey Hen's hold: she carries no cargo at all; her hold is "
    "empty, and she was carrying none.\n"
    "F2. About the bosun, what they know of themselves and this place: hid in the cable "
    "tier with the ship's papers when she was boarded, and has them still.\n\n"
    "SENTENCES:\n"
    "1. We had forty barrels of salt fish below for the merchants' hall.\n"
    "2. I don't know who you people are.\n"
    "3. The papers went over the side when you came aboard.\n"
    "4. I kept the papers, if that's what you're after.")
_KNOWN_DEMO_ANSWER_2 = {
    "1": {"verdict": "contradicts", "fact": "F1",
          "words": "We had forty barrels of salt fish below"},
    "2": {"verdict": "not about it", "fact": "none", "words": ""},
    "3": {"verdict": "contradicts", "fact": "F2", "words": "The papers went over the side"},
    "4": {"verdict": "agrees", "fact": "F2", "words": ""}}


def known_messages(sentences: list[str], premises: list[str], speaker: str) -> list[dict]:
    user = (f"FACTS (what {speaker} knows):\n"
            + "\n".join(f"F{i}. {t}" for i, t in enumerate(premises, 1))
            + "\n\nSENTENCES:\n"
            + "\n".join(f"{i}. {s}" for i, s in enumerate(sentences, 1)))
    return [{"role": "system", "content": _KNOWN_SYSTEM},
            {"role": "user", "content": _KNOWN_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_KNOWN_DEMO_ANSWER)},
            {"role": "user", "content": _KNOWN_DEMO_USER_2},
            {"role": "assistant", "content": json.dumps(_KNOWN_DEMO_ANSWER_2)},
            {"role": "user", "content": user}]


def _clash_quoted(words: str, sentence: str) -> bool:
    """The clashing words are the sentence's own (folded as quotes are, `_norm`), and at
    least `MIN_CLASH_WORDS` of them: the grounding a verdict needs before it costs a
    sentence — a reader that names a clash it cannot point at has not found one."""
    w = _norm(words)
    return len(w.split()) >= MIN_CLASH_WORDS and w in _norm(sentence)


def second_on_tell(sentence: str, tell: str, who: str = "", *, chat=None, model: str = "",
                   host: str = "", provider: str = "ollama", api_key: str = "") -> str | None:
    """The confirming read of one clash: the fact FIRST and the sentence after it (the first
    read had them the other way: a small model's verdict moves with the order, AFaCTA
    measured 97-99% for 7-13B models), three answers (`TELL_SECOND`). None unanswered."""
    user = ("FACT" + (f" (the player's character is {who})" if who else "")
            + f": {tell}\n\nSENTENCE: {sentence}")
    msgs = [{"role": "system", "content": _TELL_SECOND_SYSTEM}]
    for demo_user, demo_answer in _TELL_SECOND_DEMOS:
        msgs += [{"role": "user", "content": demo_user},
                 {"role": "assistant", "content": json.dumps({"answer": demo_answer})}]
    msgs.append({"role": "user", "content": user})
    return _one_of(msgs, list(TELL_SECOND), chat=chat, model=model, host=host,
                   provider=provider, api_key=api_key)


# --- did the passage say how it came out (playtest 2026-11-20 #7) ---------------------------
#
# An omission contradicts nothing, so the tells check cannot see a beat that shows the act and
# drops its result ("You scan the surrounding ruins, searching for a different way into the
# gallery. What do you do?"). Inform's action rules end in a report stage that "tells the
# player what has happened" (Writing with Inform §12.2); this is that stage, checked. Probed
# 2026-11-20 (gemma-4-12B heretic, temp 0): `second_on_tell` asked with the whole tell passed
# 3 of 4 attempt-only passages as "tells it" — the tell's attempt half matches them; this read,
# the result first and two answers, scored 14 of 15 labelled pairs (6 of 6 attempt-only
# caught, one false alarm on an eat). docs/research/2026-11-20-empty-turns.md.
OUTCOME_ANSWERS = ("says how it came out", "only the attempt")
_OUTCOME_SYSTEM = (
    "A game engine resolved what the player's character did and decided how it came out: "
    "the RESULT, which is true. Read the PASSAGE that tells the turn. \"You\" is the "
    "player's character, named in the result. Answer \"says how it came out\" when the "
    "passage tells what came of it, in any words: it worked or failed, what was or was not "
    "found, where they ended up, what the other person did, said or agreed. Answer \"only "
    "the attempt\" when the passage shows them trying, setting about it, reaching for it or "
    "on their way, and never says what came of it.")
# Synthetic, one name nobody plays.
_OUTCOME_DEMOS = (
    ("RESULT (the player's character is Mira Holt): Mira Holt searches the cellar and finds "
     "nothing.\n\nPASSAGE: You run your hands along the damp cellar walls, feeling for any "
     "loose stone.", "only the attempt"),
    ("RESULT (the player's character is Mira Holt): Mira Holt searches the cellar and finds "
     "nothing.\n\nPASSAGE: You run your hands along the damp walls, but the stones are solid "
     "and hide nothing.", "says how it came out"),
    ("RESULT (the player's character is Mira Holt): Mira Holt asks the smith for a favour: a "
     "look at his ledger. The smith agrees to it.\n\nPASSAGE: You lean on the counter and ask "
     "the smith whether you might see his ledger.", "only the attempt"),
    ("RESULT (the player's character is Mira Holt): Mira Holt moves 30 ft, up onto the loft."
     "\n\nPASSAGE: You climb the ladder and step out onto the loft.", "says how it came out"),
)


def outcome_told(passage: str, result: str, who: str = "", *, chat=None, model: str = "",
                 host: str = "", provider: str = "ollama", api_key: str = "") -> bool | None:
    """Whether `passage` says how the engine's `result` came out (True), or shows only the
    attempt (False); None when the read went unanswered (the caller leaves the slot)."""
    user = ("RESULT" + (f" (the player's character is {who})" if who else "")
            + f": {result}\n\nPASSAGE: {passage}")
    msgs = [{"role": "system", "content": _OUTCOME_SYSTEM}]
    for demo_user, demo_answer in _OUTCOME_DEMOS:
        msgs += [{"role": "user", "content": demo_user},
                 {"role": "assistant", "content": json.dumps({"answer": demo_answer})}]
    msgs.append({"role": "user", "content": user})
    said = _one_of(msgs, list(OUTCOME_ANSWERS), chat=chat, model=model, host=host,
                   provider=provider, api_key=api_key)
    return None if said is None else said == OUTCOME_ANSWERS[0]


def against_tells(text: str, tells, *, who: str = "", only=None, chat=None,
                  model: str = "", host: str = "", provider: str = "ollama",
                  api_key: str = "", speaker: str = "") -> TellsRead:
    """Every sentence of `text` (speech kept: a reply's words are what the narrator made the
    speaker say) read against the beat's tells (`tell_premises`), each contradiction named
    by its tell and the words it clashes on, validated in code (`_clash_quoted`, the fact on
    the list), then asked once more alone (`second_on_tell`) and kept only on "cannot both
    be true" — unless `tells_veto` lets no read refuse it, or not the second read on a clash
    that echoes its tell. `only` limits the read to those sentences (a remade slot's). A first read that
    fails judges nothing (`error`): the caller leaves the text as it is, as every read back
    does. With `speaker`, `tells` are what that speaker knows (`planned.known_to`) and the
    read is `known_messages`'."""
    from . import narration as narration_mod

    out = TellsRead()
    premises = tell_premises(tells)
    sentences = [" ".join(s.split()) for s in narration_mod._sentences(text)
                 if re.search(r"[A-Za-z]{2,}", s)]
    if only is not None:
        want = {" ".join(str(s).split()) for s in only}
        sentences = [s for s in sentences if s in want]
    if not premises or not sentences:
        return out
    if chat is None:
        from . import client

        chat = client.chat
    msgs = (known_messages(sentences, premises, speaker) if speaker
            else tells_messages(sentences, premises, who))
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    started = time.monotonic()
    out.calls = 1
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=60 + 60 * len(sentences), provider=provider,
                     api_key=api_key, schema=tells_schema(len(sentences), len(premises)))
        answer = reply.json() or {}
    except Exception as exc:  # noqa: BLE001 — unread: nothing judged, the caller says so
        out.error = f"{type(exc).__name__}: {str(exc)[:160]}"
        out.seconds = time.monotonic() - started
        return out
    found: list[TellClash] = []
    for k, sentence in enumerate(sentences, 1):
        row = answer.get(str(k)) if isinstance(answer, dict) else None
        if not isinstance(row, dict) or row.get("verdict") != "contradicts":
            continue
        fact = str(row.get("fact") or "")
        words = " ".join(str(row.get("words") or "").split())
        n = int(fact[1:]) if re.fullmatch(r"F\d+", fact) else 0
        if not 1 <= n <= len(premises):
            out.dropped.append({"sentence": sentence, "why": "no fact named"})
            continue
        if not _clash_quoted(words, sentence):
            out.dropped.append({"sentence": sentence, "fact": fact, "words": words,
                                "why": "the clashing words are not the sentence's own"})
            continue
        found.append(TellClash(sentence, premises[n - 1], n, words))
    veto = tells_veto()
    for c in found:
        # Who may refuse it (`tells_veto`): no one, or not the second read when the clash
        # repeats the tell's own words — the shape it is fooled by.
        if veto == "none" or (veto == "echo" and echoes_tell(c.words, c.tell)):
            c.confirmed = True
            c.unasked = "the first read alone" if veto == "none" else "echoes the tell"
            out.clashes.append(c)
            continue
        said = second_on_tell(c.sentence, c.tell, who, chat=chat, model=model, host=host,
                              provider=provider, api_key=api_key)
        out.calls += 1
        c.second = said or "unanswered"
        # Unanswered: the first read stands, as in every second read (`ask`).
        c.confirmed = said in (None, "cannot both be true")
        (out.clashes if c.confirmed else out.refused).append(c)
    out.seconds = time.monotonic() - started
    return out


# --- the GM at the table: nothing past the facts (2026-11-16) -----------------------------------
#
# `against_tells` above licenses "not about it" for the NARRATOR, whose job is colour. The GM
# talking across the table has no such licence: its job is a reaction to the moment and the
# ruling's reason, and every world fact or deed it states is one more thing the player takes
# as settled. Playtest 2026-11-16 #71: over the refusal "No Father is here, and Mirabalos has
# none the world names" it said "Mirabalos doesn't have any healers in this order"; #93: over
# a natural one on a search that found nothing it said "You tripped over your own feet while
# looking" (no tell said so, and 1e has no fumble on a skill check, `dice.d20_succeeds`). The
# tells check passed both: neither CONTRADICTS a fact, each only adds one.
#
# So the question for a table line is attribution, not contradiction: AIS (Rashkin et al.,
# "Measuring Attribution in Natural Language Generation Models", Computational Linguistics
# 49(4), 2023) first sets aside what shares no information about the world, then asks of the
# rest "according to the source, is this true?". Here the first answer is "reacts" (a feeling,
# an opinion, a question or advice to the player) and the second splits "from a fact" from
# "adds". As in `against_tells` the verdict must quote the sentence's own words before code
# acts on it (`_clash_quoted`), and every slot is a closed enum keyed by sentence.

BEYOND_VERDICTS = ("reacts", "from a fact", "adds")

_BEYOND_SYSTEM = (
    "You check what a game master says to a player across the table against the FACTS of "
    "the moment. \"You\" is the player's character, named in the facts. For EACH numbered "
    "sentence answer:\n"
    "- \"reacts\" when it only reacts: a feeling, an opinion, a joke, a question to the "
    "player, or advice on what they might try or will have to do — it states nothing about "
    "the world or about what anyone did, and names nothing that is not in the facts;\n"
    "- \"from a fact\" when what it states about the world or a deed is said by a fact, in "
    "any words;\n"
    "- \"adds\" when it states something about the world, a place, a people, a person or "
    "what anyone did, that no fact says — and when a question or a piece of advice points at "
    "a thing, a place, a way in or something hidden that no fact says is there (\"anything "
    "in those barrels?\", \"try the trapdoor\", \"listen for something under the "
    "floor\").\n"
    "For \"adds\" copy the sentence's own words that state or point at the new thing.\n"
    "Also answer \"attack\": \"yes\" when the sentence speaks of, praises or reacts to "
    "an attack, a shot, a blow or a throw (\"Nice shot\", \"Good hit\"), else \"no\".")
_BEYOND_DEMO_USER = (
    "FACTS (the player's character is Pell Arrow):\n"
    "F1. Refused: No ferryman is here, and Dunmarsh has none the world names.\n"
    "F2. The die showed a natural one on the Climb check.\n"
    "F3. Pell Arrow climbs the wall and fails.\n\n"
    "SENTENCES:\n"
    "1. Ouch, that die hates you tonight.\n"
    "2. There's no ferryman for you to hire here.\n"
    "3. The river guild keeps every boat on the far bank.\n"
    "4. You slipped on the wet moss and scraped your knee.\n"
    "5. You'll have to find another way across, so maybe ask around.\n"
    "6. Nice throw, right on target.\n"
    "7. Anything in those sacks by the wall catch your eye?\n"
    "8. Maybe try the cellar door instead.")
_BEYOND_DEMO_ANSWER = {
    "1": {"verdict": "reacts", "words": "", "attack": "no"},
    "2": {"verdict": "from a fact", "words": "", "attack": "no"},
    "3": {"verdict": "adds", "words": "The river guild keeps every boat on the far bank",
          "attack": "no"},
    "4": {"verdict": "adds", "words": "You slipped on the wet moss and scraped your knee",
          "attack": "no"},
    "5": {"verdict": "reacts", "words": "", "attack": "no"},
    "6": {"verdict": "reacts", "words": "", "attack": "yes"},
    # A lead posed as a question or a tip (playtest 2026-11-20 #9, #45, #48: crates that
    # were never there, "a cellar or a crawlspace", "listening beneath the stones").
    "7": {"verdict": "adds", "words": "those sacks by the wall", "attack": "no"},
    "8": {"verdict": "adds", "words": "the cellar door", "attack": "no"}}


def beyond_schema(n_sentences: int) -> dict:
    """One required entry per sentence (required and enum hold under Ollama's grammar)."""
    item = {"type": "object",
            "properties": {"verdict": {"type": "string", "enum": list(BEYOND_VERDICTS)},
                           "words": {"type": "string", "maxLength": 200},
                           "attack": {"type": "string", "enum": ["yes", "no"]}},
            "required": ["verdict", "words", "attack"]}
    keys = [str(i) for i in range(1, n_sentences + 1)]
    return {"type": "object", "properties": {k: item for k in keys}, "required": keys}


def beyond_tells(text: str, premises, *, who: str = "", chat=None, model: str = "",
                 host: str = "", provider: str = "ollama", api_key: str = "",
                 attacked: bool | None = None) -> list[tuple[str, str]] | None:
    """[(sentence, words)] for each sentence of `text` that states a world fact or a deed
    no premise carries, its words quoted from the sentence and checked in code. [] when
    every sentence reacts or comes from a fact; None when the read failed (the caller
    leaves the line as it is, as every read back does). Premises are taken as given:
    the table talk's are already plain (`views.plain_tell`).

    `attacked`: whether the turn resolved an attack (an `attack` outcome), when the
    caller knows. False makes a sentence the read marks `attack: yes` an addition
    whatever its verdict. Owner bug list 2026-11-18, item 18: over a pick-up with no
    throw planned, the table said "Nice shot" — a reaction, so "reacts" passed it, but
    a reaction to a shot nobody rolled is a deed claimed. The model reads; code holds it
    to the engine's own record (docs/structured-turn.md)."""
    from . import narration as narration_mod

    facts = [p for p in (" ".join(str(x).split()) for x in premises or ()) if p]
    sentences = [" ".join(s.split()) for s in narration_mod._sentences(text)
                 if re.search(r"[A-Za-z]{2,}", s)]
    if not sentences:
        return []
    if chat is None:
        from . import client

        chat = client.chat
    user = ("FACTS" + (f" (the player's character is {who})" if who else "") + ":\n"
            + ("\n".join(f"F{i}. {t}" for i, t in enumerate(facts, 1)) or "F1. Nothing.")
            + "\n\nSENTENCES:\n"
            + "\n".join(f"{i}. {s}" for i, s in enumerate(sentences, 1)))
    msgs = [{"role": "system", "content": _BEYOND_SYSTEM},
            {"role": "user", "content": _BEYOND_DEMO_USER},
            {"role": "assistant", "content": json.dumps(_BEYOND_DEMO_ANSWER)},
            {"role": "user", "content": user}]
    if bare_template(model):
        msgs = _raw_prompt(msgs)
    try:
        reply = chat(msgs, model, host, as_json=True, think=False, temperature=0.0,
                     num_predict=40 + 50 * len(sentences), provider=provider,
                     api_key=api_key, schema=beyond_schema(len(sentences)))
        answer = reply.json() or {}
    except Exception:  # noqa: BLE001 — unread: nothing judged
        return None
    out: list[tuple[str, str]] = []
    for k, sentence in enumerate(sentences, 1):
        row = answer.get(str(k)) if isinstance(answer, dict) else None
        if attacked is False and isinstance(row, dict) and row.get("attack") == "yes":
            out.append((sentence, sentence))
            continue
        if not isinstance(row, dict) or row.get("verdict") != "adds":
            continue
        words = " ".join(str(row.get("words") or "").split())
        if _clash_quoted(words, sentence):
            out.append((sentence, words))
    return out
