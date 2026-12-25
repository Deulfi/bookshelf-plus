# foliate-js in Bookshelf

This folder is an unedited copy of
**[readest/foliate-js](https://github.com/readest/foliate-js)**, Readest's fork of
[johnfactotum/foliate-js](https://github.com/johnfactotum/foliate-js) (MIT, see `LICENSE.txt`).
Never edit these files. The reader code that talks to foliate is in `../reader/engine.js`, the
layout in `../reader/style.js`, and our workarounds live there too.

## Which version this is

Commit **`4282f94c61c05c292edeec7551f7e1f234c72e15`** (2026-11-26), the one in Readest v0.12.26.

Not copied, because the reader doesn't need them: `pdf.js` and `vendor/pdfjs/` (see
`READABLE_FORMATS` in `bookshelf/formats.py`), `opds.js`, `dict.js`, `footnotes.js`,
`quote-image.js`, `uri-template.js`, and the UI and demo files. foliate also imports
`construct-style-sheets-polyfill` by its npm name: `reader_import_map` in
`bookshelf/templating.py` makes that an empty module.

## Why Readest's fork, not upstream

Our theme CSS sets `--theme-bg-color`, which only Readest's `paginator.js` reads: upstream would
lose the theme's background behind the pages. Readest is also the more active of the two. A copy
with its commit noted here is simpler for us than a git submodule (no `submodules: true` in CI, no
special Docker checkout, plain `git clone`).

## Updating

Take the commit that the newest Readest *release* uses, not the newest one: the fork gets about 40
commits a week.

1. Find it: the folder `packages/foliate-js` in readest/readest, at the tag of the release, links
   to the commit.
2. Replace the `.js` files here with the ones of that commit, and add any new module they import.
   Keep `LICENSE.txt` and this file, and write the commit above.
3. Run `pytest tests/test_reader_browser.py` and `node --test "tests/js/*.test.mjs"`. Fix what
   fails in `../reader/`. Restart the dev server after each change: the hashes of static files are
   computed once.
4. Read what foliate dropped: `git diff -w bookshelf/static/js/foliate | grep '^-'`. A job that
   it no longer does goes missing without an error, like the conversion of `vw` in 2026-12.
5. Compare a few real books with the old version, in scroll and page mode, on a wide and on a
   phone-sized window. The tests don't cover AZW3 files, Firefox, or a finger on a real phone.

## What our code uses

None of this is a stable API.

- **`view.js`:** `makeBook`; `view.open/init/goTo/goToFraction/next/prev/getCFI/resolveCFI`,
  `view.getTOCItemOf`, `view.book`, `view.renderer`, `view.isFixedLayout`; `view.search` (async
  generator of `{ progress }`, `{ subitems }` / `{ cfi, excerpt }` and `'done'`),
  `view.clearSearch`, `view.deleteAnnotation`; the events `relocate`, `load` and `link` (a jump for
  the go back / go forward history).
- **The book:** `sections[i].createDocument/size/linear/pageSpread/loadContent`, `resolveHref` (its
  `anchor(doc)`), `rendition.layout`, and the events `load` and `data` of `transformTarget`.
- **The renderer:** `getContents` (`index`, `doc`, `overlayer.remove`), `goTo({ index, anchor })`,
  `start/end/size/viewSize/scrolled/columnCount`, `containerPosition` (get and set),
  `nextSection/prevSection/setStyles`, the events `scroll` and `relocate` (`index`, `fraction`,
  `size`), and the attributes in `rendererAttributes` (`../reader/style.js`) plus `animated`.
- **In the page:** the CSS variable `--theme-bg-color` on `<html>`.

## Known quirks

What foliate does, and where our code works around it.

- **Pages would be parsed as HTML.** With `section.loadContent` the paginator loads a page as
  `srcdoc`, which browsers read as HTML, not XHTML. That adds and moves elements (a `<tbody>`, a
  list out of its paragraph), and KOReader finds a position by its path of elements. `Engine.open`
  deletes `loadContent`, so pages load from blob: URLs. That also turns off `section-chunks.js`,
  which splits files over 512 KB because browsers are slow with them in page mode. The largest file
  in the 61 EPUBs of the test library has 229 KB.
- **Viewport units.** The frame of a page is as wide as all pages of the chapter, so `100vw` in a
  book's style sheet would make it grow. `viewportToPx` replaces `vw` and `vh`.
- **A chapter can start in the empty column beside the end of the last one.** `pageSpread` is set
  to `center` for every section, which gives it whole pages. (`left` and `right` break page turns.)
  foliate then moves a chapter of one column to the middle with a transform on `<html>`, which
  `bookCSS` cancels.
- **Layout attributes.** They take px, only `gap` takes %. Each change lays the chapter out again.
  Set `flow` before `no-continuous-scroll`. In scroll mode the side padding is half the margin, the
  scroll area is at most `max-inline-size` × `max-column-count` wide, and a place it goes to lands
  3 px below the top margin. In vertical (Japanese) books there is one row more than
  `max-column-count`, and the margins above and below count one and a half times.
- **Pictures** get a `max-height` in their own style, `!important` and in scroll mode too, which no
  style sheet can change. `limitPictures` does.
- **Page numbers** count columns, and of two comic pages side by side foliate names the one the last
  page turn went to. `#count` turns that into whole pages and the second comic page.
- **The chapter in scroll mode** changes while its heading is still a margin below the screen.
  `#chapterOf` steps back.
- **A page follows the finger** only with the attribute `animated`, which also makes every other
  page turn slide. `#followFinger` sets it during a touch.
- **The paginator scrolls back to its anchor.** After a jump it goes to the target again whenever
  the chapter is laid out again (fonts loading, its ResizeObserver), until another scroll has come
  to rest for 250 ms. `Engine.goToMatch` waits for the layout to settle, moves the view, and does
  so again after the rest.
- **Removing search marks** is slow: `clearSearch` calls `deleteAnnotation` for each match, which
  looks up its place in the book again. We replace it.
- **The end of a block can read back as its start.** `CFI.fromRange` keeps an offset only in text.
  It moves a point between two elements into one of them, but beside a comment the CFI names the
  whole block. `view.getTOCItemOf` then gives the *previous* chapter when the block holds the
  chapter's anchor (a heading's `<span id>`). XPointers name blocks, so `blockEnd()` takes the end
  of the block's last text.
- **`view.getTOCItemOf(target)`** takes what `resolveNavigation` understands (a CFI, an href, a
  fraction or a section index), not KOReader XPointers. Convert first, as `chapterLabelOf` does.

## Scripts in books are blocked outside the vendored copy

foliate sandboxes book pages with `allow-same-origin allow-scripts` and loads them from blob: URLs
of our origin: inline `<script>`, `on*=` handlers and `javascript:` links would run as the signed-in
user. The reader page is therefore sent with a `Content-Security-Policy` header (`_render_reader` in
`routers/reader.py`), which blob: pages inherit: it covers every format. As a second layer for
EPUBs, `../reader/engine.js` listens to the loader's events. On `load` it refuses script files. On
`data`, `blockScripts` puts a `Content-Security-Policy` meta tag (`script-src 'none'; object-src
'none'`) first in every HTML/XHTML page, and strips scripts and `on*` attributes from SVG pages.
When updating foliate, check that `data` still sees the text of a page before it becomes a blob.
`test_books_run_no_scripts` tries an EPUB. For a MOBI, open one whose page has an inline script and
an `onerror` handler that set `window.top.x`, and check that `window.x` stays undefined (the console
logs CSP violations).
