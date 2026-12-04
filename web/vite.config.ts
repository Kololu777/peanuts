import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api/v1": { target: "http://127.0.0.1:8765", ws: true } } },
  build: { outDir: "../src/peanuts1/_web", emptyOutDir: true },
});
