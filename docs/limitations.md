# Limitations

## Scope of the evidence

- **No clinical validation.** Nothing this system produces has been validated with patients or clinicians.
  Computational experiments are engineering estimates under stated assumptions.
- **Quote verification is narrow.** A `verified_source` finding means that its quote occurs verbatim in the
  cited abstract or record. It does not mean the claim follows from the quote, that the quote was not
  selectively truncated, or that the source is credible. See the known gaps in [evaluation](evaluation.md).
- **Model agreement is not evidence.** Cross-model review catches some interpretation errors. Two models
  can still agree on something false.
- **Abstract-level retrieval.** Evidence comes from abstracts and structured records, not full texts.

## Engineering

- **Provider coupling.** The adapters wrap the `claude` and `codex` CLIs and their JSON output formats.
  A change in a CLI's flags or output needs an adapter update. Live tests detect this but do not run in CI.
- **Token accounting is estimated.** Input size is estimated from characters. Provider-side context
  (CLI system prompts, auto-loaded instruction files) is not measured, and Codex token usage is not parsed.
- **Single host.** SQLite plus a file lock gives one scheduler per database. There is no distributed queue.
- **Sandbox portability.** The jail needs Linux with unprivileged user namespaces. On other systems
  computational experiments do not run (fail closed). The rest of the system works.
- **Workflow typing.** mypy relaxes some error codes in `workflows/` (rows from queries that guarantee
  existence, JSON-shaped dicts). The infrastructure modules are checked with the full set.
- **Domain coupling.** Prompts, scoring weights and the competition workflow were written for one
  student design competition. They are configuration and prompt text rather than framework code, but
  reuse in another domain requires editing them.
- **Gmail.** The real Gmail transport has never run. Outreach has been exercised only with the dry-run and
  mock transports.
- **Unattended operation.** Exercised only in bounded runs of up to about 8 hours. A laptop or WSL host
  stops when the machine sleeps; recovery after restart is automatic.

## This public edition

- It contains the software, synthetic demo data and evaluations. The private research outputs (needs,
  concepts, dossiers, experiments, reviews) are not published.
- Git history starts at this edition; the development history of the private repository is not included.
- No open-source license has been selected yet; see the README.
