<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api/client'

const q = ref('')
const sourceId = ref('')
const sources = ref([])
const hits = ref([])
const loading = ref(false)
const checking = ref(true)
const ready = ref(false)
const searched = ref(false)
const partial = ref(false)
const error = ref('')
const unavailable = ref('')
let requestId = 0
let disposed = false
const canSubmit = computed(() => ready.value && !checking.value && !loading.value && !!q.value.trim())

async function checkStatus() {
  checking.value = true
  try {
    const health = await api.health()
    if (disposed) return
    ready.value = !!(health.vector_enabled && health.vector_configured && health.vector_index_ready)
    unavailable.value = ready.value ? '' : 'Поиск отключён или индекс и embedding API ещё не настроены.'
  } catch (_) {
    if (!disposed) {
      ready.value = false
      unavailable.value = 'Не удалось проверить готовность поиска.'
    }
  } finally {
    if (!disposed) checking.value = false
  }
}

onMounted(() => {
  checkStatus()
  api.sources().then((data) => { if (!disposed) sources.value = data }).catch(() => {})
})
onUnmounted(() => { disposed = true; requestId++ })

async function run() {
  if (!canSubmit.value) return
  const id = ++requestId
  loading.value = true
  error.value = ''
  hits.value = []
  partial.value = false
  searched.value = true
  try {
    const result = await api.vectorSearch({ q: q.value.trim(), limit: 20, source_id: sourceId.value ? Number(sourceId.value) : undefined })
    if (id !== requestId) return
    hits.value = result.hits
    partial.value = !!(result.partial_coverage || result.degraded)
  } catch (e) {
    if (id !== requestId) return
    error.value = e.status === 429 ? 'Достигнут лимит бюджета или запросов. Попробуйте позже.'
      : e.status === 503 ? 'Векторный поиск пока недоступен: проверьте готовность индекса и настройки.'
        : e.status === 502 ? 'Embedding API временно недоступен или вернул несовместимый ответ.'
          : e.status === 422 ? 'Проверьте запрос: до 2000 символов и 8192 байт UTF-8.'
            : 'Не удалось выполнить поиск. Попробуйте ещё раз.'
    if (e.status === 503) ready.value = false
  } finally {
    if (id === requestId) loading.value = false
  }
}

// Backend uses html.escape. Render decoded characters only through Vue text nodes.
function plainSnippet(value) {
  return String(value || '').replace(/&(amp|lt|gt|quot|#x27);/g, (entity) => ({
    '&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"', '&#x27;': "'",
  })[entity])
}
</script>

<template>
  <div class="vector">
    <h1>Векторный поиск</h1>
    <p class="muted">Поиск фрагментов книг и статей по смыслу. Результаты — ссылки на источники.</p>
    <form class="filters" @submit.prevent="run">
      <input v-model="q" aria-label="Поисковый запрос" placeholder="Что найти?" maxlength="2000" :disabled="loading" />
      <select v-model="sourceId" aria-label="Источник" :disabled="loading">
        <option value="">Все источники</option>
        <option v-for="source in sources" :key="source.id" :value="source.id">{{ source.title }}</option>
      </select>
      <button class="btn" type="submit" :disabled="!canSubmit">{{ loading ? 'Ищу…' : 'Найти' }}</button>
    </form>
    <div v-if="checking" class="state" role="status">Проверяю готовность…</div>
    <div v-else-if="!ready" class="state" role="status">
      {{ unavailable || 'Поиск временно недоступен.' }}
      <button type="button" class="btn" :disabled="loading" @click="checkStatus">Проверить готовность</button>
    </div>
    <div v-if="loading" class="state" role="status" aria-live="polite">Ищу фрагменты…</div>
    <div v-if="error" class="state" role="alert">{{ error }}</div>
    <p v-if="partial" class="state">Частичное покрытие: в поиск включены только проверенные привязки к страницам.</p>
    <div v-if="searched && !loading && !error && !hits.length" class="state">Ничего не найдено.</div>
    <div v-if="!loading && hits.length" class="panel">
      <article v-for="hit in hits" :key="hit.chunk_id" class="hit">
        <router-link :to="{ name: 'reader', params: { id: hit.source_id }, query: { page: hit.page_index } }">
          {{ hit.source_title }} → стр. {{ hit.page_index + 1 }}
        </router-link>
        <p class="snippet">{{ plainSnippet(hit.snippet) }}</p>
        <small class="muted">Страница источника · сходство {{ hit.cosine_score.toFixed(3) }}</small>
      </article>
    </div>
    <p class="muted"><router-link :to="{ name: 'search' }">Полнотекстовый поиск</router-link></p>
  </div>
</template>

<style scoped>
.filters input { min-width: min(320px, 100%); flex: 1; }
.snippet { white-space: pre-wrap; overflow-wrap: anywhere; }
button:disabled { cursor: default; opacity: .55; }
</style>
