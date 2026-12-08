<script setup>
import { computed, ref, watch, nextTick, onBeforeUnmount } from 'vue'
import MarkdownIt from 'markdown-it'
import { highlightReader } from '../utils/readerHighlight.js'

const props = defineProps({
  source: { type: String, default: '' },
  sourceId: { type: [String, Number], default: null },
  // подсветка терма на клиенте (для перехода из поиска внутри книги)
  highlight: { type: String, default: '' },
  evidence: { type: String, default: '' },
})
const emit = defineEmits(['evidence-match'])
const root = ref(null)
let revision = 0
let disposed = false
onBeforeUnmount(() => { disposed = true; revision++ })

const md = new MarkdownIt({ html: false, linkify: true, breaks: false })
const renderImage = md.renderer.rules.image

md.renderer.rules.image = (tokens, idx, options, env, self) => {
  const token = tokens[idx]
  let filename
  try {
    filename = decodeURIComponent(token.attrGet('src') || '')
  } catch {
    return md.utils.escapeHtml(token.content)
  }
  if (filename.startsWith('../images/')) filename = filename.slice('../images/'.length)
  // Только два известных локальных формата. Удалённые и SVG images не загружаем.
  if (!/^[1-9]\d*$/.test(String(props.sourceId)) || filename.startsWith('.') ||
      /[\x00-\x1f\x7f/\\:%?#]/.test(filename) || !/\.(jpe?g|png|gif|webp)$/i.test(filename)) {
    return md.utils.escapeHtml(token.content)
  }
  token.attrSet('src', `/api/sources/${props.sourceId}/image?filename=${encodeURIComponent(filename)}`)
  return renderImage(tokens, idx, options, env, self)
}

const rendered = computed(() => md.render(props.source || ''))
watch([rendered, () => props.evidence, () => props.highlight], async () => {
  const current = ++revision
  await nextTick()
  if (disposed || current !== revision || !root.value) return
  // Reset old marks even when only evidence changed and v-html did not rerender.
  root.value.innerHTML = rendered.value
  const result = highlightReader(root.value, {
    evidence: props.evidence,
    source: props.source,
    markdown: md,
    highlight: props.highlight,
    renderEvidence: text => md.render(text),
  })
  emit('evidence-match', result.matched, result.count)
  await nextTick()
  if (disposed || current !== revision) return
  root.value?.querySelector('mark[data-search-highlight]')?.scrollIntoView?.({ block: 'center' })
}, { immediate: true, flush: 'post' })
</script>

<template>
  <div ref="root" class="markdown" v-html="rendered"></div>
</template>
