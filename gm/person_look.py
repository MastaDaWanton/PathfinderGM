"""What a person looks like standing there: what they wear and carry, how they are built,
and whether they are good to look at — every word from what the engine holds, read live
each beat (owner, 2026-11-28: "I want to know what the person is wearing, they should have
gear on them that should influence how they look, how big are they, are they funny looking
or attractive").

The face (`rules/faces.py`: years, head, mark, hands) is the person's own and fixed. This
is the rest of them, and it changes when the engine changes them: a guard disarmed or
stripped stops being described with the guisarme and the plate, because the line is
rebuilt from the sheet every beat and never stored.

What it reads, and the prior art:
  * **Wears**: the armour and shield on the sheet; else the suit their own stat block
    prints, while it is still in their kit or stock (`bestiary._assemble_kit` puts a
    printed suit in the pack, "never onto the body: the printed AC and saves already count
    what it wears" — so it is what they have on until somebody takes it). Clothes are not
    held for anybody but the player, so they are the Core Rulebook's outfit for the work
    the population rolled for them (`content/style/outfits.json`; CRB p.161 clothing).
    MUDs show equipment on a look only when it is equipped (GoMud's look template;
    Diku's "<worn on body>" lines), which is the rule here: no gear, no gear line.
  * **Carries**: the weapons on the sheet, each said where such a weapon is carried by its
    own row (a two-hander across the back, a bow over the shoulder, a light blade at the
    belt) and what it is (`weapons.described`: a "sap" read as tree sap otherwise,
    measured 2026-09-27).
  * **Build**: the size, and the one or two ability scores furthest from the middle as
    words (Strength, Constitution, Dexterity). Never a number (the third law).
  * **Looks**: Charisma, which the Core Rulebook defines as "personality, personal
    magnetism, ability to lead, and appearance" (p.17; Roll20 PF1 compendium, the PFSRD).
    Players argue it is not beauty alone (Paizo forums), so only the ends of it are said:
    low reads odd-looking, high reads good-looking or striking; the middle says nothing.
    Armageddon MUD's short descriptions are the shape: a build word and one feature.

Deterministic per person (seeded by ref, as `faces` is), so the same guard is described
the same way every beat.
"""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path


def _path() -> Path:
    from django.conf import settings

    return Path(settings.BASE_DIR) / "content" / "style" / "outfits.json"


@lru_cache(maxsize=1)
def outfits() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):  # no table shipped: no outfit line, nothing else lost
        return {}


def _pick(pool, ref: str, salt: str) -> str:
    pool = list(pool or ())
    if not pool:
        return ""
    return pool[int(hashlib.sha256(f"{ref}|{salt}".encode()).hexdigest()[:8], 16) % len(pool)]


# Ability scores as words, furthest from 10 first. One end each; the middle says nothing.
_BUILD = {
    "str": {"high": ("strong through the shoulders and arms", "heavily muscled",
                     "built for lifting"),
            "low": ("slightly built", "thin in the arms", "narrow-shouldered")},
    "con": {"high": ("thick-set and solid", "sturdy, hard to imagine tired"),
            "low": ("thin and a little frail", "pale, with a sickly look")},
    "dex": {"high": ("quick and light in how they move", "easy and sure on their feet"),
            "low": ("heavy-footed", "a little clumsy in how they move")},
}
_LOOKS = (  # Charisma bands, lowest first: (at most this score, the words)
    (5, ("funny-looking, every feature a little wrong for the others",
         "hard to look at for long, homely in a way people remember")),
    (7, ("plain and a little odd-looking", "funny-looking, all angles and awkwardness")),
    (12, ()),
    (15, ("good-looking", "pleasant to look at, and aware of it")),
    (17, ("striking, the kind of looks people turn for", "handsome in a way that is hard to ignore")),
    (99, ("beautiful, hard not to stare at", "strikingly beautiful")),
)
_SIZE = {"fine": "tiny", "diminutive": "tiny", "tiny": "very small, knee-high to a grown human",
         "small": "small, about half a grown human's height",
         "large": "large, head and shoulders over a grown human",
         "huge": "huge", "gargantuan": "enormous", "colossal": "enormous"}


def _armour_worn(actor) -> tuple[str, str]:
    """(what they have on, its weight: light, medium or heavy), or ("", "")."""
    from rules import armour as armour_mod

    key = str(getattr(actor, "armour", "none") or "none")
    if key != "none":
        row = armour_mod.row("armour", key)
        return str(row.get("name") or key), str(row.get("weight") or "")
    # The printed suit, still in their pack or stock (the module note).
    kit = getattr(actor, "kit_pending", None) or {}
    for piece in (kit.get("pockets") or ()) if isinstance(kit, dict) else ():
        kind, k = armour_mod.key_for(str(piece))
        if kind == "armour":
            row = armour_mod.row("armour", k)
            return str(row.get("name") or k), str(row.get("weight") or "")
    for rec in (getattr(actor, "stock", None) or {}).values():
        if isinstance(rec, dict) and rec.get("gear") == "armour":
            kind, k = armour_mod.key_for(str(rec.get("base") or ""))
            if kind == "armour":
                row = armour_mod.row("armour", k)
                return str(rec.get("name") or row.get("name") or k), str(row.get("weight") or "")
    return "", ""


_WEIGHT = {"light": "light armour", "medium": "medium armour, it shows in how they move",
           "heavy": "heavy armour, steel from shoulder to shin"}


def _carried(actor) -> list[str]:
    """Each weapon on the sheet, where it is carried and what it is."""
    from rules import weapons as weapons_mod

    out = []
    for w in list(dict.fromkeys(str(x.get("base") or x.get("name") or "")
                                if isinstance(x, dict) else str(x or "")
                                for x in (getattr(actor, "weapons", None) or ()))):
        key = weapons_mod.key_for(w) if w else ""
        if not key or not weapons_mod.has(key) or weapons_mod.is_ammunition(key):
            continue
        row = weapons_mod.get(key)
        name = str(row.get("name") or key.replace("-", " ")).lower()
        ranged = row.get("category") == "ranged"
        hands = int(row.get("hands") or 1)
        if ranged and ("bow" in key and "cross" not in key):
            where = "slung across the back"
        elif ranged and "crossbow" in key:
            where = "slung from a shoulder"
        elif ranged:
            where = "at the belt"
        elif "reach" in (row.get("traits") or ()):
            where = "held upright, taller than they are"
        elif hands >= 2:
            where = "across the back"
        elif row.get("light"):
            where = "at the belt"
        else:
            where = "at the hip"
        # What it is, without the parts list: "a sap" read as tree sap otherwise.
        what = weapons_mod.described(key).split(":", 1)[0]
        out.append(f"a {name} {where}" + (f" ({what})" if what else ""))
    return out[:3]


def _outfit(scene, actor) -> str:
    from rules import hirelings, lives

    t = outfits()
    work = hirelings.work_of(scene, actor) if scene is not None else ""
    if not work:
        # No life rolled (a keeper stood up behind a counter, a stat-block NPC): the work
        # their own title or template names, by the occupation table's one reader. On the
        # replay saves 19 of 22 people had no rolled work, so none had clothes.
        for said in (str(getattr(actor, "name", "") or ""),
                     str(getattr(actor, "from_template", "") or "").replace("-", " ")):
            occ = lives.occupation_for(said) if said else None
            if occ:
                work = str(occ.get("id") or "")
                break
    by_work = (t.get("by_work") or {}).get(work)
    row = by_work or (t.get("by_class") or {}).get(lives.work_class_of(work) if work else "")
    if not row:
        return ""
    return f"{row['outfit']}: {_pick(row.get('seen'), actor.ref, 'outfit')}"


def _build(actor) -> list[str]:
    ab = getattr(actor, "abilities", None) or {}
    words = []
    size = _SIZE.get(str(getattr(actor, "size", "") or "").lower())
    if size:
        words.append(size)
    marked = []
    for k in ("str", "con", "dex"):
        try:
            v = int(ab.get(k, 10))
        except (TypeError, ValueError):
            continue
        if v >= 15:
            marked.append((v - 10, _pick(_BUILD[k]["high"], actor.ref, k)))
        elif v <= 7:
            marked.append((10 - v, _pick(_BUILD[k]["low"], actor.ref, k)))
    words += [w for _, w in sorted(marked, reverse=True)[:2]]
    return words


def _looks(actor) -> str:
    try:
        cha = int((getattr(actor, "abilities", None) or {}).get("cha", 10))
    except (TypeError, ValueError):
        return ""
    for top, pool in _LOOKS:
        if cha <= top:
            return _pick(pool, actor.ref, "looks")
    return ""


_WHERES = ("at the belt", "at the hip", "across the back", "slung across the back",
           "slung from a shoulder")
_PRONOUNS = {"she": ("She", "her", "wears", "is"), "he": ("He", "his", "wears", "is"),
             "they": ("They", "their", "wear", "are")}


def sentence(actor, scene=None) -> str:
    """The same facts as `seen`, as the sentence the first-sight backstop puts beside the
    face (`play.views`): "She wears full plate over sturdy boots, breeches, gloves and a
    heavy cloak, with a guisarme held upright, taller than she is, and a sap at the belt.
    She is built for lifting and good-looking."

    Written by code, not asked of the model. The first live probe of `seen` (12 real lines
    with people present, 2026-11-28) put it in every brief and the narrator used it on 0
    of 12 pages: the only description of a person that reached the page was the face line
    this backstop writes. So the gear rides that line, once, when the person is first
    described, and cannot be invented because it is read off the sheet."""
    from rules import bestiary

    if not bestiary.has_a_people(actor):
        return ""
    lead = str(getattr(actor, "pronouns", "") or "they").split("/")[0].strip().lower()
    subj, poss, wear, be = _PRONOUNS.get(lead, _PRONOUNS["they"])
    obj_is = {"She": "she is", "He": "he is"}.get(subj, "they are")
    suit, weight = _armour_worn(actor)
    if suit and suit.split()[-1] in ("shirt", "breastplate", "corselet", "coat"):
        suit = f"a {suit}"
    outfit = _outfit(scene, actor)
    clothes = outfit.split(": ", 1)[-1] if outfit else ""
    shield = str(getattr(actor, "shield", "none") or "none")
    # Weapons carried in the same place said together: "a sap and a javelin at the belt".
    spots: dict[str, list[str]] = {}
    for c in _carried(actor):
        bare = c.split(" (", 1)[0].replace("taller than they are", f"taller than {obj_is}")
        for where in _WHERES:
            if bare.endswith(" " + where):
                spots.setdefault(where, []).append(bare[: -len(where) - 1])
                break
        else:
            spots.setdefault("", []).append(bare)
    carried = [(" and ".join(ws) + (f" {where}" if where else "")) for where, ws in spots.items()]
    if shield != "none":
        carried.insert(0, f"a {shield.replace('-', ' ')} on one arm")
    out = []
    worn = (f"{suit} over {clothes}" if suit and clothes else suit or clothes)
    if worn or carried:
        clause = f"{subj} {wear} {worn}" if worn else f"{subj} {'carries' if wear == 'wears' else 'carry'}"
        if carried:
            joined = (carried[0] if len(carried) == 1 else
                      ", ".join(carried[:-1]) + " and " + carried[-1])
            clause += (", with " if worn else " ") + joined
        out.append(clause + ".")
    traits = [w.replace(" their ", f" {poss} ") for w in _build(actor)]
    looks = _looks(actor)
    if looks:
        traits.append(looks.replace(" their ", f" {poss} "))
    if traits:
        joined = traits[0] if len(traits) == 1 else ", ".join(traits[:-1]) + " and " + traits[-1]
        out.append(f"{subj} {be} {joined}.")
    return " ".join(out)


def seen(actor, scene=None) -> str:
    """"wears …; carries …; build …; looks …" for a person, or "" for a creature (whose
    size and kind `bestiary.body_said` gives) or a person with nothing to say."""
    from rules import bestiary

    if not bestiary.has_a_people(actor):
        return ""
    parts = []
    suit, weight = _armour_worn(actor)
    shield = str(getattr(actor, "shield", "none") or "none")
    if suit and suit.split()[-1] in ("shirt", "breastplate", "corselet", "coat"):
        suit = f"a {suit}"
    wears = [w for w in (_outfit(scene, actor),
                         f"{suit} ({_WEIGHT.get(weight, 'armour')})" if suit else "",
                         f"a {shield.replace('-', ' ')}" if shield != "none" else "") if w]
    if wears:
        parts.append("wears " + "; ".join(wears))
    carried = _carried(actor)
    if carried:
        parts.append("carries " + ", ".join(carried))
    build = _build(actor)
    if build:
        parts.append("build: " + ", ".join(build))
    looks = _looks(actor)
    if looks:
        parts.append("looks: " + looks)
    return "; ".join(parts)
