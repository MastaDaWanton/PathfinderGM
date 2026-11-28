# Asking after somebody (pt-askafter, owner's list 2026-11-28 #9)

## The defect

The owner's Shadow game (0.6.0, Branford). Quest "Find Cordran Ironvale"; the save holds
Cordran (`c19`) `at` the inn throughout. Six people asked, six invented answers ("near the
market", "at the market or heading toward the docks", "the docks or the guildhall"), plus a
track and eight game hours of waiting. Row 831 ("I ask around for the location of his home
or his current location") was read `seek` with no target and "his" inside the place slot;
the table built nothing and the turn was `narrate_only`. The NPC replies (rows 862, 1039,
1070, 1083) were bare says whose speaker was given no engine fact about Cordran at all.

## Sources

- **PF1e Diplomacy, gather information** (Core Rulebook, Skills;
  https://aonprd.com/Skills.aspx?ItemName=Diplomacy): "at least 1d4 hours canvassing people
  at local taverns, markets, and gathering places"; DC 10 "for most commonly known facts or
  rumors", "20 or higher" for obscure or secret knowledge; it may be retried. The book does
  not say what success returns beyond the information, nor whether taking 10 is allowed
  (taking 10 is the general rule when not threatened or distracted).
- **Making a request** (same page): "give simple advice or directions" carries a −5 to the
  request's DC (the table's wording; "easy" is my paraphrase);
  with the owner's card of 2026-11-28 ("asking never rolls"), somebody asked directly
  answers by attitude, without a check.
- **Daggerfall's talk window, "Where is → People"** (UESP, Daggerfall: Quest Related Hints,
  https://en.uesp.net/wiki/Daggerfall:Quest_Related_Hints, read through search excerpts; the
  page itself returned 403): townsfolk tell you "the place a particular person can be found,
  like a tavern, store, or house" — the place the game actually holds; somebody who does not
  know says so and you ask another; asked again they may mark it on the map. What its
  players complained of: quest people missing from the talk list until learned
  (dfworkshop forums, via search), and Arena's NPCs telling you to "ask someone else"
  (https://en.uesp.net/wiki/Arena:Directions). I could not confirm from a primary source
  that later Elder Scrolls games dropped "Where is" for quest markers; not relied on.
- **The Alexandrian, Three Clue Rule** (https://thealexandrian.net/?p=1101): "For any
  conclusion you want the PCs to make, include at least three clues." Finding a person here
  now has three routes that do not depend on each other: asking around (the op), asking any
  well-disposed person (their reply), and the quest card that keeps the lead once learned.
- Prior art already in the code: `Engine._knows_home` (the same gather-information shape,
  for where somebody *lives*, reached only through `call_on`), `population.seen_line` and
  `residency.line` (the whereabouts line), `planned.known_to` + `_knowledge_kept` (a reply
  read back against what its speaker knows, asked again with the clash named, then cut).

## Chosen

1. **`ask_after` op** (`Engine._op_ask_after`, CODE_ONLY): Diplomacy against DC 10, or 20
   when the person is under `state.hidden` (the gone-to-ground scheme's own tag). Taken 10
   when 10 beats the DC (not in a fight); otherwise the player's own roll (the dice popup,
   as `track`). 1d4 hours, the world's roll, on the clock; the answer is computed after the
   hours pass, from the body's `at` (`residency.where_of_place` + `residency.line`) or the
   population record (`population.seen_line`). Learned: `knows.whereabouts.<key>` with the
   place in its payload (the one applicator, `refresh`), so a second ask while they are
   still there costs no hours; and the line lands on every own quest whose objective names
   them (`cards.touch`, no clock tick) — the quest carries its lead.
2. **Who is meant** (`Engine.sought`): a name through `_callee` (this town), then anybody the
   campaign holds by name. No words, or a pronoun, is the one person the player's own live
   quests are after (`cards.sought`: an undone objective's engine-written text against the
   campaign's names; "X's ledger" is not X).
3. **The table** (`acts_to_ops._ask_after`): an acting `seek` of somebody the finder holds and
   who is not here builds `ask_after` whole. Not for an indefinite stranger ("a porter" is the
   plan's newcomer), a keeper (their counter is a place of the town; the walk is the plan's),
   or in a fight. A seek with no target counts only when its place slot holds a pronoun
   (row 831's shape) — the closed pronoun list, as `_dwelling_owner` reads possessives. The
   plan's own `introduce`, `advance_time` and Diplomacy check beside it are dropped
   (`apply`).
4. **Replies held to the engine** (`planned._whereabouts_known`, inside `known_to`): every
   speaker gets, for each person the player's quests are after, the engine's line when it is
   common knowledge and they are at least indifferent (`attitude.TELLS_WHEREABOUTS`); "does
   not know" when it is secret; "will not tell" when ill-disposed. The existing
   `_knowledge_kept` reads the reply back against it and re-asks or cuts a clashing place.

## Rejected

- **A new reader act or slot** (`ask_after` act, or `about` on `talk`): the reader's prompt is
  49,214 characters against a 49,228 budget (tests/test_playtest_2026_11_17_reader_budget);
  a slot on `talk` costs ~220 characters across 22 demonstrations. The engine's state (the
  person is held and is not here) decides instead, with no English read.
- **Telling the place in the not-here line** (`scope.look_for`): that would find people for
  free on any mention; 1e makes it cost hours.
- **A regex over the reply for place names**: the house rule is models read, code validates;
  the existing read-back against `known_to` is the targeted repair.
- **Rolling for an NPC asked directly**: owner card 2026-11-28, asking never rolls.

## Second pass

A critic pass over this note and the diff (2026-11-28) confirmed the gather-information
quotes, DCs and retry rule against aonprd, and found three defects, all fixed before commit:
replies here were given the place of a quest person standing in ANOTHER town, and asking
around found them at DC 10 (now the secret DC, and "does not know"); a `seek` with its own
place ("go to the smithy to find Ruska") would have built 1d4 hours of asking beside the walk
(now only a target with no place, or row 831's pronoun-in-place shape); and two line
continuations mangled by a heredoc. It also flagged an unsourced quote in a comment
("doesn't much care"), now dropped.

## Not done

- Whereabouts are given to replies only for the people the player's own quests are after;
  "ask the barkeep where the smith is" with no quest still has no engine fact behind the
  reply (it is told to say it does not know where nothing says).
- A world character with no body yet has no place to give ("nobody can say where they are").
