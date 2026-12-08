<script setup>
import PageHeader from '../components/ui/PageHeader.vue'
import AppIcon from '../components/ui/AppIcon.vue'
import { ref, onMounted } from 'vue'
import { api } from '../api/client'

const sources = ref([])
const loading = ref(true)
const error = ref('')
const q = ref('')

async function load() {
  loading.value = true
  error.value = ''
  try {
    sources.value = await api.sources({ q: q.value.trim() })
  } catch (e) {
    error.value = e.message
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="page sources-page">
    <PageHeader
      title="Источники"
      description="Библиотека ветеринарных знаний. Откройте источник и найдите нужную страницу."
    />
    <form class="filters" @submit.prevent="load">
      <input
        v-model="q"
        class="field"
        type="search"
        aria-label="Поиск по названию источника"
        placeholder="Поиск по названию…"
      />
      <button class="btn btn--secondary" type="submit">
        <AppIcon name="search" />
        Найти источник
      </button>
    </form>
    <div v-if="loading" class="state" role="status">Загрузка…</div>
    <div v-else-if="error" class="state error" role="alert">
      Ошибка: {{ error }}
    </div>
    <div v-else-if="!sources.length" class="state">Ничего не найдено.</div>
    <template v-else>
      <p class="page-count">ВСЕГО ИСТОЧНИКОВ · {{ sources.length }}</p>
      <div class="card-grid">
        <router-link
          v-for="s in sources"
          :key="s.id"
          class="resource-card"
          :to="{ name: 'reader', params: { id: s.id } }"
        >
          <span class="resource-card__icon"><AppIcon name="book" /></span>
          <h2 class="resource-card__title">{{ s.title }}</h2>
          <div class="resource-card__meta">
            {{ s.num_pages }} стр.
            <span v-if="s.has_pdf">· PDF</span>
            <span class="sources-page__open" aria-hidden="true">↗</span>
          </div>
        </router-link>
      </div>
    </template>
  </div>
</template>
<style lang="scss" src="../styles/pages/home/index.scss"></style>
