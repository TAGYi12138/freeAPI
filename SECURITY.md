# Security Policy

freeAPI is a local, single-user browser-automation tool. It is intended to
listen on localhost and to be used with accounts owned by, or authorized for,
the person operating it.

## Reporting a vulnerability

Please report suspected security vulnerabilities privately through GitHub
Security Advisories, or contact the repository owner privately. **Do not
submit a suspected vulnerability in a public issue.**

## Important handling notes

- Never commit, upload, or share `~/.freeapi/`. It may contain browser login
  state, profiles, the local token, or other credentials.
- Never enter account passwords into an untrusted freeAPI instance.
- A third-party OTP service may hold or access the TOTP master secret and
  continuously generate verification codes. Use such a service only if you
  trust it.
- Follow the terms and security requirements of every integrated provider.
