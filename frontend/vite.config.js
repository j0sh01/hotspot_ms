import path from "node:path";
import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";
import tailwindcss from "tailwindcss";
import autoprefixer from "autoprefixer";

const root = path.resolve(__dirname);

export default defineConfig({
  define: {
    "process.env.NODE_ENV": JSON.stringify("production"),
    "process.env": "{}",
    global: "globalThis",
  },
  plugins: [vue()],
  resolve: {
    dedupe: ["vue"],
  },
  css: {
    postcss: {
      plugins: [
        tailwindcss({ config: path.join(root, "tailwind.config.mjs") }),
        autoprefixer(),
      ],
    },
  },
  build: {
    outDir: path.resolve(root, "../hotspot_ms/public/js/network_dashboard"),
    emptyOutDir: true,
    cssCodeSplit: false,
    sourcemap: false,
    lib: {
      entry: path.join(root, "src/main.js"),
      name: "HotspotNetworkDashboard",
      formats: ["iife"],
      fileName: () => "network_dashboard.iife.js",
    },
  },
});
