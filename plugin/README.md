# novofon-voice-call OpenClaw plugin

Standalone OpenClaw plugin that registers the `voice_call_novofon` tool. It is
self-contained: it does not import OpenClaw's workspace-only
`extensions/voice-call` internals.

## What it does

- Creates a per-call session JSON with `callId`, destination, caller ID, task,
  language and constraints.
- Sends Asterisk AMI `Originate` to start a SIP call and run `AudioSocket` with
  that `callId`.
- Supports `hangup` through AMI `Hangup`.
- Supports `status/get_status` and merges live AMI state with session JSON so the
  bot can read transcript/result written by the bridge.
- Delivers terminal call summaries directly to the configured Telegram chat or
  topic, persists Telegram's `message_id` as an ACK, and retries pending
  completions through a durable orphan scanner without duplicate sends.
- Parses optional provider webhooks into normalized call events.

It does **not** own live speech. The Python bridge owns ASR/LLM/TTS because live
PCM is delivered by Asterisk AudioSocket, not by OpenClaw.

## Build

```bash
npm install
npm test
npm pack
```

The packed tarball must contain `dist/index.js`; `openclaw plugins install` will
reject TypeScript-only packages.

## Install in a bot

```bash
docker cp openclaw-novofon-voice-call-*.tgz openclaw-bot-N:/var/lib/openclaw/
docker exec openclaw-bot-N openclaw plugins install /var/lib/openclaw/openclaw-novofon-voice-call-*.tgz --force
docker exec -u 0 openclaw-bot-N chown -R root:root /home/node/.openclaw/extensions/novofon-voice-call
docker exec openclaw-bot-N openclaw plugins inspect novofon-voice-call
docker restart openclaw-bot-N
```

## Minimal config

Prefer env vars for secrets.

```json5
{
  "plugins": {
    "entries": {
      "novofon-voice-call": {
        "enabled": true,
        "config": {
          "enabled": true,
          "fromNumber": "+15550100000",
          "sessionDir": "/var/lib/openclaw/voice/novofon/sessions",
          "novofon": {
            "asteriskHost": "__AST_HOST__",
            "asteriskAmiPort": 15038,
            "asteriskAmiUser": "openclaw-agent",
            "sipEndpoint": "novofon-out",
            "audioSocketHost": "127.0.0.1",
            "audioSocketPort": 8090
          }
        }
      }
    }
  }
}
```

```bash
export NOVOFON_ASTERISK_AMI_SECRET='<local AMI secret>'
```

## Tool examples

```json
{
  "action": "call",
  "to": "+15550100001",
  "task": "Call the business, ask whether the order is ready, and summarize the answer.",
  "language": "ru"
}
```

```json
{ "action": "get_status", "callId": "<uuid>" }
```

## Durable post-call notification

`enqueueSystemEvent` and next-turn injection store context but do not wake a
completed standalone-plugin run. Post-call notification therefore uses Telegram
delivery as the primary path:

1. Resolve the Telegram account/token through
   `openclaw/plugin-sdk/telegram-account`.
2. Parse the destination chat/topic from the saved `delivery.sessionKey`; if it
   is missing, use the unique enabled Telegram topic assigned to `agentId=main`.
3. Send a deterministic transcript/result summary through Telegram Bot API.
4. Persist `delivery.telegram.sentAt` and `delivery.telegram.messageId` only
   after Telegram returns `ok=true`.
5. Keep failures pending. The orphan scanner retries them with backoff, while an
   in-process `callId` map coalesces concurrent bridge/watcher/scanner triggers.

The persistent `.completion-notifier-enabled-at` cutoff prevents a first deploy
from replaying historical calls. New terminal calls are never considered
delivered until a Telegram ACK is stored. `/voice/bridge-events` returns
`409 call_not_terminal` when the bridge event arrives before terminal session
state is visible.

Inbound completions use a separate compact five-line report: caller name and
optional organization, masked/supplied Caller ID, the message, and callback
number. The formatter prefers structured `result` fields, falls back to a
bounded deterministic transcript extraction, and never includes phone-duty
briefing, status diagnostics, transcript tails, or `callId`. Outbound reports
retain the detailed diagnostic format.

Regression coverage includes concurrent deduplication, failure/retry, route
fallback, malformed chat IDs, terminal-state enforcement, and orphan recovery.

## Why not extend the stock OpenClaw voice-call plugin?

The stock plugin is tied to providers that expose media streams or provider-side
voice workflows. Novofon-style providers expose SIP/RTP but no live PCM over
HTTP. Also, the built-in OpenClaw extension imports workspace-only SDK aliases;
copying it into a standalone tarball fails. This plugin is intentionally small:
AMI control plane only, bridge handles audio.
