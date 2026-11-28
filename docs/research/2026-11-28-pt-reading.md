# Reading comfort: text size and story width (lane 9, owner note 7)

The owner, 2026-11-27: a way to make the central story panel and its font bigger is a
necessary change. Before: `#story` fixed at 18px (17px on a phone), each beat capped at
58ch, the book/desk/board column capped at `--col-max: 880px`, the side panels fixed at
264px. Hiding the sheet only centred the 880px column. `prefs.js` held sound, Steady and
Flourishes only. Electron's default menu does zoom with Ctrl+=, but nobody finds it and it
scales the side panels too.

## Sources

- **WCAG 2.1 SC 1.4.8 Visual Presentation (AAA)**, w3.org/WAI/WCAG21/Understanding/visual-presentation:
  lines no wider than 80 characters; text resizable to 200% without horizontal scrolling
  to read a line. SC 1.4.4 Resize Text (AA): 200% without loss of content or function.
- **Readium CSS** (the EPUB reading-system stylesheet used by Thorium and others),
  readium.org/css/docs/CSS12-user_prefs, CSS14-user_settings_recs, CSS28-migration_guide:
  user settings are CSS custom properties on `:root` (`--USER__…`), applied by the host
  app; font size and line length are separate settings, and they treat them as one
  system because font size changes line length. **Tried and abandoned:** v2's migration
  guide says the *page margins* user setting "has been replaced with a user setting for
  the line length of body copy". The v1 docs set the default line length in `rem` so it
  took the root font size as reference (per the search summary of CSS12; not re-read);
  v2 changed the default to `100%` "to prevent conflicts with the zoom factor". Either
  way, the lesson used here: express width as a line length tied to the type, not as
  margins in absolute units.
- **E-reader practice (Kindle, Apple Books)**, from my own knowledge, not re-sourced here:
  a font size of discrete steps and a margin/line-length choice of three. Stated as
  practice, not cited.

## Chosen

- Two `PGMPrefs` keys beside the sound ones (one store, already synced across windows by
  the `storage` event): `story.size` 16-26px (integer, clamped), `story.width`
  `normal` / `wide` / `widest` = 58 / 70 / 84ch.
- CSS variables on `:root`: `--story-size`, `--measure`, `--col-max`. The measure is in
  `ch`, resolved on the beat itself, so it grows with the text. The
  column cap is computed to hold that measure: max(880px, 0.45 x ch x px + 108px of story
  padding). 0.45em per ch is measured headroom, not a font metric: live, an 84ch beat at
  26px was 878-886px wide, a ch of about 0.41em in the table's face. Defaults give exactly 18px / 58ch / 880px, so an untouched table is unchanged.
- Hiding the sheet now does widen the story when Wide/Widest is chosen: the cap is no
  longer the 880px that made it only centre.
- The control is a Reading card in the one Settings page (which the table already opens
  over the game), placed first when opened from the table. A text size slider like the
  volume sliders; width as a three-way choice like Flourishes.

## Rejected

- **Page zoom (Ctrl+= / Electron `webFrame.setZoomFactor`).** Scales the side panels and
  the top bar too, which is the opposite of giving the story more room; and it would work
  differently in the browser and the desktop app.
- **A free width slider in px.** A line length has a readable range (WCAG's 80
  characters); a free slider invites 140-character lines. Three steps, the widest (84ch)
  just past the guideline for a large text on a wide screen.
- **Width as margins / padding.** Readium dropped exactly this for line length.
- **Shrinking the 264px side panels.** They hold the sheet; the owner's ask is the story,
  and Hide sheet already gives their room to it.
- **A new control in the top bar.** The bar is measured to the pixel at 1000px
  (table.html's top-bar notes); a new button there risks a second row. Settings is one
  click from the table already.
- **Scaling the desk, talk tray and sheet with the story size.** Not asked for, and every
  one of them is hit-tested at its own size; the story is the long reading.

## Second pass

A critic pass read this note and the diff. It found no blocking bug. It flagged the
"Palatino's zero is about .6em" figure as unsourced; the live measurement showed it wrong
(about 0.41em), so the cap's factor became 0.45 with the measurement written beside it.
It confirmed `ch` in a `:root` custom property resolves at the use site, that the mute
switch now leaves the text size alone, and that no fixed 58ch or story size remains.
It noted that the Readium v1 `rem` detail was read from a search summary only.
