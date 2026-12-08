<script setup>
import ChatView from './ChatView.vue'
</script>

<template>
  <ChatView
    mode="hybrid"
    title="Поиск"
    placeholder="Что найти в базе знаний?"
    empty-hint="Поиск выбирает главы по аннотациям и ищет в них страницы по словам и смыслу."
  />
</template>
