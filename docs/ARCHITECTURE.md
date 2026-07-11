# Architecture

## High-level topology

```mermaid
flowchart LR
  subgraph Provider[Novofon / SIP provider]
    PBX[Cloud PBX\nvirtual number + SIP account]
  end

  subgraph Host[Your Linux host]
    Ast[Asterisk 20\nnetwork_mode: host\nPJSIP + AudioSocket]
    Relay[socat AMI relay\n0.0.0.0:15038 -> 127.0.0.1:5038]
    Bridge[AudioSocket bridge\nPython asyncio]
  end

  subgraph Bot[OpenClaw bot container]
    Plugin[novofon-voice-call plugin\nvoice_call_novofon tool]
  end

  Human[Caller / callee] <-->|PSTN| PBX
  PBX <-->|SIP signaling + RTP media| Ast
  Ast <-->|AudioSocket binary frames| Bridge
  Bridge <-->|Realtime WebSocket| Model[Realtime ASR+LLM+TTS]
  Plugin -->|AMI actions| Relay --> Ast
  Bridge <-->|session JSON| Plugin
```

## Split by plane

| Plane | Protocol | Owner | Notes |
|---|---|---|---|
| Audio | SIP/RTP → AudioSocket → Realtime WS | Asterisk + bridge | Must be real-time; provider HTTP APIs do not expose PCM. |
| Call control | AMI | OpenClaw plugin | Originate, hangup, SetVar, live status. |
| Result handoff | JSON file | Plugin + bridge | Transcript/result survives bot restarts. |
| Provider events | HTTP webhook | Optional plugin path | Useful for recordings/history, not required for live audio. |

## Outbound call sequence

```mermaid
sequenceDiagram
  participant User as User in OpenClaw chat
  participant Bot as OpenClaw agent
  participant Plugin as voice_call_novofon
  participant AMI as AMI relay
  participant Ast as Asterisk
  participant Bridge as AudioSocket bridge
  participant Model as Realtime model
  participant Callee as Phone callee

  User->>Bot: "Call and find out ..."
  Bot->>Plugin: tool call {to, task}
  Plugin->>Plugin: create session JSON with callId + task
  Plugin->>AMI: Originate PJSIP destination + AudioSocket(callId)
  AMI->>Ast: AMI Action: Originate
  Ast->>Callee: SIP INVITE via provider
  Callee-->>Ast: 200 OK / answer
  Ast->>Bridge: AudioSocket UUID frame (callId)
  Bridge->>Plugin: read session JSON
  Bridge->>Model: session.update + response.create
  Model-->>Bridge: greeting audio delta
  Bridge-->>Ast: AudioSocket PCM frames
  Ast-->>Callee: RTP audio greeting
  Callee-->>Ast: speech RTP
  Ast-->>Bridge: PCM frames
  Bridge-->>Model: input audio
  Model-->>Bridge: answer audio + transcript events
  Bridge->>Plugin: patch transcript/result JSON
  Bot->>Plugin: get_status(callId)
  Plugin-->>Bot: transcript/result
```

## Why the bridge greets first

Humans often answer and wait. If the bridge waits for inbound audio before
creating the realtime response, both sides hear silence. The bridge therefore
starts the realtime session immediately after the 16-byte AudioSocket UUID
handshake and sends `response.create` before receiving the first caller frame.

## Known failure modes covered by tests

1. AMI replies are `Response:` frames, not `Event:` frames.
2. Session status cannot be overwritten from `failed` back to `completed`.
3. Missing session JSON falls back to a safe generic greeting instead of silence.
4. AudioSocket UUID must be a real RFC-4122 UUID, not Asterisk `${UNIQUEID}`.
