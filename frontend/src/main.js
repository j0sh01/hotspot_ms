import { createApp } from "vue";
import { FrappeUI } from "frappe-ui";
import App from "./App.vue";
import styles from "./index.css?inline";

/**
 * Mount the dashboard inside a shadow root so Frappe UI's Tailwind reset and
 * tokens cannot leak into the Desk chrome around it.
 */
export function mount(element) {
  if (!element) throw new Error("Network dashboard mount element is missing");

  element.innerHTML = "";
  const shadow = element.attachShadow({ mode: "open" });

  const style = document.createElement("style");
  style.textContent = styles
    .replace(/:root/g, ":host")
    .replace(/\[data-theme=["']dark["']\]/g, ":host([data-theme='dark'])");
  shadow.appendChild(style);

  const mountPoint = document.createElement("div");
  mountPoint.className = "network-dashboard-root";
  shadow.appendChild(mountPoint);

  const app = createApp(App);
  app.use(FrappeUI);
  app.mount(mountPoint);
  return app;
}

window.HotspotNetworkDashboard = { mount };
