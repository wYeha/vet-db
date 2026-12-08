// Synthetic DOM tests: node frontend/tests/reader-highlight.mjs
import assert from 'node:assert/strict'
import { JSDOM } from 'jsdom'
import MarkdownIt from 'markdown-it'
import { readFileSync } from 'node:fs'
import { parse, compileScript } from '@vue/compiler-sfc'
import { highlightReader, normalizeText } from '../src/utils/readerHighlight.js'

const document = new JSDOM('<!doctype html><body></body>').window.document
const md = new MarkdownIt({ html: false, linkify: true })
const marks = root => [...root.querySelectorAll('mark[data-search-highlight]')]
function run(source, evidence = '', highlight = '') {
  const root = document.createElement('div')
  root.innerHTML = md.render(source)
  const result = highlightReader(root, { source, evidence, highlight, renderEvidence: text => md.render(text) })
  return { root, ...result }
}

let result = run('Alpha **bold** and [linked words](https://example.test/alpha).', 'alpha **bold** and [linked words](https://example.test/other)')
assert.equal(result.count, 1)
assert.equal(result.method, 'exact-rendered-evidence')
assert.equal(result.root.querySelector('a').getAttribute('href'), 'https://example.test/alpha')
assert.equal(marks(result.root).map(mark => mark.textContent).join(''), 'Alpha bold and linked words')

result = run('A & B <literal> 😀 Café\nnext\tline', 'a & B <literal> 😀 Cafe\u0301 next line')
assert.equal(result.matched, true)
assert.equal(result.root.querySelector('literal'), null)
assert.equal(result.root.textContent.includes('😀 Café'), true)
assert.equal(normalizeText('  É\n X '), normalizeText('e\u0301 x'))

result = run('| First | Second |\n| --- | --- |\n| alpha | **beta** |', 'alpha beta')
assert.equal(result.count, 1)
assert.equal(result.root.querySelectorAll('td mark').length, 2)

result = run('First selected passage.\n\nUnrelated bridge.\n\nLast selected passage.', 'First selected passage. [...] Last selected passage.')
assert.equal(result.count, 2)
assert.equal(marks(result.root).some(mark => mark.textContent.includes('bridge')), false)
assert.equal(run('alpha beta', 'alpha unrelated beta').matched, false)
assert.equal(run('alpha beta', 'missing', 'alpha').matched, false)
assert.equal(run('alpha', 'alpha [...] alpha [...] alpha [...] alpha').matched, false)
assert.equal(run('alpha', 'a'.repeat(2201)).matched, false)

result = run('[label](https://example.test/needle) ![needle](safe.png) &amp; needle', '', 'needle')
assert.equal(result.count, 1)
assert.equal(result.root.querySelector('a').href, 'https://example.test/needle')
assert.equal(result.root.querySelector('img').alt, 'needle')
assert.equal(result.root.querySelector('img').getAttribute('src'), 'safe.png')
assert.equal(run('&amp;', '', 'amp').matched, false)
assert.equal(run('&amp;', '', '&').matched, false) // minimum two characters
assert.equal(run('&amp; &amp;', '', '& &').matched, true)

const hostile = document.createElement('div')
hostile.innerHTML = '<script>needle</script><style>needle</style><img alt="needle"><p title="needle">needle</p>'
assert.equal(highlightReader(hostile, { highlight: 'needle' }).count, 1)
assert.equal(hostile.querySelector('script').textContent, 'needle')
assert.equal(hostile.querySelector('style').textContent, 'needle')
assert.equal(hostile.querySelector('p').title, 'needle')
assert.equal(marks(hostile).length, 1)

result = run('<img src=x onerror=alert(1)>', '<img src=x onerror=alert(1)>')
assert.equal(result.matched, true)
assert.equal(result.root.querySelector('img'), null)
assert.equal(run('a'.repeat(1_000_001), 'aaa').matched, false)
assert.equal(run('repeat '.repeat(501), 'repeat').matched, false)

// Passage windows collapse line breaks and may crop Markdown delimiters.
const collapsedSource = '# Intro heading\n\nA complete selected paragraph about synthetic observations.\n\n## Internal heading\n\nAnother complete paragraph with a measured synthetic outcome.\n\nOutside final paragraph.'
result = run(collapsedSource, 'heading A complete selected paragraph about synthetic observations. ## Internal heading Another complete paragraph with a measured synthetic outcome.')
assert.equal(result.method, 'exact-source-window')
assert.equal(result.matched, true)
assert.equal(marks(result.root).some(mark => mark.textContent.includes('Internal heading')), true)
assert.equal(marks(result.root).some(mark => mark.textContent.includes('Outside')), false)

const boldSource = 'Before **A substantial selected sentence describes synthetic observations with enough contextual detail for validation.** After outside.'
result = run(boldSource, 'selected sentence describes synthetic observations with enough contextual detail for validation.** After')
assert.equal(result.method, 'exact-source-window')
assert.equal(result.root.querySelector('strong mark') !== null, true)
assert.equal(marks(result.root).some(mark => /Before|outside/.test(mark.textContent)), false)
assert.equal(run(boldSource, 'unrelated fabricated quote ** selected sentence').matched, false)
assert.equal(run('Before **short words** after.', 'short words** after.').matched, false)

const listSource = '- Outside first item\n- **A substantial selected list sentence describes synthetic observations and exact contextual details.**\n- Outside last item'
result = run(listSource, 'selected list sentence describes synthetic observations and exact contextual details.** - Outside')
assert.equal(result.method, 'exact-source-window')
assert.equal(result.root.querySelector('li strong mark') !== null, true)
assert.equal(marks(result.root).some(mark => /Outside/.test(mark.textContent)), false)

const tableSource = '| Label | Description |\n| --- | --- |\n| Outside row | Outside description |\n| Selected row | **A substantial selected table sentence describes synthetic observations and precise contextual details.** |'
result = run(tableSource, 'selected table sentence describes synthetic observations and precise contextual details.** |')
assert.equal(result.method, 'exact-source-window')
assert.equal(result.root.querySelector('td strong mark') !== null, true)
assert.equal(marks(result.root).some(mark => /Outside/.test(mark.textContent)), false)

for (const heading of ['Литература', 'Список литературы', 'References', 'Bibliography']) {
  const withReferences = `# Start\n\nSelected body before removal.\n\n## ${heading}\nBibliographic unrelated text.\n\n## Selected next heading\n\nSelected body after removal.`
  result = run(withReferences, 'Selected body before removal. ## Selected next heading Selected body after removal.')
  assert.equal(result.method, 'exact-source-window', heading)
  assert.equal(result.matched, true, heading)
  assert.equal(marks(result.root).some(mark => /Bibliographic|unrelated/.test(mark.textContent)), false)
}
const withImage = '# Intro\n\nSelected before image.\n\n![synthetic](local.png)\n\n## Selected heading\n\nSelected after image.'
result = run(withImage, 'Selected before image. ## Selected heading Selected after image.')
assert.equal(result.method, 'exact-source-window')
assert.equal(result.root.querySelector('img mark'), null)
assert.equal(run(collapsedSource + 'x'.repeat(1_000_001), 'heading A complete selected paragraph about synthetic observations. ## Internal heading').matched, false)
// Text appearing only in a URL must not establish a cropped visible subrange.
const attributeTrap = '[A decoded synthetic&#32;sentence contains several meaningful words here](https://example.test/A%20decoded%20synthetic%20sentence%20contains%20several%20meaningful%20words%20here)'
assert.equal(run(attributeTrap, 'contains%20several%20meaningful%20words%20here)').matched, false)

// Mount the actual SFC in a real DOM, including its post-render watcher.
Object.assign(globalThis, {
  window: document.defaultView, document,
  Element: document.defaultView.Element,
  SVGElement: document.defaultView.SVGElement,
})
const { createApp, reactive, h, nextTick } = await import('vue')
const sfc = readFileSync(new URL('../src/components/MarkdownView.vue', import.meta.url), 'utf8')
let compiled = compileScript(parse(sfc).descriptor, { id: 'reader-highlight-test', inlineTemplate: true }).content
compiled = compiled.replace(/from (['"])(vue|markdown-it)\1/g, (_, quote, name) => `from ${JSON.stringify(import.meta.resolve(name))}`)
compiled = compiled.replace("'../utils/readerHighlight.js'", JSON.stringify(new URL('../src/utils/readerHighlight.js', import.meta.url).href))
const component = (await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)).default
const state = reactive({ source: 'First **passage**. Second passage.', evidence: 'First **passage**.', sourceId: 7 })
const emitted = []
let scrolls = 0
document.defaultView.Element.prototype.scrollIntoView = () => { scrolls++ }
const host = document.createElement('div')
document.body.append(host)
const app = createApp({ render: () => h(component, { ...state, 'onEvidence-match': (...args) => emitted.push(args) }) })
const flush = async () => { for (let i = 0; i < 5; i++) await nextTick() }
app.mount(host)
await flush()
assert.deepEqual(emitted.at(-1), [true, 1])
assert.equal(scrolls, 1)
state.evidence = 'Second passage.'
await flush()
assert.equal(marks(host).map(mark => mark.textContent).join(''), 'Second passage.')
state.evidence = 'Absent exact passage'
await flush()
assert.deepEqual(emitted.at(-1), [false, 0])
assert.equal(marks(host).length, 0)
state.source = collapsedSource
state.evidence = 'heading A complete selected paragraph about synthetic observations. ## Internal heading Another complete paragraph with a measured synthetic outcome.'
await flush()
assert.equal(emitted.at(-1)[0], true)
assert.equal(host.querySelector('h2 mark')?.textContent, 'Internal heading')
state.source = '![ok](../images/ok.png) ![bad](https://example.test/x.png) ![svg](x.svg)'
state.evidence = ''
await flush()
assert.equal(host.querySelectorAll('img').length, 1)
assert.equal(host.querySelector('img').getAttribute('src'), '/api/sources/7/image?filename=ok.png')
state.source = 'A final selected passage'
state.evidence = 'final selected passage'
await nextTick()
const beforeUnmount = scrolls
app.unmount()
await flush()
assert.equal(scrolls, beforeUnmount)
console.log('reader-highlight: DOM and component lifecycle assertions passed')
