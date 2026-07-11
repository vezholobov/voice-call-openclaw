# Voice-call OpenClaw: Novofon/SIP → Asterisk → AudioSocket → Realtime agent

Standalone OpenClaw voice-call stack for providers that do **not** expose a
Twilio-style Media Stream. Novofon is the shipping example: it gives SIP/RTP,
Call API, webhooks and PBX routing, but it does not stream live audio over HTTP.
Therefore live dialog is implemented through Asterisk `app_audiosocket` and a
small OpenClaw plugin that controls calls through AMI.

Status: code and tests are packaged as a reusable private implementation kit.
All live numbers, account IDs, hostnames, LAN/WAN IPs, passwords and API keys
are replaced with placeholders.

## Infographic: what goes where

```mermaid
flowchart LR
  Human[Caller / callee] <-->|PSTN| Provider[Novofon cloud PBX]
  Provider <-->|SIP + RTP| Ast[Asterisk 20\nPJSIP + app_audiosocket]
  Ast <-->|AudioSocket PCM| Bridge[Python bridge\nASR + LLM + TTS]
  Bridge <-->|Realtime WebSocket| RT[Realtime model]

  Bot[OpenClaw bot] -->|voice_call_novofon tool| Plugin[Standalone plugin]
  Plugin -->|AMI over socat relay| Ast
  Bridge <-->|session JSON\ntranscript/result| Plugin
```

## What this repo contains

```text
plugin/             Standalone TypeScript OpenClaw plugin. Registers the
                    voice_call_novofon tool and speaks AMI to Asterisk.
bridge/             Python AudioSocket server. Starts the realtime voice model,
                    returns audio before the human speaks, writes transcript/result.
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
python3 bridge/audiosocket_bridge.py

# 4) Build and install plugin in each OpenClaw bot.
cd plugin
npm install
npm test
npm pack
docker cp openclaw-novofon-voice-call-*.tgz openclaw-bot-N:/home/node/.openclaw/
docker exec openclaw-bot-N openclaw plugins install /home/node/.openclaw/openclaw-novofon-voice-call-*.tgz --force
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
cd ../bridge && python test_audiosocket_bridge.py -v
cd ../asterisk && docker compose config -q
```

## License

MIT. See `LICENSE`.
