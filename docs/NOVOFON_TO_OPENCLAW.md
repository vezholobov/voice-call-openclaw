# Novofon registration → Asterisk → OpenClaw bot: full implementation guide

This guide describes the complete path from a new Novofon account to a working
OpenClaw bot that can place a real phone call, speak/listen in real time, and
return transcript/result to the chat.

All values in this repository are placeholders. Never paste live phone numbers,
account IDs, passwords, API keys, personal domains or host IPs into git.

## 1. Executive summary

Novofon is used for telephony reachability: virtual number, SIP trunk, SIP/RTP,
Call API and webhooks. It is **not** used as a live audio API because Novofon
has no Media Stream endpoint. Asterisk terminates SIP/RTP and exposes raw audio
through `app_audiosocket`. A Python bridge connects that audio to a realtime
speech model. OpenClaw controls the call with a standalone AMI plugin.

```mermaid
flowchart LR
  A[Novofon account] --> B[Virtual number]
  B --> C[SIP login / employee line]
  C --> D[Asterisk PJSIP registration]
  D --> E[AudioSocket bridge]
  E --> F{Voice engine}
  F --> F1[OpenAI Realtime\nSTT+LLM+TTS]
  F --> F2[OpenAI Realtime text\n+ ElevenLabs TTS]
  G[OpenClaw bot] --> H[novofon-voice-call plugin]
  H --> D
  E --> H
```

## 2. Why exactly this architecture?

### 2.1 What Novofon provides

| Capability | Novofon support | Use in this stack |
|---|---:|---|
| Virtual phone numbers | Yes | Public inbound/outbound number |
| SIP account / SIP trunk | Yes | Real-time audio path into Asterisk |
| Call API | Yes | Optional calls/history/management |
| HTTP event notifications | Yes | Optional call lifecycle metadata |
| Live PCM/WebSocket media stream | No | Must be replaced with SIP + Asterisk |

### 2.2 Why Asterisk

- It is stable and speaks SIP/RTP correctly.
- Asterisk 20 includes `app_audiosocket.so`; no external C module is needed.
- `AudioSocket(UUID,host:port)` gives a simple binary stream: UUID first, then
  audio frames.
- AMI is enough for call control and works from a small standalone plugin.

### 2.3 Why the plugin only controls the call

The plugin runs inside OpenClaw's bot container. It should not process live RTP,
resample audio, or hold long-lived realtime model sockets. It writes the call
mission to session JSON, originates/hangs up through AMI, and later reads the
bridge result.

## 3. Infographic: data/control/audio separation

```mermaid
flowchart TB
  subgraph Audio[Audio plane]
    N1[Novofon SIP/RTP] --> A1[Asterisk PJSIP]
    A1 --> B1[AudioSocket PCM]
    B1 --> R1[Realtime model / ElevenLabs voice]
  end

  subgraph Control[Control plane]
    O1[OpenClaw tool call] --> P1[Plugin]
    P1 --> M1[AMI Originate/Hangup]
    M1 --> A1
  end

  subgraph Result[Result plane]
    P1 --> S1[session JSON: task]
    B1 --> S1
    S1 --> O1
  end
```

## 4. From Novofon registration to SIP credentials

### Step 4.1 — Create account

1. Open Novofon registration/login page.
2. Register as the required entity type (individual/company according to your
   use case).
3. Confirm email/phone as requested by Novofon.
4. Add payment method/top up enough balance for test calls and a virtual number.
5. Do not use personal test data in repo/docs; keep it in a password manager.

Record locally, outside git:

```text
NOVOFON_PORTAL_LOGIN=<portal login>
NOVOFON_ACCOUNT_ID=<account id if shown>
NOVOFON_SUPPORT_CASE=<ticket id if support enables SIP trunk>
```

### Step 4.2 — Enable required services/components

In the portal, enable/check these capabilities:

| Component | Required? | Why |
|---|---:|---|
| Virtual PBX / employees | Yes | SIP login usually belongs to an employee/PBX line |
| SIP lines / external equipment | Yes | Asterisk registers as a SIP endpoint |
| Incoming route / scenario / SIP-URI | Yes for inbound | Routes the virtual number to the SIP endpoint |
| HTTP notifications | Optional | Extra call lifecycle events |
| Call API Basic/Management | Optional | Useful for provider-side history/management |
| Informer | Optional | One-way TTS calls without realtime dialog |

If a capability is hidden, ask Novofon support to enable SIP external equipment
and inbound SIP routing for your account/tariff.

### Step 4.3 — Buy or attach a virtual number

1. Choose a virtual number type (mobile/landline/toll-free depending on your
   business case).
2. Bind it to the PBX account.
3. Create an incoming route:
   - easiest reliable route for this architecture: SIP/SIP-URI route to your
     Asterisk public address or to the employee/SIP line registered by Asterisk;
   - alternative route: incoming scenario that calls the employee line.
4. Disable/close the web softphone while testing, otherwise it can register the
   same SIP account and steal inbound calls.

### Step 4.4 — Create employee/SIP line

In the employee or external-equipment card, collect locally:

```text
SIP_SERVER=sip.novofon.ru
SIP_PORT=5060
SIP_LOGIN=<provider SIP login>
SIP_PASSWORD=<provider SIP password>
SIP_EXTENSION=<internal extension, if any>
```

Portal toggles that usually matter:

- external equipment / SIP phone enabled;
- inbound SIP/SIP-URI allowed;
- active registration table shows your Asterisk user agent, not only web
  softphone;
- virtual number route uses the SIP target/scenario you expect.

### Step 4.5 — API key and IP whitelist (optional but recommended)

For Call/Data API and webhooks:

1. Generate the API key/secret in the portal.
2. Add the actual egress IP of the host making API calls to the API whitelist.
3. Store the secret in a secret manager or local `.env`, never in git.
4. Remember: API access still does not provide live audio.

## 5. Network design

### Option A — public VPS (simplest)

Run Asterisk on a VPS with a static public IP. Open only:

| Port | Protocol | Source | Destination |
|---|---|---|---|
| 5060 | UDP (and maybe TCP) | provider SIP edges | Asterisk |
| 10000-20000 | UDP | provider RTP edges | Asterisk |
| 15038 | TCP | OpenClaw bot network only | AMI relay |
| 8090 | TCP | localhost only | AudioSocket bridge |

### Option B — home/office host behind router

1. Give the Asterisk host a static LAN lease.
2. DNAT provider edge IPs only: UDP/5060, optional TCP/5060, UDP/10000-20000.
3. Do not expose AMI to WAN.
4. In `pjsip.conf`, set `external_media_address` and `media_address` to the
   public IP, and `local_net` to the LAN CIDR.

`script/r3p-firewall-novofon.sh` is an OpenWrt-style template. Edit all
placeholders before use.

## 6. Deploy Asterisk

1. Replace placeholders in `asterisk/conf/pjsip.conf` and
   `asterisk/conf/manager.conf`.
2. Build and start:

```bash
cd asterisk
docker compose up -d --build
docker exec voice-call-asterisk /usr/sbin/asterisk -rx "core show version"
docker exec voice-call-asterisk /usr/sbin/asterisk -rx "module show like audiosocket"
docker exec voice-call-asterisk /usr/sbin/asterisk -rx "pjsip show registrations"
```

Expected:

- Asterisk version prints normally;
- `app_audiosocket.so` is loaded;
- provider registration is `Registered`;
- no live secrets appear in `git diff`.

## 7. Deploy AudioSocket bridge

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install 'websockets>=11' numpy scipy
cp bridge/audiosocket_bridge.env.example bridge/audiosocket_bridge.env
$EDITOR bridge/audiosocket_bridge.env
python3 bridge/test_audiosocket_bridge.py -v
python3 bridge/test_audiosocket_bridge_elevenlabs.py -v
python3 bridge/test_audiosocket_bridge_elevenlabs_agent.py -v

# v1: OpenAI Realtime voice.
python3 bridge/audiosocket_bridge.py --host 127.0.0.1 --port 8090

# v2: OpenAI Realtime text + ElevenLabs TTS.
python3 bridge/audiosocket_bridge_elevenlabs.py --host 127.0.0.1 --port 8090

# v2.7: ElevenLabs Agent does ASR + LLM + TTS; no OpenAI bridge dependency.
python3 bridge/audiosocket_bridge_elevenlabs_agent.py --host 127.0.0.1 --port 8090
```

Important bridge behavior:

- it waits for the AudioSocket UUID frame;
- it reads the same UUID's session JSON created by the plugin;
- v1/v2 keep the legacy generic fallback if session JSON is missing;
- v2.7 inbound calls require a pre-created active phone-duty session and fail closed instead of inventing an identity;
- v1 sends an OpenAI Realtime `response.create` immediately, before first inbound
  human PCM, so the bot can greet first;
- v2 sends Realtime `response.create` in text mode, then streams that text
  through ElevenLabs TTS (`eleven_flash_v2_5` by default).
- v2.7 sends `conversation_initiation_client_data` to ElevenLabs Agent
  immediately after UUID; ElevenLabs then handles ASR, the LLM, and TTS in one
  Agent WebSocket session.

## 8. Install AMI relay

Asterisk AMI should stay on localhost. The relay exposes a controlled LAN/VPN
port for Docker-bridge bots.

```bash
sudo cp scripts/systemd/asterisk-ami-relay.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now asterisk-ami-relay.service
ss -ltnp | grep 15038
```

Tighten `bind=` in the service if the host has untrusted interfaces.

## 9. Install plugin in OpenClaw

```bash
cd plugin
npm install
npm test
npm pack

docker cp openclaw-novofon-voice-call-*.tgz openclaw-bot-N:/var/lib/openclaw/
docker exec openclaw-bot-N openclaw plugins install /var/lib/openclaw/openclaw-novofon-voice-call-*.tgz --force
docker exec openclaw-bot-N openclaw plugins inspect novofon-voice-call
docker restart openclaw-bot-N
```

Configure secrets with env vars where possible:

```text
NOVOFON_ASTERISK_HOST=__AST_HOST__
NOVOFON_ASTERISK_AMI_PORT=15038
NOVOFON_ASTERISK_AMI_USER=openclaw-agent
NOVOFON_ASTERISK_AMI_SECRET=<AMI secret>
NOVOFON_SESSION_DIR=/var/lib/openclaw/voice/novofon/sessions
```

## 10. First bot call

Ask the bot something harmless:

```text
Позвони на тестовый номер и скажи: это проверка голосового агента. Если ответят,
узнай удобно ли слышно, затем заверши звонок и верни мне краткий итог.
```

Expected chain:

1. Bot calls `voice_call_novofon`.
2. Plugin writes `<callId>.json` with task/instructions.
3. Plugin sends AMI `Originate`.
4. Asterisk places SIP call.
5. On answer, Asterisk connects `AudioSocket(callId,127.0.0.1:8090)`.
6. Bridge starts the selected realtime session, speaks greeting, records transcript/result.
7. Bot calls `get_status` and receives JSON result.

## 11. Installing the same stack for other bots

### Shared telephony stack, many bots

Use one Asterisk + one bridge, install the plugin in every bot. Give each bot a
separate session directory or a shared directory with bot-specific prefixes.

Pros: simpler SIP/firewall, one provider route. Cons: concurrency and isolation
must be managed in config.

### Isolated stack per bot

Each bot gets its own Asterisk endpoint/SIP login, bridge port, AMI relay port,
and session directory.

Pros: clean isolation. Cons: more SIP lines, more firewall rules.

Per-bot checklist:

- build plugin tarball once, install into each bot;
- set `fromNumber` and AMI env vars per bot;
- create or share session directory visible to bridge and bot;
- restart gateway;
- run one harmless test call;
- scan local overrides before sharing.

## 12. Troubleshooting table

| Symptom | First check | Likely fix |
|---|---|---|
| `pjsip show registrations` not registered | SIP login/password/FQDN | Regenerate SIP password, verify provider component enabled |
| Inbound caller hears busy, Asterisk sees no INVITE | provider route + web softphone | Bind virtual number to SIP route; close web softphone |
| INVITE reaches host but Asterisk says no endpoint | `type=identify` | Add current provider edge IP to identify and firewall allowlist |
| Call connects but silence | bridge logs + AudioSocket UUID | Start bridge, verify port 8090, check session JSON/fallback |
| Bot tool hangs forever | AMI parser/relay | AMI replies must be parsed by `Response:`; run plugin tests |
| Status has no transcript | session directory mismatch | Mount/share the same session path between plugin and bridge |
| Scanner blocks repo push | `scripts/scan-secrets.sh` output | Replace live values with placeholders, amend/recreate git history |

## 13. Why not stock plugin? {#why-not-stock-plugin}

The stock OpenClaw `voice-call` extension is the right abstraction when the
telephony provider itself can stream media to the bot over WebSocket or a
provider-managed voice workflow. That is not Novofon's shape.

Main reasons for this standalone route:

1. **No live media stream in Novofon API.** Call/Data APIs do not expose PCM;
   they manage calls and metadata only.
2. **SIP is the real media API.** Therefore a SIP endpoint must terminate media.
3. **Asterisk already solves SIP/RTP.** Reimplementing SIP in a bot plugin is a
   reliability and security trap.
4. **The built-in OpenClaw voice-call code is not a standalone tarball.** It uses
   workspace-only SDK aliases and provider assumptions. Copying it out breaks
   packaging.
5. **Small control plugin is safer.** AMI actions are easy to test, while audio
   stays in the bridge where latency, resampling, barge-in and model sessions
   belong.

## 14. Pre-share checklist

```bash
./scripts/scan-secrets.sh .
cd plugin && npm test
cd ../bridge && python test_audiosocket_bridge.py -v && python test_audiosocket_bridge_elevenlabs.py -v
cd ../asterisk && docker compose config -q
```

The repo is ready to share only when all commands pass and git history contains
only sanitized placeholder commits.
