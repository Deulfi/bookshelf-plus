// Browser reader entry point. The page inlines everything as JSON (see routers/reader.py):
// the book, the merged reader configuration and the user's saved preferences.
import { pageIcons } from './config.js'
import { Engine } from './engine.js'
import { Prefs } from './prefs.js'
import { Position } from './position.js'
import { Bars } from './bars.js'
import { TapMap, drawPreview, findPattern } from './tap-pattern.js'
import { loadPlugins } from './elements/index.js'
import { Panels, buildTOC, buildSearch, buildSettings } from './panels.js'
import { ChapterFlow } from './chapter-flow.js'
import { Sync } from './sync.js'
import { bookFile, keepOffline, savedBook } from './offline.js'
import {
    activeTheme, applyChromeTheme, bookCSS, onSystemThemeChange, rendererAttributes,
} from './style.js'

const boot = JSON.parse(document.getElementById('reader-bootstrap').textContent)
// Without a connection, or when the server is slow, the service worker shows this page without a
// book (boot.offline): the book is then the copy saved on this device.
const book = boot.book ?? await savedBook(Number(location.pathname.split('/')[2]))
if (!book) {
    location.replace('/offline')
    await new Promise(() => {}) // leaving the page
}
if (boot.offline) {
    document.title = `${book.title} · Bookshelf+`
    const query = new URLSearchParams(location.search)
    if (query.has('at') || query.has('fraction')) // like read_book in routers/reader.py
        boot.resume = { progress: query.get('at') ?? '', percentage: Number(query.get('fraction')) || 0 }
    history.replaceState(history.state, '', location.pathname) // a reload tries the server again
}
const { config } = boot
config.tapPatterns = boot.tapPatterns ?? [] // page mode tap grids, see services/tap_patterns.py

const findIcon = pageIcons()
const icon = name => findIcon(name) ?? document.createElement('span')

const engine = new Engine(document.getElementById('view'), { xpointers: book.format === 'epub' })
const prefs = new Prefs({
    config, userId: boot.userId, serverPrefs: boot.prefs, url: boot.prefsUrl,
})
const position = new Position({ book, userId: boot.userId, offline: Boolean(boot.offline) })
// The saved copy may not know the newest position: ask now, look at the answer once the book is open.
const answer = boot.offline && !boot.resume ? position.remote() : null
const panels = new Panels()

const flush = () => Promise.all([position.leave(), prefs.flush()])

const ctx = {
    book, config, engine, prefs, panels, icon,
    theme: () => activeTheme(config, prefs),
    flush,
}

// ---------- appearance ----------

function applyAppearance() {
    const theme = activeTheme(config, prefs)
    applyChromeTheme(theme)
    if (!engine.renderer) return
    applyLayout()
    engine.setStyles(bookCSS(config, prefs, boot.fontsUrl))
}
function applyLayout() {
    engine.setAttributes(
        rendererAttributes(prefs, engine.view.getBoundingClientRect(), engine.vertical))
}
prefs.addEventListener('change', ({ detail }) => {
    applyAppearance()
    if (detail.keys.includes('flow') && prefs.get('flow') === 'paginated')
        showTapPattern(prefs.get('tapPattern'), 3000)
    if (detail.keys.includes('autoAdvance')) chapterFlow?.setEnabled(prefs.get('autoAdvance', true))
    updateWakeLock()
})
onSystemThemeChange(() => {
    if (prefs.get('theme') === 'auto') applyAppearance()
})
applyChromeTheme(activeTheme(config, prefs)) // before the book loads, to avoid a white flash

// ---------- open the book ----------

const status = document.getElementById('reader-status')
let chapterFlow = null
let bars = null
try {
    await engine.open(await bookFile(book))
} catch (error) {
    console.error(error)
    status.textContent = 'This book could not be opened in the browser.'
    status.hidden = false
    throw error
}
applyAppearance()
new ResizeObserver(applyLayout).observe(engine.view)

await loadPlugins(boot.plugins ?? [])
bars = new Bars(ctx, config.layout)
const toc = buildTOC(panels.get('toc').querySelector('.panel-body'), engine, () => panels.close())
buildSettings(panels.get('settings').querySelector('.panel-body'), config, prefs, {
    onArrangeBars: () => panels.show('bars'),
    onTapPreview: holdTapPattern,
})
buildSearch(panels.get('search').querySelector('.panel-body'), engine)

// ---------- bar editor (a window between the bars; edits show on the real bars) ----------

let barEditor = null // Promise of the editor handle, mounted the first time the window opens
const tapGuide = document.getElementById('tap-zone-guide')
panels.addEventListener('open', ({ detail }) => {
    bars.show(panels.docked) // beside a docked panel the book stays usable: bars auto-hide
    if (detail.name === 'toc') toc.reveal()
    if (detail.name === 'bars' && !barEditor) barEditor = openBarEditor(detail.panel)
})
panels.addEventListener('closed', async ({ detail }) => {
    if (detail.name !== 'bars' || !barEditor) return
    showTapZone(null)
    chapterFlow?.demoDistance(null)
    const editor = await barEditor
    if (!editor?.dirty) return
    // closed without saving: back to the saved bars, and a fresh editor next time
    editor.discard()
    barEditor = null
    panels.get('bars').querySelector('.panel-body').replaceChildren()
    bars.rebuild(config.layout, engine.location)
})

function showTapZone(fraction) {
    tapGuide.hidden = fraction === null
    if (fraction !== null) tapGuide.style.setProperty('--zone', String(fraction))
}

// The tap pattern preview: the grid of a pattern drawn over the page, with the Preview button in
// the settings and for a moment when page mode is switched on.
const tapPreview = document.getElementById('tap-preview')
let tapFlash = null
function showTapPattern(id, forMs = 0) {
    clearTimeout(tapFlash)
    if (id === null) { tapPreview.hidden = true; return }
    const map = new TapMap(findPattern(config, id)?.rows)
    drawPreview(tapPreview, map)
    tapPreview.hidden = false
    if (forMs) tapFlash = setTimeout(() => { tapPreview.hidden = true }, forMs)
}

/** The settings' Preview button: the settings step aside and the areas stay until a click. */
function holdTapPattern(id) {
    showTapPattern(id)
    document.body.classList.add('tap-peek')
    tapPreview.classList.add('is-held')
}
function endTapPreview() {
    showTapPattern(null)
    document.body.classList.remove('tap-peek')
    tapPreview.classList.remove('is-held')
}
tapPreview.addEventListener('click', endTapPreview)

async function openBarEditor(panel) {
    const { mountLayoutEditor } = await import('./layout-editor.js')
    return mountLayoutEditor(panel.querySelector('.panel-body'), {
        elementsUrl: boot.layoutUrl, saveUrl: boot.layoutSaveUrl, icon,
        toolbar: panel.querySelector('.panel-head'),
        onChange: layout => bars.rebuild(layout, engine.location),
        onTapZone: showTapZone,
        onScrollDistance: px => chapterFlow?.demoDistance(px),
        onSaved: layout => {
            config.layout = layout
            bars.rebuild(layout, engine.location)
            chapterFlow?.setOptions(layout.chapterFlow)
            keepOffline()
        },
    })
}
panels.addEventListener('close', () => { bars.show(); endTapPreview() })

chapterFlow = new ChapterFlow(engine, {
    enabled: prefs.get('autoAdvance', true),
    options: config.layout.chapterFlow,
})

engine.addEventListener('relocate', ({ detail }) => {
    bars.update(detail)
    toc.highlight(detail.tocItem)
    position.update(detail)
    status.hidden = true
})

// ---------- input inside the book ----------

function onBookClick(e, frame) {
    if (e.defaultPrevented || e.button !== 0) return
    if (e.target.closest?.('a[href], button, input, select, textarea, audio, video')) return
    const selection = e.view?.getSelection?.()
    if (selection && !selection.isCollapsed) return
    const rect = frame?.getBoundingClientRect() ?? { left: 0, top: 0 }
    bars.tap(rect.left + e.clientX, rect.top + e.clientY)
}

function onKey(e) {
    if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey) return
    if (e.target.closest?.('input, select, textarea, [contenteditable]')) return
    const scrolled = engine.scrolled
    switch (e.key) {
        case 'Escape':
            if (panels.open) panels.close()
            else bars.toggle()
            break
        case 'ArrowLeft':
            engine.view.goLeft()
            break
        case 'ArrowRight':
            engine.view.goRight()
            break
        case 'ArrowDown':
            if (scrolled) engine.next(80)
            else engine.next()
            break
        case 'ArrowUp':
            if (scrolled) engine.prev(80)
            else engine.prev()
            break
        case 'PageDown':
        case ' ':
            if (e.shiftKey) engine.prev()
            else engine.next()
            break
        case 'PageUp':
            engine.prev()
            break
        default:
            return
    }
    e.preventDefault()
}

engine.addEventListener('load', ({ detail: { doc } }) => {
    applyLayout() // of the new chapter's writing mode
    const frame = doc.defaultView?.frameElement ?? null
    doc.addEventListener('click', e => onBookClick(e, frame))
    doc.addEventListener('keydown', onKey)
    // a swipe is reading on: the bars go (a tap may wobble a little)
    let start = null
    doc.addEventListener('touchstart', e => { start = e.touches[0] }, { passive: true })
    doc.addEventListener('touchmove', e => {
        const { screenX, screenY } = e.touches[0]
        if (start && bars.visible && Math.hypot(screenX - start.screenX, screenY - start.screenY) > 16)
            bars.hide()
    }, { passive: true })
})
document.getElementById('reader').addEventListener('click', e => {
    if (e.target.closest('foliate-view') || e.target === e.currentTarget) onBookClick(e, null)
})
document.addEventListener('keydown', onKey)

// ---------- keep the screen on ----------

// The browser drops the lock whenever the page is hidden, so it is requested again on return.
// Queued, so switching quickly can't leave a lock behind that nothing releases.
let wakeLock = null
let wakeQueue = Promise.resolve()
function updateWakeLock() {
    wakeQueue = wakeQueue.then(async () => {
        if (!prefs.get('keepAwake')) {
            await wakeLock?.release()
            wakeLock = null
        } else if (document.visibilityState === 'visible' && (!wakeLock || wakeLock.released)) {
            wakeLock = await navigator.wakeLock?.request('screen')
        }
    }).catch(error => console.warn('[reader] could not keep the screen on', error))
}
updateWakeLock()
document.addEventListener('visibilitychange', updateWakeLock)

// ---------- start reading ----------

const sync = new Sync({
    engine, position, prefs, dialog: document.getElementById('sync-dialog'),
})
let started = false
addEventListener('pagehide', flush)
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flush()
    else if (started) {
        position.resume()
        sync.check() // another device may have read on meanwhile
    }
})

// "Resume" on a reading session of the book page opens there (?at=…&fraction=…). Drop the
// parameters so a reload continues from the saved position instead.
if (boot.resume) history.replaceState(history.state, '', location.pathname)
const { target, fallback, push } = boot.resume ? sync.resume(boot.resume) : await sync.initial()
const attempts = [target]
if (fallback) attempts.push({ fraction: fallback.percentage ?? 0 })
attempts.push(null)
for (const attempt of attempts) {
    try {
        await engine.start(attempt)
        break
    } catch (error) {
        // A position that does not fit this book (e.g. edited elsewhere): try the next one.
        console.warn('[reader] could not restore the reading position', attempt, error)
    }
}
started = true
if (answer) sync.late(answer) // before `begin`, so the place where it opened isn't sent yet
position.begin()
status.hidden = true
keepOffline(book.id)
prefs.addEventListener('saved', () => keepOffline()) // the saved reader page includes them
if (push && engine.location) {
    position.update(engine.location)
    position.flush()
}
