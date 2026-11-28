# pt-promises: an NPC promise is one the engine can keep (2026-11-28)

Playtest 2026-11-27 (report-1127 `audit/audit.md`, class I; owner card 7). Pipsen the bookmaker
answered "line up another fight for me" with "I can certainly find you an opponent" (her turn
18), then "I'll see what I can do to find you a worthy opponent" (turn 20), and an unasked
answer the next beat "I'll keep my ears open for your next bout" (turn 22, kept off the page only
because it failed `_answer_the_question`'s own shape). Nothing recorded any of it and nobody ever
came. At the guildhall, "I want to register to be an adventurer" got "That requires a formal
standing within the guild; I can process your papers if you have the necessary credentials"
(turn 69): there are no papers, roll or credentials anywhere in the engine. The guild's real
offer, a week of guard work, came only when she asked what the credentials were (turn 71).

The reply slot (`gm/planned.py`, `build_plan`) is free speech. It was already read back for
invented work (`_no_job_made_up`, `beat_verify.invented_job_sentence`) and for contradicting
what the speaker knows (`_knowledge_kept`). Nothing read it for undertakings, so the job check
answered "none" on all three of Pipsen's lines: none of them names a task, a place or a sum.

## Sources

- **PF1e.** I found no rule. The CRB and GameMastery Guide treat NPC dialogue as the GM's, and
  a GM who promises the player something owes it in play. Nothing to cite, so this is a design
  call, not a rules call.
- **"Empty Commitments: When Agents Promise What They Cannot Deliver"** (Tang, Shen, Wei et al.,
  arXiv 2610.01045, read from the abstract page). This is the exact defect. An agent says "I will
  remind you tomorrow" when its runtime has no scheduler. Over 293 follow-up requests, four
  open-weight 8-14B models made empty commitments on **45.9%** of replies when no tool existed and the runtime was not
  described, against 4.4% for a frontier model (whose failures were mostly deferring and asking).
  That is our model class.
  - Telling the model its runtime nearly halved the failures where nothing was doable.
  - A directive capability card ("you cannot...") removed most of them but **caused the most
    over-refusal**.
  - **A checker in the loop that rewrites flagged replies removed more failures at a smaller
    over-refusal cost.** Theirs is a setup-blind detector, deterministic feasibility rules and a
    response judge; ours (a closed model question, code-side terms) is analogous, not the same.
  - Their outcome taxonomy separates a true failure from an **honest deferral**, which is owner
    card 7's "honest line".
- **Inform 7, future events** (Inform 7 Handbook ch. 8, "Future Events"; Writing with Inform
  §9.11 by reference only, not fetched). The engine holds the appointment: "X happens in four
  minutes from now", with the consequence in an "At the time when" rule. A condition is checked
  when the event fires, by the rule's own code ("if ...: do nothing"), not automatically. An event
  fires once per scheduling; repeating the triggering action re-arms it. A late event still fires "as soon as possible" for 30 minutes after its
  time (from forum answers, not the manual). Taken: a time held by the engine, conditions checked
  at firing, fires once.
- **Skyrim's courier** (UESP Skyrim:Courier, via search summary; the page itself was not
  fetched). The courier is one scripted NPC who seeks the player out wherever they are, reportedly takes up
  to about 24 hours depending on travel, and delivers a letter that starts the follow-up. Taken:
  the person comes to find the player, which is the owner's wording. Refused: across the whole
  map. Ours finds the player only in the same settlement (owner call 2).
- **Minecraft GPT-4 NPCs** (cited in the LLM-NPC survey results, arXiv 2402.18659 and related;
  second-hand). When the give-item function failed, the NPC still said it had given the item.
  Listing the NPC's limitations in the prompt helped. That is the capability card again, which
  this house has measured losing to demonstration (CLAUDE.md, "instruction volume loses to
  demonstration volume").

## Chosen

Detect with a closed model question, decide in code, repair with a targeted call, and let the
engine hold whatever is kept.

1. **Detection is a closed model question** (`beat_verify.promised_sentence`). It runs over the
   reply's numbered sentences. One enum gives the sentence (or "none"), the other gives what it
   undertakes: `a fight`, `work`, `word of someone or something`, `papers or membership`,
   `something else`. Required properties and enums are enforced by Ollama's grammar
   (memory: ollama-schema-enforcement, 6/6). Services of the moment (a room made up, a meal
   brought, the work being offered now) are not promises, and the demos show one. `work` is left
   to the existing job check, so one line is never rewritten twice.
2. **Keepability is code** (`rules/promises.py terms_for`). A fight is keepable when the speaker
   stages bouts at a place they keep. Today that means an arena's master, the one house
   `Engine._op_bout` runs (`arena.bout_place`, the single predicate pt-pitfights widens to
   bookmakers and inns). The terms are the next whole hour, at least an hour off, when that place
   is open and today's bout is not yet staged. Times are said by `jobs.when_words`, so a meeting
   is worded the same way a job's is.
3. **The repair.**
   - When the promise is keepable, the slot is asked again with the engine's terms named ("X
     comes and finds the player at 7 o'clock tonight with a bout at the arena"). The promise is
     recorded once the remake holds.
   - When it isn't, the slot is asked again for an honest line: say what they can do now or that
     they can't, maybe "come back another day", and promise nothing later.
   - The remake is read again. Still a promise that can't be kept: the sentence is cut, the
     house's shape (`_no_job_made_up`). The cut is the last resort after two writes, not the
     policy; the policy is the rewrite.
4. **The engagement is an ActiveEffect** (`bond.promised` on the speaker; law 2). Its payload
   holds who it is for, what about, the place and the settlement, and the minute. Its tell is the
   line the speaker says on the page. `known_to` lists it, so the speaker's later replies are
   read against it by `_knowledge_kept`.
5. **Keeping it** (`promises.settle`, run once per batch beside `jobs.settle`).
   - When the minute comes, the player is in that settlement and not fighting: the speaker is
     moved to the player, a tell says they came as promised and where the bout is, and the
     effect is removed.
   - When the player is elsewhere for a whole day past the minute, it lapses quietly.
6. **"Register as an adventurer"** goes through the same `_knowledge_kept` read. A keeper who
   takes on hands by the week (`jobs.hires_hands`, which includes the guildhall) knows one more
   fact: "that work is how anyone stands with them; they keep no roll, register, papers, ranks
   or credentials". A reply inventing papers then contradicts what its speaker knows, and is
   asked again with that fact named.
7. **`_answer_the_question`**, the other door that puts an NPC's words on the page: an answer
   holding an unkeepable promise is not kept, and Continue carries it, as an answer that fails
   that door's shape already is. The planned reply slot, which has the repair, answers next.

## Rejected

- **Blocking promises outright** (the plan's first wording, "recorded or not made"). The owner
  chose rewrite (card 7). The paper measured the directive capability card as the most
  over-refusing mitigation.
- **A capability card in the reply prompt alone** ("you cannot arrange anything later"). This is
  instruction against demonstration, which this house has measured losing, and the paper finds
  it over-refuses. The honest-line redo is a targeted call, used only after detection.
- **A free-text promise store** (record the NPC's words and have the narrator honour them
  later). A model would author state. Nothing could check the promise was kept, and it is the
  "parallel store" law 2 forbids.
- **Regex for "I'll" / "I will"** as a gate before the question. That reads English in code
  (models-read-code-validates). One extra closed call per reply is the cost, and it is stated.
- **Staging the bout the moment the speaker arrives.** A fight starts only on the player's word
  (declared-violence ruling). The speaker says where it is, and the player's `challenge` there
  runs `_op_bout` as it always does.
- **Finding the player in another town, courier-style.** That needs a carrier system across
  settlements, and nothing in the engine routes a person between towns for a message. Owner
  call 2.

## Second pass

A critic sub-agent checked this note against the arXiv abstract and the Inform handbook page
(UESP refused the fetch, 403). It confirmed the paper's numbers and findings. Corrections applied:
- The paper's measurement conditions were stated.
- Its checker's parts were named.
- Inform's "fire once and reschedule by hand" was an overclaim. It now reads: re-armed by the
  trigger, with the condition checked by the rule's own code.
- "Detect mechanically" was wrong for a model question.
- The cut is now called the last resort, not a block policy.
- The Skyrim timing is marked "reportedly".
- The Minecraft claim stays marked second-hand, unverified.
