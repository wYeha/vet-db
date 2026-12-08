<script setup>
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import AppSidebar from './components/layout/AppSidebar.vue'
import AppIcon from './components/ui/AppIcon.vue'

const router = useRouter()
const q = ref('')
const menuOpen = ref(false)

function submitSearch() {
  const query = q.value.trim()
  if (!query) return
  // Меняем token, чтобы повтор того же запроса снова заполнил поле чата.
  const qToken = router.currentRoute.value.query.q_token === '1' ? '0' : '1'
  router.push({ name: 'hybrid', query: { q: query, q_token: qToken } })
}
</script>

<template>
  <a class="skip-link" href="#main-content">Перейти к содержимому</a>
  <div class="app-shell">
    <div class="app-shell__mobile-bar">
      <router-link to="/hybrid" class="app-shell__mobile-brand">
        VetAI.
      </router-link>
      <button
        class="icon-btn"
        aria-label="Открыть меню"
        aria-controls="app-navigation"
        :aria-expanded="menuOpen"
        @click="menuOpen = true"
      >
        <AppIcon name="menu" />
      </button>
    </div>
    <AppSidebar
      v-model:query="q"
      :open="menuOpen"
      @submit="submitSearch"
      @close="menuOpen = false"
    />
    <main id="main-content" class="app-shell__main" tabindex="-1">
      <router-view />
    </main>
  </div>
</template>
