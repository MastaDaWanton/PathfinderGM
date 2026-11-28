# Research: every clause accounted for, and no undone deed narrated (pt-coverage, 2026-11-28)

Lane pt-coverage, playtest 2026-11-27 classes C and F (report-1127/PLAN.md). Builds on
report-1127/research.md §C, which is not repeated here.

## The defects, from the data

- **C, a clause dropped.** Her row 10: "…dip my fingers in the blood of my opponent and
  fling it into the crowd of onlookers", with no act for the fling. Row 20: "I loot the
  Orc's belongings before going over to Pipen to collect my earnings", with only the loot.
  `dropped: []` both times. The owner's P417 lost "and say a kiss on the cheek will
  suffice". The reader already returned a `span` per act, but nothing compared the spans
  with the sentence.
- **F, an undone deed narrated.** Row 83/84: `buy` "order an ale and a turkey leg dinner"
  had no op, nothing was sold, and the fact slot wrote "you reach the tavern and sit at
  the bar to order an ale and a turkey leg dinner". Row 149/150: the give came back
  "Purple Stapler is not carrying the coin for the bed", and the deeds repair, asked
  only for "I will take the raised floor", also wrote "You press the coin into the
  innkeeper's palm".

## Sources

- **TADS 3, the command cycle** (https://tads.org/t3doc/doc/techman/t3cycle.htm, read
  2026-11-28). With `gameMain.cancelCmdLineOnFailure` set, a failed command means the game
  will "cancel processing of the command line even if it has more commands on it"
  (GO NORTH THEN TAKE BOOK: when GO NORTH fails, TAKE BOOK is ignored). Every clause is a
  command, and dropping one is a stated policy. The page does not give the default value;
  I could not confirm it.
- **TADS 2 parser summary** (https://tads.org/t2doc/doc/prssum.htm, via research.md):
  splits at "then", full stops and semicolons.
- **Glulxe with an LLM parser** (https://intfiction.org/t/glulxe-with-llm-based-user-input-parsing/77869,
  via research.md): "TAKE THE DIAMOND AND THE WATCH" became "TAKE DIAMOND". This is the
  documented LLM-front-end failure, and it is exactly class C.
- **Inform 7, WI §12.2 and §12.9** (https://ganelson.github.io/inform-website/book/WI_12_9.html,
  read 2026-11-28). A failed check should "say why and stop the action". The pages do not
  say in words that report rules are skipped. That follows from "stop", but it is my
  reading. `refused_move` already cites the same model.
- **2026 interactive-storytelling literature** (web search, 2026-11-28: "World-State
  Transformations for Neuro-symbolic Interactive Storytelling", arXiv 2605.24719; the AAU
  thesis "Narrative Adherence in LLM driven Games"). The engine is authoritative and the
  narrator may elaborate deltas but never extend them. The papers report the narrator
  contradicting state (a door that was never locked). I did not find a named pattern for
  checking a narrated deed against a refusal. The usual answer is to feed the narrator
  the failure first. This app already does that (the planned slots' refused wording), and
  her two cases got through anyway.

## Options

### C: clause coverage

1. **Chosen: spans vs. sentence in code, plus one targeted re-read of what is left
   over.** `interpret.uncovered` marks the characters of the sentence that any act's span
   (or a claim) covers. A leftover stretch counts only if it holds a word outside a closed
   function-word list (`_FILLER`: pronouns, articles, joins, auxiliaries, and the frame of
   a quotation, "and ask"). Reading for structure against a closed list is the same kind
   of check as `ground`'s "slots are the player's own words", so no English is
   interpreted. Each stretch (at most two) goes back to the same reader with the same
   prompt, so only the last message is new to Ollama's prompt cache. The answer is held to
   the stretch: `ground` against it, and its span must lie inside it. Acts are inserted by
   where their span stands in the sentence, which keeps the player's order. The log
   records what was left over and what came back (`dropped`), so a drop is never silent
   again.
2. **Rejected: a `covers`/clause-list field in the schema** (the model lists its clauses,
   then one act per clause). Ollama does not enforce `prefixItems`/`contains`, so it
   cannot be held to one act per clause (memory `ollama-schema-enforcement`). It would also
   cost prompt budget: there are 300 characters of slack under the reader's window test.
   The spans already exist; the missing piece was the check.
3. **Rejected: splitting the sentence in code before reading** (TADS 2's "then"/period
   split). This is regex reading English, which the house rule forbids, and Glulxe's
   author removed exactly that split. `sequence.clauses` already exists for the turn
   budget and is left as it is.
4. **Rejected: re-reading the whole sentence with "you missed something".** That is the
   instruct-the-model shape that kept failing in World Bible. A model asked the same thing
   twice at temperature 0 answers the same.

### Flourishes kept

The fling, once read, is an `other` act. The deed reader already owes `other` acts on
every still beat (`deed_reader.OWED_ACTS`) and writes them back with the deeds repair.
Coverage is what was missing, so no new channel was built. Making flourishes engine tells
(`pc.flavour`, research.md §C.5) was **rejected**. It would add a second path for the
player's deeds to reach the page beside the deeds repair, and the narrator would then have
two sources that could disagree.

### F: undone deeds

1. **Chosen: a registered narrator check (`gm/checks/refused_deed.py`).** Which deeds are
   undone is decided by structure only: table rows (`missing`, `unheld`), `moved_nothing`,
   a `buy` with no sale or meal resolved, and an act whose own ops were all refused.
   Whether the page shows one is the deed reader's closed `shown`/`after`/`absent` verdict
   (the shape `time_kept` uses for a refused rest). The repair is the house shape: one
   rewrite naming the engine's reason, then a backstop that cuts the sentence and lets the
   engine's own reason stand. The model call happens only on a turn with an undone deed.
2. **The deeds repair is held to the same list.** `_show_declared` runs after the truth
   pass, and it was the source of her coin. Its passage is now also read for the undone
   deeds, and is retried when it shows one. Its last-resort backstop no longer echoes the
   player's whole line when part of that line did not happen.
3. **Rejected: a regex for payment and purchase verbs on the page.** It reads English and
   is world- and phrasing-specific. `refused_move` does use regex, but it predates the
   ruling that models read and code validates.

## Second pass (critic over this note and the build)

- Claim checked: "the reader already returns spans". True: `interpret.ground` keeps a span
  only when it is the player's own words, and her log rows carry them.
- Claim checked: "5 of the 7 flags are real drops". That is my labelling of 95 logged
  turns across every save in the owner's data. The two non-drops are her "Ii ask" (a typo)
  and "I call back … as I walk away" (manner). A re-read of either costs one call and
  cannot add a bare duplicate (`account_for_clauses` refuses a slotless act the reading
  already has). This is a small sample, and I say so.
- Overclaim caught and removed: the first draft said the re-read "fixes" P11. Live, the
  re-read reads "before going over to Pipen to collect my earnings" as `go` and `request`,
  both `intended`. The clause is now accounted for, in the log and in the brief, but it
  builds no op, and there is no purse to collect anyway (class J, wave 3).
- An independent critic agent read this note and the diff. It raised 12 findings, and the
  following were fixed before the suite run:
  - The rewrite hint allowed the player to "reach for it or ask", which the deed reader
    still counts as `shown`. The hint now asks for the sentence without the deed, with
    the reason in its place.
  - The re-read undid `merge_repeats`. The raw reply's spans now count as covered.
  - An act whose span was dropped got duplicated. Now there is no second reading when any
    act has no span.
  - The backstop pasted planner-facing third-person tells at the end of the page. It now
    puts the reason in the cut sentence's place, in the player's terms: the template's PC
    name becomes "You are", the refusal uses `for_a_person`, and a buy that nobody sold
    reads "Nothing is sold to you."
  - Speech rows marked `missing` were treated as undone deeds. Now only hand-overs and
    purchases count.
  - Insertion landed on the first occurrence of the span. It now searches from the gap.
  - Speech verbs counted as filler everywhere. Now only in a line that quotes something.
  - A failed read of the deeds passage was accepted. It is now refused.
  - The docstrings overstated what TADS and Inform say. They are hedged now.

  Kept on purpose: the re-read sees only the fragment (finding 8). Showing it the whole
  sentence would mean a new prompt shape and new demonstrations, and the window has no
  room for them.
- Gap stated: the victory lap still comes back as `go` to "the small area…", which is
  refused as nowhere known. That is a place-words problem (class A, lane pt-intent). A
  demonstration for it does not fit in the reader's 300 characters of slack.
