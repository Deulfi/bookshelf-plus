// Settings → Web reader: a small mockup of the reader bars, with the bar editor behind
// "Edit bars" (static/js/reader/layout-editor.js, also used inside the reader).
import { pageIcons } from './reader/config.js'
import { mountLayoutEditor } from './reader/layout-editor.js'

const icon = pageIcons()

// The JSON box under "Advanced" shows the file; reload it so both views agree.
async function refreshJsonBox(id) {
    const box = document.getElementById(id)
    if (!box) return
    const res = await fetch(location.pathname)
    const page = new DOMParser().parseFromString(await res.text(), 'text/html')
    box.value = page.getElementById(id)?.value ?? box.value
}

function mount(root, jsonBoxId) {
    mountLayoutEditor(root, {
        elementsUrl: root.dataset.elementsUrl,
        saveUrl: root.dataset.saveUrl,
        compact: true,
        icon,
        onSaved: () => refreshJsonBox(jsonBoxId),
    })
}

mount(document.getElementById('layout-editor'), 'reader-config')
const serverRoot = document.getElementById('server-layout-editor') // admins only
if (serverRoot) mount(serverRoot, 'server-config')
