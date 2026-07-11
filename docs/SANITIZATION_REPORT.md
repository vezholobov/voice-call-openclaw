# Sanitization report

Date: 2026-07-11
Repository: `voice-call-openclaw`
Visibility target: private GitHub repository

## What was sanitized

- All live phone numbers, account identifiers, personal names, domains, LAN/WAN IPs, provider passwords, API keys, callback URLs and runtime session files were excluded or replaced with placeholders.
- The local git history was recreated from the sanitized working tree before the first push, so the remote repository has a single clean root commit.
- Build outputs, virtual environments, node modules, local env files, plugin tarballs, certificates, packet captures and logs are ignored.

## Checks run before push

```text
./scripts/scan-secrets.sh .                         PASS
cd plugin && npm test                               PASS, 6/6 tests
cd bridge && python test_audiosocket_bridge.py -v   PASS, 6/6 tests
cd asterisk && docker compose config -q             PASS
git diff --check                                    PASS
```

## Second scan after push

```text
./scripts/scan-secrets.sh .                         PASS
remote repository visibility                        PRIVATE
remote default branch                               main
remote tracked file count                           43 at first push
```

Notes:
- The repository intentionally contains secret-detection regexes such as token-prefix patterns inside `scripts/scan-secrets.sh`; those are scanner rules, not secrets.
- Placeholder values use `__PLACEHOLDER__`, `REPLACE_ME`, `dummy-secret`, reserved documentation phone numbers and RFC documentation IP ranges.
- Real deployment overrides must stay outside git.
