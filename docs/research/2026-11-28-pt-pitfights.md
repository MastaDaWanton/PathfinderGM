# pt-pitfights: pit fights anywhere with a bookmaker or a tavern, and the bout opening's purse (2026-11-28)

Playtest 2026-11-27 (her game, report-1127 `audit/audit.md` class J; owner-list note 1).
The pit-fighter start `the-bout-tonight` said "You came for the purse the bout pays" and the
bookmaker said "the one standing gets paid". She put the challenger down, looted, asked
Pipsen for her earnings, and `/gm have I been paid?` answered "no work taken or offered:
the engine holds no wage owed to you" (play/gm_answers.py `_pay`). The purse lived only in
the document's prose (`errand`, `lead.says`); `cards.from_opening` made a situation card
with no job; nothing paid when the fight ended. Asked to "line up another fight", Pipsen
said "I can certainly find you an opponent", and no system could: bouts existed only at
an arena place (`rules/arena.py`). Owner card 8 (2026-11-28): **pit fights at any
bookmaker or tavern/inn; arenas run bigger bouts with bigger purses and renown.**

## Sources

- **PF1e Core Rulebook, Gamemastering, Table 12-5 Treasure Values per Encounter**
  (legacy.aonprd.com/coreRulebook/gamemastering.html, read 2026-11-28): Slow, Medium and
  Fast columns, e.g. APL 1 170 / 260 / 400 gp, APL 5 1,000 / 1,550 / 2,300 gp. The engine's
  `treasure._BY_CR` is the Medium column, and the arena's purse already is "the book's
  treasure for the bout's CR" (rules/arena.py), because the loser of a knockout bout keeps
  their gear.
- **PF1e CRB, Encounter Design:** an Easy encounter is CR APL-1, an Average one CR = APL.
- **PF1e has no pit-fight purse rule.** A search of aonprd/d20pfsrd and the Paizo forums
  found only homebrew (campaign threads "The Pathfinder Pits", "How to run a minigame
  arenas / fight club in a city?"). The Pit Fighter prestige class (Paths of Prestige) is
  flavour and gives no purse. D&D 5e's Xanathar's Guide pit-fighting downtime (50/100/200
  gp by successes) is another game and is not used. **So the pit's purse is a house call,
  made from the book's own table** (below).
- **The Witcher 3, Fists of Fury quests** (gamerguides / fextralife / Prima walkthroughs):
  bare-knuckle bouts are found **at taverns and with bookies** in every region, with small
  stakes (Velen: bets of 1 to 70 crowns); the region's champion fight is bigger and makes
  you "champion". This is owner card 8's shape exactly: small bouts where drink and bets
  are, bigger ones at a named venue.
- **Mount & Blade** (StrategyWiki, Mount&Blade/Tournaments and /Arena; a Warband forum
  post, anecdotal): arena practice fights in any town with an arena pay a little gold;
  **tournaments pay more and give renown** (about 20-25 a win, unconfirmed beyond those
  pages). Taken: renown belongs to the bigger venue only.
- **Oblivion's Arena** (already in rules/arena.py): one match at a time, in the house's
  hours. Kept: one bout a day per house, so a purse cannot be farmed.
- **Skyrim's brawls, what went wrong** (UESP talk pages Skyrim:Fight! Fight!,
  Skyrim:Bloody Nose; Steam threads; the Nexus "Brawl Bug Fix" and the Unofficial Skyrim
  Patch 2.0.7, unconfirmed): players "won the fight, but didn't get the 100 gold", opponents pulled a
  sword mid-brawl, and a yielding opponent that did not "concede" lost the bet. Every one is
  a payout keyed to something other than the engine's own state of the fight. **Lesson
  taken: the purse is paid from the fight's state (the challenger is down, the player is
  not), and the bout's blows are pulled by the bout's state, never a script's guess.**
  Our own opening had both bugs: "Fists only" yet her bite was lethal (the bout's state was
  never on the fighters), and the win paid nothing.

## The option chosen

1. **The opening declares a real job.** A start may list `{"work": "bout", "employer":
   "$lead", "against": "$challenger"}` (validated in `openings.validate`). Staging it opens
   a **taken** job card (`jobs.open_bout`): the employer is the lead, the purse is held as
   the job's pay (the engine's number), and both fighters get `bond.in-a-bout`
   (`Engine._bout_bond`, the same bond `_stage_bout` puts on), so every blow between them
   is pulled to nonlethal and "Fists only" is a rule, not prose. The bout's result is
   written on the card **at the moment the bout ends** (`Engine._settle_bout` ->
   `jobs.bout_ended`), while the bond is still on both, and the job-completion path
   (`jobs._settle_bout_job`, a new bout branch of `jobs.settle`, which before handled
   escorts only) settles it in that same beat: the challenger down, run off or yielded
   and the player up, the purse goes to the player and the card closes `paid`; the player
   down, it closes `lapsed` ("lost the bout"); nobody down, `lapsed`, no purse.
   `jobs.settle` re-runs it as a backstop. `/gm` and the
   bookmaker's reply slot then read the card (`_pay`, `slot_facts`), and the opening's
   errand card is resolved with it so the matter slot stops saying "the purse ... is still
   unclaimed".
2. **Pit bouts at any bookmaker or tavern/inn** (`_op_bout`, `arena.pit_house`). The house
   is, in order: a person here holding a bout job or recorded/written as a bookmaker
   (`arena.BOOKMAKER_WORDS`, matched against the world's role fact and the population
   label: world data, never the player's English); else the keeper of a tavern or inn the
   party stands in (`arena.PIT_PLACES`, the same words `keepers._HOURS` keeps for taverns).
   The pit's bout is smaller: the opponent from the pit's words ("brawler", "pit fighter",
   "thug") at an **Easy** encounter (CR APL-1), and the purse is the same Table 12-5
   (Medium) row read at that lower CR: the book's own "Easy encounters should award
   treasure one level lower than the PCs' average level". So the smaller fight is the
   smaller purse, with no second cut. Where the codex holds nobody that small (a lone
   first-level PC counts APL -2, so Easy is CR 1/4) the pit puts up its smallest at the
   party's average. One bout a day per place, as at the arena. Paid by `_settle_bout`,
   which already pays the arena's house purse.
3. **Arenas: bigger bouts, bigger purses, renown.** Unchanged opponent (Average, CR APL)
   and the Medium column; a win at an arena now also writes a seen deed,
   `deed.renown.arena-bout` (value 0: renown is not morality), the door the deeds ledger
   names for renown ("Recorded for renown and read by nothing"). The world-wide renown
   system is the owner's own future plan (herbalism ruling 2026-10-02), so nothing reads it
   yet; said, not hidden.
4. **Words that ask for a bout at a pit** reach the `bout` op the same way they do at an
   arena: `acts_to_ops.bout_spoken`'s detection now counts a pit house here, and
   `_challenge` lets the pit's house be the one asked.

## Options rejected, with reasons

- **A purse from Profession or Perform checks** (Ultimate Combat Performance Combat's
  victory points, Profession earnings): a second economy beside the treasure table the
  arena already uses; Performance Combat says nothing of purses (rules/arena.py).
- **Paying the opening bout through `_settle_bout`'s purse** instead of a job: it pays,
  but `/gm`, the Journal and the bookmaker's reply read jobs, and the owner's note asks for
  a job the existing completion path pays. The bond is still put on (for the pulled
  blows), with a purse of 0, so the bout is paid once.
- **Pit fights everywhere** (every town, any person): owner card 8 names the bookmaker and
  the tavern/inn; a fight offered by anybody is the "invented system" class I this plan
  removes.
- **A rank ladder / champion title** (Oblivion, Witcher 3): not built, as rules/arena.py
  already records; renown is the deed only.
- **5e Xanathar's purse table:** another game's economy.
- **Matching the player's words for "bookmaker" or "fight"**: models read, code
  validates; the reader's `challenge` and the closed `confirm_bout` question already do it.

## Calls for the owner

- The pit purse is Table 12-5's treasure for the (Easy) bout's CR: 100 gp for anything
  below CR 1, as `treasure` reads the table. At level 1 that is far more than "rent and
  food for a month" (Ultimate Campaign's average cost of living, 10 gp), so the opening's
  errand no longer says that; the book's treasure economy was kept over the prose.
- A challenger who runs from the bout or yields has lost it (Performance Combat's
  knockout bout ends when a side no longer stands); measured live, the challenger fled at
  the first punch.
- The opening's purse is the pit purse for the challenger's own CR.
- A bout won at an arena is a seen deed of renown with value 0.
- The opening bout counts as today's bout at its place: "line up another" is tomorrow.

## Second pass (critic, 2026-11-28)

A separate reader checked the note against the sources and the code before the build:

- **Upheld:** the Table 12-5 values, Easy = CR APL-1, the 10 gp average cost of living, the
  Pit Fighter prestige class carrying no purse (Paths of Prestige).
- **Corrected:** the first draft paid pits from the **Slow** column. The columns are the
  campaign's XP track, not a venue knob, and an Easy fight already pays a level lower, so
  Slow cut the purse twice. Changed to the Medium row at the Easy CR (above).
- **Corrected:** "the existing job-completion path pays it" was not true: `jobs.settle`
  skipped every non-escort card. A bout branch was added.
- **Corrected (design):** judging "challenger down" later, in `jobs.settle`, would key the
  payout to state after the bout (a challenger come round, or killed while looted), the
  Skyrim bug the note cites. The result is now written when the bout ends. A bout that
  ends with nobody down lapses rather than staying open for ever.
- **Softened:** Witcher 3 is a betting model (bet 1-70 crowns, win double), and not every
  Velen bout is at a tavern; it is cited for where bouts happen, not what they pay. The
  Unofficial Skyrim Patch 2.0.7 fix could not be confirmed (the Brawl Bug Fix mods can);
  Mount & Blade's renown numbers could not be fetched (StrategyWiki 403) and stay
  unconfirmed.
