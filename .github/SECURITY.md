# Security Policy

## Supported versions

Security fixes are applied on `main` for the latest published revision of Chronicum.

## Reporting a vulnerability

Please **do not** open a public GitHub issue for security problems.

Email the maintainer privately (see GitHub profile of [@Ixollozi](https://github.com/Ixollozi)) with:

- affected component (API / web / MCP / sync / tray)
- steps to reproduce
- impact assessment (data exposure, auth bypass, RCE, etc.)

You should receive an acknowledgement within a few days.

## Safe defaults for public forks

- Never commit `.env`, tokens, cookies, or database files
- Rotate any key that ever appeared in a screenshot, log, or chat
- Prefer Personal API Tokens (`chr_...`) over long-lived admin `WEB_API_TOKEN` when Google OAuth is enabled
- Keep `ALLOW_PLACEHOLDER_SECRETS=false` outside local development
