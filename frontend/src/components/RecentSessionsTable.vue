<template>
  <div class="overflow-hidden rounded-9 border border-outline-gray-2 bg-surface-white shadow-sm">
    <div class="border-b border-outline-gray-1 bg-surface-gray-1 px-5 py-4">
      <h2 class="text-p-base text-ink-gray-8">Recent sessions</h2>
      <p class="text-p-sm text-ink-gray-5">Last {{ sessions.length }} sessions</p>
    </div>

    <div class="overflow-x-auto">
      <table class="w-full text-left text-p-sm">
        <thead class="bg-surface-gray-1 text-ink-gray-5">
          <tr>
            <th class="px-5 py-3 font-medium">Session</th>
            <th class="px-5 py-3 font-medium">Voucher</th>
            <th class="px-5 py-3 font-medium">Plan</th>
            <th class="px-5 py-3 font-medium">Router</th>
            <th class="px-5 py-3 font-medium">Started</th>
            <th class="px-5 py-3 font-medium">Traffic</th>
            <th class="px-5 py-3 font-medium">Status</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-outline-gray-1">
          <tr v-if="!sessions.length">
            <td colspan="7" class="px-5 py-10 text-center text-ink-gray-5">
              No sessions have been recorded yet.
            </td>
          </tr>
          <tr v-for="session in sessions" :key="session.name || session.session_id" class="hover:bg-surface-gray-1">
            <td class="px-5 py-3 font-mono text-ink-gray-7">{{ session.session_id || session.name }}</td>
            <td class="px-5 py-3 text-ink-gray-6">{{ session.voucher_code || session.voucher || "—" }}</td>
            <td class="px-5 py-3 text-ink-gray-6">{{ session.plan_name || "—" }}</td>
            <td class="px-5 py-3 text-ink-gray-6">{{ routerName(session.nas_device) }}</td>
            <td class="px-5 py-3 text-ink-gray-6">{{ formatDateTime(session.start_time) }}</td>
            <td class="px-5 py-3 text-ink-gray-6">{{ formatMegabytes(session.total_mb) }}</td>
            <td class="px-5 py-3">
              <span class="rounded-full px-2 py-0.5 text-xs font-medium" :class="statusClass(session.session_status)">
                {{ session.session_status || "Unknown" }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup>
import { formatDateTime, formatMegabytes } from "../format";

const props = defineProps({
  sessions: { type: Array, default: () => [] },
  routers: { type: Array, default: () => [] },
});

function routerName(name) {
  const router = props.routers.find((item) => item.name === name);
  return router?.device_name || name || "—";
}

function statusClass(status) {
  const value = String(status || "").toLowerCase();
  if (["open"].includes(value)) return "bg-surface-green-2 text-ink-green-7";
  if (["closed"].includes(value)) return "bg-surface-gray-2 text-ink-gray-7";
  if (["expired", "terminated"].includes(value)) return "bg-surface-red-2 text-ink-red-7";
  return "bg-surface-amber-2 text-ink-amber-7";
}
</script>
