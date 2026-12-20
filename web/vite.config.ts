import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In development the console runs on Vite's server and proxies the API, so the browser sees
// one origin, as it does behind Caddy in the Compose stack.
const api = process.env.COPILOT_API ?? "http://localhost:8000";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: { alias: { "@": path.resolve(import.meta.dirname, "src") } },
  server: { port: 5173, proxy: { "/v1": { target: api, changeOrigin: true } } },
  build: { outDir: "dist", sourcemap: true, chunkSizeWarningLimit: 1500 },
});
