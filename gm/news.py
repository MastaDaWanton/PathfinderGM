"""Whether the player is asking somebody what is going on here: one closed question.

The pull that always answers (owner card 4, 2026-11-28; FULL-PLAN lane 5 "pulls always
answer"). In the playtest of 2026-11-27 nothing could: talking to anybody but a card's own
giver made the scene busy and the pull yielded, so the one moment a player asks for a hook
is the moment the engine withheld them all. Witcher 3's notice boards and its talk are the
player's pulls; PF1e's Gather Information is asking around (CRB Diplomacy, DC 10 for "most
commonly known facts or rumors"); what a single person says when asked is ordinary talk.

Models read, code validates (owner direction 2026-10-03): the reader has already put the
words in a `talk` act's span; this asks one enum-constrained question of those words, the
`interpret.confirm_job` shape, and code does the rest (`cards._news_pull`). Asked only on a
turn whose reading talks to somebody, and only when this settlement has a trouble or talk
to tell — so most turns cost nothing. Off in the suite (tests/conftest.py), as the reader
is: turn tests script the model's replies in order.
"""
from __future__ import annotations

import json

ENABLED = True

NEWS = "asks what is going on here"
OTHER = "something else"
ANSWERS = (NEWS, OTHER)

# Written for this, in no world's words; none is a line from a playtest.
_DEMOS = [
    ("ask the ferryman what's been going on around here lately", NEWS),
    ("say \"Any news in town?\"", NEWS),
    ("ask her what the trouble is with everyone at the mill", NEWS),
    ("ask if anything interesting has happened in the village", NEWS),
    ("ask the cooper what folk are talking about", NEWS),
    ("ask the innkeeper for a room for the night", OTHER),
    ("ask him what the job pays", OTHER),
    ("say \"I'll be at the inn if you need me\"", OTHER),
    ("ask where the smithy is", OTHER),
    ("ask her name", OTHER),
]


def messages(span: str) -> list[dict]:
    system = ("In a role-playing game the player's character speaks to somebody. Answer from "
              "the words alone: do they ask what is going on in this place — its news, its "
              "talk, its troubles, what folk are saying — or something else (a question "
              "about a thing, a place, a person, work, a price, or no question at all)?")
    out = [{"role": "system", "content": system}]
    for said, answer in _DEMOS:
        out.append({"role": "user", "content": f"The words: {said}"})
        out.append({"role": "assistant", "content": json.dumps({"answer": answer})})
    out.append({"role": "user", "content": f"The words: {span}"})
    return out


def talk_spans(reading) -> list[str]:
    """The player's own words of each `talk` act of the reading."""
    return [str(a.get("span") or a.get("says") or "").strip()
            for a in (reading or {}).get("actions") or []
            if isinstance(a, dict) and a.get("act") == "talk"
            and str(a.get("span") or a.get("says") or "").strip()]


def asks_for_news(reading, *, model: str | None = None) -> bool:
    """Whether a talk act of this reading asks what is going on here. False on any failure:
    the turn goes on with the pace as it is."""
    spans = talk_spans(reading)
    if not ENABLED or not spans:
        return False
    from . import client
    from play import modelcfg

    cfg = modelcfg.for_role("interpreter")
    if not cfg.get("model"):
        cfg = modelcfg.for_role("narrator")
    schema = {"type": "object", "required": ["answer"],
              "properties": {"answer": {"type": "string", "enum": list(ANSWERS)}}}
    try:
        reply = client.chat(messages(" ".join(spans)[:400]), model or cfg["model"],
                            cfg["host"], as_json=True, think=False, temperature=0.0,
                            num_predict=20, provider=cfg.get("provider", "ollama"),
                            api_key=cfg.get("api_key", ""), schema=schema)
        return str((reply.json() or {}).get("answer") or "") == NEWS
    except Exception:  # noqa: BLE001 — a garnish of the pace; never costs a turn
        return False
