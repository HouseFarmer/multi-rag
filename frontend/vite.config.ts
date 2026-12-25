import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    host: true,
    port: 5173,
    // Windows 下的 bind mount 收不到 inotify 事件，不轮询会导致改代码后热更新不生效
    watch: {
      usePolling: true,
      interval: 300,
    },
    proxy: {
      "/api": "http://backend:8000",
    },
  },
  optimizeDeps: {
    include: ["pdfjs-dist"],
  },
  esbuild: {
    target: "esnext",
  },
});
