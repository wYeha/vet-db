<script setup>
import { computed } from 'vue'
import MarkdownIt from 'markdown-it'

const props = defineProps({
  source: { type: String, default: '' },
  sourceId: { type: [String, Number], default: null },
  // подсветка терма на клиенте (для перехода из поиска внутри книги)
  highlight: { type: String, default: '' },
})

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

function escapeRe(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

const rendered = computed(() => {
  let html = md.render(props.source || '')
  const term = (props.highlight || '').trim()
  if (term.length >= 2) {
    // подсветка только в текстовых узлах (грубо: вне тегов)
    const re = new RegExp(`(${escapeRe(term)})`, 'gi')
    html = html.replace(/>([^<]+)</g, (m, text) => '>' + text.replace(re, '<mark>$1</mark>') + '<')
  }
  return html
})
</script>

<template>
  <div class="markdown" v-html="rendered"></div>
</template>
