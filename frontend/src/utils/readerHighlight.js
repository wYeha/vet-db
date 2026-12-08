import MarkdownIt from 'markdown-it'

// Limits apply even to evidence supplied by an untrusted hash URL.
export const MAX_EVIDENCE_LENGTH = 2200
const MAX_TEXT = 1_000_000
const MAX_NODES = 20000
const MAX_MATCHES = 500
const blocks = /^(ADDRESS|ARTICLE|ASIDE|BLOCKQUOTE|BR|DIV|DL|DT|DD|H[1-6]|HR|LI|OL|P|PRE|SECTION|TABLE|TBODY|THEAD|TR|TD|TH|UL)$/
const excluded = /^(SCRIPT|STYLE|IMG|NOSCRIPT|TEMPLATE)$/
const contextMarkdown = new MarkdownIt({ html: false, linkify: true, breaks: false })

// Keep offsets into the original source while applying the passage producer's
// image/reference removal. Nothing removed here becomes a highlight candidate.
function sourceIndex(source) {
  const removed = []
  const referenceRanges = []
  for (const match of source.matchAll(/!\[[^\]]*\]\([^)]*\)/g)) removed.push([match.index, match.index + match[0].length])
  const references = /^[ \t]*#{1,6}[ \t]*(?:литература|список литературы|references|bibliography)(?=[^\p{L}\p{N}_]|$)[^\n]*(?:\n|$).*?(?=^[ \t]*#{1,6}[ \t]+|(?![\s\S]))/gimsu
  for (const match of source.matchAll(references)) {
    const range = [match.index, match.index + match[0].length]
    removed.push(range)
    referenceRanges.push(range)
  }
  removed.sort((a, b) => a[0] - b[0])
  let text = ''
  const offsets = []
  let excludedIndex = 0
  for (let offset = 0; offset < source.length;) {
    while (excludedIndex < removed.length && removed[excludedIndex][1] <= offset) excludedIndex++
    const range = removed[excludedIndex]
    if (range && offset >= range[0]) {
      if (!text.endsWith(' ')) { text += ' '; offsets.push([offset, range[1]]) }
      offset = range[1]
      continue
    }
    const char = String.fromCodePoint(source.codePointAt(offset))
    for (const normalized of char.normalize('NFD').toLowerCase()) {
      const value = /\s/u.test(normalized) ? ' ' : normalized
      if (value === ' ' && text.endsWith(' ')) continue
      text += value
      for (let i = 0; i < value.length; i++) offsets.push([offset, offset + char.length])
    }
    offset += char.length
  }
  return { text, offsets, referenceRanges }
}

function renderedText(document, html) {
  const template = document.createElement('template')
  template.innerHTML = html
  return indexText(template.content).text.trim()
}

function contextRanges(root, source, parts, pageText, markdown) {
  if (!source || source.length > MAX_TEXT) return []
  const indexed = sourceIndex(source)
  const windows = []
  for (const part of parts) {
    const needle = normalizeText(part)
    if (!needle) continue
    let start = 0
    while ((start = indexed.text.indexOf(needle, start)) !== -1) {
      if (windows.length >= MAX_MATCHES) return []
      windows.push([indexed.offsets[start][0], indexed.offsets[start + needle.length - 1][1]])
      start += needle.length
    }
  }
  if (!windows.length) return []
  const lines = [0]
  for (let i = 0; i < source.length; i++) if (source[i] === '\n') lines.push(i + 1)
  lines.push(source.length)
  const ranges = []
  let pageCursor = 0
  let rowMap = null
  for (const token of markdown.parse(source, {})) {
    if (token.type === 'tr_open') rowMap = token.map
    if (token.type === 'tr_close') rowMap = null
    const map = token.map || rowMap
    if (token.type !== 'inline' || !map) continue
    const visible = renderedText(root.ownerDocument, markdown.renderer.renderInline(token.children, markdown.options, {}))
    if (!visible) continue
    const visibleStart = pageText.indexOf(visible, pageCursor)
    if (visibleStart < 0) continue
    pageCursor = visibleStart + visible.length
    const blockStart = lines[map[0]]
    if (!windows.some(([start, end]) => blockStart < end && lines[map[1]] > start)) continue
    if (indexed.referenceRanges.some(([start, end]) => blockStart < end && lines[map[1]] > start)) continue
    const rawBlock = sourceIndex(source.slice(blockStart, lines[map[1]]))
    const inline = sourceIndex(token.content)
    const rawStart = rawBlock.text.indexOf(inline.text.trim())
    if (rawStart < 0) continue
    // Ambiguous repeated cells/inline contents have no trustworthy raw location.
    if (rawBlock.text.indexOf(inline.text.trim(), rawStart + 1) !== -1) continue
    const rawEnd = rawStart + inline.text.trim().length
    const first = rawBlock.offsets[rawStart]?.[0] + blockStart
    const last = rawBlock.offsets[rawEnd - 1]?.[1] + blockStart
    if (windows.some(([start, end]) => first >= start && last <= end)) {
      ranges.push([visibleStart, visibleStart + visible.length])
      continue
    }
    // At cropped edges, only literal text/code tokens from the FULL parse are
    // eligible. Require a unique raw occurrence, then intersect its source span
    // with the proven quote window. Never strip unmatched Markdown heuristically.
    let childCursor = 0
    for (const child of token.children) {
      if (!['text', 'code_inline'].includes(child.type)) continue
      const content = normalizeText(child.content)
      if (!content) continue
      const visibleChild = visible.indexOf(content, childCursor)
      if (visibleChild < 0) continue
      childCursor = visibleChild + content.length
      const rawChild = rawBlock.text.indexOf(content, rawStart)
      const duplicate = rawBlock.text.indexOf(content, rawChild + 1)
      if (rawChild < rawStart || rawChild + content.length > rawEnd ||
          (duplicate !== -1 && duplicate < rawEnd)) continue
      const inlineChild = inline.text.indexOf(content)
      if (inlineChild < 0 || inline.text.indexOf(content, inlineChild + 1) !== -1) continue
      // Verify this raw occurrence produces visible text in the full inline
      // context, rather than finding the same letters in a URL or attribute.
      const marker = 'readerhighlightprovenance9f27'
      if (token.content.toLowerCase().includes(marker)) continue
      const probe = token.content.slice(0, inline.offsets[inlineChild][0]) + marker +
        token.content.slice(inline.offsets[inlineChild + content.length - 1][1])
      const probeText = renderedText(root.ownerDocument, markdown.renderInline(probe))
      if (!probeText.includes(marker)) continue
      for (const [start, end] of windows) {
        let a = 0
        let b = content.length
        while (a < b && rawBlock.offsets[rawChild + a][0] + blockStart < start) a++
        while (b > a && rawBlock.offsets[rawChild + b - 1][1] + blockStart > end) b--
        // Avoid partial words at a cropped boundary.
        if (a > 0) while (a < b && !/\s/u.test(content[a - 1])) a++
        if (b < content.length) while (b > a && !/\s/u.test(content[b])) b--
        const selected = content.slice(a, b).trim()
        if (selected.length < 32 || (selected.match(/[\p{L}\p{N}]+/gu) || []).length < 4) continue
        const trim = content.slice(a, b).indexOf(selected)
        ranges.push([visibleStart + visibleChild + a + trim, visibleStart + visibleChild + a + trim + selected.length])
        if (ranges.length > MAX_MATCHES) return []
      }
    }
  }
  return ranges
}

// NFD handles composed/decomposed Unicode without losing UTF-16 DOM offsets.
export function normalizeText(value) {
  return value.normalize('NFD').toLowerCase().replace(/\s+/gu, ' ').trim()
}

function indexText(root) {
  let text = ''
  const positions = []
  let nodes = 0
  function append(value, node, offset, end) {
    if (text.length + value.length > MAX_TEXT) throw new RangeError('Highlight text limit')
    for (const char of value.normalize('NFD').toLowerCase()) {
      const normalized = /\s/u.test(char) ? ' ' : char
      if (normalized === ' ' && text.endsWith(' ')) continue
      text += normalized
      for (let i = 0; i < normalized.length; i++) positions.push(node ? { node, offset, end } : null)
    }
  }
  function visit(node) {
    if (++nodes > MAX_NODES || text.length > MAX_TEXT) throw new RangeError('Highlight document limit')
    if (node.nodeType === 3) {
      let offset = 0
      for (const char of node.data) {
        append(char, node, offset, offset + char.length)
        offset += char.length
      }
    } else if (node.nodeType === 1 || node === root) {
      if (excluded.test(node.nodeName)) { append(' ', null); return }
      const boundary = blocks.test(node.nodeName)
      if (boundary) append(' ', null)
      for (const child of node.childNodes) visit(child)
      if (boundary) append(' ', null)
    }
  }
  visit(root)
  return { text, positions }
}

/** Exact rendered text, or conservative spans within a proven raw quote window.
 * No word-search or approximate fallback. `count` counts matched ranges, not
 * individual mark elements (an inline-spanning match may create several marks).
 */
export function highlightReader(root, { evidence = '', highlight = '', renderEvidence, source = '', markdown = contextMarkdown }) {
  const empty = { matched: false, count: 0, method: 'none' }
  const hasEvidence = Boolean(evidence.trim())
  if ((hasEvidence ? evidence : highlight).length > MAX_EVIDENCE_LENGTH) return empty
  let needles
  try {
    if (hasEvidence) {
      const parts = evidence.split(' [...] ')
      if (parts.length > 3) return empty
      needles = parts.map(part => renderedText(root.ownerDocument, renderEvidence(part)))
    } else {
      needles = [normalizeText(highlight)]
    }
    needles = [...new Set(needles.filter(part => part.length >= 2))]
    if (!needles.length) return empty
    const { text, positions } = indexText(root)
    const ranges = []
    const unmatched = []
    for (const needle of needles) {
      const before = ranges.length
      let start = 0
      while ((start = text.indexOf(needle, start)) !== -1) {
        if (ranges.length >= MAX_MATCHES) return empty
        ranges.push([start, start + needle.length])
        start += needle.length
      }
      if (ranges.length === before) unmatched.push(needle)
    }
    let usedContext = false
    if (hasEvidence && unmatched.length) {
      const parts = evidence.split(' [...] ').filter(part => unmatched.includes(renderedText(root.ownerDocument, renderEvidence(part))))
      const contextual = contextRanges(root, source, parts, text, markdown)
      if (ranges.length + contextual.length > MAX_MATCHES) return empty
      usedContext = contextual.length > 0
      ranges.push(...contextual)
    }
    const byNode = new Map()
    for (const [start, end] of ranges) {
      for (let i = start; i < end; i++) {
        const pos = positions[i]
        if (!pos) continue
        if (!byNode.has(pos.node)) byNode.set(pos.node, [])
        byNode.get(pos.node).push([pos.offset, pos.end])
      }
    }
    for (const [node, spans] of byNode) {
      spans.sort((a, b) => a[0] - b[0])
      const merged = []
      for (const span of spans) {
        const last = merged.at(-1)
        if (last && span[0] <= last[1]) last[1] = Math.max(last[1], span[1])
        else merged.push([...span])
      }
      for (const [start, end] of merged.reverse()) {
        const selected = node.splitText(start)
        selected.splitText(end - start)
        const mark = root.ownerDocument.createElement('mark')
        mark.setAttribute('data-search-highlight', '')
        selected.replaceWith(mark)
        mark.append(selected)
      }
    }
    return { matched: ranges.length > 0, count: ranges.length, method: !ranges.length ? 'none' : usedContext ? 'exact-source-window' : hasEvidence ? 'exact-rendered-evidence' : 'exact-book-term' }
  } catch (error) {
    if (error instanceof RangeError) return empty
    throw error
  }
}
