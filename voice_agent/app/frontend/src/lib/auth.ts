import type { AuthProfile } from "@/types";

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
