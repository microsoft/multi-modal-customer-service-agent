import path from "path";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const backendTarget = process.env.BACKEND_INTERNAL_URL || "http://127.0.0.1:8765";

export default defineConfig({
  plugins: [
    react(),
    {
      name: "runtime-config-dev",
      configureServer(server) {
        server.middlewares.use("/config.json", (_req, res) => {
          res.setHeader("Content-Type", "application/json");
          res.setHeader("Cache-Control", "no-store");
          res.end(
            JSON.stringify({
              authMode: process.env.AUTH_MODE || "dev_local",
              entraClientId: process.env.ENTRA_CLIENT_ID || "",
              entraTenantId: process.env.ENTRA_TENANT_ID || "",
              entraScope: process.env.ENTRA_SCOPE || "",
              apiBaseUrl: "",
            })
          );
        });
      },
    },
  ],
  server: {
    proxy: {
      "/api": {
        target: backendTarget,
        changeOrigin: true,
        ws: true,
      },
      "/realtime": {
        target: backendTarget,
        changeOrigin: true,
        ws: true,
      },
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: true,
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
});