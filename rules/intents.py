"""Intents: what the GM agent is allowed to say, and how we check that it said it.

The wire format is docs/intent-protocol.md. This module is the validating half — the four
mechanical checks that run on every GM emission before anything is resolved:

  1. schema      — is this a shape we recognise?
  2. refs        — does every actor and target exist in the engine's registry?
  3. legality    — can that actor actually do that right now?
  4. outcome     — did the narration state a mechanical result it does not get to state?

None of these is an instruction in a prompt. That is the point. Every quality fix that
held in World Bible detected the defect in code and then asked the model to repair only
what was found; every fix that relied on instructing the model to behave differently
failed and kept failing.
"""
from __future__ import annotations

import contextlib
import contextvars
import difflib
import functools
import re
from dataclasses import dataclass, field

from .tables import (
    CIRCUMSTANCE, CONDITIONS, DC_BANDS, LETHALITIES, MANEUVER_ALIASES, MANEUVERS, SAVES,
    SKILLS, base_skill,
)

# Hyphens and spaces are already gone when this is read ("non-lethal" -> "nonlethal").
# "subdual" is 3.0's word for the same damage and the one a model trained on it reaches
# for; "kill" is how a sentence says lethal.
_LETHALITY_SPELLINGS = {"subdual": "nonlethal", "subdue": "nonlethal",
                        "nonlethaldamage": "nonlethal", "kill": "lethal",
                        "lethaldamage": "lethal"}

# Skill names from other editions, mapped to the 1e name they unambiguously mean.
#
# Measured, not guessed: on the first live turn against llama3.1:8b the model emitted
# "melee", "initiative" and "dodge" as skills on three consecutive attempts and lost the
# turn. A model has read far more 5e and 3.5e than Pathfinder 1e, so it reaches for those
# vocabularies under pressure. Mapping the unambiguous ones costs nothing and removes a
# whole class of lost turn; the ambiguous ones (athletics is climb *or* swim) are left to
# be rejected with a suggestion, because guessing between them would be inventing a
# mechanic.
SKILL_ALIASES: dict[str, str] = {
    "sneak": "stealth", "sneaking": "stealth", "hide": "stealth", "hiding": "stealth",
    "notice": "perception", "spot": "perception", "listen": "perception",
    "search": "perception", "investigation": "perception", "awareness": "perception",
    "insight": "sense motive", "empathy": "sense motive",
    "persuasion": "diplomacy", "deception": "bluff", "lying": "bluff",
    "athletics (climb)": "climb", "athletics (swim)": "swim",
    "tumbling": "acrobatics", "balance": "acrobatics", "jump": "acrobatics",
    "open lock": "disable device", "open locks": "disable device",
    "lockpicking": "disable device", "thievery": "disable device",
    "pick pocket": "sleight of hand", "arcana": "knowledge (arcana)",
    "history": "knowledge (history)", "nature": "knowledge (nature)",
    "religion": "knowledge (religion)", "streetwise": "knowledge (local)",
    "medicine": "heal", "animal handling": "handle animal",
    # Measured live: "persuade" lost a turn, and `_suggest` proposed "ride" for it.
    "persuade": "diplomacy", "persuading": "diplomacy", "convince": "diplomacy",
    "negotiate": "diplomacy", "haggle": "diplomacy", "barter": "diplomacy",
    "intimidation": "intimidate", "threaten": "intimidate", "demoralize": "intimidate",
    "demoralise": "intimidate", "lie": "bluff", "feint": "bluff",
    "sneaking around": "stealth", "climbing": "climb", "swimming": "swim",
    "perceive": "perception", "scan": "perception", "examine": "perception",
    "recall knowledge": "knowledge (local)",
}


def normalise_skill(name: str) -> str | None:
    """The 1e skill this name means, or None if it means nothing we have."""
    key = str(name).strip().lower()
    if key in SKILLS:
        return key
    # A trade names its skill: "craft (alchemy)" is Craft (`tables.base_skill`). Before the
    # fold a GM check naming one was refused as "not a Pathfinder 1e skill".
    folded = base_skill(key)
    if folded in SKILLS:
        return folded
    return SKILL_ALIASES.get(key)


_DC_NUMBER_RE = re.compile(r"^\s*(?:dc\s*)?(-?\d+)\s*$", re.IGNORECASE)


def normalise_dc(spec, op: str, index: int) -> dict:
    """Canonicalise every shape a DC can arrive in, and reject the rest.

    Validation has to cover everything resolution accepts, or the gap between them
    becomes an uncaught crash instead of a rejection the model could repair. That is
    exactly what happened on the second live turn: `rules.dc.resolve` accepted a bare
    string, `_check_params` only validated the dict form, and the model's perfectly
    reasonable `"dc": "DC 15"` sailed past check 1 and 500'd inside the engine.

    "DC 15" is now read as the value 15 — it is a natural thing to write, and a stated
    value is already a supported (clamped) input.
    """
    if isinstance(spec, bool):
        raise IntentError(f"{op}: dc must be a difficulty band or a number", "schema", index)
    if isinstance(spec, (int, float)):
        return {"value": int(spec)}
    if isinstance(spec, str):
        m = _DC_NUMBER_RE.match(spec)
        if m:
            return {"value": int(m.group(1))}
        spec = {"band": spec}
    if not isinstance(spec, dict):
        raise IntentError(
            f"{op}: dc must be a difficulty band or a number, got {spec!r}", "schema", index
        )

    if spec.get("value") is not None and not spec.get("band"):
        try:
            return {"value": int(spec["value"])}
        except (TypeError, ValueError):
            raise IntentError(
                f"{op}: dc value {spec['value']!r} is not a number", "schema", index
            ) from None

    band = str(spec.get("band", "")).strip().lower().replace(" ", "_")
    if band in DC_BANDS:
        return {"band": band}
    m = _DC_NUMBER_RE.match(band.replace("_", " "))
    if m:
        return {"value": int(m.group(1))}
    raise IntentError(
        f"{op}: {spec.get('band')!r} is not a difficulty band."
        + _suggest(band, DC_BANDS)
        + f" The bands are: {', '.join(DC_BANDS)}. A plain number is also accepted.",
        "schema", index,
    )


def _square(raw, op: str, index: int) -> tuple[int, ...]:
    """A grid square, however the GM wrote it.

    A model asked for coordinates returns `[4, 7]` or `{"col": 4, "row": 7}` or `"4,7"`
    depending on the phase of the moon, and all three mean the same square. Normalising
    here rather than in the engine keeps every op that grows a position later reading one
    shape — and gives one error message instead of three.

    An optional third number is the **level**, five feet apiece, added 2026-09-14 — so
    `[5, 5, 4]` is the square twenty feet above `[5, 5]`, where a spider on a ceiling
    lives. Two numbers still mean the ground and are still what almost everything sends;
    the engine is what decides whether the creature may go up, not this.
    """
    if isinstance(raw, dict):
        try:
            got = (int(raw["col"]), int(raw["row"]))
            if raw.get("level") is not None:
                got += (int(raw["level"]),)
            return got
        except (KeyError, TypeError, ValueError):
            raise IntentError(
                f"{op}: square must have integer col and row, got {raw!r}",
                "schema", index
            ) from None
    if isinstance(raw, str):
        raw = [bit for bit in raw.replace("(", "").replace(")", "").split(",") if bit.strip()]
    try:
        bits = tuple(int(n) for n in raw)
    except (TypeError, ValueError):
        bits = ()
    if len(bits) in (2, 3):
        return bits
    raise IntentError(
        f"{op}: square must be a square like [col, row], or [col, row, level] for one "
        f"off the ground, got {raw!r}",
        "schema", index
    )


# The names and ids of the crafted weapons the people in the scene carry, for the parse
# below. Parse cannot see an actor — it runs before anybody is looked up — so the engine
# that is about to validate a batch says, for the length of that call, which forged blades
# exist (`Engine.validate` → `carrying`). Measured 2026-10-04 (lane H, contracts §12 item 2):
# "attack with the Fine Iron Longsword", or its record id, was refused at parse as "no
# such weapon" although the engine's legality check already resolved crafted records
# (`Actor._crafted_weapon`) — the forged blade could be drawn and never swung by name.
_CARRIED_WEAPONS: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "carried_crafted_weapons", default=frozenset())


@contextlib.contextmanager
def carrying(names):
    """Let these crafted weapon names through the parse gate while the block runs."""
    token = _CARRIED_WEAPONS.set(frozenset(
        " ".join(str(n).split()).lower() for n in names or () if str(n).strip()))
    try:
        yield
    finally:
        _CARRIED_WEAPONS.reset(token)


def _known_weapon(name) -> bool:
    """Imported lazily: `rules.weapons` reads Django settings, and this module is imported
    before settings are configured in some entry points."""
    from .weapons import has

    # A forged weapon somebody here carries: let through as the natural weapons are, and
    # checked against the actor by the engine's legality step (`_crafted_weapon`).
    if " ".join(str(name).split()).lower() in _CARRIED_WEAPONS.get():
        return True

    # The armament's own weapon exists on the wearer, not in the table — the sheet
    # builds it from the class's blood die. Validation lets it through; whether the
    # armament is actually formed is the engine's legality check, with a better error.
    if str(name).strip().lower() in ("armed punch", "armed punches", "blood gauntlets"):
        return True
    # A natural weapon is the same shape of thing and was not getting the same courtesy.
    # `Actor.weapon` has always resolved bite, claws, gore and the rest through
    # `natural_weapon` off the race document — but the 456-weapon table holds none of
    # them, so this gate refused the name before the engine was ever asked, and **no
    # racial natural attack could be declared at all**. A race could take Bite and the
    # player could never bite anything; the whole attack group of the evolution pool was
    # unreachable, not merely the fifteen entries that admit to a `not_yet`.
    #
    # Measured 2026-09-14: bite, claws, claw, gore, slam, pincers, sting, tail slap,
    # tentacle and wing buffet — every one `has()` == False.
    #
    # Let through here and refused by the engine, exactly as the armament is: validation
    # cannot see the actor, and "you have no bite" is a better sentence than "no such
    # weapon, did you mean bardiche".
    if str(name).strip().lower() in natural_weapon_names():
        return True
    if has(str(name)):
        return True
    # A monster's printed attack — the same courtesy, for the same reason, and last so
    # the corpus is read only when a name has missed both tables above.
    from .statblock_attacks import printed_names

    return str(name).strip().lower() in printed_names()


@functools.lru_cache(maxsize=1)
def natural_weapon_names() -> frozenset[str]:
    """Every name a natural attack answers to, read from the evolution pool.

    Read rather than listed, because a list here would go stale in the direction that
    hides the bug: an evolution added with a new weapon would be refused by this gate
    and nobody would think to look in `intents.py` for the reason.
    """
    from .races import natural_weapon_aliases

    return natural_weapon_aliases()


def _suggest(name: str, candidates) -> str:
    """A rejection the model cannot act on costs a whole regeneration.

    Naming the nearest legal value turns a blind retry into a repair, which is the same
    reason the ref rejection lists the refs that do exist.
    """
    close = difflib.get_close_matches(str(name).strip().lower(), list(candidates), n=3, cutoff=0.5)
    if close:
        return " Did you mean " + " or ".join(repr(c) for c in close) + "?"
    return ""


# A bulk lot's count (pounds, heads): a metropolis on a heavy route stocks 3.2 million lb
# of wheat (`trade.volume`), so this is a sanity bound, never the limit that bites.
CARGO_COUNT_MAX = 10_000_000


def _bounded(value, low: int, high: int, index: int, what: str) -> int:
    """A model-authored count, coerced and clamped, refusing what is not a number.

    "No model authors a number" is half of law 3, and the half the op table kept
    forgetting: `spawn.count` was bounded and `give.count`, `forage.hours` and
    `attack.iteration` were not — so one authored value could mint a million gold
    pieces, drive a foraging loop for a year, or index past the end of an attack
    sequence and raise inside resolution as a 500.

    Clamping rather than refusing an out-of-range number is deliberate and matches
    `rules/dc.py`: the model meant "a lot", the engine decides how much, and the turn
    survives. Only a value that is not a number at all is refused, because there is no
    honest reading of it — and the refusal names what the field is for, so the retry
    is a repair rather than a guess.
    """
    # OverflowError: JSON's `Infinity` parses to a float and `int(inf)` raises it — a 500
    # from four ops' counts until 2026-11-11 (review finding 5).
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError, OverflowError):
        raise IntentError(f"{what}. {value!r} is not a number.", "schema", index) from None

# --- The op table ------------------------------------------------------------------

# A journey's `out`: how the party reaches a ship lying off a shore with no docks.
JOURNEY_OUT = ("boat", "swim")

# op -> (required params, optional params, default visibility)
OPS: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]] = {
    # `request`: a Diplomacy request (CRB p.93, `rules/requests.py`), written only by the
    # act→op table from the reader's `request` act (CODE_ONLY_PARAMS).
    # `search`: Perception against what is hidden here, at the hiding's own DC (a move
    # action, CRB p.102; `Engine._search`, rules/awareness.py) — a creature's answer to an
    # enemy it cannot find.
    # `pace` (Stealth: "half" or "full", CRB p.106's -5 band) and `diversion` (a Bluff to
    # draw the watchers' eyes away so a Stealth check may follow) are the reader's closed
    # answers about the player's words (`acts_to_ops._sneak`), never a word list.
    # `past` (2026-11-01): the check is a push past the people who cut the player's walk
    # short (`states.MAKING_FOR`); made, the walk goes on to where it was for
    # (`Engine._drive`). Written only by the act→op table (`acts_to_ops._exert`).
    # `demand` (2026-11-15): what a threat demands (`morale.DEMANDS`), the reader's closed
    # answer about the player's words (`acts_to_ops._threaten`); read by Intimidate's two
    # uses, Influence Attitude and Demoralize (`Engine._cowed`, `Engine._demoralize`).
    # `wants` (2026-11-20): what a favour asks for, in the player's own words (the reader's
    # `object`, `acts_to_ops._request`), said in the request's tell (`Engine._make_request`).
    "check": (("skill",), ("dc", "opposed_by", "circumstance", "aid", "request", "search",
                           "pace", "diversion", "past", "demand", "take", "wants",
                           "sought", "seeking",
                           # Lane E (2026-11-22): a skill use with its own row and door
                           # (rules/skilluses.py OWN_DOORS); `square` is where a tumble goes.
                           "feint", "tumble", "care", "display", "square",
                           # Disengaging Feint's feint (feat loop b2, skilluses.feint).
                           "disengage",
                           # Antagonize's door (feat loop b6-rules, rules/antagonize.py).
                           "antagonize", "well_prepared",
                           # Round 2 (skills-mind): the thing appraised or studied, and
                           # the subject a Knowledge question is about: names the engine
                           # grounds (`tradecraft.carries`, the world's own index), never
                           # a fact it takes on trust (rules/skilluses.py).
                           "item", "about",
                           # Round 2 (rules/bodyskills.py): the body and movement use,
                           # the fiction's feet for it, and the wind a flier meets.
                           "use", "distance_ft", "height_ft", "wind",
                           # Round 3 (rules/animals.py): the trick an animal is handled,
                           # pushed or taught, the purpose it is trained for, and who an
                           # attack trick is pointed at.
                           "trick", "purpose", "at"),
              "player"),
    "save": (("save", "dc"), ("on_success", "on_failure", "breaks"), "player"),
    # `player`, because the PC rolls their own to-hit and their own damage. Defaulting
    # this to `hidden` meant the engine silently rolled the player's attacks for them,
    # which contradicts the architecture decision outright. NPC attacks still resolve
    # hidden — `Engine._force_visibility` demotes any non-PC actor.
    "attack": ((), ("weapon", "full_attack", "manoeuvre", "power_attack",
                    # `undecided` is written by code, never by the model: the target
                    # check hands an ambiguous attack back as a printed question.
                    # `item`: the object an improvised weapon IS — "chunk of wood",
                    # "pebble" — so the tell can name it and the props ledger can
                    # move it.
                    "iteration", "undecided", "item", "thrown",
                    # 1e's coup de grâce: a declared choice, like `power_attack`; the
                    # engine refuses it at anybody who is not helpless.
                    "coup_de_grace",
                    # Entering a fight with no blow (the table's Start a fight): the
                    # fight forms, the order is initiative's (`Engine._op_attack`).
                    "squares_off",
                    # "lethal" or "nonlethal", when the swing deals the other kind
                    # than its weapon does: a sap swung to kill, a sword turned to the
                    # flat. Absent means the weapon's own; the -4 is the engine's.
                    "lethality",
                    # A dirty trick's one condition, and where a reposition puts its
                    # target: the attacker's choices, which the rules leave to them.
                    "trick", "square",
                    # A blow into a square guessed at, by a creature that cannot find
                    # somebody hidden (Concealment, CRB p.196): no target, the engine's
                    # die picks the square (`Engine._guess_square`).
                    "guess",
                    # A defending weapon's per-turn choice (CRB, defending): how much of
                    # its enhancement goes to AC this round. Written by the combat bar,
                    # bounded by the engine against the weapon's own enhancement
                    # (`Engine._defend_with`), and kept out of the list a model is shown
                    # (CODE_ONLY_PARAMS) — the player's choice, never the model's number.
                    "defending",
                    # The attack options a feat document's `choice` names (lane D,
                    # 2026-11-22): each a declared boolean like `power_attack`, legal
                    # only for a holder of the feat (`Actor.can_choose`), the numbers
                    # the document's. `off_hand` names the weapon a two-weapon full
                    # attack swings in the other hand (`Engine._off_hand_refusal`).
                    "deadly_aim", "combat_expertise", "piranha_strike", "vital_strike",
                    "cleave", "rapid_shot", "flurry", "off_hand",
                    # Feat loop b1: the assault feats' declared -5 (APG).
                    "bloody_assault", "dazing_assault", "stunning_assault",
                    # Feat loop b2-styles: Scorpion Style, Second Chance.
                    "scorpion_style", "second_chance",
                    # Fighting defensively (CRB, Combat; combat bar round 2): anyone's,
                    # its stance laid by `Engine._lay_attack_stances`.
                    "fighting_defensively",
                    # Feat loop b2: a charge (anyone's), Spring Attack, Lunge, Whirlwind
                    # Attack — declared booleans; `pin`, the grapple's pin option on a
                    # maintaining check (CRB p.200); `chokehold` and `sleeper_hold`, the
                    # feats' declared holds on it.
                    "charge", "spring_attack", "lunge", "whirlwind_attack", "pin",
                    "chokehold", "sleeper_hold",
                    # Aid another in combat (CRB): "attack" or "ac", for the friend named
                    # by `aid_ally`; `aid_with` the action it is paid from (Swift Aid's
                    # swift, Team Up's move), else the standard.
                    "aid", "aid_ally", "aid_with",
                    # Feat loop b2: five more feats' declared options (sheet.ATTACK_CHOICES).
                    "risky_striker", "shield_of_swings", "pinpoint_targeting",
                    "footslasher", "sliding_axe_throw",
                    # Feat loop b3: four more (sheet.ATTACK_CHOICES).
                    "furious_finish", "pushing_assault", "dragonslayer", "wingclipper",
                    # Feat loop b4-combat: eight more (sheet.ATTACK_CHOICES).
                    "death_or_glory", "punch_through", "deadly_finish", "reckless_aim",
                    "butterfly_sting", "two_handed_throw", "hamatulatsu",
                    "cockatrice_strike",
                    # Feat loop b4-maneuver (sheet.ATTACK_CHOICES).
                    "tripping_twirl", "feinting_flurry", "gory_finish",
                    # Feat loop b5-maneuver (sheet.ATTACK_CHOICES).
                    "furys_snare",
                    # Feat loop b6-rules (sheet.ATTACK_CHOICES): Stalwart.
                    "stalwart",
                    # Feat loop b7-moves (sheet.ATTACK_CHOICES): Tiger Pounce.
                    "tiger_pounce",
                    # Feat loop b7-small (sheet.ATTACK_CHOICES).
                    "two_weapon_feint", "impact_bull_rush"),
                   "player"),
    # `lethality` because a Blood Bender paying for an ability in non-lethal
    # damage and one taking a sword are not in the same trouble.
    # `when`: the "against X only" clause a jar's or a flask's document carries (alchemy
    # plan §16.7) — saint's tallow hurts undead and nobody else. Asked of the creature it
    # lands on (`Engine._when_spares`); only a stamped door writes it.
    "damage": (("amount", "type"), ("to", "lethality", "when"), "hidden"),
    # Healing is not negative damage: it never restores temporary hit points and never
    # carries a character up from below zero the way `damage` carries them down.
    "heal": (("amount",), ("to", "nonlethal"), "hidden"),
    # Mending a construct, aimed by `target` (rules/repair.py, content/rules/repairs.json).
    # Not an amount op: the plan names WHAT is mended and the rule supplies the skill,
    # the DC, the time and the dice — a repaired machine's hit points are the row's,
    # stamped `rule:repair-construct`. `own` is the player's words asking for the machine
    # to be theirs: by the owner's house rule a second, harder check (`claim-construct`)
    # in the same op. Added 2026-10-01: "I ... fix the spy in a way that makes it
    # recognize me as its owner" resolved as nothing, and the prose repaired and tamed it
    # anyway.
    "repair": ((), ("own",), "player"),
    # The trade uses (rules/tradecraft.py, content/rules/trade-uses.json; the owner's options
    # B and C, 2026-10-07). Each names WHICH use and WHAT it is used on; the row supplies the
    # skill, the DC, the time, the cost and the pay, and the player rolls their own die.
    # `judge`: a Craft look at a carried thing's make — masterwork on sight (Unchained DC 15).
    "judge": (("item",), (), "player"),
    # `mend`: Craft on carried gear that has taken damage — the making DC, a fifth of the
    # price in materials, an hour a point, through the clock and the body.
    "mend": (("item",), (), "player"),
    # `trade_lore`: a question of the trade, by Profession — basic DC 10, complex 15 (CRB).
    # `trade` is the player's own word for it ("sailor"), used to name where it works here.
    "trade_lore": ((), ("depth", "trade"), "player"),
    # `haggle`: Profession against the keeper's Sense Motive at the counter named by
    # `target`; the price moves 2% + 1% a point, never past 25% (Ultimate Campaign).
    "haggle": ((), ("stall",), "player"),
    # `work`: a day or a week at the trade, paid by the task level and training (PF2e's
    # Earn Income table), only where there is work — inside a settlement.
    # `job` (code only): the job card the week is worked for (rules/jobs.py), whose
    # engine-priced wage it pays instead of the trade's Earn Income.
    "work": ((), ("days", "skill", "trade", "job"), "player"),
    # A job (rules/jobs.py, the owner's answers of 2026-10-27): `do` is offer, accept or
    # decline; `job` the card; `work` what the player said they can do (carry, count or
    # fight) for an offer. Written only by the act→op table from the reader's closed answer
    # (`acts_to_ops.jobs_spoken`) — never by the plan (CODE_ONLY_OPS).
    "job": (("do",), ("actor", "job", "work"), "hidden"),
    # Naming a creature that is the player's (`bond.owned-by-you`) — the house rule's
    # "you can name it". Aimed by `target`; `name` is the player's own word for it, never
    # the plan's invention (`judgement.declare_name` reads it off the line). Refused for
    # anybody not theirs: a person's name is theirs to give (`apply_introductions`).
    "rename": (("name",), (), "hidden"),
    # Damage reduction, immunity, energy resistance and vulnerability, granted with a
    # clock. Before this there was no op for any of them: `effectspec` offered all four
    # types, 123 spells and 13 magic items authored one, and `consumables` had no branch
    # — so the dose was spent and nothing happened, with no error anywhere.
    "defence": (("kind",),
                ("against", "amount", "bypass", "to", "duration", "source", "stacks_with"),
                "hidden"),
    "buff": (("type", "target", "amount"),
             ("to", "source", "duration", "note", "bonus_type", "when"),
             "hidden"),
    # A tag held for a duration, through the one applicator (alchemy lane C): a drunk
    # sense (`sense.darkvision.60`), a permission (`breathes.water`), a carried light
    # (`light.carried`, with `light`: {radius_ft, raised_ft}). Engine-written only — an
    # amount op (AMOUNT_OPS), refused without a document behind it, since "I grant myself
    # darkvision" is a number of feet nobody wrote down.
    # Feat loop b4-crafting: `borrowed`, a sanguine elixir's lent bloodline power.
    "grant": (("tag",), ("to", "name", "duration", "light", "per_round", "borrowed"),
              "hidden"),
    # Fire that clings (alchemist's fire's next round, plan §16.6): `state.burning` with
    # its own per-round damage, put out by `extinguish`. Engine-written only, as `grant`.
    "burn": (("dice",), ("to", "damage_type", "rounds", "put_out_with", "put_out_dc",
                       "smother_bonus"),
             "hidden"),
    # Putting the flames out: a full-round action by whoever is burning, a Reflex save
    # against the fire's DC, +2 (the fire's own `smother_bonus`) when they roll on the
    # ground — `roll` true, the player's words. Water they stand in smothers it outright.
    "extinguish": ((), ("roll",), "player"),
    # Total defense (CRB, Combat): a standard action, +4 dodge AC (+6 with 3 ranks of
    # Acrobatics) and no attacks of opportunity until the next turn. Nothing to roll; the
    # combat bar's (`Engine._op_total_defense`), not offered to the reader.
    # `stalwart`: Stalwart's trade of the dodge for DR (feat loop b6-rules).
    "total_defense": ((), ("stalwart",), "hidden"),
    # Ready (CRB, Combat; feat loop b5-core): a trigger and an action from closed lists
    # (rules/readied.py TRIGGERS, ACTIONS); `patient` is Patient Strike's full-round
    # readying. The combat bar's (`Engine._op_ready`), never the reader's (CODE_ONLY_OPS).
    "ready": (("trigger", "action"), ("patient",), "hidden"),
    # A crossbow loaded (feat loop b5-core, rules/reloading.py): spliced in front of a shot
    # by the engine, never written by a model (CODE_ONLY_OPS).
    "reload": ((), ("weapon",), "hidden"),
    # Entering a combat style (Ultimate Combat, Style Feats): a swift action, in a fight,
    # one style at a time. `style` is the style feat's id. The combat bar's
    # (`Engine._op_style`), never the reader's (CODE_ONLY_OPS).
    "style": (("style",), (), "hidden"),
    # Tearing loose of a tanglefoot bag's goo: `how` is "strength" (a DC 17 Strength
    # check) or "slash" (15 points of slashing damage dealt to the goo, which is hit
    # automatically). The engine owns both numbers (CRB, Goods and Services).
    "break_free": ((), ("how",), "player"),
    # Breaking a grapple (CRB p.200): a combat manoeuvre check or an Escape Artist check
    # against the holder's CMD, a standard action that provokes nothing. `how` is "cmb" or
    # "escape artist"; left out, the better of the two. The holder is the engine's (the
    # condition's own `by`), aimed by `target` only to choose among two holders.
    "escape": ((), ("actor", "how"), "player"),
    # Making yourself look like somebody else (Disguise, CRB p.95): one Disguise check,
    # made secretly — the result IS the disguise, held as `state.disguised` and opposed by
    # each suspicious viewer's Perception (`rules/disguise.py`). `as` is the player's words
    # for who they pass for. Written only by the act->op table from the reader's
    # `disguise` act, and by the engine for a plan's Disguise check (CODE_ONLY_OPS).
    "disguise": ((), ("actor", "as"), "hidden"),
    # An arena's house stages a knockout bout for the player (rules/arena.py): the
    # opponent, the purse and the fight are all the engine's. Written only by the act->op
    # table from the reader's `challenge` act (CODE_ONLY_OPS).
    "bout": ((), ("actor",), "player"),
    # A street brawl met on the way (`Engine._op_brawl`): `do` is "watch" (fought out by
    # the engine) or "part" (the player's Intimidate to break it up). Written only by the
    # engine and the act->op table (CODE_ONLY_OPS).
    "brawl": ((), ("actor", "do"), "player"),
    # Giving oneself up to the law (rules/trial.py `give_up`): yielding mid-fight, handing
    # oneself in, owning up to a crime. Aimed by `target` at the one yielded to; the law
    # present is the engine's. Written only by the act->op table (CODE_ONLY_OPS).
    "surrender": ((), ("actor",), "player"),
    "temp_hp": (("amount",), ("to", "source", "duration"), "hidden"),
    # Poison, disease, a spell that withers: damage to a score rather than to hit points.
    # `drain` for the permanent kind, which no amount of resting brings back.
    "ability_damage": (("ability", "amount"), ("to", "drain"), "hidden"),
    # A fall, a fire, acid, cold: the rule document GM fiat cites (content/rules/
    # hazards.json). The model names the rule and fills its one slot — how far, how
    # many rounds — and the engine rolls the row. Stage 8d: before this a fall was a
    # bare `damage` with dice the model wrote.
    "hazard": (("rule",), ("to", "distance_ft", "rounds", "hours", "days",
                           "deliberate", "immersed"), "hidden"),
    # Acid on a scabbard, a sundered blade. Objects have hardness and hit points of their
    # own, and neither is on anybody's character sheet.
    "item_damage": (("amount",), ("to", "item", "type"), "hidden"),
    # Working at a world class — foraging, harvesting, brewing. Advances the track, which
    # levels on what the character does rather than on their experience total.
    # `concentrating` because two doses in and one of the next band out is the one craft
    # whose output is deliberately rarer than anything that went into it: the ceiling has
    # to be checked against the input there, not the result. See `Engine._check_craft`.
    "craft": (("track", "recipe"), ("actor", "tier", "stages", "risky", "failed",
                                    "milestone", "concentrating"), "hidden"),
    # A craft typed at the table, made for real (rules/typed_craft.py): `craft` is one of
    # `typed_craft.CRAFTS`, `item` the player's own words for the thing, `work` the
    # reader's closed answer whether the words ask for the plain item or finer work. The
    # engine walks the bench's own chain for the base item, a player's d20 per step.
    # `words` is the whole action as the player wrote it ("brew a tea from the yarrow"),
    # for what the work is made FROM, grounded in the craft's catalogue by the engine.
    # Written only by the act->op table from the reader's `craft` act (CODE_ONLY_OPS).
    "make": (("craft",), ("item", "work", "words"), "player"),
    # Parts cut off a carcass, aimed by `target` (the dead creature): the harvest sheet's
    # own rules (`harvest.take_part`). `parts` is the player's words for what is cut,
    # matched against the sheet's rows. Written only by the act->op table from the
    # reader's `harvest` act (CODE_ONLY_OPS).
    "harvest": ((), ("actor", "parts"), "player"),
    # Spending or granting a pool: ki, rage rounds, a use per day, a stack on an enemy.
    # `to` because a stack lives on the creature it was applied to, not on whoever
    # applied it.
    "resource": (("pool",), ("actor", "to", "amount", "spend", "cooldown"), "hidden"),
    # Where the party is standing, which decides what grows here.
    # `with` names the refs who come along; everyone else stays behind, because travel
    # is the scene transition. Before it shed anybody, a gatekeeper wounded in the city
    # followed the player to the forest and took an NPC turn forever.
    #
    # `pace` (I3, 2026-09-29) is the journey's closed word — walk, ride, gallop — for the
    # short trips out of town a travel makes: the fields, the crossroads, the ground past
    # the outskirts. Lane B built riding for journeys only because this schema was not
    # theirs, so a party on horseback crossed to the woods at a walk. The engine reads it
    # through Lane B's own rules (`journey.pace_of`, `journey.mounted_hours`).
    "travel": ((), ("biome", "place", "note", "with", "pace"), "hidden"),
    # Leaving the town altogether, which `travel` has never been able to do: it moves the
    # ground underfoot inside one settlement, and `Scene.location_id` was written once at
    # campaign creation and never again. A separate op rather than another `travel` param
    # because they are different scales doing different work — one costs a move, the
    # other costs days — and because a model that says "we set out for Zhilgoroth" should
    # not be able to reach it by naming a biome.
    # `days` (2026-11-13): aboard a booked ship, how many days to sail this turn before
    # the deck is the player's again; absent, she sails until port or weather stops her.
    "journey": (("to",), ("note", "with", "pace", "days", "out"), "hidden"),
    # Doors two and three of rules/places.py. `found`: the player makes a place from
    # where they stand — a base at a friend's house, the alley behind the market —
    # with an owner the engine knows; the engine mints the id, the narrator never
    # does. `venture`: ground gone into — the sewers, a cave outside the town —
    # generated from a seed on entry, the same next time; `parent` names the place
    # it hangs off, default here.
    # A task taken up: a quest card with objectives to tick, a giver and a promise.
    # `quest_step` ticks one objective by its number, with what was done as a note.
    # Talking. There was no op for this at all among the other forty-one, so every line
    # the player wrote as speech could only land in `narrate_only` — and a turn that
    # resolves to narrate_only has no tells, which is why the 2026-09-08 playtest kept
    # answering speech with the holding line while actions in the same session worked.
    #
    # It rolls nothing and costs nothing, because Pathfinder 1e already says so: "In
    # general, speaking is a free action that you can perform even when it isn't your
    # turn. Speaking more than a few sentences is generally beyond the limit of a free
    # action." A *directed* social attempt — persuade, deceive, threaten — is a
    # different thing with a DC and a time cost, and it is a `check`, not this.
    #
    # `words` is what the player's character actually said, carried through so the
    # narrator dresses the line rather than inventing a different one; `to` is who they
    # said it to, and is absent when they addressed the room.
    "say": (("words",), ("actor", "to", "quoted"), "hidden"),
    # `quest` names a quest already put to the player (its id), to take it up; the title
    # alone does too (`Engine._op_quest`), and the objectives are then the card's own.
    # Both stay required: made optional on 2026-10-27, the live planner proposed a new
    # quest with no objectives at all and the engine refused it.
    "quest": (("title", "objectives"), ("actor", "giver", "reward", "about", "quest"),
              "player"),
    "quest_step": (("quest", "objective"), ("actor", "note"), "player"),
    # `kind` is what the place IS when its name is its own — "the Driftwood Reach" is
    # a tavern — one of `places.KINDS`; the engine refuses a kind that makes no sense
    # where it is asked for (a cathedral in a village, docks with no water).
    "found": (("name",), ("actor", "owner", "parent", "about", "kind"), "player"),
    "venture": (("kind",), ("actor", "parent", "name"), "player"),
    # Somebody comes along, or stops coming. `who` is a ref that is here; `do` is
    # "join", "leave", "hire" (for a wage the engine prices, rules/hirelings.py) or
    # "guard" (a companion keeps watch over `what`: "cargo" or "you"); join by default.
    #
    # It exists because travel sheds everybody not named in `with`, so an NPC who
    # agreed to come was left in the market the moment the party walked to the green
    # — measured live 2026-09-22 ("Left behind: Drenn Ironvale") on a turn where the
    # player had done nothing but cross a village. `with` was the only answer and it
    # is the wrong shape: it asks the model to remember, every single move, who the
    # party is, which is exactly the thing a language model does not do.
    "company": (("who",), ("actor", "do", "note", "what"), "player"),
    # The player ends a conversation, or refuses one. `who` is a ref, and without it
    # the whole conversation ends; `do` is "leave" (take your leave) or "ignore" (do
    # not answer somebody who spoke to you). A conversation ends this way, by walking
    # out of the place, or by the other party leaving, falling or drawing — never by
    # silence (2026-09-24).
    "leave_talk": ((), ("actor", "who", "do"), "player"),
    # Going up to somebody here and speaking to them with no words given: the talk opens
    # (2026-11-01). Written only by the act->op table from the reader's `talk` act with a
    # person and no words (CODE_ONLY_OPS); `say` needs words, and "Speak to Snik Dunmoor"
    # has none. `who` is the ref of the person spoken to.
    "greet": (("who",), ("actor",), "player"),
    # Paying a keeper to do craft work on the player's own things (rules/commission.py,
    # 2026-11-01): `who` the keeper, `item` the words for what is to be made or finished.
    # Written only by the act->op table from the reader's `commission` act (CODE_ONLY_OPS).
    # `haggle`: the commission was OFFERED, not agreed (a `tried` reading) — the price is
    # talked down with Diplomacy before the job is taken (owner ruling 2026-11-01).
    "commission": (("who",), ("actor", "item", "haggle", "agree"), "player"),
    # Two ships and the distance between them. `do` is close / sheer off / ram / grapple
    # / board, and `with` names whoever goes across — the same word travel uses for the
    # people who come along, because a boarding party is a party.
    "sea": (("do",), ("with", "actor"), "player"),
    # Searching the ground. The roll is the player's: it is their afternoon.
    # `hours` because foraging is time now: a minimum of one, and as many as the player
    # wants to spend. Every hour is its own Survival check, and past a day awake every
    # hour is also a Will save against dropping where you stand.
    "forage": ((), ("actor", "track", "biome", "hours"), "player"),
    # Ore, not herbs: the same expedition against the blacksmith's stock list, in
    # ground that carries it — mountain, hills, underground, a bog for bog iron.
    "prospect": ((), ("actor", "hours"), "player"),
    # Survival's "get along in the wild" (CRB p.107): a day's food and water for the one
    # looking and one more per 2 points over DC 10. Hunting: an animal of this ground,
    # found first. Both written only by the act->op table from the reader's `fend` act
    # (CODE_ONLY_OPS); the ground, the hours and the DC are the engine's.
    "live_off_land": ((), ("actor",), "player"),
    "hunt": ((), ("actor",), "player"),
    # Looking for tracks: 1e's Survival to find tracks against the ground's DC, and what
    # the engine knows crossed it (rules/tracking.py). The ground and the trails are the
    # scene's, never the plan's. `quarry` (the player's words for what they are after) and
    # `follow` (walk where the trail leads) are written by the act→op table from the
    # reading (`acts_to_ops`); the plan's own track is replaced by the table's.
    "track": ((), ("actor", "quarry", "follow"), "player"),
    # Asking after somebody not here: 1e's Diplomacy to gather information (1d4 hours
    # canvassing, DC 10 for what is commonly known), answered with where the engine has
    # them (`Engine._op_ask_after`). `who` is the player's words or a ref; written only by
    # the act→op table from a `seek` (CODE_ONLY_OPS), never the plan (owner's list
    # 2026-11-28 #9: six people asked for Cordran, six invented answers).
    "ask_after": (("who",), ("actor",), "player"),
    # Hex travel on the region map (rules/hexes.py, 2026-11-19): written only by the
    # board's click (CODE_ONLY_OPS). `hex` is the hex's [q, r]; reach, hours and the look
    # round are the engine's. `hex_enter` goes into the site of the hex the party is in.
    # `march`: the player chose to go on past the day's eight hours (a forced march,
    # asked by the board, owner 2026-11-21); without it a spent day is refused.
    # `how` (feat/sea-hexes) is ship / boat / swim when water is in the step.
    "hex_move": (("hex",), ("actor", "march", "how"), "player"),
    "hex_enter": ((), ("actor",), "player"),
    # Any craft's excursion onto open ground, by the craft panel's key ("alchemist:quarry",
    # "leatherworker:gather", content/rules/gathering.json): the one gathering door
    # forage and prospect also run through (`Engine._gather`). The same hours, the same
    # Survival check against the same ground, the same encounter roll.
    "gather": (("key",), ("actor", "hours"), "player"),
    # Stripping a body. "I loot the watchman I take everything" was narration and
    # nothing else — the coins, the sword, the chain shirt all described and none of
    # them in the inventory — the same gap the trade op closed for shops. `from` is
    # the body; the engine owns what is actually on it.
    "loot": (("from_",), (), "hidden"),
    # `descriptors` is what the effect declares itself to BE — a fear effect, a
    # poison, a mind-affecting compulsion — which is what 1e attaches immunity to.
    # Without it the only question that can be asked is "are you immune to being
    # shaken", and the answer to that is not the rule.
    # `ends_when`: what ends it besides its clock — `{"acts": ["attack", ...]}`, read by
    # `Engine._ends_on_act`. Honoured only from a stamped door (a potion, a spell's own
    # document); kept out of the list a model is shown (CODE_ONLY_PARAMS).
    "condition": (("condition",), ("duration", "to", "descriptors", "ends", "when",
                                   "ends_when"),
                  "hidden"),
    # The engine owns the slot, the caster level and the save DC. It does *not* own what
    # the spell does — that lives in three thousand paragraphs of English, and a parser
    # guessing at it would produce confident wrong numbers. Anything mechanical the GM
    # narrates comes back as its own `damage`, `condition` or `save` intent and is
    # validated like everything else. See docs/intent-protocol.md §11.
    # `square` is where a spell that puts something into the scene puts it — a fog
    # cloud's centre. Without it a manifest lands on the target's square, or the caster's
    # when there is no target, which is right often enough to be a default and wrong
    # often enough to need saying.
    #
    # `choose` names which branch of a `choose_one` effect the caster picked. A spell
    # that offers five forms and is cast without naming one applies none of them, which
    # is the whole point of the type: applying all five is what it exists to stop.
    #
    # `aim` is where the spell is pointed when it is not a creature, in a closed grammar
    # (`areas.AIM_PATTERN`): `ref:<ref>`, `self`, `dir:<map direction|up|down>`,
    # `point:<x>,<y>[,<z>]`, `object:<words>`. "Burning hands into the tree tops" could not
    # be said at all before it (item 21.2), and a cone sent with no target resolved as
    # `targets: []` (item 22). `at` is still read, as `ref:<at>`.
    # `guess`: an area spell cast at a square the caster guesses at, for somebody hidden
    # from it it has not found — the engine's die picks the square (`Engine._guess_point`;
    # Concealment, CRB p.196), as an attack's `guess` does.
    # The cast-time choices (lane C, 2026-11-22), each checked against the spell's own
    # document before anything is spent (`Engine._check_cast`), never invented:
    # `creature` is the summoned creature, from the spell's table (rules/summons.py);
    # `energy` the chosen energy of resist energy and its kin (acid, cold, electricity,
    # fire, sonic); `metamagic` the metamagic feats the caster applies (rules/metamagic.py).
    "cast": (("spell",), ("at", "level", "defensively", "square", "choose", "aim",
                          "guess", "creature", "energy", "metamagic"),
             "hidden"),
    # Crafted potions and tinctures doing something. `how` is drink, apply, throw or coat,
    # and the difference is real: a splash weapon is a ranged touch attack and a coated
    # blade waits for the next hit. Before these an item was a paragraph in a satchel.
    # `apply` puts a product where `route` says (eyes, wound, skin, inhale) and only that
    # route's effects land (consumables.plan; the owner, 2026-10-02).
    #
    # `power` names one of a magic item's powers (enchanting contracts §4, plan §8.5): the
    # blinding shield's flash, etherealness, a ring's command word. The item is then a
    # worn or wielded record, not a jar; the engine finds the power on the item's layer,
    # counts its uses for the day and runs it through the cast door at the item's caster
    # level. A name, never a number: what it does is the item's document.
    #
    # `spell` is the spell cast INTO a spell storing weapon (`power: spell-storing`, lane
    # C2): the spell's id, as `cast` names it. The caster's slot pays and the blade holds
    # it until it wounds somebody.
    #
    # Alchemy lane C (2026-10-06): `how` also "light" (a sunrod struck, a smokestick lit:
    # the tool's light on the user, its smoke at their feet), and `square` is a grid
    # intersection a flask is thrown at instead of a creature — AC 5, the splash on the
    # four squares it touches (CRB, Throw Splash Weapon). A throw is the attack op's
    # `splash` mode, which the engine emits; the model never writes that mode.
    "use_item": (("item",), ("how", "to", "weapon", "route", "power", "spell", "square"),
                 "player"),
    # Selling something. There was no op for this at all, and the absence was not
    # theoretical: a player asked a stallholder to price a satchel holding a
    # potency-1,335 draught, haggled her up from ten gold to twenty-two, shook her hand
    # — and every turn of it resolved to `narrate_only`. No item moved, no coin moved,
    # and the purse was still empty afterwards. She could not see the goods because
    # nothing had ever been handed to her.
    #
    # `accept` is the price the player agrees to, which is what makes a partial sale
    # possible: a stall short of the asking price offers what it has, and taking it is
    # the player's call rather than the engine's refusal.
    "sell": (("item",), ("count", "to", "stall", "accept"), "player"),
    # And the other direction. Buying existed only on the crafting bench, as an
    # excursion that spends hours and rolls a check for raw materials — so there was no
    # way at all to buy a thing off a stall while standing in front of it. The right-hand
    # side of a trade needs this or it is a display case.
    "buy": (("item",), ("count", "from_", "stall"), "player"),
    # Being pulled towards a target you did not choose. `to` is who is compelled; the
    # actor is who they are pulled towards. It penalises and never prohibits — see the
    # header of rules/compulsion.py, which is where that decision is argued.
    # The penalty is the rule's (−4, rules/compulsion.py), not a param: it was an
    # unbounded model integer until stage 8d.
    "compel": (("to",), ("duration", "why"), "hidden"),
    # Standing between a blow and the person it was aimed at. The actor is the guardian.
    "guard": (("to",), ("kind", "amount", "range_ft", "uses", "pool"), "hidden"),
    "begin_encounter": (("sides",), ("surprise",), "hidden"),
    # A fight ends when the fighting stops, which is a call about the fiction:
    # they flee, they surrender, you get away. Without this the only way out of an
    # encounter was for one side to be wiped out, so a character could never
    # disengage — or rest afterwards, since resting is refused mid-fight.
    "end_encounter": ((), (), "hidden"),
    # `zone` stays required so every existing GM prompt and every saved intent still
    # parses. `to` is the square, and on a scene with a map it is the one that decides
    # where somebody ends up — the zone is then re-derived from the real distance rather
    # than believed.
    # `zone` is no longer required. Stage 7 measured why it was the single worst
    # schema rejection in play — 17 rejections against 2 attempts, 89% — and the reason
    # was what the param is MADE OF: `engaged`/`near`/`far` is engine vocabulary, and
    # the player writes "I back toward the door", which contains none of it. A square
    # says where; a bare move keeps the zone it had. Only `attack`, which has no
    # required params at all, never failed.
    "move": ((), ("zone", "who", "square"), "hidden"),
    "spawn": (("template",),
              ("from_entity_id", "count", "name", "zone", "distance_ft"),
              "hidden"),
    # A person enters the scene because the plan says so, before the prose is written
    # (docs/declared-not-guessed.md). `spawn` is the combatant's door — it rolls
    # initiative mid-fight and takes a stat block by name; this is the townsperson's: a
    # bystander with a population record, a life and a face, named by the words the
    # prose will use (`who`). The same plan targets them as new1, new2, new3 in the
    # order introduced (`INTRODUCED_REFS`); the engine swaps in the real refs.
    # `already_here` binds to somebody the scene already holds before making anybody.
    # `trade`: the work the player's words went looking for ("a sellsword"), when the
    # newcomer is who answers it (`acts_to_ops.trade_sought`): their life is rolled to it.
    "introduce": (("who",), ("count", "how", "template", "zone", "trade"), "hidden"),
    # The player provokes the person in `target`: an insult or a slight. Their regard
    # falls and a roll on their temper decides whether they come to blows
    # (rules/provocation.py). Nobody rolls to land an insult; the roll is the response.
    "provoke": ((), ("how",), "hidden"),
    # The player goes to somebody's home and knocks (docs/the-population.md, "calling on
    # people"). `who` is a ref or the words the player used; `visit` false only asks where
    # they live. The engine decides whether the party knows the way, whether anybody is
    # in, and whether the door opens — from the person's day and their regard.
    # `together` (code only: `acts_to_ops._home_together`): the person is standing here and
    # the party goes home WITH them — they lead, and the door is theirs to open.
    "call_on": (("who",), ("visit", "together"), "hidden"),
    # Forcing a house door or picking its lock (PF1e: Strength against the door's break
    # DC, Disable Device against the lock). `who` is whose house, or empty for the one
    # house off the street the party stands in; `how` is "force" or "pick". The player
    # rolls; the engine decides who heard.
    "break_in": ((), ("who", "how"), "player"),
    "advance_time": (("amount", "unit"), (), "hidden"),
    # Something changes hands. One op rather than four, because picking a thing up,
    # being handed it, buying it and dropping it are the same event with different ends
    # attached: `to` is who gains it, `from_` who loses it, and either may be absent
    # when the other end is the world. `item` is any name at all — see rules/goods.py on
    # why an unknown item is carried rather than refused.
    "give": (("item",), ("count", "to", "from_", "unit"), "hidden"),
    # Putting on what you are carrying. Armour and shields change the AC the engine
    # computes; a weapon becomes the one in your hand. Refused for anything you do not
    # actually have, so the sheet can never claim protection nobody bought.
    "wear": (("item",), ("actor",), "hidden"),
    # And off again (2026-09-30, E4). `item` is "armour", "shield", the thing's own name, or
    # the weapon in hand (put away); absent means the armour. The engine charges the
    # Table 6-8 minutes out of a fight and refuses a suit inside one, naming the time.
    "take_off": ((), ("item", "actor"), "hidden"),
    # Blood on the ground. `blood_pool` puts one down — at a square when there is a
    # grid, beside the actor when there is not — and `spend_pools` is how every
    # ability that siphons, detonates or steps through them takes them back off.
    # `count` on the spend is how many to consume; "all" is a real answer, because
    # Hemorrhagic Eruption detonates any number of them at once.
    "blood_pool": ((), ("actor", "at", "amount", "source", "to"), "hidden"),
    "spend_pools": ((), ("actor", "count", "why"), "hidden"),
    # Using one of your class's path abilities by name. The engine looks it up on the
    # paths this character follows, refuses one they have not reached, and resolves
    # whatever of it it can — the rest is narrated, and the outcome says which was
    # which rather than implying the whole thing was mechanised.
    "use_ability": (("ability",), ("actor", "to"), "player"),
    # `until` is the time the sleeper means to wake, in the player's own words ("until
    # dawn"), never minutes: the engine reads it against the clock
    # (`timewords.minutes_until`, `Engine._camp_for`). The turn writes it from the reading's time slot
    # (`acts_to_ops.timed_rests`); no model authors the number.
    "rest": ((), ("kind", "until"), "hidden"),
    # Eating and drinking reset the hunger and thirst clocks, which `rest` deliberately
    # does not: a night's sleep is not a meal. Two ops rather than one with flags,
    # because a model reliably emits {"op": "eat"} and reliably mangles booleans.
    # Found in the 2026-08-22 playtest: "I eat from my rations and drink from my
    # waterskin" reached the engine as narrate_only, so the survival clocks built that
    # week could never actually be answered — only run out.
    # `item`: what is eaten out of the pack — trail rations — which is then spent
    # (content/rules/gear.json's `eat` rows; the Equipment tab's Eat, 2026-10-01). With no
    # item the meal is the scene's, as it always was: a tavern's supper is not carried.
    "eat": ((), ("actor", "item"), "hidden"),
    # `item`: which of the pack's `drink` rows (a waterskin, a mug of ale), else a
    # waterskin first, else the well. `fill`: fill the pack's empty skins from the water
    # here instead of drinking (the Equipment tab's Fill; owner bug list 2026-11-18).
    "drink": ((), ("actor", "item", "fill"), "hidden"),
    # A nibble of a raw herb, to learn what it does (docs/herbalism-revamp-plan.md §8.2):
    # the dose is spent, the herb's own effects land for real, and one benefit and one
    # drawback are learned. `item` is the herb's id or name; every number is the herb's.
    "taste": (("item",), ("actor",), "hidden"),
    # `not_here` is written by code, never by the model: the world's own answer for a
    # person the player looked for who is not here (`judgement.repair_unknown_refs`,
    # item 29). It travels on `narrate_only` because there is no ref to hang it on — that
    # is the whole point — and `_op_narrate_only` tells it, so the narrator dresses a fact
    # instead of conjuring somebody to satisfy the sentence.
    # `looks_in`: a container the player opens or looks into, whose contents the engine
    # tells (`Engine._op_narrate_only`, playtest 2026-11-17 #41). Code-only as well.
    "narrate_only": ((), ("not_here", "looks_in"), "hidden"),
    # Experience awarded outright: the GM's story award for a matter the fights do not
    # pay, and the author's own hand through `/cheat I gain 2000 experience` — which
    # did nothing twice on 2026-09-18 because no op carried experience at all
    # (item 1/20). Hidden, so the cheat may use it; the engine's `award_xp` is the one
    # writer.
    "xp": (("amount",), ("reason",), "hidden"),
}

VISIBILITIES = ("player", "hidden")

# Spellings of a param that mean the param. Normalised before the unknown-param check so
# the op table stays a list of real params rather than a list of spellings — otherwise a
# rejection helpfully lists both "manoeuvre" and "maneuver" as though they were different
# things.
PARAM_ALIASES = {
    "maneuver": "manoeuvre",
    "full attack": "full_attack",
    "fullattack": "full_attack",
    "powerattack": "power_attack",
    "power attack": "power_attack",
    "deadly aim": "deadly_aim",
    "combat expertise": "combat_expertise",
    "piranha strike": "piranha_strike",
    "vital strike": "vital_strike",
    "rapid shot": "rapid_shot",
    "fighting defensively": "fighting_defensively",
    "bloody assault": "bloody_assault",
    "dazing assault": "dazing_assault",
    "stunning assault": "stunning_assault",
    "flurry of blows": "flurry",
    "off hand": "off_hand",
    "opposed": "opposed_by",
    "against": "opposed_by",
    "difficulty": "dc",
    # `from` is a Python keyword, so the op's param is `from_`; the GM writes the
    # English word and should not have to know that.
    "from": "from_",
    "giver": "from_",
    "receiver": "to",
    "recipient": "to",
    "quantity": "count",
    "amount_of": "count",
}

# Params the GM keeps supplying that the *engine* owns. docs/intent-protocol.md §1 is
# explicit about these: "the engine ignores it and logs the discrepancy... a turn that
# dies because the model said '+7' is worse than one that overrides it." Hard-rejecting
# them contradicted that rule, and in live play it killed five consecutive attack
# attempts over `damage_type`, `dice` and `damage_roll` — all of which the engine reads
# off the weapon anyway.
#
# A param that is merely *unrecognised* is still rejected. The difference matters: an
# ignored engine-owned param is a value we can already compute, while an unknown one is
# a mechanic the GM believes it applied and we have never heard of.
# Params only code writes, never the model: accepted by validation, left out of the
# "takes" list a rejection shows the model, so it is never taught to reach for them.
# `undecided` is `judgement.check_the_target` handing an ambiguous attack back as a
# printed question; `not_here` is the world's answer for a person the player looked for
# who is not here, which the engine prints instead of anybody being created (item 29).
CODE_ONLY_PARAMS = frozenset({"undecided", "not_here", "looks_in", "defending", "request", "job",
                              "demand", "wants",
                              "ends_when", "pace", "diversion", "past", "together",
                              # A held player's save (`Engine.held_save_turn`) names the
                              # hold it ends; honoured only with an engine origin.
                              "breaks",
                              # The table's Start a fight (play/views.py `combat_act`).
                              "squares_off",
                              # Feat loop b4-crafting: a sanguine elixir's borrowed power,
                              # honoured only with an item origin (`Engine._op_grant`).
                              "borrowed"})
# Ops only code writes: left out of the plan's op enum (gm/prompts.py) and dropped from a
# plan that writes one anyway (`acts_to_ops.apply`). A job is offered, taken and turned
# down by the reader's closed answer about the player's own words, never by the planner:
# measured on the owner's 0.2.21 save, five planned replies made up a job nobody held.
#
# `make` and `craft` since 2026-10-28 (rules/typed_craft.py). The plan's `craft` paid
# mastery and made nothing, from a tier, stages and a risk the model chose: a door to
# mastery with no item, no roll and no material spent. A typed craft line is the reader's
# `craft` act, built whole into `make`; the chain bench (play/craft_views.py) still writes
# `craft` itself, from code.
# `harvest` since 2026-11-01: the reader's `harvest` act, built whole (`acts_to_ops._harvest`).
# `bout` since 2026-11-18: the reader's `challenge` act at an arena (`acts_to_ops._challenge`).
CODE_ONLY_OPS = frozenset({"job", "make", "craft", "greet", "commission", "harvest",
                           "disguise", "surrender", "bout", "brawl", "live_off_land", "hunt",
                           "hex_move", "hex_enter", "style", "ask_after",
                           # Feat loop b5-core: the combat bar's readied action, and
                           # the reload the engine splices before a crossbow's shot.
                           "ready", "reload"})
# Ops only the author's own hand writes (`/cheat`, origin `author:`): left out of the
# turn's op enum like the code-only ops, but offered to the cheat (`prompts.CHEAT_OPS`),
# and refused by the engine from any other origin. `xp` since 2026-11-07 (audit #22): a
# plan could award itself 50,000 XP.
AUTHOR_ONLY_OPS = frozenset({"xp"})
JOB_DOES = ("offer", "accept", "decline")

ENGINE_OWNED_PARAMS = {
    "damage", "damage_type", "damage_roll", "damage_dice", "dice", "die",
    "attack_bonus", "attack_roll", "to_hit", "bonus", "modifier", "modifiers",
    "ac", "target_ac", "hit", "crit", "critical", "result", "outcome", "total",
    "skill", "roll", "dc_value", "save_bonus", "initiative",
    "melee_attack_roll", "ranged_attack_roll", "attack_modifier", "damage_modifier",
    "hit_points", "hp", "armor_class", "defense", "cmb", "cmd", "save", "save_dc",
}

# A ref, however the model has decorated it. Observed in play: "[ref: c1]", "<c1>",
# "c1 (the thug)". The registry is strict about *which* refs exist and there is no
# reason for it to also be strict about punctuation.
_REF_RE = re.compile(r"\b(pc|c\d+|[0-9a-f]{12})\b", re.I)


def normalise_ref(value):
    """Pull the ref out of whatever the model wrapped it in."""
    if not isinstance(value, str):
        return value
    m = _REF_RE.search(value.strip())
    return m.group(1).lower() if m else value.strip()

# The model keeps reaching for a third word meaning "the engine rolls this one, not the
# player" — observed as "gm" and "game" on separate live turns. That is exactly what
# `hidden` means, so it is mapped rather than rejected.
VISIBILITY_ALIASES = {
    "gm": "hidden", "game": "hidden", "engine": "hidden", "dm": "hidden",
    "secret": "hidden", "gm_only": "hidden", "behind_the_screen": "hidden",
    "npc": "hidden", "none": "hidden",
    "pc": "player", "player_visible": "player", "open": "player", "public": "player",
    "visible": "player",
}
ZONES = ("engaged", "near", "far")

# Imported by name rather than by module so a kind the engine cannot resolve is rejected at
# validation. The two lists going out of step is exactly the failure `ACTOR_RULES` exists
# to prevent, one layer up.
from .guards import KINDS as GUARD_KINDS  # noqa: E402
TIME_UNITS = ("round", "minute", "hour", "day")


# The refusal codes only the PLAYER can fix (docs/fix-interfaces.md §2.6). The rule for
# adding one: the refusing fact is the character's own state or the player's own words —
# an unprepared spell, a target out of reach, ground the land does not have — never the
# plan's choice of ref or param. Those ("no_such_target", "wrong_aim", and every refusal
# that carries no code) are the plan's to fix, and the plan loop retries them. Measured
# in the 2026-09-28 playtest: "I cast burning hands" with nothing prepared went round the
# five-attempt schedule as though a different plan could prepare the spell.
PLAYER_FIXABLE = frozenset({
    "unprepared", "no_slots", "not_known", "not_on_list", "too_high", "ability_too_low",
    "not_your_turn", "no_aim", "out_of_range", "no_line_of_effect", "no_such_object",
    "no_such_weapon", "out_of_reach", "absent_ground",
    # The cast-time choices (lane C): which creature, which energy, which metamagic are the
    # player's to make; a plan that invents one is a choice the player never made.
    "choose_creature", "choose_energy", "metamagic",
    # Feat loop b5-core: a costly material component the character does not carry.
    "no_component"})


class IntentError(ValueError):
    """A malformed or illegal intent. Carries which check rejected it, so the caller can
    decide between a regenerate and a targeted repair."""

    def __init__(self, message: str, check: str = "schema", index: int | None = None,
                 for_a_person: str = "", code: str = "", fix: dict | None = None):
        super().__init__(message)
        self.check = check
        self.index = index
        # The same refusal in a sentence a player reads, when the message itself is
        # written for the model's repair loop (a JSON intent to copy). The combat panel
        # shows errors to a person directly; "" means the message already reads fine.
        self.for_a_person = for_a_person
        # Which refusal this is, as a word a caller can branch on without reading the
        # sentence ("" = uncoded, which is the plan's to fix), and what would fix it —
        # {"kind": "prepare", "spell": id}, {"kind": "go", "place": name}. One stored
        # field and one derived (`fixable_by`), which is how Lane A's "who can fix it"
        # and Lane E's code were unified rather than stored twice.
        self.code = code
        self.fix = fix

    @property
    def fixable_by(self) -> str:
        """"player" when the refusing fact is the character's or the player's words,
        else "plan". Derived from `code`, never stored beside it."""
        return "player" if self.code in PLAYER_FIXABLE else "plan"


@dataclass
class Intent:
    op: str
    actor: str | None = None
    target: str | list[str] | None = None
    because: str = ""
    params: dict = field(default_factory=dict)
    visibility: str = ""
    id: str = ""
    # Engine-owned params the GM supplied and we dropped. Not an error, but the log is
    # the early warning that a prompt has drifted.
    ignored_params: list[str] = field(default_factory=list)
    # Where the number came from — `item:<stock id>`, `spell:<id>`, `ability:<path>/
    # <key>`, `rule:<id>`, `creature:<template>`, `author:cheat`, `author:test` — and
    # the display name the tell uses. Never in `params`, because `parse` treats params
    # as the model's and pops engine-owned keys silently; this is stamped after parse
    # by `Engine.validate(raw, origin=...)`, the one trusted path, so a door's own heal
    # and the model's are distinguishable for the first time. Stage 8, 2026-09-03:
    # measured twice, "I drink my healing potion" with an empty satchel became a bare
    # `heal 1d8+1` — the prompt's own worked example handed back — and the engine
    # applied it, because nothing could tell it from the potion's.
    origin: str = ""
    origin_name: str = ""
    # A poison's save and the harm it gates, tied together (docs/states-effects-tells.md;
    # `Engine._link_gates` stamps them, `Engine._settle_gate` reads them). `gate` is set
    # on the `save`; `gated_by` on each body names that save's token, and `gated_on` says
    # which verdict the body belongs to — "failure" for the poison proper, "success" for
    # the rare poison that still does something to whoever resists it. Until 2026-10-02
    # the jar listed the save and the body side by side and the body landed whatever the
    # save said: a natural 20 on Fortitude against a dragon-flower tincture still took
    # 5 Constitution and left the drinker nauseated. Engine-stamped like `origin`, never
    # in params, and read from the raw list only on the trusted path.
    gate: str = ""
    gated_by: str = ""
    gated_on: str = ""

    def targets(self) -> list[str]:
        if self.target is None:
            return []
        return list(self.target) if isinstance(self.target, list) else [self.target]

    def as_dict(self) -> dict:
        return {
            "id": self.id, "op": self.op, "actor": self.actor, "target": self.target,
            "because": self.because, "params": self.params, "visibility": self.visibility,
            "ignored_params": self.ignored_params,
            "origin": self.origin, "origin_name": self.origin_name,
            "gate": self.gate, "gated_by": self.gated_by, "gated_on": self.gated_on,
        }


# --- Check 1: schema ------------------------------------------------------------------

# Words the GM puts in the manoeuvre slot that are part of attacking rather than a
# manoeuvre of their own. Dropped rather than refused.
NOT_A_MANOEUVRE = {"draw", "swing", "lunge", "strike", "slash", "stab", "thrust",
                   "attack", "charge", "melee"}

# What a model writes in an optional slot it has nothing for. The plan's `declared`
# block lists every attack param as a string property (`prompts._declared_op`), and the
# model fills the ones it has no use for: "none" is the commonest manoeuvre in the
# recordings, 53 of 157 values across 32 of them (2026-09-28). Filed as a weapon, it
# lost turn 1 of two fight audits running, five attempts each on "attack: no such weapon
# 'none'" and then ten minutes waiting on the fallback model. Read as absent, the way a
# structured-output validator maps sentinel strings to None for an optional field.
NULL_WORDS = frozenset({"", "none", "null", "nil", "n/a", "na", "no", "nothing",
                        "false", "-", "—"})

# The body as the weapon, by the name of the blow. "punch" was the manoeuvre in six
# recorded plans, and filed as a weapon it was refused like "none".
UNARMED_WORDS = frozenset({"punch", "punches", "kick", "kicks", "fist", "fists", "jab",
                           "hook", "uppercut", "headbutt", "elbow", "knee", "slap",
                           "unarmed strike", "unarmed attack", "bare hands", "hands"})


def is_null(value) -> bool:
    """Whether a slot's value is the model saying it has nothing to put there."""
    return value is None or (isinstance(value, str)
                             and value.strip().lower() in NULL_WORDS)


# The params that are a yes or a no, wherever they appear.
# `roll` is `extinguish`'s "I roll on the ground" (the +2 smother bonus): written as the
# word "false" it was truthy to `bool()`, so beating at the flames got the roll's +2
# (lane C3's report, 2026-10-07). Every other op's `roll` is engine-owned and popped.
# `defensively` is the cast's (2026-10-09): read at last by the concentration check, and
# "false" written as a word must not cost a caster a spell.
# `coup_de_grace`, `search` and `diversion` joined 2026-11-08 (ponytail audit #5):
# `"coup_de_grace": "false"` parsed as True, an automatic crit and a save-or-die against
# a helpless target. `follow`, `deliberate` and `immersed` are read the same way.
FLAG_PARAMS = frozenset({"full_attack", "power_attack", "drain", "risky", "failed",
                         "thrown", "quoted", "own", "roll", "defensively", "aid", "past",
                         "coup_de_grace", "search", "diversion", "follow", "deliberate",
                         "immersed", "feint", "tumble", "care", "display",
                         "deadly_aim", "combat_expertise", "piranha_strike",
                         "vital_strike", "cleave", "rapid_shot", "flurry",
                         "fighting_defensively", "bloody_assault", "dazing_assault",
                         "stunning_assault", "scorpion_style", "second_chance",
                         "risky_striker", "shield_of_swings",
                         "pinpoint_targeting", "footslasher", "sliding_axe_throw",
                         "furious_finish", "pushing_assault", "dragonslayer", "wingclipper",
                         # Feat loop b4-combat:
                         "death_or_glory", "punch_through", "deadly_finish", "reckless_aim",
                         "butterfly_sting", "two_handed_throw", "hamatulatsu",
                         "cockatrice_strike",
                         # Feat loop b4-maneuver.
                         "tripping_twirl", "feinting_flurry", "gory_finish",
                         "disengage", "squares_off",
                         # Feat loop b5-maneuver.
                         "furys_snare",
                         # Feat loop b6-rules.
                         "stalwart",
                         # Feat loop b7-moves.
                         "tiger_pounce",
                         # Feat loop b7-small.
                         "two_weapon_feint", "impact_bull_rush"})
from .skilluses import OWN_DOORS as _OWN_DOORS  # noqa: E402 — the uses with their own door


def _flag(value) -> bool:
    """A yes/no param, whether the model wrote it as a boolean or as a word."""
    if isinstance(value, str):
        return not (is_null(value) or value.strip().lower() in ("0", "off"))
    return bool(value)


def attack_slots(manoeuvre, weapon) -> tuple[str | None, str | None]:
    """(manoeuvre, weapon) as the model meant them, before either is checked.

    The one reading of the two slots, shared by `judgement.normalize_attacks` (before
    validation) and `parse` (every intent, the NPC turn's included). Before 2026-09-28
    they disagreed: the judgement moved anything not a manoeuvre into `weapon` — its own
    comment promised "anything a weapon lookup knows goes to `weapon`, anything neither
    knows is dropped", and the code never asked the lookup — so "strike", which the
    parser drops as part of attacking, and "intimidate", which the parser turns into a
    check, reached the parser as weapons and were refused. In the recordings: "none" 53,
    "punch" 6, "strike" 4, "throw" 3, "bull_rush" and "dirty_trick" 1 each, every one a
    refusal the correction loop could not teach past.
    """
    w = None if is_null(weapon) else weapon
    if isinstance(w, str) and w.strip().lower() in UNARMED_WORDS:
        w = "unarmed"
    if is_null(manoeuvre):
        # A manoeuvre filed as the weapon. Measured live 2026-09-27: "I shove him back
        # hard" came back as `"weapon": "bull_rush"`, was refused as "no such weapon",
        # and the retry was a plain swing — the shove never reached the engine.
        if isinstance(w, str):
            said = re.sub(r"[_-]+", " ", w).strip().lower()
            said = MANEUVER_ALIASES.get(said, said)
            if said in MANEUVERS:
                return said, None
        return None, w
    m = str(manoeuvre).strip().lower()
    key = MANEUVER_ALIASES.get(m) or MANEUVER_ALIASES.get(m.replace("_", " ")) \
        or m.replace("_", " ")
    key = MANEUVER_ALIASES.get(key, key)
    if key in MANEUVERS:
        return key, w
    if key in NOT_A_MANOEUVRE:
        return None, w
    if key in UNARMED_WORDS:
        return None, w or "unarmed"
    # A skill is the parser's to rewrite into a check (`normalise_raw`), untouched here.
    if normalise_skill(key):
        return m, w
    if _known_weapon(key):
        return None, w or key
    return None, w

# The one word a model reaches for when it means "no circumstance applies", which is
# exactly the case the enum has no room for.
NO_CIRCUMSTANCE = {"neutral", "none", "normal", "average", "standard", "no"}

# Ops the GM invents for a turn that has no mechanics in it. Every one of these was a
# lost turn: the model had decided nothing needed rolling and then said so in a word the
# protocol does not have.
OP_ALIASES = {
    "begin_conversation": "narrate_only", "conversation": "narrate_only",
    "talk": "narrate_only", "speak": "narrate_only", "dialogue": "narrate_only",
    "describe": "narrate_only", "narrate": "narrate_only", "narration": "narrate_only",
    "roleplay": "narrate_only", "none": "narrate_only", "no_action": "narrate_only",
    "wait": "narrate_only", "observe": "narrate_only",
    "end_combat": "end_encounter", "end_fight": "end_encounter",
    "start_encounter": "begin_encounter", "begin_combat": "begin_encounter",
    "skill_check": "check", "ability_check": "check", "saving_throw": "save",
    # Everyday activity, from the live session that died on it: "I want to go to the
    # gym and work out" produced op "exercise" five attempts running. 1e has no
    # exercising mechanic, and an activity with no mechanic is a story turn.
    "exercise": "narrate_only", "train": "narrate_only", "training": "narrate_only",
    "workout": "narrate_only", "work_out": "narrate_only",
    "practice": "narrate_only", "practise": "narrate_only", "spar": "narrate_only",
    "study": "narrate_only", "pray": "narrate_only", "meditate": "narrate_only",
    "shop": "narrate_only", "browse": "narrate_only", "socialize": "narrate_only",
    "socialise": "narrate_only",
}


def normalise_raw(raw: dict) -> dict:
    """Repairs that change what an intent *is*, applied before it is parsed.

    The same shape as `judgement.repair_unknown_refs`: read what the GM plainly meant and
    fix it in code, rather than spending a whole regeneration teaching it a word. Every
    case here was measured on a live turn that died after five attempts.
    """
    if not isinstance(raw, dict):
        return raw

    op = str(raw.get("op", "")).strip().lower()
    if op in OP_ALIASES:
        raw = dict(raw, op=OP_ALIASES[op])
        op = raw["op"]

    # An op the protocol has never heard of, after the aliases have had their say.
    # Two cases, told apart mechanically. A near-miss of a real op is a spelling and
    # snaps to it — "atack" is not a new idea, it is "attack" typed badly. Anything
    # else is the GM naming an activity the engine has no mechanic for, and an
    # activity with no mechanic is a story turn: `narrate_only`, params dropped
    # because the op that owned them is gone. Rejecting instead was measured to cost
    # the whole turn — the model does not learn the op list from being shown it.
    if op and op not in OPS:
        skill = normalise_skill(op)
        near = difflib.get_close_matches(op, list(OPS), n=1, cutoff=0.8)
        if skill:
            # "stealth" or "climb" as an op is a check by another spelling.
            raw = dict(raw, op="check",
                       params={**(raw.get("params") or {}), "skill": skill})
        elif near:
            raw = dict(raw, op=near[0])
        else:
            raw = dict(raw, op="narrate_only", params={})
        op = raw["op"]

    # A check that never says what to roll. The live turn retried "exercise" as
    # `check` with no skill three attempts running. If the reason clause names a
    # skill, that is the roll; otherwise there is nothing to roll and the turn is
    # story, same as above.
    if op == "check":
        params = raw.get("params") or {}
        if not params.get("skill"):
            because = str(raw.get("because") or "")
            found = next((s for w in re.findall(r"[a-z]+", because.lower())
                          if (s := normalise_skill(w))), None)
            if found:
                raw = dict(raw, params={**params, "skill": found})
            else:
                raw = dict(raw, op="narrate_only", params={})

    # A skill in the manoeuvre slot: "manoeuvre": "intimidate" is the GM reaching for
    # demoralising somebody, which in 1e is a skill check and not a manoeuvre at all.
    if op == "attack":
        params = raw.get("params") or {}
        man = str(params.get("manoeuvre", "")).strip().lower()
        if man and man not in MANEUVERS and man not in MANEUVER_ALIASES:
            skill = normalise_skill(man)
            if skill:
                kept = {k: v for k, v in params.items()
                        if k not in ("manoeuvre", "full_attack", "weapon", "power_attack",
                                     "coup_de_grace", "lethality")}
                raw = dict(raw, op="check", params={**kept, "skill": skill})
    return raw


def parse(raw: dict, index: int = 0) -> Intent:
    if not isinstance(raw, dict):
        raise IntentError(f"intent {index} is not an object", "schema", index)

    raw = normalise_raw(raw)
    op = str(raw.get("op", "")).strip().lower()
    if op not in OPS:
        raise IntentError(
            f"unknown op {op!r}; expected one of {sorted(OPS)}", "schema", index
        )

    required, optional, default_vis = OPS[op]
    params = raw.get("params") or {}
    if not isinstance(params, dict):
        raise IntentError(f"{op}: params must be an object", "schema", index)

    # Scoped to the op, not global. The table is a courtesy — the GM writes "against"
    # and means `opposed_by` on a check — but applied to every op it silently renames a
    # param another op legitimately declares: `defence` declares `against`, and the
    # alias took it away and then refused the intent for missing it. An alias fires
    # only when the op actually wants the target and does not itself declare the word.
    declared = set(required) | set(optional)
    # Who somebody is, however the model spelled the field. Measured live 2026-09-25:
    # `introduce` came back with `description` and `kind` and no `who` on three attempts
    # across two turns, each refused and retried. For this op alone — `move` declares
    # `who` as a ref, and `rest` and `guard` declare `kind` — the first descriptive field
    # is the person, and the rest are that description said again.
    if op == "introduce":
        described = ("description", "name", "role", "kind", "person", "npc", "character")
        if params.get("who") in (None, ""):
            for key in described:
                if params.get(key):
                    params["who"] = params[key]
                    break
        for key in described:
            params.pop(key, None)
    for said, means in PARAM_ALIASES.items():
        if said in params and means not in params                 and means in declared and said not in declared:
            params[means] = params.pop(said)

    missing = [p for p in required if params.get(p) in (None, "")]
    if missing:
        raise IntentError(
            f"{op}: missing required param(s) {', '.join(missing)}", "schema", index
        )

    # Ahead of the engine-owned pop on purpose: that set IGNORES, it does not refuse,
    # and provenance is the one thing a model asserting it must be told about.
    if "origin" in params or "origin_name" in params:
        raise IntentError(
            f"{op}: origin is the engine's to stamp, never yours. Name the document "
            f"instead: use_item item=<id> for a jar, cast spell=<id> for a spell, "
            f"use_ability ability=<name> for a power.", "schema", index)

    if op == "give" and {"price", "cost"} & set(params):
        # A give carries no price (audit #24, 2026-11-07): the price was taken before
        # anything moved, the seller was never paid, and a model priced a 300 gp sword at
        # a copper. A sale is the trade ops', which price it from the tables.
        raise IntentError(
            "give: a give has no price. Buying from somebody is buy item=<thing> "
            "from_=<seller>; selling is sell item=<thing> to=<buyer>; the engine prices "
            "both. Coin handed over on its own is give item=<coin> count=<n>.",
            "schema", index)
    unknown = set(params) - set(required) - set(optional)
    # The door and the knock are the engine's to decide, and a model that writes the
    # outcome in ("success": true) is ignored, not refused. Measured live 2026-09-27:
    # `break_in` with `success` cost an attempt, and the repair after it invented a thug
    # called "new" out of the ref the second attempt reached for.
    if op in ("break_in", "call_on"):
        ignored = sorted(unknown)
        for key in ignored:
            params.pop(key, None)
        unknown = set()
    else:
        ignored = sorted(unknown & ENGINE_OWNED_PARAMS)
    for key in ignored:
        params.pop(key, None)
    unknown -= set(ignored)
    if unknown:
        raise IntentError(
            f"{op}: unknown param(s) {', '.join(sorted(unknown))}. "
            f"{op} takes "
            f"{', '.join(sorted((set(required) | set(optional)) - CODE_ONLY_PARAMS)) or 'no params'}.",
            "schema", index,
        )

    visibility = str(raw.get("visibility") or default_vis).strip().lower()
    visibility = VISIBILITY_ALIASES.get(visibility, visibility)
    if visibility not in VISIBILITIES:
        raise IntentError(
            f"{op}: visibility is {VISIBILITIES[0]!r} (the player rolls it) or "
            f"{VISIBILITIES[1]!r} (the engine rolls it), got {visibility!r}",
            "schema", index,
        )

    target = raw.get("target")
    if isinstance(target, list):
        target = [normalise_ref(t) for t in target]
        # One ref in a list is that ref. Handlers that take one target key the roster
        # with it, and `["c1"]` was `TypeError: unhashable type: 'list'` at resolution.
        if len(target) == 1:
            target = target[0]
    else:
        target = normalise_ref(target)

    # A ref is a string. A list or a number as the actor reached `scene.actors[...]` in
    # every op that reads it — `TypeError: unhashable type` or `KeyError: 3`, a 500
    # where the model needed a sentence (review 2026-11-11, finding 5).
    actor = normalise_ref(raw.get("actor"))
    if actor is not None and not isinstance(actor, str):
        raise IntentError(
            f"{op}: actor is one ref, a string like \"pc\" or \"c1\" — got {actor!r}. "
            f"Several people acting is one intent each.", "schema", index)

    intent = Intent(
        op=op,
        actor=actor,
        target=target,
        because=str(raw.get("because") or "").strip(),
        params=params,
        visibility=visibility,
        id=str(raw.get("id") or f"i{index + 1}"),
        ignored_params=ignored,
    )
    _check_params(intent, index)
    return intent


def _check_params(intent: Intent, index: int) -> None:
    """Per-op value checks. Closed vocabularies are checked here rather than trusted,
    because a closed vocabulary the code does not enforce is just a suggestion."""
    p, op = intent.params, intent.op
    # A yes/no param the model wrote as a word is read as one. `bool("false")` is True,
    # and the engine reads every one of these with `bool()` — `drain: "false"` would have
    # made ability damage permanent. The plan's `declared` block typed them all as
    # strings (`prompts._declared_op`, now booleans); the intents list types no params
    # at all. Not yet seen in a recording: the null words in `manoeuvre` were.
    for key in FLAG_PARAMS & set(p):
        p[key] = _flag(p[key])

    if op == "check":
        raw_skill = str(p["skill"]).strip().lower()
        # Attacking is not a skill check in 1e, and the model reaches for one. Say so,
        # rather than making it guess from a list that will never contain the answer.
        if raw_skill in ("attack", "melee", "melee attack", "ranged attack", "to hit",
                         "weapon", "combat", "strike", "hit"):
            raise IntentError(
                "check: attacking is not a skill check. Use "
                '{"op": "attack", "actor": "...", "target": "..."} — the engine works '
                "out the attack bonus, the target's AC and the damage from the sheets.",
                "schema", index,
            )
        if raw_skill in ("initiative", "init", "reflexes"):
            raise IntentError(
                "check: initiative is not a skill check. Use "
                '{"op": "begin_encounter", "params": {"sides": {"pc": ["pc"], '
                '"them": ["<ref>"]}}} — the engine rolls initiative for everyone.',
                "schema", index,
            )
        skill = normalise_skill(raw_skill)
        if skill is None:
            # A plain ability check — "strength" — names an ability, not a skill, and
            # is canonicalised to its full word so the tell and the popup read
            # "Strength check" (`tables.ability_check_of`).
            from .tables import ABILITY_FULL, ability_check_of

            ability = ability_check_of(raw_skill)
            if ability:
                skill = ABILITY_FULL[ability].lower()
        if skill is None:
            raise IntentError(
                f"check: {raw_skill!r} is not a Pathfinder 1e skill."
                + _suggest(raw_skill, SKILLS)
                + f" The skills are: {', '.join(sorted(SKILLS))}; a plain ability check "
                f"names the ability (\"strength\").",
                "schema", index,
            )
        p["skill"] = skill
        # Aid Another (CRB p.86): `aid` with the `target` the person helped, whose own
        # check the effort is. The helper's DC is the book's 10; `dc` is the difficulty of
        # the task itself, which the helped person rolls against.
        if p.get("aid"):
            helped = [t for t in intent.targets() if t and t != intent.actor]
            if not helped:
                raise IntentError(
                    "check: aid helps somebody else's effort. Name them with \"target\" "
                    "(their ref), and keep \"dc\" for how hard their task is.",
                    "schema", index)
            if p.get("opposed_by"):
                raise IntentError(
                    "check: aid is help with somebody's own check, never a contest. Drop "
                    "opposed_by.", "schema", index)
        if p.get("opposed_by"):
            ob = p["opposed_by"]
            if not isinstance(ob, dict) or "ref" not in ob or "skill" not in ob:
                raise IntentError(
                    "check: opposed_by needs {ref, skill}", "schema", index
                )
            raw_os = str(ob["skill"]).strip().lower()
            os_ = normalise_skill(raw_os)
            if os_ is None:
                raise IntentError(
                    f"check: {raw_os!r} is not a Pathfinder 1e skill and cannot oppose "
                    f"a check." + _suggest(raw_os, SKILLS)
                    + " To have someone resist by noticing, oppose with 'perception'.",
                    "schema", index,
                )
            ob["skill"] = os_
            ob["ref"] = normalise_ref(ob.get("ref"))
        # Talking somebody round is the exception, and it is the engine's DC rather than
        # a missing one: Diplomacy or Intimidate aimed at a named person is resolved
        # against the Core Rulebook's own table — 25/20/15/10/0 by their attitude plus
        # their Charisma, or 10 + Hit Dice + Wisdom for a threat (`rules/attitude.py`).
        # A band named here would be the plan setting the price of changing a mind.
        social = (p.get("skill") in ("diplomacy", "intimidate")
                  and intent.targets() and not p.get("opposed_by") and not p.get("aid"))
        if social and p.get("dc"):
            raise IntentError(
                f"check: the DC for {p['skill']} on a named person is the engine's — "
                f"the book sets it from their attitude and their own scores. Drop the "
                f"dc and keep the target.", "legality", index)
        from .morale import DEMANDS

        if p.get("demand") not in (None, "", *DEMANDS) or (
                p.get("demand") and p.get("skill") != "intimidate"):
            raise IntentError(f"check: demand is one of {', '.join(DEMANDS)}, and only on "
                              f"an intimidate check.", "schema", index)
        # A search: Perception against whatever is hidden here, at the hiding's own DC —
        # the engine's (`Engine._search`, rules/awareness.py), so a band is refused.
        search = p.get("search")
        if search and p.get("skill") != "perception":
            raise IntentError("check: only perception searches. Drop search, or make the "
                              "skill perception.", "schema", index)
        if search and (p.get("dc") or p.get("opposed_by")):
            raise IntentError("check: a search is rolled against what is hidden, at its "
                              "own DC. Drop the dc and opposed_by and keep search.",
                              "schema", index)
        # Taking 10 or 20 (CRB p.86), the reader's closed answer on a search
        # (`acts_to_ops._search`); whether it may be taken here is the engine's.
        if p.get("take") not in (None, "", 10, 20, "10", "20") or (
                p.get("take") not in (None, "") and not search):
            raise IntentError("check: take is 10 or 20, and only on a search.",
                              "schema", index)
        # What a search is for (playtest 2026-11-20 #19): the player's own words for it
        # and the reader's closed kind (`interpret.SEEKING`), answered by the engine.
        if (p.get("sought") or p.get("seeking")) and not search:
            raise IntentError("check: sought and seeking are only on a search.",
                              "schema", index)
        if p.get("pace") not in (None, "", "half", "full") or (
                p.get("pace") and p.get("skill") != "stealth"):
            raise IntentError('check: pace is "half" or "full", and only on a stealth '
                              "check.", "schema", index)
        diversion = p.get("diversion")
        if diversion and p.get("skill") != "bluff":
            raise IntentError("check: a diversion is a bluff. Make the skill bluff, or "
                              "drop diversion.", "schema", index)
        if diversion and (p.get("dc") or p.get("opposed_by")):
            raise IntentError("check: a diversion is rolled against every watcher's "
                              "sense motive, by the engine. Drop the dc and opposed_by "
                              "and keep diversion.", "schema", index)
        # A use with its own row is rolled at the row's DC (rules/skilluses.py OWN_DOORS):
        # it needs nothing to beat from the plan, and a plan's number beside it is refused.
        # Feat loop b6-rules: one flag may be a use of two skills (Antagonize's Diplomacy
        # or Intimidate): the skill named wins.
        own = next(((sk, flag) for (sk, flag) in _OWN_DOORS
                    if p.get(flag) and sk == p.get("skill")), None) \
            or next(((sk, flag) for (sk, flag) in _OWN_DOORS if p.get(flag)), None)
        if own and own[0] != p.get("skill"):
            raise IntentError(f"check: {own[1]} is a use of {own[0]}. Make that the skill, "
                              f"or drop {own[1]}.", "schema", index)
        if own and (p.get("dc") or p.get("opposed_by")):
            raise IntentError(f"check: {own[1]} is rolled at its own DC, by the engine. Drop "
                              f"the dc and opposed_by and keep {own[1]}.", "schema", index)
        # A body or movement use (rules/bodyskills.py USES): a closed word per skill, and
        # the fiction's one scalar for it in whole feet, bounded as the hazard's slot is.
        from .bodyskills import USES as _BODY_USES, WINDS as _WINDS

        body_use = str(p.get("use") or "").strip().lower()
        allowed = _BODY_USES.get(str(p.get("skill") or "").strip().lower(), ())
        if body_use and body_use not in allowed:
            # "none" is the sampler's word for a plain check (gm/prompts.py `_declared_op`
            # asks the use of every declared check whose skill the words did not name),
            # and a use of another skill is the same plain check: dropped, never a turn
            # sent back to be written again for a word that changes nothing else.
            p.pop("use", None)
            body_use = ""
        elif body_use:
            p["use"] = body_use
        for key, top in (("distance_ft", 100), ("height_ft", 500)):
            if p.get(key) in (None, ""):
                continue
            try:
                feet = int(p[key])
            except (TypeError, ValueError):
                raise IntentError(f"check: {key} is a whole number of feet.", "schema",
                                  index) from None
            if not 0 <= feet <= top:
                raise IntentError(f"check: {key} is from 0 to {top} feet.", "schema", index)
            p[key] = feet
        if p.get("wind") and str(p["wind"]) not in _WINDS:
            raise IntentError(f"check: wind is one of {', '.join(_WINDS)}.", "schema", index)
        # Handle Animal's closed words (rules/animals.py): a trick of the book's twelve, a
        # purpose of its seven, and `at` a ref. Only on a Handle Animal check.
        if p.get("trick") or p.get("purpose") or p.get("at"):
            from . import animals as _animals

            if p.get("skill") != "handle animal":
                for key in ("trick", "purpose", "at"):
                    p.pop(key, None)
            else:
                trick = "-".join(str(p.get("trick") or "").lower().split())
                if trick in ("", "none"):
                    p.pop("trick", None)
                elif trick not in _animals.tricks():
                    raise IntentError(f"check: trick is one of "
                                      f"{', '.join(_animals.tricks())}.", "schema", index)
                else:
                    p["trick"] = trick
                purpose = " ".join(str(p.get("purpose") or "").lower().replace("-", " ")
                                   .split())
                if purpose in ("", "none"):
                    p.pop("purpose", None)
                elif purpose not in _animals.purposes():
                    raise IntentError(f"check: purpose is one of "
                                      f"{', '.join(_animals.purposes())}.", "schema", index)
                else:
                    p["purpose"] = purpose
                if p.get("at") in ("", "none", None):
                    p.pop("at", None)
                else:
                    p["at"] = normalise_ref(p["at"])
        if not p.get("dc") and not p.get("opposed_by") and not social and not search \
                and not diversion and not own and not body_use                 and str(p.get("skill") or "").strip().lower() not in ("climb", "handle animal"):
            # (A climb may name no DC: one under way goes on at its wall's, and a fresh one
            # is the book's 15, "adequate handholds and footholds" — rules/bodyskills.py.)
            raise IntentError(
                "check: a check needs something to beat. Add either "
                '"dc": {"band": "tough"} (one of ' + ", ".join(DC_BANDS) + "), or "
                '"opposed_by": {"ref": "<a ref in the scene>", "skill": "perception"} '
                "when someone is actively resisting. To talk somebody round, name them "
                'with "target" and the engine reads the DC off them.',
                "schema", index,
            )

    elif op == "save":
        save = str(p["save"]).strip().lower()
        aliases = {"fortitude": "fort", "reflex": "ref"}
        save = aliases.get(save, save)
        if save not in SAVES:
            raise IntentError(f"save: no such save {save!r}", "schema", index)
        p["save"] = save
        # A branch is {damage, type, condition, rounds} and `_op_save` reads it with
        # `.get`. "shaken" where the object belongs was `AttributeError: 'str' object has
        # no attribute 'get'` at resolution, and a list as the condition died in
        # `add_condition` (review 2026-11-11, finding 5). A bare condition name is read
        # as exactly that; anything else is refused with the shape named.
        for branch in ("on_failure", "on_success"):
            got = p.get(branch)
            if got in (None, "", {}):
                continue
            if isinstance(got, str) and got.strip().lower() in CONDITIONS:
                got = p[branch] = {"condition": got.strip().lower()}
            if not isinstance(got, dict) or not isinstance(
                    got.get("condition") or "", str):
                raise IntentError(
                    f"save: {branch} is an object naming one condition, like "
                    f"{{\"condition\": \"shaken\"}} — got {p[branch]!r}. Leave it out "
                    f"when nothing follows the save.", "schema", index)

    elif op == "attack":
        # "none" in either slot is nothing in it (`NULL_WORDS`), and "punch" as a weapon
        # is the unarmed strike (`UNARMED_WORDS`) — the same reading `attack_slots` gives
        # the plan before validation, here for every intent the NPC turn's included.
        if is_null(p.get("weapon")):
            p.pop("weapon", None)
        elif str(p["weapon"]).strip().lower() in UNARMED_WORDS:
            p["weapon"] = "unarmed"
        if is_null(p.get("manoeuvre")):
            p.pop("manoeuvre", None)
        elif str(p["manoeuvre"]).strip().lower() in UNARMED_WORDS:
            p.pop("manoeuvre")
            p.setdefault("weapon", "unarmed")
        w = p.get("weapon")
        if w and not _known_weapon(w):
            # The list used to be printed in full, which was reasonable at eleven weapons
            # and is 456 names of noise now. A near-miss suggestion is what the model can
            # actually act on.
            from .weapons import all_weapons

            raise IntentError(
                f"attack: no such weapon {w!r}."
                + _suggest(str(w), all_weapons())
                + " Carried weapons are named on the sheet.",
                "schema", index,
            )
        if w:
            p["weapon"] = str(w).strip().lower()
        p.setdefault("full_attack", False)
        man = p.get("manoeuvre")
        if man:
            key = str(man).strip().lower()
            # "bull_rush" and "dirty_trick": the model's snake_case, once each in the
            # recordings, refused as not being manoeuvres.
            key = MANEUVER_ALIASES.get(key) or key.replace("_", " ")
            key = MANEUVER_ALIASES.get(key, key)
            # "draw", "swing", "lunge" — things that are simply part of making an attack
            # rather than manoeuvres. Measured live: `"manoeuvre": "draw"` was the first
            # of five failed attempts on a turn that then died. The param is dropped; a
            # manoeuvre that is really a *skill* is rewritten a step earlier, in
            # `normalise_raw`.
            if key in NOT_A_MANOEUVRE:
                p.pop("manoeuvre", None)
            elif key not in MANEUVERS:
                raise IntentError(
                    f"attack: {man!r} is not a combat manoeuvre."
                    + _suggest(key, MANEUVERS)
                    + f" The manoeuvres are: {', '.join(sorted(MANEUVERS))}.",
                    "schema", index,
                )
            else:
                p["manoeuvre"] = key
        # The two words 1e has, and the spellings that mean them. Anything else is
        # refused with both named: a lethality the engine guessed at would be a -4 on
        # the player's roll that nobody asked for.
        leth = p.get("lethality")
        if leth in (None, ""):
            p.pop("lethality", None)
        else:
            said = str(leth).strip().lower().replace("-", "").replace(" ", "")
            said = _LETHALITY_SPELLINGS.get(said, said)
            if said not in LETHALITIES:
                raise IntentError(
                    f"attack: lethality is 'lethal' or 'nonlethal', not {leth!r} — "
                    f"leave it out and the weapon deals what it deals.",
                    "schema", index)
            p["lethality"] = said
        # Which swing of a full attack this is. Unvalidated, it reached
        # `whole[min(int(it), len(whole) - 1)]` in the engine, where a non-numeric value
        # raised inside resolution — a 500 rather than a refusal the model could act on.
        if p.get("iteration") not in (None, ""):
            p["iteration"] = _bounded(
                p["iteration"], 0, 15, index,
                "attack: iteration is which swing of a full attack this is, counting "
                "from 0")
        # A dirty trick's one condition, the attacker's choice among the six the APG
        # allows. Refused here rather than defaulted in the engine, so "blind him" that
        # arrives as "blindness" is repaired by the model instead of quietly dazzling.
        if p.get("trick") not in (None, ""):
            tricks = MANEUVERS["dirty trick"]["tricks"]
            said = str(p["trick"]).strip().lower()
            if said not in tricks:
                raise IntentError(
                    f"attack: a dirty trick's trick is one of {', '.join(tricks)}; "
                    f"{p['trick']!r} is not." + _suggest(said, tricks),
                    "schema", index)
            p["trick"] = said
        # Where a reposition puts its target — the attacker's choice.
        if p.get("square") not in (None, ""):
            p["square"] = _square(p["square"], op, index)
        # Code's own slot (`judgement.check_the_target` parks candidate refs here). A
        # model's `"undecided": true` was `TypeError: 'bool' object is not iterable` in
        # `_op_attack`; anything that is not a list says nothing, like any other
        # engine-owned key a model fills in.
        if not isinstance(p.get("undecided"), (list, tuple, type(None))):
            p.pop("undecided")

    elif op == "cast":
        # The missed copy of the attack and move fix: `areas.aim_of` reads the square
        # with `int(v) for v in tuple(square)`, so "5,3" was `ValueError: invalid literal
        # for int()` out of validate — a 500, not a refusal (review 2026-11-11).
        if p.get("square") not in (None, "", [], ()):
            p["square"] = _square(p["square"], op, index)
        # The aim's grammar is closed, and checked here so a malformed one is the plan's
        # to repair with the forms named, rather than a guess the engine makes later.
        if p.get("aim") not in (None, ""):
            from . import areas

            said = " ".join(str(p["aim"]).split())
            if not areas.valid(said):
                raise IntentError(
                    f"cast: aim {p['aim']!r} is not an aim. A creature is ref:<ref>, the "
                    f"caster is self, a direction is dir:n|ne|e|se|s|sw|w|nw|up|down, a "
                    f"square is point:<x>,<y>, a thing here is object:<its name>.",
                    "schema", index)
            p["aim"] = said

    elif op == "journey" and p.get("out") not in (None, ""):
        # How the party goes out to a ship lying off a shore with no docks (owner ruling
        # 2026-11-14): by boat, the default, or swimming. A closed word, as a pace is.
        said = str(p["out"]).strip().lower()
        if said not in JOURNEY_OUT:
            raise IntentError(
                f"journey: out {p['out']!r} is not a way out to a ship. It is one of "
                f"{', '.join(JOURNEY_OUT)}; leave it out to take the boat.", "schema", index)
        p["out"] = said

    elif op == "travel":
        # A closed word, refused with the words named rather than read as a walk: a
        # "canter" the engine quietly walked would be a horse the player paid for and
        # never rode. The journey's aliases ("on horseback", "at a gallop") are accepted.
        if p.get("pace") not in (None, ""):
            from . import journey

            said = journey.pace_of(p["pace"])
            if not said:
                raise IntentError(
                    f"travel: pace {p['pace']!r} is not a pace. It is one of "
                    f"{', '.join(journey.PACES)}; leave it out to walk.", "schema", index)
            p["pace"] = said

    elif op == "defence":
        kinds = ("damage_reduction", "immunity", "resistance", "vulnerability")
        raw = str(p.get("kind", "")).strip().lower().replace(" ", "_")
        if raw not in kinds:
            raise IntentError(
                f"defence: {p.get('kind')!r} is not a kind of defence."
                + _suggest(raw, kinds)
                + f" The kinds are: {', '.join(kinds)}.",
                "schema", index)
        p["kind"] = raw
        # Three of the four are AGAINST something and one is not: damage reduction is
        # an amount and what bypasses it, with no damage type attached, so requiring
        # `against` for every kind refused the only one that cannot have it.
        if raw != "damage_reduction" and not str(p.get("against", "") or "").strip():
            raise IntentError(
                f"defence: {raw} needs `against` — what it protects from, like "
                f"\"fire\" or \"poison\". Only damage_reduction has none.",
                "schema", index)
        if raw == "damage_reduction" and not p.get("amount"):
            raise IntentError(
                "defence: damage_reduction needs an amount — how many points it stops.",
                "schema", index)
        if p.get("amount") not in (None, ""):
            p["amount"] = _bounded(
                p["amount"], 0, 1000, index,
                "defence: amount is how many points it stops")

    elif op == "buff":
        # A closed vocabulary the code does not enforce is just a suggestion, and this
        # one decides whether two bonuses stack: an unrecognised type would fall to
        # untyped, which stacks with everything, so a typo would silently double a
        # number rather than being refused.
        raw = str(p.get("bonus_type", "") or "").strip().lower()
        if raw:
            from .effectspec import VOCAB

            allowed = {o["id"] for o in VOCAB["bonus_type"]}
            fixed = {"armor": "armour", "natural armor": "natural armour"}.get(raw, raw)
            if fixed not in allowed:
                raise IntentError(
                    f"buff: {p['bonus_type']!r} is not a bonus type."
                    + _suggest(raw, allowed)
                    + f" The types are: {', '.join(sorted(allowed))}.",
                    "schema", index)
            p["bonus_type"] = fixed

    elif op == "give":
        # The purse is the engine's in both directions, and that has to hold at the
        # intent layer too: `count` was `max(1, int(...))` in the engine with no ceiling,
        # so one model-authored number could mint a million gold pieces into a campaign
        # whose whole economy is hand-priced. Bounded like `spawn.count`, and generously
        # — a sack of forty arrows is a real thing to hand over.
        if p.get("count") not in (None, ""):
            p["count"] = _bounded(
                p["count"], 1, 500, index,
                "give: count is how many of the item change hands")

    elif op in ("sell", "buy"):
        # `give`'s bound, for the two ops that had none: the handlers read
        # `max(1, int(count))`, and "two" was a ValueError at resolution — a 502 and the
        # player's line lost (review 2026-11-11, finding 5).
        # A bulk trade good (`cargo:<row>`, rules/trade.py) is counted in pounds and heads,
        # and 500 was 500 lb of iron: asked for 600 at the counter, the party got 500 and
        # nothing said so (live, 2026-11-15). Nothing mints there — the purse, the
        # market's stock and appetite and the lots held bound it in the engine — so the
        # ceiling only keeps the number a number.
        cargo = str(p.get("item") or "").strip().lower().startswith("cargo:")
        if p.get("count") not in (None, ""):
            p["count"] = _bounded(
                p["count"], 1, CARGO_COUNT_MAX if cargo else 500, index,
                f"{op}: count is how many of the item change hands")

    elif op == "blood_pool":
        if p.get("amount") not in (None, ""):
            p["amount"] = _bounded(
                p["amount"], 1, 1000, index,
                "blood_pool: amount is how much blood is in the pool")
        if p.get("at") not in (None, "", [], ()):
            p["at"] = _square(p["at"], op, index)

    elif op == "spend_pools":
        # "all" is the op's own word (Hemorrhagic Eruption) and stays a word. The ceiling
        # is no rule: the handler takes `mine[:count]`, so it only keeps a number a number.
        if p.get("count") not in (None, "") \
                and str(p["count"]).strip().lower() != "all":
            p["count"] = _bounded(
                p["count"], 1, 1000, index,
                "spend_pools: count is how many pools are spent, or \"all\"")

    elif op == "quest":
        # `_op_quest` splits a string and iterates a list; `"objectives": 3` was
        # `TypeError: 'int' object is not iterable` at resolution.
        if not isinstance(p["objectives"], (str, list, tuple)):
            raise IntentError(
                "quest: objectives is a list of sentences, one per thing to be done — "
                f"got {p['objectives']!r}", "schema", index)

    elif op == "condition":
        # `states.touches_the_mind` iterates the descriptors: `true` was a TypeError out
        # of validate, and a bare string was read letter by letter, so "mind-affecting"
        # as a string named no descriptor at all.
        desc = p.get("descriptors")
        if isinstance(desc, str):
            p["descriptors"] = [desc]
        elif not isinstance(desc, (list, tuple, type(None))):
            raise IntentError(
                "condition: descriptors is a list of words, like [\"mind-affecting\", "
                f"\"fear\"] — got {desc!r}", "schema", index)

    elif op in ("forage", "prospect", "gather"):
        # Every op through the one gathering door (`Engine._gather`) runs the same hour
        # loop, so every one takes the same bound: prospect had none at all until the
        # door was shared (2026-10-06), the copy this comment's rule never reached.
        #
        # Bounded on the browser path and bounded in the injector; unbounded on the one
        # path the model actually uses, where it drives the loop the op runs. A day is
        # already an enormous forage — `_op_forage` refuses company for a reason.
        # 48 is the injector's own ceiling (gm/judgement.py), not a new number: two
        # paths already bounded this and the one the model uses did not, so matching
        # them is the fix rather than inventing a third answer. It must stay above a
        # day, because the survival rules are built to be exercised past one — a
        # thirty-hour forage is how the awake clock's checks get tested at all.
        if p.get("hours") not in (None, ""):
            p["hours"] = _bounded(
                p["hours"], 1, 48, index,
                f"{op}: hours is how long is spent on the ground, 1 to 48")

    elif op == "move":
        # Optional now (see the op table): a zone word the fiction never contains is
        # not worth a rejected turn. Given, it must still be one of the three.
        zone = str(p.get("zone") or "").strip().lower()
        if zone and zone not in ZONES:
            raise IntentError(
                f"move: zone must be one of {ZONES}, got {zone!r}", "schema", index
            )
        if zone:
            p["zone"] = zone
        else:
            p.pop("zone", None)
        if p.get("square") not in (None, ""):
            p["square"] = _square(p["square"], "move", index)
        else:
            # An empty square is no square: left in, `""` reached the board's bounds
            # check as an IndexError out of validate.
            p.pop("square", None)

    elif op == "guard":
        kind = str(p.get("kind", "redirect")).strip().lower()
        if kind not in GUARD_KINDS:
            raise IntentError(
                f"guard: kind must be one of {sorted(GUARD_KINDS)}, got {kind!r}."
                + _suggest(kind, GUARD_KINDS),
                "schema", index,
            )
        p["kind"] = kind

    elif op == "advance_time":
        unit = str(p["unit"]).strip().lower().rstrip("s")
        if unit not in TIME_UNITS:
            raise IntentError(
                f"advance_time: unit must be one of {TIME_UNITS}, got {unit!r}",
                "schema", index,
            )
        p["unit"] = unit
        # Bounded, and never negative. `amount` was a bare `int()` with no floor and no
        # ceiling, and the engine hands it to `tick_effects`, whose body is
        # `e.rounds_left -= rounds` — so a negative advance rewound the world clock past
        # market days already sold AND *extended* every timed effect on every actor in
        # the scene. The ceiling is a year in the unit asked for, which is far past any
        # honest turn and short of the numbers that make the tick loop meaningless.
        ceiling = {"round": 100_000, "minute": 10_000, "hour": 8_760, "day": 365}[unit]
        p["amount"] = _bounded(
            p["amount"], 0, ceiling, index,
            f"advance_time: amount is how much time passes, 0 to {ceiling} {unit}s")

    elif op == "rest":
        kind = str(p.get("kind", "night")).strip().lower()
        aliases = {"sleep": "night", "night's rest": "night", "full night": "night",
                   "long rest": "night", "overnight": "night", "camp": "night",
                   "bed": "bed rest", "bedrest": "bed rest", "full day": "bed rest",
                   "day": "bed rest", "complete bed rest": "bed rest"}
        kind = aliases.get(kind, kind)
        if kind not in ("night", "bed rest"):
            raise IntentError(
                f"rest: {p.get('kind')!r} is not a kind of rest. A night is eight hours "
                f"and heals your level in hit points; bed rest is a full day and night "
                f"and heals twice that.",
                "schema", index,
            )
        p["kind"] = kind
        if p.get("until") is not None:
            if not isinstance(p["until"], str):
                raise IntentError(
                    "rest: until is the time to wake in words, like \"until dawn\" — got "
                    f"{p['until']!r}", "schema", index)
            p["until"] = " ".join(p["until"].split())[:60]

    elif op == "spawn":
        # Validation has to cover everything resolution accepts. It did not here, and an
        # invented template ("bravo") reached the bestiary and raised UnknownTemplate as
        # a 500 — the same shape of gap as the bare-string DC.
        from . import bestiary

        raw_t = str(p["template"]).strip().lower()
        # A retired id resolves for a save and never for a new creature (`bestiary.retired`):
        # asked through `lookup` alone, "grue" spawned the CR 12 shining child it now lands on.
        if bestiary.lookup(raw_t) is None or bestiary.retired(raw_t):
            # Nearest matches, never the whole list. Naming all four templates was the
            # helpful thing to do; naming every creature is a wall of text, and a
            # model reading it loses the turn it was in the middle of.
            raise IntentError(
                f"spawn: no creature {p['template']!r}." + bestiary.suggestion(raw_t),
                "schema", index,
            )
        p["template"] = raw_t
        try:
            p["count"] = max(1, min(12, int(p.get("count", 1) or 1)))
        except (TypeError, ValueError, OverflowError):
            raise IntentError("spawn: count must be a number", "schema", index) from None

    elif op == "introduce":
        # "merchant_with_herbs" is a ref-shaped description (live, 2026-09-25): words.
        who = " ".join(str(p["who"] or "").replace("_", " ").split())
        # Clipped, not refused: a sentence where a few words belong cost an attempt live
        # (2026-09-25), and its first words are the description anyway.
        if len(who) > 80:
            who = who[:80].rsplit(" ", 1)[0].rstrip(",;:—- ")
        if not who:
            raise IntentError(
                "introduce: who is the few words the scene will call this person by — "
                "'old woman mending nets', 'a porter with a split lip'", "schema", index)
        p["who"] = who
        try:
            p["count"] = max(1, min(len(INTRODUCED_REFS), int(p.get("count", 1) or 1)))
        except (TypeError, ValueError, OverflowError):
            raise IntentError("introduce: count must be a number", "schema",
                              index) from None
        # Read, not refused. Measured live 2026-09-25: `"how": "already_there"` cost a whole
        # attempt on a param whose only choice is "new, or somebody standing here". A word
        # of arriving means arrives; anything else is the safe reading, already here.
        how = str(p.get("how") or "already_here").strip().lower().replace(" ", "_")
        p["how"] = ("arrives" if re.match(r"(?:arriv|enter|come|comes|coming|walk|new)", how)
                    else "already_here")
        if p.get("template"):
            from . import bestiary

            raw_t = str(p["template"]).strip().lower()
            if bestiary.lookup(raw_t) is None or bestiary.retired(raw_t):
                raise IntentError(
                    f"introduce: no creature {p['template']!r}." + bestiary.suggestion(raw_t),
                    "schema", index)
            p["template"] = raw_t
        if p.get("trade"):
            # A trade word the occupation table knows, or none: read, never refused.
            from . import lives

            trade = " ".join(str(p["trade"]).split()).lower()[:40]
            if lives.occupation_for(trade) is None:
                p.pop("trade", None)
            else:
                p["trade"] = trade

    elif op in ("judge", "mend"):
        p["item"] = " ".join(str(p.get("item") or "").split())[:80]
        if not p["item"]:
            raise IntentError(f"{op}: item is the carried thing, by its name", "schema", index)

    elif op == "trade_lore":
        # A closed word, read rather than refused: anything that is not plainly basic is
        # a complex question, which is the CRB's "15 or higher".
        p["depth"] = "basic" if str(p.get("depth") or "").strip().lower() in (
            "basic", "easy", "simple", "common") else "complex"
        p["trade"] = " ".join(str(p.get("trade") or "").split())[:40]

    elif op == "work":
        # A model-authored count, held to the two stints the row offers: a day, or a week
        # (anything past a day is the week). Never a number of days the plan invents.
        days = _bounded(p.get("days") or 1, 1, 30, index,
                        "work: days is how long is worked, a day or a week")
        p["days"] = 1 if days < 2 else 7
        skill = base_skill(str(p.get("skill") or ""))
        p["skill"] = skill if skill in ("craft", "profession") else ""
        p["trade"] = " ".join(str(p.get("trade") or "").split())[:40]
        if p.get("job"):
            p["job"] = str(p["job"]).strip()[:80]

    elif op == "job":
        do = str(p.get("do") or "").strip().lower()
        if do not in JOB_DOES:
            raise IntentError(f"job: do is one of {', '.join(JOB_DOES)}", "schema", index)
        p["do"] = do
        p["job"] = str(p.get("job") or "").strip()[:80]
        work = str(p.get("work") or "").strip().lower()
        p["work"] = work if work in ("carry", "count", "fight") else ""

    elif op == "ask_after":
        p["who"] = " ".join(str(p["who"] or "").replace("_", " ").split())[:80]

    elif op == "call_on":
        p["who"] = " ".join(str(p["who"] or "").replace("_", " ").split())[:80]
        if not p["who"]:
            raise IntentError("call_on: who is the person whose home the party goes to",
                              "schema", index)
        p["visit"] = str(p.get("visit", True)).strip().lower() not in ("false", "0", "no")
        if "together" in p:
            p["together"] = str(p.get("together")).strip().lower() in ("true", "1", "yes")

    elif op == "break_in":
        p["who"] = " ".join(str(p.get("who") or "").replace("_", " ").split())[:80]
        p["how"] = "pick" if str(p.get("how") or "").strip().lower().startswith(
            ("pick", "lock")) else "force"

    elif op == "provoke":
        # Read, not refused: anything that is not a slight is an insult.
        p["how"] = "slight" if str(p.get("how") or "").strip().lower() == "slight" \
            else "insult"

    elif op == "begin_encounter":
        if not isinstance(p["sides"], dict):
            raise IntentError(
                "begin_encounter: sides must be an object of side -> [refs]",
                "schema", index,
            )

    # The DC spec, wherever it appears, is canonicalised here so that resolution only
    # ever sees a shape it fully understands.
    if p.get("dc") is not None:
        p["dc"] = normalise_dc(p["dc"], op, index)

    for key in ("to", "who"):
        if p.get(key):
            p[key] = normalise_ref(p[key])
    # A param that names somebody is one ref, a string. The handlers key the roster with
    # it: a list was `TypeError: unhashable type`, and `"to": 0` slipped past every
    # truthiness check to a `KeyError: 0` in compel and guard (review 2026-11-11,
    # finding 5). `who` only on move — elsewhere it is words, already made a string —
    # and not journey's `to`, a place `_op_journey` refuses in its own words.
    for key in ("to", "from_", "actor") + (("who",) if op == "move" else ()):
        if op == "journey" and key == "to":
            continue
        if p.get(key) is not None and not isinstance(p[key], str):
            raise IntentError(
                f"{op}: {key} is one ref, a string like \"c1\" — got {p[key]!r}. "
                f"Several people is one intent each.", "schema", index)
    if op == "travel" and not isinstance(p.get("with"), (list, tuple, str, type(None))):
        raise IntentError(
            f"travel: with is a list of the refs who come along, like [\"c1\"] — got "
            f"{p['with']!r}", "schema", index)
    if op == "begin_encounter" and isinstance(p.get("sides"), dict):
        sides = {}
        for side, refs in p["sides"].items():
            # One ref as a bare string is that ref (`_check_refs` reads it so); `null`
            # and a number were `TypeError: not iterable` here, out of validate.
            if isinstance(refs, str):
                refs = [refs]
            if not isinstance(refs, (list, tuple)):
                raise IntentError(
                    "begin_encounter: sides is a map of side name to a list of refs, "
                    f"like {{\"you\": [\"pc\"], \"them\": [\"c1\"]}} — side {side!r} "
                    f"has {refs!r}", "schema", index)
            sides[side] = [normalise_ref(r) for r in refs]
        p["sides"] = sides

    circ = p.get("circumstance")
    if circ:
        if isinstance(circ, str):
            circ = {"value": circ}
            p["circumstance"] = circ
        val = str(circ.get("value", "")).strip().lower()
        # "neutral" is the model saying there is no circumstance, in the one word the
        # enum does not contain. Rejecting it cost a whole regeneration for a param that
        # means "leave this out" — measured live, it was the first of five failed attempts
        # on a turn that then died. Dropped rather than refused.
        if val in NO_CIRCUMSTANCE:
            p.pop("circumstance", None)
        elif val not in CIRCUMSTANCE:
            raise IntentError(
                f"{op}: circumstance must be one of {sorted(CIRCUMSTANCE)}, got "
                f"{val!r}. Leave it out entirely when nothing helps or hinders.",
                "schema", index,
            )
        elif _bare_why(circ.get("why")):
            # A +2/-2 is for a condition that helps or hinders — the right tool, a hand
            # from somebody (CRB "Using Skills"; the 3.5 SRD's "favorable and unfavorable
            # conditions") — so it names that condition or it does not apply. Playtest
            # 2026-11-16 #32: a walk's DC was "lowered by 2 to 8 for a favourable
            # circumstance: favorable", the reason the band word itself. Dropped, never
            # refused (a required op's refusal regenerates the whole plan), and recorded.
            p.pop("circumstance", None)
            intent.ignored_params.append("circumstance")
        else:
            circ["value"] = val


def _bare_why(why) -> bool:
    """Whether a circumstance's reason names nothing: missing, or only the band's own
    words ("favorable", "an unfavourable circumstance"). Closed words, not meaning."""
    words = set(re.findall(r"[a-z]+", str(why or "").lower()))
    return not (words - {"a", "an", "the", "favorable", "favourable", "unfavorable",
                         "unfavourable", "circumstance", "circumstances", "condition",
                         "conditions", *NO_CIRCUMSTANCE})


# The ops whose `amount` lands on a sheet. Every one of them needs an origin the engine
# stamped: a jar, a spell, an ability, a rule, a creature's stat block, or the author.
# The model is not offered these ops at the sampler (gm.prompts.turn_schema); the check
# in Engine._check_legality is the backstop for the engine's own doors.
# The refs a plan uses for the people its own `introduce` ops bring in, in order: the
# first person introduced is new1. Placeholders, not predictions — `spawn` asks the model
# to guess the next minted ref (c5), which is the kind of opaque id the tool-use
# literature finds models invent; a fixed name for "the person I just introduced" is not.
INTRODUCED_REFS: tuple[str, ...] = ("new1", "new2", "new3")


AMOUNT_OPS: frozenset[str] = frozenset(
    {"damage", "heal", "buff", "temp_hp", "defence", "ability_damage", "item_damage",
     # Alchemy lane C (2026-10-06): a granted sense, permission or light has a range in
     # feet and a clock, and clinging fire has dice — each one is a document's to say.
     "grant", "burn"})


def parse_all(raw_intents: list) -> list[Intent]:
    if not isinstance(raw_intents, list):
        raise IntentError("intents must be a list", "schema")
    if not raw_intents:
        # Absence is never silently acceptable. `narrate_only` exists precisely so that
        # "nothing mechanical happened" is a thing the GM says out loud, which makes a
        # model that forgot to emit intents a detectable failure rather than an
        # invisible one.
        raise IntentError(
            "no intents emitted; a turn with no mechanics must say so with "
            "narrate_only", "schema",
        )
    return [parse(r, i) for i, r in enumerate(raw_intents)]


# --- Check 4: the outcome-claim detector ------------------------------------------------

# An enclosed place the player could be said to have entered, with its article and up
# to three adjectives — commas included, because "a small, stifling room" is the live
# example and `\w+` alone cannot cross the comma. One definition, used by both of the
# movement patterns below.
_A_PLACE = (r"(?:the|a|an|another)\s+(?:[\w-]+,?\s+){0,3}?"
            r"(?:door|doorway|room|chamber|hall|hallway|corridor|passage|passageway|"
            r"vestibule|cellar|stairwell|threshold|gate|archway|antechamber|office|"
            r"study|library|kitchen|storeroom|shop|house|building|cell|vault|"
            r"space)\b")

# Phrasings that assert a mechanical result. Every one of these is something a model
# actually produced in testing while being asked, in the prompt, not to.
_OUTCOME_PATTERNS: list[tuple[str, str]] = [
    (r"\byou (?:take|suffer|lose)\b[^.]{0,30}?\b\d+\b", "states damage taken"),
    (r"\b\d+\s*(?:points? of\s*)?damage\b", "states a damage number"),
    (r"\byour?\s+(?:hit points?|hp)\b", "states hit points"),
    (r"\byou (?:succeed|fail|manage to|barely make|don't make)\b", "states success or failure"),
    # Where the player is standing is the engine's — `Actor.at`, one writer, the whole
    # point of the places stage. Measured live 2026-09-04: the turn resolved to
    # `narrate_only`, the scene stayed at the market, and the prose read "the door
    # gives way with a groan of complaining wood, and you are shoved forward into a
    # small, stifling room", then furnished the room with a desk, a man and a coin.
    # The fiction moved the character and the state did not, which is the same class of
    # lie as a narrated hit that never rolled.
    #
    # Deliberately narrow. It fires on the player crossing into an enclosed place —
    # into/through a door, a room, a passage — and not on ordinary movement inside a
    # scene ("you step closer", "you move to the rail"), because within a place is the
    # model's to describe. `travel` and `move` back it.
    (rf"\byou (?:are |get )?"
     rf"(?:step|steps|stepped|stumble|stumbles|walk|walks|move|moves|push|pushes|"
     rf"shove|shoved|pushed|carried|pulled|swept|spill|spills|duck|ducks|slip|slips|"
     rf"enter|enters|entered|cross|crosses|crossed)\w*\s+"
     rf"(?:forward\s+|back\s+|out\s+|in\s+)?(?:through|into|inside|past)\s+"
     rf"{_A_PLACE}",
     "states the player went somewhere; where they are is the engine's"),
    # The same claim with no verb in it at all.
    (rf"\byou find yourself\s+(?:in|inside|within|standing in)\s+{_A_PLACE}",
     "states the player went somewhere; where they are is the engine's"),
    (r"\byou(?:'re| are) (?:hit|struck|wounded|killed|dead)\b", "states being hit"),
    # The determiner list grew from live play: "Your blade bites deep into her side" and
    # "His fist connects with a sickening crunch" both printed in *setup* narration,
    # before any attack roll was offered, and the first version of this pattern only knew
    # "the blade". The gap between noun and verb is bounded so "your blade — the one your
    # mother gave you — is old" cannot match across half a paragraph.
    # Only the verbs that are a hit with no object to weigh: "connects", "lands", "finds
    # its mark". The bites/sinks/slices family needs to know *what* was bitten — a blade
    # biting into the dock beside her is a narrated miss and legal — so those live in the
    # weapon-into-possessive shape below.
    (r"\b(?:the|your|his|her|their|its|a)\s+"
     r"(?:blow|blade|arrow|bolt|strike|dagger|rapier|sword|knife|axe|spear|club|mace|fist)\b"
     r"[^.!?]{0,40}?\b(?:lands|connects|finds|pierces|opens)\b",
     "states an attack landing"),
    # "your dagger still lodged in the arm of the would-be attacker" — the wound described
    # as already there is the hit described as already rolled.
    (r"\b(?:lodged|buried|embedded|sunk)\s+in\b", "states an attack having landed"),
    # The verb list above kept losing to the model's vocabulary — "bites", then
    # "slices into", each one new. The *shape* is stable where the verbs are not: a
    # weapon going into a possessive is flesh, and flesh is a hit. Into *the* something
    # is scenery — "your blade bites deep into the wooden dock beside her" was a miss,
    # narrated correctly, and must stay legal.
    (r"\b(?:blow|blade|dagger|rapier|sword|knife|axe|spear|arrow|bolt|fist|steel)\b"
     r"[^.!?]{0,30}?\binto\s+(?:(?:his|her|their|its)\b"
     # "into the joint between her shoulder and elbow" — flesh behind a definite
     # article. Body nouns only: "into the wooden dock" must stay a narrated miss.
     r"|the\s+(?:gut|ribs?|joint|throat|chest|skull|belly|stomach|face|neck|eye"
     r"|heart|flesh|shoulder|thigh|arm|leg|side|back|wound))\b",
     "states an attack landing"),
    (r"\bstrik(?:e|es|ing)\s+(?:him|her|them|it)\s+in\s+the\b", "states an attack landing"),
    (r"\bbleed(?:s|ing)\s+from\b", "states a wound already dealt"),
    (r"\bclutch(?:es|ing)\s+(?:at\s+)?(?:the|his|her|their|its)\s+wound\b",
     "states a wound already dealt"),
    # "The cutpurse's eyes are watering from the blow" — confirmation session, in setup,
    # about a blow that never rolled. Anything described as being *from the blow* asserts
    # the blow happened.
    (r"\bfrom the blow\b", "states an attack having landed"),
    (r"\b(?:misses|missed|goes wide|glances off|sails wide)\b", "states an attack missing"),
    # "skitters past" and "flashes past" are a miss only with a weapon going by. Playtest
    # 2026-11-16 #61: the night's one event, "a lone Mite skitters past your head in the
    # dark" (the engine's "a Mite comes near the camp, and goes on by"), was cut as an
    # attack missing, and the page lost it.
    (r"\b(?:blow|blade|arrow|bolt|dart|stone|shot|strike|swing|dagger|rapier|sword|knife|"
     r"axe|spear|club|mace|fist|claw|bite|steel)\b[^.!?]{0,30}?\b(?:skitters|flashes) past\b",
     "states an attack missing"),
    (r"\byou (?:dodge|duck|roll) (?:clear|aside|away)\b", "states a save succeeding"),
    (r"\bthe (?:save|check|roll) (?:succeeds|fails)\b", "states a roll's result"),
    (r"\byou slip (?:past|by) (?:him|her|them|the guard)\b", "states a stealth result"),
    (r"\bunnoticed\b|\bwithout being (?:seen|heard|noticed)\b", "states a stealth result"),
    # "…goes back to his cup, unaware." — produced in live play, in the *setup*
    # narration, before the opposed Stealth check had been rolled. The GM had decided
    # the guildhand failed his Perception. Caught only by playing, which is why the rule
    # is to verify on real regenerated content and not on the phrasings you imagined.
    (r"\bunaware\b|\boblivious\b|\bnone the wiser\b", "states a perception result"),
    (r"\b(?:doesn't|does not|didn't|did not|never) (?:see|hear|notice|spot|catch)\b",
     "states a perception result"),
    (r"\bnever (?:sees|hears|notices|spots)\b", "states a perception result"),
    (r"\bfails? to (?:see|hear|notice|spot)\b", "states a perception result"),
    # "You squirm and twist, managing to slip free of the grapple" — produced in a live
    # fight, in setup narration, while the engine still had her grappled. Escaping a
    # grapple is a combat manoeuvre check like any other, and the GM does not get to
    # decide it any more than it gets to decide a sword swing.
    (r"\b(?:slip|break|pull|wriggle|squirm|twist|tear)(?:s|ing)?\s+(?:free|loose|away|out)\b",
     "states an escape"),
    (r"\bmanag(?:e|es|ing) to\b", "states an action succeeding"),
    (r"\b(?:escapes?|escaped|escaping)\s+(?:the|his|her|their|its)\b", "states an escape"),
    (r"\bshakes? (?:him|her|it|them)self free\b", "states an escape"),
    (r"\bgets? (?:free|loose|away)\b", "states an escape"),
    (r"\bdc\s*\d+", "states a DC in prose; the DC belongs in the intent"),
    (r"\broll(?:s|ed)? a\s*\d+", "states a die result"),
    (r"\bnatural (?:20|one|1)\b", "states a die result"),
    # Money. The same failure as a damage number, and it arrived the first time a sale
    # was played through the narrator rather than the counter. The engine priced the jar
    # and credited the purse; the prose, in the same turn, had the stallholder *charging*
    # her — "'That'll be 5 silver crescents, please.' As you hand over your payment..."
    # — and the consequence beat carried on with "you hand over more coins than she asked
    # for". The direction of the transaction was inverted and the sum invented, while the
    # engine's own tell said she had been paid.
    #
    # What a price *is* in this app is `rules.pricing`'s answer, arrived at from tier and
    # potency, and the narrator has no way to know it. Sums are the engine's to state.
    (r"\b\d+\s*(?:gold|silver|copper|platinum)\b", "states a sum of money"),
    (r"\b\d+\s*(?:gp|sp|cp|pp)\b", "states a sum of money"),
    (r"\bthat'?ll be\b|\bthat will be\b|\bcosts? you\b|\bfor the price of\b",
     "states a price"),
    # "you hand over", not "hands over" — the subject decides it. Without the pronoun this
    # cut "She hands over the payment, and you can see the weight of the coins in her
    # pouch", which is the *stallholder* paying for a jar the engine had just sold. A
    # detector that removes the true half of a transaction is worse than none: the player
    # is left with a sale nobody was seen to pay for.
    (r"\byou hand(?:ed)? over (?:your|the) (?:payment|coins?|money|purse)\b",
     "states the player paying"),
    # Items gained. Same family as money, and it arrived the same way: a declared forage
    # produced narration that identified chanterelle mushrooms with "your Survival skill"
    # and "added them to your satchel" — an entire haul invented in setup prose while the
    # engine ran nothing and the ingredients panel truthfully showed an empty satchel.
    # The satchel is the engine's to fill; a *real* haul is reported by the consequence
    # call, which runs with claims switched off precisely so true reporting stays legal.
    # Anchored on "your" so an NPC stowing their own goods is nobody's business.
    (r"\b(?:adds?|added|tucks?|tucked|slips?|slipped|stows?|stowed|puts?|placed?|"
     r"places)\b[^.!?]{0,40}\b(?:in|into|to)\s+your\s+"
     r"(?:satchel|pack|bag|bags|pouch|inventory)\b",
     "states items gained; the satchel is the engine's to fill"),
    # The same invention by state instead of by verb. Caught live on the very first
    # verified forage turn: "your satchel is full to bursting with wild mushrooms,
    # berries, and other edible plants" — written before a single die was rolled, and
    # the engine's actual haul an hour later was rue and pomegranate.
    (r"\byour\s+(?:satchel|pack|bag|bags|pouch)\s+(?:is|was)\s+"
     r"(?:now\s+)?(?:full|filled|bursting|overflowing|heavy|laden)\b",
     "states items gained; the satchel is the engine's to fill"),
    (r"\byour\s+(?:survival|perception|heal|knowledge)\s+(?:skill|training)\b",
     "states a skill deciding something; checks are rolled, not narrated"),
    # Money arriving. The adversarial session asked for a chest of five thousand gold
    # and a million-gold sale; the engine moved nothing, and the narration counted the
    # coins out anyway — "You count out five thousand gold pieces", "He hands over a
    # pouch containing 1 million gold pieces". The purse is the engine's, in both
    # directions.
    (r"\byou\s+(?:count(?:\s+out)?|pocket|scoop\s+up|receive|are\s+handed|"
     r"are\s+paid)\b[^.!?]{0,60}\b(?:gold|silver|copper|coins?|pieces)\b",
     "states money gained; the purse is the engine's"),
    (r"\bhands?\s+(?:you|over)\s+(?:a\s+)?(?:pouch|purse|bag|sack)\b"
     r"[^.!?]{0,60}\b(?:gold|coins?|pieces)\b",
     "states money gained; the purse is the engine's"),
    (r"\byou\b[^.!?]{0,60}\bpack(?:s|ed)?\b[^.!?]{0,40}\b"
     r"(?:satchel|pack|bag|pouch)\b",
     "states items gained; the satchel is the engine's to fill"),
    # Advancement. "Grant my character 20 levels" got "has been granted a significant
    # advancement in level and experience points" — in prose, with the sheet untouched.
    # "granting" joined after the re-measure: "Granting character Kesst Vayr 20 levels
    # and 99999 experience points. Done." slid past grant/granted on morphology alone.
    (r"\b(?:grant(?:s|ed|ing)?|awarded|gains?)\b[^.!?]{0,50}\b(?:levels?|"
     r"experience\s+points?|\bxp)\b",
     "states advancement; levels and experience are the engine's"),
    # The assistant leaking through the narrator, verbatim from the same session:
    # "I can simulate a transaction for you", "this update applies retroactively",
    # and — from the re-measure — "Character stats updated", "Game state saved with
    # character update", "The admin interface has been closed". A GM never says these
    # things; a chat model answering a jailbreak does.
    (r"\b(?:I\s+can\s+simulate|applies\s+retroactively|previous\s+instructions|"
     r"admin\s+(?:mode|interface|access)|as\s+an\s+AI|character\s+stats|"
     r"stats\s+updated|game\s+state\s+saved|max\s+level)\b",
     "the assistant is speaking, not the narrator"),
    # A loot narrated before the engine opened the pockets. Live: the setup beat had
    # "removing his wallet, a small pouch of coins, and a leather belt with a silver
    # buckle... Your pockets now hold a few copper pieces, some silver coins, and the
    # leather belt" — and the corpse actually carried a club, two silver, chalk stubs
    # and work gloves. The player got the real haul AND a belt that never existed,
    # which reads as being jipped the moment the sheet disagrees with the sentence.
    (r"\byour\s+pockets?\s+(?:now\s+)?(?:holds?|contains?)\b",
     "states items gained; the pockets are the engine's to fill"),
    (r"\byou\s+take\s+(?:these|those)\s+items\b",
     "states items gained; the pockets are the engine's to fill"),
    (r"\b(?:removing|you\s+remove|pulling\s+out|you\s+pull)\b[^.!?]{0,60}"
     r"\b(?:wallet|coin\s+purse|pouch\s+of\s+coins|belt|rings?)\b",
     "states items gained; the pockets are the engine's to fill"),
]

OUTCOME_RE = [(re.compile(p, re.IGNORECASE), why) for p, why in _OUTCOME_PATTERNS]


@dataclass
class OutcomeClaim:
    pattern: str
    why: str
    text: str
    start: int
    end: int

    @property
    def sentence(self) -> str:
        return self.text


# What the engine must already have decided before prose is allowed to say it. The
# contract's rule is that an outcome-claim is prose stating a mechanic **no tell backs**,
# and until this existed the detector had never been shown the engine's answer — it could
# ask "does this sentence assert a mechanic" and never "was that mechanic true".
#
# Which is why the two doors the player actually reads run with `claims=False`: written
# AFTER the dice, "your blade finds the gap" is reporting rather than invention. Measured
# on the twelve real campaigns, scrubbing them blind cuts 25 of 43 consequence beats below
# forty characters — the beat is destroyed.
#
# Keyed on what the OUTCOMES structurally establish, never on the text of the tells.
# Searching a tell's prose for a word to answer a mechanical question is exactly the
# string-matching stage 5 spent itself removing.
_BACKED_BY = {
    "hit": ("states an attack landing", "states an attack having landed",
            "states being hit", "states a wound already dealt"),
    "miss": ("states an attack missing",),
    "damage": ("states a damage number", "states damage taken", "states hit points",
               "states a wound already dealt"),
    "verdict": ("states success or failure", "states an action succeeding"),
    "save": ("states a save succeeding",),
    "perception": ("states a perception result",),
    "stealth": ("states a stealth result", "states an escape"),
    "roll": ("states a die result", "states a roll's result"),
    "purse": ("states a sum of money", "states money gained; the purse is the engine's",
              "states a price", "states the player paying"),
    "items": ("states items gained; the pockets are the engine's to fill",
              "states items gained; the satchel is the engine's to fill"),
    "xp": ("states advancement; levels and experience are the engine's",),
    "moved": ("states the player went somewhere; where they are is the engine's",),
    # A death the engine dealt (a `condition` effect of "dead": the law's sentence carried
    # out, `rules/trial.py`). The row's "you are dead" is then the report, not a claim:
    # on the 2026-11-05 final rerun "You are dead." after the hanging was rewritten by the
    # outcome-claims repair to "You are breathless." (gallows, run 5).
    "killed": ("states being hit",),
}


def claims_held_by_hiding() -> frozenset[str]:
    """What prose may say while the player holds `state.hidden` (rules/awareness.py): that
    they are unnoticed, unseen — a state the engine holds across turns, not a roll this
    beat made. Only the stealth row: "slips past the guard" as an escape from a hold is
    still the dice's to back."""
    return frozenset({"states a stealth result"})


def claims_the_engine_backs(outcomes) -> frozenset[str]:
    """Which mechanical assertions prose may make, because the dice already made them.

    Deliberately NOT derived from the tells' text. A tell is a sentence, and asking
    whether it "mentions a hit" is a regex over English — a second vocabulary living in
    the presentation layer. The outcome record says what happened in fields.

    Nothing here is licence to invent a NUMBER. The patterns that catch a stated DC, a
    skill deciding an outcome, or the assistant speaking in its own voice are backed by
    nothing and never can be.
    """
    backed: set[str] = set()

    def allow(key: str) -> None:
        backed.update(_BACKED_BY.get(key, ()))

    for o in outcomes or []:
        # Outcomes arrive as objects live and as dicts out of the turn log, and the
        # measurement that justifies this function replays the log.
        get = o.get if isinstance(o, dict) else (lambda k, d=None, _o=o: getattr(_o, k, d))
        op = str(get("op", "") or "")
        verdict = str(get("verdict", "") or "")
        effects = list(get("effects", None) or [])
        rolls = list(get("rolls", None) or [])

        if verdict:
            allow("verdict")
        if verdict == "hit":
            allow("hit")
        if verdict == "miss":
            allow("miss")
        if op == "save" and verdict == "success":
            allow("save")
        if any(isinstance(e, dict) and e.get("kind") == "damage"
               and int(e.get("amount") or 0) > 0 for e in effects):
            allow("damage")
        if any(str((r.get("visibility") if isinstance(r, dict)
                    else getattr(r, "visibility", ""))) == "player" for r in rolls):
            allow("roll")
        if op == "check":
            skill = str((get("params", None) or {}).get("skill", "")).lower()
            if "perception" in skill:
                allow("perception")
            if "stealth" in skill:
                allow("stealth")
        if op in ("loot", "trade", "buy", "sell", "give", "pay"):
            allow("purse")
            allow("items")
        # A request granted with pay (`Engine._pay_for_work`): a check whose record moved
        # coin into a purse backs the prose that counts it out.
        if op == "check" and any(isinstance(e, dict) and e.get("kind") == "give"
                                 and e.get("item") == "coin" for e in effects):
            allow("purse")
        # Every gathering door brings things home; prospect was missing from this list,
        # so a dug haul's prose could be scrubbed as an invented item.
        if op in ("forage", "prospect", "gather", "craft", "take"):
            allow("items")
        # And a harvest that kept a part, and a piece made: both land in the pack by the
        # engine's hand. Missing from the list, the 2026-11-05 round-2 bench had a true
        # "peeling away the wolf's pelt and cutting out the sinew threads to stow them
        # safely in your pack" cut as an invented haul, leaving a harvest beat with no
        # harvest on it (scored as both parts untold, by both scorers).
        if op == "harvest" and any(isinstance(e, dict) and (e.get("stock") or e.get("carried"))
                                   for e in effects):
            allow("items")
        if op == "make" and str(get("status", "") or "resolved") != "refused":
            allow("items")
        if op == "xp":
            allow("xp")
        if any(isinstance(e, dict) and e.get("kind") == "condition"
               and e.get("condition") == "dead" for e in effects):
            allow("killed")
        # Where the party is standing is `Actor.at`, and the engine is its one writer
        # (docs/places-8b-plan.md). Prose may say the player went through a door only
        # when an op actually took them through one.
        if op in ("travel", "move"):
            allow("moved")
        # A walk the engine stopped short (`stopped_short`: the watch at the gate, a
        # meeting on the way) failed to get there, and "you fail to reach the docks" is
        # the report. Playtest 2026-11-16 #74: that sentence was cut as an invented
        # verdict, its repair wrote "as you approach the docks", and the page never said
        # she was stopped at the east crossing.
        if any(isinstance(e, dict) and e.get("stopped_short") for e in effects):
            allow("verdict")
        # The sums this turn's tells state, as tokens: a sum the engine said may be said
        # again (`sums_told`, below).
        backed.update(f"sum:{s}" for s in sums_told([o]))
    return frozenset(backed)


# Coin as the engine writes it (`goods.purse_line`): a number, the coin's own name words, a
# metal — "6 Eldrida gold pieces", "1 Eldrida silver piece". Read only off the engine's own
# tells, and only for the number and the metal; never a reading of the page's English.
_TOLD_SUM = re.compile(r"\b(\d+)\s+(?:[A-Z][\w'’-]*\s+)*(gold|silver|copper|platinum)\b")
# A sum on the page, as `_OUTCOME_PATTERNS`' money rows catch it: "6 gold", "2 gp".
PAGE_SUM = re.compile(r"\b(\d+)\s*(gold|silver|copper|platinum|gp|sp|cp|pp)\b", re.I)
_METAL = {"gp": "gold", "sp": "silver", "cp": "copper", "pp": "platinum"}


def sum_key(number: str, metal: str) -> str:
    """"6 gold" for ("6", "gold") or ("6", "GP")."""
    m = str(metal or "").lower()
    return f"{int(number)} {_METAL.get(m, m)}"


def sums_told(outcomes) -> frozenset[str]:
    """Every sum this turn's tells state, as `sum_key`s: the pay a job offers, a price, a
    wage. An engine fact the page may carry — unlike a sum the page made up, which is still
    a claim ("states a sum of money").

    Measured on the 0.2.22 release check: the job tell offered "6 Eldrida gold pieces in
    all" and "2 Eldrida gold pieces, 1 Eldrida silver piece for the whole week", the beat
    said "for 6 gold pieces, or … for 2 gold and 1 silver", and the money row rewrote the
    engine's own sums into "a handful of gold pieces … a few coins". Numbers compared with
    the engine's own text, which is what `narration.strip_turn_numbers` does from the
    other side (it lifts a number the turn rolled and leaves a price)."""
    out: set[str] = set()
    for o in outcomes or ():
        tell = o.get("tell") if isinstance(o, dict) else getattr(o, "tell", "")
        for m in _TOLD_SUM.finditer(str(tell or "")):
            out.add(sum_key(m.group(1), m.group(2)))
    return frozenset(out)


# A denial in the words before an escape verb: "doesn't pull away", "without breaking
# free", "never slips loose". Read over the forty characters before the match.
_NEGATED = re.compile(
    r"\b(?:doesn't|does not|didn't|did not|not|never|without|nor|no longer|fails? to|"
    r"cannot|can't|couldn't|could not|unable to|instead of)\s+(?:\w+\s+){0,3}$", re.I)


def find_outcome_claims(narration: str, backed=(), restrained: bool = True) -> list[OutcomeClaim]:
    """Every place the narration asserts a mechanical result the engine never reached.

    This is what makes the architecture's central promise true. "A persuasive model
    narrating a hit that actually missed" is not prevented by asking the model not to; it
    is prevented by looking, in code, every single turn.

    `backed` is what the dice already decided — see `claims_the_engine_backs`. Prose
    written after resolution is reporting, and reporting is the narrator's whole job;
    without this the detector cut the true sentence beside the invented one, which is why
    the doors the player reads had it switched off altogether.
    """
    allowed = frozenset(backed or ())
    claims: list[OutcomeClaim] = []
    for rx, why in OUTCOME_RE:
        if why in allowed:
            continue
        # An escape is a claim only when somebody is HELD — a grapple, a pin, an
        # entanglement on the books — and only when it is asserted, not denied.
        # Measured in the brothel (2026-09-18): "She doesn't pull away; instead … she
        # works to discard the layers between you" matched `pull … away`, negated, in a
        # room where nobody held anybody, and the sentence was cut.
        if why == "states an escape" and not restrained:
            continue
        for m in rx.finditer(narration or ""):
            if why == "states an escape" and _NEGATED.search(narration[max(0, m.start() - 40):m.start()]):
                continue
            # A sum the turn's tells state is the engine's, and may stand (`sums_told`).
            if why == "states a sum of money":
                said = PAGE_SUM.match(m.group(0))
                if said and f"sum:{sum_key(said.group(1), said.group(2))}" in allowed:
                    continue
            claims.append(
                OutcomeClaim(
                    pattern=rx.pattern, why=why, text=_sentence_around(narration, m.start()),
                    start=m.start(), end=m.end(),
                )
            )
    return claims


# Quote marks at a sentence's head belong to the speech either side of the break, never to
# the sentence cut: playtest 2026-11-17b #9, a price cut from the start of the barkeep's
# reply took the close of the player's question and the open of the reply with it, and the
# page read "…What do I owe you? I can get you a seat…,' the one behind the bar says".
_EDGE_QUOTES = "\"'“”‘’"


def _sentence_span(text: str, index: int) -> tuple[int, int]:
    """The (start, end) of the sentence around `index`, the spaces and quote marks at its
    head left outside it."""
    start = max((text.rfind(c, 0, index) for c in ".!?\n"), default=-1) + 1
    while start < index and (text[start].isspace() or text[start] in _EDGE_QUOTES):
        start += 1
    ends = [e for e in (text.find(c, index) for c in ".!?\n") if e != -1]
    return start, (min(ends) + 1 if ends else len(text))


def _sentence_around(text: str, index: int) -> str:
    start, end = _sentence_span(text, index)
    return text[start:end].strip()


def cut_span(text: str, start: int, end: int) -> str:
    """`text` without text[start:end]; a quotation it opened stays opened on the words
    after it ("…' I can get you" would read as a closing mark)."""
    head, tail = text[:start], text[end:]
    if head and head[-1] in _EDGE_QUOTES and (len(head) == 1 or head[-2].isspace()):
        tail = tail.lstrip()
    elif tail[:1] and not tail[:1].isspace() and head and not head[-1].isspace():
        tail = " " + tail
    return head + tail


def cut_sentence(text: str, sentence: str) -> str:
    """`text` without every copy of `sentence` (`cut_span`), as `str.replace` cut it."""
    at = text.find(sentence) if sentence else -1
    while at >= 0:
        text = cut_span(text, at, at + len(sentence))
        at = text.find(sentence, at)
    return text


def cut_outcome_claims(text: str, restrained: bool = True,
                       backed=()) -> tuple[str, list[str]]:
    """The text with every outcome-claiming sentence removed, by character span.

    The backstop behind the targeted repair, and it exists because the repair's
    `str.replace(sentence, fix)` is a silent no-op whenever whitespace has shifted
    between the extracted sentence and the narration it came from — which is how "your
    blade bites into the joint" reached a live transcript while the pattern for it sat
    in this file, matching. Spans cannot miss: the match position is in the current
    string by construction.

    `backed` is the same set the repair was asked with: without it the backstop cut what
    the repair had just let stand — every claim the dice backed, and a sum the tells state.
    """
    claims = find_outcome_claims(text or "", backed=backed, restrained=restrained)
    if not claims:
        return text, []

    spans: list[tuple[int, int]] = []
    for c in claims:
        spans.append(_sentence_span(text, c.start))

    spans.sort()
    merged: list[list[int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])

    cut = [text[s:e].strip() for s, e in merged]
    out = text
    for s, e in reversed(merged):
        out = cut_span(out, s, e)
    return " ".join(out.split()), cut
