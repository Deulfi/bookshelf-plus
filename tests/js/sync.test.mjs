// Where a book opens, and what happens when the server answers after that. Run with: node --test "tests/js/*.test.mjs"
import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'

const storage = new Map()
Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, String(value)),
    removeItem: key => storage.delete(key),
} })
globalThis.window = globalThis
const requests = []
globalThis.fetch = async (url, { method = 'GET', body } = {}) => {
    requests.push({ method, url, data: body && JSON.parse(body) })
    return Response.json({ added: 1 })
}

// Reports are sent 5 s after a page is turned: don't keep the tests running for that.
const { setTimeout: timeout } = globalThis
globalThis.setTimeout = (...args) => timeout(...args).unref()

const reader = '../../bookshelf/static/js/reader/'
const { Position } = await import(`${reader}position.js`)
const { Sync } = await import(`${reader}sync.js`)
const { localPosition } = await import(`${reader}unsynced.js`)

const NOW = Math.floor(Date.now() / 1000)
const book = { id: 1, document: 'd'.repeat(32), title: 'Emma', positionUrl: '/position' }
const place = n => ({ cfi: `epubcfi(/6/${n}!)`, xpointer: `/body/DocFragment[${n}]/body`, fraction: n / 100 })
const record = (n, timestamp, device = 'kobo') =>
    ({ progress: place(n).xpointer, percentage: n / 100, device, device_id: device, timestamp })
const stored = () => localPosition(1, book.document)

beforeEach(() => {
    storage.clear()
    requests.length = 0
})

/** A book opened from the copy on this device, as main.js does it, at `local` (a place and the time
 *  this browser was there). `answer` settles the server's late record, `turn` reads on. */
async function open({ local = null, known, choice = 'latest' } = {}) {
    if (local) storage.set(`bookshelf-reader-position-1-${book.document}`, JSON.stringify(
        { progress: place(local.at).xpointer, cfi: place(local.at).cfi, fraction: local.at / 100, time: local.time * 1000, synced: true }))
    const position = new Position({ book: { ...book, position: known }, userId: 1, offline: true })
    const engine = { location: null, moves: [] }
    const turn = n => { engine.location = place(n); position.update(engine.location) }
    const go = async target => {
        engine.moves.push(target)
        turn(Number(/\[(\d+)\]/.exec(target)?.[1] ?? 1))
    }
    Object.assign(engine, { goToPosition: go, start: go })
    const sync = new Sync({ engine, position, prefs: { get: () => choice } })
    const { target } = await sync.initial()
    turn(local?.at ?? 1)
    let answer
    const done = sync.late(new Promise(resolve => { answer = resolve }))
    position.begin()
    return { target, engine, position, sync, turn, answer: async value => { answer(value); await done } }
}

test('a saved book opens at once, where this browser or the saved record was', async () => {
    const here = { at: 10, time: NOW - 600 }
    assert.equal((await open({ local: here })).target, place(10).cfi)
    assert.equal((await open({ local: here, known: record(40, NOW - 60) })).target, place(40).xpointer)
    storage.clear()
    assert.equal((await open({ known: record(40, NOW - 60) })).target, place(40).xpointer)
    storage.clear()
    assert.equal((await open()).target, null)
    assert.deepEqual(requests, [])
})

test('nothing is sent before the server has answered', async () => {
    const reading = await open({ local: { at: 10, time: NOW - 600 } })
    reading.turn(11)
    await reading.position.leave()
    assert.deepEqual(requests, [])
    // Closed now, the book opens here next time, and a newer position elsewhere is still noticed.
    assert.equal(stored().progress, place(11).xpointer)
    assert.equal(stored().time, (NOW - 600) * 1000)

    await reading.answer(undefined) // no connection: what was read here counts
    await reading.position.leave()
    assert.deepEqual(requests.map(r => r.data.items[0].progress), [place(11).xpointer])
    assert.ok(stored().time > (NOW - 600) * 1000)
})

test('another device read on: its place wins over pages turned while waiting', async () => {
    const reading = await open({ local: { at: 10, time: NOW - 600 } })
    reading.turn(11)
    await reading.answer(record(40, NOW - 60))
    assert.deepEqual(reading.engine.moves, [place(40).xpointer])
    await reading.position.leave()
    const [{ data }] = requests
    assert.equal((data.items?.[0] ?? data).progress, place(40).xpointer)
})

test('this browser was here last: the book stays where it is', async () => {
    const reading = await open({ local: { at: 10, time: NOW - 60 } })
    await reading.answer(record(40, NOW - 600))
    assert.deepEqual(reading.engine.moves, [])
    assert.ok(stored().time >= NOW * 1000)
})

test('a record that was known when the book opened does not move it again', async () => {
    const reading = await open({ known: record(40, NOW - 60) })
    reading.turn(41)
    await reading.answer(record(40, NOW - 60))
    assert.deepEqual(reading.engine.moves, [])
})

test('a progress reset on the server starts the book again', async () => {
    const reading = await open({ local: { at: 10, time: NOW - 600 } })
    await reading.answer(null)
    assert.deepEqual(reading.engine.moves, [null])
    assert.equal(stored().progress, place(1).xpointer)
})

test('shown again while waiting: the server is asked again, the first answer is dropped', async () => {
    const reading = await open({ local: { at: 10, time: NOW - 600 } })
    let second
    reading.position.remote = () => new Promise(resolve => { second = resolve })
    const checked = reading.sync.check()
    await reading.answer(undefined)
    assert.equal(stored().time, (NOW - 600) * 1000) // still undecided
    second(record(40, NOW - 60))
    await checked
    assert.deepEqual(reading.engine.moves, [place(40).xpointer])
})

test('a page turned while the server is asked does not hide that another device read on', async t => {
    const reading = await open({ local: { at: 10, time: NOW - 600 } })
    await reading.answer(undefined)
    let answer
    reading.position.remote = () => new Promise(resolve => { answer = resolve })
    const checked = reading.sync.check() // the tab is shown again after ten minutes
    t.mock.method(Date, 'now', () => (NOW + 600) * 1000)
    reading.turn(12)
    answer(record(40, NOW + 300))
    await checked
    assert.deepEqual(reading.engine.moves, [place(40).xpointer])
})

test('a glance at an old page does not replace what was read elsewhere', async t => {
    const reading = await open({ local: { at: 10, time: NOW - 600 } })
    await reading.answer(undefined)
    await reading.position.leave() // the screen goes off, and the other device is used
    requests.length = 0
    let answer
    reading.position.remote = () => new Promise(resolve => { answer = resolve })
    const checked = reading.sync.check()
    reading.position.resume()
    const later = Date.now() + 3000 // enough to count as reading time
    t.mock.method(Date, 'now', () => later)
    await reading.position.leave()
    assert.deepEqual(requests, [])
    answer(null)
    await checked
})

test('shown again without news: nothing to send, the book stays', async () => {
    const reading = await open({ local: { at: 10, time: NOW - 600 } })
    await reading.answer(undefined)
    await reading.position.leave()
    requests.length = 0
    reading.position.remote = async () => record(10, NOW, reading.position.device)
    await reading.sync.check()
    await reading.position.flush()
    assert.deepEqual(reading.engine.moves, [])
    assert.deepEqual(requests, [])
})

test('an older copy of the file reports through the outbox, which knows the file', async () => {
    const position = document => {
        globalThis.fetch = async (url, { method = 'GET', body } = {}) => {
            requests.push({ method, url, data: body && JSON.parse(body) })
            return Response.json(method === 'GET' ? { progress: null, document } : { added: 1 })
        }
        return new Position({ book, userId: 1, offline: true })
    }
    for (const [document, method] of [[book.document, 'PUT'], ['e'.repeat(32), 'POST']]) {
        const reading = position(document)
        assert.equal(await reading.remote(), null)
        reading.update(place(5))
        reading.begin()
        requests.length = 0
        await reading.leave()
        assert.deepEqual(requests.map(r => r.method), [method])
    }
})
