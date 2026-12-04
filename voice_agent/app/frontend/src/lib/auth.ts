import { PublicClientApplication } from "@azure/msal-browser";
import type { RuntimeConfig } from "@/env";
import type { AuthProfile } from "@/types";

let msalInstance: PublicClientApplication | null = null;

async function getMsalInstance(cfg: RuntimeConfig): Promise<PublicClientApplication> {
    if (!msalInstance) {
        msalInstance = new PublicClientApplication({
            auth: {
                clientId: cfg.entraClientId,
                authority: `https://login.microsoftonline.com/${cfg.entraTenantId}`,
                redirectUri: window.location.origin,
            },
            cache: {
                cacheLocation: "sessionStorage",
            },
        });
        await msalInstance.initialize();
    }
    return msalInstance;
}

export async function signInWithEntra(cfg: RuntimeConfig): Promise<string> {
    if (!cfg.entraClientId || !cfg.entraTenantId || !cfg.entraScope) {
        throw new Error("Entra ID SPA configuration is incomplete.");
    }
    const pca = await getMsalInstance(cfg);
    const scopes = [cfg.entraScope];
    const loginResult = await pca.loginPopup({ scopes });
    const account = loginResult.account ?? pca.getAllAccounts()[0];
    if (!account) {
        throw new Error("No Microsoft Entra account returned after sign-in.");
    }
    const tokenRes = await pca.acquireTokenSilent({ account, scopes }).catch(() =>
        pca.acquireTokenPopup({ account, scopes })
    );
    return tokenRes.accessToken;
}

export function buildAuthHeaders(accessToken: string | null, extra?: Record<string, string>): Record<string, string> {
    const headers: Record<string, string> = { ...(extra ?? {}) };
    if (accessToken) {
        headers["Authorization"] = `Bearer ${accessToken}`;
    }
    return headers;
}

export async function fetchAuthProfile(accessToken: string | null, apiBaseUrl = ""): Promise<AuthProfile | null> {
    const resp = await fetch(`${apiBaseUrl}/api/auth/me`, {
        method: "GET",
        credentials: "same-origin",
        headers: buildAuthHeaders(accessToken),
    });
    if (!resp.ok) {
        return null;
    }
    return (await resp.json()) as AuthProfile;
}

export async function requestDevLocalToken(
    persona: "alice" | "bob",
    apiBaseUrl = ""
): Promise<{ access_token: string; display_name: string; persona: string }> {
    const resp = await fetch(`${apiBaseUrl}/api/dev/token`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ persona }),
    });
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({ message: "Unable to sign in with local persona." }));
        throw new Error(err.message || "Unable to sign in with local persona.");
    }
    return resp.json();
}
