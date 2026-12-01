# Security Policy

AdLoop connects AI assistants to ad accounts and analytics data, so security reports are taken seriously, whatever their size.

## Reporting a vulnerability

Please report security problems privately, not in a public issue, discussion or pull request:

**[Report a vulnerability](https://github.com/kLOsk/adloop/security/advisories/new)** (GitHub's private reporting form for this repository)

The report is visible only to you and the maintainer. Useful things to include:

- what an attacker can do, and what they need for it (local access, a prepared prompt, a tool argument, a shared machine)
- the AdLoop version (`health_check` returns it as `adloop_version`) and how you run it
- steps to reproduce, or a short proof of concept

You will get a reply as soon as possible, usually within a few days. Once a fix is released you are credited in the release notes, unless you prefer not to be.

## Scope

- **This repository:** the self-hosted AdLoop MCP server, its command line tools and everything it writes to `~/.adloop/`.
- **AdLoop Cloud** (getadloop.com, mcp.getadloop.com): use the same form. It reaches the same maintainer.

Things that are especially worth a report: a way around the preview-and-confirm flow for changes, a way to exceed the configured budget or bid caps, access to another account's or another user's data or tokens, and secrets that end up somewhere readable.

A hardening idea that is not a vulnerability, such as a stricter default or an extra input check, is welcome as a normal issue or pull request.

## Supported versions

Fixes go into the latest release. Please update before reporting, in case the problem is already fixed:

```bash
uvx adloop@latest --version
```
