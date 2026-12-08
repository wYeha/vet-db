// Real Vue/Router/DOM flow with synthetic sources and a fully mocked API.
import assert from 'node:assert/strict'
import { JSDOM } from 'jsdom'
import { readFileSync } from 'node:fs'
import { parse, compileScript } from '@vue/compiler-sfc'

const dom = new JSDOM('<!doctype html><body></body>', { url: 'http://localhost/' })
for (const name of ['window', 'document', 'Element', 'SVGElement', 'HTMLElement', 'Node', 'Document', 'ShadowRoot', 'Event', 'MouseEvent', 'localStorage', 'history']) {
  globalThis[name] = name === 'window' ? dom.window : dom.window[name]
}
globalThis.fetch = () => { throw new Error('No network is allowed in reader flow tests') }
let scrolls = 0
Element.prototype.scrollIntoView = () => { scrolls++ }
const Vue = await import('vue')
const { createRouter, createMemoryHistory, RouterView } = await import('vue-router')
const calls = []
const quote = 'Selected **passage** with [a link](https://example.test/).'
const body = '# Source\n\nBackground text.\n\n' + quote + '\n\nAnother relevant paragraph.\n\nFinal text.'
const hit = { type: 'page', source_id: 7, page_index: 29, precise: true,
  source_title: 'Synthetic source', snippet: 'Background text.', evidence: quote }
globalThis.__readerFlowApi = {
  health: async () => ({ llm_configured: true }),
  conversations: async () => [{ id: 1, title: 'Saved question' }],
  conversation: async () => ({ id: 1, messages: [
    { role: 'user', content: 'Synthetic question' }, { role: 'assistant', content: '', hits: [hit] },
  ] }),
  chat: async (request) => { calls.push(['chat', request]); return { answer: '', hits: [hit], conversation_id: 1 } },
  source: async () => ({ id: 7, title: 'Synthetic source', num_pages: 100 }),
  toc: async () => [],
  page: async (id, index) => {
    calls.push(['page', id, index])
    return { source_id: Number(id), page_index: index, num_pages: 100, markdown: body }
  },
}
const apiModule = 'data:text/javascript,' + encodeURIComponent('export const api = globalThis.__readerFlowApi')
const cache = new Map()
function component(url) {
  if (cache.has(url.href)) return cache.get(url.href)
  let code = compileScript(parse(readFileSync(url, 'utf8')).descriptor,
    { id: url.href, inlineTemplate: true }).content
  code = code.replace(/from (['"])([^'"]+)\1/g, (all, _, source) => {
    let target
    if (source.endsWith('.vue')) target = component(new URL(source, url))
    else if (source.endsWith('/api/client')) target = apiModule
    else if (source.startsWith('.')) target = new URL(source.endsWith('.js') ? source : source + '.js', url).href
    else target = import.meta.resolve(source)
    return 'from ' + JSON.stringify(target)
  })
  const module = 'data:text/javascript;base64,' + Buffer.from(code).toString('base64')
  cache.set(url.href, module)
  return module
}
const Chat = (await import(component(new URL('../src/views/ChatView.vue', import.meta.url)))).default
const Reader = (await import(component(new URL('../src/views/ReaderView.vue', import.meta.url)))).default
async function flush() { for (let i = 0; i < 30; i++) { await Promise.resolve(); await Vue.nextTick() } }
async function mount(path) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', name: 'home', component: { render: () => null } },
    { path: '/hybrid', name: 'hybrid', component: Chat, props: { mode: 'hybrid' } },
    { path: '/source/:id', name: 'reader', component: Reader, props: true },
    { path: '/diseases/:id', name: 'disease', component: { render: () => null } },
  ] })
  await router.push(path)
  const root = document.createElement('div'); document.body.append(root)
  const app = Vue.createApp({ render: () => Vue.h(RouterView) }).use(router)
  app.mount(root); await flush()
  return { router, root, app }
}
const marks = (root) => [...root.querySelectorAll('mark[data-search-highlight]')]
const first = await mount('/hybrid')
const input = first.root.querySelector('[aria-label="Ваш вопрос"]')
input.value = 'Synthetic question'
input.dispatchEvent(new dom.window.Event('input', { bubbles: true }))
await flush()
first.root.querySelector('form.search-composer').dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true }))
await flush()
assert.equal(calls.filter(([kind]) => kind === 'chat').length, 1)
assert.equal(calls[0][1].mode, 'hybrid')
const card = first.root.querySelector('.search-feed__hit a')
assert.ok(card)
const savedHref = card.getAttribute('href')
card.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true, cancelable: true, button: 0 }))
await flush()
assert.equal(first.router.currentRoute.value.name, 'reader')
assert.equal(marks(first.root).map(mark => mark.textContent).join(''), 'Selected passage with a link.')
assert.ok(scrolls > 0)
assert.equal(first.root.querySelector('.markdown a').href, 'https://example.test/')
const savedLink = first.router.currentRoute.value.fullPath

// Reopening the link reconstructs highlighting without another search.
const reopened = await mount(savedLink)
assert.ok(marks(reopened.root).length)
assert.equal(calls.filter(([kind]) => kind === 'chat').length, 1)
const pagesBefore = calls.filter(([kind]) => kind === 'page').length
await reopened.router.push({ ...reopened.router.currentRoute.value, query: { page: 29, quote: 'Another relevant paragraph.' } })
await flush()
assert.equal(marks(reopened.root).map(mark => mark.textContent).join(''), 'Another relevant paragraph.')
assert.equal(calls.filter(([kind]) => kind === 'page').length, pagesBefore)

reopened.root.querySelectorAll('.reader-page__pager button')[1].click()
await flush()
assert.equal(reopened.router.currentRoute.value.query.quote, undefined)
assert.equal(Number(reopened.router.currentRoute.value.query.page), 30)
assert.equal(marks(reopened.root).length, 0)
await reopened.router.push({ name: 'reader', params: { id: 7 }, query: { page: 30, quote: '<img src=x onerror=alert(1)>' } })
await flush()
assert.equal(marks(reopened.root).length, 0)
assert.equal(reopened.root.querySelector('.markdown img'), null)
assert.match(reopened.root.querySelector('.reader-page__evidence').textContent, /Не удалось точно/)

globalThis.__readerFlowApi.page = async (id, index) => ({
  source_id: Number(id), page_index: index, num_pages: 100, markdown: '',
})
await reopened.router.push({ name: 'reader', params: { id: 7 }, query: { page: 31, quote: 'No text on this page' } })
await flush()
assert.match(reopened.root.querySelector('.reader-page__evidence').textContent, /Не удалось точно/)

// A restored conversation uses the saved evidence, not the current input.
await first.router.push('/hybrid'); await flush()
assert.equal(first.root.querySelector('.search-feed__hit a').getAttribute('href'), savedHref)
assert.equal(calls.filter(([kind]) => kind === 'chat').length, 1)
first.app.unmount(); reopened.app.unmount()
console.log('Real DOM chat → result → reader, reopened link, history and navigation flow passed; network calls: 0')
