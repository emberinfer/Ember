# Changelog

## 0.10.8 — 2026-12-04

- The v17 state-load allowlist now accepts version 17. v0.10.7 activated 16→17 cleanly on the scratch chain, but the first restart of a v17 node exited with "unsupported state version" — the allowlist in `LoadStateWithUpgrade` stopped at 16 (same defect class as the v15 fix). A v17 validator that cannot restart is a release-blocking defect; v0.10.7 was never rolled to production and is superseded by this release. Regression test loads a persisted v17 state through `LoadState` and `OpenApplication` (the validator restart path) and keeps rejecting v18.

## 0.10.7 — 2026-12-04

- The chain gains a governor-only `set_audit_policy` command (AppVersion 17), so a model published without a numeric audit policy can be backfilled after the fact. The signed genesis bytes are never rewritten — the policy lives as a separate model field and is read as the effective policy by workers and auditors. A model published without a policy (gemma-4-31B) previously failed every sampled audit at the metric check; the backfilled policy (union-interval-v1, layers 0/29/59, one observe band) lets sampled orders settle instead of ending in terminal service failure. Republication remains blocked by the same-weights dedup.
- The auditor's local token count now matches the executor's server: llama.cpp tokenizes with no BOS, so a llama.cpp profile counts without special tokens, while vLLM and transformers profiles keep the default. The gemma audit previously failed the token-count check by exactly one (BOS off-by-one).
- A transformers auditor replaying a logprobs-only executor (llama.cpp / vLLM) hooks no layers and emits logprob top-k pairs (logprob = logit minus logsumexp over the full vocabulary), so its Steps match the executor's logprobs evidence instead of failing the layer-mismatch and score-kind checks. A transformers executor keeps the policy layers and raw-logit evidence.

## 0.10.6 — 2026-12-04

- The llama.cpp engine tokenizes through llama.cpp's real `/tokenize` API (`{"content": ...}` returning `{"tokens": [...]}`). The inherited vLLM-shaped call (`{"prompt": ...}` expecting a `"count"` field) returned an empty list on every stock llama-server, so priced tokenization failed and no llama.cpp node could serve a quoted order. The vLLM adapter is unchanged.
- The llama.cpp engine pins its tokenizer artifacts from the model file's parent directory, so a GGUF model file now yields a tokenizer version instead of failing closed; the auditor's `engine.tokenizer` loads from the same directory.
- The gateway supervisor logs every JOIN routing decision (`JOIN route profile=... asserted=... default=...`), so an agent that sends no profile assertion — silently routed to the default profile and rejected with a genesis/manifest mismatch — is visible in the supervisor log instead of only in the node's retries.

## 0.10.5 — 2026-11-26

- Node tunnel reconnects back off exponentially with jitter (1 second initial ceiling, doubling, capped at 60 seconds) instead of retrying on a fixed half-second loop. A permanently unreachable gateway endpoint no longer floods the node log: repeat disconnects within a minute are suppressed and counted, the backoff resets only after 60 continuous seconds in READY, and JOIN READY reports the failed attempts since the previous READY.
- Tunnel lifecycle log lines (TUNNEL, JOIN READY, HEARTBEAT, MULTIHOME) now start with a local ISO-8601 timestamp, so client and gateway logs can be aligned when diagnosing connection problems.

## 0.10.4 — 2026-11-26

- Newly published profiles default to 80% executor, 15% auditor, and 5% consumer rebate pricing and include the v2 replay audit-compensation table. Sampled orders on these profiles split fees and escrow audit compensation.
- `ember-node join --stake-target <n>` or `EMBER_STAKE_TARGET` tops up stake through the chain stake action. The website and packaged Quickstart explain how to join a profile published by another operator and document the trust-policy file format.
- `ember-node configure` exits with status 2 without writing a configuration when the local weights do not belong to the selected profile.
- Every registration retry explains the failure in plain language. For example, operators with a missing account are prompted to claim from the faucet first.
- Publication failures show the chain's rejection reason on the headline line. The pending marker is kept only while the outcome is unknown.
- Trust checks treat null endorsement entries as empty.
- The packaged Quickstart uses the release's own version in the signature-verification example.
- Running `ember-node` with no arguments prints top-level help and exits with status 0. Unknown subcommands print help and a diagnostic and exit with status 2.

## 0.10.3 — 2026-11-25

- The gateway supervisor passes pre-bound HTTP and tunnel listeners to workers, eliminating the port allocation race during startup.
- Node readiness stays healthy while any configured gateway tunnel has completed JOIN and remains connected.
- The quickstart covers paid consumer requests, Python virtual environment prerequisites, gateway selection, and role registration opt-outs. Release verification, upgrade, and protocol references reflect the published network and artifacts.

## 0.10.2 — 2026-11-25

- The gateway supervisor can start serving newly published profiles whose signed sample layers match their verified model manifests.
- Sampled audits of profiles with shapes other than the bundled 1.5B model can replay, reach a verdict, and settle. The execution and audit engines use the sample layers from the signed policy.
- The supervisor catalog shows the latest worker startup or exit failure.
- Generated validator configurations use unquoted state-sync chunk fetcher counts that the parser accepts. Existing quoted counts remain supported.
- `ember-node configure` can use the website's `network.json` directly and skips public gateway entries without membership metadata.
- `ember-node profile verify --conformance` works again for bundled legacy profiles using their exact-ID replay comparator and signed tolerance.
- The publishing guide includes a copyable CPU policy example, weight uniqueness rules, and the chain CLI requirement. The release also bundles the bootstrap and validator membership guides.

## 0.10.1 — 2026-11-25

- Allow snapshot production to exclude historical archive data with `[snapshots] include_archive`, enabling state-sync bootstrap on the live chain when its archive exceeds the snapshot package limit.
- Restored nodes accumulate archive data starting from their sync height.

## 0.10.0 — 2026-11-25

- Distribute signed profile artifacts from the chain and bind JOIN assertions to the selected profile.
- Add the gateway supervisor, dynamic gateway directories, and a same-origin website directory.
- Bootstrap the ledger with ABCI snapshots and CometBFT state sync.
- Publish profiles with one `ember-node profile publish` command.
- Document and package the CUDA installation path and preflight checks for virtual environments.
- Separate ledger synchronization and governance in the operator guides, and synchronize the website guidance.
- Fix page placeholders in public installation and onboarding instructions.

## 0.7.0

Release snapshot source: `1e6ecfc` (the release commit
adds version metadata to this snapshot; its exact SHA is recorded in the build).
AppVersion 13 activated on `ember-testnet-1` at height **129067**.

- Consensus parameter mechanism: Version >= 13 attaches Block parameters to each
  block; max_bytes increases from 4194304 to 8388608, while max_gas stays 10000000.
- Protocol execution-role exit: `request_exec_exit` takes effect after 1000 blocks,
  gateways filter the on-chain exit set, and clients provide `request-exec-exit`.
- MoE receipt chunking and incremental submission: manifest + 1MiB chunks +
  finalize, spool excluded from consensus state, block-history reconstruction,
  stage gRPC limit 320MiB, and Tier-1 compact transport v2 with signatures still
  over the v1 logical receipt.
- Context-window admission: gateways jointly check input + max_tokens against
  profile ContextLimit, errors include numeric limits, and pricing/quote expose
  context_limit_tokens. Includes the LONG35 HTTP 400 adapter production patch;
  the 35B service window at release was 46080 tokens.

Original assets: Linux amd64/arm64 archives, Engine SPI kit, `SHA256SUMS` and
`release-signing.pub`. See [release signing](docs/SIGNING.md) for verification.

## 0.6.0

Release snapshot source: `b8b3128`. The release sequence below
retains older version labels as historical records; do not infer current status
from their numerically larger version strings.

Original assets: Linux amd64 and arm64 archives, Engine SPI kit, `SHA256SUMS`
and `release-signing.pub`. See [release signing](docs/SIGNING.md) for verification.

## Network snapshot — 2026-11-18

At this snapshot, `ember-testnet-1` had five Ledger nodes and a genesis dated 2026-11-14. AppVersion 13 had activated at height 129067 through the coordinated upgrade ladder. The source base constant was 11.

The catalog included unified 1.5B and 35B profiles and serving OLMoE layer +
expert sharding. Kimi was published but not deployed. AppVersion 12 corrected its
compute derivation to 208,736,282,112 FLOPs/token (correction count 0 to 1).
AppVersion 10 supplies default execution/audit registration availability and
bounded whole-model adjudication; AppVersion 11 supplies token-price overrides.
This snapshot describes chain state, not a claim that every mechanism first
shipped in v0.7.0. See [pricing](https://github.com/emberinfer/Ember/blob/master/docs/PRICING.md) and [upgrades](docs/UPGRADE.md).

## Historical 0.22.0 - 2026-11-11

- Launch the public testnet with the externally proven rc.3 code, final version
  labels, signed reproducible Linux archives and refreshed network parameters.
- Publish the live public onboarding path: verify, install, self-fund, stake,
  register, serve, then exit and recover stake.
- Retain the established release signing key and document experimental security, valueless test credit and CPU serving limits.

## Historical 0.22.0-rc.3 - 2026-11-11

- Support public-address TLS termination with HTTP/2 ALPN and verified backend
  TLS for the seed relay. Preserve standard gRPC hostname verification when
  the backend certificate covers private addresses.
- Supersede the rc.2 seed fingerprint with the public relay certificate pin.

## Historical 0.22.0-rc.2 - 2026-11-11

- Publish public relay access and signed network parameters for the joinability
  candidate, with isolated seed/RPC/gateway/faucet ports.
- Preserve faucet account and client-source limits behind an explicitly trusted
  proxy; external callers cannot override the relay-observed source address.
- Document cold operator model download, Python prerequisites and public releases.

## Historical 0.21.0-rc.1 - 2026-11-09

- Added a public-material-only multi-operator genesis ceremony and independent
  operator verification commands.
- Added a persistent-rate-limit faucet for valueless test Spark and
  expanded validator, hardware, signing, audit, and hard-fork guidance.

## Historical 0.20.0 - 2026-11-09

- Added CometBFT-backed Spark settlement, public seed discovery, outbound NAT
  serving, signed scheduler channels, unpredictable post-commit audit assignment,
  precise stage attribution and abuse controls.
- Added reproducible Linux amd64/arm64 release archives, signatures, role
  installers, health/metrics endpoints, operations drills and alert rules.
- Added the standalone Engine SPI conformance kit and public-repository operator
  documentation. This note describes the historical release preparation state.

These historical entries do not describe the current chain or release.

## Historical 0.22.0-rc.1

- Resolve replay routes from finalized stake-backed registrations and authenticated
  node tunnels; independent auditors retain custody of their signing keys.
- Distributable builds include the checksum signature and signing public key.
  Single-architecture verification tolerates archives that were not downloaded.
