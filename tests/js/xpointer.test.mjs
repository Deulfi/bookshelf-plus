// Reading positions as KOReader writes them: they are shared with KOReader and Readest. Run with: node --test "tests/js/*.test.mjs"
import assert from 'node:assert/strict'
import { test } from 'node:test'

const { isXPointer, parseXPointer, resolveXPointer, toXPointer } =
    await import('../../bookshelf/static/js/reader/xpointer.js')

// Just enough of a DOM.
const text = nodeValue => ({ nodeType: 3, nodeValue, textContent: nodeValue, length: nodeValue.length })
const el = (localName, ...childNodes) => {
    const node = { nodeType: 1, localName, childNodes, children: childNodes.filter(n => n.nodeType === 1),
        textContent: childNodes.map(n => n.textContent).join('') }
    childNodes.forEach((child, i) => {
        child.parentElement = node
        child.nextSibling = childNodes[i + 1]
        child.previousElementSibling = childNodes.slice(0, i).findLast(n => n.nodeType === 1)
    })
    return node
}
const italic = text('italic')
const third = el('p', text('Some '), el('em', italic), text('\n'), el('br'), text(' words'))
const div = el('div', el('h1', text('One')), text('\n'), el('p'), el('p'), third)
const body = el('body', div)
const head = el('head', el('title', text('One')))
const doc = { body, documentElement: el('html', head, body), createRange: () => ({
    setStart(node, offset) { Object.assign(this, { startContainer: node, startOffset: offset }) },
    collapse() {},
}) }
for (const node of [div, ...div.children, third.children[0], head.children[0]]) node.ownerDocument = doc

const from = (startContainer, startOffset = 0) => toXPointer(11, { startContainer, startOffset })
const at = value => resolveXPointer(doc, parseXPointer(value).path)

test('a position names the chapter file and the paragraph, counted from 1', () => {
    assert.equal(from(italic, 3), '/body/DocFragment[12]/body/div/p[3]')
    assert.equal(from(div, 0), '/body/DocFragment[12]/body/div/h1') // the only one: no number
    assert.equal(from(head.children[0].childNodes[0]), null)
})

test('a fixed page has no text range: its file is the position', () => {
    assert.equal(toXPointer(6, null), '/body/DocFragment[7]/body')
    assert.equal(at(toXPointer(6, null)), body)
})

test('a chapter mark between two paragraphs belongs to the next one', () => {
    // Books converted from Kindle files have an empty <a id> there.
    const [first, second, last] = [el('a'), el('a'), el('a')]
    const comment = { nodeType: 8, textContent: 'Chapter 2' }
    const part = el('div', first, el('p', text('1')), text('\n'), second, comment, text('\n'),
        el('p', text('2')), last, text('Text of the <div>'), el('p'))
    const file = { body: el('body', part) }
    for (const node of [part, ...part.children]) node.ownerDocument = file
    assert.equal(from(second), '/body/DocFragment[12]/body/div/p[2]')
    assert.equal(from(part, 3), '/body/DocFragment[12]/body/div/p[2]')
    assert.equal(from(first), '/body/DocFragment[12]/body/div') // the start of the <div>
    assert.equal(from(last), '/body/DocFragment[12]/body/div') // no paragraph follows directly
})

test('it leads back to the same place', () => {
    assert.equal(parseXPointer(from(italic)).index, 11)
    assert.equal(at(from(italic)), third)
    assert.equal(at(from(div, 0)), div.children[0])
})

test('KOReader also says where in the text', () => {
    const { startContainer, startOffset } = at('/body/DocFragment[12]/body/div/p[3]/text()[2].4')
    assert.equal(startContainer.nodeValue, ' words') // text without any letters does not count
    assert.equal(startOffset, 4)
    assert.equal(at('/body/DocFragment[12]/body/div/p[3]/text().99').startOffset, 5)
    assert.equal(at('/body/DocFragment[12]/body/div/p[3].0'), third)
})

test('a path that does not fit leads to the last part that does', () => {
    assert.equal(at('/body/DocFragment[12]/body/div/p[9]/span'), div)
    assert.equal(at('/body/DocFragment[12]/body/div/p[2]/text().3'), div.children[2])
})

test('other positions are not XPointers', () => {
    for (const value of ['epubcfi(/6/24!/4/2)', '17', '', null]) {
        assert.equal(isXPointer(value), false)
        assert.equal(parseXPointer(value), null)
    }
    assert.equal(isXPointer('/body/DocFragment[12]/body'), true)
})
