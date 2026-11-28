# pt-schemes: schemes cast locally, timed from the start, silent until told

Lane `fix/pt-schemes`, playtest 2026-11-27 (PLAN class M, audit §4 item 2). Three defects
in `rules/schemes.py`, all measured in the two sessions of that day:

1. **Cast from anywhere.** `_pick_person` fell back to the whole world's cast when the
   town's own was spoken for (Aurvantis has four cast rows per town; A Small Favour alone
   wants four people, The Lost Thing two more). The same Morsel Duskwatch (home Moldwarren)
   was the victim in her Vormoor and the owner's Branford. The patron was `conflicts[0]`,
   "a faction within Ashgate Reach", in both towns, neither of which is in Ashgate Reach.
2. **Timed from clock 0.** `since(campaign)` used `start = 0`. Her game began at 18:00
   (clock 1080), so "24h" opened the errand 12 h 4 min into play.
3. **Asides about quests nobody offered.** The owner's answer 7 (docs/known-matters.md
   §4.2) hushed only *progress* steps on an unheard quest. `witness-speaks` is a clue step,
   so it spoke on the open tick. `grants_on_open` also put "$giver would not meet your eye
   when asking" on the sheet's noticed list (it reaches the brief) before anyone asked.

## Prior art

PF1e has no rule for this. It is GM craft, so the sources are GM advice and other systems.

- **Blades in the Dark.** Faction clocks tick off-screen, and news reaches the crew through
  their own contacts during downtime (https://bladesinthedark.com/node/37, already cited in
  report-1127/research.md). The factions acting on a district are that district's own.
  I could not find a primary-source sentence saying a faction must be local, so treat
  that as my reading of play, not a rule.
- **Dungeon World fronts.** A danger acts offscreen ("think offscreen too"), and its effects
  are shown when they reach the spotlight (https://roll20.net/compendium/dw/Rules:The%20GM,
  https://roll20.net/compendium/dw/Fronts). A portent the players have no stake in is not
  narrated to them. This is the shape answer 7 already took, generalised here.
- **RimWorld storytellers.** Cassandra and Phoebe run a fixed intro counted from the
  colony's start: Cassandra's first "on" phase begins on day 11, Phoebe's on day 13
  (https://rimworldwiki.com/wiki/Cassandra, https://rimworldwiki.com/wiki/Phoebe_Chillax).
  Randy has no guaranteed safe window and is the storyteller players pick for exactly that
  (https://rimworldwiki.com/wiki/AI_Storytellers). The wiki does not say what "day 11" is
  counted from; that it is the colony's start is my inference (a new colony begins on day
  1), not a sourced claim. These are community wiki figures and may lag the game.
- **Mythic GME 2e, Characters List.** Characters are added to the adventure's list as play
  introduces them, and later scenes draw from that list (2e, "Add List Elements", p. 111,
  per a community discussion; I did not open the book). The cast is the adventure's, not
  the world's.
- **Witcher 3 / CDPR (Sasko, GDC 2023)** via report-1127/research.md: NPCs "talk about what's
  important for them". An aside that serves a plot the player hasn't met is the anti-pattern.

What was tried and abandoned, in this repo: holding progress steps until a quest was
*taken* "broke eighteen scheme tests whose stories move without a take-up"
(`_progress_not_taken`'s docstring). The owner then ruled that the story moves and says
nothing. The fix below keeps that ruling. It gates on *heard* rather than *taken*, and it
hushes the step rather than holding it, except for the open grant.

## Chosen

1. **Local cast.** `_pick_person(..., local=True)` for every slot that stands a body in
   the scene (`_role_for(place=True)`): this town's cast whose role fits, then anybody of
   this town's cast. When those run out, the existing nobody-in-particular branch mints a
   townsperson. The page names them by a descriptor ("the elder", where it used to be the
   bare role word "standing"). Their true name comes from the town's pool, their face from
   `names.face_of`, and their people from `person_words.settle_people`, the way
   `jobs._mint` makes a caravan hand. Background ties (`place=False`) still draw from
   anywhere, because a tie is about the past.
2. **Local patron.** `_local_conflict` picks the conflict whose `holds` equals the town's
   nation name (`maps.nation_of`), else the first. On Aurvantis all 64 towns match. On
   Pangrella, `holds` is prose ("controls several key workshops … in Kaldrimia,
   Vedrazhia…"), so none match and it falls back. Reading that prose for place names would
   be guessing, so it is asked of World Bible instead (docs/for-world-bible.md §38).
3. **Clock from the start.** A new `Scene.began` field is set where a campaign sets its
   opening hour (both branches of `new_campaign`) and is saved. `since(campaign)` counts
   from it. Older saves read 0, as before.
4. **Silent until told.** `_nobody_told(scene, inst)`: the instance has quest cards, every
   one is UNHEARD, and none of its news has reached the player. While that holds:
   - every perceptible step fires hushed (it moves, says nothing, banks no XP line), except
     `news` and `bring_in`, which put something in front of anyone;
   - the open's grants to the PC are held (`inst["held_grants"]`) and given on the first
     tick after a beat carried the quest (`cards.note_heard`);
   - an ending that resolves an unheard card resolves it at once. Without that, the card
     would wait in `pending_resolve` for a perceptible line that would name it, and the
     pull would keep offering a dead errand.

## Rejected

- **Hold non-progress steps until heard** instead of hushing them. Endings (`moot`,
  `moot-untaken`) would never land on an untold story, the instance would stay unfinished,
  and it would count against `MAX_FRESH_OPEN = 2` for ever.
- **Cast from the region or nation when the town runs dry.** That still produced
  strangers from another town. The ruling is "local town", and a minted townsperson is
  real (seen-people-are-real) and grounded in the town's own name pool.
- **Time from arrival in each town.** Read as the brief's "when the player arrived"; the
  measured defect is the clock-0 epoch. Every scheme opens once per campaign, so this is
  left as an owner call.
- **Stripping `say` from every open grant in content** (what design-d did to
  the-lost-thing). Nine documents would need rewriting, and their fairness gates hang on
  those tags. Holding the grant in code fixes all nine at once.
- **Regex over the conflicts' `holds` prose** for town names. It reads the world's English
  and guesses. Asked of World Bible instead.

## Left as found

- A hushed step's `knows.*` grants still land, as they did under answer 7. A grant
  without a `say` is named by its tag leaf ("reached wild"), and `Actor.noticed()` lists
  any name with a space in it, so a hushed objective can still put a leaf name on the
  brief. This is pre-existing; I did not measure it reaching a page.
- An opening's own lead (Pipsen Duskwatch, a Bogflote resident in Vormoor) is cast by
  `rules/openings.py`, not by schemes. That is out of this lane.

## Second pass

A critic pass read this note and the diff. It found, and these were fixed:
- two `\`-continuations collapsed to spaces (the heredoc trap);
- "the kin" and "the companion" as page names, now a per-role descriptor table
  (`_ON_THE_PAGE`). Capitalising a tell's first letter was tried and dropped: readers match
  a person's name in a tell case-sensitively;
- `settle_people` ran before the minted person was moved to their slot's place;
- held open grants were released on an *overheard* errand, though their lines say "when
  asking". They now wait for the errand to be offered, taken, or delivered as news
  (`_put_to_them`);
- this note's RimWorld claim was an inference, and is now labelled as one.
It confirmed that quests become heard only through the pull (`cards.note_heard`, never a
scheme step), that the news- and bring_in-led schemes are not hushed, and that no other
copy of `conflicts[0]` or the clock-0 anchor exists. One `anywhere=True` read remains: the
opening lead in rules/openings.py, which is out of this lane.
