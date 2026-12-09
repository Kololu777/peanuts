import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5181,
    proxy: {
      "/api/v1": {
        target: "http://127.0.0.1:8791",
      },
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
});
