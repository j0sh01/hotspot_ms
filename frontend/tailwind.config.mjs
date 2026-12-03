import preset, { content } from "frappe-ui/tailwind";

/** @type {import('tailwindcss').Config} */
export default {
  presets: [preset],
  content: [...content, "./src/**/*.{vue,js,ts}"],
};
