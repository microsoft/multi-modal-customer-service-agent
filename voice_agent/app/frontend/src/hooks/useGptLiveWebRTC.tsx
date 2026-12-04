import { useCallback, useEffect, useRef, useState } from "react";

import { buildAuthHeaders } from "@/lib/auth";
import type {
    DecisionTelemetry,
    GroundingFile,
    ImageAnalysisResult,
    PendingActionProposal,
    TranscriptMessage,
} from "@/types";

type ConnectionStatus = "idle" | "connecting" | "connected" | "closing" | "error";

type UseGptLiveOptions = {
    accessToken: string | null;
    apiBaseUrl?: string;
};

function makeId(): string {
    return typeof crypto !== "undefined" && crypto.randomUUID
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

async function waitForIceGathering(pc: RTCPeerConnection, timeoutMs = 2000): Promise<void> {
    if (pc.iceGatheringState === "complete") {
        return;
    }
    await new Promise<void>(resolve => {
        const timer = window.setTimeout(() => {
            pc.removeEventListener("icegatheringstatechange", onStateChange);
            resolve();
        }, timeoutMs);
        const onStateChange = () => {
            if (pc.iceGatheringState === "complete") {
                window.clearTimeout(timer);
                pc.removeEventListener("icegatheringstatechange", onStateChange);
                resolve();
            }
        };
        pc.addEventListener("icegatheringstatechange", onStateChange);
    });
}

export function useGptLiveWebRTC({ accessToken, apiBaseUrl = "" }: UseGptLiveOptions) {
    const [status, setStatus] = useState<ConnectionStatus>("idle");
    const [sessionId, setSessionId] = useState<string | null>(null);
    const [activeDomain, setActiveDomain] = useState<string>("hotel_agent");
    const [isMuted, setIsMuted] = useState<boolean>(false);
    const [errorMessage, setErrorMessage] = useState<string | null>(null);
    const [securityNotice, setSecurityNotice] = useState<string | null>(null);
    const [escalationNotice, setEscalationNotice] = useState<string | null>(null);
    const [transcripts, setTranscripts] = useState<TranscriptMessage[]>([]);
    const [decision, setDecision] = useState<DecisionTelemetry | null>(null);
    const [groundingFiles, setGroundingFiles] = useState<GroundingFile[]>([]);
    const [pendingProposal, setPendingProposal] = useState<PendingActionProposal | null>(null);
    const [actionFeedback, setActionFeedback] = useState<string | null>(null);
    const [imageAnalysis, setImageAnalysis] = useState<ImageAnalysisResult | null>(null);

    const pcRef = useRef<RTCPeerConnection | null>(null);
    const dcRef = useRef<RTCDataChannel | null>(null);
    const mediaStreamRef = useRef<MediaStream | null>(null);
    const audioElementRef = useRef<HTMLAudioElement | null>(null);
    const controlWsRef = useRef<WebSocket | null>(null);
    const sessionIdRef = useRef<string | null>(null);

    const appendTranscript = useCallback(
        (role: TranscriptMessage["role"], text: string, isDelta = false) => {
            if (!text || !text.trim()) {
                return;
            }
            const nowLabel = new Date().toLocaleTimeString([], {
                hour: "2-digit",
                minute: "2-digit",
                second: "2-digit",
            });
            setTranscripts(prev => {
                if (isDelta && prev.length > 0 && prev[prev.length - 1].role === role) {
                    const last = prev[prev.length - 1];
                    const hasEdgeSpace = /\s$/.test(last.text) || /^\s/.test(text);
                    const isPunct = /^[.,!?;:'")]/.test(text);
                    const merged = `${last.text}${hasEdgeSpace || isPunct ? "" : " "}${text}`;
                    return [...prev.slice(0, -1), { ...last, text: merged, timestamp: nowLabel }];
                }
                return [
                    ...prev,
                    {
                        id: makeId(),
                        role,
                        text: text.trim(),
                        timestamp: nowLabel,
                    },
                ];
            });
        },
        []
    );

    const teardownLocalMedia = useCallback(() => {
        if (controlWsRef.current) {
            try {
                controlWsRef.current.close();
            } catch {
                // ignore
            }
            controlWsRef.current = null;
        }
        if (dcRef.current) {
            try {
                dcRef.current.close();
            } catch {
                // ignore
            }
            dcRef.current = null;
        }
        if (pcRef.current) {
            try {
                pcRef.current.close();
            } catch {
                // ignore
            }
            pcRef.current = null;
        }
        if (mediaStreamRef.current) {
            mediaStreamRef.current.getTracks().forEach(t => t.stop());
            mediaStreamRef.current = null;
        }
        if (audioElementRef.current) {
            audioElementRef.current.srcObject = null;
        }
    }, []);

    const handleControlEvent = useCallback(
        (evt: Record<string, any>) => {
            switch (evt.type) {
                case "control.connected":
                    if (evt.active_domain) {
                        setActiveDomain(String(evt.active_domain));
                    }
                    break;
                case "transcript.user":
                    appendTranscript("user", String(evt.text || ""), Boolean(evt.is_delta ?? true));
                    break;
                case "transcript.assistant":
                    appendTranscript("assistant", String(evt.text || ""), Boolean(evt.is_delta ?? true));
                    break;
                case "assistant.commentary":
                    appendTranscript("assistant", String(evt.text || ""), false);
                    break;
                case "domain.changed":
                    if (evt.active_domain) {
                        setActiveDomain(String(evt.active_domain));
                    }
                    break;
                case "decision.updated":
                    setDecision({
                        domain: String(evt.domain || "general_or_unclear"),
                        raw_domain: String(evt.raw_domain || ""),
                        confidence: Number(evt.confidence || 0),
                        abstained: Boolean(evt.abstained),
                        urgency_score: Number(evt.urgency_score || 0),
                        urgency_label: String(evt.urgency_label || "Routine"),
                        prompt_injection_flagged: Boolean(evt.prompt_injection_flagged),
                        ux_confirm_prompt_recommended: Boolean(evt.ux_confirm_prompt_recommended),
                        latency_ms: Number(evt.latency_ms || 0),
                    });
                    break;
                case "grounding.sources": {
                    const sources = Array.isArray(evt.sources) ? evt.sources : [];
                    const mapped: GroundingFile[] = sources.map((s: any) => ({
                        id: String(s.chunk_id || makeId()),
                        name: String(s.title || s.chunk_id || "Policy Document"),
                        content: String(s.chunk || ""),
                    }));
                    setGroundingFiles(prev => {
                        const byId = new Map(prev.map(item => [item.id, item]));
                        for (const f of mapped) {
                            byId.set(f.id, f);
                        }
                        return Array.from(byId.values());
                    });
                    break;
                }
                case "pending_action.created":
                    if (evt.proposal) {
                        setPendingProposal({ ...(evt.proposal as PendingActionProposal), highlighted: false });
                        setActionFeedback(null);
                    }
                    break;
                case "pending_action.highlight":
                    setPendingProposal(prev =>
                        prev && prev.proposal_id === evt.proposal_id ? { ...prev, highlighted: true } : prev
                    );
                    break;
                case "pending_action.resolved":
                    setPendingProposal(null);
                    if (evt.status === "committed" && evt.outcome?.message) {
                        setActionFeedback(String(evt.outcome.message));
                        appendTranscript("system", String(evt.outcome.message));
                    } else if (evt.status === "cancelled") {
                        setActionFeedback("Booking modification proposal cancelled.");
                    }
                    break;
                case "image.analyzed":
                    if (evt.analysis) {
                        setImageAnalysis(evt.analysis as ImageAnalysisResult);
                    }
                    break;
                case "security.gate_triggered":
                    setSecurityNotice("Policy safety check blocked an unauthorized or out-of-scope instruction.");
                    break;
                case "escalation.requested":
                    setEscalationNotice(
                        `Priority human specialist escalation flagged (${String(evt.urgency_label || "Urgent")}).`
                    );
                    break;
                case "session.closed":
                    setStatus("idle");
                    break;
            }
        },
        [appendTranscript]
    );

    const startSession = useCallback(async () => {
        setErrorMessage(null);
        setSecurityNotice(null);
        setEscalationNotice(null);
        setActionFeedback(null);
        setStatus("connecting");

        try {
            const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            mediaStreamRef.current = stream;

            const pc = new RTCPeerConnection();
            pcRef.current = pc;

            stream.getAudioTracks().forEach(track => pc.addTrack(track, stream));

            pc.ontrack = event => {
                if (audioElementRef.current && event.streams[0]) {
                    audioElementRef.current.srcObject = event.streams[0];
                }
            };

            const dc = pc.createDataChannel("oai-events");
            dcRef.current = dc;

            const offer = await pc.createOffer();
            await pc.setLocalDescription(offer);
            await waitForIceGathering(pc);

            const localSdp = pc.localDescription?.sdp || offer.sdp;
            if (!localSdp) {
                throw new Error("Unable to create WebRTC SDP offer.");
            }

            const resp = await fetch(`${apiBaseUrl}/api/live/sessions`, {
                method: "POST",
                credentials: "same-origin",
                headers: buildAuthHeaders(accessToken, { "Content-Type": "application/json" }),
                body: JSON.stringify({ sdp: localSdp }),
            });
            if (!resp.ok) {
                const err = await resp.json().catch(() => ({ message: `Session start failed (HTTP ${resp.status}).` }));
                throw new Error(err.message || `Session start failed (HTTP ${resp.status}).`);
            }

            const data = await resp.json();
            await pc.setRemoteDescription({ type: "answer", sdp: data.sdp_answer });

            const sid = String(data.session_id);
            sessionIdRef.current = sid;
            setSessionId(sid);
            if (data.active_domain) {
                setActiveDomain(String(data.active_domain));
            }

            // Connect authenticated UI Control WebSocket via single-use Sec-WebSocket-Protocol ticket
            const wsScheme = window.location.protocol === "https:" ? "wss:" : "ws:";
            const controlUrl = `${wsScheme}//${window.location.host}/api/live/sessions/${encodeURIComponent(sid)}/events`;
            const ws = new WebSocket(controlUrl, [String(data.control_ws_protocol)]);
            controlWsRef.current = ws;
            ws.onmessage = msgEvent => {
                try {
                    const parsed = JSON.parse(msgEvent.data);
                    handleControlEvent(parsed);
                } catch {
                    // ignore malformed control frame
                }
            };
            ws.onerror = () => {
                setErrorMessage("Control event stream encountered a connection error.");
            };

            setIsMuted(false);
            setStatus("connected");
        } catch (err) {
            teardownLocalMedia();
            setStatus("error");
            setErrorMessage(err instanceof Error ? err.message : "Failed to start voice session.");
        }
    }, [accessToken, apiBaseUrl, handleControlEvent, teardownLocalMedia]);

    const stopSession = useCallback(async () => {
        const activeSid = sessionIdRef.current;
        setStatus("closing");
        if (activeSid) {
            try {
                await fetch(`${apiBaseUrl}/api/live/sessions/${encodeURIComponent(activeSid)}/close`, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: buildAuthHeaders(accessToken),
                });
            } catch {
                // proceed with local teardown
            }
        }
        teardownLocalMedia();
        sessionIdRef.current = null;
        setSessionId(null);
        setIsMuted(false);
        setStatus("idle");
    }, [accessToken, apiBaseUrl, teardownLocalMedia]);

    const toggleMute = useCallback(() => {
        const nextMuted = !isMuted;
        if (mediaStreamRef.current) {
            mediaStreamRef.current.getAudioTracks().forEach(track => {
                track.enabled = !nextMuted;
            });
        }
        if (dcRef.current && dcRef.current.readyState === "open") {
            dcRef.current.send(
                JSON.stringify({ type: nextMuted ? "session.input_audio.mute" : "session.input_audio.unmute" })
            );
        }
        setIsMuted(nextMuted);
    }, [isMuted]);

    const confirmPendingAction = useCallback(
        async (proposalId: string) => {
            const activeSid = sessionIdRef.current;
            if (!activeSid) {
                return;
            }
            const resp = await fetch(
                `${apiBaseUrl}/api/live/sessions/${encodeURIComponent(activeSid)}/actions/${encodeURIComponent(proposalId)}/confirm`,
                {
                    method: "POST",
                    credentials: "same-origin",
                    headers: buildAuthHeaders(accessToken, {
                        "Content-Type": "application/json",
                        "Idempotency-Key": makeId(),
                    }),
                    body: JSON.stringify({}),
                }
            );
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) {
                setErrorMessage(data.message || "Could not confirm booking change.");
                return;
            }
            setPendingProposal(null);
            if (data.message) {
                setActionFeedback(String(data.message));
            }
        },
        [accessToken, apiBaseUrl]
    );

    const cancelPendingAction = useCallback(
        async (proposalId: string) => {
            const activeSid = sessionIdRef.current;
            if (!activeSid) {
                return;
            }
            await fetch(
                `${apiBaseUrl}/api/live/sessions/${encodeURIComponent(activeSid)}/actions/${encodeURIComponent(proposalId)}/cancel`,
                {
                    method: "POST",
                    credentials: "same-origin",
                    headers: buildAuthHeaders(accessToken),
                }
            );
            setPendingProposal(null);
            setActionFeedback("Booking modification proposal cancelled.");
        },
        [accessToken, apiBaseUrl]
    );

    const uploadImage = useCallback(
        async (file: File, caption: string) => {
            const activeSid = sessionIdRef.current;
            if (!activeSid) {
                throw new Error("Start a voice session before uploading an image.");
            }
            if (file.size > 4 * 1024 * 1024) {
                throw new Error("Image exceeds the 4 MB maximum file size.");
            }
            if (!["image/png", "image/jpeg", "image/webp"].includes(file.type)) {
                throw new Error("Only PNG, JPEG, and WEBP images are supported.");
            }
            const form = new FormData();
            form.append("image", file);
            form.append("caption", caption);

            const resp = await fetch(`${apiBaseUrl}/api/live/sessions/${encodeURIComponent(activeSid)}/images`, {
                method: "POST",
                credentials: "same-origin",
                headers: buildAuthHeaders(accessToken),
                body: form,
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) {
                throw new Error(data.message || "Image upload failed.");
            }
            if (data.analysis) {
                setImageAnalysis(data.analysis as ImageAnalysisResult);
            }
            return data.analysis as ImageAnalysisResult;
        },
        [accessToken, apiBaseUrl]
    );

    useEffect(() => {
        return () => {
            teardownLocalMedia();
        };
    }, [teardownLocalMedia]);

    return {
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
    };
}
