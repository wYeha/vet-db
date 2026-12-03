<script setup>
import { ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { api } from '../api/client'
import TocTree from '../components/TocTree.vue'
import MarkdownView from '../components/MarkdownView.vue'

const props = defineProps({ id: { type: [String, Number], required: true } })
const route = useRoute()

const source = ref(null)
const toc = ref([])
const pageIndex = ref(0)
const markdown = ref('')
const pageSourceUrl = ref(null)
const pageSourceTitle = ref(null)
const numPages = ref(0)
const loading = ref(true)
const error = ref('')
let sourceRequest = 0
let pageRequest = 0

// поиск внутри книги (Ctrl+F)
const bookQuery = ref('')
const bookResults = ref([])
const searching = ref(false)
const highlight = ref('')

function queryPage() {
  const index = Number(route.query.page)
  return Number.isInteger(index) && index >= 0 ? index : 0
}

async function loadSource() {
  const request = ++sourceRequest
  const sourceId = props.id
  const isCurrent = () => request === sourceRequest && sourceId === props.id
  ++pageRequest
  loading.value = true
  error.value = ''
  try {
    const [s, t] = await Promise.all([api.source(sourceId), api.toc(sourceId)])
    if (!isCurrent()) return
    source.value = s
    toc.value = t
    numPages.value = s.num_pages || 0
    await loadPage(queryPage())
  } catch (e) {
    if (isCurrent()) error.value = e.message
  } finally {
    if (isCurrent()) loading.value = false
  }
}

async function loadPage(idx) {
  if (!Number.isInteger(idx) || idx < 0 || (numPages.value && idx >= numPages.value)) return
  const request = ++pageRequest
  const sourceId = props.id
  const sourceVersion = sourceRequest
  const isCurrent = () => request === pageRequest && sourceVersion === sourceRequest && sourceId === props.id
  error.value = ''
  pageSourceUrl.value = null
  pageSourceTitle.value = null
  try {
    const p = await api.page(sourceId, idx)
    if (!isCurrent()) return
    markdown.value = p.markdown
    // Only ordinary web links can be opened from imported page metadata.
    pageSourceUrl.value = /^https?:\/\//i.test(p.source_url || '') ? p.source_url : null
    pageSourceTitle.value = p.source_title || null
    pageIndex.value = p.page_index
    numPages.value = p.num_pages || numPages.value
  } catch (e) {
    if (isCurrent()) error.value = e.message
  }
}

async function runBookSearch() {
  const q = bookQuery.value.trim()
  if (!q) { bookResults.value = []; return }
  searching.value = true
  try {
    bookResults.value = await api.search({ q, scope: 'books', source_id: props.id, limit: 50 })
  } catch (e) {
    error.value = e.message
  } finally {
    searching.value = false
  }
}

function gotoHit(hit) {
  highlight.value = bookQuery.value.trim()
  loadPage(hit.page_index)
}

function goTocPage(idx) {
  highlight.value = ''
  loadPage(idx)
}

function prev() { highlight.value = ''; loadPage(pageIndex.value - 1) }
function next() { highlight.value = ''; loadPage(pageIndex.value + 1) }

function openPdf() {
  window.open(api.pdfUrl(props.id), '_blank')
}

watch([() => props.id, () => route.query.page], ([id], [previousId]) => {
  highlight.value = ''
  if (id !== previousId) return loadSource()
  return loadPage(queryPage())
}, { immediate: true })
</script>

<template>
  <div v-if="loading" class="state">Загрузка…</div>
  <div v-else-if="error" class="state">Ошибка: {{ error }}</div>
  <div v-else>
    <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:12px">
      <router-link to="/">← К источникам</router-link>
      <h1 style="margin:0;font-size:20px">{{ source.title }}</h1>
      <button v-if="source.has_pdf" class="btn secondary" @click="openPdf">Оригинал (PDF)</button>
      <a v-else-if="source.source_url" :href="source.source_url" target="_blank" class="btn secondary">Источник</a>
    </div>

    <div class="reader">
      <div>
        <div class="in-book-search">
          <input
            v-model="bookQuery"
            placeholder="Поиск внутри книги (Ctrl+F)…"
            @keyup.enter="runBookSearch"
          />
          <button class="btn" @click="runBookSearch">↵</button>
        </div>
        <div v-if="searching" class="muted">Ищу…</div>
        <div v-else-if="bookResults.length" class="panel results-list">
          <div class="muted" style="margin-bottom:4px">Найдено: {{ bookResults.length }}</div>
          <div
            v-for="(h, i) in bookResults"
            :key="i"
            class="result-line"
            @click="gotoHit(h)"
          >
            стр. {{ h.page_index + 1 }} <span class="snippet" v-html="h.snippet"></span>
          </div>
        </div>
        <TocTree :items="toc" :active-index="pageIndex" @go="goTocPage" />
      </div>

      <div>
        <div class="pager">
          <button class="btn secondary" :disabled="pageIndex <= 0" @click="prev">‹ Назад</button>
          <span>стр.
            <input
              type="number"
              :value="pageIndex + 1"
              min="1"
              :max="numPages"
              @change="(e) => { highlight=''; loadPage(Number(e.target.value) - 1) }"
            /> / {{ numPages }}
          </span>
          <button class="btn secondary" :disabled="pageIndex >= numPages - 1" @click="next">Вперёд ›</button>
        </div>
        <p v-if="pageSourceUrl">
          <a :href="pageSourceUrl" target="_blank" rel="noopener noreferrer">Оригинал статьи<span v-if="pageSourceTitle">: {{ pageSourceTitle }}</span> ↗</a>
        </p>
        <MarkdownView :source="markdown" :source-id="props.id" :highlight="highlight" />
      </div>
    </div>
  </div>
</template>
