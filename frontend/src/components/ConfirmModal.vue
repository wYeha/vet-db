<script setup>
/**
 * Переиспользуемое модальное окно подтверждения.
 * Пропсы:
 *   open     — показывать ли модалку (управляется родителем);
 *   title    — заголовок;
 *   message  — необязательный текст под заголовком;
 *   buttons  — массив кнопок: [{ label, variant?, onClick? }],
 *              где variant ∈ 'primary'|'secondary'|'danger', onClick — обработчик.
 * Также поддерживает слот по умолчанию для произвольного содержимого.
 * Эмитит `close` (Esc, клик по фону, после нажатия любой кнопки).
 */
import { ref, watch, nextTick, onBeforeUnmount } from 'vue'

const props = defineProps({
  open: { type: Boolean, default: false },
  title: { type: String, default: '' },
  message: { type: String, default: '' },
  buttons: { type: Array, default: () => [] },
})
const emit = defineEmits(['close'])
const card = ref(null)
let previousFocus

function close() {
  emit('close')
}

function onButton(b) {
  if (b && typeof b.onClick === 'function') b.onClick()
  close()
}

function onKey(e) {
  if (!props.open) return
  if (e.key === 'Escape') {
    e.stopImmediatePropagation()
    close()
  }
  if (e.key === 'Tab') {
    const buttons = card.value?.querySelectorAll(
      'button, a[href], input, select, [tabindex="0"]',
    )
    if (!buttons?.length) return
    const first = buttons[0],
      last = buttons[buttons.length - 1]
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault()
      last.focus()
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault()
      first.focus()
    }
  }
}

watch(
  () => props.open,
  async (v) => {
    if (v) {
      previousFocus = document.activeElement
      document.addEventListener('keydown', onKey, true)
      await nextTick()
      card.value?.querySelector('button')?.focus()
    } else {
      document.removeEventListener('keydown', onKey, true)
      previousFocus?.focus()
    }
  },
)
onBeforeUnmount(() => document.removeEventListener('keydown', onKey, true))
</script>

<template>
  <Transition name="modal">
    <div v-if="open" class="confirm-modal" @click.self="close">
      <div
        ref="card"
        class="confirm-modal__card"
        role="dialog"
        aria-modal="true"
        :aria-label="title"
      >
        <h3 v-if="title" class="confirm-modal__title">{{ title }}</h3>
        <p v-if="message" class="confirm-modal__message">{{ message }}</p>
        <slot />
        <div class="confirm-modal__actions">
          <button
            v-for="(b, i) in buttons"
            :key="i"
            type="button"
            :class="[
              'btn',
              b.variant && b.variant !== 'primary' ? 'btn--' + b.variant : '',
            ]"
            @click="onButton(b)"
          >
            {{ b.label }}
          </button>
        </div>
      </div>
    </div>
  </Transition>
</template>
