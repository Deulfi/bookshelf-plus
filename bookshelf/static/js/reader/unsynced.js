// What this browser knows about a user's reading that the server may not: the exact place in each
// book, preferences not saved yet, and reading the server hasn't heard about (the outbox). All of
// it is in localStorage, belongs to one user and is only accessed through this module: people who
// share a browser must not get, or send, each other's.
//
// Loaded by every page, so the outbox goes out as soon as Bookshelf is opened with a connection
// again, whichever page that is.
const OUTBOX = 'bookshelf-reader-outbox' // every entry names its user
const RETRY_DELAY = 60_000
const TIMEOUT = 15_000
const SESSION_GAP = 600 // seconds, like reading_log.SESSION_GAP
const BATCH = 100
// Away from home the server often doesn't refuse a request, it just never answers.
const REPORT_TIMEOUT = 10_000

const positionKey = (user, document) => `bookshelf-reader-position-${user}-${document}`
const prefsKey = user => `bookshelf-reader-prefs-${user}`

function read(key) {
    try {
        return JSON.parse(localStorage.getItem(key))
    } catch {
        return null
    }
}

function write(key, value) {
    try {
        localStorage.setItem(key, JSON.stringify(value))
        return true
    } catch {
        return false // full or blocked
    }
}

function remove(key) {
    try {
        localStorage.removeItem(key)
        return true
    } catch {
        return false
    }
}

// ---------- places and preferences ----------

/** The user's place in a book (by content hash: ids are reused after a database reset), or null:
 *  { progress, cfi, fraction, time, synced }. `progress` is what was (or will be) sent to the
 *  server, `time` when this browser was there (ms), `synced` says the server received it. */
export function localPosition(user, document) {
    const record = read(positionKey(user, document))
    return record?.cfi || record?.progress ? record : null
}

export const keepPosition = (user, document, record) => write(positionKey(user, document), record)
export const forgetPosition = (user, document) => remove(positionKey(user, document))

function markSynced(user, document, time) {
    const record = localPosition(user, document)
    if (record?.time === time) keepPosition(user, document, { ...record, synced: true })
}

/** Preferences the server hasn't saved yet, or null. */
export const unsavedPrefs = user => read(prefsKey(user))
export const keepUnsavedPrefs = (user, values) => write(prefsKey(user), values)
export const forgetUnsavedPrefs = user => remove(prefsKey(user))

// ---------- reading ----------

let open = null // key of the entry that may still grow: written by this page, never sent
let sending = false
let failedAt = 0

function load() {
    const entries = read(OUTBOX)
    return Array.isArray(entries) ? entries : []
}

const store = entries => (entries.length ? write(OUTBOX, entries) : remove(OUTBOX))

const newKey = () => `${Date.now()}-${Math.random().toString(36).slice(2)}`

/** Tell the server about a stretch of reading: right away, or if that isn't possible, later with
 *  the time it happened. `item` is what /api/offline/reading takes, `time` the time of the local
 *  position it ended at. False if it could be neither sent nor kept. */
export async function report({ user, url, offline, item, time }) {
    // No connection (the app may be closed before a request fails), or earlier reading first.
    if (offline || load().some(entry => entry.user === user)) {
        const kept = add(user, item, time)
        await send()
        return kept
    }
    // A page that is being closed never sees the answer, and with a service worker the browser may
    // drop the request. So the report stays in the outbox until the server has answered. It may be
    // sent twice then: the server counts a key once.
    const key = newKey()
    const kept = store([...load(), { key, user, item, time, sent: true }])
    try {
        const { progress, fraction, seconds, device, device_id, time_only } = item
        const res = await fetch(url, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ progress, fraction, seconds, device, device_id, time_only, key }),
            keepalive: true,
            signal: AbortSignal.timeout(REPORT_TIMEOUT),
        })
        if (!res.ok) throw new Error(res.statusText)
        store(load().filter(entry => entry.key !== key))
        markSynced(user, item.document, time)
        return true
    } catch {
        return kept
    }
}

function add(user, item, time) {
    const entries = load()
    const last = entries.at(-1)
    const hour = seconds => Math.floor(seconds / 3600) // statistics are kept per hour
    if (last && last.key === open && !last.sent && last.user === user
        && last.item.document === item.document
        && item.ended - last.item.ended <= SESSION_GAP
        && hour(item.ended) === hour(last.item.ended)) {
        const { start_progress, start_fraction, seconds, time_only } = last.item
        last.item = {
            ...item,
            start_progress,
            start_fraction,
            seconds: seconds + item.seconds,
            time_only: time_only && item.time_only,
        }
        last.time = time
        return store(entries)
    }
    const key = newKey()
    if (!store([...entries, { key, user, item, time }])) return false
    open = key
    return true
}

/** Send what is waiting, oldest first. After a failure it pauses for a minute unless forced. */
export async function send({ force = false } = {}) {
    if (sending || (!force && Date.now() - failedAt < RETRY_DELAY)) return
    sending = true
    try {
        for (const user of new Set(load().map(entry => entry.user))) {
            for (;;) {
                const batch = load().filter(entry => entry.user === user).slice(0, BATCH)
                if (!batch.length) break
                // It may arrive even if no answer comes back, so it must not change any more, in
                // another tab either.
                const keys = new Set(batch.map(entry => entry.key))
                store(load().map(e => (keys.has(e.key) ? { ...e, sent: true } : e)))
                open = null
                const res = await fetch('/api/offline/reading', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        user_id: user,
                        now: Date.now() / 1000,
                        items: batch.map(({ item, key }) => ({ ...item, key })),
                    }),
                    signal: AbortSignal.timeout(TIMEOUT),
                })
                if (res.status === 409) break // someone else is signed in: keep it for its reader
                // A proxy's login page also answers 200, but not with our JSON.
                if (res.status !== 422 && !(res.ok && 'added' in await res.json()))
                    throw new Error(`HTTP ${res.status}`)
                if (!store(load().filter(entry => !keys.has(entry.key)))) return
                if (res.ok)
                    for (const { item, time } of batch) markSynced(user, item.document, time)
            }
        }
        failedAt = 0
    } catch {
        failedAt = Date.now()
    } finally {
        sending = false
    }
}

if (globalThis.document) { // not in the tests
    if (load().length) send()
    addEventListener('online', () => send({ force: true }))
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') send({ force: true })
    })
    setInterval(() => { if (load().length) send() }, RETRY_DELAY)
}
