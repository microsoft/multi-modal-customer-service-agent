export interface RuntimeConfig {
    authMode: "entra" | "dev_local";
    entraClientId: string;
    entraTenantId: string;
    entraScope: string;
    apiBaseUrl: string;
}

export {};
    