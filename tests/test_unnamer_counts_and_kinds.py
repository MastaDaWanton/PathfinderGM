"""The un-namer never pastes a one-person descriptor where grammar cannot take one.

Owner 2026-11-28, from the pt-brawl live run on her Vormoor save: the model wrote "The two
Orcs trade heavy blows" and the page said "The two the stranger trade heavy blows". "Orc"
was a known word, "Orcs" was not, and the descriptor went in after a count. Before this,
each such case was fixed by adding the one word to `known` (Glow Motes, 2026-11-20 #12;
Lucerne hammer, 2026-11-17 #8); these tests hold the shape instead.
"""
from gm import narration


def _un(text, known=()):
    return narration.unname_strangers(text, set(known))[0]


def test_the_owners_line_two_orcs_never_becomes_two_the_stranger():
    out = _un("The two Orcs trade heavy blows in the mud.", {"Orc"})
    assert "the stranger" not in out.lower()
    assert "two" in out and "trade heavy blows" in out


def test_any_counted_kind_is_left_a_kind_even_unknown():
    """'three Varnish' is nobody the world knows, but a count makes it a kind."""
    for text in ("Three Kelvarri stand by the well.",
                 "You see several Kelvarri by the well.",
                 "A pair of Kelvarri argue by the well.",
                 "She counts 12 Kelvarri by the well."):
        assert "stranger" not in _un(text).lower(), text


def test_a_plural_after_an_article_is_lowercased_not_made_one_person():
    out = _un("The guard watches them. The Varns cheer them on.")
    assert "the stranger cheer" not in out.lower()
    assert "stranger" not in out.lower()


def test_a_possessive_before_never_takes_the_descriptor():
    assert "your the stranger" not in _un("You raise your Kelvarri at him.").lower()


def _as(name, ref, label):
    return {"who": lambda n, s: ref if n == name else "absent",
            "describe": lambda r: label if r == ref else ""}


def test_a_name_attached_to_somebody_here_becomes_their_description():
    """Owner 2026-11-28: "give descriptions instead of calling them the stranger". A name
    the world does not know, attached to a person in the scene, is that person's own
    description; never a placeholder word."""
    text = "You meet her at the well. Later, Vorgath grins at you."
    out = narration.unname_strangers(text, set(), **_as("Vorgath", "c4", "the orc brawler"))[0]
    assert out == "You meet her at the well. Later, the orc brawler grins at you."
    # Direct address takes the description bare of its article.
    out = narration.unname_strangers("'Stay back, Vorgath!' she says.", set(),
                                     **_as("Vorgath", "c4", "the orc brawler"))[0]
    assert "'Stay back, orc brawler!'" in out


def test_a_place_or_thing_is_never_replaced():
    """Items and places stay exactly as written (owner 2026-11-28)."""
    text = "You lift the Brightwater lantern from its hook."
    out = narration.unname_strangers(text, set(), who=lambda n, s: "thing",
                                     describe=lambda r: "")[0]
    assert out == text


def test_somebody_not_here_is_cut_never_renamed():
    """No one to describe: the sentence that asserts them goes, the rest stays."""
    out = _un("You meet her at the well. Later, Vorgath grins at you.")
    assert out == "You meet her at the well."
    # Their belongings stay, with the owner taken off.
    assert _un("The guard eyes Vorgath's cart.") == "The guard eyes the cart."


def test_no_placeholder_word_is_left_anywhere_in_the_un_namer():
    """The ratchet, by behaviour: whatever the question answers — a person here, a thing,
    nobody, or no answer at all — no placeholder ever reaches the page."""
    texts = ["She glances at Kaida and says nothing.",
             "The door opens and Kaida slips in while Marcellus counts the coins.",
             "'Stay back, Kaida!' the guard shouts as Kaida draws her blade.",
             "The two Orcs trade heavy blows.", "Captain Vorgath nods. Later, Vorgath grins.",
             "The guard eyes Vorgath's cart and the Reeve's men."]
    answers = [None, lambda n, s: "absent", lambda n, s: "thing", lambda n, s: "",
               lambda n, s: "c2"]
    for text in texts:
        for who in answers:
            out = narration.unname_strangers(text, set(), who=who,
                                             describe=lambda r: "the smuggler")[0].lower()
            for word in ("stranger", "onlooker", "passer-by"):
                assert word not in out, (text, out)


def test_people_plurals_are_regular():
    assert "Orcs" in narration.plurals("Orc")
    assert "Elves" in narration.plurals("Elf")
    assert {"Dwarves", "Dwarfs"} <= narration.plurals("Dwarf")
    assert "Tengus" in narration.plurals("Tengu")
    assert "Woodmen" in narration.plurals("Woodman")
