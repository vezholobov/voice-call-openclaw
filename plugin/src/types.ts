/**
 * Minimal standalone types for the Novofon voice-call plugin.
 *
 * Mirrors the subset of `@openclaw/voice-call` types that this plugin needs.
 * We deliberately do not depend on the voice-call extension so this plugin
 * can be installed and shipped as a single self-contained package.
 */

export type CallId = string;
export type ProviderCallId = string;

export type EndReason =
  | "completed"
  | "hangup-user"
  | "hangup-bot"
  | "timeout"
  | "error"
  | "failed"
  | "no-answer"
  | "busy"
  | "voicemail";

export interface BaseEvent {
  id: string;
  dedupeKey?: string;
  callId: string;
  providerCallId?: string;
  timestamp: number;
  direction?: "inbound" | "outbound";
  from?: string;
  to?: string;
}

export type NormalizedEvent =
  | (BaseEvent & { type: "call.initiated" })
  | (BaseEvent & { type: "call.ringing" })
  | (BaseEvent & { type: "call.answered" })
  | (BaseEvent & { type: "call.active" })
  | (BaseEvent & { type: "call.speaking"; text: string })
  | (BaseEvent & { type: "call.speech"; transcript: string; isFinal: boolean; confidence?: number })
  | (BaseEvent & { type: "call.silence"; durationMs: number })
  | (BaseEvent & { type: "call.dtmf"; digits: string })
  | (BaseEvent & { type: "call.ended"; reason: EndReason })
  | (BaseEvent & { type: "call.error"; error: string; retryable?: boolean });

export interface WebhookContext {
  headers: Record<string, string | string[] | undefined>;
  rawBody: string;
  url: string;
  method: "GET" | "POST" | "PUT" | "DELETE" | "PATCH";
  query?: Record<string, string | string[] | undefined>;
  remoteAddress?: string;
}

export interface WebhookVerificationResult {
  ok: boolean;
  reason?: string;
  isReplay?: boolean;
  verifiedRequestKey?: string;
}

export interface WebhookParseOptions {
  verifiedRequestKey?: string;
}

export interface ProviderWebhookParseResult {
  events: NormalizedEvent[];
  providerResponseBody?: string;
  providerResponseHeaders?: Record<string, string>;
  statusCode?: number;
}

export interface InitiateCallInput {
  callId: CallId;
  from: string;
  to: string;
  webhookUrl: string;
  clientState?: Record<string, string>;
  inlineTwiml?: string;
}

export interface InitiateCallResult {
  providerCallId: ProviderCallId;
  status: "initiated" | "queued";
}

export interface HangupCallInput {
  callId: CallId;
  providerCallId: ProviderCallId;
  reason: EndReason;
}

export interface PlayTtsInput {
  callId: CallId;
  providerCallId: ProviderCallId;
  text: string;
  voice?: string;
  locale?: string;
}

export interface StartListeningInput {
  callId: CallId;
  providerCallId: ProviderCallId;
  language?: string;
  turnToken?: string;
}

export interface StopListeningInput {
  callId: CallId;
  providerCallId: ProviderCallId;
}

export interface GetCallStatusInput {
  providerCallId: ProviderCallId;
}

export interface GetCallStatusResult {
  status: string;
  isTerminal: boolean;
  isUnknown?: boolean;
}

export interface VoiceCallProvider {
  readonly name: string;
  verifyWebhook(ctx: WebhookContext): WebhookVerificationResult;
  parseWebhookEvent(
    ctx: WebhookContext,
    options?: WebhookParseOptions,
  ): ProviderWebhookParseResult;
  initiateCall(input: InitiateCallInput): Promise<InitiateCallResult>;
  hangupCall(input: HangupCallInput): Promise<void>;
  playTts(input: PlayTtsInput): Promise<void>;
  startListening(input: StartListeningInput): Promise<void>;
  stopListening(input: StopListeningInput): Promise<void>;
  getCallStatus(input: GetCallStatusInput): Promise<GetCallStatusResult>;
  subscribe?(listener: (evt: NormalizedEvent) => void): () => void;
  shutdown?(): Promise<void>;
}