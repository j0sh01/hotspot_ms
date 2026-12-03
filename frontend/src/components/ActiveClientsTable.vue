<template>
  <div class="overflow-hidden rounded-9 border border-outline-gray-2 bg-surface-white shadow-sm">
    <div class="flex items-center justify-between border-b border-outline-gray-1 bg-surface-gray-1 px-5 py-4">
      <div>
        <h2 class="text-p-base text-ink-gray-8">Live radar</h2>
        <p class="text-p-sm text-ink-gray-5">{{ clients.length }} active client{{ clients.length === 1 ? "" : "s" }}</p>
      </div>
      <button
        class="rounded-6 border border-outline-gray-2 bg-surface-white px-3 py-1.5 text-p-sm text-ink-gray-7 transition hover:bg-surface-gray-2"
        @click="$emit('refresh')"
      >
        Refresh
      </button>
    </div>

    <div class="overflow-x-auto">
      <table class="w-full text-left text-p-sm">
        <thead class="bg-surface-gray-1 text-ink-gray-5">
          <tr>
            <th class="px-5 py-3 font-medium">Device MAC</th>
            <th class="px-5 py-3 font-medium">IP address</th>
            <th class="px-5 py-3 font-medium">Router</th>
            <th class="px-5 py-3 font-medium">Voucher</th>
            <th class="px-5 py-3 font-medium">Plan</th>
            <th class="px-5 py-3 font-medium">Connected</th>
            <th class="px-5 py-3 font-medium">Data (D/U)</th>
            <th class="px-5 py-3 text-right font-medium">Action</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-outline-gray-1">
          <tr v-if="!clients.length">
            <td colspan="8" class="px-5 py-10 text-center text-ink-gray-5">
              No active users are connected right now.
            </td>
          </tr>
          <tr v-for="client in clients" :key="client.name || client.mac_address" class="hover:bg-surface-gray-1">
            <td class="px-5 py-3 font-mono text-ink-gray-7">{{ client.mac_address }}</td>
            <td class="px-5 py-3 text-ink-gray-6">{{ client.ip_address || "—" }}</td>
            <td class="px-5 py-3 text-ink-gray-6">{{ routerName(client.nas_device) }}</td>
            <td class="px-5 py-3">
              <div class="flex flex-col">
                <span class="font-medium text-ink-gray-7">{{ client.voucher_code || "None" }}</span>
                <span class="text-xs text-ink-gray-5" :class="client.voucher_code ? 'text-ink-green-7' : 'text-ink-red-7'">
                  {{ client.voucher_code ? "Active" : "Ghost MAC" }}
                </span>
              </div>
            </td>
            <td class="px-5 py-3 text-ink-gray-6">{{ client.plan_name || "—" }}</td>
            <td class="px-5 py-3 text-ink-gray-6">{{ formatDateTime(client.connected_since) }}</td>
            <td class="px-5 py-3">
              <span class="mr-2 rounded-4 bg-surface-green-2 px-2 py-0.5 text-xs font-medium text-ink-green-7">
                {{ formatBytes(client.download_bytes) }}
              </span>
              <span class="rounded-4 bg-surface-blue-2 px-2 py-0.5 text-xs font-medium text-ink-blue-7">
                {{ formatBytes(client.upload_bytes) }}
              </span>
            </td>
            <td class="px-5 py-3 text-right">
              <button
                class="rounded-6 border border-outline-red-3 bg-surface-white px-3 py-1.5 text-xs font-medium text-ink-red-7 transition hover:bg-surface-red-1 disabled:opacity-50"
                :disabled="kicking === client.mac_address"
                @click="$emit('kick', client)"
              >
                {{ kicking === client.mac_address ? "Disconnecting..." : "Kick" }}
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup>
import { Badge } from "frappe-ui";
import { formatBytes, formatDateTime } from "../format";

const props = defineProps({
  clients: { type: Array, default: () => [] },
  routers: { type: Array, default: () => [] },
  kicking: { type: String, default: null },
});
defineEmits(["kick", "refresh"]);

function routerName(name) {
  const router = props.routers.find((item) => item.name === name);
  return router?.device_name || name || "—";
}
</script>
