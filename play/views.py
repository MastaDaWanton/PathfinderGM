"""The play loop, as a browser page.

One turn is: player text -> GM call 1 -> validate -> resolve -> (maybe suspend for a
player roll) -> GM call 2. The dice popup is a real suspension of resolution, not a
cosmetic prompt: the engine is genuinely stopped mid-list until the player answers.
"""
from __future__ import annotations

import logging
import json
import re

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from gm import (client, intimate as intimate_mod, judgement, ledger as ledger_mod,
                narration as narration_mod, prompts, speech as speech_mod, watcher)
from gm.agent import GMAgent, TurnPlan
from gm.client import ModelUnavailable, available
from rules import awareness, biomes, grid, skilluses
from rules import places as places_mod
from rules import surprise as surprise_mod
from rules.intents import CARGO_COUNT_MAX, IntentError

from . import campaign as campaign_mod
from . import concurrency
from .apiutil import read_body, read_int, script_json
from . import downed, gm_answers, player_input, roster, table_talk
from . import history as history_mod


def _recent_events(world, location, limit=4):
    """A few things this place remembers. Grounding, and a budget.

    The selection and the sort live on `World.events_touching`, which is where the
    export's own quirks belong. This used to filter on `location.id in e.entity_ids`
    directly and returned an empty list for every one of the shipped world's 74
    entities, because the export never fills that field in — so the whole "WHAT THIS
    PLACE REMEMBERS" section of the brief had never once reached the model.
    """
    return world.events_touching(location.id if location else None)[:limit]


def _where_the_ground_is(scene) -> tuple[str, str]:
    """(the place's name, what that kind of place is made of) for the map tray.

    Both read off the same two functions the floorplan itself uses, so the caption can
    never describe a different place from the one drawn.
    """
    from rules import floorplan

    at = str(getattr(scene, "at", "") or "")
    if not at:
        return "", ""
    founded = getattr(scene, "founded", None) or ()
    name = places_mod.said_name(at, founded)
    here = None
    try:
        here = places_mod.find(places_mod.for_scene(None, at, founded=founded), at)
        if here is not None and getattr(here, "name", ""):
            name = str(here.name)
    except Exception:      # noqa: BLE001 — a caption is never worth failing a turn over
        pass
    try:
        # The place's own shape when it has one: a dungeon room is underground ground,
        # not the ruin its id was minted under (playtest 2026-11-23 #1).
        about = str(floorplan.shape_for(at, places_mod.terrain_of(at),
                                        getattr(here, "shape", None)).about or "")
    except Exception:      # noqa: BLE001
        about = ""
    return name, about


def _talk_state(c) -> list[dict]:
    """The conversation as the panel shows it: each person, their step, their regard."""
    from rules import attitude as attitude_mod

    try:
        engine = c.engine()
        return [{"ref": a.ref, "name": a.name,
                 "attitude": attitude_mod.of(a),
                 "regard": attitude_mod.regard_of(a),
                 "regard_max": attitude_mod.REGARD_MAX}
                for a in engine.talking_to()]
    except Exception:      # noqa: BLE001 — a panel line is never worth failing a turn
        return []


# The bodies the board draws something other than a standing person for (scene3d.js
# figures, the flat token's glyph). Asked of the type vocabulary (law 1), never of a name:
# the world owns its own races, and an Orc in one world is a wolf-rider in the next.
_ON_ALL_FOURS = ("type.animal", "type.vermin", "type.magical-beast", "type.dragon",
                 "type.construct", "type.plant", "type.aberration")


def _marks(names: dict) -> dict:
    """ref -> the letters on a token's plate, one rule for both boards. One letter, the
    name's own (a leading "the"/"a" skipped), unless another token shares it; then two
    ("Ty", "Tr"), then first and last word's ("TB"). Live 2026-11-11 the market showed
    two Ts and two Vs and nothing on the board told them apart."""
    def words(n):
        w = str(n or "?").split() or ["?"]
        return w[1:] if len(w) > 1 and w[0].lower() in ("the", "a", "an") else w

    rules = (lambda w: w[0][:1].upper(),
             lambda w: w[0][:1].upper() + w[0][1:2].lower(),
             lambda w: w[0][:1].upper() + w[-1][:1].upper())
    out = {}
    for r, n in names.items():
        for rule in rules:
            m = rule(words(n))
            if not any(o != r and rule(words(on)) == m for o, on in names.items()):
                break
        out[r] = m
    # Still clashing after all three (live 2026-11-13: four "the stallholder at the ...
    # stall" in one market all read "SS"): number them, initial first, in ref order.
    seen: dict = {}
    for r in names:
        seen.setdefault(out[r], []).append(r)
    for m, refs in seen.items():
        if len(refs) > 1:
            for i, r in enumerate(refs, 1):
                out[r] = f"{m[:1]}{i}"
    return out


def _sits(scene, ref, a) -> list | None:
    """Which way a person seated at a table faces it ([dx, dy]), or None for standing.
    Drawing only, like `form`: no rule reads it and it is no state (standing up is not
    an action here). Out of a fight, not the player, beside a table on the floor: the
    posts put tavern patrons at tables and the board stood them up there (plan item 11)."""
    g = getattr(scene, "grid", None)
    sq = scene.positions.get(ref)
    if g is None or not sq or a.is_pc or scene.in_encounter or a.hp <= 0 \
            or (len(sq) > 2 and sq[2]):
        return None
    tables = {tuple(t[:2]) for f in (g.fixtures or ())     # None on an untyped grid
              if f["kind"] == "table" and f["level"] == 0 for t in f["squares"]}
    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
        if (sq[0] + dx, sq[1] + dy) in tables:
            return [dx, dy]
    return None


def _body_form(a) -> str:
    """How the map draws this body: "ooze", "beast" or "humanoid". A creature's type is
    in its stat block and visible at a glance, so it is the player's to see. Anything
    with no type tag (the player, a world's own people) stands as a person."""
    if a.has_state("type.ooze"):
        return "ooze"
    if any(a.has_state(t) for t in _ON_ALL_FOURS):
        return "beast"
    return "humanoid"


def _shown_conditions(a) -> list[str]:
    """The words the panel prints after a person's hit points, and the book's head and the
    combat bar beside them: their conditions, with how they stand towards the player
    taken from the one reader (`attitude.word_for_panel`) rather than from whichever
    attitude CONDITION happens to be on them. The two used to differ: a standing regard
    that put somebody at hostile with no step held showed nothing here while the brief
    and the map read hostile."""
    from rules import attitude as attitude_mod
    from rules import states

    shown = [x.name for x in a.conditions
             if not any(states.matches(t, "attitude") for t in states.tags_for(x.key))]
    # A poison or a disease running in them (`Actor._afflicted`) is not a condition row,
    # and without this the panel showed nothing for a fever that rolls a save every day:
    # "filth fever", by the affliction's own name.
    shown += [e.name for e in a.effects if e.kind == "affliction" and e.name]
    word = attitude_mod.word_for_panel(a)
    return shown + ([word] if word else [])


def _busy_state(c) -> str:
    pc = c.scene.pc()
    if pc is None:
        return ""
    try:
        return str(c.engine()._too_busy_to_forage(pc) or "")
    except Exception:      # noqa: BLE001
        return ""


def _where_state(c) -> dict:
    """`scene.where_label`, `where_detail` and `setting`: the panel's "where", read from
    `geography.where` so the panel and (from Lane B) the brief say it one way. Phase 1's
    `where` reproduces today's "{location} · {scale}" and biome exactly."""
    from rules import geography

    try:
        here = c.engine().here()
    except Exception:      # noqa: BLE001 — the label falls back to the settlement alone
        here = None
    try:
        w = geography.where(c.world, c.scene, here)
        return {"where_label": w.label, "where_detail": w.detail, "setting": w.setting}
    except Exception:      # noqa: BLE001 — a panel line is never worth failing a turn
        return {"where_label": "", "where_detail": "", "setting": ""}


def _exits_state(c) -> list[dict]:
    """`scene.exits`: the ways on from here, rebuilt from the engine every state (I6,
    play/exits.py). The model never touches it; [] when there is nowhere to go from."""
    from . import exits as exits_mod

    try:
        return exits_mod.exits(c.engine(), c.world)
    except Exception:      # noqa: BLE001 — a row of buttons is never worth failing a turn
        return []


def _passage_offer(c, exits=None) -> dict:
    """`scene.passage_offer`: {"seller", "rows"} while the player is talking with the
    port's harbourmaster (`Engine.passage_seller`), the rows the exits row's own passage
    rows, so taking one is the exits row's journey (`_take_the_exit`). Else {}.

    Measured live 2026-11-13: "I ask the master for passage to Mirabalos, pay the fare and
    go aboard" was read as talk and booked nothing. The words are never read for it here:
    who the player is talking with is the engine's (`talking_to`), and the berths and
    their fares are the engine's (`passage_quote`, through `play/exits.py`)."""
    try:
        engine = c.engine()
        seller = engine.passage_seller()
        if seller is None or c.scene.in_encounter or engine.aboard() is not None                 or seller.ref not in {a.ref for a in engine.talking_to()}:
            return {}
        from rules import journey as journey_mod

        berths = {leg.to_id for leg in journey_mod.legs_from(c.world, c.scene.location_id)
                  if leg.by_sea}
        rows = [r for r in (exits if exits is not None else _exits_state(c))
                if r.get("journey") and r.get("id") in berths and not r.get("blocked")]
    except Exception:      # noqa: BLE001 — an offer is never worth failing a turn
        return {}
    return {"seller": str(seller.name), "rows": rows} if rows else {}


def _passage_note(c) -> str:
    """The brief's line while the berths are offered: the prose has the harbourmaster
    name them and settles nothing — the berth is bought from the offer on the screen."""
    offer = _passage_offer(c)
    if not offer:
        return ""
    berths = "; ".join(f"to {r['name']}, {r['time_words']}" for r in offer["rows"])
    seller = offer["seller"][:1].upper() + offer["seller"][1:]
    return (f"{seller} sells berths: {berths}. They may name these fares; no coin "
            f"changes hands and nobody goes aboard in the prose — the player books a "
            f"berth from the offer on the screen.")


def _known_places_state(c) -> dict:
    """`scene.known_places` (play/atlas.py), rebuilt every state like the chart beside it;
    {} when there is nowhere to stand. Never worth failing a turn over."""
    from . import atlas

    try:
        return atlas.known_places(c.engine(), c.world)
    except Exception:      # noqa: BLE001 — a map is never worth failing a turn
        import logging

        logging.getLogger("pathfindergm").exception("the known-places state failed")
        return {}


def _places_found_state(c) -> dict:
    """`scene.places_found`: the fog-of-war place chart (play/places_found.py), rebuilt
    from the engine every state beside the exits row it is read from. {} when there is
    nowhere to chart."""
    from . import places_found

    try:
        return places_found.chart(c.engine(), c.world)
    except Exception:      # noqa: BLE001 — a chart is never worth failing a turn
        import logging

        logging.getLogger("pathfindergm").exception("the places-found chart failed")
        return {}


def _spellcasting_state(pc) -> dict:
    """How the PC casts, for the Spells button (design F §4.4): shown on `kind`, not on
    `pc.castable`, which offers a prepared caster's whole book when nothing is prepared
    (fix-interfaces §1.7 F1). `empty_slots` is Lane E's to fill (§2.10)."""
    from rules import casting

    kind = ""
    if pc is not None and casting.is_caster(pc):
        kind = str(casting.caster_data(pc).get("kind", "") or "")
        if kind not in ("prepared", "spontaneous"):
            kind = ""
    nothing = kind == "prepared" and not any(
        int(n or 0) > 0 for n in (getattr(pc, "prepared", None) or {}).values())
    # The slots a morning left empty, for the sheet's warning (item 21.4) — keyed by the
    # level as a string, the shape §2.10 gives the wire.
    empty = ({str(lvl): int(n) for lvl, n in casting.empty_slots(pc).items()}
             if kind == "prepared" else {})
    return {"kind": kind, "nothing_prepared": bool(nothing), "empty_slots": empty}


def _latest_areas(c) -> list[dict]:
    """`scene.grid.areas`: [{"spell", "cells"}] for the casts of the latest resolved turn,
    or []. A turn with no cast shows none — an area is the turn's ruling, not scenery."""
    for entry in reversed(getattr(c, "turn_log", None) or []):
        if entry.get("kind") not in ("turn", "resolution"):
            continue
        out = []
        for o in entry.get("outcomes") or []:
            if o.get("op") != "cast":
                continue
            for e in o.get("effects") or []:
                area = e.get("area") if e.get("kind") == "cast" else None
                if isinstance(area, dict) and area.get("squares"):
                    out.append({"spell": e.get("spell", ""),
                                "cells": [list(x) for x in area["squares"]],
                                # Who the engine ruled was in it (`areas.caught`, the
                                # cast's own list); `_state` drops whoever is unseen.
                                "caught": list(e.get("caught") or [])})
        return out
    return []


def _start_state(scene) -> dict:
    """The start this campaign opened with (`Scene.start`, Lane C), or {} before one."""
    start = dict(getattr(scene, "start", None) or {})
    if not start:
        return {}
    return {"id": start.get("id", ""), "kind": start.get("kind", ""),
            "hand_off": start.get("hand_off", {})}


# The conversation panel's budget (§2.10): the people strip and the entries sent with
# every state. Anything older is a `GET /api/conversation` away.
_CONVO_PEOPLE = 30
_CONVO_RECENT = 80


def _involves(entry: dict, ref: str) -> bool:
    """Whether an Entry is in `ref`'s log (design F §4.2): they said it, it was said to
    them, or the player said it while they were in the conversation."""
    return (entry.get("who") == ref or entry.get("to") == ref
            or (entry.get("who") == "you" and ref in (entry.get("among") or [])))


def _conversation_state(c) -> dict:
    """`scene.conversation` from `Scene.conversation_log` (F writes it from Phase 2).

    People are everyone the log names — so the strip is empty until F writes the log,
    whoever is talking — ordered talking, then present, then by their latest entry,
    newest first; `recent` is the last entries involving anybody present or talking."""
    scene = c.scene
    log = [e for e in (getattr(scene, "conversation_log", None) or []) if isinstance(e, dict)]
    seq = int(getattr(scene, "conversation_seq", 0) or 0)
    if not log:
        return {"people": [], "recent": [], "seq": seq}
    try:
        talking = {a.ref for a in c.engine().talking_to()}
    except Exception:      # noqa: BLE001
        talking = set()
    at = str(getattr(scene, "at", "") or "")

    def present(ref: str) -> bool:
        a = scene.actors.get(ref)
        if a is None or a.is_pc or a.has_state("state.hidden"):
            return False
        return not getattr(a, "at", "") or a.at == at

    refs: list[str] = []
    for e in log:
        for r in [e.get("who"), e.get("to")] + list(e.get("among") or []):
            if r and r != "you" and r not in refs:
                refs.append(str(r))
    people = []
    for ref in refs:
        mine = [e for e in log if _involves(e, ref)]
        spoken = [e for e in log if e.get("who") == ref]
        actor = scene.actors.get(ref)
        name = (actor.name if actor is not None
                else next((str(e.get("name") or "") for e in reversed(spoken)), ref))
        people.append({"ref": ref, "name": name, "present": present(ref),
                       "talking": ref in talking, "lines": len(spoken),
                       "last": max((int(e.get("n", 0) or 0) for e in mine), default=0)})
    people.sort(key=lambda p: (not p["talking"], not p["present"], -p["last"]))
    near = {p["ref"] for p in people if p["talking"] or p["present"]}
    recent = [e for e in log if any(_involves(e, r) for r in near)][-_CONVO_RECENT:]
    return {"people": people[:_CONVO_PEOPLE], "recent": recent, "seq": seq}


def _confided_state(c) -> list[dict]:
    """[{"name", "told": [{"label", "text"}], "hinted": bool}] for every person who has
    confided anything, in the order they first did — whether or not they still travel
    with the player: what you were told stays told. The text is their life row's own
    words; nothing here was written by a model. Refs never reach the page."""
    from rules import confiding

    scene = c.scene
    out = []
    for rec in (getattr(scene, "population", None) or {}).values():
        if not isinstance(rec, dict) or not rec.get("confided"):
            continue
        told = [{"label": confiding.LABEL[t], "text": x} for t, x in confiding.told(rec)]
        hinted = any(confiding.stage(rec, t) == confiding.HINTED for t in confiding.TOPICS)
        if not told and not hinted:
            continue
        actor = scene.actors.get(str(rec.get("ref") or ""))
        name = str(getattr(actor, "name", "") or rec.get("phrase") or "").strip()
        if not name:
            continue
        first = min(int(v.get("beat") or 0) for v in rec["confided"].values()
                    if isinstance(v, dict))
        out.append((first, {"name": name, "told": told, "hinted": hinted}))
    return [d for _, d in sorted(out, key=lambda p: p[0])]


def _after_the_beat(c, agent, stage: str, door: str, **fields) -> None:
    """One stage of the after-the-beat steps (play/aftermath, §2.3) over this beat, its
    rows into the turn log — only when there are any, so a turn with no step to run
    writes exactly what it wrote before the registry existed."""
    from .aftermath import context, run as steps

    rows = steps(stage, context(stage, door, c, engine=agent.engine,
                                reading=getattr(agent, "reading", None), **fields))
    if rows:
        c.turn_log.extend(rows)


def _attached_this_turn(c) -> tuple:
    """The attachments on the player's line this turn answers — the last player beat —
    or (). Read off the beat, so a turn resumed by a die roll still carries them."""
    beat = next((b for b in reversed(c.transcript) if b.get("who") == "player"), None)
    return tuple(dict(a) for a in ((beat or {}).get("attachments") or ()))


def _refusal(refusal: dict, status: int = 422):
    """A refusal on the wire (fix-interfaces §2.6, Q4 (a)): HTTP 422 with the player's
    sentence as `error`, beside `{"text", "code", "fix"}`. No beat, no clock, no NPC turn —
    the caller pops the player's line the way the 502 path does. Unused until Lanes A
    and E refuse through it; one shape for both, so the client reads one."""
    text = str((refusal or {}).get("text") or "")
    return JsonResponse({"error": text,
                         "refusal": {"text": text,
                                     "code": str((refusal or {}).get("code") or ""),
                                     "fix": (refusal or {}).get("fix")}},
                        status=status)


@require_POST
def talk_act(request):
    """The conversation's own button: take your leave, or refuse somebody.

    Engine-only, on purpose — no model call, no roll. Everweave's Dialogue Mode is the
    measured warning: exits that needed the model to notice them ended scenes too early
    or not at all. The tell the engine writes goes straight to the page as the GM's
    line, and the next spoken turn's narrator sees it in the outcomes as usual.
    """
    body = read_body(request)
    c = campaign_mod.current()
    scene = c.scene
    pc = scene.pc()
    refusal = _cannot_act(pc, "act")
    if refusal:
        return refusal
    if scene.awaiting:
        return JsonResponse({"error": "There is a roll waiting on you."}, status=409)
    params = {"do": "ignore" if str(body.get("do", "")).lower() == "ignore" else "leave"}
    if body.get("who"):
        params["who"] = str(body.get("who"))
    engine = c.engine()
    undo = scene.snapshot()
    try:
        resolution = engine.run(engine.validate(
            [{"op": "leave_talk", "actor": pc.ref, "because": "the talk panel",
              "params": params}]))
    except (IntentError, ValueError, KeyError) as exc:
        scene.restore(undo)
        return JsonResponse({"error": str(exc)}, status=400)
    tell = _page_tells(c, resolution.outcomes)
    if tell:
        c.transcript.append({"who": "gm", "text": tell})
    c.save()
    return JsonResponse(_state(c))


@require_POST
def cast_act(request):
    """A spell cast from the Spells tab, fight or no fight.

    Reported 2026-09-24: *"I have no way of casting spells outside of combat."* The
    `cast` op never needed a fight — it spends the slot, sets the DC, runs the spell's
    effects — but the only button that offered one was the combat bar, hidden outside an
    encounter. This is the same declared intent by another door: the spell by id, the
    target by ref ("self" for the caster, nothing for a spell with no target), through
    `validate` and `run` and then the narrator, exactly as the combat panel does. In a
    fight it is refused off-turn, as the combat panel would be.
    """
    body = read_body(request)
    c = campaign_mod.current()
    scene = c.scene
    pc = scene.pc()
    refusal = _cannot_act(pc, "cast")
    if refusal:
        return refusal
    if scene.awaiting:
        return JsonResponse({"error": "There is a roll waiting on you."}, status=409)
    off = _wait_your_turn(scene, pc)
    if off:
        return off
    spell = str(body.get("spell") or "").strip()
    if not spell:
        return JsonResponse({"error": "Which spell?"}, status=400)
    at = str(body.get("at") or "").strip()
    params = {"spell": spell}
    if at == "self":
        params["at"] = pc.ref
    elif at:
        params["at"] = at
    # Where it is pointed when that is not a person (item 21.2): the same grammar, the
    # same check at the door, as a spell attached to a spoken turn.
    aim = body.get("aim")
    if aim not in (None, ""):
        if not isinstance(aim, str) or not _AIM.match(aim):
            return JsonResponse({"error": _aim_help(aim)}, status=400)
        params["aim"] = aim
    # The cast-time choices (lane C): words and feat ids the engine checks at the door.
    for key in ("creature", "energy", "metamagic"):
        if body.get(key) not in (None, "", []):
            params[key] = body[key]
    label = str(body.get("label") or f"I cast {spell}").strip()
    engine = c.engine()
    agent = GMAgent(c.world, engine)
    _arm_cards(agent, c)
    c.transcript.append({"who": "player", "text": label})
    undo = scene.snapshot()
    try:
        resolution = engine.run(engine.validate(
            [{"op": "cast", "actor": pc.ref, "because": "the spells tab",
              # The player's own dice, as at the panel (owner, 2026-10-01).
              "visibility": "player", "params": params}]))
    except (IntentError, ValueError, KeyError) as exc:
        scene.restore(undo)
        c.transcript.pop()
        # A refusal the player can fix is the one shape both doors answer in (§2.6):
        # 422, the sentence, and the fix a button can offer.
        if getattr(exc, "fixable_by", "") == "player":
            return _refusal({"text": getattr(exc, "for_a_person", "") or str(exc),
                             "code": exc.code, "fix": exc.fix})
        return JsonResponse({"error": getattr(exc, "for_a_person", "") or str(exc)},
                            status=400)
    # A button's label is not the player's words: "" for the after-the-beat steps.
    return _finish(c, agent, resolution, "", label, plan=None, hand_over=True,
                   player_text="")


def _keeps(actor) -> str:
    from rules import keepers

    wid = str(getattr(actor, "world_entity_id", "") or "")
    return (keepers.counter_of(wid) or "here") if keepers.is_keeper(wid) else ""


def _grid_state(scene) -> dict | None:
    """The map, plus where the PC could actually go — or None when there is no map.

    `reachable` is computed here rather than in the browser because it is the rules'
    answer, not a drawing hint: it already knows about difficult terrain, corners, the
    mover's size and everybody standing in the way. Recomputing it in JavaScript would
    mean two implementations of the diagonal rule, and the one on screen would be the one
    the player believes.
    """
    if scene.grid is None:
        return None
    from rules import fixtures as fixtures_mod

    g = scene.grid
    out = {
        "width": g.width, "height": g.height,
        "difficult": sorted(g.difficult), "blocked": sorted(g.blocked),
        "obscuring": sorted(g.obscuring),
        # The vertical, which the page could not see at all until now: stages 4 and 5b
        # gave rooms raised ground, roofs and rails, and every one of them stopped at
        # this function. A gallery was drawn on the server, saved, measured and fought
        # over, and the map showed a flat floor.
        #
        # Sent in the same shape as the terrain sets — sorted lists of small integer
        # tuples — because that shape is renderer-agnostic on purpose. A three-
        # dimensional view reads exactly this; it is the flat map that is the special
        # case, not the other way round.
        "floor": [[c, r, v] for (c, r), v in sorted(g.floor.items())],
        "parapet": [[c, r, v] for (c, r), v in sorted(g.parapet.items())],
        "ceiling": g.ceiling,
        # Every level anything is actually on, so the view can offer exactly those and
        # not a spinner from zero to the sky. Ground is always in it: a room with a
        # gallery still has a floor.
        "levels": sorted({0} | set(g.floor.values())
                         | {p[2] for p in scene.positions.values() if len(p) > 2}),
        "reachable": [],
        # The named fixtures (rules/fixtures.py): the bar, the barrels, the stair. Only
        # what the player could see — none wholly inside fog — and the terrain sets above
        # stay exactly as they were, so nothing that reads them has to change.
        "fixtures": fixtures_mod.seen(g),
    }
    # WHERE this ground is. The tray said "The ground" and nothing else, so a player
    # looking at a correct map of one place while the prose described another had no way
    # to tell which of the two was lying — reported 2026-09-21 as "i am at a gate with
    # wagons passing through ... this map is completely wrong", where the engine held the
    # party at the well and drew the well faithfully. The shape's own `about` line already
    # says what the place is made of; it had simply never been shown to anybody.
    out["place"], out["about"] = _where_the_ground_is(scene)
    pc = scene.pc()
    if pc is not None and pc.ref in scene.positions and pc.can_act():
        from rules import water as water_mod

        taken = scene.occupied(ignore=pc.ref, seen_by=pc.ref)
        swims = ("speed" if water_mod.swim_speed(pc) > 0
                 else "over" if scene.afloat(pc.ref) else "")
        routes = g.reachable(scene.positions[pc.ref], pc.speed_feet, size=pc.size,
                             occupied=taken, swims=swims)
        if not swims and g.water:
            # Over the side: a square of the sea is somewhere to go, at the price the move
            # op charges going there (`Engine._swims`), and never a way round the deck.
            over = g.reachable(scene.positions[pc.ref], pc.speed_feet, size=pc.size,
                               occupied=taken, swims="over")
            routes.update({p: c for p, c in over.items() if tuple(p[:2]) in g.water})
        # The level each destination stands at, carried alongside the cost, because a
        # square is only half of where somebody would end up — walking onto a dais is
        # walking up onto it, and the map has to be able to say which squares those are.
        out["reachable"] = [[c, r, cost, g.ground((c, r))]
                            for (c, r), cost in sorted(routes.items())]
        out["speed"] = pc.speed_feet
    out["light"] = _light_state(scene, pc)
    return out


def _light_state(scene, pc) -> dict:
    """The light as the PC sees it: one level for the board (`Scene.light_at` with no
    square) and every square a light changes. The board draws night from this and never
    from the hour, so a tavern at midnight stays lit (its lamps, `ambient_light`) and a
    torch carried into a dim market lights its own 20 ft, as the miss chance reads it."""
    level = scene.light_at(None, viewer=pc)
    lit = []
    if scene.lights() and scene.grid is not None:
        for x in range(scene.grid.width):
            for y in range(scene.grid.height):
                here = scene.light_at((x, y), viewer=pc)
                if here != level:
                    lit.append([x, y, here])
    return {"level": level, "lit": lit}


_SIGHT: dict = {}


def _unseen_from(g, here) -> list:
    """Every square `Grid.line_of_sight` says the PC at `here` cannot see, as [[x, y]].

    Remembered per standing place and terrain: 400 squares were 209 ms on a 20x20 board,
    and between two states of one fight only the PC's square usually changes. The key is
    everything `line_of_sight` reads (`opaque`: blocked, low, obscuring; the ground, which
    names each square's level), so a smoke cloud or a fallen wall asks again."""
    key = (tuple(here), g.width, g.height, frozenset(g.blocked), frozenset(g.low),
           frozenset(g.obscuring), frozenset(g.floor.items()))
    if key not in _SIGHT:
        if len(_SIGHT) > 32:
            _SIGHT.clear()

        def cell(x, y):
            v = g.ground((x, y))
            return (x, y, v) if v else (x, y)

        _SIGHT[key] = [[x, y] for y in range(g.height) for x in range(g.width)
                       if not g.line_of_sight(here, cell(x, y))]
    return [list(p) for p in _SIGHT[key]]


def _tactics(c, shown: dict, reachable: list) -> dict:
    """What the board's readout and marks need in a fight, each the rules' own answer for
    the PC (the polish mock's variant D, chosen 2026-11-13; docs/mock/polish/README.md on
    mock/polish names the same functions), or {} outside one:

      threat    {"x,y": [refs]}  squares each foe threatens (`reactions.threatened_by`)
      provokes  {"x,y": [refs]}  reachable squares whose move would provoke, and from whom
                                 (`reactions.provoked_by_move`, the move op's own call)
      unseen    [[x, y]]         squares the PC has no line of sight to (`Grid.line_of_sight`)
      cover     {ref: kind}      "cover", "soft" or "total" (`position.cover_of`), no number
      attack    {ref: [...]}     the PC's own bonus per weapon, itemised (`Engine.attack_preview`,
                                 the swing loop's sum) and whether it reaches; NEVER the AC
      hunches   [{"within_ft", "count", "squares"}]  creatures the PC has a hunch of: how
                                 many, and the squares within that range of the PC, nothing more

    Only creatures in `shown` (`awareness.player_locates`) appear anywhere in it: a ref, a
    threatened square or a provoker would each say where a hidden foe stands."""
    from rules import position as position_mod
    from rules import reactions

    scene = c.scene
    pc = scene.pc()
    if pc is None or not scene.in_encounter or not scene.has_grid \
            or pc.ref not in scene.positions:
        return {}
    g = scene.grid
    here = tuple(scene.positions[pc.ref])
    foes = sorted(r for refs in (scene.sides or {}).values() if pc.ref not in refs
                  for r in refs if r in shown and r in scene.positions
                  and not shown[r].is_down)
    threat: dict[str, list] = {}
    for r in foes:
        for sq in sorted(reactions.threatened_by(scene, r)):
            threat.setdefault(f"{sq[0]},{sq[1]}", []).append(r)
    provokes, asked = {}, {}
    left = set(grid.footprint(here, pc.size))
    for x, y, _cost, lvl in reachable:
        end = (x, y, lvl) if lvl else (x, y)
        # shortcut: `provoked_by_move` reads the end square only through the 5-ft step and
        # the squares the mover vacates, so one call per distinct pair answers all of them
        # (112 calls were 111 ms on a 20x20 board); upgrade if it starts reading the route.
        same = (grid.distance(here, end) <= grid.SQUARE_FT,
                frozenset(left - set(grid.footprint(end, pc.size))))
        if same not in asked:
            asked[same] = sorted({r for r, _ in reactions.provoked_by_move(
                scene, pc.ref, here, end) if r in shown})
        if asked[same]:
            provokes[f"{x},{y}"] = asked[same]
    unseen = _unseen_from(g, here)
    weapons = _attack_slots(pc, declare=False)["weapons"]
    # The engine lends itself to the scene (`Scene._engine`, `_dice`); a preview must not
    # leave a fresh one behind in place of whatever the turn was using.
    lent = (scene._dice, scene._engine)
    try:
        engine = c.engine()
        attack = {}
        for r in foes:
            foe = shown[r]
            rows = []
            for key in weapons:
                every, situational = engine.attack_preview(pc, foe, key)
                rows.append({
                    "weapon": key, "name": pc.weapon(key).get("name", key),
                    "bonus": sum(m.value for m in every),
                    "terms": [[m.source, m.value] for m in every if m.value],
                    "situational": [[m.source, m.value] for m in situational if m.value],
                    "in_reach": position_mod.out_of_reach(scene, pc, foe, key) is None})
            attack[r] = rows
    finally:
        scene._dice, scene._engine = lent
    cover = {r: kind for r in foes if (kind := position_mod.cover_of(scene, pc, shown[r]))}
    # A hunch is a range from the PC and a count, never a ref or a square of the foe's:
    # all `awareness.has_hunch` tells the player. The squares are the range's own (measured
    # by `grid.distance_between`, the rule's), so the board draws its edge without a
    # second copy of the diagonal rule in JavaScript.
    sensed = sum(1 for r, a in scene.actors.items()
                 if r not in shown and awareness.has_hunch(pc, a))
    ft = awareness.NOTICE_RANGE_FT
    hunches = [{"within_ft": ft, "count": sensed,
                "squares": [[x, y] for y in range(g.height) for x in range(g.width)
                            if grid.distance_between(here, pc.size, (x, y), "medium") <= ft]}
               ] if sensed else []
    return {"threat": threat, "provokes": provokes, "unseen": unseen, "cover": cover,
            "attack": attack, "hunches": hunches}


def _attack_slots(pc, declare: bool = True) -> dict:
    """The shape of this character's full attack, and whether abilities may stand in.

    `declare`: measure the combat bar's Declare section (`_attack_options`), which only
    a fight shows — about 0.1 s of sheet arithmetic a render that nothing out of one reads.

    Replacement is Blood Bond's clause — "Abilities can replace each attack action
    within a standard action or a full-round action" — so it is keyed off the class
    having paths, the same fact the ability buttons key off.
    """
    if pc is None:
        return {"sequence": [], "weapon": "", "replaceable": False}
    from rules.tables import iterative_attacks

    # Every weapon a swing may declare. The armament is not a separate entry any
    # more: `Actor.weapon` makes it ride every unarmed strike while it is formed, so
    # "unarmed" already means the armament strike when the toggle is on. The extra
    # slot only exists so somebody holding a sword can still choose their fists.
    weapons = [pc.equipped or "unarmed"]
    if pc.has_condition("blood armament") and (pc.equipped or "unarmed") != "unarmed":
        weapons.append("unarmed")
    return {
        "sequence": iterative_attacks(pc.bab),
        "weapon": (pc.equipped or "unarmed"),
        "weapons": weapons,
        "replaceable": bool(getattr(pc, "paths", None)),
        # The manoeuvres a full attack's swing may be instead (feat loop b1): disarm,
        # sunder and trip in any swing (CRB "in place of a melee attack"), a Quick
        # <manoeuvre> feat's in the first (`Engine._maneuver_slot_refusal`, the rule).
        "slot_maneuvers": _slot_maneuvers(pc),
        # The flasks a Throw on the combat panel may name (`_flasks`): the owner ruled
        # alchemy's products work "also as thrown flasks", and the panel where attacks
        # are picked offered none (the bench-shell lane, 2026-10-07).
        "flasks": _flasks(pc),
        # Where a melee strike with what is in hand reaches each foe from (`_reach_from`),
        # so the plan can warn before a move and a strike are committed together.
        "reach": _reach_from(pc),
        # The attack options this character may declare (lane D, 2026-11-22): each feat's
        # or the flurry's, offered only while `Actor.can_choose` says yes, so the bar
        # offers what the player can do and nothing the engine would refuse.
        **(_attack_options(pc) if declare
           else {"options": [], "off_hands": [], "plans": {}}),
    }


# What each declared option is on the combat bar's Declare section: `swing` rides every
# blow (a toggle), `full` changes what a full attack is made of (a toggle the Full attack
# menu reads), `strike` is its own one-blow attack action, `act` is a whole action of its
# own (total defense, a feint) and `move` rides the move (a tumble). The words are the
# book's benefit, short; every number is measured off the engine (`_option_numbers`).
# Which options exist is the engine's (ATTACK_CHOICES, `Actor.can_choose`); this is only
# how each is shown, and tests/test_combat_bar_declared.py holds it to ATTACK_CHOICES.
_OPTION_SHAPES = {
    "power_attack": ("swing", "Power Attack", "Less to hit, more damage, in melee."),
    "deadly_aim": ("swing", "Deadly Aim", "Less to hit, more damage, with ranged weapons."),
    "piranha_strike": ("swing", "Piranha Strike",
                       "Less to hit, more damage, with a light weapon."),
    "combat_expertise": ("swing", "Combat Expertise",
                         "Less to hit in melee, harder to hit until your next turn."),
    "fighting_defensively": ("swing", "Fight defensively",
                             "Every attack this round less sure, harder to hit until your "
                             "next turn."),
    "rapid_shot": ("full", "Rapid Shot",
                   "A full attack: one more shot at your best bonus, all a little less sure."),
    "flurry": ("full", "Flurry of blows",
               "A full attack of extra blows with unarmed strikes or monk weapons."),
    "vital_strike": ("strike", "Vital Strike",
                     "One blow that rolls the weapon's dice again. The attack action."),
    "cleave": ("strike", "Cleave",
               "One blow, and on a hit another at a foe beside them. Guard down until "
               "your next turn."),
    "bloody_assault": ("swing", "Bloody Assault",
                       "Less sure in melee until your next turn; every hit leaves a bleed."),
    "dazing_assault": ("swing", "Dazing Assault",
                       "Less sure in melee until your next turn; a hit dazes unless they "
                       "resist."),
    "stunning_assault": ("swing", "Stunning Assault",
                         "Less sure in melee until your next turn; a hit stuns unless they "
                         "resist."),
    "scorpion_style": ("strike", "Scorpion Style",
                       "One unarmed strike; a hit cuts their speed to 5 feet unless they "
                       "resist."),
    "second_chance": ("full", "Second Chance",
                      "A full attack: if the first blow misses, roll it again and make no "
                      "other attack."),
    # Feat loop b2: the action-shaped options, each its own blow but Lunge, which rides
    # the swing. The engine composes the walk (`Engine._charge_before`, `_whirlwind_before`).
    "charge": ("strike", "Charge",
               "Up to double your speed straight at them, then one blow; your guard open "
               "until your next turn."),
    "spring_attack": ("strike", "Spring Attack",
                      "Move in, strike once, move on: the one you strike gets no attack of "
                      "opportunity."),
    "lunge": ("swing", "Lunge", "5 ft more reach this turn; your guard open until your "
                                "next turn."),
    "whirlwind_attack": ("strike", "Whirlwind Attack",
                         "The whole round: one blow at every foe in reach."),
    "risky_striker": ("swing", "Risky Striker",
                      "Less guarded until your next turn; more damage in melee against "
                      "foes two sizes larger."),
    "shield_of_swings": ("full", "Shield of Swings",
                         "A full attack with a two-handed weapon at half damage, behind a "
                         "+4 shield of swings until your next turn."),
    "pinpoint_targeting": ("strike", "Pinpoint Targeting",
                           "One shot that ignores the target's armour, natural armour and "
                           "shield. Not if you move this round."),
    "footslasher": ("strike", "Footslasher",
                    "One blow at a larger foe's feet: less to hit, and a hit halves its "
                    "speed."),
    "sliding_axe_throw": ("swing", "Sliding Axe Throw",
                          "A thrown axe along the ground: less to hit, a hit trips."),
    # Feat loop b3.
    "furious_finish": ("strike", "Furious Finish",
                       "With Vital Strike while raging: the dice at their maximum, and the "
                       "rage ends in fatigue."),
    "pushing_assault": ("swing", "Pushing Assault",
                        "With Power Attack two-handed: a hit pushes them 5 feet (10 on a "
                        "critical) instead of the extra damage."),
    "dragonslayer": ("swing", "Dragonslayer",
                     "A critical on a breathing foe trades its extra damage for a "
                     "silenced breath."),
    "wingclipper": ("swing", "Wingclipper",
                    "A critical on a winged flier trades its extra damage for grounding "
                    "it."),
    # Feat loop b4-combat (rules/strike_feats.py).
    "death_or_glory": ("strike", "Death or Glory",
                       "The whole round: one blow at a Large or larger foe, sharper and "
                       "harder; it may answer in kind."),
    "punch_through": ("strike", "Punch Through",
                      "The whole round: one blow; a hit opens its damage reduction to "
                      "allies who fight the same way."),
    "deadly_finish": ("swing", "Deadly Finish",
                      "A blow that leaves them below 0 makes them save or die."),
    "reckless_aim": ("swing", "Reckless Aim",
                     "At a foe in melee: surer shot, −1 AC; a natural 1 hits whoever "
                     "fights them."),
    "butterfly_sting": ("swing", "Butterfly's Sting",
                        "A critical given away: the next ally's melee hit on them is the "
                        "critical."),
    "two_handed_throw": ("swing", "Two-Handed Throw",
                         "A weapon thrown with both hands: half again your Strength on "
                         "damage."),
    "hamatulatsu": ("swing", "Hamatulatsu",
                    "The fist pierces; a piercing critical sickens, or staggers the "
                    "sickened."),
    "cockatrice_strike": ("strike", "Cockatrice Strike",
                          "The whole round: one strike at a foe off guard; a critical "
                          "turns it to stone unless it resists."),
    # Feat loop b4-maneuver.
    "feinting_flurry": ("full", "Feinting Flurry",
                        "With a flurry: a feint in place of the first blow."),
    "gory_finish": ("strike", "Gory Finish",
                    "One blow with your Weapon Focus weapon; if it fells the foe, a swift "
                    "Intimidate shakes every foe within 30 feet who saw it."),
    "tripping_twirl": ("strike", "Tripping Twirl",
                       "The whole round, quarterstaff in both hands: a trip at every foe "
                       "beside you."),
    # Feat loop b5-maneuver.
    "furys_snare": ("strike", "Fury's Snare",
                    "A whip trip that lands lets the whip go to bind the fallen foe: "
                    "entangled until they break or slip it."),
    # Feat loop b5-core: Ready (CRB, Combat), one option per trigger the engine answers
    # (rules/readied.py TRIGGERS) and the counterspell; `act` shape, no target.
    "ready_reach": ("act", "Ready: strike when they close",
                    "Your standard action held: strike the first foe who comes within "
                    "reach, before they act."),
    "ready_attacked": ("act", "Ready: strike when attacked",
                       "Your standard action held: strike the first foe who attacks you, "
                       "before their blow lands."),
    "ready_charge": ("act", "Ready: set against a charge",
                     "Your standard action held: strike a foe who charges you; a brace "
                     "weapon deals double."),
    "ready_cast": ("act", "Ready: strike a caster",
                   "Your standard action held: strike a foe who begins a spell, so they "
                   "must hold it together."),
    "ready_patient": ("act", "Ready: Patient Strike",
                      "The whole round held: strike the first foe who comes within reach, "
                      "+2 to hit."),
    "ready_counterspell": ("act", "Ready: counterspell",
                           "Your standard action held: name a foe's spell as it is cast and "
                           "answer it with the same spell or dispel magic."),
    # Feat loop b6-rules: Rhino Charge's readied charge (rules/readied.py READY_CHARGE).
    "ready_charge_attacked": ("act", "Ready: charge an attacker",
                              "Your standard action held: charge, up to your speed, the "
                              "first foe who attacks you."),
    "ready_charge_cast": ("act", "Ready: charge a caster",
                          "Your standard action held: charge, up to your speed, a foe who "
                          "begins a spell."),
    # Feat loop b6-rules: Stalwart (rules/stalwart.py), beside Fight defensively or Combat
    # Expertise; and Total defense with the trade.
    # Feat loop b7-moves: Tiger Pounce, beside Power Attack in Tiger Style.
    "tiger_pounce": ("swing", "Tiger Pounce",
                     "With Power Attack in Tiger Style: the penalty comes off your AC until "
                     "your next turn, not off the blow."),
    "stalwart": ("swing", "Stalwart",
                 "With Fight defensively or Combat Expertise: the dodge bonus becomes DR/— "
                 "until your next turn."),
    # Feat loop b7-small.
    "two_weapon_feint": ("full", "Two-Weapon Feint",
                         "With two weapons: a feint in place of the first main-hand blow."),
    "impact_bull_rush": ("swing", "Impact push",
                         "A ranged critical that beats the foe's guard drives it back "
                         "instead of knocking it down."),
    "total_defense_stalwart": ("act", "Total defense (Stalwart)",
                               "Guard with the dodge bonus traded for DR/— until your next "
                               "turn: no attacks, and no attacks of opportunity."),
    "total_defense": ("act", "Total defense",
                      "Your standard action spent guarding: no attacks, and no attacks of "
                      "opportunity."),
    "feint": ("act", "Feint", "Bluff against the target's guard: they lose their "
                              "Dexterity against your next melee blow."),
    # Feat loop b6-rules: Antagonize (rules/antagonize.py), by either skill.
    "antagonize_diplomacy": ("act", "Antagonize (fluster)",
                             "Diplomacy against 10 + the target's Hit Dice + Wisdom: a "
                             "minute of -2 on its attacks at anyone but you."),
    "antagonize_intimidate": ("act", "Antagonize (enrage)",
                              "Intimidate against 10 + the target's Hit Dice + Wisdom: it "
                              "turns on you next turn."),
    "disengaging_feint": ("act", "Disengaging Feint",
                          "Bluff against the target's guard: win, and you may move away "
                          "without their swing."),
    "tumble": ("move", "Tumble", "Acrobatics against each foe's CMD, so the move past "
                                 "them provokes nothing."),
    # Feat loop b2: the hold kept another way (CRB p.200, Pin; UC Chokehold; Dragon
    # Empires Sleeper Hold) — each the maintaining check of a grapple the player holds.
    "pin": ("act", "Pin", "Keep the hold and pin them instead of hurting them; you lose "
                          "your Dexterity to AC while you do."),
    "chokehold": ("act", "Chokehold", "A pin at −5 that stops their breath and their "
                                      "spoken spells."),
    "sleeper_hold": ("act", "Sleeper Hold", "Keep the hold and choke them toward sleep; "
                                            "−2 AC while you do."),
}


# Options whose whole effect is on the defender's side of the roll (Pinpoint Targeting's
# armour ignored), so the sheet has no number of its own to show for them.
_SAID_IN_WORDS = frozenset({"pinpoint_targeting", "furious_finish", "pushing_assault",
                            "dragonslayer", "wingclipper",
                            # Feat loop b4-combat:
                            "punch_through", "deadly_finish", "butterfly_sting",
                            "hamatulatsu", "cockatrice_strike",
                            # Feat loop b6-rules: its number is the DR, not the sheet's.
                            "stalwart"})


def _signed(n: int) -> str:
    return f"+{n}" if n >= 0 else f"−{-n}"


def _option_numbers(atk=0, dmg=0, ac=0, dice=0, swings=0) -> str:
    """"−2 to hit, +4 damage": what an option does, from the engine's own numbers."""
    bits = []
    if swings:
        bits.append(f"{_signed(swings)} {'attack' if abs(swings) == 1 else 'attacks'}")
    if atk:
        bits.append(f"{_signed(atk)} to hit" + (" on every attack" if swings else ""))
    if dmg:
        bits.append(f"{_signed(dmg)} damage")
    if dice:
        bits.append(f"weapon dice ×{dice + 1}")
    if ac:
        bits.append(f"{_signed(ac)} AC until your next turn")
    return ", ".join(bits)


def _slot_maneuvers(pc) -> list[list[str]]:
    """Per swing of the full attack, the manoeuvres that may stand in it — asked of the
    engine's own refusal, so the bar offers nothing the engine would refuse."""
    from rules.engine import Engine
    from rules.intents import Intent
    from rules.tables import MANEUVERS, iterative_attacks

    out = []
    for i in range(len(iterative_attacks(pc.bab))):
        out.append([k for k in sorted(MANEUVERS) if not Engine._maneuver_slot_refusal(
            Intent(op="attack", actor=pc.ref, params={"manoeuvre": k, "iteration": i}),
            pc)])
    return out


def _attack_options(pc) -> dict:
    """The combat bar's Declare section, and what a full attack is made of under each.

    `options`: [{id, name, text, shape, says, why, refuse, bonus, excludes, ...}] — every
    attack option the character holds (ATTACK_CHOICES through `Actor.can_choose`; one held
    with its prerequisites unmet comes with `why`), then the book's own actions any
    fighter may declare (total defense, a feint, a tumble). `says` is what it does in the
    engine's numbers, measured as the difference it makes to the sheet: Power Attack's
    "−2 to hit, +4 damage" at BAB 4 with a one-handed blade, Combat Expertise's AC with
    the stance laid on a copy (`Engine._lay_attack_stances`), total defense's off the
    effect the op lays (`Engine.total_defense_effect`). `refuse`: the engine's refusal
    (`Engine._attack_choice_refusal`) for a single blow and a full attack, so the bar
    greys an option the planned action cannot carry. `bonus`: per weapon, what a `swing`
    option adds to each attack roll, so the full attack's slots show the number the dice
    popup will (lane D left the toggles out of the slots). `excludes`: the options the
    engine refuses beside this one (Piranha Strike and Power Attack).

    `off_hands`: what may swing in the off hand beside the weapon in hand
    (`Engine._off_hand_refusal`, the engine's own rule). `plans`: for a full attack with
    no option, with each `full` option, and with each off hand (`off:<key>`), the swings
    in order as {bonus, weapon, hand} — the bonus the swing's own total (`attack_modifiers`
    with the declared options), so the slot builder shows the number the roll will carry."""
    from rules import sheet as sheet_mod
    from rules.dice import stack
    from rules.engine import Engine

    held = (pc.equipped or "unarmed")
    try:
        chosen = [c for c in sheet_mod.ATTACK_CHOICES
                  if pc.can_choose(c) is None or pc.choice_feat(c) is not None]
    except Exception:  # noqa: BLE001 — a sheet the documents cannot read offers nothing
        chosen = []
    candidates = list(dict.fromkeys([*(pc.weapons or ()), "unarmed"]
                                    + (["shield"] if pc.shield_bash("shield") else [])))
    off_hands = [k for k in candidates if k != held
                 and not Engine._off_hand_refusal(pc, held, k)] \
        if not pc.has_state("state.held") else []

    def plan(choices=(), off="") -> list[dict]:
        out = []
        whole = pc.attack_plan(held, True, choices, off)
        first_off = len(pc.attack_plan(held, True, choices, naturals=False))             if off else len(whole)
        light = bool(off) and (off == "unarmed"
                               or bool((pc.shield_bash(off) or pc.weapon(off)).get("light")))
        for n, (key, it) in enumerate(whole):
            # The body's natural attacks at the end are secondary, no hand's (`natural_tail`).
            beside = pc.natural_beside(held, key)
            hand = "" if beside else ("off" if n >= first_off else "primary") if off else ""
            try:
                total = sum(m.value for m in pc.attack_modifiers(
                    key, it, choices=choices, hand=hand, off_light=light,
                    beside_weapons=beside))
            except Exception:  # noqa: BLE001 — the engine recomputes at the swing
                total = 0
            out.append({"bonus": total, "weapon": key, "hand": hand, "secondary": beside})
        return out

    plans = {"": plan()}
    for c in chosen:
        if _OPTION_SHAPES.get(c, ("",))[0] == "full" and pc.can_choose(c) is None:
            try:
                plans[c] = plan((c,))
            except Exception:  # noqa: BLE001 — a plan the sheet cannot lay is not offered
                pass
    for k in off_hands:
        plans[f"off:{k}"] = plan((), k)
    arms = sorted({p["weapon"] for rows in plans.values() for p in rows} | {held})

    def twin(choice=None, effect=None):
        """A copy of the sheet with the option's stance laid, so nothing the bar measures
        touches the character it measures."""
        t = sheet_mod.from_dict(sheet_mod.to_dict(pc), ref=pc.ref)
        if choice:
            Engine._lay_attack_stances(t, (choice,))
        if effect is not None:
            t.apply_effect(effect)
        return t

    plain: dict[str, int] = {}

    def to_hit(who, key, choices=()):
        if who is pc and not choices and key in plain:
            return plain[key]
        n = sum(m.value for m in who.attack_modifiers(key, 0, choices=choices))
        if who is pc and not choices:
            plain[key] = n
        return n

    def dmg(who, key, choices=()):
        return sum(m.value for m in stack(who.damage_modifiers(key, choices=choices)))

    base_ac = pc.ac()
    options = []
    for c in chosen:
        shape, name, text = _OPTION_SHAPES[c]
        why = pc.can_choose(c) or ""
        opt = {"id": c, "name": name, "text": text, "shape": shape, "says": "", "why": why,
               "refuse": {"strike": Engine._attack_choice_refusal(pc, held, {c: True}),
                          "full": Engine._attack_choice_refusal(
                              pc, held, {c: True, "full_attack": True})},
               "bonus": {}, "excludes": []}
        if not why:
            try:
                stanced = twin(c) if any(c == s[0] for s in Engine._ATTACK_STANCES) else pc
                swings = atk = 0
                if shape == "full" and c in plans:
                    swings = len(plans[c]) - len(plans[""])
                    atk = plans[c][0]["bonus"] - plans[""][0]["bonus"]
                else:
                    atk = to_hit(stanced, held, (c,)) - to_hit(pc, held)
                    opt["bonus"] = {k: to_hit(stanced, k, (c,)) - to_hit(pc, k) for k in arms}
                opt["says"] = _option_numbers(
                    atk=atk, dmg=dmg(stanced, held, (c,)) - dmg(pc, held),
                    ac=stanced.ac() - base_ac, swings=swings,
                    dice=pc.weapon_dice(held, (c,)) - pc.weapon_dice(held))
            except Exception:  # noqa: BLE001 — unmeasured is said as such, never guessed
                opt["says"] = ""
            # What these do is the walk or the count of blows, not a number on the sheet.
            extra = {"spring_attack": "no attack of opportunity from the one struck",
                     "whirlwind_attack": "one blow at each foe in reach",
                     "lunge": "+5 ft reach this turn",
                     "tripping_twirl": "a trip at each foe beside you"}.get(c)
            if extra:
                opt["says"] = ", ".join(x for x in (opt["says"], extra) if x)
            if not opt["says"] and c in _SAID_IN_WORDS:
                opt["says"] = text          # no number to measure: its effect is the AC
            if not opt["says"]:
                opt["why"] = f"{name} changes nothing with the {pc.weapon(held)['name']}."
        options.append(opt)
    # Two options the engine will not take together, where each alone is fine.
    for a in options:
        for b in options:
            if a is b or a["why"] or b["why"]:
                continue
            shapes = [s for s in ("strike", "full")
                      if not a["refuse"][s] and not b["refuse"][s]]
            if shapes and all(Engine._attack_choice_refusal(
                    pc, held, {a["id"]: True, b["id"]: True, "full_attack": s == "full"})
                    for s in shapes):
                a["excludes"].append(b["id"])

    def own(key, says, why="", **extra):
        shape, name, text = _OPTION_SHAPES[key]
        options.append({"id": key, "name": name, "text": text, "shape": shape,
                        "says": says, "why": why, "refuse": {"strike": "", "full": ""},
                        "bonus": {}, "excludes": [], **extra})

    def skill(name):
        try:
            return sum(m.value for m in stack(pc.skill_modifiers(name)))
        except Exception:  # noqa: BLE001
            return 0

    guard = Engine.total_defense_effect(pc)
    own("total_defense", _option_numbers(ac=twin(effect=guard).ac() - base_ac),
        action="standard", op={"op": "total_defense"})
    from rules import stalwart as stalwart_mod   # feat loop b6-rules

    if stalwart_mod.held(pc):
        n = int(guard.modifiers[0]["amount"])
        dr = min(10, 2 * n) if pc.has_state(stalwart_mod.IMPROVED) else min(5, n)
        own("total_defense_stalwart", f"DR {dr}/— in place of +{n} dodge AC",
            action="standard", op={"op": "total_defense", "params": {"stalwart": True}})
    feint = skilluses.row(skilluses.FEINT)
    own("feint", f"Bluff {_signed(skill('bluff'))} against the target's guard",
        action=skilluses._action_of(pc, feint),
        op={"op": "check", "params": {"skill": "bluff", "feint": True}})
    # The maintaining check's options: only while the character holds somebody (their
    # own grappled condition names them the grappler, `Engine._holds`'s question).
    holding = any(str((e.payload or {}).get("grappler") or "") == pc.ref
                  and pc.has_state("state.held") for e in pc.effects
                  if e.kind == "condition")
    not_holding = "" if holding else "Only while you hold someone in a grapple."
    hold_op = {"op": "attack", "params": {"manoeuvre": "grapple"}}
    own("pin", "pinned, your Dexterity lost to AC", why=not_holding,
        action="standard", op={**hold_op, "params": {**hold_op["params"], "pin": True}})
    for key, tag, says in (("chokehold", "grapple.chokehold", "−5 to keep the hold"),
                           ("sleeper_hold", "grapple.sleeper-hold", "−2 AC")):
        if pc.has_state(tag):
            own(key, says, why=not_holding, action="standard",
                op={**hold_op, "params": {**hold_op["params"], key: True}})
    if pc.has_state(skilluses.DISENGAGING_FEINT):
        own("disengaging_feint", f"Bluff {_signed(skill('bluff'))} against the target's guard",
            action="standard",
            op={"op": "check", "params": {"skill": "bluff", "feint": True, "disengage": True}})
    from rules import antagonize as antagonize_mod   # feat loop b6-rules

    if pc.has_state(antagonize_mod.TAG):
        for sk in ("diplomacy", "intimidate"):
            own(f"antagonize_{sk}", f"{sk.title()} {_signed(skill(sk))}", action="standard",
                op={"op": "check", "params": {"skill": sk, "antagonize": True}})
    # Feat loop b5-core: the readied actions (rules/readied.py), each greyed with the
    # engine's own refusal.
    from rules import readied as readied_mod

    for key, trigger, action, patient in (
            ("ready_reach", "enters_reach", "attack", False),
            ("ready_attacked", "attacks_me", "attack", False),
            ("ready_charge", "charges_me", "attack", False),
            ("ready_cast", "casts", "attack", False),
            ("ready_patient", "enters_reach", "attack", True),
            ("ready_counterspell", "casts", "counterspell", False),
            ("ready_charge_attacked", "attacks_me", "charge", False),
            ("ready_charge_cast", "casts", "charge", False)):
        why = readied_mod.refusal(pc, trigger, action, patient)
        if why and (patient or action in ("counterspell", "charge")):
            continue                       # offered only to those who may take it
        own(key, readied_mod.said(action, trigger), why=why,
            action="full-round" if patient else "standard",
            op={"op": "ready", "params": {"trigger": trigger, "action": action,
                                          **({"patient": True} if patient else {})}})
    own("tumble", f"Acrobatics {_signed(skill('acrobatics'))} against each foe's CMD",
        why=("Armour that slows you cannot tumble past foes."
             if skilluses._armour_slows(pc) else ""),
        op={"op": "check", "params": {"skill": "acrobatics", "tumble": True}})
    # The combat styles the character knows (rules/styles.py: the index's `style` tag),
    # each a swift action that stands them in its stance. What it changes is measured as
    # the others are, on a copy with the stance laid; the one they stand in says so.
    from rules import styles as styles_mod

    standing = styles_mod.current(pc)
    for feat in styles_mod.held(pc):
        why = ("You are in this style." if feat.id in standing
               else styles_mod.refusal(pc, feat.id, True))
        try:
            stanced = twin(effect=styles_mod.stance(feat))
            says = _option_numbers(atk=to_hit(stanced, held) - to_hit(pc, held),
                                   dmg=dmg(stanced, held) - dmg(pc, held),
                                   ac=stanced.ac() - base_ac)
        except Exception:  # noqa: BLE001 — unmeasured is said as such, never guessed
            says = ""
        options.append({"id": f"style:{feat.id}", "name": feat.name,
                        "text": feat.description or feat.benefit, "shape": "act",
                        "says": says.replace(" until your next turn", ""), "why": why,
                        "refuse": {"strike": "", "full": ""}, "bonus": {}, "excludes": [],
                        "action": "swift",
                        "op": {"op": "style", "params": {"style": feat.id}}})
    return {"options": options, "off_hands": off_hands, "plans": plans}


def _strike_out_of_reach(scene, pc, raw: list) -> str:
    """The sentence that refuses a panel turn whose melee blow cannot reach from the square
    its move ends on, or "" — measured by `position.out_of_reach_from`, the engine's rule.

    The order is the player's since 2026-11-06 (the owner: "so i can attack and then move
    after"), so a blow is measured from the square the player will be on WHEN it is struck:
    the end of the last move before it, or — for a blow ordered before the move — where
    they stand now. Out of reach there, the engine would close the distance itself (a move
    action) and then walk the declared move as a second one: a standard action and two
    moves. Refused the same way, with nothing done. A blow with no move anywhere in the
    list is left to the engine, which closes the distance when one move reaches."""
    from rules import position as position_mod

    here = scene.positions.get(pc.ref) if scene.has_grid else None
    walks = [i for i, r in enumerate(raw) if r.get("op") == "move"
             and isinstance((r.get("params") or {}).get("square"), (list, tuple))]
    square = None
    for i, r in enumerate(raw):
        if r.get("op") == "move":
            sq = (r.get("params") or {}).get("square")
            if isinstance(sq, (list, tuple)) and len(sq) >= 2:
                square = sq
            continue
        if r.get("op") != "attack":
            continue
        before_the_move = square is None
        if before_the_move and (here is None or not any(j > i for j in walks)):
            continue
        frm = here if before_the_move else square
        foe = scene.actors.get(str(r.get("target") or ""))
        if foe is None:
            continue
        p = r.get("params") or {}
        weapon = str(p.get("weapon") or pc.equipped or "unarmed")
        try:
            miss = position_mod.out_of_reach_from(scene, pc, foe, weapon, frm,
                                                  manoeuvre=str(p.get("manoeuvre") or ""))
        except Exception:  # noqa: BLE001 — what cannot be measured is left to the engine
            miss = None
        if miss is None:
            continue
        # The square as the board prints it (E6), not x,y (playtest 2026-11-20 #9).
        from rules.fixtures import square_name

        sq = square_name(frm)
        if before_the_move:
            why = (f"too close for a reach weapon, which strikes from {miss.reach} ft"
                   if miss.too_close else f"and you reach {miss.reach} ft")
            return (f"The strike comes before the move, so it is struck from where you "
                    f"stand (square {sq}), where {foe.name} is {miss.feet} ft away, "
                    f"{why}. Nothing was done: put the move first, or strike from where "
                    f"the blow lands and then move.")
        if miss.too_close:
            return (f"From square {sq} {foe.name} would be {miss.feet} ft away — too "
                    f"close for a reach weapon, which strikes from {miss.reach} ft. Nothing "
                    f"was done: pick another square, or strike without moving.")
        return (f"From square {sq} {foe.name} would be {miss.feet} ft away, and you "
                f"reach {miss.reach} ft — the blow could not land. Nothing was done: pick a "
                f"square beside them, or strike without moving.")
    return ""


def _strike_after_two_moves(scene, pc, raw: list) -> str:
    """The sentence that refuses a walk and a blow when the turn's move action is already
    spent, or "" (feat loop b5-core). The walk would be the second move action, paid with
    the standard (CRB, Action Types), and the blow behind it would be refused after the
    walk — the move spent and the blow lost, the shape `_strike_out_of_reach` exists to
    stop. A one-square walk that is the round's 5-foot step leaves the blow alone."""
    from rules import stepping

    if not scene.in_encounter or scene.move_spent.get(pc.ref) != scene.round:
        return ""
    here = scene.positions.get(pc.ref) if scene.has_grid else None
    walked = False
    for r in raw:
        p = r.get("params") or {}
        if r.get("op") == "move" and p.get("square") is not None and here is not None:
            to = tuple(p["square"])
            walked = walked or not stepping.is_step(scene, pc, here, to)
            here = to
        elif r.get("op") == "attack" and walked and not p.get("reaction"):
            return ("You have already moved this turn: another move takes your standard "
                    "action, so there is no blow after it. Move now and strike next turn, "
                    "or strike from where you stand.")
    return ""


def _move_after_full_round(scene, pc, raw: list) -> str:
    """The sentence that refuses a panel turn walking further than a 5-foot step AFTER a
    full-round action, or "".

    Core Rulebook, Full Attack: "the only movement you can take during a full attack is a
    5-foot step"; a coup de grâce (p.197) and putting out clinging fire are full-round
    actions too. The panel posted the move first until 2026-11-06, so this list never came
    from it; once the player orders the plan ("so i can attack and then move after"), a
    full attack followed by a walk would have run whole — the move op does not ask what
    the round has spent (rules/coup_de_grace.py records that as not built). Refused at the
    door, before anything is rolled, the way `_strike_out_of_reach` refuses.

    A full attack is read off the ops the panel posts for one: two or more blows, or a
    swing at a later iterative. A Blood Bond full attack whose every swing after the first
    is an ability reads as one blow and is not caught. The other order — a move, then a full
    attack — is left as the engine already rules it (a coup de grâce after a move is
    refused there, `_coup_round_spent`)."""
    from rules import grid as grid_mod

    here = scene.positions.get(pc.ref) if scene.has_grid else None
    if here is None:
        return ""
    here = (int(here[0]), int(here[1]))
    blows, whole = 0, ""
    for r in raw:
        op, p = r.get("op"), (r.get("params") or {})
        if op == "attack" and not p.get("reaction"):
            if p.get("coup_de_grace"):
                whole = whole or "coup"
                continue
            blows += 1
            try:
                later = int(p.get("iteration") or 0) >= 1
            except (TypeError, ValueError):
                later = False
            if blows >= 2 or later:
                whole = whole or "full attack"
        elif op == "extinguish":
            whole = whole or "flames"
        elif op == "move":
            sq = p.get("square")
            if not (isinstance(sq, (list, tuple)) and len(sq) >= 2):
                continue
            to = (int(sq[0]), int(sq[1]))
            feet = grid_mod.distance(here, to)
            if whole and feet > grid_mod.SQUARE_FT:
                what, fix = {
                    "full attack": ("A full attack", "make it a single Strike, or step "
                                                     "one square"),
                    "coup": ("A coup de grâce", "step one square, or leave the move for "
                                               "your next turn"),
                    "flames": ("Putting out the flames", "step one square, or leave the "
                                                         "move for your next turn"),
                }[whole]
                from rules.fixtures import square_name

                return (f"{what} takes the whole round, and after it the only movement "
                        f"left is a 5-foot step; square {square_name(to)} is {feet} ft away. "
                        f"Nothing was done: {fix}.")
            here = to
    return ""


def _reach_from(pc) -> dict:
    """`{foe ref: [[x, y], …]}` — the squares within this round's move from which the
    wielded weapon reaches each standing foe, measured by the engine's own rule
    (`position.out_of_reach_from`). Empty outside a fight or off the map.

    Measured on the owner's report of 2026-11-01 (Corvin T., the shrine): "move to (5,4);
    strike giant rot grub" spent the move and lost the blow — the grub was 25 ft from that
    square and nothing said so until after both were committed. The combat panel reads
    this and says so in the plan; `combat_act` refuses the pair before running it."""
    from rules import position as position_mod

    c = _live_of(pc)
    if c is None:
        return {}
    scene = c.scene
    here = scene.positions.get(pc.ref) if scene.in_encounter and scene.has_grid else None
    if here is None:
        return {}
    foes = {r for side, refs in (scene.sides or {}).items() for r in refs
            if pc.ref not in refs}
    steps = max(1, int(getattr(pc, "speed_feet", 30) or 30) // 5)
    weapon = pc.equipped or "unarmed"
    out: dict[str, list] = {}
    for ref in sorted(foes):
        foe = scene.actors.get(ref)
        # A foe the PC has not found has no squares to strike it from: keyed by ref, the
        # map read the hidden goblin's whereabouts off them (tests/test_hidden_leaks.py).
        if foe is None or foe.is_down or ref not in scene.positions \
                or not awareness.player_locates(scene, foe):
            continue
        squares = []
        for dx in range(-steps, steps + 1):
            for dy in range(-steps, steps + 1):
                sq = (here[0] + dx, here[1] + dy)
                if not scene.grid.inside(sq):
                    continue
                try:
                    miss = position_mod.out_of_reach_from(scene, pc, foe, weapon, sq)
                except Exception:  # noqa: BLE001 — a square that cannot be measured is left out
                    continue
                if miss is None:
                    squares.append(list(sq))
        out[ref] = squares
    return out


def _usable_abilities(pc) -> list[dict]:
    """What this character can use right now, path by path.

    Only at or below the tier they have reached, because an ability is not theirs
    because the class prints it somewhere — and a button for one they cannot use is a
    button that exists to be refused.
    """
    if pc is None:
        return []
    from rules import class_abilities, leveling

    out = []
    # The core classes' documents (rules/class_abilities.py), with what is left to spend.
    # Measured 2026-10-05 (docs/class-audit.md): this bar returned [] for every class
    # without paths, so a barbarian's rage, a paladin's smite and a cleric's channel had
    # no button anywhere. Each entry says its action (the panel's free/swift/standard
    # menus read it), its uses left and the most there can be, whether a stance holds,
    # and what may go in its brackets.
    classes_name = (pc.char_class or "").title()
    for entry in class_abilities.usable(pc):
        out.append({**entry, "path": classes_name if entry.get("class") != "domain"
                    else "domain power", "tier": None})
    for path in getattr(pc, "paths", None) or ():
        det = leveling.path_detail(pc.char_class or "", path)
        reached = leveling.control_blood_for(pc, path)
        passives = {str(n).lower() for n in (det.get("passive") or [])}
        for tier, names in sorted((det.get("tiers") or {}).items()):
            for name in names:
                # A passive is not "usable": Swift Strikes sat on this bar as a button,
                # and clicking it stood in for the attack it exists to modify.
                # Asked of the resolved name too: the tier lists "Iron Clot (DR 2/-)" and
                # the passive list "Iron Clot", and the DR sat on the bar as a standard
                # action that could only answer "always active" (audit 2026-11-26).
                key = (det.get("resolves") or {}).get(name, "")
                if name.lower() in passives or str(key).lower() in passives:
                    continue
                if int(tier) <= reached:
                    entry = {"name": name, "path": path, "tier": int(tier),
                             "text": (det.get("abilities") or {}).get(key, "")}
                    # A toggle's button must say whether it holds — that confusion is
                    # the reason toggles exist as a concept at all.
                    cond = (det.get("toggles") or {}).get(name)
                    if cond:
                        entry["toggle"] = True
                        entry["active"] = pc.has_condition(str(cond))
                        # The special abilities its weapon may take (owner ask 2026-11-26
                        # A2): "Extracorporeal Blood Armament (keen)" lays keen, formed or
                        # not, and the button stays whichever way the toggle stands.
                        props = ((((det.get("grants") or {}).get(key) or {})
                                  .get("weapon") or {}).get("properties") or {})
                        if props.get("choose_from"):
                            entry["choices"] = [str(p) for p in props["choose_from"]]
                            entry["choice_kind"] = "property"
                            held = {str(e.payload.get("weapon_property"))
                                    for e in pc.granted_properties(str(cond))}
                            entry["held"] = [p for p in entry["choices"] if p in held]
                    # A use with a document (Battle Blood Ki Pool): its action, its modes
                    # and what is left in its pool, read off the document as the core
                    # classes' entries are (`class_abilities.usable`), so the Swift menu
                    # offers "Battle Blood Ki Pool (dodge)" and the bar shows ki 2/2.
                    doc = (det.get("grants") or {}).get(key) or {}
                    if isinstance(doc, dict) and doc and not cond:
                        if doc.get("action"):
                            entry["action"] = str(doc["action"])
                        modes = list(((doc.get("choice") or {}).get("options") or {}))
                        if modes:
                            entry["choices"] = modes
                            entry["choice_kind"] = "mode"
                        # Aimed the way the core classes' entries are: a harm or a
                        # target takes the panel's target chip (Blood Spike Projectile),
                        # a use on oneself (Battle Blood Ki Pool) does not.
                        # An ally's ability (Blood Transfer) is not aimed at the foe chip:
                        # it was, and every press in a fight was refused "the thug is not
                        # an ally" (audit 2026-11-26). The ally is named in words.
                        reaches = doc.get("affects") or "self"
                        entry["aim"] = str(doc.get("aim") or (
                            "ally" if reaches == "ally" and not doc.get("harmful") else
                            "foe" if doc.get("harmful") or reaches not in ("self", "allies")
                            else "self"))
                        pid = str((doc.get("cost") or {}).get("pool") or "")
                        pool = pc.pool(pid) if pid else None
                        if pool is not None:
                            entry.update({"uses": pool.current, "max": pool.maximum,
                                          "pool": pid,
                                          "cost": int((doc.get("cost") or {}).get(
                                              "amount", 1) or 1)})
                    out.append(entry)
    return out


def _state(c) -> dict:
    pc = c.scene.pc()
    from rules import attitude as attitude_mod
    from rules import cards as cards_mod
    from rules import goods as goods_mod
    from rules import houserules as houserules_mod
    from rules import residency
    from rules import schemes as schemes_mod
    from rules.engine import Engine

    # The one answer to what the purse's coin is called here (`goods.coins_here`), the
    # same the engine's tells read: the room's tell said Saltmakers' while this said
    # Winged (2026-10-17).
    coins = goods_mod.coins_here(c.world, c.scene)
    # Over the tokens the player sees only: a hidden "Tobin" must not turn Tam into "Ta".
    shown = {r: a for r, a in c.scene.actors.items()
             if a.is_pc or awareness.player_locates(c.scene, a)}
    marks = _marks({r: a.name for r, a in shown.items()})

    def with_areas(grid):
        # The latest turn's spell areas, for the map's overlay (§2.10): the cells each
        # cast's area covered, read off the last resolved turn in the log, so the map
        # shows the ruling the engine made and the player can dispute it the way a table
        # would (docs/design-e-magic.md §3.1).
        if grid is not None:
            grid["areas"] = _latest_areas(c)
            for area in grid["areas"]:
                area["caught"] = [r for r in area["caught"] if r in shown]
            grid["tactics"] = _tactics(c, shown, grid["reachable"])
        return grid

    return {
        "transcript": c.transcript,
        # The world's own name, for the title bar. Reported 2026-09-18 with a screenshot:
        # "why does the shell say Pangrella when I'm playing in Aurvantis?" — the table's
        # <title> was the shipped world's name, typed into the template.
        "world": c.world.name if c.world else "",
        # What money is called here. Sent with the state because it is a fact about the
        # world, not a constant: a purse rendered with hard-coded "gp" would be the one
        # thing on the page that had never heard of the world it is being played in.
        "coinage": [{"id": x.id, "name": x.name, "plural": x.plural,
                     "copper": x.copper, "coined": x.coined} for x in coins],
        "suggestions": list(getattr(c, "suggestions", []) or []),
        # The quest log: the tasks taken up, their objectives ticked or not, and the
        # ones finished — read off the situation cards of kind quest.
        "quests": cards_mod.quest_log(c.scene),
        # The schemes running, for the table's own eyes only when the house rule says
        # so — what fired, what was skipped and why, what news is on its way.
        "schemes": (schemes_mod.gm_view(c.scene) if houserules_mod.gm_view() else None),
        # Whether the trade panel would open, decided here so the button and the
        # endpoint cannot disagree — the rule lives in `_merchant_here` and nowhere else.
        "merchant": (_merchant_here(c.scene).name if _merchant_here(c.scene) else ""),
        "awaiting": c.scene.awaiting,
        "pc": pc.summary() if pc else None,
        "scene": {
            "location": c.location.name if c.location else "",
            # What kind of place this is, in the words the opening and the brief use.
            # Reported 2026-09-22 after four sessions in one town: "I have never been
            # aware that vormoor was a village." The panel is where a fact like this
            # has to live to stay known — an opening is read once.
            "scale": (places_mod.scale_of(c.location) if c.location else ""),
            "what_it_is": (places_mod.what_it_is(places_mod.scale_of(c.location))
                           if c.location else ""),
            "biome": c.biome,
            "biome_describe": biomes.describe(c.biome),
            "round": c.scene.round,
            "in_encounter": c.scene.in_encounter,
            # Who the player is in conversation with, and how each stands towards
            # them — the talk panel (2026-09-24). The number is the player's to see;
            # the narrator only ever hears the word.
            "talk": _talk_state(c),
            # Why the crafting hub is shut right now, or "": the engine's own sentence,
            # so the greyed button and the refusal behind it cannot disagree.
            "busy": _busy_state(c),
            # Blank while a creature the PC has not found takes its turn: the ref named
            # it, the one field the hidden-leak pass of 0.3.0 missed.
            "turn_ref": "" if (c.scene.current_ref() in c.scene.actors
                               and not awareness.player_locates(
                                   c.scene, c.scene.actors[c.scene.current_ref()]))
                        else c.scene.current_ref(),
            "initiative": [
                {"ref": r, "score": v,
                 "name": c.scene.actors[r].name if r in c.scene.actors else r,
                 "up": c.scene.current_ref() == r,
                 "out": not c.scene.conscious(r)}
                for r, v in c.scene.initiative
                if r not in c.scene.actors
                or awareness.player_locates(c.scene, c.scene.actors[r])
            ],
            "clock_minutes": c.scene.clock_minutes,
            "actors": [
                {"ref": r, "name": a.name, "hp": a.hp, "hp_max": a.hp_max,
                 # Its own track beside the hit points (CRB p.191): the merchant read
                 # "5/5" after a 4-point punch (playtest 2026-11-15 #39).
                 "nonlethal": int(a.nonlethal or 0),
                 "zone": c.scene.zones.get(r, "near"), "is_pc": a.is_pc,
                 # Which side of the fight, or "" for a bystander the fight has not
                 # touched — the map paints foes red and bystanders white.
                 "side": next((s for s, refs in (c.scene.sides or {}).items()
                               if r in refs), ""),
                 # How the map paints them — pc, ally, foe or "" — from the attitude
                 # track, the one source the panel's word and the brief read too
                 # (`attitude.stance`). The map used to paint from `side`, which a
                 # fight's end empties: an hour after the robbers won, neither was red.
                 "stance": attitude_mod.stance(c.scene, a),
                 "size": a.size, "squares": grid.size_squares(a.size),
                 # What shape the board stands them up as (`_body_form`).
                 "form": _body_form(a),
                 "mark": marks[r],
                 # The counter a keeper keeps ("stall-cloth-curios", "general"), or
                 # "here" for a place's one keeper: the board marks them as the people
                 # behind the counters and lays their goods on the stall beside them.
                 "keeps": _keeps(a),
                 "sits": _sits(c.scene, r, a),
                 # A crowd held as one actor: how many are still standing out of how many
                 # arrived, so the token can say "17 of 24" and read as many people rather
                 # than one big creature (item 33). Absent for every ordinary creature.
                 **({"members": int(a.troop.members),
                     "members_max": int(a.troop.members_max)}
                    if getattr(a, "troop", None) is not None else {}),
                 "at": list(c.scene.positions[r]) if r in c.scene.positions else None,
                 # Whether the combat bar may offer a coup de grâce. Asked here of the
                 # vocabulary so the browser never matches condition names; the dead
                 # are past finishing.
                 "helpless": bool(a.is_helpless
                                  and not a.has_state("state.down.dead")),
                 # Whether the bar offers putting out the flames or tearing loose
                 # (`extinguish`, `break_free`), asked of the vocabulary for the same
                 # reason: `burning` is an effect, not a condition, and is in no list
                 # the browser could read it from.
                 "burning": bool(a.has_state("state.burning")),
                 "glued": bool(a.has_state("state.held.glued")),
                 # Held in a grapple, for the bar's Break free (`escape`, CRB p.200).
                 "grappled": bool(a.held_in_grapple),
                 # Hampered by a dirty trick, for the bar's Shake off (`escape` how=trick,
                 # feat loop b7-scoped).
                 "tricked": Engine.trick_action(a),
                 "conditions": _shown_conditions(a)}
                for r, a in shown.items()
            ],
            "grid": with_areas(_grid_state(c.scene)),
            # Blood on the ground. Sent whether or not there is a grid: without one
            # they are still a count the player needs, because half the class spends
            # them.
            "pools": [b.as_dict() for b in c.scene.pools if b.here(c.scene)],
            # The keys of the 2026-09-28 fix pass (docs/fix-interfaces.md §2.10), every
            # one at its default until the lane that owns its value lands: the panel's
            # "where" in words, the conversation log (F), the part of the day (the clock
            # pop-up's caption and the log's dividers).
            **_where_state(c),
            "conversation": _conversation_state(c),
            "day_part": residency.day_part(c.scene.clock_minutes),
            # The "From here" row (I6): every way on, from the engine's own graph, with
            # the ones the rules would refuse greyed in the rules' own words.
            "exits": (exits_now := _exits_state(c)),
            # The Places chart (owner, 2026-09-29): every place the player has stood in
            # and every place one way from them, by name, with the ways between; the
            # rest of the town stays under the fog.
            "places_found": _places_found_state(c),
            # The Journal's notes and maps, and whether there is ink and paper to write
            # more with (2026-10-01).
            "writings": _writings_state(c),
            # What companions have told the player about their own lives (gm/confide.py),
            # for the Journal: known to the player, so shown; a hint shown as a hint.
            "confided": _confided_state(c),
            # The player cannot take a turn (dying, senseless, held): the combat bar has
            # nothing to offer them — every button is the 409 "… is in no condition to
            # act." the 2026-10-08 report's player clicked into — and Say or Continue
            # carries them on through the downed door (`say`). Appended last, as the
            # state's key order is a contract (tests/test_s3_aftermath_and_api.py).
            "pc_down": downed.state_of(pc) not in ("fine", "disabled") if pc else False,
            # The harbourmaster's berths, offered while the player talks with them
            # (2026-11-13). Appended after pc_down: the key order is a contract.
            "passage_offer": _passage_offer(c, exits_now),
            # What the player knows of the wider world, for the place map's World,
            # Continent, Region and Site (play/atlas.py): towns stood in, heard of and
            # mapped, and the caves and dungeons found with their known rooms. Appended
            # last: the key order is a contract (2026-11-18).
            "known_places": _known_places_state(c),
            # The surprise round (rules/surprise.py): the bar says the one-action rule.
            "surprise_round": surprise_mod.running(c.scene),
        },
        # The abilities this character can use right now, for the row of buttons under
        # the transcript. Sent with the state because reaching a tier changes it.
        "abilities": _usable_abilities(pc),
        # What a full attack is made of, for the combat panel's slot builder. The
        # penalties are the display; the engine recomputes them from the same table
        # when the swing actually happens.
        "attacks": _attack_slots(pc, declare=bool(c.scene.in_encounter)),
        # The player sees their own rolls and nobody else's. Hidden rolls are stripped
        # here, at the edge, rather than in the template — a number that never reaches
        # the browser cannot be read out of the page source either.
        "log": [_player_visible_entry(e) for e in c.turn_log[-30:]],
        # How the PC casts, for the Spells button (F), and the slots a rest left empty (E).
        "spellcasting": _spellcasting_state(pc),
        # The start this campaign opened with (C): its id, kind and hand-off.
        "start": _start_state(c.scene),
        # In progress (docs/enchanting-contracts.md §8.2): the door's count, `{ready,
        # working, next}`, so the table's In progress door says "1 ready" the moment a
        # turn's state lands, without a fetch of its own. The rows themselves are
        # `GET api/works`, asked only while the panel or a bench's group is on screen.
        "works": _works_summary(c, pc),
        # What "That's wrong" may offer on each narrated beat of the latest turn, and on
        # any beat with a correction on it (play/corrections.py).
        "corrections": _corrections_state(c),
        # A campaign that ended inside this request — the player killed on the creatures'
        # turns — says so in the state every door returns, not only in the say door's own
        # payload: the page shows the death with the turn that dealt it (02-state.js).
        **(_ended_payload(c) if getattr(c, "ended", "") else {}),
    }


def _corrections_state(c) -> dict:
    """`corrections.page_state`, and never the reason a state fails to draw."""
    from . import corrections

    try:
        return corrections.page_state(c)
    except Exception as exc:  # noqa: BLE001 — the table draws without the offers
        return {"beats": {}, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}


@require_POST
def beat_correct(request):
    """"That's wrong" on a narrated beat (play/corrections.py). `{"beat": i, "do": …}`:

      * `fix`      — mark the version on the page wrong and have it remade;
      * `mark`     — mark it wrong and leave it (an older beat, or the player's choice);
      * `write`    — the player's own `text` becomes the beat;
      * `put_back` — the first version back on the page;
      * `keep`     — the remake on the page is right.

    `sentences` (the ones the player picked) and `note` (their one line) ride with `fix`,
    `mark` and `write`. Answers with the state, so the page redraws the beat in place."""
    from gm.client import ModelUnavailable

    from . import corrections

    c = campaign_mod.current()
    body = read_body(request)
    try:
        i = int(body.get("beat"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Which beat?"}, status=400)
    do = str(body.get("do") or "")
    sentences = body.get("sentences") if isinstance(body.get("sentences"), list) else []
    note = str(body.get("note") or "")
    try:
        if do == "fix":
            corrections.remake(c, i, sentences, note)
        elif do == "mark":
            corrections.mark(c, i, sentences, note)
        elif do == "write":
            corrections.write(c, i, str(body.get("text") or ""), sentences, note)
        elif do == "put_back":
            corrections.put_back(c, i)
        elif do == "keep":
            corrections.keep(c, i)
        else:
            return JsonResponse({"error": f"Nothing to do called {do!r}."}, status=400)
    except corrections.Refused as exc:
        return JsonResponse({"error": exc.words}, status=exc.status)
    except ModelUnavailable as exc:
        return _model_down(exc)
    c.save()
    return JsonResponse(_state(c))


@require_http_methods(["GET", "POST"])
def beat_engine(request):
    """"That's wrong" on what the engine did (play/engine_corrections.py). GET `?beat=i`:
    the turn's record as the player may see it, one line each. POST `{"beat": i, "marks":
    [{"line", "kind", "note"}]}`: log the marks; the page's lines back, with the id."""
    from . import engine_corrections as ec

    c = campaign_mod.current()
    body = read_body(request) if request.method == "POST" else request.GET
    try:
        i = int(body.get("beat"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Which beat?"}, status=400)
    if not (0 <= i < len(c.transcript)):
        return JsonResponse({"error": "There is no such beat."}, status=404)
    if request.method == "GET":
        return JsonResponse(ec.page(c, i))
    try:
        rec = ec.log(c, i, body.get("marks"))
    except ec.Refused as exc:
        return JsonResponse({"error": exc.words}, status=exc.status)
    # No save: the game is unchanged (`engine_corrections.log`).
    return JsonResponse({**ec.page(c, i), "logged": rec["id"], "marks": len(rec["marks"])})


@require_http_methods(["GET", "POST"])
def corrections_info(request):
    """GET: how many corrections are logged, for the Settings line. POST: open the folder
    they are in — on this machine only, as the report is (`report_views._refused`): a
    phone on the Wi-Fi has no business opening the desktop's file browser."""
    from . import corrections

    if request.method == "POST":
        from pathfindergm import lan

        if not lan._from_this_machine(request):
            return JsonResponse({"error": "Open the folder on the machine running the "
                                          "game."}, status=403)
        try:
            return JsonResponse({"opened": corrections.open_folder()})
        except OSError as exc:
            return JsonResponse({"error": f"Could not open the folder: {exc}",
                                 "folder": str(corrections.training_dir())}, status=500)
    return JsonResponse(corrections.count())


def _works_summary(c, pc) -> dict | None:
    if pc is None:
        return None
    from rules import inprogress

    return inprogress.summary(pc, int(c.scene.clock_minutes or 0))


_TELL_NUMBERS = re.compile(r"\s*\((?=[^)]*\d)[^()]*(?:\([^()]*\)[^()]*)*\)")
_TELL_MARGIN = re.compile(r"\s+by \d+(?=[.,:;]|\s|$)")


def plain_tell(tell: str, scene=None) -> str:
    """A tell rendered for the player rather than for the log.

    Tells are written by the engine for the GM to narrate, so they carry the arithmetic:
    "the guildhand's attack misses Kesst Vayr (5 against AC 12 (flat-footed))". When the
    narrator is unavailable the tell is shown raw, and that put an NPC's hidden roll in
    front of the player — the one thing the whole hidden/player split exists to prevent.

    With the `scene`, its keys go too (`narration.names_not_keys`): a ref or a thing's id
    is the log's, never the page's (the ruling of 2026-09-28), and a refusal's tell named
    "backpack#1" until 2026-11-05.
    """
    text = _TELL_NUMBERS.sub("", tell or "")
    text = _TELL_MARGIN.sub("", text)
    text = " ".join(text.split())
    if scene is not None:
        text, _keys = narration_mod.names_not_keys(text, scene)
    return text


def _page_tells(c, outcomes) -> str:
    """The engine's own lines for a button door's page (the talk panel, the gear, the drink
    and the counter buttons), where no narrator writes: a refusal by its page sentence
    (`Outcome.for_a_person`, when the refusing rule wrote one) and every key said by name
    (`narration.names_not_keys`; refs never on the page, 2026-09-28). A refused sale's tell
    listed the whole pack by key until 2026-11-05 ("They have: backpack#1, …")."""
    lines = [(str(getattr(o, "for_a_person", "") or "")
              if getattr(o, "status", "") == "refused" else "") or o.tell
             for o in outcomes if o.tell]
    text, _keys = narration_mod.names_not_keys(" ".join(lines), c.scene)
    return text


def _player_visible_entry(entry: dict) -> dict:
    """Rebuild a log entry from nothing, keeping only what the player may see.

    Allow-list rather than deny-list. The first version filtered hidden *rolls* out of
    each outcome and shipped everything else — which still sent the GM's raw intents, so
    "the guildhand makes an Acrobatics check" was sitting in the page source even though
    its roll was gone. Stripping named fields leaks whatever you forgot to name; naming
    what to keep does not.

    The server keeps the full entry on disk. This is only what crosses to the browser.
    """
    outcomes = []
    for o in entry.get("outcomes", []):
        rolls = [r for r in o.get("rolls", []) if r.get("visibility") == "player"]
        if not rolls:
            # Nothing of this outcome is the player's. Its tell reaches them through the
            # narration; it does not need a line in the roll log.
            continue
        # On an opposed check the number to beat IS the other side's hidden roll, and the
        # Rolls panel printed it: "Stealth check 25 vs 3", the guard's secret Perception,
        # measured live 2026-10-01 building the verdict flourish. The popup has withheld it
        # since `dc_shown`; the log has to as well, and the margin with it, which is the
        # same number by subtraction. A target that is no hidden die's result still shows.
        hidden = {r.get("total") for r in o.get("rolls", [])
                  if r.get("visibility") != "player"}
        dc = o.get("dc")
        secret = isinstance(dc, dict) and dc.get("value") in hidden
        outcomes.append({
            "op": o.get("op"),
            # "splash" on a thrown flask's attack, "" on every other outcome: the one mark
            # that lets the table hear a flask shatter instead of a blade land.
            "mode": o.get("mode") or "",
            "verdict": o.get("verdict"),
            "margin": None if secret else o.get("margin"),
            "because": o.get("because"),
            "dc": None if secret else dc,
            "rolls": rolls,
        })
    return {"kind": entry.get("kind"), "outcomes": outcomes}



def _end_campaign(c, pc) -> None:
    """The campaign is over for this character. The character is not deleted."""
    epitaph = next((b["text"] for b in reversed(c.transcript)
                    if b["who"] == "gm" and b.get("kind") == "consequence"), "")
    if c.character_id:
        roster.bury(c.character_id, pc, epitaph=epitaph[:300])
    c.ended = "died"
    c.scene.end_encounter()


def _ended_payload(c) -> dict:
    pc = c.scene.pc()
    return {
        "ended": c.ended,
        "death": downed.death_notice(pc) if pc else "",
        "choices": roster.pregens(),
        "roster": [e.summary() for e in roster.everyone()],
        # Death is a debt, not a wall: somebody in this world can pay to have the
        # character raised, and the button that says so lives on the death screen.
        "resurrectable": c.ended == "died" and pc is not None,
    }


@require_POST
def resurrect(request):
    """Weeks later, on a cold slab: somebody paid the priests to pull you back.

    The player's own design, in their words: "if the character dies they should be
    fast forwarded into the future where some person has paid to resurrect them
    because they needed their strength." So death stays real — the fight was lost,
    the epitaph stands in the roster — and the continuation is a debt: time passes
    on the world clock, a patron drawn from the world's own factions foots the
    bill, and a clockless `life debt` condition (state.obligation.life-debt) sits
    on the sheet for the world to call in. Engine first, prose second, like every
    other turn: the mechanics land here, and the narrator dresses the tell.
    """
    from rules.dice import Dice

    c = campaign_mod.current()
    if c.ended != "died":
        return JsonResponse({"error": "nobody here needs raising"}, status=409)
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "the body is not in the scene"}, status=409)

    # The mechanics, all through the ordinary applicators. `dead` is named here and
    # nowhere else: this is the only caller entitled to remove it, which is why it is
    # not in the `recovery.hit-points` family that heal, rest and the downed resolution
    # share — one list covering all four would either break resurrection or let cure
    # light wounds raise a corpse.
    pc.remove_condition("dead")
    pc.clear_states("recovery.hit-points")
    pc.nonlethal = 0
    # The return wipes non-lethal, so the record of what thirst or hunger held of it
    # (CRB p.444) goes with it: left on, it would sit over a non-lethal of nothing and
    # hold back the next sap's bruise as if it were thirst's.
    pc.release_nonlethal()

    factions = [f.get("name") for f in (c.world.factions or [])
                if isinstance(f, dict) and f.get("name")]
    dice = Dice(c.seed)
    patron = (factions[dice.roll("1d%d" % len(factions), visibility="hidden").total - 1]
              if factions else "a stranger whose face you never see")
    days = 7 + dice.roll("2d10", label="days lost", visibility="hidden").total
    # Between nine and twenty-seven days pass, the largest jump in the app, and nothing
    # used to expire in them. Through the one door now — which is also why the hit
    # points are restored AFTER it rather than before: an effect holding up the
    # maximum can expire inside those weeks, and setting hp first left a character
    # above a maximum that had since fallen.
    # `charge_body=False` since the clock's door rolls the body's checks (2026-10-05,
    # rules/survival.py `charge`): `dead` is already lifted above, so the weeks on the
    # slab were charged to a living body — three weeks without water, rolled hour by
    # hour, and the character died of thirst inside their own resurrection
    # (tests/test_roster.py measured it). The weeks are the world's, not the body's.
    c.scene.advance(days * 24 * 60, charge_body=False)
    pc.hp = pc.hp_max
    pc.add_condition("life debt", source=patron)

    c.scene.end_encounter()
    # The fight that killed them is long over and far away; the bodies stay there.
    # The STORE, and through the destroyer: this walked the view with a raw `pop`
    # that bypassed every side table, and under containment the view is not everyone.
    # A clean slate is what the old dict meant when the dict was everyone.
    for ref in [r for r, a in list(c.scene.people.items()) if not a.is_pc]:
        c.scene.remove(ref)

    c.ended = ""
    if c.character_id:
        roster.revive(c.character_id, pc)
    beat = (f"{days} days pass in a darkness you do not remember. You wake on a "
            f"cold slab under temple vaulting, lungs pulling their first borrowed "
            f"breath: {patron} paid the priests to bring you back — they needed "
            f"your strength, and they mean to collect. The debt sits on you like "
            f"a second skin.")
    c.transcript.append({"who": "gm", "text": beat, "kind": "setup"})
    c.history.append({"role": "assistant", "content": beat})
    c.save()
    return JsonResponse({**_state(c), "resurrected": True, "patron": patron,
                         "days": days})


@require_GET
def alive(request):
    """A window saying it is still open. The only endpoint that is about the process.

    Every page loads `js/keepalive.js`, which calls this on a timer; `desktop.py` shuts
    the server down when the calls stop. It exists because the packaged exe otherwise
    outlives the browser it opened — measured 2026-09-01, two processes still holding
    port 8917 and a handle on their own `.exe` four hours after the last request. The
    reasoning, the prior art and the three designs that were refused are in
    `pathfindergm/liveness.py`.

    Deliberately the cheapest view in the app: no campaign is loaded, no save is
    touched, nothing is drained. It runs every fifteen seconds forever and must never
    become a reason for a request log to be unreadable or for a turn to be slower.

    The interval is answered rather than hard-coded in the page, so the two halves
    cannot drift apart — CLAUDE.md's "when you fix a rule, grep for every copy of it",
    settled by not having a second copy.
    """
    from pathfindergm import liveness

    liveness.touch()
    response = JsonResponse({"ok": True, "every": liveness.PING_SECONDS})
    # A cached heartbeat is a heartbeat that stops reaching the server while the page is
    # still on screen, which would end a live game. Say so rather than rely on the fact
    # that no browser caches an XHR by default today.
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def game_revision(request):
    """How many times the game has moved, and nothing else.

    The whole second-device channel. A view that is behind re-fetches `/api/state`
    through the path it already uses; this only ever answers whether it needs to.

    Cheap on purpose, and exempt from the game lock on purpose — `play/concurrency.py`
    carries both reasons. The short one: a GM turn holds the lock for up to ninety-five
    seconds, and a device that could not read this number until the turn finished could
    not tell it was waiting rather than broken.
    """
    response = JsonResponse({"revision": concurrency.revision()})
    # Same reasoning as the heartbeat above: a cached answer here is a device that never
    # learns the game moved, which is the exact failure this endpoint exists to prevent.
    response["Cache-Control"] = "no-store"
    return response


# Said under a turn the engine already resolved when the narrator met a wedged Ollama
# (`gm.agent.surfaces_a_stall`). Not the client's own sentence: that one ends "send your
# line again. Your turn has not been lost", which is true before the engine moves and
# would, sent again here, do the deed twice.
STALLED_AFTER_THE_TURN = (
    "The narrator stopped answering, so this turn is told in the engine's own lines. This "
    "is Ollama, not your game: quit Ollama from its tray icon and start it again before "
    "your next line.")


def _note_stall(agent, exc) -> None:
    """Remember on the turn's agent that the narrator met a wedged Ollama, for `_finish`'s
    reply. Before 2026-11-08 a stall here rendered the raw tells and said nothing, under
    Free and Planned narration both (ponytail audit #6)."""
    from gm.client import ModelStalled

    if isinstance(exc, ModelStalled):
        agent.stalled = STALLED_AFTER_THE_TURN


def _model_down(exc: ModelUnavailable) -> JsonResponse:
    """The model could not be reached: 503 with its sentence, and for a model that has
    stopped answering (`gm.client.ModelStalled`) the flag that puts "Make a report" beside
    it on the table (owner, 2026-10-08). A stall is the one failure the developer most
    needs the log for: what Ollama was doing is only in the minutes before it."""
    from gm.client import ModelStalled

    body = {"error": str(exc)}
    if isinstance(exc, ModelStalled):
        body["report"] = True
    return JsonResponse(body, status=503)


def _only_this_machine(request):
    """Refuse anything that did not come from the desktop's own browser, or None.

    The three views below decide whether the app listens to the network at all, so a
    request that arrived *over* the network must never be able to work them. Two reasons,
    and either alone would be enough: a phone that could close the door could lock the
    desktop out of its own game, and `lan.close_the_door()` waits for its server's loop
    to come back round — called from a request that server is currently serving, that is
    a deadlock rather than an error.
    """
    from pathfindergm import lan

    if lan._from_this_machine(request):
        return None
    return JsonResponse({"error": "Only the machine running the game can change this."},
                        status=403)


@require_GET
def lan_status(request):
    """Whether the table is reachable from the network, and the code that reaches it."""
    from pathfindergm import lan

    refusal = _only_this_machine(request)
    return refusal or JsonResponse(lan.status())


@require_POST
def lan_open(request):
    """Start listening on the network. The button in Settings, and `--lan` at launch."""
    from pathfindergm import lan

    refusal = _only_this_machine(request)
    if refusal:
        return refusal
    try:
        return JsonResponse(lan.open_the_door())
    except OSError as exc:
        # A bind can fail for reasons the player can act on — a firewall policy, a
        # machine with no network at all — and a 500 with a traceback tells them none of
        # them. Same rule as everywhere else in this file: refuse in words.
        return JsonResponse(
            {"error": f"Could not start listening on the network: {exc}"}, status=503)


@require_POST
def lan_close(request):
    """Stop listening, and make the pass worthless."""
    from pathfindergm import lan

    refusal = _only_this_machine(request)
    return refusal or JsonResponse(lan.close_the_door())


@require_GET
def characters(request):
    """Everyone who has been played, and everyone available to play."""
    c = campaign_mod.current()
    return JsonResponse({
        "playing": c.character_id,
        "ended": c.ended,
        "roster": [{**s, "playable": e.playable(s), "current": e.id == c.character_id}
                   for e in roster.everyone() for s in (e.summary(),)],
        "choices": roster.pregens(),
    })


@require_POST
def switch_character(request):
    """Play somebody else who is already on the roster.

    Their campaign resumes where it stopped rather than starting over — one campaign per
    character is what makes that possible.
    """
    body = read_body(request)
    character_id = str(body.get("id", "")).strip()
    # The start picker's path (Q20), used only when this begins an unplayed character's
    # campaign; see `campaign.switch_to`.
    start_town = str(body.get("start_town") or "").strip() or None
    start_id = str(body.get("start_id") or "").strip() or None
    try:
        c = campaign_mod.switch_to(character_id, start_town=start_town, start_id=start_id)
    except LookupError as exc:
        return JsonResponse({"error": str(exc)}, status=404)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=409)
    return JsonResponse(_state(c))


@require_POST
def new_character(request):
    """Retire the campaign and begin again with somebody else.

    The old campaign is archived rather than deleted, and the dead character stays on
    the roster — a character who died in the second session is the reason the third one
    went the way it did.
    """
    body = read_body(request)
    source = str(body.get("source", "")).strip()
    try:
        character = roster.from_pregen(source)
    except FileNotFoundError as exc:
        return JsonResponse({"error": str(exc)}, status=404)

    # In the SAME world. Reported 2026-09-18: "clicking any of the premade characters
    # as a player start puts you in Pangrella instead of the world you chose." This is
    # the table page's picker; the home page's start passes the chosen world's source
    # and this one passed nothing, so `new_campaign` filled it with the shipped
    # default. Beginning again with somebody else is not leaving the world.
    try:
        staying = campaign_mod.current().world_source
    except Exception:  # noqa: BLE001 — no readable campaign means no world to keep
        staying = None
    c = campaign_mod.begin_with(character, world_source=staying or None)
    return JsonResponse(_state(c))


@ensure_csrf_cookie
@require_GET
def table(request):
    """The table itself.

    `ensure_csrf_cookie` is load-bearing: the page's JS reads `csrftoken` from
    `document.cookie` to sign its POSTs, and Django only sets that cookie when something
    asks it to. Without this decorator the page renders perfectly and then every single
    turn 403s — found by driving the real HTTP path, not by any test.

    **The model gate lives here, not only on the two API doors that lead here.**
    `/api/start` and `/api/resume` were gated first, and driving the real UI showed
    that a returning player reaches none of them: the front page's Continue is a plain
    `<a href="/play/">`, because the campaign is already current and there is nothing to
    switch to. So the commonest path into play walked straight past both checks. This is
    the one door every path goes through — the two links, a bookmark, and the redirect
    after either API call — and it is the reason the check is at the destination rather
    than at the approaches. `/craft/` is deliberately not gated: the benches need no
    model and refusing them would be refusing work the app can do.
    """
    from . import preflight

    if not preflight.check().ok:
        return redirect("/?setup=1")
    try:
        # No `?new=1`. It archived the campaign and started another from a GET, which
        # CSRF does not cover and the server sits on a fixed port: measured 2026-09-25,
        # `<img src="http://127.0.0.1:8917/play/?new=1">` on any page the player visited
        # reset their game. Nothing in the app linked to it — new games begin on the
        # shelf, by POST — so the door is gone rather than moved.
        c = campaign_mod.current()
    except campaign_mod.UnreadableSave:
        # Back to the shelf, which now survives this and says why. The refusal itself
        # stands — `current()` still raises, nothing is repaired behind the player's
        # back, and the save is untouched — but a bookmark straight to `/play/` must
        # not be a dead end. See `home_views.home` for the measurement.
        return redirect("/?unreadable=1")
    return render(request, "play/table.html", {
        "state_json": script_json(_state(c)),
        # For the <title>, which read "Pangrella" in Aurvantis (2026-09-18).
        "world_name": c.world.name if c.world else "",
        # The revision the state below was drawn at, handed over with it rather than
        # fetched afterwards. A page that had to ask would race its own first render:
        # between the two requests another device can act, and the answer would then
        # describe a state this page is not showing — so the page would either resync
        # for no reason or, worse, believe it was current when it was not.
        "revision": concurrency.revision(),
        "models": settings.MODELS,
        "ollama_models": available(settings.MODELS["narrator"]["host"]),
    })


@require_GET
def state(request):
    c = campaign_mod.current()
    # Anything the event watcher decided while the player was thinking lands here, on
    # the request thread, against the live state — never from the watcher's own thread,
    # which would race the save. Not while a roll is suspended: resolution is genuinely
    # stopped mid-list, and nothing else may move underneath it.
    #
    # The one mutating GET in the app, and so the one place the revision has to be moved
    # by hand: `OneGameAtATime` counts successful *unsafe* requests, and this is neither.
    # Without the bump, a second device would sit on a stale screen until somebody
    # happened to act — the watcher's work is exactly the kind that arrives while nobody
    # is touching the phone. `drain` already answers whether it changed anything.
    if not c.scene.awaiting:
        if watcher.drain(c):
            concurrency.bump()
    return JsonResponse(_state(c))


@require_GET
def atlas_view(request):
    """The world as the place map draws it (play/atlas.py): every settlement, its nation
    and continent, the ground round it and the journeys between. Static for a campaign,
    so the page fetches it once rather than on every state.

    `no-store`: the Electron shell keeps its HTTP cache in the user data directory, which
    outlives every reinstall (CLAUDE.md, the five-day-old stylesheet); a world re-exported
    under the same campaign must never be drawn from a stale copy."""
    from . import atlas

    from rules import hexes

    c = campaign_mod.current()
    got = dict(atlas.atlas(c.world))
    if got.get("cities"):
        # The campaign's own stored layout (rules/hexes.py), so the maps draw the towns
        # exactly where the engine's hexes put them. Stored now if this is its first look.
        had = isinstance(c.scene.hexes.get("layout"), dict)
        got["layout"] = hexes.held_layout(c.scene, got)
        if not had:
            c.save()
    response = JsonResponse(got)
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def history(request):
    """The character's history for the Journal (`play/history.py`): how it began, then
    one line per thing that happened, by day where the log can say. Reads only, like
    `conversation`."""
    return JsonResponse(history_mod.history(campaign_mod.current()))


@require_GET
def deeds_list(request):
    """Older deeds for the Sheet tab's Deeds card, twenty at a time, newest first
    (rules/deeds.py `page`; docs/deeds-plan.md §9.3). `before` is the number of the
    oldest row the page already shows; absent, the newest page. Rows carry names said at
    the time and never a ref. Reads only."""
    from rules import deeds as deeds_mod

    pc = campaign_mod.current().scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    raw = request.GET.get("before")
    try:
        before = int(raw) if raw not in (None, "") else None
    except ValueError:
        return JsonResponse({"error": "before must be a whole number"}, status=400)
    return JsonResponse(deeds_mod.page(pc, before))


@require_GET
def conversation(request):
    """One person's conversation log, or everybody's, a page at a time (§2.10).

    `with` is a ref or "all"; `before` an entry number to page back from; `limit` at most
    200. Answers `{"entries": [...], "more": bool}`, oldest first, `more` when older
    entries remain. A ref the log never names answers an empty page, not an error: the
    panel's "Earlier…" list may hold somebody the log has since let go. Reads only —
    unlike `state`, it drains nothing, so paging back through history never moves the game.
    """
    c = campaign_mod.current()
    who = str(request.GET.get("with") or "all").strip() or "all"
    q = request.GET
    before = read_int(q, "before", 0)
    limit = read_int(q, "limit", 50, lo=1, hi=200)
    log = sorted((e for e in (getattr(c.scene, "conversation_log", None) or [])
                  if isinstance(e, dict)), key=lambda e: int(e.get("n", 0) or 0))
    if who != "all":
        log = [e for e in log if _involves(e, who)]
    if before > 0:
        log = [e for e in log if int(e.get("n", 0) or 0) < before]
    page = log[-limit:]
    return JsonResponse({"entries": page, "more": len(log) > len(page)})


@require_GET
def sheet(request):
    """The full character sheet, every number with its provenance.

    Fetched on demand rather than shipped with every turn: it is a few kilobytes of
    itemised modifiers that only matter when the player opens the sheet.
    """
    pc = campaign_mod.current().scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    return JsonResponse(_sheet_payload(pc))


def _in_the_moment():
    """The scene's moment for whatever the page reads (`sheet.situated`): a curse that
    holds only by night, or only underground, reads the clock and the place from it.
    Without one the facts are unknown and the curse fails closed, so the Sheet and
    Equipment tabs showed a night-only blade without its magic even at midnight while
    the same blade struck with it (lane C2, 2026-10-06)."""
    from rules.sheet import situated

    return situated(campaign_mod.current().scene)


def _sheet_now(pc) -> dict:
    """`full_sheet`, read in the scene's moment (`_in_the_moment`)."""
    from rules.sheet import full_sheet

    with _in_the_moment():
        return full_sheet(pc)


def _sheet_payload(pc) -> dict:
    """`full_sheet`, plus the Equipment tab's one list of everything carried.

    Every door that hands the page a sheet back (`/api/sheet`, `/api/slots`, `/api/use`)
    goes through here, so the Equipment tab never redraws from a sheet that lacks its
    list: `/api/use` returning the bare `full_sheet` would have emptied the page the
    moment a jar was drunk from it."""
    from rules import gear as gear_mod

    out = _sheet_now(pc)
    with _in_the_moment():
        out["equipment"]["carried"] = _carried(pc)
    # What is carried against what can be (CRB Table 7-4), with the backpack's +1 Str
    # (content/rules/gear.json). Shown, not enforced: encumbrance is the owner's later
    # batch (E9), and the Equipment tab says so in words.
    out["equipment"]["load"] = gear_mod.load(pc)
    # The Companions line on the Background card: an animal companion made by nature
    # bond, its numbers derived from the druid's level (rules/animal_companion.py). The
    # sheet printed "No animal companion, familiar, cohort or mount" as a fixed sentence
    # until 2026-10-04, whatever the character had. And the domain powers had, with
    # what each one does not do yet, said out loud.
    from rules import animal_companion, domains as domains_mod

    try:
        scene = campaign_mod.current().scene
    except Exception:  # noqa: BLE001 — a sheet with no campaign still draws
        scene = None
    out["companions"] = {
        "animals": animal_companion.sheet_lines(scene, pc),
        "absent": animal_companion.wanted_but_absent(scene, pc),
        "not_yet": list(animal_companion.document().get("not_yet") or [])}
    out["domain_powers"] = domains_mod.power_lines(pc)
    return out


def _use_menu(stock, item_id: str) -> list[dict]:
    """The Use button's places for one jar: each route it works through, what it does
    there in the engine's own words, and the body `/api/use` takes for it. Only places
    with something that lands (`consumables.routes_of`), so a tincture offers "Drink it"
    and nothing else, and an eye salve offers the eyes and a wound."""
    from rules import consumables, effectspec
    from rules.ingredients import route_of

    out = []
    for route in consumables.routes_of(stock):
        label = consumables.ROUTE_USE[route][0]
        lines = [effectspec.render(sp) for sp in (stock.specs or [])
                 if route_of(sp) == route and str(sp.get("type")) != "save_gate"]
        body = ({"item": item_id, "how": "drink"} if route == "ingest" else
                {"item": item_id, "how": "apply", "route": route})
        out.append({"route": route, "label": label, "line": "; ".join(lines),
                    "body": body})
    return out


def _use_targets(pc) -> list[dict]:
    """Who a jar can be put on: the character, then everybody here who would let them,
    which is anybody not hostile and not dead. The downed are offered on purpose: a
    poultice bound on an unconscious friend is the commonest use of one (plan §7)."""
    from rules import states

    out = [{"ref": "pc", "name": "Yourself"}]
    try:
        scene = campaign_mod.current().scene
    except Exception:  # noqa: BLE001 — a sheet with no campaign still draws
        return out
    for ref, a in scene.actors.items():
        if a is pc or getattr(a, "is_pc", False):
            continue
        if a.has_state("state.down.dead") or states.attitude_of(a) == "hostile":
            continue
        out.append({"ref": ref, "name": a.name})
    return out


def _live_of(pc):
    """The campaign in memory whose character this is, or None (a roster preview). Read off
    the campaigns already loaded, never `current()`, which would load or even make one for
    a sheet that only wants drawing."""
    return next((c for c in list(getattr(campaign_mod, "_LIVE", {}).values())
                 if getattr(c, "scene", None) is not None and c.scene.pc() is pc), None)


def _throw_menu(pc, stock, item_id: str) -> list[dict]:
    """The Throw button's targets for one flask: everybody here the player can see, but the
    thrower and the dead, the fight's foes first, each with the body `/api/use` takes and,
    where the engine would refuse the throw (past five range increments, behind total
    cover), that refusal in its own words and the entry greyed (`Engine.throw_refusal`, the
    one reader the door asks too).

    The bench-shell lane, 2026-10-07: Equipment's Throw posted no target, so the engine
    refused every press with "Throw the Alchemist's fire at somebody, or at a square", and
    only typing "I throw my alchemist's fire at the thug" threw one. The targets are the
    scene's people by ref, never a model's guess; a square is aimed from the combat panel's
    map, where squares are (04-combat-and-turns.js)."""
    from rules import consumables, states

    c = _live_of(pc)
    if c is None:
        return []
    scene = c.scene
    foes = {r for side, refs in (scene.sides or {}).items() for r in refs
            if pc.ref not in refs}
    try:
        engine = c.engine()
    except Exception:  # noqa: BLE001 - a menu with no greying is still a menu
        engine = None
    inc = int(consumables.thrown_load(stock).get("range_ft") or consumables.SPLASH_RANGE_FT)
    out = []
    for ref, a in scene.actors.items():
        if a is pc or getattr(a, "is_pc", False) or a.has_state("state.down.dead") \
                or not awareness.player_locates(scene, a):
            continue
        why = ""
        if engine is not None:
            try:
                why = engine.throw_refusal(pc, a, None, inc, stock.name)
            except Exception:  # noqa: BLE001 - the door still asks when it is pressed
                why = ""
        # What the throw means for who they are, as the splash gate reads it
        # (`Engine._splash_gate`): out of a fight, a throw at anybody but the party
        # starts one.
        ours = a.has_state(states.TRAVELS_WITH_YOU)
        said = ("a foe in this fight" if ref in foes else
                "travels with you" if ours else
                "a throw at them starts a fight" if not scene.in_encounter else "")
        out.append({"route": "throw", "label": f"At {a.name}", "line": why or said,
                    "disabled": bool(why), "foe": ref in foes,
                    "body": {"item": item_id, "how": "throw", "to": ref}})
    out.sort(key=lambda m: (m["disabled"], not m["foe"]))
    return out


def _throwable(stock, d: dict, now) -> bool:
    """Whether the Throw act stands on this jar: what it is for (`_stock_row`'s answer,
    the planner's), not work still In progress, not gone off, and no gear row of its own
    (a lantern is never thrown). One answer for the Equipment row and the combat panel's
    flask list, so the two cannot disagree."""
    from rules import gear as gear_mod
    from rules import inprogress as inprogress_mod

    if not d.get("throwable") or int(getattr(stock, "count", 0) or 0) < 1:
        return False
    if gear_mod.row_for(stock.base)[1]:
        return False
    if inprogress_mod.held_back(stock, now):
        return False
    rec = getattr(stock, "record", None)
    if isinstance(rec, dict) and rec.get("craft") == "alchemist" and now is not None:
        from rules import alchemy_items

        if alchemy_items.gone_off(rec, now):
            return False
    return True


def _flasks(pc) -> list[dict]:
    """Every flask the character could throw this turn, for the combat panel's Throw menu:
    the stock id `use_item` takes, its name and count, and what a hit does in the engine's
    words. Throwing it goes through the same door as the Equipment tab's (`use_item
    how=throw` -> consumables -> the engine's splash attack); this only lists."""
    from rules import consumables, effectspec
    from rules.sheet import _stock_row

    if pc is None:
        return []
    c = _live_of(pc)
    now = int(c.scene.clock_minutes or 0) if c is not None else None
    out = []
    for sid, s in sorted((pc.stock or {}).items(), key=lambda kv: kv[1].name.lower()):
        try:
            d = _stock_row(s)
        except Exception:  # noqa: BLE001 - one unreadable jar never empties the panel
            continue
        if not _throwable(s, d, now):
            continue
        load = consumables.thrown_load(s)
        hit = [effectspec.render(x) for x in load["struck"]
               if str(x.get("type")) != "save_gate"]
        out.append({"item": d["id"], "name": d["name"], "count": int(d.get("count") or 0),
                    "line": "; ".join(hit), "range_ft": int(load["range_ft"])})
    return out


def _power_acts(s, d: dict, slot: str, on: bool, held_weapon: bool) -> list[dict]:
    """A Use for each power a magic item on the shelf can be used for now (`/api/use`
    with `power`, the engine's `use_item {item, power}`): one in a slot only while it is
    worn, a slotless one (a pot of war paint, a compass) from the pack — the engine's own
    rule (`Engine._power_of`). The power is named only once the item is identified; an
    unidentified one says "Use", as its card says only "Magic". A weapon's powers stay
    with the GM's words (its Wield is the act on its row)."""
    from rules import magic_layer, materials

    mag = getattr(s, "magic", None)
    if held_weapon or not isinstance(mag, dict) or not mag.get("powers"):
        return []
    if slot and not on:
        return []
    rec = {"id": d["id"], "name": d["name"], "slot": slot or None, "magic": mag}
    powers = magic_layer.layer(rec).get("powers") or []
    known = bool((mag.get("known") or {}).get("intent", True))
    out = []
    for p in powers:
        spec = p.get("spec") or {}
        rid = str(p.get("source") or "").partition(":")[2]
        word = (str(spec.get("spell") or "").replace("-", " ")
                or str((materials.recipe(rid) or {}).get("name") or ""))
        label = f"Use: {word}" if known and word and len(powers) > 1 else "Use"
        out.append({"label": label, "api": "/api/use",
                    "body": {"item": d["name"], "power": str(p.get("key"))}})
    return out


def _copy_acts(pc, s, d: dict) -> list[dict]:
    """A wizard's "Copy into spellbook" on a scroll's row (`api/spells/copy`), offered only
    while the copy would be allowed (`spellitems.copy_plan`)."""
    from rules import spellitems

    if spellitems.kind_of(s) != "scroll":
        return []
    c = _live_of(pc)
    clock = int(c.scene.clock_minutes or 0) if c is not None else None
    if spellitems.copy_plan(pc, s, clock=clock)["refused"]:
        return []
    return [{"label": "Copy into spellbook", "api": "/api/spells/copy",
             "body": {"item": d["id"]}}]


def _forged_weapon_line(rec: dict) -> list[str]:
    """A forged weapon's facts for its Equipment row: the base weapon's dice, type and crit,
    then each of the forge's own numbers by the piece it comes from ("+4 damage, forged iron
    head") and masterwork's +1 to hit. Every number is the engine's (`forge_items.build`);
    nothing here adds one."""
    from rules import forge_items as fi
    from rules import weapons as weapons_mod

    out = []
    base = str(rec.get("base") or "")
    if weapons_mod.has(base):
        w = weapons_mod.get(base)
        lo = int(w.get("crit_range") or 20)
        crit = (f"{lo}-20" if lo < 20 else "20") + f"/x{int(w.get('crit_mult') or 2)}"
        out.append(f"{w.get('damage')} {w.get('type_text') or w.get('type')}, {crit}")
    try:
        b = fi.build(rec)
    except Exception:  # noqa: BLE001 - a record the build refuses still has its base line
        return out
    words = {"damage": "damage", "attack": "to hit", "cmd": "CMD", "ac": "AC"}
    # The forge's numbers only: a magic layer's (`book`) are the item card's to say, and
    # masterwork's +1 is an enhancement bonus a magic +1 or better replaces (they do not
    # stack, CRB; the engine keeps one). Listed together they read "+1 to hit (masterwork);
    # +1 to hit (enhancement)" on the collected +1 flaming sword (the final pass).
    magic_plus = int(((b.get("magic") or {}).get("enhancement")) or 0)
    for s in fi.roll_specs(b):
        if s.get("type") != "combat_mod" or not s.get("amount") or s.get("when"):
            continue
        if s.get("book") or (s.get("origin") == "rule:masterwork" and magic_plus):
            continue
        amt = int(s["amount"])
        what = words.get(str(s.get("target")), str(s.get("target") or "").replace("_", " "))
        why = s.get("label") or s.get("source") or ""
        out.append(f"{amt:+d} {what}" + (f" ({why})" if why else ""))
    return out


def _carried(pc) -> list[dict]:
    """Everything the character carries, one row a thing, for the Equipment tab.

    The table rebuild's stage 2 (the owner's approved design, docs/mock/table-layout/,
    "What changed in the second pass", point 1): what you carry, filed on the trade
    window's shelves (`SHELVES`, by `_shelf_of`'s rules, so a potion is a consumable in
    the pack and at the counter alike), whether it is in hand or worn, which slot it
    fits, and what can be done to it, each act naming the real door that does it. The
    page adds nothing: an act is offered only where the door would take it.

    The engine keeps a carried thing in five places, and this reads all five:
    `weapons` (drawn with the engine's `wear` op), `goods` (armour and shields bought,
    put on with the same op, and whatever the fiction handed over), `stock` (a counter's
    bought gear and crafted jars: drunk, thrown or coated through `/api/use`, a made
    cloak put on through `/api/wear`), the armour and shield worn (`armour`, `shield`),
    and names written into a body slot (`/api/slots`).

    What the engine cannot do is not offered, and a row with no act says why in words
    (2026-09-30, item 2 part U). A weapon's Wield asks `weapons.wieldable` — the same
    function `_op_wear` asks — so the button is there exactly when the op would take it;
    before, the button asked `goods.kind_of` and 348 of the 356 weapons the smith sold
    came up "The rules cannot put this in hand by name yet". Armour and a shield worn have
    Take off (the `take_off` op), the weapon in hand Put away (wield `unarmed`), and
    ammunition is a counted row of its own that the launcher's row names. There is still
    no drop op (a later batch, owner's ruling E6).
    """
    from rules import armour as armour_mod
    from rules import consumables as consumables_mod
    from rules import forge_items as forge_items_mod
    from rules import gear as gear_mod
    from rules import goods, magicitem, weapons as weapons_mod
    from rules import inprogress as inprogress_mod
    from rules import magic_layer as magic_layer_mod
    from rules.sheet import _stock_row
    from rules.tables import ARMOUR, SHIELDS, SLOTS

    magic = {e.name.strip().lower(): e for e in magicitem.catalogue().values()
             if e.slot and e.slot in SLOTS}
    # Every name written in a body slot, and which slot holds it.
    worn: dict[str, str] = {}
    for key, line in (pc.slots or {}).items():
        for w in line or ():
            if w:
                worn[str(w).strip().lower()] = key

    def free_line(slot: str) -> int | None:
        line = pc.slot_list(slot)
        return next((i for i, w in enumerate(line) if not w), None)

    def by_name(name: str, slot: str) -> list[dict]:
        """Wear a thing by writing its name in its slot: how a bought wondrous item goes
        on, the catalogue joining the name to its effects (`magicitem.worn_specs`)."""
        at = free_line(slot)
        if at is None:
            return []
        return [{"label": "Wear", "api": "/api/slots",
                 "body": {"action": "set", "slot": slot, "index": at, "item": name}}]

    def slot_full(slot: str) -> str:
        return (f"The {SLOTS[slot]['label'].lower()} slot is full; empty a line of it "
                f"first.")

    rows: list[dict] = []
    seen: set[str] = set()

    # Weapons: one row a kind, counted, by the one key however the list spelled it.
    held = weapons_mod.key_for(pc.equipped or "") or (pc.equipped or "").strip().lower()
    counts: dict[str, int] = {}
    for w in pc.weapons or ():
        k = weapons_mod.key_for(w) or str(w or "").strip().lower()
        if k and k != "unarmed" and not weapons_mod.is_ammunition(k):
            counts[k] = counts.get(k, 0) + 1
    # A forged weapon in hand is its pack row's (the stock loop below gives it Put away);
    # counted here too it came up twice, "+1 Flaming ... Longsword" and "iron-longsword"
    # (seen live, enchanting lane U1, 2026-10-06).
    if held and held != "unarmed" and held not in counts and pc.crafted_record(held) is None:
        counts[held] = 1
    # Whether a suit can change now (owner's ruling E2): only out of a fight. Asked of the
    # running campaign, and only when this sheet IS its character — a roster preview has
    # no fight around it.
    # Read off the campaigns already in memory, never `current()`, which would load or
    # even make one for a sheet that only wants drawing.
    in_fight = any(getattr(c, "scene", None) is not None and c.scene.pc() is pc
                   and c.scene.in_encounter
                   for c in list(getattr(campaign_mod, "_LIVE", {}).values()))
    # The world minute, from the same campaigns, for In progress (rules/inprogress.py): a
    # thing still being worked is not offered Wield or Wear. None for a roster preview,
    # whose rows ask the stored state instead.
    now = next((int(getattr(c.scene, "clock_minutes", 0) or 0)
                for c in list(getattr(campaign_mod, "_LIVE", {}).values())
                if getattr(c, "scene", None) is not None and c.scene.pc() is pc), None)
    for key, n in counts.items():
        name = weapons_mod.get(key)["name"] if weapons_mod.has(key) else key
        seen.add(key)
        seen.add(str(name).lower())
        # The op's own question, asked of the same function (`weapons.wieldable`), and
        # then the one the op asks of the actor: a two-handed weapon with a shield on
        # (owner's ruling E4).
        can, why = weapons_mod.wieldable(key) if weapons_mod.has(key) else (
            False, "The rules have no weapon by that name.")
        if can and key != held:
            why = armour_mod.hands_clash(pc, weapon_key=key)
            can = not why
        families = weapons_mod.ammo_families(key) if weapons_mod.has(key) else []
        supply = goods.ammo_carried(pc, families) if families else []
        line = ""
        if families:
            left = sum(r["count"] for r in supply)
            line = (f"shoots {families[0]}: {left} carried" if left
                    else f"shoots {families[0]}, and none are carried")
        acts = []
        if key == held:
            acts = [{"label": "Put away", "api": "/api/wear",
                     "body": {"item": "unarmed", "op": "wield"}}]
        elif can:
            acts = [{"label": "Wield", "api": "/api/wear",
                     "body": {"item": key, "op": "wield"}}]
        rows.append({
            "id": f"weapon:{key}", "key": key, "name": name, "count": n, "unit": "",
            "kind": "weapon", "shelf": "weapons", "fits": "hand",
            "state": "in hand" if key == held else "",
            "line": line, "known": weapons_mod.has(key),
            "launcher": bool(families),
            "acts": acts,
            "note": "" if acts else why,
        })

    # Ammunition: a counted row each, spent by the launcher that shoots it. Never in hand.
    for name, n in sorted((pc.goods or {}).items()):
        if int(n or 0) <= 0 or not weapons_mod.is_ammunition(name):
            continue
        key = weapons_mod.key_for(name)
        fam = weapons_mod.family_of(key)
        seen.add(str(name).strip().lower())
        seen.add(key)
        shooters = [k for k in counts if fam and fam in weapons_mod.ammo_families(k)]
        rows.append({
            "id": f"ammo:{key}", "key": key,
            "name": re.sub(r"\s*\(\d+[^)]*\)\s*$", "", weapons_mod.get(key)["name"]),
            "count": int(n), "unit": "", "kind": "ammunition", "shelf": "weapons",
            "fits": "", "state": "", "known": True,
            "line": (f"{int(n)} {weapons_mod.round_name(key, int(n))}, spent one a shot"
                     + (f" from the {weapons_mod.get(shooters[0])['name'].lower()}"
                        if shooters else "")),
            "acts": [],
            "note": ("Loosed from a launcher, never held: wield the "
                     + (weapons_mod.get(shooters[0])["name"].lower() if shooters
                        else f"launcher that shoots {fam or 'these'}")
                     + " and every shot spends one."),
        })

    # Armour and shields: carried in `goods`, and the ones being worn.
    for table, kind, attr, slot in ((ARMOUR, "armour", "armour", "armor"),
                                    (SHIELDS, "shield", "shield", "shield")):
        on = str(getattr(pc, attr, "none") or "none").strip().lower()
        # A made suit or shield being worn is its own row (the stock loop below, its
        # build's numbers and its Take off): the table key it is worn under ("leather")
        # is not a second suit. Measured in the leather final pass (2026-10-09): the worn
        # Crude Deer Leather Armour read twice, once as "Leather armour, worn, max Dex +6,
        # Take off" (the plain table row) and once as itself with no act at all. A plain
        # suit of the same key carried in the pack is still its own row, not worn.
        made_on = (pc.armour_record() if kind == "armour" else pc.shield_record())
        if made_on is not None:
            on = "none"
        stored = {goods.canonical(k): k for k in (pc.goods or {})
                  if goods.kind_of(k) == kind}
        keys = list(stored)
        if on != "none" and on not in keys:
            keys.append(on)
        for key in keys:
            if key not in table or key == "none":
                continue
            e = table[key]
            seen.add(key)
            seen.add(str(e["name"]).lower())
            seen.add(str(stored.get(key, key)).strip().lower())
            cost = armour_mod.change_cost(kind, key, off=key == on)
            acts, note = [], ""
            if key == on:
                if kind == "armour" and in_fight:
                    note = (f"Taking it off takes {cost['said']}: not in the middle of a "
                            f"fight. Only a shield comes off mid-fight.")
                else:
                    acts = [{"label": "Take off", "api": "/api/wear",
                             "body": {"item": key, "op": "take_off"}}]
            elif kind == "armour" and in_fight:
                note = (f"Putting it on takes {cost['said']}: not in the middle of a "
                        f"fight.")
            else:
                clash = armour_mod.hands_clash(pc, shield_key=key) if kind == "shield" else ""
                if clash:
                    note = clash
                else:
                    acts = [{"label": "Wear", "api": "/api/wear",
                             "body": {"item": key, "op": "wear"}}]
            rows.append({
                "id": f"{kind}:{key}", "key": key, "name": e["name"],
                "count": int((pc.goods or {}).get(stored.get(key, key), 0) or 0) or 1,
                "unit": "", "kind": kind, "shelf": "armour", "fits": slot,
                "state": "worn" if key == on else "", "line": "", "known": True,
                "armour": {"ac": e["ac"], "acp": e["acp"], "max_dex": e.get("max_dex"),
                           "weight": e.get("weight", ""), "asf": e.get("asf"),
                           "lb": e.get("lb"),
                           "proficient": armour_mod.proficient_with(pc, kind, key),
                           "takes": cost.get("said", "")},
                "acts": acts,
                "note": note,
            })

    # Whatever the fiction handed over: counted, described by the engine, and honest
    # about which of them it has rules for.
    for name, n in sorted((pc.goods or {}).items()):
        low = str(name).strip().lower()
        if low in seen or goods.kind_of(name) in ("armour", "shield"):
            continue
        seen.add(low)
        item = magic.get(low)
        slot = item.slot if item else ""
        kind = goods.kind_of(name)
        shelf = ("magic" if item else "weapons" if kind == "weapon"
                 else "consumables" if kind == "consumable" or low in _food_names()
                 else "valuables" if _VALUABLE.search(name) else "gear")
        on = worn.get(low, "")
        acts = by_name(name, slot) if slot and not on else []
        _, row = gear_mod.row_for(name)
        acts += _gear_acts(row, name)
        rows.append({
            "id": f"goods:{low}", "key": low, "name": name, "count": int(n or 0),
            "unit": goods.unit_for(name), "kind": kind, "shelf": shelf, "fits": slot,
            "state": "worn" if on else "", "line": goods.describe(name, int(n or 0)),
            "known": goods.known_item(name) is not None or item is not None or bool(row),
            "acts": acts, "note": (slot_full(slot) if slot and not on and not acts
                                   else _gear_note(row)),
        })

    # A counter's bought gear and the bench's jars.
    for _, s in sorted((pc.stock or {}).items(), key=lambda kv: kv[1].name.lower()):
        d = _stock_row(s)
        low = str(d["name"]).strip().lower()
        seen.add(low)
        item = magic.get(low) or magic.get(str(s.base).strip().lower())
        on = worn.get(low, "")
        slot = (d.get("slot") or "") if d.get("wearable") else (item.slot if item else "")
        acts = []
        # Drink, throw and coat only for a thing that is for that. `_stock_row` asks the
        # consumables planner, which answers "ok" for any jar with nothing harmful in it,
        # so a bought hooded lantern came up drinkable (measured 2026-09-30 on the
        # Equipment tab: "Hooded lantern ... Drink"). A maker's stated `how`, real effect
        # specs, or the consumables and magic shelves are what make a thing usable here.
        shelf = _shelf_of(s)
        usable = bool(d.get("how")) or bool(s.specs) or shelf in ("consumables", "magic")
        # Use: where it goes, chosen (the owner, 2026-10-02: "a use button for products
        # that lets you choose based on the ingredient/products tagged places"). One
        # button whose menu offers only the places this jar works and what it does in
        # each, and who it can go on; it replaces Drink, which is its "Drink it" line.
        menu = _use_menu(s, d["id"]) if usable and s.specs else []
        # A jar that only goes down the throat keeps its plain Drink button: a menu
        # whose one line is "Drink it" is a second click for nothing.
        if menu and len(menu) == 1 and menu[0]["route"] == "ingest":
            menu = []
        if menu:
            acts.append({"label": "Use", "api": "/api/use", "menu": menu,
                         "targets": _use_targets(pc),
                         "body": dict(menu[0]["body"])})
        no_target = ""
        for how, label in (("drink", "Drink"), ("throw", "Throw"), ("coat", "Coat")):
            if menu and how == "drink":
                continue
            if how == "throw":
                # Throw asks at whom, as Use asks where (`_throw_menu`): the engine
                # refuses a throw with no target, and the button posted none.
                if usable and _throwable(s, d, now):
                    at = _throw_menu(pc, s, d["id"])
                    if at:
                        acts.append({"label": label, "api": "/api/use", "menu": at,
                                     "body": dict(at[0]["body"])})
                    else:
                        no_target = ("Thrown, it needs somebody to throw it at; there is "
                                     "nobody here.")
                continue
            if usable and d.get(f"{how}able"):
                acts.append({"label": label, "api": "/api/use",
                             "body": {"item": d["id"], "how": how}})
        # A nation's map is read (rules/maps.py, `Engine._read_map`): ten minutes, and the
        # place maps know its towns from then on.
        from rules import maps as maps_mod

        if maps_mod.is_map(d["name"]):
            acts.append({"label": "Read", "api": "/api/use",
                         "body": {"item": d["id"], "how": "read"}})
        # A forged weapon is held, not worn (enchanting lane U1, seen live 2026-10-06): its
        # record's slot is "hands", so this row offered Wear, which wrote the +1 flaming
        # longsword into the gloves' slot as "worn" and left the rapier in hand; nothing on
        # the tab could draw it. Wield runs the engine's `wear` op, whose crafted path
        # (`_wear_crafted`) holds the record, the same door as every other Wield here.
        forged = forge_items_mod.record_of(s)
        held_weapon = forged is not None and str(forged.get("gear") or "weapon") == "weapon"
        if held_weapon:
            in_hand = str(pc.equipped or "").strip().lower() in {
                str(forged.get("id") or "").lower(), str(d["id"]).lower()}
            acts.append({"label": "Put away", "api": "/api/wear",
                         "body": {"item": "unarmed", "op": "wield"}} if in_hand else
                        {"label": "Wield", "api": "/api/wear",
                         "body": {"item": d["id"], "op": "wield"}})
        elif on and forged is not None and str(forged.get("gear") or "") in ("armour",
                                                                             "shield"):
            # A made suit or shield being worn comes off from its own row (the engine's
            # `take_off` finds it by its record's name); the plain table row that used to
            # carry the Take off is no longer drawn for it (above).
            if str(forged.get("gear")) == "armour" and in_fight:
                no_target = "Not in the middle of a fight: only a shield comes off mid-fight."
            else:
                acts.append({"label": "Take off", "api": "/api/wear",
                             "body": {"item": str(forged.get("name") or d["name"]),
                                      "op": "take_off"}})
        elif slot and not on:
            if d.get("wearable"):
                acts.append({"label": "Wear", "api": "/api/wear",
                             "body": {"item": d["id"]}})
            else:
                acts += by_name(d["name"], slot)
        acts += _power_acts(s, d, slot, bool(on), held_weapon)
        acts += _copy_acts(pc, s, d)
        # A finished wondrous item is used by its power, never drunk: on the magic shelf it
        # passed `usable`, and live (2026-10-30) a looted cloak of resistance and a bought
        # pot of war paint each offered "Drink".
        if isinstance(getattr(s, "magic", None), dict) and s.magic.get("powers"):
            acts = [a for a in acts if a["label"] not in ("Drink", "Throw", "Coat")]
        effects = [str(x) for x in (d.get("effects") or []) if x]
        # A magic layer is something the engine runs (lane U5's report, 2026-10-06: an
        # enchanted sword read "for show, no effect in play"). Its line is the item card's,
        # which says only what the owner knows (an unidentified item: "Magic, faint aura").
        rec = forged if forged is not None else None
        layered = bool(rec and magic_layer_mod.has_layer(rec)) or magic_layer_mod.has_layer(
            {"magic": getattr(s, "magic", None)})
        if layered and not effects:
            from rules import enchanter as enchanter_mod

            card = enchanter_mod.item_card(rec or {"magic": s.magic})
            effects = [str(card.get("summary") or "")] if not card.get("identified") else \
                [str(x) for x in (card.get("lines") or [])]
        # What a bought bedroll or tent does, from its gear row (content/rules/gear.json):
        # a counter's goods land here as jars with no specs, and every one of the owner's
        # nine read "for show, no effect in play" until 2026-10-01.
        # A forged weapon says what it is in the hand: its dice, crit and the forge's own
        # numbers, named by piece (`forge_items` labels them). Without this the row read "for
        # show, no effect in play, goes at the hands": the attacks list the tab reads holds
        # only the weapon in hand, and "hands" is the gloves' slot (the final pass,
        # 2026-10-06, on the Superior longsword waiting to be wielded).
        # Its magic is the item card's (18-tab-equipment draws it under the row), so the
        # card's lines are not said a second time in this one.
        if held_weapon:
            effects = _forged_weapon_line(forged)
        _, row = gear_mod.row_for(s.base)
        if row and not effects:
            effects = [str(row.get("does") or "")]
        if row:
            # A thing with a gear row is used the way its row says, never drunk: trail
            # rations are on the consumables shelf (the name says "rations") and
            # `consumables.plan` answers "ok" to drinking any jar with nothing harmful in
            # it, so they came up with a Drink button.
            acts = [a for a in acts if a["label"] not in ("Drink", "Throw", "Coat")]
        acts += _gear_acts(row, d["id"])
        note = slot_full(slot) if slot and not on and not held_weapon and not any(
            a["label"] == "Wear" for a in acts) else _gear_note(row)
        # Work In progress (rules/inprogress.py) is nobody's to wield, wear or use until it
        # is collected: the engine's doors ask `inprogress.held_back` and refuse, so the row
        # offered a Wield that could only fail. Seen in the final pass, 2026-10-06: the
        # longsword on the circle, two days from bound, read "Wield" on the Equipment tab
        # and the press answered "is still binding". The act goes; the reason is the note.
        if no_target and not note and not any(a.get("menu") and a["label"] == "Throw"
                                              for a in acts):
            note = no_target
        busy = inprogress_mod.held_back(s, now)
        if busy:
            acts = []
            note = f"The {d['name']} is {busy}."
        # A reagent an assay opened (plan §13.2) is the material, a pinch down: worked at
        # the bench, never drunk (`consumables.plan` refuses it). It read "for show, no
        # effect in play" with a Drink button until 2026-10-07.
        if consumables_mod.is_raw_reagent(s):
            cut = int((getattr(s, "record", None) or {}).get("cut") or 0)
            effects = [f"opened for an assay: {round((10 - cut) / 10, 1):g} of one left"]
            note = note or "A raw reagent: it is worked at the alchemy bench."
        # What using it does to whoever receives it that is harm, in the engine's words, for
        # each way this row offers to use it on somebody: drunk, or each place the Use menu
        # puts it. "poisons whoever drinks it" was said of alchemist's fire, which is thrown,
        # and of a sickening drawback, which is no poison (the bench-shell lane, 2026-10-07).
        # `.get`: a magic item's Use (`_power_acts`) has no menu of places.
        offered = ([m["route"] for a in acts if a["label"] == "Use"
                    for m in a.get("menu") or ()]
                   + (["ingest"] if any(a["label"] == "Drink" for a in acts) else []))
        harm = []
        for route in dict.fromkeys(offered):
            lines = consumables_mod.harm_lines(s, route)
            if lines:
                where = ("Harm to whoever drinks it" if route == "ingest" else
                         "Harm " + consumables_mod.ROUTE_USE[route][0].lower())
                harm.append(f"{where}: {'; '.join(lines)}")
        # A made suit or shield (the forge's or the leather bench's) says what it does when
        # worn: its build's own numbers on the base suit (`forge_items.armour_row`, the row
        # `Actor.armour_stats` reads once it is on). Measured live by leather lane U1,
        # 2026-10-08: a crafted Wolf Leather Armour read "for show, no effect in play,
        # goes at the armor" while wearing it set the armour slot and moved AC.
        crafted_armour = None
        if forged is not None and str(forged.get("gear") or "") in ("armour", "shield"):
            ckind, ckey = armour_mod.key_for(str(forged.get("base") or ""))
            table = ARMOUR if ckind == "armour" else SHIELDS if ckind == "shield" else {}
            if ckey in table:
                try:
                    arow = forge_items_mod.armour_row(table[ckey], pc._live_build(forged))
                except Exception:  # noqa: BLE001 - a row in words is never worth failing for
                    arow = None
                if arow is not None:
                    ccost = armour_mod.change_cost(ckind, ckey, off=bool(on))
                    crafted_armour = {
                        "ac": arow.get("ac", 0), "acp": arow.get("acp", 0),
                        "max_dex": arow.get("max_dex"), "weight": arow.get("weight", ""),
                        "asf": arow.get("asf"), "lb": arow.get("lb"),
                        "proficient": armour_mod.proficient_with(pc, ckind, ckey),
                        "takes": ccost.get("said", "")}
        rows.append({
            "id": f"stock:{d['id']}", "key": d["id"], "name": d["name"],
            "armour": crafted_armour,
            "count": int(d.get("count") or 0), "unit": goods.unit_for(d["name"]),
            # A forged weapon is a weapon, held in the hand (the slot filter's "hand"), not
            # a wearable at the gloves' slot its record's "hands" would name.
            "kind": "weapon" if held_weapon else "wearable" if slot else
                    "consumable" if d.get("how") or any(
                d.get(f"{h}able") for h in ("drink", "throw", "coat")) else "gear",
            "shelf": "weapons" if held_weapon else
                     "magic" if item and _shelf_of(s) == "gear" else _shelf_of(s),
            "fits": "hand" if held_weapon else slot,
            "state": "in hand" if held_weapon and any(a["label"] == "Put away" for a in acts)
                     else "worn" if on else "",
            "line": "; ".join(effects),
            "known": bool(effects) or bool(s.specs) or bool(item) or bool(row) or layered,
            # The harm in words, "" when using it hurts nobody it is used on.
            "harm": ". ".join(harm),
            "acts": acts,
            "note": note,
            "in_progress": bool(busy),
        })

    # A name written in a slot that is none of the above: worn, and recorded.
    for low, slot in worn.items():
        if low in seen or slot in ("armor", "shield"):
            continue
        name = next(str(w) for w in pc.slot_list(slot) if w and str(w).strip().lower() == low)
        item = magic.get(low)
        rows.append({
            "id": f"slot:{low}", "key": low, "name": name, "count": 1, "unit": "",
            "kind": "slot", "shelf": "magic" if item else "gear", "fits": slot,
            "state": "worn", "line": "", "known": item is not None,
            "acts": [], "note": "",
        })
    _trade_acts(pc, rows)
    return rows


def _trade_acts(pc, rows: list[dict]) -> None:
    """Judge its make and Mend, on the weapons, armour and shields carried — Craft's
    everyday uses (rules/tradecraft.py; the owner's option B, 2026-10-07), each through
    `/api/tradeskill`, which runs the engine's `judge` or `mend` op with the player's die.

    Mend is offered only on a thing that has taken damage and is not past it (the op's own
    questions, asked of the same functions: `tradecraft.damage_of`, `is_magic`), and the
    row says how hurt it is (`damage`) — a broken sword read like a whole one on this tab
    before."""
    from rules import tradecraft

    for r in rows:
        if r.get("kind") not in ("weapon", "armour", "shield") or r.get("in_progress"):
            continue
        name = str(r.get("name") or r.get("key") or "")
        # Their own list, beside `acts`: those are the wear and use doors a row's state
        # is drawn from (the first is the row's main button), and a look or a mend is
        # never the main thing a sword is for.
        r["trade_acts"] = [{"label": "Judge its make", "api": "/api/tradeskill",
                            "body": {"use": "judge", "item": name}}]
        obj = tradecraft.damage_of(pc, name) or tradecraft.damage_of(pc, str(r.get("key")))
        if obj is None or obj.hp >= obj.hp_max:
            continue
        state = ("ruined" if obj.destroyed else "broken" if obj.broken else "damaged")
        r["damage"] = f"{state}: {obj.hp} of {obj.hp_max} hit points"
        if not obj.destroyed and not tradecraft.is_magic(pc, name):
            r["trade_acts"].append({"label": "Mend", "api": "/api/tradeskill",
                                    "body": {"use": "mend", "item": name}})


WRITING_MAX_CHARS = 4000


def _writings_state(c) -> dict:
    """`scene.writings`: what has been written, newest last, and whether the pack holds
    what writing takes (`gear.can_write`), with the reason when it does not."""
    from rules import gear as gear_mod

    pc = c.scene.pc()
    can, why = gear_mod.can_write(pc) if pc is not None else (False, "")
    return {"pages": [dict(w) for w in c.scene.writings], "can_write": can, "why": why}


def _map_lines(c) -> tuple[str, list[str]]:
    """A drawn map, in words: the places stood in and the ways out of each, as the
    fog-of-war chart knows them right now (`places_found.chart`) — the engine's own
    graph, never the model's. (title, lines)."""
    from . import places_found

    chart = places_found.chart(c.engine(), c.world) or {}
    names = {n["id"]: n["name"] for n in chart.get("nodes") or ()}
    lines = []
    for n in chart.get("nodes") or ():
        if not n.get("visited"):
            continue
        ways = []
        for e in chart.get("edges") or ():
            if e["from"] == n["id"] and e["to"] in names:
                ways.append(f"{names[e['to']]} ({e['time_words']})" if e.get("time_words")
                            else names[e["to"]])
        for r in chart.get("roads") or ():
            if r["from"] == n["id"]:
                ways.append(f"the road to {r['name']}")
        lines.append(f"{n['name']}{' (here)' if n.get('current') else ''}: "
                     + (", ".join(ways) if ways else "no way out known"))
    where = str(chart.get("where") or "") or "where you have been"
    return f"Map of {where}", lines


@require_POST
def write(request):
    """Write a note or draw a map, with ink and paper (the owner, 2026-10-01: "ink and
    paper allow me to write notes or draw maps using ink and paper").

    A player action on their own property, so straight to the scene like `/api/slots`:
    nothing for a model to decide. Refused, with the reason, when the pack holds no ink
    and paper (`gear.can_write`, the gear row's `writes`). A note is the player's words,
    kept as written; a map is the engine's chart of the places stood in and the ways
    between, as they are known at the moment it is drawn. Neither reaches the narrator.
    """
    from rules import gear as gear_mod

    body = read_body(request)
    c = campaign_mod.current()
    pc = c.scene.pc()
    refusal = _cannot_act(pc, "write")
    if refusal:
        return refusal
    can, why = gear_mod.can_write(pc)
    if not can:
        return JsonResponse({"error": why}, status=400)
    kind = str(body.get("kind") or "note").strip().lower()
    page = {"kind": kind, "clock": int(c.scene.clock_minutes or 0), "at": str(c.scene.at or "")}
    if kind == "map":
        title, lines = _map_lines(c)
        if not lines:
            return JsonResponse({"error": "There is nothing to draw yet: no place has been "
                                          "stood in."}, status=400)
        page.update(title=str(body.get("title") or "").strip()[:120] or title, lines=lines)
    elif kind == "note":
        text = str(body.get("text") or "").strip()
        if not text:
            return JsonResponse({"error": "Write something first."}, status=400)
        page.update(title=str(body.get("title") or "").strip()[:120],
                    text=text[:WRITING_MAX_CHARS])
    else:
        return JsonResponse({"error": "A page is a note or a map."}, status=400)
    try:
        page["where"] = c.engine().here().name
    except Exception:
        logging.getLogger(__name__).exception("a written page could not name where it was written")
        page["where"] = ""
    c.scene.writings.append(page)
    c.save()
    return JsonResponse({"ok": True, "writings": _writings_state(c)})


def _gear_acts(row: dict | None, item_id: str) -> list[dict]:
    """The Equipment row's buttons a gear row earns, through `/api/use`: Eat for food
    (the `eat` op with the item named), Drink for drink (`drink`, item named) and Fill
    for an empty vessel (`drink` with fill). Nothing else a row says is a button: a
    bedroll and a tent do their work when you sleep, a backpack while you carry it.
    Drink and Fill came 2026-11-18 (owner bug list item 17): the waterskin had no button
    anywhere, so the only way to drink it was a jar door that wasted it."""
    acts = []
    for verb, label in (("eat", "Eat"), ("drink", "Drink"), ("fills", "Fill")):
        if row and row.get(verb):
            acts.append({"label": label, "api": "/api/use",
                         "body": {"item": item_id,
                                  "how": "fill" if verb == "fills" else verb}})
    return acts


def _gear_note(row: dict | None) -> str:
    """Where a gear row's effect happens, when it is not a button on this row."""
    if not row:
        return ""
    if row.get("writes"):
        return "Write a note or draw a map from the Journal tab."
    if row.get("camp") or "gear.bedding" in (row.get("tags") or ()):
        return "Works when you sleep out on the ground."
    return ""


@require_POST
def slots(request):
    """Add, remove or fill a body slot.

    Editing the sheet is not a GM intent — nobody rolls for putting a ring on — so it
    goes straight to the character rather than through the engine.
    """
    from rules.sheet import IllegalSheet

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)

    body = read_body(request)
    action = str(body.get("action", "")).strip().lower()
    key = str(body.get("slot", "")).strip().lower()

    try:
        if action == "add":
            pc.add_slot(key)
        elif action == "remove":
            pc.remove_slot(key, read_int(body, "index", -1))
        elif action == "set":
            pc.set_slot(key, read_int(body, "index", -1), body.get("item"))
        else:
            return JsonResponse(
                {"error": "action must be add, remove or set"}, status=400
            )
    except KeyError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except IllegalSheet as exc:
        return JsonResponse({"error": str(exc)}, status=409)

    c.save()
    return JsonResponse(_sheet_payload(pc))


@require_GET
def manual(request):
    """The manual, for the person who installed the exe rather than the repository.

    Served from inside the app for the same reason the licence is: this ships as a single
    executable, and a document sitting in a GitHub repository the player never opens is
    not a manual they have. It is the only copy — a second one in the repo would drift
    from this within a month, which is CLAUDE.md's "grep for every copy of it" applied
    before there is a second copy to grep for. `README.md` links here rather than
    repeating any of it.

    **Every count on the page is read from the catalogue that holds it.** The README this
    was written alongside had claimed for months that character creation, combat, attacks
    of opportunity, the world-state agent and packaging were "deliberately not built yet",
    long after all five shipped. A manual that lists features from memory is the first
    document in a project to become a lie, so this one cannot: if a class is added the
    number moves, and if the spells fail to load the page fails loudly rather than
    quoting a number nobody checked.
    """
    from pathlib import Path

    from django.conf import settings as dj_settings

    from pathfindergm import version
    from rules import (backgrounds, bestiary, classes, feats, places, races, schemes,
                       spells)

    from . import library, preflight
    from .craft_views import DISCIPLINES

    wanted = preflight.needs()
    shipped = [w.name for w in library.worlds() if w.shipped]
    return render(request, "play/manual.html", {
        "build": version.build(),
        "models": [{
            "model": n.model,
            "size": preflight.gb(n.bytes_estimate),
            # The jobs in the words the settings page uses for them, not the role ids.
            "roles": ", ".join(_ROLE_WORDS.get(r, r) for r in n.roles),
            "required": n.required,
        } for n in wanted],
        "total_download": preflight.gb(sum(n.bytes_estimate for n in wanted)),
        "disk_wanted": preflight.gb(sum(n.bytes_estimate for n in wanted)
                                    + preflight.DISK_HEADROOM),
        "shipped_worlds": _and_list(shipped),
        # The verb agrees with however many worlds the build actually ships, which is
        # one today and is a number, not a constant.
        "shipped_verb": "ships" if len(shipped) == 1 else "ship",
        "classes": len(classes.all_classes()),
        "races": len(races.all_races()),
        "backgrounds": len(backgrounds.catalogue()),
        "quests": len(schemes.all_schemes()),
        # Read from the table that holds them, like every other number on this page.
        "keepers": len(places.STAFFED),
        "feats": f"{len(feats.all_feats()):,}",
        "spells": f"{len(spells.all_spells()):,}",
        "creatures": f"{len(bestiary.everything()):,}",
        "disciplines": _and_list([d["name"] for d in DISCIPLINES]),
        "data_dir": Path(dj_settings.CAMPAIGN_DIR).parent,
    })


# The four jobs, in the words a player would use. `modelcfg.ROLES` carries the long
# explanation for the settings page; the manual wants the short name.
_ROLE_WORDS = {"narrator": "writes the scene", "prose": "says what the dice did",
               "watcher": "watches the world", "fallback": "backup narrator"}


def _and_list(names: list[str]) -> str:
    """"a", "a and b", "a, b and c" — so the prose reads whatever the catalogue holds."""
    names = [str(n) for n in names if n]
    if not names:
        return "nothing"
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


@require_GET
def licence(request):
    """The Open Game Licence, verbatim.

    Section 10: "You MUST include a copy of this License with every copy of the Open Game
    Content You Distribute." This app ships as a single executable, so the licence has to
    be reachable from inside it rather than sitting beside the source — served as plain
    text so nothing can reflow or truncate it on the way to the reader.

    Read off `resource_root()` rather than `__file__`, because under PyInstaller `__file__`
    points inside the bundle and says nothing about where the app was installed.
    """
    from django.http import HttpResponse, HttpResponseNotFound

    from pathfindergm.paths import resource_root

    path = resource_root() / "OGL.txt"
    if not path.is_file():
        # Loud rather than blank: a build that lost the licence is one that must not be
        # distributed, and an empty page would look like a styling bug.
        return HttpResponseNotFound(
            "OGL.txt is missing from this build. The Open Game Licence must ship with "
            "any copy of the Open Game Content — see OGL-NOTICE.md.",
            content_type="text/plain; charset=utf-8",
        )
    return HttpResponse(path.read_text(encoding="utf-8"),
                        content_type="text/plain; charset=utf-8")


@require_POST
def level_up(request):
    """Take the next level, and say exactly what it was worth.

    The hit points are rolled through the campaign's own dice so the number lands in
    the turn log with every other roll the app makes — a level that quietly added seven
    hit points would be the one figure on the sheet nobody could account for.
    """
    from rules import leveling

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "nobody is being played"}, status=409)

    # The favoured class bonus this level is taken as (CRB p.31): the Class tab's choice,
    # sent with the button; a body without one takes the default (`creation.
    # FAVOURED_DEFAULT`), as the forge does.
    favoured = str(read_body(request).get("favoured") or "").strip().lower() or None
    result = leveling.level_up(pc, dice=c.engine().dice, favoured=favoured)
    if not result.get("ok"):
        return JsonResponse({"error": result.get("why", "cannot level")}, status=409)

    per_die = result.get("faces") or []
    con_said = (f" {result['con']:+d} Con" + (f" on each of {len(per_die)} Hit Dice"
                                             if len(per_die) > 1 else "")
                if result['con'] else "")
    bits = [f"{pc.name} reaches level {result['level']}.",
            f"Hit points: rolled {result.get('hit_dice') or ''} "
            f"{'+'.join(str(f) for f in per_die) or result['rolled']}{con_said}"
            + (" +1 favoured class" if result.get("favoured") == "hp" else "")
            + f" = {result['hp']} ({pc.hp}/{pc.hp_max})."]
    if result.get("favoured") == "skill":
        bits.append("Favoured class: +1 skill rank.")
    if result["grants"]:
        bits.append("Gains: " + ", ".join(result["grants"]) + ".")
    # An animal companion grows with the level it is bound to. `sync` ran only when a
    # campaign was loaded, so a druid's wolf stayed at 2 Hit Dice from 1st to 7th until
    # the next reload (audit D6: EDL 1, 13 hp live; EDL 7, 51 hp after dropping the
    # cached campaign). Said on the same line, so the player sees the wolf grow.
    from rules import animal_companion

    grew = animal_companion.sync(c.scene)
    if grew:
        bits.append(" ".join(grew))
        result["companions"] = grew
    c.transcript.append({"who": "gm", "text": " ".join(bits), "kind": "consequence"})
    # The row the docstring above has always promised and nothing wrote until 2026-10-01:
    # the level, the roll and what it granted — and the Journal's history reads it.
    c.turn_log.append(history_mod.stamp(c, {
        "kind": "level-up", "level": int(result["level"]), "rolled": result.get("rolled"),
        "hp": result.get("hp"), "grants": list(result.get("grants") or [])}))
    if c.character_id:
        roster.record(c.character_id, pc)
    c.save()
    return JsonResponse({**_state(c), "levelled": result})


@require_GET
def level_feat_menu(request):
    """The feats this character may take for what their levels owe: `?pool=feats|bonus`.

    The forge's list (`creation.feat_rows`) asked of the living character — open ones
    first, the shut ones with the missing prerequisite named — narrowed for a class's
    bonus feats to what they may be (a fighter's combat feats).
    """
    from rules import leveling

    pc = campaign_mod.current().scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    pool = str(request.GET.get("pool") or "feats").strip().lower()
    if pool not in ("feats", "bonus"):
        return JsonResponse({"error": "pool is 'feats' or 'bonus'"}, status=400)
    return JsonResponse(leveling.feat_menu(pc, pool))


@require_POST
def level_take_feats(request):
    """Take owed feats: `{"pool": "feats"|"bonus", "feats": [id | {"id", "target"}]}`.

    The server is the rule — owed, qualified for, not already held, inside a class's
    bonus-feat list — every reason refused at once and nothing written unless all pass.
    """
    from rules import leveling

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    body = read_body(request)
    wanted = body.get("feats")
    if not isinstance(wanted, list):
        return JsonResponse({"error": "send the chosen feats as a list"}, status=400)
    pool = str(body.get("pool") or "feats").strip().lower()
    added, problems = leveling.take_feats(pc, wanted, pool)
    if problems:
        return JsonResponse({"error": " ".join(problems), "problems": problems},
                            status=400)
    c.transcript.append({"who": "gm", "kind": "consequence",
                         "text": f"{pc.name} takes {', '.join(a.title() for a in added)}"
                                 f"{' as a bonus feat' if pool == 'bonus' else ''}."})
    if c.character_id:
        roster.record(c.character_id, pc)
    c.save()
    return JsonResponse({**_sheet_now(pc), "taken": added})


@require_POST
def level_take_points(request):
    """Place owed ability points: `{"points": {"str": 1, "con": 1}}`.

    Through `Actor.grow_ability`, so a Constitution point pays every Hit Die already
    earned. Both of a house rule's points may land on one score.
    """
    from rules import leveling

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    body = read_body(request)
    changes, problems = leveling.take_points(pc, body.get("points"))
    if problems:
        return JsonResponse({"error": " ".join(problems), "problems": problems},
                            status=400)
    said = ", ".join(f"{ch['ability'].title()} +{ch['amount']} (now {ch['score']})"
                     for ch in changes)
    hp = sum(ch["hp_change"] for ch in changes)
    c.transcript.append({"who": "gm", "kind": "consequence",
                         "text": f"{pc.name}: {said}."
                                 + (f" {hp:+d} hit points." if hp else "")})
    if c.character_id:
        roster.record(c.character_id, pc)
    c.save()
    return JsonResponse({**_sheet_now(pc), "raised": changes})


def _level_write(c, pc, said: str):
    """The tail every level-pick endpoint shares: the line in the transcript, the roster
    copy, the save."""
    c.transcript.append({"who": "gm", "kind": "consequence", "text": said})
    if c.character_id:
        roster.record(c.character_id, pc)
    c.save()


@require_POST
def level_take_skills(request):
    """Place owed skill ranks: `{"ranks": {"perception": 2, "stealth": 1}}`.

    Audit D1: nothing owed, offered or wrote a skill rank after the forge, so a
    20th-level barbarian had 5 against the book's 100. What is owed is the budget less
    the ranks held (`leveling.skill_ranks`); no skill above the character's level.
    """
    from rules import leveling

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    body = read_body(request)
    placed, problems = leveling.take_ranks(pc, body.get("ranks"))
    if problems:
        return JsonResponse({"error": " ".join(problems), "problems": problems},
                            status=400)
    _level_write(c, pc, f"{pc.name} trains: " + ", ".join(
        f"{k.title()} to {v} rank{'s' if v != 1 else ''}" for k, v in placed.items()) + ".")
    return JsonResponse({**_sheet_now(pc), "placed": placed})


@require_GET
def level_choice_menu(request):
    """One owed class choice's options and entries: `?choice=rage power`."""
    from rules import classes as classes_mod

    pc = campaign_mod.current().scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    menu = classes_mod.choice_menu(pc, str(request.GET.get("choice") or ""))
    if not menu:
        return JsonResponse({"error": f"{pc.char_class} makes no choice called "
                                      f"{request.GET.get('choice')!r}"}, status=404)
    return JsonResponse(menu)


@require_POST
def level_take_choice(request):
    """Answer an owed class choice: `{"choice": "bloodline", "picks": [{"pick":
    "draconic", "variant": "red"}]}`, or `"option"` with `"pick"` (an animal) or
    `"domains"`. Every reason refused at once, nothing written unless all pass
    (`classes.take_choice`). A companion chosen here arrives at once.
    """
    from rules import animal_companion, classes as classes_mod

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    body = read_body(request)
    which = str(body.get("choice") or "")
    taken, problems = classes_mod.take_choice(pc, which, body)
    if problems:
        return JsonResponse({"error": " ".join(problems), "problems": problems},
                            status=400)
    title = classes_mod.choice(pc.char_class or "", which).get("name") or which
    said = f"{pc.name}, {title.lower()}: {', '.join(taken)}."
    came = animal_companion.arrive_with(c.scene, pc)
    if came is not None:
        said += f" {came.name} joins {pc.name}."
    pc.rebuild_pools()
    _level_write(c, pc, said)
    return JsonResponse({**_sheet_now(pc), "taken": taken})


@require_POST
def level_take_path(request):
    """Follow Blood Bending's second path once its track opens: `{"path": "..."}`
    (audit D8 — nothing offered Path B after the forge)."""
    from rules import leveling

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    path, problems = leveling.take_path(pc, read_body(request).get("path"))
    if problems:
        return JsonResponse({"error": " ".join(problems), "problems": problems},
                            status=400)
    pc.rebuild_pools()
    _level_write(c, pc, f"{pc.name} follows a second path: {path} (Path B).")
    return JsonResponse({**_sheet_now(pc), "path": path})


@require_GET
def feat_search(request):
    """Browse the feat index, ranked by whether this character can actually take it.

    Three buckets rather than a flat list, because "you qualify", "you are short by two
    points of Strength" and "this one asks for something the sheet cannot check" are three
    different answers and collapsing them loses the only useful part.
    """
    from rules import feats as feats_mod

    pc = campaign_mod.current().scene.pc()
    found = feats_mod.search(
        text=request.GET.get("q", ""),
        kind=request.GET.get("type", ""),
        source=request.GET.get("source", ""),
        tag=request.GET.get("tag", ""),
        # `read_int`, not `int()`: "?limit=many" was a 500 (2026-09-25).
        limit=read_int(request.GET, "limit", 60, lo=1, hi=500),
    )

    out = []
    for feat in found:
        row = feat.as_dict()
        if pc is not None:
            verdict = feats_mod.meets(pc, feat)
            row["qualifies"] = verdict["ok"]
            row["unmet"] = verdict["unmet"]
            row["unknown"] = verdict["unknown"]
            row["held"] = feat.id in feats_mod._held(pc)
        out.append(row)

    return JsonResponse({
        "feats": out,
        "counts": feats_mod.meta().get("counts", {}),
        "licence": feats_mod.meta().get("licence", ""),
    })


@require_POST
def prepare_spells(request):
    """Prepare, unprepare, or add a spell to the book.

    Preparing is not a GM intent — nobody rolls for choosing what to memorise over
    breakfast — so it goes straight to the character, the same way body slots do.

    The refusals here are the same set `_check_cast` uses, applied a step earlier. Letting
    a wizard prepare a spell they cannot cast would put it on the sheet looking available
    and fail only when they reached for it in a fight.
    """
    from rules import casting, spells as spells_mod

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    if not casting.is_caster(pc):
        return JsonResponse({"error": f"{pc.name} does not cast spells"}, status=400)

    body = read_body(request)
    action = str(body.get("action", "prepare")).strip().lower()
    spell_id = str(body.get("spell", "")).strip().lower()
    count = read_int(body, "count", 1, lo=1)
    # `slot`: "domain" or "school" prepares into the slot only those spells may hold (a
    # cleric's domain slot, a specialist's school slot: `casting.special_slots`), kept
    # under "domain:<id>" in `prepared`. Until 2026-10-05 the domain slot was shown and
    # nothing could be prepared into it.
    slot = str(body.get("slot", "") or "").strip().lower()
    if slot and slot not in casting.SPECIAL_SLOTS:
        return JsonResponse({"error": f"slot must be one of "
                                      f"{', '.join(casting.SPECIAL_SLOTS)}"}, status=400)

    # A metamagic copy's own key ("fireball+empower-spell") names the spell and its feats.
    spell_id, keyed_meta = casting.split_metamagic_key(spell_id)
    try:
        spell = spells_mod.get(spell_id)
    except KeyError:
        return JsonResponse({"error": f"no spell {spell_id!r}"}, status=404)
    if slot and action in ("prepare", "unprepare"):
        key = casting.special_key(slot, spell.id)
        if action == "prepare":
            refused = casting.special_refusal(pc, slot, spell)
            if refused:
                return JsonResponse({"error": refused, "spell": spell.id, "slot": slot},
                                    status=409)
            casting.prepare(pc, key, 1)
        else:
            casting.unprepare(pc, key, count)
        c.save()
        return JsonResponse(_sheet_now(pc))

    level = casting.spell_level_for(pc, spell)
    # `metamagic`: the feats a prepared caster fixes on this copy (rules/metamagic.py),
    # held as its own prepared key in the slot of the raised level — "a wizard must
    # prepare the spell with the feat applied" (CRB, Metamagic Feats).
    from rules import metamagic

    meta = sorted(set(metamagic.chosen(body)) | set(keyed_meta))
    if meta and action in ("prepare", "unprepare") and level is not None:
        key = casting.metamagic_key(spell.id, meta)
        if action == "prepare":
            at = level + metamagic.levels(pc, meta)
            why = (metamagic.refusal(pc, spell, meta, spontaneous=False)
                   or ("a cantrip with metamagic is not supported yet."
                       if casting.at_will(level) else "")
                   or (f"that takes a level {at} slot, and {pc.name} reaches level "
                       f"{casting.highest_spell_level(pc)}."
                       if at > casting.highest_spell_level(pc) else "")
                   or ("" if casting.knows(pc, spell) else
                       f"{spell.name} is not in {pc.name}'s spellbook.")
                   or casting.prepare_refusal(pc, at, count))
            if why:
                return JsonResponse({"error": why, "level": at, "spell": spell.id},
                                    status=409)
            casting.prepare(pc, key, count)
        else:
            casting.unprepare(pc, key, count)
        casting.remember_loadout(pc)
        c.save()
        return JsonResponse(_sheet_now(pc))
    if action in ("prepare", "learn"):
        if level is None:
            return JsonResponse(
                {"error": f"{spell.name} is not on the "
                          f"{casting.caster_data(pc).get('list', 'caster')} list"},
                status=400)
        if level > casting.highest_spell_level(pc):
            return JsonResponse(
                {"error": f"{spell.name} is level {level}; {pc.name} reaches level "
                          f"{casting.highest_spell_level(pc)}"}, status=400)
        if not casting.can_cast_level(pc, level):
            ability = casting.casting_ability(pc)
            return JsonResponse(
                {"error": f"a level {level} spell needs {ability.title()} "
                          f"{10 + level}"}, status=400)

    if action == "learn" and casting.learning(pc)["kind"] == "known":
        # A repertoire is bounded by its Spells Known table, and the tab's Learn button
        # took any castable spell with no count at all — D&D Beyond's "I was able to add
        # every first level spell" bug. Through the same check the level-up picker uses.
        added, problems = casting.learn(pc, [spell.id])
        if problems:
            return JsonResponse({"error": " ".join(problems), "problems": problems,
                                 "spell": spell.id}, status=400)
    elif action == "learn":
        if spell.id not in pc.spellbook:
            pc.spellbook.append(spell.id)
    elif action == "forget":
        pc.spellbook = [s for s in pc.spellbook if s != spell.id]
        casting.unprepare(pc, spell.id, 99)
    elif action == "prepare":
        if not casting.knows(pc, spell):
            return JsonResponse(
                {"error": f"{spell.name} is not in {pc.name}'s spellbook"}, status=400)
        if not casting.on_class_list(pc, spell):
            # A domain spell off the class list (a Fire cleric's fireball) is reachable,
            # and only through its domain slot.
            return JsonResponse(
                {"error": f"{spell.name} is not a {casting.caster_data(pc).get('list')} "
                          f"spell; it goes in a domain slot.", "slot": "domain",
                 "spell": spell.id}, status=409)
        # Counted against the OPEN slots of that level (`casting.open_slots`): the ones
        # not spent today, less what is already prepared. A wizard cannot memorise five
        # fireballs into two slots, and cannot refill a slot spent today before a rest
        # (CRB, "Preparing Wizard Spells"). This read slots-per-day minus held until
        # 2026-09-29, and let Ysolde prepare Burning Hands again into the slot her cast
        # had just spent. The refusal is the sentence the Spells tab shows beside the
        # disabled button, in plain words, with `level` so the page can place it.
        refused = casting.prepare_refusal(pc, level, count, spell=spell)
        if refused:
            return JsonResponse({"error": refused, "level": level,
                                 "spell": spell.id}, status=409)
        casting.prepare(pc, spell.id, count)
    elif action == "unprepare":
        casting.unprepare(pc, spell.id, count)
    else:
        return JsonResponse(
            {"error": "action must be learn, forget, prepare or unprepare"}, status=400)
    # What the player chose is what the mornings refill (`casting.ensure_prepared`).
    if action in ("prepare", "unprepare", "forget"):
        casting.remember_loadout(pc)

    c.save()
    return JsonResponse(_sheet_now(pc))


@require_GET
def learnable_spells(request):
    """The spells this caster may write in for the levels they have gained.

    The owner, 2026-10-01: "leveled up as a wizard and did not choose new spells". The
    sheet carries only the count (`spells.to_learn`); the candidates come here when the
    picker opens, because a wizard's whole castable list runs to hundreds.
    """
    from rules import casting

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    return JsonResponse({
        "to_learn": casting.learning(pc),
        "spells": [{"id": sp.id, "name": sp.name, "level": lvl, "school": sp.school,
                    "range": sp.range, "duration": sp.duration,
                    "save": sp.saving_throw, "line": sp.line}
                   for lvl, sp in casting.learnable(pc)],
    })


@require_POST
def copy_spell(request):
    """A wizard copies a scroll into the spellbook (`spellitems.copy_plan` /
    `resolve_copy`): POST `{"item": <stock id>}`. An hour of study and the writing pass on
    the clock, the Spellcraft check is rolled on the table's die (visible to the player),
    and the writing's cost is paid only for a spell written. Out of a fight only."""
    from rules import spellitems
    from rules.dice import Modifier

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "nobody is being played"}, status=409)
    if c.scene.in_encounter:
        return JsonResponse({"error": "Not in the middle of a fight: copying a spell takes "
                                      "hours of quiet."}, status=409)
    if c.scene.awaiting:
        return JsonResponse({"error": "There is a roll waiting on you."}, status=409)
    refusal = _cannot_act(pc, "copy a spell")
    if refusal:
        return refusal
    key = str(read_body(request).get("item") or "")
    st = (pc.stock or {}).get(key)
    if st is None:
        return JsonResponse({"error": "That scroll is not in your pack."}, status=409)
    now = int(c.scene.clock_minutes or 0)
    plan = spellitems.copy_plan(pc, st, clock=now)
    if plan["refused"]:
        return JsonResponse({"error": " ".join(plan["refused"])}, status=409)
    from rules import goods

    if goods.in_copper(pc.purse) < int(round(plan["cost_gp"] * 100)):
        return JsonResponse({"error": f"Writing it costs {plan['cost_gp']:g} gp in inks, and "
                                      f"you cannot pay it."}, status=409)
    from rules import spells as spells_mod

    name = spells_mod.get(plan["spell"]).name
    mods = list(pc.skill_modifiers("spellcraft")) + [
        Modifier(t["value"], t["label"]) for t in plan["bonus_terms"]]
    roll = c.engine().dice.d20(mods, label=f"Spellcraft: copy {name} (DC {plan['dc']})",
                               visibility="player")
    got = spellitems.resolve_copy(pc, key, roll.total, clock=now)
    c.scene.advance(int(plan["minutes"]))
    if got["success"]:
        tell = (f"{pc.name} studies the {st.name} and writes {name} into the spellbook. The "
                f"scroll's writing fades from the vellum as the last line dries.")
    else:
        tell = (f"{pc.name} studies the {st.name}, but {name} will not come clear. The "
                f"scroll is untouched; another try must wait a week.")
    c.transcript.append({"who": "gm", "kind": "consequence", "text": tell})
    if c.character_id:
        roster.record(c.character_id, pc)
    c.save()
    return JsonResponse({"ok": True, "tell": tell, "copied": got["success"],
                         "roll": roll.as_dict(), "sheet": _sheet_payload(pc)})


@require_POST
def learn_spells(request):
    """Write the chosen owed spells into the book: `{"spells": [ids]}`.

    The server is the rule: class list, a level castable when the pick was earned, not
    already in the book, no more than owed — every reason refused at once, with the fix
    named, and nothing written unless all of them pass.
    """
    from rules import casting

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    body = read_body(request)
    wanted = body.get("spells")
    if not isinstance(wanted, list):
        return JsonResponse({"error": "send the chosen spells as a list of ids"},
                            status=400)
    added, problems = casting.learn(pc, wanted)
    if problems:
        return JsonResponse({"error": " ".join(problems), "problems": problems},
                            status=400)
    from rules import spells as spells_mod

    names = [spells_mod.get(sid).name for sid in added]
    c.transcript.append({"who": "gm", "kind": "consequence",
                         "text": f"{pc.name} writes {', '.join(names)} into the "
                                 f"spellbook."})
    if c.character_id:
        roster.record(c.character_id, pc)
    c.save()
    return JsonResponse({**_sheet_now(pc), "learned": added})


def swap_spell(request):
    """Exchange one known spell for another of its level: POST `{"old": id, "new": id or
    name}`; GET lists what may be learned instead, by level.

    The audit's D10 (docs/class-audit.md): a sorcerer may do it at 4th and every even
    level, a bard at 5th and every third — and nothing could. One exchange per such level,
    offered until used (`casting.swaps`); the server is the rule (`casting.swap_problems`)
    and nothing is written unless every check passes.
    """
    from rules import casting, spells as spells_mod

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "no character"}, status=404)
    if request.method == "GET":
        known = set(pc.spellbook) | set(casting.granted_known(pc))
        wanted = str(casting.caster_data(pc).get("list") or "")
        levels = {casting.level_on_list(spells_mod.all_spells().get(s), wanted)
                  for s in pc.spellbook} - {None}
        return JsonResponse({"swaps": casting.swaps(pc), "new": [
            {"id": sp.id, "name": sp.name, "level": casting.level_on_list(sp, wanted)}
            for sp in sorted(spells_mod.all_spells().values(), key=lambda s: s.name)
            if casting.level_on_list(sp, wanted) in levels and sp.id not in known]})
    if request.method != "POST":
        return JsonResponse({"error": "GET or POST"}, status=405)
    body = read_body(request)
    old_id = str(body.get("old", "")).strip().lower()
    new_id = str(body.get("new", "")).strip().lower()
    if new_id and new_id not in spells_mod.all_spells():
        named = casting.spell_named(new_id.replace("-", " "))
        new_id = named.id if named is not None else new_id
    ok, problems = casting.swap(pc, old_id, new_id)
    if not ok:
        return JsonResponse({"error": " ".join(problems), "problems": problems},
                            status=400)
    old, new = spells_mod.get(old_id), spells_mod.get(new_id)
    c.transcript.append({"who": "gm", "kind": "consequence",
                         "text": f"{pc.name} lets {old.name} go and learns {new.name} "
                                 f"in its place."})
    if c.character_id:
        roster.record(c.character_id, pc)
    c.save()
    return JsonResponse(_sheet_now(pc))


# What the Continue button sends. Written as an instruction to the GM rather than as
# something the character does, because the whole point is that the player is *not*
# acting: a turn that put "I wait" in the box would have the character stand there while
# the question they just asked went on not being answered.
#
# One definition, in `gm/prompts.py` beside the examples that teach it. It was written
# out again here, and the prose call now recognises this exact string to swap in
# Continue's own demonstrations — two copies of a string that has to match byte for
# byte is how the stale one ships (CLAUDE.md, "when you fix a rule, grep for every
# copy of it").
CARRY_ON = prompts.CARRY_ON


@require_POST
def say(request):
    """A player turn: GM call 1, validation, resolution."""
    c = campaign_mod.current()
    if c.scene.awaiting:
        return JsonResponse(
            {"error": "There is a roll waiting on you."}, status=409
        )
    # The watcher's pending work applies before the turn is read, so "I loot the
    # watchman" finds whatever the watcher slipped into his coat while the player was
    # typing — the garnish rides out with everything else `_op_loot` moves.
    watcher.drain(c)

    body = read_body(request)
    text = (body.get("text") or "").strip()

    # Continue: the player is not acting, and is asking the scene to go on without them.
    # It exists because a turn can stop with nothing to answer — the GM narrated the
    # character asking the guildhand a question and then ended the beat, so there was no
    # reply and nothing to type that was not an action the player did not want to take.
    # The line is written here rather than typed into the box, so it cannot be mistaken
    # for a declaration and cannot be refused by the check below.
    carry_on = bool(body.get("carry_on"))
    # A spell chosen from the Spells button rides as an attachment beside the words
    # (design F §4.4, item 21.1): validated here, stored on the player's beat and the
    # turn log, and not acted on in Phase 1 — Lane E makes the engine read it.
    attached, bad = _read_attachments(c, body, text, carry_on)
    if bad:
        return JsonResponse({"error": bad}, status=400)
    typed = bool(text)
    # A place from the "From here" row (I6): its own door below, after the checks every
    # turn passes. Sent with no words (or only the row's own go line) it is "I go to the
    # market." and no chip, since the line already says it; with words of the player's,
    # the words are theirs and the chip is drawn on the beat (`_the_way_there`).
    place = next((a for a in attached if a.get("kind") == "place"), None)
    if place is not None:
        if not text or _norm_line(text) == _norm_line(_go_line(place["name"])):
            text = _go_line(place["name"])
            typed = False
    elif not text and attached:
        # A chip and nothing else is a turn: the player means the spell.
        text = f"I cast {attached[0]['name']}."
    if carry_on:
        text = CARRY_ON
    if not text:
        return JsonResponse({"error": "say something"}, status=400)
    # The GM is told the whole instruction; the player sees the button they pressed.
    # Printing the instruction back as though they had typed it would put words in
    # their mouth on the one turn whose entire point is that they said nothing.
    shown = "…" if carry_on else text

    # The author's own hand, and it goes BEFORE the reaching-across-the-table check
    # below — which exists to refuse exactly the sentences a cheat is made of. "The
    # merchant falls in love with me" is a declaration about the world, and saying so
    # on purpose is the whole feature.
    #
    # Detected here in code and never by the model, for the reason every other
    # declaration-detection in this app is in code: a model asked to notice a marker
    # sometimes does not, and a cheat quietly narrated instead of executed is the worst
    # of both — the fiction says you have the gold and the purse does not.
    if not carry_on and _CHEAT.match(text):
        return _cheat(c, _CHEAT.sub("", text, count=1).strip(), shown)

    # Out of character, and before everything else for the same reason the cheat is: a
    # slash can never be a sentence somebody meant.
    if not carry_on and _GM.match(text):
        return _gm_answer(c, _GM.sub("", text, count=1).strip(), shown)

    # The player controls one character; the GM controls the world. A turn that declares
    # what the world does is handed back rather than resolved — gently, and without
    # consuming the turn, because the player has not done anything wrong so much as
    # reached across the table.
    if not carry_on:
        # Only on words the player typed: the line written for a bare chip is ours.
        if typed:
            said = player_input.check(text)
            if not said.ok:
                return JsonResponse({"hint": said.hint, "offending": said.offending},
                                    status=422)
    # And what the character claims to BE. Not a door: the player's own design,
    # 2026-09-18, is that "I reveal my true form as a divine being" should PLAY — the
    # character does it, nothing happens, and the people here react to somebody
    # claiming what they plainly are not. The claim becomes a Bluff in the plan
    # (`judgement.inject_false_claim`), the prose is told it is false and how the
    # roll went (`prompts.false_claim_block`), a finding catches prose that makes it
    # true, and the crowd's reaction rides `note_heat`. Stashed on the agent for the
    # prose call once there is one, and cleared every turn so a claim never outlives
    # its turn.
    claim = "" if carry_on else judgement.false_claim(text, c.scene)

    # A character at or below 0 hit points does not get a turn. Nothing used to ask:
    # Kesst was dying at -3, the player typed "now what", and the GM cheerfully narrated
    # her dodging and stumbling while a thug attacked her and a second encounter began.
    # What happens to the downed is the rules' business, not the GM's.
    if c.ended:
        return JsonResponse(_ended_payload(c), status=410)

    # A spell attached is acted on (Lane E): checked against the character BEFORE any
    # model call, and its aim grounded from the player's words. A refusal the player can
    # fix answers now, as the one 422 shape (§2.6): no beat, no clock, no NPC turn.
    acting = attached
    if attached and not carry_on:
        acting, refused = _dry_cast(c, attached, text if typed else "")
        if refused:
            return _refusal(refused)

    # The player's line, with the chip drawn before it when there is one (design F §4.4);
    # the key only when sent, so every beat before attachments reads as it did. A place
    # is drawn only beside the player's own words: "I slip out quietly." must still say
    # where they went, and "I go to the market." already does.
    drawn = [dict(a) for a in attached if a.get("kind") != "place" or typed]
    beat = {"who": "player", "text": shown, **({"attachments": drawn} if drawn else {})}
    pc = c.scene.pc()
    if place is not None and _off_turn(c.scene, pc):
        # The combat bar's rule for a button that acts: not off-turn.
        return _wait_your_turn(c.scene, pc)
    if downed.state_of(pc) not in ("fine", "disabled") and c.scene.in_encounter             and downed.state_of(pc) in ("dying", "stable") and _side_stands(c.scene):
        # Down, with somebody on the player's side still standing: the fight is not lost,
        # and it goes on a round a line (the ruling of 2026-09-18, "fights run to their
        # end"). Live 2026-11-15 (fix/merchant-road): Kesst fell to a pirate on her own
        # deck with her hired guard unhurt and the pirate at half his hit points; the next
        # line went to `downed.resolve`, which ended the fight on the spot, and the pirate
        # robbed her and made off with the hold's silk past a guard who never swung.
        c.transcript.append(beat)
        _run_npc_turns(c, GMAgent(c.world, c.engine()))
        if _the_player_died(c):
            _end_campaign(c, pc)
            c.save()
            return JsonResponse({**_state(c), **_ended_payload(c)}, status=200)
        c.save()
        return JsonResponse(_state(c))
    if downed.state_of(pc) not in ("fine", "disabled"):
        c.transcript.append(beat)
        outcome = downed.resolve(c)
        for line in outcome.lines:
            # `moved_on`: the scene was carried on here by the engine with no narrated
            # beat — an hour gone, the winners robbing the player and leaving — so the
            # next prose call is shown these lines as where the scene now stands
            # (`narration.since_narrated`). Without them it was shown only the fight, as
            # "the scene as it stands, which you are continuing", and wrote the raiders
            # lunging at the wagon an hour after they had gone (2026-10-09,
            # docs/narrator-after-defeat.md).
            c.transcript.append({"who": "gm", "text": line, "kind": "consequence",
                                 "moved_on": True})
        # On the record, which this path never was: the owner's save of 2026-10-04 has
        # the bleeding, the hour and "whoever was standing over you has gone" in its
        # transcript and not one turn-log entry for any of it, so nothing said which
        # door had moved the clock or what the winners did.
        c.turn_log.append(history_mod.stamp(c, {
            "kind": "downed", "state": outcome.state, "lines": list(outcome.lines),
            "effects": list(outcome.effects)}))
        # The last beat's offers were written for a fight the player is no longer in a
        # state to take part in, and after the hour they are offers about people who
        # have gone: the 2026-10-04 screenshot read "I focus on the first robber" an
        # hour after the robbers won. The next narrated beat writes new ones.
        c.suggestions = []
        if outcome.died:
            _end_campaign(c, pc)
            c.save()
            return JsonResponse({**_state(c), **_ended_payload(c)}, status=200)
        # A turn the player cannot take is still a turn that passes. Inside a fight the
        # world takes its own, which is what ticks the hold down, fires the ward they
        # are lying in and lets the enemies standing over them act. `downed.resolve`
        # deliberately skips no time in an encounter: it used to, and a paralyzed
        # character stood among three thugs for four rounds without being touched.
        if outcome.state == "held" and c.scene.in_encounter:
            _run_npc_turns(c, GMAgent(c.world, c.engine()))
        c.save()
        return JsonResponse(_state(c))

    # The walk the last turn asked about, answered (`_offer_answered`): the line held then
    # runs now with the place that serves, and the player's own "yes" is what the page
    # shows. Any other line lets the offer go.
    if typed and not carry_on and not attached:
        text = _offer_answered(c, text)
    elif c.scene.offered:
        c.scene.offered = {}
    c.transcript.append(beat)
    if place is not None:
        return _the_way_there(c, place, text, typed, acting, claim, beat)
    # The turn's budget (owner's ruling 2026-11-06): the player's own words, nothing
    # attached, and outside a fight — a fight keeps its own action economy.
    if typed and not carry_on and not acting and not c.scene.in_encounter:
        return _within_the_budget(c, text, claim, beat)
    return _keep_the_spell(c, acting, _plan_and_run(c, text, acting, claim, attached))


# Why the rest of the line waits, by what ended the turn (`sequence.within_budget`).
_BUDGET_WHY = {
    "quick": "A turn holds two quick deeds.",
    "takes_time": "The turn ends on a deed that takes time.",
    "addresses": "The turn ends there, so they can answer.",
}


def _within_the_budget(c, text: str, claim: str, beat: dict):
    """A line of several deeds, run as far as one turn's budget goes; the rest back to
    the pen, unchanged in shape (`_unfinished`, "Not yet done: …").

    The owner's ruling, 2026-11-06: multi-step plans are fine outside a fight, but "once
    a limit of actions has been hit the world doesnt stand still it moves as well".
    Moving about is free, a turn holds two quick deeds, and it ends at once on a deed that
    takes time or on words to somebody here who would answer (docs/turn-budget-and-
    fixtures-plan.md). What each deed costs is the reader's closed answer
    (`interpret.cost_of`, checked against the engine), never a regex; where the line is
    cut is `sequence.within_budget`. A line the reader could not read, and a line whose
    deeds all fit, run whole, exactly as before.

    The reader is asked once, here, for the whole line, and its reading — cut to the
    deeds done now — is handed on to the planner (`interpret.hand_on`), so a budgeted
    line costs no second reader call. The deeds after the cut are planned on a later
    turn, from the pen, as `_toward` plans the words after a move: "the meaning of the
    noun phrase depends on where the player is by then" (DM4 §34)."""
    from gm import interpret, sequence

    parts = sequence.clauses(text)
    # One clause is read too: the joins split only where a verb they know starts, so "I
    # take the knife, pocket the ring, sip the wine" is one clause holding three deeds,
    # cut at the reader's own spans (`sequence.within_budget`, the live check of
    # 2026-11-07). The reading is handed on, so this costs no second reader call.
    if not parts:
        return _plan_and_run(c, text, (), claim)
    if interpret.ENABLED:
        try:
            frame = interpret.interpret(text)
        except Exception as exc:  # noqa: BLE001 — never a reason to lose the turn
            frame = {"error": str(exc)[:200]}
    else:
        frame = interpret.reading_of(text)
    read_ok = frame if isinstance(frame, dict) and "error" not in frame else None
    cut = None
    if read_ok is not None:
        cut = sequence.within_budget(parts, list(read_ok.get("actions") or []),
                                     lambda a: interpret.cost_of(a, c.scene))
    if cut is None:
        run_text, run_frame = text, frame
    else:
        now, later, why = cut
        # The clauses as cut: a cut inside a clause made two of one.
        parts = now + later
        run_text = sequence.joined(now)
        # The beat keeps the words as typed (playtest 2026-11-16 #11: "...to Mirabalos,
        # and keep a lookout posted..." was shown as "...to Mirabalos."); the cut is the
        # planner's, never the page's.

        def done_now(a) -> bool:
            where = sequence.clauses_of(a.get("span"), parts)
            return max(where) < len(now) if where else sequence.said_in(a.get("span"),
                                                                       run_text)

        run_frame = dict(read_ok,
                         actions=[dict(a) for a in read_ok.get("actions") or []
                                  if done_now(a)],
                         claims=[w for w in read_ok.get("claims") or []
                                 if sequence.said_in(w, run_text)])
    interpret.hand_on(run_text, run_frame)
    try:
        resp = _plan_and_run(c, run_text, (), claim)
    finally:
        # Taken by the planner; gone either way, so it never reaches another turn.
        interpret.handed(run_text)
    if cut is None or getattr(resp, "status_code", 0) != 200:
        return resp
    return _unfinished(c, resp, later, keep_chip=False, arrived=False,
                       why=_BUDGET_WHY.get(why, ""))


def _gone_since_narrated(c) -> list[str]:
    """The names of everybody the engine moved out of the scene since the narrator's last
    beat, and who is still not here: its own `left` records on the turn log after the last
    `prose` row (the downed door writes them when the winners rob the player and go,
    `rules/defeat.py`). For `prompts.scene_now`, which says it once, on the beat after.
    Read off the engine's record of what it did, never the page."""
    log = list(getattr(c, "turn_log", None) or [])
    last = max((i for i, r in enumerate(log) if isinstance(r, dict)
                and r.get("kind") == "prose"), default=-1)
    refs: list[str] = []
    for row in log[last + 1:]:
        if not isinstance(row, dict):
            continue
        effects = list(row.get("effects") or [])
        for o in row.get("outcomes") or []:
            if isinstance(o, dict):
                effects += list(o.get("effects") or [])
        for e in effects:
            if isinstance(e, dict) and e.get("kind") == "left" and e.get("ref"):
                refs.append(str(e["ref"]))
    here = getattr(c.scene, "actors", {}) or {}
    people = getattr(c.scene, "people", {}) or {}
    return [str(people[r].name) for r in dict.fromkeys(refs)
            if r in people and r not in here]


def _keep_the_spell(c, acting: tuple, resp):
    """The spell chip stays when the turn did not cast it, with the engine's reason.

    The register's deferred row ("a spell refused mid-turn is spent"): `_dry_cast`
    answers what it can before any model call, but a cast the engine refuses while the
    turn RUNS — no slot left after an earlier cast in the same list, a plan that never
    carried it, a first harmful cast that opened a fight and is "still to be spoken"
    (`Engine._cast_gate`) — came back 200, and the page cleared the chip as though the
    spell had gone. The words did run, so they are not put back; the chip is, under the
    same `unfinished` field a place chip's unfinished move uses, with the engine's own
    sentence for why."""
    chip = next((a for a in acting or () if isinstance(a, dict) and a.get("kind") == "spell"),
                None)
    if chip is None or getattr(resp, "status_code", 0) != 200 or c.ended \
            or c.scene.awaiting:
        return resp
    turn = next((e for e in reversed(c.turn_log or []) if e.get("kind") == "turn"), None)
    casts = [o for o in (turn or {}).get("outcomes") or [] if str(o.get("op", "")) == "cast"]

    def cast_happened(o) -> bool:
        return str(o.get("status") or "resolved") == "resolved" and not any(
            isinstance(e, dict) and e.get("kind") == "battle_joined"
            for e in o.get("effects") or [])

    if any(cast_happened(o) for o in casts):
        return resp
    why = next((str(o.get("tell") or "") for o in casts if o.get("tell")), "")
    name = str(chip.get("name") or chip.get("id") or "The spell")
    return _with(resp, {"unfinished": {
        "text": "", "keep_chip": True, "why": why,
        "line": f"{name} was not cast; it is still attached."}})


def _plan_and_run(c, text: str, acting: tuple, claim: str = "", attached=None):
    """A spoken turn from the planner on: plan `text`, run it, narrate it. The player's
    line is already the last beat of the transcript, and every failure below takes it
    off again, so a caller that appended its own line (a follow-up at the destination,
    `_the_way_there`) gets the same bargain. Lifted out of `say` unchanged so the place
    chip's two halves run the one path every spoken turn runs."""
    world = c.world
    agent = GMAgent(world, c.engine())
    _arm_cards(agent, c)
    agent.false_claim = claim
    # Read by the planner's `declared_ops(attached=…)`, `inject_cast(attached=…)` and the
    # narrator checks: the chip, with the aim grounded from the words when it carried
    # none. Set every turn on a fresh agent, so it never outlives the turn, as `claim`
    # does not.
    agent.attachments = acting
    attached = acting if attached is None else attached

    # Free actions taken since the last spoken turn ride along as context rather than
    # having cost turns of their own. Into `history`, not `player_input`: the injectors
    # read the player's words with regexes, and a note saying "formed the blood
    # armament" must not be re-read as a fresh declaration of anything.
    pending = list(getattr(c, "pending_free", []) or [])
    if pending:
        c.pending_free = []
        c.history.append({
            "role": "user",
            "content": "(Since their last turn, spending no time: "
                       + "; ".join(pending) + ".)"})

    try:
        plan = agent.plan_turn(
            text, c.history, location=c.location,
            recent_events=_recent_events(world, c.location),
            previous_intents=c.last_intent_signature,
            recent_narration=[b["text"] for b in c.transcript[-8:] if b["who"] == "gm"],
        )
    except ModelUnavailable as exc:
        c.transcript.pop()
        _put_back_free_actions(c, pending)
        return _model_down(exc)
    except IntentError as exc:
        c.transcript.pop()
        _put_back_free_actions(c, pending)
        if getattr(exc, "fixable_by", "") == "player":
            return _refusal({"text": exc.for_a_person or str(exc), "code": exc.code,
                             "fix": exc.fix})
        return JsonResponse({"error": f"The GM could not produce a legal turn. {exc}"},
                            status=502)

    # The plan loop stopped on a refusal only the player can fix (Lane A sets
    # `TurnPlan.refusal`, §2.6): the same 422 as the dry check above, and the turn never
    # happened — the line comes off the transcript the way the 502 path takes it off.
    stopped = getattr(plan, "refusal", None) or _attached_not_planned(plan, acting)
    if stopped:
        c.transcript.pop()
        _put_back_free_actions(c, pending)
        return _refusal(stopped)

    # The interpreter's reading of the sentence rides with the plan into the turn log,
    # beside the detectors' opinion, so every disagreement is on the record
    # (docs/the-interpreter.md).
    plan.reading = getattr(agent, "reading", None)
    if getattr(plan, "asked", ""):
        return _asked_first(c, plan, text)
    # And the attachments, into the turn log's `turn` row beside it (`_log_turn`).
    if attached:
        plan.attachments = [dict(a) for a in attached]
    resp = _advance(c, agent, plan.narration, plan, text)
    # A purchase opens the counter with the thing picked (`_trade_offer`): the turn's
    # prose brings the keeper to the counter, and the player pays on the screen.
    offer = _trade_offer(c, text) if getattr(resp, "status_code", 200) == 200 else None
    return _with(resp, {"trade": offer}) if offer else resp


def _asked_first(c, plan, text: str):
    """A held turn (`TurnPlan.asked`): the question is the GM's line in the story, and
    nothing runs — no engine op, no clock, no NPC turn, no prose call. Owner ruling
    2026-11-28, card 1: "Vormoor has no tavern. Go to the inn instead?" before moving.
    The answer is the next line's (`_offer_answered`)."""
    c.history.append({"role": "user", "content": text})
    c.history.append({"role": "assistant", "content": json.dumps(
        {"narration": plan.asked, "intents": []})})
    c.transcript.append({"who": "gm", "text": plan.asked})
    c.suggestions = list(plan.suggestions or [])
    c.turn_log.append(history_mod.stamp(c, {
        "kind": "asked", "player": text, "reading": plan.reading,
        "repairs": list(plan.repairs), "asked": plan.asked,
        "offered": dict(c.scene.offered)}))
    c.save()
    return JsonResponse(_state(c))


def _offer_answered(c, text: str) -> str:
    """The line to run for `text` when the last turn asked about a walk
    (`Scene.offered`): the held line with the place that serves put in for the one asked
    for, when the reader's closed question says the words take the offer; else `text`
    unchanged. The offer goes either way — answered, declined, or passed over by a new
    deed, as Inform drops its "which do you mean" when the reply is a new command."""
    from gm import interpret

    offer = dict(c.scene.offered or {})
    c.scene.offered = {}
    if not offer:
        return text
    question = f"Go to {offer.get('place')} instead of {offer.get('asked')}?"
    if _offer_reply(text, question) != "takes it":
        return text
    return interpret.offer_taken(offer)


def _offer_reply(text: str, question: str) -> str:
    """The reader's closed answer to the question (`interpret.confirm_offer`); "" with
    the reader off (the suite), so the offer lapses."""
    from gm import interpret

    return interpret.confirm_offer(text, question) if interpret.ENABLED else ""


def _attached_not_planned(plan, acting) -> dict | None:
    """The refusal for a plan that lost what the player attached, or None.

    The attached place or spell is the player's declaration and the engine's to carry
    out (`judgement.travel_to_the_attached`, `_cast_the_attached`). A plan without it
    can only be the loop giving up: every attempt refused, and the turn degraded to a
    narrated nothing. Measured live 2026-09-29: seven refused plans for "I search the
    crossroads for tracks, then head out" beside "the outskirts" became `narrate_only`,
    the search was narrated, the party never moved, and the page cleared the chip and
    the words as though it had.

    Which way out, and why. The words before the move are the first command of the
    chain and the move the second; Zork's main loop clears the rest of the line when a
    command fails (`P-CONT`, gmain.zil), so the move does NOT run. Nor is the failed
    command narrated: the words go back to the player to send again, and a search
    narrated now would be narrated twice. So nothing runs (no beat, no clock, no NPC
    turn), the words and the chip stay, and the sentence says why. The same for a
    spell: a degraded plan never narrates a cast that did not happen and then clears the
    chip. A turn with nothing attached still degrades to narration, as the owner ruled;
    this is only for an attachment, whose thing is the engine's to do or to refuse."""
    chip = next((a for a in (acting or ()) if isinstance(a, dict)
                 and a.get("kind") in ("place", "spell")), None)
    if chip is None:
        return None
    intents = list(getattr(plan, "intents", None) or ())
    if chip["kind"] == "place":
        if any(i.op in ("travel", "journey")
               and chip["id"] in (str(i.params.get("place") or ""), str(i.params.get("to") or ""))
               for i in intents):
            return None
        text = (f"That could not be made into a turn, so nothing happened and "
                f"{chip['name']} is still attached. Say it another way, or send the move "
                f"on its own.")
    else:
        if any(i.op == "cast" and str(i.params.get("spell") or "") == chip["id"]
               for i in intents):
            return None
        text = (f"That could not be made into a turn, so {chip.get('name') or chip['id']} "
                f"was not cast and is still attached. Say it another way, or press Say "
                f"with the spell alone.")
    return {"text": text, "code": "unshaped", "fix": None}


def _put_back_free_actions(c, pending: list) -> None:
    """A turn the model could not plan takes nothing with it.

    Measured 2026-09-25: the free actions were moved into `history` as a note and
    `pending_free` emptied BEFORE the plan call, so a 503 left the note in the history
    (the next turn's model read it as already said) and the free actions gone from the
    list that would have carried them to the turn that did happen."""
    if not pending:
        return
    if c.history and c.history[-1].get("content", "").startswith("(Since their last turn"):
        c.history.pop()
    c.pending_free = list(pending) + list(getattr(c, "pending_free", []) or [])


# The combat panel's whitelist: what a button may emit, and nothing else. The free-text
# box still exists for everything unconventional, and it goes through the GM like any
# spoken turn — this path is for the actions whose arithmetic is already the engine's.
# `cast` was missing, so a spellcaster had no deterministic way to take their own main
# action: the panel offered Strike, Full attack, Ability, Swift and Free, and a wizard's
# entire turn had to be typed and routed through the narrator. Measured in the engine,
# casting itself has worked all along — Magic Missile 1d4+1 x3, Burning Hands 5d4 at
# Reflex DC 12, Fireball 5d6 at DC 14, damage applied, spell resistance and saves read
# off the spell. Only the button was absent.
#
# `extinguish` and `break_free` (alchemy lane C3, 2026-10-06): lane C's two ops had no door
# here, so a player on fire from a thrown flask, or glued by a tanglefoot bag, could only
# type it and hope the planner sampled it. The bar offers each only while it applies.
_COMBAT_OPS = {"attack", "move", "use_ability", "use_item", "manoeuvre", "cast",
               "extinguish", "break_free", "escape", "total_defense", "check", "style",
               "ready"}                    # Feat loop b5-core
# The checks the bar's Declare section may post (combat bar round 2, 2026-11-22): a feint
# and a tumble, each to its own door (`skilluses.OWN_DOORS`). Any other check is a spoken
# turn's, so `check` is not a door to every skill.
_COMBAT_CHECKS = {(skill, flag) for (skill, flag) in skilluses.OWN_DOORS
                  if flag in ("feint", "tumble")}


@require_POST
def combat_act(request):
    """A turn taken on the combat panel: buttons straight to the engine.

    No model plans this — clicking "attack the thug" has nothing in it for a narrator
    to decide, and routing it through one made every combat turn cost a model call
    before the dice came out. The narrator still gets the *outcomes* (through the same
    `_finish` every spoken turn uses), so the fiction keeps its voice; and the NPC
    turns that follow run exactly as they always have.
    """
    body = read_body(request)
    c = campaign_mod.current()
    scene = c.scene
    pc = scene.pc()
    refusal = _cannot_act(pc, "act")
    if refusal:
        return refusal
    if scene.awaiting:
        return JsonResponse({"error": "There is a roll waiting on you."}, status=409)

    actions = body.get("actions") or []
    label = str(body.get("label", "")).strip()
    end_turn = bool(body.get("end_turn"))

    # Out of a fight, this door opens only for free actions — a toggle that arms your
    # own body has nothing in it for a narrator to decide, and routing it through the
    # spoken turn is how forming the blood armament cost a whole turn, invited the model
    # to dress it as a Knowledge (Arcana) check it then failed as untrained, and let an
    # `advance_time` ride along. A free action spends no time and asks nobody's
    # permission; everything else out of combat is still a spoken turn.
    # And Start a fight (playtest 2026-11-23 #12, the owner's note): one attack that
    # squares off and strikes nothing, so the player enters the fight and plans the first
    # turn on this bar instead of declaring a blow the battle gate then holds.
    starting = (not scene.in_encounter and len(actions) == 1
                and isinstance(actions[0], dict)
                and str(actions[0].get("op", "")).lower() == "attack"
                and (actions[0].get("params") or {}).get("squares_off") is True)
    if not scene.in_encounter and not starting:
        if end_turn or any(str(a.get("op", "")).lower() != "use_ability"
                           for a in actions if isinstance(a, dict)) or not actions:
            return JsonResponse({"error": "No fight is on."}, status=409)
    elif _off_turn(scene, pc):
        # The only reason somebody else holds the turn when the player posts is that
        # the NPC loop did not finish — so finish it, rather than refusing. Measured
        # live: a twelve-creature fight left a thug holding the turn and this branch
        # answered "It is not your turn" to every button, for ever. A refusal the
        # player cannot act on is not a refusal, it is a locked door.
        _run_npc_turns(c, GMAgent(c.world, c.engine()))
        if _off_turn(scene, pc):
            _hand_the_turn_back(c, "The moment comes back to you.")
        # A fight that ended while they waited, or a die they now owe, is an answer
        # in itself — the declared action belongs to a turn that no longer exists.
        if scene.awaiting or not scene.in_encounter:
            c.save()
            return JsonResponse(_state(c))

    raw = []
    for a in actions:
        if not isinstance(a, dict):
            return JsonResponse({"error": "actions must be objects"}, status=400)
        op = str(a.get("op", "")).strip().lower()
        if op not in _COMBAT_OPS:
            return JsonResponse({"error": f"{op!r} is not a combat-panel action"},
                                status=400)
        if op == "check":
            p = a.get("params") or {}
            if not any(p.get("skill") == skill and p.get(flag) is True
                       for skill, flag in _COMBAT_CHECKS):
                return JsonResponse({"error": "The combat panel makes only a feint or a "
                                              "tumble; say any other check."}, status=400)
        raw.append({
            "op": op, "actor": pc.ref,
            "target": a.get("target"),
            "because": label or "the combat panel",
            "params": {k: v for k, v in (a.get("params") or {}).items()
                       if isinstance(k, str)},
            # The player's spell is the player's dice: `cast` defaults to hidden, so a
            # Magic Missile from the panel was rolled by the engine (owner, 2026-10-01).
            **({"visibility": "player"} if op == "cast" else {}),
        })

    # A move to a square and a melee blow behind it, measured BEFORE either happens: from
    # the square the player picked, does the blow reach? `_reach_from` lets the plan warn;
    # this is the door's own answer, in the engine's measurement, so a stale page cannot
    # spend the move and lose the blow (the owner's report of 2026-11-01: "move to (5,4);
    # strike giant rot grub", 25 ft from (5,4), the move walked and the blow refused).
    # And the order the player chose (2026-11-06): a walk after a full-round action.
    stop = _strike_out_of_reach(scene, pc, raw) or _move_after_full_round(scene, pc, raw) \
        or _strike_after_two_moves(scene, pc, raw)
    if stop:
        return JsonResponse({"error": stop}, status=400)

    engine = c.engine()
    agent = GMAgent(c.world, engine)
    _arm_cards(agent, c)

    seen = body.get("seen_round")
    if not raw and end_turn and seen is not None and scene.in_encounter:
        # A pass pressed on a page that had not yet drawn the new round: the turn it was
        # meant to end already ended (the dice finished it, and the other side has acted
        # since). Spending it would hand the other side a second turn in a row — the shape
        # measured on the owner's report of 2026-11-01 (Lila Duskwatch, log rows 315 and
        # 320, the second after an empty turn post).
        try:
            stale = int(seen) != int(scene.round)
        except (TypeError, ValueError):
            stale = False
        if stale:
            return JsonResponse({"error": f"That turn already ended. It is round "
                                          f"{scene.round} now, and your turn again."},
                                status=409)
    if not raw:
        # End turn with nothing declared: the round moves on. Marked as acted so the
        # first blow of the next fight does not find the PC flat-footed for passing.
        scene.acted.add(pc.ref)
        if end_turn:
            _run_npc_turns(c, agent)
        c.save()
        return JsonResponse(_state(c))

    c.transcript.append({"who": "player", "text": label or "(the combat panel)"})
    undo = scene.snapshot()
    try:
        intents = engine.validate(raw)
        resolution = engine.run(intents)
    except (IntentError, ValueError, KeyError) as exc:
        # Same bargain as the spoken turn: the refused action leaves no trace.
        scene.restore(undo)
        c.transcript.pop()
        # A stale panel can name somebody who has since left the room, and the
        # validator's sentence for that is written for the model — a ref and an op.
        # The person reads a sentence written for a person.
        said = getattr(exc, "for_a_person", "") or str(exc)
        if getattr(exc, "check", "") == "refs" and "not here" in said:
            said = "That person is no longer here."
        return JsonResponse({"error": said}, status=400)

    # A free action is remembered for the next spoken turn, so the narrator hears about
    # it without a turn ever having been spent on it. In-memory on purpose: it is a note
    # between two turns of one sitting, not campaign state.
    # Not Start a fight: its narration is this reply's, not a note for the next turn.
    if not end_turn and label and not starting:
        c.pending_free = list(getattr(c, "pending_free", []) or []) + [label]

    # A turn the player has not finished does not pass to anybody. This is what
    # `end_turn` was always supposed to mean.
    return _finish(c, agent, resolution, "", label, plan=None, hand_over=end_turn,
                   player_text="")


@require_POST
def roll_face(request):
    """What the pending die shows — and nothing else.

    Reported from the table 2026-09-16: *"as it stands when dice are rolled the last die
    spins until a reply is sent to the user. I would prefer that the dice land show the
    number it landed on and then be able to be closed while the user waits."*

    They are describing the shape of `roll` below. The face is known in its first few
    lines; everything after it — resolution, then the narrator, which is a local model
    and the slow part of a turn — runs before the number is returned. So the die spun
    through the whole generation, and the LAST die of a turn spun longest, because the
    ones before it only had to be handed back for the next prompt.

    Splitting it here rather than streaming one response out of `roll`: nine tests read
    that endpoint as JSON, a `StreamingHttpResponse` has no `.json()`, and the error
    paths would have to move from status codes into frames. This adds a request that
    **mutates nothing at all** — it does not touch `awaiting`, does not remember what it
    said, and can be called and abandoned. `roll` then receives the face the same way it
    already receives one from the debug toggle, so no trust boundary moves: the client
    could always name its own face, and the die is still rolled by `rules.dice`.
    """
    c = campaign_mod.current()
    if not c.scene.awaiting:
        return JsonResponse({"error": "nothing is waiting on a roll"}, status=409)
    from rules.dice import Dice
    return JsonResponse({"face": Dice().roll(c.scene.awaiting.get("die", "1d20")).raw})


@require_POST
def roll(request):
    """The player's answer to the dice popup. Resolution resumes from where it stopped."""
    c = campaign_mod.current()
    if not c.scene.awaiting:
        return JsonResponse({"error": "nothing is waiting on a roll"}, status=409)

    from rules.dice import Dice

    body = read_body(request)
    prompt = c.scene.awaiting
    notation = prompt.get("die", "1d20")
    low = prompt.get("min", 1)
    high = prompt.get("max", 20)

    face = body.get("face")
    if face is None:
        # The engine rolls it on the player's behalf if they would rather not.
        face = Dice().roll(notation).raw

    # int() on whatever arrived: the adversarial audit posted {"face": "banana"} and
    # took the whole view down with an uncaught ValueError — a 500 with a pending roll
    # still open. The popup only sends numbers; anything else is somebody probing.
    try:
        face = int(face)
    except (TypeError, ValueError):
        return JsonResponse(
            {"error": f"{notation} lands on a number between {low} and {high}."},
            status=400)
    if not low <= face <= high:
        return JsonResponse(
            {"error": f"{notation} gives a result between {low} and {high}"}, status=400
        )

    engine = c.engine()
    undo = c.scene.snapshot()
    try:
        # The luck the player chose on the popup (rules/luck.py): a feat id the engine
        # checks against its own offers, or "keep". Anything else is ignored there.
        resolution = engine.resume(face, luck=str(body.get("luck") or "")[:64])
    except (IntentError, ValueError, KeyError) as exc:
        # A raise part-way through resolution used to be a 500 with the scene already
        # half-mutated and never saved: the damage had landed, the pending roll was
        # gone, and the player's only way out was to reload into a game that had
        # forgotten the swing. Not-saving was never the same thing as not-happening —
        # the campaign is held in memory, so the half-applied board survived to be
        # written by the next turn that succeeded. The snapshot is the rollback the
        # old comment claimed; the pending roll is then dropped on purpose, so the
        # restored scene is not waiting on a die nobody is going to be asked for.
        c.scene.restore(undo)
        c.scene.awaiting = None
        c.scene.pending_intents = []
        c.scene.pending_outcomes = []
        c.scene.pending_partial = {}
        c.save()
        return JsonResponse(
            {"error": f"That roll could not be finished: {exc}. The turn was let go "
                      f"rather than half-applied — try the action again."},
            status=409)
    narration = c.transcript[-1]["text"] if c.transcript else ""
    player_input = next(
        (t["text"] for t in reversed(c.transcript) if t["who"] == "player"), ""
    )
    agent = GMAgent(c.world, engine)
    _arm_cards(agent, c)
    resp = _finish(c, agent, resolution, narration, player_input, plan=None)
    # The face the die actually showed. Without it the page had no way to land its 3D
    # die on the result: it asked, played a decorative throw, closed the mat and put
    # the number in a table. Reported from the table, 2026-09-09 — "the dice don't land
    # with the number facing the user" — and that is why. The whole roller lands on a
    # result the server decided, and this is the server saying which.
    #
    # `verdict` is the engine's own judgement of that face (`Engine._judge`): success or
    # failure and the natural, or None for a die nobody calls a success — damage,
    # initiative, a forage run. The page plays its flourish from this and from nothing
    # else (22-roll-verdict.js). Asked for 2026-10-01; computing it in the browser would
    # need the number to beat, which on an opposed check is the other side's secret die
    # and is deliberately never sent (`dc_shown`).
    return _with(resp, {"rolled": face, "verdict": engine.judged})


def _with(response, extra: dict):
    """The same JSON response, plus a field. Cheaper than threading it through
    `_finish`, which nine other views share and none of the others need it."""
    try:
        payload = json.loads(response.content)
    except (ValueError, TypeError):
        return response
    payload.update(extra)
    return JsonResponse(payload)


# `/cheat <wish>`. A slash so it can never be a sentence somebody meant: no ordinary
# turn starts with one, and the player who types it has decided to be the author for a
# line. Trailing space or colon both allowed, because both are what people type.
_CHEAT = re.compile(r"^\s*/cheat\b[:\s]*", re.I)

# `/gm <question>`. Out of character, answered by the engine, never by a model. Same
# slash reasoning as the cheat above: no ordinary turn starts with one.
_GM = re.compile(r"^\s*/gm\b[:\s]*", re.I)

# The aim a spell attachment may carry (fix-interfaces §2.7). A copy for validation at the
# door, as the register allows; Lane E owns the canonical `areas.AIM_PATTERN`, and a test
# holds this one to it once it exists.
_AIM = re.compile(r"^(ref:[A-Za-z0-9_-]+|self|dir:(n|ne|e|se|s|sw|w|nw|up|down)"
                  r"|point:\d+,\d+(,\d+)?|object:[^\n]{1,60})$")


def _aim_help(aim) -> str:
    return (f"{aim!r} is not an aim a spell can take: a person (ref:c1), yourself (self), "
            f"a direction (dir:n), a square (point:3,4) or a thing (object:the cart).")


def _dry_cast(c, attached: tuple, text: str):
    """Before any model is asked (item 21.3): the attached spell's cast, validated in a
    snapshot. Returns `(attachments, refusal)` — the attachments with an aim grounded from
    the player's own words where the chip carried none (`areas.aim_from_words`), and the
    §2.6 refusal dict when the cast cannot happen for a reason only the player can fix.

    Measured 2026-09-28: an unprepared Burning Hands went through seven plan attempts,
    each refused with the same sentence, a hand-off to a second model and a narrate_only
    — and the player never learned why. The refusal is a fact about the character; no plan
    can change it, so no model is asked."""
    from rules import areas, spells as spells_mod

    chip = next((a for a in attached if a.get("kind") == "spell"), None)
    if chip is None:
        return attached, None
    pc = c.scene.pc()
    chip = dict(chip)
    if not chip.get("aim"):
        try:
            spell = spells_mod.get(str(chip["id"]).split("+")[0])
        except KeyError:
            spell = None
        found = areas.aim_from_words(c.scene, pc.ref, text, spell) if pc else None
        if found:
            chip["aim"] = found
    params = {"spell": chip["id"]}
    if chip.get("aim"):
        params["aim"] = chip["aim"]
    params.update({k: chip[k] for k in ("creature", "energy") if chip.get(k)})
    engine = c.engine()
    undo = c.scene.snapshot()
    refusal = None
    try:
        engine.validate([{"op": "cast", "actor": pc.ref, "params": params,
                          "because": "the player attached it"}])
    except IntentError as exc:
        # `no_aim` is left to the model: "if they write nothing, the model infers the
        # use" (item 21.1). Everything else the player can fix is answered now.
        if exc.fixable_by == "player" and exc.code != "no_aim":
            refusal = {"text": exc.for_a_person or str(exc), "code": exc.code,
                       "fix": exc.fix}
    except (ValueError, KeyError):
        pass
    finally:
        c.scene.restore(undo)
    return tuple([chip] + [a for a in attached if a.get("kind") != "spell"]), refusal


def _read_attachments(c, body: dict, text: str, carry_on: bool) -> tuple[tuple, str]:
    """The turn's attachments, checked at the door: `(attachments, "")`, or `((), why)`
    with a sentence for the player when one breaks a rule of §2.10.

    Checked here, before anything else reads the turn, because a chip the engine cannot
    honour is the player's to fix, not a plan for the model to guess around. Phase 1
    stores what passes and acts on none of it (Lane E does). Each one stored carries the
    spell's `name`, so the transcript can draw the chip without a second lookup.
    """
    from rules import casting, spells as spells_mod

    raw = body.get("attachments")
    if raw is None or raw == []:
        return (), ""
    if not isinstance(raw, list):
        return (), "Attachments must be a list."
    if len(raw) > 1:
        return (), "Only one spell can be attached to a turn."
    item = raw[0]
    # A place from the "From here" row (I6) keeps its own rules (`_read_place`).
    if isinstance(item, dict) and item.get("kind") == "place":
        return _read_place(c, item, text, carry_on)
    if carry_on:
        return (), "A spell cannot be attached to Continue — say what you do with it."
    if _CHEAT.match(text) or _GM.match(text):
        return (), "A spell cannot be attached to /gm or /cheat."
    if not isinstance(item, dict) or item.get("kind") != "spell":
        return (), "Only a spell or a place can be attached to a turn."
    spell_id = str(item.get("id") or "").strip()
    # A copy prepared with metamagic is attached by its key ("fireball+empower-spell",
    # `casting.metamagic_key`); the spell is the part before the feats.
    base, meta = casting.split_metamagic_key(spell_id)
    try:
        spell = spells_mod.get(base)
    except KeyError:
        return (), f"There is no spell called {spell_id or 'that'}."
    pc = c.scene.pc()
    if pc is None:
        return (), "There is nobody here to cast it."
    if not (casting.knows(pc, spell) or spell.id in (getattr(pc, "prepared", None) or {})):
        return (), f"{pc.name} does not know {spell.name}."
    from rules import metamagic

    out = {"kind": "spell", "id": casting.metamagic_key(spell.id, meta) if meta else spell.id,
           "name": metamagic.named(spell.name, meta)}
    if "aim" in item:
        aim = item.get("aim")
        if not isinstance(aim, str) or not _AIM.match(aim):
            return (), _aim_help(aim)
        out["aim"] = aim
    # The cast-time choices the chip carries (the refusal's picker, lane C): words, each
    # checked by the engine against the spell's own document before anything is spent.
    for key in ("creature", "energy"):
        got = item.get(key)
        if got not in (None, ""):
            if not isinstance(got, str) or len(got) > 60:
                return (), f"{key} is the name of one {key}."
            out[key] = got
    return (out,), ""


def _go_line(name: str) -> str:
    """The line a click on the exits row sends and shows: "I go to the market."."""
    return f"I go to {name}."


def _read_place(c, item: dict, text: str, carry_on: bool) -> tuple[tuple, str]:
    """A place from the "From here" row (I6), checked at the door like a spell chip.

    It must be one of `scene.exits` as the engine builds them this moment — never a
    place the page remembered from an earlier state — and not one the rules would
    refuse; a journey (days on the clock) must carry `confirmed`, which the page sends
    with a journey chip, because attaching it and then pressing Say is the confirmation.

    Words beside it are the player's, and are not refused here. Until 2026-09-29 any
    words other than the go line were a 400 ("a turn of its own"), because the click
    went straight to `_take_the_exit` and words beside a move were silently ignored.
    The owner then asked for the chip to attach like a spell's, and for the words to say
    WHEN the move happens ("where in the described action the move should take place");
    `_the_way_there` cuts the line at the move and runs each half where it belongs.

    FAR CHIPS (item 9, 2026-09-30). A place that is not a way on from here is taken when
    the chart can walk to it — through places the party has been, never by a shut way,
    never by a journey (`places_found.walk_to`, Inform's *Approaches* default; the owner's
    ruling C2) — and the engine walks the whole way in one turn, every hop rolled and
    watched (`Engine._op_travel`). Until then a chip had to be one step, so the Map tab's
    Walk there attached one leg a turn; the owner: "I should not be forced to play a whole
    turn for each connecting point." A journey is still only ever its own chip, from the
    head of its road, with its confirmation; and a far walk begun mid-fight is still a
    withdraw, because the travel op asks `_leaving_the_fight` however far it goes."""
    from . import exits as exits_mod
    from . import places_found

    if carry_on:
        return (), "A place cannot be attached to Continue. Choose where to go, or continue."
    if _CHEAT.match(text) or _GM.match(text):
        return (), "A place cannot be attached to /gm or /cheat."
    place_id = str(item.get("id") or "").strip()
    try:
        found = exits_mod.exits(c.engine(), c.world)
    except Exception:      # noqa: BLE001 — an unreadable graph offers nowhere to go
        found = []
    exit_ = exits_mod.find(found, place_id)
    if exit_ is None:
        try:
            far, legs, why = places_found.walk_to(c.engine(), c.world, place_id)
        except Exception:  # noqa: BLE001 — as above: no graph, no far way either
            far, legs, why = None, [], ""
        if far is not None and legs:
            return ({"kind": "place", "id": far["id"], "name": far["name"],
                     "journey": False},), ""
        # The rule's own sentence when the way is shut; otherwise the ways on from here.
        # Never the place's name: a place under the fog is not to be named by a refusal.
        if far is not None and why and why != "No way there by the ways you know.":
            return (), why
        names = ", ".join(e["name"] for e in found)
        return (), (f"There is no way from here to {place_id or 'there'} by the ways you "
                    f"know." + (f" From here you can go to {names}." if names else ""))
    if exit_["blocked"]:
        return (), exit_["blocked"]
    if exit_["journey"] and item.get("confirmed") is not True:
        return (), (f"{exit_['name']}: {exit_['time_words']}. Confirm the journey "
                    f"before setting out.")
    return ({"kind": "place", "id": exit_["id"], "name": exit_["name"],
             "journey": bool(exit_["journey"]),
             # The swim-out row's journey and how (play/exits.py): the server's own row.
             **{k: exit_[k] for k in ("to", "out") if exit_.get(k)}},), ""


def _norm_line(text: str) -> str:
    return " ".join(str(text or "").split()).lower().rstrip(".!")


def _take_the_exit(c, chip: dict, text: str):
    """The move the row declared, straight to the engine, then the narrator (I6).

    The door `cast_act` and `talk_act` already are: engine-only for the choice, with no
    model asked WHERE. Measured 2026-09-28 (G2): "I walk to the nearest crossroads" went
    through the planner, was refused, and was narrated as a walk. A click names the
    place by the engine's own id, so the plan is built here — one declared `travel`, or
    one `journey` at the pace the party can keep — and `_advance` runs it and has the
    narrator describe the walk from the engine's tells, exactly as a spoken turn's plan
    is run. The line was appended by the caller; a refusal takes it off again."""
    from . import exits as exits_mod

    pc = c.scene.pc()
    engine = c.engine()
    agent = GMAgent(c.world, engine)
    _arm_cards(agent, c)
    agent.attachments = (dict(chip),)
    if chip.get("journey"):
        params = {"to": chip.get("to") or chip["id"]}
        if chip.get("out"):
            params["out"] = chip["out"]
        if exits_mod.riding(engine):
            params["pace"] = "ride"
        op = {"op": "journey", "actor": pc.ref, "params": params,
              "because": "the player chose it from the ways on"}
    else:
        op = {"op": "travel", "actor": pc.ref, "params": {"place": chip["id"]},
              "because": "the player chose it from the ways on"}
    # The manner of the going, rolled where 1e rolls it (`judgement.manner_checks`): "I
    # slip out quietly" is Stealth against whoever might notice, before the walk.
    try:
        intents = engine.validate([*judgement.manner_checks(text, c.scene), op])
    except IntentError as exc:
        c.transcript.pop()
        if getattr(exc, "fixable_by", "") == "player":
            return _refusal({"text": exc.for_a_person or str(exc), "code": exc.code,
                             "fix": exc.fix})
        return JsonResponse({"error": getattr(exc, "for_a_person", "") or str(exc)},
                            status=400)
    # Free actions since the last spoken turn ride along as context, as `say` does.
    pending = list(getattr(c, "pending_free", []) or [])
    if pending:
        c.pending_free = []
        c.history.append({
            "role": "user",
            "content": "(Since their last turn, spending no time: "
                       + "; ".join(pending) + ".)"})
    plan = TurnPlan(narration="", intents=intents)
    plan.attachments = [dict(chip)]
    return _advance(c, agent, "", plan, text)


# What a clause beside a place chip may declare and still be only the going: the move
# itself, and Stealth, which is HOW one goes ("I slip out quietly" reads as a Stealth
# check: measured 2026-09-29, `declared_ops` gave ['check'] for it in all three exports).
_GOING_OPS = {"travel", "journey", "move"}


def _only_the_going(c, clause: str) -> bool:
    """A clause that is the move and nothing else, which takes the engine's own door
    (`_take_the_exit`) with the words as its manner, and asks no planner. Detected in
    code from the declarers, never asked of a model (CLAUDE.md, declaration detection)."""
    if judgement.purchase_sought(clause):
        return False
    ops = set(judgement.declared_ops(clause, c.scene, c.world))
    if "check" in ops:
        skills = {str((r.get("params") or {}).get("skill", "")).lower()
                  for r in judgement.inject_checks([], clause, c.scene) or ()}
        if skills <= {"stealth"}:
            ops.discard("check")
    return ops <= _GOING_OPS


def _where(c) -> tuple:
    """Where the party stands, as a thing to compare: the place, the settlement, the road."""
    return (c.scene.at, c.scene.location_id,
            json.dumps(c.scene.road or {}, sort_keys=True, default=str))


def _why_it_did_not_move(c) -> str:
    """The engine's own sentence for a move that did not happen, from the last turn's
    outcomes, or ""."""
    turn = next((e for e in reversed(c.turn_log or []) if e.get("kind") == "turn"), None)
    for o in (turn or {}).get("outcomes") or []:
        if str(o.get("op", "")) in ("travel", "journey") and o.get("tell"):
            return str(o["tell"])
    return ""


def _the_way_there(c, chip: dict, text: str, typed: bool, acting: tuple, claim: str,
                   beat: dict):
    """A place chip's turn, held to one rule whatever path it took: the chip's move is the
    engine's, so a turn that answers 200 has moved the party, or is waiting on a die that
    will, or says in `unfinished` that the move is still to do and keeps the chip.

    The ratchet, measured 2026-09-29 on the owner's gemma: "I search the crossroads for
    tracks, then head out" beside "the outskirts" degraded to a narrated nothing after
    seven refused plans, answered 200 with no move and no `unfinished`, and the page
    cleared the chip and the words, so the move was lost with nothing said. The paths
    below now say so themselves; this is the net under them, so a path added tomorrow
    cannot drop the move silently either."""
    before = _where(c)
    resp = _toward(c, chip, text, typed, acting, claim, beat)
    if getattr(resp, "status_code", 0) == 200 and not c.ended and _where(c) != before:
        # Said, so the page's own check (04-combat-and-turns.js) does not read a road
        # stopped short as a move that never happened: the stretch of road still offers
        # the same town's row, so the page kept the chip and said "The move did not
        # happen" after hours walked and a meeting on the road.
        return _with(resp, {"moved": True})
    if getattr(resp, "status_code", 0) != 200 or c.ended or c.scene.awaiting:
        return resp
    try:
        payload = json.loads(resp.content)
    except (ValueError, TypeError):
        return resp
    if payload.get("unfinished"):
        return resp
    import logging

    logging.getLogger(__name__).warning(
        "a place chip's turn ended without its move and without saying so: %s",
        chip.get("id"))
    return _unfinished(c, resp, [text if typed else _go_line(chip["name"])],
                       keep_chip=True, arrived=False, why=_why_it_did_not_move(c))


def _toward(c, chip: dict, text: str, typed: bool, acting: tuple, claim: str,
            beat: dict):
    """A place chip on Say (I6, owner 2026-09-29: "attach like a spell does and then apply
    when you send"), with the words deciding WHEN in the turn the move happens.

    No words, or only the going ("I slip out quietly", "I run for it"): the engine's own
    door, no model asked where (`_take_the_exit`), the words handed to the narrator as
    the player's line. Otherwise the line is cut into clauses in the order of doing
    (gm/sequence.py) at the move, and each half runs where it belongs:

      * Up to and including the move: planned and run here, through the one spoken-turn
        path, with the move held to the chip's place and put LAST
        (`judgement.travel_to_the_attached`). No clause recognisably the move puts it
        last, because leaving is what usually ends a turn.
      * After the move: planned again at the destination, against the people there, as
        a second turn — "the meaning of the noun phrase depends on where the player is by
        then" (DM4 §34). It cannot be one intent list: validation reads the scene being
        left, where the market's keeper is not.
      * A purchase before the move stops the chain there. A purchase is made on the
        counter's screen after the beat (owner's ruling 2026-09-27), and walking off in
        the same turn would open the next place's counter instead; the chip stays for
        the next Say.

    A half that cannot run stops the rest, as Zork's main loop clears the rest of the
    input on a fatal action (gm/sequence.py): the move stands, and the unrun words go
    back into the pen with a line saying so (`_unfinished`), never silently dropped.
    """
    from gm import sequence

    if not typed:
        return _take_the_exit(c, chip, text)
    parts = sequence.clauses(text)
    at = sequence.move_clause(parts, chip["name"])
    stop = next((i for i, p in enumerate(parts)
                 if (at is None or i < at) and judgement.purchase_sought(p)), None)
    if stop is not None:
        now, later, moves = parts[:stop + 1], parts[stop + 1:], False
    elif at is None:
        now, later, moves = parts, [], True
    else:
        now, later, moves = parts[:at + 1], parts[at + 1:], True
    now_text = sequence.joined(now) or text
    # The beat keeps the words as typed, whatever is done now: cutting it to the first
    # clause dropped the rest from the story (playtest 2026-11-16 #11, #21).

    before = _where(c)
    if not moves:
        # The chip is not spent: it is not drawn on a beat that does not go anywhere.
        beat.pop("attachments", None)
        resp = _plan_and_run(c, now_text, (), claim)
        if resp.status_code != 200:
            return resp
        return _unfinished(c, resp, later or [_go_line(chip["name"])], keep_chip=True,
                           arrived=False)
    mine = dict(chip)
    if chip.get("journey"):
        from . import exits as exits_mod

        if exits_mod.riding(c.engine()):
            mine["pace"] = "ride"
    # The engine's door only for a line that is recognisably the move: "I nod to the
    # watchman" declares nothing either, but it is a nod, and the planner hears it.
    if at is not None and len(now) == 1 and _only_the_going(c, now[0]):
        resp = _take_the_exit(c, chip, now_text)
    else:
        resp = _plan_and_run(c, now_text, (mine,), claim, (dict(chip),))
    if resp.status_code != 200:
        return resp
    moved = _where(c) != before
    if not moved and not c.ended and not c.scene.awaiting:
        # The words before the move ran and the move did not (the engine refused the walk
        # at the end of the list): the move and everything after it come back to the pen
        # with the chip, and the engine's own sentence for why.
        move = [parts[at]] if at is not None else [_go_line(chip["name"])]
        return _unfinished(c, resp, move + later, keep_chip=True, arrived=False,
                           why=_why_it_did_not_move(c))
    if not later:
        return resp
    if c.ended or c.scene.awaiting or c.scene.in_encounter or not moved:
        return _unfinished(c, resp, later, keep_chip=False, arrived=moved)

    later_text = sequence.joined(later)
    # Its own player line, so the turn after the move is a turn of its own to everything
    # that counts them; "continued" because the typed line above already says it, and
    # the page does not draw it twice (02-state.js).
    c.transcript.append({"who": "player", "text": later_text, "kind": "continued"})
    resp2 = _plan_and_run(c, later_text, (), "")
    if resp2.status_code == 200:
        return resp2
    try:
        why = json.loads(resp2.content).get("error") or ""
    except (ValueError, TypeError):
        why = ""
    c.save()
    return _unfinished(c, JsonResponse(_state(c)), later, keep_chip=False, arrived=True,
                       why=why)


def _unfinished(c, resp, later: list, keep_chip: bool, arrived: bool, why: str = ""):
    """The turn's response, plus the words it did not get to: `unfinished` carries them
    back to the pen prefilled (`text`), whether the place chip stays for the next Say
    (`keep_chip`), and the status line the page shows and speaks — "You are at the
    market. Not yet done: buy bread." — so nothing the player wrote is silently lost."""
    from gm import sequence

    todo = sequence.plain(later)
    line = f"Not yet done: {todo}."
    if arrived:
        line = f"You are at {c.engine().here().name}. {line}"
    return _with(resp, {"unfinished": {"text": sequence.joined(later), "line": line,
                                       "keep_chip": keep_chip, "why": why}})


def _gm_answer(c, question: str, shown: str):
    """Answer a question about the game from the engine, and change nothing.

    Not a turn: nothing rolls, the clock does not move, and no NPC acts because the
    player wanted to check their own hit points.

    And deliberately NOT appended to `c.history`. An out-of-character exchange sitting
    in the conversation the narrator reads is, as far as the narrator is concerned, a
    fact about the world — it would write the question and the answer into the fiction
    on the next turn. The page gets it; the model never sees it.
    """
    c.transcript.append({"who": "player", "text": shown, "kind": "aside"})
    engine = c.engine()
    kind, text = gm_answers.answer(c, engine, question)

    if kind == "gm":
        # Nothing in the state and nothing in the books. The player's ruling is that
        # they should be able to ask anything, so the question goes to the GM — clearly
        # labelled, because the one thing that must never blur is which answers are
        # facts and which are somebody's reading of them.
        entry = {"who": "gm", "kind": "aside", "text": _ask_the_gm(c, engine, question),
                 "voiced": True, "voice_name": table_talk.voice()["name"]}
    else:
        # The engine's own answer, said in the GM's voice and held to the record, with
        # the record itself one click below it (play/table_talk.py `voiced_record`).
        entry = table_talk.voiced_record(c, question, text)
    c.transcript.append(entry)
    c.save()
    return JsonResponse(_state(c))


# The engine's own handles for people, as the brief prints them: "(c1)", "c2".
_REF = re.compile(r"\(\s*(c\d+)\s*\)|\b(c\d+)\b", re.I)


def _name_the_refs(text: str, scene) -> str:
    """Every engine ref in an answer replaced with the name it stands for.

    The scene brief names people with their refs — "the apprentice minding the door
    (c1)" — and the model, handed a shorter handle, used it: measured live 2026-09-18,
    "you could focus on the immediate confrontation with c1". Repaired here from the
    scene's own actors rather than the model told not to, because told-not-to is the
    fix that has never held (CLAUDE.md). A bracketed ref after a name is dropped; a
    bare one becomes the name.
    """
    actors = getattr(scene, "actors", None) or {}
    if not actors or not text:
        return text

    def swap(m):
        ref = (m.group(1) or m.group(2)).lower()
        actor = actors.get(ref)
        if actor is None:
            return m.group(0)
        if m.group(1):
            return ""
        return str(getattr(actor, "name", "") or ref)

    return " ".join(_REF.sub(swap, text).split()).replace(" ,", ",").replace(" .", ".")


def _sources_used(hits, said: str) -> list:
    """The hits the answer actually drew on: those whose name, or most of whose name,
    appears in it. A source label is a claim about where the answer came from, and
    measured live 2026-09-18 the label under "who guards the gate" read "Dunvale (city);
    Dustgate (city); Wynreach (city)" — three weak hits the answer never touched; it had
    come from the notes on the town. Naming them as sources would have been a lie the
    code told, which is worse than one the model tells."""
    low = " ".join(str(said or "").lower().split())
    used = []
    for h in hits:
        name = str(h.name or "").lower()
        if not name:
            continue
        words = [w for w in re.findall(r"[a-z0-9'’-]+", name) if len(w) >= 4]
        if name in low or (words and sum(w in low for w in words) * 2 >= len(words)):
            used.append(h)
    return used


def _ask_the_gm(c, engine, question: str) -> str:
    """The model, grounded in the brief, answering out of character.

    No history and no worked examples, deliberately: the examples teach it to write
    scenes, which is the one thing this must not do, and the history is the fiction the
    player has just stepped out of.
    """
    from . import gm_search

    agent = GMAgent(c.world, engine)
    # The sections' facts ride on the agent the way the prose door's do (§2.2); nothing
    # out of character reads them yet, and the brief's text does not change.
    report: dict = {}
    brief = prompts.scene_brief(
        c.world, c.scene, c.location, _recent_events(c.world, c.location),
        here=engine.here(), known=engine.places(), reading=None, player_text=question,
        report=report)
    agent.brief_facts = dict(report.get("facts") or {})
    # The story's own use of a word before the rulebook's, as `answer` does: handed the
    # spell *Veil* as grounding, the model answers about the spell (2026-10-03).
    # A crafting question is grounded on the benches' own rules and the character's track
    # first (owner, 2026-11-17 item 19): the rulebook's "Forge" is not the forge.
    # They ride as the record (last, under "answer from what is above"), and the world
    # search and town notes stay out: measured live, "how does drying work" came back
    # with the town's "some of what the town keeps" note tacked on.
    crafts = gm_answers.craft_facts(c, engine, question)
    found = "" if crafts else "\n".join(gm_answers.story_first(c, engine, question)
                                        or gm_answers.look_up(c, engine, question))
    # What the character would know (2026-09-18, item 9). Public facts are answered.
    # Rumour-grade facts ride ONE secret Knowledge (local) roll per place — DC 15, the
    # Core Rulebook's "common rumour", "Try Again: No" — recorded on the scene so
    # re-asking is fruitless. Hidden facts never reach the model; with the table's
    # `knowledge_offer` rule on, the GM offers them instead, and "tell me anyway"
    # hands over what was withheld last time.
    from rules import houserules as _hr
    from rules.sheet import IllegalSheet

    said_mem = c.scene.said
    allow = {gm_search.PUBLIC}
    if re.search(r"\b(?:tell me anyway|yes,? tell me|say it anyway|go on,? tell me|"
                 r"i want (?:to know|it) anyway|spoil it)\b", question, re.I) \
            and said_mem.get("gm:withheld"):
        allow |= {gm_search.RUMOUR, gm_search.HIDDEN}
        question = str(said_mem.get("gm:withheld_question") or question)
    pc = c.scene.pc()
    place_key = str(getattr(c.location, "id", "") or "")
    if gm_search.RUMOUR not in allow and pc is not None:
        key = f"knows:{place_key}:rumour"
        if key not in said_mem:
            try:
                roll = engine.dice.d20(pc.skill_modifiers("knowledge (local)"),
                                       label="Knowledge (local), rumour", visibility="hidden")
                said_mem[key] = bool(roll.total >= 15)
            except IllegalSheet:
                # Untrained. The Core Rulebook caps an untrained Knowledge check at
                # DC 10 and rumour is DC 15: an untrained character does not know the
                # town's rumours, and this is the rule saying so, not a fault. Found
                # live (2026-09-18) as a 500 on the first `/gm` of the replay.
                said_mem[key] = False
        if said_mem.get(key):
            allow.add(gm_search.RUMOUR)
    allow = frozenset(allow)
    # The narrator's brief carries the town's Shadow Power for the narrator; the
    # out-of-character call gets it with the character's tiers only.
    brief = gm_search.redact(brief, allow,
                             facts=dict(getattr(c.location, "facts", {}) or {}))
    # What the world's own record holds on what was asked (docs/gm-questions.md). Names
    # are found, not matched, by a BM25 index over the world alone; "here" and "this
    # town" are the place the engine knows, and get its whole record as the GM's notes.
    # A question that names a thing the record has nothing on is answered by the code,
    # never by the model — which, told to say "unknown", does so about a third of the
    # time and answers confidently the rest.
    hits = [] if crafts else gm_search.search(c.world, question)
    here = not crafts and (gm_search.asks_about_here(question)
                           or gm_answers.wants_a_reading(question))
    # The place the party stands in is the default subject of a question that names
    # nobody: "who guards the gate" found a town called Dustgate; the gate meant was this
    # one. A proper name with hits is the one case the notes are left out.
    # Out on a hex of open ground, or in its site, "here" is not the town the hex is filed
    # under: playtest 2026-11-20 #11, in the ruins twelve miles out, the town's notes
    # grounded the answer and its footer said "Some of what the town keeps". A question
    # that names the town still finds it through `hits`.
    from rules import hexes as hexes_mod

    out_on_a_hex = hexes_mod.parse_place(str(c.scene.at or "")) is not None
    notes = (gm_search.dossier(c.world, c.location, question, allow=allow)
             if not crafts and not out_on_a_hex
             and (here or not hits or not gm_search.proper_noun(question))
             else "")
    # What the player sees by, and why the light cost them (playtest 2026-11-23 #13): the
    # engine's reading, handed over whenever the light is poor or a blow was lost to it.
    sight = [] if crafts else gm_answers.sight_facts(c, engine)
    # The light facts answer a question about seeing, never a name: in the dark, "/gm who
    # is Zorblax Quixbane" skipped the refusal and the model guessed (prove_build, 0.5.1).
    about_sight = bool(sight) and not gm_search.proper_noun(question)
    if not hits and not found and not here and not crafts and not about_sight:
        unknown = gm_search.unfiled(c.world, question)
        if unknown:
            return gm_search.nothing_filed(question, unknown, notes)
    record = ("\n".join(crafts) if crafts
              else gm_search.passages(c.world, hits, question, allow=allow))
    if sight:
        record = "\n".join(sight) + ("\n\n" + record if record else "")
    # What was kept back, and the line that says so.
    kept: list[str] = []
    if c.location is not None and notes:
        kept += [k for k, _t in gm_search.withheld_from(
            dict(getattr(c.location, "facts", {}) or {}), allow)]
    # Out on a hex, a question that names nothing is about the ground underfoot: the search's
    # loose matches (live 2026-11-20 in the ruins: "the Salt Fever", the world itself, a
    # stranger's secret) are not what was asked about, and their withheld facts printed the
    # town's footer twelve miles from any town (#11).
    for h in (hits if not out_on_a_hex or gm_search.proper_noun(question) else ()):
        kept += [k for k, _t in gm_search.withheld_from(h.facts or {}, allow)]
    withheld_note = ""
    # Only when the question was about the world: a named thing found (`hits`) or the place
    # itself (`here`). Measured on the owner's game of 2026-11-05: "/gm have I been paid
    # already?" got the town's notes as default grounding, so the town's withheld facts
    # tacked "Some of what the town keeps, your character has not learned" onto an answer
    # about the player's own wages.
    if kept and gm_search.HIDDEN not in allow and (hits or here):
        said_mem["gm:withheld"] = sorted(set(kept))
        said_mem["gm:withheld_question"] = question
        if _hr.knowledge_offer():
            withheld_note = ("\n  — There is more here your character wouldn't know yet. "
                             "Say the word (\"tell me anyway\") if you want it, or find "
                             "it out in play: ask around (Diplomacy, an hour or four).")
        elif out_on_a_hex:
            # Gather Information is "canvassing people at local taverns, markets, and
            # gathering places" (CRB, Diplomacy): there are none out here.
            withheld_note = ("\n  — Some of what is known about that, your character has "
                             "not learned. Ask around in a town: Diplomacy, an hour or "
                             "four, and it can be tried again.")
        else:
            withheld_note = ("\n  — Some of what the town keeps, your character has not "
                             "learned. Ask around in play: Diplomacy, an hour or four, "
                             "and it can be tried again.")
    try:
        reply = client.chat(
            prompts.out_of_character_messages(brief, question, found,
                                              notes=notes, record=record,
                                              voice=table_talk.ooc_voice_block()),
            agent.prose_model, agent.prose_host, as_json=False, think=False,
            temperature=0.4, num_predict=380, provider=agent.prose_provider,
            api_key=agent.prose_key)
    except ModelUnavailable as exc:
        # The deterministic backstop: the record itself, unread by any model.
        facts = "\n".join(x for x in (record, notes) if x)
        if facts:
            return f"The GM is not answering ({exc}), so here is the record as it stands:\n{facts}"
        return ("The engine has nothing filed under that, and the GM is not answering: "
                f"{exc}\nIt can always answer these from its own state: "
                + ", ".join(sorted(gm_answers.TOPICS)) + ".")
    said = _name_the_refs(" ".join(str(getattr(reply, "text", "") or "").split()), c.scene)
    if _hr.table_talk() == "off":
        # The table that turned the GM's table talk off asked for no model describing its
        # own body, here too (play/table_talk.py).
        said = table_talk.strip_gestures(said)
    if not said:
        return ("The engine has nothing filed under that, and the GM had nothing to "
                "say either. It can always answer these from its own state: "
                + ", ".join(sorted(gm_answers.TOPICS)) + ".")
    # The sources, named by the code that found them: a 13B model cites its passages
    # correctly less than half the time (ALCE), and the label is the row's to give —
    # for the rows the answer drew on, not every row the search returned.
    used = _sources_used(hits, said)
    sourced = ("\n  — from the world's record: "
               + "; ".join(f"{h.name} ({h.kind})" for h in used)) if used else ""
    # No "The GM, out of character:" prefix since the GM has a voice (2026-11-05): the page
    # labels the aside itself (`voiced`, 02-state.js), and the label in the text read like a
    # form, the opposite of asking your GM.
    return said + sourced + withheld_note


def _cheat(c, wish: str, shown: str):
    """Make the author's sentence true, through the engine like everything else.

    The design question the player asked out loud — "the hard part is perhaps making it
    actually give me the items and/or narrating correctly" — has one answer for both
    halves, and it is the answer this whole app is built on: the model proposes, the
    engine disposes. A cheat that reaches `engine.run` gives real items because `give`
    is the same op a shopkeeper uses, and it narrates correctly because the prose call
    is fed the resulting TELLS and the claims scrubber deletes any sentence stating a
    mechanic no tell backs. A cheat that granted nothing therefore cannot be narrated
    as though it had — for free, from machinery that already existed.
    """
    if not wish:
        return JsonResponse(
            {"error": "Say what is true. For example: /cheat I have 1000 gold"},
            status=400)
    # An aside, as a `/gm` question is: the readers of the player's lines (the companions,
    # the corrections, the table talk) read the fiction's lines only.
    c.transcript.append({"who": "player", "text": shown, "kind": "aside"})
    agent = GMAgent(c.world, c.engine())
    # A wish that is a number is read in code: "/cheat I gain 2000 experience" did
    # nothing twice (items 1 and 20) because no op carried experience and the model
    # had nothing to plan. What the code reads never goes to the model.
    written = judgement.cheat_intents(wish, c.scene)
    if written:
        try:
            intents = judgement.keep_the_authors_numbers(
                agent.engine.validate(written, origin="author:cheat",
                                      origin_name="the author's word"), wish)
            plan = TurnPlan(narration="", intents=intents,
                            repairs=["cheat: read in code, the author's number kept"])
            return _author_turn(c, agent, plan)
        except IntentError as exc:
            c.transcript.pop()
            return JsonResponse({"error": f"That could not be turned into anything the "
                                          f"engine can do. {exc}"}, status=502)
    try:
        plan = agent.plan_cheat(wish, location=c.location,
                                recent_events=_recent_events(c.world, c.location))
    except ModelUnavailable as exc:
        c.transcript.pop()
        return _model_down(exc)
    except IntentError as exc:
        c.transcript.pop()
        return JsonResponse(
            {"error": f"That could not be turned into anything the engine can do. "
                      f"{exc}"}, status=502)
    return _author_turn(c, agent, plan)


def _author_turn(c, agent, plan):
    """A cheat's intents through the engine, and its tells on the page as the author's
    word — never narrated, never in the history, and no NPC turn after it.

    Playtest 2026-11-15 #85: "/cheat give me 40 gold pieces" went through the ordinary
    turn, and the narrator told it in the fiction ("You reach into your purse and take
    forty … gold pieces") and the harbourmaster answered it ("I see the coin. It is a fair
    start…"). A cheat is the author changing the facts, not something the character did:
    it is no event the world saw. So it is told the way the gear buttons tell what they did
    (`_page_tells`), out of the fiction (`who: "table"`, which no narrator reader takes,
    play/table_talk.py), and the history the narrator reads gets nothing of it. What the
    engine now holds — the coin in the purse — is what later turns see, as they see any
    other fact."""
    engine = agent.engine
    undo = c.scene.snapshot()
    try:
        resolution = engine.run(plan.intents)
    except (IntentError, ValueError, KeyError) as exc:
        c.scene.restore(undo)
        c.transcript.pop()
        return JsonResponse(
            {"error": f"The engine refused the GM's intents: {exc}"}, status=502)
    _log_turn(c, plan, resolution)
    tell = _page_tells(c, resolution.outcomes)
    c.transcript.append({"who": "table", "kind": "author",
                         "text": f"By the author's word: {tell}" if tell
                         else "By the author's word: nothing changed."})
    c.save()
    return JsonResponse(_state(c))


def _advance(c, agent, narration, plan, player_input):
    engine = agent.engine
    # The turn either happens or it does not. Resolution applies each intent
    # before it reaches the next, so a list that raises half-way leaves the
    # earlier half standing — and this branch's careful `transcript.pop()` then
    # produced a game whose PROSE was consistent and whose BOARD was not.
    undo = c.scene.snapshot()
    try:
        resolution = engine.run(plan.intents)
        # The engine's tells land on the situation cards they concern — the one
        # place a fact gets onto a card in play, and the model is not it.
        from rules import cards as cards_mod

        cards_mod.touch_from_outcomes(c.scene, resolution.outcomes, turn=len(c.transcript))
        # And an errand's need, from the player's own words, the purse and where they
        # stand: the bed card that never moved (2026-10-03, item 25). Not the author's
        # cheat line and not Continue, which carry no words of the player's.
        said = ("" if player_input == CARRY_ON
                or str(player_input or "").startswith("(the author writes") else player_input)
        moved = cards_mod.errand_progress(c.scene, engine.places(), player_text=said or "",
                                          outcomes=resolution.outcomes,
                                          turn=len(c.transcript))
        if moved:
            c.turn_log.append({"kind": "errand", "facts": moved})
    except (IntentError, ValueError, KeyError) as exc:
        c.scene.restore(undo)
        # Validation is meant to cover everything resolution accepts, so reaching here
        # means the two have drifted apart — which has happened once already (a bare
        # string DC). Report it as a rejected turn rather than a 500, and keep the
        # transcript consistent by dropping the player line that never resolved.
        #
        # `KeyError` was missing while the NPC path three hundred lines down caught all
        # three, and it is reachable from a list that PASSED validation: travel departs
        # an actor, and a later intent in the same list still names them —
        # `self.scene.actors[ref]` raises a bare KeyError('c1'). Django has no exception
        # middleware here, so "I strike him and head for the treeline" was a 500 with a
        # traceback rather than the 502 the rest of this branch is careful to produce.
        c.transcript.pop()
        return JsonResponse(
            {"error": f"The engine refused the GM's intents: {exc}"}, status=502
        )

    # Under intents-first the prose is written in _finish, after the dice — a plan
    # narration appended here too gave the player both beats at once, measured
    # live as "You try — but the moment does not answer" directly above a beat
    # that answered perfectly well. The degraded sentence stays in the plan and
    # lands only through _finish's fallback, when the prose call truly has nothing.
    if narration and not getattr(agent, "intents_first", False):
        c.transcript.append({"who": "gm", "text": narration, "kind": "setup"})
    # What the GM offered this turn. Held on the campaign rather than in the
    # transcript because it is a live prompt, not a thing that was said — and it
    # is replaced every turn rather than accumulating.
    c.suggestions = list(getattr(plan, "suggestions", []) or [])
    c.history.append({"role": "user", "content": player_input})
    # The intents go into history stripped to what happened — op, actor, target — and
    # never the `because`. The full record went in at first, and both playtested models
    # copied their own prior reasons verbatim into new turns: "going over the wall while
    # the lamp is away" attached to a social question one turn later, "you've got an
    # opponent down" on three different attacks across two scenes. A model's own last
    # answer is the strongest template it sees, so the parts that must be written fresh
    # each turn are withheld from it. The full intents still reach the turn log.
    c.history.append({"role": "assistant", "content": json.dumps(
        {"narration": narration, "intents": [_remembered(i) for i in plan.intents]}
    )})
    _remember(c, resolution, player_input)
    _log_turn(c, plan, resolution)

    if resolution.awaiting:
        c.save()
        return JsonResponse(_state(c))

    return _finish(c, agent, resolution, narration, player_input, plan)



def _remembered(i) -> dict:
    """One intent as the history keeps it: op, actor, target — and a `say`'s words, which
    are the player's own line (the user message just above it), so there is nothing of the
    model's to parrot. Playtest 2026-11-17b #22: every remembered say was `{"op": "say",
    "actor": "pc", "target": "c45"}`, a say with nothing in it, and the plans copied the
    shape: 10 refusals of "say: missing required param(s) words" on 4 of round 5's turns,
    seven on one."""
    out = {"op": i.op, "actor": i.actor, "target": i.target}
    if i.op == "say" and (i.params or {}).get("words"):
        out["params"] = {"words": i.params["words"]}
    return out


def _arm_cards(agent, c) -> None:
    """Hand the agent what the situation cards are keyed off: the last few beats the
    player read and their own line, and the turn number. The agent has the scene but
    not the transcript, and the cards scan the transcript (`rules/cards.py`)."""
    recent = [b["text"] for b in c.transcript[-4:] if b.get("text")]
    agent.recent = recent
    # The GM's own passages among the last few, for the scenery step (gm/scenery.py): a
    # thing the player reaches for is "shown here" only in what the narrator wrote — the
    # player's own line naming a shard is not a shard. Twelve entries back, not six: on
    # the live check (2026-10-16) the crates of dried fruit the arrival beat showed were
    # three beats behind a fight, and six entries no longer held them ("not here").
    agent.narrated = [b["text"] for b in c.transcript[-12:]
                      if b.get("text") and b.get("who") == "gm"]
    agent.turn = len(c.transcript)
    # And what happened in the turns the context budget has already cut, so the model
    # is told about them rather than left to notice they are missing.
    agent.ledger = c.ledger


def _realigned(records, kept, text: str) -> list[dict]:
    """Records whose line a rewrite reworded, each moved onto the one untagged quotation
    on the page that shares six in ten of its words (`"realigned": True`)."""
    def words(s: str) -> set[str]:
        return set(re.findall(r"[a-z']+", str(s or "").lower().replace("’", "'")))

    lines = speech_mod.lines(text)
    free = [ln for ln in lines if ln.strip() and not speech_mod.speaker(kept, ln)]
    out: list[dict] = []
    for r in records or []:
        if not r.get("who") or r in kept or any(speech_mod.speaker([r], ln) for ln in lines):
            continue
        mine = words(r.get("line"))
        near = [ln for ln in free if mine and len(mine & words(ln))
                / max(1, len(mine | words(ln))) >= 0.6]
        if len(near) == 1:
            out.append({**r, "line": near[0].strip(), "realigned": True})
            free.remove(near[0])
    return out


def _matter_told(agent) -> bool:
    """Whether the beat could have told the pull's matter: always on a free beat (its
    text is the test, `cards.note_mentions`), and on a planned beat only when a slot that
    carried it — the matter slot, or a reply the matter was folded into — stood."""
    if getattr(agent, "last_narration", "") != "planned":
        return True
    return any(s.get("wrote") and (s.get("key") == "matter" or s.get("not_own"))
               for s in getattr(agent, "last_prose_slots", None) or ())


def _creature_look(c, agent, who) -> str:
    """A creature's look as a page sentence, written once per kind (gm/creature_look.py),
    or "" for a person or a creature with no record."""
    from gm import client as client_mod, creature_look
    from gm.checks import creature_size
    from rules import bestiary

    if bestiary.has_a_people(who):
        return ""
    look = creature_look.held(c.scene, who)
    if not look:
        def size_said(passage, name):
            return creature_size.ask(passage, name, model=agent.prose_model,
                                     host=agent.prose_host, provider=agent.prose_provider,
                                     api_key=agent.prose_key)

        look, notes = creature_look.write(
            who, chat=client_mod.chat, model=agent.prose_model, host=agent.prose_host,
            provider=agent.prose_provider, api_key=agent.prose_key, size_said=size_said)
        if notes:
            c.turn_log.append({"kind": "creature-look", "ref": who.ref, "notes": notes})
        creature_look.keep(c.scene, who, look)
    return creature_look.sentence(who, look)


def _finish(c, agent, resolution, narration, player_input, plan, hand_over=True,
            player_text=None):
    """Narrate what the engine decided, then let the world answer.

    `hand_over` is False for an action that does not end your turn — a free action, a
    toggle, a swift. The combat panel accepted `end_turn: false` and this ran the NPC
    turns anyway, so forming the blood armament (a free action) handed the bear a swing:
    the round moved on while the player still had their standard action in hand.
    """
    if resolution.awaiting:
        c.save()
        return JsonResponse(_state(c))

    # The player moved on: a beat they corrected is settled, its version on the page kept
    # (implicitly — play/corrections.py), before this turn writes the next one.
    from . import corrections

    corrections.settle(c)

    # Which door this turn came through, for the after-the-beat steps (play/aftermath):
    # Continue carries no words of the player's, so a step that logs them logs nothing.
    door = "carry_on" if player_input == CARRY_ON else "turn"
    # `player_text` is "" for a button (the Spells tab, the combat panel): "I cast Burning
    # Hands" written by a button is not the player's own words, and the after-the-beat
    # steps must not read it as if typed (fix-interfaces §3.4, S3's finding).
    if player_text is None:
        player_text = "" if door == "carry_on" else (player_input or "")
    attached = _attached_this_turn(c)

    # The thread first, so the brief below states the engagement this very turn
    # declared — "I follow the guards" must constrain the beat that answers it.
    judgement.update_thread(c.scene, player_input,
                            [o.op for o in resolution.outcomes])
    judgement.note_heat(c.scene, resolution.outcomes, player_input)
    # Coin that changed hands is an agreement the room remembers, written by the engine
    # from its own tell and the player's own "for …" — never by the model. Read back
    # into the scene block until the party moves rooms (item 22).
    for o in resolution.outcomes:
        m = re.search(r"^(.+?) hands (.+?) (\d+) × (gp|sp|cp|pp)\b", o.tell or "")
        if m and player_input and player_input != CARRY_ON:
            tail = re.search(r"\bfor\s+([^.!?]{3,80})", judgement.redact_speech(player_input), re.I)
            line = f"{m.group(1)} paid {m.group(2)} {m.group(3)} {m.group(4)}" \
                   + (f" for {tail.group(1).strip()}" if tail else "")
            agreed = list(c.scene.agreements or [])
            if line not in agreed:
                agreed.append(line)
            c.scene.agreements = agreed[-5:]
    # Bodies age out on their own: two turns' grace to loot and mourn, then the
    # scene lets them go whether or not the player ever says the word "leave".
    swept = agent.engine.tidy_the_fallen()
    if swept:
        c.transcript.append({"who": "gm", "text": " ".join(swept),
                             "kind": "consequence"})
    # And the breath anybody under the water is holding. Beside the fallen because it is
    # the same kind of thing — the engine resolving what happens to a body while nobody
    # is acting on it — and said out loud every rung of the way down, because drowning is
    # the one death in the game that arrives on a schedule and a schedule the player
    # cannot see is just a trapdoor.
    # The round's Swim check first, since going under is what starts the breath clock.
    for line in agent.engine.swim() + agent.engine.breathe():
        c.transcript.append({"who": "gm", "text": line, "kind": "consequence"})
    # Walking away lets the scene go: the dying resolve off-screen and the fallen
    # stay where they fell, whether or not the walk crossed a biome line.
    if judgement.player_departs(player_input):
        left = agent.engine.leave_behind()
        judgement.clear_cast(c.scene)
        if left:
            c.transcript.append({"who": "gm", "text": " ".join(left),
                                 "kind": "consequence"})

    # A companion the player spoke TO answers before the prose is written, out of a fight
    # (in one, their own turn does): what they do is decided as themselves, resolved by
    # the engine, and handed to the prose as tells and a fact (gm/companions.py).
    # First, what the player's words do to a confidence a companion owes (gm/confide.py):
    # asked for, it is their answer this beat; brushed off, it waits.
    heard = _companions_heard(c, player_text, door)
    answered = _companions_answer(c, agent, player_text, resolution, plan, heard=heard)
    outcomes = [o for o in resolution.outcomes if o.tell]
    if getattr(agent, "intents_first", False):
        # The experiment's other half: call 1 wrote no prose, so this call writes the
        # whole turn — and it writes it knowing what the dice did. Runs whether or not
        # there are tells, because a `narrate_only` turn with no prose is a blank page
        # and most town turns are `narrate_only`.
        # Everyone here has a name behind their descriptor and a face before the
        # brief is written — including the people a save holds from before the
        # fields existed (c11 'woman', c16 'woman' on the 2026-09-18 save).
        judgement.name_the_nameless(c.scene, c.world)
        # What each brief section printed, for the narrator checks to read what the model
        # was shown (`BeatContext.brief_facts`, §2.1), and what the player attached to the
        # turn. Handed over as attributes, the way `buying` is, so no agent signature moves.
        report: dict = {}
        brief = prompts.scene_brief(c.world, c.scene, c.location,
                                    _recent_events(c.world, c.location),
                                    here=agent.engine.here(),
                                    known=agent.engine.places(),
                                    # The prose sees the cards in play, never the
                                    # GM's secret ones.
                                    recent=[b["text"] for b in c.transcript[-4:]],
                                    turn=len(c.transcript),
                                    # The one turn a true name is shown: the turn the
                                    # player asks for it (2026-09-19, item 31).
                                    names_for=judgement.names_asked_for(c.scene,
                                                                        player_input),
                                    # And the world's answer when the player went looking
                                    # for somebody who is not here (item 29).
                                    absent=judgement.absent_answer(c.scene, c.world,
                                                                   player_input),
                                    # And the counter the turn opens, when the player
                                    # set out to buy something (`_trade_offer`).
                                    buying=(_buying_note(c, player_input)
                                            or _passage_note(c)),
                                    reading=getattr(agent, "reading", None),
                                    player_text=player_text, report=report)
        agent.brief_facts = dict(report.get("facts") or {})
        agent.attachments = attached
        # The model's own recent prose — the narrator's beats only, with the sentences
        # WE appended to them (a death line, a thread anchor) taken back out. Shown its
        # own backstop or the engine's award line as "what you narrated", the model
        # learns the template (docs/narrator-guards.md D4). Twelve beats, because the
        # phrase check reads twelve and was being handed four.
        earlier = narration_mod.own_prose(c.transcript)
        # Last in the prompt, after the tells (docs/narrator-guards.md D6, D7): the
        # scene as the engine holds it this moment, and — out of fights only, so it
        # can never cost a rewrite mid-combat — the one open matter nearest to hand,
        # chosen in code by how many of the scene's facts point at it.
        from rules import cards as cards_mod

        pull = None
        if not c.scene.in_encounter:
            # Paced by the beat's own outcomes (`cards.note_pace`), and answering at once
            # when the player asked somebody what is going on (gm/news.py) — asked only
            # when this settlement has something to tell.
            from gm import news as news_mod

            asked = bool(cards_mod.news_here(c.scene)) and news_mod.asks_for_news(
                getattr(agent, "reading", None))
            pull = cards_mod.thread_to_pull(
                c.scene, recent=[b["text"] for b in c.transcript[-4:]],
                player_text=player_input, tells=[o.tell for o in outcomes],
                turn=len(c.transcript), outcomes=list(resolution.outcomes), news=asked)
        else:
            cards_mod.note_pace(c.scene, len(c.transcript), False)   # a fight is no lull
        # The purchase the counter's screen opens for after this beat, if any: the review
        # holds the prose to leaving it unsettled (narration.hands_over_goods).
        # Every declared purchase, whether or not a counter opens: nothing is bought in
        # the prose either way.
        agent.buying = judgement.purchase_sought(player_input)
        try:
            text, repairs, prose_attempts = agent.narrate_turn(
                resolution.outcomes, player_input, brief, earlier,
                # On Continue the standing action is a fact of the beat, last in the
                # prompt with the scene as it stands (the ruling, 2026-09-18).
                scene_now=(prompts.scene_now(
                               c.scene, was_clock=getattr(resolution, "clock_before", None),
                               outcomes=resolution.outcomes,
                               gone=_gone_since_narrated(c))
                           + (("\n\n" + judgement.standing_action(c.scene))
                              if player_input == CARRY_ON and judgement.standing_action(c.scene)
                              else "")
                           + (("\n\nWHAT A COMPANION DOES WITH WHAT YOU SAID (decided by "
                               "them, as themselves; the beat shows it in their manner "
                               "and does not change it):\n"
                               + "\n".join(f"{a.name}: {said}" for a, said in answered))
                              if answered else "")),
                pull=pull,
                claim=str(getattr(agent, "false_claim", "") or ""),
                shown=narration_mod.own_prose(c.transcript, tagged=True),
                # How far in this beat is: which of the table's intimate-scene passages
                # are shown turns over with it (gm/intimate.py `select`).
                beat=len(c.transcript),
                # Where the engine carried the scene after the last narrated beat (the
                # downed door), shown as where it stands now (docs/narrator-after-defeat.md).
                since=narration_mod.since_narrated(c.transcript))
        except ModelUnavailable as exc:
            _note_stall(agent, exc)
            text, repairs, prose_attempts = "", [], []
        # The prose call's suggestions win when it made any: under intents-first
        # the plan wrote none, and the page showed no options at all.
        offered = list(getattr(agent, "last_suggestions", []) or [])
        if offered:
            c.suggestions = offered
        # Into the ledger, not the void: a live holding-line turn used to leave
        # no record of why the prose whiffed — the attempts were unpacked into
        # `_` and dropped, so the one diagnosable artefact never existed.
        c.turn_log.append({
            "kind": "prose",
            "chars": len(text or ""),
            # Which narrator wrote it — "free" or "planned" (the owner's switch,
            # gm/planned.py) — so a comparison across a session can split the two. A
            # planned beat that fell back to free says so in `repairs`.
            "narration": str(getattr(agent, "last_narration", "") or "free"),
            # Which open matter was put in front of the model, if any, so an audit
            # can say how often the beat carried it.
            "pull": str((pull or {}).get("title") or ""),
            # How the pull meant the thread to reach the player, and whether the beat gave
            # it up (design D). Only when the pull says: every row before D reads the same.
            **{k: (pull or {})[k] for k in ("approach", "yielded") if k in (pull or {})},
            "repairs": list(repairs or []),
            # The raw reply's tail as well as its head: a reply cut off mid-word shows
            # only at its end, and the head alone could not show "…They'" (item 6,
            # 2026-09-30, found only by reproducing the call). `raw_chars` says how long
            # the whole reply was, which is how a grammar ceiling shows itself.
            "attempts": [{"kind": a.kind, "seconds": round(a.seconds, 1),
                          "model": a.model, "note": (a.note or "")[:300],
                          "raw": (a.raw or "")[:300],
                          **({"raw_tail": (a.raw or "")[-300:]}
                             if len(a.raw or "") > 300 else {}),
                          "raw_chars": len(a.raw or "")}
                         for a in prose_attempts],
            # Whether the intimate scene's briefing fired this beat and how many
            # characters of the owner's passages went in — counts only, never the text
            # (gm/intimate.py). On every beat, so an audit can count the misfires.
            "intimate": (agent.intimate.as_log()
                         if getattr(agent, "intimate", None) is not None else
                         {"fired": False, "mode": "default", "why": "", "demos": 0,
                          "demo_chars": 0}),
        })
        _intimate = getattr(agent, "intimate", None)
        if _intimate is not None and _intimate.fired and not _intimate.as_log()["demos"]:
            c.turn_log.append({"kind": "intimate",
                               "note": "no demonstrations on file",
                               "file": str(intimate_mod.demonstrations_path())})
        elif _intimate is not None and _intimate.mode == "fade":
            c.turn_log.append({"kind": "intimate",
                               "note": "faded: a child is present or named"})
        if not text:
            # Raw tells name the PC — "Initiative: Kesst Vayr..." — and the
            # gemma4 fight audit showed them shipping third-person whenever the
            # prose call whiffed. The fallback gets the same person treatment
            # the prose does.
            pc = c.scene.pc()
            text = " ".join(plain_tell(o.tell, c.scene) for o in outcomes)
            if pc is not None and text:
                text, _ = narration_mod.pc_to_second_person(text, pc.name)
        if not text and plan is not None and plan.narration:
            # A degraded turn (every model attempt failed) carries its honest
            # sentence in the plan; with no tells to dress, this is the one place
            # it can reach the page.
            text = plan.narration
        # A turn where the player SPOKE gets an answer in the fiction, never the
        # parser's holding line. Measured on the 2026-09-08 playtest: every line the
        # player wrote as speech came back as the holding line while actions in the
        # same session worked. TADS 3 guarantees a lowest-priority catch-all topic for
        # exactly this, and Façade carries global deflection mix-ins beside its
        # beat-specific ones; no tradition accepts silence here. See
        # docs/speech-vs-action.md and gm/narration.unanswered_speech.
        # What the floor writes is ours, and is marked as ours on the transcript beat
        # (`added`) so the next prose call is not shown a holding line as "what you
        # narrated just before this". Measured on the 2026-09-17 baseline: the
        # holding line's own six-word phrases recurred across beats like any other tic.
        ours: list[str] = []

        def _floor(reason: str) -> str:
            if judgement.was_speech(player_input):
                repairs.append(f"{reason}: the player spoke, so the answer is theirs")
                line = narration_mod.unanswered_speech(
                    player_input,
                    [a.name for a in c.scene.actors.values() if not a.is_pc],
                    turn=len(c.transcript))
            else:
                repairs.append(f"{reason}: replaced with a holding line")
                line = "The moment holds — nothing new shows itself just yet."
            ours.extend(narration_mod._sentences(line))
            return line

        if not text:
            # A turn may NEVER answer with silence. Measured live: "I talk to
            # the woman" produced no beat at all — the prose call whiffed, there
            # were no tells, no degraded sentence, and the empty string skipped
            # every floor below because they all lived inside `if text`.
            text = _floor("empty turn")
        # Adults only, without exception, whatever the table's content setting: a beat
        # that reads as sexual while a child is in the scene or in the beat is discarded
        # whole — never trimmed, never repaired — and the turn gets the holding line.
        # A beat written under the intimate briefing counts as sexual whatever words it
        # chose: `narration.intimate` is a vocabulary, and measured on the owner's own
        # scene it read none of five intimate beats as sexual, because they were
        # euphemistic. The briefing never fires with a child present or named
        # (`intimate.decide`); this is the guard under it for a child the beat itself
        # brings in.
        briefed = bool(getattr(getattr(agent, "intimate", None), "fired", False))
        if text and (briefed or narration_mod.intimate(text)) \
                and judgement.a_child_in(c.scene, text):
            c.turn_log.append({"kind": "refused-beat",
                               "why": "sexual content with a child in the scene"})
            ours.clear()
            text = _floor("discarded: sexual content with a child in the scene")
        added = list(getattr(agent, "last_added", []) or [])
        if text and answered:
            # The companion's answer on the page, whatever the prose chose. Measured on
            # the companions replay: Bob's answer was "Bob moves to the door, standing
            # perfectly still", handed to the prose as a fact, and the beat never
            # mentioned Bob at all. Detected (the beat does not name them) and put
            # back in their own answer's words, before the closing question.
            from gm import companions as companions_mod

            before = text
            text, put = companions_mod.answers_on_the_page(text, answered)
            if put:
                repairs.append(f"companion answer left off the page: put back for "
                               f"{', '.join(put)}")
                added += narration_mod.added_sentences(before, text)
        if text and not c.scene.in_encounter:
            # How a companion did what they did in this beat, and their own remarks
            # (the owner's rulings of 2026-10-01; gm/companions.py).
            text, more_repairs, more_added = _companions_on_the_page(
                c, agent, text, answered, plan, resolution, heard=heard,
                player_text=player_text)
            repairs += more_repairs
            added += more_added
        if text:
            before = text
            # Named by the engine: only a bound person in the scene is anchored, by
            # their own name (`keep_the_thread`, 2026-10-16).
            text, anchored = narration_mod.keep_the_thread(text, c.scene.thread,
                                                           said=c.scene.said,
                                                           actors=c.scene.actors)
            if anchored:
                repairs.append(f"the thread held: re-tethered {anchored!r}")
                added += narration_mod.added_sentences(before, text)
            # The engine's place, not the thread's: `thread["where"]` was a second
            # writer of where the party is and is gone. Skipped on the turn the party
            # ARRIVES — `here()` is already the destination when the prose runs, and
            # the rewrite would turn "you walk into the tavern" into "walk through
            # the tavern" on the one beat that is genuinely an arrival.
            arrived = any(
                o.op == "travel" and any(
                    e.get("kind") == "biome" and e.get("place") != e.get("was_place")
                    for e in (o.effects or []))
                for o in resolution.outcomes)
            text, rewrit = narration_mod.already_there(
                text, "" if arrived else agent.engine.here().name)
            if rewrit:
                repairs.append("arrivals at the place they already stand: "
                               f"rewrote {len(rewrit)}")
            # The floor of last resort. Measured live on a Continue: the model
            # echoed the instruction itself, the groomers compressed the echo,
            # and the beat that shipped was "You take scene on." — four words
            # against a 600-character scene floor every earlier gate is supposed
            # to hold. A beat this short with no dice behind it is not a beat.
            if len(text.strip()) < 60 and not outcomes:
                text = _floor("beat too short to stand")
            # The beat is final; whoever it introduced is on the books now —
            # and on the board: a noted person the engine does not hold cannot
            # be attacked, addressed or found again.
            # Whoever the plan introduced is on the ledger first, so the prose describing
            # them reads as somebody already here, not a newcomer to book again.
            booked_in = judgement.book_introduced(c.scene, resolution.outcomes,
                                                  turn=len(c.transcript))
            # The over-use measurement (an op always on offer gets over-called — Labyrinth,
            # When2Call): who the plan introduced, and whether the prose then used them.
            if booked_in:
                c.turn_log.append({"kind": "introduced", "who": booked_in,
                                   "in_prose": [bool(judgement._role_head(w)) and
                                                judgement._role_head(w) in text.lower()
                                                for w in booked_in]})
            # The ledger the brief reads ("ALSO PRESENT"). Not who is new or here: since
            # 2026-10-03 that is the beat reader's answer (gm/beat_reader.py), recorded and
            # given bodies in the "people" stage below (play/aftermath/seen_people.py).
            # `record_people` used to do it here from this ledger's phrases, deciding seen
            # or heard with `seen_in_beat`'s cue words and `only_a_predicate` — and "He is
            # a large man" made a second smith the day the last of those rules was written.
            judgement.note_cast(c.scene, text, turn=len(c.transcript))
            from rules import population

            # Every search for somebody that found nobody this turn, so the synonym table
            # (content/people/synonyms.json) grows from what real play missed.
            c.turn_log.extend(population.drain_misses())
            # The quirk rests once the page has shown it (engine-held cadence, like a
            # `respeakdelay`: a small model cannot count "now and then"), and a trait the
            # page names outright instead of showing is counted — measured before any
            # repair is written for it.
            shown = population.note_quirks_shown(c.scene, text, len(c.transcript))
            named = {r: population.traits_named(population.of_ref(c.scene, r), text,
                                                c.scene.actors[r].name)
                     for r in c.scene.actors if population.of_ref(c.scene, r)}
            named = {r: w for r, w in named.items() if w}
            if shown or named:
                c.turn_log.append({"kind": "manner", "quirks_shown": shown,
                                   "traits_named": named})
            _log_mentions(c, agent)
            attribution = getattr(agent, "attribution", None)
            # A speaker tag the beat reader contradicts is withdrawn before anything reads
            # it — the bodies of the "people" stage and the hails after it (item 15,
            # 2026-10-03: six beats of "the man" tagged to the servant, each one opening a
            # conversation with him). Where `judgement.doubt_tags` ran its patterns.
            from gm import beat_reader

            if isinstance(attribution, beat_reader.Reading):
                c.turn_log.extend(beat_reader.reconcile_tags(attribution, agent.last_said))
            # A name given in play renames the panel ("call me Kael", 2026-09-18) — read
            # by the beat reader and taken in the "people" stage, after the newcomers it
            # names have bodies (play/aftermath/seen_people.py). `apply_introductions`
            # read it here by pattern until 2026-10-03.
            # The after-the-beat steps' "people" stage (play/aftermath, §2.3): here, and
            # not with the "beat" stage below, because a speaker the page made real has to
            # exist before `hailed_by` reads who spoke to the player. `said` is the live
            # list `hailed_by` reads next.
            _after_the_beat(c, agent, "people", door, text=text, said=agent.last_said,
                            player_text=player_text, attachments=attached,
                            attribution=attribution, outcomes=resolution.outcomes,
                            turn=len(c.transcript))
            # Somebody who spoke to the player in this beat is in conversation with
            # them from here, until the player takes their leave (2026-09-24). Through
            # the engine's one door, so the panel and the refusals read the same state.
            for ref in judgement.hailed_by(c.scene, text, said=agent.last_said):
                who = c.scene.actors.get(ref)
                opened = c.engine().join_talk(who, how="they spoke to you") if who else ""
                if opened:
                    repairs.append(f"in conversation: {who.name} spoke to the player")
            # And a face for anybody this beat used and did not describe — not only
            # whoever arrived in it. The condition is "not described yet", held on the
            # actor (`described`), so the keeper behind the counter, the opening
            # companion, a scheme's cast and everyone promoted on an earlier turn are
            # covered as well as a fresh arrival (2026-09-19, item 32: "Drenn Ironvale
            # and the merchant are in scene without having been described"). The line is
            # the world's own — the resident's Appearance fact, or their people's body
            # line — so the next beat cannot re-invent them.
            owed = set(judgement.settle_descriptions(c.scene, text, player_input, attribution=getattr(agent, "attribution", None)))
            # The one the player looked over owes a face too, whether or not she is new
            # here: "I look the woman in the doorway over carefully".
            looked = judgement.examined(player_input, c.scene)
            if looked and looked in c.scene.actors and narration_mod.faceless(text, c.scene.actors[looked].name):
                owed.add(looked)
            # One appended line a beat, and never the same sentence twice. Measured live
            # 2026-09-19 (run 4 of the group-7 check): the beat ended with "The woman:
            # Orc: Powerfully built, prominent lower tusks…" and then "The girl with the
            # cup: Orc: Powerfully built, prominent lower tusks…" — identical, because the
            # export gives the Orc people exactly ONE body sentence and there is nothing
            # to vary. The backstop is a floor, not an appendix: whoever is still owed one
            # gets it on the beat they next act in, and the person the player LOOKED at is
            # taken first because they asked.
            # And every creature here and seen that has never been described, named on the
            # page or not: the ramidreju fought in the tower was on no page until it bled
            # out (playtest 2026-11-23 O1). Its look is written on first sight, from its
            # own record (gm/creature_look.py), and once per kind.
            owed |= set(judgement.creatures_unseen_described(c.scene))
            for ref in ([looked] if looked in owed else []) + sorted(owed - {looked}):
                who = c.scene.actors.get(ref)
                if who is None:
                    continue
                if c.scene.sees_nothing(c.scene.pc(), who):
                    # Unseen in the dark (playtest 2026-11-16 #57): owed, not given, so
                    # the face comes on the first beat there is light to see it by.
                    continue
                kin = str(getattr(who, "from_template", "") or "")
                if not getattr(who, "appearance", "") and kin and any(
                        o is not who and getattr(o, "described", False)
                        and str(getattr(o, "from_template", "") or "") == kin
                        for o in c.scene.actors.values()):
                    # Its kind is described already: the second of two chickens.
                    who.described = True
                    continue
                look = "" if getattr(who, "appearance", "") else _creature_look(c, agent, who)
                if look:
                    line = look
                    text = narration_mod.place_the_face(text, who.name, line, ref=ref,
                                                        attribution=attribution)
                    ours.append(line)
                    who.described = True
                    repairs.append(f"nobody stands here undescribed: added {who.name}'s "
                                   "look from its own record")
                    break
                if not getattr(who, "appearance", ""):
                    continue
                # The people's line once per campaign; after that this person's own
                # details (rules/faces.py, "a people described once").
                from rules import faces as faces_mod

                shown = faces_mod.for_the_page(
                    who.appearance,
                    faces_mod.people_seen_before(who, c.scene.people.values()))
                line = narration_mod.a_face_for(who.name, shown)
                # What they wear and carry, their build and looks, in code beside the face
                # (`gm.person_look.sentence`, the owner's ask of 2026-11-28): in the brief
                # alone the narrator used it on 0 of 12 probe pages.
                from gm import person_look

                gear = person_look.sentence(who, c.scene) if line else ""
                line = f"{line} {gear}" if gear else line
                if not line or who.appearance in text or shown in text:
                    # Their people's line is already on the page. Not marked described —
                    # it may have been said of somebody else — but not said twice either.
                    continue
                # Where the person is first seen, not at the end of the beat. Reported
                # 2026-09-22: "the description of Ashla is tagged to the end as an after
                # thought ... if she was next to drenn she should have been described
                # right after i saw drenn."
                text = narration_mod.place_the_face(text, who.name, line, ref=ref,
                                                    attribution=attribution)
                ours.append(line)
                who.described = True
                repairs.append(f"nobody stands here undescribed: added {who.name}'s "
                               f"face from the world's own body line")
                break
            # Ruskin's write-back: a card the beat carried is marked mentioned, and
            # its urgency starts again from here. The cooldown falls out of it.
            carried = cards_mod.note_mentions(c.scene, text, turn=len(c.transcript))
            # And a quest the pull carried to the player is heard from this beat on: in
            # their Journal as offered, in the brief as put to them, and theirs to take
            # up (`cards.note_heard`; the owner's report of 2026-10-27). On a planned beat
            # only when the slot that carried it stood: measured live the same day, the
            # budget dropped the matter slot, a scheme's own tell named the giver, and the
            # name alone counted as carrying the quest.
            if not _matter_told(agent):
                carried = []
            cards_mod.note_heard(c.scene, pull, carried, turn=len(c.transcript))
            # A town's trouble shown: what this beat showed of it is kept on its card, so
            # the next showing is another incident, and it rests from here (`note_shown`).
            if pull and pull.get("ambient"):
                shown = next((sl.get("wrote") for sl in getattr(agent, "last_prose_slots",
                                                                None) or ()
                              if sl.get("key") == "matter" and sl.get("wrote")), "")
                if shown and getattr(agent, "last_narration", "") == "planned":
                    cards_mod.note_shown(c.scene, pull["id"], shown, turn=len(c.transcript))
            # And whoever the beat says stopped watching is in the fight, with their
            # kind: "the second guard draws" is a second guard on the initiative.
            for ref, side in judgement.joiners(c.scene, text):
                if agent.engine.join_fight(ref, side):
                    repairs.append(f"{c.scene.actors[ref].name} joined the fight "
                                   f"on {'your' if side == 'pc' else 'their'} side")
                    agent.engine.rally(ref)
            # A blow at the player is declared in the plan now, and rolled before the
            # prose (`Engine._their_first_blow`); the prose never opens a fight. Measured
            # 2026-09-25 on the provoke script: the plan declared the real blows, and the
            # one blow this door read out of the prose was a man slamming his fist on
            # the bar — a fight opened on furniture. The prose call rewrites or cuts an
            # undeclared blow (`GMAgent._undeclared_blows`); anything still read here is
            # logged, never opened.
            struck_lines: list[str] = []
            for ref, sentence in judgement.attacked_by(c.scene, text):
                c.turn_log.append({"kind": "npc-opener", "ref": ref,
                                   "sentence": sentence[:300], "opened": False,
                                   "note": "a blow read in the prose and not declared "
                                           "in the plan: logged, not opened"})
            # `added`: the sentences that are ours, so the next turn's `earlier` can
            # leave them out of what the model is shown as its own.
            added = added + ours
            # Who said which line, as the prose call tagged it — the lines still in the
            # beat after every rewrite, so the record never names a line the page lacks.
            # Once each: a rewrite that kept a tagged line lifts it a second time.
            said = []
            for r in getattr(agent, "last_said", None) or []:
                if r["who"] and r not in said and any(speech_mod.speaker([r], ln)
                                         for ln in speech_mod.lines(text)):
                    said.append(r)
            # A tagged line a rewrite reworded is re-aligned to the one untagged quote
            # that is mostly its words, rather than dropped: at beat 49 of the
            # 2026-09-30 playtest a polish edited a tagged quote and the line lost its
            # speaker (item 1, cause 4). Conservative on purpose — six in ten words
            # shared, and exactly one candidate — because a wrong speaker is worse
            # than none.
            said += _realigned(getattr(agent, "last_said", None) or [], said, text)
            c.transcript.append({"who": "gm", "text": text, "kind": "setup",
                                 **({"added": added} if added else {}),
                                 **({"said": said} if said else {})})
            beat_at = len(c.transcript) - 1
            # The measurement the tags are judged by: how many lines the prose call tagged,
            # how many were booked from the page, and who hailed the player.
            c.turn_log.append({"kind": "speech-tags",
                               # The model's tags only: a line `speaker_real` read off
                               # the page (`"from": "page"`) is counted apart, so the
                               # tagging rate stays the model's (G2, 2026-09-29).
                               "tagged": len({(r["who"], r["to"], r["line"])
                                              for r in agent.last_said
                                              if r["who"] and r.get("from")
                                              not in ("page", "interject", "confide")}),
                               **({"read_off_page": read_off} if (read_off := sum(
                                   1 for r in agent.last_said
                                   if r.get("from") == "page")) else {}),
                               # Tags naming nobody here: the model's own claim, kept.
                               "unknown_refs": sorted({r.get("was", "")
                                                       for r in agent.last_said
                                                       if not r["who"]}),
                               "on_the_page": len(said),
                               "lines": len(speech_mod.lines(text)),
                               # Every hail is a booked line now (the tags, and the beat
                               # reader's speakers); `hails_guessed`, the untagged-line
                               # pattern it was measured against, retired with it.
                               "hails_tagged": judgement.hailed_by(c.scene, text, said=said)})
            # The "beat" stage: the beat is on the transcript now, with the lines kept on
            # it, so a step can index it (the conversation log, F) and `c.suggestions` is
            # already this turn's (D).
            _after_the_beat(c, agent, "beat", door, text=text, said=said,
                            player_text=player_text, attachments=attached,
                            attribution=attribution, outcomes=resolution.outcomes,
                            beat_index=len(c.transcript) - 1,
                            # The number the rest of this beat's bookkeeping used: the
                            # transcript's length before the beat went onto it.
                            turn=len(c.transcript) - 1)
            c.history.append({"role": "assistant", "content": text})
            # What wrote this beat, for "That's wrong": the remake is asked with the same
            # tells and brief, and the training record carries the whole prompt.
            corrections.remember_input(c, beat_at, agent=agent, player_input=player_input,
                                       brief=brief, facts=[o.tell for o in outcomes])
            # And every slot the tells check caught breaking a tell, for the machine-
            # corrections training log (the owner, 2026-11-02): spent once logged, so a
            # later beat the free narrator writes never logs this one's again.
            corrections.log_auto(c, beat_at, agent=agent, player_input=player_input,
                                 brief=brief, facts=[o.tell for o in outcomes])
            agent.last_tells_remade = []
            for line in struck_lines:
                c.transcript.append({"who": "gm", "text": line, "kind": "consequence"})
            # What became of a struck item, when the beat did not say. Read off the
            # tell's own words (law three): "…'s club takes 15 through hardness 5
            # (0/10 left): destroyed — in pieces." Measured on the third live replay:
            # the club was in pieces and the beat said the wood "groaned".
            for o in outcomes:
                m = re.search(r"'s (\w[\w ]*?) takes \d+ through hardness", o.tell or "")
                if m and not narration_mod.item_fate_on_the_page(text, m.group(1)):
                    line = plain_tell(next(
                        s for s in re.split(r"(?<=[.!?])\s+", o.tell)
                        if "through hardness" in s), c.scene)
                    pc = c.scene.pc()
                    if pc is not None:
                        line, _ = narration_mod.pc_to_second_person(line, pc.name)
                    c.transcript.append({"who": "gm", "text": line,
                                         "kind": "consequence"})
                    repairs.append(f"the item's fate left off the page: said what became "
                                   f"of the {m.group(1)}")
    elif outcomes:
        try:
            text, attempt = agent.narrate_outcome(narration, outcomes, player_input)
        except ModelUnavailable as exc:
            # The tell renders raw and play continues. The narrator is a garnish on a
            # game that works without it.
            _note_stall(agent, exc)
            text = ""
        if not text:
            pc = c.scene.pc()
            text = " ".join(plain_tell(o.tell, c.scene) for o in outcomes)
            if pc is not None and text:
                text, _ = narration_mod.pc_to_second_person(text, pc.name)
        c.transcript.append({"who": "gm", "text": text, "kind": "consequence"})
        c.history.append({"role": "assistant", "content": text})

    _point_to_the_bench(c, resolution.outcomes)

    if plan is not None:
        _log_turn(c, plan, resolution, replace=True)
    else:
        c.turn_log.append(history_mod.stamp(c, {
            "kind": "resolution", "outcomes": [o.as_dict() for o in resolution.outcomes]}))

    # A battle that just JOINED is not a turn that just ENDED. The deferred first
    # swing left the player holding the action they declared; running the NPC loop
    # here would hand the other side the first blow the announcement promised the
    # player. They act at the combat panel; the loop runs when that turn ends.
    # Not a battle a COMPANION joined in answer to the player's words (`_companions_answer`):
    # the companion holds the turn they declared, and the order carries on from them to
    # the player — left un-run, the turn sat on Bob while the player typed (replay,
    # 2026-10-01).
    from gm import companions as companions_mod

    joined = any(e.get("kind") == "battle_joined"
                 and not companions_mod.is_companion(c.scene.get(e.get("ref") or ""))
                 for o in resolution.outcomes for e in (o.effects or []))
    # Unless the declared blow was rolled in this same batch (`Engine._their_first_blow`:
    # the arrow since 2026-10-01, the thrown thing since 2026-10-16). Then the action the
    # announcement promised is spent, and holding the turn gave the player a second blow
    # before the other side moved at all — the hurled cobblestone, then a full attack at
    # the panel, with the shopkeeper never acting (live, 2026-10-16). The turn ends here.
    if joined and _told_by_its_blows(resolution):
        joined = False
    # A fight joined with the turn on somebody else — the order's top when the player
    # squared off and lost initiative, or an aware foe's surprise round — is theirs to
    # take now; held, the bar sat on "waiting on the spy" with nothing to press.
    pc_now = c.scene.pc()
    theirs_first = (joined and c.scene.in_encounter and pc_now is not None
                    and c.scene.current_ref() not in (None, pc_now.ref))
    if ((hand_over and not joined) or theirs_first) \
            and not _only_spoke(c.scene, resolution):
        _run_npc_turns(c, agent)
    # A death outside a fight — the law's sentence carried out (rules/trial.py) — ends the
    # campaign in this reply, as a death on the creatures' turns does inside one. Measured
    # live 2026-11-01: "Corvin T. is hanged for murder. Corvin T. is dead." and the page went
    # on offering "What do you do?"; only the NEXT line reached the death screen.
    _the_player_died(c)
    # The GM's own voice under the beat (owner, 2026-11-05), when the table's house rule
    # asks for it: fed only the PC's outcomes as the player saw them, never added to the
    # history, and silent on any failure (play/table_talk.py).
    table_talk.after_the_beat(c, agent, resolution)
    if plan is not None:
        c.last_intent_signature = judgement._signature(plan.intents)
    c.save()
    # The turn is finished and on disk; now the event watcher may look at it. A daemon
    # thread and snapshots only — this call never blocks the response, and the model's
    # answer lands through `watcher.drain` on a later request, staleness-checked.
    watcher.kick(c)
    if getattr(agent, "stalled", ""):
        # The page shows it as it shows a stall before the turn, "Make a report" beside.
        return JsonResponse({**_state(c), "stalled": agent.stalled})
    return JsonResponse(_state(c))


def _point_to_the_bench(c, outcomes) -> None:
    """After a typed craft (the engine's `make`, rules/typed_craft.py), a line under the beat
    with the craft's bench on a button: the owner's "we should try to direct people to the
    forge menu" (2026-10-28).

    Offered, not opened. The counter opens itself on a purchase (`_trade_offer`) because a
    purchase cannot happen anywhere else; a typed craft has already happened — the item is
    in the pack, or the refusal says why not — and a bench thrown open over the table would
    cover the beat that says so. No source was found for which games auto-open a detailed
    crafting screen after a quick craft and which offer it (docs/typed-crafting.md); Inform's
    model is a report that says what happened and stops. One line per bench, after the beat,
    so it is never the narrator's to write and never on the page twice."""
    from rules import typed_craft

    seen: list[str] = []
    for o in outcomes or ():
        if getattr(o, "op", "") != "make":
            continue
        for e in o.effects or ():
            if e.get("kind") == "bench" and e.get("bench") and e["bench"] not in seen:
                seen.append(e["bench"])
                # Kind "benchline", never "bench": the page draws a beat's kind as its
                # class, and `.bench` is the herb bench's full-screen layer (position fixed,
                # z 35). Measured live 2026-10-28 by tools/table_hit_test.js: a line of
                # kind "bench" covered the table's people buttons, the 0.2.13 defect.
                c.transcript.append({"who": "gm", "kind": "benchline", "bench": e["bench"],
                                     "text": typed_craft.bench_line(str(e.get("craft")
                                                                        or ""))})


def _companions_heard(c, player_text: str, door: str) -> dict:
    """What the player's words this turn do to a confidence a companion owes
    (`confide.heard`): {"invited", "brushed", "not_ready"} refs. Out of a fight and on a
    typed turn only; a brush-off is logged, because "not now" leaving a share waiting is a
    rule the player cannot see."""
    from gm import confide as confide_mod

    empty = {"invited": [], "brushed": [], "not_ready": []}
    if c.scene.in_encounter or door != "turn":
        return empty
    got = confide_mod.heard(c.scene, c.transcript, player_text, len(c.transcript))
    for ref in got["brushed"]:
        c.turn_log.append(history_mod.stamp(c, {"kind": "companion-confide", "ref": ref,
                                                "event": "brushed off"}))
    return got


def _companions_answer(c, agent, player_text: str, resolution, plan,
                       heard: dict | None = None) -> list[tuple]:
    """Out of a fight, each companion the player's words were spoken TO answers, as
    themselves, before the prose is written. Returns (actor, their answer) pairs for the
    prose call's facts and its backstop; their resolved outcomes join `resolution` so the
    prose has the tells.

    The owner's ruling (2026-10-01): companions "take spoken orders as their character
    dictates they would or would not and interpret those orders according to their
    character as well". Measured before this (companions replay): "Drover, sneak up
    behind that thug and lift his purse for me" was planned as the player's `say` and a
    `narrate_only` — nobody decided anything, and the prose had the timid drover melt
    into the shadows like a cutpurse.

    Detected in code (`companions.addressed`: a vocative, or a verb of telling before the
    name), answered by one targeted call each (`GMAgent.companion_answer`), resolved by the
    engine. A companion the plan already acts for is left to the plan; at most two answer
    a line. Any failure costs only the answer — the prose then writes the moment as ever.
    """
    from gm import companions as companions_mod

    scene = c.scene
    if scene.in_encounter or not (player_text or "").strip() or resolution.awaiting \
            or player_text == CARRY_ON:
        return []
    planned = {i.actor for i in (getattr(plan, "intents", None) or []) if i.actor}
    heard = heard if heard is not None else {}
    lines: list[tuple] = []
    # Asked what was on their mind, a companion's answer IS the confidence, written here,
    # before the prose, so the beat carries it as their answer. Measured on the first live
    # replay: written after the prose instead, the beat had already answered "Drover,
    # what is it?" in the drover's voice with a story about a spooked girl in a cage, and
    # the confidence followed it — two answers, one invented.
    from gm import confide as confide_mod

    for ref in (heard.get("invited") or ())[:1]:
        due = confide_mod.due(scene, c.transcript, resolution.outcomes, invited=[ref])
        actor = scene.get(ref)
        if not due or actor is None:
            continue
        agent.engine = c.engine()
        said = _confide_line(c, agent, due, place=agent.engine.here(),
                             player_text=player_text)
        if said:
            heard["confided"] = (ref, said)
            heard["confided_topic"] = due["topic"]
            lines.append((actor, said))
    for ref in companions_mod.addressed(scene, player_text)[:2]:
        actor = scene.get(ref)
        if actor is None or ref in planned:
            continue
        # Asked for what they said was on their mind: their answer this beat is the
        # confidence itself (above), never an ordinary answer call, which is not told
        # their life and would make one up. When the confidence would not hold this beat,
        # their ordinary answer is told they are not ready to say, for the same reason.
        if (heard.get("confided") or ("",))[0] == ref:
            continue
        agent.engine = c.engine()
        try:
            answer = agent.companion_answer(ref, player_text, location=c.location,
                                            recent_events=_recent_events(c.world,
                                                                         c.location),
                                            not_ready=ref in (heard.get("not_ready") or ())
                                            or ref in (heard.get("invited") or ()))
        except (ModelUnavailable, IntentError) as exc:
            c.turn_log.append({"kind": "companion-answer", "ref": ref,
                               "error": str(exc)[:400]})
            continue
        undo = scene.snapshot()
        try:
            more = agent.engine.run(answer.intents)
        except (IntentError, ValueError, KeyError) as exc:
            scene.restore(undo)
            c.turn_log.append({"kind": "companion-answer", "ref": ref,
                               "error": f"resolution: {str(exc)[:400]}"})
            continue
        if more.awaiting:
            # Only the player's own dice suspend; a companion's never should. Undone
            # rather than left half-resolved if it ever does.
            scene.restore(undo)
            continue
        resolution.outcomes.extend(more.outcomes)
        # An answer that OPENED a fight is told by the engine ("Battle is joined: Bob
        # squares off against the thug. Nothing has landed yet"); its wind-up handed to
        # the prose as a fact ("strikes at the thug's midsection") had the page land
        # the blow no die had rolled (replay, 2026-10-01). The tell carries it alone.
        opened = any(e.get("kind") == "battle_joined"
                     for o in more.outcomes for e in (o.effects or []))
        c.turn_log.append(history_mod.stamp(c, {
            "kind": "companion-answer", "ref": ref, "said": player_text[:400],
            "seconds": round(answer.seconds, 1),
            "attempts": [{"kind": a.kind, "seconds": round(a.seconds, 1),
                          "model": a.model} for a in answer.attempts],
            "rejections": list(answer.rejections),
            "narration": answer.narration,
            "intents": [i.as_dict() for i in answer.intents],
            "outcomes": [o.as_dict() for o in more.outcomes]}))
        if answer.narration and not opened:
            lines.append((actor, answer.narration))
    return lines


def _companions_on_the_page(c, agent, text: str, answered, plan, resolution, *,
                            heard: dict | None = None, player_text: str = ""
                            ) -> tuple[str, list[str], list[str]]:
    """Out of a fight, after the beat is written: (1) a companion who acted in it — the
    one the player spoke to (`answered`), or one the plan acted for — does it in their
    own manner on the page, repaired by one targeted call when the beat reads as if
    anybody did it; (2) at most one companion speaks up unasked, when the code says a
    remark is due (`companions.interjection_due`), put before the closing question and
    booked in the conversation log as their speech (`src: "interject"`).

    The owner's rulings, 2026-10-01: "they can comply but it should be narrated that they
    did so in a way that was timid and matched their background" and "they should also
    interject their opinions on the things going on or the places we go". Returns
    (text, repairs, sentences that are ours)."""
    from gm import companions as companions_mod

    scene = c.scene
    repairs: list[str] = []
    added: list[str] = []
    acted = [a for a, _ in answered or ()]
    for i in getattr(plan, "intents", None) or ():
        who = scene.actors.get(i.actor or "")
        if (companions_mod.is_companion(who) and i.op != "narrate_only"
                and who not in acted):
            acted.append(who)
    for who in acted[:2]:
        pole = companions_mod.dominant_pole(scene, who)
        if not pole or not companions_mod.their_sentences(text, who) \
                or companions_mod.shows_manner(text, who, pole):
            continue
        op = next((i.op for i in getattr(plan, "intents", None) or ()
                   if i.actor == who.ref), "")
        before = text
        text, notes, _ = agent.manner_of(text, who, ordered=True, op=op)
        repairs += notes
        added += narration_mod.added_sentences(before, text)

    # Whether the party walked somewhere new this beat: the travel outcome's own record,
    # read the way the `already_there` check below reads it (engine bookkeeping, kept out
    # of gm/ by the third law's ratchet).
    moved = any((o.op in ("journey", "call_on") and o.status != "refused")
                or (o.op == "travel" and any(
                    e.get("kind") == "biome" and e.get("place") != e.get("was_place")
                    for e in (o.effects or [])))
                for o in resolution.outcomes)
    # A companion's own life first (gm/confide.py): a confidence the player asked for, one
    # owed, a reminder, or a lead-in. It takes the ordinary remark's place on its beat.
    text, said_it = _companions_confide(c, agent, text, resolution, answered=answered,
                                        moved=moved, heard=heard, player_text=player_text,
                                        repairs=repairs, added=added)
    if said_it:
        return text, repairs, added
    due = companions_mod.interjection_due(
        scene, c.transcript, resolution.outcomes, answered=answered,
        talking=agent.engine.talking_to(), moved=moved)
    if not due:
        return text, repairs, added
    who = scene.actors[due["ref"]]
    # Never their wants: the shortcut that put them into one remark in three is gone
    # (`companions.interject_facts`); they are confided, gated, after a warm-up.
    place = agent.engine.here() if due.get("reason") == "arrived" else None
    facts = companions_mod.interject_facts(scene, who, due, place=place, beat=text)
    line, attempts, rejections = agent.companion_interject(due["ref"], facts)
    c.turn_log.append(history_mod.stamp(c, {
        "kind": "companion-interject", "ref": due["ref"], "reason": due["reason"],
        "line": line, "rejections": rejections,
        "attempts": [{"kind": a.kind, "seconds": round(a.seconds, 1), "model": a.model}
                     for a in attempts]}))
    if not line:
        return text, repairs, added
    text = _say_on_the_page(agent, text, due["ref"], line, "interject", added)
    repairs.append(f"{who.name} spoke up ({due['reason']})")
    return text, repairs, added


def _say_on_the_page(agent, text: str, ref: str, line: str, src: str, added: list) -> str:
    """A companion's unasked line on the page, before the closing question, booked as their
    speech for the conversation log with its source (`interject`, `confide`)."""
    before = text
    text = narration_mod.put_before_the_hand_back(text, line)
    added += narration_mod.added_sentences(before, text)
    quoted = [line[s:e] for s, e in speech_mod.spans(line)]
    if getattr(agent, "last_said", None) is None:
        agent.last_said = []
    agent.last_said.append({"who": ref, "to": "", "from": src,
                            "line": " ".join(q.strip("\"“”'‘’ ") for q in quoted)})
    return text


def _companions_confide(c, agent, text: str, resolution, *, answered, moved: bool,
                        heard: dict | None, player_text: str, repairs: list,
                        added: list) -> tuple[str, bool]:
    """At most one companion says something of their own life this beat, when
    `confide.due` says so: the call writes it, `confide.refusal` holds it, and only a line
    that held moves their disclosure track (`rules.confiding`) — a lead-in or hint marks
    the topic hinted and the share owed; a share marks it told, for good. Returns (text,
    whether anything was said)."""
    from gm import confide as confide_mod
    from rules import confiding, population as population_mod

    scene = c.scene
    asked = (heard or {}).get("confided")
    if asked:
        # The share the player asked for was written before the prose, as this
        # companion's answer (`_companions_answer`): here it is only held to the page and
        # booked as a confidence.
        ref, line = asked
        who = scene.actors.get(ref)
        life = confiding.life_text(population_mod.of_ref(scene, ref),
                                   (heard or {}).get("confided_topic") or "")
        if who is not None and not confide_mod.says_it(text, life):
            text = _say_on_the_page(agent, text, ref, line, "confide", added)
            repairs.append(f"{who.name}'s confidence left off the page: put back")
        else:
            _book_confide(agent, ref, line, text, life)
        return text, True
    place = agent.engine.here()
    before = " ".join(str(b.get("text") or "") for b in c.transcript[-6:]
                      if isinstance(b, dict) and b.get("who") == "gm")
    plan = confide_mod.due(scene, c.transcript, resolution.outcomes, answered=answered,
                           talking=agent.engine.talking_to(), moved=moved, place=place,
                           beat_text=text, before=before)
    if not plan:
        return text, False
    line = _confide_line(c, agent, plan, place=place, player_text=player_text)
    if not line:
        return text, False
    text = _say_on_the_page(agent, text, plan["ref"], line, "confide", added)
    repairs.append(f"{scene.actors[plan['ref']].name} confided ({plan['kind']}, "
                   f"{plan['door']})")
    return text, True


def _confide_line(c, agent, plan: dict, *, place=None, player_text: str = "") -> str:
    """The confiding call for `plan` (`confide.due`), logged; and, only when the line
    held, the disclosure track moved — a lead-in or hint marks the topic hinted and the
    share owed, a share marks it told for good. Returns the line, or ""."""
    from gm import confide as confide_mod
    from rules import confiding, population as population_mod

    scene = c.scene
    who = scene.actors[plan["ref"]]
    rec = population_mod.of_ref(scene, who.ref)
    if rec is None:
        return ""
    lead_in = str((confiding.pending(rec) or {}).get("line") or "")
    facts = confide_mod.facts(scene, who, plan, place=place, player_text=player_text,
                              lead_in=lead_in)
    line, attempts, rejections = agent.companion_confide(who.ref, facts, plan)
    c.turn_log.append(history_mod.stamp(c, {
        "kind": "companion-confide", "ref": who.ref, "event": plan["kind"],
        "door": plan["door"], "topic": plan["topic"], "thing": plan.get("thing", ""),
        "source": plan.get("source", ""), "gate": confiding.gate(who),
        "line": line, "rejections": rejections,
        "attempts": [{"kind": a.kind, "seconds": round(a.seconds, 1), "model": a.model}
                     for a in attempts]}))
    if not line:
        return ""
    beat = len(c.transcript)
    if plan["kind"] in (confide_mod.SHARE, confide_mod.BRIDGE):
        confiding.tell(rec, plan["topic"], beat, plan["door"], plan.get("thing", ""))
    else:
        confiding.hint(rec, plan["topic"], beat, plan["door"], plan.get("thing", ""))
        # The lead-in's own words, so the share can follow on from them.
        rec["confide_pending"]["line"] = line
    return line


def _book_confide(agent, ref: str, line: str, text: str, life: str) -> None:
    """A confidence the prose already carries in its own words: the speech tag the prose
    call gave that line (theirs, saying the life row's words) is marked `confide`, or one
    is added, so the conversation log books it once, as a confidence (its cadence reads
    that)."""
    from gm import confide as confide_mod

    quoted = " ".join(q.strip("\"“”'‘’ ") for q in speech_mod.lines(line))
    said = getattr(agent, "last_said", None)
    if said is None:
        said = agent.last_said = []
    mine = [r for r in said if r.get("who") == ref
            and confide_mod.says_it(str(r.get("line") or ""), life)]
    if mine:
        mine[-1]["from"] = "confide"
        return
    # Never words the page does not carry: the log books what was said, as said.
    if quoted and quoted in text:
        said.append({"who": ref, "to": "", "from": "confide", "line": quoted})


def _log_turn_remakes(c, agent, beat_index: int, player_input: str, facts) -> int:
    """The tells check's remakes on a creature's planned turn, into the machine-corrections
    training log (`corrections.log_auto`), the way the player's beat's go — the count
    written. Measured 2026-11-04: only the player's beat set `last_tells_remade`, so the
    remakes on enemy turns (2 of 16 enemy turns on the plan lane's bench) were never
    logged. The record's input is the turn's own (`GMAgent.last_turn_written`): its plan,
    its slot calls, its brief and its tells — not the player's beat before it."""
    from types import SimpleNamespace

    from . import corrections

    written = getattr(agent, "last_turn_written", None)
    if not written or not written.get("remade"):
        return 0
    turn = SimpleNamespace(
        last_tells_remade=list(written["remade"]),
        last_prose_messages=list(written.get("messages") or []),
        last_prose_slots=list(written.get("slots") or []),
        last_prose_model=str(written.get("model") or ""),
        prose_model=getattr(agent, "prose_model", ""), last_prose_draft="",
        last_narration="planned", _intimate_beat=lambda: False)
    return corrections.log_auto(c, beat_index, agent=turn, player_input=player_input,
                                brief=str(written.get("brief") or ""), facts=facts)


def _brief_the_npc_turns(c, agent, events=None) -> None:
    """THE SCENE for the creatures' turns, when nothing earlier in this request wrote one.

    The planned narrator writes a creature's turn from the brief the player's beat was
    written from (`GMAgent.last_brief`, set by `narrate_after`). A turn ended with the
    End-turn button and nothing declared — and the two doors that finish a stalled order
    before the player's post — build a fresh agent, so `last_brief` was empty and every
    enemy slot was asked with "THE SCENE (reference; the only things that exist):" and
    nothing under it: the plan lane's bench (2026-11-04) named it, with no person, place or
    thing the slot was allowed to name. The same `scene_brief` the player's turn gets, with
    nothing of the player's words in it, because there are none on this turn."""
    if getattr(agent, "last_brief", ""):
        return
    from rules import houserules

    if houserules.narration() != "planned":
        return
    engine = getattr(agent, "engine", None) or c.engine()
    report: dict = {}
    try:
        brief = prompts.scene_brief(
            c.world, c.scene, c.location,
            events if events is not None else _recent_events(c.world, c.location),
            here=engine.here(), known=engine.places(),
            recent=[b["text"] for b in c.transcript[-4:]], turn=len(c.transcript),
            player_text="", report=report)
    except Exception as exc:  # noqa: BLE001 — a brief never costs the creatures their turns
        c.turn_log.append({"kind": "npc-brief-lost",
                           "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
        return
    agent.last_brief = brief
    if not getattr(agent, "brief_facts", None):
        agent.brief_facts = dict(report.get("facts") or {})


# Ops that are words and nothing else. Speaking is a free action in a fight (CRB p.181,
# "Speak": "In general, speaking is a free action that you can perform even when it isn't
# your turn"), so a turn of them hands the order on to nobody.
_SPEECH_OPS = frozenset({"say", "narrate_only", "provoke"})


def _only_spoke(scene, resolution) -> bool:
    """Whether the player's turn in a fight was words alone, which spend no action.
    Playtest 2026-11-15 #98: "yield the Red Gull to me or die" used Vesna's whole turn —
    no attack — and the captain and the penguin both swung."""
    outcomes = [o for o in (getattr(resolution, "outcomes", None) or ())
                if not getattr(o, "actor", "") or o.actor == getattr(scene.pc(), "ref", "")]
    return (bool(getattr(scene, "in_encounter", False)) and bool(outcomes)
            and all(o.op in _SPEECH_OPS for o in outcomes))


def _side_stands(scene) -> bool:
    """Somebody on the player's side, other than the player, is still on their feet."""
    pc = scene.pc()
    mine = next((refs for refs in (scene.sides or {}).values()
                 if pc is not None and pc.ref in refs), None)
    return bool(mine) and any(r != pc.ref and scene.conscious(r) for r in mine)


def _side_lost(scene) -> str | None:
    """The line for a fight the player's side has lost — nobody on it standing — or None
    when it has not (the other side fell, or the player has no side). Who stands over the
    player is `defeat.standing_over`, the one reader the winners' aftermath uses."""
    from rules import defeat

    pc = scene.pc()
    if pc is None:
        return None
    mine = next((refs for refs in (scene.sides or {}).values() if pc.ref in refs), None)
    if mine is None or any(scene.conscious(r) for r in mine):
        return None
    over = [narration_mod.definite(a.name) for a in defeat.standing_over(scene)]
    if not over:
        return "Nobody on your side is left standing, and the fight is lost."
    named = over[0] if len(over) == 1 else ", ".join(over[:-1]) + " and " + over[-1]
    return (f"Nobody on your side is left standing, and the fight is lost: {named} "
            f"{'stands' if len(over) == 1 else 'stand'} over you.")


def _run_npc_turns(c, agent, limit: int = 12) -> None:
    """Let every creature between the player's turns act.

    Initiative used to be rolled and then never consulted: the player could swing, and
    nothing ever swung back. This walks the order, asks the GM to act for each NPC in
    turn, and stops when it comes back round to the player.

    `limit` is a guard against a fight that cannot end — a stalled loop here would hang
    the player's request rather than merely playing badly. It is a FLOOR, not the
    budget: a round is one turn per combatant, so a fixed twelve stopped being a
    round the moment a fight had twelve creatures in it. Measured live on
    2026-09-01 in a market holding ten thugs, a woman and a collective: all twelve
    iterations went on NPCs, the loop returned with a thug still holding the turn,
    the panel read "It is not your turn", and every button refused. The game had no
    way forward at all.
    """
    scene = c.scene
    if not scene.in_encounter or scene.awaiting:
        return

    world = c.world
    location = c.location
    events = _recent_events(world, location)
    _brief_the_npc_turns(c, agent, events)

    # The player down is not the fight over, and it is not a licence for the order to run
    # its whole budget either. Measured 2026-10-08 in the caravan ambush (gemma-4-12B,
    # reproduced live): the player fell on the first raider's blow, the order skipped them
    # from then on, and this loop gave three creatures four rounds each in one reply —
    # twelve turns, two model calls apiece, 180 s — the player killed in the second and
    # struck as a corpse for two more ("You are already dead; the blow falls on a corpse"),
    # every beat the same three attacks again. So: the downed player's slot still ends the
    # round (`advance_turn(halt_on=…)`), and nobody acts once the player is dead.
    pc_ref = getattr(scene.pc(), "ref", None)

    def player_down() -> bool:
        return downed.state_of(scene.pc()) not in ("fine", "disabled")

    # Twice the order: one full round, plus room for the arrivals a spawn mid-fight
    # inserts into it.
    for _ in range(max(limit, len(scene.initiative) * 2)):
        if _the_player_died(c):
            return
        # A side with nobody standing means the fight is over — when it is the other side.
        if scene.sides and scene.sides_standing() <= 1:
            lost = _side_lost(scene)
            if lost is not None:
                # The player's side is the one with nobody standing. "The fight is over."
                # was printed here whichever side fell: the 2026-11-05 rerun had it under
                # a wizard lying dying with both robbers on their feet (2 errors scored, on
                # 3 of 14 spell turns). The fight is lost, not over: said so, with who
                # stands over them, and a player bleeding or out cold is left in it for
                # the downed door (`downed.resolve`), which bleeds them round by round,
                # ends the fight when they are stable and lets the winners act — "the
                # player down is not the fight over", above. A player held (paralysed,
                # bound) has no rounds on that door, so their fight ends here as before.
                # A bout lost ends there, with its purse to the other fighter and its
                # state off both (`Engine._settle_bout`, rules/arena.py): a knockout bout
                # ends when one side falls, so the winner does not go on swinging at a
                # fighter out cold (Ultimate Combat, Performance Combat).
                bout = c.engine()._settle_bout()
                c.transcript.append({"who": "gm", "text": lost + bout,
                                     "kind": "consequence"})
                if not bout and downed.state_of(scene.pc()) in ("dying", "stable"):
                    return
                scene.end_encounter()
                return
            # Settled while the sides are still declared — the same payout the
            # end_encounter op makes, because two pieces of code end fights and both
            # must pay the same way.
            xp_line = c.engine()._settle_xp()
            c.transcript.append({"who": "gm", "text": ("The fight is over." + xp_line),
                                 "kind": "consequence"})
            scene.end_encounter()
            return

        ref = scene.advance_turn(halt_on=pc_ref if player_down() else None)
        # Anyone bleeding out at the top of the round gets said out loud. A character
        # losing a hit point a round towards death, silently, is the sort of thing a
        # player finds out about only when they are dead.
        for b in scene.bleeding:
            who = scene.get(b["ref"])
            name = who.name if who else b["ref"]
            # A bestiary creature is a kind of thing, with its article, and every line opens
            # with a capital: "giant cockroach is still down" (playtest 2026-11-20 #108).
            from rules.engine import _sentence, _the_creature

            if who is not None and getattr(who, "from_template", ""):
                name = _the_creature(name)
            name = _sentence(name)
            line = {
                "dead": f"{name} stops moving.",
                "stable": f"{name} is still down, but the bleeding has stopped.",
                "dying": f"{name} is bleeding out.",
                # A construct saved "dying" before the house rule, settled on its tick.
                "broken": f"{name} is broken: inert, but not destroyed.",
            }[b["outcome"]]
            # The player is "you" here as in every other line on the page: this read
            # "Aldric Vane is bleeding out." about the one reading it.
            if who is not None and who.is_pc:
                line = {"dead": "You stop moving.",
                        "stable": "You are still down, but the bleeding has stopped.",
                        "dying": "You are bleeding out.",
                        "broken": "You are broken: inert, but not destroyed."
                        }[b["outcome"]]
            c.transcript.append({"who": "gm", "text": line, "kind": "consequence"})
        scene.bleeding = []
        if _the_player_died(c):
            return

        # And whatever is standing in the scene did at the top of the round: the fire in
        # an incendiary cloud, the squeeze of black tentacles, a fog lifting. The same
        # reasoning as the bleeding immediately above — something taking hit points off a
        # character every round with nothing said about it is the sort of thing a player
        # finds out about only when they are dead.
        from rules.engine import _ward_tell

        for h in scene.hazards:
            said = _ward_tell(scene, h)
            if said:
                c.transcript.append({"who": "gm", "text": said, "kind": "consequence"})
        scene.hazards = []

        if ref is None:
            scene.end_encounter()
            return
        actor = scene.get(ref)
        if actor is not None and actor.is_pc and scene.held_pc(ref) is not None:
            # Held (hold person): the turn is the player's own save to break free, on the
            # dice popup (`Engine.held_save_turn`). The roll view resumes it and hands the
            # round on, as it does after any player die. Until 2026-11-15 the scene rolled
            # it hidden and the player never saw the die that kept them paralysed.
            engine = c.engine()
            try:
                tried = engine.held_save_turn(ref)
            except (IntentError, ValueError, KeyError) as exc:
                c.turn_log.append({"kind": "held-save", "ref": ref,
                                   "error": str(exc)[:400]})
                tried = None
            if tried is not None and not tried.awaiting:
                for o in tried.outcomes:
                    if o.tell:
                        c.transcript.append({"who": "gm", "kind": "consequence",
                                             "text": _plain_tells(c, [o])})
                continue
            if tried is not None:
                return
        if actor is None or actor.is_pc:
            # Back to the player; stop and wait for input. Down, they are told so once:
            # their next line, or Continue, goes through the downed door (`say`), which
            # carries them on by the rules — the bleeding, the waking, what the winners do.
            if actor is not None and player_down():
                line = downed.still_down_line(actor)
                if line and not any(b.get("text") == line for b in c.transcript[-4:]):
                    c.transcript.append({"who": "gm", "text": line,
                                         "kind": "consequence"})
            return
        # A creature holding its ground neither attacks nor flees while it holds
        # (`state.holding-ground`, playtest 2026-09-30 item 8): its turn is that, said,
        # and no model is asked to invent a reason it would do otherwise. The engine
        # lifts the stance the moment the fight reaches it, so this is the guard for
        # the creature that is in the order without being in the fight.
        from rules.states import HOLDING_GROUND

        if actor.has_state(HOLDING_GROUND):
            c.transcript.append({"who": "gm", "kind": "consequence",
                                 "text": f"The {actor.name} holds its ground."})
            continue

        engine = c.engine()
        agent.engine = engine
        # The top of its turn: its reactive Perception against anybody hidden from it
        # (rules/awareness.py) — rolled by the engine before the creature decides, so the
        # turn's prompt, the fallback and the validator all read what it now knows. Only
        # what it found is said.
        for o in engine.turn_begins(ref):
            if o.tell:
                c.transcript.append({"who": "gm", "kind": "consequence",
                                     "text": _plain_tells(c, [o])})
        # Whether it fights on at all (`Engine.morale_turn`, rules/morale.py): a civilian
        # hurt ashore runs, anybody at half their blood checks once, and a broken creature
        # runs or yields — its turn, said, and no model asked. Playtest 2026-11-15 #30: a
        # merchant punched in round 2 "remains unmoving in your space".
        broke = engine.morale_turn(ref)
        if broke:
            for o in broke:
                if o.tell:
                    c.transcript.append({"who": "gm", "kind": "consequence",
                                         "text": _plain_tells(c, [o])})
            c.turn_log.append(history_mod.stamp(c, {
                "kind": "npc-turn", "ref": ref, "morale": True,
                "outcomes": [o.as_dict() for o in broke]}))
            continue
        # A dirty trick shaken off as the turn begins (feat loop b7-scoped,
        # `Engine.trick_turn`): the action is spent, the rest of the turn planned after.
        try:
            shook = engine.trick_turn(ref)
        except (IntentError, ValueError, KeyError) as exc:
            c.turn_log.append({"kind": "npc-turn", "ref": ref,
                               "error": f"trick: {str(exc)[:400]}"})
            shook = None
        if shook is not None and not shook.awaiting:
            for o in shook.outcomes:
                if o.tell:
                    c.transcript.append({"who": "gm", "kind": "consequence",
                                         "text": _plain_tells(c, [o])})
            c.turn_log.append(history_mod.stamp(c, {
                "kind": "npc-turn", "ref": ref, "trick": True,
                "outcomes": [o.as_dict() for o in shook.outcomes]}))
        # A creature holding somebody in a grapple spends its turn keeping the hold (CRB
        # p.200: "you must continue to make a check each round, as a standard action, to
        # maintain the hold"), rolled by the engine — the grab's damage on a kept hold, the
        # grapple's end on a failed one (`Engine.grapple_turn`). No model is asked: the
        # rule decides the turn. Measured on the owner's report of 2026-11-01: the grub's
        # later turns were ordinary bites, and its hold did nothing after the round it won.
        try:
            kept = engine.grapple_turn(ref)
        except (IntentError, ValueError, KeyError) as exc:
            c.turn_log.append({"kind": "npc-turn", "ref": ref,
                               "error": f"grapple: {str(exc)[:400]}"})
            kept = None
        if kept is not None and not kept.awaiting:
            for o in kept.outcomes:
                if o.tell:
                    c.transcript.append({"who": "gm", "kind": "consequence",
                                         "text": _plain_tells(c, [o])})
            c.turn_log.append(history_mod.stamp(c, {
                "kind": "npc-turn", "ref": ref, "grapple": True,
                "outcomes": [o.as_dict() for o in kept.outcomes]}))
            continue
        # A companion hears what the player said to them (owner's ruling, 2026-10-01):
        # read off the transcript and the conversation log, never guessed (gm/companions).
        from gm import companions as companions_mod

        orders = (companions_mod.orders_for(scene, ref, c.transcript)
                  if companions_mod.is_companion(actor) else None)
        try:
            plan = agent.npc_turn(ref, location=location, recent_events=events,
                                  orders=orders)
        except (ModelUnavailable, IntentError) as exc:
            # A creature the GM could not speak for still acts. It used to "hesitate",
            # which reads as a bug even when it is a fallback: the player was attacked by
            # nobody while a thug stood there. A creature in a fight with an enemy in
            # front of it swings, and the fallback goes through the same validation as
            # anything else.
            c.turn_log.append({"kind": "npc-turn", "ref": ref, "error": str(exc)[:400]})
            fallback = judgement.default_npc_action(scene, ref)
            if not fallback:
                c.transcript.append({"who": "gm", "kind": "consequence",
                                     "text": f"{actor.name} holds back."})
                continue
            undo = scene.snapshot()
            try:
                intents = engine.validate(fallback)
                resolution = engine.run(intents)
            except (IntentError, ValueError, KeyError, TypeError, AttributeError) as exc:
                # TypeError and AttributeError since 2026-11-11 (review finding 5): a
                # wrong-typed param the gates missed was the PLAYER's request as a 500.
                # Logged with its type, because this list is code's own and those two
                # are a bug here, never a refusal.
                scene.restore(undo)
                c.turn_log.append({"kind": "npc-turn", "ref": ref, "error":
                                   f"fallback: {type(exc).__name__}: {str(exc)[:400]}"})
                c.transcript.append({"who": "gm", "kind": "consequence",
                                     "text": f"{actor.name} holds back."})
                continue
            for o in resolution.outcomes:
                if o.tell:
                    c.transcript.append({"who": "gm", "kind": "consequence",
                                         "text": _plain_tells(c, [o])})
            # What the fallback did, logged like any creature's turn: it wrote nothing
            # but the error row above, so a fight with the model down left a creature's
            # blows — and who fell to them — out of the record (and the Journal).
            c.turn_log.append(history_mod.stamp(c, {
                "kind": "npc-turn", "ref": ref, "fallback": True,
                "intents": [i.as_dict() for i in intents],
                "outcomes": [o.as_dict() for o in resolution.outcomes]}))
            continue

        undo = scene.snapshot()
        try:
            resolution = engine.run(plan.intents)
        except (IntentError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # "Holds back" has to mean it: an NPC whose list raised after spawning
            # its friends left the friends on the board and said nothing about them.
            scene.restore(undo)
            # The fallback path above has been guarded since it was written; the path
            # the model succeeds on was not. An NPC turn whose intents validated and
            # then raised at resolution — an empty pool, a ref that left the scene
            # between the two — took down the PLAYER's request as a 500, on a turn the
            # player had already finished. A creature the engine cannot resolve holds
            # back, exactly as one the GM could not speak for does.
            # The type is named since TypeError and AttributeError joined the tuple
            # (2026-11-11): those are a bug in a handler, and the log must say so.
            c.turn_log.append({"kind": "npc-turn", "ref": ref, "error":
                               f"resolution: {type(exc).__name__}: {str(exc)[:400]}"})
            c.transcript.append({"who": "gm", "kind": "consequence",
                                 "text": f"{actor.name} holds back."})
            continue
        # Recorded the way a player turn is. Until stage 8 a creature's turn reached
        # the log only when it failed, so the one door where a model still writes a
        # number (a bestiary creature's `damage`, stamped creature:<template>) could
        # not be audited off a saved campaign at all.
        # With the rejections, as the player's turn has them: a creature's plan refused
        # for reach and repaired from the square the refusal named looked, in the log,
        # exactly like one that never needed a retry (live run, 2026-09-28).
        # The seconds and the model ride here too: they were recorded only by a trailing
        # `_log_turn` after the loop (removed 2026-10-01, tests/test_npc_loop_budget.py),
        # which logged the LAST creature's plan as a player "turn", duplicating this row.
        entry = {"kind": "npc-turn", "ref": ref,
                 "seconds": round(plan.seconds, 1),
                 "attempts": [{"kind": a.kind, "seconds": round(a.seconds, 1),
                               "note": a.note, "model": a.model}
                              for a in plan.attempts],
                 "rejections": list(plan.rejections),
                 "intents": [i.as_dict() for i in plan.intents],
                 "outcomes": [o.as_dict() for o in resolution.outcomes],
                 # What the grooming did to this creature's prose. Written nowhere
                 # before 2026-09-27, so a `wrong-actor` rewrite, a name swapped to
                 # "you" or a creature noun turned into the player's name could only
                 # be found by replaying the recording through `_groom` by hand.
                 "repairs": list(plan.repairs or [])}
        c.turn_log.append(history_mod.stamp(c, entry))
        # ONE beat for the creature's turn: the wind-up and what the dice made of it, said
        # together. They went onto the page as two beats from the first fight (2026-08-20)
        # — the split is the intent protocol's (docs/intent-protocol.md §2: call 1 writes
        # only what is true however the dice land, call 2 the landing), and it is a split
        # between two CALLS, not two beats. On the page it read as two actions: the
        # 2026-10-16 report's woman made one attack a round (npc-turn rows 45 and 54) and
        # the player saw "lunges forward … swings in a desperate, heavy arc" and then, as
        # its own paragraph, "The heavy club whistles through the air, missing…" — "the npc
        # took multiple turns". And where a repair cut the wind-up down to its filler ("eyes
        # you with a sharp, calculating gaze"), that filler stood alone as a beat in which
        # nothing happened.
        #
        # And a turn the engine told is told FROM its tells, by the consequence call alone:
        # the plan call's wind-up is neither put on the page nor shown to that call as
        # "already narrated" (`_told_by_its_blows`, the planned-fights lane's rule, here
        # for both narrators). The wind-up is written before the dice and before anything
        # holds it to the creature's sheet: on the 2026-10-16 fight audits it drew a
        # weapon the barkeep did not have on 4 of 6 free turns and 6 of 6 planned ones
        # ("pulls a heavy crossbow from beneath the counter" — he swung a sap), and the
        # consequence call, told the wind-up, then loosed "the heavy bolt". A move-only turn
        # is the same (the planned lane's gap: a creature mid-fight "polishing glasses"
        # while the engine moved it). A companion keeps its wind-up — it carries their
        # manner and their in-character choice (the owner's rulings of 2026-10-01) — as
        # does a turn the engine said nothing of, whose wind-up is all there is; either
        # way it is one beat, the wind-up first.
        tells = [o for o in resolution.outcomes if o.tell]
        # A companion's turn is told HOW they do it (the owner's second ruling,
        # 2026-10-01: "narrated that they did so in a way that was timid and matched
        # their background") — their nature, trade, feeling for the player, and whether
        # it was an order against their grain — as a fact beside the tells.
        friend = companions_mod.is_companion(actor)
        told = _told_by_its_blows(resolution) or (bool(tells) and not friend)
        windup = "" if told else (plan.narration or "")
        manner = (companions_mod.manner_line(
            scene, actor, ordered=bool(orders),
            op=plan.intents[0].op if plan.intents else "") if friend else "")
        text, ours = "", []
        if tells:
            try:
                # No polish rewrite on an NPC's turn — the same call `npc_turn` makes for
                # its own prose: "a ~10s polish call per NPC per round is a price a fight
                # cannot pay". This door had it on, measured 2026-09-25.
                # `acting`: the call is told whose turn it was, and the prose is checked
                # for being told the wrong way round (narration.wrong_actor).
                agent.last_added = []
                # The page's last beat, for the planned narrator's slots (what is still
                # true: a foe knocked prone a moment ago is still on the ground).
                last_beat = next((b.get("text") or "" for b in reversed(c.transcript)
                                  if b.get("who") == "gm" and b.get("text")), "")
                text, attempt = agent.narrate_outcome(windup, tells,
                                                      f"{actor.name} acts",
                                                      rewrite=False, acting=actor.name,
                                                      manner=manner, last_beat=last_beat)
                if attempt is not None and attempt.note:
                    entry["repairs"] += [r for r in attempt.note.split("; ") if r]
                # The wind-up was held to the manner in `npc_turn`; the turn on the page
                # is the two together, and when neither carries it the consequence's
                # sentences about them are repaired (one call, kept only if the act is
                # unchanged).
                if friend and text and not companions_mod.shows_manner(
                        f"{windup} {text}", actor,
                        companions_mod.dominant_pole(scene, actor), whole=True):
                    text, notes, _more = agent.manner_of(
                        text, actor, ordered=bool(orders),
                        op=plan.intents[0].op if plan.intents else "", whole=True)
                    entry["repairs"] += notes
                ours = list(getattr(agent, "last_added", None) or [])
            except ModelUnavailable as exc:
                _note_stall(agent, exc)
                text = ""
            fell_back = not text
            if fell_back:
                # The engine's own lines, marked ours (`added`), so the next prose call is
                # not shown them as what it narrated (docs/narrator-guards.md D4).
                text = _plain_tells(c, tells)
                # A descriptor name opens the tell in lower case ("the woman with the
                # braid's attack…"); after a wind-up it starts a sentence.
                text = text[:1].upper() + text[1:]
                ours = narration_mod._sentences(text)
        else:
            fell_back = True
        passage = " ".join(p for p in (windup.strip(), str(text or "").strip()) if p)
        # A descriptor name opens a wind-up in lower case too ("the figure grips the
        # club…", live 2026-10-16), and the passage starts a paragraph.
        passage = passage[:1].upper() + passage[1:]
        if passage:
            # "setup" when any of it is the narrator's prose, as every narrated beat is;
            # the engine's plain lines alone stay a "consequence", as before.
            prose = bool(windup.strip()) or not fell_back
            c.transcript.append({"who": "gm", "text": passage,
                                 "kind": "setup" if prose else "consequence",
                                 **({"added": ours} if prose and ours else {})})
            if not fell_back:
                _log_turn_remakes(c, agent, len(c.transcript) - 1, f"{actor.name} acts",
                                  [o.tell for o in tells])
        agent.last_turn_written = None
        _log_mentions(c, agent)
        # An NPC's turn is not the player speaking, so the ledger gets no speech
        # from it — only whatever the engine decided on their behalf.
        _remember(c, resolution, "")
    # No `_log_turn(c, plan, resolution)` here. It stood here from the first fight
    # (2026-08-20) and outlived the per-creature rows written above: it logged the last
    # creature's plan a second time, as a player "turn", and when every creature had
    # fallen back to the code rule — the model down, or all of them holding back — `plan`
    # had never been bound and the line raised UnboundLocalError, a 500 that dropped the
    # live campaign (tests/test_npc_loop_budget.py).

    # The budget ran out with somebody else holding the turn. Whatever went wrong,
    # the player is not left staring at a panel where every button refuses: the
    # turn comes back to them and what was cut is said out loud. Parked directly
    # rather than advanced, because advancing ticks rounds and expires holds — the
    # skipped creatures lose their turn, which is a mercy to the player, not a
    # round of free time for anyone.
    if _the_player_died(c):
        return
    _hand_the_turn_back(c, "The scuffle blurs; the moment comes back to you.")


def _the_player_died(c) -> bool:
    """The player's character is dead: the campaign ends here, in this reply, and the
    page shows the death with the turn that dealt it (`_state` carries `ended`).

    It used to end only on the player's NEXT request, through `say`'s downed door: the
    2026-10-08 report's character was killed on the creatures' turns, the combat panel
    stayed live, its Attack came back 409 "… is in no condition to act." (51 bytes), and
    only a typed line reached the death screen. Settled once; True whenever it is so."""
    if getattr(c, "ended", ""):
        return True
    pc = c.scene.pc()
    if pc is None or downed.state_of(pc) != "dead":
        return False
    c.transcript.append({"who": "gm", "text": downed.death_notice(pc), "kind": "consequence"})
    c.turn_log.append(history_mod.stamp(c, {"kind": "downed", "state": "dead",
                                            "lines": [downed.death_notice(pc)],
                                            "effects": []}))
    c.suggestions = []
    _end_campaign(c, pc)
    return True


def _log_mentions(c, agent) -> None:
    """Who the groomed beats' mentions meant, one row per beat (gm/mentions.py), into the
    turn log — the record stage 1 of docs/who-the-prose-means.md is measured from."""
    rows = getattr(agent, "mention_rows", None) or []
    c.turn_log.extend(rows)
    if rows:
        agent.mention_rows = []


def _told_by_its_blows(resolution) -> bool:
    """Whether a creature's turn is told from its blows alone: a swing struck or missed
    (an attack outcome that rolled). Then its plan call's wind-up is neither put on the
    page nor shown to the consequence call. See the note where `_run_npc_turns` asks.

    The planned-fights lane (fix/planned-fights-richer) has this rule for the planned
    narrator, reading `Outcome.blows`; here it holds for both narrators, and reads either
    the outcome's own rolls or its blows — the engine writes both on every swing, and
    either alone says a swing was made."""
    return any(getattr(o, "op", "") == "attack"
               and (getattr(o, "rolls", None) or getattr(o, "blows", None))
               for o in resolution.outcomes)


def _plain_tells(c, outcomes) -> str:
    """Tells for the page when no prose was written for them: numbers off, and the
    player as "you". The player-turn fallback got the person treatment after the gemma4
    fight audit; the two creature-turn fallbacks here did not, and "Borin Lyraxys hits
    Kesst Vayr for 1 bludgeoning" reached the page as the enemy's beat."""
    text = " ".join(plain_tell(o.tell, c.scene) for o in outcomes if o.tell)
    pc = c.scene.pc()
    if pc is not None and text:
        text, _ = narration_mod.pc_to_second_person(text, pc.name)
    return text


def _hand_the_turn_back(c, why: str) -> None:
    """Park the initiative on the player. The one invariant a fight must not break.

    An encounter whose turn sits on an NPC when a request ends is a dead game:
    `combat_act` answers "It is not your turn", the free-text box goes through the
    same gate, and nothing in the app advances the order except the loop that just
    gave up.
    """
    scene = c.scene
    pc = scene.pc()
    if pc is None or not scene.in_encounter or scene.current_ref() == pc.ref:
        return
    at = next((i for i, (r, _) in enumerate(scene.initiative) if r == pc.ref), None)
    if at is None:
        return
    scene.turn = at
    c.transcript.append({"who": "gm", "text": why, "kind": "consequence"})


def _remember(c, resolution, player_input: str) -> None:
    """One ledger entry for this turn, so it survives the window that will cut it.

    Written here, once, from the engine's own outcomes — never rewritten afterwards.
    Recursive re-summarisation is the approach that measured worst of every one tried
    (35.3% against 94.4% for full context), and the cause named is detail lost through
    repeated re-compression. See gm/ledger.py.
    """
    # Who was spoken to: the person the words name, else the conversation the engine
    # holds (`states.TALKING`), else the one person here. Never "someone" — measured
    # 2026-10-03 (item 22), "you spoke with someone" was a ledger line that remembered
    # nothing, written while the engine knew exactly who the player was talking to.
    from rules import states

    spoke = ""
    if judgement.was_speech(player_input):
        here = [a for a in c.scene.actors.values() if not a.is_pc]
        named = next(
            (a.name for a in here
             if len(str(a.name).split()[-1]) > 2
             and str(a.name).split()[-1].lower() in (player_input or "").lower()), "")
        talking = [a.name for a in here if a.has_state(states.TALKING)]
        spoke = (named or (talking[0] if len(talking) == 1 else "")
                 or (here[0].name if len(here) == 1 else ""))
    # Places by the names the player read, and where the party stood by its own name
    # within the settlement — "the smithy, Zhilvarnia", not the settlement alone for
    # every entry, and never an id (item 22: "you went to ca~urban:the-docks").
    try:
        known = places_mod.for_scene(c.location, c.scene.at,
                                     founded=getattr(c.scene, "founded", ()) or ())
    except Exception:  # noqa: BLE001 — a memory line is never worth the turn
        known = ()
    place_names = {p.id: p.name for p in known if getattr(p, "id", "")}
    for p in getattr(c.scene, "founded", ()) or ():
        pid, pname = getattr(p, "id", ""), getattr(p, "name", "")
        if pid and pname:
            place_names.setdefault(pid, pname)
    settlement = getattr(c.location, "name", "") or ""
    spot = place_names.get(str(getattr(c.scene, "at", "") or ""), "")
    where = ", ".join(x for x in (spot, settlement) if x)
    ledger_mod.keep(c.ledger, ledger_mod.note(
        resolution.outcomes,
        turn=len(c.transcript),
        hist=len(c.history),
        spoke_with=spoke,
        where=where,
        # Everybody the scene holds, not only who stands here now: a turn that spoke to
        # somebody and then walked away has left them behind by the time it is written.
        names={r: a.name for r, a in (getattr(c.scene, "people", None)
                                      or c.scene.actors).items()},
        places=place_names))


def _log_turn(c, plan, resolution, replace: bool = False):
    entry = {
        "kind": "turn",
        "seconds": round(plan.seconds, 1),
        # The model is recorded because the turn log is the only place that can answer
        # "which one wrote this". `Attempt` has carried the field since it was written
        # and the save dropped it, so a narration defect could only be pinned on a
        # model by counting rejections and reasoning about which one the schedule would
        # have reached — which is a deduction, not a record.
        "attempts": [{"kind": a.kind, "seconds": round(a.seconds, 1), "note": a.note,
                      "model": a.model}
                     for a in plan.attempts],
        "repairs": plan.repairs,
        "rejections": plan.rejections,
        "intents": [i.as_dict() for i in plan.intents],
        "outcomes": [o.as_dict() for o in resolution.outcomes],
    }
    reading = getattr(plan, "reading", None)
    if isinstance(reading, dict):
        entry["reading"] = {k: v for k, v in reading.items() if k != "raw"}
    # What the player attached to the turn (§2.4), only when they did.
    attachments = getattr(plan, "attachments", None)
    if attachments:
        entry["attachments"] = [dict(a) for a in attachments]
    # The turn entry `_advance` wrote before the prose call, wherever it now sits.
    # `replace` used to look only at the LAST entry, and under intents-first the
    # prose entry is appended between the two — so every single turn was logged
    # twice. Read out of a live save: eight "turn" entries for four turns, four
    # exact duplicate pairs, and the log that is supposed to answer "what did the
    # engine do" claimed the spawn happened twice.
    if replace:
        for i in range(len(c.turn_log) - 1, -1, -1):
            if c.turn_log[i].get("kind") == "turn":
                # When and where, from the row being replaced: the turn happened then.
                for key in ("clock", "at"):
                    if key in c.turn_log[i]:
                        entry[key] = c.turn_log[i][key]
                c.turn_log[i] = history_mod.stamp(c, entry)
                return
    # The clock and the place, for the Journal's history (play/history.py).
    c.turn_log.append(history_mod.stamp(c, entry))


@require_POST
def wear_item(request):
    """Put on or take off something the character is carrying.

    Crafted gear was landing in the pack and staying there: a forged breastplate, a
    tanned cloak and a bound ring were all records with real effect specs and no way to
    say you were wearing them. The item's own record names its slot — the maker already
    answered that question, so the player is not asked to classify their own loot.

    A player action on their own property, so it goes straight to the sheet rather than
    through the GM, exactly as drinking does.
    """
    body = read_body(request)
    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "nobody is being played"}, status=409)

    item_id = str(body.get("item", "")).strip().lower()
    off = bool(body.get("off"))
    op = str(body.get("op", "")).strip().lower()
    if op in ("wield", "wear"):
        return _wear_by_the_engine(c, pc, item_id)
    if op == "take_off":
        # Armour or a shield off again: the engine's `take_off` op (2026-09-30, E4).
        return _wear_by_the_engine(c, pc, item_id, op="take_off")
    # By its shelf key, or by the stock entry's own id, which is what the Equipment tab sends
    # (`_stock_row`'s "id"). A forge item's shelf key is not its id, so the forge-finished
    # Crude Deer Studded Leather's own Wear was refused "you are not carrying" (the leather
    # final pass, live, 2026-10-09).
    held = pc.stock.get(item_id) or next(
        (s for s in (pc.stock or {}).values()
         if str(getattr(s, "id", "") or "").strip().lower() == item_id), None)
    if held is None:
        return JsonResponse({"error": f"you are not carrying {item_id!r}"}, status=400)

    from rules import forge_items as _fi

    # A forged suit or shield's record (`forge_items.record_of`: a forge item kept as a
    # plain Stock rebuilds its record from its tags); anything else as the entry stands,
    # weapons included (they keep this door's old behaviour, below).
    record = held.as_dict()
    forged_rec = _fi.record_of(held)
    if forged_rec is not None and str(forged_rec.get("gear") or "") in ("armour", "shield"):
        record = forged_rec
    # A crafted suit or shield is put on through the engine's `wear` op, whatever
    # button asked (leatherworking plan §18.1, contracts §4.3). Measured (inventory §0.1):
    # this path put the record's NAME in the armour slot and left `armour` alone, so a
    # bench-made studded leather was "worn" at AC 15 → 15 — neither its armour bonus nor
    # its masterwork −1 check penalty ever reached the sheet. The engine sets the table
    # key, reads the build, spends the donning minutes and refuses mid-fight; taking it off
    # is its `take_off` op for the same reason (a suit left in `armour` with an empty slot).
    from rules import forge_items

    # Weapons keep this door's old behaviour (the Wield button already sends `op`).
    gear = str(record.get("gear") or "") if forge_items.is_forged(record) else (
        "" if record.get("weapon") else "armour" if record.get("armour") else "")
    if gear in ("armour", "shield"):
        from rules import armour as armour_mod

        if not off:
            return _wear_by_the_engine(c, pc, item_id)
        # Off through the engine only when it really is the suit on: one put on the old
        # way (a save from before this, its name in the slot and `armour` untouched) comes
        # off the old way below, or it could never come off at all.
        key = armour_mod.key_for(str((record.get("base") if forge_items.is_forged(record)
                                      else record.get("armour")) or ""))[1]
        if key and key in (str(pc.armour), str(pc.shield)):
            return _wear_by_the_engine(c, pc, str(record.get("name") or item_id),
                                       op="take_off")
    try:
        if off:
            if not pc.take_off(record["name"]):
                return JsonResponse(
                    {"error": f"{record['name']} is not being worn"}, status=400)
            tell = f"{pc.name} takes off {record['name']}."
        else:
            if not record.get("wearable") or not record.get("slot"):
                return JsonResponse(
                    {"error": f"{record['name']} is not something you wear"}, status=400)
            slot = pc.wear(record, read_int(body, "index", 0))
            tell = f"{pc.name} puts on {record['name']} ({slot})."
    except Exception as exc:  # noqa: BLE001 - the slot rules refuse with a sentence, shown in the 400
        # Slot rules refuse with a sentence — already occupied, no such slot. A 400 with
        # the reason, because the page prints it verbatim beside the button.
        return JsonResponse({"error": str(exc)}, status=400)

    c.transcript.append({"who": "gm", "kind": "consequence", "text": tell})
    c.save()
    return JsonResponse(_state(c))


def _wear_by_the_engine(c, pc, item: str, op: str = "wear"):
    """Draw a carried weapon, or put on carried armour or a shield: the engine's own
    `wear` op, run straight from the Equipment tab's Wield and Wear buttons.

    The table rebuild, stage 2: the approved design answers Wield and Wear with the
    engine's tell, word for word ("Kesst Vayr draws the sap.", "puts on the studded
    leather. Armour class 16 to 17."). The op already existed and the GM reached it
    through words; this is its door from the sheet, as `use_item` is `use_item`'s. A
    refusal is the op's own sentence ("is not carrying", "is not something that can be
    worn or wielded"), sent back as the 400 the button prints beside itself.

    The same guards as every other action a player takes on their own: nobody downed
    reaches for a sword, and nothing runs under a roll that is still owed.
    """
    refusal = _cannot_act(pc, "do that")
    if refusal:
        return refusal
    if c.scene.awaiting:
        return JsonResponse({"error": "There is a roll waiting on you."}, status=409)
    undo = c.scene.snapshot()
    try:
        engine = c.engine()
        resolution = engine.run(engine.validate([{
            "op": op, "actor": "pc", "because": f"{pc.name} sees to their gear",
            "params": {"item": item},
        }]))
    except IntentError as exc:
        c.scene.restore(undo)
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:     # noqa: BLE001 — a sentence on the page, never a 500
        c.scene.restore(undo)
        return JsonResponse({"error": f"{type(exc).__name__}: {exc}"}, status=400)
    tell = _page_tells(c, resolution.outcomes)
    if not any(o.effects for o in resolution.outcomes):
        return JsonResponse({"error": tell or "Nothing happened."}, status=400)
    c.transcript.append({"who": "gm", "kind": "consequence", "text": tell})
    c.save()
    return JsonResponse({**_state(c), "wear_tell": tell})


@require_POST
def use_item(request):
    """Drink, throw or coat a blade with something the character crafted.

    A player action on their own property, so it goes straight to the engine rather than
    through the GM: there is nothing here for a model to decide, and routing it through
    narration was why thirty crafted jars could be looked at and not used.

    The op is `use_item`, which already existed and already emits ordinary intents for the
    effects — this only gives it a door from the sheet.
    """
    body = read_body(request)
    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "nobody is being played"}, status=409)

    item = str(body.get("item", "")).strip().lower()
    how = str(body.get("how", "drink")).strip().lower()
    # An unconscious character does not reach for a jar. The one exception a table might
    # want — somebody else pouring a potion down their throat — is a different action
    # taken by a different person, and this endpoint is the player acting on their own.
    refusal = _cannot_act(pc, "use that")
    if refusal:
        return refusal
    target = str(body.get("to", "") or "pc").strip()
    square = None
    if how == "throw" and body.get("square") is not None:
        try:
            square = [int(body["square"][0]), int(body["square"][1])]
        except (TypeError, ValueError, IndexError, KeyError):
            return JsonResponse({"error": "A square is two numbers, across and down."},
                                status=400)
    # A die is owed on something already under way: nothing else is reached for until it
    # is rolled. A throw is an attack that suspends for the player's d20, and a second one
    # started over the first would freeze its queue over the other's.
    if c.scene.awaiting:
        return JsonResponse({"error": "There is a roll waiting on you."}, status=409)
    # In a fight, only on the player's own turn: drinking is a standard action and a throw
    # a ranged attack (CRB Table 8-2), and neither is an immediate action that may be
    # taken "even if it's not your turn". Measured by the alchemy finishing lane
    # (2026-10-07): this door asked nothing, so a potion was drunk while a foe held the
    # turn. Out of a fight there is no turn, and nothing here changes.
    off = _wait_your_turn(c.scene, pc)
    if off:
        return off
    # One intent in, but a jar's authored effects fan out into several inside the
    # op, so a raise part-way can still leave the drink half-drunk: consumed off
    # the sheet, and no healing.
    undo = c.scene.snapshot()
    # Eating out of the pack is the `eat` op with the item named (2026-10-01, "trail
    # rations reset my hunger"): it spends one and resets hunger through
    # rules/survival.py. A jar is drunk, thrown or coated by `use_item`, as before.
    power = str(body.get("power", "") or "").strip()
    from rules import gear as gear_mod

    # Drinking out of the pack and filling its skins are the `drink` op's (2026-11-18,
    # owner bug list item 17); a jar is still `use_item`'s.
    drinks = how == "fill" or (how == "drink" and gear_mod.drinkable(pc, item) is not None)
    raw = ({"op": "eat", "actor": "pc", "because": f"{pc.name} eats",
            "params": {"item": item}} if how == "eat" else
           {"op": "drink", "actor": "pc",
            "because": f"{pc.name} {'fills a skin' if how == 'fill' else 'drinks'}",
            "params": {"fill": True} if how == "fill" else {"item": item}} if drinks else
           # A magic item's power (`use_item {item, power}`, `Engine._use_power`): the
           # Equipment row's Use for a worn ring's daily spell or a pot of war paint.
           # Before 2026-10-30 only the GM's words reached it, so a bought paint had no
           # button anywhere.
           {"op": "use_item", "actor": "pc", "because": f"{pc.name} uses it",
            # A scroll's or a wand's spell aimed at somebody (`to`, a ref), when sent.
            "params": {"item": item, "power": power,
                       **({"to": target} if body.get("to") else {})}} if power else
           {"op": "use_item", "actor": "pc", "because": f"{pc.name} reaches for it",
            "params": {"item": item, "how": how, "to": target,
                       # Where it goes (the Use menu): only `apply` takes one.
                       **({"route": str(body.get("route") or "").strip().lower()}
                          if how == "apply" else {}),
                       # A flask aimed at a grid intersection rather than a person
                       # (CRB, Throw Splash Weapon: AC 5): the engine's `square`.
                       **({"square": square} if square is not None else {})}})
    try:
        engine = c.engine()
        resolution = engine.run(engine.validate([raw]))
    except IntentError as exc:
        c.scene.restore(undo)
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logging.getLogger(__name__).exception("using an item raised; the scene is restored and the player told")
        c.scene.restore(undo)
        # A jar with authored effects the engine chokes on must be a sentence in the
        # sheet, not a 500 with an invisible error — "clicking the drink button does
        # nothing" was exactly this, twice over.
        return JsonResponse({"error": f"{type(exc).__name__}: {exc}"}, status=400)

    tell = _page_tells(c, resolution.outcomes)
    if not any(o.effects for o in resolution.outcomes):
        # A refusal, printed by the engine since stage 7 rather than raised: the only
        # `use_item` outcome with no effects. The button shows it as the error it is
        # and the sheet does not redraw, which is what a button that did nothing owes.
        return JsonResponse({"error": tell or "Nothing happened."}, status=400)
    c.transcript.append({"who": "gm", "kind": "consequence", "text": tell})
    c.save()
    return JsonResponse({"ok": True, "tell": tell, "sheet": _sheet_payload(pc)})


def _cannot_act(pc, doing: str):
    """A refusal when the character is in no state to do this, else None.

    One rule, four doors, and only one of them was locked. `say` has refused the downed
    since somebody typed "now what" at -3 hit points and got cheerful narration about
    dodging — and `use_item`, `combat_act` and the counter all shipped without it.

    Found in the first minute of a play session: Thessaly was at 0 hit points,
    Unconscious and Disabled after a fight, and she sold a tincture and bought a jar of
    beeswax across the counter. Nothing anywhere asked whether she was awake.

    A helper rather than a fourth copy, which is CLAUDE.md's rule about a rule that has
    more than one home: the consequence rule was corrected in one prompt and left stale in
    the other, and the bug went on shipping from the copy nobody looked at.
    """
    if pc is None:
        return JsonResponse({"error": "nobody is being played"}, status=409)
    if downed.state_of(pc) not in ("fine", "disabled"):
        return JsonResponse(
            {"error": f"{pc.name} is in no condition to {doing}."}, status=409)
    return None


def _off_turn(scene, pc) -> bool:
    """Whether a fight is on and the turn is somebody else's. The one turn check.

    It was written out inline at every door that asked it — the combat panel, the Spells
    tab, the From-here row — and the Equipment tab's `/api/use` never asked at all, so a
    potion could be drunk or a flask thrown while a foe held the turn (the alchemy
    finishing lane, 2026-10-07). One predicate now, read by every door, so a fifth door
    has something to call rather than a sixth copy to get wrong.
    """
    return bool(scene.in_encounter and pc is not None and scene.current_ref() != pc.ref)


def _wait_your_turn(scene, pc):
    """A refusal, naming who holds the turn, when `_off_turn`; else None.

    A refusal and not the combat panel's recovery (which runs the NPC turns it finds
    owed). The panel's case is a loop that gave up and left the turn parked; a button on
    a sheet meets the other case, a turn that is being taken right now. `_LIVE` holds one
    campaign shared by every request, and a commit's NPC turns run model calls for
    minutes while the order sits on the foe — so a second door that "finished the loop"
    would run it twice, concurrently, over the same scene.
    """
    if not _off_turn(scene, pc):
        return None
    from rules import names

    holder = scene.actors.get(scene.current_ref())
    # "thug" is a kind of person and takes its article; "Grix" does not (`definite`).
    who = names.definite(holder.name) if holder is not None else "somebody else"
    who = who[:1].upper() + who[1:]
    return JsonResponse({"error": f"It is not your turn. {who} is acting; wait for "
                                  f"the turn to come round to {pc.name}."}, status=409)


@require_POST
def set_gender(request):
    """Say what an existing character is, for the saves that predate the field.

    The forge asks every new character, but four on the live roster were made when it
    did not and read `they/them` — which says nothing about a body, so nothing can be
    derived from it. Guessing from a name is precisely the thing this whole field exists
    to stop, so it is asked rather than inferred.
    """
    from rules.sheet import pronouns_for_gender

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "nobody is being played"}, status=409)

    said = " ".join(str(read_body(request).get("gender", "")).split()).lower()
    if not said:
        return JsonResponse({"error": "say woman or man"}, status=400)
    if len(said) > 40:
        return JsonResponse({"error": "that is too long to be a description"}, status=400)

    pronouns = pronouns_for_gender(said)
    if not pronouns:
        return JsonResponse({"error": (
            f"Nothing follows from {said!r} about which words to use. Choose woman or "
            f"man, or turn a pronoun set on in the house rules and pick that.")},
            status=400)

    # Both, together. Keeping them coupled here is the same rule the forge follows, and
    # the reason is on the live roster: a save holding a gender and a contradicting set
    # of pronouns gives the narrator two answers to choose between.
    pc.gender = said
    pc.pronouns = pronouns
    c.save()
    # And onto the roster entry too, or the campaign and the character file disagree —
    # which is exactly the state Thessaly's save was found in.
    if getattr(c, "character_id", ""):
        roster.record(c.character_id, pc)
    return JsonResponse({"ok": True, "gender": pc.gender, "pronouns": pc.pronouns})


# --- trading ---------------------------------------------------------------------------
#
# "i single store should not have every possible item" was the first half of this, and it
# got the shelf. This is the second half, and it came from watching a haggle happen
# entirely in prose: "it's also obvious the vender in this interaction did not actually
# see what i was trying to give her it was completely narrative."
#
# She could not see it. There was no sell op, no buy op, and no price on anything the
# player had made. Four turns of bargaining resolved to `narrate_only` and the purse was
# empty afterwards.
#
# Straight to the engine, like `use_item` and the combat panel, and for the same reason:
# picking a jar off a list and being paid for it has nothing in it for a model to decide.


# Somebody who keeps a counter. Matched on the actor's name or kind, because that is
# how the engine's people arrive — "the stallholder", "a vendor", a spawned merchant.
_MERCHANT = re.compile(
    r"\b(?:merchant|vendor|stall|shop|trader|trades|peddler|apothecary|grocer|"
    r"keeper|monger|seller|smith|barkeep|innkeep)\w*\b", re.I)


def _merchant_here(scene):
    """The merchant standing in this scene, or None.

    The trade panel opens only across a real counter — "The trade button should only
    work when the user is in a dialogue with a merchant, otherwise the exchange of
    objects can be handled through the prompts." The narrated path (the sell/buy
    injectors) deliberately keeps working anywhere; this gates only the panel.

    **Never the master of a market** (I2): the market's own keeper runs it and sells
    nothing (`places.RUNNERS`), so the panel opens across one of its counters instead.
    Of several people who keep a counter here, the one the player is talking with wins,
    then the general store's keeper — the counter a market opens on when nobody asked
    for another.
    """
    from rules import keepers, states
    from rules import services as services_mod

    found = []
    for ref, a in scene.actors.items():
        if a.is_pc or a.is_down:
            continue
        wid = str(getattr(a, "world_entity_id", "") or "")
        # Whoever keeps this counter, first and by what they ARE rather than by what
        # they are called. The name test below cannot see a keeper: they are named out
        # of the world ("Gorvothys Vyrnys") precisely so that they are a person and not
        # a job title, and a panel that only opens for people called "the stallholder"
        # would refuse every real shopkeeper this app builds. A temple's keeper sells its
        # castings across the same panel (rules/services.py, playtest 2026-11-16 #70).
        # And somebody selling what they carry, a carter off a cart (playtest 2026-11-20 #6).
        if keepers.keeps_a_counter(a) or services_mod.keeps_a_temple(a) \
                or a.has_state(states.SELLS_WHAT_THEY_CARRY):
            found.append(a)
            continue
        if keepers.is_keeper(wid) and not keepers.counter_of(wid) \
                and places_mod.runs_it(keepers.label_of(keepers.place_of(wid))):
            continue
        if _MERCHANT.search(str(a.name or "")) or _MERCHANT.search(str(a.kind or "")):
            found.append(a)
    if not found:
        return None
    talking = [a for a in found if a.has_state(states.TALKING)]
    if talking:
        return talking[0]
    general = [a for a in found
               if keepers.counter_of(getattr(a, "world_entity_id", "") or "") == "general"]
    return (general or found)[0]


def _market_here(c) -> tuple[str, tuple]:
    """(the market's place id, its counters) when the party stands in a market that has
    counters (`rules/market.py`); ("", ()) anywhere else."""
    from rules import market

    at = str(c.scene.at or "")
    if not at or not market.is_market(at, getattr(c.scene, "founded", None) or ()):
        return "", ()
    location = c.location
    return at, market.counters(location if location is not None else c.scene.location_id)


def _counter_pick(c, want: str = "", line: str = ""):
    """(counter, its keeper or None, the market's id, every counter) for a trade at a
    market; (None, None, "", ()) anywhere else.

    Which counter: the one the panel named (`line`), else the one that sells the thing
    the player asked for (`market.counter_for_want`: "a coil of rope" is the general
    store's hemp), else the counter of the stallholder the player is talking with, else
    the general store. Its keeper is minted on first need through the arrival door
    (`keepers.stand_up`) — design D §4.8 — and is None when the market is packed up for
    the night or they are gone. Never the master."""
    from rules import keepers, market, states

    at, choices = _market_here(c)
    if not choices:
        return None, None, "", ()
    chosen = next((x for x in choices if x.id == str(line or "")), None) if line else None
    if chosen is None and want:
        chosen, _found = market.counter_for_want(
            want, choices, str(c.scene.location_id or "nowhere"),
            market.day_of(c.scene.clock_minutes), c.scene.market_taken,
            scale=market.scale_here(c.world, c.scene.location_id))
    if chosen is None:
        for a in c.scene.actors.values():
            cid = keepers.counter_of(getattr(a, "world_entity_id", "") or "")
            if cid and a.has_state(states.TALKING):
                chosen = next((x for x in choices if x.id == cid), None)
                if chosen is not None:
                    break
    if chosen is None:
        # Nothing named: the general store, unless its keeper is not here (gone home for
        # the night, not back yet), when the first counter whose keeper IS here opens
        # instead. Measured in the leather final pass (2026-10-09, Zhilgoroth, 7:32 in the
        # morning): the general store's keeper was still at home while the leatherworker
        # stood at her counter, and the panel answered "Nobody is at the general store
        # just now" with no counters at all, so no counter in the market could be opened.
        #
        # That morning's cause is fixed at its root (2026-10-09): keepers keep their hours
        # on the clock (`Engine.settle_on_clock`), so the general store's keeper is back at
        # first light whether or not the party has moved. Kept for what the root fix does
        # not cover: a general-store keeper who is dead, down, or somewhere the plan took
        # them, when a market with other counters standing open would otherwise answer
        # with nothing the player can open.
        order = sorted(choices, key=lambda x: x.id != "general")
        chosen = order[0]
        for x in order:
            who = keepers.stand_up(c.scene, c.world, at, x)
            if who is not None and who.ref in c.scene.actors and not who.is_down:
                chosen = x
                break
    seller = keepers.stand_up(c.scene, c.world, at, chosen)
    if seller is not None and (seller.ref not in c.scene.actors or seller.is_down):
        seller = None
    return chosen, seller, at, choices


def _lines_of(c, at: str, choices) -> list[dict]:
    """The market's counters for the panel: id, what it is, and who keeps it when they
    have been met (anonymous until then — design D §4.8)."""
    from rules import keepers

    out = []
    for x in choices:
        wid = keepers.holder_id(at, x.id)
        who = next((a for a in c.scene.people.values()
                    if str(getattr(a, "world_entity_id", "") or "") == wid), None)
        out.append({"id": x.id, "label": x.label,
                    "seller": str(who.name) if who is not None else ""})
    return out


def _offer_and_seller(c, player_text: str):
    """The counter a purchase opens and who is behind it: (offer or None, seller)."""
    from rules import keepers

    want = judgement.purchase_sought(player_text)
    # A sale offered opens the same counter (playtest 2026-11-17 #8): "offer to sell the
    # silk from the Red Gull's hold" is an offer, never a sale (`acts_to_ops._sell`), and
    # the screen is where a priced sale is made in one step.
    selling = "" if want else judgement.sale_offered(player_text)
    if want and _room_slept_in(c, player_text, want):
        want = ""
    if not (want or selling) or c.scene.in_encounter:
        return None, None
    pc = c.scene.pc()
    if pc is None:
        return None, None
    extra = {"sell": selling} if selling else {}
    counter, seller, _at, choices = _counter_pick(c, want=want)
    if choices:
        if seller is None or keepers.shut_here(c.scene, seller):
            return None, None
        if _counter_refusal(c, pc, seller) is not None:
            return None, None
        return {"open": True, "want": want, "line": counter.id, **extra}, seller
    merchant = _merchant_here(c.scene)
    if keepers.shut_here(c.scene) or merchant is None:
        return None, None
    if _counter_refusal(c, pc) is not None:
        return None, None
    return {"open": True, "want": want, "line": "", **extra}, merchant


def _room_slept_in(c, player_text: str, want: str) -> bool:
    """Whether the purchase is a room the same line sleeps in: "I pay for a room for the
    night and go to bed" is the rest door's, which bills the room and holds it
    (`Engine._room_bill`), so no counter opens to sell it a second time. The reading's
    `rest` and the inn's own stays (`lodging.find`), never the words."""
    from gm import interpret
    from rules import lodging

    if not lodging.lets_beds(c.scene) or lodging.find(want) is None:
        return False
    reading = interpret.reading_of(str(player_text or "")) or {}
    return any(a.get("act") == "rest" for a in reading.get("actions") or [])


def _trade_offer(c, player_text: str) -> dict | None:
    """{"open": True, "want": ..., "line": ...} when the player set out to buy something
    and there is an open counter here to buy it at; else None.

    The user's ruling (2026-09-27): "I try to buy a coil of rope." should "open the trade
    tab [potentially with Rope in the basket]". Not opened at a shut counter (the keeper
    has said when to come back, `keepers.shut_here`), with nobody keeping one, or for a
    customer the keeper will not serve (`_counter_refusal`) — each of those is the
    beat's to say, and an empty panel would contradict it. At a market, `line` is the
    counter that sells the thing (I2), and it is never the master."""
    return _offer_and_seller(c, player_text)[0]


def _buying_note(c, player_text: str) -> str:
    """The brief's line when the turn opens the counter: the prose brings the keeper to
    it and settles nothing — the screen is where the coin moves."""
    offer, seller = _offer_and_seller(c, player_text)
    if not offer:
        # A purchase that opens nothing sells nothing, and the beat says why. Live
        # 2026-09-27, the market shut for the night: the prose invented a vendor, sold
        # bread and torches, and finished "The transaction for the egg is complete".
        want = judgement.purchase_sought(player_text)
        if not want or c.scene.in_encounter or _room_slept_in(c, player_text, want):
            return ""
        from rules import keepers

        why = (keepers.shut_here(c.scene)
               or ("Nobody here keeps a counter." if _merchant_here(c.scene) is None
                   else "The keeper here will not serve the player."))
        return (f"The player tries to buy {want}, and nothing is sold: {why} Nobody "
                f"hands anything over and no coin changes hands in the prose.")
    who = getattr(seller, "name", "") or "the keeper"
    where = ""
    if offer.get("line"):
        _at, choices = _market_here(c)
        label = next((x.label for x in choices if x.id == offer["line"]), "")
        # Which counter, by name: the market is its counters, and the prose that walks
        # the player to "the stallholder" without saying which invents one (item 10).
        where = f" at {label}" if label else ""
    if offer.get("sell"):
        return (f"The player offers {offer['sell']} for sale: the counter's own screen opens "
                f"for it after this beat. {who}{where} comes to the counter and may look the "
                f"goods over and name a price; nothing is sold and no coin changes hands in "
                f"the prose — the player sells on the screen.")
    return (f"The player is buying {offer['want']}: the counter's own screen opens for it "
            f"after this beat. {who}{where} comes to the counter and may show the goods "
            f"and name a price; nothing is handed over and no coin changes hands in the "
            f"prose — the player pays on the screen.")


def _counter_refusal(c, pc, merchant=None):
    """The merchant's answer to a wanted character: no, with the reason named. Else
    None (docs/wanted.md, reader two).

    The panel's half of the price reader. Prices for the suspected go up through
    `pricing.markup_for` and nobody refuses them; for the wanted the stallholder will
    not be seen trading — Fallout: New Vegas's merchants do the same to the Vilified —
    and says so, so the player knows which town's name to clear. Both doors of the
    counter ask this one helper, for the reason `_cannot_act` gives: a rule with two
    homes drifts. Asked through the vocabulary, so the one `remove_effects(source=...)`
    that clears the name reopens the counter with nothing else touched.

    `merchant` is the counter's keeper when the caller already knows it (a market's
    counters, I2); else whoever `_merchant_here` finds.
    """
    from rules import states

    merchant = merchant if merchant is not None else _merchant_here(c.scene)
    town = str(c.scene.location_id or "")
    if merchant is None:
        return None
    # How they feel about you, before what the law thinks of you. Until 2026-11-13 an
    # unfriendly keeper refused too; since the owner's ruling that day ("yes make shop
    # prices move with attitude too") the dislike is in the price
    # (`tradecraft.counter_terms`), and only a hostile keeper will not deal — the one
    # question the engine's buy and sell ops ask as well (`Engine._will_not_deal`).
    # Diplomacy is the way back in (`rules/attitude.py`).
    refused = c.engine()._will_not_deal(merchant)
    if refused:
        return JsonResponse({"error": refused}, status=409)
    if states.standing_with_the_law(pc, town) != "wanted":
        return None
    from rules import services as services_mod

    if services_mod.keeps_a_temple(merchant):
        # Sanctuary: a temple tends the hurt whoever is looking for them (owner call,
        # 2026-11-16 overnight). The refusal below is the watch's reach, not the faith's.
        return None
    return JsonResponse({"error": (
        f"{merchant.name} looks at {pc.name} and then at the door. {pc.name} is "
        f"wanted here, and nobody keeping a counter will be seen trading with them. "
        f"Clear your name, or trade somewhere the watch is not looking.")}, status=409)


def _stall_of(c, counter=None, merchant=None, stall: str = "") -> tuple[str, str, int]:
    """Which shop, on which day: the place, `market.stall_of`'s key, and the in-game day
    (`day_of`, the clock in 24-hour windows), so the same vendor's stock holds for the day.

    The key is the one every door uses — typed `buy`, `sell` and `haggle`, and the
    commission's haggle (audit #13) — so the panel's shelf, till and haggle are the ones the
    words reach. One of a market's counters (I2) is keyed by its kind, `market:<counter>`;
    the stables `stables`; anywhere else the merchant's name.
    """
    from rules import market

    return (str(c.scene.location_id or "nowhere"),
            market.stall_of(c.scene, merchant,
                            counter.kind if counter is not None else str(stall or "")),
            market.day_of(c.scene.clock_minutes))


def _craft_material(item) -> bool:
    from rules import market

    return str(getattr(item, "kind", "")) == "material" or market.is_craft_material(item)


def _row(item, price: float, count: int = 1) -> dict:
    from rules import gear as gear_mod
    from rules import pricing

    return {"id": str(getattr(item, "id", "")),
            "name": str(getattr(item, "label", "") or getattr(item, "name", "")),
            "tier": str(getattr(item, "tier", "") or "common"), "count": count,
            "gp": round(price, 2), "price": pricing.as_text(price),
            # What the engine can actually run with it, which is a quarter of the price
            # when the answer is nothing — worth showing beside the number. A weapon, a
            # suit of armour and a horse are all things the engine runs (I2).
            "does_something": bool(getattr(item, "specs", None))
            or str(getattr(item, "kind", "")) in ("weapon", "armour", "shield", "mount",
                                                  "magic")
            # A finished wondrous item runs its layer (`magicitem.finished`); the deal line
            # said "for show, no effect in play" of a pot of war paint (live, 2026-10-30).
            or bool((getattr(item, "magic", None) or {}).get("powers"))
            # A craft's material is worked at a bench — charcoal feeds the forge — and
            # the panel had labelled it "for show, no effect in play" (live, 2026-10-05).
            or _craft_material(item)
            # A bedroll, a tent, rations: what they do is their gear row's (2026-10-01).
            or bool(gear_mod.row_for(getattr(item, "base", "")
                                     or getattr(item, "name", ""))[1]),
            # I7, the trade window: which side tab and card mark the row is filed under,
            # and whether the counter can sell more than one. The rows said neither — a
            # carried jar's id is "willow-bark-tea#1" and a bench material's is bare, so
            # the page could not have told a potion from a lump of bismuth.
            "shelf": _shelf_of(item),
            "staple": bool(getattr(item, "staple", False))}


# The trade window's categories (I7), in the player's words and in the order its side
# tabs show them.
SHELVES = ("weapons", "armour", "consumables", "gear", "magic", "valuables", "materials",
           "animals")
_VALUABLE = re.compile(
    r"\b(?:gems?|jewel\w*|pearls?|rub(?:y|ies)|emeralds?|sapphires?|diamonds?|opals?|"
    r"garnets?|amethysts?|topaz|jade|onyx|agate|ivory|necklace|brooch|bracelet|earrings?|"
    r"circlet|crown|chalice|goblet|idol|statuette|figurine|coins?|ingot)\b", re.I)


def _shelf_of(item) -> str:
    """Which of `SHELVES` a row belongs on: a good's own kind first, a carried jar's own
    fields next, and its name last — the order `goods.kind_of` files a purchase in, and
    for the same reason: what a thing *is* beats what it is called. One answer for both
    columns, so a potion is a consumable whether it is on your side or theirs."""
    from rules import goods
    from rules.crafting import Stock

    kind = str(getattr(item, "kind", "") or "")
    name = str(getattr(item, "name", "") or "")
    if kind in ("mount", "tack"):
        return "animals"
    if kind == "magic":
        # A counter's finished wondrous item (`goods.magic_item_goods`): on the magic
        # shelf, where it is filed once bought, not among the rope.
        return "magic"
    if kind == "material":
        # A craft's staple consumable (`market.consumable_goods`): charcoal is what a
        # workshop works with, filed beside the drawn materials, not among the rope.
        return "materials"
    if kind == "weapon" or getattr(item, "weapon", None):
        return "weapons"
    if kind in ("armour", "shield") or getattr(item, "armour", None):
        return "armour"
    if isinstance(item, Stock):
        if item.holds_spell or item.enhancement or item.craft == "enchanter":
            return "magic"
        # "raw": a reagent an assay opened (rules/alchemist.py `take_pinch`), the material
        # still, a tenth down; it went on the consumables shelf beside the potions.
        if kind in ("ore", "intermediate", "raw"):
            return "materials"
        table = goods.kind_of(name)
        if table == "weapon":
            return "weapons"
        if table in ("armour", "shield"):
            return "armour"
        if (item.how or item.craft in ("herbalist", "herbalism", "alchemist")
                or table == "consumable" or name.lower() in _food_names()):
            return "consumables"
        return "valuables" if _VALUABLE.search(name) else "gear"
    if not isinstance(item, goods.Good):
        # A bench's material: the enchanter's finished wondrous items are things to use,
        # everything else is what a workshop makes things from.
        return "magic" if kind == "wondrous" else "materials"
    if goods._category(item.key) in ("food", "provisions") \
            or goods.kind_of(name) == "consumable":
        return "consumables"
    return "gear"


def _food_names() -> frozenset:
    """A loaf of bread bought at a counter is carried as a plain jar named "loaf of bread"
    (`goods.deliver`); the gear list's food rows are how it is known for food."""
    from rules import goods

    from rules import gear as gear_mod

    # And every name a gear row with `eat`, `drink` or `fills` answers to: trail rations
    # and the waterskin were filed on the gear shelf among the rope (owner bug list
    # 2026-11-18, item 17).
    return frozenset(str(e["name"]).lower() for e in goods.GEAR.values()
                     if e.get("category") in ("food", "provisions")) | frozenset(
        n for n in gear_mod._by_name() if gear_mod.provision_row(n))


@require_POST
def trade(request):
    """Both sides of a counter: what you are carrying, and what they have.

    At a market (I2) the body may name the counter (`line`); the answer says which one
    it opened on (`line`), every counter the market has (`lines`) and who is behind this
    one (`seller`) — docs/fix-interfaces.md §2.10."""
    from rules import goods, market, pricing, states, tradecraft

    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "nobody is being played"}, status=409)

    from rules import keepers as _keepers

    body = read_body(request)
    want = " ".join(str(body.get("want") or "").split())[:80]
    counter, merchant, at, choices = _counter_pick(c, want=want,
                                                   line=str(body.get("line") or ""))
    if choices:
        if merchant is None:
            shut = _keepers.shut_here(c.scene)
            return JsonResponse({"error": shut or (
                f"Nobody is at {counter.label} just now.")}, status=409)
        shut = _keepers.shut_here(c.scene, merchant)
        if shut:
            return JsonResponse({"error": shut}, status=409)
    else:
        shut = _keepers.shut_here(c.scene)
        if shut:
            return JsonResponse({"error": shut}, status=409)
        merchant = _merchant_here(c.scene)
        if merchant is None:
            return JsonResponse({"error": (
                "There is nobody here to trade with. Find a stall and speak to whoever "
                "keeps it — or simply say what you sell or buy, and the scene handles "
                "it.")}, status=409)
    refusal = _counter_refusal(c, pc, merchant)
    if refusal:
        return refusal
    if counter is None and _sells_carried(merchant):
        return JsonResponse(_carried_wares(c, pc, merchant, want))

    place, stall, day = _stall_of(c, counter, merchant, str(body.get("stall") or ""))
    kind = counter.kind if counter is not None else market.counter_kind_here(c.scene, stall)
    tier = str(body.get("tier") or market.DEFAULT_STALL_TIER)
    if market.is_counter_kind(kind):
        tier = market.till_tier(kind, tier)

    till = market.purse(place, stall, day, tier)
    left = round(till - market.spent_today(c.scene.market_taken, place, stall, day), 2)
    haggled = tradecraft.haggled(c.scene, pc.ref, place, stall, day)
    # The keeper's own terms and the haggle, the one number the buy and sell ops read.
    percent, why = tradecraft.counter_terms(c.scene, pc, merchant, place, stall, day)
    haggle_spent = (tradecraft.dealing_key("haggle", pc.ref, place, stall, day)
                    in c.scene.dealings)
    shelf = market.on_sale(place, stall, day, c.scene.market_taken, tier, counter_kind=kind,
                           scale=market.scale_here(c.world, c.scene.location_id))
    # What the player's words asked for, picked on the counter if it is there — and if
    # it is not, the keeper says so (tbaMUD: "Sorry, I haven't got exactly that item.")
    # and nothing is guessed in its place.
    pick, want_line = "", ""
    picks: list[str] = []
    if want:
        found, _fits = goods.match_want(want, shelf)
        listed = goods.wants_among(want, shelf) if found is None else []
        if found is not None:
            pick = str(getattr(found, "id", ""))
        elif listed:
            # A list of things (#11): each one the shelf has, in the basket.
            picks = [str(getattr(g, "id", "")) for g in listed]
            pick = picks[0]
        else:
            who = getattr(merchant, "name", "") or "The keeper"
            thing = re.sub(r"^(?:a|an|some|the)\s+", "", want)
            want_line = (f"{who} has no {thing} on the counter"
                         # True only when every counter was asked: a want with no
                         # `line` is matched across the whole market first.
                         + (", and nobody at the market sells it"
                            if choices and not body.get("line") else "")
                         + ". This is what there is.")
    if choices:
        # A keeper minted for this counter is part of the save from now on.
        c.save()

    from rules import services as services_mod

    temple = services_mod.keeps_a_temple(merchant)
    temple_rows: list[dict] = []
    if temple:
        # A temple's wares are its castings (rules/services.py), priced as the engine's buy
        # door charges them (`Engine._buy_spell`: the keeper's terms, never a haggle), and
        # it buys nothing.
        scale = places_mod.scale_of(c.location) if c.location is not None else "town"
        percent, moved, _markup = c.engine()._cargo_terms(pc, merchant)
        for r in services_mod.menu(scale):
            gp = pricing.moved_cp(r["cp"], percent) / 100
            temple_rows.append({"id": r["id"], "name": r["spell_name"].capitalize(),
                                "tier": "common", "count": 1, "gp": gp,
                                "price": pricing.as_text(gp), "does_something": True,
                                "shelf": "magic", "staple": False})
        if want:
            found_row = services_mod.find(want, scale)
            pick = found_row["id"] if found_row is not None else ""
            want_line = "" if pick else (f"{merchant.name} casts no such spell for pay. "
                                         f"This is what the temple casts.")

    # An inn's or a tavern's rooms beside its food and drink (rules/lodging.py, playtest
    # 2026-11-17b #10), priced as the engine's buy door charges them (`Engine._buy_stay`:
    # the keeper's terms, never a haggle).
    from rules import lodging as lodging_mod

    stay_rows: list[dict] = []
    if not temple and lodging_mod.lets_beds(c.scene) \
            and _keepers.keeper_in(c.scene, str(c.scene.at or "")) is merchant:
        stay_percent, _why = pricing.seller_percent(c.scene, merchant)
        for r in lodging_mod.menu():
            gp = pricing.moved_cp(r["cp"], stay_percent) / 100
            stay_rows.append({"id": r["id"], "name": r["shown"], "tier": "common",
                              "count": 1, "gp": gp, "price": pricing.as_text(gp),
                              "does_something": True, "shelf": "gear", "staple": False})
        stay = lodging_mod.find(want) if want and not (pick or picks) else None
        if stay is not None:
            pick, want_line = stay["id"], ""

    return JsonResponse({
        "stall": stall, "place": place, "day": day, "pick": pick, "want_line": want_line,
        "picks": picks or ([pick] if pick else []),
        "line": counter.id if counter is not None else "",
        "counter": counter.label if counter is not None else "",
        "lines": _lines_of(c, at, choices) if choices else [],
        "seller": {"ref": merchant.ref, "name": str(merchant.name)},
        "till": {"gp": left, "text": pricing.as_text(max(0.0, left))},
        "purse": goods.purse_line(pc.purse, goods.coins_here(c.world, c.scene)),
        "purse_gp": round(goods.in_copper(pc.purse) / 100, 2),
        # Yours, at what a shop would pay — which is the number that matters when the
        # question is what you can get for it, not what it is worth.
        # Priced for THIS buyer in THIS town: a suspected character sees the markup
        # (`pricing.markup_for`) on both columns, which is the whole of what
        # "suspected" costs at a counter that does not refuse them.
        # And moved by a haggle won at this counter today (`Engine._op_haggle`, the
        # owner's option B, 2026-10-07): the numbers the engine will charge and pay.
        # A measured thing carries its unit, so fifty feet of rope reads "50 ft, 1 cp a
        # ft" and not "hemp rope ×50, 1 cp each" — fifty ropes (playtest 2026-11-15 #76).
        "mine": sorted(
            ({**_row(s, tradecraft.sell_price(
                pricing.what_a_shop_pays(s, seller=pc, town=place), percent), s.count),
              "unit": goods.unit_for(getattr(s, "base", "") or s.name)}
             for s in pc.stock.values() if not temple),
            key=lambda r: -r["gp"]),
        "theirs": temple_rows if temple else stay_rows + sorted(
            (_row(m, tradecraft.buy_price(pricing.worth(m, buyer=pc, town=place), percent))
             for m in shelf), key=lambda r: -r["gp"]),
        "haggled": haggled,
        # Why the prices moved, in words ("the smith likes you: 5% off"), or "".
        "terms": moved if temple else tradecraft.terms_said(merchant, percent, why),
        "terms_percent": percent,
        "can_haggle": not haggle_spent and not temple,
        "law": states.standing_with_the_law(pc, place),
        # Bulk trade goods (rules/trade.py): what this place makes, and the party's lots.
        "cargo": (dict(_cargo_block(c, pc, merchant), offers=[], lots=[]) if temple
                  else _cargo_block(c, pc, merchant)),
    })


def _sells_carried(merchant) -> bool:
    """Whether the panel's seller sells what they carry rather than a counter's shelf."""
    from rules import keepers, states

    return (merchant is not None and merchant.has_state(states.SELLS_WHAT_THEY_CARRY)
            and not keepers.keeps_a_counter(merchant))


def _carried_wares(c, pc, merchant, want: str) -> dict:
    """The panel's answer for somebody selling what they carry (playtest 2026-11-20 #6):
    "theirs" is their own `goods`, each line at the price `Engine._buy_carried` charges,
    counted as they hold it; they buy nothing ("mine" empty, as a temple's) and keep no
    till but their purse. The list IS the record — tbaMUD's `shopping_list` walks the
    keeper's own carrying list."""
    from rules import goods, pricing, states, tradecraft

    percent, why = pricing.seller_percent(c.scene, merchant)
    rows = []
    for key, n in merchant.goods.items():
        g = goods.good(key)
        if g is None or int(n or 0) <= 0:
            continue
        rows.append(dict(_row(g, tradecraft.buy_price(float(g.price_gp), percent),
                              int(n)), staple=False))
    rows.sort(key=lambda r: -r["gp"])
    pick, want_line = "", ""
    if want:
        found, _fits = goods.match_want(want, [goods.good(k) for k in merchant.goods
                                               if goods.good(k) is not None])
        pick = str(getattr(found, "id", "")) if found is not None else ""
    coins = goods.coins_here(c.world, c.scene)
    gp = round(goods.in_copper(merchant.purse) / 100, 2)
    place = str(c.scene.location_id or "")
    return {
        "stall": "", "place": place, "day": 0, "pick": pick, "want_line": want_line,
        "picks": [pick] if pick else [], "line": "", "counter": "", "lines": [],
        "seller": {"ref": merchant.ref, "name": str(merchant.name)},
        "till": {"gp": gp, "text": goods.purse_line(merchant.purse, coins)
                 if gp else "no coin"},
        "purse": goods.purse_line(pc.purse, coins),
        "purse_gp": round(goods.in_copper(pc.purse) / 100, 2),
        "mine": [], "theirs": rows, "haggled": 0,
        "terms": tradecraft.terms_said(merchant, percent, why, who=str(merchant.name)),
        "terms_percent": percent, "can_haggle": False,
        "law": states.standing_with_the_law(pc, place),
        "cargo": {"offers": [], "lots": [], "haul": {"lb": 0}, "carried_lb": 0,
                  "terms": ""},
    }


def _cargo_block(c, pc, merchant) -> dict:
    """The counter's bulk goods: {"offers", "lots", "haul", "carried_lb", "terms"}.

    `offers` are the trade goods the world says this settlement makes (a route's origin
    or its `sells` line), each with the next unit's price to the player, how much the
    market still has and where it sells dear (the routes' destinations first). `lots` are
    the party's cargo wherever it is, with what this market pays for the next unit of
    those that are here. Every number is the engine's (`trade.unit_now`, the seller's
    terms through `Engine._cargo_terms`); the totals are the engine's when the trade is
    made, since every unit moves the price. Empty lists where there is nothing."""
    from rules import goods as goods_mod, trade

    place = str(c.scene.location_id or "")
    engine = c.engine()
    percent, moved, markup = engine._cargo_terms(pc, merchant)
    coins = goods_mod.coins_here(c.world, c.scene)

    def text(cp):
        return goods_mod.purse_line(goods_mod.coins_for(max(1, int(round(cp)))), coins)

    offers = []
    for key, word in sorted(trade.supplied_at(c.world, place).items()):
        r = trade.row(key)
        each = trade.unit_now(c.scene, c.world, place, key) * markup * (100 - percent) / 100
        offers.append({"id": trade.PREFIX + key, "name": r["name"], "word": word,
                       "unit": r["unit"], "lb": r["lb"], "each_cp": round(each, 2),
                       "each": text(each), "left": trade.can_buy(c.scene, c.world, place, key),
                       "dear_in": trade.sells_dear_in(c.world, key, place)[:4]})
    reach = {id(x) for x in trade.reachable(c.scene)}
    lots = []
    for lot in trade.lots(c.scene):
        key = lot["key"]
        row = {"id": trade.PREFIX + key, "lot": lot["id"], "name": lot["name"],
               "said": trade.said(lot), "units": int(lot["units"]),
               "where": trade.where_said(c.scene, c.world, lot), "here": id(lot) in reach,
               "paid": text(lot.get("paid_cp", 0)) if lot.get("paid_cp") else ""}
        if id(lot) in reach:
            each = trade.unit_now(c.scene, c.world, place, key) / markup                 * (100 + percent) / 100
            row.update(each_cp=round(each, 2), each=text(each),
                       takes=trade.can_sell(c.scene, c.world, place, key),
                       wanted=trade.standing(c.world, place, key) == "demand")
        lots.append(row)
    haul = trade.haul_lb(c.scene)
    return {"offers": offers, "lots": lots, "haul": haul,
            "carried_lb": trade.with_party_lb(c.scene), "terms": moved}


@require_POST
def trade_do(request):
    """Actually hand something over, or actually pay for it."""
    c = campaign_mod.current()
    pc = c.scene.pc()
    if pc is None:
        return JsonResponse({"error": "nobody is being played"}, status=409)

    # The same guard `say` and the combat panel apply. Resolution is genuinely stopped
    # mid-list waiting on a d20, and running a second intent list through the engine
    # underneath it is how a suspension gets lost.
    if c.scene.awaiting:
        return JsonResponse({"error": "There is a roll waiting on you."}, status=409)

    refusal = _cannot_act(pc, "trade")
    if refusal:
        return refusal
    from rules import keepers as _keepers

    body = read_body(request)
    counter, merchant, _at, choices = _counter_pick(c, line=str(body.get("line") or ""))
    if choices:
        if merchant is None:
            return JsonResponse({"error": _keepers.shut_here(c.scene) or (
                f"Nobody is at {counter.label} just now.")}, status=409)
        shut = _keepers.shut_here(c.scene, merchant)
    else:
        shut = _keepers.shut_here(c.scene)
        merchant = _merchant_here(c.scene)
    if shut:
        return JsonResponse({"error": shut}, status=409)
    if merchant is None:
        return JsonResponse({"error": "There is nobody here to trade with."},
                            status=409)
    refusal = _counter_refusal(c, pc, merchant)
    if refusal:
        return refusal

    op = str(body.get("op", "")).strip().lower()
    if op not in ("sell", "buy"):
        return JsonResponse({"error": "sell or buy"}, status=400)
    from rules import services as services_mod

    if op == "sell" and services_mod.keeps_a_temple(merchant):
        return JsonResponse({"error": f"{merchant.name} buys nothing: a temple casts for "
                                      f"pay, and is no shop."}, status=409)
    carried = counter is None and _sells_carried(merchant)
    if op == "sell" and carried:
        return JsonResponse({"error": f"{merchant.name} sells what they carry and buys "
                                      f"nothing: there is no counter here."}, status=409)

    place, stall, day = _stall_of(c, counter, merchant, str(body.get("stall") or ""))
    item = str(body.get("item", "")).strip().lower()
    # A bulk lot is counted in pounds (rules/trade.py): the window's 999 was a shelf's.
    params = {"item": item, "stall": stall,
              "count": read_int(body, "count", 1, lo=1,
                                hi=CARGO_COUNT_MAX if item.startswith("cargo:") else 999)}
    # At a market's counter the keeper is named, so the tell says who was paid — never
    # the master, who sells nothing (I2).
    if counter is not None or carried:
        params["from_" if op == "buy" else "to"] = merchant.ref
    # The haggle, when the screen has offered a partial and the player took it. Only ever
    # lowers what is asked — see `_op_sell`.
    if op == "sell" and body.get("accept") is not None:
        params["accept"] = body["accept"]

    # A trade moves goods one way and coin the other. A raise between the two is
    # the worst half-application in the app: paid for, not delivered.
    undo = c.scene.snapshot()
    try:
        engine = c.engine()
        resolution = engine.run(engine.validate(
            [{"op": op, "actor": "pc", "because": "at the counter", "params": params}]))
    except IntentError as exc:
        c.scene.restore(undo)
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logging.getLogger(__name__).exception("a counter trade raised; the scene is restored and the player told")
        c.scene.restore(undo)
        # The same rule the drink button learned: a trade that cannot happen is a
        # sentence on the screen, never a 500 with an invisible error.
        return JsonResponse({"error": f"{type(exc).__name__}: {exc}"}, status=400)

    tell = _page_tells(c, resolution.outcomes)
    # On the record like every turn (`_log_turn`'s shape): frag T109 (owner's save
    # 2026-11-17) bought a good room here and the turn log had no row of it, so nothing
    # could say which stay was bought, or that it was bought at all.
    c.turn_log.append(history_mod.stamp(c, {
        "kind": "turn", "door": "trade",
        "intents": [{"op": op, "actor": "pc", "params": params, "because": "at the counter"}],
        "outcomes": [o.as_dict() for o in resolution.outcomes]}))
    c.transcript.append({"who": "gm", "kind": "consequence", "text": tell})
    c.save()
    return JsonResponse({"ok": True, "tell": tell})
