#!/usr/bin/env python3
"""Offline, read-only Fork PR validator for FlopPulse data/seed_miners.json submissions.

Security posture:
- ZERO network calls (no SSRF against CI runner or DNS probing of untrusted URLs).
- ZERO secrets or GitHub write permissions; writes a structured Markdown audit summary.
- Rejects mutations to testnet_genesis_hash, anti_scam, or existing directory entries.
- Enforces HTTPS, public hostname/IP literals, policy.json port allowlist, and SS58 syntax.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import collect

MAX_ADDED_SEED_ENDPOINTS_PER_PR = 25
ALLOWED_DIRECTORY_KINDS = {"miners_api", "session_offers_api", "trackingport_api"}


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"Non-RFC-8259 JSON constant forbidden: {token!r}")


def _load_strict_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)


def validate_seed_registry(
    head_data: Any,
    *,
    policy: dict[str, Any],
    base_data: Any | None = None,
) -> dict[str, Any]:
    """Validate seed_miners.json offline and return structured audit result."""
    errors: list[str] = []
    warnings: list[str] = []
    added_endpoints: list[dict[str, Any]] = []
    added_directories: list[dict[str, Any]] = []

    if not isinstance(head_data, dict):
        return {
            "ok": False,
            "errors": ["Root JSON value must be an object."],
            "warnings": [],
            "added_endpoints": [],
            "added_directories": [],
        }

    safety = policy.get("routing_safety") if isinstance(policy.get("routing_safety"), dict) else {}
    port_allowlist = (
        safety.get("non_443_port_allowlist")
        if isinstance(safety.get("non_443_port_allowlist"), list)
        else []
    )

    # 1. Protected immutable fields check against base branch
    if isinstance(base_data, dict):
        if head_data.get("testnet_genesis_hash") != base_data.get("testnet_genesis_hash"):
            errors.append("Forbidden edit: `testnet_genesis_hash` cannot be modified in community PRs.")
        if head_data.get("anti_scam") != base_data.get("anti_scam"):
            errors.append("Forbidden edit: `anti_scam` advisories/scam lists require direct maintainer commit.")

        base_dirs = {
            str(d.get("id")): d
            for d in (base_data.get("directories") or [])
            if isinstance(d, dict) and d.get("id")
        }
        head_dirs = {
            str(d.get("id")): d
            for d in (head_data.get("directories") or [])
            if isinstance(d, dict) and d.get("id")
        }
        for dir_id, orig in base_dirs.items():
            if dir_id not in head_dirs:
                errors.append(f"Forbidden deletion: existing directory `{dir_id}` cannot be removed in community PRs.")
            elif head_dirs[dir_id] != orig:
                errors.append(f"Forbidden edit: existing directory `{dir_id}` was modified; only net-new entries allowed.")

        for dir_id, new_dir in head_dirs.items():
            if dir_id not in base_dirs:
                added_directories.append(new_dir)
                warnings.append(
                    f"New directory `{dir_id}` added — maintainer MUST manually inspect upstream schema & SSRF safety before merge."
                )

        base_eps = {
            str(s.get("endpoint") or "").strip().rstrip("/").lower()
            for s in (base_data.get("seed_endpoints") or [])
            if isinstance(s, dict)
        }
        for s in head_data.get("seed_endpoints") or []:
            if isinstance(s, dict):
                norm_ep = str(s.get("endpoint") or "").strip().rstrip("/").lower()
                if norm_ep and norm_ep not in base_eps:
                    added_endpoints.append(s)
        if len(added_endpoints) > MAX_ADDED_SEED_ENDPOINTS_PER_PR:
            errors.append(
                f"Too many added seed_endpoints ({len(added_endpoints)} > max {MAX_ADDED_SEED_ENDPOINTS_PER_PR} per PR)."
            )

    # 2. Validate testnet_genesis_hash format
    genesis = collect._clean_hex(head_data.get("testnet_genesis_hash"))
    if len(genesis) != 64:
        errors.append("`testnet_genesis_hash` must be a 64-char hex string.")

    # 3. Validate directories
    directories = head_data.get("directories")
    if not isinstance(directories, list):
        errors.append("`directories` must be a list.")
    else:
        seen_dir_ids: set[str] = set()
        for idx, d in enumerate(directories):
            if not isinstance(d, dict):
                errors.append(f"directories[{idx}] must be an object.")
                continue
            did = str(d.get("id") or "").strip()
            if not did or not did.replace("-", "").replace("_", "").isalnum():
                errors.append(f"directories[{idx}].id invalid: {did!r}")
            elif did in seen_dir_ids:
                errors.append(f"Duplicate directory id: {did!r}")
            seen_dir_ids.add(did)

            kind = str(d.get("kind") or "")
            if kind not in ALLOWED_DIRECTORY_KINDS:
                errors.append(f"directories[{idx}].kind `{kind}` not in {sorted(ALLOWED_DIRECTORY_KINDS)}")

            url = d.get("url")
            # Directory APIs must be public HTTPS on port 443
            norm_url = collect.normalize_public_https_endpoint(url, port_allowlist=[])
            if not norm_url:
                errors.append(f"directories[{idx}].url rejected (must be public HTTPS port 443): {url!r}")

    # 4. Validate seed_endpoints
    seeds = head_data.get("seed_endpoints")
    if not isinstance(seeds, list):
        errors.append("`seed_endpoints` must be a list.")
    else:
        seen_eps: set[str] = set()
        for idx, s in enumerate(seeds):
            if not isinstance(s, dict):
                errors.append(f"seed_endpoints[{idx}] must be an object.")
                continue
            raw_ep = s.get("endpoint")
            norm_ep = collect.normalize_public_https_endpoint(raw_ep, port_allowlist=port_allowlist)
            if not norm_ep:
                errors.append(
                    f"seed_endpoints[{idx}].endpoint rejected by HTTPS/SSRF/port policy: {raw_ep!r}"
                )
            else:
                if norm_ep in seen_eps:
                    errors.append(f"Duplicate endpoint in seed_endpoints: {norm_ep}")
                seen_eps.add(norm_ep)

            miner_addr = s.get("miner")
            if miner_addr is not None and str(miner_addr).strip() != "":
                if not isinstance(miner_addr, str) or not collect.SS58_RE.match(miner_addr.strip()):
                    errors.append(f"seed_endpoints[{idx}].miner invalid SS58 format: {miner_addr!r}")

            model = s.get("model")
            if model is not None and (not isinstance(model, str) or len(model.strip()) > 120):
                errors.append(f"seed_endpoints[{idx}].model invalid: {model!r}")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "total_directories": len(directories) if isinstance(directories, list) else 0,
        "total_seed_endpoints": len(seeds) if isinstance(seeds, list) else 0,
        "added_endpoints": added_endpoints,
        "added_directories": added_directories,
    }


def render_markdown_summary(result: dict[str, Any]) -> str:
    status_line = "PASS" if result["ok"] else "FAIL"
    lines = [
        f"## FlopPulse Offline PR Validation: {status_line}",
        "",
        "- Mode: Offline read-only schema, SSRF, port-policy & protected-field diff check (zero network calls, zero secrets).",
        f"- Directories: `{result.get('total_directories', 0)}` | Seed endpoints: `{result.get('total_seed_endpoints', 0)}`",
        f"- Newly added seed endpoints: `{len(result.get('added_endpoints') or [])}` | Newly added directories: `{len(result.get('added_directories') or [])}`",
        "",
    ]
    if result.get("errors"):
        lines.append("### Errors (Must Fix)")
        for err in result["errors"]:
            lines.append(f"- ❌ {err}")
        lines.append("")
    if result.get("warnings"):
        lines.append("### Maintainer Review Warnings")
        for warn in result["warnings"]:
            lines.append(f"- ⚠️ {warn}")
        lines.append("")
    if result.get("added_endpoints"):
        lines.append("### Newly Added Seed Endpoints")
        lines.append("| Endpoint | Miner SS58 | Model | Operator |")
        lines.append("| --- | --- | --- | --- |")
        for s in result["added_endpoints"]:
            ep = str(s.get("endpoint") or "").replace("|", "\\|")
            miner = str(s.get("miner") or "--").replace("|", "\\|")
            model = str(s.get("model") or "--").replace("|", "\\|")
            op = str(s.get("operator") or "--").replace("|", "\\|")
            lines.append(f"| `{ep}` | `{miner}` | `{model}` | `{op}` |")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline read-only PR validator for FlopPulse seed_miners.json.")
    default_root = Path(__file__).resolve().parent.parent
    parser.add_argument("--head-seed", type=Path, default=default_root / "data" / "seed_miners.json")
    parser.add_argument("--base-seed", type=Path, default=None)
    parser.add_argument("--policy", type=Path, default=default_root / "data" / "policy.json")
    parser.add_argument("--summary-out", type=Path, default=None)
    args = parser.parse_args(argv)

    policy = collect.load_policy(args.policy)
    try:
        head_data = _load_strict_json(args.head_seed)
    except (OSError, ValueError) as exc:
        result = {
            "ok": False,
            "errors": [f"Failed to parse head seed JSON: {exc}"],
            "warnings": [],
            "added_endpoints": [],
            "added_directories": [],
        }
    else:
        base_data = None
        if args.base_seed and args.base_seed.exists():
            try:
                base_data = _load_strict_json(args.base_seed)
            except (OSError, ValueError) as exc:
                result = {
                    "ok": False,
                    "errors": [f"Failed to parse base seed JSON: {exc}"],
                    "warnings": [],
                    "added_endpoints": [],
                    "added_directories": [],
                }
            else:
                result = validate_seed_registry(head_data, policy=policy, base_data=base_data)
        else:
            result = validate_seed_registry(head_data, policy=policy, base_data=None)

    md = render_markdown_summary(result)
    print(md)
    if args.summary_out:
        args.summary_out.parent.mkdir(parents=True, exist_ok=True)
        with args.summary_out.open("a", encoding="utf-8") as fh:
            fh.write(md + "\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
