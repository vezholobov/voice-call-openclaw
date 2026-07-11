# Security and publication checklist

## Boundaries

1. Asterisk AMI binds to `127.0.0.1:5038`; Docker-bridge bots reach it only
   through the explicit socat relay.
2. SIP/RTP is source-restricted to provider edge IPs at the router/firewall.
3. Model/API keys live in local env files or secret stores, never in git.
4. Per-call session JSON contains phone numbers and transcripts; do not commit it.

## Before publishing or sharing

```bash
./scripts/scan-secrets.sh .
python3 - <<'PY'
from pathlib import Path
for p in Path('.').rglob('*'):
    if p.is_file() and '.git' not in p.parts:
        s=p.read_text(errors='ignore')
        for bad in ['__SIP_PASSWORD__=real', 'sk-', 'ghp_', 'gho_', 'BEGIN PRIVATE KEY']:
            if bad in s:
                print('check', p, bad)
PY
```

The scanner checks:

- high-confidence secret prefixes (`sk-`, GitHub tokens, Slack tokens, AWS keys,
  Google API keys, JWT-like strings);
- suspicious `password=`, `secret=`, `token=`, `api_key=` assignments unless the
  value is an approved placeholder;
- personal markers used by the original deployment (local domains, account IDs,
  real phone formats, private/public IP literals outside documentation ranges).

## Allowed placeholders

`REPLACE_ME`, `REDACTED_PASSWORD`, `dummy-secret`, `test-key`, `__PLACEHOLDER__`,
`<angle-bracket-placeholder>`, `+15550100000` / `+15550100001` test numbers, and
RFC documentation IP ranges are allowed.

## Emergency if a secret was pushed

1. Revoke it at the provider first.
2. Rewrite history (`git filter-repo` or recreate the repo from a clean tree).
3. Force-push only after `./scripts/scan-secrets.sh .` returns clean.
4. Rotate any downstream credentials that may have been copied.
