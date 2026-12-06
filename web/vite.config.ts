import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { resolve } from "path";

export default defineConfig({
  // Root-absolute, never "./": the SPA's routes go two segments deep
  // (/cluster/:id, /jobs/:id), and a relative base made a page loaded at one
  // of them ask for /cluster/assets/*.js — which the server answered with
  // index.html, so a reload or a pasted link rendered a blank page. The API is
  // already called at /api, so nothing is gained by being relocatable.
  base: "/",
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": resolve(__dirname, "./src"),
    },
  },
  server: {
    port: 3000,
    proxy: {
      "/api": "http://localhost:8100",
      "/sse": "http://localhost:8100",
      "/health": "http://localhost:8100",
    },
  },
  build: {
    outDir: "../spark_pulse/ui",
    emptyOutDir: true,
  },
});
