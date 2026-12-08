<script setup>
import { ref, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import { useRoute } from 'vue-router'
import AppIcon from '../ui/AppIcon.vue'

const props = defineProps({
  query: { type: String, default: '' },
  open: { type: Boolean, default: false },
})
const emit = defineEmits(['update:query', 'submit', 'close'])
const route = useRoute()
const panel = ref(null)
let previousFocus
const links = [
  { to: '/hybrid', label: 'Поиск', icon: 'spark', names: ['hybrid'] },
  { to: '/', label: 'Источники', icon: 'book', names: ['home', 'reader'] },
  {
    to: '/diseases',
    label: 'Диагностика',
    icon: 'diagnosis',
    names: ['diseases', 'disease'],
  },
  {
    to: '/evaluations',
    label: 'Тестирование',
    icon: 'chart',
    names: ['evaluations'],
  },
  { to: '/api', label: 'API', icon: 'code', names: ['api'] },
]
function close() {
  emit('close')
}
function submit() {
  emit('submit')
  close()
}
function onResize() {
  const control = panel.value?.querySelector('.app-sidebar__close')
  // CSS determines whether this panel is an overlay or a static column.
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
    ...(panel.value?.querySelectorAll('a[href], button, input') || []),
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
      panel.value?.querySelector('.app-sidebar__close')?.focus()
    } else {
      document.removeEventListener('keydown', onKey)
      previousFocus?.focus()
    }
  },
)
watch(() => route.fullPath, close)
onMounted(() => window.addEventListener('resize', onResize))
onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKey)
  window.removeEventListener('resize', onResize)
})
</script>

<template>
  <button
    v-if="open"
    class="app-sidebar__backdrop"
    aria-label="Закрыть меню"
    tabindex="-1"
    @click="close"
  />
  <aside
    id="app-navigation"
    ref="panel"
    class="app-sidebar"
    :class="{ 'app-sidebar--open': open }"
    aria-label="Навигация VetAI"
  >
    <div class="app-sidebar__head">
      <router-link to="/hybrid" class="app-sidebar__brand" @click="close">
        <span class="app-sidebar__mark"><AppIcon name="spark" /></span>
        VetAI
        <span class="app-sidebar__brand-dot">.</span>
      </router-link>
      <button
        class="icon-btn app-sidebar__close"
        aria-label="Закрыть меню"
        @click="close"
      >
        <AppIcon name="close" />
      </button>
    </div>
    <div class="app-sidebar__caption">БАЗА ЗНАНИЙ</div>
    <nav class="app-sidebar__nav" aria-label="Основная навигация">
      <router-link
        v-for="link in links"
        :key="link.to"
        :to="link.to"
        class="app-sidebar__link"
        :class="{
          'app-sidebar__link--active': link.names.includes(route.name),
        }"
        :aria-current="link.names.includes(route.name) ? 'page' : undefined"
        @click="close"
      >
        <AppIcon :name="link.icon" />
        {{ link.label }}
      </router-link>
    </nav>
    <form
      class="app-sidebar__search"
      @submit.prevent="submit"
    >
      <label class="app-sidebar__search-label" for="global-query">
        НАЙТИ В ИСТОЧНИКАХ
      </label>
      <div class="app-sidebar__search-field">
        <AppIcon name="search" />
        <input
          id="global-query"
          :value="query"
          type="search"
          aria-label="Поиск по базе знаний"
          placeholder="Ваш вопрос…"
          @input="emit('update:query', $event.target.value)"
        />
      </div>
      <button
        class="btn btn--secondary app-sidebar__search-submit"
        type="submit"
      >
        Перейти к поиску
        <span aria-hidden="true">↗</span>
      </button>
    </form>
    <div class="app-sidebar__footer">
      <span class="app-sidebar__status" />
      Ветеринарные источники
      <p>Знания, на которые можно опереться.</p>
    </div>
  </aside>
</template>
