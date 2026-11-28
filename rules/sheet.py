"""Characters, and everything the sheet determines.

This is the half of the boundary in docs/intent-protocol.md that the GM agent may never
touch. Every method here returns *itemised* modifiers rather than a total, because the
whole proposition of the app is that 1e's bookkeeping becomes visible instead of trusted.

One class covers the PC and every NPC. A PC derives its numbers from a full build; an NPC
may instead carry flat values from a stat block. Conditions layer on top of both, so
there is one code path and a shaken orc is penalised by exactly the same code as a shaken
player.
"""
from __future__ import annotations

import functools
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

import re

from . import goods
from . import houserules
from . import troops as _troops
from .activeeffect import ActiveEffect

if TYPE_CHECKING:   # annotation names only: each of these imports the sheet back
    from .compulsion import Compulsion
    from .crafting import Stock
    from .resources import Pool
    from .worldclass import Progress
from .dice import Modifier, stack
from .tables import (
    ABILITIES, ABILITY_FULL, ABILITY_NAMES, ARMOUR, ARMOUR_SPEED,
    CONDITIONS, SPELL_STATES, FEAT_TARGET_RE, LETHALITY_SWAP_PENALTY,
    MANEUVERS, NON_PROFICIENT_PENALTY, SAVE_ABILITY, SAVES, SHIELDS, SIZES, SKILLS,
    SLOT_ORDER_LEFT, SLOT_ORDER_RIGHT, SLOT_RULES_LIMIT, SLOTS,
    WEAPONS, ENERGY_DAMAGE, ENERGY_VS_OBJECTS_HALVED, ability_modifier, bab_for,
    is_physical, iterative_attacks, maneuver_text, material_for, normalise_damage_type,
    save_for, base_skill,
)


def _bonus_type(value) -> str:
    """One spelling per bonus type, so "armor" and "armour" collide as 1e intends.

    The stacking rule keys on the type's name; two spellings of the same type would
    quietly stack with each other, which is the exact failure the channel exists to
    stop.
    """
    t = " ".join(str(value or "").split()).strip().lower()
    return {"armor": "armour", "natural armor": "natural armour"}.get(t, t)


class IllegalSheet(ValueError):
    """The build breaks a rule. A wrong sheet poisons every roll that follows, so this
    is raised at load time rather than discovered mid-scene."""


@dataclass
class Condition:
    key: str
    rounds_left: int | None = None  # None = until removed
    source: str = ""

    @property
    def name(self) -> str:
        return (CONDITIONS.get(self.key) or SPELL_STATES.get(self.key, {})).get(
            "name", self.key.title())

    @property
    def data(self) -> dict:
        return CONDITIONS.get(self.key) or SPELL_STATES.get(self.key, {})


@dataclass
class Buff:
    """A timed numeric bonus from something consumed or applied.

    The missing half of the consumable pipeline: `save_mod` and its family were
    "executable" in the taxonomy and had nowhere to land on the actor, so drinking a
    +1 Will tea produced a card, a dose spent, and no change to any roll. Held apart
    from conditions because a condition is a named rules state with its own table of
    penalties, and a buff is one number aimed at one roll.
    """
    kind: str                       # save_mod | skill_mod | ability_mod | combat_mod
    target: str                     # which save/skill/ability/stat
    amount: int = 0
    source: str = ""
    rounds_left: int | None = None  # None = until removed
    note: str = ""


# Rules an actor may be exempted from, by a class feature or a homebrew ruleset. Named
# and listed so an override can be checked at load: a typo in `temp_hp.stacks` would
# otherwise be a feature that simply never happens, with nothing anywhere saying why.
ACTOR_RULES = {
    "nonlethal.counts_temp_hp": (
        "Non-lethal damage does not drop this character until it passes their current hit "
        "points *plus* their temporary hit points. Blood Bond's own wording, and the other "
        "half of the same idea as temp_hp.stacks: the class pays for its abilities in "
        "non-lethal damage, so where the threshold sits is where the class ends."
    ),
    "needs.no_sleep": (
        "This creature does not need to sleep, and never rolls to stay upright however "
        "long it has been awake. A construct, or something stranger."
    ),
    "needs.no_food": (
        "This creature does not need to eat, and never makes a hunger check."
    ),
    "needs.no_water": (
        "This creature does not need to drink, and never makes a thirst check."
    ),
    "heal.overflow_temp_hp": (
        "Healing received at full hit points becomes temporary hit points instead of "
        "vanishing. Blood Bond's own clause: the class pays in hit points, so a cure "
        "with nowhere to land is banked rather than wasted."
    ),
    "temp_hp.stacks": (
        "Temporary hit points from different sources add up instead of the best one "
        "applying. Blood Bending needs this from 1st level: its whole economy is hit "
        "points as a resource, and a Coagulator stacking Blood Sponge over a ward is the "
        "path working as written."
    ),
}


@dataclass
class Item:
    """A thing that can be broken.

    Objects were strings on the sheet — "ring of protection +1" in a slot — which is
    enough to wear something and not enough for anything to happen to it. Acid on a
    scabbard, a sundered blade and a shield that splinters all need the same two numbers
    the Core Rulebook gives every object: hardness, and hit points of its own.
    """
    name: str
    material: str = ""
    hardness: int | None = None
    hp: int | None = None
    hp_max: int | None = None

    def __post_init__(self):
        # A bare Item knows only its name: an inch of what the name says it is made of
        # (Table 7-13). `Actor.item` builds through `object_numbers.for_actor`, which reads
        # the book's weapon, armour and shield rows first — the one reader.
        from .object_numbers import substance_numbers

        self.material = self.material or material_for(self.name)
        hardness, per_inch = substance_numbers(self.material)
        if self.hardness is None:
            self.hardness = hardness
        if self.hp_max is None:
            self.hp_max = per_inch
        if self.hp is None:
            self.hp = self.hp_max

    @property
    def broken(self) -> bool:
        """Half hit points or less is the *broken* condition, which is not destroyed."""
        return 0 < self.hp <= self.hp_max // 2

    @property
    def destroyed(self) -> bool:
        return self.hp <= 0

    def take_damage(self, amount: int, dtype: str = "untyped",
                    traits: tuple[str, ...] = (), immune: tuple[str, ...] = ()) -> dict:
        """Hardness first, then the object's hit points.

        `immune` is the energies the object itself shrugs off (`object_immunity`,
        dragonhide's book power: "the armor is immune to that energy type", CRB/UE special
        materials). Read live from what the thing is made of by `Actor.damage_item` and
        passed in, never stored on the Item, so a corrected material document reaches a
        suit already made. Before it (leatherworking inventory §0, plan §18.4) nothing could
        be immune: eleven dragonhide entries gave the WEARER resistance 5 instead, which
        the book says the hide does not do, and the suit itself burned like calfskin.

        Energy is halved against objects before hardness, per the Core Rulebook — except
        acid, which this app needs to bite: an ability whose whole point is ruining
        equipment would otherwise read as a rounding error.

        `traits` are what the blow is made of. Adamantine "ignores hardness less than 20
        when sundering weapons or attacking objects" (CRB, Special Materials): until the
        forge revamp nothing passed a trait here, so an adamantine blade met a padlock's
        hardness like any other.
        """
        rolled = max(0, int(amount))
        d = normalise_damage_type(dtype)
        if d in {normalise_damage_type(e) for e in immune or ()}:
            return {
                "item": self.name, "rolled": rolled, "type": d, "halved": False,
                "hardness": self.hardness, "reduced": 0, "taken": 0,
                "hp": self.hp, "hp_max": self.hp_max, "broken": False, "destroyed":
                self.destroyed, "immune": d,
            }
        halved = d in ENERGY_VS_OBJECTS_HALVED
        after_energy = rolled // 2 if halved else rolled

        shears = (any(_trait_word(t) == "adamantine" for t in traits or ())
                  and self.hardness < ADAMANTINE_IGNORES_BELOW)
        reduced = 0 if shears else min(after_energy, self.hardness)
        taken = after_energy - reduced
        was_broken = self.broken
        self.hp = max(0, self.hp - taken)
        return {
            "item": self.name, "rolled": rolled, "type": d, "halved": halved,
            "hardness": self.hardness, "reduced": reduced, "taken": taken,
            "hp": self.hp, "hp_max": self.hp_max,
            "broken": self.broken and not was_broken, "destroyed": self.destroyed,
            **({"sheared": True} if shears else {}),
        }


@dataclass
class TempPool:
    """One source's worth of temporary hit points."""
    amount: int
    source: str = ""
    rounds_left: int | None = None      # None = until spent or dismissed


@dataclass
class Reduction:
    """Damage reduction: `DR 5/silver`, `DR 2/—`.

    `bypass` is what defeats it — a material, an alignment, a damage type — or `""` for
    the `/—` that nothing bypasses. Attacks declare what they are made of through
    `traits`: a forged blade's `strikes_as` (`forge_items.build`) since the forge revamp.
    Before it nothing produced a material, so every DR either applied or was bypassed by
    a trait the GM stated.
    """
    amount: int
    bypass: str = ""
    source: str = ""

    @property
    def label(self) -> str:
        return f"DR {self.amount}/{self.bypass or '—'}"

    def bypassed_by(self, traits: tuple[str, ...]) -> bool:
        """Whether what the blow is made of gets past this.

        The words are compared as words: the stat block prints "DR 5/cold iron" and the
        vocabulary's trait is `cold_iron`, and comparing the raw strings — what this did
        when nothing ever passed a trait — would have let the first cold iron sword in the
        game bounce off the first fey. "cold iron and good" needs both; "silver or good"
        either (the Bestiary's two connectives).
        """
        if not self.bypass:
            return False
        have = {_trait_word(t) for t in traits or ()}
        words = _trait_word(self.bypass)
        return all(any(alt.strip() in have for alt in part.split(" or "))
                   for part in words.split(" and "))


# CRB, Special Materials: adamantine "ignores hardness less than 20".
ADAMANTINE_IGNORES_BELOW = 20

# A blow's trait naming one tag of whoever made it: "attacker:type.magical-beast". Traits
# are the one channel that travels with damage from the swing to `take_damage` (through
# interception), so who struck rides there rather than in a second parameter every damage
# door would have to thread. Never a bypass word: `Reduction.bypassed_by` compares whole
# trait words, and no DR is bypassed by "attacker:...".
ATTACKER_TRAIT = "attacker:"

# The skill_mod target that reaches every skill (`Actor.skill_modifiers`).
ALL_SKILLS = "all"


def feat_rank_name(skill: str) -> str:
    """`ranks_knowledge_dungeoneering`: a feat formula's name for a skill's ranks."""
    return "ranks_" + "_".join(re.findall(r"[a-z]+", str(skill).lower()))


# The names a feat document's formula may ask beyond the sheet's (`Actor._feat_formula_
# extra`): the ranks in the skill the term lands on, in any named skill, and the adjacent
# allies holding the same feat. The validator probes formulas with these.
FEAT_FORMULA_NAMES = ("ranks", "allies", "allies_threatening", "weapon_dice",
                      # Feat loop b4-maneuver: allies holding the feat who flank the roll's
                      # foe with you, and the consecutive rounds of this manoeuvre at it
                      # (Topple Foe; rules/maneuver_feats.py keeps the streak).
                      "allies_flanking", "streak",
                      # Feat loop b4-other: allies within 10 ft with the feat (Courage
                      # in Numbers' "for every ally within 10 feet who possesses this feat").
                      "allies_10",
                      # Feat loop b5-spells: the shield's base bonus to AC plus the feats'
                      # shield terms (Covering Shield).
                      "shield_ac",
                      *(feat_rank_name(s) for s in SKILLS))
# A feat's class-skill grant, `skill.class.$target` bound to each pick (`class_skills`).
FEAT_CLASS_SKILL = "skill.class."

# A blow's trait saying how much damage reduction it passes by rule: `ignores_dr` all of
# it (a smite), `ignores_dr:5` five points of it (Artificer's Touch at 5th). Read by
# `Actor.damage_reduction` through `dr_ignored`; never a bypass word.
IGNORES_DR = "ignores_dr"


IGNORES_TYPED_DR = "ignores_typed_dr"          # feat loop b4: only a DR with a bypass


def typed_dr_ignored(traits) -> int:
    """How many points of a DR with a bypass (not DR x/—) a blow passes."""
    most = 0
    for t in traits or ():
        if str(t).startswith(IGNORES_TYPED_DR + ":"):
            try:
                most = max(most, int(str(t).split(":", 1)[1]))
            except ValueError:
                continue
    return most


def _typed_dr(r) -> bool:
    return str(getattr(r, "bypass", "") or "").strip() not in ("", "-", "—", "–")


def dr_ignored(traits) -> int:
    """How many points of DR a blow with these traits passes: 0, N, or all of it."""
    most = 0
    for t in traits or ():
        t = str(t)
        if t == IGNORES_DR:
            return 10 ** 6
        if t.startswith(IGNORES_DR + ":"):
            try:
                most = max(most, int(t.split(":", 1)[1]))
            except ValueError:
                continue
    return most


# Magic held off: the tag an effect grants while the bearer's active magic is suppressed
# (`Actor._buff_mods` skips a magical effect's modifiers, `Engine` skips the bearer's
# wards). Granted today by one thing, the owner's HOUSE RULE of 2026-10-04 — assaying
# null skymetal, "magic recoils": the assayer's buffs and wards are suppressed for 1d4 rounds
# (contracts §13.2, `knowledge.apply_danger`). Suppressed, not dispelled: the book's
# antimagic field "suppresses" and the spell resumes when the field is gone, which is the
# shape this keeps — the clocks keep running underneath.
MAGIC_SUPPRESSED = "suppressed.magic"
# A body that stabilises on its own when dying: Diehard's "you automatically stabilize"
# (content/feats/mechanics, 2026-10-09), read by `Actor.bleed_out` and
# `Engine._resolve_dying` instead of the Constitution check.
DYING_STABILISES = "dying.stabilises"
# Diehard's "act as if you were disabled, rather than dying" (`Actor._fight_on`, feat loop
# b4-other), Deathless Initiate's "You are not staggered while using the Diehard feat",
# Deathless Master's "you do not lose 1 hit point when you take an action", and the state
# a body fighting on below 0 holds.
DYING_FIGHTS_ON = "dying.fights-on"
FIGHTS_UNSTAGGERED = "deathless.unstaggered"
FIGHTS_UNSTRAINED = "deathless.unstrained"
FIGHTS_STRAINED_BY_TWO = "deathless.two-actions"
FIGHTING_ON = "state.fighting-on"
# Orc Ferocity, the RACIAL trait (CRB Half-Orc; ARG race builder "Ferocity"): once a day,
# one more round as if disabled below 0, then unconscious and dying. Its own root, not a
# child of the Bestiary's `ferocity` (which fights on until -Con): a prefix question for
# `ferocity` must never answer for a half-orc. Measured before: feat loop b5-core read
# the race's bare `ferocity` as the monster rule and every half-orc PC fought on forever.
# A race document still carrying the bare tag is translated in `races.normalise`.
ORC_FEROCITY = "trait.orc-ferocity"
ORC_FEROCITY_SPENT = "spent.orc-ferocity"
# What counts as magic for it: effects a spell or a ward put there (the provenance stamp,
# stage 8). A herbal tea's buff (`item:<herb>`) is chemistry and stays; a class ability's
# rage stays (the owner named buffs and wards).
MAGIC_ORIGINS = ("spell:", "ward:")


def is_magical(effect) -> bool:
    return str(getattr(effect, "origin", "") or "").startswith(MAGIC_ORIGINS)


def attacker_traits(actor) -> tuple[str, ...]:
    """The `attacker:` traits for a blow this creature makes — its type and subtype tags."""
    if actor is None:
        return ()
    # Both stores `has_state` reads: the stat block's standing type tags and any an effect
    # grants (a polymorph's new body, a template).
    try:
        tags = list(actor.standing_tags()) + [t for e in actor.effects for t in e.tags]
    except Exception:  # noqa: BLE001 — a body with no tags strikes as nobody in particular
        return ()
    return tuple(f"{ATTACKER_TRAIT}{t}" for t in sorted(set(map(str, tags)))
                 if t.startswith(("type.", "subtype.")))


def _trait_word(text) -> str:
    """"Cold_Iron", "cold-iron" and "cold iron" as one word sequence."""
    return " ".join(re.split(r"[\s_\-]+", str(text or "").strip().lower())).strip()


# The two sets that carry a body with them in ordinary English, and nothing else. A world
# that turned on ze/hir gets an empty answer here rather than an invented one — the forge
# asks in that case, which is the only honest way to find out.
# The tag Improved Unarmed Strike's feat document grants: "your unarmed strikes can deal
# lethal or nonlethal damage, at your choice." A permission is a tag (law 1), so the
# attack roll asks `has_state` and never looks for the feat by name.
STRIKES_EITHER_WAY = "lethality.either.unarmed"
LETHALITY_EITHER = "lethality.either"
UNARMED_DAMAGE = "unarmed.damage"     # + .slashing / .piercing (feat loop b6-partials)
PULLS_BLUDGEONING = "lethality.nonlethal.bludgeoning"     # Bludgeoner (feat loop b3)
UNTIL_REST = "duration.until-rest"                         # gone at the next rest (b3)
# Feat loop b4-other: Meditation Master's document tag, and the 24 hours a meditation lays.
MEDITATES = "meditation.master"
MEDITATED = "meditation.held"
# Feat loop b5-spells: Cold Celerity's document tag, and the round's state cold damage lays.
COLD_QUICKENS = "celerity.cold"
COLD_QUICKENED = "buff.cold-celerity"
# Stage Combatant: no -4 to pull a blow to nonlethal with a weapon of one's Weapon Focus.
PULLS_FOCUSED = "lethality.nonlethal.focused"
# The tag Quick Draw's feat document grants: "You can draw a weapon as a free action
# instead of as a move action" (Core Rulebook p.132). Asked by `Engine._draw_paid`.
QUICK_DRAW = "action.draw.free"
# Double Slice's tag (its feat document): "Add your Strength bonus to damage rolls made
# with your off-hand weapon" (APG). Asked by `strength_share`, never by the feat's name.
OFF_HAND_FULL_STRENGTH = "two_weapon.off_hand.full_strength"
# Improved Improvisation's tag (feat loop b2): every nonproficiency penalty halved — the
# weapon's -4 here, a worn armour's or shield's check penalty on attacks in
# `armour.attack_penalties`.
NONPROFICIENCY_HALVED = "proficiency.nonproficient.halved"
# Multiattack's tag (content/feats/mechanics/b7-fixes.json): a secondary natural attack's
# -5 becomes -2 (`attack_modifiers`).
MULTIATTACK = "attack.natural.multiattack"
# The attack options a swing may declare (lane D, 2026-11-22), in the order the combat
# bar offers them, each a boolean on the attack op (rules/intents.py) that a feat or
# class-feature document's `choice` names and whose numbers that document carries. The
# feat each is first offered by, for the refusal's name; `can_choose` reads the documents.
ATTACK_CHOICES = ("power_attack", "deadly_aim", "piranha_strike", "combat_expertise",
                  "fighting_defensively", "vital_strike", "cleave", "rapid_shot", "flurry",
                  # Feat loop b1: the Power Attack family's -5 for a rider on every melee
                  # hit "until your next turn" (APG), each a stance like Combat Expertise.
                  "bloody_assault", "dazing_assault", "stunning_assault",
                  # Feat loop b2-styles: Scorpion Style's one unarmed strike (a standard
                  # action) and Second Chance's reroll of a full attack's first miss.
                  "scorpion_style", "second_chance",
                  # Feat loop b2 (2026-11-22): the action-shaped options. A charge is
                  # anyone's (CRB, Combat, Charge); Spring Attack, Lunge and Whirlwind
                  # Attack are their feats' (`Engine._charge_before`, `_whirlwind`).
                  "charge", "spring_attack", "lunge", "whirlwind_attack",
                  # Feat loop b2: Risky Striker's and Shield of Swings' stances "until your
                  # next turn", and three one-blow options (Pinpoint Targeting, Footslasher,
                  # Sliding Axe Throw), each its feat document's `choice`.
                  "risky_striker", "shield_of_swings", "pinpoint_targeting", "footslasher",
                  "sliding_axe_throw",
                  # Feat loop b3 (2026-11-26): Furious Finish's maximised Vital Strike,
                  # Pushing Assault's push for Power Attack's damage, and the two crit
                  # trades (Dragonslayer, Wingclipper) — `rules/feat_events.py`.
                  "furious_finish", "pushing_assault", "dragonslayer", "wingclipper",
                  # Feat loop b4-combat: the one-blow options of rules/strike_feats.py.
                  "death_or_glory", "punch_through", "deadly_finish", "reckless_aim",
                  "butterfly_sting", "two_handed_throw", "hamatulatsu",
                  "cockatrice_strike",
                  # Feat loop b4-maneuver: Tripping Twirl's trip at every adjacent foe,
                  # Feinting Flurry's feint for a flurry's first swing.
                  "tripping_twirl", "feinting_flurry", "gory_finish",
                  # Feat loop b5-maneuver: Fury's Snare's whip let go to entangle.
                  "furys_snare",
                  # Feat loop b6-rules: Stalwart's dodge traded for DR (rules/stalwart.py).
                  "stalwart",
                  # Feat loop b7-moves: Tiger Pounce's Power Attack penalty moved to AC.
                  "tiger_pounce",
                  # Feat loop b7-small: Two-Weapon Feint's feint for the first blow,
                  # Impact Critical Shot's bull rush in place of its trip.
                  "two_weapon_feint", "impact_bull_rush")
# The options nobody needs a feat for (combat bar round 2, 2026-11-22). CRB, Combat
# ("Fighting Defensively as a Standard Action"): "You can choose to fight defensively when
# attacking" — anyone, with any attack. Its numbers are `defensive_dodge` and the stance
# the engine lays (`Engine._stance_terms`).
UNIVERSAL_CHOICES = frozenset({"fighting_defensively", "charge"})


def defensive_dodge(actor, total: bool = False) -> int:
    """The dodge bonus to AC of fighting defensively (+2) or total defense (+4).

    CRB, Combat: fighting defensively gives "a +2 dodge bonus to AC until the start of
    your next turn"; total defense "a +4 dodge bonus to your AC for 1 round". CRB,
    Acrobatics: "If you have 3 or more ranks in Acrobatics, you gain a +3 dodge bonus to
    AC when fighting defensively instead of the usual +2", and +6 for total defense."""
    trained = int((getattr(actor, "ranks", None) or {}).get("acrobatics", 0) or 0) >= 3
    if total:
        return 6 if trained else 4
    return 3 if trained else 2
ATTACK_CHOICE_FEATS = {"power_attack": "power-attack", "deadly_aim": "deadly-aim",
                       "piranha_strike": "piranha-strike",
                       "combat_expertise": "combat-expertise", "vital_strike": "vital-strike",
                       "cleave": "cleave", "rapid_shot": "rapid-shot",
                       "bloody_assault": "bloody-assault", "dazing_assault": "dazing-assault",
                       "stunning_assault": "stunning-assault",
                       "scorpion_style": "scorpion-style", "second_chance": "second-chance",
                       "spring_attack": "spring-attack", "lunge": "lunge",
                       "whirlwind_attack": "whirlwind-attack",
                       "risky_striker": "risky-striker", "shield_of_swings": "shield-of-swings",
                       "pinpoint_targeting": "pinpoint-targeting",
                       "footslasher": "footslasher", "sliding_axe_throw": "sliding-axe-throw",
                       "furious_finish": "furious-finish", "pushing_assault": "pushing-assault",
                       "dragonslayer": "dragonslayer", "wingclipper": "wingclipper",
                       # Feat loop b4-combat:
                       **{"death_or_glory": "death-or-glory", "punch_through": "punch-through",
                          "deadly_finish": "deadly-finish", "reckless_aim": "reckless-aim",
                          "butterfly_sting": "butterfly-s-sting",
                          "two_handed_throw": "two-handed-thrower",
                          "hamatulatsu": "hamatulatsu",
                          "cockatrice_strike": "cockatrice-strike"},
                       # Feat loop b4-maneuver.
                       "tripping_twirl": "tripping-twirl",
                       "feinting_flurry": "feinting-flurry", "gory_finish": "gory-finish",
                       # Feat loop b5-maneuver.
                       "furys_snare": "fury-s-snare",
                       # Feat loop b6-rules.
                       "stalwart": "stalwart",
                       # Feat loop b7-moves.
                       "tiger_pounce": "tiger-pounce",
                       # Feat loop b7-small.
                       "two_weapon_feint": "two-weapon-feint",
                       "impact_bull_rush": "impact-critical-shot"}

_IMPLIED_GENDER = {"she": "woman", "he": "man"}

# The other direction, which is the one the forge uses. Keeping the two questions apart
# was itself part of the bug: a character can be saved as a woman with they/them attached
# and the narrator then has two sources disagreeing about her. A woman is "she", a man is
# "he", and the table that wants anything else says so in the house rules — where the set
# it turns on *is* the answer to both questions at once.
_PRONOUNS_FOR = {"woman": "she/her", "man": "he/him",
                 "female": "she/her", "male": "he/him"}


def gender_from_pronouns(pronouns: str) -> str:
    """"she/her" -> "woman". Anything else -> "", meaning nobody has said."""
    first = str(pronouns or "").split("/")[0].strip().lower()
    return _IMPLIED_GENDER.get(first, "")


def pronouns_for_gender(gender: str) -> str:
    """"woman" -> "she/her". A house-rule set like "ze/hir" is already its own answer."""
    said = " ".join(str(gender or "").split()).lower()
    if "/" in said:
        return said
    return _PRONOUNS_FOR.get(said, "")


# The rungs a creature passes on the way down, cleared together whenever something
# overtakes them. Named once because it is written twice — by `apply_hp_state`'s own death
# threshold and by a unit breaking up — and the three laws' ratchet counts literal condition
# keys for exactly this reason: two copies of a ladder is how one of them goes stale.
# `broken` is the house rule's construct rung (2026-10-01): a broken machine hit past -10
# is destroyed, and a corpse that is also "broken: inert, but not destroyed" lies twice.
_DOWN_THE_LADDER = ("dying", "stable", "unconscious", "disabled", "broken")

# The bonus types to AC that also count toward CMD, in the book's own list (CRB p.199,
# Combat Maneuver Defense). Armour, shield, natural armour and size are NOT in it.
CMD_FROM_AC = frozenset({"circumstance", "deflection", "dodge", "insight", "luck",
                         "morale", "profane", "sacred"})


@dataclass
class Actor:
    ref: str
    name: str
    kind: str = "npc"                       # "pc" or "npc"
    level: int = 1
    char_class: str | None = None
    size: str = "medium"

    abilities: dict[str, int] = field(default_factory=dict)
    # Kept apart from the scores and from each other because they are undone separately:
    # damage heals back over days, drain does not heal at all.
    ability_damage: dict[str, int] = field(default_factory=dict)
    ability_drain: dict[str, int] = field(default_factory=dict)
    ranks: dict[str, int] = field(default_factory=dict)
    feats: list[str] = field(default_factory=list)
    # Every class in the book has one Hit Die per level, so nothing has ever needed to
    # tell HD and level apart. Blood Bending has two, and every "per Hit Die" effect is
    # wrong by a factor of two without this.
    hit_dice_per_level: int = 1

    armour: str = "none"
    shield: str = "none"
    natural_armour: int = 0
    weapons: list[str] = field(default_factory=list)
    equipped: str | None = None
    # The favoured class bonus each level in it was taken as — "hp" or "skill", one entry
    # a level (CRB p.31, "Favored Class"). Written by the forge and by `leveling.level_up`;
    # read by `favoured_hp` and by the skill budget (`leveling.skill_ranks`). A sheet from
    # before 2026-11-01 has none, and none is invented for it.
    favoured: list[str] = field(default_factory=list)

    # Hit points as ROLLED — every hit die taken, before Constitution says what they
    # are worth. `hp_max` is derived from this and the current Con modifier, and is a
    # property rather than a field for the reason law 2 exists: it was mutated in three
    # places and reconciled in one, so the moment a Constitution BUFF could reach
    # `ability_score` the arithmetic came apart. Buff up (nothing recomputes), take Con
    # damage (a delta measured against the buffed modifier), let the buff expire
    # (nothing recomputes), heal the damage (a delta measured against the unbuffed one)
    # — and the character keeps hit points nobody granted. That is "added and hopefully
    # subtracted" exactly, and no amount of care at the call sites removes it. Derived,
    # the question cannot be asked wrongly.
    hp_base: int = 1
    hp: int = 1
    # The one store for everything that is on this creature and will later stop being:
    # conditions, buffs, temporary hit point pools, coatings, ability effects. One
    # applicator (`apply_effect`), one ticker (`tick_effects`). The old per-mechanism
    # views — `conditions`, `buffs`, `temp_pools`, `coating` — are properties over this
    # list, so every reader keeps working while there is only one thing to maintain.
    effects: list[ActiveEffect] = field(default_factory=list)
    # Non-lethal damage, tracked apart from hit points because 1e tracks it apart: it
    # accumulates on its own, it staggers you when it reaches your current hit points and
    # drops you when it passes them, and it heals on a different clock.
    #
    # Blood Bending is the reason this could not wait. Its whole economy is paying for
    # abilities in self-inflicted non-lethal damage, and without a separate pool that
    # payment was indistinguishable from being stabbed.
    nonlethal: int = 0
    # A crowd held as ONE actor: the member template, how many are still standing, and the
    # morale score that says whether they run (`rules/troops.py`). Asked for 2026-09-19 —
    # "a crowd of people should be spawned as a single unit with the combined hp of all its
    # members". Hit points are the 13th Age mob's shared pool, so the ordinary hit-point
    # machinery does the accounting and `take_damage` only has to say how many that killed.
    # `None` for every ordinary creature, which is nearly all of them.
    troop: object | None = None
    # Base land speed in feet, before armour. 30 is a human's; Small races and dwarves
    # have 20. Nothing needed this until the grid arrived — zones have no distance — so a
    # sheet written before this defaults rather than failing to load.
    speed: int = 30
    # Damage reduction, immunity, energy resistance and vulnerability were four more
    # parallel stores — the fifth, sixth, seventh and eighth mechanisms law 2 forbids
    # — and they survived stage 2 because they arrive from a stat block and never
    # expire. Never expiring is exactly what made them wrong: `effectspec` offers all
    # four types, and the catalogue's own `blocked` text admitted the consequence —
    # "nothing wears off yet, so nothing is granted temporarily" — so 123 spells and
    # 13 magic items authored a defence that could only ever land on a creature born
    # with it. A potion of fire resistance was drunk, the dose spent, and nothing
    # happened, with no error anywhere.
    #
    # They are effect kinds now, and the four names are read-only views over the one
    # store, the arrangement `conditions`, `buffs` and `temp_pools` have had since
    # stage 2. An innate defence is an effect with no clock; a granted one has one and
    # wears off through the one ticker.
    # Who this creature is being pulled towards, and what defying them costs. Not a
    # condition: a condition is a state the creature is in, while a compulsion is a
    # relationship to a *particular other creature*, and it has to be able to name them.
    # Compulsions were a fifth timed store with their own add, their own list and
    # their own ticker — law 2's exact prohibition, and the reason a compulsion
    # applied out of a fight lasted until the next fight started: its ticker only
    # ran on the combat rollover. An effect kind now; the view is below.
    # Spells this caster can reach: the wizard's book, or nothing for a cleric whose list
    # is their whole class list. Ids, not names — two spells share a name often enough.
    # Minutes since this character last slept, ate and drank. Minutes rather than hours
    # to match `scene.clock_minutes`, so nothing has to convert at the boundary and no
    # half-hour is ever quietly lost to integer division.
    #
    # Time was free before foraging could take eighteen hours: the clock moved and the
    # body did not know. See rules/survival.py.
    awake_minutes: int = 0
    fed_minutes: int = 0
    watered_minutes: int = 0
    # How many endurance checks each need has already extracted, because 1e's DCs rise by
    # one per check made rather than per hour elapsed.
    thirst_checks: int = 0
    hunger_checks: int = 0
    # And staying awake, which rose by the HOUR until 2026-10-05 (rules/survival.py,
    # `awake_dc`): the owner's panel read "DC 107" after five days whose hours were
    # charged by the clock and never rolled.
    awake_checks: int = 0
    # The deeds ledger (rules/deeds.py, docs/deeds-plan.md): the good and bad things the
    # player character did, one row each, append-only, written ONLY by `deeds.record`. A
    # plain list, not an ActiveEffect: a deed changes no number in play and grants no state
    # (the owner, 2026-10-08: "i dont want it to affect anything yet"), so it is a record
    # like `xp`. The total is derived (`deeds.total`), never stored. Only the player ever
    # has rows; on everybody else it serialises to nothing.
    deeds: list[dict] = field(default_factory=list)
    # The experience ledger. `xp` is what this character has earned; `xp_value` is what
    # defeating them awards — the bestiary's own column, carried onto the actor so a
    # finished fight can settle up without a lookup into a book the scene may not have.
    xp: int = 0
    xp_value: int = 0
    # The bestiary key this creature was made from, when it was made from one. Its
    # display name is the GM's to change; this is not.
    from_template: str = ""
    # Of the raw material carried, how much of each came back perfect. A subset of
    # `inventory`, never larger than it, and spent first when the pot asks for that herb.
    pristine: dict[str, int] = field(default_factory=dict)
    # When each raw ingredient was picked, as the world clock read at the time. Animal
    # parts have 48 hours and plants a week (rules/herbprep.py), and without a
    # timestamp there is nothing for that clock to count from. Ingredients carried
    # before this existed have no entry and are treated as fresh — a save that
    # retroactively spoiled somebody's satchel would be a worse answer than a lenient
    # one.
    picked_at: dict[str, int] = field(default_factory=dict)
    # Ones that were salted at the time. Preserved material does not spoil at all, and
    # it is recorded per ingredient rather than as a fact about the character because
    # whether you had salt is a question about the moment you picked it up.
    preserved: dict[str, bool] = field(default_factory=dict)
    # Schrödinger's pockets: the kit this creature spawned with, unrolled. Stats
    # resolve at spawn because combat needs them instantly; what is IN the pockets
    # stays a claim ({"kit", "wealth", "pockets"}) until the first time anybody
    # actually looks — loot, steal, trade — and is rolled and emptied into the
    # ordinary purse/inventory then, immutable after. Nothing in the transcript can
    # contradict pockets that were never opened, and the watcher gets the whole
    # player turn to garnish the claim before it collapses.
    kit_pending: dict = field(default_factory=dict)
    # Set once the weapons this body's stat block prints were put on `weapons` and in
    # `equipped` (`take_up_printed_arms`). A marker, not "equipped is None": a riding dog
    # fights with its bite and keeps `equipped` None for good, and a guard robbed of its
    # sap must not have it handed back by the print on the next load.
    print_armed: bool = False
    # The carcass's own record (leatherworking contracts §5.2; rules/harvest.py): the world
    # minute this body died (stamped by `harvest.mark_the_dead` from `Engine._drive`; a
    # carcass is harvestable for 24 hours after it, owner answer 5 of 2026-10-08), and
    # each part taken off it, `{"hide:wolf-pelt": minute}` — plus `danger:<kind>` for a
    # dangerous body's second round, faced once per carcass. On the body, so it goes where
    # the body goes and leaves with it; a part taken never reappears ("six skinnings of one
    # wolf"). Written only when set, so an old save round-trips byte for byte.
    died_at: int | None = None
    harvested: dict[str, int] = field(default_factory=dict)
    spellbook: list[str] = field(default_factory=list)
    # Spell id -> how many copies are prepared. A prepared caster may hold the same spell
    # in several slots, which is why this counts rather than being a set.
    prepared: dict[str, int] = field(default_factory=dict)
    # How many free level-up spells have been written into the book so far (a wizard's
    # two a level: `casting.learning`). A count, not a list, and not the book's length:
    # a spell copied from a scroll is in the book too, and only this says which were the
    # free ones. Settled once for an older save at load (`casting.infer_level_spells_taken`).
    level_spells_taken: int = 0
    # The class levels at which a spontaneous caster has exchanged a known spell (a
    # sorcerer at 4, 6, 8…, a bard at 5, 8, 11…: `casting.swaps`). One swap per such
    # level, so the levels used are the whole record.
    spell_swaps: list = field(default_factory=list)
    # The feats and ability points a level owes, taken so far (`leveling.owed`). Counts,
    # on the spell counter's pattern: what is OWED is worked out from the level and the
    # house rules every time it is asked, and only what has been TAKEN is stored, so a
    # level gained in the night or before this existed is offered the same as one taken
    # from the Class card. Absent reads as zero, and truthfully: until 2026-10-04 no path
    # in the app ever added a feat or an ability point after creation.
    #   level_feats_taken     general feats (odd levels) and homebrew extra feats
    #   bonus_feats_taken     the class's own bonus feats past 1st (a fighter's 2, 4, 6…)
    #   ability_points_taken  +1s placed, the book's every fourth level and homebrew's
    level_feats_taken: int = 0
    bonus_feats_taken: int = 0
    ability_points_taken: int = 0
    # Feat picks given back when a retired feat left the sheet (`feats.RETIRED`, the item
    # creation feats, owner 2026-11-22): `leveling.owed` offers each as one more general
    # feat, taken through `level_feats_taken` like any other. Written only when nonzero.
    feats_refunded: int = 0
    # What this character has learned about herbs (docs/herbalism-revamp-plan.md §8): an
    # ingredient id to {"keys": [property keys], "how": {key: "tasted, day 14"}}. Owned by
    # `rules/herbknowledge.py`, which is the only thing that reads or writes it, so the
    # narrator, the bench and the Journal cannot disagree about what is known.
    herb_known: dict[str, dict] = field(default_factory=dict)
    # Herbalism manuals read, by item id. A manual pays mastery once (§8.4).
    manuals_read: list[str] = field(default_factory=list)
    # Named rules this actor does not play by. Validated against ACTOR_RULES, so a
    # misspelled override fails loudly instead of silently never applying.
    overrides: dict[str, bool] = field(default_factory=dict)
    # Gear that has been hurt, keyed by item name. Slots and `weapons` stay plain strings:
    # an undamaged sword needs no record, and creating one for every item a character owns
    # would put a hardness and a hit point total beside every rope and every torch.
    gear: dict[str, Item] = field(default_factory=dict)
    # World classes run alongside the character class rather than instead of it, and
    # level on what the character does rather than on their experience total. Keyed by
    # track id: {"herbalist": Progress(level=2, mp=7, ...)}.
    world_classes: dict[str, "Progress"] = field(default_factory=dict)
    # Things this character has made, which are also things they can craft *with*. Keyed
    # by base name and concentration, holding a count: three identical teas are a count
    # of three rather than three objects.
    stock: dict[str, "Stock"] = field(default_factory=dict)
    # Raw materials carried, by ingredient id. Foraging fills it; crafting empties it.
    # A plain count rather than an object: a handful of woundwort is a number, and
    # nothing about a raw herb differs from the next one of its kind.
    inventory: dict[str, int] = field(default_factory=dict)
    # Everything else carried, by the name the fiction gave it. Deliberately open: the
    # tables know a longsword and will never know a lucite crystal, and a game in which
    # the GM can only hand over things the Core Rulebook printed is not a game. See
    # `rules/goods.py` — an unknown item is carried and counted, and says plainly that
    # the engine has no rules for it rather than implying that it has.
    goods: dict[str, int] = field(default_factory=dict)
    # Money, by denomination id. The ratios are 1e's because every price in the shipped
    # tables is; only what the coins are *called* belongs to the world.
    purse: dict[str, int] = field(default_factory=dict)
    # Spendable pools: ki, rage rounds, uses per day, and stacks somebody else put here.
    # A pool with `scope: target` sits on the creature it was applied to, which is why
    # these live on the Actor rather than on whoever created them.
    pools: dict[str, "Pool"] = field(default_factory=dict)

    # WHERE this creature is: a place id from `rules.places`, and the one spatial fact
    # the engine holds about anybody. Every tradition that solved presence — Inform's
    # `parent`, Diku's `IN_ROOM`, LambdaMOO's `.location`, Bevy's `ChildOf` — keeps the
    # relation on the contained thing and derives "who is here" from it; storing a
    # roster on the room is the design Bevy shipped and then replaced, because two
    # copies of one fact desynchronise. Written by exactly two doors, `Scene.add` and
    # `Scene.move`; `Scene.actors` is the view of everyone whose `at` is the party's.
    at: str = ""
    # Whether this creature's last Swim check in the water was made, failed, or never
    # asked for. Three states and not a bool, because the Core Rulebook's table has three
    # answers: a made check is treading water, a failed one is floundering, and nobody
    # having asked is a creature simply in the water — weighed down on the bottom, or
    # floundering if it is not. `None` is the ordinary case and the one a save restores.
    swim_check_made: bool | None = None
    # How many rounds this creature has been under without breathing, and how many
    # Constitution checks it has already failed down there. Counters, moved by
    # `Scene.advance` on the clock everything else moves on; the CHECK belongs to the
    # engine, which is the rule `advance` states in its own comment — it rolls dice, and
    # a counter that is right beats a counter that is wrong.
    held_breath_rounds: int = 0
    drown_failures: int = 0
    # Rounds swum since the last hourly fatigue check (CRB Swim: "Each hour that you
    # swim, you must make a DC 20 Swim check or take 1d6 points of nonlethal damage from
    # fatigue"). A counter beside the breath's, moved by `Scene.advance`; the check is
    # `Engine.swim`'s.
    swum_rounds: int = 0
    # World Bible provenance. The rules race and the world's people are different things:
    # Zhilakai is not a PF1e race, so the sheet carries both and neither pretends to be
    # the other.
    world_entity_id: str | None = None
    world_people_id: str | None = None
    heritage: str = ""
    # The name behind the descriptor, and what a stranger would see. `name` is what the
    # panel shows — "the stranger sharing the step" until he gives it — and `true_name`
    # is the one he gives, drawn at spawn or promotion from the world's own pools
    # (`rules/names.py`). Measured 2026-09-18: asked his name, an NPC called himself
    # "the stranger" — our placeholder — because nothing held a real one, and the woman
    # in the doorway was never described because nothing held a face.
    true_name: str = ""
    appearance: str = ""
    # The two domains a cleric took at creation, by name ("Healing", "War"). The lists
    # they grant are derived from the corpus rather than authored (`rules/domains.py`):
    # 153 domains across 452 spells carry their own name and level. Empty for everybody
    # else, and for a cleric made before this existed. Asked for 2026-09-19: "oh i had
    # forgotten domains those need chosen at creation as well."
    domains: list = field(default_factory=list)
    # The answers to the class document's `choices` (`rules/classes.py`), by choice id:
    # {"nature bond": {"option": "animal companion", "pick": "wolf"}}. A domain taken
    # through a choice still lives in `domains` above — that is the store casting reads;
    # this records which option was taken. Added 2026-10-04 for the druid, who was made
    # with no nature's bond at all. Empty for every class that asks nothing.
    class_choices: dict = field(default_factory=dict)
    # Whether a beat has ever said what this person looks like. Reported 2026-09-19:
    # "Drenn Ironvale and the merchant are in scene without having been described." Four
    # writers put people into a scene — the opening companion, the keeper behind a
    # counter, a scheme's cast, the `spawn` op — and the face check covered none of them,
    # because it only ever ran over the phrases booked from THIS turn's prose. So the
    # condition it was meant to ask is held here instead of inferred: not described yet,
    # for as long as that is true, and the first beat in which they act, speak or are
    # addressed owes the description.
    described: bool = False
    # What the page has said this person looks like, at most two sentences, once they
    # have been described — so the description a later beat owes is the one already
    # given, not a fresh one (docs/design-a-truth.md; Lane A writes it). Empty until
    # then, and absent from every sheet saved before it.
    described_as: list[str] = field(default_factory=list)
    # A prepared caster's last chosen spells, spell id -> copies, kept so the next
    # morning's preparation can offer the same day again (docs/design-e-magic.md; Lane E
    # writes it). Not `prepared`: that is what is in the slots now, and it empties as
    # spells are cast.
    loadout: dict[str, int] = field(default_factory=dict)
    # Where this character was before the first turn. The id alone; the
    # modifiers, tags and ties are read live off the document.
    background: str = ""
    # The bound ties, as sentences, once the campaign has begun and the world has
    # supplied the people and places the background only had slots for.
    background_ties: list = field(default_factory=list)
    # Which branch of the class this character follows. A list because a class
    # may let you take more than one — Blood Bending declares four and the
    # player may follow one or several. Empty for every class that has none.
    paths: list[str] = field(default_factory=list)
    race: str = "human"
    # The world whose drafted race this is (its `races.world_key`), when the forge offered
    # one: `race` alone names a registry entry, and a world's goblin is in no registry
    # until the Races bench imports it. Empty for a Core or bench race.
    race_world: str = ""
    # Stated, never guessed. The model called Kesst "him" in one sentence and "her" in
    # the next because nothing on the sheet said, so it invented one each time.
    pronouns: str = "they/them"
    # What the character *is*, as opposed to which words are used about them. These are
    # two different facts and the sheet needed both, measured in play: a character whose
    # narration was in the second person the whole time — "your jaw", "your pectoralis
    # major muscles" — was described with a man's body, and no pronoun appeared anywhere
    # in the paragraph for the pronouns field to have any effect on. The model was never
    # told; it was only ever told which words to say when somebody spoke about her.
    #
    # A word, not a flag: "woman", "man", and whatever a world of winged people or
    # constructs needs. Empty means unstated, which describes most of the bestiary and
    # is not a thing to guess at.
    gender: str = ""

    # NPC stat-block shortcuts. When present these replace *derivation*, not conditions.
    flat_skills: dict[str, int] = field(default_factory=dict)
    flat_saves: dict[str, int] = field(default_factory=dict)
    flat_ac: int | None = None
    flat_attack: int | None = None
    flat_damage: str | None = None
    flat_initiative: int | None = None
    flat_cmd: int | None = None
    # The block's own base attack and CMB (its `base_attack` and `cmb` lines). Until
    # 2026-11-08 both were stripped on import and `flat_attack` — the first weapon's total,
    # Strength, size and all — stood in for each: an ogre's BAB read 7 where the block says
    # 3, its touch attack +11 for +7, and every Large creature's CMB 2 short (ogre 7 for a
    # printed +9). None on a hand-written townsperson and on saves from before, which keep
    # the stand-in (`bab`, `cmb_modifiers`).
    flat_bab: int | None = None
    flat_cmb: int | None = None

    notes: str = ""

    # Worn magic items, keyed by body slot: {"ring": ["ring of protection +1", None]}.
    # A None is an empty slot that exists — the sheet shows it as a blank to fill, which
    # is the point of drawing the slots at all.
    slots: dict[str, list] = field(default_factory=dict)
    # Crafted gear that is being worn, keyed by the item's own name. The slot lists
    # above stay plain strings — every save written so far holds strings, and the sheet
    # page draws them — so the mechanical half lives here beside them rather than
    # replacing them. A string in a slot with no record contributes nothing, which is
    # exactly what a worn item did before this existed; a record whose name has been
    # taken out of every slot contributes nothing either, because `worn_items` asks the
    # slots and not this dict. That is the whole reason to keep them apart: taking a
    # cloak off has to stop the cloak working, and one dict cannot express "owned but
    # not worn" without a second flag nobody would remember to clear.
    worn: dict[str, dict] = field(default_factory=dict)

    # --- body slots ----------------------------------------------------------------

    def slot_list(self, key: str) -> list:
        """The slots of one kind, created at their default count on first access."""
        if key not in SLOTS:
            raise KeyError(f"no such body slot {key!r}")
        if key not in self.slots:
            self.slots[key] = [None] * SLOTS[key]["count"]
        return self.slots[key]

    def add_slot(self, key: str) -> int:
        """Add another slot of this kind. Returns its index."""
        spec = SLOTS[key]
        current = self.slot_list(key)
        if len(current) >= spec["max"]:
            raise IllegalSheet(
                f"{spec['label']}: {self.name} already has {len(current)}, "
                f"which is the most the sheet holds"
            )
        current.append(None)
        return len(current) - 1

    def remove_slot(self, key: str, index: int) -> None:
        current = self.slot_list(key)
        if not 0 <= index < len(current):
            raise IllegalSheet(f"{key}: no slot {index}")
        if len(current) <= 1:
            raise IllegalSheet(f"{SLOTS[key]['label']}: the last slot cannot be removed")
        current.pop(index)

    def set_slot(self, key: str, index: int, item: str | None) -> None:
        current = self.slot_list(key)
        if not 0 <= index < len(current):
            raise IllegalSheet(f"{key}: no slot {index}")
        current[index] = (item or "").strip() or None

    # --- worn gear that does something ------------------------------------------------

    def worn_items(self) -> list[dict]:
        """The crafted records for everything currently in a slot.

        Asks the slots, not the record dict: a cloak in the wardrobe is not a cloak on
        your shoulders, and the difference has to be readable from the sheet's own
        state rather than from a flag somebody has to remember to clear.
        """
        names = {str(w).strip().lower()
                 for slot in self.slots.values() for w in slot if w}
        return [rec for key, rec in self.worn.items() if key in names]

    def wear(self, record: dict, index: int = 0) -> str:
        """Put a crafted item on. Returns the slot it went into.

        The record says which slot it belongs in — a crafted cloak knows it is worn at
        the shoulders — because the alternative is asking the player to classify their
        own loot, which is a question the maker already answered.
        """
        slot = str(record.get("slot") or "").strip().lower()
        name = str(record.get("name") or "").strip()
        if not name:
            raise IllegalSheet("this item has no name to wear")
        # Work In progress is not worn until it is collected (contracts §8.2): a ring on
        # the enchanter's circle. The engine's `wear` asks `inprogress.held_back`; this is
        # the sheet's own door (the Equipment tab's slot items), which did not.
        from . import inprogress

        rid = str(record.get("id") or "").strip().lower()
        for sid, entry in self.stock.items():
            if rid and rid in {str(sid).lower(), str(getattr(entry, "id", "") or "").lower()} \
                    and inprogress.work_of(entry) is not None:
                why = inprogress.held_back(entry, None)
                raise IllegalSheet(f"The {name} is {why}." if why else
                                   f"The {name} is In progress: collect it first.")
        if slot not in SLOTS:
            raise IllegalSheet(f"{name} is not something you wear")
        current = self.slot_list(slot)
        if not 0 <= index < len(current):
            raise IllegalSheet(f"{SLOTS[slot]['label']}: no slot {index}")
        if current[index]:
            raise IllegalSheet(
                f"{SLOTS[slot]['label']} is already holding {current[index]} — "
                f"take that off first")
        current[index] = name
        self.worn[name.strip().lower()] = dict(record)
        return slot

    def refresh_worn(self) -> list[str]:
        """Re-read each worn copy from the pack's record it was copied from (by id), and
        return the names refreshed.

        `wear` keeps a COPY in `worn` (the pack keeps the record), and a bench that
        rewrites the pack's record — a binding collected at the enchanter's, an unbinding,
        a curse lifted — left the copy as it was. Measured by lane E's live check
        (2026-10-06): a sword drawn while its binding was In progress came out of
        Collect still unenchanted in the hand, and stayed so until it was drawn again.
        The pack's record is the one the benches write, so it is the one that wins; a
        record renamed by the bench is re-keyed here and in the slot that names it."""
        from . import forge_items

        by_id: dict[str, dict] = {}
        for item in self.stock.values():
            rec = forge_items.record_of(item)
            if rec is None and (getattr(item, "weapon", None) or getattr(item, "armour", None)):
                rec = item.as_dict()
            rid = str((rec or {}).get("id") or "").strip().lower()
            if rid:
                by_id[rid] = rec
        changed: list[str] = []
        for key, worn in list(self.worn.items()):
            src = by_id.get(str((worn or {}).get("id") or "").strip().lower())
            if src is None or src == worn:
                continue
            new = dict(src)
            new_key = str(new.get("name") or key).strip().lower()
            if new_key != key:
                del self.worn[key]
                for slot in self.slots.values():
                    for i, w in enumerate(slot):
                        if w and str(w).strip().lower() == key:
                            slot[i] = str(new.get("name") or w)
            self.worn[new_key] = new
            changed.append(new_key)
        return changed

    def take_off(self, name: str) -> bool:
        """Remove a worn item from whatever slot holds it. The record is kept: the
        thing still exists, it is simply not being worn, and its effects stop because
        `worn_items` reads the slots."""
        key = str(name or "").strip().lower()
        # A specific cursed item will not come off (`curses.clings`, lane F; read by lane
        # C2): the sheet's own door (the Equipment tab's Take off for a slot item) asks as
        # the engine's ops do, and the refusal is how the curse is found.
        rec = self.worn.get(key)
        if isinstance(rec, dict) and any(
                w and str(w).strip().lower() == key for s in self.slots.values() for w in s):
            from . import curses as curses_mod
            from . import knowledge

            curse = curses_mod.curse_of(rec)
            if curse is not None and curses_mod.clings(rec):
                rid = str(rec.get("id") or rec.get("name") or "")
                new = False
                for holder in self.item_records(rid) or [rec]:
                    new = knowledge.learn_by_use(self, holder, "curse") or new
                label = str(rec.get("name") or key)
                raise IllegalSheet(
                    f"The {label} will not come off {self.name}."
                    + (" " + curses_mod.tell(curse, label.lower(), known=True) if new else ""))
        found = False
        for slot in self.slots.values():
            for i, w in enumerate(slot):
                if w and str(w).strip().lower() == key:
                    slot[i] = None
                    found = True
        return found

    # --- crafted and forged gear (docs/blacksmithing-contracts.md §5) -------------------

    def crafted_record(self, key: str) -> dict | None:
        """The crafted record a word names — by its `id` or its `name` — worn or in the pack.

        Worn first (the copy `wear` keeps), then the pack: a forged record stays on the
        shelf while it is held, so "is it carried" and "is it in hand" agree. A plain jar
        of tea is not a record anybody wields, so only gear records answer (forged, or an
        old record naming a `weapon` or `armour`).
        """
        from . import forge_items

        want = " ".join(str(key or "").split()).lower()
        if not want:
            return None

        def names(rec: dict) -> set[str]:
            return {" ".join(str(rec.get(k) or "").split()).lower() for k in ("id", "name")}

        for rec in self.worn.values():
            if isinstance(rec, dict) and _is_gear_record(rec) and want in names(rec):
                return rec
        for sid, item in self.stock.items():
            rec = forge_items.record_of(item)
            if rec is None:
                if not (getattr(item, "weapon", None) or getattr(item, "armour", None)):
                    continue
                rec = item.as_dict()
            # By its shelf key, its record, or the stock entry's own id: the Equipment tab
            # names a thing by the stock id (`_stock_row`'s "id"), and a forge item kept as
            # a plain Stock rebuilds a record whose id is not that id. Measured in the leather
            # final pass (2026-10-09): the forge's Crude Deer Studded Leather's Wear answered
            # "you are not carrying 'crude-deer-studded-leather#1'" from its own row.
            if (want in (str(sid).lower(), str(getattr(item, "id", "") or "").lower())
                    or want in names(rec)):
                return rec
        return None

    def crafted_records_called(self, word: str) -> list[dict]:
        """Every carried gear record a looser word could mean — "my longsword", "sword" —
        one per thing (a worn copy and its pack record are one sword).

        `crafted_record` matches the id or the whole name and nothing else, and it has to:
        `Actor.weapon("longsword")` asks it, and a loose match there would turn an NPC's
        plain longsword into the forged one in his pack. Measured 2026-10-06 (enchanting
        leftovers): "longsword", "my longsword" and "sword" were all refused as "is not
        carrying" while the Superior Iron Longsword sat in the pack. So the loose reading
        is its own question, asked by the doors a player names a thing at (`wear`) only
        after the exact one and the plain gear have both said no; the caller decides what
        one match, or two, means.

        A possessive or article in front is dropped, and the rest must appear inside the
        record's name or its base ("sword" is in "longsword": the word the player said,
        not a word boundary, because that is how people shorten a weapon's name)."""
        from . import forge_items

        want = " ".join(str(word or "").split()).lower()
        want = re.sub(r"^(?:my|the|his|her|their|its|a|an)\s+", "", want).strip()
        if not want:
            return []
        exact = self.crafted_record(want)
        if exact is not None:
            return [exact]
        out: list[dict] = []
        seen: set[str] = set()

        def consider(rec) -> None:
            if not _is_gear_record(rec):
                return
            rid = str(rec.get("id") or rec.get("name") or "").strip().lower()
            if rid in seen:
                return
            said = {" ".join(str(rec.get(k) or "").split()).lower()
                    for k in ("name", "base", "weapon", "armour")} - {""}
            if any(want in s for s in said):
                seen.add(rid)
                out.append(rec)

        for rec in self.worn.values():
            if isinstance(rec, dict):
                consider(rec)
        for item in self.stock.values():
            rec = forge_items.record_of(item)
            if rec is None and (getattr(item, "weapon", None) or getattr(item, "armour", None)):
                rec = item.as_dict()
            if rec is not None:
                consider(rec)
        return out

    def crafted_weapon_names(self) -> set[str]:
        """Every word a crafted weapon this creature carries answers to — its record's id
        and name, and its shelf key — for the parse gate (`intents.carrying`)."""
        from . import forge_items

        names: set[str] = set()
        for rec in self.worn.values():
            if isinstance(rec, dict) and _is_weapon_record(rec):
                names.update(str(rec.get(k) or "") for k in ("id", "name"))
        for sid, item in self.stock.items():
            rec = forge_items.record_of(item)
            if rec is None and getattr(item, "weapon", None):
                rec = item.as_dict()
            if rec is not None and _is_weapon_record(rec):
                names.update((str(sid), str(rec.get("id") or ""), str(rec.get("name") or "")))
        return {" ".join(n.split()).lower() for n in names if n.strip()}

    def _crafted_weapon(self, key: str) -> dict | None:
        """The weapons-table row for a crafted weapon record, or None (contract §5)."""
        from . import forge_items
        from . import weapons as weapons_mod

        rec = self.crafted_record(key)
        if rec is None or not _is_weapon_record(rec):
            return None
        base_key = str(rec.get("base") if forge_items.is_forged(rec)
                       else rec.get("weapon") or "")
        try:
            row = dict(weapons_mod.get(base_key))
        except KeyError:
            return None
        if "/" in str(row.get("damage") or ""):
            row = dict(row, damage=weapons_mod.first_end_damage(row["damage"]),
                       damage_text=str(row["damage"]))
        if forge_items.is_forged(rec):
            # A layer asleep this instant (a dependent curse out of its situation, an
            # unreliable one rolled off for this swing) is no layer for the row: no keen
            # range, no strikes-as, no riders (`layer_awake`).
            b = self._live_build(rec)
            return _with_layer(forge_items.weapon_row(row, b, rec), b.get("magic"))
        row.update({"name": str(rec.get("name") or row.get("name")),
                    "crafted_record": rec, "crafted_base": str(row.get("id") or base_key),
                    "masterwork": bool(rec.get("masterwork"))})
        from . import magic_layer

        if magic_layer.has_layer(rec) and self.layer_awake(rec):
            lay = layered(rec)
            row["strikes_as"] = sorted(set(row.get("strikes_as") or ())
                                       | set(lay["strikes_as"]))
            return _with_layer(row, lay)
        return row

    def armour_record(self) -> dict | None:
        """The forged suit in the armour slot, when it is the suit being worn.

        `armour` stays the base suit's table key ("chain shirt") so every reader of the
        table — proficiency, the don and doff times, the encumbrance tables — keeps the
        base suit's facts, and the record named in the armour slot says what it was made
        of. A record left in the slot after a plain suit was put on is not worn: its base
        must be the suit `armour` names.
        """
        from . import forge_items

        if self.armour in ("", "none", None):
            return None
        for name in self.slots.get("armor") or ():
            rec = self.worn.get(str(name or "").strip().lower())
            if not forge_items.is_forged(rec) or rec.get("gear") != "armour":
                continue
            kind, key = _armour_key(str(rec.get("base") or ""))
            if (key or str(rec.get("base") or "").lower()) == self.armour:
                return rec
        return None

    def armour_stats(self) -> dict:
        """The worn suit's row: the table's, or a forged suit's numbers from its build —
        armour bonus, max Dex, check penalty, spell failure, weight and the weight class
        it moves as (contract §5)."""
        from . import forge_items

        base = ARMOUR.get(self.armour, ARMOUR["none"])
        rec = self.armour_record()
        if rec is None:
            return base
        return forge_items.armour_row(base, self._live_build(rec))

    def shield_record(self) -> dict | None:
        """The forged shield on the arm, when it is the shield being carried — the armour
        slot's rule (`armour_record`), for the shield slot. `shield` stays the base
        shield's table key ("light shield"), so the hands-clash rule, the donning time and
        proficiency keep the base shield's facts; the record says what it was made of.

        Wave 1 refused a forged shield with a sentence ("forged shields cannot be carried
        into a fight yet") although the bench made them (contracts §12 item 6)."""
        from . import forge_items

        if self.shield in ("", "none", None):
            return None
        for name in self.slots.get("shield") or ():
            rec = self.worn.get(str(name or "").strip().lower())
            if not forge_items.is_forged(rec) or rec.get("gear") != "shield":
                continue
            kind, key = _armour_key(str(rec.get("base") or ""))
            if (key or str(rec.get("base") or "").lower()) == self.shield:
                return rec
        return None

    def shield_stats(self) -> dict:
        """The carried shield's row: the table's, or a forged shield's from its build. Its
        material's AC folds into the SHIELD bonus, as a suit's folds into the armour bonus
        (plan §5.2), so it never meets the shield's own bonus as a second term."""
        from . import forge_items

        base = SHIELDS.get(self.shield, SHIELDS["none"])
        rec = self.shield_record()
        if rec is None:
            return base
        return forge_items.armour_row(base, self._live_build(rec))

    def wielded_record(self) -> dict | None:
        """The crafted weapon record in hand, or None."""
        rec = self.crafted_record(str(self.equipped or "")) if self.equipped else None
        return rec if _is_weapon_record(rec) else None

    def worn_specs_of(self, kind: str, ctx: dict | None = None, ask_when: bool = True,
                      walk: list | None = None) -> list[tuple[dict, str, str]]:
        """Every document of one type that what this creature wears gives it, as
        (spec, the thing's name, origin `item:<id>`).

        The worn readers' one walk (enchanting contracts §4, "worn readers for every worn
        record and catalogue slot item"). Before 2026-10-05 `resistance` and
        `damage_reduction` asked the forged SUIT alone (`_armour_build_specs`): a shield
        of energy resistance, a ring of it from the catalogue and a cloak bound at the
        enchanter's bench were worn and did nothing. Walked here, once, for every reader:

        - the worn suit and shield, through their build (the layer merged in) and the
          layer's `worn` documents;
        - every other worn record — a ring, a cloak — through `magic_layer.record_specs`
          and its layer's `worn` documents (a record with no build);
        - every catalogue item named in a slot, within the slot's rules limit (the third
          ring is worn, not working — `_standing_mods`' rule);
        - the weapon in hand's `wielded` documents (holy's wielder clause, when it is
          built: a sword's own numbers stay on its own swing, `_standing_mods`).

        Read live: take the thing off and its documents are gone from the next read.
        `walk` is a walk already taken (`_worn_walk`) by a caller asking several types.
        """
        out: list[tuple[dict, str, str]] = []
        if ctx is None:
            # A reader with no roll (resistance, SR, fortification) still knows where and
            # when the wearer is (`_situation_ctx`): a dependent curse's clause on worn
            # armour is answered; any other conditional document is dropped, the rule for
            # every clause nothing can evaluate — never applied.
            ctx = self._situation_ctx()
        for s, name, origin, _ in (self._worn_walk() if walk is None else walk):
            if str(s.get("type") or "") != kind:
                continue
            if ask_when and s.get("when") and not _when_holds(s.get("when"), ctx):
                continue
            if guttered(s):
                continue                        # rolled off for this use (`Moment`)
            out.append((s, name, origin))
        return out

    def _worn_walk(self) -> list[tuple[dict, str, str, bool]]:
        """Everything worn and wielded gives, built ONCE per thing, as (doc, name,
        origin, bearer). `bearer` marks the layers' `worn` documents (suit, shield, every
        worn record) and the weapon in hand's `wielded` ones — what a layer, or a curse
        on it, lays on the person rather than on the blow (lane F's blurred sight), which
        `_standing_mods` reads on every roll.

        One walk, each item built once: measured 2026-10-05, a PC in a layered suit with a
        layered sword spent 1.9 ms in each `has_state` (180 µs bare) while the readers
        walked the gear separately and rebuilt each layer several times over."""
        from . import forge_items, magic_layer
        from . import magicitem

        out: list[tuple[dict, str, str, bool]] = []

        def take(specs, name: str, origin: str, bearer: bool = False) -> None:
            out.extend((s, name, str(s.get("origin") or origin), bearer)
                       for s in specs or () if isinstance(s, dict))

        for rec in (self.armour_record(), self.shield_record()):
            if rec is None:
                continue
            b = self._live_build(rec)
            name = str(rec.get("name") or b.get("name") or "armour")
            origin = f"item:{b.get('id')}"
            take(forge_items.roll_specs(b), name, origin)
            take((b.get("magic") or {}).get("worn"), name, origin, True)
        crafted = set(self.worn)
        for rec in self.worn_items():
            if forge_items.is_forged(rec) and rec.get("gear") == "worn":
                # A leatherworker's cloak or boots (leatherworking plan §18.2): its build,
                # as the suit's is read above, so a winter-wolf cloak's cold resistance
                # reaches `resistance` the way a fire-forged shirt's does.
                b = self._live_build(rec)
                name = str(rec.get("name") or b.get("name") or "worn gear")
                origin = f"item:{b.get('id')}"
                take(forge_items.roll_specs(b), name, origin)
                take((b.get("magic") or {}).get("worn"), name, origin, True)
                continue
            if _is_weapon_record(rec) or forge_items.is_forged(rec):
                continue
            name = str(rec.get("name") or "worn gear")
            origin = f"item:{rec.get('id') or name}"
            take(rec.get("specs"), name, origin)
            if rec.get("magic") and magic_layer.has_layer(rec) and self.layer_awake(rec):
                lay = layered(rec)
                take(lay["specs"], name, origin)
                take(lay["worn"], name, origin, True)
        for slot_key, items in self.slots.items():
            limit = SLOT_RULES_LIMIT.get(slot_key, 1)
            for i, item in enumerate(items):
                if not item or i >= limit or str(item).strip().lower() in crafted:
                    continue
                take(magicitem.worn_specs(str(item)), str(item), f"item:{item}")
        held = self.wielded_record()
        if held is not None and held.get("magic") and self.layer_awake(held):
            lay = layer_of(held) or {}
            take(lay.get("wielded"), str(held.get("name") or "the weapon"),
                 f"item:{held.get('id') or held.get('name')}", True)
        return out

    def _layer_trigger_docs(self) -> list[tuple[dict, str, str]]:
        """The layers' `worn` and `wielded` documents (see `_worn_walk`)."""
        return [(d, name, origin) for d, name, origin, bearer in self._worn_walk()
                if bearer]

    def spell_resistance_rating(self, ctx: dict | None = None) -> tuple[int, str]:
        """(SR, whose) — the best of a stat block's printed SR and what is worn (armour
        of spell resistance, CRB: "grants the wearer spell resistance"). SR does not
        stack: the highest applies (CRB, Spell Resistance: "only the highest SR
        applies"). (0, "") for none."""
        best, why = 0, ""
        doc = self._creature_doc() or {}
        try:
            printed = int(doc.get("sr") or 0)
        except (TypeError, ValueError):
            printed = 0
        if printed > best:
            best, why = printed, "its own"
        for e in self.effects:
            if e.kind == "spell_resistance" and int(e.amount or 0) > best:
                best, why = int(e.amount), e.source or e.name
        # An authored `combat_mod` aimed at `spell_resistance` (the vocabulary's own
        # target, effectspec VOCAB) — a buff, a worn document — through the one funnel.
        # Until 2026-10-06 nothing read it: tests/test_three_laws.py carried it on the
        # inert list "until something rolls to overcome SR", and lane C built the roll.
        # The best one applies, as above; SR is never summed.
        # `ctx`: what the spell is (feat loop b2) — Focused Disbelief's SR "applies only
        # against spells ... covered by the Divine Defiance feat", `against: divine_spell`.
        for m in self._buff_mods("combat_mod", "spell_resistance", ctx):
            if m.value > best:
                best, why = int(m.value), m.source
        for spec, name, _ in self.worn_specs_of("spell_resistance"):
            try:
                n = int(spec.get("amount") or 0)
            except (TypeError, ValueError):
                continue                        # "12 + caster_level" is a spell's, unbound
            if n > best:
                best, why = n, f"the {name}"
        # Feat loop b6-partials: lowered for the round (CRB, Spell Resistance: "A creature
        # can voluntarily lower its spell resistance ... a standard action"), an effect's
        # tag on the one ticker; Focused Disbelief's use lays it.
        if best and self.has_state("sr.lowered"):
            return 0, ""
        return best, why

    def fortification(self) -> tuple[int, str]:
        """(percent, whose) — the best worn fortification (CRB: light 25%, moderate 50%,
        heavy 75%). Two suits' chances do not add; the wearer has one body to guard."""
        best, why = 0, ""
        for spec, name, _ in self.worn_specs_of("fortification"):
            n = int(spec.get("percent", 0) or 0)
            if n > best:
                best, why = n, name
        return best, why

    # --- what the pack itself does (plan §12.5) ---------------------------------------

    def carried_effects(self) -> dict[str, tuple[dict, str, str]]:
        """Every `carried` effect the pack holds, by a stable key.

        A forged item's carried riders (`forge_items.build`), and a raw material's own —
        fever skymetal sickens whoever carries it, whether it is a blade or a bar. Keyed
        `item:<id>#<n>` so the same stack held twice is one effect and two different
        items are two."""
        from . import forge_items

        out: dict[str, tuple[dict, str, str]] = {}
        for sid, item in self.stock.items():
            if int(getattr(item, "count", 1) or 0) < 1:
                continue
            rec = forge_items.record_of(item)
            if rec is not None:
                b = built(rec)
                for n, r in enumerate(x for x in b["riders"] if x.get("trigger") == "carried"):
                    out[f"item:{b['id']}#{n}"] = (r, f"item:{b['id']}", b["name"])
                continue
            for mid in getattr(item, "from_materials", None) or ():
                for n, eff in enumerate(forge_items.material_carried_effects(str(mid))):
                    out[f"item:{mid}#{n}"] = (eff, f"item:{mid}",
                                              str(getattr(item, "base", "") or mid))
        return out

    def item_records(self, item_id: str = "") -> list:
        """Every stored copy of a magic item's layer holder: the worn copies (`wear`
        keeps one) and the pack's record or Stock (a forge item kept as a plain Stock
        holds its layer on `Stock.magic`). Each is a dict whose `magic` is the layer —
        the one field a use count is written to, on every copy, so the card, the bench
        and the fight read the same number after a save and a load."""
        from . import forge_items

        want = str(item_id or "").strip().lower()
        out: list = []
        for rec in self.worn.values():
            if isinstance(rec, dict) and isinstance(rec.get("magic"), dict):
                if not want or want in {str(rec.get(k) or "").strip().lower()
                                        for k in ("id", "name")}:
                    out.append(rec)
        for sid, item in self.stock.items():
            rec = getattr(item, "record", None)
            holder = rec if isinstance(rec, dict) and isinstance(rec.get("magic"), dict) \
                else None
            if holder is None and isinstance(getattr(item, "magic", None), dict):
                holder = {"magic": item.magic}
                built = forge_items.record_of(item) or {}
                # The entry's own name when it is no forge item: a bought cloak or a pot of
                # war paint (`magicitem.finished`) is named on its Stock, and "War Paint
                # (Orange)" never matched the slug id `war-paint-orange#1`.
                holder["id"] = built.get("id") or sid
                holder["name"] = built.get("name") or getattr(item, "name", None)
                holder["slot"] = getattr(item, "slot", None)
                holder["_stock_id"] = sid
            if holder is None:
                continue
            if not want or want in {str(sid).lower()} | {
                    str(holder.get(k) or "").strip().lower() for k in ("id", "name")}:
                out.append(holder)
        return out

    def reset_item_uses(self) -> None:
        """Every magic item's per-day use counts back to nothing (a new day) — and a
        power good for one use only stays spent.

        This wiped every count, so a `uses: "once"` power came back each dawn: measured on
        0.2.23 (review, 2026-10-30), six colours of war paint bound on a ring re-armed
        daily and held AC 15→18, speed 30→60, DR 1, +5 Perception and blur for good, for
        about 6,300 gp. The book's paint is "one dose"; the Core elixirs share the row
        shape. A count is kept when its power says `once` (the layer's row, read live)."""
        from . import magic_layer

        for holder in self.item_records():
            m = holder.get("magic")
            if not (isinstance(m, dict) and m.get("uses")):
                continue
            # A wand's charges are a count too, never a day's (`spellitems`, CRB Wands).
            once = {str(p.get("key")) for p in (magic_layer.layer(holder).get("powers")
                                                 or ())
                    if str(p.get("uses") or "").strip().lower() in ("once", "charges")}
            m["uses"] = {k: v for k, v in m["uses"].items() if k in once}
        # The forge's limited finishes by the same rule (`finish_uses.new_day`): a wyroot
        # haft's daily spark back, a spent blanch still spent.
        from . import finish_uses

        finish_uses.new_day(self)

    def worn_effects(self) -> dict[str, tuple[dict, str, str]]:
        """What worn things grant as standing effects, by a stable key — today fast
        healing (a ring of regeneration's kin), which needs the round clock and so cannot
        be a live read the way a modifier is. Keyed `worn:<origin>#<type>#<n>` so the same
        item worn twice is one effect and taking it off is that effect gone
        (`sync_carried`, the carried mechanism the plan named for `worn`, §8.1)."""
        out: dict[str, tuple[dict, str, str]] = {}
        for kind in ("fast_healing",):
            for n, (spec, name, origin) in enumerate(self.worn_specs_of(kind)):
                out[f"worn:{origin}#{kind}#{n}"] = (spec, origin, name)
        # A daily price for wearing or wielding it — a curse's save each day (lane F,
        # `periodic: "day"`): the carried mechanism's day effect, run by the one
        # periodic executor (`run_periodic("day")`).
        for kind in ("save_gate", "ability_damage"):
            for n, (spec, name, origin) in enumerate(self.worn_specs_of(kind)):
                if str(spec.get("periodic") or "").lower() == "day":
                    out[f"worn:{origin}#{kind}#{n}"] = (spec, origin, name)
        # A condition that strikes its bearer once a day at a moment of its own (the
        # stunning drawback: "stunned for 1d4 rounds ... randomly, 1/day", CRB): a standing
        # effect holding the day's moment, which the scene's clock fires
        # (`Scene._curse_strikes`).
        for n, (spec, name, origin) in enumerate(self.worn_specs_of("apply_condition")):
            if str(spec.get("periodic") or "").lower() == "day":
                out[f"worn:{origin}#strike#{n}"] = (spec, origin, name)
        return out

    def race_effects(self) -> dict[str, tuple[dict, str, str]]:
        """What the race document grants as standing effects, in `worn_effects`' shape —
        today fast healing (`races.fast_healing`), which needs the round clock exactly as
        a ring's does. Keyed `race:<id>#fast_healing#<n>` so a card edited from 2 to 5 is
        the old effect gone and the new one granted, and a race without it holds nothing.

        Measured 2026-10-09 on the owner's asura: a homebrew race card with fast healing,
        and nothing on the save ever healed a point of it — the race's tag was asked by
        `has_state` and by nobody with a clock."""
        from . import races as races_mod

        doc = self._race_doc()
        n = races_mod.fast_healing(doc)
        if n <= 0:
            return {}
        rid = str((doc or {}).get("id") or self.race or "race")
        name = str((doc or {}).get("name") or self.race or "race")
        return {f"race:{rid}#fast_healing#{n}": ({"type": "fast_healing", "amount": n},
                                                f"race:{rid}", name)}

    def sync_carried(self, dice=None, only_heals: bool = False) -> list[dict]:
        """Grant what the pack grants, take back what left it — through the one applicator.

        Fever skymetal in the pack is a sickened condition with `origin: item:<id>`; the bar sold
        or dropped is the condition removed, and a carried effect with a `duration` then
        LINGERS that long ("sickened while carried and for 1d4 hours after", plan §5.4) as
        a timed copy the ticker expires. Returns one record per change, in the shapes
        `_ward_tell` already says (law 3: every application is a tell).

        `only_heals`: the standing fast healing alone (worn or racial), for `Scene.advance`
        to settle BEFORE it heals a stretch. Its ordinary sync comes at the stretch's end,
        so the first wait of a session healed nothing: measured live 2026-10-09, a
        homebrew race with fast healing 5 waited a minute at 2/9 and stood at 2/9, granted
        the effect only as the minute closed. Everything else keeps its place at the end —
        a lingering condition noticed early would be ticked by the stretch it began after.
        """
        # A class's prohibition first (the druid's metal, `classfeatures.settle`): what is
        # worn decides it like what is carried decides the rest, and this is the pass every
        # batch's end and every stretch of the clock already makes. Settled, not told:
        # `Scene.advance` calls this too and most of its callers drop what it says, so the
        # sentence waits for the batch's end (`Engine._carried_settles` tells it).
        from . import classfeatures as _classfeatures

        _classfeatures.settle(self, tell=False)
        # Rust on a suit no longer worn leaves with the suit (`casting.settle_rust`).
        from . import casting as _casting

        out: list[dict] = list(_casting.settle_rust(self))
        want = self.carried_effects()
        want.update(self.worn_effects())
        want.update(self.race_effects())
        have = {str(e.payload.get("carried_key")): e for e in self.effects
                if isinstance(e.payload, dict) and e.payload.get("carried_key")}
        if only_heals:
            def heals(key: str) -> bool:
                return "#fast_healing#" in key
            want = {k: v for k, v in want.items() if heals(k)}
            have = {k: v for k, v in have.items() if heals(k)}
        for key, (eff, source, item_name) in want.items():
            if key in have:
                continue
            kind = str(eff.get("type") or "")
            if kind == "fast_healing" and key.startswith("race:"):
                # The race's own (`race_effects`): the same standing effect a ring's is,
                # run by the same executor, granted and taken back by the same door.
                amount = int(eff.get("amount") or 0)
                self.apply_effect(ActiveEffect(
                    name=f"Fast healing {amount} ({item_name})", kind="trait", key=key,
                    source=source, origin=source,
                    payload={"carried_key": key, "carried_from": item_name, "race": True},
                    periodic=[{"per": "round", "heal": amount}]))
                out.append({"kind": "trait", "ref": self.ref, "what": item_name,
                            "grants": f"fast healing {amount}"})
                continue
            if kind == "fast_healing" and key.startswith("worn:"):
                # A worn item's fast healing (enchanting contracts §4, plan §8.4): a
                # standing effect whose per-round heal the one periodic executor runs
                # (`run_periodic`), granted with the item and removed with it.
                try:
                    amount = int(eff.get("amount") or 0)
                except (TypeError, ValueError):
                    continue
                if amount <= 0:
                    continue
                self.apply_effect(ActiveEffect(
                    name=f"fast healing {amount} ({item_name})", kind="worn", key=key,
                    source=source, origin=source,
                    payload={"carried_key": key, "carried_from": item_name, "worn": True},
                    periodic=[{"per": "round", "heal": amount}]))
                out.append({"kind": "worn", "ref": self.ref, "what": item_name,
                            "grants": f"fast healing {amount}"})
                continue
            if kind == "apply_condition" and key.startswith("worn:") and "#strike#" in key:
                # Held, not yet struck: the moment is rolled by the scene's clock and the
                # stun lands through this applicator then (`Scene._curse_strikes`). Said
                # when it strikes and not now — a hidden curse announced on the draw
                # would name what the bench kept hidden (law 3, `curses.tell`).
                cond = str(eff.get("target") or eff.get("condition") or "").strip().lower()
                if not cond:
                    continue
                self.apply_effect(ActiveEffect(
                    name=f"wielding the {item_name}" if eff.get("trigger") == "wielded"
                    else f"wearing the {item_name}",
                    kind="worn", key=key, source=source, origin=source,
                    payload={"carried_key": key, "carried_from": item_name, "worn": True,
                             "strikes": {"condition": cond,
                                         "duration": eff.get("duration") or {}},
                             "due": {}}))
                continue
            if kind == "apply_condition":
                cond = str(eff.get("target") or eff.get("condition") or "").strip().lower()
                if not cond:
                    continue
                from . import states

                self.apply_effect(ActiveEffect(
                    name=CONDITIONS.get(cond, {}).get("name", cond.title()), kind="condition",
                    key=cond, source=source, origin=source, tags=states.tags_for(cond),
                    payload={"carried_key": key, "carried_from": item_name,
                             "linger": eff.get("duration") or eff.get("linger")}))
                out.append({"kind": "condition", "ref": self.ref, "condition": cond,
                            "from": f"the {item_name} carried"})
            elif kind in ("save_gate", "ability_damage"):
                # A daily price for carrying it (viridium's leprosy save unless kept in a
                # lead-lined scabbard): a standing effect whose per-day work the periodic
                # executor runs (`run_periodic`).
                worn = key.startswith("worn:")
                self.apply_effect(ActiveEffect(
                    name=f"{'wearing' if worn else 'carrying'} the {item_name}",
                    kind="worn" if worn else "carried", key=key,
                    source=source, origin=source,
                    payload={"carried_key": key, "carried_from": item_name,
                             **({"worn": True} if worn else {})},
                    periodic=[{"per": "day", "effect": {
                        k: v for k, v in eff.items()
                        if k not in ("trigger", "origin", "source", "book", "periodic")}}]))
                out.append({"kind": "worn", "ref": self.ref, "what": item_name,
                            "grants": "a toll each day"} if worn else
                           {"kind": "carried", "ref": self.ref, "what": item_name})
        for key, e in have.items():
            if key in want:
                continue
            self.remove_effects(match=lambda x, e=e: x is e)
            if e.payload.get("strikes"):
                continue                # never said on: a hidden stun says nothing going
            if e.payload.get("race"):
                out.append({"kind": "effect_ended", "ref": self.ref, "what": e.name})
                continue
            how = "worn" if e.payload.get("worn") else "carried"
            out.append({"kind": "effect_ended", "ref": self.ref,
                        "what": f"{e.name} (the {e.payload.get('carried_from') or 'item'} "
                                f"is no longer {how})"})
            rounds = _rounds_of(e.payload.get("linger"), dice)
            if rounds and e.kind == "condition":
                self.apply_effect(ActiveEffect(
                    name=e.name, kind="condition", key=e.key, source=f"{e.source}:linger",
                    origin=e.origin, tags=tuple(e.tags), duration="rounds",
                    rounds_left=rounds))
                out.append({"kind": "condition", "ref": self.ref, "condition": e.key,
                            "from": f"the {e.payload.get('carried_from') or 'item'}, "
                                    f"lingering for {_said_rounds(rounds)}"})
        return out

    # --- the periodic executor (plan §12.6) ------------------------------------------

    def bleed_groups(self) -> list[dict]:
        """Every bleed on this body, counted the way the book counts them.

        CRB Appendix 2, Bleed: "Bleed effects do not stack with each other unless they
        deal different kinds of damage. When two or more bleed effects deal the same kind
        of damage, take the worse effect." A source that says otherwise is one group:
        wounding's "multiple hits from a wounding weapon increase the bleed damage" (CRB,
        magic weapon special abilities) is laid with `stacking: "stack"` under the one
        origin (`Engine._magic_riders`), so its hits add up inside the group and the
        group competes as one bleed. Every other bleed is a group of its own.

        Each group: {"type", "mean", "said", "effects"}; `mean` is the average of its
        dice, the measure "worse" is judged by.
        """
        from . import states

        groups: dict = {}
        for e in self.effects:
            if not any(states.matches(str(t), "state.wound.bleeding") for t in e.tags):
                continue
            for p in e.periodic or ():
                if "damage" not in p:
                    continue
                dtype = normalise_damage_type(
                    str(p.get("damage_type") or p.get("type") or "untyped"))
                key = ((dtype, e.origin or e.source) if e.stacking == "stack"
                       else (dtype, id(e)))
                g = groups.setdefault(key, {"type": dtype, "mean": 0.0, "amounts": [],
                                            "effects": []})
                g["mean"] += _mean_amount(p.get("damage"))
                g["amounts"].append(p.get("damage"))
                if e not in g["effects"]:
                    g["effects"].append(e)
        for g in groups.values():
            amounts = g.pop("amounts")
            ints = [a for a in amounts if isinstance(a, int) or str(a).isdigit()]
            g["said"] = (str(sum(int(a) for a in ints)) if len(ints) == len(amounts)
                         else " + ".join(str(a) for a in amounts))
        return list(groups.values())

    def running_bleeds(self) -> list[dict]:
        """The bleed groups that run: the worst of each kind of damage (`bleed_groups`).

        One rule asked by the executor, so it no longer matters who laid which bleed
        first. Until 2026-11-08 the three writers each had their own (ponytail audit):
        a creature's bleed replaced every other bleed when it was worse than any ONE of
        them, wounding added to whatever was there, and a flask's bleed just added — a
        flask's 1 and a claw's 3 bled 4, or 3, depending on which landed last.
        """
        best: dict[str, dict] = {}
        for g in self.bleed_groups():
            if g["type"] not in best or g["mean"] > best[g["type"]]["mean"]:
                best[g["type"]] = g
        return list(best.values())

    def run_periodic(self, per: str = "round", times: int = 1, dice=None,
                     elapsed: bool = False) -> list[dict]:
        """Run every standing effect's `periodic` work that falls on this clock.

        `ActiveEffect.periodic` was schema-ready with one consumer (`spend_pool`, the
        rage's upkeep, which `Scene._drain_periodic` still owns) — the ledger's "promised,
        not built". Troll blood's fast healing needed it. Each entry says `per` ("round",
        the default, or "day") and one of:

        - `heal`: an amount or dice — hit points restored, never past the maximum;
        - `damage`: dice, with `damage_type` — through `take_damage`, so resistance,
          DR and temporary hit points apply in 1e's order;
        - `effect`: a `save_gate` or `ability_damage` document (a carried price).

        `times` runs a day's work once per day crossed. Returns `_ward_tell`-shaped
        records, one per thing that happened: law 3, every application is a tell, and an
        application that changed nothing (healing at full hit points) is not one.

        `elapsed`: the rounds of a stretch of time passing out of a fight (`Scene.advance`
        — a wait, a walk, a night), run as the HEALS only, each effect for no more rounds
        than it still had to run. Fast healing "regains hit points at an exceptional rate,
        usually 1 or more hit points per round" (Bestiary, universal monster rules) — per
        round of TIME, not per round of combat; before 2026-10-09 it ran only on played
        rounds, so a ring of it, a troll-marrow draught and a race's fast healing healed
        nothing across a ten-minute wait or a night. Damage stays with played rounds
        (`Scene.advance`'s docstring: time passing must not roll thousands of saves),
        and so do the day's tolls, which have their own clock.
        """
        out: list[dict] = []
        times = max(0, int(times or 0))
        if not times:
            return out
        if per == "day":
            # A magic item's daily powers come back with the day (enchanting contracts
            # §4: "`run_periodic("day")` resets the counts") — the clock's own day
            # boundary, so there is no second ticker for item uses.
            self.reset_item_uses()
        # Bleed takes the worse, whatever order the bleeds arrived in (`running_bleeds`):
        # the ones that lose run nothing this round, and stay to be stopped with the rest.
        bleeds = {id(e) for g in self.bleed_groups() for e in g["effects"]}
        running = {id(e) for g in self.running_bleeds() for e in g["effects"]}
        before = (self.hp, self.nonlethal)
        for e in list(self.effects):
            for p in list(e.periodic or ()):
                if str(p.get("per") or "round").lower() != per or "spend_pool" in p:
                    continue
                if "damage" in p and id(e) in bleeds and id(e) not in running:
                    continue
                # An affliction runs over a stretch of time as well as in played rounds:
                # a disease's "1/day" is a day of the clock, and a poison's "1/minute for
                # 6 minutes" six minutes of it. Its own count bounds the saves, so a
                # night's 4,800 rounds are a handful of saves, not 4,800 (`_afflicted`).
                source = e.name or e.source or "an effect"
                if "upkeep_nonlethal" in p:
                    # A price paid "per turn" (the blood armament's special abilities,
                    # owner ask 2026-11-26 A2): a played round pays it, non-lethal, past
                    # damage reduction as every price is (`Engine._pay_hp_cost`). A
                    # stretch of time has no turns to pay in, and a body that is down
                    # cannot hold it, so either lets it go — told, not silent.
                    if elapsed or self.is_down or (
                            p.get("while") and not self.has_condition(str(p["while"]))):
                        if self.remove_effects(match=lambda x, e=e: x is e):
                            out.append({"kind": "effect_ended", "ref": self.ref,
                                        "what": source, "origin": e.origin})
                        break
                    paid = sum(_amount_of(p["upkeep_nonlethal"], dice)
                               for _ in range(times))
                    if paid > 0:
                        self.take_nonlethal(paid)
                        out.append({"kind": "upkeep_paid", "ref": self.ref,
                                    "amount": paid, "source": source, "origin": e.origin,
                                    "nonlethal": self.nonlethal})
                    continue
                if elapsed and "heal" not in p and "affliction" not in p:
                    continue
                if isinstance(p.get("affliction"), dict):
                    if e in self.effects:
                        out.extend(self._afflicted(e, p["affliction"], times, dice))
                    continue
                if "heal" in p:
                    runs = times
                    if elapsed and e.duration == "rounds" and e.rounds_left is not None:
                        # A draught's ten rounds heal ten rounds' worth of a long wait.
                        runs = min(runs, max(0, int(e.rounds_left)))
                    # What there is left to mend, so a night is not 4,800 rolls of 1d4:
                    # every point past it is healing with nowhere to land.
                    room = max(0, self.hp_max - self.hp) + max(0, self.nonlethal)
                    total = 0
                    for _ in range(runs):
                        if elapsed and total >= room:
                            break
                        total += _amount_of(p.get("heal"), dice)
                    had = self.nonlethal
                    healed = self.heal(total) if total > 0 and not self.is_dead else 0
                    # The dying stop dying, as a cure's do (`after_healing`, the one
                    # rule) — "fast healing continues to function (even at negative hit
                    # points) until a creature dies" (Bestiary), so a point of it below
                    # zero stabilises and a rise to 0 wakes them disabled.
                    lifted, written = self.after_healing(healed) if healed else ([], [])
                    # Fast healing is magic too, and "not even magic" mends what thirst
                    # or hunger holds (CRB p.444): a refusal is a thing that happened,
                    # so it is a record even when nothing else was restored.
                    from . import survival as _survival

                    held = _survival.unmended(self, total, had) \
                        if total > 0 and not self.is_dead else ""
                    if healed or held:
                        rec = {"kind": "heal", "ref": self.ref, "amount": healed,
                               "source": source, "origin": e.origin}
                        if held:
                            rec["unmended"] = held
                        out.append(rec)
                    out.extend({"kind": "condition", "ref": self.ref, "condition": k,
                                "from": "hit points"} for k in written)
                elif "damage" in p:
                    dtype = str(p.get("damage_type") or p.get("type") or "untyped")
                    # `times_left`: a burn that fires a counted number of times and then
                    # goes out (alchemist's fire's "round following", `Engine._op_burn`).
                    # Counted here rather than by the effect's clock because the round's
                    # tick runs BEFORE this executor at the top of a round
                    # (`Scene._next_able`): a one-round clock expired the fire before it
                    # ever burned.
                    # Capped in its own name: this reassigned `times` itself, so a burn
                    # with one fire left capped every entry after it in the same call —
                    # a two-day stretch ran the next effect's day once.
                    fires = times
                    if "times_left" in p:
                        fires = min(times, max(0, int(p.get("times_left") or 0)))
                    # `schedule`: a curve, one entry per firing, taken from the front —
                    # heat metal's 1d4, 2d4, 2d4, 2d4, 1d4, 0 (CRB), chill metal's the same
                    # in cold (leatherworking plan §18.5, `casting.metal_curve`). `damage`
                    # is the entry for this firing; the list running out ends the effect,
                    # as `times_left` does.
                    sched = p.get("schedule")
                    if isinstance(sched, list):
                        due = sched[:fires]
                        del sched[:fires]
                        total = sum(_amount_of(x, dice) for x in due)
                    else:
                        total = sum(_amount_of(p.get("damage"), dice) for _ in range(fires))
                    if total > 0:
                        d = self.take_damage(total, dtype)
                        out.append({"kind": "damage", "ref": self.ref,
                                    "amount": int(d.get("taken", total) or 0),
                                    "type": normalise_damage_type(dtype), "source": source,
                                    "origin": e.origin, "hp_after": self.hp,
                                    "hp_max": self.hp_max})
                    spent = ("times_left" in p and max(
                        0, int(p.get("times_left") or 0) - fires) <= 0) or (
                        isinstance(sched, list) and not sched)
                    if "times_left" in p:
                        p["times_left"] = max(0, int(p.get("times_left") or 0) - fires)
                    if spent:
                        if self.remove_effects(match=lambda x, e=e: x is e):
                            out.append({"kind": "effect_ended", "ref": self.ref,
                                        "what": e.name or "the fire",
                                        "origin": e.origin})
                elif isinstance(p.get("shed_save"), dict):
                    # Feat loop b7-small: a temporary negative level's "new saving throw to
                    # remove the negative level each day" (rules/drain.py), made with
                    # the body's own modifiers, the levels' penalties among them.
                    from .dice import d20_succeeds

                    want = p["shed_save"]
                    if dice is None:
                        continue
                    for _ in range(times):
                        roll = dice.d20(self.save_modifiers(str(want.get("save") or "fort")),
                                        label=f"Fortitude save to shed a {source}",
                                        visibility="hidden")
                        if d20_succeeds(roll, int(want.get("dc") or 0)):
                            if self.remove_effects(match=lambda x, e=e: x is e):
                                out.append({"kind": "effect_ended", "ref": self.ref,
                                            "what": source, "origin": e.origin,
                                            "roll": roll.total, "dc": want.get("dc")})
                            break
                        if want.get("or_permanent"):
                            # Energy drain (UMR): "a failure makes it permanent" — the one
                            # save spent, the level kept with no save left to make.
                            e.periodic = [q for q in e.periodic if q is not p]
                            e.payload = dict(e.payload or {}, permanent=True)
                            out.append({"kind": "negative_level_permanent", "ref": self.ref,
                                        "what": source, "origin": e.origin,
                                        "roll": roll.total, "dc": want.get("dc")})
                            break
                elif isinstance(p.get("effect"), dict):
                    for _ in range(times):
                        out.extend(self._periodic_effect(p["effect"], source, e.origin, dice))
        # What the round's damage did to the ladder. A burn, a bleed, a poison's damage
        # and Constitution damage all took hit points here and nothing asked the
        # thresholds until 2026-11-08 (ponytail audit #2): a thug at 1 hit point burnt
        # for 6d6 lay at -21 with no condition, neither dying nor dead, and a player at
        # -5 could still act. Asked only when the totals moved, so an unhurt body's round
        # never writes a rung it did not earn this round.
        if (self.hp, self.nonlethal) != before:
            out.extend(self.hp_state_records())
        return out

    def _periodic_effect(self, spec: dict, source: str, origin: str, dice) -> list[dict]:
        """One `save_gate` or `ability_damage` document, run by the clock. A save is
        rolled with this body's own modifiers and the d20's face read by
        `dice.d20_succeeds` (CRB p.180); with no dice to roll nothing happens, said by
        nothing rather than guessed."""
        kind = str(spec.get("type") or "")
        if dice is None:
            return []
        if kind == "ability_damage":
            ab = str(spec.get("target") or "con").lower()[:3]
            n = _amount_of(spec.get("dice") or spec.get("amount"), dice)
            if n > 0:
                self.damage_ability(ab, n)
                # A score taken to 0 has its own consequence (Constitution is death), as
                # the ability-damage op and an affliction's strike already ask; a carried
                # price that ran a body's Constitution out left it alive (ponytail #2).
                return [{"kind": "ability_damage", "ref": self.ref, "amount": n,
                         "ability": ab, "source": source, "origin": origin}] + [
                    {"kind": "condition", "ref": self.ref, "condition": c,
                     "from": f"{ABILITY_FULL.get(ab, ab)} 0"}
                    for c in self.ability_zero_effects()]
            return []
        if kind != "save_gate":
            return []
        from .dice import d20_succeeds

        save = str(spec.get("target") or "fort").lower()[:4]
        save = {"fortitude": "fort", "reflex": "ref"}.get(save, save)
        try:
            dc = int(spec.get("dc"))
        except (TypeError, ValueError):
            return []
        roll = dice.d20(self.save_modifiers(save), label=f"{save.title()} save ({source})",
                        visibility="hidden")
        if d20_succeeds(roll, dc):
            return [{"kind": "ward_saved", "ref": self.ref, "source": source,
                     "roll": roll.total, "dc": dc}]
        out: list[dict] = []
        for branch in spec.get("on_failure") or ():
            if isinstance(branch, dict):
                if branch.get("type") == "apply_condition":
                    cond = str(branch.get("target") or "").strip().lower()
                    if cond:
                        from . import states

                        self.apply_effect(ActiveEffect(
                            name=CONDITIONS.get(cond, {}).get("name", cond.title()),
                            kind="condition", key=cond, source=source, origin=origin,
                            tags=states.tags_for(cond)))
                        out.append({"kind": "condition", "ref": self.ref,
                                    "condition": cond, "from": source})
                else:
                    out.extend(self._periodic_effect(branch, source, origin, dice))
        return out

    # --- afflictions: a poison or a disease in the body --------------------------------
    #
    # Core Rulebook, Afflictions (pp. 555-557, aonprd.com/Rules.aspx?ID=417): "All
    # afflictions grant a saving throw when they are contracted. If successful, the
    # creature does not suffer from the affliction"; then a periodic save on its frequency
    # ("after the onset time, if the affliction has any") until "a number of saving throws
    # ... made consecutively" cures it, or a poison's "1/round for 6 rounds" runs out. The
    # contraction is the engine's (`Engine._rider_affliction`, on the hit); everything
    # after it is this executor's, on the one periodic clock, so a fever keeps its course
    # across a night's rest and a save and load.

    # The executor's clock is rounds: a disease's "1/day" waits 14,400 of them, which a
    # stretch of time spends in one subtraction (`Scene.advance` passes the stretch's
    # rounds), never 14,400 iterations.
    AFFLICTION_ROUNDS: ClassVar[dict] = {"round": 1, "minute": 10, "hour": 600, "day": 14400,
                         "week": 100800}

    def take_affliction(self, aff: dict, *, name: str, source: str, origin: str,
                        onset_rounds: int, every_rounds: int, limit: int | None,
                        dose_extends: int = 0) -> tuple["ActiveEffect", bool]:
        """Put a contracted affliction on this body, or add a dose to the one it has.

        Returns (the effect, whether it was a second dose). A second dose of the same
        poison "extends the total duration of the poison (as noted under frequency) by half
        its total duration" and "increases the DC to resist the poison by +2" (CRB,
        Poison, p.557) — `dose_extends` is that half, worked out by the caller from the
        printed limit. A disease already carried is not caught twice.
        """
        from . import states

        kind = str(aff.get("kind") or "poison")
        key = "diseased" if kind.startswith(("disease", "curse")) else "poisoned"
        ident = f"{origin}|{name}"
        have = next((e for e in self.effects if e.kind == "affliction"
                     and (e.payload or {}).get("id") == ident), None)
        if have is not None:
            if key == "poisoned":
                held = have.payload.setdefault("affliction", {})
                held["dc"] = int(held.get("dc") or 0) + 2
                for p in have.periodic:
                    step = p.get("affliction")
                    if isinstance(step, dict) and step.get("left") is not None:
                        step["left"] = int(step["left"]) + max(0, int(dose_extends))
            return have, True
        eff = ActiveEffect(
            name=name, kind="affliction", key=key, source=source, origin=origin,
            tags=states.tags_for(key),
            payload={"id": ident, "affliction": dict(aff),
                     # Feat loop b4-maneuver: when it was taken, for Siphon Poison's "within
                     # the first 2 rounds" (rules/maneuver_feats.py `contracted_at`).
                     **_contracted_at()},
            periodic=[{"per": "round", "affliction": {
                "wait": max(1, int(onset_rounds or every_rounds)),
                "every": max(1, int(every_rounds)),
                "left": None if limit is None else max(0, int(limit)),
                "streak": 0}}])
        self.apply_effect(eff)
        return eff, False

    def _afflicted(self, e: "ActiveEffect", step: dict, times: int, dice) -> list[dict]:
        """The affliction's saves that fall due in `times` rounds, each one rolled.

        A made save counts toward the cure ("2 consecutive saves") and a failed one resets
        the count and does the effect again. A counted frequency ("for 6 rounds") ends it
        when it runs out. While the body is immune — delay poison's "does not affect it
        until the spell ends", a periapt of health — the saves are not made and nothing is
        counted: the affliction is held, not spent."""
        from . import states
        from .dice import d20_succeeds, natural_said

        out: list[dict] = []
        if dice is None:
            return out
        aff = (e.payload or {}).get("affliction") or {}
        kind = "disease" if e.key == "diseased" else "poison"
        save = str(aff.get("save") or "fort")
        remaining = max(0, int(times or 0))
        while remaining > 0 and e in self.effects and not self.is_dead:
            wait = max(1, int(step.get("wait") or step.get("every") or 1))
            if wait > remaining:
                step["wait"] = wait - remaining
                break
            remaining -= wait
            step["wait"] = max(1, int(step.get("every") or 1))
            if states.immune_to(self, kind):
                continue
            dc = int(aff.get("dc") or 10)
            roll = dice.d20(self.save_modifiers(save, {"against": kind}),
                            label=f"{SAVES.get(save, save)} save against {e.name}",
                            visibility="hidden")
            # A healer's treatment helps the one save it was made for (rules/bodyskills.py).
            from .bodyskills import spend_treatment

            spend_treatment(self, kind)
            made = d20_succeeds(roll, dc)
            step["streak"] = int(step.get("streak") or 0) + 1 if made else 0
            cure = aff.get("cure")
            out.append({"kind": "affliction_save", "ref": self.ref, "what": e.name,
                        "made": made, "roll": roll.total, "dc": dc,
                        "natural": natural_said(roll, dc), "streak": step["streak"],
                        "cure": cure, "origin": e.origin, "affliction": kind})
            if made and cure and step["streak"] >= int(cure):
                out.extend(self.end_affliction(e, "cured"))
                break
            if not made:
                out.extend(self.affliction_strikes(e, dice))
            if step.get("left") is not None:
                step["left"] = int(step["left"]) - 1
                if step["left"] <= 0 and e in self.effects:
                    out.extend(self.end_affliction(e, "ran its course"))
                    break
        return out

    def affliction_strikes(self, e: "ActiveEffect", dice) -> list[dict]:
        """What one failed save against this affliction does: each printed effect, through
        the doors that already exist — `damage_ability` (Constitution takes its hit points
        with it), `take_damage`, `add_condition`. A condition the print gives a length is
        held that long; one it gives none ("target is fatigued") is held while the
        affliction runs and goes with it (`end_affliction`). Immunities are asked per
        effect: an undead body takes no Constitution damage from a ghoul's fever."""
        from . import states

        aff = (e.payload or {}).get("affliction") or {}
        out: list[dict] = []
        before = (self.hp, self.nonlethal)
        for eff in aff.get("effects") or ():
            if self.is_dead:
                break
            if eff.get("ability"):
                ab, drain = str(eff["ability"]), bool(eff.get("drain"))
                refused = states.ability_harm_refused(self, ab, drain)
                if refused:
                    out.append({"kind": "affliction_resisted", "ref": self.ref,
                                "what": e.name, "why": refused,
                                "harm": f"{ABILITY_FULL.get(ab, ab)} "
                                        f"{'drain' if drain else 'damage'}"})
                    continue
                n = _amount_of(eff.get("dice"), dice)
                if n <= 0:
                    continue
                res = self.damage_ability(ab, n, drain=drain)
                out.append({"kind": "ability_damage", "ref": self.ref, "amount": n,
                            "ability": ab, "drain": drain, "source": e.name,
                            "origin": e.origin, "score": res["score"]})
                for c in self.ability_zero_effects():
                    out.append({"kind": "condition", "ref": self.ref, "condition": c,
                                "from": f"{ABILITY_FULL.get(ab, ab)} 0"})
            elif eff.get("damage"):
                n = _amount_of(eff["damage"], dice)
                if n > 0:
                    dtype = str(eff.get("type") or "untyped")
                    d = self.take_damage(n, dtype)
                    out.append({"kind": "damage", "ref": self.ref,
                                "amount": int(d.get("taken", n) or 0),
                                "type": normalise_damage_type(dtype), "source": e.name,
                                "origin": e.origin, "hp_after": self.hp,
                                "hp_max": self.hp_max})
            elif eff.get("condition"):
                cond = str(eff["condition"])
                blocked = states.immune_to(self, "", cond)
                if blocked:
                    out.append({"kind": "affliction_resisted", "ref": self.ref,
                                "what": e.name, "why": blocked, "harm": cond})
                    continue
                span = eff.get("for") or {}
                rounds = None
                if span:
                    rounds = max(1, _amount_of(span.get("dice"), dice)) * \
                        self.AFFLICTION_ROUNDS.get(str(span.get("unit") or "round"), 1)
                self.add_condition(cond, rounds, source=e.name, origin=e.origin,
                                   payload=None if rounds else {"with": e.payload.get("id")})
                out.append({"kind": "condition", "ref": self.ref, "condition": cond,
                            "from": e.name, "rounds": rounds})
        # Hit points the strike took — its own damage, or the Constitution it carried
        # away — cross the thresholds here too (ponytail audit #2). A strike inside the
        # periodic executor is asked again there, and the ladder answers nothing twice.
        if (self.hp, self.nonlethal) != before:
            out.extend(self.hp_state_records())
        return out

    def end_affliction(self, e: "ActiveEffect", why: str) -> list[dict]:
        """The affliction leaves the body — cured by its saves, run its course, or ended by
        whatever cures it — and the conditions it held with no length of their own go with
        it. What it already did stays: "It does not undo instantaneous effects already
        suffered" (neutralize poison), and ability damage heals on its own clock."""
        if not self.remove_effects(match=lambda x: x is e):
            return []
        ident = (e.payload or {}).get("id")
        self.remove_effects(kind="condition",
                            match=lambda x: (x.payload or {}).get("with") == ident)
        return [{"kind": "affliction_ended", "ref": self.ref, "what": e.name, "why": why,
                 "origin": e.origin}]

    def _standing_mods(self, kind: str, target: str,
                       ctx: dict | None = None) -> list["Modifier"]:
        """Modifiers from worn gear — permanent while worn, so not buffs.

        Held apart from `buffs` because a buff has a clock and expires; a ring of
        protection does not, and putting it in the buff list would mean either a
        never-ending buff nothing could clear or a cloak that stopped working after an
        hour. Same four modifier families the effect vocabulary defines, so anything
        an enchantment or a hide can say lands here without a translation table.

        Two sources feed it: crafted records (`worn`), and the magic-item catalogue
        looked up by the plain string in the slot — the ring of protection the sheet
        page used to disclaim. A slot past the rules limit contributes nothing: the
        third ring is worn, not working.

        **A weapon's modifiers belong to its own swing.** Measured (the stage 8 verifiers,
        docs/stage-8-plan.md, and again at the forge revamp): a masterwork dagger record
        in the hands slot put its +1 on EVERY attack roll — the longsword's, the bow's,
        the fist's — because this read every worn record with no notion of which weapon
        the roll was for. A weapon record (forged, or an old one naming a `weapon`) is
        skipped in the slot walk and read only when the roll context's weapon IS that
        record (`ctx["weapon"]["record"]`, set by `_roll_context`). A forged suit's build
        is read while it is in the armour slot (`armour_record`), its plain AC already
        folded into the suit's armour bonus. Every spec's `when` is asked of the context
        (`_when_holds`), the clause grammar the feats and gear use, so "+2 attack against
        fey" lands only on a swing at a fey — the reader the plan said to reuse, not a
        second one.
        """
        from . import forge_items

        want = str(target).lower()
        out: list[Modifier] = []
        if ctx is None:
            # Where and when, for a dependent curse's clause (`_situation_ctx`); nothing
            # about a weapon or a foe, so every other conditional term is still dropped.
            ctx = self._situation_ctx()

        def read(specs, name: str):
            for spec in specs or []:
                if not isinstance(spec, dict) or spec.get("type") != kind:
                    continue
                if str(spec.get("target", "")).lower() != want:
                    continue
                if not _when_holds(spec.get("when"), ctx):
                    continue
                if guttered(spec):
                    continue                    # an unreliable item, off for this use
                try:
                    amount = int(spec.get("amount", 0) or 0)
                except (TypeError, ValueError):
                    continue                    # an unbound formula is no number yet
                if amount:
                    out.append(Modifier(amount, str(spec.get("label") or name),
                                        _bonus_type(spec.get("bonus_type"))))

        crafted = {k for k in self.worn}
        suit = self.armour_record()
        arm = self.shield_record()
        for rec in self.worn_items():
            if _is_weapon_record(rec):
                continue                        # its own swing only: read below
            if forge_items.is_forged(rec):
                # The suit and the shield while they are the ones worn, and every worn
                # good (a wolf-pelt cloak's Stealth, plan §18.2: typed `material`, so a
                # cloak and a lining of the same hide never add twice — `dice.stack`).
                if rec is suit or rec is arm or rec.get("gear") == "worn":
                    read(forge_items.standing_specs(self._live_build(rec)),
                         str(rec.get("name") or "worn gear"))
                continue
            # An unforged record — a ring, a cloak, an old enchanter's piece — with its
            # magic layer (`magic_layer.record_specs`): read only its flat `specs` until
            # 2026-10-05, so a ring of protection bound at the enchanter's bench would
            # have been worn and inert.
            read(_record_specs(rec), str(rec.get("name") or "worn gear"))
        held = str(((ctx or {}).get("weapon") or {}).get("record") or "")
        if held:
            rec = self.crafted_record(held)
            if rec is not None and _is_weapon_record(rec):
                read(self._weapon_specs(rec, ctx), str(rec.get("name") or held))
        from . import magicitem

        for slot_key, items in self.slots.items():
            limit = SLOT_RULES_LIMIT.get(slot_key, 1)
            for i, item in enumerate(items):
                if not item or i >= limit:
                    continue
                if str(item).strip().lower() in crafted:
                    continue                    # already read as a crafted record
                read(magicitem.worn_specs(str(item)), str(item))
        # What the layers lay on the BEARER (`worn`, `wielded` documents): read on every
        # roll, the weapon's included — a cursed blade's penalty to its wielder's saves
        # is the wielder's, not the swing's (lane F's blurred sight).
        for doc, name, _ in self._layer_trigger_docs():
            read([doc], name)
        return out

    def _weapon_specs(self, rec: dict, ctx: dict | None) -> list[dict]:
        """A weapon record's own terms for this swing: with bane's raise
        (`_raised_specs`), or — its layer asleep this instant (`layer_awake`) — the
        smith's work alone (masterwork's +1 stays; the enchantment does not)."""
        if isinstance(rec.get("magic"), dict) and not self.layer_awake(rec):
            return _record_specs(_stripped(rec))
        return _raised_specs(rec, ctx)

    def weapon_own_mods(self, kind: str, target: str, weapon_key: str,
                        defender=None) -> list[Modifier]:
        """Only what the weapon itself lends a roll — its enhancement (raised by bane
        against its foe), masterwork — and nothing of its wielder's: a dancing weapon
        "fights ... using the base attack bonus of the one who loosed it" (CRB) and that
        is all it takes from them (no Strength, no feats: Paizo's rules forum reads it so,
        and the 3.5 FAQ said it outright; no PF1 FAQ entry was found)."""
        ctx = self._roll_context(weapon_key, defender=defender)
        rec = self.crafted_record(str((ctx.get("weapon") or {}).get("record") or ""))
        if rec is None or not _is_weapon_record(rec):
            return []
        out: list[Modifier] = []
        for spec in self._weapon_specs(rec, ctx):
            if not isinstance(spec, dict) or spec.get("type") != kind \
                    or str(spec.get("target", "")).lower() != target:
                continue
            if not _when_holds(spec.get("when"), ctx) or guttered(spec):
                continue
            try:
                amount = int(spec.get("amount", 0) or 0)
            except (TypeError, ValueError):
                continue
            if amount:
                out.append(Modifier(amount, str(spec.get("label") or rec.get("name")
                                                or weapon_key),
                                    _bonus_type(spec.get("bonus_type"))))
        return out

    # --- the effect engine ---------------------------------------------------------
    #
    # One applicator and one ticker for everything that lands on a creature and later
    # stops. The properties below are read-only views: they let two thousand call
    # sites keep reading `conditions`, `buffs` and `temp_pools` while there is exactly
    # one list to add to, expire from, and save.

    @property
    def conditions(self) -> list[Condition]:
        return [Condition(key=e.key, rounds_left=e.rounds_left, source=e.source)
                for e in self.effects if e.kind == "condition"]

    @property
    def buffs(self) -> list[Buff]:
        out: list[Buff] = []
        for e in self.effects:
            if e.kind != "buff":
                continue
            for m in e.modifiers:
                out.append(Buff(kind=str(m.get("kind", "")),
                                target=str(m.get("target", "")),
                                amount=int(m.get("amount", 0) or 0),
                                source=e.source, rounds_left=e.rounds_left,
                                note=str(m.get("note", ""))))
        return out

    @property
    def temp_pools(self) -> list["TempPool"]:
        return [TempPool(amount=e.amount, source=e.source, rounds_left=e.rounds_left)
                for e in self.effects if e.kind == "temp_hp"]

    # --- the four defences, as views over the one store --------------------------------

    def _defence(self, kind: str) -> list[ActiveEffect]:
        return [e for e in self.effects if e.kind == kind]

    def grant_defence(self, kind: str, against: str, amount: int = 0,
                      bypass: str = "", source: str = "",
                      rounds: int | None = None, origin: str = "",
                      stacks_with: str = "", absorbs: int = 0) -> ActiveEffect:
        """Put a defence on this creature — innate when `rounds` is None, timed when not.

        The one door for all four. A stat block's `Immune cold` and a potion of fire
        resistance arrive the same way and differ only in whether they carry a clock,
        which is what makes the potion possible at all: before this there was no shape
        for a defence that ENDS, so `consumables` had no branch for any of the four and
        drinking one produced no intents whatsoever.
        """
        return self.apply_effect(ActiveEffect(
            name=source or f"{kind} {against}".strip(), kind=kind,
            # What it is against AND what defeats it: `apply_effect` treats
            # (kind, key, source) as one record, so keying on `against` alone made
            # DR 10/silver and DR 3/— the same record — the second refreshed the first
            # and a creature with two kinds of damage reduction silently had one.
            key=f"{against}|{bypass}", source=source or "", origin=origin,
            amount=int(amount),
            duration="until-dismissed" if rounds is None else "rounds",
            rounds_left=rounds,
            payload={"against": str(against), "amount": int(amount),
                     "bypass": str(bypass or ""),
                     **({"stacks_with": str(stacks_with)} if stacks_with else {}),
                     # An immunity that discharges (protection from energy): the points
                     # it has left, spent by `take_damage` (`_spend_ward`).
                     **({"absorbs": int(absorbs)} if absorbs else {})}))

    @property
    def immunities(self) -> list[str]:
        """By NAME, not by damage type: most immunities are not damage types — "undead
        traits", "paralysis", "mind-affecting effects" — and `immune_to` answers only
        the damage question, leaving the rest for the save and condition paths.

        Plus what the class documents grant (divine health's disease, aura of courage's
        fear, diamond body's poison), read live and never saved — `innate_immunities` is
        the stored half, and the only one `to_dict` writes, so a level lost is an
        immunity lost. Measured 2026-10-05: a level-20 paladin and monk had none.
        """
        return self._immunities()

    def _immunities(self, walk: list | None = None) -> list[str]:
        own = self.innate_immunities
        # And what is worn (a periapt of health's disease, a layered amulet's), read live
        # through the worn walk: the condition op's immunity check (`states.
        # immunity_blocks`) and `immune_to` both ask this list, so a worn immunity
        # refuses at the one door conditions come through, with its tell, and stops
        # when the thing comes off (enchanting contracts §4).
        worn = [str(s.get("target") or "")
                for s, _, _ in self.worn_specs_of("immunity", walk=walk)]
        own = own + [w for w in worn if w and w not in own]
        own = own + [w for w in _aura_immunities(self) if w not in own]
        if not self.char_class:
            return own
        from . import classfeatures

        return own + [w for w in classfeatures.immunities(self) if w not in own]

    @property
    def innate_immunities(self) -> list[str]:
        """The immunities held as effects — the stat block's line and anything applied.
        Not a ward that discharges (`absorbs`): that is immune only until it is spent, and
        `take_damage` asks it apart (`_spend_ward`)."""
        return [str(e.payload.get("against", "")) for e in self._defence("immunity")
                if not e.payload.get("absorbs")]

    @immunities.setter
    def immunities(self, values) -> None:
        self.effects = [e for e in self.effects if e.kind != "immunity"]
        for v in values or ():
            self.grant_defence("immunity", str(v), source="innate")

    @property
    def resistances(self) -> dict[str, int]:
        return {str(e.payload.get("against", "")): int(e.payload.get("amount", 0) or 0)
                for e in self._defence("resistance")}

    @resistances.setter
    def resistances(self, values) -> None:
        self.effects = [e for e in self.effects if e.kind != "resistance"]
        for k, v in (values or {}).items():
            self.grant_defence("resistance", str(k), amount=int(v), source="innate")

    @property
    def vulnerabilities(self) -> list[str]:
        return [str(e.payload.get("against", ""))
                for e in self._defence("vulnerability")]

    @vulnerabilities.setter
    def vulnerabilities(self, values) -> None:
        self.effects = [e for e in self.effects if e.kind != "vulnerability"]
        for v in values or ():
            self.grant_defence("vulnerability", str(v), source="innate")

    @property
    def reductions(self) -> list["Reduction"]:
        return [Reduction(int(e.payload.get("amount", 0) or 0),
                          str(e.payload.get("bypass") or ""),
                          e.source or e.name)
                for e in self._defence("damage_reduction")]

    @reductions.setter
    def reductions(self, values) -> None:
        self.effects = [e for e in self.effects if e.kind != "damage_reduction"]
        for r in values or ():
            self.grant_defence("damage_reduction", "", amount=r.amount,
                               bypass=r.bypass, source=r.source or "innate")

    @property
    def compulsions(self) -> list["Compulsion"]:
        """Who is pulling at this creature, built from the one store.

        The modifiers list on these effects is deliberately EMPTY. Authoring the -4 as
        a `combat_mod` so it flows through the one funnel inverts the mechanic:
        `_buff_mods` has no notion of *whom* you are attacking, so the penalty would
        apply to every swing including the one that obeys — and "obeying is free" is
        the whole design. `compulsion.penalty_against` is the reader, because it is the
        only one that knows the target.
        """
        from .compulsion import Compulsion

        return [Compulsion(by=str(e.payload.get("by", "")),
                           penalty=int(e.payload.get("penalty", 0) or 0),
                           rounds_left=e.rounds_left, source=e.source,
                           why=str(e.payload.get("why", "")))
                for e in self.effects if e.kind == "compulsion"]

    @compulsions.setter
    def compulsions(self, values) -> None:
        from . import compulsion as compulsion_mod

        self.effects = [e for e in self.effects if e.kind != "compulsion"]
        for c in values or ():
            compulsion_mod.add(self, c.by, c.penalty, c.rounds_left, c.source, c.why)

    @property
    def coating(self) -> dict:
        e = next((x for x in self.effects if x.kind == "coating"), None)
        return e.payload if e else {}

    @coating.setter
    def coating(self, value: dict) -> None:
        """A dose, not an enchantment: at most one, replaced by the next and cleared
        by the hit that delivers it (`actor.coating = {}`)."""
        self.effects = [e for e in self.effects if e.kind != "coating"]
        value = dict(value or {})
        if value:
            self.effects.append(ActiveEffect(
                name=str(value.get("name", "") or "a coating"), kind="coating",
                source=str(value.get("name", "") or ""), payload=value))

    def apply_effect(self, eff: ActiveEffect) -> ActiveEffect:
        """The one applicator. Stacking policy: `refresh` finds the copy already here
        — same kind and identity — and resets its clock and values rather than adding
        a second; `stack` accumulates. Conditions and pools have their own richer
        policies and route through `add_condition`/`gain_temp_hp`, which end here."""
        if eff.stacking == "refresh":
            for have in self.effects:
                if (have.kind, have.key or have.name, have.source) == \
                        (eff.kind, eff.key or eff.name, eff.source):
                    have.rounds_left = eff.rounds_left
                    have.duration = eff.duration
                    have.modifiers = [dict(m) for m in eff.modifiers]
                    have.tags = tuple(eff.tags)
                    have.amount = eff.amount
                    have.payload = dict(eff.payload)
                    have.periodic = [dict(p) for p in eff.periodic]
                    return have
        self.effects.append(eff)
        return eff

    def remove_effects(self, *, kind: str | None = None, name: str = "",
                       source: str = "", match=None) -> list[ActiveEffect]:
        """Remove everything matching, returning what went — the contribution of a
        removed effect evaporates with it, never lingers to be subtracted later."""
        # `match` is a predicate for the removals the three named filters cannot
        # express — a compulsion is identified by whom it pulls towards, which lives in
        # its payload. Given rather than letting callers filter and delete themselves,
        # because the moment a caller edits the store directly the removal stops
        # emitting and law 2 is back to being a suggestion.
        gone = [e for e in self.effects
                if (kind is None or e.kind == kind)
                and (not name or (e.name or e.key).lower() == name.lower())
                and (not source or e.source.lower() == source.lower())
                and (match is None or match(e))]
        # By identity, not by value. `ActiveEffect` is a plain dataclass, so `list.remove`
        # matches on `__eq__` and deletes the FIRST equal record rather than the one the
        # predicate picked — two doses of the same poison are equal in every field. The
        # dispel passes `match=lambda e: e is holder` and the comment there promises the
        # record it found is the record that goes; `.remove` could not deliver that.
        # Sliced in place so the list object itself survives, which callers holding a
        # reference to `effects` rely on.
        doomed = {id(e) for e in gone}
        self.effects[:] = [e for e in self.effects if id(e) not in doomed]
        return gone

    def tick_effects(self, rounds: int = 1) -> list[str]:
        """The one ticker. Everything timed expires on the same clock; what ended is
        returned in the words the old per-mechanism tickers used, because transcripts
        and tests read them.

        Hit points follow the maximum down when an effect that was holding it up ends.
        `hp_max` is derived from the Constitution modifier, so a bear's endurance
        expiring lowers it — and nothing here used to notice, leaving the character
        standing at 38 of 30. `_follow_con` was written for exactly this and applies in
        both directions; the clamp belongs where the expiry happens rather than at the
        one call site somebody remembered, because 25 shipped spells carry a timed
        Constitution bonus and every one of them ends somewhere.
        """
        # Nothing timed, nothing can end, and there is no maximum to follow. Measured
        # 2026-09-27: `hp_max` reads the race document, whose freshness check stats the
        # race folders, and the clock's one door ticks EVERY body the campaign holds —
        # an hour's advance over 300 townsfolk with no timed effect among them took 0.5 s,
        # all of it computing a maximum nothing then compared.
        if not any(e.rounds_left is not None for e in self.effects):
            return []
        before_max = self.hp_max
        ended = []
        for e in list(self.effects):
            if e.rounds_left is None:
                continue
            e.rounds_left -= rounds
            if e.rounds_left <= 0:
                ended.append(e.ended_label)
                self.effects.remove(e)
        if ended:
            self._follow_con(before_max)
        return ended

    # --- basics ------------------------------------------------------------------

    @property
    def is_pc(self) -> bool:
        return self.kind == "pc"

    @property
    def class_data(self) -> dict:
        from . import classes

        return classes.get(self.char_class or "")

    @property
    def class_skills(self) -> tuple:
        """The class's skills and the ones a choice adds: a bloodline's ("knowledge
        (planes)" for an abyssal sorcerer), a domain's (every Knowledge skill for a
        Knowledge cleric). Measured 2026-10-05: three readers asked the class document
        alone, so a bloodline's class skill was printed in the catalogue and never got
        its +3 (`rules/grantedpowers.py:class_skills`)."""
        own = tuple(self.class_data.get("class_skills", ()) or ())
        # A feat's `skill.class.<skill>` tags (Cosmopolitan's "choose two ... skills. Those
        # skills always count as class skills for you"), bound to its picks by
        # `standing_tags`. Asked only when some feat document carries one.
        feat_skills = [t[len(FEAT_CLASS_SKILL):] for t in self.standing_tags()
                       if t.startswith(FEAT_CLASS_SKILL)] if self._feats_grant_class_skills() \
            else []
        if not (self.domains or self.class_choices):
            return own + tuple(dict.fromkeys(s for s in feat_skills if s not in own))
        from . import classes as classes_mod
        from . import grantedpowers

        more = list(grantedpowers.class_skills(self)) + feat_skills
        # Any class-option pick's `class_skill`, not only a bloodline's: the expert "can
        # choose any 10 skills to be class skills" (CRB p. 450), ten picks of a catalogue.
        for ch in classes_mod.choices_for(self.char_class or "", self.level):
            for pick in classes_mod.chosen(self, str(ch.get("id") or "")):
                skill = str((pick.get("entry") or {}).get("class_skill") or "").strip().lower()
                if skill and skill not in more:
                    more.append(skill)
        return own + tuple(s for s in more if s not in own)

    def _feats_grant_class_skills(self) -> bool:
        from . import feats as feats_mod

        return any(str(t).startswith(FEAT_CLASS_SKILL)
                   for raw in self.feats
                   for t in ((feats_mod.document(raw) or {}).get("tags") or ()))

    def ability_score(self, ab: str) -> int:
        """The score as it stands, after everything that has happened to it.

        Three different things reduce an ability and 1e keeps them apart on purpose:
        a *penalty* from a condition lifts when the condition does, *damage* heals back
        over days, and *drain* is a real loss of the score. They are stored separately
        because they are undone separately — folding them into one number would make
        "you got better" impossible to compute.

        The floor is 0, not negative: a score at 0 is already the worst thing that
        happens to it (see `ability_zero_effects`), and letting it go to -3 would quietly
        deepen every modifier derived from it.

        The score is also where an `ability_mod` effect lands, and that is 1e's whole
        rule: a belt of giant strength raises your STRENGTH, and everything derived
        from it follows — the modifier, the Power Attack prerequisite, Fortitude, hit
        points. Applied to the modifier instead, as it was, a +4 belt was worth +4 to
        the modifier where raising a 12 to a 16 gives +2, so the shipped catalogue's
        belts and headbands were worth double.
        """
        score = self.abilities.get(ab, 10)
        for c in self.conditions:
            score += c.data.get("ability_penalty", {}).get(ab, 0)
        score -= self.ability_damage.get(ab, 0)
        score -= self.ability_drain.get(ab, 0)
        # Through `stack`, like every other builder's return. Reading the funnel
        # and forgetting the channel is how two enhancement belts added to +8
        # instead of taking the better +6 — found by the test written for this
        # very change, which is what the behavioural table is for.
        score += sum(m.value for m in stack(self._buff_mods("ability_mod", ab)))
        return max(0, score)

    @property
    def hp_max(self) -> int:
        """Rolled hit points plus what Constitution makes of them.

        1e's rule stated once, rather than applied at three call sites and undone at
        one: every Hit Die you have is worth your Constitution modifier, so the total
        follows the score wherever it goes — a belt, a poison, a class's permanent
        growth, a rage. The floor is 1 because a living thing has at least one.
        """
        return max(1, self.hp_base + self.ability_mod("con") * max(1, self.hit_dice)
                   + self._feat_hp())

    @hp_max.setter
    def hp_max(self, total: int) -> None:
        """Set the finished total, as a stat block states it.

        Writing is allowed and reading still derives, which is the whole point: a
        printed stat block gives the total and the sheet stores what is left once
        Constitution's share is taken out, so the number can never afterwards drift
        away from the score it is supposed to follow.
        """
        self.set_hp_max(total)

    def set_hp_max(self, total: int) -> None:
        """The total, stored as the rolled base that makes it true.

        Symmetric with the read, feat channel included: `from_dict` calls this with
        the saved total, and a Toughness whose +3 was read but not subtracted here
        grew the base by three on every load — the Thor 23 → 37 class of bug, pinned
        by the save-twice test.
        """
        self.hp_base = (int(total) - self.ability_mod("con") * max(1, self.hit_dice)
                        - self._feat_hp())

    def base_ability_score(self, ab: str) -> int:
        """Before damage and drain — what it heals back towards."""
        return self.abilities.get(ab, 10)

    def ability_mod(self, ab: str) -> int:
        """Derived from the score, and from nothing else.

        This used to add buffs and worn gear a SECOND time, on top of a score that did
        not include them: two funnels for one number, and the second one skipped
        `stack()`, so two enhancement belts added instead of taking the better.
        """
        return ability_modifier(self.ability_score(ab))

    def printed_shift(self, ab: str) -> int:
        """How far `ab`'s modifier has moved since a stat block printed its totals.

        A printed total (AC, a save, a skill, an attack, CMB, CMD) was summed by the book
        from the block's own scores, so it already holds the modifier those scores give
        and nothing that has happened since. What has happened since — ability damage and
        drain, a condition's ability penalty (entangled's -4 Dex, fatigue's -2 Str and
        Dex), a belt or a bull's strength — moves the score (`ability_score`), and this is
        the change in the modifier it makes. `rules/templates.py` shifts printed totals
        the same way when a template changes a score. Measured 2026-11-07 (ponytail audit
        #26) before it was read: an entangled goblin kept AC 16 and Reflex +2, and an ogre
        carrying 8 points of Strength damage still hit at +7 for +7."""
        return self.ability_mod(ab) - ability_modifier(self.abilities.get(ab, 10))

    def _shifted(self, ab: str) -> list[Modifier]:
        """`printed_shift` as the one term a printed total takes, or nothing."""
        d = self.printed_shift(ab)
        return [Modifier(d, f"{ABILITY_FULL.get(ab, ab.title())} since printed")] if d else []

    # --- ability damage ---------------------------------------------------------------

    def damage_ability(self, ab: str, amount: int, drain: bool = False) -> dict:
        """Reduce an ability score. `drain` for the permanent kind.

        Constitution is the one with a second effect: losing Con modifier costs hit
        points, one per Hit Die per point of modifier. Skipping that is the single
        easiest way for Con damage to look like it worked while doing nothing — the score
        drops, the Fortitude save drops, and the character's hit points sit there
        unchanged as though a poison had never touched them.
        """
        ab = ab.strip().lower()
        if ab not in ABILITIES:
            raise KeyError(f"no such ability {ab!r}")
        amount = max(0, int(amount))
        before_max = self.hp_max

        book = self.ability_drain if drain else self.ability_damage
        book[ab] = book.get(ab, 0) + amount

        hp_change = 0
        if ab == "con":
            hp_change = self._follow_con(before_max)
        return {
            "ability": ab, "amount": amount, "kind": "drain" if drain else "damage",
            "score": self.ability_score(ab), "hp_change": hp_change,
            "zero": self.ability_score(ab) == 0,
        }

    def heal_ability(self, ab: str, amount: int) -> int:
        """Ability *damage* heals; drain does not. Returns how much came back."""
        ab = ab.strip().lower()
        have = self.ability_damage.get(ab, 0)
        back = min(have, max(0, int(amount)))
        if not back:
            return 0
        before_max = self.hp_max
        self.ability_damage[ab] = have - back
        if not self.ability_damage[ab]:
            del self.ability_damage[ab]
        if ab == "con":
            self._follow_con(before_max)
        return back

    def grow_ability(self, ab: str, amount: int) -> dict:
        """A permanent increase to a base score — a class's own growth, an inherent bonus.

        The one place a base score goes up, for the same reason `damage_ability` is the
        one place one goes down: raising Constitution has a second consequence, and
        `rules/leveling.py` wrote `actor.abilities[ab] += amount` directly and never had
        it. Measured on the shipped class at 20th level: 100 hit points never granted —
        210 against 310 owed, one third of the total — because 1e's retroactive rule
        (every Hit Die already earned gains with the modifier) needs the arithmetic
        below and a bare `+=` cannot reach it.
        """
        ab = ab.strip().lower()
        if ab not in ABILITIES:
            raise KeyError(f"no such ability {ab!r}")
        before_max = self.hp_max
        self.abilities[ab] = int(self.abilities.get(ab, 10)) + int(amount)
        hp_change = self._follow_con(before_max) if ab == "con" else 0
        return {"ability": ab, "amount": int(amount),
                "score": self.ability_score(ab), "hp_change": hp_change}

    def rebuild_pools(self) -> list[str]:
        """Resize every class pool against the sheet as it stands now.

        A pool's maximum is a formula in the class file precisely so it can follow a
        level up, and `leveling.level_up` has always called this — guarded by
        `hasattr`, which is why nobody noticed it had never existed. Measured: nine
        levels gained in one session left a Blood Bender's rage pool at 5 rounds when
        its own formula said 25, and a reload silently corrected it, so the bug healed
        itself every time anybody went looking.
        """
        from . import classes

        return list(classes.apply(self).get("pools") or [])

    def _follow_con(self, before_max: int) -> int:
        """Move CURRENT hit points to match a maximum that has already moved.

        `hp_max` is derived, so it needs no help; what still needs saying is 1e's rider
        that current hit points travel with the maximum, so a character at full stays at
        full and a wounded one keeps their wound. Measured against the maximum before
        and after rather than against a modifier delta: the old version computed
        `(mod_now - mod_then) * hit_dice` and applied it to a stored total, which drifts
        the moment anything OTHER than that call changes the modifier — which is exactly
        what an ability_mod effect reaching the score now does.
        """
        delta = self.hp_max - before_max
        if delta:
            # Both directions. Moving current hit points only upwards left a
            # wounded character holding all of them while their maximum fell — 12
            # of 22 after a poison that should have left 4 of 22 — and Constitution
            # damage stopped being able to drop anybody at all.
            self.hp = min(self.hp + delta, self.hp_max)
        return delta

    def ability_zero_effects(self) -> list[str]:
        """What a score of 0 does. 1e names a different consequence for each.

        Constitution is death, and it is death *by a different route than hit points* —
        a character killed by Con damage may be at full health, so nothing in
        `apply_hp_state` would ever notice.
        """
        out = []
        for ab in ABILITIES:
            if self.ability_score(ab) > 0:
                continue
            if ab == "con":
                # Through `die`, the one door: this wrote `dead` itself and left a body
                # that was dying when its Constitution ran out dead, dying and
                # unconscious at once (ponytail audit, 2026-11-07).
                if self.die("Constitution reduced to 0"):
                    out.append("dead")
            elif ab == "str" and not self.has_condition("helpless"):
                self.add_condition("helpless", source="Strength reduced to 0")
                out.append("helpless")
            elif ab == "dex" and not self.has_condition("paralyzed"):
                self.add_condition("paralyzed", source="Dexterity reduced to 0")
                out.append("paralyzed")
            elif ab in ("int", "wis", "cha") and not self.has_condition("unconscious"):
                self.add_condition("unconscious",
                                   source=f"{ABILITY_FULL[ab]} reduced to 0")
                out.append("unconscious")
        return out

    @property
    def hit_dice(self) -> int:
        """Hit Dice, which is not always level.

        Every class in the book has one die per level, so nothing has ever had to tell
        them apart. Blood Bending has two, and anything counted "per Hit Die" — its own
        Rage temporary hit points, the Constitution arithmetic above — is wrong by a
        factor of two if this returns level.
        """
        return max(1, self.level * max(1, self.hit_dice_per_level))

    @property
    def bab(self) -> int:
        if not self.class_data:
            # The block's own base attack, when the import kept it (`flat_bab`); the
            # attack bonus stood in before, Strength and size included.
            if self.flat_bab is not None:
                return int(self.flat_bab)
            return self.flat_attack or 0
        return bab_for(self.class_data["bab"], self.level)

    @property
    def speed_feet(self) -> int:
        """Land speed after armour and conditions, in feet — what a move is measured against.

        Armour is a lookup rather than a fraction because the table is not one: 30 becomes
        20 and 20 becomes 15, and neither is two thirds of the other. Entangled and
        exhausted both halve what is left, and halving after the armour step rather than
        before is the order the book uses.
        """
        base = max(0, int(self.speed))
        # A class's own speed that comes BEFORE armour: the barbarian's fast movement,
        # "Apply this bonus before modifying the barbarian's speed because of any load
        # carried or armor worn" (CRB, Barbarian). Untyped and self-stacking as the book
        # says ("stacks with any other bonuses"), so it is NOT routed through the
        # enhancement channel below, where boots would have eaten it. Measured
        # 2026-10-05: a level-20 barbarian's speed stayed 30 ft.
        base += sum(m.value for m in self._class_mods("speed", "land_base"))
        # And a feat's (Fleet: "while you are wearing light or no armor, your base speed
        # increases by 5 feet", its armour and load asked by the document's `bearer`).
        base += sum(m.value for m in self._feat_mods("speed", "land_base"))
        # The weight class it MOVES as: a forged suit's build may shift it (mithral's "one
        # category lighter for movement"), which never touches proficiency.
        suit = self.armour_stats()
        moves_as = suit.get("move_weight", suit.get("weight"))
        # Armour training: "a fighter can also move at his normal speed while wearing
        # medium armor. At 7th level, ... heavy armor" (CRB, Fighter).
        unhindered = self._armour_training()["unhindered"]
        if moves_as in ("medium", "heavy") and moves_as not in unhindered:
            base = ARMOUR_SPEED.get(base, base)
        # A forged suit's own speed penalty, in feet; never faster than unarmoured.
        if suit.get("speed_penalty"):
            base = max(0, min(int(self.speed), base - int(suit["speed_penalty"])))
        # Between the armour lookup and the halving, which is the order the book
        # uses: boots do not undo a breastplate's penalty, and being entangled
        # halves what is left including them.
        #
        # All 69 shipped speed specs are written with NO bonus type, and untyped
        # self-stacks — so routing them in raw would let haste, longstrider,
        # expeditious retreat and a pair of boots add to +80 where 1e's enhancement
        # channel gives +30. 1e makes magical speed bonuses enhancement bonuses, so
        # an untyped one is read as enhancement here rather than left to pile up; a
        # spec its author typed keeps whatever it says.
        moved = [Modifier(m.value, m.source, m.type or "enhancement")
                 for m in self._buff_mods("speed", "land")]
        base = max(0, base + sum(m.value for m in stack(moved)))
        # Asked of the vocabulary (`state.slowed`), not by naming two conditions in a
        # tuple the three-laws ratchet could not see (2026-09-25).
        if self.has_state("state.slowed"):
            base //= 2
        # Glued to the floor (a tanglefoot bag's failed Reflex save): "unable to move"
        # (CRB). Asked of the tag, after everything else, so no boot or potion moves it.
        if self.has_state("state.held.glued"):
            base = 0
        # Hobbled (Scorpion Style's "base land speed is reduced to 5 feet"): asked of the
        # tag, after the halving, so nothing lends it back more than the five feet.
        if self.has_state("state.hampered.speed-5"):
            base = min(base, 5)
        # Rounded down to a whole square. A speed of 22 feet lets you cross four squares,
        # not four and a bit, and carrying the remainder makes the fifth square arrive one
        # move sooner than it should.
        return (base // 5) * 5

    @property
    def armour_check_penalty(self) -> int:
        # Plus what an effect says about it: plate put on without help is "donned
        # hastily", 1 worse (CRB "Don Hastily"), and that arrives as an ActiveEffect so
        # taking the suit off takes it away (`Engine._op_wear`).
        # Armour training takes its points off the SUIT's penalty, "to a minimum of 0"
        # (CRB, Fighter) — never off the shield's, and never past zero into a bonus.
        suit = int(self.armour_stats()["acp"])
        trained = self._armour_training()["check_penalty"]
        if suit < 0 and trained:
            suit = min(0, suit + trained)
        return (suit
                + int(self.shield_stats()["acp"])
                + sum(m.value for m in self._buff_mods("combat_mod", "armour_check")))

    def _armour_training(self) -> dict:
        """What the class documents loosen about worn armour (`classfeatures.armour_training`):
        max Dex up, check penalty down, the weights moved in at full speed."""
        if not self.char_class:
            return {"max_dex": 0, "check_penalty": 0, "unhindered": set(), "source": ""}
        from . import classfeatures

        return classfeatures.armour_training(self)

    def can_act(self) -> bool:
        """Whether this creature can take any action at all.

        The vocabulary answers it, not a flag on the condition row. The two used to
        disagree on three of the thirty-one shipped conditions, and consumers picked
        whichever they knew about — see `rules.states.blocking`.
        """
        return not self.blocking_key()

    def blocking_key(self, action: str = "any") -> str:
        """The condition key stopping `action`, or "" — the vocabulary's own answer.

        Asked of the tags each effect carries, the same ones `has_state` reads, so a
        document that declares its own `state.unable.*` tag stops actions without
        needing a row in the condition table.
        """
        # Falls back to the name, then to a word, because the answer doubles as the
        # "" that means "nothing stops you". An effect carrying `state.unable.*` with no
        # key would otherwise block according to `has_state` and not according to
        # `can_act` — which is exactly the document-declared case `states.stops` promises
        # to serve.
        held = self.blocking_effect(action)
        return (held.key or held.name or "unable to act") if held else ""

    def blocking_effect(self, action: str = "any"):
        """The effect stopping `action`, or None — the one `blocking_key` names.

        Surprise last: it says whose turn it is, not what is wrong with the body. The
        0.6.0 prover petrified a PC caught by a forage ambush, and the first stopping
        effect in store order was the round's: "You are surprised and can only watch."
        """
        from . import states

        stopping = [e for e in self.effects if states.stops(e.tags, action)]
        return next((e for e in stopping if not any(
            states.matches(t, states.SURPRISED) for t in e.tags)),
            stopping[0] if stopping else None)

    def blocking_condition(self, action: str = "any") -> str | None:
        """The same answer as a display name, for a refusal the player reads."""
        key = self.blocking_key(action)
        if not key:
            return None
        return next((c.name for c in self.conditions if c.key == key), key)

    @property
    def is_down(self) -> bool:
        """Out of the fight — not merely unable to act this instant.

        The distinction the app kept losing. "Can this creature act?" and "is this
        creature out of the fight?" are different questions, and five authorities
        answered them with three predicates between them: a stunned or fascinated enemy
        takes no turn and is emphatically still in the fight, while a Constitution-drained
        corpse at full hit points takes no turn and is emphatically not.

        Hit points are part of the answer because a body can be down before anything has
        written a condition on it — the tag layer widens the old tests, never narrows
        them.
        """
        # Diehard's body fighting on below 0 (`FIGHTING_ON`, feat loop b4-other) is the one
        # creature below 0 still in the fight: the book's "act as if you were disabled".
        if self.hp < 0 and not self.has_state(FIGHTING_ON):
            return True
        return self.has_state("state.down")

    @property
    def is_helpless(self) -> bool:
        """"Immobilized, unconscious, or otherwise incapacitated" — 1e's own phrase for
        the creature a combat maneuver succeeds against without a roll.

        A narrower question than `can_act`, and the distinction is load-bearing: a
        fascinated creature takes no actions and is emphatically NOT helpless, so
        reading this off `can_act` would let anyone grapple a distracted one for free.

        Asked of the vocabulary (`state.helpless`), not of a flag on the condition rows:
        the flag was a second authority beside the tags, the shape the three laws forbid
        for `can_act`, and a homebrew state could not be helpless without a row.
        """
        return self.has_state("state.helpless")

    @property
    def lootable(self) -> bool:
        """Whether this creature's belongings can be taken without a steal: the down, and
        the helpless — bound, paralysed, petrified — who cannot resist it either.

        One owner for the loot op and the watcher, which had drifted apart once already.
        Helpless has to be named since 2026-09-25, when it stopped counting as down.
        """
        return self.is_down or self.is_helpless

    def has_condition(self, key: str) -> bool:
        return any(e.kind == "condition" and e.key == key for e in self.effects)

    def has_state(self, query: str) -> bool:
        """Whether any held condition answers a tag query — "state.down",
        "state.unable", "buff.stance" — by exact match or dot-boundary prefix.

        The vocabulary lives in `rules.states`; this is the one question the flat
        string checks kept answering differently (lootability, the walking-dead cut,
        can-act all hand-rolled their own tests of hp and key equality). Death is
        deliberately part of the answer: a corpse with the `dead` condition is
        `state.down` whatever its hit points say, and an actor at negative hit points
        with no condition yet recorded still answers through the hp check its callers
        keep — the tag layer widens the old tests, never narrows them.

        Read off the effects' own granted tags rather than re-deriving from condition
        keys, so *every* effect participates: a stance is `buff.stance.blood-rage`
        without pretending to be a condition.
        """
        from . import states

        q = (query or "").strip().lower()
        # Stored effects' tags, then the standing ones a feat document or the class
        # list grants without an effect (stage 8). The one door for both.
        return (any(states.matches(t, q) for e in self.effects for t in e.tags)
                or any(states.matches(t, q) for t in self.standing_tags())
                # What is metal on them, walked only when the question could be about it
                # (`bearer_tags` says why).
                or (q.split(".", 1)[0] in states.BEARER_ROOTS
                    and any(states.matches(t, q) for t in self.bearer_tags())))

    # --- condition contributions --------------------------------------------------

    def concealment(self, attacker=None, *, light: str = "", fog: int = 0,
                    light_ft: float | None = None,
                    ctx: dict | None = None) -> tuple[int, str]:
        """The miss chance an attack against this creature must beat, and where it is from.

        Displacement, blur, entropic shield and blurred movement are *entirely* this and
        were entirely inert: with nothing on the sheet to hold a miss chance they had to
        be written as prose, and the tempting alternative — writing 50% as an AC bonus —
        changes *which* attacks land rather than how many, which is a different spell.

        The best source wins rather than adding up. Two 20% miss chances are not 40% in
        1e and they are not 36% either; concealment does not stack with concealment.

        **What the attacker sees by** (alchemy lane C, plan §16.3-§16.5), when the attack
        op says who is attacking:
        - `light`, the level at this creature's square as the attacker sees it
          (`Scene.light_at`, low-light vision already folded in): "dim" is 20%, "dark"
          50% (CRB, Vision and Light: dim "Creatures within this area have concealment
          (20% miss chance in combat)"; darkness, "creatures without darkvision are
          effectively blinded", the 50% of total concealment). Darkvision within its range
          (`light_ft`, the distance) sees both as if lit.
        - `fog`, the miss chance of an obscuring cloud between them (20% within 5 ft, 50%
          beyond, fog cloud's own rule), worked out by the engine from the map.
        - see invisibility (`sense.see-invisible`, a stat block's printed line) ignores
          invisibility's 50%: the creature is simply seen.
        Called with no attacker, it answers as it always did — the sheet's own line.
        """
        eyes = attacker.eyes() if attacker is not None and hasattr(attacker, "eyes") \
            else {}
        best, why = 0, ""
        for c in self.conditions:
            got = c.data.get("concealment")
            if eyes.get("see_invisible") and c.key == "invisible":
                continue
            if isinstance(got, int) and got > best:
                best, why = got, c.name.lower()
        if attacker is not None:
            dark_ft = int(eyes.get("darkvision") or 0)
            sees_dark = dark_ft and (light_ft is None or light_ft <= dark_ft)
            if light in ("dim", "dark") and not sees_dark:
                got = 50 if light == "dark" else 20
                if got > best:
                    best, why = got, ("darkness" if light == "dark" else "dim light")
            if fog and int(fog) > best:
                best, why = int(fog), "obscuring smoke" if int(fog) < 50 else \
                    "thick obscuring smoke"
        # Every effect and worn gear, not only conditions and the buff VIEW:
        # `self.buffs` filters to kind == "buff", so a stance or class ability
        # granting a miss chance was invisible here — the same shape of gap that
        # kept an ability's ability_mod out of the score — and a cloak that blurs
        # its wearer had nowhere to reach at all. Still best-only: two 20% miss
        # chances are not 40% in 1e, and they are not 36% either.
        # `ctx`: the blow's own facts, for a miss chance scoped to them — Wind Stance's
        # "against ranged attacks" (feat loop b5-other, `{"weapon": {"ranged": true}}`).
        for m in self._buff_mods("concealment", "miss_chance", ctx):
            if m.value > best:
                best, why = m.value, m.source or "concealment"
        return best, why

    def water_row(self, afloat: bool = False) -> str:
        """Which row of the underwater table this creature is in, or "" on dry ground.

        One derivation, asked in four places — the attack roll, the damage, the AC of
        whoever is being swung at, and the tell. Derived rather than stored for the reason
        every other spatial fact here is: the place id says where you are, and a stored
        copy is a second writer waiting to disagree with it. `afloat` is the board's half
        of the same question (`Scene.afloat`: standing in a square of open water beside a
        ship), which the sheet cannot see and the engine passes in.
        """
        from . import places as places_mod
        from . import water as water_mod

        terrain = places_mod.terrain_of(str(getattr(self, "at", "") or ""))
        if not (afloat or water_mod.is_wet(terrain)):
            return ""
        return water_mod.row_for(self, self.swim_check_made)

    def _water_penalty(self, weapon: dict, afloat: bool = False) -> "Modifier | None":
        from . import water as water_mod

        row = self.water_row(afloat)
        if not row:
            return None
        penalty = water_mod.attack_penalty(row, str(weapon.get("type") or ""))
        return Modifier(penalty, "the water") if penalty else None

    @property
    def held_in_grapple(self) -> bool:
        """Whether somebody else holds this creature in a grapple it did not start — the
        one held, who may break it (`escape`), not the holder, who keeps it. Asked of the
        vocabulary and the condition's own holder (`payload.by`, `payload.grappler`)."""
        from . import states

        for e in self.effects:
            if e.kind != "condition" or not (e.payload or {}).get("by"):
                continue
            if (e.payload or {}).get("grappler") == self.ref:
                continue
            if any(states.matches(str(t), "state.held.grappled")
                   or states.matches(str(t), "state.held.pinned") for t in e.tags or ()):
                return True
        return False

    def _condition_mods(self, field_name: str, but: str = "") -> list[Modifier]:
        """The condition rows' terms for one number. `but` is a tag query whose conditions
        are left out — the grappled row's -2 on a check "made to grapple or escape a
        grapple" (CRB, Grappled), asked of the vocabulary, never of the row's name."""
        from . import states

        out = []
        for e in self.effects:
            if e.kind != "condition":
                continue
            if but and any(states.matches(str(t), but) for t in e.tags or ()):
                continue
            c = Condition(key=e.key, rounds_left=e.rounds_left, source=e.source)
            v = c.data.get(field_name)
            if isinstance(v, int) and v:
                out.append(Modifier(v, c.name.lower()))
        return out

    # --- skills --------------------------------------------------------------------

    def printed_skill(self, skill: str) -> tuple[str, int] | None:
        """(the printed name, its total) a stat block gives for this skill, or None.

        Exact first; then, for the three trade skills, the best total printed under a
        trade name — "profession (sailor)" answers `profession`. Before this the lookup
        was exact only, and 2,208 printed trade totals in the bestiary were invisible: a
        printed sailor (Profession (sailor) +6) was refused at the helm as untrained
        (measured 2026-10-07, tests/test_trade_names.py). The best of several trades, not
        a chosen one, because this game keeps one id per trade skill (docs/craft-
        profession-options.md: option D, the named trades, was not chosen).
        """
        skill = str(skill or "").strip().lower()
        if skill in self.flat_skills:
            return skill, int(self.flat_skills[skill])
        best = None
        for name, total in self.flat_skills.items():
            if name != skill and base_skill(name) == skill:
                if best is None or int(total) > best[1]:
                    best = (name, int(total))
        return best

    def skill_modifiers(self, skill: str, opposed: bool = False,
                        ctx: dict | None = None) -> list[Modifier]:
        """`opposed`: the check is rolled against another creature's (Perception against
        Stealth or Sleight of Hand), which is where blinded's Perception penalty lands.
        `ctx` is the roll's context for a term with a `when`, as `save_modifiers` takes
        it: the track op's `{"against": "tracks"}` is what the ranger's Track asks."""
        skill = skill.strip().lower()
        if skill not in SKILLS:
            raise KeyError(f"no such skill {skill!r}")
        ability, trained_only, acp_applies = SKILLS[skill]
        mods: list[Modifier] = []

        printed = self.printed_skill(skill)
        if printed is not None:
            mods.append(Modifier(printed[1], printed[0].title()))
            mods.extend(self._shifted(ability))
        else:
            rank = self.ranks.get(skill, 0)
            # A class feature's `skill.untrained.<skill>` or `skill.untrained.all` tag
            # waives "trained only" (bardic knowledge's Knowledge, jack-of-all-trades).
            if trained_only and rank == 0 and not (
                    self.has_state("skill.untrained.all")
                    or self.has_state(f"skill.untrained.{skill.split(' (')[0]}")):
                raise IllegalSheet(
                    f"{self.name} cannot attempt {skill} untrained"
                )
            if rank:
                mods.append(Modifier(rank, "ranks"))
                if skill in self.class_skills:
                    mods.append(Modifier(3, "class skill"))
            am = self.ability_mod(ability)
            if am:
                mods.append(Modifier(am, ability.title()))
            if acp_applies and self.armour_check_penalty:
                mods.append(Modifier(self.armour_check_penalty, "armour check"))
            # Size only when the number was derived, as with attack and AC: a printed
            # Stealth (or Fly) already holds it. Measured 2026-11-07 (ponytail audit #37)
            # with the size term outside this branch: a goblin's printed Stealth 10 rolled
            # at 14, a dire rat's 11 at 15, a sprite's 19 at 31. Fly's column is the
            # Fly skill's own size table (CRB, Fly: "Fine +8 ... Large -2 ... Colossal
            # -8"), which nothing read before.
            if skill in ("stealth", "fly"):
                size_mod = SIZES.get(self.size, SIZES["medium"])[skill]
                if size_mod:
                    mods.append(Modifier(size_mod, f"{self.size} size"))

        if skill == "stealth":
            # The invisible condition's own: "+40 bonus on Stealth checks if you are
            # immobile, or a +20 bonus on Stealth checks if you're moving" (Stealth, CRB
            # p.106). The condition's, so a spell's invisibility and a potion's give it
            # alike; the potion's document carried a flat +20 of its own until 2026-10-30
            # and never the +40 (`awareness.invisible_stealth` asks how they moved).
            if self.has_state("state.hidden.invisible"):
                from . import awareness

                mods.append(awareness.invisible_stealth(self))

        mods.extend(self._condition_mods("skills"))
        # A condition that reaches only some skills: by the skill's ability (blinded's
        # "most Strength- and Dexterity-based skill checks") or by name (its "opposed
        # Perception").
        mods.extend(self._condition_mods(f"{ability}_skills"))
        mods.extend(self._condition_mods(f"skill_{skill}"))
        if opposed:
            mods.extend(self._condition_mods(f"opposed_skill_{skill}"))
        mods.extend(self._buff_mods("skill_mod", skill, ctx))
        # "On all skill checks": a skill_mod aimed at `all` — Touch of Good, Inspiring
        # Word, Diviner's Fortune, Aura of Despair. Foundry PF1's change target `skills`
        # ("All Skills") is the same idea. Before it, each of those documents could name
        # one skill only and the bonus said on the sheet never reached a roll.
        # The skill rolled rides along, so an "all skills" term can ask its ranks
        # (Improvisation's "+2 on all skill checks for skills you have no ranks in").
        mods.extend(self._buff_mods("skill_mod", ALL_SKILLS, {**(ctx or {}), "skill": skill}))
        return stack(mods)

    # --- saves ----------------------------------------------------------------------

    def save_modifiers(self, save: str, ctx: dict | None = None) -> list[Modifier]:
        """`ctx` is the roll's context for a term with a `when`: a Fortitude save against
        cold while resting is `{"against": "cold", "resting": True}`, which is what a
        blanket's +2 asks for (content/rules/gear.json)."""
        save = save.strip().lower()
        if save not in SAVES:
            raise KeyError(f"no such save {save!r}")
        mods: list[Modifier] = []

        if save in self.flat_saves:
            mods.append(Modifier(self.flat_saves[save], SAVES[save]))
            mods.extend(self._shifted(SAVE_ABILITY[save]))
        else:
            # A class may state each save's progression outright. `good_saves` remains the
            # fallback because the Core four are described that way and because it is what
            # a hand-written class file is likely to say.
            from . import classes

            base = classes.save_base(self.class_data, save, self.level)
            if base is None:
                base = save_for(save in self.class_data.get("good_saves", ()), self.level)
            label = f"base {SAVES[save]}"
            if self.char_class:
                label += f" ({self.class_data.get('name', self.char_class)} {self.level})"
            mods.append(Modifier(base, label))
            am = self.ability_mod(SAVE_ABILITY[save])
            if am:
                mods.append(Modifier(am, SAVE_ABILITY[save].title()))

        mods.extend(self._condition_mods("saves"))
        mods.extend(self._buff_mods("save_mod", save, ctx))
        mods.extend(self._aura_mods(ctx))
        return stack(mods)

    # A paladin's aura, the ally half (feat loop b4-other): `aura.save.<against>` on the
    # paladin's class document is "Each ally within 10 feet of her gains a +4 morale bonus
    # on saving throws against <fear | charm | compulsion> effects" (CRB, Paladin);
    # `aura.wide.<against>` widens it to 20 feet and `aura.lasts.<against>` keeps it while
    # she is unconscious (Ultimate Resolve, UM). All three auras print +4 morale.
    AURA_SAVE, AURA_WIDE, AURA_LASTS = "aura.save", "aura.wide", "aura.lasts"

    def _aura_mods(self, ctx: dict | None) -> list[Modifier]:
        raw = (ctx or {}).get("against") or ()
        against = {raw} if isinstance(raw, str) else set(raw)
        scene = getattr(current_moment(), "scene", None)
        here = getattr(scene, "actors", None) or {}
        if not against or self.ref not in here:
            return []
        from . import position
        from . import states as _states

        out = []
        for ref, other in here.items():
            if ref == self.ref or other.is_dead or not position._same_side(
                    scene, self.ref, ref):
                continue
            for tag in other.standing_tags():
                if not _states.matches(str(tag), self.AURA_SAVE):
                    continue
                word = str(tag)[len(self.AURA_SAVE) + 1:]
                if word not in against:
                    continue
                if other.is_down and not other.has_state(f"{self.AURA_LASTS}.{word}"):
                    continue
                reach = 20 if other.has_state(f"{self.AURA_WIDE}.{word}") else 10
                try:
                    feet = scene.distance_between(self.ref, ref)
                except Exception:  # noqa: BLE001 - unplaced: nobody is measured
                    feet = None
                if feet is None or int(feet) <= reach:
                    out.append(Modifier(4, f"{other.name}'s aura ({word})", "morale"))
        return out

    # --- ability checks and concentration ---------------------------------------------

    def ability_check_modifiers(self, ability: str, ctx: dict | None = None) -> list[Modifier]:
        """A plain ability check — d20 + the ability's modifier — and what moves it.

        `ctx` says what the check is made against (`{"against": "thirst"}`), which is
        what Endurance's "+4 on Constitution checks made to avoid nonlethal damage from
        starvation or thirst" asks (content/feats/mechanics). Until 2026-10-09 every
        ability check in the engine was built by hand as `[Modifier(con, "Constitution")]`:
        survival's thirst and hunger, the breath held underwater, the goo's Strength
        check. Nothing on the sheet could reach them — not a feat, and not sickened's
        "-2 on ability checks", which the condition table has always carried. The
        target is `<ability>_check` on the combat channel, Foundry PF1's `conChecks`.
        """
        ability = ability.strip().lower()
        mods: list[Modifier] = []
        am = self.ability_mod(ability)
        if am:
            mods.append(Modifier(am, ability.title()))
        mods.extend(self._condition_mods("ability_checks"))
        mods.extend(self._buff_mods("combat_mod", f"{ability}_check", ctx))
        return stack(mods)

    def concentration_modifiers(self, ctx: dict | None = None) -> list[Modifier]:
        """d20 + caster level + the casting ability's modifier (CRB p.206, Concentration),
        and what moves it — Combat Casting's +4 "when casting on the defensive or while
        grappled", asked through `ctx` (`{"casting": "defensively"}`).

        A creature with no casting class casts its spell-like abilities at its hit dice
        and Charisma, which is the Bestiary's rule for them ("concentration ... based on
        Charisma") and what a stat block's own concentration line is made of.
        """
        from . import casting

        cl = casting.caster_level(self)
        ability = casting.casting_ability(self)
        mods: list[Modifier] = []
        if cl:
            mods.append(Modifier(cl, "caster level"))
        else:
            mods.append(Modifier(max(1, int(self.hit_dice or 1)), "hit dice"))
            ability = ability or "cha"
        am = self.ability_mod(ability or "int")
        if am:
            mods.append(Modifier(am, (ability or "int").title()))
        mods.extend(self._buff_mods("combat_mod", "concentration", ctx))
        return stack(mods)

    def caster_level_check_modifiers(self, ctx: dict | None = None) -> list[Modifier]:
        """d20 + caster level, and what moves a caster level CHECK — the vocabulary's
        `combat_mod` target `caster_level`, read by nothing until the feat loop (b1,
        2026-11-22): the scroll above the reader's level (Cypher Magic's +2) and the check
        against spell resistance (`Engine._resists`, which adds the spell's own level)."""
        from . import casting

        mods = [Modifier(casting.caster_level(self), "caster level")]
        mods.extend(self._buff_mods("combat_mod", "caster_level", ctx))
        return stack(mods)

    # --- initiative -------------------------------------------------------------------

    def initiative_modifiers(self) -> list[Modifier]:
        mods: list[Modifier] = []
        if self.flat_initiative is not None:
            mods.append(Modifier(self.flat_initiative, "Initiative"))
            mods.extend(self._shifted("dex"))
        else:
            am = self.ability_mod("dex")
            if am:
                mods.append(Modifier(am, "Dex"))
        # The condition rows' own initiative terms: deafened's "-4 penalty on initiative
        # checks" (CRB, Deafened) sat on its row from the day the table was written and
        # nothing here read it (ponytail audit 2026-11-07).
        mods.extend(self._condition_mods("initiative"))
        mods.extend(self._buff_mods("combat_mod", "initiative"))
        return stack(mods)

    # --- attack and damage --------------------------------------------------------------

    def weapon(self, key: str | None = None) -> dict:
        """The weapon's statistics (`_weapon_stats`), with the held feats' threat range.

        Improved Critical: "When using the weapon you selected, your threat range is
        doubled" (CRB p.127), and keen's "doesn't stack with any other effect that
        expands the threat range of a weapon (such as the keen edge spell or the
        Improved Critical feat)" — so a row the layer already doubled (keen,
        `crit_range_printed`) is left as it is. A feat document's `crit_range`
        (`{"multiply": 2, "scope": {"weapon": "$target"}}`), read live like every feat
        term; a printed stat block already holds its own."""
        row = self._weapon_stats(key)
        # Feat loop b7-fixes: Cornugon Trip's "throw your spiked chain (as if it were a
        # thrown weapon with a range increment of 10 feet)" — the document's
        # `throws.<weapon>` tag gives the row a range increment it does not print.
        if not row.get("range_ft") and self._feat_throws(row, key):
            row = dict(row, range_ft=10)
        if row.get("stat_block") or row.get("crit_range_printed") is not None:
            return row
        mult = self._feat_threat(row, key)
        if mult > 1:
            row = dict(row, crit_range_printed=int(row.get("crit_range", 20) or 20))
            row["crit_range"] = doubled_threat(row["crit_range_printed"], mult)
        return row

    def _feat_throws(self, row: dict, key: str | None) -> bool:
        """Whether a held feat document's tags make this weapon a thrown one
        (`throws.<weapon key>`). Read off the feat list, not `has_state`: `weapon` is asked
        on every roll, and the standing tags walk the whole sheet."""
        if getattr(self, "_reading_feats", False) or not self.feats:
            return False
        from . import feats as feats_mod

        base = str(row.get("crafted_base") or key or self.wielded_key() or "").strip().lower()
        want = f"throws.{base}"
        return bool(base) and any(want in ((feats_mod.document(raw) or {}).get("tags") or ())
                                  for raw in self.feats)

    def _feat_threat(self, row: dict, key: str | None) -> int:
        """The best threat-range multiple a held feat document lays on this weapon."""
        if getattr(self, "_reading_feats", False):
            return 1
        from . import feats as feats_mod

        base = str(row.get("crafted_base") or key or self.wielded_key()).strip().lower()
        ctx = {"weapon": {"key": base}}
        best = 1
        from . import strike_feats

        for raw in self.feats:
            doc = strike_feats.widen(self, feats_mod.document(raw))
            spec = (doc or {}).get("crit_range")
            if isinstance(spec, dict) and _scope_holds(spec.get("scope"), doc, ctx):
                best = max(best, int(spec.get("multiply", 2) or 2))
        return best

    def _weapon_stats(self, key: str | None = None) -> dict:
        """The weapon's statistics.

        Goes through `rules.weapons` rather than reading `tables.WEAPONS` directly: the
        table holds eleven, the content file holds 456, and a player reaching for a glaive
        used to get `KeyError: no such weapon`.

        Then what the class documents say about it (`classfeatures.weapon_grants`): the
        monk's fist at the table's die for his level and size, ki strike's materials, the
        paladin's aura of faith. Measured 2026-10-05: a monk's unarmed strike was 1d3 at
        every level 1-20 — the weapons table's row for anybody's fist.
        """
        row = self._weapon_row(key)
        from . import classfeatures

        # A fist that may strike either way strikes to harm unless told otherwise.
        # Improved Unarmed Strike: "your unarmed strikes can deal lethal or nonlethal
        # damage, at your choice" (CRB p.129), and the monk's unarmed strike grants it.
        # Playtest 2026-11-15 #36: a Blood Bender (the class's `unarmed strike`, written
        # the monk's way) punched for "4 non-lethal" with no choice made. Non-lethal stays
        # hers to ask for, with no -4 (`lethality_swap`).
        if str(row.get("name", "")).lower().startswith("unarmed strike") \
                and not (row.get("stat_block") or row.get("natural")
                         or row.get("granted_by")) \
                and (self.has_state(STRIKES_EITHER_WAY)
                     or self.has_state(classfeatures.UNARMED_STRIKE)):
            row = dict(row, nonlethal=False)
        # Feat loop b6-partials: Boar Style's "bludgeoning damage or slashing damage with
        # your unarmed strikes", Snake Style's and Boar Ferocity's piercing, Tiger Style's
        # slashing — a document tag `unarmed.damage.<type>`. The fist stays bludgeoning
        # and strikes as each named type too (a damage reduction naming one is passed),
        # the book's "changing damage type is a free action" taken as always the better.
        if str(row.get("name", "")).lower().startswith("unarmed strike") \
                and not (row.get("stat_block") or row.get("natural")
                         or row.get("granted_by")):
            kinds = [str(t).rsplit(".", 1)[-1] for t in self.standing_tags()
                     if str(t).startswith(UNARMED_DAMAGE + ".")]
            have = list(row.get("strikes_as") or ())
            if any(k not in have for k in kinds):
                row = dict(row, strikes_as=have + [k for k in kinds if k not in have])
        if not self.char_class or row.get("stat_block") or row.get("natural") \
                or row.get("granted_by"):
            return row

        wanted = (key or self.wielded_key()).strip().lower()
        grants = classfeatures.weapon_grants(self, wanted)
        if "property.ki-focus" in ((row.get("magic") or {}).get("tags") or ()):
            # Ki focus (CRB): "allowing her to use her special ki attacks through the
            # weapon as if they were unarmed attacks. These attacks include the monk's ki
            # strike, quivering palm, and the Stunning Fist feat". Ki strike's materials
            # are the fist's grant (`classfeatures.weapon_grants`, "unarmed"); its strikes
            # pass through the blade. The fist's DIE does not: that is the body's, not a
            # ki attack. Stunning fist's charge is `Engine._charges_for`'s.
            fist = classfeatures.weapon_grants(self, "unarmed")
            if fist.get("strikes_as"):
                grants = dict(grants or {})
                grants["strikes_as"] = list(grants.get("strikes_as") or ()) + [
                    t for t in fist["strikes_as"] if t not in (grants.get("strikes_as") or ())]
        if not grants:
            return row
        row = dict(row)
        plain_fist = str(row.get("name", "")).lower().startswith("unarmed strike")
        if grants.get("damage") and plain_fist:
            row["damage"] = grants["damage"]
            row["damage_source"] = ", ".join(grants.get("sources") or ())
        if grants.get("strikes_as"):
            have = list(row.get("strikes_as") or ())
            row["strikes_as"] = have + [t for t in grants["strikes_as"] if t not in have]
        return row

    def shield_bash(self, key: str | None) -> dict | None:
        """The weapons-table row for a bash with the shield on this creature's arm, when
        `key` names it ("shield bash", "shield", the shield's table key or its record);
        None otherwise. A buckler and a tower shield do not bash (CRB, Shields).

        The table's shield rows refused to be wielded ("the rules hold one weapon at a
        time"), so before lane C2 no shield ever bashed and the bashing property (CRB:
        "deals damage as if it were a weapon of two size categories larger (a Medium light
        shield thus deals 1d6 points of damage and a Medium heavy shield deals 1d8 points
        of damage). The shield acts as a +1 weapon when used to bash.") had nothing to
        change. A bash is one attack in place of the weapon's; on a two-weapon full attack
        the shield may be the off hand's weapon (`off_hand: "shield"`, lane D 2026-11-22),
        and the two-weapon penalties are charged then (`two_weapon_penalty`).
        """
        from . import weapons as weapons_mod

        shield = str(self.shield or "none").strip().lower()
        if not key or shield in ("none", "buckler", "tower shield") \
                or shield not in SHIELDS:
            return None

        def norm(s) -> str:
            return " ".join(str(s or "").replace("-", " ").split()).lower()

        rec = self.shield_record()
        names = {norm(shield), "shield", "shield bash", "bash",
                 norm(SHIELDS[shield].get("name"))}
        if rec is not None:
            names |= {norm(rec.get("id")), norm(rec.get("name"))}
        if norm(key) not in names - {""}:
            return None
        try:
            row = dict(weapons_mod.get("light-shield" if "light" in shield
                                       else "heavy-shield"))
        except KeyError:
            return None
        row.pop("unwieldable", None)
        label = str((rec or {}).get("name") or SHIELDS[shield].get("name") or shield)
        row.update({"name": f"{label} (bash)", "shield_bash": True})
        tags = ()
        if rec is not None and isinstance(rec.get("magic"), dict) and self.layer_awake(rec):
            tags = tuple(str(t) for t in (layer_of(rec) or {}).get("tags") or ())
        if "property.bashing" in tags:
            # Two size steps up from the bearer's own die, one step at a time along Table
            # 6-5's progression (`weapons.SIZE_DIE`, Medium to Large): a Medium heavy
            # shield's 1d4 -> 1d6 -> 1d8 and a light one's 1d3 -> 1d4 -> 1d6, the book's
            # own two examples.
            die = weapons_mod.size_die(str(row.get("damage") or "1d4"),
                                       str(self.size or "medium"))
            for _ in range(2):
                die = weapons_mod.size_die(die, "large")
            row["damage"] = die
            row["bash_plus"] = 1
            # "Acts as a +1 weapon": magic for damage reduction, as any +1 is.
            row["strikes_as"] = sorted(set(row.get("strikes_as") or ()) | {"magic"})
        # Shield Master (CRB): "Add your shield's enhancement bonus to attacks and damage
        # rolls made with the shield as if it was a weapon enhancement bonus" - one
        # enhancement with bashing's +1, the better taken (feat loop b4).
        from . import strike_feats

        enh = strike_feats.shield_enhancement(self, rec)
        if enh > int(row.get("bash_plus") or 0):
            row["bash_plus"] = enh
            row["strikes_as"] = sorted(set(row.get("strikes_as") or ()) | {"magic"})
        return row

    def _weapon_row(self, key: str | None = None) -> dict:
        from . import weapons as weapons_mod

        from . import leveling

        bash = self.shield_bash(key) if key else None
        if bash is not None:
            return bash
        wanted = (key or self.wielded_key()).strip().lower()
        # A granted weapon rides every unarmed strike while its toggle holds, and
        # answers to its own aliases whether or not it is formed — the engine's gate
        # refuses the unformed swing with the forming ability's name, which it cannot
        # do if the weapon refuses to exist first. This used to be the armament's
        # hand-written special case (name list, condition, blood column, all in code);
        # now the class document states the same facts and any class stating them gets
        # the same weapon. A held weapon never carries a grant: it arms the fist and
        # only the fist.
        for g in leveling.granted_weapons(self):
            w = g["weapon"]
            aliases = {str(a).lower() for a in (w.get("aliases") or ())}
            rides_unarmed = (
                wanted in ("unarmed", "unarmed strike", "fist", "fists", "punch")
                and w.get("applies_to_unarmed") and g["key"]
                and self.has_condition(g["key"]))
            if wanted not in aliases and not rides_unarmed:
                continue
            base = dict(weapons_mod.get(str(w.get("base") or "unarmed")))
            base["name"] = str(w.get("name") or g["ability"])
            # The die is the class table's own column at this character's level — a
            # weapons-table entry cannot know who is asking, which is why it is built
            # here.
            if w.get("damage_column"):
                base["damage"] = (leveling.table_die(self, str(w["damage_column"]))
                                  or str(w.get("fallback_damage") or base["damage"]))
            if w.get("type"):
                base["type"] = str(w["type"])
            for carried in ("rider_column", "damage_label", "proficiency_as"):
                if w.get(carried):
                    base[carried] = str(w[carried])
            # Lethality is the document's to say and never the fist's. Every granted
            # weapon is built on the unarmed strike, which 1e makes non-lethal, and the
            # day a weapon's `nonlethal` flag was first read the blood armament's
            # "piercing/bludgeoning (or non-lethal)" would have silently become a sap.
            # `either` is that "(or non-lethal)": the wielder picks, with no -4.
            lethality = str(w.get("lethality") or "lethal").strip().lower()
            base["nonlethal"] = lethality == "nonlethal"
            if lethality == "either":
                base["lethality"] = "either"
            # The flags the engine keys on: which toggle must hold, and which ability
            # forms it — so a refusal can name the fix.
            base["granted_by"] = g["key"]
            base["formed_with"] = g["ability"]
            return self._granted_layer(base, g["key"])
        # A crafted weapon — the sword just made at the forge, by its record's id or name
        # (contract §5). Before the forge revamp this method knew the Core table, the
        # weapons file, granted weapons and natural attacks, and not the thing in your
        # hand: the base weapon's statistics, plus the record and its build.
        crafted = self._crafted_weapon(wanted)
        if crafted is not None:
            return crafted
        printed = self.stat_block_weapon(wanted)
        if printed is not None:
            return printed
        natural = self.natural_weapon(wanted)
        if natural is not None:
            return natural
        row = weapons_mod.get(wanted)
        if "/" in str(row.get("damage") or ""):
            # A double weapon: one end per swing (E2). The table's "1d6/1d6" raised
            # `BadDice` the moment it was rolled — 16 rows the smith sold, the bo staff
            # among them. Kept whole as `damage_text` for the sheet to show.
            row = dict(row, damage=weapons_mod.first_end_damage(row["damage"]),
                       damage_text=str(row["damage"]))
        return row

    def granted_properties(self, key: str) -> list:
        """The weapon special abilities laid on the weapon this toggle forms, as the
        `ActiveEffect`s that hold them (owner ask 2026-11-26 A2: the blood armament's
        corrosive, keen and vicious). One effect per property — remove it and the
        property is gone; there is no second store."""
        return [e for e in self.effects
                if (e.payload or {}).get("weapon_property")
                and (e.payload or {}).get("granted_by") == key]

    def _granted_layer(self, row: dict, key: str) -> dict:
        """The granted weapon's row with its held properties as a magic layer, built by
        the enchanter's own reader (`magic_layer.layer`) from the same property documents
        a forged blade carries — so the armament's keen is the scimitar's keen, read by
        `_with_layer` (threat range) and the attack's riders (`Engine._magic_dice`)."""
        held = self.granted_properties(key) if key else []
        if not held:
            return row
        from . import magic_layer

        rec = {"id": key, "name": row.get("name"), "weapon": "unarmed", "magic": {
            "properties": [{"id": str(e.payload["weapon_property"])} for e in held]}}
        lay = magic_layer.layer(rec)
        origin = held[0].origin
        for bucket in ("specs", "riders"):
            for d in lay.get(bucket) or ():
                d["origin"] = origin
        return _with_layer(row, lay)

    def wielded_key(self) -> str:
        """What this body swings when nobody names a weapon.

        `equipped`, then the first attack its stat block prints, then the fist. The middle
        step is the fix for 2026-09-27: an imported ogre has no `equipped` — its greatclub
        is a line of print, not an item — so every caller that wrote `equipped or
        "unarmed"` swung its fists, 1d3 plus Strength where the book says 2d8+7.
        """
        return (self.equipped or self.primary_attack_key() or "unarmed").strip().lower()

    def stat_block_attacks(self) -> dict[str, list[list[dict]]]:
        """The creature's printed attacks, read live off its stat block.

        Only for a body whose numbers ARE a stat block (no class): a printed "+7" is a
        total, and it is only honest on the sheet that printed it. Read live like
        `movement_modes` reads a climb speed, so correcting a creature on the bench
        corrects every one already standing in a scene, and nothing is copied onto the
        actor to go stale in a save.

        Asked of the block's own lines, never of `flat_attack`. That number is the import's
        first signed figure on the melee line, and a block can print attacks without one:
        a swarm makes no attack roll ("swarm (1d6 plus disease)", Bestiary 1 p. 313), a
        troop neither, and the PDF's en-dash minus ("heavy mace –1") read as no number.
        Gated on it until 2026-10-30, 43 printed blocks — 29 swarms and troops, and the
        aasimar, the naiad, the ratfolk, the sylph and ten more — had no attacks at all,
        and every one fought with 1d3 nonlethal fists.
        """
        if self.class_data:
            return {}
        doc = self._creature_doc()
        if not doc or not (doc.get("melee") or doc.get("ranged")):
            return {}
        # A saved creature whose id was retired, on a stand-in more than a CR from what it
        # was, is not that print: it fights on its own saved numbers (`bestiary.
        # stand_in_far`; a saved CR 1 nupperibo swung the CR 14 peri's +27 scimitar).
        from . import bestiary as bestiary_mod

        if bestiary_mod.stand_in_far(str(self.from_template or "")):
            return self._saved_attacks(doc)
        from . import compile_block, statblock_attacks

        # The compiled record when the block has a fresh one (every shipped printed block,
        # docs/compiled-bestiary-plan.md): read once at compile, never interpreted here.
        # Live for what has none — homebrew, a templated creature, a block edited since.
        rec = compile_block.record_for(doc)
        if rec is not None:
            return {cat: [[dict(a) for a in opt] for opt in rec["attacks"].get(cat) or ()]
                    for cat in ("melee", "ranged")}
        return statblock_attacks.of_block(doc)

    def printed_item(self, key: str) -> str:
        """The weapons-table key of the made weapon a printed attack named `key` stands
        on ("heavy flail" -> "heavy-flail", "broken scimitar" -> "scimitar"), or "" when
        the attack is the body's own — a bite, a claw, "tendrils" — or nothing printed.
        The print says what it carries; whether it still has it is the sheet's.

        A carried thing is one a hand can hold: `weapons.wieldable`, the answer `wear`
        and the re-arm already ask (E1), and the fist besides, which the table calls
        wieldable and which is still the body. Measured 2026-10-28 over the corpus, the
        first cut put "unarmed" on the weapons list of the monks (489 unarmed-strike and
        flurry-of-blows attacks), a "bomb" in the chemist's pack (97 bombs, alchemist's
        fire 9), the fiend-born rager's armour spikes in its hand (19), and shields,
        bolts and cannons (54 more) on the list of things to swing — 179 refused by
        `wieldable`, and the fists by name.
        """
        from . import weapons as weapons_mod

        found = self._find_stat_block_attack(key)
        if found is None:
            return ""
        a, _ = found
        base = str(a["base"] or "")
        if not base or a["natural"] or base == "unarmed":
            return ""
        return base if weapons_mod.wieldable(base)[0] else ""

    def has_printed(self, key: str) -> bool:
        """Can this body still strike with the printed attack named `key`? Always, for
        the body's own (a bite cannot be dropped); for a made weapon, while the sheet
        has it in hand or pack (`weapons`, `equipped`) — a disarmed halberd is still on
        the print and no longer the guard's to swing."""
        from . import weapons as weapons_mod

        item = self.printed_item(key)
        if not item:
            return self._find_stat_block_attack(key) is not None
        had = {weapons_mod.key_for(w) or str(w).lower()
               for w in [*self.weapons, self.equipped or ""] if w}
        return item in had

    def printed_arms(self) -> list[str]:
        """The printed attacks this body can still make, by printed name, print order:
        what a creature's turn is told it fights with."""
        return [k for k in dict.fromkeys(
                    a["key"] for cat in ("melee", "ranged")
                    for opt in self.stat_block_attacks().get(cat) or () for a in opt)
                if self.has_printed(k)]

    def take_up_printed_arms(self) -> None:
        """Put what the stat block says this body carries on the sheet, once: every
        printed made weapon onto `weapons`, and the primary one in `equipped` when it is
        one. Run by `from_dict`, so a creature spawned and a creature loaded from a save
        made before this are the same shape as a hand-written template's thug.

        Possession only. The numbers stay the print's, read live by `stat_block_weapon`
        through `weapon()` (docs/printed-attacks.md: corrected on the bench, corrected on
        every creature standing in a scene). What a body has in hand and in its pack is
        play state — a disarm empties the hand, a pick-up fills it, a looter takes it —
        and until 2026-10-28 it lived in two shapes: `equipped`/`weapons` for the thug,
        the print alone for the 4,722 of 7,111 imported blocks that print a made weapon.
        Each reader of the hand grew a fallback for the second shape and most did not:
        a disarm by 15 told "Guard holds nothing that can be knocked loose" and its next
        turn swung the halberd; a sunder broke nothing; `wear` refused the guard's own
        heavy flail; a fallen ogre's greatclub could not be looted; and the prose check
        cut true sentences about a teamster's club as a weapon nobody here held.
        """
        if self.print_armed:
            return
        from . import weapons as weapons_mod

        made = [self.printed_item(a["key"]) for cat in ("melee", "ranged")
                for opt in self.stat_block_attacks().get(cat) or () for a in opt]
        # And what its gear line lists, compiled: the ogre's four javelins, a guard's sap,
        # weapons the attack line never swings but the body carries all the same.
        made += self._carried_weapons()
        # One of each, by the table's key: the print says "shortsword", the gear "short
        # sword", and they are one blade.
        made = list({(weapons_mod.key_for(m) or m): m for m in made if m}.values())
        primary = self.printed_item(self.primary_attack_key()) if made else ""
        if not made:
            made, primary = self._arms_of_the_alias()
        if not made:
            return                       # a dog's bite is not a thing it carries
        self.print_armed = True
        have = {weapons_mod.key_for(w) or str(w).lower() for w in self.weapons}
        self.weapons += [m for m in made if (weapons_mod.key_for(m) or m) not in have]
        if not self.equipped:
            self.equipped = primary or None

    def _carried_weapons(self) -> list[str]:
        """The wieldable weapons in this body's compiled `carries`, by table key."""
        if self.class_data:             # the same gate as `stat_block_attacks`, and why
            return []
        from . import compile_block
        from . import weapons as weapons_mod

        rec = compile_block.record_for(self._creature_doc())
        out = []
        for it in (rec or {}).get("carries") or ():
            key = str(it.get("key") or "")
            if it.get("table") == "weapon" and key and key != "unarmed" \
                    and weapons_mod.wieldable(key)[0]:
                out.append(key)
        return out

    def _arms_of_the_alias(self) -> tuple[list[str], str]:
        """What a saved creature carries when its stat block is gone and its id now lands
        on one of the app's own people (`bestiary.alias_of`): that person's weapons, which
        are on a sheet, not printed.

        Option D (2026-10-29) removed the adventure rows. The owner's saves held five of
        them — four keepers and a clerk as `tian-merchant-sailor`, a robber as
        `commoner-outlaw`, a herbalist as `hedge-witch` — every one with an empty
        `weapons` list, because its shortspear or club was a line of print. Aliased to a
        build, which prints nothing, the print-reading above found no weapon and each of
        them would have fought with its fists from then on."""
        from . import bestiary as bestiary_mod
        from . import weapons as weapons_mod

        if self.class_data or not bestiary_mod.alias_of(self.from_template or ""):
            return [], ""
        doc = self._creature_doc() or {}
        if not doc.get("build"):
            return self._arms_of_a_far_stand_in(doc)
        # A forged weapon is a record in the build's stock ("1-longsword"), which the saved
        # body does not own: it takes the plain weapon the record is made on, the number on
        # its own sheet being the old print's, not the build's +1.
        stock = doc.get("stock") or {}

        def plain(w: str) -> str:
            rec = stock.get(w)
            return str(rec.get("base") or "") if isinstance(rec, dict) else w

        carried = [plain(str(w)) for w in [doc.get("equipped"), *(doc.get("weapons") or [])]
                   if w]
        made = [w for w in dict.fromkeys(carried) if w and weapons_mod.wieldable(w)[0]
                and (weapons_mod.key_for(w) or w) != "unarmed"]
        return made, (made[0] if made else "")

    def _saved_attacks(self, doc: dict) -> dict[str, list[list[dict]]]:
        """One attack for a saved creature on a far stand-in (`bestiary.stand_in_far`): the
        stand-in's primary attack for what the body strikes WITH — its name, natural or
        made, automatic like a swarm's, touch — at the creature's own saved numbers: its
        `flat_attack`, and its `flat_damage` as the dice and bonus. Never the stand-in's
        totals, iteratives, riders or extra dice, which are a creature a CR and more away.

        Not nothing: answered empty, the body fell back to the fist, and measured
        2026-10-30 a saved book swarm (CR 2) on the CR 14 gray goo struck "for 1 non-lethal
        bludgeoning" — the unarmed strike's die and its non-lethal rule, from a swarm."""
        from . import compile_block, statblock_attacks

        rec = compile_block.record_for(doc)
        printed = rec["attacks"] if rec is not None else statblock_attacks.of_block(doc)
        first = next((dict(opt[0]) for cat in ("melee", "ranged")
                      for opt in printed.get(cat) or () if opt), None)
        if first is None:
            return {}
        dice, bonus = first.get("dice"), 0
        m = re.match(r"\s*(\d+d\d+)\s*(?:([+-])\s*(\d+))?", str(self.flat_damage or ""))
        if m:
            dice = m.group(1)
            bonus = int(m.group(3) or 0) * (-1 if m.group(2) == "-" else 1)
        first.update({"bonuses": [int(self.flat_attack or 0)], "dice": dice, "bonus": bonus,
                      "count": 1, "riders": [], "extra": []})
        return {"melee": [[first]] if first.get("category") != "ranged" else [],
                "ranged": [[first]] if first.get("category") == "ranged" else []}

    def _arms_of_a_far_stand_in(self, doc: dict) -> tuple[list[str], str]:
        """The made weapons a far stand-in's print names (`bestiary.stand_in_far`): the
        things a saved bandit archer on a printed archer carries, swung on its own saved
        `flat_attack` because `stat_block_attacks` answers nothing for it. Possession only,
        as `take_up_printed_arms` is: without it the body had no weapon at all and fought
        with its fists. Natural attacks are the body and are not carried."""
        from . import bestiary as bestiary_mod
        from . import compile_block, statblock_attacks
        from . import weapons as weapons_mod

        if not bestiary_mod.stand_in_far(str(self.from_template or "")) \
                or not (doc.get("melee") or doc.get("ranged")):
            return [], ""
        rec = compile_block.record_for(doc)
        attacks = rec["attacks"] if rec is not None else statblock_attacks.of_block(doc)
        made = [str(a.get("base") or "") for cat in ("melee", "ranged")
                for opt in attacks.get(cat) or () for a in opt
                if not a.get("natural") and a.get("base") not in (None, "", "unarmed")]
        made = [w for w in dict.fromkeys(made) if weapons_mod.wieldable(w)[0]]
        return made, (made[0] if made else "")

    def primary_attack_key(self) -> str:
        """The first attack of the first melee option, else of the first ranged one, or "".

        The first printed is the primary one — the Bestiary prints a creature's best
        attack first, and 1e's single attack action uses exactly that one."""
        blocks = self.stat_block_attacks()
        for category in ("melee", "ranged"):
            for option in blocks.get(category) or ():
                if option:
                    return str(option[0]["key"])
        return ""

    def _find_stat_block_attack(self, key: str) -> tuple[dict, list[dict]] | None:
        """(attack, the option it sits in) for a name, or None.

        Exact printed name first, then the singular, then the family a model's word
        belongs to ("fangs" is the bite, "talons" the claws), then the weapon the name
        stands on ("+1 frost katana" answers to "katana"). Exact first so the skeleton's
        "2 claws" option is found by "claws" rather than the lone "claw" in the option
        before it.
        """
        from . import statblock_attacks as sa

        blocks = self.stat_block_attacks()
        if not blocks:
            return None
        want = " ".join(str(key or "").split()).lower()
        if not want:
            return None
        rows = [(a, opt) for cat in ("melee", "ranged")
                for opt in blocks.get(cat) or () for a in opt]
        one = sa.singular(want)
        tests = (
            lambda a: a["key"] == want or a["name"].lower() == want,
            lambda a: sa.singular(a["key"]) == one,
            lambda a: bool(a["kind"]) and a["kind"] == sa.natural_kind(want),
            lambda a: bool(a["base"]) and a["base"] in (want, want.replace(" ", "-"),
                                                        sa.base_weapon(want)),
        )
        for test in tests:
            for a, opt in rows:
                if test(a):
                    return a, opt
        return None

    def stat_block_weapon(self, key: str) -> dict | None:
        """A printed attack as a weapon the engine can swing, or None.

        The weapons table supplies what the print leaves out — a greatclub is two-handed
        and bludgeoning — and the print overrides everything it states: the dice ("2d8",
        a Large greatclub, not the table's Medium 1d10), the crit, and under `stat_block`
        the printed totals for every swing and the printed flat damage. Those two numbers
        reach a roll only through `attack_modifiers` and `damage_modifiers`, named as the
        stat block's, so the dice popup still itemises every term.
        """
        from . import statblock_attacks as sa
        from . import weapons as weapons_mod

        found = self._find_stat_block_attack(key)
        if found is None:
            return None
        a, option = found
        base = dict(weapons_mod.get(a["base"])) if a["base"] else {
            "name": a["name"], "category": a["category"], "light": False, "hands": 1,
            "finessable": False, "prof": "", "traits": []}
        typ = (a["type"] or (base.get("type") if a["base"] else "")
               or sa.NATURAL.get(a["kind"], "")
               # A printed name the tables do not know — "tendrils", "chains", "vines" —
               # with no damage word inside its parenthesis. Bludgeoning is what the
               # engine's unarmed fallback already called every one of these.
               or "bludgeoning")
        base.update({
            "name": re.sub(r"^\d+\s+", "", a["name"]),
            "damage": a["dice"],
            "type": typ,
            "crit_range": int(a["crit_range"] or (base.get("crit_range") if a["base"]
                                                  else 20) or 20),
            "crit_mult": int(a["crit_mult"] or (base.get("crit_mult") if a["base"]
                                                else 2) or 2),
            "category": a["category"],
            "nonlethal": bool(a["nonlethal"]),
            "natural": bool(a["natural"]),
            "stat_block": {
                "key": a["key"],
                "bonuses": list(a["bonuses"]),
                "damage_bonus": int(a["bonus"]),
                "extra": [dict(x) for x in a["extra"]],
                "riders": list(a["riders"]),
                "amounts": dict(a.get("amounts") or {}),
                # The compiled rider documents (`attack_riders.rules_for`, stored by the
                # compile); None for a block read live, whose riders the engine reads on
                # the hit that needs them (`Engine._printed_riders`).
                "rules": ([dict(r) for r in a["rules"]] if isinstance(a.get("rules"), list)
                          else None),
                "touch": bool(a["touch"]),
                "automatic": bool(a.get("automatic")),
                "ability": str(a.get("ability") or ""),
                "drain": bool(a.get("drain")),
                "option": [x["key"] for x in option],
                "origin": f"creature:{self.from_template}",
            },
        })
        base["stat_block"]["strength_share"] = sa.strength_share(
            a, option, int(base.get("hands", 1) or 1))
        if a["natural"]:
            base.update({"hands": 0, "prof": "natural", "light": False})
        return base

    def _attack_ability(self, weapon: dict, weapon_key: str | None = None) -> str | None:
        """A feat document's `attack_ability` substitution, when its clause holds.

        Weapon Finesse: `{"use": "dex", "if_better": true, "when": {"weapon":
        {"finessable": true}}}` — the one feat that is a switch rather than a number.
        It was a literal name-match in this method before stage 8.
        """
        from . import feats as feats_mod

        ctx = self._roll_context(weapon_key)
        for raw in self.feats:
            sub = (feats_mod.document(raw) or {}).get("attack_ability")
            if not isinstance(sub, dict) or not _when_holds(sub.get("when"), ctx):
                continue
            use = str(sub.get("use", "")).lower()
            if sub.get("if_better") and self.ability_mod(use) <= self.ability_mod("str"):
                continue
            return use
        return None

    def _cmb_ability(self) -> str | None:
        """A feat document's `cmb_ability` substitution: Agile Maneuvers' Dex for Str."""
        from . import feats as feats_mod

        for raw in self.feats:
            sub = (feats_mod.document(raw) or {}).get("cmb_ability")
            if isinstance(sub, dict) and sub.get("use"):
                return str(sub["use"]).lower()
        return None

    @staticmethod
    def _feat_name(feat: str) -> str:
        """"Weapon Focus (rapier)" -> "weapon focus"."""
        m = re.match(FEAT_TARGET_RE, feat.strip(), re.IGNORECASE)
        return (m.group("feat") if m else feat).strip().lower()

    @staticmethod
    def _feat_target(feat: str) -> str | None:
        m = re.match(FEAT_TARGET_RE, feat.strip(), re.IGNORECASE)
        return m.group("target").strip().lower() if m else None

    def _natural_doc(self) -> dict:
        """The document this body's natural attacks are read from: a companion's bond or
        the race, with what effects and feats lend it in front (`natural_weapon`)."""
        # An animal companion's body is its own document, in the same shape — a wolf's
        # bite with its die by size (`rules/animal_companion.py`) — and it is asked first,
        # because a body with no race reads as the default one.
        from . import animal_companion

        # A body an effect is holding — a wild shape's wolf, a rage's animal-fury bite —
        # before the body the race document describes: the form is the body while it
        # holds, and the effect's removal takes the jaws with it (law 2). The effect
        # carries its attacks in the race documents' shape, damage keyed by size.
        borrowed = [w for e in self.effects if isinstance(e.payload, dict)
                    for w in (e.payload.get("natural_weapons") or ())]
        # Feat loop b4-moves: a feat's own natural attack (Razortusk's bite), read live off
        # its document as every feat term is, so dropping the feat drops the jaws.
        from . import feats as _feats_mod

        borrowed += [w for raw in self.feats or ()
                     for w in ((_feats_mod.document(raw) or {}).get("natural_weapons") or ())]
        doc = animal_companion.natural_weapon_doc(self) or self._race_doc() or {}
        if borrowed:
            doc = {**doc, "weapons": borrowed + list(doc.get("weapons") or ())}
        return doc

    # Natural attacks that need a hand: "you cannot make a claw attack and also use that
    # hand to make attacks with a longsword" (CRB, Combat, Natural Attacks).
    # shortcut: claws alone are counted as hands; a slam or pincers on a world's people
    # may be arms too — upgrade when the race grammar says which limb an attack uses.
    _HAND_ATTACKS = frozenset({"claws"})
    # Bestiary, Universal Monster Rules, Rake: "can only be used while the monster is
    # grappling", never in an ordinary full attack.
    _GRAPPLE_ONLY = frozenset({"rake"})

    def natural_tail(self, weapon_key: str | None = None, off_hand: str = "") -> list[str]:
        """The natural attacks a full attack with `weapon_key` (and `off_hand`) adds, one
        key per swing, every one secondary.

        CRB, Combat, Natural Attacks: "You can make attacks with natural weapons in
        combination with attacks made with a melee weapon and unarmed strikes, so long as
        a different limb is used for each attack ... all of your natural attacks are
        treated as secondary natural attacks, using your base attack bonus minus 5 and
        adding only 1/2 of your Strength modifier on damage rolls"
        (d20pfsrd.com/gamemastering/combat/). Until 2026-11-28 a character's full attack
        was one weapon, so a goblin with a bite either held it as a hand weapon or never
        bit at all. Nothing when the swing is itself natural (that body's own full attack,
        `attack_sequence`) or printed (a stat block carries its own option). An unarmed
        strike holds no hand here: it may be a kick or a knee."""
        key = (weapon_key or self.wielded_key()).strip().lower()
        if self.natural_weapon(key) is not None or self.weapon(key).get("stat_block"):
            return []
        doc = self._natural_doc()
        if not doc.get("weapons"):
            return []
        busy = 0 if key == "unarmed" else int(self.weapon(key).get("hands", 1) or 1)
        off = str(off_hand or "").strip().lower()
        if off and off != "unarmed":
            busy += 1
        shield = str(self.shield or "none").strip().lower()
        if shield not in ("", "none", "buckler") and off != "shield":
            busy += 1
        out: list[str] = []
        for w in doc["weapons"]:
            name = " ".join(str(w.get("key") or w.get("name") or "").split()).lower()
            if not name or name in self._GRAPPLE_ONLY or self.natural_weapon(name) is None:
                continue
            n = max(1, int(w.get("count", 1) or 1))
            if name in self._HAND_ATTACKS:
                n, busy = max(0, n - busy), max(0, busy - n)
            out += [name] * n
        return out

    def natural_beside(self, held: str | None, swing: str) -> bool:
        """Whether `swing` is a natural attack riding a full attack made with `held`, a
        weapon or the fist (`natural_tail`): secondary, and no hand of a two-weapon set."""
        return (self.natural_weapon(swing) is not None
                and self.natural_weapon(held or self.wielded_key()) is None)

    def natural_weapon(self, key: str) -> dict | None:
        """A natural attack the race document grants — claws, a bite, a sting — as a
        weapon the sheet can swing, its die by this body's size.

        Built here rather than in the weapons table for the same reason a granted
        weapon is: the table cannot know who is asking, and a Small Korvu's claws are
        not a Medium one's. Aliases are the key and the name, singular or plural, so
        "claw", "claws" and "my talons" all reach the same entry (talons are claws).
        A natural weapon is always proficient — it is the body.
        """
        from . import weapons as weapons_mod

        want = " ".join(str(key or "").split()).lower()
        want = {"talon": "claws", "talons": "claws", "claw": "claws", "fangs": "bite",
                "teeth": "bite", "horns": "gore", "horn": "gore", "tail": "tail slap",
                "pincer": "pincers", "tentacles": "tentacle", "wing buffet": "wings",
                "wing": "wings"}.get(want, want)
        doc = self._natural_doc()
        if not doc:
            return None
        for w in doc.get("weapons") or ():
            names = {str(w.get("key", "")).lower(), str(w.get("name", "")).lower()}
            if want not in names:
                continue
            base = dict(weapons_mod.get("unarmed"))
            dice = w.get("damage") or {}
            base.update({
                "name": str(w.get("name") or w.get("key")),
                "damage": str(dice.get(str(self.size or "medium").lower())
                              or dice.get("medium") or base["damage"]),
                "type": str(w.get("type") or "bludgeoning"),
                "nonlethal": False, "prof": "natural", "natural": True,
                "count": int(w.get("count", 1) or 1),
                "secondary": bool(w.get("secondary")),
                # "If a creature has only one natural attack, it is always made using the
                # creature's full base attack bonus and adds 1-1/2 times the creature's
                # Strength bonus on damage rolls" (Bestiary, Universal Monster Rules,
                # Natural Attacks; d20pfsrd.com/bestiary/rules-for-monsters/
                # universal-monster-rules/#Natural_Attacks). One attack in all, counted
                # across the body's whole list.
                "sole": bool(w.get("sole", sum(int(x.get("count", 1) or 1)
                                               for x in doc.get("weapons") or ()) == 1)),
                "hands": 0,
            })
            return base
        return None

    def is_proficient(self, weapon_key: str | None = None) -> bool:
        """Proficiency comes from the class, or from a Martial/Simple Weapon Proficiency
        feat, or from the weapon being named specifically."""
        from . import weapons as weapons_mod

        key = (weapon_key or self.wielded_key()).strip().lower()
        if self.natural_weapon(key) is not None:
            return True                      # a body is proficient with itself
        # A crafted weapon is its base weapon for proficiency: a fighter trained in
        # longswords is trained in the one they just forged.
        crafted = self._crafted_weapon(key)
        if crafted is not None:
            key = str(crafted.get("crafted_base") or key)
        # A granted weapon is your own fists with something over them, so proficiency
        # is the proficiency the document names (`proficiency_as`, usually unarmed).
        # It is not in the weapons table — it is built on the wearer from a class
        # table column — so the table lookup found nothing, `prof` was None, and a
        # Blood Bender was told they were not proficient with their own hands: a −4
        # on every armed punch, visible in the dice popup.
        from . import leveling

        granted = leveling.granted_weapon_named(self, key)
        if granted:
            key = str(granted["weapon"].get("proficiency_as") or "unarmed")
        # The one key, however it was written: "light crossbow", "heavy-crossbow" and
        # "Short sword" are each one row, and the class list's tags are written in the
        # same keys (`standing_tags`). Measured 2026-09-30: the wizard's "heavy
        # crossbow" and the rogue's "short sword" matched no row, so both were -4.
        key = weapons_mod.key_for(key) or key
        w = weapons_mod.all_weapons().get(key, {})
        if self.flat_attack is not None:
            return True          # an NPC stat block's attack bonus already accounts for it
        # "All characters are proficient with unarmed strikes and any natural weapons
        # possessed by their race" (Core Rulebook p.141, two sentences above "Melee and
        # Ranged Weapons"). The unarmed row is filed `simple`, so every class whose list
        # names weapons one by one — the monk's, the wizard's, the druid's — was asked
        # for a `proficient.weapon.unarmed` tag nobody holds. Measured 2026-10-05: the
        # monk punched at -4 "not proficient with unarmed strike" at every level 1-20.
        if key == "unarmed":
            return True
        # Law 1: a permission is a tag. The class list and every proficiency feat
        # answer through `has_state`, never through a suffix match on the feat name.
        return (self.has_state(f"proficient.weapon.{key}")
                or bool(w.get("prof")) and self.has_state(f"proficient.{w['prof']}"))

    def choice_feat(self, choice: str) -> dict | None:
        """The held feat document that declares this attack-op choice, if any."""
        from . import feats as feats_mod

        for raw in self.feats:
            doc = feats_mod.document(raw)
            if doc and str(doc.get("choice", "")) == choice:
                return doc
        return None

    def can_power_attack(self) -> str | None:
        """None if legal, otherwise why not (`can_choose`)."""
        return self.can_choose("power_attack")

    def can_choose(self, choice: str) -> str | None:
        """None if this creature may declare this attack option, otherwise why not.

        The feat by its document (`choice`), the prerequisites from feats.json — BAB +1
        and Str 13 used to be hard-coded for Power Attack, a third copy beside the index
        and the table. A choice no feat declares may be a class feature's: the monk's
        flurry of blows is a choice on the class-feature document (`classfeatures.
        choices_of`), held while the class table grants it.
        """
        from . import classfeatures
        from . import feats as feats_mod

        if choice in UNIVERSAL_CHOICES:
            return None
        doc = self.choice_feat(choice)
        if doc is None:
            if choice in classfeatures.choices_of(self):
                return None
            named = ATTACK_CHOICE_FEATS.get(choice, choice.replace("_", "-"))
            try:
                named = feats_mod.get(named).name
            except KeyError:
                named = choice.replace("_", " ")
            return f"{self.name} does not have {named}"
        verdict = feats_mod.meets(self, doc["id"])
        if verdict["unmet"]:
            return f"{self.name} cannot use {doc['name']}: needs {', '.join(verdict['unmet'])}"
        return None

    def attack_choices(self) -> list[str]:
        """Every attack option this creature may declare now, in ATTACK_CHOICES order —
        what the combat bar offers (play/views.py `_attack_slots`)."""
        return [c for c in ATTACK_CHOICES if self.can_choose(c) is None]

    def lethality_swap(self, weapon_key: str | None = None,
                       lethality: str | None = None) -> str:
        """Why this swing takes the -4 for its lethality, or "" when it takes none.

        Core Rulebook p.191: a melee weapon that deals lethal damage may deal nonlethal
        instead, and a weapon that deals nonlethal — the unarmed strike included — may
        deal lethal instead, each at -4 on the attack roll. Two waivers, both the book's:
        Improved Unarmed Strike ("your unarmed strikes can deal lethal or nonlethal
        damage, at your choice"), which a monk has from 1st level; and a granted weapon
        whose document says `lethality: either`.

        Asked by the attack roll through `attack_modifiers`, like Power Attack's
        penalty, so the -4 arrives through the one modifier funnel and shows in the
        dice popup with its reason — never as a number the engine added beside it.
        """
        from . import classfeatures as classfeatures_mod
        from . import weapons as weapons_mod

        w = self.weapon(weapon_key)
        usual = weapons_mod.lethality_of(w)
        wanted = str(lethality or usual).strip().lower()
        if wanted == usual or w.get("lethality") == "either":
            return ""
        plain_fist = (str(w.get("name", "")).lower().startswith("unarmed strike")
                      and not w.get("natural") and not w.get("granted_by"))
        if plain_fist and (self.has_state(STRIKES_EITHER_WAY)
                           or self.has_state(classfeatures_mod.UNARMED_STRIKE)):
            return ""
        # The same waiver for a named weapon (feat loop b2): Whip Mastery's "You can deal
        # lethal damage with a whip, although you can still deal nonlethal damage when you
        # want" is `lethality.either.whip`, its document's tag.
        base = str(w.get("crafted_base") or weapons_mod.key_for(str(weapon_key or "")) or "")
        if base and self.has_state(f"{LETHALITY_EITHER}.{base}"):
            return ""
        # Bludgeoner (UC): "You take no penalty on attack rolls for using a lethal
        # bludgeoning weapon to deal nonlethal damage" - that direction only (feat loop b3).
        if wanted == "nonlethal" and usual == "lethal" \
                and "bludgeoning" in str(w.get("type") or "").lower() \
                and self.has_state(PULLS_BLUDGEONING):
            return ""
        # Stage Combatant (UC, feat loop b4-other): "When you make an attack with a weapon
        # that you have Weapon Focus in, you take no penalty on the attack roll when you
        # are attempting to make an attack that deals ... nonlethal damage."
        if wanted == "nonlethal" and self.has_state(PULLS_FOCUSED) and base \
                and base in self._focus_weapons():
            return ""
        if wanted == "nonlethal":
            return f"pulling the blow with a {w['name']} (non-lethal)"
        return f"striking to kill with a {w['name']}"

    def _focus_weapons(self) -> set[str]:
        """The weapon keys this creature's Weapon Focus feats name (a pick each)."""
        from . import feats as feats_mod
        from . import weapons as weapons_mod

        out = set()
        for raw in self.feats or ():
            feat, pick = feats_mod.resolve(raw)
            if feat is not None and feat.id == "weapon-focus" and pick:
                out.add(str(weapons_mod.key_for(pick) or pick).strip().lower())
        return out

    def attack_modifiers(
        self, weapon_key: str | None = None, iteration: int = 0,
        power_attack: bool = False, lethality: str | None = None, defender=None,
        thrown: bool = False, range_ft: float | None = None,
        beside_weapons: bool = False, choices=(), hand: str = "", off_light: bool = False,
    ) -> list[Modifier]:
        """`choices`: the attack options declared with the swing beyond Power Attack
        (ATTACK_CHOICES) — each a key in the roll context its documents' `when` asks.
        `hand`: "primary" or "off" on a two-weapon full attack (`two_weapon_penalty`).

        `range_ft` is the distance to the defender when the board can measure it
        (`Engine._gap_ft`); a `when: {"range_ft": {"lte": 30}}` term asks it —
        Point-Blank Shot's "+1 ... on ranged weapons at ranges of up to 30 feet". None
        (no map, the sheet's own line) drops the term, as every unevaluable clause is.

        `beside_weapons`: this natural attack follows a manufactured weapon's this turn,
        which makes it secondary (`strength_share`)."""
        w = self.weapon(weapon_key)
        key = (weapon_key or self.wielded_key()).strip().lower()
        mods: list[Modifier] = []
        printed = w.get("stat_block")
        # A melee weapon thrown (a dagger, a javelin) is a ranged attack for this roll:
        # Dexterity, not Strength, and none of the melee-only terms. Measured 2026-10-06
        # (enchanting leftovers): a thrown dagger rolled BAB + Str, as if it were stabbed.
        # Strength stays on its damage (`damage_modifiers`, untouched), which is the book's.
        ranged = w["category"] == "ranged" or (thrown and bool(w.get("range_ft")))
        # The ability this roll is made with: Dex for ranged, Dex for melee only when
        # Weapon Finesse applies and actually helps, else Str. Asked once for both the
        # derived number and the change a printed one takes (`printed_shift`).
        if ranged:
            ab, label = "dex", "Dex"
        elif (sub := self._attack_ability(w, key)):
            ab, label = sub, f"{sub.title()} (Finesse)"
        else:
            ab, label = "str", "Str"

        if printed:
            # The stat block's own total for THIS swing — "+11/+6" is two numbers, and
            # the second is the book's, not the first minus five. It already holds base
            # attack, Strength, size, masterwork, enhancement, Weapon Focus and a
            # secondary attack's -5, so none of those is added again below; what follows
            # it in this list is only what print cannot know (conditions, spells, water).
            # Past the printed list — Swift Strikes asking for one more — the last
            # printed swing is the one repeated.
            bonuses = printed["bonuses"] or [self.flat_attack or 0]
            mods.append(Modifier(int(bonuses[min(iteration, len(bonuses) - 1)]),
                                 f"{w['name']} (stat block)"))
            mods.extend(self._shifted(ab))
        elif self.flat_attack is not None:
            mods.append(Modifier(self.flat_attack, "attack bonus"))
            mods.extend(self._shifted(ab))
        else:
            mods.append(Modifier(self.bab, "BAB"))
            # A flurry's "base attack bonus from his monk class levels is equal to his
            # monk level" (CRB, Monk): the class document's `bab` term, in this roll's
            # context so it rides only the declared flurry.
            mods.extend(self._buff_mods("combat_mod", "bab", self._roll_context(
                key, **_declared(power_attack, choices))))
            am = self.ability_mod(ab)
            if am:
                mods.append(Modifier(am, label))

            from . import strike_feats

            if not self.is_proficient(key) \
                    and not strike_feats.improvised_waived(self, key, w, thrown):
                # Improved Improvisation (ARG): "Your nonproficiency penalty with weapons,
                # armor, and shields is halved" — its document's tag (feat loop b2).
                halved = self.has_state(NONPROFICIENCY_HALVED)
                mods.append(Modifier(int(NON_PROFICIENT_PENALTY / 2) if halved
                                     else NON_PROFICIENT_PENALTY,
                                     f"not proficient with {w['name']}"
                                     + (" (halved)" if halved else "")))
            # "If your Strength bonus is less than the strength rating of the composite
            # bow, you can't effectively use it, so you take a –2 penalty on attacks with
            # it. The default composite longbow requires a Strength modifier of +0 or
            # higher" (d20pfsrd.com/equipment/weapons/weapon-descriptions/
            # longbow-composite/).
            from . import weapons as weapons_mod

            rating = weapons_mod.strength_rating(w, key) if ranged and not thrown else None
            if rating is not None and self.ability_mod("str") < rating:
                mods.append(Modifier(-2, f"{w['name']} drawn below its Strength rating "
                                         f"(+{rating})"))
            # What is worn, on the swing (owner's ruling E3): an armour or shield the
            # wearer is not trained in puts its check penalty on attack rolls, the two
            # stacking, and a tower shield takes 2 off every attack. Penalties, so the
            # funnel stacks them whatever their names; each says what it is.
            from . import armour as armour_mod

            for value, why in armour_mod.attack_penalties(self):
                mods.append(Modifier(value, why))

            # Size only when the number was derived. A stat block's printed attack bonus
            # already includes the creature's size, and adding it again gave a small
            # NPC a free +1 on every swing.
            size_mod = SIZES.get(self.size, SIZES["medium"])["attack_ac"]
            if size_mod:
                mods.append(Modifier(size_mod, f"{self.size} size"))

        if iteration and not printed:
            mods.append(Modifier(-5 * iteration, f"iterative #{iteration + 1}"))
        # "Secondary attacks are made using the creature's base attack bonus –5"
        # (Bestiary, Universal Monster Rules, Natural Attacks; d20pfsrd.com/bestiary/
        # rules-for-monsters/universal-monster-rules/#Natural_Attacks). Derived numbers
        # only: a printed bonus already holds it. Before 2026-11-15 a companion's
        # secondary tail slap rolled at full base attack, as a primary bite does.
        share = self.strength_share(w, beside_weapons)
        if not printed and self.flat_attack is None and w.get("natural") and share == 0.5:
            # Multiattack (Bestiary): "secondary attacks with natural weapons take only a
            # -2 penalty" — its document's tag.
            mods.append(Modifier(-2 if self.has_state(MULTIATTACK) else -5,
                                 f"{w['name']}, secondary natural attack"))
        # Declared with the swing, like Power Attack, and charged whether the numbers
        # are derived or printed: a thug's stat-block bonus assumes the sap does what
        # a sap does, so swinging it to kill is still the -4 the book asks.
        swap = self.lethality_swap(key, lethality) if lethality else ""
        if swap:
            mods.append(Modifier(LETHALITY_SWAP_PENALTY, swap))
        # Shield Master (CRB): "You do not suffer any penalties on attack rolls made with
        # a shield while you are wielding another weapon" (feat loop b4).
        from . import strike_feats

        if hand and not strike_feats.shield_unpenalised(self, w):
            mods.append(self.two_weapon_penalty(hand, off_light))
        # CRB, Combat, Charge: "you get a +2 bonus on the attack roll". On the charge's own
        # blow only; the -2 AC is the stance the engine lays (`Engine._stance_terms`).
        if "charge" in (choices or ()):
            mods.append(Modifier(2, "charging"))

        mods.extend(self._condition_mods("attack"))
        if not ranged:
            mods.extend(self._condition_mods("melee_attack"))
        # What the water takes off this particular swing. Scoped to the damage TYPE
        # because that is how the Core Rulebook scopes it — a spear works down there and
        # a sword does not — which is why it cannot ride a condition's flat `attack` the
        # way `shaken` does.
        #
        # Read off this creature's OWN place id: the ground is inside the id (`~water:`),
        # `terrain_of` parses it and looks nothing up, and that is precisely why a sheet
        # with no world can still answer. The same reason `scene.biome` is derived.
        wet = self._water_penalty(w)
        if wet:
            mods.append(wet)
        # Weapon Focus and Power Attack arrive here now, scoped and conditional, from
        # their documents — never as literals appended above.
        mods.extend(self._buff_mods("combat_mod", "attack",
                                    self._roll_context(key, defender=defender,
                                                      thrown=ranged and thrown,
                                                      share=share,
                                                      **_declared(power_attack, choices),
                                                      **_hand_ctx(hand),
                                                      **_ranged_at(range_ft))))
        if w.get("bash_plus"):
            # A bashing shield "acts as a +1 weapon when used to bash" (`shield_bash`).
            mods.append(Modifier(int(w["bash_plus"]), f"{w['name']}, bashing",
                                 "enhancement"))
        return stack(mods)

    @staticmethod
    def two_weapon_penalty(hand: str, off_light: bool) -> Modifier:
        """The book's own two-weapon penalty on this hand's swing, before any feat.

        CRB, Combat, Two-Weapon Fighting (Table 8-7): "you suffer a -6 penalty with your
        regular attack or attacks with your primary hand and a -10 penalty to the attack
        with your off hand ... If your off-hand weapon is light, the penalties are
        reduced by 2 each" (an unarmed strike is light). The Two-Weapon Fighting feat's
        "+2 primary, +6 off" is its document's, through the funnel (`when: {"two_weapon":
        ...}`), so the feat's removal takes its relief with it."""
        base = -6 if hand == "primary" else -10
        if off_light:
            base += 2
        return Modifier(base, f"two-weapon fighting ({'primary' if hand == 'primary' else 'off'}"
                              f" hand{', light off-hand weapon' if off_light else ''})")

    def confirm_modifiers(self, weapon_key: str | None = None, defender=None,
                          choices=()) -> list[Modifier]:
        """What a roll to confirm a critical adds beyond the swing's own terms (the
        engine rolls it with the attack's modifiers plus these): Critical Focus's "+4
        circumstance bonus on attack rolls made to confirm critical hits" (CRB), the
        `crit_confirm` target, read nowhere else."""
        return self._buff_mods("combat_mod", "crit_confirm", self._roll_context(
            weapon_key, defender=defender, **_declared(False, choices)))

    def weapon_dice(self, weapon_key: str | None = None, choices=()) -> int:
        """How many extra times this blow rolls its weapon's dice: Vital Strike's
        "roll the weapon's damage dice for the attack twice" is one, Improved's three
        times two, Greater's four times three (`weapon_dice` terms, untyped, each feat
        +1 and each requiring the one before). The engine rolls them past the critical
        multiplier: "these extra weapon damage dice are not multiplied on a critical
        hit, but are added to the total" (CRB, Vital Strike)."""
        return max(0, sum(m.value for m in stack(self._buff_mods(
            "combat_mod", "weapon_dice", self._roll_context(
                weapon_key, **_declared(False, choices))))))

    def splash_attack_modifiers(self, defender=None) -> list[Modifier]:
        """The ranged touch attack a thrown flask is (CRB, Throw Splash Weapon: "make a
        ranged touch attack against the target. Thrown splash weapons require no weapon
        proficiency, so you don't take the –4 nonproficiency penalty").

        Base attack, Dexterity and size — or a stat block's printed attack bonus where
        there is no base attack to read — and everything a roll to hit already carries:
        conditions, timed bonuses, what is worn. No weapon is in it (a flask has no
        enhancement and no feat names it), and nothing melee-only. The engine adds the
        range increments and the board (`Engine._splash`)."""
        mods: list[Modifier] = []
        # The stand-in only for a block with no base attack to read (`flat_bab`): a touch
        # attack is base attack, Dex and size, and a weapon's printed total is not one.
        if self.flat_attack is not None and self.flat_bab is None:
            mods.append(Modifier(self.flat_attack, "attack bonus"))
        else:
            mods.append(Modifier(self.bab, "BAB"))
            dex = self.ability_mod("dex")
            if dex:
                mods.append(Modifier(dex, "Dex"))
            size_mod = SIZES.get(self.size, SIZES["medium"])["attack_ac"]
            if size_mod:
                mods.append(Modifier(size_mod, f"{self.size} size"))
        mods.extend(self._condition_mods("attack"))
        ctx = self._roll_context(None, defender=defender, thrown=True)
        # The flask, not whatever is in the hand: a sword's own record scopes its own
        # bonuses by `record`, and the flask is not that sword.
        ctx["weapon"] = {"key": "splash", "category": "ranged", "ranged": True,
                         "thrown": True, "splash": True, "hands": 1, "light": True,
                         "finessable": False, "slashing_or_piercing": False}
        mods.extend(self._buff_mods("combat_mod", "attack", ctx))
        return stack(mods)

    def attack_sequence(self, weapon_key: str | None = None, full_attack: bool = False,
                        choices=(), defender=None) -> list[int]:
        """How many attacks, at which iteration index. Iteratives are the exact kind of
        bookkeeping this app exists to carry.

        `choices`: the declared attack options (ATTACK_CHOICES), in the context the
        `extra_attacks`, `off_hand_attacks` and `bab` terms are asked in — Rapid Shot's
        "fire one additional time this round at your highest bonus", a flurry's ladder."""
        # `full_attack` in the context: haste's and Rapid Shot's extra are a full attack's
        # (`when: {"full_attack": true}`); Battle Blood's ki attack asks nothing and rides
        # a standard action too.
        # `defender`: the one the swings are at, when known — Medusa's Wrath's extra
        # strikes "must be made against a dazed, flat-footed ... foe" (feat loop b2).
        ctx = self._roll_context(weapon_key, full_attack=bool(full_attack),
                                 defender=defender, **_declared(False, choices))
        # A timed extra swing laid by an ability (`combat_mod` on `extra_attacks`, typed so
        # two of one kind give one): Battle Blood Ki Pool's "make 1 extra attack at highest
        # bonus" (content/classes/blood-bending.json), one more swing at iteration 0 on the
        # attack it is spent on — standard or full — and gone with the effect. Rapid Shot
        # and a monk's ki attack are the same shape, asked in the declared context.
        bonus = [0] * max(0, sum(m.value for m in stack(
            self._buff_mods("combat_mod", "extra_attacks", ctx))))
        if not full_attack:
            return [0] + bonus
        printed = self.weapon(weapon_key).get("stat_block")
        if printed:
            from . import statblock_attacks

            return statblock_attacks.swings({"bonuses": printed["bonuses"], "count": 1}) \
                + bonus
        # Speed (CRB): "when making a full-attack action, the wielder of a speed weapon may
        # make one extra attack with it. The attack uses the wielder's full base attack
        # bonus" — so the extra is one more swing at iteration 0, never a sixth
        # iterative. `extra_attacks` is the row's count per stacking group, the best of
        # each group once (`_with_layer`), so a speed weapon under haste gets one extra,
        # not two, the day haste has a document in the group.
        extra = [0] * int(self.weapon(weapon_key).get("extra_attacks", 0) or 0)
        if self.flat_attack is not None:
            return [0] + extra + bonus
        # Feat loop b5-core: a crossbow whose reload takes an action fires once in a full
        # attack (Rapid Reload's Normal, CRB); the extra shots would each need a reload.
        from . import reloading

        if reloading.one_shot(self, weapon_key or self.equipped or ""):
            return [0]
        # A natural weapon never takes iteratives: "You do not receive additional natural
        # attacks for a high base attack bonus. Instead, you receive additional attack
        # rolls for multiple limb and body parts capable of making the attack" (CRB,
        # Combat, Natural Attacks). Until 2026-11-08 a bite at BAB +6 rolled at +6/+1 like
        # a sword (ponytail audit); now it is one roll per limb (`count`), each at the
        # full bonus.
        w = self.weapon(weapon_key)
        if w.get("natural"):
            return [0] * max(1, int(w.get("count", 1) or 1)) + extra + bonus
        # A flurry counts its iteratives off the monk level (`bab` terms), and adds its
        # two-weapon ladder with the same weapon (`off_hand_attacks` asked WITHOUT a hand:
        # a flurry's extra blows are "any combination of unarmed strikes or attacks with
        # a special monk weapon", at full Strength — not an off hand's).
        bab = self.bab + sum(m.value for m in stack(self._buff_mods("combat_mod", "bab", ctx)))
        ladder = list(range(self.off_hand_count(ctx)))
        return list(range(len(iterative_attacks(bab)))) + extra + bonus + ladder

    def off_hand_count(self, ctx: dict) -> int:
        """The off-hand ladder's length in this context: 0/-5/-10 for one, two, three
        (`off_hand_attacks`, untyped, stacking — Improved and Greater Two-Weapon
        Fighting each add one; a flurry's class document gives its own). A two-weapon
        full attack starts at one by the rule itself (`attack_plan`)."""
        return max(0, min(3, sum(m.value for m in stack(
            self._buff_mods("combat_mod", "off_hand_attacks", ctx)))))

    def attack_plan(self, weapon_key: str | None = None,
                    full_attack: bool = False, choices=(),
                    off_hand: str = "", defender=None,
                    naturals: bool = True) -> list[tuple[str, int]]:
        """Every swing of this attack, as (weapon key, iteration) in the order thrown.

        A character's full attack is one weapon at falling bonuses, which is what
        `attack_sequence` has always answered. A monster's is not: an owlbear's full
        attack is claw, claw, bite, and a troll's bite, claw, claw — several weapons in
        one action, which a list of iteration numbers for one weapon cannot say. Measured
        2026-09-27: `full_attack` gave every stat-block creature exactly one swing.

        So a stat-block full attack is the whole printed option the named attack sits in
        (the book's "or" separates options; its commas are one full attack), each entry
        swung as often as `statblock_attacks.swings` reads off the print. A single attack
        is the named entry's first, best swing.

        A character's full attack with a weapon or the fist ends with the body's natural
        attacks, each secondary (`natural_tail`); `naturals=False` leaves them off, for
        the callers that count where the off hand begins.
        """
        key = (weapon_key or self.wielded_key()).strip().lower()
        w = self.weapon(key)
        printed = w.get("stat_block")
        if not printed:
            plan = [(key, i) for i in self.attack_sequence(key, full_attack, choices,
                                                           defender=defender)]
            if off_hand and full_attack:
                # Two-weapon fighting: "you can get one extra attack per round with that
                # weapon" (CRB, Combat), and Improved/Greater add the -5 and -10 swings —
                # after the primary hand's, the order the book prints them in.
                off = off_hand.strip().lower()
                ctx = self._roll_context(off, two_weapon="off",
                                         **_declared(False, choices))
                plan += [(off, i) for i in range(1 + self.off_hand_count(ctx))]
            if full_attack and naturals:
                plan += [(k, 0) for k in self.natural_tail(key, off_hand)]
            return plan
        if not full_attack:
            return [(printed["key"], 0)]
        from . import statblock_attacks

        found = self._find_stat_block_attack(key)
        option = found[1] if found else []
        return [(a["key"], i) for a in option for i in statblock_attacks.swings(a)]

    def damage_modifiers(
        self, weapon_key: str | None = None, power_attack: bool = False, defender=None,
        thrown: bool = False, range_ft: float | None = None,
        beside_weapons: bool = False, choices=(), hand: str = "",
    ) -> list[Modifier]:
        """`thrown`, `range_ft` and `beside_weapons` as `attack_modifiers` takes them: a
        thrown dagger is a ranged weapon for Point-Blank Shot's damage as it is for the
        attack roll."""
        w = self.weapon(weapon_key)
        key = (weapon_key or self.wielded_key()).strip().lower()
        mods: list[Modifier] = []
        printed = w.get("stat_block")
        if printed:
            # The printed "+7" of "2d8+7": Strength at whatever multiple this attack
            # takes it (1.5 on a two-hander or a lone natural attack, half on a
            # secondary one), enhancement and Weapon Specialization, already summed by
            # the book. Never Strength again on top — that double count is what an
            # importer that re-derives from the ability scores gets wrong.
            if printed["damage_bonus"]:
                mods.append(Modifier(int(printed["damage_bonus"]),
                                     f"{w['name']} (stat block)"))
            # What has happened to Strength since the print (`printed_shift`), at the
            # same multiple the rule below takes a derived Strength at.
            moved = self._strength_on_damage(w, key, thrown, self.printed_shift("str"),
                                             self.strength_share(w, beside_weapons))
            if moved:
                mods.append(Modifier(moved, "Strength since printed"))
        else:
            # Str applies to melee damage even when Finesse supplied the attack roll —
            # Weapon Finesse changes the attack, never the damage. This is a standard
            # place to get 1e wrong.
            am = self._strength_on_damage(w, key, thrown, self.ability_mod("str"),
                                          self.strength_share(w, beside_weapons, hand))
            if am:
                mods.append(Modifier(am, "Str"))
        mods.extend(self._condition_mods("damage"))
        # The one funnel, which this list alone never read: a `combat_mod` aimed at
        # damage was accepted, saved, shown on the sheet — and absent from every
        # damage roll. Found by Blood Rage's +2 damage the day it became a document.
        # Weapon Specialization and Power Attack's damage ride it too, from their
        # documents, against the weapon in hand.
        mods.extend(self._buff_mods("combat_mod", "damage",
                                    self._roll_context(
                                        key, defender=defender,
                                        thrown=bool(thrown and w.get("range_ft")),
                                        share=self.strength_share(w, beside_weapons, hand),
                                        **_declared(power_attack, choices),
                                        **_hand_ctx(hand),
                                        **_ranged_at(range_ft))))
        if w.get("bash_plus"):
            mods.append(Modifier(int(w["bash_plus"]), f"{w['name']}, bashing",
                                 "enhancement"))
        return stack(mods)

    def strength_share(self, w: dict, beside_weapons: bool = False,
                       hand: str = "") -> float:
        """The multiple of the Strength BONUS this swing's damage takes: 1.5, 1 or 0.5.

        Core Rulebook, Combat, "Strength Bonus": "when you deal damage with a weapon that
        you are wielding two-handed, you add 1-1/2 times your Strength bonus" and "when
        you deal damage with a weapon in your off hand, you add only 1/2 your Strength
        bonus" (legacy.aonprd.com/coreRulebook/combat.html). Bestiary, Natural Attacks:
        secondary attacks "add only 1/2 the creature's Strength bonus on damage rolls";
        a sole natural attack "adds 1-1/2 times"; and creatures that also attack with
        manufactured weapons "treat all of their available natural attacks as secondary
        attacks" (d20pfsrd.com/bestiary/rules-for-monsters/universal-monster-rules/
        #Natural_Attacks). The off hand is a two-weapon full attack's (`hand="off"`, lane
        D 2026-11-22). A printed attack carries its own (`statblock_attacks.strength_share`).

        One reader for both things the book hangs on these cases: the damage's Strength
        (`_strength_on_damage`) and Power Attack's rungs (the roll context's
        `strength_share`). Power Attack (CRB p.131, aonprd.com/FeatDisplay.aspx?
        ItemName=Power%20Attack): "This bonus to damage is increased by half (+50%) if
        you are making an attack with a two-handed weapon, a one handed weapon using two
        hands, or a primary natural attack that adds 1-1/2 times your Strength modifier on
        damage rolls. This bonus to damage is halved (–50%) if you are making an attack
        with an off-hand weapon or secondary natural attack." Before 2026-11-15 the feat's
        document asked `hands: 2`, so a lone bite took the plain rung and a secondary
        tail slap the full one."""
        printed = w.get("stat_block")
        if printed and printed.get("strength_share") is not None:
            return float(printed["strength_share"])
        # The off hand of a two-weapon full attack (lane D, 2026-11-22): "a weapon in
        # your off hand, you add only 1/2 your Strength bonus" — unless Double Slice's
        # tag says the off hand strikes whole.
        if hand == "off":
            return 1.0 if self.has_state(OFF_HAND_FULL_STRENGTH) else 0.5
        if w.get("natural"):
            if w.get("secondary") or beside_weapons:
                return 0.5
            return 1.5 if w.get("sole") else 1.0
        if w.get("category") == "melee" and int(w.get("hands", 1) or 1) >= 2:
            return 1.5
        return 1.0

    @staticmethod
    def _strength_on_damage(w: dict, key: str, thrown: bool, am: int,
                            share: float = 1.0) -> int:
        """The Strength a swing's damage takes, given the modifier `am` and the multiple
        `share` of it this swing takes (`strength_share`).

        Core Rulebook, Combat, "Strength Bonus" (legacy.aonprd.com/coreRulebook/
        combat.html): a melee or thrown weapon adds the Strength modifier; the 1-1/2 and
        1/2 multiples are of the BONUS, so a penalty stays whole (rounded down, as 1e
        rounds), and a thrown two-hander (a spear) is not wielded two-handed when it
        leaves the hand; slings add it too; a bow that is not composite takes a penalty
        and never a bonus; a crossbow or a firearm takes neither. Measured 2026-11-07
        (ponytail audit #31) before this: with Str 16 a greatsword added +3 where the book
        says +4, and a sling and every thrown javelin and dart added nothing.

        A composite bow: "this feature allows you to add your Strength bonus to damage, up
        to the maximum bonus indicated for the bow. ... If you have a penalty for low
        Strength, apply it to damage rolls when you use a composite longbow"
        (d20pfsrd.com/equipment/weapons/weapon-descriptions/longbow-composite/). Its
        rating is `weapons.strength_rating`; until 2026-11-15 there was no field and a
        composite bow at Str 16 added nothing.

        A thrown ranged-row weapon is one the table knows with a range and no ammunition
        (javelin, dart, bolas); a ranged row the table does not know (a granted ray) is
        left at nothing, as before."""
        from . import weapons as weapons_mod

        if not am:
            return 0
        if w.get("category") == "melee":
            if am > 0 and share != 1.0 and not (thrown and w.get("range_ft")):
                return int(am * share)
            return am
        base = str(w.get("crafted_base") or key)
        if weapons_mod.key_for(base) is None:
            return 0
        families = weapons_mod.ammo_families(base)
        if not families:
            return am if w.get("range_ft") else 0
        if "sling bullets" in families:
            return am
        if "arrows" in families and am < 0:
            return am
        rating = weapons_mod.strength_rating(w, key)
        if "arrows" in families and rating is not None:
            return min(am, rating)
        return 0

    def damage_dice(self, weapon_key: str | None = None) -> str:
        """The dice one swing rolls: a double weapon's first end (`weapon`, E2)."""
        if self.flat_damage and weapon_key is None:
            return self.flat_damage
        return self.weapon(weapon_key)["damage"]

    # --- defence -----------------------------------------------------------------------

    def ac_modifiers(self, against: str = "melee", flat_footed: bool = False,
                     attacker=None, provoked_by: str = "") -> list[Modifier]:
        mods = [Modifier(10, "base")]
        loses_dex = flat_footed or self.loses_dex_to_ac

        if self.flat_ac is not None:
            mods = self._printed_ac_modifiers()
        else:
            # A forged suit's row comes from its build (`armour_stats`): its material's AC
            # folded into the armour bonus, its max Dex moved.
            armour = self.armour_stats()
            shield = self.shield_stats()
            # Typed, so the channels collide as 1e intends: bracers of armour over a
            # breastplate is the better of the two, not the sum, while a ring's
            # deflection sits beside either untouched.
            melded = self._melded_gear()
            if armour["ac"] and "armour" not in melded:
                mods.append(Modifier(armour["ac"], armour["name"], "armour"))
            if shield["ac"] and "shield" not in melded:
                mods.append(Modifier(shield["ac"], shield["name"], "shield"))
            if self.natural_armour:
                mods.append(Modifier(self.natural_armour, "natural armour",
                                     "natural armour"))

            # A tower shield caps Dex as armour does (CRB Table 6-6: "+2"), and the lower
            # cap is the one that holds.
            # Armour training raises the SUIT's cap (CRB, Fighter: "increases the maximum
            # Dexterity bonus allowed by his armor"), never the tower shield's.
            dex = min(self.ability_mod("dex"),
                      int(armour["max_dex"]) + self._armour_training()["max_dex"],
                      int(shield.get("max_dex", 99)))
            if dex:
                mods.append(Modifier(dex, "Dex"))

            # As with attack: a printed AC already accounts for size.
            size_mod = SIZES.get(self.size, SIZES["medium"])["attack_ac"]
            if size_mod:
                mods.append(Modifier(size_mod, f"{self.size} size"))

        mods.extend(self._condition_mods("ac"))
        mods.extend(self._condition_mods(f"ac_{against}"))
        mods.extend(self._buff_mods("combat_mod", "ac"))
        if against == "ranged":
            # Arrow catching (CRB shield ability): "a +1 deflection bonus to AC against
            # ranged weapons". Typed, so a ring of protection's deflection and this take
            # the better, as 1e's stacking says.
            for spec, name, _ in self.worn_specs_of("deflect_ranged"):
                n = int(spec.get("deflection", 0) or 0)
                if n:
                    mods.append(Modifier(n, f"{name} (against ranged)", "deflection"))
        # The scoped terms, asked of THIS attacker and this kind of attack: a smite's
        # deflection against the smitten, a dodge "against melee attacks". Only an
        # effect's own scoped modifiers are added here — the unscoped ones arrived on the
        # line above, and feats and gear keep the context-free read they always had.
        if attacker is not None:
            mods.extend(self._scoped_effect_mods(
                "combat_mod", "ac", {"attacker_actor": attacker, "attack": against}))
        # And a feat's (feat loop b1): Low Profile's "+1 dodge bonus to AC against ranged
        # attacks", Back to Back's "+2 ... against attacks from opponents flanking you".
        # The kind of attack is always known here; whether this attacker flanks is asked
        # of the board the blow is made on (`position.flanking_with`), no board no flank.
        mods.extend(self._feat_mods("combat_mod", "ac",
                                    self._ac_context(against, attacker,
                                                     opportunity=bool(provoked_by)),
                                    scoped=True))
        # An attack of opportunity this creature's own movement drew (`provoked_by`, set
        # by the engine on the swing it splices): Mobility's "+4 dodge bonus to Armor
        # Class against attacks of opportunity caused when you move out of or within a
        # threatened area" (CRB p.131), its own target so no other AC term is asked twice.
        if provoked_by == "movement":
            # In the AC's context (feat loop b2): Underfoot's +2 is against "a larger
            # opponent's" swing, asked of the attacker (`when.attacker.larger`).
            mods.extend(self._buff_mods("combat_mod", "ac_moving",
                                        self._ac_context(against, attacker)))
        if loses_dex:
            # Denied Dex is denied dodge too — 1e: "any situation that denies you your
            # Dexterity bonus also denies you dodge bonuses". A negative Dex stays: a
            # clumsy creature caught flat-footed is no harder to hit for it. `_buff_mods`
            # already drops dodge for a lose-Dex CONDITION; being caught flat-footed at
            # attack time (`flat_footed=True`) never reached it, for any character.
            mods = [m for m in mods
                    if not (m.value > 0 and (m.source == "Dex" or m.type == "dodge"))]
        if self.is_helpless:
            # Core Rulebook p.197, "Helpless Defenders": Dexterity treated as 0, a -5
            # modifier, and -4 AC against melee. The helpless row's note had said "treated
            # as Dex 0; melee attackers gain +4 to hit" since the table was written, and
            # nothing read it — so a sleeping guard was as hard to hit as a flat-footed
            # one (found 2026-09-27 building the coup de grâce). Asked of the vocabulary
            # once, not written into the five helpless rows, where an unconscious AND
            # dying body would have taken the -4 twice.
            mods = [m for m in mods if m.source != "Dex"] + [Modifier(-5, "Dex 0 (helpless)")]
            if against == "melee":
                mods.append(Modifier(-4, "helpless, against melee"))
        # Feat loop b4-maneuver: a rider's shield lent to the steed (Mounted Shield).
        from . import maneuver_feats

        mods.extend(maneuver_feats.lent_shield(self))
        # Feat loop b5-maneuver: Favored Defense, Blundering Defense.
        mods.extend(maneuver_feats.ac_terms(self, attacker, loses_dex))
        from . import spell_feats                       # feat loop b5-spells

        mods.extend(spell_feats.covering(self))
        return stack(mods)

    def _ac_context(self, against: str, attacker=None, opportunity: bool = False) -> dict:
        """The roll context an AC is asked in: the attack's kind, who makes it, and
        whether they flank this creature on the board of the moment."""
        ctx: dict = {"attack": against, "flanked": False}
        # The moment, for the board questions an AC term may ask (feat loop b3: Duck and
        # Cover's ally beside wielding a shield), as the CMD line passes it.
        sit = situation_of(self)
        if sit is not None:
            ctx["situation"] = sit
        if opportunity:
            ctx["opportunity"] = True
        if attacker is not None:
            ctx["attacker_actor"] = attacker
            scene = getattr(current_moment(), "scene", None)
            # Reach Defense (Dragonslayer's Handbook): "against attacks of opportunity
            # from opponents that are not adjacent to you" — on the board, edge to edge.
            here = getattr(scene, "positions", {}).get(self.ref) if scene else None
            there = getattr(scene, "positions", {}).get(attacker.ref) if scene else None
            if here is not None and there is not None and getattr(scene, "grid", None):
                from .grid import SQUARE_FT, distance_between

                ctx["adjacent"] = distance_between(
                    tuple(here[:2]), self.size or "medium",
                    tuple(there[:2]), attacker.size or "medium") <= SQUARE_FT
            if scene is not None and against == "melee":
                from . import position

                try:
                    ctx["flanked"] = bool(position.flanking_with(scene, attacker, self))
                except Exception:  # noqa: BLE001 - an unplaced body flanks nobody
                    ctx["flanked"] = False
        return ctx

    def _melded_gear(self) -> set[str]:
        """Which of "armour" and "shield" give no AC right now, and why it is the rule.

        - **A new body.** "Your gear melds into your new form ... Items that provide
          constant bonuses ... continue to function while melded in this way (with the
          exception of armor and shield bonuses, which cease to function)" (CRB,
          Polymorph). Until 2026-10-06 a druid in wild shape kept her breastplate's +6 —
          the druid document's own `not_yet` said so — so the wild property (CRB: "The
          wearer ... preserves his armor bonus (and any enhancement bonus) while in a wild
          shape") had nothing to preserve. Asked of `buff.form` (every shape-taking
          ability's tag), never of the ability's name; a suit or shield carrying
          `property.wild` keeps its bonus.
        - **No body.** Ghost touch armour "can be picked up, moved, and worn by corporeal
          and incorporeal creatures alike" (CRB) — the second clause lane C left: any
          other suit on an incorporeal wearer gives nothing.
        A stat block's printed AC never comes here (`_printed_ac_modifiers`)."""
        polymorphed = self.has_state("buff.form")
        ghostly = self.has_state("subtype.incorporeal")
        if not polymorphed and not ghostly:
            return set()
        out = set()
        for slot, rec in (("armour", self.armour_record()), ("shield", self.shield_record())):
            tags = ()
            if rec is not None and isinstance(rec.get("magic"), dict) \
                    and self.layer_awake(rec):
                tags = tuple(str(t) for t in (layer_of(rec) or {}).get("tags") or ())
            if polymorphed and "property.wild" not in tags:
                out.add(slot)
            if ghostly and "property.ghost-touch-armour" not in tags:
                out.add(slot)
        return out

    def _printed_ac_modifiers(self) -> list[Modifier]:
        """A stat block's printed AC, as the typed terms it is made of.

        Measured 2026-09-25: `flat_ac` became ONE untyped modifier, so flat-footed, touch
        and every lose-Dex condition did nothing against any of the bestiary's creatures —
        wolf 14/14/14, ogre 17/17/17 — while the attack tell still said "(flat-footed)".
        The stat block's own note ("+4 armor, +1 Dex, +1 dodge, +9 natural, -2 size") is
        read into typed terms, so the rules that ask about types can see them. Whatever
        the note does not account for is one untyped remainder, which is what keeps the
        total EXACTLY the printed number: a note with a conditional or a typo must never
        change a creature's AC. A creature with no note (the hand-written townsfolk) has
        its Dex modifier as the only term it can name.
        """
        from . import bestiary as bestiary_mod

        doc = self._creature_doc() or {}
        note = doc.get("ac_note", "")
        parts = bestiary_mod.ac_parts(note)
        stated = None if parts else bestiary_mod.ac_numbers(note)
        if stated:
            # "touch 10, flat-footed 15": no breakdown, but the two numbers the rules
            # need. What flat-footed takes away is Dex and dodge; what touch ignores is
            # armour, shield and natural armour — one term each, sized to land exactly on
            # the printed numbers.
            touch, flat = stated
            lost = max(0, int(self.flat_ac) - flat)
            worn = max(0, int(self.flat_ac) - touch)
            parts = [(lost, "Dex", ""), (worn, "armour and natural armour",
                                         "natural armour")]
            parts = [p for p in parts if p[0]]
        elif not parts:
            # The Dex the block was printed with, so the remainder below is the print's
            # and the change since is added once, after it.
            dex = ability_modifier(self.abilities.get("dex", 10))
            parts = [(dex, "Dex", "")] if dex else []
        terms = [Modifier(10, "base")] + [Modifier(v, src, typ) for v, src, typ in parts]
        rest = int(self.flat_ac) - sum(m.value for m in stack(terms))
        if rest:
            terms.append(Modifier(rest, "stat block"))
        # The total is the print's EXACTLY until Dexterity moves (`printed_shift`): an
        # entangled goblin's -4 Dex is -2 AC. Folded into the Dex term itself rather than
        # added beside it, so losing Dex to AC (flat-footed, stunned) takes the bonus
        # that is left and keeps a penalty, as `ac_modifiers` does for a derived AC.
        shift = self.printed_shift("dex")
        if shift:
            at = next((i for i, m in enumerate(terms) if m.source == "Dex"), None)
            if at is None:
                terms.append(Modifier(shift, "Dex"))
            else:
                terms[at] = Modifier(terms[at].value + shift, "Dex", terms[at].type)
        return terms

    # The three channels a touch attack ignores. Named as bonus TYPES rather than as
    # equipment fields, which is the whole point: a mage armor spell, a bracer, a
    # crafted hide and a barkskin all grant one of these and none of them is the
    # `armour` slot, so subtracting the armour table's number left every one of them
    # inflating touch AC. 1e's rule is about the type, so the code asks about the type.
    _TOUCH_IGNORES = ("armour", "shield", "natural armour")

    def touch_ac_modifiers(self, flat_footed: bool = False,
                           attacker=None, against: str = "melee") -> list[Modifier]:
        """Armour class against a touch attack: everything except what you are wearing.

        This was `ac() - armour[ac] - shield[ac] - natural_armour`, three table lookups
        subtracted from a finished total — so it saw the armour a character wore and
        was blind to every other source of the same three bonuses. A `combat_mod`
        aimed at `touch_ac` reached nothing at all, and the thirteen crafted hides
        whose own notes read "worked into armour" were typed untyped and counted
        towards a number they have no business in.

        `against` is the touch attack's kind, as `ac_modifiers` takes it: a ray or a
        thrown flask is "ranged", and a prone defender is +4 against it where she is -4
        against a hand. Measured 2026-11-07 (ponytail audit #38) when this always asked
        for melee: a prone goblin's ranged touch AC was 9, where it is 17.
        """
        # Stacked again with the touch terms: two shield-typed touch terms (Snapping
        # Turtle Clutch's +1 and Shell's +2) are the better one, never the sum (b2-styles).
        return stack([m for m in self.ac_modifiers(against, flat_footed, attacker)
                      if (m.type or "") not in self._TOUCH_IGNORES]
                     + self._buff_mods("combat_mod", "touch_ac"))

    def touch_ac(self, flat_footed: bool = False, attacker=None,
                 against: str = "melee") -> int:
        return sum(m.value for m in self.touch_ac_modifiers(flat_footed, attacker, against))

    def ac(self, against: str = "melee", flat_footed: bool = False, attacker=None,
           provoked_by: str = "") -> int:
        return sum(m.value for m in self.ac_modifiers(against, flat_footed, attacker,
                                                      provoked_by))

    def _magic_held_off(self):
        """Which of this creature's effects contribute nothing right now: every magical
        one while `MAGIC_SUPPRESSED` holds, and one spell's own while an effect suppressing
        it holds (feat loop b7-fixes: Shatterspell's "suppresses the effect for 1 round";
        `dispel.sunder` lays it, its payload naming the spell's `origin`). Read live, so
        the suppression's end gives the numbers back; the spell's clock runs underneath."""
        from .dispel import SUPPRESSES

        every = self.has_state(MAGIC_SUPPRESSED)
        quiet = {str((e.payload or {}).get(SUPPRESSES)) for e in self.effects
                 if (e.payload or {}).get(SUPPRESSES)}
        return lambda e: (every and is_magical(e)) or (bool(quiet) and e.origin in quiet)

    def _scoped_effect_mods(self, kind: str, target: str, ctx: dict) -> list[Modifier]:
        """Only the effect modifiers that carry a scope (`vs`, `when`) and hold for ctx.

        The other half of `_buff_mods`' scope check, for a builder whose ordinary read
        has no context: the AC line. See `_effect_scope_holds`."""
        want = str(target).lower()
        held_off = self._magic_held_off()
        out: list[Modifier] = []
        for e in self.effects:
            if held_off(e):
                continue
            for m in e.modifiers:
                amount = int(m.get("amount", 0) or 0)
                if (m.get("vs") or m.get("when")) and m.get("kind") == kind \
                        and str(m.get("target", "")).lower() == want and amount \
                        and _effect_scope_holds(m, ctx):
                    out.append(Modifier(amount, e.source or e.name or "a preparation",
                                        _bonus_type(m.get("bonus_type"))))
        if kind == "combat_mod" and want in ("ac", "touch_ac", "cmd") and self.loses_dex_to_ac:
            out = [m for m in out if m.type != "dodge"]
        return out

    # --- combat manoeuvres ---------------------------------------------------------
    #
    # CMB  = BAB + Str modifier + special size modifier
    # CMD  = 10 + BAB + Str modifier + Dex modifier + special size modifier
    #
    # The *special* size modifier runs the opposite way from the one that applies to
    # attack rolls and AC: Small is -1 here and +1 there. That is why SIZES carries two
    # separate columns, and getting them crossed makes every small creature better at
    # grappling than it should be.

    def cmb_modifiers(self, maneuver: str | None = None,
                      power_attack: bool = False, choices=(),
                      defender=None) -> list[Modifier]:
        # Feat loop b7-fixes: Power Attack's -1 "on all melee attack rolls and combat
        # maneuver checks" holds until the bearer's next turn (its stance).
        power_attack = power_attack or self.has_state("buff.stance.power-attack")
        # Tiny or smaller creatures use Dex in place of Str for CMB, and so does a feat
        # document's `cmb_ability` (Agile Maneuvers, which did nothing before 2026-11-15).
        uses_dex = self.size in ("fine", "diminutive", "tiny")
        ab = "dex" if uses_dex else (self._cmb_ability() or "str")
        if self.flat_cmb is not None:
            # The block's printed CMB (`flat_cmb`), moved by what has happened to the
            # ability since (`printed_shift`).
            mods = [Modifier(self.flat_cmb, "CMB"), *self._shifted(ab)]
        elif self.flat_attack is not None and self.flat_bab is None:
            # A block that states neither CMB nor base attack (the hand-written
            # townsfolk, a save from before 2026-11-08): the attack bonus is the closest
            # honest stand-in. With a base attack to read, the rule below derives it.
            mods = [Modifier(self.flat_attack, "CMB"), *self._shifted(ab)]
        else:
            mods = [Modifier(self.bab, "BAB")]
            mods.append(Modifier(self.ability_mod(ab), ab.title()))
            size_mod = SIZES.get(self.size, SIZES["medium"])["cmb_cmd"]
            if size_mod:
                mods.append(Modifier(size_mod, f"{self.size} size"))

        # "A grappled creature takes a -2 penalty on all attack rolls and combat maneuver
        # checks, except those made to grapple or escape a grapple" (CRB, Grappled): the
        # maintaining check and the escape (`Engine._op_escape`) read the grapple's own
        # name here, and the grappled row's -2 stays off them.
        mods.extend(self._condition_mods(
            "attack", but="state.held.grappled" if maneuver in ("grapple", "escape") else ""))
        # The one funnel, which this list alone never read — the same gap
        # damage_modifiers had: a `combat_mod` aimed at cmb was in the authoring
        # vocabulary, validated, saved, and absent from every manoeuvre roll. The
        # Improved/Greater <manoeuvre> family arrives here scoped to the manoeuvre.
        # `defender`: the creature the manoeuvre is made against, so a term may ask of it
        # (Kobold Style's "against enemies denied their Dexterity bonus"). Feat loop b1.
        mods.extend(self._buff_mods("combat_mod", "cmb",
                                    self._roll_context(None, maneuver=maneuver,
                                                       defender=defender,
                                                       **_declared(power_attack,
                                                                   choices))))
        return stack([m for m in mods if m.value])

    def cmd_modifiers(self, flat_footed: bool = False,
                      maneuver: str | None = None, attacker=None) -> list[Modifier]:
        if self.flat_cmd is not None:
            # The print, moved by what Strength and Dexterity have done since
            # (`printed_shift`), so its Dex part is the creature's Dex now.
            mods = [Modifier(self.flat_cmd, "CMD"), *self._shifted("str"),
                    *self._shifted("dex")]
            if (flat_footed or self.loses_dex_to_ac) and self.ability_mod("dex") > 0:
                # A printed CMD includes Dex; a creature denied Dex to AC does not add it
                # — flat-footed, and every lose-Dex condition (stunned, blinded, pinned).
                # Until 2026-11-08 only the `flat_footed` argument was asked, so a stunned
                # ogre kept its Dex in CMD while the derived branch below dropped it.
                mods.append(Modifier(-self.ability_mod("dex"), "no Dex to AC"))
        else:
            mods = [Modifier(10, "base"), Modifier(self.bab, "BAB"),
                    Modifier(self.ability_mod("str"), "Str")]
            loses_dex = flat_footed or self.loses_dex_to_ac
            if not loses_dex:
                mods.append(Modifier(self.ability_mod("dex"), "Dex"))
            size_mod = SIZES.get(self.size, SIZES["medium"])["cmb_cmd"]
            if size_mod:
                mods.append(Modifier(size_mod, f"{self.size} size"))

        # "Any penalties to a creature's AC also apply to its CMD" (CRB p.199): a
        # condition row's and an effect's alike. Until 2026-11-08 only the condition rows
        # were read, so rage's -2 AC (an effect's `combat_mod`) left CMD untouched —
        # the filter below keeps only bonuses.
        mods.extend(m for m in self._condition_mods("ac") if m.value < 0)
        mods.extend(m for m in self._buff_mods("combat_mod", "ac") if m.value < 0)
        # And the bonuses the book names: "A creature can also add any circumstance,
        # deflection, dodge, insight, luck, morale, profane, and sacred bonuses to AC to
        # its CMD" (CRB p.199, Combat Maneuver Defense; legacy.aonprd.com/coreRulebook/
        # combat.html). Until 2026-11-01 only the `cmd` target was read, so Ansel's Dodge
        # feat raised his AC and not his CMD: the sheet said 22 where the book says 23.
        # Asked of the same channels `ac_modifiers` reads, typed, so `stack` keeps the
        # best of each named type and a ring's deflection is counted once. A printed CMD
        # already carries the block's own gear and feats, so only what is laid on it
        # since (a spell, a potion) is added there; dodge goes with Dex when it is lost.
        loses = flat_footed or self.loses_dex_to_ac
        if self.flat_cmd is not None:
            source = list(self._buff_mods("combat_mod", "ac"))
        else:
            source = list(self.ac_modifiers(flat_footed=flat_footed))
        mods.extend(m for m in source
                    if m.value > 0 and (m.type or "") in CMD_FROM_AC
                    and not (loses and m.type == "dodge"))
        # 1e grants Improved <manoeuvre> to CMD as well as CMB; the old branch gave
        # CMB alone, and the document says both.
        # `attacker`: who makes the manoeuvre, which a term may ask of (`attacker`,
        # Coordinated Defense's larger foe, Solo Maneuvers' lone one), and the moment,
        # for the board questions (`ally_beside`, `sole_threat`). Feat loop b1.
        ctx: dict = {"maneuver": maneuver} if maneuver else {}
        if attacker is not None:
            ctx["attacker_actor"] = attacker
        sit = situation_of(self)
        if sit is not None:
            ctx["situation"] = sit
        mods.extend(self._buff_mods("combat_mod", "cmd", ctx or None))
        from . import maneuver_feats                       # feat loop b5-maneuver

        mods.extend(maneuver_feats.cmd_terms(self, attacker))
        return stack([m for m in mods if m.value])

    def cmd(self, flat_footed: bool = False) -> int:
        return sum(m.value for m in self.cmd_modifiers(flat_footed))

    # --- state ------------------------------------------------------------------------

    # --- temporary hit points ---------------------------------------------------------

    @property
    def temp_hp(self) -> int:
        return sum(e.amount for e in self.effects if e.kind == "temp_hp")

    @property
    def temp_hp_source(self) -> str:
        return ", ".join(e.source for e in self.effects
                         if e.kind == "temp_hp" and e.source)

    def _temp_effects(self) -> list[ActiveEffect]:
        return [e for e in self.effects if e.kind == "temp_hp"]

    def _new_temp_effect(self, amount: int, source: str,
                         rounds: int | None, origin: str = "") -> ActiveEffect:
        return ActiveEffect(name=source or "temporary hit points", kind="temp_hp",
                            source=source, origin=origin, amount=amount,
                            duration="until-dismissed" if rounds is None else "rounds",
                            rounds_left=rounds, stacking="stack")

    def allows(self, rule: str) -> bool:
        if rule not in ACTOR_RULES:
            raise KeyError(f"no such rule {rule!r}")
        return bool(self.overrides.get(rule, False))

    def gain_temp_hp(self, amount: int, source: str = "",
                     rounds: int | None = None, origin: str = "") -> dict:
        """1e: temporary hit points from different sources do not stack — the best applies.

        Adding them would be the obvious implementation and it is wrong in a way that
        compounds: two 10-point sources would read as 20, survive a hit that should have
        dropped the character, and nothing on the sheet would show why.

        Refreshing the *same* source is not stacking, so re-entering a rage sets that pool
        back to its own value rather than being ignored for being equal.

        A class may be exempted through `temp_hp.stacks`, and Blood Bending is: hit points
        are its resource, and a Coagulator layering Blood Sponge over a ward is the path
        working as written rather than a rule being broken.

        The *magic effect stacking* house rule is a third, distinct behaviour: different
        sources each keep their own pool, but the same source reapplies — its pool is set
        back to the new value, never added to. That last clause is what separates it from
        `temp_hp.stacks`, where same-source accumulation is the class's whole design.
        """
        amount = max(0, int(amount))
        existing = next((e for e in self._temp_effects() if e.source == source), None)
        if existing is not None and origin:
            existing.origin = origin

        if houserules.magic_stacking() and not self.allows("temp_hp.stacks"):
            if existing:
                existing.amount, existing.rounds_left = amount, rounds
                return {"temp_hp": self.temp_hp, "refreshed": True, "source": source,
                        "stacked": True}
            self.effects.append(self._new_temp_effect(amount, source, rounds, origin))
            return {"temp_hp": self.temp_hp, "added": amount, "source": source,
                    "stacked": True}

        if self.allows("temp_hp.stacks"):
            if existing:
                existing.amount += amount
                existing.rounds_left = rounds
            else:
                self.effects.append(self._new_temp_effect(amount, source, rounds, origin))
            return {"temp_hp": self.temp_hp, "added": amount, "source": source,
                    "stacked": True}

        if existing:
            existing.amount, existing.rounds_left = amount, rounds
            self.effects = [e for e in self.effects
                            if e.kind != "temp_hp" or e is existing]
            return {"temp_hp": amount, "refreshed": True, "source": source}

        if amount > self.temp_hp:
            was = self.temp_hp
            self.effects = [e for e in self.effects if e.kind != "temp_hp"]
            self.effects.append(self._new_temp_effect(amount, source, rounds, origin))
            return {"temp_hp": amount, "replaced": was, "source": source}
        return {"temp_hp": self.temp_hp, "ignored": amount,
                "source": self.temp_hp_source}

    def _spend_temp_hp(self, amount: int) -> int:
        """Drain the pools that expire soonest first.

        The alternative — draining the largest, or whatever happens to be first — throws
        away the longest-lasting protection to soak a hit the short-lived pool could have
        taken, which is never what a player wants and is invisible when it happens.
        """
        spent = 0
        order = sorted(self._temp_effects(),
                       key=lambda e: (e.rounds_left is None, e.rounds_left or 0))
        for pool in order:
            if spent >= amount:
                break
            take = min(pool.amount, amount - spent)
            pool.amount -= take
            spent += take
        self.effects = [e for e in self.effects
                        if e.kind != "temp_hp" or e.amount > 0]
        return spent

    def clear_temp_hp(self, source: str | None = None) -> int:
        """Drop temporary hit points — all of them, or one source's when a buff ends."""
        gone = sum(e.amount for e in self._temp_effects()
                   if source is None or e.source == source)
        self.effects = [e for e in self.effects
                        if e.kind != "temp_hp"
                        or (source is not None and e.source != source)]
        return gone

    def healing_extra(self) -> int:
        """What a heal by rest or by magic adds (`healing_extra` terms: Fast Healer)."""
        return max(0, sum(m.value for m in stack(self._buff_mods("combat_mod",
                                                                 "healing_extra"))))

    def heal(self, amount: int) -> int:
        """Healing restores real hit points only, and never past your maximum.

        Temporary hit points are explicitly not restored by healing — they are not damage
        you have taken, so there is nothing there to cure.
        """
        amount = max(0, int(amount))
        before = self.hp
        self.hp = min(self.hp_max, self.hp + amount)
        # 1e: curing hit point damage removes an equal amount of non-lethal damage. Miss
        # this and a character healed to full still lies there unconscious from a beating.
        self.heal_nonlethal(amount)
        healed = self.hp - before
        # Blood Bond: healing with nowhere to land banks as temporary hit points. The
        # non-lethal clearing above does NOT count against the bank: in 1e it is a
        # rider — "healing that raises your hit points also removes an equal amount of
        # nonlethal damage" — not a spender, so the cure's points are consumed only by
        # real hit points. This went wrong twice in opposite directions before landing
        # here: first the bank ignored the rider question entirely, then a "fix" made
        # the rider eat the pool, and a full-health bender carrying non-lethal drank a
        # 16-point cure and banked nothing.
        spare = amount - healed
        if spare > 0 and self.allows("heal.overflow_temp_hp"):
            self.gain_temp_hp(spare, source="overflowing vitality")
        return healed

    # --- immunity, resistance and vulnerability ------------------------------------------

    def immune_to(self, dtype: str) -> bool:
        """Whether damage of this type simply does not land.

        Matched on the normalised damage type rather than the printed word, so `Immune
        electricity` stops a shock and `Immune undead traits` — which names a bundle of
        rules, not a damage type — stops nothing here and waits for the save path.
        """
        want = normalise_damage_type(dtype)
        # The stat block's printed line, and the race document's `immune.<energy>` tag
        # (an eidolon evolution, or a world's own people): one question, two sources.
        return (any(normalise_damage_type(t) == want for t in self.immunities)
                or self.has_state(f"immune.{want}"))

    def _spend_ward(self, dtype: str, amount: int) -> tuple[int, str]:
        """(points absorbed, by what) from a discharging immunity to this energy; the ward
        goes when it is spent, the way a temporary hit point pool does."""
        want = normalise_damage_type(dtype)
        for e in self._defence("immunity"):
            left = int(e.payload.get("absorbs", 0) or 0)
            if left and normalise_damage_type(str(e.payload.get("against", ""))) == want:
                take = min(left, amount)
                e.payload["absorbs"] = left - take
                if not e.payload["absorbs"]:
                    self.remove_effects(match=lambda x, e=e: x is e)
                return take, e.source or e.name
        return 0, ""

    def immune_to_nonlethal(self) -> bool:
        """Whether nonlethal damage simply does not land on this creature.

        The printed line through the same table every other immunity reads — "undead
        traits" and "construct traits" carry it, and three stat blocks print "nonlethal
        damage" bare — and a race document's `immune.nonlethal` tag, the same two
        sources `immune_to` asks.
        """
        from . import states

        return bool(states.immunity_blocks(self.immunities, "nonlethal")
                    or self.has_state("immune.nonlethal"))

    def resistance(self, dtype: str) -> int:
        """Points of this energy shrugged off. 0 when none applies.

        1e does not stack two resistances against the same energy — the better one
        applies — and nothing in the data produces two, but `max` says so rather than
        leaving it to chance.
        """
        want = normalise_damage_type(dtype)
        printed = max((v for k, v in self.resistances.items()
                       if normalise_damage_type(k) == want), default=0)
        # `resist.<energy>.<points>` from the race document. The better one applies.
        import re as _re

        tagged = 0
        for tag in self.standing_tags():
            m = _re.match(r"^resist\.([a-z-]+)\.(\d+)$", str(tag))
            if m and normalise_damage_type(m.group(1)) == want:
                tagged = max(tagged, int(m.group(2)))
        # What is worn (`worn_specs_of`): the forged suit's build (a fire-forged steel's
        # resistance 2), a shield or suit of energy resistance, a catalogue ring, a
        # cloak's layer — live-read like everything worn. The better one applies.
        forged = max((int(s.get("amount", 0) or 0)
                      for s, _, _ in self.worn_specs_of("resistance")
                      if normalise_damage_type(str(s.get("target") or "")) == want),
                     default=0)
        # A feat's or an effect's, through the funnel at `resist.<energy>` (b2-styles:
        # Djinni Spirit's "electricity resistance equal to your base attack bonus or monk
        # level ... while using Djinni Style", its `when` the stance and the Dexterity).
        fed = sum(m.value for m in stack(self._buff_mods("combat_mod", f"resist.{want}")))
        return max(printed, tagged, forged, fed)

    def vulnerable_to(self, dtype: str) -> bool:
        want = normalise_damage_type(dtype)
        return any(normalise_damage_type(t) == want for t in self.vulnerabilities)

    # --- damage reduction -------------------------------------------------------------

    def damage_reduction(self, dtype: str = "untyped",
                         traits: tuple[str, ...] = (),
                         lethality: str = "lethal") -> Reduction | None:
        """The one DR that applies to this attack, or None.

        1e is specific on both counts, and both are easy to get wrong in the generous
        direction: DR does not touch energy damage, and when a creature has several kinds
        of DR **only the best applicable one applies** — they do not add up.
        """
        if not is_physical(dtype):
            return None
        # One read path. `reductions` is a VIEW over the damage_reduction effects, so
        # seeding the pool from it and then walking the effects again would count every
        # innate DR twice — and best-only would hide it, right up until two sources
        # differed. The loop below sees the standalone effects and the `dr` riders that
        # ability documents carry, which is all of them.
        pool: list[Reduction] = []
        # Class documents join the statblock's own DR here rather than by writing
        # into `reductions`, for the same reason worn gear is live-read: Iron Clot
        # is permanent and tier-scaled, and an applied copy would go stale the
        # moment the character levels. Best-only still holds across all sources.
        from . import leveling

        def wants(d: dict) -> bool:
            # A dr may declare `against: nonlethal` — Blood Buffer guards what enemies
            # deal, never what the bender pays, and costs bypass this method entirely
            # by going straight to take_nonlethal. Plain DR applies to both, as 1e says.
            against = str(d.get("against") or "").lower()
            return not against or against == lethality

        for d in leveling.standing_dr(self):
            if wants(d):
                pool.append(Reduction(d["amount"], d["bypass"], d["source"]))
        # The class table's own DR — the barbarian's 1/— at 7th rising to 5/— at 19th, the
        # paladin's 5/evil at 17th and 10/evil at 20th, armour mastery's 5/— — read off the
        # class's feature documents live, so it follows the level. Measured 2026-10-05: a
        # level-20 barbarian and paladin both had `dr=[]`.
        classes = self.class_reductions()
        for r in classes:
            pool.append(r)
        # A document that says it adds to a class's DR (`stacks_with: "class"`) — orange
        # war paint's 1/—, which "stacks with damage reduction gained via a character
        # class, such as barbarian" (AoN) — is offered alone AND added to each class DR
        # that nothing else bypasses differently (same bypass: 1/— onto a barbarian's
        # 1/— is 2/—). Best-only still picks among the results. Before 2026-10-30 the
        # paint's 1 beside a 7th-level barbarian's 1/— was best-of-two: still 1.
        # Feat loop b6-rules: Stalwart's "If you are denied your Dexterity bonus to AC, you
        # are also denied this DR" - a `needs_dex` DR is not there while exposed.
        exposed = self.loses_dex_to_ac

        def off(e) -> bool:
            return exposed and bool((e.payload or {}).get("needs_dex"))

        adders = [e for e in self.effects if e.kind == "damage_reduction" and not off(e)
                  and str((e.payload or {}).get("stacks_with") or "") == "class"]
        for e in adders:
            d = dict(e.payload or {})
            if int(d.get("amount", 0) or 0) <= 0 or not wants(d):
                continue
            for r in classes:
                if r.bypass == str(d.get("bypass") or ""):
                    pool.append(Reduction(r.amount + int(d["amount"]), r.bypass,
                                          f"{r.source} and {e.source or e.name}"))
        # What is worn (`worn_specs_of`): adamantine armour's book DR, invulnerability's
        # 5/magic, a catalogue item's — read live while worn (contract §5), so taking it
        # off takes the DR with it.
        # A suit's DR may be conditional on who struck (celestial bronze: "against magical
        # beasts and monstrous humanoids"). The blow names its maker in its traits as
        # `attacker:<tag>` (`Engine` adds them on a weapon hit), and the clause is asked
        # through `_when_holds` like every other; a blow that names nobody — a fall, a
        # hazard — drops the conditional row, never applies it.
        blow = {"attacker_tags": frozenset(
            str(t)[len(ATTACKER_TRAIT):] for t in traits or ()
            if str(t).startswith(ATTACKER_TRAIT))}
        for s, worn_name, _ in self.worn_specs_of("damage_reduction", ask_when=False):
            if not _when_holds(s.get("when"), blow):
                continue
            if int(s.get("amount", 0) or 0) > 0 and wants(s):
                pool.append(Reduction(int(s["amount"]), str(s.get("bypass") or ""),
                                      worn_name))
        for e in self.effects:
            if e.kind == "damage_reduction":
                d = dict(e.payload or {})
                if int(d.get("amount", 0) or 0) > 0 and wants(d) and not off(e):
                    pool.append(Reduction(int(d["amount"]),
                                          str(d.get("bypass") or ""),
                                          e.source or e.name))
                continue
            d = e.payload.get("dr") if isinstance(e.payload, dict) else None
            if isinstance(d, dict) and int(d.get("amount", 0) or 0) > 0 and wants(d):
                pool.append(Reduction(int(d["amount"]), str(d.get("bypass") or ""),
                                      e.source or e.name))
        # Feat loop b4-other: a term's DR/— through the funnel (Body Mastery's 2/-), each
        # source its own Reduction so best-only still holds.
        for m in self._buff_mods("combat_mod", "dr"):
            pool.append(Reduction(int(m.value), "", m.source))
        # Feat loop b6-partials: the blow's own physical type passes a DR naming it (CRB,
        # Damage Reduction: a skeleton's DR 5/bludgeoning is "overcome by bludgeoning
        # weapons"). Measured before: only `strikes_as` traits were asked, so a mace met
        # the skeleton's full 5 and a slashing fist had nothing to change.
        own = tuple(w for w in ("bludgeoning", "piercing", "slashing")
                    if w in str(dtype or "").lower())
        usable = [r for r in pool if r.amount > 0 and not r.bypassed_by(tuple(traits) + own)]
        # A blow that passes DR by its own rule rather than by what it is made of: a
        # smite "bypasses any DR the creature might possess" (CRB p.61), Artificer's Touch
        # "bypasses an amount of damage reduction ... equal to your cleric level" (CRB
        # Artifice domain). Neither is a material, so neither can be a bypass word.
        cut = dr_ignored(traits)
        # Feat loop b4: `ignores_typed_dr:N` passes N of a DR with a bypass and none of
        # DR x/— (Greater Penetrating Strike's 10, Punch Through's 5).
        typed = typed_dr_ignored(traits)
        if cut or typed:
            usable = [Reduction(r.amount - c, r.bypass, r.source) for r in usable
                      for c in [max(cut, typed if _typed_dr(r) else 0)] if r.amount > c]
        return max(usable, key=lambda r: r.amount) if usable else None

    # --- non-lethal damage ---------------------------------------------------------------

    def class_reductions(self) -> list[Reduction]:
        """The class documents' damage reduction as it stands (armour mastery only while
        armour or a shield is on), for the damage path and the sheet alike."""
        if not self.char_class:
            return []
        from . import classfeatures

        return [Reduction(d["amount"], d["bypass"], d["source"])
                for d in classfeatures.standing_dr(self)]

    @property
    def nonlethal_threshold(self) -> int:
        """Where non-lethal damage stops being survivable.

        1e: at your current hit points you are staggered, past them you are unconscious.
        A class may be exempted through `nonlethal.counts_temp_hp`, and Blood Bending is —
        its abilities are bought with non-lethal damage, so where this line sits is where
        the class ends.
        """
        base = max(0, self.hp)
        if self.allows("nonlethal.counts_temp_hp"):
            return base + self.temp_hp
        return base

    def _percent_resist(self, amount: int, dtype: str) -> tuple[int, str]:
        """How much a standing percent-resistance shrugs off, and whose it is.

        Carried in an effect's payload as {"resist": {"against": "physical",
        "percent": 50}}; "physical" answers for the three weapon types, and a named
        energy answers for itself. The best single effect applies — percentages do
        not stack, for the same reason two resist-fire ratings do not.
        """
        if amount <= 0:
            return 0, ""
        best, why = 0, ""
        for e in self.effects:
            r = (e.payload or {}).get("resist")
            if not isinstance(r, dict):
                continue
            pct = int(r.get("percent", 0) or 0)
            against = str(r.get("against", "")).strip().lower()
            hits = (against == "physical" and is_physical(dtype)) or (
                against not in ("", "physical")
                and normalise_damage_type(against) == normalise_damage_type(dtype))
            if hits and pct > best:
                best, why = pct, e.source or e.name
        # Rounded in the defender's favour: 50% of 7 shrugs off 4, not 3 — half the
        # blow "resisted" should never leave the bigger half landing.
        return -(-amount * min(100, best) // 100) if best else 0, why

    def take_nonlethal(self, amount: int) -> dict:
        """Non-lethal damage accumulates on its own rather than coming off hit points.

        Which is the whole reason it is tracked apart: a Blood Bender paying 2d10 for an
        ability and a Blood Bender taking 2d10 from a sword are not in the same trouble,
        and subtracting both from `hp` made them identical.
        """
        amount = max(0, int(amount))
        self.nonlethal += amount
        return {"nonlethal": self.nonlethal, "taken": amount,
                "threshold": self.nonlethal_threshold}

    def heal_nonlethal(self, amount: int) -> int:
        """Take non-lethal damage off — all of it but what a need is holding.

        The one door non-lethal leaves by: the cure's rider in `heal`, the hour's natural
        healing, a liniment, Calming Touch. "Nonlethal damage from thirst or starvation
        cannot be recovered until the character gets food or water, as needed—not even
        magic that restores hit points heals this damage" (CRB p.444), so the withheld
        portion (`withheld_nonlethal`) is a floor this cannot go under, and every heal
        path inherits the rule by passing through here rather than each remembering it.
        What was refused is the caller's to say (`survival.unmended`); this returns only
        what came off, as it always has.
        """
        held = sum(self.withheld_nonlethal().values())
        back = min(max(0, self.nonlethal - held), max(0, int(amount)))
        self.nonlethal -= back
        if self.nonlethal <= 0:
            # CRB Forced March: "Eliminating the nonlethal damage also eliminates the
            # fatigue." shortcut: lifted when ALL non-lethal is gone, not the march's own
            # points; upgrade if a march's fatigue must outlast other bruises' healing.
            self.remove_effects(kind="condition", source="forced march")
        return back

    def withheld_nonlethal(self) -> dict[str, int]:
        """{need: points} of non-lethal that will not mend until the need is met.

        The one reader of the one store: `withheld` effects, one per need, landed by
        `survival` with the thirst or hunger damage and lifted by drinking or eating.
        Clamped to the non-lethal actually carried, so the floor in `heal_nonlethal` can
        never sit above the damage it is a floor for, whatever wrote `nonlethal` last.

        An effect rather than a counter on the actor, for law 2 and for the shape 1e gives
        the rule: the damage is ordinary non-lethal (it counts toward the knockout like any
        other), and what is special is a STATE of the body — "not until you drink" —
        that ends on an event. That is what an effect is here: remove it and its
        contribution evaporates, and the non-lethal under it heals by the ordinary clock.
        Nobody tracks this in a VTT we could find — Foundry's PF1 system keeps one
        `hp.nonlethal` number — so the prior art is the GAS idiom of a heal-blocking
        effect read by the heal itself, and Pathfinder 2e saying the same rule outright
        ("can't be healed until it quenches its thirst").
        """
        out: dict[str, int] = {}
        for e in self.effects:
            if e.kind == "withheld" and e.amount > 0 and e.key:
                out[e.key] = out.get(e.key, 0) + int(e.amount)
        carried = max(0, int(self.nonlethal))
        total = sum(out.values())
        if total > carried:
            # Trimmed largest-first, never below nothing: only reachable when something
            # wrote `nonlethal` directly (a sheet edited by hand), and the reading must
            # still be one the floor can stand on.
            over = total - carried
            for k in sorted(out, key=lambda k: -out[k]):
                cut = min(out[k], over)
                out[k] -= cut
                over -= cut
            out = {k: v for k, v in out.items() if v > 0}
        return out

    def withhold_nonlethal(self, need: str, amount: int) -> int:
        """Mark `amount` of the non-lethal just taken as `need`'s (thirst, hunger): it
        will not mend until the need is met. Through the one applicator — the existing
        record refreshed to the new total, never a second copy. Returns the total held."""
        from . import states as _states

        amount = max(0, int(amount))
        need = str(need or "").strip().lower()
        if not amount or not need:
            return sum(self.withheld_nonlethal().values())
        have = next((e for e in self.effects
                     if e.kind == "withheld" and e.key == need), None)
        total = (int(have.amount) if have is not None else 0) + amount
        self.apply_effect(ActiveEffect(
            name=f"{need} damage", kind="withheld", key=need, source=need,
            origin="rule:survival", amount=total,
            tags=(f"{_states.WITHHELD}.{need}",)))
        return total

    def release_nonlethal(self, need: str | None = None) -> int:
        """The need is met: what it held mends from now on like any non-lethal. Returns
        the points released (nothing heals here — eating is not medicine)."""
        held = self.withheld_nonlethal()
        gone = self.remove_effects(
            kind="withheld",
            match=lambda e: need is None or e.key == str(need).strip().lower())
        return sum(held.get(e.key, 0) for e in gone)

    def take_damage(self, amount: int, dtype: str = "untyped",
                    traits: tuple[str, ...] = (),
                    lethality: str = "lethal") -> dict:
        """Resolve one packet of damage, returning what happened to it at each stage.

        The order is 1e's and it matters: immunity, then vulnerability, then whichever of
        resistance or reduction applies, then temporary hit points, then real ones.

        Vulnerability comes before resistance because 1e multiplies the damage dealt and
        then subtracts — a fire giant with resist fire 10 hit for 20 takes 30 - 10 = 20,
        not (20 - 10) x 1.5 = 15. Doing it the other way round makes a resistance a better
        deal than not being vulnerable at all.

        Resistance and reduction never both apply — one is energy-only and the other
        physical-only — so their order between themselves does not matter, but both must
        come before temporary hit points. Applying them after would let a DR 5 creature
        lose 5 temp HP to an attack that never hurt it.

        Returns a breakdown rather than the remaining hit points because the whole
        proposition of the app is that the bookkeeping is visible — "12, less DR 5, 4 off
        temporary" is the sentence a player needs, and a bare total cannot produce it.
        """
        rolled = max(0, int(amount))
        # Immunity is the whole packet or none of it, and it is checked first so nothing
        # below has to consider a zero it cannot explain.
        immune = self.immune_to(dtype)
        # A ward that discharges — protection from energy's "temporary immunity" until it
        # "has absorbed 12 points of energy damage per caster level" (CRB) — takes what it
        # can before anything else, and what gets past an exhausted ward goes on through
        # the ordinary order: resist energy "takes over once the protection is exhausted".
        warded, warded_by = (0, "") if immune else self._spend_ward(dtype, rolled)
        rolled -= warded
        # Undead and constructs are "not subject to nonlethal damage" (Bestiary,
        # creature types) — a lethality, not a damage type, so it is its own question.
        immune_nonlethal = (lethality == "nonlethal" and not immune
                            and self.immune_to_nonlethal())
        immune = immune or immune_nonlethal
        # 1e: half again as much, rounded down.
        vulnerable = not immune and self.vulnerable_to(dtype)
        after_type = 0 if immune else (rolled * 3) // 2 if vulnerable else rolled

        resisted = min(after_type, self.resistance(dtype)) if not immune else 0
        after_type -= resisted

        dr = self.damage_reduction(dtype, traits, lethality)
        # DR reduces to zero, never below: it cannot heal you.
        reduced = min(after_type, dr.amount) if dr else 0
        after_dr = after_type - reduced

        # Percent resistance from a standing effect — Blood Bending's "50% resistance
        # to physical damage while in Blood Rage", promised by the class text and
        # undeliverable until effects could carry it. The best one applies, same as
        # every resistance in 1e; it sits after DR because it is a property of the
        # raging body, not of the armour, and rounds in the defender's favour.
        factored, factored_by = self._percent_resist(after_dr, dtype)
        after_dr -= factored

        absorbed = self._spend_temp_hp(min(self.temp_hp, after_dr))
        taken = after_dr - absorbed
        # Non-lethal still spends temporary hit points first — they are hit points — but
        # what gets through goes to its own pool rather than off the character's total.
        # Up to a ceiling: "If a creature's nonlethal damage is equal to his total
        # maximum hit points, all further nonlethal damage is treated as lethal damage"
        # (Core Rulebook p.191). Without it a fist is a pool with no bottom — a blow of
        # 30 on a 13-hp thug would leave him at 13 hit points forever.
        overflow = 0
        if lethality == "nonlethal":
            room = max(0, int(self.hp_max or 0) - self.nonlethal)
            overflow = max(0, taken - room)
            self.nonlethal += taken - overflow
            self.hp -= overflow
        else:
            self.hp -= taken
        # Fresh damage below 0 reopens the wound: stable is "stopped losing hit points"
        # (CRB Appendix 2), and a body that has just lost more has not. The Disabled
        # rule is the book's own model of it — a fragile body that takes one point "is
        # now at -1 hit points and dying". Nothing removed `stable` until 2026-11-08
        # (ponytail audit #15): stable at -3, hit for 2, was still stable at -5, and the
        # test that pinned the dying starting again took it off by hand. Here, in the one
        # place hit points leave an actor, and asked of the vocabulary so the ratchet on
        # literal condition keys holds; `apply_hp_state` writes the dying back.
        if (overflow if lethality == "nonlethal" else taken) > 0 and self.hp < 0:
            self.clear_states("state.down.stable")
        # A unit's pool is its members: every member's worth of damage takes one of them
        # off their feet, with the excess cascading (13th Age's mob). One writer, here,
        # because this is the one place hit points leave an actor — attrition applied
        # anywhere else could double-count or miss a blow (`rules/troops.settle`).
        fell = _troops.settle(self.troop, self.hp) if self.troop is not None else 0
        if self.troop is not None:
            self.size = _troops.size_for(self.troop.members or 1)
        # Cold Celerity (People of the North, feat loop b5-spells): "you gain the same
        # bonuses for 1 round after any round in which you take cold damage" — the rest of
        # this round and the next, a tagged effect its document's terms ask for.
        if taken + absorbed > 0 and normalise_damage_type(dtype) == "cold" \
                and self.has_state(COLD_QUICKENS):
            self.apply_effect(ActiveEffect(
                name="quickened by the cold", kind="buff", key="cold-quickened",
                source="cold damage", origin="rule:cold-celerity", duration="rounds",
                rounds_left=2, tags=(COLD_QUICKENED,)))
        return {
            "rolled": rolled + warded, "type": normalise_damage_type(dtype),
            # Reported even when they did nothing, because the visible bookkeeping is the
            # point: "20 fire, half again for vulnerability, 30" has to be readable back.
            "immune": immune, "vulnerable": vulnerable, "resisted": resisted,
            "reduced": reduced, "reduced_by": dr.label if dr and reduced else "",
            "factored": factored, "factored_by": factored_by if factored else "",
            "warded": warded, "warded_by": warded_by,
            "absorbed": absorbed, "taken": taken, "lethality": lethality,
            "immune_nonlethal": immune_nonlethal, "overflow": overflow,
            "hp": self.hp, "hp_max": self.hp_max, "temp_hp": self.temp_hp,
            "nonlethal": self.nonlethal,
            "nonlethal_threshold": self.nonlethal_threshold,
            # How many of a unit that blow took off their feet, and how many are left.
            "fell": fell,
            "members": int(self.troop.members) if self.troop is not None else 0,
        }

    # --- gear -------------------------------------------------------------------------

    def carried(self) -> list[str]:
        """Everything on this character that could plausibly be damaged."""
        out = list(self.weapons)
        if self.equipped and self.equipped not in out:
            out.append(self.equipped)
        if self.armour and self.armour != "none":
            out.append(self.armour)
        if self.shield and self.shield != "none":
            out.append(self.shield)
        for worn in self.slots.values():
            out.extend(w for w in worn if w)
        return list(dict.fromkeys(out))

    def item(self, name: str) -> Item:
        """The record for one item, created the first time anything happens to it, its
        hardness and hit points read through `object_numbers` (the book's Table 7-12 row,
        then its materials, then its enhancement) every time it is asked for.

        Re-read rather than trusted, with what it has suffered carried over by proportion
        (`object_numbers.carry_damage`): a sword enchanted after a sunder notched it gains
        its +10, and a save written under the old inch-of-steel rule (30 hit points for
        any blade) comes back on the book's numbers. Until 2026-10-07 the forged branch
        here took Table 7-13's own adamantine (hardness 20) and then added the material
        document's +10, which is already the step from steel: 29 hardness and 51 hit
        points on an adamantine longsword the book gives 20 and 6."""
        from . import object_numbers

        key = (name or "").strip().lower()
        got = object_numbers.for_actor(self, name)
        if key not in self.gear:
            self.gear[key] = Item(name=name.strip(), material=got.material,
                                  hardness=got.hardness, hp_max=got.hp_max)
        else:
            object_numbers.carry_damage(self.gear[key], got)
        return self.gear[key]

    def refresh_gear(self) -> None:
        """Every stored object record moved onto today's numbers (on load), keeping
        whole, broken and ruined as they were. See `item`."""
        from . import object_numbers

        for item in self.gear.values():
            object_numbers.carry_damage(item, object_numbers.for_actor(self, item.name))

    def damage_item(self, name: str, amount: int, dtype: str = "untyped",
                    traits: tuple[str, ...] = ()) -> dict:
        return self.item(name).take_damage(amount, dtype, traits,
                                           immune=self.item_immunities(name))

    def worn_reductions(self) -> list[Reduction]:
        """The DR what is worn gives (`worn_specs_of`), for the sheet's lists: the damage
        path reads the same documents (`damage_reduction`), and before 2026-10-08 the
        sheet listed only the innate and the class's, so a suit's DR was real in a fight
        and absent from the page. A conditional one (celestial bronze's "against magical
        beasts") says so in its source."""
        out = []
        for s, name, _ in self.worn_specs_of("damage_reduction", ask_when=False):
            try:
                n = int(s.get("amount", 0) or 0)
            except (TypeError, ValueError):
                continue
            if n > 0:
                out.append(Reduction(n, str(s.get("bypass") or ""),
                                     name + (" (only against some foes)" if s.get("when")
                                             else "")))
        return out

    def item_immunities(self, name: str) -> tuple[str, ...]:
        """The energies the thing called `name` takes no damage from as an object
        (`forge_items.object_immunities`): its crafted record's build, read live. () for a
        thing with no record — a bought rope is immune to nothing."""
        from . import forge_items

        rec = self.crafted_record(name)
        if not forge_items.is_forged(rec):
            return ()
        return tuple(self._live_build(rec).get("object_immunity") or ())

    def damage_all_gear(self, amount: int, dtype: str = "untyped") -> list[dict]:
        """Acid in a blood pool does not pick a target. Everything carried takes it."""
        return [self.damage_item(n, amount, dtype) for n in self.carried()]

    # --- world classes ------------------------------------------------------------------

    def track(self, track_id: str) -> "Progress":
        """This character's standing in one world class, begun on first use.

        Begun rather than chosen: the class levels by doing, so anyone who forages is an
        Herbalist. Choosing it at character creation is a head start with the tools in
        hand, not permission — which is why nothing here requires it.
        """
        from .worldclass import Progress

        track_id = (track_id or "").strip().lower()
        if track_id not in self.world_classes:
            self.world_classes[track_id] = Progress(track=track_id)
        return self.world_classes[track_id]

    # --- what they have made ------------------------------------------------------------

    # --- spendable pools ----------------------------------------------------------------

    def pool(self, pool_id: str):
        return self.pools.get((pool_id or "").strip().lower())

    def spend_pool(self, pool_id: str, count: int = 1) -> dict:
        """Take from a pool. Returns what happened rather than a bare success flag.

        A pool that is merely on cooldown is a different refusal from one that is empty,
        and the player is owed the difference: "not yet" and "not any more" lead to
        different next moves.
        """
        pool = self.pool(pool_id)
        if pool is None:
            return {"ok": False, "why": f"no {pool_id} to spend"}
        if not pool.ready:
            return {"ok": False, "why": f"{pool_id} recharges in {pool.cooldown_left} "
                                        f"round{'' if pool.cooldown_left == 1 else 's'}",
                    "cooldown_left": pool.cooldown_left}
        count = max(0, int(count))
        if pool.current < count:
            return {"ok": False, "why": f"{pool_id}: {pool.current} left, {count} needed",
                    "current": pool.current}
        pool.current -= count
        return {"ok": True, "spent": count, "current": pool.current, "id": pool.id}

    def gain_pool(self, pool_id: str, count: int = 1, source: str = "") -> int:
        """Add to a pool, creating it if the character has never had one.

        Created on demand because a blood stack arrives on an enemy who has no notion of
        blood stacks until somebody puts one there.
        """
        from .resources import Pool

        pid = (pool_id or "").strip().lower()
        pool = self.pools.get(pid)
        if pool is None:
            pool = Pool(id=pid, capped=False, source=source, refresh="never")
            self.pools[pid] = pool
        pool.current += max(0, int(count))
        if pool.capped:
            pool.current = min(pool.current, pool.maximum)
        return pool.current

    def start_cooldown(self, pool_id: str, rounds: int) -> None:
        pool = self.pool(pool_id)
        if pool is not None:
            pool.cooldown_left = max(pool.cooldown_left, int(rounds))

    def refresh_pools(self, event: str, dice=None) -> list[str]:
        """Refill whatever this event refills. Returns what came back, to be narrated.

        `rest.night` also satisfies `rest.any`, because a night's sleep is a rest and a
        pool that only refilled on the exact word would quietly never come back.
        """
        satisfied = {event}
        if event == "rest.night":
            satisfied.add("rest.any")
        back = []
        for pool in self.pools.values():
            if pool.refresh in satisfied and pool.current < pool.maximum:
                pool.current = pool.maximum
                back.append(pool.id)
        return back

    def tick_pools(self, rounds: int = 1) -> list[str]:
        """Count cooldowns down. Returns what became available again."""
        ready = []
        for pool in self.pools.values():
            if pool.cooldown_left > 0:
                pool.cooldown_left = max(0, pool.cooldown_left - rounds)
                if pool.cooldown_left == 0:
                    ready.append(pool.id)
        return ready

    def carry(self, ingredient_id: str, count: int = 1, pristine: int = 0,
               at_minute: int | None = None) -> int:
        """Put raw material in the satchel. Returns the new count.

        `pristine` is how many of them came back perfect — a very good hour on the ground
        yields specimens worth more in the pot than the same herb grabbed in a hurry.
        Counted alongside rather than as a separate item, because it is the same herb.
        """
        key = (ingredient_id or "").strip().lower()
        self.inventory[key] = self.inventory.get(key, 0) + max(0, int(count))
        if pristine:
            self.pristine[key] = self.pristine.get(key, 0) + max(0, int(pristine))
        if at_minute is not None:
            # The newest handful sets the clock for the pile. Tracking each one
            # separately would mean a satchel of dated batches and a UI to explain
            # them, for a rule whose whole content is "use it or lose it".
            self.picked_at[key] = int(at_minute)
            from . import herbprep

            # Salt costs salt (owner, 2026-10-08, leatherworking answer 8): an animal part
            # or a hide is salted only by spending what it takes, through the one salt
            # reader. It was `has_salt` — any salt in the pack, nothing spent — which marked
            # a hide salted for free (found by leather lanes U5-U7).
            if herbprep.preserve_on_pick(self, key, count):
                self.preserved[key] = True
        return self.inventory[key]

    def carry_from(self, giver, ingredient_id: str, count: int, now: int) -> int:
        """Raw material out of somebody else's satchel into this one, keeping its age.

        Measured 2026-11-07 (ponytail audit, smaller findings): a herb handed over was
        carried with the clock reset to the minute of the handover, so a gland two days
        from rotting came back fresh; and a looted body's satchel went in with no clock at
        all, which `freshness` reads as never spoiling. The giver's own pick-time travels
        with it; a giver with none (a kit rolled at the loot, a stranger's pockets) starts
        the clock now. The newest handful still sets the pile's clock (`carry`), and salt
        on the giver's side stays salt."""
        key = (ingredient_id or "").strip().lower()
        picked = (getattr(giver, "picked_at", None) or {}).get(key) if giver else None
        when = int(picked) if picked is not None else int(now)
        mine = self.picked_at.get(key)
        n = self.carry(key, count, at_minute=when)
        if mine is not None and int(mine) > when:
            self.picked_at[key] = int(mine)
        if giver is not None and (getattr(giver, "preserved", None) or {}).get(key):
            self.preserved[key] = True
        return n

    def freshness(self, ingredient_id: str, now_minute: int, prep) -> tuple[bool, int]:
        """Whether this has spoiled, and how many hours are left if it has not.

        Material carried before the clock existed has no timestamp and is treated as
        fresh: a save that retroactively spoiled somebody's satchel would be a worse
        answer than a lenient one.
        """
        from . import herbprep

        key = (ingredient_id or "").strip().lower()
        if self.preserved.get(key):
            return False, -1                       # salted; no clock runs
        picked = self.picked_at.get(key)
        if picked is None:
            return False, -1
        hours = max(0, (int(now_minute) - int(picked)) // 60)
        limit = herbprep.spoils_after(prep)
        return hours >= limit, max(0, limit - hours)

    def spend(self, ingredient_id: str, count: int = 1) -> int:
        """Take raw material out. Returns how many were actually taken.

        An entry that reaches zero is removed rather than left at 0, for the same reason
        an emptied jar leaves the shelf: a count of nothing is something the page offers
        and the next preview refuses.
        """
        key = (ingredient_id or "").strip().lower()
        have = self.inventory.get(key, 0)
        took = min(have, max(0, int(count)))
        if not took:
            return 0
        self.inventory[key] = have - took
        if self.inventory[key] <= 0:
            del self.inventory[key]
        return took

    def add_stock(self, item, count: int = 1) -> None:
        """Put a crafted thing on the shelf, stacking with its own kind."""
        have = self.stock.get(item.id)
        if have is None:
            item.count = count
            self.stock[item.id] = item
        else:
            have.count += count

    def take_stock(self, stock_id: str, count: int = 1) -> int:
        """Spend some. Returns how many were actually taken.

        An entry that reaches zero is removed rather than left at 0 — an empty jar on the
        shelf is a jar the crafting page offers you and then refuses.
        """
        have = self.stock.get(stock_id)
        if have is None:
            return 0
        took = min(have.count, max(0, int(count)))
        have.count -= took
        if have.count <= 0:
            del self.stock[stock_id]
        return took

    def add_condition(self, key: str, rounds: int | None = None, source: str = "",
                      origin: str = "", payload: dict | None = None) -> Condition:
        """A condition is an effect whose granted tags are its `rules/states.py` entry.

        `origin` is the document that put it here (`item:<id>`, `spell:<id>`), stamped
        by the `condition` op from its intent. The op dropped it until 2026-10-03, so a
        wyvern-blood quench's sickness landed with no record of the blade behind it.

        `payload` rides on the effect: an `ends_when` ("acts": what ending deeds) is the
        one writer today (`Engine._ends_on_act` reads it)."""
        from . import states

        key = key.strip().lower()
        existing = next((e for e in self.effects
                         if e.kind == "condition" and e.key == key), None)
        if existing:
            # Same condition twice does not stack in 1e; the longer duration wins.
            if rounds is not None and (existing.rounds_left is None or rounds > existing.rounds_left):
                existing.rounds_left = rounds
            elif rounds is None and existing.rounds_left is not None:
                # A copy with no end is the longer one. It lost to any timer until
                # 2026-11-08 (ponytail audit #16): a 2-round sickened met a disease's
                # open-ended sickened, kept its 2 rounds and dropped the payload, so the
                # sickness wore off while the disease still held. What holds it open now
                # is the new copy's — its `with` (the affliction it goes with,
                # `end_affliction`) comes across with it. A copy that was ALREADY open
                # keeps its own terms: handing a curse's sickness to a fever would let
                # curing the fever lift the curse's.
                existing.rounds_left = None
                existing.duration = "until-dismissed"
                if payload and payload.get("with"):
                    existing.payload = {**(existing.payload or {}),
                                        "with": payload["with"]}
            # An end the old copy did not have is not taken on by the new one: a greater
            # invisibility (no end on attack) under a drunk invisibility keeps the
            # greater's terms. A copy that had an end and meets one without keeps none.
            if payload is not None and (existing.payload or {}).get("ends_when") \
                    and not payload.get("ends_when"):
                existing.payload = {k: v for k, v in (existing.payload or {}).items()
                                    if k != "ends_when"}
            return Condition(key=key, rounds_left=existing.rounds_left,
                             source=existing.source)
        self.apply_effect(ActiveEffect(
            name=CONDITIONS.get(key, {}).get("name", key.title()), kind="condition",
            key=key, source=source, origin=origin,
            duration="until-dismissed" if rounds is None else "rounds",
            rounds_left=rounds, tags=states.tags_for(key), payload=dict(payload or {})))
        return Condition(key=key, rounds_left=rounds, source=source)

    def add_buff(self, kind: str, target: str, amount: int, source: str = "",
                 rounds: int | None = None, note: str = "",
                 bonus_type: str = "", origin: str = "",
                 when: dict | None = None) -> "Buff":
        """Grant a timed bonus. Same source on the same roll reapplies, not stacks.

        `when` is the bonus's "against X only" clause (alchemy plan §16.7: antitoxin's
        +5 is against poison; a "+2 against undead" draught is against undead), kept on
        the modifier, where `_effect_scope_holds` asks it of every roll's context. Timed
        buffs ignored it until alchemy lane C, so a +2 against undead applied against
        everything.

        `bonus_type` is 1e's channel — alchemical, morale, enhancement — and it used to
        be dropped on the floor between the author and the roll. `effectspec` has
        offered the field since it was written and every shipped consumable spec fills
        it in; `consumables` did not pass it to the op, the op had no param for it, and
        this method had no argument to receive it. So every timed bonus in the game
        entered the funnel untyped, untyped stacks with everything, and two alchemical
        +2s from two different teas were +4 where 1e gives +2 — with nothing on the
        sheet to show why.
        """
        kind, target = str(kind).strip(), str(target).strip().lower()
        typed = _bonus_type(bonus_type)
        for e in self.effects:
            if e.kind != "buff" or e.source != source or not e.modifiers:
                continue
            m = e.modifiers[0]
            if (m.get("kind"), m.get("target")) == (kind, target):
                m["amount"], m["note"] = int(amount), note
                m["bonus_type"] = typed
                if when:
                    m["when"] = dict(when)
                else:
                    m.pop("when", None)
                e.rounds_left = rounds
                e.duration = "until-dismissed" if rounds is None else "rounds"
                e.origin = origin or e.origin
                return Buff(kind=kind, target=target, amount=int(amount),
                            source=source, rounds_left=rounds, note=note)
        self.effects.append(ActiveEffect(
            name=source or f"{int(amount):+d} {target}", kind="buff", source=source,
            origin=origin,
            duration="until-dismissed" if rounds is None else "rounds",
            rounds_left=rounds,
            modifiers=[{"kind": kind, "target": target, "amount": int(amount),
                        "bonus_type": typed, "note": note,
                        **({"when": dict(when)} if when else {})}]))
        return Buff(kind=kind, target=target, amount=int(amount), source=source,
                    rounds_left=rounds, note=note)

    def _flat_for(self, kind: str, target: str) -> bool:
        """Whether a printed stat-block number already stands in for this channel.

        A feat's term is inside the printed total, so the live read contributes nothing
        on top — every feat loop this replaced sat under the `else` of the flat branch,
        and a monster with Will +0 printed and Iron Will listed is Will +0.
        """
        t = str(target).lower()
        if kind == "skill_mod":
            return self.printed_skill(t) is not None
        if kind == "save_mod":
            return t in self.flat_saves
        if kind == "combat_mod":
            return {"initiative": self.flat_initiative is not None,
                    "ac": self.flat_ac is not None,
                    "touch_ac": self.flat_ac is not None,
                    "attack": self.flat_attack is not None,
                    "cmb": self.flat_cmb is not None or self.flat_attack is not None,
                    "damage": bool(self.flat_damage),
                    "cmd": self.flat_cmd is not None}.get(t, False)
        return False

    def standing_tags(self, bearer: bool = False) -> tuple[str, ...]:
        """Tags held without an effect: a feat document's `tags`, and the class's
        proficiencies as `proficient.<category>` / `proficient.weapon.<key>`. With
        `bearer`, the metal on them too (`bearer_tags`, which `has_state` asks only for a
        query that could match one).

        `has_state` reads stored effects' tags; feats are live-read, not stored, so
        their tags need a second source or a Martial Weapon Proficiency feat is
        invisible to the one question that should see it — and the class lists were
        plain strings in `tables.CLASSES`, never tags at all. `$target` is the
        parenthetical: the feat is one weapon per taking; the whole-category grant
        the old suffix match gave (`split()[0]`) was a bug, not a rule.
        """
        from . import armour as armour_mod
        from . import feats as feats_mod
        from . import weapons as weapons_mod

        out: list[str] = []
        for p in self.class_data.get("proficiencies", ()):
            p = str(p).strip().lower()
            if not p:
                continue
            if p in ("simple", "martial", "exotic"):
                out.append(f"proficient.{p}")
            elif armour_mod.is_armour_token(p):
                # "light armour", "shields", "tower shields": the armour half of the
                # list, read since 2026-09-30 (E3). Before, these became
                # `proficient.weapon.light armour` — a weapon nobody can hold — and
                # nothing asked whether a wizard could wear a breastplate.
                out.extend(armour_mod.proficiency_tags(p))
            else:
                # Written in the weapon table's own key, so "heavy crossbow" and the
                # row "heavy-crossbow" are one permission (E1).
                out.append(f"proficient.weapon.{weapons_mod.key_for(p) or p}")
        # A class-option pick's own `tags`, held like a feat's: the commoner "is proficient
        # with one simple weapon" (CRB p. 449) — a choice, not a list, so the pick carries
        # its `proficient.weapon.<key>`. Generic: any catalogue entry may grant a tag.
        if self.class_choices:
            from . import classes as classes_mod

            for ch in classes_mod.choices_for(self.char_class or "", self.level):
                for pick in classes_mod.chosen(self, str(ch.get("id") or "")):
                    for tag in (pick.get("entry") or {}).get("tags") or ():
                        out.append(str(tag))
        for raw in self.feats:
            doc = feats_mod.document(raw)
            for tag in (doc or {}).get("tags") or ():
                tag = str(tag)
                if "$target" in tag:
                    if not doc.get("target"):
                        continue                   # bound to nothing yet
                    # One tag per pick: Cosmopolitan's two class skills, comma-separated
                    # as Scholar's two Knowledges are (`_feat_mods`).
                    for target in str(doc["target"]).strip().lower().split(","):
                        target = target.strip()
                        if tag.startswith("proficient.weapon."):
                            target = weapons_mod.key_for(target) or target
                        elif tag.startswith(FEAT_CLASS_SKILL):
                            target = base_skill(target)
                        if target:
                            out.append(tag.replace("$target", target))
                    continue
                out.append(tag)
        # The race's own tags — `race.<id>`, its senses, its immunities — from its
        # document (rules/races.py), so "is this an elf" and "can they see in the dark"
        # are both `has_state` questions. `race == "human"` was the sheet's question
        # before this, in two places, and a world's own people could answer neither.
        race_doc = self._race_doc()
        if race_doc:
            out.extend(str(t) for t in race_doc.get("tags") or ())
        # What the class table grants, by level, as tags (`rules/classfeatures.py`).
        # Item 39: `precision.dice_for` was the ONLY thing in the app that read a class
        # table's `grants`, so uncanny dodge, evasion, bravery and the rest were printed
        # on the Class tab and read by nothing. Live-read like the feats above, so a
        # corrected class table corrects every character of it.
        from . import classfeatures as _classfeatures

        out.extend(_classfeatures.tags_for(str(self.char_class or ""),
                                           int(getattr(self, "level", 1) or 1)))
        # And the class documents' own: `immune.disease` for divine health, the
        # has_state half of what `immunities` lists (`immune_to` asks the tag).
        if self.char_class:
            out.extend(_classfeatures.tags(self))
        # A path's `core` features, at the tier reached, are the same class features
        # by the same tag: Battle Blood's Uncanny Dodge was answered "always active" and
        # read by nothing, because only the level table's grants were tagged.
        if getattr(self, "paths", None):
            from . import leveling as _leveling

            out.extend(_leveling.core_tags(self))
        # What this character's granted powers hold — a domain's Fire Resistance
        # (`resist.fire.10` from 6th), a bloodline's Dragon Resistances, a school's
        # Resistance — read off the choices live (`rules/grantedpowers.py`), like the
        # feats above, so `resistance()` and `immune_to()` answer from them.
        if self.domains or self.class_choices:
            from . import grantedpowers as _grantedpowers

            out.extend(_grantedpowers.standing_tags(self))
        # A stat block's own tags — the watchman's `role.guard` — read live off the
        # template the creature came from, the way a feat's are read off its document.
        if self.from_template:
            from . import bestiary as bestiary_mod

            block = bestiary_mod.lookup(str(self.from_template)) or {}
            out.extend(str(t) for t in (block.get("tags") or ()) if str(t).strip())
        # What the body IS — `type.construct`, `subtype.clockwork` — off the stat block's
        # own words and its printed trait bundle (`states.type_tags`). The trimmed
        # `lookup` above drops `creature_type`, so the raw document is asked.
        from . import states as _states

        doc = self._creature_doc() or {}
        walk = self._worn_walk()                 # one walk for both readers below
        typed = _states.type_tags(doc.get("creature_type"), doc.get("subtype"),
                                  self._immunities(walk))
        out.extend(typed)
        # Feat loop b7-fixes: "since undead are powered by negative energy" (CRB, Cure
        # Light Wounds), every undead body holds the family inflict and cure ask.
        if _states.UNDEAD in typed:
            out.append(_states.NEGATIVE_HEALS_SPELLS)
        # What carried gear grants (content/rules/gear.json, 2026-10-01): a bedroll is
        # `gear.bedding`, a tent `gear.shelter`. Live-read from the pack like a feat
        # from the feat list, so the bedroll sold is the bedding gone.
        from . import gear as _gear

        out.extend(_gear.tags(self))
        # Feat loop b6-rules: a helmet worn, `gear.helmet` (rules/helmet.py).
        from . import helmet as _helmet

        out.extend(_helmet.tags(self))
        # What is worn and wielded gives (enchanting contracts §4): a sense while worn —
        # goggles of night's `sense.darkvision` — and every bound property's
        # `property.<id>` tag on the suit, the shield and the weapon in hand, which a
        # `reads_tag` reader asks (ghost touch armour, seeking, wild) by prefix (law 1),
        # never by a name. Live-read: off comes the cloak, gone is the sight.
        out.extend(self._worn_tags(walk))
        if bearer:
            out.extend(self.bearer_tags())
        return tuple(out)

    def bearer_tags(self) -> tuple[str, ...]:
        """What is metal on them — `wears.armour.metal`, `wields.metal`, `carries.metal`
        (leatherworking plan §18.5, `item_tags.bearer_tags`): the druid's prohibition,
        heat and chill metal and shocking grasp ask these by prefix (law 1). Live-read:
        off comes the suit, gone is the tag.

        Asked by `has_state` only for a query under one of their roots
        (`states.BEARER_ROOTS`): measured 2026-10-08, joining them to every
        `standing_tags` read took `has_state("state.down")` on the Kesst fixture in
        studded leather from 0.32 ms to 7.4 ms a call (the pack walked for every
        question), and `has_state` is the hottest question the sheet answers."""
        from . import item_tags as _item_tags

        return _item_tags.bearer_tags(self)

    def _worn_tags(self, walk: list | None = None) -> list[str]:
        out: list[str] = []
        for spec, _, _ in self.worn_specs_of("sense", walk=walk):
            # Spelled by the vocabulary's one writer (`effectspec.sense_tag`), as a race
            # document spells it. This wrote `sense.<target>` with only spaces hyphenated
            # until alchemy lane C: goggles of `low_light` granted `sense.low_light`, and
            # `has_state("sense.low-light")` — the race's spelling — missed them.
            if str(spec.get("target") or "").strip():
                from .effectspec import sense_tag

                out.append(sense_tag(spec.get("target"), spec.get("range")))
        # A worn permission (`effectspec.PERMISSIONS`), and a worn constant spell whose
        # whole effect IS one — the Wardstar Ring's and the boots of the winterlands'
        # "endure elements" (`spell_effect`, trigger worn). Read by nobody until
        # 2026-10-30: the ring was listed with an empty `not_yet` and its wearer still
        # rolled the cold's hourly Fortitude saves (`Engine._exposure`).
        from .effectspec import permission_tag

        for kind in ("permission", "spell_effect"):
            for spec, _, _ in self.worn_specs_of(kind, walk=walk):
                said = spec.get("tag") if kind == "permission" else spec.get("target")
                tag = permission_tag(str(said or "").replace("-", "_"))
                if tag:
                    out.append(tag)
        on = [self.armour_record(), self.shield_record(), self.wielded_record()]
        seen = {id(r) for r in on if r is not None}
        # A cursed ring or cloak lays its drawback's `curse.*` tag on its wearer too
        # (lane F: "cannot cast arcane spells while it is held or worn").
        on += [r for r in self.worn_items() if id(r) not in seen
               and isinstance((r.get("magic") or {}).get("curse"), dict)]
        for rec in on:
            m = (rec or {}).get("magic")
            if not isinstance(m, dict):
                continue
            if not isinstance(m.get("curse"), dict):
                # The record's own ids, read without `magic_layer.magic_of` (which deep-
                # copies the layer, and this runs inside every `has_state`).
                out.extend(effectspec_property_tag(e.get("id"))
                           for e in (m.get("properties") or []) + (m.get("flat") or [])
                           if isinstance(e, dict) and e.get("id"))
                continue
            # A cursed item's tags are its layer's AS THE CURSE LEAVES IT: a delusion
            # carries none, an opposite curse none, a drawback adds its `curse.bars-*`
            # tag (`curses.documents`). Read off the record's ids, an opposite-cursed
            # ghost touch suit still answered `property.ghost-touch-armour`.
            if self.layer_awake(rec):
                out.extend(str(t) for t in (layer_of(rec) or {}).get("tags") or ())
        return out

    def death_floor(self) -> int:
        """The hit point total at which this body is dead (or destroyed).

        -Con for a living body. Zero for a troop (it breaks up) and for an undead
        creature, which the Bestiary destroys at 0 with no dying rung between. A
        construct's floor is the owner's HOUSE rule (2026-10-01): "a construct at 0 to -10
        is broken, not destroyed (destroyed only past that)" — the row's `broken_floor`,
        and between it and 0 the construct is `broken`, never dying. The one reader of the
        threshold, so `apply_hp_state`, `bleed_out` and the off-screen
        `Engine._resolve_dying` cannot disagree. Measured 2026-10-01: a Clockwork Spy at
        -1 was "unconscious and dying", then "bled out where they fell", because a missing
        Constitution reads as 10.
        """
        from . import states as _states

        if self.troop is not None or _states.destroyed_at_zero(self):
            return 0
        if _states.breaks_below_zero(self):
            from . import repair as _repair

            return _repair.broken_floor()
        return -self.ability_score("con")

    def settle_broken(self) -> list[str]:
        """A construct between 0 and its floor is `broken`: down, inert, not dying.

        The house rule's rung, written here beside the ladder it sits on. It also mends a
        save written before the rule — the owner's own spy is on disk at -1 carrying
        `unconscious` and `dying` from the book's ladder — by lifting the hit-point rungs
        through the `recovery.hit-points` sweep and writing `broken` in their place.
        Returns what it wrote, as `apply_hp_state` does."""
        from . import states as _states

        if not _states.breaks_below_zero(self) or self.is_dead \
                or not (self.death_floor() < self.hp <= 0):
            return []
        if self.has_state("state.down.broken"):
            return []
        self.clear_states("recovery.hit-points")
        self.add_condition(_states.BROKEN_KEY, source="hit points")
        return [_states.BROKEN_KEY]

    def noticed(self) -> list[str]:
        """What this character has noticed and still holds: the names of the `knows.*`
        situation effects a scheme or a card granted, each carrying the sentence its
        grant said. A view like `conditions`, so the brief asks the sheet rather
        than reaching into the effect store — the severing the three-laws ratchet
        pins. Measured missing by the fairness critic (2026-09-08): a `knows.*` tag
        alone put nothing in front of the player."""
        out: list[str] = []
        for e in self.effects:
            if e.kind != "situation" or not any(str(t).startswith("knows.") for t in e.tags):
                continue
            name = str(e.name or "").strip()
            if name and " " in name and name not in out:
                out.append(name)
        return out

    def _race_doc(self) -> dict | None:
        """The race as a document, read live — the race id on the sheet is the store,
        the way the feat list is; nothing of the document is ever saved onto the
        character, so correcting a race on the bench corrects every character of it.

        The registry's own dict, not a copy (`races.shared`): read it, never write to
        it — every character of the race is holding the same one."""
        from . import races as races_mod

        if not str(self.race or "").strip():
            return None
        # The world's draft first: that is the document the forge built this character
        # from, and the registry's entry of the same id may be another people entirely.
        if self.race_world:
            drafted = races_mod.world_shared(self.race_world, self.race)
            if drafted:
                return drafted
        return races_mod.shared(self.race)

    def _creature_doc(self) -> dict | None:
        """The stat block this creature was instantiated from, read live.

        The same arrangement `_race_doc` uses, and for the same reason: `from_template`
        is the store, the document is the truth, and correcting a creature on the bench
        corrects every one already standing in a scene. Nothing of the stat block is
        copied onto the actor, so there is no saved field to migrate.
        """
        key = str(getattr(self, "from_template", "") or "").strip()
        if not key:
            return None
        from . import bestiary as bestiary_mod

        # `raw`, not `lookup`: the creature's own words, before the sheet-shaped trim
        # that drops `speed_note` — which is the only place a climb speed is written.
        return bestiary_mod.raw(key)

    def movement_modes(self) -> dict[str, int]:
        """Every way this body can move, in feet, keyed by mode.

        `land` is always present and is `speed_feet` — armour and conditions already
        applied. The rest are the ways this creature is not walking, and they come from
        whichever document describes it:

          a race    `move.fly.30` tags, through `races.speeds`
          a monster "40 ft., climb 20 ft." prose, through `bestiary.speeds`

        Both doors, because the same fact is written two ways and reading only one is how
        the movement evolutions came to promise a fly speed the engine never asked about.
        A character who is both — a PC built from a race — gets the better of the two for
        any mode they disagree on, which is the same rule `races.speeds` uses within tags.

        Read live on every call rather than cached onto the sheet: a fly speed written
        into a save could not be taken away by an effect, and this is the modifier
        funnel's own argument applied to movement.
        """
        out = {"land": self.speed_feet}
        out.update(self._movement_modes_read())
        # Grounded (Wingclipper's clipped wing, feat loop b3): no flight while it holds.
        if self.has_state("state.grounded"):
            out.pop("fly", None)
        return out

    def _movement_modes_read(self) -> dict[str, int]:
        out = {"land": self.speed_feet}
        doc = self._creature_doc()
        if doc:
            from . import bestiary as bestiary_mod

            for mode, feet in bestiary_mod.speeds(doc).items():
                out[mode] = max(out.get(mode, 0), int(feet))
        race = self._race_doc()
        if race:
            from . import races as races_mod

            for mode, feet in races_mod.speeds(race).items():
                if mode == "land":
                    continue
                out[mode] = max(out.get(mode, 0), int(feet))
        # What a potion or a spell grants for its duration (alchemy lane C): fly, climb,
        # swim and burrow `speed` modifiers through the one funnel, read here so the move
        # op's permission (`can_move_vertically`) and the water rules (`speeds`) see a
        # potion of fly or spider climb. Through `_buff_mods` and `stack`, untyped read as
        # enhancement as land speed is (two flying potions are not 120 ft). A granted
        # speed is a speed the creature now HAS ("you can fly at a speed of 60 feet",
        # CRB, fly), so it stands beside a body's own and the better one is used — the
        # rule this method already applies between a race and a stat block.
        if not self.has_state("state.held.glued"):
            for mode in ("fly", "climb", "swim", "burrow"):
                got = [Modifier(m.value, m.source, m.type or "enhancement")
                       for m in self._buff_mods("speed", mode)]
                feet = sum(m.value for m in stack(got))
                if feet > 0:
                    out[mode] = max(out.get(mode, 0), int(feet))
        else:
            # Glued, nothing moves: "a flying creature ... must make a DC 15 Reflex save
            # or be unable to fly" is the throw's to roll; until then no mode is open.
            out = {"land": 0}
        return {m: f for m, f in out.items() if f > 0 or m == "land"}

    def speeds(self) -> dict[str, int]:
        """Every movement mode, as `rules/water.swim_speed` asks a body (`speeds()`), so a
        potion's swim speed reaches the water rules through the same funnel as land. A
        homebrew `move.<mode>.<feet>` tag on the body itself (`Actor.tags`) still counts —
        the water rules read those before this door existed."""
        out = dict(self.movement_modes())
        for tag in getattr(self, "tags", None) or ():
            bits = str(tag).split(".")
            if len(bits) == 3 and bits[0] == "move" and bits[2].isdigit():
                out[bits[1]] = max(out.get(bits[1], 0), int(bits[2]))
        return out

    def eyes(self) -> dict:
        """What this creature sees by, for the light model (alchemy plan §16.4).

        From the tag vocabulary (`sense.darkvision.60`, `sense.low-light`,
        `sense.see-invisible` — a race's, a worn helm's, a drunk potion's alike) and, for
        a stat block, its printed `senses` line ("darkvision 60 ft., low-light vision"),
        which is not tagged. A darkvision with no range is the book's usual 60 ft.
        """
        dark = 0
        low = see_invis = False
        from . import states as _states

        tags = [t for e in self.effects for t in e.tags] + list(self.standing_tags())
        for t in tags:
            t = str(t)
            if _states.matches(t, "sense.darkvision"):
                tail = t[len("sense.darkvision"):].strip(".")
                dark = max(dark, int(tail) if tail.isdigit() else 60)
            elif _states.matches(t, "sense.low-light"):
                low = True
            elif _states.matches(t, "sense.see-invisible") \
                    or _states.matches(t, "sense.true-seeing"):
                see_invis = True
            elif _states.matches(t, "sense.blindsight"):
                see_invis = True
                dark = max(dark, int(t.rsplit(".", 1)[-1]) if t.rsplit(".", 1)[-1].isdigit()
                           else 30)
        doc = self._creature_doc() or {}
        printed = str(doc.get("senses") or "").lower()
        if printed:
            m = re.search(r"darkvision\s+(\d+)", printed)
            if m:
                dark = max(dark, int(m.group(1)))
            elif "darkvision" in printed:
                dark = max(dark, 60)
            low = low or "low-light" in printed
            see_invis = see_invis or "see invisibility" in printed or "true seeing" in printed
        return {"darkvision": dark, "low_light": low, "see_invisible": see_invis}

    def can_move_vertically(self) -> str:
        """How this creature gets off the ground, or "" if it cannot.

        Flight first: a creature that can do both does not need a wall. The answer is a
        mode name so the tell can say *why* — "climbs" and "flies" read differently to a
        player, and a refusal that says which one is missing is actionable.
        """
        modes = self.movement_modes()
        if modes.get("fly"):
            return "fly"
        if modes.get("climb"):
            return "climb"
        return ""

    def _race_mods(self, kind: str, target: str, ctx: dict | None = None) -> list["Modifier"]:
        """Modifiers from the race document, through the same reader feats use, so a
        `when` clause or a `scope` behaves the same on a dwarf's CMD as on a feat."""
        doc = self._race_doc()
        if not doc or not doc.get("modifiers"):
            return []
        from . import resources

        want = str(target).lower()
        out: list[Modifier] = []
        for spec in doc.get("modifiers") or ():
            if not isinstance(spec, dict) or spec.get("type") != kind \
                    or str(spec.get("target", "")).lower() != want:
                continue
            if not _scope_holds(spec.get("scope"), doc, ctx) \
                    or not _when_holds(spec.get("when"), ctx):
                continue
            if spec.get("formula"):
                try:
                    amount = resources.evaluate(spec["formula"], self)
                except resources.FormulaError:
                    continue
            else:
                amount = int(spec.get("amount", 0) or 0)
            if amount:
                out.append(Modifier(amount, doc.get("name", self.race),
                                    _bonus_type(spec.get("bonus_type"))))
        return out

    def _background_mods(self, kind: str, target: str) -> list["Modifier"]:
        """Skill bonuses from the background document, read live.

        Live rather than baked into `ranks` at creation for the reason the race's are:
        a number written onto the sheet cannot be taken off again, and a background
        edited on the bench would leave every character who has it carrying the old
        one. `background` is its own bonus type, so two of them could never stack and a
        campaign trait can still be taken beside it.
        """
        if not self.background or kind != "skill_mod":
            return []
        from . import backgrounds as backgrounds_mod

        doc = backgrounds_mod.get(self.background)
        if not doc:
            return []
        want = str(target).lower()
        out: list[Modifier] = []
        for spec in doc.get("modifiers") or ():
            if not isinstance(spec, dict) or spec.get("type") != "skill_mod":
                continue
            if str(spec.get("target", "")).lower() != want:
                continue
            amount = int(spec.get("amount", 0) or 0)
            if amount:
                out.append(Modifier(amount, doc.get("name", self.background),
                                    _bonus_type(spec.get("bonus_type"))))
        return out

    def _gear_mods(self, kind: str, target: str, ctx: dict | None = None) -> list["Modifier"]:
        """Modifiers from carried gear, read off content/rules/gear.json live.

        The owner, 2026-10-01: "a blanket is a degree of protection from the cold." The
        pack is the store, the way the feat list is for `_feat_mods`: nothing is copied
        onto the sheet, and the term is named for the thing (the dice popup reads
        "blanket +2"). Every gear modifier today carries a `when` — against cold, while
        resting — so it lands only on a roll whose context says so (`_when_holds`), and
        a roll with no context drops it, never applies it.
        """
        if self._flat_for(kind, target):
            return []
        from . import gear as gear_mod

        out: list[Modifier] = []
        for name, spec in gear_mod.modifier_specs(self, kind, target):
            if not _when_holds(spec.get("when"), ctx):
                continue
            amount = int(spec.get("amount", 0) or 0)
            if amount:
                out.append(Modifier(amount, name, _bonus_type(spec.get("bonus_type"))))
        return out

    def _roll_context(self, weapon_key: str | None = None, **extra) -> dict:
        """What a scoped or conditional feat term is evaluated against.

        A crafted weapon answers to its BASE weapon's key — Weapon Focus (longsword) is
        about longswords, and the Fine Iron Longsword is one — and names its own record
        under `record`, which is what scopes the record's own modifiers to its own swing
        (`_standing_mods`). `defender` (an Actor) becomes `target_actor`, what a `when:
        {"target": ...}` clause is asked of.
        """
        w = self.weapon(weapon_key)
        key = (weapon_key or self.wielded_key()).strip().lower()
        share = extra.pop("share", None)
        weapon = {"key": key, "hands": w.get("hands", 1),
                  "category": w.get("category", "melee"),
                  "light": bool(w.get("light", False)),
                  "finessable": bool(w.get("finessable", False)),
                  "ranged": w.get("category") == "ranged",
                  # Alchemical silver's −1 damage is "slashing or piercing only" (CRB,
                  # Special Materials), and singing steel counts as silver. The weapon
                  # table writes the type as words ("piercing or slashing", "B and P"
                  # spelled out), so either word anywhere in it answers yes. Until
                  # lane H nothing set this field and the clause was dropped on every
                  # swing (`_when_holds`: an unevaluable key means no).
                  "slashing_or_piercing": any(
                      word in str(w.get("type") or "").lower()
                      for word in ("slashing", "piercing"))}
        # The multiple of Strength this swing's damage takes (`strength_share`): Power
        # Attack's two rungs ask it, as the book ties them to the same three cases.
        weapon["strength_share"] = share if share is not None else self.strength_share(w)
        # Feat loop b5-spells: Legacy of the Crusade's "good-aligned weapons" — the weapon
        # strikes as good (a holy weapon's layer, an aligned blade's `strikes_as`).
        weapon["good"] = "good" in (w.get("strikes_as") or ())
        # Feat loop b7-small: Tiger Style's "your slashing unarmed strike" — the type's
        # word, or a fist that strikes as slashing (`unarmed.damage.slashing`).
        weapon["slashing"] = "slashing" in str(w.get("type") or "").lower()             or "slashing" in (w.get("strikes_as") or ())
        # Feat loop b6-partials: Power Attack's "cannot be used with touch attacks or
        # effects that do not deal hit point damage" (CRB) — a printed touch, and a
        # printed blow whose damage is to an ability (a shadow's Strength touch).
        printed = w.get("stat_block") or {}
        weapon["touch"] = bool(printed.get("touch"))
        weapon["hp_damage"] = not printed.get("ability")
        rec = w.get("crafted_record")
        if isinstance(rec, dict):
            weapon["key"] = str(w.get("crafted_base") or key)
            weapon["record"] = str(rec.get("id") or rec.get("name") or key).lower()
        # A melee weapon thrown is a ranged attack for every `when` that asks (a feat's
        # `{"weapon": {"ranged": true}}`), and says it was thrown.
        if extra.pop("thrown", False):
            weapon["ranged"] = True
            weapon["thrown"] = True
        defender = extra.pop("defender", None)
        if defender is not None:
            extra["target_actor"] = defender
        sit = situation_of(self)
        if sit is not None:
            extra.setdefault("situation", sit)
        return {"weapon": weapon, **extra}

    def _situation_ctx(self) -> dict:
        """The context a reader with no roll of its own asks a `when` against: where and
        when this creature is (`Situation`), and nothing about a weapon or a foe — so a
        dependent curse's clause on worn armour is answered, and "+2 against fey" is
        still dropped for want of a fey."""
        sit = situation_of(self)
        return {"situation": sit} if sit is not None else {}

    # --- a layer that is not working right now (lane F's intermittent curses) -----------

    def layer_awake(self, rec) -> bool:
        """Whether this record's magic layer works at this instant for this bearer.

        Lane F's dependent curse puts its situation on every document's `when`
        (`curses.documents`), which the readers that ask a `when` answer on their own. The
        readers that read the layer as a FACT OF THE ITEM never ask one: the weapon row's
        threat range and extra attack (`_with_layer`), the strikes-as traits a blow
        carries, the armour bonus folded into the suit's row (`forge_items.armour_row`).
        Measured on a night-only +1 keen longsword before this: by day it rolled no +1 —
        and still threatened on 17-20 and bit past DR/magic. So those readers ask this,
        and an asleep layer is read as no layer at all. An unreliable item rolled off for
        this use (`Moment.guttered`) is asleep for the same readers, the same way.
        """
        m = rec.get("magic") if isinstance(rec, dict) else None
        curse = m.get("curse") if isinstance(m, dict) else None
        if not isinstance(curse, dict) or curse.get("row") != "intermittent":
            return True
        mo = _MOMENT.get()
        if mo is not None and mo.guttered and _record_origin(rec) in mo.guttered:
            return False
        from . import curses as curses_mod

        clause = curses_mod.dependent_clause(curse)
        if not clause:
            return True
        return _when_holds(clause, self._situation_ctx())

    def cursed_on(self) -> list[dict]:
        """Every record held or worn that carries a curse: the suit, the shield, the
        weapon in hand and anything else in a slot."""
        out, seen = [], set()
        for rec in [self.armour_record(), self.shield_record(), self.wielded_record(),
                    *self.worn_items()]:
            if rec is None or id(rec) in seen:
                continue
            seen.add(id(rec))
            if isinstance((rec.get("magic") or {}).get("curse"), dict):
                out.append(rec)
        return out

    def barred_from_casting(self, arcane: bool) -> dict | None:
        """The held or worn record whose curse stops this cast, or None.

        The drawback's tag is the bearer's (`_worn_tags`), and what it stops is the
        vocabulary's to say (`states.BLOCKS`): the cast is asked as `cast` and as its own
        tradition, `cast.arcane` or `cast.divine`."""
        from . import states

        action = "cast.arcane" if arcane else "cast.divine"
        for rec in self.cursed_on():
            if not self.layer_awake(rec):
                continue
            tags = (layer_of(rec) or {}).get("tags") or ()
            if states.stops(tags, "cast") or states.stops(tags, action):
                return rec
        return None

    def _live_build(self, rec: dict) -> dict:
        """A forged record's build, with its layer only while the layer works (above)."""
        if isinstance(rec.get("magic"), dict) and not self.layer_awake(rec):
            return built(_stripped(rec))
        return built(rec)

    def _feat_mods(self, kind: str, target: str, ctx: dict | None = None,
                   scoped: bool = False) -> list["Modifier"]:
        """Modifiers from the feats this character holds, read off their documents.

        `scoped` (feat loop b1, 2026-11-22): only the terms whose `when` asks the roll
        context (any key but `bearer`), for a builder whose ordinary read has none — the
        AC line, as `_scoped_effect_mods` is for effects. The ordinary read drops exactly
        those terms (no context, no answer), so the two reads never count a term twice.

        The sixth channel, retired: before stage 8 every feat term was a bare
        `Modifier` appended inside a builder from a hand-written Python table — untyped
        (Dodge's `dodge` sat in the table and was dropped), never through the funnel,
        and two of the sixteen (Toughness, Point-Blank Shot) read by nothing at all.
        Now a feat is read the way a worn ring is: live, from
        content/feats/mechanics, so removing the feat removes the term and nothing is
        ever saved twice.

        A modifier carrying `scope` or `when` is evaluated against `ctx`, the roll
        context the builder passes — which weapon (key, hands, category, light,
        finessable), the `power_attack` choice, the manoeuvre, the range. A key the
        context does not carry means the term is DROPPED, never applied
        unconditionally (Point-Blank Shot on a longsword would be the bug), and the
        document's `not_yet` says so. `$target` is the sheet's parenthetical — Weapon
        Focus (rapier) — and a bare Weapon Focus binds nowhere (it used to bind
        everywhere: `has_feat` matched a target of None against every weapon). The
        re-entrancy guard is for a formula: Toughness feeds `hp_max`, and
        `resources.variables` can name `hp_max`.
        """
        if getattr(self, "_reading_feats", False):
            return []
        # A printed stat block's total already holds what a feat ALWAYS adds (Iron Will
        # in a printed Will), so those terms are skipped under it. What a feat adds only
        # in a situation — a `when` — is never in a printed total: a monster with
        # Endurance prints Fort +5, and its +4 against the cold is the book's "+4 vs.
        # cold" beside it, not inside it. Before 2026-10-09 the whole channel was shut
        # under a printed number, so a printed creature's situational feats never fired.
        flat = self._flat_for(kind, target)
        from . import classfeatures, feats as feats_mod, resources

        want = str(target).lower()
        out: list[Modifier] = []
        self._reading_feats = True
        # 1e: "If a character has the same feat more than once, its benefits do not
        # stack unless indicated otherwise." A sheet listing Iron Will twice counted
        # it twice — the verifiers measured +12 against +11 — so one document, once,
        # keyed by id and target (Weapon Focus (longsword) and (dagger) are two).
        seen: set[tuple[str, str]] = set()
        try:
            from . import strike_feats

            for raw in self.feats:
                doc = strike_feats.widen(self, feats_mod.document(raw))
                if not doc:
                    continue
                key = (doc["id"], str(doc.get("target") or ""))
                # "Its effects stack" (Extra Rage, Extra Ki …): the document says so with
                # `stacks`, and each copy on the sheet adds its terms again.
                if key in seen and not doc.get("stacks"):
                    continue
                seen.add(key)
                for spec in doc.get("modifiers") or ():
                    if not isinstance(spec, dict) or spec.get("type") != kind:
                        continue
                    if flat and not spec.get("when"):
                        continue
                    if scoped and not set(spec.get("when") or {}) - {"bearer"}:
                        continue
                    # `$target` as the TARGET: Skill Focus (perception) is a skill_mod on
                    # whichever skill the sheet's parenthetical names, folded onto the one
                    # id ranks sit on ("craft (alchemy)" is Craft, `tables.base_skill`).
                    # A feat that picks two (Scholar, Prodigy: "pick any two Knowledge
                    # skills") names both, comma-separated: Scholar (knowledge (history),
                    # knowledge (local)) — one document, each pick a skill it lands on.
                    aimed = str(spec.get("target", "")).lower()
                    if aimed == "$target":
                        picks = [p.strip() for p in str(doc.get("target") or "").lower()
                                 .split(",") if p.strip()]
                        if kind == "skill_mod":
                            picks = [base_skill(p) for p in picks]
                        aimed = want if want in picks else ""
                    if not aimed or aimed != want:
                        continue
                    # `bearer` (light armour, a shield, a light load) is answered off the
                    # character by the class documents' reader, which hands the rest of
                    # the clause to `_when_holds` — one grammar, never a second copy.
                    # The feat's parenthetical is the clause's `$pick` (feat loop b3:
                    # Mage of the Wild (forest)'s "in a terrain type you have selected").
                    if not _scope_holds(spec.get("scope"), doc, ctx) \
                            or not classfeatures.holds(spec.get("when"), self, ctx,
                                                       str(doc.get("target") or "")):
                        continue
                    if spec.get("formula"):
                        # A skill term may ask `ranks`: the ranks in the skill it lands
                        # on — Alertness's "if you have 10 or more ranks in one of these
                        # skills, the bonus increases to +4 for that skill".
                        extra = {"ranks": int(self.ranks.get(want, 0) or 0)} \
                            if kind == "skill_mod" else {}
                        # "On all skill checks" with no ranks (Improvisation): the ranks
                        # of the skill being rolled, which `skill_modifiers` names in ctx.
                        if want == ALL_SKILLS and ctx and ctx.get("skill"):
                            extra["ranks"] = int(self.ranks.get(ctx["skill"], 0) or 0)
                        extra.update(self._feat_formula_extra(spec["formula"], doc["id"], ctx))
                        try:
                            amount = resources.evaluate(spec["formula"], self, extra)
                        except resources.FormulaError:
                            continue
                    else:
                        amount = int(spec.get("amount", 0) or 0)
                    if amount:
                        out.append(Modifier(amount, doc["name"],
                                            _bonus_type(spec.get("bonus_type"))))
        finally:
            self._reading_feats = False
        return out

    def _feat_formula_extra(self, formula: str, fid: str, ctx: dict | None = None) -> dict:
        """The names only a feat's reader can answer (`FEAT_FORMULA_NAMES`), supplied
        when the formula asks them.

        - `ranks_<skill>`: the ranks in a named skill — Stone Read's "+4 if you have 10 or
          more ranks in Knowledge (dungeoneering)" scales a Perception term on another
          skill's ranks, which `ranks` (the skill the term lands on) cannot say.
        - `allies`: allies adjacent to this creature who also hold this feat — Shake It
          Off's "+1 per such ally (maximum +4)", Swarm Scatter's "+1 for each ally who has
          this feat and is adjacent". Asked of the scene the roll is made in (the moment);
          outside one there is nobody beside you and the count is 0. Adjacent is 5 feet on
          the board; with no map, everyone here is taken to be beside you — the
          convention `Situation.near` uses for "within 10 feet".
        """
        out: dict = {}
        text = str(formula)
        if "ranks_" in text:
            for skill in SKILLS:
                name = feat_rank_name(skill)
                if name in text:
                    out[name] = int(self.ranks.get(skill, 0) or 0)
        if "allies_threatening" in text:
            out["allies_threatening"] = len(self.allies_threatening_with(
                fid, (ctx or {}).get("target_actor")))
        if "allies_flanking" in text or "streak" in text:
            # Feat loop b4-maneuver (Topple Foe): rules/maneuver_feats.py answers both.
            from . import maneuver_feats

            out.update(maneuver_feats.formula_names(self, fid, (ctx or {}).get("target_actor")))
        if "allies_10" in text:
            out["allies_10"] = len(self.adjacent_allies_with(fid, within=10))
        if "shield_ac" in text:
            out["shield_ac"] = self._shield_ac_for_feats()
        if "allies" in text:
            out["allies"] = len(self.adjacent_allies_with(fid))
        if "weapon_dice" in text:
            # The extra weapon dice the held feats' `weapon_dice` terms grant (feat loop
            # b3): Devastating Strike's "+2 bonus on each extra weapon damage dice roll
            # those feats grant (+6 maximum)". Counted off the documents, not the funnel,
            # because this is read from inside the feat reader.
            from . import feats as feats_mod

            out["weapon_dice"] = sum(
                int(m.get("amount") or 0)
                for doc in {d["id"]: d for d in (feats_mod.document(r) for r in self.feats)
                            if d}.values()
                for m in doc.get("modifiers") or ()
                if m.get("type") == "combat_mod" and m.get("target") == "weapon_dice")
        return out

    def _shield_ac_for_feats(self) -> int:
        """Covering Shield (Dragonslayer's Handbook, feat loop b5-spells): "your shield's
        base bonus to armor class plus any bonuses granted by feats or class abilities" —
        the shield's own table bonus (no enhancement) and every held feat's AC term that
        asks for a shield on the arm (Shield Focus's +1). 0 with no shield."""
        from . import feats as feats_mod

        base = int((self.shield_stats() or {}).get("ac", 0) or 0)
        if base <= 0:
            return 0
        held = {d["id"]: d for d in (feats_mod.document(r) for r in self.feats) if d}
        return base + sum(
            int(m.get("amount") or 0) for d in held.values()
            for m in d.get("modifiers") or ()
            if m.get("type") == "combat_mod" and m.get("target") == "ac"
            and ((m.get("when") or {}).get("bearer") or {}).get("shield") is True
            and set(m.get("when") or {}) == {"bearer"})

    def allies_threatening_with(self, fid: str, foe) -> list:
        """The allies (same side, up) who hold feat `fid` and threaten `foe` on the board
        — Swarm Strike's "each ally who also has this feat and currently threatens that
        foe" (feat loop b2). No board, no foe: nobody (`reactions.threatens`)."""
        from . import feats as feats_mod
        from . import position, reactions

        scene = getattr(current_moment(), "scene", None)
        here = getattr(scene, "actors", None) or {}
        if foe is None or self.ref not in here or not getattr(scene, "has_grid", False):
            return []
        square = scene.positions.get(foe.ref)
        if square is None:
            return []
        return [other for ref, other in here.items()
                if ref not in (self.ref, foe.ref) and not other.is_down
                and fid in feats_mod._held(other)
                and position._same_side(scene, self.ref, ref)
                and reactions.threatens(scene, ref, square, getattr(foe, "size", "medium"))]

    def adjacent_allies_with(self, fid: str, within: int = 5) -> list:
        """The allies beside this creature (same side, up, within `within` ft, 5 unless
        said) who hold feat `fid` — the teamwork-shaped feats' one question (see
        `_feat_formula_extra`)."""
        from . import feats as feats_mod
        from . import position

        m = current_moment()
        scene = getattr(m, "scene", None)
        here = getattr(scene, "actors", None) or {}
        if self.ref not in here:
            return []
        out = []
        for ref, other in here.items():
            if ref == self.ref or other.is_down or other.is_dead \
                    or fid not in feats_mod._held(other) \
                    or not position._same_side(scene, self.ref, ref):
                continue
            try:
                feet = scene.distance_between(self.ref, ref)
            except Exception:  # noqa: BLE001 - an unplaced body is unmeasured, not a crash
                feet = None
            if feet is None or int(feet) <= int(within):
                out.append(other)
        return out

    def _class_mods(self, kind: str, target: str, ctx: dict | None = None) -> list["Modifier"]:
        """Modifiers from the class's feature documents (content/class-features), read
        live off the table the way `_feat_mods` reads the feat list.

        The seventh channel. Measured 2026-10-05 before it existed (docs/class-audit.md):
        a level-20 paladin had no Charisma on any save, a level-20 monk no Wisdom in his
        AC, and a barbarian moved at 30 ft at every level — because a class table's rows
        became tags and nothing turned a tag into a number. `rules/classfeatures.py`
        owns the grammar; this only joins it to the funnel. Same re-entrancy guard as
        the feats: a formula reads `wis_mod`, and an ability score reads the funnel.
        """
        if getattr(self, "_reading_class", False) or self._flat_for(kind, target) \
                or not self.char_class:
            return []
        from . import classfeatures

        from . import grantedpowers

        self._reading_class = True
        try:
            # The class table's passives, then the passives of what the character chose:
            # a domain's (Protection's resistance bonus, Travel's +10 ft), a bloodline's
            # (Dragon Resistances' natural armour), a school's, a familiar's gift.
            return (classfeatures.modifiers(self, kind, target, ctx)
                    + grantedpowers.modifiers(self, kind, target, ctx))
        finally:
            self._reading_class = False

    def _feat_hp(self) -> int:
        """The `hp_max` channel — feats, buffs, worn gear — read in one place so
        `set_hp_max` can subtract exactly what the read added. Stacked by type like
        every other channel: two untyped Toughness-shaped terms add, two enhancement
        ones take the best."""
        return (sum(m.value for m in stack(self._buff_mods("combat_mod", "hp_max")))
                + self.favoured_hp)

    @property
    def favoured_hp(self) -> int:
        """The favoured class bonus taken in hit points: one for every level the player
        chose "hp" for (CRB p.31, `favoured`). Read here, beside the feat channel, so
        `set_hp_max` takes out exactly what the read adds."""
        return sum(1 for b in self.favoured or () if b in ("hp", "both"))

    def hp_max_modifiers(self) -> list["Modifier"]:
        """What the maximum is made of, itemised the way AC is.

        The verifiers found the sheet's hp block carried totals only, so Toughness
        could not name itself among the terms the way a ring does among AC terms —
        the number moved and nothing said why.
        """
        mods = [Modifier(self.hp_base, "rolled hit points")]
        con = self.ability_mod("con") * max(1, self.hit_dice)
        if con:
            mods.append(Modifier(con, f"Con × {max(1, self.hit_dice)} HD"))
        mods.extend(stack(self._buff_mods("combat_mod", "hp_max")))
        if self.favoured_hp:
            mods.append(Modifier(self.favoured_hp, "favoured class"))
        return mods

    @property
    def loses_dex_to_ac(self) -> bool:
        """Denied Dex to AC — asked of the vocabulary (`state.exposed`), not of the
        `lose_dex_to_ac` flag on the condition rows: that was a second authority beside
        the tags, read in three places (2026-09-25), and a homebrew state could not
        expose anybody without a row."""
        return self.has_state("state.exposed")

    def _buff_mods(self, kind: str, target: str, ctx: dict | None = None) -> list["Modifier"]:
        """Everything timed or worn that moves this number.

        Worn gear joins here rather than at each call site because this is the one
        funnel every roll already goes through — saves, skills, attack, AC, initiative.
        Adding it in one place is the difference between an enchanted cloak working
        everywhere and working wherever somebody remembered to ask.

        Read off every effect's modifier list, not only buffs, so an ability's
        source-tracked bonuses flow through the same funnel and the dice popup keeps
        naming every number.
        """
        want = str(target).lower()
        out: list[Modifier] = []
        # Magic held off (null skymetal's recoil, `MAGIC_SUPPRESSED`): a spell's buff contributes
        # nothing while the suppressing effect holds and everything again when it ends —
        # the effect is not removed, its contribution is (law 2, read live).
        held_off = self._magic_held_off()
        # Untyped bonuses "always stack, unless they are from the same source" (CRB,
        # Common Terms). Between two separate effects with one source — the same jar's
        # untyped bonus landed twice by two doors, a stacking effect reapplied — the better
        # one stands (alchemy lane C; lane B found `dice.stack` added them whatever the
        # source). Here and not in the funnel: here a source is an effect's identity, there
        # it is a label one document splits into several terms (dice.stack says why).
        untyped_best: dict[str, tuple[int, int]] = {}
        for e in self.effects:
            if held_off(e):
                continue
            for m in e.modifiers:
                amount = int(m.get("amount", 0) or 0)
                if m.get("kind") == kind and str(m.get("target", "")).lower() == want \
                        and amount and _effect_scope_holds(m, ctx):
                    mod = Modifier(amount, e.source or e.name or "a preparation",
                                   _bonus_type(m.get("bonus_type")))
                    src = mod.source.strip().lower()
                    if amount > 0 and (mod.type or "") in ("", "untyped") and e.source:
                        at = untyped_best.get(src)
                        # One effect's own terms are its own business; only a SECOND
                        # effect from the same source is held to the better one.
                        if at is not None and at[1] != id(e):
                            if amount > out[at[0]].value:
                                out[at[0]] = mod
                            continue
                        if at is None:
                            untyped_best[src] = (len(out), id(e))
                    out.append(mod)
        out += self._standing_mods(kind, target, ctx) + self._feat_mods(kind, target, ctx) \
            + self._race_mods(kind, target, ctx) + self._background_mods(kind, target) \
            + self._gear_mods(kind, target, ctx) + self._class_mods(kind, target, ctx)
        # 1e: a dodge bonus is lost whenever the Dexterity bonus to AC is lost. Twenty-
        # four shipped dodge feats had no reader for that clause, and nothing on the
        # sheet asked it of buffs either; one generic rule here, not one per feat.
        if kind == "combat_mod" and str(target).lower() in ("ac", "touch_ac", "cmd") \
                and self.loses_dex_to_ac:
            out = [m for m in out if m.type != "dodge"]
        return out

    def remove_condition(self, key: str) -> None:
        key = key.strip().lower()
        self.remove_effects(kind="condition", match=lambda e: e.key == key)

    def clear_states(self, query: str) -> list[str]:
        """End every condition whose tags answer `query`, and say which went.

        The one door for "everything that X ends". Four sites carried the same four
        condition names between them — heal, rest, the downed resolution and
        resurrection — and the copies had already drifted apart; the `recovery.*`
        families in `rules.states` say it once instead.

        Deliberately narrow: this takes a query and removes what answers it, so a caller
        cannot reach past the vocabulary and hand-roll a list again. What each family
        contains, and why sweeping a `state.*` family here would raise the dead, is
        written where the families are.
        """
        from . import states

        q = (query or "").strip().lower()
        if not q:
            return []
        # A `recovery.*` family says what ends a state whatever kind of effect holds it:
        # the climbing situation and smite evil's buff both carry `recovery.rest`, and a
        # night's sleep swept neither (feat loop b4). Any other query stays on conditions,
        # so "attitude" or "fatigued" never reaches into a buff.
        anykind = states.matches(q, "recovery")
        gone = self.remove_effects(
            kind=None if anykind else "condition",
            match=lambda e: any(states.matches(str(t), q) for t in e.tags))
        return [e.key for e in gone]

    def tick_conditions(self, rounds: int = 1) -> list[str]:
        """Expire everything timed. Kept as the name every caller knows; the work is
        `tick_effects`, the one ticker — conditions, temporary hit points and buffs
        used to expire in three separate loops here, and a mechanism added without a
        fourth loop was a mechanism that never wore off."""
        return self.tick_effects(rounds)

    @property
    def is_dead(self) -> bool:
        return self.has_condition("dead")

    def die(self, source: str) -> bool:
        """Write `dead`, clearing the rungs above it. False when already dead.

        The one sentence that writes death off the hit-point ladder, and since 2026-09-27
        the door a failed coup-de-grâce save walks through too — a death at positive hit
        points that `apply_hp_state` would never notice. A second copy of these three
        lines in the engine is exactly what the three laws' literal-key ratchet exists to
        stop.
        """
        if self.is_dead:
            return False
        # `disabled` belongs on the list and was missing from it. Most deaths never stop
        # at exactly 0 hit points, so nobody had ever been disabled and then killed —
        # until drowning, which walks a body down the ladder one rung a round (0, then
        # -1, then dead) and left a corpse that was still "conscious, and a standard
        # action costs a hit point".
        for gone in _DOWN_THE_LADDER:
            self.remove_condition(gone)
        self.add_condition("dead", source=source)
        return True

    def apply_hp_state(self) -> list[str]:
        """1e's death and unconsciousness thresholds, applied by code so nobody has to
        remember them mid-scene.

        Below 0 and above -Con you are unconscious *and dying*: losing a hit point each
        round until you stabilise or die. That last part was missing, so a downed
        character simply lay there indefinitely and the fight quietly ended — which is
        not what the rules say and not what a player would expect to happen to them.
        """
        changed = []
        # Where the bottom is. For a body it is -Con, with the dying rungs above it; for a
        # CROWD it is zero, and there are no rungs at all — Pathfinder's troop subtype:
        # "reducing a troop to 0 hit points or fewer causes it to break up, effectively
        # destroying the troop". There is no dying, no stabilising and no round-by-round
        # loss, because what has been reduced is a formation and not a body. Measured live
        # 2026-09-19: the last beat of a twelve-raider fight read "raiders is bleeding out."
        #
        # One threshold rather than a second death path, so the sentence that writes `dead`
        # is still written once. A parallel branch was the first version and the three laws'
        # ratchet caught it: two copies of a ladder is how one of them goes stale.
        # A construct or an undead creature has the troop's floor for the Bestiary's own
        # reason — "immediately destroyed when reduced to 0 hit points" — and the threshold
        # is asked of `death_floor`, the one reader (2026-10-01, the Clockwork Spy).
        floor = self.death_floor()
        if self.hp <= floor and not self.is_dead:
            self.die("hit points")
            changed.append("dead")
        elif broken := self.settle_broken():
            # A construct at 0 to -10, by the owner's house rule: broken, and none of the
            # living body's rungs below — no unconscious, no dying, no disabled at 0.
            changed.extend(broken)
        elif self.has_state("state.down.broken"):
            pass
        elif (self.hp < 0 or (self.hp == 0 and self.drown_failures)) \
                and not self.has_condition("dead"):
            # Drowning enters here at exactly 0, which every other route to 0 does not.
            # "He falls unconscious (0 hp)" is the book's own sentence and it overrides
            # the book's own threshold: a sword that leaves you on nothing leaves you
            # DISABLED — upright, conscious, and a standard action costs a hit point —
            # and a lungful of water does not. The rule lives here with the other
            # thresholds because this is the one place that owns what a hit point total
            # means, and `Engine.breathe` owns only the schedule that got them here.
            fights_on = self.hp < 0 and self.has_state(DYING_FIGHTS_ON) \
                and not self.has_state("state.down.unconscious") and not self.drown_failures
            # Feat loop b5-core: ferocity (Bestiary, Universal Monster Rules) fights on
            # below 0 as Diehard does, staggered, losing a point a round (`_ferocious`).
            ferocious = not fights_on and self.hp < 0 and self.has_state("ferocity") \
                and not self.has_state("state.down.unconscious") and not self.drown_failures
            # Orc Ferocity: the day's one round, or the round already running (its
            # `FIGHTING_ON` held); spent, a second fall that day falls as anybody does.
            orc = not fights_on and not ferocious and self.hp < 0 \
                and self.has_state(ORC_FEROCITY) \
                and (not self.has_state(ORC_FEROCITY_SPENT) or self.has_state(FIGHTING_ON)) \
                and not self.has_state("state.down.unconscious") and not self.drown_failures
            if ferocious:
                changed.extend(self._ferocious())
            elif orc:
                changed.extend(self._orc_ferocity())
            elif fights_on:
                changed.extend(self._fight_on())
            fights_on = fights_on or ferocious or orc
            if fights_on:
                pass
            elif self.has_state("ferocity"):
                if not self.has_state("state.impaired.staggered"):
                    self.add_condition("staggered", source="ferocity")
                    changed.append("staggered")
            elif not self.has_condition("unconscious"):
                # A body that was fighting on "as if disabled" (Orc Ferocity's round run
                # out) is not disabled once it falls: the rung is left behind.
                from . import states as _st

                self.remove_condition(_st.DISABLED_KEY)
                self.add_condition("unconscious", source="hit points")
                changed.append("unconscious")
            # Stabilising once keeps you stable; fresh damage starts it again. Not at
            # exactly 0, though: a drowning character is unconscious for a round BEFORE
            # they start dying, which is the middle rung of the three-round fall.
            if self.hp < 0 and not fights_on and not self.has_condition("stable") \
                    and not self.has_condition("dying"):
                self.add_condition("dying", source="hit points")
                changed.append("dying")
        elif self.hp == 0 and not self.has_condition("disabled"):
            # Exactly 0 is disabled, not dying: conscious, but a standard action costs
            # a hit point and starts it.
            self.add_condition("disabled", source="hit points")
            changed.append("disabled")

        changed.extend(self.apply_nonlethal_state())
        return changed

    def _ferocious(self) -> list[str]:
        """Ferocity (Bestiary, Universal Monster Rules): "remains conscious and can continue
        fighting even if its hit point total is below 0. The creature is still staggered and
        loses 1 hit point each round. A creature with ferocity still dies when its hit point
        total reaches a negative amount equal to its Constitution score" (`death_floor`).
        Measured before (feat loop b5-core): the tag laid staggered and the body went on to
        `dying` anyway — down, out of the fight, rolling to stabilise. Diehard's
        `FIGHTING_ON` is the one state that keeps a body below 0 in the fight; the point a
        round is its `periodic`, run in played rounds, and it never stabilises."""
        from . import states

        out = []
        if not self.has_state("state.impaired.staggered"):
            self.add_condition(states.STAGGERED_KEY, source="ferocity")
            out.append(states.STAGGERED_KEY)
        if not self.has_state(FIGHTING_ON):
            self.apply_effect(ActiveEffect(
                name="fighting on below 0", kind="situation", key="fighting-on",
                source="Ferocity", origin="rule:ferocity",
                tags=(FIGHTING_ON, "recovery.hit-points"),
                periodic=[{"damage": "1", "damage_type": "untyped"}]))
            out.append("fighting on")
        return out

    def _orc_ferocity(self) -> list[str]:
        """Orc Ferocity (CRB, Half-Orc): "Once per day, when a half-orc is brought below 0
        hit points but not killed, he can fight on for 1 more round as if disabled. At the
        end of his next turn, unless brought to above 0 hit points, he immediately falls
        unconscious and begins dying." Disabled (its strain is `Engine._disabled_strain`'s,
        asked of `FIGHTING_ON`), never staggered, the day's use marked under
        `recovery.rest`. The round ends with the bearer's next turn (`ends_when`
        `end_of_next_turn`, `Scene._next_able`); two round boundaries are the backstop for
        a body never given a turn. Healing above 0 sweeps it with `recovery.hit-points`."""
        from . import states

        out = []
        if not self.has_state(FIGHTING_ON):
            if not self.has_state(ORC_FEROCITY_SPENT):
                self.apply_effect(ActiveEffect(
                    name="orc ferocity spent", kind="situation", key="orc-ferocity-spent",
                    source="Orc Ferocity (today's)", origin="rule:orc-ferocity",
                    tags=(ORC_FEROCITY_SPENT, "recovery.rest")))
            self.apply_effect(ActiveEffect(
                name="fighting on below 0", kind="situation", key="orc-ferocity",
                source="Orc Ferocity", origin="rule:orc-ferocity",
                duration="rounds", rounds_left=2,
                tags=(FIGHTING_ON, "recovery.hit-points"),
                payload={"ends_when": {"end_of_next_turn": True}}))
            out.append("orc ferocity")            # told (`Engine._STATE_SAID`), law 3
        if not self.has_state("state.impaired.disabled"):
            self.add_condition(states.DISABLED_KEY, source="Orc Ferocity")
            out.append(states.DISABLED_KEY)
        return out

    def _fight_on(self) -> list[str]:
        """Diehard's choice, taken (CRB): "You may choose to act as if you were disabled,
        rather than dying ... When using this feat, you are staggered. You can take a move
        action without further injuring yourself, but if you perform any standard action
        ... you take 1 point of damage after completing the act." Below 0 with
        `dying.fights-on`: disabled (the strain is `Engine._disabled_strain`'s), staggered
        unless `deathless.unstaggered` (Deathless Initiate), never dying ("you
        automatically stabilize"), and `FIGHTING_ON` held while it lasts — the state the
        Deathless feats' terms ask, swept with `recovery.hit-points` when healed above 0.
        Owner call: a holder always fights on; the choice is the reason to take the feat
        (feat loop b4-other)."""
        from . import states

        out = []
        # Deathless Initiate: "You are not staggered while using the Diehard feat, but if
        # you take a move and a standard action or a full-round action ... you take 1
        # point of damage" — a whole turn, so neither staggered nor disabled's one-action
        # limit is laid (owner call); the strain is `Engine._disabled_strain`'s, asked of
        # `FIGHTING_ON`.
        if not self.has_state(FIGHTS_UNSTAGGERED):
            if not self.has_state("state.impaired.disabled"):
                self.add_condition(states.DISABLED_KEY, source="Diehard")
                out.append(states.DISABLED_KEY)
            if not self.has_state("state.impaired.staggered"):
                self.add_condition(states.STAGGERED_KEY, source="Diehard")
                out.append(states.STAGGERED_KEY)
        if not self.has_state(FIGHTING_ON):
            self.apply_effect(ActiveEffect(
                name="fighting on below 0", kind="situation", key="fighting-on",
                source="Diehard", origin="rule:diehard",
                tags=(FIGHTING_ON, "recovery.hit-points")))
            out.append("fighting on")             # told (`Engine._STATE_SAID`), law 3
        return out

    def apply_nonlethal_state(self) -> list[str]:
        """Non-lethal damage against its own threshold.

        1e: staggered when it equals your current hit points, unconscious when it passes
        them — and unconscious, not *dying*. Somebody beaten senseless with a sap is not
        bleeding out, and treating the two the same would have the engine roll them a
        stabilisation check every round for a bruise.
        """
        changed = []
        limit = self.nonlethal_threshold
        if self.has_condition("dead"):
            return changed

        if self.nonlethal > limit:
            if not self.has_condition("unconscious"):
                self.add_condition("unconscious", source="non-lethal damage")
                changed.append("unconscious")
            self.remove_condition("staggered")
        elif self.nonlethal == limit and limit > 0:
            if not self.has_condition("staggered"):
                self.add_condition("staggered", source="non-lethal damage")
                changed.append("staggered")
            # Healed back to the line from past it: staggered, and awake. Only the
            # branch below used to lift the knockout, so a character recovering an hour
            # at a time stopped at exactly equal and stayed unconscious — found by the
            # first test that let nonlethal heal by the hour (2026-09-27).
            c = next((x for x in self.conditions if x.key == "unconscious"), None)
            if c is not None and c.source == "non-lethal damage":
                self.remove_condition("unconscious")
        else:
            # Healed back below the line: whichever of the two this caused, it lifts.
            for gone in ("staggered", "unconscious"):
                c = next((x for x in self.conditions if x.key == gone), None)
                if c is not None and c.source == "non-lethal damage":
                    self.remove_condition(gone)
        return changed

    # The hours of complete rest the two conditions take to lift (CRB Appendix 2,
    # Conditions): "After 1 hour of complete rest, an exhausted character becomes
    # fatigued"; "After 8 hours of complete rest, fatigued characters are no longer
    # fatigued."
    EXHAUSTION_REST_HOURS = 1
    FATIGUE_REST_HOURS = 8

    def rest(self, kind: str = "night", slept: int | None = None) -> dict:
        """Natural healing (CRB p.191).

        "With a full night's rest (8 hours of sleep or more), you recover 1 hit point per
        character level... If you undergo complete bed rest for an entire day and night,
        you recover twice your character level in hit points."

        `slept` is the hours actually slept, when the night ran longer than the book's
        eight (a sleep to the dawn): healing is per night whatever its length, but fatigue
        and exhaustion lift by the hour (`EXHAUSTION_REST_HOURS`, `FATIGUE_REST_HOURS`).

        Nobody heals from below zero by sleeping it off — a dying character needs
        stabilising first, which is `bleed_out`'s business, not this one.
        """
        if kind not in ("night", "bed rest"):
            raise ValueError(f"rest must be a night or bed rest, not {kind!r}")
        if self.has_condition("dead"):
            return {"healed": 0, "hours": 0, "woke": False, "note": "the dead do not rest"}

        per_level = 2 if kind == "bed rest" else 1
        # Long-term care (Heal, CRB): "the patient recovers hit points ... at twice the
        # normal rate" — the healer's made check, laid as `care.long-term` by
        # `skilluses.long_term_care` and spent by the rest it doubles.
        if self.has_state("care.long-term"):
            per_level *= 2
            self.remove_effects(source="rule:long-term-care")
        # Attuned to the Wild (ARG, feat loop b4-other): "While you are in your selected
        # terrain type, your natural healing rate (the amount of hit points and ability
        # damage you heal from a full night's rest) doubles" — a term of 1 is one more
        # rate's worth (doubled), stacking by type as every term does; the feat taken
        # twice is two terrains, never two terms at once ("Its effects do not stack").
        per_level *= 1 + max(0, sum(m.value for m in stack(
            self._buff_mods("combat_mod", "natural_healing"))))
        hours = 24 if kind == "bed rest" else 8
        slept = max(hours, int(slept)) if slept is not None else hours

        before = self.hp
        # Below zero you are not resting, you are bleeding. Healing starts from 0 so a
        # night's sleep cannot carry someone from -6 to a comfortable 4.
        floor = max(self.hp, 0)
        from .states import CONSTRUCT

        # A construct "cannot heal damage on its own" (Bestiary, Construct type): it is
        # mended (rules/repair.py) or made whole, never slept back. Measured 2026-11-22:
        # a homunculus at 3 of 11 rose to 4 after a night, and a broken one at -5 to 1.
        if not self.has_state(CONSTRUCT):
            self.hp = min(self.hp_max, floor + per_level * max(1, self.level))
            # Fast Healer (APG): "When you regain hit points by resting ... you recover
            # additional hit points equal to half your Constitution modifier (minimum +1)".
            if self.hp > floor:
                self.hp = min(self.hp_max, self.hp + self.healing_extra())

        # You stand up in the morning. Waking still prone, shaken and entangled from a
        # fight the night before is the sort of stale state that quietly poisons every
        # roll for the rest of the campaign.
        self.clear_states("recovery.rest")
        # What lasts "for that day" and is "lost" at the next rest (Raging Deathblow's
        # extra rounds, feat loop b3): an effect of any kind carrying this tag.
        self.remove_effects(match=lambda e: UNTIL_REST in e.tags)
        # A night's sleep is what fatigue is for, by the hour (CRB Appendix 2): an hour
        # turns exhaustion into fatigue, and eight more lift the fatigue. Except the fatigue
        # thirst and hunger leave: "Characters who have taken nonlethal damage from lack of
        # food or water are fatigued" (CRB p.444) for as long as that damage is held, and
        # the owner ruled it stays until they drink or eat (2026-10-05). A night's sleep
        # cleared it while the thirst damage it came with still stood.
        #
        # Every night used to count as eight hours here, so exhaustion only ever became
        # fatigue. Measured on the owner's 0.2.21 report (2026-10-27): exhausted by 21
        # hours at the herb bench, Ansel slept fifteen hours in his bedroll and woke
        # "fatigued (slept off exhaustion)"; every beat after said "your limbs heavy and
        # your movements sluggish", and nothing on the page said why.
        fatigue = {"lifted": [], "left": "", "why": ""}
        held = self.withheld_nonlethal()
        # Asked of the vocabulary (`state.impaired.*`), so a homebrew fatigue that tags
        # itself so is lifted by the same hours.
        exhausted, fatigued = "state.impaired.exhausted", "state.impaired.fatigued"
        if self.has_state(exhausted):
            self.clear_states(exhausted)
            fatigue["lifted"].append("exhausted")
            if slept - self.EXHAUSTION_REST_HOURS >= self.FATIGUE_REST_HOURS and not held:
                self.clear_states(fatigued)
                fatigue["lifted"].append("fatigued")
            elif not self.has_state(fatigued):
                self.add_condition("fatigued", source="slept off exhaustion")
            if fatigue["lifted"] == ["exhausted"]:
                fatigue["left"] = "fatigued"
                fatigue["why"] = "need" if held else "short"
        elif self.has_state(fatigued):
            if not held:
                self.clear_states(fatigued)
                fatigue["lifted"].append("fatigued")
            else:
                fatigue["left"], fatigue["why"] = "fatigued", "need"
        if fatigue["why"] == "need":
            fatigue["needs"] = sorted(held)

        # "Ability damage returns at a rate of 1 point per day, or 2 points per day of
        # complete bed rest, for each affected ability score." Per ability, not shared
        # between them — a poison that hit both Strength and Constitution heals both at
        # the same rate rather than taking twice as long.
        # "You heal non-lethal damage at the rate of 1 hit point per hour per character
        # level" — eight hours clears anything a level 1 character could still be standing
        # under, so a night wipes it rather than pretending to count. All of it but what a
        # need is holding (CRB p.444): a night is not a drink, and wiping it here was the
        # one heal path that did not pass through `heal_nonlethal`'s floor.
        held = sum(self.withheld_nonlethal().values())
        nonlethal_gone = max(0, self.nonlethal - held)
        self.nonlethal -= nonlethal_gone
        # Back on their feet by the one rule every healing door asks (`after_healing`),
        # after the night's non-lethal has healed, so what is still holding them down is
        # only what thirst or hunger withholds (CRB p.444) and not last night's bruises.
        woke = bool(self.after_healing(self.hp - before)[0])
        # A night is what the awake clock is measured against, so a night resets it.
        from . import survival

        survival.sleep(self, hours)
        # The preparation is NOT wiped. It was (`self.prepared = {}`), to stop a wizard
        # keeping spells already cast — but `_op_cast` has spent the prepared copy with the
        # slot since item 25, so all the wipe still did was destroy what 1e keeps: "the
        # ones that he already had prepared from the previous day and has not yet used"
        # (CRB magic chapter). Measured 2026-09-28 (item 21.4): every prepared caster
        # woke with nothing. What is left stays; `casting.ensure_prepared` refills the
        # rest from the player's last loadout (`Engine._op_rest`).

        restored = {}
        for ab in list(self.ability_damage):
            back = self.heal_ability(ab, per_level)
            if back:
                restored[ab] = back

        return {"healed": self.hp - before, "hours": hours, "woke": woke,
                "per_level": per_level, "kind": kind, "ability": restored,
                "nonlethal_healed": nonlethal_gone,
                "nonlethal_withheld": self.withheld_nonlethal(),
                "slept": slept, "fatigue": fatigue}

    def settle_level(self, dice=None) -> dict | None:
        """The level the experience has earned, taken in a sleep (`leveling.level_up`), or
        None when none is owed. Any eight hours' sleep settles it, the night that heals or
        not: playtest 2026-11-17b #2, a second sleep inside the day refused the healing
        and the level with it, and nothing said when it would come."""
        from . import leveling as leveling_mod
        from . import xp as xp_mod

        if not self.is_pc or not xp_mod.ready_to_level(self):
            return None
        return leveling_mod.level_up(self, dice=dice)

    def sleep_through(self, kind: str = "night", dice=None, slept: int | None = None) -> dict:
        """Everything a full night's sleep gives, through one door.

        `rest` is the body's half — natural healing, the night's conditions, the awake
        clock. A night gives more than the body: the level the experience has earned
        settles ("once i have enough Exp sleeping should initiate the leveling process"),
        the daily pools and spell slots refill (`refresh_pools("rest.night")`), and a
        prepared caster's empty slots fill from the last loadout (item 21.4). Those three
        lived inline in `Engine._op_rest`, so the one other way to sleep a night through —
        dropping asleep where you stand after the third failed save against sleep
        (`survival._wake`) — called `rest` alone and woke with yesterday's slots spent. The
        owner, 2026-10-05: "yes if you collapse for 8 hours" gets the full benefit.
        Both now come here, so a night cannot mean two different things again.

        Only for a night slept THROUGH. A broken night (`Engine._broken_night`) or a
        collapse cut short calls neither — 1e gives all of this to "a full night's rest
        (8 hours of sleep or more)".
        """
        from . import casting

        # Before the rest itself, so the new hit die is part of the night's recovery.
        levelled = self.settle_level(dice) if kind == "night" else None
        result = self.rest(kind, slept)
        refilled = self.refresh_pools("rest.night", dice)
        prepared = ""
        if casting.is_caster(self):
            got = casting.ensure_prepared(self, reason="rest")
            prepared = casting.prepared_said(self, got)
        said = self._meditate() if kind == "night" else ""
        prepared = f"{prepared} {said}".strip()
        return dict(result, levelled=levelled, refilled=refilled, prepared=prepared)

    def _meditate(self) -> str:
        """Meditation Master's hour (F&P): "When you meditate for at least 1 hour after
        getting at least 8 hours of rest" — taken at the end of every full night by a
        holder of the `meditation.master` tag, the way the owner's Q40 folded a wizard's
        hour of study into the night (the night already runs to dawn). It lays
        `MEDITATED` for the "next 24 hours" the meditation feats ask (`while`, `bearer.
        state`); the +1 itself is the luck pool the night refilled, so "once used ... not
        again until after you meditate again after another 8 hours of rest" (feat loop
        b4-other). Combat Meditation's full-round version is lane b4-maneuver's."""
        if not self.has_state(MEDITATES):
            return ""
        self.apply_effect(ActiveEffect(
            name="meditated", kind="buff", key="meditated", source="Meditation Master",
            origin="feat:meditation-master", duration="rounds", rounds_left=14400,
            tags=(MEDITATED,)))
        return f"{self.name} meditates for an hour at dawn."

    def bleed_out(self, dice) -> dict | None:
        """One round of dying: try to stabilise, and lose a hit point only on a failure.

        CRB (Combat, Injury and Death): "the character must make a DC 10 Constitution
        check to become stable. The character takes a penalty on this roll equal to his
        negative hit point total ... A natural 20 on this check is an automatic success.
        If the character fails this check, he loses 1 hit point."

        The point came off FIRST until 2026-11-08 (ponytail audit #3), so a made check
        still cost it — a 21 against DC 11 at -1 left the character stable at -2 — and a
        body one rung above the floor died with no roll at all, a forced 20 included.
        """
        if not self.has_condition("dying") or self.has_condition("dead"):
            return None
        # A construct saved "dying" before 2026-10-01 is broken (the owner's house rule),
        # not bleeding: it loses no "hit point of blood" and rolls no Constitution it does
        # not have.
        if self.settle_broken():
            return {"ref": self.ref, "outcome": "broken", "hp": self.hp}
        # Diehard (CRB): "When your hit point total is below 0, but you are not dead, you
        # automatically stabilize. You do not need to make a Constitution check each
        # round to avoid losing additional hit points." Asked of the vocabulary — the
        # feat document's `dying.stabilises` tag (`standing_tags`) — so a homebrew trait
        # or an orc's ferocity-like gift is a document line, not a branch here.
        if self.has_state(DYING_STABILISES):
            self.stabilise("stabilised on its own")
            return {"ref": self.ref, "outcome": "stable", "hp": self.hp,
                    "automatic": True}

        dc = 10 + abs(self.hp)
        # Through the ability-check funnel since 2026-10-09: a sickened body's "-2 on
        # ability checks" reaches the check that keeps it alive. The natural 20 is read
        # off the face here and not through `dice.d20_succeeds`, which owns saves and
        # attacks: this is an ability check, and the stabilise rule grants its 20 alone
        # — a natural 1 here is only a low roll.
        #
        # "Characters taking continuous damage, such as from an acid arrow or a bleed
        # effect, automatically fail all Constitution checks made to stabilize" (CRB,
        # Injury and Death). No die is rolled, so not even a natural 20 saves them: the
        # wound has to be stopped first (a Heal check, a cure, the fire put out).
        continuous = self.taking_continuous_damage()
        roll = None if continuous else dice.d20(self.ability_check_modifiers(
                                                    "con", {"against": "stabilize"}),
                                                label=f"{self.name} stabilise",
                                                visibility="hidden")
        if roll is not None and (roll.natural == 20 or roll.total >= dc):
            self.stabilise("stabilised")
            return {"ref": self.ref, "outcome": "stable", "hp": self.hp,
                    "roll": roll.total, "dc": dc}
        said = {"roll": roll.total if roll is not None else None, "dc": dc,
                **({"continuous": True} if continuous else {})}
        if self.hp > self.death_floor():
            self.hp -= 1
        if self.hp <= self.death_floor():
            self.apply_hp_state()
            return {"ref": self.ref, "outcome": "dead", "hp": self.hp, **said}
        return {"ref": self.ref, "outcome": "dying", "hp": self.hp, **said}

    def come_round(self, dice, hours: int) -> str:
        """A stable body's hours unconscious: "every hour to regain consciousness", a DC
        10 Constitution check with the negative hit points as a penalty, a natural 20
        succeeding; left without help, "every failed Constitution check to regain
        consciousness results in the loss of 1 hit point" (CRB p.190, Stable Characters
        and Recovery). Returns "woke", "mended" (off the hit-point track but still out on
        non-lethal), "dead" or "".

        Waking lands on 1 hit point, the floor `play/downed.py` already gives the player:
        the engine has no rung for "stable and conscious at negative hit points" (stable
        carries `state.unable`), and the player's own wake-up is the house's answer to
        that. Before this nothing woke a stable creature but the player: playtest
        2026-11-15 #50, a merchant stable at -2 was still out cold an hour later, and
        would have lain there for the rest of the campaign.
        """
        for _ in range(max(0, int(hours))):
            if not self.has_state("state.down.stable") or self.is_dead or self.hp >= 0:
                return ""
            dc = 10 + abs(self.hp)
            roll = dice.d20(self.ability_check_modifiers("con"),
                            label=f"{self.name} regain consciousness", visibility="hidden")
            if roll.natural == 20 or roll.total >= dc:
                self.hp = 1
                self.clear_states("recovery.hit-points")
                self.apply_hp_state()
                # Past the wounds, but non-lethal over 1 hit point still keeps them out
                # (CRB p.191) until the hours heal it: live, the merchant was told
                # "comes round" on 1 hp under 4 non-lethal, and the prose stood him up.
                return "mended" if self.has_state("state.down") else "woke"
            self.hp -= 1
            if self.hp <= self.death_floor():
                self.apply_hp_state()
                return "dead"
        return ""

    def taking_continuous_damage(self) -> bool:
        """Whether something is still hurting this body every round — the CRB's
        "continuous damage, such as from an acid arrow or a bleed effect", which fails
        every stabilise check (`bleed_out`).

        A bleed is asked through `running_bleeds` (the one bleed rule); anything else is
        an effect whose periodic work deals damage by the round — a clinging fire
        (`state.burning`), heat metal's curve, a homebrew acid — read off the executor's
        own vocabulary (`damage` / `schedule`), never a condition's name. A burn with no
        firings left (`times_left` 0) is not hurting anybody.
        """
        if self.running_bleeds():
            return True
        for e in self.effects:
            for p in e.periodic or ():
                if str(p.get("per") or "round").lower() != "round":
                    continue
                if "times_left" in p and int(p.get("times_left") or 0) <= 0:
                    continue
                if isinstance(p.get("schedule"), list) and p["schedule"]:
                    return True
                if "damage" in p and _mean_amount(p.get("damage")) > 0:
                    return True
        return False

    def stabilise(self, source: str) -> bool:
        """Dying becomes stable: the one writer of that rung. False when not dying.

        Four doors reach it — the patient's own Constitution check (`bleed_out`), first
        aid's DC 15 Heal (`firstaid.settle`), any healing that leaves them negative
        (`after_healing`) and the off-screen resolution, which is `bleed_out` again — and
        two of them wrote the pair of lines themselves until 2026-11-08.
        """
        if not self.has_state("state.down.dying"):
            return False
        self.remove_condition("dying")
        self.add_condition("stable", source=source)
        return True

    def after_healing(self, healed: int) -> tuple[list[str], list[str]]:
        """What healing does to the hit-point rungs: (lifted, written).

        CRB (Combat, Injury and Death): "If any sort of healing cures the dying
        character of even 1 point of damage, he becomes stable and stops losing hit
        points"; "Healing that raises the dying character's hit points to 0 makes him
        fully conscious and disabled. Healing that raises his hit points to 1 or more
        makes him fully functional again."

        One helper for every healing door — a cure (`Engine._op_heal`), a shared heal
        (`_op_use_ability`), fast healing (`run_periodic`) and a night's rest. Three of
        them carried their own `hp > 0` until 2026-11-08 (ponytail audit #4): at -5,
        healed by 5, the character lay unconscious, dying AND disabled, and bled again
        next round. None of them stabilised a patient a cure left negative.

        `written` is what the ladder put on afterwards (`disabled` at exactly 0, `stable`
        below it, or the non-lethal knockout the cure could not lift), so the caller's
        tell can say it: law 3 asks for a tell on every application.
        """
        if self.is_dead:
            return [], []
        if self.hp >= 0:
            lifted = self.clear_states("recovery.hit-points")
            if not lifted:
                return [], []
            # The ladder asked again: `disabled` at exactly 0, and the non-lethal still
            # holding them down where a cure could not take it off (CRB p.444).
            again = self.apply_hp_state()
            return [k for k in lifted if k not in again], \
                [k for k in again if k not in lifted]
        if healed > 0 and self.stabilise("healed"):
            return ["dying"], ["stable"]
        return [], []

    def hp_state_records(self) -> list[dict]:
        """`apply_hp_state`, as the condition records a tell is built from.

        The engine's `_hp_state_effects` was the one place that shaped these; the
        periodic executor and an affliction's strike need the same thing and never asked
        (ponytail audit #2: a thug at 1 hit point burnt for 6d6 lay at -21 with no
        condition at all, and a player at -5 could still act).
        """
        return [{"ref": self.ref, "kind": "condition", "condition": c,
                 "from": "hit points"} for c in self.apply_hp_state()]

    # --- serialisation ------------------------------------------------------------------

    def _needs_summary(self) -> list[dict]:
        """Hunger, thirst and rest as the side panel shows them.

        Each need reports where it stands and what going without costs, in the rules'
        own numbers — the consequence text is the same arithmetic `survival.pass_hours`
        runs, said before it happens instead of discovered when it does.
        """
        from . import survival

        out = []
        fed_h = int(self.fed_minutes) // 60
        wat_h = int(self.watered_minutes) // 60
        awake_h = int(self.awake_minutes) // 60

        def entry(key, label, exempt_rule, hours, grace, state_hungry, detail):
            if survival.exempt(self, exempt_rule):
                return {"id": key, "label": label, "state": "no need", "danger": False,
                        "detail": "This character is exempt; no checks are ever made."}
            left = grace - hours
            if left > 0:
                state = f"{left}h of grace left"
                danger = left <= 4
            else:
                state = state_hungry
                danger = True
            return {"id": key, "label": label, "state": state, "danger": danger,
                    "detail": detail}

        out.append(entry(
            "water", "Thirst", survival.NO_WATER, wat_h,
            survival.hours_until_thirsty(self),
            f"parched — a check every hour, DC {survival.thirst_dc(self.thirst_checks)}",
            "After a day plus Con-score hours without water: a Constitution check "
            "every hour, harder each time. Failure deals non-lethal damage and "
            "fatigues; enough of it and you drop."))
        out.append(entry(
            "food", "Hunger", survival.NO_FOOD, fed_h,
            survival.hours_until_hungry(self),
            f"starving — a check every day, DC {survival.hunger_dc(self.hunger_checks)}",
            "After three days without food: a Constitution check each day, harder "
            "each time. Failure deals non-lethal damage and fatigues."))
        out.append(entry(
            "sleep", "Rest", survival.NO_SLEEP, awake_h,
            survival.AWAKE_GRACE_HOURS,
            f"past a day awake — Will save every active hour, "
            f"DC {survival.awake_dc(self.awake_checks)}",
            "Past twenty-four hours awake: a Will save every waking hour, one harder "
            "each time. Failure deals non-lethal damage and fatigues, then exhausts — "
            "and a failure while exhausted drops you asleep where you stand for eight "
            "hours."))
        # What thirst and hunger are holding of the non-lethal (CRB p.444), a row each,
        # only while there is some: the bar above says how much non-lethal there is, and
        # without this nothing says why a night or a potion left part of it where it was.
        acts = {need: verb for need, (_said, verb) in survival.WITHHELD_NEEDS.items()}
        for need, points in self.withheld_nonlethal().items():
            out.append({
                "id": f"{need}-held", "label": f"Held by {need}",
                "state": f"{points} non-lethal — {acts.get(need, 'rest')} to mend it",
                "danger": True, "withheld": points,
                "detail": f"Non-lethal damage from {need} cannot be recovered until you "
                          f"{acts.get(need, 'rest')} — not rest, not a potion, not even "
                          f"magic that restores hit points (Core Rulebook, Starvation "
                          f"and Thirst). Once you {acts.get(need, 'rest')} it heals like "
                          f"any other non-lethal."})
        return out

    def summary(self) -> dict:
        from . import xp as xp_mod

        out = {
            "xp": {"have": int(self.xp),
                   "next": xp_mod.total_for(min(20, self.level + 1)),
                   "ready": xp_mod.ready_to_level(self)},
            "needs": self._needs_summary(),
            "ref": self.ref,
            "name": self.name,
            "kind": self.kind,
            "hp": self.hp,
            "hp_max": self.hp_max,
            "temp_hp": self.temp_hp,
            "nonlethal": self.nonlethal,
            "nonlethal_threshold": self.nonlethal_threshold,
            "dr": [r.label for r in self.reductions + self.class_reductions()
                   + self.worn_reductions()],
            # A 10 that used to be a 14 is not the same as a 10, and the grid shows only
            # the score. Without this the player sees a number and no reason for it.
            "ability_damage": {a: self.ability_damage.get(a, 0)
                               + self.ability_drain.get(a, 0)
                               for a in ABILITIES
                               if self.ability_damage.get(a) or self.ability_drain.get(a)},
            "gear_damaged": [i.name for i in self.gear.values() if i.hp < i.hp_max],
            "world_classes": _world_class_summary(self),
            # What this character could cast right now. The side panel carried no spell
            # information at all, which is why the combat panel had no Cast button and a
            # spellcaster's whole turn had to be typed at the narrator — casting itself
            # has worked in the engine the whole time.
            "castable": _castable_summary(self),
            "satchel": _satchel_summary(self),
            # Everything crafted, on the side panel rather than only the full sheet:
            # four more crafts now make things, and a forged blade the player cannot
            # see is a blade they cannot wear.
            "stock": [_stock_row(item) for _, item in
                      sorted(self.stock.items(), key=lambda kv: kv[1].name.lower())],
            "worn": [w["name"] for w in self.worn_items()],
            # The side panel is the only sheet most turns ever show, so what the
            # character is carrying and what is in their purse belong on it.
            "carrying": [{"name": n, "count": c} for n, c in sorted(self.goods.items())],
            "purse": dict(self.purse),
            "pools": [{"id": p.id, "current": p.current, "max": p.maximum,
                       "ready": p.ready, "cooldown_left": p.cooldown_left}
                      # Feat loop b7-small: a pool nothing fills (a paladin's extra
                      # channel uses without the feat) is not a line on the panel.
                      for p in self.pools.values() if p.maximum or p.current],
            "ac": self.ac(),
            "speed": self.speed_feet,
            "conditions": [{"key": c.key, "name": c.name, "rounds_left": c.rounds_left}
                           for c in self.conditions],
            "buffs": [{"kind": b.kind, "target": b.target, "amount": b.amount,
                       "source": b.source, "rounds_left": b.rounds_left}
                      for b in self.buffs],
        }
        if self.is_pc:
            out["class"] = f"{self.class_data.get('name', '')} {self.level}".strip()
            out["race"] = self.race
            out["heritage"] = self.heritage
            out["abilities"] = {a: self.ability_score(a) for a in self.abilities}
            out["saves"] = {
                k: sum(m.value for m in self.save_modifiers(k)) for k in SAVES
            }
            out["skills"] = {
                s: sum(m.value for m in self.skill_modifiers(s))
                for s in sorted(self.ranks)
            }
            from . import feats as feats_mod

            out["feats"] = [f if self._feat_target(f)
                            else (feats_mod.document(f) or {}).get("name", f)
                            for f in self.feats]
            out["weapon"] = self.weapon()["name"]
        return out


def _herb_name(iid: str) -> str:
    from . import ingredients as ing_mod

    found = ing_mod.all_ingredients().get(iid)
    return found.name if found else iid.replace("-", " ").title()


def _stock_row(item) -> dict:
    """One crafted jar, with what can be done to it.

    `drinkable` and `throwable` are asked of `rules.consumables` rather than guessed from
    the name, so the button on the sheet and the refusal from the engine cannot disagree:
    a jar that does nothing harmful has nothing to throw, and the sheet should not offer.
    """
    from . import consumables as con

    d = item.as_dict()
    d["poisons"] = [p.as_dict() for p in con.poisons(item.specs, source=item.base)]
    # A maker that stated how its work is used is believed; herbalism's jars state
    # nothing and are asked, which is how they have always been judged. This is the
    # difference between a brewed tea (ask the effects) and a forged breastplate (the
    # smith already said: not drinkable, worn at the armour slot).
    declared = list(getattr(item, "how", []) or [])
    if declared:
        d["drinkable"] = "drink" in declared
        d["throwable"] = "throw" in declared
        d["coatable"] = "coat" in declared
    else:
        d["drinkable"] = con.plan(item, how="drink").ok
        d["throwable"] = con.plan(item, how="throw").ok
        d["coatable"] = con.plan(item, how="coat").ok
    return d


def _terms(mods: list[Modifier]) -> dict:
    return {"total": sum(m.value for m in mods),
            "terms": [m.as_dict() for m in mods]}


def body_slots(actor: Actor) -> dict:
    """Every body slot, in the order it is worn down the figure.

    Empty slots are returned as `None` rather than omitted — the whole point of drawing
    the slots is to show what is *not* filled, so a blank has to be a thing the sheet
    knows about.

    The armour and shield slots read from the character's worn armour rather than from
    the slot store, because those are already tracked and having two places to say what
    someone is wearing is how they end up disagreeing.
    """
    def one(key: str) -> dict:
        spec = SLOTS[key]
        items = list(actor.slot_list(key))
        if key == "armor" and actor.armour != "none":
            items[0] = actor.armour_stats()["name"]
        if key == "shield" and actor.shield != "none":
            items[0] = actor.shield_stats()["name"]
        rules_limit = SLOT_RULES_LIMIT.get(key, 1)
        return {
            "key": key,
            "label": spec["label"],
            "holds": spec["holds"],
            "max": spec["max"],
            "rules_limit": rules_limit,
            "derived": key in ("armor", "shield"),
            "items": [
                {"index": i, "item": it, "empty": it is None,
                 # Slots past the rules limit are recorded but do not stack — a third
                 # ring is worn, not working.
                 "beyond_rules": i >= rules_limit}
                for i, it in enumerate(items)
            ],
        }

    left = [one(k) for k in SLOT_ORDER_LEFT]
    right = [one(k) for k in SLOT_ORDER_RIGHT]
    return {
        "left": left,
        "right": right,
        # Counted from the built slots, not from the store, so the armour and shield
        # filled by the character's own gear are included. Counting the store alone
        # reported "0 slots filled" on a page visibly showing leather armour.
        "filled": sum(1 for s in left + right for it in s["items"] if not it["empty"]),
        "total": sum(len(s["items"]) for s in left + right),
    }


def _crafted_weapons(actor: Actor) -> list[dict]:
    """Every crafted weapon record this creature carries, once each: the worn copy (the
    one `wear` keeps) before the pack's, the way `crafted_record` reads them."""
    from . import forge_items

    out, seen = [], set()
    recs = [r for r in actor.worn.values() if isinstance(r, dict)]
    for item in actor.stock.values():
        rec = forge_items.record_of(item)
        if rec is None and getattr(item, "weapon", None):
            rec = item.as_dict()
        if rec is not None:
            recs.append(rec)
    for rec in recs:
        if not _is_weapon_record(rec):
            continue
        rid = str(rec.get("id") or rec.get("name") or "").strip().lower()
        if rid and rid not in seen:
            seen.add(rid)
            out.append(rec)
    return out


def _thrown_terms(actor: Actor, key: str, w: dict) -> dict:
    """A melee weapon with a range increment (a dagger, a spear, a starknife) is also a
    thrown weapon, and a throw is a RANGED attack: Dexterity to hit, Strength still to
    damage (CRB, Combat: the ranged attack bonus is "Base attack bonus + Dexterity
    modifier + size modifier + range penalty", and "When you hit with a melee or thrown
    weapon, including a sling, add your Strength modifier to the damage result"). The row
    carries the throw's own to-hit so the sheet need not say "thrown to-hit not known"."""
    if w.get("category") != "melee" or not w.get("range_ft"):
        return {}
    return {"thrown_attack": _terms(actor.attack_modifiers(key, thrown=True))}


def full_sheet(actor: Actor) -> dict:
    """Everything on the character, with every number's provenance attached.

    This is the app's whole proposition made literal: not "Stealth +9" but "+1 ranks,
    +3 class skill, +3 Dex, +2 Stealthy". The section names match the Pathfinder Player
    Character Folio, so a player who knows the paper sheet knows where to look.
    """
    # A bench may have rewritten a record under its worn copy since the last op (a
    # Collect): the sheet shows the thing as the pack now holds it (`refresh_worn`).
    actor.refresh_worn()
    cls = actor.class_data
    weapons = actor.weapons or ([actor.equipped] if actor.equipped else ["unarmed"])

    from . import weapons as weapons_mod

    attacks = []
    held_key = weapons_mod.key_for(actor.equipped or "") or (actor.equipped or "").lower()
    # One row a weapon however it was written ("bo staff" from a handover, "bo-staff"
    # from the smith): the canonical key, else the word as it stands.
    for key in dict.fromkeys(weapons_mod.key_for(w) or w.lower() for w in weapons if w):
        if not weapons_mod.has(key):
            continue
        # Ammunition is spent by a launcher and never swung: no attack row. Before
        # 2026-09-30 a quiver was a weapon here, "+20 to hit" with no damage (E3).
        if weapons_mod.is_ammunition(key):
            continue
        w = weapons_mod.get(key)
        families = weapons_mod.ammo_families(key)
        attacks.append({
            "key": key,
            "name": w["name"],
            "equipped": (weapons_mod.key_for(key) or key) == held_key,
            "category": w["category"],
            "hands": w.get("hands", 1),
            "proficient": actor.is_proficient(key),
            "attack": _terms(actor.attack_modifiers(key)),
            "damage": _terms(actor.damage_modifiers(key)),
            # What the sheet prints: a double weapon shows both ends ("1d6/1d6") though
            # a swing rolls the first.
            "damage_dice": str(w.get("damage") or "") if "/" in str(w.get("damage") or "")
                           else actor.damage_dice(key),
            # A launcher, what it fires, and how many of those are carried: "Shortbow —
            # 58 arrows" on the Equipment tab, and the reason a "range not known" is
            # said only of a real launcher whose range the table lacks.
            "launcher": bool(families),
            "ammo": ({"families": families,
                      "carried": goods.ammo_carried(actor, families)}
                     if families else None),
            "crit": (f"{w['crit_range']}-20" if w["crit_range"] < 20 else "20")
                    + f"/x{w['crit_mult']}",
            "type": w["type"],
            # "P or S" for a dagger, where `type` names only the first.
            "type_text": w.get("type_text") or w["type"],
            "sequence": len(actor.attack_sequence(key, full_attack=True)),
            # Each swing of a full attack at its own bonus, asked of `attack_modifiers`
            # at that iteration rather than counted down in fives by the page: a
            # stat-block creature's printed "+11/+6" and anything that changes the
            # sequence come out right only if the engine is asked each time. The Sheet
            # tab's Combat card writes these out (the table rebuild, stage 2).
            "swings": [sum(m.value for m in actor.attack_modifiers(key, iteration=i))
                       for i in actor.attack_sequence(key, full_attack=True)],
            # The weapon table's own facts for the same row, so the page shows what the
            # engine knows and says "not known" where it holds None (a light crossbow's
            # range and weight are None in the curated table, measured 2026-09-30).
            "range_ft": w.get("range_ft"),
            "light": bool(w.get("light")),
            "finessable": bool(w.get("finessable")),
            "traits": list(w.get("traits") or []),
            "weight_lb": w.get("weight_lb"),
            **_thrown_terms(actor, key, w),
        })

    # A weapon made at a bench (a forged or enchanted record) is a weapon too: its row is
    # computed from the record the same way a swing is (`Actor.weapon` reads the record,
    # `attack_modifiers` its own terms), keyed by the record's id — what `equipped` holds
    # and what the attack op takes. Measured 2026-10-06 (enchanting leftovers): with the
    # Superior Iron Longsword in hand this list held only the rapier and the dagger, so the
    # Combat card had no to-hit for the weapon actually being swung and the Equipment row
    # fell back to its own line.
    for rec in _crafted_weapons(actor):
        rid = str(rec.get("id") or rec.get("name") or "").strip()
        if not rid or rid.lower() in {a["key"] for a in attacks}:
            continue
        try:
            w = actor.weapon(rid)
        except KeyError:
            continue
        if not w.get("crafted_record"):
            continue
        base = str(w.get("crafted_base") or "")
        attacks.append({
            "key": rid.lower(),
            "name": str(rec.get("name") or w.get("name") or rid),
            "crafted": True,
            "base": base,
            "equipped": rid.lower() == held_key or str(rec.get("name") or "").lower()
                        == held_key,
            "category": w.get("category", "melee"),
            "hands": w.get("hands", 1),
            "proficient": actor.is_proficient(rid),
            "attack": _terms(actor.attack_modifiers(rid)),
            "damage": _terms(actor.damage_modifiers(rid)),
            "damage_dice": str(w.get("damage_text") or w.get("damage") or ""),
            "launcher": False,
            "ammo": None,
            "crit": (f"{w['crit_range']}-20" if int(w.get("crit_range") or 20) < 20
                     else "20") + f"/x{int(w.get('crit_mult') or 2)}",
            "type": w.get("type", ""),
            "type_text": w.get("type_text") or w.get("type", ""),
            "sequence": len(actor.attack_sequence(rid, full_attack=True)),
            "swings": [sum(m.value for m in actor.attack_modifiers(rid, iteration=i))
                       for i in actor.attack_sequence(rid, full_attack=True)],
            "range_ft": w.get("range_ft"),
            "light": bool(w.get("light")),
            "finessable": bool(w.get("finessable")),
            "traits": list(w.get("traits") or []),
            "weight_lb": w.get("weight_lb"),
            **_thrown_terms(actor, rid, w),
        })

    skills = []
    for name in sorted(SKILLS):
        ability, trained_only, acp = SKILLS[name]
        rank = actor.ranks.get(name, 0)
        if trained_only and rank == 0 and actor.printed_skill(name) is None:
            # Cannot be attempted at all; listed so the absence is visible, not silent.
            skills.append({"name": name, "ability": ability, "rank": 0,
                           "class_skill": name in actor.class_skills,
                           "trained_only": True, "usable": False,
                           "total": None, "terms": []})
            continue
        t = _terms(actor.skill_modifiers(name))
        skills.append({
            "name": name, "ability": ability, "rank": rank,
            "class_skill": name in actor.class_skills,
            "trained_only": trained_only, "armour_check": acp, "usable": True,
            **t,
        })

    from . import feats as feats_mod

    feats = []
    for f in actor.feats:
        base = Actor._feat_name(f)
        known = None
        target = Actor._feat_target(f)
        # The index carries all 1,474 and the hand-written table carries the sixteen the
        # engine computes with. A feat in the index but not the table used to read
        # "carried as flavour — the engine applies nothing", which is true about the
        # arithmetic and useless to a player trying to remember what the feat does.
        entry = None
        try:
            entry = feats_mod.get(base)
        except KeyError:
            pass
        # Stage 8: the document is what the engine applies; the table's copy is what
        # remains until 8c retires the last name-branches.
        doc = feats_mod.document(f)

        if doc:
            effect = _document_effect_text(doc)
        elif entry and entry.benefit:
            effect = entry.benefit
        else:
            effect = "carried as flavour — the engine applies nothing"

        name = (doc or known or {}).get("name") or (entry.name if entry else f)
        feats.append({
            "name": name + (f" ({target})" if target else ""),
            "applied": doc is not None or known is not None,
            "known": entry is not None,
            "id": entry.id if entry else "",
            "types": entry.types if entry else [],
            "source": entry.source if entry else "",
            "prerequisites": entry.prerequisites_text if entry else "",
            "effect": effect,
        })

    maneuvers = []
    for key, m in sorted(MANEUVERS.items()):
        maneuvers.append({
            "name": m["name"],
            "cmb": _terms(actor.cmb_modifiers(key)),
            # The player's own sheet, so the player is "you" and the other is "the
            # target"; the same template names both people in a tell.
            "effect": maneuver_text(m["effect"], "you", "the target", you="actor",
                                    **m.get("sheet", {})),
            "size_limit": m.get("size_limit"),
            # Straight off the manoeuvre table. `provokes` is the table's word; the
            # attack of opportunity it draws from the target is rolled by
            # `reactions.provoked_by_maneuver`, which a feat's unprovoking tag stops.
            "key": key,
            "provokes": bool(m.get("provokes")),
            "two_hands": bool(m.get("needs_two_hands")),
        })

    armour = actor.armour_stats()
    shield = actor.shield_stats()

    # Every named thing the sheet might show, with its text, for the click-popover.
    # The feats' computed effect lines are merged on top of the static glossary, because
    # the sheet derives some of those ("+1 AC" for Dodge) from mechanics rather than
    # carrying prose for them.
    from . import glossary as glossary_mod

    glossary = glossary_mod.build(actor)

    # What each skill does in this game, for the hover on a skill's name on the Skills
    # card and the level-up rank picker (`rules/skillhelp.py`). Help text, never a gate.
    try:
        from . import skillhelp

        skill_help = skillhelp.for_page()
    except Exception:      # noqa: BLE001 - a broken help file costs the hover only
        skill_help = {"general": "", "skills": {}}

    return {
        "glossary": glossary,
        "skill_help": skill_help,
        "identity": {
            "name": actor.name,
            "class": f"{cls.get('name', '')} {actor.level}".strip(),
            "race": actor.race,
            "heritage": actor.heritage,
            "pronouns": actor.pronouns,
            "gender": actor.gender,
            "size": actor.size,
            "world_people_id": actor.world_people_id,
            "world_entity_id": actor.world_entity_id,
        },
        # What the class actually grants at this level, read from the class data rather
        # than from the class *name*. The header said "Blood Bending 1" and nothing on
        # the sheet said what a Blood Bender could do.
        "class_features": _class_features(actor),
        # The whole twenty-level table, reached rows and unreached alike, because the
        # point of showing a class is deciding what to build towards. Plus the paths
        # this class offers and the ones this character follows.
        "progression": _progression(actor),
        # What the race gives you. The tab is called "Feats & Traits" and listed only
        # feats: a half-orc's darkvision and ferocity were nowhere on the sheet, so the
        # one place a player checks what their character can do was silent about half
        # of it.
        "traits": _racial_traits(actor),
        # How this body moves, senses and fights, off the race document: a Korvu's
        # fly speed and blindsense, an eidolon-built race's claws. Shown beside the
        # traits so what the tags grant is on the one page a player checks.
        "body": _race_body(actor),
        "abilities": [
            {"key": a, "name": ABILITY_NAMES[a], "score": actor.ability_score(a),
             "modifier": actor.ability_mod(a),
             "base": actor.abilities.get(a, 10),
             # Shown apart, because a 10 that used to be a 14 is not the same as a 10.
             "damage": actor.ability_damage.get(a, 0),
             "drain": actor.ability_drain.get(a, 0)}
            for a in ABILITIES
        ],
        "defense": {
            "hp": {"current": actor.hp, "max": actor.hp_max,
                   # Stage 8: the maximum itemised, so a feat names itself here the
                   # way a ring does among the AC terms.
                   "max_terms": _terms(actor.hp_max_modifiers()),
                   "temp": actor.temp_hp, "temp_source": actor.temp_hp_source,
                   # The threshold travels with the number, because the number alone says
                   # nothing: 12 non-lethal is nothing at 40 hit points and is a knockout
                   # at 11, and a Blood Bender's line moves as their wards go up and down.
                   "nonlethal": actor.nonlethal,
                   "nonlethal_threshold": actor.nonlethal_threshold},
            "speed": {"base": actor.speed, "current": actor.speed_feet},
            "compulsions": [c.as_dict() for c in actor.compulsions],
            "dr": [{"label": r.label, "amount": r.amount, "bypass": r.bypass,
                    "source": r.source}
                   # The class's own DR beside the innate and the applied: a barbarian's
                   # 4/— at 16th is on her sheet, not only in the damage path. And what is
                   # worn (`worn_reductions`): adamantine armour's, a werewolf-pelt suit's.
                   for r in actor.reductions + actor.class_reductions()
                   + actor.worn_reductions()],
            # Energy resistance by energy, the number `take_damage` will subtract (the best
            # of the stat block's, the race's and everything worn). Measured 2026-10-08
            # (leather lane B, live): a winter-wolf cloak's cold resistance 2 reached the
            # damage path and was on no page at all — the sheet listed no resistances.
            "resistances": [{"type": e, "amount": actor.resistance(e)}
                            for e in ENERGY_DAMAGE if actor.resistance(e)],
            "temp_pools": [{"amount": p.amount, "source": p.source,
                            "rounds_left": p.rounds_left} for p in actor.temp_pools],
            # Everything carried that is not a weapon, a herb or a jar: whatever the
            # fiction has handed over. Named, counted, and honest about which of them
            # the engine has rules for — see rules/goods.py.
            "carrying": [{"name": name, "count": n,
                          "line": goods.describe(name, n),
                          "known": goods.known_item(name) is not None}
                         for name, n in sorted(actor.goods.items())],
            # The jars. `goods` is only the things the fiction handed over, so thirty
            # crafted tinctures sat in `stock`, visible on the crafting bench and nowhere
            # on the character sheet — "my crafted tinctures don't appear in my inventory".
            # They are the most usable thing the character owns and they were the one
            # thing the Inventory tab did not list.
            "stock": [_stock_row(item) for _, item in
                      sorted(actor.stock.items(), key=lambda kv: kv[1].name.lower())],
            # And the raw material, which is not usable but is carried and does spoil.
            "satchel": [{"id": iid, "name": _herb_name(iid), "count": n}
                        for iid, n in sorted(actor.inventory.items()) if n > 0],
            "purse": {"coins": dict(actor.purse),
                      "copper": goods.in_copper(actor.purse)},
            # Only gear something has happened to. An undamaged sword has no record.
            "gear": [{"name": i.name, "material": i.material, "hardness": i.hardness,
                      "hp": i.hp, "hp_max": i.hp_max,
                      "state": "destroyed" if i.destroyed
                               else "broken" if i.broken else "worn"}
                     for i in actor.gear.values() if i.hp < i.hp_max],
            "ac": _terms(actor.ac_modifiers("melee")),
            "ac_flat_footed": _terms(actor.ac_modifiers("melee", flat_footed=True)),
            "ac_touch": _terms(actor.touch_ac_modifiers()),
            "saves": [
                {"key": k, "name": SAVES[k], **_terms(actor.save_modifiers(k))}
                for k in SAVES
            ],
            "cmd": _terms(actor.cmd_modifiers()),
            "cmd_flat_footed": _terms(actor.cmd_modifiers(flat_footed=True)),
            "conditions": [
                {"name": c.name, "rounds_left": c.rounds_left,
                 "note": c.data.get("note", ""), "source": c.source}
                for c in actor.conditions
            ],
        },
        "offense": {
            "bab": actor.bab,
            "initiative": _terms(actor.initiative_modifiers()),
            "cmb": _terms(actor.cmb_modifiers()),
            "attacks": attacks,
            "maneuvers": maneuvers,
            # Feint is not a manoeuvre here: rules/intents.py files "feint" as a Bluff
            # check, and nothing makes the target lose its Dexterity to AC
            # (rules/classfeatures.py says so). So all the sheet can give is the Bluff
            # it rolls, the skill row's own total, or None where Bluff cannot be tried.
            "feint": next(({"skill": k["name"], "total": k["total"], "usable": k["usable"]}
                           for k in skills if k["name"] == "bluff"),
                          {"skill": "bluff", "total": None, "usable": False}),
        },
        "skills": skills,
        "feats": feats,
        "equipment": {
            "armour": {"name": armour["name"], "ac": armour["ac"],
                       "max_dex": armour["max_dex"], "acp": armour["acp"]},
            "shield": {"name": shield["name"], "ac": shield["ac"], "acp": shield["acp"]},
            "armour_check_penalty": actor.armour_check_penalty,
            "weapons": [weapons_mod.get(w)["name"] for w in weapons
                        if w and weapons_mod.has(w)],
            "slots": body_slots(actor),
        },
        "background": {
            "heritage": actor.heritage,
            "notes": actor.notes.strip(),
            # The past chosen in the forge, and the sentences this world filled into it.
            # Read off the document rather than stored, for the same reason the skill
            # bonus is: a background edited on the bench must not leave every character
            # who has it showing the old words.
            "past": _background_sheet(actor),
        },
        # None rather than an empty structure for a fighter, so the page can tell "does
        # not cast" from "casts nothing today" — they look identical and are not.
        "spells": _spell_sheet(actor),
        # The Deeds card (rules/deeds.py `summary`): the number, its word, and the newest
        # rows it is the sum of. Shown, and read by nothing else (docs/deeds-plan.md §8.5).
        "deeds": _deeds_sheet(actor),
    }


def _deeds_sheet(actor: Actor) -> dict:
    from . import deeds as deeds_mod

    return deeds_mod.summary(actor)


def _background_sheet(actor: Actor) -> dict | None:
    """What the sheet shows about where this character was before turn one.

    None rather than an empty dict for somebody who chose no past, so the pane can tell
    "came from nowhere in particular" — a real answer in the forge — from "has a
    background whose document has gone missing", which is a fault.

    The ties are the half worth showing. The two skill points are already itemised with
    every other modifier; the sentences are the only place a player can read back the
    name of the person their character used to work for, and until this they existed
    only in the opening paragraph and in the model's brief.
    """
    if not actor.background:
        return None

    from . import backgrounds as backgrounds_mod

    doc = backgrounds_mod.get(actor.background) or {}
    return {
        "id": actor.background,
        "name": doc.get("name") or actor.background,
        "summary": doc.get("summary", ""),
        "line": backgrounds_mod.line(doc) if doc else "",
        "ties": backgrounds_mod.remembered(actor),
        # A character made before the campaign began has chosen a past that nothing has
        # filled yet. The pane says so rather than showing an empty list.
        "bound": bool(backgrounds_mod.remembered(actor)),
    }


def _spell_sheet(actor: Actor) -> dict | None:
    """The spellcasting half of the sheet, or None for everybody who does not cast."""
    from . import casting, domains as domains_mod, metamagic, spells as spells_mod

    if not casting.is_caster(actor):
        return None
    data = casting.caster_data(actor)

    def entry(spell_id: str) -> dict:
        # A copy prepared with metamagic ("fireball+empower-spell") is its own row, at
        # the slot level it fills, named with what was applied (rules/metamagic.py).
        base, meta = casting.split_metamagic_key(spell_id)
        try:
            spell = spells_mod.get(base)
        except KeyError:
            # A book naming a spell this build does not ship is worth showing as a gap
            # rather than dropping: a silently shorter list is not a thing anyone notices.
            return {"id": spell_id, "name": spell_id, "missing": True}
        return {"id": spell_id, "name": metamagic.named(spell.name, meta),
                "line": spell.line,
                "level": casting._level(actor, spell_id) if meta
                else casting.spell_level_for(actor, spell),
                "school": spell.school, "range": spell.range,
                "duration": spell.duration, "save": spell.saving_throw,
                "components": spell.components,
                "prepared": casting.prepared_count(actor, spell_id),
                **({"metamagic": meta} if meta else {}),
                **({"choice": choice} if (choice := _cast_choice(spell)) else {})}

    known = sorted(
        (entry(sid) for sid in _reachable_spells(actor, data)),
        key=lambda e: (e.get("level") if e.get("level") is not None else 99,
                       e["name"]),
    )
    return {
        "ability": data.get("ability", ""),
        "kind": data.get("kind", ""),
        "list": data.get("list", ""),
        "caster_level": casting.caster_level(actor),
        "highest": casting.highest_spell_level(actor),
        "note": data.get("note", ""),
        # The metamagic feats this caster holds (rules/metamagic.py), for the tab's
        # "prepare with" / "cast with" choices; the engine checks each at the door.
        # A stepped feat (Heighten, Reach: rules/metamagic.py) is one choice per step,
        # "heighten-spell-2" named "Heighten Spell (+2)".
        "metamagic": [{"id": fid if n == 1 else f"{fid}-{n}",
                       "name": doc["name"] + (f" (+{n})" if doc["metamagic"].get("steps")
                                              else ""),
                       "levels": int(doc["metamagic"]["levels"]) * n}
                      for fid, doc in sorted(metamagic.held(actor).items())
                      for n in range(1, int(doc["metamagic"].get("steps") or 1) + 1)],
        # `held`, `open` and `blocked` are the room rule's own answers (casting.open_slots,
        # casting.prepare_refusal), so the Spells tab draws spent / ready / open sockets
        # and disables Prepare with the endpoint's sentence rather than re-deriving the
        # rule in JavaScript. Measured 2026-09-29: the tab read "1 of 2 left" beside two
        # prepared spells because nothing told it a spent slot is not an open one.
        "slots": [{"level": lvl, "max": total,
                   "left": casting.slots_left(actor, lvl),
                   "dc": casting.save_dc(actor, lvl),
                   **({"held": casting.held_at(actor, lvl),
                       "open": casting.open_slots(actor, lvl),
                       "blocked": casting.prepare_refusal(actor, lvl)}
                      if data.get("kind") == "prepared" else {})}
                  for lvl, total in sorted(casting.slots_for(actor).items())],
        # The two a cleric took, and the extra slot each spell level gets because of them:
        # "one domain spell slot for each level of cleric spell she can cast" (item 27).
        # Shown as its own row rather than added into the count, because only a domain
        # spell may go in it.
        "domains": [{"name": name,
                     "spells": [{"id": sid, "level": lvl}
                                for lvl in sorted(casting.slots_for(actor))
                                for sid in domains_mod.spells_of(name, lvl)]}
                    for name in domains_mod.of(actor)],
        "domain_slots": [{"level": lvl, "max": n} for lvl, n
                         in sorted(casting.domain_slots_for(actor).items())],
        # The domain and specialist slots as the tab prepares into them: each level's
        # slot, what it holds, what may go in it, and the refusal sentence when nothing
        # can (`casting.special_slot_rows`); the specialist's school and opposition; a
        # bloodline's spells known; the spell exchanges a sorcerer or bard has open.
        "special_slots": casting.special_slot_rows(actor),
        "school": {"specialist": casting.specialist_school(actor),
                   "opposition": sorted(casting.opposition_schools(actor))},
        "granted": [{"id": sid, "level": lvl,
                     "name": spells_mod.all_spells()[sid].name}
                    for sid, lvl in sorted(casting.granted_known(actor).items(),
                                           key=lambda p: (p[1], p[0]))
                    if sid in spells_mod.all_spells()],
        "swaps": casting.swaps(actor),
        "known": known,
        # And everything they may CHOOSE from, which for a list-caster is not the same
        # thing at all. Reported 2026-09-19: "this spells panel should show a list of all
        # known spells as well" — the panel offered a `+` only on rows already in the book,
        # so a cleric saw a wizard's empty-book message for the life of the character
        # (item 26). Grouped by spell level and capped per level, because a cleric's
        # castable part is 179 spells: the page folds it and searches it rather than
        # printing all of it, and `total` is what the fold says it is hiding.
        "choose_from": _choosable(actor),
        # Spells owed for levels gained — a wizard's two a level (`casting.learning`).
        # The summary only; the candidates come from /api/spells/learnable when the
        # picker opens, because at high level they run to hundreds.
        "to_learn": casting.learning(actor),
    }


# How many of a level to send before the page starts saying "and N more". High enough that
# a wizard's whole book and a druid's orisons arrive complete, low enough that the payload
# for a Cleric 1 is a page and not a book.
_CHOOSE_PAGE = 60


def _choosable(actor: Actor) -> list[dict]:
    """Every spell this caster may prepare or learn right now, by level."""
    from . import casting

    out = []
    reach = casting.highest_spell_level(actor)
    for level, spells in casting.known_spells(actor, up_to=reach).items():
        shown = spells[:_CHOOSE_PAGE]
        out.append({
            "level": level,
            "total": len(spells),
            "castable": casting.can_cast_level(actor, level),
            "spells": [{"id": sp.id, "name": sp.name, "school": sp.school,
                        "range": sp.range, "duration": sp.duration,
                        "save": sp.saving_throw,
                        "prepared": casting.prepared_count(actor, sp.id)}
                       for sp in shown],
        })
    return out


def _cast_choice(spell) -> dict | None:
    """The choice a cast of this spell must carry, for the page's picker: which creature
    answers a summons, which energy a ward is against (`Engine._check_cast_choices` asks
    the same two questions at the door). `{"param", "options": [{"id", "name"}]}`."""
    from . import bestiary, summons
    from .tables import ENERGY_DAMAGE

    table = summons.table_spec(spell)
    if table is not None:
        opts = summons.options(table["table"], int(table.get("level") or 1))
        return {"param": "creature", "options": [
            {"id": o["creature"],
             "name": str((bestiary.lookup(o["creature"]) or {}).get("name")
                         or o["creature"]) + ("" if o["count"] == "1" else f" ×{o['count']}")}
            for o in opts]}
    from .engine import _chooses_energy, _energy_options

    energies = (list(ENERGY_DAMAGE) if _chooses_energy(spell.effects)
                else _energy_options(spell.effects))
    if energies:
        return {"param": "energy",
                "options": [{"id": e, "name": e.capitalize()} for e in energies]}
    return None


def _reachable_spells(actor: Actor, data: dict) -> list[str]:
    """What to list. A wizard's book is a handful of ids; a cleric's list is hundreds, so
    for them the sheet shows what is prepared rather than the entire class list."""
    # A copy in a domain or school slot ("domain:fireball") is listed with its slot
    # (`spellcasting.special_slots`), not here as a spell id nothing could find.
    held = [k for k in actor.prepared if ":" not in str(k)]
    if data.get("prepare_from") == "spellbook":
        return list(dict.fromkeys(list(actor.spellbook) + held))
    return held


def _document_effect_text(doc: dict) -> str:
    """What a feat document applies, in the sheet page's words.

    Generated from the document rather than written per feat, so the page cannot say
    "bonus hit points" for a feat that adds none — which is what the hand-written
    text did for Toughness for as long as the table had no reader.
    """
    import re

    from . import effectspec

    bits = []
    for spec in doc.get("modifiers") or ():
        if not isinstance(spec, dict):
            continue
        amount = spec.get("formula") or f"{int(spec.get('amount', 0) or 0):+d}"
        # The ten-rank rung (Alertness, Skill Focus) said the way the book says it, not
        # as the formula: "+2 (+4 at 10 ranks)" rather than "2 + 2 * min(1, ranks // 10)".
        rung = re.fullmatch(r"\s*(\d+)\s*\+\s*(\d+)\s*\*\s*min\(\s*1\s*,\s*ranks\s*//\s*10"
                            r"\s*\)\s*", str(spec.get("formula") or ""))
        if rung:
            low = int(rung.group(1))
            amount = f"+{low} (+{low + int(rung.group(2))} at 10 ranks)"
        target = str(spec.get("target", ""))
        if target == "$target":
            target = str(doc.get("target") or "the chosen skill")
        vocab = {"combat_mod": "combat_target", "save_mod": "save"}.get(
            str(spec.get("type") or ""))
        what = (effectspec._vocab_name(vocab, target).lower() if vocab
                else target.replace("_", " "))
        # The funnel targets a class document reads (`classbuilder._feat_funnel_targets`).
        if target.startswith("pool."):
            what = f"{target[5:]} a day"
        elif target.endswith(".dc"):
            what = f"{target.split('.')[0]} save DC"
        if spec.get("type") == "save_mod":
            what += " saves"
        typed = str(spec.get("bonus_type") or "")
        typed = f" ({typed})" if typed and typed != "untyped" else ""
        clauses = []
        for k, v in (spec.get("when") or {}).items():
            if k == "against":
                clauses.append(f"against {v}")
            elif k == "casting":
                clauses.append("casting " + ("while " if v != "defensively" else "") + str(v))
            else:
                clauses.append(f"{k} {v}")
        waits = " — when " + ", ".join(clauses) if clauses else ""
        bits.append(f"{amount} {what}{typed}{waits}")
    for tag in doc.get("tags") or ():
        bits.append(f"grants {tag}")
    for name, formula in (doc.get("budget") or {}).items():
        bits.append(f"{name.replace('_', ' ')}: {formula}")
    if doc.get("attack_ability"):
        bits.append(f"{str(doc['attack_ability'].get('use', '')).title()} in place of "
                    f"Str on attack rolls")
    if doc.get("cmb_ability"):
        bits.append(f"{str(doc['cmb_ability'].get('use', '')).title()} in place of "
                    f"Str on combat maneuver checks")
    text = "; ".join(bits) or "no mechanical effect recorded"
    if doc.get("not_yet"):
        text += ". Not yet: " + "; ".join(str(x) for x in doc["not_yet"])
    return text


# --- crafted records, read by the sheet (docs/blacksmithing-contracts.md §5) -----------

def _is_gear_record(rec) -> bool:
    """A record somebody wields or wears as gear: forged, or an old one naming its base."""
    from . import forge_items

    return isinstance(rec, dict) and (forge_items.is_forged(rec) or bool(rec.get("weapon"))
                                      or bool(rec.get("armour")))


def _is_weapon_record(rec) -> bool:
    """A weapon's record — whose modifiers belong to its own swing (`_standing_mods`)."""
    from . import forge_items

    if not isinstance(rec, dict):
        return False
    if forge_items.is_forged(rec):
        return rec.get("gear") == "weapon"
    return bool(rec.get("weapon"))


def _record_specs(rec: dict) -> list[dict]:
    """What a crafted record adds to a roll: a forged one's build (its magic layer merged
    in by `forge_items.build`), an unforged one's flat specs and its layer
    (`magic_layer.record_specs`, enchanting contracts §3.4: a ring has no build)."""
    from . import forge_items, magic_layer

    if forge_items.is_forged(rec):
        return forge_items.standing_specs(built(rec))
    out = [dict(s) for s in rec.get("specs") or () if isinstance(s, dict)]
    if magic_layer.has_layer(rec):
        # `magic_layer.record_specs`'s own sum, with the layer memoised for the moment.
        out += [dict(s) for s in layered(rec)["specs"]]
    return out


def effectspec_property_tag(pid) -> str:
    """`property.<id>` for a bound property, by its canonical id (an old `mi-*` alias
    answers as the property it became)."""
    from . import effectspec

    prop = effectspec.property(str(pid))
    return effectspec.property_tag(prop["id"] if prop else str(pid))


def _raised_specs(rec: dict, ctx: dict | None) -> list[dict]:
    """A weapon record's specs for THIS swing, with bane's raise applied.

    Bane (CRB): "against a designated foe, the weapon's enhancement bonus is +2 better
    than its actual bonus". Lane A measured why it cannot ride as a second enhancement
    term: `dice.stack` keeps the better of two enhancement bonuses, so a +1 bane sword
    with a "+2 enhancement" beside its +1 hit at +2 against its foe, not the book's +3.
    So the raise is applied to the enhancement term itself — +1 becomes +3 against the
    foe, named "(bane +2)" in the dice popup — and against anybody else the term is the
    sword's own +1. The foe is the `when` lane A's `bind` wrote, asked of this roll's
    defender (`_when_holds`); a roll with no defender (the sheet's line) has no foe.
    """
    from . import magic_layer

    specs = _record_specs(rec)
    lay = layer_of(rec)
    if not lay or not lay.get("raises"):
        return specs
    own = int(lay.get("enhancement") or 0)
    raised = magic_layer.raised_enhancement(lay, lambda when: _when_holds(when, ctx))
    if raised == own:
        return specs
    why = ", ".join(sorted({str(d.get("source") or "").split(":")[-1]
                            for d in lay["raises"] if _when_holds(d.get("when"), ctx)}))
    label = f"{rec.get('name') or 'the weapon'} ({why or 'raised'} +{raised - own})"
    out, done = [], set()
    for s in specs:
        if (s.get("type") == "combat_mod" and s.get("source") == "enhancement"
                and str(s.get("target")) in ("attack", "damage")):
            s = dict(s, amount=raised, label=label)
            done.add(str(s["target"]))
        out.append(s)
    for target in ("attack", "damage"):
        if target not in done:
            out.append({"type": "combat_mod", "target": target, "amount": raised,
                        "bonus_type": "enhancement", "source": "enhancement",
                        "label": label})
    return out


def layer_of(rec) -> dict | None:
    """The computed magic layer of a record (`magic_layer.layer`), or None. A forged
    record's comes through its build, so a reader never computes it twice by two roads."""
    from . import forge_items, magic_layer

    if not isinstance(rec, dict) or not magic_layer.has_layer(rec):
        return None
    if forge_items.is_forged(rec):
        return built(rec).get("magic")
    return layered(rec)


@functools.lru_cache(maxsize=512)
def _armour_key(base: str) -> tuple[str, str]:
    """`armour.key_for`, kept: a pure reading of a suit's name against the fixed armour
    tables, asked by `armour_record` and `shield_record` inside every `has_state` (9,151
    calls and 0.7 s of a 5 s profiled run of twenty combat turns, 2026-10-06)."""
    from . import armour as armour_mod

    return armour_mod.key_for(base)


def _record_origin(rec) -> str:
    """`item:<id>` as `magic_layer.layer` stamps every document of this record."""
    rec = rec if isinstance(rec, dict) else {}
    return f"item:{str(rec.get('id') or rec.get('name') or 'item').strip()}"


def _stripped(rec: dict) -> dict:
    """The record as the smith left it: no layer (`magic_layer.strip`)."""
    from . import magic_layer

    return magic_layer.strip(rec)[0]


# The book's threat-range rule, said once (CRB, keen: "Doubles the threat range of a
# weapon ... This benefit doesn't stack with any other effect that expands the threat
# range of a weapon (such as the keen edge spell or the Improved Critical feat)"). A
# doubling is of the range's SIZE — 19-20 (two faces) becomes 17-20 (four), 18-20 becomes
# 15-20 — the CRB's Improved Critical example, which this arithmetic reproduces.
def doubled_threat(crit_range: int, multiply: int) -> int:
    faces = 21 - int(crit_range or 20)
    return max(1, 21 - faces * max(1, int(multiply or 1)))


def _with_layer(row: dict, lay: dict | None) -> dict:
    """The weapons-table row as the enchanter's layer changes it (enchanting contracts
    §4): the threat range (keen), the weapon's own lethality (merciful), the extra attack
    (speed), and the layer itself under `magic` for the attack path's readers (riders,
    bane's raise, ghost touch, brilliant energy). Each is a fact of the WEAPON, which is
    why it is set on the row the sheet and the engine both read, and why the sheet's
    weapon line shows 17-20 for a keen scimitar without a second reader.

    Threat-range doublings of one `stacking` group do not stack — the best applies once
    (the type's docstring, effectspec `crit_range`); two different groups would compound,
    and no second group exists in the book.
    """
    if not lay:
        return row
    row = dict(row)
    row["magic"] = lay
    best: dict[str, int] = {}
    extra: dict[str, int] = {}
    for spec in lay.get("specs") or ():
        kind = str(spec.get("type") or "")
        if kind == "crit_range":
            group = str(spec.get("stacking") or "threat-range")
            best[group] = max(best.get(group, 1), int(spec.get("multiply", 2) or 2))
        elif kind == "extra_attack" and str(spec.get("on") or "full_attack") == "full_attack":
            group = str(spec.get("stacking") or "haste")
            extra[group] = max(extra.get(group, 0), int(spec.get("count", 1) or 1))
        elif kind == "gear_mod" and spec.get("target") == "throw_range_ft":
            # Throwing (CRB): "allows a weapon designed for melee to be thrown as a
            # ranged weapon" with a 10-foot range increment — the row's `range_ft`, which
            # the reach check reads for a thrown blow (`position.out_of_reach`).
            if not int(row.get("range_ft") or 0):
                row["range_ft"] = int(spec.get("amount", 10) or 10)
        elif kind == "gear_mod" and spec.get("target") == "range_pct":
            # Distance (CRB): "doubles the range increment". The row's `range_ft`, which
            # the sheet shows and the attack's range penalty reads (`Engine.
            # _range_increment`, lane C2: -2 per full increment past the first).
            if int(row.get("range_ft") or 0):
                row["range_ft"] = int(row["range_ft"]) * (100 + int(spec.get("amount", 0)
                                                                     or 0)) // 100
        elif kind == "weapon_lethality" and spec.get("lethality") == "nonlethal":
            # Merciful (CRB): "all damage it deals is nonlethal damage. On command, the
            # weapon suppresses this ability until commanded to resume it." Read where a
            # sap's is read (`weapons.lethality_of`, the `nonlethal` flag), and the
            # command is the declared lethality: `either`, so striking to kill costs no
            # -4 (`lethality_swap`) — the weapon is told, not fought.
            row["nonlethal"] = True
            if spec.get("suppressible"):
                row["lethality"] = "either"
                row["suppressible"] = str(spec.get("source") or "")
    if best:
        row["crit_range_printed"] = int(row.get("crit_range", 20) or 20)
        cr = row["crit_range_printed"]
        for m in best.values():
            cr = doubled_threat(cr, m)
        row["crit_range"] = cr
    if extra:
        row["extra_attacks"] = sum(extra.values())
    return row


# Rounds in each unit a duration may be written in (ten rounds a minute, CRB p.178).
_ROUNDS_PER = {"round": 1, "rounds": 1, "minute": 10, "minutes": 10, "hour": 600,
               "hours": 600, "day": 14400, "days": 14400}


def _mean_amount(value) -> float:
    """The average of a fixed number or a dice string ("1d6" is 3.5, "2d4+1" is 6): the
    measure one bleed is judged worse than another by. Unreadable is 0."""
    try:
        return float(int(value))
    except (TypeError, ValueError):
        pass
    m = re.fullmatch(r"(\d*)d(\d+)([+-]\d+)?", str(value or "").replace(" ", "").lower())
    if not m:
        return 0.0
    return int(m.group(1) or 1) * (int(m.group(2)) + 1) / 2 + int(m.group(3) or 0)


def _amount_of(value, dice) -> int:
    """A fixed number, or dice rolled hidden when there is a roller (a periodic tick is
    the world's, never the player's)."""
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        pass
    if dice is None:
        return 0
    try:
        return max(0, int(dice.roll(str(value), label="periodic", visibility="hidden").total))
    except Exception:  # noqa: BLE001 — unreadable dice are nothing, not a crash mid-tick
        return 0


def _rounds_of(duration, dice) -> int:
    """`{"amount": "1d4", "unit": "hour"}` in rounds, or 0."""
    if not isinstance(duration, dict):
        return 0
    per = _ROUNDS_PER.get(str(duration.get("unit") or "round").strip().lower(), 0)
    return _amount_of(duration.get("amount"), dice) * per


def _said_rounds(rounds: int) -> str:
    for unit, per in (("day", 14400), ("hour", 600), ("minute", 10)):
        if rounds >= per and rounds % per == 0:
            n = rounds // per
            return f"{n} {unit}{'s' if n != 1 else ''}"
    return f"{rounds} round{'s' if rounds != 1 else ''}"


def _declared(power_attack: bool = False, choices=()) -> dict:
    """The declared attack options as roll-context keys: `{"power_attack": True, ...}`,
    what a document's `when: {"choice": ...}` asks (`_when_holds`)."""
    out = {c: True for c in (choices or ()) if c}
    if power_attack:
        out["power_attack"] = True
    return out


def _hand_ctx(hand: str) -> dict:
    """`{"two_weapon": "primary" | "off"}` for a two-weapon full attack's swing, the key
    Two-Weapon Fighting's document asks; nothing otherwise."""
    return {"two_weapon": hand} if hand else {}


def _ranged_at(range_ft) -> dict:
    """`{"range_ft": feet}` for a roll context when the distance is known, else nothing —
    so a `range_ft` clause with no measurement is dropped (`_when_holds`), never read as 0."""
    return {} if range_ft is None else {"range_ft": float(range_ft)}


def _scope_holds(scope, doc: dict, ctx: dict | None) -> bool:
    """A `scope` binds a term to one thing — the weapon or the manoeuvre in hand.

    `$target` is the sheet's parenthetical; a feat with none binds nowhere. No context
    at all (a bare `_buff_mods` read) means a scoped term does not apply.
    """
    if not scope:
        return True
    if not isinstance(scope, dict) or not ctx:
        return False
    for key, raw in scope.items():
        want = str(raw)
        if want == "$target":
            want = str(doc.get("target") or "")
            if not want:
                return False
        if key == "weapon":
            have = str((ctx.get("weapon") or {}).get("key", ""))
        else:
            have = ctx.get(key, "") or ""
        # A spell's roll context answers several words at once (fireball is fire; a
        # split elemental spell is two energies) and a term may name several (Peacemaker's
        # list of calming spells): any one in common binds. Spell ids and the sheet's
        # "Spell Specialization (magic missile)" are the same word (feat loop b1).
        haves = {_scope_word(h) for h in (have if isinstance(have, (list, tuple, set,
                                                                   frozenset)) else [have])}
        wants = {_scope_word(w) for w in (raw if isinstance(raw, (list, tuple)) else [want])}
        if not haves & wants:
            # Martial Versatility / Mastery (feat loop b4): "with any weapon within the
            # same weapon group" — `strike_feats.widen` lays the target's groups on.
            if not (key == "weapon" and raw == "$target" and doc.get("target_groups")
                    and _weapon_in_groups(have, doc["target_groups"])):
                return False
    return True


def _weapon_in_groups(key, groups) -> bool:
    from . import weapons as weapons_mod

    return bool(weapons_mod.groups_of(str(key or "")) & set(groups))


def _scope_word(word) -> str:
    return "-".join(str(word or "").strip().lower().split())


def _kind_leaf(word) -> str:
    """A creature type word as its tag leaf: "magical beast" -> "magical-beast", the
    spelling `states.type_tags` writes."""
    return _trait_word(word).replace(" ", "-")


def _is_of_kind(actor, field_name: str, value) -> bool:
    """Whether this creature is of the type (or subtype) named — any of a list (celestial
    bronze's "magical beast" or "monstrous humanoid") — by tag prefix (law 1)."""
    wanted = value if isinstance(value, (list, tuple)) else [value]
    if field_name == "subtype" and any(_kind_leaf(v) in ("elf", "human") for v in wanted) \
            and actor.has_state("race.half-elf"):
        # Feat loop b6-rules. Elf Blood (CRB, half-elf): "Half-elves count as both elves
        # and humans for any effect related to race"; Neither Elf nor Human (ARG) undoes it
        # "for the purpose of harmful spells or effects based on your type, like a bane
        # weapon or a ranger's favored enemy" — and this reader is asked of the creature a
        # roll is made AGAINST, which is the harmful case.
        return not actor.has_state(NEITHER_ELF_NOR_HUMAN)
    return any(actor.has_state(f"{field_name}.{_kind_leaf(v)}") for v in wanted)


NEITHER_ELF_NOR_HUMAN = "harm.not-elf-or-human"   # Neither Elf nor Human's tag


# What an ally's aura makes a creature immune to, by the aura's tag and radius (feat loop
# b3-divine). Fearless Aura (UM): "Your aura of courage expands to a 20-foot-radius
# emanation. Allies within the aura are immune to fear effects." Asked of the moment's
# scene (`current_moment`): the sides of the fight say who is an ally, or out of one the
# party; the board says how far, and with no board everyone here is within it (the class
# abilities' rule, `Engine._class_ability_reach`). No moment, no aura.
AURA_IMMUNITIES: tuple = (("aura.fearless", "class.aura-of-courage", 20, "fear"),)


_AURA_ASKING: list = []


def _aura_immunities(actor) -> list[str]:
    scene = getattr(current_moment(), "scene", None)
    if scene is None or _AURA_ASKING             or getattr(actor, "ref", None) not in getattr(scene, "actors", {}):
        return []
    # Re-entrancy: asking another creature's tags can ask immunities again (a worn walk,
    # is_dead); an aura is never held by virtue of another aura.
    _AURA_ASKING.append(1)
    try:
        return _aura_immunities_of(actor, scene)
    finally:
        _AURA_ASKING.pop()


def _aura_immunities_of(actor, scene) -> list[str]:
    from . import states

    sides = getattr(scene, "sides", None) or {}
    mine = next((set(refs) for refs in sides.values() if actor.ref in refs), None)
    out: list[str] = []
    for tag, needs, feet, against in AURA_IMMUNITIES:
        for other in scene.actors.values():
            if other is actor or other.is_dead or not other.has_state(tag) \
                    or not other.has_state(needs):
                continue
            if mine is not None:
                if other.ref not in mine:
                    continue
            elif not ((actor.is_pc or actor.has_state(states.TRAVELS_WITH_YOU))
                      and (other.is_pc or other.has_state(states.TRAVELS_WITH_YOU))):
                continue
            gap = scene.distance_between(actor.ref, other.ref)
            if gap is None or gap <= feet:
                out.append(against)
                break
    return out


def _effect_scope_holds(m: dict, ctx: dict | None) -> bool:
    """Whether a scoped effect modifier counts on this roll. Unscoped ones always do.

    The reader class abilities needed (docs/class-audit.md lane 4, 2026-10-05). Smite
    evil's Charisma to hit, level to damage and deflection to AC are "against the target
    of the smite" and nobody else; a rage power's dodge bonus is "against melee attacks".
    An effect's modifiers were read unconditionally, so the only honest choice was to
    leave those out. `vs` names a creature by ref — the defender of an attack or damage
    roll (`target_actor`), or the attacker an AC is asked against (`attacker_actor`);
    `when` is the feat documents' own clause vocabulary (`_when_holds`). A scoped term
    with no context to answer it is dropped, as every unevaluable clause is: the sheet's
    resting AC never shows a smite's deflection, which is the book.

    Foundry's PF1 system has no target-scoped buff; the Roll Bonuses module adds exactly
    this — "a buff that only gives a bonus when targeting specified tokens (e.g.
    Paladin's Smite)" (foundryvtt.com/packages/ckl-roll-bonuses, read 2026-10-05).
    """
    vs = m.get("vs")
    when = m.get("when")
    if not vs and not when:
        return True
    if ctx is None:
        return False
    if vs:
        refs = {getattr(ctx.get(k), "ref", None) for k in ("target_actor", "attacker_actor")}
        if str(vs) not in refs:
            return False
    return _when_holds(when, ctx) if when else True


# --- the moment a roll is made (enchanting lane C2) ------------------------------------------
#
# A dependent curse (CRB, Cursed Items: "the item functions only in certain situations")
# asks of the roll things the Actor cannot answer alone: is it day, are we underground,
# what phase of the day is it, is a creature of a kind within 10 feet. Lane F wrote them as
# `when` clauses on the layer's documents (`curses.SITUATION_FACTS`) and left the context
# to the engine — and the roll context is built on the Actor, which holds no clock.
#
# Three shapes were weighed. A copy of the clock on each actor is a second clock to keep
# level with `Scene.clock_minutes` (the fork the lane brief forbids). A back-reference
# from each actor to its scene is deep-copied by every `Scene.snapshot` — measured on the
# shape: the snapshot then carries a whole second Scene, and a restored actor points at
# the stale one. What is left is the shape `intents._CARRIED_WEAPONS` already uses for the
# parse gate: a context variable naming the scene a roll is being made in, set by the
# doors that roll (`Engine.run`, `Engine.resume`, `Scene.advance`) and read live, so the
# clock stays the scene's one clock. Outside those doors there is no moment, the facts
# are unknown, and a dependent clause fails closed — its magic is off, never on
# (`curses.SITUATION_FACTS`' own rule).
#
# The moment also holds what is guttering this instant: an unreliable item (CRB: "each
# time the item is activated, there is a 5% chance (01-05 on d%) that it does not
# function") rolled for one use is off for that use only, and a swing is one use.

import contextvars as _contextvars
from contextlib import contextmanager as _contextmanager

# The situation keys a `when` may name, answered off the moment (curses.SITUATION_FACTS).
SITUATION_KEYS = ("daylight", "underground", "near", "wielder_casts", "day_phase")
# "Within 10 feet of a creature type" (CRB, the dependent table): the book's distance.
NEAR_FT = 10


class Moment:
    """The scene a roll is made in, the items failing this instant (by origin), and what
    was built from an item's record during it (`built`)."""
    __slots__ = ("scene", "guttered", "builds")

    def __init__(self, scene):
        self.scene = scene
        self.guttered: set[str] = set()
        self.builds: dict = {}


# What an item's record builds to, kept for one moment (one engine batch), keyed by the
# record's whole content (its `repr`), so a record changed in the batch — a use counted, a
# curse's day settled, a layer collected — is simply a different key and is built afresh:
# the memo can be missed, never stale. Measured 2026-10-06 (lane C2, before this): a full
# combat turn with a layered suit and a layered sword took a median 108-122 ms against
# 51-56 ms bare, and cProfile put 2.9 s of a 7.5 s run in 5,689 `forge_items.build` calls —
# every `has_state` walks the gear (`_worn_walk`) and rebuilt both items from scratch. A
# build never depends on the moment's situation (`layer_awake` is asked outside it), and
# its readers only read it. Outside a moment (a view rendering the sheet) nothing is kept.
def _memo_build(kind: str, rec: dict, make):
    m = _MOMENT.get()
    if m is None:
        return make(rec)
    try:
        key = (kind, repr(rec))
    except Exception:  # noqa: BLE001 - an unreprable record is built every time
        return make(rec)
    got = m.builds.get(key)
    if got is None:
        got = m.builds[key] = make(rec)
    return got


def built(rec: dict) -> dict:
    """`forge_items.build(rec)`, memoised for the moment (`_memo_build`)."""
    from . import forge_items

    return _memo_build("build", rec, forge_items.build)


def layered(rec: dict) -> dict:
    """`magic_layer.layer(rec)`, memoised for the moment (`_memo_build`)."""
    from . import magic_layer

    return _memo_build("layer", rec, magic_layer.layer)


_MOMENT: _contextvars.ContextVar = _contextvars.ContextVar("pathfinder_moment",
                                                          default=None)


@_contextmanager
def situated(scene):
    """Rolls made inside this block are made in `scene`'s moment. Re-entrant: a door
    inside a door (an op that advances the clock) keeps the moment it is already in, so
    what is guttering for this swing stays guttering."""
    cur = _MOMENT.get()
    if scene is None or (cur is not None and cur.scene is scene):
        yield cur
        return
    token = _MOMENT.set(Moment(scene))
    try:
        yield _MOMENT.get()
    finally:
        _MOMENT.reset(token)


def aloft(actor) -> bool | None:
    """Whether a creature is flying on the board of the moment: off the floor of its
    square and able to be (`can_move_vertically` says "fly"). None with no board — a
    question nobody can answer is no answer, and a `when` asking it fails closed."""
    scene = getattr(current_moment(), "scene", None)
    grid = getattr(scene, "grid", None)
    spot = getattr(scene, "positions", {}).get(getattr(actor, "ref", "")) if scene else None
    if grid is None or spot is None:
        return None
    level = spot[2] if len(spot) > 2 else 0
    return bool(level > grid.ground(spot) and actor.can_move_vertically() == "fly")


def current_moment() -> Moment | None:
    return _MOMENT.get()


class Situation:
    """What a `when` may ask of where and when a creature is, read lazily off the moment.

    Each fact is None when it cannot be known (no moment, no place), and `_when_holds`
    treats None as "no" — the clause fails closed."""
    __slots__ = ("actor", "scene", "_facts")

    def __init__(self, actor, scene):
        self.actor = actor
        self.scene = scene
        self._facts: dict = {}

    def fact(self, key: str):
        if key not in self._facts:
            self._facts[key] = self._read(key)
        return self._facts[key]

    def _read(self, key: str):
        from . import sky

        scene = self.scene
        clock = getattr(scene, "clock_minutes", None)
        if key == "daylight":
            # By day: the engine's sunrise to its nightfall (`sky.DAWN_MINUTE`,
            # `DUSK_MINUTE`, the one constant pair). A time, not a light level: the
            # book's row is "during the day", and a cave at noon is still the day.
            if clock is None:
                return None
            minute = int(clock) % sky.DAY
            return sky.DAWN_MINUTE <= minute < sky.DUSK_MINUTE
        if key == "day_phase":
            return None if clock is None else sky.phase_at(int(clock))["phase"]
        if key == "underground":
            from . import places as places_mod

            at = str(getattr(self.actor, "at", "") or getattr(scene, "at", "") or "")
            return places_mod.terrain_of(at) == "underground" if at else None
        if key == "wielder_casts":
            from . import casting

            return casting.is_caster(self.actor)
        return None

    def near(self, want) -> bool:
        """Whether a creature of the type (or subtype) asked is within 10 feet of this one.
        Measured on the board as every distance is (`Scene.distance_between`); with no map
        there is no distance, and everyone in the room is taken to be near — the
        convention lane C's blinding burst uses for "within 20 feet" (`Engine._use_power`)."""
        if not isinstance(want, dict) or self.scene is None:
            return False
        me = getattr(self.actor, "ref", None)
        here = getattr(self.scene, "actors", {}) or {}
        for ref, other in here.items():
            if ref == me or getattr(other, "is_dead", False):
                continue
            if not all(_is_of_kind(other, f, v) for f, v in want.items()
                       if f in ("type", "subtype")):
                continue
            try:
                feet = self.scene.distance_between(me, ref)
            except Exception:  # noqa: BLE001 - an unplaced body is unmeasured, not a crash
                feet = None
            if feet is None or int(feet) <= NEAR_FT:
                return True
        return False


    def _placed(self, ref):
        grid = getattr(self.scene, "grid", None)
        pos = (getattr(self.scene, "positions", {}) or {}).get(ref)
        return None if grid is None or pos is None else (pos[0], pos[1])

    def ally_beside(self, want, foe=None) -> bool:
        """Whether an ally stands adjacent to this creature holding the teamwork feat
        `want["feat"]` (by document id) — "Whenever you are adjacent to an ally who also
        has this feat" (APG, teamwork feats). With `foe_larger`, the foe of the roll is
        also larger than both of them (Coordinated Defense's +4). Measured on the board
        as flanking is (`position._same_side`, `grid.is_adjacent`): with no map there is no
        adjacency, and the clause fails closed, as flanking's +2 does."""
        from . import feats as feats_mod
        from . import grid as gridmod
        from . import position as position_mod

        if not isinstance(want, dict) or not want.get("feat"):
            return False
        me = getattr(self.actor, "ref", None)
        here = self._placed(me)
        sides = getattr(self.scene, "sides", None) or {}
        if here is None or not any(me in refs for refs in sides.values()):
            return False
        from .tables import SIZE_ORDER

        order = list(SIZE_ORDER)
        for ref, other in (getattr(self.scene, "actors", {}) or {}).items():
            if ref == me or other.is_down or not position_mod._same_side(self.scene, me, ref):
                continue
            there = self._placed(ref)
            if there is None or not gridmod.is_adjacent(here, self.actor.size or "medium",
                                                       there, other.size or "medium"):
                continue
            if not any((feats_mod.document(raw) or {}).get("id") == want["feat"]
                       for raw in other.feats or ()):
                continue
            # Duck and Cover's "as long as your ally is wielding a shield" (feat loop b3).
            if want.get("shield") and not (other.shield_stats() or {}).get("ac"):
                continue
            # Paired Opportunists' "creatures that you both threaten" (feat loop b4-moves):
            # the ally threatens the foe's square too (`reactions.threatens`).
            if want.get("threatens_foe"):
                from . import reactions as _reactions

                spot = self._placed(getattr(foe, "ref", None)) if foe is not None else None
                if spot is None or not _reactions.threatens(self.scene, ref, spot,
                                                            foe.size or "medium"):
                    continue
            # Shield Wall (APG, feat loop b4-other): "If your ally is wielding a buckler or
            # a light shield ... +1. If your ally is wielding a heavy shield or a tower
            # shield ... +2" — the ally's shield by its table's base AC (1, or 2 and more).
            if want.get("shield") in ("light", "heavy"):
                from .tables import SHIELDS

                base = int((SHIELDS.get(str(other.shield or "none")) or {}).get("ac") or 0)
                if (base >= 2) != (want["shield"] == "heavy"):
                    continue
            if want.get("foe_larger"):
                if foe is None:
                    continue
                try:
                    big = order.index(foe.size or "medium")
                    if not (big > order.index(self.actor.size or "medium")
                            and big > order.index(other.size or "medium")):
                        continue
                except ValueError:
                    continue
            return True
        return False

    def ally_threatened(self, want, foe=None) -> bool:
        """Whether the foe of the roll threatens an ally of this creature who holds the
        feat `want["feat"]` (feat loop b5-other: Ferocious Loyalty's "any foe that
        currently threatens an ally who also has this feat"), anywhere on the board —
        the foe's reach (`reactions.threatens`), not the bearer's. No board, no answer."""
        from . import feats as feats_mod
        from . import position as position_mod
        from . import reactions as _reactions

        if not isinstance(want, dict) or not want.get("feat") or foe is None:
            return False
        me = getattr(self.actor, "ref", None)
        if self._placed(me) is None or self._placed(getattr(foe, "ref", None)) is None:
            return False
        for ref, other in (getattr(self.scene, "actors", {}) or {}).items():
            if ref in (me, foe.ref) or other.is_down                     or not position_mod._same_side(self.scene, me, ref):
                continue
            spot = self._placed(ref)
            if spot is None or not any((feats_mod.document(raw) or {}).get("id")
                                       == want["feat"] for raw in other.feats or ()):
                continue
            if _reactions.threatens(self.scene, foe.ref, spot, other.size or "medium"):
                return True
        return False

    def ally_state(self, want) -> bool:
        """Whether another creature on this one's side of the fight holds the feat
        `want["feat"]` (by document id) and the state `want["state"]` (by prefix, law 1).
        Feat loop b2: Horde Charge's ally who charged this round holds the one-round
        charging stance. No sides, no allies: fails closed."""
        from . import feats as feats_mod
        from . import position as position_mod

        if not isinstance(want, dict) or not want.get("feat") or not want.get("state"):
            return False
        me = getattr(self.actor, "ref", None)
        sides = getattr(self.scene, "sides", None) or {}
        if not any(me in refs for refs in sides.values()):
            return False
        for ref, other in (getattr(self.scene, "actors", {}) or {}).items():
            if ref == me or not position_mod._same_side(self.scene, me, ref):
                continue
            if not other.has_state(str(want["state"])):
                continue
            if any((feats_mod.document(raw) or {}).get("id") == want["feat"]
                   for raw in other.feats or ()):
                return True
        return False

    def sole_threat(self, foe) -> bool:
        """Whether this creature threatens `foe` and nobody else against it does — Solo
        Maneuvers' "whenever you are the only one threatening an opponent" (Bastards of
        Golarion). Threat is `reactions.threatens` over the foe's footprint, the attack of
        opportunity's own rule; the foe's own side does not count against it. No map, no
        threat (`reactions.threatens`), so the clause fails closed."""
        from . import grid as gridmod
        from . import position as position_mod
        from . import reactions

        if foe is None or not getattr(self.scene, "has_grid", False):
            return False
        there = self._placed(foe.ref)
        if there is None:
            return False
        squares = gridmod.footprint(there, foe.size or "medium")

        def threatens(ref) -> bool:
            return any(reactions.threatens(self.scene, ref, sq, foe.size or "medium")
                       for sq in squares)

        me = getattr(self.actor, "ref", None)
        if not threatens(me):
            return False
        for ref, other in (getattr(self.scene, "actors", {}) or {}).items():
            if ref in (me, foe.ref) or other.is_down:
                continue
            if position_mod._same_side(self.scene, foe.ref, ref) and (
                    getattr(self.scene, "sides", None) or {}):
                continue
            if threatens(ref):
                return False
        return True


def _contracted_at() -> dict:
    """The round and clock an affliction is taken at, when there is a moment (b4)."""
    m = _MOMENT.get()
    scene = getattr(m, "scene", None)
    if scene is None:
        return {}
    return {"contracted": {"round": int(getattr(scene, "round", 0) or 0),
                           "clock": int(getattr(scene, "clock_minutes", 0) or 0),
                           "fight": bool(getattr(scene, "in_encounter", False))}}


def situation_of(actor) -> Situation | None:
    m = _MOMENT.get()
    return Situation(actor, m.scene) if m is not None else None


def guttered(doc: dict) -> bool:
    """Whether an unreliable document's magic has failed for the use in hand: it carries
    `gutters_pct` (lane F's unreliable curse) and its item was rolled off this instant."""
    if not doc.get("gutters_pct"):
        return False
    m = _MOMENT.get()
    return bool(m is not None and m.guttered and str(doc.get("origin") or "") in m.guttered)


def _when_holds(when, ctx: dict | None) -> bool:
    """A `when` is a condition on the roll context; an unevaluable key means no.

    `{"weapon": {"category": "melee", "hands": 2}}` compares each weapon field;
    `{"choice": "power_attack"}` asks the attack op's boolean; `{"range_ft": {"lte":
    30}}` needs a range the context does not carry yet, so it is dropped — the plan's
    rule for every clause nothing can evaluate.

    The forge's material data (lane H, 2026-10-04) added `target.armour_metal` (the
    defender wears iron or steel), `attacker` (who struck, by type tag — from
    `attacker_actor` or the blow's `attacker:` traits) and the weapon field
    `slashing_or_piercing` (`_roll_context`); `against` is the generic equality below,
    passed by the spell saves; `armour.weight` is answered at build (`forge_items.at_build`)
    and never reaches here.
    """
    if not when:
        return True
    if not isinstance(when, dict) or ctx is None:
        return False
    for key, want in when.items():
        if key == "weapon":
            w = ctx.get("weapon") or {}
            for field_name, value in (want or {}).items():
                if field_name not in w or w[field_name] != value:
                    return False
        elif key == "choice":
            if not ctx.get(str(want)):
                return False
        elif key == "target":
            # `{"target": {"type": "fey"}}` — cold iron's +2 against fey (contracts §2).
            # Asked of the DEFENDER the roll is made against, by tag prefix (law 1:
            # `type.fey`, `subtype.shapechanger`), never by matching a creature's name. A
            # roll with no defender in its context (the sheet's own attack line) drops the
            # term, as every unevaluable clause does.
            defender = ctx.get("target_actor")
            if defender is None or not isinstance(want, dict):
                return False
            for field_name, value in want.items():
                if field_name == "armour_metal":
                    # Ghost skymetal's house approximation of "ignores armour and shield bonuses
                    # from iron or steel": the defender has metal on (`armour.wears_metal`,
                    # the suit or the shield). Asked of what is worn, never of a name.
                    from . import armour as armour_mod

                    if bool(value) != armour_mod.wears_metal(defender):
                        return False
                    continue
                if field_name == "alignment":
                    # Holy's 2d6 "against evil", unholy's against good, axiomatic's and
                    # anarchic's (CRB). The owner's ruling (round 6, 2026-10-05,
                    # docs/enchanting-answers.md): the app tracks no alignment yet, so the
                    # clause holds against ANY foe, as smite does, until alignment exists —
                    # and the property's own text says it will narrow then. Answered yes
                    # here, at the one reader, rather than by deleting the clause from the
                    # documents: when alignment lands this branch is the only line that
                    # changes, and every holy sword narrows with it.
                    continue
                if field_name == "state":
                    # A held state of the one the roll is made against, by prefix (law 1):
                    # Kobold Style's "enemies denied their Dexterity bonus to AC" is
                    # `{"state": "state.exposed"}`, the tag `loses_dex_to_ac` asks.
                    # A list is any one of them (feat loop b2): Medusa's Wrath's "a dazed,
                    # flat-footed, paralyzed, staggered, stunned, or unconscious foe".
                    held = value if isinstance(value, list) else [value]
                    if not any(defender.has_state(str(v or "")) for v in held):
                        return False
                    continue
                if field_name == "casts":
                    # Divine Denouncer's "any divine spellcaster" (feat loop b3): the
                    # creature casts spells of that tradition (`armour.is_arcane` is the
                    # one reader of which a caster's are).
                    from . import armour as armour_mod, casting

                    if not casting.is_caster(defender) or (
                            "arcane" if armour_mod.is_arcane(defender) else "divine") != value:
                        return False
                    continue
                if field_name == "rocky_ground":
                    # Undermining Exploit's "opponents that are located in rocky, difficult
                    # terrain" (feat loop b4-maneuver): a difficult square on stony ground.
                    from . import maneuver_feats

                    if maneuver_feats.on_rocky_ground(defender) is not bool(value):
                        return False
                    continue
                if field_name == "aloft":

                    # Death from Below's "flying opponents" (feat loop b2): up in the air
                    # on the board of the moment (`aloft`); no board, no answer.
                    if aloft(defender) is not bool(value):
                        return False
                    continue
                if field_name not in ("type", "subtype"):
                    return False
                if not _is_of_kind(defender, field_name, value):
                    return False
        elif key == "skill_use":
            # Which use of a skill this check is (`Engine._skill_use_ctx`): "lie", "feint",
            # "diversion" ... — or `{"not": "feint"}`, every use but those (Voice of the
            # Sibyl's "if you do not use your voice ... such as using Bluff to feint").
            have = str(ctx.get("skill_use") or "")
            if isinstance(want, dict):
                barred = want.get("not")
                barred = barred if isinstance(barred, (list, tuple)) else [barred]
                if have in {str(b) for b in barred}:
                    return False
            elif have != str(want):
                return False
        elif key == "higher_ground":
            # Feat loop b4-moves: Death from Above's "from higher ground, or from above
            # while flying" — the board's own higher-ground test (`position.higher_than`)
            # between the bearer and the foe of the roll. No board, no answer.
            sit = ctx.get("situation")
            foe = ctx.get("target_actor")
            from . import position as _position

            if sit is None or foe is None or bool(want) is not _position.higher_than(
                    sit.scene, sit.actor, foe):
                return False
        elif key == "ally_threatened":
            # Feat loop b5-other: Ferocious Loyalty's foe threatening a feat-holding ally.
            sit = ctx.get("situation")
            if sit is None or not sit.ally_threatened(want, ctx.get("target_actor")):
                return False
        elif key == "ally_state":
            # An ally in the fight holding the feat and the state (feat loop b2): Horde
            # Charge's "charging during the same round as an ally with this feat" asks the
            # ally's one-round charging stance. No moment, no answer.
            sit = ctx.get("situation")
            if sit is None or not sit.ally_state(want):
                return False
        elif key == "alone_within":
            # Feat loop b4: Desperate Battler's "no ally is within 10 feet of you and you
            # are not receiving benefits from the aid another action".
            from . import strike_feats

            sit = ctx.get("situation")
            if sit is None or not strike_feats.alone(sit.actor, sit.scene, int(want or 0)):
                return False
        elif key in ("ally_beside", "sole_threat"):
            # Board questions about the bearer and the foe of this roll (feat loop b1):
            # an ally beside with the same teamwork feat, the bearer alone threatening.
            # Asked of the moment's scene (`Situation`); no moment or no map, no answer.
            sit = ctx.get("situation")
            foe = ctx.get("target_actor") or ctx.get("attacker_actor")
            if sit is None:
                return False
            if key == "ally_beside":
                if not sit.ally_beside(want, foe):
                    return False
            elif bool(want) != sit.sole_threat(foe):
                return False
        elif key == "attacker":
            # Celestial bronze's DR "against magical beasts and monstrous humanoids": asked
            # of whoever made the blow. The damage path knows them only by the blow's
            # traits, so `Actor.damage_reduction` hands their type tags in as
            # `attacker_tags`; a roll that knows the actor passes `attacker_actor`.
            if not isinstance(want, dict):
                return False
            who = ctx.get("attacker_actor")
            tags = ctx.get("attacker_tags")
            if who is None and tags is None:
                return False
            for field_name, value in want.items():
                if field_name == "alignment":
                    # Shieldwall Phalanx's "attacks of evil creatures" (feat loop b3): the
                    # owner's ruling on the target's alignment above holds here too — no
                    # alignment is tracked, so the clause holds against any attacker.
                    continue
                if field_name == "state":
                    # Feat loop b4-moves: a state the attacker holds, by prefix — Wings of
                    # the Androsphinx's "+2 to AC against charge attacks" asks the
                    # charger's one-round stance. Only an attacker the roll knows.
                    held = value if isinstance(value, list) else [value]
                    if who is None or not any(who.has_state(str(v or "")) for v in held):
                        return False
                    continue
                if field_name not in ("type", "subtype"):
                    return False
                if who is not None:
                    if not _is_of_kind(who, field_name, value):
                        return False
                    continue
                wanted = value if isinstance(value, (list, tuple)) else [value]
                if not any(f"{field_name}.{_kind_leaf(v)}" in tags for v in wanted):
                    return False
        elif key == "ally_adjacent":
            # A teamwork feat's ally (feat loop b1): one of the allies the engine found
            # within 5 feet (`Engine._adjacent_allies`) who holds the feat — with a shield
            # of the weight asked, or the spell being cast ready to cast themselves.
            if not isinstance(want, dict) or not any(
                    _ally_answers(ally, want, ctx) for ally in ctx.get("adjacent_allies")
                    or ()):
                return False
        elif key in SITUATION_KEYS:
            # Lane F's dependent curses (curses.SITUATION_FACTS), answered off the moment
            # the roll is made in (`Situation`): by day or night, underground or above,
            # in one phase of the day, in a caster's hands, within 10 feet of a kind of
            # creature. No moment, no answer — and no answer is no (fails closed).
            # A context that states the fact outright (`{"daylight": True}`) answers it
            # as stated — lane F's own test asks that way.
            sit = ctx.get("situation")
            if key == "near":
                if sit is None or not sit.near(want):
                    return False
                continue
            have = ctx[key] if key in ctx else (sit.fact(key) if sit is not None else None)
            if have is None or have != want:
                return False
        elif isinstance(want, dict):
            have = ctx.get(key)
            if have is None:
                return False
            ops = {"lte": lambda a, b: a <= b, "gte": lambda a, b: a >= b,
                   "lt": lambda a, b: a < b, "gt": lambda a, b: a > b,
                   "eq": lambda a, b: a == b}
            for op, bound in want.items():
                if op not in ops or not ops[op](have, bound):
                    return False
        elif key == "against" and isinstance(ctx.get("against"), (tuple, list, frozenset,
                                                                    set)):
            # A save is against SEVERAL things at once: cause fear is a spell, a
            # necromancy and a fear effect, so bravery's "against fear" and a cloak's
            # "against spells" both answer it (`effectspec.spell_against`).
            if want not in ctx["against"]:
                return False
        else:
            have = ctx.get(key)
            # A roll may be against two things at once — a fear spell's save is against
            # a spell and against fear (`Engine._cast_save`) — so a tuple answers by
            # membership.
            if (want not in have) if isinstance(have, tuple) else (have != want):
                return False
    return True


def _ally_answers(ally, want: dict, ctx: dict) -> bool:
    """Whether this adjacent ally answers a teamwork clause: holds the feat, carries the
    shield weight asked (a buckler counts as light: Shielded Caster's "a buckler or a light
    shield"), and — for `same_spell` — has the spell of the roll prepared or, a
    spontaneous caster, known with a slot of its level left (Allied Spellcaster)."""
    from . import casting, feats as feats_mod

    if not any((feats_mod.document(f) or {}).get("id") == want.get("feat")
               for f in getattr(ally, "feats", None) or ()):
        return False
    if want.get("shield"):
        # By the shield's own bonus: +1 is a buckler or a light shield, +2 and more a
        # heavy or tower shield (CRB Table 6-6), so a crafted record answers as its base.
        ac = int((ally.shield_stats() or {}).get("ac", 0) or 0)
        weight = "heavy" if ac >= 2 else "light" if ac == 1 else ""
        if weight != want["shield"]:
            return False
    if want.get("same_spell"):
        spell = ctx.get("spell_obj")
        if spell is None or not casting.is_caster(ally):
            return False
        if casting.caster_data(ally).get("kind") == "prepared":
            if casting.prepared_count(ally, spell.id) <= 0:
                return False
        else:
            lvl = casting.spell_level_for(ally, spell)
            if spell.id not in (getattr(ally, "spellbook", None) or []) or lvl is None                     or (not casting.at_will(lvl)
                        and casting.pool_left(ally, casting.slot_pool(lvl)) <= 0):
                return False
    return True


def to_dict(actor: Actor) -> dict:
    """Round-trips through `from_dict`. The campaign save is a file a person can read,
    which is the same choice World Bible made and for the same reason."""
    d = {
        "ref": actor.ref, "name": actor.name, "kind": actor.kind, "level": actor.level,
        "class": actor.char_class, "size": actor.size, "abilities": actor.abilities,
        "ranks": actor.ranks, "feats": actor.feats, "armour": actor.armour,
        "shield": actor.shield, "natural_armour": actor.natural_armour,
        "weapons": actor.weapons, "equipped": actor.equipped,
        "hp": actor.hp, "hp_max": actor.hp_max,
        # The total above includes the feat channel; see from_dict.
        "hp_channels": ["feat"],
        "nonlethal": actor.nonlethal, "speed": actor.speed,
        "compulsions": [c.as_dict() for c in actor.compulsions],
        "coating": dict(actor.coating),
        # The water's two counters and the footing that goes with them. A save taken
        # mid-dive that forgot how long the breath had been held would hand the diver a
        # fresh lungful for reloading, which is the cheapest cheat in the game.
        "held_breath_rounds": actor.held_breath_rounds,
        "drown_failures": actor.drown_failures,
        # Only when there is any: a save from before it round-trips byte for byte.
        **({"swum_rounds": int(actor.swum_rounds)} if actor.swum_rounds else {}),
        "swim_check_made": actor.swim_check_made,
        "awake_minutes": actor.awake_minutes, "fed_minutes": actor.fed_minutes,
        "watered_minutes": actor.watered_minutes,
        "thirst_checks": actor.thirst_checks, "hunger_checks": actor.hunger_checks,
        # Only when a save has been made: a sheet that never wrote it reads back as zero,
        # and the owner's saves round-trip byte for byte
        # (`test_the_owners_real_saves_round_trip_byte_identically`).
        **({"awake_checks": int(actor.awake_checks)} if actor.awake_checks else {}),
        # The same rule for the deeds ledger: written only when it holds a row, so every
        # save made before it existed (and every NPC) round-trips byte for byte.
        **({"deeds": [dict(r) for r in actor.deeds]} if actor.deeds else {}),
        "xp": actor.xp, "xp_value": actor.xp_value,
        "from_template": actor.from_template,
        "pristine": {k: int(v) for k, v in actor.pristine.items() if int(v) > 0},
        "picked_at": dict(actor.picked_at),
        "preserved": {k: bool(v) for k, v in actor.preserved.items() if v},
        "kit_pending": dict(actor.kit_pending),
        # Only once set: every save without a printed weapon round-trips byte for byte.
        **({"print_armed": True} if actor.print_armed else {}),
        # A carcass's record (rules/harvest.py), only once there is one: every save
        # written before it round-trips byte for byte.
        **({"died_at": int(actor.died_at)} if actor.died_at is not None else {}),
        **({"harvested": {k: int(v) for k, v in actor.harvested.items()}}
           if actor.harvested else {}),
        "spellbook": list(actor.spellbook),
        "prepared": {k: int(v) for k, v in actor.prepared.items() if int(v) > 0},
        "temp_pools": [{"amount": p.amount, "source": p.source,
                        "rounds_left": p.rounds_left} for p in actor.temp_pools],
        "ability_damage": dict(actor.ability_damage),
        "ability_drain": dict(actor.ability_drain),
        "hit_dice_per_level": actor.hit_dice_per_level,
        **({"favoured": list(actor.favoured)} if actor.favoured else {}),
        "overrides": dict(actor.overrides),
        "gear": {k: {"name": i.name, "material": i.material, "hardness": i.hardness,
                     "hp": i.hp, "hp_max": i.hp_max} for k, i in actor.gear.items()},
        # `Stock.as_dict()` rather than a field list written out again here. The field
        # list was a second copy of the same knowledge, and when `specs` was added to
        # Stock it reached the crafting page and the save file and not this one — so a
        # crafted poison survived one reload as a paragraph with no mechanics left. The
        # extra derived keys `as_dict` carries are ignored by `from_stock_dict`.
        "stock": {k: v.as_dict() for k, v in actor.stock.items()},
        "inventory": dict(actor.inventory),
        "goods": dict(actor.goods),
        "purse": dict(actor.purse),
        "pools": {k: v.as_dict() for k, v in actor.pools.items()},
        "world_classes": {k: _progress_dict(p) for k, p in actor.world_classes.items()},
        "reductions": [{"amount": r.amount, "bypass": r.bypass, "source": r.source}
                       for r in actor.reductions],
        # Written even when empty. A save that omits an empty list cannot tell "this
        # creature has no immunities" from "this save predates immunities", and the second
        # would send `from_dict` back to the stat block to re-derive them — undoing an
        # edit made since. Empty is not the same as absent.
        # The stored half only: a class document's immunity is read live off the table
        # (`Actor.immunities`), and saving it would make it outlive the level it needs.
        "immunities": list(actor.innate_immunities),
        "resistances": dict(actor.resistances),
        "vulnerabilities": list(actor.vulnerabilities),
        "conditions": [{"key": c.key, "rounds_left": c.rounds_left} for c in actor.conditions],
        "buffs": [{"kind": b.kind, "target": b.target, "amount": b.amount,
                   "source": b.source, "rounds_left": b.rounds_left, "note": b.note}
                  for b in actor.buffs],
        # The one store, whole. The per-mechanism keys above are kept because older
        # code and older saves read them, but they are views: an effect that carries
        # both granted tags and several modifiers — an ability's stance — cannot be
        # said in them, and this key is where it survives a save.
        "active_effects": [e.as_dict() for e in actor.effects],
        "world_entity_id": actor.world_entity_id, "world_people_id": actor.world_people_id,
        "at": actor.at,
        "heritage": actor.heritage, "race": actor.race, "pronouns": actor.pronouns,
        "true_name": actor.true_name, "appearance": actor.appearance,
        "described": bool(actor.described),
        "domains": list(actor.domains or []),
        "troop": actor.troop.as_dict() if actor.troop is not None else None,
        "background": actor.background,
        "background_ties": list(actor.background_ties or []),
        "gender": actor.gender,
        "paths": list(actor.paths),
        "flat_skills": actor.flat_skills, "flat_saves": actor.flat_saves,
        "flat_ac": actor.flat_ac, "flat_attack": actor.flat_attack,
        "flat_damage": actor.flat_damage, "flat_initiative": actor.flat_initiative,
        "flat_cmd": actor.flat_cmd, "notes": actor.notes,
        "slots": {k: list(v) for k, v in actor.slots.items()},
        # The mechanical half of worn gear. Saved beside the slots rather than inside
        # them so every save written before this feature still loads: a slot is a name,
        # and a name with no record here is exactly the inert string it always was.
        "worn": {k: dict(v) for k, v in actor.worn.items()},
    }
    # Written only when set (docs/fix-interfaces.md §2.0): every save and roster file
    # written before these fields reads back byte for byte. Unlike `immunities` above,
    # empty and absent mean the same thing here — nothing derives either one from a
    # stat block, so there is no second source for an absent key to fall back to.
    if actor.described_as:
        d["described_as"] = [str(s) for s in actor.described_as]
    if actor.loadout:
        d["loadout"] = {str(k): int(v) for k, v in actor.loadout.items()}
    # A stat block's base attack and CMB, on the same rule: only a creature imported with
    # them has them, and every older save reads back byte for byte.
    for key in ("flat_bab", "flat_cmb"):
        if getattr(actor, key, None) is not None:
            d[key] = int(getattr(actor, key))
    # The free level-up spells taken (`casting.learning`). Only when some were: written
    # always, every actor in every older save gained a key, and the owner's saves stopped
    # round-tripping byte for byte. Absent reads as "infer it" (`from_dict`), which for a
    # book with nothing taken infers nothing again.
    if int(actor.level_spells_taken or 0):
        d["level_spells_taken"] = int(actor.level_spells_taken)
    if actor.spell_swaps:
        d["spell_swaps"] = sorted(int(n) for n in actor.spell_swaps)
    # The level-up picks taken, on the same rule: only when some were, so a save from
    # before they existed reads back byte for byte.
    for key in ("level_feats_taken", "bonus_feats_taken", "ability_points_taken",
                "feats_refunded"):
        if int(getattr(actor, key, 0) or 0):
            d[key] = int(getattr(actor, key))
    # The herbalism revamp's two stores, on the same rule: only when there is something
    # in them, so every save from before the revamp still round-trips byte for byte.
    if actor.herb_known:
        d["herb_known"] = {str(k): dict(v) for k, v in actor.herb_known.items()}
    # A bare hide in a satchel this build saves is a counter's purchase (sold tanned); in a
    # save from before the leather revamp it was raw. The stamp tells the next load which,
    # written only while a hide is carried (leatherworking plan §20, rules/leather_migration).
    from . import leather_migration

    leather_migration.stamp_save(actor, d)
    if actor.manuals_read:
        d["manuals_read"] = [str(m) for m in actor.manuals_read]
    # Which world's drafted race `race` means, on the same rule: only a character forged
    # as a world's race has one, and every older save reads back byte for byte.
    if actor.race_world:
        d["race_world"] = str(actor.race_world)
    # The class choices, on the same rule: only a character whose class asked something.
    if actor.class_choices:
        d["class_choices"] = {str(k): dict(v) if isinstance(v, dict) else v
                              for k, v in actor.class_choices.items()}
    return d


def _progression(actor: Actor) -> dict:
    from . import leveling

    house = leveling.house_rhythms()      # read once: the rows ask it of twenty levels
    cid = actor.char_class or ""
    cls = _classes_get(cid)
    return {
        "class": cls.get("name", cid), "level": int(actor.level or 1),
        "summary": cls.get("summary", ""),
        "hit_die": cls.get("hit_die", 8), "bab": cls.get("bab", ""),
        "good_saves": list(cls.get("good_saves") or []),
        "skill_ranks": cls.get("skill_ranks", 2),
        "class_skills": list(actor.class_skills),
        "paths_offered": leveling.paths_for(cid),
        # What each branch actually does, as the class file states it. The tab showed
        # four names and a line saying they granted nothing; now it shows the abilities
        # at every Control Blood tier, in the author's own words.
        "path_detail": {n: leveling.path_detail(cid, n)
                        for n in leveling.paths_for(cid)},
        # How far along each branch, and what that makes the scaling abilities worth
        # right now. The sheet's whole proposition is showing where a number came
        # from, and "DR 8 at Control Blood 3" is exactly that.
        "control_blood": leveling.control_blood(actor),
        "unlocks_b": leveling.unlocks_at(cid, 1),
        "path_now": {n: {a: [leveling.resolve_effect(e, actor, n) for e in fx]
                         for a, fx in (leveling.path_detail(cid, n).get("effects")
                                       or {}).items()}
                     for n in actor.paths},
        "paths_taken": list(actor.paths),
        # Each row says everything its level is worth (`gains` — base attack, saves,
        # slots, feats, ability points, pool uses, the class's grants), never "nothing
        # new": 47 rows of the core classes read that until 2026-10-04.
        "rows": leveling.preview(cid, actor.level or 1, actor.paths, rules=house),
        "next": (leveling.gains_at(cid, int(actor.level or 1) + 1, house)
                 if int(actor.level or 1) < leveling.MAX_LEVEL else None),
        # The feats and ability points the levels so far owe and the player has not yet
        # chosen (`leveling.owed`), for the Class tab's pickers.
        "owed": leveling.owed(actor, house),
        "house": house,
    }


def _classes_get(cid: str) -> dict:
    from . import classes as classes_mod

    return classes_mod.get(cid)


def _racial_traits(actor: Actor) -> list[dict]:
    """The race's own line items, from the same table creation builds from.

    One source, so a trait the forge showed when the character was made is the trait
    the sheet shows afterwards. Imported here rather than at module scope because
    `rules.creation` imports this module.
    """
    # The actor's own read, so a world's drafted race shows the traits the forge showed.
    race = actor._race_doc()
    if not race:
        return []
    return [{"name": t, "source": race.get("name", actor.race)}
            for t in race.get("trait_lines") or race.get("traits") or []]


def _race_body(actor: Actor) -> dict:
    from . import races as races_mod

    doc = actor._race_doc()
    if not doc:
        return {}
    return {
        "speeds": races_mod.speeds(doc), "senses": races_mod.senses(doc),
        "natural_weapons": [
            {"name": str(w.get("name") or w.get("key")),
             "damage": (actor.natural_weapon(str(w.get("key"))) or {}).get("damage", ""),
             "type": str(w.get("type") or ""), "count": int(w.get("count", 1) or 1),
             "secondary": bool(w.get("secondary"))}
            for w in doc.get("weapons") or ()],
        "not_yet": list(doc.get("not_yet") or []),
    }


def _class_features(actor: Actor) -> list[str]:
    """Everything the class has granted up to this level, in order."""
    from . import classes as classes_mod

    out: list[str] = []
    for level in range(1, max(1, int(actor.level or 1)) + 1):
        for granted in classes_mod.features_at(actor.char_class or "", level):
            if granted not in out:
                out.append(granted)
    return out


def _castable_summary(actor: Actor) -> list[dict]:
    """The spells this character could cast right now, for the combat panel.

    Prepared casters answer with what is actually in their head and how many copies are
    left; spontaneous casters answer with what they know, since any of it can be cast
    while a slot of the level remains. Either way the engine has the final word — this
    only decides what the Cast button offers.

    Empty for anybody who does not cast, which is the common case and must cost nothing.
    """
    from . import casting

    book = list(getattr(actor, "spellbook", None) or [])
    prepared = dict(getattr(actor, "prepared", None) or {})
    if not book and not prepared:
        return []
    # Asked of the class, not of whether `prepared` happens to be empty. It read
    # `if prepared and not left`, and `{}` is falsy — so a prepared caster with NOTHING
    # prepared was offered the whole book (fix-interfaces §1.7 F1), and every button
    # beyond the cantrips was one the engine would refuse.
    kind = str(casting.caster_data(actor).get("kind", "") or "")

    out: list[dict] = []
    for sid in sorted(set(book) | set(prepared)):
        left = prepared.get(sid)
        try:
            from . import metamagic, spells as spells_mod

            base, meta = casting.split_metamagic_key(sid)
            spell = spells_mod.get(base)
            name, summary = metamagic.named(spell.name, meta), spell.line
        except KeyError:
            name, summary = sid, ""
        # Cantrips too, since 2026-09-29: a prepared caster casts the cantrips prepared
        # today, at will, and not the rest of the book (`casting.at_will`).
        if kind == "prepared" and not left:
            continue          # a prepared caster cannot cast what is not in their head
        if kind != "prepared" and prepared and not left:
            continue
        out.append({"id": sid, "name": name, "summary": summary,
                    "left": left})
    return out


def _satchel_summary(actor: Actor) -> list[dict]:
    """Raw material carried, with real names. The sheet stores ids because that is what
    everything else keys on; a player should never be shown `adder-s-tongue`."""
    from . import ingredients as ing_mod

    out = []
    for iid, n in sorted(actor.inventory.items()):
        try:
            ing = ing_mod.get(iid)
            out.append({"id": iid, "name": ing.name, "count": n, "tier": ing.tier})
        except KeyError:
            out.append({"id": iid, "name": iid.replace("-", " ").title(), "count": n,
                        "tier": "common"})
    return out


def _world_class_summary(actor: Actor) -> list[dict]:
    """What the character has taken up, and how far off the next step is.

    Tolerates a track the build no longer ships: a save naming a homebrew world class the
    user has since removed shows what it can rather than refusing to load the character.
    """
    from . import worldclass

    out = []
    for track_id, p in actor.world_classes.items():
        try:
            track = worldclass.get(track_id)
        except KeyError:
            out.append({"id": track_id, "name": track_id.title(), "level": p.level,
                        "mp": p.mp, "missing": True})
            continue
        level = track.at(p.level)
        out.append({
            "id": track.id, "name": track.name, "level": p.level,
            "mp": p.mp, "to_next": worldclass._remaining(track, p),
            "max_tier": level.max_tier, "methods": track.unlocked_methods(p.level),
            "tools": track.unlocked_tools(p.level),
            "known": len(p.crafted),
        })
    return out


def _pools(raw: dict):
    from .resources import from_dict as pool_from_dict

    return {k: pool_from_dict({**v, "id": v.get("id", k)}) for k, v in raw.items()}


def _stock(raw: dict):
    """The pack, read back. A forged record (contract §4: pieces and a gear kind) comes
    back as `forge_items.ForgedStock`, whole — `from_stock_dict` would have kept its name
    and dropped every id and pass the build is computed from."""
    from . import forge_items
    from .crafting import from_stock_dict

    out = {}
    for k, v in raw.items():
        v = _migrated(v)
        out[k] = forge_items.stock_item(v) if forge_items.is_forged(v) else from_stock_dict(v)
    return out


def _migrated(d):
    """An old "Iron Work" record (flat specs, no pieces) re-derived on load as a forged
    record — plan §14, `blacksmith.migrate_old_record`, which keeps the old record beside
    it for one version. Anything else comes back as it went in. Measured 2026-10-04 (lane
    H): an old forge blade loaded as a plain shelf entry whose numbers were its flat specs,
    read by none of the forge's readers (no material, no strikes, no build)."""
    if not isinstance(d, dict):
        return d
    from . import alchemy_migration, blacksmith, enchanter, leather_migration
    from . import goods as goods_mod

    # Each migration answers None for a record that is not its own, and none claims
    # another's (`craft` "blacksmith", "enchanter", or the alchemist's: old work with
    # `craft: "alchemist"` and the inert jars a counter delivered with no craft at all,
    # alchemy plan §18, rules/alchemy_migration.py). The enchanter's is the
    # enchanting plan §19 ("convert"): an old enchanted item re-derived onto the magic
    # layer, the old record kept beside it in `magic.migrated` for one version. Measured
    # 2026-10-06 (lane H) on the 268 items the pre-revamp code makes: every one loaded as
    # a plain shelf entry the new bench offered as an UNENCHANTED vessel, its +N and
    # properties flat specs no layer reader saw — a +1 flaming sword could be "enchanted"
    # again from scratch, and its fire (a note, "on a hit", with no trigger) never fired.
    # The leatherworker's is plan §20 ("convert"): an old leather or studded leather suit
    # re-derived as the forge's crafted record; measured 2026-10-08 (lane I) on the 230 old
    # suits the pre-revamp bench makes, each donned as the TABLE row, its masterwork and its
    # hide's numbers gone.
    for migrate in (blacksmith.migrate_old_record, enchanter.migrate_old_record,
                    alchemy_migration.migrate_old_record,
                    leather_migration.migrate_old_record,
                    goods_mod.lit_record):
        try:
            new = migrate(d)
        except Exception:  # noqa: BLE001 — a record the migration cannot read stays as it was
            new = None
        if new is not None:
            return new
    return d


def _progress_dict(p) -> dict:
    d = {"level": p.level, "mp": p.mp, "crafted": p.crafted,
         "mishaps": p.mishaps, "milestones": p.milestones}
    # The endless levels' perk picks and the migration stamp (docs/herbalism-revamp-plan.md
    # §4.2, §14). Only when set, so a save from before the revamp reads back unchanged.
    # Filtered before the test, so a perk held at 0 never writes an empty `{}` that the
    # save from before had no key for.
    perks = {str(k): int(n) for k, n in p.perks.items() if int(n)}
    if perks:
        d["perks"] = perks
    if p.schema:
        d["schema"] = int(p.schema)
    return d


def _progress(track_id: str, v: dict):
    from .worldclass import Progress, migrate

    p = Progress(
        track=track_id, level=int(v.get("level", 1)), mp=int(v.get("mp", 0)),
        crafted={k: int(n) for k, n in (v.get("crafted") or {}).items()},
        mishaps={k: int(n) for k, n in (v.get("mishaps") or {}).items()},
        milestones=list(v.get("milestones") or []),
        perks={str(k): int(n) for k, n in (v.get("perks") or {}).items()},
        schema=int(v.get("schema") or 0),
    )
    # The track's own load-time migration, if it has one (the Herbalist's revamp, plan
    # §14). Every load, because each is idempotent by its schema stamp; doing it here
    # rather than in a one-off pass means no save can reach the bench unsettled.
    migrate(p)
    return p


def _temp_pools(data: dict) -> list[TempPool]:
    """Saves written before temporary hit points were pooled hold a bare `temp_hp`."""
    if data.get("temp_pools") is not None:
        return [TempPool(amount=int(p.get("amount", 0)), source=p.get("source", ""),
                         rounds_left=p.get("rounds_left"))
                for p in data["temp_pools"] if int(p.get("amount", 0)) > 0]
    if data.get("temp_hp"):
        return [TempPool(int(data["temp_hp"]), data.get("temp_hp_source", ""))]
    return []


def _overrides(raw: dict) -> dict[str, bool]:
    """A misspelled rule is a feature that never happens with nothing saying why, so it
    is SAID at load rather than never noticed — in the log, and dropped.

    It used to raise, and measured 2026-09-25 that made renaming any rule in
    ACTOR_RULES a way to make every save that had overridden it unreadable: `from_dict`
    is the load path, and a raise there is an `UnreadableSave`. The sheet editor offers
    the rules as toggles, so an unknown key only arrives from a hand-edited file or a
    rule renamed since the save — both are worth a line in the log, neither is worth
    the campaign.
    """
    unknown = [k for k in raw if k not in ACTOR_RULES]
    if unknown:
        import logging

        logging.getLogger("pathfindergm").warning(
            "no such rule to override: %s (dropped). Known rules: %s",
            ", ".join(sorted(unknown)), ", ".join(sorted(ACTOR_RULES)))
    return {k: bool(v) for k, v in raw.items() if k in ACTOR_RULES}


# The four effect kinds that are defences. Named once so the migration, the save and
# the law tests all mean the same four things by it.
_DEFENCE_KINDS = ("immunity", "resistance", "vulnerability", "damage_reduction")


def _defences(data: dict) -> tuple[list[str], dict[str, int], list[str]]:
    """Immunity, resistance and vulnerability, from wherever the save put them.

    Two shapes have to load. A creature arriving from the bestiary carries `effects` — the
    same spec list a potion carries, built by `rules/creature_effects.py` out of the
    printed `Immune`/`Resist`/`Weaknesses` lines. A character saved by this app carries the
    three plain fields, because that is what `to_dict` writes.

    Reading both rather than picking one is what lets a homebrew creature state an immunity
    the parse could not, and lets a saved game reload without re-parsing a stat block that
    may have been edited since.
    """
    immunities = list(data.get("immunities") or [])
    resistances = {k: int(v) for k, v in (data.get("resistances") or {}).items()}
    vulnerabilities = list(data.get("vulnerabilities") or [])
    for spec in data.get("effects") or ():
        if not isinstance(spec, dict):
            continue
        target, kind = str(spec.get("target", "")), spec.get("type")
        if kind == "immunity" and target not in immunities:
            immunities.append(target)
        elif kind == "vulnerability" and target not in vulnerabilities:
            vulnerabilities.append(target)
        elif kind == "resistance" and target:
            # The better of the two rather than the last one read, since 1e does not stack
            # resistances against the same energy.
            resistances[target] = max(resistances.get(target, 0),
                                      int(spec.get("amount", 0) or 0))
    return immunities, resistances, vulnerabilities


def _reduction(r) -> Reduction:
    """A stat block writes `DR 5/silver`; a save writes the parts. Both must load, because
    the bestiary is authored by hand and the save is written by code."""
    if isinstance(r, str):
        text = r.strip().lstrip("Dd").lstrip("Rr").strip()
        amount, _, bypass = text.partition("/")
        return Reduction(amount=int(re.sub(r"\D", "", amount) or 0),
                         bypass="" if bypass.strip() in ("-", "—", "") else bypass.strip())
    return Reduction(amount=int(r.get("amount", 0)), bypass=r.get("bypass", ""),
                     source=r.get("source", ""))


def _compulsion(raw: dict):
    from .compulsion import from_dict as compulsion_from_dict

    return compulsion_from_dict(raw)


# A save written before the imported spells and feats lost Golarion's names
# (docs/bestiary-licensing.md §7) holds the old ids and names: "aroden-s-spellbane" in a
# spellbook, "aldori dueling mastery" in the feats. They are read as what they are now,
# once, on load — the aliases live in content/{spells,feats}/aliases.json.

def _current_spellbook(ids: list) -> list[str]:
    """Each id as it ships now; a spell that no longer ships at all leaves the book
    rather than sitting in it as an id nothing can cast."""
    if not ids:
        return []
    from . import spells as spells_mod

    out: list[str] = []
    renamed: set[str] = set()
    for sid in ids:
        now = spells_mod.current_id(str(sid))
        if now is None:
            continue                                    # no longer shipped at all
        if now in out and (now != sid or now in renamed):
            continue            # the old id and its new one both in the book: one spell
        if now != sid:
            renamed.add(now)
        out.append(now)
    return out


def _current_prepared(prepared: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    if not prepared:
        return out
    from . import spells as spells_mod

    for sid, n in prepared.items():
        now = spells_mod.current_id(str(sid))
        if now and int(n) > 0:
            out[now] = out.get(now, 0) + int(n)
    return out


def _int_or_none(value) -> int | None:
    """A whole number a block or a save states, or None when it states none."""
    try:
        return None if value is None or value == "" else int(value)
    except (TypeError, ValueError):
        return None


def _current_feats(feats: list) -> list[str]:
    """A renamed feat under its new name; a dropped one stays as the player wrote it —
    the sheet already shows a feat it cannot read, and silently deleting a line a player
    chose is worse than showing it unread."""
    if not feats:
        return []
    from . import feats as feats_mod

    return [feats_mod.current_name(f) if isinstance(f, str) else f for f in feats
            if not feats_mod.is_retired(f)]


def material_renames() -> dict[str, str]:
    """Old material and ingredient id -> the id now (`materials.RENAMED`,
    `ingredients.RENAMED`), the one map every save migration reads."""
    from . import ingredients as ingredients_mod
    from . import materials as materials_mod

    # Asked politely: a test may stand a materials door of its own in for the module.
    return {**(getattr(ingredients_mod, "RENAMED", None) or {}),
            **(getattr(materials_mod, "RENAMED", None) or {})}


def current_material_ids(v, renamed: dict[str, str] | None = None):
    """`v` with every exact old material id — a string, a list entry, a dict key — read
    as its id now. Two keys that land on one id ("elysium": 3 beside "nullgrass": 2, a
    pack filled across the rename) add their counts rather than one dropping the other."""
    renamed = material_renames() if renamed is None else renamed
    if not renamed:
        return v
    if isinstance(v, str):
        return renamed.get(v, v)
    if isinstance(v, list):
        return [current_material_ids(x, renamed) for x in v]
    if isinstance(v, dict):
        out: dict = {}
        for k, x in v.items():
            key = renamed.get(k, k) if isinstance(k, str) else k
            x = current_material_ids(x, renamed)
            if key in out and isinstance(out[key], int) and isinstance(x, int):
                out[key] += x
            else:
                out[key] = x
        return out
    return v


def _current_materials(data: dict) -> dict:
    """A renamed material's old id, wherever a save keeps material ids — the pack's goods,
    the satchel (`inventory`: herbs and reagents by id), the crafted stock's records (a
    tannage, a quench, a mark), what is worn (each slot's record names its material) and
    what the character knows about each material — read as its id now
    (`materials.RENAMED`). Only an exact old id is swapped, so nothing else in those
    records can change.

    The satchel and the worn slots were missed when the metals and the grass were renamed
    (review, 2026-10-30): an old save holding {"elysium": 3} kept it, so
    `herbknowledge.carried(a, "nullgrass")` answered 0 and tasting was refused while
    `herb_known` — migrated — already said "nullgrass"."""
    fields = ("goods", "inventory", "stock", "worn", "herb_known")
    if not any(data.get(f) for f in fields):
        return data
    renamed = material_renames()
    if not renamed:
        return data
    return {**data, **{f: current_material_ids(data[f], renamed)
                       for f in fields if data.get(f)}}


def from_dict(data: dict, ref: str | None = None) -> Actor:
    data = _current_materials(data)
    immunities, resistances, vulnerabilities = _defences(data)
    a = Actor(
        ref=ref or data.get("ref") or data["name"].lower().replace(" ", "-"),
        name=data["name"],
        kind=data.get("kind", "npc"),
        level=data.get("level", 1),
        char_class=data.get("class"),
        size=data.get("size", "medium"),
        # Copies, never the dict or list handed in. A bestiary template is shallow-
        # copied into `data`, so these were the TEMPLATE's own objects, shared by every
        # creature made from it: measured 2026-09-27, one thug's sap knocked out of
        # his hand left every thug in the run holding only a dagger, and setting one
        # thug's Strength set them all. `_op_give` has appended to `weapons` in place
        # since it was written, so a sword handed to one thug armed the whole bestiary.
        abilities=dict(data.get("abilities") or {}),
        ranks={k.lower(): v for k, v in (data.get("ranks") or {}).items()},
        feats=_current_feats(data.get("feats") or []),
        armour=data.get("armour", "none"),
        shield=data.get("shield", "none"),
        natural_armour=data.get("natural_armour", 0),
        weapons=list(data.get("weapons") or []),
        equipped=data.get("equipped"),
        hp=data.get("hp", 1),
        nonlethal=int(data.get("nonlethal", 0) or 0),
        speed=int(data.get("speed", 30) or 30),
        held_breath_rounds=int(data.get("held_breath_rounds", 0) or 0),
        drown_failures=int(data.get("drown_failures", 0) or 0),
        swum_rounds=int(data.get("swum_rounds", 0) or 0),
        swim_check_made=data.get("swim_check_made"),
        awake_minutes=int(data.get("awake_minutes", 0) or 0),
        fed_minutes=int(data.get("fed_minutes", 0) or 0),
        watered_minutes=int(data.get("watered_minutes", 0) or 0),
        thirst_checks=int(data.get("thirst_checks", 0) or 0),
        hunger_checks=int(data.get("hunger_checks", 0) or 0),
        awake_checks=int(data.get("awake_checks", 0) or 0),
        deeds=[dict(r) for r in (data.get("deeds") or []) if isinstance(r, dict)],
        xp=int(data.get("xp", 0) or 0),
        xp_value=int(data.get("xp_value", 0) or 0),
        from_template=str(data.get("from_template", "") or ""),
        pristine={k: int(v) for k, v in (data.get("pristine") or {}).items()
                  if int(v) > 0},
        spellbook=_current_spellbook(data.get("spellbook") or []),
        prepared=_current_prepared(data.get("prepared") or {}),
        ability_damage={k: int(v) for k, v in (data.get("ability_damage") or {}).items()},
        ability_drain={k: int(v) for k, v in (data.get("ability_drain") or {}).items()},
        hit_dice_per_level=int(data.get("hit_dice_per_level", 1) or 1),
        favoured=[str(b).strip().lower() for b in data.get("favoured") or ()
                  if str(b).strip().lower() in ("hp", "skill")],
        overrides=_overrides(data.get("overrides") or {}),
        gear={k: Item(name=v.get("name", k), material=v.get("material", ""),
                      hardness=v.get("hardness"), hp=v.get("hp"),
                      hp_max=v.get("hp_max"))
              for k, v in (data.get("gear") or {}).items()},
        world_classes={k: _progress(k, v)
                       for k, v in (data.get("world_classes") or {}).items()},
        stock=_stock(data.get("stock") or {}),
        inventory={k: int(v) for k, v in (data.get("inventory") or {}).items()
                   if int(v) > 0},
        picked_at={str(k): int(v) for k, v in (data.get("picked_at") or {}).items()},
        preserved={str(k): bool(v) for k, v in (data.get("preserved") or {}).items()},
        kit_pending=dict(data.get("kit_pending") or {}),
        print_armed=bool(data.get("print_armed")),
        died_at=(int(data["died_at"]) if data.get("died_at") is not None else None),
        harvested={str(k): int(v) for k, v in (data.get("harvested") or {}).items()},
        goods={str(k): int(v) for k, v in (data.get("goods") or {}).items()
               if int(v) > 0},
        purse={str(k): int(v) for k, v in (data.get("purse") or {}).items()
               if int(v) > 0},
        pools=_pools(data.get("pools") or {}),
        world_entity_id=data.get("world_entity_id"),
        world_people_id=data.get("world_people_id"),
        # Read, not merely written: `from_dict` ignores keys it does not know, so a
        # save that carried `at` would have loaded every actor into no place and the
        # heal for saves that predate the field would have fired on all of them.
        at=str(data.get("at") or ""),
        heritage=data.get("heritage", ""),
        true_name=str(data.get("true_name", "") or ""),
        appearance=str(data.get("appearance", "") or ""),
        described=bool(data.get("described", False)),
        described_as=[str(s) for s in (data.get("described_as") or [])],
        loadout={str(k): int(v) for k, v in (data.get("loadout") or {}).items()
                 if int(v) > 0},
        domains=list(data.get("domains") or []),
        class_choices={str(k): dict(v) if isinstance(v, dict) else v
                       for k, v in (data.get("class_choices") or {}).items()},
        troop=_troops.Troop.from_dict(data.get("troop")),
        background=data.get("background", ""),
        background_ties=list(data.get("background_ties") or []),
        race=data.get("race", "human"),
        race_world=str(data.get("race_world") or ""),
        paths=[str(p) for p in (data.get("paths") or [])],
        pronouns=data.get("pronouns", "they/them"),
        # Every save written before the field existed still knows the answer, because
        # she/her and he/him each imply one. Nothing else does, and an unrecognised set
        # stays blank rather than being assigned a body by a lookup table.
        gender=str(data.get("gender", "") or "").strip().lower()
        or gender_from_pronouns(data.get("pronouns", "")),
        flat_skills={k.lower(): v for k, v in (data.get("flat_skills") or {}).items()},
        flat_saves=data.get("flat_saves") or {},
        flat_ac=data.get("flat_ac"),
        flat_attack=data.get("flat_attack"),
        flat_damage=data.get("flat_damage"),
        flat_initiative=data.get("flat_initiative"),
        flat_cmd=data.get("flat_cmd"),
        flat_bab=_int_or_none(data.get("flat_bab")),
        flat_cmb=_int_or_none(data.get("flat_cmb")),
        notes=data.get("notes", ""),
        slots={k: list(v) for k, v in (data.get("slots") or {}).items()
               if k in SLOTS},
        # The worn copy migrates with the shelf's (plan §14), keeping its key: the slot
        # names it, and an old blade in hand must still be the blade in hand.
        worn={str(k).strip().lower(): dict(_migrated(v))
              for k, v in (data.get("worn") or {}).items() if isinstance(v, dict)},
    )
    if data.get("active_effects") is not None:
        # A save this app wrote: the one store carries everything, and the legacy keys
        # beside it are views of the same facts — loading both would double them.
        from . import activeeffect

        a.effects = [activeeffect.from_dict(e) for e in data["active_effects"]]
    else:
        # An older save, or a hand-written creature: build the store from the
        # per-mechanism keys it does have.
        for c in data.get("conditions", []):
            a.add_condition(c if isinstance(c, str) else c["key"],
                            None if isinstance(c, str) else c.get("rounds_left"))
        for b in data.get("buffs", []):
            a.add_buff(b.get("kind", "save_mod"), b.get("target", ""),
                       b.get("amount", 0), b.get("source", ""),
                       b.get("rounds_left"), b.get("note", ""),
                       b.get("bonus_type", ""))
        for p in _temp_pools(data):
            a.effects.append(a._new_temp_effect(p.amount, p.source, p.rounds_left))
        if data.get("coating"):
            a.coating = dict(data["coating"])
    # The defences, migrated — and AFTER the effects above, never before. `from_dict`
    # rebinds `a.effects` wholesale when the save carries `active_effects`, so anything
    # minted during construction is discarded by that line; the blast-radius review
    # named this as the way the two plausible implementations fail in opposite
    # directions, one losing every legacy save's defences and the other doubling them
    # on every round trip. Idempotent by asking the store first: a save written since
    # this landed already carries them as effects and is left alone; every older one is
    # built from the flat keys, and a bestiary row from its printed spec list.
    # Compulsions, migrated on the same rule and for the same reason: `from_dict`
    # rebinds `a.effects` wholesale, so anything minted during construction is
    # discarded, and asking the store first keeps a reload from doubling them.
    if not any(e.kind == "compulsion" for e in a.effects):
        for raw in (data.get("compulsions") or []):
            got = _compulsion(raw)
            from . import compulsion as compulsion_mod

            compulsion_mod.add(a, got.by, got.penalty, got.rounds_left,
                               got.source, got.why)
    if not any(e.kind in _DEFENCE_KINDS for e in a.effects):
        a.immunities = immunities
        a.resistances = resistances
        a.vulnerabilities = vulnerabilities
        a.reductions = [_reduction(r) for r in (data.get("reductions") or [])]
    # Ammunition written onto the weapons list by a save from before 2026-09-30 (the smith
    # delivered "Arrows (20)" as a weapon, and Dace carried `arrows-20` there): moved into
    # `goods` as the rounds it is, once, so the bow can spend them and the sheet stops
    # offering a quiver as a thing to swing (E3). Idempotent — a migrated save has none.
    from . import weapons as weapons_mod

    if any(weapons_mod.is_ammunition(w) for w in a.weapons if w):
        kept = []
        for w in a.weapons:
            if w and weapons_mod.is_ammunition(w):
                goods.stow(a, w, 1)
            else:
                kept.append(w)
        a.weapons = kept
        if a.equipped and weapons_mod.is_ammunition(a.equipped):
            a.equipped = "unarmed"
    # A natural attack in hand that this body no longer grants goes back to fists, after
    # the effects (a wild shape's jaws are an effect's) and before `validate`, which would
    # otherwise refuse the whole sheet. The jaws are the race document's, read live
    # (`_race_doc`), so when that document cannot be read the bite goes with it — law 2's
    # rule for a removed source. Measured 2026-10-29: the owner's Ilse (asura wizard 2,
    # 410 turns) equipped "bite" from a bench race in homebrew/races/asura.json; loaded
    # anywhere that file was not — a reported save, a deleted or edited bench race — the
    # roster said "the sheet cannot be read" and the game could not be played. The names
    # stay on `weapons`, as `creation.build` wrote them, so the race coming back restores
    # them. Only natural-attack names: an unknown table weapon is still refused, because
    # nothing else could have put it there and silently unarming it would hide that.
    if a.equipped:
        held = " ".join(str(a.equipped).split()).lower()
        from . import races as races_mod

        if held in races_mod.natural_weapon_aliases() and held not in WEAPONS \
                and not weapons_mod.has(held) and a.natural_weapon(held) is None \
                and a._crafted_weapon(held) is None:
            import logging

            logging.getLogger("pathfindergm").warning(
                "%s: %r is a natural attack race %r does not grant (its document "
                "could not be read or no longer lists it); fighting unarmed",
                a.name, a.equipped, a.race)
            a.equipped = "unarmed"
    # A player character's natural attack is never in hand: it joins the full attack by
    # itself (`natural_tail`). Saves forged before 2026-11-28 hold the race's bite there
    # (`creation.build` wrote `weapons[0]`), and her goblin's full attack rolled it as the
    # primary hand of a two-weapon set at -4 (playtest 2026-11-27, row 9). The hands were
    # empty, so they become the fist. A beast's bite stays its default swing.
    if a.kind == "pc" and a.equipped and str(a.equipped).strip().lower() != "unarmed"             and a.natural_weapon(str(a.equipped)) is not None:
        a.equipped = "unarmed"
    # After the effects, never before: a save written while a Constitution buff was
    # standing carries a maximum that already includes it, so the rolled base is the
    # saved total minus whatever Constitution contributes with everything loaded. Do it
    # first and the buff would be counted twice on every reload.
    validate(a)

    # After validate, so an unknown class is reported as an unknown class rather than as
    # whatever apply() happens to do with one.
    from . import classes

    classes.apply(a)
    # The free level-up spells already given. Absent is not zero: a save from before the
    # count existed is worked out once from its book and written from then on, so a
    # wizard who levelled before this shipped is still offered the two spells a level
    # the Core Rulebook owes them (the owner, 2026-10-01).
    a.herb_known = {str(k): dict(v) for k, v in (data.get("herb_known") or {}).items()
                    if isinstance(v, dict)}
    a.manuals_read = [str(m) for m in (data.get("manuals_read") or [])]
    # Absent is zero here, unlike the spells: nothing granted a feat or an ability point
    # after creation before these counters existed, so an older save has taken none.
    for key in ("level_feats_taken", "bonus_feats_taken", "ability_points_taken",
                "feats_refunded"):
        setattr(a, key, max(0, int(data.get(key) or 0)))
    # A retired item creation feat leaves the sheet (`feats.RETIRED`): a player character
    # is given the pick back to spend on the Class card, a printed creature or an NPC just
    # loses the line, with no note (the circle and the alchemy bench make what it made).
    from . import feats as feats_mod

    shed = [f for f in data.get("feats") or () if feats_mod.is_retired(f)]
    if shed and a.is_pc:
        a.feats_refunded += len(shed)
    for f in shed:
        # And the "carried as flavour" line `validate` wrote for it (no note survives).
        note = f"[feat '{f}' is carried as flavour; engine applies nothing]"
        a.notes = str(a.notes or "").replace("\n" + note, "").replace(note, "")
    a.spell_swaps = sorted({int(n) for n in data.get("spell_swaps") or []
                            if str(n).lstrip("-").isdigit()})
    if "level_spells_taken" in data:
        a.level_spells_taken = max(0, int(data.get("level_spells_taken") or 0))
    else:
        from . import casting as casting_mod

        a.level_spells_taken = casting_mod.infer_level_spells_taken(a)
    # And the hit points last of all, because everything the derivation reads has
    # to be settled first. `classes.apply` is what sets `hit_dice_per_level`, and
    # Blood Bending has two — so computing the base before it ran measured
    # Constitution's share against one die per level and then read it back against
    # two. Measured on the user's own saves: five of twelve characters gained hit
    # points on load, Thor 23 -> 37, until this moved below the line that tells the
    # sheet how many dice it has.
    total = int(data.get("hp_max", data.get("hp", 1)) or 1)
    # Which convention the saved total is in. Since stage 8 `set_hp_max` subtracts
    # the feat channel (Toughness) so a printed total round-trips; a save written
    # BEFORE the channel existed holds a total that never included it, and reading
    # it under the new rule silently cost every Toughness holder three hit points —
    # the verifiers measured hp_max 9 / hp_base 5 for a sheet that should read 12 /
    # 8. `to_dict` writes the marker; its absence means the old convention, and the
    # holder finally receives what the feat always promised. Absent is not empty.
    if "hp_channels" not in data:
        # The feat channel only: a sheet that carries `favoured` (the forge's, before its
        # first save) wrote its total with the favoured point already in it.
        total += a._feat_hp() - a.favoured_hp
    a.set_hp_max(total)
    _bind_targets(a)
    a.take_up_printed_arms()
    # The gear records' numbers re-read off the book (2026-10-07): a save made under the
    # inch-of-steel rule holds a longsword at 30 hit points, and the book gives it 5.
    # Last, so the forged records it reads (`stock`, `worn`) are loaded.
    a.refresh_gear()
    return a


def load_pc(path: str | Path) -> Actor:
    with Path(path).open(encoding="utf-8") as fh:
        return from_dict(json.load(fh), ref="pc")



def _bind_targets(actor: Actor) -> None:
    """A bare Weapon Focus on a sheet is bound, once, to the weapon in hand.

    The forge wrote every scoped feat untargeted (`creation.py` collected no weapon),
    and `has_feat` matched a target of None against every weapon, so every forge-built
    Weapon Focus was +1 with everything. Under the documents a bare `$target` feat
    binds nowhere, and a save holding one would silently lose its bonus; so on load
    it is rewritten to the equipped weapon with a note that says so, never dropped.
    """
    from . import feats as feats_mod

    for i, raw in enumerate(list(actor.feats)):
        doc = feats_mod.document(raw)
        if not doc or doc.get("target") or not feats_mod.needs_target(doc):
            continue
        weapon = str(actor.equipped or "").strip().lower()
        if not weapon:
            continue
        actor.feats[i] = f"{doc['name'].lower()} ({weapon})"
        note = (f"[feat '{doc['name']}' had no weapon named; bound to the {weapon} in "
                f"hand on load — write it as '{doc['name']} (<weapon>)' to choose]")
        if note not in (actor.notes or ""):
            actor.notes = (actor.notes + " " + note).strip() if actor.notes else note

def validate(actor: Actor) -> None:
    """Legality checks that must fail loudly at load rather than quietly mid-scene."""
    if actor.is_pc:
        from . import classes

        if actor.char_class not in classes.all_classes():
            raise IllegalSheet(f"{actor.name}: unknown class {actor.char_class!r}")
        cls = classes.get(actor.char_class)
        # Ranks per level: class ranks + Int modifier, minimum 1, plus whatever the
        # race document grants ("ranks +1" on a human's) — asked of the document,
        # never of the name.
        from . import races as races_mod

        per_level = max(1, cls["skill_ranks"] + ability_modifier(actor.abilities.get("int", 10)))
        per_level += races_mod.budget(actor.race, "ranks")
        # And the favoured class bonus's ranks (CRB p.31), one a level taken as "skill".
        allowed = per_level * actor.level + sum(1 for b in actor.favoured if b in ("skill", "both"))
        spent = sum(actor.ranks.values())
        if spent > allowed:
            raise IllegalSheet(
                f"{actor.name}: {spent} skill ranks spent, {allowed} available "
                f"({cls['skill_ranks']} class + Int + race, x{actor.level})"
            )
        for skill, rank in actor.ranks.items():
            if skill not in SKILLS:
                raise IllegalSheet(f"{actor.name}: unknown skill {skill!r}")
            if rank > actor.level:
                raise IllegalSheet(
                    f"{actor.name}: {rank} ranks in {skill} exceeds character level "
                    f"{actor.level}"
                )
    from . import feats as feats_mod

    for f in actor.feats:
        # A document means the engine applies something, and the note would lie. A
        # bestiary creature's printed feats (on the sheet since 2026-11-15) are the book's
        # own block, shown on the bestiary page; a note per undocumented feat on every
        # monster would only fill its notes.
        note = f"[feat '{f}' is carried as flavour; engine applies nothing]"
        if feats_mod.document(f) or actor.from_template:
            # A feat that gained a document since the note was written (Extra Rage,
            # 2026-11-22: a saved barbarian's notes still said "applies nothing").
            actor.notes = actor.notes.replace("\n" + note, "").replace(note, "")
            continue
        # Not fatal: an unrecognised feat contributes nothing and says so, which is
        # better than silently pretending it applied.
        #
        # Guarded against re-appending, because the campaign save round-trips through
        # here on every load and an unguarded += grows the note without bound.
        if note not in actor.notes:
            actor.notes += f"\n{note}"
    # Armour and a shield are stored by their table key and nothing else: `wear` writes
    # the key since 2026-09-30, and a display name or a hyphenated spelling here would be
    # a suit that adds no AC with nothing on the sheet saying why.
    if actor.armour not in ARMOUR:
        raise IllegalSheet(f"{actor.name}: unknown armour {actor.armour!r}")
    if actor.shield not in SHIELDS:
        raise IllegalSheet(f"{actor.name}: unknown shield {actor.shield!r}")
    # A natural attack the body grants counts as a weapon here, because it is one
    # everywhere else: `Actor.weapon` already falls through to `natural_weapon`, and
    # `is_proficient` already answers yes for one. Only this check did not ask, so a race
    # built with a bite or claws could be forged and then refused by its own sheet —
    # `creation.build` puts them on deliberately ("a race built with claws or a bite
    # carries them by name") and the character died at `validate` with "unknown weapon
    # 'bite'". Reported 2026-09-21 as "what happened to the asura race?", whose bench
    # document is the only one on the shelf and grants exactly that.
    # Any row of the weapon table, by any spelling the resolver takes. This asked the
    # curated twelve, so a character who drew a bo staff (wieldable since 2026-09-30)
    # would have been refused by their own save on the next load.
    from . import weapons as weapons_mod

    # A crafted weapon in hand is named by its record's id (contract §5), which no table
    # holds: the record in the pack is the proof it exists.
    if actor.equipped and actor.equipped.lower() not in WEAPONS \
            and not weapons_mod.has(actor.equipped) \
            and actor.natural_weapon(actor.equipped) is None \
            and actor._crafted_weapon(actor.equipped) is None:
        raise IllegalSheet(f"{actor.name}: unknown weapon {actor.equipped!r}")
