<script setup lang="ts">
import { useId } from 'vue'

const id = useId()
const backGradientId = `${id}-back`
const frontGradientId = `${id}-front`
</script>

<template>
  <span class="commercial-brand-mark" aria-hidden="true">
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="10 10 100 100" fill="none">
      <defs>
        <linearGradient :id="backGradientId" x1="12" y1="12" x2="96" y2="96" gradientUnits="userSpaceOnUse">
          <stop stop-color="#60b8ff"/>
          <stop offset="1" stop-color="#2563eb"/>
        </linearGradient>
        <linearGradient :id="frontGradientId" x1="28" y1="28" x2="112" y2="112" gradientUnits="userSpaceOnUse">
          <stop stop-color="#93c5fd" stop-opacity="0.95"/>
          <stop offset="1" stop-color="#1d4ed8" stop-opacity="0.95"/>
        </linearGradient>
      </defs>
      <rect x="14" y="14" width="68" height="68" rx="18" :fill="`url(#${backGradientId})`" opacity="0.62"/>
      <rect x="34" y="34" width="72" height="72" rx="20" :fill="`url(#${frontGradientId})`" stroke="#ffffff" stroke-opacity="0.55" stroke-width="2.5"/>
      <rect x="50" y="54" width="40" height="7" rx="3.5" fill="#ffffff"/>
      <rect x="50" y="68" width="32" height="7" rx="3.5" fill="#e0f2fe"/>
      <rect x="50" y="82" width="22" height="7" rx="3.5" fill="#bae6fd"/>
    </svg>
  </span>
</template>
