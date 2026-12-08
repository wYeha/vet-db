<script setup>
import { ref, computed, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import AppIcon from '../ui/AppIcon.vue'
const props = defineProps({
  conversations: { type: Array, default: () => [] },
  activeId: { type: Number, default: null },
  clearing: { type: Boolean, default: false },
  pendingSends: { type: Number, default: 0 },
  open: { type: Boolean, default: false },
})
const emit = defineEmits(['select', 'new', 'clear', 'close'])
const filter = ref('')
const panel = ref(null)
let previousFocus
function convTitle(c) {
  return (c.title && c.title.trim()) || `Беседа #${c.id}`
}
const filteredConversations = computed(() => {
  const query = filter.value.trim().toLocaleLowerCase('ru-RU')
  return props.conversations.filter((c) =>
    convTitle(c).toLocaleLowerCase('ru-RU').includes(query),
  )
})
function close() {
  emit('close')
}
function startNew() {
  if (props.clearing) return
  emit('new')
  close()
}
function select(id) {
  if (!props.clearing) {
    emit('select', id)
    close()
  }
}
function onResize() {
  const control = panel.value?.querySelector('.search-history__close')
  // The hidden close control marks the desktop layout without repeating breakpoints.
  if (props.open && control?.offsetParent === null) {
    document.removeEventListener('keydown', onKey)
    close()
  }
}
function onKey(e) {
  if (!props.open || document.querySelector('[aria-modal="true"]')) return
  if (e.key === 'Escape') close()
  if (e.key !== 'Tab') return
  const items = [
    ...(panel.value?.querySelectorAll('button:not(:disabled), input') || []),
  ].filter((el) => el.offsetParent !== null)
  const first = items[0],
    last = items.at(-1)
  if (e.shiftKey && document.activeElement === first) {
    e.preventDefault()
    last?.focus()
  } else if (!e.shiftKey && document.activeElement === last) {
    e.preventDefault()
    first?.focus()
  }
}
watch(
  () => props.open,
  async (open) => {
    if (open) {
      previousFocus = document.activeElement
      document.addEventListener('keydown', onKey)
      await nextTick()
      panel.value?.querySelector('.search-history__close')?.focus()
    } else {
      document.removeEventListener('keydown', onKey)
      previousFocus?.focus()
    }
  },
)
onMounted(() => window.addEventListener('resize', onResize))
onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKey)
  window.removeEventListener('resize', onResize)
})
</script>

<template>
  <button
    v-if="open"
    class="search-history__backdrop"
    tabindex="-1"
    aria-label="Закрыть историю"
    @click="close"
  />
  <aside
    id="search-history"
    ref="panel"
    class="search-history"
    :class="{ 'search-history--open': open }"
    aria-label="История поиска"
  >
    <div class="search-history__head">
      <h2>История поиска</h2>
      <button
        class="icon-btn"
        aria-label="Очистить историю"
        :disabled="clearing || pendingSends > 0"
        @click="emit('clear')"
      >
        <AppIcon name="eraser" />
      </button>
      <button
        class="icon-btn search-history__close"
        aria-label="Закрыть историю"
        @click="close"
      >
        <AppIcon name="close" />
      </button>
    </div>
    <div class="search-history__filter">
      <AppIcon name="search" />
      <input
        v-model="filter"
        aria-label="Поиск по истории"
        placeholder="Найти беседу…"
        type="search"
      />
    </div>
    <div class="search-history__list">
      <p v-if="!conversations.length" class="search-history__empty">
        Здесь появятся ваши поиски.
        <br />
        Начните с первого вопроса.
      </p>
      <p
        v-else-if="!filteredConversations.length"
        class="search-history__empty"
      >
        Совпадений не найдено
      </p>
      <button
        v-for="c in filteredConversations"
        :key="c.id"
        type="button"
        class="search-history__item"
        :class="{ 'search-history__item--active': c.id === activeId }"
        :aria-current="c.id === activeId ? 'true' : undefined"
        :disabled="clearing"
        @click="select(c.id)"
      >
        <AppIcon name="history" />
        <span class="search-history__item-copy">
          <span class="search-history__title">{{ convTitle(c) }}</span>
          <span class="search-history__meta">
            Сообщений: {{ c.message_count }}
          </span>
        </span>
      </button>
    </div>
    <button
      class="btn search-history__new"
      :disabled="clearing"
      @click="startNew"
    >
      <AppIcon name="plus" />
      Новый поиск
    </button>
  </aside>
</template>
