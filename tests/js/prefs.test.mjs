// The reader's settings: what is sent to the server and kept in this browser. Run with: node --test "tests/js/*.test.mjs"
import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'

const storage = new Map()
Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, String(value)),
    removeItem: key => storage.delete(key),
} })
const requests = []
let onRequest = null
globalThis.fetch = async (url, { body }) => {
    requests.push(JSON.parse(body))
    await onRequest?.()
    return Response.json({})
}

// Changes are saved after 0.8 s: don't keep the tests running for that.
const { setTimeout: timeout } = globalThis
globalThis.setTimeout = (...args) => timeout(...args).unref()

const reader = '../../bookshelf/static/js/reader/'
const { Prefs } = await import(`${reader}prefs.js`)
const { keepUnsavedPrefs, unsavedPrefs } = await import(`${reader}unsynced.js`)

const controls = [
    { key: 'theme', type: 'select', options: ['auto', 'dark'], default: 'auto' },
    { key: 'fontSize', type: 'range', min: 12, max: 32, default: 18 },
]
const open = serverPrefs => new Prefs({
    config: { settings: { sections: [{ controls }] } }, userId: 1, serverPrefs, url: '/prefs',
})

beforeEach(() => {
    storage.clear()
    requests.length = 0
    onRequest = null
})

test('only the changed setting is sent, not the old values or defaults of this page', async () => {
    const page = open({ theme: 'dark' })
    page.set('fontSize', 26)
    assert.deepEqual(unsavedPrefs(1), { fontSize: 26 })
    await page.flush()
    assert.deepEqual(requests, [{ fontSize: 26 }])
})

test('a change made while a save is under way is still sent', async () => {
    const page = open({})
    onRequest = () => { onRequest = null; page.set('theme', 'dark') }
    page.set('fontSize', 26)
    await page.flush()
    assert.equal(unsavedPrefs(1).theme, 'dark')
    await page.flush()
    assert.equal(requests.length, 2)
    assert.equal(requests[1].theme, 'dark')
    assert.equal(unsavedPrefs(1), null)
})

test('a reset stores no defaults and forgets settings that are hidden by now', async () => {
    const stored = { theme: 'dark', hyphenate: false } // hyphenate is no control any more
    const page = open(stored)
    page.reset()
    assert.equal(page.get('theme'), 'auto')
    assert.equal(open(stored).get('hyphenate', true), true) // opened again before it was saved
    page.set('fontSize', 20)
    await page.flush()
    assert.deepEqual(requests, [{ theme: null, fontSize: 20, hyphenate: null }])
})

test('unsaved settings of an older version, which kept all values, are used and sent', async () => {
    keepUnsavedPrefs(1, { theme: 'dark', fontSize: 18 })
    const page = open({ theme: 'auto', fontSize: 20 })
    assert.deepEqual([page.get('theme'), page.get('fontSize')], ['dark', 18])
    await page.flush()
    assert.deepEqual(requests, [{ theme: 'dark', fontSize: 18 }])
    assert.equal(unsavedPrefs(1), null)
})
