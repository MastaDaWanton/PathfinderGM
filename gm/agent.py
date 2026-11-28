"""The GM agent: the model-facing half of the intent protocol.

Two calls per mechanical turn and zero for a turn that is only talk. Call 1 is expensive
and carries the world; call 2 is handed a small packet of resolved facts and asked only to
say them well.

Everything the model produces is checked in code before it touches the engine.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar


from rules.intents import (Intent, IntentError, claims_held_by_hiding,
                          claims_the_engine_backs, cut_outcome_claims, cut_sentence,
                          find_outcome_claims)

from . import client, judgement, narration as narration_mod, prompts
from . import intimate as intimate_mod
from . import mentions as mentions_mod
from . import speech as speech_mod

if TYPE_CHECKING:   # an annotation name only: gm.checks loads every check module
    from .checks import BeatContext


def surfaces_a_stall(method):
    """A narrator's whole beat ends in `client.ModelStalled` when any model call inside it
    met a wedged Ollama, whatever that call did with the failure.

    Ponytail audit 2026-11-07, finding #6: a beat makes dozens of calls — the draft, its
    retries, a read-back per question, the second reads — and each catches its own failure
    on its own terms ("a failed read must never lose the turn"). A stall swallowed there
    left the player reading a half-groomed beat and never the restart sentence, and an
    unanswered second read answers yes (`beat_verify.ask`), so every later finding was
    cut. Re-raising at each site was rejected as the only shape here: it holds for the
    sites somebody remembered, and the next read-back added forgets it. The client
    remembers the stall (`client.stalled_since`), every later call to that host is refused
    in milliseconds, and the beat is given up here, once; the view renders the engine's
    own lines and says why (`play.views._finish`)."""
    import functools
    import time as _time

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        started = _time.monotonic()
        got = method(self, *args, **kwargs)
        stall = client.stalled_since(started, (getattr(self, "host", ""),
                                               getattr(self, "prose_host", "")))
        if stall is not None:
            raise stall
        return got
    return wrapper


@dataclass
class Attempt:
    """One model call, kept for the log. Play that cannot be audited cannot be
    debugged — and the world clock has to be legible for the same reason."""
    kind: str
    seconds: float
    model: str
    raw: str = ""
    note: str = ""


@dataclass
class TurnPlan:
    narration: str
    intents: list[Intent]
    # Two or three things the player might do. Offered, never enforced: the engine does
    # not read them and the player may type anything at all.
    suggestions: list[str] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)
    repairs: list[str] = field(default_factory=list)
    rejections: list[str] = field(default_factory=list)
    # A refusal only the PLAYER can fix, when one ended the turn before anything
    # resolved: {"text", "code", "fix"} (docs/fix-interfaces.md §2.6). The view answers
    # it as a 422 — no beat, no clock, no NPC turn. None on every other turn.
    refusal: dict | None = None
    # The question a held turn asks in the story instead (`acts_to_ops.offered`): the
    # view writes it as the GM's line and runs nothing. "" on every other turn.
    asked: str = ""

    @property
    def seconds(self) -> float:
        return sum(a.seconds for a in self.attempts)


# How long the prose call may wait, by who is being asked. The primary keeps
# `client.chat`'s generous default — a cold load is genuinely slow, and the first turn
# of a session pays it. The FALLBACK does not: measured 2026-09-17 on the first
# sixty-turn run after the narrator guards, the 12B prose call lost the scene, the turn
# was handed to the 4B fallback, and Ollama never answered it — no request line in its
# own log, no error — until the 600-second timeout returned. One turn, ten minutes, while
# the watcher's calls went through the same server the whole time: the hang was the
# model swap under VRAM pressure, not the queue. A rescue that has not arrived in two
# minutes is not a rescue; the floor line is better than the wait.
PRIMARY_TIMEOUT = 600

# The ops a declared entry is the player's character doing, which `_merge_declared` gives
# the PC as actor. The engine refuses these without one (`Engine._check_refs` for check,
# save, attack and move; `_check_cast` for cast). World ops (introduce, found, spawn) are
# not the character's and are left as the model wrote them.
_PLAYERS_OWN = ("check", "save", "attack", "move", "manoeuvre", "cast", "use_item",
                "use_ability")
FALLBACK_TIMEOUT = 120
# What one Continue press out of a fight puts on the clock (`_continue_plan`): a minute,
# ten rounds (CRB p.178). HOUSE: the ruling (2026-09-18) says time passes and names no
# length; a minute keeps a conversation's answer in the same breath.
CONTINUE_MINUTES = 1


# The opening of a cast tell: "Ted casts Cure Light Wounds (caster level 1; …)".
_CAST_TELL = re.compile(r"\bcasts ([A-Z][^(.,]*)")


class GMAgent:
    def __init__(self, world, engine, role: str = "narrator"):
        self.world = world
        self.engine = engine
        # From the settings page if the player has set one, from `settings.MODELS`
        # if they have not. Read per agent rather than at import, so changing a model
        # takes effect on the next turn instead of the next restart.
        from play import modelcfg

        cfg = modelcfg.for_role(role)
        self.model = cfg["model"]
        self.host = cfg["host"]
        self.provider = cfg.get("provider", "ollama")
        self.api_key = cfg.get("api_key", "")
        # Call 2 may run on a different model. It writes one or two sentences of prose
        # with no schema to satisfy, which is the half of the job a creative-writing tune
        # is good at and the half where its trouble with structured output cannot bite.
        # Falls back to the narrator, so a config that never heard of this still works.
        prose = modelcfg.for_role("prose") or cfg
        self.prose_model = prose.get("model", self.model)
        self.prose_host = prose.get("host", self.host)
        self.prose_provider = prose.get("provider", self.provider)
        self.prose_key = prose.get("api_key", "")
        # The sentences the pipeline appended to the last beat it produced (a death
        # line, a thread anchor) — ours, not the model's, and kept apart so they are
        # never shown back to it as its own prose.
        self.last_added: list[str] = []
        # Who said which line this turn, from the prose call's own `<say who=…>` tags
        # (`speech.lift`, docs/declared-not-guessed.md). Read by `views._finish` for the
        # hails and the names; reset when a turn is planned.
        self.last_said: list[dict] = []
        # This beat's verdict on the content rule (gm/intimate.py `decide`): set by
        # `narrate_turn`, read by the checks that must not mangle an intimate beat and by
        # the view's turn-log row. Reset when a turn is planned.
        self.intimate = None
        # Who each person-mention in the last groomed beat means (gm/mentions.py,
        # docs/who-the-prose-means.md), and one log row per groomed beat, drained into
        # the turn log by the view.
        self.attribution = None
        self.mention_rows: list[dict] = []
        # The deeds backstop's authored openings this turn (`_show_declared`): ours, so
        # marked added and never shown back to the model as its own (narrator-guards D4).
        self.deed_lines: list[str] = []
        # The experiment. Off by default and read per agent, so a run can be flipped
        # between turns without a restart — see `prompts.INTENTS_ONLY_EXTRA` for what is
        # being tested and why it is measured rather than argued about.
        # On by default since the player asked for it in as many words: "actors
        # should be at least partially created before I even receive prose back."
        # Call 1 plans ops only, the engine resolves them — spawns included — and
        # the one prose call writes the turn knowing what the dice did and who is
        # actually on the board. GM_INTENTS_FIRST=0 restores the old order.
        self.intents_first = (os.environ.get("GM_INTENTS_FIRST", "1").lower()
                              not in ("", "0", "false", "no"))

    def _undeclared_blows(self, text: str, messages: list, schema: dict, *,
                          shape: str = ""):
        """The prose has somebody strike at the player that the engine never rolled.

        Until 2026-09-25 this was a door: `attacked_by` read the blow out of the finished
        prose and `struck_first` opened a fight on it. Measured live on the provoke
        script the same day: the plan declared the real blows itself (the engine rolls a
        declared first blow before the prose now), and the one blow the door read was
        "He doesn't reach for a weapon, but he slams a heavy, calloused fist onto the
        bar" — a fight opened on a man hitting furniture. So what the regex finds is a
        claim the dice never made, and it gets the project's standing repair: one
        targeted rewrite naming the fix, and if that still strikes, the sentence goes.
        A misread now costs a rewrite, never a phantom fight.

        Returns (text, repair note or "", attempts).
        """
        from .narration import unquoted

        scene = self.engine.scene
        # With or without a striker the code can name: a blow thrown by somebody the
        # prose is only now describing — nobody the scene holds yet — is as undeclared
        # as one thrown by the man at the bar (found writing the test, 2026-09-25).
        struck = judgement.attacked_by(scene, text)
        if not struck:
            return text, "", []
        names = ", ".join(dict.fromkeys(
            scene.actors[r].name if r in scene.actors else "somebody"
            for r, _ in struck)) or "somebody"
        correction = (
            f"In this beat {names} strikes at the player, and nothing the engine decided "
            f"has anybody strike: no blow was rolled, so none was thrown and none landed. "
            f"Write the same beat again with {names} threatening, squaring up or "
            f"reaching — as close to violence as you like — but with no blow thrown at "
            f"the player. The same events otherwise."
            # The reply's shape, when the briefing these messages carry does not give it
            # (a planned beat's plan asks for one slot at a time).
            + (f" {shape}" if shape else ""))
        attempts = []
        try:
            again = client.chat(
                messages + [{"role": "assistant", "content": text},
                            {"role": "user", "content": correction}],
                self.prose_model, self.prose_host, as_json=True, think=False,
                temperature=0.7, num_predict=1400, provider=self.prose_provider,
                api_key=self.prose_key, schema=schema, timeout=FALLBACK_TIMEOUT)
            text2 = self._lift(str(again.json().get("narration", "")).strip())
            still = judgement.attacked_by(scene, text2)
            attempts.append(Attempt("prose", again.seconds, again.model, again.text,
                                    note="retry, undeclared blow named"
                                         + (" — still strikes" if still else "")))
            if text2 and not still and not narration_mod.reads_as_a_refusal(text2):
                return text2, f"an undeclared blow by {names}: rewritten without it", attempts
        except Exception as exc:  # noqa: BLE001 - a model call; recorded on attempts, the turn goes on
            attempts.append(Attempt("prose", 0.0, self.prose_model,
                                    note=f"blow retry failed: {str(exc)[:100]}"))
        # The backstop: the sentences that throw the blow are cut.
        gone = {" ".join(s.split()) for _, s in struck}
        kept = [p for p in re.split(r"(?<=[.!?])\s+", text)
                if " ".join(unquoted(p).split()) not in gone]
        cut = " ".join(kept).strip()
        if cut and cut != text:
            return cut, f"an undeclared blow by {names}: the sentence was cut", attempts
        return text, f"an undeclared blow by {names}: could not be removed", attempts

    def _ground_scenery(self, raw) -> None:
        """Ledger the narrated scenery this plan reaches for (gm/scenery.py), and note what
        was asked on the reading, which the turn log keeps. Off with the interpreter."""
        from . import interpret, scenery

        # Asked once a turn: the plan is retried up to five times, and the live check of
        # 2026-10-16 asked "shard" twice in one turn, the same "not here" both times.
        held = self.reading.get("scenery") if isinstance(self.reading, dict) else None
        asked = {str(r.get("thing")) for r in held or () if isinstance(r, dict)}
        rows = scenery.ground(raw, self.engine, list(getattr(self, "narrated", ()) or ()),
                              ask_fn=scenery.ask if interpret.ENABLED else None,
                              skip=asked)
        if rows and isinstance(self.reading, dict):
            self.reading.setdefault("scenery", []).extend(rows)

    def _undeclared_arrivals(self, text: str, messages: list, schema: dict, *,
                             shape: str = ""):
        """Mid-fight, the prose brings in people the engine never put on the board.

        Item 30 (2026-09-19): "a band of twelve raiders" arrived in the prose mid-battle
        and zero bodies went on the board; the fix then was to promote the prose's
        people into bodies. Ruled 2026-09-27, the prose makes no bodies — so a newcomer
        in a fight's prose is a claim nothing backs, and gets the standing repair: one
        rewrite naming the fix. Arrivals are the plan's or an NPC turn's `spawn`. Out of
        a fight, since the owner's ruling of 2026-10-01 ("if i can see them they should
        be in the scene as a fully made person"), the people a beat shows are given
        bodies after it (play/aftermath/seen_people.py); in a fight they still are not.

        Returns (text, repair note or "", attempts).
        """
        scene = self.engine.scene
        if not getattr(scene, "in_encounter", False):
            return text, "", []
        cast = list(scene.cast)
        try:
            newcomers = judgement.note_cast(scene, text, turn=0)
        finally:
            scene.cast = cast
        if not newcomers:
            return text, "", []
        who = ", ".join(newcomers)
        correction = (
            f"In this beat {who} {'arrives' if len(newcomers) == 1 else 'arrive'} in the "
            f"fight, and nothing the engine decided brought anybody new in: the people in "
            f"this fight are the ones already on the board. Write the same beat again "
            f"with only them — the same blows and events otherwise."
            + (f" {shape}" if shape else ""))
        attempts = []
        try:
            again = client.chat(
                messages + [{"role": "assistant", "content": text},
                            {"role": "user", "content": correction}],
                self.prose_model, self.prose_host, as_json=True, think=False,
                temperature=0.7, num_predict=1400, provider=self.prose_provider,
                api_key=self.prose_key, schema=schema, timeout=FALLBACK_TIMEOUT)
            text2 = self._lift(str(again.json().get("narration", "")).strip())
            cast = list(scene.cast)
            try:
                still = judgement.note_cast(scene, text2, turn=0)
            finally:
                scene.cast = cast
            attempts.append(Attempt("prose", again.seconds, again.model, again.text,
                                    note="retry, undeclared arrival named"
                                         + (f" — still brings in {', '.join(still)}"
                                            if still else "")))
            if text2 and not still and not narration_mod.reads_as_a_refusal(text2):
                return text2, f"undeclared arrivals in a fight ({who}): rewritten", attempts
        except Exception as exc:  # noqa: BLE001 - a model call; recorded on attempts, the turn goes on
            attempts.append(Attempt("prose", 0.0, self.prose_model,
                                    note=f"arrival retry failed: {str(exc)[:100]}"))
        return text, f"undeclared arrivals in a fight ({who}): could not be removed", attempts

    def _lift(self, text: str) -> str:
        """A reply's narration with its speaker tags taken out, and what they said kept.

        Every reader of a model's narration goes through here, the moment the reply is
        parsed: the tags must never reach a check, a rewrite or the page, and a tag the
        model wrote on any call — the examples teach it to all of them — is lifted the
        same way (`tests/test_speaker_tags.py` holds every reader to it).
        """
        scene = self.engine.scene
        people = {r: a for r, a in scene.actors.items() if not a.is_pc}
        names = {}
        for ref, a in people.items():
            for n in (getattr(a, "name", ""), getattr(a, "true_name", "")):
                n = str(n or "").strip().lower()
                if n:
                    names.setdefault(n, ref)
                    names.setdefault(re.sub(r"^(?:the|a|an)\s+", "", n), ref)
        clean, said = speech_mod.lift(text, refs=people, names=names)
        self.last_said.extend(said)
        return clean

    # --- Call 1 ---------------------------------------------------------------------

    def plan_turn(
        self, player_input: str, history: list[dict], location=None,
        recent_events=None, max_attempts: int = 5, previous_intents=None,
        recent_narration=None,
    ) -> TurnPlan:
        """
        Five attempts, not three. Measured across live turns: the model makes a
        *different* mistake each time rather than repeating one, so each rejection
        genuinely teaches it something and three was cutting it off mid-convergence. A
        warm attempt costs about 4s, so five is a worst case of ~20s — cheap against
        losing the turn.

        And then a different model. A live session hit a turn llama3.1 could not
        produce in any of its five shapes, and the player got a wall of red where the
        game should be. The last two slots on the schedule belong to the configured
        fallback model — a different tune makes different mistakes, which is the whole
        reason to have one — and it inherits the final rejection, so it starts warned
        rather than fresh.
        """
        self.last_said = []
        self.intimate = None
        # Where the party stood when the turn began, and the settlement, for the narrator
        # checks (gm/checks, `BeatContext.was_at`): a refused move is judged against the
        # place the turn started from, whatever the engine did afterwards.
        self._was_at = str(getattr(self.engine.scene, "at", "") or "")
        # And the clock, for the check that the page passes no time the engine did not
        # (gm/checks/time_kept.py).
        self._was_clock = getattr(self.engine.scene, "clock_minutes", None)
        self._location = location
        # Continue is a directive, never an utterance. The ruling (2026-09-18): "my
        # character should keep doing whatever he is doing and the scene should move
        # forward without any addition from me." So no plan is asked of the model at
        # all: the player's standing action holds (a legal delay in a fight; the NPC
        # loop then runs), the prose call is shown the standing action as a fact, and
        # the directive's own text never reaches the planner as the player's words —
        # measured before this, it came back as `say` of "in their own words…", `give`
        # of "scene on" three times, and `use_item potion_of_rest_01`.
        if player_input == prompts.CARRY_ON:
            return self._continue_plan()
        # Somebody the prose described and the player now turns to walks on with a body
        # first, so the plan can address them by ref. Since 2026-10-01 most of them
        # already have one — people a beat shows are embodied after it — so this is the
        # backstop for the ones it could not (a fight, a heard-of person met at last).
        # The player's sentence, read once into a checked frame (gm/interpret.py,
        # docs/the-interpreter.md): the readers below consult it before their regex, and
        # the planner is shown it. A reading that fails costs nothing but the reading —
        # the turn goes on exactly as it did before the interpreter existed.
        from . import acts_to_ops, interpret

        self.reading = None
        # A reading the turn budget already made of this line, cut to the deeds done now
        # (`interpret.hand_on`): the planner reads it, and the reader is not asked twice.
        handed = interpret.handed(player_input)
        if handed is not None:
            self.reading = handed
            if "error" not in handed:
                interpret.remember(player_input, handed)
        elif interpret.ENABLED:
            try:
                self.reading = interpret.interpret(player_input)
                interpret.remember(player_input, self.reading)
            except client.ModelStalled:
                # A wedged Ollama is not read past (ponytail audit #6): the planner would
                # only stall on it too, and the player is told to restart it now.
                raise
            except Exception as exc:  # noqa: BLE001 — never a reason to lose the turn
                self.reading = {"error": str(exc)[:200]}
        else:
            # Off (the test suite): a reading handed in through `interpret.remember` is
            # the turn's, so a test pins what the READING does with a sentence — the
            # retired regex readers' tests moved here (docs/structured-turn.md).
            self.reading = interpret.reading_of(player_input)
        # A failed reading is a missing one: the plan alone, never the retired regex
        # readers behind it. Measured 2026-10-03: 0 failed calls in 220 bench lines and
        # in every turn row of both owner saves, so the fallback is for an Ollama that
        # stopped between the reader's call and the planner's — and Rasa's CALM answers
        # its own failed command generation with a "cannot handle" pattern, not a
        # second parser.
        read_ok = (self.reading if isinstance(self.reading, dict)
                   and "error" not in self.reading else None)
        # A reading of nothing but a claim is asked what the claim is, with the whole line,
        # before anything is built from it: words said aloud — "I swear I never touched
        # her" — are talk, and the frame becomes the talk it is (`means.said_aloud`; round
        # 2, 2026-11-05: refused as a declaration on 7 of 7 runs of the trial denial).
        from . import means

        means.said_aloud(read_ok, player_input,
                         ask=means.claim_kind if interpret.ENABLED else None)
        # A sneak read beside a walk is asked whether it hides or only names the way
        # (`interpret.unhidden`, playtest 2026-11-16 #77).
        for span in interpret.unhidden(
                read_ok, ask=interpret.confirm_hiding if interpret.ENABLED else None):
            read_ok.setdefault("dropped", []).append(f"stealth {span!r}: a way to go")
        # A look over a seller's wares is a browse, the counter's to open (`interpret.
        # browsed`, playtest 2026-11-17b #29).
        # And in a settlement, a search for something to buy (playtest 2026-11-27 P57/P59).
        from rules import places as places_mod

        in_town = places_mod.setting_of(str(getattr(self.engine.scene, "at", "") or "")) == "in"
        for span in interpret.browsed(
                read_ok, ask=interpret.confirm_browse if interpret.ENABLED else None,
                in_town=in_town):
            read_ok.setdefault("dropped", []).append(f"look {span!r}: a browse, the counter's")
        # The act→op table (gm/acts_to_ops.py): one row per action of the reading.
        self.rows = acts_to_ops.table(read_ok, self.engine.scene,
                                      places=self.engine.places(), sentence=player_input,
                                      recent=getattr(self, "recent", ()),
                                      engine=self.engine)
        # A walk to a kind of place this settlement lacks, with one that serves for it:
        # the turn is held and the question asked, before any other model call (owner
        # ruling 2026-11-28, card 1; `acts_to_ops.offered`). The answer is the next
        # line's (`play/views._offer_answered`).
        held = acts_to_ops.offered(self.rows)
        if held:
            self.engine.scene.offered = {"asked": held["asked"], "place": held["place"],
                                         "sentence": player_input}
            if read_ok is not None:
                read_ok["table"] = [r.record() for r in self.rows]
            return TurnPlan(
                narration=held["question"],
                intents=self.engine.validate([{"op": "narrate_only",
                                               "because": "the walk is asked about first"}]),
                suggestions=[f"Yes, I go to {held['place']}.", "No."],
                repairs=[f"asked first: {held['question']}"], asked=held["question"])
        # Who a deed is done to, picked out by the engine: somebody here, somebody who
        # steps out of the crowd and is real from then on, or "which one?" asked in the
        # story (playtest 2026-11-27: "the person nearest to me" was Pipsen by default;
        # `acts_to_ops.picked_out`). Off with the reader.
        picked = acts_to_ops.picked_out(
            self.rows, read_ok, self.engine.scene, world=self.engine.world,
            shown=list(getattr(self, "narrated", ()) or ()), turn=getattr(self, "turn", 0),
            ask=interpret.confirm_picked if interpret.ENABLED else None)
        if picked and read_ok is not None:
            read_ok["picked"] = picked
        which = acts_to_ops.which_one(self.rows, read_ok)
        if which:
            if read_ok is not None:
                read_ok["table"] = [r.record() for r in self.rows]
            names = [narration_mod.definite(str(self.engine.scene.actors[r].name))
                     for r in which["refs"]]
            return TurnPlan(
                narration=which["question"],
                intents=self.engine.validate([{"op": "narrate_only",
                                               "because": "who is meant is asked first"}]),
                # The player's own line again with the one they mean in it, when the words
                # asked about are in it as typed; else "I mean …".
                suggestions=[player_input.replace(which["words"], n, 1)
                             if which["words"] and which["words"] in player_input
                             else f"I mean {n}." for n in names],
                repairs=[f"asked first: {which['question']}"], asked=which["question"])
        # The things a deed handles that nothing records ("light the lamp"), settled
        # before the plan: ledgered, or the row carries the printed answer
        # (gm/scenery.py `handled`, `acts_to_ops.things_not_here`). Off with the reader.
        from . import scenery

        settled = scenery.handled(read_ok, self.rows, self.engine,
                                  list(getattr(self, "narrated", ()) or ()),
                                  ask_fn=scenery.ask if interpret.ENABLED else None)
        if settled and isinstance(self.reading, dict):
            self.reading.setdefault("scenery", []).extend(settled)
        # A sale to somebody with no counter is asked again on its own before the engine
        # is committed to it (`acts_to_ops.confirm_sales`); off with the reader.
        held_back = acts_to_ops.confirm_sales(
            self.rows, read_ok, self.engine.scene, sentence=player_input,
            ask=interpret.confirm_sale if interpret.ENABLED else None)
        # A take from a person is asked, with the last beat in front of it, whether that
        # person offered it (`acts_to_ops.confirm_takes`): offered is handed over, anything
        # else is a take the engine marks stolen. Off with the reader.
        handed = acts_to_ops.confirm_takes(
            self.rows, read_ok, self.engine.scene, recent=getattr(self, "recent", ()),
            ask=interpret.confirm_take if interpret.ENABLED else None)
        # A deed aimed at somebody dying that is first aid is built whole, the patient
        # named (`acts_to_ops.first_aid`); asked of the reader only when the words did not
        # name the Heal skill.
        tended = acts_to_ops.first_aid(
            self.rows, read_ok, self.engine.scene,
            ask=interpret.confirm_first_aid if interpret.ENABLED else None)
        # A blow lands on a real person here — "the closest person", "a civilian", a
        # rampage — or the turn says there is nobody to strike (`acts_to_ops.victims`; the
        # owner, 2026-10-09). Who the words could mean is asked once, of the people
        # standing here; the nearest of them is the engine's answer.
        struck = acts_to_ops.victims(
            self.rows, read_ok, self.engine.scene,
            ask=interpret.confirm_victims if interpret.ENABLED else None)
        # And what it is struck with: the weapon the words name, or the turn says the
        # player is not carrying it (`acts_to_ops.weapons`).
        armed = acts_to_ops.weapons(self.rows, read_ok, self.engine.scene)
        # What a track is after, from the engine's people or one question of the reader
        # (`acts_to_ops.quarries`; the owner's report, 2026-10-27: a caravan nothing held).
        after = acts_to_ops.quarries(
            self.rows, read_ok, self.engine.scene, world=self.engine.world,
            ask=interpret.confirm_quarry if interpret.ENABLED else None)
        # And a quest the player knows of, taken up when their words to its giver agree
        # to it (`acts_to_ops.take_ups`; the planner proposed nothing live, 2026-10-27).
        took = acts_to_ops.take_ups(
            self.rows, read_ok, self.engine.scene,
            ask=interpret.confirm_take_up if interpret.ENABLED else None)
        # And the work an employer here holds (rules/jobs.py): offered, taken, turned down
        # or haggled over by what the player's words do (`acts_to_ops.jobs_spoken`; the
        # owner's answers of 2026-10-27).
        hired = acts_to_ops.jobs_spoken(
            self.rows, read_ok, self.engine.scene,
            ask=interpret.confirm_job if interpret.ENABLED else None)
        if read_ok is not None:
            if tended:
                read_ok["first_aid"] = tended
            if struck:
                read_ok["struck"] = struck
            if armed:
                read_ok["armed"] = armed
            if after:
                read_ok["quarries"] = after
            if took:
                read_ok["taken_up"] = took
            if hired:
                read_ok["jobs"] = hired
            read_ok["table"] = [r.record() for r in self.rows]
            if held_back:
                read_ok["sales_held_back"] = held_back
            if handed:
                read_ok["takes_handed"] = handed
        # Every deed the words declared moves a thing and not one of them can — "I sell
        # the crate" with no crate: the turn is the refusal, and no model is asked.
        stop = acts_to_ops.refusal(self.rows)
        if stop:
            return self._refused_plan({"text": stop, "code": "not_found", "fix": None},
                                      [], [f"the reading's table found nothing: {stop}"])
        # By what means (gm/means.py): every deed the reading says is done by a power, or
        # by no means an ordinary person has, is held against the sheet. A turn of nothing
        # but such deeds is the refusal, printed, and no model is asked — the owner's
        # "whatever you do must catch anything that is not within the players power"
        # (2026-10-05). A deed found by no name is put to one enum question over the
        # sheet's own list (`means.which_power`), so the asura's own wings still fly.
        # The bare claim's kind was asked once already (`means.said_aloud`): reused.
        asked_kind = (read_ok or {}).get("claim_kind")
        self.judged = means.judge(
            read_ok, self.engine.scene,
            ask=means.which_power if interpret.ENABLED else None,
            claim_ask=((lambda c: asked_kind or means.claim_kind(c, sentence=player_input))
                       if interpret.ENABLED else None))
        beyond = [j for j in self.judged if j.get("refused_name")]
        if read_ok is not None and self.judged:
            read_ok["means"] = [{k: j[k] for k in ("span", "means", "power", "held",
                                                   "refused_name") if j.get(k)}
                                for j in self.judged]
        if beyond and means.all_refused(read_ok, beyond):
            text = means.refusal_text(beyond, self.engine.scene)
            return self._refused_plan(
                {"text": text, "code": "beyond_means", "fix": None}, [],
                [f"the reading's deeds are beyond the character's means: "
                 f"{'; '.join(j['refused_name'] for j in beyond)}"])
        judgement.embody_sought(self.engine.scene, player_input, self.world)
        # The plan sees the situation cards — the GM's secret ones included — keyed
        # off the last few beats the view hands over (`self.recent`).
        brief = prompts.scene_brief(self.world, self.engine.scene, location, recent_events,
                                    here=self.engine.here(), known=self.engine.places(),
                                    recent=getattr(self, "recent", None), secret=True,
                                    turn=getattr(self, "turn", 0),
                                    reading=getattr(self, "reading", None),
                                    player_text=player_input)
        read = interpret.brief_lines(read_ok)
        if read:
            brief += "\n\n" + read
        # What the words named that the engine does not have, as fact: the planner says
        # so and makes nothing up (a give of a pint nobody carries is never minted).
        missing = acts_to_ops.unresolved(self.rows)
        if missing:
            brief += ("\n\nNOT HERE (fact — the turn says so, and nothing is made to fill "
                      "it): " + "; ".join(missing) + ".")
        stepped = [r.stepped for r in self.rows if r.stepped in self.engine.scene.actors]
        if stepped:
            # Made real this turn by the player's words (`acts_to_ops.picked_out`): the
            # prose shows them as the one the player singled out, never as a stranger
            # who walked up, and gives them no name the engine did not.
            brief += ("\n\nSINGLED OUT (fact — the engine made them real; they were "
                      "standing where the player looked, among the people here): "
                      + "; ".join(f"{self.engine.scene.actors[r].name} ({r})"
                                  for r in stepped) + ".")
        aimed = [(i["target"], self.engine.scene.actors[i["target"]].name)
                 for r in self.rows if r.act in acts_to_ops.VIOLENT_ACTS
                 for i in r.intents if i["target"] in self.engine.scene.actors]
        if aimed:
            # Who the blow lands on is settled before the plan (`acts_to_ops.victims`),
            # so the plan and the prose are told it as fact rather than left to pick.
            brief += ("\n\nTHE PLAYER'S BLOW (fact — the engine aims it; attack this ref, "
                      "bring nobody in): " + "; ".join(f"{n} ({r})" for r, n in aimed) + ".")
        if beyond:
            brief += ("\n\nBEYOND THEIR MEANS (fact — nothing on the sheet does it; no op "
                      "for it, the engine prints the refusal): "
                      + "; ".join(j["refused_name"] for j in beyond) + ".")
        # A fight is a different job, and gets a different prompt and a different floor.
        fighting = self.engine.scene.in_encounter
        build = (prompts.call_one_intents_only if self.intents_first
                 else prompts.call_one_messages)
        # What the budget had to leave out, so the turn log can say it. Ollama would
        # cut this prompt for us and tell nobody; `prompts.pack` cuts it in a stated
        # order and reports. A cut nobody records is the failure that ends here.
        self.packed: dict = {}
        base = build(brief, history, player_input, in_combat=fighting,
                     enemy=self._current_enemy(), report=self.packed,
                     ledger=getattr(self, "ledger", None),
                     # The budget is measured on the planner's own tokeniser
                     # (gm/window.py); a fallback model is held to it by client.chat.
                     model=self.model)
        messages = base

        attempts: list[Attempt] = []
        rejections: list[str] = []
        # What the player's own words already commit this turn to, read by asking the
        # injectors what they would add. Computed once: it depends on the player's text
        # and the scene, and neither moves between attempts.
        #
        # Since 2026-10-03 (docs/structured-turn.md) the reading is what declares: the
        # act→op table's op names, in the words' order. The declarers left in
        # `judgement.declared_ops` are the ones that read a CLOSED vocabulary the reading
        # does not — a spell's name against the catalogue, a jar against the satchel, a
        # skill — and each of their ops stands only where an act of the reading stands
        # behind it (`interpret.supported`). The goods declarers (`inject_goods`,
        # `inject_sale`, `declare_drop`, `declare_emptying`) are gone: the table builds
        # those ops whole (`acts_to_ops.apply`, below).
        attached = getattr(self, "attachments", ())
        check_skill = ""
        if read_ok is not None:
            detectors = judgement.declared_ops(player_input, self.engine.scene, self.world,
                                               attached=attached)
            by_reading = acts_to_ops.declared(self.rows)
            self.reading["ops"] = by_reading
            self.reading["built"] = acts_to_ops.built_ops(self.rows)
            self.reading["detectors"] = list(detectors)
            # The reading decides where the two disagree (`interpret.supported`); the
            # overruled op is kept on the record.
            check_skill = (judgement.declared_check_skill(player_input, self.engine.scene)
                           if "check" in detectors else "")
            # Words to an animal: the check is Handle Animal (or wild empathy), held so by
            # the act table off the animal's tags (`acts_to_ops._to_an_animal`).
            check_skill = next((r.skill for r in self.rows if r.skill), check_skill)
            declared, overruled = interpret.supported(detectors, self.reading,
                                                      check_skill=check_skill)
            self.reading["overruled"] = overruled
            # A held power the words reached for is the player's declaration as much as
            # an act of the table is: its refusal ("did not prepare Charm Person today")
            # is the player's to hear, never dropped as the plan's invention
            # (`means.backed_ops`).
            # Less what the table already built whole: a Heal skill named at somebody
            # dying is the table's first aid, never a second check asked of the model.
            built_here = set(acts_to_ops.built_ops(self.rows))
            declared = list(dict.fromkeys([*declared, *by_reading,
                                           *(op for op in means.backed_ops(self.judged)
                                             if op not in built_here)]))
        else:
            # No reading: the plan alone. Only a chip the player attached declares (a
            # spell or a place picked from a list is not English), so the words are read
            # by nobody but the planner — never by the retired regexes behind its back.
            declared = judgement.declared_ops("", self.engine.scene, self.world,
                                              attached=attached)
        if read_ok is not None:
            # Where the reading says the named place is the one the party stands in, no
            # walk is owed. Measured live 2026-09-27: at the market already, "I go to the
            # market and buy a coil of rope" had a detector require `travel`, and with a
            # travel's place held to the OTHER places here the model had to leave — it
            # walked to the merchants row.
            from rules import places as places_mod

            here_named = [a for a in self.reading.get("actions") or []
                          if a.get("act") in ("go", "leave") and a.get("place")
                          and interpret.acting(a)
                          and getattr(places_mod.find(self.engine.places(), a["place"]),
                                      "id", None) == self.engine.scene.at]
            if here_named and "travel" not in by_reading:
                declared = [op for op in declared if op != "travel"]
            # And no way down is owed where every move names a place already known.
            if "venture" in declared and "venture" not in by_reading and not \
                    interpret.ventures_somewhere_new(self.reading, self.engine.places()):
                declared = [op for op in declared if op != "venture"]
                self.reading.setdefault("overruled", []).append("venture")

        from play import modelcfg

        schedule = [(self.model, self.host, self.provider, self.api_key)] * max_attempts
        spare = modelcfg.for_role("fallback") or {}
        # The backup narrator is optional (the manual says "you can play perfectly well
        # without it"), and one that was never pulled is not a model to hand a turn to.
        # Measured 2026-10-03 (item 18): "handing the turn to richardyoung/qwen3-4b-…",
        # then a 404 reported as "cannot reach Ollama", on both lost turns. Asked of
        # Ollama's own list, cached (`client.has_model`), so it costs one cheap call a
        # minute at most; a hosted fallback is never second-guessed.
        missing_spare = ""
        if spare.get("model") and spare["model"] != self.model:
            spare_host = spare.get("host", self.host)
            spare_provider = spare.get("provider", "ollama")
            if client.has_model(spare["model"], spare_host, spare_provider) is False:
                missing_spare = spare["model"]
                client.say_missing_once(spare["model"], spare_host, role="fallback")
            else:
                schedule += [(spare["model"], spare_host, spare_provider,
                              spare.get("api_key", ""))] * 2
        last = len(schedule) - 1
        # The repeat guard spends ONE retry a turn (item 17). Measured: five attempts
        # of five came back as the same plan after being told, 76 s and 85 s, and then
        # the turn was lost anyway — a rejection that teaches nothing the first time
        # teaches nothing the fourth. CrewAI refuses a repeated call once; SWE-agent
        # salvages instead of retrying forever (docs/turn-pipeline-2026-10-03.md).
        repeat_told = False
        tried = 0
        # The reader's answers about a plan's `company` (`acts_to_ops.company_asked`), kept
        # across attempts: the same words about the same person are asked once a turn.
        company_answers: dict = {}

        # A model that could not be reached is not asked again this turn. Measured
        # 2026-09-25: a `ModelUnavailable` inside this loop — a timeout, Ollama restarting
        # under a loaded model — left the loop and aborted the turn, so the fallback model
        # this schedule exists to reach was never tried. Only when every model in it is
        # down does the player get the "start Ollama" answer.
        down: set[str] = set()
        for n, (model, host, provider, key) in enumerate(schedule):
            if model in down:
                continue
            if n == max_attempts:
                rejections.append(f"— handing the turn to {model}")
            # The shape the reply is *allowed* to have, built from this turn's situation
            # rather than fixed. In a fight the intent list may not be empty and
            # `narrate_only` is not among the choices, so the failure that cost this
            # project its whole combat loop — narrating a punch and proposing nothing —
            # is not a reply the sampler can produce. See `prompts.turn_schema`.
            try:
                # The rescue's own allowance, as the prose call has had since 2026-09-17
                # (FALLBACK_TIMEOUT): this loop was the copy left on client.chat's 600 s
                # cold-load default. Measured 2026-10-17 (shared Ollama, scratch data):
                # "richardyoung/qwen3-4b-… did not answer within 600s" on three degraded
                # turns, with the model INSTALLED (it is in /api/tags) — Ollama never
                # logged a load: the request queued behind the busy 12B the whole time.
                # Every load in this machine's Ollama log took 79 s at most (454 loads,
                # median 5.5 s, p95 27 s), so two minutes is a load and a reply; past it
                # the turn's own floor answers. A model NOT installed is never scheduled
                # (`client.has_model`, above).
                reply = client.chat(messages, model, host, as_json=True, think=False,
                                temperature=0.8 if n == 0 else 0.5,
                                provider=provider, api_key=key,
                                timeout=(FALLBACK_TIMEOUT if n >= max_attempts
                                         else PRIMARY_TIMEOUT),
                                schema=prompts.turn_schema(
                                    fighting=self.engine.scene.in_encounter,
                                    refs=tuple(self.engine.scene.actors),
                                    # No floor when the prose is not being asked for.
                                    # The schema enforces the minimum at the sampler, so
                                    # leaving it in place would make the empty narration
                                    # this mode requires unsamplable.
                                    min_chars=0 if self.intents_first else
                                    (narration_mod.MIN_COMBAT_CHARS
                                     if self.engine.scene.in_encounter
                                     else narration_mod.MIN_SCENE_CHARS),
                                    # Required up front rather than injected afterwards.
                                    # The injectors still run below as the backstop; this
                                    # gives the model first refusal, with the scene in
                                    # front of it, on choosing the item and the target.
                                    must_contain=tuple(declared),
                                    # A declared travel chooses among the places that
                                    # exist here, by name, and invents none — the list
                                    # is the interpreter's to widen (the ground outside
                                    # the walls, Lane B), so it is asked for there.
                                    places=interpret.travel_choices(
                                        self.reading if isinstance(self.reading, dict)
                                        and "error" not in self.reading else None,
                                        self.engine.scene, self.engine.places(),
                                        location),
                                    # A declared cast's aim chooses among the aims that
                                    # exist here (`areas.legal_aims`) — the people, the
                                    # caster, the features and props, and for a cone or
                                    # a line the map's axes.
                                    aims=self._cast_aims(player_input)
                                    if "cast" in declared else (),
                                    skill=check_skill if "check" in declared else "",
                                    # Who may `say` here: the player, and a companion
                                    # out of a fight (`judgement.no_npc_lines`).
                                    speakers=self._speakers()))
            except client.ModelUnavailable as exc:
                down.add(model)
                # A wedged Ollama is wedged for every model it serves: the backup on the
                # same host would only stall again, another two minutes of the player's
                # turn (`client.ModelStalled`, measured 2026-10-03).
                if isinstance(exc, client.ModelStalled):
                    down |= {m for m, h, *_ in schedule if h == host}
                rejections.append(f"attempt {n + 1}: {exc}"
                                  if isinstance(exc, client.ModelNotInstalled)
                                  else f"attempt {n + 1}: {model} could not be reached: "
                                       f"{exc}")
                if all(m in down for m, *_ in schedule):
                    raise
                continue
            attempts.append(Attempt("plan", reply.seconds, reply.model, reply.text))
            tried += 1
            # What `own_words_only` changed on this attempt, for the turn log.
            own_words: list[str] = []

            try:
                data = reply.json()
            except ValueError as exc:
                rejections.append(f"attempt {n + 1}: {exc}")
                messages = _with_correction(base, reply.text, str(exc))
                continue

            narration = self._lift(str(data.get("narration", "")).strip())
            try:
                # Checks 1, 2 and 3. A malformed intent has no repairable content, so
                # these are hard rejections that regenerate — but the rejection text
                # names the legal refs and vocabularies, which turns a blind retry into
                # a repair.
                #
                # The target is filled in *before* validation, because the engine refuses
                # an untargeted attack with a `legality` error and legality errors
                # regenerate rather than repair: five attempts, then the turn is gone.
                #
                # The lone-candidate fill, then the survival injection, which appends
                # `rest`, `eat` and `drink` for the sleep and meals both models narrate
                # and neither ever proposes, worked example notwithstanding.
                #
                # An attack's target is RESOLVED against the people here, never minted
                # from the player's words. The misaim repair that stood first in this list
                # (2026-08-22, the winged woman never made real) read the victim out of the
                # sentence with a regex and spawned whoever it found there; on 2026-10-08
                # it read "I attack the top of his skull" and spawned a thug called "top of
                # his skull", which joined the fight and killed the player. Its own case is
                # the beat reader's now: anybody the narration shows out of a fight is a
                # full actor at once (seen people are real, 2026-10-01), so the plan's
                # schema already offers her ref; in a fight nobody comes in on a turn's
                # words at all (`Engine.validate`, the fight rule).
                raw = data.get("intents")
                # The ops the player's words committed the turn to, which the schema asks
                # for as required keys because Ollama does not enforce `contains`
                # (`prompts.turn_schema`): merged in where the list left them out.
                # Never an op the reading overruled this turn: merged as the player's it
                # is an old intent renewed (#37, the way down planned on a walk out of
                # the sewers). Not every unrequested key: a recorded reply's `declared`
                # (tests/replay/plans) answers the schema of its own day.
                got = data.get("declared")
                refused = set((read_ok or {}).get("overruled") or ()) - set(declared)
                raw = self._merge_declared(
                    raw, ({op: body for op, body in got.items() if op not in refused}
                          if isinstance(got, dict) else got),
                    actor=getattr(self.engine.scene.pc(), "ref", ""))
                # A give to the player that the reading never asked for is conjuring.
                raw, conjured = interpret.drop_unread_gifts(
                    raw, self.reading if isinstance(self.reading, dict) else None)
                if conjured:
                    self.reading.setdefault("dropped_gifts", []).extend(conjured)
                # First, because everything downstream reads the shapes this
                # straightens: a target pocketed in params is invisible to the target
                # checks, and an invented param is a schema refusal five lines later.
                raw = judgement.split_plural_targets(raw)
                # An introduce placeholder nothing introduced (`attack new1`) is the
                # person the plan plainly meant, before anything fills a target or
                # opens a fight around it — or left for validation to refuse.
                raw = judgement.bind_placeholders(raw, player_input, self.engine.scene)
                # The player's own cast, jar or power with no actor written is theirs.
                raw = judgement.fill_missing_actor(raw, player_input, self.engine.scene)
                # In a fight a companion's turn is their own: an order the player gave
                # them reaches it there (gm/companions.py), never as their act on the
                # player's turn. Out of one, a companion the words are spoken TO answers
                # for themselves after the plan resolves (`views._companions_answer`).
                # Noted with the turn's other plan repairs.
                from . import companions as companions_mod

                raw = companions_mod.on_their_own_turn(
                    raw, self.engine.scene, notes=own_words,
                    addressed_refs=companions_mod.addressed(self.engine.scene,
                                                            player_input))
                # And nobody else's line: an NPC's answer is the reply slot's, after the
                # dice (playtest 2026-11-17b #14, #18, #22, #25). Before `inject_say`,
                # which stands aside for any say already in the list.
                raw = judgement.no_npc_lines(raw, player_input, self.engine.scene,
                                             notes=own_words)
                raw = judgement.repair_bare_spawns(raw, player_input,
                                                   judgement._pc_level(self.engine.scene))
                raw = judgement.normalize_attacks(raw, self.engine.scene) or raw
                # A thing thrown or swung is an improvised-weapon attack that names
                # the thing — before the target fill reads "the man" it was thrown
                # at, and before anything can dress the throw as a spell.
                raw = judgement.inject_improvised(raw, player_input, self.engine.scene)
                raw = judgement.fill_obvious_targets(raw, self.engine.scene)
                # The stat block a person the plan introduces walks on with, read off
                # their words the way the prose's people always were (`template_for`).
                raw = judgement.fill_introduce_templates(raw, self.engine.scene)
                # And the trade the player went looking for, on the one newcomer who
                # answers it (`acts_to_ops.trade_sought`).
                raw = acts_to_ops.trade_sought(raw, read_ok, notes=own_words)
                # A blow at a thing somebody holds is a blow at that somebody, and
                # a sunder asked for is a sunder: "I strike the weapon and sunder it"
                # died five times on "a sunder needs a target" and then spawned a
                # thug named "weapon" (2026-09-18).
                raw = judgement.aim_at_the_holder(raw, player_input,
                                                  self.engine.scene) or raw
                # Then the target held to the person the player is engaged with —
                # or handed back as a question when two are live and the player
                # named neither. The fight with the challenger that was resolved
                # against the stranger (2026-09-18) is this check's measurement.
                raw = judgement.check_the_target(raw, player_input, self.engine.scene,
                                                 recent=getattr(self, "recent", ())) or raw
                raw = judgement.redirect_attacks_off_corpses(
                    raw, player_input, self.engine.scene) or raw
                # Once the targets are settled: "I finish him" at a body on the floor is
                # 1e's coup de grâce, declared from the words rather than hoped for.
                raw = judgement.declare_coup_de_grace(raw, player_input,
                                                      self.engine.scene, reading=read_ok)
                raw = judgement.declare_repair(raw, player_input, self.engine.scene)
                raw = judgement.declare_name(raw, player_input, self.engine.scene)
                # Before survival: a drunk potion is the jar door, not a waterskin
                # sip, and never a number the model wrote.
                raw = judgement.declare_use_item(raw, player_input, self.engine.scene)
                # A nibble of a herb is the engine's `taste`, never a meal and never the
                # narrator's guess at what the leaf does (herbalism plan §8.2).
                raw = judgement.declare_taste(raw, player_input, self.engine.scene)
                raw = judgement.inject_survival(raw, player_input, self.engine.scene)
                # Things changing hands are the reading's (gm/acts_to_ops.py): the table's
                # take, drop, give, sell and offer, built whole, replace the plan's op for
                # the same thing — the words settle which way it goes and to whom — and a
                # plan op that moves a thing no act of the reading stands behind is
                # overruled. This is where five sentence readers stood until 2026-10-03
                # (`declare_emptying`, `declare_drop`, `inject_sale`, `inject_goods`, and
                # `inject_payment`'s "I pay her ten gold"); each was a regex taught one more
                # phrasing per live bug (docs/structured-turn.md).
                raw = acts_to_ops.apply(raw, self.rows, read_ok, self.engine.scene,
                                        notes=own_words)
                # A walk inside the place is the table's move, never a travel to the
                # place already stood in (`acts_to_ops.walk_in_place`, the gate 2026-11-11).
                raw = acts_to_ops.walk_in_place(raw, self.rows, read_ok, self.engine.scene,
                                                self.engine.places(), notes=own_words)
                # And somebody comes along only on the player's own word: a plan's
                # `company` no deed of the reading asks for is struck, never refused onto
                # the page ("Vyrnys remains unmoved…" on a job taken, the owner's save of
                # 2026-11-05, row 7). One closed question per deed, only when the plan
                # wrote one (`acts_to_ops.company_asked`).
                raw = acts_to_ops.company_asked(
                    raw, read_ok, self.engine.scene,
                    ask=interpret.confirm_company if interpret.ENABLED else None,
                    asked=company_answers, notes=own_words)
                # And a hire or a guard order the words made that the plan left out
                # (`acts_to_ops.orders_spoken`).
                raw = acts_to_ops.orders_spoken(
                    raw, read_ok, self.engine.scene,
                    ask=interpret.confirm_company if interpret.ENABLED else None,
                    asked=company_answers,
                    ask_what=interpret.confirm_guarded if interpret.ENABLED else None,
                    notes=own_words)
                # The model's own coin op as a give of a denomination, and its sell
                # pointed at the jar's id: the PLAN's shapes straightened, no words read.
                raw = judgement.inject_payment(raw, player_input, self.engine.scene)
                # A hire pays the engine's wage, never a coin the model added beside it.
                raw = acts_to_ops.wage_not_tipped(raw, self.engine.scene, notes=own_words)
                # The other ship, at sea: the order the words gave about her
                # (`acts_to_ops.sea_spoken`), one closed question per deed.
                raw = acts_to_ops.sea_spoken(
                    raw, read_ok, self.engine.scene,
                    ask=interpret.confirm_sea if interpret.ENABLED else None,
                    notes=own_words)
                # At a street brawl, fighting its winner or breaking it up
                # (`acts_to_ops.brawl_spoken`), one closed question per deed. Before the
                # arena's, whose question this one's `bout` then skips.
                raw = acts_to_ops.brawl_spoken(
                    raw, read_ok, self.engine.scene,
                    ask=interpret.confirm_brawl if interpret.ENABLED else None,
                    notes=own_words)
                # At an arena, the bout the words asked for (`acts_to_ops.bout_spoken`),
                # one closed question per deed.
                raw = acts_to_ops.bout_spoken(
                    raw, read_ok, self.engine.scene,
                    ask=interpret.confirm_bout if interpret.ENABLED else None,
                    places=self.engine.places(), notes=own_words, world=self.engine.world)
                # And aboard a ship the PC holds, her cruise the words gave
                # (`acts_to_ops.cruise_spoken`), one closed question per deed.
                raw = acts_to_ops.cruise_spoken(
                    raw, read_ok, self.engine.scene,
                    ask=interpret.confirm_cruise if interpret.ENABLED else None,
                    notes=own_words)
                # A journey the plan wrote with nowhere to go, given the place the reading's
                # journey names (`acts_to_ops.journey_named`).
                raw = acts_to_ops.journey_named(raw, read_ok, notes=own_words)
                # Somebody the walk leads along goes in its `with` (`acts_to_ops.led_along`).
                raw = acts_to_ops.led_along(raw, read_ok, self.engine.scene, notes=own_words)
                raw = judgement.resolve_sold_items(raw, self.engine.scene)
                raw = judgement.inject_ability(raw, player_input, self.engine.scene)
                # And its complement: a power the player named that nobody has is a
                # printed refusal, never the model's guess at what it does.
                raw = judgement.refuse_unknown_ability(raw, player_input,
                                                       self.engine.scene)
                # And its other complement: a power with no name at all. "I read his
                # mind" has nothing capitalised to look up, so it used to reach the
                # narrator as ordinary prose and get written as working.
                raw = judgement.refuse_unnamed_power(raw, player_input,
                                                     self.engine.scene)
                # And every deed the reading says is done by means the sheet does not
                # hold: the plan's guesses at it struck, the engine's ability door asked
                # in the player's words (gm/means.py). Its own door, not this regex's:
                # "I make the smith forget he saw me" matched no pattern above and was
                # planned as Diplomacy (2026-10-05).
                raw = means.strike(raw, self.judged, read_ok, self.engine.scene)
                # And every deed done by an ability the sheet DOES hold, through that
                # ability's own door: the plan's thrown "Blood Spike" struck for the
                # use_ability it was (playtest 2026-11-15 #31).
                raw = means.held_uses(raw, self.judged, read_ok, self.engine.scene)
                # And the thing summoned rather than the power claimed. The fiat
                # phrasings never reach here — `play/player_input.py` hands those back
                # before any model call — but "I summon a celestial dog" is a real
                # sentence from a summoner and an empty one from a rogue, and only the
                # sheet can tell them apart.
                raw = judgement.refuse_declared_creation(raw, player_input,
                                                         self.engine.scene)
                # And the thing CLAIMED rather than summoned: "I reveal my true form as
                # a divine being" is a Bluff the room rolls to see through. Before the
                # check injector, whose broad verbs would otherwise read it as
                # something else or nothing.
                # With the reading (item 5, 2026-09-30): a take, a pick-up or a plan's give
                # of the thing is acquisition, and the claim the prose was handed before
                # any reading existed is withdrawn when the reading says so.
                reading = self.reading if isinstance(self.reading, dict) else None
                raw = judgement.inject_false_claim(raw, player_input, self.engine.scene,
                                                   reading=reading)
                if getattr(self, "false_claim", "") and not judgement.false_claim(
                        player_input, self.engine.scene, reading=reading, plan=raw):
                    self.false_claim = ""
                # Before `inject_checks`: "I cast charm person on the guard" is a spell,
                # not a Diplomacy check, and the check injector's verbs are broad enough
                # to claim it.
                raw = judgement.inject_cast(raw, player_input, self.engine.scene,
                                            attached=getattr(self, "attachments", ()))
                # And when the plan already cast something: the spell the words name, at
                # everyone it was aimed at (live 2026-10-30, mass invisibility planned as
                # two magic missiles at the allies). A spell chip is its own declaration.
                if not judgement._attached_spell(getattr(self, "attachments", ())):
                    raw = judgement.the_named_spell(raw, player_input, self.engine.scene)
                # The plan's own cast with no aim written takes one from the player's
                # words where they ground it (G2): a name or a thing here, never a guess.
                raw = judgement.aim_the_cast(
                    raw, player_input, self.engine.scene,
                    self.reading if isinstance(self.reading, dict) else None)
                raw = judgement.the_players_spell_dice(raw, player_input, self.engine.scene)
                # Not where the reading overruled the check detector (`interpret.supported`):
                # the injector reads the same words, and put the check straight back.
                # Live replay of #32, 2026-11-16: "I climb back out of the crypt" was read
                # `go`, the declared check overruled, and a Climb rolled anyway.
                if "check" not in ((read_ok or {}).get("overruled") or ()):
                    raw = judgement.inject_checks(raw, player_input, self.engine.scene)
                # A sneak, a palm or a disguise is the player's to choose, this turn, in
                # this turn's words (`interpret.drop_unchosen_checks`, #37).
                raw, unchosen = interpret.drop_unchosen_checks(
                    raw, read_ok, getattr(self.engine.scene.pc(), "ref", "pc"))
                if unchosen:
                    own_words.append("dropped the plan's " + ", ".join(unchosen)
                                     + " check: this turn's words do not do it")
                # And a passive the plan "used" that the words never named (#1).
                raw = judgement.drop_unasked_passives(raw, declared, self.engine.scene)
                # A body searched is the loot, and only the loot: the check the words'
                # "search" just added, or the plan's own, goes (2026-11-04).
                raw = acts_to_ops.loot_is_the_search(
                    raw, self.reading if isinstance(self.reading, dict) else None,
                    self.engine.scene, notes=own_words)
                # After inject_checks so its product is covered too: a check with
                # neither dc nor opposed_by is refused by validation, and the "engine
                # default band" the old docstring promised never existed.
                raw = judgement.drop_premature_end(raw)
                raw = judgement.drop_stray_checks(raw, player_input)
                # Before the band fill: a Diplomacy check at a person is priced by
                # their attitude, never by a band (the clerk's DC 8, 2026-10-03).
                raw = judgement.aim_the_sway(raw, player_input, self.engine.scene)
                # And a Diplomacy at the keeper this turn commissions, wherever it came
                # from (the plan's, or `inject_checks`'s from the words), is the
                # commission's own haggle, never a second roll beside it.
                raw = acts_to_ops.fold_price_talk(raw, own_words)
                # And a hand-over to the watch while a fine is to come is the fine, which
                # the sentence takes itself (`acts_to_ops.fold_the_fine`): never a bribe.
                raw = acts_to_ops.fold_the_fine(raw, self.engine.scene, own_words)
                raw = judgement.fill_bare_checks(raw)
                raw = judgement.inject_travel(raw, player_input, self.engine.scene,
                                              self.world)
                # A place from the exits row is WHERE, as a spell chip is which spell:
                # held to the chip before the travel readers below can ask the player
                # again about a room their words named on the way out.
                raw = judgement.travel_to_the_attached(
                    raw, self.engine.scene, getattr(self, "attachments", ()))
                # A travel the model wrote with nowhere in it takes the place the
                # player named, so validation can find it or name "found it first".
                raw = judgement.fill_empty_travel(raw, player_input, self.engine.scene)
                # And a walk toward a thing in this room is no journey at all: a travel
                # or an undeclared found the words only aim across the room is dropped
                # here, before validation's "found it first" teaches the retry to mint a
                # place (playtest 2026-10-03 item 9: *the storage area*, *the smithy*).
                raw = judgement.keep_movement_in_the_scene(
                    raw, player_input, self.engine.scene,
                    known=tuple(self.engine.places()) + tuple(self.engine.open_ground()),
                    notes=own_words, reading=read_ok)
                # A departure that names the room the party is in is asked again with
                # the rooms that would have worked; raises into the correction path.
                raw = judgement.refuse_leaving_in_place(raw, player_input,
                                                        self.engine.scene, self.world,
                                                        reading=reading,
                                                        attached=getattr(self, "attachments", ()))
                # And a departure from a venture walks out of it, not deeper in.
                raw = judgement.out_of_the_venture(raw, self.engine.scene,
                                                   self.engine.places(), location,
                                                   reading=reading)
                # After travel, load-bearing: "go to the forest and forage" must move
                # first or the forage rolls the old ground's tables.
                # Not where the reading overruled it, as its twin below: playtest
                # 2026-11-27 P59, "search for a stall that sells food" was overruled
                # `forage` and this put it back — refused in the market, on her page. And
                # a reading with no `gather` in it said otherwise too (`_OP_NEEDS`): live on
                # fix/pt-intent, "search the stalls for breakfast", read as shopping, was
                # never a detector's to overrule and this still added the forage. A search
                # out of town still forages ("search the hillside for herbs").
                gathers = ("gather",) if in_town else ("gather", "search")
                if "forage" not in ((read_ok or {}).get("overruled") or ()) and (
                        read_ok is None or any(a.get("act") in gathers
                                               for a in read_ok.get("actions") or [])):
                    raw = judgement.inject_forage(raw, player_input, self.engine.scene)
                else:
                    # And the plan's own forage goes the same way: live on this branch,
                    # "search for a stall that sells food" read as shopping, the forage
                    # overruled, and the planner wrote one anyway ("the forage does not
                    # happen" on the page beside the walk to the market).
                    kept = [r for r in raw if not (isinstance(r, dict)
                                                   and str(r.get("op", "")).lower()
                                                   == "forage")]
                    if len(kept) != len(raw):
                        own_words.append("the plan's forage dropped: the reading has none")
                        raw = kept or [{"op": "narrate_only",
                                        "because": "no forage the words declared"}]
                # Not where the reading overruled it: live 2026-11-20, "I search the woods
                # for my lost silver locket" had the prospect overruled (the "silver" of
                # the locket is an ore word to `_GATHERS_ORE`), and this put it back — an
                # hour's dig and two chunks of lead ore for a locket.
                if "prospect" not in ((read_ok or {}).get("overruled") or ()):
                    raw = judgement.inject_prospect(raw, player_input, self.engine.scene)
                # A place somebody named and the player now goes to: founded under the
                # landmark the speaker gave, then walked into (rules/heard_places.py).
                # After the within-scene filter, so a walk across the room stays one.
                raw = judgement.go_to_heard_place(
                    raw, player_input, self.engine.scene,
                    known=tuple(self.engine.places()) + tuple(self.engine.open_ground()),
                    reading=read_ok)
                raw = judgement.inject_found(raw, player_input, self.engine.scene, self.world)
                # As the check injector: not where the reading overruled the venture
                # detector. Live replay of #37, 2026-11-16: in the sewers, "I climb out of
                # the sewers and walk to the great square" had the venture overruled, and
                # this put it back — and dropped the walk as "the same intent".
                if "venture" not in ((read_ok or {}).get("overruled") or ()):
                    raw = judgement.inject_venture(raw, player_input, self.engine.scene)
                raw = judgement.inject_wait(raw, player_input, self.engine.scene)
                # The waking time of a sleep is the reading's `time` slot, or none
                # (`acts_to_ops.timed_rests`): after every door that can add a rest.
                raw = acts_to_ops.timed_rests(raw, read_ok, notes=own_words)
                # And a wait's: the reading's time of day, in the clock's minutes.
                raw = acts_to_ops.timed_waits(raw, read_ok, self.engine.scene,
                                              notes=own_words)
                raw = judgement.bulk_give_is_a_loot(raw, self.engine.scene)
                raw = judgement.inject_loot(raw, player_input, self.engine.scene)
                # Last, and after the target fills: the blow the reading declared, on the
                # person the table found for it (`acts_to_ops.victims`) — the plan's own
                # blow aimed there, or the table's added — and nobody made to receive it.
                raw = judgement.inject_fight(raw, player_input, self.engine.scene,
                                             rows=self.rows, frame=read_ok,
                                             notes=own_words)
                # Somebody's house: the engine's knock, in place of a walk into a
                # place that is not one yet (docs/the-population.md, calling on people).
                # Breaking in first: "I break into her house" is not a knock.
                raw = judgement.inject_break_in(raw, player_input, self.engine.scene)
                raw = judgement.inject_call_on(raw, player_input, self.engine.scene)
                # A declared purchase is made on the counter's screen, which the turn
                # opens with the thing picked (play/views.py, `_trade_offer`).
                raw = judgement.strip_counter_buys(raw, player_input)
                # After every attack the turn will hold exists. What strikes is the
                # player's word — "I punch him" is the fist, not the rapier in hand —
                # and then, reading that weapon, to spare or to kill is theirs too; a
                # lethality the model chose for the PC on its own is struck (a -4
                # nobody asked for).
                raw = judgement.declare_unarmed(raw, player_input, self.engine.scene)
                # The weapon the reading named, on every blow of the player's: the plan's
                # pick, or the hand's default, never stands in for it (2026-10-16, "I draw
                # my dagger and stab the shopkeeper" swung the rapier). Before lethality,
                # which reads the weapon.
                raw = acts_to_ops.strike_with(raw, self.rows, self.engine.scene,
                                              notes=own_words)
                raw = judgement.declare_lethality(raw, player_input, self.engine.scene)
                raw = judgement.inject_company(raw, player_input,
                                               self.engine.scene, self.world)
                # Speech last, because it competes with nothing: "I tell the smith I
                # want the axe" is a sale AND a line of dialogue, and both belong in
                # the turn. Measured on the first live turn after the `say` op landed —
                # the schema asked for one, the model wrote prose instead, and the turn
                # resolved with no `say` at all, which is the whole failure the op
                # exists to end. Detect mechanically, repair with a targeted call.
                # Somebody looked for and not here yet is introduced, before the line
                # addressed to them (the schema already required it; this is the net).
                # Not beside an ask after (`acts_to_ops._ask_after`): the person asked
                # after is one the engine holds, and asking around is hours of canvassing,
                # not a line to somebody here. Live check of pt-askafter (2026-11-28,
                # row 831's words): the reading overruled the say detector, the ask after
                # answered "the inn", and `inject_say` still put "the location of his home
                # or his current location" in Shadow's mouth, which the page wrote as
                # "You mention your current location to those nearby".
                asking_after = any(isinstance(r, dict) and r.get("op") == "ask_after"
                                   for r in raw)
                if not asking_after:
                    raw = judgement.inject_introduce(raw, player_input, self.engine.scene,
                                                     self.world)
                # And never somebody the sentence only asks ABOUT, whoever wrote the
                # introduce: "I ask the nearest person about the girl who sells herbs"
                # introduced the herb seller and spoke to her (G3, 2026-09-29).
                raw = judgement.asked_about_not_addressed(raw, player_input,
                                                          self.engine.scene)
                # An insult aimed at somebody provokes them (rules/provocation.py) — not
                # words the reading says were said to nobody (`interpret.said_to_nobody`:
                # "I mutter "fool"" provoked the potboy, live check 2026-11-07).
                if not interpret.said_to_nobody(read_ok, self.engine.scene):
                    raw = judgement.inject_provoke(raw, player_input, self.engine.scene)
                if not (asking_after and "say" in ((read_ok or {}).get("overruled") or ())):
                    raw = judgement.inject_say(raw, player_input, self.engine.scene)
                by_then = interpret.scene_by_then(read_ok, self.engine.scene,
                                                  self.engine.places())
                # And the world's answer when the player looked for somebody who is not
                # here, stated whether or not the plan reached for them (item 29). Last,
                # because it reads the player's own sentence and competes with nothing.
                # Not on a cruise: what she seeks is ships, which the cruise meets
                # (playtest 2026-11-16 #9, "a merchant ship" looked up as a person).
                if not any(isinstance(r, dict) and r.get("op") == "sea"
                           and (r.get("params") or {}).get("do") == "cruise" for r in raw):
                    # Asked from where the line's own walk ends, when one comes first
                    # (`interpret.scene_by_then`, playtest 2026-11-16 #94).
                    raw = judgement.answer_the_absent(raw, player_input, by_then,
                                                      self.world)
                # And a walk to a place the engine cannot find, on a plan that moves
                # nobody, is the engine's printed answer — never a narrated nothing
                # (`acts_to_ops.nowhere_to_go`; the owner's 2026-11-05 save, row 69:
                # "Continue walking toward the quarters" → "You remain in the market").
                raw = acts_to_ops.nowhere_to_go(raw, self.rows, notes=own_words)
                # And a deed whose thing is not here or not carried says so on the page
                # (`acts_to_ops.things_not_here`), whatever else the plan does.
                raw = acts_to_ops.things_not_here(raw, self.rows, notes=own_words)
                # Last of all: a say in the player's character's mouth carries the
                # player's words or none (item 6) — after every injector that can add one.
                raw = judgement.own_words_only(
                    raw, player_input,
                    self.reading if isinstance(self.reading, dict) else None,
                    notes=own_words)
                # A walk no deed of the player's asked for is struck
                # (`acts_to_ops.unasked_travel`); a chip's place is the player's own ask.
                # Not in a fight, where a walk is a withdrawal and "I flee" may be read
                # as `other`: striking it there would hold the player in the fight.
                if not getattr(self, "attachments", ()) \
                        and not self.engine.scene.in_encounter:
                    raw = acts_to_ops.unasked_travel(
                        raw, read_ok, self.engine.scene, self.engine.places(),
                        notes=own_words)
                # And the line goes to whom the words name (`acts_to_ops.address_the_named`):
                # never the plan's pick of somebody else here.
                raw = acts_to_ops.address_the_named(raw, read_ok, self.engine.scene,
                                                    notes=own_words,
                                                    places=self.engine.places())
                # The ops the reading owes, in the order the words do them — after every
                # injector has appended its own, and before a chip's op is put where the
                # words put it (which then has the last word on order).
                if not getattr(self, "attachments", ()):
                    raw = acts_to_ops.order(raw, self.rows, read_ok)
                # And one walk to one place is walked once (`acts_to_ops.once_each_walk`).
                raw = acts_to_ops.once_each_walk(raw, notes=own_words)
                # And the attached spell or place put where the words do it, after
                # every injector above has appended its own (gm/sequence.py).
                raw = judgement.order_the_attached(
                    raw, player_input, self.engine.scene,
                    getattr(self, "attachments", ()))
                # A deed in the player's line that ends the talk takes their leave first,
                # in its place in the line (ruling 2026-10-17, docs/conversation.md).
                raw = judgement.leave_before_leaving(
                    raw, player_input, self.engine.scene, read_ok, notes=own_words,
                    walked_off=any(r.act == "go" and r.nowhere for r in self.rows))
                # And no placeholder reaches validation with nobody behind it: bound to
                # the one person meant, or its slot emptied, or its op dropped — never
                # five refusals and a narrated nothing (2026-10-16, `settle_placeholders`).
                # The player's own deed aimed at nobody gets the first attempt's retry.
                raw = judgement.settle_placeholders(
                    raw, player_input, self.engine.scene, read_ok, notes=own_words,
                    hold_players=n == 0)
                # A walk the settle left with nowhere to go, given the place the reading's
                # walk names (`acts_to_ops.travel_named`).
                raw = acts_to_ops.travel_named(raw, read_ok, self.engine.places(),
                                               notes=own_words)
                # And a search the settle left as nothing is the search of here, never a
                # narrated attempt with no answer (playtest 2026-11-20 #50).
                raw = acts_to_ops.search_unanswered(raw, read_ok, self.engine.scene,
                                                    notes=own_words)
                # A thing the plan reaches for that nothing records is asked about once,
                # of the passages the player read here (gm/scenery.py): shown, or loose in
                # any place of this kind, it is ledgered before the engine looks for it;
                # otherwise the engine's own refusal stands (`_picked_from_nowhere`).
                self._ground_scenery(raw)
                data = dict(data, intents=raw)
                try:
                    intents = self.engine.validate(raw)
                except IntentError as exc:
                    # A refusal only the player can fix, on an op the player declared,
                    # ends the turn here: shown to them once, never retried (item 21.3).
                    # One the plan invented is dropped and the rest validated again.
                    # The table's built ops are the player's declaration as much as the
                    # schema's required ones: "I sell the crate to the smith" refused by
                    # the engine is the player's to hear, not the plan's to retry.
                    stop, raw = self._players_refusal(
                        exc, raw, [*declared, *acts_to_ops.built_ops(self.rows)],
                        player_input)
                    if stop is not None:
                        rejections.append(f"attempt {n + 1} [{exc.check}, "
                                          f"{exc.code}]: {exc} — the player's to fix")
                        return self._refused_plan(stop, attempts, rejections)
                    if raw is None:
                        raise
                    rejections.append(f"attempt {n + 1} [{exc.check}, {exc.code}, "
                                      f"dropped]: {exc} — an op the player never asked for")
                    data = dict(data, intents=raw)
                    intents = self.engine.validate(raw)
            except IntentError as exc:
                # A move further than this round's movement goes as far as it can toward
                # the square, in code: live 2026-11-12, told the distance, the plan asked
                # for a square 45-55 ft off seven times running and the turn degraded.
                amended = self._move_toward(exc, data.get("intents"))
                if amended:
                    try:
                        intents = self.engine.validate(amended)
                        rejections.append(f"attempt {n + 1} [legality, repaired]: {exc}")
                        data = dict(data, intents=amended)
                        exc = None
                    except IntentError as again:
                        exc = again
                if exc is None:
                    pass
                # The GM naming people it wanted to exist — "attack thug1" — is the one
                # rejection it will not learn from, hint and example notwithstanding. It
                # is repaired in code instead of asked about again.
                elif exc.check == "refs":
                    amended = judgement.repair_unknown_refs(
                        data.get("intents"), player_input, self.engine.scene,
                        world=self.world)
                    if amended:
                        try:
                            intents = self.engine.validate(amended)
                            rejections.append(
                                f"attempt {n + 1} [refs, repaired]: created the people "
                                f"the GM had already described")
                            data = dict(data, intents=amended)
                        except IntentError:
                            amended = None
                    if not amended:
                        # A sale addressed to somebody who is not here is not the
                        # spawn repair's business — a merchant must not pop into
                        # existence because the player addressed one — but it must not
                        # cost the turn either: seven attempts died on exactly this
                        # before the drop existed.
                        amended = judgement.drop_unfulfillable_trades(
                            data.get("intents"), self.engine.scene)
                        if amended:
                            try:
                                intents = self.engine.validate(amended)
                                rejections.append(
                                    f"attempt {n + 1} [refs, dropped]: a trade aimed "
                                    f"at nobody present was dropped")
                                data = dict(data, intents=amended)
                            except IntentError:
                                amended = None
                    if not amended:
                        rejections.append(f"attempt {n + 1} [{exc.check}]: {exc}")
                        messages = _with_correction(base, reply.text, str(exc))
                        continue
                else:
                    rejections.append(f"attempt {n + 1} [{exc.check}]: {exc}")
                    messages = _with_correction(base, reply.text, str(exc))
                    continue

            # Check 5: not "is this legal" but "is this what the player asked for".
            # Corrections are applied in place; an objection sends the turn back once,
            # because we can tell the GM is wrong without being able to tell it what it
            # should have done.
            verdict = judgement.review(player_input, intents, self.engine.scene,
                                        previous=previous_intents)
            accepted_repeat = []
            if any(o.kind == "repeats-the-last-turn" for o in verdict.objections):
                if repeat_told:
                    verdict.objections = [o for o in verdict.objections
                                          if o.kind != "repeats-the-last-turn"]
                    if not judgement.is_quiet(intents):
                        # Mechanics proposed again after being told: rolling the last
                        # turn's check a second time is resolving something the player
                        # did not ask for, so the turn degrades now rather than in four
                        # more attempts.
                        rejections.append(
                            f"attempt {n + 1} [judgement]: the same plan as last turn "
                            f"again after being told once — not retried")
                        break
                    accepted_repeat = ["the same quiet plan as last turn, twice: "
                                       "accepted, since nothing in it rolls"]
                repeat_told = True
            repairs = (list(verdict.as_log()) + accepted_repeat + self._context_note()
                       + own_words)
            if not verdict.ok and n < last:
                complaint = " ".join(o.message for o in verdict.objections)
                rejections.append(f"attempt {n + 1} [judgement]: {complaint}")
                messages = _with_correction(base, reply.text, complaint)
                continue

            if verdict.corrections:
                # A correction can invalidate what was already checked, and did: cutting
                # a spawn of two down to one left a later `attack c3` pointing at a
                # creature that would now never exist, and the engine raised KeyError
                # mid-resolution. Anything corrected is validated again.
                try:
                    intents = self.engine.validate([i.as_dict() for i in intents])
                except IntentError as exc:
                    rejections.append(f"attempt {n + 1} [after-correction]: {exc}")
                    if n < last:
                        messages = _with_correction(base, reply.text, str(exc))
                        continue
                    raise

            # Every prose repair below has nothing to work on when the prose has not been
            # written yet — and that is the point of the experiment, not a special case
            # bolted round it. `_repair_outcome_claims` in particular exists *only*
            # because narration currently precedes the dice.
            if self.intents_first:
                return TurnPlan(narration="", intents=intents,
                                suggestions=_suggestions(data), attempts=attempts,
                                repairs=repairs, rejections=rejections)

            narration, prose_repairs, prose_attempts = self._groom(
                narration, earlier=recent_narration or [],
                min_chars=(narration_mod.MIN_COMBAT_CHARS if fighting
                           else narration_mod.MIN_SCENE_CHARS),
                max_chars=narration_mod.MAX_COMBAT_CHARS if fighting else 0,
                player_input=player_input, brief=brief, hand_back=True, claims=True,
                ctx=self._beat_context("plan", player_input=player_input, brief=brief,
                                       location=location))
            attempts.extend(prose_attempts)

            return TurnPlan(narration=narration, intents=intents,
                            suggestions=_suggestions(data),
                            attempts=attempts,
                            repairs=repairs + prose_repairs,
                            rejections=rejections)

        # `schedule` holds (model, host, provider, key). Unpacked as a pair, this line
        # raised `ValueError: too many values to unpack` *while reporting that the turn
        # had failed* — so the honest "five attempts, here is what each one got wrong"
        # message the player was owed came out as a 500 and a traceback instead. It only
        # runs when every attempt has failed, which is why nobody had ever reached it.
        # Found by `tools/narrator_audit.py`.
        # Every attempt failed. The player's own ruling on what happens next: "i
        # should get a narrated text like 'you look for a group of guards to fight
        # but none seem to be around' — if that's not the case then this is just an
        # error." So the turn degrades to a narrated nothing instead of a wall of
        # red: a narrate_only plan with an honest sentence, and the full rejection
        # log kept in the plan for the turn ledger, not the transcript.
        asked = " ".join((player_input or "").split())
        if missing_spare:
            rejections.append(f"— no handoff: the backup narrator {missing_spare} is not "
                              f"installed on that Ollama")
        # What the reading built whole still stands (`_built_survives` has the measurement).
        kept = self._built_survives()
        if kept:
            return TurnPlan(
                narration="" if self.intents_first else
                f"You try — “{asked}” — and only part of it can be done.",
                intents=kept, suggestions=[], attempts=attempts,
                repairs=[f"turn degraded after {tried} failed attempt"
                         f"{'s' if tried != 1 else ''}: the reading's own "
                         f"{', '.join(dict.fromkeys(i.op for i in kept))} kept"],
                rejections=rejections)
        return TurnPlan(
            narration=(f"You try — “{asked}” — but the moment does not "
                       f"answer: whatever you were reaching for is not here to be "
                       f"found."),
            intents=self.engine.validate([{"op": "narrate_only",
                                           "because": "the turn could not be shaped"}]),
            suggestions=[], attempts=attempts,
            repairs=[f"turn degraded to narration after {tried} failed "
                     f"attempt{'s' if tried != 1 else ''}"],
            rejections=rejections)

    def _built_survives(self) -> list:
        """The intents the act→op table built whole this turn (`acts_to_ops.Row.intents`),
        each validated on its own, for a turn whose plan never passed: one that is refused
        on its own is left out, never the rest with it. Blows are not kept — a fight's
        opening is `judgement.inject_fight`'s, inside a plan.

        The engine's own ops from the player's words — a job offered or taken, a request,
        a feat of strength, a take or a sale — needed no attempt of the plan to write.
        Measured live 2026-10-27: "I go back to the guild clerk and tell them I can fight"
        built the job offer, the plan failed seven times on a walk the engine refused, and
        the fallback threw the offer away with the plan: the player's words to the clerk
        did nothing at all."""
        from . import acts_to_ops

        out = []
        for row in getattr(self, "rows", None) or ():
            if row.act in acts_to_ops.VIOLENT_ACTS:
                continue
            for built in row.intents:
                try:
                    out.extend(self.engine.validate([dict(built)]))
                except IntentError:
                    continue
        for n, i in enumerate(out):
            i.id = f"i{n + 1}"
        return out

    # --- A refusal the player has to fix ---------------------------------------------

    def _players_refusal(self, exc: IntentError, raw: list, declared, player_input: str
                         ) -> tuple[dict | None, list | None]:
        """What to do with a validation refusal before the plan loop retries it.

        Item 21.3, measured 2026-09-28: "cast: Bobby did not prepare Burning Hands
        today." came back seven times of seven, across two models, and then the turn was
        disguised as "the moment does not answer". No plan could have fixed it — the fix
        was the player's (prepare the spell). Self-correction helps when the feedback is
        reliable and the fix is within reach (Kamoi et al. 2024); here the feedback was
        reliable and the fix was out of the model's reach entirely.

        Returns (refusal, None) when the turn ends here: the code is one only the player
        can fix (`IntentError.fixable_by`, rules/intents.py PLAYER_FIXABLE), the op is
        one the player's words declared, and it is the player's character acting.
        Returns (None, raw without that intent) when the same refusal lands on an op the
        player never asked for — the plan invented it, so it goes and the rest stands.
        (None, None) otherwise: the loop's own retry, as before.

        A weapon is the player's to fix only when the player named it: a plan that
        picked a blade the character does not carry is the plan's mistake, and a retry
        mends it."""
        if exc.fixable_by != "player" or exc.index is None:
            return None, None
        from rules import engine as engine_mod
        from rules.intents import parse_all

        try:
            parsed = parse_all(raw)
            ordered = engine_mod._introduce_after_travel(
                engine_mod._found_before_travel(parsed))
            intent = ordered[exc.index]
            at = next(k for k, p in enumerate(parsed) if p is intent)
        except Exception:  # noqa: BLE001 — unreadable: the loop's own retry answers it
            return None, None
        pc = self.engine.scene.pc()
        players = intent.actor in (None, "", "pc") or (pc is not None
                                                        and intent.actor == pc.ref)
        if not players:
            return None, None
        if exc.code == "no_such_weapon":
            named = str(intent.params.get("weapon") or "").strip().lower()
            if not named or named not in str(player_input or "").lower():
                return None, None
        if intent.op in set(declared or ()):
            text = str(exc.for_a_person or "").strip() or re.sub(
                r"^[a-z_]+:\s*", "", str(exc)).strip()
            # The whole page this turn, and no groom runs over it: keys said by name here.
            text, _keys = narration_mod.names_not_keys(text, self.engine.scene)
            return {"text": text, "code": exc.code, "fix": exc.fix}, None
        rest = [r for k, r in enumerate(raw) if k != at]
        return None, (rest or [{"op": "narrate_only",
                                "because": "the only op was one nobody asked for"}])

    @staticmethod
    def _move_toward(exc: IntentError, raw) -> list | None:
        """`raw` with the too-far move's square swapped for the engine's nearest reachable
        one toward it (`Engine._check_move`'s fix), or None when that is not the refusal."""
        if exc.code != "too_far" or not exc.fix or exc.index is None or not raw:
            return None
        from rules import engine as engine_mod
        from rules.intents import parse_all

        try:
            parsed = parse_all(raw)
            ordered = engine_mod._introduce_after_travel(
                engine_mod._found_before_travel(parsed))
            at = next(k for k, p in enumerate(parsed) if p is ordered[exc.index])
        except Exception:  # noqa: BLE001 — unreadable: the loop's own retry answers it
            return None
        row = dict(raw[at])
        row["params"] = dict(row.get("params") or {}, square=list(exc.fix["square"]))
        return [row if k == at else r for k, r in enumerate(raw)]

    def _refused_plan(self, refusal: dict, attempts: list, rejections: list) -> TurnPlan:
        """The turn a player-fixable refusal ends: nothing resolves, the refusal is the
        whole answer, and no second model is asked. The narration is the refusal's own
        sentence — never "the moment does not answer", and never a prose beat for a
        false claim the player did not make (item 21.3)."""
        return TurnPlan(
            narration=refusal["text"],
            intents=self.engine.validate([{"op": "narrate_only",
                                           "because": "refused, for the player to fix"}]),
            suggestions=[], attempts=attempts,
            repairs=[f"refused for the player to fix ({refusal['code']}): "
                     f"{refusal['text']}"],
            rejections=rejections, refusal=dict(refusal))

    # --- An NPC's turn -------------------------------------------------------------------

    def plan_cheat(self, wish: str, location=None, recent_events=None,
                   max_attempts: int = 3) -> TurnPlan:
        """The author's wish, turned into intents the engine will actually run.

        Prior art settled the shape before any of it was written. Inform's PURLOIN moves
        a *real object* into your hands wherever it is; NetHack's #wizwish goes through
        the same object-naming parser an ordinary game uses, and an unparseable wish
        gives you a random real object rather than an invented one; DikuMUD's immortal
        commands are `load obj <vnum>` and `set <player> gold 1000` — typed, targeted,
        and resolved by the same code that runs normal play. Not one tradition lets a
        sentence become fiction directly, and the reason is the one this app already
        knows: a wish the engine did not execute is a fact only the narrator remembers,
        and the narrator forgets.

        So a cheat is an intent list like any other. What it skips is the *fiction's*
        permission — no check, no cost, no refusal for being impossible — and what it
        does NOT skip is a single line of the engine's bookkeeping. It also skips the
        injector chain `plan_turn` runs, deliberately: those read the player's words as a
        declaration of what THEIR CHARACTER does, and `/cheat I defeat all the enemies`
        run through the injectors would have spawned somebody to fight (`inject_fight`
        did, until 2026-10-09).
        """
        brief = prompts.scene_brief(self.world, self.engine.scene, location, recent_events,
                                    here=self.engine.here(), known=self.engine.places(),
                                    reading=None, player_text=wish)
        base = prompts.cheat_messages(brief, wish)
        messages = base
        attempts: list[Attempt] = []
        rejections: list[str] = []
        last = ""

        for n in range(max_attempts):
            reply = client.chat(
                messages, self.model, self.host, as_json=True, think=False,
                temperature=0.3, provider=self.provider, api_key=self.api_key,
                schema=prompts.turn_schema(
                    fighting=False, refs=tuple(self.engine.scene.actors),
                    min_chars=0, ops=prompts.CHEAT_OPS))
            attempts.append(Attempt(kind="cheat", seconds=reply.seconds,
                                    model=self.model, raw=(reply.text or "")[:300]))
            try:
                data = reply.json()
            except ValueError as exc:
                rejections.append(f"attempt {n + 1}: {exc}")
                last = str(exc)
                messages = _with_correction(base, reply.text, str(exc))
                continue
            try:
                raw = judgement.split_plural_targets(data.get("intents") or [])
                data = dict(data, intents=raw)
                # After validation on purpose: the count clamp exists to stop a
                # MODEL minting a million gold, and on this one path the number
                # is the author's own. Applied before, it was clamped straight
                # back and the live probe read identically either way.
                # The author's hand is a source: `/cheat` keeps the amount-ops and
                # the number is theirs, stamped as such.
                intents = judgement.keep_the_authors_numbers(
                    self.engine.validate(raw, origin="author:cheat",
                                         origin_name="the author's word"), wish)
            except IntentError as exc:
                rejections.append(f"attempt {n + 1} [{exc.check}]: {exc}")
                last = str(exc)
                messages = _with_correction(base, reply.text, str(exc))
                continue
            return TurnPlan(narration="", intents=intents, attempts=attempts,
                            rejections=rejections)

        # Every attempt refused: said, never narrated. This used to become a
        # `narrate_only` beat carrying "the author wrote: <wish>", and the narrator made
        # the wish true in prose — measured live 2026-11-09, three refusals and the
        # wished-for ogre stood on the page with no actor behind it (beat-verify flagged
        # "arrived: someone not listed" and nothing cut it). A person the narration shows
        # is a real actor (ruling 2026-10-01), so a wish the engine could not run is
        # refused with the engine's own last reason, as the code-read cheat already is.
        raise IntentError(last or "no plan the engine could run came back", "cheat")

    def _continue_plan(self) -> TurnPlan:
        """The plan for a Continue press, written in code: the player holds their
        standing action and the scene moves. One `narrate_only`, no model call.

        In a fight this is the player's legal delay — 1e's delay action, taking no
        action and letting the order run — and `views._finish` then hands the round to
        the NPC loop, which acts with dice; out of a fight the prose call is shown the
        standing action as a fact and the world advances a beat (the engaged NPC goes
        on, `attacked_by` may open a fight from what they do, the watcher ticks)."""
        raw = [{"op": "narrate_only",
                "because": "the player holds their standing action; the scene moves on"}]
        scene = self.engine.scene
        pc = scene.pc()
        if not scene.in_encounter and pc is not None:
            # Out of a fight the beat is time on the clock, so what is owed on it comes:
            # playtest 2026-11-15 #47, ten presses after "somebody will be telling the
            # watch" left the clock where it was and the watch never came. A minute, the
            # book's ten rounds; the fight's own beat is its round (the NPC loop).
            raw.append({"op": "advance_time", "actor": pc.ref,
                        "params": {"amount": CONTINUE_MINUTES, "unit": "minutes"},
                        "because": "the scene moves on a beat"})
        intents = self.engine.validate(raw)
        return TurnPlan(narration="", intents=intents,
                        repairs=["continue: no plan asked of the model — the player's "
                                 "standing action holds and the world moves a beat"])

    def npc_turn(self, ref: str, location=None, recent_events=None,
                 max_attempts: int = 3, orders: list[str] | None = None) -> TurnPlan:
        """Act for one creature on its own initiative.

        Same validation as a player turn, so an NPC cannot be talked into a mechanic
        either. Fewer attempts than a player turn: a stalled NPC costs the fight far less
        than a stalled player turn costs the scene, and the caller falls back to the
        creature simply holding its ground.

        A companion's turn (`gm/companions.py`) is told who they are and `orders` — what
        the player has lately said to them — and decides in character what to do with it
        (the owner's ruling, 2026-10-01). Its one mechanical refusal: striking the player
        or the player's side, sent back with the fix named.
        """
        from . import companions

        actor = self.engine.scene.actors[ref]
        brief = prompts.scene_brief(self.world, self.engine.scene, location, recent_events,
                                    here=self.engine.here(), known=self.engine.places(),
                                    reading=getattr(self, "reading", None), player_text="")
        friend = companions.is_companion(actor)
        facts = (companions.turn_facts(self.engine.scene, actor, list(orders or []))
                 if friend else "")
        foes = companions.foes_of(self.engine.scene, ref) if friend else []
        # A disarmed creature re-arms first, by the engine's hand (`judgement.rearm`);
        # the prompt is told so as a fact, or the wind-up raises the fists the tells
        # are about to put a sap in.
        # Who it cannot see (rules/awareness.py), said plainly, and kept out of the refs
        # its reply may aim at: an unfound player is not a ref this creature can name.
        # A pinpointed one stays — it may strike the square, at the 50% invisibility keeps.
        from rules import awareness

        scene = self.engine.scene
        unseen = "\n".join(
            line for line in (awareness.brief_line(scene, actor, a)
                              for a in scene.actors.values()
                              if a.is_pc and a is not actor
                              and a.has_state(awareness.HIDDEN))
            if line)
        aimable = tuple(r for r, a in scene.actors.items()
                        if not a.is_pc or a is actor or not a.has_state(awareness.HIDDEN)
                        or awareness.locates(scene, actor, a))
        base = prompts.npc_turn_messages(brief, [], ref, actor, self.engine.scene.round,
                                         first=judgement.rearm_note(self.engine.scene, ref),
                                         companion=facts, foe=foes[0] if foes else None,
                                         unseen=unseen)
        # Stage 8's one named exception. A bestiary creature has no path, spellbook
        # or satchel, and its bite's poison lives in a stat block no locator reads
        # yet, so on its turn `damage` and `ability_damage` stay and the origin is
        # its template — the engine names the source, the model still writes the
        # number, and the ratchet lists this door by count until a creature-document
        # stage retires it. A creature WITH a class path uses its documents like
        # anyone else.
        template = str(getattr(actor, "from_template", "") or "")
        bestiary = bool(template) and not getattr(actor, "paths", None)
        ops = prompts._CREATURE_OPS if (bestiary and self.engine.scene.in_encounter) else ()
        # A companion may decline to act at all. The fight schema leaves `narrate_only`
        # out on purpose — the player's own turn narrated a punch and proposed nothing —
        # and so a companion's refusal was unsamplable: told to stay back, a timid drover
        # came back `attack` (4 of 5) or `move` (1 of 5), never the refusal the examples
        # demonstrate (companions replay, 2026-10-01).
        if friend and self.engine.scene.in_encounter:
            ops = tuple(dict.fromkeys((*(ops or prompts._FIGHT_OPS), "narrate_only")))
        origin = f"creature:{template}" if bestiary else ""
        messages = base
        attempts: list[Attempt] = []
        rejections: list[str] = []

        for n in range(max_attempts):
            reply = client.chat(messages, self.model, self.host, as_json=True, think=False,
                                provider=self.provider, api_key=self.api_key,
                                temperature=0.7, num_predict=400,
                                # The same grammar every other turn call carries. This
                                # one ran bare, so none of turn_schema's guarantees —
                                # ref enums, the fight-op restriction, minItems — ever
                                # applied to NPC turns, and malformed shapes cost the
                                # retry loop the schema exists to eliminate.
                                schema=prompts.turn_schema(
                                    fighting=self.engine.scene.in_encounter,
                                    refs=aimable, ops=ops))
            attempts.append(Attempt("npc", reply.seconds, reply.model, reply.text))
            try:
                data = reply.json()
                raw, rearmed = judgement.rearm(self.engine.scene, ref,
                                               _owned_by(data.get("intents"), ref,
                                                         self.engine.scene))
                # A style it knows, stood in on its first turn of the fight (by the
                # book: entering one is a swift action, `rules/styles.py`).
                from rules import styles as styles_mod

                raw = styles_mod.npc_stance(self.engine.scene, ref, raw)
                turned = (companions.turning_on_the_party(self.engine.scene, ref, raw)
                          or (companions.handled_unheeded(self.engine.scene, ref, raw)
                              if friend else "")
                          or (companions.attack_against_its_reason(ref, raw)
                              if friend else "")
                          or (companions.attack_on_a_bystander(
                              self.engine.scene, ref, raw, list(orders or ()))
                              if friend else "")
                          or (companions.move_against_its_reason(
                              self.engine.scene, ref, raw) if friend else ""))
                if turned:
                    raise IntentError(turned, "legality")
                try:
                    intents = self.engine.validate(raw, origin=origin,
                                                   origin_name=actor.name if origin else "")
                except IntentError as exc:
                    amended = self._move_toward(exc, raw)    # as the player's turn does
                    if not amended:
                        raise
                    intents = self.engine.validate(amended, origin=origin,
                                                   origin_name=actor.name if origin else "")
                    rejections.append(f"attempt {n + 1} [legality, repaired]: {exc}")
                    data = dict(data, intents=amended)
            except (ValueError, IntentError) as exc:
                rejections.append(f"attempt {n + 1}: {exc}")
                messages = _with_correction(base, reply.text, str(exc))
                continue

            # The census over all seven saves found this was the one door with no review
            # at all: NPC prose reached the transcript having seen only name_refs, the
            # example-cast strip, the claim repair and the bad-question fix — no invented
            # names, no third person, no wrong body, nothing. In a fight, half of what
            # the player reads comes through here.
            #
            # `rewrite=False`: the deterministic backstops close the hole for free, and a
            # ~10s polish call per NPC per round is a price a fight cannot pay.
            # `hand_back=False`: an NPC beat mid-round hands nothing back.
            self._location = location
            windup = self._lift(str(data.get("narration", "")).strip())
            # A companion's wind-up shows who they are in how they do it (the owner's
            # second ruling, 2026-10-01) — detected, repaired by one targeted call when
            # it reads as anybody's, and BEFORE the grooming, so every backstop below
            # also reads the rewrite.
            manner_notes: list[str] = []
            if friend:
                windup, manner_notes, more = self.manner_of(
                    windup, actor, ordered=bool(orders),
                    op=intents[0].op if intents else "", whole=True)
                attempts.extend(more)
            narration, repairs, groom_attempts = self._groom(
                windup,
                earlier=None, min_chars=0,
                max_chars=narration_mod.MAX_COMBAT_CHARS,
                player_input="", brief=brief, hand_back=False, claims=True,
                rewrite=False, acting=actor.name,
                ctx=self._beat_context("npc", player_input="", brief=brief,
                                       location=location, acting=ref))
            attempts.extend(groom_attempts)
            return TurnPlan(narration=narration, intents=intents, attempts=attempts,
                            repairs=[*rearmed, *manner_notes, *repairs],
                            rejections=rejections)

        raise IntentError(
            f"the GM could not act for {ref} in {max_attempts} attempts:\n"
            + "\n".join(rejections)
        )

    # What a companion may do in answer, out of a fight: speak, try something the engine
    # rolls, step somewhere, strike — never travel the party, spend its coin or end its
    # company, which are the player's.
    COMPANION_ANSWER_OPS = ("narrate_only", "say", "check", "move", "attack")

    def companion_answer(self, ref: str, said: str, location=None, recent_events=None,
                         max_attempts: int = 2, not_ready: bool = False) -> TurnPlan:
        """A companion answers the player's words to them, out of a fight: the targeted
        call `companions.addressed` triggers (owner's ruling, 2026-10-01 — they take
        spoken orders "as their character dictates they would or would not").

        The model decides, as the companion, from who they are and what was said; the
        engine decides what lands. Held mechanically to: only their own acts (every
        intent's actor is them), the ops in COMPANION_ANSWER_OPS, no DC of the model's
        (a try is opposed by whoever could stop it), and never a blow at the player.
        Raises IntentError when no attempt passes; the caller lets the prose answer.
        """
        from . import companions

        scene = self.engine.scene
        actor = scene.actors[ref]
        brief = prompts.scene_brief(self.world, scene, location, recent_events,
                                    here=self.engine.here(), known=self.engine.places(),
                                    reading=None, player_text="")
        others = [(r, a.name) for r, a in scene.actors.items()
                  if r != ref and not a.is_pc and scene.conscious(r)
                  and not companions.is_companion(a)]
        pc = scene.pc()
        base = prompts.companion_answer_messages(
            brief, ref, actor, companions.answer_facts(scene, actor, said,
                                                       not_ready=not_ready),
            other=others[0] if others else None, pc_ref=pc.ref if pc else "pc")
        messages = base
        # A construct that cannot speak has no `say` to sample (rules/constructs.mute):
        # it obeys or it does not, without a word.
        from rules import constructs

        ops = tuple(o for o in self.COMPANION_ANSWER_OPS
                    if o != "say" or not constructs.mute(actor))
        attempts: list[Attempt] = []
        rejections: list[str] = []
        for n in range(max_attempts):
            reply = client.chat(messages, self.model, self.host, as_json=True, think=False,
                                provider=self.provider, api_key=self.api_key,
                                temperature=0.7, num_predict=400,
                                schema=prompts.turn_schema(
                                    fighting=False, refs=tuple(scene.actors),
                                    ops=ops))
            attempts.append(Attempt("companion", reply.seconds, reply.model, reply.text))
            try:
                data = reply.json()
                raw = [dict(r) for r in (data.get("intents") or []) if isinstance(r, dict)]
                for r in raw:
                    r.setdefault("actor", ref)
                    if not r.get("actor"):
                        r["actor"] = ref
                    if r["actor"] != ref and r.get("op") != "narrate_only":
                        raise IntentError(
                            f"{r.get('op')}: only {actor.name} ({ref}) answers here; "
                            f"write {ref} as the actor, or leave the act out.", "legality")
                    params = r.get("params") if isinstance(r.get("params"), dict) else {}
                    if r.get("op") == "check" and "dc" in params:
                        raise IntentError(
                            f"check: {actor.name}'s try names who could stop it "
                            f'("opposed_by": {{"ref": "<ref>", "skill": "<skill>"}}), '
                            f"never a DC.", "schema")
                turned = (companions.turning_on_the_party(scene, ref, raw)
                          or companions.attack_against_its_reason(ref, raw))
                if turned:
                    raise IntentError(turned, "legality")
                intents = self.engine.validate(raw or [{"op": "narrate_only"}])
            except (ValueError, IntentError) as exc:
                rejections.append(f"attempt {n + 1}: {exc}")
                messages = _with_correction(base, reply.text, str(exc))
                continue
            narration = judgement.name_refs(
                self._lift(str(data.get("narration", "")).strip()), scene)
            # How they do it shows who they are (the owner's second ruling, 2026-10-01):
            # detected, and repaired with one targeted call when the answer reads as if
            # anybody could have given it.
            narration, manner_notes, more = self.manner_of(
                narration, actor, ordered=True,
                op=intents[0].op if intents else "", whole=True)
            attempts.extend(more)
            return TurnPlan(narration=narration, intents=intents, attempts=attempts,
                            rejections=rejections, repairs=manner_notes)
        raise IntentError(f"{actor.name} could not answer in {max_attempts} attempts:\n"
                          + "\n".join(rejections))

    def manner_of(self, text: str, actor, *, ordered: bool, op: str = "",
                  whole: bool = False) -> tuple[str, list[str], list[Attempt]]:
        """A companion's deed on the page carries their manner, or is repaired to.

        The owner's second ruling (2026-10-01): "they can comply but it should be narrated
        that they did so in a way that was timid and matched their background." Detected
        mechanically (`companions.shows_manner`, a cue lexicon per temperament); when no
        cue is there, ONE call rewrites only the companion's own sentences — the pattern
        of `_answer_the_question` and `_show_declared`: a backstop under the prose, kept
        only when it holds. Each rewritten sentence must leave the act as it was
        (`companions.act_kept`: the same deed words, nobody added, no blow landed that was
        not), and the result must carry a cue; otherwise the passage stands as written
        and the note says so. A companion whose temper owes no deed-cue owes nothing.

        `whole`: the passage is all theirs (their own fight turn or answer), so when no
        sentence names them the first sentences are theirs anyway."""
        from . import companions

        scene = self.engine.scene
        pole = companions.dominant_pole(scene, actor)
        if not pole or not str(text or "").strip():
            return text, [], []
        if companions.shows_manner(text, actor, pole, whole=whole):
            return text, [f"manner: {actor.name} ({pole}) shown"], []
        mine = companions.their_sentences(text, actor)
        if not mine and whole:
            mine = narration_mod._sentences(text)[:2]
        mine = mine[:3]
        if not mine:
            return text, [], []
        line = companions.manner_line(scene, actor, ordered=ordered, op=op)
        try:
            reply = client.chat(
                prompts.manner_repair_messages(mine, actor.name, line, pole),
                self.prose_model, self.prose_host, as_json=True, think=False,
                temperature=0.5, num_predict=120 + 90 * len(mine),
                provider=self.prose_provider, api_key=self.prose_key,
                schema=mentions_mod.repair_schema(len(mine)))
            attempt = Attempt("manner", reply.seconds, reply.model, reply.text,
                              note=f"manner: {actor.name} ({pole})")
            got = reply.json() or {}
        except Exception as exc:  # noqa: BLE001 — a failed repair must not lose the turn
            return text, [f"manner: {actor.name} ({pole}) not shown — the call failed "
                          f"({type(exc).__name__}); kept as written"], []
        people = list(scene.actors.values())
        fixed, why = text, []
        for i, old in enumerate(mine, 1):
            new = " ".join(str(got.get(f"s{i}") or "").split())
            reason = companions.act_kept(old, new, actor, people)
            if reason or old not in fixed:
                why.append(reason or "sentence moved")
                continue
            fixed = fixed.replace(old, new, 1)
        if fixed == text or not companions.shows_manner(fixed, actor, pole, whole=whole):
            return text, [f"manner: {actor.name} ({pole}) not shown — the rewrite did not "
                          f"hold ({'; '.join(why) or 'still no cue'}); kept as written"], \
                [attempt]
        return fixed, [f"manner: {actor.name} ({pole}) not shown — rewrote "
                       f"{len(mine) - len(why)} sentence(s)"], [attempt]

    def companion_interject(self, ref: str, facts: str, *, known: set[str] | None = None,
                            max_attempts: int = 2) -> tuple[str, list[Attempt], list[str]]:
        """A companion speaks up, unasked: one line in their voice about the moment or
        the place (the owner, 2026-10-01: "they should also interject their opinions on
        the things going on or the places we go"). WHEN is code's
        (`companions.interjection_due`); this writes WHAT, from `facts` — who they are,
        what it is about, who is here — and holds it mechanically to: their words in
        quotation marks, their name on it, short, no number, no name the world does not
        know, no question or advice that hands the player their next move. A second try is
        told what was wrong with the first; a line that never holds is not spoken.

        Returns (line, attempts, rejections); line is "" when nothing held."""
        from . import companions

        actor = self.engine.scene.actors[ref]
        known = set(known or ()) | self._known_names()
        messages = prompts.interject_messages(facts)
        attempts: list[Attempt] = []
        rejections: list[str] = []
        for n in range(max_attempts):
            try:
                reply = client.chat(
                    messages, self.prose_model, self.prose_host, as_json=True,
                    think=False, temperature=0.8, num_predict=200,
                    provider=self.prose_provider, api_key=self.prose_key,
                    schema=prompts.interject_schema())
            except Exception as exc:  # noqa: BLE001 — an unspoken remark costs nothing
                rejections.append(f"attempt {n + 1}: the call failed ({type(exc).__name__})")
                break
            attempts.append(Attempt("interject", reply.seconds, reply.model, reply.text,
                                    note=f"interject: {actor.name}"))
            try:
                line = " ".join(str((reply.json() or {}).get("line") or "").split())
            except ValueError:
                line = ""
            line = judgement.name_refs(line, self.engine.scene) if line else ""
            why = (companions.interjection_refusal(line, actor, known)
                   or self._copy_refusal(line))
            if not why:
                return line, attempts, rejections
            rejections.append(f"attempt {n + 1}: {why}: {line[:120]!r}")
            messages = messages + [
                {"role": "assistant", "content": reply.text},
                {"role": "user", "content": f"That line {why}. Write it again."}]
        return "", attempts, rejections

    def companion_confide(self, ref: str, facts: str, plan: dict, *,
                          known: set[str] | None = None,
                          max_attempts: int = 2) -> tuple[str, list[Attempt], list[str]]:
        """A companion says something of their own life: a lead-in, a hint, the share, or
        a bridge from something in the world (the owner's ruling of 2026-10-01; WHEN and
        which is `confide.due`'s). Shown only the asked-for kind's demonstrations; held by
        `confide.refusal` — a lead-in that says what it is, a share that says something
        else, a bridge that forgets what brought it up, a number, an invented name. One
        targeted repair naming what was wrong; a line that never holds is not said, and
        whatever was owed stays owed.

        Returns (line, attempts, rejections); line is "" when nothing held."""
        from . import companions as companions_mod, confide
        from rules import population

        actor = self.engine.scene.actors[ref]
        rec = population.of_ref(self.engine.scene, ref)
        known = set(known or ()) | self._known_names()
        messages = prompts.confide_messages(facts, plan["kind"])
        attempts: list[Attempt] = []
        rejections: list[str] = []
        for n in range(max_attempts):
            try:
                reply = client.chat(
                    messages, self.prose_model, self.prose_host, as_json=True,
                    think=False, temperature=0.8, num_predict=240,
                    provider=self.prose_provider, api_key=self.prose_key,
                    schema=prompts.interject_schema())
            except Exception as exc:  # noqa: BLE001 — an unsaid confidence costs nothing
                rejections.append(f"attempt {n + 1}: the call failed ({type(exc).__name__})")
                break
            attempts.append(Attempt("confide", reply.seconds, reply.model, reply.text,
                                    note=f"confide: {actor.name} ({plan['kind']})"))
            try:
                line = " ".join(str((reply.json() or {}).get("line") or "").split())
            except ValueError:
                line = ""
            line = judgement.name_refs(line, self.engine.scene) if line else ""
            why = (confide.refusal(line, actor, known, plan, rec,
                                   others=[a for a in self.engine.scene.actors.values()
                                           if a is not actor
                                           and companions_mod.is_companion(a)])
                   or self._copy_refusal(line))
            if not why:
                return line, attempts, rejections
            rejections.append(f"attempt {n + 1}: {why}: {line[:160]!r}")
            messages = messages + [
                {"role": "assistant", "content": reply.text},
                {"role": "user", "content": f"That line {why}. Write it again."}]
        return "", attempts, rejections

    def _context_note(self) -> list[str]:
        """What the context budget left out this turn, for the log and the GM view.

        Silence here is the whole defect being fixed: before `prompts.pack`, the turn
        overflowed the window at turn 46 and Ollama cut it — the worked examples first,
        then one exchange of play per turn — reporting nothing to anyone.
        """
        packed = getattr(self, "packed", None) or {}
        if not packed.get("dropped"):
            return []
        note = (f"context budget: dropped the oldest {packed['dropped']} message(s), "
                f"kept {packed['kept']}")
        if not packed.get("examples"):
            note += "; the worked examples did not fit either"
        # Whether anything stood in for what was cut (item 22): the log said how much
        # went and never whether the ledger carried it, so "28 of 64 dropped" could not
        # be told apart from "28 dropped and nothing remembered".
        note += f"; the ledger carried {int(packed.get('remembered') or 0)} line(s)"
        return [note]

    def _current_enemy(self) -> str | None:
        """Who the worked examples' {Current Enemy} placeholder should become.

        The first conscious combatant on a side the PC is not on, while a fight is
        declared; otherwise nobody, and the fill falls back to "stranger". Named from
        the sides rather than from `kind`, because the sides are what the fight itself
        declared hostile.
        """
        scene = self.engine.scene
        pc = scene.pc()
        if not scene.in_encounter or pc is None:
            return None
        for side, refs in scene.sides.items():
            if pc.ref in refs:
                continue
            for ref in refs:
                foe = scene.actors.get(ref)
                if foe is not None and foe.hp > 0:
                    return foe.name
        return None

    # --- The prose itself ------------------------------------------------------------

    def _echo_index(self):
        """Every demonstration this narrator is shown, as six-word runs
        (`narration.demonstration_index`): the fixed example sets, and in an intimate
        beat the owner's passages chosen for it.

        It was a hand-kept list here, and it missed what it did not name: COMBAT_EXAMPLES
        and CARRY_ON_EXAMPLES joined only after a night fight shipped "You break contact
        and the window is four running steps away..." (lane C3, 2026-10-07), and the
        creature-turn consequence example, the repair examples and the owner's intimate
        passages never did. The list now lives beside the examples
        (`prompts.demonstrations`), held there by a test."""
        return narration_mod.demonstration_index(GMAgent._shown_passages(self))

    def _shown_passages(self) -> tuple[str, ...]:
        """The owner's intimate passages this beat was shown, as replies. Read with
        getattr: the index is asked of bare test agents too. Only an intimate decision
        carries passages (`intimate.decide`), so there is nothing else to gate on."""
        demos = getattr(getattr(self, "intimate", None), "demonstrations", None)
        return demos.passages() if demos is not None else ()

    def _copy_refusal(self, line: str) -> str:
        """Why a companion's remark or confidence is refused for copying its own
        demonstration ("" when it does not): the interjection and confide calls are shown
        INTERJECT_EXAMPLES and CONFIDE_EXAMPLES, and their lines never pass through the
        beat's checks, so their retry loops ask this instead."""
        copied = narration_mod.copied_sentences(line, self._echo_index())
        return (f"copies a worked example word for word ({copied[0][:60]!r}) — say it in "
                f"their own words" if copied else "")

    def _known_names(self) -> set[str]:
        """Every name the GM is entitled to use.

        The scene's people, the place and everything containing it, and the world's own
        entities. Anything else in the prose is invented, which is the failure "ground
        every name" exists to catch.
        """
        names = {a.name for a in self.engine.scene.actors.values()}
        names |= {a.heritage for a in self.engine.scene.actors.values() if a.heritage}
        # And the race — the homebrew card sits in `race` with `heritage` blank, and
        # "Asura" was struck as an invented person (2026-09-18) — plus the true names
        # the scene holds behind its descriptors, so a stranger giving his name is not
        # un-named in his own line.
        for a in self.engine.scene.actors.values():
            if a.race:
                names.add(str(a.race).title())
                names.add(str(a.race))
            doc = a._race_doc() if hasattr(a, "_race_doc") else None
            if doc and doc.get("name"):
                names.add(str(doc["name"]))
            if getattr(a, "true_name", ""):
                names.add(a.true_name)
                names |= set(a.true_name.split())
        try:
            world = self.world
            names |= {e.name for e in world.entities.values()}
            names |= {u["name"] for u in world.unwritten}
            names |= {f["name"] for c in world.chronology for f in c.figures}
            # `c.name`: chronology entries are `world.loader.Event` dataclasses. This read
            # `c["name"]` from 2026-08-20, raised TypeError on every call, and the bare
            # `except: pass` below hid it — so every name after this line, every FACTION
            # and the world's own name, was never on the list, and the un-namer was free
            # to strike them as invented. Found 2026-09-25 by the log line that replaced
            # the `pass`, the first time a recording ran.
            names |= {c.name for c in world.chronology}
            names |= {f["name"] for f in world.factions}
            names.add(world.name)
        except Exception:
            # Logged, not passed over: with the world's names missing, the un-namer
            # strips REAL names from the prose as inventions, and nothing said why
            # (2026-09-25).
            import logging

            logging.getLogger("pathfindergm").exception(
                "the world's names could not be read; real names may be un-named")
        # And every capitalised word the world's own prose uses. Titles alone are not the
        # world's vocabulary: measured across two 60-turn runs, `invented-name` fired on
        # 31 tokens and only four were real inventions. The rest were the world's own —
        # Council (184 uses in its prose), Valtorian (107), Kelvaxian (82), Elders (30) —
        # none of which is an *entity*, all of which the world says constantly.
        #
        # Every one of those cost a repair call and asked `polish` to strip real world
        # detail out of the prose, so the check meant to stop invented names was quietly
        # deleting true ones. 940 words for this world, and it contains none of Keldor,
        # Thalassk or Zorath, which were the genuine inventions.
        names |= self._world_vocabulary()
        # And what the player is actually carrying. "Musk Muddle Tincture" is a jar in
        # her own satchel, and `Tincture` was reported as a person the moment she sold
        # one — the catalogue vocabulary covers materials the world sells, not things a
        # character crafted, and the narrator is entitled to name what it can see.
        for actor in self.engine.scene.actors.values():
            for item in (getattr(actor, "stock", {}) or {}).values():
                names.add(str(getattr(item, "name", "")))
                names.add(str(getattr(item, "base", "")))
            # And the spells they can cast. "Prestidigitation" was reported as an
            # invented person the first time one was cast — it is in the app's own spell
            # list, and a wizard naming a spell she has in her book is not inventing
            # anybody. Only what this character knows, not all 3,040: a name is grounded
            # because *she* has it, not because a rulebook somewhere prints it.
            for sid in (list(getattr(actor, "spellbook", []) or [])
                        + list(getattr(actor, "prepared", {}) or {})):
                names.add(str(sid).replace("-", " "))
            # And what they carry, wield, wear and know how to do, by its own name: owner
            # bug 2026-11-17 #8 (frag), "your Lucerne hammer" was un-named into "your the
            # stranger hammer" — the weapon on frag's own sheet.
            things = [*(getattr(actor, "goods", None) or {}),
                      *(getattr(actor, "weapons", None) or ()),
                      *(getattr(actor, "feats", None) or ()),
                      getattr(actor, "armour", ""), getattr(actor, "shield", "")]
            for slot in (getattr(actor, "slots", None) or {}).values():
                things += [t for t in slot or () if isinstance(t, str) and t]
            for thing in things:
                said = str(thing or "").replace("-", " ").strip()
                if said and said != "none":
                    names |= {said, said.title(), said[:1].upper() + said[1:]}
        names |= self._engine_place_names()
        # Peoples and races in the plural too: "Orc" was known and "the two Orcs" was
        # un-named into "the two the stranger" (owner 2026-11-28). Every kind of person —
        # the world's peoples, the races present, the rulebook's races — is a word, never
        # somebody, in any number.
        kinds = {a.heritage for a in self.engine.scene.actors.values() if a.heritage}
        kinds |= {str(a.race).title() for a in self.engine.scene.actors.values() if a.race}
        try:
            from rules import names as names_mod

            kinds |= set(names_mod.peoples(self.world).values())
        except Exception:  # noqa: BLE001 - no world is no world peoples, never a lost turn
            pass
        try:
            from rules import races as races_mod

            kinds |= {str(d.get("name") or k).title()
                      for k, d in races_mod.all_races().items()}
        except Exception:  # noqa: BLE001
            pass
        for kind in {k for k in kinds if k}:
            names.add(kind)
            names |= narration_mod.plurals(kind)
            # "Half-Elves": the plural goes on the last part of a hyphenated people.
            if "-" in kind:
                head, _, tail = kind.rpartition("-")
                names |= {f"{head}-{p}" for p in narration_mod.plurals(tail)}
        # The rules' own words: the six abilities and the skills ("Charisma" was un-named
        # in frag's game, #8).
        from rules import tables

        names |= set(tables.ABILITY_FULL.values())
        names |= {k.title() for k in tables.SKILLS} | {k.split()[0].title() for k in tables.SKILLS}
        # And the coin the engine names in its tells (`goods.coins_here`, the coin-names
        # ruling). Live 2026-11-15, a sale at Zhilvarnia: "Eldrida" read as an invented
        # person and the page said "18 the stranger platinum pieces".
        try:
            for coin in self.engine._coins_here() or ():
                said = str((coin or {}).get("name") or "")
                names.add(said)
                names |= {w for w in said.split() if w[:1].isupper()}
        except Exception:  # noqa: BLE001 - no coin table is no coin names, never a lost turn
            pass
        return {n for n in names if n}

    def _described(self, ref: str) -> str:
        """How the page names somebody in the scene when the narrator gave them a name the
        world does not know: their own name if the player knows it, else their description
        with their people in it — "the orc commoner", never a placeholder (owner
        2026-11-28)."""
        actor = self.engine.scene.actors.get(ref)
        if actor is None or actor.is_pc:
            return ""
        name = " ".join(str(actor.name or "").split())
        if not name:
            return ""
        if name[:1].isupper() and not re.match(r"(?i)(?:the|a|an)\s", name):
            return name                     # a proper name the player already knows
        body = re.sub(r"(?i)^(?:the|a|an)\s+", "", name)
        people = str(getattr(actor, "heritage", "") or "").strip()
        if people and people.lower() not in body.lower():
            body = f"{people.lower()} {body}"
        return f"the {body}"

    def _whose_name(self, text: str):
        """`unname_strangers`' `who`: the scene ref a flagged name belongs to.

        The prose call's own speaker tags first, free: a name standing in the attribution of
        a line whose `<say who=…>` named a person IS that person ("'Back off,' Varl
        growls" with who=c5). Only an untagged name costs one closed question, offered the
        scene's own people (`interpret.whose_name`)."""
        from . import interpret, speech as speech_mod

        scene = self.engine.scene
        people = {ref: self._described(ref) for ref, a in scene.actors.items()
                  if not a.is_pc and not getattr(a, "dead", False)}
        people = {r: lab for r, lab in people.items() if lab}
        quotes = speech_mod.spans(text)

        def who(name: str, sentence: str) -> str:
            for a, b in quotes:
                rec = speech_mod.speaker(self.last_said, text[a + 1:b - 1])
                ref = (rec or {}).get("who", "")
                if ref not in people:
                    continue
                # The attribution: the words just outside the line, up to its sentence end.
                after = re.split(r"[.!?]", text[b:b + 80])[0]
                before = re.split(r"[.!?\"“”]", text[max(0, a - 80):a])[-1]
                if re.search(rf"\b{re.escape(name)}\b", after + " " + before):
                    return ref
            return interpret.whose_name(name, sentence, people)

        return who

    def _engine_place_names(self) -> set[str]:
        """The places the engine itself made or offers, by name.

        Measured on the 2026-09-30 playtest (item 11): the Velvet Veil was a place the
        player founded (`scene.founded`), and none of the engine's own places were on the
        known list — only the world's entities were — so "Velvet" read as an invented name
        and the un-namer printed "the stranger Veil" twice. The places are the brief's
        own (`engine.places()`, which carries the founded and ventured ground), every
        founded place in any settlement, the exits row's destinations
        (`play.exits.ways_from`, the roads' far ends) and the counters' labels at this
        settlement's market. Each source is read on its own: one that fails costs only
        its names."""
        import logging

        log = logging.getLogger("pathfindergm")
        scene = self.engine.scene
        names: set[str] = set(self._place_names())
        for p in getattr(scene, "founded", None) or []:
            if isinstance(p, dict) and p.get("name"):
                names.add(str(p["name"]))
        try:
            from play.exits import ways_from

            for rows in ways_from(self.engine, self.world, [scene.at]).values():
                names |= {str(r.get("name") or "") for r in rows}
        except Exception:  # noqa: BLE001 — a missing exits row is a missing name, no more
            log.debug("known names: the exits row could not be read", exc_info=True)
        try:
            from rules import market

            location = self.world.get(scene.location_id) if self.world else None
            if location is not None:
                for counter in market.counters(location):
                    names |= {str(counter.label or ""), str(counter.title or "")}
        except Exception:  # noqa: BLE001
            log.debug("known names: the counters could not be read", exc_info=True)
        return {n for n in names if n}

    # id(world) -> (the world, the ingredient table, the words). Both objects are HELD
    # and compared with `is` (review 2026-11-11): keyed on a bare id(), a world that was
    # freed and another loaded at the same address answered with the first one's words.
    # The ingredient table is part of it because its names are folded in below — a
    # table rebuilt for a homebrew herb must not go on being read as the old one.
    _VOCAB: ClassVar[dict[int, tuple]] = {}
    _CAPITALISED = re.compile(r"\b[A-Z][a-zA-Z'’-]{2,}\b")

    def _world_vocabulary(self) -> set[str]:
        """Capitalised words the world file itself uses, cached per world.

        Cached because it is a walk over every entity's prose and the answer only changes
        when the world file does, which does not happen while the app is running.
        """
        world = self.world
        key = id(world)
        try:
            from rules import ingredients as ing_mod

            herbs = ing_mod.all_ingredients()
        except Exception:
            logging.getLogger(__name__).exception("the ingredient catalogue did not load for the vocabulary")
            herbs = None
        got = GMAgent._VOCAB.get(key)
        if got is not None and got[0] is world and got[1] is herbs:
            return got[2]

        found: set[str] = set()
        try:
            chunks = [world.name or "", str(world.secret or "")]
            chunks += [str(v) for v in (world.premise or {}).values()]
            for e in world.entities.values():
                chunks += [e.name or "", str(getattr(e, "summary", "") or ""),
                           str(getattr(e, "prose", "") or "")]
                chunks += [str(v) for v in (getattr(e, "facts", {}) or {}).values()]
                for s in (getattr(e, "sections", []) or []):
                    chunks.append(str(s if isinstance(s, str) else s.get("text", "")))
            for chunk in chunks:
                found |= set(GMAgent._CAPITALISED.findall(chunk))
                # Every word the world uses, in lowercase: a capitalised token is
                # invented only if its lowercase form appears nowhere in the world's
                # text. "the Reeve's men" was struck (2026-09-18, item 11) because the
                # export says "reeve" in lowercase and the model title-cased it — the
                # same class as the Council/Elders false positives, 27 of 31 flags.
                # `invented_names` lowercases what it is handed, so these plain words
                # are allowed by the same comparison the names are.
                found |= {w for w in re.findall(r"[a-z][a-z'-]{3,}", chunk.lower())}
        except Exception:
            logging.getLogger(__name__).exception("the world's words did not load for the vocabulary")
            pass
        # And the things the game itself ships. "Hypericum" and "Wolfweed" were reported
        # as invented people: they are herbs in `content/ingredients`, which the narrator
        # is entitled to name and which no *world* file mentions. A shelf the app carries
        # is not a name from nowhere.
        try:
            for i in (herbs or {}).values():
                found |= set(GMAgent._CAPITALISED.findall(str(getattr(i, "name", ""))))
        except Exception:
            logging.getLogger(__name__).exception("the herb names did not load for the vocabulary")
            pass
        try:
            from rules import market as market_mod

            for m in market_mod.everything_priced():
                found |= set(GMAgent._CAPITALISED.findall(str(getattr(m, "name", ""))))
        except Exception:
            logging.getLogger(__name__).exception("the priced goods did not load for the vocabulary")
            pass
        # Bounded, now that an entry keeps its world alive: `load_cached` holds four.
        if len(GMAgent._VOCAB) >= 8:
            GMAgent._VOCAB.clear()
        GMAgent._VOCAB[key] = (world, herbs, found)
        return found

    def _pc_pronouns(self) -> str:
        pc = self.engine.scene.pc()
        return str(getattr(pc, "pronouns", "") or "") if pc else ""

    def _pc_gender(self) -> str:
        """What they are, which the second person never says. See `narration.wrong_body`."""
        pc = self.engine.scene.pc()
        return str(getattr(pc, "gender", "") or "") if pc else ""

    def _player_dead(self) -> bool:
        """The player's character is dead (`planned.player_dead`, the one test)."""
        from . import planned

        return planned.player_dead(self.engine)

    def _other_names(self) -> tuple:
        """Everybody in the scene who is not the player, so a pronoun near their name
        is not read as one of the player's."""
        return tuple(a.name for a in self.engine.scene.actors.values()
                     if not a.is_pc and a.name)

    def _here_name(self) -> str:
        """The name of the place the party is standing in, as the engine holds it."""
        try:
            here = self.engine.here()
        except Exception:      # noqa: BLE001 — a scene with no location has no answer
            return ""
        return str(getattr(here, "name", "") or "")

    def _place_names(self) -> tuple:
        """Every place that exists where the party is, by name — the same list the brief
        states as "THE PLACES HERE (the only ones that exist)". Two readers of one fact:
        the model is told them, and the review checks the prose against them."""
        try:
            return tuple(str(p.name) for p in self.engine.places() if p.name)
        except Exception:      # noqa: BLE001
            return ()

    def _body_count(self) -> dict:
        """Who is standing and who is whole, for the prose reviewer to check against.

        Read off the engine at the moment the prose is judged, never carried forward:
        the whole point is that it is the authority. `alive` means conscious and on
        their feet; `hurt` means anything has actually touched them, which includes
        conditions, so a narrator may say a held creature is straining and may not say
        an untouched one is bleeding.

        The PC is left out. `second_person_narrator` owns how the player is written and
        a player reading "you collapse" about their own 70 hit points has a different
        complaint from the one this answers.
        """
        out = {}
        for ref, a in self.engine.scene.actors.items():
            if a.is_pc or not a.name:
                continue
            try:
                alive = self.engine.scene.conscious(ref)
            except AttributeError:
                alive = (a.hp or 0) > 0
            # A role (`bystander`) is a condition on the sheet and not a wound: it
            # must not let the prose bleed an untouched merchant.
            touched = [c for c in (getattr(a, "conditions", None) or [])
                       if not str(getattr(c, "key", "")).startswith("bystander")]
            hurt = ((a.hp or 0) < (a.hp_max or 0)
                    or bool(touched)
                    or bool(getattr(a, "nonlethal", 0)))
            out[a.name] = {"alive": bool(alive), "hurt": bool(hurt)}
        return out

    def _alone(self) -> bool:
        """Whether the player has nobody standing beside them.

        Deliberately generous about what counts as company: anybody else still on their
        feet, friend or foe, and the check stays quiet. Only when the player is the last
        one upright is "your companion's next swing" certainly an invention — which is
        exactly the scene it was measured in, a tavern with one thug at -5 hp.
        """
        others = [a for r, a in self.engine.scene.actors.items()
                  if not a.is_pc and not a.is_down]
        return not others

    def _page_pass(self, text: str, earlier: list[str] | None = None, *,
                   repeats: bool = True) -> tuple[str, list[str]]:
        """The deterministic page checks, the same for every passage a model writes: the
        first draft, each polish candidate, and the beat again after the repairs.

        The schema cut, the brief's refs, the stutter, a sentence the grammar closed
        mid-word, and (with `repeats`) beats copied from the earlier ones. Returns (text,
        notes). Before item 19 these ran once, on the first draft, and a rewrite went
        straight to the page: Guardrails' sequential validators have the same hole — a
        `fix` flows on to later validators and is never shown to the earlier ones
        (docs/turn-pipeline-2026-10-03.md); Instructor re-validates the whole model on
        every attempt, which is the shape adopted here."""
        notes: list[str] = []
        text, bled = narration_mod.cut_schema_bleed(text)
        if bled:
            notes.append(f"schema bled into the prose: cut from {bled[0]!r}")
        text, tagged = narration_mod.strip_ref_tags(text)
        if tagged:
            notes.append(f"the brief's refs on the page: stripped {tagged}")
        text = narration_mod.destutter(text)
        undoubled = narration_mod.undouble(text)
        if undoubled != text:
            notes.append("a doubled word said once")
            text = undoubled
        text, twice = narration_mod.drop_said_twice(text)
        if twice:
            notes.append(f"said twice in one passage: cut {twice[0][:60]!r}")
        opened = narration_mod.mend_orphan_close(text)
        if opened != text:
            notes.append("a line with no opening mark given one")
            text = opened
        text, gone = narration_mod.trim_unfinished(text)
        if gone:
            notes.append(f"cut off mid-sentence: trimmed {gone[:60]!r}")
        if repeats:
            text, cut = narration_mod.drop_repeated_beats(text, earlier)
            if cut:
                notes.append(f"repeated beats: cut {cut}")
        return text, notes

    def _anyone_but_the_party(self) -> bool:
        """Whether anybody stands here who is not the player or travelling with them: a
        body of any kind on the map, the fallen too (`rules.states.TRAVELS_WITH_YOU`)."""
        from rules import states

        return any(not a.is_pc and not a.has_state(states.TRAVELS_WITH_YOU)
                   for a in (getattr(self.engine.scene, "actors", None) or {}).values())

    def _groom(self, text: str, *, earlier: list[str] | None = None,
               min_chars: int = 0, max_chars: int = 0, player_input: str = "",
               brief: str = "", hand_back: bool = True, claims: bool = True,
               rewrite: bool = True, backed=(),
               deaths: list[dict] | None = None,
               pull: dict | None = None,
               claim: str = "",
               blows: list[dict] | None = None,
               cast: list[str] | None = None,
               fire_context: str | None = None,
               facts: list[str] | None = None,
               acting: str = "",
               changes: list[dict] | None = None,
               ctx: "BeatContext | None" = None,
               outcomes: list | None = None,
               whole_rewrite: bool = True) -> tuple[str, list[str], list[Attempt]]:
        """Every mechanical treatment a piece of GM prose gets, in one place.

        `acting` names the creature whose turn this prose is, on an NPC's turn; empty on
        the player's. It arms the `wrong-actor` check and its repair.

        `whole_rewrite=False` keeps every repair but the whole-beat one (`polish`): a
        planned beat (gm/planned.py), which that rewrite would turn back into free prose.
        `rewrite=False` turns off the sentence-sized repairs too.

        `ctx` is the beat as the narrator checks read it (gm/checks, `BeatContext`), built
        by each of the four callers. With it, the registered checks run once the
        attribution exists (`_truth_pass`); without it — a test, a tool — they do not run
        and nothing else changes.

        `changes` is this turn's effect records (`_changes_from`): what left a hand and
        what condition landed, so the state-claims check can tell reporting from
        invention. None before the dice — setup prose and an NPC's opener — where
        nothing has changed yet and every drop or stun the prose writes is its own.

        There used to be four copies of this chain and they had drifted — the census over
        all seven saved campaigns found that `npc_turn` prose reached the transcript with
        no review at all, and the consequence call had no third-person check for months.
        One rule, one home, per CLAUDE.md's own law about rules with more than one copy.

        Order matters and is deliberate:
          1. `destutter` first, so every sentence-splitting detector below reads repaired
             punctuation — the stray period in "My chest is. muscular" once broke the
             ownership detector itself.
          2. `drop_repeated_beats` before review, so the length floor and the hand-back
             backstop judge the post-cut text.
          3. the claim repair, then the one model rewrite (`polish`).
          4. the deterministic backstops, which run whether or not the rewrite landed —
             46% of everything the reviewer caught used to ship anyway, because the
             rewrite losing was the end of the road.
        """
        repairs: list[str] = []
        attempts: list[Attempt] = []
        # The beat's tells gate for every repair below (`_tells_refuse`); None without a
        # context (a test, a tool) or with the tells check off, and then nothing is asked.
        self._turn_gate = tells_gate(self, ctx) if ctx is not None else None
        if not text:
            return text or "", repairs, attempts

        text, page_notes = self._page_pass(text, earlier)
        repairs += page_notes
        text = judgement.name_refs(text, self.engine.scene)
        cast = " ".join(a.name for a in self.engine.scene.actors.values())
        text = narration_mod.strip_example_cast(text, f"{player_input} {cast}")
        if claims:
            # The player hidden (rules/awareness.py) is a fact the engine holds, not a
            # roll this beat made: "you stay unnoticed" reports it on every turn it is
            # true, not only the turn the Stealth check was rolled. Before 2026-10-30 it
            # was cut on all the turns after the check (intents.py's stealth row).
            pc = self.engine.scene.pc()
            if pc is not None and pc.has_state("state.hidden"):
                backed = frozenset(backed or ()) | claims_held_by_hiding()
            text, claim_repairs, claim_attempts = self._repair_outcome_claims(
                text, backed, restrained=self._anyone_held())
            repairs += claim_repairs
            attempts += claim_attempts

        # A legacy campaign's woven-in people count as known from here down, so the
        # reviewer stops burning rewrites on Vorgath and the un-namer leaves him be.
        extra = narration_mod.established_names(earlier)
        # The turn's own tells light what they say burned: owner bug 2026-11-17 #4 (frag,
        # the settling tank), the room's trace "the beams are charcoal … the fire came
        # from the way in" was written and cut as fire from nowhere — the guard read the
        # place's brief and the earlier beats, never this turn's tells.
        told = [str(getattr(o, "tell", "") or "") for o in outcomes or ()] + list(facts or ())
        # Kept by its own name: `told` is the outcomes below, and was the names
        # `give_the_name` gave by the time the fire and crowd cuts read it as the tells.
        tells = told
        # And any name the engine's own tells this turn used: the narrator was fed it
        # (playtest 2026-11-20 #12, "6× Glow Mote" in the tell was un-named on the page).
        extra = extra | narration_mod.established_names(told, minimum=1)
        if rewrite and whole_rewrite:
            text, p_repairs, p_attempts = self.polish(
                text, earlier=earlier, min_chars=min_chars, max_chars=max_chars,
                player_input=player_input, scene_brief=brief, extra_known=extra,
                facts=facts, ctx=ctx,
                deaths=deaths, pull=pull, claim=claim, blows=blows,
                # What could have lit anything: the place's brief and the recent
                # beats. None when the caller had no brief (a consequence line),
                # and the fire finding is not judged.
                fire_context=(" ".join([brief, *told] + list(earlier or []))
                              if brief else fire_context))
            repairs += p_repairs
            attempts += p_attempts

        # The beat read once, into closed answers (gm/beat_reader.py, docs/beat-reader.md):
        # who every person mention is — declared for the checks below to read instead of
        # guessing from names, as gm/mentions.py's labeller did — who speaks each line,
        # who is new and whether they are here, the names the page gives, and the places
        # and people a speaker told of. After the rewrite, which is the last thing to
        # change most of the text; a sentence cut or rewritten after this is not in the
        # reading, and the checks fall back to their guess. The aftermath applies the
        # rest (play/aftermath), reading it as `ctx.attribution`.
        from . import beat_reader

        # Who this beat's own outcomes took out of the scene (`Scene.gone_in`): the grioth
        # that gave way was gone before its going was written, and its "towering figure"
        # was read as a newcomer and made a Gnome (owner's report, 2026-10-27).
        # And whoever left this place within the hour (`Scene.gone_lately`): the beat
        # after a going still talks of them.
        told = list(outcomes or ()) or list(getattr(ctx, "outcomes", None) or ())
        scene = self.engine.scene
        gone: dict = {}
        if hasattr(scene, "gone_in"):
            for g in scene.gone_in(told) + scene.gone_lately():
                gone.setdefault(g["ref"], g)
        self.attribution = beat_reader.read(
            text, self.engine.scene, engine=self.engine, said=self.last_said,
            acting=acting, facts=facts,
            model=self.prose_model, host=self.prose_host,
            provider=self.prose_provider, api_key=self.prose_key,
            gone=list(gone.values()))
        if self.attribution.mentions:
            self.mention_rows.append(self.attribution.as_log())
        # The narrator checks (gm/checks): here and not inside `review()`, because
        # `review()` runs only in `polish`, only when there is a rewrite, and before this
        # attribution exists (docs/fix-interfaces.md §1.1 P2). The context is brought up
        # to the draft as it now stands, with what the rewrite's tags said.
        if ctx is not None:
            from dataclasses import replace

            ctx = replace(ctx, text=text, attribution=self.attribution,
                          said=tuple(dict(r) for r in self.last_said))
            text, truth, truth_attempts = self._truth_pass(ctx)
            repairs += truth
            attempts += truth_attempts
            # What the checks found false against the engine and took off the page: the
            # aftermath makes nobody out of it (docs/narrator-after-defeat.md).
            if isinstance(self.attribution, beat_reader.Reading):
                self.attribution.strike(text)
        # The page as the read back last saw it (with its own repairs in), so the state
        # claims below know which sentences were written after it (`unread`).
        read_text = text
        # A name on the wrong person — the words name one man, the sentence is about
        # another: one targeted rewrite (stage 3 of the note).
        if self.attribution.misnamed():
            text, fixed, fix_attempts = self._repair_misnamed(text, self.attribution)
            repairs += fixed
            attempts += fix_attempts
        attribution = self.attribution
        # A broken construct (the owner's house rule, 2026-10-01) is as inert as a corpse:
        # at exactly 0 hp the "hp < 0" test missed it, and a replay's broken spy tilted its
        # head and glowed on the page. And below 0 is dying, not dead (CRB p.191): the
        # `hp < 0` half cut a dying bandit's groan as a dead man acting (ponytail audit
        # #18). One predicate for every site here, `states.lifeless`.
        from rules import states as states_mod

        dead_refs = {r for r, a in self.engine.scene.actors.items()
                     if not a.is_pc and states_mod.lifeless(a)}

        def _alive(sentence: str, words: str) -> bool:
            ref = attribution.who(sentence, words)
            return ref is not None and ref not in dead_refs

        # Before the stranger-renamer, which once half-mangled a leaked option list
        # into "the stranger: * the onlooker off your opponent * ..." — cutting the
        # leak first means there is nothing garbled left to rename.
        # `state.down.dead`, the leaf and not the family: this cuts any sentence in
        # which a named actor does something a corpse could not, so widening it to
        # `state.down` would stop an unconscious NPC stirring or groaning and stop a
        # petrified one being carried. What was missing is the other direction — a
        # Constitution-drained corpse at full hit points, which `hp <= 0` cannot see,
        # and which went on acting in every paragraph for the rest of the session.
        dead = [a.name for r, a in self.engine.scene.actors.items()
                if not a.is_pc and states_mod.lifeless(a)]
        # Whoever died THIS turn keeps their killing sentence (see the function): the
        # cut used to delete "the sailor crumples to the deck" as a dead man acting,
        # which is how every one-punch kill ended in the same appended template.
        # And the living beside them: a name the dead share with somebody standing is not
        # a corpse acting (two "thug"s, one dead — the 2026-09-27 fight audit).
        living = [a.name for a in self.engine.scene.actors.values()
                  if not a.is_pc and not states_mod.lifeless(a)]
        # The engine's own lines this turn, by an actor still alive: a corpse in them is
        # worked on, never working (the harvest line cut as the wolf acting, 2026-11-04).
        # By the outcome's `actor` ref — the role the record holds, never the words.
        engine_lines = [
            sent for o in told
            if narration_mod._field(o, "actor")
            and narration_mod._field(o, "actor") not in dead_refs
            for sent in narration_mod._sentences(
                narration_mod.page_line(str(narration_mod._field(o, "tell") or "")))]
        pc_now = scene.pc() if hasattr(scene, "pc") else None
        text, risen = narration_mod.cut_dead_men_walking(
            text, dead, fresh=[str(d.get("name") or "") for d in (deaths or [])],
            living=living, spare=_alive, engine_lines=engine_lines,
            player_names=[getattr(pc_now, "name", "")] if pc_now is not None else ())
        # A claim the engine holds false, written as true anyway: the sentences that
        # make the player a god are cut and the world's answer is written in their
        # place, from a pool that never repeats twice running. The rewrite above had
        # its chance; this is the backstop under it.
        if claim:
            text, granted = narration_mod.cut_granted_nature(
                text, claim, self._other_names(), said=self.engine.scene.said)
            if granted:
                repairs.append(f"the claim was made true: cut {len(granted)} sentence(s) "
                               f"and wrote the world's answer")
        if risen:
            repairs.append(f"the dead stayed dead: cut {len(risen)} sentence(s)")
            if isinstance(attribution, beat_reader.Reading):
                attribution.strike_sentences(risen)
        # A door the dice held, opened anyway after the rewrite: cut from the opening on.
        text, forced = narration_mod.hold_the_door(text, getattr(self, "doors", None))
        if forced:
            repairs.append("the door stayed shut: cut the beat from where the prose opened it")
        # A purchase settled in the prose, after the rewrite: the handing-over is cut and
        # the keeper showing the goods is kept (the screen is where the coin moves).
        text, handed = narration_mod.keep_the_goods(text, getattr(self, "buying", ""))
        if handed:
            repairs.append(f"the sale waits for the screen: cut {len(handed)} sentence(s)")
        text, leaked = narration_mod.strip_leaked_options(text)
        if leaked:
            repairs.append(f"option menu leaked into prose: cut {len(leaked)} "
                           f"sentence(s)")
        # A name somebody gives is the one the world holds for them — settled BEFORE
        # the un-namer, which struck "Kaelen" inside the stranger's own introduction
        # (2026-09-18). The expected names are the true names behind the descriptors.
        expected = {}
        for a in self.engine.scene.actors.values():
            if not a.is_pc and getattr(a, "true_name", "") and a.true_name != a.name:
                for w in narration_mod._name_stems(a.name) if hasattr(narration_mod, "_name_stems") else []:
                    expected[w] = a.true_name
                expected.setdefault((str(a.name).split() or [""])[-1].lower(), a.true_name)
        text, settled = narration_mod.settle_introductions(
            text, expected,
            # What the story has already said: a name the player was told earlier is
            # not swapped out for the pool's when its bearer finally says it.
            established=" ".join(str(b) for b in (earlier or [])))
        if settled:
            repairs.append(f"the name given is the world's: {', '.join(settled)}")
        # Asked for his name and the beat gave none: he says it himself. The brief was
        # told the name this turn, through the `names_for` argument the view fills from
        # `names_asked_for`; this is the backstop under that — a model with nothing to
        # give refuses, and a refusal
        # for no reason is the bug reported on 2026-09-19. Only the willing get a line —
        # `names_asked_for` returns "" for anyone whose attitude refuses.
        offers = []
        for ref, given in judgement.names_asked_for(self.engine.scene, player_input).items():
            who = self.engine.scene.actors.get(ref)
            if given and who is not None:
                offers.append((str(who.name), given))
        text, named = narration_mod.give_the_name(text, offers)
        if named:
            repairs.append(f"asked and not answered: {', '.join(named)} gives their name")
        # Asked something, and the beat stopped before the answer (owner, 2026-10-01):
        # one small call for the spoken answer alone. After every cut above — in both
        # measured cases our own grooming lost the answer — and before the un-namer, so
        # a name the answer invents is held to the world like any other. Player turns
        # only, and only where a rewrite is allowed at all.
        if rewrite and not acting and player_input and player_input != prompts.CARRY_ON:
            asked = self._who_was_asked(player_input, outcomes)
            if asked is not None and not narration_mod.answered(
                    text, asked.ref, self.last_said, player_input):
                text, answer_notes, answer_attempts = self._answer_the_question(
                    text, asked, player_input, brief,
                    left_behind=asked.ref not in self.engine.scene.actors)
                repairs += answer_notes
                attempts += answer_attempts
        # Declared, and the beat picked up after it (owner, 2026-10-01): a deed the player
        # wrote that is nowhere on the page is written, as it played out, where it
        # happened. The same place as the answer and for the same reasons — after every
        # cut, before the un-namer — and only on the player's own turn prose, the one
        # caller that hands over the turn's `outcomes`.
        # Whether a deed is on the page is the deed reader's to say (gm/deed_reader.py,
        # owner 2026-10-05: "narrator does not describe my actions"); the cue words below
        # it judge only when the reader is off or failed.
        if (rewrite and not acting and outcomes is not None and player_input
                and player_input != prompts.CARRY_ON):
            owed, unshown = self._deeds_unshown(text, player_input, outcomes)
            if unshown and ctx is not None and getattr(ctx, "planned", False):
                unshown, said_by_slot = said_by_its_slot(unshown, outcomes, ctx.slots,
                                                         self.engine.scene.pc())
                if said_by_slot:
                    repairs.append("declared and not shown: "
                                   + "; ".join(said_by_slot)
                                   + " — the player's say slot tells it: left")
            if unshown:
                from .checks import refused_deed as _refused_deed

                text, deed_notes, deed_attempts = self._show_declared(
                    text, unshown, player_input, earlier=earlier, brief=brief,
                    facts=facts, known=self._known_names() | extra,
                    shown=[d for d in owed if d not in unshown],
                    whole=len(unshown) == len(owed),
                    undone=tuple(s for s, _why in _refused_deed.undone(
                        getattr(self, "reading", None), player_input, self.engine.scene,
                        outcomes)))
                repairs += deed_notes
                attempts += deed_attempts
        # And the player's own blows the engine rolled this turn: every one on the page,
        # in the beat that answers it (2026-10-16). The deeds above leave a fight's attacks
        # alone — "the blow's own checks own that page" — and no check did own it: the
        # report's round two rolled the player's dagger thrust, a miss (6 against AC 10),
        # and the beat never named the dagger or the miss, writing an invented
        # grip on the player's throat instead. The same reader, asked of the engine's own
        # line for each blow; the button turn (combat panel, `player_text` "") included.
        if rewrite and not acting and outcomes is not None:
            text, blow_notes, blow_attempts = self._show_blows(
                text, outcomes, player_input, earlier=earlier, brief=brief,
                known=self._known_names() | extra)
            repairs += blow_notes
            attempts += blow_attempts
        # A band the ledger booked keeps the word it was booked under: soldiers do not
        # become raiders between one paragraph and the next (2026-09-19, item 30). Before
        # the un-namer, which works on names rather than roles.
        text, drifted = judgement.hold_the_booked_word(self.engine.scene, text)
        if drifted:
            repairs.append(f"the word they were booked under: {', '.join(drifted)}")
        known = self._known_names() | extra
        text, unnamed = narration_mod.unname_strangers(
            text, known, who=self._whose_name(text), describe=self._described)
        if unnamed:
            repairs.append(f"people from nowhere: un-named {', '.join(unnamed)}")
        if narration_mod.narrator_in_first_person(text):
            text, fp = narration_mod.second_person_narrator(text)
            if fp:
                repairs.append(f"narrator in the scene: swapped {', '.join(fp)}")
        # A creature's turn told as somebody else's — before the swap below, which would
        # otherwise turn "swinging your blade toward Kesst Vayr" into "toward you" and
        # hide the inversion inside a sentence that reads as sound.
        if acting and not whole_rewrite:
            # A planned turn (`_narrate_turn_planned`) is held to its tells slot by slot
            # (the tells check and its slot remake), so the whole-passage rewrite is not
            # run on it — it is the same free rewrite `whole_rewrite=False` exists to keep
            # off a planned beat. Measured on the plan lane's bench (2026-11-04): the one
            # scored error left in 16 planned enemy turns was this rewrite's own, on a
            # turn whose only tell was a refusal ABOUT the player ("Corvin T. has no ability
            # called Booming Voice"), so "you" was the tell's own subject and the detector
            # fired on a true page. What the detector says is kept, for the turn log.
            pc = self.engine.scene.pc()
            seen = narration_mod.wrong_actor(text, acting, pc.name if pc else "",
                                             tuple(self._other_names()))
            if seen:
                repairs.append(f"wrong actor seen: {seen[0][1]} — left to the slots' "
                               f"tells check, not rewritten")
        elif acting:
            text, turned, turn_attempts = self._repair_wrong_actor(text, acting, facts)
            repairs += turned
            attempts += turn_attempts
        pc = self.engine.scene.pc()
        if pc is not None:
            text, named = narration_mod.pc_to_second_person(text, pc.name)
            if named:
                repairs.append(f"the player narrated by name: {named} swap(s) "
                               f"to second person")
        # What a hand holds and a body suffers, set against the state and this turn's
        # effect records (gm/state_claims.py). After the name swap, so "your" is the
        # player's; after the rewrite, so the prose it judges is the prose that ships.
        from . import beat_verify

        read_back = ctx is not None and beat_verify.asks_bodies(ctx)
        text, held, held_attempts = self._repair_state_claims(
            text, changes, read_back=read_back,
            unread=tuple(s for s in narration_mod._sentences(text)
                         if s not in set(narration_mod._sentences(read_text)))
            if read_back else ())
        repairs += held
        attempts += held_attempts
        # Agency is a fact of the tell. When every blow this turn was somebody else's
        # and the prose still swings the player's blade, the sentences go and the
        # plain tell stands — the free backstop under `wrong-hands`, the one that
        # runs on the NPC turn where the rewrite never does.
        text, handed = narration_mod.right_hands(text, blows)
        if handed:
            repairs.append(f"wrong hands: cut {len(handed)} sentence(s) that gave the "
                           f"player somebody else's blow")
        # And a spell the engine did not cast: cut, the same shape and for the same reason.
        # The engine is the only thing that casts a spell, so prose asserting one it did
        # not cast is asserting an outcome that never happened — measured on the player's
        # own screen, a level 1 cleric's "wall of flame at 6th level" with the slots panel
        # still reading full afterwards (item 25).
        text, uncast = narration_mod.cut_uncast_spells(text, cast)
        if uncast:
            repairs.append(f"a spell nobody cast: cut {len(uncast)} sentence(s)")
        # And a blow landed on the turn the fight was only declared: cut, the
        # declaration standing in its place.
        text, early = narration_mod.cut_premature_blows(text, blows)
        if early:
            repairs.append(f"swing not yet struck: cut {len(early)} sentence(s) that "
                           f"landed a blow before any die was rolled")
        # Fire with nothing to light it, when the rewrite left it standing: cut. Judged
        # only with a brief in hand, the same gate the finding has.
        lit_by = (" ".join([brief, *tells] + list(earlier or [])) if brief else fire_context)
        if lit_by is not None:
            text, lit = narration_mod.cut_fire_from_nowhere(text, lit_by)
            if lit:
                repairs.append(f"fire from nowhere: cut {len(lit)} sentence(s)")
        # A crowd where the map holds nobody but the party and the engine laid no crowd
        # (rules/crowds.py): cut (owner bug 2026-11-17 #7). The engine's crowd is the half
        # the owner asked for on 2026-11-18 — without it every market read deserted.
        from rules import crowds as crowds_mod

        walked = self._walked_through(outcomes)
        text, crowd = narration_mod.cut_crowd_from_nowhere(
            text, self._anyone_but_the_party()
            or crowds_mod.standing(self.engine.scene) is not None, " ".join(tells),
            told=tells, places=walked)
        if crowd:
            repairs.append(f"crowd from nowhere: took the crowd out of {len(crowd)} "
                           f"sentence(s)")
        # Every model call above this line wrote words onto the page after the page
        # checks ran: the rewrite, the sentence repairs, the answer, the deeds, the
        # renamed and the restated. Item 19 (2026-10-03) shipped a polish with "(c1)" and
        # "(c4)" on it and "…sell you a'. What do you do?" — both cut from a first draft
        # without a thought, neither looked for again. So the page pass runs once more,
        # before the hand-back is judged (the repeat cut is the draft's alone: a repair
        # that names what an earlier beat named is not a replayed beat).
        text, late = self._page_pass(text, repeats=False)
        repairs += [f"after the repairs, {n}" for n in late]
        text, outsourced = narration_mod.fix_hand_back(text)
        if outsourced:
            repairs.append(f"asked the player to narrate: replaced {outsourced!r}")
        if self._player_dead():
            # The beat ends on the death: the death screen takes the turn
            # (`views._the_player_died`), and a dead man is offered nothing. All 7 gallows
            # pages of the 2026-11-05 final rerun ended "What do you do?".
            text, gone = narration_mod.drop_hand_back(text)
            if gone:
                repairs.append(f"the player's character is dead: took off {gone!r}")
        elif hand_back:
            # Beats end on the scene (owner, 2026-11-28): the input box hands the turn
            # back, and a closing question the narrator wrote is taken off.
            text, gone = narration_mod.end_on_the_scene(text)
            if gone:
                repairs.append(f"beats end on the scene: took off {gone!r}")
        text, swapped = narration_mod.right_body(text, self._pc_gender(),
                                                 self._other_names())
        if swapped:
            repairs.append(f"wrong body: replaced {', '.join(swapped)}")
        # The player is never "the beast" in narration when everyone else here is a
        # person: the noun can only mean them, and their name is what it becomes.
        if pc is not None:
            people_only = all(
                (a.from_template in ("guildhand", "watchman", "thug", "") or a.world_entity_id
                 or (a._race_doc() or {}).get("type", "humanoid") in ("humanoid", "outsider", ""))
                and int((a.abilities or {}).get("int", 10) or 10) > 2
                for a in self.engine.scene.actors.values() if not a.is_pc)
            text, beasts = narration_mod.creature_nouns_for_pc(
                text, pc.name, people_only, acting=acting,
                whose=attribution.who, pc_ref=pc.ref,
                grounded=" ".join([str(f) for f in (facts or [])]
                                  + [str((pull or {}).get(k) or "") for k in ("title", "fact")]))
            if beasts:
                # Into the player's own person, like every other mention of them: this
                # ran after the name swap above, so the name it wrote stayed a name on
                # the page and `third-person-pc` fired on our own repair.
                text, _ = narration_mod.pc_to_second_person(text, pc.name)
                repairs.append(f"the player called a creature: replaced {', '.join(beasts)}")
        # Nobody left standing means nobody "presses forward". Measured: the engine
        # printed "The fight is over" under prose that had officials regaining their
        # composure and pressing forward — combatants the scene never contained. The
        # cut runs only when the scene is genuinely empty of living opposition, so a
        # real second wave (spawned, existing) is never touched.
        alone = not [a for r, a in self.engine.scene.actors.items()
                     if not a.is_pc and not a.is_down]
        if alone:
            text, ghosts = narration_mod.cut_phantom_opposition(text)
            if ghosts:
                if isinstance(attribution, beat_reader.Reading):
                    attribution.strike_sentences(ghosts)
                repairs.append(
                    f"phantom opposition: cut {len(ghosts)} sentence(s) of enemies "
                    f"who are not in the scene")
        # The last thing on every door: no number this turn rolled or dealt stays on the
        # page. Live 2026-10-17: "piercing his flesh for 5 damage" shipped from the blow
        # pass; every backstop now writes `page_line`, and this is the guard under a
        # rewrite or a backstop that forgets to. The numbers come from the outcome
        # records (`narration.turn_numbers`), never from reading the page.
        text, numbered = narration_mod.strip_turn_numbers(
            text, list(outcomes or ()) or list(getattr(ctx, "outcomes", ()) or ()))
        if numbered:
            repairs.append(f"a number on the page: took off {'; '.join(numbered)[:120]}")
        # And no key: a ref or a thing's id said by name (the ruling of 2026-09-28). The
        # first naming pass ran on the draft (`judgement.name_refs`, above); every backstop
        # since may have pasted an engine line, and on the round-3 bench of 2026-11-05 one
        # did — "… is not carrying blade-blank-1. They have: backpack#1, …". The refusals
        # now name their things at the source; this is the guard under the next one.
        text, keyed = narration_mod.names_not_keys(text, self.engine.scene)
        if keyed:
            repairs.append(f"a key on the page: said by name {', '.join(keyed)[:120]}")
        return text, repairs, attempts

    # --- The narrator checks (gm/checks) ------------------------------------------------

    def _beat_context(self, door: str, *, player_input: str, brief: str,
                      outcomes=(), tells=None, pull=None, location=None,
                      acting: str = "", planned: bool = False) -> "BeatContext":
        """The beat as the narrator checks read it, built at one of `_groom`'s four
        callers. `text` and `attribution` are filled in by `_groom` itself, once the
        draft has been rewritten and attributed.

        What the view hands the agent between turns is read with `getattr`, the way
        `buying` is: `brief_facts` (what each brief section printed) and `attachments`
        arrive from the view in Phase 1 (S3) without any signature here changing."""
        from .checks import BeatContext

        scene = self.engine.scene
        reading = getattr(self, "reading", None)
        if not isinstance(reading, dict) or "error" in reading:
            reading = None
        if location is None:
            location = getattr(self, "_location", None)
        return BeatContext(
            door=door, text="", player_text=str(player_input or ""),
            engine=self.engine, scene=scene, world=self.world, location=location,
            reading=reading, outcomes=tuple(outcomes or ()),
            tells=tuple(str(t) for t in (tells or ())),
            said=tuple(dict(r) for r in self.last_said), attribution=None,
            brief=str(brief or ""),
            brief_facts=dict(getattr(self, "brief_facts", None) or {}),
            pull=pull,
            was_at=str(getattr(self, "_was_at", None) or getattr(scene, "at", "") or ""),
            acting=str(acting or ""), turn=int(getattr(self, "turn", 0) or 0),
            intimate=self._intimate_beat(),
            was_clock=getattr(self, "_was_clock", None),
            # A planned beat and its act slots (`checks.BeatContext.planned`), set by the
            # caller that knows which narrator wrote the draft.
            planned=bool(planned),
            slots=tuple(getattr(self, "last_act_slots", None) or ()) if planned else (),
            # The beat read back (gm/beat_verify.py) goes to the narrator's own model:
            # measured on the bench against the 0.6B structure model, which could not
            # keep its quotes on the page (docs/beat-verify.md).
            reader={"model": self.prose_model, "host": self.prose_host,
                    "provider": self.prose_provider, "api_key": self.prose_key},
            shown=self._shown_passages())

    def _ref_named(self, name: str) -> str:
        """The ref of the one person here called `name`; "" when none or several are."""
        if not name:
            return ""
        refs = [r for r, a in self.engine.scene.actors.items() if a.name == name]
        return refs[0] if len(refs) == 1 else ""

    def _truth_pass(self, ctx) -> tuple[str, list[str], list[Attempt]]:
        """Run the registered checks over the beat and hand what they find to the repair.

        Returns (text, repair notes, attempts) — the shape of every other repair `_groom`
        calls, so the notes reach the turn log and the model calls reach the ledger. A
        check that raises costs only its own findings: it is logged as a `check-error`
        row and the turn goes on. The findings themselves are logged as one
        `truth-checks` row per beat, drained into the turn log with the mention rows.
        With no member registered this returns the text untouched and logs nothing.
        """
        from . import checks

        errors: list[dict] = []
        covered: list = []
        findings = checks.run(ctx, errors=errors, covered=covered)
        self.mention_rows.extend(dict(e, door=ctx.door) for e in errors)
        self._log_beat_read(ctx.door)
        if not findings:
            return ctx.text, [], []
        text, notes, attempts = self._repair_sentences(ctx.text, findings, ctx,
                                                       covered=covered)
        self._log_beat_read(ctx.door)
        self.mention_rows.append({
            "kind": "truth-checks", "door": ctx.door,
            "findings": [{"kind": f.kind, "detail": f.detail,
                          "sentences": list(f.sentences)} for f in findings],
            "repairs": list(notes)})
        return text, list(notes), list(attempts)

    def _log_beat_read(self, door: str) -> None:
        """The beat as `beat_verified` read it back, one `beat-verify` row per call that
        was made (gm/beat_verify.py): the claims, what validation dropped, the seconds,
        and the error when the read failed — how the read's failure rate is measured
        from real turn logs (docs/beat-verify.md)."""
        from . import beat_verify

        row = beat_verify.take_last()
        if row:
            self.mention_rows.append(dict(row, door=door))

    def _repair_sentences(self, text: str, findings: list, ctx, *, covered=()
                          ) -> tuple[str, list[str], list[Attempt]]:
        """Repair what the narrator checks found, sentence by sentence.

        The house shape (CLAUDE.md, "detect mechanically, repair with a targeted call"),
        as `_repair_state_claims` has it: each flagged sentence is rewritten ONCE with
        the finding's fact named, and the rewrite is kept only if the member that found
        the fault no longer finds it in the beat with the rewrite in place. What still
        fails goes to that member's deterministic `backstop` (cut, or the engine's own
        sentence), which runs whether or not a rewrite was tried. A finding that names
        no sentence goes straight to its backstop: a whole-passage "make it consistent"
        rewrite is what Re3's own ablation found did nothing (docs/design-a-truth.md §3).

        Heaviest finding first, and at most `_TRUTH_CALLS` model calls a beat — a local
        model's minute is the player's minute; the backstop under every member but
        `face_kept` makes the rest free. Returns (text, notes, attempts).

        **A line of speech is repaired as a speech unit** (2026-09-30 playtest, item 12).
        A flagged string that lies inside a quotation was spliced back with a string
        replace INSIDE the quotation marks, and the rewrite was narration — five
        narration sentences in Gorm Vesper's mouth across beats 51 and 53. So the target
        widens to the quote plus its speech clause (`checks._quotes.unit`: PARC's source,
        cue and content together), and a rewrite that leaves narration in quotes the
        beat did not already have (`narration_in_quotes.quoted_narration`) is refused.
        A member that sets `REWRITE = False` is never sent to the model at all: its
        backstop is the repair."""
        from dataclasses import replace

        from . import checks, speech
        from .checks._page import page_sentences
        from .checks._quotes import unit
        from .checks.narration_in_quotes import quoted_narration

        notes: list[str] = []
        attempts: list[Attempt] = []
        original = text
        pc = self.engine.scene.pc()
        actors = dict(self.engine.scene.actors)
        calls = 0
        gate = tells_gate(self, ctx)
        done = _repair_tells(ctx)
        # Sentences a rewrite was refused for breaking a tell (`gate`): no backstop cuts
        # them below.
        protected: set[str] = set()
        # Each rewrite kept, new words -> the sentence they replaced, so `keep_act_slots`
        # knows a slot's sentence rewritten in place from one cut.
        rewrites: dict[str, str] = {}
        order = sorted(range(len(findings)), key=lambda i: (-int(findings[i].weight or 0), i))
        members = []
        for i in order:
            f = findings[i]
            member = checks.owner_of(f.kind)
            if member is not None and member not in members:
                members.append(member)
            if member is not None and getattr(member, "REWRITE", True) is False:
                continue            # cut-only: the backstop below is the repair
            if member is not None and f.kind in (getattr(member, "CUT_ONLY", None) or ()):
                continue            # this kind is cut-only (its re-check reads alone)
            if member is not None and getattr(ctx, "planned", False) \
                    and f.kind in getattr(member, "PLANNED_NO_REWRITE", ()):
                continue            # a planned beat: backstopped, never rewritten
            for sentence in f.sentences:
                if not sentence or sentence not in text:
                    continue
                at = text.find(sentence)
                # `<=`: a sentence that OPENS a quotation starts on its mark. With `<` it
                # was repaired alone, the model dropped the mark, and the clerk's words
                # became narration ("'If you prefer the city, I can offer…" came back
                # "If you prefer the town, I can offer…", then "you can offer you": the
                # 0.2.22 job-offer re-run).
                inner = next(((qa, qb) for qa, qb in speech.spans(text)
                              if qa <= at and at + len(sentence) <= qb), None)
                if inner is not None:
                    ua, ub = unit(text, *inner)
                    sentence = text[ua:ub]
                fixed = ""
                if calls < self._TRUTH_CALLS:
                    calls += 1
                    try:
                        reply = client.chat(
                            _truth_repair_messages(sentence, f.fix_hint or f.detail, done),
                            self.prose_model, self.prose_host, as_json=True, think=False,
                            temperature=0.3, num_predict=240, provider=self.prose_provider,
                            api_key=self.prose_key,
                            schema={"type": "object",
                                    "properties": {"sentence": {"type": "string",
                                                                "maxLength": 500}},
                                    "required": ["sentence"]})
                        attempts.append(Attempt("repair", reply.seconds, reply.model,
                                                reply.text, note=f"truth: {f.kind}"))
                        fixed = self._lift(str(reply.json().get("sentence", "")).strip())
                        if fixed and pc is not None:
                            fixed, _ = narration_mod.pc_to_second_person(fixed, pc.name)
                    except Exception as exc:  # a failed repair must not lose the turn  # noqa: BLE001
                        attempts.append(Attempt("repair", 0.0, self.prose_model,
                                                note=f"truth: {f.kind}: failed: {exc}"))
                        fixed = ""
                if not fixed:
                    continue
                candidate = text.replace(sentence, fixed, 1)
                had = {ln for ln, _ in quoted_narration(text, ctx.said, actors)}
                gained = [ln for ln, _ in quoted_narration(candidate, ctx.said, actors)
                          if ln not in had]
                if gained:
                    notes.append(f"{f.kind}: the rewrite put narration in quotes: "
                                 f"{gained[0][:80]!r}")
                    continue
                still = []
                if member is not None:
                    try:
                        still = [g for g in member.find(replace(ctx, text=candidate))
                                 if g.kind == f.kind]
                    except Exception:  # noqa: BLE001 — unjudgeable: keep the original
                        still = [f]
                new = {w for w, _ in page_sentences(fixed)} | {fixed.strip()}
                if any(set(g.sentences) & new or not g.sentences for g in still):
                    notes.append(f"{f.kind}: the rewrite still did it: {fixed[:80]!r}")
                    continue
                if gate is not None and gate(fixed, candidate) and not gate(sentence, text):
                    # A repair may not break one of the beat's own tells. Measured on the
                    # bench of 2026-11-02: two of the owner's three slips of 2026-11-01
                    # were OUR repairs, not the narrator — "hanging at first light"
                    # rewritten to "at six in the evening" by the hour judgement, the
                    # theft "snatching it from the tray" rewritten to "failing to snatch
                    # it" by the attempt judgement. The original stands, and no backstop
                    # cuts it: the engine's tell outranks the reader's typed claim.
                    notes.append(f"{f.kind}: the rewrite broke one of the beat's own "
                                 f"tells ({fixed[:80]!r}): the sentence stands")
                    protected.add(" ".join(sentence.split()))
                    continue
                text = candidate
                rewrites[fixed] = sentence
                notes.append(f"{f.kind}: {sentence[:80]!r} -> {fixed[:80]!r}")
        # The backstops, over the beat as it now stands: only a member that still finds
        # something is asked, so a rewrite that held costs nothing here.
        #
        # And the members whose findings `_drop_covered` set aside. Measured live on the
        # 2026-10-03 batch: "Korvu takes the crate with a grunt" was flagged by
        # `thing_kept` (weight 3) and `peoples_name` (weight 2); the lighter finding was
        # dropped as covered, the rewrite fixed the crate ("Korvu eyes the crate"), and
        # the people's name shipped, because its member was never asked again. The
        # covering rule is one repair per sentence, not one fault per sentence. `find`
        # is mechanical, so asking again costs no model call.
        for g in covered or ():
            member = checks.owner_of(g.kind)
            if member is not None and member not in members:
                members.append(member)
        for member in members:
            if not callable(getattr(member, "backstop", None)):
                continue
            off = checks.planned_off(member, ctx)
            try:
                left = [g for g in member.find(replace(ctx, text=text))
                        if g.kind not in off
                        and not (g.sentences and all(" ".join(str(x).split()) in protected
                                                     for x in g.sentences))]
            except Exception:  # noqa: BLE001 — a broken member costs its own backstop
                continue
            if not left:
                continue
            try:
                text, cut = member.backstop(replace(ctx, text=text), text, left)
            except Exception as exc:  # noqa: BLE001
                notes.append(f"{left[0].kind}: backstop failed: {type(exc).__name__}")
                continue
            notes += list(cut)
        for i in order:
            f = findings[i]
            member = checks.owner_of(f.kind)
            if member is not None and not callable(getattr(member, "backstop", None)):
                if any(s in text for s in f.sentences):
                    notes.append(f"{f.kind}: no backstop; left as written")
        if getattr(ctx, "planned", False):
            text, kept = keep_act_slots(original, text, getattr(ctx, "slots", ()),
                                        rewrites=rewrites)
            notes += kept
        return re.sub(r"[ \t]{2,}", " ", text or "").strip(), notes, attempts

    def _tells_refuse(self, repair: str, before: str, after: str) -> bool:
        """Whether a repair's new words break one of the beat's own tells that the words
        they replace did not (`tells_gate`, set for the beat by `_groom`): True refuses the
        repair, and the caller falls back to what it does when its rewrite fails.

        The coordinator's ruling of 2026-11-03, after the sweep: `_repair_sentences` was
        the only repair the gate stood in front of, and the sentence repairs outside it —
        outcome claims, state claims, the wrong actor, the misnamed, the deed shown, the
        blow shown, the answer — each write words the beat's tells never saw. Only the
        sentences the repair ADDED are read; the ones it removed are read only when an
        added one clashes (a repair that keeps a clash the original already had is not
        refused for it). A beat no repair touched costs nothing. Every decision is a
        `tells-gate` row of the turn log, so what each gate costs is counted."""
        gate = getattr(self, "_turn_gate", None)
        if gate is None or not after or after == before:
            return False
        was = set(narration_mod._sentences(before or ""))
        new = [s for s in narration_mod._sentences(after) if s not in was and s.strip()]
        if not new:
            return False
        try:
            broke = gate(new, after, repair)
            kept = False
            if broke:
                now = set(narration_mod._sentences(after))
                gone = [s for s in narration_mod._sentences(before or "")
                        if s not in now and s.strip()]
                kept = bool(gone) and gate(gone, before, f"{repair}: original")
        except Exception:  # noqa: BLE001 — an unread gate refuses nothing
            return False
        refused = bool(broke and not kept)
        rows = getattr(self, "mention_rows", None)
        if rows is not None:
            rows.append({"kind": "tells-gate", "repair": repair, "added": len(new),
                         "broke": bool(broke), "refused": refused})
        return refused

    # How many sentence rewrites the truth checks may ask for in one beat.
    _TRUTH_CALLS = 3

    # The finding kinds with no deterministic backstop below them — the only ones worth
    # a second model call, because for everything else the backstop repairs for free
    # what the retry would chase. `repeats-an-earlier-beat` left this set the day the
    # cut became mechanical; `no-hand-back` the day the question became appendable.
    _NO_BACKSTOP = frozenset({
        "echoes-the-examples", "misgendered-pc", "formulaic-opening",
        "third-person-pc", "too-short", "too-long-for-a-fight",
        "invented-companion",
        # Prose asserting an outcome the engine did not produce. There is no
        # deterministic repair for it — a sentence saying the guard collapsed cannot be
        # mended by deleting a word — so the rewrite is the only thing that can fix it,
        # and it is the one finding about whether the turn was true rather than how it
        # read.
        "contradicts-the-engine",
        # Stock scene-setting over a square with bodies in it. No deterministic
        # repair either: the opening has to be rewritten, not trimmed.
        "ignores-the-dead",
        # A phrase the narrator keeps reaching for. Cutting a clause out of the middle
        # of a paragraph leaves a hole where a sentence was, so the rewrite is the only
        # repair. `death-left-off-the-page` is deliberately NOT here: it has a
        # deterministic backstop (`press_the_death`), and a kill is nearly always in
        # a fight, where the retry is gated off anyway.
        "recurring-phrase",
        # An open matter the beat should have let show. An appended anchor would be
        # the formula again, so the rewrite is the only repair; the finding is only
        # ever raised out of fights (`views` hands the pick over out of fights only).
        "drops-the-thread",
        # A crowd that saw something and did nothing. Only a rewrite can make somebody
        # act; an appended "the crowd murmurs" would be the anchor formula again.
        "nobody-reacts",
    })

    def polish(self, text: str, earlier: list[str] | None = None,
                min_chars: int = 0, max_chars: int = 0, player_input: str = "",
                scene_brief: str = "",
                extra_known: set[str] | None = None,
                deaths: list[dict] | None = None,
                pull: dict | None = None,
                claim: str = "",
                blows: list[dict] | None = None,
                fire_context: str | None = None,
                facts: list[str] | None = None,
                ctx: "BeatContext | None" = None) -> tuple[str, list[str], list[Attempt]]:
        """A targeted rewrite when the prose breaks a rule about prose.

        Every candidate goes through the page pass (`_page_pass`) before it is judged,
        and is judged by the same review AND the same registered checks (gm/checks, when
        `ctx` is given) as the draft: a candidate that brings in a kind of fault the
        draft did not have is refused, whichever list found it. When no candidate holds,
        the draft stands — the best earlier candidate, never merely the last one written
        (item 19, 2026-10-03: the second rewrite shipped with refs, "midnight", and a
        sentence cut off mid-word, because nothing looked at it after it was written).

        Same shape as every fix that has held here: detect mechanically, then ask the
        model to repair only what was found. If the rewrite is no better the original is
        kept — blander prose is worth less than a lost turn.

        One retry, narrowly gated. Measured across the seven saved campaigns, 46% of
        everything the reviewer caught shipped unrepaired, and the losing rewrites were
        the ones handed several findings at once — a model asked for N things answers in
        parallel, which is the five-factions lesson wearing a new hat. The retry names
        ONLY the heaviest finding, and only fires when that finding has no deterministic
        backstop (a backstop repairs for free what the retry would chase) and the scene
        is not a fight (a second ~10s call mid-combat costs more than the finding).
        """
        # The page founds no places (ruled 2026-09-27, option (a) of the declared-not-
        # guessed review): places come from the plan's `found`, the player and venturing
        # out. A beat set somewhere the party is not is `stands-elsewhere` below, and is
        # rewritten to where they are — never kept as a new place.
        made: list[str] = []
        known = self._known_names() | (extra_known or set())
        intimate = self._intimate_beat()
        # Who is alive and unhurt is not judged in an intimate scene between adults.
        # Measured live 2026-10-01 on the first briefed beat: "her body is tense but
        # welcoming" read as Quin Nutmeg "down or dead" (`_FELLED` holds "body", for a
        # corpse), and "cries out", "goes limp", "collapses against you" are the scene's
        # words as much as a wound's. Nobody here is hostile (`intimate.partners`); a
        # death the engine rolls still reaches the page through `press_the_death`.
        bodies = None if intimate else self._body_count()

        def _review(t: str):
            return narration_mod.review(
                t, pc_name=self._pc_name(), echo_index=self._echo_index(),
                known_names=known, earlier=earlier,
                min_chars=min_chars, max_chars=max_chars, alone=self._alone(),
                pronouns=self._pc_pronouns(), others=self._other_names(),
                gender=self._pc_gender(), state=bodies,
                deaths=deaths, pull=pull, claim=claim, blows=blows,
                fire_context=fire_context,
                # The doors this turn forced or picked, and whether they gave.
                doors=getattr(self, "doors", None),
                # The purchase the counter's screen opens for after this beat.
                buying=getattr(self, "buying", ""),
                # Where the party actually is, and what places exist here, so a beat
                # set in a gate this town does not have is caught (items 45 and 38).
                here=self._here_name(), places=self._place_names(),
                # And what this place IS — the Velvet Veil is a tavern — so "the roar of
                # the tavern" said while standing in it is not elsewhere: 13 of 17
                # stands-elsewhere findings in the owner's save were this (2026-10-01).
                **narration_mod.site_words(self.engine),
                # What the crowd just saw, out of fights only: in a fight the NPC
                # turns are the reaction.
                heat=(None if self.engine.scene.in_encounter
                      else (judgement.heat_seen(self.engine.scene) or None)),
            )

        review = _review(text)
        if review.ok:
            return text, made, []
        # Less is not wrong. A draft short of the floor whose only faults are its
        # length and a missing hand-back (which has a free backstop) ships at its own
        # length when it carries events: measured in the brothel (2026-09-18), every
        # prose turn was under 800 characters and went to this rewrite, and the rewrite
        # is where the woman's actions became the timberer's mallet. The floor is for
        # prose that is WRONG, not for prose that is shorter than asked.
        kinds = {f.kind for f in review.findings}
        cast_names = self._other_names()
        if kinds <= {"too-short", "no-hand-back"} and \
                len(narration_mod.action_sentences(text, cast_names)) >= 3:
            return text, made + [f"kept at its own length: {', '.join(sorted(kinds))} only, "
                          f"and the draft carries its events"], []

        # An intimate beat at an explicit table is rewritten by the model the table chose
        # to write prose, told to keep the passage exactly as explicit as it is. The
        # owner's intimate beat went through this rewrite for a recurring
        # phrase (2026-09-30), on the PLANNER's model with a briefing that says nothing
        # about content — a model the table never picked for this, free to soften it.
        def _rewrite(complaint: str, note: str):
            fixed, attempt, _messages = self.repair_beat(
                text, complaint, player_input, scene_brief, facts=facts,
                intimate=intimate, earlier=earlier, note=note)
            return fixed, attempt

        attempts: list[Attempt] = []
        try:
            fixed, attempt = _rewrite(review.complaint(), "; ".join(review.as_log()))
            attempts.append(attempt)
        except Exception as exc:  # noqa: BLE001 - a model call; the findings are cut instead, the turn goes on
            # A failed call is a rewrite that did not hold: the truth findings are cut, and
            # a pronoun of the player's swapped.
            text, swapped, _cleared = self._swap_pronouns(text)
            text, cut, _left = self._cut_untrue(text, review)
            return text, made + [f"polish failed: {exc}"] + swapped + cut, [
                Attempt("polish", 0.0, self.model, note=str(exc)[:120])]

        # Scored, not counted. "One echo finding before, one after" threw away a rewrite
        # that had removed twenty of twenty-one borrowed phrases, and the plagiarised
        # original was kept every single time.
        #
        # But a lower score is not enough on its own. Asked to rewrite without any of the
        # phrases it had copied, the model returned "..." — three characters, which scores
        # far better than the plagiarism and is very much worse. So a repair may not
        # introduce a kind of problem the original did not have.
        was = {f.kind for f in review.findings}
        # The registered checks' view of the draft, for the same "no new kind of fault"
        # test the review gets. Read once, lazily, and only with a beat to read it in.
        checked: dict[str, set[str]] = {}

        def _check_kinds(t: str) -> set[str]:
            if ctx is None:
                return set()
            from dataclasses import replace as _replace

            from . import checks

            try:
                return {f.kind for f in checks.run(_replace(ctx, text=t), errors=[])}
            except Exception:  # noqa: BLE001 — an unjudgeable candidate is judged by review
                return set()

        # The draft's own events, without the sentences it copied from a demonstration.
        # Measured on the 2026-10-16 fight audit (gemma-4-12B, free narrator): a beat that
        # was COMBAT_EXAMPLES[4] word for word was caught (59 shared phrases), the
        # rewrite removed every one, and it was refused because it kept 0.0 of the
        # draft's "events" — "You break contact and the window is four running steps
        # away", the example's window and the example's chase, none of which happened.
        # Across the scratchpad saves, 5 of 5 caught copies of three runs or more shipped
        # this way. What a copied sentence describes is the example's scene, not this one,
        # so there is nothing in it for a rewrite to keep.
        own_events = narration_mod.without_sentences(
            text, narration_mod.copied_sentences(text, self._echo_index()))
        # Nor what a sentence the review found untrue describes. Measured live 2026-10-17
        # (integration branch, gemma-4-12B, a fight): the draft had the barkeep "collapse
        # against the bar" at 17 of 23 hp; the rewrite dropped the collapse and scored 0
        # against the draft's 4, and was refused because it kept 0.0 of the draft's
        # "events" — the collapse itself was one of the three. The contradiction shipped.
        untrue = [s for f in review.findings if f.kind in self._CUT_WHEN_UNREPAIRED
                  for s in f.sentences]
        if untrue:
            own_events = narration_mod._cut_sentences(own_events, untrue)

        def _accept(candidate: str) -> bool:
            after = _review(candidate)
            # And it must keep the events of the draft: a rewrite that scored better
            # by replacing what people DID with what the air smelled of is the one
            # measured in the brothel, and it is refused here whatever its score.
            # Nor may it stop mid-sentence: a rewrite the grammar closed mid-word is
            # never better than the draft it was asked to mend (item 6, 2026-09-30).
            if not (bool(candidate) and not narration_mod.ends_unfinished(candidate)
                    and after.score < review.score
                    and not ({f.kind for f in after.findings} - was)
                    and narration_mod.actions_kept(own_events, candidate,
                                                   cast_names) >= 0.6):
                return False
            if ctx is None:
                return True
            if "draft" not in checked:
                checked["draft"] = _check_kinds(text)
            return not (_check_kinds(candidate) - checked["draft"])

        if _accept(fixed):
            # A rewrite that held may still call the player by the wrong pronoun (it was
            # judged better, not perfect): swapped in place, word by word.
            fixed, swapped, _cleared = self._swap_pronouns(fixed)
            return fixed, made + review.as_log() + swapped, attempts

        heaviest = max(review.findings, key=lambda f: f.weight)
        if (heaviest.kind in self._NO_BACKSTOP
                and not self.engine.scene.in_encounter):
            try:
                second, attempt = _rewrite(
                    heaviest.fix_hint or heaviest.detail,
                    f"retry, {heaviest.kind} only")
                attempts.append(attempt)
                if _accept(second):
                    second, swapped, _cleared = self._swap_pronouns(second)
                    return second, made + review.as_log() + swapped, attempts
            except Exception as exc:  # noqa: BLE001 - a model call; recorded on attempts, the turn goes on
                attempts.append(Attempt("polish", 0.0, self.model,
                                        note=f"retry failed: {str(exc)[:100]}"))

        # No rewrite held. A finding about whether the turn was TRUE does not ship: its
        # sentences are asked once more (the read back's second read) and cut on a yes.
        # A pronoun that means the player is swapped, never cut (`_swap_pronouns`).
        was = text
        text, swapped, cleared = self._swap_pronouns(text)
        made += swapped
        text, cut, left = self._cut_untrue(text, review)
        made += cut
        if text != was:
            # What still stands is judged on the beat as it now is: the cut that took the
            # collapse also took the live beat under the fight's 600 characters.
            left = ([f for f in _review(text).findings
                     if f.kind not in self._CUT_WHEN_UNREPAIRED]
                    + [f for f in left if f.kind in self._CUT_WHEN_UNREPAIRED])
        if cleared:
            # Every pronoun the finder still sees was asked and is somebody else's.
            left = [f for f in left if f.kind != "misgendered-pc"]
        if left:
            made.append(f"unrepaired: {', '.join(f'{f.kind}: {f.detail}' for f in left)}")
        return text, made, attempts

    # The review's findings that say the turn is untrue and have no backstop further down
    # `_groom` (`hold_the_door`, `keep_the_goods`, `cut_premature_blows`, `right_hands`,
    # `press_the_death` and the rest each have theirs). Across the 511 scratch saves of
    # 2026-10-17, 139 beats logged `unrepaired:`; `contradicts-the-engine` was in 26 and
    # `stands-elsewhere` in 30 — a felled man standing at 17 of 23 hp, a smithy at the way
    # in — every one shipped as written. In a fight the retry is gated off, so one refused
    # rewrite was the end of it.
    #
    # `invented-companion` joined it on 2026-10-17: a second pair of hands nobody holds
    # rewrites who did what in the fight, and the docs' ledger had it "left as written"
    # for want of a cut that would not take dialogue — the finder now reads the narration
    # only, so its sentences can go (`narration.COMPANION_QUESTION`).
    _CUT_WHEN_UNREPAIRED = frozenset({"contradicts-the-engine", "stands-elsewhere",
                                      "invented-companion"})

    # Whose a matter is, as `cards.standing` says it, when it is not the player's.
    _NOT_THEIRS = frozenset({"offered", "heard", "unheard", "situation"})

    def _not_their_goal(self, text: str, pull: dict | None,
                        outcomes=()) -> tuple[str, str]:
        """(text, note). A free beat that makes somebody else's matter the player's own
        goal — the pull's, when the engine holds it as not theirs (`cards.standing`), or a
        quest a scheme's step this turn concerns (`not_own` on its outcome) — loses the
        sentence that does: read back by `beat_verify.own_goal_sentence`, cut in code. The
        free narrator is told the same thing the planned slot is ("NOT the player's"), and
        an instruction alone is what CLAUDE.md says does not hold. Off with the read back
        (the suite); a beat that is nothing but that sentence is left, and said."""
        from . import beat_verify

        if not text or not (beat_verify.ENABLED and self.prose_model):
            return text, ""
        matters = []
        if pull and not pull.get("yielded") \
                and str(pull.get("standing") or "") in self._NOT_THEIRS:
            matters.append(str(pull.get("title") or ""))
        matters += [str(e["not_own"]) for o in outcomes or ()
                    for e in (getattr(o, "effects", None) or [])
                    if isinstance(e, dict) and e.get("not_own")]
        notes = []
        for matter in dict.fromkeys(m for m in matters if m):
            said = beat_verify.own_goal_sentence(
                text, matter, model=self.prose_model, host=self.prose_host,
                provider=self.prose_provider, api_key=self.prose_key)
            if said is None:
                notes.append(f"whose matter the beat makes {matter!r}: not answered, left")
                continue
            if not said:
                continue
            cut = narration_mod._cut_sentences(text, [said])
            if cut == text or not narration_mod._sentences(narration_mod.unquoted(cut)):
                notes.append(f"the beat made {matter!r} the player's goal and nothing else "
                             f"in it could stand: left {said[:80]!r}")
                continue
            text = cut.strip()
            notes.append(f"the beat made {matter!r} the player's goal: cut {said[:80]!r}")
        return text, "; ".join(notes)

    def _cut_untrue(self, text: str, review) -> tuple[str, list[str], list]:
        """(text, notes, findings still standing). The sentences of the review's truth
        findings (`_CUT_WHEN_UNREPAIRED`) are each put to the read back's second read
        (`beat_verify.ask`, the finding's own question) and cut on a yes. The finder is
        English regex; the model reads, and code cuts. With the read back off (the suite)
        or a call that fails, the finding's answer stands, as in every second read."""
        from . import beat_verify

        notes: list[str] = []
        left: list = []
        route = {"model": self.prose_model, "host": self.prose_host,
                 "provider": self.prose_provider, "api_key": self.prose_key}
        ask = beat_verify.ENABLED and bool(route["model"])
        for f in review.findings:
            if f.kind not in self._CUT_WHEN_UNREPAIRED or not f.sentences:
                left.append(f)
                continue
            gone = []
            questions = list(f.questions) + [""] * (len(f.sentences) - len(f.questions))
            for sentence, q in zip(f.sentences, questions):
                if not sentence or narration_mod._cut_sentences(text, [sentence]) == text:
                    continue
                if ask and q:
                    said = narration_mod._sentences(narration_mod.unquoted(text))
                    at = said.index(sentence) if sentence in said else -1
                    if not beat_verify.ask(sentence, q, before=said[at - 1] if at > 0 else "",
                                           **route):
                        notes.append(f"{f.kind}: the second read refuted {sentence[:60]!r}")
                        continue
                gone.append(sentence)
            if gone:
                after = narration_mod._cut_sentences(text, gone)
                if not narration_mod._sentences(narration_mod.unquoted(after)):
                    # A beat that was nothing but the untrue sentence: an empty page is
                    # not a repair. Left standing, and logged as unrepaired.
                    left.append(f)
                    continue
                text = after
                notes += [f"{f.kind}: no rewrite held; cut {s[:80]!r}" for s in gone]
        return text, notes, left

    # How many wrong pronouns one beat may ask about: each costs one or two short calls, and
    # a beat with more than this near the player's name is a beat about somebody else.
    _PRONOUN_ASKS = 4

    def _swap_pronouns(self, text: str) -> tuple[str, list[str], bool]:
        """(text, notes, cleared). Each pronoun `narration.misgendered_tokens` finds near
        the player's name is asked one closed question — does it mean the player? — and on
        a yes swapped in place from `narration.PRONOUN_SWAP`; "his"/"her" ask one more,
        whether a thing it owns follows. Quotes stay quotes, and nothing else changes.
        `cleared` is True when no token is left that the read did not refute.

        Until 2026-10-17 `misgendered-pc` had no repair but the whole-beat rewrite, and a
        refused rewrite (in a fight, the only one) shipped the pronoun: the ledger in
        docs/narrator-guards.md listed it "left: no cut that would not take dialogue or a
        whole line". A pronoun is one word, and the grammar of its swap is a fixed map.
        With the read off (the suite) or a call that fails, nothing is swapped: a wrong
        swap would misgender whoever the word did mean."""
        from . import beat_verify

        name, pronouns = self._pc_name(), self._pc_pronouns()
        tokens = narration_mod.misgendered_tokens(text, name, pronouns,
                                                  self._other_names())
        if not tokens:
            return text, [], True
        route = {"model": self.prose_model, "host": self.prose_host,
                 "provider": self.prose_provider, "api_key": self.prose_key}
        if not (beat_verify.ENABLED and route["model"]):
            return text, [], False
        notes: list[str] = []
        edits: list[tuple[int, int, str]] = []
        left = len(tokens) > self._PRONOUN_ASKS
        for a, b, token, lo, hi in tokens[:self._PRONOUN_ASKS]:
            # The finder's window, widened to whole words, with the one token marked: as
            # written for what follows it, in its they-form for whom it points to.
            lo = text.rfind(" ", 0, lo) + 1 if lo > 0 else 0
            hi = text.find(" ", hi) if text.find(" ", hi) >= 0 else len(text)
            passage = " ".join((text[lo:a] + "«" + token + "»" + text[b:hi]).split())
            owns = None
            if token.lower() in ("his", "her"):
                # Asked for every "his"/"her", whatever the sheet: the they-form the next
                # read is shown depends on it ("their" face, saw "them").
                owns = beat_verify.pronoun_owns(passage, token, **route)
            neutral = narration_mod.pronoun_neutral(token, owns)
            if not neutral:
                left = True
                notes.append(f"misgendered-pc: what follows {token!r} went unanswered; left "
                             f"in {passage[:70]!r}")
                continue
            shown = " ".join((text[lo:a] + "«" + neutral + "»" + text[b:hi]).split())
            means = beat_verify.pronoun_points_to(shown, neutral, name, **route)
            if means is None:
                left = True
                notes.append(f"misgendered-pc: whose {token!r} is went unanswered; left")
                continue
            if not means:
                notes.append(f"misgendered-pc: the second read refuted {token!r} in "
                             f"{passage[:70]!r}")
                continue
            rep = narration_mod.pronoun_swap(pronouns, token, owns)
            if not rep:
                left = True
                notes.append(f"misgendered-pc: {token!r} means the player and is left: no "
                             f"{pronouns} form keeps the verb")
                continue
            edits.append((a, b, rep))
            notes.append(f"misgendered-pc: {token!r} -> {rep!r} in {passage[:70]!r}")
        for a, b, rep in sorted(edits, reverse=True):
            text = text[:a] + rep + text[b:]
        return text, notes, not left

    def repair_beat(self, text: str, complaint: str, player_input: str = "",
                    scene_brief: str = "", *, facts: list[str] | None = None,
                    intimate: bool = False, earlier: list[str] | None = None,
                    note: str = "") -> tuple[str, Attempt, list[dict]]:
        """One rewrite of a whole beat against a complaint: the repair call, its page pass,
        and the messages it was asked with. Returns (text, attempt, messages).

        The one copy of this call. `polish` asks it with the review's complaint; the
        player's "That's wrong" (play/corrections.py, 2026-10-09) asks it with the
        sentences the player marked and their note. Two copies of a prompt drift — the
        consequence rule fixed in the main prompt and left stale in the rewrite prompt is
        CLAUDE.md's own example — so the player's remake rides this one, model choice,
        budget, grammar and page pass included. `messages` is returned because a remake
        the player rejects is a training example for this call too.

        An intimate beat at an explicit table is rewritten by the model the table chose to
        write prose, told to keep the passage exactly as explicit as it is. The owner's
        intimate beat went through this rewrite for a recurring phrase
        (2026-09-30), on the PLANNER's model with a briefing that says nothing about
        content — a model the table never picked for this, free to soften it.
        """
        who = ((self.prose_model, self.prose_host, self.prose_provider, self.prose_key)
               if intimate else (self.model, self.host, self.provider, self.api_key))
        messages = prompts.narration_repair_messages(
            text, complaint, player_input, scene_brief, facts=facts,
            keep=prompts.INTIMATE_KEEP if intimate else "")
        reply = client.chat(
            messages,
            who[0], who[1], as_json=True, think=False, provider=who[2],
            api_key=who[3], temperature=0.6,
            # An intimate beat runs to 3,000 characters: its rewrite gets the same
            # budget and no grammar ceiling, or a mended phrase would come back cut
            # to 1,800 and lose the end of the scene.
            num_predict=prompts.INTIMATE_NUM_PREDICT if intimate else 900,
            # Structural insurance, not a truncation cure: `as_json` already puts a
            # JSON grammar at the sampler, and the live "Unterminated string" failure
            # was the token budget dying mid-string — which no grammar prevents and
            # the callers' excepts still catch. What the schema adds is the required
            # key and a length ceiling the budget can actually afford.
            #
            # 1,800, the grammar ceiling the prose call itself writes under. It was
            # 1,600 — lower than the draft it rewrites — and on 2026-09-30 (item 6)
            # Ollama closed the string at exactly 1,600 characters, mid-word, and
            # the cut rewrite shipped as "…They'. What do you do?".
            schema=prompts.prose_schema(max_chars=prompts.GRAMMAR_MAXLENGTH_CEILING,
                                        unbounded=intimate),
        )
        # The same page pass as the first draft: refs, schema, stutter, a sentence
        # cut off, beats copied from earlier ones.
        fixed, page = self._page_pass(
            self._lift(str(reply.json().get("narration", "")).strip()), earlier)
        return (fixed,
                Attempt("polish", reply.seconds, reply.model, reply.text,
                        note=note + (f" — page: {'; '.join(page)}" if page else "")),
                messages)

    def _intimate_beat(self) -> bool:
        """Whether this beat is an intimate scene between adults that the content rule
        briefed explicitly (`intimate.decide`). Read by the checks exempted for it."""
        return bool(getattr(self, "intimate", None) is not None and self.intimate.fired)

    def _pc_name(self) -> str:
        pc = self.engine.scene.pc()
        return pc.name if pc else ""

    def _anyone_held(self) -> bool:
        """Whether anybody here is grappled, pinned or entangled — the only state in
        which prose about slipping free is a claim about a check nobody rolled."""
        return any(a.has_state("state.held")
                   for a in self.engine.scene.actors.values())

    # --- Check 4's repair ---------------------------------------------------------------

    def _repair_outcome_claims(self, narration: str, backed=(),
                               restrained: bool = True) -> tuple[str, list[str], list[Attempt]]:
        claims = find_outcome_claims(narration, backed=backed, restrained=restrained)
        if not claims:
            return narration, [], []

        repairs: list[str] = []
        attempts: list[Attempt] = []
        # One pass. Repairing a repair spends a local model's time on diminishing
        # returns; if it is still claiming outcomes after one targeted rewrite, the
        # sentence is cut instead, which is always safe.
        seen: set[str] = set()
        for claim in claims:
            if claim.sentence in seen or not claim.sentence:
                continue
            seen.add(claim.sentence)
            try:
                reply = client.chat(
                    prompts.repair_messages(claim.sentence, claim.why),
                    self.model, self.host, as_json=True, think=False, temperature=0.3, num_predict=200,
                    # 200 tokens is roomy for one sentence, and the ceiling means the
                    # string closes before the budget can die mid-word — the failure
                    # the census counted six times on the unconstrained calls.
                    schema={"type": "object",
                            "properties": {"sentence": {"type": "string",
                                                        "maxLength": 400}},
                            "required": ["sentence"]},
                )
                attempts.append(Attempt("repair", reply.seconds, reply.model, reply.text,
                                        note=claim.why))
                fixed = str(reply.json().get("sentence", "")).strip()
            except Exception as exc:  # a failed repair must not lose the turn  # noqa: BLE001
                attempts.append(Attempt("repair", 0.0, self.model, note=f"failed: {exc}"))
                fixed = ""

            # A rewrite that breaks one of the beat's tells is refused: the sentence is cut,
            # the path a rewrite that still claims the outcome takes (`_tells_refuse`).
            if fixed and not find_outcome_claims(fixed, backed=backed, restrained=restrained) \
                    and not self._tells_refuse("outcome-claims", narration,
                                               narration.replace(claim.sentence, fixed)):
                narration = narration.replace(claim.sentence, fixed)
                repairs.append(f"{claim.why}: {claim.sentence!r} -> {fixed!r}")
            else:
                narration = cut_sentence(narration, claim.sentence).strip()
                repairs.append(f"{claim.why}: cut {claim.sentence!r}")

        # Belt and braces, by character span. The `replace` calls above are silent no-ops
        # whenever whitespace shifted between the extracted sentence and the narration it
        # came from — which is how "your blade bites into the joint" reached a live
        # transcript while the pattern for it sat in rules/intents.py, matching. Spans
        # cannot miss: the match position is in the current string by construction.
        narration, force_cut = cut_outcome_claims(narration, restrained=restrained,
                                                  backed=backed)
        for gone in force_cut:
            repairs.append(f"still claiming an outcome after repair: cut {gone!r}")

        return " ".join(narration.split()), repairs, attempts

    def _repair_state_claims(self, text: str, changes: list[dict] | None, *,
                             read_back: bool = False, unread: tuple[str, ...] = ()
                             ) -> tuple[str, list[str], list[Attempt]]:
        """Prose that says a hand holds or loses something, or a body suffers something,
        the state does not carry: one targeted rewrite of the sentence with the fact
        named, checked again, and cut when it still says it.

        The shape of `_repair_outcome_claims`, and for the reason the literature gives
        as well as this project's: edit only the span that disagrees (RARR kept the
        passage's intent in over 90% of cases where whole-passage revisers kept it in
        6-40%), and re-run the detector on the repair, because a repair fixes only some
        of what it is asked to (57.6% in Varshney et al. 2023) — a failed one is cut.
        Two calls a beat at most; a third finding is cut straight away, because a local
        model's minute is the player's minute.

        `read_back`: the beat read back already asked its `conditions` (gm/beat_verify.py,
        `asks_bodies`), so the body question here stands down and only the hands and the
        weapons are judged. Measured on the 2026-10-16 report's fight: this question's one
        hit was a false "prone" on "aiming to knock you off your feet" (an aim; the cut
        left the wind-up's filler as a beat of its own), and it has no grappled row, so the
        grip on the player's throat across three beats went through. The read back's
        numbers are in docs/beat-verify.md, "The body's conditions".

        `unread`: sentences written after the read back ran — a wrong-actor rewrite, a
        deed or an answer put in later in the groom. The read back never saw them, so the
        English body question still judges those, and only those.
        """
        from .state_claims import state_claims

        scene = self.engine.scene
        # The body's conditions are not judged in an intimate scene (see state_claims).
        bodies = not self._intimate_beat() and not read_back
        found = state_claims(text, scene, changes, conditions=bodies)
        if read_back and unread and not self._intimate_beat():
            found += [f for f in state_claims(" ".join(unread), scene, changes,
                                              conditions=True) if f not in found]
            bodies = True
        if not found:
            return text, [], []
        pc = scene.pc()
        repairs: list[str] = []
        attempts: list[Attempt] = []
        for n, (sentence, why) in enumerate(found):
            fixed = ""
            if n < 2:
                try:
                    reply = client.chat(
                        prompts.repair_messages(sentence, why),
                        self.prose_model, self.prose_host, as_json=True, think=False,
                        temperature=0.3, num_predict=200, provider=self.prose_provider,
                        api_key=self.prose_key,
                        schema={"type": "object",
                                "properties": {"sentence": {"type": "string",
                                                            "maxLength": 400}},
                                "required": ["sentence"]})
                    attempts.append(Attempt("repair", reply.seconds, reply.model,
                                            reply.text, note=f"state claim: {why}"))
                    fixed = str(reply.json().get("sentence", "")).strip()
                    if fixed and pc is not None:
                        fixed, _ = narration_mod.pc_to_second_person(fixed, pc.name)
                except Exception as exc:  # a failed repair must not lose the turn  # noqa: BLE001
                    attempts.append(Attempt("repair", 0.0, self.prose_model,
                                            note=f"state claim: failed: {exc}"))
                    fixed = ""
            if fixed and not state_claims(fixed, scene, changes, conditions=bodies) \
                    and not self._tells_refuse("state-claims", text,
                                               text.replace(sentence, fixed, 1)):
                text = text.replace(sentence, fixed, 1)
                repairs.append(f"state claim: {why}: {sentence!r} -> {fixed!r}")
            else:
                text = text.replace(sentence, "", 1)
                repairs.append(f"state claim: {why}: cut {sentence!r}")
        return " ".join(text.split()), repairs, attempts

    def _repair_wrong_actor(self, text: str, acting: str,
                            tells: list[str] | None) -> tuple[str, list[str], list[Attempt]]:
        """A creature's turn told as somebody else's: detect, one targeted rewrite, and
        the tells under it (`narration.wrong_actor`, `narration.right_actor`).

        The rewrite is the one model call an NPC turn now makes after its prose, and
        only when the check fired — the standing ~10s polish is still off here, for the
        reason `npc_turn` gives. Run BEFORE the player's name is swapped to "you":
        after the swap, "You lunge forward, swinging your blade toward Kesst Vayr" reads
        "…toward you" and the inversion can no longer be told from a sound beat.
        """
        pc = self.engine.scene.pc()
        pc_name = pc.name if pc is not None else ""
        others = tuple(self._other_names())
        # Whether the beat mentions the actor at all, from the attribution rather than
        # the word lists (gm/mentions.py) — only ever able to clear the check.
        acting_ref = next((r for r, a in self.engine.scene.actors.items()
                           if str(a.name) == acting), None)
        named = (self.attribution.mentioned_in(text, acting_ref)
                 if self.attribution is not None and acting_ref else None)
        wrong = narration_mod.wrong_actor(text, acting, pc_name, others, named=named)
        if not wrong:
            return text, [], []

        plain = [narration_mod.pc_to_second_person(narration_mod.page_line(t), pc_name)[0]
                 if pc_name else narration_mod.page_line(t) for t in (tells or []) if t]
        shown = [narration_mod.pc_to_second_person(t, pc_name)[0] if pc_name else t
                 for t in (tells or []) if t]
        sentence, why = wrong[0]
        attempts: list[Attempt] = []
        try:
            reply = client.chat(
                prompts.actor_repair_messages(text, acting, shown, f"{why}: {sentence!r}"),
                self.prose_model, self.prose_host, as_json=True, think=False,
                temperature=0.4, num_predict=400, provider=self.prose_provider,
                api_key=self.prose_key,
                schema={"type": "object",
                        "properties": {"narration": {"type": "string"}},
                        "required": ["narration"]})
            attempts.append(Attempt("repair", reply.seconds, reply.model, reply.text,
                                    note=f"wrong actor: {why}"))
            fixed = self._lift(str(reply.json().get("narration", "")).strip())
        except Exception as exc:  # a failed repair must not lose the turn  # noqa: BLE001
            attempts.append(Attempt("repair", 0.0, self.prose_model,
                                    note=f"wrong actor: failed: {exc}"))
            fixed = ""
        if fixed and not narration_mod.wrong_actor(fixed, acting, pc_name, others) \
                and not self._tells_refuse("wrong-actor", text, fixed):
            return fixed, [f"wrong actor: {why} — rewritten"], attempts
        kept, cut = narration_mod.right_actor(text, acting, pc_name, plain, others,
                                              named=named)
        return kept, [f"wrong actor: {why} — the rewrite failed; cut {len(cut)} "
                      f"sentence(s), the tells stand"], attempts

    @staticmethod
    def _walked_through(outcomes) -> list[str]:
        """The places this beat's walk passed (the travel's `went_by` names), for the
        crowd cut to give the route back when it cuts the sentence that walked it (owner
        note 5 of 2026-11-27). Names, not a mechanic."""
        return [str(n) for o in outcomes or () if getattr(o, "op", "") == "travel"
                and getattr(o, "status", "") != "refused"
                for e in getattr(o, "effects", None) or () if isinstance(e, dict)
                for n in e.get("went_by") or () if n]

    def _who_was_asked(self, player_input: str, outcomes=None):
        """The person the player's line asks something of, when the beat owes them an
        answer: named by the interpreter's reading, else the one person in conversation.
        None out of a fight's way, when nobody or several could be meant, when they are
        down, or when their attitude would refuse a name (`attitude.tells_their_name` — an
        unwilling person's silence is their answer).

        When the party moved, only somebody the reading's talk names at a place this
        turn's walk left, asked before a walk the reading puts after the asking: they
        answer before the player goes. Playtest 2026-11-16 N6: "I go up on deck, ask the
        deckhand what's in the hold, then go ashore and walk to the cathedral" — the walk
        chained, and the question was never answered, because a moved party asked nobody."""
        from types import SimpleNamespace

        from rules import attitude as attitude_mod
        from rules import scope as scope_mod

        from . import interpret as interpret_mod

        scene = self.engine.scene
        if scene.in_encounter or not narration_mod.wants_an_answer(player_input):
            return None
        was = getattr(self, "_was_at", "")
        moved = bool(was and was != str(getattr(scene, "at", "") or ""))
        where = scene
        if moved:
            left = {str(e.get(k) or "") for o in outcomes or ()
                    if getattr(o, "status", "") != "refused"
                    for e in getattr(o, "effects", ()) or ()
                    if isinstance(e, dict) and e.get("kind") == "biome"
                    for k in ("place", "was_place")} | {was}
            left -= {"", str(scene.at or "")}
            where = SimpleNamespace(
                actors={r: a for r, a in scene.people.items()
                        if not a.is_pc and str(getattr(a, "at", "") or "") in left},
                founded=getattr(scene, "founded", ()))
        who = None
        reading = getattr(self, "reading", None)
        if isinstance(reading, dict) and not reading.get("error"):
            actions = [a for a in reading.get("actions") or () if isinstance(a, dict)]
            for k, a in enumerate(actions):
                if a.get("act") == "talk" and str(a.get("target") or "").strip():
                    if moved and not any(b.get("act") in interpret_mod._MOVING_ACTS
                                         for b in actions[k + 1:]):
                        return None     # asked where they arrived: not this door's
                    ref = scope_mod.in_the_room(where, str(a["target"]))
                    who = where.actors.get(ref) if ref else None
                    break
        if who is None and not moved:
            talking = self.engine.talking_to()
            who = talking[0] if len(talking) == 1 else None
        if who is None or who.is_pc or who.is_down \
                or (not moved and not scene.conscious(who.ref)):
            return None
        if not attitude_mod.tells_their_name(who):
            return None
        return who

    def _answer_the_question(self, text: str, who, player_input: str, brief: str,
                             left_behind: bool = False
                             ) -> tuple[str, list[str], list[Attempt]]:
        """`who` was asked something and the beat gave no answer: one small call for
        their spoken answer alone, put before the hand-back. Kept only if it is speech —
        a quotation — and does not hand the turn back itself; otherwise the beat is left
        as written, which the owner accepts: "If not then they can just hit continue",
        and Continue's own words already ask for the answer (`prompts.CARRY_ON`)."""
        try:
            reply = client.chat(
                prompts.answer_messages(str(who.name), player_input, text, brief),
                self.prose_model, self.prose_host, as_json=True, think=False,
                temperature=0.6, num_predict=prompts.ANSWER_NUM_PREDICT,
                provider=self.prose_provider, api_key=self.prose_key,
                schema=prompts.answer_schema())
            attempt = Attempt("answer", reply.seconds, reply.model, reply.text,
                              note=f"unanswered: {who.name}")
            answer = " ".join(str((reply.json() or {}).get("answer") or "").split())
        except Exception as exc:  # noqa: BLE001 — a failed repair must not lose the turn
            return text, [f"unanswered: {who.name} — the call failed "
                          f"({type(exc).__name__}); kept, Continue carries it"], []
        quoted = [answer[s:e] for s, e in speech_mod.spans(answer)]
        if not quoted or narration_mod.HAND_BACK.lower() in answer.lower() \
                or len(answer) > prompts.ANSWER_MAX_CHARS + 40:
            return text, [f"unanswered: {who.name} — the answer did not hold "
                          f"({answer[:60]!r}); kept, Continue carries it"], [attempt]
        # A promise of something later is not this door's to keep: the answer goes and
        # Continue carries it to the planned reply, which rewrites it into what the engine
        # keeps (`planned._promise_kept`). Playtest 2026-11-27, her turn 22: "I'll keep my
        # ears open for your next bout" — an empty promise, lost here only by luck.
        from rules import promises as promises_mod

        from . import beat_verify

        if beat_verify.ENABLED and self.prose_model:
            read = beat_verify.promised_sentence(
                answer, str(who.name), model=self.prose_model, host=self.prose_host,
                provider=self.prose_provider, api_key=self.prose_key)
            if read and read[0] and read[1] != promises_mod.WORK:
                return text, [f"unanswered: {who.name} — the answer promised {read[1]} "
                              f"({answer[:60]!r}); kept, Continue carries it"], [attempt]
        # Asked before walking off (`_who_was_asked`): answered before the departure.
        answered =(narration_mod.put_the_deeds_in(text, answer, before_move=True)
                    if left_behind else narration_mod.put_before_the_hand_back(text, answer))
        if self._tells_refuse("answer", text, answered):
            return text, [f"unanswered: {who.name} — the answer broke one of the beat's "
                          f"tells ({answer[:60]!r}); kept, Continue carries it"], [attempt]
        self.last_said.append({"who": who.ref, "to": "you",
                               "line": " ".join(q.strip("\"“”'‘’ ") for q in quoted)})
        return (answered, [f"asked and not answered: {who.name} answers"], [attempt])

    def _deeds_owed(self, player_input: str, outcomes) -> list[dict]:
        """The deeds the player declared this turn that the beat must show
        (`narration.owed_deeds`). Nothing in a fight — the combat formula and the blow
        checks own that page — and nothing in an intimate beat, whose briefing, content
        rule and exemptions this small call does not carry."""
        reading = getattr(self, "reading", None)
        if not isinstance(reading, dict) or reading.get("error"):
            return []
        if self.engine.scene.in_encounter:
            return []
        mode = str(getattr(getattr(self, "intimate", None), "mode", "") or "")
        if self._intimate_beat() or mode in ("intimate", "fade"):
            return []
        return narration_mod.owed_deeds(reading, player_input, outcomes)

    def _deeds_unshown(self, text: str, player_input: str, outcomes
                       ) -> tuple[list[dict], list[dict]]:
        """(the deeds the page owes, the ones it does not show).

        The deed reader's (`deed_reader.deeds_of` / `read`): every still act the player
        committed to — talk and `other` included, which the cue-word check could not
        judge and so never owed — read back off the page by one enum-constrained call
        and held to it in code. Measured on tests/deeds/gold.py with the owner's labelled
        beats (docs/narrator-guards.md, "The deed on the page"): the shipped cue-word
        check caught 2 of 54 unshown deeds; the reader, 53, with 3 false alarms in 26.

        The same exclusions as `_deeds_owed`: nothing in a fight, nothing in an intimate
        beat. With the reader off (the test suite) or failed, the cue words judge their
        own narrower list, as before."""
        from . import deed_reader

        if deed_reader.ENABLED:
            owed = self._deeds_for_the_page(player_input, outcomes)
            if not owed:
                return [], []
            got = self._read_deeds(text, [d["span"] for d in owed], player_input)
            if not got.error:
                gone = {v.span for v in got.missing}
                return owed, [d for d in owed if " ".join(d["span"].split()) in gone]
        owed = self._deeds_owed(player_input, outcomes)
        return owed, narration_mod.unshown_deeds(text, owed)

    def _deeds_for_the_page(self, player_input: str, outcomes) -> list[dict]:
        """The deeds the page owes as the player's doing, by the reader's wider list
        (`deed_reader.deeds_of`) when it is on, else `_deeds_owed`'s; the same exclusions
        either way — nothing in a fight, nothing in an intimate beat."""
        from . import deed_reader

        if not deed_reader.ENABLED:
            return self._deeds_owed(player_input, outcomes)
        reading = getattr(self, "reading", None)
        if not isinstance(reading, dict) or reading.get("error"):
            return []
        if self.engine.scene.in_encounter:
            return []
        mode = str(getattr(getattr(self, "intimate", None), "mode", "") or "")
        if self._intimate_beat() or mode in ("intimate", "fade"):
            return []
        return deed_reader.deeds_of(reading, player_input, outcomes)

    def _read_deeds(self, text: str, spans: list[str], player_input: str):
        """One deed read, logged as a `deeds-read` row of the turn log."""
        from . import deed_reader

        pc = self.engine.scene.pc()
        got = deed_reader.read(text, spans, player_input, model=self.prose_model,
                               host=self.prose_host, provider=self.prose_provider,
                               api_key=self.prose_key,
                               pc_name=str(getattr(pc, "name", "") or ""))
        self.mention_rows.append(dict(got.as_log(), door="turn"))
        return got

    def _show_declared(self, text: str, unshown: list[dict], player_input: str, *,
                       earlier: list[str] | None, brief: str, facts: list[str] | None,
                       known: set[str], shown: list[dict] | None = None,
                       whole: bool = False, undone: tuple[str, ...] = ()
                       ) -> tuple[str, list[str], list[Attempt]]:
        """The player declared deeds the beat never wrote (owner, 2026-10-01: "describing
        the action as it plays out instead of picking up after the actions i described
        are finished"). One small call for those deeds alone, in the player's order, put
        where they happened — in front of the departure on a move turn, at the start
        otherwise, before the hand-back for a deed done after arriving.

        Kept only when it shows every deed it was asked for, hands nothing back, walks
        nobody anywhere, names nobody the scene does not, puts no words in the player's
        mouth that they did not write, and — for a blow the dice never rolled — hurts
        nobody. "Shows" is the deed reader's word on the passage (`_read_deeds`), not the
        cue words: on the owner's 2026-10-05 turn the model wrote the flirt it was asked
        for twice — "a low, teasing remark about her daring nature" — and the cue word
        "flirt" refused both.

        When it does not hold after two tries, or the call fails, the BACKSTOP opens the
        beat with the player's own line turned onto "you" (`narration.declared_line`,
        AI Dungeon's Do-mode echo), framed least-recently-used and marked ours
        (`deed_lines` → `last_added`, D4). The tradition's first move on any declared
        action is to say it back (declare–determine–describe); a page that never shows the
        player's act is the defect the owner reported, and their own words are the one
        rendering of it that cannot be wrong about what they did."""
        deeds = [str(d.get("span") or d.get("object") or d.get("act")) for d in unshown]
        before = any(d.get("before_move") for d in unshown)
        # On a turn the engine moved the party, a deed the reading does not place BEFORE
        # the move happened where they arrived: the order is the engine's (the travel
        # resolved) and the reading's (`before_move`), never the page's words. Measured
        # 2026-10-16 on the planned town bench, in both narrators' tails: "I find an inn
        # and ask for a room" came back "You approach the counter and ask for a room. You
        # travel for half an hour…" — the deed put at the start, before the walk to the
        # inn, because the reading had not marked it `after_move` (2 of 2 inn beats).
        moved_first = not before and all(d.get("after_move") or d.get("moved")
                                         for d in unshown)
        harmless = any(d.get("act") == "attack" for d in unshown)
        # Where it happens: the scene the player last read, which on a move turn is the
        # place they LEFT — the prose call is shown none of it on an arrival (`stood = []`
        # in `call_prose_messages`), which is half of why the deeds were skipped. A deed
        # done after arriving happens where the brief is: the place they reached.
        where = (str(brief or "")[:1400] if moved_first or not earlier
                 else (earlier or [])[-1])
        scene = self.engine.scene
        lookup = " ".join([where, text, player_input, " ".join(facts or [])])
        people = [str(a.name) for a in scene.actors.values()
                  if not a.is_pc and a.name and any(
                      re.search(rf"\b{re.escape(w)}\b", lookup)
                      for w in str(a.name).split() if len(w) > 2 and w[:1].isupper())]
        spoken = all(d.get("act") in ("talk", "insult") for d in unshown)
        messages = prompts.deeds_messages(
            deeds, player_input, text, where, people, before_move=before,
            harmless=harmless, spoken=spoken,
            already=[str(d.get("span") or d.get("act")) for d in shown or ()])
        attempts: list[Attempt] = []
        why, passage = "", ""
        # Two tries, the second told what was wrong with the first: the shape every
        # retry here has (`narrate_turn`'s re-introduction retry). Measured on the owner's
        # turn: one replay in four wrote the smack again beside the thanks it was asked
        # for, with "ALREADY WRITTEN" in front of it, and lost the repair to that.
        for _try in range(2):
            try:
                reply = client.chat(
                    messages, self.prose_model, self.prose_host, as_json=True,
                    think=False, temperature=0.6, num_predict=prompts.DEEDS_NUM_PREDICT,
                    provider=self.prose_provider, api_key=self.prose_key,
                    schema=prompts.deeds_schema())
                attempts.append(Attempt("deeds", reply.seconds, reply.model, reply.text,
                                        note=f"unshown: {'; '.join(deeds)}"))
                passage = " ".join(str((reply.json() or {}).get("passage") or "").split())
            except Exception as exc:  # noqa: BLE001 — a failed repair must not lose the turn
                why, passage = f"the call failed ({type(exc).__name__})", ""
                break
            why = self._deeds_refusal(passage, unshown, known | set(people),
                                      before_move=before, harmless=harmless, shown=shown,
                                      spoken=spoken, player_input=player_input,
                                      pc=scene.pc(), by_cues=not self._deed_reader_on())
            if not why and self._deed_reader_on():
                got = self._read_deeds(passage, deeds, player_input)
                lost = [v.span for v in got.missing]
                if got.error:
                    lost = [str(d.get("span") or d["act"]) for d in unshown
                            if not narration_mod.shows_deed(passage, d)]
                why = ("does not show " + ", ".join(lost)) if lost else ""
            if not why and undone and self._deed_reader_on():
                # And none of what the engine did not do (gm/checks/refused_deed.py).
                # Playtest 2026-11-27, her line 51: asked for "I will take the raised
                # floor" alone, this passage wrote "You press the coin into the
                # innkeeper's palm" — the give the engine had answered "not carrying".
                got = self._read_deeds(passage, list(undone), player_input)
                done = [v.span for v in got.verdicts if v.verdict == "shown"]
                why = (f"shows {', '.join(done)}, which did not happen" if done
                       # Unread is not believed: the backstop's own spans cannot carry it.
                       else "could not be read for what did not happen" if got.error
                       else "")
            if not why:
                break
            messages = messages + [
                {"role": "assistant", "content": reply.text},
                {"role": "user", "content": f"That passage {why}. Write it again: only "
                                            f"{'; '.join(deeds)}, nothing else."}]
        if why:
            # Never the whole line when part of it did not happen: it would print the
            # undone deed in the player's own words, as done.
            line = narration_mod.declared_line(player_input, deeds,
                                               whole=whole and not undone, said=scene.said)
            if any(narration_mod.to_second_person(u).lower() in line.lower() for u in undone):
                line = ""          # its fallback to the whole line carried one anyway
            if not line:
                return text, [f"declared and not shown: {'; '.join(deeds)} — the passage "
                              f"did not hold ({why}); kept as written"], attempts
            self.deed_lines.append(line)
            passage, note = line, (f"declared and not shown: {'; '.join(deeds)} — the "
                                   f"passage did not hold ({why}: {passage[:60]!r}); "
                                   f"wrote the player's own line {line[:60]!r}")
        else:
            note = (f"declared and not shown: wrote {'; '.join(deeds)}"
                    + (" before the departure" if before else ""))
        if moved_first:
            fixed = narration_mod.put_before_the_hand_back(text, passage)
        else:
            fixed = narration_mod.put_the_deeds_in(text, passage, before_move=before)
        if self._tells_refuse("deeds", text, fixed):
            # The deed written as done against a tell — "you pay" beside "pays nothing
            # more": the beat stays as it was, and the tell says what happened.
            if self.deed_lines and self.deed_lines[-1] == passage:
                self.deed_lines.pop()
            return text, [f"declared and not shown: {'; '.join(deeds)} — the passage broke "
                          f"one of the beat's tells ({passage[:60]!r}); kept as written"], \
                attempts
        return fixed, [note], attempts

    def _blows_unshown(self, text: str, outcomes, player_input: str
                       ) -> tuple[list[dict], list[dict]]:
        """(the player's rolled blows this turn, the ones the page does not show). Each
        owed blow carries `seen`: the page sentence the reader found it in, or "".

        The blows are the engine's (`_blows_from`: an attack outcome that rolled, the
        player's, not the "Battle is joined" declaration), each as its plain second-person
        tell; whether the page shows each is the deed reader's (`deed_reader.read`), the
        tell standing as the deed. Nothing is judged with the reader off or failed: whether
        a sentence shows a blow is not a question for cue words (the owner's direction,
        2026-10-03: models read, code validates)."""
        from . import deed_reader

        if not deed_reader.ENABLED:
            return [], []
        owed = [b for b in self._blows_from(outcomes)
                if b.get("pc") and not b.get("joined") and str(b.get("tell") or "").strip()]
        if not owed:
            return [], []
        # The blow is read, not its result. Playtest 2026-11-27 (owner note 4): her fist's
        # tell "You hit the challenger. the challenger is unconscious and dying." was read
        # as one deed, the reader matched only "lies unconscious and dying", answered
        # `after`, and the blow the page did show ("a heavy-handed blow sends them
        # crashing") was written again at the front of the beat. The engine's own line
        # opens on the blow; what follows it is the consequence (`a0039347` is the same
        # split for strain told after the act).
        spans = [self._blow_alone(b["tell"]) for b in owed]
        got = self._read_deeds(text, spans, player_input)
        if got.error:
            return owed, []
        # By position: two iterative "You hit the orc." are two blows, one key by words.
        verdicts = list(got.verdicts) if len(got.verdicts) == len(owed) else []
        if not verdicts:
            return owed, []
        for b, v in zip(owed, verdicts):
            b["seen"] = v.sentence if not v.missing else ""
        return owed, [b for b, v in zip(owed, verdicts) if v.missing]

    @staticmethod
    def _blow_alone(tell: str) -> str:
        """The engine's blow line without its consequence: its first sentence. Our own
        text's shape (`Engine` writes the blow first), never a reading of the model's."""
        parts = narration_mod._sentences(" ".join(str(tell or "").split()))
        return parts[0] if parts else str(tell or "")

    @staticmethod
    def _blow_at(text: str, owed: list[dict], first: dict) -> int:
        """Where a missing blow goes so the page keeps the engine's order: after the page
        sentence showing the last blow rolled before it, else before the one showing the
        first blow rolled after it, else the start (nothing else of the fight is shown:
        declare, determine, describe). Owner note 4 of 2026-11-27: the fist's repair went
        to position 0, ahead of the bite the page already showed — "dying" before the bite
        was thrown."""
        at = next(i for i, b in enumerate(owed) if b is first)
        for b in reversed(owed[:at]):
            seen = b.get("seen") or ""
            if seen and seen in text:
                return text.find(seen) + len(seen)
        for b in owed[at + 1:]:
            seen = b.get("seen") or ""
            if seen and seen in text:
                return text.find(seen)
        return 0

    def _show_blows(self, text: str, outcomes, player_input: str, *,
                    earlier: list[str] | None, brief: str,
                    known: set[str]) -> tuple[str, list[str], list[Attempt]]:
        """The player's rolled blow, missing from its beat, written onto it.

        The house shape (`_show_declared`'s, whose call and refusals this reuses): one
        small call for the blows alone, told what the dice decided — the engine's line is
        the deed — kept only if the deed reader then finds every blow in it and the
        structural refusals pass (no hand-back, nobody invented, and nobody hurt by a blow
        that missed). Otherwise the backstop: the engine's own line for the blow. Either
        goes where the engine's order puts it among the blows the page shows
        (`_blow_at`), or at the start when it shows none — declare, determine, describe —
        marked ours (`deed_lines` → `last_added`, D4)."""
        owed, unshown = self._blows_unshown(text, outcomes, player_input)
        if not unshown:
            return text, [], []
        # The engine's line with its numbers off (`page_line`): handed to the model as the
        # deed, "for 5 piercing" came back "piercing his flesh for 5 damage" (live,
        # 2026-10-17), and the backstop below writes the same line onto the page.
        lines = [narration_mod.page_line(" ".join(str(b["tell"]).split())) for b in unshown]
        deeds = [{"act": "attack", "span": line} for line in lines]
        # Blows that hurt nobody (off the outcome RECORD through `_changes_from`, the one
        # reader of effect records here — never the tells' words): the passage may not
        # wound anybody for them.
        pc = self.engine.scene.pc()
        harmless = not any(
            e.get("kind") in ("damage", "condition", "ability_damage")
            and e.get("ref") != getattr(pc, "ref", "pc")
            for e in self._changes_from([o for o in outcomes or ()
                                         if getattr(o, "op", "") == "attack"]))
        where = (earlier or [""])[-1] if earlier else str(brief or "")[:1400]
        scene = self.engine.scene
        lookup = " ".join([where, text, " ".join(lines)])
        people = [str(a.name) for a in scene.actors.values()
                  if not a.is_pc and a.name and str(a.name).lower() in lookup.lower()]
        messages = prompts.deeds_messages(lines, player_input or " ".join(lines), text,
                                          where, people, before_move=False,
                                          harmless=harmless)
        attempts: list[Attempt] = []
        why, passage = "", ""
        for _try in range(2):
            try:
                reply = client.chat(
                    messages, self.prose_model, self.prose_host, as_json=True,
                    think=False, temperature=0.6, num_predict=prompts.DEEDS_NUM_PREDICT,
                    provider=self.prose_provider, api_key=self.prose_key,
                    schema=prompts.deeds_schema())
                attempts.append(Attempt("blows", reply.seconds, reply.model, reply.text,
                                        note=f"unshown: {'; '.join(lines)}"))
                passage = " ".join(str((reply.json() or {}).get("passage") or "").split())
            except Exception as exc:  # noqa: BLE001 — a failed repair must not lose the turn
                why, passage = f"the call failed ({type(exc).__name__})", ""
                break
            why = self._deeds_refusal(passage, deeds, known | set(people),
                                      before_move=False, harmless=harmless,
                                      player_input=player_input, pc=scene.pc(),
                                      by_cues=False)
            if not why:
                got = self._read_deeds(passage, lines, player_input)
                lost = [v.span for v in got.missing]
                if got.error:
                    why = f"could not be read back ({got.error[:60]})"
                elif lost:
                    why = "does not show " + ", ".join(lost)
            if not why:
                break
            messages = messages + [
                {"role": "assistant", "content": reply.text},
                {"role": "user", "content": f"That passage {why}. Write it again: only "
                                            f"{'; '.join(lines)}, nothing else."}]
        at = self._blow_at(text, owed, unshown[0])

        def placed(passage: str) -> str:
            if at <= 0:
                return narration_mod.put_the_deeds_in(text, passage, before_move=False)
            return f"{text[:at].rstrip()} {passage} {text[at:].lstrip()}".strip()

        if not why and self._tells_refuse("blows", text, placed(passage)):
            # The blow written against a tell: the engine's own line instead, as when the
            # passage did not hold.
            why = "breaks one of the beat's tells"
        if why:
            passage = " ".join(lines)
            self.deed_lines = list(getattr(self, "deed_lines", None) or []) + \
                narration_mod._sentences(passage)
            note = (f"a blow left off the page: {'; '.join(lines)[:120]} — the passage did "
                    f"not hold ({why}); wrote the engine's own line")
        else:
            note = f"a blow left off the page: wrote {'; '.join(lines)[:120]}"
        return placed(passage), [note], attempts

    @staticmethod
    def _deed_reader_on() -> bool:
        from . import deed_reader

        return deed_reader.ENABLED

    @staticmethod
    def _deeds_refusal(passage: str, unshown: list[dict], known: set[str], *,
                       before_move: bool, harmless: bool,
                       shown: list[dict] | None = None, spoken: bool = False,
                       player_input: str = "", pc=None, by_cues: bool = True) -> str:
        """Why the deeds passage cannot go in, or "" when it can. `by_cues` judges
        "does it show the deeds" by cue words — only when the deed reader is off; with it
        on, `_show_declared` asks the reader after every structural test here passes."""
        if not passage:
            return "empty"
        if len(passage) > prompts.DEEDS_MAX_CHARS + 40:
            return "too long"
        if by_cues:
            missing = [d for d in unshown if not narration_mod.shows_deed(passage, d)]
            if missing:
                return "does not show " + ", ".join(str(d.get("span") or d["act"])
                                                    for d in missing)
        # A deed the beat already wrote, written again: measured twice in four replays of
        # the owner's turn before `already` named them (see `prompts.deeds_messages`).
        again = [d for d in shown or () if narration_mod.shows_deed(passage, d)]
        if again:
            return "writes again " + ", ".join(str(d.get("span") or d["act"]) for d in again)
        # The demonstration copied: the arrival block's own copy of it was written word
        # for word as an opening ("You take his hand, thank him…", to a woman).
        if narration_mod.build_echo_index(prompts.deeds_shape(before_move, spoken)) \
                & narration_mod.build_echo_index(passage):
            return "copies the example"
        bare = speech_mod.unquoted(passage)
        if "?" in bare or narration_mod.HAND_BACK.lower() in passage.lower():
            return "hands the turn back"
        if narration_mod.narrator_in_first_person(passage):
            return "first person"
        if before_move and re.search(r"\b(?:arriv\w*|you are (?:now )?(?:at|in)\b)",
                                     bare, re.I):
            return "walks them somewhere"
        if harmless and re.search(r"\b(?:blood\w*|bleed\w*|wound\w*|gash\w*|injur\w*|"
                                  r"bruis\w*|broken|dead|dies|kill\w*)\b", bare, re.I):
            return "hurts somebody the dice did not"
        invented = narration_mod.invented_names(passage, known)
        if invented:
            return "names " + ", ".join(invented)
        # Only the player speaks for their character (gm/checks/speaks_for_player.py): the
        # passage says what they said in their own words, or reports it — never new lines.
        from .checks.speaks_for_player import invented_lines

        if invented_lines(passage, player_input, (), str(getattr(pc, "name", "") or ""),
                          str(getattr(pc, "ref", "") or "pc")):
            return "puts words in the player's mouth they never wrote"
        return ""

    def _repair_misnamed(self, text: str, attribution) -> tuple[str, list[str], list[Attempt]]:
        """A name written on the wrong person: the words name one person here and the
        sentence is about another (gm/mentions.py `Mention.misnamed`). One targeted
        rewrite of the flagged sentences, kept only if the wrong name is gone from each.

        No mechanical backstop, on purpose: the flag is the labeller's word against the
        name's, and a swap on a wrong flag would write the wrong name — which is exactly
        what `creature_nouns_for_pc` did when it guessed. A failed rewrite leaves the
        sentence and says so in the repairs."""
        from . import mentions as mentions_mod

        names = {r: str(a.name) for r, a in self.engine.scene.actors.items()}
        flagged = attribution.misnamed()
        try:
            reply = client.chat(
                mentions_mod.repair_messages(text, flagged, names),
                self.prose_model, self.prose_host, as_json=True, think=False,
                temperature=0.3, num_predict=120 + 80 * len(flagged),
                provider=self.prose_provider, api_key=self.prose_key,
                schema=mentions_mod.repair_schema(len(flagged)))
            attempt = Attempt("repair", reply.seconds, reply.model, reply.text,
                              note=f"misnamed: {len(flagged)} sentence(s)")
            got = reply.json() or {}
        except Exception as exc:  # a failed repair must not lose the turn  # noqa: BLE001
            return text, [f"misnamed: the rewrite failed ({type(exc).__name__}); "
                          f"{len(flagged)} sentence(s) left as written"], []
        fixed, notes = text, []
        for i, m in enumerate(flagged, 1):
            new = str(got.get(f"s{i}") or "").strip()
            wrong = mentions_mod.name_words_of(names.get(m.code, ""))
            if (new and m.sentence in fixed
                    and not wrong & mentions_mod.name_words_of(new)
                    and 0.5 <= len(new) / max(1, len(m.sentence)) <= 2.0
                    and not self._tells_refuse("misnamed", fixed,
                                               fixed.replace(m.sentence, new, 1))):
                fixed = fixed.replace(m.sentence, new, 1)
                notes.append(f"misnamed: {m.phrase!r} was {names.get(m.model, m.model)} "
                             f"— rewritten")
            else:
                notes.append(f"misnamed: {m.phrase!r} may be {names.get(m.model, m.model)}"
                             f" — the rewrite did not hold; left as written")
        return fixed, notes, [attempt]

    # --- Call 2 -------------------------------------------------------------------------

    def _narrate_planned(self, outcomes: list, player_input: str, brief: str,
                         earlier: list[str] | None, *, scene_now: str = "",
                         pull: dict | None = None, claim: str = "",
                         shown: list[str] | None = None,
                         since: list[str] | None = None):
        """The beat written by the planned narrator (gm/planned.py), or why it was not.

        Returns `(draft, "", [])` — the planned beat's text, notes, attempts, the plan's
        messages, a schema and the reply's shape, for `narrate_turn`'s tail — or
        `(None, why, attempts)` when a slot call failed or came back empty: the caller
        then writes the beat with the free narrator — never an empty page — and logs why,
        with the slot calls that were made. A wedged Ollama (`ModelStalled`) is not a
        planned failure and is raised: the free narrator would wait out the same stall.

        The prose role's model, host, provider and key — the `who` the free path uses —
        so a hosted narrator writes planned beats too. A hosted provider ignores the
        grammar (`client.chat`); every slot reply is still parsed through `Reply.json`,
        and a slot that ran past its ceiling is cut back to a whole sentence."""
        import logging

        from . import planned

        said_before = len(self.last_said)
        tagged = list(shown if shown is not None else (earlier or []))
        plain = list(earlier or [])

        def _check(key: str, text: str) -> str:
            """What is wrong with a slot that a re-ask of that slot alone can mend. The
            reply slot only, and only narration in a speaker's quotes: measured on the
            first live planned beat (2026-10-10), the master of the market answered
            "…but the master of the market maintains the order of these stalls" and
            `narration-in-quotes` cut the whole answer, leaving the player's question
            unanswered on the page. The check is the registered one, so the slot is
            judged exactly as the page will be."""
            if key != "reply":
                return ""
            from .checks.narration_in_quotes import quoted_narration

            found = quoted_narration(text, self.last_said[said_before:],
                                     dict(self.engine.scene.actors))
            if not found:
                return ""
            return (f"The words in quotes are narration, not speech ({found[0][1]}): the "
                    f"speaker says \"I\" of themselves and never their own name or title.")

        # A slot carrying somebody else's matter is read back for whether it made the
        # matter the player's own goal (`planned._not_their_goal`; the owner's report of
        # 2026-10-27). Off with the read back (the suite), as every read back is.
        from . import beat_verify

        goal = None
        if beat_verify.ENABLED and self.prose_model:
            route = {"model": self.prose_model, "host": self.prose_host,
                     "provider": self.prose_provider, "api_key": self.prose_key}

            def goal(matter: str, text: str):
                return beat_verify.own_goal_sentence(text, matter, **route)

        # And the reply of somebody who holds no work for the player, read back for work
        # made up on the spot (`planned._no_job_made_up`; the same report's hiring table).
        job = None
        if beat_verify.ENABLED and self.prose_model:
            def job(speaker: str, text: str, held: str = ""):
                return beat_verify.invented_job_sentence(text, speaker, held=held, **route)

        # And a reply read for a promise of something later (`planned._promise_kept`;
        # playtest 2026-11-27 class I), rewritten into what the engine keeps. Off with the
        # read back.
        promise = None
        if beat_verify.ENABLED and self.prose_model:
            def promise(speaker: str, text: str):
                return beat_verify.promised_sentence(text, speaker, **route)

        # And a reply read against what its speaker knows (`planned._knowledge_kept`;
        # playtest 2026-11-16 #54/#58/#66/#96). Off with the read back.
        known = None
        if beat_verify.ENABLED and self.prose_model:
            def known(speaker: str, text: str, facts):
                return beat_verify.against_tells(text, facts, speaker=speaker or "they",
                                                 **route)

        # The extra step (the owner, 2026-11-02): the written beat read sentence by sentence
        # against its own tells, a slot that breaks one asked again with the tell named
        # (`planned._tells_kept`, docs/narration-faithfulness.md). Off with the read back.
        faith = None
        self.last_tells_remade = []
        if beat_verify.ENABLED and self.prose_model and planned.tells_check_on():
            pc = self.engine.scene.pc() if hasattr(self.engine.scene, "pc") else None
            who_pc = getattr(pc, "name", "") or ""

            def faith(text: str, tells):
                return beat_verify.against_tells(text, tells, who=who_pc, **route)

            # A remake is also judged against the one tell it was remade for, the fact
            # first (`planned._tells_kept`).
            faith.second = lambda sentence, tell: beat_verify.second_on_tell(
                sentence, tell, who_pc, **route)
            # And each act slot for whether it says what came of it (`planned._came_out`,
            # playtest 2026-11-20 #7).
            faith.came = lambda passage, result: beat_verify.outcome_told(
                passage, result, who_pc, **route)

        try:
            beat = planned.write(
                self.engine, brief=brief, outcomes=outcomes, player_input=player_input,
                goal=goal, job=job, faith=faith, known=known, promise=promise,
                who=(self.prose_model, self.prose_host, self.prose_provider,
                     self.prose_key),
                # The beat before, as the bench showed it: its last 900 characters.
                last_beat=tagged[-1][-900:] if tagged else "",
                last_plain=plain[-1][-900:] if plain else "",
                since=since, scene_now=scene_now,
                # The open matter as the engine holds it, never `text`: that is the free
                # narrator's rendering, whose head is an instruction (gm/planned.py, rough
                # edge 3). The slot is built from its title, fact, whose it is and how it
                # reaches the player (`planned.matter_slot`). A pull that yielded asks
                # nothing of the beat.
                pull=(None if not pull or pull.get("yielded") else dict(pull)),
                claim=prompts.false_claim_block(claim) if claim else "",
                lift=self._lift, check=_check,
                # The interpreter's reading of the line (`views` sets it on the agent),
                # for the slot that must not walk a player the engine did not move.
                reading=getattr(self, "reading", None))
        except client.ModelStalled:
            raise
        except Exception as exc:  # noqa: BLE001 — any failure hands the beat to free
            del self.last_said[said_before:]
            calls = getattr(exc, "calls", None) or []
            why = (f"planned narration failed ({type(exc).__name__}: {str(exc)[:140]}): "
                   f"the free narrator wrote this beat")
            logging.getLogger("pathfindergm").warning("%s", why)
            return None, why, [Attempt("plan-slot", c["seconds"], c["model"], c["raw"],
                                       note=f'{c["key"]}: {c["note"]}')
                               for c in calls]
        self.last_narration = "planned"
        # The promises the replies made as the engine keeps them, recorded now the beat
        # stands (rules/promises.py): the reply on the page is their tell, and the turn log
        # holds it. Not put among the turn's outcomes: the checks after this read those
        # as what the beat must still tell, and the reply has told it.
        from rules import promises as promises_mod

        for p in beat.promised:
            kept = promises_mod.promise(self.engine, p["ref"], p["terms"])
            if kept is not None:
                self.mention_rows.append({"kind": "promise", "ref": p["ref"],
                                          "tell": kept.tell})
        if beat.faith:
            # Every read of the tells check, for the turn log: what it judged, what the
            # second read refused, what code dropped, and the seconds — the step's cost and
            # its false-alarm rate read off real saves.
            self.mention_rows.append({"kind": "tells-faith", "reads": list(beat.faith),
                                      "remade": [{k: r[k] for k in ("slot", "passed")}
                                                 for r in beat.remade]})
        # The slots it remade or cut, for the machine-corrections training log, written
        # once the beat has its place on the transcript (`corrections.log_auto`).
        self.last_tells_remade = list(beat.remade)
        # Who said what, from the slots that stood: a slot asked again (a copied "still",
        # a reply with narration in its quotes) left its first answer's lines behind.
        kept = self.last_said[said_before:]
        del self.last_said[said_before:]
        self.last_said.extend(r for r in kept if str(r.get("line") or "") in beat.text)
        # The input that wrote this beat, for "That's wrong" (play/corrections.py): the
        # plan as one prompt, and every slot call exactly as it was sent.
        self.last_prose_messages = beat.messages
        # One row a slot, the call whose answer stood and the text it put on the page: a
        # remake asks exactly that call again (`planned.remake`, rough edge 5).
        self.last_prose_slots = [
            {k: s[k] for k in ("key", "messages", "reply", "wrote", "max", "speaker",
                               "speaker_name", "dropped", "not_own") if k in s}
            for s in beat.slots]
        # The act slots as they stood, for the narrator checks' repairs (`keep_act_slots`).
        self.last_act_slots = _act_slots(beat.slots)
        self.last_prose_model = beat.model
        self.last_suggestions = list(beat.suggestions)
        attempts = [Attempt("plan-slot", c["seconds"], c["model"], c["raw"],
                            note=c["key"] + (f' — {c["note"]}' if c["note"] else ""))
                    for c in beat.calls]
        schema = prompts.prose_schema(max_chars=sum(s["max"] for s in beat.slots))
        return {"text": beat.text, "notes": list(beat.notes), "attempts": attempts,
                "messages": beat.messages, "schema": schema,
                "shape": 'Reply with a JSON object: {"narration": "..."}.'}, "", []

    def remake_planned(self, page: str, entry: dict, picked: list[str], note: str = "",
                       earlier: list[str] | None = None, now: dict | None = None
                       ) -> tuple[str, Attempt, list[dict], dict]:
        """"That's wrong" on a planned beat (rough edge 5): the slots that wrote what the
        player picked are asked again, each its own kept call, and the rest of the page
        stands. Returns (text, attempt, the slot calls, each slot's text now) — the first
        three as `repair_beat` gives them, so the corrections log keeps the calls as the
        remake's `repair_messages`. The page pass and the hand-back, as a free remake has."""
        from . import planned

        complaint = "The player marked this wrong." + (
            f" What the player says is wrong: {note}" if str(note or "").strip() else "")
        text, calls, seconds, slots_now = planned.remake(
            page, entry, picked, complaint,
            (self.prose_model, self.prose_host, self.prose_provider, self.prose_key),
            lift=self._lift, now=now)
        text, notes = self._page_pass(text, earlier)
        # The death page remade still ends on the death (`_groom`'s rule, the same reason).
        text, _ = (narration_mod.drop_hand_back(text) if self._player_dead()
                   else narration_mod.end_on_the_scene(text))
        attempt = Attempt("polish", seconds, calls[-1]["model"] if calls else self.prose_model,
                          "\n".join(c["reply"] for c in calls),
                          note="the player marked it wrong — planned slots: "
                               + ", ".join(c["key"] for c in calls)
                               + (f" — page: {'; '.join(notes)}" if notes else ""))
        return text, attempt, calls, slots_now

    @surfaces_a_stall
    def narrate_turn(self, outcomes: list, player_input: str, brief: str,
                     earlier: list[str] | None = None, *,
                     scene_now: str = "",
                     pull: dict | None = None,
                     claim: str = "",
                     shown: list[str] | None = None,
                     beat: int = 0,
                     since: list[str] | None = None) -> tuple[str, list[str], list[Attempt]]:
        """The whole turn as prose, written after the engine has decided it.

        `since`: the engine's lines that carried the scene on after the last narrated beat
        (`narration.since_narrated`), for the prompt (docs/narrator-after-defeat.md).

        The other half of `intents_first`. Here the prose call is the only one there is,
        so every check that used to run over call 1's narration runs over this instead —
        the prose is still reviewed, still polished, still has the body and hand-back
        backstops under it. What is gone is `_repair_outcome_claims`, and it is gone
        The claim repair runs here too, and did not until stage 6: it was left out
        because "it cannot happen — the model is being shown what the dice did", which
        is the prompt-rule reasoning this repo's first law says fails. Being shown the
        outcome does not stop a model adding a mechanic the outcome never contained;
        measured across the twelve real campaigns, 2.2% of the beats the player read
        carry one. What it DOES mean is that a claim the dice already made is reporting
        rather than invention, so the detector is handed what the engine backed instead
        of being switched off — `rules.intents.claims_the_engine_backs`.
        """
        fighting = self.engine.scene.in_encounter
        tells = [o.tell for o in outcomes if getattr(o, "tell", "")]
        self.last_suggestions: list[str] = []
        # THE SCENE for the creatures' turns that follow in this request, written the
        # planned way (`_narrate_turn_planned`).
        self.last_brief = brief
        # The content rule for THIS beat, decided in code (gm/intimate.py): an intimate
        # scene between adults at an explicit table gets its own briefing and the
        # owner's passages; a child present or named forces the fade; everything else is
        # the ordinary turn. Read from the plain beats, which every check reads.
        # `beat` turns the owner's passages over from one beat to the next.
        self.intimate = intimate_mod.decide(player_input, earlier, self.engine.scene,
                                            beat=beat)
        demos = self.intimate.demonstrations
        # Which narrator writes this beat (the owner's switch, 2026-10-10; gm/planned.py):
        # read live, so a change in Settings holds from the next beat. Recorded on the
        # agent for the turn log and the "That's wrong" input (play/corrections.py), so
        # training data and comparisons know which narrator wrote what.
        # Never for an intimate beat: the planned path has no briefing, no demonstrations
        # and no 3,000-character budget for one, so an intimate beat is always free.
        self.last_narration = "free"
        self.last_prose_slots: list[dict] = []
        fallback: list[str] = []
        planned_attempts: list[Attempt] = []
        planned_draft = None
        if not self._intimate_beat():
            from rules import houserules

            if houserules.narration() == "planned":
                planned_draft, why, planned_attempts = self._narrate_planned(
                    outcomes, player_input, brief, earlier, scene_now=scene_now, pull=pull,
                    claim=claim, shown=shown, since=since)
                if planned_draft is None:
                    fallback.append(why)
        if planned_draft is not None:
            text, early = planned_draft["text"], planned_draft["notes"]
            attempts = planned_draft["attempts"]
            messages, schema = planned_draft["messages"], planned_draft["schema"]
            shape, planned = planned_draft["shape"], True
        else:
            text, early, attempts, messages, schema = self._free_draft(
                outcomes, player_input, brief, earlier, scene_now=scene_now, pull=pull,
                claim=claim, shown=shown, since=since, demos=demos, fighting=fighting,
                tells=tells, fallback=fallback, planned_attempts=planned_attempts)
            shape, planned = "", False
            if not text:
                return "", early, attempts
        # Everything below is every narrated beat's, whichever narrator drafted it: one
        # copy, for the reason `_groom`'s docstring gives (four copies of the grooming
        # chain drifted). A planned beat (gm/planned.py) differs in exactly three places,
        # each because the step would write free prose back over the plan:
        #   * no scene-length floor (`narration.MIN_SCENE_CHARS`, 800): a planned beat
        #     runs 380-580 characters by design (measured 2026-10-09), and the floor's
        #     repair is a free-prose rewrite of the whole beat, lengthened — the very
        #     prose the switch turns off;
        #   * no whole-beat polish (`_groom(whole_rewrite=False)`): the same rewrite,
        #     asked for whatever the review finds. Everything sentence-sized stays — the
        #     truth pass's sentence repairs, the misnamed repair, the asked-and-unanswered
        #     line, the declared deeds — as do every deterministic backstop and the page
        #     pass;
        #   * the undeclared-blow and -arrival retries are asked under the plan's own
        #     briefing (`messages` is the plan; `shape` names the reply), not the free one.
        # The hand-back question is kept: every beat in this game ends on one
        # (`narration.end_on_the_scene`), and the plan's last slot never writes it.
        #
        # The narrator's own draft, before any groom or rewrite touched it: what the
        # model itself wrote for this prompt, beside the page the player judged.
        self.last_prose_draft = text
        # A beat the grammar closed mid-word (`maxLength` ends the string cleanly, so the
        # reply parses): cut back to its last whole sentence before anything reads it.
        # 2026-09-30, item 6: "…pick it up. They'" shipped as "They'. What do you do?".
        text, gone = narration_mod.trim_unfinished(text)
        if gone:
            early.append(f"cut off mid-sentence: trimmed {gone[:60]!r}")
        # A blow at the player that nobody declared (docs/declared-not-guessed.md, the
        # blows door): a check now, not a door into a fight. Not in an intimate scene
        # between adults, where nobody here is hostile (`intimate.partners`) and the
        # detector's verbs are the scene's own: probed 2026-10-01, "Mira grabs your hair
        # and pulls you down to her" and "she drives her hips against you" both read as
        # undeclared blows, and the repair asks for the beat again "threatening,
        # squaring up or reaching" — an intimate scene rewritten as a menace, or cut.
        if not self._intimate_beat():
            text, note, struck_attempts = self._undeclared_blows(text, messages, schema,
                                                                 shape=shape)
            attempts.extend(struck_attempts)
            if note:
                early.append(note)
        # And, in a fight, anybody the prose brings in that nobody declared.
        text, note, arrival_attempts = self._undeclared_arrivals(text, messages, schema,
                                                                 shape=shape)
        attempts.extend(arrival_attempts)
        if note:
            early.append(note)
        # No claim repair here on purpose: the engine has already resolved the turn, so
        # "the blow lands" is a fact being reported, not an outcome being invented.
        # Who died, before grooming: the review needs it to ask for the death, the
        # dead-men cut needs it to spare the killing sentence, and the backstop below
        # needs it last.
        deaths = self._deaths_from(outcomes)
        # The doors this turn forced or picked, for the review's held-door check.
        self.doors = self._doors_from(outcomes)
        self.deed_lines = []
        text, repairs, groom_attempts = self._groom(
            text, earlier=earlier or [],
            # No floor on a planned beat (the docstring): its short length is the design.
            min_chars=(0 if planned else narration_mod.MIN_COMBAT_CHARS if fighting
                       else narration_mod.MIN_SCENE_CHARS),
            max_chars=narration_mod.MAX_COMBAT_CHARS if fighting else 0,
            whole_rewrite=not planned,
            player_input=player_input, brief=brief, hand_back=True, claims=True,
            backed=claims_the_engine_backs(outcomes), deaths=deaths, pull=pull,
            claim=claim, blows=self._blows_from(outcomes),
            cast=self._cast_from(outcomes), facts=tells,
            changes=self._changes_from(outcomes),
            ctx=self._beat_context("turn", player_input=player_input, brief=brief,
                                   outcomes=outcomes, tells=tells, pull=pull,
                                   planned=planned),
            outcomes=list(outcomes or []))
        repairs = early + repairs
        attempts.extend(groom_attempts)
        # Somebody else's matter made the player's goal, on a free beat (the planned one
        # read its matter slot as it wrote it): read back, and the sentence cut.
        if not planned:
            text, note = self._not_their_goal(text, pull, outcomes)
            if note:
                repairs.append(note)
        # The backstop, after the rewrite has had its chance: an authored line chosen
        # by the death's own axes and never the same one twice running. What it adds
        # is remembered on `last_added`, so the transcript can mark it and the next
        # prose call is not shown our sentence as its own (docs/narrator-guards.md D4).
        before = text
        text, pressed = narration_mod.press_the_death(text, deaths,
                                                      said=self.engine.scene.said)
        self.last_added = narration_mod.added_sentences(before, text)
        # And the body's authored lines, which the truth pass's backstop put on inside the
        # groom (gm/checks/body_shown.py): ours, so never shown back as the model's (D4).
        from .checks import body_shown, light_shown, power_unbacked, sleep_kept, time_kept

        self.last_added += [s for s in (*body_shown.authored_in(text),
                                        *sleep_kept.authored_in(text),
                                        *time_kept.authored_in(text),
                                        *power_unbacked.authored_in(text),
                                        *light_shown.authored_in(text))
                            if s not in self.last_added]
        # What of the body this page told, so the next beat does not owe it again within
        # the hour (`body_shown.owed`, playtest 2026-11-16 #25).
        if not self.engine.scene.in_encounter:
            body_shown.note_told(self.engine.scene, text)
        # And the deeds backstop's opening built from the player's own line
        # (`_show_declared`): ours too.
        self.last_added += [s for s in self.deed_lines
                            if s in text and s not in self.last_added]
        if pressed:
            repairs.append(f"a kill left off the page: wrote the death of "
                           f"{', '.join(pressed)}")
        return text, repairs, attempts

    def _free_draft(self, outcomes: list, player_input: str, brief: str,
                    earlier: list[str] | None, *, scene_now: str, pull: dict | None,
                    claim: str, shown: list[str] | None, since: list[str] | None, demos,
                    fighting: bool, tells: list[str], fallback: list[str],
                    planned_attempts: list) -> tuple:
        """The free narrator's draft of the beat (the narrator as it has always written):
        `(text, early, attempts, messages, schema)`, `text` empty when every model failed.
        `narrate_turn` runs the beat's tail over it, the same tail a planned draft gets."""
        # This call is handed NO history at all — `[]` — so the ledger is the only
        # thing standing between it and a campaign with no past. It is cheap and it is
        # numberless, and the prose call is the one that actually writes the page.
        messages = prompts.call_prose_messages(
            brief, [], player_input, tells, in_combat=fighting,
            # `shown`: the same beats with their speaker tags written back, for the
            # model's eyes only (`speech.retag`); every check below reads `earlier`.
            enemy=self._current_enemy(), earlier=shown if shown is not None else earlier,
            ledger=getattr(self, "ledger", None),
            # Last in the prompt, after the tells: the scene this moment and the one
            # open matter nearest to hand (docs/narrator-guards.md D6, D7), and the
            # claim the engine holds false, when the player made one.
            scene_now_block=scene_now, pull=str((pull or {}).get("text") or ""),
            claim=prompts.false_claim_block(claim) if claim else "",
            scene_mode=self.intimate.mode,
            demonstrations=demos.examples if demos is not None else None,
            # What the player did before setting off, in their words: on an arrival it
            # opens the block, so the beat starts where they were (owner, 2026-10-01).
            before_leaving=[str(d.get("span")) for d in self._deeds_for_the_page(
                player_input, outcomes) if d.get("before_move") and d.get("span")],
            since=since, model=self.prose_model)
        schema = prompts.prose_schema(
            narration_mod.MIN_COMBAT_CHARS if fighting
            else narration_mod.MIN_SCENE_CHARS, max_chars=2200,
            # The intimate beat is asked for 3,000 characters (the owner's figure), which
            # the grammar cannot hold (GRAMMAR_MAXLENGTH_CEILING): no `maxLength`, and the
            # token budget bounds it instead. Every other beat is clamped as before.
            unbounded=self._intimate_beat())
        budget = prompts.INTIMATE_NUM_PREDICT if self._intimate_beat() else 1400
        # The input that writes this beat, kept for "That's wrong" (play/corrections.py):
        # a beat the player rejects is a training example only beside the exact prompt
        # that produced it, and the turn log keeps 300 characters of each reply and none
        # of the prompt. `last_prose_model` is set below to whichever model's beat stood.
        self.last_prose_messages = messages
        self.last_prose_model = ""

        # Prose gets the second model call 1 has always had. It never did, and the
        # gap was invisible until the beat a model declines to write: one call,
        # one whiff, and the turn drops to the holding line with the scene
        # frozen. A tune that will not write a passage is not a broken model —
        # it is the wrong model for that beat, which is the entire reason the
        # fallback role exists. Truncation and junk take the same road out.
        from play import modelcfg

        schedule = [(self.prose_model, self.prose_host, self.prose_provider,
                     self.prose_key)]
        spare = modelcfg.for_role("fallback") or {}
        if spare.get("model") and spare["model"] != self.prose_model:
            # Not handed a beat it cannot write because it was never pulled (item 18;
            # the same check as the plan's schedule).
            spare_host = spare.get("host", self.prose_host)
            spare_provider = spare.get("provider", "ollama")
            if client.has_model(spare["model"], spare_host, spare_provider) is False:
                client.say_missing_once(spare["model"], spare_host, role="fallback")
            else:
                schedule.append((spare["model"], spare_host, spare_provider,
                                 spare.get("api_key", "")))

        # A planned beat that failed hands over here, its calls kept for the log.
        attempts: list[Attempt] = list(planned_attempts)
        text, reply = "", None
        # The best beat the deflection check rejected, kept for the backstop below.
        best_lost: tuple[str, list[str]] | None = None
        present = [a.name for a in self.engine.scene.actors.values() if not a.is_pc]
        thread = str((getattr(self.engine.scene, "thread", None) or {}).get("subject") or "")
        for model, host, provider, key in schedule:
            reply = None
            try:
                # 1400, not 900. Measured 2026-09-04 with the scene floor at 1000
                # characters: two turns in three died "Unterminated string" on
                # BOTH models — the narration ran towards the 2,000-character
                # ceiling, and with the suggestions and the escaped quotes on top
                # the 900-token budget ended inside the string. The grammar can
                # close a string it is given the tokens to close.
                reply = client.chat(
                    messages, model, host, as_json=True, think=False,
                    temperature=0.8, num_predict=budget, provider=provider,
                    api_key=key, schema=schema,
                    timeout=(PRIMARY_TIMEOUT if model == self.prose_model
                             else FALLBACK_TIMEOUT))
                data = reply.json()
                text = self._lift(str(data.get("narration", "")).strip())
                # The prose reply's own "you could". Under intents-first the plan
                # call is told to write nothing, so its suggestions are empty, and
                # this call's — admitted by the schema, and good — were parsed and
                # dropped. Reported at the table, 2026-09-05: "there are no options
                # there should be 3 options".
                self.last_suggestions = _suggestions(data)
            except Exception as exc:
                # A wedged Ollama ends the beat here (ponytail audit #6): the spare, the
                # retries and every read-back after would only meet it again, and the
                # player is owed the restart sentence (`surfaces_a_stall`).
                if isinstance(exc, client.ModelStalled):
                    raise
                # The reply itself, and the real elapsed time. The turn log's own
                # comment records learning this once — "the attempts were unpacked
                # into `_` and dropped, so the one diagnosable artefact never
                # existed" — and this path still dropped both, so a live prose
                # failure logged `0.0s` and an empty string. The malformed JSON of
                # 2026-09-04 could only be read by reproducing it.
                # An intimate beat has no `maxLength`, so the budget can end it inside
                # the string: the narration is salvaged and trimmed to a whole sentence
                # below, rather than the beat lost to "Unterminated string".
                salvaged = (intimate_mod.narration_from_cut_reply(reply.text)
                            if reply is not None and self._intimate_beat() else "")
                attempts.append(Attempt(
                    "prose", getattr(reply, "seconds", 0.0), model,
                    getattr(reply, "text", "") or "",
                    note=str(exc)[:120] + (" — budget death, narration salvaged"
                                           if salvaged else "")))
                if not salvaged:
                    continue
                text = self._lift(salvaged)
                self.last_suggestions = []
                self.last_prose_model = model
                break
            declined = narration_mod.reads_as_a_refusal(text)
            # A deflection is a refusal that reads as prose: rather than saying
            # no, the model writes a different scene and re-introduces somebody
            # already standing here as a stranger. It used to get a refusal's
            # answer — hand to the next model, blind — and measured 2026-09-18 that
            # threw away both models' good prose four turns in sixty (four in
            # fourteen in the player's own save), every one a false positive, and
            # shipped the engine's raw lines instead. The check is narrower now
            # (see `reintroduces_the_present`), and what it catches gets the shape
            # every fix here has held: ONE retry on the same model naming who is
            # already present, then the next model, then a deterministic backstop.
            lost = narration_mod.reintroduces_the_present(text, present, thread=thread)
            note = ("declined — handing to the next model" if declined
                    else f"lost the scene, re-introduced {', '.join(lost)}"
                    if lost else "")
            attempts.append(Attempt("prose", reply.seconds, reply.model,
                                    reply.text, note=note))
            if text and not declined and not lost:
                self.last_prose_model = reply.model or model
                break
            if lost and not declined:
                best_lost = (text, lost)
                who = ", ".join(lost)
                correction = (
                    f"{who} {'is' if len(lost) == 1 else 'are'} already here, standing "
                    f"in this scene from the beat before, and you have written "
                    f"them in as if newly arrived — "
                    f"'a {lost[0].split()[-1]}'. Write the same beat again with "
                    f"{who} as the person already present: no arrival, no indefinite "
                    f"article, the same events otherwise.")
                try:
                    again = client.chat(
                        messages + [{"role": "assistant", "content": reply.text},
                                    {"role": "user", "content": correction}],
                        model, host, as_json=True, think=False, temperature=0.7,
                        num_predict=budget, provider=provider, api_key=key,
                        schema=schema, timeout=FALLBACK_TIMEOUT)
                    data2 = again.json()
                    text2 = self._lift(str(data2.get("narration", "")).strip())
                    lost2 = narration_mod.reintroduces_the_present(text2, present,
                                                                    thread=thread)
                    attempts.append(Attempt(
                        "prose", again.seconds, again.model, again.text,
                        note="retry, present named"
                             + (f" — still re-introduced {', '.join(lost2)}"
                                if lost2 else "")))
                    if text2 and not lost2 and not narration_mod.reads_as_a_refusal(text2):
                        text = text2
                        self.last_suggestions = _suggestions(data2)
                        self.last_prose_model = again.model or model
                        break
                    if text2 and lost2:
                        best_lost = (text2, lost2)
                except Exception as exc:
                    if isinstance(exc, client.ModelStalled):
                        raise
                    attempts.append(Attempt("prose", 0.0, model,
                                            note=f"retry failed: {str(exc)[:100]}"))
            if declined or lost:
                text = ""
        early: list[str] = list(fallback)
        if not text and best_lost is not None:
            # The backstop: the beat every model wrote and the check rejected, with the
            # one thing the check can name — the indefinite article — made definite.
            # Better than the holding line, and far better than "You eats."
            text, lost = best_lost
            text, made = narration_mod.definite_present(text, lost)
            early.append(f"lost the scene on every model: kept the beat and made "
                         f"{', '.join(made or lost)} the one already here")
        if not text:
            return "", early + ["prose failed on every model"], attempts, messages, schema
        return text, early, attempts, messages, schema

    def _deaths_from(self, outcomes: list) -> list[dict]:
        """Who the engine killed this turn, and by how far — press_the_death's feed.

        Margin is hit points past the death line (-Con), because "just enough" and
        "triple his life in one blow" deserve different sentences on the page.
        """
        from rules import states as _states

        deaths = []
        seen = set()
        for o in outcomes or []:
            for e in getattr(o, "effects", None) or []:
                if not (isinstance(e, dict) and e.get("kind") == "condition"
                        and e.get("condition") == "dead"):
                    continue
                a = self.engine.scene.actors.get(e.get("ref"))
                if a is None or getattr(a, "is_pc", False) or a.ref in seen:
                    continue
                seen.add(a.ref)
                pron = str(getattr(a, "pronouns", "") or "").lower()
                subj, _, obj = pron.partition("/")
                poss = {"he": "his", "she": "her", "they": "their"}.get(subj, "their")
                # The blow that did it, for the death line's axes: the heaviest damage
                # this same outcome landed on them, by type. CircleMUD keys its death
                # pool on the attack type and QuickMUD on the share of the victim; both
                # facts are on the outcome already.
                hits = [x for x in (getattr(o, "effects", None) or [])
                        if isinstance(x, dict) and x.get("kind") == "damage"
                        and x.get("ref") == e.get("ref")]
                worst = max(hits, key=lambda x: int(x.get("amount", 0) or 0),
                            default=None)
                deaths.append({
                    "name": a.name,
                    "margin": max(0, -int(a.hp) - int(a.ability_score("con"))),
                    "hp_max": int(a.hp_max),
                    "family": str(worst.get("type") or "") if worst else "",
                    # The weapon's weight, the death pool's third axis: a pebble
                    # does not take a head off.
                    "heft": str(worst.get("heft") or "") if worst else "",
                    "subj": subj or "they", "obj": obj or "them", "poss": poss,
                    # A beast's body, by its type (`states.is_beast`): its own death
                    # lines, with no hands to clutch the wound (`narration._BEAST_DEATHS`).
                    "body": "beast" if _states.is_beast(a) else "",
                })
        return deaths

    def _cast_from(self, outcomes) -> list[str]:
        """The spells the engine actually cast this turn, by name.

        Read off the outcomes rather than the intents: an intent that was refused at
        resolution did not cast anything, and it is what HAPPENED that the prose may
        assert (item 25).
        """
        out = []
        for o in outcomes or []:
            if str(getattr(o, "op", "")) != "cast":
                continue
            # The cast tell opens "Ted casts Cure Light Wounds (caster level 1; …)".
            m = _CAST_TELL.search(str(getattr(o, "tell", "") or ""))
            if m:
                out.append(" ".join(m.group(1).split()))
        return out

    def _cast_aims(self, player_input: str) -> tuple[str, ...]:
        """The legal aims for the player's cast this turn (`areas.legal_aims`), for the
        schema's `aim` enum; () when there is no caster to aim for, and the schema then
        falls back to the people, the caster and the directions.

        The spell is the one the reading's cast names, else the sentence's own — so a
        burst is not offered a direction and a cone is offered all of them."""
        from rules import areas

        from . import interpret

        scene = self.engine.scene
        pc = scene.pc() if hasattr(scene, "pc") else None
        if pc is None:
            return ()
        spell = None
        reading = self.reading if isinstance(self.reading, dict) \
            and "error" not in self.reading else None
        for a in (reading or {}).get("actions") or []:
            if isinstance(a, dict) and a.get("act") == "cast":
                for slot in ("object", "target", "place"):
                    spell = interpret.spell_named(scene, a.get(slot))
                    if spell is not None:
                        break
            if spell is not None:
                break
        if spell is None:
            spell = interpret.spell_named(scene, player_input)
        try:
            return tuple(areas.legal_aims(scene, pc.ref, spell))
        except Exception:  # noqa: BLE001 — a schema hint must never take the turn down
            return ()

    def _speakers(self) -> tuple[str, ...]:
        """The refs a `say` in the player's plan may have as its actor: the player, and
        out of a fight a companion (`judgement.no_npc_lines` holds the same line)."""
        from . import companions as companions_mod

        scene = self.engine.scene
        pc = scene.pc()
        if pc is None:
            return ()
        along = () if scene.in_encounter else tuple(
            r for r, a in scene.actors.items() if companions_mod.is_companion(a))
        return (pc.ref, *along)

    @staticmethod
    def _merge_declared(raw, declared, actor: str = "") -> list:
        """The `declared` ops of the reply, added to its intents where missing.

        A declared op the intents already carry is left to the intents' own version: the
        model wrote it twice and the full intent is the richer. A travel is put first,
        because everything else in the turn happens where the party ends up (Inform's
        and TADS's one-command-at-a-time: the meaning of what follows depends on where
        the player is by then)."""
        raw = list(raw) if isinstance(raw, list) else []
        if not isinstance(declared, dict):
            return raw
        have = {str(r.get("op", "")).lower() for r in raw if isinstance(r, dict)}
        for op, body in declared.items():
            if not isinstance(body, dict):
                continue
            params = dict(body.get("params") or {})
            skill = str(params.get("skill") or "").lower() if op == "check" else ""
            if op in have and not (skill and not any(
                    isinstance(r, dict) and str(r.get("op", "")).lower() == "check"
                    and str((r.get("params") or {}).get("skill") or "").lower() == skill
                    for r in raw)):
                if op == "check":
                    # The declared body's use and its feet are the sampler's required
                    # answers (gm/prompts.py `_declared_op`); the plan's own check of the
                    # same skill keeps its band and takes them. Measured live 2026-11-22:
                    # the plan's "jump across the ten-foot gap" check stood in for the
                    # declared one and the jump was rolled at "average", gap unread.
                    own = next((r for r in raw if isinstance(r, dict)
                                and str(r.get("op", "")).lower() == "check"
                                and (not skill or str((r.get("params") or {}).get("skill")
                                                      or "").lower() == skill)), None)
                    if own is not None and params.get("use") not in (None, "", "none"):
                        mine = dict(own.get("params") or {})
                        for key in ("use", "distance_ft", "height_ft", "wind"):
                            if key in params and mine.get(key) in (None, ""):
                                mine[key] = params[key]
                        own["params"] = mine
                # A plan's check of another skill is not the declared one (playtest
                # 2026-11-16 #37: the plan's own Stealth stood in for a declared Climb).
                if op == "travel" and params.get("place"):
                    # Except where the plan's own walk names nowhere: the declared body's
                    # place is the schema's enum of real places. Live replay of #37
                    # (snapshot 228): "climb out of the sewers and walk to the great
                    # square" planned a bare travel, refused "Nobody moves: where to?".
                    bare = next((r for r in raw if isinstance(r, dict)
                                 and str(r.get("op", "")).lower() == "travel"
                                 and not (r.get("params") or {}).get("place")
                                 and not (r.get("params") or {}).get("biome")), None)
                    if bare is not None:
                        bare["params"] = dict(bare.get("params") or {},
                                              place=params["place"])
                continue
            if op == "say":
                # The words of a declared say are the MODEL's, written into the schema's
                # required key; the player's words are what commit the turn to it.
                # Measured 2026-09-28 (item 6): the watchman's line "She doesn't like
                # the desperate ones…" was minted here as Bobby's say. The say keeps
                # who it is to; its words come from the player's line
                # (`judgement.own_words_only`, last in the chain), or it is dropped.
                params.pop("words", None)
            entry = {"op": op, "params": params,
                     "because": "the player's words commit the turn to it"}
            # The player's own act is the player's: the schema's `declared` bodies carry
            # no actor, and a merged `check` without one was refused "check: unknown
            # actor None" on every attempt (live, 2026-09-29, five of five on gemma).
            if actor and op in _PLAYERS_OWN:
                entry["actor"] = actor
            if body.get("target"):
                entry["target"] = body["target"]
            if op in ("travel", "journey"):
                raw.insert(0, entry)
            elif op == "introduce":
                # Before anything that addresses the person it brings in (new1…), and
                # after the walk. Measured live 2026-09-27: appended last, the model's
                # own `say` to new1 came before the introduce that makes new1, every
                # attempt was refused, and the turn fell back to narrate_only.
                at = next((k for k, r in enumerate(raw) if isinstance(r, dict) and str(
                    r.get("op", "")).lower() not in ("travel", "journey")), len(raw))
                raw.insert(at, entry)
            else:
                raw.append(entry)
        return raw

    def _doors_from(self, outcomes: list) -> list[dict]:
        """The doors this turn forced or picked, and whether each gave — for the review's
        held-door check (`narration.opens_a_held_door`), a repair that runs after the
        prose. Measured live 2026-09-27: the engine rolled "The door ... holds." and the
        prose wrote it flying inward."""
        return [e for o in outcomes if getattr(o, "op", "") == "break_in"
                for e in (getattr(o, "effects", None) or []) if e.get("kind") == "break_in"]

    @staticmethod
    def _changes_from(outcomes: list) -> list[dict]:
        """This turn's effect records, flat — what left a hand, what landed on a body.
        Read off the outcome RECORD, never the tells' text, the way
        `claims_the_engine_backs` is (tests/test_three_laws.py holds it there)."""
        out: list[dict] = []
        for o in outcomes or []:
            effects = o.get("effects") if isinstance(o, dict) else getattr(o, "effects", None)
            out.extend(e for e in (effects or []) if isinstance(e, dict))
        return out

    def _blows_from(self, outcomes: list) -> list[dict]:
        """Who struck this turn, from the attack outcomes that rolled — the reviewer's
        feed for `wrong-hands`. `{"attacker", "pc", "tell"}` per blow; the tell is the
        plain, second-person line the backstop stands in the prose's place — with its
        numbers off (`narration.page_line`), since the backstop writes it into prose."""
        pc = self.engine.scene.pc()
        out = []
        for o in outcomes or []:
            if getattr(o, "op", "") != "attack":
                continue
            # Read off the tell, never the effects: the narrator's side of the house
            # is fed tells and nothing else about mechanics (law three), and the
            # deferred first swing announces itself in the tell's own words.
            joined = str(getattr(o, "tell", "") or "").startswith("Battle is joined")
            if not getattr(o, "rolls", None) and not joined:
                continue
            if joined:
                # The fight declared and the swing deferred: no blow to be in anybody's
                # hands yet, which `premature_blows` reads.
                line = narration_mod.page_line(str(getattr(o, "tell", "") or ""))
                if pc is not None:
                    line, _ = narration_mod.pc_to_second_person(line, pc.name)
                out.append({"attacker": "", "pc": True, "joined": True, "tell": line})
                continue
            actor = self.engine.scene.actors.get(getattr(o, "actor", "") or "")
            # The outcome does not carry its actor; the tell opens with their name.
            tell = str(getattr(o, "tell", "") or "")
            attacker = actor.name if actor is not None else tell.split("'")[0].split(" hits ")[0].split(" misses ")[0].strip()
            is_pc = bool(pc is not None and (attacker == pc.name
                                             or tell.startswith(pc.name)))
            line = narration_mod.page_line(tell)
            if pc is not None:
                line, _ = narration_mod.pc_to_second_person(line, pc.name)
            out.append({"attacker": attacker or "somebody", "pc": is_pc, "tell": line})
        return out

    def _narrate_turn_planned(self, windup: str, outcomes: list, acting: str, manner: str,
                              last_beat: str, *, brief: str = "", player_input: str = ""):
        """Somebody else's turn in a fight, written by the planned narrator
        (`planned.write(acting=…)`: one slot a blow, the page checks, the tells check and
        its remake) — `(text, seconds, model, raw, notes)`, or None when a slot failed, and
        the consequence call writes the turn as it always did. A wedged Ollama is raised,
        as on the player's beat.

        The 2026-11-04 diagnosis: 11% of the baseline's errors were this turn's free prose,
        the one narrated beat with no tells check. THE SCENE is the brief the player's beat
        was written from this request (`last_brief`), when there was one: the slots are
        told what exists, and the same bytes open every slot call."""
        import logging

        from . import beat_verify, planned

        said_before = len(self.last_said)
        self.last_turn_written = None
        faith = None
        if beat_verify.ENABLED and self.prose_model and planned.tells_check_on():
            pc = self.engine.scene.pc() if hasattr(self.engine.scene, "pc") else None
            who_pc = getattr(pc, "name", "") or ""
            route = {"model": self.prose_model, "host": self.prose_host,
                     "provider": self.prose_provider, "api_key": self.prose_key}

            def faith(text: str, tells):
                return beat_verify.against_tells(text, tells, who=who_pc, **route)

            faith.second = lambda sentence, tell: beat_verify.second_on_tell(
                sentence, tell, who_pc, **route)
            if not acting:
                # A door's own act told for the player (the hex move): each act slot read
                # for whether it says what came of it, as the typed turn's are.
                faith.came = lambda passage, result: beat_verify.outcome_told(
                    passage, result, who_pc, **route)
        try:
            beat = planned.write(
                self.engine, brief=brief or getattr(self, "last_brief", "") or "",
                outcomes=outcomes, player_input=player_input,
                who=(self.prose_model, self.prose_host, self.prose_provider, self.prose_key),
                last_beat=str(last_beat or "")[-900:],
                scene_now=prompts.scene_now(self.engine.scene),
                lift=self._lift, faith=faith, acting=acting, manner=manner,
                before=windup)
        except client.ModelStalled:
            raise
        except Exception as exc:  # noqa: BLE001 — any failure hands the turn to the free call
            del self.last_said[said_before:]
            logging.getLogger("pathfindergm").warning(
                "planned narration of %s's turn failed (%s: %s): the consequence call wrote "
                "it", acting, type(exc).__name__, str(exc)[:140])
            return None
        kept = self.last_said[said_before:]
        del self.last_said[said_before:]
        self.last_said.extend(r for r in kept if str(r.get("line") or "") in beat.text)
        # What wrote this turn, for the machine-corrections training log (the owner,
        # 2026-11-02: narration corrections are logged for training). Until 2026-11-04 only
        # the player's beat set `last_tells_remade`, so a tells-check remake on an enemy's
        # turn — 2 of 16 enemy turns on the plan lane's bench, one of them a "graze" from no
        # word of ours — reached no log. Kept apart from the player's beat's own record
        # (`last_prose_messages`, `last_prose_slots`), which "That's wrong" still reads;
        # `play.views._log_turn_remakes` writes it once the turn is on the page.
        self.last_turn_written = {
            "remade": list(beat.remade), "messages": list(beat.messages or []),
            "slots": [{k: s[k] for k in ("key", "messages", "reply", "wrote", "max",
                                         "dropped") if k in s} for s in beat.slots],
            "model": beat.model, "brief": getattr(self, "last_brief", "") or ""}
        self.last_act_slots = _act_slots(beat.slots)
        if beat.faith:
            self.mention_rows.append({"kind": "tells-faith", "door": "npc-turn",
                                      "reads": list(beat.faith),
                                      "remade": [{k: r[k] for k in ("slot", "passed")}
                                                 for r in beat.remade]})
        seconds = sum(float(c.get("seconds") or 0) for c in beat.calls)
        raw = "\n".join(str(c.get("raw") or "") for c in beat.calls)
        return beat.text, seconds, beat.model, raw, list(beat.notes)

    @surfaces_a_stall
    def narrate_outcome(self, narration: str, outcomes: list, player_input: str,
                        rewrite: bool = True, acting: str = "",
                        manner: str = "", last_beat: str = "",
                        brief: str = "") -> tuple[str, Attempt]:
        """Say the facts the engine handed back.

        Fed only `player_visible()` outcomes, so a hidden roll's number is not in the
        context and cannot be leaked. `acting` is the creature whose turn this was, on
        an NPC's turn: the call is framed as its turn and the prose checked for being
        told the wrong way round (`narration.wrong_actor`). `manner`: on a companion's
        turn, how they do it as a fact (`companions.manner_line`). `last_beat`: the page's
        last beat before this turn, for the planned narrator's slots.

        With the planned narrator on, somebody's turn in a fight is written the planned
        way (`_narrate_turn_planned`) and groomed below exactly as the consequence call's
        passage is; a planned failure falls back to that call.
        """
        tells = [o.tell for o in outcomes if o.tell]
        because = [o.because for o in outcomes if o.because]
        if not tells:
            return "", Attempt("consequence", 0.0, self.prose_model,
                              note="nothing to narrate")

        from rules import houserules

        # A door's own act with THE SCENE given (`brief`): the region map's hex move, told
        # the planned way as a typed turn is — its slots, THE WAY (`planned.way_slot`), the
        # tells check — rather than by the two-sentence consequence call, which saw no
        # land at all (2026-11-21, docs/research/2026-11-21-travel-prose.md).
        door_beat = bool(brief) and not acting
        if houserules.narration() == "planned" and (
                door_beat or (acting and self.engine.scene.in_encounter)):
            done = self._narrate_turn_planned(
                narration, outcomes, acting, manner, last_beat, brief=brief,
                player_input=player_input if door_beat else "")
            if done is not None:
                text, seconds, model, raw, notes = done
                return self._groom_outcome(text, outcomes, player_input, tells,
                                           rewrite=rewrite, acting=acting,
                                           attempt=("plan-slot", seconds, model, raw),
                                           early=notes, planned=True)

        pc = self.engine.scene.pc()
        # With the planned narrator on, a creature's blow gets the same engine facts the
        # player's does (`planned.blow_facts`): what struck, how hard against the one
        # struck, how they are left, or how it missed. The planned path's own slots never
        # write an enemy's turn, so its fights read half-rich without this. Free keeps its
        # call as it was: the owner asked for the planned fights.
        blows: list[str] = []
        opening = ""
        from rules import houserules

        if houserules.narration() == "planned" and self.engine.scene.in_encounter:
            from . import planned

            said = getattr(self.engine.scene, "said", None)
            blows = planned.blow_facts(outcomes, self.engine, said)
            opening = planned.blow_opening(said) if blows else ""
        # Whom the blows were aimed at, and whether any was aimed at the player — on a
        # creature's turn, on both narrators. The call was written for foes: its one
        # demonstration swung at "you", and on the 0.2.22 road fight 4 of 5 of the
        # caravan's allied misses at the toll-keeper reached the page aimed at the player
        # (docs/ally-swings.md). Read off the engine's blows, never the tell's words.
        aimed, at_you = "", None
        if acting:
            from . import planned

            pairs = planned.blows_aimed(outcomes)
            if pairs:
                aimed = planned.aimed_line(self.engine, outcomes)
                at_you = bool(pc is not None and any(t == pc.ref for _a, t in pairs))
            # And the player hidden from this creature (rules/awareness.py), said plainly
            # as a fact of its turn: 3 of 3 live wind-ups at an invisible player were
            # "aimed at your head" (2026-10-30). The read-back's `unseen` question is the
            # check behind it.
            unseen = planned.unseen_line(self.engine, acting)
            if unseen:
                aimed = f"{aimed} {unseen}".strip()
                at_you = False if at_you is None else at_you
        reply = client.chat(
            prompts.call_two_messages(narration, tells, because, player_input,
                                      acting=acting, pc_name=pc.name if pc else "",
                                      manner=manner, blows=blows, blow_start=opening,
                                      aimed=aimed, at_you=at_you),
            # 700 rather than 250, and it is free. `num_predict` is a ceiling, not a
            # target: llama3.1 writes its two sentences and stops either way. A reasoning
            # model does not — measured on R4C3R/qwen3-8b-heretic, every consequence call
            # spent the whole 250-token budget on its `<think>` block and returned an
            # empty string once the thinking was stripped. Ollama's `think: false` is
            # accepted by the API and ignored by this tune, so headroom is the fix.
            self.prose_model, self.prose_host, think=False, temperature=0.7, num_predict=700,
            provider=self.prose_provider, api_key=self.prose_key,
        )
        # Mechanical, before anything else sees it: the 4B qwen echoed the whole call-2
        # prompt back as prose — scaffold headers, bullet lists, the worked example's
        # answer word for word, looped four times — and 2,897 characters of it went
        # straight into the transcript, because nothing stood between this return and
        # `c.transcript.append`. An empty answer is safe: the caller renders the tells.
        example = prompts.consequence_example(acting, at_you)
        cleaned = narration_mod.clean_consequence(
            self._lift(reply.text.strip()), example["assistant"],
            # So a turn genuinely about the example's scenery keeps its sentences: the
            # marker cut only fires on words absent from the turn itself. The scene's
            # cast counts as the turn — an actor genuinely called "old man" is not the
            # example's old man bleeding through.
            context=f"{player_input} {narration} "
                    + " ".join(a.name for a in self.engine.scene.actors.values()))
        return self._groom_outcome(cleaned, outcomes, player_input, tells, rewrite=rewrite,
                                   acting=acting,
                                   attempt=("consequence", reply.seconds, reply.model,
                                            reply.text))

    def _groom_outcome(self, cleaned: str, outcomes: list, player_input: str, tells: list,
                       *, rewrite: bool, acting: str, attempt: tuple, early=(),
                       planned: bool = False) -> tuple[str, Attempt]:
        """The passage of an outcome — the consequence call's, or a planned turn's — through
        the one tail every such passage gets. `attempt` is (kind, seconds, model, raw);
        `early` the planned writer's own notes. A planned turn keeps every repair but the
        whole-passage rewrite (`whole_rewrite=False`), as the player's planned beat does."""
        kind, seconds, model, raw = attempt
        # The full grooming pipeline, which this call went months without — two live
        # consequence beats introduced the player's own character as a stranger and then
        # narrated her fight in the third person, because call 2 got `clean_consequence`,
        # `name_refs` and the hand-back fix and nothing else. Roughly half of what the
        # player reads comes through here.
        #
        # The claim repair, shown what the dice decided. The comment here used to read
        # "`claims=False`: the engine has already resolved the turn, so 'the blow lands'
        # is reporting, not invention" — true, and the reason a blind detector could not
        # run on this door: measured, scrubbing these beats without the outcomes cuts 25
        # of 43 of them below forty characters. The answer was to tell the detector, not
        # to turn it off. `hand_back=False`: two or three sentences about what the dice
        # did hand nothing back. `min_chars` stays 0 for the same reason.
        deaths = self._deaths_from(outcomes)
        # The doors this turn forced or picked, for the review's held-door check.
        self.doors = self._doors_from(outcomes)
        text, repairs, _more = self._groom(
            cleaned, earlier=None, min_chars=0, max_chars=0,
            player_input=player_input, brief="", hand_back=False, claims=True,
            backed=claims_the_engine_backs(outcomes), deaths=deaths,
            blows=self._blows_from(outcomes), cast=self._cast_from(outcomes),
            rewrite=rewrite, facts=tells, acting=acting,
            changes=self._changes_from(outcomes),
            # `acting` arrives as a name here; the context carries the ref, when exactly
            # one person here answers to it.
            ctx=self._beat_context("outcome", player_input=player_input, brief="",
                                   outcomes=outcomes, tells=tells,
                                   acting=self._ref_named(acting), planned=planned),
            whole_rewrite=not planned)
        repairs = list(early) + repairs
        before = text
        text, pressed = narration_mod.press_the_death(text, deaths,
                                                      said=self.engine.scene.said)
        self.last_added = narration_mod.added_sentences(before, text)
        if pressed:
            repairs.append(f"a kill left off the page: wrote the death of "
                           f"{', '.join(pressed)}")
        # The light held once more over the beat as it ships. Live, 2026-10-06: the truth
        # pass rewrote the thug's miss into the gloom, and the wrong-actor rewrite that
        # runs after it inside the groom (`_repair_wrong_actor`, whole passage) wrote the
        # beat again without it — "passes harmlessly through the space where you would
        # have been". Mechanical and free: the check's own backstop, no model call.
        from dataclasses import replace as _replace

        from .checks import light_shown

        final = _replace(self._beat_context("outcome", player_input=player_input,
                                            brief="", outcomes=outcomes, tells=tells),
                         text=text)
        if text and light_shown.find(final):
            before_light = text
            text, lit = light_shown.backstop(final, text, [])
            repairs += lit
            self.last_added += narration_mod.added_sentences(before_light, text)
        # The light's authored lines (gm/checks/light_shown.py), put on inside the groom
        # on somebody else's turn too: ours, so never shown back as the model's (D4).
        self.last_added += [s for s in light_shown.authored_in(text)
                            if s not in self.last_added]
        return text, Attempt(kind, seconds, model, raw, note="; ".join(repairs))


def _suggestions(data: dict, limit: int = 3) -> list[str]:
    """The two or three things the GM offers the player.

    Tolerant, because this is the one field nothing depends on: a model that returns a
    string instead of a list, or eight instead of three, or nothing at all, should cost
    the turn nothing. Anything unusable becomes an empty list and the page simply does not
    draw the row.
    """
    raw = data.get("suggestions")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        text = " ".join(str(item).split()).strip(" -•*")
        # Long enough to be an action, short enough to sit on a button.
        if 3 <= len(text) <= 120 and text not in out:
            out.append(text)
    return out[:limit]


_TRUTH_REPAIR = """You correct one sentence of a story so it agrees with what actually
happened. You are told what is wrong with it and what is true. Rewrite that sentence only:
keep its voice, its detail and its length, change what is wrong and nothing else. The
player is "you". Do not say how any roll turned out. When you are also told what the rules
engine did this turn, your sentence must not say anything against it.

Reply with a JSON object: {"sentence": "..."}."""


def _truth_repair_messages(sentence: str, fact: str, done=()) -> list[dict]:
    """One flagged sentence and the fact it broke, for `_repair_sentences`. Not
    `prompts.repair_messages`: that briefing is about a roll's outcome, and these facts
    are where the player stands, who was hurt and how somebody looks.

    `done` is the beat's own tells (`beat_verify.tell_premises`), put in front of the fact:
    a repair is told one fact, and the rest of what happened is what it must keep. Measured
    on the bench of 2026-11-02, every repair that wrote a slip was told only its own fact:
    "the player did not move" turned "you are released from the guardhouse" into "you are
    held in the guardhouse" beside the tell "is let go, the matter closed"; "has been here
    all along" made the keepers the tell had "come to the market" already there."""
    told = "".join(f"- {t}\n" for t in done or ())
    lead = (f"What the rules engine did this turn (all of it is true):\n{told}\n"
            if told else "")
    return [{"role": "system", "content": _TRUTH_REPAIR},
            {"role": "user",
             "content": f"{lead}What is true: {fact}\n\nThe sentence:\n{sentence}"}]


def _owned_by(raw, ref: str, scene) -> list:
    """A creature's turn's intents, each the creature's own: an intent that names no actor
    takes the creature as its actor; one that names the player is refused, with the fix
    named. Its `use_ability` too, whose `params.actor` the engine reads before the intent's.

    Measured on the 2026-11-04 follow-ups bench (punch2, run 7): a creature's `use_ability`
    came back with `actor: null`, the engine resolved it as the PLAYER's ("<the player> has
    no ability called Booming Voice"), and the turn's narrator then had a true tell about
    "you" on somebody else's turn. `turn_schema` leaves `actor` optional, so nothing before
    the engine said whose act it was."""
    if not isinstance(raw, list):
        return raw
    pc = scene.pc() if hasattr(scene, "pc") else None
    out = []
    for i, it in enumerate(raw):
        if not isinstance(it, dict):
            out.append(it)
            continue
        it = dict(it)
        named = str(it.get("actor") or "").strip()
        params = it.get("params") if isinstance(it.get("params"), dict) else None
        by = str((params or {}).get("actor") or "").strip()
        if pc is not None and pc.ref in (named, by) and pc.ref != ref:
            raise IntentError(
                f"intent {i + 1} ({it.get('op')}) names the player ({pc.ref}) as its actor, "
                f"on {ref}'s turn: every intent of this turn is {ref}'s own. Write "
                f'"actor": "{ref}".', "legality", i)
        if not named:
            it["actor"] = ref
        if params is not None and "actor" in params and not by:
            it["params"] = {**params, "actor": ref}
        out.append(it)
    return out


def _with_correction(base: list[dict], bad_reply: str, problem: str) -> list[dict]:
    """Feed the rejection back so the retry is a repair rather than a fresh guess.

    Built from `base` every time rather than from the previous attempt's messages, so a
    fifth try is not reading four earlier rejected attempts. Accumulating them anchored
    the model to its first structural choice: asked to attack a guildhand it emitted a
    `check`, and then spent four more attempts fixing the params of a `check` rather
    than reaching for `attack`.

    The wording matters for the same reason. "Send the same turn again, corrected" told
    it to keep the shape at the exact moment the rejection was telling it to change —
    the shape of a prompt becoming the shape of the output, in the retry path.
    """
    return base + [
        {"role": "assistant", "content": bad_reply},
        {"role": "user", "content":
            f"The rules engine rejected that: {problem}\n\n"
            f"Send the whole turn again, fixed. If the rejection names a different op or "
            f"a different value, use that one — do not keep the shape that was "
            f"rejected."},
    ]


def _repair_tells(ctx) -> list[str]:
    """The beat's tells as a repair is shown them (`_truth_repair_messages`): made fit for
    prose by `beat_verify.tell_premises` (no roll arithmetic, no damage amount, no XP), at
    most twelve, each cut at 400 characters — a repair call's prompt is small on purpose.
    Read off `ctx.outcomes`, refused ones included: a refusal is what happened too."""
    from . import beat_verify

    tells = [getattr(o, "tell", "") if not isinstance(o, dict) else o.get("tell", "")
             for o in (getattr(ctx, "outcomes", None) or ())]
    return [t[:400] for t in beat_verify.tell_premises([t for t in tells if t])][:12]


def _act_slots(slots) -> tuple:
    """A planned beat's act slots as they stood once its tells check was done: each
    {"key", "wrote", "tells"}, for `BeatContext.slots`."""
    return tuple({"key": s.get("key"), "wrote": s.get("wrote") or "",
                  "tells": list(s.get("tells") or [])}
                 for s in slots or () if isinstance(s, dict) and s.get("tells")
                 and not s.get("dropped") and str(s.get("wrote") or "").strip())


def said_by_its_slot(unshown: list[dict], outcomes, slots, pc
                     ) -> tuple[list[dict], list[str]]:
    """(the deeds still owed, the spans set aside): on a planned beat, a speech deed of the
    player's (`interpret._SPEECH_ACTS`) is not written again by the deeds backstop
    (`_show_declared`) when one of the beat's act slots carries the player's own `say` —
    that slot was asked to show the player saying it, once, was read against its tell
    (`planned._tells_kept`) and is kept through every repair (`keep_act_slots`).

    Round 2's replay (2026-11-05), the ask-road line, runs 4 and 7: the say slot wrote "You
    turn to the horse dealer and ask what the road to Caelholt is like", the deed reader
    judged the ask unshown, and `_show_declared` put it on the page a second time; the
    road-claimed cut had been deleting that copy by chance. Read off the outcome record (an
    op `say`, its `said` effect the player's) and the slot's own tells, never the page."""
    from . import interpret

    me = str(getattr(pc, "ref", "") or "")
    says = {str(getattr(o, "tell", "") or "") for o in outcomes or ()
            if getattr(o, "op", "") == "say" and getattr(o, "tell", "")
            and any(isinstance(e, dict) and e.get("kind") == "said"
                    and str(e.get("who") or "") in ("", me)
                    for e in (getattr(o, "effects", None) or []))}
    told = says and any(isinstance(s, dict) and str(s.get("wrote") or "").strip()
                        and says & {str(t) for t in s.get("tells") or ()}
                        for s in slots or ())
    if not told:
        return unshown, []
    kept = [d for d in unshown if d.get("act") not in interpret._SPEECH_ACTS]
    return kept, [str(d.get("span") or d.get("act")) for d in unshown if d not in kept]


def keep_act_slots(before: str, after: str, slots, *, rewrites=None
                   ) -> tuple[str, list[str]]:
    """No repair leaves a planned act slot's tells untold: a slot that had a sentence on
    the page before the narrator checks' repairs and has none after gets the engine's own
    line for its tells where its sentences stood (`planned.engine_line`, the tells check's
    own fallback), and the groom's un-naming and second-person steps run over it as over
    everything else. Round 2, 2026-11-05: on the rerun `_repair_sentences` cut the only
    sentence of an act slot on 4 scored omissions — the arrest that came for the player
    (theft, run 1) and the finished belt (craft, runs 1 and 5) — though each slot had
    already been read against its own tells (`planned._tells_kept`). Which slot wrote a
    sentence is `planned.slot_of`, the matching the tells check and "That's wrong" use."""
    from . import planned

    # And the reply slot, whose words are the answer the player asked for: jack T208 and
    # T211 (owner's save 2026-11-17), the innkeeper's reply was written and cut whole by
    # two checks, and the player had to type "I wait for his reply". It has no tells; what
    # it wrote goes back.
    acts = [s for s in slots or () if isinstance(s, dict)
            and (s.get("tells") or s.get("key") == "reply")
            and str(s.get("wrote") or "").strip()]
    if not acts or not after:
        return after, []
    was = {planned.slot_of(x, acts) for x in narration_mod._sentences(before)}
    notes: list[str] = []
    # A sentence a repair rewrote in place is still its slot's: judged by what it replaced.
    # Playtest 2026-11-16 #38: the body repair turned "You emerge into the gardens, leaving
    # the mite behind" into "You limp into the gardens, your body aching with every step as
    # you leave the mite behind", the rewrite shared too few words with the slot, the slot
    # was taken for cut, and the travel tell went onto the page raw beside it: "The ground
    # changes: streets, yards and rooftops. … It takes half an hour. Left behind: the mite."
    def _was(x: str) -> str:
        return next((old for new, old in (rewrites or {}).items() if x and x in new), x)

    for n, s in enumerate(acts):
        now = [(x, planned.slot_of(_was(x), acts)) for x in narration_mod._sentences(after)]
        if n not in was or any(o == n for _x, o in now):
            continue
        line = str(s["wrote"]).strip() if s.get("key") == "reply" and not s.get("tells")             else planned.engine_line(s["tells"])
        if not line or line in after:
            continue
        later = next((x for x, o in now if o is not None and o > n), None)
        if later is not None:
            at = after.find(later)
            after = f"{after[:at]}{line} {after[at:]}"
        else:
            after = narration_mod.put_before_the_hand_back(after, line)
        notes.append(f'a repair cut all of the "{s.get("key")}" slot: the engine\'s own '
                     f"line put in its place")
    return after, notes


def tells_gate(agent, ctx):
    """`gate(sentence, passage) -> bool`: whether `sentence`, standing in `passage`, cannot
    be true beside one of this beat's own tells (`beat_verify.against_tells`, both reads) —
    or None when the tells check is off (the suite, the house rule, no prose model, no
    tells). Asked by `GMAgent._repair_sentences` only about a rewrite it would otherwise
    keep, and the sentence it replaces: a beat with no repair costs nothing. A function of
    the agent's fields, not a method: the suite's stand-in agents call `_repair_sentences`
    on a namespace."""
    from . import beat_verify, planned

    model = getattr(agent, "prose_model", "")
    if not (beat_verify.ENABLED and model and planned.tells_check_on()):
        return None
    tells = [getattr(o, "tell", "") for o in (getattr(ctx, "outcomes", None) or ())
             if getattr(o, "tell", "")]
    if not tells:
        return None
    scene = agent.engine.scene
    pc = scene.pc() if hasattr(scene, "pc") else None
    route = {"model": model, "host": getattr(agent, "prose_host", ""),
             "provider": getattr(agent, "prose_provider", "ollama"),
             "api_key": getattr(agent, "prose_key", "")}

    def gate(sentence, passage: str, label: str = "repair") -> bool:
        # One sentence, or several (a passage a repair put in: an answer, a deed shown).
        only = [sentence] if isinstance(sentence, str) else list(sentence)
        read = beat_verify.against_tells(passage, tells, who=getattr(pc, "name", ""),
                                         only=only, **route)
        rows = getattr(agent, "mention_rows", None)
        if read.calls and rows is not None:
            rows.append({"kind": "tells-faith", "door": getattr(ctx, "door", ""),
                         "reads": [{"pass": label, **read.as_log()}]})
        return bool(read.clashes)

    return gate
