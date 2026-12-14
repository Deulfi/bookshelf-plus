// Top and bottom bars built from config.layout, with auto-hide and tap zones, and the two
// status lines (layout.statusTop / statusBottom): thin, always-on text strips between the bars
// and the book, for a clock or page numbers while the bars are hidden. The book is inset by
// their height; when the bars show, the lines move along with them, so they stay in sight.
import { layoutItems, warn } from './config.js'
import { create, isRepeatable } from './elements/index.js'
import { TapMap, findPattern } from './tap-pattern.js'

// What a letter in a tap pattern does in page mode. New letters (a settings corner, jumping a
// chapter) are added here; the pattern files and the preview need no change.
const ACTIONS = {
    L: (bars, ctx) => ctx.engine.prev(),
    R: (bars, ctx) => ctx.engine.next(),
    T: bars => bars.toggle(),
    ' ': bars => bars.toggle(), // empty space: the way to the bars in page mode
}

// Immersive full screen (the Fullscreen API) only makes sense on a touch device that still has
// browser chrome to hide: a plain mobile browser tab. The reader never scrolls the page, so the
// browser never slides its address and tab bars away; full screen is what removes them. It starts
// with the first tap that leaves the bars hidden. The installed PWA is already chromeless
// through the manifest (display: fullscreen), so requesting it there is redundant and would bring
// back the browser's "exit full screen" toast — we skip it when already in fullscreen display
// mode. On a desktop with a mouse it would flip on every click, so (pointer: coarse) keeps it off
// there too (the Full screen bar button still works everywhere).
const inFullScreen = () =>
    Boolean(document.fullscreenElement) || matchMedia('(display-mode: fullscreen)').matches

const immersiveContext = () =>
    document.fullscreenEnabled &&
    matchMedia('(pointer: coarse)').matches &&
    !matchMedia('(display-mode: fullscreen)').matches

export class Bars {
    #bars
    #lines
    #showLines = 'always' // or 'fullscreen': only while the browser chrome is gone
    #items = []
    #options
    #timer = null
    #ctx
    #immersive = false
    #immersiveDone = false // full screen asked for or entered once this session; don't ask again

    constructor(ctx, layout) {
        this.#ctx = ctx
        ctx.bars = this // elements (e.g. the progress popover) reach the bars through ctx
        this.#options = { enabled: true, delayMs: 3500, tapZone: 0.18, ...layout.autohide }
        this.#immersive = this.#options.immersive !== false && immersiveContext()
        this.#bars = {
            top: document.getElementById('reader-top'),
            bottom: document.getElementById('reader-bottom'),
        }
        this.#lines = {
            statusTop: document.getElementById('reader-status-top'),
            statusBottom: document.getElementById('reader-status-bottom'),
        }
        // The lines sit just inside the bars while those are shown: follow the bars' height
        // (it depends on the safe area and on what is in them). Measured on every show as well,
        // since a resize observer only reports once the page is drawn.
        const heights = new ResizeObserver(() => this.#measure())
        for (const bar of Object.values(this.#bars)) heights.observe(bar)
        for (const line of Object.values(this.#lines)) {
            // a tap on a status line works like one at the screen edge: the bars come and go
            line?.addEventListener('click', e => {
                if (!e.target.closest('a[href], button, input, select')) this.toggle()
            })
        }
        // Once we have actually entered full screen, never auto-request again: the browser shows
        // its "exit full screen" toast on each successful entry, so one per reading session is the
        // most we allow. If the reader leaves full screen (the button, Esc, a swipe), it stays out.
        document.addEventListener('fullscreenchange', () => {
            if (document.fullscreenElement) this.#immersiveDone = true
            this.#applyLines()
        })
        matchMedia('(display-mode: fullscreen)').addEventListener?.('change', () => this.#applyLines())
        this.#build(layout)
        for (const bar of Object.values(this.#bars)) {
            // keep the bars up while the pointer or keyboard focus is on them
            bar.addEventListener('pointerenter', () => this.show(false))
            bar.addEventListener('pointerleave', () => this.#scheduleHide())
            bar.addEventListener('focusin', () => this.show(false))
            bar.addEventListener('focusout', () => this.#scheduleHide())
        }
        this.show()
    }

    #build(layout) {
        this.#showLines = layout.status?.show === 'fullscreen' ? 'fullscreen' : 'always'
        // The bars first: a single-use element that a bar already shows is left out of the
        // status lines (default lines merged with an older custom bar layout could repeat it).
        const placed = new Set()
        for (const [name, bar] of Object.entries({ ...this.#bars, ...this.#lines })) {
            if (!bar) continue
            const line = name in this.#lines
            const entries = layoutItems(layout[name])
                .filter(({ id }) => !(line && placed.has(id) && !isRepeatable(id)))
            for (const { id, ...options } of entries) {
                placed.add(id)
                const item = create(id, this.#ctx, options)
                if (item === undefined) warn(`unknown bar element “${id}”`)
                if (!item) continue
                item.el.dataset.element = id
                bar.append(item.el)
                this.#items.push(item)
            }
            bar.hidden = entries.length === 0
        }
        this.#applyLines()
    }

    /** Show the status lines that have elements (in full screen only, if so chosen) and inset
     *  the book by their height (body classes, see reader.css). */
    #applyLines() {
        const allowed = this.#showLines === 'always' || inFullScreen()
        for (const [name, line] of Object.entries(this.#lines)) {
            if (!line) continue
            const shown = allowed && line.childElementCount > 0
            line.hidden = !shown
            document.body.classList.toggle(name === 'statusTop' ? 'has-status-top' : 'has-status-bottom', shown)
        }
    }

    /** Replace both bars with a new layout (saved in the bar editor), keeping the position. */
    rebuild(layout, location) {
        for (const item of this.#items) item.destroy?.()
        this.#items = []
        for (const bar of [...Object.values(this.#bars), ...Object.values(this.#lines)]) bar?.replaceChildren()
        this.#options = { enabled: true, delayMs: 3500, tapZone: 0.18, ...layout.autohide }
        this.#immersive = this.#options.immersive !== false && immersiveContext()
        this.#build(layout)
        if (location) this.update(location)
        this.show(false)
    }

    /** Go immersive once: enter full screen on the first tap that leaves the bars hidden (turning a
     *  page, or hiding the bars), then stay there — the bars just overlay the reader when shown, so
     *  there is no exit/re-enter churn and the browser's full-screen toast appears at most once.
     *  Entering needs a recent gesture (a tap gives it; the load-time auto-hide does not, which is
     *  harmless — a failed request shows no toast, and the next tap tries again). Touch only, and
     *  not in the installed PWA (immersiveContext). */
    #goImmersive() {
        if (!this.#immersive || this.#immersiveDone || document.fullscreenElement) return
        this.#immersiveDone = true // set now: a tap that also hides the bars asks only once
        document.documentElement.requestFullscreen?.().catch(() => { this.#immersiveDone = false })
    }

    get visible() {
        return document.body.classList.contains('bars-visible')
    }

    update(location) {
        for (const item of this.#items) item.update?.(location)
    }

    #measure() {
        for (const [name, bar] of Object.entries(this.#bars))
            document.body.style.setProperty(`--rb-${name}-h`, `${bar.hidden ? 0 : bar.offsetHeight}px`)
    }

    show(autoHide = true) {
        this.#measure()
        document.body.classList.add('bars-visible')
        // The bars overlay the reader; we stay in full screen (no exit) to avoid repeat toasts.
        clearTimeout(this.#timer)
        if (autoHide) this.#scheduleHide()
    }

    hide() {
        clearTimeout(this.#timer)
        if (this.#ctx.panels.open && !this.#ctx.panels.docked) return
        if (Object.values(this.#bars).some(bar => bar.contains(document.activeElement))) return
        document.body.classList.remove('bars-visible')
        this.#goImmersive() // back to reading: enter full screen once
    }

    toggle() {
        if (this.visible) this.hide()
        else this.show()
    }

    #scheduleHide() {
        clearTimeout(this.#timer)
        if (!this.#options.enabled) return
        this.#timer = setTimeout(() => this.hide(), this.#options.delayMs)
    }

    /** The tap grid of the chosen pattern (a missing or broken choice uses the default). */
    tapMap() {
        const { config, prefs } = this.#ctx
        return new TapMap(findPattern(config, prefs.get('tapPattern'))?.rows)
    }

    /**
     * A tap at viewport position (x, y). Top/bottom zones toggle the bars; in page mode the
     * left/right thirds turn pages; anything else hides the bars again. A tap that leaves the bars
     * hidden enters full screen in a mobile browser tab (#goImmersive).
     */
    tap(x, y) {
        const zone = Number(this.#options.tapZone) || 0.18
        const height = innerHeight
        if (!this.#ctx.engine.scrolled) {
            const action = this.tapMap().actionAt(x / innerWidth, y / height)
            // letters not listed here are reserved for future actions and do nothing
            ACTIONS[action]?.(this, this.#ctx)
        } else if (y < height * zone || y > height * (1 - zone)) {
            this.toggle()
        } else if (this.visible) {
            this.hide()
        }
        if (!this.visible) this.#goImmersive()
    }
}
