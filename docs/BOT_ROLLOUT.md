# Roll out to another OpenClaw bot

Use this when the telephony stack already exists and you need to enable another
OpenClaw bot.

## Option 1 — one shared telephony stack, many bots

```mermaid
flowchart LR
  Ast[Asterisk + AudioSocket bridge] <-->|AMI relay ports| Bot1[Bot A plugin]
  Ast <-->|AMI relay ports| Bot2[Bot B plugin]
  Ast <-->|AMI relay ports| Bot3[Bot C plugin]
  Ast <-->|SIP/RTP| Provider[Provider PBX]
```

Good for a small trusted fleet. Use separate `sessionDir` values per bot to keep
transcripts and call state isolated:

```text
/home/node/.openclaw/voice/novofon/bot-a/sessions
/home/node/.openclaw/voice/novofon/bot-b/sessions
```

## Option 2 — isolated stack per bot

```mermaid
flowchart TB
  BotA[Bot A] --> AstA[Asterisk A + bridge A + SIP login A]
  BotB[Bot B] --> AstB[Asterisk B + bridge B + SIP login B]
```

Best when clients/projects must be separated. Each bot gets its own SIP login,
AMI secret, bridge port and session directory.

## Files to copy

| Source path | Destination | Notes |
|---|---|---|
| `plugin/openclaw-novofon-voice-call-*.tgz` | bot container `/home/node/.openclaw/` | Build with `npm pack` after `npm test`. |
| `examples/openclaw-plugin-config.example.json` | local operator notes | Copy into the bot config system and fill placeholders. |
| `examples/bot-env.example` | bot env/secret store | Never commit the filled file. |
| `bridge/audiosocket_bridge.py` | host running the bridge | Shared or per-bot. |
| `bridge/audiosocket_bridge.env.example` | bridge env template | Fill `OPENAI_API_KEY` locally only. |
| `scripts/systemd/asterisk-ami-relay.service` | host `/etc/systemd/system/` | Use a unique port if several relays exist. |
| `scripts/systemd/audiosocket-bridge.service` | host `/etc/systemd/system/` | Adjust paths/user before enabling. |

## Per-bot install steps

1. Build once:

```bash
cd plugin
npm install
npm test
npm pack
```

2. Copy and install in the target bot:

```bash
docker cp openclaw-novofon-voice-call-*.tgz openclaw-bot-N:/home/node/.openclaw/
docker exec openclaw-bot-N openclaw plugins install /home/node/.openclaw/openclaw-novofon-voice-call-*.tgz --force
docker exec openclaw-bot-N openclaw plugins inspect novofon-voice-call
docker restart openclaw-bot-N
```

3. Configure the bot:

```text
enabled=true
fromNumber=<bot caller ID in E.164>
novofon.asteriskHost=<host/VPN address>
novofon.asteriskAmiPort=<relay port, default 15038>
novofon.asteriskAmiUser=openclaw-agent
NOVOFON_ASTERISK_AMI_SECRET=<secret from manager.conf>
sessionDir=<directory visible to bot and bridge>
```

4. Confirm AMI reachability from inside the bot:

```bash
docker exec openclaw-bot-N node -e '
  const net=require("net");
  const s=net.createConnection({host:process.env.NOVOFON_ASTERISK_HOST||"__AST_HOST__",port:Number(process.env.NOVOFON_ASTERISK_AMI_PORT||15038),timeout:1500},()=>{console.log("AMI OPEN");s.end()});
  s.on("error",e=>{console.error(e.code);process.exit(1)});
'
```

5. Ask the bot for a harmless call, then check status:

```text
Call the test number, say this is a voice-agent smoke test, ask whether the audio
is understandable, end the call, and summarize the result.
```

## Verification before handing over

```bash
./scripts/scan-secrets.sh .
cd plugin && npm test
cd ../bridge && python test_audiosocket_bridge.py -v
cd ../asterisk && docker compose config -q
```
