# Voice-call OpenClaw: Novofon/SIP → Asterisk → AudioSocket → Realtime agent

Standalone OpenClaw voice-call stack for providers that do **not** expose a
Twilio-style Media Stream. Novofon is the shipping example: it gives SIP/RTP,
Call API, webhooks and PBX routing, but it does not stream live audio over HTTP.
Therefore live dialog is implemented through Asterisk `app_audiosocket` and a
small OpenClaw plugin that controls calls through AMI.

Status: code and tests are packaged as a reusable private implementation kit.
- All live numbers, account IDs, hostnames, LAN/WAN IPs, passwords and API keys
  are replaced with placeholders.
- Inbound completion notifications use a bounded five-line caller/message/
  callback format; outbound notifications retain the detailed diagnostic form.

## Infographic: what goes where

```mermaid
flowchart LR
  Human[Caller / callee] <-->|PSTN| Provider[Novofon cloud PBX]
  Provider <-->|SIP + RTP| Ast[Asterisk 20\nPJSIP + app_audiosocket]
  Ast <-->|AudioSocket PCM| Bridge[Python bridge\nASR + LLM + TTS]
  Bridge <-->|Realtime WebSocket\nSTT + dialog text| RT[OpenAI Realtime v1/v2]
  Bridge -->|streaming TTS| EL[ElevenLabs v2 voice]
  Bridge <-->|Agent WebSocket\nASR + LLM + TTS| ELA[ElevenLabs Agent v2.7]

  Bot[OpenClaw bot] -->|voice_call_novofon tool| Plugin[Standalone plugin]
  Plugin -->|AMI over socat relay| Ast
  Bridge <-->|session JSON\ntranscript/result| Plugin
```

## What this repo contains

```text
plugin/             Standalone TypeScript OpenClaw plugin. Registers the
                    voice_call_novofon tool and speaks AMI to Asterisk.
bridge/             Python AudioSocket servers. v1 starts OpenAI Realtime
                    (STT+LLM+TTS). v2 starts OpenAI Realtime text mode and
                    sends assistant text to ElevenLabs streaming TTS. v2.7
                    uses ElevenLabs Conversational AI Agent for ASR+LLM+TTS.
asterisk/           Docker Asterisk 20 build and sanitized config templates.
scripts/systemd/    AMI relay and bridge service templates.
scripts/            Router/firewall helper and secret/PII scanner.
docs/               Full Novofon→OpenClaw implementation guide, architecture,
                    rollout to other bots, operations, security, and sanitized
                    Obsidian project note.
examples/           Bot config/env/provider allowlist templates for reuse.
.github/workflows/  Node tests, Python tests, compose config, secret scan.
```

## Why not the built-in OpenClaw `voice-call` plugin?

Short version: the stock plugin is right for Twilio/Telnyx/Plivo-style media
stream providers. Novofon does not provide live media over a webhook/WebSocket.
For a real conversation we must terminate SIP ourselves and extract PCM.

```mermaid
flowchart TD
  A[Need a phone bot] --> B{Need live two-way dialog?}
  B -- No, only TTS notification --> C[Use provider Informer / Call API]
  B -- Yes --> D{Provider has Media Streams?}
  D -- Yes: Twilio/Telnyx/Plivo --> E[Use stock OpenClaw voice-call]
  D -- No: Novofon/Mango/Zadarma-style SIP only --> F[Asterisk + AudioSocket + standalone plugin]
```

Detailed explanation: `docs/NOVOFON_TO_OPENCLAW.md#why-not-stock-plugin`.

## Quick start

Full checklist: `docs/NOVOFON_TO_OPENCLAW.md`. Multi-bot rollout: `docs/BOT_ROLLOUT.md`.

```bash
# 1) Substitute placeholders in asterisk/conf/*.conf, then start Asterisk.
cd asterisk
docker compose up -d --build
docker exec voice-call-asterisk /usr/sbin/asterisk -rx "module show like audiosocket"

# 2) Host-side AMI relay for Docker-bridge OpenClaw bots.
cd ..
sudo cp scripts/systemd/asterisk-ami-relay.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now asterisk-ami-relay.service

# 3) Python AudioSocket bridge.
python3 -m venv .venv
. .venv/bin/activate
pip install 'websockets>=11' numpy scipy
cp bridge/audiosocket_bridge.env.example bridge/audiosocket_bridge.env
$EDITOR bridge/audiosocket_bridge.env

# v1: OpenAI Realtime voice (STT+LLM+TTS)
python3 bridge/audiosocket_bridge.py

# v2: OpenAI Realtime STT/VAD/LLM + selectable streaming TTS
# TTS_PROVIDER=elevenlabs requires ELEVENLABS_API_KEY.
# TTS_PROVIDER=genvoice requires GENVOICE_API_KEY and GENVOICE_VOICE_ID.
python3 bridge/audiosocket_bridge_elevenlabs.py

# v2.7: fully ElevenLabs Agent path (ASR+LLM+TTS, no OpenAI in bridge)
# Requires ELEVENLABS_AGENT_ID and, for private agents, ELEVENLABS_API_KEY.
python3 bridge/audiosocket_bridge_elevenlabs_agent.py

# 4) Build and install plugin in each OpenClaw bot.
cd plugin
npm install
npm test
npm pack
docker cp openclaw-novofon-voice-call-*.tgz openclaw-bot-N:/var/lib/openclaw/
docker exec openclaw-bot-N openclaw plugins install /var/lib/openclaw/openclaw-novofon-voice-call-*.tgz --force
# OpenClaw's extension trust scanner requires one consistent trusted owner.
docker exec -u 0 openclaw-bot-N chown -R root:root /home/node/.openclaw/extensions/novofon-voice-call
docker exec openclaw-bot-N openclaw plugins inspect novofon-voice-call
docker restart openclaw-bot-N
```

## Placeholder map

| Placeholder | Meaning |
|---|---|
| `__PUBLIC_IP__` | Public IP advertised in SIP/SDP |
| `__LAN_CIDR__` | Local network CIDR used by Asterisk NAT logic |
| `__AST_HOST__` | Address of the Asterisk host reachable from the bot / router |
| `__SIP_LOGIN__` | SIP login from the provider portal |
| `__SIP_PASSWORD__` | SIP password; keep only in local config |
| `__AMI_SECRET__` | Asterisk AMI secret; prefer env var in bot config |
| `__PROVIDER_SIP_EDGE_IP_N__` | Provider SIP/RTP edge IPs from docs/support/observed traffic |

## Verification

```bash
./scripts/scan-secrets.sh .
cd plugin && npm test
cd ../bridge && python -m unittest discover -s . -p 'test_*.py' -v
cd ../asterisk && docker compose config -q
```

## v2 selectable TTS notes

`bridge/audiosocket_bridge_elevenlabs.py` keeps OpenAI Realtime for STT/VAD and
dialog. `TTS_PROVIDER=elevenlabs` preserves the HTTP-streaming ElevenLabs path;
`TTS_PROVIDER=genvoice` switches to the native GenVoice Realtime WebSocket
transport without changing Asterisk, the OpenClaw plugin, or session files.

The GenVoice path sends OpenAI `response.output_text.delta` events as
`text.chunk`, receives `audio.chunk` concurrently, uses `pcm_8000` directly for
AudioSocket, and maps barge-in to both OpenAI `response.cancel` and GenVoice
`interrupt`. One receive task owns the GenVoice WebSocket, so interrupt and
keepalive cannot race concurrent `recv()` calls. The tested public Russian male
voice is Артём (`66cec8e5-c020-411a-996f-da7208baead1`).

For ElevenLabs, the cheap/fast default model is `eleven_flash_v2_5` with
`pcm_16000` output.

With the free ElevenLabs test key, API use of native Russian Voice Library voices
returned HTTP 402 (`paid_plan_required`). The repo therefore defaults to the
working premade male voice `cjVigY5qzO86Huf0OWal` (Eric). For a native Russian
male voice after upgrading/adding a library voice, set `ELEVENLABS_VOICE_ID` to
one of the candidates documented in `bridge/audiosocket_bridge.env.example`,
for example Egor `C1Jbh3J5Tp1r1TyKaVSY`.

## ElevenLabs v2.7 Agent notes

`bridge/audiosocket_bridge_elevenlabs_agent.py` removes OpenAI from the in-call
media path. It connects AudioSocket directly to an ElevenLabs Conversational AI
Agent WebSocket: ElevenLabs does ASR, the text model, and TTS in one realtime
agent session. This avoids the v2 double-hop of OpenAI text response followed by
separate ElevenLabs TTS generation.

Fast/cheap ElevenLabs-hosted LLM choices exposed by the Agent API include
`qwen3-4b` (cheapest/fastest default), `qwen3-30b-a3b` or `qwen36-35b-a3b`
(better balance), and `qwen35-397b-a17b` (heavier/quality). Keep the Agent
language set to `ru` and set `ELEVENLABS_VOICE_ID` to a native Russian male
voice after the ElevenLabs plan/voice permissions are upgraded.

## Inbound phone duty

Inbound PSTN calls are fail-closed behind a persistent phone-duty control plane.
Asterisk calls `POST /voice/inbound-session` before `Answer()`; inactive/expired
duty or an unavailable gateway causes `Hangup(21)`. The plugin preserves the
AudioSocket UUID and writes an `inbound` session with `consult.mode=guarded`.

The `voice_call_novofon` tool manages duty through `phone_duty_set`,
`phone_duty_get`, and `phone_duty_disable`. A single guarded OpenClaw consult is
available through the ElevenLabs client tool `consult_openclaw`; outbound
sessions remain `consult.mode=off` and receive an explicit empty client-tool
list. All control routes use OpenClaw gateway authentication. Completion results
are persisted in session JSON and `.completion-events.jsonl`. The plugin sends a
deterministic post-call summary directly through the configured Telegram bot,
stores Telegram's `message_id` as the durable delivery ACK, and retries terminal
sessions that still lack an ACK. Concurrent bridge/watcher/scanner triggers are
coalesced by `callId`, so one completed call produces one Telegram notification.
Next-turn injection/system events remain optional agent context rather than the
notification transport.

## License

MIT. See `LICENSE`.
