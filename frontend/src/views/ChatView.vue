<script setup>
import { ref, watch, onMounted, onBeforeUnmount, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import { api } from '../api/client'
import ConfirmModal from '../components/ConfirmModal.vue'
import SearchHistory from '../components/search/SearchHistory.vue'
import SearchWelcome from '../components/search/SearchWelcome.vue'
import AppIcon from '../components/ui/AppIcon.vue'
import { readerQuery } from '../utils/resultLink'

// Обобщённый чат-компонент. Режим ретрива задаётся через prop `mode`
// (передаётся в /api/chat). Тексты интерфейса — через title/placeholder/emptyHint.
const props = defineProps({
  mode: { type: String, default: 'ontology' },
  title: { type: String, default: 'Ассистент поиска' },
  placeholder: { type: String, default: 'Что найти в базе знаний?' },
  emptyHint: {
    type: String,
    default: 'Опишите, что ищете — ассистент найдёт источник и страницу.',
  },
})

// messages: { role: 'user'|'assistant', text, hits?, error? }
const messages = ref([])
const input = ref('')
const inputEl = ref(null)
const historyOpen = ref(false)
async function chooseExample(query) {
  if (loading.value || restoring.value || clearing.value) return
  input.value = query
  await nextTick()
  inputEl.value?.focus()
}
const route = useRoute()

// Заполняем поле из ссылки; платный поиск запускает только отправка формы.
watch(
  [() => route.query.q, () => route.query.q_token],
  ([value]) => {
    const query = Array.isArray(value) ? value[0] : value
    input.value = typeof query === 'string' ? query : ''
  },
  { immediate: true },
)

const loading = ref(false)
const restoring = ref(true)
const clearing = ref(false)
// В том числе запросы, результат которых уже скрыт новым чатом/выбором беседы.
const pendingSends = ref(0)
// Новый чат/выбор беседы делают ответы предыдущего потока неактуальными.
let chatGeneration = 0
const llmConfigured = ref(true)
const feedEl = ref(null)

// История бесед
const CONV_KEY = 'vetai.chat.conversation_id'
const conversations = ref([])
const conversationId = ref(null)

function loadStoredId() {
  const raw = localStorage.getItem(CONV_KEY)
  const n = raw != null ? parseInt(raw, 10) : NaN
  conversationId.value = Number.isFinite(n) ? n : null
}

function setConversationId(id) {
  conversationId.value = id ?? null
  if (id) localStorage.setItem(CONV_KEY, String(id))
  else localStorage.removeItem(CONV_KEY)
}

async function refreshConversations(generation = chatGeneration) {
  try {
    const rows = await api.conversations({ limit: 50 })
    if (generation === chatGeneration) conversations.value = rows
  } catch (_) {
    if (generation === chatGeneration) conversations.value = []
  }
}

onMounted(async () => {
  const generation = chatGeneration
  try {
    const h = await api.health()
    llmConfigured.value = !!h.llm_configured
  } catch (_) {
    llmConfigured.value = false
  }
  if (generation !== chatGeneration) return
  loadStoredId()
  await refreshConversations(generation)
  if (generation !== chatGeneration) return
  if (conversationId.value) await openConversation(conversationId.value, false)
  else restoring.value = false
})

onBeforeUnmount(() => {
  ++chatGeneration
})

async function scrollDown() {
  await nextTick()
  if (feedEl.value) feedEl.value.scrollTop = feedEl.value.scrollHeight
}

// В историю для модели отдаём только текстовые реплики (без хитов/ошибок).
function buildHistory() {
  return messages.value
    .filter((m) => !m.error && m.text)
    .map((m) => ({ role: m.role, content: m.text }))
}

function mapMessages(rows) {
  return (rows || []).map((m) => {
    const storedHits = m.hits || []
    const hits = storedHits.filter((h) => h.type !== 'preparation')
    const removedOnly = storedHits.length > 0 && hits.length === 0
    return {
      role: m.role,
      text:
        m.content ||
        (removedOnly
          ? 'Результаты каталога препаратов больше недоступны.'
          : ''),
      hits,
    }
  })
}

async function openConversation(id, scroll = true) {
  if (clearing.value) return
  const generation = ++chatGeneration
  restoring.value = true
  loading.value = false
  messages.value = []
  try {
    const detail = await api.conversation(id)
    if (generation !== chatGeneration) return
    messages.value = mapMessages(detail.messages)
    setConversationId(detail.id)
    if (scroll) await scrollDown()
  } catch (_) {
    // беседа могла исчезнуть/ошибка сети — не роняем UI, начинаем новый чат
    if (generation === chatGeneration) newChat()
  } finally {
    if (generation === chatGeneration) restoring.value = false
  }
}

function newChat() {
  if (clearing.value) return
  ++chatGeneration
  restoring.value = false
  loading.value = false
  messages.value = []
  setConversationId(null)
}

async function send() {
  const text = input.value.trim()
  if (!text || loading.value || restoring.value || clearing.value) return
  const generation = ++chatGeneration
  const id = conversationId.value
  const history = buildHistory()
  messages.value.push({ role: 'user', text })
  input.value = ''
  loading.value = true
  pendingSends.value++
  try {
    await scrollDown()
    if (generation !== chatGeneration) return
    const res = await api.chat({
      message: text,
      history,
      conversation_id: id,
      mode: props.mode,
    })
    if (generation !== chatGeneration) return
    messages.value.push({
      role: 'assistant',
      text: res.answer || '',
      hits: res.hits || [],
      vectorFallback: (res.retrieval_warnings || []).some(
        (w) => w.startsWith('embedding_') || w.startsWith('vector_'),
      ),
      rerankFallback: (res.retrieval_warnings || []).some((w) =>
        w.startsWith('rerank_'),
      ),
      focusPartial: (res.retrieval_warnings || []).some((w) =>
        w.startsWith('query_'),
      ),
    })
    if (res.conversation_id) {
      setConversationId(res.conversation_id)
      await refreshConversations(generation)
    }
  } catch (e) {
    if (generation !== chatGeneration) return
    let msg = e.message || 'Ошибка запроса'
    if (e.status === 503)
      msg = 'Чат-ассистент пока не подключён (нет ключа модели).'
    else if (e.status === 429)
      msg = 'Суточный лимит ассистента исчерпан, попробуйте позже.'
    messages.value.push({ role: 'assistant', text: msg, error: true })
  } finally {
    pendingSends.value--
    if (generation === chatGeneration) {
      loading.value = false
      await scrollDown()
    }
  }
}

function hitLink(h) {
  if (h.type === 'page') {
    return {
      name: 'reader',
      params: { id: h.source_id },
      query: readerQuery(h),
    }
  }
  if (h.type === 'disease') return { name: 'disease', params: { id: h.ref_id } }
  return { name: 'home' }
}

function hitTitle(h) {
  if (h.type === 'page') {
    // Для онтологии h.title = название главы (или «о книге») — показываем его в
    // заголовке плашки: источник → глава · стр. N. Для контентных хитов title
    // пуст — плашка деградирует до «источник · стр. N».
    // Онтология, этап 2: precise === false — фрагмент в теле не найден, плашка
    // ведёт на старт главы (помечаем «(начало главы)»); precise === true —
    // страница-фрагмент внутри главы; undefined/null — прочие хиты, без пометки.
    const chap = h.title ? ` → ${h.title}` : ''
    const p = h.page_index != null ? ` · стр. ${h.page_index + 1}` : ''
    const start =
      h.precise === false && h.page_index != null ? ' (начало главы)' : ''
    // origin === 'fulltext' — запасной полнотекстовый путь (темы нет в онтологии)
    const ft = h.origin === 'fulltext' ? ' · вне онтологии' : ''
    return `${h.source_title || 'Источник'}${chap}${p}${start}${ft}`
  }
  return h.title || 'Без названия'
}

// Очистка истории (кнопка + модальное подтверждение)
const confirmClear = ref(false)
async function clearHistory() {
  // Не удаляем историю, пока предыдущая отправка ещё может записать ответ.
  if (clearing.value || pendingSends.value > 0) return
  newChat()
  conversations.value = []
  clearing.value = true
  const generation = chatGeneration
  try {
    await api.clearConversations()
  } catch (_) {
    // ошибка очистки не должна ронять UI
  }
  if (generation !== chatGeneration) return
  await refreshConversations(generation)
  if (generation === chatGeneration) clearing.value = false
}
const clearButtons = [
  { label: 'Отмена', variant: 'secondary' },
  { label: 'Очистить', variant: 'danger', onClick: clearHistory },
]
</script>

<template>
  <div class="search-workspace">
    <div class="search-workspace__center">
      <header class="search-workspace__header">
        <span class="search-workspace__title">
          <AppIcon name="spark" />
          {{ props.title }}
        </span>
        <button
          class="search-workspace__history-toggle"
          aria-label="История поиска"
          aria-controls="search-history"
          :aria-expanded="historyOpen"
          @click="historyOpen = true"
        >
          <AppIcon name="history" />
          История поиска
        </button>
      </header>
      <div v-if="!llmConfigured" class="state">
        Гибридный поиск появится после подключения ключа модели. Пока
        пользуйтесь
        <router-link :to="{ name: 'home' }">каталогом источников</router-link>
        .
      </div>
      <template v-else>
        <div
          ref="feedEl"
          class="search-feed"
          aria-live="polite"
          aria-label="Результаты поиска"
        >
          <p v-if="clearing" class="state">Очищаю историю…</p>
          <p v-else-if="restoring" class="state">Загружаю беседу…</p>
          <SearchWelcome
            v-else-if="!messages.length"
            :disabled="loading || restoring || clearing"
            @choose="chooseExample"
          />
          <div
            v-for="(m, i) in messages"
            :key="i"
            class="search-feed__message"
            :class="{
              'search-feed__message--user': m.role === 'user',
              'search-feed__message--error': m.error,
            }"
          >
            <div class="search-feed__bubble">
              <div v-if="m.text" class="search-feed__text">{{ m.text }}</div>
              <div
                v-if="m.rerankFallback"
                class="search-feed__text search-feed__warning"
              >
                Проверка релевантности недоступна. Показана исходная гибридная
                выдача без отсечения слабых результатов.
              </div>
              <div
                v-if="m.vectorFallback"
                class="search-feed__text search-feed__warning"
              >
                Векторное уточнение недоступно. Показаны результаты обычного
                поиска.
              </div>
              <div
                v-if="m.focusPartial"
                class="search-feed__text search-feed__warning"
              >
                В найденных фрагментах не подтверждены все условия запроса.
                Проверьте вид животного, тему и нужные сведения в источниках.
              </div>
              <div v-if="m.hits && m.hits.length" class="search-feed__hits">
                <div v-for="(h, j) in m.hits" :key="j" class="search-feed__hit">
                  <router-link :to="hitLink(h)">{{ hitTitle(h) }}</router-link>
                  <div
                    v-if="h.snippet"
                    class="snippet"
                    v-html="h.snippet"
                  ></div>
                </div>
              </div>
              <div
                v-else-if="m.role === 'assistant' && !m.text"
                class="search-feed__text muted"
              >
                Ничего не найдено — попробуйте переформулировать.
              </div>
            </div>
          </div>
          <div v-if="loading" class="search-feed__loading" role="status">
            Ищу в источниках…
          </div>
        </div>
        <form class="search-composer" @submit.prevent="send">
          <div class="search-composer__field">
            <AppIcon name="spark" />
            <input
              ref="inputEl"
              v-model="input"
              type="text"
              aria-label="Ваш вопрос"
              :placeholder="props.placeholder"
              :disabled="loading || restoring || clearing"
            />
            <button
              type="submit"
              class="search-composer__submit"
              aria-label="Отправить вопрос"
              :disabled="loading || restoring || clearing || !input.trim()"
            >
              <AppIcon name="arrow" />
            </button>
          </div>
          <p class="search-composer__note">
            Проверяйте найденные сведения в оригинальных источниках
          </p>
        </form>
      </template>
    </div>
    <SearchHistory
      :conversations="conversations"
      :active-id="conversationId"
      :clearing="clearing"
      :pending-sends="pendingSends"
      :open="historyOpen"
      @select="openConversation"
      @new="newChat"
      @clear="confirmClear = true"
      @close="historyOpen = false"
    />
    <ConfirmModal
      :open="confirmClear"
      title="Очистить историю?"
      message="Все сохранённые беседы будут удалены безвозвратно."
      :buttons="clearButtons"
      @close="confirmClear = false"
    />
  </div>
</template>
<style lang="scss" src="../styles/pages/search/index.scss"></style>
