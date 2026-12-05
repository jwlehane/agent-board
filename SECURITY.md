# Security Policy

## Reporting a Vulnerability
If you discover a security issue (such as token scope bypass, OAuth/PKCE flaw, or command injection in an adapter), please open a private security advisory on GitHub rather than posting exploit details in a public issue.

## Security Design Notes
- **Token storage:** `tokens.json` (`0600`) stores only SHA-256 hashes and non-secret display prefixes; raw `abt_*` tokens are never persisted on disk by the server.
- **Localhost binding:** `install.sh` binds to `127.0.0.1` by default.
- **Reverse-proxy awareness:** The `--local-admin` convenience flag only applies to direct loopback requests without `X-Forwarded-For` or `CF-Connecting-IP` headers.
- **Scoped lane isolation:** Always issue non-admin lane tokens for autonomous workers and reserve admin tokens for human operators.
