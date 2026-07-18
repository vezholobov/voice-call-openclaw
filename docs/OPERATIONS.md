# Runbook

## Where things live on disk

```text
/var/lib/openclaw/voice/novofon/sessions/<uuid>.json    per-call JSON
/var/log/__ASTERISK_DIR__/full                                asterisk dialplan logs
journalctl -u audiosocket-bridge.service               v1 bridge logs
journalctl -u audiosocket-bridge-elevenlabs.service    v2 ElevenLabs TTS bridge logs
journalctl -u audiosocket-bridge-elevenlabs-agent.service v2.7 ElevenLabs Agent bridge logs
~/.openclaw/extensions/novofon-voice-call/dist/        plugin after install
```

## Day-to-day checks

```bash
# registrations
docker exec __ASTERISK_CONTAINER__ /usr/sbin/asterisk -rx "pjsip show registrations"

# identify match
docker exec __ASTERISK_CONTAINER__ /usr/sbin/asterisk -rx "pjsip show identify novofon-out"

# AudioSocket listener
ss -ltnp | grep -E ':(5038|8090|15038)'

# last session file
ls -tr /var/lib/__ASTERISK_DIR__/voice/novofon/sessions/ | tail -1 \
    | xargs -I {} cat /var/lib/__ASTERISK_DIR__/voice/novofon/sessions/{} | jq .
```

## Re-attempt a stuck session

If the `voice_call_novofon` tool reported `status=active` forever:

1. `docker exec __ASTERISK_CONTAINER__ /usr/sbin/asterisk -rx "core show channels concise"` — find the local channel
2. `docker exec __ASTERISK_CONTAINER__ /usr/sbin/asterisk -rx "hangup request <channel-id>"`
3. Patch the session JSON manually to `status=failed`, `result.error="operator_terminated"`.
4. Restar the bridge once (`systemctl restart audiosocket-bridge.service`) — it loses in-flight state but clears handlers.

## Plugin audit

```bash
docker exec <bot> openclaw plugins inspect novofon-voice-call
docker exec <bot> openclaw plugins disable novofon-voice-call
docker exec <bot> openclaw plugins enable  novofon-voice-call
```

Disable to keep the plugin loaded but stop it from participating in
Originate calls. Use `enable --force` after a configSchema change to
clear the SQLite cache (see upstream `voice-telephony-openclaw-plugin`
skill pitfall on the manifest cache).

## Backups before a change

```bash
cp /etc/__ASTERISK_DIR__/pjsip.conf /etc/__ASTERISK_DIR__/pjsip.conf.bak-$(date +%Y%m%d-%H%M%S)
docker exec __ASTERISK_CONTAINER__ /usr/sbin/asterisk -rx "dialplan save"
docker exec <bot> openclaw plugins export novofon-voice-call \
    > /tmp/novofon-plugin-bak-$(date +%Y%m%d-%H%M%S).json
```

## Roll-forward if the bridge breaks the WAV path

1. Stop the active bridge (`systemctl stop audiosocket-bridge.service`, `systemctl stop audiosocket-bridge-elevenlabs.service`, or `systemctl stop audiosocket-bridge-elevenlabs-agent.service`).
2. Check the `.env`: v1 needs `OPENAI_API_KEY`; v2 always needs `OPENAI_API_KEY` and additionally either `ELEVENLABS_API_KEY` (`TTS_PROVIDER=elevenlabs`) or `GENVOICE_API_KEY` + `GENVOICE_VOICE_ID` (`TTS_PROVIDER=genvoice`); v2.7 needs `ELEVENLABS_AGENT_ID` and usually `ELEVENLABS_API_KEY`.
3. Rerun `python3 -m unittest discover -s bridge -p 'test_*.py' -v`.
4. Try dry-run path: a 16-byte hex UUID handshake against `127.0.0.1:8090` must produce `0x10` audio frames back. Tests cover this regression.

## ElevenLabs v2 quick facts

- Use `audiosocket_bridge_elevenlabs.py` when you want ElevenLabs voice quality but keep the same OpenClaw plugin/Asterisk path.
- Recommended cheap/fast TTS model: `eleven_flash_v2_5` (0.5 character-cost multiplier; low latency).
- `eleven_turbo_v2_5` is also cheap/fast; use it if Flash misbehaves on a voice.
- `eleven_multilingual_v2` is higher-quality but slower and 2x the Flash character cost.
- Native Russian male library voices require a paid ElevenLabs plan/API permission. The free test key can use the premade male `Eric` (`cjVigY5qzO86Huf0OWal`) but library voice `Egor` returned HTTP 402.

## GenVoice v2 quick facts

- Set `TTS_PROVIDER=genvoice`; OpenAI Realtime remains responsible for STT, VAD, dialog, and function calling.
- The transport connects to `wss://api.genvoice.ru/v1/api/tts/stream`, waits for `session.created`, streams OpenAI text deltas as `text.chunk`, and forwards decoded `audio.chunk` PCM to AudioSocket.
- Production defaults: `pcm_8000`, voice Артём `66cec8e5-c020-411a-996f-da7208baead1`, speed `1.0`, first/subsequent thresholds `50/80`, inactivity timeout `180` seconds.
- Barge-in clears queued AudioSocket frames, interrupts GenVoice, drains in-flight chunks without playing them, and cancels OpenAI only when a response is still active.
- Store `GENVOICE_API_KEY` only in a mode `0600` env file. Never place it in the repository or systemd unit text.
- Fast rollback: stop the disabled v2/GenVoice unit and start `audiosocket-bridge.service`; the active v2.7 code and env remain unchanged.

## ElevenLabs v2.7 quick facts

- Use `audiosocket_bridge_elevenlabs_agent.py` when you want to remove OpenAI from the bridge path entirely.
- It connects to `wss://api.elevenlabs.io/v1/convai/conversation?agent_id=...` or obtains a signed URL for a private Agent.
- The Agent handles ASR + text model + TTS. Runtime overrides pass the per-call prompt, `language=ru`, selected LLM, and `ELEVENLABS_VOICE_ID`.
- Cheap/fast LLM default: `qwen3-4b`; try `qwen3-30b-a3b` or `qwen36-35b-a3b` for better Russian dialog quality.
- The ElevenLabs Agent's Security settings must allow overrides for system prompt, first message, language, LLM, and voice ID if you want per-call customization from OpenClaw.

## Inbound phone duty operations

- Manage duty through `voice_call_novofon` actions `phone_duty_set`,
  `phone_duty_get`, and `phone_duty_disable`. Use `activeUntil` for an automatic
  cutoff after a weekend/shift. Omitting `briefing` from `phone_duty_set` uses the
  permanent personal-secretary briefing, so the normal operator command is simply
  “включи телефонное дежурство”.
- Asterisk executes `/var/lib/asterisk/voice/novofon/novofon_inbound_session.sh`
  before `Answer()`. The helper uses a three-second HTTP ceiling and fails closed.
- Store the gateway bearer header in root-only
  `/var/lib/asterisk/voice/novofon/control.curlrc`; do not put it in the dialplan.
- Set `NOVOFON_CONTROL_TOKEN`, `NOVOFON_PHONE_DUTY_URL`,
  `NOVOFON_CONSULT_URL`, `NOVOFON_BRIDGE_EVENTS_URL`, and
  `ELEVENLABS_CONSULT_TOOL_ID` in the bridge env.
- `consult_openclaw` is exposed only for inbound guarded sessions. The plugin
  permits one attempt, uses a five-second ceiling, and persists the outcome in
  `session.consult`. Outbound remains `consult.mode=off`.
- ElevenLabs requires every runtime `tool_id` to also be attached to the Agent's
  base prompt. The bridge checks this before each guarded inbound connection and
  self-heals a missing attachment through the ElevenLabs Agent API. A
  `Client tool ... not found in agent config` close event is the characteristic
  cause of an answered-but-silent call.
- The first inbound phrase is derived from operator forms including `Приветствие`,
  `Представляйся`, `Первая реплика`, and `Начни`; keep the actual phrase quoted.
- If an inbound caller hears silence for about 15–20 seconds and agent audio only
  appears while hanging up, time the Agent GET, signed-URL GET, and WebSocket
  handshake separately. A repeated five-second delay in every stage is DNS
  fallback latency, not an RTP/TTS failure. On corporate/VPN hosts, do **not**
  rewrite global DNS: isolate the bridge service with
  `BindReadOnlyPaths=/run/systemd/resolve/stub-resolv.conf:/etc/resolv.conf`.
  Verify from its mount namespace; combined ElevenLabs setup should be about
  1–2 seconds rather than roughly 16 seconds.
- Completed calls are appended to `.completion-events.jsonl`. User-visible
  notification is sent directly through the configured Telegram bot and is not
  considered delivered until Telegram's `message_id` is stored under
  `delivery.telegram`. A background orphan scanner retries terminal sessions
  without an ACK; concurrent bridge/watcher/scanner triggers are coalesced by
  `callId`. The persistent `.completion-notifier-enabled-at` marker prevents
  historical calls from being replayed on first deployment. Next-turn injection
  and system events are context only; they are not a wake mechanism.

Verification without PSTN:

```bash
cd plugin && npm test
cd ../bridge && python3 -m unittest discover -s . -p 'test_*.py' -v
cd ../asterisk && python3 -m unittest test_inbound_control -v
docker exec __ASTERISK_CONTAINER__ asterisk -rx 'dialplan show from-novofon'
```
