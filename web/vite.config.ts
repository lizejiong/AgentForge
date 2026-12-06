import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "path";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": process.env.VITE_API_TARGET || "http://127.0.0.1:8765",
    },
  },
  build: {
    outDir: path.resolve(__dirname, "../src/agentforge/ui_dist"),
    emptyOutDir: true,
  },
});
