# Security Policy

## Supported Versions

Security fixes are applied to the latest code on `main` and the latest release.

| Version | Supported |
| --- | --- |
| `0.11.x` / `main` | Yes |

## Scope

This security policy covers all components shipped in this repository:

- Python client library (`nytgames`, sync `NYTGamesClient` and async `AsyncNYTGamesClient`)
- Crossword exporters (`nytgames.formats`) and file writing (`nytgames.files`)
- Command-line tool (`nytg`, the `cli` extra) and profile/cookie storage
- Local stdio MCP server (`nytg-mcp`, the `mcp` extra)
- Optional FastAPI REST API (`nytgames.api`, the `api` extra) and `examples/api/`

Vulnerabilities in The New York Times' own website, apps, or Games APIs are out
of scope here — please report those directly to The New York Times.

## Reporting a Vulnerability

**Do not open a public GitHub issue for security vulnerabilities.**

Please report vulnerabilities privately using
[GitHub Private Vulnerability Reporting](https://github.com/lukwam/nytimes-games/security/advisories/new).
If private reporting is unavailable, email the maintainer at `lukwam@gmail.com`.

When reporting, please include:

- Affected component(s) and version or commit SHA
- Reproduction steps or proof of concept
- Potential impact and any suggested remediation

**Never include your `NYT-S` cookie, other NYT cookies, or private account data
in a report.**

## Response Process

This is an unofficial, independently maintained project. You can expect an
acknowledgement within 5 days, after which we will work with you to verify the
issue, prepare a fix, and coordinate disclosure.
