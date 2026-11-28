"""A world resident's face is their people's body, their own details, and the world's
Appearance phrase as one detail — never the phrase alone.

Owner's note 8, playtest 2026-11-27 (pgm-work/report-1127/owner-list.md): in the Shadow
save, Ruska Duskwatch (a Tengu, by her own Identity) and Maren Duskwatch (a Half-Elf) both
wore the one string "has a voice that carries over any crowd without visible effort" and
nothing else; asked twice what Ruska looks like, /gm repeated it. `names.resident_appearance`
was the whole face, and the Aurvantis export ships 6 Appearance phrases over 256 people.
"""
from __future__ import annotations

import collections

import pytest

from play import campaign as cm
from rules import names as names_mod
from rules.bestiary import instantiate
from rules.engine import Scene

RUSKA, MAREN = "7e3409caed57", "ab499042f8e9"


@pytest.fixture(scope="module")
def world():
    return cm.load_cached(cm._resolve_world_source("fixtures/aurvantis-campaign.json"))


def test_the_export_ships_six_phrases_over_256_people(world):
    """The measurement behind the fix: if World Bible widens the pool (for-world-bible
    ask), this records that the reason for keeping the phrase to one detail moved."""
    said = collections.Counter(
        str(e.facts.get("Appearance") or "") for e in world.entities.values()
        if getattr(e, "kind", "") == "CHARACTER" and e.facts.get("Appearance"))
    assert (len(said), sum(said.values())) == (6, 256)


def test_a_resident_gets_their_own_peoples_body_and_keeps_the_worlds_phrase(world):
    """Ruska was "human" with the bare phrase; she is a Tengu with a Tengu body, details
    of her own, and the phrase as one of them."""
    s = Scene(location_id=world.by_name("Branford", kind="CITY").id)
    ruska = instantiate("fixer-level-2", scene=s, name="Ruska Duskwatch",
                        world_entity_id=RUSKA)
    s.add(ruska)
    face = names_mod.person_face(world, s.location_id, ruska, entity_id=RUSKA, scene=s)
    phrase = names_mod.resident_appearance(world, RUSKA)
    assert face.startswith("Tengu: ") and "feather" in face
    assert face.rstrip(".").endswith(phrase)
    assert face != phrase and len(face.split("; ")) == 3
    assert ruska.heritage == "Tengu" and ruska.world_people_id


def test_two_residents_with_one_phrase_do_not_share_a_face(world):
    s = Scene(location_id=world.by_name("Branford", kind="CITY").id)
    faces = []
    for ref, eid in (("c18", RUSKA), ("c20", MAREN)):
        a = instantiate("farmer", scene=s, name=world.get(eid).name, world_entity_id=eid)
        a.ref = ref
        s.add(a)
        a.appearance = names_mod.person_face(world, s.location_id, a, entity_id=eid,
                                             scene=s)
        faces.append(a.appearance)
    assert faces[0] != faces[1]
    assert faces[1].startswith("Half-Elf: ")


def test_an_older_save_wearing_the_bare_phrase_is_redressed_on_load(world):
    """The owner's save as it was: c18 and c20 carried the phrase and nothing else."""
    s = Scene(location_id=world.by_name("Branford", kind="CITY").id)
    a = instantiate("fixer-level-2", scene=s, name="Ruska Duskwatch", world_entity_id=RUSKA)
    a.ref = "c18"
    a.appearance = names_mod.resident_appearance(world, RUSKA)
    s.add(a)
    assert names_mod.redress_residents(s, world) == ["c18"]
    assert a.appearance.startswith("Tengu: ")
    assert names_mod.redress_residents(s, world) == [], "a face already whole is left alone"


def test_with_detail_replaces_the_third_drawn_detail():
    face = "Orc: Tusked. Young; a scar; rope hands."
    assert names_mod.with_detail(face, "wears tools") == "Orc: Tusked. Young; a scar; wears tools."
    assert names_mod.with_detail("Young; a scar; rope hands.", "x") == "Young; a scar; x."
    assert names_mod.with_detail("", "has a voice") == "Has a voice."
    assert names_mod.with_detail(face, "") == face


def test_the_worlds_phrase_takes_the_place_of_the_drawn_mark():
    """Critic pass 2026-11-28: dropping the THIRD drawn detail kept the mark for every
    hairless people (details are years, mark, hands there), so "carries an old scar earned
    young" (43 of 256) sat beside a drawn "a scar through one eyebrow"."""
    from rules import faces

    mark = faces.MARK[0]
    face = f"Tengu: Crow-featured. Young; {mark}; hands soft."
    got = names_mod.with_detail(face, "carries an old scar earned young")
    assert mark not in got and got.endswith("Young; hands soft; carries an old scar earned young.")


def test_a_beast_given_a_place_id_gets_no_face_and_a_settled_people_is_kept(world):
    """Critic pass 2026-11-28: any entity id counted as a resident, so a wolf spawned with
    a town's id got a person's details; and the town's people overwrote one a grant had
    already settled on a keeper (`keeper:<place>` is no resident)."""
    town = world.by_name("Branford", kind="CITY").id
    s = Scene(location_id=town)
    wolf = instantiate("wolf", scene=s)
    s.add(wolf)
    assert names_mod.person_face(world, town, wolf, entity_id=town, scene=s) == ""
    keeper = instantiate("guildhand", scene=s, name="the keeper",
                         world_entity_id="keeper:somewhere")
    s.add(keeper)
    tengu = next(r["people_id"] for r in world.play["races"] if r.get("name") == "Tengu")
    keeper.world_people_id = tengu
    face = names_mod.person_face(world, town, keeper, entity_id="keeper:somewhere", scene=s)
    assert keeper.world_people_id == tengu and face.startswith("Tengu: ")
