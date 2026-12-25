// Turns the preferences and the active theme into CSS for the book and the reader chrome,
// and into the paginator's layout attributes.
import { allControls, controlCSS } from './config.js'

export const VERTICAL_MARGIN = 48 // px above and below the text
const MAX_HEIGHT = 1440 // px of text on a page, for windows that are very high
// of a picture on a page: its heading or caption has to fit too
export const PICTURE_HEIGHT =
    `calc(min(100vh, ${MAX_HEIGHT + 2 * VERTICAL_MARGIN}px) - ${4 * VERTICAL_MARGIN}px)`

const darkQuery = matchMedia('(prefers-color-scheme: dark)')

/** The theme object currently in effect ("auto" follows the system light/dark setting). */
export function activeTheme(config, prefs) {
    const themes = config.themes ?? []
    let id = prefs.get('theme', 'auto')
    if (id === 'auto') {
        const auto = prefs.control('theme')?.auto ?? {}
        id = darkQuery.matches ? auto.dark : auto.light
    }
    return themes.find(t => t.id === id)
        ?? themes.find(t => (t.scheme === 'dark') === darkQuery.matches)
        ?? themes[0]
        ?? { id: 'none', scheme: 'light', bg: '#ffffff', fg: '#000000' }
}

export const onSystemThemeChange = callback => darkQuery.addEventListener('change', callback)

const absolute = url => new URL(url, location.href).href
const quote = text => `"${String(text).replace(/["\\]/g, '\\$&')}"`

/** The font stack for the chosen font, plus any @font-face rule it needs. */
function fontCSS(config, prefs, fontsUrl) {
    const font = (config.settings?.fonts ?? []).find(f => f.id === prefs.get('fontFamily'))
    if (!font) return ''
    let face = ''
    let stack = font.stack ?? ''
    const src = font.file ? absolute(fontsUrl + encodeURIComponent(font.file))
        : font.url ? absolute(font.url) : null
    if (src) {
        const family = font.family ?? font.label ?? font.id
        face = `@font-face { font-family: ${quote(family)}; src: url(${quote(src)}); }\n`
        stack = `${quote(family)}${stack ? ', ' + stack : ''}`
    }
    if (!stack) return face
    return `${face}body, p, li, blockquote, dd, dt, td, th, h1, h2, h3, h4, h5, h6, div {
        font-family: ${stack} !important; }\n`
}

function themeCSS(theme) {
    const { bg, fg, link } = theme
    return `
    html { color-scheme: ${theme.scheme ?? 'light'}; --theme-bg-color: ${bg}; }
    html, body { background: ${bg} !important; color: ${fg} !important; }
    body :is(p, div, span, li, h1, h2, h3, h4, h5, h6, blockquote, dd, dt, td, th,
        em, i, strong, b, small, sup, sub, section, article, cite, q) { color: inherit !important; }
    ${link ? `a:any-link { color: ${link} !important; }` : ''}
    ${theme.css ?? ''}\n`
}

const isScrolled = prefs => prefs.get('flow', 'scrolled') !== 'paginated'

/** The full stylesheet injected into every section document. */
export function bookCSS(config, prefs, fontsUrl) {
    const parts = [themeCSS(activeTheme(config, prefs)), fontCSS(config, prefs, fontsUrl)]
    // foliate leaves no room above and below a chapter in scroll mode, and in page mode it moves
    // a chapter of one column to the middle of the page
    parts.push(isScrolled(prefs) ? `html { padding-block: ${VERTICAL_MARGIN}px !important; }`
        : 'html { transform: none !important; }')
    for (const control of allControls(config))
        parts.push(controlCSS(control, prefs.get(control.key), config))
    return parts.filter(Boolean).join('\n')
}

/** Paginator attributes derived from the layout preferences and the size of the book's area.
 *
 *  The side margin of the preferences is also the space between two columns. foliate adds its own
 *  margins up differently, so all it gets is the result: `gap` stays 0. The order matters: it
 *  closes the other chapters when `no-continuous-scroll` is set, but only in scroll mode.
 *
 *  `vertical`: the lines run down the page (Japanese), and the columns are rows. */
export function rendererAttributes(prefs, { width, height }, vertical) {
    const maxWidth = prefs.get('maxWidth', 720)
    const margin = prefs.get('margin', 6) / 100
    const px = value => `${Math.max(0, value)}px`
    const common = { gap: '0%', 'no-preload': '' } // one chapter at a time
    if (isScrolled(prefs)) {
        const side = px(2 * width * margin / (1 - margin)) // foliate halves it
        return {
            ...common,
            flow: 'scrolled',
            'max-inline-size': px(maxWidth),
            'max-column-count': '99', // the scroll bar belongs at the edge of the window
            'margin-left': side,
            'margin-right': side,
            // where a place it goes to ends up on screen, less the 3 px that foliate adds
            'margin-top': px(VERTICAL_MARGIN - 3),
            'margin-bottom': px(VERTICAL_MARGIN),
            'no-continuous-scroll': '',
            'no-swipe': '', // chapter-flow.js goes to the next chapter
        }
    }
    const most = (width > height) === vertical ? 1 : prefs.get('columns', 2)
    const length = vertical ? height - 2 * VERTICAL_MARGIN : width * (1 - margin)
    const size = Math.min(length, maxWidth * most) // columns with half a gap around
    const columns = Math.min(most, Math.ceil(size / maxWidth))
    const gap = size * margin / (1 - margin)
    const side = px(vertical ? width * margin / 2 + gap : gap)
    const above = px(vertical ? ((height - size) / columns + VERTICAL_MARGIN) / 3
        : Math.max(VERTICAL_MARGIN, (height - MAX_HEIGHT) / 2))
    return {
        ...common,
        flow: 'paginated',
        // foliate adds the margins to this, and half a gap between columns
        'max-inline-size': px(vertical ? maxWidth
            : (size - gap * (columns > 1 ? 2.5 : 2)) / columns),
        'max-column-count': String(vertical ? columns - 1 : columns), // foliate allows one more row
        'column-gap': px(gap),
        'margin-left': side,
        'margin-right': side,
        'margin-top': above,
        'margin-bottom': above,
        'no-continuous-scroll': null,
        'no-swipe': null,
    }
}

/** Theme the reader chrome (bars, panels) and the page around the book. */
export function applyChromeTheme(theme) {
    const root = document.documentElement
    const body = document.body // .reader-page declares the fallbacks, so override them there
    // Theme <html> as well, not just the body: in a standalone PWA the area behind the phone's
    // gesture bar / bottom safe-area shows the root background, which would otherwise be white.
    root.style.background = theme.bg
    body.style.setProperty('--reader-bg', theme.bg)
    body.style.setProperty('--reader-fg', theme.fg)
    body.style.setProperty('--reader-accent', theme.accent ?? theme.link ?? theme.fg)
    root.style.colorScheme = theme.scheme ?? 'light'
    root.dataset.scheme = theme.scheme ?? 'light'
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', theme.bg)
}
