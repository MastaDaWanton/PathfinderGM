"""SET DRESSING: true detail for a beat, chosen in code from what the engine and the world
already hold (the owner's first idea of 2026-11-28, feat/rich-prose).

The gap it closes, measured on the owner's 2026-11-27 game: the Branford bridge's whole
record is "Over the water, and tolled either way." — and that sentence, the place's own
`about`, never reached the narrator at all (no brief section printed `Place.about`), so
the slot wrote "a long drop" from nothing. Kasner & Dušek (ACL 2024): open 7B models on
sparse input "introduce extra information"; the cure for invention on a thin beat is more
held facts, not looser rules.

What it adds beside `planned.see_lines` (which already gives UNDERFOOT, the settlement's
own words, close by, the ground, poor light and the hour) — never a second copy of those:
  * this spot in its own words: the place record's `about`;
  * how the settlement looks: its LOOKS facts (`brief.place_facts.LOOKS_KEYS`, the house's
    one lexicon of world fact keys), only when the party is in its streets;
  * the daylight by the hour, under an open sky only, never at night (the poor-light line
    is `light_shown`'s) and never weather: the engine holds none, so none is said;
  * the crowd, only where the engine laid one (`crowds.standing`), as what it is doing;
  * a sound and a smell by kind of place, from `content/style/set-dressing.json`, a
    curated, world-agnostic table; lines that need people ("busy") only with a crowd or
    somebody present;
  * one face here, as the brief already holds it, on a beat that matters.

How many: chosen by the beat's weight (`planned.beat_weight`), never all of it. GM
practice converges on a few selected senses (The Alexandrian, "Three of Five"; Sly
Flourish keeps boxed text short), Chain of Density found readers prefer a middle density
of source facts (Adams et al. 2023), and FActScore measured precision falling in the
later part of long generations (Min et al. 2023): so the sheet grows with the beat's
weight and stays a handful. Every optional line walks least-recently-used, so a place
said every beat does not become a formula (the ground slot's lesson, 2026-10-16).
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

# How many of the optional lines a beat of each weight is shown (`planned.beat_weight`).
LINES = {"full": 4, "usual": 2, "brief": 0}
# The settlement fact keys that can be SEEN (from `brief.place_facts`' own lexicon): its
# LOOKS_KEYS were the first cut, and the first live probe showed Vormoor's "Daily life"
# is "guild rank determining status more than birth" — a social fact, offered as a look.
SEEN_KEYS = ("Architecture", "Landscape")
_LABEL_TO = re.compile(r"^the road to\b")
_FLOOR_OF = re.compile(r"^the (?:upper|top|lower|ground) floor of the (.+)$")
# How many concrete lines (what is seen, heard or smelled here — not the hour, not the
# settlement's own sentence) a full passage needs. Measured on the replay: the library's
# upper floor had two, was asked for four to six sentences, and padded with "Midday sun
# filters through the windows" and "the influence of the priest-scribes … is palpable",
# whose "priest-scribes" then became a person with a face. Zhao et al. 2025: a model
# asked for more than its facts hold fills in ("facts exhaustion").
FULL_NEEDS = 4


def concrete(lines) -> int:
    """How many of a sheet's lines are concrete (`FULL_NEEDS`)."""
    return sum(1 for x in lines if not x.startswith(("the hour", "the place in its own words",
                                                     "how the settlement looks")))


def path() -> Path:
    from django.conf import settings

    return Path(settings.BASE_DIR) / "content" / "style" / "set-dressing.json"


@lru_cache(maxsize=1)
def table() -> dict:
    try:
        return json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):  # no table shipped: no sounds or smells, nothing else lost
        return {}


def kind_of(place) -> tuple[str, dict]:
    """The table row for this place: by its own label ("the market"), then by the ground
    it stands on (`places.terrain_of`), or ("", {})."""
    from rules import places as places_mod

    t = table()
    name = " ".join(str(getattr(place, "name", "") or "").lower().split())
    # A floor of a place is that place, indoors: "the upper floor of the library" had no
    # row, so the replay's library beat got no sound or smell to write from.
    upper = _FLOOR_OF.match(name)
    if upper and f"the {upper.group(1)}" in (t.get("kinds") or {}):
        return f"the {upper.group(1)}", dict(t["kinds"][f"the {upper.group(1)}"], open=False)
    if name in (t.get("kinds") or {}):
        return name, t["kinds"][name]
    if _LABEL_TO.match(name) and "the crossroads" in (t.get("kinds") or {}):
        return "the crossroads", t["kinds"]["the crossroads"]
    ground = str(getattr(place, "terrain", "") or "") or places_mod.terrain_of(
        str(getattr(place, "id", "") or ""))
    row = (t.get("ground") or {}).get(ground)
    return (ground, dict(row, open=True)) if row else ("", {})


def _pick(said, key: str, pool) -> str:
    from . import narration

    pool = [p for p in pool or () if p]
    return pool[narration.least_recently_used(said, key, len(pool))] if pool else ""


def _looks_facts(brief: str) -> list[str]:
    """The settlement's look as the brief printed it (`brief.place_facts`): our own
    structure read as structure, so nothing new is claimed."""
    from rules import geography

    shown = {geography.display_key(k) for k in SEEN_KEYS}
    out = []
    for line in (brief or "").splitlines():
        m = re.match(r"^  ([A-Z][A-Za-z ]+): (.+)$", line)
        if m and m.group(1) in shown:
            out.append(m.group(2).strip())
    return out


def _face_here(engine) -> str:
    """One person here, as the brief's own Looks line holds them, least recently shown."""
    from rules import faces

    scene = engine.scene
    seen = [a for a in scene.actors.values()
            if not a.is_pc and a.name and not a.is_down and not a.has_state("state.hidden")
            and str(getattr(a, "appearance", "") or "").strip()]
    if not seen or (hasattr(scene, "sees_nothing") and scene.pc() is not None
                    and all(scene.sees_nothing(scene.pc(), a) for a in seen)):
        return ""
    a = seen[_index(scene, "set_dressing.face", len(seen))]
    from . import person_look

    face = faces.for_a_model(faces.for_the_page(str(a.appearance).strip(),
                                                faces.people_seen_before(
                                                    a, scene.people.values())))
    seen = person_look.seen(a, scene)
    return (f"{a.name}, {face}" + (f"; {seen}" if seen else "")) if face else ""


def _index(scene, key: str, n: int) -> int:
    from . import narration

    return narration.least_recently_used(getattr(scene, "said", None), key, n)


def sheet(engine, brief: str, weight: str, have=()) -> list[str]:
    """The extra SET DRESSING lines for this beat, "label: fact" each, at most
    `LINES[weight]` of the optional ones; `have` is what `see_lines` already gives (its
    labels), so nothing is said twice."""
    from rules import crowds, places as places_mod, residency

    n = LINES.get(weight, 0)
    scene = engine.scene
    try:
        here = engine.here()
    except Exception:  # noqa: BLE001 — a scene with no place has nothing to dress
        return []
    if here is None or n <= 0:
        return []
    said = getattr(scene, "said", None)
    _kind, row = kind_of(here)
    out: list[str] = []
    about = " ".join(str(getattr(here, "about", "") or "").split())
    if about:
        out.append(f"this spot in its own words: {about}")
    crowd = crowds.standing(scene, str(getattr(here, "id", "") or "")) is not None
    others = any(not a.is_pc and not a.is_down for a in scene.actors.values())
    optional: list[str] = []
    if row.get("open") and "the light" not in have:
        light = (table().get("daylight") or {}).get(
            residency.day_part(int(getattr(scene, "clock_minutes", 0) or 0)))
        if light:
            optional.append(f"the daylight: {light}")
    if crowd and row.get("crowd"):
        optional.append(f"the crowd: {row['crowd']}")
    sounds = list(row.get("sounds") or ()) + (list(row.get("busy") or ())
                                              if crowd or others else [])
    sound = _pick(said, f"set_dressing.sound.{_kind}", sounds)
    if sound:
        optional.append(f"a sound: {sound}")
    smell = _pick(said, f"set_dressing.smell.{_kind}", row.get("smells"))
    if smell:
        optional.append(f"a smell: {smell}")
    in_streets = places_mod.setting_of(str(getattr(here, "id", "") or "")) == "in"
    # Under an open sky only: the probe's inn, indoors, wrote the town's stilt-houses
    # "visible against the midday sky".
    looks = _looks_facts(brief) if in_streets and row.get("open") else []
    if looks:
        optional.append(f"how the settlement looks: "
                        f"{looks[_index(scene, 'set_dressing.looks', len(looks))]}")
    if weight == "full":
        face = _face_here(engine)
        if face:
            optional.append(f"someone here (seen only; they do nothing unless a slot "
                            f"says so): {face}")
    if len(optional) > n:
        start = _index(scene, "set_dressing.lines", len(optional))
        optional = [optional[(start + k) % len(optional)] for k in range(n)]
    return out + optional
