# Install checklist

This page is the compact command checklist. The full business/process guide is
`docs/NOVOFON_TO_OPENCLAW.md`.

## 0. Prerequisites

- Linux host with Docker Compose v2 and Python 3.11+.
- A SIP provider account with SIP credentials and a virtual number.
- Public reachability for SIP/RTP, or a router/VPS that forwards only provider
  edge IPs to the Asterisk host.
- An OpenClaw bot container that can reach the host-side AMI relay.

## 1. Fill placeholders

Edit local copies only; do not commit edited secrets.

```bash
cp -r asterisk/conf /opt/voice-call-openclaw-conf
$EDITOR /opt/voice-call-openclaw-conf/pjsip.conf
$EDITOR /opt/voice-call-openclaw-conf/manager.conf
```

Replace:

| Placeholder | Value source |
|---|---|
| `__PUBLIC_IP__` | public SIP/SDP IP of the host/VPS |
| `__LAN_CIDR__` | local network CIDR seen by Asterisk |
| `__SIP_LOGIN__`, `__SIP_PASSWORD__` | provider portal employee/SIP line |
| `__AMI_SECRET__` | locally generated AMI secret |
| `__PROVIDER_SIP_EDGE_IP_N__` | provider docs/support or observed SIP traffic |

## 2. Start Asterisk

```bash
cd asterisk
docker compose up -d --build
docker exec voice-call-asterisk /usr/sbin/asterisk -rx "core show version"
docker exec voice-call-asterisk /usr/sbin/asterisk -rx "module show like audiosocket"
docker exec voice-call-asterisk /usr/sbin/asterisk -rx "pjsip show registrations"
```

## 3. Install AMI relay

```bash
sudo cp scripts/systemd/asterisk-ami-relay.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now asterisk-ami-relay.service
ss -ltnp | grep 15038
```

The relay exists because Asterisk AMI should bind to `127.0.0.1:5038`, while a
Docker-bridge OpenClaw bot cannot reach the host loopback.

## 4. Start the AudioSocket bridge

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install 'websockets>=11' numpy scipy
cp bridge/audiosocket_bridge.env.example bridge/audiosocket_bridge.env
$EDITOR bridge/audiosocket_bridge.env
python3 -m unittest discover -s bridge -p 'test_*.py' -v

# v1: OpenAI Realtime does STT + dialog + TTS.
python3 bridge/audiosocket_bridge.py --host 127.0.0.1 --port 8090

# v2: OpenAI Realtime does STT/VAD + dialog text; TTS is selectable.
# ElevenLabs: TTS_PROVIDER=elevenlabs + ELEVENLABS_API_KEY.
# GenVoice: TTS_PROVIDER=genvoice + GENVOICE_API_KEY + GENVOICE_VOICE_ID.
python3 bridge/audiosocket_bridge_elevenlabs.py --host 127.0.0.1 --port 8090

# v2.7: ElevenLabs Agent does ASR + LLM + TTS; OpenAI is not in the bridge path.
# Requires ELEVENLABS_AGENT_ID and, for private agents, ELEVENLABS_API_KEY.
python3 bridge/audiosocket_bridge_elevenlabs_agent.py --host 127.0.0.1 --port 8090
```

For systemd, adjust `scripts/systemd/audiosocket-bridge.service` (v1),
`scripts/systemd/audiosocket-bridge-elevenlabs.service` (selectable v2),
`scripts/systemd/audiosocket-bridge-genvoice.service` (host-specific fast switch),
or `scripts/systemd/audiosocket-bridge-elevenlabs-agent.service` (v2.7) paths and
copy one of them to `/etc/systemd/system/`.

## 5. Build and install the OpenClaw plugin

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

Configure the bot with env vars or plugin config:

```text
NOVOFON_ASTERISK_HOST=__AST_HOST__
NOVOFON_ASTERISK_AMI_PORT=15038
NOVOFON_ASTERISK_AMI_USER=openclaw-agent
NOVOFON_ASTERISK_AMI_SECRET=<secret from manager.conf>
NOVOFON_SESSION_DIR=/var/lib/openclaw/voice/novofon/sessions
```

## 6. Smoke test

```bash
# From the bot, ask the agent to call a test number with a harmless task.
# Then inspect Asterisk:
docker exec voice-call-asterisk /usr/sbin/asterisk -rx "core show channels concise"

# Session output:
find /path/to/shared/sessions -type f -name '*.json' -printf '%T@ %p\n' | sort -n | tail -1
```
