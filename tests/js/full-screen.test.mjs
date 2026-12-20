// Where the reader offers full screen (bookshelf/static/js/reader/config.js).
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { canGoFullScreen } from '../../bookshelf/static/js/reader/config.js'

function offered({ enabled = true, element = null, fullScreenMode = false } = {}) {
    globalThis.document = { fullscreenEnabled: enabled, fullscreenElement: element }
    globalThis.matchMedia = () => ({ matches: fullScreenMode })
    return Boolean(canGoFullScreen())
}

test('full screen is for browser tabs, not for iPhones or the installed app', () => {
    assert.equal(offered(), true)
    assert.equal(offered({ element: {}, fullScreenMode: true }), true) // on: to leave it again
    assert.equal(offered({ fullScreenMode: true }), false) // the app
    assert.equal(offered({ enabled: false }), false) // an iPhone
})
