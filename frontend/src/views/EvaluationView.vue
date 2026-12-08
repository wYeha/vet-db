<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { api } from '../api/client'
import PageHeader from '../components/ui/PageHeader.vue'
import { readerQuery } from '../utils/resultLink'

const runs = ref([])
const selectedId = ref('')
const run = ref(null)
const listLoading = ref(false)
const detailLoading = ref(false)
const listError = ref('')
const detailError = ref('')
let listRequest = 0
let detailRequest = 0

const isNumber = (value) => typeof value === 'number' && Number.isFinite(value)
const hasError = (item) =>
  ['error', 'failed'].includes(item.status) ||
  (Boolean(item.error) && !['pending', 'skipped'].includes(item.status))
const isGraded = (item) =>
  !hasError(item) &&
  !['pending', 'skipped', 'ungraded'].includes(item.status) &&
  isNumber(item.grade?.score)
const cases = computed(() => run.value?.cases || [])
const groups = computed(() => [
  {
    id: 'graded',
    title: 'Оценённые вопросы',
    items: cases.value.filter(isGraded),
  },
  { id: 'errors', title: 'Ошибки', items: cases.value.filter(hasError) },
  {
    id: 'ungraded',
    title: 'Без оценки',
    items: cases.value.filter((item) => !hasError(item) && !isGraded(item)),
  },
])
const summary = computed(() => run.value?.summary || {})

function display(value) {
  if (value === undefined || value === null || value === '') return '—'
  return typeof value === 'object'
    ? JSON.stringify(value, null, 2)
    : String(value)
}

function number(value, decimals = 0) {
  return isNumber(value)
    ? value.toLocaleString('ru-RU', { maximumFractionDigits: decimals })
    : '—'
}

function date(value) {
  if (!value) return 'Дата не указана'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime())
    ? String(value)
    : parsed.toLocaleString('ru-RU')
}

function status(value) {
  return (
    {
      completed: 'Завершён',
      complete: 'Завершён',
      running: 'В процессе',
      pending: 'Ожидает',
      failed: 'Ошибка',
      error: 'Ошибка',
      graded: 'Оценён',
      ungraded: 'Без оценки',
      skipped: 'Пропущен',
      awaiting_grades: 'Ожидает оценивания',
      success: 'Успешно',
      ok: 'Успешно',
      partial: 'Частично завершён',
    }[value] ||
    value ||
    'Статус не указан'
  )
}

function readerLink(hit) {
  if (
    hit.source_id === undefined ||
    hit.source_id === null ||
    hit.source_id === '' ||
    !Number.isInteger(hit.page_index) ||
    hit.page_index < 0
  )
    return null
  return {
    name: 'reader',
    params: { id: hit.source_id },
    query: readerQuery(hit),
  }
}

function hitTitle(hit) {
  const title =
    hit.source_title ||
    (hit.source_id != null ? `Источник ${hit.source_id}` : 'Источник не указан')
  const page =
    Number.isInteger(hit.page_index) && hit.page_index >= 0
      ? ` · стр. ${hit.page_index + 1}`
      : ''
  return `${title}${hit.title ? ` → ${hit.title}` : ''}${page}${hit.precise === false ? ' (начало главы)' : ''}`
}

async function loadRuns() {
  const request = ++listRequest
  // Invalidate any outstanding detail before refreshing the list.
  ++detailRequest
  run.value = null
  detailError.value = ''
  detailLoading.value = false
  listLoading.value = true
  listError.value = ''
  try {
    const data = await api.evaluations()
    if (request !== listRequest) return
    runs.value = data.filter((item) => item.mode === 'hybrid')
    const previous = selectedId.value
    const selected =
      runs.value.find((item) => String(item.id) === previous) || runs.value[0]
    selectedId.value = selected ? String(selected.id) : ''
    // A changed selection is loaded by the watcher.
    if (selectedId.value && selectedId.value === previous) loadRun()
  } catch (error) {
    if (request !== listRequest) return
    runs.value = []
    listError.value = `Не удалось загрузить список прогонов: ${error.message || 'ошибка сети'}`
  } finally {
    if (request === listRequest) listLoading.value = false
  }
}

async function loadRun() {
  const request = ++detailRequest
  run.value = null
  detailError.value = ''
  detailLoading.value = Boolean(selectedId.value)
  if (!selectedId.value) return
  try {
    const data = await api.evaluation(selectedId.value)
    if (request !== detailRequest) return
    if (data.mode !== 'hybrid')
      throw new Error('Этот прогон не относится к гибридному поиску.')
    run.value = data
  } catch (error) {
    if (request !== detailRequest) return
    detailError.value =
      error.status === 404
        ? 'Сохранённый прогон не найден. Обновите список.'
        : `Не удалось загрузить прогон: ${error.message || 'ошибка сети'}`
  } finally {
    if (request === detailRequest) detailLoading.value = false
  }
}

watch(selectedId, loadRun)
onMounted(loadRuns)
onUnmounted(() => {
  ++listRequest
  ++detailRequest
})
</script>

<template>
  <div class="page evaluation-page">
    <PageHeader
      title="Тестирование"
      description="Сохранённые результаты автоматических гибридных прогонов."
    />
    <p class="panel evaluation-page__instructions">
      Запуск выполняется через Codex по правилам
      <code>testing/hybrid/README.md</code>
      . Здесь доступны просмотр результатов и обновление списка сохранённых
      прогонов.
    </p>

    <div class="filters">
      <label for="evaluation-run">Прогон</label>
      <select
        class="field"
        id="evaluation-run"
        v-model="selectedId"
        :disabled="listLoading || !runs.length"
      >
        <option v-if="!runs.length" value="">Нет сохранённых прогонов</option>
        <option v-for="entry in runs" :key="entry.id" :value="String(entry.id)">
          {{ date(entry.created_at) }} · {{ entry.id }} ·
          {{ status(entry.status) }} · оценено {{ number(entry.graded) }}/{{
            number(entry.total)
          }}
          · средняя {{ number(entry.mean_score, 2) }}
        </option>
      </select>
      <button
        type="button"
        class="btn btn--secondary"
        :disabled="listLoading"
        @click="loadRuns"
      >
        Обновить список
      </button>
    </div>

    <p v-if="listLoading" class="state" role="status">
      Загрузка списка прогонов…
    </p>
    <p v-else-if="listError" class="state error" role="alert">
      {{ listError }}
    </p>
    <p v-else-if="!runs.length" class="state">
      Гибридные прогоны ещё не сохранены. Запустите тестирование через Codex.
    </p>
    <p v-if="detailLoading" class="state" role="status">
      Загрузка результатов…
    </p>
    <div v-else-if="detailError" class="state error" role="alert">
      <p>{{ detailError }}</p>
      <button type="button" class="btn btn--secondary" @click="loadRun">
        Повторить загрузку
      </button>
    </div>

    <template v-else-if="run">
      <section class="panel" aria-labelledby="run-heading">
        <h2 id="run-heading">Прогон {{ run.id }}</h2>
        <p>
          <span class="badge">Гибридный поиск</span>
          <span class="badge">{{ status(run.status) }}</span>
          {{ date(run.created_at) }}
        </p>
        <p class="muted">Версия рубрики: {{ display(run.rubric_version) }}</p>
        <p v-if="run.rubric_version === 'hybrid-top3-v1'" class="muted">
          Качество найденных результатов: 0–100. Слабый результат — ниже 60.
        </p>
        <details v-if="run.corpus != null">
          <summary>Корпус</summary>
          <pre>{{ display(run.corpus) }}</pre>
        </details>
        <dl class="evaluation-page__statistics">
          <div>
            <dt>Всего вопросов</dt>
            <dd>{{ number(summary.total) }}</dd>
          </div>
          <div>
            <dt>Оценено</dt>
            <dd>{{ number(summary.graded) }}</dd>
          </div>
          <div>
            <dt>Средняя оценка</dt>
            <dd>{{ number(summary.mean_score, 2) }}</dd>
          </div>
          <div>
            <dt>Слабых результатов</dt>
            <dd>{{ number(summary.weak_count) }}</dd>
          </div>
          <div>
            <dt>Ошибок</dt>
            <dd>{{ number(summary.errors) }}</dd>
          </div>
          <div>
            <dt>Без оценки, без ошибок</dt>
            <dd>{{ groups[2].items.length }}</dd>
          </div>
          <div>
            <dt>Средняя задержка, мс</dt>
            <dd>{{ number(summary.average_latency_ms, 1) }}</dd>
          </div>
          <div v-if="isNumber(summary.degraded_count)">
            <dt>Вопросов с предупреждениями поиска</dt>
            <dd>{{ number(summary.degraded_count) }}</dd>
          </div>
          <div v-if="isNumber(summary.tokens_prompt)">
            <dt>Входные токены чата</dt>
            <dd>{{ number(summary.tokens_prompt) }}</dd>
          </div>
          <div v-if="isNumber(summary.tokens_completion)">
            <dt>Выходные токены чата</dt>
            <dd>{{ number(summary.tokens_completion) }}</dd>
          </div>
        </dl>
        <p class="muted">
          Средняя оценка и число слабых результатов — из сохранённой сводки.
          Ошибки и вопросы без оценки показаны отдельно; отсутствие оценки
          обозначено «—», а не нулём.
        </p>
      </section>

      <p v-if="!cases.length" class="state">
        В этом прогоне пока нет сохранённых вопросов.
      </p>
      <section
        v-for="group in groups"
        :key="group.id"
        :aria-labelledby="`group-${group.id}`"
      >
        <h2 :id="`group-${group.id}`" class="section-title">
          {{ group.title }} · {{ group.items.length }}
        </h2>
        <p v-if="!group.items.length" class="muted">
          Нет вопросов в этой группе.
        </p>
        <article
          v-for="item in group.items"
          :key="item.id"
          class="panel evaluation-page__case"
        >
          <div class="evaluation-page__case-header">
            <h3>{{ item.query }}</h3>
            <span
              class="badge"
              :class="{ 'evaluation-page__error-badge': hasError(item) }"
            >
              {{
                hasError(item)
                  ? 'Ошибка'
                  : isGraded(item)
                    ? `Оценка ${number(item.grade.score, 2)}`
                    : 'Без оценки'
              }}
            </span>
          </div>
          <p class="muted">
            {{ item.id }} · {{ item.category || 'Без категории' }} ·
            {{ status(item.status) }} · задержка
            {{ number(item.latency_ms, 1) }} мс
          </p>
          <p class="evaluation-page__text">
            <strong>Ожидание:</strong>
            {{ display(item.expectation) }}
          </p>
          <p
            v-if="hasError(item)"
            class="evaluation-page__text error"
            role="alert"
          >
            <strong>Ошибка:</strong>
            {{ display(item.error || 'Подробности не сохранены') }}
          </p>
          <p v-else-if="item.error" class="evaluation-page__text muted">
            <strong>Причина:</strong>
            {{ display(item.error) }}
          </p>
          <div
            v-if="item.retrieval_warnings?.length"
            class="evaluation-page__text"
          >
            <strong>Предупреждения поиска:</strong>
            <ul>
              <li
                v-for="(warning, index) in item.retrieval_warnings"
                :key="index"
              >
                {{ display(warning) }}
              </li>
            </ul>
          </div>
          <template v-if="isGraded(item)">
            <p class="evaluation-page__text">
              <strong>Пояснение оценки:</strong>
              {{ item.grade.reason || 'Пояснение не сохранено' }}
            </p>
            <div class="evaluation-page__feedback">
              <div v-if="item.grade.strengths?.length">
                <h4>Сильные стороны</h4>
                <ul>
                  <li
                    v-for="(text, index) in item.grade.strengths"
                    :key="index"
                    class="evaluation-page__text"
                  >
                    {{ text }}
                  </li>
                </ul>
              </div>
              <div v-if="item.grade.issues?.length">
                <h4>Замечания</h4>
                <ul>
                  <li
                    v-for="(text, index) in item.grade.issues"
                    :key="index"
                    class="evaluation-page__text"
                  >
                    {{ text }}
                  </li>
                </ul>
              </div>
            </div>
          </template>
          <p v-else class="muted">
            Оценка: —.
            {{
              hasError(item)
                ? 'Вопрос завершился с ошибкой.'
                : 'Оценка не сохранена.'
            }}
          </p>

          <h4>Топ-3 результата</h4>
          <div v-if="item.hits?.length" class="evaluation-page__top-hits">
            <div
              v-for="(hit, index) in item.hits.slice(0, 3)"
              :key="index"
              class="evaluation-page__hit"
            >
              <span class="badge">#{{ index + 1 }}</span>
              <router-link v-if="readerLink(hit)" :to="readerLink(hit)">
                {{ hitTitle(hit) }}
              </router-link>
              <span v-else>{{ hitTitle(hit) }}</span>
              <span v-if="item.evidence?.[index]?.error" class="error">
                — страница недоступна
              </span>
            </div>
          </div>
          <p v-else class="muted">Результаты поиска не сохранены.</p>

          <details v-if="item.usage != null" class="evaluation-page__usage">
            <summary>Использование ресурсов</summary>
            <pre>{{ display(item.usage) }}</pre>
          </details>
        </article>
      </section>
    </template>
  </div>
</template>

<style lang="scss" src="../styles/pages/evaluation/index.scss"></style>
