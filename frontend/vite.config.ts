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
      // 默认指向 docker compose 里的后端服务名；
      // 本地直接跑后端（不经 docker）时用 VITE_API_TARGET 覆盖，例如 http://127.0.0.1:8010
      "/api": process.env.VITE_API_TARGET ?? "http://backend:8000",
    },
  },
  optimizeDeps: {
    include: ["pdfjs-dist"],
  },
  esbuild: {
    target: "esnext",
  },
});
