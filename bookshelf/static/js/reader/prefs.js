// The values chosen in the settings panel. Source order: control defaults, then the user's
// server-side preferences, then local edits that have not reached the server yet.
import { allControls, controlDefaults, normalizeValue, warn } from './config.js'
import { forgetUnsavedPrefs, keepUnsavedPrefs, unsavedPrefs } from './unsynced.js'

const SAVE_DELAY = 800

export class Prefs extends EventTarget {
    #config
    #url
    #controls
    #userId
    #unsaved // what was changed here and not saved yet: { key: value }, or null
    #timer = null
    values

    constructor({ config, userId, serverPrefs, url }) {
        super()
        this.#userId = userId
        this.#config = config
        this.#url = url
        this.#controls = new Map(allControls(config).map(c => [c.key, c]))
        this.#unsaved = unsavedPrefs(userId)
        this.values = this.#normalize({ ...controlDefaults(config), ...serverPrefs, ...this.#unsaved })
        if (this.#unsaved) this.#scheduleSave()
    }

    #normalize(values) {
        const result = { ...values }
        for (const [key, control] of this.#controls)
            result[key] = normalizeValue(control, values[key], this.#config)
        return result
    }

    get(key, fallback) {
        return this.values[key] ?? fallback
    }

    control(key) {
        return this.#controls.get(key)
    }

    set(key, value) {
        const control = this.#controls.get(key)
        const next = control ? normalizeValue(control, value, this.#config) : value
        if (this.values[key] === next) return
        this.values = { ...this.values, [key]: next }
        this.#changed({ [key]: next })
    }

    /** Back to the defaults. null makes the server forget a value, also that of a setting which is
     *  hidden by now, so a default that is changed later counts too. */
    reset() {
        const changes = Object.fromEntries(Object.keys(this.values).map(key => [key, null]))
        this.values = this.#normalize(controlDefaults(this.#config))
        this.#changed(changes)
    }

    #changed(changes) {
        this.#unsaved = { ...this.#unsaved, ...changes }
        keepUnsavedPrefs(this.#userId, this.#unsaved)
        this.#scheduleSave()
        this.dispatchEvent(new CustomEvent('change', { detail: { keys: Object.keys(changes) } }))
    }

    #scheduleSave() {
        clearTimeout(this.#timer)
        this.#timer = setTimeout(() => this.flush(), SAVE_DELAY)
    }

    /** Save what was changed here, and nothing else: this page's other values may be older than
     *  what another device saved since. */
    async flush() {
        clearTimeout(this.#timer)
        const changes = this.#unsaved
        if (!changes) return
        try {
            const res = await fetch(this.#url, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(changes),
                keepalive: true,
            })
            if (!res.ok) throw new Error(`HTTP ${res.status}`)
            if (changes !== this.#unsaved) return // changed again meanwhile
            this.#unsaved = null
            forgetUnsavedPrefs(this.#userId)
            this.dispatchEvent(new Event('saved'))
        } catch (error) {
            warn('could not save preferences, keeping them locally', error)
        }
    }
}
