<script setup>
import PageHeader from '../components/ui/PageHeader.vue'
import AppIcon from '../components/ui/AppIcon.vue'
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api/client'
import TocTree from '../components/TocTree.vue'
import MarkdownView from '../components/MarkdownView.vue'
import { routeEvidence } from '../utils/resultLink'

const props = defineProps({ id: { type: [String, Number], required: true } })
const route = useRoute()
const router = useRouter()

const source = ref(null)
const toc = ref([])
const pageIndex = ref(0)
const markdown = ref('')
const pageSourceUrl = ref(null)
const pageSourceTitle = ref(null)
const numPages = ref(0)
const loading = ref(true)
const pageLoading = ref(false)
const error = ref('')
let sourceRequest = 0
let pageRequest = 0

// поиск внутри книги
const bookQuery = ref('')
const bookResults = ref([])
const searching = ref(false)
const highlight = ref('')
const evidence = ref('')
const evidenceMatch = ref(null)

function clearHighlight() {
  highlight.value = ''
  evidence.value = ''
  evidenceMatch.value = null
}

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
  markdown.value = ''
  pageLoading.value = false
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
  // Every route change invalidates an in-flight page, including invalid URLs.
  const request = ++pageRequest
  markdown.value = ''
  evidenceMatch.value = null
  pageSourceUrl.value = null
  pageSourceTitle.value = null
  if (
    !Number.isInteger(idx) ||
    idx < 0 ||
    (numPages.value && idx >= numPages.value)
  ) {
    pageLoading.value = false
    error.value = 'Такой страницы нет в источнике. Проверьте номер в ссылке.'
    return
  }
  const sourceId = props.id
  const sourceVersion = sourceRequest
  const isCurrent = () =>
    request === pageRequest &&
    sourceVersion === sourceRequest &&
    sourceId === props.id
  error.value = ''
  pageLoading.value = true
  try {
    const p = await api.page(sourceId, idx)
    if (!isCurrent()) return
    markdown.value = p.markdown
    // Only ordinary web links can be opened from imported page metadata.
    pageSourceUrl.value = /^https?:\/\//i.test(p.source_url || '')
      ? p.source_url
      : null
    pageSourceTitle.value = p.source_title || null
    pageIndex.value = p.page_index
    numPages.value = p.num_pages || numPages.value
  } catch (e) {
    if (isCurrent()) error.value = e.message
  } finally {
    if (isCurrent()) pageLoading.value = false
  }
}

async function runBookSearch() {
  const q = bookQuery.value.trim()
  if (!q) {
    bookResults.value = []
    return
  }
  searching.value = true
  try {
    bookResults.value = await api.search({
      q,
      scope: 'books',
      source_id: props.id,
      limit: 50,
    })
  } catch (e) {
    error.value = e.message
  } finally {
    searching.value = false
  }
}

function gotoHit(hit) {
  navigatePage(hit.page_index, bookQuery.value.trim())
}

function goTocPage(idx) {
  navigatePage(idx)
}

function prev() {
  navigatePage(pageIndex.value - 1)
}
function next() {
  navigatePage(pageIndex.value + 1)
}

function navigatePage(idx, term = '') {
  if (!Number.isInteger(idx) || idx < 0 || (numPages.value && idx >= numPages.value)) return
  router.push({ name: 'reader', params: { id: props.id },
    query: { page: idx, ...(term ? { find: term.slice(0, 2200) } : {}) } })
}

function updateEvidenceMatch(matched) {
  if (!pageLoading.value) evidenceMatch.value = Boolean(matched)
}

function openPdf() {
  window.open(api.pdfUrl(props.id), '_blank')
}

watch(
  [() => props.id, () => route.query.page, () => route.query.quote, () => route.query.find],
  ([id, page], [previousId, previousPage]) => {
    clearHighlight()
    evidence.value = routeEvidence(route.query.quote)
    if (!evidence.value) highlight.value = routeEvidence(route.query.find)
    if (id !== previousId) return loadSource()
    if (page === previousPage) return
    return loadPage(queryPage())
  },
  { immediate: true },
)
</script>

<template>
  <div class="page reader-page">
    <div v-if="loading" class="state" role="status">Загрузка…</div>
    <div v-else-if="error" class="state error" role="alert">
      Ошибка: {{ error }}
    </div>
    <template v-else>
      <router-link to="/" class="reader-page__back">← К источникам</router-link>
      <PageHeader :title="source.title">
        <template #actions>
          <button
            v-if="source.has_pdf"
            class="btn btn--secondary"
            @click="openPdf"
          >
            Оригинал (PDF) ↗
          </button>
          <a
            v-else-if="source.source_url"
            :href="source.source_url"
            target="_blank"
            rel="noopener noreferrer"
            class="btn btn--secondary"
          >
            Источник ↗
          </a>
        </template>
      </PageHeader>
      <div class="reader-page__layout">
        <aside class="reader-page__sidebar" aria-label="Поиск и оглавление">
          <form class="reader-page__search" @submit.prevent="runBookSearch">
            <input
              v-model="bookQuery"
              class="field"
              aria-label="Поиск внутри книги"
              placeholder="Поиск внутри книги…"
            />
            <button class="icon-btn" type="submit" aria-label="Найти в книге">
              <AppIcon name="search" />
            </button>
          </form>
          <div v-if="searching" class="state" role="status">Ищу…</div>
          <div v-else-if="bookResults.length" class="reader-page__results">
            <p class="reader-page__result-count">
              Найдено: {{ bookResults.length }}
            </p>
            <button
              v-for="(h, i) in bookResults"
              :key="i"
              class="reader-page__result"
              @click="gotoHit(h)"
            >
              <strong>Стр. {{ h.page_index + 1 }}</strong>
              <span class="snippet" v-html="h.snippet"></span>
            </button>
          </div>
          <TocTree
            class="reader-page__toc-desktop"
            :items="toc"
            :active-index="pageIndex"
            @go="goTocPage"
          />
          <details class="reader-page__toc">
            <summary>Оглавление</summary>
            <TocTree :items="toc" :active-index="pageIndex" @go="goTocPage" />
          </details>
        </aside>
        <div class="reader-page__content">
          <div class="reader-page__pager">
            <button
              class="btn btn--secondary"
              :disabled="pageIndex <= 0"
              @click="prev"
            >
              ‹ Назад
            </button>
            <label>
              Стр.
              <input
                class="field"
                type="number"
                aria-label="Номер страницы"
                :value="pageIndex + 1"
                min="1"
                :max="numPages"
                @change="
                  (e) => {
                    navigatePage(Number(e.target.value) - 1)
                  }
                "
              />
              / {{ numPages }}
            </label>
            <button
              class="btn btn--secondary"
              :disabled="pageIndex >= numPages - 1"
              @click="next"
            >
              Вперёд ›
            </button>
          </div>
          <p v-if="pageSourceUrl" class="reader-page__source">
            <a :href="pageSourceUrl" target="_blank" rel="noopener noreferrer">
              Оригинал статьи
              <span v-if="pageSourceTitle">: {{ pageSourceTitle }}</span>
              ↗
            </a>
          </p>
          <p v-if="evidence" class="reader-page__evidence" role="status">
            {{ pageLoading || evidenceMatch === null ? 'Ищу фрагмент на странице…'
              : evidenceMatch ? 'Совпадающий текст из результата поиска выделен на странице.'
              : 'Не удалось точно сопоставить фрагмент с текстом страницы. Выделение не применено.' }}
          </p>
          <MarkdownView
            :source="markdown"
            :source-id="props.id"
            :highlight="highlight"
            :evidence="evidence"
            @evidence-match="updateEvidenceMatch"
          />
        </div>
      </div>
    </template>
  </div>
</template>
<style lang="scss" src="../styles/pages/reader/index.scss"></style>
