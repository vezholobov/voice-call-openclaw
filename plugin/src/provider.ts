import crypto from "node:crypto";
import { EventEmitter } from "node:events";
import net from "node:net";
import type { NovofonConfig } from "./schema.js";
import type {
  EndReason,
  GetCallStatusInput,
  GetCallStatusResult,
  HangupCallInput,
  InitiateCallInput,
  InitiateCallResult,
  NormalizedEvent,
  PlayTtsInput,
  ProviderWebhookParseResult,
  StartListeningInput,
  StopListeningInput,
  VoiceCallProvider,
  WebhookContext,
  WebhookParseOptions,
  WebhookVerificationResult,
} from "./types.js";

/**
 * Novofon voice-call provider for OpenClaw.
 *
 * Architecture (route A — SIP trunk + Asterisk + AudioSocket bridge):
 *
 *   OpenClaw ──AMI──▶ Asterisk ◀──SIP── Novofon cloud ──SIP/RTP── caller
 *                    │
 *                    └──AudioSocket──▶ audiosocket_bridge.py ──▶ OpenAI Realtime
 *
 * - Outbound: `Action: Originate` to a `Local/{number}@dialplan-context/n`
 *   channel that runs the AudioSocket bridge on the new leg.
 * - Inbound: AMI `Newchannel` (PJSIP channels from `from-novofon` context)
 *   OR HTTP webhook delivered by Novofon "Уведомления о событиях" integration.
 * - TTS/STT: stubbed — audiosocket_bridge.py owns the realtime audio path.
 *   We expose SetVar toggles (`AUDIO_SOCKET_TTS_TEXT`, `AUDIO_SOCKET_STT_ACTIVE`)
 *   so the bridge can drive playback/listening on demand.
 */
export interface NovofonProviderOptions {
  skipWebhookIpAllowlist?: boolean;
}

interface AmiEvent {
  event: string;
  [key: string]: string | undefined;
}

interface AmiResponse {
  status: "Success" | "Error";
  response?: string;
  actionId?: string;
  message?: string;
}

interface KnownCall {
  callId: string;
  providerCallId: string;
  direction: "inbound" | "outbound";
  from: string;
  to: string;
  state: "initiated" | "ringing" | "answered" | "active" | "ended";
  endedReason?: EndReason;
  startedAt: number;
}

/** Normalize Russian mobile/landline numbers to E.164. */
export function normalizeE164Number(raw: string): string | null {
  const cleaned = raw.replace(/[^\d+]/g, "");
  if (!cleaned) return null;
  if (cleaned.startsWith("+")) {
    return /^\+\d{10,15}$/.test(cleaned) ? cleaned : null;
  }
  if (/^8\d{10}$/.test(cleaned)) {
    return "+7" + cleaned.slice(1);
  }
  if (/^7\d{10}$/.test(cleaned)) {
    return "+" + cleaned;
  }
  return null;
}

export function buildOriginateAction(
  config: NovofonConfig,
  input: InitiateCallInput,
): Record<string, string> {
  const toE164 = normalizeE164Number(input.to);
  if (!toE164) throw new Error(`novofon: invalid 'to' number: ${input.to}`);
  const fromE164 = normalizeE164Number(input.from);
  if (!fromE164) throw new Error(`novofon: invalid 'from' number: ${input.from}`);

  return {
    Action: "Originate",
    Channel: `PJSIP/${toE164}@${config.sipEndpoint}`,
    Application: "AudioSocket",
    Data: `${input.callId},${config.audioSocketHost}:${config.audioSocketPort}`,
    CallerID: fromE164,
    CallerIDNum: fromE164,
    Variable: `__${config.audioSocketVariable}_CALL_ID=${input.callId}`,
    Timeout: "30000",
    Async: "true",
  };
}

export class NovofonProvider implements VoiceCallProvider {
  readonly name = "novofon" as const;

  private readonly config: NovofonConfig;
  private readonly options: NovofonProviderOptions;
  private readonly events = new EventEmitter();
  private readonly calls = new Map<string, KnownCall>();

  private socket: net.Socket | null = null;
  private buffer = "";
  private actionSeq = 0;
  private pendingActions = new Map<string, (resp: AmiResponse) => void>();
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private closed = false;

  constructor(config: NovofonConfig, options: NovofonProviderOptions = {}) {
    this.config = config;
    this.options = options;
  }

  private async ensureAmi(): Promise<void> {
    if (this.socket && !this.socket.destroyed) return;
    if (!this.config.asteriskAmiSecret) {
      throw new Error("novofon: asteriskAmiSecret is required");
    }
    await this.connectAmi();
  }

  private connectAmi(): Promise<void> {
    return new Promise<void>((resolve, reject) => {
      const sock = net.createConnection(
        { host: this.config.asteriskHost, port: this.config.asteriskAmiPort },
        () => {
          this.sendAction(
            {
              Action: "Login",
              Username: this.config.asteriskAmiUser,
              Secret: this.config.asteriskAmiSecret!,
            },
            (resp) => {
              if (resp.status === "Success") {
                resolve();
              } else {
                reject(
                  new Error(
                    `AMI login failed: ${resp.message ?? resp.response ?? "unknown"}`,
                  ),
                );
              }
            },
          );
        },
      );
      sock.setKeepAlive(true, 30_000);
      sock.setEncoding("utf8");
      sock.on("data", (chunk: string) => this.onAmiData(chunk));
      sock.on("error", (err) => {
        this.events.emit("raw", { event: "error", message: err.message });
        this.scheduleReconnect();
      });
      sock.on("close", () => {
        this.events.emit("raw", { event: "closed" });
        this.scheduleReconnect();
      });
      this.socket = sock;
    });
  }

  private scheduleReconnect(): void {
    if (this.closed) return;
    if (this.reconnectTimer) return;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connectAmi().catch(() => {
        /* will retry on next event */
      });
    }, 5_000);
  }

  private onAmiData(chunk: string): void {
    this.buffer += chunk;
    let idx: number;
    while ((idx = this.buffer.indexOf("\r\n\r\n")) !== -1) {
      const frame = this.buffer.slice(0, idx);
      this.buffer = this.buffer.slice(idx + 4);
      this.handleAmiFrame(frame);
    }
  }

  private handleAmiFrame(frame: string): void {
    const fields = this.parseAmiFields(frame);
    // AMI event frames such as OriginateResponse legitimately contain both
    // Event and Response. Event semantics must win; otherwise asynchronous
    // originate failures are swallowed as unmatched action responses.
    if (fields.event) {
      this.events.emit("raw", fields as AmiEvent);
      this.handleAmiEvent(fields as AmiEvent);
      return;
    }
    if (fields.response) {
      const actionId = fields.actionid;
      if (actionId && this.pendingActions.has(actionId)) {
        this.pendingActions.get(actionId)!({
          status: fields.response === "Success" ? "Success" : "Error",
          response: fields.response,
          actionId,
          message: fields.message,
        });
        this.pendingActions.delete(actionId);
      }
    }
  }

  private parseAmiFields(frame: string): Record<string, string> {
    const out: Record<string, string> = {};
    for (const line of frame.split("\r\n")) {
      if (!line) continue;
      const colon = line.indexOf(": ");
      if (colon < 0) continue;
      const key = line.slice(0, colon);
      const value = line.slice(colon + 2);
      out[key] = value;
      out[key.toLowerCase()] = value;
    }
    return out;
  }

  private sendAction(
    action: Record<string, string>,
    reply?: (resp: AmiResponse) => void,
  ): void {
    if (!this.socket || this.socket.destroyed) {
      throw new Error("AMI socket not connected");
    }
    this.actionSeq += 1;
    const actionId = `novofon-${this.actionSeq}-${crypto.randomUUID().slice(0, 8)}`;
    const lines: string[] = [`ActionID: ${actionId}`];
    for (const [k, v] of Object.entries(action)) {
      lines.push(`${k}: ${v}`);
    }
    lines.push("", "");
    if (reply) this.pendingActions.set(actionId, reply);
    this.socket.write(lines.join("\r\n"));
  }

  private handleAmiEvent(evt: AmiEvent): void {
    switch (evt.event) {
      case "Newchannel": {
        const channel = evt.Channel ?? "";
        if (!channel.startsWith("PJSIP/")) return;
        const known = this.matchKnownCall(channel, evt);
        if (known) {
          known.state = "initiated";
          this.emitNormalized({
            id: crypto.randomUUID(),
            callId: known.callId,
            providerCallId: known.providerCallId,
            timestamp: Date.now(),
            type: "call.initiated",
            direction: known.direction,
            from: known.from,
            to: known.to,
          });
        }
        break;
      }
      case "DialBegin":
      case "Dial": {
        if (!evt.DestChannel?.startsWith("PJSIP/")) return;
        const known = this.calls.get(evt.DestChannel);
        if (known) {
          known.state = "ringing";
          this.emitNormalized({
            id: crypto.randomUUID(),
            callId: known.callId,
            providerCallId: known.providerCallId,
            timestamp: Date.now(),
            type: "call.ringing",
          });
        }
        break;
      }
      case "Answer": {
        const known = this.matchByChannel(evt.Channel);
        if (known) {
          known.state = "answered";
          this.emitNormalized({
            id: crypto.randomUUID(),
            callId: known.callId,
            providerCallId: known.providerCallId,
            timestamp: Date.now(),
            type: "call.answered",
          });
        }
        break;
      }
      case "BridgeEnter":
      case "BridgeStart": {
        const known = this.matchByChannel(evt.Channel);
        if (known) {
          known.state = "active";
          this.emitNormalized({
            id: crypto.randomUUID(),
            callId: known.callId,
            providerCallId: known.providerCallId,
            timestamp: Date.now(),
            type: "call.active",
          });
        }
        break;
      }
      case "OriginateResponse": {
        if ((evt.Response ?? "").toLowerCase() !== "failure") break;
        const known = this.matchByChannel(evt.Channel);
        if (!known) break;
        known.state = "ended";
        known.endedReason = "failed";
        this.emitNormalized({
          id: crypto.randomUUID(),
          callId: known.callId,
          providerCallId: known.providerCallId,
          timestamp: Date.now(),
          type: "call.ended",
          reason: "failed",
        });
        break;
      }
      case "Hangup": {
        const known = this.matchByChannel(evt.Channel);
        if (!known) return;
        known.state = "ended";
        known.endedReason = this.mapHangupCause(evt.Cause, evt.CauseTxt);
        this.emitNormalized({
          id: crypto.randomUUID(),
          callId: known.callId,
          providerCallId: known.providerCallId,
          timestamp: Date.now(),
          type: "call.ended",
          reason: known.endedReason,
        });
        break;
      }
      case "DTMF": {
        const known = this.matchByChannel(evt.Channel);
        if (known && evt.Digit) {
          this.emitNormalized({
            id: crypto.randomUUID(),
            callId: known.callId,
            providerCallId: known.providerCallId,
            timestamp: Date.now(),
            type: "call.dtmf",
            digits: evt.Digit,
          });
        }
        break;
      }
      default:
        break;
    }
  }

  private matchKnownCall(channel: string, evt: AmiEvent): KnownCall | null {
    if (this.calls.has(channel)) return this.calls.get(channel)!;
    const linkedid = evt.UniqueLinkedid ?? evt.Linkedid;
    if (linkedid) {
      for (const c of this.calls.values()) {
        if (c.providerCallId === linkedid) return c;
      }
    }
    return null;
  }

  private matchByChannel(channel?: string): KnownCall | null {
    if (!channel) return null;
    if (this.calls.has(channel)) return this.calls.get(channel)!;
    for (const c of this.calls.values()) {
      if (channel.startsWith(c.providerCallId.split(";")[0])) {
        return c;
      }
    }
    return null;
  }

  private mapHangupCause(cause?: string, causeTxt?: string): EndReason {
    const code = Number(cause);
    if (!Number.isNaN(code)) {
      switch (code) {
        case 16:
          return "completed";
        case 17:
        case 19:
          return "busy";
        case 18:
        case 20:
        case 21:
          return "no-answer";
        case 22:
        case 38:
        case 41:
        case 42:
        case 44:
        case 50:
        case 58:
        case 65:
          return "failed";
        case 31:
          return "voicemail";
        default:
          break;
      }
    }
    if (causeTxt) {
      const t = causeTxt.toLowerCase();
      if (t.includes("normal clearing") || t.includes("normal_clearing")) return "completed";
      if (t.includes("user busy")) return "busy";
      if (t.includes("no answer")) return "no-answer";
      if (t.includes("cancel")) return "hangup-bot";if (t.includes("reject")) return "busy";
    }
    return "completed";
  }

  private emitNormalized(evt: NormalizedEvent): void {
    this.events.emit("event", evt);
  }

  subscribe(listener: (evt: NormalizedEvent) => void): () => void {
    this.events.on("event", listener);
    return () => this.events.off("event", listener);
  }

  verifyWebhook(ctx: WebhookContext): WebhookVerificationResult {
    if (!this.options.skipWebhookIpAllowlist && ctx.remoteAddress) {
      const allowed = (this.config.webhookAllowFrom ?? []).some(
        (ip) => ip === ctx.remoteAddress,
      );
      if (!allowed) {
        return { ok: false, reason: `remoteAddress ${ctx.remoteAddress} not in webhookAllowFrom` };
      }
    }
    if (this.config.webhookSharedSecret) {
      const provided =
        (ctx.query?.token as string | undefined) ??
        (ctx.headers["x-novofon-secret"] as string | undefined) ??
        (ctx.headers["X-Novofon-Secret"] as string | undefined);
      if (provided !== this.config.webhookSharedSecret) {
        return { ok: false, reason: "webhook shared secret mismatch" };
      }
    }
    return { ok: true };
  }

  parseWebhookEvent(
    ctx: WebhookContext,
    options?: WebhookParseOptions,
  ): ProviderWebhookParseResult {
    let payload: Record<string, unknown>;
    try {
      payload = JSON.parse(ctx.rawBody) as Record<string, unknown>;
    } catch {
      return { events: [], statusCode: 400 };
    }

    const events: NormalizedEvent[] = [];
    const dedupeKey = options?.verifiedRequestKey;
    const eventName = (payload.event ?? payload.type) as string | undefined;
    const data = (payload.data ?? payload) as Record<string, unknown>;
    const callSessionId = (data.call_session_id ?? data.callSessionId) as string | undefined;
    const direction = (data.direction as string | undefined) === "in" ? "inbound" : "outbound";

    if (!eventName || !callSessionId) {
      return { events, statusCode: 200 };
    }

    const providerCallId = callSessionId;
    const from = ((data.virtual_phone_number as string | undefined) ?? "").replace(/\D/g, "");
    const to = ((data.contact_phone_number as string | undefined) ?? "").replace(/\D/g, "");
    const base = {
      id: crypto.randomUUID(),
      dedupeKey,
      callId: callSessionId,
      providerCallId,
      timestamp: Date.now(),
      direction: direction as "inbound" | "outbound",
      from,
      to,
    } as const;

    switch (eventName) {
      case "NOTIFY_START":
      case "NOTIFY_OUTGOING_START":
      case "NOTIFY_OUT_START":
        events.push({ ...base, type: "call.initiated" });
        break;
      case "NOTIFY_ANSWER":
        events.push({ ...base, type: "call.answered" });
        break;
      case "NOTIFY_END":
      case "NOTIFY_OUTGOING_END":
      case "NOTIFY_OUT_END":
      case "NOTIFY_EXTERNAL_CALL_END": {
        const reason = this.mapNovofonEndReason(
          (data.status as string | undefined) ??
            (data.call_status as string | undefined),
        );
        events.push({ ...base, type: "call.ended", reason });
        break;
      }
      case "NOTIFY_TRANSFER":
        events.push({ ...base, type: "call.active" });
        break;
      case "NOTIFY_RECORD":
      case "NOTIFY_TAG":
      case "NOTIFY_INTERNAL":
        break;
      default:
        return { events: [], statusCode: 200 };
    }

    return { events, statusCode: 200 };
  }

  private mapNovofonEndReason(status?: string): EndReason {
    if (!status) return "completed";
    const s = status.toLowerCase();
    if (s.includes("answer")) return "hangup-user";
    if (s.includes("cancel")) return "hangup-bot";
    if (s.includes("busy")) return "busy";
    if (s.includes("no answer") || s.includes("no-answer")) return "no-answer";
    if (s.includes("voicemail")) return "voicemail";
    if (s.includes("fail") || s.includes("error")) return "failed";
    return "completed";
  }

  async initiateCall(input: InitiateCallInput): Promise<InitiateCallResult> {
    await this.ensureAmi();

    const toE164 = normalizeE164Number(input.to);
    if (!toE164) throw new Error(`novofon: invalid 'to' number: ${input.to}`);
    const fromE164 = normalizeE164Number(input.from);
    if (!fromE164) throw new Error(`novofon: invalid 'from' number: ${input.from}`);

    const action = buildOriginateAction(this.config, {
      ...input,
      from: fromE164,
      to: toE164,
    });
    const channelId = action.Channel;

    const reply = await new Promise<AmiResponse>((resolve, reject) => {
      try {
        this.sendAction(action, (resp) => resolve(resp));
      } catch (err) {
        reject(err);
      }
    });

    if (reply.status !== "Success") {
      throw new Error(
        `novofon: AMI Originate failed: ${reply.message ?? reply.response ?? "unknown"}`,
      );
    }

    this.calls.set(channelId, {
      callId: input.callId,
      providerCallId: channelId,
      direction: "outbound",
      from: fromE164,
      to: toE164,
      state: "initiated",
      startedAt: Date.now(),
    });

    return { providerCallId: channelId, status: "initiated" };
  }

  async hangupCall(input: HangupCallInput): Promise<void> {
    await this.ensureAmi();

    const reply = await new Promise<AmiResponse>((resolve) => {
      this.sendAction(
        {
          Action: "Hangup",
          Channel: input.providerCallId,
          Cause: "16",
        },
        (resp) => resolve(resp),
      );
    });
    if (reply.status !== "Success") {
      this.events.emit("raw", {
        event: "hangup-warning",
        message: reply.message ?? reply.response ?? "unknown",
      });
    }
    this.calls.delete(input.providerCallId);
  }

  async playTts(input: PlayTtsInput): Promise<void> {
    await this.ensureAmi();
    await new Promise<AmiResponse>((resolve) => {
      this.sendAction(
        {
          Action: "SetVar",
          Channel: input.providerCallId,
          Variable: `${this.config.audioSocketVariable}_TTS_TEXT`,
          Value: input.text,
        },
        (resp) => resolve(resp),
      );
    });
  }

  async startListening(input: StartListeningInput): Promise<void> {
    await this.ensureAmi();
    await new Promise<AmiResponse>((resolve) => {
      this.sendAction(
        {
          Action: "SetVar",
          Channel: input.providerCallId,
          Variable: `${this.config.audioSocketVariable}_STT_ACTIVE`,
          Value: "1",
        },
        (resp) => resolve(resp),
      );
    });
  }

  async stopListening(input: StopListeningInput): Promise<void> {
    await this.ensureAmi();
    await new Promise<AmiResponse>((resolve) => {
      this.sendAction(
        {
          Action: "SetVar",
          Channel: input.providerCallId,
          Variable: `${this.config.audioSocketVariable}_STT_ACTIVE`,
          Value: "0",
        },
        (resp) => resolve(resp),
      );
    });
  }

  async getCallStatus(input: GetCallStatusInput): Promise<GetCallStatusResult> {
    if (!this.calls.has(input.providerCallId)) {
      return { status: "unknown", isTerminal: false, isUnknown: true };
    }
    const call = this.calls.get(input.providerCallId)!;
    if (call.state === "ended") {
      const successfulReasons: EndReason[] = ["completed", "hangup-user", "hangup-bot"];
      return {
        status: call.endedReason && !successfulReasons.includes(call.endedReason) ? "failed" : "completed",
        isTerminal: true,
      };
    }
    return { status: call.state, isTerminal: false };
  }

  async shutdown(): Promise<void> {
    this.closed = true;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    if (this.socket && !this.socket.destroyed) {
      try {
        this.sendAction({ Action: "Logoff" });
      } catch {
        /* ignore */
      }
      this.socket.end();
      this.socket.destroy();
    }
    this.socket = null;
    this.pendingActions.clear();
  }
}
