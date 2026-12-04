export type GroundingFile = {
    id: string;
    name: string;
    content: string;
};

export type HistoryItem = {
    id: string;
    transcript: string;
    groundingFiles: GroundingFile[];
};

export type AuthProfile = {
    principal_id: string;
    customer_id: string;
    display_name: string;
    role: string;
};

export type TranscriptMessage = {
    id: string;
    role: "user" | "assistant" | "system";
    text: string;
    timestamp: string;
};

export type DecisionTelemetry = {
    domain: string;
    raw_domain: string;
    confidence: number;
    abstained: boolean;
    urgency_score: number;
    urgency_label: string;
    prompt_injection_flagged: boolean;
    ux_confirm_prompt_recommended: boolean;
    latency_ms: number;
};

export type PendingActionProposal = {
    proposal_id: string;
    domain: string;
    operation: string;
    resource_id: string;
    quoted_fee: number;
    status: string;
    expires_at: string;
    summary: Record<string, string | number>;
    highlighted?: boolean;
};

export type ImageAnalysisResult = {
    document_or_issue_type: string;
    document_confidence: number;
    severity_score: number;
    severity_label: string;
    severity_confidence: number;
    target_domain: string;
    target_domain_confidence: number;
    image_width: number;
    image_height: number;
    image_format: string;
    latency_ms: number;
};

export type SessionUpdateCommand = {
    type: "session.update";
    session: {
        turn_detection?: {
            type: "server_vad" | "none";
            threshold: 0.5;
            prefix_padding_ms: 300;
            silence_duration_ms: 200;
        };
        input_audio_transcription?: {
            model: "whisper-1";
        };
    };
};

export type InputAudioBufferAppendCommand = {
    type: "input_audio_buffer.append";
    audio: string;
};

export type InputAudioBufferClearCommand = {
    type: "input_audio_buffer.clear";
};

export type Message = {
    type: string;
};

export type ResponseAudioDelta = {
    type: "response.audio.delta";
    delta: string;
};

export type ResponseAudioTranscriptDelta = {
    type: "response.audio_transcript.delta";
    delta: string;
};

export type ResponseInputAudioTranscriptionCompleted = {
    type: "conversation.item.input_audio_transcription.completed";
    event_id: string;
    item_id: string;
    content_index: number;
    transcript: string;
};

export type ResponseDone = {
    type: "response.done";
    event_id: string;
    response: {
        id: string;
        output: { id: string; content?: { transcript: string; type: string }[] }[];
    };
};

export type ExtensionMiddleTierToolResponse = {
    type: "extension.middle_tier_tool.response";
    previous_item_id: string;
    tool_name: string;
    tool_result: string;
};

export type ToolResult = {
    sources: { chunk_id: string; title: string; chunk: string }[];
};
