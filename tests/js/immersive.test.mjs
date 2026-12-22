// "Full screen while reading" after the browser ends full screen (bookshelf/static/js/reader/bars.js).
import assert from 'node:assert/strict'
import { test } from 'node:test'

const makeElement = () => Object.assign(new EventTarget(), {
    childElementCount: 0, offsetHeight: 0, append() {}, contains: () => false,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false }, style: { setProperty() {} },
})
const page = globalThis.document = Object.assign(new EventTarget(), {
    hidden: false, fullscreenEnabled: true, fullscreenElement: null, activeElement: null,
    body: makeElement(), getElementById: makeElement,
})
page.documentElement = {
    async requestFullscreen() { page.fullscreenElement = {}; page.dispatchEvent(new Event('fullscreenchange')) },
}
const media = query => Object.assign(new EventTarget(), { matches: query === '(pointer: coarse)' })
globalThis.matchMedia = media
globalThis.ResizeObserver = class { observe() {} }
let now = 0
performance.now = () => now

const { Bars } = await import('../../bookshelf/static/js/reader/bars.js')

function reader() {
    page.fullscreenElement = null
    const prefs = Object.assign(new EventTarget(), { get: () => true })
    const layout = { top: [], bottom: [], statusTop: [], statusBottom: [], status: { show: 'always' }, autohide: { enabled: false } }
    const bars = new Bars({ prefs, panels: { open: false } }, layout)
    bars.hide()
    assert.ok(page.fullscreenElement) // the first tap enters it
    now += 60_000
    return bars
}
const leave = () => { page.fullscreenElement = null; page.dispatchEvent(new Event('fullscreenchange')) }
const setHidden = hidden => { page.hidden = hidden; page.dispatchEvent(new Event('visibilitychange')) }

test('a reader who leaves full screen stays out', () => {
    const bars = reader()
    leave()
    now += 60_000
    bars.hide()
    assert.equal(page.fullscreenElement, null)
})

const switches = {
    before: () => { leave(); setHidden(true); now += 60_000; setHidden(false) },
    during: () => { setHidden(true); leave(); now += 60_000; setHidden(false) },
    after: () => { setHidden(true); now += 60_000; setHidden(false); leave() },
}
for (const [when, switchApps] of Object.entries(switches)) {
    test(`full screen that ends ${when} an app switch comes back with the next tap`, () => {
        const bars = reader()
        switchApps()
        now += 5000
        bars.hide()
        assert.ok(page.fullscreenElement)
    })
}
