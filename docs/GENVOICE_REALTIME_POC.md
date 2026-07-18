# GenVoice Realtime TTS in bridge v2

Updated: 2026-07-18

## Status

Implemented and verified without switching the production bridge.

The active production path remains `audiosocket_bridge_elevenlabs_agent.py` (v2.7). The updated v2 path keeps OpenAI Realtime for STT, server VAD, dialog, and function calling, while `TTS_PROVIDER` selects ElevenLabs or GenVoice:

```text
PSTN ↔ Asterisk AudioSocket ↔ OpenAI Realtime text
                                      ↓ response.output_text.delta
                              GenVoice Realtime TTS
                                      ↓ pcm_8000
                              Asterisk AudioSocket
```

Local Whisper/STT is intentionally out of scope for this version.

## Implementation

### `bridge/genvoice_realtime_tts.py`

`GenVoiceRealtimeTtsClient` implements the WebSocket protocol at:

```text
wss://api.genvoice.ru/v1/api/tts/stream
```

Lifecycle:

1. Connect with WebSocket protocol pings disabled.
2. Send `session.begin` with the API key, voice, speed, output format, inactivity timeout, and buffer thresholds.
3. Wait for `session.created`/`session.ready` before OpenAI is allowed to start the first response.
4. Stream OpenAI text deltas as `text.chunk`.
5. Send `text.end` after the completed OpenAI text response.
6. Decode each base64 `audio.chunk` and make PCM available immediately.
7. Complete on `generation.complete` or drain on `generation.interrupted`.
8. Send application-level `ping` keepalives and close with `session.end`.

Exactly one background coroutine owns `recv()`. Audio, completion, interrupt, pong, and error events are dispatched from that receiver, preventing concurrent-reader races.

### Updated v2 bridge

`bridge/audiosocket_bridge_elevenlabs.py` now accepts:

```text
TTS_PROVIDER=elevenlabs|genvoice
```

The GenVoice implementation:

- starts TTS on the first OpenAI `response.output_text.delta`;
- feeds later deltas before the LLM response is complete;
- forwards PCM to the existing bounded AudioSocket playback queue;
- uses `pcm_8000` directly for PSTN, avoiding unnecessary resampling;
- maps barge-in to GenVoice `interrupt` and OpenAI `response.cancel` only when the OpenAI response is still active;
- discards already in-flight GenVoice audio after interruption;
- records transcript/session state and posts the normal bridge completion event.

## v2 production parity

The old v2 was also brought up to the current control-plane contract:

- fail-closed inbound phone duty;
- exact or scenario-derived first message;
- personal-assistant identity for inbound calls;
- single-shot inbound guarded `consult_openclaw` function calling;
- authenticated consult and bridge-event requests;
- consult timeout, audit, and repeat protection;
- outbound sessions expose no consult tools;
- benign `response_cancel_not_active` races do not fail the call;
- completion events and final transcript/result persistence;
- no canned `Понял`/`Хорошо`/`Отлично` starter on every response.

## Configuration

Never commit live credentials.

```dotenv
TTS_PROVIDER=genvoice
GENVOICE_API_KEY=REPLACE_ME
GENVOICE_WS_URL=wss://api.genvoice.ru/v1/api/tts/stream
GENVOICE_VOICE_ID=66cec8e5-c020-411a-996f-da7208baead1
GENVOICE_OUTPUT_FORMAT=pcm_8000
GENVOICE_SPEED=1.0
GENVOICE_INACTIVITY_TIMEOUT=180
GENVOICE_FIRST_CHUNK_THRESHOLD=50
GENVOICE_SUBSEQUENT_CHUNK_THRESHOLD=80
```

The tested voice ID is the public Russian male voice **Артём**.

## Verification results

### Unit and regression tests

```text
Bridge Python tests:   49 passed
Plugin Node tests:     32 passed
Asterisk control tests: 8 passed
```

The GenVoice-specific tests cover:

- production `session.begin` payload;
- text arriving incrementally before `text.end`;
- audio streaming while text is still arriving;
- interrupt drain and suppression of in-flight audio;
- server error propagation;
- OpenAI text-delta → GenVoice PCM → AudioSocket queue integration.

### Live GenVoice API smoke test

Real GenVoice WebSocket synthesis with voice Артём and `pcm_8000`:

```text
Connect:                 357.1 ms
Audio before text.end:   yes
First audio from start:  2071.0 ms
Generation request:      2508.0 ms
Generated audio:         8.441 s / 135058 bytes
```

### Full no-PSTN end-to-end

An alternate bridge was started on `127.0.0.1:8091`; production remained on `8090`. A synthetic AudioSocket client performed the complete path:

```text
AudioSocket UUID/session
→ exact first message from OpenAI
→ GenVoice PCM playback
→ 8 kHz caller audio into OpenAI STT/VAD
→ second OpenAI response
→ GenVoice PCM playback
→ completed session JSON
```

Observed result:

```text
First assistant audio:   82,208 bytes / 5.138 s
Second assistant audio:  50,892 bytes / 3.181 s
Session status:          completed
Result success:          true
```

Transcript:

```text
assistant: Здравствуйте. Это сквозная проверка GenVoice. Произнесите тестовую фразу.
callee: Здравствуйте! Я личный ассистент Виталия. Чем могу помочь? Это проверка потокового синтеза речи через телефонный канал.
assistant: Контрольная фраза GenVoice прошла успешно.
```

The combined playback artifact is `/tmp/genvoice-openai-audiosocket-e2e-combined.wav`; the first and second turns are also saved separately with `-first.wav` and `-second.wav` suffixes.

## Switching and rollback

The v2/GenVoice unit must remain disabled until an explicit production switch. It conflicts with `audiosocket-bridge.service` because both listen on `127.0.0.1:8090`.

Switch:

```bash
sudo systemctl start audiosocket-bridge-genvoice.service
```

Rollback:

```bash
sudo systemctl stop audiosocket-bridge-genvoice.service
sudo systemctl start audiosocket-bridge.service
```

Before either operation, verify that `asterisk -rx 'core show channels concise'` returns no active calls.

## Credential note

If a live key was ever posted in a chat, ticket, or log, rotate it after verification even when the repository secret scan is clean.
