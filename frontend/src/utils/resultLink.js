import MarkdownIt from 'markdown-it'

const markdown = new MarkdownIt({ html: false })
const MAX_EVIDENCE = 2200

export function resultEvidence(hit) {
  if (hit.precise === false) return ''
  if (typeof hit.evidence === 'string' && hit.evidence.trim()) {
    return hit.evidence.trim().slice(0, MAX_EVIDENCE)
  }
  // Old history only retains the displayed, escaped snippet. Do not execute it
  // or replace it with a new inference about what the question meant.
  const snippet = typeof hit.snippet === 'string' ? hit.snippet.slice(0, 10000) : ''
  const plain = markdown.utils.unescapeAll(snippet.replace(/<[^>]*>/g, ''))
  return plain.split(/…|\.{3}/).map((part) => part.trim())
    .filter((part) => part.length >= 12).slice(0, 3).join(' [...] ').slice(0, MAX_EVIDENCE)
}

export function readerQuery(hit) {
  const quote = resultEvidence(hit)
  return { page: hit.page_index, ...(quote ? { quote } : {}) }
}

export function routeEvidence(value) {
  const quote = Array.isArray(value) ? value[0] : value
  return typeof quote === 'string' ? quote.slice(0, MAX_EVIDENCE).trim() : ''
}
