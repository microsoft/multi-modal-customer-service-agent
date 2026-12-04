import type { RuntimeConfig } from "@/env";

const DEFAULT_CONFIG: RuntimeConfig = {
    authMode: "entra",
    entraClientId: "",
    entraTenantId: "",
    entraScope: "",
    apiBaseUrl: "",
};

export async function loadRuntimeConfig(): Promise<RuntimeConfig> {
    try {
        const resp = await fetch("/config.json", { cache: "no-store" });
        if (!resp.ok) {
            return DEFAULT_CONFIG;
        }
        const data = (await resp.json()) as Partial<RuntimeConfig>;
        return {
            authMode: data.authMode === "dev_local" ? "dev_local" : "entra",
            entraClientId: data.entraClientId ?? "",
            entraTenantId: data.entraTenantId ?? "",
            entraScope: data.entraScope ?? "",
            apiBaseUrl: (data.apiBaseUrl ?? "").replace(/\/+$/, ""),
        };
    } catch {
        return DEFAULT_CONFIG;
    }
}
