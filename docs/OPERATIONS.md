# Runbook

## Where things live on disk

```text
/var/lib/__ASTERISK_DIR__/voice/novofon/sessions/<uuid>.json    per-call JSON
/var/log/__ASTERISK_DIR__/full                                asterisk dialplan logs
journalctl -u audiosocket-bridge.service               bridge logs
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

1. Stop bridge (`systemctl stop audiosocket-bridge.service`)
2. Curl the .env path with no body, ensure `OPENAI_API_KEY` is set
3. Rerun `python3 bridge/test_audiosocket_bridge.py -v`
4. Try dry-run path: a 16-byte hex UUID handshake against `127.0.0.1:8090` must produce `0x10` audio frames back. Tests cover this regression.
