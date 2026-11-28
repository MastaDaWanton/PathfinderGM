"""The narrator's demonstration library: `content/style/passages.txt`, read and picked.

The owner, 2026-11-28 (feat/rich-prose): long exemplary passages per beat kind, written in
no world's words, rotated so none is copied, in a file he can read and edit. CLAUDE.md's
rule is why it exists at all: instruction volume loses to demonstration volume, and the
planned prompt's one ferry-landing example was the whole of what it showed.

Each passage carries its own FACTS beside its PROSE, so what is demonstrated is the
mapping (these facts, this passage), not a passage to borrow from: Dhingra et al. 2019
(PARENT) found 62% of WikiBio's references state facts their tables lack, and models
trained on them invent. Its WORDS are what `planned.demo_leak` watches for on the page;
every PROSE joins the echo index (`prompts.demonstrations`), so a copied run is caught
the way any demonstration's is. Picked least-recently-used per kind and length
(`narration.least_recently_used`, Inform's `[at random]` made deterministic): the same
passage never twice running.

Read from the install (`settings.BASE_DIR`, the bundle root when frozen, never
`__file__`), once per process: the file only changes between builds or runs.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

KINDS = ("arrival", "conversation", "fight", "discovery", "rest", "craft", "act")
_HEAD = re.compile(r"^===\s*([a-z]+)\s*\|\s*(long|short)\s*$")


def path() -> Path:
    from django.conf import settings

    return Path(settings.BASE_DIR) / "content" / "style" / "passages.txt"


def parse(text: str) -> list[dict]:
    """Every block: {"kind", "length", "words", "facts", "prose"}. A block missing its
    FACTS or PROSE, or of an unknown kind, is left out rather than shown half-made."""
    out, cur, part = [], None, None
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        head = _HEAD.match(line)
        if head:
            cur = {"kind": head.group(1), "length": head.group(2), "words": [],
                   "facts": [], "prose": []}
            out.append(cur)
            part = None
        elif cur is None or line.startswith("#"):
            continue
        elif line.startswith("WORDS:"):
            cur["words"] = [w.strip() for w in line[6:].split(",") if w.strip()]
        elif line in ("FACTS:", "PROSE:"):
            part = line[:-1].lower()
        elif part and line.strip():
            cur[part].append(line.strip())
    return [dict(b, facts="\n".join(b["facts"]), prose=" ".join(b["prose"]))
            for b in out if b["kind"] in KINDS and b["facts"] and b["prose"]]


@lru_cache(maxsize=1)
def library() -> tuple[dict, ...]:
    try:
        return tuple(parse(path().read_text(encoding="utf-8")))
    except OSError:  # no file shipped: the slots go without, as before the library
        return ()


def pick(kind: str, length: str, said=None) -> dict | None:
    """One passage of this kind and length, the one that has waited longest; a short
    one stands in when the kind has no long one, and None when it has neither."""
    from . import narration

    for want in (length, "short"):
        pool = [b for b in library() if b["kind"] == kind and b["length"] == want]
        if pool:
            return pool[narration.least_recently_used(said, f"passages.{kind}.{want}",
                                                      len(pool))]
    return None


def shown(block: dict) -> str:
    """The block as the slot is shown it."""
    return ("HOW A MOMENT LIKE THIS IS WRITTEN (an example from another place; nothing "
            "in it is here, and every detail in it comes from its own FACTS):\n"
            f"FACTS:\n{block['facts']}\nPROSE: {block['prose']}")
