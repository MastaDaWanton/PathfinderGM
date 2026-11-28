# Lane pt-creation, 2026-11-28: core races beside world races; natural attacks

Owner notes 2 and 3 of the 2026-11-27 playtests (report-1127/owner-list.md).

## 1. Core races beside a world's own

**Defect.** `rules/creation.py _races_for` added a core race only `if rid not in out`.
Aurvantis ships all seven core ids among its sixteen peoples, so with `core_races` on its
forge offered none of the Core Rulebook's races. Pangrella shares none and showed them.

**Prior art.** Character builders that mix sources label each option by where it comes
from instead of merging same-named entries. Pathbuilder 2e, Hero Lab and Foundry
compendia all show the source book beside an entry. I did not re-source this today: it
is ordinary practice, and nothing here depends on how any one of them does it. The
binding constraint is the house ruling "the world owns its own races" (2026-09-16): the
world's Elf is its own document. That ruling does not ask for the core elf to vanish,
and the house rule's own label says the core races are "offered".

**Chosen.** Key the offered map by what the card sends back. A world race keeps its bare
id. A registry race whose id a world race already holds is keyed `<origin>-<id>`
(`core-elf`). Each card carries a `source` label ("of Aurvantis", "Core Rulebook",
"Homebrew"), and the forge shows it as the card's pill whenever the list mixes sources.
`build` still writes the real id (`race: "elf"`) plus `race_world` ("" for core), which
the sheet already reads through `Actor._race_doc`, so saves need no change.

**Rejected.**
- *A (world, id) pair in the payload.* Every `opts.races.find(r => r.id === f.race)` in
  the forge (seven sites) would have had to compare two fields. One opaque key is the
  same information in one field.
- *Renaming the world's races* (for example "Elf (Aurvantis)"). That edits world content
  to make room, which the ruling forbids.
- *Bare ids for both, with the world chosen by a toggle.* That hides one of the two
  races, which is the defect itself.

**Also fixed.** `_provisional` (the feat-prerequisite draft) built its body without
`race_world`. It always read the registry's race, so Aurvantis's Elf drafted as the core
elf.

## 2. Natural attacks never in hand, and secondary in a full attack

**Defect.** `creation.build` set `equipped = weapons[0]`, which is the race's bite. Her
goblin's first full attack (turn-log row 9) rolled the bite as the primary hand of a
two-weapon set at -4, with the fist at -8.

**Rule (primary text).**
- **CRB, Combat, Natural Attacks** (d20pfsrd.com/gamemastering/combat/): natural attacks
  combine "with attacks made with a melee weapon and unarmed strikes, so long as a
  different limb is used for each attack. For example, you cannot make a claw attack and
  also use that hand to make attacks with a longsword. When you make additional attacks
  in this way, all of your natural attacks are treated as secondary natural attacks,
  using your base attack bonus minus 5 and adding only 1/2 of your Strength modifier on
  damage rolls." The sentence after it in the old printing, "Feats such as Two-Weapon
  Fighting and Multiattack can reduce these penalties", is reported as struck by the p.182
  erratum (paizo.com/threads/rzs2nw7k, second-hand). Only Multiattack is built.
- **Bestiary, Universal Monster Rules, Natural Attacks** (d20pfsrd.com/bestiary/
  rules-for-monsters/universal-monster-rules/): weapon-users "treat all of their available
  natural attacks as secondary attacks during that attack", often giving one up for each
  weapon held in a limb. **Rake** works only against a foe the creature is already
  grappling at the start of its turn (paraphrase).
- **Multiattack** (Bestiary feat, aonprd FeatDisplay): "secondary attacks with natural
  weapons take only a –2 penalty". Its prerequisite (three or more natural attacks) is
  unparsed in the feat catalogue, so the feat stays untakeable at the picker as before.
  The tag only acts once something grants the feat.
- **Unarmed strikes count** as the weapon side: the CRB sentence names them. Until now the
  engine's `_beside_weapons` left a prior unarmed blow out. That rule is left alone for
  separate ops, because the new full-attack tail covers the case that was played.
- **No two-weapon penalty.** Natural attacks are no hand's weapon. A Paizo rules thread
  (paizo.com/threads/rzs2ms77) and the Steam Wrath of the Righteous discussions (where
  players report the CRPG implementing it this way) read it the same way. Both are
  community readings, not rules text.

**Chosen.**
- **Creation.** `equipped` is always `"unarmed"` out of the forge. The natural attack
  stays on `weapons`.
- **Load.** A PC whose `equipped` is a natural attack the body grants is moved to
  `"unarmed"`. The hands were empty. Beasts and NPCs keep a bite as their default swing,
  because a wolf's bite is its own full attack.
- **Full attack.** `Actor.natural_tail` lists the body's natural attacks after a weapon
  or a fist. `attack_plan` appends them to every derived full attack. Each tail swing has
  no hand and counts as `beside_weapons` (-5 to hit, ½ Str), or -2 with Multiattack's new
  tag `attack.natural.multiattack`.
- **Limbs.** Claws give way to hands that hold something: the main weapon's hands and a
  manufactured off-hand weapon, which is the book's longsword example. Two parts are house
  calls, not rules text: a worn shield (a buckler excepted) holds a hand, and an unarmed
  strike holds none, because it can be a kick. Rake is never added.
- **Refusals.** The off-hand rule refuses a natural attack in either hand. A natural
  attack op is refused in a fight once the same natural attack has struck in this batch,
  so "I stab him and bite" cannot roll the jaws twice.
- **Combat bar.** The bar labels the slot "(bite, secondary)".

**Rejected.**
- *Keeping the bite equipped and only dropping the two-weapon penalty.* The bite would
  stay "in hand" (the Equipment page's slot and the opening's "at your side"), and the
  hands could never hold a weapon beside it.
- *Leaving natural attacks out of a full attack unless they are declared separately.*
  This is the old behaviour. The player never sees the bite on the bar, and the book
  says a full attack may include them.
- *Modelling every limb* (pincers, slams as arms, tentacles). The race grammar does not
  say which limb an attack uses. Claws are the book's own example, and the code comment
  marks this as a shortcut with its upgrade path.

## Second pass

A critic pass fetched the sources and checked them against this note. It made five
corrections, all folded in:
- the struck two-weapon sentence;
- the rake paraphrase;
- Multiattack's prerequisite;
- the shield and unarmed-limb calls marked as house calls;
- the weak sourcing on "no two-weapon penalty".

That last one stands as the reading the rules text supports: the -5 and the -2 are the
only penalties it names. The Paizo thread rzs2ms77 returned 403 and was not checked.
