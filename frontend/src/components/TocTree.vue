<script setup>
defineProps({
  items: { type: Array, default: () => [] },
  activeIndex: { type: Number, default: -1 },
})
const emit = defineEmits(['go'])
</script>

<template>
  <nav class="toc-tree" aria-label="Оглавление книги">
    <strong class="toc-tree__title">Оглавление</strong>
    <div v-if="!items.length" class="toc-tree__empty">Пусто</div>
    <button
      v-for="(it, i) in items"
      :key="i"
      type="button"
      class="toc-tree__item"
      :disabled="it.page_index == null"
      :class="[
        'toc-tree__item--level-' + (it.level || 1),
        {
          'toc-tree__item--active':
            it.page_index != null && it.page_index === activeIndex,
        },
      ]"
      @click.prevent="it.page_index != null && emit('go', it.page_index)"
    >
      {{ it.title }}
      <span v-if="it.page_index != null" class="muted">
        · {{ it.page_index + 1 }}
      </span>
      <span
        v-else-if="it.origin === 'curated'"
        class="muted"
        title="курированное оглавление"
      >
        · глава
      </span>
    </button>
  </nav>
</template>
