# Case study: Agent-runtime startup's monorepo

> Anonymized. The vendor builds an agent-runtime platform for desktop automation and has a venture-funded base.

## Context

This is a venture-funded startup building an agent-runtime that lets AI agents drive desktop applications. The MCP server in question is the bot-component the vendor ships to coordinate agent sessions with their cloud control plane. The repository is a public-facing monorepo containing both the agent bot and the docs-generation tooling.

The scan was triggered by Compuute's May 2026 batch run plus a follow-up after compuute-scan released L1-038 (the npx-argument-injection rule) inspired by Ox Security's published research from earlier the same month.

## Scope

- **Target:** the vendor's public monorepo at the commit on `main` as of 2026-05-22.
- **Scanner:** `compuute-scan` v0.6.2.
- **Scope:** L0 + L1, with focus on the L1-038 npx-runner pattern.
- **Files scanned:** 754.

## Raw output

| Severity | Raw findings | Post-triage confirmed |
|----------|-------------:|----------------------:|
| 🔴 Critical | 115 | 11 |
| 🟠 High | 397 | 38 |
| 🟡 Medium | 186 | 22 |
| **Total raw** | **698** | **71 (~10.2%)** |

Largest repo we have scanned. FP rate consistent with the published ~90% baseline.

## The L1-038-specific findings

The newly-published rule fired three times in this codebase. Per the published [methodology](../whitepaper/mcp-security-methodology-v1.md) the triage produced:

| Hit | Location | Verdict |
|----:|:---------|:--------|
| 1 | `libs/cuabot/src/client.ts:234` — `spawn('npx', spawnArgs, …)` where `spawnArgs` includes a value derived from an external setter call | **Not exploitable under the Ox threat model.** Dataflow review traced `currentSessionName` to `process.argv` of the local CLI (`--name`/`-n`), not to MCP input. Whoever controls it already runs code on the host, so no privilege boundary is crossed. Hardening note only: put the value after `--` and drop `shell: true` on Windows. |
| 2 | `scripts/docs-generators/generate-versioned-docs.ts:434` — `spawnSync('npx', ['tsx', tsGenScript, `--sdk=${config.name}`])` | Build-time pattern match. The `config.name` value resolves to internal constants; not attacker-reachable in the threat model. **False positive at runtime, true positive at the syntactic level.** |
| 3 | `scripts/docs-generators/runner.ts:177` — `spawnSync('npx', ['tsx', generatorPath, ...args])` | Same class as #2. Build-time scripting, not runtime surface. **False positive at runtime.** |

This 0-of-3 result is the case study we use when illustrating the difference between **pattern detection** (what the scanner does) and **exploitability assertion** (what manual triage does). All three findings are correct as pattern matches; none is exploitable under the actual threat model, and the one that looked closest needed a full dataflow trace to rule out.

A draft advisory for hit 1 was withdrawn after the dataflow review above showed the input is not reachable from MCP.

## Triage process

Same four-bucket model. Of the 698 raw findings:

- **Confirmed exploitable:** 71.
- **Confirmed pattern but compensating control:** 184 (heavy use of TypeScript type-narrowing and runtime validation libraries).
- **Demo/test code:** 167 (large test surface).
- **Scanner false positive:** 276.

The high test-surface contribution (167) is unusual; most production MCP servers have a much smaller ratio. This vendor invests in test coverage, which appears in the scanner output as "pattern matches in test files" that aren't runtime risks.

## Outcome

- The L1-038 hit was reclassified as not exploitable after dataflow review, and the draft advisory was withdrawn.
- The vendor's published reporting channel is GitHub private vulnerability reporting.

## What buyers should take away

- The L1-038 triage (0 exploitable / 3 pattern matches) is **why we don't sell scanner output as "vulnerabilities" — we sell scanner output plus triage as "audits."**
- A 698-finding raw count in a 754-file repo would be terrifying without the triage process. The 71 confirmed findings are tractable to address; the 627 noise is what we filter out for the customer.
- This is also the case study that demonstrates our **threat-intel response cadence**: Ox published the npx-injection vector on 2026-04-15; compuute-scan v0.6.1 shipped L1-038 on 2026-05-22; its first production hits were all ruled out by triage, which is the point of the triage step.

## Pricing for comparable work

The scan and triage above ran at zero cost as part of the batch validation. A vendor commissioning this depth of work on a comparable monorepo (~750 files, multiple language ecosystems) should expect $10,000–$15,000 — see [the audit pricing](https://compuute.se/pricing).

---

*Case study prepared by Compuute AB. Scanner version, raw counts, triage verdicts, and disclosure-window status are factual. Vendor identity is withheld until the disclosure window closes. For procurement-level introductions: <daniel@compuute.se>.*
