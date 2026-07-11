import { z } from "zod";

/**
 * E.164 phone number validator.
 * Examples: +15550100000, +15550100001
 */
export const E164Schema = z
  .string()
  .regex(/^\+[1-9]\d{6,14}$/, "Expected E.164 format, e.g. +15550001234");

/**
 * Inbound call policy.
 * - "disabled": Block all inbound calls (outbound only)
 * - "allowlist": Only accept calls from numbers in allowFrom
 * - "open": Accept all inbound calls
 */
export const InboundPolicySchema = z.enum(["disabled", "allowlist", "open"]);
export type InboundPolicy = z.infer<typeof InboundPolicySchema>;

/**
 * Novofon/Asterisk configuration block.
 */
export const NovofonConfigSchema = z
  .object({
    /** Asterisk Manager Interface host, normally the LAN/VPN address of the Asterisk host. */
    asteriskHost: z.string().min(1).default("__AST_HOST__"),
    /** AMI port — 5038 (direct) or 15038 (via socat relay). */
    asteriskAmiPort: z.number().int().positive().default(15038),
    /** AMI username from /etc/asterisk/manager.conf. */
    asteriskAmiUser: z.string().min(1).default("openclaw-agent"),
    /** AMI shared secret (sensitive — prefer env var NOVOFON_ASTERISK_AMI_SECRET). */
    asteriskAmiSecret: z.string().min(1).optional(),
    /** PJSIP endpoint name in pjsip.conf used for outbound origination. */
    sipEndpoint: z.string().min(1).default("novofon-out"),
    /** Asterisk dialplan context used for the originate Local channel. */
    dialplanContext: z.string().min(1).default("from-novofon"),
    /** Asterisk dialplan extension for outbound origination. */
    dialplanExtension: z.string().min(1).default("100"),
    /** Asterisk dialplan priority (defaults to 1 — first priority of the exten). */
    dialplanPriority: z.number().int().positive().default(1),
    /** Channel variable prefix used by audiosocket_bridge.py (AUDIO_SOCKET_*). */
    audioSocketVariable: z.string().min(1).default("AUDIO_SOCKET"),
    /** Host as seen from Asterisk for app_audiosocket. */
    audioSocketHost: z.string().min(1).default("127.0.0.1"),
    /** Port as seen from Asterisk for app_audiosocket. */
    audioSocketPort: z.number().int().positive().default(8090),
    /** Provider edge IPs allowed to deliver webhook events. Fill from provider docs/support. */
    webhookAllowFrom: z.array(z.string().min(1)).default([]),
    /** Optional shared secret in webhook URL query string (?token=...). */
    webhookSharedSecret: z.string().min(1).optional(),
    /** Skip webhook IP allowlist (development only). */
    skipWebhookIpAllowlist: z.boolean().default(false),
    /**
     * URL where audiosocket_bridge.py POSTs call lifecycle events.
     * Defaults to the plugin's own webhook server on /voice/bridge-events.
     */
    bridgeEventsUrl: z.string().url().optional(),
  })
  .strict();
export type NovofonConfig = z.infer<typeof NovofonConfigSchema>;

/**
 * Top-level plugin configuration.
 */
export const NovofonVoiceCallConfigSchema = z
  .object({
    enabled: z.boolean().default(false),
    fromNumber: E164Schema.optional(),
    toNumber: E164Schema.optional(),
    inboundPolicy: InboundPolicySchema.default("disabled"),
    allowFrom: z.array(E164Schema).default([]),
    novofon: NovofonConfigSchema,
    /** HTTP server config — where the webhook endpoint listens. */
    serve: z
      .object({
        port: z.number().int().positive().default(3338),
        bind: z.string().default("0.0.0.0"),
        path: z.string().min(1).default("/voice/webhook"),
      })
      .strict()
      .default({ port: 3338, bind: "0.0.0.0", path: "/voice/webhook" }),
    /** Skip webhook signature/allowlist verification (development only). */
    skipSignatureVerification: z.boolean().default(false),
    /** Maximum concurrent outbound calls. */
    maxConcurrentCalls: z.number().int().positive().default(1),
    /** Outbound ring timeout (ms). */
    ringTimeoutMs: z.number().int().positive().default(30_000),
    /** Maximum call duration (seconds). */
    maxDurationSeconds: z.number().int().positive().default(600),
    /** Shared call-session directory visible to bot container and host bridge. */
    sessionDir: z
      .string()
      .min(1)
      .default("/home/node/.openclaw/voice/novofon/sessions"),
  })
  .strict();
export type NovofonVoiceCallConfig = z.infer<typeof NovofonVoiceCallConfigSchema>;

/**
 * Resolve config by merging env vars into optional fields.
 */
export function resolveNovofonConfig(
  raw: Partial<NovofonVoiceCallConfig>,
): NovofonVoiceCallConfig {
  const novofon: Partial<NovofonConfig> = { ...(raw.novofon ?? {}) };
  novofon.asteriskHost = novofon.asteriskHost ?? process.env.NOVOFON_ASTERISK_HOST ?? "__AST_HOST__";
  novofon.asteriskAmiPort =
    novofon.asteriskAmiPort ??
    (process.env.NOVOFON_ASTERISK_AMI_PORT ? Number(process.env.NOVOFON_ASTERISK_AMI_PORT) : 15038);
  novofon.asteriskAmiUser = novofon.asteriskAmiUser ?? process.env.NOVOFON_ASTERISK_AMI_USER ?? "openclaw-agent";
  novofon.asteriskAmiSecret = novofon.asteriskAmiSecret ?? process.env.NOVOFON_ASTERISK_AMI_SECRET;
  novofon.webhookSharedSecret =
    novofon.webhookSharedSecret ?? process.env.NOVOFON_WEBHOOK_SECRET;
  novofon.skipWebhookIpAllowlist =
    novofon.skipWebhookIpAllowlist ??
    (process.env.NOVOFON_SKIP_WEBHOOK_ALLOWLIST === "1" ? true : false);
  novofon.bridgeEventsUrl = novofon.bridgeEventsUrl ?? process.env.NOVOFON_BRIDGE_EVENTS_URL;
  novofon.audioSocketHost = novofon.audioSocketHost ?? process.env.NOVOFON_AUDIO_SOCKET_HOST ?? "127.0.0.1";
  novofon.audioSocketPort =
    novofon.audioSocketPort ??
    (process.env.NOVOFON_AUDIO_SOCKET_PORT ? Number(process.env.NOVOFON_AUDIO_SOCKET_PORT) : 8090);

  return NovofonVoiceCallConfigSchema.parse({
    ...raw,
    sessionDir: raw.sessionDir ?? process.env.NOVOFON_SESSION_DIR,
    novofon,
  });
}