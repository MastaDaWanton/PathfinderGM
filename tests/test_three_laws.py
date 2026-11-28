"""The three laws of docs/states-effects-tells.md, enforced by grep rather than memory.

This repo's own finding, measured on its GM: prompt rules fail and keep failing;
mechanical detection holds. A design contract that lives only in prose is a prompt
rule — for the next contributor and for the next model session alike — so every claim
of the contract that CAN be checked by code is checked here. Each test's docstring
names the incident that earned it. The judgment-shaped half of the contract lives in
.claude/skills/states-effects-tells/SKILL.md, and the last test here keeps that file
from rotting: every path and symbol the skill names must still resolve.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

# --- law 1: one vocabulary ------------------------------------------------------------


def test_every_condition_is_in_the_tag_vocabulary():
    """Stage 1's whole point: a petrified actor was lootable by one hand-rolled test
    and alive by another, because each question matched strings. The unknown-key
    fallback self-tags under `condition.<key>` — which keeps homebrew playing but
    would silently drop a SHIPPED condition out of `state.down` and its family. So
    every key the condition table ships must have a real entry in the vocabulary."""
    from rules.states import TAGS
    from rules.tables import CONDITIONS

    missing = set(CONDITIONS) - set(TAGS)
    assert not missing, (
        f"conditions with no tag entry (they would self-tag and vanish from every "
        f"state.* family question): {sorted(missing)}")


def test_the_vocabulary_is_the_only_authority_on_acting():
    """The condition rows carried a `can_act` boolean and the tag tree carried
    `state.unable`, both hand-written, and nothing compared them. Measured across the 31
    shipped conditions they disagreed on three — `fascinated` (tagged unable, flagged
    able), `helpless` (flagged unable, untagged) and `nauseated` (flagged unable, and
    wrongly: 1e allows it "a single move action per turn" and the flag refused the move).

    Consumers then read whichever of the two they had heard of, which is how a maneuver
    came to succeed without a roll against a target that was merely distracted.

    A flag is also the wrong shape for the question: it answers "can this creature act?"
    with one bit, and 1e's incapacities are not all total. What a state stops is stated
    in `states.BLOCKS`, per op.
    """
    from rules.tables import CONDITIONS

    flagged = sorted(k for k, v in CONDITIONS.items() if "can_act" in v)
    assert not flagged, (
        f"condition rows carrying a second answer to 'can this creature act': "
        f"{flagged}. What a state stops belongs in rules/states.py BLOCKS, where one "
        f"function answers for the turn gate, the intent guard and the sheet alike.")


def test_being_unable_to_act_is_not_the_same_as_being_out_of_the_fight():
    """Three questions, and the app answered them with two predicates. `Scene.conscious`
    opened with `not a.can_act()` while all five of its callers wanted "still in the
    fight" — so a stunned enemy, who takes no turn and is very much still fighting,
    counted as a side no longer standing: the encounter ended and the XP settled with
    them upright in front of the player.

    The third question — 1e's "immobilized, unconscious, or otherwise incapacitated",
    which makes a combat maneuver succeed with no roll — had no owner at all. The
    condition rows carried `helpless: True` on five rows and NOTHING read it, so
    `_resolve_maneuver` borrowed can-act and auto-grappled the dazed and the cowering.
    """
    from rules.sheet import from_dict
    from rules.tables import CONDITIONS

    def actor():
        return from_dict({"name": "Probe", "kind": "npc", "hp": 20, "hp_max": 20,
                          "abilities": {k: 12 for k in ("str", "dex", "con",
                                                        "int", "wis", "cha")}},
                         ref="c1")

    for key in sorted(CONDITIONS):
        a = actor()
        a.add_condition(key, source="probe")
        if a.is_helpless:
            assert not a.can_act(), f"{key} is helpless but may act"
        if a.is_down:
            assert not a.can_act(), f"{key} is out of the fight but may act"

    # The three that separate the questions, named rather than derived.
    stunned, fascinated = actor(), actor()
    stunned.add_condition("stunned", source="probe")
    fascinated.add_condition("fascinated", source="probe")
    for a, key in ((stunned, "stunned"), (fascinated, "fascinated")):
        assert not a.can_act(), f"{key} should take no turn"
        assert not a.is_down, f"{key} is not out of the fight"
        assert not a.is_helpless, f"{key} must not be auto-grappled without a roll"

    nauseated = actor()
    nauseated.add_condition("nauseated", source="probe")
    assert nauseated.can_act(), "1e gives the nauseated a single move action"
    assert nauseated.blocking_key("attack") == "nauseated"
    assert nauseated.blocking_key("move") == ""


def test_a_state_that_only_a_document_declares_still_stops_actions():
    """`states.stops` promises a document may declare `state.unable.*` and be obeyed
    without a row in the condition table. It was half true: `has_state` saw such an
    effect and `can_act` did not, because the predicate returned the effect's KEY and a
    document-declared state need not have one — so an empty string read as "nothing
    stops you". Found by review, under a green suite, because nothing the app builds
    today lacks a key.
    """
    from rules.activeeffect import ActiveEffect
    from rules.sheet import from_dict

    a = from_dict({"name": "Probe", "kind": "npc", "hp": 20, "hp_max": 20,
                   "abilities": {k: 12 for k in ("str", "dex", "con",
                                                 "int", "wis", "cha")}}, ref="c1")
    a.effects.append(ActiveEffect(name="hexed", kind="condition", key="",
                                  tags=("state.unable.hexed",)))
    assert a.has_state("state.unable")
    assert not a.can_act(), "the vocabulary said no and can_act said yes"
    assert a.blocking_condition() == "hexed", "and the refusal has to name something"


def test_a_vocabulary_addition_reaches_campaigns_already_on_disk():
    """Tags are written into the save, so the vocabulary and a saved condition are two
    copies of one fact — the shape law 1 exists to prevent, hiding in the persistence
    layer. Every test builds its actors fresh, so nothing would ever notice: a `helpless`
    prisoner saved before the vocabulary called them `state.unable` would keep the old
    answer for the life of the campaign.

    Adding is the half that is safe to do. Rebuilding the owned namespaces outright —
    which is the only way to RETIRE an answer — was tried and reverted: an ability
    document appends its own tags in any namespace, so the rebuild deleted them.
    Measured, a grant of `state.unable.trance` blocked actions in session and stopped
    blocking after a restart, and a homebrew condition declaring `recovery.rest` was
    cleared by a night's sleep until the campaign was reloaded. Carrying a stale tag is
    the lesser failure; the greater one is a document whose declaration evaporates on
    the next load, which is precisely what stage 3 and stage 5c promised documents.

    The cost, stated rather than hidden: nothing can withdraw a tag from a condition
    already on disk. Doing that safely needs a document's own tags recorded separately
    from the vocabulary's, which is a save-shape change and not this stage's.
    """
    from rules.activeeffect import from_dict as effect_from_dict
    from rules.states import tags_for

    got = effect_from_dict({
        "kind": "condition", "key": "fascinated", "name": "Fascinated",
        "tags": ["state.unable.fascinated",       # what the save happened to carry
                 "document.own.flourish"]})       # an ability document's own

    assert set(got.tags) >= set(tags_for("fascinated")), (
        "a vocabulary entry added since the save was written did not reach it")
    assert "document.own.flourish" in got.tags, (
        "a document's own tag was destroyed on load")

    # And the same for a tag a document declares INSIDE a namespace the vocabulary
    # uses — the case that made the rebuild untenable.
    doc = effect_from_dict({
        "kind": "condition", "key": "blood rage", "name": "Blood Rage",
        "tags": ["buff.stance.blood-rage", "state.unable.trance",
                 "recovery.rest"]})
    assert "state.unable.trance" in doc.tags and "recovery.rest" in doc.tags, (
        "a document's declared state survived in session and vanished on reload")


# The condition names the four ending-sites each carried before `recovery.*` existed,
# quoted verbatim so the tags can be checked against what they replaced rather than
# against themselves. Copies drift: travel forgot `stable`, and only resurrection was
# ever entitled to remove `dead`.
_WAS_HAND_WRITTEN = {
    # `broken` joined 2026-10-01, deliberately: the owner's house rule for a construct at
    # 0 to -10, which a repair that lifts it above 0 ends through this same sweep.
    "recovery.hit-points": ("dying", "stable", "unconscious", "disabled", "broken"),
    "recovery.rest": ("prone", "flat-footed", "shaken", "frightened", "panicked",
                      "dazzled", "entangled", "grappled", "pinned", "staggered",
                      "sickened", "nauseated", "dazed", "cowering", "fascinated"),
}


def test_the_recovery_families_hold_exactly_the_lists_they_replaced():
    """Four sites named the same four conditions between them — `_op_heal`,
    `Actor.rest`, `downed.resolve` and `views.resurrect` — and `Actor.rest` named
    fifteen more. Nineteen literals in one function, and nothing tied any copy to any
    other.

    The families are checked against the lists rather than against themselves, because a
    tag that silently gains or loses a member is the same defect in a new place. And a
    family that grows is how the dangerous version of this arrives: `state.unable`
    contains `dead`, so a `rest()` that swept a `state.*` family would raise a corpse.
    """
    from rules.states import TAGS

    for family, was in _WAS_HAND_WRITTEN.items():
        now = {k for k, tags in TAGS.items() if family in tags}
        assert now == set(was), (
            f"{family} no longer holds the list it replaced. "
            f"gained {sorted(now - set(was))}, lost {sorted(set(was) - now)}")

    assert "dead" not in {k for k, t in TAGS.items() if "recovery.hit-points" in t}, (
        "cure light wounds would raise the dead: resurrection is the only caller "
        "entitled to remove `dead`, which is why it names the key itself")


# Literal condition keys still named in app code, with why each file is entitled to
# them. A ceiling per file rather than a total, because a total cannot tell a site being
# REMOVED from one being MOVED — the same reason `_CLOCK_SITES` is a list of exemptions
# somebody had to write rather than a number.
#
# What is left is almost entirely category (a): the engine's own mechanical writers. 1e
# says a character below 0 hit points is unconscious and dying, and the code that writes
# that has to name those conditions — widening any of these guards to a family is how a
# creature becomes unkillable, because a dying actor would never cross into dead.
_LITERAL_KEY_SITES = {
    # 35, not 34, since 2026-09-06: ferocity writes `staggered` from apply_hp_state —
    # the same ladder, one more rung. The question beside it is a tag query.
    # 36 since 2026-09-27: apply_nonlethal_state lifts the knockout it wrote when the
    # nonlethal heals back to exactly the hit points (staggered, awake) — the writer
    # undoing its own write, found when nonlethal first healed by the hour.
    # 30 since 2026-11-08: Constitution 0 writes `dead` through `die()` instead of its
    # own pair of lines, and bleed_out's dying-to-stable pair moved into `stabilise`.
    "rules/sheet.py": (30,"apply_hp_state, apply_nonlethal_state, stabilise, the "
                           "ability-zero states and rest's exhausted-to-fatigued "
                           "downgrade — the writers of the 1e ladders themselves; "
                           "rest asks state.impaired.* since 2026-10-27"),
    # 7 since 2026-11-08: the off-screen dying resolution rolls `bleed_out` and asks
    # the vocabulary, instead of writing its own dying/stable rungs on a d100.
    "rules/engine.py": (7, "dying asked by the round's own rules, flat-footed and "
                           "stunned as combat rules, grappled as a maneuver result, and "
                           "dead as 'this square holds a corpse'"),
    "play/downed.py": (6, "the four rungs of the hit-point ladder, read where "
                          "apply_hp_state wrote them; the fifth rung asks the "
                          "vocabulary"),
    # Same four since 2026-10-05, different ones: the questions ask the vocabulary now
    # and the writers are the sleep ladder's (fatigued off, exhausted on, fatigued on,
    # and the collapse into sleep as `unconscious`).
    "rules/survival.py": (4, "the fatigue ladder: going without sleep escalates "
                             "fatigued to exhausted to asleep where they fall"),
    # rules/firstaid.py left the list 2026-11-08: first aid writes its rung through
    # `Actor.stabilise`, the one writer `bleed_out` and healing share.
    "play/views.py": (3, "resurrection naming `dead` (the only caller entitled to "
                         "remove it), the life-debt it charges for, and the stance "
                         "toggle whose key comes from a class document"),
    # 2026-11-22 (round 2, body skills): a fall, a failed jump, a lost footing and a
    # throw from the saddle all write the one condition the book names, through `_prone`.
    "rules/bodyskills.py": (1, "prone, the book's word for every way a body falls"),
    # Feat loop b5-maneuver: Fury's Snare writes the condition its text names, "Your
    # tripped target gains the entangled condition".
    "rules/maneuver_feats.py": (1, "entangled, the condition Fury's Snare's text names"),
}


def test_no_new_site_matches_a_condition_by_name():
    """Law 1 in the form that can be checked: systems ask the vocabulary, they do not
    match strings. Measured before this stage, by AST census over the app: 107 literal
    condition-key mentions against 12 tag queries — and ten of those twelve asked the
    same single query, so nine of the eleven tag families rules/states.py ships had no
    readers at all.

    The drift that bought: `play/downed.py` reported seven conditions that cannot act as
    fit for a turn, `gm/watcher.py` missed five of the six `state.down` members, and
    four sites carried the same four condition names between them and had already
    disagreed about which four.

    A ceiling per file, and it may only fall. The remainder is the engine writing the
    conditions 1e names — those must stay literal, because widening a death guard to a
    family means a dying actor never crosses into dead.
    """
    calls = {"has_condition", "add_condition", "remove_condition"}
    found: dict[str, int] = {}
    for folder in ("rules", "play", "gm", "world", "tools"):
        for path in sorted(Path(folder).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            hits = sum(
                1 for node in ast.walk(tree)
                if isinstance(node, ast.Call) and node.args
                and (node.func.attr if isinstance(node.func, ast.Attribute)
                     else getattr(node.func, "id", "")) in calls
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str))
            if hits:
                found[path.as_posix()] = hits

    unlisted = {k: v for k, v in found.items() if k not in _LITERAL_KEY_SITES}
    assert not unlisted, (
        f"a new system is matching conditions by name: {unlisted}. Ask the vocabulary "
        f"— has_state('state.down'), clear_states('recovery.rest') — so the next state "
        f"anyone adds participates without editing this file.")

    for path, (ceiling, why) in _LITERAL_KEY_SITES.items():
        hits = found.get(path, 0)
        assert hits <= ceiling, (
            f"{path} names {hits} literal condition keys against a ceiling of "
            f"{ceiling} ({why}).")
        assert hits >= ceiling - 1, (
            f"{path} is down to {hits} — lower the ceiling in _LITERAL_KEY_SITES to "
            f"{hits} so the ratchet keeps its grip.")


# --- law 2: one applicator, one ticker ------------------------------------------------


# Every place in the app that counts a clock down, and the stage that folds it into
# the one ticker. An allowlist rather than a count, because a count cannot tell a site
# being REMOVED from one being MOVED: stage 4c could fold the compulsion clock in and
# introduce another elsewhere, and a count would not notice. Each line is an exemption
# somebody had to write, and deleting one is that stage's own proof.
_CLOCK_SITES = {
    "rules/sheet.py": "tick_effects — the one actor ticker, and the destination",
    # The scene's own ticker, and its destination — the same standing rules/sheet.py
    # has for the actor's. Wards and manifestations had an expiry loop each, three
    # lines apart, disagreeing about teardown and about whether an ending was worth
    # mentioning; `Scene.tick_effects` is now the one, with `_end_standing` as the one
    # door out.
    "rules/engine.py": "Scene.tick_effects — the one scene ticker, and the destination",
    "rules/guards.py": "stage 4c: a guard's uses_left is a charge, not a clock",
}


def test_every_clock_that_counts_down_is_accounted_for():
    """Before stage 2, `tick_conditions` held one expiry loop per mechanism — three
    copies of the same six lines — and a mechanism added without a fourth loop was one
    that never wore off. The actor has one ticker now; the app still has five clocks.

    The first version of this test read two files and concluded the law held. It could
    see one of the five, which is worse than not testing it at all: three of the four
    it could not see tick only inside an encounter, so a compulsion applied out of a
    fight lasts until the next fight starts."""
    # Both shapes. `x_left -= n` is the obvious one; `x_left = max(0, x_left - n)` is
    # how `tick_pools` writes a cooldown, so the first version of this test could not
    # see the fifth clock at all — it measured four of five and reported the law upheld.
    pattern = re.compile(r"\b\w+_left\s*-=|\b(\w+_left)\s*=.*\1\s*-")
    found: dict[str, list[int]] = {}
    for path in sorted(Path(".").glob("*/*.py")):
        if path.parts[0] not in ("rules", "play", "gm", "world"):
            continue
        # Code, not prose: a comment quoting `rounds_left -= rounds` to explain why a
        # bound exists is documentation, and counting it as a clock made this test fail
        # on its own explanation.
        source = re.sub(r'"""(?:.|\n)*?"""', "", path.read_text(encoding="utf-8"))
        for n, line in enumerate(source.splitlines(), 1):
            if pattern.search(re.sub(r"#.*$", "", line)):
                found.setdefault(path.as_posix(), []).append(n)
    unlisted = {k: found[k] for k in sorted(set(found) - set(_CLOCK_SITES))}
    assert not unlisted, (
        f"a clock counts down outside the one ticker and outside the allowlist: "
        f"{unlisted}. Model it as an ActiveEffect, or add it to _CLOCK_SITES naming "
        f"the stage that will fold it in.")
    gone = set(_CLOCK_SITES) - set(found) - {"rules/sheet.py", "rules/engine.py"}
    assert not gone, (
        f"these clocks are folded in — delete them from _CLOCK_SITES: {sorted(gone)}")


def test_no_fourth_store_grows_back_on_the_actor():
    """Conditions, buffs, temporary hit points and coatings were four separately
    maintained lists before stage 2; `effects` is the one store and the four are
    read-only views. A new dataclass field on Actor holding timed records would be
    the fifth mechanism growing back. Every field whose type mentions the timed
    record classes must be the one store."""
    tree = ast.parse(Path("rules/sheet.py").read_text(encoding="utf-8"))
    actor = next(n for n in ast.walk(tree)
                 if isinstance(n, ast.ClassDef) and n.name == "Actor")
    timed = ("ActiveEffect", "Condition", "Buff", "TempPool")
    offenders = [
        s.target.id for s in actor.body
        if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
        and any(t in ast.dump(s.annotation) for t in timed)
    ]
    assert offenders == ["effects"], (
        f"Actor grew a parallel timed store beside `effects`: {offenders}. "
        f"Model it as an ActiveEffect kind instead.")


def test_the_condition_views_are_never_assigned():
    """The one applicator is bypassed the moment somebody assigns a filtered list to
    a view. Found live: a test cleanup wrote `pc.conditions = [...]` — the last
    place anything edited a condition behind the engine's back — and it silently
    did nothing once conditions became a property. Nothing in the app may assign
    to the view names; the store is edited through apply_effect and the shims."""
    # Assignment AND the mutating methods, across every view: `.append` on a view
    # builds a list, mutates it and throws it away, which is how a DR granted in a
    # test silently did nothing until the suite caught it.
    views = "conditions|buffs|temp_pools|immunities|resistances|vulnerabilities|reductions"
    pattern = re.compile(
        rf"\.({views})\s*(?:=[^=]|\.append|\.remove|\.extend|\.pop|\.clear)")
    offenders = []
    for path in Path(".").glob("*/*.py"):
        if path.parts[0] not in ("rules", "gm", "play", "tools", "world"):
            continue
        # survival.Toll carries its own `conditions` — a list of condition NAMES a
        # hardship inflicts, not the Actor view — and is allowed to assign it.
        if path.name == "survival.py":
            continue
        # sheet.py implements the views; an implementation may touch what it implements.
        if path.name == "sheet.py":
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line) and "self.effects" not in line:
                offenders.append(f"{path}:{n}: {line.strip()}")
    assert not offenders, (
        "assignment to a read-only effect view (use apply_effect / remove_effects "
        "/ the shims):\n" + "\n".join(offenders))


# What an author may aim a bonus at, and how the sheet is asked for the number it
# ought to move. The vocabulary is the promise; this table is whether it is kept.
_REACHES = {
    ("combat_mod", "attack"): lambda a: sum(m.value for m in a.attack_modifiers()),
    ("combat_mod", "damage"): lambda a: sum(m.value for m in a.damage_modifiers()),
    ("combat_mod", "ac"): lambda a: a.ac(),
    ("combat_mod", "cmb"): lambda a: sum(m.value for m in a.cmb_modifiers()),
    ("combat_mod", "cmd"): lambda a: a.cmd(),
    ("combat_mod", "initiative"):
        lambda a: sum(m.value for m in a.initiative_modifiers()),
    ("save_mod", "fort"): lambda a: sum(m.value for m in a.save_modifiers("fort")),
    ("save_mod", "ref"): lambda a: sum(m.value for m in a.save_modifiers("ref")),
    ("save_mod", "will"): lambda a: sum(m.value for m in a.save_modifiers("will")),
    ("combat_mod", "touch_ac"): lambda a: a.touch_ac(),
    # Stage 8: Toughness's channel, symmetric with set_hp_max so a printed total
    # round-trips; a buff aimed here moves the maximum like any other.
    ("combat_mod", "hp_max"): lambda a: a.hp_max,
    ("skill_mod", "stealth"):
        lambda a: sum(m.value for m in a.skill_modifiers("stealth")),
    ("speed", "land"): lambda a: a.speed_feet,
    # Lane C built the roll to overcome it (the cast path's caster level check) and
    # lane C2 the read of an authored bonus aimed here (`spell_resistance_rating`,
    # best one applies): it left the inert list below on 2026-10-06.
    ("combat_mod", "spell_resistance"): lambda a: a.spell_resistance_rating()[0],
    # 2026-10-09, the feat sweep: a plain ability check, the concentration check and the
    # spell's save DC, each built through the funnel for the first time — survival's
    # Constitution checks were a bare `Modifier(con)` and no concentration check existed,
    # which is why the owner's sheet called Endurance and Combat Casting "not computed".
    **{("combat_mod", f"{ab}_check"):
       (lambda a, ab=ab: sum(m.value for m in a.ability_check_modifiers(ab)))
       for ab in ("str", "dex", "con", "int", "wis", "cha")},
    ("combat_mod", "concentration"):
        lambda a: sum(m.value for m in a.concentration_modifiers()),
    ("combat_mod", "spell_dc"): lambda a: _spell_dc(a),
    # Lane D, 2026-11-22: the attack-shape feats' targets, each read by one sheet reader.
    ("combat_mod", "bab"): lambda a: sum(m.value for m in a.attack_modifiers()),
    ("combat_mod", "extra_attacks"): lambda a: len(a.attack_sequence()),
    ("combat_mod", "off_hand_attacks"):
        lambda a: len(a.attack_sequence(full_attack=True)),
    ("combat_mod", "weapon_dice"): lambda a: a.weapon_dice(),
    ("combat_mod", "crit_confirm"): lambda a: sum(m.value for m in a.confirm_modifiers()),
    ("combat_mod", "ac_moving"): lambda a: a.ac(provoked_by="movement"),
    # Feat loop b2-styles: the DEFENDER's term on a confirmation against them (Snapping
    # Turtle Shell), read by the attack op's confirm stage off this funnel call.
    ("combat_mod", "crit_confirm_against"):
        lambda a: sum(m.value for m in a._buff_mods("combat_mod", "crit_confirm_against")),
    # Feat loop b1, 2026-11-22: the caster level a spell is cast at (Spell
    # Specialization), read by `casting.spell_caster_level` with the spell's context.
    ("combat_mod", "spell_cl"): lambda a: _spell_cl(a),
    # And a caster level CHECK (the scroll above one's level, spell resistance).
    ("combat_mod", "caster_level"):
        lambda a: sum(m.value for m in a.caster_level_check_modifiers()),
    # Feat loop b2: melee reach in feet (`reactions.reach_with`: Lunge, Combat Patrol),
    # and what offsets a charge's -2 AC (`Engine._stance_terms`, Charge of the Righteous).
    ("combat_mod", "reach"): lambda a: _reach(a),
    ("combat_mod", "charge_ac"): lambda a: sum(m.value for m in a._buff_mods(
        "combat_mod", "charge_ac", a._roll_context(None, charge=True))),
    # Feat loop b2: the Strength carrying capacity is figured from (Cut Your Losses).
    ("combat_mod", "carry_str"): lambda a: _carry_str(a),
    # Feat loop b3: damage a critical never multiplies (Raging Brutality), read by the
    # attack's damage stage off this funnel call (`feat_events.damage_terms`).
    ("combat_mod", "damage_unmultiplied"):
        lambda a: sum(m.value for m in a._buff_mods("combat_mod", "damage_unmultiplied")),
    # Feat loop b3: an animal companion's effective druid level (Boon Companion), read by
    # `animal_companion.effective_level` with an offset that leaves room under the cap.
    ("combat_mod", "companion_level"): lambda a: _companion_level(a),
    # Feat loop b4-maneuver: skill ranks a feat adds (Human Spirit), read by
    # `leveling.skill_ranks` into the total a character may place.
    ("combat_mod", "skill_ranks"): lambda a: _skill_ranks(a),
    ("combat_mod", "wild_empathy"): lambda a: _wild_empathy(a),
    # Feat loop b4-other: a term's DR/— (Body Mastery), the night's healing doubled
    # (Attuned to the Wild) and the hit points added to a rest or a cure (Fast Healer).
    ("combat_mod", "dr"): lambda a: getattr(a.damage_reduction("slashing"), "amount", 0),
    ("combat_mod", "natural_healing"): lambda a: _natural_healing(a),
    ("combat_mod", "healing_extra"): lambda a: a.healing_extra(),
    ("combat_mod", "difficult_ft"): lambda a: _easy_ft(a),
    # Feat loop b5-other: a world-class bench's check (Brewmaster at the alchemist's).
    ("combat_mod", "bench_check"): lambda a: _bench_check(a),
}


def _bench_check(a) -> int:
    from rules import tradecraft

    return sum(t["value"] for t in tradecraft.bench_check_terms(
        a, 1, track="alchemist", name="Alchemist", ability="int"))


def _wild_empathy(a) -> int:
    from rules import animals

    return sum(m.value for m in animals.empathy_mods(a))


def _skill_ranks(a) -> int:
    from rules import leveling

    return leveling.skill_ranks(a)["total"]


def _easy_ft(a) -> int:
    from rules.engine import Engine

    return Engine._easy_ft(a)


def _natural_healing(a) -> int:
    a.hp = 0
    return a.rest("night")["healed"]


def _companion_level(a) -> int:
    from rules import animal_companion

    a.level = 20
    return animal_companion.effective_level(a, -10)


def _reach(a) -> int:
    from rules import reactions

    return reactions.reach_with(a, None)[0]


def _carry_str(a) -> int:
    from rules import gear

    got = gear.load(a)
    return got["str"] + got["str_bonus"]


def _spell_cl(a) -> int:
    from rules import casting, spells

    a.char_class, a.level = "wizard", 5          # the probe casts, as a wizard 5
    return casting.spell_caster_level(a, spells.get("magic-missile"))


def _spell_dc(a) -> int:
    from rules import casting, spells

    return casting.save_dc(a, 1, spells.get("magic-missile"))

# Authorable and inert. Each names the stage that closes it. The list may only get
# shorter: a target that starts working fails the second test below until its line is
# deleted, which is how a ratchet tightens itself rather than asking to be tightened.
_UNREACHED = {
    # touch_ac left this list in stage 2: it reads the typed channels now and drops
    # the three a touch attack ignores, rather than subtracting armour-table numbers
    # from a finished total.
}


def _probe():
    from rules.sheet import from_dict

    return from_dict({"name": "probe", "kind": "npc", "hp": 20, "hp_max": 20,
                      "ranks": {"stealth": 1},
                      "abilities": {k: 12 for k in
                                    ("str", "dex", "con", "int", "wis", "cha")}})


def test_every_authorable_target_reaches_the_number_it_names():
    """The +damage gap hid for months: a `combat_mod` aimed at damage was authored,
    validated, saved and rendered on a card — and absent from every damage roll.
    Writing the first version of this test found the identical gap on cmb and cmd.

    That first version asserted each builder's source text CONTAINED `_buff_mods`,
    which is a false positive by construction: `initiative_modifiers` contains the
    call and passes, while deafened's -4 still never arrives because
    `_condition_mods("initiative")` is never read. The presence of a call is not the
    delivery of a number, so this authors a real bonus and reads the real total."""
    for (kind, target), read in sorted(_REACHES.items()):
        # Speed is measured in whole five-foot squares, so a +3 probe would round
        # away and read as "moves nothing" on a channel that works perfectly.
        step = 10 if kind == "speed" else 3
        a = _probe()
        before = read(a)
        a.add_buff(kind, target, step, source="probe")
        assert read(a) == before + step, (
            f"an authored {kind} aimed at {target!r} moves nothing — it can be "
            f"written in the editor, saved and shown, and no roll will ever feel it")


def test_the_inert_targets_are_only_the_ones_we_know_about():
    """The other half of the ratchet. A target the editor offers that moves no number
    is a promise the vocabulary makes and the engine breaks; carrying the list is
    honest, discovering it in play is not. Measured: three of the nine combat targets
    are inert, and every one of them is stage 2's to close."""
    from rules.effectspec import VOCAB

    declared = {o["id"] for o in VOCAB["combat_target"]}
    covered = {t for (k, t) in _REACHES if k == "combat_mod"} | set(_UNREACHED)
    forgotten = declared - covered
    assert not forgotten, (
        f"combat targets the editor offers and no test asks about: {sorted(forgotten)}")
    for target in sorted(_UNREACHED):
        a = _probe()
        a.add_buff("combat_mod", target, 3, source="probe")
        assert not hasattr(a, target), (
            f"{target} has a reader now — delete its line from _UNREACHED")


def test_an_authored_cmb_or_cmd_bonus_actually_moves_the_roll():
    """The behavioural half of the funnel law, for the gap this file's own writing
    found: +2 CMB was in the authoring vocabulary and never moved a manoeuvre."""
    from rules.sheet import from_dict

    a = from_dict({"name": "x", "kind": "npc", "hp": 5, "hp_max": 5,
                   "abilities": {k: 10 for k in
                                 ("str", "dex", "con", "int", "wis", "cha")}})
    cmb0 = sum(m.value for m in a.cmb_modifiers())
    cmd0 = sum(m.value for m in a.cmd_modifiers())
    a.add_buff("combat_mod", "cmb", 2, source="oil of manoeuvring")
    a.add_buff("combat_mod", "cmd", 2, source="stance of roots")
    assert sum(m.value for m in a.cmb_modifiers()) == cmb0 + 2
    assert sum(m.value for m in a.cmd_modifiers()) == cmd0 + 2
    assert any(m.source == "oil of manoeuvring" for m in a.cmb_modifiers())


# --- law 3: severed tells -------------------------------------------------------------


def test_an_outcome_with_literal_effects_carries_a_tell():
    """Every effect application emits a tell; the narrator is fed tells and nothing
    else about mechanics. A canary, not a proof: any `Outcome(...)` built in
    engine.py with a non-empty literal effects list must also pass a tell, so a new
    op cannot ship mechanics the narrator is never told about. (Refusal outcomes
    pass `effects=[]` and are exempt — their tell IS the refusal.)"""
    source = Path("rules/engine.py").read_text(encoding="utf-8")
    offenders = []
    for m in re.finditer(r"Outcome\(", source):
        depth, i = 1, m.end()
        while depth and i < len(source):
            depth += {"(": 1, ")": -1}.get(source[i], 0)
            i += 1
        call = source[m.start():i]
        if re.search(r"effects=\[\s*\{", call) and "tell=" not in call:
            line = source[:m.start()].count("\n") + 1
            offenders.append(f"rules/engine.py:{line}")
    assert not offenders, (
        "an Outcome carries effects the narrator will never hear about — add a "
        "tell:\n" + "\n".join(offenders))


def test_crossing_a_hit_point_threshold_is_said_out_loud():
    """The tell for a killing blow was `'the thug takes 30 slashing damage.'`

    Measured at all three of 1e's thresholds: the condition was written into
    `outcome.effects` and never into `outcome.tell`. The narrator is fed tells and
    nothing else about mechanics, so it was never told anybody died — it wrote
    wounded-man prose about a corpse, and `press_the_death` pressed the death on
    afterwards. A repair that fires because the engine withheld the fact is the
    severing failing in the direction nobody looks: the tell was not wrong, it was
    silent.

    Driven through the engine rather than grepped, because the tell is composed from
    several pieces at five different sites and only the finished sentence matters.
    """
    from rules.dice import Dice
    from rules.engine import Engine, Scene
    from rules.sheet import from_dict

    def fight(hp):
        s = Scene(location_id="5bbd0c40345f")
        for ref, kind, name, h in (("pc", "pc", "Kesst", 20),
                                   ("c1", "npc", "the thug", hp)):
            s.add(from_dict(
                {"name": name, "kind": kind, "hp": h, "hp_max": 20, "level": 1,
                 "class": "rogue" if kind == "pc" else None,
                 "abilities": {k: 12 for k in ("str", "dex", "con",
                                               "int", "wis", "cha")}}, ref=ref))
        return s, Engine(s, Dice(seed=5))

    for amount, expect in ((6, "is disabled"), (9, "is unconscious and dying"),
                           (30, "is dead")):
        scene, engine = fight(6)
        got = engine.run(engine.validate(
            [{"op": "damage", "actor": "pc", "target": "c1", "because": "she hits",
              "params": {"amount": amount, "type": "slashing"}}], origin="author:test"))
        tell = got.outcomes[0].tell
        written = sorted(c.key for c in scene.get("c1").conditions)
        assert written, f"{amount} damage crossed no threshold; this proves nothing"
        assert expect in tell, (
            f"{amount} damage wrote {written} and the narrator was told only: {tell!r}")


def test_the_scrubber_knows_what_the_dice_already_decided():
    """Law 3's third clause, verbatim: prose stating a mechanic **no tell backs** is an
    outcome-claim. The detector had never been shown the engine's answer — it could ask
    "does this sentence assert a mechanic" and never "was that mechanic true" — so the
    two doors the player actually reads ran with it switched off entirely.

    That was a defensible local decision and the comment said so: written after the dice,
    "your blade finds the gap" is reporting rather than invention. Measured on the twelve
    real campaigns, scrubbing those beats blind cuts 25 of 43 below forty characters, and
    deletes 14 of the 18 engine-authored lines. The fix is to tell the detector what
    happened, not to turn it off.

    Backed from the outcome RECORD — op, verdict, effects — and never from the text of
    the tells. Searching a tell's prose for the word "hit" to answer a mechanical
    question is the string-matching stage 5 spent itself removing.
    """
    from rules.bestiary import instantiate
    from rules.dice import Dice
    from rules.engine import Engine, Scene
    from rules.intents import claims_the_engine_backs, find_outcome_claims
    from rules.sheet import load_pc
    from tests._board import face_to_face

    def swing(seed):
        scene = Scene(location_id="5bbd0c40345f")
        scene.add(load_pc("fixtures/pc-kesst.json"))
        scene.add(instantiate("guildhand", scene=scene, name="the guildhand"))
        engine = Engine(scene, Dice(seed=seed))
        intent = [{"op": "attack", "actor": "pc", "target": "c1",
                   "visibility": "hidden", "because": "she swings", "params": {}}]
        engine.run(engine.validate(intent, origin="author:test"))        # the battle gate opens the fight
        face_to_face(scene)                    # and lays him fifteen feet off; stand close
        return engine.run(engine.validate(intent, origin="author:test"))

    found = {}
    for seed in range(1, 60):
        got = swing(seed)
        if got.outcomes and got.outcomes[0].verdict in ("hit", "miss"):
            found.setdefault(got.outcomes[0].verdict, got.outcomes)
        if len(found) == 2:
            break
    assert set(found) == {"hit", "miss"}, "needed one of each to prove both directions"

    invented = "You slip free of the crowd and the purse is in your pocket."
    for verdict, outcomes in found.items():
        backed = claims_the_engine_backs(outcomes)
        true_line = ("Your blade finds the gap under his arm." if verdict == "hit"
                     else "Your point goes wide of him.")

        assert find_outcome_claims(true_line), (
            "this sentence must look like a claim, or the test proves nothing")
        assert not find_outcome_claims(true_line, backed=backed), (
            f"the engine said {verdict} and the scrubber cut the prose reporting it")
        assert find_outcome_claims(invented, backed=backed), (
            "an invented theft survived because an attack happened to land")


def test_a_creature_at_exactly_zero_is_not_a_corpse_to_anybody():
    """Stage 5 claimed no two modules disagreed about "out of the fight" any more, and on
    this case they still did. Exactly 0 hit points is *disabled* in 1e — conscious, on
    its feet, taking initiative turns — and eleven sites spelled the question
    `hp <= 0` instead of asking the vocabulary.

    So a disabled creature was simultaneously: aged out of the scene as a body, left
    behind when the party walked out, named in the walking-dead prose cut so its every
    sentence was deleted, offered to the watcher for looting, stripped by the loot op,
    hidden from the merchant panel, and skinnable — while it was standing there able to
    act. The craft door said "The dead only" in its own docstring.

    One question, `Actor.is_down`, which is `hp < 0 or state.down`.
    """
    from rules.bestiary import instantiate
    from rules.dice import Dice
    from rules.engine import Engine, Scene
    from rules.sheet import load_pc
    from gm import watcher

    scene = Scene(location_id="5bbd0c40345f")
    scene.add(load_pc("fixtures/pc-kesst.json"))
    foe = instantiate("thug", scene=scene, name="the thug")
    scene.add(foe)
    engine = Engine(scene, Dice(seed=2))

    foe.hp = 0
    foe.apply_hp_state()
    assert foe.has_condition("disabled") and foe.can_act(), "not the disabled case"

    assert not foe.is_down, "disabled is not down; it is standing and acting"
    assert scene.conscious("c1"), "and it is still in the fight"
    assert not watcher._down(foe), "offered for looting while on its feet"

    for _ in range(4):
        engine.tidy_the_fallen()
    assert "c1" in scene.actors, "a conscious creature was tidied away as a body"

    engine.leave_behind()
    assert "c1" in scene.actors, "and left behind, though it could have walked"


def test_an_ability_that_deals_damage_can_kill():
    """Found by the stage-6 reconnaissance, and it is not a tell defect at all — it is
    the one underneath.

    `_op_use_ability` rolled the damage, took it off hit points and never ran the
    hit-point ladder. Measured: a level-12 blood bender's Blood Spike Projectile took a
    thug to −22 of 13 against Constitution 13 — nine hit points past its death line —
    and wrote NO condition. Not dead, not dying, not unconscious. The creature was not
    killed quietly; it was not killed at all, and would have taken its next turn.

    The same gap swallowed the ability's own cost: a non-lethal price past the threshold
    could not knock its user out either.
    """
    from rules.bestiary import instantiate
    from rules.dice import Dice
    from rules.engine import Engine, Scene
    from rules.sheet import from_dict

    pc = from_dict({"name": "Kesst", "kind": "pc", "hp": 60, "hp_max": 60,
                    "class": "blood bending", "level": 12,
                    "paths": {"blood spike": 12},
                    "abilities": {k: 14 for k in ("str", "dex", "con",
                                                  "int", "wis", "cha")}}, ref="pc")
    scene = Scene(location_id="5bbd0c40345f")
    scene.add(pc)
    thug = instantiate("thug", scene=scene, name="the thug")
    scene.add(thug)
    engine = Engine(scene, Dice(seed=3))
    # Inside a fight: since 2026-11-08 (audit #39) a first harmful use outside one opens
    # the encounter and resolves nothing — the battle gate's law — so the blow that kills
    # is the one struck once the fight is running.
    scene.initiative = [("pc", 20), ("c1", 10)]
    scene.sides = {"pc": ["pc"], "them": ["c1"]}
    scene.round, scene.turn = 1, 0

    got = engine.run(engine.validate(
        [{"op": "use_ability", "actor": "pc", "because": "she strikes",
          "params": {"ability": "blood spike projectile", "to": "c1"}}], origin="author:test"))

    assert thug.hp < 0, "the ability did no damage; this proves nothing"
    written = sorted(c.key for c in thug.conditions)
    assert written, (
        f"the thug is at {thug.hp} of {thug.hp_max} and carries no condition — an "
        f"ability that deals damage cannot take anybody out of the fight")
    assert any(k in written for k in ("dead", "dying", "unconscious"))
    assert "unconscious" in got.outcomes[0].tell, (
        "and the narrator was not told either")


# Who in the GM layer may read an outcome's mechanics instead of its tell, and why.
#
# The seam is not "nothing may read effects" — that would be false to the design, which
# hands `cut_dead_men_walking` the dead on purpose. The line is: **what builds the
# narrator's prompt sees tells; an engine-side repair, applied to the model's output
# afterwards, may know engine facts.** A repair is the engine correcting the model, not
# the model being taught a mechanic.
_READS_MECHANICS = {
    "gm/agent.py:_doors_from":
        "feeds the review's held-door check, a repair that runs AFTER the prose: whether "
        "a forced door gave is a yes or no on the effect, and the tell that says so is a "
        "sentence. Measured live 2026-09-27, the engine held a door and the prose wrote "
        "it flying inward; nothing read here reaches the narrator.",
    "gm/agent.py:_changes_from":
        "feeds the state-claims repair (gm/state_claims.py), which runs AFTER the prose: "
        "whether anything left a hand or a condition landed this turn is a field on the "
        "effect, and the backing is read off the outcome record the way "
        "`claims_the_engine_backs` is. Measured live 2026-09-27, a failed steal was "
        "written as the purse tumbling to the floor. What reaches the repair model is a "
        "numberless sentence naming a fact the tells and the brief's props line already "
        "state ('your rapier is lying on the floor').",
    "gm/agent.py:_deaths_from":
        "feeds press_the_death, a repair that runs AFTER the prose — it needs how far "
        "past dead the blow went, and a tell is a sentence, not a number. Making the "
        "narrator parse that back out of English would be a second vocabulary built in "
        "the presentation layer.",
    "gm/agent.py:_not_their_goal":
        "feeds a cut that runs AFTER the prose: which quest a scheme's step this turn "
        "concerns when the player has not taken it (`not_own` on the scheme outcome's "
        "effect, a title, no number), so the free beat is read back for making it the "
        "player's goal. Measured live 2026-10-27: 'the approach, the ground where "
        "Glowvine grows' came back as the player 'searching the soil where the "
        "luminescent Glowvine is known to take root'. Nothing read here reaches the "
        "narrator; the step reaches it as its tell.",
    "gm/planned.py:arriving":
        "decides only whether a planned beat has a 'still' slot — an arrival has no "
        "situation to keep — read off the travel outcome's own biome effect, the test "
        "views._finish makes for already_there, rather than the free prompt's reading of "
        "the tell's words ('You are at … now.'). Nothing it reads reaches the narrator; "
        "the arrival reaches it as the tell.",
    "gm/planned.py:_effects":
        "the beat's WEIGHT and KIND (`beat_weight`, `beat_kind`, `first_visit`, "
        "`fight_ended`): whether the walk was a first visit, a fight ended or something "
        "was found decides how long the act slot is asked to be and which library passage "
        "it is shown (feat/rich-prose, 2026-11-28). The owner's ruling: code decides weight "
        "from engine facts, never a model. Nothing read here is put in front of the "
        "narrator; the slot still writes from its tells.",
    "gm/planned.py:see_slot":
        "which act slot carries the set dressing on an arrival: the one whose tells are "
        "the walk's (an outcome with a biome effect). Picks a slot; no effect field "
        "reaches the prompt (the first live probe dressed the goodbye before the walk).",
    "gm/planned.py:came_somewhere":
        "decides only whether a stranger here gets a first-meeting reply slot (playtest "
        "2026-11-23 O4): any act's biome effect with a new place — a walk, a venture, a "
        "hex — the same test as `arriving`, wider. Nothing it reads reaches the narrator; "
        "the arrival reaches it as the tell.",
    "gm/agent.py:_walked_through":
        "feeds the crowd cut, a repair that runs AFTER the prose: the names of the places "
        "a walk passed (`went_by`), so a cut sentence that carried the route is replaced "
        "by the engine's own route sentence (owner note 5, 2026-11-27: the shrine walk "
        "lost its only route sentence). Place names, no number; what reaches the page is "
        "the tell's own sentence.",
    "gm/agent.py:_who_was_asked":
        "decides WHO answers a question asked before a walk (playtest 2026-11-16 N6), "
        "read off the walk's own biome effects: the place ids it left, where the person "
        "asked still stands. Place ids, not a mechanic; nothing it reads reaches the "
        "narrator, and the answer's content comes only from the brief.",
    "gm/planned.py:addressee":
        "decides WHO answers the player on a planned beat — the person the player's own "
        "`say` was put to, which the engine wrote into the effect as a ref — so the model "
        "never picks the speaker (rough edge 2, 2026-10-16: an answer shipped with nobody "
        "saying it). A ref, not a mechanic; the answer's content still comes only from "
        "the brief, and the speech reaches the narrator as the say tell.",
    "gm/planned.py:build_plan":
        "decides whether the first slot asks for the player squaring up instead of "
        "'doing it and what came of it', read off the engine's own battle_joined effect "
        "(a fight declared, no dice). The fact reaches the narrator only as the tell "
        "('Nothing has landed yet'); this keeps the slot's own instruction from "
        "contradicting it. Measured live 2026-10-10: 'show the player doing it' landed "
        "the punch, the truth pass cut it, and the beat lost the declaration.",
    "gm/planned.py:ask_before_the_deed":
        "decides only the ORDER of a planned beat's act slots: whether the player's own "
        "`say` (its `said` effect: who spoke, to whom, the words the engine heard from "
        "the player's line) is the same span the reader gave a deed, and so is told before "
        "it. Measured on the 2026-11-05 final rerun: the commission's request told after "
        "the work it asked for on 7 of 7 runs. Refs and the player's own words; nothing "
        "read here reaches the narrator — each act still reaches it as its tell.",
    "gm/planned.py:way_lines":
        "reads WHERE the travel act went, never how it went: the hex effect's ground word "
        "and the journey effect's two settlement ids (and whether it ran past a day), to "
        "look up the world's own words for that ground and the land's name (THE WAY, "
        "2026-11-21). Place ids and biome words, not a mechanic: no roll, no DC, no "
        "number is read, and the act's checks reach the narrator only as its tell "
        "(a forced march as `rules.march_said`'s one sentence).",
    "gm/agent.py:said_by_its_slot":
        "decides whether the deeds backstop (a repair that runs AFTER the prose) may write "
        "a speech deed again: whether a kept act slot carries the player's own `say` tell, "
        "read off the `said` effect's speaker ref. Round 2's replay: the ask told twice on "
        "ask-road runs 4 and 7. A ref; nothing read here reaches the narrator.",
    "gm/judgement.py:book_introduced":
        "writes the people an `introduce` made onto scene.cast, the ledger note_cast's "
        "definiteness test reads — engine bookkeeping, not prose. It needs their refs, "
        "which the effect holds and a tell is a sentence about; nothing it reads reaches "
        "the narrator.",
    "gm/judgement.py:note_heat":
        "sets scene.heat, which is world state and not prose — nothing the narrator "
        "reads passes through here.",
    "gm/ledger.py:_said":
        "the words on a `say` outcome, which the engine itself wrote into the effect "
        "from the player's own line. docs/memory-policy.md planned a model call at "
        "eviction for exactly this — the part the engine does not own — and once "
        "speech had an op the call became unnecessary, because the words are already "
        "a fact the engine holds. Reading them here is cheaper, has no latency, and "
        "cannot invent a promise nobody made.",
    "gm/ledger.py:_moved":
        "what changed hands and between whom — the item, the giver and the taker the "
        "engine wrote into a give, sell or buy effect — said as a numberless line "
        "(`_DIGIT` still strips any digit). Item 7 of 2026-10-03: the template read the "
        "first ref in the effect and remembered a wink that never left the player as "
        "'handed something to Kesst Vayr'. Engine reporting to itself, as `_named`.",
    "gm/ledger.py:_named":
        "the ledger is the engine reporting to itself what it did in the turns that "
        "have since fallen out of the context window, and an effect is where the "
        "engine wrote the ref. What comes out the other side is a numberless English "
        "sentence — `note` strips every digit before the entry is stored, and "
        "test_no_number_ever_reaches_the_ledger pins it — which is the definition of a "
        "tell, not a bypass of one. Building it from tell TEXT instead would mean "
        "parsing names back out of English in the presentation layer, which is the "
        "second vocabulary _deaths_from is allowed here to avoid.",
    "gm/ledger.py:_flag":
        "which of an op's two meanings the engine resolved — a `company` joining or "
        "parting (`travels`), a `talk` ending (`left`) — read for the same numberless "
        "ledger line as `_named`, for the same reason: the alternative is parsing the "
        "tell's English back into a flag (item 22, 2026-10-03).",
    "gm/ledger.py:_introduced":
        "who an `introduce` made, by the names the engine gave them, for the ledger's "
        "\"met …\" line; the same reasoning as `_named`. The plan's `who` is a "
        "description and not a name, so it is not what the ledger may say.",
}


def test_only_the_named_repairs_read_mechanics_instead_of_tells():
    """The severing itself, and the version of this test that can actually see it.

    The old one inspected a single function and matched the literal text `.effects`.
    Measured: `.effects` appears ZERO times in the whole of `gm/` — both real sites
    spell it `getattr(o, "effects", None)` — so the test was vacuously true and always
    had been. It is why the debt survived five stages: the narrator was reaching past
    the tell in two places and law 3's ratchet could not see either.

    Now every function in `gm/` is checked, both spellings are caught, and the two that
    may is an allowlist with a reason each — the shape `_CLOCK_SITES` uses, because a
    count cannot tell a site being removed from one being moved.
    """
    found: dict[str, int] = {}
    for path in sorted(Path("gm").glob("*.py")):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        owner: dict[int, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(node):
                    if hasattr(inner, "lineno"):
                        owner.setdefault(inner.lineno, node.name)
        for node in ast.walk(tree):
            # `o.effects`, and `getattr(o, "effects")` which is how both real sites
            # are written and how they slipped past the old test.
            hit = (isinstance(node, ast.Attribute) and node.attr == "effects") or (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", "") == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "effects")
            if hit:
                where = f"{path.as_posix()}:{owner.get(node.lineno, '<module>')}"
                found[where] = found.get(where, 0) + 1

    unlisted = sorted(set(found) - set(_READS_MECHANICS))
    assert not unlisted, (
        f"the narrator reaches past the tell in {unlisted}. If prose needs a fact, the "
        f"fact becomes part of a tell; if an engine-side repair needs one, add it to "
        f"_READS_MECHANICS with the reason.")

    gone = sorted(set(_READS_MECHANICS) - set(found))
    assert not gone, (
        f"{gone} no longer reads effects — delete the exemption, that is the win")


# --- the skill cannot rot -------------------------------------------------------------


def test_every_symbol_the_skill_names_still_resolves():
    """The skill file is the one prose copy of this contract outside the design doc,
    and a prose copy is exactly what CLAUDE.md warns drifts. Its checked-refs block
    lists every path:symbol it leans on; each must import and resolve, so renaming
    a function or moving a file breaks this test instead of quietly orphaning the
    guidance."""
    import importlib

    skill = Path(".claude/skills/states-effects-tells/SKILL.md")
    assert skill.is_file(), "the skill this suite guards is missing"
    text = skill.read_text(encoding="utf-8")
    m = re.search(r"<!-- checked-refs\n(.*?)\n-->", text, re.S)
    assert m, "SKILL.md lost its checked-refs block"
    problems = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line:
            continue
        path, _, symbol = line.partition(":")
        if not Path(path).exists():
            problems.append(f"{path} does not exist")
            continue
        if not symbol:
            continue
        module = path.replace("/", ".").removesuffix(".py")
        try:
            obj = importlib.import_module(module)
            for part in symbol.split("."):
                obj = getattr(obj, part)
        except (ImportError, AttributeError) as exc:
            problems.append(f"{path}:{symbol} — {exc}")
    assert not problems, "the skill names things that no longer exist:\n" + \
        "\n".join(problems)


# --- the gate itself ------------------------------------------------------------------


def test_every_content_cache_is_isolated_between_tests():
    """The suite is the gate every stage of the compliance work is judged by, and a
    gate that lies teaches you to re-run instead of investigate.

    Sixteen tests assign `settings.CAMPAIGN_DIR` outright rather than through
    `override_settings` and never restore it, and thirteen modules cache shipped
    content merged with a homebrew overlay read from under that directory. A cache
    filled while one test pointed the setting at its own tmp_path was still holding
    that test's homebrew for every test after it.

    `tests/conftest.py` restores the setting and drops the caches whenever it moves.
    This keeps its list honest: a cache is declared `_NAME: type | None = None`, so
    every module holding one of those must be listed, or it silently leaks again.
    """
    import re

    from tests.conftest import _CACHED

    declares = re.compile(r"^(_[A-Z][A-Z_]*)\s*:\s*[^=\n]*\|\s*None\s*=\s*None\s*$",
                          re.M)
    holders = {
        f"rules.{path.stem}"
        for path in Path("rules").glob("*.py")
        if declares.search(path.read_text(encoding="utf-8"))
    }
    missing = holders - set(_CACHED)
    assert not missing, (
        f"module(s) cache content under CAMPAIGN_DIR and are not isolated between "
        f"tests — add them to conftest._CACHED: {sorted(missing)}")
    stale = set(_CACHED) - holders
    assert not stale, f"conftest._CACHED names modules that hold no cache: {sorted(stale)}"


# --- law 2, continued: the applicator is the only door --------------------------------

# Modules allowed to touch Actor.effects directly, and why. `rules/sheet.py` IS the
# applicator's home — apply_effect, remove_effects, tick_effects and the compatibility
# shims are all implemented there, and an implementation may touch what it implements.
# Everything else edits the store behind the engine's back.
_STORE_EDITORS = {
    "rules/sheet.py": "the applicator's own implementation",
    # _drain_periodic left this list in stage 4b and the dispel path in stage 5, which
    # was the last one: `rules/engine.py` no longer touches the store at all.
}


def test_nothing_outside_the_applicator_edits_the_store():
    """Law 2's central claim — every change travels as an effect through one door — had
    no test at all, and the audit measured it as already false: 18 direct mutations of
    `.effects` against 6 calls to the applicator.

    Most of the 18 are the applicator implementing itself. The two that are not live in
    the engine, and both bypass the tell that removal is supposed to emit: a stance that
    ends when its pool runs dry, and a dispel."""
    mutates = re.compile(r"\.effects\s*(?:=[^=]|\.append|\.remove|\.clear|\.extend|\.pop)")
    found: dict[str, list[int]] = {}
    for path in sorted(Path(".").glob("*/*.py")):
        if path.parts[0] not in ("rules", "play", "gm", "world"):
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if mutates.search(line):
                found.setdefault(path.as_posix(), []).append(n)
    unlisted = {k: found[k] for k in sorted(set(found) - set(_STORE_EDITORS))}
    assert not unlisted, (
        f"the effect store is edited outside the applicator: {unlisted}. Use "
        f"apply_effect / remove_effects / tick_effects, so the removal emits its tell.")


# --- law 2, continued: not every channel is a sum -------------------------------------


def test_the_best_only_channels_never_add_up():
    """1e is specific, and the "one funnel" wording invites getting it wrong: two
    concealments are not one bigger concealment. Blur's 20% beside displacement's 50%
    is 50%, not 70% and not 60%; two energy resistances against the same type are the
    better one; several damage reductions are the best applicable one, never the total.

    Written because the funnel law, stated as "every number goes through _buff_mods and
    ends in stack()", reads as licence to sum everything — and `dice.stack` treats
    untyped as self-stacking, so summing is exactly what an executor would get."""
    from rules.sheet import Reduction

    a = _probe()
    a.add_buff("concealment", "miss_chance", 20, source="blur")
    a.add_buff("concealment", "miss_chance", 50, source="displacement")
    assert a.concealment()[0] == 50, "concealment is the best source, never a total"

    a.resistances = {"fire": 10, "Fire": 5}
    assert a.resistance("fire") == 10, "two resistances to one energy take the better"

    a.reductions = [Reduction(3, "", "hide"), Reduction(5, "", "stoneskin")]
    assert a.damage_reduction("slashing").amount == 5, "DR is the best, never the sum"


# --- law 1, continued: the engine names no class --------------------------------------

# Class and feat names still hard-coded in the shared engine, with the stage that turns
# each into a document field. Counted rather than forbidden outright because the number
# is the work remaining, and it may only go down.
_NAMED_IN_ENGINE = {
    "rules/engine.py": 1,     # 'control blood' x1 — stage 9. 'swift strikes' x2 went
                              # 2026-11-22: the passive's `repeat_swings` field.
    "rules/sheet.py": 1,      # 'blood bending' x1 — stage 9. Stage 8c retired the
                              # eleven feat names: every feat is a document now.
}


def test_the_shared_engine_names_fewer_classes_and_feats_than_it_did():
    """A class ability that needs an engine special case actually needs a field in the
    document grammar. Stage 3 proved it for the armament and Blood Rage, and pinned the
    claim with a sweep that read two files for four phrases — which is how ten sites in
    the same two files went unnoticed.

    A ratchet, because the remaining ones are stages 8 and 9's work and the count is
    exactly what is left to do. It may only ever fall."""
    names = ("blood bending", "control blood", "swift strikes", "power attack",
             "weapon finesse", "weapon focus", "weapon specialization",
             "blood armament", "armed punch", "blood rage")
    for path, ceiling in _NAMED_IN_ENGINE.items():
        source = Path(path).read_text(encoding="utf-8")
        source = re.sub(r'"""(?:.|\n)*?"""', "", source)
        code = "\n".join(re.sub(r"#.*$", "", line) for line in source.splitlines())
        hits = sum(code.lower().count(n) for n in names)
        assert hits <= ceiling, (
            f"{path} names {hits} class/feat strings against a ceiling of {ceiling}. "
            f"A named ability belongs in the document grammar, not in the engine.")
        assert hits >= ceiling - 1 or ceiling == 0, (
            f"{path} is down to {hits} — lower the ceiling in _NAMED_IN_ENGINE to "
            f"{hits} so the ratchet keeps its grip")


# The core classes' own ability names, guarded since 2026-11-22 (audit §3.5: "Rage,
# smite, channel, wild shape and ki are unguarded. The engine is clean of them today;
# nothing keeps it so"). Whole words, in code and string literals, docstrings and
# comments aside. Ceiling 0: every one of them is a document in content/class-abilities.
_CORE_ABILITY_WORDS = (r"rage", r"smite", r"channel", r"wild shape", r"lay on hands",
                       r"bardic performance", r"stunning fist", r"sneak attack",
                       r"(?<![.\w-])ki(?![\w-])")
_CORE_NAMED = {"rules/engine.py": 3,   # 'sneak attack' x3: the dice popup's term label
               "rules/sheet.py": 0}


def test_the_engine_names_no_core_class_ability():
    """A rage, smite, channel, wild shape or ki that needs an engine branch needs a field
    in the class-ability grammar instead (`Engine._use_class_ability` reads fields; the
    lookup by name went from `precision.py` and the Swift Strikes branch on 2026-11-22).
    A ratchet: it may only fall."""
    for path, ceiling in _CORE_NAMED.items():
        source = Path(path).read_text(encoding="utf-8")
        source = re.sub(r'"""(?:.|\n)*?"""', "", source)
        code = "\n".join(re.sub(r"#.*$", "", line) for line in source.splitlines()).lower()
        hits = sum(len(re.findall(rf"(?<![\w-]){w}(?![\w-])", code))
                   for w in _CORE_ABILITY_WORDS)
        assert hits <= ceiling, (
            f"{path} names a core class ability {hits} times against a ceiling of "
            f"{ceiling}. Read a field of its document (content/class-abilities/), "
            f"never its name.")
        assert hits >= ceiling, f"{path} is down to {hits}; lower _CORE_NAMED to {hits}"


# --- persistence: what the save forgets -----------------------------------------------

# Scene fields the save does not write, and why. Three are transient scratch rebuilt
# every turn; three are real state that a restart destroys.
_UNSAVED_SCENE_FIELDS = {
    "log": "transient — rebuilt each turn",
    "bleeding": "transient — read and cleared within the turn that fills it",
    "hazards": "transient — read and cleared within the turn that fills it",
    "gone": "transient — who `remove` took, read by the beat that tells of it in the "
            "same request (`Scene.gone_in`)",
}


def test_every_scene_field_is_saved_or_named_as_lost():
    """Six of the Scene's thirty-one fields are never written to the save, and nobody
    noticed because no test walks the dataclass. Two of them — wards and manifests —
    have `from_dict` constructors with zero call sites anywhere in the repo, so a
    save/reload mid-fight silently deletes every standing hazard while the grid keeps
    the squares they claimed.

    A new field that nobody saves is the same bug arriving again, so this fails until
    it is either written or written down."""
    import dataclasses

    from rules.engine import Scene

    payload = Path("play/campaign.py").read_text(encoding="utf-8")
    named = set(re.findall(r'"(\w+)":', payload))
    fields = [f.name for f in dataclasses.fields(Scene) if not f.name.startswith("_")]
    unsaved = [f for f in fields if f not in named]
    surprises = set(unsaved) - set(_UNSAVED_SCENE_FIELDS)
    assert not surprises, (
        f"Scene field(s) the save never writes and nobody has accounted for: "
        f"{sorted(surprises)}. Save them, or add them to _UNSAVED_SCENE_FIELDS "
        f"with the reason.")
    fixed = set(_UNSAVED_SCENE_FIELDS) - set(unsaved)
    assert not fixed, (
        f"these are saved now — delete them from _UNSAVED_SCENE_FIELDS: {sorted(fixed)}")


# The only two places the world clock may be written: the one door, and the loader that
# restores a saved value. Six sites moved it before stage 4a and four of them expired
# nothing at all.
_CLOCK_WRITERS = {
    "rules/engine.py": "Scene.advance — the one door",
    "play/campaign.py": "the load constructor, restoring a saved value",
}


def test_only_one_function_moves_the_world_clock():
    """Stage 4a's headline property, which nothing measured.

    Six places wrote `scene.clock_minutes` and two of them expired anything: a
    forty-eight-hour forage, a twelve-hour crafting session, an hour spent waking up
    and a resurrection costing up to twenty-seven days all left every timed effect
    where it was. `Scene.advance` is the single door now — and a seventh site could be
    added tomorrow with the whole suite still green, which is exactly the shape of
    rule this project has measured as failing when it lives only in prose."""
    pattern = re.compile(r"\bclock_minutes\s*[+\-]?=")
    found: dict[str, list[int]] = {}
    for path in sorted(Path(".").glob("*/*.py")):
        if path.parts[0] not in ("rules", "play", "gm", "world"):
            continue
        source = re.sub(r'"""(?:.|\n)*?"""', "", path.read_text(encoding="utf-8"))
        for n, line in enumerate(source.splitlines(), 1):
            if pattern.search(re.sub(r"#.*$", "", line)):
                found.setdefault(path.as_posix(), []).append(n)
    unlisted = {k: found[k] for k in sorted(set(found) - set(_CLOCK_WRITERS))}
    assert not unlisted, (
        f"the world clock is moved outside Scene.advance: {unlisted}. Call "
        f"scene.advance(minutes) so the effects, the pools and the body move with it.")


# --- law 3, stage 8: every number that lands names the document it came from ------------

def test_every_number_that_lands_names_a_document_it_came_from():
    """Stage 8's law test. Measured 2026-09-02: `heal 1d8+1` for a potion nobody held
    reached the sheet, and the engine's own potion emitted a byte-identical intent, so
    nothing could tell them apart. Every door that turns a document into a number now
    stamps where it came from — the jar, a spell, rest, a hazard — and every
    heal/damage/temp_hp/buff record that lands carries `origin` of a known kind.
    Walked here by driving each door in a test scene, not by reading the code."""
    from rules.crafting import Stock
    from rules.dice import Dice
    from rules.engine import Engine, Scene
    from rules.bestiary import instantiate
    from rules.sheet import load_pc
    from tests._places import stand_on
    from tests.test_casting_executes import cast, wizard

    def records(resolution):
        return [e for o in resolution.outcomes for e in o.effects
                if e.get("kind") in ("heal", "damage", "temp_hp", "buff", "defence")]

    landed = []
    # The jar door, on its last dose.
    s = Scene(location_id="5bbd0c40345f"); stand_on(s, "urban")
    pc = load_pc("fixtures/pc-kesst.json"); s.add(pc)
    s.add(instantiate("guildhand", scene=s, name="the merchant"))
    e = Engine(s, Dice(seed=3))
    pc.hp = pc.hp_max - 5
    pc.stock["draught#1"] = Stock(base="Healing Draught", count=1,
                                  specs=[{"type": "heal", "dice": "1d8"}])
    landed += records(e.run(e.validate([{"op": "use_item", "actor": "pc", "because": "t",
                                         "params": {"item": "draught#1"}}])))
    # A hazard, and a night's rest.
    landed += records(e.run(e.validate([{"op": "hazard", "actor": "pc", "because": "t",
                                         "params": {"rule": "falling", "distance_ft": 10}}])))
    rest = e.run(e.validate([{"op": "rest", "actor": "pc", "because": "t",
                              "params": {"kind": "night"}}]))
    landed += [o.effects[0] for o in rest.outcomes if o.op == "rest" and o.effects]
    # A spell, through the cast door.
    s2 = Scene(location_id="5bbd0c40345f"); stand_on(s2, "urban")
    s2.add(wizard(level=5, prepared={"magic-missile": 1}))
    s2.add(instantiate("thug", scene=s2, name="the thug"))
    # In a fight: a first harmful cast outside one defers through the battle gate.
    s2.initiative, s2.sides, s2.round, s2.turn = (
        [("pc", 20), ("c1", 10)], {"pc": ["pc"], "them": ["c1"]}, 1, 0)
    landed += records(cast(Engine(s2, Dice(seed=5)), "magic-missile"))
    # A class ability's standing document — Blood Rage banks temporary hit points.
    from tests.test_ability_documents import _fight

    _s3, e3 = _fight()
    landed += records(e3.run(e3.validate([{"op": "use_ability", "actor": "pc",
                                           "params": {"ability": "Blood Rage"}}])))

    from rules import provenance

    assert len(landed) >= 5, landed
    for rec in landed:
        assert provenance.well_formed(str(rec.get("origin", ""))), (
            f"a {rec.get('kind')} record landed with origin {rec.get('origin')!r}: "
            f"{rec}")
    assert {str(r.get("origin", "")).split(":")[0] for r in landed} >= {
        "item", "rule", "spell", "ability"}
    # And the stamp is never the model's to write.
    import pytest

    from rules.intents import IntentError

    with pytest.raises(IntentError, match="origin is the engine"):
        e.validate([{"op": "heal", "actor": "pc", "because": "t",
                     "params": {"amount": 1, "origin": "item:x"}}])
