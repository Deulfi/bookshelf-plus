// Top and bottom bars built from config.layout, with auto-hide and tap zones, and the two
// status lines (layout.statusTop / statusBottom): thin, always-on text strips between the bars
// and the book, for a clock or page numbers while the bars are hidden. They take no room from
// the book (see reader.css). When the bars show, the lines move along with them, so they stay in
// sight.
import { canGoFullScreen, layoutItems, warn } from './config.js'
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

// "Full screen while reading" (a reader setting, on by default) uses the Fullscreen API: the first
// tap that leaves the bars hidden enters it, and so does turning the setting on. Touch devices only:
// with a mouse it would start on an ordinary click (the Full screen bar button works there).
const inFullScreen = () =>
    Boolean(document.fullscreenElement) || matchMedia('(display-mode: fullscreen)').matches

const immersiveContext = () => canGoFullScreen() && matchMedia('(pointer: coarse)').matches

const SWITCH_MS = 1000 // full screen ending this close to an app switch was ended by it

export class Bars {
    #bars
    #lines
    #showLines // 'always' or 'fullscreen' (only while the browser chrome is gone)
    #items = []
    #options
    #timer = null
    #ctx
    #immersiveDone = false // full screen asked for or entered once this session; don't ask again
    #leftAt = -Infinity // when full screen last ended
    #backAt = -Infinity // when the reader was last switched back to

    constructor(ctx, layout) {
        this.#ctx = ctx
        ctx.bars = this // elements (e.g. the progress popover) reach the bars through ctx
        // the tap on the switch is the gesture that full screen needs
        ctx.prefs.addEventListener('change', ({ detail }) => {
            if (!detail.keys.includes('fullScreen')) return
            this.#immersiveDone = false
            if (ctx.prefs.get('fullScreen')) this.#goImmersive()
            else if (document.fullscreenElement) document.exitFullscreen().catch(() => {})
        })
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
            line.addEventListener('click', e => {
                if (!e.target.closest('a[href], button, input, select')) this.toggle()
            })
        }
        document.addEventListener('fullscreenchange', () => {
            if (document.fullscreenElement) this.#immersiveDone = true
            else {
                this.#leftAt = performance.now()
                if (document.hidden || this.#leftAt - this.#backAt < SWITCH_MS) this.#immersiveDone = false
            }
            this.#applyLines()
        })
        // Switching to another app ends full screen, just before, during or after the switch.
        // The reader didn't choose that, so the next tap enters it again.
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) this.#backAt = performance.now()
            else if (performance.now() - this.#leftAt < SWITCH_MS) this.#immersiveDone = false
        })
        matchMedia('(display-mode: fullscreen)').addEventListener('change', () => this.#applyLines())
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
        this.#options = layout.autohide
        this.#showLines = layout.status.show
        // The bars first: a single-use element that a bar already shows is left out of the
        // status lines (default lines merged with an older custom bar layout could repeat it).
        const placed = new Set()
        for (const [name, bar] of Object.entries({ ...this.#bars, ...this.#lines })) {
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

    /** Show the status lines that have elements (in full screen only, if so chosen). The body
     *  classes keep other overlays clear of them (see reader.css). */
    #applyLines() {
        const allowed = this.#showLines === 'always' || inFullScreen()
        for (const [name, line] of Object.entries(this.#lines)) {
            const shown = allowed && line.childElementCount > 0
            line.hidden = !shown
            document.body.classList.toggle(name === 'statusTop' ? 'has-status-top' : 'has-status-bottom', shown)
        }
    }

    /** Replace the bars and lines with a new layout from the bar editor, keeping the position. */
    rebuild(layout, location) {
        for (const item of this.#items) item.destroy?.()
        this.#items = []
        for (const bar of [...Object.values(this.#bars), ...Object.values(this.#lines)]) bar.replaceChildren()
        this.#build(layout)
        if (location) this.update(location)
        this.show(false)
    }

    /** Enter full screen on the first tap that leaves the bars hidden, at most once until
     *  another app ends it: the browser shows its "exit full screen" message on every entry, and a
     *  reader who left full screen wants to stay out. It needs a recent tap; without one (the first
     *  auto-hide) the request fails silently and the next tap tries again. */
    #goImmersive() {
        if (!this.#ctx.prefs.get('fullScreen') || !immersiveContext()) return
        if (this.#immersiveDone || document.fullscreenElement) return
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
        clearTimeout(this.#timer)
        if (autoHide) this.#scheduleHide()
    }

    hide() {
        clearTimeout(this.#timer)
        if (this.#ctx.panels.open && !this.#ctx.panels.docked) return
        if (Object.values(this.#bars).some(bar => bar.contains(document.activeElement))) return
        document.body.classList.remove('bars-visible')
        this.#goImmersive()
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

    /**
     * A tap at viewport position (x, y). In page mode the chosen tap pattern decides; in scroll
     * mode the top and bottom zones toggle the bars and anything else hides them.
     */
    tap(x, y) {
        const { config, engine, prefs } = this.#ctx
        const zone = this.#options.tapZone
        if (!engine.scrolled) {
            const pattern = new TapMap(findPattern(config, prefs.get('tapPattern'))?.rows)
            const action = pattern.actionAt(x / innerWidth, y / innerHeight)
            // letters not listed here are reserved for future actions and do nothing
            ACTIONS[action]?.(this, this.#ctx)
        } else if (y < innerHeight * zone || y > innerHeight * (1 - zone)) {
            this.toggle()
        } else if (this.visible) {
            this.hide()
        }
        if (!this.visible) this.#goImmersive()
    }
}
