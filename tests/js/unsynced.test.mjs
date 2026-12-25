// What the reader keeps in the browser and sends to the server. Run with: node --test "tests/js/*.test.mjs"
import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'

const reader = '../../bookshelf/static/js/reader/'
const storage = new Map()
Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, String(value)),
    removeItem: key => storage.delete(key),
} })
globalThis.window = globalThis
const requests = []
let online = true
let onRequest = null
globalThis.fetch = async (url, { method = 'GET', body } = {}) => {
    if (!online) throw new TypeError('offline')
    const data = body && JSON.parse(body)
    requests.push({ method, url, data })
    await onRequest?.()
    return Response.json(method === 'POST' ? { added: data.items.length } : {})
}

const load = () => Promise.all([
    import(`${reader}position.js`), import(`${reader}prefs.js`), import(`${reader}unsynced.js`),
])
const [{ Position, compare }, { Prefs }, unsynced] = await load()
// The same module as another tab has it: its own memory, the same localStorage.
const otherTab = await import(`${reader}unsynced.js?tab=2`)

const book = { id: 1, document: 'd'.repeat(32), title: 'Emma', positionUrl: '/position' }
const place = n => ({ cfi: `epubcfi(/6/${n}!)`, xpointer: `/body/DocFragment[${n}]/body`, fraction: n / 10 })
const item = (seconds, ended) => ({
    document: book.document, progress: 'p', fraction: 0.2, start_progress: 's', start_fraction: 0.1, seconds, ended,
})
const outbox = () => JSON.parse(storage.get('bookshelf-reader-outbox') ?? '[]')

beforeEach(async () => {
    storage.clear()
    online = true
    onRequest = null
    await unsynced.send({ force: true }) // ends the pause after a failure
    requests.length = 0
})

function open(userId, options = {}) {
    const position = new Position({ book, userId, offline: false, ...options })
    position.begin()
    return position
}

test('people who share a browser keep their own place', async () => {
    const ann = open(1)
    ann.update(place(4))
    await ann.leave()
    assert.equal(open(1).local().progress, place(4).xpointer)
    assert.equal(open(1).local().synced, true)
    assert.equal(open(2).local(), null)
})

test('places reported while the book opens do not count', async () => {
    const position = new Position({ book, userId: 1, offline: false })
    position.update(place(2)) // the chapter's top
    await position.leave()
    assert.equal(position.local(), null)
    assert.deepEqual(requests, [])
    position.update(place(3))
    position.begin()
    await position.leave()
    assert.deepEqual(requests.map(r => r.data.progress), [place(3).xpointer])
})

test('reading without a connection is sent later, for its own user only', async () => {
    online = false
    const position = open(1)
    position.update(place(4))
    await position.leave()
    assert.equal(position.local().synced, undefined)
    assert.deepEqual(outbox().map(e => [e.user, e.item.fraction]), [[1, 0.4]])
    online = true
    await unsynced.send({ force: true })
    assert.equal(requests[0].url, '/api/offline/reading')
    assert.equal(requests[0].data.user_id, 1)
    assert.deepEqual(outbox(), [])
    assert.equal(position.local().synced, true)
})

test('a place is reported once, after that only the time spent there', async t => {
    let now = Date.now()
    t.mock.method(Date, 'now', () => now)
    const position = open(1)
    position.update(place(4))
    await position.flush()
    now += 3000
    await position.leave()
    assert.deepEqual(requests.map(r => [r.data.seconds, r.data.time_only]), [[0, false], [3, true]])

    online = false
    position.update(place(5))
    await position.leave()
    position.resume()
    now += 3000
    await position.leave()
    // The first may have arrived all the same, so it stays as it was sent.
    assert.deepEqual(outbox().map(e => [e.item.seconds, e.item.time_only]), [[0, false], [3, true]])
})

test('a report nobody saw the answer to is sent again, with the same key', async t => {
    t.mock.method(Date, 'now', () => 1_800_000_000_000)
    onRequest = () => new Promise(() => {}) // the page is closed before the answer comes
    const position = open(1)
    position.update(place(4))
    position.leave()
    assert.deepEqual(outbox().map(e => e.item.progress), [place(4).xpointer])
    onRequest = null
    await otherTab.send({ force: true })
    const [direct, late] = requests
    assert.equal(direct.method, 'PUT')
    assert.ok(direct.data.key)
    assert.deepEqual(late.data.items.map(i => [i.key, i.progress]), [[direct.data.key, place(4).xpointer]])
    assert.equal(late.data.now, 1_800_000_000)
    assert.deepEqual(outbox(), [])
    assert.equal(position.local().synced, true)
})

test('what is read before the answer comes is sent in order', async () => {
    let answer
    onRequest = () => {
        onRequest = null
        return new Promise(resolve => { answer = resolve })
    }
    const position = open(1)
    position.update(place(4))
    const first = position.flush()
    position.update(place(5))
    await position.flush()
    assert.deepEqual(requests.map(r => r.method), ['PUT', 'POST'])
    assert.deepEqual(requests[1].data.items.map(i => i.progress), [place(4).xpointer, place(5).xpointer])
    assert.equal(requests[1].data.items[0].key, requests[0].data.key)
    answer()
    await first
    assert.deepEqual(outbox(), [])
})

test('a tab does not add to an entry that another tab is sending', async () => {
    online = false
    const report = entry => unsynced.report({ user: 1, url: '/position', offline: true, item: entry, time: 1 })
    await report(item(60, 7200)) // tried once, so it stays as it is
    await report(item(30, 7230))
    await report(item(30, 7260))
    assert.deepEqual(outbox().map(e => e.item.seconds), [60, 60]) // one sitting, one entry
    online = true
    onRequest = async () => {
        onRequest = null
        online = false
        await report(item(20, 7280)) // read on meanwhile
        online = true
    }
    await otherTab.send({ force: true })
    const sent = requests.flatMap(r => r.data.items).map(i => i.seconds)
    assert.deepEqual(sent, [60, 60, 20])
    assert.deepEqual(outbox(), [])
})

test('compare', () => {
    const local = { progress: 'a', cfi: 'c', fraction: 0.2, time: 10_000 }
    const remote = { progress: 'b', percentage: 0.5, device_id: 'kobo', timestamp: 20 }
    assert.equal(compare(local, undefined, 'me'), 'local')
    assert.equal(compare(local, null, 'me'), 'local')
    assert.equal(compare({ ...local, synced: true }, null, 'me'), 'reset')
    assert.equal(compare(null, remote, 'me'), 'remote')
    assert.equal(compare(local, remote, 'me'), 'conflict')
    assert.equal(compare(local, remote, 'kobo'), 'local')
    assert.equal(compare(local, { ...remote, timestamp: 5 }, 'me'), 'local')
})

const prefs = (userId, serverPrefs = {}) =>
    new Prefs({ config: { settings: {}, themes: {} }, userId, serverPrefs, url: '/prefs' })

test('preferences are only sent when they were changed here', async () => {
    const page = prefs(1, { fontSize: 100 })
    await page.flush()
    assert.deepEqual(requests, [])
    page.set('fontSize', 120)
    await page.flush()
    await page.flush()
    assert.deepEqual(requests.map(r => r.data), [{ fontSize: 120 }])
})

test('unsaved preferences stay with their user', async () => {
    online = false
    const page = prefs(1, { fontSize: 100 })
    page.set('fontSize', 120)
    await page.flush()
    assert.equal(prefs(2, { fontSize: 90 }).get('fontSize'), 90)
    online = true
    const again = prefs(1, { fontSize: 100 })
    assert.equal(again.get('fontSize'), 120)
    await again.flush()
    assert.deepEqual(requests.map(r => r.data), [{ fontSize: 120 }])
    assert.equal(unsynced.unsavedPrefs(1), null)
})

test('a book opened in a background tab counts no time before it is looked at', async t => {
    let now = Date.now()
    t.mock.method(Date, 'now', () => now)
    t.after(() => { delete globalThis.document })
    globalThis.document = { hidden: true }
    const position = open(1)
    position.update(place(4))
    now += 600_000
    document.hidden = false
    position.resume()
    now += 3000
    await position.leave()
    assert.deepEqual(requests.map(r => r.data.seconds), [3])
})
