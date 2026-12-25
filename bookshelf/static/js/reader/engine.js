// The only module that talks to foliate-js. Everything else uses this small interface, so a
// different renderer (e.g. a continuous multi-chapter scroller) can replace it later.
import { makeBook } from '../foliate/view.js'
import { PICTURE_HEIGHT, VERTICAL_MARGIN } from './style.js'
import { isXPointer, parseXPointer, resolveXPointer, toXPointer } from './xpointer.js'

const EDGE = 2 // px from a section edge that counts as "at the edge"
// a little longer than the paginator's scroll debounce (250 ms in paginator.js)
const SCROLL_DEBOUNCE = 320

// Book pages run in iframes that foliate sandboxes with `allow-same-origin allow-scripts`
// (WebKit needs the latter for events), and they load from blob: URLs of this origin. A script
// in a book would therefore act as the signed-in user. So no book page may run script: every
// HTML/XHTML page gets a Content-Security-Policy first thing in its head, and SVG pages (where
// a meta tag does nothing) lose their script elements and on* attributes. This is the second line
// of defence: it misses MOBI pages and odd EPUBs, which the reader page's own policy covers
// (_render_reader in routers/reader.py).
const BOOK_CSP = "script-src 'none'; object-src 'none'"
const CSP_META = `<meta http-equiv="Content-Security-Policy" content="${BOOK_CSP}"/>`

function blockScripts(data, type) {
    if (typeof data !== 'string') return data
    if (type === 'image/svg+xml') {
        const doc = new DOMParser().parseFromString(data, type)
        for (const el of doc.querySelectorAll('script')) el.remove()
        for (const el of doc.querySelectorAll('*'))
            for (const attr of [...el.attributes])
                if (/^on/i.test(attr.name)) el.removeAttribute(attr.name)
        return new XMLSerializer().serializeToString(doc)
    }
    // foliate serializes the page, so the root and its head are plain, well-formed tags
    const head = /<head(\s[^>]*)?>/i.exec(data)
    if (head) return data.slice(0, head.index + head[0].length) + CSP_META + data.slice(head.index + head[0].length)
    const root = /<html(\s[^>]*)?>/i.exec(data)
    if (root) return data.slice(0, root.index + root[0].length) + `<head>${CSP_META}</head>` + data.slice(root.index + root[0].length)
    return data
}

const PAGE_TYPES = ['application/xhtml+xml', 'text/html', 'image/svg+xml']

/** What a book calls 100vw is the window. Its frame is as wide as all pages of the chapter, and
 *  something that wide would make it grow further. */
const viewportToPx = css => css.replace(/(\d*\.?\d+)v([wh])/gi, (_, share, side) =>
    `${share / 100 * (/w/i.test(side) ? innerWidth : innerHeight)}px`)

const wait = ms => new Promise(resolve => setTimeout(resolve, ms))
const nextFrame = () => new Promise(resolve => requestAnimationFrame(resolve))

/** A collapsed range at the end of a block's text. XPointers name blocks, and at the start of one
 *  foliate counts a chapter anchor inside it (a heading's <span id>) as not reached yet. The end
 *  of the element itself can become its start in a CFI: ../foliate/VENDORED.md, "Known quirks". */
function blockEnd(doc, found) {
    if (found instanceof Range) return found
    const range = doc.createRange()
    const walker = doc.createTreeWalker(found, NodeFilter.SHOW_TEXT)
    let last = null
    while (walker.nextNode()) last = walker.currentNode
    if (last) range.setStart(last, last.length)
    else range.selectNodeContents(found)
    range.collapse(true)
    return range
}

/** The share of a document's text that lies before `found` (an element or a range). */
function textFraction(doc, found) {
    const range = doc.createRange()
    // a parsed document has no window, so no `instanceof Range`
    if (found.startContainer) range.setStart(found.startContainer, found.startOffset)
    else range.setStartBefore(found)
    const walker = doc.createTreeWalker(doc.documentElement, 4 /* NodeFilter.SHOW_TEXT */)
    let before = 0
    let total = 0
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        total += node.length
        if (range.comparePoint(node, 0) <= 0) before += node.length
    }
    return total > 0 ? before / total : 0
}

/** foliate makes pictures fit the page by a max-height in their own style, which no style sheet can
 *  change. In scroll mode a picture may be higher than the screen (a long strip, say). */
function limitPictures(doc, isScrolled) {
    const { prototype } = doc.defaultView.CSSStyleDeclaration // the frame's own
    const { setProperty } = prototype
    prototype.setProperty = function (name, value, priority) {
        if (name === 'max-height' && value.endsWith('px') && this !== doc.body.style) {
            if (isScrolled()) return
            value = `min(${value}, ${PICTURE_HEIGHT})`
        }
        setProperty.call(this, name, value, priority)
    }
}

export class Engine extends EventTarget {
    view
    location = null
    vertical = false // the writing mode of the newest chapter
    #xpointers
    #tocCache = null // see #tocSections
    #matchToken = 0 // the newest goToMatch; older ones stop adjusting
    #page = { page: 1, pages: 1 } // in page mode, see #count

    /** xpointers: also report positions as KOReader XPointers (EPUB only). */
    constructor(view, { xpointers = false } = {}) {
        super()
        this.view = view
        this.#xpointers = xpointers
    }

    get renderer() {
        return this.view.renderer
    }

    get book() {
        return this.view.book
    }

    get toc() {
        return this.view.book?.toc ?? []
    }

    get scrolled() {
        return Boolean(this.renderer?.scrolled)
    }

    /** Open a book (a File; its extension tells foliate the format). */
    async open(source) {
        const book = await makeBook(source)
        const isFixed = book.rendition?.layout === 'pre-paginated'
        // before any page is loaded (sections load on demand)
        book.transformTarget?.addEventListener('load', ({ detail }) => {
            if (detail.isScript) detail.allow = false
        })
        book.transformTarget?.addEventListener('data', ({ detail }) => {
            const { type } = detail
            if (PAGE_TYPES.includes(type))
                detail.data = Promise.resolve(detail.data).then(data => blockScripts(data, type))
            else if (type === 'text/css' && !isFixed)
                detail.data = Promise.resolve(detail.data).then(viewportToPx)
        })
        for (const section of book.sections) {
            // foliate would parse this text as HTML, which adds and moves elements (a <tbody>, a list
            // in a paragraph). KOReader finds a position by its path of elements, so the frames
            // load the XHTML page itself.
            delete section.loadContent
            // "center" gives a chapter whole pages. The next one would start in the empty column
            // beside its end otherwise. (bookCSS keeps a chapter of one column on the left.)
            if (!isFixed) section.pageSpread = 'center'
        }
        await this.view.open(book)
        // capture: before the view works out the place in the book from it
        this.renderer.addEventListener('relocate', e => this.#count(e.detail), { capture: true })
        if (!this.view.isFixedLayout) this.#followFinger(this.renderer)
        this.view.addEventListener('relocate', e => this.#relocated(e.detail))
        // To remove search marks, foliate looks up the place of every match in the book again:
        // seconds for thousands of them. Only the open chapter has marks.
        this.view.deleteAnnotation = ({ value }) => {
            for (const { overlayer } of this.renderer.getContents()) overlayer?.remove(value)
        }
        // a link in the book (a footnote, a cross reference) is a jump too
        this.view.addEventListener('link', () => this.#jump())
        // forwarded so listeners can attach to each newly loaded section document
        this.view.addEventListener('load', e => {
            if (!this.view.isFixedLayout) {
                const { doc } = e.detail
                const { writingMode } = doc.defaultView.getComputedStyle(doc.body)
                this.vertical = writingMode.startsWith('vertical')
                this.#followFinger(doc)
                limitPictures(doc, () => this.scrolled)
            }
            this.dispatchEvent(new CustomEvent('load', { detail: e.detail }))
        })
    }

    /** A page moves with the finger, then jumps to its place like any other page turn. foliate
     *  has only both or neither: `animated` makes every page turn slide. */
    #followFinger(target) {
        target.addEventListener('touchstart', () => {
            if (!this.scrolled) this.renderer.setAttribute('animated', '')
        }, { passive: true })
        for (const type of ['touchend', 'touchcancel'])
            target.addEventListener(type, () => this.renderer.removeAttribute('animated'))
    }

    /** Open at a saved position: a CFI, a KOReader XPointer or { fraction }. */
    async start(position) {
        const target = this.#xpointerTarget(position)
        if (target) await this.renderer.goTo(target)
        else await this.view.init({ lastLocation: position, showTextStart: true })
    }

    /** Announce a jump (not reading on) before it happens, for the go back / go forward
     *  history. Page turns, scrolling, chapter auto-advance and the chapter slider are reading
     *  on; table of contents, search, links, chapter buttons and the book slider are jumps. */
    #jump() {
        this.dispatchEvent(new Event('jump'))
    }

    /** Jump to a saved position while reading (e.g. one synced from another device).
     *  jump: false for moves that are not a new history step (the history itself). */
    async goToPosition(position, { jump = true } = {}) {
        if (jump) this.#jump()
        const target = this.#xpointerTarget(position)
        if (target) return this.renderer.goTo(target)
        if (typeof position?.fraction === 'number') return this.view.goToFraction(position.fraction)
        return this.view.goTo(position)
    }

    /** Show a search match: like goToPosition, but in scroll mode the match ends up about a
     *  third down the screen instead of on the first line, so the text around it is visible.
     *
     *  foliate scrolls back to the match whenever the section is laid out again (fonts loading, a
     *  phone's keyboard closing), until it has seen another scroll come to rest. So: wait for the
     *  layout to settle, move the match down, and do that again after the rest, in case the
     *  layout changed in between. See ../foliate/VENDORED.md ("Known quirks"). */
    async goToMatch(cfi, { jump = true } = {}) {
        const token = ++this.#matchToken
        await this.goToPosition(cfi, { jump })
        const r = this.renderer
        if (!r?.scrolled) return
        await r.getContents?.()[0]?.doc?.fonts?.ready
        await nextFrame()
        await nextFrame()
        if (token !== this.#matchToken || !r.scrolled) return
        const target = Math.max(0, r.containerPosition - r.size / 3)
        if (Math.abs(target - r.containerPosition) < 2) return
        r.containerPosition = target
        await wait(SCROLL_DEBOUNCE)
        if (token === this.#matchToken) r.containerPosition = target
    }

    #xpointerTarget(position) {
        const parsed = isXPointer(position) ? parseXPointer(position) : null
        if (!parsed || !this.book?.sections?.[parsed.index]) return null
        return { index: parsed.index, anchor: doc => resolveXPointer(doc, parsed.path) }
    }

    /** Section (spine item) of a saved position, or null if it can't be told. */
    sectionOf(position) {
        if (isXPointer(position)) return parseXPointer(position).index
        if (typeof position !== 'string') return null
        try {
            return this.view.resolveCFI(position)?.index ?? null
        } catch {
            return null
        }
    }

    /** Table-of-contents label of the chapter at a saved position (a CFI or an XPointer),
     *  from foliate's own TOC lookup, so books that keep several chapters in one file (TOC
     *  entries pointing at anchors) get the right one. Other books need no document load and
     *  use the section's chapter. */
    async chapterLabelOf(position) {
        const index = this.sectionOf(position)
        if (index === null) return null
        const anchored = this.#tocSections
            .some(([section, , href]) => section === index && href?.includes('#'))
        if (!anchored) return this.#sectionLabel(index)
        try {
            let cfi = position
            const target = this.#xpointerTarget(position)
            if (target) {
                const doc = await this.book.sections[target.index].createDocument()
                cfi = this.view.getCFI(target.index, blockEnd(doc, target.anchor(doc)))
            }
            const label = (await this.view.getTOCItemOf(cfi))?.label?.trim()
            if (label) return label
        } catch {
            // fall back to the section's chapter
        }
        return this.#sectionLabel(index)
    }

    /** The table of contents as a flat list of [section, label, href, item], built on first use. */
    get #tocSections() {
        if (this.#tocCache) return this.#tocCache
        const list = []
        const walk = items => {
            for (const item of items ?? []) {
                let section = null
                try {
                    section = item.href ? this.book.resolveHref(item.href)?.index : null
                } catch {
                    // a broken href: skip the entry
                }
                if (section !== null && section >= 0)
                    list.push([section, item.label?.trim(), item.href, item])
                walk(item.subitems)
            }
        }
        walk(this.toc)
        this.#tocCache = list
        return list
    }

    /** Table-of-contents label of the chapter a section belongs to. */
    #sectionLabel(index) {
        let label = null
        for (const [section, text] of this.#tocSections) {
            if (section > index) break
            if (section === index) return text
            label = text
        }
        return label
    }

    /** Where each table-of-contents entry starts ({ fraction, label, href }, fraction 0–1 of
     *  the book), weighted by section size like foliate's location.fraction. Entries pointing at
     *  an anchor inside a section (`#fragment`) are placed at the anchor's share of the section's
     *  text, which loads that section (at most `maxDocuments` sections; the rest stay at the
     *  start). */
    async tocFractions({ maxDocuments = 50 } = {}) {
        const sections = this.book?.sections ?? []
        const sizes = sections.map(s => s.linear !== 'no' && s.size > 0 ? s.size : 0)
        const total = sizes.reduce((a, b) => a + b, 0)
        if (!total) return []
        const before = [0]
        for (const size of sizes) before.push(before.at(-1) + size)
        const docs = new Map() // section index -> Promise<Document>
        return Promise.all(this.#tocSections
            .filter(([section]) => sizes[section])
            .map(async ([section, label, href]) => {
                let within = 0
                if (href?.includes('#') && (docs.has(section) || docs.size < maxDocuments)) {
                    try {
                        if (!docs.has(section))
                            docs.set(section, sections[section].createDocument())
                        const doc = await docs.get(section)
                        const found = this.book.resolveHref(href)?.anchor?.(doc)
                        if (found) within = textFraction(doc, found)
                    } catch {
                        // keep the section start
                    }
                }
                return { fraction: (before[section] + within * sizes[section]) / total, label, href }
            }))
    }

    /** foliate's book search: an async generator of progress updates and matches. */
    search(options) {
        return this.view.search(options)
    }

    clearSearch() {
        this.view.clearSearch?.()
    }

    /** null removes an attribute. Comics take none: they stay page by page in scroll mode. */
    setAttributes(attributes) {
        if (this.view.isFixedLayout) return
        for (const [name, value] of Object.entries(attributes)) {
            if (this.renderer.getAttribute(name) === value) continue
            if (value === null) this.renderer.removeAttribute(name)
            else this.renderer.setAttribute(name, value)
        }
    }

    setStyles(css) {
        this.renderer.setStyles?.(css)
    }

    /** Position within the current section, for chapter auto-advance and edge buttons. */
    edges() {
        const r = this.renderer
        if (!r?.scrolled) return { atStart: false, atEnd: false }
        try {
            return { atStart: r.start <= EDGE, atEnd: r.viewSize - r.end <= EDGE }
        } catch {
            return { atStart: false, atEnd: false } // no section rendered yet
        }
    }

    /** Position within the current section: fraction (0 at the top, 1 at the very end) and
     *  pages (screens in scroll mode). */
    sectionPosition() {
        const r = this.renderer
        try {
            if (r.scrolled) {
                const scrollable = r.viewSize - r.size
                const fraction = scrollable > 1 ? Math.min(1, Math.max(0, r.start / scrollable)) : 1
                const pages = Math.max(1, Math.ceil(r.viewSize / r.size - 0.05))
                const page = Math.min(pages, Math.floor(r.start / r.size + 0.05) + 1)
                return { sectionFraction: fraction, page, pages }
            }
            const { page, pages } = this.#page
            if (this.view.isFixedLayout) return { sectionFraction: 1, page, pages }
            return { sectionFraction: pages > 1 ? (page - 1) / (pages - 1) : 1, page, pages }
        } catch {
            return { sectionFraction: 0, page: 1, pages: 1 } // no section rendered yet
        }
    }

    /** Jump within the current section only (the chapter progress bar). */
    goToSectionFraction(fraction) {
        const r = this.renderer
        const index = this.location?.sectionIndex
        if (index === undefined) return
        let anchor = fraction
        if (r.scrolled && r.viewSize > 0) anchor = fraction * (r.viewSize - r.size) / r.viewSize
        return r.goTo({ index, anchor: Math.min(1, Math.max(0, anchor)) })
    }

    hasSection(dir) {
        const sections = this.book?.sections ?? []
        const index = this.location?.sectionIndex ?? -1
        for (let i = index + dir; i >= 0 && i < sections.length; i += dir)
            if (sections[i].linear !== 'no') return true
        return false
    }

    /** Whether the last screen of the whole book is showing, in scroll and page mode. */
    atBookEnd() {
        if (!this.location || this.hasSection(1)) return false
        return this.scrolled ? this.edges().atEnd : this.sectionPosition().sectionFraction >= 1
    }

    next(distance) { return this.view.next(distance) }
    prev(distance) { return this.view.prev(distance) }
    // chapter buttons (chapter auto-advance reads on with next() / prev()); the fixed-layout
    // renderer (comics) only has pages
    nextSection() {
        this.#jump()
        return this.renderer.nextSection?.() ?? this.next()
    }

    prevSection() {
        this.#jump()
        return this.renderer.prevSection?.() ?? this.prev()
    }

    goTo(target) {
        this.#jump()
        return this.view.goTo(target)
    }

    goToFraction(fraction) {
        this.#jump()
        return this.view.goToFraction(fraction)
    }

    /** The page numbers of page mode. foliate counts columns, so that a chapter ending in the first
     *  of two would go past 100%, and of two comic pages side by side it names the one the last
     *  page turn went to: it gets whole pages, and the second comic page, instead. */
    #count(detail) {
        const { sections } = this.book
        if (this.view.isFixedLayout) { // every section is one page
            if (this.renderer.columnCount > 1)
                detail.index = Math.max(...this.renderer.getContents().map(({ index }) => index))
            this.#page = { page: detail.index + 1, pages: sections.length }
        } else if (detail.size) { // not in scroll mode
            const pages = Math.ceil(1 / detail.size - 0.01)
            const page = Math.floor(detail.fraction / detail.size + 0.01)
            Object.assign(detail, { fraction: page / pages, size: 1 / pages })
            this.#page = { page: page + 1, pages }
        }
    }

    /** The last chapter that starts on screen, for files with several. In scroll mode foliate
     *  already names one that is still up to a margin below the screen. */
    #chapterOf({ tocItem, range, section }) {
        const doc = range?.startContainer.ownerDocument
        if (!this.scrolled || !tocItem || !doc) return tocItem ?? null
        const bottom = this.renderer.end - VERTICAL_MARGIN
        const items = this.#tocSections
            .filter(([index]) => index <= section.current).map(([, , , item]) => item)
        const isBelow = item => {
            const target = this.book.resolveHref(item.href)
            return target.index === section.current
                && target.anchor(doc)?.getBoundingClientRect?.().top > bottom
        }
        let i = items.indexOf(tocItem)
        while (i > 0 && isBelow(items[i])) i--
        return items[i] ?? tocItem
    }

    #relocated(detail) {
        this.location = {
            cfi: detail.cfi,
            xpointer: this.#xpointers ? this.#xpointerOf(detail) : null,
            fraction: detail.fraction ?? 0,
            sectionIndex: detail.section?.current ?? 0,
            sectionCount: detail.section?.total ?? this.book?.sections?.length ?? 0,
            tocItem: this.#chapterOf(detail),
            timeInBook: detail.time?.total,
            timeInSection: detail.time?.section,
            ...this.edges(),
            ...this.sectionPosition(),
        }
        this.dispatchEvent(new CustomEvent('relocate', { detail: this.location }))
    }

    #xpointerOf(detail) {
        try {
            return toXPointer(detail.section?.current ?? 0, detail.range)
        } catch {
            return null
        }
    }
}
