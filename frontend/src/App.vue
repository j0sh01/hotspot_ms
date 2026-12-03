<template>
  <div class="flex min-h-0 flex-col gap-4 p-4 sm:p-5">
    <PageHeader>
      <div class="flex min-w-0 flex-col gap-0.5">
        <h1 class="text-h5 text-ink-gray-9">Network dashboard</h1>
        <p class="text-p-sm text-ink-gray-5">
          Live routers, access points, guests, sessions, revenue and traffic.
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-3">
        <span class="text-p-sm text-ink-gray-5">
          Updated {{ formatTimeAgo(generatedAt) }}
        </span>
        <Button variant="outline" size="sm" :disabled="loading" @click="load">
          {{ loading ? "Refreshing..." : "Refresh" }}
        </Button>
      </div>
    </PageHeader>

    <div v-if="error" class="rounded-6 border border-outline-red-3 bg-surface-red-1 p-3 text-p-sm text-ink-red-7">
      {{ error }}
      <button class="ml-3 font-medium underline" @click="load">Try again</button>
    </div>

    <section class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
      <NumberCard
        title="Routers online"
        :value="summary.routers_online"
        :target="summary.routers_total"
        :loading="loading"
        color="var(--ink-blue-7)"
      />
      <NumberCard
        title="Access points online"
        :value="summary.aps_online"
        :target="summary.aps_total"
        :loading="loading"
        color="var(--ink-green-7)"
      />
      <NumberCard
        title="Active guests"
        :value="summary.active_clients"
        :loading="loading"
        color="var(--ink-violet-7)"
        suffix="now"
      />
      <NumberCard
        title="Revenue today"
        :value="summary.revenue_today"
        :loading="loading"
        :prefix="currency + ' '"
        :format="(v) => Number(v || 0).toLocaleString()"
      />
    </section>

    <section class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
      <NumberCard title="Sessions today" :value="summary.sessions_today" :loading="loading" />
      <NumberCard title="Data used today" :value="summary.data_today_gb" :loading="loading" suffix="GB" />
      <NumberCard title="Active vouchers" :value="summary.active_vouchers" :loading="loading" />
      <NumberCard title="Ghost clients" :value="summary.ghost_clients" :loading="loading" color="var(--ink-amber-7)" />
    </section>

    <section class="grid gap-4 xl:grid-cols-2">
      <LineChart
        title="Sessions and revenue"
        subtitle="Last 7 days"
        :data="trend"
        x="date"
        :y="['sessions']"
        :y2="['revenue']"
        :series-config="{
          sessions: { label: 'Sessions' },
          revenue: { label: 'Revenue' },
        }"
        :loading="loading"
        style="height: 260px"
      />
      <DonutChart
        title="Active vouchers by plan"
        :data="planMix"
        category="plan_name"
        value="count"
        :loading="loading"
        style="height: 260px"
      />
    </section>

    <section class="grid gap-4 xl:grid-cols-2">
      <BarChart
        title="Data used"
        subtitle="Last 7 days, in GB"
        :data="trend"
        x="label"
        y="data_gb"
        :loading="loading"
        style="height: 220px"
      />
      <AlertsPanel :alerts="alerts" />
    </section>

    <section class="grid gap-4 xl:grid-cols-2">
      <HardwarePanel
        :routers="routers"
        :aps="aps"
        :speed-state="speedState"
        @speed-test="runSpeedTest"
      />
      <ActiveClientsTable
        :clients="activeClients"
        :routers="routers"
        :kicking="kicking"
        @kick="kickClient"
        @refresh="load"
      />
    </section>

    <RecentSessionsTable :sessions="recentSessions" :routers="routers" />
  </div>
</template>

<script setup>
import { Button, PageHeader } from "frappe-ui";
import { LineChart, BarChart, DonutChart, NumberCard } from "frappe-ui/charts";
import { onBeforeUnmount, onMounted, reactive, ref, computed } from "vue";
import AlertsPanel from "./components/AlertsPanel.vue";
import HardwarePanel from "./components/HardwarePanel.vue";
import ActiveClientsTable from "./components/ActiveClientsTable.vue";
import RecentSessionsTable from "./components/RecentSessionsTable.vue";
import { formatTimeAgo } from "./format";

const frappe = window.frappe;
const loading = ref(true);
const error = ref("");
const data = ref({});
const kicking = ref(null);
const speedState = reactive({});
let refreshTimer = null;

const summary = computed(() => data.value.summary || {});
const routers = computed(() => data.value.routers || []);
const aps = computed(() => data.value.aps || []);
const activeClients = computed(() => data.value.active_clients || []);
const trend = computed(() => data.value.trend || []);
const planMix = computed(() => data.value.plan_mix || []);
const recentSessions = computed(() => data.value.recent_sessions || []);
const alerts = computed(() => data.value.alerts || []);
const currency = computed(() => data.value.currency || "TZS");
const generatedAt = computed(() => data.value.generated_at);

function callApi(method, args = {}, timeout = 30000) {
  return new Promise((resolve, reject) => {
    if (!frappe) {
      reject(new Error("Frappe is not available in this page"));
      return;
    }
    frappe.call({
      method,
      args,
      timeout,
      callback: (response) => resolve(response.message),
      error: (response) => reject(new Error(response?.message || "Request failed")),
    });
  });
}

async function load() {
  loading.value = true;
  error.value = "";
  try {
    data.value = (await callApi("hotspot_ms.hotspot_ms.page.network_dashboard.network_dashboard.get_dashboard_data")) || {};
  } catch (requestError) {
    error.value = requestError?.message || "Failed to load the network dashboard.";
  } finally {
    loading.value = false;
  }
}

async function kickClient(client) {
  if (!frappe) return;
  frappe.confirm(`Disconnect ${client.mac_address} now?`, async () => {
    kicking.value = client.mac_address;
    try {
      await callApi("hotspot_ms.hotspot_ms.page.network_dashboard.network_dashboard.kick_client", {
        mac_address: client.mac_address,
        nas_device_name: client.nas_device,
      });
      frappe.show_alert({ message: `${client.mac_address} disconnected`, indicator: "green" });
      await load();
    } catch (requestError) {
      frappe.show_alert({ message: requestError?.message || "Kick failed", indicator: "red" });
    } finally {
      kicking.value = null;
    }
  });
}

async function runSpeedTest(router) {
  speedState[router.name] = { loading: true, results: null, error: null };
  try {
    const response = await callApi(
      "hotspot_ms.hotspot_ms.page.network_dashboard.network_dashboard.run_speedtest",
      { nas_device_name: router.name },
      300000,
    );
    if (response?.status === "success") {
      speedState[router.name] = { loading: false, results: response.results, error: null };
    } else {
      speedState[router.name] = { loading: false, results: null, error: "Speed test did not return results." };
    }
  } catch (requestError) {
    speedState[router.name] = {
      loading: false,
      results: null,
      error: requestError?.message || "Speed test failed.",
    };
  }
}

onMounted(() => {
  load();
  refreshTimer = setInterval(load, 30000);
});

onBeforeUnmount(() => {
  if (refreshTimer) clearInterval(refreshTimer);
});
</script>
