# RapidPDF 2.1.0 plan

Start with drawing inspection at high zoom. The 2.0.0 benchmark showed that
page-by-page resolution makes mixed drawing packs faster. At deep zoom the
editor still enlarges the existing raster, so detail on a large drawing can
look soft. 2.1.0 can improve that detail and make repeat review workflows quicker.

## Planned work

1. **Sharper detail at deep zoom.** During pan and zoom, display the existing
   page image. When the gesture settles, render the visible region at higher
   resolution. Cancel requests for a previous viewport or page. Keep the
   detail cache within the render budget, and test that rotated pages, search
   highlights, image lift, and markup all stay aligned.
2. **Faster navigation through drawing sets.** Add a collapsible PDF outline
   with clickable bookmarks and page labels. Add previous and next view so
   users can return to the same page and zoom after following a link or a
   search result. Load outline data on demand.
3. **Reusable markup styles.** Let users save a few named styles for rectangles,
   lines, and labels. A preset should capture fill, stroke, opacity, and text
   settings. Apply a preset to the active selection or the next shape through
   the existing Properties panel and undo history.
4. **English and Spanish OCR.** Add an explicit English, Spanish, or bilingual
   choice to the existing page-scope dialog. Use selectable language packs and
   show which pages were enhanced, skipped, or failed. Validate text selection,
   accents, and Find after saving and reopening mixed scan packs.

## Release checks

- Compare 2.1.0 against the 2.0.0 Windows baseline for open, page turns, search,
  warm revisits, and process memory. Include real mixed A4/A1 and A0 drawings,
  engineering text packs, photo scans, and several open tabs.
- Measure time to sharp detail after a zoom gesture. Check that leaving the
  page discards the unfinished render, and that repeated zooming stays within
  the cache budget.
- Test reopening files from 1.8.1 and 2.0.0, locked-file recovery, and PDF/print
  interchange. Keep OCR opt-in and preserve the original page objects.
- Test upgrades on Windows 10 and 11. Evaluate signed installer distribution
  before enabling a wider public update.

Editable image stacking is a follow-up candidate. It depends on a PDF appearance
format that keeps those images editable and renders correctly in a second reader.
