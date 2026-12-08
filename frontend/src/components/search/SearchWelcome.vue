<script setup>
import AppIcon from '../ui/AppIcon.vue'
defineProps({ disabled: { type: Boolean, default: false } })
const emit = defineEmits(['choose'])
const examples = [
  {
    icon: 'shield',
    label: 'Профилактика',
    text: 'Профилактика аскаридоза у свиней',
  },
  {
    icon: 'diagnosis',
    label: 'Диагностика',
    text: 'Дифференциальная диагностика болезней птицы',
  },
  {
    icon: 'book',
    label: 'Клинические признаки',
    text: 'Признаки респираторных заболеваний свиней',
  },
]
</script>
<template>
  <section class="search-welcome">
    <div class="search-welcome__symbol" aria-hidden="true">
      <AppIcon name="spark" />
    </div>
    <p class="search-welcome__eyebrow">ВАШ ПОМОЩНИК В БАЗЕ ЗНАНИЙ</p>
    <h1>
      Что найдём
      <br />
      в источниках?
    </h1>
    <p class="search-welcome__description">
      Задайте вопрос — найдём нужные главы
      <br class="search-welcome__break" />
      и страницы ветеринарных источников.
    </p>
    <div class="search-welcome__examples">
      <button
        v-for="example in examples"
        :key="example.text"
        class="search-welcome__card"
        :disabled="disabled"
        @click="emit('choose', example.text)"
      >
        <span class="search-welcome__icon">
          <AppIcon :name="example.icon" />
        </span>
        <span class="search-welcome__card-label">{{ example.label }}</span>
        <span class="search-welcome__card-text">{{ example.text }}</span>
        <span class="search-welcome__card-arrow" aria-hidden="true">↗</span>
      </button>
    </div>
  </section>
</template>
