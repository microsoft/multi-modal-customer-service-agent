// Same-origin BFF server: serves static React assets, /config.json, and reverse-proxies
// /api/* and /realtime (HTTP + WebSocket) to the internal backend Container App.
const http = require("http");
const express = require("express");
const path = require("path");
const { createProxyMiddleware } = require("http-proxy-middleware");

const app = express();
const port = Number(process.env.PORT || 3000);
const backendInternalUrl = (process.env.BACKEND_INTERNAL_URL || "http://127.0.0.1:8765").replace(/\/+$/, "");

app.disable("x-powered-by");

// Runtime frontend configuration without inline HTML script injection
app.get("/config.json", (_req, res) => {
  res.setHeader("Cache-Control", "no-store");
  res.json({
    authMode: process.env.AUTH_MODE || "entra",
    entraClientId: process.env.ENTRA_CLIENT_ID || "",
    entraTenantId: process.env.ENTRA_TENANT_ID || "",
    entraScope: process.env.ENTRA_SCOPE || "",
    apiBaseUrl: "",
  });
});

app.get("/health", (_req, res) => {
  res.json({ status: "ok" });
});

const apiProxy = createProxyMiddleware({
  target: backendInternalUrl,
  changeOrigin: true,
  ws: true,
  xfwd: true,
  logger: {
    info: () => {},
    warn: (msg) => console.warn("[bff-proxy]", msg),
    error: (msg) => console.error("[bff-proxy]", msg),
  },
});

const realtimeProxy = createProxyMiddleware({
  target: backendInternalUrl,
  changeOrigin: true,
  ws: true,
  xfwd: true,
  logger: {
    info: () => {},
    warn: (msg) => console.warn("[bff-ws-proxy]", msg),
    error: (msg) => console.error("[bff-ws-proxy]", msg),
  },
});

app.use("/api", apiProxy);
app.use("/realtime", realtimeProxy);

const distDir = path.join(__dirname, "dist");
app.use(express.static(distDir, { index: false }));

app.get("*", (_req, res) => {
  res.sendFile(path.join(distDir, "index.html"));
});

const server = http.createServer(app);
server.on("upgrade", (req, socket, head) => {
  if (req.url && req.url.startsWith("/api/")) {
    apiProxy.upgrade(req, socket, head);
  } else if (req.url && req.url.startsWith("/realtime")) {
    realtimeProxy.upgrade(req, socket, head);
  } else {
    socket.destroy();
  }
});

server.listen(port, () => {
  console.log(`Frontend BFF listening on port ${port} -> ${backendInternalUrl}`);
});
