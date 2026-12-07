<script setup>
import { ref } from 'vue'
import { useRouter } from 'vue-router'

const router = useRouter()
const q = ref('')

function submitSearch() {
  const query = q.value.trim()
  if (!query) return
  // Меняем token, чтобы повтор того же запроса снова заполнил поле чата.
  const qToken = router.currentRoute.value.query.q_token === '1' ? '0' : '1'
  router.push({ name: 'hybrid', query: { q: query, q_token: qToken } })
}
</script>

<template>
  <div class="app">
    <header class="topbar">
      <router-link to="/" class="brand">VetAI · База знаний</router-link>
      <nav class="nav">
        <router-link to="/">Источники</router-link>
        <router-link to="/diseases">Диагностика</router-link>
        <router-link to="/hybrid">Гибрид</router-link>
        <router-link to="/evaluations">Тестирование</router-link>
        <router-link to="/api">API</router-link>
      </nav>
      <form class="global-search" @submit.prevent="submitSearch">
        <input v-model="q" type="search" placeholder="Глобальный поиск…" />
        <button type="submit">Найти</button>
      </form>
    </header>
    <main class="content">
      <router-view />
    </main>
  </div>
</template>

<style scoped>
.nav { flex-wrap: wrap; }
</style>
