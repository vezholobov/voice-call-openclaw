# AudioSocket protocol reference

The Asterisk module `app_audiosocket.so` (built into Asterisk 20+) exposes
one TCP server per call. The first inbound packet is a UUID handshake:

```text
+------+-----------------+--------------------+
| type | length (BE u16) | payload           |
+------+-----------------+--------------------+
| 0x01 | 16              | UUID (binary)     |
| 0x10 | 0..65535        | 8 kHz 16-bit LE   |
| 0x11 | 0..65535        | 12 kHz 16-bit LE  |
| 0x12 | 0..65535        | 16 kHz 16-bit LE  |
| 0x13 | 0..65535        | 24 kHz 16-bit LE  |
| 0x14 | 0..65535        | 32 kHz 16-bit LE  |
| 0x15 | 0..65535        | 44.1 kHz 16-bit LE|
| 0x16 | 0..65535        | 48 kHz 16-bit LE  |
| 0x17 | 0..65535        | 96 kHz 16-bit LE  |
| 0xFF | -               | hangup terminate  |
+------+-----------------+--------------------+
```

The UUID must be a real RFC-4122 v4 UUID, not `${UNIQUEID}` (which is
`digits.timestamp` and breaks the handshake). The bridge generates
fresh UUIDs at start of each call and reuses the value the plugin
writes to `__AUDIO_SOCKET_CALL_ID`.

## Frame framing

```text
[1 byte type][2 byte BE length][length bytes payload]
```

Stream-side channels (8 kHz) default to `type=0x10`. The bridge sends
`type=0x10` consistently in production. Codec for the dialplan audio
must align with `__AUDIO_SOCKET_*` channel variables if the operator
overrides them.

## Hangup

The bridge writes the sentinel by closing the TCP socket. Do NOT write
`type=0xFF` unless the upstream module is configured to accept it,
because Asterisk will not interpret a sentinel as hangup cleanly
(your `Hangup()` action on the dialplan is the canonical way).
