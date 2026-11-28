# Rich prose: prior art for three planned narrator changes

Researched 2026-11-28. Primary sources were preferred, and every claim cites its source. Anything that
could not be sourced says so. The critic pass at the end re-checks each claim and marks overclaims.

---

## 1. More true set-dressing in the input

### Data-to-text: does richer grounded input reduce invention?

- **Kasner & Dušek 2024, "Beyond Traditional Benchmarks"** (https://arxiv.org/html/2401.10186v3).
  They tested 7B open models (Llama 2, Mistral, Zephyr) plus GPT-3.5 on fresh structured records.
  Human annotators found at least one semantic error in 76-86% of open-model outputs and 60.6% of
  GPT-3.5's. Two findings bear on this plan:
  - **Sparse input invites invention.** On Wikidata, the simplest records, the paper says "with
    simpler inputs, the models tend to introduce extra information". The dominant error type there
    was *not-checkable* content (~1.01 per output) rather than *incorrect* content (~0.11). A small
    model given little to say pads with plausible additions.
  - **Too much complex input also hurts.** OpenWeather, the most complex domain, averaged more than 8
    errors per output, and over 90% of its outputs had an error. Mistral wrote the longest outputs and
    made the most errors per output, which the authors put down to "leaving more space for errors".
  - So the paper supports *enough* grounded facts, not *maximal* input. It never ran a controlled
    sparse-vs-rich experiment. That reading is my inference from comparing domains.
- **Dhingra et al. 2019 (PARENT), ACL** (https://aclanthology.org/P19-1483/). In WikiBio, 62% of the
  reference texts mention information that is not in the table. Models trained on such data learn to
  invent. **Tian et al. 2019 "Sticking to the Facts"** (https://ar5iv.labs.arxiv.org/html/1910.08684)
  argue that this source-reference divergence encourages unsupported phrases, though hallucination
  persists even with cleaned references.
  - **Lesson for exemplars:** if a demonstration passage contains details that are not in its paired
    input, it teaches the model to invent.
- **Wiseman, Shieber & Rush 2017, RotoWire** (https://arxiv.org/pdf/1707.08052.pdf). The gold summaries
  mention only a subset of the records. A good system has to *select* content, not verbalise all of
  it. Neural models were fluent but unfaithful, and templates beat them on some fidelity metrics. This
  is the founding argument for doing content selection in code: choose which facts to show, rather
  than dumping the whole place record.

### MUD / IF traditions for ambient description

- **Inform 7.** Room descriptions vary by state, for example by whether an object has been examined
  or how often the room has been visited (§3.1 Room Descriptions,
  https://ganelson.github.io/inform-website/book/RB_3_1.html). Ambient atmosphere uses text variation:
  `[one of]…[at random]`, `[as decreasingly likely options]`, `[sticky random]`. Emily Short
  notes these are used "mostly for randomized atmosphere messages and NPC idles"
  (https://emshort.blog/2014/11/18/procedural-text-generation-in-if/). The Recipe Book also
  demonstrates a "by atmosphere" variation token (https://ganelson.github.io/inform-website/book/RB_1_1.html).
  Smell and listen are separate actions with their own responses
  (https://inform-7-handbook.readthedocs.io/en/latest/chapter_3_things/smelling_&_listening/).
- **LP-style MUDs.** A build guide documents per-room smell, listen and search descriptions keyed to
  items, with a `"default"` key for the room as a whole
  (https://ringbreak.dnd.utwente.nl/~krimud/build/Rooms.txt). Function names vary by mudlib. I could
  not confirm a canonical `set_smell` signature.
- **Evennia ExtendedRoom** (https://www.evennia.com/docs/4.x/Contribs/Contrib-Extended-Room.html).
  Descriptions vary by season and time of day, with a general description as the fallback when a
  variant is missing, plus per-room "details".
  - **This is the closest structural match to a curated table by place kind and time.** Author-written
    variants are keyed to state, and the engine picks among them. No generator invents the content.
- **Valve's dynamic dialog (Ruskin, GDC 2012)** (https://www.gdcvault.com/play/1015317/AI-driven-Dynamic-Dialog-through;
  write-up https://emshort.blog/2012/03/16/gdc-2012-talk-on-dynamic-dialogue/). A rule database is
  fuzzy-matched against world facts, and the *most specific* matching rule fires, with less specific
  rules as fallbacks.
  - **Applied here:** a sounds/smells table can be keyed hierarchically (place kind, then settlement,
    then time and weather). The most specific row wins.
- **Emily Short on salience-based selection** (https://emshort.blog/2019/03/05/describing-a-procedurally-generated-world/).
  Templates show repetition once heard often, and salience systems leave coverage gaps.
- **Dwarf Fortress / roguelike flavour text:** not researched; no source checked.

### Tabletop GM advice

- **The Alexandrian, "Description Formulas"** (https://thealexandrian.net/wordpress/47328/roleplaying-games/random-gm-tip-description-formulas):
  - Rooms: list the notable things and where they are, use "Three of Five" (tags from three of the
    five senses), and add a verb.
  - NPCs: an action, what they wear, and one physical trait.
  - Persistent description: layer new details in as the scene goes on instead of front-loading them.
- **Gnome Stew** (https://gnomestew.com/elements-of-description/) also says to pick the three senses
  that matter, not all five.
- **The Alexandrian, "Boxed Text Pitfalls"** (https://thealexandrian.net/wordpress/48312/roleplaying-games/gm-dont-list-13-boxed-text-pitfalls):
  - *Freeze-frame:* the text runs on while the players can't act. Break it into "actionable chunks".
  - *Remote control:* the text tells the PCs what they think or feel. This maps directly onto a
    narrator authoring the PC's reaction.
  - Alexander gives no length cap. A commenter cites an old WotC guideline of three sentences or
    fewer, which is unverified.
- **Sly Flourish** (https://slyflourish.com/writing_awesome_readaloud_text.html): under 250 words,
  cut 25% of the draft, and pick one main takeaway first.
- **Consensus across sources:** description is short and selected (three senses, a handful of key
  elements), and more arrives through interaction. Nobody advocates long, exhaustive set-dressing.

---

## 2. Length decided by event weight

### Does longer output raise the error rate?

- **FActScore, Min et al. EMNLP 2023** (https://arxiv.org/html/2305.14251v2), §3.4, Fig. 2: "Across
  all LMs, the later part of the generation has significantly worse precision." This was measured on
  biographies with InstructGPT, ChatGPT and PerplexityAI. The authors attribute it to earlier facts
  being more common in pretraining, plus error propagation.
- **Zhao et al. 2025, "How Does Response Length Affect Long-Form Factuality"** (https://arxiv.org/html/2505.23295v1).
  - Factual precision is the share of supported atomic facts. It fell from ~94.5% at 100 words to
    ~90.5% at 500 words (GPT-4o, biographies), and from 98.1% to 96.9% on fact descriptions.
  - Error propagation was weak: lag-1 autocorrelation ~0.1. Long context was ruled out.
  - The main cause is **facts exhaustion**: the model runs out of reliable material and fills in.
    Splitting the same budget across two topics raised precision by 2.3-2.9 points.
  - **For this game:** a long passage is safe only if the input carries enough true facts to fill it.
    Length should scale with the *supply of grounded facts* as well as with salience.
- **Yang et al. 2025, "Hallucinate at the Last"** (https://arxiv.org/abs/2505.15291): in long-document
  summarisation, hallucinations concentrate in the final part of the output.
- **Kasner & Dušek (above):** more output tokens gave more errors per output.

### Pacing and beat importance in narrative systems

- **Ian Bicking's Hidden Door review** (https://ianbicking.org/blog/2025/08/hidden-door-design-review-llm-driven-game).
  Passages run about one beat each, but the LLM "has no sense of pacing": a trivial coin toll got
  lingered over.
  - That is the failure that length-by-weight targets: the model cannot judge importance, so code
    must.
- **Hidden Door itself.** Hilary Mason describes a "controllable story engine" with structured beats
  and a world database, split into many small AI tasks
  (https://aigamechangers.substack.com/p/the-machine-is-not-itself-creative). I found no published
  per-beat length mechanism.
- **AI Dungeon / Latitude.** Their documentation covers context budgeting (Author's Note at most 3-4
  sentences; Story Cards ~25% of the dynamic context) but no salience-driven output length
  (https://help.aidungeon.com/faq/what-goes-into-the-context-sent-to-the-ai). Not sourced: whether
  Latitude ever tried length-by-importance.
- **Ruskin (above):** salience there selects *which* line, not how long it is. I found no game-industry
  primary source tying passage length to event salience. That part of the plan appears to be novel
  and is unsourced.

### Enforcing length with models

- **LIFEBench, NeurIPS 2025** (https://arxiv.org/abs/2505.16234), 26 models.
  - Most models follow short length instructions reasonably well but deteriorate sharply past a
    threshold.
  - They also stop early, write far too little, or refuse.
  - Reasoning models follow length best.
  - For this game's range (tens to a couple of hundred words) the instruction alone is roughly
    workable, though the benchmark used word targets, not sentence counts.
- **Isometric MT length control** (https://arxiv.org/pdf/2506.04855). Length control in few-shot
  prompting needed demonstrations *and* matching instructions together. Either alone failed, and
  going beyond 5 shots added little.
- **GRAD** (https://arxiv.org/pdf/2510.01165): short, focused demonstrations produced shorter answers.
- **Not found:** a study of min/max *sentence-count* enforcement, or slot counts, in small local models.
  - The project's own Ollama finding (enums and required properties are enforced, `contains` is not)
    suggests a schema of N required sentence slots is the mechanically enforceable route.
  - Untested: whether this produces padding when N exceeds the fact supply. Zhao's facts-exhaustion
    result predicts that it will.

---

## 3. Demonstration libraries and few-shot style exemplars

- **Copy bias is a known ICL mechanism.** Ali, Wolf & Titov, "Mitigating Copy Bias in In-Context
  Learning through Neuron Pruning", EACL Findings 2026 (https://arxiv.org/html/2410.01288v2): a small
  set of neurons favours copying from demonstrations over task recognition. Pruning them improved ICL
  across tasks. Copying from in-context text is also the known function of induction heads
  (see the repeated-n-gram masking paper surfaced at https://arxiv.org/pdf/2408.11546v2.pdf; that
  paper was not read in full).
- **Demonstrations surface memorised text.** A study of ICL and memorisation
  (https://arxiv.org/abs/2301.09790v2) found demonstrations without labels were the strongest trigger
  for memorised output. Its tasks were classification and NLI, not stories.
- **Prompting barely moves novelty.** Measured by unseen n-grams, inference-time methods "including
  providing novel in-context examples" had much smaller effects than scale or post-training
  (https://arxiv.org/html/2504.09389v2).
- **Exemplar length steers output length** (GRAD and the isometric MT paper above). This is
  consistent with the project's rule that *the shape of the prompt becomes the shape of the output*.
  Instruction volume loses to demonstration volume.
  - **Implication:** exemplar length pulls output length, and the length instruction must agree with
    it (in the MT study, demonstrations alone were not enough). A long exemplar fed to a low-weight
    beat risks inflating it. Pick exemplars by the target length band.
- **Diversity of examples.** Selecting diverse demonstrations improves ICL robustness, and a
  homogeneous set is "hit or miss" (https://arxiv.org/pdf/2505.01842v1, a retrieval/accuracy setting).
  Ghods et al. found LLM homogenization largely disappears once a little context is supplied
  (https://a-menon.github.io/assets/pdf/LLMHomogenization.pdf).
  - **Not found:** any controlled study of *rotating* exemplars against fixed ones for output
    diversity.
- **Divergent exemplars teach invention** (Dhingra; Tian, §1). A demonstration that describes details
  absent from its paired input will train the model to invent.
- **Not found:** any measured rate of verbatim exemplar copying in small (≤12B) models on creative
  prose. **Recommendation:** measure it locally rather than rely on the literature, for example the
  longest shared n-gram between output and exemplars, or the 8-gram overlap rate. That fits the
  project's detect-mechanically rule.
  - CopyBench (https://arxiv.org/pdf/2407.07087) measured *training-data* copying, not exemplar
    copying. Even 7B models showed non-literal copying there, and larger models copied more.

---

## Synthesis for the three changes

1. **Grounded detail.** Feed a *selected* set: about three senses, a handful of key elements, and one
   action, drawn from a code-keyed table (Evennia/Valve: most specific row wins). Do not feed
   everything. Sparse input invites padding (Kasner & Dušek), while overloaded input multiplies errors
   (the same paper's OpenWeather domain).
2. **Length by weight.** Cap length by *both* salience and the number of grounded facts supplied
   (Zhao: facts exhaustion; FActScore: late-position errors). Expect worse prose at the end of long
   passages. Errors cluster there, so validators should weight the tail.
3. **Exemplars.**
   - Match the exemplar's length band to the target, since it drives output length.
   - Pair each exemplar with its own input, with every detail traceable to it, since divergence
     teaches invention.
   - Rotate exemplars. This is unproven but low-risk.
   - Detect copying mechanically (n-gram overlap) and repair with a targeted call.

---

## Critic pass

Each claim above was re-checked against its source.

- **"Sparse input invites invention" (Kasner & Dušek). PARTIAL OVERCLAIM, now flagged in place.**
  The paper's sentence ("with simpler inputs, the models tend to introduce extra information") is a
  per-domain observation. It is not a controlled manipulation of input richness, and the paper never
  states that richer input reduces hallucination. The "both ends hurt" reading is my inference.
- **Kasner & Dušek percentages. VERIFIED (v3):** 76-86% by human annotation, 89-94% by the GPT-4
  metric. v1 had reported 91% for the GPT-4 metric. Quote v3.
- **FActScore late-position claim. VERIFIED** verbatim (§3.4, Fig. 2), but for biographies only and
  for 2023 models. Generalising it to fiction narration is an extrapolation.
- **Zhao et al. numbers. VERIFIED** from the HTML. The main results are GPT-4o. Llama-3.1-8B appears
  only in an autocorrelation appendix, so effect sizes for a 12B model are not established. The
  absolute drops are small (1-4 points over 5x length). **Do not overstate "longer means much worse".**
- **"Hallucinate at the Last". Abstract only.** Models and magnitudes were not checked.
- **Valve "most specific rule wins". VERIFIED** from Short's write-up. I could not load the slide PDF
  (it was too large to fetch). "Most criteria matched" was not confirmed as the exact mechanism.
- **Alexandrian "Three of Five". VERIFIED.** The WotC "three sentences" guideline comes from an
  **unverified comment**, not from Alexander.
- **Sly Flourish "under 250 words / cut 25%". VERIFIED.**
- **Evennia ExtendedRoom. VERIFIED** (v4 docs). Older versions differ.
- **LPMud smell/listen. Partially verified.** One build guide confirms the pattern. Function names are
  unconfirmed.
- **Inform `[one of]` usage for atmosphere. VERIFIED** via Emily Short's blog, and the Recipe Book
  example index was checked.
- **Bicking on Hidden Door. VERIFIED** as one reviewer's opinion, not a measurement.
- **LIFEBench. VERIFIED** from the abstract and conclusion. I did not read the per-model numbers, so
  the claim that short lengths are "roughly workable" for this game's range is inferred.
- **Isometric MT and GRAD length effects. VERIFIED** from abstract-level excerpts. Both confound
  exemplar length with instructions or selection. **Exemplar length as the "strongest" length signal
  is an OVERCLAIM**: the MT paper says demonstrations alone were *insufficient*. Corrected reading:
  exemplars and instructions must agree. Where they conflict, MT models disregarded the length
  constraint.
- **Copy-bias paper. VERIFIED** as a mechanism claim. Model sizes were not confirmed.
- **Memorisation via demonstrations (2301.09790). Search-snippet level only.** Not read in full.
- **Ghods et al. homogenization. Search-snippet level only.**
- **The novelty paper's "novel in-context examples have smaller effects". Snippet level.**
- **Gaps stated plainly:**
  - No source was found for salience-driven passage length.
  - No source was found for verbatim exemplar-copying rates in small models.
  - No source was found for rotating against fixed exemplars.
  - No source was found for sentence-count enforcement in local models.
  - Dwarf Fortress and roguelike flavour text, Angry GM, and the Dungeon Master's Guide's boxed-text
    advice were not researched.
