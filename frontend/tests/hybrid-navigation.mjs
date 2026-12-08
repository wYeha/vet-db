// Run from frontend: node tests/hybrid-navigation.mjs
// Exercise the real SFC setup/lifecycle and router with an in-memory renderer.
// Every API method and localStorage are mocked; no server or database is used.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { parse, compileScript } from '@vue/compiler-sfc'
import { ref, computed, watch, onMounted, onBeforeUnmount, nextTick, reactive, createRenderer } from 'vue'
import { createRouter, createMemoryHistory } from 'vue-router'
import { readerQuery } from '../src/utils/resultLink.js'

const root = new URL('../', import.meta.url)
const read = (file) => readFileSync(new URL(file, root), 'utf8')
const flush = async () => {
  for (let i = 0; i < 10; i++) { await Promise.resolve(); await nextTick() }
}
const renderer = createRenderer({
  createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
  setText() {}, setElementText() {}, parentNode: () => null, nextSibling: () => null,
  insert() {}, remove() {}, patchProp() {},
})

function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

function mockApi() {
  const calls = []
  const pending = new Map()
  const defaults = {
    health: () => ({ llm_configured: true }), conversations: () => [],
    conversation: (id) => ({ id, messages: [{ role: 'assistant', content: `history ${id}` }] }),
    chat: (request) => ({ answer: 'answer', hits: [], conversation_id: request.conversation_id || 101 }),
    clearConversations: () => ({}),
  }
  const api = Object.fromEntries(Object.entries(defaults).map(([method, fallback]) => [method, (...args) => {
    calls.push({ method, args })
    return pending.get(method)?.shift()?.promise ?? Promise.resolve(fallback(...args))
  }]))
  return {
    api, count: (method) => calls.filter((call) => call.method === method).length,
    requests: (method) => calls.filter((call) => call.method === method).map((call) => call.args[0]),
    delay(method) {
      assert.ok(method in api)
      const result = deferred()
      if (!pending.has(method)) pending.set(method, [])
      pending.get(method).push(result)
      return result
    },
  }
}

async function harness({ savedId = null, query = { q: 'same question' } } = {}) {
  const code = read('src/router.js')
    .replace(/^import \{.*\} from 'vue-router'\r?\n/m, '')
    .replace(/^import (\w+) from '.*\.vue'\r?$/gm, 'const $1 = { render() { return null } }')
    .replace('export const router =', 'const router =')
  const router = new Function('createRouter', 'createWebHashHistory', `${code}\nreturn router`)(createRouter, createMemoryHistory)
  await router.push({ path: '/hybrid', query })
  const route = reactive({ get query() { return router.currentRoute.value.query } })
  const mock = mockApi()
  const storage = new Map(savedId == null ? [] : [['vetai.chat.conversation_id', String(savedId)]])
  const localStorage = {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key),
  }
  const mounted = []
  let navigation
  const dependencies = {
    readerQuery,
    ref, computed, watch, onMounted, onBeforeUnmount, nextTick, localStorage,
    document: { addEventListener() {}, removeEventListener() {}, querySelector: () => null },
    window: { addEventListener() {}, removeEventListener() {} },
    api: mock.api, ConfirmModal: {}, AppSidebar: {}, AppIcon: {}, PageHeader: {},
    SearchHistory: {}, SearchWelcome: {}, useRoute: () => route,
    useRouter: () => ({ currentRoute: router.currentRoute, push(location) {
      navigation = router.push(location)
      return navigation
    } }),
  }
  function mount(file = 'src/views/ChatView.vue', props = { mode: 'hybrid' }) {
    const filename = fileURLToPath(new URL(file, root))
    const { descriptor } = parse(read(file), { filename })
    const componentImports = {
      '../components/ConfirmModal.vue': 'ConfirmModal',
      './components/layout/AppSidebar.vue': 'AppSidebar',
      './components/ui/AppIcon.vue': 'AppIcon',
      '../components/ui/AppIcon.vue': 'AppIcon',
      '../ui/AppIcon.vue': 'AppIcon',
      '../components/ui/PageHeader.vue': 'PageHeader',
      '../components/search/SearchHistory.vue': 'SearchHistory',
      '../components/search/SearchWelcome.vue': 'SearchWelcome',
    }
    const script = compileScript(descriptor, { id: file }).content
      .replace(/^import\s+([\s\S]*?)\s+from\s+['"]([^'"]+)['"];?\r?$/gm, (_, bindings, source) => {
        const names = bindings.startsWith('{')
          ? bindings.slice(1, -1).split(',').map((name) => name.trim()) : [bindings.trim()]
        if (source.endsWith('.vue')) {
          assert.equal(names[0], componentImports[source], `Explicit component stub required: ${source}`)
          // A stub never masks a deleted/incorrectly named real component.
          readFileSync(new URL(source, new URL(file, root)), 'utf8')
        } else {
          assert.ok(['vue', 'vue-router', '../api/client', '../utils/resultLink'].includes(source), `Unexpected dependency: ${source}`)
        }
        for (const name of names) assert.ok(name in dependencies, `Real setup dependency missing: ${name}`)
        return ''
      }).replace('export default', 'return')
    const component = new Function(...Object.keys(dependencies), script)(...Object.values(dependencies))
    let state
    const setup = component.setup
    component.setup = (props, context) => { state = setup(props, context); return state }
    component.render = () => null
    const app = renderer.createApp(component, props)
    app.mount({})
    mounted.push(app)
    return { state, app }
  }
  return {
    ...mock, router, storage, mount,
    storedId: () => storage.get('vetai.chat.conversation_id') ?? null,
    async submitGlobal(app, q = 'same question') {
      app.q.value = q
      app.submitSearch()
      await navigation
      await flush()
    },
    dispose() { for (const app of mounted) app.unmount() },
  }
}

let passed = 0
async function check(name, options, run) {
  const h = await harness(options)
  try { await run(h); passed++; console.log(`PASS ${name}`) }
  finally { h.dispose() }
}
const texts = (chat) => chat.messages.value.map((message) => message.text)
const history = (id) => ({ id, messages: [{ role: 'assistant', content: `history ${id}` }] })

// Even an accidentally introduced fetch must never reach a real API.
const originalFetch = globalThis.fetch
globalThis.fetch = () => { throw new Error('Real network is forbidden in this regression test') }
try {
  await check('same global q refills after send without another paid call', {
    query: { q: 'same question', q_token: '1' },
  }, async (h) => {
    const chat = h.mount().state
    const app = h.mount('src/App.vue', {}).state
    await flush()
    assert.equal(chat.input.value, 'same question')
    assert.equal(h.count('chat'), 0)
    await chat.send()
    assert.equal(chat.input.value, '')
    assert.equal(h.count('chat'), 1)
    for (let i = 0; i < 3; i++) {
      const previousToken = h.router.currentRoute.value.query.q_token
      await h.submitGlobal(app, '  same question  ')
      assert.notEqual(h.router.currentRoute.value.query.q_token, previousToken)
      assert.equal(chat.input.value, 'same question')
      assert.equal(h.count('chat'), 1)
      chat.input.value = ''
    }
    const previousPath = h.router.currentRoute.value.fullPath
    await h.submitGlobal(app, '   ')
    assert.equal(h.router.currentRoute.value.fullPath, previousPath)
  })

  await check('legacy redirects and reactive q never send automatically', {}, async (h) => {
    const chat = h.mount().state
    await flush()
    for (const path of ['/search', '/ontology', '/vector', '/hybrid']) {
      await h.router.push({ path, query: { q: `кошка & собака? ${path}`, q_token: '1', scope: 'books' } })
      await flush()
      assert.equal(h.router.currentRoute.value.name, 'hybrid')
      assert.equal(h.router.currentRoute.value.path, '/hybrid')
      assert.equal(h.router.currentRoute.value.query.scope, 'books')
      assert.equal(chat.input.value, `кошка & собака? ${path}`)
    }
    await h.router.push({ path: '/hybrid', query: { q: ['first', 'second'] } }); await flush()
    assert.equal(chat.input.value, 'first')
    await h.router.push({ path: '/hybrid', query: { q: null } }); await flush()
    assert.equal(chat.input.value, '')
    await h.router.push('/hybrid'); await flush()
    assert.equal(chat.input.value, '')
    assert.equal(h.count('chat'), 0)
  })

  await check('send stays blocked throughout health/list/history restoration', { savedId: 7 }, async (h) => {
    const health = h.delay('health'), list = h.delay('conversations'), detail = h.delay('conversation')
    const chat = h.mount().state
    for (const [pending, response] of [[health, { llm_configured: true }], [list, []], [detail, history(7)]]) {
      assert.equal(chat.restoring.value, true)
      assert.equal(chat.input.value, 'same question')
      await chat.send()
      assert.equal(h.count('chat'), 0)
      pending.resolve(response); await flush()
    }
    assert.equal(chat.restoring.value, false)
    assert.deepEqual(texts(chat), ['history 7'])
    await chat.send()
    assert.equal(h.count('chat'), 1)
    assert.equal(h.requests('chat')[0].conversation_id, 7)
    assert.deepEqual(h.requests('chat')[0].history, [{ role: 'assistant', content: 'history 7' }])
    assert.deepEqual(texts(chat), ['history 7', 'same question', 'answer'])
  })

  for (const stage of ['health', 'conversations']) {
    await check(`new chat invalidates startup delayed at ${stage}`, { savedId: 7 }, async (h) => {
      const startup = h.delay(stage), reply = h.delay('chat')
      const chat = h.mount().state
      await flush()
      chat.newChat()
      const sent = chat.send(); await flush()
      startup.resolve(stage === 'health' ? { llm_configured: true } : []); await flush()
      assert.equal(h.count('conversation'), 0)
      assert.equal(chat.loading.value, true)
      assert.deepEqual(texts(chat), ['same question'])
      reply.resolve({ answer: 'new answer', conversation_id: 8 }); await sent
      assert.equal(h.storedId(), '8')
      assert.equal(h.requests('chat')[0].conversation_id, null)
    })
  }

  for (const outcome of ['success', 'failure']) {
    await check(`late restore ${outcome} cannot overwrite new chat/send`, { savedId: 7 }, async (h) => {
      const detail = h.delay('conversation'), reply = h.delay('chat')
      const chat = h.mount().state
      await flush()
      assert.equal(h.count('conversation'), 1)
      chat.newChat()
      const sent = chat.send(); await flush()
      if (outcome === 'success') detail.resolve(history(7))
      else detail.reject(new Error('late restore failure'))
      await flush()
      assert.deepEqual(texts(chat), ['same question'])
      assert.equal(chat.loading.value, true)
      assert.equal(chat.restoring.value, false)
      assert.equal(h.storedId(), null)
      reply.resolve({ answer: 'new answer', conversation_id: 8 }); await sent
      assert.deepEqual(texts(chat), ['same question', 'new answer'])
      assert.equal(h.storedId(), '8')
    })

    await check(`out-of-order conversation ${outcome} keeps latest selection`, {}, async (h) => {
      const chat = h.mount().state; await flush()
      const first = h.delay('conversation'), second = h.delay('conversation')
      const openFirst = chat.openConversation(1), openSecond = chat.openConversation(2)
      await chat.send()
      assert.equal(h.count('chat'), 0)
      second.resolve(history(2)); await openSecond
      if (outcome === 'success') first.resolve(history(1))
      else first.reject(new Error('late selection failure'))
      await openFirst
      assert.deepEqual(texts(chat), ['history 2'])
      assert.equal(h.storedId(), '2')
      assert.equal(chat.restoring.value, false)
      await chat.send()
      assert.equal(h.requests('chat')[0].conversation_id, 2)
    })
  }

  for (const outcome of ['success', 'failure']) {
    await check(`old send ${outcome} cannot alter new send/loading/storage`, {}, async (h) => {
      const chat = h.mount().state; await flush()
      const oldReply = h.delay('chat'), newReply = h.delay('chat')
      const oldSend = chat.send(); await flush()
      chat.newChat()
      chat.input.value = 'new question'
      const newSend = chat.send(); await flush()
      if (outcome === 'success') oldReply.resolve({ answer: 'old answer', conversation_id: 1 })
      else oldReply.reject(new Error('late send failure'))
      await oldSend
      assert.deepEqual(texts(chat), ['new question'])
      assert.equal(chat.loading.value, true)
      assert.equal(h.storedId(), null)
      newReply.resolve({ answer: 'new answer', conversation_id: 2 }); await newSend
      assert.deepEqual(texts(chat), ['new question', 'new answer'])
      assert.equal(chat.loading.value, false)
      assert.equal(h.storedId(), '2')
    })
  }

  for (const replyTiming of ['during restore', 'during new send']) {
    await check(`selecting a conversation while send is pending: ${replyTiming}`, {}, async (h) => {
      const chat = h.mount().state; await flush()
      const oldReply = h.delay('chat'), detail = h.delay('conversation')
      const oldSend = chat.send(); await flush()
      const selection = chat.openConversation(2)
      chat.input.value = 'selected question'
      await chat.send()
      assert.equal(h.count('chat'), 1)
      if (replyTiming === 'during restore') {
        oldReply.resolve({ answer: 'old answer', conversation_id: 1 }); await oldSend
        assert.equal(chat.restoring.value, true)
        assert.deepEqual(texts(chat), [])
      }
      detail.resolve(history(2)); await selection
      const newReply = h.delay('chat')
      const newSend = chat.send(); await flush()
      if (replyTiming === 'during new send') {
        oldReply.resolve({ answer: 'old answer', conversation_id: 1 }); await oldSend
      }
      assert.deepEqual(texts(chat), ['history 2', 'selected question'])
      assert.equal(chat.loading.value, true)
      assert.equal(h.storedId(), '2')
      assert.equal(h.requests('chat')[1].conversation_id, 2)
      newReply.resolve({ answer: 'selected answer', conversation_id: 2 }); await newSend
      assert.deepEqual(texts(chat), ['history 2', 'selected question', 'selected answer'])
    })
  }

  await check('switch before send reaches API prevents the paid call', {}, async (h) => {
    const chat = h.mount().state; await flush()
    const send = chat.send()
    chat.newChat()
    await send
    assert.equal(h.count('chat'), 0)
    chat.input.value = 'another question'
    const anotherSend = chat.send()
    await chat.openConversation(2)
    await anotherSend
    assert.equal(h.count('chat'), 0)
    assert.deepEqual(texts(chat), ['history 2'])
  })

  await check('late conversation-list response cannot clear newer loading/list', {}, async (h) => {
    const chat = h.mount().state; await flush()
    const list = h.delay('conversations')
    const oldSend = chat.send(); await flush()
    assert.equal(h.storedId(), '101')
    chat.newChat()
    chat.conversations.value = [{ id: 2 }]
    const reply = h.delay('chat')
    chat.input.value = 'new question'
    const newSend = chat.send(); await flush()
    list.resolve([{ id: 101 }]); await oldSend
    assert.deepEqual(chat.conversations.value, [{ id: 2 }])
    assert.equal(chat.loading.value, true)
    reply.resolve({ answer: 'new answer', conversation_id: 2 }); await newSend
    assert.equal(h.storedId(), '2')
  })

  await check('unmount invalidates a delayed send before storage update', {}, async (h) => {
    const reply = h.delay('chat')
    const { state: chat, app } = h.mount(); await flush()
    const sent = chat.send(); await flush()
    app.unmount()
    reply.resolve({ answer: 'late answer', conversation_id: 99 }); await sent
    assert.equal(h.storedId(), null)
    assert.deepEqual(texts(chat), ['same question'])
  })

  await check('pending clear blocks selection/new chat/send until list refresh completes', { savedId: 7 }, async (h) => {
    const chat = h.mount().state; await flush()
    chat.conversations.value = [{ id: 7 }, { id: 8 }]
    const deletion = h.delay('clearConversations'), list = h.delay('conversations')
    const clearing = chat.clearHistory()
    for (const stage of ['delete', 'refresh']) {
      assert.equal(chat.clearing.value, true)
      assert.equal(chat.conversationId.value, null)
      assert.equal(h.storedId(), null)
      assert.deepEqual(texts(chat), [])
      assert.deepEqual(chat.conversations.value, [])
      const selectedBefore = h.count('conversation')
      await chat.openConversation(8)
      chat.newChat()
      await chat.send()
      await chat.clearHistory()
      assert.equal(h.count('conversation'), selectedBefore)
      assert.equal(h.count('chat'), 0)
      assert.equal(h.count('clearConversations'), 1)
      if (stage === 'delete') { deletion.resolve({}); await flush() }
    }
    list.resolve([]); await clearing
    assert.equal(chat.clearing.value, false)
    assert.equal(chat.input.value, 'same question')
    assert.equal(h.count('chat'), 0)
    await chat.send()
    assert.equal(h.requests('chat')[0].conversation_id, null)
    assert.deepEqual(h.requests('chat')[0].history, [])
    assert.deepEqual(texts(chat), ['same question', 'answer'])
  })

  await check('clear failure unlocks actions with no stale active conversation', { savedId: 7 }, async (h) => {
    const chat = h.mount().state; await flush()
    const deletion = h.delay('clearConversations'), list = h.delay('conversations')
    const clearing = chat.clearHistory()
    deletion.reject(new Error('delete failed')); await flush()
    assert.equal(chat.clearing.value, true)
    list.resolve([{ id: 7 }]); await clearing
    assert.equal(chat.clearing.value, false)
    assert.deepEqual(chat.conversations.value, [{ id: 7 }])
    assert.equal(chat.conversationId.value, null)
    assert.equal(h.storedId(), null)
    assert.deepEqual(texts(chat), [])
    assert.equal(h.count('chat'), 0)
    await chat.openConversation(7)
    assert.deepEqual(texts(chat), ['history 7'])
  })

  await check('clear invalidates a delayed restore and cannot revive deleted history', { savedId: 7 }, async (h) => {
    const detail = h.delay('conversation')
    const chat = h.mount().state; await flush()
    const deletion = h.delay('clearConversations')
    const clearing = chat.clearHistory()
    detail.resolve(history(7)); await flush()
    assert.equal(chat.clearing.value, true)
    assert.equal(chat.restoring.value, false)
    assert.deepEqual(texts(chat), [])
    assert.equal(h.storedId(), null)
    deletion.resolve({}); await clearing
    await chat.send()
    assert.equal(h.requests('chat')[0].conversation_id, null)
    assert.deepEqual(h.requests('chat')[0].history, [])
  })

  await check('clear waits for pending sends even after switching away', {}, async (h) => {
    const chat = h.mount().state; await flush()
    const reply = h.delay('chat')
    const sending = chat.send(); await flush()
    await chat.clearHistory()
    assert.equal(h.count('clearConversations'), 0)
    chat.newChat()
    assert.equal(chat.loading.value, false)
    assert.equal(chat.pendingSends.value, 1)
    await chat.clearHistory()
    assert.equal(h.count('clearConversations'), 0)
    reply.resolve({ answer: 'old answer', conversation_id: 7 }); await sending
    assert.equal(chat.pendingSends.value, 0)
    await chat.clearHistory()
    assert.equal(h.count('clearConversations'), 1)
    assert.equal(chat.clearing.value, false)
    assert.deepEqual(texts(chat), [])
    assert.equal(h.storedId(), null)
  })

  await check('evidence gaps do not imply unavailable embeddings or reranker', {}, async (h) => {
    const chat = h.mount().state; await flush()
    const reply = h.delay('chat')
    const sending = chat.send(); await flush()
    reply.resolve({ answer: '', hits: [], retrieval_warnings: ['query_species_unsupported', 'query_intent_partial'] })
    await sending
    const message = chat.messages.value.at(-1)
    assert.equal(message.focusPartial, true)
    assert.equal(message.vectorFallback, false)
    assert.equal(message.rerankFallback, false)
  })

  await check('example prefills without a request; explicit send stays hybrid', {}, async (h) => {
    const chat = h.mount().state
    await flush()
    await chat.chooseExample('Профилактика аскаридоза у свиней')
    assert.equal(chat.input.value, 'Профилактика аскаридоза у свиней')
    assert.equal(h.count('chat'), 0)
    chat.restoring.value = true
    await chat.chooseExample('Не должно изменить поле')
    assert.equal(chat.input.value, 'Профилактика аскаридоза у свиней')
    chat.restoring.value = false
    await chat.send()
    assert.equal(h.count('chat'), 1)
    assert.equal(h.requests('chat')[0].mode, 'hybrid')
  })

  await check('history filters trimmed case-insensitive titles and fallback without chat', {}, async (h) => {
    const conversations = [
      { id: 1, title: '  Аскаридоз свиней  ', message_count: 2 },
      { id: 2, title: '', message_count: 4 },
      { id: 3, title: 'Болезни птицы', message_count: 6 },
    ]
    const original = JSON.stringify(conversations)
    const historyPanel = h.mount('src/components/search/SearchHistory.vue', { conversations }).state
    historyPanel.filter.value = '  АСКАРИДОЗ  '
    assert.deepEqual(historyPanel.filteredConversations.value.map((c) => c.id), [1])
    historyPanel.filter.value = '  бЕсЕдА #2 '
    assert.deepEqual(historyPanel.filteredConversations.value.map((c) => c.id), [2])
    assert.equal(historyPanel.convTitle(conversations[1]), 'Беседа #2')
    historyPanel.filter.value = 'нет совпадений'
    assert.deepEqual(historyPanel.filteredConversations.value, [])
    historyPanel.filter.value = '   '
    assert.equal(historyPanel.filteredConversations.value.length, 3)
    assert.equal(JSON.stringify(conversations), original)
    assert.equal(h.count('chat'), 0)
  })

  await check('result links retain selected evidence without another search', {}, async (h) => {
    const chat = h.mount().state; await flush()
    const hit = { type: 'page', source_id: 7, page_index: 29, precise: true,
      evidence: 'Selected **passage** from reranking.', snippet: 'different snippet' }
    const link = chat.hitLink(hit)
    assert.deepEqual(link.query, { page: 29, quote: hit.evidence })
    assert.equal(h.router.resolve(link).query.quote, hit.evidence)
    assert.equal(h.count('chat'), 0)
    assert.deepEqual(chat.hitLink({ ...hit, precise: false }).query, { page: 29 })
  })

  const template = parse(read('src/views/ChatView.vue')).descriptor.template.content
  const historyTemplate = parse(read('src/components/search/SearchHistory.vue')).descriptor.template.content
  assert.match(template, /@submit.prevent="send"/)
  assert.match(template, /:disabled="loading \|\| restoring \|\| clearing"/)
  assert.match(template, /:disabled="loading \|\| restoring \|\| clearing \|\| !input.trim\(\)"/)
  for (const binding of [':conversations="conversations"', ':active-id="conversationId"',
    ':clearing="clearing"', ':pending-sends="pendingSends"', '@select="openConversation"',
    '@new="newChat"', '@clear="confirmClear = true"', '@choose="chooseExample"']) {
    assert.ok(template.includes(binding), `Missing search wiring: ${binding}`)
  }
  assert.match(historyTemplate, /:disabled="clearing"\s+@click="startNew"/)
  assert.match(historyTemplate, /:disabled="clearing \|\| pendingSends > 0"\s+@click="emit\('clear'\)"/)
  assert.match(historyTemplate, /:disabled="clearing"\s+@click="select\(c.id\)"/)
  console.log(`Passed ${passed} hybrid navigation regressions; real API calls: 0.`)
} finally {
  globalThis.fetch = originalFetch
}
