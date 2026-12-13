#!/usr/bin/env python3
"""Atomic publisher for FlopPulse telemetry feeds into Cloudflare R2 via the least-privilege Worker gateway.

Upload order guarantees zero torn reads for frontends polling manifest.json:
  1) Immutable versioned objects: snapshots/<snapshot_id>/{snapshot,routes,health}.json
  2) Latest root mirrors & radar: upstream.json, snapshot.json, routes.json, health.json
  3) Atomic pointer LAST:         manifest.json (points to snapshots/<snapshot_id>/*)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import collect

DEFAULT_INGEST_URL = "https://floppulse-ingest.mashutong.workers.dev"


def _put_json_object(
    ingest_url: str,
    token: str,
    key: str,
    payload_bytes: bytes,
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    url = f"{ingest_url.rstrip('/')}/{key.lstrip('/')}"
    req = urllib.request.Request(
        url,
        data=payload_bytes,
        method="PUT",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": collect.USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body) if body else {"ok": True, "key": key}
    except urllib.error.HTTPError as exc:
        err_body = exc.read(400).decode("utf-8", errors="replace")
        raise RuntimeError(f"R2 PUT {key} failed (HTTP {exc.code}): {err_body}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"R2 PUT {key} network error: {exc}") from exc


def publish_directory_to_r2(
    data_dir: Path,
    *,
    ingest_url: str,
    token: str,
    policy_path: Path | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Read local data_dir feeds, validate strict JSON, and atomically publish to R2."""
    snap_path = data_dir / "snapshot.json"
    routes_path = data_dir / "routes.json"
    health_path = data_dir / "health.json"
    upstream_path = data_dir / "upstream.json"

    for req_file in (snap_path, routes_path, health_path):
        if not req_file.exists():
            raise FileNotFoundError(f"Missing required feed file: {req_file}")

    snap_bytes = snap_path.read_bytes()
    routes_bytes = routes_path.read_bytes()
    health_bytes = health_path.read_bytes()

    snapshot = json.loads(snap_bytes.decode("utf-8"))
    json.loads(routes_bytes.decode("utf-8"))
    json.loads(health_bytes.decode("utf-8"))

    snapshot_id = str(snapshot.get("snapshot_id") or "").strip()
    if not snapshot_id:
        snapshot_id = collect.compute_snapshot_id(
            str(snapshot.get("generated_at_utc") or collect.utc_now_iso()),
            snap_bytes,
        )

    upstream = None
    upstream_bytes: bytes | None = None
    if upstream_path.exists():
        upstream_bytes = upstream_path.read_bytes()
        upstream = json.loads(upstream_bytes.decode("utf-8"))

    policy = collect.load_policy(policy_path)
    r2_manifest = collect.build_manifest(
        snapshot,
        snapshot_id=snapshot_id,
        policy=policy,
        upstream=upstream,
        versioned_paths=True,
    )
    manifest_bytes = (
        json.dumps(r2_manifest, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode("utf-8")

    # Stage 1: Upload immutable versioned snapshot bundle + upstream + root mirrors
    upload_plan: list[tuple[str, bytes]] = [
        (f"snapshots/{snapshot_id}/snapshot.json", snap_bytes),
        (f"snapshots/{snapshot_id}/routes.json", routes_bytes),
        (f"snapshots/{snapshot_id}/health.json", health_bytes),
    ]
    if upstream_bytes is not None:
        upload_plan.append(("upstream.json", upstream_bytes))
    upload_plan.extend(
        [
            ("snapshot.json", snap_bytes),
            ("routes.json", routes_bytes),
            ("health.json", health_bytes),
        ]
    )

    uploaded_keys: list[str] = []
    for key, raw in upload_plan:
        _put_json_object(ingest_url, token, key, raw, timeout=timeout)
        uploaded_keys.append(key)

    # Stage 2: Atomic pointer cutover LAST (Worker enforces snapshots/<id>/snapshot.json exists!)
    _put_json_object(ingest_url, token, "manifest.json", manifest_bytes, timeout=timeout)
    uploaded_keys.append("manifest.json")

    return {
        "ok": True,
        "snapshot_id": snapshot_id,
        "uploaded_keys": uploaded_keys,
        "finalized_block": r2_manifest.get("finalized_block"),
        "route_eligible_miners": (r2_manifest.get("counts") or {}).get("route_eligible_miners"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Atomically publish FlopPulse JSON feeds to Cloudflare R2.")
    default_root = Path(__file__).resolve().parent.parent
    parser.add_argument("--data-dir", type=Path, default=default_root / "data")
    parser.add_argument("--policy", type=Path, default=default_root / "data" / "policy.json")
    parser.add_argument(
        "--ingest-url",
        default=os.environ.get("FLOPPULSE_R2_INGEST_URL", DEFAULT_INGEST_URL),
    )
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)

    token = (os.environ.get("FLOPPULSE_R2_INGEST_TOKEN") or "").strip()
    if not token:
        print("ERROR: FLOPPULSE_R2_INGEST_TOKEN environment variable is required.", file=sys.stderr)
        return 2

    res = publish_directory_to_r2(
        args.data_dir,
        ingest_url=args.ingest_url,
        token=token,
        policy_path=args.policy,
        timeout=max(5.0, args.timeout),
    )
    print(
        f"[FlopPulse R2] Published {res['snapshot_id']} ({len(res['uploaded_keys'])} objects) "
        f"| block={res['finalized_block']} | route_eligible={res['route_eligible_miners']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
