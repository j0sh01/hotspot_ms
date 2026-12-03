<template>
  <div class="rounded-9 border border-outline-gray-2 bg-surface-white p-5 shadow-sm">
    <div class="mb-4 flex items-center justify-between gap-3">
      <h2 class="text-p-base text-ink-gray-8">Alerts</h2>
      <Badge :theme="alerts.length ? 'amber' : 'green'" :label="alerts.length ? `${alerts.length} active` : 'All clear'" />
    </div>

    <div v-if="!alerts.length" class="rounded-6 border border-dashed border-outline-gray-2 bg-surface-gray-1 p-6 text-center text-p-sm text-ink-gray-5">
      No network alerts right now.
    </div>

    <div v-else class="space-y-3">
      <div
        v-for="(alert, index) in alerts"
        :key="index"
        class="rounded-6 border p-4"
        :class="alertClass(alert.severity)"
      >
        <div class="flex items-start justify-between gap-3">
          <div class="min-w-0">
            <div class="text-sm-semibold text-ink-gray-8">{{ alert.title }}</div>
            <div class="mt-1 text-p-sm text-ink-gray-6">{{ alert.detail }}</div>
          </div>
          <Badge :theme="badgeTheme(alert.severity)" :label="alert.severity" />
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { Badge } from "frappe-ui";

const props = defineProps({
  alerts: { type: Array, default: () => [] },
});

function alertClass(severity) {
  return {
    red: "border-outline-red-3 bg-surface-red-1",
    amber: "border-outline-amber-3 bg-surface-amber-1",
    blue: "border-outline-blue-3 bg-surface-blue-1",
    gray: "border-outline-gray-2 bg-surface-gray-1",
  }[severity] || "border-outline-gray-2 bg-surface-gray-1";
}

function badgeTheme(severity) {
  return { red: "red", amber: "amber", blue: "blue" }[severity] || "gray";
}
</script>
