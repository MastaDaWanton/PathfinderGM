"""A promise somebody makes the player is one the engine keeps, or it is not made.

Playtest 2026-11-27 (class I, owner card 7): Pipsen the bookmaker said "I can certainly find
you an opponent" and "I'll see what I can do", and nothing held either; nobody ever came. The
reply is read for an undertaking (`gm.beat_verify.promised_sentence`), and what it promises is
looked up here: a fight from somebody who stages bouts is KEPT, as a recorded engagement with
a time and a place (`terms_for`), and the speaker comes to find the player when it falls due
(`settle`). Anything else is written again as an honest line (gm/planned.py `_promise_kept`).
docs/research/2026-11-28-pt-promises.md holds the sources and the options refused.

The engagement is an ActiveEffect (`states.PROMISED`) on the one who promised, so it is saved
with them and goes when it is kept or lapses (law 2); it is told by the very line that says it
on the page, and again when it is kept (law 3).
"""
from __future__ import annotations

from . import states

FIGHT = "a fight"
WORK = "work"
WORD = "word of someone or something"
PAPERS = "papers or membership"
OTHER = "something else"
# The kinds the reader answers in (`beat_verify.promised_sentence`): a closed set, so the
# grammar holds it. WORK is the job check's (`planned._no_job_made_up`), never this door's.
ABOUTS = (FIGHT, WORK, WORD, PAPERS, OTHER)

HOUR = 60
DAY = 24 * 60
# How far ahead a fight is looked for: three days, the span a bookmaker's "soon" can mean
# and short enough that the player is still in town to be found.
LOOK_AHEAD = 3 * DAY
SOURCE = "promise"


def _bout_minute(scene, place: str) -> int | None:
    """The first whole hour at least an hour off when `place` is open and has no bout
    staged that day: the speaker needs the time to find an opponent, and the house stages
    one bout a day (`arena.staged_today`)."""
    from . import keepers

    now = int(scene.clock_minutes)
    staged = (getattr(scene, "rewarded", None) or {}).get(f"bout|{place}")
    minute = (now // HOUR + 2) * HOUR
    while minute <= now + LOOK_AHEAD:
        if keepers.open_now(place, minute, getattr(scene, "founded", ()) or ()) \
                and staged != minute // DAY:
            return minute
        minute += HOUR
    return None


def terms_for(engine, actor, about: str) -> dict | None:
    """What the engine can keep of `actor` promising the player `about`, or None.

    A fight only, and only from somebody who stages bouts (`arena.bout_place`): the next
    hour the house can stage one. Everything else is not kept and is said honestly."""
    from . import arena, jobs

    if about != FIGHT or actor is None:
        return None
    scene = engine.scene
    place = arena.bout_place(scene, actor, getattr(engine, "world", None))
    if not place:
        return None
    minute = _bout_minute(scene, place)
    if minute is None:
        return None
    from . import keepers

    where = engine._place_name(place)
    if where == "the street":       # `_place_name`'s answer for a place it cannot find
        where = keepers.label_of(place)
    when = jobs.when_words(minute, int(scene.clock_minutes))
    pc = scene.pc()
    return {"about": FIGHT, "at": place, "where": where, "minute": minute,
            "location": str(scene.location_id or ""), "to": getattr(pc, "ref", "pc"),
            "said": f"{actor.name[:1].upper()}{actor.name[1:]} will come and find {getattr(pc, 'name', 'the player')} "
                    f"{when}, with a bout for them at {where}."}


def held(actor) -> list:
    """The promises this person holds, as their effects."""
    return [e for e in getattr(actor, "effects", ()) or ()
            if states.PROMISED in (e.tags or ())]


def promise(engine, ref: str, terms: dict):
    """Record `terms` (from `terms_for`) on the person who promised: the Outcome, told."""
    from .activeeffect import ActiveEffect
    from .engine import Outcome

    actor = engine.scene.people.get(ref)
    if actor is None or not terms:
        return None
    actor.remove_effects(source=f"{SOURCE}:{ref}")      # one promise a person: the latest
    actor.apply_effect(ActiveEffect(
        name="a promise", kind="bond", key=f"{SOURCE}:{ref}", source=f"{SOURCE}:{ref}",
        origin=SOURCE, duration="until-dismissed", tags=(states.PROMISED,),
        payload={k: terms[k] for k in ("about", "at", "where", "minute", "location", "to")}))
    return Outcome(intent_id="", op="promise", tell=terms["said"], because="a promise",
                   effects=[{"kind": "promise", "ref": ref, "about": terms["about"],
                             "at": terms["at"], "minute": terms["minute"],
                             "origin": f"{SOURCE}:{ref}"}])


def known_line(engine, actor, name: str) -> str:
    """What the person knows of a promise they hold, for their reply (`planned.known_to`),
    so what they say of it later is read against it."""
    from . import jobs

    now = int(engine.scene.clock_minutes)
    for e in held(actor):
        p = e.payload or {}
        return (f"{name} has promised to come and find the player "
                f"{jobs.when_words(int(p.get('minute', now)), now)} with a bout for them at "
                f"{p.get('where')}, and will.")
    return ""


def settle(engine) -> list:
    """Promises fallen due this batch: kept by the one who made them coming to find the
    player, when the player is in the same settlement and not fighting; lapsed a day past
    the minute with the player away. Outcomes with their tells (law 3); the shape
    `jobs.settle` uses."""
    from . import places as places_mod
    from . import population
    from .engine import Outcome

    scene = engine.scene
    pc = scene.pc()
    if pc is None or getattr(scene, "in_encounter", False):
        return []
    now = int(scene.clock_minutes)
    here = str(scene.at or "")
    out = []
    by_ref = {r.get("ref"): r for r in (scene.population or {}).values() if r.get("ref")}
    for ref, a in list(scene.people.items()):
        for e in held(a):
            p = e.payload or {}
            if now < int(p.get("minute", now)):
                continue
            in_town = (str(scene.location_id or "") == str(p.get("location") or "")
                       and places_mod.location_of(here) == str(p.get("location") or ""))
            if a.is_down or a.has_state("state.down.dead"):
                a.remove_effects(match=lambda x, e=e: x is e)
                continue
            if not in_town or pc.is_down:
                if now > int(p.get("minute", now)) + DAY:
                    a.remove_effects(match=lambda x, e=e: x is e)
                continue
            a.remove_effects(match=lambda x, e=e: x is e)
            came = a.at != here
            if came:
                scene.move(ref, here)
                if ref in by_ref:
                    population.seen(scene, by_ref[ref])
            where = p.get("where") or "the bout"
            pre = (f"{a.name[:1].upper()}{a.name[1:]} comes to find {pc.name}, as promised"
                   if came else f"{a.name[:1].upper()}{a.name[1:]} turns to {pc.name}, as "
                                f"promised")
            out.append(Outcome(
                intent_id="", op="promise", because="a promise kept",
                tell=f"{pre}: there is a bout for {pc.name} at {where} now, if {pc.name} "
                     f"will fight it.",
                effects=[{"kind": "promise", "ref": ref, "state": "kept",
                          "at": p.get("at"), "origin": f"{SOURCE}:{ref}"}]
                # Their coming, as the clock's own comings are recorded: measured live, the
                # page's presence read cut "the master of the games approaches you" without
                # it, and left "He informs you that a bout is waiting" with nobody named.
                + ([{"kind": "arrives", "ref": ref, "at": here, "origin": f"{SOURCE}:{ref}"}]
                   if came else [])))
    return out
