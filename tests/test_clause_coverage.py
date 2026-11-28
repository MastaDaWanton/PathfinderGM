"""Every clause accounted for, and no undone deed on the page: playtest 2026-11-27.

Her game on 0.6.0 (report-1127, turn-log rows 10 and 20): the reader returned no act for
"…and fling it into the crowd of onlookers" or for "…before going over to Pipen to collect
my earnings", with `dropped: []` both times, and nothing said a clause had gone. The
owner's game that day lost "and say a kiss on the cheek will suffice" the same way. Over
the 95 logged turns of every save in the owner's data the coverage check flags 7, five of
them real drops (her two, two of Jack's, the owner's wait) — measured 2026-11-28.

And twice the page showed a deed the engine never did (class F): "you reach the tavern
and sit at the bar to order an ale and a turkey leg dinner" with nothing sold (row 83),
and "You press the coin into the innkeeper's palm" after the give came back "Purple
Stapler is not carrying the coin for the bed" (rows 149-150).
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gm import deed_reader, interpret
from gm.checks import refused_deed
from rules.engine import Scene
from rules.sheet import load_pc

FLING = ("I swing my arms up in celebratory victory and do a victory lap around the small "
         "area that is cleared of people for the fight. I bend down and dip my fingers in "
         "the blood of my opponent and fling it into the crowd of onlookers.")
# Her row 10's reading, as logged.
FLING_READ = {"question": False, "claims": [], "actions": [
    {"act": "other", "span": "swing my arms up in celebratory victory"},
    {"act": "go", "place": "the small area that is cleared of people for the fight",
     "span": "do a victory lap around the small area that is cleared of people for the fight"},
    {"act": "other", "object": "the blood of my opponent",
     "span": "bend down and dip my fingers in the blood of my opponent"}]}
EARNINGS = "I loot the Orc's belongings before going over to Pipen to collect my earnings."


def _frame(read):
    return json.loads(json.dumps(read)) | {"dropped": []}


def test_the_blood_fling_left_over_is_read_again_and_kept_last():
    """Row 10: three acts, the fling absent. The leftover stretch is the fling alone, read
    once more, and its act goes after the dip, where her words put it (the reply is the
    live gemma-4-12B re-read of 2026-11-28)."""
    assert interpret.uncovered(FLING_READ, FLING) == ["and fling it into the crowd of onlookers"]
    asked = []

    def read(words):
        asked.append(words)
        return {"question": False, "claims": [], "actions": [
            {"span": "fling it into the crowd of onlookers", "commit": "done", "act": "other",
             "object": "it", "target": "the crowd of onlookers"}]}

    frame = interpret.account_for_clauses(_frame(FLING_READ), FLING, read)
    assert asked == ["and fling it into the crowd of onlookers"]
    assert [a["span"] for a in frame["actions"]][-1] == "fling it into the crowd of onlookers"
    assert frame["actions"][-1]["reread"] is True
    assert any("uncovered" in d for d in frame["dropped"]), frame["dropped"]


def test_the_earnings_clause_goes_after_the_loot():
    """Row 20: only the loot was read. The re-read's acts come after it, in order."""
    read0 = {"question": False, "claims": [], "actions": [
        {"act": "loot", "target": "the Orc's belongings", "span": "loot the Orc's belongings"}]}
    frame = interpret.account_for_clauses(_frame(read0), EARNINGS, lambda w: {
        "actions": [{"span": "going over to Pipen", "act": "go", "place": "Pipen"},
                    {"span": "to collect my earnings", "act": "request",
                     "asks_for": "payment", "object": "my earnings"}]})
    assert [a["act"] for a in frame["actions"]] == ["loot", "go", "request"]


def test_a_reread_act_is_held_to_the_leftover_words():
    """A second reading may only add what lies in the words left over: a reply that names
    a span or slot from elsewhere (or a scripted reply repeated) adds nothing."""
    frame = interpret.account_for_clauses(_frame(FLING_READ), FLING,
                                          lambda w: {"actions": FLING_READ["actions"]})
    assert len(frame["actions"]) == 3
    assert any("no deed" in d for d in frame["dropped"])


def test_a_bare_repeat_of_a_read_act_is_not_a_second_deed():
    """'"Where can I purchase a mount?" I call back as I walk away': a bare act already in
    the reading adds nothing. One with a slot of its own stays — Jack's second sentence,
    "Then i tell him if he finds one…", came back `talk, target: him` beside the first."""
    line = "I go to the inn and wave as I walk away."
    read0 = {"actions": [{"act": "go", "place": "the inn", "span": "go to the inn"}]}
    frame = interpret.account_for_clauses(_frame(read0), line, lambda w: {
        "actions": [{"span": "walk away", "act": "go"}]})
    assert [a["act"] for a in frame["actions"]] == ["go"]


def test_a_speech_verb_left_over_is_a_clause_unless_it_frames_a_quotation():
    """The critic pass of 2026-11-28: "and tell him" with no quotation is a deed dropped;
    "and ask" before quoted words an act holds is only their frame (her line 51)."""
    read = {"actions": [{"act": "take", "span": "take the key"}]}
    assert interpret.uncovered(read, "I take the key and tell him.") == ["and tell him"]


def test_acts_merge_repeats_folded_are_covered_by_the_raw_spans():
    """"I make camp and sleep until dawn" is one `rest` after `merge_repeats`, keeping the
    first span; the raw reply's second span covers the rest, so nothing is read again —
    the merge measured on 3 of 19 dev-set misses is not undone."""
    line = "I make camp and sleep until dawn."
    read = {"actions": [{"act": "rest", "time": "until dawn", "span": "make camp"}]}
    assert interpret.uncovered(read, line) == ["and sleep until dawn"]
    assert interpret.uncovered(read, line, also=["sleep until dawn"]) == []


def test_an_act_whose_span_was_not_her_words_asks_nothing():
    """A span the model corrected ("innkeeper" for her "inkeeper") is dropped by `ground`;
    what that act covered is unknown, and its clause read again would be a second give."""
    read = {"actions": [{"act": "give", "object": "the coin for the bed"},
                        {"act": "talk", "span": "ask"}]}
    assert interpret.uncovered(read, "I hand the inkeeper the coin for the bed and ask.") == []


@pytest.mark.parametrize("line,read", [
    ("I loot the body.", {"actions": [{"act": "loot", "span": "loot the body"}]}),
    # Her line 51's leftover "and ask" is the frame of a quotation an act already holds.
    ('"I will take the raised floor." I hand the inkeeper the coin for the bed and ask, '
     '"Where can I purchase a mount?"',
     {"actions": [{"act": "other", "span": "I will take the raised floor"},
                  {"act": "give", "span": "I hand the inkeeper the coin for the bed"},
                  {"act": "talk", "span": "Where can I purchase a mount?"}]}),
    # A question of the game, and a reading of nothing, are never read again.
    ("What time is it?", {"question": True, "actions": []}),
    ("Hmm, I wonder.", {"actions": []}),
])
def test_nothing_left_over_asks_nothing(line, read):
    assert interpret.uncovered(read, line) == []


def test_interpret_reads_the_leftover_with_the_same_reader(monkeypatch):
    """Through `interpret` itself: the first reply drops the fling, the second (asked of
    the leftover words alone) has it."""
    from gm import client

    monkeypatch.setattr(interpret, "REREAD", True)
    replies = [FLING_READ, {"actions": [
        {"span": "fling it into the crowd of onlookers", "act": "other",
         "object": "it", "commit": "done"}]}]
    sent = []

    class _R:
        def __init__(self, p):
            self.text = json.dumps(p)

        def json(self):
            return json.loads(self.text)

    def chat(messages, *a, **k):
        sent.append(messages[-1]["content"])
        return _R(replies[len(sent) - 1])

    monkeypatch.setattr(client, "chat", chat)
    frame = interpret.interpret(FLING, model="stub", host="h")
    assert sent == [FLING, "and fling it into the crowd of onlookers"]
    assert [a["act"] for a in frame["actions"]] == ["other", "go", "other", "other"]


# --- class F: the undone deed on the page ----------------------------------------------------

ALE = "I go to the tavern and sit at the bar. I order an ale and a turkey leg dinner."
ALE_READ = {"actions": [
    {"act": "go", "place": "the tavern", "span": "go to the tavern"},
    {"act": "wait", "place": "the bar", "span": "sit at the bar"},
    {"act": "buy", "object": "an ale and a turkey leg dinner",
     "span": "order an ale and a turkey leg dinner"}],
    "table": [{"act": "go", "ops": []}, {"act": "wait", "ops": []},
              {"act": "buy", "ops": []}]}
# Row 84's fact slot, as written.
ALE_PAGE = ("You walk away from the commoner, leaving the pair behind as you pass the well "
            "where a queue forms for water. Navigating through the market stalls and "
            "awnings in the evening light, you reach the tavern and sit at the bar to order "
            "an ale and a turkey leg dinner.")
COIN = ('"I will take the raised floor." I hand the inkeeper the coin for the bed and ask, '
        '"Where can I purchase a mount?"')
COIN_READ = {"actions": [
    {"act": "other", "object": "the raised floor", "span": "I will take the raised floor"},
    {"act": "give", "target": "the inkeeper", "object": "the coin for the bed",
     "span": "I hand the inkeeper the coin for the bed"},
    {"act": "talk", "says": "Where can I purchase a mount?",
     "span": "Where can I purchase a mount?"}],
    "table": [{"act": "other", "ops": []},
              {"act": "give", "ops": [],
               # Her row 149's words, with the fixture's name (Kesst Vayr) for hers.
               "missing": "Kesst Vayr is not carrying the coin for the bed"},
              {"act": "talk", "ops": ["say"]}]}


def _outcome(op, status="resolved", tell=""):
    return SimpleNamespace(op=op, status=status, tell=tell)


def test_the_undone_deeds_are_the_engines_not_the_words():
    s = Scene()
    s.add(load_pc("fixtures/pc-kesst.json"))
    # Row 83: the travel resolved, nothing was bought.
    assert refused_deed.undone(ALE_READ, ALE, s, [_outcome("travel")]) == [
        ("order an ale and a turkey leg dinner", refused_deed.NOTHING_SOLD)]
    # Bought after all (the counter sold it): nothing undone.
    assert refused_deed.undone(ALE_READ, ALE, s, [_outcome("sell")]) == []
    # Row 149: the give, with the engine's own reason; quoted words are never a deed.
    assert refused_deed.undone(COIN_READ, COIN, s, [_outcome("say")]) == [
        ("I hand the inkeeper the coin for the bed",
         "You are not carrying the coin for the bed.")]


def _ctx(monkeypatch, verdicts, text, reading, line, outcomes):
    monkeypatch.setattr(deed_reader, "ENABLED", True)
    s = Scene()
    s.add(load_pc("fixtures/pc-kesst.json"))

    class _R:
        def __init__(self, p):
            self.text = json.dumps(p)

        def json(self):
            return json.loads(self.text)

    real = deed_reader.read
    monkeypatch.setattr(deed_reader, "read", lambda *a, **k: real(
        *a, **dict(k, chat=lambda *m, **kw: _R(verdicts))))
    return SimpleNamespace(scene=s, text=text, reading=reading, player_text=line,
                           outcomes=tuple(outcomes), reader={"model": "stub", "host": "h"})


def test_the_ale_ordered_with_nothing_sold_is_found_and_cut(monkeypatch):
    ctx = _ctx(monkeypatch, {"d1": {"sentence": "2", "how": "shown"}}, ALE_PAGE, ALE_READ,
               ALE, [_outcome("travel")])
    found = refused_deed.find(ctx)
    assert [f.kind for f in found] == ["refused-deed-shown"]
    assert "order an ale" in found[0].sentences[0]
    assert "did not happen" in found[0].fix_hint
    out, notes = refused_deed.backstop(ctx, ALE_PAGE, found)
    assert "turkey leg" not in out and out.startswith("You walk away"), out
    assert out.endswith(refused_deed.NOTHING_SOLD), out
    assert notes


def test_the_coin_pressed_into_the_palm_gives_way_to_the_engines_reason(monkeypatch):
    page = ('You gesture toward the elevated area and say, "I will take the raised floor." '
            "You press the coin into the innkeeper's palm.")
    ctx = _ctx(monkeypatch, {"d1": {"sentence": "2", "how": "shown"}}, page, COIN_READ, COIN,
               [_outcome("say")])
    found = refused_deed.find(ctx)
    out, _notes = refused_deed.backstop(ctx, page, found)
    assert "press the coin" not in out
    # The reason where the sentence stood, in the player's terms — never the planner's
    # third-person template on the page.
    assert out.endswith("You are not carrying the coin for the bed."), out
    assert "Kesst Vayr is" not in out


def test_a_deed_the_page_does_not_show_is_no_finding(monkeypatch):
    ctx = _ctx(monkeypatch, {"d1": {"sentence": "0", "how": "absent"}}, ALE_PAGE, ALE_READ,
               ALE, [_outcome("travel")])
    assert refused_deed.find(ctx) == []


def test_the_deeds_repair_may_not_write_the_coin_the_engine_refused(monkeypatch):
    """Rows 149-150: asked to write only "I will take the raised floor", the deeds repair
    wrote "You press the coin into the innkeeper's palm" too, for a give the engine had
    answered "not carrying". The passage is now read for the undone deed as well, and one
    that shows it is asked again."""
    from gm import agent as agent_mod
    from gm.agent import GMAgent
    from rules.dice import Dice
    from rules.engine import Engine

    monkeypatch.setattr(deed_reader, "ENABLED", True)
    s = Scene()
    s.add(load_pc("fixtures/pc-kesst.json"))

    class _W:
        name, secret, premise, entities = "Testholme", "", {}, {}
        unwritten, chronology, factions = [], [], []

        def ancestors(self, _):
            return []

    gm = GMAgent(_W(), Engine(s, Dice(seed=3)))
    line = '"I will take the raised floor." I hand the inkeeper the coin for the bed.'
    gm.reading = {"question": False, "claims": [], "actions": COIN_READ["actions"][:2],
                  "table": COIN_READ["table"][:2]}
    monkeypatch.setattr(GMAgent, "polish", lambda self, text, **k: (text, [], []))
    reads = [{"d1": {"sentence": "0", "how": "absent"}},           # the beat: no floor
             {"d1": {"sentence": "1", "how": "shown"}},            # passage 1: floor shown
             {"d1": {"sentence": "2", "how": "shown"}},            # ... and the coin, too
             {"d1": {"sentence": "1", "how": "shown"}},            # passage 2: floor shown
             {"d1": {"sentence": "0", "how": "absent"}}]           # ... and no coin
    passages = ['You nod at the raised floor. "I will take the raised floor." You press the '
                "coin into the innkeeper's palm.",
                'You nod toward the raised floor. "I will take the raised floor."']

    class _R:
        def __init__(self, p):
            self.text, self.seconds, self.model = json.dumps(p), 0.1, "stub"

        def json(self):
            return json.loads(self.text)

    def chat(messages, *a, **k):
        if messages[0]["content"].startswith("You check one passage"):
            return _R(reads.pop(0))
        if "WRITE ONLY THIS, IN THIS ORDER" in messages[1]["content"]:
            return _R({"passage": passages.pop(0)})
        raise RuntimeError("no model in this test")

    monkeypatch.setattr(agent_mod.client, "chat", chat)
    real = deed_reader.read
    monkeypatch.setattr(deed_reader, "read", lambda *a, **k: real(*a, **dict(k, chat=chat)))
    gm.deed_lines = []
    out, repairs, _ = gm._groom("The innkeeper waits behind the counter.", player_input=line,
                                brief="The inn.", earlier=["The inn is quiet."], facts=[],
                                hand_back=False, claims=False,
                                outcomes=[SimpleNamespace(op="narrate_only",
                                                          status="resolved", tell="")])
    assert "press the coin" not in out, out
    assert "raised floor" in out and not reads and not passages, (out, repairs)
