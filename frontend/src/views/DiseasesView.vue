<script setup>
import PageHeader from '../components/ui/PageHeader.vue'
import AppIcon from '../components/ui/AppIcon.vue'
import { ref, onMounted } from 'vue'
import { api } from '../api/client'

const items = ref([])
const loading = ref(true)
const error = ref('')
const species = ref('')

async function load() {
  loading.value = true
  error.value = ''
  try {
    items.value = await api.diseases({ species: species.value })
  } catch (e) {
    error.value = e.message
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="page diseases-page">
    <PageHeader
      title="Диагностика"
      description="Клинические признаки, диагностика и профилактика болезней птицы и свиней."
    />
    <div class="filters">
      <label for="disease-species" class="muted">Вид животного</label>
      <select
        id="disease-species"
        v-model="species"
        class="field"
        @change="load"
      >
        <option value="">Все виды</option>
        <option value="avian">Птица</option>
        <option value="swine">Свиньи</option>
      </select>
    </div>
    <div v-if="loading" class="state" role="status">Загрузка…</div>
    <div v-else-if="error" class="state error" role="alert">
      Ошибка: {{ error }}
    </div>
    <div v-else-if="!items.length" class="state">Ничего не найдено.</div>
    <template v-else>
      <p class="page-count">БОЛЕЗНЕЙ В КАТАЛОГЕ · {{ items.length }}</p>
      <div class="card-grid">
        <router-link
          v-for="d in items"
          :key="d.id"
          class="resource-card"
          :to="{ name: 'disease', params: { id: d.id } }"
        >
          <span class="resource-card__icon"><AppIcon name="diagnosis" /></span>
          <h2 class="resource-card__title">{{ d.name }}</h2>
          <div class="resource-card__meta">
            <span class="badge">
              {{ d.species === 'avian' ? 'Птица' : 'Свиньи' }}
            </span>
          </div>
        </router-link>
      </div>
    </template>
  </div>
</template>
<style lang="scss" src="../styles/pages/diseases/index.scss"></style>
