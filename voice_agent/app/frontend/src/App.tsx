import { ChangeEvent, useEffect, useRef, useState } from "react";
import {
    AlertTriangle,
    CheckCircle2,
    ImagePlus,
    Mic,
    PhoneOff,
    ShieldCheck,
    UserCheck,
    Volume2,
    VolumeX,
    XCircle,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { GroundingFiles } from "@/components/ui/grounding-files";
import GroundingFileView from "@/components/ui/grounding-file-view";
import StatusMessage from "@/components/ui/status-message";
import type { RuntimeConfig } from "@/env";
import { useGptLiveWebRTC } from "@/hooks/useGptLiveWebRTC";
import { fetchAuthProfile, requestDevLocalToken, signInWithEntra } from "@/lib/auth";
import { loadRuntimeConfig } from "@/lib/config";
import type { AuthProfile, GroundingFile } from "@/types";
import logo from "./assets/logo.svg";

const DOMAIN_LABELS: Record<string, string> = {
    flight_agent: "Airline Support (Maya)",
    hotel_agent: "Hotel Support (Anna)",
    general_or_unclear: "General Concierge",
    human_handoff: "Human Specialist Handoff",
};

function App() {
    const [runtimeConfig, setRuntimeConfig] = useState<RuntimeConfig | null>(null);
    const [accessToken, setAccessToken] = useState<string | null>(null);
    const [authProfile, setAuthProfile] = useState<AuthProfile | null>(null);
    const [authError, setAuthError] = useState<string | null>(null);
    const [selectedPersona, setSelectedPersona] = useState<"alice" | "bob">("alice");
    const [manualBearer, setManualBearer] = useState<string>("");
    const [selectedFile, setSelectedFile] = useState<GroundingFile | null>(null);
    const [imageCaption, setImageCaption] = useState<string>("");
    const [imageUploadError, setImageUploadError] = useState<string | null>(null);
    const [isUploadingImage, setIsUploadingImage] = useState<boolean>(false);

    useEffect(() => {
        let active = true;
        (async () => {
            const cfg = await loadRuntimeConfig();
            if (!active) return;
            setRuntimeConfig(cfg);
            if (cfg.authMode === "dev_local") {
                try {
                    const tok = await requestDevLocalToken("alice", cfg.apiBaseUrl);
                    if (!active) return;
                    setAccessToken(tok.access_token);
                    const profile = await fetchAuthProfile(tok.access_token, cfg.apiBaseUrl);
                    if (active) setAuthProfile(profile);
                } catch (err) {
                    if (active) setAuthError(err instanceof Error ? err.message : "Local sign-in failed.");
                }
            } else {
                const profile = await fetchAuthProfile(null, cfg.apiBaseUrl);
                if (active && profile) {
                    setAuthProfile(profile);
                }
            }
        })();
        return () => {
            active = false;
        };
    }, []);

    const {
        status,
        sessionId,
        activeDomain,
        isMuted,
        errorMessage,
        securityNotice,
        escalationNotice,
        transcripts,
        decision,
        groundingFiles,
        pendingProposal,
        actionFeedback,
        imageAnalysis,
        audioElementRef,
        startSession,
        stopSession,
        toggleMute,
        confirmPendingAction,
        cancelPendingAction,
        uploadImage,
    } = useGptLiveWebRTC({
        accessToken,
        apiBaseUrl: runtimeConfig?.apiBaseUrl ?? "",
    });

    const isConnected = status === "connected";
    const isBusy = status === "connecting" || status === "closing";
    const transcriptScrollRef = useRef<HTMLDivElement | null>(null);

    useEffect(() => {
        if (transcriptScrollRef.current) {
            transcriptScrollRef.current.scrollTop = transcriptScrollRef.current.scrollHeight;
        }
    }, [transcripts]);

    const handleSwitchDevPersona = async (persona: "alice" | "bob") => {
        if (!runtimeConfig || runtimeConfig.authMode !== "dev_local") return;
        setAuthError(null);
        if (isConnected) {
            await stopSession();
        }
        try {
            const tok = await requestDevLocalToken(persona, runtimeConfig.apiBaseUrl);
            setSelectedPersona(persona);
            setAccessToken(tok.access_token);
            const profile = await fetchAuthProfile(tok.access_token, runtimeConfig.apiBaseUrl);
            setAuthProfile(profile);
        } catch (err) {
            setAuthError(err instanceof Error ? err.message : "Failed to switch persona.");
        }
    };

    const handleSignInEntra = async () => {
        if (!runtimeConfig) return;
        setAuthError(null);
        try {
            const token = await signInWithEntra(runtimeConfig);
            const profile = await fetchAuthProfile(token, runtimeConfig.apiBaseUrl);
            if (!profile) {
                setAuthError("Signed-in Microsoft Entra account is not mapped to a customer entitlement.");
                return;
            }
            setAccessToken(token);
            setAuthProfile(profile);
        } catch (err) {
            setAuthError(err instanceof Error ? err.message : "Microsoft Entra sign-in failed.");
        }
    };

    const handleApplyEntraToken = async () => {
        if (!runtimeConfig || !manualBearer.trim()) return;
        setAuthError(null);
        const token = manualBearer.trim();
        const profile = await fetchAuthProfile(token, runtimeConfig.apiBaseUrl);
        if (!profile) {
            setAuthError("Token could not be verified or is not mapped to a customer account.");
            return;
        }
        setAccessToken(token);
        setAuthProfile(profile);
        setManualBearer("");
    };

    const handleImageSelected = async (event: ChangeEvent<HTMLInputElement>) => {
        const file = event.target.files?.[0];
        event.target.value = "";
        if (!file) return;
        setImageUploadError(null);
        setIsUploadingImage(true);
        try {
            await uploadImage(file, imageCaption);
            setImageCaption("");
        } catch (err) {
            setImageUploadError(err instanceof Error ? err.message : "Unable to analyze image.");
        } finally {
            setIsUploadingImage(false);
        }
    };

    const urgencyTone =
        (decision?.urgency_score ?? 0) >= 3
            ? "bg-red-100 text-red-800 border-red-300"
            : (decision?.urgency_score ?? 0) === 2
              ? "bg-amber-100 text-amber-800 border-amber-300"
              : "bg-slate-100 text-slate-700 border-slate-300";

    return (
        <div className="flex min-h-screen flex-col bg-slate-50 text-slate-900">
            <audio ref={audioElementRef} autoPlay playsInline className="hidden" />

            <header className="border-b border-slate-200 bg-white px-6 py-4">
                <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-4">
                    <div className="flex items-center gap-3">
                        <img src={logo} alt="Azure logo" className="h-10 w-10" />
                        <div>
                            <h1 className="text-lg font-semibold tracking-tight text-slate-900">
                                Contoso Travel AI Customer Service
                            </h1>
                            <p className="text-xs text-slate-500">
                                Full-Duplex GPT-Live WebRTC · Microsoft-Decision-1.1 Routing &amp; Guardrails
                            </p>
                        </div>
                    </div>

                    <div className="flex flex-wrap items-center gap-3">
                        {authProfile ? (
                            <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-200 bg-emerald-50 px-3 py-1 text-xs font-medium text-emerald-800">
                                <UserCheck className="h-3.5 w-3.5" />
                                {authProfile.display_name} (ID {authProfile.customer_id})
                            </span>
                        ) : (
                            <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-200 bg-amber-50 px-3 py-1 text-xs font-medium text-amber-800">
                                <ShieldCheck className="h-3.5 w-3.5" />
                                Sign in required ({runtimeConfig?.authMode ?? "entra"})
                            </span>
                        )}

                        {runtimeConfig?.authMode === "dev_local" && (
                            <div className="flex items-center gap-1 rounded-md border border-slate-200 bg-slate-100 p-1 text-xs">
                                <button
                                    type="button"
                                    onClick={() => handleSwitchDevPersona("alice")}
                                    className={`rounded px-2.5 py-1 font-medium transition ${
                                        selectedPersona === "alice"
                                            ? "bg-white text-slate-900 shadow-sm"
                                            : "text-slate-600 hover:text-slate-900"
                                    }`}
                                >
                                    Alice (12345)
                                </button>
                                <button
                                    type="button"
                                    onClick={() => handleSwitchDevPersona("bob")}
                                    className={`rounded px-2.5 py-1 font-medium transition ${
                                        selectedPersona === "bob"
                                            ? "bg-white text-slate-900 shadow-sm"
                                            : "text-slate-600 hover:text-slate-900"
                                    }`}
                                >
                                    Bob (67890)
                                </button>
                            </div>
                        )}
                    </div>
                </div>
            </header>

            <main className="mx-auto grid w-full max-w-6xl flex-grow grid-cols-1 gap-6 px-6 py-6 lg:grid-cols-12">
                {/* Left / Main Column: Voice Controls, Decision 1.1 Telemetry, Live Transcripts */}
                <div className="flex flex-col gap-6 lg:col-span-7">
                    {runtimeConfig?.authMode === "entra" && !authProfile && (
                        <Card className="border-amber-200 bg-amber-50/70">
                            <CardHeader className="pb-3">
                                <CardTitle className="text-base">Microsoft Entra ID Sign-In Required</CardTitle>
                                <CardDescription>
                                    Sign in with Microsoft Entra ID to bind this session to your verified customer account.
                                </CardDescription>
                            </CardHeader>
                            <CardContent className="space-y-3">
                                {runtimeConfig.entraClientId && runtimeConfig.entraTenantId && runtimeConfig.entraScope && (
                                    <Button
                                        onClick={handleSignInEntra}
                                        className="w-full bg-indigo-600 text-white hover:bg-indigo-700"
                                    >
                                        <ShieldCheck className="mr-2 h-4 w-4" />
                                        Sign in with Microsoft
                                    </Button>
                                )}
                                <div className="flex gap-2">
                                    <input
                                        type="password"
                                        value={manualBearer}
                                        onChange={e => setManualBearer(e.target.value)}
                                        placeholder="Or paste a verified Microsoft Entra ID Bearer token"
                                        className="flex-1 rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
                                    />
                                    <Button onClick={handleApplyEntraToken} variant="outline">
                                        Verify Token
                                    </Button>
                                </div>
                            </CardContent>
                        </Card>
                    )}

                    {(authError || errorMessage || securityNotice || escalationNotice || actionFeedback) && (
                        <div className="space-y-2">
                            {authError && (
                                <div className="rounded-md border border-red-200 bg-red-50 px-4 py-2.5 text-sm text-red-800">
                                    {authError}
                                </div>
                            )}
                            {errorMessage && (
                                <div className="rounded-md border border-red-200 bg-red-50 px-4 py-2.5 text-sm text-red-800">
                                    {errorMessage}
                                </div>
                            )}
                            {securityNotice && (
                                <div className="flex items-center gap-2 rounded-md border border-amber-300 bg-amber-50 px-4 py-2.5 text-sm text-amber-900">
                                    <AlertTriangle className="h-4 w-4 shrink-0" />
                                    {securityNotice}
                                </div>
                            )}
                            {escalationNotice && (
                                <div className="flex items-center gap-2 rounded-md border border-red-300 bg-red-50 px-4 py-2.5 text-sm text-red-900">
                                    <AlertTriangle className="h-4 w-4 shrink-0" />
                                    {escalationNotice}
                                </div>
                            )}
                            {actionFeedback && (
                                <div className="flex items-center gap-2 rounded-md border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-sm text-emerald-900">
                                    <CheckCircle2 className="h-4 w-4 shrink-0" />
                                    {actionFeedback}
                                </div>
                            )}
                        </div>
                    )}

                    {/* Voice Session Controls & Decision 1.1 Telemetry Bar */}
                    <Card>
                        <CardHeader className="pb-4">
                            <div className="flex flex-wrap items-center justify-between gap-2">
                                <div>
                                    <CardTitle className="text-xl">Live Voice Session</CardTitle>
                                    <CardDescription>
                                        Speak naturally—interrupt anytime while backend agents check your account.
                                    </CardDescription>
                                </div>
                                <div className="flex flex-wrap items-center gap-2 text-xs">
                                    <span className="rounded-full border border-indigo-200 bg-indigo-50 px-3 py-1 font-medium text-indigo-800">
                                        {DOMAIN_LABELS[activeDomain] ?? activeDomain}
                                    </span>
                                    {decision && (
                                        <>
                                            <span className="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-slate-700">
                                                Conf: {Math.round(decision.confidence * 100)}%
                                            </span>
                                            <span className={`rounded-full border px-2.5 py-1 font-medium ${urgencyTone}`}>
                                                {decision.urgency_label}
                                            </span>
                                            <span className="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-slate-500">
                                                {Math.round(decision.latency_ms)} ms
                                            </span>
                                        </>
                                    )}
                                </div>
                            </div>
                        </CardHeader>
                        <CardContent className="flex flex-col items-center gap-4">
                            <div className="flex flex-wrap items-center justify-center gap-3">
                                {!isConnected ? (
                                    <Button
                                        onClick={startSession}
                                        disabled={!authProfile || isBusy}
                                        className="h-12 w-60 bg-indigo-600 text-white hover:bg-indigo-700"
                                        aria-label="Start conversation"
                                    >
                                        <Mic className="mr-2 h-5 w-5" />
                                        {status === "connecting" ? "Connecting..." : "Start conversation"}
                                    </Button>
                                ) : (
                                    <>
                                        <Button
                                            onClick={stopSession}
                                            disabled={isBusy}
                                            className="h-12 w-52 bg-red-600 text-white hover:bg-red-700"
                                            aria-label="End conversation"
                                        >
                                            <PhoneOff className="mr-2 h-4 w-4" />
                                            End conversation
                                        </Button>
                                        <Button
                                            onClick={toggleMute}
                                            variant="outline"
                                            className="h-12 px-5"
                                            aria-label={isMuted ? "Unmute microphone" : "Mute microphone"}
                                        >
                                            {isMuted ? (
                                                <>
                                                    <VolumeX className="mr-2 h-4 w-4 text-red-600" />
                                                    Unmute
                                                </>
                                            ) : (
                                                <>
                                                    <Volume2 className="mr-2 h-4 w-4 text-emerald-600" />
                                                    Mute Mic
                                                </>
                                            )}
                                        </Button>
                                    </>
                                )}
                            </div>
                            <StatusMessage isRecording={isConnected && !isMuted} />
                            {sessionId && (
                                <p className="text-xs text-slate-400">
                                    Active session ID: <code className="font-mono">{sessionId.slice(0, 12)}…</code>
                                </p>
                            )}
                        </CardContent>
                    </Card>

                    {/* Interleaved Speaker Transcript */}
                    <Card className="flex-grow">
                        <CardHeader className="pb-3">
                            <CardTitle className="text-lg">Live Transcript</CardTitle>
                            <CardDescription>
                                Isolated user and assistant speaker timelines from the active session.
                            </CardDescription>
                        </CardHeader>
                        <CardContent>
                            <div ref={transcriptScrollRef} className="max-h-96 space-y-3 overflow-y-auto pr-1">
                                {transcripts.length === 0 ? (
                                    <p className="py-8 text-center text-sm text-slate-400">
                                        Start a conversation to see real-time speaker transcripts here.
                                    </p>
                                ) : (
                                    transcripts.map(item => (
                                        <div
                                            key={item.id}
                                            className={`rounded-lg px-3.5 py-2.5 text-sm ${
                                                item.role === "user"
                                                    ? "ml-8 border border-indigo-200 bg-indigo-50 text-indigo-950"
                                                    : item.role === "system"
                                                      ? "border border-emerald-200 bg-emerald-50 text-emerald-900"
                                                      : "mr-8 border border-slate-200 bg-white text-slate-800"
                                            }`}
                                        >
                                            <div
                                                className={`mb-1 flex items-center justify-between text-xs ${
                                                    item.role === "user"
                                                        ? "text-indigo-700"
                                                        : item.role === "system"
                                                          ? "text-emerald-800"
                                                          : "text-slate-600"
                                                }`}
                                            >
                                                <span className="font-semibold uppercase tracking-wide">
                                                    {item.role === "user"
                                                        ? "You"
                                                        : item.role === "system"
                                                          ? "Verified Action"
                                                          : "Agent"}
                                                </span>
                                                <span>{item.timestamp}</span>
                                            </div>
                                            <p className="whitespace-pre-wrap leading-relaxed">{item.text}</p>
                                        </div>
                                    ))
                                )}
                            </div>
                        </CardContent>
                    </Card>
                </div>

                {/* Right Column: Authoritative Confirmation Card, Multimodal Upload, Grounding Files */}
                <div className="flex flex-col gap-6 lg:col-span-5">
                    {/* Out-of-Band Authoritative Pending Action Card */}
                    <Card
                        className={
                            pendingProposal?.highlighted
                                ? "border-2 border-indigo-500 bg-indigo-50/40 shadow-md"
                                : "border-slate-200"
                        }
                    >
                        <CardHeader className="pb-3">
                            <CardTitle className="flex items-center gap-2 text-lg">
                                <ShieldCheck className="h-5 w-5 text-indigo-600" />
                                Booking Change Confirmation
                            </CardTitle>
                            <CardDescription>
                                High-impact booking changes require explicit on-screen approval before committing.
                            </CardDescription>
                        </CardHeader>
                        <CardContent>
                            {pendingProposal ? (
                                <div className="space-y-4">
                                    <div className="rounded-md border border-slate-200 bg-white p-3.5 text-sm">
                                        <p className="mb-2 font-semibold text-slate-900">
                                            {String(pendingProposal.summary.title || "Confirm Modification")}
                                        </p>
                                        <dl className="grid grid-cols-2 gap-x-2 gap-y-1.5 text-xs">
                                            {Object.entries(pendingProposal.summary)
                                                .filter(([k]) => k !== "title")
                                                .map(([k, v]) => (
                                                    <div key={k} className="contents">
                                                        <dt className="font-medium capitalize text-slate-500">
                                                            {k.replace(/_/g, " ")}
                                                        </dt>
                                                        <dd className="text-right font-mono text-slate-800">
                                                            {k === "quoted_fee" ? `$${v}` : String(v)}
                                                        </dd>
                                                    </div>
                                                ))}
                                        </dl>
                                    </div>
                                    <div className="flex gap-2">
                                        <Button
                                            onClick={() => confirmPendingAction(pendingProposal.proposal_id)}
                                            className="flex-1 bg-emerald-600 text-white hover:bg-emerald-700"
                                        >
                                            <CheckCircle2 className="mr-2 h-4 w-4" />
                                            Confirm Change (${pendingProposal.quoted_fee})
                                        </Button>
                                        <Button
                                            onClick={() => cancelPendingAction(pendingProposal.proposal_id)}
                                            variant="outline"
                                            className="border-slate-300 text-slate-700"
                                        >
                                            <XCircle className="mr-1.5 h-4 w-4" />
                                            Cancel
                                        </Button>
                                    </div>
                                </div>
                            ) : (
                                <p className="text-sm text-slate-400">
                                    No pending booking changes. When you ask to modify a flight or hotel stay, your quote
                                    and Confirm controls appear here.
                                </p>
                            )}
                        </CardContent>
                    </Card>

                    {/* Multimodal Document / Photo Upload */}
                    <Card>
                        <CardHeader className="pb-3">
                            <CardTitle className="flex items-center gap-2 text-lg">
                                <ImagePlus className="h-5 w-5 text-indigo-600" />
                                Multimodal Document &amp; Photo Upload
                            </CardTitle>
                            <CardDescription>
                                Share a boarding pass, hotel confirmation, or room photo (PNG, JPEG, WEBP, max 4 MB).
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="space-y-3">
                            <input
                                type="text"
                                value={imageCaption}
                                onChange={e => setImageCaption(e.target.value)}
                                placeholder="Optional note (e.g., boarding pass or room issue)"
                                disabled={!isConnected || isUploadingImage}
                                className="w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm disabled:bg-slate-100"
                            />
                            <label
                                className={`flex cursor-pointer items-center justify-center gap-2 rounded-md border border-dashed px-4 py-3 text-sm font-medium transition ${
                                    isConnected && !isUploadingImage
                                        ? "border-indigo-300 bg-indigo-50/50 text-indigo-700 hover:bg-indigo-50"
                                        : "cursor-not-allowed border-slate-200 bg-slate-100 text-slate-400"
                                }`}
                            >
                                <ImagePlus className="h-4 w-4" />
                                {isUploadingImage ? "Analyzing image..." : "Select PNG / JPEG / WEBP image"}
                                <input
                                    type="file"
                                    accept="image/png,image/jpeg,image/webp"
                                    disabled={!isConnected || isUploadingImage}
                                    onChange={handleImageSelected}
                                    className="hidden"
                                />
                            </label>
                            {imageUploadError && <p className="text-xs text-red-600">{imageUploadError}</p>}
                            {imageAnalysis && (
                                <div className="rounded-md border border-slate-200 bg-slate-50 p-3 text-xs text-slate-700">
                                    <div className="flex items-center justify-between font-medium text-slate-900">
                                        <span>Type: {imageAnalysis.document_or_issue_type.replace(/_/g, " ")}</span>
                                        <span>Severity: {imageAnalysis.severity_label}</span>
                                    </div>
                                    <div className="mt-1 flex items-center justify-between text-slate-500">
                                        <span>Routed to: {DOMAIN_LABELS[imageAnalysis.target_domain] ?? imageAnalysis.target_domain}</span>
                                        <span>
                                            {imageAnalysis.image_width}×{imageAnalysis.image_height} ({imageAnalysis.image_format})
                                        </span>
                                    </div>
                                </div>
                            )}
                        </CardContent>
                    </Card>

                    {/* Grounding Policy Citations */}
                    <GroundingFiles files={groundingFiles} onSelected={setSelectedFile} />
                </div>
            </main>

            <footer className="border-t border-slate-200 bg-white py-3 text-center text-xs text-slate-500">
                Built with Microsoft Foundry (gpt-live-1 &amp; Microsoft-Decision-1.1), Azure OpenAI Responses API, and
                Microsoft Entra ID
            </footer>
            <GroundingFileView groundingFile={selectedFile} onClosed={() => setSelectedFile(null)} />
        </div>
    );
}

export default App;
