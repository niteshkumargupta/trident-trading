# Security Policy

## Reporting a vulnerability

**Do not open a public issue for a security vulnerability.**

Use GitHub's private reporting: **Security → Advisories → Report a vulnerability** on this
repository. If that is unavailable, contact the maintainer directly through their GitHub
profile.

Please include: what the issue is, how to reproduce it, the impact you believe it has, and
any suggested fix. You will get an acknowledgement within 72 hours and a substantive
response within 7 days.

Please give a reasonable disclosure window before publishing. Credit will be given in the
advisory unless you prefer otherwise.

## What counts as a security issue here

Trident handles exchange API credentials and can place real orders with real money. In
addition to the usual categories, the following are treated as security issues:

- Credential leakage — keys or secrets reaching logs, exception traces, telemetry, result
  files, or cached LLM prompts.
- Any path that can place, modify or cancel an order without passing through the
  validation, margin and risk checks in `SimulatedExecution.submit` / the live equivalent.
- A bypass of the `TradingMode` kill-switch (`reduce_only`, `cancel_only`, `disabled`) or
  of the warmup gate.
- Order-reconciliation flaws that could duplicate an order — in particular anything that
  retries a submit whose outcome is `UNKNOWN` instead of resolving it by
  `client_order_id`.
- Deserialization of untrusted strategy configs, checkpoints or model artifacts leading to
  code execution.
- Prompt injection in the LLM agent layer that can reach an order-placing tool. The design
  intent is that the LLM layer emits a typed `Signal` and **can never size or place an
  order**; a break in that boundary is a vulnerability, not a bug.

## Operational guidance for users

- Use API keys with **trade permission only**. Never enable withdrawal.
- IP-allowlist your keys wherever the exchange supports it.
- Keep credentials in environment variables or a secret manager. Never in a config file in
  the repo. `.gitignore` covers the obvious cases; it is not a substitute for care.
- Run live trading under a dedicated sub-account with a bounded balance.
- Set the circuit breakers (daily loss limit, drawdown kill-switch, error-rate breaker)
  before you set the strategy parameters.
- Prefer `paper` and `shadow` mode until fill divergence is within your tolerance.

## Supported versions

Pre-1.0: only the latest release receives fixes.
