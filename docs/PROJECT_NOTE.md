# Sanitized project note — Voice Telephony for OpenClaw

Source: local Obsidian project note `wiki/projects/voice-telephony-openclaw.md`.
This file is intentionally sanitized: no personal owner name, account number,
phone number, domain, LAN/WAN IP, passwords, API keys, callback URLs or live
session IDs are included.

## Goal

Connect an OpenClaw bot to real telephone calls through a Novofon-like SIP
provider so the bot can originate calls, receive call state, conduct a live
spoken dialog, and return transcript/result JSON back to the chat agent.

## Proven architecture

```mermaid
flowchart LR
  PSTN[PSTN caller/callee] <-->|SIP/RTP via provider| Asterisk[Asterisk host-network container]
  Asterisk <-->|AudioSocket binary PCM| Bridge[Python realtime bridge]
  Bridge <-->|ASR + LLM + TTS| Model[Realtime model]
  Bot[OpenClaw bot] --> Plugin[novofon-voice-call plugin]
  Plugin -->|AMI Originate/Hangup/Status| Asterisk
  Bridge -->|transcript/result JSON| Plugin
```

## Why this route won

- Provider Call/Data APIs control calls and webhooks, but do not expose live PCM.
- SIP/RTP is the only real-time audio path.
- Asterisk 20 already ships `app_audiosocket.so`, which gives a stable binary
  PCM stream to a Python bridge.
- The OpenClaw integration should own the control plane only: originate, hangup,
  status, and session-result retrieval. Audio remains in the bridge.

## Validated implementation points

- Asterisk 20 with PJSIP and `app_audiosocket`.
- Python bridge starts the realtime session immediately after the AudioSocket UUID
  handshake, so the bot can greet first even if the human answers silently.
- Standalone OpenClaw plugin package registers `voice_call_novofon` and uses AMI.
- AMI parser must treat `Response:` frames as action replies; they are not
  `Event:` frames. Regression tests cover this.
- Session JSON is the handoff format between plugin and bridge.

## Remaining deployment-specific tasks

Every new bot/host must fill its own placeholders, route its own virtual number,
set its own source allowlist, and provide its own model/API credentials. None of
those values are committed to this repository.
