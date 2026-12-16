<script setup lang="ts">
import { computed } from 'vue';
import qrcode from 'qrcode-generator';

const props = defineProps<{ url: string }>();

const qr = computed(() => {
  const quietZone = 4;
  try {
    const code = qrcode(0, 'M');
    code.addData(props.url);
    code.make();
    const modules = code.getModuleCount();
    const segments: string[] = [];
    for (let row = 0; row < modules; row++) {
      for (let column = 0; column < modules; column++) {
        if (code.isDark(row, column)) {
          segments.push(`M${column + quietZone} ${row + quietZone}h1v1h-1z`);
        }
      }
    }
    return { size: modules + 2 * quietZone, path: segments.join('') };
  } catch {
    return null;
  }
});
</script>

<template>
  <svg
    v-if="qr"
    :viewBox="`0 0 ${qr.size} ${qr.size}`"
    width="132"
    height="132"
    class="block h-auto max-w-full"
    role="img"
    :aria-label="`掃描開啟 ${url}`"
    shape-rendering="crispEdges"
  >
    <rect :width="qr.size" :height="qr.size" fill="#fff" />
    <path :d="qr.path" fill="#000" />
  </svg>
</template>
