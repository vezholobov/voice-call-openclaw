# 🔐 Security Policy

## Secret Management

### ❌ NEVER commit:
- API keys or tokens
- Private SSH/TLS keys
- Database passwords
- AWS credentials or access keys
- Personal identification information (email, phone, ID numbers)
- Bearer tokens or JWT secrets
- OAuth tokens

### ✅ DO instead:
- Use environment variables (`.env` files - NOT committed)
- Use GitHub Secrets for CI/CD
- Use AWS Secrets Manager, Azure Key Vault, etc.
- Document how to configure credentials locally

## Local Setup

### 1. Install Pre-commit Hooks
```bash
pip install pre-commit
pre-commit install
```

This will automatically scan your commits before they're made.

### 2. Environment Variables
Create a `.env` file in the project root (it's in `.gitignore`):
```bash
# .env (NOT committed)
API_KEY=your_actual_key_here
DATABASE_URL=your_db_connection_string
AWS_ACCESS_KEY_ID=your_key
AWS_SECRET_ACCESS_KEY=your_secret
```

### 3. Running Manual Scans
```bash
# Scan with git-secrets
git secrets --scan

# Scan with detect-secrets
detect-secrets scan

# Scan with TruffleHog (full history)
trufflehog git file://. --json
```

## CI/CD Workflows

This repository uses automated secret scanning:

- **TruffleHog**: Scans for entropy-based secrets
- **git-secrets**: Detects AWS credentials and common patterns
- **detect-secrets**: AI-based secret detection
- **Credentials Check**: Regex patterns for common credential types
- **File Permissions**: Checks for sensitive files that shouldn't be in repo

All workflows run on:
- Push to `main` and `develop` branches
- All pull requests

## If You Accidentally Committed a Secret

1. **Immediately rotate/revoke the secret**
2. **Remove it from history**:
```bash
# Using git-filter-branch (careful!)
git filter-branch --tree-filter 'rm -f path/to/secret/file' HEAD

# Or use BFG Repo-Cleaner (easier)
bfg --delete-files secret_file.txt
```

3. **Force push** (only if you have exclusive access):
```bash
git push origin --force-with-lease
```

4. **Notify your team immediately**

## GitHub Security Features

We use GitHub's built-in security features:

- ✅ **Secret Scanning**: Automatically detects known secret patterns
- ✅ **Dependabot**: Tracks vulnerable dependencies
- ✅ **Code Scanning**: Analyzes code for security issues

Go to: **Settings → Security & analysis** to enable/configure these features.

## Questions?

If you're unsure about what can be committed, ask before pushing!

---

**Remember**: A good secret is one that's never stored in code. 🔒
