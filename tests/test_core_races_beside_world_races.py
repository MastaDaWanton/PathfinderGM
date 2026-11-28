"""The Core Rulebook's races stand beside a world's own, each labelled by where it is from.

Playtest 2026-11-27, owner note 2: "Aurvantis doesn't show the Pathfinder races, only
Pangrella does." With the house rule `core_races` on, the forge opened from Aurvantis
offered its sixteen peoples and none of the seven core races: `_races_for` added a core
race only `if rid not in out`, and Aurvantis's peoples carry all seven core ids (elf,
gnome, half-elf, human, dwarf, halfling, half-orc). Pangrella shares none, so the seven
showed there.

The world's Elf stays the world's (ruling 2026-09-16, "the world owns its own races"); the
core elf is offered beside it under the key `core-elf`, and the sheet records which one
was chosen in `race_world`.
"""
from __future__ import annotations

import json

from rules import creation, houserules, races
from rules.sheet import from_dict, to_dict

WORLD = "aurvantis-campaign"
CORE = ("dwarf", "elf", "gnome", "half-elf", "half-orc", "halfling", "human")


def _forge(race: str) -> dict:
    built, problems = creation.build({
        "name": "Test", "race": race, "class": "fighter", "world": WORLD,
        "pronouns": "they/them", "choices": ["str"], "skills": [], "feats": ["toughness"],
        "abilities": {"str": 14, "dex": 14, "con": 14, "int": 10, "wis": 12, "cha": 10}})
    assert problems == [], (race, problems)
    return built["sheet"]


def test_the_aurvantis_forge_offers_all_seven_core_races_beside_its_own(monkeypatch):
    monkeypatch.setattr(houserules, "core_races", lambda: True)
    offered = creation._races_for(WORLD)
    world_ids = {k for k, d in offered.items() if d["of"]}
    assert set(CORE) <= world_ids, "the fixture no longer shares the core ids"
    for rid in CORE:
        core = offered.get(f"core-{rid}")
        assert core is not None, f"core {rid} missing from the Aurvantis forge"
        assert core["id"] == rid and core["source"] == "Core Rulebook" and not core["of"]
        assert offered[rid]["source"].startswith("of ")
    # Every card's key is the one the forge sends back.
    assert all(d["key"] == k for k, d in offered.items())


def test_turning_core_races_off_leaves_the_worlds_own(monkeypatch):
    monkeypatch.setattr(houserules, "core_races", lambda: False)
    offered = creation._races_for(WORLD)
    assert offered and all(d["of"] for d in offered.values())


def test_the_core_elf_forged_in_aurvantis_reads_the_core_elf_back(monkeypatch):
    monkeypatch.setattr(houserules, "core_races", lambda: True)
    core = _forge("core-elf")
    world = _forge("elf")
    assert core["race"] == world["race"] == "elf"
    assert core["race_world"] == "" and world["race_world"] == WORLD
    core_actor = from_dict(json.loads(json.dumps(to_dict(from_dict(core, ref="pc")))),
                           ref="pc")
    assert core_actor._race_doc().get("mods") == races.shared("elf").get("mods")
    world_actor = from_dict(world, ref="pc")
    assert world_actor._race_doc().get("mods") == creation._races_for(WORLD)["elf"]["mods"]
    assert core_actor.abilities != world_actor.abilities, "the two elves are one body"


def test_the_feat_draft_reads_the_chosen_elf(monkeypatch):
    """`_provisional` built the draft from the bare id, so the core elf and the world's
    Elf drafted as the same body for prerequisites."""
    monkeypatch.setattr(houserules, "core_races", lambda: True)
    base = {"class": "fighter", "world": WORLD, "choices": ["str"],
            "abilities": {"str": 14, "dex": 14, "con": 14, "int": 10, "wis": 12, "cha": 10}}
    core, _ = creation._provisional({**base, "race": "core-elf"})
    world, _ = creation._provisional({**base, "race": "elf"})
    assert core.race_world == "" and world.race_world == WORLD
