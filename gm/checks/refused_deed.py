"""A deed the engine did not do, narrated as done (playtest 2026-11-27, class F).

Measured in her game (0.6.0, report-1127): "I go to the tavern and sit at the bar. I order
an ale and a turkey leg dinner" — the table built no op for the `buy`, nothing was sold,
and the planned fact slot wrote "you reach the tavern and sit at the bar to order an ale
and a turkey leg dinner"; the `wrong-kind-of-place` repair then moved the furniture and
kept the order. And '"I will take the raised floor." I hand the inkeeper the coin for the
bed' — the give's row said "Purple Stapler is not carrying the coin for the bed", and the
page said "You press the coin into the innkeeper's palm". Two of her 26 turns.

Inform's order is the model (WI §12.9: a failed check should "say why and stop the
action"; that the report is then never reached is our reading of "stop"), as
`refused_move` has it for walks. Here the report is a model's prose, so it is reached,
and this check is the stop.

**Which deeds** is structure only, never English: an action of the reading the player
did now (`interpret.acting`), not a move (`refused_move` owns those) and not inside their
quotation marks: a hand-over or purchase whose table row says the thing is not here or
not held (`missing`, `unheld` — on speech those say who is absent, and the words were
still said), or that handed something over and the engine moved nothing for
(`narration.moved_nothing`), or a `buy` with no purchase resolved, or an act whose own
ops (`narration._ACT_OPS`) were all refused. Nothing in a fight: the blow checks own it.

**Detection** is a model's, held in code: the deed reader (gm/deed_reader.py) asked of
those deeds alone; a `shown` verdict is believed only for a sentence about the player
(`deed_reader.read`'s own page check), and that is the finding. Asked only on a turn with
such a deed, so it costs nothing on the rest.

**Repair** is the house shape: one rewrite of that sentence without the deed, saying the
reason instead; then the backstop puts the reason in the sentence's place. The reason is
always in the player's terms ("You are not carrying…"), never a planner-facing tell.
"""
from __future__ import annotations

from gm.narration import Finding

from ._page import cut, field

ORDER = 12
KINDS = frozenset({"refused-deed-shown"})
DOORS = frozenset({"plan", "turn"})

# What a purchase resolved as, this turn: the counter's sale (either way round in the
# plan's ops), the coin handed over, a meal or a drink served, work commissioned.
# shortcut: any of these resolved this turn counts the buy as made, so an unpaid buy beside
# a paid drink goes unflagged; per-item matching would need the op's item read back.
_BOUGHT_BY = ("buy", "sell", "give", "eat", "drink", "commission")
# A purchase nobody made, said when the engine gave no reason of its own.
NOTHING_SOLD = "Nothing is sold to you."
_PAYING = frozenset({"give", "take", "drop", "steal", "sell", "buy"})


def _sentence(text: str, pc_name: str = "") -> str:
    """The engine's reason as a page sentence: its own templates name the player's
    character in the third person ("Kesst is not carrying the pelts"), turned onto
    "you" — our template's subject, not the player's English."""
    text = " ".join(str(text or "").split()).strip()
    if not text:
        return ""
    if pc_name and text.startswith(f"{pc_name} is "):
        text = "You are " + text[len(pc_name) + 4:]
    text = text[0].upper() + text[1:]
    return text if text[-1] in ".!?" else text + "."


def undone(reading, player_text: str, scene, outcomes=()) -> list[tuple[str, str]]:
    """(the player's words for each deed the engine did not do, the reason in the
    player's terms or "") in the player's order. Also asked by the deeds repair
    (`GMAgent._show_declared`), whose passage must not write these either."""
    from gm import interpret, narration

    if not isinstance(reading, dict) or reading.get("error") or reading.get("question"):
        return []
    if getattr(scene, "in_encounter", False):
        return []
    outcomes = tuple(outcomes or ())
    pc = scene.pc() if hasattr(scene, "pc") else None
    me = str(getattr(pc, "name", "") or "")
    actions = narration.declared_spans(reading, player_text)
    table = reading.get("table") or []
    out = []
    for i, a in enumerate(actions):
        act = str(a.get("act") or "")
        span = " ".join(str(a.get("span") or "").split())
        if not span or act in narration._MOVE_ACTS or act == "seek" \
                or not interpret.acting(a) or narration._in_quotes(player_text, span):
            continue
        row = table[i] if len(table) == len(actions) and isinstance(table[i], dict) else {}
        if row and row.get("act") != act:
            row = {}
        why = str(row.get("missing") or row.get("unheld") or "") if act in _PAYING else ""
        if why:
            out.append((span, _sentence(why, me)))
            continue
        if narration.moved_nothing(reading, i, act, outcomes):
            out.append((span, ""))
            continue
        ops = ("buy",) if act == "buy" else narration._ACT_OPS.get(act)
        if not ops:
            continue
        done, refused = narration._op_status(outcomes, _BOUGHT_BY if act == "buy" else ops)
        if done or (act != "buy" and not refused):
            continue
        # A refusal in the player's words (`for_a_person`), when the refusing rule wrote
        # one; the tell itself is written for the planner (`refused_move.refusal_words`).
        said = next((str(field(o, "for_a_person") or "") for o in outcomes
                     if field(o, "op") in ops and field(o, "status") == "refused"), "")
        out.append((span, _sentence(said) or (NOTHING_SOLD if act == "buy" else "")))
    return out


def _undone(ctx) -> list[tuple[str, str]]:
    return undone(getattr(ctx, "reading", None), ctx.player_text, ctx.scene,
                  getattr(ctx, "outcomes", ()))


def _shown(ctx, text: str, deeds) -> list[tuple[str, str, str]]:
    """(span, reason, the page sentence that shows it done) for each undone deed the deed
    reader finds shown."""
    from gm import deed_reader

    route = dict(getattr(ctx, "reader", None) or {})
    if not deeds or not deed_reader.ENABLED or not route.get("model"):
        return []
    pc = ctx.scene.pc()
    got = deed_reader.read(text, [s for s, _w in deeds], ctx.player_text, **route,
                           pc_name=str(getattr(pc, "name", "") or ""))
    if got.error:
        raise RuntimeError(f"the page could not be read for undone deeds: {got.error}")
    why = dict(deeds)
    return [(v.span, why.get(v.span, ""), v.sentence) for v in got.verdicts
            if v.verdict == deed_reader.SHOWN and v.sentence]


def find(ctx) -> list:
    out = []
    for span, why, sentence in _shown(ctx, ctx.text, _undone(ctx)):
        # Without the deed at all, the reason in its place: a sentence that has them
        # "reach for it" or "ask for it" is the deed shown again to the deed reader, whose
        # `shown` is the act or the gesture (the critic pass of 2026-11-28).
        out.append(Finding(
            "refused-deed-shown",
            f"the engine did not do {span!r} ({(why or 'no reason given')[:80]}); the page "
            f"shows it done: {sentence[:90]!r}",
            f"This did not happen: \"{span}\". Rewrite the sentence without it — not done, "
            f"not begun — and keep everything else it says"
            + (f"; say instead: {why}" if why else "."),
            weight=3, sentences=(sentence,)))
    return out


def backstop(ctx, text: str, findings) -> tuple[str, list[str]]:
    notes = []
    for _span, why, sentence in _shown(ctx, text, _undone(ctx)):
        if sentence not in text:
            continue
        # The reason where the sentence stood, once; with none, the sentence goes.
        line = why if why and why not in text else ""
        text = text.replace(sentence, line, 1) if line else cut(text, [sentence])
        notes.append(f"undone deed shown as done: cut {sentence[:60]!r}"
                     + (f", wrote {line[:50]!r}" if line else ""))
    return " ".join(text.split()), notes
