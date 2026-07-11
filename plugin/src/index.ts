import crypto from "node:crypto";
import type { NovofonVoiceCallConfig } from "./schema.js";
import { resolveNovofonConfig } from "./schema.js";
import { NovofonProvider } from "./provider.js";
import {
  buildRestaurantCallTask,
  patchCallSession,
  readCallSession,
  writeCallSession,
  type CallSession,
} from "./session-store.js";

export { NovofonProvider, buildOriginateAction, normalizeE164Number, type NovofonProviderOptions } from "./provider.js";
export {
  E164Schema,
  InboundPolicySchema,
  NovofonConfigSchema,
  NovofonVoiceCallConfigSchema,
  resolveNovofonConfig,
  type InboundPolicy,
  type NovofonConfig,
  type NovofonVoiceCallConfig,
} from "./schema.js";
export {
  buildRestaurantCallTask,
  callSessionPath,
  patchCallSession,
  readCallSession,
  writeCallSession,
  type CallSession,
} from "./session-store.js";
export type {
  CallId,
  EndReason,
  GetCallStatusInput,
  GetCallStatusResult,
  HangupCallInput,
  InitiateCallInput,
  InitiateCallResult,
  NormalizedEvent,
  PlayTtsInput,
  ProviderCallId,
  ProviderWebhookParseResult,
  StartListeningInput,
  StopListeningInput,
  VoiceCallProvider,
  WebhookContext,
  WebhookParseOptions,
  WebhookVerificationResult,
} from "./types.js";

type PluginApiLike = {
  id?: string;
  config?: Record<string, unknown>;
  pluginConfig?: Record<string, unknown>;
  registerTool?: (tool: unknown, opts?: Record<string, unknown>) => void;
  onShutdown?: (cb: () => Promise<void>) => void;
  logger?: { info?: (msg: string) => void; warn?: (msg: string) => void; error?: (msg: string) => void };
};

type VoiceCallToolParams = {
  action?: "call" | "initiate_call" | "hangup" | "end_call" | "status" | "get_status";
  to?: string;
  from?: string;
  task?: string;
  message?: string;
  contactName?: string;
  restaurantName?: string;
  language?: string;
  constraints?: string[];
  callId?: string;
  providerCallId?: string;
};

const VoiceCallNovofonToolSchema = {
  type: "object",
  additionalProperties: false,
  properties: {
    action: {
      type: "string",
      enum: ["call", "initiate_call", "hangup", "end_call", "status", "get_status"],
      default: "call",
      description: "call/initiate_call starts a real live phone conversation; hangup/end_call terminates; status reads state.",
    },
    to: { type: "string", description: "Target phone number in E.164 or Russian local format." },
    from: { type: "string", description: "Caller ID; defaults to plugin fromNumber." },
    task: {
      type: "string",
      description:
        "Live-call mission, e.g. restaurant booking: call Astoria, book a table tomorrow at 19:00, negotiate alternatives if busy.",
    },
    message: {
      type: "string",
      description: "Alias for task. The bridge uses it as the live conversation objective, not as a canned phrase.",
    },
    contactName: { type: "string", description: "Name to book under / person represented by the bot." },
    restaurantName: { type: "string", description: "Restaurant/business name, if known." },
    language: { type: "string", default: "ru", description: "Expected spoken language." },
    constraints: {
      type: "array",
      items: { type: "string" },
      description: "Preferences or hard constraints to negotiate during the call.",
    },
    callId: { type: "string", description: "Call/session UUID for status/end." },
    providerCallId: { type: "string", description: "Provider channel id for status/end." },
  },
};

function jsonToolResult(payload: unknown) {
  return {
    content: [{ type: "text" as const, text: JSON.stringify(payload, null, 2) }],
    details: payload,
  };
}

function resolvePluginConfigFromApi(api: PluginApiLike): Partial<NovofonVoiceCallConfig> {
  if (api.pluginConfig && typeof api.pluginConfig === "object") {
    return api.pluginConfig as Partial<NovofonVoiceCallConfig>;
  }
  const cfg = api.config as
    | { plugins?: { entries?: Record<string, { config?: Partial<NovofonVoiceCallConfig> }> } }
    | undefined;
  const nested = cfg?.plugins?.entries?.[api.id ?? "novofon-voice-call"]?.config;
  if (nested && typeof nested === "object") return nested;
  return (api.config ?? {}) as Partial<NovofonVoiceCallConfig>;
}

/**
 * Build a ready-to-use NovofonProvider from a raw config object.
 * Convenience helper for plugin hosts that don't want env-var resolution.
 */
export function createNovofonProvider(rawConfig: Partial<NovofonVoiceCallConfig>) {
  const config = resolveNovofonConfig(rawConfig);
  return new NovofonProvider(config.novofon, {
    skipWebhookIpAllowlist: config.novofon.skipWebhookIpAllowlist ?? false,
  });
}

/** OpenClaw standalone plugin entry point. */
export default function register(api: PluginApiLike): { provider: NovofonProvider; config: NovofonVoiceCallConfig } {
  const config = resolveNovofonConfig(resolvePluginConfigFromApi(api));
  const provider = new NovofonProvider(config.novofon, {
    skipWebhookIpAllowlist: config.novofon.skipWebhookIpAllowlist ?? false,
  });

  if (config.enabled && api.registerTool) {
    api.registerTool({
      name: "voice_call_novofon",
      label: "Novofon Voice Call",
      description:
        "Make real live phone calls via Novofon/Asterisk AudioSocket. Use for restaurant bookings and other interactive calls; the task is handled by the realtime voice agent, not a prerecorded phrase.",
      parameters: VoiceCallNovofonToolSchema,
      async execute(_toolCallId: string, params: VoiceCallToolParams) {
        const action = params.action ?? "call";
        if (action === "status" || action === "get_status") {
          const providerCallId = params.providerCallId ?? params.callId;
          if (!providerCallId) throw new Error("providerCallId or callId required for status");
          const live = await provider.getCallStatus({ providerCallId });
          const session = params.callId
            ? await readCallSession(config.sessionDir, params.callId).catch(() => undefined)
            : undefined;
          return jsonToolResult(session ? { ...live, session } : live);
        }
        if (action === "hangup" || action === "end_call") {
          const providerCallId = params.providerCallId ?? params.callId;
          if (!providerCallId) throw new Error("providerCallId or callId required for hangup");
          await provider.hangupCall({
            callId: params.callId ?? providerCallId,
            providerCallId,
            reason: "hangup-bot",
          });
          if (params.callId) {
            await patchCallSession(config.sessionDir, params.callId, { status: "completed" }).catch(() => undefined);
          }
          return jsonToolResult({ success: true });
        }

        const to = params.to?.trim();
        const from = params.from?.trim() || config.fromNumber;
        const task = (params.task ?? params.message ?? "").trim();
        if (!to) throw new Error("to required");
        if (!from) throw new Error("from required; configure fromNumber or pass from");
        if (!task) throw new Error("task required; describe the real phone objective");

        const callId = crypto.randomUUID();
        const instructions = buildRestaurantCallTask({
          task,
          contactName: params.contactName,
          restaurantName: params.restaurantName,
          language: params.language ?? "ru",
          constraints: params.constraints,
        });
        const now = new Date().toISOString();
        const session: CallSession = {
          callId,
          to,
          from,
          task,
          instructions,
          contactName: params.contactName,
          restaurantName: params.restaurantName,
          language: params.language ?? "ru",
          constraints: params.constraints,
          status: "queued",
          createdAt: now,
          updatedAt: now,
        };
        const sessionPath = await writeCallSession(config.sessionDir, session);
        const result = await provider.initiateCall({ callId, from, to, webhookUrl: "" });
        await patchCallSession(config.sessionDir, callId, {
          status: "dialing",
          providerCallId: result.providerCallId,
        });
        return jsonToolResult({
          success: true,
          callId,
          providerCallId: result.providerCallId,
          status: result.status,
          sessionPath,
          note: "Realtime AudioSocket bridge will load this session by callId and conduct the live conversation.",
        });
      },
    });
  }

  if (api.onShutdown) {
    api.onShutdown(async () => {
      await provider.shutdown();
    });
  }

  return { provider, config };
}
