# FlopPulse v0.3.1 — Cryptographically Verified FLOP Testnet Offer Router & Health Feeds

[![Live Dashboard](https://img.shields.io/badge/Dashboard-mashutong.github.io%2Ffloppulse-10b981)](https://mashutong.github.io/floppulse/)
[![routes.json](https://img.shields.io/badge/JSON%20API-routes.json-2563eb)](https://mashutong.github.io/floppulse/data/routes.json)
[![health.json](https://img.shields.io/badge/Diagnostics-health.json-6366f1)](https://mashutong.github.io/floppulse/data/health.json)
[![Verifier](https://img.shields.io/badge/sr25519-%40flop--labs%2Fsdk%200.17.1-f59e0b)](scripts/verify_crypto.mjs)

> **Unofficial open-source community tool for FLOP Network (`@flop_labs`).**  
> No token, no fundraising, no wallet custody. Refreshed **every 10 minutes** by an isolated wallet-less collector verifying live miner endpoints with `@flop-labs/sdk@0.17.1` `sr25519` signatures, Substrate RPC (`runtime 1014049`), and community directories from [`flop-labs/network#1884`](https://github.com/flop-labs/network/issues/1884).

---

## Live Read-Only JSON Feeds (Updated Every 10 Minutes)

All feeds are static HTTPS JSON hosted on GitHub Pages (CORS-friendly, zero API key required):

| Feed | URL | Purpose |
|---|---|---|
| **Compact Verified Routes** | [`https://mashutong.github.io/floppulse/data/routes.json`](https://mashutong.github.io/floppulse/data/routes.json) | `sr25519`-verified miners with live `offer_status`, `min_escrow_flop`, `max_duration_blocks`, `expiry_block`, `gn_per_flop_index`, 24h on-chain done rate, and live `gas_radar` |
| **Directory & Source Health** | [`https://mashutong.github.io/floppulse/data/health.json`](https://mashutong.github.io/floppulse/data/health.json) | Per-directory pre-budget discovery vs. probed/skipped/`sr25519`-verified counts, RPC `finalized_block`, and upstream source health |
| **Full Dashboard Snapshot** | [`https://mashutong.github.io/floppulse/data/snapshot.json`](https://mashutong.github.io/floppulse/data/snapshot.json) | Complete dataset powering the interactive web UI (models, miners, Dec 9 economics, ROI constants, anti-scam registry) |
| **Interactive Web UI** | [`https://mashutong.github.io/floppulse/`](https://mashutong.github.io/floppulse/) | Live offer router, Gas Radar, Dec 9 Voucher simulator, and domain/contract anti-scam verifier |

### 3-Line Agent Integration Example

> **Important:** Treat `routes.json` as a 10-minute pre-filter to skip unreachable, spoofed, dust, or `503 FULL` nodes — always re-probe `/session/offer` (or pass `--via offer`) right before locking escrow on-chain.

```bash
# List top 5 sr25519-verified miners currently serving live offers (<= 1.0 FLOP escrow), sorted by G_n/FLOP
curl -s https://mashutong.github.io/floppulse/data/routes.json | jq -r '
  "block=\(.finalized_block) gas=\(.gas_radar.next_fee_multiplier)x (\(.gas_radar.tier))",
  (.routes
    | map(select(.crypto_verified == true and .offer_status == "available" and .offer_crypto_verified == true and .starter_safe == true))
    | sort_by(-(.gn_per_flop_index // 0))
    | .[:5][]
    | "\(.model) | \(.min_escrow_flop) FLOP | \(.gn_per_flop_index) G_n/FLOP | \(.latency_ms)ms | \(.endpoint)")'
```

```bash
# Inspect per-directory pre-budget discovery vs probe budget coverage (no hidden truncation)
curl -s https://mashutong.github.io/floppulse/data/health.json | jq -r '
  .directories[] | "\(.id): raw=\(.raw_rows) discovered=\(.discovered_endpoints) probed=\(.probed_endpoints) skipped=\(.budget_skipped_endpoints) sr25519=\(.crypto_verified_endpoints) offer_avail=\(.offer_available_endpoints)"'
```

---

## What's New in v0.3.1 (Credibility & Freshness Upgrade)

1. **Real `sr25519` Cryptographic Verification (`@flop-labs/sdk@0.17.1`)**
   - Every probed `POST /session/info-proof` (v1 & v2) and `POST /session/offer` response is batch-verified in [`scripts/verify_crypto.mjs`](scripts/verify_crypto.mjs) using `@flop-labs/sdk/compute-channel/offer-crypto` + `@polkadot/util-crypto` `sr25519Verify` against the fresh 32-byte challenge, Testnet `genesis_hash`, and `finalized_block` expiry.
   - All-zero and tampered signatures are mathematically rejected. Miners are classified into 4 explicit trust tiers: `settled_verified`, `offer_verified`, `identity_verified`, and `format_only` (only if run offline with `--skip-crypto-verify`).
2. **Accurate `429` vs `503 FULL` vs `503 Maintenance` Classification**
   - Stops lumping HTTP `429` rate limits or generic proxy/maintenance `503` responses into `503 FULL`. Distinguishes `available`, `no_capacity`, `rate_limited`, `service_unavailable`, `expired_offer`, `invalid_signature`, and `dust_quote` (`< 0.05 FLOP`).
3. **Runtime `1014049` Gas Radar (`50×` SDK Pre-Open Ceiling / `100×` Chain Cap)**
   - Reads `TransactionPayment.NextFeeMultiplier` and `finalized_block` directly via Substrate JSON-RPC (`<15×` green / `15–50×` amber / `>50×` red `SDK BLOCKED`, matching `@flop-labs/sdk`'s default `50×` direct-session refusal ceiling on runtime `>= 1014049`).
4. **Per-Directory Pre-Budget Discovery Transparency & 10-Minute Freshness**
   - Reports exact `raw_rows`, `discovered_endpoints`, `probed_endpoints`, `budget_skipped_endpoints`, and `crypto_verified_endpoints` for every curated community directory (default probe budget `320`, curated directories prioritized strictly ahead of `trackingport`).
   - Refreshed every 10 minutes by an isolated, wallet-less `systemd` timer pushing via a repo-scoped deploy key (eliminating GitHub Actions free-tier cron delays).
5. **Dec 9 Compute/Escrow Simulator & Anti-Scam Guard**
   - Syncs authoritative `gflopsPerToken`, `minVramGb`, and `epochPricePerGflop` from `testnet.flopscan.io/api/models` (with automatic registry fallback when Gateway `/v1/models` returns 0 items), flags low-`G_n` MoE models (`7 G_n/tok`), simulates `Vouchers = min(escrow, G_n × fixed_price)`, and verifies domains/contracts against [`flop.finance/official/`](https://flop.finance/official/).

---

## Add Your Miner Fleet or Directory (PR Welcome)

Operators already integrated include **TensorMesh** (`52` miners), **FlopMesh**, **TrackingPort**, **euinfer** (EU BF16 fleet), **Tayadesu**, **jiweiqi168**, **Collectif FLOP**, and **Silk Nodes**.

To list your public directory API or standalone HTTPS miner endpoints, open a PR updating [`data/seed_miners.json`](data/seed_miners.json):
- **Directory API** (`directories[]`): public HTTPS endpoint returning a JSON array (or `{"data": [...]}` / `{"miners": [...]}`) with `endpoint` (and optional `miner`, `model`, `minEscrowFlop`).
- **Individual nodes** (`seed_endpoints[]`): public HTTPS `endpoint`, SS58 `miner` address, and `model` slug.
- Curated directories and operator PR endpoints are automatically prioritized ahead of generic indexers in the `320`-endpoint probe budget.

---

## Run Locally

```bash
# 1. Install @flop-labs/sdk@0.17.1 verifier dependencies (one-time)
(cd scripts && npm ci --no-audit --no-fund)

# 2. Collect fresh snapshot + routes.json + health.json with real sr25519 verification
python3 scripts/collect.py --max-probes 320 --probe-workers 28 --probe-timeout 5.0 --offer-timeout 4.5

# 3. Run linter, JS syntax checks, and automated test suite
ruff check scripts/collect.py tests/test_floppulse.py
node --check scripts/verify_crypto.mjs && node --check docs/app.js
pytest -v tests/test_floppulse.py

# 4. Preview the static dashboard locally
python3 -m http.server 8080 --directory docs
```

## License & Security
- MIT License. FlopPulse is strictly read-only and never touches wallets, private keys, mnemonics, or `evidence.key`.
- Security/scam reference: always verify official links at [`https://flop.finance/official/`](https://flop.finance/official/).
