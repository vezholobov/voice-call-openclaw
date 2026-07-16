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
    Bridge[AudioSocket bridge\nPython asyncio\nv1 OpenAI voice / v2 ElevenLabs voice / v2.7 ElevenLabs Agent]
  end

  subgraph Bot[OpenClaw bot container]
    Plugin[novofon-voice-call plugin\nvoice_call_novofon tool]
  end

  Human[Caller / callee] <-->|PSTN| PBX
  PBX <-->|SIP signaling + RTP media| Ast
  Ast <-->|AudioSocket binary frames| Bridge
  Bridge <-->|Realtime WS\nSTT + dialog| Model[OpenAI Realtime v1/v2]
  Bridge -->|TTS stream in v2| Eleven[ElevenLabs TTS]
  Bridge <-->|Agent WS in v2.7\nASR + LLM + TTS| ElevenAgent[ElevenLabs Agent]
  Plugin -->|AMI actions| Relay --> Ast
  Bridge <-->|session JSON| Plugin
```

## Split by plane

| Plane | Protocol | Owner | Notes |
|---|---|---|---|
| Audio v1 | SIP/RTP → AudioSocket → OpenAI Realtime audio | Asterisk + bridge | Fastest existing path; OpenAI handles STT+LLM+TTS. |
| Audio v2 | SIP/RTP → AudioSocket → Realtime text → ElevenLabs TTS | Asterisk + bridge | Better voice choice; use `eleven_flash_v2_5` for cheap/fast TTS. |
| Audio v2.7 | SIP/RTP → AudioSocket → ElevenLabs Agent | Asterisk + bridge | Removes OpenAI from bridge; ElevenLabs Agent handles ASR+LLM+TTS. Requires configured Agent ID. |
| Call control | AMI | OpenClaw plugin | Originate, hangup, SetVar, live status. |
| Result handoff | JSON file | Plugin + bridge | Transcript/result survives bot restarts. |
| Inbound duty control | Gateway-authenticated HTTP + JSON file | Asterisk helper + plugin | Creates the AudioSocket session before `Answer()`; disabled/unavailable duty fails closed. |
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

## ElevenLabs v2 sequence

In v2 the call-control plugin is unchanged. Only the Python bridge is swapped:

```mermaid
sequenceDiagram
  participant Ast as Asterisk AudioSocket
  participant Bridge as audiosocket_bridge_elevenlabs.py
  participant RT as OpenAI Realtime text mode
  participant EL as ElevenLabs TTS
  participant Callee as Phone callee

  Ast->>Bridge: UUID(callId)
  Bridge->>RT: session.update output_modalities=["text"]
  Bridge->>RT: response.create greeting text
  RT-->>Bridge: response.output_text.*
  Bridge->>EL: /v1/text-to-speech/{voice_id}/stream model=eleven_flash_v2_5
  EL-->>Bridge: PCM stream
  Bridge-->>Ast: AudioSocket PCM frames
  Ast-->>Callee: RTP voice
```

Default free-key voice is the premade male `Eric` (`cjVigY5qzO86Huf0OWal`).
Native Russian Voice Library voices such as `Egor` (`C1Jbh3J5Tp1r1TyKaVSY`)
need a paid ElevenLabs plan/API permission; the free test key returned HTTP 402.

## ElevenLabs v2.7 Agent sequence

In v2.7 the OpenClaw plugin and Asterisk dialplan stay unchanged, but the bridge
connects to ElevenLabs Conversational AI instead of OpenAI Realtime. The Agent
must already exist in ElevenLabs; for private agents the bridge first requests a
signed WebSocket URL using `ELEVENLABS_API_KEY`.

```mermaid
sequenceDiagram
  participant Ast as Asterisk AudioSocket
  participant Bridge as audiosocket_bridge_elevenlabs_agent.py
  participant Agent as ElevenLabs Conversational AI Agent
  participant Callee as Phone callee

  Ast->>Bridge: UUID(callId)
  Bridge->>Agent: conversation_initiation_client_data(prompt, language=ru, llm, voice_id)
  Agent-->>Bridge: conversation_initiation_metadata(audio formats)
  Agent-->>Bridge: first-message audio
  Bridge-->>Ast: AudioSocket PCM frames
  Ast-->>Callee: RTP voice
  Callee-->>Ast: RTP speech
  Ast-->>Bridge: AudioSocket PCM frames
  Bridge->>Agent: user_audio_chunk base64 PCM
  Agent-->>Bridge: user_transcript + agent_response + audio
  Bridge->>Bridge: patch transcript/result JSON
```

Latency note: v2.7 removes the OpenAI-text → ElevenLabs-TTS double hop from v2,
but it depends on ElevenLabs Agent turn detection and the selected LLM. Start
with `qwen3-4b` for cheapest/fastest; if Russian dialog quality is weak, try
`qwen3-30b-a3b` or `qwen36-35b-a3b`.

## Why the bridge greets first

Humans often answer and wait. If the bridge waits for inbound audio before
creating the realtime response, both sides hear silence. The bridge therefore
starts the realtime session immediately after the 16-byte AudioSocket UUID
handshake and sends `response.create` before receiving the first caller frame.

## Known failure modes covered by tests

1. AMI replies are `Response:` frames, not `Event:` frames.
2. Session status cannot be overwritten from `failed` back to `completed`.
3. The v2.7 inbound path never invents a generic identity: missing session JSON requires an active phone duty or fails closed.
4. AudioSocket UUID must be a real RFC-4122 UUID, not Asterisk `${UNIQUEID}`.
5. v2.7 sends `conversation_initiation_client_data` immediately after UUID, so
   the ElevenLabs Agent can speak first without waiting for caller audio.

## Inbound guarded sequence

```mermaid
sequenceDiagram
  participant Caller
  participant Ast as Asterisk
  participant Plugin as OpenClaw plugin
  participant Bridge as ElevenLabs Agent bridge
  participant Agent as OpenClaw consult

  Caller->>Ast: SIP/RTP inbound call
  Ast->>Plugin: POST /voice/inbound-session (UUID, caller, called)
  alt duty inactive or control unavailable
    Plugin-->>Ast: 409/error
    Ast-->>Caller: Hangup(21), before Answer()
  else duty active
    Plugin->>Plugin: write inbound + guarded session JSON
    Plugin-->>Ast: 200, same UUID
    Ast->>Bridge: Answer + AudioSocket(UUID)
    Bridge->>Bridge: expose consult_openclaw only for inbound guarded
    Bridge->>Plugin: POST /voice/consult (at most once)
    Plugin->>Agent: bounded read-only consult, hard timeout
    Agent-->>Plugin: short Russian guidance
    Plugin-->>Bridge: client tool result
    Bridge->>Plugin: authenticated call.completed event
    Plugin->>Plugin: durable inbox + owner session delivery
  end
```
