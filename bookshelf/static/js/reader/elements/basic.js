// Simple bar elements: space, exit, titles and the buttons that open panels or switch modes.
import { canGoFullScreen } from '../config.js'

export const spacer = {
    id: 'spacer',
    label: 'Flexible space',
    description: 'Takes the free room no progress bar uses; several share it equally',
    repeatable: true,
    create() {
        const el = document.createElement('div')
        el.className = 'rb-spacer'
        return { el }
    },
}

export const space = {
    id: 'space',
    label: 'Fixed space',
    description: 'A gap of a set width between two elements',
    repeatable: true,
    options: [{ key: 'width', type: 'number', label: 'Width (pixels)', default: 16 }],
    create(ctx, o) {
        const el = document.createElement('div')
        el.className = 'rb-space'
        el.style.width = `${Math.max(0, Number(o.width) || 0)}px`
        return { el }
    },
}

/** Where "close reader" leads: the page the reader was opened from (library, book page,
 *  search results) when it is one of ours, otherwise the book's page. */
function exitTarget(fallback) {
    try {
        const from = new URL(document.referrer)
        if (from.origin === location.origin && !from.pathname.startsWith('/read/')
            && !from.pathname.startsWith('/login')) return from.href
    } catch {
        // no referrer
    }
    return fallback
}

export const exit = {
    id: 'exit',
    label: 'Close reader',
    description: 'Leaves the reader for the page it was opened from (the book page otherwise)',
    icon: 'arrow-left',
    create(ctx, o) {
        const el = document.createElement('a')
        el.className = 'rb-btn'
        el.href = o.href || exitTarget(ctx.book.exitUrl)
        el.title = o.label || 'Close reader'
        el.setAttribute('aria-label', el.title)
        el.append(ctx.icon(o.icon || 'arrow-left'))
        el.addEventListener('click', () => ctx.flush())
        return { el }
    },
}

export const title = {
    id: 'title',
    label: 'Book title',
    description: 'The title of the book, optionally with its author',
    options: [{ key: 'showAuthor', type: 'toggle', label: 'Show the author', default: false }],
    create(ctx, o) {
        const el = ctx.ui.text('rb-title')
        el.textContent = o.showAuthor && ctx.book.author
            ? `${ctx.book.title} · ${ctx.book.author}` : ctx.book.title
        el.title = el.textContent
        return { el }
    },
}

export const chapterTitle = {
    id: 'chapter-title',
    label: 'Chapter title',
    description: 'The title of the current chapter',
    create(ctx, o) {
        const el = ctx.ui.text('rb-title')
        return {
            el,
            update(location) {
                el.textContent = location.tocItem?.label?.trim() || o.fallback || ''
                el.title = el.textContent
            },
        }
    },
}

const showLabel = { key: 'showLabel', type: 'toggle', label: 'Show the label', default: false }

function panelButton(id, label, icon, panel, description) {
    return {
        id,
        label,
        description,
        icon,
        options: [showLabel],
        create: (ctx, o) => ({
            el: ctx.ui.button(ctx, {
                icon: o.icon || icon, label: o.label || label, showLabel: o.showLabel,
                onClick: () => ctx.panels.toggle(panel),
            }),
        }),
    }
}

export const toc = panelButton('toc', 'Contents', 'list', 'toc',
    'Opens the table of contents to jump to a chapter')
export const settings = panelButton('settings', 'Reader settings', 'settings', 'settings',
    'Opens the panel for font, layout, theme and sync settings')
export const barEditor = panelButton('bar-editor', 'Bar editor', 'layout', 'bars',
    'Opens a panel to arrange the top and bottom bars right in the reader')
export const search = panelButton('search', 'Search', 'search', 'search',
    'Opens a panel beside the text to search the book or the current chapter')

export const themeToggle = {
    id: 'theme-toggle',
    label: 'Light/dark switch',
    description: 'Switches between the light and the dark theme',
    icon: 'sun',
    options: [showLabel],
    create: (ctx, o) => ({
        el: ctx.ui.button(ctx, {
            icon: o.icon || 'sun', label: o.label || 'Light or dark theme', showLabel: o.showLabel,
            onClick: () => {
                const dark = ctx.theme().scheme === 'dark'
                const auto = ctx.prefs.control('theme')?.auto ?? {}
                const target = dark ? (o.light || auto.light) : (o.dark || auto.dark)
                if (target) ctx.prefs.set('theme', target)
            },
        }),
    }),
}

export const fullscreen = {
    id: 'fullscreen',
    label: 'Full screen',
    description: 'Shows the reader in full screen (left out where the browser has none)',
    icon: 'maximize',
    options: [showLabel],
    create(ctx, o) {
        if (!canGoFullScreen()) return null
        const label = o.label || 'Full screen'
        const el = ctx.ui.button(ctx, {
            icon: o.icon || 'maximize', label, showLabel: o.showLabel,
            onClick: () => document.fullscreenElement
                ? document.exitFullscreen()
                : document.documentElement.requestFullscreen().catch(() => {}),
        })
        const labelEl = el.querySelector('.rb-btn-label')
        let iconEl = el.querySelector('svg')
        // Reflect the state: the icon, label and aria-pressed follow full screen on and off,
        // however it was toggled (the button, a shortcut, or the browser leaving full screen).
        const sync = () => {
            const active = Boolean(document.fullscreenElement)
            const text = active ? 'Exit full screen' : label
            el.title = text
            el.setAttribute('aria-label', text)
            el.setAttribute('aria-pressed', String(active))
            if (labelEl) labelEl.textContent = text
            if (!o.icon) {
                const next = ctx.icon(active ? 'minimize' : 'maximize')
                iconEl.replaceWith(next)
                iconEl = next
            }
        }
        document.addEventListener('fullscreenchange', sync)
        sync()
        return { el, destroy: () => document.removeEventListener('fullscreenchange', sync) }
    },
}

// Pins the screen to the orientation it has now (per browser, kept for the next visit). Browsers
// only lock the orientation in full screen (or in the installed app), and they drop the lock when
// full screen ends or another app is opened, so the pin is applied again each time the reader enters
// full screen or comes back.
const ORIENTATION_KEY = 'bookshelf-reader-orientation'
const canLockOrientation = () =>
    typeof screen.orientation?.lock === 'function' && matchMedia('(pointer: coarse)').matches
const appFullScreen = () => ['fullscreen', 'standalone']
    .some(mode => matchMedia(`(display-mode: ${mode})`).matches)

function pinnedOrientation() {
    try {
        const value = localStorage.getItem(ORIENTATION_KEY)
        return value === 'portrait' || value === 'landscape' ? value : null
    } catch {
        return null
    }
}

function setPinnedOrientation(value) {
    try {
        if (value) localStorage.setItem(ORIENTATION_KEY, value)
        else localStorage.removeItem(ORIENTATION_KEY)
    } catch { /* private mode: the pin lasts until the page closes */ }
}

export const orientationLock = {
    id: 'orientation-lock',
    label: 'Rotation lock',
    description: 'Keeps the screen in portrait or landscape, as it is when tapped; tap again to '
        + 'let it turn (phones and tablets; needs full screen, which it turns on)',
    icon: 'rotate',
    options: [showLabel],
    create(ctx, o) {
        // iOS Safari and desktop browsers can't lock the orientation.
        if (!canLockOrientation()) return null
        let pinned = pinnedOrientation()
        const el = ctx.ui.button(ctx, {
            icon: 'rotate', label: 'Lock rotation', showLabel: o.showLabel, onClick: () => toggle(),
        })
        const labelEl = el.querySelector('.rb-btn-label')
        let iconEl = el.querySelector('svg')
        const sync = (failed = false) => {
            const text = failed ? 'Rotation can’t be locked here'
                : pinned ? `Rotation locked to ${pinned} (tap to unlock)` : 'Lock rotation'
            el.title = text
            el.setAttribute('aria-label', text)
            el.setAttribute('aria-pressed', String(Boolean(pinned)))
            if (labelEl) labelEl.textContent = pinned ? `Locked: ${pinned}` : 'Lock rotation'
            const next = ctx.icon(pinned ? 'lock' : 'rotate')
            iconEl.replaceWith(next)
            iconEl = next
        }
        const apply = () => pinned
            ? screen.orientation.lock(pinned).then(() => true, () => false)
            : Promise.resolve(true)
        async function toggle() {
            if (pinned) {
                pinned = null
                setPinnedOrientation(null)
                try { screen.orientation.unlock() } catch { /* not locked */ }
                sync()
                return
            }
            pinned = screen.orientation.type.startsWith('landscape') ? 'landscape' : 'portrait'
            // The tap is the user gesture that full screen needs.
            if (!document.fullscreenElement && !appFullScreen() && document.fullscreenEnabled)
                await document.documentElement.requestFullscreen().catch(() => {})
            if (await apply()) {
                setPinnedOrientation(pinned)
                sync()
            } else {
                pinned = null
                sync(true)
            }
        }
        // Full screen entered some other way (immersive reading, the Full screen button): pin again.
        const onFullscreen = () => { if (document.fullscreenElement) apply() }
        const onVisible = () => {
            if (pinned && !document.hidden && (document.fullscreenElement || appFullScreen())) apply()
        }
        document.addEventListener('fullscreenchange', onFullscreen)
        document.addEventListener('visibilitychange', onVisible)
        onVisible()
        sync()
        return {
            el,
            destroy() {
                document.removeEventListener('fullscreenchange', onFullscreen)
                document.removeEventListener('visibilitychange', onVisible)
            },
        }
    },
}
