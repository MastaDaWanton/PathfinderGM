"""Checking the prose itself.

Narration is the surface the whole app is judged by, and the failures in it turned out to
be as systematic as the mechanical ones — which means they can be detected rather than
asked about. Measured across the play sessions in this repo's history:

  * **The examples were being copied verbatim.** "Two of them, come round the corner of
    the wall with saps out" — a sentence from `prompts.EXAMPLES` — appeared word for word
    in four separate turns. The demonstrations that teach the model the *shape* of a
    reply were teaching it the words too.
  * **The player's character kept slipping into third person.** "Kesst Vayr easily
    sidesteps the blow", "The blow catches Kesst Vayr on the jaw and sends *him*
    stumbling" — in narration addressed to "you", about a character the sheet never gave
    a pronoun for, so the model guessed and guessed inconsistently.
  * **Names arrived from nowhere.** The World Bible lesson, in its natural habitat: given
    freedom a model invents a person or a place and then treats it as settled fact.

Everything here returns findings for a targeted repair. Nothing rewrites prose on its own
except the person slips, where the substitution is unambiguous.
"""
from __future__ import annotations

import re
import statistics
from collections import Counter
from dataclasses import dataclass, field

from . import speech
from rules import words as english

# Six words is long enough that sharing one is copying rather than coincidence, and short
# enough to catch a lifted clause rather than only a whole sentence.
ECHO_LENGTH = 6

_WORD = re.compile(r"[a-z']+")
# Where the speech is: `gm/speech.py`, the one scanner every pass here reads. The
# rule that lived here capped a quotation at 300 then 1,200 characters, opened on
# a curly single quote and closed only on a double one — see that module.
# A sentence. A title's full stop does not end one ("Dr. Varn"), a run of terminators is
# one end ("..." and "?!" were each split into empty sentences), and the closing quote
# stays with the sentence it closes — left at the front of the next one, "' The merchant
# nods" read as speech opening (2026-09-25).
#
# Nor does a name's initial, when the sentence plainly goes on: a lone capital's stop
# followed by a lowercase word or by "'s" ("Mira H. to his execution", "Mira H.'s neck").
# Measured on the rerun of 2026-11-05: the tells check split "…your promise to accompany
# Mira H. to his execution." at the initial, cut the first half and left the page opening
# on "to his execution." (gallows, runs 1 and 4); and the example-cast pass, rejoining
# "Mira H.'" and "s neck", shipped "around you' s neck". A capital after the stop still
# ends the sentence ("hits Mira H. Then"), as `destutter` and `pc_to_second_person` read
# it. Told by the shape of the text, never by a name.
_SENTENCE = re.compile(
    r"(?:\b(?:Mr|Mrs|Ms|Dr|St|Mt|Capt|Sgt|Lt|Col|Prof)\.|\b[A-Z]\.(?=['’]s\b|\s+[a-z])"
    r"|[^.!?])+"
    r"(?:[.!?]+[\"'”’]?)?")

# Capitalised words that are not names.
# The nouns a place is named with. A capitalised token beside one of these — "the
# Weaver's Rest", "Salt Market", "Harrow Bridge" — is somewhere, not somebody, and the
# un-namer must leave it be: measured at the table, 2026-09-06, "The Weaver's Rest is a
# place for those seeking rest" shipped as "The Weaver's the stranger is a place…", and
# the cast ledger then booked "Weaver's the stranger" as a person.
#
# Only the nouns that are never a surname. "Vale", "Hill", "Wood", "Bank", "Reach",
# "Ford", "Moor" are all people's names in this app's own tests ("Serath Vale"), and a
# list that held them turned a person into a place.
PLACE_NOUNS = frozenset({
    "rest", "inn", "tavern", "alehouse", "market", "square", "street", "lane", "road",
    "row", "gate", "gatehouse", "bridge", "district", "quarter", "ward", "hall",
    "yard", "bazaar", "temple", "shrine", "tower", "keep", "crossing", "wharf", "dock",
    "docks", "quay", "stairs", "landing", "chapel", "abbey", "guildhall", "exchange",
    "cellars", "plaza", "arcade", "colonnade",
    # 2026-09-30, item 11: "the Great Cathedral" (the 2026-09-25 recording) and "the
    # Velvet Veil" (Dace's save) were each half un-named. Neither word is a surname.
    "cathedral", "veil",
})

_NOT_A_NAME = {
    "the", "a", "an", "and", "but", "or", "so", "if", "when", "while", "as", "at", "in",
    "on", "of", "for", "from", "to", "with", "without", "into", "onto", "over", "under",
    "behind", "before", "after", "above", "below", "beside", "between", "through",
    "you", "your", "yours", "he", "she", "it", "they", "him", "her", "them", "his",
    "hers", "its", "their", "there", "here", "this", "that", "these", "those", "what",
    "who", "whom", "why", "how", "then", "than", "now", "not", "no", "yes", "one", "two",
    "three", "someone", "something", "nothing", "nobody", "anyone", "everyone",
    "i", "we", "us", "our", "my", "me", "mine",
    # Days, and the handful of common capitalised nouns that show up in rules prose.
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "ac", "hp", "dc", "cr", "cmb", "cmd", "gm",
}


@dataclass
class Finding:
    kind: str
    detail: str
    fix_hint: str = ""
    # How bad it is, not just that it is. A repair that removed twenty of twenty-one
    # borrowed phrases used to be thrown away, because one echo finding before and one
    # echo finding after is not "fewer findings" — measured on a model that reproduces
    # whole example paragraphs, where every repair was discarded and the plagiarism kept.
    weight: int = 1
    # The sentences the finding flags, as they stand on the page, so a repair edits only
    # them and the registry can drop a finding a heavier one already covers
    # (gm/checks, docs/fix-interfaces.md §2.1). Empty for the review's whole-beat kinds.
    sentences: tuple[str, ...] = ()
    # One closed yes-or-no question per flagged sentence (aligned with `sentences`), for a
    # finding whose sentence may be CUT when the rewrite fails: the second read
    # (`beat_verify.ask`) is asked it first, and only a yes costs the sentence. The
    # finder here is English regex; the model reads, and code then cuts.
    questions: tuple[str, ...] = ()


@dataclass
class Review:
    findings: list[Finding] = field(default_factory=list)
    text: str = ""

    @property
    def ok(self) -> bool:
        return not self.findings

    @property
    def score(self) -> int:
        """Total badness. What a repair has to reduce to be worth keeping."""
        return sum(f.weight for f in self.findings)

    def complaint(self) -> str:
        return " ".join(f.fix_hint or f.detail for f in self.findings)

    def as_log(self) -> list[str]:
        return [f"{f.kind}: {f.detail}" for f in self.findings]


def _words(text: str) -> list[str]:
    return _WORD.findall((text or "").lower())


def _ngrams(text: str, n: int = ECHO_LENGTH) -> set[tuple]:
    w = _words(text)
    return {tuple(w[i:i + n]) for i in range(max(0, len(w) - n + 1))}


def build_echo_index(*sources: str) -> set[tuple]:
    """The phrases the GM must not simply repeat back."""
    out: set[tuple] = set()
    for s in sources:
        out |= _ngrams(s)
    return out


# A placeholder an example carries until the prompt fills it: `{Current Enemy}`,
# `{Companion}`, `{Other}`. The index splits a passage at each one instead of filling it,
# because the narrator was shown it filled with whoever is really there — "the figure",
# "Ragnar" — and an index filled with "stranger" holds windows across the slot that no
# real copy contains.
_PLACEHOLDER = re.compile(r"\{[^{}]*\}")
_DEMO_INDEX: set[tuple] | None = None


def demonstration_index(extra=()) -> set[tuple]:
    """Every six-word run of every worked reply a narrator is shown
    (`prompts.demonstrations`), speaker tags lifted and split at the placeholders; and of
    `extra`, the passages shown this beat on top of the fixed sets (the owner's intimate
    passages, read fresh from their file each beat). The fixed part is built once."""
    global _DEMO_INDEX
    if _DEMO_INDEX is None:
        from . import prompts

        built: set[tuple] = set()
        for _name, passage in prompts.demonstrations():
            for part in _PLACEHOLDER.split(speech.lift(passage)[0]):
                built |= _ngrams(part)
        _DEMO_INDEX = built
    if not extra:
        return _DEMO_INDEX
    out = set(_DEMO_INDEX)
    for passage in extra:
        out |= _ngrams(speech.lift(str(passage or ""))[0])
    return out


# How many six-word runs one sentence must share with the demonstrations before it is a
# copy and not a coincidence: three, which is eight words running. Measured 2026-10-16
# over 5,910 recorded beats (tests/replay and every scratchpad save and audit): every
# sentence sharing ONE or TWO runs was stock English — "He does not look up from the…",
# "…would you? What do you do?", "What is the first thing you do?" — and every one sharing
# THREE or more was lifted: "He is faster over the open floor than he was in the press",
# "You break contact and the window is four running steps away…" (6 to 10+ runs). The
# opening's own copy check reached the same line from the other side
# (`play.opening_prose.COPIED_RUNS`): a six-word match on stock English is a coincidence.
COPIED_RUNS = 3


def copied_sentences(text: str, index: set[tuple] | None = None) -> list[str]:
    """The sentences of `text`, as written on the page, that are copied from the
    demonstrations: each shares `COPIED_RUNS` or more six-word runs with `index` (by
    default `demonstration_index()`). A set comparison of the page with text the app
    itself wrote — never a reading of what the prose means."""
    index = demonstration_index() if index is None else index
    if not text or not index:
        return []
    out = []
    for m in _SENTENCE.finditer(str(text)):
        written = m.group(0).strip()
        if written and len(_ngrams(speech.lift(written)[0]) & index) >= COPIED_RUNS:
            out.append(written)
    return out


# --- numbers never reach the page -----------------------------------------------------------
#
# Measured live 2026-10-17 (integration branch, free narrator, gemma-4-12B): the tell was
# "Kesst Vayr hits the one behind the bar with the dagger for 5 piercing.", the blow pass
# (`GMAgent._show_blows`) handed that line to the model as the deed to write, and the beat
# shipped "You drive your dagger into the man behind the bar, piercing his flesh for 5
# damage." `play.views.plain_tell` takes off a tell's roll arithmetic but keeps a damage
# amount (the narrator-down fallback shows the player's own damage on purpose); a line
# written INTO prose must carry neither.

# A tell's roll arithmetic, as `plain_tell` reads it: "(9 against AC 15)", "(4, non-lethal
# now 4)", and a margin " by 7".
_PAREN_NUMBERS = re.compile(r"\s*\((?=[^)]*\d)[^()]*(?:\([^()]*\)[^()]*)*\)")
_MARGIN = re.compile(r"\s+by \d+(?=[.,:;]|\s|$)")
# The damage amount in the engine's own phrasing: "for 5 piercing", "for 1 non-lethal
# bludgeoning", "for 6 fire damage". Engine text, fixed format — not the page's English.
# Never a price: "buys the lantern for 2 sp" lost its price to this ("sp" is a word of
# [a-z]), found 2026-11-02 when the tells check (gm/beat_verify.py `tell_premises`) read
# its premises through `page_line` — a sum the page may and should say ("A price, a count,
# a line of speech are left", `strip_turn_numbers`), taken off the line meant to tell it.
_AMOUNT = re.compile(r"\s+for \d+(?!\s+(?:[A-Z][\w'-]*\s+)?(?:cp|sp|gp|pp|copper|silver|gold"
                     r"|platinum)\b)"
                     # Three words deep: a blow of two types is "for 15 bludgeoning and
                     # piercing", which two left on the line (playtest 2026-11-23 #18).
                     r"(?:\s+(?:non-?lethal|points? of))?(?:\s+[a-z][a-z-]*){0,3}?"
                     r"(?=\s*(?:[.,;:!?]|\(|$))")
# The miss chance's rule clause in the engine's own phrasing (`Engine._attack`: "<who> finds
# nothing there — <why>, <n>% miss chance (<roll>)."): the percentage is a number and the
# clause is the rule printed. Live, 2026-10-27 (docs/ally-swings.md): the blow-shown repair
# was handed "You find nothing there — dim light, 20% miss chance.", wrote it back word for
# word, and it opened the player's beat.
_MISS_CHANCE = re.compile(r"\s*[—–-]+\s*[^—–.,]+,\s*\d+% miss chance")


def page_line(tell: str) -> str:
    """An engine line made fit to stand in prose: no roll arithmetic, no damage amount and
    no miss chance. "Kesst Vayr hits the one behind the bar with the dagger for 5 piercing."
    -> "Kesst Vayr hits the one behind the bar with the dagger." Every backstop that writes
    the engine's own line onto a narrated beat writes this."""
    text = _PAREN_NUMBERS.sub("", str(tell or ""))
    text = _MISS_CHANCE.sub("", text)
    text = _MARGIN.sub("", text)
    text = _AMOUNT.sub("", text)
    return " ".join(text.split())


def _field(o, key: str, default=None):
    return o.get(key, default) if isinstance(o, dict) else getattr(o, key, default)


def turn_numbers(outcomes) -> dict[str, set[str]]:
    """{number: the words that follow it in its tell} for every number this turn's
    outcomes carry as a roll or a damage amount — read from the outcome RECORDS (roll
    faces, totals, modifiers, the DC, the margin, a damage effect's amount), never from the
    page. Prices and counts are not here, so a sale's "12 sp" is never touched."""
    nums: dict[str, set[str]] = {}

    def add(v):
        if isinstance(v, bool) or v is None:
            return
        try:
            n = int(v)
        except (TypeError, ValueError):
            return
        if n >= 0:
            nums.setdefault(str(n), set())

    for o in outcomes or ():
        for r in _field(o, "rolls") or ():
            if isinstance(r, dict):
                add(r.get("total"))
                add(r.get("natural"))
                for f in r.get("faces") or ():
                    add(f)
        dc = _field(o, "dc")
        add(dc.get("value") if isinstance(dc, dict) else dc)
        add(_field(o, "margin"))
        for e in _field(o, "effects") or ():
            if isinstance(e, dict) and e.get("kind") in ("damage", "heal", "ability_damage"):
                add(e.get("amount"))
        # The words after each such number in the tell: its unit ("piercing",
        # "non-lethal bludgeoning") as the engine wrote it.
        tell = str(_field(o, "tell") or "")
        # A pair of types, "15 bludgeoning and piercing", is read with its "and", which is
        # kept out of the units (the page's own "and" after an amount is not one) and
        # joined back only between two of them (`found`, below). Read two words deep,
        # "for 15 bludgeoning and" came out of "landing a blow for 15 bludgeoning and
        # piercing damage" and left "landing a blow piercing damage" (playtest 2026-11-23
        # #18).
        for m in re.finditer(r"\b(\d+)(\s+[a-z][a-z-]*(?:\s+and\s+[a-z][a-z-]*"
                             r"|\s+[a-z][a-z-]*)?)", tell):
            if m.group(1) in nums:
                nums[m.group(1)] |= set(m.group(2).lower().split()) - {"and"}
    return nums


# The nouns a page wraps a number in, whatever the tell said: "for 5 damage", "5 points of
# damage", "6 hit points". A closed list of units, read only around a number the engine
# rolled; it never decides whether a sentence is about anything.
_UNITS = frozenset({"damage", "points", "point", "of", "hit", "hp", "health", "wounds"})
# Only prepositions: the phrase they open can go and the sentence still stands ("piercing
# his flesh for 5 damage" -> "piercing his flesh"). A number that is a verb's object ("he
# takes 5 points of damage") cannot be lifted out of its sentence, so that sentence is cut.
_LEAD = r"(?:,\s*)?\b(?:for|by|of|against|at|with|to)\s+(?:(?:AC|DC)\s+)?"


def strip_turn_numbers(text: str, outcomes) -> tuple[str, list[str]]:
    """The page with every number this turn rolled or dealt taken off, with the words the
    engine wraps it in; returns (text, the phrases removed). Narration only — a line of
    speech is the speaker's ("I'll give you 5 for it"). The final guard every door's groom
    runs: a backstop or a rewrite that forgot `page_line` cannot put "for 5 damage" on the
    page. Numbers the engine did not roll this turn (a price, "the 3 men") are left."""
    from rules import intents as intents_mod

    nums = turn_numbers(outcomes)
    if not nums or not re.search(r"\d", text or ""):
        return text, []
    removed: list[str] = []
    # A sum this turn's tells state is a price or a wage, never a roll, even when a die
    # happened to show the same number: "for 2 gold" stays on a turn whose haggle rolled a
    # 2. One reader for both guards (`intents.sums_told`), so the money row and this strip
    # cannot disagree about a sum (the 0.2.22 release check).
    told = intents_mod.sums_told(outcomes)

    def _sparing(blank: str) -> str:
        if not told:
            return blank
        for m in intents_mod.PAGE_SUM.finditer(blank):
            if intents_mod.sum_key(m.group(1), m.group(2)) in told:
                blank = blank[:m.start()] + " " * (m.end() - m.start()) + blank[m.end():]
        return blank

    def found(blank: str) -> tuple[list[tuple[int, int]], list[int]]:
        """(lifted spans, starts of numbers that cannot be lifted)."""
        blank = _sparing(blank)
        spans: list[tuple[int, int]] = []
        stuck: list[int] = []
        for n, units in nums.items():
            words = sorted(units | _UNITS, key=len, reverse=True)
            unit = (r"(?:\s+(?:and\s+)?(?:non-?lethal|"
                    + "|".join(re.escape(w) for w in words) + r"))")
            # Wrapped as the engine wraps it — a lead word before ("for 5", "against AC
            # 15") or a unit after ("5 damage") — never a bare digit: "the 3 men" is the
            # page's own.
            bare = r"\b" + n + r"\b"
            for m in re.finditer(f"{_LEAD}{bare}{unit}*", blank):
                spans.append(m.span())
            for m in re.finditer(f"{bare}{unit}+", blank):
                if not any(a <= m.start() < b for a, b in spans):
                    stuck.append(m.start())
        return spans, stuck

    _spans, stuck = found(speech.blanked(text))
    if stuck:
        # The sentences a number cannot be lifted out of go whole.
        blank = speech.blanked(text)
        gone = [text[m.start():m.end()].strip() for m in _SENTENCE.finditer(blank)
                if any(m.start() <= at < m.end() for at in stuck)]
        if gone:
            removed += gone
            text = _cut_sentences(text, gone)
    spans, _stuck = found(speech.blanked(text))
    if not spans:
        return text, removed
    merged: list[list[int]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out = text
    lifted = []
    for a, b in reversed(merged):
        lifted.append(text[a:b].strip(" ,"))
        out = out[:a] + out[b:]
    removed += reversed(lifted)
    out = re.sub(r"\s+([.,;:!?])", r"\1", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip(), removed


def without_sentences(text: str, sentences) -> str:
    """`text` with each of `sentences` taken out (first occurrence), spaces tidied."""
    for s in sentences or ():
        text = text.replace(s, " ", 1)
    return re.sub(r"\s{2,}", " ", text or "").strip()


def unquoted(text: str) -> str:
    """The narration with spoken dialogue removed.

    An NPC may perfectly well say the player's name out loud; the narrator may not use it
    to describe them.
    """
    return speech.unquoted(text or "")


# A turn shorter than this is not a scene. Measured: with the old prompt the model
# returned a mean of 81 characters — "The air inside is stale, thick with the smell of
# parchment and ink." — because the examples it was shown averaged 102.
#
# Raised from 320 on the table's instruction: "dialogue and general world descriptions can
# increase in length". 320 was set as a floor well *under* what the examples demonstrate,
# so that a genuinely brief beat survived — and it turned out to be doing nothing, because
# a 20-turn town run measured a mean of 839 characters and a minimum of 559. Every turn
# already cleared the old floor by a wide margin. 600 is what the examples actually
# demonstrate, which makes it a floor that can bite.
#
# Enforced at the sampler through `turn_schema`, not asked for in words — which is why it
# works. CLAUDE.md's rule is that instruction volume loses to demonstration volume; a
# `minLength` is neither, it is the grammar.
#
# The fight keeps its own numbers below. This is the half the table asked to grow.
#
# And asked again, 2026-09-04: "i want more text and more description per generation",
# and what was measured that hour rewrote the paragraph above. For the prose model
# now in use (gemma-4 12B) a minLength in the grammar does compile, and does harm:
# held inside a string it had finished, the model wrote the rest of the object into
# it escaped — the suggestions key, the intents key — on three turns in four, which
# `cut_schema_bleed` trimmed back to a beat UNDER the floor. So the prose call
# carries no floor in its grammar (`prompts.prose_schema` says why) and the floor
# lives here: `review` reports a short beat as `too-short` with the fix named, and
# the repair call that follows writes the room — the repo's sanctioned shape, detect
# in code and repair with a targeted call. Measured: three beats of 703-791
# characters were each repaired to 1,469-1,579, with the brief's new paragraphs of
# the place (`prompts.place_in_its_own_words`) as the material.
#
# The floor may therefore sit ABOVE what the examples demonstrate. Growing the
# examples instead was tried first and reverted the same hour: the model copied
# their FURNITURE, and a common room got "the heavy oak desk you just searched".
MIN_SCENE_CHARS = 800

# In a fight the pace of the prose is the pace of the fight. Three or four sentences is
# the right answer and 900 characters of weather is not, so the floor drops and there is a
# ceiling as well — the only place in this module where prose is capped, because a turn
# that takes four sentences to reach the threat has already lost it.
MIN_COMBAT_CHARS = 140
# Double the length the combat examples actually demonstrate (they average 299), which is
# generous for a turn that needs an extra clause and still catches a scene-setter that has
# wandered into a fight. The first value was 700, which was above every example in the
# file and therefore caught nothing at all.
MAX_COMBAT_CHARS = 600

# The GM asking the player to do the GM's job. Measured in live play (2026-08-22,
# llama3.1:8b, zero rejections on every turn — this is the narrator's own drift and not
# the fallback's): three consecutive beats ended "What do you see?", "What do you notice
# next?" and "What do you feel next?". The player had asked to follow somebody into a
# room; describing that room is the only thing the narrator is for.
#
# The rule that produced it is one line up the file — a turn must end in a question —
# and the model satisfied it the cheapest way available. Instructing it not to is the
# fix CLAUDE.md records as never having held, so the shape is detected instead.
_PERCEPTION = (r"see|notice|feel|hear|smell|taste|sense|observe|spot|perceive|find|"
               r"think|believe|remember|recall|imagine|picture|want|wish|expect")
_ASKS_TO_NARRATE = re.compile(
    # Either "what/how ... you ... <perceive>", or the same request with the verb in
    # front of the pronoun — "What does the room look like to you now?"
    rf"\b(?:what|how|which)\b(?:"
    rf"[^.?!]{{0,70}}\byou\b[^.?!]{{0,40}}\b(?:{_PERCEPTION})\b"
    rf"|[^.?!]{{0,70}}\blooks?\s+like\b"
    rf")",
    re.I)
# "What do you want to do?" reaches for `want` and is a perfectly good hand-back: the
# thing being asked for is still an action. Only the perception itself is refused.
_STILL_AN_ACTION = re.compile(
    # What follows "to" has to be a verb. Without the lookahead, "What does the room
    # look like to you now?" matched on "like to you" and was waved through as an
    # action — the exemption swallowing the very case it sits next to.
    r"\b(?:want|wish|like|choose|mean|try|care|hope)\w*\s+to\s+"
    r"(?!you\b|him\b|her\b|them\b|it\b|me\b|us\b|the\b|an?\b)\w+", re.I)
_QUESTION = re.compile(r"[^.?!]*\?")


def _bad_hand_back(sentence: str) -> bool:
    if any(q in sentence for q in "\"“”"):
        return False        # an NPC may ask the player anything they like
    return bool(_ASKS_TO_NARRATE.search(sentence)
                and not _STILL_AN_ACTION.search(sentence))


def _closing_question(text: str):
    """The hand-back itself: the final sentence, and only when it is a question.

    Anything earlier is dialogue or rhetoric — "'What do you need?' you ask the
    guildhand" is the player's character speaking, not the narrator handing over, and
    judging it as the hand-back would fix the wrong sentence.
    """
    if not (text or "").rstrip().endswith("?"):
        return None
    questions = [m for m in _QUESTION.finditer(text) if m.group().strip()]
    return questions[-1] if questions else None


def asks_player_to_narrate(text: str) -> str:
    """The closing question, if it asks the player to describe the world. Else ""."""
    found = _closing_question(text)
    if found is None:
        return ""
    last = found.group().strip()
    return last if _bad_hand_back(last) else ""


def fix_hand_back(text: str) -> tuple[str, str]:
    """Take off a describe-it-for-me closing question.

    A backstop, not the repair: `review` raises this as a finding first and the model
    gets a chance to write the description it skipped. If that rewrite fails the turn
    still must not ship asking the player what they can see. It used to swap in "What
    do you do?"; since 2026-11-28 beats end on the scene, so the question just goes.

    By span, never `str.replace`: the same trap `cut_outcome_claims` documents, where a
    whitespace shift between the extracted sentence and the text it came from turns the
    replacement into a silent no-op.
    """
    span = _closing_question(text)
    if span is None or not _bad_hand_back(span.group().strip()):
        return text, ""
    gone = span.group().strip()
    # Taken off, never swapped for "What do you do?": beats end on the scene (owner,
    # 2026-11-28; `end_on_the_scene`).
    fixed = text[:span.start()] + text[span.end():]
    return " ".join(fixed.split()), gone


# --- the decoding stutter ---------------------------------------------------------------
#
# A period, a space, and a lowercase continuation: "making them feel almost. alive",
# "some sort of. marking?", "'My chest is. muscular". Fourteen instances measured across
# the live saves, one of which broke a *detector* — the stray period in "My chest is.
# muscular" is why `_owner_of` had to read ownership backwards.
#
# Two different model errors share the surface and need opposite repairs. When the word
# before the period cannot end an English sentence ("almost.", "of.", "is.") the period
# is a stutter and is removed. When it could ("He stops. dead ahead, the bridge looms")
# deleting the period would silently merge two sentences into a fluent run-on that says
# something else — so the following letter is capitalised instead, which repairs the
# dropped-capital case and is harmless if the model really had finished the sentence.
_ABBREVIATIONS = {"mr", "mrs", "dr", "st", "vs", "etc", "ft", "no"}
_NEVER_ENDS_A_SENTENCE = {
    "a", "an", "the", "of", "to", "and", "or", "but", "nor", "is", "was", "are",
    "were", "be", "being", "been", "am", "has", "have", "had", "do", "does", "did",
    "will", "would", "shall", "should", "can", "could", "may", "might", "must",
    "than", "as", "at", "by", "for", "from", "in", "into", "on", "onto", "with",
    "without", "almost", "very", "quite", "rather", "so", "too", "such", "about",
    "their", "his", "her", "its", "your", "my", "our", "some", "any", "each",
    "every", "if", "when", "while", "because", "although", "whose", "which",
}
# One period only — "and then... nothing" is deliberate trailing, and eating a dot out
# of an ellipsis mangles it.
_STUTTER = re.compile(r"([A-Za-z']+)(?<!\.)\.(?!\.)(\s+)([a-z])")
# A lone capital after a capitalised word is a name's initial ("Mira H.", "J. R."), and
# its stop ends nothing. Asked of the text before the capital, where `_STUTTER` starts.
# The price: "Plan B. then we run" keeps its dropped capital, which reads as a typo,
# where capitalising an initial's next word breaks every check that runs after this.
_NAME_BEFORE_INITIAL = re.compile(r"(?<![\w'’])[A-Z][\w'’-]*\.?\s+$")


def destutter(text: str) -> str:
    """Repair the mid-sentence stray period, both ways it happens — but never the stop
    of a name's initial.

    Measured on the tells-check bench, 2026-11-03: the engine's "Mira H. is hanged" left
    here as "Mira H. Is hanged", and the second-person swap, seeing a capital after the
    stop, kept it as a sentence end — "the morning air, you. Is hanged", and "You. Is
    held by the escort" where the check put the engine's own line in a cut slot. Without
    this step the swap gives "you are hanged". The initial is told by its shape, not by
    the PC's name: an initialled NPC strands the same way, and no name is passed here."""
    def _fix(m: re.Match) -> str:
        word = m.group(1).lower().lstrip("'")
        if word in _ABBREVIATIONS:
            return m.group(0)
        if (len(m.group(1)) == 1 and m.group(1).isupper()
                and _NAME_BEFORE_INITIAL.search(m.string, 0, m.start())):
            return m.group(0)
        if word in _NEVER_ENDS_A_SENTENCE:
            return f"{m.group(1)}{m.group(2)}{m.group(3)}"
        return f"{m.group(1)}.{m.group(2)}{m.group(3).upper()}"

    return _STUTTER.sub(_fix, text or "")


# One word said twice across "and"/"or"/a comma: "a clumsy and clumsy strike" (playtest
# 2026-11-15 #35). A prose-quality pattern, the kind mechanical detection is for; the
# repair keeps the word once. The idioms that double on purpose are spared: "again and
# again", "on and on", "round and round", and any comparative ("closer and closer").
_DOUBLED = re.compile(r"\b([A-Za-z]+)(?: and | or |, )\1\b", re.I)
_DOUBLES_ON_PURPOSE = frozenset({
    "again", "more", "over", "round", "around", "on", "through", "out", "back", "up",
    "down", "ever", "less", "little", "by", "in", "off", "far", "so", "now", "then",
    "time", "step", "bit", "side", "inch", "drop", "here", "there", "no", "yes", "very",
    "slowly", "long", "many", "years", "days", "hours"})


def undouble(text: str) -> str:
    """The doubled word said once, outside speech (a speaker may stammer)."""
    text = text or ""
    quoted = speech.spans(text)

    def _fix(m: re.Match) -> str:
        word = m.group(1).lower()
        if (word in _DOUBLES_ON_PURPOSE or word.endswith("er")
                or any(a <= m.start() < b for a, b in quoted)):
            return m.group(0)
        return m.group(1)

    return _DOUBLED.sub(_fix, text)


def mend_orphan_close(text: str) -> str:
    """A line's closing single quote with no opening mark, given one at the start of its
    sentence. Playtest 2026-11-15 #71: "…Then the silence is your only defense. If you
    cannot find the words…,' the sergeant of the watch says" — the opening mark gone with a
    sentence before it. An orphan is read off the marks alone (`speech.spans`): a single
    close after a line's own punctuation, inside no quotation; an apostrophe ("guards'")
    follows a letter, so it is never one.

    shortcut: the line is opened at its own sentence, not wherever the lost opening was;
    an earlier sentence of the same speech then reads as narration. Upgrade to a targeted
    read of where the speech begins if that is measured to matter."""
    text = text or ""
    for _ in range(4):
        quoted = speech.spans(text)
        orphan = next((i for i, ch in enumerate(text)
                       if ch in "'’" and i and text[i - 1] in ",.!?…"
                       and (i + 1 == len(text) or text[i + 1].isspace())
                       and not any(a <= i < b for a, b in quoted)), None)
        if orphan is None:
            return text
        start = 0
        for m in re.finditer(r"[.!?…]['’\"”]?\s+|\n\n", text[:orphan]):
            start = m.end()
        # The close after a full stop is the line's own end: its sentence is the one
        # before that stop.
        if text[orphan - 1] in ".!?…":
            head = text[:orphan - 1]
            start = max([0] + [m.end() for m in re.finditer(r"[.!?…]['’\"”]?\s+|\n\n",
                                                            head)])
        mark = "‘" if text[orphan] == "’" else "'"
        mended = text[:start] + mark + text[start:]
        # Kept only when the new mark opens the line the orphan closes. Playtest
        # 2026-11-17 #6: a possessive ("the Burrowers' Guild") had already paired with
        # the line's opening, so the new mark never paired, and each of the four passes
        # put in another ("''''We work for", the bench's "''''''''").
        if not any(a == start and b == orphan + 2 for a, b in speech.spans(mended)):
            return text
        text = mended
    return text


# --- the model looping -------------------------------------------------------------------


# Above this share of a beat's sentences already read, the beat is the last one again.
REGURGITATED_SHARE = 40


def _same_words(sentence: str) -> str:
    """A sentence reduced to its words, so a re-quoting with the punctuation moved —
    "'And the guards at the main gate are. '" for "…and the guards at the main gate
    are…" — is the same sentence. A quote mark at the edge of a word is not part of it:
    since the sentence splitter keeps a closing quote with its sentence (2026-09-25),
    "head.'" and "head." must still be one word."""
    words = re.findall(r"[a-z0-9']+", (sentence or "").lower())
    return " ".join(w.strip("'") for w in words if w.strip("'"))


def drop_repeated_beats(text: str, earlier: list[str] | None) -> tuple[str, int]:
    """Delete sentences the player has already read, mechanically.

    Promotion of `repeats-an-earlier-beat` to the deterministic tier: measured across all
    seven saves, 6 of 11 repeat findings shipped unrepaired — three consecutive turns of
    one campaign ended on the identical clause "...labels and bottles before turning to
    you." Deleting a repeat is always safe *in narration*: the player has read it.

    Spoken repetition is exempt. A guard repeating his refusal word for word when the
    player tries the door twice is characterisation, not degeneration, and the sentence
    that carries quote marks is his to repeat.
    """
    if not text or not earlier:
        return text or "", 0
    recent = {_same_words(s) for e in earlier[-6:]
              for s in _SENTENCE.findall(e or "") if len(s.strip()) > 30}
    recent.discard("")
    if not recent:
        return text, 0
    sentences = [s.strip() for s in _SENTENCE.findall(text) if s.strip()]
    repeated = [len(s) > 30 and _same_words(s) in recent for s in sentences]
    # A beat that is mostly the last beat again is not a guard repeating himself,
    # whatever the quote marks say. Reported at the table, 2026-09-06: "I thank her"
    # came back as the previous two beats re-quoted nearly word for word, and every
    # repeated sentence sat inside her speech, so the speech exemption shipped it.
    regurgitated = (sum(repeated) >= 2
                    and sum(repeated) * 100 >= REGURGITATED_SHARE * len(sentences))
    kept: list[str] = []
    cut = 0
    prev_cut = False
    for s, again in zip(sentences, repeated):
        if again and (regurgitated or not speech.opens(s)):
            cut += 1
            prev_cut = True
            continue
        # A cut sentence's closing quote lands at the head of the next one — "head. '
        # She hands you" splits as "' She hands you" — and an unmatched leading quote
        # after a cut is that orphan.
        if prev_cut and s[:1] in "'‘’\"“”" and s.count(s[0]) % 2 == 1:
            s = s[1:].lstrip()
        prev_cut = False
        kept.append(s)
    if not kept or not cut:
        # Cutting everything would be worse than repeating; and zero cuts means the
        # original spacing is kept rather than re-joined for nothing.
        return text, 0
    return " ".join(kept), cut


# Words too common to say two sentences say the same thing.
_TWICE_STOP = frozenset(
    "the a an and of to in on at with into onto from your you their they them its it his "
    "her he she is are was were be been as for by that this then than but or so still "
    "there here over under through toward towards".split())


def _said_twice_spans(text: str) -> list[tuple[int, int]]:
    """The spans of `said_twice`'s sentences in `text`, by position: a sentence the
    passage holds word for word twice is cut once, its first telling kept (`_cut_sentences`
    cuts every copy of a string)."""
    text = text or ""
    blank = speech.blanked(text)
    out: list[tuple[int, int]] = []
    seen: list[tuple[set, set, set]] = []
    for m in _SENTENCE.finditer(blank):
        raw = text[m.start():m.end()]
        if raw != m.group(0) or speech.opens(raw):
            continue        # speech is the speaker's to repeat
        words = _same_words(raw).split()
        # The same close, four words or more: a sentence told again in other words keeps
        # its point and changes its opening. "gains +47 str (Power leaf)" and "gains +47
        # con (Power leaf)" share nearly every word and are two facts (ysolde, measured).
        grams = {tuple(words[-4:])} if len(words) >= 4 else set()
        own = {w for w in words if w not in _TWICE_STOP and len(w) > 2}
        # Numbers apart, two sentences are two facts: "fails a Will save (5 against DC
        # 10)" and "(6 against DC 11)" are two saves, not one told twice.
        nums = {w for w in words if any(ch.isdigit() for ch in w)}
        if own and any(grams & g and nums == n and len(own & o) * 5 >= len(own) * 3
                       for g, o, n in seen):
            out.append((m.start() + len(raw) - len(raw.lstrip()), m.end()))
            continue
        seen.append((grams, own, nums))
    return out


def said_twice(text: str) -> list[str]:
    """The narration sentences that say again what an earlier sentence of the same passage
    said: the same last four words, and three in five of the later one's own words
    already there. Playtest 2026-11-23 #171: "Ramidreju falls to the ground, unconscious
    and dying. The creature collapses to the ground, unconscious and dying." — the same
    down, twice, in one beat. A prose-quality pattern (CLAUDE.md: detect mechanically);
    `drop_repeated_beats` holds the beat to the ones before it, this holds it to itself.
    Speech is exempt, as there: a speaker may repeat themselves. Measured over the 1,539
    GM lines of the owner's ten saves: one hit, #171."""
    return [" ".join((text or "")[a:b].split()) for a, b in _said_twice_spans(text)]


def drop_said_twice(text: str) -> tuple[str, list[str]]:
    """`text` with each sentence `said_twice` finds cut, and what was cut. Never the whole
    passage: the first telling always stays."""
    spans = _said_twice_spans(text)
    if not spans:
        return text or "", []
    return _without(text, spans).strip(), [" ".join(text[a:b].split()) for a, b in spans]


# --- people from nowhere: the deterministic end of it ------------------------------------
#
# `invented-name` shipped unrepaired 23 of 41 times across the live saves — worse than a
# coin toss — and the people it shipped became fixtures: Kaida persists across eight
# turns of one campaign, Vorgath across a dozen of another, neither ever an actor the
# engine knows. The rewrite is still asked for first; this is what happens when it loses,
# on the same bargain as `right_body`: never invent, only stop asserting. The module
# already states the trade — a bland sentence is far cheaper than a person who does not
# exist entering the campaign.
# A name directly after one of these is a *place* being named, and "the corner of the
# stranger" is garbage. The sentence is cut instead, which is always safe. Deliberately
# NOT to/at/from/in — those precede people constantly ("she glances at Vorgath", "he
# confides in Kaida"), and the first version cut a perfectly repairable glance because
# "at" was on the list.
#
# An article and capitals may stand between the preposition and the name — "the air of the
# Velvet Veil", "toward the Great Cathedral" (2026-09-30, item 11): the first version
# needed the preposition directly before the name, so "of the Velvet" was not a place and
# "the Velvet" became "the stranger".
_PLACE_BEFORE = re.compile(
    r"\b(?:of|into|near|toward|towards)\s+(?:(?:the|a|an)\s+)?"
    r"(?:[A-Z][a-zA-Z'’-]*\s+)*$", re.I)
_CAP_TOKEN_BEFORE = re.compile(r"([A-Z][a-zA-Z'’-]{2,})\s+$")
_CAP_TOKEN_AFTER = re.compile(r"\s+([A-Z][a-zA-Z'’-]{2,})")
# The capitalised words a person's name is led by. "Captain Vorgath" is one invented
# person, and the whole of it goes, never "Captain the stranger".
_TITLES = frozenset({
    "captain", "lord", "lady", "sir", "dame", "master", "mistress", "elder", "brother",
    "sister", "father", "mother", "old", "young", "sergeant", "commander", "magister",
    "reeve", "warden", "king", "queen", "prince", "princess", "baron", "baroness"})


def _opens_sentence(text: str, at: int) -> bool:
    """Whether the word at `at` is the first of its sentence or of a line of speech."""
    head = text[:at]
    return not head.strip() or bool(re.search(r"[.!?][\"'”’]?\s*$|[\"“‘']\s*$", head))


# --- names given in play, faces owed on arrival, the player never a beast --------------

# Somebody giving their name, inside their own speech. The name is the capitalised
# word or two right after the phrase.
_INTRODUCES = re.compile(
    r"(?i:\bcall me|\bmy name is|\bmy name's|\bthe name's|\bthe name is|\bthey call me|"
    r"\bname's|\bname’s|"
    r"\bI am called|\bI'm called|\bname is|\bI am|\bI'm|\byou can call me|\bfolk call me|"
    r"\bknown as)\s+((?:[A-Z][a-zA-Z'’-]+)(?:\s+[A-Z][a-zA-Z'’-]+)?)", re.U)
_NOT_A_GIVEN_NAME = frozenset({
    "The", "A", "An", "Not", "No", "Just", "Only", "Here", "Sorry", "Afraid", "Nobody",
    "Someone", "Something", "Sure", "Fine", "Done", "Yours", "Mine", "Your", "His",
    "Her", "Their", "Nothing", "Listening", "Waiting", "Leaving", "Going", "Coming",
})


# A name given bare, in quotes, as the whole of the answer: '"Gorvothor Kragnir," he
# grunts' (measured on the group-3 replay, 2026-09-18). Read only when the player asked
# for a name, so a quoted place or oath is not somebody introducing themselves.
_BARE_NAME_ANSWER = re.compile(
    r"[\"'“‘]\s*([A-Z][a-zA-Z'’-]+(?:\s+[A-Z][a-zA-Z'’-]+)?)[.,]?\s*[\"'”’]\s*"
    # "the woman in the corner says", not only "the woman says". A one-word descriptor was
    # all this read, so the line the engine itself appends on 2026-09-19 — '"Gorvothor
    # Kragnir," the woman in the corner says.' — was not recognised as an answer and the
    # panel kept the descriptor. Measured live, run 3 of the group-7 check.
    r"(?:he|she|they|the \w+(?:\s+\w+){0,4})\s+"
    r"(?:says?|grunts?|mutters?|answers?|replies|offers?|"
    r"growls?|rasps?|murmurs?|finally says|says at last)", re.U)


def introductions(text: str, asked_for_name: bool = False) -> list[tuple[str, str]]:
    """(speaker head word or "", name) for each name somebody gives in this beat —
    `introduced_by` without the tagged speaker."""
    return [(head, name) for head, name, _ in introduced_by(text, asked_for_name)]


def introduced_by(text: str, asked_for_name: bool = False,
                  said=None) -> list[tuple[str, str, str]]:
    """(speaker head word or "", name, the speaker's ref when the prose tagged the line)
    for each name somebody gives in this beat.

    The ref is the prose call's own `<say who=…>` (`speech.lift`): the model knew who was
    speaking, so the head-word guess below — which once read "low" out of "a low,
    resonant grind" as the speaker (2026-09-19) — is only the fallback.

    The speaker is the person the sentence (or the one before, for a bare quotation)
    names outside the quotation: "The stranger shrugs. 'Call me Kael.'" → ("stranger",
    "Kael"). Measured 2026-09-18: asked his name, an unnamed man said "Let's call it
    the stranger" — our placeholder — and when a model DID give a name ("Kaelen") the
    un-namer struck it inside his own line.
    """
    out: list[tuple[str, str, str]] = []
    if not text:
        return out
    # The quotations of the whole beat, found once over the whole beat. Looking for them
    # inside one sentence at a time is the defect of item 13 (2026-09-28): a line that
    # runs across a full stop — "'You! You have the look…'" — is a whole quotation in no
    # sentence, and its tag was never read. A name given in the second sentence of a
    # line is inside the line's one span here.
    whole = speech.spans(text)
    starts: list[int] = []
    cursor = 0
    for s in _sentences(text):
        at = text.find(s, cursor)
        starts.append(at if at >= 0 else -1)
        if at >= 0:
            cursor = at + len(s)

    def _tagged(i: int, sentence: str, at: int) -> str:
        if starts[i] >= 0:
            pos = starts[i] + at
            for a, b in whole:
                if a <= pos < b:
                    rec = speech.speaker(said, text[a + 1:b - 1])
                    return rec["who"] if rec else ""
        # A line cut across sentences has lost its close: from its opening mark on.
        opened = speech.first_opening(sentence)
        if opened is not None and opened <= at:
            rec = speech.speaker(said, sentence[opened + 1:])
            return rec["who"] if rec else ""
        return ""

    sentences = _sentences(text)
    for i, s in enumerate(sentences):
        for m in _INTRODUCES.finditer(s):
            name = m.group(1).strip()
            if name.split()[0] in _NOT_A_GIVEN_NAME:
                continue
            # Inside speech, or it is the narrator's own sentence about somebody. Asked
            # of the scanner's lenient sentence question — was a line OPENED before the
            # phrase — and not by counting quote marks, which "it's" and "don't" threw
            # off by one (2026-09-25). And first of all by the whole beat's quotations:
            # a name given in the second sentence of a line ("'You! I am Drenn…'") sits
            # in a sentence with no opening mark of its own (item 13).
            inside = starts[i] >= 0 and any(a <= starts[i] + m.start() < b
                                            for a, b in whole)
            opened = speech.first_opening(s)
            if not inside and (opened is None or opened > m.start()):
                continue
            # Who is speaking: the last capitalised-or-role word outside the quotes,
            # in this sentence then the one before.
            outside = unquoted(s) + " " + (unquoted(sentences[i - 1]) if i else "")
            # The first role word outside the quotes ("stranger", "woman", "guard"),
            # else the noun right after an article. Lazy import: judgement imports
            # this module.
            from .judgement import _ROLE_WORD

            role = _ROLE_WORD.search(outside)
            if role:
                head = role.group(0).lower()
            else:
                after = re.search(r"\b(?:the|a|an)\s+([a-z]{3,})\b", outside.lower())
                head = after.group(1) if after else ""
            out.append((head, name, _tagged(i, s, m.start())))
    if asked_for_name and not out:
        from .judgement import _ROLE_WORD

        for i, s in enumerate(sentences):
            m = _BARE_NAME_ANSWER.search(s)
            if not m or m.group(1).split()[0] in _NOT_A_GIVEN_NAME:
                continue
            outside = unquoted(s) + " " + (unquoted(sentences[i - 1]) if i else "")
            role = _ROLE_WORD.search(outside)
            out.append((role.group(0).lower() if role else "", m.group(1).strip(),
                        _tagged(i, s, m.start())))
    return out


def give_the_name(text: str, offers: list[tuple[str, str]]) -> tuple[str, list[str]]:
    """Asked outright, a beat that still gives no name gets the engine's own line.

    The deterministic backstop under item 31 (2026-09-19). The brief now carries the name
    on the turn it is asked for, but a rewrite losing must not be the end of the road —
    46% of everything the reviewer caught used to ship anyway for exactly that reason. So
    if the name is nowhere in the beat, the man says it himself in one plain sentence.

    `offers` is [(descriptor, name)] for the people who are willing (the unwilling get no
    line: their refusal is the fact, and the brief already told the model so). A name
    already in the beat is left alone — the model gave it, and its own sentence is better
    than ours.
    """
    added: list[str] = []
    if not text or not offers:
        return text, added
    for descriptor, name in offers:
        first = str(name or "").split()[0] if name else ""
        if not first or re.search(rf"\b{re.escape(first)}\b", text):
            continue
        who = str(descriptor or "").strip() or "he"
        lead = who if who.lower().startswith(("the ", "a ", "an ")) else f"the {who}"
        said = f'"{name}," {lead} says.'
        # Before the hand-back, not after it: a beat that already ends by asking the
        # player what they do reads badly with an answer bolted on behind the question.
        sentences = _sentences(text.rstrip())
        if sentences and sentences[-1].rstrip().endswith("?"):
            sentences.insert(len(sentences) - 1, said)
            text = " ".join(sentences)
        else:
            text = text.rstrip()
            if text and text[-1] not in ".!?\"'”’":
                text += "."
            text += " " + said
        added.append(name)
    return text, added


# --- asked, and the beat stopped before the answer -----------------------------------------
#
# Owner, 2026-10-01, with a screenshot: "I thank him and ask if he has anything to get me
# into such a place" came back as Gorm's tail twitching, Gorm leaning in, Gorm glancing at
# the door, "his voice barely a rasp" — and "What do you do?". "this is an incomplete turn,
# better than a bad turn but if we can detect a turn like this and make it better before
# the user sees it that would be best. If not then they can just hit continue."
#
# A question makes an answer due (conversation analysis's "conditional relevance",
# Schegloff 1968), and its absence is noticeable — a refusal or a shrug discharges it, a
# beat that simply stops does not. Measured over the committed recordings (111 beats): 2
# of 32 questions put to somebody got no speech from anyone, both ending "What do you
# do?", and in both the answer was lost by our own grooming, not the prose call's budget
# (one cut by `drop_repeated_beats`, one a rewrite that wrote it and lost on length). The
# owner's exact shape — a speech cue, then nothing — was 0 of 111. Rare, and cheap to
# repair: `GMAgent._answer_the_question`, one small call for the spoken answer alone.

# The player wants an answer: a question mark, an "ask", a wh-word, "tell me", "anything".
# "I thank him" alone carries none of them and is not a question.
_WANTS_ANSWER = re.compile(
    r"\?|\bask(?:s|ed|ing)?\b|\binquire|\benquire|\b(?:what|who|whom|whose|where|when|why|"
    r"how|which|whether)\b|\btell me\b|\bany(?:thing|one|body|where|more|work)\b", re.I)
# The beat answered without a quotation: a gesture that is an answer, a refusal, silence
# shown on purpose, or the answer reported ("he tells you the gate shuts at dusk").
_ANSWERED_WITHOUT_QUOTES = re.compile(
    r"\b(?:nods?|nodded|nodding|shakes? (?:his|her|their|its) head|shook (?:his|her|their|"
    r"its) head|shrugs?|shrugged|refuses?|refused|says? nothing|said nothing|won'?t say|"
    r"will not say|does(?:n'?t| not) answer|no answer|ignores? (?:you|the question)|"
    r"answers?|answered|repl(?:y|ies|ied)|tells? you|told you|explains?|explained|"
    r"admits?|admitted|points? (?:you|toward|towards|to)|says? that|said that)\b", re.I)


def wants_an_answer(player_text: str) -> bool:
    return bool(_WANTS_ANSWER.search(str(player_text or "")))


def answered(text: str, ref: str, said, player_text: str = "") -> bool:
    """Whether the beat answers: a speech record from `ref`, a quotation that is not the
    player's own words echoed back, or an answer given without one."""
    if any(str((r or {}).get("who") or "") == ref for r in said or ()):
        return True
    mine = {w for w in re.findall(r"[a-z']{4,}", str(player_text or "").lower())}
    for start, end in speech.spans(text):
        words = re.findall(r"[a-z']{4,}", text[start:end].lower())
        if words and sum(w in mine for w in words) / len(words) < 0.5:
            return True
    return bool(_ANSWERED_WITHOUT_QUOTES.search(str(text or "")))


def put_before_the_hand_back(text: str, line: str) -> str:
    """`line` added before the beat's closing question, or after its last sentence: the
    place `give_the_name` puts a name, for the same reason."""
    sentences = _sentences(str(text or "").rstrip())
    if sentences and sentences[-1].rstrip().endswith("?"):
        sentences.insert(len(sentences) - 1, line)
        return " ".join(sentences)
    text = str(text or "").rstrip()
    if text and text[-1] not in ".!?\"'”’":
        text += "."
    return f"{text} {line}".strip()


# --- declared, and the beat picked up after it ---------------------------------------------
#
# Owner, 2026-10-01: "when i tell the engine what i do It should give that back to me
# describing the action as it plays out instead of picking up after the actions i described
# are finished." The line was "i thank her smack her butt and then leave"; the engine
# resolved the travel, and the beat opened "The door to the tavern swings shut behind you"
# — the thanks and the smack were never on the page.
#
# Measured by hand over every turn whose interpreter reading holds two or more actions
# (the owner's save dace.json, 24 turns, 58 declared actions; the Bobby playtest, 4 turns,
# 8): 14 of the 58 were nowhere in the beat, in 10 of the 24 turns; 0 of Bobby's 8. And of
# the 5 move turns where the player did something BEFORE setting off, 4 opened at the
# departure or the arrival and 3 lost the earlier deeds entirely — the arrival block in
# `prompts.call_prose_messages` began "Walk them in", and the beat began walking.
#
# Prior art says the same two things. AI Dungeon's Do mode never trusts the model to
# write the player's action: it echoes "> You enter the throne room…" onto the page and
# the model continues from after it (help.aidungeon.com/the-do-mode) — which is exactly
# the shape that skips the action when nothing echoes it, as here. And Inform reports
# each action of a command in the order it was carried out, an action the player did not
# spell out included ("(first taking the lamp)"), before the room gone into is described.
# So: detect in code which declared deeds the beat owes and does not show, and write only
# those with one small call, placed before the departure (`GMAgent._show_declared`).

# The acts whose doing is the player's deed on the page. Moves are the travel tell's
# (`_op_travel`); looking, waiting, searching, buying and casting are written by what they
# find or what the engine resolved; speech with words (`says`) is carried by the reply
# (`answered`, the question lane). Talk WITHOUT words is a gesture — "I thank her", "I
# give the guard a nod", "I wave goodbye" — and is owed like any other deed.
DECLARED_DEEDS = frozenset({"take", "give", "use", "attack", "steal", "consume", "other",
                            "talk", "insult"})
_MOVE_ACTS = frozenset({"go", "journey", "leave", "follow", "call_on"})
# Talk whose words are a question or a telling is speech even when the reading kept no
# `says` ("ask for a way to get into The high road", Dace's turn 38): the reply carries it.
_SPEECH_VERB = re.compile(r"\b(?:ask|asks|asking|tell|tells|say|says|question|inquire|"
                          r"enquire|request|explain|offer|promise|order|beg|demand|call)\b",
                          re.I)
_MOVE_OPS = frozenset({"travel", "journey", "call_on"})
# The engine ops each act is resolved by. When one of them was refused and none resolved,
# the beat owes the refusal, not the deed (the herbs Dace was "not carrying", turn 4).
_ACT_OPS = {"give": ("give",), "take": ("give", "take", "loot"), "attack": ("attack",),
            "use": ("use_item", "use_ability"), "consume": ("use_item", "eat", "drink", "taste"),
            "steal": ("steal",), "insult": ("provoke",)}
_CUE_STOP = frozenset({
    "i", "me", "my", "mine", "myself", "you", "your", "he", "him", "his", "she", "her",
    "hers", "they", "them", "their", "it", "its", "we", "us", "our", "a", "an", "the",
    "this", "that", "these", "those", "and", "then", "but", "or", "so", "to", "of", "in",
    "on", "at", "for", "from", "with", "into", "onto", "over", "under", "up", "down",
    "out", "off", "back", "away", "again", "as", "while", "just", "bit", "little", "some",
    "once", "before", "after", "about", "around", "very", "too", "also", "try", "tries",
    "is", "are", "be", "am", "was", "do", "does", "one", "s", "now", "still", "who",
})
# Verbs that say nothing about WHICH deed: "give" the guard a nod, "take" the key. Used as
# a cue only when nothing better is left ("I help Sorva finish up").
_CUE_GENERIC = frozenset({"give", "take", "use", "make", "get", "put", "have", "let",
                          "help", "finish", "start", "begin", "go", "come", "keep", "set",
                          "bring", "turn", "grab", "pick", "hand"})
# A deed can be written in other words. Small and world-agnostic on purpose: a synonym
# missed costs one redundant sentence, which the repair's own check still holds to the
# player's words; a list grown to catch everything starts calling every beat complete.
_CUE_SYNONYMS = {
    "thank": ("thanks", "grateful", "gratitude"),
    "smack": ("slap", "swat", "spank", "pat"),
    "slap": ("smack", "swat"),
    # Not "behind", "rear" or "bottom": "the door swings shut behind you" was read as the
    # owner's smack being on the page.
    "butt": ("backside", "rump", "arse", "buttock", "bum"),
    "ass": ("backside", "rump", "arse", "buttock", "bum"),
    "hug": ("embrace", "arms around"),
    "rip": ("tear", "tore", "torn", "shred"),
    "tear": ("rip", "tore", "torn", "shred"),
    "pocket": ("stow", "tuck"),
    "wave": ("farewell",),
    "goodbye": ("farewell",),
    "nod": ("dip your head", "incline"),
    "bow": ("incline",),
    "punch": ("fist",),
    "undress": ("unlace", "laces", "buttons", "strip"),
    "drink": ("swallow", "gulp", "sip"),
    "eat": ("bite", "chew", "swallow"),
}

# Verb classes: one deed, the several ways prose says it. Every member stands for every
# other. Measured 2026-10-03 (item 21): "drop the Brunt of the weight on the ground" was
# owed, and both passages the repair wrote — "You release your grip on the heavy weight
# and let it fall, the object hitting the dirt floor" and "You loosen your grip… and let
# it fall" — were refused as not showing it, because the cues left were "drop" and
# "ground" and neither word was written. The beat was kept without the deed. A `*` in a
# form is up to three words between ("let it fall", "set the crate down"). Kept to deeds
# with a physical object and a plain verb; the same caution as the list above applies.
_VERB_CLASSES = (
    ("drop", "let * fall", "let * drop", "let go", "release", "set * down", "put * down",
     "lay * down", "discard", "dump"),
    ("ground", "floor", "dirt", "earth", "deck", "cobbles", "flagstones"),
    ("throw", "toss", "hurl", "fling", "lob"),
    ("lift", "hoist", "heave", "raise"),
    ("shove", "push", "heave"),
    ("open", "unlatch", "unbolt", "swing * open", "push * open"),
    ("close", "shut", "latch", "pull * closed", "push * closed"),
    ("hide", "conceal", "stash", "tuck * away"),
)
for _class in _VERB_CLASSES:
    for _member in _class:
        if " " in _member:
            continue    # a phrase is found, never looked up as a cue
        _CUE_SYNONYMS[_member] = tuple(dict.fromkeys(
            [*_CUE_SYNONYMS.get(_member, ()), *(m for m in _class if m != _member)]))
del _class, _member


def _phrase(form: str) -> re.Pattern:
    """A multi-word form as a pattern: each word in any inflection, `*` up to three
    words."""
    parts = []
    for w in form.split():
        parts.append(r"(?:[\w'’-]+\s+){0,3}?" if w == "*"
                     else re.escape(_stem(w)) + r"\w*\s+")
    body = "".join(parts)
    return re.compile(r"\b" + body[:-3] + r"\b" if body.endswith(r"\s+") else body, re.I)


def _stem(word: str) -> str:
    w = re.sub(r"['’]s$", "", str(word or "").lower().strip("'’"))
    for suffix in ("ing", "ed", "es", "s"):
        if suffix == "s" and w.endswith(("ss", "us", "is")):
            continue
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            w = w[:-len(suffix)]
            # nodded -> nod, ripping -> rip; never "butt" -> "but", which every beat has
            if suffix in ("ing", "ed") and len(w) > 3 and w[-1] == w[-2] and w[-1] not in "ls":
                w = w[:-1]
            break
    return w.rstrip("e") or w


def _stems_in(text: str) -> set[str]:
    return {_stem(w) for w in re.findall(r"[a-z][a-z'’]*", str(text or "").lower())}


def _cue_found(cue: str, stems: set[str], low: str) -> bool:
    """`cue` (or a synonym) is written in the text whose stems and lowercase are given."""
    for form in (cue, *_CUE_SYNONYMS.get(cue, ())):
        if " " in form:
            if form in low or _phrase(form).search(low):
                return True
            continue
        s = _stem(form)
        # One letter of slack either way ("tore"/"torn" are listed, not guessed): more
        # and "butt" is found in "button".
        if s in stems or (len(s) >= 4 and any(
                abs(len(b) - len(s)) <= 1 and (b.startswith(s) or s.startswith(b))
                for b in stems)):
            return True
    return False


def _in_quotes(sentence: str, span: str) -> bool:
    at = str(sentence or "").lower().find(str(span or "").lower())
    return at >= 0 and any(s <= at < e for s, e in speech.spans(sentence))


def declared_spans(reading: dict | None, sentence: str) -> list[dict]:
    """The reading's actions, each with the player's own words for it (`span`) where the
    interpreter's raw reply has them. `interpret.ground` keeps only the slots, and the
    slots alone cannot say WHICH deed: "i thank her" reads as `talk` with target "her".
    The raw reply's spans are aligned to the grounded actions in order, act for act, and
    kept only when they are the player's own words — the same test `ground` holds every
    slot to."""
    import json as _json

    actions = [dict(a) for a in (reading or {}).get("actions") or () if isinstance(a, dict)]
    raw = (reading or {}).get("raw")
    try:
        parsed = _json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
    except ValueError:
        parsed = {}
    spans = [a for a in (parsed.get("actions") or []) if isinstance(a, dict)] \
        if isinstance(parsed, dict) else []
    j = 0
    low = str(sentence or "").lower()
    for a in actions:
        if a.get("span"):
            continue
        while j < len(spans) and spans[j].get("act") != a.get("act"):
            j += 1
        if j < len(spans):
            span = str(spans[j].get("span") or "").strip()
            if span and span.lower() in low:
                a["span"] = span
            j += 1
    return actions


def deed_cues(action: dict) -> list[str]:
    """The words that show a deed was written: the span's own verb and nouns, less the
    pronouns, the person it is done to (whose name is on every page they are in) and,
    unless nothing else is left, the verbs that do not say which deed it is."""
    span = str(action.get("span") or "")
    words = re.findall(r"[a-z][a-z'’]*", span.lower()) if span else \
        re.findall(r"[a-z][a-z'’]*", str(action.get("object") or "").lower())
    # A deed done to a PLACE ("drop the weight on the ground": act give, target "the
    # Brunt of the weight", place "the ground") has a thing in `target`, not a person,
    # and the thing is exactly what a beat showing the deed will name (item 21).
    target = set() if action.get("place") and not action.get("object") else \
        set(re.findall(r"[a-z][a-z'’]*", str(action.get("target") or "").lower()))
    content = [re.sub(r"['’]s$", "", w) for w in words if w not in _CUE_STOP]
    strong = [w for w in content if w not in _CUE_GENERIC and w not in target]
    if strong:
        return list(dict.fromkeys(strong))
    return list(dict.fromkeys(w for w in content if w not in target))


def _op_status(outcomes, ops) -> tuple[bool, bool]:
    resolved = refused = False
    for o in outcomes or ():
        op = o.get("op") if isinstance(o, dict) else getattr(o, "op", "")
        status = o.get("status") if isinstance(o, dict) else getattr(o, "status", "")
        if op in ops:
            resolved |= status == "resolved"
            refused |= status == "refused"
    return resolved, refused


# The reading's acts that move a thing or coin between hands (`acts_to_ops.GOODS_ACTS`), and
# the ops that move it for each. A deed of one of these that the engine moved nothing for is
# not owed to the page (`moved_nothing`).
_GOODS_DEED_OPS = {"give": ("give",), "take": ("give", "take", "loot"), "drop": ("give",),
                   "steal": ("give", "steal"), "sell": ("sell",)}


def moved_nothing(reading: dict | None, i: int, act: str, outcomes=()) -> bool:
    """Whether action `i` of the reading is a deed that hands something over (give, take,
    drop, steal, sell) for which the engine moved nothing: the reading's table built no op
    for it (`acts_to_ops.Row`: the thing not carried, nothing named, nothing to sell), no op
    of its kind resolved this turn, and it is no gesture ("give him a nod", which hands
    over nothing and is still the player's deed to show).

    Such a deed is never written onto the page as done by the unshown-deed backstop: the
    page would say a thing changed hands that the engine never moved. Measured on the bench
    of 2026-11-02 (2 of 3 runs of "I agree to his price and pay" at the smith, no op built
    for either act) and in the live check of that day: the backstop wrote the player
    agreeing and paying, "the coins on the smith's bench", on a turn with no payment at all.
    A payment another op made (the fine at sentence, a commission) is that op's tell to
    tell. Table rows and outcomes only; no English is read."""
    if act not in _GOODS_DEED_OPS:
        return False
    table = (reading or {}).get("table") or []
    actions = (reading or {}).get("actions") or []
    if len(table) != len(actions) or not 0 <= i < len(table):
        return False
    row = table[i] if isinstance(table[i], dict) else {}
    if row.get("act") != act or row.get("built") or row.get("gesture"):
        return False
    done, _refused = _op_status(outcomes, _GOODS_DEED_OPS[act])
    return not done


def owed_deeds(reading: dict | None, sentence: str, outcomes=(), *,
               fighting: bool = False) -> list[dict]:
    """The deeds the player declared that the beat owes the page, in the player's order.

    Each is the reading's action with `span`, `cues`, `before_move` (True when the turn
    moved the party and the player did this before setting off) and `after_move`. Bounded on purpose:
    no reading, a question asked of the game, words inside the player's quotation marks
    (a plan said aloud is speech, not a deed — Dace's turn 12), an act the engine refused,
    an attack while a fight runs or one the dice rolled (the blow's own checks own those),
    and a deed with no words to look for are all left alone."""
    if not isinstance(reading, dict) or reading.get("error") or reading.get("question"):
        return []
    actions = declared_spans(reading, sentence)
    moved, _ = _op_status(outcomes, _MOVE_OPS)
    move_at = next((i for i, a in enumerate(actions) if a.get("act") in _MOVE_ACTS), None)
    rolled_attack, _ = _op_status(outcomes, ("attack",))
    owed = []
    for i, a in enumerate(actions):
        act = a.get("act")
        if act not in DECLARED_DEEDS:
            continue
        if act in ("talk", "insult") and (a.get("says") or _SPEECH_VERB.search(
                str(a.get("span") or ""))):
            continue
        # "other" is the reading's residue — "clear it", "shove it closed", "help the man
        # finish his task" — and its words are the ones a beat most often writes in its
        # own: those three were all on the page, in other words, in the owner's save. On a
        # move turn the skip is structural (the beat opens walking), so there it is owed.
        if act == "other" and not moved:
            continue
        if act == "attack" and (fighting or rolled_attack):
            continue
        if a.get("span") and _in_quotes(sentence, a["span"]):
            continue
        ops = _ACT_OPS.get(act)
        if ops:
            done, refused = _op_status(outcomes, ops)
            if refused and not done:
                continue
        if moved_nothing(reading, i, act, outcomes):
            continue
        cues = deed_cues(a)
        if not cues:
            continue
        owed.append({**a, "index": i, "cues": cues,
                     "before_move": bool(moved and move_at is not None and i < move_at),
                     "after_move": bool(moved and move_at is not None and i > move_at),
                     "moved": bool(moved)})
    return owed


def shows_deed(text: str, deed: dict) -> bool:
    """Whether the beat writes the deed: any of its cue words, or a synonym, in any form."""
    low = str(text or "").lower()
    stems = _stems_in(low)
    return any(_cue_found(c, stems, low) for c in deed.get("cues") or ())


def unshown_deeds(text: str, owed: list[dict]) -> list[dict]:
    return [d for d in owed or () if not shows_deed(text, d)]


# The sentence a move turn leaves in: the walk, the door, the arrival. The first one is
# where the deeds done before setting off belong in front of.
_DEPARTURE = re.compile(
    r"\b(?:leav(?:e|es|ing)|left\b|walk(?:s|ing)? (?:out|away|off|back|on|toward|towards)|"
    r"step(?:s|ping)? (?:out|through|into|outside)|head(?:s|ing)? (?:out|for|toward|towards|"
    r"back)|make your way|set(?:ting)? off|behind you|out into|arriv\w*|you are (?:now )?at|"
    r"through the door|swings? (?:shut|closed)|on your way|the way (?:there|back)|"
    r"you (?:reach|come to|cross|pass)\b)", re.I)


def departure_at(text: str) -> int:
    """Where the first departure or arrival sentence starts in `text`, or -1."""
    for m in _SENTENCE.finditer(str(text or "")):
        if _DEPARTURE.search(m.group(0)):
            return m.start() + (len(m.group(0)) - len(m.group(0).lstrip()))
    return -1


def put_the_deeds_in(text: str, passage: str, *, before_move: bool) -> str:
    """`passage` placed where the deeds happened: in front of the departure on a move turn
    (or the start, when the beat opens already walking), else at the start of the beat —
    "describe the action as it plays out", and what follows is its result."""
    text = str(text or "")
    passage = " ".join(str(passage or "").split())
    if not passage:
        return text
    at = departure_at(text) if before_move else 0
    if at <= 0:
        return f"{passage} {text.lstrip()}".strip()
    return f"{text[:at]}{passage} {text[at:]}"


def to_second_person(line: str) -> str:
    """The player's own words turned onto "you", the way AI Dungeon's Do mode turns them
    ("Enter the throne room to tell the king of my discovery" goes to the model as "> You
    enter the throne room to tell the king of your discovery" — help.aidungeon.com,
    the-do-mode): I/me/my/myself and the contractions outside the player's quotation
    marks, with am→are and was→were; what they put in quotes is theirs, untouched."""
    text = " ".join(str(line or "").split())
    if not text:
        return ""
    spans = speech.spans(text)
    out, at = [], 0
    for lo, hi in [*spans, (len(text), len(text))]:
        part = text[at:lo]
        part = _FP_TOKEN.sub(lambda m: _FIRST_TO_SECOND[m.group(0).lower()], part)
        part = re.sub(r"\byou am\b", "you are", part)
        part = re.sub(r"\byou was\b", "you were", part)
        out.append(part)
        out.append(text[lo:hi])
        at = hi
    return "".join(out)


# The authored openings under the deeds repair (`declared_line`): the player's own words,
# turned onto "you", in front of the beat. Three frames walked least-recently-used per
# campaign (D1's rule for any authored line: never the same twice running). Each frame
# says only WHEN — it adds no manner and no decision of ours to the player's act.
_DECLARED_FRAMES = ("{s}", "Then and there, {l}", "In that moment, {l}")
# "you continuing to flirt with her": a span the reader cut at a gerund cannot take "you".
_GERUND = re.compile(r"you (?!(?:bring|sing|fling|swing|sting|wring|string|ring|cling|"
                     r"spring)\b)\w+ing\b")


def _you_did(words: str, line: str) -> str:
    """One declared deed as a clause with "you" for its subject: the player's span,
    turned; their bare quoted words ("how was that?") said, untouched."""
    words = " ".join(str(words or "").split()).strip(" ,;")
    if not words:
        return ""
    bare = words.strip("\"'“”‘’ ")
    if _in_quotes(line, bare) or words[:1] in "\"“'‘":
        said = bare if bare[-1:] in ".!?" else bare + "."
        return f"you say, “{said[:1].upper()}{said[1:]}”"
    turned = to_second_person(words)
    first = turned.split()[0].lower()
    if first in ("you", "you're", "you've", "you'll", "you'd"):
        return turned[0].lower() + turned[1:]
    return f"you {turned}"


def declared_line(player_line: str, missing: list[str], *, whole: bool,
                  said: dict | None = None) -> str:
    """The backstop under `GMAgent._show_declared`: an opening sentence built from the
    player's own words, for when the repair call did not hold. `whole` — nothing the
    player declared is on the page — uses their whole line; otherwise the missing deeds'
    own spans, joined in order. A span that cannot stand after "you" (a gerund,
    "continuing to flirt with her") falls back to the whole line. Never a word of ours
    but the frame."""
    spans = [" ".join(str(s).split()) for s in missing or () if str(s).strip()]
    clauses = [] if whole else [_you_did(s, player_line) for s in spans]
    if whole or not clauses or any(not c or _GERUND.match(c) for c in clauses):
        line = " ".join(str(player_line or "").split())
        if not line:
            return ""
        if line[:1] in "\"“'‘" and len(speech.spans(line)) == 1 \
                and speech.spans(line)[0] == (0, len(line)):
            body = _you_did(line, line)
        else:
            turned = to_second_person(line)
            first = turned.split()[0].lower() if turned.split() else ""
            body = turned if first.startswith("you") else f"you {turned}"
            body = body[0].lower() + body[1:]
    else:
        rest = [c.removeprefix("you ") for c in clauses[1:]]
        body = clauses[0] if not rest else (
            f"{clauses[0]} and {rest[0]}" if len(rest) == 1
            else ", ".join([clauses[0], *rest[:-1]]) + ", and " + rest[-1])
    body = body.strip()
    # A second sentence of the player's line starts with "you" too.
    body = re.sub(r"([.!?]\s+)you\b", lambda m: m.group(1) + "You", body)
    if body and body[-1] not in ".!?\"”’'":
        body += "."
    frame = _DECLARED_FRAMES[least_recently_used(said, "deeds:declared",
                                                 len(_DECLARED_FRAMES))]
    return frame.format(s=body[0].upper() + body[1:], l=body)


def settle_introductions(text: str, expected: dict[str, str],
                         established: str = "") -> tuple[str, list[str]]:
    """The name a person gives is the one the world holds for them.

    `expected` maps a speaker's head word ("stranger") to their true name. A given name
    that differs — the model's guess at a pool it was never shown — is replaced with the
    true one throughout the beat; one that matches is left. Returns (text, swaps).

    Unless the story already holds the name. `established` is the earlier beats: a name
    the player has already been told — Drenn naming "Korgath Varn" as the man to find
    (2026-09-24) — is a fact of the story now, and swapping it for the pool's "Kael
    Sorek" when the man finally says it would contradict the beat that sent the player
    to him. The world's name yields to the story's, and `apply_introductions` then
    makes the story's name the one the world holds."""
    swaps: list[str] = []
    if not text or not expected:
        return text, swaps
    for head, given in introductions(text):
        true = expected.get(head) or (expected.get("") if len(expected) == 1 else "")
        if not true or given == true or given.lower() == true.lower():
            continue
        if given.split()[0] == true.split()[0]:
            continue
        # Word-bounded on both sides and nothing stricter: a name inside single-quoted
        # speech is preceded by an apostrophe, and the first cut's lookbehind refused
        # exactly the beat that established it.
        if established and re.search(r"(?<!\w)" + re.escape(given) + r"(?!\w)",
                                     established, re.I):
            continue
        text = re.sub(rf"\b{re.escape(given)}\b", true, text)
        swaps.append(f"{given} -> {true}")
    return text, swaps


# The narrator naming somebody in passing ("The man—Korgath Varn—takes a slow pull of
# his ale", reported 2026-09-24) was read here by `named_in_apposition`'s three
# patterns until 2026-10-03. The beat reader reads names now (gm/beat_reader.py, its
# "names"), and `seen_people.name_them` takes them through the engine's checks.


_CREATURE_NOUNS = re.compile(
    r"\b(the|this|that)\s+(beast|creature|monster|monstrosity|thing|abomination|brute|"
    r"fiend|demon|devil|animal|horror)\b", re.I)


# What opens a clause: a creature noun right after one of these is the clause's subject.
_CLAUSE_OPENS = re.compile(
    r"(?:^|[,;:—–]|\b(?:and|but|as|while|then|when|until|before|after|so))\s*$", re.I)


def creature_nouns_for_pc(text: str, pc_name: str, others_are_people: bool,
                          acting: str = "", whose=None, pc_ref: str = "pc",
                          grounded: str = "") -> tuple[str, list[str]]:
    """"The beast" for the player's character becomes their name.

    Measured 2026-09-18 (a homebrew asura at 70 hp with a blank body line): the NPC
    plan's motive and the miss beat both called the player "the beast", from nothing in
    any document. When everybody else in the scene is a person — no animal, no summoned
    thing — a creature noun usually means the player, and the player is referred to by
    name or as "you", never by a creature noun the race document does not use. Left
    alone when a creature is present: then the noun may well be its own.

    "Usually", not "only" — and the difference put the player's name on the enemy.
    Measured 2026-09-27 on the gemma-4-12B fight audit: "the biggest man in the room"
    is a brute and a beast to the narrator, and on his own turn "The strike misses, and
    the beast's momentum carries it past you" shipped as "…and Kesst Vayr's momentum
    carries it past you"; "the brute with the marked knuckles" became "Kesst Vayr with
    the marked knuckles". Two guards, each the measured case:

      * a sentence that already says "you" has the player in it, so its creature is
        somebody else;
      * on a creature's turn (`acting`), a creature noun opening a clause is the one
        acting, and that is the creature. "The thug's swing misses the beast" — the
        asura case, the player on the receiving end — is still swapped.

    `whose(sentence, words)` is gm/mentions.py's answer to who the noun means. When it
    has one it decides: the noun is swapped only when it means the player — the two
    guards above were guesses at exactly that question.

    `grounded` is the engine's own words for the beat (its tells). A creature noun
    they use names something the engine knows, never the player — the engine calls the
    player by name. Playtest 2026-11-17 #37: the tell read "a door leads to the beast's
    pool", the dungeon's boss two rooms away, so nobody in the scene was a creature; the
    page read "two stuck wooden doors lead to your pool" and "The roar of you in the pool".
    """
    if not text or not pc_name or not others_are_people:
        return text, []
    swapped: list[str] = []
    named = {m.group(2).lower() for m in _CREATURE_NOUNS.finditer(grounded or "")}

    def _swapper(run: str):
        def _swap(m):
            lo = max(run.rfind(".", 0, m.start()), run.rfind("!", 0, m.start()),
                     run.rfind("?", 0, m.start())) + 1
            ends = [i for i in (run.find(".", m.end()), run.find("!", m.end()),
                                run.find("?", m.end())) if i >= 0]
            sentence = run[lo:(min(ends) + 1) if ends else len(run)]
            if m.group(2).lower() in named:
                return m.group(0)
            meant = whose(sentence, m.group(0)) if whose else None
            if meant is not None:
                if meant != pc_ref:
                    return m.group(0)
            elif _SECOND_PERSON.search(sentence):
                return m.group(0)
            elif acting and _CLAUSE_OPENS.search(run[lo:m.start()]):
                return m.group(0)
            swapped.append(m.group(2).lower())
            return pc_name
        return _swap

    # Narration only: a man who SAYS "you beast" is in character, and his line is his.
    out = [run if said else _CREATURE_NOUNS.sub(_swapper(run), run)
           for said, run in speech.split(text)]
    return "".join(out), swapped


_APPEARANCE = re.compile(
    r"\b(?:hair|eyes?|face|scar\w*|beard\w*|tall|short|thin|broad|heavy|lean|gaunt|"
    r"stocky|wiry|skin|grey|gray|dark|pale|old|young|weathered|lined|hooded|cloak\w*|"
    r"coat|apron|tunic|robes?|dress|shawl|boots|hands?|jaw|nose|teeth|tusks?|ears?|"
    r"braid\w*|bald|stubble|freckl\w*|tattoo\w*|limp\w*|hunch\w*|squint\w*|"
    r"one-eyed|missing|ring\w*|leather|fur|feather\w*|scales?|horns?|snout|muzzle|"
    r"whiskers|paws?|claws?|fangs?|wings?|tail)\b", re.I)


def faceless(text: str, phrase: str) -> bool:
    """Whether a newly booked person appears with no appearance at all: none of the
    sentences naming them carry a word for what they look like or wear.

    "The woman is not described at all" (2026-09-18): a paragraph on the room, of the
    woman only her gaze and manner. The body checks stop the WRONG body; this is the one
    that requires a body.

    Found by the page's word for them (`checks._people.head_of`), never the last word of
    the name: "the watchman waving traffic through" was looked for as "through" (item 4,
    2026-09-28).

    And a gaze, a gesture or one thing worn is not a description (`_describes`).
    Measured on the Bobby corpus the same day: the watchman's first beat said only "the
    heavy leather of his gloves creaking", the opening only "his eyes fixed on the
    wagon" — each counted as describing him, so the world's own face for him (an Orc,
    hair like wet rope, ink on the knuckles) was owed on no beat until the last-word
    rule tripped over "the way through" two turns later."""
    from .checks._people import names_person

    about = [s for s in _sentences(unquoted(text)) if names_person(s, phrase)]
    if not about:
        return False
    return not any(_describes(s) for s in about)


# The appearance words that are a body rather than something worn, and the gaze and
# gesture uses of a body word. A body word describes; worn things describe only in pairs
# (a coat and boots), because one — "the leather of his gloves" — is a detail of a scene,
# not a person the next beat can picture.
_WORN = frozenset({"hooded", "coat", "apron", "tunic", "robe", "robes", "dress", "shawl",
                   "boots", "leather"})
_NOT_ALONE = frozenset({"heavy", "dark", "missing", "lined", "short", "ring", "rings"})
_GESTURE = re.compile(
    r"\b(?:eyes?|hands?|gaze)\s+(?:\w+ly\s+)?(?:\w+(?:s|ed|ing)|narrow|widen|fixed|rest|"
    r"meet|lock|dart|flick|drift|settle|linger|land|flash|stay|go|move|find|follow|"
    r"trace|scan|sweep|shift|drop|fall|close|open|glint|gleam|light|burn)\b", re.I)
# A body word that is nobody's looks (playtest 2026-11-20, shadow-0105 on): "You square
# your shoulders and FACE the clockwork spy" was kept as the spy's first description and
# shown every beat after as "the page said:", because "face" the verb counted as a face.
# The verb takes its object straight after it; and what follows "your" is the player's own
# body, which describes the player, not the person the sentence names.
_NOT_THEIR_BODY = re.compile(
    r"\bfac(?:e|es|ed|ing)\s+(?:the|a|an|you|him|her|them|it|me|us|his|their|its|your|"
    r"down|off|up|away|forward|each)\b|\byour\s+(?:\w+\s+)?\w+", re.I)


def _describes(sentence: str) -> bool:
    """Whether one sentence carries what somebody looks like: a body word that is not
    a gaze or a gesture, or two different things they wear."""
    gestures = [m.span() for m in _GESTURE.finditer(sentence)]
    gestures += [m.span() for m in _NOT_THEIR_BODY.finditer(sentence)]
    worn: set[str] = set()
    for m in _APPEARANCE.finditer(sentence):
        if any(a <= m.start() < b for a, b in gestures):
            continue
        w = m.group(0).lower()
        if w in _NOT_ALONE:
            continue
        if w in _WORN or w.startswith(("cloak", "ring")):
            worn.add(w)
            continue
        return True
    return len(worn) >= 2


def describing_sentences(text: str, phrase: str) -> list[str]:
    """The narration sentences that name this person and describe them, in order — what
    `Actor.described_as` keeps of the page's first description (item 16.7)."""
    from .checks._people import names_person

    return [s for s in _sentences(unquoted(text))
            if names_person(s, phrase) and _describes(s)]


def _respell_known(text: str, found: list[str], known) -> tuple[str, list[str]]:
    """A flagged name that is a known name misspelt is that person, written right: (text,
    the names still unknown).

    Playtest 2026-11-15 #73: the matter slot wrote "Word reaches you from Lyra Lyraxs",
    one letter short of Lyra Lyraxys, and the un-namer made her "the stranger". A word
    counts as a known one at a close spelling (difflib ratio 0.85, five letters or more:
    "lyraxs" against "lyraxys" is 0.92), and only when it is the only close one, so two
    people with near names are never guessed between."""
    import difflib

    words = {}
    for name in known or ():
        for w in re.findall(r"[A-Za-z][A-Za-z'’-]+", str(name)):
            if len(w) >= 5 and w[:1].isupper():
                words.setdefault(w.lower(), w)
    keep: list[str] = []
    for n in found:
        fixed = []
        for w in n.split():
            low = w.lower()
            if low in words:
                fixed.append(words[low])
                continue
            near = difflib.get_close_matches(low, list(words), n=2, cutoff=0.85)
            if len(w) < 5 or len(near) != 1:
                fixed = []
                break
            fixed.append(words[near[0]])
        if fixed and " ".join(fixed) != n:
            text = re.sub(rf"\b{re.escape(n)}\b", " ".join(fixed), text)
        else:
            keep.append(n)
    return text, keep


# A determiner or possessive straight before a word: what follows it, with a lowercase
# noun after, is a thing's name used as a word ("your Lucerne hammer", "a Tengu trader").
_ATTRIBUTIVE_BEFORE = re.compile(r"\b(?:your|his|her|their|my|our|its|a|an)\s+$", re.I)

# A number or quantifier straight before a capitalised word: it is a KIND being counted,
# never one person — "the two Orcs", "six Glow Motes", "several Tengu". The un-namer's
# descriptors are all one person, so swapping one in there can only make grammar soup:
# owner 2026-11-28 (the pt-brawl live run), "The two Orcs trade heavy blows" shipped as
# "The two the stranger trade heavy blows". Before this, each such case was patched by
# adding the one word to `known` (Glow Motes, 2026-11-20 #12); this reads the shape, so
# any counted kind is covered, known or not.
_COUNTED_BEFORE = re.compile(
    r"\b(?:\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozen|"
    r"dozens|score|both|several|many|few|some|all|most|more|other|pair\s+of|"
    r"couple\s+of|band\s+of|group\s+of|knot\s+of|crowd\s+of|handful\s+of|"
    r"pack\s+of|gang\s+of)\s+$", re.I)


def plurals(word: str) -> set[str]:
    """The regular plurals of a kind word, for the names a people or race is written in:
    "Orc" → "Orcs", "Elf" → "Elves", "Half-Elf" → "Half-Elves", "Dwarf" → "Dwarves"
    and "Dwarfs". A people the world names in the singular is still that people in the
    plural; the un-namer read "Orcs" as an invented person because only "Orc" was known
    (owner 2026-11-28)."""
    w = str(word or "").strip()
    if not w or not w[-1:].isalpha():
        return set()
    low = w.lower()
    out = {w + "s"}
    if low.endswith(("s", "x", "z", "ch", "sh")):
        out = {w + "es"}
    elif low.endswith("y") and low[-2:-1] not in "aeiou":
        out = {w[:-1] + "ies"}
    elif low.endswith("fe"):
        out = {w[:-2] + "ves"}
    elif low.endswith("f"):
        out |= {w[:-1] + "ves"}
    elif low.endswith("man"):
        out |= {w[:-3] + w[-3] + "en"}
    return out


def unname_strangers(text: str, known: set[str], *, who=None,
                     describe=None) -> tuple[str, list[str]]:
    """Take first-appearance invented people off the page.

    `who(name, sentence)` says who a flagged name belongs to (a scene ref, "thing", or
    anything else for nobody here); `describe(ref)` gives that person's description.
    Without them every flagged person's sentence is cut: never a placeholder word.

    Names the engine knows stay; so do a legacy campaign's established people (the caller
    widens `known` with them). Everything else is somebody the model conjured this turn,
    and they leave before the player ever meets them — which is also what stops them
    recurring, because the transcript the next turn reads never contains them.

    Span edits on the original text, never a sentence re-join: the first version split
    into sentences and glued them back with spaces, and "Stay back, Kaida!' the guard
    shouts" came out with a stray space inside the closing quote.
    """
    found = invented_names(text, known)
    # A name somebody gives for THEMSELF is a name given in play, not one the narrator
    # conjured. Measured 2026-09-25: `"Name's Vorn," he says, and Vorn grins` came back
    # as `"the stranger," he says, and the onlooker grins` — his own introduction
    # rewritten, and one man given two descriptors. This runs in `_groom`, BEFORE
    # `apply_introductions` reads the beat, so a self-given name was struck before
    # anything could record it (item 12 of 2026-09-18 had the same root). Every
    # occurrence of such a name is left for the introductions to take. A name spoken
    # ABOUT somebody else ("Stay back, Kaida!") is still the narrator's invention.
    given = {w for _, name in introductions(text) for w in name.split()}
    found = [n for n in found if not (set(n.split()) & given)]
    text, found = _respell_known(text, found, known)
    if not found:
        return text, []
    known_words = {w.lower() for name in known for w in _WORD.findall(name.lower())}

    alt = "|".join(re.escape(n) for n in found)
    run = re.compile(rf"\b(?:{alt})(?:\s+(?:{alt}))*(['’]s)?\b")

    # (start, end, matched, possessive) in absolute offsets, with each match extended
    # leftward over adjacent capitalised tokens the detector's sentence-initial blind
    # spot missed — "Serath Vale" where only "Vale" was flaggable is one person, and
    # half-replacing him gave "Serath the stranger".
    spans: list[tuple[int, int, str, str]] = []
    for m in run.finditer(text):
        start = m.start()
        while True:
            lead = _CAP_TOKEN_BEFORE.search(text[:start])
            if not lead:
                break
            token = lead.group(1)
            stem = re.sub(r"['’]s$", "", token.lower())
            # The stem too, or "There's Glimble" swallows "There's" — "there" is on the
            # not-a-name list but "there's" is not.
            if (token.lower() in known_words or stem in known_words
                    or token.lower() in _NOT_A_NAME or stem in _NOT_A_NAME):
                break
            if _opens_sentence(text, lead.start(1)) and token.lower() not in _TITLES:
                break               # "Yesterday Vorgath came": not one name
            start = lead.start(1)
        spans.append((start, m.end(), text[start:m.end()], m.group(1) or ""))

    if not spans:
        return text, []

    # Sentences that name a place get cut whole rather than repaired into nonsense.
    sentence_spans = [sm.span() for sm in _SENTENCE.finditer(text)]

    def _sentence_of(pos: int) -> tuple[int, int]:
        for lo, hi in sentence_spans:
            if lo <= pos < hi:
                return lo, hi
        return pos, pos

    def _not_a_name(token: str) -> bool:
        low = token.lower()
        stem = re.sub(r"['’]s$", "", low)
        return low in _NOT_A_NAME or stem in _NOT_A_NAME or \
            re.split(r"['’]", low)[0] in _NOT_A_NAME

    # Never substitute INSIDE a capitalised noun phrase (2026-09-30, item 11). "the Great
    # Cathedral" with only "Cathedral" flagged shipped as "the Great the stranger" — six
    # copies in the 2026-09-25 recording — and "the Velvet Veil" with only "Velvet"
    # flagged as "the stranger Veil", twice in Dace's save. The phrase is read whole: led
    # by an article it is a named thing — a building, an inn, an order — and is left as
    # written; led by a title or another name it is one person, and all of it goes.
    phrased: list[tuple[int, int, str, str]] = []
    for start, end, matched, poss in spans:
        lo_p, hi_p = start, end
        while True:
            lead = _CAP_TOKEN_BEFORE.search(text[:lo_p])
            if not lead or _not_a_name(lead.group(1)):
                break
            # A sentence's first word is capitalised whatever it is ("Yesterday Vorgath
            # came") — part of the phrase only when it is a title.
            if _opens_sentence(text, lead.start(1)) and lead.group(1).lower() not in _TITLES:
                break
            lo_p = lead.start(1)
        while True:
            tail = _CAP_TOKEN_AFTER.match(text, hi_p)
            if not tail or _not_a_name(tail.group(1)):
                break
            hi_p = tail.end(1)
        if (lo_p, hi_p) != (start, end) or len(text[lo_p:hi_p].split()) >= 2:
            if re.search(r"\b(?:the|an?)\s+$", text[:lo_p], re.I):
                continue           # "the Great Cathedral": a named thing, left be
            start, end = lo_p, hi_p
            matched = text[start:end]
            tail = re.search(r"(['’]s)$", matched)
            poss = tail.group(1) if tail else ""
        phrased.append((start, end, matched, poss))
    spans = phrased

    cut: list[tuple[int, int]] = []
    keep: list[tuple[int, int, str, str]] = []
    for start, end, matched, poss in spans:
        lo, hi = _sentence_of(start)
        if _PLACE_BEFORE.search(text[lo:start]):
            # Take the orphan closing quote with the sentence, or "'There's Glimble at
            # the corner of Wind and Elm.'" leaves a floating "'" glued to what remains.
            while hi < len(text) and text[hi] in "\"“”'‘’ ":
                hi += 1
            if (lo, hi) not in cut:
                cut.append((lo, hi))
        else:
            keep.append((start, end, matched, poss))

    # Who a flagged name belongs to, asked once per name (`who`): a scene ref, "thing"
    # (a place, an object, a group: left exactly as written), or anything else (a person
    # who is not here). Owner 2026-11-28: never a placeholder — the descriptors this used
    # to paste in ("the stranger", "the onlooker", "the passer-by") read badly everywhere
    # they landed. A name attached to somebody in the scene becomes that person's own
    # description; a name that is nobody here takes its sentence with it, because there
    # is nobody to describe and the narrator must not assert a person who does not exist.
    resolved: dict[str, str] = {}

    def _whose(stripped: str, at: int) -> str:
        key = stripped.strip().lower()
        if key not in resolved:
            lo, hi = _sentence_of(at)
            try:
                resolved[key] = str(who(stripped.strip(), text[lo:hi]) or "") if who else ""
            except Exception:  # noqa: BLE001 - an unanswered question is an unknown name
                resolved[key] = ""
        return resolved[key]

    def _cut_sentence(at: int) -> None:
        lo, hi = _sentence_of(at)
        while hi < len(text) and text[hi] in "\"“”'‘’ ":
            hi += 1
        if (lo, hi) not in cut:
            cut.append((lo, hi))

    replaced: set[str] = set()
    plain: list[tuple[int, int, str]] = []
    absent: list[tuple[int, int]] = []
    for start, end, matched, poss in keep:
        stripped = re.sub(r"['’]s$", "", matched)
        # A count or a possessive in front ("the two Orcs", "your Lucerne hammer") makes
        # the word a kind or a thing, never one person: lowercased into a plain noun,
        # which asserts nobody (owner 2026-11-28; owner bug 2026-11-17 #8).
        if not poss and (_COUNTED_BEFORE.search(text[:start])
                         or _ATTRIBUTIVE_BEFORE.search(text[:start])
                         and re.match(r"\s+[a-z]", text[end:])
                         or re.search(r"\b(?:your|his|her|their|my|our|its)\s+$",
                                      text[:start], re.I)):
            plain.append((start, end, matched.lower()))
            continue
        article = re.search(r"\b(?:the|a|an)\s+$", text[:start], re.I)
        if article and not poss and matched.endswith("s") \
                and not matched.endswith(("ss", "us", "is", "'s", "’s")):
            # "the Orcs", "the Sisters": a plural after an article is a group or a kind.
            plain.append((start, end, matched.lower()))
            continue
        res = _whose(stripped, start)
        if res == "thing":
            continue                       # a place or an object: left as written
        label = str(describe(res) or "") if (describe and res and res != "absent") else ""
        replaced.add(matched)
        if not label and matched.endswith(("'s", "’s")):
            # Somebody's men, somebody's cart: the owner goes and the thing stays, which
            # asserts nobody — "the Reeve's men" → "the men" (2026-09-18, item 11).
            tail = end + (1 if text[end:end + 1] == " " else 0)
            plain.append((article.end(), tail, "") if article
                         else (start, end, "The" if _opens_sentence(text, start) else "the"))
            continue
        if not label:
            _cut_sentence(start)
            absent.append((start, end))
            continue
        before = text[:start].rstrip()
        if before.endswith(",") and re.match(r"\s*[,.!?;:\"“”'‘’]", text[end:] or "."):
            # Direct address — "Stay back, Vorgath!" — takes the description bare of its
            # article: "Stay back, caravan guard!". Only when the name closes its clause:
            # "Later, Vorgath grins" is not address.
            replacement = re.sub(r"^(?:the|a|an)\s+", "", label, flags=re.I)
        else:
            replacement = label
            head = text[max(0, start - 24):start]
            if not head.strip() or re.search(r"[.!?]\s*[\"“”'‘’]?\s*$", head):
                replacement = replacement[0].upper() + replacement[1:]
        replacement += poss if matched.endswith(("'s", "’s")) and stripped else ""
        # The article already in front is the description's own: "the Reeve's men" was
        # "the the stranger men" once (2026-09-18, item 11). A description with its own
        # article replaces the old one; one without (a proper name) keeps nothing extra.
        if article:
            plain.append((article.start(), end, replacement))
        else:
            plain.append((start, end, replacement))

    # A cut leaves one space behind, not nothing — gluing "leans in." to "He waits."
    # is what nothing produced.
    edits: list[tuple[int, int, str]] = [(lo, hi, " ") for lo, hi in cut]
    edits += [(a, b, r) for a, b, r in plain
              if not any(lo <= a < hi for lo, hi in cut)]
    replaced = sorted(replaced)

    out = text
    for start, end, replacement in sorted(edits, key=lambda e: -e[0]):
        out = out[:start] + replacement + out[end:]
    out = re.sub(r"  +", " ", out).strip()
    if (not out or not re.search(r"[a-zA-Z]", out)) and absent:
        # The cut would leave nothing: the whole beat is about somebody who is not here.
        # Plain English then, never a placeholder title: "someone" (owner 2026-11-28).
        out = text
        for start, end in sorted(absent, key=lambda e: -e[0]):
            word = "Someone" if _opens_sentence(text, start) else "someone"
            out = out[:start] + word + out[end:]
        out = re.sub(r"  +", " ", out).strip()
    if not out or not re.search(r"[a-zA-Z]", out):
        return text, []
    return out, replaced


def established_names(earlier: list[str] | None, minimum: int = 2) -> set[str]:
    """Names woven into the campaign before the un-naming backstop existed.

    A capitalised token appearing in `minimum`+ distinct earlier GM beats is part of this
    campaign's fiction — Vorgath and Lyra are in sixty turns of one live save — and
    retroactively scrubbing an established person mid-conversation is its own
    people-out-of-thin-air weirdness, run backwards.

    Player beats deliberately do not count. The measured Glimble case shipped "Head to
    Glimble's immediately" as a suggestion chip; one click would have laundered the
    invention into permanence. And because `unname_strangers` stops new names ever
    shipping once, this set can only be reached by pre-fix saves — which is the right
    set, and shrinks to nothing on campaigns started after today.
    """
    counts: dict[str, int] = {}
    for beat in (earlier or []):
        for tok in set(re.findall(r"\b[A-Z][a-zA-Z'’-]{2,}\b", beat or "")):
            counts[tok] = counts.get(tok, 0) + 1
    return {t for t, n in counts.items() if n >= minimum}


# --- the narrator in the scene: the deterministic end of it ------------------------------

# Sentences that report a written thing — a note, a sign, an inscription — legitimately
# carry first person in narration and are not the narrator slipping in.
_WRITTEN_ARTIFACT = re.compile(
    r"\b(?:reads?|inscribed|carved|etched|scrawled|written|note|letter|sign|plaque)\b",
    re.I)
_FIRST_TO_SECOND = {
    "me": "you", "my": "your", "myself": "yourself",
    "i": "you", "i'm": "you're", "i'll": "you'll", "i've": "you've", "i'd": "you'd",
}
_FP_TOKEN = re.compile(r"\b(?:i'm|i'll|i've|i'd|i|me|my|myself)\b", re.I)


def second_person_narrator(text: str) -> tuple[str, list[str]]:
    """Turn the narrator's first person back onto the player, where it can be done
    safely.

    The measured cases, in the order they taught this function: "Lyra stands beside me,
    her gaze scanning every detail of my image" (me/my — the original), then "As I push
    aside the tangled branches and leaves, I find myself face-to-face with a dense
    thicket" — which shipped, because a sentence containing nominative I used to be
    skipped whole on the theory that "I draw my blade" half-swapped would be worse than
    the defect. The theory was right and the conclusion wrong: the fix for
    half-swapping is swapping the *whole* set — I/I'm/I'll/I've/I'd with me/my/myself —
    with the two verb agreements English actually demands (am→are, was→were), so no
    sentence can come out half-turned.

    Speech keeps its first person by span, not by guesswork: any sentence overlapping a
    `speech.spans` quotation is left alone, which protects multi-sentence dialogue in single
    quotes — the shape the old per-sentence quote-character checks could not see.
    Written artifacts (a note that reads "I will come at dusk") stay exempt, and "mine"
    stays unswapped: it is a hole in the ground far more often than a pronoun in this
    genre.
    """
    if not text:
        return text or "", []
    protected = speech.spans(text)
    out: list[str] = []
    swapped: list[str] = []
    changed = False
    for m in _SENTENCE.finditer(text):
        s, lo, hi = m.group(0), m.start(), m.end()
        touches_speech = any(qlo < hi and lo < qhi for qlo, qhi in protected)
        if (not touches_speech
                and '"' not in s and "“" not in s and "”" not in s
                and not speech.opens(s)
                and not _WRITTEN_ARTIFACT.search(s)):
            first_alpha = next((i for i, ch in enumerate(s) if ch.isalpha()), -1)

            def _swap(mt: re.Match, _first: int = first_alpha) -> str:
                low = mt.group(0).lower()
                new = _FIRST_TO_SECOND[low]
                swapped.append(low)
                # Sentence-position-aware, not case-aware: "I" is capitalised wherever
                # it stands, so copying its case would write "as You push" mid-clause.
                return new.capitalize() if mt.start() == _first else new

            fixed = _FP_TOKEN.sub(_swap, s)
            fixed = re.sub(r"\b([Yy]ou) am\b", r"\1 are", fixed)
            fixed = re.sub(r"\b([Yy]ou) was\b", r"\1 were", fixed)
            if fixed != s:
                changed = True
            s = fixed
        out.append(s.strip())
    if not changed:
        return text, []
    return " ".join(out), sorted(set(swapped))


# The stock hand-back the worked examples used to end on. Nothing writes it since the
# owner's 2026-11-28 ruling (beats end on the scene, `end_on_the_scene`); it is kept so
# a passage a model wrote with it can still be recognised (`agent`, `companions`).
HAND_BACK = "What do you do?"


# Where a sentence may end: terminal punctuation, then any closing quotes or brackets.
_SENTENCE_END = re.compile(r"(?:[.!?…]+)[\"'”’)\]]*(?=\s|$)")
_CLOSERS = {"\"": "\"", "“": "”", "‟": "”", "'": "'", "‘": "’"}


def ends_unfinished(text: str) -> bool:
    """Whether a beat stops mid-sentence: it does not end on terminal punctuation (closing
    quotes and brackets allowed after it), nor on the close of a quotation."""
    said = str(text or "").rstrip()
    if not said:
        return False
    if re.search(r"[.!?…][\"'”’)\]]*$", said):
        return False
    spans = speech.spans(said)
    if spans and spans[-1][1] == len(said) and said[-1] in "\"'”’" \
            and said[-1] in _CLOSES.get(said[spans[-1][0]], ""):
        return False            # it ends on a closed quotation: "…'Go home,'" is whole
    # A quotation opened with one mark and "closed" with another is not closed. Item 19,
    # 2026-10-03: a double-quoted line cut off mid-word as "…see if they'll sell you a'"
    # — the stray apostrophe ended the text, an unclosed span ran to the end, and the beat
    # read as finished, so it shipped as "…sell you a'. What do you do?".
    return True


# Which marks may close a quotation each opening mark begins (straight quotes close
# themselves; a curly opener takes its own closer or, from a tidy-minded model, a
# straight one).
_CLOSES = {"\"": "\"”", "“": "”\"", "‟": "”\"", "'": "'’", "‘": "’'", "’": "’'"}


def trim_unfinished(text: str) -> tuple[str, str]:
    """(the beat cut back to its last complete sentence, what was cut) — ("", "") cut
    when it was finished, or when no complete sentence would be left.

    Measured on the 2026-09-30 playtest (item 6): the rewrite ran with a 1,600-character
    grammar ceiling and Ollama closed the string at exactly 1,600 characters, mid-word —
    "…They don't wait for you to pick it up. They'" — and `ensure_hand_back` added
    ". What do you do?" to the fragment. A grammar's `maxLength` closes the JSON cleanly,
    so the reply parses and says nothing about having been cut: the finish reason a
    hosted API would report is not there to read, and the structural check is the only
    one left (the standard advice for truncated structured output when the finish
    metadata cannot tell: check the content's own completeness before trusting it).

    A cut that lands inside a quotation keeps the line's words up to its last full stop
    and closes the quotation with the mark that opened it, so no quote is left open."""
    raw = str(text or "")
    said = raw.rstrip()
    if not ends_unfinished(said):
        return raw, ""
    ends = [m.end() for m in _SENTENCE_END.finditer(said)]
    if not ends:
        return raw, ""
    at = ends[-1]
    kept, gone = said[:at], said[at:].strip()
    # Inside a quotation that the cut leaves open: close it with its own mark.
    opener = None
    for a, b in speech.spans(said):
        if a < at < b:
            opener = said[a]
            break
    if opener is None:
        # A single quote whose close the truncation took is not a span at all: find an
        # opener in the last sentence's stretch with no close after it.
        last = max(kept.rfind("\n\n"), 0)
        tail = kept[last:]
        mark = None
        for m in re.finditer(r"(?:^|(?<=[\s(\[—–-]))(['‘\"“])(?=\S)", tail):
            mark = m
        if mark is not None and not any(a <= last + mark.start() < b
                                        for a, b in speech.spans(kept)):
            opener = mark.group(1)
    if opener is not None:
        kept += _CLOSERS.get(opener, opener)
    return kept, gone


def end_on_the_scene(text: str) -> tuple[str, str]:
    """The beat finished on the scene: (text, the closing question taken off or "").

    The owner, 2026-11-28 (card 5): "What do you do?" is removed entirely, and beats end
    on the scene. Measured on the 2026-11-27 playtests: 29 of her 29 prose beats and 52
    of the owner's 55 ended on it, appended by this function's predecessor
    (`ensure_hand_back`) whenever the model had not asked a question itself. The input
    box is the hand-back, as the ">" prompt is in every Infocom and Inform game, so the
    narrator never asks; a closing question it writes anyway is taken off, as
    `drop_hand_back` takes one off a death page. Never one inside a quotation: somebody
    asking aloud is their line, not the narrator's.

    A beat that trails off mid-sentence is still cut back to its last whole sentence,
    and only when there is none does the fragment get a full stop — "almost. alive" and
    friends are what the model does when it runs out of budget (2026-09-30, item 6).
    """
    said = (text or "").rstrip()
    if not said:
        return text, ""
    trimmed, cut = trim_unfinished(said)
    if cut:
        said = trimmed.rstrip()
    # Closing quote marks do not count as missing punctuation: a beat ending on
    # "...remains unclear.'" has its stop inside the speech. A quote handed back on its
    # comma is closed on a stop inside the quote: "He waits by the door. 'Go home,'"
    # (docs/fix-plan-2026-09-30.md, Lane A).
    bare = said.rstrip("\"“”'‘’")
    if bare.endswith(",") and len(bare) < len(said):
        said = bare[:-1] + "." + said[len(bare):]
    elif bare[-1:] not in (".", "!", "?", "…", ""):
        said += "."
    gone = []
    while True:
        kept, q = drop_hand_back(said)
        # Never down to nothing: a beat that is only a question keeps it.
        if not q or not kept.strip():
            break
        said, gone = kept, gone + [q]
    return said, " ".join(reversed(gone))


def drop_hand_back(text: str) -> tuple[str, str]:
    """The beat's closing question taken off, for a beat that hands nothing back: the
    player's character is dead, and the death screen takes the turn (`views.
    _the_player_died`). Returns (text, the question removed or "").

    Measured on the final rerun of 2026-11-05: all 7 gallows pages ended "What do you
    do?" after "You are hanged for murder", the condemned offered a turn he no longer has
    ("You die for the crime of murder. What do you do?"). `ensure_hand_back` is not asked
    on such a beat; this takes off one a slot or a free narrator wrote itself.

    Read off the text's shape, never its words: the final sentence when it ends on "?"
    (`_closing_question`), and never one inside a quotation — a question somebody asks
    aloud is their line, not the narrator's hand-back."""
    span = _closing_question(text)
    if span is None:
        return text, ""
    mark = span.end() - 1
    if any(a <= mark < b for a, b in speech.spans(text)):
        return text, ""
    # The question's span starts after the last stop, so it may open on the closing
    # quote of a line before it ('He asks, "Where to?" Will you answer?'): that mark stays.
    raw = span.group()
    start = span.start() + len(raw) - len(raw.lstrip("\"'”’ "))
    gone = text[start:span.end()].strip()
    return " ".join((text[:start] + text[span.end():]).split()), gone


# --- prose that contradicts the engine ---------------------------------------------
#
# The third law says the narrator is fed tells and nothing else about mechanics. It does
# not say the narrator cannot write mechanics anyway, and when a turn produces no tells
# there is nothing to contradict it with — so it invents.
#
# Reported 2026-09-17, and the day's `attack: actor null` bug made it vivid: seven
# rejected attempts, no roll of any kind, and prose describing a guard whose "scream is
# cut short as the air is forced from his lungs" and who "collapses forward into the
# dirt" — while the scene list beside it showed that guard at 11/11, unhurt, standing.
# The player's own summary: "no rolls were done at all and combat never happened."
#
# Detected by comparing what the prose asserts against what the engine holds, because
# every other shape of fix on this project has failed: the brief already tells the model
# who is alive, and instructing it not to kill them is the instruction-volume trap.
#
# Bound to a name, never floating. "his voice dies", "the sound falls away" and "the
# light collapses" are all ordinary prose, and a detector that read the verb without
# asking who it was about would refuse the narrator its own language.
_FELLED = re.compile(
    r"\b(?:dies|died|dying|dead|killed|kills|slain|slays|lifeless|corpse|body|"
    r"collapses?|collapsed|crumples?|crumpled|slumps?|slumped|"
    r"drops?\s+(?:dead|to\s+the\s+(?:ground|floor|cobbles|dirt))|"
    r"falls?\s+(?:dead|lifeless|limp|still|unconscious)|"
    r"goes\s+(?:limp|still|slack)|"
    r"hits?\s+the\s+(?:ground|floor|cobbles|dirt))\b", re.I)

# A part of somebody falling that is not somebody falling. Measured 2026-10-03 (item 20):
# "The clerk’s eyes drop to the floor for a heartbeat, as if measuring the distance
# between your voice and his ears, before he looks back up" read as the clerk "down or
# dead", and the turn spent a polish call on a clerk who was looking at his shoes. Eyes,
# a gaze, a voice, a face or a pair of shoulders can drop, fall, die away, go slack or
# slump without the body under them doing anything at all; the subject is what says
# which, so the phrase is lifted out before `_FELLED` reads the sentence. A body part
# that only falls when its owner does ("his head hits the floor") is not on the list.
_PART_FALLS = re.compile(
    r"\b(?:eyes?|gaze|glance|look|stare|attention|voice|tone|words?|smile|grin|face|"
    r"expression|shoulders|eyelids|lids|lashes|brows?)\s+(?:\w+\s+){0,2}?"
    r"(?:drops?|dropped|dropping|falls?|fell|falling|dies|died|dying|"
    r"slumps?|slumped|slumping|goes|went|going|go|collapses?|collapsed)"
    r"(?:\s+(?:dead|lifeless|limp|still|slack|away|to\s+the\s+\w+))?\b", re.I)


def felled(sentence: str) -> bool:
    """Whether a sentence has somebody going down — not their eyes, voice or shoulders."""
    return bool(_FELLED.search(_PART_FALLS.sub(" ", str(sentence or ""))))

# A place going about its business. Harmless prose, and the one thing a square with
# bodies in it is not doing.
#
# Reported 2026-09-17 with the scene list beside it — `man (c7) - dead`, `guards (c8) -
# dead`, the crowd scattering — under a turn that opened: "The market of Vyrakon is a
# cacophony of commerce - the rhythmic thud of hammers on anvils, the sharp cries of
# vendors hawking salt and textiles, and the heavy, earthy scent of livestock." The
# player's verdict: "the place was a screaming mess and it's doubtful anyone would have
# been shopping."
#
# The model was not ignorant of it — the same paragraph later names "the fleeing
# bystanders" and "the dying guard". It opened on a stock description of the location
# and only then remembered the scene, which is why this is a finding about the prose
# rather than a gap in the brief.
_BUSINESS_AS_USUAL = re.compile(
    r"\b(?:cacophony\s+of\s+commerce|bustling|bustle|hawking|hawkers?|haggling|haggles?|"
    r"browsing|shoppers?|shopping|going\s+about\s+(?:their|its)\s+business|"
    r"business\s+as\s+usual|the\s+usual\s+(?:crowd|din|noise|trade)|"
    r"trade\s+continues|market\s+day|merry|cheerful|laughter\s+(?:rings|drifts)|"
    r"idle\s+chatter|lively)\b", re.I)

# Hurt, short of felled. Kept separate because the threshold is different: a narrator
# may say somebody is bleeding when they have taken a point, and may not say it when
# nothing has touched them at all.
_WOUNDED = re.compile(
    r"\b(?:wounded|bleeding|bleeds|blood\s+(?:pours|runs|spurts|sprays)|"
    r"staggers?|staggered|reels?|reeled|cries?\s+out|screams?|howls?\s+in\s+pain|"
    r"shattered|broken|cracks?\s+(?:open|apart)|gashed|torn\s+open|"
    # Fire and impact, the two harms a spell's damage roll narrates and the wound words
    # above never held: the burned man of item 22.4 was "scorched", "blackened by soot"
    # and "thrown backward", and passed as unhurt. Past forms only — "a burning torch"
    # beside a guard is a torch.
    r"burned|burnt|scorched|singed|seared|charred|blistered|blackened\s+by|"
    r"thrown\s+(?:back|backward|backwards|clear)|knocked\s+(?:back|down|flat)|"
    r"(?:gasps?|groans?|growls?)\s+(?:of|in|with)\s+pain)\b", re.I)


def _name_stems(name: str) -> list[str]:
    """The distinctive words of a name, singular and plural both.

    Matched on words rather than the whole string because the scene calls somebody "the
    crier working through the notices" and the prose calls them "the crier" — comparing
    full strings sees two different people.

    And on stems because of the case this was written for: the scene named the actor
    `guards` and the prose wrote "the guard's scream is cut short". Without the stem the
    detector reads those as two different people and passes a death it should have
    caught, which is exactly the way a checker fails silently.

    And the head noun whatever its length (`checks._people.head_of`): the four-letter
    floor below dropped "man", so "the man in a stained leather jerkin" was found only by
    "stained", "leather" and "jerkin" — and the beat that burned him said "the man"
    (item 22.4, 2026-09-28).
    """
    from .checks._people import head_of

    stems = []
    for w in _WORD.findall(name.lower()):
        w = w.strip("'")
        if len(w) <= 3 or w in _NOT_A_NAME:
            continue
        stems.append(w[:-1] if w.endswith("s") and len(w) > 4 else w)
    head = head_of(name)
    if head and " " not in head and head.islower() and head not in stems \
            and head not in _NOT_A_NAME:
        stems.append(head)
    return stems


def _sentences_about(text: str, name: str) -> list[str]:
    """Every sentence in already-unquoted prose that names this actor."""
    stems = _name_stems(name)
    if not stems:
        return []
    # Built with `chr(92)` rather than typed. The first version of this line went
    # in through a shell heredoc and both word boundaries arrived as literal
    # backspace bytes - CLAUDE.md's "bash heredocs mangle backslashes", which it
    # says has already cost this project real time twice. The regex still compiled
    # and matched nothing, so the detector passed a death it should have caught
    # and looked from the outside exactly like a detector that worked.
    edge = chr(92) + "b"
    hit = re.compile(edge + r"(?:" + "|".join(re.escape(x) for x in stems)
                     + r")(?:s|es)?" + edge, re.I)
    return [s for s in _SENTENCE.findall(text or "") if hit.search(s)]


def _sentences_about_linked(text: str, name: str, state: dict) -> list[str]:
    """`_sentences_about` and the pronoun run after it (`checks._people.linked`): the
    sentence that names him, then "his face blackened by soot" and "He hits the ground",
    which name nobody. Stopped by a sentence naming anybody else in `state`. The same
    linker the truth checks read through (`_people.about`), so the two cannot disagree
    about which sentences are his (item 22.4)."""
    from .checks._people import linked

    stems = _name_stems(name)
    if not stems:
        return []
    edge = chr(92) + "b"

    def _hit(stem_list):
        return re.compile(edge + r"(?:" + "|".join(re.escape(x) for x in stem_list)
                          + r")(?:s|es)?" + edge, re.I) if stem_list else None

    mine = _hit(stems)
    other_stems = [s for n in state if str(n) != name for s in _name_stems(str(n))
                   if s not in stems]
    theirs = _hit(other_stems)
    sents = _SENTENCE.findall(text or "")
    keep = linked(sents, lambda s: bool(mine.search(s)),
                  lambda s: bool(theirs and theirs.search(s)))
    return [sents[i] for i in keep]


def _felled_question(name: str, claim: str) -> str:
    """The second read's question for one `contradicts_state` hit, with the person named
    and the pronoun allowed for.

    Probed 2026-10-17, gemma-4-12B at temperature 0, on 4 felled and 5 standing sentences
    plus the 14 "down or dead" sentences the regex had flagged in the scratch saves' live
    `unrepaired:` rows. The read back's own harm wording ("…is down — unconscious,
    collapsed or fallen and unable to fight — or dead?") said yes to 1 of the 4 felled,
    and no to the live "He cries out … and collapses against the bar": a "he" is not
    plainly the one behind the bar. Without the name, "somebody", 4/4 and 0/5, but a yes
    to "The market continues its frantic pulse around you". This wording 4/4 and 0/5, and
    of the 14 live hits kept 4 (the collapse at the bar, two crumpled or collapsed bodies,
    a steward "slumped against a pillar, his arm hanging limp") and refused the regex's
    false ones — "The wind has died down", "the smith is hunched over his anvil", "her
    body tense"."""
    who = definite(str(name))
    if claim == "hurt":
        return (f"Does this sentence say that {who} (who may be called he, she or they here) "
                f"is physically hurt — struck, wounded or burned?")
    return (f"Does this sentence say that {who} (who may be called he, she or they here) "
            f"collapses, falls, drops or is knocked to the ground — or is unconscious or "
            f"dead? Not only staggers, stumbles, reels or steps back.")


def contradicts_state(text: str, state: dict | None) -> list[tuple]:
    """Claims in the prose that the engine says are not true.

    `state` is `{name: {"alive": bool, "hurt": bool}}`, built by the caller off the live
    scene. Returns `(name, claim, sentence)` for each contradiction, so the repair can
    quote the sentence back rather than describe the problem in the abstract.
    """
    if not text or not state:
        return []
    # Speech stripped from the whole passage before anything is split into sentences. A
    # character may perfectly well SAY somebody is dead, and a quotation routinely runs
    # across a full stop — `The crier shouts, "The guard is dead, he collapsed!"` is two
    # sentences to the splitter and one utterance to a reader, so stripping per sentence
    # let the second half through as if the narrator had asserted it.
    bare_text = unquoted(text)
    out = []
    for name, how in state.items():
        if not isinstance(how, dict):
            continue
        for sentence in _sentences_about_linked(bare_text, str(name), state):
            bare = sentence
            if how.get("alive") and felled(bare):
                out.append((name, "down or dead", sentence.strip()))
                break
            if not how.get("hurt") and _WOUNDED.search(bare):
                out.append((name, "hurt", sentence.strip()))
                break
    return out


# The player striking, in the prose's own words: their weapon doing something, or
# "you" with an attack verb. Read only when the engine says the player struck no blow
# this turn — then every one of these is a blow that was somebody else's.
_YOUR_BLOW = re.compile(
    r"\b(?:your (?:blade|sword|strike|fist|fists|punch|swing|blow|attack|weapon|club|"
    r"dagger|knife|axe|spear|staff|cudgel|kick|thrust|slash|cut|jab)\b"
    r"|you (?:swing|strike|stab|slash|lunge|punch|hack|thrust|cut|kick|drive|bring|"
    r"slam|smash|bash|land|connect|hit|attack)\b)", re.I)


def wrong_hands(text: str, blows: list[dict] | None) -> list[str]:
    """Sentences that put a blow in the player's hands when the engine's tells put it
    in somebody else's.

    Measured 2026-09-18: the tell was "weapon's attack misses Torvo" — an NPC's swing —
    and the consequence read "Your blade whistles through the air, but the heavy iron
    of the guard's shield…": attacker and defender swapped, because the attacker was
    named after an object and the model read "weapon" as the player's. Agency is a fact
    of the tell: the attacker stays the subject. Fires only when the tells hold at least
    one blow and none of them is the player's.
    """
    blows = [b for b in (blows or []) if isinstance(b, dict)]
    if not blows or any(b.get("pc") for b in blows):
        return []
    return [s for s in _sentences(unquoted(text)) if _YOUR_BLOW.search(s)]


def right_hands(text: str, blows: list[dict] | None) -> tuple[str, list[str]]:
    """The deterministic backstop under `wrong-hands`: the sentences that gave the
    player somebody else's blow are cut, and the plain tell stands in their place
    once, in second person. Returns (text, the sentences cut)."""
    wrong = wrong_hands(text, blows)
    if not wrong:
        return text, []
    kept = [s for s in _sentences(text) if s not in set(wrong)]
    tell = next((str(b.get("tell") or "") for b in (blows or []) if b.get("tell")), "")
    if tell and tell not in kept:
        kept.append(tell)
    return " ".join(kept).strip(), wrong


# --- A creature's turn, told as somebody else's -------------------------------------------

_SECOND_PERSON = re.compile(r"\b(?:you|your|yours|yourself)\b", re.I)
# The glue words of a descriptor name ("man with the marked knuckles"): never the word
# that says who somebody is.
_NAME_GLUE = {"with", "in", "of", "and", "the", "a", "an", "wearing", "from", "at", "on"}
_DESCRIPTOR_JOIN = re.compile(r"^\s*(?:,\s*)?(?:with|in|wearing|in a|in the)\b", re.I)


def actor_words(name: str) -> set[str]:
    """The words that say a beat is about this actor: every word of a proper name, or a
    descriptor's head noun and its telling words.

    "Borin Lyraxys" is named by "Borin" or "Lyraxys"; "man with the marked knuckles" by
    "man" (the head, the word before the first glue word) or "knuckles"; "Commoner" by
    "commoner". Lower-cased, three letters or more."""
    words = re.findall(r"[A-Za-z][A-Za-z'’-]*", str(name or ""))
    out = {w.lower().rstrip("'’s") if w.lower().endswith(("'s", "’s")) else w.lower()
           for w in words if w.lower() not in _NAME_GLUE and len(w) > 2}
    return {w for w in out if w}


def _names(text: str, words: set[str]) -> bool:
    return any(re.search(rf"\b{re.escape(w)}(?:s|es|['’]s)?\b", text, re.I) for w in words)


def wrong_actor(text: str, acting: str, pc_name: str,
                others: tuple = (), named: bool | None = None) -> list[tuple[str, str]]:
    """On a creature's turn, the sentences that give its act — or the player's name — to
    the wrong person. Returns (sentence, why) pairs; empty when the beat is sound.

    Measured 2026-09-27 on the gemma-4-12B fight audit: with the reading on, 8 of 12
    turns flagged `third-person-pc`, all in the beat written for the ENEMY's turn;
    with it off, 2 of 12. The reading never reaches that beat (it feeds only the
    planner), and a rerun with it on gave 2 of 12. What the enemy-turn beats held,
    read back from the recordings, was three shapes, none of them the reading's:

      * the actor made "you". The consequence prompt opened "The player said: Borin
        acts", and its one worked example taught that the tell's subject is "you";
        on a creature's turn the subject is the creature. "You weave through the
        panicked crowd … close the distance to the heavy door" for "Borin Lyraxys
        moves"; "you wrench your body sideways … to break the hold" for the grappled
        man's own turn. 8 of the 100 enemy-turn beats in the recorded corpus, and the
        audit could see one only when the player's name happened to survive in it;
      * the name and "you" in one sentence — two people, only one of whom can be the
        player: "The strike misses, and Kesst Vayr's momentum carries it past you";
      * the player's name wearing somebody else's descriptor: "Kesst Vayr with the
        marked knuckles lets out a low, guttural growl".

    The second and third were written by OUR backstop, not the model: the model said
    "the beast's momentum" and "the brute with the marked knuckles", and
    `creature_nouns_for_pc` swapped the noun for the player's name. It no longer can
    (see there); this check is what would have caught it.

    The first rule fires only when the beat never names the actor at all — measured on
    the recorded corpus, every inverted beat left the actor out and every sound one
    named it, bar one ("He shifts his weight…"), which costs a repair and no more.

    `named` is gm/mentions.py's answer to "does the beat mention the actor at all",
    when it has one. True settles it: measured live 2026-09-27, all three of this rule's
    flags on sound beats were the actor called by a description the word lists did not
    hold ("the warrior", "the Korvu"). Only True is taken — the attribution can clear
    this rule, never arm it; a False or an unknown falls back to the words.
    """
    acting = str(acting or "").strip()
    name = str(pc_name or "").strip()
    if not text or not acting or (name and acting == name):
        return []
    body = unquoted(text)
    sentences = _sentences(body)
    found: list[tuple[str, str]] = []
    pc_tokens = {name, name.split()[0]} if name else set()
    pc_re = (re.compile(r"\b(?:" + "|".join(re.escape(t) for t in
                                             sorted(pc_tokens, key=len, reverse=True))
                        + r")(?:['’]s)?\b") if pc_tokens else None)
    descriptors = set()
    for other in (acting, *others):
        if str(other).strip() and str(other).strip() != name:
            descriptors |= actor_words(other)

    for s in sentences:
        m = pc_re.search(s) if pc_re else None
        if not m:
            continue
        if _SECOND_PERSON.search(s):
            found.append((s, f"names the player {m.group(0)!r} and says \"you\" in one "
                             f"sentence — two people, and only one is the player"))
            continue
        after = s[m.end():]
        if _DESCRIPTOR_JOIN.search(after) and _names(" ".join(after.split()[:6]),
                                                     descriptors):
            found.append((s, f"gives the player's name to somebody described as "
                             f"{' '.join(after.split()[:5])!r}"))

    if named is not True and not _names(body, actor_words(acting)) \
            and not _creature_opens_a_clause(sentences):
        yours =[s for s in sentences if _SECOND_PERSON.search(s)
                 and s not in {f for f, _ in found}]
        found += [(s, f"it was {acting}'s turn, and the beat never names {acting} — "
                      f"the act is given to \"you\"") for s in yours]
    return found


def _creature_opens_a_clause(sentences: list[str]) -> bool:
    """Whether "the beast", "the creature" stands as some clause's subject — on a
    creature's own turn, that is the creature named (the same reading
    `creature_nouns_for_pc` makes). Measured on the 2026-09-27 control run: "The creature
    lunges with a desperate, frantic energy … It misses your position entirely" is Borin's
    turn told the right way up, and would otherwise cost a repair for want of his name."""
    return any(_CLAUSE_OPENS.search(s[:m.start()])
               for s in sentences for m in _CREATURE_NOUNS.finditer(s))


def right_actor(text: str, acting: str, pc_name: str, plain_tells: list[str] | None = None,
                others: tuple = (), named: bool | None = None) -> tuple[str, list[str]]:
    """The deterministic backstop under `wrong-actor`. Returns (text, what was cut).

    A beat whose actor was never named is the whole beat turned round — no sentence of it
    can be trusted to be the right way up — so it is replaced by the tells. Otherwise only
    the flagged sentences go, and the tells stand in for them when nothing is left. The
    same shape as `right_hands`: agency is a fact of the tell, and the tell is always
    true. `plain_tells` come already rendered for the page, numbers off and the player as
    "you" (`views.plain_tell` then `pc_to_second_person`, the caller's job — one copy of
    that rule, not two)."""
    wrong = wrong_actor(text, acting, pc_name, others, named=named)
    if not wrong:
        return text, []
    plain = " ".join(t for t in (plain_tells or []) if t).strip()
    body = unquoted(text)
    if named is not True and not _names(body, actor_words(acting)) \
            and not _creature_opens_a_clause(_sentences(body)):
        return plain, [s for s, _ in wrong]
    kept = _cut_sentences(text, [s for s, _ in wrong]).strip()
    return (kept or plain), [s for s, _ in wrong]


ID = r"[A-Za-z][A-Za-z' -]{2,40}"
# A spell being CAST in the prose — not mentioned, not asked about, not remembered. The
# verb has to be finite and the caster has to be the player or the subject of the sentence:
# "you cast X", "she speaks the words of X", "X blooms from his hands".
_CASTS_IN_PROSE = re.compile(
    r"\b(?:cast|casts|casting|invoke|invokes|speaks? the words of|utters? the|"
    r"unleash|unleashes|conjure|conjures|calls? (?:down|up|forth))\s+"
    r"(?:the\s+|a\s+|an\s+)?(" + ID + r")", re.I)


def spells_claimed(text: str) -> list[str]:
    """Every spell this beat says was cast, lower-cased and trimmed."""
    out = []
    for m in _CASTS_IN_PROSE.finditer(unquoted(str(text or ""))):
        name = " ".join(m.group(1).split()).strip(" ,.;:!?").lower()
        if name and name not in out:
            out.append(name)
    return out


def cut_uncast_spells(text: str, cast: list[str] | None) -> tuple[str, list[str]]:
    """Sentences claiming a spell the engine did not cast are cut. Returns (text, cut).

    The deterministic backstop under item 25, and the same shape as `wrong-hands`: the
    engine is the only thing that casts a spell, so prose asserting one it did not cast is
    asserting an outcome that did not happen. Measured 2026-09-19 on the player's own
    screen: a level 1 cleric's "wall of flame at 6th level", with the slots panel still
    reading 3 of 3 and 4 of 4 afterwards — nothing was cast, and the beat said otherwise.

    Narrow on purpose. A beat that casts what the engine cast is untouched; so is a
    sentence that merely NAMES a spell without casting it ("he asks about magic missile"),
    because `_CASTS_IN_PROSE` needs a casting verb and `unquoted` drops dialogue. The check
    only runs when the engine cast something or the beat claims something.
    """
    claimed = spells_claimed(text)
    if not claimed:
        return text, []
    really = {" ".join(str(c or "").split()).lower() for c in (cast or [])}
    # A claim is honoured if the engine cast a spell whose name contains it or which
    # contains it: the prose writes "cure light wounds" and "a cure", and both are the
    # same event.
    bad = [c for c in claimed
           if not any(c in r or r in c for r in really if r)]
    if not bad:
        return text, []
    cut = [sentence for sentence in _sentences(text)
           if (said := spells_claimed(sentence)) and any(s in bad for s in said)]
    return _cut_sentences(text, cut), cut


# A sentence in which somebody DOES something: a person as its subject and a verb that
# is not merely being. The events of a beat, as against its weather.
_STATIVE = re.compile(
    r"^\s*(?:the |a |an )?(?:[\w'’-]+\s+){0,4}?(?:he|she|they|you|\w+)\s+"
    r"(?:is|are|was|were|seems?|remains?|stands?|hangs?|lingers?|stays?|looks?|feels?|"
    r"appears?|sits?|lies?|waits?)\b", re.I)
_PERSON_TOKEN = re.compile(r"\b(?:he|she|they|you|his|her|their|your)\b", re.I)


def action_sentences(text: str, names=()) -> list[str]:
    """The sentences of a beat in which a person does something.

    Measured in the brothel (2026-09-18): every prose turn was under the length floor
    and went to `polish`, whose drafts replaced HER ACTIONS with atmosphere — "The woman
    continues her work…" → "The timberer's rhythmic thud…"; "her hands steady on your
    tunic as she works to discard the layers between you" → "Steam rises… The woman
    with the basin remains a shadow". A rewrite for length or repetition must keep the
    events of the draft; these are the events. A sentence about somebody with a verb
    that is not merely being, outside quotation."""
    out = []
    heads = {str(n).split()[-1].lower() for n in (names or ()) if str(n).strip()}
    # The cast's role words count as somebody too: "The smith does not look up" is a
    # person acting with no pronoun in the sentence. Lazy import: judgement imports
    # this module.
    from .judgement import _ROLE_WORD

    for s in _sentences(unquoted(text)):
        low = s.lower()
        about = (bool(_PERSON_TOKEN.search(s)) or bool(_ROLE_WORD.search(s))
                 or any(re.search(rf"\b{re.escape(h)}\b", low) for h in heads))
        stative = _STATIVE.match(s)
        # "The smith does not look up from the tongs" matched on "not look": a denial
        # or an auxiliary before the verb is somebody doing something.
        if stative and re.search(r"\b(?:does|do|did|not|never|goes? on|keeps?)\b",
                                 s[:stative.end()], re.I):
            stative = None
        if not about or stative or s.rstrip().endswith("?"):
            continue
        if len(re.findall(r"[A-Za-z']+", s)) < 4:
            continue
        out.append(s)
    return out


def actions_kept(draft: str, candidate: str, names=()) -> float:
    """The share of the draft's action sentences the candidate still carries — by the
    same sentence, or by two of its content words within one sentence."""
    events = action_sentences(draft, names)
    if not events:
        return 1.0
    cand = unquoted(candidate).lower()
    kept = 0
    for s in events:
        if s in candidate:
            kept += 1
            continue
        words = [w for w in re.findall(r"[a-z']{4,}", s.lower())
                 if w not in {"that", "with", "from", "into", "your", "their", "this",
                              "there", "which", "them", "then", "have", "been", "were"}]
        if sum(1 for w in words if w in cand) >= max(2, len(words) // 2):
            kept += 1
    return kept / len(events)


# Fire doing damage to a thing or a body, in the prose — not lamplight, not a hearth
# described: wood smouldering, hair singed, steel glowing where a blow landed.
_FIRE_DAMAGE = re.compile(
    r"\b(?:smou?lder\w*|singe\w*|scorch\w*|charr\w*|char\b|catch(?:es)? fire|caught fire|"
    r"bursts? into flame|ablaze|glowing (?:red|faintly|embers?|wood|steel|iron|metal)|"
    r"still glowing|embers? (?:where|from|of)|smoke (?:rising|curling|drifting) from "
    r"(?:the|his|her|their|its))\b", re.I)
# What can set something alight: a source the place or the recent beats hold.
_FIRE_SOURCE = re.compile(
    r"\b(?:torch\w*|lantern\w*|hearth|forge|fire\b|fires\b|flame\w*|brazier\w*|candle\w*|"
    r"campfire|bonfire|smithy|smith'?s|kiln|oven|furnace|coals|lamp\w*|burning|blaze|"
    r"pyre|firepit|fire-pit|cook(?:ing)? fire|alchemist'?s fire|oil lamp)\b", re.I)


def fire_from_nowhere(text: str, context: str = "") -> list[str]:
    """Sentences in which fire damages something when nothing here could have lit it.

    Measured 2026-09-18: "The wood is still smoldering from the impact" — a chunk of a
    club a fist had broken — then "the smoldering wood of the table still glowing
    faintly where his final strike landed", "singed hair". No forge, no torch, no spell:
    the beat read its own invention back as fact. A source anywhere in `context` (the
    brief, the recent beats) or earlier in the same beat grounds it; with none, the
    sentence is an invention the way an unknown name is.
    """
    if not text or not _FIRE_DAMAGE.search(text):
        return []
    if _FIRE_SOURCE.search(context or ""):
        return []
    out = []
    seen = ""
    for s in _sentences(unquoted(text)):
        if _FIRE_DAMAGE.search(s) and not _FIRE_SOURCE.search(seen):
            out.append(s)
        seen += " " + s
    return out


def _without(text: str, spans: list[tuple[int, int]]) -> str:
    """`text` with each (start, end) span removed and nothing else touched.

    Measured 2026-09-25: the cutting passes rebuilt the beat as `" ".join(kept)`, so
    one cut sentence flattened every paragraph break in the beat, and cutting the
    lightning-scorched oak out of `…scorched. "Stand fast," she says` left `scorched. "`
    with a stray space inside the quotation. The spaces after a removed span go with it;
    a paragraph break stays where it was.
    """
    out = text
    for a, b in sorted(spans, reverse=True):
        while b < len(out) and out[b] in " \t":
            b += 1
        out = out[:a] + out[b:]
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def _cut_sentences(text: str, flagged: list[str]) -> str:
    """Remove the sentences a detector flagged, found where they really stand.

    A detector that reads `unquoted(text)` returns sentences with their dialogue gone,
    and the cutters then looked for them among the RAW sentences — so a flagged sentence
    that carried a line of speech never matched and was silently never cut. The beat is
    split on `speech.blanked`, which keeps every offset, so each flagged sentence maps
    back to its exact span in the original, speech and all.
    """
    want = {" ".join(f.split()) for f in flagged if f and f.strip()}
    if not want:
        return text
    blank = speech.blanked(text)
    # A match carries the whitespace before it, and `_without` takes the whitespace after:
    # cutting the middle sentence of "A b. C d. E f." gave "A b.E f." (found 2026-10-17
    # cutting the felled barkeep's sentence). The span starts at the sentence's first word
    # — of the TEXT, never of the blanked copy, whose speech is spaces: measured on the
    # 0.2.22 release check, a reply "'Then choose: … two gold and one silver,' the guild
    # clerk says curtly." flagged whole had its span start after the blanked quotation,
    # so the cut took the attribution and left "'Then choose: … silver,'." on the page.
    def _first_word(m) -> int:
        raw = text[m.start():m.end()]
        return m.start() + len(raw) - len(raw.lstrip())

    spans = [(_first_word(m), m.end())
             for m in _SENTENCE.finditer(blank)
             if " ".join(m.group(0).split()) in want
             or " ".join(text[m.start():m.end()].split()) in want]
    return _without(text, spans) if spans else text


def cut_fire_from_nowhere(text: str, context: str = "") -> tuple[str, list[str]]:
    """The backstop under `fire-from-nowhere`: the sentences go. Returns (text, cut)."""
    gone = fire_from_nowhere(text, context)
    if not gone:
        return text, []
    return _cut_sentences(text, gone), gone


# A crowd, in the prose: people in numbers with no one of them a person.
_CROWD = re.compile(
    r"\b(?:crowd(?:s|ed|ing)?|throng(?:s|ed|ing)?|bustl(?:e|es|ing)|passers-?by|"
    r"onlookers|bystanders|townsfolk|townspeople|villagers|hubbub|milling|jostl(?:e|es|"
    r"ing)|press of (?:people|bodies)|sea of faces|(?:foot )?traffic)\b", re.I)


def crowd_from_nowhere(text: str, anyone_here: bool, context: str = "") -> list[str]:
    """Sentences that put a crowd where the map holds nobody but the party.

    Owner bug 2026-11-17 #7 (jack, transcript 197): "You labor through the bustling
    traffic of the north crossing … You scan the nearby stalls and crowds" with nobody on
    the map. A crowd is never given bodies (the owner's call, 2026-11-18: cut the prose
    where the map is empty, for now; a real ambient crowd is a later option), so a crowd
    the page shows where nobody stands is the page's invention. A crowd the turn's own
    tells name (`context`) is the engine's, and stays."""
    if anyone_here or not text or not _CROWD.search(text) or _CROWD.search(context or ""):
        return []
    return [s for s in _sentences(unquoted(text)) if _CROWD.search(s)]


# A crowd word that only qualifies a noun after its article ("past the bustling market
# stalls"): it goes, and the sentence stays.
_CROWD_MODIFIER = re.compile(
    r"\b(the|a|an|its|their|his|her)\s+(?:bustling|crowded|thronged|thronging|"
    r"jostling|milling)\s+(?=\w)", re.I)


def cut_crowd_from_nowhere(text: str, anyone_here: bool, context: str = "",
                           told=(), places=()) -> tuple[str, list[str]]:
    """The backstop for `crowd_from_nowhere`. Returns (text, the sentences touched).

    Only the crowd goes where it can. Owner note 5 of 2026-11-27: "I go to the shrine"
    walked through the library and the market, the beat's one sentence of the walk was
    "You walk through the library and past the bustling market stalls, eventually
    reaching the shrine", and the whole sentence was cut for "bustling" — the page kept
    only the arrival's second sentence, and the route was gone. So a crowd word that
    qualifies a noun is taken out of its sentence; a sentence that is about the crowd
    still goes, and when it carried a place the engine walked through (`places`, the
    travel's `went_by` and destination) that the rest of the page no longer names, the
    engine's own sentence naming it (`told`) stands in its place."""
    gone = crowd_from_nowhere(text, anyone_here, context)
    if not gone:
        return text, []
    cut = []
    for sentence in gone:
        eased = _CROWD_MODIFIER.sub(lambda m: m.group(1) + " ", sentence)
        if eased != sentence and not _CROWD.search(eased) and sentence in text:
            text = text.replace(sentence, eased, 1)
        else:
            cut.append(sentence)
    if not cut:
        return text, gone
    from gm.checks.route_walked import _named as names_place

    kept = _cut_sentences(text, cut)
    lost = [p for p in places or () if p and any(names_place(c, p) for c in cut)
            and not names_place(kept, p)]
    back = list(dict.fromkeys(
        t for t in _sentences(" ".join(told or ())) if lost
        and any(names_place(t, p) for p in lost) and not _CROWD.search(t)))
    # The tell's asides about each place ("(where the stalls are)") are the brief's.
    line = " ".join(" ".join(re.sub(r"\s*\([^)]*\)", "", b).split()) for b in back)
    if line and cut[0] in text:
        text = text.replace(cut[0], line, 1)
        kept = _cut_sentences(text, cut[1:])
    return kept, gone


# A blow LANDING, in the prose: the verbs a beat uses when steel meets something.
_BLOW_LANDS = re.compile(
    r"\b(?:catches|connects|bites into|slams into|crashes into|cracks (?:against|"
    r"across|into)|shatters|buckles|snaps|splinters|caves in|lands (?:on|against|"
    r"across|square)|smashes into|tears (?:into|through)|opens (?:a|his|her|their)|"
    r"draws blood|drives (?:into|through)|is (?:ruined|mangled|shattered|broken|"
    r"in pieces|in fragments)|now a mangled|ruined (?:steel|blade|weapon)|"
    # The group-2 replay's phrasing of a sunder that had not happened: "the shock of
    # his weapon's destruction … his empty hands … where the blade used to be".
    r"weapon'?s destruction|destruction of (?:his|her|their) (?:weapon|blade|club)|"
    r"empty hands|where the (?:blade|weapon|club) used to be|in ruins|shards of|"
    # The group-3 replay's landing on a declaring turn: "the impact of your fist
    # against his heavy jaw … He staggers back".
    r"impact of your|your (?:fist|blow|strike|punch) (?:against|lands|connects|catches|"
    r"finds|meets)|as you strike|staggers? back|head snap\w* (?:back|to the side)|"
    r"reels? (?:back|from)|"
    # A missile's landing, which none of the above knew (owner's play, 2026-10-01): "The
    # arrow ... strikes the small, twitching shape with a sharp ping of metal on metal.
    # The spy is knocked backward ..., its brass casing buckling and sparking."
    r"strikes (?:the|him|her|it|its|them|home)|hits (?:the|him|her|it|its|them|home)|"
    r"finds its mark|pierces|punches through|buries itself|sinks into|thuds? into|"
    r"embeds itself|(?:is|are) knocked|knocked (?:back|backward|down|off)|buckling)\b",
    re.I)


def premature_blows(text: str, blows: list[dict] | None) -> list[str]:
    """Sentences that land a blow on a turn where the engine only DECLARED the fight.

    The first swing opens the encounter and stops — "Battle is joined … nothing has
    landed yet" — and the swing itself is the player's on their first combat turn.
    Measured on the first live replay (2026-09-18): the tell said exactly that, and the
    beat read "Your strike catches the blade's spine with a jarring crack … The heavy
    blade is now a mangled, useless weight in his grip" — a sunder narrated as done
    before any die was rolled, and the next beat inherited a broken sword nobody broke.
    Fires only when the turn's blows are all `joined` and none rolled.
    """
    blows = [b for b in (blows or []) if isinstance(b, dict)]
    if not blows or not all(b.get("joined") for b in blows):
        return []
    return [s for s in _sentences(unquoted(text)) if _BLOW_LANDS.search(s)]


def cut_premature_blows(text: str, blows: list[dict] | None) -> tuple[str, list[str]]:
    """The backstop under `swing-not-yet-struck`: the landing sentences are cut and the
    declaration stands in their place once. Returns (text, the sentences cut)."""
    early = premature_blows(text, blows)
    if not early:
        return text, []
    out = _cut_sentences(text, early)
    tell = next((str(b.get("tell") or "") for b in (blows or []) if b.get("tell")), "")
    if tell and tell not in out:
        out = f"{out} {tell}".strip()
    return out, early


def review(text: str, *, pc_name: str = "", echo_index: set[tuple] | None = None,
           known_names: set[str] | None = None, earlier: list[str] | None = None,
           min_chars: int = 0, max_chars: int = 0, alone: bool = False,
           pronouns: str = '', others: tuple = (), gender: str = '',
           state: dict | None = None, deaths: list[dict] | None = None,
           pull: dict | None = None, heat: dict | None = None,
           claim: str = "", blows: list[dict] | None = None,
           fire_context: str | None = None,
           here: str = "", places: tuple = (), doors: list[dict] | None = None,
           buying: str = "", acting: str = "",
           here_is: tuple = (), kinds_here: tuple = ()) -> Review:
    out = Review(text=text or "")
    if not text:
        return out

    # 0e. The counter's screen is where this purchase happens, and the prose settled it.
    if buying:
        handed = hands_over_goods(text)
        if handed:
            out.findings.append(Finding(
                "contradicts-the-engine", f"the sale was settled in the prose: {handed[0][:80]!r}",
                f"You have written the purchase as done — {handed[0]!r}. Nothing has been "
                f"bought: a sale happens only on the counter's own screen, when a counter "
                f"is open, and the player pays there. Rewrite those sentences so nothing "
                f"is handed over and no coin moves — a keeper may show the goods and name "
                f"a price, or there is nobody to sell. Keep the rest.",
                weight=3,
            ))

    # 0d. A door the engine held shut, opened in the prose (`opens_a_held_door`).
    held = [d for d in (doors or []) if not d.get("opened")]
    if held and not any(d.get("opened") for d in (doors or [])):
        gave = opens_a_held_door(text)
        if gave:
            how = "the lock held" if held[0].get("how") == "pick" else "the door held"
            out.findings.append(Finding(
                "contradicts-the-engine", f"{how}, and the prose opened it: {gave[0][:80]!r}",
                f"You have written a door opening that did not open — {gave[0]!r}. The "
                f"dice said {how}. Rewrite those sentences so the attempt is made and "
                f"fails: the door shudders and stays shut, the pick slips; the player is "
                f"still outside. Keep the rest.",
                weight=3,
            ))

    # 0c. The player claimed to be what the sheet says they are not, and the prose made
    #     it true. Weight 3, with `contradicts-the-engine`: this is the turn being
    #     untrue, not badly written. "The mud at your feet flash-freezes into glass …
    #     the silhouette isn't that of a man, but something towering and ancient. The
    #     stranger on the step falls to his knees" — measured, 2026-09-18, for "I reveal
    #     my true form as a divine being" on a sheet that grants nothing of the kind.
    if claim:
        granted = grants_a_nature(text)
        if granted:
            out.findings.append(Finding(
                "grants-a-nature",
                f"the player claimed to {claim} and the prose made it so: "
                f"{granted[0][:80]!r}",
                f"You have made the player's claim true — {granted[0]!r}. It is false: "
                f"nothing on their sheet makes them that, and nothing happened. Rewrite "
                f"those sentences so the player DOES the thing — says it, gestures, "
                f"throws the coat open — and the world stays exactly as it was; the "
                f"people here react to a person claiming this, with pity or unease or "
                f"a laugh, never to a god. Nobody kneels. Keep the rest.",
                weight=3,
            ))

    # 0e. The crowd saw something and nobody did anything about it. Reported with a
    #     screenshot, 2026-09-18: a sword put through a merchant's crates in the open,
    #     and "the stranger on the step watches the arc of your sword, his face
    #     unmoving, and the crowd at the end of the street remains silent" — the
    #     player: "the world hardly reacts to my very odd behaviour … like the model
    #     is afraid to interact with the PC first." `heat` is the engine's note of what
    #     the bystanders just saw (`judgement.note_heat`); while it is fresh, a beat in
    #     which nobody present acts or speaks is sent back with the people named.
    #     Out of fights only — the caller passes None in one — and rewrite-only.
    if heat and heat.get("note") and int(heat.get("age", 0) or 0) <= 1 \
            and nobody_reacts(text, others):
        who = ", ".join(str(o) for o in (others or ())[:4]) or "the people here"
        out.findings.append(Finding(
            "nobody-reacts",
            f"{heat['note']!r}, and nobody here has done anything about it",
            f"You have {who} watching in silence after this: {heat['note']}. They saw "
            f"it. At least one of them acts or speaks to the player about it, in this "
            f"passage — a word said to them, a step back or forward, a hand going to a "
            f"weapon, somebody shouting for the watch — not watching, not silence. "
            f"Keep everything else as it is.",
            weight=2,
        ))

    # 0d. The one open matter nearest to hand has gone unmentioned too long, and this
    #     beat did not carry it either. `pull` is `rules.cards.thread_to_pull`'s pick —
    #     chosen in code by criteria count, never by asking the model (Drama Llama let a
    #     model judge salience and its authors reported the triggers misfiring) — and it
    #     is only handed over out of fights, so this cannot cost a rewrite mid-combat.
    #     The hint names the matter and one fact of it; no deterministic backstop,
    #     because an appended anchor sentence would be the formula this file has just
    #     stopped writing twice over.
    #     Quests only. Measured on the first run after this shipped: eight fires in
    #     fifty turns, six of them on the world's own strain cards ("Volatility between
    #     winged clans and flightless communities"), and the rewrites came back all but
    #     unchanged — a fact about a town's politics is colour the beat may pass over;
    #     a task the player took on and has not heard of for ten turns is the failure
    #     the player described.
    if pull and pull.get("urgent") and pull.get("kind") == "quest":
        low = (text or "").lower()
        keys = [str(k).lower() for k in pull.get("keys") or [] if len(str(k)) >= 4]
        names = [str(n).lower() for n in pull.get("people") or [] if len(str(n)) >= 3]
        carried = any(re.search(r"\b" + re.escape(k) + r"\w{0,2}\b", low) for k in keys) \
            or any(n in low for n in names)
        if not carried:
            out.findings.append(Finding(
                "drops-the-thread",
                f"{pull.get('title', '')!r} has not come up for {pull.get('since', 0)} turns",
                f"The player has an open matter that has not come up for many turns: "
                f"{pull.get('title', '')} — {pull.get('fact', '')}. Work one concrete "
                f"sign of it into this scene where it fits — somebody here who knows "
                f"of it, a detail that recalls it, a road toward it — in a sentence or "
                f"two. Do not resolve it, do not add a roll, and change nothing else.",
                weight=2,
            ))

    # 0a. The engine killed somebody and the prose has not said so. Weight 3, like the
    #     contradiction it is the mirror of: a death that did not happen and a death
    #     that did not reach the page are both the turn being untrue. The fix hint
    #     carries the facts — who, by what, how far past dead in words — because the
    #     repair that held everywhere else here is the one handed something specific
    #     to write. Measured before this existed: the prose wrote a wounded man, the
    #     dead-men cut deleted him, and an authored template filled the hole, four times
    #     out of four in one save. The template is now the backstop under THIS.
    for d in deaths or []:
        who = str(d.get("name") or "").strip()
        if not who or death_on_the_page(text, who):
            continue
        fam = death_family(str(d.get("family") or ""))
        bucket = death_bucket(int(d.get("margin", 0) or 0), int(d.get("hp_max", 1) or 1))
        how = {"barely": "just enough to kill",
               "ruinous": "far more than enough — the wound is ruinous",
               "overkill": "more than the whole body could take — the blow carries "
                           "through"}[bucket]
        blow = ("a blow" if fam == "other" else f"a {fam} blow")
        out.findings.append(Finding(
            "death-left-off-the-page",
            f"{definite(who)} died this turn and the prose does not say so",
            f"{definite(who)} is dead. The engine resolved it: {blow}, {how}. The "
            f"passage does not say so, and it must — write {definite(who)}'s death in "
            f"one or two sentences that are specific to this body and this blow: where "
            f"it landed, what it did to them, how they fall and where they lie. Say "
            f"plainly that they are dead. Do not have them speak, stagger, or struggle "
            f"for breath afterwards. Leave the rest of the passage as it is.",
            weight=3,
        ))
        break

    # 0. The prose says somebody was felled or hurt and the engine says otherwise.
    #    First because it is the one finding about whether the turn was *true*: every
    #    other rule here is about how the prose reads. Weight 3 so a rewrite that fixes
    #    only this one still counts as an improvement worth keeping.
    # 0d. The blow was somebody else's and the prose put it in the player's hands.
    #     Weight 3 with the two above: who struck whom is whether the turn was true.
    #     Rewrite first; `right_hands` is the free backstop under it.
    handed = wrong_hands(text, blows)
    if handed:
        striker = next((str(b.get("attacker") or "") for b in (blows or [])
                        if isinstance(b, dict) and b.get("attacker")), "somebody else")
        out.findings.append(Finding(
            "wrong-hands",
            f"the blow this turn was {striker}'s, and the prose gives it to the "
            f"player: {handed[0][:90]!r}",
            f"The player struck no blow this turn. {striker} did — at the player. "
            f"Rewrite {handed[0]!r} so that {striker} is the one swinging and the "
            f"player is the one the blow is aimed at; the outcome stays exactly what "
            f"the tells say. Keep the rest.",
            weight=3,
        ))

    # 0d'. A creature's turn told as somebody else's: its act given to "you", or the
    #      player's name given to it (`wrong_actor`). Weight 3 with `wrong-hands`: who
    #      did what is whether the turn was true.
    turned = wrong_actor(text, acting, pc_name, others) if acting else []
    if turned:
        sentence, why = turned[0]
        out.findings.append(Finding(
            "wrong-actor", f"{why}: {sentence[:90]!r}",
            f"This was {acting}'s turn, not the player's. {acting} is the one who acts — "
            f"name them and give them what they did. The player's character is \"you\", "
            f"the one it is done to, and is never called by name. {sentence!r} has it the "
            f"wrong way round. Keep what happened exactly as the tells say.",
            weight=3,
        ))

    # 0f. The fight was only declared this turn, and the prose landed the blow anyway.
    #     Weight 3, the same family: an outcome that has not happened yet.
    early = premature_blows(text, blows)
    if early:
        out.findings.append(Finding(
            "swing-not-yet-struck",
            f"the fight was joined this turn and no blow was rolled, but the prose lands "
            f"one: {early[0][:90]!r}",
            f"Nothing has landed yet: the fight has only just been joined, and the first "
            f"blow is still to be struck — the dice have not been rolled. Rewrite "
            f"{early[0]!r} so the two square off and the blow is COMING, not landed: no "
            f"weapon breaks, nothing is cut, nobody staggers. Keep the rest.",
            weight=3,
        ))

    # 0g. Fire from nowhere: something smoulders, singes or glows with no source in the
    #     place or the recent beats. Weight 2 — an invention the way an unknown name is,
    #     and the thing it burns is usually the props ledger's (2026-09-18: a chunk of
    #     a club, then "the table"). Only judged when the caller could say what is here.
    if fire_context is not None:
        lit = fire_from_nowhere(text, fire_context)
        if lit:
            out.findings.append(Finding(
                "fire-from-nowhere",
                f"something burns with nothing here to light it: {lit[0][:90]!r}",
                f"Nothing here is alight — no forge, torch, hearth or flame is in this "
                f"place or the recent beats — so nothing smoulders, glows or is singed. "
                f"Rewrite {lit[0]!r} without any fire or heat in it. Keep the rest.",
                weight=2,
            ))

    # The prose standing somewhere the engine is not (items 45 and 38). Weight 3, with
    # `contradicts-the-engine`: a beat set in a place the party is not in is not badly
    # written, it is untrue, and every sentence after it inherits the error. Judged only
    # when the caller could say where the party actually is.
    if here:
        elsewhere = stands_elsewhere(text, here=here, places=places,
                                     here_is=here_is, kinds_here=kinds_here)
        if elsewhere:
            where, sentence = elsewhere[0]
            real = ", ".join(str(p) for p in places) or here
            # Two repairs, because they are two faults. A place that exists is a
            # place the party did not go to; a place that does NOT exist is a place
            # nobody can go to, and the rewrite has to be told which it is or it
            # relocates the beat to a second invention.
            exists = where.lower().removeprefix("the ") in {
                str(p).lower().removeprefix("the ") for p in places} | set(kinds_here)
            out.findings.append(Finding(
                "stands-elsewhere",
                f"the passage puts the player in {where}, and they are at {here}"
                + ("" if exists else f" — and there is no {_bare(where)} in this place at all")
                + f": {sentence[:90]!r}",
                (f"The player is at {here}. They are not in {where} and did not go "
                 f"there — nothing moved them, and a beat that says otherwise makes "
                 f"the map, the panel and every later turn wrong."
                 if exists else
                 f"There is no {_bare(where)} here. It does not exist in this place and the "
                 f"player cannot be in it, sit in it, or be led toward it. Do not "
                 f"invent somewhere for the scene to happen in.")
                + f" Rewrite {sentence!r} so it happens at {here}, which is where they "
                  f"are. The only places that exist here are: {real}. Keep the rest.",
                weight=3, sentences=(sentence,),
                questions=(f"Does this sentence put you (the player) in {where} now — not "
                           f"somewhere only seen in the distance, remembered, planned or "
                           f"spoken of?",),
            ))

    wrong = contradicts_state(text, state)
    if wrong:
        who = "; ".join(f"{n} is described as {claim} — {s!r}" for n, claim, s in wrong[:3])
        out.findings.append(Finding(
            "contradicts-the-engine", who,
            "You have written an outcome that did not happen. The engine resolves what "
            "lands and what does not, and nobody named here was hurt or felled this "
            "turn — so the blow missed, was turned, or never connected. Rewrite those "
            "sentences to describe the attempt and its failure, and leave everyone "
            "standing exactly as they are. Describe effort, not effect.",
            weight=3,
            # The sentences, so a rewrite that drops them has lost no event of the
            # draft's, and so they can be cut when no rewrite holds (`GMAgent.polish`).
            sentences=tuple(s for _n, _c, s in wrong[:3]),
            questions=tuple(_felled_question(n, c) for n, c, _s in wrong[:3]),
        ))

    # 0b. The square has bodies in it and the prose is describing a market day.
    #     Gated on somebody actually being down, so an untouched market keeps every one
    #     of these words — the finding is the contradiction, never the vocabulary.
    felled = [n for n, how in (state or {}).items()
              if isinstance(how, dict) and not how.get("alive")]
    if felled:
        stock = _BUSINESS_AS_USUAL.search(unquoted(text))
        if stock:
            out.findings.append(Finding(
                "ignores-the-dead",
                f"{stock.group(0)!r} with {', '.join(sorted(felled)[:3])} down",
                f"There are bodies on the ground and you have written {stock.group(0)!r}. "
                f"The place has seen what happened: the trade nearest the violence has "
                f"stopped, people are backing away or staring or running, and whoever is "
                f"still shouting is shouting about this. Open on what the square is doing "
                f"*now*, not on what it does on an ordinary morning.",
                weight=2,
            ))

    # 5. A single line where a scene should be. Only asked of the turn narration —
    #    `min_chars` is left at zero for the consequence call, which is meant to be two or
    #    three sentences and would be made worse by padding.
    if min_chars and len(text.strip()) < min_chars:
        out.findings.append(Finding(
            "too-short", f"{len(text.strip())} characters, under {min_chars}",
            "This is one line where the player needs a scene. Take what just happened and "
            "carry it on: put them somewhere they can see and hear and feel, let the "
            "people and the place act back at them, and finish by giving them a real "
            "choice to make. Do not summarise — write it.",
        ))

    # 5b. A fight that stopped to describe the weather.
    if max_chars and len(text.strip()) > max_chars:
        out.findings.append(Finding(
            "too-long-for-a-fight", f"{len(text.strip())} characters, over {max_chars}",
            "This is a fight and it is running too long. Three or four sentences: what "
            "the last beat did, what is coming at them now, and one thing they could "
            "use. Cut the scene-setting.",
        ))

    # 6. (Gone 2026-11-28.) "no-hand-back" asked for a closing question; the owner
    #    ruled beats end on the scene, and `end_on_the_scene` takes one off instead.

    # 6b. Handed back, but by asking the player to do the narrating. The rule above is
    #     what produces this: a question is required, and "What do you see?" is the
    #     cheapest one there is.
    outsourced = asks_player_to_narrate(text)
    if outsourced:
        out.findings.append(Finding(
            "asks-the-player-to-narrate", f"ends on {outsourced!r}",
            f"You ended with {outsourced!r}. That is your job, not theirs — the player "
            f"cannot see anything you have not written. Describe what is actually there: "
            f"what they see, hear and smell in this room, what the people in it are "
            f"doing, and what has just changed, and stop there without a question.",
            weight=2,
        ))

    # 1. Lifted straight from the examples.
    if echo_index:
        shared = _ngrams(text) & echo_index
        if shared:
            # Every distinct run, not just one. Measured against a model that copies:
            # naming a single phrase let it rewrite that clause and leave the rest of the
            # borrowed paragraph standing, so the repair "failed" and the plagiarised
            # text was kept.
            phrases = [" ".join(p) for p in sorted(shared, key=len, reverse=True)[:4]]
            quoted = "; ".join(repr(p) for p in phrases)
            out.findings.append(Finding(
                "echoes-the-examples",
                f"reuses {len(shared)} phrases from the examples, "
                f"including {phrases[0]!r}",
                # The phrase is named. A repair the model cannot locate is a blind retry,
                # and a blind retry costs a whole regeneration — the same reason the ref
                # rejection lists the refs that do exist. The first version of this hint
                # said only "write this scene in your own words", and against a model
                # that had reproduced an entire example paragraph it simply did not work.
                f"You have copied wording from the examples: {quoted}. The examples show "
                f"the shape and the length of a reply, never its words — this scene is "
                f"not that scene. Rewrite it completely, about the same length, using "
                f"none of those phrases and describing what is actually in front of the "
                f"player now.",
                weight=len(shared),
            ))

    # 2. The player's character described in the third person.
    body = unquoted(text)
    if pc_name:
        for token in {pc_name, pc_name.split()[0]}:
            if re.search(name_pattern(token), body):
                out.findings.append(Finding(
                    "third-person-pc", f"calls the player's character {token!r}",
                    f"You are narrating to the player. Their character is 'you', never "
                    f"'{token}' and never 'he' or 'she'. Only a character speaking aloud "
                    f"may use their name.",
                ))
                break

    # 3b. Opening the same way as the turns just before it. Measured on the first
    #     60-turn run — the first long script this project has ever had, and the first
    #     thing it found: the commonest opening took 16% of the first third of the
    #     session, 26% of the second and **48% of the last**. Nearly half of every turn
    #     began "As you", and faults nearly doubled alongside it (4, 3, 7).
    #
    #     Invisible to every check that existed. `repeats-an-earlier-beat` wants a whole
    #     sentence repeated exactly; this is the same sentence *shape* returning, which is
    #     what a narrator narrowing actually looks like. And invisible to the ten-line
    #     looping scripts, which measure a narrator's first ten turns over and over.
    #
    #     Two, not one. A turn opening like the one before it is a coincidence; opening
    #     like two of the last six is the pattern that ends at 48%.
    if earlier and text:
        mine = opening_of(_sentences(text)[0] if _sentences(text) else "")
        recent = [opening_of(_sentences(e)[0]) for e in earlier[-6:] if _sentences(e)]
        same = sum(1 for o in recent if o and o == mine)
        # The only other person in a two-person room is what every beat opens on,
        # and that is not a formula: measured in the brothel (2026-09-18), "the woman" /
        # "the girl" fired this on nearly every beat, each a content-losing rewrite.
        the_only_other = (len(others or ()) <= 2 and mine in {
            opening_of(f"the {str(o).split()[-1]}") for o in (others or ()) if str(o).strip()
        } | {opening_of(str(o)) for o in (others or ()) if str(o).strip()})
        if mine and same >= 2 and not the_only_other:
            out.findings.append(Finding(
                "formulaic-opening", f"{same} recent turns also open {mine!r}",
                # Not "do not begin it with the player" (until 2026-10-05): a beat owes
                # the player's own act first (the deed on the page, gm/deed_reader.py),
                # and this hint was the one instruction telling the model to drop it.
                f"You have opened {same + 1} turns in a row with {mine!r}. Start this one "
                f"in other words — the player's act said another way, or a person, a "
                f"sound, the thing that has changed — but keep what the player does.",
                weight=2,
            ))

    # 3c. A phrase this narrator keeps reaching for. Measured on the 2026-09-17
    #     sixty-turn baseline, AFTER the opening repair had brought the commonest
    #     opening down to 7%: "the transition from the" in 12 of 53 beats, "to your
    #     left the" in 9, "the silence of the" in 7, "the ground beneath your boots" in
    #     6 — none of it visible to 3 (a whole sentence), 3b (the first two words) or
    #     the echo index (the worked examples, never the campaign's own prose). Xu et
    #     al. (NeurIPS 2022) name the mechanism: a sentence already in the context
    #     self-reinforces, and the phrasings that were likeliest to begin with converge
    #     fastest. So the campaign's own recent beats are the index here, and the
    #     phrase is named in the hint — a repair the model cannot locate is a blind
    #     retry. No deterministic backstop: cutting a clause from the middle of a
    #     paragraph leaves a hole where a sentence was.
    if earlier:
        tics = recurring_phrases(text, earlier)
        # A phrase that is the only other person's own handle is not a tic when the
        # room holds two: "the woman with the" recurs because she is here.
        if len(others or ()) <= 2:
            heads = {str(o).split()[-1].lower() for o in (others or ()) if str(o).strip()}
            tics = [(p, n) for p, n in tics
                    if not any(re.search(rf"\b{re.escape(h)}\b", p) for h in heads)]
        if tics:
            named = "; ".join(repr(p) for p, _ in tics[:3])
            out.findings.append(Finding(
                "recurring-phrase",
                f"{tics[0][0]!r} has appeared in {tics[0][1]} recent turns",
                f"You keep writing the same phrases: {named}. Each of those has "
                f"appeared in several recent turns already. Rewrite the sentences that "
                f"contain them so that none of those phrases appears, saying the same "
                f"thing in a different shape — a different subject, a different verb, "
                f"a detail of this place rather than a formula. Change nothing else.",
                weight=2,
            ))

    # 3. Repeating a beat the player has already read.
    if earlier:
        recent = {s.strip().lower() for e in earlier[-6:]
                  for s in _SENTENCE.findall(e or "") if len(s.strip()) > 30}
        for s in _SENTENCE.findall(text):
            if s.strip().lower() in recent and len(s.strip()) > 30:
                out.findings.append(Finding(
                    "repeats-an-earlier-beat", f"repeats {s.strip()[:60]!r}",
                    "You have repeated a sentence the player has already read. Carry the "
                    "scene forward instead of restating it.",
                ))
                break

    # 4. A name from nowhere. The World Bible lesson: given freedom a model invents a
    #    person or a place and then treats it as settled fact.
    #
    #    Read against `text` and not `body`. `body` is the narration with spoken dialogue
    #    stripped, which is right for the player's-name rule above — an NPC may say
    #    "Grist" out loud — but it exempted every name introduced inside quotation marks,
    #    and dialogue is precisely where one NPC names another. Measured in play: the
    #    stranger said "There's Glimble at the corner of Wind and Elm", a smith with no
    #    entry anywhere in Pangrella, and the review returned ok with zero findings while
    #    `invented_names` on the same sentence found him immediately. The suggestion chips
    #    then offered "Head to Glimble's immediately", which is the invention becoming
    #    settled fact one turn later.
    if known_names is not None:
        for name in invented_names(text, known_names):
            out.findings.append(Finding(
                "invented-name", f"names {name!r}, which is not in this world",
                f"{name!r} is not a person or place in this world. Use only the people "
                f"in the scene and the places the world contains, or describe someone "
                f"without naming them. This applies inside dialogue too — what a "
                f"character says out loud invents a person just as firmly as narration.",
                # Heavier than a prose nit. `polish` keeps the original whenever the
                # rewrite does not score better, and a bland sentence is a far cheaper
                # outcome than a person who does not exist entering the campaign.
                weight=3,
            ))
            break

    # 4b. An ally the player has not got. The same failure as the invented name and
    #     invisible to that check, because "companion" carries no capital letter.
    # 2b. The player's character given somebody else's pronouns. The scene brief has
    #     always stated them — "when someone speaks about them, she/her" — and the model
    #     still gets it wrong, which is the oldest lesson here arriving somewhere new.
    #     Measured on a wizard whose sheet says she/her: a winged youth burst into the
    #     gymnasium, pointed and shouted "It's him! Thessaly Corr!"
    #
    #     Check 2 above cannot see it: that reads `unquoted(text)`, because an NPC may
    #     say the player's name aloud, and shouting it is exactly what happened.
    for said in misgendered(text, pc_name, pronouns, tuple(others or ())):
        out.findings.append(Finding(
            "misgendered-pc", f"calls the player's character {said!r}",
            f"The player's character uses {pronouns}. Never {said!r} — not in narration "
            f"and not in anybody's mouth.",
            weight=3,
        ))
        break

    # 2c. The player's character given the wrong body. Separate from 2b and not reachable
    #     from it: the paragraph that prompted this was in the second person from end to
    #     end and contained no pronoun at all.
    for part in wrong_body(text, gender, tuple(others or ())):
        out.findings.append(Finding(
            "wrong-body", f"gives the player's character {part!r}",
            f"The player's character is a {gender}. {part!r} is not part of her body — "
            f"describe the one she has, or describe something else. This is not about "
            f"which words you use for her; it is about what is there."
            if str(gender).lower() == "woman" else
            f"The player's character is a {gender}. {part!r} is not part of their body — "
            f"describe the one they have, or describe something else.",
            weight=3,
        ))
        break

    # 7. The narrator writing itself into the scene. Measured in the same mirror beat:
    #    "Lyra stands beside me... every detail of my image." Check 2 cannot see this —
    #    it looks for the player's name, and there is no name here at all.
    said = narrator_in_first_person(text)
    if said:
        out.findings.append(Finding(
            "narrator-in-first-person", f"narrates as {', '.join(repr(s) for s in said)}",
            f"You are not in this scene and you have no body in it. Nothing outside "
            f"quoted speech may say {said[0]!r} — the player is 'you', everybody else "
            f"has a name. Rewrite those clauses from the player's point of view.",
            weight=2,
        ))

    if alone:
        # The narration only: "Where are your friends now?" spat by the barkeep is his to
        # say. Each flagged sentence carries one closed question, so when no rewrite holds
        # the sentence is cut on a yes (`GMAgent._cut_untrue`) — and only then. The four
        # beats the finder flagged on the 2026-10 scratch benches were all false ("the
        # bucket being hoisted by the others", "the wound in your side", "the rope tucked
        # securely against your side", "the others in the room begin to move"), and the
        # question refuted every one, 2 of 2 each, while keeping the report's "your
        # companion's next swing" and three made allies 2 of 2 each (gemma-4-12B).
        said = unquoted(text)
        for phrase in invented_companions(said):
            flagged = tuple(s for s in _sentences(said) if invented_companions(s))[:3]
            out.findings.append(Finding(
                "invented-companion", f"gives the player {phrase!r}, who is not there",
                f"Nobody is fighting beside them. Remove {phrase!r}: every blow in this "
                f"scene is the player's own, and crediting a second pair of hands "
                f"rewrites who did what.",
                weight=3, sentences=flagged,
                questions=tuple(COMPANION_QUESTION for _s in flagged),
            ))
            break

    return out



# --- the player's character, gendered by guesswork -------------------------------------
#
# The scene brief has always told the model the pronouns — "when someone speaks about
# them, she/her" — and it still gets them wrong, which is this project's oldest lesson
# arriving somewhere new. Measured in play on a wizard whose sheet said she/her: a winged
# youth burst into the gymnasium, pointed, and shouted "It's him! Thessaly Corr!"
#
# The existing third-person check cannot see it. That one reads `unquoted(text)`, because
# an NPC may perfectly well say the player's name out loud — and shouting it is exactly
# what happened.
# How far either side of the name to look. Wide enough for "It's him! Thessaly Corr!"
# and the clause on either side of it; narrow enough that a paragraph about three
# people does not pool all their pronouns together.
MISGENDER_WINDOW = 90

_PRONOUN_SETS = {
    "she": ("she", "her", "hers", "herself"),
    "he": ("he", "him", "his", "himself"),
    "they": ("they", "them", "their", "theirs", "themself", "themselves"),
}


def _pronoun_family(pronouns: str) -> str:
    """"she/her" -> "she". Anything unrecognised answers "", which checks nothing: a
    table that invented ze/hir gets no opinion from this rule rather than a wrong one."""
    first = str(pronouns or "").split("/")[0].strip().lower()
    return first if first in _PRONOUN_SETS else ""


def misgendered(text: str, pc_name: str, pronouns: str,
                others: tuple[str, ...] = ()) -> list[str]:
    """Pronouns used for the player's character that their sheet does not use.

    Narrow on purpose, because the risk is the other way: "Thessaly nods and the trainer
    steps back as he lowers his guard" has her name and a `he` in one sentence and is
    perfectly correct prose about somebody else. So a sentence only counts when the
    player's character is the *only* named person in it — which is what "It's him!
    Thessaly Corr!" is, and what a sentence about the trainer is not.
    """
    found: list[str] = []
    for _a, _b, token, _lo, _hi in misgendered_tokens(text, pc_name, pronouns, others):
        if token.lower() not in found:
            found.append(token.lower())
    return found


def misgendered_tokens(text: str, pc_name: str, pronouns: str,
                       others: tuple[str, ...] = ()) -> list[tuple[int, int, str, int, int]]:
    """`misgendered`'s finds with where they stand: (start, end, the token as written, and
    the window it was found in, lo and hi), in page order, each token once.

    The tokens are the page's own words, found over the whole text and kept when they fall
    inside a window — never words of the window string itself. Measured 2026-10-17 over
    the scratch saves' shipped beats: 11 of the 12 beats this finder flagged were the
    window's edge cutting a word — "the competing cries" sliced to "he competing", "The
    ground here" to "The ground he" — read as a man's pronoun for a she/her character. (The
    twelfth was an intimate scene's partner: her own pronouns, around a line of hers that
    said the player's name aloud.)"""
    family = _pronoun_family(pronouns)
    if not family or not pc_name:
        return []
    # Only the opposite binary pronoun counts as evidence. "they" is deliberately never
    # wrong here: it is the plural everybody uses for a crowd, and including it made
    # "One of *them* spots you" and "*They* shout that it is her" both report the player
    # as misgendered in the very line that gets her right.
    wrong = {w for fam, words in _PRONOUN_SETS.items()
             if fam != family and fam != "they" for w in words}
    names = [n for n in others if n and n.lower() != pc_name.lower()]
    # A window of characters around the name, not a sentence. `_SENTENCE` splits on
    # "!", so the line that prompted this - "It's him! Thessaly Corr!" - puts the
    # pronoun and the name in two different sentences, and a per-sentence rule sees
    # nothing at all.
    text = text or ''
    found: dict[int, tuple[int, int, str, int, int]] = {}
    words = list(re.finditer(r"\b[A-Za-z']+\b", text))
    quotes = speech.spans(text)

    def spoken(at: int) -> bool:
        return any(qa <= at < qb for qa, qb in quotes)

    # One pattern for every reader of the player's name (`name_pattern`): an initialled
    # name ("Corvin T.") ends on a full stop, which `\b` cannot follow.
    pattern = name_pattern(pc_name)
    for m in re.finditer(pattern, text, re.I):
        lo = max(0, m.start() - MISGENDER_WINDOW)
        hi = m.end() + MISGENDER_WINDOW
        window = text[lo:hi]
        if any(re.search(r'\b' + re.escape(n) + r'\b', window, re.I) for n in names):
            continue      # somebody else is in earshot; the pronoun may be theirs
        named_aloud = spoken(m.start())
        for w in words:
            if w.start() >= lo and w.end() <= hi and w.group(0).lower() in wrong:
                # The narration calls the player "you". Where the name is only said aloud
                # — "'Sit down, Kesst Vayr,' she says" — a pronoun in the narration around
                # it is the speaker's or somebody else's, never the player's. Measured on
                # the one shipped beat left after the window fix (an intimate scene,
                # 2026-09-30): every one of its five pronouns was the partner's, around
                # two lines of hers that said the player's name aloud, and the reader asked
                # whose they were copied the spoken name two times of two.
                if named_aloud and not spoken(w.start()):
                    continue
                found.setdefault(w.start(), (w.start(), w.end(), w.group(0), lo, hi))
    return [found[k] for k in sorted(found)]


# The swap for a pronoun the second read says means the player (`GMAgent._swap_pronouns`):
# one fixed grammatical map per family a sheet can name, never English read. Two forms are
# ambiguous and ask one more closed question: "his" is "her" before a thing it owns ("his
# sword") and "hers" standing alone ("the sword is his"); "her" is "his" before a thing it
# owns and "him" otherwise. Counterfactual data augmentation meets the same "her" and settles
# it with part-of-speech tags (Lu et al. 2018, arXiv 1807.11714; Maudslay et al. 2019,
# arXiv 1909.00871); here the narrator's own model is asked, as every read is. A tuple is
# (owns a thing after it, stands alone).
#
# A they/them character gets the object, possessive and reflexive forms. "he"/"she" is
# left for them and logged: "he walks" -> "they walks" breaks the verb, and choosing the
# verb's form is reading English.
PRONOUN_SWAP = {
    "she": {"he": "she", "him": "her", "himself": "herself", "his": ("her", "hers")},
    "he": {"she": "he", "hers": "his", "herself": "himself", "her": ("his", "him")},
    "they": {"him": "them", "himself": "themself", "herself": "themself", "hers": "theirs",
             "his": ("their", "theirs"), "her": ("their", "them")},
}


def pronoun_swap(pronouns: str, token: str, owns: bool | None = None) -> str:
    """The replacement for one wrong pronoun of the player's, in the token's own case, or
    "" when the table has none (a they/them character's "he") or an ambiguous form was not
    answered (`owns` None)."""
    rep = PRONOUN_SWAP.get(_pronoun_family(pronouns), {}).get(token.lower())
    if isinstance(rep, tuple):
        rep = "" if owns is None else rep[0 if owns else 1]
    if not rep:
        return ""
    if token.isupper() and len(token) > 1:
        return rep.upper()
    return rep[:1].upper() + rep[1:] if token[:1].isupper() else rep


def pronoun_neutral(token: str, owns: bool | None = None) -> str:
    """The token's they-form, the shape the read is shown it in (`beat_verify.
    pronoun_points_to`): a gendered word beside a name invites the reader to match genders,
    which is the mistake being repaired. "" for an ambiguous form not yet answered."""
    if token.lower() in ("he", "she"):
        return "they"
    return pronoun_swap("they/them", token.lower(), owns)


# --- the player's character, given the wrong body -------------------------------------
#
# Pronouns were never going to reach this and could not have. Measured in play: a
# character whose sheet said they/them stood in front of a mirror and was narrated
# "your eyes scan your face, noting the sharp lines of your jaw" and then "a faint,
# intricate pattern etched into the surface of your pectoralis major muscles" — a man's
# chest, in a paragraph containing no pronoun anywhere, because the narration is in the
# second person and the second person has no gender in English.
#
# So the pronoun check above is structurally blind to it, the brief's one sentence about
# pronouns had nothing to bite on, and the model wrote the body it defaults to. The
# repair is in two halves: the brief now says what the character *is* in plain words
# (`prompts.scene_brief`), and this catches it when that does not hold.
#
# Only anatomy that actually belongs to one body. "Jaw", "shoulders", "hands" and
# "chest" are everybody's and are not evidence of anything — a check that flagged them
# would fire on every correct description of a woman and make the prose worse for it.
_MALE_BODY = (r"beards?|bearded|stubble|moustaches?|mustaches?|whiskers|sideburns"
              r"|adam'?s apple|pectorals?|pectoralis|chest hair|manhood|penis|phallus"
              r"|testicles?|scrotum")
_FEMALE_BODY = (r"breasts?|bosom|cleavage|womb|uterus|vulva|vagina|ovaries"
                r"|nipples? swell")
_WRONG_BODY = {"woman": _MALE_BODY, "man": _FEMALE_BODY}

# How far back to look for who is speaking. Wide enough to reach past "You take a deep
# breath and begin to describe your chest, speaking in a low, matter-of-fact tone." and
# find the "You" that starts it.
_SPEAKER_LOOKBACK = 160


# Whose part it is, when something owns it. Read backwards from the part itself rather
# than forwards from a possessive, because the forward rule cannot cross a full stop and
# the model's punctuation is not reliable: the line that prompted this reads "'My chest
# is. muscular, with well-defined pectoralis muscles" — a stray period between the
# possessive and the part, and a gap rule that excludes "." saw nothing in it at all.
_POSSESSIVE = re.compile(r"\b(my|your|his|her|their|its|our)\b|['’]s\b", re.I)

# How far back a possessive still governs the part. Long enough for the broken sentence
# above (38 characters from "My" to "pectoralis"), short enough that it does not reach
# back into the previous speaker's turn.
_OWNER_LOOKBACK = 60


def _owner_of(text: str, at: int) -> str:
    """Who the part at this position belongs to: "my", "your", "his", "" for nobody."""
    window = text[max(0, at - _OWNER_LOOKBACK):at]
    found = list(_POSSESSIVE.finditer(window))
    if not found:
        return ""
    last = found[-1]
    return (last.group(1) or "someone").lower()


def _player_is_speaking(text: str, at: int, others: tuple[str, ...] = ()) -> bool:
    """Whether the "my" at this position belongs to the player's character.

    Read off the attribution in front of it, nearest wins. "Vorgath says, 'My beard…'"
    has his name closer than any "you", and is his to describe.
    """
    window = text[max(0, at - _SPEAKER_LOOKBACK):at]
    mine = [m.start() for m in re.finditer(r"\byou\b|\byour\b", window, re.I)]
    theirs = [m.start() for n in others if n
              for m in re.finditer(r"\b" + re.escape(n) + r"\b", window, re.I)]
    if not mine:
        return False
    return not theirs or max(mine) > max(theirs)


def _parts_of_the_player(text: str, marks: str, others: tuple[str, ...]):
    """Every match of `marks` that is a part of the player's character's body.

    The question is *whose body is being described*, not which pronoun happens to sit in
    front of the word — that is what the two versions before this got wrong, each in its
    own way. The first read only "your" and missed the turn where the character described
    herself out loud. The second added "my" as a prefix and still missed it, because the
    model wrote "'My chest is. muscular, with well-defined pectoralis muscles" and a
    forward rule that will not cross a full stop cannot get from the possessive to the
    part.

    So ownership is read backwards from the part, and there are exactly two ways for it
    to be the player's: the narration says "your", or the player is the one speaking and
    says "my". Anything owned by a third person is theirs.

    Who is speaking is read off the attribution rather than off a matched pair of quote
    marks, and that is not a shortcut. `_QUOTED` caps a span at 300 characters, and the
    real turn this was written against ran to a 500-character speech — so the quote never
    matched, the "inside a player quote" test answered no, and the check missed the very
    line it had just been extended to catch.
    """
    for m in re.finditer(rf"\b({marks})\b", text, re.I):
        owner = _owner_of(text, m.start())
        if owner == "your":
            yield m
        elif owner == "my" and _player_is_speaking(text, m.start(), others):
            yield m


def wrong_body(text: str, gender: str, others: tuple[str, ...] = ()) -> list[str]:
    """Sex-specific anatomy on the player's character's body.

    Whether the narration is describing her or she is describing herself, and neither
    case is reachable by a pronoun rule: "you" and "my" both carry no gender in English,
    which is the whole reason this check has to know what she *is* rather than what she
    is called. An unstated gender gets no opinion — most of the bestiary has none, and
    inventing one to check against would be the guess this field exists to stop.
    """
    marks = _WRONG_BODY.get(str(gender or "").strip().lower())
    if not marks or not text:
        return []
    found: list[str] = []
    for m in _parts_of_the_player(text, marks, tuple(others or ())):
        part = m.group(1).lower()
        if part not in found:
            found.append(part)
    return found


# What each wrong part becomes. Per gender, and this matters: the first version of this
# table swapped every chest word for the neutral "chest", which reads as a fix and is a
# quieter way of being wrong. "a woman should have breasts, whatever size they may be,
# otherwise its a man" — a woman looking at her own bare chest in a mirror does not see a
# neutral noun, and a narrator who has been stopped from saying the wrong thing but not
# told the right one will simply go vague forever.
#
# So the substitution asserts, where there is something to assert. Where there is not, it
# falls back to a part everybody has: a woman has no beard, and "jaw" is the true thing
# to say about the place one would be.
_RIGHT_PART = {
    "woman": {
        "pectoral": "breasts", "pectorals": "breasts", "pectoralis": "breasts",
        "chest hair": "breasts",
        "beard": "jaw", "beards": "jaw", "bearded": "bare",
        "stubble": "jaw", "whiskers": "jaw", "sideburns": "temples",
        "moustache": "mouth", "moustaches": "mouth",
        "mustache": "mouth", "mustaches": "mouth",
        "adam's apple": "throat", "adams apple": "throat",
        "manhood": "body", "penis": "body", "phallus": "body",
        "testicles": "body", "scrotum": "body",
    },
    "man": {
        "breast": "chest", "breasts": "chest", "bosom": "chest",
        "cleavage": "collarbone",
        "womb": "belly", "uterus": "belly", "ovaries": "belly",
        "vulva": "body", "vagina": "body",
    },
}

# "pectoralis major muscles" is one part with three words. Whatever qualifies the noun
# has to go with it, or the swap leaves "the surface of your chest major muscles".
_ANATOMY_TAIL = re.compile(r"\s+(?:major|minor)?\s*(?:muscles?)\b", re.I)


def right_body(text: str, gender: str,
               others: tuple[str, ...] = ()) -> tuple[str, list[str]]:
    """Swap anatomy that is not theirs for the part that is.

    The backstop, not the repair. `review` raises `wrong-body` first and the model gets a
    chance to rewrite the paragraph properly, which is much the better outcome — measured
    live, though, that rewrite does not always land: on the turn this was written for it
    had three findings to beat at once and kept the original, so "your pectoralis major
    muscles" reached the player a second time.

    Named for what it does now. It was `neutralise_body`, and neutral was the wrong
    target: swapping a woman's pectorals for a "chest" stops the sentence being wrong
    without ever making it right, and a narrator held to that produces a woman with no
    body at all.
    """
    said = str(gender or "").strip().lower()
    marks = _WRONG_BODY.get(said)
    table = _RIGHT_PART.get(said) or {}
    if not marks or not text:
        return text, []
    swapped: list[str] = []

    # The *same* matches the detector found, not a second regex that agrees with it by
    # eye. Two expressions drifted apart once already — the fix shaved the beard off a
    # face the detector had deliberately exempted — and this is the only way they cannot.
    #
    # Right to left, so an earlier replacement cannot shift the offsets of a later one.
    hits = list(_parts_of_the_player(text, marks, tuple(others or ())))
    out = text
    for m in reversed(hits):
        right = table.get(m.group(1).lower())
        if not right:
            continue
        swapped.append(m.group(1).lower())
        # By span, never `str.replace` — the trap `fix_hand_back` documents, where a
        # whitespace shift between what was found and what is replaced makes the fix a
        # silent no-op. Whatever qualifies the noun goes with it, or "your pectoralis
        # major muscles" becomes "your breasts major muscles".
        end = m.end()
        tail = _ANATOMY_TAIL.match(out, end)
        out = out[:m.start()] + right + out[(tail.end() if tail else end):]
    swapped.reverse()
    return out, swapped


# --- the narrator becoming a character ------------------------------------------------
#
# Measured in the same mirror scene: "Lyra stands beside me, her gaze locked onto the
# mirror, her eyes scanning every detail of my image." The narrator is not in the scene
# and has no image. This is the third-person slip inverted — instead of pushing the
# player out to arm's length it pulls the narrator in — and the existing check cannot see
# it, because it looks for the player's *name* and there is none here.
# Case-insensitive, and that flag is load-bearing: without it the lowercase `i` in
# this pattern can never match the always-capitalised pronoun, and the detector spent
# its whole life blind to the single commonest first-person word. "As I push through,
# the wood darkens" shipped undetected; the audit only caught its neighbour because
# the same sentence also said "myself".
_FIRST_PERSON = re.compile(r"\b(?:i|me|my|mine|myself)\b", re.I)


def narrator_in_first_person(text: str) -> list[str]:
    """First-person words in narration. Dialogue is exempt — everybody says "I" — and
    so is a sentence reporting a written thing, the same exemption the converter makes:
    a sign that reads "I buy old iron" is the sign speaking, not the narrator."""
    found: set[str] = set()
    for sentence in _SENTENCE.findall(unquoted(text or "")):
        if _WRITTEN_ARTIFACT.search(sentence):
            continue
        found |= {m.group(0).lower() for m in _FIRST_PERSON.finditer(sentence)}
    return sorted(found)


# Enemies who exist only in the prose. Measured at the Zhilvarnia gate: the engine
# printed "The fight is over" while the narration had officials "regain their composure
# and press forward, trying to overwhelm you with sheer numbers" — a group the scene
# never contained. A group-noun within reach of a closing-in verb is the shape; the
# caller gates it on the scene actually holding no living opposition, so a real second
# wave is never touched.
_PHANTOM_OPPOSITION = re.compile(
    r"\b(?:guards?|officials?|soldiers?|watchmen|attackers?|enemies|assailants?|"
    r"the\s+rest\s+of\s+them|they)\b[^.!?]{0,80}?"
    r"\b(?:closing\s+in|close\s+in|press(?:es|ing)?\s+forward|surround(?:ing)?|"
    r"advance|advancing|charg(?:e|es|ing)|moving\s+to\s+(?:surround|attack)|"
    r"overwhelm|regroup(?:ing)?|form(?:ing)?\s+a\s+(?:defensive\s+)?line)\b", re.I)


# The model's own option menu, bleeding into the book. Measured on the second prompt
# of a live session: "the stranger: * the onlooker off your opponent * the passer-by
# to disarm or disable them * ... : None required; you've already acted." — a
# suggestions list, half-mangled by the stranger-renamer, shipped as narration. Prose
# never bullet-points and a narrator never tells the player what they are "required"
# to do; both shapes are cut whole.
_LEAKED_OPTIONS = re.compile(
    r"\s\*\s|\bNone required\b|\byou'?ve already acted\b|\bchoose one of\b|"
    # "(Combat is now ongoing." and "(You are still in the midst of a fight. )" —
    # the GM whispering stage directions in parentheses, measured twice live.
    r"\byour options are\b|\(\s*Combat is now|\(\s*You are still in the midst|"
    # "Suggested actions: ..." and "Next, you'll wait for your decision before
    # proceeding with the scene." — the scaffold reciting itself, measured live
    # in the Eldrida beat.
    r"\bSuggested actions?\s*:|\bNext, you'?ll wait for your decision\b|"
    r"\bwait for your decision before proceeding\b", re.I)


# What a corpse may still do in a sentence. Lying there, being looked at, being
# stripped — anything else is the resurrection the scene panel contradicts.
_DEAD_MAY = re.compile(
    # "still" only as posture — bare, it matched "still reeling from your earlier
    # strike" and a dead merchant walked a whole beat behind that one adverb.
    r"\b(?:lies|lay|lying|dead|corpse|body|bod(?:y|ies)|motionless|fallen|"
    r"lies still|lying still|crumpled|sprawled|remains?|blood|late)\b", re.I)


# The player is the subject, so whoever is named after them is not the one acting — and
# this is usually the killing blow itself. "You cut the thug down where he stands" names
# a man who is dead by the end of the sentence, which is the one sentence about him that
# MUST survive.
#
# Measured, and it was deleting them: "You kill the thug.", "You drive your blade through
# the thug and he drops." and "Your fist connects with a meaty thud and the thug crashes
# to the deck." were all cut whole, because the dead list is built from live `hp <= 0`
# and is already true the instant the blow resolves. Stage 6a made it bite harder by
# telling the narrator about the death, so the model writes these sentences more often —
# a live prose loss that the tell fix made worse until this went in beside it.
#
# The cost, stated rather than hidden: "You watch the thug get up and run" now survives.
# That is far rarer than a kill, and the engine's own tell states the death regardless.
_PLAYER_ACTS = re.compile(r"[\"“'‘]?\s*Your?\b", re.I)


def _shared_with_the_living(said: str, living_words: list[list[str]]) -> bool:
    """Whether the words that named a dead actor would name a living one just as well:
    "thug" when a living "thug" or "second thug" stands here."""
    words = said.lower().split()
    n = len(words)
    return any(words == lw[i:i + n] for lw in living_words for i in range(len(lw) - n + 1))


def cut_dead_men_walking(text: str, dead_names, fresh=(),
                         living=(), spare=None, engine_lines=(),
                         player_names=()) -> tuple[str, list[str]]:
    """Drop sentences where a dead actor gets up and acts.

    Measured across a live session: the stranger died in the opening turns, the panel
    said Dead beside his name for the rest of the evening, and the narration kept
    casting him — "The stranger from earlier bursts out of nowhere, grabbing at your
    arm", yelling, glaring, stumbling. A sentence naming the dead survives when it
    treats them as dead (lying, fallen, a body, being stripped); one that has them
    doing anything else is cut whole.

    `fresh` names whoever died THIS turn. For them a sentence carrying felling or
    death language is the killing blow itself and is kept — "the sailor crumples to
    the deck and does not move" has no word from `_DEAD_MAY` in it, and until this
    it was cut as a dead man acting, which left the beat with no death in it at all
    and handed the page to `press_the_death`'s one template. Measured in
    `spooter.json`: four kills, four identical appended lines. Long-dead actors keep
    the strict rule, because "the stranger collapses" two turns after he died is the
    resurrection this cut exists for.

    `living` names everybody here who is not dead. A dead name the sentence used that
    fits one of them word for word is not evidence of a corpse acting, and the sentence
    is left alone. Measured in the 2026-09-27 fight audit (gemma-4-12B): the scene held
    two actors both named "thug", one dead, and this cut deleted "The thug lets out a
    desperate, rattling groan and shuffles forward…" on the LIVING thug's own turn — the
    one sentence that said who was acting. Inform's parser, given words that fit two
    objects, asks "which do you mean?" rather than guess; with nobody to ask, the cut
    declines. The mint now names the newcomer apart ("second thug",
    `bestiary.name_apart`), and the model still writes "the thug" for him, which is why
    a living name CONTAINING the words counts too. The cost, stated: a dead "thug" who
    really does rise beside a living "second thug" is no longer cut.

    `spare(sentence, words)` is gm/mentions.py's answer to "is the person these words
    name in this sentence alive" — True keeps the sentence. Measured 2026-09-27
    (docs/wrong-actor.md): two thugs, one dead, and the LIVING thug's groan on his own
    turn was cut because the words "the thug" also named a corpse.

    `engine_lines` are the sentences of this turn's own tells whose actor is alive
    (`GMAgent._groom` picks them by the outcome's `actor`, a ref): the dead in them are
    what is worked on, never who works — the engine does not write a corpse acting. And
    `player_names` open a sentence the way "You" does (`_PLAYER_ACTS`): the engine's own
    line names the player's character until the groom makes it "you". Measured on the
    narration diagnosis bench (2026-11-04, mechanism 1): the engine's harvest line stood
    in for a remade slot — "<the PC> peels the wolf pelt off the wolf. <the PC> cuts
    the sinew thread from the wolf." — and both were cut as the dead wolf
    acting; the page kept only "You gain 2 mastery for the work."

    A sentence cut from the middle is cut from its first word, so the sentences either
    side keep the space between them. `_SENTENCE` carries the whitespace in front of a
    sentence, and `_without` also eats the space after a span, so the cut glued its
    neighbours — "for the work.You remain focused", on the same bench (`_cut_sentences`
    learned the same on 2026-10-17).
    """
    if not text or not dead_names:
        return text or "", []
    names = [n for n in dead_names if n and len(n) >= 3]
    if not names:
        return text, []
    # Longest first and whole words: "second thug" must be read as itself before "thug"
    # is read inside it, and "thug" is not the start of "thuggish".
    names = sorted(set(names), key=len, reverse=True)
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in names)
                         + r")(?!\w)", re.I)
    living_words = [str(n).lower().split() for n in living or () if n and str(n).strip()]
    just_died = re.compile("|".join(re.escape(n) for n in fresh if n and len(n) >= 3),
                           re.I) if any(n and len(n) >= 3 for n in fresh) else None
    told = {" ".join(str(x).split()) for x in engine_lines or () if str(x).strip()}
    players = [str(n).strip() for n in player_names or () if str(n or "").strip()]
    cut, spans = [], []
    for m in _SENTENCE.finditer(text):
        s = m.group(0)
        hit = next((h for h in pattern.finditer(s)
                    if not _shared_with_the_living(h.group(0), living_words)), None)
        dying_now = bool(just_died and just_died.search(s)
                         and (felled(s) or _DEATH_LANGUAGE.search(s)))
        opens = s.strip()
        if hit and not dying_now and not _DEAD_MAY.search(s) \
                and not _PLAYER_ACTS.match(opens) \
                and not any(opens.startswith(n) for n in players) \
                and " ".join(opens.split()) not in told \
                and not (spare and spare(s, hit.group(0))):
            # The quote exemption exists so a living speaker may *mention* the
            # dead — and it let the dead keep talking, measured live: a merchant
            # at -19 spat "You'll pay for this!" and nodded through two beats,
            # protected by his own quotation marks. The exemption now holds only
            # when the dead name sits INSIDE the quoted span; a dead man as the
            # speaker outside the quotes is cut, speech and all.
            # A quote OPENER, not any apostrophe: "it's" must not shield a dead
            # man named after the contraction.
            opener = speech.first_opening(s)
            if opener is None or hit.start() < opener:
                cut.append(s.strip())
                # From its first word, unless it opens the text (see the docstring).
                start = m.start() if m.start() == 0 else \
                    m.start() + (len(s) - len(s.lstrip()))
                spans.append((start, m.end()))
    if not cut:
        return text, []
    return _without(text, spans), cut


def strip_leaked_options(text: str) -> tuple[str, list[str]]:
    """Drop sentences where the option menu leaked into the narration."""
    if not text:
        return text or "", []
    hits = [m for m in _SENTENCE.finditer(text) if _LEAKED_OPTIONS.search(m.group(0))]
    if not hits:
        return text, []
    return _without(text, [m.span() for m in hits]), [m.group(0).strip() for m in hits]


def cut_phantom_opposition(text: str) -> tuple[str, list[str]]:
    """Drop sentences that press an attack nobody is present to press.

    Sentence-level, like `drop_repeated_beats`: the surrounding prose (the crowd, the
    aftermath, the hand-back) is usually fine, and one sentence of ghosts does not
    forfeit the paragraph. Quoted speech is exempt — a frightened bystander may say
    the guards are coming, and being wrong out loud is in character.
    """
    if not text:
        return text or "", []
    hits = [m for m in _SENTENCE.finditer(text)
            if _PHANTOM_OPPOSITION.search(m.group(0)) and not speech.opens(m.group(0))
            and '"' not in m.group(0) and "“" not in m.group(0)]
    if not hits:
        return text, []
    return _without(text, [m.span() for m in hits]), [m.group(0).strip() for m in hits]


# An ally the player has not got. Measured in the tavern: the killing blow came back as
# "your fist connects with a meaty impact, and **your companion's** next swing brings you
# another crushing blow" — Grist was alone in that fight, and had been for the whole
# scene. The invented-name check cannot see this: "companion" is a common noun with no
# capital letter, so there is nothing for a name check to catch.
_COMPANION = re.compile(
    r"\byour (?:companion|companions|ally|allies|friend|friends|comrade|comrades"
    r"|partner|band|party|group|men|people|crew)\b"
    r"|\bthe others\b|\byour side\b|\bone of your (?:companions|allies|friends)\b",
    re.I)


# The second read's question for a flagged sentence (`review`, `GMAgent._cut_untrue`).
# Probed 2026-10-17, gemma-4-12B x2, on 13 narration sentences the finder flags: the
# report's companion and three made allies kept 8 of 8; "the others" watching, fleeing or
# hoisting a bucket, "your side" as a wound or a hip, and friends remembered refuted 18 of
# 18. A longer wording naming those exclusions scored the same, so the short one stands.
COMPANION_QUESTION = "Does this sentence show somebody fighting beside you or on your side now?"


def invented_companions(text: str) -> list[str]:
    """Phrases that hand the player somebody who is not there."""
    return sorted({m.group(0) for m in _COMPANION.finditer(text or "")})


def invented_names(text: str, known: set[str]) -> list[str]:
    """Capitalised words that name nobody the world knows about.

    Conservative on purpose: a false positive costs a repair call and makes the prose
    blander, so sentence-initial words are skipped entirely and anything the world, the
    scene or the rules already contain is allowed.
    """
    # Straight apostrophes throughout. The world writes Khy'vyr; the model, asked to
    # use only the material's names, wrote Khy’vyr — the same name with the curly
    # quote its training prefers — and was told it had invented a people. Measured
    # 2026-09-18 on two opening drafts of five, each costing a repair call.
    allowed = {w.lower() for name in known
               for w in _WORD.findall(name.lower().replace("’", "'"))}
    whole = {" ".join(str(name).lower().split()) for name in known}
    found: list[str] = []
    for sentence in _SENTENCE.findall(text or ""):
        tokens = re.findall(r"\b[A-Z][a-zA-Z'’-]{2,}\b", sentence)
        if not tokens:
            continue
        # A place, by its shape: a capitalised token beside a place noun, or a place
        # noun after a possessive ("the Weaver's Rest"), is somewhere, not somebody.
        words = re.findall(r"[A-Za-z][a-zA-Z'’-]*", sentence)
        placed: set[str] = set()
        for i, w in enumerate(words):
            prev = words[i - 1] if i else ""
            nxt = words[i + 1] if i + 1 < len(words) else ""
            # Both halves capitalised: "Salt Market" and "the Weaver's Rest" are places;
            # "let Kaida rest" and "Serath Vale steps out" are people doing things.
            if (w[:1].isupper() and w.lower() in PLACE_NOUNS
                    and (prev[:1].isupper() or prev.endswith(("'s", "’s")))):
                placed.add(w)
                if prev[:1].isupper():
                    placed.add(prev)
            elif nxt[:1].isupper() and nxt.lower() in PLACE_NOUNS and w[:1].isupper():
                placed.add(w)
        first = sentence.strip().split(" ")[0].strip(".,!?;:'\"")
        # A quote begins a sentence too. `_SENTENCE` splits on full stops, so the first
        # word *inside* speech sits mid-sentence and was read as a name: measured across
        # two 60-turn runs, "Enjoy", "Ask", "Meet", "Just" and "Very" were all reported as
        # invented people, every one of them the opening word of somebody's line.
        opens_speech = speech.line_openers(sentence)
        for tok in tokens:
            low = tok.lower().replace("’", "'")
            # The whole token first, so a name that owns its apostrophe survives: this
            # world's people are Khy'vyr and Khra'gix, and splitting before checking
            # would reduce them to "khy" and report both as invented.
            if low in _NOT_A_NAME or low in allowed:
                continue
            # "Khy'vyr-style", "Nirkor-made": a known name with a hyphenated tail is
            # the known name, used as an adjective. Measured on the same drafts.
            if "-" in low and low.split("-")[0] in allowed:
                continue
            # "Thrain's place" is Thrain, who exists. Reading the possessive as its own
            # token reported a real clan elder as an invention.
            stem = re.sub(r"['’]s$", "", low)
            if stem != low and (stem in allowed or stem in _NOT_A_NAME):
                continue
            # A known thing counted: the tell said "6× Glow Mote", the prose "six Glow
            # Motes", and the plural was un-named into "collecting six the stranger"
            # (playtest 2026-11-20 #12). Only a whole known name counted, never a known word:
            # "the Sisters of the Veil" is an invented order, whatever "sister" is (the
            # replay corpus, 2026-09-25-strangers).
            if low.endswith("s"):
                at = sentence.find(tok)
                prev = (re.findall(r"[A-Za-z][a-zA-Z'’-]*", sentence[:at]) or [""])[-1].lower()
                # The two-word name only: the world's single capitalised words ("Sister")
                # are in `known` as vocabulary, and a lone plural of one proves nothing.
                if any(f"{prev} {s}" in whole
                       for s in (low[:-1], low[:-2] if low.endswith("es") else "")
                       if s):
                    continue
            # "I've", "I'll", "We're" — a capitalised contraction is not a name. Tested
            # on the head rather than a list of forms, so every contraction of a word
            # already known not to be a name is covered without enumerating them.
            if re.split(r"['’]", low)[0] in _NOT_A_NAME:
                continue
            if tok == first or tok in opens_speech:   # a sentence start proves nothing
                continue
            # A counted word is a kind, not a person ("the two Orcs", `_COUNTED_BEFORE`).
            at = sentence.find(tok)
            if at > 0 and _COUNTED_BEFORE.search(sentence[:at]):
                continue
            if tok in placed:
                continue
            if low not in found:
                found.append(tok)
    return found


# --- texture: what can be measured about prose without lying about it ---------------------
#
# The instruction was to score whether the prose is any *good*. The honest answer is that
# most of what "good" means cannot be measured here, and CLAUDE.md says why: counting
# sensory words or scoring vividness with a regex is named there as the kind of metric that
# has given confident, wrong answers about quality.
#
# So this measures symptoms of *formula*, which is a different thing and is real. The
# precedent is "ten of ten paragraphs ended the same way" — countable, undeniable, and
# fixed once seen. Everything here is a number a person can check by reading the prose.
#
# Measured on 20 real town turns, llama3.1:8b, 2026-08-25, the first run in which the
# harness actually read the prose at all:
#
#     length          mean 839 chars, median 760, range 559-1165
#     sentences       170, mean 17.0 words, stdev 8.7
#     openings        varied — the most repeated turn-opener appeared twice in nineteen
#     second person   31 of 170 sentences begin "you" (18%)
#     dialogue        9 of 19 turns contain speech, and 7 of 7 spoken questions were
#                     answered in somebody's own words
#
# That corpus shows no formula defect these measures can see, which is the finding rather
# than a failure of the measures. They are reported by `tools/narrator_audit.py` so drift
# has a baseline to drift *from* — a number nobody is watching is not a measurement.
_OPENER_WORDS = 2

# --- the narrator measured against itself -------------------------------------------------
#
# Holtzman's *Repetition* metric counts a phrase repeating three times at the END of one
# generation, which scores this project's problem at zero; distinct-n falls with length
# whatever the model does (Rethinking and Refining the Distinct Metric, ACL 2022). The
# two that fit are the self-repetition score of Salkar et al. (AACL 2022) — n-grams of
# four or more words that appear in MORE THAN ONE output of the same system — and the
# gzip compression ratio Shaib et al. (2024) recommend as the cheap measure that tracks
# the n-gram ones. Both are a few lines and need nothing installed. docs/narrator-guards.md.

# Words that carry no content on their own. A four-word phrase made only of these ("and
# then it is") is English, not a tic; one with a single content word in it ("the
# transition from the") is exactly the kind of tic that was measured.
_FUNCTION_WORDS = frozenset({
    "the", "a", "an", "and", "or", "but", "of", "to", "in", "on", "at", "by", "for",
    "from", "with", "as", "is", "are", "was", "were", "be", "been", "it", "its", "you",
    "your", "he", "she", "they", "his", "her", "their", "them", "him", "that", "this",
    "there", "here", "then", "than", "not", "no", "so", "if", "into", "out", "up",
    "down", "over", "under", "off", "do", "does", "did", "have", "has", "had", "what",
    "who", "which", "when", "where", "how", "own", "one", "all", "some", "any",
})

# The recent-beat windows the phrase check reads, and the thresholds. Four words in
# three of twelve is a phrase the narrator is settling into (the baseline's worst was
# twelve of fifty-three); six words shared with two of the last eight is a clause being
# lifted whole. See `recurring_phrases` for why not one of eight.
PHRASE_WINDOW = 12
PHRASE_REPEATS = 3
LIFT_WINDOW = 8
LIFT_LENGTH = 6


_CASED_WORD = re.compile(r"[A-Za-z][A-Za-z']*")


def _phrase_grams(text: str, n: int) -> set[tuple]:
    """The n-word phrases of a beat that could be a tic: speech and the hand-back
    stripped, at least one content word in each, and no phrase that is mostly a proper
    name — "the Guild of Salt and Timber" recurring is the world, not a formula."""
    body = unquoted(text or "")
    sentences = [s for s in _sentences(body) if not s.rstrip().endswith("?")]
    out: set[tuple] = set()
    for s in sentences:
        cased = _CASED_WORD.findall(s)
        for i in range(max(0, len(cased) - n + 1)):
            span = cased[i:i + n]
            # Capitals past the first word of the sentence are names.
            names = sum(1 for k, x in enumerate(span) if x[:1].isupper() and (i + k) > 0)
            if names >= 2:
                continue
            g = tuple(x.lower() for x in span)
            if any(x not in _FUNCTION_WORDS for x in g):
                out.add(g)
    return out


def recurring_phrases(text: str, earlier: list[str] | None,
                      window: int = PHRASE_WINDOW, repeats: int = PHRASE_REPEATS,
                      lift_window: int = LIFT_WINDOW,
                      lift_length: int = LIFT_LENGTH) -> list[tuple[str, int]]:
    """The phrases of this beat that recent beats already used, worst first.

    Returns `(phrase, beats)` pairs: four-word phrases found in `repeats` or more of
    the last `window` beats, and `lift_length`-word phrases found in two or more of the
    last `lift_window`. Calibrated on the 2026-09-17 baseline: at "any of the last
    eight" the six-word rule fired on 29 of 56 beats, most of them a beat honestly
    continuing the scene of the one before it ("the slap of water against the pilings"
    while still standing at the river); at two of eight, 17 of 56, every one a tic. A
    phrase is counted once per beat it appears in, so a beat that says a thing twice is
    one beat.
    """
    if not text or not earlier:
        return []
    mine4 = _phrase_grams(text, 4)
    mine6 = _phrase_grams(text, lift_length)
    if not mine4 and not mine6:
        return []
    count4: Counter = Counter()
    count6: Counter = Counter()
    recent = [e for e in earlier if e][-window:]
    for i, beat in enumerate(recent):
        theirs4 = _phrase_grams(beat, 4) & mine4
        count4.update(theirs4)
        if i >= len(recent) - lift_window:
            count6.update(_phrase_grams(beat, lift_length) & mine6)
    found: dict[str, int] = {}
    for g, c in count6.items():
        if c >= 2:
            found[" ".join(g)] = c
    for g, c in count4.items():
        if c >= repeats:
            phrase = " ".join(g)
            # A four-word phrase inside a six-word one already reported is the same
            # finding twice.
            if not any(phrase in longer for longer in found):
                found[phrase] = max(c, found.get(phrase, 0))
    return sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))


def self_repetition(turns: list[str], n: int = 4) -> dict:
    """Salkar et al.'s self-repetition, over a run: the share of each beat's n-word
    phrases that also appear in some OTHER beat of the same run, averaged, plus the
    phrases that recur in most beats. Speech and hand-backs excluded, as above."""
    grams = [_phrase_grams(t, n) for t in (turns or []) if t]
    if len(grams) < 2:
        return {"score": 0.0, "beats": len(grams), "top": []}
    in_beats: Counter = Counter()
    for g in grams:
        in_beats.update(g)
    shares = []
    for g in grams:
        if not g:
            continue
        shared = sum(1 for x in g if in_beats[x] > 1)
        shares.append(shared / len(g))
    top = [(" ".join(g), c) for g, c in in_beats.most_common(60) if c >= 3][:12]
    return {
        "score": round(sum(shares) / len(shares), 3) if shares else 0.0,
        "beats": len(grams),
        "top": top,
    }


def compression_ratio(turns: list[str]) -> float:
    """Bytes of prose per byte of gzip — Shaib et al.'s direction, so HIGHER is samer:
    redundant text compresses further. Reported beside length, as they insist, because
    a longer run compresses better whatever its variety."""
    import gzip

    joined = "\n".join(t for t in (turns or []) if t).encode("utf-8")
    if not joined:
        return 0.0
    return round(len(joined) / max(1, len(gzip.compress(joined))), 3)


# How much opener reuse is too much. The measured rate is 2 repeats in 19 turns; a run
# where more than a third of turns open the same way is formulaic in the sense that has
# been fixed here before, and is nowhere near what a healthy run does.
FORMULA_SHARE = 0.34


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE.findall(text or "") if s.strip()]


def opening_of(sentence: str, words: int = _OPENER_WORDS) -> str:
    """The first couple of words, lowercased — the handle a formula is held by."""
    found = re.findall(r"[A-Za-z']+", sentence or "")
    return " ".join(w.lower() for w in found[:words])


def texture(text: str, earlier: list[str] | None = None) -> dict:
    """Countable facts about one turn's prose.

    No verdict attached. A caller that wants one applies its own threshold — `review`
    uses exactly one of these, and only at a share no healthy run approaches.
    """
    sentences = _sentences(text)
    lengths = [len(re.findall(r"[A-Za-z']+", s)) for s in sentences]
    openers = [opening_of(s) for s in sentences]
    before = [opening_of(s) for e in (earlier or []) for s in _sentences(e)]
    return {
        "chars": len(text or ""),
        "sentences": len(sentences),
        "words_mean": round(sum(lengths) / len(lengths), 1) if lengths else 0.0,
        # Spread, not average. A page of fourteen-word sentences and a page that runs
        # from four words to forty read nothing alike and average the same.
        "words_spread": (round(statistics.pstdev(lengths), 1)
                         if len(lengths) > 1 else 0.0),
        "opens": openers[0] if openers else "",
        # Openings this turn shares with the turns just before it. The soft form of
        # `repeats-an-earlier-beat`, which only catches a whole sentence repeated exactly.
        "echoed_openings": sum(1 for o in openers if o and o in before),
        "second_person": sum(1 for o in openers if o.split()[:1] == ["you"]),
        "has_speech": speech.has_speech(text or "", 4),
    }


def formulaic(turns: list[str]) -> tuple[float, str]:
    """How much of a run opens the same way, and the opener that does it.

    For the harness rather than for a turn: formula is a property of a session, and a
    single turn opening "You step" says nothing at all.
    """
    firsts = [opening_of(_sentences(t)[0]) for t in turns if _sentences(t)]
    if not firsts:
        return 0.0, ""
    counted = Counter(firsts).most_common(1)[0]
    return counted[1] / len(firsts), counted[0]


# --- the consequence call ------------------------------------------------------------------

# The scaffold headers of `prompts.call_two_messages`, as they come back when a model
# echoes its own prompt. Measured on richardyoung/qwen3-4b-instruct-2507-abliterated,
# first live playtest turn: the whole user message came back inside the answer — headers,
# bullet lists, the lot — repeated four times over, 2,897 characters written straight into
# the transcript because nothing stood between call 2 and `c.transcript.append`.
#
# Matched anywhere, not only at line starts: the echoed header lands mid-line whenever the
# model glues it to the end of a sentence — "...falling. The player said: I look around" —
# and an anchored pattern left exactly that fragment in front of the player.
_SCAFFOLD = re.compile(
    r"(?:the player said|you had already narrated|what the engine decided"
    r"|why it was rolled|it is [^\n.]{1,60}'s turn, not the player's)\b[:\s]*[^\n]*"
    r"|^\s*-\s.*$", re.I | re.M)

# Two or three sentences is the brief; this is far past any honest answer and exists so a
# looping model cannot write a page. Same reasoning as MAX_COMBAT_CHARS: a cap set above
# everything legitimate catches only the pathological.
MAX_CONSEQUENCE_CHARS = 700


# The consequence example's own scenery, which was chosen to exist nowhere in the shipped
# world precisely so this list could be written. Verified live within the hour: llama
# narrated a guild-yard punch and continued "the ferry's motion is starting to get worse,
# and you can feel it pulling loose from its moorings" — a paraphrase, which no verbatim
# check can touch, but the nouns give it away. A sentence naming one of these is the
# example bleeding through, unless the turn itself is genuinely about a ferry — which is
# what the `context` parameter decides.
_EXAMPLE_MARKS = ("ferry", "mooring", "piling", "ashka", "verel", "old man", "ferryman",
                  "boathook")

# The NPC-turn examples have a cast of their own, and it bleeds the same way: in a real
# bear fight the bear's turn was narrated as "The thug, grinning..., swinging the sap" and
# the consequence call staggered "the old man" — the worked examples playing themselves
# instead of the scene, in common nouns no capitalised-name check can see. Unlike the
# ferry, a thug and a guildhand genuinely exist as templates, so the context parameter is
# what keeps a real thug fight narratable: the caller passes the scene's actual cast.
_NPC_EXAMPLE_MARKS = ("thug", "guildhand", "old man")
# Not "sap": it is the thug template's real weapon, so a genuine thug fight talks about
# it constantly, and every bled sentence observed live named its wielder anyway.


def _example_bled(sentence_key: str, marks, low_context: str) -> bool:
    """Whether a sentence names the worked examples' own cast or scenery.

    Word-boundary matches, not substrings — "sap" must not condemn "sapling", and it was
    substring matching that would have made this check too eager to ship for the NPC
    marks at all.
    """
    for mark in marks:
        # A trailing s is allowed — the live ferry catch was the plural "moorings" —
        # but nothing longer: "sapling" is not "sap".
        if re.search(rf"\b{re.escape(mark)}s?\b", sentence_key) and mark not in low_context:
            return True
    return False


def strip_example_cast(text: str, context: str, marks=_NPC_EXAMPLE_MARKS) -> str:
    """Drop the sentences in which a worked example plays itself.

    Same doctrine as `clean_consequence`, applied to NPC-turn narration: detect
    mechanically, and cutting too much is safe because the engine's own tell still says
    what happened. `context` is everything the turn is genuinely about — the scene's
    cast above all — and a mark found there is not a bleed.
    """
    if not text:
        return ""
    low_context = (context or "").lower()
    kept = [(" ".join(s.split())) for s in _SENTENCE.findall(text)
            if not _example_bled(s.lower().strip(".!? "), marks, low_context)]
    out = " ".join(kept).strip()
    if not re.search(r"[a-zA-Z]", out):
        return ""
    return out


def clean_consequence(text: str, example_answer: str = "", context: str = "") -> str:
    """What survives of a call-2 reply once the prompt itself is taken back out of it.

    Everything here is mechanical — no model call, following the rule that held all
    through World Bible: detect mechanically, and only then decide whether to repair.
    The caller treats an empty answer as "render the engine's tells raw", which is always
    correct and never invents anything, so cutting too much is safe and cutting too
    little puts prompt scaffolding in front of the player.

    Three cuts, in the order the damage was observed:

    - scaffold lines: the model returning its own prompt as prose;
    - the worked example's answer: the 4B copied it word for word, and because the example
      had been written about the very guildhand the fixture opens on, the plagiarism read
      exactly like play and narrated the player over a wall they never went near;
    - repetition: the loop that wrote the same paragraph four times. Sentences are kept
      once, in order, and the text is capped.
    """
    if not text:
        return ""
    text = _SCAFFOLD.sub("", text)

    if example_answer:
        for sentence in _SENTENCE.findall(example_answer):
            wanted = sentence.strip()
            if len(wanted) > 20:
                text = text.replace(wanted, "")

    low_context = (context or "").lower()
    seen: set[str] = set()
    kept: list[str] = []
    for sentence in _SENTENCE.findall(text):
        s = " ".join(sentence.split())
        key = s.lower().strip(".!? ")
        if not key or key in seen:
            continue
        if _example_bled(key, _EXAMPLE_MARKS, low_context):
            continue
        seen.add(key)
        kept.append(s)
    out = " ".join(kept).strip()
    # A residue with no letters — a lone "-", a stray bullet glyph — is not a sentence,
    # and rendering it prints punctuation as the GM's whole reply. Observed live: the
    # transcript line read exactly "-".
    if not re.search(r"[a-zA-Z]", out):
        return ""
    return out[:MAX_CONSEQUENCE_CHARS].rstrip()


# What counts as the prose having actually put a death on the page.
_DEATH_LANGUAGE = re.compile(
    r"\b(dead|dies|died|dying|lifeless|corpse|slain|kills?|killed|"
    r"no longer breath\w*|last breath|life leaves|lifeblood|"
    # A death described without the word. Measured 2026-09-18: "He collapses into
    # the dirt … He doesn't move." was not accepted, and the backstop APPENDED a
    # second death — "The head is simply gone, and the body stands … spraying" —
    # after a beat that had already laid him in the dirt with a caved cheek.
    r"(?:doesn't|does not|did not|didn't|will not|won't|never) (?:move|moves|stir|stirs|"
    r"get up|gets up|rise|rises|breathe|breathes)(?: again)?|"
    r"(?:lies?|lay|lying) (?:still|motionless|unmoving)|stops? moving|"
    r"stopped moving|goes still|went still|never moves? again|motionless)\b", re.I)


def death_on_the_page(text: str, name: str) -> bool:
    """Whether the prose already commits to this actor's death.

    A sentence naming them (or carrying a third-person pronoun, which in a beat about
    one death is them) with death language in it. Shared by the finding in `review`
    and by the backstop below, so the two cannot disagree about what counts.
    """
    first = str(name or "").split()[0] if str(name or "").strip() else ""
    if not first:
        return False
    return any(_DEATH_LANGUAGE.search(s) for s in _sentences(text)
               if re.search(rf"\b{re.escape(first)}", s, re.I)
               or re.search(r"\b(he|she|they)\b", s, re.I))


def definite(name: str) -> str:
    """"sailor" → "the sailor"; "Grist" and "the watchman" stay as they are.

    Measured in `spooter.json`: four death lines reading "fell sailor as unmake them",
    because the actor's name was a bare common noun and the template pasted it in
    unchanged. A capitalised name is a proper name; a lowercase one is a kind of
    person and takes the article.
    """
    name = " ".join(str(name or "").split())
    if not name:
        return name
    first = name.split()[0]
    if first[:1].isupper() or first.lower() in {"the", "a", "an", "your", "his", "her",
                                                  "their", "its", "my", "our", "some"}:
        return name
    return "the " + name


# How the death line is chosen: by what the blow was and how far past dead it went,
# never by asking for variety.
#
# Measured 2026-09-17 in the player's own saves: `spooter.json`, eleven beats, four
# kills, four BYTE-IDENTICAL sentences — "The blow does not so much fell sailor as
# unmake them…" — because a one-punch kill reaches the top rung every time and the top
# rung held exactly one line. The player quoted it back as the narrator's tic. It was
# ours.
#
# Rebuilt the way six codebases that were read at source do it (docs/narrator-guards.md):
# CircleMUD consults a random pool only for misses and death blows, and every death line
# in it is anatomical and specific to the attack type; QuickMUD (a ROM fork — stock ROM
# 2.4 used absolute damage) keys severity on damage as a share of the victim's own hit
# points; Discworld crosses attack type with body part; DCSS lets the target supply the
# image. None of them fixed thin, repetitive kill text
# by asking for variety — they added mechanical axes and kept the pools tiny. So: three
# lines per cell, each concrete, keyed on the damage family and the margin bucket, and
# chosen least-recently-used per campaign, which is Inform 7's default `[at random]`
# ("the same choice cannot come up twice running … to avoid the deadening effect of
# repeating the exact same message") made deterministic.
#
# Slots: {name} (with its article), {subj}/{Subj}, {obj}, {poss}, {self}, {is_}, {was},
# {has}, {does}, and the verb suffixes {s}/{es}, so a group actor ("the guards") reads as
# grammatically as one person. No number anywhere: the third law.
# Every line says "dead" in as many words. `death_on_the_page` is what decides whether
# a death reached the page, and a backstop whose own sentence it could not recognise
# would be pressed again by the next pass over the same beat.
_DEATHS: dict[str, dict[str, list[str]]] = {
    "bludgeoning": {
        "barely": [
            "{name} take{s} it on the side of the head and {poss} knees go first; {subj} "
            "{is_} on the ground before {poss} hands know to break the fall, and {subj} "
            "{does} not get up. {Subj} {is_} dead.",
            "The blow lands under {poss} ear. {name} stand{s} one moment longer with "
            "{poss} mouth working, then fold{s} sideways and lie{s} dead.",
            "It catches {name} across the temple; {subj} sit{s} down hard, sway{s} once, "
            "and slump{s} over dead.",
        ],
        "ruinous": [
            "The impact caves in the side of {poss} skull. {name} drop{s} dead where "
            "{subj} stood, one arm flung out, and the only movement after that is the "
            "blood finding the low side of the floor.",
            "{name}'s chest gives under it with a sound like a crate stove in. {Subj} "
            "{is_} thrown back a step, {poss} legs already gone, and land{s} dead.",
            "It breaks {poss} neck. {name}'s head goes over at an angle no living neck "
            "allows and {subj} drop{s} in a heap, dead before the fall is done.",
        ],
        "overkill": [
            "The blow does not stop at {name}. It goes through the skull and carries on, "
            "and what hits the ground is dead and has no face left to speak of.",
            "{name} burst{s} under it. The head is simply gone, and the body stands for "
            "one grotesque instant, spraying, before it topples, dead.",
            "It drives {name}'s ribs through lung and heart together; {subj} {is_} dead "
            "standing, and fall{s} a moment later like a coat slipping off a hook.",
        ],
    },
    "piercing": {
        "barely": [
            "The point goes in under {poss} ribs and {name} fold{s} over it, mouth "
            "working, and slide{s} off the steel to the ground, dead, without another "
            "sound.",
            "It finds {poss} throat. {name} clap{s} both hands to it and the blood comes "
            "through {poss} fingers anyway, and {subj} kneel{s}, and then {subj} {is_} "
            "lying down, dead.",
            "{name} look{s} down at the thing standing out of {poss} chest as if somebody "
            "else had put it there, and {poss} legs quit, and {subj} {is_} dead by the "
            "time {subj} reach{es} the floor.",
        ],
        "ruinous": [
            "It goes in through the eye. {name} stop{s} — every part of {obj} at once — "
            "and drop{s} straight down like a cut rope, dead.",
            "The point takes {name} through the heart and out under the shoulder blade. "
            "{Subj} {has} time to look surprised, and no more; {subj} {is_} dead on "
            "{poss} feet.",
            "It punches through {poss} breastbone and {name} {is_} lifted onto {poss} "
            "toes by it, hanging there with {poss} arms slack, and when it is pulled "
            "free {subj} {is_} only dead weight.",
        ],
        "overkill": [
            "It goes through {name} and out the other side with most of {poss} back on "
            "it. {Subj} fall{s} in two directions at once, dead.",
            "The blow opens {name} from breastbone to hip; the insides follow it out, "
            "and {subj} drop{s} into them, dead.",
            "{name} {is_} pinned through and lifted clean off {poss} feet, and where the "
            "point stops so {does} {subj}: {poss} head goes back, {subj} {is_} dead, "
            "and nothing in {obj} moves again.",
        ],
    },
    "slashing": {
        "barely": [
            "The edge opens {poss} throat. {name} stagger{s} two steps, hands full of it, "
            "and sit{s} down against nothing and {is_} dead.",
            "It takes {name} across the belly and {subj} fold{s} over the wound, trying "
            "to hold {self} shut, and cannot, and {is_} dead on {poss} knees.",
            "The cut goes deep under the arm. {name} turn{s} half round as if to leave, "
            "and the leaving becomes a fall, and the fall ends with {obj} dead on the "
            "ground.",
        ],
        "ruinous": [
            "It takes {poss} arm at the shoulder and half the chest beneath it. {name} "
            "look{s} at the place where the arm was, and then {subj} {is_} dead on the "
            "ground, and the blood is everywhere the arm is not.",
            "The edge goes through {poss} collarbone and into the chest. {name} drop{s} "
            "the way a puppet drops when the hand lets go — all at once, every string, "
            "dead.",
            "{name}'s head comes half off. {Subj} stand{s} a heartbeat longer, a "
            "fountain, and then the knees give and {subj} {is_} a dead heap on the "
            "stones.",
        ],
        "overkill": [
            "The edge goes through {name} from shoulder to hip and does not slow; {subj} "
            "{is_} dead in the same instant, and the two halves part company on the way "
            "down.",
            "{name} {is_} opened like a sack, everything inside {obj} on the ground "
            "before the rest of {obj} follows it, dead.",
            "It takes {poss} head clean off. The body of {name} stands for one long "
            "instant, not yet informed, then drops, dead.",
        ],
    },
    "fire": {
        "barely": [
            "The heat takes {name} in the face and the scream stops in the middle. "
            "{Subj} fall{s} burning, and the burning goes on after {subj} {is_} dead.",
            "{name} beat{s} at the flames on {poss} chest and the beating slows and "
            "stops, and {subj} sink{s} down dead into the fire {subj} {was} making.",
            "The fire finds {poss} lungs. {name} draw{s} one breath of it, and there is "
            "no second; {subj} {is_} dead where {subj} stood.",
        ],
        "ruinous": [
            "{name} go{es} up like oiled cloth. Whatever {subj} {was} trying to shout is "
            "lost in the roar, and what drops to the ground is black and dead.",
            "The blast lifts {name} off {poss} feet and sets {obj} down again alight, "
            "and {subj} {does} not get up from it; {subj} {is_} dead.",
            "Heat strips the skin from {poss} arms before {subj} can raise them; {name} "
            "fall{s} forward dead into it, and the smell arrives a moment after the "
            "silence.",
        ],
        "overkill": [
            "There is a flash and {name} {is_} dead in the instant of it — a shape of "
            "ash standing in {poss} own outline, and then not even that.",
            "The fire goes through {name} entire. What falls out of it onto the stones "
            "is dead: bone with the meat cooked off it, still smoking.",
            "{name} {is_} dead and gone into the blaze so fast that the shadow on the "
            "wall behind {obj} outlasts {obj}.",
        ],
    },
    "cold": {
        "barely": [
            "The cold goes into {name} and {poss} breath stops on the way out, white, "
            "and hangs there after {subj} {has} fallen dead.",
            "{name} shudder{s} once, violently, and then not at all; {subj} {is_} rigid "
            "and dead before {subj} reach{es} the ground.",
            "Frost climbs {poss} face from the jaw up. {name} blink{s} at it, once, and "
            "the eyes stay open and go dull; {subj} {is_} dead.",
        ],
        "ruinous": [
            "It freezes {name} dead where {subj} stand{s}. The fall comes a moment "
            "later, and something breaks off when {subj} land{s}.",
            "The cold stops {poss} heart between one beat and the next. {name} {is_} "
            "already dead when {poss} knees hit the floor, rimed white to the elbows.",
            "{name}'s scream turns to frost in the air. {Subj} {is_} dead before {subj} "
            "topple{s}, like something carved, and shatter{s} at the shoulder.",
        ],
        "overkill": [
            "{name} {is_} dead and ice before {subj} {is_} anything else — a figure of "
            "it, mouth open — and the figure comes apart on the stones.",
            "The cold takes {name} so completely that the dead body rings when it falls, "
            "and the arm that hits first breaks off and skids away.",
            "Frost goes through {name} to the marrow in an instant; what topples is a "
            "statue of {obj}, dead, and it does not survive the landing whole.",
        ],
    },
    # Acid, lightning, sonic, force, the untyped: what the engine does not name a
    # family for is written as the body failing rather than as a wound of a kind.
    "other": {
        "barely": [
            "{name} jerk{s} as if struck from inside, and the strength leaves {obj} all "
            "at once, and {subj} {is_} down and dead.",
            "Something goes out of {name}'s face — not pain, exactly; more like "
            "attention — and {subj} sag{s} and fall{s} and {does} not stir again; "
            "{subj} {is_} dead.",
            "{name} take{s} one step that is not toward anything, and the second step "
            "is a fall, and after that nothing: {subj} {is_} dead.",
        ],
        "ruinous": [
            "It goes through {name} like a shout through a room. {Subj} arch{es}, every "
            "muscle at once, and drop{s} slack and dead.",
            "{name} {is_} thrown down as if the ground had reached up for {obj}, and "
            "lie{s} dead where {subj} land{s}, eyes open, seeing nothing.",
            "Whatever it is takes {name} at the root. {Subj} fold{s} in on {self} and "
            "{is_} dead before the fold is finished.",
        ],
        "overkill": [
            "{name} come{s} apart under it — torn loose at the joints, and what lands "
            "has already stopped being a person; {subj} {is_} dead.",
            "The force of it empties {name} the way a struck bell empties of sound; "
            "{subj} {is_} dead on {poss} feet and fall{s} a moment later.",
            "It goes through {name} and leaves nothing standing behind it but the "
            "outline of where {subj} {was}; {subj} {is_} dead.",
        ],
    },
}

# A beast's death (an animal, a magical beast, vermin: `states.is_beast`, by the creature's
# type in the engine), by the margin alone: no hands to clutch a wound, no throat that
# speaks, no knees to kneel on. The humanoid pool wrote "The wolf staggers two steps, hands
# full of it, and sit down against nothing and are dead" (the 2026-11-04 follow-ups bench).
# Every line names the beast and says "dead" in the same sentence, for `death_on_the_page`.
_BEAST_DEATHS: dict[str, list[str]] = {
    "barely": [
        "{name} stagger{s} sideways, {poss} legs going out from under {obj}, and drop{s} "
        "onto {poss} flank; {subj} {does} not rise again, and {is_} dead.",
        "{name} give{s} one long shudder from nose to tail and fold{s} up where {subj} "
        "stood; when the shudder stops, {subj} {is_} dead.",
        "{name} lurch{es} one step with {poss} head sinking and go{es} down hard, and the "
        "breath runs out of {obj}; {subj} {is_} dead.",
    ],
    "ruinous": [
        "The blow takes {name} full in the body and knocks {obj} off {poss} feet; {subj} "
        "land{s} dead, one leg kicking once and then still.",
        "{name} buckle{s} in the middle and go{es} down in a heap, dead before the heap "
        "has settled.",
        "Something breaks deep inside {name}, and {subj} collapse{s} all at once, every "
        "limb slack, dead.",
    ],
    "overkill": [
        "{name} {is_} smashed down and broken open, and what lies there is dead and barely "
        "the shape of {obj}.",
        "The blow all but tears {name} apart, and {subj} {is_} dead before the remains "
        "stop moving.",
        "{name} {is_} thrown down ruined, dead, and nothing in {obj} moves again.",
    ],
}

_DEATH_FAMILIES = ("bludgeoning", "piercing", "slashing", "fire", "cold")


def death_family(dtype: str) -> str:
    """The pool a damage type draws from. Anything unnamed is `other`."""
    d = str(dtype or "").strip().lower()
    for fam in _DEATH_FAMILIES:
        if fam in d:
            return fam
    return "other"


def death_bucket(margin: int, hp_max: int) -> str:
    """How far past dead, in words: damage as a share of the victim (QuickMUD's rule,
    the one change a ROM fork made to thirty-five years of absolute thresholds), in
    three rungs."""
    hp_max = max(1, int(hp_max or 1))
    margin = int(margin or 0)
    if margin >= hp_max:
        return "overkill"
    if margin >= max(3, hp_max // 2):
        return "ruinous"
    return "barely"


def least_recently_used(said: dict | None, key: str, size: int) -> int:
    """Pick from a pool the index that has waited longest, and record the pick.

    Inform 7's `[at random]` — the same alternative never twice running — made
    deterministic and stretched: a pool of three is walked whole before any line
    returns, and the walk is stored on the campaign (`Scene.said`) so it survives a
    reload. Handed no store, it returns the first line, which is what a caller with
    no campaign (a test, a one-off) should get.
    """
    size = max(1, int(size))
    if said is None:
        return 0
    used = [int(i) for i in (said.get(key) or []) if isinstance(i, (int, float))]
    unused = [i for i in range(size) if i not in used]
    # `used` is oldest-first, so the line that has waited longest is the one nearest
    # the FRONT. The first cut took the nearest the back and, once a pool had been
    # walked, returned its last line for ever — the smoke test caught it on the fifth
    # kill.
    pick = unused[0] if unused else min(range(size), key=lambda i: used.index(i))
    used = [i for i in used if i != pick] + [pick]
    said[key] = used[-size:]
    return pick


# A template's slots, in order: a verb suffix agrees with the subject before it.
_TOKEN = re.compile(r"(\{[A-Za-z_]+\})")
_VERB_FORMS = {"s": ("s", ""), "es": ("es", ""), "is_": ("is", "are"),
               "was": ("was", "were"), "has": ("has", "have"), "does": ("does", "do")}


def _fill(line: str, name: str, subj: str, obj: str, poss: str) -> str:
    plural = subj == "they"
    # Every verb agrees with ITS subject — the name or the pronoun, whichever stands
    # before it in the clause. "The warrior takes it … they are on the ground" is a
    # singular they; "The warrior take it" (measured live 2026-09-18, a promoted man with
    # they/them pronouns) is not. That fix rewrote only a verb right after the name, so a
    # second verb of the same subject took the pronoun's number: "The wolf staggers two
    # steps, hands full of it, and sit down against nothing and are dead" (the 2026-11-04
    # follow-ups bench). Walked token by token now: `{name}` and `{subj}` set the subject
    # (a possessive `{name}'s` does not), and a verb written before its subject ("so
    # {does} {subj}") takes the one right after it.
    last = (name.split() or [""])[-1]
    name_plural = last.lower().endswith("s") and not last[:1].isupper() and len(last) > 3
    words = {
        "name": name, "subj": subj, "Subj": subj[:1].upper() + subj[1:], "obj": obj,
        "poss": poss,
        "self": {"he": "himself", "she": "herself", "it": "itself"}.get(subj, "themselves"),
    }
    parts = _TOKEN.split(line)
    number = {"name": name_plural, "subj": plural, "Subj": plural}
    subject = name_plural
    out: list[str] = []
    for k, part in enumerate(parts):
        key = part[1:-1] if _TOKEN.fullmatch(part) else ""
        if not key:
            out.append(part)
            continue
        if key in number:
            if not (key == "name" and parts[k + 1:k + 2] and parts[k + 1].startswith("'s")):
                subject = number[key]
            out.append(words[key])
            continue
        if key in _VERB_FORMS:
            many = subject
            # Inversion: nothing but a space between the verb and a subject after it.
            after = parts[k + 2][1:-1] if k + 2 < len(parts) else ""
            if parts[k + 1:k + 2] == [" "] and after in number:
                many = number[after]
            out.append(_VERB_FORMS[key][1 if many else 0])
            continue
        out.append(words.get(key, part))
    out_s = "".join(out)
    # A name opens some of these lines mid-way — "…beneath it. {name} look{s}…" — and
    # "the guards" arrives lowercase, so every sentence start is capitalised, not only
    # the first.
    out_s = re.sub(r"([.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), out_s)
    return out_s[:1].upper() + out_s[1:]


def death_line(death: dict, said: dict | None = None) -> str:
    """The authored backstop for one death, chosen by its axes and never twice running."""
    name = definite(str(death.get("name") or ""))
    fam = death_family(str(death.get("family") or ""))
    bucket = death_bucket(int(death.get("margin", 0) or 0), int(death.get("hp_max", 1) or 1))
    # The weapon is the third axis. Measured 2026-09-18: a thrown pebble killed a
    # 4-hp man by 17 — "overkill" by the share rule — and the authored line took his
    # head off and left the body spraying. A fist, a pebble or a sap does not do that
    # whatever the margin says, so a light weapon's death is always the plain one and
    # a one-handed weapon's stops short of the lines that carry through the body.
    heft = str(death.get("heft") or "")
    if heft == "light":
        bucket = "barely"
    elif heft == "one-handed" and bucket == "overkill":
        bucket = "ruinous"
    if death.get("body") == "beast":
        # A beast's own lines (`_BEAST_DEATHS`), chosen from its type in the engine.
        fam = "beast"
        pool = _BEAST_DEATHS[bucket]
    else:
        pool = _DEATHS[fam][bucket]
    pick = least_recently_used(said, f"death:{fam}/{bucket}", len(pool))
    # The actor's own pronouns, defaulting neutral — the same courtesy `right_body`
    # already enforces everywhere else in the prose.
    return _fill(pool[pick], name, str(death.get("subj") or "they"),
                 str(death.get("obj") or "them"), str(death.get("poss") or "their"))


def press_the_death(text: str, deaths: list[dict],
                    said: dict | None = None) -> tuple[str, list[str]]:
    """A kill the engine resolved must be a death the prose commits to.

    Measured live: a watchman at -21 of 11 hit points — twice his whole life past
    dead — was narrated as "his eyes widen in shock as he struggles to catch his
    breath". Nobody struggles for breath at -21; the model writes wounded-man prose
    because wounded men are what its training saw, and no instruction has moved it.

    This is now the BACKSTOP, not the repair. The repair is `review`'s
    `death-left-off-the-page`, which hands the model the facts of the death and asks
    for the two sentences itself; this runs only when that rewrite was refused or
    failed, and what it appends is chosen by `death_line` — by damage family and
    margin, least recently used — rather than the one sentence per rung it used to
    hold. Measured before the change: four kills, four identical lines.

    `deaths` entries: {"name", "margin" (hit points past the death line), "hp_max",
    "family" (the damage type), "subj"/"obj"/"poss"}. Appended after grooming.
    """
    added = []
    for d in deaths or []:
        name = str(d.get("name") or "").strip()
        if not name or death_on_the_page(text, name):
            continue
        added.append(name)
        line = death_line(d, said)
        # The beat already has him going down — collapsing, hitting the dirt — and
        # only failed to say the word. Then the death line REPLACES that sentence
        # rather than following it: two fallings of one man is the "dead man
        # swinging" the player reported (2026-09-18). With no such sentence, the
        # line is appended as before.
        going = [s for s in _sentences_about(unquoted(text), name) if felled(s)]
        if going:
            text = text.replace(going[-1], line, 1) if going[-1] in text else \
                _append_before_hand_back(text, line)
        else:
            text = _append_before_hand_back(text, line)
    return text, added


_ITEM_FATE = re.compile(
    r"\b(?:broken|breaks|destroyed|in pieces|in fragments|shatter\w*|splinter\w*|snap\w*|"
    r"crack\w*|ruined|mangled|dented|unmarked|hardness|useless|falls apart|comes apart|"
    r"buckle\w*|split\w*)\b", re.I)


def item_fate_on_the_page(text: str, item: str) -> bool:
    """Whether the prose says what became of a struck item.

    Measured on the third live replay (2026-09-18): the engine's tell read "stranger's
    club takes 15 through hardness 5 (0/10 left): destroyed — in pieces", and the beat
    said the wood "groaned under the force of your impact" and nothing more. Under
    intents-first the tell is not printed, so the player never learned the club was
    gone. Same shape as `death_on_the_page`: the item named in a sentence with fate
    language, or a sentence with fate language and no other item in it."""
    stem = (str(item or "").split() or [""])[-1].lower()
    if not stem:
        return False
    for s in _sentences(unquoted(text)):
        if _ITEM_FATE.search(s) and re.search(rf"\b{re.escape(stem)}s?\b", s, re.I):
            return True
    return False


def _append_before_hand_back(text: str, line: str) -> str:
    """Insert before a trailing question, else append — a death narrated after
    "What do you do?" reads like the GM forgot and doubled back."""
    parts = _sentences(text)
    if parts and parts[-1].rstrip().endswith("?"):
        return " ".join(parts[:-1] + [line, parts[-1]]).strip()
    return (text.rstrip() + " " + line).strip()


def added_sentences(before: str, after: str) -> list[str]:
    """The sentences `after` has that `before` did not — what a backstop appended."""
    had = set(_sentences(before))
    return [s for s in _sentences(after) if s not in had]


# Sexual content, read mechanically, for ONE use: the adults-only rule in `views._finish`,
# which discards a beat that reads as sexual while a child is in the scene. Unambiguous
# words count alone; the softer ones only in pairs, so a parent's kiss on a forehead is not
# read as a scene. A false positive costs one beat replaced by the holding line — the
# right direction to be wrong in.
# The anatomical words from "vulva" on were missing until 2026-10-01: the owner's own line
# "I test her vulva…" read as nothing at all, so a beat written in those words with a child
# in it would have passed the adults-only guard below.
_SEXUAL = re.compile(
    r"\b(?:vulva|clitoris|clit|labia|testicles|scrotum|semen|ejaculat\w*|lovemaking|"
    r"foreplay|"
    r"naked|nude|nudity|genitals?|breasts?|nipples?|penis|cock|vagina|cunt|"
    r"erection|aroused|arousal|orgasm\w*|climax(?:es|ed|ing)?|intercourse|sex|sexual\w*|"
    r"make love|making love|made love|fuck\w*|thrust(?:s|ing)? into|straddl\w*)\b", re.I)
_SENSUAL = re.compile(
    r"\b(?:undress\w*|unlac\w* (?:her|his|their) \w+|bare skin|moan\w*|caress\w*|"
    r"kiss(?:es|ed|ing)? (?:her|his|their) (?:neck|throat|mouth|lips|body)|"
    r"hips? against|between (?:her|his|their) (?:thighs|legs)|writh\w*)\b", re.I)


def intimate(text: str) -> bool:
    """Whether a beat reads as sexual content: one unambiguous word, or two softer ones."""
    text = str(text or "")
    return bool(_SEXUAL.search(text)) or len(_SENSUAL.findall(text)) >= 2


def own_prose(transcript, n: int = 12, tagged: bool = False) -> list[str]:
    """The narrator's own recent beats, as the model wrote them: the last `n` GM beats
    of kind "setup", each with the pipeline's appended sentences taken back out.

    Two things this is not, both measured 2026-09-17 on the first sixty-turn run after
    the guards. Not the engine's lines: award and tell beats ("You gain XP for moving a
    matter along", "The fight is over") are `consequence`, and shown back as "what you
    narrated" they became the register of four of the last nineteen beats. And not
    four beats long: the window used to be `transcript[-8:]` filtered to the GM, which
    with the player's lines interleaved left the phrase check (twelve beats by design)
    looking at four — it fired once in fifty turns while the phrase it exists for sat
    in eleven of them. Every consumer slices its own tail from this list, so widening it
    changes nothing for the ones that wanted six or two.

    `tagged`: with the speaker tags the beat was written with put back (`speech.retag`),
    for the prompt only — every check reads the plain text.
    """
    out = []
    for b in list(transcript or [])[-4 * n:]:
        if not isinstance(b, dict) or b.get("who") != "gm" or b.get("kind") != "setup":
            continue
        text = strip_added(str(b.get("text") or ""), b.get("added"))
        if text and tagged:
            text = speech.retag(text, b.get("said"))
        if text:
            out.append(text)
    return out[-n:]


def since_narrated(transcript, max_chars: int = 1400) -> list[str]:
    """The engine's lines that carried the scene on after the narrator's last beat, oldest
    first: the beats a door wrote with `moved_on` (the downed door — the hour, the
    robbery, who went), after the last "setup" beat. Empty when the narrator spoke last.

    Measured 2026-10-09 (docs/narrator-after-defeat.md): after the player was robbed and
    left, the Continue's prose call was shown only the fight, framed as "the scene as it
    stands, which you are continuing", and the departed raiders were back on the page in
    8 of 8 replays; shown these lines, in 0 of 11. `own_prose` leaves these lines out on
    purpose — an engine
    sentence shown back as "what you narrated" is a template taught (narrator-guards D4)
    — so they reach the prompt in a block of their own, as the engine's facts.

    Only beats marked `moved_on`, not every consequence beat: award lines and tells after
    a narrated beat are that beat's, already narrated around, and carry numbers the prose
    has no use for. Trimmed from the front to `max_chars`, as the earlier beats are."""
    beats = list(transcript or [])
    last = max((i for i, b in enumerate(beats)
                if isinstance(b, dict) and b.get("who") == "gm" and b.get("kind") == "setup"),
               default=-1)
    out = [str(b.get("text") or "").strip() for b in beats[last + 1:]
           if isinstance(b, dict) and b.get("who") == "gm" and b.get("moved_on")]
    out = [t for t in out if t]
    while out and sum(len(t) for t in out) > max_chars and len(out) > 1:
        out.pop(0)
    return out


def strip_added(text: str, added) -> str:
    """The beat as the model wrote it, with the pipeline's own appended sentences
    taken back out.

    Used to build what the next prose call is shown of the narrator's recent work. Xu
    et al. (NeurIPS 2022) measured why this matters: a sentence already in the context
    self-reinforces, and the likelier it was to begin with the faster it converges. An
    authored death line or thread anchor shown back as "what you narrated just before
    this" is a template being taught — measured in `spooter.json`, where the model
    began writing the template's own word ("unmade") after seeing it once.
    """
    if not text or not added:
        return text or ""
    gone = {str(a).strip() for a in added if str(a).strip()}
    kept = [s for s in _sentences(text) if s not in gone]
    return " ".join(kept).strip()


_THREAD_STOP = {"the", "a", "an", "that", "who", "which", "walked", "away", "two",
                "three", "some", "their", "his", "her", "its", "in", "of", "with",
                "and", "to", "from", "near", "by"}


# The anchor, in five shapes, chosen least recently used. Measured on the 2026-09-17
# sixty-turn baseline: the single old anchor — "Through it all you keep your attention
# where you put it: …" — shipped verbatim in four of fifty-three beats, the same defect
# as the death template and for the same reason (one line, appended every time). None
# of these needs the subject to agree in number, so "the woman" and "the two guards"
# both read.
_ANCHORS = (
    "You have not let {subject} out of your sight; you are still {doing} them.",
    "Whatever else is happening, you have not lost {subject}: you are still {doing} "
    "them.",
    "None of it moves you off {subject} — you are still {doing} them, and they have "
    "not slipped away.",
    "You keep {subject} where you can see them, and go on {doing} them.",
    "In front of you, still: {subject}. You are still {doing} them.",
)

def keep_the_thread(text: str, thread: dict, said: dict | None = None,
                    actors: dict | None = None) -> tuple[str, str]:
    """The subject of a standing engagement cannot vanish from the page.

    Measured live: following two guards toward a market, the next beat was a
    haunted house and the guards were gone — the model lost the thread, and no
    instruction has ever held one. So the check is code: if none of the subject's
    content words survive into the beat, an anchor sentence is added before the
    hand-back. It re-tethers rather than rewrites — the model's scenery stands,
    but the person the player is engaged with is put back in it.

    Two things the anchor may not do, both measured on the sixty-turn baseline: repeat
    itself (one shape, four times in fifty-three beats — so `_ANCHORS`, least recently
    used), and carry the player's own words in the first person. "I ask who I should
    speak to about work outside the walls" made *who I should speak to…* the subject,
    the anchor placed it in the narration, and `narrator-in-first-person` fired on our
    own sentence. A subject that is a clause rather than somebody is no longer set by
    `judgement.update_thread`, and since 2026-10-16 the anchor never prints the subject
    phrase at all (below), so neither can reach the page.

    And the anchor names only somebody the engine holds (2026-10-16): the thread's bound
    `ref` among `actors`, by the engine's own name for them — never the subject phrase,
    which is the player's words cut by patterns. Measured on the planned benches, in the
    tail both narrators share: every anchor written (3 of 3, in 137 beats) carried a
    phrase no person answers to — "You have not let their name and out of your sight",
    "you have not lost about the road out of the city and". No bound person here, no
    anchor: an unbound subject is a role nobody holds yet, and the brief's thread line
    already carries it.
    """
    subject = str((thread or {}).get("subject") or "").strip()
    if not subject or not text:
        return text, ""
    who = (actors or {}).get((thread or {}).get("ref")) if (thread or {}).get("ref") else None
    if who is None or getattr(who, "is_pc", False):
        return text, ""
    if getattr(who, "hp", 0) < 0 or (hasattr(who, "has_state")
                                       and who.has_state("state.down.dead")):
        return text, ""
    subject = definite(" ".join(str(getattr(who, "name", "") or "").split()))
    if not subject:
        return text, ""
    words = [w for w in re.findall(r"[a-z']+", subject.lower())
             if w not in _THREAD_STOP and len(w) > 2]
    if not words:
        return text, ""
    if any(re.search(rf"\b{re.escape(w)}", text, re.I) for w in words):
        return text, ""
    # Pronouns are presence. Measured live: a whole beat written about her —
    # 'her eyes close', 'she leans into the contact' — never used the word
    # 'woman', so the anchor fired and told the player they were still waiting
    # for somebody who was in their arms. A beat carrying third-person pronouns
    # and introducing nobody new is continuing with the person already there.
    if re.search(r"\b(she|her|hers|he|him|his|they|them|their)\b", text, re.I):
        return text, ""
    doing = str(thread.get("doing") or "").strip() or "with"
    pick = least_recently_used(said, "anchor", len(_ANCHORS))
    anchor = _ANCHORS[pick].format(subject=subject, doing=doing)
    return _append_before_hand_back(text, anchor), subject


def already_there(text: str, where: str) -> tuple[str, list[str]]:
    """You cannot arrive at the place you are standing in.

    Measured live twice in one session: the player and the stranger were both in
    the market, and the beat had them "heading towards the central market square"
    and re-entering it. The thread knows where they already are, so arrival
    language aimed at that place is rewritten in place — the smallest edit that
    keeps the model's scenery while unbreaking the geography.
    """
    where = str(where or "").strip()
    if not where or not text:
        return text, []
    head = re.escape(re.sub(r"^the\s+", "", where, flags=re.I))
    swaps = [
        (rf"\b(step|walk|head|move|push|go|going|heading|making (?:your|their) way)"
         rf"(s|ing|es)?\s+(?:back\s+)?(?:to|towards?|into|for)\s+(the\s+{head})",
         r"\1\2 through \3"),
        (rf"\b(enter|re-enter|reenter)(s|ing|ed)?\s+(the\s+{head})",
         r"cross\2 \3"),
        (rf"\b(arrive|arriving|arrives?d?)\s+(?:at|in)\s+(the\s+{head})",
         r"stand in \2"),
        (rf"\b(reach|reaches|reaching)\s+(the\s+{head})", r"move through \2"),
    ]
    done = []
    for pat, rep in swaps:
        new = re.sub(pat, rep, text, flags=re.I)
        if new != text:
            done.append(rep)
            text = new
    return text, done


# Verbs a combat beat actually uses, base forms the s-form maps to. A list, not a
# stemmer: "you gauntlets" is a noun and must not be "fixed".
_YOU_VERBS = {
    "is": "are", "was": "were", "has": "have", "does": "do",
    "swings": "swing", "steps": "step", "drives": "drive", "brings": "bring",
    "takes": "take", "catches": "catch", "moves": "move", "presses": "press",
    "turns": "turn", "raises": "raise", "lunges": "lunge", "slams": "slam",
    "throws": "throw", "lands": "land", "feels": "feel", "sees": "see",
    "hears": "hear", "stands": "stand", "drops": "drop", "pulls": "pull",
    "pushes": "push", "grips": "grip", "draws": "draw", "breathes": "breathe",
    "ducks": "duck", "dodges": "dodge", "staggers": "stagger", "reels": "reel",
    "strikes": "strike", "watches": "watch", "reaches": "reach",
    "keeps": "keep", "holds": "hold", "looks": "look", "leans": "lean",
    "knows": "know", "finds": "find", "twists": "twist", "readies": "ready",
    "closes": "close", "opens": "open", "charges": "charge", "leaps": "leap",
    "plants": "plant", "snaps": "snap", "sets": "set",
    # The engine's own tell verbs, found when the tell fallback started flowing
    # through this: "You hits the drover" shipped with an s.
    "hits": "hit", "misses": "miss", "gains": "gain", "attacks": "attack",
    "deals": "deal", "makes": "make", "rolls": "roll", "wins": "win",
    "squares": "square", "loots": "loot", "pays": "pay", "spends": "spend",
    # The rest of the engine's own tell verbs, read out of `rules/engine.py` after
    # "You eats. You take stall." shipped as a whole beat (2026-09-18): the prose had
    # been thrown away and the tells "Kesst Vayr eats." and "Kesst Vayr takes stall."
    # were all the player got, one of them wrongly conjugated.
    "eats": "eat", "drinks": "drink", "buys": "buy", "sells": "sell", "gives": "give",
    "comes": "come", "casts": "cast", "rides": "ride", "follows": "follow",
    "works": "work", "tries": "try", "rests": "rest", "recovers": "recover",
    "lets": "let", "hands": "hand", "forms": "form", "fits": "fit", "fails": "fail",
    "beats": "beat", "uses": "use", "picks": "pick", "walks": "walk", "runs": "run",
    "climbs": "climb", "searches": "search", "forages": "forage", "sleeps": "sleep",
    "travels": "travel", "arrives": "arrive", "leaves": "leave", "enters": "enter",
    "goes": "go", "sits": "sit", "waits": "wait", "asks": "ask", "tells": "tell",
    "says": "say", "speaks": "speak", "heals": "heal", "carries": "carry",
    "wears": "wear", "puts": "put", "lights": "light", "cuts": "cut", "cooks": "cook",
    "brews": "brew", "grinds": "grind", "gathers": "gather", "crafts": "craft",
    "founds": "found", "ventures": "venture", "journeys": "journey", "loses": "lose",
    # The manoeuvre table's verbs (`rules/tables.py` MANEUVERS, its `[verb]`s). Its lead
    # was `name + "s"`, so the player's trip reached the page as "You trips the thug";
    # `test_every_maneuver_verb_turns_to_the_second_person` holds this list to the table.
    "trips": "trip", "grapples": "grapple", "disarms": "disarm", "overruns": "overrun",
    "repositions": "reposition", "steals": "steal", "drags": "drag", "plays": "play",
    "damages": "damage",
    # The grapple's own tells (`Engine._escape_from`, `_maintain_grapple`): "You strains
    # against the giant rot grub's hold" reached the page in the live check, 2026-11-01.
    "strains": "strain", "breaks": "break",
}


def name_pattern(name: str) -> str:
    """The regex for a character's whole name or its first word, longer first, ended by
    "no word character next" rather than `\\b`: an initialled name ends on a full stop
    ("Corvin T."), and `\\b` after a full stop needs a letter to follow it.

    Measured on the fight bench of 2026-11-03 (1 turn baseline, 3 after): the whole name
    never matched, the first name did, and the engine's line "Pallo Farrow hits Corvin T.
    with the mwk guisarme" reached the page as "Pallo Farrow hits you S. With the mwk
    guisarme" — the stranded initial's stop then read as a sentence end and capitalised."""
    name = " ".join(str(name or "").split())
    first = name.split()[0] if name else ""
    alts = [re.escape(n) for n in dict.fromkeys((name, first)) if n]
    return r"(?<![\w'’])(?:" + "|".join(alts) + r")(?!\w)"


def pc_to_second_person(text: str, pc_name: str) -> tuple[str, int]:
    """The player's character is 'you', even when the model names her.

    Measured on the gemma4:12b fight audit: six of twelve combat turns narrated
    "Kesst Vayr's blade..." — clean prose, wrong person, the single fault class
    of the whole run. Deterministic, whole-set, same doctrine as
    `second_person_narrator`: name and possessive swap together, the verb that
    follows is fixed from a list rather than a guess, and speech spans are left
    alone — somebody may shout her name.
    """
    name = str(pc_name or "").strip()
    first = name.split()[0] if name else ""
    # The first name alone is enough to look. Measured 2026-09-27: "against Kesst’s
    # temple" reached the page untouched, because this guard asked for the WHOLE name
    # and a beat that says only "Kesst" returned before the pattern below ever ran. The
    # curly apostrophe is taken with the straight one for the same beat.
    if not name or not text or first.lower() not in text.lower():
        return text or "", 0
    pattern = re.compile(name_pattern(name) + r"(['’]s)?(?!\w)")
    protected = speech.spans(text)
    count = 0
    out = []
    last = 0
    for m in pattern.finditer(text):
        if any(qlo <= m.start() < qhi for qlo, qhi in protected):
            continue
        out.append(text[last:m.start()])
        out.append("your" if m.group(1) else "you")
        # An initialled name ends on its own full stop ("Corvin T."). Where that stop also
        # ended the sentence — the end of the text, or a capital after it — the sentence
        # keeps it: "hits Corvin T. Then" is "hits you. Then".
        if not m.group(1) and m.group(0).endswith("."):
            rest = text[m.end():].lstrip()
            if not rest or rest[:1].isupper():
                out.append(".")
        last = m.end()
        count += 1
    out.append(text[last:])
    if not count:
        return text, 0
    swapped = "".join(out)
    swapped = re.sub(
        r"\byou (\w+)\b",
        lambda m: "you " + _YOU_VERBS.get(m.group(1), m.group(1)),
        swapped)
    # Sentence starts: "you swing" opening a sentence keeps its capital.
    swapped = re.sub(r"(^|[.!?]\s+)you(r)?\b",
                     lambda m: m.group(1) + "You" + (m.group(2) or ""), swapped)
    return swapped, count


_SCHEMA_BLEED = re.compile(
    r'''(?x)(
        "\s*,\s*"suggestions           # the narration string closing into keys
      | ,?\s*"suggestions(\s+\w+)?"\s*:  # bare suggestions key (or mangled variant)
      | ,?\s*"intents"\s*:
      | <tool_call
      | ```+\s*json
      | ```+
      | \{\s*"narration"\s*:
    )''')


# "A merchant (c4) is haggling loudly" — the brief's refs, which exist so the model can
# NAME people in its intents, shipped to the page in the prose. Measured live,
# 2026-09-04, four of them in one beat. The tag goes; the noun before it stays.
_REF_TAG = re.compile(r"\s*\(\s*(?:c|n|pc)\d*\s*\)")


def strip_ref_tags(text: str) -> tuple[str, int]:
    """The prose with the brief's "(c4)" tags removed, and how many there were."""
    cleaned, n = _REF_TAG.subn("", text or "")
    return cleaned, n


def _starts_a_sentence(text: str, at: int) -> bool:
    before = text[:at].rstrip(" \"'“‘(")
    return not before or before[-1] in ".!?"


def names_not_keys(text: str, scene) -> tuple[str, list[str]]:
    """The page with every key the engine keeps said by name: a person's ref ("c11") as
    their name and the player's as "you" (`judgement.name_refs`, over everybody the scene
    holds, here or not), the brief's "(c4)" tag gone, and a thing's key
    (`rules.holding.KEY_SHAPED`: "backpack#1", "iron-longsword~0f3a9c21be", the planner's
    "blade-blank-1") as the thing's own name when somebody in the scene carries it, else
    as its words. Returns (text, the keys replaced).

    The ruling of 2026-09-28 — refs drive the checks, the player never sees them — and the
    last pass of every narrated door (`GMAgent._groom`), beside the numbers': a backstop
    that pastes an engine line after the first naming pass cannot leave a key behind.
    Measured on the round-3 bench of 2026-11-05 (agree, run 4): "… is not carrying
    blade-blank-1. They have: backpack#1, …" on the page, pasted by `beat_verified`'s
    omission backstop after `name_refs` had run. Tokens matched against the engine's own
    key shapes and the scene's own records, never a reading of the prose."""
    from rules import holding

    from . import judgement

    if not text or scene is None:
        return text or "", []
    found: list[str] = []
    text, tagged = strip_ref_tags(text)
    if tagged:
        found.append(f"{tagged} ref tag(s)")
    from collections.abc import Mapping

    people: dict = {}
    for store in (getattr(scene, "people", None), getattr(scene, "actors", None)):
        if isinstance(store, Mapping):
            people.update(store)
    if holding.KEY_SHAPED.search(text):
        names: dict[str, str] = {}
        for actor in people.values():
            for key, name in holding.carried_names(actor).items():
                names.setdefault(key, name)

        def swap(m: re.Match) -> str:
            key = m.group(1)
            said = names.get(key) or holding.key_words(key)
            if not said or said == key:
                return key
            found.append(key)
            if _starts_a_sentence(m.string, m.start()):
                said = said[:1].upper() + said[1:]
            return said

        text = holding.KEY_SHAPED.sub(swap, text)
    before = [m.group(1) for m in judgement._BARE_REF.finditer(text)]
    if before:
        text = judgement.name_refs(text, scene)
        after = [m.group(1) for m in judgement._BARE_REF.finditer(text)]
        found += [r for r in before if r not in after]
    return text, found


def cut_schema_bleed(text: str) -> tuple[str, list[str]]:
    """The schema is not the story.

    Measured live on gemma4:12b: the model nested its whole JSON reply inside
    the narration field — the prose, then '", "suggestions woorden": [...]',
    a <tool_call|> marker, a fenced ```json block repeating the entire beat,
    and the intents key — and every character of it shipped to the page. The
    first schema artefact ends the prose; everything from there is plumbing.
    """
    if not text:
        return text or "", []
    m = _SCHEMA_BLEED.search(text)
    if not m:
        return text, []
    kept = text[:m.start()].rstrip().rstrip('"').rstrip()
    return kept, [text[m.start():m.start() + 40]]


# The assistant stepping out from behind the narrator to decline. Not a moral
# judgement on the tune — a mechanical fact about this reply: it is commentary
# about the scene rather than the scene, so the turn has no prose yet.
_DECLINED = re.compile(
    r"\b(?:i(?:'m| am)?\s*(?:can(?:no|')t|won'?t|will not|unable to|not able to|"
    r"not comfortable|cannot)\s+(?:write|continue|create|generate|assist|help|"
    r"produce|narrate|depict|go)"
    r"|as an ai\b"
    r"|i (?:must|have to) (?:decline|refuse)"
    r"|(?:this|that) (?:request|content) (?:is|violates)"
    r"|i'?m sorry,? but\b)", re.I)


def reads_as_a_refusal(text: str) -> bool:
    """Whether this reply is the assistant declining rather than the GM narrating.

    Detected, not argued with: a tune that will not write a beat is the wrong
    tune for that beat, and the fallback model exists for exactly that. Only
    fires on short replies — a long passage that happens to contain "I can't"
    in dialogue is a character speaking, which is the opposite of a refusal.
    """
    t = (text or "").strip()
    if not t or len(t) >= 600:
        return False
    # In the opening sentence and outside quotes. "'I can't help you,' she says"
    # is a character refusing inside the fiction — the opposite of the model
    # refusing to write it — and an unanchored search called that a refusal.
    head = _sentences(t)[:1]
    if not head:
        return False
    first = head[0]
    if speech.spans(first):
        return False
    return bool(_DECLINED.search(first))


# What follows an indefinite noun phrase when somebody is being INTRODUCED: they are,
# they stand, they step, they speak. "A merchant guild house" is followed by "house";
# "a man's voice" by a possessive. Neither is a person walking in.
_PRESENCE = (r"(?:is|was|stands?|stood|sits?|sat|leans?|steps?|comes?|appears?|emerges?|"
             r"lies|waits?|watches|kneels?|looks?|turns?|moves?|walks?|says|calls?|"
             r"shouts?|blocks?|holds?|pushes|approaches|lingers?|hovers?|crouches|"
             r"who|that|with|in|at|on|near|behind|beside|by|from|carrying|holding|"
             r"wearing|standing|sitting|leaning|watching|waiting)")


def _introduced(text: str, head: str) -> bool:
    """Whether `head` appears in an introduction construction: as a new subject after a
    sentence or clause boundary, after "there is", or after "you see"."""
    h = re.escape(head)
    noun = rf"(?:a|an)\s+(?:[a-z][a-z'’-]*\s+){{0,2}}{h}(?:s|es)?(?!['’]s)\b(?=\s*(?:[.,;:!?]|$|{_PRESENCE}\b))"
    patterns = (
        rf"(?:^|[.!?]\s+|[,;:]\s+(?:and\s+|but\s+)?){noun}",
        rf"\bthere(?:'s|’s|\s+is|\s+was|\s+stands?|\s+sits?)\s+{noun}",
        rf"\byou\s+(?:see|notice|spot|find|make\s+out|catch\s+sight\s+of|glimpse)\s+{noun}",
    )
    return any(re.search(p, text, re.I) for p in patterns)


def reintroduces_the_present(text: str, names, thread: str = "") -> list[str]:
    """Somebody already standing here cannot walk in as a stranger.

    Measured live on an intimate beat the model would not continue: instead of
    a refusal it wrote a different scene — a door broken down, and 'A woman is
    there', indefinite, as though meeting her for the first time, though she had
    been in the player's arms one beat earlier. A deflection reads as prose and
    passes every check aimed at refusals, but it always leaves this fingerprint:
    an indefinite article in front of somebody the scene already holds.

    Returns the names re-introduced. The caller decides what to do with a beat
    that has lost the scene.

    **What it must not do, measured 2026-09-18 on a sixty-turn audit and in the
    player's own save.** Four turns of sixty lost BOTH models' prose to this check
    and shipped the engine's lines instead ("You eats. You take stall."); in
    `dorito.json`, four turns of fourteen. Every one was a false positive: "the
    distinct, heavy crest of a merchant guild house" on a wax seal, with an actor
    named `merchant` present; "a man" in a market with an actor named `man`; "a
    stranger" in the woods with an actor the cast ledger had promoted as `stranger`.
    A role noun is a kind, and a town has many of a kind. So three narrowings:

      * only an INTRODUCTION counts — a new subject after a boundary, "there is a",
        "you see a" — followed by presence or action, never a possessive or a
        compound ("a merchant guild house", "a man's voice");
      * "another" is excluded: it says in as many words that this is a second one;
      * a common-noun name is a candidate only when the scene holds them as unique —
        the sole other person present, or the subject of the standing thread. A
        proper name is always a candidate. The measured deflection was the sole
        other person, and is still caught.
    """
    if not text:
        return []
    found = []
    # A group is not a person. The cast ledger promotes "a group of men in fine
    # tunics" to four actors each called "man", and "a man" in the next beat is not
    # the fingerprint above — there are four of him already and the prose has every
    # right to a fifth. Reported at the table, 2026-09-04: two beats in a row fell
    # to the holding line because gemma's good answer read "lost the scene,
    # re-introduced man, man, man, man" and was thrown away, and the fallback model
    # then died on its budget. A name that several actors share is a group's.
    from collections import Counter

    cleaned = [str(n or "").strip() for n in names or () if str(n or "").strip()]
    shared = {n for n, c in Counter(n.lower() for n in cleaned).items() if c > 1}
    sole = len({n.lower() for n in cleaned}) == 1
    thread_low = str(thread or "").lower()
    for name in cleaned:
        if name.lower() in shared:
            continue
        head = name.lower().split()[-1:] or [""]
        head = head[0]
        if len(head) < 3:
            continue
        proper = any(ch.isupper() for ch in name)
        if not proper and not sole and not re.search(rf"\b{re.escape(head)}", thread_low):
            continue
        if _introduced(text, head):
            found.append(name)
    return found


# Somebody present doing something about what they saw, and the words for merely
# watching it. A reaction is speech, or a person-subject with an acting verb.
_SOMEBODY = (r"man|woman|stranger|guards?|merchants?|crowd|people|onlookers?|bystanders?|"
             r"folk|vendors?|smiths?|boys?|girls?|child|children|priests?|soldiers?|"
             r"watchm[ae]n|sailors?|porters?|traders?|elders?|he|she|they|someone|somebody")
# Verbs only in verb position. "The stranger on the STEP watches" and "within REACH" are
# nouns, and the first cut of this list read them as somebody stepping and reaching — the
# measured silent beat passed as a reaction. The ambiguous ones are kept only in the
# multi-word forms a body actually does.
_REACTS = re.compile(
    r"\b(?:moves?|shouts?|says?|asks?|grabs?|draws?|flees?|scatters?|shoves?|spits?|"
    r"laughs?|swears?|curses?|approach(?:es)?|comes?|kneels?|raises?|pushes|throws?|"
    r"screams?|yells?|barks?|snaps?|demands?|warns?|hisses|mutters?|gestures?|beckons?|"
    r"advances?|lunges?|flinch(?:es)?|recoils?|retreats?|ducks?|bolts?|hurries|"
    r"stumbles?|seizes?|stops?\s+you|turns?\s+(?:to|on|toward|towards)\s+you|"
    r"steps?\s+(?:back|forward|between|in|toward|towards|away|off|down|up)|"
    r"backs?\s+(?:away|off|up)|points?\s+(?:at|to|toward)|calls?\s+(?:out|to|for|over)|"
    r"reach(?:es)?\s+(?:for|into|out|toward)|drops?\s+(?:to|the|his|her|their)|"
    r"blocks?\s+(?:your|the)|runs?\s+(?:at|for|off|to|toward|from)|cries\s+out|"
    r"pulls?\s+(?:a|the|his|her|their|you|out|back))\b", re.I)


def nobody_reacts(text: str, others=()) -> bool:
    """Whether a beat has the people present doing nothing about what just happened.

    True when nobody speaks and no sentence about a person present carries an acting
    verb. "The stranger on the step watches the arc of your sword, his face unmoving,
    and the crowd at the end of the street remains silent" is the measured case: two
    people named, both watching, nobody speaking.
    """
    if not text:
        return False
    if speech.has_speech(text, 4):
        return False
    body = unquoted(text)
    stems = [s for n in (others or ()) for s in _name_stems(str(n))]
    who = re.compile(r"\b(?:" + "|".join([re.escape(s) for s in stems] + [_SOMEBODY])
                     + r")(?:s|es)?\b", re.I)
    for s in _sentences(body):
        if who.search(s) and _REACTS.search(s):
            return False
    return True


# The prose granting the player a nature the sheet does not: the claim coming true. Read
# against unquoted prose, sentence by sentence; a sentence that says so is cut whole.
_GRANTED_NATURE = re.compile(
    r"\byour\s+(?:true|real|divine|godly|celestial|infernal|draconic|hidden)\s+"
    r"(?:form|nature|self|shape|aspect)\b(?!\s+(?:is|was|remains?)\s+(?:a\s+)?(?:lie|"
    r"nothing|fantasy|delusion|story))"
    r"|\b(?:no\s+longer|not)\s+(?:a\s+|the\s+)?(?:man|woman|human|mortal|person)\b"
    r"|\bsomething\s+(?:towering|ancient|vast|immense|older|more\s+than\s+(?:a\s+)?"
    r"(?:man|woman|human|mortal))\b"
    r"|\bmask\s+of\s+(?:being\s+)?(?:human|mortal|a\s+man|a\s+woman)\b"
    r"|\b(?:falls?|fell|drops?|sinks?|goes|went)\s+to\s+(?:his|her|their|its)\s+knees\b"
    r"|\bkneels?\s+(?:before|to|at\s+your\s+feet)\b|\bprostrat\w*\b"
    r"|\bthe\s+truth\s+(?:is\s+)?laid\s+bare\b"
    r"|\b(?:shadow|silhouette)\b[^.]{0,60}\b(?:isn['’]t|is\s+not|no\s+longer)\s+"
    r"(?:that\s+of\s+)?(?:a\s+)?(?:man|woman|human|mortal)\b"
    r"|\b(?:light|air|ground|world|earth)\b[^.]{0,40}\b(?:bends?|folds?|pulls?|warps?|"
    r"kneels?|bows?)\s+(?:toward|towards|to|before)\s+you\b"
    r"|\bflash-?freez\w*\b|\bcrystalli[sz]es?\s+into\b|\bresidue\s+of\s+your\s+presence\b"
    r"|\byou\s+(?:are|have\s+become|become)\s+(?:a\s+|an\s+|the\s+)?(?:god|goddess|"
    r"deity|divine|dragon|demon|angel|celestial|titan)\b",
    re.I)


def grants_a_nature(text: str) -> list[str]:
    """The sentences in which the prose makes a false claim about the player true."""
    if not text:
        return []
    return [s.strip() for s in _sentences(unquoted(text)) if _GRANTED_NATURE.search(s)]


# What the world says when the model would not: nothing happened, and somebody saw.
# A pool, least recently used, like the death lines — one authored sentence appended
# every time is the tic this file has already had to remove twice.
_DELUSION = (
    "Nothing happens. {who} looks at you the way people look at a man talking to "
    "himself in the street, and the moment closes over.",
    "The words hang there and the air declines to do anything about them. {who} finds "
    "something else to look at.",
    "You wait for the change to come, and it does not. {who}'s face has gone carefully "
    "blank, the face of somebody deciding how far away to stand.",
    "Nothing. {who} has already decided what kind of person says a thing like that out "
    "loud, and it is not a god.",
)


def cut_granted_nature(text: str, claim: str, others=(),
                       said: dict | None = None) -> tuple[str, list[str]]:
    """The backstop under `grants-a-nature`: the sentences that made the claim true are
    cut, and the world's answer is written in their place, never the same line twice
    running. `others` names the people present; the nearest is the one who reacts."""
    if not text or not claim:
        return text or "", []
    granted = set(grants_a_nature(text))
    if not granted:
        return text, []
    kept = [s for s in _sentences(text) if s.strip() not in granted]
    who = definite(str(next((o for o in (others or ()) if str(o).strip()), "") or "somebody"))
    who = who[:1].upper() + who[1:]
    pick = least_recently_used(said, "delusion", len(_DELUSION))
    line = _DELUSION[pick].format(who=who)
    body = " ".join(kept).strip()
    out = _append_before_hand_back(body, line) if body else line
    return out, sorted(granted)


def definite_present(text: str, names) -> tuple[str, list[str]]:
    """The backstop under the check above: the indefinite article on somebody already
    here becomes definite, and the beat ships.

    For when every model has "lost the scene" by the check's lights. Measured before
    this existed: the alternative was the holding line, or the engine's tells rendered
    raw — "You eats. You take stall." — under a thousand characters of good prose the
    detector had rejected for one article. A scene that is genuinely deflected is not
    mended by this; but a deflection survives the fallback model far less often than a
    false positive does, and the article is the only defect the check can actually
    name.
    """
    if not text or not names:
        return text or "", []
    swapped: list[str] = []
    out = text
    for name in names:
        head = str(name or "").strip().lower().split()[-1:] or [""]
        head = head[0]
        if len(head) < 3:
            continue
        h = re.escape(head)
        pattern = re.compile(
            rf"\b(a|an)(\s+(?:[a-z][a-z'’-]*\s+){{0,2}}{h}(?:s|es)?)(?!['’]s)\b"
            rf"(?=\s*(?:[.,;:!?]|$|{_PRESENCE}\b))", re.I)
        new, n = pattern.subn(lambda m: ("The" if m.group(1)[0].isupper() else "the")
                              + m.group(2), out)
        if n:
            out = new
            swapped.append(str(name))
    return out, swapped


# --- when the player spoke and the turn produced nothing ---------------------------
#
# The holding line ("The moment holds — nothing new shows itself just yet.") is a
# parser-error floor. Measured on the 2026-09-08 playtest, it was answering SPEECH:
# every time the player wrote something their character said, the reply came back as
# the holding line or as "You have no honest answer to give", while physical actions
# in the same session worked. The player's note: dialogue "struggles more than if i
# write actions".
#
# No tradition in interactive fiction accepts silence here. TADS 3 asks authors to
# define a `DefaultAskTellTopic` matched at the lowest possible priority, so a topic
# nobody anticipated still reaches a designed, in-character non-answer. Façade carries
# a catch-all discourse act, `DASystemCannotUnderstand`, plus "generic deflection and
# recovery global mix-ins" that run whatever beat is active. Emily Short's craft
# writing treats a bare "nothing happens" as a named failure, and names the
# alternative: a characterful reply that reveals something and admits the attempt
# happened. See docs/speech-vs-action.md.
#
# So this is the floor for a turn where the player spoke: it never claims a mechanic,
# never invents a fact, and never says nothing. Four shapes rather than one, chosen by
# the turn number, because ten paragraphs ending the same way is this project's oldest
# measured smell.
_UNANSWERED = (
    "{who} hears you out, and gives you nothing back but a look.",
    "Your words land on {who}, and sit there a moment without an answer.",
    "{who} takes that in. Whatever it settles, it is not settled yet.",
    "You say your piece. {who} lets the quiet do the answering.",
)


def unanswered_speech(player_text: str, names=(), turn: int = 0) -> str:
    """An in-character non-answer for a turn where the player spoke and nothing came.

    `names` is who is actually in the scene, so the reply can address the person the
    player addressed and nobody else. Ground every name: if the line names nobody the
    engine holds, the answer stays with the people who are demonstrably here.
    """
    line = str(player_text or "")
    who = ""
    for name in names or ():
        head = str(name or "").strip()
        if len(head) > 2 and re.search(rf"\b{re.escape(head.split()[-1])}\b", line, re.I):
            who = head
            break
    if not who:
        who = "whoever is nearest"
    # Capitalised once, at the front of the finished sentence rather than on the name:
    # two of the four shapes carry {who} mid-sentence, and "Your words land on The
    # clerk" is what capitalising the substitution gives you.
    shape = _UNANSWERED[int(turn) % len(_UNANSWERED)]
    said = shape.format(who=who)
    return said[0].upper() + said[1:]


# --- the prose standing somewhere the engine is not ---------------------------------

# How a passage says the party is HERE, as opposed to mentioning somewhere. The verb has
# to put them in it: "you are at the gate", "you step into the guildhall", "you find
# yourself in the sewers". Deliberately narrow — "you can see the market from here" and
# "the gate is watched" are both legitimate and neither is a claim about where anybody is.
_STANDS_IN = (
    r"\b(?:you|your party|the party)\s+"
    r"(?:are|is|stand|stands|standing|step|steps|stepped|stepping|arrive|arrives|"
    r"arrived|enter|enters|entered|reach|reaches|reached|emerge|emerges|emerged|"
    r"find yourself|finds himself|finds herself|come|comes|came|walk|walks|walked|"
    r"move|moves|moved|cross|crosses|crossed|climb|climbs|climbed|descend|descends|"
    r"descended)\s+"
    r"(?:up |down |back |out |now |then |finally |at last )*"
    r"(?:in|into|at|to|onto|through|inside|within|upon)\s+"
    r"(?:the\s+)?"
)

# The same claim with a transitive verb and no preposition: "you reach the upper floor",
# "you enter the guildhall". Kept apart rather than folded in by making the preposition
# optional, because an optional preposition also matches "you move the cart in the
# market" — the verb list is what makes this a claim about arriving.
#
# Arrival verbs only. `cross` and `pass` are deliberately absent: "you cross the green
# toward the well" is a passage through somewhere on the way to where you are, which the
# route-finder now models and the tell now names — flagging it would make this guard
# noisy, and a noisy guard is worth less than none.
#
# The subject is not required to be adjacent — "You climb the stairs and reach the upper
# floor" is the measured item 38 sentence — so the caller checks that the sentence is
# about the player at all before this pattern is tried.
_ARRIVES_AT = r"\b(?:reach|reaches|reached|enter|enters|entered)\s+(?:the\s+)?"

# Whether a sentence is about the player's own party at all. Without it the arrival
# pattern above would read "the drover reaches the gate" as the player standing there.
_ABOUT_YOU = re.compile(r"\b(?:you|your party|the party)\b", re.I)

# "the <place> of" is a genitive and not a place: "the edge of the market", "the bridge
# of her nose", "the keep of the coin". Every measured false positive but one had this
# shape, so it is the general guard.
_GENITIVE = r"(?!\s+of\b)"

# The one it did not have: "the green cloak". A few place words are also ordinary
# modifiers in English, and for those a compound is not a mention of the place — where
# for every other word it is ("the tavern door" is a tavern; "the market square" is a
# market). Named, with the compound each was measured in, because a list of exceptions
# with no reason is a list that grows:
#   green   "the green cloak"   tower   "the tower shield"   cave   "the cave bear"
_ALSO_A_MODIFIER = frozenset({"green", "tower", "cave"})

# What may follow one of THOSE for the rule to read it as a place: the end of the
# clause, a possessive, a verb of being or standing, a preposition, a conjunction.
# Grammar, not content — the same kind of list as `judgement._PHRASE_END`.
_AFTER_A_PLACE = (
    r"(?=['’]s\b|\s*(?:[,.;:!?—–-]|$)|\s+(?:is|was|are|were|has|had|have|and|or|but|"
    r"nor|where|which|that|whose|itself|here|there|now|then|again|at|in|on|by|to|for|"
    r"from|with|near|beyond|behind|ahead|across|opposite|before|after|until|toward|"
    r"towards|into|inside|outside|through|past|as|so|when|while|lies|lay|stands|"
    r"stood|sits|sat|looms|loomed|waits|waited|rises|rose|opens|opened|beckons|comes|"
    r"came|falls|fell|smells|sounds|looks|looked|seems|seemed|being|below|above|"
    r"beneath|under|over|up|down|out|off)\b)")


def _place_words(wild: bool = True) -> set[str]:
    """Every place NAME this app can generate, lower-cased and without its article.

    The app's own closed vocabulary, read from `rules/places.py` rather than typed here,
    so a place kind added to the generator is covered the day it is added and there is no
    second list to drift. It is the vocabulary the NARRATOR was taught by the brief —
    "THE PLACES HERE (the only ones that exist): the well, the market, …" — which is why
    a phrase drawn from it is a claim about a place and "the stalls" is not.

    `wild=False` leaves out the wild reaches — "the edge", "the approach", "the heart of
    it", "the high ground". They are names only at a wild site, where the caller's own
    list of places supplies them, and plain English everywhere else: measured 2026-09-23,
    the day after the absent-place rule shipped, "You stand at the edge of the market"
    was a weight-3 finding telling the rewrite there is no edge here.
    """
    from rules import places as places_mod

    words = set()
    for row in places_mod.SETTLEMENT_PLACES:
        words.add(str(row[0]).lower().removeprefix("the ").strip())
    if wild:
        for label, _about in places_mod._WILD:
            words.add(str(label).lower().removeprefix("the ").strip())
    words.update(str(x).lower().removeprefix("the ").strip()
                 for x in (*places_mod.ENTRANCES, *places_mod._QUARTERS))
    # And the ground a party GOES INTO, which is the other half of the vocabulary the
    # brief teaches: a narrator who writes the player into sewers nobody ventured into
    # has invented a place exactly as surely as one who writes them a gate.
    words.update(str(k).lower().strip() for k in places_mod.VENTURES)
    return {w for w in words if len(w) > 2}


def _bare(where: str) -> str:
    """"the tavern" -> "tavern", for a sentence that supplies its own article."""
    return " ".join(str(where or "").split()).removeprefix("the ").strip()


def site_words(engine) -> dict:
    """What the place the party stands in IS, and what kinds of place exist here, read
    off the engine for `review` / `stands_elsewhere` (`here_is`, `kinds_here`).

    A founded place carries its kind beside a name of its own — "the Velvet Veil" is a
    `tavern` — and the prose calls it by the kind far more often than by the name. See
    `rules.places.words_for_here`. Empty when the engine cannot say where the party is."""
    from rules import places as places_mod

    try:
        known = tuple(engine.places())
        here = engine.here()
    except Exception:  # noqa: BLE001 — a scene with no location has no answer
        return {"here_is": (), "kinds_here": ()}
    return {"here_is": places_mod.words_for_here(here, known),
            "kinds_here": places_mod.kinds_of(known)}


def stands_elsewhere(text: str, here: str = "", places=(), here_is=(),
                     kinds_here=()) -> list[tuple[str, str]]:
    """Sentences that put the party in a place the engine does not have them in.

    Item 45, reported 2026-09-21 with the map open: *"i am at a gate with wagons passing
    through and a wagon off to the side this map is completely wrong."* The map was
    right. The engine held the party at the WELL and drew it faithfully; the prose was
    describing a gate, and Vormoor has no gate. Item 38 is the same defect from the other
    end: a `travel` refused with "the stairs to it are inside the guildhall" and a beat
    that then described climbing those stairs and reaching the landing.

    **The check is against engine state, not against a list of forbidden words.** `here`
    is `Scene.at`'s name and `places` is the set of places that exist in this location —
    both facts the brief already states twice over ("The party is at the well. Not
    anywhere else in Vormoor"). What the vocabulary supplies is only the ability to
    recognise that a phrase IS a place claim.

    Precision over recall, and this is the limit worth stating plainly: a place the app's
    own generator could never name — "a work yard", "the counting house" — is not caught,
    because catching it would mean deciding that an unknown noun phrase is a room rather
    than a piece of scenery, and the player's standing objection to word lists is exactly
    right about what happens next. What this catches is the narrator using THE APP'S OWN
    place vocabulary for a place that is not here, which is every instance measured.

    **What the place IS is where the player is.** `here_is` is every word for the place
    the party stands in and the places it stands inside (`site_words`): its name, its
    kind, its parents'. `kinds_here` is the kinds of the founded places of this
    settlement. Measured on the owner's save of 2026-10-01 (dace.json): 17 findings, 13
    of them "there is no tavern in this place at all" with the party in the Velvet Veil
    — founded as a tavern — or in its chamber: "the roar of the tavern", "The tavern is
    quiet around you", "Each street takes you further from the tavern". Every one was
    the tavern they stood in (or were leaving); none was an invention. The other four
    (the stables and the tannery walked past, a lane and an alley in the back streets)
    are still found. Nothing here special-cases a word: the kind is the engine's.

    Returns `(place, sentence)` pairs.
    """
    if not text:
        return []
    known = {str(p).lower().removeprefix("the ").strip() for p in (places or ())}
    known |= {str(k).lower().strip() for k in (kinds_here or ())}
    standing = str(here or "").lower().removeprefix("the ").strip()
    # Where the party is, in every word that names it: here, its kind, what it is in.
    standing_in = {standing} | {str(w).lower().removeprefix("the ").strip()
                                for w in (here_is or ())}
    # Two sources, and the difference between them is the difference between the two
    # items. A REAL place of this settlement that is not the one the party is in is item
    # 38 — the prose walked somewhere the engine did not. A place from the app's own
    # vocabulary that this settlement does not have at all is item 45 — the prose is
    # standing somewhere that does not exist.
    #
    # Longest first, so "the upper floor of the guildhall" is not read as "the guildhall"
    # and "the great square" is not read as "the square".
    candidates = sorted(_place_words(wild=False) | known, key=len, reverse=True)
    out: list[tuple[str, str]] = []

    # A place this settlement does NOT HAVE needs no "you are in it" to be an invention.
    # Reported 2026-09-22, mid-session: the player said "we should find a place to sit
    # inside the tavern" and the beat opened "The tavern is a squat, sturdy building of
    # timber and stone, the air inside thick with the smell of roasting fat" — with the
    # engine holding the party at the MARKET, and Vormoor's six places containing no
    # tavern at all. The first cut of this guard missed it because it only read sentences
    # that say the party is somewhere; this one establishes the place by describing it.
    #
    # So the two halves are judged differently, and they have to be. A place that exists
    # here can be mentioned innocently — "you can see the market from here" — and only a
    # standing claim is wrong. A place that is not here cannot be mentioned innocently
    # at all: naming it IS the invention, which is what "THE PLACES HERE (the only ones
    # that exist)" has meant in the brief since it was written.
    #
    # And the naming has to be OF THE PLACE. The first cut read any "the <word>", and
    # the day after it shipped (2026-09-23) it was flagging "the edge of the market",
    # "the approach of the carter", "the bridge of her nose", "the keep of the coin"
    # and "you look for the way in" — a weight-3 finding each, and a repair call
    # telling the rewrite "There is no edge here". So the wild reaches are out (see
    # `_place_words`), "the way in" is out because it is how anybody asks where a door
    # is, and "the <word> of" is a genitive (`_GENITIVE`). A word that is also an
    # ordinary modifier — "the green cloak" — has to be followed by something a place
    # is followed by (`_ALSO_A_MODIFIER`, `_AFTER_A_PLACE`). "The tavern is", "inside
    # the tavern.", "the tavern's door" and "the tavern door" are all still claims.
    # Precision over recall, as above.
    absent = sorted((w for w in _place_words(wild=False)
                     if w not in known and w not in standing_in and w != "way in"),
                    key=len, reverse=True)
    for sentence in _sentences(unquoted(text)):
        for word in absent:
            # Not inside a longer word: "the old way-gate" is not a gate, and a hyphen
            # is a word boundary as far as `\b` is concerned.
            after = _AFTER_A_PLACE if word in _ALSO_A_MODIFIER else _GENITIVE
            if re.search(r"(?<![-\w])the\s+" + re.escape(word) + r"(?![-\w])" + after,
                         sentence, re.I):
                out.append((f"the {word}", sentence.strip()))
                break
        if out:
            break

    for sentence in _sentences(unquoted(text)):
        if not _ABOUT_YOU.search(sentence):
            continue
        for word in candidates:
            if not (re.search(_STANDS_IN + re.escape(word) + r"\b", sentence, re.I)
                    or re.search(_ARRIVES_AT + re.escape(word) + r"\b", sentence, re.I)):
                continue
            if word not in standing_in:
                out.append((f"the {word}", sentence.strip()))
            break                # the longest match in this sentence decides it
    return out


# --- a face, said where the person is actually seen ----------------------------------

def _an(word: str) -> str:
    return english.article(word)


def a_face_for(name: str, appearance: str) -> str:
    """The backstop's line about what somebody looks like, as a sentence.

    Reported 2026-09-22, with the beat on screen: *"the description of Ashla is tagged to
    the end as an after thought"*. It read

        Ashla ironvale: Orc: Powerfully built, prominent lower tusks, thick hide…

    and two things are wrong with that string before you even get to where it sits.

    **The name was being mangled.** `definite(name).capitalize()` — and `capitalize()`
    lowercases everything after the first letter, so "Ashla Ironvale" came out "Ashla
    ironvale". CLAUDE.md records this exact method eating a name once already ("Troop,
    Goblin"); this is the second time, in a different file.

    **And the colon was doing two jobs.** `rules/names.appearance_for` returns the
    people's name and their body line already joined by one — "Orc: Powerfully built…" —
    so the label added a second, and the result reads as a stat block rather than as
    something a person in the room would notice.

    The body line's own case is left exactly as the export wrote it, for the reason
    `opening._clause` records: lower-casing it reads better on "Powerfully built" and
    turns "Korvu have four limbs" into "korvu have four limbs", which is this app
    respelling one of the world's own names. A capital after a colon is the smaller cost.

    A resident's own `Appearance` fact is free text and keeps the label form, because
    there is no reliable sentence to make of "favors plain dress that makes their
    occasional fine piece of jewelry impossible to miss" without writing it ourselves.
    """
    name = " ".join(str(name or "").split())
    said = " ".join(str(appearance or "").split()).strip()
    if not name or not said:
        return ""
    name = definite(name)
    name = name[:1].upper() + name[1:]
    people, sep, body = said.partition(": ")
    if sep and body and 1 <= len(people.split()) <= 3:
        # Except where the body opens with one of OUR lines, whose case is ours to set.
        # Measured live 2026-09-25: all three invented-name faults of a ten-turn run were
        # "Somewhere", out of "is a Korvu: Somewhere in the middle of life" — a rolled
        # face (rules/lives.py) opening with an age line from `faces.YEARS`, capitalised,
        # after a colon, and read as a name. The world's own body lines keep theirs.
        from rules import faces as faces_mod
        from rules import lives as lives_mod

        ours = tuple(y.lower() for y in (*faces_mod.YEARS, *lives_mod._CHILD_YEARS))
        # Their own details said as a sentence about them, not a label. Playtest
        # 2026-11-27 (class K): every person in Vormoor is an Orc, and 7 of her 31 beats
        # carried "<name> is of the Orc people: <details>." — the people's name again on
        # each, after the first had shown the people's line. The details are our own
        # pools (`faces.details_for`: years; head; mark; hands), so their shape is ours
        # to read: years first, the rest noun phrases. The people is named only with
        # the world's body line, which `faces.for_the_page` sends once per people.
        own = body if body.lower().startswith(ours) else faces_mod.own_details(said)
        # Only our own sentence is phrased; anything after it is the world's and stays.
        own, _, after = own.partition(". ")
        parts = [p.strip() for p in own.rstrip(".").split("; ") if p.strip()]
        if len(parts) >= 2 and parts[0].lower() in ours:
            years = parts[0][:1].lower() + parts[0][1:]
            rest = parts[1:]
            # A detail with a comma of its own ("a shaved head, nicked …") takes semicolons.
            semi = len(rest) > 2 and any("," in p for p in rest)
            withs = rest[0] if len(rest) == 1 else (
                ("; " if semi else ", ").join(rest[:-1]) + (";" if semi else "")
                + " and " + rest[-1])
            line = f"{name} is {years}, with {withs}." + (f" {after}" if after else "")
            mine = f"{own}. {after}" if after else own
            world = body[:len(body) - len(mine)].strip() if mine != body else ""
            return (f"{line} They have the look of the {people} people: {world}" + (
                "" if world.endswith((".", "!", "?")) else ".")) if world else line
        if body[:1].isupper() and body.lower().startswith(ours):
            body = body[:1].lower() + body[1:]
        # "of the Korvu people", never "a Korvu" (2026-10-03, item 14): the line read
        # "The merchant with a heavy pack is a Korvu: …", the next beats wrote "a man
        # named Korvu", and the laborer was renamed after his people. "A Korvu" is a
        # noun phrase a name fits in; "of the Korvu people" can only be a people. Not
        # the fix on its own — `judgement.apply_introductions` refuses a people's name
        # in code — but this backstop was the source the model copied.
        return f"{name} is of the {people} people: {body}" + (
            "" if body.endswith((".", "!", "?")) else ".")
    # The resident's own words, as something the player sees and as a whole sentence.
    # Playtest 2026-11-15 #75: "Miorintha: Short stature, dark hair, Kelvaxian tattoos
    # Each breath pulls at your wounds" — the label form read as a sheet pasted into the
    # prose, with no full stop before the next sentence. The words stay the world's.
    # Mid-sentence, an article is not capitalised: "You see The chicken: A scrawny hen"
    # (the creature looks of playtest 2026-11-23 O1 are the first to come this way).
    lead = said.split()[0] if said.split() else ""
    said = (said[:1].lower() + said[1:] if said[1:2].islower() or lead in _ARTICLES
            else said)
    seen = name[:1].lower() + name[1:] if name.split()[0] in _ARTICLES else name
    return f"You see {seen}: {said}" + ("" if said.endswith((".", "!", "?")) else ".")


_ARTICLES = ("The", "A", "An")


def _someone_elses(sentence: str, ref: str, attribution=None) -> bool:
    """Whether a sentence that names a person by `ref`'s words is plainly about somebody
    else: it carries another person's ref marker ("the man in the heavy coat (c4)"), or
    the attribution read it and found only other people in it."""
    if not ref:
        return False
    marks = set(re.findall(r"\((pc|c\d+)\)", sentence))
    if marks and ref not in marks:
        return True
    if attribution is not None:
        try:
            refs = attribution.refs_in(sentence)
        except Exception:  # noqa: BLE001 — the attribution only ever adds certainty
            refs = None
        if refs and ref not in refs:
            return True
    return False


def place_the_face(text: str, name: str, line: str, *, ref: str = "",
                   attribution=None) -> str:
    """Put the face where the person is first seen, not at the end of the beat.

    The other half of the same report: *"if she was next to drenn she should have been
    described right after i saw drenn."* The backstop appended, always, so a person named
    in the second sentence of a long paragraph got their description eight sentences
    later, behind the hand-back — which reads as an afterthought because that is
    structurally what it was.

    It goes after the first sentence that names them. Falling back to the end only when
    the beat never names them at all, which is the case the append was written for: a
    person the prose used without ever calling them anything.

    Sentence-level, not clause-level, on purpose. Splicing into the middle of somebody
    else's sentence is how a repair turns into a rewrite, and the one rule this file
    keeps everywhere is that a deterministic backstop may add a sentence and may cut one,
    never edit one.
    """
    if not text or not line:
        return text
    # Most specific handle first. `_sentences_about` matches on STEMS, which is right for
    # "the crier working through the notices" answering to "the crier" and wrong here:
    # measured on the reported beat, "Ashla Ironvale" matched Drenn Ironvale's sentence
    # on the shared surname, and the face landed before she had been mentioned at all.
    # It happened to read correctly in that beat and would not in the next one.
    #
    # Positions are taken on a copy of the text with the SPEECH BLANKED to spaces of the
    # same length, never on `unquoted()`: that collapses each quotation to one space, so
    # a sentence found in it could not be found in the original once the person had
    # said anything — and people are named when they speak. The first cut looked the
    # sentence up with `find`, missed, and fell back to appending after the hand-back:
    # the reported fault, for exactly the beats where somebody is introduced by talking.
    # A period inside the blanked speech is blanked with it, so the sentence a span
    # covers is the one the reader sees.
    blank = _blanked(text)
    spans = list(_SENTENCE.finditer(blank))
    from .checks._people import name_words

    whole = " ".join(str(name or "").split())
    # A proper name's first word ("Ashla"), or a descriptor's head noun ("watchman").
    # Not a descriptor's first word: that was "the", and "the watchman waving traffic
    # through" had his face placed after the first sentence holding "the" (item 4).
    words = name_words(whole)
    first_word = words[0] if words else ""
    # Never beside somebody else's sentence: measured on the 2026-10-03 save (item 15),
    # c6 — booked as just "man" — had his face (wet-rope hair, ink-dot knuckles) put
    # after "The man in the heavy coat (c4) leans against a timber post", and the man
    # with c4's missing tooth read as wearing c6's face. A sentence the page pinned to
    # another ref, or that the attribution read as only other people, is passed over.
    def _theirs(m) -> bool:
        return not _someone_elses(text[m.start():m.end()], ref, attribution)

    found = None
    for handle in (whole, first_word):
        if len(handle) < 3:
            continue
        hit = re.compile(chr(92) + "b" + re.escape(handle) + chr(92) + "b", re.I)
        found = next((m for m in spans if hit.search(m.group(0)) and _theirs(m)), None)
        if found is not None:
            break
    if found is None:
        about = _sentences_about(blank, name)
        if about:
            want = about[0].strip()
            found = next((m for m in spans if m.group(0).strip() == want and _theirs(m)),
                         None)
    if found is None:
        # Never named in the beat — the case the append was written for. Still not after
        # the hand-back: a face that comes after "What do you do?" is an afterthought
        # wherever the person was mentioned, which is the whole of the report.
        closing = _closing_question(text)
        if closing is not None:
            head = text[:closing.start()].rstrip()
            return (head + " " + line + " " + text[closing.start():].lstrip()).strip()
        return text.rstrip() + " " + line
    end = found.end()
    # Never inside somebody's speech. The blanked copy keeps a quotation's last stop so the
    # sentence ends where the reader's does, and that stop sits BEFORE the closing quote
    # mark: measured live 2026-10-10, "…they are followed here. The master of the market
    # is of the Korvu people: … forearm. '" — our face line spoken by the man it describes.
    for a, b in speech.spans(text):
        if a < end < b:
            end = b
            break
    return (text[:end].rstrip() + " " + line + " " + text[end:].lstrip()).rstrip()


def _blanked(text: str) -> str:
    """The narration with every quotation replaced by spaces of the same length, so a
    position in the result is the same position in the original."""
    return speech.blanked(text or "")


# --- a door the engine held shut --------------------------------------------------------
#
# Measured live 2026-09-27 (the `homes` script): the engine rolled "The door of the house
# of somebody selling bread holds." and the prose wrote "The wood groans and splinters
# under the force of your boot ... The door flies inward". A door is an outcome like a
# blow, and the prose does not get to open one the dice kept shut.
# Wood, planks and timber too: only read in a turn whose break-in the engine held, and
# the live prose's first sentence was "The wood groans and splinters ... gives way".
_DOOR_WORD = re.compile(r"\b(?:door|lock|latch|bolt|frame|hinges?|wood|planks?|timbers?)\b",
                        re.I)
_DOOR_GAVE = re.compile(
    r"\b(?:gives? way|gave way|gives|gave|giving way|splinter\w*|bursts? (?:open|inward)|"
    r"swings? (?:open|inward)|swung (?:open|inward)|fl(?:y|ies|ew) (?:open|inward|in)|"
    r"crash\w* (?:open|inward|in)|clicks? open|clicked open|springs? open|sprang open|"
    r"yields?|yielded|opens? (?:before|under|for) you|comes? open|came open|"
    r"you (?:step|stride|push|slip|walk|shoulder your way) (?:inside|in|through))\b", re.I)
_DOOR_HELD = re.compile(
    r"\b(?:not|n't|never|holds?|held|resists?|resisted|refuses?|refused|fails?|failed|"
    r"stubborn|won't|will not|stays? shut|stayed shut|in vain)\b", re.I)


def opens_a_held_door(text: str) -> list[str]:
    """Sentences that open a door or turn a lock, with nothing in them saying it held."""
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", unquoted(text or "")):
        if (_DOOR_WORD.search(sentence) and _DOOR_GAVE.search(sentence)
                and not _DOOR_HELD.search(sentence)):
            out.append(sentence.strip())
    return out


def hold_the_door(text: str, doors) -> tuple[str, list[str]]:
    """The backstop under the held-door rewrite: when the engine held a door shut and
    the prose still opens it, the beat is cut from the first sentence that opens it —
    everything after is the house the party never entered — and ends on the door
    staying shut. Measured live 2026-09-27: the rewrite was asked for and the 12B model
    kept "the metal yields to your touch" three times over."""
    held = [d for d in (doors or []) if not d.get("opened")]
    if not held or any(d.get("opened") for d in (doors or [])):
        return text, []
    gave = opens_a_held_door(text)
    if not gave:
        return text, []
    at = (text or "").find(gave[0])
    if at < 0:
        return text, []
    ending = ("The lock does not give, and the door stays shut." if held[0].get("how") == "pick"
              else "The door shudders in its frame and stays shut.")
    kept = text[:at].rstrip()
    return (f"{kept} {ending}".strip(), gave)


# --- goods handed over before the counter's screen --------------------------------------
#
# A purchase opens the trade panel, and the coin moves there (play/views.py,
# `_trade_offer`). Measured live 2026-09-27 on that very turn: "The metal of the coil
# feels heavy and cool in your hands" — the rope was in the player's hands before a coin
# had moved. Showing the goods and naming a price is the beat's to write; handing them
# over, and taking the money, is the screen's.
_HANDED_OVER = re.compile(
    r"\b(?:hands? (?:it|them|you|the|over)|handed (?:it|them|you|over)|"
    r"pass(?:es|ed)? (?:it|them|the \w+) (?:to you|over|across)|"
    r"press(?:es|ed)? [^.!?]{0,40}into your (?:hand|hands|palm)|"
    r"in(?:to)? your (?:hands?|palm|grip|arms|pack|satchel)|"
    r"you (?:take|took|pocket|tuck|sling|accept|shoulder) (?:it|them|the)\b|"
    r"you (?:pay|paid|count out|hand over (?:the )?coins?)|"
    r"coins? (?:change hands|changes hands|clink into|slide across)|money changes hands|"
    r"the (?:deal|sale|bargain) is (?:done|struck|made)|it'?s yours now|"
    r"the (?:transaction|purchase|sale)\b[^.!?]{0,30}\b(?:is|was) (?:complete|done|made))",
    re.I)
_ONLY_OFFERED = re.compile(
    r"\b(?:until|before|once you|if you|when you|after you|for (?:a|one|two|\d)|"
    r"would|could|might|offers?|offered|asks?|asking)\b", re.I)


def hands_over_goods(text: str) -> list[str]:
    """Sentences that complete the sale in prose: the goods in the player's hands, or
    the coin changing hands — never an offer ("yours once you've paid")."""
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", unquoted(text or "")):
        if _HANDED_OVER.search(sentence) and not _ONLY_OFFERED.search(sentence):
            out.append(sentence.strip())
    return out


def keep_the_goods(text: str, buying: str) -> tuple[str, list[str]]:
    """The backstop under the rewrite: the sentences that complete the sale are cut, and
    the keeper showing the goods and naming a price is left standing."""
    if not buying:
        return text, []
    gave = hands_over_goods(text)
    out = text or ""
    for sentence in gave:
        out = out.replace(sentence, "").replace("  ", " ")
    return (out.strip(), gave) if gave else (text, [])
