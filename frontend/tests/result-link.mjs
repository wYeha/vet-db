import assert from 'node:assert/strict'
import { createRouter, createMemoryHistory, parseQuery } from 'vue-router'
import { readerQuery, resultEvidence, routeEvidence } from '../src/utils/resultLink.js'

const hit = { page_index: 29, precise: true, evidence: 'Actual **selected** passage.', snippet: 'old snippet' }
assert.deepEqual(readerQuery(hit), { page: 29, quote: hit.evidence })
assert.equal(resultEvidence({ ...hit, precise: false }), '')
assert.equal(resultEvidence({ snippet: '…<mark>Длинный</mark> фрагмент &amp; второй…' }), 'Длинный фрагмент & второй')
assert.equal(resultEvidence({ snippet: '&lt;script&gt;literal text&lt;/script&gt;' }), '<script>literal text</script>')
assert.equal(resultEvidence({ snippet: 'tiny' }), '')
assert.equal(resultEvidence({ evidence: 'x'.repeat(3000) }).length, 2200)
assert.equal(routeEvidence(['first', 'second']), 'first')
assert.equal(routeEvidence({ bad: true }), '')
assert.equal(routeEvidence('x'.repeat(3000)).length, 2200)

const router = createRouter({ history: createMemoryHistory(), routes: [
  { path: '/source/:id', name: 'reader', component: {} },
] })
const evidence = 'Фрагмент & другие параметры? # <script>literal</script> + % 😀'
const resolved = router.resolve({ name: 'reader', params: { id: 7 }, query: readerQuery({ ...hit, evidence }) })
const restored = parseQuery(resolved.fullPath.slice(resolved.fullPath.indexOf('?') + 1))
assert.equal(restored.page, '29')
assert.equal(routeEvidence(restored.quote), evidence)
assert.equal(Object.keys(restored).length, 2)
console.log('Result link evidence, old history and URL round-trip assertions passed')
