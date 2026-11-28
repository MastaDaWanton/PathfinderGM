# Rich prose: set dressing, weight, and a demonstration library

feat/rich-prose, 2026-11-28, off integrate/playtest-1127 (95133f7e). The owner picked three
ideas for richer, longer narration that must not cost accuracy. Prior art:
`docs/research/2026-11-28-rich-prose.md` (with its own critic pass), and the 2026-11-21
richer-prose bench (pgm-work `richer-prose-results.md`), whose WHAT IS HERE TO SEE block
and 850-character budget this builds on rather than repeats.

## 1. SET DRESSING: more true detail (`gm/set_dressing.py`)

Beside `planned.see_lines` (UNDERFOOT, the settlement's own words, close by, the ground,
poor light, the hour), the act slot is shown lines built only from held data:

| line | from | when |
|---|---|---|
| this spot in its own words | the place record's `about` | always (it never reached the narrator before) |
| the daylight | the clock, `content/style/set-dressing.json` `daylight` | open-sky places, day parts only; never weather |
| the crowd | `crowds.standing` + the table's `crowd` line | only where the engine laid a crowd |
| a sound / a smell | the table, by place label then by ground | "busy" lines only with a crowd or someone present |
| how the settlement looks | the brief's Architecture / Landscape facts | open-sky places in the streets |
| someone here | the brief's own Looks for one person present | full beats only |

How many: `set_dressing.LINES` by weight (full 4, usual 2, brief 0), walked
least-recently-used. The research's consensus is a few selected senses, not a dump
(Alexandrian "Three of Five", Chain of Density's middle density, FActScore's later-part
precision drop).

**Not held, so not said: weather.** The engine has only on-the-road weather events and a
region's climate. A local weather state would be engine work and a World Bible ask.

**A correction to the owner's example.** The Branford bridge's "long drop" was not
invented by the model: our own floorplan line for every bridge is "a span, and a long drop
either side" (UNDERFOOT, `rules/floorplan.py`). The place's own sentence, "Over the water,
and tolled either way.", was the part the narrator never saw.

## 2. Weight (`planned.beat_weight`, `planned.beat_kind`)

From engine facts only:
- **full**: a first visit (the travel op's new `first` on its biome effect, from
  `new_here`), a stranger first met (the first-meeting reply slot), a fight ended this
  turn, or something found (`room_facts`, `knows_where`, `quest`, `quest_step`);
- **brief**: nothing told, or every act refused;
- **usual**: everything else.

A full beat's act slot is asked for about 700 characters, "four to six sentences, the act
first and then what is here to see", with the beat's budget at 1,350 out of a fight. The
first probe asked "at most" and got 330 characters, so a full beat is asked for its
length; usual and brief beats keep "at most". Inform prints a room in full on the first
visit and abbreviates after (Recipe Book §3.1; BRIEF/VERBOSE); Bicking found Hidden
Door's model, left to pace itself, lingered over a trivial toll.

The slot dressed: the first act; on an arrival the act whose tells are the walk's (the
first probe dressed the goodbye before the walk and left the arrival bare); on a fight's
end the last act.

## 3. The demonstration library (`content/style/passages.txt`, `gm/passages.py`)

23 passages across seven kinds (arrival, conversation, fight, discovery, rest, craft, act),
long and short, each with its own FACTS so the demonstration is the mapping from facts to
prose (Dhingra 2019: references that state facts their tables lack teach invention). No
world's words, no names, no digits. A full beat is shown a long one and an ordinary beat a
short one, picked least-recently-used per kind. Each passage's WORDS feed
`planned.demo_leak`, and every PROSE joins the echo index through
`prompts.demonstrations`, so a copied run is caught like any other demonstration's.

## Padding, found in code (`planned.padded`, `planned._not_padded`)

The first after-run padded long passages exactly as Zhao et al. 2025 predict ("facts
exhaustion"). On 28 first-visit arrivals: a weather word on 14 (2 before) and a mood
sentence on 11 (1 before). The town's social sentence became a person ("The priest-scribes
is old enough to have stopped counting…") on 7 beats (0 before), and invented people rose
from 4 to 7.5. Held at the source and in code:

- a full passage needs `set_dressing.FULL_NEEDS` concrete lines, or it is asked as usual;
- the settlement's social sentence never rides a full passage;
- a floor of a place reads as that place;
- a dressed slot's sentences carrying a weather word the plan does not hold, or a told
  atmosphere, are named in one re-ask; whatever still pads is cut (never the first
  sentence); a re-ask that talks about the prompt is refused (1 of 31 did).

## Measurement (the replay of the two 2026-11-27 games)

Real player lines, each played as one turn from a copy of the save it fits (not chained),
before (95133f7e) and after on the same seeds, with the live narrator
(igorls/gemma-4-12B-it-heretic): 52 ordinary lines (26 of hers, 26 of the owner's
Branford stretch), and 14 arrival lines played twice from copies whose visited-places
record was cleared, so the arrivals are first visits. Two blind scorers per beat
(`pgm-work/richprose-live/rubric.md`: E1 wrong person … E7, colour counted apart), both
arms shuffled together; agreement on "any error" 150/160.

| | before | after (v2) | paired difference |
|---|---|---|---|
| ordinary, errors/beat | 0.29 | 0.33 | +0.04 [−0.12, +0.20], 9 worse / 9 better |
| arrivals, errors/beat | 0.54 | 0.29 | **−0.25 [−0.48, −0.07]**, 0 worse / 7 better |
| ordinary, chars (median) | 330 | 355 | |
| arrivals, chars (median) | 332 | 554 | |
| prose 1-5, ordinary / arrivals | 2.69 / 2.48 | 2.61 / 2.57 | n.s. both |
| weather word, ordinary / arrivals | 15 / 2 | 3 / 3 | |
| copied passage sentences | 0 | 0 | |
| model seconds/turn (paired median) | | ordinary +0.0, arrivals +2.5 | contended, see below |

The before-arm's own rate is the finding the owner asked about: real lines run at 0.29
errors a beat on ordinary turns and 0.54 on arrivals, an order above the 0.03 blind bench.
Most of it is outside this change and in both arms: invented leads in replies (Cordran's
haunts), payments told with none made, the matter slot's garbled rumour ("Korgath Varn's
lost Tahtoalehti"), "Vormoor has no tavern. Go to the inn instead?" on the page, and
"five feet" on the page.

Timing: other sessions were driving the same Ollama throughout, so wall times are
contaminated; the paired model-call seconds are the fairer figure. Nothing was measured
on a 10 GB card.
