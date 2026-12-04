# Observe Application Behavior

## Observability Architecture

The backend consolidates OpenTelemetry logging, tracing, and metrics in [`voice_agent/app/backend/telemetry.py`](../../voice_agent/app/backend/telemetry.py) and exports to one or more configured destinations via `TELEMETRY_SCENARIO`:

- **[.NET Aspire Dashboard](https://learn.microsoft.com/dotnet/aspire/fundamentals/dashboard/overview)** (`aspire_dashboard` via OTLP gRPC)
- **[Application Insights](https://learn.microsoft.com/azure/azure-monitor/app/app-insights-overview)** (`application_insights` via Azure Monitor Exporter)
- **Console output** (`console`) or disabled (`none`)

### Built-in PII & Secret Redaction
- `SecretRedactingFilter` strips `Authorization: Bearer ...` tokens and `voice-ticket.<ticket>` WebSocket subprotocol headers from all application logs.
- `PiiRedactingSpanProcessor` scrubs sensitive attribute keys (`authorization`, `token`, `ticket`, `api-key`, `email`, `phone`) and email/card patterns before spans leave the process.

### Key Spans & Metrics
- **Traces:**
  - `gpt_live.webrtc.create` and `gpt_live.sideband.attach`
  - `gpt_live.delegation` (client delegation lifecycle with `snapshot_rev`)
  - `decision.evaluate` (`Microsoft-Decision-1.1` latency, operation, model, question count)
  - `domain_worker.run` and `tool.execute` (per-domain Responses API function calls)
- **Metrics:**
  - `decision.evaluate.duration_ms` & `decision.evaluate.count`
  - `gpt_live.session.usage_seconds` (final cumulative audio seconds reported on `session.closed`)

---

## Deployed Observability Resources

### Aspire Dashboard (Internal-Only in Production)
In Azure (`voice_agent/app/infra/main.bicep`), the `aspire-dashboard` Container App is deployed with **`external: false`** (VNet/environment-internal ingress only) and **`DOTNET_DASHBOARD_UNSECURED_ALLOW_ANONYMOUS=false`** so telemetry is never exposed publicly. Access it via VNet/VPN or Container Apps port-forwarding with an authenticated dashboard token.

### Application Insights
Production traces, metrics, and redacted logs are shipped to Azure Monitor Application Insights for long-term querying, alerting, and KQL analysis.

---

## Local Observability Setup

To inspect traces locally using Aspire Dashboard:

1. Start a local Aspire Dashboard container bound strictly to loopback (`127.0.0.1`):

   ```bash
   docker run --rm -d \
     -p 127.0.0.1:18888:18888 \
     -p 127.0.0.1:4317:18889 \
     --name aspire-dashboard \
     mcr.microsoft.com/dotnet/aspire-dashboard:9.0
   ```

   Retrieve the generated login URL and browser token from `docker logs aspire-dashboard`.

2. Update `voice_agent/app/backend/.env`:

   ```bash
   TELEMETRY_SCENARIO=console,aspire_dashboard
   ASPIRE_DASHBOARD_ENDPOINT=http://127.0.0.1:4317
   ```

3. Run a conversation (for example: check your hotel stay, propose a Suite upgrade, click **Confirm** on screen, then ask about your flight or upload a boarding pass photo) and inspect the trace waterfall in Aspire Dashboard:

![Logs](../../media/aspire_dashboard_logs.png)
![Trace Details](../../media/aspire_dashboard_trace_details.png)
![Traces](../../media/aspire_dashboard_traces.png)
![Metrics](../../media/aspire_dashboard_metrics.png)

---
#### Navigation: [Home](../../README.md) | [Previous Section](../02_setup/README.md) | [Next Section](../04_explore/README.md)