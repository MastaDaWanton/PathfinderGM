"""Planned narration: the engine lays the beat out, and the narrator writes one slot at a time.

The owner's switch (2026-10-10, "build the switch"): Settings → Narration, Free or Planned
(`houserules.narration()`). Free is the narrator as it has always written — one call, the
whole beat, the scene and the tells in front of it. Planned is this module.

**What was measured** (2026-10-09, three live runs on the owner's gemma-4-12B heretic, every
beat hand-scored against the engine's facts; the bench is the prototype `plan_bench2.py`):

    free narrator:  ~10 errors in 12 town beats, ~8 in 10 conversation beats, ~8-9 in 8
                    fight beats — invented people (an apprentice, a gate guard, a lone
                    rider), invented inns and institutions, a whole window escape written
                    when the engine said only "battle is joined", a beat pasted verbatim
                    as the answer to a new question;
    planned, slots realised one at a time:  ~4 / 12, ~3 / 10, ~2 / 8.

Planned beats ran 380-580 characters against 620-1150, and 5-9 s against ~25 s. The cost
is plainer prose with less colour, and people who are evasive where the world holds no
answer for them. Both halves go in the setting's help text.

**How it was done before.** This is the content-plan-then-realise shape of the classical
NLG pipeline (Reiter & Dale, *Building Natural Language Generation Systems*, 2000:
document planning, microplanning, realisation), with the plan given to a language model
as Narayan et al.'s question-answer *blueprint* (Conditional Generation with a QA
Blueprint, TACL 2023; Text-Blueprint, EACL 2023 demo). Their iterative variant — each
span written against the plan and what is already written — is the one used here: in the
bench it beat writing every slot in one call, which answered the five-factions way
(CLAUDE.md: a model asked for N things answers in parallel).

**The slots** (v2, from the bench's first run):

  * ``still`` — where the last beat's situation stands, changing nothing. Omitted on an
    arrival and when there is no last beat.
  * one slot per ACT the engine decided, the player's own line riding on the FIRST (a
    separate ``doing`` slot only when the engine decided nothing). The player's line and the
    tell each had a slot in the first run and said the same thing twice.
  * ``matter`` — the open matter (`cards.thread_to_pull`), when there is one.
  * ``reply`` — out of fights only: ONE person present answers, only from what the scene
    says they know, or says they do not know.
  * no closing slot: it came back as "…stretches out before you" on every beat.

**An act, not a tell** (flaw (b) of the bench): a goodbye came as three tells — leave
Jarek, leave Arinthal, speak to Jarek — and gave three farewell sentences. Tells are
aggregated before they become slots, which is the classical pipeline's own answer to
repetitive messages (Reiter & Dale's *aggregation*, a microplanning step: messages that
share a participant or an act become one sentence). The test is the engine's, never the
words: outcomes of one intent, consecutive outcomes of one op, or consecutive outcomes of
one family of ops (`_FAMILIES`: talk; places). Each act is ONE slot, shown every tell in
it, and told they are one moment.

**The "still" slot copies** (flaw (a)): in the bench's two runs, 12 of 16 "still" slots
shared a five-word run with the beat before them and 6 of 16 were near-verbatim (9-20
shared runs). The ask now says new words and never a phrase of the last beat — and that is
an instruction, which CLAUDE.md says will not hold alone. So the copy is detected in code
(`copied_from`, shared five-word runs), the slot is asked once more with the copied words
named, and if it still copies it is dropped: by definition it changes nothing.

Everything after the slots is the pipeline's, the same tail `GMAgent.narrate_turn` runs
over a free draft: the page pass, the deterministic backstops, the targeted sentence
repairs and the hand-back. Not the scene-length floor or the whole-beat polish, which would
write free prose back over the plan — the comment at that tail says why, step by step.

**The rough edges** (the owner, 2026-10-16, "fix the planned narration rough edges"; each
measured before and after on the live model, the numbers where the code is):

  1. the "still" slot restated the last beat's action — a state now, and only on a turn
     whose own act does not move the scene (`build_plan`);
  2. answers with nobody saying them — who answers is the engine's (`addressee`), and the
     line is composed in code (`compose_reply`);
  3. a garbled matter sentence — the matter's fact alone, and the page checks on every
     slot as it is written (`page_fault`);
  4. beats of 900 characters — a budget shared out by priority (`allocate`, `_fit`,
     `_hold_to_budget`);
  5. a remake that came back as free prose — the marked slots asked again (`remake`).

A reply slot is judged as it is written by the registered `narration-in-quotes` check and
asked once more if it fails (`write(check=…)`): measured on the first live planned beat
(2026-10-10), the master of the market answered in the third person ("…the master of the
market maintains the order…") and the check, run on the page, cut the whole answer.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field

from . import client, prompts
from . import narration as narration_mod

# The beat's budget, in characters, and how it is shared out (rough edge 4, 2026-10-16).
# Measured live on 2026-10-10: the gate beat ran to 900 characters across six slots, every
# slot written to its own generous ceiling. A table GM's beat is a paragraph; the free
# narrator's own fight ceiling (`narration.MAX_COMBAT_CHARS`) is the fight budget here, so
# the two narrators share one sense of how long a fight beat is. Out of fights, 650: the
# bench's planned beats that read best ran 380-580 (2026-10-09), and an arrival or a
# question answered needs a little more than a blow.
#
# 850 since 2026-11-21 (the owner's ruling on the richer-prose bench's Rich-N arm,
# pgm-work richer-prose-results.md): with WHAT IS HERE TO SEE beside the first act
# (`see_lines`), 105 paired non-fight beats ran 406 -> 478 characters (+71, CI +56..+87)
# at the same errors/beat (0.067 both, three blind scorers) and the same invented-scene
# rate (0.34 / 0.35). The budget alone changes nothing (beats sat well under 650, and
# 1800 -> 1400 changed nothing in 2026-10-09): it is the room the see block's facts need.
BEAT_BUDGET = 850
# What each kind of slot is asked to fill, and the least it is worth writing at all. An act
# grows by `FACT_EACH` for each further tell in it, to `FACT_CEILING`.
FACT_WANT = 220
FACT_EACH = 120
FACT_CEILING = 460
DOING_WANT = 220
KEEPS_WANT = 220
REPLY_WANT = 240
STILL_WANT = 140
MATTER_WANT = 160
ASIDE_WANT = 140
# A blow written from its facts (`blow_facts`): two or three sentences, and a little more
# for each further blow in one act; and the fight's surroundings, one clause.
BLOW_WANT = 300
BLOW_EACH = 100
GROUND_WANT = 120
# What the ground clause looks at (see where `build_plan` asks); None is a beat with no
# ground clause at all, and two of them follow each aspect, so a fight hears its ground on
# one beat in three. "What is underfoot" was asked first and wrote "Beneath your feet are
# heavy wooden tables" on the rerun (the tavern's ground is "tables, benches and a hearth"),
# so the floor is asked for as the floor itself, and last.
_GROUND = ("what already stands about here, walls or furniture or whatever is there", None,
           None, "the light here and what it falls on", None, None,
           "the floor itself, the ground the feet are on", None, None)
SLOT_FLOOR = 110
# Which slots go first when the budget is short: the acts are the beat (never dropped), the
# answer to the player's own question next, then the state, the open matter, and somebody
# going on with their business. Agenda-style priorities over content to be said, the shape
# planners have used for length control since Hovy's PAULINE ("Controlling a Language
# Generation Planner", IJCAI 1989); the alternative — every slot shortened in proportion —
# was rejected because a slot squeezed below a sentence is a fragment, and the rule here
# is that no sentence is ever cut mid-way.
PRIORITY = {"fact": 0, "doing": 0, "keeps": 0, "reply": 1, "still": 2, "ground": 2,
            "matter": 3, "aside": 4}
# The grammar ceiling is held above the asked length, so the sampler never closes the
# string mid-word (item 6, 2026-09-30); the slot is then fitted to whole sentences in code.
GRAMMAR_ROOM = 1.6
# How long a run of words the "still" slot may share with the last beat: five, the length
# at which the bench's shared runs were all copying and none were "the crowd" or "you".
COPY_RUN = 5

# Ops that are one act when they come together. Engine vocabulary, never English: a
# goodbye is `leave_talk` x2 and a `say` (measured, the bench's talk run, beat 10); an
# arrival is `found` and `travel` (the fight run, beat 1 — three sentences on one door).
_FAMILIES = (
    frozenset({"say", "leave_talk", "talk"}),
    frozenset({"found", "travel", "journey", "venture", "call_on"}),
)


# The world's own ops that make somebody or somewhere real for the act that follows them.
_MADE_FOR_THE_ACT = frozenset({"introduce", "spawn", "found"})

# An act slot's ask when nothing else shapes it; the player's own `say` slot has it swapped
# for "say it and stop" when the one spoken to answers in the reply slot (`build_plan`).
_AS_IT_HAPPENS = "Show it as it happens."


class PlanFailed(RuntimeError):
    """A slot call failed or came back empty. The beat goes to the free narrator."""


class SlotMalformed(ValueError):
    """A slot's reply that is not the object its schema asks for, with the reply kept.

    Ponytail audit 2026-11-07 (smaller finding): `call_slot` returned `reply, reply.json()`
    in one expression, so a reply that would not parse raised before the caller held it,
    and the call was logged with `raw: ""` — the one artefact that says what the model
    wrote, lost. A reply that parsed to a list or a string reached `realise` and died on
    `.get` outside every `try`, logged nowhere."""

    def __init__(self, why: str, reply):
        super().__init__(why)
        self.reply = reply


@dataclass
class Planned:
    """One planned beat: the page, and everything that wrote it."""
    text: str
    slots: list[dict]
    # Every model call, in order: {"key", "messages", "raw", "seconds", "model", "note"}.
    calls: list[dict] = field(default_factory=list)
    # The plan as one prompt — the bytes every slot call opens with — for the training
    # log's `messages` (play/corrections.py).
    messages: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    model: str = ""
    # The tells check (`_tells_kept`): each read as `TellsRead.as_log` gave it, for the
    # turn log's `tells-faith` row; and one record per slot it remade or cut, for the
    # machine-corrections training log (`play/corrections.log_auto`).
    faith: list[dict] = field(default_factory=list)
    remade: list[dict] = field(default_factory=list)
    # The promises the replies kept as the engine can keep them (`_promise_kept`): one
    # {"ref", "terms"} each, recorded by the caller once the beat stands (`promises.promise`).
    promised: list[dict] = field(default_factory=list)


# --- what the engine decided ---------------------------------------------------------

def arriving(outcomes) -> bool:
    """Whether this turn's travel brought the party somewhere new — read off the travel
    outcome's own biome effect, the same test `views._finish` makes for `already_there`.
    The bench read it off the tell's words ("You are at … now."); this does not."""
    return any(
        getattr(o, "op", "") == "travel" and any(
            e.get("kind") == "biome" and e.get("place") != e.get("was_place")
            for e in (getattr(o, "effects", None) or []))
        for o in outcomes or [])


def _words_in_a_deed(reading, words: str) -> bool:
    """Whether the words a say of the player's carries lie inside the span the reader gave
    to a deed — an act that is not speech — so that the asking and the deed are one span of
    the line, read twice (the say comes of the speech injector, `judgement.inject_say`).
    Spans and their places, read in code; no English is read."""
    from . import interpret

    if not isinstance(reading, dict) or not words:
        return False
    said = " ".join(str(words).lower().split()).strip(" .,;:!?")
    if not said:
        return False
    return any(isinstance(a, dict) and a.get("act") not in interpret._SPEECH_ACTS
               and said in " ".join(str(a.get("span") or "").lower().split())
               for a in reading.get("actions") or [])


def ask_before_the_deed(grouped: list[list], engine, reading) -> list[list]:
    """The player's request told before the deed it asked for, when the two are one span
    of the line: the say's act moved to just before the first act of the player's that is
    about the person they spoke to (`Outcome.about`).

    The engine runs the say last (`judgement.inject_say` appends it, "speech last among the
    declarers"), and the plan's slots follow the outcomes. Measured on the final rerun of
    2026-11-05, "I ask the smith to forge me a longsword" (read as one `commission` span;
    the say injected from the same words): the page told the smith spoiling the blank, or
    taking the fee, and THEN "You look at the smith and request that they forge a longsword
    for you" — on 7 of 7 runs, and in the baseline and round 1 alike; 6 of the 7 scored
    broken pages ("request told after the result; events told backwards").

    Only when the say's words lie inside a deed's span (`_words_in_a_deed`): a line of
    speech the reader read as speech of its own ("I pay the smith and thank him") keeps its
    place in the order the engine ran it."""
    pc = engine.scene.pc() if hasattr(engine.scene, "pc") else None
    me = str(getattr(pc, "ref", "") or "")
    for n, act in enumerate(grouped):
        said = next((e for o in act if getattr(o, "op", "") == "say"
                     for e in (getattr(o, "effects", None) or [])
                     if isinstance(e, dict) and e.get("kind") == "said"
                     and str(e.get("who") or "") in ("", me)), None)
        if said is None:
            continue
        to = str(said.get("to") or "")
        if not to or not _words_in_a_deed(reading, str(said.get("words") or "")):
            return grouped
        for k in range(n):
            if any(str(getattr(o, "actor", "") or "") in ("", me)
                   and getattr(o, "op", "") != "say"
                   and to in (getattr(o, "about", None) or ())
                   for o in grouped[k]):
                return grouped[:k] + [act] + grouped[k:n] + grouped[n + 1:]
        return grouped
    return grouped


# The ops whose work the person answering did this very turn at the player's word: their
# reply is told what came of it. Only the commission is measured (below); a sale or a haggle
# is the player's deed with somebody, and how a reply reads beside one was not re-asked.
_ANSWERS_KNOWING = frozenset({"commission"})


def _their_own_work(grouped: list[list], speaker: dict) -> str:
    """What the person answering has just done at the player's word this turn, as the
    engine decided it, for their reply (`build_plan`): the act's own tell as its page line
    (`engine_line`, numbers off). Whom the act was about is `Outcome.about`, a ref; the
    fact itself is the tell and nothing else (law 3) — that a spoiled job is no job is in
    the commission's own tell (`rules/commission.py`).

    Measured on the final rerun of 2026-11-05, the commission line: the smith spoiled the
    blank on 5 of 7 runs and the reply answered the request as if nothing had happened ("I
    can shape this for you", "I'll have it ready once I've hammered the shape true") or, on
    the made-up-work re-ask, as done ("It is finished. The metal is stubborn", run 2).
    Re-asked with the recorded calls, 4 spoiled runs x 4 at the slot's temperature: the
    reply told the work done, promised or held as a job 13 of 16 times as recorded (the ask
    told first); 7-9 of 16 with the act's line; 3-5 of 16 with the line and "holds no job
    of the player's now: nothing is being made for them" (judged by hand; "I can redo it"
    counted as an offer, not a job) — the words the tell now ends on."""
    lines = [engine_line([o.tell]) for act in grouped for o in act
             if getattr(o, "op", "") in _ANSWERS_KNOWING and getattr(o, "tell", "")
             and speaker["ref"] in (getattr(o, "about", None) or ())]
    if not lines:
        return ""
    name = speaker["name"]
    return (f" {name[:1].upper() + name[1:]} has just done this, as the engine decided it, "
            f"and answers knowing it: {' '.join(lines)}")


def player_dead(engine) -> bool:
    """The player's character is dead this moment: the engine's tag (`state.down.dead`, a
    prefix question, never a condition string), read after the turn resolved. A beat that
    dealt the death ends on it (`build_plan`, `GMAgent._groom`), and the death screen takes
    the turn (`views._the_player_died`)."""
    scene = getattr(engine, "scene", None)
    pc = scene.pc() if scene is not None and hasattr(scene, "pc") else None
    return pc is not None and pc.has_state("state.down.dead")


def _family(op: str):
    return next((f for f in _FAMILIES if op in f), None)


def _one_intent(a: str, b: str) -> bool:
    """Whether two outcomes came of one intent: the same id, or one the engine derived
    from the other (`Engine` writes the step a blow needs as "<id>-close"). Measured on the
    first live planned fight (2026-10-10): "closes 10 ft to strike" (i1-close) and the
    blow (i1) were two slots, and the first already landed "a second blow"."""
    a, b = str(a or ""), str(b or "")
    return bool(a and b) and (a == b or a.startswith(b + "-") or b.startswith(a + "-"))


def acts(outcomes) -> list[list]:
    """The outcomes that carry a tell, aggregated into acts (flaw (b), the module note):
    one intent, or consecutive outcomes of one op, or of one family of ops."""
    groups: list[list] = []
    for o in outcomes or []:
        if not getattr(o, "tell", ""):
            continue
        if groups:
            last = groups[-1][-1]
            same_intent = _one_intent(o.intent_id, last.intent_id)
            fam = _family(o.op)
            if same_intent or o.op == last.op or (fam is not None and last.op in fam):
                groups[-1].append(o)
                continue
        groups.append([o])
    # A person or place the world made for the act after it is part of that act: measured
    # live 2026-10-10, "I find whoever keeps watch on the gate and ask them…" came as
    # `introduce` (the guard) then `say`, the player's line rode the introduce slot, and
    # the say slot asked the same question again in the next sentence.
    merged: list[list] = []
    carry: list = []
    for g in groups:
        if all(getattr(o, "op", "") in _MADE_FOR_THE_ACT for o in g):
            carry += g
            continue
        merged.append(carry + g)
        carry = []
    if carry:
        merged.append(carry)
    return merged


def present(engine) -> list[dict]:
    """Everyone here but the player, as the plan names them: ref, name, and what they are
    — down, dead, and their people said as a people, never as a name."""
    from rules import faces
    from rules import states as states_mod

    out = []
    for ref, a in engine.scene.actors.items():
        if a.is_pc or not a.name or a.has_state("state.hidden"):
            continue
        what = []
        # Dead is the engine's tag, never "below zero": a creature under 0 hit points is
        # dying (CRB p.191; `rules.engine.left_after` bands it "down", not "dead"). Called
        # "dead" here until 2026-11-04, beside the blow's own "down", and the diagnosis's
        # "I finish off the dying bandit" was scored as an invented kill on 4 of 7 runs
        # (the player's line and the severity wording carried it too: see `_SEVERITY`).
        # A broken construct is as inert as the dead (`states.lifeless`, ponytail audit
        # #18), and was called "dying" here below 0: it never bleeds and never dies of it.
        dead = states_mod.lifeless(a)
        if a.has_state("state.down.broken"):
            what.append("broken, on the ground")
        elif a.has_state("state.down.dead"):
            what.append("dead")
        elif a.hp < 0:
            what.append("dying, on the ground")
        elif a.is_down:
            what.append("down")
        elif a.has_state("state.position.prone"):
            # Lying where they fell. The diagnosis's trip line had the wolf knocked prone,
            # and the next turn's blow at it wrote "though it remains standing".
            what.append("prone, on the ground")
        if a.has_state(states_mod.GUARD):
            # Who is the law, said where the people are listed: an arrest's tell names
            # the watch who come, and without this the next name on the list came with
            # them ("Pallo Farrow, Vessa Duskwatch, and the two Grippli guardsmen", the
            # 2026-11-05 rerun; `arrest.who_come` has the counts).
            what.append("of the watch")
        people = faces.people_of(str(getattr(a, "appearance", "") or ""))
        if people:
            what.append(f"one of the {people} people; {people} is their people, not "
                        f"their name")
        body = _body(a)
        if body:
            what.append(body)
        # Kept far with no square, out of a fight: further in, where the player has not
        # seen it (`Engine._inhabit`'s "Something lives here: a mite, further in.").
        scene = engine.scene
        further = (not getattr(scene, "in_encounter", False)
                   and (getattr(scene, "zones", None) or {}).get(ref) == "far"
                   and ref not in (getattr(scene, "positions", None) or {}))
        out.append({"ref": ref, "name": a.name, "what": ", ".join(what),
                    "can_answer": not dead and not a.is_down, "further_in": further})
    return out


def _body(creature) -> str:
    """A creature's size and kind from its record, said as a fact the slot may not
    contradict: "a Medium monstrous humanoid, about a grown man's height — no bigger". ""
    for a person, whose body is their people's and their face's.

    The owner's report (2026-10-27, 0.2.21): the grioth, a Medium monstrous humanoid, was
    "a massive creature", "a large, monstrous figure" and "the towering figure", and no
    slot had been given a size at all. Takes an Actor, or a `Scene.gone` record."""
    from rules import bestiary

    if isinstance(creature, dict):
        words = str(creature.get("body") or "")
    else:
        try:
            words = bestiary.body_words(creature)
        except Exception:  # noqa: BLE001 — a block that will not load says nothing
            words = ""
    return bestiary.body_said(words)


def gone(engine, outcomes) -> list[dict]:
    """Who this beat's outcomes took out of the scene (`Scene.gone_in`), as the plan names
    them: they are not HERE NOW, but the act slot's tell is about them."""
    scene = engine.scene
    out = []
    for g in (scene.gone_in(outcomes) if hasattr(scene, "gone_in") else ()):
        what = _body(g) or (f"one of the {g['people']} people" if g.get("people") else "")
        out.append({"ref": g["ref"], "name": g.get("name") or "", "what": what})
    return out


def _place(engine) -> str:
    try:
        here = engine.here()
        return str(getattr(here, "name", "") or getattr(here, "id", "") or "")
    except Exception:  # noqa: BLE001 — a scene with no place still has a beat
        return ""


# --- the blow, from the engine (planned fights, 2026-10-16) ----------------------------------
#
# The owner: "make planned narration fights less plain". Measured on the 2026-10-16 fight
# benches: planned fight beats were accurate (5 errors in 21) and one sentence long, 120-190
# characters, because the slot was handed a tell ("Kesst Vayr hits the guard for 5 non-lethal
# bludgeoning") and told "show it", and a model told nothing more says nothing more.
#
# The colour comes from what the engine knows, so it cannot add an error. How the traditions
# do it, and what was taken:
#   * DikuMUD's descendants (tbaMUD `fight.c`, `dam_message`): a table of nine messages
#     chosen by damage — "misses", up to "OBLITERATES". Taken: a severity tier per blow.
#     Not taken: tbaMUD's thresholds are ABSOLUTE damage (dam <= 2, <= 4 … > 23), so the same
#     blow reads the same against a rat and a dragon; here the tier is the damage against the
#     target's own maximum hit points.
#   * Dungeon Crawl Stone Soup (`attack.cc`): punctuation scaled by damage, and how a miss
#     missed scaled by the margin (`evasion_margin_adverb`: "barely", "closely",
#     "completely"); monsters described by wound level. Taken: the miss told by its margin,
#     and the target's condition after the blow as a band.
#   * Dwarf Fortress: every layer of every body part, weapon and material in the log. Not
#     taken: the log runs to pages and players report scrolling and missing what mattered;
#     the engine here holds no body parts, and inventing one would be the error this avoids.
# I could not confirm DCSS's exact wound thresholds from its source (`mons_get_damage_level`
# is not in the files I could read); the bands are this game's own. They are computed by
# the ENGINE as each swing falls (`rules.engine.blow_severity`, `left_after`, `miss_how`)
# and carried on `Outcome.blows`, the tell's structured twin — the third law's own answer
# ("if the narrator needs a fact, the fact becomes part of a tell"): this reads no effect,
# roll or AC, only the engine's words for them.
#
# Every phrase is ours and comes in three wordings, walked least-recently-used
# (`narration.least_recently_used`, the anchors' and death lines' rule), because a model
# shown "dryly" writes "dryly" nine beats in nine (the talk bench, 2026-10-16).

# The engine's bands (`rules.engine.blow_severity`, `left_after`, `miss_how`, carried on
# `Outcome.blows`), each in three wordings.
#
# Each phrase is read as a fact, so each must be true of the band and no more (2026-11-04,
# the 704-beat diagnosis, docs/narration-diagnosis.md). "a brutal blow that could end it"
# was written as the end: re-asked six times with the slot's own recorded call, the dying
# bandit's blow came back killed 6 of 6 ("ends the bandit's life", "finished"); without the
# player's "finish off" 3 of 6, still from this phrase; with neither, 0 of 6. "rocks them"
# came back "you are thrown back by the force of the strike" on an enemy turn.
_SEVERITY = {
    "glancing": ("a glancing blow that barely bites", "a light touch, more sting than wound",
                 "a scrape of a blow"),
    "solid": ("a solid blow that lands true", "a clean strike with real weight behind it",
              "a hit that tells"),
    "heavy": ("a heavy blow that lands hard", "a hard strike that drives deep",
              "a punishing hit"),
    "brutal": ("a brutal blow that bites deep", "a savage strike that tears into them",
               "a devastating hit"),
}
_NONLETHAL = ("it bruises and stuns rather than cuts", "it hurts without drawing blood",
              "a blow meant to drop them, not to kill")
_LEFT = {
    "marked": ("barely marked", "hardly touched", "still fresh"),
    "hurt": ("hurt but steady", "marked but still sure on their feet",
             "wounded, still dangerous"),
    # Never "slowing": slowed is a condition (CRB p.567) the engine did not apply, and the
    # 2026-11-05 rerun's wolf bite came back "leaving you reeling and slowed".
    "bloodied": ("bloodied", "blood running from it", "badly marked"),
    # No wording names a condition the band is not (2026-11-15 playtest #63: "you
    # stumble, left unsteady on your feet" after a plain hit). Staggered and shaken are
    # conditions (CRB pp.567-568); only the "staggering" band is the book's staggered
    # (non-lethal equal to hit points, CRB p.191), so only it may say so.
    "badly hurt": ("badly hurt, barely holding on", "hurt badly, the wound telling",
                   "close to falling"),
    "shaken": ("hurting from it", "rattled", "blinking it away"),
    "reeling": ("reeling", "the beating telling on them", "close to dropping"),
    "staggering": ("staggering, all but out", "barely upright", "one more and they drop"),
    # Exactly 0 hit points: the condition tell's own words ("disabled: still standing",
    # `rules.engine` CONDITION_TELLS), never "down" beside it (playtest 2026-11-20 #24).
    "disabled": ("disabled: still standing, but any real effort now costs blood",),
    "down": ("down",),
    "dead": ("dead",),
}
_MISS = {
    # A natural 1 is a miss and nothing more (CRB p.178): "thrown off balance" was a
    # condition the engine never applied, and it reached the page as "You are thrown off
    # balance" on the swinger's miss (playtest 2026-11-15 #63).
    "wild": ("badly wide, a clumsy miss", "nowhere near the mark",
             "a wild swing that finds only air"),
    "cover": ("the cover between them takes it", "it strikes the cover instead",
              "it is turned by what stands between them"),
    # Never "grazes": a graze is a hit. In the 2026-11-04 diagnosis the wolf's close misses
    # (two short of the AC) came back "Its teeth graze your skin" on 6 of its baseline turns,
    # 3 of them scored as errors; the recordings do not keep which of the three wordings
    # each call was shown, so this word is the likely source, not a proven one.
    "close": ("a near thing, only just turned aside", "it passes a finger's width wide",
              "so close it stirs the air at their ear"),
    "wide": ("well wide of the mark", "it never comes close", "easily avoided"),
    "plain": ("turned aside", "it misses", "it is evaded"),
    # The light's miss chance decided it (`miss_how` never says this; the engine's
    # concealment step does): the mark could barely be seen.
    "unseen": ("lost in the poor light, it finds nothing", "it falls where the mark only "
               "seemed to be", "the gloom hides the mark, and it meets empty air"),
}


def _pick(said, key: str, pool) -> str:
    return pool[narration_mod.least_recently_used(said, key, len(pool))]


# --- what is here to see (out of fights, 2026-11-21) -----------------------------------
#
# The owner: "slightly longer prose outside combat", with nothing added to the scene. The
# research (pgm-work richer-prose-paths.md, A5-A7) found the place's own facts already in
# the brief but buried mid-prompt (Liu et al., "Lost in the Middle", TACL 2024: the middle
# of a long context is used least), and the planned prompt holding no demonstration at all
# (CLAUDE.md: instruction volume loses to demonstration volume). So the beat's first act
# slot is shown a few of those facts beside its own ask (SillyTavern's Author's Note rule:
# the nearer the bottom, the more impact), with one synthetic demonstration. Measured on
# the 2026-11-20/21 bench (richer-prose-results.md): +71 characters a beat, errors and
# invented-scene content unchanged, prose 2.96 -> 3.02 (not significant), no added
# seconds. Fights keep their own shape: the fight arm waits on a verb fix and a monster
# bench.
#
# The demonstration is synthetic, from no world the game holds, with its own closed list
# of distinctive words: grown examples were copied as furniture once ("the heavy oak desk
# you just searched", narration.py MIN_SCENE_CHARS' note), so a word of it on the page
# that the scene does not hold is a leak, and the slot is asked again (`demo_leak`).
_ACT_DEMO = (
    "HOW AN ACT IS WRITTEN WITH WHAT IS HERE TO SEE (an example from another place; "
    "nothing in it is here):\n"
    "FACTS: The engine decided this: you ask the ferry-keeper when the crossing goes. "
    "WHAT IS HERE TO SEE: underfoot: tarred planks, wet with spray; the hour: early "
    "evening; the place in its own words: a landing where the river runs wide and brown.\n"
    "PROSE: On the tarred planks of the landing, still wet with spray, you ask the "
    "ferry-keeper when the crossing goes. Behind them the river runs wide and brown in "
    "the early evening.")
# Only the demonstration's own words, never an ordinary one: "landing", "crossing" and
# "planks" were in the bench's list, and "landing" matched 3 base beats that held no
# demonstration at all (the stairs' landing).
_DEMO_WORDS_ACT = ("ferry-keeper", "ferry", "tarred")


def demo_leak(text: str, words, context: str) -> list[str]:
    """The demonstration's own words on the page that the scene does not hold: each of
    `words` written in `text` and absent from `context` (the plan, what is already
    written). Code over a closed list, as `copied_from` is."""
    def has(hay: str, w: str) -> bool:
        return re.search(r"(?<![a-z-])" + re.escape(w) + r"(?:e?s)?(?![a-z-])",
                         hay.lower()) is not None

    return [w for w in words if has(text, w) and not has(context, w)]


# Which brief lines are things to see, by the brief's own headings (gm/brief/here.py,
# gm/brief/land_around.py, `prompts.scene_brief`): our structure, read as structure.
_SEE_HEADS = (("underfoot", re.compile(r"^\s*UNDERFOOT at [^:]*?\):\s*(.+)$", re.M)),
              ("the place in its own words",
               re.compile(r"^\s*THE PLACE, IN ITS OWN WORDS:\s*(.+)$", re.M)),
              ("close by", re.compile(r"^\s*close by:\s*(.+)$", re.M)),
              ("the ground here", re.compile(r"^\s*underfoot here:\s*(.+)$", re.M)),
              ("the hour", re.compile(r"^WHEN \(fact\):\s*(.+)$", re.M)))
# What an act slot grows by for each line it is shown (A7: length follows facts).
SEE_EACH = 70


def see_lines(brief: str, engine, said=None) -> list[str]:
    """WHAT IS HERE TO SEE: two of the brief's own place facts, least recently used first
    (the ground slot's rule: a place's one phrase said every beat is a formula), the
    light when the engine says it is poor (`light_shown.sight`, which the page is held
    to), and the hour. Each capped to one line.

    The hour without its day number: on the bench, a wait's slot shown "day 4, evening"
    wrote "the early morning light of day five" beside a tell saying "the next day" (2 of
    the arm's 7 tells-check remakes). The day is the tell's to say."""
    found = []
    for label, rx in _SEE_HEADS:
        m = rx.search(brief or "")
        if m:
            found.append(f"{label}: {_one_line(m.group(1), 220)}")
    hour = [re.sub(r"^the hour: day \d+,\s*", "the hour: ", f) for f in found
            if f.startswith("the hour:")]
    rest = [f for f in found if not f.startswith("the hour:")]
    if len(rest) > 2:
        start = narration_mod.least_recently_used(said, "planned.see", len(rest))
        rest = [rest[(start + k) % len(rest)] for k in range(2)]
    try:
        from .checks import light_shown

        seen = light_shown.sight(engine.scene)
        # Total darkness seen by darkvision is said too (playtest 2026-11-23 #1).
        dark_eyes = None if seen else light_shown.dark_seen(engine.scene)
    except Exception:  # noqa: BLE001 — no light reading, no light line
        seen = dark_eyes = None
    light = ([f"the light: {seen['level']} ({seen['why']})"] if seen else
             [f"the light: none, total darkness ({dark_eyes['why']}); the player sees by "
              f"darkvision, in greys without colour"] if dark_eyes else [])
    return rest + light + hour


def see_slot(slots: list[dict], brief: str, engine, weight: str = "usual",
             kind: str = "act", outcomes=()) -> None:
    """WHAT IS HERE TO SEE and its demonstration on the beat's act slot, in place, out of
    a fight; the slot grows by `SEE_EACH` a line, to `FACT_CEILING` — or, on a beat that
    matters (`beat_weight` "full"), is asked for a full passage (`FULL_WANT`).

    The lines are `see_lines` and the SET DRESSING sheet beside them (`gm/set_dressing`,
    more of it the heavier the beat); the demonstration is one passage of the beat's
    kind from the library (`gm/passages`, long on a full beat), the ferry landing when
    the library has none. The slot dressed is the first act, or the last on a beat that
    ends a fight: the fight's end is the moment, and a blow slot before it keeps its own
    blow facts. On an arrival it is the act that walked there: the first live probe put
    the bridge's whole sheet on the goodbye before the walk ("You turn your back on
    Ashla …"), and the arrival slot after it got nothing."""
    from . import passages, set_dressing

    if getattr(engine.scene, "in_encounter", False):
        return
    acts = [s for s in slots if s["key"].startswith("fact") or s["key"] in ("doing", "keeps")]
    first = (acts[-1] if kind == "fight" else acts[0]) if acts else None
    if kind == "arrival":
        came = {getattr(o, "tell", "") for o in outcomes or []
                if any(isinstance(e, dict) and e.get("kind") == "biome" and e.get("place")
                       and e.get("place") != e.get("was_place")
                       for e in (getattr(o, "effects", None) or []))} - {""}
        first = next((s for s in acts if came & set(s.get("tells") or ())), first)
    said = getattr(engine.scene, "said", None)
    lines = see_lines(brief, engine, said)
    if first is not None and weight != "brief":
        have = {x.split(":", 1)[0] for x in lines}
        lines = lines + set_dressing.sheet(engine, brief, weight, have)
    if first is None or not lines:
        return
    if weight == "full":
        # The settlement's own sentence is a social fact ("Branford runs on priest-scribes
        # holding informal authority…"): nothing to see, and on the replay a full passage
        # turned it into a person on 7 of 28 arrivals. An ordinary beat keeps it as before.
        lines = [x for x in lines if not x.startswith("the place in its own words")]
        # Length follows the facts: too few concrete lines and the beat is asked as usual.
        if set_dressing.concrete(lines) < set_dressing.FULL_NEEDS:
            weight = "usual"
    full = weight == "full"
    block = passages.pick(kind, "long" if full else "short", said)
    first["see"] = ("WHAT IS HERE TO SEE (engine facts about this place now; work "
                    + ("several" if full else "one or two")
                    + " of them into the act, in your own words, only as they are; nothing "
                    "beyond them):\n" + "\n".join(f"- {x}" for x in lines)
                    + "\n\n" + (passages.shown(block) if block else _ACT_DEMO))
    first["demo_words"] = tuple(block["words"]) if block else _DEMO_WORDS_ACT
    if full:
        first["full"] = True
        first["want"] = max(first["want"], FULL_WANT)
    else:
        first["want"] = min(FACT_CEILING, first["want"] + SEE_EACH * len(lines))


# --- how much a beat weighs (2026-11-28, feat/rich-prose) ------------------------------
#
# The owner's second idea: code decides each beat's weight from engine facts, never a
# model. A beat that matters gets a full passage: arriving somewhere for the first time,
# a stranger first seen, a fight ending, something found. A beat where nothing was
# decided, or everything tried was refused, stays as short as it was. The traditions do
# exactly this for rooms: Inform's room description is printed in full on the first visit
# and abbreviated after (BRIEF mode; Inform Recipe Book §3.1), as MUDs' brief/verbose
# modes do; Hidden Door's reviewers (Bicking) found a model left to pace itself lingered
# over a trivial toll. FActScore (Min et al. 2023) measured precision falling in the later
# part of long generations, so length is spent only where the beat holds the facts for it
# (the set-dressing sheet grows with the weight; `set_dressing.LINES`).
FULL_WANT = 700
# What a full beat may run to out of a fight, beside `BEAT_BUDGET`: the full act slot
# and the reply or aside after it.
BEAT_BUDGET_FULL = 1350
_REST_OPS = frozenset({"rest", "advance_time", "eat", "drink"})
_CRAFT_OPS = frozenset({"craft", "make", "harvest", "forage", "prospect", "gather", "work",
                        "mend", "repair", "hunt", "live_off_land", "track"})
_TALK_OPS = frozenset({"say", "talk", "greet", "leave_talk"})
# The engine's records of something found or a matter moved: a room's traces, a hidden
# thing located, a quest begun or stepped.
_FOUND_KINDS = frozenset({"room_facts", "knows_where", "quest", "quest_step"})


def _effects(outcomes):
    return [e for o in outcomes or [] for e in (getattr(o, "effects", None) or [])
            if isinstance(e, dict)]


def first_visit(outcomes) -> bool:
    """Whether this turn's walk stood the party somewhere it had never been: the travel
    op's own `first` on its biome effect (`Engine._op_travel`'s `new_here`)."""
    return any(e.get("kind") == "biome" and e.get("first") and e.get("place")
               and e.get("place") != e.get("was_place") for e in _effects(outcomes))


def fight_ended(engine, outcomes) -> bool:
    """A fight that was on this turn and is over now: blows struck or the encounter's own
    end recorded, and no encounter standing."""
    if getattr(engine.scene, "in_encounter", False):
        return False
    return any(getattr(o, "blows", None) for o in outcomes or []) or any(
        e.get("kind") == "encounter" and e.get("ended") or e.get("fight_ended")
        for e in _effects(outcomes))


def beat_weight(engine, outcomes, slots: list[dict]) -> str:
    """"full", "usual" or "brief", from engine facts only (the section note)."""
    acts = [o for o in outcomes or [] if getattr(o, "tell", "")]
    if not acts or all(getattr(o, "status", "") == "refused" for o in acts):
        return "brief"
    if first_visit(outcomes) or fight_ended(engine, outcomes) \
            or any(s.get("meets") for s in slots) \
            or any(e.get("kind") in _FOUND_KINDS for e in _effects(outcomes)):
        return "full"
    return "usual"


def beat_kind(engine, outcomes, slots: list[dict]) -> str:
    """Which of the library's kinds (`passages.KINDS`) this beat is, by its ops and
    effects: the demonstration shown is one of these."""
    ops = {getattr(o, "op", "") for o in outcomes or []
           if getattr(o, "status", "") != "refused"}
    if fight_ended(engine, outcomes):
        return "fight"
    if any(e.get("kind") in _FOUND_KINDS for e in _effects(outcomes)):
        return "discovery"
    if came_somewhere(outcomes):
        return "arrival"
    if ops & _REST_OPS:
        return "rest"
    if ops & _CRAFT_OPS:
        return "craft"
    if ops & _TALK_OPS or any(s["key"] == "reply" for s in slots):
        return "conversation"
    return "act"


# --- the way travelled (2026-11-21) ----------------------------------------------------
#
# The owner: "take a look at the narration that comes out after travelling I think we can
# afford to increase the amount of fluff". Measured on 0.4.8 (docs/research/2026-11-21-
# travel-prose.md): a region-map hex move was two sentences from the consequence call,
# which saw the tells and nothing of the land, and seven days at sea were one sentence.
# Sparse input invites invention (Kasner & Dušek, ACL 2024: unverifiable additions far
# outnumber wrong ones on thin inputs), so the room is bought with held facts: the ground
# crossed in the world's own words, the land's name, the hour the walk ends, who walks
# with the party, and what the body carries. The Alexandrian's layers for a vector of
# travel ("Hexcrawl Addendum: Describing Travel"): terrain, distance and time first, then
# texture, then a companion's part, then where you are.
#
# Consecutive moves read as one skeleton on 0.4.4 ("silent monuments" twice in three
# turns). Instructions do not fix that (CLAUDE.md), so the material itself turns over:
# the ground line always, and the rest least recently used, as `see_lines` does; and the
# demonstration turns over between two shapes. What still repeats is caught in code
# (`travel_repeats`) and the slot asked once more with it named.
TRAVEL_OPS = frozenset({"hex_move", "journey"})
# What a travel act may grow to, and how much it grows a line; a road of days a little
# more than a hex walked in a day (A7: length follows the facts given).
TRAVEL_CEILING = 620
WAY_EACH = 70

_WAY_DEMOS = (
    ("HOW A WALK IS WRITTEN FROM THE WAY (an example from another land; nothing in it is "
     "here):\n"
     "FACTS: Six hours on foot north through the moorland, to the moor 18 miles north of "
     "Hollin. You set out in the morning and stop in the afternoon. Looking over the land: "
     "a cairn shows to the west.\n"
     "THE WAY: the ground crossed: moorland, in the land's own words: peat hags and "
     "cotton-grass; the land: Vessary; with you: Odo; the hour you stop: afternoon.\n"
     "PROSE: Six hours north, the moorland of Vessary goes soft underfoot, all peat hags "
     "and pale cotton-grass, and Odo picks the drier tussocks a step ahead of you. By the "
     "afternoon you stand on the moor eighteen miles north of Hollin, and off to the west "
     "a cairn breaks the line of the land."),
    ("HOW A WALK IS WRITTEN FROM THE WAY (an example from another land; nothing in it is "
     "here):\n"
     "FACTS: Five hours on foot south-west through the grassland, to the grassland 30 miles "
     "south-west of Merrow. You set out at midday and stop in the evening. Looking over the "
     "land, nothing stands out.\n"
     "THE WAY: the ground crossed: grassland, in the land's own words: wind-combed steppe; "
     "the hour you stop: evening; the body: parched, a day without water.\n"
     "PROSE: Evening finds you thirty miles south-west of Merrow, five hours of wind-combed "
     "steppe behind you since midday. Your mouth is dry from a day without water, and for "
     "all your looking, nothing stands out in the grass."),
)
_WAY_DEMO_ROAD = (
    "HOW A ROAD IS WRITTEN FROM THE WAY (an example from another land; nothing in it is "
    "here):\n"
    "FACTS: Four days on the road, and Carrow is ahead of you.\n"
    "THE WAY: the ground crossed: farmland, then hills, in the land's own words: terraced "
    "barley; chalk downs; the hour you stop: evening; the body: fatigued, heavy-limbed and "
    "slow.\n"
    "PROSE: For four days the road runs through terraced barley and then climbs onto the "
    "chalk downs, and every mile of it settles into your legs until they drag. In the "
    "evening of the fourth day Carrow is ahead of you.")
_WAY_DEMO_SEA = (
    "HOW A VOYAGE IS WRITTEN FROM THE WAY (an example from another sea; nothing in it is "
    "here):\n"
    "FACTS: The Gannet casts off and makes way: five quiet days at sea, and Tollmouth is "
    "two days on.\n"
    "THE WAY: aboard: the Gannet; the hour: dawn; with you: Odo.\n"
    "PROSE: The Gannet casts off at dawn and stands out to sea, and Odo watches the quay "
    "go small behind her. Five quiet days follow, each much like the last, and Tollmouth "
    "is still two days on.")
# Only each demonstration's own words (`demo_leak`), never an ordinary one.
_DEMO_WORDS_WAY = ("Hollin", "Vessary", "Odo", "cotton-grass", "peat", "cairn", "Merrow",
                   "wind-combed", "Carrow", "barley", "chalk", "Gannet", "Tollmouth")

# Stock phrases of the travel beat, measured on the owner's 0.4.4 game and the 0.4.8
# baseline: "silent monuments" twice in three moves, "stands sentinel" on a shabti the
# tell only said was near the way. A closed list of our own output's tics, read in code
# as `copied_from` reads shared runs; never a reading of the player's words.
TRAVEL_TICS = ("silent monument", "stand sentinel", "stands sentinel", "standing sentinel",
               "testament to", "forgotten history", "forgotten past", "looms before you",
               "stretches out before you", "stretching out before you",
               "secrets of the land", "the journey ahead", "whispers of")


def _travel_act(outcomes) -> object | None:
    """The outcome that moved the party across country this turn, or None."""
    return next((o for o in outcomes or [] if getattr(o, "op", "") in TRAVEL_OPS
                 and getattr(o, "status", "") != "refused"), None)


def _world_words(world, settlements, grounds) -> list[str]:
    """The world's own phrases for the ground crossed, from the land facts of the
    settlements either end (`geography.land_around`): each comma part that names one of
    `grounds`, so the forest is "old-growth deciduous forest" and never a phrase about the
    river towns. The app's biome gloss only when the world wrote nothing."""
    from rules import biomes, geography

    out: list[str] = []
    for sid in settlements:
        if not sid or world is None or world.get(sid) is None:
            continue
        try:
            land = geography.land_around(world, sid)
        except Exception:  # noqa: BLE001 — no land facts, no world words
            continue
        for _who, words in land.words:
            for part in str(words).replace(";", ",").split(","):
                part = " ".join(part.split()).strip(" .")
                if part and part.lower() not in (p.lower() for p in out) \
                        and set(geography.ground_in(part)) & set(grounds):
                    out.append(part)
    if not out:
        out = [biomes.describe(g).split(",")[0].lower() for g in grounds if g]
    return out


def _land_name(world, settlements) -> str:
    """The wider land's own name, as THE LAND AROUND names it (`Land.words`' whose)."""
    from rules import geography

    for sid in settlements:
        if not sid or world is None or world.get(sid) is None:
            continue
        try:
            land = geography.land_around(world, sid)
        except Exception:  # noqa: BLE001
            continue
        own = str(getattr(world.get(sid), "name", "") or "")
        for who, _words in land.words:
            if who and who != own:
                return str(who)
    return ""


def way_lines(outcomes, engine, said=None) -> list[str]:
    """THE WAY: engine-held facts about the country crossed this turn, for the travel
    act's slot. Read off the outcome's effects and the world, never the tell's words.
    The ground line first, always (the foundation of a vector of travel); then up to
    two more of the rest (three on a road of days), least recently used, so two moves in
    a row are shown different material; companions whenever any walk with the party."""
    from rules import residency, survival

    act = _travel_act(outcomes)
    if act is None:
        return []
    scene, world = engine.scene, getattr(engine, "world", None)
    fx = [e for e in (getattr(act, "effects", None) or []) if isinstance(e, dict)]
    grounds: list[str] = []
    ends: list[str] = [str(getattr(scene, "location_id", "") or "")]
    days = False
    sea = False
    for e in fx:
        if e.get("kind") == "hex" and e.get("ground") and e["ground"] not in grounds:
            grounds.append(str(e["ground"]))
        if e.get("kind") == "journey":
            from rules import journey as journey_mod

            start = str(e.get("from_id") or "")
            ends.insert(0, start)
            leg = next((g for g in journey_mod.legs_from(world, start)
                        if g.to_id == e.get("to")), None) if world is not None else None
            if leg is not None:
                sea = leg.by_sea or leg.by == "sea"
                if not sea:
                    grounds += [g for g in leg.crosses if g not in grounds]
            days = int(e.get("hours") or 0) > journey_mod.HOURS_PER_DAY
    lines: list[str] = []
    if grounds:
        phrases = _world_words(world, ends, grounds)
        if len(phrases) > 2:
            start = narration_mod.least_recently_used(said, "planned.way.words", len(phrases))
            phrases = [phrases[(start + k) % len(phrases)] for k in range(2)]
        lines.append(f"the ground crossed: {', then '.join(grounds)}"
                     + (f", in the land's own words: {'; '.join(phrases)}" if phrases else ""))
    rest: list[str] = []
    land = _land_name(world, ends)
    if land and not sea:
        rest.append(f"the land: {land}")
    rest.append(f"the hour you stop: {residency.day_part(scene.clock_minutes)}")
    if sea:
        here = engine.here() if hasattr(engine, "here") else None
        if here is not None and getattr(here, "name", ""):
            rest.append(f"aboard: {here.name}")
    keep = 3 if days else 2
    if len(rest) > keep:
        start = narration_mod.least_recently_used(said, "planned.way", len(rest))
        rest = [rest[(start + k) % len(rest)] for k in range(keep)]
    lines += rest
    # The toll is what the checks of the way meant (the owner, 2026-11-21: the checks go
    # to the GM's record, the story says what they represent), so it is never turned
    # over: a body fatigued by the walk is said on the beat it happened. A forced march's
    # hourly checks reach the slot as the engine's own one-sentence tell
    # (`rules.march_said`), never read here off its effects (law three).
    pc = scene.pc() if hasattr(scene, "pc") else None
    body = [s.words for s in survival.strains(pc)] if pc is not None else []
    if body:
        lines.append(f"the body: {'; '.join(body)}")
    from .confide import party

    with_you = [scene.actors[r].name for r in party(scene) if r in scene.actors
                and not scene.actors[r].is_pc]
    if with_you:
        lines.append(f"with you: {', '.join(with_you)}")
    return lines


def way_slot(slots: list[dict], outcomes, engine) -> bool:
    """THE WAY and a travel demonstration on the travel act's slot, in place of WHAT IS
    HERE TO SEE (whose `close by` is the nearest town's, which a hex 48 miles out is not
    near). The slot grows by `WAY_EACH` a line, to `TRAVEL_CEILING`. True when placed."""
    act = _travel_act(outcomes)
    if act is None:
        return False
    slot = next((s for s in slots if s["key"].startswith("fact")
                 and getattr(act, "tell", "") in (s.get("tells") or [])), None) \
        or next((s for s in slots if s["key"].startswith("fact")), None)
    said = getattr(engine.scene, "said", None)
    lines = way_lines(outcomes, engine, said)
    if slot is None or not lines:
        return False
    if getattr(act, "op", "") != "journey":
        demo = _WAY_DEMOS[narration_mod.least_recently_used(said, "planned.way.demo",
                                                             len(_WAY_DEMOS))]
    elif any(x.startswith("aboard:") for x in lines):
        demo = _WAY_DEMO_SEA
    else:
        demo = _WAY_DEMO_ROAD
    slot["see"] = ("THE WAY (engine facts about the country crossed; work two or three of "
                   "them into the act, in your own words, only as they are; nothing beyond "
                   "them, and no person, building or creature they do not name):\n"
                   + "\n".join(f"- {x}" for x in lines) + "\n\n" + demo)
    slot["demo_words"] = _DEMO_WORDS_WAY
    slot["way"] = True
    slot["want"] = min(TRAVEL_CEILING, max(slot["want"], FACT_WANT) + WAY_EACH * len(lines))
    return True


def travel_repeats(text: str, last_beat: str) -> list[str]:
    """What a travel act repeats, in code: a stock phrase of `TRAVEL_TICS`, a four-word
    phrase the last beat already used (`narration._phrase_grams`: names and function-word
    runs excluded), or the last beat's opening three words. Measured on the 0.4.8
    baseline's consecutive hex moves (docs/research/2026-11-21-travel-prose.md)."""
    low = " ".join(str(text or "").lower().split())
    found = [t for t in TRAVEL_TICS if t in low]
    if last_beat:
        shared = narration_mod._phrase_grams(text, 4) & narration_mod._phrase_grams(
            last_beat, 4)
        found += sorted(" ".join(g) for g in shared)

        def opening(t: str) -> tuple:
            return tuple(re.findall(r"[a-z']+", str(t or "").lower())[:3])

        if opening(text) and opening(text) == opening(last_beat):
            found.append(" ".join(opening(text)) + " (the last beat's opening)")
    return found


def blow_facts(outcomes, engine, said=None) -> list[str]:
    """Each blow an act struck or missed, as facts the engine holds — never a number.

    Read off `Outcome.blows`, the tell's structured twin the engine writes as each swing
    falls: a hit's weapon and its wound, its severity against the one struck, a confirmed
    critical, how they are left; a miss's kind. The bands are the engine's; this only
    words them, three ways each, least recently used.

    Each line opens on who swung at whom, by name ("the hired sword at Toll-Keeper", "you
    at the cutpurse", "Jarek at you"): Diku's three audiences, where every combat message
    names its attacker and its victim and the reader's own part in it decides "you"
    (tbaMUD fight.c, `dam_message`: TO_CHAR, TO_VICT, TO_NOTVICT). Until 2026-10-27 a miss
    named nobody at all — "MISS — weapon: halberd; it is evaded" — and the NPC-turn
    narrator, whose one demonstration had the creature swinging at "you", filled the hole
    with the player: an ally's swing at the toll-keeper told as "you pivot away from the
    arc of the swing" on 4 of 5 allied misses in the 0.2.22 road fight. Every hit named
    the one struck ("Toll-Keeper after it: …") and none was turned round."""
    out: list[str] = []
    scene = engine.scene

    def called(ref) -> str:
        who = scene.actors.get(ref) if ref else None
        if who is None:
            return ""
        return "you" if who.is_pc else narration_mod.definite(str(who.name))

    from rules.engine import spoken_weapon

    def weapon(b) -> str:
        # Said as a sentence says it ("masterwork", never the block's "mwk"), and a made
        # weapon kept in the hand said to be so: "weapon: dagger" alone came back "the
        # captain's dagger flies through the air" for a stab (playtest 2026-11-15 #95).
        name = spoken_weapon(b.get("weapon"))
        return f"{name}, in hand" if name and b.get("in_hand") else name

    for o in outcomes or []:
        attacker = called(getattr(o, "actor", "") or "")
        for b in getattr(o, "blows", None) or []:
            target = called(b.get("ref"))
            # "the hired sword at Toll-Keeper — " when both are known; an outcome from
            # before the actor was stamped, or a blow from before misses carried their
            # target, keeps the old shape rather than guessing.
            head = (f"{attacker} at {target} — " if attacker and target and attacker != target
                    else "")
            if b.get("result") == "hit":
                name = target or "you"
                severity = str(b.get("severity") or "solid")
                bits = [f"weapon: {weapon(b) or 'a blow'}"
                        + (f" ({b['type']})" if b.get("type") else ""),
                        _pick(said, f"blow:{severity}",
                              _SEVERITY.get(severity, _SEVERITY["solid"]))]
                if b.get("nonlethal"):
                    bits.append(_pick(said, "blow:nonlethal", _NONLETHAL))
                if b.get("critical"):
                    bits.append("a critical: it finds the gap exactly")
                left = str(b.get("left") or "hurt")
                bits.append(f"{name} after it: "
                            + _pick(said, f"blow:left:{left}", _LEFT.get(left, _LEFT["hurt"])))
                # What rode the hit (`Engine._rider_then`: a trip, a grab), as the blow's
                # own fact: "then the wolf's trip takes: you are knocked prone". Left out,
                # the trip was never told (2 of 7 runs of the 2026-11-05 rerun).
                for then in b.get("then") or ():
                    said_then = _said_as_read(str(then), scene)
                    if said_then.startswith(("The ", "A ", "An ")):
                        said_then = said_then[:1].lower() + said_then[1:]
                    bits.append("then " + said_then)
                out.append("HIT — " + head + "; ".join(bits))
            elif b.get("result") == "miss":
                how = str(b.get("how") or "plain")
                # The weapon on a miss too: told only "it misses", the consequence call
                # took the wind-up's invented crossbow and wrote "the heavy bolt whistles
                # past" for a swung sap (the 2026-10-16 planned fight bench).
                out.append("MISS — " + head
                           + (f"weapon: {weapon(b)}; " if b.get("weapon") else "")
                           + _pick(said, f"blow:miss:{how}", _MISS.get(how, _MISS["plain"])))
    return out


def _said_as_read(text: str, scene) -> str:
    """An engine sentence as a tell leaves the engine: every person's label with its
    article (`names.with_articles`, as `Engine._articled` does) and the player as "you"
    (`narration.pc_to_second_person`)."""
    from rules import names as names_mod

    people = getattr(scene, "people", None) or getattr(scene, "actors", {}) or {}
    text = names_mod.with_articles(text, [a.name for a in people.values()
                                          if not a.is_pc and a.name])
    pc = scene.pc() if hasattr(scene, "pc") else None
    if pc is not None and getattr(pc, "name", ""):
        text = narration_mod.pc_to_second_person(text, pc.name)[0]
    return text


def blows_aimed(outcomes) -> list[tuple[str, str]] | None:
    """(attacker ref, target ref) for every blow resolved this turn, in order and once
    each — read off the outcome's stamped `actor` and each blow's `ref` (the engine's own
    record of the one swung at, hit or miss), never off the tell's English. A creature's
    turn can hold other people's blows too: the toll-keeper's walk in drew two attacks of
    opportunity from the caravan's hands, and that beat told one of them at "you".

    None when some resolved blow cannot say who swung or at whom (a recording from before
    misses carried their target): then nobody may judge the beat by it. [] when the turn
    struck no blow at all."""
    out: list[tuple[str, str]] = []
    for o in outcomes or []:
        d = o if isinstance(o, dict) else None
        op = d.get("op") if d is not None else getattr(o, "op", "")
        status = d.get("status") if d is not None else getattr(o, "status", "")
        actor = str((d.get("actor") if d is not None else getattr(o, "actor", "")) or "")
        blows = (d.get("blows") if d is not None else getattr(o, "blows", None)) or []
        if op != "attack" or status == "refused" or not blows:
            continue
        for b in blows:
            if not isinstance(b, dict) or not b.get("ref") or not actor:
                return None
            out.append((actor, str(b["ref"])))
    return list(dict.fromkeys(out))


def aimed_line(engine, outcomes) -> str:
    """Whom this turn's blows were aimed at, by name, as one fact for the NPC-turn call —
    and, when none was aimed at the player, that the player was not struck at. "" when the
    turn struck no blow or the engine cannot say.

    The call's opening said only "the player's character is 'you'", and its one
    demonstration had the creature swinging at "you"; on an ally's turn nothing said the
    blow went anywhere else."""
    pairs = blows_aimed(outcomes)
    if not pairs:
        return ""
    scene = engine.scene

    def called(ref: str) -> str:
        who = scene.actors.get(ref)
        if who is None:
            return ""
        return "you" if who.is_pc else narration_mod.definite(str(who.name))

    said = [f"{called(a)} at {called(t)}" for a, t in pairs if called(a) and called(t)]
    if not said:
        return ""
    line = "Whom each blow was aimed at: " + "; ".join(dict.fromkeys(said)) + "."
    pc = scene.pc()
    if pc is not None and not any(t == pc.ref for _a, t in pairs):
        # Said plainly and without the moves it rules out: a phrase put in front of the
        # model, even as a thing not to write, is a phrase it has been shown (CLAUDE.md).
        line += " No blow this turn was aimed at you (the player)."
    return line


def unseen_line(engine, acting: str) -> str:
    """On a creature's turn, that it cannot see the player — said plainly, as one fact for
    the NPC-turn call, when the player is hidden from it and it has not pinpointed them
    (rules/awareness.py). "" otherwise. `acting` is the creature's ref or its name.

    Measured 2026-10-30 (scratchpad invis/live_npc.out): told only "Conditions: invisible"
    in the brief, three gemma turns in a row wound up "aimed at your head" and "to crack
    the intruder's skull"; the read-back's `unseen` question checks what this says."""
    from rules import awareness

    scene = engine.scene
    pc = scene.pc()
    if pc is None or not pc.has_state(awareness.HIDDEN) or not acting:
        return ""
    who = scene.actors.get(acting) or next(
        (a for a in scene.actors.values()
         if not a.is_pc and str(a.name).lower() == str(acting).lower()), None)
    if who is None or who.is_pc or awareness.sees(scene, who, pc) \
            or awareness.knows_where(scene, who, pc):
        return ""
    name = narration_mod.definite(str(who.name))
    return (f"{name[:1].upper() + name[1:]} cannot see you (the player) and does not know "
            f"where you are: nothing it does this turn looks at you or is aimed at you.")


# Where a blow's telling begins, one a blow, least recently used. Measured on the 2026-10-16
# fight rerun: with the wind-up gone, 17 of 21 creature beats opened "The figure behind the
# bar lunges forward, swinging a heavy sap" — the ask ("how it is struck, how it lands, how
# the one struck is left") was walked in its own order every time, so every passage had the
# same first clause. The ask's opening is varied instead of asking the model to vary it.
#
# The creature's call only. It was asked of the player's act slot too, and on the live check
# the same day "The rapier lunges forward, delivering a brutal piercing blow that strikes
# deep into the cutpurse" was cut whole by the dead-men-walking backstop: a blow that drops
# its target names someone down, and that cut spares a sentence the player leads ("You…",
# `narration._PLAYER_ACTS`), not one the weapon leads. The player's blows never had the
# refrain — they open on "you" because the player is the one acting.
_OPENING =("the weapon already moving", "the one it is aimed at",
            "the sound it makes", "the instant it ends", "the attacker's footing")


def blow_opening(said=None) -> str:
    """The line that tells a blow passage where to begin (see `_OPENING`).

    It says to name the attacker in the passage. The first wording ("…, not on the
    attacker's name") was read on the live check as leave the name out: the beat never
    named the master of the market on his own turn, and the wrong-actor backstop rewrote
    it."""
    return (f"Begin on {_pick(said, 'blow:opening', _OPENING)}; name the attacker in the "
            "passage, only not as its first words.")


# --- the plan --------------------------------------------------------------------------

def addressee(engine, outcomes) -> str:
    """Who answers the player this beat, decided in code (rough edge 2): the person the
    player's own `say` was put to — the engine wrote it into the effect — or else the one
    person they are in conversation with. "" when nobody was spoken to."""
    pc = engine.scene.pc()
    mine = {"", "pc", getattr(pc, "ref", "pc")}
    for o in outcomes or []:
        for e in getattr(o, "effects", None) or []:
            if e.get("kind") == "said" and str(e.get("who") or "") in mine \
                    and e.get("to") in engine.scene.actors:
                return str(e["to"])
    talking = [a for a in engine.talking_to() if not a.is_pc]
    return talking[0].ref if len(talking) == 1 else ""


def _master_will_not_answer(engine, ref: str, player_input: str) -> bool:
    """Whether `ref` is the market's master and would not hear the player this beat — the
    same test the brief (`gm/brief/market_master.py`) and the check use."""
    from rules import audience, keepers, places

    scene = engine.scene
    master = keepers.master_here(scene)
    if master is None or master.ref != ref:
        return False
    if not places.has_a_master(places.scale_of(str(getattr(scene, "location_id", "") or ""))):
        return False
    from . import interpret

    reading = interpret.reading_of(player_input) if player_input else None
    if isinstance(reading, dict) and reading.get("error"):
        reading = None
    if audience.addressed(scene, master, player_input, reading):
        return False
    pc = scene.pc()
    return not (pc is not None and audience.grounds(scene, master, pc, player_input,
                                                     reading))


def _means_to_go(reading) -> bool:
    """Whether the interpreter's reading of the player's line commits them to going
    somewhere: the model's reading, held to its closed acts. Going, journeying, leaving,
    calling on — not seeking or following, which a beat shows the player doing where
    they stand ("you scan the stalls for bread")."""
    from . import interpret

    if not isinstance(reading, dict) or reading.get("error"):
        return False
    goes = narration_mod._MOVE_ACTS - {"follow"}
    return any(isinstance(a, dict) and a.get("act") in goes and interpret.acting(a)
               for a in reading.get("actions") or ())


def _one_line(text: str, cap: int = 300) -> str:
    return " ".join(str(text or "").split())[:cap]


def _holds_a_job(engine, ref: str) -> bool:
    """Whether the engine holds work from this person for the player: a live quest card
    whose giver they are, known to the player in any way. The reply of anybody who holds
    none is read back for work made up on the spot (`_no_job_made_up`)."""
    from rules import cards as cards_mod

    return any(c.live and c.giver == ref and cards_mod.standing(c) != cards_mod.UNHEARD
               for c in cards_mod.tasks(engine.scene))


def _jobs_held(engine, ref: str) -> str:
    """The work this person holds for the player as the engine keeps it (rules/jobs.py) —
    the road, the hour, the people and the pay — or "". The reply slot's facts about work
    come from here and nowhere else (the owner's answer 3, 2026-10-27)."""
    from rules import jobs as jobs_mod

    return jobs_mod.slot_facts(engine, ref)


# --- what a person knows: the engine's facts their answer is drawn from ---------------------
#
# Playtest 2026-11-16 #54, #58, #66, #96: the reply slot was told to answer "only from what
# THE SCENE says they know", and THE SCENE gave a person one sentence of their notes and a
# bare list of place names. The dungeon's smuggler, whose notes hold the dungeon's story, said
# "I don't know what's in the deep rooms" and "The cargo's gone" beside "hiding up with the
# cargo"; a lifelong resident of a city with a cathedral said "I do not know of any healers or
# temples"; a deckhand of a ship with an empty hold said "We were hauling trade goods for the
# guild". Nothing told any of them what they knew.
#
# How the traditions hold it. TADS 3 gives every actor its own topic database and a `known`
# flag per topic, with a DefaultAskTopic as the catch-all for what that actor has no answer to
# (TADS 3 Library Manual: Topic, ActorTopicDatabase, DefaultAskTopic) — ignorance is what is
# left over, never the first answer. Morrowind filters its shared topics by the speaker's cell
# and settlement, so anyone in a town answers "specific place" and directions about that
# town's own places (UESP, Morrowind Mod: Dialogue Window — the Cell condition). What was
# abandoned is the other half: Ultima IV's typed keywords became the guess-the-word problem
# and Ultima IX dropped them for full lines, and Morrowind's shared generic answers, the same
# canned line from every mouth, are what Oblivion and Skyrim were faulted for and pared
# back (forum and press criticism; no developer statement found). So the facts are the
# engine's, per person, and the words stay the speaker's own model-written line.
#
# shortcut: everyone standing in a settlement knows its places, residents and strangers alike;
# a per-person "is this a local" test is the upgrade when the engine marks strangers.

# Each kind said in the plain words a question uses: told "(faith and the dead)", the read
# back passed "I do not know of any healers or temples" beside the cathedral 3 of 3; told
# "(temples, shrines and the places of the dead)", it caught it (2026-11-17, gemma-4-12B).
_CATEGORY_WORDS = {"faith": "temples, shrines and the places of the dead",
                   "trade": "shops, markets and workshops",
                   "civic": "the watch, the law and the halls",
                   "leisure": "inns, taverns and places to rest or be entertained",
                   "utility": "wells, stores and what the place needs to run",
                   "transport": "docks, stables and the ways out",
                   "hidden": "back ways where nobody is watching", "": "streets and squares"}
# The words of those labels that name one kind of place, which a label only says where the
# settlement has one. jack T276 (owner's save 2026-11-17): Featherperch has no docks, and
# its stables were labelled "(docks, stables and the ways out)", so asked the way to the
# docks the page gave one. A kind named and absent is said absent instead.
_KIND_WORDS = {"docks": "the docks", "stables": "the stables", "workshops": "the workshops",
               "markets": "the market", "inns": "the inn", "taverns": "the tavern",
               "wells": "the well"}


# Said absent outright: a kind somebody asks the way to. Not a market, an inn or a tavern,
# whose lack a town makes up some other way (a merchants' row, the other house of beds).
_SAID_ABSENT = ("docks", "stables", "wells", "workshops")


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _category_label(cat: str, present: set[str]) -> str:
    """`_CATEGORY_WORDS[cat]` with every kind word the settlement lacks taken out."""
    words = _CATEGORY_WORDS.get(cat, cat)
    items = re.split(r", | and ", words)
    kept = [w for w in items if w not in _KIND_WORDS or _KIND_WORDS[w] in present]
    return _and(kept) if kept and kept != items else words


def _kinds_absent(present: set[str], settlement: str) -> str:
    """The one fact that the settlement lacks the kinds somebody asks the way to, or ""."""
    gone = [w for w in _SAID_ABSENT if _KIND_WORDS[w] not in present]
    if not gone:
        return ""
    said = gone[0] if len(gone) == 1 else ", ".join(gone[:-1]) + f" or {gone[-1]}"
    # Bare: live, a tail ("there are none here to send anyone to") came back in the
    # answer nearly word for word.
    return f"{settlement} has no {said}."


def _places_known(engine, name: str) -> list[str]:
    """`name` knows the settlement they stand in: its places by kind, each with the way to it
    from here (`places.route`), one fact a kind. [] off a settlement's streets' set."""
    from rules import places as places_mod

    scene = engine.scene
    try:
        known = tuple(engine.places())
    except Exception:  # noqa: BLE001 — no places to hand, nothing to say of them
        return []
    town = [p for p in known if not p.described_only
            and places_mod.terrain_of(p.id) == places_mod.URBAN
            and places_mod.setting_of(p.id) == "in" and places_mod.storey_of(p.id) == 0]
    if len(town) < 2:
        return []
    by_id = {p.id: p for p in known}
    here = str(getattr(scene, "at", "") or "")
    world = getattr(engine, "world", None)
    loc = world.get(scene.location_id) if world is not None else None
    settlement = str(getattr(loc, "name", "") or "the settlement")
    groups: dict[str, list[str]] = {}
    present = {" ".join(str(p.kind or p.name).split()).lower() for p in town}
    for p in town:
        if p.id == here:
            continue
        kind = p.kind or p.name
        cat = places_mod.category_of(kind)
        said = p.name + (f" ({kind})" if p.kind and p.kind.lower() != p.name.lower() else "")
        hops = places_mod.route(known, here, p.id) if here in by_id else ()
        between = [by_id[h].name for h in hops[:-1] if h in by_id]
        if between:
            said += f", the way by {', '.join(between)}"
        elif hops:
            said += ", next door"
        groups.setdefault(cat, []).append(said)
    absent = _kinds_absent(present, settlement)
    return [f"{name} knows these places of {settlement} ({_category_label(cat, present)}): "
            + "; ".join(items) + "." for cat, items in groups.items()]         + ([f"{name} knows {absent}"] if absent else [])


def _ship_known(engine, ref: str, name: str) -> list[str]:
    """`name` works the ship the party is aboard: what her hold carries, from the party's
    cargo records (`trade.shipping_in`) — or that it carries nothing, there being no other
    record of cargo in the engine — and who holds her. [] for anyone not of her crew."""
    from rules import ships as ships_mod
    from rules import trade as trade_mod

    scene = engine.scene
    ship = ships_mod.aboard(scene)
    if ship is None or ref not in {a.ref for a in ships_mod.crew_of(scene, ship)}:
        return []
    lots = trade_mod.shipping_in(scene, ship.id)
    out = [f"{name} knows {ship.name}'s hold: "
           + (f"she carries {', '.join(trade_mod.said(x) for x in lots)}." if lots else
              "she carries no cargo at all; her hold is empty, and she was carrying none.")]
    holder = scene.actors.get(ship.held_by) if ship.held_by else None
    if holder is not None:
        out.append(f"{name} knows {ship.name} is held now by "
                   f"{'the player' if holder.is_pc else holder.name}, who took her.")
    return out


def known_to(engine, ref: str) -> list[str]:
    """What this person knows, as the engine holds it: their own notes (a dungeon's ally
    holds its story there, `dungeons.meet_ally`), the ship they work, and the settlement's
    places. Their answer draws on these and is read back against them (`_knowledge_kept`)."""
    a = engine.scene.actors.get(ref)
    if a is None or a.is_pc:
        return []
    name = narration_mod.definite(a.name) if a.name else "they"
    out = []
    notes = " ".join(str(getattr(a, "notes", "") or "").split())
    # Not the stat block's own line ("CR 1/2 humanoid", "Warrior 1 in a chain shirt"): that
    # is the GM's card for the creature, not anything the person knows.
    from rules import bestiary

    tpl = str(getattr(a, "from_template", "") or "")
    block = (bestiary.lookup(tpl) if tpl else None) or {}
    if notes and notes != " ".join(str(block.get("notes") or "").split()):
        out.append(f"About {name}, what they know of themselves and this place: {notes}")
    return (out + _ship_known(engine, ref, name) + _whereabouts_known(engine, a, name)
            + _places_known(engine, name)
            + _goods_known(engine, a, name) + _sword_known(engine, a, name)
            + _carried_known(a, name) + _promised_known(engine, a, name)
            + _standing_known(a, name))


def _promised_known(engine, a, name: str) -> list[str]:
    """A promise this person holds (rules/promises.py), so what they say of it later is
    read against it."""
    from rules import promises

    line = promises.known_line(engine, a, name)
    return [line] if line else []


def _standing_known(a, name: str) -> list[str]:
    """What standing with a keeper who hires by the week is: the work, and nothing else.
    Playtest 2026-11-27, her turn 69: "I want to register to be an adventurer" was answered
    "That requires a formal standing within the guild; I can process your papers if you
    have the necessary credentials" — no roll, papers or credentials exist anywhere in the
    engine, and the guild's real offer (a week of guard work, `jobs.HIRES`) came only when
    she asked what the credentials were. Said as a fact they know, so an invented register
    clashes with it and is asked again (`_knowledge_kept`)."""
    from rules import jobs

    works = jobs.hires_hands(a)
    if not works:
        return []
    return [f"{name} takes on hands by the week for {' and '.join(works[:2])} work, and "
            f"that work is how anyone joins or stands with them: they keep no roll, "
            f"register, papers, ranks or credentials, and anyone who asks to join or "
            f"register is offered the work."]


def _whereabouts_known(engine, a, name: str) -> list[str]:
    """Where the people the player's own quests are after are now, as this person may say
    it: the engine's whereabouts line (`Engine._whereabouts`) when what is asked is
    commonly known and they are not ill-disposed (`attitude.TELLS_WHEREABOUTS`), else that
    they do not know or will not say. Read back against the reply (`_knowledge_kept`), so
    a place the engine does not hold is refused with the fact named.

    Owner's list 2026-11-28 #9: asked for Cordran Ironvale, who was at the inn, the clerk
    said "He is often found near the market", Mokra "at the market or heading toward the
    docks", and nobody of six said the inn."""
    from rules import attitude as attitude_mod
    from rules import cards as cards_mod

    scene = engine.scene
    out: list[str] = []
    for ref in dict.fromkeys(r for _c, r in cards_mod.sought(scene)):
        body = scene.people.get(ref)
        if (body is None or ref == a.ref or ref in scene.actors
                or not hasattr(engine, "_whereabouts")):
            continue
        try:
            _place, line, dc = engine._whereabouts(engine._callee_of_body(body))
        except Exception:  # noqa: BLE001 — no line is no fact, never a failed beat
            logging.getLogger(__name__).exception("whereabouts of %s raised", ref)
            continue
        who = body.name
        if (attitude_mod.step_of(attitude_mod.of(a))
                < attitude_mod.step_of(attitude_mod.TELLS_WHEREABOUTS)):
            out.append(f"{name} will not tell the player where {who} is; asked, they say "
                       f"nothing of where {who} might be, and name no place for them.")
        elif dc > engine.ASK_AFTER_DC:
            out.append(f"{name} does not know where {who} is; asked, they say so, and name "
                       f"no place for them.")
        else:
            out.append(f"{name} knows where {who} is now: {line} Asked, they say that "
                       f"place, and no other place for {who}.")
    return out


def _carried_known(a, name: str) -> list[str]:
    """What this person has on them, the engine's record, so an offer names only real
    things: playtest 2026-11-20 #5, the carter offered "dried meat and some hard bread" from
    a pack that held nothing, and accepting it fed the player her own rations. A keeper's
    wares are on the counter (ON DISPLAY), so an empty pocket is not said of them; nor of a
    body whose pockets are still a kit's claim (`bestiary.collapse_kit`)."""
    from rules import goods, keepers

    held = {k: int(n or 0) for k, n in (getattr(a, "goods", None) or {}).items()
            if int(n or 0) > 0}
    if held:
        things = ", ".join(
            (f"{n} × " if n != 1 else "") + str(getattr(goods.good(k), "name", "") or k)
            for k, n in sorted(held.items()))
        return [f"{name} has on them, and can offer, hand over or sell only these: "
                f"{things}."]
    if keepers.keeps_a_counter(a) or getattr(a, "kit_pending", None):
        return []
    return [f"{name} has nothing on them to offer or hand over."]


def _sword_known(engine, a, name: str) -> list[str]:
    """A sword for hire knows their own rate: the engine's wage (`hirelings.day_cp`, the
    book's for their level, moved by their terms) and the week up front. Playtest
    2026-11-17b #20: asked his rate, the man in the corner said "My rate depends on the
    danger" and named none, while the engine held one. [] for anybody who does not hire
    out, or is already in the party's pay."""
    from rules import goods, hirelings

    scene = engine.scene
    if not hirelings.hires_out(scene, a) or hirelings.wage(a) is not None:
        return []
    coins = engine._coins_here()
    day = goods.purse_line(goods.coins_for(hirelings.day_cp(scene, a)), coins)
    week = goods.purse_line(goods.coins_for(hirelings.week_cp(scene, a)), coins)
    return [f"{name} hires out as a sword and asks {day} a day to come along and guard, "
            f"with a week ({week}) paid up front."]


def _goods_known(engine, a, name: str) -> list[str]:
    """A trader here (a counter's keeper, or the master of the market) knows what the
    party's goods fetch at this market: the engine's own book (`trade.book_cp`, before
    anybody's terms), for each lot the party can trade from here. Playtest 2026-11-17 #7:
    asked who buys silk by the bale and what it fetches, the master named the merchants'
    row and the docks and gave no price, while the trade code held one. [] for anyone
    else, or with no lot here."""
    from rules import goods, keepers
    from rules import trade as trade_mod

    scene = engine.scene
    world = getattr(engine, "world", None)
    master = keepers.master_here(scene)
    trader = keepers.counter_of(getattr(a, "world_entity_id", "") or "") or (
        master is not None and master.ref == a.ref)
    place = str(getattr(scene, "location_id", "") or "")
    if not trader or world is None or not place:
        return []
    coins = goods.coins_here(world, scene)
    out = []
    for lot in trade_mod.reachable(scene):
        key = lot.get("key")
        if key not in trade_mod.ROWS:
            continue
        units = min(int(lot.get("units", 0)), trade_mod.can_sell(scene, world, place, key))
        if units <= 0:
            out.append(f"{name} knows this market will take no more {lot['name']} today.")
            continue
        cp = trade_mod.book_cp(scene, world, place, key, units, buying=False)
        why = {"demand": ", wanted here", "supply": ", made here, so cheap"}.get(
            trade_mod.standing(world, place, key), "")
        out.append(f"{name} knows what the player's goods fetch at this market, before "
                   f"any haggling: {trade_mod.said(dict(lot, units=units))} for about "
                   f"{goods.purse_line(goods.coins_for(cp), coins)}{why}.")
    return out


# --- a town's trouble, shown (2026-11-21) -----------------------------------------------
#
# The owner: "please tell me what is happening that creates this tension instead of the
# general dilemma or the overarching problem." Measured on the owner's saves: 20 of 964 GM
# beats said a tension hung, lingered or was palpable in the air; the matter slot wrote 14
# of the planned ones and the "still" slot carried 10 more forward. The slot was handed
# World Bible's strain ("Ongoing friction over grazing land. Simmering, not yet at open
# conflict.") and asked for "something seen or heard here", with nothing seen or heard to
# give, so it gave the abstraction back (docs/research/2026-11-21-matter-shown.md).
#
# Dungeon World's move is "show signs of an approaching threat"; the Alexandrian's city
# is "stuff happening all the time and just out of sight", restocked as it is used up. So
# the slot shows ONE thing here — an object, a trace, a notice, a sound, or a person who
# is here at it — by demonstration (three synthetic examples, turned over), and code
# reads what came back: the mood stated (`told_not_shown`) or a showing repeated
# (`copied_from` against `Card.shown`) is asked once more with it named, then dropped.
#
# 2026-11-28, the playtest of 2026-11-27 and owner card 4: both of her water-rights beats
# came back as a notice about fines ("A crudely painted sign on a nearby crate warns…", "A
# notice pinned to a nearby pillar lists the strict quotas and fines…") — the slot offered
# "a notice" and showed objects by demonstration. The owner: "make something interesting
# happen that draws the player's attention … a verbal spat ends with one person walking
# away; the one who stays looks exasperated, worn out, and leans on a nearby crate". So the
# slot now asks for an INCIDENT: people of the place at it, what they do, how it ends or
# where it is left, and one telling detail of how somebody takes it, in two or three
# sentences; never anything written. The first demonstration is the owner's own shape, in
# no world's words. How far the trouble has got (`cards.stage_of`) sets how hot it runs.
# Anybody it shows is made real by the seen-people step, as any shown person is.
_SHOWN_DEMOS = (
    "TROUBLE: A quarrel over who may cut reeds on the common bank. HOW FAR: it is still "
    "words. WHERE: a lane by the water, at midday; a basket-weaver is here.\n"
    "PROSE: By the landing two reed-cutters are at it, the younger jabbing a finger at the "
    "bundles until he throws up his hands and stalks off up the lane. The older one watches "
    "him go, lets out a long breath and leans on a stack of crates, rubbing his eyes like a "
    "man who has had this argument every day for a month.",
    "TROUBLE: A guild quarrel over who works the dye vats first. HOW FAR: it is out in the "
    "open now. WHERE: inside a cookshop, in the evening; the cook is here.\n"
    "PROSE: Through the open back door two dyers with blue-stained arms are shouting over a "
    "vat, until one kicks the paddle into the dye and walks out. The cook does not look up "
    "from her pot; she only shakes her head and mutters that it will be the same tomorrow.",
    "TROUBLE: Ongoing friction over who may draw from the weir. HOW FAR: somebody has done "
    "something about it. WHERE: a lane by the mill, in the morning; nobody else here.\n"
    "PROSE: A miller's boy is fixing a new padlock to the sluice wheel while an old woman "
    "with two empty buckets stands over him, telling him exactly what she thinks of his "
    "master. He snaps the lock shut without a word, and after a moment she turns and trudges "
    "back the way she came, the buckets swinging.",
)
# Each demonstration's own words (`demo_leak`), never an ordinary one.
_DEMO_WORDS_SHOWN = ("reed", "basket-weaver", "dye", "vats", "paddle", "weir", "sluice",
                     "miller's boy")
# An incident is two or three sentences, not the one a fact gets.
INCIDENT_WANT = 300


def shown_slot(title: str, fact: str, shown=(), stage: str = "") -> dict:
    """The matter slot for a trouble of this place with nobody of its own (`cards.ambient`):
    an incident of it happening here, now, never the trouble as a mood or a notice.
    `shown` is what earlier beats showed of it (`Card.shown`); the demonstration turns over
    with it. `stage` is how far it has got, in words (`cards.stage_of`)."""
    shown = [_one_line(x, 200) for x in shown if str(x).strip()]
    about = title + (f" ({fact.rstrip('.')})" if fact else "")
    demo = _SHOWN_DEMOS[len(shown) % len(_SHOWN_DEMOS)]
    say = (f"A trouble of this place, not a task of the player's: {about}."
           + (f" How far it has got: {stage}." if stage else "")
           + " In two or three sentences, show something of it HAPPENING right where the "
             "player is now, that draws the eye: people of this place at it — somebody "
             "from PEOPLE HERE NOW, or one or two locals known by their look and their "
             "work, never by a name — what they do and say to each other, and how it ends "
             "or where it is left, with one telling detail of how one of them takes it. "
             "Vivid and concrete. Not a notice, a sign or anything written; not a mood. "
             "Nobody speaks to the player or asks anything of them. Nothing "
             "that settles it, and nothing the player does or wants."
           + (" Already shown here on earlier visits, so show a different thing: "
              + " | ".join(shown[-3:]) if shown else "")
           + "\n\nHOW A TROUBLE IS SHOWN (an example from another place; nothing in it is "
             "here):\n" + demo)
    return {"key": "matter", "want": INCIDENT_WANT, "not_own": title, "shows": True,
            "shown": shown, "demo_words": _DEMO_WORDS_SHOWN, "say": say}


# A trouble put on something written instead of shown happening: the closed list of our own
# output's words for it, read in code as `_MOOD_AFTER` is (both of her strain beats).
_WRITTEN = re.compile(r"\b(?:notices?|signs?|signboards?|placards?|posters?|"
                      r"proclamations?|edicts?)\b(?! of\b)", re.I)


def shown_on_a_notice(text: str) -> list[str]:
    """The sentences of a trouble's showing that put it on something written."""
    return [x for x in narration_mod._sentences(text or "") if _WRITTEN.search(x)]


# The trouble stated as a mood instead of shown: an abstract noun with the stock words
# that hang it in the air. A closed list of our own output's tics, read in code as
# `TRAVEL_TICS` is; never a reading of the player's words. Measured on the owner's saves:
# "The tension over the control of a trade toll lingers in the air like the heavy mist",
# "Local tension over a heretical splinter cult hangs heavy in the air", "the underlying
# tension over disputed grazing lands remains a simmering fact", "Signs of strained
# tensions over smuggling routes are visible". A reply is never read: a person saying
# tempers are short is talk, and talk is how a trouble is heard.
_MOOD = (r"(?:tensions?|frictions?|unrest|strife|unease|discord|animosity|hostility|"
         r"resentments?|rivalr(?:y|ies)|disputes?|conflicts?|quarrels?)")
_MOOD_AFTER = re.compile(
    r"\b" + _MOOD + r"\b[^.!?]{0,90}?\b(?:in the air|palpable|hang\w* (?:heavy|thick|in|"
    r"like|over (?:the|everything|it all|you|them))|linger\w*|simmer\w*|thicken\w*|"
    r"undercurrent|like a (?:heavy )?(?:mist|fog|shadow|cloud|pall)|can be felt|is felt|"
    r"you can feel|are visible|is visible|remains? (?:a|an|unresolved|unsettled))", re.I)
_MOOD_BEFORE = re.compile(
    r"\b(?:palpable|thick|heavy|simmering|lingering|underlying|mounting|growing|"
    r"strained|unspoken|quiet|silent|signs of)\s+(?:\w+\s+)?" + _MOOD + r"\b", re.I)


# What a dressed slot pads with when it runs out of facts (feat/rich-prose, 2026-11-28).
# Measured on the replay of the two 2026-11-27 games, 28 first-visit arrivals asked for a
# full passage: a weather word on 14 (2 before), a mood sentence on 11 (1 before) —
# "The midday sun beats down", "the weight of the village's social structure … is felt in
# the hushed, solemn atmosphere". Zhao et al. 2025 name it facts exhaustion: a model asked
# for more than its facts hold fills in. The engine holds no weather, so a weather word
# the slot's own facts do not hold is padding; so is an atmosphere told instead of shown
# (the owner's ruling of 2026-11-21, `told_not_shown`). Closed words, never a reading.
_WEATHER = re.compile(r"\b(sun|suns|sunlight|sunshine|sunlit|sunny|sunbeams?|clouds?|cloudy|"
                      r"overcast|rain|raining|drizzle|mist|misty|fog|foggy|breeze|"
                      r"snow|snowing|storm|stormy)\b", re.I)
_ATMOSPHERE = re.compile(r"\b(?:atmosphere|ambiance|ambience|the weight of|an air of|"
                         r"palpable)\b", re.I)


# The redo's own vocabulary, which a scene never needs: closed words, our machinery's.
_MACHINERY = re.compile(r"\b(?:prompt|slots?|the facts|instructions?|the engine|the example)\b",
                        re.I)


def padded(text: str, context: str) -> list[str]:
    """The sentences of a dressed slot that pad: a weather word `context` (the plan and
    what is already written) does not hold, or an atmosphere told (`told_not_shown`, or
    "atmosphere", "the weight of", "an air of")."""
    held = {w.lower() for w in _WEATHER.findall(context or "")}
    out = []
    for sent in narration_mod._sentences(text or ""):
        weather = [w for w in _WEATHER.findall(sent) if w.lower() not in held]
        if weather or _ATMOSPHERE.search(sent) or told_not_shown(sent):
            out.append(sent)
    return out


def told_not_shown(text: str) -> list[str]:
    """The sentences of `text` that state a trouble as a mood in the air (`_MOOD_AFTER`,
    `_MOOD_BEFORE`) instead of showing anything of it."""
    return [x for x in narration_mod._sentences(text or "")
            if _MOOD_AFTER.search(x) or _MOOD_BEFORE.search(x)]


def matter_slot(pull) -> dict | None:
    """The "matter" slot for the open matter the engine picked (`cards.thread_to_pull`), or
    None. Its words come from the pull's facts and never its `text`, which is the free
    narrator's instruction (rough edge 3: the slot paraphrased the instruction into
    "…fueled by the fact that and few guards can restrain…", 2026-10-10).

    Whose the matter is decides what the slot may say (`cards.standing`). The owner's
    report of 2026-10-27, row 137 of the 0.2.21 turn log: the slot read "A matter the
    engine keeps open: Find Tanna Ashbourne's lost Coldwood — Search the approach for the
    Coldwood. Let it touch the scene in one sentence", with nobody in the field, and wrote
    "You keep the goal of finding Tanna Ashbourne's lost Coldwood in mind" — a quest the
    player had never heard of. So:

      * the player's own (a quest taken, their errand): their open matter, as before;
      * a matter of the world (a town's strain): a fact seen or heard here;
      * somebody else's, put to the player or not: only through the person who carries it
        here, by the pull's approach — the giver seen or overheard at it, or the person
        the player is talking with mentioning it — and never the player's goal. The
        `not_own` mark is what the read-back asks after (`GMAgent._check`).

    A bare string is a matter from before `standing` existed, worded as it always was."""
    if not pull:
        return None
    if isinstance(pull, str):
        return {"key": "matter", "want": MATTER_WANT,
                "say": "A matter the engine keeps open: " + _one_line(pull)
                       + " Let it touch the scene in one sentence, as a fact, "
                         "without resolving it."}
    title = _one_line(pull.get("title"), 120)
    fact = _one_line(pull.get("fact"), 180)
    what = title + (f" — {fact}" if fact else "")
    stands = str(pull.get("standing") or "")
    if not title:
        return None
    if stands in ("", "own"):
        lead = ("The player's own open matter, one they took on: " if stands == "own"
                else "A matter the engine keeps open: ")
        return {"key": "matter", "want": MATTER_WANT,
                "say": lead + what + ". Let it touch the scene in one sentence, as a fact, "
                                     "without resolving it."}
    carrier = _one_line((pull.get("carrier") or {}).get("name"), 60)
    if pull.get("approach") == "told" and carrier:
        # The player asked somebody here what is going on (`cards._news_pull`): the pull
        # that always answers. Their answer is the matter, from where they stand (Sasko:
        # people talk about what is important to them), folded into their reply below.
        return {"key": "matter", "want": MATTER_WANT, "not_own": title, "approach": "told",
                "carrier_ref": str((pull.get("carrier") or {}).get("ref") or ""),
                # Live 2026-11-28 on her save: handed the stage words as "how far it has
                # got", the clerk said them back word for word ("It's out in the open now;
                # people are taking sides where everyone can see"). So the stage is only
                # what to judge by, and the answer is one thing that happened.
                "say": f"{carrier}, whom the player asked what is going on here, tells them "
                       f"in a sentence or two of their own words, as it touches {carrier} "
                       f"themselves: {fact or title}."
                       + (f" (How far it has got, to judge their worry by, never to repeat: "
                          f"{_one_line(pull.get('stage'), 200)}.)" if pull.get("stage") else "")
                       + " They name one thing that happened lately because of it — who did "
                         "what — not the trouble in general. It is not the player's goal: "
                         "never write that they seek it or keep it in mind. Do not resolve it."}
    if stands == "situation" and carrier:
        # Talk in town (`cards._rumour_pull`): somebody's words, about somewhere else.
        # Playtest 2026-11-16 #67 and #90: told "seen or heard here", the slot hung the
        # talk in the air, and on the Red Gull's deck put "the sewers beneath the rigging".
        return {"key": "matter", "want": MATTER_WANT, "not_own": title,
                "approach": "go_between",
                "carrier_ref": str((pull.get("carrier") or {}).get("ref") or ""),
                # 2026-11-28: talk comes at a natural moment only (`cards._gate`), and as
                # the carrier's own concern, not "mentions in passing" — the playtest of
                # 2026-11-27 had Pipsen drop the tower line mid-loot, "like NPC talk".
                "say": f"{carrier}, who is here and knows the player, brings up, in one "
                       f"or two sentences of their own words and as something that "
                       f"worries or interests {carrier} themselves, the talk in town "
                       f"({title}): {fact or title}. It "
                       "is talk about that place, which is somewhere else, not here. It is "
                       "not the player's goal: never write that they seek it, pursue it or "
                       "keep it in mind. Do not resolve it."}
    if stands == "situation" and pull.get("ambient"):
        return shown_slot(title, fact, pull.get("shown") or (),
                          _one_line(pull.get("stage"), 200))
    if stands == "situation":
        return {"key": "matter", "want": MATTER_WANT, "not_own": title,
                "say": f"A matter of the world here, not a task of the player's: {what}. Let "
                       "it touch the scene in one sentence, as something seen or heard "
                       "here, without resolving it. It is not the player's goal: never "
                       "write that they seek it, pursue it or keep it in mind."}
    giver = _one_line((pull.get("giver") or {}).get("name"), 60)
    how = str(pull.get("approach") or "")
    never = (f"It is {giver or 'somebody else'}'s matter, not the player's: they have "
             + ("never heard of it" if stands == "unheard" else "not taken it on")
             + ", so never write it as the player's goal, errand or intention, or as "
               "something they keep in mind.")
    # The approach decides who carries it; a matter with nobody here to carry it is not
    # picked at all (`cards._pull_one`), and none is invented for it here.
    if how == "overheard" and giver:
        doing = _one_line(pull.get("doing"), 100)
        say = (f"{giver} is here{', ' + doing if doing else ''}. In one sentence the player "
               f"sees or overhears {giver} at their own trouble — {title} — said to "
               f"somebody else or to nobody. {giver} does not speak to the player.")
    elif how == "go_between" and (pull.get("carrier") or {}).get("name"):
        carrier = _one_line(pull["carrier"]["name"], 60)
        say = (f"{carrier}, who is here, mentions in passing, in one sentence, "
               f"{giver or 'somebody'}'s trouble: {title}. {giver or 'They'} "
               f"{'does' if giver else 'do'} not appear.")
    elif how in ("asked", "greets") and giver:
        offer = _one_line(pull.get("offer"), 120)
        motive = _one_line(pull.get("motive"), 140)
        opener = (f"{giver}, whom the player has turned to," if how == "asked" else
                  f"{giver}, who knows the player, greets them as someone they know and")
        say = (f"{opener} asks it of the player in one or two sentences of their own: "
               f"{title}" + (f" (why it matters to them: {motive})" if motive else "")
               + (f"; what they offer: {offer}" if offer else "")
               + ". They ask; the player has not agreed to anything.")
    elif how == "sends_word" and giver:
        say = (f"Word reaches the player from {giver}, who is not here, asking them to "
               f"come by about {giver}'s trouble: {title}.")
    else:
        # Nobody here to carry it: `cards.thread_to_pull` should not have picked it.
        return None
    return {"key": "matter", "want": MATTER_WANT, "not_own": title, "approach": how,
            "giver_ref": str((pull.get("giver") or {}).get("ref") or ""),
            "carrier_ref": str((pull.get("carrier") or {}).get("ref") or ""),
            "say": say + " " + never + " Do not resolve it."}


def _engaged(outcomes, matter: dict | None, me: str) -> set[str]:
    """The refs this beat's other slots show doing or undergoing something: each told act's
    actor and the bodies it was about (`Outcome.about`), and the matter's giver and
    carrier. Not the listener of the player's own `say`: an unanswered word shows only
    the player speaking, and that listener going on with their work is the true page."""
    out: set[str] = set()
    for o in outcomes or []:
        if not getattr(o, "tell", ""):
            continue
        out.add(str(getattr(o, "actor", "") or ""))
        if not (getattr(o, "op", "") == "say" and getattr(o, "actor", "") in ("", me)):
            out.update(str(r) for r in getattr(o, "about", ()) or ())
    if matter:
        out.update((str(matter.get("giver_ref") or ""), str(matter.get("carrier_ref") or "")))
    out.discard("")
    out.discard(me)
    return out


def build_plan(engine, player_input: str, outcomes, *, pull=None,
               last_beat: str = "", reading=None) -> list[dict]:
    """The ordered slots (the module note), before the budget (`allocate`). `last_beat` is
    the beat before this one; `pull` the open matter as the engine picked it
    (`matter_slot`), never an instruction."""
    slots: list[dict] = []
    carry_on = player_input == prompts.CARRY_ON
    fighting = bool(engine.scene.in_encounter)
    # The player's character died this turn: the beat is the acts that brought the death,
    # and it ends on it. No open matter, no aside, no answer, no ground, no "still" — each
    # is a sentence of a life that goes on. Measured on the final rerun of 2026-11-05, the
    # gallows walk (7 of 7 pages broken): the matter slot gave the hanged man "the road
    # ahead leads through the east crossing" and "just enough coin to gather the supplies
    # you need" (both after a tells-check remake of the same slot), and with the budget
    # spare the aside slot had the master of the market "collecting the morning's fees".
    dead = player_dead(engine)
    # The "still" slot (rough edge 1). Measured 2026-10-10 on the live fight: the slot was
    # asked to say where the last beat's situation stands, the last beat was an action, and
    # it restated the action — "your fist inches from the Korvu's face" before the move
    # that brought the fist there. A state is only worth a sentence when this turn's own
    # act does not move the scene: so never in a fight, never on an arrival, and never
    # when the engine decided anything at all this turn. It was kept on talk turns at
    # first, and the 2026-10-16 talk bench gave the same sentence on 7 of 9 of them ("The
    # tension of the theft remains palpable", "The lingering weight of the theft hangs in
    # the air") — on a turn the engine decided, the act and the answer are the beat. On an
    # idle turn it says how things stand, as a state from THE SCENE NOW, the last beat as
    # reference only.
    if last_beat and not fighting and not dead \
            and not any(getattr(o, "tell", "") for o in outcomes or []):
        slots.append({
            "key": "still", "want": STILL_WANT,
            "say": "How things stand now between the people here, in one short sentence, "
                   "from THE SCENE NOW and the last thing you wrote: what someone holds, "
                   "who is watching whom, or what is still unresolved. A state, not an "
                   "event: nobody moves, speaks, strikes or does anything in it, and it "
                   "does not say where the player is. In new words; never reuse a phrase "
                   "from the last thing you wrote."})
    grouped = ask_before_the_deed(acts(outcomes), engine, reading)
    # The player's own line rides the first act that came of something they did. An act of
    # the engine's own before it — what the clock did at a bench before this turn, told
    # first since 2026-10-27 (`Engine.run`) — is not what came of their words.
    #
    # Nor is somebody else's act: a `say` the plan gave the smith ("A fair trade …") is the
    # smith's, whatever intent it rode. Measured on the 2026-11-05 rerun: "I agree to his
    # price and pay" rode the smith's say, and the slot wrote "eyes narrowing as they
    # inspect the payment" (2 of 7 runs; 4 of 6 re-asks of its recorded call, 0 of 8 with
    # the line off it) beside the engine's refusal of any payment.
    me = getattr(engine.scene.pc(), "ref", "") if hasattr(engine.scene, "pc") else ""

    def theirs(o) -> bool:
        who = str(getattr(o, "actor", "") or "")
        return bool(who) and bool(me) and who != me

    with_intent = [n for n, act in enumerate(grouped)
                   if any(str(getattr(o, "intent_id", "") or "") for o in act)]
    lead_at = next((n for n in with_intent
                    if not all(theirs(o) for o in grouped[n])),
                   None if with_intent else 0)
    # Unless the player's own words were spoken this turn (a `say` of theirs): then the line
    # rides the act that says them, once. Measured on the 0.2.22 release check: "I walk up to
    # the guild clerk and tell them I can fight" made a step, the job offer and the say; the
    # line rode the step ("You step forward … and declare to the guild clerk that you can
    # fight"), the say slot told it again ("You state your proficiency in combat … confirm
    # your ability to fight"), and the reply a third time — three tellings of four words.
    pc = engine.scene.pc() if hasattr(engine.scene, "pc") else None
    spoken_at = next((n for n, act in enumerate(grouped)
                      if any(getattr(o, "op", "") == "say"
                             and str(getattr(o, "intent_id", "") or "")
                             and any(isinstance(e, dict) and e.get("kind") == "said"
                                     and e.get("who") in ("", getattr(pc, "ref", "pc"))
                                     for e in (getattr(o, "effects", None) or []))
                             for o in act)), None)
    if spoken_at is not None:
        lead_at = spoken_at
    # A job put to the player this turn by somebody who then answers them is said ONCE, in
    # their answer (the reply slot carries the job's facts, `_jobs_held`): the same release
    # check had "The clerk lists two options: …" and then the clerk listing them in quotes.
    # Folded below, once the reply's speaker is known.
    offered_by: dict[str, str] = {}
    for i, act in enumerate(grouped):
        tells = [o.tell for o in act]
        decided = (tells[0] if len(tells) == 1 else
                   "these, which are ONE moment (show them together, once, not one "
                   "sentence each): " + " ".join(f"({n + 1}) {t}"
                                                 for n, t in enumerate(tells)))
        # A fight declared and not yet struck (the engine's `battle_joined` effect, no
        # dice): "show the player doing it" was the slot's own instruction to land the
        # blow. Measured on the first live planned fight (2026-10-10): "I punch the guard
        # in the face" came back "You lunge forward and strike the Korvu guard across the
        # face", the truth pass cut it, and the beat lost the declaration entirely.
        #
        # Not when the same act then struck it: the declared shot rolled in the same batch
        # (`Engine._their_first_blow`) carries its blow, and an act holding a blow is a
        # blow. Measured on the 2026-11-05 rerun (3 errors, unchanged from the baseline):
        # "I shoot the wolf" joined and hit, the slot was told "nobody moves, no blow lands
        # and nobody is hurt yet", and the page read "You hit the wolf with the shortbow …
        # You square your shoulders and face the wolf … before the first strike".
        struck = any(getattr(o, "blows", None) for o in act)
        declared = not struck and any(
            e.get("kind") == "battle_joined"
            for o in act for e in (getattr(o, "effects", None) or []))
        # Declared, and the engine moved nobody: the player's own line is left out, because
        # its words carry the walk the engine did not make. Measured live 2026-10-16: "I walk
        # over to the packing trader and punch him" came back "You stride toward the packing
        # trader", the refused-move check cut the beat from there, and the page read "You
        # are still at the market." The tell carries the declaration; nobody moves in it.
        moved = any(getattr(o, "op", "") in ("move", "travel") for o in act)
        blows = [] if declared else blow_facts(act, engine,
                                               getattr(engine.scene, "said", None))
        if blows:
            # The blow from what the engine knows (`blow_facts`): the slot writes the
            # strike itself, two or three sentences, and every word of colour has a fact
            # under it. Measured 2026-10-16 before this: fight beats of 120-190
            # characters, "You lunge forward and strike at the Korvu, but your blow fails
            # to connect" — true, and all there was.
            #
            # And never the player's own line: the facts already say who swung at whom with
            # what, and the line says what they MEANT the blow to do. The 2026-11-04
            # diagnosis: "I finish off the dying bandit with my longsword", a blow the
            # engine banded "down", re-asked six times with its recorded call — killed 6 of 6
            # with the line in the slot, 3 of 6 without it (the rest from the severity
            # wording, since changed), 0 of 6 without either.
            say = (f"The engine decided this: {decided}\nTHE BLOW (engine facts, "
                   "in order):\n" + "\n".join(f"- {b}" for b in blows)
                   + "\nWrite the blow itself, in two or three sentences, from these facts "
                     "only: how it is struck, how it lands or misses, and how the one struck "
                     "is left. Nothing the facts and THE SCENE do not give, and never a "
                     "number.")
            slots.append({"key": f"fact{i + 1}",
                          "want": min(FACT_CEILING, BLOW_WANT + BLOW_EACH * (len(blows) - 1)),
                          "say": say, "tells": tells,
                          "blow": _struck([b for o in act for b in _blows_of(o)], engine)})
            continue
        # What the player's line may add to an act: how they go about what the engine
        # decided, and only on the act their words led to. Not on their own `say` — its tell
        # carries the words as the engine heard them, and the line's other deeds are other
        # acts' or nobody's (the 2026-11-04 diagnosis: "I agree to his price and pay" rode
        # the say slot and came back "reaching into your pouch to settle the payment"; the
        # refused payment's own slot then wrote the smith taking the coins, scored on 3 of
        # 7 runs and on 6 of 6 re-asks of its recorded call). Not on an act the engine
        # refused, whose tell says it did not happen.
        refused = all(getattr(o, "status", "") == "refused" for o in act)
        lead = (i == lead_at and not carry_on and i != spoken_at and not refused)
        must: list[str] = []
        if declared:
            # THE MOMENT, every part of it in order: the squaring-up, then the rest of the
            # act's own tell (who saw it and what the law will make of it, `trial.report`,
            # carried on its effect as `told`). Until 2026-11-04 the slot was told to show
            # the squaring-up "and stop there", and it did: the witnesses and the warrant in
            # the same tell were never told — 14% of the diagnosis's baseline errors: 7 of 7
            # runs of the declared punch, 2 of 7 of the declared cruelty. Re-asked with this
            # shape, 8 of 8 carried the warrant (0 of 4 before).
            # A walk of the player's in another act of this turn has its own slot: the
            # squaring-up says nothing of moving then. Playtest 2026-11-20 #97, "I move to
            # A14 and strike the clockwork spy": "preparing to strike from your current
            # position. You move across the ground…" — "nobody moves", then the move.
            walks_later = not moved and any(
                getattr(o, "op", "") in ("move", "travel")
                and str(getattr(o, "actor", "") or "") in {me, "pc"} - {""}
                for o in outcomes or ())
            first = ("the player closes and squares up to them: no blow lands and nobody "
                     "is hurt yet" if moved else
                     "the player squares up to them: no blow lands and nobody is hurt yet"
                     if walks_later else
                     "the player squares up to them from where they stand: nobody moves, "
                     "no blow lands and nobody is hurt yet")
            rest = [str(e["told"]) for o in act for e in (getattr(o, "effects", None) or [])
                    if isinstance(e, dict) and e.get("told")]
            moment = [first, *dict.fromkeys(rest)]
            # And read back for them (`_all_told`): on the bench of this change the slot
            # still left the warrant out on 1 of 6 declared beats.
            must = list(dict.fromkeys(rest))
            say = (f"The engine decided this: {decided}\nTHE MOMENT (engine facts, in "
                   "order):\n" + "\n".join(f"- {m}" for m in moment)
                   + ("\nWrite the moment from these facts, in order: every one of them is "
                      "told." if len(moment) > 1 else "\nWrite the moment from this fact."))
        elif refused:
            # Refused: what was tried did not happen, said as the engine says it — never
            # "show it as it happens", which wrote the refused payment as paid: re-asked
            # with the old ask, 6 of 6 paid whether or not the say slot carried the line;
            # with this one, 1 of 8. "In your own words": "as it says it" was answered with
            # the tell copied verbatim, 5 of 8.
            say = (f"What the player tried here did not happen: the engine refused it, and "
                   f"says: {decided} Show that in your own words.")
        elif lead:
            # What the engine decided first, and the line after it as how the player went
            # about it. "The player said … The engine decided what came of it … Show the
            # player doing it and what came of it" showed the line done and then invented
            # what came of it: "the guild clerk hands you the supplies to deliver" for a job
            # taken (the diagnosis, 2 of 8 re-asks; 0 of 8 in this order).
            say = (f"The engine decided this: {decided} The player had said: "
                   f'"{player_input}". Show the player doing what the engine decided, once.')
        else:
            say = f"The engine decided this: {decided} {_AS_IT_HAPPENS}"
        # A scheme's step on a quest the player has not taken (`schemes._progress_not_
        # taken`): said so, and the slot read back like the matter slot. Live 2026-10-27,
        # "the approach, the ground where Glowvine grows" came back "You scan … searching
        # the soil where the luminescent Glowvine is known to take root".
        theirs = next((e["not_own"] for o in act for e in (getattr(o, "effects", None) or [])
                       if isinstance(e, dict) and e.get("not_own")), "")
        if theirs:
            say += (f" It concerns {theirs}, which is somebody else's matter: the player "
                    "has not taken it on, so never write it as something they seek, "
                    "pursue or keep in mind.")
        # A search made and nothing found (`beat_verify.found_nothing`): said, because "makes
        # the perception check by 2" beside "searching for a bricked-up opening" was
        # written "Your fingers catch on a hidden seam behind a bricked-up opening"
        # (playtest 2026-11-16 #53). The engine's record of a find is an effect; none here.
        from . import beat_verify

        searching = beat_verify.searching_of(reading)
        if any(beat_verify.found_nothing(o.as_dict() if hasattr(o, "as_dict") else o,
                                         searching) for o in act):
            say += (" The search is made well and turns up NOTHING: no hidden way, door, "
                    "seam, passage or thing is found. Write it finding nothing.")
        # The player's character named in the act's own tells: said once who that is. The
        # 2026-11-05 rerun's gallows walk came back "snaps Corvin T. into the air, and he dies
        # instantly" — the name turned to "you" downstream (`pc_to_second_person`), the
        # "he" left, which that step cannot resolve without reading English. Re-asked with
        # its recorded call: third person 8 of 8; with this sentence, 0 of 8. Not the tells
        # themselves put in the second person, which also gave 0 of 8 but changes every
        # act slot's wording that the other measurements were made on.
        pc_name = str(getattr(pc, "name", "") or "")
        if pc_name and any(pc_name in str(t or "") for t in tells):
            say += (f' {pc_name} is the player\'s character: "you" in every sentence, never '
                    f'"he", "she" or "they".')
        # The player's own words, when this act says them: whatever the slot puts in quote
        # marks is held to the words the engine heard said in it (`misquoted`, playtest
        # 2026-11-16 #60) — anybody's in the act, so another's quoted line is no fault.
        spoken = (" | ".join(str(e.get("words") or "") for o in act
                             for e in (getattr(o, "effects", None) or [])
                             if isinstance(e, dict) and e.get("kind") == "said")
                  if i == spoken_at else "")
        # A dungeon room walked into: its trace and who holds it are this act's own facts
        # to tell, so the slot is given the room's share and read back for them
        # (`_all_told`). Owner bug 2026-11-17 #4 (frag): two of six traces and the
        # rat-king's line never reached the page, asked into 220 characters.
        room = [str(f) for o in act for e in (getattr(o, "effects", None) or [])
                if isinstance(e, dict) and e.get("kind") == "room_facts"
                for f in e.get("facts") or ()]
        want = min(FACT_CEILING, FACT_WANT + FACT_EACH * (len(tells) - 1))
        if room:
            want = FACT_CEILING
            must = list(dict.fromkeys([*must, *room]))
        # What came of it, read back after the slot is written (`_came_out`): the act and not
        # its result was the owner's complaint of 2026-11-20 (#7). Not a declared fight or a
        # refusal (their own asks), not the player's own words (the answer is the reply's),
        # and not a walk alone, whose arrival is the walk.
        result = ""
        if not declared and not refused and i != spoken_at and not all(
                getattr(o, "op", "") in ("move", "travel", "say") for o in act):
            result = " ".join(beat_verify.tell_premises(tells))
        slots.append({"key": f"fact{i + 1}",
                      "want": want,
                      "say": say, "tells": tells, **({"not_own": theirs} if theirs else {}),
                      **({"must_tell": must} if must else {}),
                      **({"outcome": result} if result else {}),
                      **({"verbatim": spoken, "typed": player_input}
                         if spoken.strip() else {}),
                      **({"echo": player_input} if lead else {})})
        employer = next((e.get("employer") for o in act
                         for e in (getattr(o, "effects", None) or [])
                         if isinstance(e, dict) and e.get("kind") == "job"
                         and e.get("state") == "offered" and e.get("employer")), "")
        if employer and len(act) == 1 and i != lead_at:
            offered_by[f"fact{i + 1}"] = employer
    # (The say slot was told, until 2026-11-04, that a walk in the line already had its own
    # sentence. It carried the player's whole line then; it carries only the words the
    # engine heard now, so there is no walk in it to hold back.)
    if not any(s["key"].startswith("fact") for s in slots):
        if carry_on:
            # Continue moves the scene (the ruling of 2026-09-18): with no tells, the
            # standing action goes on, as THE SCENE NOW says it.
            slots.append({"key": "keeps", "want": KEEPS_WANT,
                          "say": "The player's character keeps on with what they were "
                                 "doing, as THE SCENE NOW says: show the next moment of it. "
                                 "Nothing new happens that the engine did not decide."})
        elif _means_to_go(reading):
            # The reading says the player set out to go somewhere, and the engine moved
            # nobody (no tell at all this turn). Measured 2026-10-16, the planned town
            # bench: "I walk back into town" came back "You turn away from the desert and
            # walk back toward the gate" with the party still on the outskirts — the slot
            # showed "exactly that", a walk the engine never made. So the slot is told
            # what the engine decided instead, and the player's words stay out of it.
            slots.append({"key": "doing", "want": DOING_WANT,
                          "say": "The player meant to go somewhere, and the engine moved "
                                 "nobody: they are still where they were. Show them still "
                                 "here, looking where they meant to go, and nothing more: "
                                 "no walking, no arriving."})
        else:
            # No tell at all: the engine decided nothing of the line. "The player's
            # character does what the player said … Show exactly that" showed the deed done:
            # "I take the job", with no job taken, came back "You nod your head and accept
            # the task" (the 2026-11-04 diagnosis; 6 of 6 re-asks of its recorded call),
            # and "I buy the silver bracelet", with nothing sold, "you purchase the silver
            # bracelet" (2 of 3). Asked as an attempt: 1 of 8 and 0 of 4.
            slots.append({"key": "doing", "want": DOING_WANT, "echo": player_input,
                          "say": f'The player said: "{player_input}". The engine decided '
                                 "nothing of it this moment. Show the player starting on it "
                                 "where they are, in what they do or say, and nothing that "
                                 "comes of it."})
    if fighting and not dead and any(s["key"].startswith("fact") for s in slots):
        # Where the fight is, in one clause, from the brief's own words for the place
        # (UNDERFOOT, HERE): the ground the blows land on. Never a new thing that matters —
        # a weapon to snatch or a door to run for is the engine's to put there. Lowest
        # but one in the fight's budget: the blows come first.
        #
        # One beat in three, one aspect at a time, walked least-recently-used. The first
        # cut asked for "the floor, the light, what already stands about" every beat, and
        # on the 2026-10-16 fight bench the clause came back as the same tables, benches
        # and hearth on every fight beat. Asking for one aspect a beat (and none every
        # fourth) did not cure it: the rerun still named all three on 4 of 5 beats,
        # because a tavern's UNDERFOOT is that one phrase ("tables, benches and a hearth")
        # and the slot may not invent past it. What varies is how often it is said. A
        # MUD's fight message carries no ground at all; the room is said once on entry.
        focus = _GROUND[narration_mod.least_recently_used(
            getattr(engine.scene, "said", None), "planned.ground", len(_GROUND))]
        if focus:
            slots.append({"key": "ground", "want": GROUND_WANT,
                          "say": "One short sentence of where this fight is happening: "
                                 f"{focus}, from what THE SCENE says is here and nothing "
                                 "else. Nothing new that matters: no new person, weapon, "
                                 "or way out; nobody acts in it."})
    matter = None if dead else matter_slot(pull)
    if matter is not None:
        # The matter's own identity words (`cards.identity_keys`, the pull's `keys`): what
        # its sentence is read back for (`_matter_is_its_own`).
        if isinstance(pull, dict) and pull.get("keys"):
            matter["keys"] = [str(k) for k in pull["keys"]]
            matter["about"] = _one_line(pull.get("title"), 120)
        slots.append(matter)
    people = [p for p in present(engine) if p["can_answer"]]
    everyone = list(people)
    if people and not fighting and not dead:
        # Who answers is the engine's (rough edge 2): measured live 2026-10-15, "'I have not
        # seen that particular face before today…' What do you do?" — nobody said it. The
        # slot returns the words and how they are said; code writes the speaker in.
        who = addressee(engine, outcomes)
        # The market's master answers only a player who turned to them by the house's own
        # test (`audience.addressed`) or has grounds for a hearing: otherwise every line
        # of theirs is cut on the page (`gm/checks/master_unprompted.py`). Measured on the
        # 2026-10-16 talk bench: the engine's `say` went to the master as the only person
        # in conversation, the reply slot answered as him, and the check cut the answer
        # on 7 of 10 beats. So the slot follows the check: no answer from him then.
        if who and _master_will_not_answer(engine, who, player_input):
            who = ""
        speaker = next((p for p in people if p["ref"] == who), None)
        if speaker is not None:
            # The manner the last beat already gave this speaker, not given again: on the
            # 2026-10-16 talk bench one fishmonger said "dryly" on 9 of 9 beats.
            said_as = narration_mod.definite(speaker["name"]) + " says "
            used = [m for m in MANNERS if m and said_as + m in str(last_beat or "")]
            # The player turned to the matter's own person: their ask is their answer,
            # one voice, so the matter slot folds into the reply instead of giving the
            # same person a second speech beside it.
            asks = ""
            if matter is not None and matter.get("approach") == "asked" \
                    and matter.get("giver_ref") == speaker["ref"]:
                slots.remove(matter)
                asks = (" They also ask the player for what they want, in their own words: "
                        + matter["say"].split(" asks it of the player in one or two "
                                              "sentences of their own: ", 1)[-1])
            elif matter is not None and matter.get("approach") == "told" \
                    and matter.get("carrier_ref") == speaker["ref"]:
                # Asked what is going on, the answer is theirs: one voice (`_news_pull`).
                slots.remove(matter)
                asks = (" Asked what is going on here, they answer with this, as it touches "
                        "them: " + matter["say"].split(" themselves: ", 1)[-1])
            # The work this speaker holds, as the engine keeps it: what they may say of any
            # work, and all of it. Their reply is read back against it, as one who holds
            # none is read back against nothing (`_no_job_made_up`).
            held = _jobs_held(engine, speaker["ref"])
            work = (f" Of work, they know exactly this and nothing more: {held} If the "
                    "player asks about work, its pay, place or hour, they answer from it."
                    if held else "")
            work += _their_own_work(grouped, speaker)
            # The player's own words to this speaker: their slot shows them said, and the
            # answer is this slot's alone. Measured on the 0.2.22 job-offer re-run: "I ask the
            # clerk what the caravan job pays" — the say slot, told to show "what came of
            # it", wrote "The clerk confirms that the contract offers one … gold piece a day",
            # and the reply then said the pay again.
            if spoken_at is not None and any(
                    isinstance(e, dict) and e.get("kind") == "said"
                    and e.get("to") == speaker["ref"]
                    for o in grouped[spoken_at] for e in (getattr(o, "effects", None) or [])):
                for x in slots:
                    if x["key"] == f"fact{spoken_at + 1}":
                        x["say"] = x["say"].replace(
                            _AS_IT_HAPPENS,
                            f"Show the player saying it, once, and stop there: "
                            f"{speaker['name']}'s answer is written next, so none of it "
                            f"here.")
            folded =[k for k, ref in offered_by.items() if ref == speaker["ref"]]
            if folded and held:
                # The offer's act slot goes; the answer is where it is said, once.
                slots[:] = [x for x in slots if x["key"] not in folded]
                work += (" They are putting this work to the player now, in this answer: "
                         "say what it is, where and when, and what it pays, once.")
            # What they know, as the engine holds it (`known_to`), said before "they do not
            # know": playtest 2026-11-16 #54/#58/#66/#96, where ignorance was the first
            # answer and an invented one the second. Read back against the reply as it is
            # written (`_knowledge_kept`).
            knows = known_to(engine, speaker["ref"])
            # Shown to this slot's own call only (`slot_messages`), not in the PLAN every
            # slot reads: a city's places run to two thousand characters.
            knows_said = ("WHAT THEY KNOW (engine facts; theirs to tell when asked, in "
                          "their own words, and never to deny or change):\n"
                          + "\n".join(f"- {k}" for k in knows) if knows else "")
            slots.append({
                "key": "reply", "want": REPLY_WANT, "speaker": speaker["ref"],
                "speaker_name": speaker["name"], "tag": reply_tag(engine),
                **({"not_manner": used} if used else {}),
                **({"knows": knows, "knows_said": knows_said} if knows else {}),
                "say": f'{speaker["name"]} answers the player, in their own voice, as '
                       "themselves (\"I\", never their own name or title), only from what "
                       "they know (WHAT THEY KNOW, when given) and what THE SCENE says; "
                       "where neither says, they do not know and say so." + work + asks,
                **({"not_own": matter["not_own"]} if asks else {}),
                **({"no_job": speaker["name"]}
                   if not _holds_a_job(engine, speaker["ref"]) else {}),
                **({"no_job": speaker["name"], "holds": held} if held else {}),
                **_promise_keys(engine, speaker["ref"], speaker["name"])})
        else:
            # Never somebody another slot of this beat already shows at the player. The
            # owner's report (0.3.2, 2026-11-13): the harbourmaster leaned in and, a
            # sentence later, ignored you. Counted on the 2026-11 diagnosis corpus (1,462
            # distinct planned beats): every contradiction of one person's attention in a
            # beat ended in this slot — 12 behind the matter slot ("The gnome innkeeper
            # mentions in passing that Peleth Ashbourne…" then "The gnome innkeeper
            # ignores your presence"), 2 behind "still" — because it was free to pick the
            # same person, and "nobody was spoken to … without speaking" reads as ignoring
            # the player. Who is engaged is the engine's (each act's actor and `about`, the
            # matter's giver and carrier); the slot goes when nobody else is here. Not
            # covered: the "still" pair, whose slot names nobody by ref.
            engaged = _engaged(outcomes, matter, me)
            # Nor a creature further in, unseen: playtest 2026-11-16 #36, the venture's
            # tell put the mite "further in" and the aside wrote "A small fey moves among
            # the shadows, continuing its silent work in the dark".
            people = [p for p in people if p["ref"] not in engaged and not p["further_in"]]
        meet = (_first_meeting(engine, outcomes, everyone, matter, me)
                if speaker is None else None)
        if meet is not None:
            # A stranger the party has just come upon reacts to them, and that is the
            # beat's answer: no aside beside it going on with its work.
            slots.append(meet)
        elif speaker is None and people:
            names = ", ".join(f'{p["name"]} ({p["ref"]})' for p in people)
            slots.append({"key": "aside", "want": ASIDE_WANT,
                          "names": [p["name"] for p in people],
                          "say": f"Nobody was spoken to. One of the people here ({names}) "
                                 "goes on with what they were already doing, in one "
                                 "sentence, without speaking."})
    return slots


# Where a stranger's first sight of the player is written down: refs, once each, so a
# person met is met once (`write` marks it when the slot stands on the page).
MET_KEY = "met:eye"


def came_somewhere(outcomes) -> bool:
    """Whether this turn brought the party somewhere they were not: any act's biome effect
    whose place is new — a walk (`arriving`), a venture into a site, a hex crossed."""
    return any(e.get("kind") == "biome" and e.get("place")
               and e.get("place") != e.get("was_place")
               for o in outcomes or [] for e in (getattr(o, "effects", None) or [])
               if isinstance(e, dict))


def _first_meeting(engine, outcomes, people: list[dict], matter, me: str) -> dict | None:
    """The reply slot for a stranger the party has just come upon, or None: they react to
    the stranger before anything else — who are you, what do you want here, their own
    name, or fear of them — as their own situation makes them.

    The owner's "MUST FIX" (playtest 2026-11-23 O4): the lost scholar, trapped under a
    haunted tower, met the player with "The folk in Branford speak often of the old mine"
    — a rumour handed to him as the matter's carrier — "instead of questioning my presence
    in the tower or introducing himself or being afraid that I might be a raider or a
    robber". Prior art keeps the greeting a stage of its own, fired by an arrival the NPC
    perceived: Diku mobprogs' greet_prog (only if the mob saw them come in), Emily Short's
    "the NPC notices the player entering its space"; PF1e's Diplomacy starts a stranger at
    an attitude, and rumours are Gather Information, hours in taverns. Talk of elsewhere
    now waits until they have spoken (`cards._carrier`).

    Who: a person (`bestiary.has_a_people`) who can answer, here and seen, not of the
    party, a stranger by the engine's own record (`hooks.relationship`), not met before
    (`MET_KEY`), on a beat that brought the party to them. One, never the room: a model
    asked for N reactions answers in parallel."""
    from rules import bestiary, hooks, places as places_mod, states
    from rules import hexes as hexes_mod

    if not came_somewhere(outcomes):
        return None
    scene = engine.scene
    met = set((getattr(scene, "said", None) or {}).get(MET_KEY) or ())
    came = set(getattr(scene, "came_along", ()) or ())
    busy = {str(getattr(o, "actor", "") or "") for o in outcomes or []} - {"", me}
    if matter:
        busy |= {str(matter.get("giver_ref") or ""), str(matter.get("carrier_ref") or "")}
    for p in people:
        a = scene.actors.get(p["ref"])
        if (a is None or p["further_in"] or p["ref"] in met or p["ref"] in came
                or p["ref"] in busy or a.has_state(states.TRAVELS_WITH_YOU)
                or not bestiary.has_a_people(a)
                or hooks.relationship(scene, a) != hooks.STRANGER):
            continue
        # Their own situation, as the engine holds it: the first clause of their notes
        # (the scholar's "came down to read the old inscriptions and stayed too long"),
        # never the rest, which is what they know and theirs to tell when asked.
        own = _one_line(str(getattr(a, "notes", "") or "").split(";")[0].split(". ")[0], 160)
        at = str(getattr(scene, "at", "") or "")
        wild = (hexes_mod.parse_place(at) is not None
                or places_mod.setting_of(at) == "under")
        where = (" here, far from any town, where a stranger could be anybody" if wild
                 else "")
        return {
            "key": "reply", "want": REPLY_WANT, "speaker": p["ref"],
            "speaker_name": p["name"], "meets": p["ref"], "tag": reply_tag(engine),
            **({"no_job": p["name"]} if not _holds_a_job(engine, p["ref"]) else {}),
            **_promise_keys(engine, p["ref"], p["name"]),
            "say": f"{p['name']} has never met the player and sees them now, a stranger"
                   f"{where}. In their own voice (\"I\", never their own name or title), "
                   f"{p['name']} reacts to the stranger first, as who they are and their "
                   "own situation make them"
                   + (f" ({own.rstrip('.')})" if own else "")
                   + ": wary, welcoming or afraid, they may ask who the player is and what "
                     "they want here, or say who they are. Only that: nothing of news, of "
                     "other places or of what they have heard."}
    return None


# --- somebody else's turn in a fight (2026-11-04) ----------------------------------------
#
# A creature's or an ally's turn was written by the consequence call (`GMAgent.
# narrate_outcome`, `prompts.call_two_messages`): one free passage from the turn's tells and
# blow facts, with no tells check and none of the planned repairs. 11% of the 2026-11-04
# diagnosis's baseline errors were born there — a close miss written "Its teeth graze your
# skin", a wolf the player had just knocked prone left "standing to face the next strike",
# "you are thrown back by the force of the strike". The same facts now go through the
# planned machinery: one slot per blow (CLAUDE.md: a model asked for N things answers in
# parallel; each blow is written seeing the ones before it), then the page checks, the
# tells check and its remake, exactly as the player's own beat is.
#
# Not given: the "still", ground, matter and reply slots. A MUD's combat message is the
# blow and nothing else (tbaMUD `fight.c`), and this beat sits between two of the player's.

# What a blow slot on somebody else's turn asks: one blow, two sentences at most.
TURN_BLOW_WANT = 220


def turn_plan(engine, outcomes, said=None) -> list[dict]:
    """The slots of somebody else's turn in a fight: one per blow the engine resolved
    (`blow_facts`, one fact each, in order), and one per act that struck no blow. The act's
    tells ride its first slot, as an act slot's do. Whose turn it is, whom the blows were
    aimed at and how a companion goes about it are the turn's, not a slot's: they are the
    plan's `turn` block (`turn_block`)."""
    pc = engine.scene.pc() if hasattr(engine.scene, "pc") else None
    pc_name = str(getattr(pc, "name", "") or "")
    slots: list[dict] = []
    for i, act in enumerate(acts(outcomes)):
        tells = [o.tell for o in act]
        # The player as "you" in what the slot reads, as the consequence call had it
        # (Inform's adaptive text: one report, rendered "you" for the player).
        shown = [narration_mod.pc_to_second_person(t, pc_name)[0] if pc_name else t
                 for t in tells]
        decided = (shown[0] if len(shown) == 1 else
                   "these, which are ONE moment (show them together, once, not one "
                   "sentence each): " + " ".join(f"({n + 1}) {t}"
                                                 for n, t in enumerate(shown)))
        blows = blow_facts(act, engine, said)
        if not blows:
            slots.append({"key": f"fact{i + 1}",
                          "want": min(FACT_CEILING, FACT_WANT + FACT_EACH * (len(tells) - 1)),
                          "say": f"The engine decided this: {decided} {_AS_IT_HAPPENS}",
                          "tells": tells})
            continue
        raw = [x for o in act for x in _blows_of(o)]
        for k, b in enumerate(blows):
            head = (f"The engine decided this: {decided}\n" if k == 0 else
                    "The same act goes on: its next blow.\n")
            slots.append({
                "key": f"fact{i + 1}" + (f"-{k + 1}" if k else ""),
                "want": TURN_BLOW_WANT,
                "say": (head + f"THE BLOW (engine facts):\n- {b}\n"
                        "Write this blow, in one or two sentences, from these facts only: "
                        "how it is struck, how it lands or misses, and how the one struck is "
                        "left. Nothing the facts and THE SCENE do not give, and never a "
                        "number. " + blow_opening(said)),
                "tells": tells if k == 0 else [],
                "blow": _struck(raw[k:k + 1], engine)})
    return slots


def _blows_of(o) -> list[dict]:
    """An outcome's blows that `blow_facts` tells, in its order: the hits and the misses."""
    return [b for b in getattr(o, "blows", None) or [] if b.get("result") in ("hit", "miss")]


def _struck(blows: list[dict], engine) -> list[str]:
    """Who these blows HIT, by the name the plan calls them; a miss changes nobody. Truthy
    on a slot only when its blow changes somebody, which is what `NOT_YET` is about."""
    scene = engine.scene
    out = []
    for b in blows:
        who = scene.actors.get(b.get("ref")) if b.get("result") == "hit" else None
        if who is not None:
            name = "you" if who.is_pc else narration_mod.definite(str(who.name))
            if name not in out:
                out.append(name)
    return out


# A3 (pgm-work/richer-prose-paths.md; playtest 2026-11-20, shadow-0097): every slot shares
# one prefix, kept byte-identical so Ollama reuses its cache, and that prefix is the END of
# the turn: PEOPLE HERE NOW had the clockwork spy "broken, on the ground" for the
# squaring-up slot, and the plan's own blow slot says so. So a slot that comes before a
# blow is told, in its own ask, that the blow has not landed: a MUD's combat message is
# sent at its event with that moment's state (tbaMUD `dam_message`), never the end state.
# Not a second PEOPLE HERE per slot: the engine keeps no snapshot of the bands before the
# turn (docs/research/2026-11-20-narration-inputs.md, section 4).
NOT_YET = ("This slot comes before the blow in slot {n}: that blow has not landed yet. {who} "
           "{be} not yet struck by it, and nobody is hurt, down, broken or dying from it in "
           "this slot. PEOPLE HERE NOW and THE SCENE AS IT STANDS NOW tell how things stand "
           "after the whole turn, not at this moment.")


def _not_yet(slots: list[dict], i: int) -> str:
    """`NOT_YET` for slot `i`, naming the next slot whose blow changes somebody, or ""."""
    later = next((n for n in range(i + 1, len(slots)) if slots[n].get("blow")), None)
    if later is None:
        return ""
    who = list(slots[later]["blow"])
    who[0] = who[0][:1].upper() + who[0][1:]
    return NOT_YET.format(n=later + 1, who=_and(who),
                          be="are" if len(who) > 1 or who == ["You"] else "is")


def turn_block(engine, outcomes, acting: str, manner: str = "") -> str:
    """Whose turn it is, for the plan's prompt: the creature by name, whom its blows were
    aimed at (`aimed_line`), whether it can see the player at all (`unseen_line`), and a
    companion's manner (`companions.manner_line`) — the facts the consequence call carried
    beside its tells, kept beside every slot of the turn."""
    name = narration_mod.definite(str(acting or "somebody"))
    # Not "acts in every slot": a creature's turn can hold other people's blows too (the
    # attacks of opportunity its walk in drew, `blows_aimed`), each named in its own fact.
    lines = [f"WHOSE TURN: {name[:1].upper() + name[1:]}'s, not the player's; the player's "
             "character is \"you\"."]
    aimed = aimed_line(engine, outcomes)
    if aimed:
        lines.append(aimed)
    unseen = unseen_line(engine, acting)
    if unseen:
        lines.append(unseen)
    if manner:
        lines.append(manner.strip())
    return "\n".join(lines)


def budget_for(engine) -> int:
    """The beat's budget: `narration.MAX_COMBAT_CHARS` in a fight, `BEAT_BUDGET` out of it."""
    return narration_mod.MAX_COMBAT_CHARS if engine.scene.in_encounter else BEAT_BUDGET


def allocate(slots: list[dict], budget: int) -> tuple[list[dict], list[str]]:
    """The slots that fit the budget, each given its `max`, and what was dropped.

    The acts and the answer to the player are always written. The rest join in priority order (`PRIORITY`) while what
    they want still fits; a slot that does not fit is dropped whole, never squeezed below a
    sentence (`SLOT_FLOOR`). When the acts alone are over the budget they share it, none
    below the floor — many acts make a long beat, and that is the engine's beat to tell."""
    def prio(s):
        return PRIORITY.get("fact" if s["key"].startswith("fact") else s["key"], 5)

    core = [s for s in slots if prio(s) <= 1]
    need = sum(s["want"] for s in core)
    if need > budget and core:
        scale = budget / need
        for s in core:
            s["want"] = max(SLOT_FLOOR, int(s["want"] * scale))
        need = sum(s["want"] for s in core)
    kept = {id(s) for s in core}
    dropped = []
    for s in sorted((s for s in slots if prio(s) > 1), key=prio):
        if need + s["want"] <= budget:
            kept.add(id(s))
            need += s["want"]
        else:
            dropped.append(s["key"])
    out = []
    for s in slots:
        if id(s) in kept:
            s["max"] = s["want"]
            out.append(s)
    return out, dropped


PLAN_SYSTEM = """You write the prose for one turn of a Pathfinder game. The game engine has \
already decided everything that happens; you only put it into words.

You are given a PLAN of numbered slots. You write the slot you are asked for as one to \
three sentences of vivid, plain prose, second person ("you"), present tense, that shows \
exactly what that slot says and nothing else. The slots are written in order and read as \
one passage.

Hard rules:
- Only the people, places and things named in THE SCENE or in a slot exist. Never add a \
person, a creature, an object, a place, an arrival, a departure, or a sound of someone \
coming.
- Nobody leaves or arrives unless a slot says so. Nobody hands anything over unless a slot \
says so.
- Never write a number, a roll, or how a roll turned out.
- Do not say what the player's character thinks, feels or decides beyond the slot.
- Call each person exactly as PEOPLE HERE names them. A people (Korvu, Orc, Human) is what \
they are, never their name.
- Stop when the slot is written: no closing look at the place, no question to the player.

Reply with the JSON object each request asks for."""


def plan_messages(brief: str, slots: list[dict], people: list[dict], place: str, *,
                  last_beat: str = "", since: list[str] | None = None,
                  scene_now: str = "", claim: str = "", gone=(),
                  turn: str = "") -> list[dict]:
    """The plan as one prompt: [system + the scene, the plan]. Every slot call opens with
    exactly these bytes, so Ollama reuses their cache from the second slot on. `turn` is
    somebody else's turn in a fight (`turn_block`), set just before the plan."""
    scene = f"THE SCENE (reference; the only things that exist):\n{brief}"
    blocks = []
    if last_beat:
        blocks.append("The last thing you wrote. What it shows is still true now unless a "
                      "slot changes it. Do not repeat it, and add no new event to it:\n"
                      + last_beat)
    if since:
        blocks.append("SINCE THEN (engine):\n" + "\n".join(f"- {s}" for s in since if s))
    if place:
        blocks.append(f"WHERE: {place}")
    if people:
        blocks.append("PEOPLE HERE NOW (no one else): " + "; ".join(
            f'{p["name"]} ({p["ref"]}' + (f'; {p["what"]})' if p["what"] else ")")
            for p in people))
    else:
        blocks.append("PEOPLE HERE NOW: nobody but the player's character.")
    if gone:
        # Who this moment's own outcomes took away (`gone`): the act slot's tell names
        # them, and without this line "the grioth gives way" was written about a creature
        # no list held, with the size the last beat had invented (2026-10-27).
        blocks.append("GONE IN THIS MOMENT (the engine took them out of the scene; write "
                      "them going, never staying): " + "; ".join(
                          f'{p["name"]} ({p["ref"]}' + (f'; {p["what"]})' if p["what"]
                                                         else ")") for p in gone))
    if scene_now:
        blocks.append(scene_now.strip())
    if claim:
        blocks.append(claim.strip())
    if turn:
        blocks.append(turn.strip())
    blocks.append("PLAN:\n" + "\n".join(f'{i + 1}. "{s["key"]}": {s["say"]}'
                                        for i, s in enumerate(slots)))
    return [{"role": "system", "content": PLAN_SYSTEM + "\n\n" + scene},
            {"role": "user", "content": "\n\n".join(b for b in blocks if b)}]


# How an answer is said: one word from a closed set, which Ollama's grammar enforces (an
# enum held on 6 of 6 probes, 2026-10-03; `contains` and `prefixItems` did not), or "" for
# plain "says". It was free text, and of the 9 manners on the 2026-10-16 benches one was a
# second attribution ("the Korvu official says, their voice gravelly…", composed into
# "'…,' the master of the market says, the Korvu official says…") and four were actions
# ("grunting as they adjust a heavy crate"). What a speaker DOES belongs to the act slots;
# how they sound is this word.
MANNERS = ("", "flatly", "quietly", "curtly", "warmly", "wearily", "gruffly", "sharply",
           "slowly", "dryly", "carefully", "coldly", "kindly", "impatiently", "softly")


def _reply_ask(s: dict | None = None) -> str:
    allowed = [m for m in MANNERS if m not in ((s or {}).get("not_manner") or [])]
    return ('Reply with a JSON object: {"words": "...", "manner": "..."} — "words" being '
            'exactly what they say, in their own voice, without quote marks and without '
            'saying who says it; "manner" one word for how they say it, from: '
            + ", ".join(f'"{m}"' for m in allowed) + ".")


def slot_messages(plan: list[dict], slots: list[dict], i: int, written: list[str], *,
                  suggest: bool = False, redo: str = "") -> list[dict]:
    """The call for slot `i`: the plan, what is already written, and this slot alone."""
    so_far = " ".join(w for w in written if w)
    s = slots[i]
    # A full beat is asked for its length, not capped at it: on the first live probe,
    # "About 700 characters at most: three to five sentences" came back at 330.
    size = (f" About {s['max']} characters: four to six sentences, the act first and then "
            "what is here to see." if s.get("max") and s.get("full") else
            f" About {s['max']} characters at most: "
            + ("three to five sentences." if s.get("way") else
               "one to three sentences." if s.get("see") else "one or two sentences.")
            if s.get("max") else "")
    shape = (_reply_ask(s) if s["key"] == "reply"
             else 'Reply with a JSON object: {"text": "..."}.')
    if suggest:
        shape = shape.replace('Reply with a JSON object: {', 'Reply with a JSON object: {'
                              '"suggestions": ["...", "..."], ', 1) + (
            ' "suggestions" are two or three short things the player might do next.')
    ask = (plan[1]["content"]
           + ("\n\nWRITTEN SO FAR (do not repeat any of it; carry straight on from it):\n"
              + so_far if so_far else "")
           + (f"\n\n{s['knows_said']}" if s.get("knows_said") else "")
           + (f"\n\n{s['see']}" if s.get("see") else "")
           + f'\n\nNow write slot {i + 1}, "{s["key"]}", and only that slot: {s["say"]}'
           + size
           + (f"\n{_not_yet(slots, i)}" if _not_yet(slots, i) else "")
           + (f"\n\n{redo}" if redo else "")
           + "\n" + shape)
    return [plan[0], {"role": "user", "content": ask}]


def slot_schema(max_chars: int, *, suggest: bool = False, reply: bool = False,
                not_manner=()) -> dict:
    room = min(int(max_chars * GRAMMAR_ROOM) if max_chars else prompts.GRAMMAR_MAXLENGTH_CEILING,
               prompts.GRAMMAR_MAXLENGTH_CEILING)
    if reply:
        props: dict = {"words": {"type": "string", "maxLength": room},
                       "manner": {"type": "string",
                                  "enum": [m for m in MANNERS if m not in not_manner]}}
        required = ["words", "manner"]
    else:
        props = {"text": {"type": "string", "maxLength": room}}
        required = ["text"]
    if suggest:
        props["suggestions"] = {"type": "array", "items": {"type": "string"}}
    return {"type": "object", "properties": props, "required": required}


# Where the speaker is written into a composed reply, walked so no shape comes twice
# running (`narration.least_recently_used`). Playtest 2026-11-27: every reply was
# "'…,' X says <manner>." — 11 of her 31 beats and 23 of the owner's 55 ended on it,
# "gruffly" four times. Elmore Leonard's rule 4 is never an adverb on "said", so the
# manner rides on one shape in three, and the tag moves in front of the words on another.
TAG_AFTER, TAG_BEFORE, TAG_MANNER = range(3)
REPLY_TAG_KEY = "planned.reply_tag"


def reply_tag(engine) -> int:
    """The tag shape for this beat's reply (`TAG_*`), the one that has waited longest."""
    return narration_mod.least_recently_used(getattr(engine.scene, "said", None),
                                             REPLY_TAG_KEY, 3)


def compose_reply(slot: dict, words: str, manner: str) -> str:
    """The answer as a line of the page, its speaker written in by code (rough edge 2).

    The words are the model's; who says them is the engine's (`addressee`), named by the
    engine's own name, and the verb is "says". "Said" is the one dialogue verb that does
    not draw the eye (Elmore Leonard, "10 Rules of Writing", rule 3: never use a verb
    other than "said" to carry dialogue), and a fixed verb with one word from `MANNERS`
    means the composed line is grammatical whatever the model chose. A manner from outside
    the set (a hosted provider ignores the grammar) is left off.
    The speaker tag goes on, so the line is booked to them exactly as a tagged line is."""
    from . import speech

    words = " ".join(str(words or "").split()).strip()
    if words and speech.spans(words) == [(0, len(words))]:
        words = words[1:-1].strip()
    if not words:
        return ""
    tag = slot.get("tag", TAG_MANNER)
    who = narration_mod.definite(str(slot.get("speaker_name") or ""))
    if tag == TAG_BEFORE:
        if words[-1] in ",;:":
            words = words[:-1]
        if words[-1:] not in (".", "!", "?", "…"):
            words += "."
        return f"{who[:1].upper() + who[1:]} says, <say who={slot.get('speaker')} to=you>'{words}'</say>"
    if words[-1] == ".":
        words = words[:-1] + ","
    elif words[-1] not in ",!?…":
        words += ","
    manner = str(manner or "").strip().lower()
    manner = manner if tag == TAG_MANNER and manner in MANNERS and manner not in (
        slot.get("not_manner") or ()) else ""
    return (f"<say who={slot.get('speaker')} to=you>'{words}'</say> {who} says"
            + (f" {manner}" if manner else "") + ".")


# A reply as `compose_reply` writes it: the say tag, the quoted words, the speaker written in.
# Or as the slot holds it once its tags are lifted (`GMAgent._lift`, which every slot goes
# through): "'…,' the smuggler says." Without this the cut never matched a lifted reply of
# two sentences and the read-backs' cut left them standing (found 2026-11-17, #58's test).
_COMPOSED = re.compile(r"^(<say [^>]*>)?'(.*)'((?:</say>)?\s+\S.*)$", re.S)
# The same with the speaker in front (`TAG_BEFORE`): "Pipsen says, '…'".
_COMPOSED_BEFORE = re.compile(r"^(\S[^<]*? says, (?:<say [^>]*>)?)'(.*)'((?:</say>)?)$", re.S)


def cut_slot_sentence(text: str, said: str) -> str:
    """`text` without the sentence `said`, always in whole sentences: "" when nothing would
    be left, `text` unchanged when `said` is not one of its sentences.

    A reply is cut INSIDE its quoted words and composed again, its speaker kept. Measured on
    the 0.2.22 release check: the guild clerk's one-sentence reply was cut by the page's
    sentence cutter, which (on a blanked copy) took the attribution and left
    "'Then choose: … two gold and one silver,'." with nobody saying it; a reply of several
    sentences cut at its first lost the opening `<say>` and quote mark, and cut at its last
    lost the closing quote and the speaker. Code reading the composed line it wrote itself,
    never the model's English."""
    norm =" ".join(str(said or "").split())
    # A tag-before reply ends on its closing tag, which the splitter keeps as a "sentence".
    whole = [" ".join(x.split()) for x in narration_mod._sentences(text)
             if x.strip() != "</say>"]
    if norm not in whole:
        return text
    m = _COMPOSED.match(str(text or "").strip())
    before = _COMPOSED_BEFORE.match(str(text or "").strip()) if m is None else None
    m = m or before
    if m is None:
        cut = narration_mod._cut_sentences(text, [said]).strip()
        # What is left must be whole sentences: a piece that opens on a lowercase letter is
        # the tail of the sentence just cut, not a sentence of its own. Measured on the
        # rerun of 2026-11-05: "to his execution." stood as the whole act slot (gallows,
        # runs 1 and 4), where nothing left must mean the engine's own line stands in. Read
        # off the text's shape, never its words.
        cut = " ".join(x for x in narration_mod._sentences(cut)
                       if not x.lstrip("\"'“‘(")[:1].islower()).strip()
        return cut if narration_mod._sentences(narration_mod.unquoted(cut)) else ""
    head, words, tail = m.groups()
    head = head or ""
    parts = narration_mod._sentences(words)
    if len(parts) != len(whole):
        return text
    kept = [p for k, p in enumerate(parts) if k != whole.index(norm)]
    if not kept:
        return ""
    words = " ".join(kept).strip()
    if before is not None:
        return f"{head}'{words}'{tail}"
    if words[-1] == ".":
        words = words[:-1] + ","
    elif words[-1] not in ",!?…":
        words += ","
    return f"{head}'{words}'{tail}"


def copied_from(text: str, last_beat: str, n: int = COPY_RUN) -> list[str]:
    """The `n`-word runs `text` shares with `last_beat`, as phrases. Flaw (a)'s detector."""
    if not text or not last_beat:
        return []
    shared = narration_mod._ngrams(text, n) & narration_mod._ngrams(last_beat, n)
    return sorted(" ".join(g) for g in shared)


def _fit(text: str, max_chars: int) -> str:
    """A slot that ran past its share is cut back to its last whole sentence inside it,
    and is never cut mid-sentence: the first sentence stays whatever its length. The
    grammar ceiling is held above the share (`GRAMMAR_ROOM`) so it is never what ends the
    slot, and a hosted provider ignores the grammar altogether."""
    if not max_chars or len(text) <= max_chars * 1.15:
        return text
    kept, out = 0, []
    for s in narration_mod._sentences(text):
        if kept + len(s) > max_chars and out:
            break
        out.append(s)
        kept += len(s) + 1
    return " ".join(out)


def _folded(text: str) -> str:
    return " ".join(str(text or "").replace("’", "'").lower().split())


def misquoted(text: str, words: str) -> list[str]:
    """The quotations in a slot that are not the player's words as they said them: each
    span inside quote marks (`speech.spans`), its edge punctuation off, must stand in
    `words` letter for letter (case and spacing aside). Playtest 2026-11-16 #60: "You said
    the beast ate your crew" came back in quotes as "You mentioned the beast ate your crew",
    and "Where is this cargo of yours" as "Where is your cargo". Code comparing strings,
    never reading them. A slot that reports the words without quote marks is not judged."""
    from . import speech

    said = _folded(words)
    out = []
    for a, b in speech.spans(text):
        piece = _folded(text[a + 1:b - 1]).strip(" ,.;:!?\"'“”‘")
        if piece and piece not in said:
            out.append(text[a:b])
    return out


def echoed(text: str, typed: str) -> list[str]:
    """The sentences of a slot that put the player's own typed line in quote marks as if
    spoken, when nothing in the turn was speech (no `say`, no quote marks in what they
    typed). Playtest 2026-11-23 #175: "i finish the ramidreju", a deed the engine made
    nothing of, came back 'You lean over the fallen beast … "I finish the ramidreju."' —
    the command printed as a line of dialogue. AI Dungeon's Say mode quotes the player
    only when the player chose it; Inform's topics are "not meant to be printed out
    again" (WI 7.6). Code comparing strings: three words or more of the quotation, in the
    player's own order."""
    from . import speech

    if not typed or any(q in typed for q in "\"“”"):
        return []
    said = " " + " ".join(re.findall(r"[a-z0-9']+", _folded(typed))) + " "
    out = []
    for a, b in speech.spans(text):
        words = re.findall(r"[a-z0-9']+", _folded(text[a + 1:b - 1]))
        if len(words) >= 3 and f" {' '.join(words)} " in said:
            out.append(text[a:b])
    return [x for x in narration_mod._sentences(text) if any(q in x for q in out)]


# Speech verbs that say HOW a line was spoken, which is the player's to choose. Playtest
# 2026-11-17b #9: '"A room for the night, and a hot meal. What do I owe you?" I ask the
# barkeep' came back 'You look at the Korvu behind the bar and demand, "…"' — a polite
# question told as a demand. A closed list, matched only right before the player's own
# quotation (`speech.spans`), and only when the player did not use the verb themselves.
_LOADED_SPEECH = re.compile(
    r"\b(demand|order|command|snap|bark|growl|snarl|hiss|spit|shout|yell|bellow|roar|"
    r"plead|beg|insist|scream|sneer)(s|ed)?(,?\s*)$", re.I)


def plain_speech(text: str, typed: str) -> str:
    """`text` with a loaded verb right before a quotation put back to "say", or "ask" for
    a question, when the player's own line (`typed`) never used that verb."""
    from . import speech

    typed_words = set(re.findall(r"[a-z]+", _folded(typed)))
    out = str(text or "")
    for a, b in reversed(speech.spans(out)):
        m = _LOADED_SPEECH.search(out[:a])
        if not m or {m.group(1).lower(), m.group(1).lower() + (m.group(2) or "").lower()} \
                & typed_words:
            continue
        verb = "ask" if out[a:b].rstrip("\"'”’ ").endswith("?") else "say"
        verb = (verb + (m.group(2) or "").lower()).replace("sayed", "said")
        out = out[:m.start()] + verb + m.group(3) + out[a:]
    return out


def page_fault(text: str) -> str:
    """What the house's own page checks find wrong with one slot as written (rough edge 3):
    the schema bled into the prose, or a sentence the grammar or the model left unfinished
    (`narration.cut_schema_bleed`, `narration.ends_unfinished`). "" when it is whole."""
    _, bled = narration_mod.cut_schema_bleed(text)
    if bled:
        return f"Part of the reply's own JSON is in the prose ({bled[0][:40]!r})."
    if narration_mod.ends_unfinished(text):
        return "The last sentence stops before it is finished."
    return ""


# A quotation inside a second pair of quote marks, and nothing else inside them: the model
# put its double quotes round the tag the reply slot asked for (`<say …>'…'</say>`), and
# the page read "'Best? Provisions for the long haul…' " (live, 2026-10-10). Punctuation
# only, found by the one quotation scanner (`speech.spans`, never a second regex): the
# outer pair goes, the speech keeps its own.
def _unwrap_quotes(text: str) -> str:
    from . import speech

    out = str(text or "")
    for a, b in reversed(speech.spans(out)):
        inner = out[a + 1:b - 1].strip()
        if inner and speech.spans(inner) == [(0, len(inner))] and inner[0] != out[a]:
            out = out[:a] + inner + out[b:]
    return out


def write(engine, *, brief: str, outcomes, player_input: str, who: tuple,
          last_beat: str = "", last_plain: str = "", since=None, scene_now: str = "",
          pull=None, claim: str = "", lift=None, check=None,
          budget: int | None = None, reading=None, goal=None, job=None,
          faith=None, acting: str = "", manner: str = "", before: str = "",
          known=None, promise=None) -> Planned:
    """Plan the beat and write it slot by slot. `who` is (model, host, provider, key) —
    the prose role's, so a hosted narrator writes planned beats too. `last_beat` is the
    beat before as the model is shown it (speaker tags back on); `last_plain` the same
    beat as the page has it, for the copy check. `lift` takes a slot's speaker tags out
    (`GMAgent._lift`). `check(key, text)` returns what is wrong with a slot as written, or
    "": the slot is asked once more with that named (the house's shape — detect in code,
    repair only what was found), and kept either way, for the pipeline's backstops after.
    `budget` is the beat's length in characters (`budget_for` when None). `goal(matter,
    text)` reads back a slot carrying somebody else's matter (`_not_their_goal`); `job(
    speaker, text)` the reply of somebody who holds no work for the player
    (`_no_job_made_up`). `faith(text, tells)` reads the written beat against its own tells
    (`beat_verify.against_tells`), and a slot holding a sentence that cannot be true beside
    one is asked again with that tell named (`_tells_kept`).
    `known(speaker, text, facts)` reads a reply against what its speaker knows
    (`known_to`, `_knowledge_kept`), a `beat_verify.TellsRead`.
    `acting` makes it somebody else's turn in a fight, written from `turn_plan` (one slot a
    blow) with `turn_block` beside the plan; `manner` is a companion's (`companions.
    manner_line`), and `before` what is already on the page of this turn (a companion's
    wind-up), shown as written so far. No suggestions on such a turn: the player's own beat
    offers them.
    Raises `PlanFailed` (or the client's own error) when a core slot call fails or comes
    back empty: the caller hands the beat to the free narrator."""
    model, host, provider, key = who
    said = getattr(engine.scene, "said", None)
    built = (turn_plan(engine, outcomes, said) if acting else
             build_plan(engine, player_input, outcomes, pull=pull, last_beat=last_beat,
                        reading=reading))
    weight = "usual" if acting else beat_weight(engine, outcomes, built)
    if not acting and not way_slot(built, outcomes, engine):
        see_slot(built, brief, engine, weight, beat_kind(engine, outcomes, built), outcomes)
    if budget is None:
        budget = (BEAT_BUDGET_FULL if any(s.get("full") for s in built)
                  and not engine.scene.in_encounter else budget_for(engine))
    slots, dropped = allocate(built, budget)
    people = present(engine)
    plan = plan_messages(brief, slots, people, _place(engine), last_beat=last_beat,
                         since=since, scene_now=scene_now, claim=claim,
                         gone=gone(engine, outcomes),
                         turn=turn_block(engine, outcomes, acting, manner) if acting else "")
    out = Planned(text="", slots=[], messages=plan, model=model)
    if dropped:
        out.notes.append(f"over the {budget}-character budget: no {', '.join(dropped)} slot")
    try:
        _write_slots(out, plan, slots, who, last_plain or last_beat, lift, check, goal, job,
                     suggest=not acting and not player_dead(engine), before=before,
                     told=getattr(faith, "second", None) if faith is not None else None,
                     known=known, promise=promise,
                     came=getattr(faith, "came", None) if faith is not None else None)
    except Exception as exc:
        # The calls made before the failure, for the turn log beside the free beat.
        exc.calls = list(out.calls)
        raise
    _hold_to_budget(out, budget)
    if faith is not None:
        _tells_kept(out, who, faith, [getattr(o, "tell", "") for o in outcomes or []], lift,
                    refused=[getattr(o, "tell", "") for o in outcomes or []
                             if getattr(o, "status", "") == "refused"
                             and getattr(o, "tell", "")], outcomes=outcomes)
    out.text = " ".join(s["wrote"] for s in out.slots if s.get("wrote")).strip()
    if not out.text:
        raise PlanFailed("every slot came back empty")
    if isinstance(said, dict):
        met = [s["meets"] for s in out.slots if s.get("meets") and s.get("wrote")]
        if met:
            said[MET_KEY] = list(dict.fromkeys([*(said.get(MET_KEY) or ()), *met]))
    return out


def _not_padded(out: Planned, plan, slots, i, written, who, s: dict, text: str, data, *,
                final: bool, lift, core) -> tuple[str, object]:
    """A dressed slot's padding (`padded`): asked once more with the sentences named;
    what still pads after that is cut, never the slot's first sentence (the act)."""
    context = " ".join([plan[0]["content"], plan[1]["content"], *written])
    bad = padded(text, context)
    if not bad:
        return text, data
    named = " ".join(f'"{x}"' for x in bad[:3])
    text2, data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                        core=core,
                        redo=f"You wrote: {text!r}. These sentences say what no fact here "
                             f"holds: {named}. The engine keeps no weather (say only the "
                             "daylight you were given, if any), and a place's customs or "
                             "troubles are never a feeling in the air: show something there "
                             "is to see, hear or smell, or leave it out. Write it again from "
                             "the facts only.")
    # A re-ask that answers the redo instead of the scene is refused: on the v2 replay one
    # of 31 came back "The final prompt asks to ensure the description of the floor…".
    if text2 and not (_MACHINERY.search(text2) and not _MACHINERY.search(text)):
        text, data = text2, (data2 if final else data)
    still = padded(text, context)
    out.calls[-1]["note"] = "padding named" + (" - still there" if still else "")
    if still:
        sents = narration_mod._sentences(text)
        kept = [x for n, x in enumerate(sents) if n == 0 or x not in still]
        if kept != sents:
            text = " ".join(kept)
    out.notes.append(f'the "{s["key"]}" slot: padding {named} - asked again'
                     + (", cut" if still else ", fixed"))
    return text, data


def _prio(s: dict) -> int:
    return PRIORITY.get("fact" if s["key"].startswith("fact") else s["key"], 5)


def _hold_to_budget(out: Planned, budget: int) -> None:
    """Written over the budget by more than a tenth: the lowest-priority slots go whole,
    lowest first, until it fits or only the acts and the answer are left. Never a cut
    inside a slot — `_fit` already held each to its share at a sentence's end."""
    def total():
        return sum(len(s.get("wrote") or "") + 1 for s in out.slots)

    for s in sorted(out.slots, key=_prio, reverse=True):
        if total() <= budget * 1.1 or _prio(s) <= 1:
            break
        if s.get("wrote"):
            out.notes.append(f'over the {budget}-character budget once written: dropped '
                             f'the "{s["key"]}" slot')
            s["wrote"], s["dropped"] = "", True


def _settle(out: Planned, s: dict, text: str) -> None:
    """The slot as it stands, with the call whose answer stood (for a remake to re-ask)."""
    call = out.calls[-1] if out.calls else {}
    out.slots.append({**s, "wrote": text, "messages": call.get("messages") or [],
                      "reply": call.get("raw") or ""})


def _not_their_goal(out: Planned, plan, slots, i, written, who, s: dict, text: str, goal,
                    *, final: bool, lift, core: bool) -> str | None:
    """The slot as it may stand, or None to drop it: a matter that is not the player's
    (`s["not_own"]`, from `matter_slot`) read back by `goal(matter, text)` — the sentence
    that makes it the player's own goal, "" for none, None unanswered — and asked once more
    with that sentence named. Still there: a matter slot goes whole; the answer to the
    player (a core slot) loses only that sentence, and stands whole if it was nothing else.

    The owner's report of 2026-10-27, row 137: "You keep the goal of finding Tanna
    Ashbourne's lost Coldwood in mind as you scout the approach" — the slot was told the
    matter was open and nothing of whose it was; instructing it was half of the fix, and
    CLAUDE.md says an instruction alone does not hold, so the slot is read back."""
    matter = s["not_own"]
    said = goal(matter, text)
    if said is None:
        out.notes.append(f'the "{s["key"]}" slot: whose matter it makes {matter!r} was not '
                         f'answered — left as written')
        return text
    if not said:
        return text
    redo = (f"You wrote: {text!r}. The sentence {said!r} makes {matter!r} the player's own "
            f"goal, and it is not theirs: they have not taken it on. Write it again so it "
            f"is only somebody else's matter, seen or heard here, and nothing the player "
            f"seeks, pursues or keeps in mind.")
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=core, redo=redo)
    again = goal(matter, text2) if text2 else said
    out.calls[-1]["note"] = "not the player's goal, named" + (" — still there" if again else "")
    if text2 and again == "":
        out.notes.append(f'the "{s["key"]}" slot made {matter!r} the player\'s goal — asked '
                         f'again, fixed')
        return text2
    if not core:
        out.notes.append(f'the "{s["key"]}" slot made {matter!r} the player\'s goal twice: '
                         f'dropped')
        return None
    cut = cut_slot_sentence(text, said)
    if cut and cut != text:
        out.notes.append(f'the "{s["key"]}" slot made {matter!r} the player\'s goal twice: '
                         f'cut {said[:80]!r}')
        return cut.strip()
    out.notes.append(f'the "{s["key"]}" slot made {matter!r} the player\'s goal twice: left '
                     f'standing, nothing else in it')
    return text


def _matter_is_its_own(out: Planned, plan, slots, i, written, who, s: dict, text: str, *,
                       final: bool, lift) -> str | None:
    """The matter slot as it may stand: about its own matter, by that matter's identity words
    (`cards.identity_keys`, compared as `note_mentions` compares them), asked once more with
    the matter named, else dropped (the matter is never core). None when dropped.

    Measured twice on the 0.2.22 job-offer re-run: "I ask the clerk what the caravan job
    pays" with the open matter "A network of mapmakers, cartographers, and travelers who
    share knowledge…", and the matter slot wrote "The clerk's mutterings mention a caravan
    master departing at noon for Kalixiri, a journey of six days" and then "The clerk's
    ledger contains the details of a caravan bound for Kalixiri" — the job a third time, the
    matter not at all. The slot leans to whatever the beat is already about."""
    from rules import cards as cards_mod

    keys, about = list(s.get("keys") or ()), str(s.get("about") or "the matter")
    if cards_mod._identity_hits(keys, text):
        return text
    redo = (f"You wrote: {text!r}. That is not about {about}. Write one sentence about "
            f"{about} itself, as the slot asks, and about nothing else.")
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=False, redo=redo)
    ok = bool(text2) and bool(cards_mod._identity_hits(keys, text2))
    out.calls[-1]["note"] = "not its own matter, named" + ("" if ok else " — still not")
    if ok:
        out.notes.append('the "matter" slot wrote another matter — asked again, fixed')
        return text2
    out.notes.append(f'the "matter" slot wrote another matter twice: dropped '
                     f'({text[:80]!r})')
    return None


def _shown_faults(s: dict, text: str) -> tuple[list[str], list[str]]:
    """(the mood sentences, the runs repeated from an earlier showing) of one slot."""
    again = copied_from(text, " ".join(s.get("shown") or ())) if s.get("shows") else []
    written = shown_on_a_notice(text) if s.get("shows") else []
    return told_not_shown(text) + [x for x in written if x not in told_not_shown(text)], again


def _shown_not_told(out: Planned, plan, slots, i, written, who, s: dict, text: str,
                    data: dict, *, final: bool, lift, core: bool):
    """A slot that states a trouble as a mood (`told_not_shown`), or a town trouble's
    showing that repeats an earlier one (`Card.shown`), asked once more with the sentence
    named. Still there: the trouble's own slot is dropped (nothing on the page beats a
    mood on it, the owner's report of 2026-11-21); any other slot loses that sentence,
    or is dropped if it was nothing else and is not core. (None, data) when dropped."""
    mood, again = _shown_faults(s, text)
    if not mood and not again:
        return text, data
    if mood:
        redo = (f"You wrote: {text!r}. The sentence {mood[0]!r} says a trouble is in the "
                "air, or puts it on a notice or sign, instead of showing anything happen. "
                "Write it again with that sentence replaced by something the player sees "
                "or hears people doing right here, or left out.")
    else:
        redo = (f"You wrote: {text!r}. That was already shown here (" + "; ".join(
            f'"{x}"' for x in again[:3]) + "). Show a different thing, in new words.")
    text2, data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                        core=core and not s.get("shows"), redo=redo)
    mood2, again2 = _shown_faults(s, text2) if text2 else (["(nothing)"], [])
    out.calls[-1]["note"] = ("mood named" if mood else "showing repeated") + (
        " — still there" if (mood2 or again2) else "")
    if text2 and not mood2 and not again2:
        out.notes.append(f'the "{s["key"]}" slot: ' + ("a mood in the air" if mood else
                         "an earlier showing repeated") + " — asked again, fixed")
        return text2, (data2 if final else data)
    if s.get("shows"):
        out.notes.append(f'the "{s["key"]}" slot told the trouble instead of showing it '
                         f'twice: dropped ({text[:80]!r})')
        return None, data
    kept = narration_mod._cut_sentences(text, mood).strip()
    if narration_mod._sentences(kept):
        out.notes.append(f'the "{s["key"]}" slot: a mood in the air twice — cut '
                         f'{mood[0][:80]!r}')
        return kept, data
    if not core:
        out.notes.append(f'the "{s["key"]}" slot was only a mood in the air: dropped')
        return None, data
    out.notes.append(f'the "{s["key"]}" slot: a mood in the air twice — kept, it is the act')
    return text, data


def _name_words(names) -> list[str]:
    """The words a person here is told by: "a deckhand" -> deckhand, "the Korvu
    harbourmaster" -> korvu, harbourmaster. Our own names, never the page's English."""
    skip = {"the", "a", "an", "of", "and"}
    return sorted({w for n in names for w in re.findall(r"[a-z][a-z'-]{2,}", str(n).lower())
                   if w not in skip})


def _aside_is_theirs(out: Planned, plan, slots, i, written, who, s: dict, text: str, *,
                     final: bool, lift) -> str | None:
    """The aside as it may stand: about one of the people it was offered, by their own
    name words, asked once more with them named, else dropped (the aside is never core).

    E2 of the 2026-11-16 playtest (narration lane, live), and docs/narrator-guards.md's
    "not covered" of the same day: offered the deckhand on the Red Gull's deck, the slot
    wrote "The merchant continues to adjust the crates" — nobody of that name was aboard,
    and the seen-people ruling then makes whoever the page shows. The same shape as
    `_matter_is_its_own`."""
    from rules import cards as cards_mod

    keys = _name_words(s["names"])
    if not keys or cards_mod._identity_hits(keys, text):
        return text
    them = " or ".join(str(n) for n in s["names"])
    redo = (f"You wrote: {text!r}. Nobody of that description is here. Write the one "
            f"sentence about {them}, by that name, and about nobody else.")
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=False, redo=redo)
    ok = bool(text2) and bool(cards_mod._identity_hits(keys, text2))
    out.calls[-1]["note"] = "not one of the people here, named" + ("" if ok else " — still not")
    if ok:
        out.notes.append('the "aside" slot wrote somebody not here — asked again, fixed')
        return text2
    out.notes.append(f'the "aside" slot wrote somebody not here twice: dropped '
                     f'({text[:80]!r})')
    return None


def _no_job_made_up(out: Planned, plan, slots, i, written, who, s: dict, text: str, job,
                    *, final: bool, lift, core: bool) -> str:
    """The reply as it may stand, when its speaker holds no work for the player
    (`_holds_a_job`): read back by `job(speaker, text)` for the sentence that puts
    particular work to the player, and asked once more with it named. Still there: cut
    when the reply has anything else in it, else left standing and said so — an answer
    the player asked for is not taken off the page whole.

    The owner's report of 2026-10-27: at the hiring table the clerk's reply slot, told to
    answer "only from what THE SCENE says they know", made up an escort, a shipment, an
    outpost, paperwork and a caravan over five beats, and the player then tracked a caravan
    the engine never held (docs/known-matters.md §4)."""
    speaker = s["no_job"]
    held = str(s.get("holds") or "")
    # With real jobs held (rules/jobs.py), the reply is judged against them: work that is
    # not the engine's — another task, place, hour or sum — is made up all the same.
    ask_job = (lambda t: job(speaker, t, held)) if held else (lambda t: job(speaker, t))
    said = ask_job(text)
    if not said:
        if said is None:
            out.notes.append(f'the "{s["key"]}" slot: whether {speaker} made up work was '
                             f'not answered — left as written')
        return text
    redo = (f"You wrote: {text!r}. In {said!r}, {speaker} puts work to the player that "
            + (f"is not the work the engine holds from {speaker}, which is exactly this: "
               f"{held} Write it again with {speaker} saying only that of any work."
               if held else
               f"the engine does not hold: no task, cargo, place, start, papers or pay of "
               f"it exists. Write it again with {speaker} saying only what THE SCENE says "
               f"of any work, and nothing more particular."))
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=core, redo=redo)
    again = ask_job(text2) if text2 else said
    out.calls[-1]["note"] = "made-up work named" + (" — still there" if again else "")
    if text2 and again == "":
        out.notes.append(f'the "{s["key"]}" slot: {speaker} made up work — asked again, '
                         f'fixed')
        return text2
    cut = cut_slot_sentence(text, said)
    if cut and cut != text:
        out.notes.append(f'the "{s["key"]}" slot: {speaker} made up work twice — cut '
                         f'{said[:80]!r}')
        return cut.strip()
    out.notes.append(f'the "{s["key"]}" slot: {speaker} made up work twice — left standing, '
                     f'nothing else in it')
    return text


def _promise_keys(engine, ref: str, name: str) -> dict:
    """The reply slot's keys for the promise read (`_promise_kept`): the speaker, and what
    the engine would keep of a fight promised by them (`promises.terms_for`), else none."""
    from rules import promises

    actor = engine.scene.people.get(ref)
    if actor is None:
        return {}
    terms = promises.terms_for(engine, actor, promises.FIGHT)
    return {"promises": name, **({"keeps": terms} if terms else {})}


def _promise_kept(out: Planned, plan, slots, i, written, who, s: dict, text: str, promise,
                  *, final: bool, lift, core: bool) -> str:
    """A reply in which its speaker promises the player something later, rewritten into
    what the engine keeps (owner card 7, 2026-11-28): a fight from somebody who stages bouts
    becomes the engagement `promises.terms_for` names (recorded by the caller from
    `out.promised`), anything else an honest line that promises nothing. Read by
    `promise(speaker, text)` (`beat_verify.promised_sentence`); asked once with the sentence
    named and read again; still an unkeepable promise, that sentence is cut when the reply
    has anything else in it — the house's shape (`_no_job_made_up`).

    Playtest 2026-11-27, her turns 18 and 20: Pipsen the bookmaker said "I can certainly
    find you an opponent" and "I'll see what I can do", no system held either, and nobody
    ever came. The honest redo carries one line of the shape wanted: measured live on her
    save, the remake told only what not to do came back "If one comes looking for a fight,
    I'll tell them where to find you" — a second promise. Work is the job read's (`_no_job_made_up`), never rewritten twice."""
    from rules import promises

    speaker = s["promises"]
    read = promise(speaker, text)
    if read is None:
        out.notes.append(f'the "{s["key"]}" slot: whether {speaker} promised something '
                         f'later was not answered — left as written')
        return text
    said, about = read
    if not said or about == promises.WORK:
        return text
    terms = s.get("keeps") if about == promises.FIGHT else None
    if terms:
        redo = (f"You wrote: {text!r}. In {said!r}, {speaker} promises the player a fight. "
                f"What will happen is exactly this: {terms['said']} Write it again with "
                f"{speaker} promising only that, with that hour and that place, in their "
                f"own words.")
    else:
        redo = (f"You wrote: {text!r}. In {said!r}, {speaker} promises the player something "
                f"that will never happen: nobody will arrange it, ask around, send word or "
                f"come back about it. Write it again with {speaker} answering honestly, in "
                f"their own voice, from what they know and THE SCENE: what they can do for "
                f"the player now, or that they cannot. They may tell the player to come back "
                f"another day; they promise nothing they would do later. Like this: \"I've "
                f"nothing like that to give you. Try me another day.\"")
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=core, redo=redo)
    again = promise(speaker, text2) if text2 else None
    kept = again is not None and (not again[0] or (terms is not None
                                                   and again[1] == promises.FIGHT))
    out.calls[-1]["note"] = "a promise named" + ("" if kept else " — still there")
    if text2 and kept:
        if terms is not None and again[0]:
            out.promised.append({"ref": s["speaker"], "terms": terms})
        out.notes.append(f'the "{s["key"]}" slot: {speaker} promised {about} — asked again, '
                         + ("the engine keeps it" if terms is not None and again[0]
                            else "said honestly"))
        return text2
    cut = cut_slot_sentence(text, said)
    if cut and cut != text:
        out.notes.append(f'the "{s["key"]}" slot: {speaker} promised {about} twice — cut '
                         f'{said[:80]!r}')
        return cut.strip()
    out.notes.append(f'the "{s["key"]}" slot: {speaker} promised {about} twice — left '
                     f'standing, nothing else in it')
    return text


def _quoted_as_said(out: Planned, plan, slots, i, written, who, s: dict, text: str, *,
                    final: bool, lift, core: bool) -> str:
    """The slot that says the player's words, with every quotation in it theirs as typed
    (`misquoted`): asked once more with the words named; still wrong, the sentences holding
    the misquotation go, and the engine's own line (`engine_line`, which quotes a quotation
    exactly) stands in when nothing is left."""
    words = str(s["verbatim"])
    bad = misquoted(text, words)
    if not bad:
        return text
    redo = (f"You wrote: {text!r}. {bad[0]} is not what the player said. Their words were, "
            f"exactly: \"{words}\". Put their words in quote marks only exactly as they are "
            f"written there, every word the same, or tell them without quote marks.")
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=core, redo=redo)
    again = misquoted(text2, words) if text2 else bad
    out.calls[-1]["note"] = "misquoted the player, named" + (" — still" if again else "")
    if text2 and not again:
        out.notes.append(f'the "{s["key"]}" slot misquoted the player — asked again, fixed')
        return text2
    held = [x for x in narration_mod._sentences(text) if misquoted(x, words)]
    cut = narration_mod._cut_sentences(text, held).strip() if held else text
    if not narration_mod._sentences(narration_mod.unquoted(cut)):
        cut = engine_line(s.get("tells") or ())
    out.notes.append(f'the "{s["key"]}" slot misquoted the player twice — '
                     f'{"cut" if cut else "left"} {bad[0][:80]!r}')
    return cut or text


# Somebody the player's words are about, said by a closed word: he, she, they and their
# other forms. "you" is never one of them — it is the player's own word for the listener.
_THIRD_PERSON = re.compile(r"\b(?:he|him|his|himself|she|her|hers|herself|they|them|their|"
                           r"theirs|themselves)\b", re.I)


def _pronouns_kept(out: Planned, plan, slots, i, written, who, s: dict, text: str, *,
                   final: bool, lift, core: bool) -> str:
    """The slot that reports the player's words keeps the somebody those words are about.
    Playtest 2026-11-23 #223: "tell him that the way out is clear if he wishes to leave"
    (told "to the effect that the way out is clear is he wishes to leave") came back "you
    tell the scholar that the way out is clear and you wish to leave": the scholar's
    leaving made the player's. Turning indirect speech round is a hard task of its own
    (Lee et al. 2020, arXiv 2010.02600, built a 46,565-line dataset for "tell Bob I love
    him"). So code only compares closed words: the words name somebody by he/she/they,
    and the slot names nobody so. Asked once with it named; still lost, the engine's own
    line stands in, which keeps the words as said."""
    words = str(s.get("verbatim") or "")
    if not _THIRD_PERSON.search(words) or _THIRD_PERSON.search(text):
        return text
    them = _THIRD_PERSON.search(words).group(0)
    redo = (f"You wrote: {text!r}. The player's words were: \"{words}\". In them \"{them}\" is "
            "somebody other than the player, and your sentence made it the player. Tell "
            "their words with that person kept as they said it.")
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=core, redo=redo)
    again = not text2 or not _THIRD_PERSON.search(text2)
    out.calls[-1]["note"] = "lost who the words are about, named" + (" — still"
                                                                      if again else "")
    if not again:
        out.notes.append(f'the "{s["key"]}" slot turned "{them}" in the player’s words '
                         "into them — asked again, fixed")
        return text2
    line = engine_line(s.get("tells") or ())
    out.notes.append(f'the "{s["key"]}" slot turned "{them}" in the player’s words into '
                     f'them twice — the engine’s own line stands in')
    return line or text


def _knowledge_kept(out: Planned, plan, slots, i, written, who, s: dict, text: str, known,
                    *, final: bool, lift, core: bool) -> str:
    """The reply as it may stand beside what its speaker knows (`s["knows"]`, `known_to`):
    read back by `known(speaker, text, facts)` (`beat_verify.against_tells` with the
    speaker's facts as its premises), and asked once more with the sentence and the fact it
    breaks named. Still broken: that sentence is cut when the reply has anything else in
    it, else left standing and said so — the house's shape (`_no_job_made_up`).

    Playtest 2026-11-16 #58: the smuggler's notes said "hiding up with the cargo", and his
    answer was "The cargo's gone, lost to the beast's hunger"."""
    speaker = str(s.get("speaker_name") or "")
    read = known(speaker, text, s["knows"])
    if read is None or getattr(read, "error", ""):
        out.notes.append(f'the "{s["key"]}" slot: whether {speaker} kept to what they know '
                         f'was not answered — left as written')
        return text
    if not read.clashes:
        return text
    c = read.clashes[0]
    redo = (f"You wrote: {text!r}. In {c.sentence!r}, {speaker} says what cannot be true "
            f"beside what they know: {c.tell} Write it again with {speaker} answering from "
            f"that, in their own words.")
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=core, redo=redo)
    again = known(speaker, text2, s["knows"]) if text2 else None
    fixed = bool(text2) and again is not None and not getattr(again, "error", "") \
        and not again.clashes
    out.calls[-1]["note"] = "against what they know, named" + ("" if fixed
                                                               else " — still there")
    if fixed:
        out.notes.append(f'the "{s["key"]}" slot: {speaker} said what they know is not so '
                         f'— asked again, fixed')
        return text2
    cut = cut_slot_sentence(text, c.sentence)
    if cut and cut != text:
        out.notes.append(f'the "{s["key"]}" slot: {speaker} said what they know is not so '
                         f'twice — cut {c.sentence[:80]!r}')
        return cut.strip()
    out.notes.append(f'the "{s["key"]}" slot: {speaker} said what they know is not so twice '
                     f'— left standing, nothing else in it')
    return text


def _untold(s: dict, text: str, told) -> list[str] | None:
    """The slot's `must_tell` facts its text says nothing about, by the fact-first read
    (`beat_verify.second_on_tell`, `told(text, fact)`): None when a read went unanswered."""
    missing = []
    for fact in s.get("must_tell") or ():
        verdict = told(text, fact)
        if verdict is None:
            return None
        if verdict == "says nothing about it":
            missing.append(fact)
    return missing


def _all_told(out: Planned, plan, slots, i, written, who, s: dict, text: str, told, *,
              final: bool, lift) -> str:
    """A slot that must tell certain facts of its own act (`must_tell`: a declared fight's
    witnesses and warrant) read back for each, the fact first, and asked once more with the
    ones it left out named. The remake stands if it leaves fewer out; otherwise the first
    answer does. An omission is the one slip the tells check cannot see — a sentence that is
    missing contradicts nothing (docs/narration-faithfulness.md).

    Measured on the 2026-11-04 bench of the declared-fight shape: the warrant told on 5 of 6
    declared beats; the sixth wrote the witnesses "noting your defiance" and stopped."""
    missing = _untold(s, text, told)
    if not missing:
        if missing is None:
            out.notes.append(f'the "{s["key"]}" slot: whether it told its whole act was not '
                             f"answered — left as written")
        return text
    named = " ".join(f'"{m}"' for m in missing)
    redo = (f"You wrote: {text!r}. It leaves out what the engine decided: {named} Write it "
            f"again with every fact of THE MOMENT told, in order.")
    # Not core: a re-ask that fails keeps the first answer rather than failing the beat.
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=False, redo=redo)
    again = _untold(s, text2, told) if text2 else missing
    better = text2 and again is not None and len(again) < len(missing)
    out.calls[-1]["note"] = "untold fact named" + ("" if better and not again
                                                   else " — still untold")
    out.notes.append(f'the "{s["key"]}" slot left out {missing[0][:60]!r} — asked again, '
                     + ("told" if better and not again else
                        "told in part" if better else "still untold: first answer kept"))
    return text2 if better else text


def _came_out(out: Planned, plan, slots, i, written, who, s: dict, text: str, came, *,
              final: bool, lift) -> str:
    """An act slot read back for whether it says how the act came out (`came(text,
    result)`, `beat_verify.outcome_told`), and on "only the attempt" asked once more with the
    result named. The remake stands only when it is read as telling it; otherwise the first
    answer does — a false alarm costs one call, never a sentence.

    Playtest 2026-11-20, the owner: "I had another turn that tells me what I did without
    telling me how the world responded and asks again what do I do." An omission
    contradicts nothing, so the tells check never sees it (docs/research/
    2026-11-20-empty-turns.md)."""
    result = s["outcome"]
    told = came(text, result)
    if told is not False:
        if told is None:
            out.notes.append(f'the "{s["key"]}" slot: whether it said what came of it was '
                             f"not answered — left as written")
        return text
    redo = (f"You wrote: {text!r}. It shows only the attempt. Say what came of it, as the "
            f"engine decided: {result} Write it again with the outcome told.")
    text2, _data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                         core=False, redo=redo)
    fixed = bool(text2) and came(text2, result) is True
    out.calls[-1]["note"] = "outcome named" + ("" if fixed else " — still only the attempt")
    out.notes.append(f'the "{s["key"]}" slot showed only the attempt — asked again, '
                     + ("told" if fixed else "first answer kept"))
    return text2 if fixed else text


# A bracketed aside of an engine line: "(Escape Artist)", "(a combat manoeuvre)".
_BRACKETED = re.compile(r"\s*\([^()]*\)")


def tells_check_on() -> bool:
    """Whether the tells check runs (`_tells_kept`). Always, in the app: the owner's ruling
    of 2026-11-02 is "always on, with no Settings switch", so no house rule and no request
    can turn it off. `PATHFINDER_GM_TELLS_CHECK=0` turns it off for a bench's
    before-and-after run and for the suite (tests/conftest.py) — an environment variable
    the packaged app never sets."""
    import os

    env = os.environ.get("PATHFINDER_GM_TELLS_CHECK", "").strip()
    return not env or env not in ("0", "off", "false", "no")


def _same_deed(clash, slot: dict, outcomes) -> bool:
    """Whether a clash judges a slot's RESOLVED act against a REFUSED tell of the same
    deed — the refusal about the very body the slot's own resolved outcome was about
    (`Outcome.about`, refs, never words), and the refusal not the slot's own tell.

    Measured on the narration diagnosis bench (2026-11-04, mechanism 1): "skin the wolf and
    take its pelt" built a harvest and a refused take; the tells check read the harvest
    slot's true "you peel the wolf's pelt away" against "the wolf has no pelt to take",
    the remake could not agree with both, the engine's line stood in, and a backstop cut
    it. A refusal says what the refused op did not do; the resolved op beside it is the
    engine's word on what was done to that body. The act table folds that take now
    (`acts_to_ops._take_is_the_harvest`); this keeps any other pair like it from costing
    a true sentence. A sentence in the refused deed's own slot is still judged."""
    from . import beat_verify

    def premise(o) -> str:
        got = beat_verify.tell_premises([getattr(o, "tell", "")])
        return got[0] if got else ""

    mine = {str(t) for t in slot.get("tells") or ()}
    own = [o for o in outcomes or () if getattr(o, "tell", "") in mine]
    if any(premise(o) == clash.tell for o in own):
        return False
    resolved = {r for o in own if getattr(o, "status", "") != "refused"
                for r in (getattr(o, "about", ()) or ())}
    return any(getattr(o, "status", "") == "refused" and premise(o) == clash.tell
               and resolved & set(getattr(o, "about", ()) or ())
               for o in outcomes or ())


def _tells_kept(out: Planned, who, faith, tells, lift=None, refused=(),
                outcomes=()) -> None:
    """The extra step the owner asked for (2026-11-02: "perhaps a extra step in the
    preparation of the narration even if it adds a few seconds"): the beat as written, read
    sentence by sentence against its own tells (`faith`, `beat_verify.against_tells`: a
    closed verdict per sentence naming the tell and the clashing words, checked in code,
    then confirmed by a second read). Only a slot holding a confirmed clash is touched, and
    only it is asked again — its own kept call, the clashing sentence and the tell it breaks
    named — and the remade slot is read again. Still clashing, or the remake unread: the
    clashing sentences are cut; an act slot left with nothing gets the engine's own line
    (`narration.page_line`), any other slot goes.

    RARR's lesson (Gao et al. 2023): edit only where a disagreement was found, or an editor
    over-edits; every other slot's words stand exactly as written. One read on a clean beat.
    Measured on the slips of 2026-11-01 (docs/narration-faithfulness.md): "it remains on the
    tray" against the theft's tell, "You hold the six gold pieces" against the fine's, and
    "hanged at six in the evening" against "at first light".

    A clash with a REFUSED tell is named as a refusal in the remake ("the engine refused
    it: it did not happen"), and the remake is judged against the very tell it broke as
    well as read again whole (`faith.second`, the fact-first second read). Measured live
    on 2026-11-03: the refused "pays nothing more: the smith took the fee with the job"
    caught "You hand over the coins as agreed"; the remake, told only "the engine decided
    …", wrote "You agree to his price and pay the fee", and the whole re-read passed it."""
    from . import beat_verify

    refused_premises = set(beat_verify.tell_premises(refused))
    second = getattr(faith, "second", None)
    text = " ".join(s["wrote"] for s in out.slots if s.get("wrote")).strip()
    read = faith(text, tells)
    if not read.calls:
        return              # nothing to read against (no tells): nothing asked, nothing logged
    out.faith.append({"pass": "beat", **read.as_log()})
    if read.error:
        out.notes.append(f"the tells check was not answered ({read.error[:80]}): the beat "
                         f"stands as written")
        return
    if not read.clashes:
        return
    kept = [s for s in out.slots if s.get("wrote") and not s.get("dropped")]
    by_slot: dict[int, list] = {}
    for c in read.clashes:
        n = slot_of(c.sentence, kept)
        if n is None:
            out.notes.append(f"the tells check: {c.sentence[:80]!r} is no slot's: left")
            continue
        if _same_deed(c, kept[n], outcomes):
            out.notes.append(f"the tells check: {c.sentence[:80]!r} tells a resolved act; "
                             f"the refused tell beside it is the same deed's: left")
            continue
        by_slot.setdefault(n, []).append(c)
    for n, clashes in sorted(by_slot.items()):
        s = kept[n]
        before = s["wrote"]
        named = " ".join(
            (f"The sentence {c.sentence!r} says \"{c.words}\", and that did not happen: the "
             f"engine REFUSED it — \"{c.tell}\". Write nothing that has it happen."
             if c.tell in refused_premises else
             f"The sentence {c.sentence!r} says \"{c.words}\", and that cannot be "
             f"true: the engine decided \"{c.tell}\".") for c in clashes)
        redo = (f"You wrote: {before!r}. {named} Write this slot again so that every "
                f"sentence agrees with what the engine decided, and change nothing else.")
        msgs = [dict(m) for m in (s.get("messages") or [])]
        # The training record (`corrections.log_auto`): the slot's own call as it was
        # sent, its reply, and what came of the remake — a DPO pair when it passed.
        record = {"slot": s["key"], "prompt": [dict(m) for m in msgs],
                  "rejected": before, "rejected_raw": s.get("reply") or "",
                  "clashes": [c.as_log() for c in clashes], "remade": "",
                  "remade_raw": "", "passed": False, "stood": ""}
        text2, again, raw = "", None, ""
        if msgs:
            msgs[-1]["content"] += "\n\n" + redo
            started = time.monotonic()
            try:
                reply, data = call_slot(s, msgs, who)
                raw = reply.text
                text2 = realise(s, data, lift)
                out.calls.append({"key": s["key"], "messages": msgs, "raw": raw,
                                  "seconds": round(reply.seconds, 1),
                                  "model": reply.model or who[0],
                                  "note": "tells: remade with the tell named"})
            except Exception as exc:  # noqa: BLE001 — unremade: the cut below stands in
                if isinstance(exc, client.ModelStalled):
                    raise
                raw = raw or _raw_of(exc)
                out.calls.append({"key": s["key"], "messages": msgs, "raw": raw,
                                  "seconds": round(time.monotonic() - started, 1),
                                  "model": who[0],
                                  "note": f"tells: remake failed: {type(exc).__name__}"})
        # A remake that is not whole prose is no remake: measured on the bench's first run
        # (2026-11-02), a matter slot came back "… beyond the east crossing. (Note: This
        # matter remains as your objective." — the model talking to us, its bracket left
        # open. The page's own checks, and an unclosed bracket.
        broken = (page_fault(text2) or ("an unclosed bracket" if text2.count("(")
                                        != text2.count(")") else "")) if text2 else ""
        if broken:
            out.notes.append(f'the tells check: the "{s["key"]}" remake was not whole '
                             f"({broken}): not used")
            record["remade_broken"] = broken
        against: list[dict] = []
        if text2 and not broken:
            again = faith(text2, tells)
            out.faith.append({"pass": f"remade {s['key']}", **again.as_log()})
            if second is not None and not again.error and not again.clashes:
                # The remake against the tell it was remade for, sentence by sentence, the
                # fact first: the whole re-read can pass a remake that says the same thing
                # in new words.
                for sent in narration_mod._sentences(text2):
                    for c in clashes:
                        if sent.strip() and second(sent, c.tell) == "cannot both be true":
                            against.append({"sentence": sent, "tell": c.tell})
                out.faith.append({"pass": f"remade {s['key']} against its tell",
                                  "clashes": against})
        record.update(remade=text2, remade_raw=raw)
        if against:
            record["remade_against_tell"] = against
        if text2 and again is not None and not again.error and not again.clashes \
                and not against:
            s.update(wrote=text2, messages=msgs, reply=raw)
            record.update(passed=True, stood=text2)
            out.notes.append(f'the tells check: the "{s["key"]}" slot broke a tell '
                             f'({clashes[0].words[:60]!r}) — asked again, fixed')
        else:
            cut = before
            for c in clashes:
                cut = cut_slot_sentence(cut, c.sentence) or ""
                if not cut:
                    break
            if cut.strip():
                s["wrote"] = cut.strip()
                how = f"cut {clashes[0].sentence[:80]!r}"
            elif s["key"].startswith("fact"):
                # Nothing of the act left: the engine's own line, numbers off, stands in
                # (the read back's backstop shape; the groom makes the name "you"). Its
                # bracketed labels go: a skill or a manoeuvre named for the player's
                # choice is the table's, not the story's, and the un-namer took "(Escape
                # Artist)" for a person — "slip it (the stranger)" on 2 of 6 gallows runs
                # of the first-read-alone bench (2026-11-03).
                line = engine_line(s.get("tells") or [c.tell for c in clashes])
                retold = _retold(s, line, who, lift, faith, tells, out)
                s["wrote"] = retold or line
                how = ("the engine's line retold in its place" if retold
                       else "the engine's own line put in its place")
            else:
                s.update(wrote="", dropped=True)
                how = "dropped"
            record["stood"] = s["wrote"]
            out.notes.append(f'the tells check: the "{s["key"]}" slot broke a tell twice '
                             f'({clashes[0].words[:60]!r}) — {how}')
        out.remade.append(record)


RETELL_ASK = ("Write this as one or two sentences of story prose, second person for the "
              "player's character, present tense. Tell exactly this and nothing more, in "
              "the words of a story, not of the rules: no check, roll, rank or skill "
              "named.\n\n{line}")


def _retold(s: dict, line: str, who, lift, faith, tells, out: Planned) -> str:
    """The engine's line, asked for once more as prose — the narrow request, with the
    player's own words and the beat around it left out — and kept only when it is whole
    and the tells check finds nothing in it; else "" and the engine's line stands.

    Playtest 2026-11-15 #16: a slot broke a tell twice ("you grab the hooded lantern"
    beside "there is no lantern to take"), and its stand-in put the engine's own sentences
    on the page: "You cannot attempt sleight of hand untrained. Nothing is rolled." and, on
    the replay, "You make the stealth check. You are hidden, moving at half speed, until
    they attack or somebody finds them." Both remakes had failed on the player's line,
    which this ask does not carry."""
    if not line or not (s.get("messages") or []):
        return ""
    msgs = [dict(s["messages"][0]),
            {"role": "user", "content": RETELL_ASK.format(line=line)}]
    started = time.monotonic()
    try:
        reply, data = call_slot(s, msgs, who)
        text = realise(s, data, lift)
    except Exception as exc:  # noqa: BLE001 — unretold: the engine's line stands
        if isinstance(exc, client.ModelStalled):
            raise
        return ""
    out.calls.append({"key": s["key"], "messages": msgs, "raw": reply.text,
                      "seconds": round(time.monotonic() - started, 1),
                      "model": reply.model or who[0], "note": "tells: the engine's line retold"})
    if not text or page_fault(text) or text.count("(") != text.count(")"):
        return ""
    read = faith(text, tells)
    out.faith.append({"pass": f"retold {s['key']}", **read.as_log()})
    return "" if read.error or read.clashes else text


def engine_line(tells) -> str:
    """An act slot's tells as the engine's own page lines, numbers and bracketed labels off:
    what stands in for a slot when nothing of what it wrote can (the tells check's fallback,
    `agent.keep_act_slots`). Each tell's sentences stay whole and in the engine's third
    person; the groom's un-naming and second-person steps run over it as over everything
    else, so the player's name becomes "you" there, once, for every narrator. The XP line
    goes, as the tells check's own premises drop it (`beat_verify.tell_premises`): the
    replay of the rerun put "You gain 100 XP for the intimidate check." on a page.

    Each tell opens a sentence, so its first letter is a capital. The live check of
    2026-11-07: "I mutter "fool" and walk out" — a repair cut the whole of the provoke's
    slot, this line stood in for it at the head of the beat, and the page opened "the
    potboy cools: has no time for you." in lower case, because the tell begins with the
    potboy's name as the scene holds it ("the potboy"). Only the first letter of each
    tell: a capital after every full stop would make "Mira H. goes" "Mira H. Goes"."""
    from .beat_verify import _XP_LINE

    lines = (_without_the_roll(_XP_LINE.sub("", _BRACKETED.sub(
        "", narration_mod.page_line(t)))) for t in tells or () if t)
    return " ".join(_opens_a_sentence(" ".join(x.split())) for x in lines
                    if x.strip()).strip()


# The engine's own verdict sentence for a check or a save ("Vesna Kroll makes the
# intimidate check by 12.", "misses the perception check by 6.", "makes the stealth check,
# only just."): its template, read as the engine writes it, never the model's English.
_ROLL_SENTENCE = re.compile(r"[^.!?]*\b(?:makes?|miss(?:es)?) the [a-z ]+? (?:check|save)\b"
                            r"[^.!?]*[.!?]\s*")


def _without_the_roll(line: str) -> str:
    """The tell with its verdict sentence dropped when the rest still says what came of it.
    Playtest 2026-11-16 (the #5 replay, after the fix): a repair cut the yield's slot and
    the stand-in read "You make the intimidate check. The captain is shaken. …" on the
    page; the rest of the tell is the outcome. A tell that is only the verdict keeps it."""
    rest = _ROLL_SENTENCE.sub("", line or "")
    return rest if rest.strip() else line


def _opens_a_sentence(line: str) -> str:
    """The line with its first letter a capital, past any opening quotation mark."""
    for i, ch in enumerate(line):
        if ch.isalpha():
            return line[:i] + ch.upper() + line[i + 1:]
        if ch not in "\"'“‘([":
            return line
    return line


def _write_slots(out: Planned, plan, slots, who, last: str, lift, check=None,
                 goal=None, job=None, *, suggest: bool = True, before: str = "",
                 told=None, known=None, came=None, promise=None) -> None:
    # `before`: what this turn already put on the page ahead of the slots (a companion's
    # wind-up), shown to every slot as written so far and never written again.
    written: list[str] = [before.strip()] if before and before.strip() else []
    for i, s in enumerate(slots):
        final = suggest and i == len(slots) - 1
        core = _prio(s) <= 1
        text, data = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                          core=core)
        if not text:
            # Only a slot outside the core can come back empty and live: it is dropped.
            out.notes.append(f'the "{s["key"]}" slot came back empty: dropped')
            out.slots.append({**s, "wrote": "", "dropped": True})
            continue
        if s["key"] == "still":
            copied = copied_from(text, last)
            if copied:
                # Named, once: the words it took from the last beat. Then dropped, if it
                # takes them again — the slot changes nothing by definition.
                named = "; ".join(f'"{c}"' for c in copied[:4])
                text, data = _ask(out, plan, slots, i, written, who, lift=lift, core=False,
                                  redo=f"You wrote: {text!r}. It reuses words from the last "
                                       f"thing you wrote ({named}). Write it again in "
                                       f"entirely new words.")
                again = copied_from(text, last) if text else ["(nothing)"]
                out.calls[-1]["note"] = ("copy named" + (" — still copied, dropped"
                                                         if again else ""))
                if again:
                    out.notes.append(f"the still slot copied the last beat twice "
                                     f"({'; '.join(again[:3])}): dropped")
                    out.slots.append({**s, "wrote": "", "dropped": True})
                    continue
                out.notes.append("the still slot copied the last beat: asked again, "
                                 "in new words")
        # The page's own checks, on the slot as it is written (rough edge 3): asked once
        # more with the fault named; a slot outside the core that is still broken goes,
        # and a core slot is cut back to its last whole sentence.
        fault = page_fault(text)
        if fault:
            text2, data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                                core=core,
                                redo=f"You wrote: {text!r}. {fault} Write it again, whole.")
            again = page_fault(text2) if text2 else fault
            out.calls[-1]["note"] = "page fault named" + (" — still there" if again else "")
            if not again:
                text, data = text2, (data2 if final else data)
                out.notes.append(f'the "{s["key"]}" slot: {fault} — asked again, fixed')
            elif not core:
                out.notes.append(f'the "{s["key"]}" slot: {fault} — asked again, dropped')
                out.slots.append({**s, "wrote": "", "dropped": True})
                continue
            else:
                cut, _bled = narration_mod.cut_schema_bleed(text)
                cut, _gone = narration_mod.trim_unfinished(cut)
                text = cut or text
                out.notes.append(f'the "{s["key"]}" slot: {fault} — cut to whole sentences')
        if s["key"] != "reply":
            text, data = _shown_not_told(out, plan, slots, i, written, who, s, text, data,
                                         final=final, lift=lift, core=core)
            if text is None:
                out.slots.append({**s, "wrote": "", "dropped": True})
                continue
        if s.get("way"):
            # The travel act's repeats (`travel_repeats`): asked once more with them named,
            # then kept either way — a colour slot is never cut for a stale phrase.
            stale = travel_repeats(text, last)
            if stale:
                named = "; ".join(f'"{x}"' for x in stale[:4])
                text2, data2 = _ask(out, plan, slots, i, written, who, suggest=final,
                                    lift=lift, core=core,
                                    redo=f"You wrote: {text!r}. It repeats {named}, which "
                                         "the last beat or every travel beat already said. "
                                         "Write it again in fresh words and a different "
                                         "shape, from the same facts.")
                again = travel_repeats(text2, last) if text2 else stale
                out.calls[-1]["note"] = "travel repeat named" + (" - still there" if again
                                                                 else "")
                if text2 and len(again) < len(stale):
                    text, data = text2, (data2 if final else data)
                out.notes.append(f'the "{s["key"]}" slot: travel repeat {named} - asked '
                                 "again" + (", still there" if again else ", fixed"))
        if s.get("demo_words"):
            # The demonstration's own words (`see_slot`): asked once more with them named,
            # then kept with a note. On the bench this never reached a page (0 of 105).
            context = " ".join([plan[0]["content"], plan[1]["content"], *written])
            leaked = demo_leak(text, s["demo_words"], context)
            if leaked:
                named = ", ".join(f'"{w}"' for w in leaked)
                text2, data2 = _ask(out, plan, slots, i, written, who, suggest=final,
                                    lift=lift, core=core,
                                    redo=f"You wrote: {text!r}. The words {named} come from "
                                         "the example, not from this scene. Write it again "
                                         "from this scene's facts only.")
                again = demo_leak(text2, s["demo_words"], context) if text2 else leaked
                out.calls[-1]["note"] = "demo leak named" + (" - still there" if again
                                                             else "")
                if text2:
                    text, data = text2, (data2 if final else data)
                out.notes.append(f'the "{s["key"]}" slot: demo leak {named} - asked again'
                                 + (", still there" if again else ", fixed"))
            text, data = _not_padded(out, plan, slots, i, written, who, s, text, data,
                                     final=final, lift=lift, core=core)
        if s.get("verbatim"):
            text = _quoted_as_said(out, plan, slots, i, written, who, s, text,
                                   final=final, lift=lift, core=core)
            text = _pronouns_kept(out, plan, slots, i, written, who, s, text,
                                  final=final, lift=lift, core=core)
            plain = plain_speech(text, str(s.get("typed") or ""))
            if plain != text:
                out.notes.append(f'the "{s["key"]}" slot: how the player spoke is theirs — '
                                 f'the plain verb put back')
                text = plain
        elif s.get("echo"):
            held = echoed(text, str(s["echo"]))
            if held:
                # The deed's own sentences stay; the line printed as speech goes. A slot
                # that was nothing but the echo is asked once more with it named.
                kept = narration_mod._cut_sentences(text, held).strip()
                if not narration_mod._sentences(kept):
                    text2, data2 = _ask(
                        out, plan, slots, i, written, who, suggest=final, lift=lift,
                        core=core, redo=f"You wrote: {text!r}. {held[0]} puts the player's "
                                        "own words in quote marks as speech, and they did "
                                        "not speak: show what they do, with no quotation.")
                    out.calls[-1]["note"] = "echoed the player as speech, named"
                    kept = (narration_mod._cut_sentences(text2, echoed(text2, s["echo"]))
                            .strip() if text2 else "")
                    if kept and final:
                        data = data2
                if narration_mod._sentences(kept):
                    out.notes.append(f'the "{s["key"]}" slot printed the player’s line as '
                                     f'speech: cut {held[0][:80]!r}')
                    text = kept
        wrong = check(s["key"], text) if check is not None else ""
        if wrong:
            text2, data2 = _ask(out, plan, slots, i, written, who, suggest=final, lift=lift,
                                core=core,
                                redo=f"You wrote: {text!r}. {wrong} Write it again, fixed.")
            if text2:
                text, data = text2, (data2 if final else data)
            again = check(s["key"], text)
            out.calls[-1]["note"] = "fault named" + (" — still there" if again else "")
            out.notes.append(f'the "{s["key"]}" slot: {wrong} — asked again'
                             + (", still there" if again else ", fixed"))
        if s["key"] == "matter" and s.get("keys") and not s.get("shows"):
            # A trouble shown well shares no word with its title (a lock on the cistern,
            # for "Ongoing friction over water rights"): `_shown_not_told` reads that slot.
            text = _matter_is_its_own(out, plan, slots, i, written, who, s, text,
                                      final=final, lift=lift)
            if text is None:
                out.slots.append({**s, "wrote": "", "dropped": True})
                continue
        if s["key"] == "aside" and s.get("names"):
            text = _aside_is_theirs(out, plan, slots, i, written, who, s, text,
                                    final=final, lift=lift)
            if text is None:
                out.slots.append({**s, "wrote": "", "dropped": True})
                continue
        if s.get("no_job") and job is not None:
            text = _no_job_made_up(out, plan, slots, i, written, who, s, text, job,
                                   final=final, lift=lift, core=core)
        if s.get("promises") and promise is not None:
            text = _promise_kept(out, plan, slots, i, written, who, s, text, promise,
                                 final=final, lift=lift, core=core)
        if s.get("knows") and known is not None:
            text = _knowledge_kept(out, plan, slots, i, written, who, s, text, known,
                                   final=final, lift=lift, core=core)
        if s.get("must_tell") and told is not None:
            text = _all_told(out, plan, slots, i, written, who, s, text, told,
                             final=final, lift=lift)
        if s.get("outcome") and came is not None:
            text = _came_out(out, plan, slots, i, written, who, s, text, came,
                             final=final, lift=lift)
        if s.get("not_own") and goal is not None:
            text = _not_their_goal(out, plan, slots, i, written, who, s, text, goal,
                                   final=final, lift=lift, core=core)
            if text is None:
                out.slots.append({**s, "wrote": "", "dropped": True})
                continue
        # A sentence an earlier slot of this beat already wrote, word for word, goes: measured
        # on the 0.2.22 job-offer re-run, the step's slot and the say's slot (which carries
        # the player's "I walk up to the guild clerk and…") both wrote "You step forward,
        # closing the distance until you stand directly before the trestle table." A slot
        # with nothing else in it goes whole. Code comparing the beat with itself.
        before = {" ".join(x.lower().split()) for w in written
                  for x in narration_mod._sentences(w)}
        twice = [x for x in narration_mod._sentences(text)
                 if " ".join(x.lower().split()) in before]
        if twice:
            kept = narration_mod._cut_sentences(text, twice).strip()
            out.notes.append(f'the "{s["key"]}" slot repeated an earlier sentence: cut '
                             f'{twice[0][:80]!r}')
            if not narration_mod._sentences(kept):
                out.slots.append({**s, "wrote": "", "dropped": True})
                continue
            text = kept
        if final:
            from .agent import _suggestions

            out.suggestions = _suggestions(data)
        written.append(text)
        _settle(out, s, text)


def realise(s: dict, data: dict, lift=None) -> str:
    """A slot's reply as page text: the prose, or the composed answer (`compose_reply`);
    speaker tags lifted, fitted to the slot's share, doubled quote marks undone."""
    if s["key"] == "reply" and s.get("speaker"):
        text = compose_reply(s, data.get("words", ""), data.get("manner", ""))
    else:
        text = " ".join(str(data.get("text", "") or "").split())
    if lift is not None:
        text = lift(text)
    return _unwrap_quotes(_fit(text, s.get("max") or 0))


def call_slot(s: dict, messages: list[dict], who: tuple, *, suggest: bool = False):
    """One slot call: (reply, data). The one copy of the call, for a beat and a remake."""
    model, host, provider, key = who
    reply = client.chat(messages, model, host, as_json=True, think=False,
                        temperature=0.8,
                        num_predict=max(200, int((s.get("max") or 300) * GRAMMAR_ROOM) // 2
                                        + 120),
                        provider=provider, api_key=key,
                        schema=slot_schema(s.get("max") or 0, suggest=suggest,
                                           reply=s["key"] == "reply" and bool(s.get("speaker")),
                                           not_manner=s.get("not_manner") or ()))
    try:
        data = reply.json()
        if not isinstance(data, dict):
            raise ValueError(f"the reply is a {type(data).__name__}, not an object")
    except ValueError as exc:
        import logging

        logging.getLogger("pathfindergm").warning(
            'planned slot "%s": a malformed reply from %s (%s): %r', s.get("key"),
            getattr(reply, "model", "") or model, exc, str(reply.text or "")[:300])
        raise SlotMalformed(str(exc), reply) from exc
    return reply, data


def _raw_of(exc) -> str:
    """The reply a failed slot call still holds (`SlotMalformed`), or ""."""
    return str(getattr(getattr(exc, "reply", None), "text", "") or "")


def _ask(out: Planned, plan, slots, i, written, who, *, suggest: bool = False,
         redo: str = "", lift=None, core: bool = True) -> tuple[str, dict]:
    model = who[0]
    s = slots[i]
    messages = slot_messages(plan, slots, i, written, suggest=suggest, redo=redo)
    started = time.monotonic()
    reply = None
    try:
        reply, data = call_slot(s, messages, who, suggest=suggest)
    except Exception as exc:
        out.calls.append({"key": s["key"], "messages": messages,
                          "raw": getattr(reply, "text", "") or _raw_of(exc),
                          "seconds": round(time.monotonic() - started, 1), "model": model,
                          "note": f"failed: {type(exc).__name__}: {str(exc)[:160]}"})
        if isinstance(exc, client.ModelStalled):
            raise
        if not core:
            return "", {}
        raise PlanFailed(f'slot "{s["key"]}": {type(exc).__name__}: '
                         f"{str(exc)[:160]}") from exc
    text = realise(s, data, lift)
    if s.get("max") and not (s["key"] == "reply" and s.get("speaker")):
        # A cut is a repair, and logged as one: owner bug 2026-11-17 #4, the rat-king's
        # line was cut from the throne room's slot by `_fit` and nothing said so. A composed
        # reply is skipped: compose_reply books the line as said, and a second call booked
        # it twice.
        whole = realise({**s, "max": 0}, data, lift)
        if len(whole) > len(text):
            out.notes.append(f'the "{s["key"]}" slot ran past its {s["max"]} characters: '
                             f'cut {whole[len(text):].strip()[:80]!r}')
    out.calls.append({"key": s["key"], "messages": messages, "raw": reply.text,
                      "seconds": round(reply.seconds, 1), "model": reply.model or model,
                      "note": ""})
    if not text and core:
        raise PlanFailed(f'slot "{s["key"]}" came back empty')
    return text, data


# --- a remake of a planned beat (rough edge 5) ------------------------------------------

def _same(s: str) -> str:
    return " ".join(str(s or "").split())


def slot_of(sentence: str, slots: list[dict]) -> int | None:
    """Which kept slot wrote this sentence of the page: the slot whose text holds it, or —
    a sentence a backstop touched after — the one sharing the most of its words, if that
    is most of them. None for a sentence no slot wrote (the hand-back, a face line)."""
    want = _same(sentence)
    if not want:
        return None
    for n, s in enumerate(slots):
        if want in _same(s.get("wrote")):
            return n
    words = set(narration_mod._words(want))
    best, share = None, 0.0
    for n, s in enumerate(slots):
        mine = set(narration_mod._words(s.get("wrote") or ""))
        got = len(words & mine) / max(1, len(words))
        if got > share:
            best, share = n, got
    return best if share >= 0.6 else None


def kept_slots(entry: dict, lift=None) -> list[dict]:
    """The slots a planned beat was written from, as "That's wrong" kept them, each with
    its text. An input kept before the slot text was (0.2.16) gives it from the reply."""
    out = []
    for s in entry.get("slots") or []:
        if not isinstance(s, dict) or s.get("dropped"):
            continue
        s = dict(s)
        if not s.get("wrote"):
            try:
                raw = str(s.get("reply") or "")
                data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1]) if "{" in raw else {}
            except ValueError:
                data = {}
            s["wrote"] = realise(s, data, lift) if data else ""
        if s.get("wrote") and s.get("messages"):
            out.append(s)
    return out


def remake(page: str, entry: dict, picked: list[str], complaint: str, who: tuple,
           lift=None, now: dict | None = None) -> tuple[str, list[dict], float, dict]:
    """A planned beat the player marked wrong, remade the planned way: only the slots that
    wrote the sentences they picked are asked again — each its own kept call with the
    player's complaint added — and every other slot's sentences stay on the page exactly
    as they are. Nothing picked: every slot is asked again. Returns (text, the slot calls
    as made, seconds, every slot's text now). `now` is each slot's text as an earlier
    remake left it, so a second remake knows which slot wrote what. Measured 2026-10-15: the remake went through the whole-beat repair
    call and a three-sentence planned miss came back as four sentences of free prose."""
    slots = kept_slots(entry, lift)
    if not slots:
        raise PlanFailed("the beat's slots were not kept")
    for s in slots:
        if (now or {}).get(s["key"]):
            s["wrote"] = now[s["key"]]
    sentences = narration_mod._sentences(page)
    owner = [slot_of(x, slots) for x in sentences]
    marked = {_same(p) for p in picked or []}
    redo = sorted({owner[n] for n, x in enumerate(sentences)
                   if owner[n] is not None and any(m and m in _same(x) for m in marked)})
    if not marked or not redo:
        redo = list(range(len(slots)))
    calls, new, spent = [], {}, 0.0
    for n in redo:
        s = slots[n]
        msgs = [dict(m) for m in s["messages"]]
        msgs[-1]["content"] += (f"\n\nYou wrote: {s['wrote']!r}. {complaint} Write this "
                                f"slot again, fixed, keeping to what the engine decided.")
        started = time.monotonic()
        reply, data = call_slot(s, msgs, who)
        spent += time.monotonic() - started
        text = realise(s, data, lift)
        calls.append({"key": s["key"], "messages": msgs, "reply": reply.text,
                      "model": reply.model or who[0]})
        if not text:
            raise PlanFailed(f'the remade "{s["key"]}" slot came back empty')
        new[n] = text
    now = {s["key"]: new.get(n, s["wrote"]) for n, s in enumerate(slots)}
    if all(o is None for o in owner):
        # Nothing on the page is any slot's any more: what stands is the backstops' alone
        # (measured live 2026-10-16: a refused-move cut left "You are still at the market.
        # What do you do?"). The beat is the slots again, in order; the hand-back is the
        # caller's (`GMAgent.remake_planned`).
        return " ".join(now[s["key"]] for s in slots).strip(), calls, spent, now
    out, done = [], set()
    for x, n in zip(sentences, owner):
        if n in new:
            if n not in done:
                out.append(new[n])
                done.add(n)
            continue
        out.append(x)
    # A slot asked again whose sentences no longer stand on the page at all goes where its
    # order puts it: before the first sentence of a later slot, or else before the closing
    # question — never after it.
    for n in sorted(set(new) - done):
        later = next((k for k, x in enumerate(out)
                      if (owner[sentences.index(x)] if x in sentences else None) is not None
                      and owner[sentences.index(x)] > n), None)
        if later is not None:
            out.insert(later, new[n])
        elif out and out[-1].rstrip().endswith("?"):
            out.insert(len(out) - 1, new[n])
        else:
            out.append(new[n])
    return " ".join(x for x in out if x).strip(), calls, spent, now
