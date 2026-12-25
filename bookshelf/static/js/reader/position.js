// Reading position. The server copy is the KOReader sync record that KOReader and Readest use
// too, so EPUB positions are sent as KOReader XPointers. This browser additionally keeps its
// exact foliate CFI in localStorage, used when the server still holds what this browser sent.
//
// It also counts reading time for the statistics page: the time between two page moves, at
// most MAX_PAGE_TIME each (like KOReader's default), and nothing while the tab is hidden.
import { deviceName } from './device.js'
import { forgetPosition, keepPosition, localPosition, report } from './unsynced.js'

const REMOTE_DELAY = 5000
const MAX_PAGE_TIME = 120_000
// Away from home the server often doesn't refuse a request, it just never answers. Nothing
// waits for this: the book is open by then.
const READ_TIMEOUT = 10_000
const DEVICE_KEY = 'bookshelf-reader-device'

/** A stable id for this browser, so other devices' updates can be told from our own. */
function deviceId() {
    try {
        let id = localStorage.getItem(DEVICE_KEY)
        if (!id) {
            id = crypto.randomUUID?.() ?? `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}`
            localStorage.setItem(DEVICE_KEY, id)
        }
        return id
    } catch {
        return ''
    }
}

/**
 * Where the reader is in this book, and how long it has been reading. Nothing counts until
 * `begin`: while a book opens, foliate also reports places on the way (the chapter's top).
 *
 * Local record: see `localPosition` in unsynced.js.
 * Remote record: { progress, percentage, device, device_id, timestamp (s) }, null if the server
 * has none, undefined if that isn't known.
 */
export class Position {
    #book
    #userId
    #offline
    #opening = true
    #opened = null // where the book opened
    #held = false // see `hold`
    #reported = null // the last record sent: where the next stretch of reading starts
    #device
    #timer = null
    #pending = null
    #last = null // the latest record, sent as `time_only` when just reading time is left
    #seconds = 0 // reading time not yet sent
    #activeSince = null // ms; null while paused

    constructor({ book, userId, offline }) {
        this.#book = book
        this.#userId = userId
        this.#offline = offline
        this.#device = deviceId()
        const { position } = book
        /** The remote record that came with the page, or with the saved book if `offline`. */
        this.known = position?.progress ? position : offline ? undefined : null
        this.before = null // this browser's record when `hold` was called
    }

    get device() {
        return this.#device
    }

    local() {
        return localPosition(this.#userId, this.#book.document)
    }

    /** Ask the server for its record. */
    async remote() {
        try {
            const res = await fetch(this.#book.positionUrl, {
                cache: 'no-store', signal: AbortSignal.timeout(READ_TIMEOUT),
            })
            if (!res.ok) throw new Error(res.statusText)
            const data = await res.json()
            // Percentages in another version of the file are different. Only reports from the
            // outbox say which file was read, so they are used as long as the server has another.
            this.#offline = data.document !== this.#book.document
            return data.progress ? data : null
        } catch {
            return undefined
        }
    }

    /** Remember a location; sent to the server after a pause in reading. */
    update(location) {
        if (!location?.cfi) return
        if (this.#opening) {
            this.#opened = location
            return
        }
        this.#tick()
        this.#keep({
            progress: location.xpointer || location.cfi,
            cfi: location.cfi,
            fraction: location.fraction ?? 0,
            time: Date.now(),
        })
    }

    #keep(record) {
        const { time = 0, synced } = this.#held ? this.before ?? {} : record
        // the server copy is the main one
        keepPosition(this.#userId, this.#book.document, { ...record, time, synced })
        this.#pending = record
        this.#last = record
        this.#reported ??= record
        clearTimeout(this.#timer)
        this.#timer = setTimeout(() => this.flush(), REMOTE_DELAY)
    }

    /** The book is open at its place: reading starts here. */
    begin() {
        this.#opening = false
        this.update(this.#opened)
    }

    /** The server hasn't said yet whether another device read on. Until `release`, nothing is
     *  sent (it would replace that device's place), and this browser's record keeps its old time:
     *  if the book is closed before, the next time it opens can still tell which is newer. */
    hold() {
        this.before = this.local()
        this.#held = true
    }

    /** What was read since `hold` counts. */
    release() {
        this.#held = false
        if (this.#pending) this.#keep(this.#pending)
    }

    /** The tab is hidden or closed: stop counting reading time and send what there is. */
    leave() {
        this.#tick()
        this.#activeSince = null
        return this.flush()
    }

    /** Count reading time again (the tab is shown again). */
    resume() {
        if (!this.#opening) this.#activeSince ??= Date.now()
    }

    #tick() {
        const now = Date.now()
        if (this.#activeSince !== null)
            this.#seconds += Math.min(Math.max(now - this.#activeSince, 0), MAX_PAGE_TIME) / 1000
        // The browser also lays out the book in a tab that is in the background.
        this.#activeSince = globalThis.document?.hidden ? null : now
    }

    /** Forget this browser's copy (the progress was reset on the server). */
    clear() {
        this.#pending = null
        this.#last = null
        this.#reported = null
        this.#seconds = 0
        clearTimeout(this.#timer)
        forgetPosition(this.#userId, this.#book.document)
    }

    async flush() {
        if (this.#held) return
        clearTimeout(this.#timer)
        this.#timer = null
        const seconds = Math.round(this.#seconds)
        const time_only = !this.#pending
        const record = this.#pending ?? (seconds > 0 ? this.#last : null)
        if (!record) return
        this.#pending = null
        this.#seconds -= seconds // taken now, so overlapping flushes don't send it twice
        const start = this.#reported ?? record
        this.#reported = record
        const ended = Math.floor(Date.now() / 1000)
        const done = await report({
            user: this.#userId,
            url: this.#book.positionUrl,
            offline: this.#offline,
            time: record.time,
            item: {
                book_id: this.#book.id,
                document: this.#book.document,
                title: this.#book.title,
                progress: record.progress,
                fraction: record.fraction,
                start_progress: start.progress,
                start_fraction: start.fraction,
                seconds,
                ended,
                device: deviceName(),
                device_id: this.#device,
                time_only,
            },
        })
        if (done) return
        this.#pending ??= record // no storage: retry with the next update
        this.#seconds += seconds
    }
}

/**
 * Which position to open: 'local', 'remote', 'conflict' (another device moved on since this
 * browser was last here, to a different place) or 'reset' (the server had this browser's
 * position and no longer has it: the progress was reset). `seen` is the newest remote
 * timestamp (s) this page already dealt with.
 */
export function compare(local, remote, device, seen = 0) {
    if (remote === undefined) return 'local' // offline: nothing to compare with
    if (!remote) return local?.synced ? 'reset' : 'local'
    if (seen && remote.timestamp <= seen) return 'local'
    if (!local) return 'remote'
    if (remote.progress === local.progress || remote.progress === local.cfi) return 'local'
    if (remote.device_id && remote.device_id === device) return 'local'
    if ((remote.timestamp ?? 0) * 1000 <= (local.time ?? 0)) return 'local'
    if (Math.abs((remote.percentage ?? 0) - (local.fraction ?? 0)) < 0.00005) return 'local'
    return 'conflict'
}
