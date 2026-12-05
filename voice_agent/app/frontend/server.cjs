// Same-origin BFF server: serves static React assets, /config.json, and reverse-proxies
// /api/* and /realtime (HTTP + WebSocket) to the internal backend Container App.
const fs = require("fs");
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

const backendProxy = createProxyMiddleware({
  target: backendInternalUrl,
  pathFilter: ["/api", "/realtime", "/readyz"],
  changeOrigin: true,
  ws: true,
  xfwd: true,
  logger: {
    info: () => {},
    warn: (msg) => console.warn("[bff-proxy]", msg),
    error: (msg) => console.error("[bff-proxy]", msg),
  },
});

// Mount at root with pathFilter so Express preserves /api/*, /realtime, and /readyz paths verbatim
app.use(backendProxy);

const distDir = path.join(__dirname, "dist");
const indexHtmlPath = path.join(distDir, "index.html");
const indexHtmlContent = fs.existsSync(indexHtmlPath)
  ? fs.readFileSync(indexHtmlPath, "utf8")
  : "<!doctype html><html><body>Frontend bundle not built.</body></html>";

app.use(express.static(distDir, { index: false }));

// Serve startup-cached SPA shell in memory (zero per-request filesystem reads)
app.get("*", (_req, res) => {
  res.setHeader("Cache-Control", "no-cache");
  res.type("html").send(indexHtmlContent);
});

const server = http.createServer(app);
server.on("upgrade", (req, socket, head) => {
  if (req.url && (req.url.startsWith("/api/") || req.url.startsWith("/realtime"))) {
    backendProxy.upgrade(req, socket, head);
  } else {
    socket.destroy();
  }
});

server.listen(port, () => {
  console.log(`Frontend BFF listening on port ${port} -> ${backendInternalUrl}`);
});
