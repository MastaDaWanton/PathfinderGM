"""NPC promises the engine can keep, or honest lines: playtest 2026-11-27 class I, owner card 7
(report-1127 audit, her turns 18, 20, 22 and 69; docs/research/2026-11-28-pt-promises.md)."""
from __future__ import annotations

import json
from types import SimpleNamespace

from gm import beat_verify, planned
from rules import keepers, promises, states
from rules.bestiary import instantiate
from rules.dice import Dice
from rules.engine import Engine, Scene

TOWN = "town1"
ARENA = f"{TOWN}~urban:the-arena"
MARKET = f"{TOWN}~urban:the-market"
GUILD = f"{TOWN}~urban:the-guildhall"


def _town(at=MARKET, hour=12):
    s = Scene(location_id=TOWN)
    s.at = at
    s.clock_minutes = hour * 60
    pc = instantiate("guildhand", scene=s, name="Purple")
    pc.kind = "pc"
    s.add(pc)
    return s, Engine(s, Dice(seed=3)), pc


def _keeper(s, place, name):
    who = instantiate("guildhand", scene=s, name=name)
    who.world_entity_id = keepers.entity_id(place)
    s.add(who)
    s.move(who.ref, place)
    return who


# --- the read ------------------------------------------------------------------------------

def test_the_promise_read_is_two_closed_answers_and_names_the_sentence():
    """Her turn 18: "I can certainly find you an opponent if you're willing to put in the
    work" — the job read answered "none" (no task, place or sum), and nothing else read it.
    The promise read answers the sentence and what it is about, both enums the grammar
    holds; a failed call is None (left standing), never a guess."""
    sent = {}

    def chat(msgs, model, host, **kw):
        sent.update(kw)
        return SimpleNamespace(json=lambda: {"sentence": "1", "about": "a fight"})

    text = ("A champion's path is a bloody one, but I can certainly find you an opponent if "
            "you're willing to put in the work.")
    got = beat_verify.promised_sentence(text, "Pipsen Duskwatch", chat=chat)
    assert got == (text, promises.FIGHT)
    props = sent["schema"]["properties"]
    assert props["about"]["enum"] == list(promises.ABOUTS)
    assert props["sentence"]["enum"] == ["none", "1"]

    def broken(*a, **kw):
        raise RuntimeError("down")

    assert beat_verify.promised_sentence(text, "Pipsen", chat=broken) is None
    none = beat_verify.promised_sentence(
        text, "Pipsen", chat=lambda *a, **k: SimpleNamespace(
            json=lambda: {"sentence": "none", "about": "something else"}))
    assert none == ("", "")


def test_the_read_is_shown_a_service_of_the_moment_that_is_no_promise():
    """A room made up now is not a promise: without a demonstration of it, every
    innkeeper's "I'll have it ready" would be rewritten into a refusal (the paper's
    over-refusal, research note)."""
    seen = []

    def chat(msgs, model, host, **kw):
        seen.extend(msgs)
        return SimpleNamespace(json=lambda: {"sentence": "none", "about": "something else"})

    beat_verify.promised_sentence("Two coppers.", "the ostler", chat=chat)
    answers = [json.loads(m["content"]) for m in seen if m["role"] == "assistant"]
    assert {"sentence": "none", "about": "something else"} in answers
    assert {a["about"] for a in answers if a["sentence"] != "none"} >= {
        promises.FIGHT, promises.PAPERS, promises.WORD}


# --- the rewrite ---------------------------------------------------------------------------

def _rewrite(monkeypatch, first_read, remake, second_read, keeps=None):
    asked = []

    def fake_ask(out, plan, slots, i, written, who, **kw):
        asked.append(kw.get("redo", ""))
        out.calls.append({"key": "reply"})
        return remake, {}

    reads = iter([first_read, second_read])
    monkeypatch.setattr(planned, "_ask", fake_ask)
    out = planned.Planned(text="", slots=[])
    s = {"key": "reply", "speaker": "c2", "speaker_name": "Pipsen", "promises": "Pipsen",
         **({"keeps": keeps} if keeps else {})}
    first = ("'You've a good right hand. I'll see what I can do to find you a worthy "
             "opponent,' Pipsen says.")
    got = planned._promise_kept(out, [], [s], 0, [], ("m", "", "", ""), s, first,
                                lambda who, text: next(reads), final=False, lift=None,
                                core=True)
    return got, out, asked


def test_a_promise_nothing_can_keep_is_written_again_as_an_honest_line(monkeypatch):
    """Her turn 20: "I'll see what I can do to find you a worthy opponent" from a bookmaker
    in a village with no arena. Nothing stages a bout there, so the remake is asked for an
    honest answer that promises nothing later, and nothing is recorded."""
    honest = "'I've no bout to give you tonight. Come back another day,' Pipsen says."
    got, out, asked = _rewrite(monkeypatch,
                               ("I'll see what I can do to find you a worthy opponent,",
                                promises.FIGHT), honest, ("", ""))
    assert got == honest
    assert "promise nothing they would do later" in asked[0]
    assert not out.promised


def test_a_fight_from_somebody_who_stages_bouts_is_kept_with_the_engines_terms(monkeypatch):
    """Owner card 7: "I'll find you a fight" becomes a recorded engagement with a time and
    place. The remake is given the engine's terms, and once it stands they are handed out
    to be recorded."""
    terms = {"about": promises.FIGHT, "said": "Pipsen will come and find Purple at 3 o'clock "
             "today, with a bout for them at the arena.", "minute": 900}
    kept = "'Three o'clock, at the arena. I'll come and get you,' Pipsen says."
    got, out, asked = _rewrite(monkeypatch, ("I'll see what I can do", promises.FIGHT), kept,
                               ("I'll come and get you.", promises.FIGHT), keeps=terms)
    assert got == kept and terms["said"] in asked[0]
    assert out.promised == [{"ref": "c2", "terms": terms}]


def test_a_promise_made_twice_loses_its_sentence(monkeypatch):
    # The sentence as the read hands it back: the reply's own, split by `_sentences`.
    first_read = ("I'll see what I can do to find you a worthy opponent,' Pipsen says.",
                  promises.FIGHT)
    got, out, _asked = _rewrite(monkeypatch, first_read, "'I'll ask around,' Pipsen says.",
                                ("I'll ask around.", promises.WORD))
    assert "worthy opponent" not in got and "good right hand" in got
    assert any("cut" in n for n in out.notes) and not out.promised


def test_work_is_left_to_the_job_read(monkeypatch):
    """One line is never rewritten by two doors: a promise of work is `_no_job_made_up`'s."""
    asked = []
    monkeypatch.setattr(planned, "_ask", lambda *a, **k: asked.append(1))
    out = planned.Planned(text="", slots=[])
    s = {"key": "reply", "speaker": "c2", "speaker_name": "the clerk", "promises": "the clerk"}
    got = planned._promise_kept(out, [], [s], 0, [], ("m", "", "", ""), s, "'Work, yes.'",
                                lambda who, t: ("Work, yes.", promises.WORK), final=False,
                                lift=None, core=True)
    assert got == "'Work, yes.'" and not asked


# --- the engagement ------------------------------------------------------------------------

def test_a_bookmaker_with_no_pit_has_nothing_to_keep():
    """Her Pipsen stood at Vormoor's market, which stages no bouts: no terms, so an honest
    line (the pit-fights lane widens `arena.bout_place`, and with it this)."""
    s, e, pc = _town()
    pipsen = _keeper(s, MARKET, "Pipsen")
    assert promises.terms_for(e, pipsen, promises.FIGHT) is None
    reply_keys = planned._promise_keys(e, pipsen.ref, pipsen.name)
    assert reply_keys == {"promises": "Pipsen"}


def test_the_master_of_the_games_promises_an_hour_the_house_is_open_and_comes_then():
    """The whole engagement on the engine: terms an hour or more off in the arena's hours,
    held as `bond.promised` on the master (law 2), and when the clock reaches it with the
    player in town, the master comes to find them and says where the bout is (law 3)."""
    s, e, pc = _town(hour=12)
    master = _keeper(s, ARENA, "the master of the games")
    terms = promises.terms_for(e, master, promises.FIGHT)
    assert terms and terms["minute"] >= 13 * 60 and terms["at"] == ARENA
    assert keepers.open_now(ARENA, terms["minute"], ())
    assert terms["said"].startswith("The master of the games will come and find Purple")

    told = promises.promise(e, master.ref, terms)
    assert told.tell == terms["said"] and master.has_state(states.PROMISED)

    assert promises.settle(e) == []                      # not yet
    s.clock_minutes = terms["minute"]
    kept = promises.settle(e)
    assert len(kept) == 1 and "comes to find Purple, as promised" in kept[0].tell
    assert "bout for Purple" in kept[0].tell
    # Their coming is recorded as a coming, so the page's presence read lets it stand.
    assert {"kind": "arrives", "ref": master.ref, "at": s.at,
            "origin": f"promise:{master.ref}"} in kept[0].effects
    assert master.at == s.at and not master.has_state(states.PROMISED)
    # And they are still there for the player to answer once the batch settles people:
    # a keeper away from their counter is otherwise sent straight back to it.
    e.settle_people()
    assert master.at == s.at


def test_the_one_who_promised_knows_it_and_keeps_it_where_they_stand():
    """Their later replies are read against the promise (`known_to`, `_knowledge_kept`);
    with the player already beside them when it falls due, they turn to them."""
    s, e, pc = _town(at=ARENA, hour=12)
    master = _keeper(s, ARENA, "the master of the games")
    terms = promises.terms_for(e, master, promises.FIGHT)
    promises.promise(e, master.ref, terms)
    assert any("promised to come and find the player" in k
               for k in planned.known_to(e, master.ref))
    s.clock_minutes = terms["minute"] + 5
    kept = promises.settle(e)
    assert len(kept) == 1 and "turns to Purple, as promised" in kept[0].tell


def test_a_promise_lapses_a_day_after_with_the_player_away():
    s, e, pc = _town(hour=12)
    master = _keeper(s, ARENA, "the master of the games")
    terms = promises.terms_for(e, master, promises.FIGHT)
    promises.promise(e, master.ref, terms)
    s.location_id = "town2"                               # gone to another town
    s.clock_minutes = terms["minute"] + 60
    assert promises.settle(e) == [] and master.has_state(states.PROMISED)
    s.clock_minutes = terms["minute"] + promises.DAY + 1
    assert promises.settle(e) == [] and not master.has_state(states.PROMISED)


def test_a_bout_already_staged_today_puts_the_promise_on_another_day():
    s, e, pc = _town(hour=12)
    master = _keeper(s, ARENA, "the master of the games")
    s.rewarded[f"bout|{ARENA}"] = 0
    terms = promises.terms_for(e, master, promises.FIGHT)
    assert terms["minute"] // promises.DAY == 1


# --- registering ---------------------------------------------------------------------------

def test_the_guild_clerk_knows_standing_is_the_work_and_no_papers():
    """Her turn 69: "I want to register to be an adventurer" — "I can process your papers if
    you have the necessary credentials". No roll or papers exist; the guild's week of work
    does (`jobs.HIRES`). The clerk knows it as a fact, so an invented register clashes with
    what they know and is asked again (`_knowledge_kept`)."""
    s, e, pc = _town(at=GUILD)
    clerk = _keeper(s, GUILD, "the clerk of the guild")
    known = planned.known_to(e, clerk.ref)
    line = next(k for k in known if "no roll, register, papers" in k)
    assert "guard" in line and "offered the work" in line
