<template>
  <div class="rounded-9 border border-outline-gray-2 bg-surface-white p-5 shadow-sm">
    <div class="mb-4 flex items-center justify-between gap-3">
      <div>
        <h2 class="text-p-base text-ink-gray-8">Hardware health</h2>
        <p class="text-p-sm text-ink-gray-5">
          {{ routers.filter((r) => r.status === "Online").length }} / {{ routers.length }} routers online
        </p>
      </div>
    </div>

    <div v-if="!routers.length" class="rounded-6 border border-dashed border-outline-gray-2 bg-surface-gray-1 p-6 text-center text-p-sm text-ink-gray-5">
      No NAS devices configured yet.
    </div>

    <div v-else class="space-y-4">
      <div
        v-for="router in routers"
        :key="router.name"
        class="rounded-6 border border-outline-gray-2 bg-surface-gray-1 p-4"
      >
        <div class="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <span class="h-2.5 w-2.5 rounded-full" :class="router.status === 'Online' ? 'bg-surface-green-7' : 'bg-surface-red-7'"></span>
              <span class="text-sm-semibold text-ink-gray-8">{{ router.device_name || router.name }}</span>
              <span class="rounded-4 bg-surface-gray-2 px-2 py-0.5 text-xs text-ink-gray-6">{{ router.vpn_ip_address || "No VPN IP" }}</span>
            </div>
            <div class="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 text-p-sm text-ink-gray-6 sm:grid-cols-4">
              <span>Heartbeat: {{ formatTimeAgo(router.last_heartbeat) }}</span>
              <span>APs: {{ router.aps_online }} / {{ router.aps_total }}</span>
              <span>Clients: {{ router.clients_online }}</span>
              <span>Location: {{ router.location || "—" }}</span>
            </div>
          </div>

          <button
            class="inline-flex items-center gap-2 rounded-6 bg-surface-blue-7 px-3 py-1.5 text-p-sm font-medium text-white transition hover:bg-surface-blue-8 disabled:opacity-50"
            :disabled="speedState[router.name]?.loading"
            @click="$emit('speed-test', router)"
          >
            <span v-if="speedState[router.name]?.loading" class="h-3 w-3 animate-spin rounded-full border-2 border-white/40 border-t-white"></span>
            {{ speedState[router.name]?.loading ? "Testing..." : "Run speed test" }}
          </button>
        </div>

        <div v-if="apsFor(router.name).length" class="mt-3 flex flex-wrap gap-2">
          <span
            v-for="ap in apsFor(router.name)"
            :key="ap.name"
            class="inline-flex items-center gap-1.5 rounded-full border border-outline-gray-2 bg-surface-white px-2.5 py-1 text-xs text-ink-gray-6"
          >
            <span class="h-1.5 w-1.5 rounded-full" :class="ap.status === 'Online' ? 'bg-surface-green-7' : 'bg-surface-gray-4'"></span>
            {{ ap.ap_name }}
            <span class="text-ink-gray-4">{{ ap.lan_ip }}</span>
          </span>
        </div>

        <div v-if="speedState[router.name]?.results?.length" class="mt-3 grid gap-2 sm:grid-cols-2">
          <div
            v-for="result in speedState[router.name].results"
            :key="result.interface"
            class="rounded-6 border border-outline-gray-2 bg-surface-white p-3"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="text-sm-semibold text-ink-gray-8">{{ result.interface }}</span>
              <span
                class="rounded-full px-2 py-0.5 text-xs font-medium"
                :class="result.status === 'Online' ? 'bg-surface-green-2 text-ink-green-7' : 'bg-surface-red-2 text-ink-red-7'"
              >
                {{ result.status }}
              </span>
            </div>
            <div v-if="result.status === 'Online'" class="mt-2 flex gap-4 text-p-sm">
              <span class="text-ink-green-7">↓ {{ result.download_mbps }} Mbps</span>
              <span class="text-ink-blue-7">↑ {{ result.upload_mbps }} Mbps</span>
              <span class="text-ink-gray-5">{{ result.ping }} ms</span>
            </div>
            <div v-else class="mt-2 text-p-sm text-ink-red-7">{{ result.isp }}</div>
          </div>
        </div>
        <div v-else-if="speedState[router.name]?.error" class="mt-3 rounded-6 border border-outline-red-3 bg-surface-red-1 p-3 text-p-sm text-ink-red-7">
          {{ speedState[router.name].error }}
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { formatTimeAgo } from "../format";

const props = defineProps({
  routers: { type: Array, default: () => [] },
  aps: { type: Array, default: () => [] },
  speedState: { type: Object, default: () => ({}) },
});
defineEmits(["speed-test"]);

function apsFor(routerName) {
  return props.aps.filter((ap) => ap.nas_device === routerName);
}
</script>
