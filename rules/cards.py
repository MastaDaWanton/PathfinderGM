"""Situation cards: the facts of a situation, on an index card the engine keeps.

The drift the player named, 2026-09-06: a woman, her supplies, a jar to seal — and by
the time the jar is sealed the model has lost her, because nothing wrote her down. A
language model rebuilds the world from the text in front of it every turn, and
whatever is not in that text stops existing (Lost in Stories, Microsoft 2026; the D&D
state-tracking model of Callison-Burch et al. 2022 got the state right 58% of the
time when asked to infer it). Every tradition that beat this did the same thing:
stop asking the model to remember, and hand it a small written record that
something else keeps.

The record here is Fate's situation aspect on an index card, with Inform's scene
lifecycle (begins when, ends when) and Blades in the Dark's clock (how close it is
to changing), delivered the way every lorebook delivers a note — AI Dungeon's Story
Cards, NovelAI's Lorebook, KoboldAI's and SillyTavern's World Info all scan the last
few turns for an entry's keys and slip the matching entries in front of the model,
most relevant first, within a budget, and take them out when the keys stop
appearing. Keyword scanning, not the model; a scan window; always-on for the
situation you are standing in; a budget; no chaining (Kobold's documented limit is a
fine first design).

Three laws, applied:
  one vocabulary — a card's tags are hierarchical (`situation.errand`,
    `situation.strain`, `situation.hook`) and queried by prefix through
    `states.matches`, never by string equality;
  one applicator — a card that puts a state on a person does it as an ActiveEffect
    with source `card:<id>` through `Actor.apply_effect`, and taking the card off the
    table removes it; nothing is added outside the funnel;
  severed tells — facts arrive on a card from the engine's own tells, the opening,
    the world's export or a validated proposal; the model never writes one directly.

Provenance, stage 8's rule: every card says where it came from — `opening`,
`world:<entity id>`, `engine:<op>`, `watcher`, `author:test`.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field

from . import places as places_mod
from . import ships as ships_mod
from . import states
from .activeeffect import ActiveEffect

STAGES = ("open", "moving", "resolved", "dropped")
FACT_CAP = 8
CLOCK_DEFAULT = 4
# How many of the most recent beats the keys are scanned over, and how much card text
# the brief may carry. Small on purpose: the Stanford agents result is that a handful
# of relevant lines beats the whole history.
SCAN_BEATS = 3
BUDGET_CHARS = 1400
# Resolved cards stay on the table this many turns, so a beat can refer back to what
# just ended, then leave the brief.
LINGER_TURNS = 3

# The tag families cards use. Prefix-queried like every other tag in `rules/states.py`.
TAG_ERRAND = "situation.errand"      # why the character came here today
TAG_STRAIN = "situation.strain"      # what is wrong with this place, from the export
TAG_HOOK = "situation.hook"          # the world's own unwritten hooks — the GM's
TAG_WORLD = "situation.world"        # authored by World Bible, shipped with the world
TAG_PLAY = "situation.play"          # arose in play
# What a settlement says of a place nearby (rules/dungeons.py `spread_rumours`): ambient,
# the world's matter and never the player's, pulled in passing until the prose has
# carried it once (`salience`'s "talk").
TAG_RUMOUR = "situation.rumour"
# A quest: a situation the player has taken up as a task, with a giver, objectives to
# tick and something promised at the end. Baldur's Gate 3's journal keeps the same
# two things apart — *objectives* say what to do next, *steps* (our facts) say what just
# happened — and Skyrim's stages taught that objectives finish in any order and not
# every one is reached. Kept as a card so the watcher, the brief and the XP award all
# work on it unchanged; the quest log on the table page reads it by this tag.
TAG_QUEST = "situation.quest"
# A job (rules/jobs.py, 2026-10-27): a quest card of its own kind, `job`, with an employer,
# a closed kind of work, its counterpart (a caravan's real people), a meeting place and
# hour, a route and engine-priced pay. Under the quest family, so every prefix question
# asked of a quest is asked of a job too.
TAG_JOB = "situation.quest.job"
# The kinds of card that are tasks: a quest, and a job.
TASKS = ("quest", "job")

# How the player stands to a quest card (`Card.known`), in the order it can only move:
#   unheard  the engine holds it (a scheme opened it), and nothing has reached the player
#   heard    it reached the player in passing — the giver overheard at it, a go-between's
#            word — a rumour, not an offer
#   offered  it was put to the player: the giver asked them, greeted them with it, or sent
#            word asking them to come by
#   taken    the player took it on (the `quest` op), or it was theirs from the start (a
#            loss to get back, `rules/defeat.py`)
# The prior art (docs/known-matters.md §2): Inform's epistemology keeps *familiar* apart
# from anything the player has done about it; Baldur's Gate 3's journal guidelines start a
# quest on acceptance, a document or the personal, and NOT on "a voice bark" — the
# overheard case; Skyrim pushed overheard rumours into the journal as objectives and its
# players modded it out ("The Choice is Yours"). So a rumour is known and is not in the
# Journal; an offer is in the Journal and is not the player's; only taking it makes it so.
KNOWN = ("unheard", "heard", "offered", "taken")
# What `standing` answers, for the readers (the pull, the brief, the Journal, the slot):
#   own        the player's own matter: a quest taken, the errand they came with
#   offered    a quest put to the player and not taken up
#   heard      a quest the player has heard of in passing
#   unheard    a quest the player has never heard of
#   situation  everything else: a town's strain, a place, a fact of the world — never a
#              task of the player's
OWN, OFFERED, HEARD, UNHEARD, SITUATION = "own", "offered", "heard", "unheard", "situation"
# A trouble's fact that only says how strained things are ("Simmering, not yet at open
# conflict", "Tension in Ashwatch currently sits at a simmer"): the world's own level words,
# read in code as `identity_keys` reads titles; never the player's words.
_MOOD_WORD = re.compile(r"\b(?:tensions?|frictions?|simmer\w*|conflicts?|volatil\w*|unrest|"
                        r"strife|rivalr(?:y|ies))\b", re.I)
# `Card.shown`'s stamp, and how many showings a card remembers.
SHOWN_VERSION = 1
SHOWN_KEPT = 6

_STOP = {"the", "and", "that", "with", "from", "this", "here", "there", "their", "which",
         "have", "been", "were", "your", "into", "over", "under", "than", "them", "they",
         "what", "when", "where", "about", "after", "before", "through", "while", "would",
         "could", "should", "these", "those", "other", "every", "still", "being", "came",
         "come", "will", "just", "only", "some", "more", "much", "very", "then", "also", "does", "done", "make", "made", "take", "took", "gets", "goes", "went",
         "know", "knows", "something", "anything", "nothing", "somebody", "anybody"}


@dataclass
class Card:
    id: str
    title: str
    facts: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    tags: tuple[str, ...] = ()
    people: list[str] = field(default_factory=list)   # actor refs, or names for the world's
    place: str = ""                                    # a place id (`Actor.at`), or ""
    stage: str = "open"
    clock: int = 0
    clock_max: int = CLOCK_DEFAULT
    origin: str = ""
    secret: bool = False        # the GM's to know, never on the prose's brief
    always_on: bool = False     # in front of the model whether or not a key appears
    opened_at: int = 0          # scene clock, minutes
    touched: int = 0            # transcript turn last touched
    resolved_turn: int = 0
    grants: list[dict] = field(default_factory=list)   # [{"to": ref, "tags": [...]}]
    # A quest's own fields; empty on an ordinary situation.
    kind: str = "situation"                             # "situation" | "quest"
    objectives: list[dict] = field(default_factory=list)   # [{"text": str, "done": bool}]
    giver: str = ""                                     # an actor ref, or a name
    reward: str = ""                                    # in the world's words, no number
    # The transcript turn the prose last carried this card (named one of its people or
    # hit two of its keys) — Ruskin's write-back, so a matter's urgency starts again
    # from the beat that mentioned it. Zero until it ever has been.
    mentioned: int = 0
    # How the matter has reached the player so far, `[{"turn", "approach"}]`
    # (rules/hooks.py): the next approach is one not yet used, and one that reaches for
    # the player rests between showings. Written only when there is one (§2.0), so a card
    # from before it existed round-trips byte-identically.
    approaches: list[dict] = field(default_factory=list)
    # What a quest is to get back, when the engine opened it because something was taken
    # (`rules/defeat.py`): who holds it, how much coin, which thing, and how much of each
    # they held before, so `defeat.settle` can tell recovered from merely replaced. The
    # quest's own record of its target, never a model's. Written only when there is one,
    # like `approaches`, so every card from before it round-trips unchanged.
    recover: dict = field(default_factory=dict)
    # How the player stands to a quest (`KNOWN`): "unheard", "heard", "offered", "taken". The
    # owner's report of 2026-10-27 (0.2.21, Planned): tracking a caravan, the beat said
    # "You keep the goal of finding Tanna Ashbourne's lost Coldwood in mind" — a quest a
    # scheme had opened at the market (rules/schemes.py) and nobody had ever put to the
    # player. A scheme's quest card was on the board, in the brief and in the Journal from
    # the moment the scheme opened, and every reader took a quest card to be the player's.
    # Inform's epistemology (Eric Eve; docs/design-d-people.md §2) keeps *familiar* apart
    # from *seen*; Ironsworn keeps a threat apart from a sworn vow. Written only when it
    # is set, like `approaches`, so a card from before it round-trips byte-identically;
    # an unset one is read by `standing`.
    known: str = ""
    # A job's own record (rules/jobs.py): employer, work, meets, route, counterpart, pay,
    # terms and state. Written only when there is one, like `recover`.
    job: dict = field(default_factory=dict)
    # The transcript turn the player's own deed last landed on this card: an outcome of
    # theirs whose tell named one of its people (`touch_from_outcomes`). Zero until it ever
    # has. What `took_part` asks before a story award pays. Written only when set.
    worked: int = 0
    # What the beat has already shown of a world trouble (`note_shown`): the matter
    # sentences as written, newest last, so the next showing is a different incident
    # ("Running the City": scenic encounters are restocked "as they get used up").
    # Derived from model output and kept in the save, so stamped (`SHOWN_VERSION`): a
    # bump forgets them. Written only when there are some.
    shown: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        out = {
            "id": self.id, "title": self.title, "facts": list(self.facts),
            "keys": list(self.keys), "tags": list(self.tags), "people": list(self.people),
            "place": self.place, "stage": self.stage, "clock": self.clock,
            "clock_max": self.clock_max, "origin": self.origin, "secret": self.secret,
            "always_on": self.always_on, "opened_at": self.opened_at,
            "touched": self.touched, "resolved_turn": self.resolved_turn,
            "grants": [dict(g) for g in self.grants],
            "kind": self.kind, "objectives": [dict(o) for o in self.objectives],
            "giver": self.giver, "reward": self.reward,
            "mentioned": self.mentioned,
        }
        if self.approaches:
            out["approaches"] = [dict(a) for a in self.approaches]
        if self.recover:
            out["recover"] = copy.deepcopy(self.recover)
        if self.known:
            out["known"] = self.known
        if self.job:
            out["job"] = copy.deepcopy(self.job)
        if self.worked:
            out["worked"] = self.worked
        if self.shown:
            out["shown"] = list(self.shown)
            out["shown_v"] = SHOWN_VERSION
        return out

    @classmethod
    def from_dict(cls, d: dict) -> "Card":
        return cls(
            id=str(d.get("id", "")), title=str(d.get("title", "")),
            facts=[str(f) for f in d.get("facts") or []],
            keys=[str(k).lower() for k in d.get("keys") or []],
            tags=tuple(str(t) for t in d.get("tags") or ()),
            people=[str(p) for p in d.get("people") or []],
            place=str(d.get("place") or ""),
            stage=str(d.get("stage") or "open"),
            clock=int(d.get("clock", 0) or 0),
            clock_max=int(d.get("clock_max", CLOCK_DEFAULT) or CLOCK_DEFAULT),
            origin=str(d.get("origin") or ""), secret=bool(d.get("secret", False)),
            always_on=bool(d.get("always_on", False)),
            opened_at=int(d.get("opened_at", 0) or 0), touched=int(d.get("touched", 0) or 0),
            resolved_turn=int(d.get("resolved_turn", 0) or 0),
            grants=[dict(g) for g in d.get("grants") or []],
            kind=str(d.get("kind") or "situation"),
            objectives=[{"text": str(o.get("text", "")), "done": bool(o.get("done"))}
                        for o in d.get("objectives") or [] if isinstance(o, dict)],
            giver=str(d.get("giver") or ""), reward=str(d.get("reward") or ""),
            mentioned=int(d.get("mentioned", 0) or 0),
            approaches=[{"turn": int(a.get("turn", 0) or 0),
                         "approach": str(a.get("approach") or "")}
                        for a in d.get("approaches") or [] if isinstance(a, dict)],
            recover=(copy.deepcopy(d["recover"])
                     if isinstance(d.get("recover"), dict) else {}),
            known=(str(d.get("known")) if str(d.get("known") or "") in KNOWN else ""),
            job=(copy.deepcopy(d["job"]) if isinstance(d.get("job"), dict) else {}),
            worked=int(d.get("worked", 0) or 0),
            shown=([str(x) for x in d.get("shown") or []]
                   if d.get("shown_v") == SHOWN_VERSION else []),
        )

    def is_(self, query: str) -> bool:
        """Prefix query over the card's tags — `card.is_("situation.errand")`."""
        return any(states.matches(t, query) for t in self.tags)

    @property
    def live(self) -> bool:
        return self.stage in ("open", "moving")


# The approaches by which a matter reaches the player in a beat (rules/hooks.py), and
# what each makes of it: in passing (a rumour), or put to them (an offer). `waits` puts
# nothing in front of them.
_IN_PASSING = frozenset({"overheard", "go_between"})
_PUT_TO_THEM = frozenset({"asked", "greets", "sends_word"})
_REACHED_BY = _IN_PASSING | _PUT_TO_THEM


def _fresh_scheme(origin: str) -> bool:
    """Whether the scheme an old card came from starts a story (`schemes._starts_fresh`)
    rather than continuing the player's own; unknown schemes read as fresh."""
    try:
        from . import schemes as schemes_mod

        doc = (schemes_mod.all_schemes() or {}).get(str(origin).split(":", 1)[-1])
    except Exception:  # noqa: BLE001 — no catalogue to ask: read as somebody else's
        return True
    return doc is None or schemes_mod._starts_fresh(doc)


def known_of(card: Card) -> str:
    """"unheard", "heard", "offered" or "taken" for a quest; "" for any other card.

    A quest card written before `known` existed answers from what it carries: one a
    scheme opened is offered once an approach put it to the player, heard once one reached
    them in passing, and unheard until then; any other quest (the `quest` op, a loss to
    get back, a test's) was taken when it was opened, which is what `open_quest` meant
    until 2026-10-27."""
    if card.kind not in TASKS:
        return ""
    if card.known in KNOWN:
        return card.known
    if str(card.origin or "").startswith("scheme:") and _fresh_scheme(card.origin):
        used = {str(a.get("approach") or "") for a in card.approaches or ()}
        return ("offered" if used & _PUT_TO_THEM else
                "heard" if used & _IN_PASSING else "unheard")
    return "taken"


def standing(card: Card) -> str:
    """How this matter stands to the player: `OWN`, `OFFERED`, `HEARD`, `UNHEARD` or
    `SITUATION`.

    The one reader the pull, the brief, the Journal and the planned slot share, so they
    can never disagree about whose a matter is. An errand is the player's own — it is
    what they came for. A quest is theirs only once taken."""
    if card.kind in TASKS:
        return {"taken": OWN, "offered": OFFERED, "heard": HEARD}.get(known_of(card),
                                                                      UNHEARD)
    if card.is_(TAG_ERRAND):
        return OWN
    return SITUATION


def is_own(card: Card) -> bool:
    return standing(card) == OWN


def ambient(card: Card) -> bool:
    """A trouble of the world with nobody of its own: a town's strain, a faction's aim, as
    World Bible ships them (`TAG_WORLD`). Nobody carries it, so it reaches the page only as
    something seen or heard where the party stands (docs/research/2026-11-21-matter-shown.md),
    and only inside its own settlement."""
    return (card.is_(TAG_WORLD) and not card.people and card.kind not in TASKS
            and not card.is_(TAG_RUMOUR) and standing(card) == SITUATION)


def note_shown(scene, card_id: str, text: str, turn: int = 0) -> None:
    """The beat showed this much of a world trouble (`ambient`): kept on the card, newest
    last, `SHOWN_KEPT` of them, and the card rests from here. Its rest started only when the
    beat repeated the card's own words (`note_mentions`), and an incident shown well (a lock
    on the cistern) shares none with "Ongoing friction over water rights"."""
    text = " ".join(str(text or "").split())
    cards = load(scene)
    card = next((c for c in cards if c.id == card_id), None)
    if card is None or not text:
        return
    card.shown = (list(card.shown) + [text])[-SHOWN_KEPT:]
    card.mentioned = int(turn)
    save(scene, cards)


def took_part(card: Card) -> bool:
    """Whether the player had a hand in this matter, so that settling it is theirs to be
    paid for.

    CRB "Awarding Experience" (p.397; legacy.aonprd.com/coreRulebook/gamemastering.html):
    XP goes "to each PC that participated", for "the monsters, traps, obstacles, and
    roleplaying encounters the PCs overcome", and a story award is for when "players
    conclude a major storyline or make an important accomplishment". Playtest 2026-11-16
    #16/#27/#47: 600 XP in four turns for cards the player never touched — a dock-work
    card that lapsed, a fight card already paid as a fight, a faction's world card, a
    card the watcher opened for a walk already done — because the watcher's "resolve"
    paid whatever it closed. Their own matter (an errand, a job or quest taken), or one
    their own deed landed on (`worked`); never the watcher's word alone."""
    return is_own(card) or card.worked > 0


# --- keys ----------------------------------------------------------------------------------

def keys_from(*texts: str) -> list[str]:
    """The trigger words of a card, from its own text: the content words, four letters
    or more, minus the stop list. A lorebook asks its author to type triggers; here the
    engine writes them from what the card says, so "seal the jar" hits the card about
    the jar without anyone having typed 'jar'."""
    out: list[str] = []
    for text in texts:
        for w in re.findall(r"[A-Za-z][A-Za-z'-]{3,}", text or ""):
            low = re.sub(r"'s$", "", w.lower().strip("'-"))   # "woman's" is about the woman
            if len(low) >= 4 and low not in _STOP and low not in out:
                out.append(low)
    return out


def _keys_of(card: Card) -> list[str]:
    """The card's keys, plus the words of its open objectives, plus its need's.

    What a quest is about is what is left to do on it: "Ask the harbourmaster where the
    salt went" makes *harbourmaster* a key whether or not the title or a fact ever said
    it. Measured by the first write-back test — a beat in which the harbourmaster
    talked about the salt did not count as carrying the salt quest, because the
    objective's words were not keys.

    And an errand's need (`need_of`): "Find a bed you can pay for" had eleven keys on
    the owner's save of 2026-10-03 — find, weather, down, gone, door, hurry, room,
    working, hard, having, noticed — and not *bed*, because `keys_from` drops words of
    three letters. The one word the errand is about could never key it."""
    out = list(card.keys)
    if card.objectives:
        extra = keys_from(*[str(o.get("text", "")) for o in card.objectives
                            if not o.get("done")])
        out += [k for k in extra if k not in out]
    need = need_of(card)
    if need:
        out += [k for k in NEED_KEYS[need] if k not in out]
    return out


def _hits(card: Card, haystack: str) -> int:
    low = haystack.lower()
    return sum(1 for k in _keys_of(card)
               if re.search(r"\b" + re.escape(k) + r"\w{0,2}\b", low))


# --- the table --------------------------------------------------------------------------------

def load(scene) -> list[Card]:
    return [Card.from_dict(d) for d in (getattr(scene, "cards", None) or [])]


def save(scene, cards: list[Card]) -> None:
    scene.cards = [c.as_dict() for c in cards]


def find(scene, card_id: str) -> Card | None:
    return next((c for c in load(scene) if c.id == card_id), None)


def open_card(scene, card: Card, turn: int = 0) -> Card:
    """Put a card on the table, once, and grant what it grants through the applicator."""
    cards = load(scene)
    if any(c.id == card.id for c in cards):
        return next(c for c in cards if c.id == card.id)
    card.opened_at = int(getattr(scene, "clock_minutes", 0) or 0)
    card.touched = int(turn)
    if not card.keys:
        card.keys = keys_from(card.title, *card.facts)
    cards.append(card)
    save(scene, cards)
    _grant(scene, card)
    return card


def _grant(scene, card: Card) -> None:
    actors = getattr(scene, "actors", {}) or {}
    for g in card.grants:
        who = actors.get(str(g.get("to", "")))
        tags = tuple(str(t) for t in g.get("tags") or ())
        if who is None or not tags:
            continue
        who.apply_effect(ActiveEffect(
            name=card.title, kind="situation", key=card.id, source=f"card:{card.id}",
            origin=card.origin, duration="until-dismissed", tags=tags))


def _ungrant(scene, card: Card) -> None:
    for who in (getattr(scene, "actors", {}) or {}).values():
        who.remove_effects(source=f"card:{card.id}")


def touch(scene, card_id: str, fact: str, turn: int = 0, tick: bool = True,
          worked: bool = False) -> Card | None:
    """A fact lands on a card: dedupe, cap, move the stage and the clock. A full
    clock resolves the card. Returns the card, or None if there is no such card."""
    cards = load(scene)
    card = next((c for c in cards if c.id == card_id), None)
    if card is None or not card.live:
        return card
    fact = " ".join(str(fact or "").split())
    if fact and fact not in card.facts:
        card.facts.append(fact)
        card.facts = card.facts[-FACT_CAP:]
    card.touched = int(turn)
    if worked:
        card.worked = max(1, int(turn))
    if card.stage == "open":
        card.stage = "moving"
    # A quest's clock is its objectives and `objective_done` is its only ticker.
    # Reported 2026-09-23 with the quest log on screen: "Find Drenn Ironvale's lost
    # Power leaf" showed FINISHED with both objectives unticked and no award paid,
    # the moment the player had accepted it. Its giver is one of the card's people,
    # so every tell that named Drenn — two of them the engine's own "is already a
    # quest on the table" refusals — ticked a clock whose maximum was two.
    if tick and card.kind not in TASKS:
        # An errand with a need is met by meeting it (`errand_progress`: a night in a
        # bed), never by being talked about four times. Blades' clocks track the
        # obstacle, not the method; Bethesda's objectives complete on their own stage.
        # Its clock fills to one short and waits there.
        top = card.clock_max - 1 if need_of(card) else card.clock_max
        card.clock = min(top, card.clock + 1)
        if card.clock >= card.clock_max:
            card.stage = "resolved"
            card.resolved_turn = int(turn)
            _ungrant(scene, card)
    save(scene, cards)
    return card


def resolve(scene, card_id: str, how: str = "resolved", turn: int = 0) -> Card | None:
    cards = load(scene)
    card = next((c for c in cards if c.id == card_id), None)
    if card is None:
        return None
    # A matter that FAILED is not one seen through: "failed" lands as dropped, so the
    # Journal does not list it among the finished. Measured on the owner's 0.2.25 save:
    # "Fetch Chasmyre Leaf" sat under finished at two objectives of three, the leaf never
    # brought back, because a-small-favour's `betrayed` resolves its errand "failed".
    card.stage = "dropped" if how in ("dropped", "failed") else "resolved"
    card.resolved_turn = int(turn)
    _ungrant(scene, card)
    save(scene, cards)
    return card


def _clip(tell: str, most: int = 200) -> str:
    """A tell short enough to be a card's fact, cut at a sentence's end, or else at a word
    with an ellipsis. Playtest 2026-11-15 #100: `tell[:200]` cut mid-word ("Lyra Lyraxys
    c"), and the Journal ran the stump into the next fact ("…Lyra Lyraxys c Vesna Kroll
    speaks to the harbourmaster")."""
    if len(tell) <= most:
        return tell
    head = tell[:most]
    end = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
    if end >= most // 3:
        return head[:end + 1]
    return head[:head.rfind(" ")].rstrip(" ,;:") + "…" if " " in head else head


# The engine ops that move things between hands (closed op names): their tells list goods.
_GOODS_OPS = frozenset({"loot", "buy", "sell", "give", "take_off", "wear", "use_item",
                        "craft", "harvest", "forage", "prospect", "gather"})


def touch_from_outcomes(scene, outcomes, turn: int = 0) -> list[str]:
    """The engine's own tells land on the cards they concern, mechanically.

    A tell that names one of a card's people, or hits one of its keys, is a fact
    about that situation — "Borin gives the woman the sealed jar" belongs on the
    woman's card. Ticks the clock only for a tell with a person on it: a check
    beaten near the jar is movement, weather is not. Returns the card ids touched.
    """
    from .intents import _TOLD_SUM

    cards = load(scene)
    if not cards:
        return []
    actors = getattr(scene, "actors", {}) or {}
    pc = scene.pc() if hasattr(scene, "pc") else None
    touched: list[str] = []
    # A job settled this batch (`jobs.close`, an effect `{"kind": "job", "state": "paid" |
    # "lapsed"}`) is stamped with THIS turn, so it lingers in the brief as every resolved
    # card does (`active`, `LINGER_TURNS`). The engine resolves it with turn 0 — it does
    # not know the transcript's turn — so on the owner's save of 2026-11-05 the finished
    # guard week had `resolved_turn` 0 and left the brief at once.
    settled = {str(e.get("id")) for o in outcomes or []
               for e in (getattr(o, "effects", None) or [])
               if isinstance(e, dict) and e.get("kind") == "job"
               and e.get("state") in ("paid", "lapsed")}
    stamped = False
    for card in cards:
        if card.id in settled and not card.live and card.resolved_turn < int(turn):
            card.resolved_turn = int(turn)
            stamped = True
    if stamped:
        save(scene, cards)
    for o in outcomes or []:
        tell = " ".join(str(getattr(o, "tell", "") or "").split())
        if not tell or len(tell) < 12:
            continue
        # The coin as the engine names it ("6 Eldrida gold pieces") is money, never a word
        # about the nation it is named for. Measured on the 0.2.22 job-offer re-run: the job
        # tell hit the Cartographers' Conclave's keys "work" and "eldrida" (the coin's name),
        # landed on that world card as its newest fact twice, and the matter slot — told
        # the card's latest fact — wrote the caravan as the Conclave's matter.
        keyed = _TOLD_SUM.sub(" ", tell)
        # A refusal is nothing happening (`Engine._refuse`), and nothing happening is
        # not a fact about a situation. The same quest above carried "Find Drenn
        # Ironvale's lost Power leaf is already a quest on the table." as its first
        # fact, and so did the scheme's secret card beside it. Read off the status,
        # not off "no effects": an outcome that happened and changed nothing still
        # said something true.
        if str(getattr(o, "status", "") or "") == "refused":
            continue
        low = tell.lower()
        # The jobs this outcome is about, by id (`{"kind": "job", "id": ...}`).
        about = {str(e.get("id")) for e in (getattr(o, "effects", None) or [])
                 if isinstance(e, dict) and e.get("kind") == "job"}
        for card in cards:
            if not card.live:
                continue
            if card.kind == "job" and card.id not in about:
                # A job's facts are what was done about THAT job. Playtest 2026-11-15
                # #100: every tell naming its employer or hitting "work"/"paid" landed on
                # it — the harbourmaster asked for dock work filed under Lyra's week, the
                # gate's "your name is on the watch's lips" under her caravan, and the
                # caravan's own lapse under the week.
                continue
            named = False
            for ref in card.people:
                a = actors.get(ref)
                name = (a.name if a is not None else ref).lower()
                if name and name in low:
                    named = True
                    break
            if ambient(card) and str(getattr(o, "op", "") or "") in _GOODS_OPS:
                # A list of things is no fact about a town's trouble: playtest 2026-11-27
                # P45, "Purple Stapler strips Pipsen Duskwatch: … a cracked ceramic water
                # jug …" hit two of Vormoor's forty-eight loose water-rights keys and was
                # filed as the town's trouble, so the looter's and the looted's names became
                # the card's identity words from then on.
                continue
            if named or _hits(card, keyed) >= 2:
                # The player's own deed with one of the card's people is their part in it
                # (`took_part`); a key hit is only talk about it, and somebody else's deed
                # is not theirs.
                mine = named and pc is not None and str(getattr(o, "actor", "")) == pc.ref
                touch(scene, card.id, _clip(tell), turn=turn, tick=named, worked=mine)
                touched.append(card.id)
    return touched


# --- what the model is shown -------------------------------------------------------------------

# How long a settled job stays in front of the model while its employer stands with the
# player (`_settled_with_them_here`): a day of the world's clock. Ours; no source gives one.
# The owner's save of 2026-11-05 came back to collect two player turns after the week, which
# `LINGER_TURNS` (three transcript entries, about one player turn) had already let go of.
SETTLED_JOB_MINUTES = 24 * 60


def _settled_with_them_here(card: Card, here: set, now: int) -> bool:
    """A job the player took and saw to its end (paid or lapsed, `jobs.close`), whose
    employer is in the scene, within `SETTLED_JOB_MINUTES` of its settling: the brief keeps
    it, so the one the player goes back to — to collect, to ask — answers from what was
    settled rather than making a record up ("the record for the northern gate is
    incomplete", the clerk, on that save)."""
    j = card.job or {}
    # `settled` is written by `jobs.close` only: a card from before it carries no outcome
    # fact to show, and is left to the ordinary linger.
    return (card.kind == "job" and j.get("state") in ("paid", "lapsed")
            and "settled" in j and standing(card) == OWN and card.giver in here
            and now - int(j["settled"] or 0) <= SETTLED_JOB_MINUTES)


def active(scene, recent: list[str] | None, *, turn: int = 0, secret: bool = False,
           budget: int = BUDGET_CHARS) -> list[Card]:
    """The cards in front of the model this turn, most relevant first, within budget.

    Order: the live card always-on at this place, then live cards whose keys appear in
    the scan window (most hits first, then most recently touched), then cards resolved
    within the last few turns so a beat can refer to what just ended. Secret cards
    only when asked for — the plan may know them; the prose may not.
    """
    # Nor, for the prose, a quest nobody has put to the player (`brief`).
    cards = [c for c in load(scene)
             if secret or not (c.secret or standing(c) == UNHEARD)]
    here = str(getattr(scene, "at", "") or "")
    window = " ".join((recent or [])[-SCAN_BEATS:])
    scored: list[tuple[tuple, Card]] = []
    people_here = set(getattr(scene, "actors", {}) or {})
    now = int(getattr(scene, "clock_minutes", 0) or 0)
    for c in cards:
        if c.stage in ("resolved", "dropped"):
            if _settled_with_them_here(c, people_here, now):
                scored.append(((2, 0, -c.touched), c))
            elif c.stage == "resolved" and turn - c.resolved_turn <= LINGER_TURNS:
                scored.append(((3, 0, c.touched), c))
            continue
        pinned = c.always_on or (c.place and c.place == here)
        hits = _hits(c, window)
        if pinned:
            scored.append(((0, -hits, -c.touched), c))
        elif hits:
            scored.append(((1, -hits, -c.touched), c))
    scored.sort(key=lambda t: t[0])
    out, spent = [], 0
    for _, c in scored:
        cost = len(c.title) + sum(len(f) for f in c.facts)
        if out and spent + cost > budget:
            continue
        out.append(c)
        spent += cost
    return out


def brief(scene, recent: list[str] | None, *, turn: int = 0, secret: bool = False) -> str:
    """The cards as the brief states them: facts the engine keeps, not suggestions."""
    shown = active(scene, recent, turn=turn, secret=secret)
    if not shown:
        return ""
    actors = getattr(scene, "actors", {}) or {}
    people = getattr(scene, "people", None) or actors
    here = str(getattr(scene, "at", "") or "")
    lines = ["SITUATIONS (kept by the engine; facts, not suggestions — keep them true, "
             "and let the player move them):"]
    for c in shown:
        # A quest nobody has put to the player is the GM's alone, like a secret card:
        # the prose never sees it, and the plan sees it marked. Until 2026-10-27 it was a
        # "QUEST:" on every brief from the hour its scheme opened, and the beat called it
        # the player's goal (the owner's report).
        stands = standing(c)
        if stands == UNHEARD and not secret:
            continue
        # Named from the store: a person elsewhere is still a name, not a bare ref
        # the prose then copies ("with c3").
        who = ", ".join(
            (actors[r].name if r in actors else people[r].name if r in people else r)
            + (f" ({r})" if r in actors else "")
            for r in c.people)
        stage = {"open": "just begun", "moving": "in motion", "resolved": "settled",
                 "dropped": "let go"}.get(c.stage, c.stage)
        head = f"  * {c.title} — {stage}"
        if c.live and c.clock_max:
            head += f", {c.clock}/{c.clock_max} of the way to changing"
        if who:
            head += f"; with {who}"
        if c.place and here and c.place != here:
            # A card kept on the brief away from its place (the opening's errand is on
            # every brief, `always_on`) states that place's facts as if they were here:
            # live 2026-11-15, 2 of 2 walks out of Fizspark's inn ended "You emerge into
            # the lane … The lingering silence of the dining room … remains", and the
            # half-eaten bowl followed the player across the room. Said where they are.
            at = (places_mod.said_name(c.place, getattr(scene, "founded", None))
                  if ":" in c.place else "")
            head += (f" [set at {at}, " if at else " [set elsewhere, ") + (
                "where the party is not now: its facts describe that place, not here]")
        if c.secret:
            head += " [the GM's alone; the player does not know this]"
        if c.kind in TASKS:
            label = {OWN: "QUEST: " if c.kind == "quest" else "JOB, TAKEN ON: ",
                     OFFERED: "OFFERED, NOT TAKEN UP (put to the player; it is not theirs "
                              "until they agree to it): ",
                     HEARD: "HEARD OF IN PASSING, NOT TAKEN UP (a rumour the player knows; "
                            "nobody has asked it of them, and it is not theirs): ",
                     UNHEARD: "NOT YET PUT TO THE PLAYER (the GM's alone; the player has "
                              "never heard of it, and it is nobody's goal of theirs): "}[stands]
            if stands == OWN and c.kind == "job" and not c.live:
                # Not "TAKEN ON" for a job that is over: beside the offer's own line ("…
                # paid at the end of the week") it read as work still to do.
                label = "JOB, FINISHED: " if c.stage == "resolved" else "JOB, LET GO: "
            head = head.replace("  * ", "  * " + label, 1)
        lines.append(head + ".")
        if c.kind in TASKS:
            # Objectives first — what to do next — then the facts, what has happened. A
            # quest not taken is what its giver wants done, not the player's to-do list.
            whose = "objective" if stands == OWN else "what they want done"
            for i, o in enumerate(c.objectives):
                lines.append(f"      [{'x' if o.get('done') else ' '}] {whose} {i + 1}: "
                             f"{o.get('text', '')}")
            if c.reward:
                lines.append(f"      promised: {c.reward}")
        for f in c.facts:
            lines.append(f"      - {f}")
    return "\n".join(lines)


# --- quests -----------------------------------------------------------------------------------

def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")


def _store(scene, card: Card) -> None:
    """Write one card back among the others."""
    items = load(scene)
    save(scene, [card if x.id == card.id else x for x in items])


def quests(scene) -> list[Card]:
    return [c for c in load(scene) if c.kind == "quest"]


def tasks(scene) -> list[Card]:
    """Quests and jobs: what the Journal lists."""
    return [c for c in load(scene) if c.kind in TASKS]


def sought(scene) -> list[tuple["Card", str]]:
    """(quest, actor ref) for every person an unfinished objective of the player's own live
    quests names: "Find Cordran Ironvale" names Cordran. The objective is the engine's own
    text (a scheme's filled template), matched against the names the campaign holds; a
    name followed by "'s" names a thing of theirs ("Find Ruska's ledger"), not them.

    Owner's list 2026-11-28 #9: "I ask around for the location of his home" had no target
    the engine could find, though the quest he was working said whom he meant."""
    people = getattr(scene, "people", {}) or {}
    out: list[tuple[Card, str]] = []
    for c in quests(scene):
        if not c.live or standing(c) != OWN:
            continue
        for o in c.objectives:
            if o.get("done"):
                continue
            text = " ".join(str(o.get("text") or "").split()).lower()
            for ref, a in people.items():
                name = " ".join(str(getattr(a, "name", "") or "").split()).lower()
                if getattr(a, "is_pc", False) or len(name) < 3 or name not in text:
                    continue
                after = text[text.index(name) + len(name):]
                if after.startswith(("'s", "’s")) or (c, ref) in out:
                    continue
                out.append((c, ref))
    return out


def open_quest(scene, *, title: str, objectives, giver: str = "", reward: str = "",
               facts=(), people=(), place: str = "", origin: str = "gm",
               turn: int = 0, known: str = "taken") -> Card:
    """A task: a card of kind quest. The id is minted from the title.

    `known` is how the player stands to it (`KNOWN`): "taken" for a task the party took
    on (the `quest` op) or that was theirs from the start, "unheard" for one the world
    opened behind the player's back (a scheme's), which only a beat can make heard
    (`note_heard`) and only the player can take up (`take_up`)."""
    n = sum(1 for c in load(scene) if c.kind == "quest") + 1
    cid = f"quest-{n}-{_slug(title)[:24]}"
    obj = [{"text": " ".join(str(o).split()), "done": False} for o in objectives
           if str(o).strip()][:6]
    card = Card(
        id=cid, title=str(title).strip()[:80], facts=[str(f) for f in facts if str(f).strip()],
        keys=keys_from(title, *[o["text"] for o in obj]),
        tags=(TAG_QUEST, TAG_PLAY), people=[p for p in people if p], place=place,
        clock_max=max(1, len(obj)), origin=origin, always_on=True,
        kind="quest", objectives=obj, giver=giver, reward=str(reward or ""),
        known=known if known in KNOWN else "taken",
    )
    return open_card(scene, card, turn=turn)


def offered_quests(scene) -> list[Card]:
    """The live quests the player knows of and has not taken up — offered to them, or
    heard of in passing: what `take_up` may take."""
    return [c for c in quests(scene) if c.live and standing(c) in (OFFERED, HEARD)]


def take_up(scene, card_id: str, turn: int = 0) -> Card | None:
    """The player takes on a quest they know of: it becomes theirs. Returns the card, or
    None when there is no such live quest. Refusing one the player never heard of is the
    caller's (`Engine._op_quest`), which names why."""
    card = find(scene, card_id)
    if card is None or card.kind not in TASKS or not card.live:
        return None
    card.known = "taken"
    card.touched = int(turn) or card.touched
    _store(scene, card)
    return card


def note_heard(scene, pull: dict | None, carried, turn: int = 0) -> str:
    """The write-back for `known`: the pull's quest reached the player this beat — heard,
    when it came in passing (overheard, a go-between's word), offered when it was put to
    them (asked, greeted with it, word sent). Returns the card's id when it changed.

    Only when the pull reached FOR the player (an approach other than `waits`) and the
    beat carried the card (`note_mentions`' own test, its titles in `carried`): a pull the
    budget dropped, or a beat that wrote past it, told the player nothing. Never moves a
    card back: an offer is not unmade by a later rumour, nor a taken quest by either."""
    how = str((pull or {}).get("approach") or "")
    if how not in _REACHED_BY:
        return ""
    card = find(scene, str(pull.get("id") or ""))
    if card is None or card.kind not in TASKS or card.title not in set(carried or ()):
        return ""
    now = known_of(card)
    becomes = "offered" if how in _PUT_TO_THEM else "heard"
    if KNOWN.index(becomes) <= KNOWN.index(now):
        return ""
    card.known = becomes
    _store(scene, card)
    return card.id


def objective_done(scene, card_id: str, index: int, note: str = "", turn: int = 0) -> Card | None:
    """Tick one objective. The clock is the count done; the quest resolves when every
    objective is, and the note — what was done — lands as a fact."""
    card = find(scene, card_id)
    if card is None or card.kind not in TASKS or not card.live:
        return None
    if not (0 <= index < len(card.objectives)):
        return None
    card.objectives[index]["done"] = True
    card.clock = sum(1 for o in card.objectives if o.get("done"))
    card.clock_max = max(1, len(card.objectives))
    card.touched = turn
    if card.stage == "open":
        card.stage = "moving"
    if note and note not in card.facts:
        card.facts = (card.facts + [note])[-FACT_CAP:]
    if card.clock >= card.clock_max:
        card.stage = "resolved"
        card.resolved_turn = turn
    _store(scene, card)
    return card


# A job's closing state as the Journal says it (rules/jobs.py `STATES`).
_ENDED = {"paid": "finished", "lapsed": "missed", "declined": "turned down", "gone": "missed"}


def quest_log(scene) -> dict:
    """What the table page shows: the quests underway, then the ones finished."""
    # The whole store, not `actors` (who is here): a giver left behind in the back streets
    # printed as "for c1" in the Journal, a ref on the page (ruling 2026-09-28), measured
    # on the scratch Dace campaign 2026-10-01. A giver with no name anywhere is left out.
    people = {**(getattr(scene, "people", {}) or {}), **(getattr(scene, "actors", {}) or {})}

    def row(c: Card) -> dict:
        who = people.get(c.giver)
        giver = (who.name if who is not None else
                 "" if re.fullmatch(r"c\d+|pc|[0-9a-f]{12}", str(c.giver or "")) else c.giver)
        return {"id": c.id, "title": c.title, "stage": c.stage, "giver": giver,
                "reward": c.reward, "objectives": [dict(o) for o in c.objectives],
                "facts": list(c.facts), "done": sum(1 for o in c.objectives if o.get("done")),
                "of": len(c.objectives), "standing": standing(c),
                # How a closed matter ended, for its chip: playtest 2026-11-15 #99, the
                # caravan job she missed sat under "Finished" as if seen through.
                "ended": (_ENDED.get(str((c.job or {}).get("state") or ""), "")
                          if c.kind == "job" and not c.live else ""
                          ) or ("dropped" if c.stage == "dropped" else
                                "finished" if not c.live else ""),
                **({"kind": "job"} if c.kind == "job" else {})}

    # A quest the player has never heard of is not in their Journal (the owner's report,
    # 2026-10-27: "not a request that i ever took or heard"), nor one they only overheard:
    # BG3's journal guidelines start a quest on acceptance, a document or the personal and
    # never on "a voice bark", and Skyrim's players modded out the rumours its journal
    # took as objectives. One put to them is, marked `offered`, until they take it up.
    qs = [c for c in tasks(scene) if standing(c) in (OWN, OFFERED)]
    return {"active": [row(c) for c in qs if c.live],
            "finished": [row(c) for c in qs if not c.live]}


# --- where cards come from ---------------------------------------------------------------------

def from_opening(situation, place_id: str, watcher_ref: str, pc_name: str) -> Card:
    """The card the game starts with: the errand, the thing already happening, the
    person beside you. Always on: it is the situation the player is standing in."""
    title = _title_from_errand(situation.errand) or "What you came here for"
    facts = [f for f in (situation.errand, situation.doing, situation.edge) if f]
    return Card(
        id="opening", title=title, facts=facts,
        keys=keys_from(title, *facts), tags=(TAG_ERRAND, TAG_PLAY),
        people=[watcher_ref] if watcher_ref else [], place=place_id or "",
        stage="open", origin="opening", always_on=True,
    )


def _title_from_errand(errand: str) -> str:
    """"You came for a day's paid work before your money runs out." → "A day's paid
    work before your money runs out"."""
    text = " ".join((errand or "").split()).rstrip(".")
    text = re.sub(r"^You came (?:to|for|because|out to|in out of the weather to|looking for)\s+",
                  "", text, flags=re.I)
    return (text[:1].upper() + text[1:])[:70] if text else ""


# --- the one open matter nearest to hand -------------------------------------------------------
#
# How long an open matter may go unmentioned before it starts to press, and before the
# prose is asked for it. Booth's Director shape — a quiet stretch raises the pressure —
# with constants that are ours rather than a shooter's. The unit is TRANSCRIPT ENTRIES,
# which is what `turn` counts everywhere in this file: a player's turn is the player's
# line plus the GM's beat, two entries, sometimes three. So twelve is about six turns
# of play and twenty about ten — a quest taken up and not heard of for ten turns is the
# failure the player described. The first cut of these read 6 and 10 and meant them in
# turns; the audit's "has not come up for 14 turns" was seven.
QUIET_TURNS = 12
URGENT_TURNS = 20
# A matter the beat has carried rests until it has gone quiet — Valve's "don't say this
# if it's been said in the last N", SillyTavern's Cooldown, Booth's relax phase. The
# first sixty-turn run pulled the same card on consecutive turns eight times: the beat
# mentioned it, so its words were in the recent window, so it scored again. A four-entry
# rest fixed that and was still too eager: on the second run the player's quest was
# pulled on thirty of sixty turns, the beat carried it on five, and two of the five were
# forced (a whisker that chimes, a texture a sound "oddly mirrors"). A card that has
# surfaced once is not pulled again until QUIET_TURNS have passed since the beat last
# carried it; a card that has never surfaced is pulled until it does.
REST_TURNS = QUIET_TURNS

_PROPER = re.compile(r"[A-Z][A-Za-z'’-]{3,}")


def _proper_nouns(*texts) -> list[str]:
    """Capitalised words that do not open a sentence — the names a card's facts carry.

    "Tensions between Khy'vyr and Nirkor populations" is about the Khy'vyr and the
    Nirkor; "tensions", "between" and "populations" are every strain card in the world.
    The first word of a sentence is skipped because English capitalises it whatever it
    is, which costs a name that happens to open a sentence and saves every "Tensions".
    """
    out: list[str] = []
    for text in texts:
        for sentence in re.split(r"(?<=[.!?])\s+", str(text or "")):
            for w in sentence.split()[1:]:
                m = _PROPER.match(w.strip("\"'“”‘’(),;:"))
                if not m:
                    continue
                low = re.sub(r"['’]s$", "", m.group(0).lower()).strip("'’-")
                if len(low) >= 4 and low not in _STOP and low not in out:
                    out.append(low)
    return out


def identity_keys(card: Card, names=()) -> list[str]:
    """The words that mean THIS card and not its neighbours.

    `keys_from` takes every content word of the title and the facts — forty to
    seventy-eight per world card in the shipped export, and "between", "power",
    "resources", "competition" are on most of them. Measured on the first sixty-turn
    run: one such key in a three-beat window was enough to make a card "recent", so
    nearly every card was recent on nearly every turn, the same card was pulled eight
    times running, and `note_mentions` stamped fifteen cards as carried by one beat.
    Identity is narrower: the title's content words, the open objectives' words (what a
    quest is about is what is left to do on it), the names of its people, and the
    proper nouns in its facts. The fact words themselves stay out.
    """
    out = keys_from(card.title)
    for o in card.objectives:
        if not o.get("done"):
            for k in keys_from(str(o.get("text", ""))):
                if k not in out:
                    out.append(k)
    for k in _proper_nouns(*card.facts):
        if k not in out:
            out.append(k)
    for nm in names:
        low = " ".join(str(nm or "").lower().split())
        if len(low) >= 3 and low not in out:
            out.append(low)
    return out


def _identity_hits(keys, haystack: str) -> int:
    low = haystack.lower()
    return sum(1 for k in keys
               if re.search(r"\b" + re.escape(k) + r"\w{0,2}\b", low))


def _card_names(card: Card, scene) -> list[str]:
    actors = getattr(scene, "actors", {}) or {}
    people = getattr(scene, "people", None) or actors
    out = []
    for r in card.people:
        a = actors.get(r)
        if a is None and hasattr(people, "get"):
            a = people.get(r)
        name = (a.name if a is not None else str(r)).strip()
        if len(name) >= 3:
            out.append(name)
    return out


def _names_in(names, haystack: str) -> bool:
    low = haystack.lower()
    return any(n.lower() in low for n in names)


def salience(scene, *, recent, player_text: str = "", tells=(),
             turn: int = 0, lull: bool = False) -> list[tuple[int, list[str], Card]]:
    """Every live, visible card scored by how many of the scene's facts point at it.

    Ruskin's rule selection (Valve, GDC 2012), adopted whole: the score is the NUMBER
    of criteria that hold — "the simplest one imaginable" — so the card the scene points
    at from several directions beats the card it merely mentions. The criteria: pinned
    to this place; one of its people present; named in what the player just said or
    the engine just decided ("spoken": two of its keys, or one of its people); its
    identity in the last few beats ("recent": two identity words, or a person); an
    objective still open; and how long since the prose last carried it, a point past
    QUIET_TURNS and another past URGENT_TURNS.

    Which cards may be candidates at all is the correction the first run taught. The
    player's OWN matters — a quest they took on, the errand they came with, a situation that arose in
    play, or any card whose person is standing here — qualify on any criterion but
    time. The world's ambient cards — a town's strain, a guild's description — qualify
    only when spoken of or recently in the prose: they are the brief's business already,
    and pulling them for being pinned to the town turned fifty of fifty beats toward
    faction politics nobody had raised. A card the prose has carried rests for
    REST_TURNS after the last time it did.
    Ties go to the card most recently touched, deterministic where Valve chose random,
    so a test can pin the pick. Never the model's judgement: Drama Llama let a model
    decide which storylet was live and its authors reported the triggers misfiring
    (docs/narrator-guards.md).
    """
    here = str(getattr(scene, "at", "") or "")
    actors = getattr(scene, "actors", {}) or {}
    window = " ".join(str(b) for b in list(recent or [])[-SCAN_BEATS:])
    now = " ".join([str(player_text or "")] + [str(t) for t in (tells or ())])
    out: list[tuple[int, list[str], Card]] = []
    served = goal_cards(scene)
    for c in load(scene):
        if not c.live or c.secret:
            continue
        if c.mentioned and int(turn) - int(c.mentioned) < REST_TURNS:
            continue
        names = _card_names(c, scene)
        ident = identity_keys(c, names)
        why: list[str] = []
        present = any(r in actors for r in c.people)
        if c.place and c.place == here:
            why.append("here")
        if present:
            why.append("present")
        # A world trouble is spoken of by its own words, not by two of its forty-odd
        # loose keys: "trade" and "local" in a market tell had grazing land pulled on
        # beats 8, 39, 55, 73 and 79 of one owner save (2026-11-21). `identity_keys`
        # made the same narrowing for "recent" after the sixty-turn run.
        if ((_identity_hits(ident, now) if ambient(c) else _hits(c, now)) >= 2
                or _names_in(names, now)):
            why.append("spoken")
        if _identity_hits(ident, window) >= 2 or _names_in(names, window):
            why.append("recent")
        # An open objective presses only on a quest the player took on: a scheme's quest
        # nobody has put to them has objectives too, and "open" alone had it pulled in an
        # empty field (the owner's report, 2026-10-27).
        if c.kind in TASKS and is_own(c) and any(not o.get("done") for o in c.objectives):
            why.append("open")
        since = int(turn) - int(c.mentioned or c.touched or 0)
        # A card whose person is standing here goes quiet in two turns, not twelve:
        # the giver in the room is the matter nearest to hand, and two quiet turns is
        # the push the play-test asked for (item 7).
        if since >= QUIET_TURNS or (present and since >= 2):
            why.append("quiet")
        if since >= URGENT_TURNS:
            why.append("urgent")
        # Talk in town about a place nearby: heard in passing, once, wherever the party is
        # in that settlement — the hook that gives a dungeon a reason to be gone to (the
        # Worlds Without Number review's complaint, and the Alexandrian's rumours "in the
        # general conversation"). Carried once, it is ambient like any other.
        talk = (c.is_(TAG_RUMOUR) and not c.mentioned and bool(c.place)
                and places_mod.location_of(c.place) == places_mod.location_of(here))
        if talk:
            why.append("talk")
        if lull and ambient(c):
            # A lull (`_gate`): the town's own trouble may happen in front of the player
            # though nothing points at it — the owner's card 4, "make something
            # interesting happen". Its own-settlement gate below still holds.
            why.append("lull")
        if c.id in served:
            # It serves what the player's character is after (`Scene.goals`, read from play
            # by the watcher; owner card 3, 2026-11-28). The GameMastery Guide's hook is
            # the one tied to what moves the character (GMG p.28, p.61).
            why.append("goal")
        # A quest is the player's own only once taken (`standing`); every quest card also
        # carries TAG_PLAY, so the tag alone made a scheme's unheard quest "own".
        own = (is_own(c) or (c.kind not in TASKS and c.is_(TAG_PLAY)) or present)
        if standing(c) == SITUATION and c.place and not present \
                and places_mod.location_of(c.place) != places_mod.location_of(here):
            # A matter of the world THERE is not seen or heard here. Playtest 2026-11-16
            # #10: at sea on the Red Gull's deck the matter slot was handed Kalimnar's
            # strain ("Economic competition between Khy'vyr clans and Nirkor merchants")
            # and wrote it rippling "through the port … the north crossing and … the great
            # square"; in Mirabalos's sewers it wrote Xylorvotha's and Kalimnar's. The
            # word "merchant" in the tells was enough to make it "spoken". A matter of the
            # player's own still goes where they go.
            continue
        if ambient(c) and (places_mod.setting_of(here) != "in" or (
                c.place and places_mod.location_of(c.place) != places_mod.location_of(here))):
            # A world trouble is seen or heard in its own streets, never in the wood,
            # on the ridgeline or in the next town. The prose-gold writers (2026-11-20)
            # found 6 of 19 matter slots pulled where nobody was, "an invitation to
            # invent", and the shipped pages did ("a heavy fog", "dry, cracked earth").
            continue
        if c.is_(TAG_RUMOUR) and ships_mod.vessel_of(c.place):
            # A ship is no settlement and has no ways down (`dungeons.spread_rumours`).
            # Playtest 2026-11-16 #90: a save made before that guard holds "What Mirabalos
            # says of the sewers off the rigging", written "the sewers beneath the rigging".
            continue
        if (c.place and c.place != here and c.place != places_mod.location_of(c.place)
                and not present and not c.is_(TAG_RUMOUR)
                and standing(c) in (OWN, SITUATION)
                and not (_hits(c, player_text or "") >= 2
                         or _names_in(names, player_text or ""))):
            # The player's own matter, or the world's, pinned to another spot with none of
            # its people here, comes up when the player raises it, never on its own.
            # Playtest 2026-11-16 #59: asking the smuggler in the cells about her cargo, the
            # beat gained "You are still driven by the goal to uncover what lies beneath the
            # sewers" (the quest, pinned to the main channel); #76: at the east crossing,
            # "A hidden passage remains a secret of the architecture" (a card pinned to the
            # main channel, "spoken" only because the gate's tell listed the main channel
            # among the ways out). The player's own words only: a tell naming the place is
            # not the matter raised. The Journal keeps what the prose leaves (BG3's journal
            # guidelines: objectives live in the journal, not in a bark). A strain pinned
            # to its settlement is not a spot and is judged as before.
            continue
        if own:
            qualifies = bool(set(why) - {"quiet", "urgent"})
        else:
            qualifies = bool({"spoken", "recent", "talk", "goal", "lull"} & set(why))
        if qualifies:
            out.append((len(why), why, c))
    # What the player is after first, then the count (Ruskin's rule, below).
    out.sort(key=lambda t: ("goal" not in t[1], -t[0], -t[2].touched, t[2].id))
    return out


# How many approaches a card remembers: enough to vary them, never a growing list.
APPROACHES_KEPT = 8


def thread_to_pull(scene, *, recent, player_text: str = "", tells=(),
                   turn: int = 0, world=None, outcomes=None, news: bool = False
                   ) -> dict | None:
    """The one open matter nearest to hand: the prose prompt's last block, and the
    facts `gm.narration.review` polices it with.

    One, never the list. A model asked for N things answers in parallel (CLAUDE.md's
    five-factions lesson), and SillyTavern's inclusion groups exist because one entry
    firing beats five. The text is a fact with one detail attached — the open objective
    if there is one, else the latest thing that happened — and carries no number.
    Returns None when nothing scores, which is most quiet turns.

    When the matter has a person, HOW it reaches the player is the engine's choice from a
    closed table (`rules.hooks`, design D §4.6), by who they are to the player and what
    the player is doing. Until 2026-09-28 it was always "they approach the player and say
    the first word" — which gave the playtest Drenn's cold pitch to his own former pupil
    (item 12) and let the pull take the beat from the player's own search (item 9.2).
    Now: a stranger is overheard or mentioned, never a cold open; somebody who knows the
    player greets them first; a player about their own business is left to it — the
    pull YIELDS, and the matter is not put in front of the model at all that beat.

    And PACED, when the caller hands over the beat's `outcomes` (`note_pace`): a matter
    the player did not ask for is pushed only on a lull and rarely (owner card 4,
    2026-11-28). Playtest 2026-11-27: four of her beats — a victory lap, two loots, a
    week's wage — carried a hook, a rumour or a notice about fines. `news` is the player
    asking somebody here what is going on (`gm.interpret.asks_for_news`), and it always
    answers. Without `outcomes` (the table's own tests) there is no pace to keep.
    """
    gate, lull = None, False
    if outcomes is not None:
        quiet, natural = beat_kind(scene, outcomes)
        pace = note_pace(scene, turn, quiet)
        gate = _gate(scene, pace, turn, quiet=quiet, natural=natural)
        lull = is_lull(pace, turn)
    if news:
        got = _news_pull(scene, player_text=player_text, turn=turn)
        if got is not None:
            return got
    ranked = salience(scene, recent=recent, player_text=player_text, tells=tells,
                      turn=turn, lull=lull)
    # The best-scoring matter that can reach the player here. One that is not theirs and
    # has nobody here to carry it is passed over for the next (`_pull_one`).
    for _score, why, c in ranked:
        got = _pull_one(scene, c, why, player_text=player_text, turn=turn, world=world,
                        gate=gate)
        if got is not None:
            return got
    return None


# --- the pace ---------------------------------------------------------------------------------
#
# Owner card 4 (2026-11-28): "rarely, on lulls, and never blunt". Left 4 Dead's Director
# spawns its mobs only in Build Up (the Valve wiki's Director scripts; Booth, GDC 2009); the
# Alexandrian's proactive node is for when play stalls. So a matter the player did not ask
# for waits for LULL_BEATS quiet player turns in a row, and for PUSH_REST transcript entries
# since the last push of ANY card: the per-card rest starts only when the prose is seen to
# carry a card (`note_mentions`), so a pull the prose dropped was pulled again the next beat.
# House numbers: no source gives one.
LULL_BEATS = 3
PUSH_REST = 24
# The player's ops that leave a beat quiet: time passing, going somewhere, resting, a meal,
# and the narrated-only turn. A closed list of engine op names, never the player's words.
IDLE_OPS = frozenset({"narrate_only", "advance_time", "travel", "move", "rest", "eat",
                      "drink", "leave_talk"})
# The moments talk in town naturally reaches somebody: arriving, resting, eating or drinking
# (Blades in the Dark's news comes in downtime; PF1e's Gather Information is done "at local
# taverns, markets, and gathering places", CRB Diplomacy).
NATURAL_OPS = frozenset({"travel", "rest", "eat", "drink"})
# The approaches a push may take: something seen happening (a trouble shown, the giver
# overheard at it, word sent, somebody known greeting the player). Never `go_between`:
# "X mentions Y's trouble in passing" is the owner's blunt "someone mentions…".
PUSHES = frozenset({"", "overheard", "greets", "sends_word"})
# What the world does in a beat that fills it: a scheme's step, somebody arriving or
# stepping in, a fight, an arrest. Measured live 2026-11-28 on her save: the scheme's news
# of Morsel Duskwatch's death came on a wait. And what it does that does not: the comings
# and goings of residents, a crowd thinning, a conversation ending, an effect running out.
EVENT_OPS = frozenset({"scheme", "spawn", "introduce", "begin_encounter", "brawl", "arrest",
                       "hazard", "surprise", "notice", "report", "bout"})
AMBIENT_OPS = frozenset({"comings", "crowd", "talk", "effect_ended", "works"})


def beat_kind(scene, outcomes) -> tuple[bool, bool]:
    """(quiet, natural) for this beat, from the engine's outcomes and state only.

    Quiet: no fight, nobody in conversation with the player, and every op the player's
    side resolved is idle (`IDLE_OPS`). Natural: one of them arrived, rested, ate or drank
    (`NATURAL_OPS`). A refusal is nothing happening."""
    if getattr(scene, "in_encounter", False):
        return False, False
    pc = scene.pc() if hasattr(scene, "pc") else None
    me = str(getattr(pc, "ref", "") or "")
    actors = getattr(scene, "actors", {}) or {}
    talking = any(not a.is_pc and a.has_state(states.TALKING) for a in actors.values())
    done = [(str(getattr(o, "op", "") or ""), str(getattr(o, "actor", "") or ""))
            for o in outcomes or () if str(getattr(o, "status", "") or "") != "refused"]
    natural = any(op in NATURAL_OPS and who in ("", me) for op, who in done)
    # The player's own ops must be idle; the world's (no actor: a travel, the clock, the
    # residents) idle or ambient; and nothing of EVENT_OPS from anybody.
    quiet = not talking and not any(
        op in EVENT_OPS
        or (who == me and op not in IDLE_OPS)
        or (who == "" and op not in IDLE_OPS | AMBIENT_OPS) for op, who in done)
    return quiet, natural


def note_pace(scene, turn: int, quiet: bool) -> dict:
    """Count this beat into `Scene.pace` once (a second call for the same turn reads it
    back) and return it: {"turn", "quiet": quiet turns in a row, "pushed": last push}."""
    pace = dict(getattr(scene, "pace", None) or {})
    if int(pace.get("turn", -1)) != int(turn):
        pace["quiet"] = int(pace.get("quiet", 0)) + 1 if quiet else 0
        pace["turn"] = int(turn)
        pace.setdefault("pushed", -PUSH_REST)
        scene.pace = pace
    return pace


def is_lull(pace: dict, turn: int) -> bool:
    """LULL_BEATS quiet player turns in a row, and PUSH_REST since the last push."""
    return (int(pace.get("quiet", 0)) >= LULL_BEATS
            and int(turn) - int(pace.get("pushed", -PUSH_REST)) >= PUSH_REST)


def _gate(scene, pace: dict, turn: int, *, quiet: bool, natural: bool):
    """The test a pull must pass before it is made (`_pull_one`), from the pace.

    * a yield ("waits") and an answer — the player turned to the matter's person this
      turn, or their own words named the matter — always pass;
    * the player's own matter (a quest taken, their errand) passes on any quiet beat: a
      push gate would starve it, but it never comes mid-beat about something else;
    * talk in town passes at a natural moment or on a lull, outside the push rest;
    * anything else is a push: a lull, outside the rest, by an approach that shows
      something happening (`PUSHES`).
    A push that passes is stamped, and the quiet count starts again."""
    rest_ok = int(turn) - int(pace.get("pushed", -PUSH_REST)) >= PUSH_REST
    lull = is_lull(pace, turn)

    def gate(c: Card, how: str, answered: bool) -> bool:
        if how == "waits" or answered:
            return True
        if standing(c) == OWN:
            return quiet
        if c.is_(TAG_RUMOUR):
            ok = rest_ok and (natural or lull)
        else:
            ok = lull and how in PUSHES
        if ok:
            pace["pushed"], pace["quiet"] = int(turn), 0
            scene.pace = dict(pace)
        return ok
    return gate


def _raised(c: Card, scene, player_text: str) -> bool:
    """Whether the player's own words this turn name the matter: two of its words (its
    identity words, for a world trouble), or one of its people."""
    text = str(player_text or "")
    if not text.strip():
        return False
    names = _card_names(c, scene)
    hits = _identity_hits(identity_keys(c, names), text) if ambient(c) else _hits(c, text)
    return hits >= 2 or _names_in(names, text)


# --- what the player is after (owner card 3: read from play only) ----------------------------

GOALS_KEPT = 3


def goal_cards(scene) -> set[str]:
    """The cards some goal of the player's character is served by (`Scene.goals`)."""
    return {str(cid) for g in (getattr(scene, "goals", None) or [])
            if isinstance(g, dict) for cid in (g.get("serves") or [])}


def set_goals(scene, goals, turn: int = 0) -> list[dict]:
    """Replace the character's goals with a validated reading (`gm/watcher.py`): at most
    GOALS_KEPT, each {"goal", "quote", "serves", "turn"}, serving live cards only."""
    live = {c.id for c in load(scene) if c.live}
    out = []
    for g in goals or ():
        text = " ".join(str((g or {}).get("goal") or "").split())
        if not text:
            continue
        out.append({"goal": text, "quote": " ".join(str(g.get("quote") or "").split()),
                    "serves": [str(x) for x in (g.get("serves") or []) if str(x) in live],
                    "turn": int(g.get("turn") or turn)})
    scene.goals = out[:GOALS_KEPT]
    return scene.goals


# --- "what's going on here?" always answers ---------------------------------------------------

def _addressee(scene, player_text: str):
    """The person the player's words this turn turn to, else the one person in
    conversation with them; None."""
    from . import hooks
    from gm import interpret as _interpret

    actors = getattr(scene, "actors", {}) or {}
    reading = _interpret.reading_of(player_text) if player_text else None
    if reading is not None and not reading.get("error"):
        for _act, target in hooks.targets(reading):
            ref = hooks.resolve_target(scene, None, target)
            if ref in actors and not actors[ref].is_pc:
                return actors[ref]
    talking = [a for a in actors.values() if not a.is_pc and a.has_state(states.TALKING)]
    return talking[0] if len(talking) == 1 else None


def news_here(scene) -> list[Card]:
    """The talk and the troubles of the settlement the party stands in: what somebody here
    could tell the player when asked what is going on."""
    town = places_mod.location_of(str(getattr(scene, "at", "") or ""))
    out = []
    for c in load(scene):
        if not c.live or c.secret or not c.place:
            continue
        if places_mod.location_of(c.place) != town or not (c.is_(TAG_RUMOUR) or ambient(c)):
            continue
        if c.is_(TAG_RUMOUR) and ships_mod.vessel_of(c.place):
            continue
        out.append(c)
    return out


def _news_pull(scene, *, player_text: str, turn: int) -> dict | None:
    """The answer to "what's going on around here?" asked of somebody here: the matter of
    this settlement they would know — one serving what the player is after first, then
    talk in town not yet heard, then the one told longest ago — told by them (`approach`
    "told", folded into their reply by `gm.planned`). Witcher 3's boards and talk are the
    player's pulls; PF1e's gathered rumours are a town's common talk (CRB Diplomacy, DC 10
    "most commonly known facts or rumors"). Answered without a roll: a house call."""
    who = _addressee(scene, player_text)
    if who is None or not str(who.name or "").strip():
        return None
    served = goal_cards(scene)
    picks = [((c.id not in served, not (c.is_(TAG_RUMOUR) and not c.mentioned),
               int(c.mentioned or 0), c.id), c) for c in news_here(scene)]
    if not picks:
        return None
    c = min(picks, key=lambda t: t[0])[1]
    # Told is carried: asked again, the next matter answers. Live 2026-11-28 on her save:
    # asked twice, the clerk told "What is wrong in Vormoor" twice, since the prose never
    # names a card's identity words for `note_mentions` to mark it.
    c.mentioned = int(turn)
    _store(scene, c)
    fact = _ambient_fact(c) if ambient(c) else (c.facts[0] if c.facts else "")
    names = _card_names(c, scene)
    out = {"id": c.id, "title": c.title, "kind": c.kind, "fact": fact,
           "keys": identity_keys(c, names), "people": names, "why": ["asked"],
           "since": int(turn) - int(c.mentioned or c.touched or 0), "urgent": False,
           "standing": standing(c), "approach": "told",
           "carrier": {"ref": who.ref, "name": who.name},
           "text": (f"STILL OPEN, NEAREST TO HAND (the player asked {who.name} what is going "
                    f"on here; {who.name} tells of it as it touches them, in their own words, "
                    f"and never resolves it): {c.title}" + (f" — {fact}" if fact else "")
                    + ".")}
    if ambient(c):
        out.update(ambient=True, shown=list(c.shown), stage=stage_of(scene, c))
    return out


# A town's trouble moves offscreen with the world's days (Blades' faction clocks, Dungeon
# World's grim portents): one step every STAGE_DAYS since the card opened, never past one
# short of its end — the clock shows how far it has got, and settling it is play's. Read
# off the clock and the card, never stored: nothing here ticks a second clock beside
# `touch`. Words, never numbers, for the slot. House pacing; the export says only that
# these troubles "simmer".
STAGE_DAYS = 3
STAGE_WORDS = (
    "it is still words: a remark, a look, somebody turned away",
    "somebody has done something about it: a thing taken or kept back, a door shut on "
    "somebody, a price or a fine demanded",
    "it is out in the open now: people take sides where others can see, voices are "
    "raised, a crowd gathers to watch",
    "it is close to breaking: people of both sides square up, and somebody is told to "
    "leave or else",
)


def stage_of(scene, c: Card) -> str:
    """How far a world trouble has got, in words (`STAGE_WORDS`)."""
    now = int(getattr(scene, "clock_minutes", 0) or 0)
    days = max(0, now - int(c.opened_at or 0)) // (24 * 60)
    top = max(0, min(len(STAGE_WORDS), int(c.clock_max or CLOCK_DEFAULT)) - 1)
    return STAGE_WORDS[min(top, max(int(c.clock or 0), days // STAGE_DAYS))]


def _ambient_fact(c: Card) -> str:
    """A world trouble's own words for it: the earliest fact that says more than the title
    and names a cause rather than a mood (`_pull_one` says why)."""
    title = " ".join(c.title.lower().split()).rstrip(".")
    more = [f for f in c.facts if " ".join(f.lower().split()).rstrip(".") != title]
    return next((f for f in more if not _MOOD_WORD.search(f)), more[0] if more else "")


# The approaches that need the matter's own person standing here to carry it.
_GIVER_CARRIES = frozenset({"overheard", "greets", "asked"})


def _carrier(scene, giver_ref: str):
    """Who can mention somebody else's matter in passing (the `go_between` approach): a
    person standing here who is not the matter's own and did not come with the party —
    somebody of this place, who would have heard. None when nobody is: the field the
    owner tracked a caravan across (2026-10-27) held nobody, and the beat put the matter
    in the player's head instead.

    Not "somebody the player is talking with": `hooks.scene_state` makes a player in
    conversation with anybody else BUSY, and the pull yields, so that carrier could never
    exist (measured by this lane's first test). Not a companion: what a scheme did at the
    market is not something the party's own people know."""
    came = set(getattr(scene, "came_along", ()) or ())
    for a in (getattr(scene, "actors", {}) or {}).values():
        if a.is_pc or a.ref == giver_ref or a.ref in came or not str(a.name or "").strip():
            continue
        if a.has_state("state.hidden") or a.has_state("state.down"):
            continue
        from . import bestiary

        if not bestiary.has_a_people(a):
            continue        # a mite or a gull carries no word of anybody's trouble
        from . import hooks

        if hooks.relationship(scene, a) == hooks.STRANGER:
            # Talk is what you get once talking, never a greeting (owner, playtest
            # 2026-11-23 O4, "MUST FIX"): the lost scholar met under a haunted tower opened
            # with "The folk in Branford speak often of the old mine". Every tradition
            # looked at keeps the greeting its own stage — a mobprog's greet_prog fires on
            # an arrival the mob saw, Emily Short's conversation opens with the NPC noticing
            # the player, PF1e's Gather Information is hours in taverns — and a stranger
            # first meets the player (`planned._first_meeting`). docs/research/
            # 2026-11-25-people-and-arrivals.md.
            continue
        return a
    return None


def _rumour_pull(scene, c: Card, out: dict, player_text: str) -> dict | None:
    """Talk in town reaches the player as somebody's words, at a moment that is free for
    it, or not at all this beat: somebody of this place standing here says it in passing
    (`go_between`, `_carrier`), and never while the player is busy with somebody or in a
    fight (`hooks.scene_state`).

    Playtest 2026-11-16 #67: asking the gardener for a healer, the matter slot wrote
    "Nearby, the local gossip of the city's well-known cellar treasures and the missing
    travelers on the nearby roads hangs in the air like a persistent, unsettling rumor"
    between her question and his answer: nobody said it, and it came at the one moment
    the player had asked about something else. The Alexandrian's rumour tables put talk
    in a person's mouth ("in the general conversation"), and Skyrim's overheard barks
    belong to a speaker; neither has talk hang in the air."""
    from . import hooks
    from gm import interpret as _interpret

    reading = _interpret.reading_of(player_text) if player_text else None
    if reading is not None and reading.get("error"):
        reading = None
    if hooks.scene_state(scene, c, reading) in (hooks.BUSY, hooks.FIGHT, hooks.ASKED):
        return None
    carrier = _carrier(scene, "")
    if carrier is None:
        return None
    out.update(approach="go_between", carrier={"ref": carrier.ref, "name": carrier.name},
               text=out["text"] + f" {carrier.name}, who is here, says it in passing.")
    return out


def _head(c: Card, why, fact: str, stands: str, giver_name: str = "") -> str:
    """The free narrator's line for the matter, by whose it is (`standing`)."""
    quiet = " It has not come up for a while." if "quiet" in why else ""
    if stands == OWN:
        return ("STILL OPEN, NEAREST TO HAND (one matter the engine keeps — a fact to let "
                f"show where it fits, never to resolve for the player): {c.title}"
                + (f" — {fact}" if fact else "") + "." + quiet)
    if stands == SITUATION and ambient(c):
        # Shown as one thing here, never as a mood: the owner, 2026-11-21, "please tell me
        # what is happening that creates this tension instead of the general dilemma".
        # 2026-11-28 (owner card 4): an incident with people at it, never a notice.
        return ("STILL OPEN, NEAREST TO HAND (a trouble of this place, not a task of the "
                "player's — if it fits, show something of it HAPPENING right here, people "
                "of the place at it and how it ends or is left, never a notice or a "
                f"feeling in the air, and never resolve it): {c.title}"
                + (f" — {fact}" if fact else "") + "." + quiet)
    if stands == SITUATION:
        return ("STILL OPEN, NEAREST TO HAND (a matter of the world here, not a task of the "
                "player's — let it show where it fits as something seen or heard, never as "
                f"the player's goal, and never resolve it): {c.title}"
                + (f" — {fact}" if fact else "") + "." + quiet)
    # Somebody else's, put to the player or not: their trouble, never the player's goal.
    # No objective: an objective is the player's to-do list, and "Search the approach for
    # the Coldwood" in front of the narrator came back as the player searching for it.
    whose = f"{giver_name}'s" if giver_name else "somebody else's"
    never = {UNHEARD: "the player has never heard of it",
             HEARD: "the player has only heard of it in passing and has not taken it on"
             }.get(stands, "it was put to the player and they have not taken it on")
    return (f"STILL OPEN, NEAREST TO HAND — {whose} matter, NOT the player's ({never}: "
            "never write it as the player's goal or errand, or as something they keep in "
            f"mind or set out to do): {c.title}.")


def _names_the_pc(scene, fact: str) -> bool:
    """Whether a card's fact names the player's character, by the sheet's own name (any
    word of it, whole words): the player's doing, never the world's matter (#25)."""
    pc = scene.pc() if hasattr(scene, "pc") else None
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z'-]+", str(getattr(pc, "name", "") or ""))
             if len(w) >= 3]
    return any(re.search(rf"\b{re.escape(w)}\b", str(fact or "")) for w in words)


def _pull_one(scene, c: Card, why, *, player_text: str, turn: int, world,
              gate=None) -> dict | None:
    """The pull for one card, or None when it cannot reach the player here.

    A matter that is not the player's own reaches them only through somebody: its own
    person, here, for `overheard`, `greets` and `asked`; a person the player is talking
    with, for `go_between`; a runner, inside a settlement, for `sends_word`. With nobody
    to carry it there is no pull at all — measured on the owner's 0.2.21 save, rows 90
    and 137: the pull fired `go_between` in an empty field, the beat had nobody to put
    the word in the mouth of, and the planned slot put the matter in the player's head
    ("You keep the goal of finding Tanna Ashbourne's lost Coldwood in mind").

    `gate(card, approach, answered)` is the pace (`_gate`), asked before anything is
    recorded on the card; None lets every pull through."""
    raised = _raised(c, scene, player_text)

    def passes(how: str, answered: bool = False) -> bool:
        return gate is None or gate(c, how, answered or raised)

    names = _card_names(c, scene)
    stands = standing(c)
    open_objective = next((str(o.get("text", "")) for o in c.objectives
                           if not o.get("done")), "")
    fact = open_objective or (c.facts[-1] if c.facts else "")
    if stands in (OFFERED, HEARD, UNHEARD):
        fact = ""
    if stands == SITUATION:
        # A matter of the world is never the player's own deed told back. Playtest
        # 2026-11-20 #25, shadow-0141/0144: the watcher's card for the lizard fight ("The
        # Hollow's Toll") ended on "Shadow has collected the essence from the fallen
        # lizard", and the slot told it twice as a matter of the world. A card born in
        # play is a matter only while one of its people is here and up to carry it
        # (Blades' faction clocks are a faction's goal, not a record of the crew's
        # score), and a fact naming the player's character is theirs, not the world's.
        if c.is_(TAG_PLAY) and not any(
                (a := (getattr(scene, "actors", {}) or {}).get(r)) is not None
                and not a.is_down for r in c.people):
            return None
        fact = open_objective or next((f for f in reversed(c.facts)
                                       if not _names_the_pc(scene, f)), "")
        if not fact and c.facts:
            return None
        if ambient(c):
            # The world's own words for it, its earliest fact that says more than the
            # title, never the newest: a tell that hits two loose keys lands on the card
            # (`touch_from_outcomes`), and 7 of the prose-gold's 19 matter slots were a
            # travel tell pasted in as the town's trouble ("You leave Reedsink behind.").
            # And one that names a cause rather than a mood: the slot's ask becomes its
            # answer, and "Tension in Fizspark currently sits at a simmer" handed to it is
            # the owner's sentence half-written. The first fact when every one is a mood.
            fact = _ambient_fact(c)
    since = int(turn) - int(c.mentioned or c.touched or 0)
    out = {"id": c.id, "title": c.title, "kind": c.kind, "fact": fact,
           "keys": identity_keys(c, names), "people": names, "since": since,
           "urgent": "urgent" in why and stands == OWN, "why": why, "standing": stands,
           "text": _head(c, why, fact, stands)}
    if ambient(c):
        out.update(ambient=True, shown=list(c.shown), stage=stage_of(scene, c))
    from . import hooks
    from . import residency

    mine = stands in (OWN, SITUATION)
    # A matter of the world is the settlement's, seen or heard in its streets; under them
    # nobody is there to have heard it. Playtest 2026-11-17 #35: in a dungeon cell the
    # page read "The heavy, oppressive silence of the underground feels weighted by the
    # whispered rumors of the bribes and backroom deals … fueling the rivalry between the
    # local lords" — a town strain with nobody to say it, pasted into a cell.
    if stands == SITUATION:
        from . import places as places_mod

        if places_mod.setting_of(str(getattr(scene, "at", "") or "")) == "under":
            return None
    if c.is_(TAG_RUMOUR):
        got = _rumour_pull(scene, c, out, player_text)
        return got if got is not None and passes("go_between") else None
    giver = hooks.giver_of(scene, c)
    if giver is None:
        return out if mine and passes("") else None
    # The player's words, as the interpreter read them this turn — a cache lookup, the
    # reading already made for the plan (gm/interpret.py). Imported here: rules reads gm
    # only inside a function (the precedent is `Engine`'s own reading of it).
    from gm import interpret as _interpret

    reading = _interpret.reading_of(player_text) if player_text else None
    if reading is not None and reading.get("error"):
        reading = None
    world = residency._world(world)
    ing = hooks.ingredients(c, scene, world, reading)
    state = hooks.scene_state(scene, c, reading)
    if state == hooks.ELSEWHERE and not ing["hook"]:
        # A situation whose person is not here, and who wants nothing of the player:
        # nobody to send word or to mention them. The matter alone, as it always was.
        return out if mine and passes("") else None
    how = hooks.approach(ing["to_player"]["relationship"], state, c, turn=turn,
                         rest=REST_TURNS)
    if not how:
        return out if mine and passes("") else None
    here = getattr(scene, "actors", {}) or {}
    giver_here = giver.ref in here and not giver.has_state("state.hidden")
    carrier = None
    if how in _GIVER_CARRIES and not giver_here and not mine:
        # "asked" when the player went looking for the giver by name and they are not
        # here: nobody stands here to answer.
        return None
    if how == "go_between":
        carrier = _carrier(scene, giver.ref)
        if carrier is None and not mine:
            return None
    if how == "sends_word" and not mine:
        from . import places as places_mod

        if places_mod.setting_of(str(getattr(scene, "at", "") or "")) != "in":
            return None     # no runner finds the player out on open ground
    # Asked, this turn: the player's words turned to the giver. "Asked" from a conversation
    # that merely stays open is not the player asking — his Glowvine errand was put to him
    # by Maren on three of four waits for somebody else (audit 2026-11-27 §4).
    turned = how == "asked" and any(hooks.resolve_target(scene, None, t) == giver.ref
                                    for _a, t in hooks.targets(reading))
    if not passes(how, turned):
        return None
    if not mine:
        out["text"] = _head(c, why, fact, stands, ing["giver"].get("name", ""))
    first = not c.approaches and how != "waits"
    out.update({
        "approach": how, "yielded": state == hooks.BUSY,
        "giver": dict(ing["giver"]), "to_player": dict(ing["to_player"]),
        "offer": ing["offer"], "motive": ing["motive"], "doing": ing["doing"],
        "withholds": ing["withholds"] if how == "asked" else "",
        "text": hooks.render(ing, how, head=out["text"], first=first,
                             carrier=getattr(carrier, "name", "")),
    })
    if carrier is not None:
        out["carrier"] = {"ref": carrier.ref, "name": carrier.name}
    if out["yielded"]:
        # A pull that has yielded asks nothing of the beat: the urgency check
        # (`narration.review`) must not then demand the matter be carried.
        out["urgent"] = False
    if how != "waits":
        # The card remembers how it reached the player, for the next choice and the rest.
        c.approaches = (list(c.approaches) + [{"turn": int(turn), "approach": how}]
                        )[-APPROACHES_KEPT:]
        _store(scene, c)
    return out


def note_mentions(scene, text: str, turn: int = 0) -> list[str]:
    """Which live cards this beat carried, marked `mentioned` — the write-back.

    A card is carried when the prose names one of its people or two of its IDENTITY
    words (`identity_keys`); one word is a coincidence ("salt" in a market), and two
    of the loose fact-keys was no bar at all — measured, fifteen cards "carried" by one
    beat about winged and flightless folk. Speech counts: a character talking about the
    matter is the matter coming up.
    """
    cards = load(scene)
    if not cards or not text:
        return []
    low = " ".join(str(text).split()).lower()
    carried: list[str] = []
    for c in cards:
        if not c.live:
            continue
        names = _card_names(c, scene)
        if _names_in(names, low) or _identity_hits(identity_keys(c, names), low) >= 2:
            c.mentioned = int(turn)
            carried.append(c.title)
    if carried:
        save(scene, cards)
    return carried


def from_world(world, place_id: str = "") -> list[Card]:
    """The cards a world ships with: the ones its author wrote (`play.cards`, the
    contract in docs/campaign-format.md — World Bible does not write them yet), and
    the ones every export already implies — a settlement's own strain, and each
    unwritten hook as the GM's secret card. Nothing invented: every fact is the
    export's own sentence."""
    out: list[Card] = []
    play = getattr(world, "play", None) or {}
    for i, raw in enumerate(play.get("cards") or []):
        if not isinstance(raw, dict) or not str(raw.get("title", "")).strip():
            continue
        facts = [str(f) for f in raw.get("facts") or [] if str(f).strip()]
        cid = str(raw.get("id") or f"world-{i + 1}")
        tags = tuple(str(t) for t in raw.get("tags") or ()) or ()
        if not any(states.matches(t, "situation") for t in tags):
            tags = (TAG_WORLD,) + tags
        out.append(Card(
            id=cid, title=_world_title(world, cid, str(raw["title"]), facts),
            facts=facts[:FACT_CAP],
            keys=[str(k).lower() for k in raw.get("keys") or []] or keys_from(raw["title"], *facts),
            tags=tags, people=[str(p) for p in raw.get("people") or []],
            place=str(raw.get("place") or ""), stage="open",
            clock_max=int(raw.get("clock", CLOCK_DEFAULT) or CLOCK_DEFAULT),
            origin=f"world:{cid}", secret=bool(raw.get("secret", False)),
            always_on=bool(raw.get("always_on", False)),
        ))
    # The starting settlement's strain, from its own facts: "tensions between Vyrakon
    # and Oorvieth's city government" — border control and taxation. Public knowledge
    # in the place, so a visible card.
    town = _entity_for(world, place_id)
    if town is not None:
        strain = _fact(town, ("Tension", "Conflict", "Volatility"))
        cause = _fact(town, ("Cause", "Status"))
        if strain:
            facts = [_sentence(strain)] + ([_sentence(cause)] if cause else [])
            out.append(Card(
                id=f"strain-{town.id}", title=f"What is wrong in {town.name}",
                facts=facts, keys=keys_from(town.name, *facts),
                tags=(TAG_STRAIN, TAG_WORLD), place=place_id, stage="open",
                clock_max=6, origin=f"world:{town.id}",
            ))
    for u in getattr(world, "unwritten", None) or []:
        if not isinstance(u, dict):
            continue
        name = str(u.get("name") or "").strip()
        why = str(u.get("why") or u.get("text") or u.get("hook") or "").strip()
        if not (name and why):
            continue
        out.append(Card(
            id=f"hook-{re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')}",
            title=name, facts=[_sentence(why)], keys=keys_from(name, why),
            tags=(TAG_HOOK, TAG_WORLD), stage="open", clock_max=6,
            origin=f"world:{u.get('id') or name}", secret=True,
        ))
    return out


def _world_title(world, cid: str, title: str, facts) -> str:
    """A world card's title, never a sentence cut off in the middle.

    Playtest 2026-11-16 #27: the award read "…for moving a matter along: A fraternal
    organization of skilled salt harvesters and refiners, bound by" — World Bible's
    faction card is titled with its description's first seventy characters, cut mid-
    sentence, the whole sentence being the card's first fact. A title that is a cut
    prefix of one of its own facts is replaced by the faction's name when the card is a
    faction's (its id is the name's slug, `-secret` for the second card), else ended with
    an ellipsis. World Bible ask 27 asks for the name as the title."""
    title = " ".join(title.split())
    whole = [" ".join(f.split()).rstrip(".!?") for f in facts or ()]
    cut = any(len(f) > len(title) and f.startswith(title) for f in whole)         and not title.endswith((".", "!", "?"))
    if not cut:
        return title[:80]
    base = re.sub(r"-secret$", "", cid)
    for f in getattr(world, "factions", None) or []:
        name = str((f.get("name") if isinstance(f, dict) else getattr(f, "name", "")) or "")
        if name and re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") == base:
            return name if base == cid else f"What {name} wants"
    return title[:80].rstrip(" ,;:") + "…"


def _entity_for(world, place_id: str):
    entities = getattr(world, "entities", None) or {}
    eid = str(place_id or "").split("~", 1)[0]
    if eid in entities:
        return entities[eid]
    return None


def _fact(entity, keys) -> str:
    for k in keys:
        v = (entity.fact(k, "") or "").strip() if hasattr(entity, "fact") else ""
        if v:
            return v
    return ""


def _sentence(text: str) -> str:
    text = " ".join(str(text or "").split()).rstrip(" .;,")
    return text[:1].upper() + text[1:] + "." if text else ""


# --- what an errand needs, and where in the world it is had ------------------------------
#
# Playtest item 25 (the owner's saves, 2026-10-03): the opening card "Find a bed you can
# pay for" was pulled six times — overheard, then asked ×5 — and never moved. Nothing put
# a bed within reach: the town HAD a tavern (three people stood in it) and the card never
# said so. The watcher's one proposal for it, "The man's hostility has been replaced by a
# weary curiosity as he considers the offer of work", was refused as "not about this
# card", and the player — with an empty purse — drifted into a dock job with the bed
# forgotten.
#
# What the traditions do (docs/rules-and-opening-2026-10-03.md): Bethesda's objectives
# name their target and complete on their own stage; Dungeon World's GM "offers an
# opportunity" and points at the thing; Blades' clocks are "about the obstacle, not the
# method". So an errand that names a need gets three things, all read by code:
#   - its need's words as keys (`_keys_of`), so talk about a bed is about the card;
#   - the place in this settlement that meets it, from the world's own place set, put
#     on the card as a fact — the way to satisfy it, within reach;
#   - progress from what the engine can see: the player asking after it, the player
#     asking for paid work while they cannot pay for it, arriving where it is had, and
#     a night slept there, which settles it.
# Only lodging is wired: it is the measured case. The table is the shape for more.

NEED_LODGING = "lodging"
# Read off the errand's own words. "find a bed you can pay for", "hear where a stranger
# can sleep tonight", "a bed for the night".
_NEED_CUES = {NEED_LODGING: re.compile(r"\b(?:bed|beds|sleep|lodging|lodgings)\b", re.I)}
# The words that are about the need, as keys. Not "room": "the room is working hard at
# not having noticed" is the same opening card's own fact, and every tavern beat has one.
NEED_KEYS = {NEED_LODGING: ("bed", "beds", "lodging", "lodgings", "inn", "innkeeper")}
# The player asking after it. "room" only in the phrases that mean a room to sleep in.
_ASKS_AFTER = {NEED_LODGING: re.compile(
    r"\b(?:beds?|lodgings?|an inn|the inn|innkeeper|somewhere to sleep|a place to sleep|"
    r"place to stay|somewhere to stay|rooms? for the night|rent (?:a|the) room|"
    r"a room to (?:rent|let)|rooms? to (?:rent|let))\b", re.I)}
# An errand that says it has to be paid for: earning the money is then part of it.
_PAYS_ITS_WAY = re.compile(r"\b(?:pay|paid|afford|purse|money|coin)\b", re.I)
# Asking for paid work, or for coin. "Is there anything I can do for some coin?" and
# "…to earn some coin?" are the two lines on the save that the card never heard.
_ASKS_FOR_WORK = re.compile(
    r"\b(?:for (?:some )?coin|earn(?:ing)? (?:some )?(?:coin|money)|paid work|"
    r"work for (?:coin|pay|money)|any work|a job|need(?:s)? (?:a )?hand|"
    r"(?:who|anyone|anybody) (?:is )?hiring|hire me)\b", re.I)
# The words a fact uses about earning, for the watcher's about-test on such an errand.
MEANS_KEYS = ("coin", "coins", "work", "wage", "wages", "earn", "paid", "hire", "job")
# What a bed costs, in copper, when the world says nothing: the Core Rulebook's "Inn stay
# (common)", 5 sp — "a place on a raised, heated floor and the use of a blanket and a
# pillow". (Poor, 2 sp, is "a place on the floor near the hearth", which is not a bed.)
# A world that exports its own room prices replaces this (docs/from-world-bible.md).
# The figure lives with the door that charges it (`rules/lodging.py`, 2026-10-16), so the
# card's "can you pay for it" and the rest's bill can never quote two prices.
from .lodging import DEFAULT_STAY as _STAY, STAY_CP as _STAY_CP  # noqa: E402

BED_PRICE_CP = _STAY_CP[_STAY]


def need_of(card: Card) -> str:
    """What this errand needs — "lodging" — or "" for anything else. An errand card
    only; read off its title and its first fact, which is the errand sentence."""
    if not card.is_(TAG_ERRAND):
        return ""
    said = " ".join([card.title] + list(card.facts[:1]))
    return next((n for n, cue in _NEED_CUES.items() if cue.search(said)), "")


def pays_its_way(card: Card) -> bool:
    """Whether the errand says the need must be paid for."""
    return bool(_PAYS_ITS_WAY.search(" ".join([card.title] + list(card.facts[:1]))))


def cannot_pay(scene, price_cp: int = BED_PRICE_CP) -> bool:
    """The player's purse holds less than the price."""
    from . import goods

    pc = scene.pc() if hasattr(scene, "pc") else None
    return pc is not None and goods.in_copper(getattr(pc, "purse", None) or {}) < price_cp


def where_met(need: str, places, at: str = ""):
    """The place among `places` that meets this need, or None. Lodging is the
    settlement table's own `lodging` slot (`schemes.PLACE_KINDS`: the tavern, the
    inn), or a place founded with one of those kinds. The one the party stands in
    first, so a card never sends the player to the tavern from inside the inn."""
    if need != NEED_LODGING:
        return None
    from . import places as places_mod
    from . import schemes

    labels = tuple(schemes.PLACE_KINDS.get("lodging") or ())
    kinds = {lbl.removeprefix("the ") for lbl in labels}
    fits = [p for p in places or ()
            if " ".join(str(getattr(p, "name", "")).lower().split()) in labels
            or places_mod.kind_named(getattr(p, "kind", "") or "") in kinds]
    here = [p for p in fits if getattr(p, "id", "") == at]
    return (here or fits or [None])[0]


def _met_fact(place, at: str) -> str:
    """"Beds are let at the tavern." — or, standing in it, who lets them."""
    from . import places as places_mod

    if getattr(place, "id", "") == at:
        keeper, _words = places_mod.keeper_of(getattr(place, "name", ""))
        return f"Beds are let here{', by ' + keeper if keeper else ''}."
    return f"Beds are let at {getattr(place, 'name', 'the inn')}."


def about(card: Card, fact: str, scene=None) -> bool:
    """Whether a proposed fact is about this card: one of its keys, one of its people,
    or one of its identity words — and, for an errand that has to be paid for while the
    player cannot pay, the earning of the money. The watcher's test (`gm/watcher.py`);
    one place, so the rule is not copied there."""
    names = _card_names(card, scene) if scene is not None else []
    if (_hits(card, fact) >= 1 or _names_in(names, fact)
            or _identity_hits(identity_keys(card, names), fact) >= 1):
        return True
    return bool(scene is not None and need_of(card) and pays_its_way(card)
                and cannot_pay(scene) and _identity_hits(MEANS_KEYS, fact) >= 1)


def ground_the_errand(scene, places, turn: int = 0) -> str:
    """Put the place that meets the errand's need on its card, once, without a tick.
    Returns the fact added, or ""."""
    card = next((c for c in load(scene) if c.live and need_of(c)), None)
    if card is None:
        return ""
    at = str(getattr(scene, "at", "") or "")
    place = where_met(need_of(card), places, at)
    if place is None:
        return ""
    fact = _met_fact(place, at)
    if fact in card.facts or any(f.startswith("Beds are let") for f in card.facts):
        return ""
    card.facts = (card.facts + [fact])[-FACT_CAP:]
    _store(scene, card)
    return fact


def errand_progress(scene, places, *, player_text: str = "", outcomes=(),
                    turn: int = 0) -> list[str]:
    """Move an errand with a need on what the engine can see this turn. Returns the
    facts added (the turn log records them).

    Each step lands once (a fact already on the card is not ticked again — asking five
    times is not five steps): asked after it; asked for paid work while unable to pay
    for it (the errand says "you can pay for", and the purse is empty — on the save it
    was `{}` from the first turn); arrived where it is had. A night's `rest` resolved
    where it is had settles the card. Never the model's say-so: these are the player's
    words, the purse, `scene.at` and an outcome's op."""
    card = next((c for c in load(scene) if c.live and need_of(c)), None)
    if card is None:
        return []
    need = need_of(card)
    at = str(getattr(scene, "at", "") or "")
    place = where_met(need, places, at)
    added: list[str] = []
    grounded = ground_the_errand(scene, places, turn=turn)
    if grounded:
        added.append(grounded)

    def step(fact: str) -> None:
        live = find(scene, card.id)
        if live is None or not live.live or fact in live.facts:
            return
        touch(scene, card.id, fact, turn=turn, tick=True)
        added.append(fact)

    text = " ".join(str(player_text or "").split())
    if text and _ASKS_AFTER[need].search(text):
        step("You have asked after a bed for the night.")
    if (text and pays_its_way(card) and cannot_pay(scene)
            and _ASKS_FOR_WORK.search(text)):
        step("With nothing in your purse, you have asked after work to pay for a bed.")
    if place is not None and getattr(place, "id", "") == at:
        step(f"You have found {getattr(place, 'name', 'somewhere')}, where beds are let.")
        # The engine's own night: a `rest` that ran ("… rests for 8 hours."), not one
        # refused mid-conversation (`Engine._op_rest`).
        slept = any(str(getattr(o, "op", "")) == "rest"
                    and str(getattr(o, "status", "") or "") != "refused"
                    and " rests for " in str(getattr(o, "tell", ""))
                    for o in outcomes or ())
        if slept:
            fact = f"You have slept in a bed at {getattr(place, 'name', 'the inn')}."
            live = find(scene, card.id)
            if live is not None and live.live:
                live.facts = (live.facts + [fact])[-FACT_CAP:]
                _store(scene, live)
                resolve(scene, card.id, turn=turn)
                added.append(fact)
    return added
