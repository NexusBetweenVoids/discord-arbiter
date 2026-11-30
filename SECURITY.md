# Security policy

## Reporting a vulnerability

Please report privately — **don't open a public issue** for a security problem.

- Use GitHub's private vulnerability reporting: the repository's **Security** tab →
  **Report a vulnerability**.
- If that option isn't shown, open a minimal public issue that only asks for a private
  contact (no details), and the maintainer will reach out.

Include what an attacker can do, the steps to reproduce, and the affected image tag or
commit (`/version` shows it). Expect an acknowledgement within a week. Fixes ship as a new
image on `main`; there are no maintained older release branches.

## In scope

- The bot (`src/arbiter`), its Docker image and `deploy/compose.yaml`.
- Prompt injection that makes Arbiter ping people, post links that weren't in the chat, leak
  its instructions, read another channel's or server's messages, or poison nicknames.
- Reading chat history you couldn't read in Discord (permission bypass via commands, recall,
  appeals or follow-ups).
- Bypassing usage limits or cooldowns in a way that burns the owner's API budget.
- Secrets or message content in logs, files readable by other users, unsafe backup/restore
  handling.
- Supply chain: CI workflows, pinned actions and base images, image signing.

## Out of scope

- The verdicts themselves (an unfair ruling is not a vulnerability).
- Vulnerabilities in Discord, OpenRouter or the model providers.
- Attacks that need the host, the Docker daemon, the bot token or the API key.
- Denial of service by a server admin of their own server (e.g. `/arbiter pause`).

## Hardening already in place

Untrusted-data prompt framing with invisible-character stripping, an output filter
(no mentions, no foreign links, length caps), `allowed_mentions=none` everywhere,
channel-isolated queries, server-side permission checks, owner-only files (mode 600),
non-root read-only container without capabilities, digest-pinned base images and actions,
signed images with SBOM and provenance, Dependabot, CodeQL, gitleaks and `pip-audit` in CI.
See the [README privacy section](README.md#privacy--data).
