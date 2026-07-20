#!/bin/sh
set -eu
ROOT=${1:-.}
python3 - "$ROOT" <<'PY'
import ipaddress, re, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
exclude_dirs = {'.git','node_modules','dist','__pycache__','.venv','venv'}
text_suffixes = {'.ts','.js','.mjs','.json','.md','.py','.sh','.yml','.yaml','.conf','.txt','.service','.env','.example','.gitignore','.dockerignore',''}
secret_patterns = [
    re.compile(r'sk-[A-Za-z0-9_-]{20,}'),
    re.compile(r'gh[pousr]_[A-Za-z0-9_]{20,}'),
    re.compile(r'xox[abprs]-[A-Za-z0-9-]{10,}'),
    re.compile(r'AKIA[0-9A-Z]{16}'),
    re.compile(r'AIza[0-9A-Za-z_-]{35}'),
    re.compile(r'eyJ[A-Za-z0-9_=-]{20,}\.[A-Za-z0-9_=-]{20,}\.[A-Za-z0-9_=-]{20,}'),
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
]
assignment = re.compile(r'(?i)\b(password|passwd|secret|token|api[_-]?key|auth[_-]?token)\b\s*[:=]\s*["\']?([^"\'\s,#;]+)')
# Russian-style live phone numbers. The repo uses +15550100000/+15550100001 only.
phone_ru = re.compile(r'(?<!\d)(?:\+?7|8)\d{10}(?!\d)')
# Private/public literal IPv4 addresses are not allowed except loopback/any/RFC docs.
ipv4 = re.compile(r'(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])')
# Generic personal-domain/email/account markers. Keep this list generic; do not embed real deployment identifiers here.
blocked_generic = [
    re.compile(r'(?i)@[A-Za-z0-9_.-]*personal[A-Za-z0-9_.-]*\.'),
    re.compile(r'(?i)account[_ -]?id\s*[:=]\s*\d{4,}'),
]
allowed_values = {
    'REPLACE_ME','REDACTED_PASSWORD','__SIP_PASSWORD__','__AMI_SECRET__',
    '__LOCAL_TEST_EXTENSION_PASSWORD__','dummy-secret','test-key','str','api_key',
    'args.openai_api_key','self.config.asteriskAmiSecret!','this.config.asteriskAmiSecret!',
}
allowed_phones = {'+15550100000','+15550100001','15550100000','15550100001'}
allowed_ips = {'0.0.0.0','127.0.0.1','255.255.255.255','1.1.1.1','9.9.9.9'}
identifier_value = re.compile(r'^[A-Za-z_][A-Za-z0-9_.!]*$')

def is_allowed_ip(s: str) -> bool:
    if s in allowed_ips:
        return True
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return True
    # RFC documentation networks are allowed in examples.
    return ip in ipaddress.ip_network('192.0.2.0/24') or ip in ipaddress.ip_network('198.51.100.0/24') or ip in ipaddress.ip_network('203.0.113.0/24')

def is_placeholder(value: str) -> bool:
    v=value.strip().strip('"\'`')
    if not v:
        return True
    if v in allowed_values:
        return True
    if v.startswith('__') and v.endswith('__'):
        return True
    if v.startswith('<') and v.endswith('>'):
        return True
    if v.upper().startswith('REDACTED') or v.startswith('...') or v.startswith('***'):
        return True
    if identifier_value.match(v):
        # Code variable/reference, not a literal secret. High-confidence token
        # prefixes above still catch real values before this branch.
        return True
    # Function calls and method chains like `clean_optional_text(os.getenv(...))`
    # are reading code, not embedding a literal secret. The high-confidence
    # secret patterns above (sk-..., eyJ..., BEGIN PRIVATE KEY, ...) still match
    # real credentials anywhere in the value, so this branch only suppresses
    # code-shaped references at the assignment site.
    if re.search(r'[A-Za-z_][A-Za-z0-9_]*\(', v):
        return True
    if v.startswith('{') or v.startswith('['):
        return True
    return False

hits=[]
for path in root.rglob('*'):
    if not path.is_file():
        continue
    rel = path.relative_to(root)
    if any(part in exclude_dirs for part in rel.parts):
        continue
    if path.suffix not in text_suffixes and not path.name.endswith('.env.example'):
        continue
    try:
        text = path.read_text(encoding='utf-8', errors='ignore')
    except Exception:
        continue
    for pat in blocked_generic:
        for m in pat.finditer(text):
            hits.append((str(rel), f'generic personal marker: {m.group(0)[:32]}'))
    for pat in secret_patterns:
        for m in pat.finditer(text):
            hits.append((str(rel), f'secret pattern: {m.group(0)[:12]}…'))
    for i,line in enumerate(text.splitlines(),1):
        for m in assignment.finditer(line):
            val=m.group(2)
            if not is_placeholder(val):
                hits.append((f'{rel}:{i}', f'suspicious {m.group(1)} assignment: {val[:32]}'))
    for m in phone_ru.finditer(text):
        raw=m.group(0)
        if raw not in allowed_phones:
            hits.append((str(rel), f'possible personal RU phone: {raw}'))
    for m in ipv4.finditer(text):
        ip=m.group(0)
        if not is_allowed_ip(ip):
            hits.append((str(rel), f'non-placeholder IP address: {ip}'))

if hits:
    print('SECRET/PII SCAN FAILED')
    for f,msg in hits:
        print(f'{f}: {msg}')
    sys.exit(1)
print(f'SECRET/PII SCAN PASSED: {root}')
PY
