#!/usr/bin/env python3
"""FlopPulse periodic telemetry collector, live /session/offer prober & health router.

Pure Python 3 standard-library script designed to run in GitHub Actions (or locally)
to bypass browser CORS limits on miner endpoints, FLOPScan APIs, and Substrate RPC.
Outputs a deterministic-schema RFC 8259 JSON snapshot for the static FlopPulse
GitHub Pages frontend and downstream P2 Agent routers.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import datetime as dt
import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import ssl
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

COLLECTOR_VERSION = "0.3.2"
USER_AGENT = f"FlopPulse-Collector/{COLLECTOR_VERSION} (+https://github.com/mashutong/floppulse)"
VERIFY_CRYPTO_SCRIPT = Path(__file__).resolve().parent / "verify_crypto.mjs"
DEFAULT_POLICY_PATH = Path(__file__).resolve().parent.parent / "data" / "policy.json"
TESTNET_GENESIS_HASH = (
    "918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800"
)
RAW_FLOP_DECIMALS = 10**18
FIXED_U128_SCALE = 10**18
TESTNET_FLOP_PER_GN = 2e-8
STARTER_SAFE_MAX_ESCROW_FLOP = 1.0
DUST_ESCROW_FLOOR_FLOP = 0.05  # Protect against 1e-6 FLOP dust quotes in routing & starter-safe counts
GAS_LOW_THRESHOLD = 15.0
SDK_PREOPEN_FEE_CEILING = 50.0  # @flop-labs/sdk default pre-open ceiling on runtime >= 1014049
RUNTIME_FEE_MULTIPLIER_CAP = 100.0  # Runtime 1014049 on-chain NextFeeMultiplier cap
APPROX_BLOCK_TIME_SECONDS = 2.0
CAPACITY_ERROR_KEYWORDS = (
    "capacity",
    "no free",
    "full",
    "busy",
    "slots",
    "concurrency",
    "exhausted",
    "overloaded",
)

# Verified Substrate storage key: Twox128("TransactionPayment") + Twox128("NextFeeMultiplier")
NEXT_FEE_MULTIPLIER_STORAGE_KEY = (
    "0x3f1467a096bcd71a5b6a0c8155e208103f2edf3bdf381debe331ab7446addfdc"
)
TESTNET_RPC_URL = "https://testnet.flop.network"

# Runtime 1014047 empirical fee coefficients (issues #2572 / #2972 / Dec 6 telemetry)
RUNTIME_1014047_MINER_FLOAT_COEFF = 1.3058
RUNTIME_1014047_OPEN_CHANNEL_COEFF = 0.01107
RUNTIME_1014047_SETTLE_COEFF = 0.0103
RUNTIME_1014047_TIMEOUT_COEFF = 0.015
RUNTIME_1014047_REGISTER_EVIDENCE_CAP_FLOP = 0.012

OFFICIAL_ENDPOINTS = {
    "gateway_models": "https://gateway.testnet.flop.network/v1/models",
    "faucet_limits": "https://faucet.flop.network/limits",
    "flopscan_stats": "https://testnet.flopscan.io/api/stats",
    "flopscan_models": "https://testnet.flopscan.io/api/models",
    "public_broker": "https://broker.testnet.flop.network/v1/models",
}

OFFICIAL_ENDPOINT_TIMEOUTS = {
    "gateway_models": 10.0,
    "faucet_limits": 10.0,
    "flopscan_stats": 10.0,
    "flopscan_models": 10.0,
    "public_broker": 4.5,  # Avoid slow timeouts blocking snapshot collection
}

# Fallback G_n / token constants (dynamically overridden by live testnet.flopscan.io/api/models)
MODEL_GN_PER_TOKEN: dict[str, int] = {
    "qwen/qwen3-32b-fp8": 66,
    "qwen/qwen3.8-27b": 52,
    "nousresearch/arete-27b": 52,
    "deepseek-ai/deepseek-v4.1-flash-1017": 33,
    "qwen/qwen3-14b": 30,
    "qwen/qwen2.5-14b-instruct": 30,
    "qwen/qwen3-8b": 17,
    "qwen/qwen2.5-7b-instruct": 16,
    "qwen/qwen2.5-coder-7b-instruct": 16,
    "qwen/qwen3-4b": 9,
    "qwen/qwen3-30b-a3b-fp8": 7,
    "qwen/qwen3-30b-a3b-instruct-2507-fp8": 7,
    "qwen/qwen3-coder-30b-a3b-instruct-fp8": 7,
    "qwen/qwen3-1.7b": 4,
}

# Fallback min VRAM (GB) from FLOP Testnet model registry
MODEL_MIN_VRAM_GB: dict[str, int] = {
    "qwen/qwen3-32b-fp8": 32,
    "qwen/qwen3.8-27b": 52,
    "nousresearch/arete-27b": 51,
    "deepseek-ai/deepseek-v4.1-flash-1017": 476,
    "qwen/qwen3-14b": 28,
    "qwen/qwen2.5-14b-instruct": 28,
    "qwen/qwen3-8b": 16,
    "qwen/qwen2.5-7b-instruct": 15,
    "qwen/qwen2.5-coder-7b-instruct": 15,
    "qwen/qwen3-4b": 8,
    "qwen/qwen3-30b-a3b-fp8": 31,
    "qwen/qwen3-30b-a3b-instruct-2507-fp8": 30,
    "qwen/qwen3-coder-30b-a3b-instruct-fp8": 30,
    "qwen/qwen3-1.7b": 4,
}

PRECISION_LABELS: dict[int, str] = {
    0: "FP32",
    1: "FP16",
    2: "BF16",
    3: "FP8",
    4: "INT8",
}

HEX_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64,}$")
SS58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{46,50}$")
HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_hex(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower().removeprefix("0x")


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned:
            return None
        try:
            return int(cleaned)
        except ValueError:
            return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_model_slug(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    return cleaned or None


def is_moe_low_gn_model(
    model_slug: str | None,
    gn_per_token: int | None,
    params_billion: float | None = None,
) -> bool:
    """Detect MoE models whose headline parameter count masks low active G_n/token."""
    if not model_slug or gn_per_token is None or gn_per_token > 10:
        return False
    slug = model_slug.lower()
    if "-a3b" in slug or "moe" in slug:
        return True
    return params_billion is not None and params_billion >= 20


def recommended_safe_max_tokens(
    model_slug: str | None,
    gn_per_token: int | None = None,
) -> int:
    """Calibrated single-turn completion cap safe under the 60s FLOP turn timeout."""
    slug = (model_slug or "").lower()
    gn = gn_per_token if gn_per_token is not None else MODEL_GN_PER_TOKEN.get(slug)
    if (gn is not None and gn >= 50) or "32b" in slug or "27b" in slug:
        return 256
    return 384


def parse_atoms_to_flop(raw_value: Any) -> float | None:
    """Parse an explicit integer planck/atom quantity (1e18 scale) without float guesswork."""
    if raw_value is None or isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, int):
        atoms = raw_value
    elif isinstance(raw_value, str):
        cleaned = raw_value.strip().replace(",", "")
        if not cleaned.isdigit():
            return None
        atoms = int(cleaned)
    else:
        return None
    if atoms <= 0:
        return None
    return round(atoms / RAW_FLOP_DECIMALS, 6)


def parse_escrow_to_flop(raw_value: Any, *, already_flop: bool = False) -> float | None:
    """Convert either human FLOP string/number or 18-decimal raw plancks to FLOP."""
    if raw_value is None or isinstance(raw_value, bool):
        return None
    if not already_flop and isinstance(raw_value, str):
        cleaned = raw_value.strip().replace(",", "")
        if cleaned.isdigit() and len(cleaned) >= 10:
            return round(int(cleaned) / RAW_FLOP_DECIMALS, 6)
    num = _safe_float(raw_value)
    if num is None or num < 0:
        return None
    if already_flop:
        return round(num, 6)
    # Raw plancks on Substrate use 18 decimals; values >= 1e6 are raw units
    if num >= 1_000_000:
        return round(num / RAW_FLOP_DECIMALS, 6)
    return round(num, 6)


def load_policy(policy_path: Path | None = None) -> dict[str, Any]:
    """Load human-reviewed policy.json (read-only governance baseline; never overwritten externally)."""
    path = policy_path or DEFAULT_POLICY_PATH
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "schema_version": "1.0.0",
        "policy_version": "fallback",
        "compatibility": {
            "cli_command_tested_version": "0.12.0",
            "sdk_verifier_installed_version": "0.17.1",
            "tested_runtime_spec_versions": [1014047, 1014049],
            "sdk_preopen_fee_ceiling": SDK_PREOPEN_FEE_CEILING,
            "runtime_fee_multiplier_cap": RUNTIME_FEE_MULTIPLIER_CAP,
            "gas_low_threshold": GAS_LOW_THRESHOLD,
        },
        "routing_safety": {
            "dust_escrow_floor_flop": DUST_ESCROW_FLOOR_FLOP,
            "starter_safe_max_escrow_flop": STARTER_SAFE_MAX_ESCROW_FLOP,
            "offer_stale_after_seconds": 480,
            "default_allowed_ports": [443],
            "non_443_port_allowlist": [],
        },
        "data_plane": {
            "r2_public_base_url": "https://floppulse-data.chsey.xyz",
            "manifest_poll_seconds": 60,
            "fallback_local_base_url": "./data",
        },
        "upstream_tracker": {
            "repo": "flop-labs/network",
            "cache_ttl_seconds": 1800,
            "npm_packages": {"cli": "@flop-labs/cli", "sdk": "@flop-labs/sdk"},
            "tracked_issues": [],
        },
    }


def is_port_allowed(
    host: str,
    port: int | None,
    port_allowlist: list[dict[str, Any]] | None = None,
) -> bool:
    """Allow port 443 by default; permit non-443 ports only when explicitly allowlisted."""
    if port is None or port == 443:
        return True
    if port_allowlist is None:
        return True
    host_l = host.lower().rstrip(".")
    for entry in port_allowlist:
        if not isinstance(entry, dict):
            continue
        ports = entry.get("ports")
        if not isinstance(ports, list) or port not in ports:
            continue
        exact = str(entry.get("host") or "").strip().lower().rstrip(".")
        suffix = str(entry.get("host_suffix") or "").strip().lower().rstrip(".")
        if exact and host_l == exact:
            return True
        if suffix and host_l.endswith(suffix) and len(host_l) > len(suffix):
            return True
    return False


def normalize_public_https_endpoint(
    url: Any,
    *,
    port_allowlist: list[dict[str, Any]] | None = None,
) -> str | None:
    """Validate and normalize a public HTTPS miner base URL (SSRF-safe + optional port policy)."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or len(raw) > 256:
        return None
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username or parsed.password or not parsed.hostname:
        return None
    host = parsed.hostname.lower().rstrip(".")
    if host in {
        "localhost",
        "localhost.localdomain",
        "example.com",
        "example.org",
        "example.net",
    } or host.endswith(
        (
            ".local",
            ".internal",
            ".localhost",
            ".example",
            ".example.com",
            ".example.org",
            ".example.net",
            ".invalid",
            ".test",
        )
    ):
        return None
    # Reject IP literals that are private, loopback, link-local, or reserved
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return None
    except ValueError:
        if not HOSTNAME_RE.match(host):
            return None

    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and (port <= 0 or port > 65535):
        return None
    if not is_port_allowed(host, port, port_allowlist):
        return None
    host_part = f"{host}:{port}" if port and port != 443 else host
    return f"https://{host_part}"


_ALLOW_PROXY_FAKE_IP = False
_FAKE_IP_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")


def validate_dns_public_ips(
    host: str,
    port: int,
    *,
    allow_proxy_fake_ip: bool | None = None,
) -> list[str]:
    """Resolve DNS and verify EVERY resolved IP is globally routable (anti-SSRF / anti-rebinding)."""
    allow_fake = _ALLOW_PROXY_FAKE_IP if allow_proxy_fake_ip is None else allow_proxy_fake_ip
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError("dns_no_records")
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        ip_obj = ipaddress.ip_address(ip_str)
        is_allowed_fake = (
            allow_fake
            and isinstance(ip_obj, ipaddress.IPv4Address)
            and ip_obj in _FAKE_IP_BENCHMARK_NET
        )
        if not is_allowed_fake and (not ip_obj.is_global or ip_obj.is_multicast or ip_obj.is_reserved):
            raise ValueError(f"ssrf_blocked_non_global_ip:{ip_str}")
        if ip_str not in ips:
            ips.append(ip_str)
    if not ips:
        raise ValueError("dns_no_valid_ips")
    return ips


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect blocker: prevents 3xx SSRF pivots to private IPs or other origins."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"redirect_blocked:{code}",
            headers,
            fp,
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that dials a pre-validated public IP while preserving TLS SNI & cert verification."""

    def __init__(self, host: str, port: int | None = None, *, pinned_ip: str, timeout: float = 10.0) -> None:
        ctx = ssl.create_default_context()
        super().__init__(host, port=port, timeout=timeout, context=ctx)
        self._pinned_ip = pinned_ip
        self._sni_host = host

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self._sni_host)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_ip: str) -> None:
        super().__init__()
        self._pinned_ip = pinned_ip

    def https_open(self, req: urllib.request.Request) -> Any:
        pinned_ip = self._pinned_ip

        def _factory(host: str, port: int | None = None, **kwargs: Any) -> _PinnedHTTPSConnection:
            return _PinnedHTTPSConnection(
                host,
                port=port,
                pinned_ip=pinned_ip,
                timeout=kwargs.get("timeout", 10.0),
            )

        return self.do_open(_factory, req)


def http_json_request(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | list[Any] | None = None,
    timeout: float = 10.0,
    extra_headers: dict[str, str] | None = None,
    enforce_ssrf: bool = True,
    allow_304: bool = False,
) -> dict[str, Any]:
    """Perform a hardened, no-redirect, DNS-pinned JSON HTTP request with latency, ETag & error capture."""
    parsed = urllib.parse.urlparse(url)
    if enforce_ssrf and parsed.scheme.lower() != "https":
        return {
            "ok": False,
            "http_status": None,
            "latency_ms": 0.0,
            "acao": None,
            "etag": None,
            "not_modified": False,
            "data": None,
            "error": "ssrf_blocked_non_https",
        }

    body_bytes = None
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    if payload is not None:
        body_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    t0 = time.monotonic()
    try:
        if enforce_ssrf:
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port or 443
            ips = validate_dns_public_ips(host, port)
            opener = urllib.request.build_opener(_NoRedirectHandler(), _PinnedHTTPSHandler(ips[0]))
        else:
            opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw_text = resp.read(2_500_000).decode("utf-8", errors="replace")
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            acao = resp.headers.get("Access-Control-Allow-Origin")
            etag = resp.headers.get("ETag")
            try:
                parsed_json = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                return {
                    "ok": False,
                    "http_status": status,
                    "latency_ms": elapsed_ms,
                    "acao": acao,
                    "etag": etag,
                    "not_modified": False,
                    "data": None,
                    "error": f"invalid JSON: {exc}",
                }
            return {
                "ok": 200 <= status < 300,
                "http_status": status,
                "latency_ms": elapsed_ms,
                "acao": acao,
                "etag": etag,
                "not_modified": False,
                "data": parsed_json,
                "error": None,
            }
    except urllib.error.HTTPError as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        etag = exc.headers.get("ETag") if exc.headers else None
        acao = exc.headers.get("Access-Control-Allow-Origin") if exc.headers else None
        if allow_304 and exc.code == 304:
            return {
                "ok": True,
                "http_status": 304,
                "latency_ms": elapsed_ms,
                "acao": acao,
                "etag": etag,
                "not_modified": True,
                "data": None,
                "error": None,
            }
        snippet = ""
        with contextlib.suppress(OSError, http.client.HTTPException):
            snippet = exc.read(400).decode("utf-8", errors="replace").strip()
        return {
            "ok": False,
            "http_status": exc.code,
            "latency_ms": elapsed_ms,
            "acao": acao,
            "etag": etag,
            "not_modified": False,
            "data": None,
            "error": f"HTTP {exc.code}: {snippet[:180]}" if snippet else f"HTTP {exc.code}",
        }
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        ValueError,
        http.client.HTTPException,
        ssl.SSLError,
    ) as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return {
            "ok": False,
            "http_status": None,
            "latency_ms": elapsed_ms,
            "acao": None,
            "etag": None,
            "not_modified": False,
            "data": None,
            "error": str(exc)[:220],
        }


def parse_flopscan_models(
    payload: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], float]:
    """Parse authoritative on-chain model metadata from testnet.flopscan.io/api/models."""
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return {}, {}, TESTNET_FLOP_PER_GN

    by_slug: dict[str, dict[str, Any]] = {}
    by_hash: dict[str, dict[str, Any]] = {}
    prices: list[float] = []

    for item in payload["models"]:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        display_name = str(meta.get("name") or "").strip()
        slug = _normalize_model_slug(display_name)
        mhash = _clean_hex(item.get("modelHash"))
        gn = _safe_int(meta.get("gflopsPerToken"))
        min_vram = _safe_int(meta.get("minVramGb"))
        params_b = _safe_float(meta.get("paramsBillion"))
        precs = meta.get("supportedPrecisions")
        prec = str(precs[0]).strip() if isinstance(precs, list) and precs else "BF16"

        raw_price = _safe_int(item.get("epochPricePerGflop"))
        price_flop = (
            raw_price / RAW_FLOP_DECIMALS
            if raw_price is not None and raw_price > 0
            else TESTNET_FLOP_PER_GN
        )
        if price_flop > 0:
            prices.append(price_flop)

        entry = {
            "id": slug,
            "display_name": display_name or slug,
            "model_hash": f"0x{mhash}" if mhash else None,
            "gn_per_token": gn,
            "min_vram_gb": min_vram,
            "params_billion": params_b,
            "precision": prec,
            "epoch_price_per_gflop_flop": price_flop,
            "is_moe_low_gn": is_moe_low_gn_model(slug, gn, params_b),
            "recommended_max_tokens": recommended_safe_max_tokens(slug, gn),
        }
        if slug:
            by_slug[slug] = entry
        if mhash:
            by_hash[mhash] = entry

    ref_price = statistics.median(prices) if prices else TESTNET_FLOP_PER_GN
    return by_slug, by_hash, ref_price


def parse_gateway_models(
    payload: Any,
    *,
    registry_by_slug: dict[str, dict[str, Any]] | None = None,
    registry_by_hash: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Parse gateway /v1/models into crowding stats and model_hash -> slug lookup."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return [], {}

    reg_slug = registry_by_slug or {}
    reg_hash = registry_by_hash or {}
    raw_rows: list[dict[str, Any]] = []
    hash_to_slug: dict[str, str] = {}
    total_quotes = 0

    for mhash, rentry in reg_hash.items():
        if rentry.get("id"):
            hash_to_slug[mhash] = rentry["id"]

    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("id") or "").strip()
        if not slug:
            continue
        slug_key = slug.lower()
        xflop = item.get("x-flop") if isinstance(item.get("x-flop"), dict) else {}
        price_sources = xflop.get("price_sources")
        miner_count = len(price_sources) if isinstance(price_sources, list) else 0
        total_quotes += miner_count

        model_hash = _clean_hex(xflop.get("model_hash"))
        if model_hash:
            hash_to_slug[model_hash] = slug

        reg = reg_slug.get(slug_key) or (reg_hash.get(model_hash) if model_hash else None) or {}
        gn_per_tok = reg.get("gn_per_token")
        if gn_per_tok is None:
            gn_per_tok = MODEL_GN_PER_TOKEN.get(slug_key)

        price_per_gn = _safe_float(reg.get("epoch_price_per_gflop_flop")) or TESTNET_FLOP_PER_GN
        flop_per_1m = round(gn_per_tok * price_per_gn * 1_000_000, 4) if gn_per_tok else None
        cap_tpm = _safe_int(xflop.get("capacity_tpm")) or 0
        precision = str(
            xflop.get("registry_precision")
            or PRECISION_LABELS.get(_safe_int(xflop.get("precision")) or -1, "")
            or reg.get("precision")
            or ""
        )
        min_vram_gb = reg.get("min_vram_gb")
        if min_vram_gb is None:
            min_vram_gb = MODEL_MIN_VRAM_GB.get(slug_key)
        params_b = reg.get("params_billion")
        is_moe = is_moe_low_gn_model(slug_key, gn_per_tok, params_b)

        raw_rows.append(
            {
                "id": slug,
                "name": str(item.get("name") or reg.get("display_name") or slug),
                "registry_model": str(xflop.get("registry_model") or reg.get("display_name") or slug),
                "model_hash": f"0x{model_hash}" if model_hash else reg.get("model_hash"),
                "precision": precision or "BF16",
                "quantization": str(xflop.get("quantization") or "").lower() or None,
                "context_length": _safe_int(item.get("context_length")),
                "miners": miner_count,
                "capacity_tpm": cap_tpm,
                "gn_per_token": gn_per_tok,
                "min_vram_gb": min_vram_gb,
                "epoch_price_per_gflop_flop": price_per_gn,
                "flop_per_1m_tokens": flop_per_1m,
                "is_moe_low_gn": is_moe,
                "recommended_max_tokens": recommended_safe_max_tokens(slug_key, gn_per_tok),
            }
        )

    for row in raw_rows:
        share = (row["miners"] / total_quotes * 100.0) if total_quotes > 0 else 0.0
        row["share_pct"] = round(share, 2)
        if row["miners"] <= 5:
            row["crowding_tier"] = "underserved_niche"
        elif share >= 35.0:
            row["crowding_tier"] = "severely_crowded"
        else:
            row["crowding_tier"] = "moderately_crowded"

    raw_rows.sort(key=lambda r: (-r["miners"], r["id"]))
    return raw_rows, hash_to_slug


def parse_faucet_limits(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    faucet = payload.get("faucet") if isinstance(payload.get("faucet"), dict) else {}
    daily = faucet.get("dailyCap") if isinstance(faucet.get("dailyCap"), dict) else {}
    agent = faucet.get("agent") if isinstance(faucet.get("agent"), dict) else {}
    per_client = faucet.get("perClient") if isinstance(faucet.get("perClient"), dict) else {}
    sponsor = payload.get("sponsor") if isinstance(payload.get("sponsor"), dict) else {}
    s_miner = sponsor.get("miner") if isinstance(sponsor.get("miner"), dict) else {}
    s_miner_cap = s_miner.get("capacity") if isinstance(s_miner.get("capacity"), dict) else {}
    s_miner_auto = s_miner.get("automatic") if isinstance(s_miner.get("automatic"), dict) else {}
    s_miner_daily = (
        s_miner.get("dailyNewSponsorships")
        if isinstance(s_miner.get("dailyNewSponsorships"), dict)
        else {}
    )
    s_val = sponsor.get("validator") if isinstance(sponsor.get("validator"), dict) else {}
    s_val_cap = s_val.get("capacity") if isinstance(s_val.get("capacity"), dict) else {}

    limit_flop = _safe_float(daily.get("limitFlop")) or 11_000_000.0
    used_flop = _safe_float(daily.get("usedFlop")) or 0.0
    rem_flop = _safe_float(daily.get("remainingFlop"))
    if rem_flop is None:
        rem_flop = max(0.0, limit_flop - used_flop)
    utilization_pct = round((used_flop / limit_flop) * 100.0, 2) if limit_flop > 0 else 0.0
    refill_cap = _safe_float(agent.get("rolling24HourCapFlop")) or 10.0
    max_equiv_agents = round(used_flop / refill_cap, 1) if refill_cap > 0 else None

    return {
        "as_of": payload.get("asOf"),
        "stale": bool(payload.get("stale", False)),
        "signing_held": bool(payload.get("signingHeld", False)),
        "faucet_status": faucet.get("status"),
        "faucet_funded": faucet.get("funded"),
        "faucet_balance_flop": _safe_float(faucet.get("balanceFlop")),
        "daily_limit_flop": limit_flop,
        "daily_used_flop": used_flop,
        "daily_remaining_flop": rem_flop,
        "daily_utilization_pct": utilization_pct,
        "max_equivalent_full_agents_24h": max_equiv_agents,
        "pending_grants": _safe_int(faucet.get("pendingGrants")),
        "agent_initial_grant_flop": _safe_float(agent.get("grantFlop")) or 1.0,
        "agent_rolling_24h_cap_flop": refill_cap,
        "agent_rollover_requires_spend": bool(agent.get("rolloverRequiresSpend", True)),
        "ip_grants_per_day": _safe_int(per_client.get("ipGrantsPerDay")) or 3,
        "ip_range_grants_per_day": _safe_int(per_client.get("ipRangeGrantsPerDay")) or 20,
        "miner_sponsor_status": s_miner.get("status"),
        "miner_sponsor_active": _safe_int(s_miner_cap.get("active")),
        "miner_sponsor_used": _safe_int(s_miner_cap.get("used")),
        "miner_sponsor_max": _safe_int(s_miner_cap.get("max")),
        "miner_sponsor_unbonding": _safe_int(s_miner_cap.get("unbonding")),
        "miner_sponsor_auto_open": bool(s_miner_auto.get("open", False)),
        "miner_sponsor_auto_uncalibrated": _safe_int(s_miner_auto.get("uncalibrated")),
        "miner_sponsor_auto_max": _safe_int(s_miner_auto.get("max")),
        "miner_sponsor_daily_used": _safe_int(s_miner_daily.get("used")),
        "miner_sponsor_daily_limit": _safe_int(s_miner_daily.get("limit")),
        "validator_sponsor_status": s_val.get("status"),
        "validator_sponsor_used": _safe_int(s_val_cap.get("used")),
        "validator_sponsor_max": _safe_int(s_val_cap.get("max")),
    }


def parse_flopscan_stats(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or "latestBlockNumber" not in payload:
        return None
    finality = payload.get("finality") if isinstance(payload.get("finality"), dict) else {}
    consensus = payload.get("consensus") if isinstance(payload.get("consensus"), dict) else {}
    return {
        "latest_block": _safe_int(payload.get("latestBlockNumber")),
        "tps": _safe_float(payload.get("tps")),
        "avg_block_time_ms": _safe_float(payload.get("avgBlockTime")),
        "registered_miners": _safe_int(payload.get("registeredMiners")),
        "active_validators": _safe_int(payload.get("activeValidators")),
        "active_agents": _safe_int(payload.get("activeAgents")),
        "active_htlcs": _safe_int(payload.get("activeHTLCs")),
        "total_htlcs": _safe_int(payload.get("totalHTLCs")),
        "total_transactions": _safe_int(payload.get("totalTransactions")),
        "tx_volume_24h": _safe_int(payload.get("txVolume24h")),
        "total_accounts": _safe_int(payload.get("totalAccounts")),
        "finality_state": finality.get("state"),
        "finality_lag_blocks": _safe_int(finality.get("finalizedLag")),
        "finality_safe_mode": bool(finality.get("safeMode", False)),
        "consensus_state": consensus.get("state"),
        "consensus_peers": _safe_int(consensus.get("peers")),
        "live_stats_age_seconds": _safe_int(payload.get("liveStatsAgeSeconds")),
    }


def decode_fixed_u128_le(hex_value: Any) -> float | None:
    """Decode Substrate little-endian FixedU128 (1e18 scale) storage hex into a float."""
    if not isinstance(hex_value, str):
        return None
    cleaned = hex_value.strip().lower().removeprefix("0x")
    if len(cleaned) != 32:
        return None
    try:
        raw_bytes = bytes.fromhex(cleaned)
    except ValueError:
        return None
    raw_u128 = int.from_bytes(raw_bytes, byteorder="little", signed=False)
    value = raw_u128 / FIXED_U128_SCALE
    return value if math.isfinite(value) else None


def _is_nonzero_hex_sig(value: Any, min_hex_chars: int = 128) -> bool:
    """Return True if value is a non-zero hex signature of at least min_hex_chars hex digits."""
    if not isinstance(value, str):
        return False
    clean = value.strip().lower().removeprefix("0x")
    if len(clean) < min_hex_chars or len(clean) % 2 != 0:
        return False
    if not re.fullmatch(r"[0-9a-f]+", clean):
        return False
    return set(clean) != {"0"}


def classify_gas_tier(multiplier: float | None) -> tuple[str, str]:
    """Classify nextFeeMultiplier into (tier, agent_window) aligned to runtime 1014049 SDK 50x ceiling."""
    if multiplier is None or not math.isfinite(multiplier):
        return "unknown", "unknown"
    if multiplier < GAS_LOW_THRESHOLD:
        return "low", "green"
    if multiplier <= SDK_PREOPEN_FEE_CEILING:
        return "elevated", "amber"
    return "congested", "red"


def build_gas_radar(
    rpc_response: dict[str, Any],
    *,
    rpc_url: str = TESTNET_RPC_URL,
) -> dict[str, Any]:
    """Build gas_radar snapshot block from a state_getStorage JSON-RPC response."""
    raw_hex: str | None = None
    error: str | None = rpc_response.get("error")
    mult: float | None = None

    if rpc_response.get("ok") and isinstance(rpc_response.get("data"), dict):
        data = rpc_response["data"]
        if data.get("error"):
            error = f"RPC error: {str(data['error'])[:180]}"
        else:
            result = data.get("result")
            if isinstance(result, str):
                raw_hex = result.strip()
                mult = decode_fixed_u128_le(raw_hex)
                if mult is None:
                    error = "invalid FixedU128 storage payload"
            else:
                error = "empty state_getStorage result"

    if mult is None:
        return {
            "status": "unavailable",
            "rpc_url": rpc_url,
            "storage_key": NEXT_FEE_MULTIPLIER_STORAGE_KEY,
            "raw_hex": raw_hex,
            "next_fee_multiplier": None,
            "miner_min_float_flop": None,
            "est_open_channel_fee_flop": None,
            "est_settle_fee_flop": None,
            "est_timeout_fee_flop": None,
            "register_evidence_actual_cap_flop": RUNTIME_1014047_REGISTER_EVIDENCE_CAP_FLOP,
            "sdk_preopen_ceiling": SDK_PREOPEN_FEE_CEILING,
            "runtime_fee_cap": RUNTIME_FEE_MULTIPLIER_CAP,
            "tier": "unknown",
            "agent_window": "unknown",
            "estimate_basis": (
                "Runtime 1014049 (100x chain cap; @flop-labs/sdk 50x pre-open refusal ceiling). "
                "Empirical fee coefficients: miner_min_float=1.3058*mult, "
                "openChannel≈0.01107*mult, settle≈0.0103*mult, timeout≈0.015*mult."
            ),
            "latency_ms": rpc_response.get("latency_ms"),
            "error": error or "RPC unavailable",
        }

    tier, agent_window = classify_gas_tier(mult)
    return {
        "status": "ok",
        "rpc_url": rpc_url,
        "storage_key": NEXT_FEE_MULTIPLIER_STORAGE_KEY,
        "raw_hex": raw_hex,
        "next_fee_multiplier": round(mult, 4),
        "miner_min_float_flop": round(RUNTIME_1014047_MINER_FLOAT_COEFF * mult, 2),
        "est_open_channel_fee_flop": round(RUNTIME_1014047_OPEN_CHANNEL_COEFF * mult, 4),
        "est_settle_fee_flop": round(RUNTIME_1014047_SETTLE_COEFF * mult, 4),
        "est_timeout_fee_flop": round(RUNTIME_1014047_TIMEOUT_COEFF * mult, 4),
        "register_evidence_actual_cap_flop": RUNTIME_1014047_REGISTER_EVIDENCE_CAP_FLOP,
        "sdk_preopen_ceiling": SDK_PREOPEN_FEE_CEILING,
        "runtime_fee_cap": RUNTIME_FEE_MULTIPLIER_CAP,
        "tier": tier,
        "agent_window": agent_window,
        "estimate_basis": (
            "Runtime 1014049 (100x chain cap; @flop-labs/sdk 50x pre-open refusal ceiling). "
            "Empirical fee coefficients: miner_min_float=1.3058*mult, "
            "openChannel≈0.01107*mult, settle≈0.0103*mult, timeout≈0.015*mult."
        ),
        "latency_ms": rpc_response.get("latency_ms"),
        "error": None,
    }


def fetch_next_fee_multiplier_rpc(
    rpc_url: str = TESTNET_RPC_URL,
    *,
    block_hash: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Query TransactionPayment.NextFeeMultiplier via pure-stdlib JSON-RPC POST (optionally pinned to block_hash)."""
    params: list[Any] = [NEXT_FEE_MULTIPLIER_STORAGE_KEY]
    if block_hash:
        params.append(block_hash)
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "state_getStorage",
        "params": params,
    }
    return http_json_request(rpc_url, method="POST", payload=payload, timeout=timeout)


def fetch_finalized_block_rpc(
    rpc_url: str = TESTNET_RPC_URL,
    *,
    timeout: float = 10.0,
) -> int | None:
    """Query latest finalized block number via JSON-RPC."""
    bundle = fetch_chain_finalized_rpc(rpc_url, timeout=timeout, include_fee_storage=False)
    return bundle.get("finalized_block")


def fetch_chain_finalized_rpc(
    rpc_url: str = TESTNET_RPC_URL,
    *,
    timeout: float = 10.0,
    include_fee_storage: bool = True,
    max_attempts: int = 4,
    min_block: int | None = None,
) -> dict[str, Any]:
    """Pin one finalized_hash and query header, runtime spec_version, and NextFeeMultiplier in ONE JSON-RPC batch.

    Uses retry-on-UnknownBlock and retry-on-lagging-replica (load-balanced RPC replicas behind
    testnet.flop.network occasionally lag behind the head). Every returned field is guaranteed
    to come from the exact same finalized_hash.
    """
    last_err = "finalized_head_unavailable"
    last_http_status: int | None = None
    last_latency = 0.0
    best_lagging_result: dict[str, Any] | None = None

    for attempt in range(max(1, max_attempts)):
        head_res = http_json_request(
            rpc_url,
            method="POST",
            payload={"jsonrpc": "2.0", "id": 2, "method": "chain_getFinalizedHead", "params": []},
            timeout=timeout,
        )
        last_http_status = head_res.get("http_status")
        last_latency = head_res.get("latency_ms") or 0.0
        if not head_res.get("ok") or not isinstance(head_res.get("data"), dict):
            last_err = head_res.get("error") or "chain_getFinalizedHead_failed"
            if attempt + 1 < max_attempts:
                time.sleep(0.35)
            continue

        head_hash = head_res["data"].get("result")
        if not isinstance(head_hash, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", head_hash.strip()):
            last_err = "invalid_finalized_head_hash"
            if attempt + 1 < max_attempts:
                time.sleep(0.35)
            continue
        head_hash = head_hash.strip().lower()

        batch: list[dict[str, Any]] = [
            {"jsonrpc": "2.0", "id": 3, "method": "chain_getHeader", "params": [head_hash]},
            {"jsonrpc": "2.0", "id": 4, "method": "state_getRuntimeVersion", "params": [head_hash]},
        ]
        if include_fee_storage:
            batch.append(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "state_getStorage",
                    "params": [NEXT_FEE_MULTIPLIER_STORAGE_KEY, head_hash],
                }
            )

        batch_res = http_json_request(rpc_url, method="POST", payload=batch, timeout=timeout)
        last_http_status = batch_res.get("http_status") or last_http_status
        batch_lat = batch_res.get("latency_ms") or 0.0
        if not batch_res.get("ok") or not isinstance(batch_res.get("data"), list):
            last_err = batch_res.get("error") or "rpc_batch_failed"
            if attempt + 1 < max_attempts:
                time.sleep(0.35)
            continue

        by_id = {
            item.get("id"): item
            for item in batch_res["data"]
            if isinstance(item, dict) and "id" in item
        }
        hdr_item = by_id.get(3) or {}
        rt_item = by_id.get(4) or {}
        fee_item = by_id.get(5) or {}

        hdr = hdr_item.get("result")
        fin_block: int | None = None
        if isinstance(hdr, dict) and isinstance(hdr.get("number"), str):
            with contextlib.suppress(ValueError):
                fin_block = int(hdr["number"], 16)

        if fin_block is None or fin_block <= 0:
            last_err = (
                f"rpc_replica_block_missing:{head_hash[:10]}"
                if hdr is None
                else "chain_getHeader_failed"
            )
            if attempt + 1 < max_attempts:
                time.sleep(0.35)
            continue

        rt = rt_item.get("result") if isinstance(rt_item.get("result"), dict) else {}
        fee_ok = isinstance(fee_item.get("result"), str) and not fee_item.get("error")
        fee_storage_response = {
            "ok": fee_ok,
            "http_status": batch_res.get("http_status"),
            "latency_ms": batch_lat,
            "acao": batch_res.get("acao"),
            "data": fee_item if isinstance(fee_item, dict) else None,
            "error": None
            if fee_ok
            else (
                str(fee_item.get("error"))[:180]
                if fee_item.get("error")
                else "empty_fee_storage_in_batch"
            ),
        }
        candidate = {
            "ok": True,
            "finalized_block": fin_block,
            "finalized_hash": head_hash,
            "spec_version": _safe_int(rt.get("specVersion")),
            "spec_name": str(rt.get("specName") or "").strip() or None,
            "impl_version": _safe_int(rt.get("implVersion")),
            "transaction_version": _safe_int(rt.get("transactionVersion")),
            "fee_storage_response": fee_storage_response,
            "http_status": last_http_status,
            "latency_ms": round(last_latency + batch_lat, 1),
            "error": None,
        }
        if min_block is not None and fin_block < min_block:
            last_err = f"rpc_replica_lagging:{fin_block}<{min_block}"
            if best_lagging_result is None or fin_block > (best_lagging_result.get("finalized_block") or 0):
                best_lagging_result = candidate
            if attempt + 1 < max_attempts:
                time.sleep(0.35)
            continue
        return candidate

    if best_lagging_result is not None:
        return best_lagging_result

    return {
        "ok": False,
        "finalized_block": None,
        "finalized_hash": None,
        "spec_version": None,
        "spec_name": None,
        "impl_version": None,
        "transaction_version": None,
        "fee_storage_response": {
            "ok": False,
            "http_status": last_http_status,
            "latency_ms": last_latency,
            "acao": None,
            "data": None,
            "error": last_err,
        },
        "http_status": last_http_status,
        "latency_ms": last_latency,
        "error": last_err,
    }


def _parse_semver(version_str: str | None) -> tuple[int, int, int] | None:
    if not isinstance(version_str, str):
        return None
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", version_str.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _max_semver(v1: str | None, v2: str | None) -> str | None:
    p1 = _parse_semver(v1)
    p2 = _parse_semver(v2)
    if p1 and p2:
        return v1 if p1 >= p2 else v2
    return v1 if p1 else (v2 if p2 else None)


def collect_upstream_radar(
    policy: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    timeout: float = 8.0,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Read-only official release, npm, and whitelisted issue tracker (ETag/TTL cached; never mutates policy)."""
    tracker = policy.get("upstream_tracker") if isinstance(policy.get("upstream_tracker"), dict) else {}
    compat = policy.get("compatibility") if isinstance(policy.get("compatibility"), dict) else {}
    repo = str(tracker.get("repo") or "flop-labs/network").strip()
    ttl = max(60, _safe_int(tracker.get("cache_ttl_seconds")) or 1800)
    npm_pkgs = tracker.get("npm_packages") if isinstance(tracker.get("npm_packages"), dict) else {}
    tracked_issues = tracker.get("tracked_issues") if isinstance(tracker.get("tracked_issues"), list) else []

    st = state if isinstance(state, dict) else {}
    cache = st.get("upstream_cache") if isinstance(st.get("upstream_cache"), dict) else {}
    cached_data = cache.get("data") if isinstance(cache.get("data"), dict) else None
    etags = cache.get("etags") if isinstance(cache.get("etags"), dict) else {}
    now_epoch = time.time()
    fetched_epoch = _safe_float(cache.get("fetched_at_epoch")) or 0.0

    def _enrich_compat(payload: dict[str, Any], *, cache_hit: bool) -> dict[str, Any]:
        cli_gh = ((payload.get("releases") or {}).get("cli") or {}).get("version")
        sdk_gh = ((payload.get("releases") or {}).get("sdk") or {}).get("version")
        cli_npm = ((payload.get("npm") or {}).get("cli") or {}).get("version")
        sdk_npm = ((payload.get("npm") or {}).get("sdk") or {}).get("version")
        cli_latest = _max_semver(cli_gh, cli_npm)
        sdk_latest = _max_semver(sdk_gh, sdk_npm)
        cli_tested = str(compat.get("cli_command_tested_version") or "0.12.0")
        sdk_installed = str(compat.get("sdk_verifier_installed_version") or "0.17.1")
        p_cli_lat, p_cli_tst = _parse_semver(cli_latest), _parse_semver(cli_tested)
        p_sdk_lat, p_sdk_ins = _parse_semver(sdk_latest), _parse_semver(sdk_installed)
        out = dict(payload)
        out["cache_hit"] = cache_hit
        out["checked_at_utc"] = utc_now_iso()
        out["policy_version"] = policy.get("policy_version")
        out["compatibility"] = {
            "cli_latest_published": cli_latest,
            "cli_command_tested": cli_tested,
            "cli_update_available": bool(p_cli_lat and p_cli_tst and p_cli_lat > p_cli_tst),
            "sdk_latest_published": sdk_latest,
            "sdk_verifier_installed": sdk_installed,
            "sdk_update_available": bool(p_sdk_lat and p_sdk_ins and p_sdk_lat > p_sdk_ins),
            "tested_runtime_spec_versions": compat.get("tested_runtime_spec_versions") or [1014047, 1014049],
        }
        return out

    if not force_refresh and cached_data and (now_epoch - fetched_epoch) < ttl:
        return _enrich_compat(cached_data, cache_hit=True)

    gh_headers: dict[str, str] = {"Accept": "application/vnd.github+json"}
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if gh_token:
        gh_headers["Authorization"] = f"Bearer {gh_token.strip()}"

    errors: list[str] = []
    new_etags = dict(etags)
    prev_releases = (cached_data or {}).get("releases") if isinstance((cached_data or {}).get("releases"), dict) else {}
    prev_npm = (cached_data or {}).get("npm") if isinstance((cached_data or {}).get("npm"), dict) else {}
    prev_issues_map = {
        _safe_int(i.get("number")): i
        for i in ((cached_data or {}).get("issues") or [])
        if isinstance(i, dict) and _safe_int(i.get("number")) is not None
    }

    # 1. Official GitHub Releases (non-draft, non-prerelease, strict semver selection)
    rel_headers = dict(gh_headers)
    if etags.get("releases"):
        rel_headers["If-None-Match"] = str(etags["releases"])
    rel_url = f"https://api.github.com/repos/{repo}/releases?per_page=40"
    rel_res = http_json_request(rel_url, timeout=timeout, extra_headers=rel_headers, allow_304=True)
    releases_out: dict[str, Any] = dict(prev_releases)
    if rel_res.get("etag"):
        new_etags["releases"] = rel_res["etag"]
    if rel_res.get("not_modified"):
        pass
    elif rel_res.get("ok") and isinstance(rel_res.get("data"), list):
        best: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
        for item in rel_res["data"]:
            if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
                continue
            tag = str(item.get("tag_name") or "").strip()
            for prefix, key in (("cli/v", "cli"), ("sdk/v", "sdk"), ("node/v", "node")):
                if tag.startswith(prefix):
                    ver = tag[len(prefix):]
                    sv = _parse_semver(ver)
                    if sv and (key not in best or sv > best[key][0]):
                        best[key] = (
                            sv,
                            {
                                "tag": tag,
                                "version": ver,
                                "published_at": item.get("published_at"),
                                "html_url": item.get("html_url"),
                            },
                        )
        for key, (_, info) in best.items():
            releases_out[key] = info
    else:
        errors.append(f"releases:{rel_res.get('error') or 'fetch_failed'}")

    # 2. Official npm registry latest versions
    npm_out: dict[str, Any] = dict(prev_npm)
    for role, pkg_name in npm_pkgs.items():
        if not isinstance(pkg_name, str) or not pkg_name.strip():
            continue
        encoded = urllib.parse.quote(pkg_name.strip(), safe="@/")
        npm_url = f"https://registry.npmjs.org/{encoded}/latest"
        n_res = http_json_request(npm_url, timeout=timeout)
        if n_res.get("ok") and isinstance(n_res.get("data"), dict):
            ver = str(n_res["data"].get("version") or "").strip()
            if _parse_semver(ver):
                npm_out[str(role)] = {
                    "package": pkg_name.strip(),
                    "version": ver,
                    "url": f"https://www.npmjs.com/package/{pkg_name.strip()}",
                }
        else:
            errors.append(f"npm:{role}:{n_res.get('error') or 'fetch_failed'}")

    # 3. Whitelisted official issues (ONLY structured metadata; titles come from local policy.json, NEVER external body!)
    issues_out: list[dict[str, Any]] = []
    for spec in tracked_issues:
        if not isinstance(spec, dict):
            continue
        num = _safe_int(spec.get("number"))
        if num is None or num <= 0:
            continue
        etag_key = f"issue:{num}"
        i_headers = dict(gh_headers)
        if etags.get(etag_key):
            i_headers["If-None-Match"] = str(etags[etag_key])
        i_url = f"https://api.github.com/repos/{repo}/issues/{num}"
        i_res = http_json_request(i_url, timeout=timeout, extra_headers=i_headers, allow_304=True)
        if i_res.get("etag"):
            new_etags[etag_key] = i_res["etag"]
        prev_item = prev_issues_map.get(num) or {}
        if i_res.get("not_modified") and prev_item:
            issues_out.append(
                {
                    "number": num,
                    "category": str(spec.get("category") or "general"),
                    "title_zh": str(spec.get("title_zh") or f"Issue #{num}"),
                    "title_en": str(spec.get("title_en") or f"Issue #{num}"),
                    "state": prev_item.get("state") or "unknown",
                    "updated_at": prev_item.get("updated_at"),
                    "comments": prev_item.get("comments"),
                    "html_url": f"https://github.com/{repo}/issues/{num}",
                }
            )
        elif i_res.get("ok") and isinstance(i_res.get("data"), dict):
            idata = i_res["data"]
            issues_out.append(
                {
                    "number": num,
                    "category": str(spec.get("category") or "general"),
                    "title_zh": str(spec.get("title_zh") or f"Issue #{num}"),
                    "title_en": str(spec.get("title_en") or f"Issue #{num}"),
                    "state": str(idata.get("state") or "unknown").lower(),
                    "updated_at": idata.get("updated_at"),
                    "comments": _safe_int(idata.get("comments")),
                    "html_url": f"https://github.com/{repo}/issues/{num}",
                }
            )
        else:
            errors.append(f"issue:{num}:{i_res.get('error') or 'fetch_failed'}")
            issues_out.append(
                {
                    "number": num,
                    "category": str(spec.get("category") or "general"),
                    "title_zh": str(spec.get("title_zh") or f"Issue #{num}"),
                    "title_en": str(spec.get("title_en") or f"Issue #{num}"),
                    "state": prev_item.get("state") or "unavailable",
                    "updated_at": prev_item.get("updated_at"),
                    "comments": prev_item.get("comments"),
                    "html_url": f"https://github.com/{repo}/issues/{num}",
                }
            )

    base_payload = {
        "schema_version": "1.0.0",
        "repo": repo,
        "fetched_at_utc": utc_now_iso(),
        "degraded": bool(errors),
        "errors": errors,
        "releases": releases_out,
        "npm": npm_out,
        "issues": issues_out,
    }
    enriched = _enrich_compat(base_payload, cache_hit=False)
    if isinstance(state, dict):
        state["upstream_cache"] = {
            "fetched_at_epoch": now_epoch,
            "etags": new_etags,
            "data": base_payload,
        }
    return enriched


def ingest_directory_records(
    directory: dict[str, Any],
    payload: Any,
    hash_to_slug: dict[str, str],
    *,
    port_allowlist: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Normalize records from heterogeneous community directory schemas."""
    kind = directory.get("kind", "miners_api")
    source_id = str(directory.get("id") or "community")
    operator_default = str(directory.get("operator") or source_id)
    records: list[dict[str, Any]] = []
    onchain_by_addr: dict[str, dict[str, Any]] = {}

    if not isinstance(payload, (dict, list)):
        return records, onchain_by_addr

    if kind == "trackingport_api" and isinstance(payload, dict):
        items = payload.get("miners") if isinstance(payload.get("miners"), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            addr = str(item.get("address") or "").strip()
            stats = {
                "settled_24h": _safe_int(item.get("settled24h")),
                "opened_24h": _safe_int(item.get("opened24h")),
                "settled_6h": _safe_int(item.get("settled6h")),
                "accept_rate_24h": _safe_float(item.get("acceptRate24h")),
                "done_rate_24h": _safe_float(item.get("doneRate24h")),
                "success_rate_24h": _safe_float(item.get("successRate24h")),
                "outcomes_24h": item.get("outcomes24h")
                if isinstance(item.get("outcomes24h"), dict)
                else None,
            }
            if addr and SS58_RE.match(addr):
                onchain_by_addr[addr] = stats

            endpoint = normalize_public_https_endpoint(
                item.get("endpoint"), port_allowlist=port_allowlist
            )
            if not endpoint:
                continue
            records.append(
                {
                    "endpoint": endpoint,
                    "miner": addr if SS58_RE.match(addr) else None,
                    "model": str(item.get("latestModel") or "").strip() or None,
                    "min_escrow_flop": None,
                    "max_turns": None,
                    "max_duration_seconds": None,
                    "reported_ready": None,
                    "has_active_offer": False,
                    "gpu": None,
                    "operator": None,
                    "source": source_id,
                    "onchain": stats,
                }
            )
        return records, onchain_by_addr

    if kind == "session_offers_api":
        items = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return records, onchain_by_addr
        for item in items:
            if not isinstance(item, dict):
                continue
            offer = item.get("offer") if isinstance(item.get("offer"), dict) else {}
            endpoint = normalize_public_https_endpoint(
                item.get("endpoint") or offer.get("endpoint"),
                port_allowlist=port_allowlist,
            )
            if not endpoint:
                continue
            addr = str(offer.get("miner") or item.get("miner") or "").strip()
            mhash = _clean_hex(offer.get("modelHash") or item.get("modelHash"))
            model = str(item.get("model") or item.get("modelSlug") or "").strip() or hash_to_slug.get(
                mhash
            )
            min_escrow = parse_escrow_to_flop(offer.get("minEscrow"), already_flop=False)
            records.append(
                {
                    "endpoint": endpoint,
                    "miner": addr if SS58_RE.match(addr) else None,
                    "model": model,
                    "min_escrow_flop": min_escrow,
                    "max_turns": _safe_int(offer.get("maxTurns")),
                    "max_duration_seconds": _safe_int(offer.get("maxDuration")),
                    "reported_ready": True,
                    "has_active_offer": True,
                    "gpu": None,
                    "operator": operator_default,
                    "source": source_id,
                    "onchain": None,
                }
            )
        return records, onchain_by_addr

    # Default: miners_api (tensormesh, jiweiqi168, tayadesu, collectif-flop, etc.)
    if isinstance(payload, dict):
        items = payload.get("data")
        if not isinstance(items, list) or not items:
            items = payload.get("miners")
    else:
        items = payload
    if not isinstance(items, list):
        return records, onchain_by_addr

    for item in items:
        if not isinstance(item, dict):
            continue
        endpoint = normalize_public_https_endpoint(
            item.get("endpoint"), port_allowlist=port_allowlist
        )
        if not endpoint:
            continue
        addr = str(item.get("miner") or item.get("address") or "").strip()
        mhash = _clean_hex(item.get("modelHash"))
        model = str(item.get("model") or "").strip() or hash_to_slug.get(mhash)
        min_escrow = parse_escrow_to_flop(item.get("minEscrowFlop"), already_flop=True)
        if min_escrow is None and "minEscrow" in item:
            min_escrow = parse_escrow_to_flop(item.get("minEscrow"), already_flop=False)
        ready_val = item.get("ready")
        if ready_val is None:
            ready_val = item.get("workerReady")
        records.append(
            {
                "endpoint": endpoint,
                "miner": addr if SS58_RE.match(addr) else None,
                "model": model,
                "min_escrow_flop": min_escrow,
                "max_turns": _safe_int(item.get("maxTurns")),
                "max_duration_seconds": _safe_int(item.get("maxDurationSeconds")),
                "reported_ready": bool(ready_val) if isinstance(ready_val, bool) else None,
                "has_active_offer": False,
                "gpu": str(item.get("gpu")).strip() if item.get("gpu") else None,
                "operator": str(item.get("operator") or operator_default),
                "source": source_id,
                "onchain": None,
            }
        )
    return records, onchain_by_addr


def merge_miner_candidates(
    records: list[dict[str, Any]],
    onchain_by_addr: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Deduplicate miner endpoints across directories and enrich with on-chain stats."""
    by_endpoint: dict[str, dict[str, Any]] = {}
    for rec in records:
        ep = rec["endpoint"]
        if ep not in by_endpoint:
            by_endpoint[ep] = {
                "endpoint": ep,
                "miner": rec.get("miner"),
                "model": rec.get("model"),
                "min_escrow_flop": rec.get("min_escrow_flop"),
                "max_turns": rec.get("max_turns"),
                "max_duration_seconds": rec.get("max_duration_seconds"),
                "reported_ready": rec.get("reported_ready"),
                "has_active_offer": bool(rec.get("has_active_offer", False)),
                "gpu": rec.get("gpu"),
                "operator": rec.get("operator"),
                "sources": [rec["source"]],
                "onchain": rec.get("onchain"),
            }
            continue

        cur = by_endpoint[ep]
        if rec["source"] not in cur["sources"]:
            cur["sources"].append(rec["source"])
        if not cur["miner"] and rec.get("miner"):
            cur["miner"] = rec["miner"]
        if not cur["model"] and rec.get("model"):
            cur["model"] = rec["model"]
        if rec.get("min_escrow_flop") is not None and (
            cur["min_escrow_flop"] is None or rec["min_escrow_flop"] < cur["min_escrow_flop"]
        ):
            cur["min_escrow_flop"] = rec["min_escrow_flop"]
        if not cur["max_turns"] and rec.get("max_turns"):
            cur["max_turns"] = rec["max_turns"]
        if not cur["max_duration_seconds"] and rec.get("max_duration_seconds"):
            cur["max_duration_seconds"] = rec["max_duration_seconds"]
        if cur["reported_ready"] is None and rec.get("reported_ready") is not None:
            cur["reported_ready"] = rec["reported_ready"]
        if rec.get("has_active_offer"):
            cur["has_active_offer"] = True
        if not cur["gpu"] and rec.get("gpu"):
            cur["gpu"] = rec["gpu"]
        if not cur["operator"] and rec.get("operator"):
            cur["operator"] = rec["operator"]
        if not cur["onchain"] and rec.get("onchain"):
            cur["onchain"] = rec["onchain"]

    merged = list(by_endpoint.values())
    for item in merged:
        addr = item.get("miner")
        if addr and not item.get("onchain") and addr in onchain_by_addr:
            item["onchain"] = onchain_by_addr[addr]
        item["sources"] = sorted(item["sources"])
    return merged


def classify_offer_error(http_status: int | None, error_text: str) -> str:
    """Distinguish 429 rate limits, explicit capacity saturation, generic 503 maintenance, and other errors."""
    lower = (error_text or "").lower()
    if http_status == 429 or "rate limit" in lower or "too many requests" in lower:
        return "rate_limited"
    if any(kw in lower for kw in CAPACITY_ERROR_KEYWORDS):
        return "no_capacity"
    if http_status == 503:
        return "service_unavailable"
    return "unavailable"


def run_batch_crypto_verify(
    genesis_hash: str,
    finalized_block: int | None,
    info_jobs: list[dict[str, Any]],
    offer_jobs: list[dict[str, Any]],
    *,
    verifier_script: Path = VERIFY_CRYPTO_SCRIPT,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run batch sr25519 verification via official @flop-labs/sdk@0.17.1 Node helper."""
    if not verifier_script.exists():
        return {"ok": False, "error": "verifier_script_missing", "info_proofs": {}, "offers": {}}
    if not info_jobs and not offer_jobs:
        return {"ok": True, "sdk_version": "0.17.1", "info_proofs": {}, "offers": {}}

    payload = {
        "genesis_hash": _clean_hex(genesis_hash),
        "finalized_block": finalized_block,
        "info_proofs": info_jobs,
        "offers": offer_jobs,
    }
    try:
        proc = subprocess.run(
            ["node", str(verifier_script)],
            input=json.dumps(payload, separators=(",", ":")),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return {"ok": False, "error": f"verifier_exec_error:{exc}", "info_proofs": {}, "offers": {}}

    if proc.returncode != 0:
        err_snip = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()[:200]
        return {"ok": False, "error": err_snip, "info_proofs": {}, "offers": {}}

    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"verifier_bad_json:{exc}", "info_proofs": {}, "offers": {}}
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        return {
            "ok": False,
            "error": str((parsed or {}).get("error") or "verifier_failed"),
            "info_proofs": {},
            "offers": {},
        }
    return parsed


def compute_route_eligibility(
    miner: dict[str, Any],
    *,
    finalized_head_trusted: bool = True,
    dust_floor_flop: float = DUST_ESCROW_FLOOR_FLOP,
) -> tuple[bool, list[str]]:
    """Single source of truth for whether FlopPulse may emit a runnable direct-session payment command."""
    reasons: list[str] = []
    if not finalized_head_trusted:
        reasons.append("finalized_head_untrusted")

    probe = miner.get("probe") if isinstance(miner.get("probe"), dict) else {}
    if not probe.get("probed"):
        reasons.append("not_probed")
    else:
        if probe.get("miner_matches_expected") is False or probe.get("identity_mismatch"):
            reasons.append("proof_identity_mismatch")
        if probe.get("crypto_verified") is not True:
            reasons.append("proof_not_crypto_verified")
        if probe.get("verified") is not True:
            reasons.append("proof_not_verified")

    op = miner.get("offer_probe") if isinstance(miner.get("offer_probe"), dict) else {}
    if not op:
        reasons.append("offer_not_probed")
    else:
        if op.get("status") != "available" or op.get("available") is not True:
            reasons.append(f"offer_{op.get('status') or 'unavailable'}")
        if op.get("crypto_verified") is not True:
            reasons.append("offer_not_crypto_verified")
        if op.get("expired") is True:
            reasons.append("offer_expired")
        elif op.get("expired") is not False:
            reasons.append("offer_expiry_unverified")
        if op.get("miner_matches_expected") is False:
            reasons.append("offer_identity_mismatch")
        if op.get("cross_artifact_match") is not True:
            reasons.append("cross_artifact_mismatch")

    escrow = _safe_float(miner.get("min_escrow_flop"))
    if miner.get("dust_quote_warning") or escrow is None or escrow < dust_floor_flop:
        reasons.append("dust_or_missing_escrow")
    if not miner.get("miner") or not miner.get("endpoint") or not miner.get("model"):
        reasons.append("missing_routing_fields")

    # Deduplicate preserving order
    deduped = list(dict.fromkeys(reasons))
    return (len(deduped) == 0, deduped)


def derive_verification_tier(miner: dict[str, Any]) -> str:
    """Classify miner into explicit trust tiers (rejects identity mismatches & unverified expiries)."""
    probe = miner.get("probe") or {}
    if not probe.get("probed"):
        return "unprobed"
    if probe.get("miner_matches_expected") is False or probe.get("identity_mismatch"):
        return "identity_mismatch"
    if not probe.get("verified"):
        return "failed"
    if probe.get("crypto_verified") is not True:
        return "format_only"

    op = miner.get("offer_probe") if isinstance(miner.get("offer_probe"), dict) else {}
    if op.get("status") == "identity_mismatch" or op.get("miner_matches_expected") is False:
        return "identity_mismatch"
    if op.get("cross_artifact_match") is False:
        return "identity_mismatch"

    route_flag = miner.get("route_eligible")
    offer_ok = (
        op.get("status") == "available"
        and op.get("crypto_verified") is True
        and op.get("expired") is not True
        and (route_flag is not False)
    )
    onchain = miner.get("onchain") or {}
    settled = _safe_int(onchain.get("settled_24h")) or 0
    if offer_ok and settled > 0:
        return "settled_verified"
    if offer_ok:
        return "offer_verified"
    return "identity_verified"


def probe_miner_info_proof(
    endpoint: str,
    *,
    expected_genesis: str = TESTNET_GENESIS_HASH,
    timeout: float = 5.5,
) -> dict[str, Any]:
    """Actively probe POST /session/info-proof with a fresh 64-char hex challenge."""
    challenge = secrets.token_hex(32)
    url = f"{endpoint}/session/info-proof"
    res = http_json_request(url, method="POST", payload={"challenge": challenge}, timeout=timeout)

    if not res["ok"] or not isinstance(res["data"], dict):
        return {
            "probed": True,
            "verified": False,
            "crypto_verified": False,
            "ready": False,
            "http_status": res["http_status"],
            "latency_ms": res["latency_ms"],
            "genesis_match": False,
            "signature_present": False,
            "account_ss58": None,
            "miner_matches_expected": None,
            "proof_version": None,
            "model_slug": None,
            "registry_model": None,
            "precision": None,
            "image_version": None,
            "error": res["error"] or "non-JSON response",
        }

    data = res["data"]
    genesis = _clean_hex(data.get("genesis_hash"))
    genesis_match = genesis == _clean_hex(expected_genesis)
    sig = str(data.get("signature") or "").strip()
    sig_present = _is_nonzero_hex_sig(sig, 128)
    ready = bool(data.get("ready") is True)
    mid = data.get("model_identity") if isinstance(data.get("model_identity"), dict) else {}
    img = data.get("image") if isinstance(data.get("image"), dict) else {}
    prec_code = _safe_int(mid.get("precision"))
    proof_ver = 2 if isinstance(data.get("backend"), dict) else 1

    format_ok = ready and genesis_match and sig_present
    out: dict[str, Any] = {
        "probed": True,
        "verified": format_ok,
        "crypto_verified": None if format_ok else False,
        "ready": ready,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "genesis_match": genesis_match,
        "signature_present": sig_present,
        "account_ss58": None,
        "miner_matches_expected": None,
        "proof_version": proof_ver,
        "model_slug": str(mid.get("requested_slug") or "").strip() or None,
        "registry_model": str(mid.get("registry_model") or "").strip() or None,
        "precision": PRECISION_LABELS.get(prec_code, None) if prec_code is not None else None,
        "image_version": str(img.get("version") or "").strip() or None,
        "error": None
        if format_ok
        else (
            "genesis_mismatch"
            if not genesis_match
            else ("not_ready" if not ready else "invalid_or_zero_signature")
        ),
    }
    if format_ok:
        out["_challenge"] = challenge
        out["_raw_proof"] = data
    return out


def probe_miner_offer(
    endpoint: str,
    *,
    timeout: float = 4.5,
    dust_floor_flop: float = DUST_ESCROW_FLOOR_FLOP,
) -> dict[str, Any]:
    """Actively probe POST /session/offer for live minEscrow, capacity, and duration limits."""
    url = f"{endpoint}/session/offer"
    res = http_json_request(url, method="POST", payload={}, timeout=timeout)

    if not res["ok"] or not isinstance(res["data"], dict):
        err_text = str(res.get("error") or "offer_unavailable")
        status = classify_offer_error(res.get("http_status"), err_text)
        return {
            "probed": True,
            "status": status,
            "available": False,
            "no_capacity": status == "no_capacity",
            "rate_limited": status == "rate_limited",
            "dust_quote": False,
            "crypto_verified": None,
            "expired": None,
            "http_status": res["http_status"],
            "latency_ms": res["latency_ms"],
            "miner": None,
            "min_escrow_flop": None,
            "max_duration_blocks": None,
            "max_duration_seconds": None,
            "max_turns": None,
            "expiry_block": None,
            "signature_present": False,
            "error": err_text[:180],
        }

    data = res["data"]
    if data.get("error"):
        err_text = str(data.get("error"))
        status = classify_offer_error(res.get("http_status"), err_text)
        return {
            "probed": True,
            "status": status,
            "available": False,
            "no_capacity": status == "no_capacity",
            "rate_limited": status == "rate_limited",
            "dust_quote": False,
            "crypto_verified": None,
            "expired": None,
            "http_status": res["http_status"],
            "latency_ms": res["latency_ms"],
            "miner": None,
            "min_escrow_flop": None,
            "max_duration_blocks": None,
            "max_duration_seconds": None,
            "max_turns": None,
            "expiry_block": None,
            "signature_present": False,
            "error": err_text[:180],
        }

    offer = data.get("offer") if isinstance(data.get("offer"), dict) else data
    sig = str(
        data.get("minerSignature")
        or data.get("signature")
        or offer.get("signature")
        or ""
    ).strip()
    sig_present = _is_nonzero_hex_sig(sig, 128)

    min_escrow = parse_atoms_to_flop(offer.get("minEscrow"))
    if min_escrow is None:
        min_escrow = parse_escrow_to_flop(
            offer.get("min_escrow_flop") or offer.get("min_escrow") or offer.get("minEscrow"),
            already_flop=False,
        )
    max_dur_blocks = _safe_int(offer.get("maxDuration") or offer.get("max_duration"))
    max_dur_sec = (
        round(max_dur_blocks * APPROX_BLOCK_TIME_SECONDS)
        if max_dur_blocks and max_dur_blocks > 0
        else None
    )
    max_turns = _safe_int(offer.get("maxTurns") or offer.get("max_turns"))
    expiry = _safe_int(offer.get("expiry") or offer.get("expiryBlock") or offer.get("expiry_block"))
    raw_miner = str(offer.get("miner") or offer.get("miner_address") or "").strip()
    miner_ss58 = raw_miner if SS58_RE.match(raw_miner) else None

    if min_escrow is None or min_escrow <= 0 or not sig_present:
        return {
            "probed": True,
            "status": "invalid_signature" if not sig_present else "unavailable",
            "available": False,
            "no_capacity": False,
            "rate_limited": False,
            "dust_quote": False,
            "crypto_verified": False if not sig_present else None,
            "expired": None,
            "http_status": res["http_status"],
            "latency_ms": res["latency_ms"],
            "miner": miner_ss58,
            "min_escrow_flop": min_escrow,
            "max_duration_blocks": max_dur_blocks if max_dur_blocks and max_dur_blocks > 0 else None,
            "max_duration_seconds": max_dur_sec,
            "max_turns": max_turns if max_turns and max_turns > 0 else None,
            "expiry_block": expiry if expiry and expiry > 0 else None,
            "signature_present": sig_present,
            "error": "invalid_or_zero_signature" if not sig_present else "incomplete_offer_quote",
        }

    is_dust = min_escrow < dust_floor_flop
    out: dict[str, Any] = {
        "probed": True,
        "status": "dust_quote" if is_dust else "available",
        "available": not is_dust,
        "no_capacity": False,
        "rate_limited": False,
        "dust_quote": is_dust,
        "crypto_verified": None,
        "expired": None,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "miner": miner_ss58,
        "min_escrow_flop": min_escrow,
        "max_duration_blocks": max_dur_blocks if max_dur_blocks and max_dur_blocks > 0 else None,
        "max_duration_seconds": max_dur_sec,
        "max_turns": max_turns if max_turns and max_turns > 0 else None,
        "expiry_block": expiry if expiry and expiry > 0 else None,
        "signature_present": sig_present,
        "error": "dust_escrow_below_floor" if is_dust else None,
    }
    out["_raw_offer"] = data
    return out


def compute_health_score(miner: dict[str, Any]) -> int:
    """Compute a 0–100 routing health score combining live proof, live offer, 24h done rate, and G_n/FLOP."""
    probe = miner.get("probe") or {}
    if not probe.get("verified"):
        return 0

    score = 35.0
    lat = _safe_float(probe.get("latency_ms"))
    if lat is not None:
        if lat <= 250:
            score += 12.0
        elif lat <= 600:
            score += 9.0
        elif lat <= 1200:
            score += 6.0
        elif lat <= 2500:
            score += 3.0

    onchain = miner.get("onchain") or {}
    dr = _safe_float(onchain.get("done_rate_24h"))
    sr = _safe_float(onchain.get("success_rate_24h"))
    settled = _safe_int(onchain.get("settled_24h")) or 0

    if dr is not None and sr is not None:
        reliability = 0.65 * max(0.0, min(1.0, dr)) + 0.35 * max(0.0, min(1.0, sr))
        score += reliability * 25.0
    elif dr is not None:
        score += max(0.0, min(1.0, dr)) * 25.0
    elif sr is not None:
        score += max(0.0, min(1.0, sr)) * 22.0

    if settled > 0:
        score += min(8.0, math.log10(1.0 + settled) * 3.2)

    offer_probe = miner.get("offer_probe") if isinstance(miner.get("offer_probe"), dict) else {}
    offer_status = offer_probe.get("status")
    if offer_status == "available":
        score += 12.0
    elif offer_status == "no_capacity":
        score -= 8.0
    elif offer_status == "dust_quote" or miner.get("dust_quote_warning"):
        score -= 10.0
    elif miner.get("has_active_offer"):
        score += 6.0

    gn_per_flop = _safe_float(miner.get("gn_per_flop_index"))
    if gn_per_flop is not None and not miner.get("dust_quote_warning"):
        if gn_per_flop >= 50.0:
            score += 8.0
        elif gn_per_flop >= 25.0:
            score += 6.0
        elif gn_per_flop >= 12.0:
            score += 3.0

    min_escrow = _safe_float(miner.get("min_escrow_flop"))
    if (
        min_escrow is not None
        and DUST_ESCROW_FLOOR_FLOP <= min_escrow <= STARTER_SAFE_MAX_ESCROW_FLOP
        and not miner.get("dust_quote_warning")
    ):
        score += 4.0

    return max(0, min(100, round(score)))


def build_cli_command(miner: dict[str, Any], *, starter: bool = False) -> str | None:
    """Construct verified `flop` direct-session command ONLY for strictly `route_eligible` miners.

    Never emits `--via auto` or runnable payment commands for unverified, mismatched, full,
    rate-limited, dust, expired, or untrusted-head endpoints.
    """
    if miner.get("route_eligible") is not True:
        return None
    addr = miner.get("miner")
    ep = miner.get("endpoint")
    model = miner.get("model")
    if not addr or not ep or not model:
        return None
    min_escrow = _safe_float(miner.get("min_escrow_flop"))
    if (
        min_escrow is None
        or min_escrow < DUST_ESCROW_FLOOR_FLOP
        or bool(miner.get("dust_quote_warning"))
    ):
        return None

    if starter:
        if min_escrow <= STARTER_SAFE_MAX_ESCROW_FLOP:
            max_flop = max(0.5, min_escrow)
        else:
            max_flop = min_escrow
    else:
        max_flop = max(DUST_ESCROW_FLOOR_FLOP, min_escrow)
    max_flop_str = f"{max_flop:.2f}".rstrip("0").rstrip(".")

    offer_dur = _safe_int(miner.get("max_duration_seconds"))
    if offer_dur is not None and 0 < offer_dur <= 600:
        max_duration = offer_dur
    else:
        max_duration = 1200

    rec_tokens = _safe_int(miner.get("recommended_max_tokens")) or recommended_safe_max_tokens(
        model, _safe_int(miner.get("gn_per_token"))
    )
    wallet_flag = " --new-wallet" if starter else ""
    return (
        f"flop --network testnet session run{wallet_flag} "
        f"--miner {addr} "
        f"--endpoint {ep} "
        f"--model {model} "
        f"--max-flop {max_flop_str} "
        f"--max-tokens {rec_tokens} "
        f"--max-duration {max_duration} "
        f"--via offer "
        f'--prompt "Summarize Proof of Inference in two concise sentences."'
    )


def _monthly_pv_factor(annual_rate: float, years: float, tranches_per_year: int = 12) -> float:
    n = max(1, round(years * tranches_per_year))
    total = sum((1.0 + annual_rate) ** (-k / tranches_per_year) for k in range(1, n + 1))
    return total / n


def build_roi_model_constants() -> dict[str, Any]:
    """Embed exact protocol & unlock PV constants aligned with flop_roi_model.py."""
    unlock_specs = {
        "conservative": {
            "annual_discount_rate": 0.60,
            "miner_unlock_years": 2.0,
            "miner_execution_haircut": 0.45,
            "agent_spend_years": 1.5,
            "agent_compute_utility_factor": 0.15,
            "validator_operational_haircut": 0.25,
        },
        "base": {
            "annual_discount_rate": 0.35,
            "miner_unlock_years": 1.5,
            "miner_execution_haircut": 0.25,
            "agent_spend_years": 1.0,
            "agent_compute_utility_factor": 0.45,
            "validator_operational_haircut": 0.15,
        },
        "optimistic": {
            "annual_discount_rate": 0.18,
            "miner_unlock_years": 1.0,
            "miner_execution_haircut": 0.10,
            "agent_spend_years": 0.5,
            "agent_compute_utility_factor": 0.80,
            "validator_operational_haircut": 0.05,
        },
    }

    unlock_pv: dict[str, dict[str, float]] = {"miner": {}, "agent": {}, "validator": {}}
    for profile, p in unlock_specs.items():
        r = p["annual_discount_rate"]
        m_ann = _monthly_pv_factor(r, p["miner_unlock_years"])
        a_ann = _monthly_pv_factor(r, p["agent_spend_years"])
        v_ann = _monthly_pv_factor(r, 10.0)
        unlock_pv["miner"][profile] = round(
            0.25 + 0.75 * (1.0 - p["miner_execution_haircut"]) * m_ann, 6
        )
        unlock_pv["agent"][profile] = round(
            (0.25 + 0.75 * p["agent_compute_utility_factor"]) * a_ann, 6
        )
        unlock_pv["validator"][profile] = round(
            (1.0 - p["validator_operational_haircut"]) * v_ann, 6
        )

    return {
        "genesis_airdrop_total_flop": 4_400_000_000,
        "miner_pool_flop": 1_200_000_000,
        "agent_pool_flop": 1_200_000_000,
        "validator_pool_flop": 1_200_000_000,
        "ecosystem_reserve_flop": 800_000_000,
        "year_10_total_supply_flop": 18_090_000_000,
        "tge_initial_float_flop": 459_000_000,
        "faq_reference_price_usd": 0.10,
        "voucher_start_block": 448_897,
        "voucher_start_date": "2026-11-30",
        "campaign_expires_utc": "2027-02-28T06:51:00Z",
        "default_scoring_days": 90,
        "testnet_max_days": 90,
        "network_avg_h100e_per_miner": round(226.02 / 364.0, 6),
        "go_roi_multiple_threshold": 1.5,
        "unlock_pv_factors": unlock_pv,
        "hardware_presets": [
            {
                "id": "cloud_a4000_16gb",
                "label_zh": "云端 1x A4000 16GB ($0.17/hr, qwen3-1.7b, 0.15 H100e)",
                "label_en": "Cloud 1x A4000 16GB ($0.17/hr, qwen3-1.7b, 0.15 H100e)",
                "gpu_hourly_usd": 0.17,
                "watchdog_hourly_usd": 0.0,
                "gpu_count": 1,
                "h100e_weight": 0.15,
                "testnet_supported": True,
                "note_zh": "@mycndota 12/6 基准：$4.08/天；但 12/9 新规按 G_n 计分后 1.7B 仅 4 G_n/tok，且面临私密 32B 算力集中与追溯重算不确定性",
                "note_en": "@mycndota Dec 6 benchmark: $4.08/day; note Dec 9 G_n rule gives 1.7B only 4 G_n/tok amid concentrated 32B clusters & retroactive uncertainty",
            },
            {
                "id": "owned_idle_4090",
                "label_zh": "自有闲置 >=16GB NVIDIA Linux (仅电费)",
                "label_en": "Owned Idle >=16GB NVIDIA Linux (Power Only)",
                "gpu_hourly_usd": 0.042,
                "watchdog_hourly_usd": 0.0,
                "gpu_count": 1,
                "h100e_weight": 0.35,
                "testnet_supported": True,
                "note_zh": "350W @ $0.12/kWh = $1.008/天；12/9 新规下 14B 需 >=28GB VRAM（32B-FP8 需 >=32GB），需综合评估 2h 审计罚没风险",
                "note_en": "350W @ $0.12/kWh = $1.008/day; under Dec 9 rules 14B requires >=28GB VRAM (32B-FP8 >=32GB); weigh 2h audit slashing risk",
            },
            {
                "id": "spheron_a6000_live_gn",
                "label_zh": "Spheron 单卡 A6000 + 值守机 (gpus.flop 实测 0.15x)",
                "label_en": "Spheron 1x A6000 + Watchdog (Live 0.15 H100e)",
                "gpu_hourly_usd": 0.5555,
                "watchdog_hourly_usd": 0.12,
                "gpu_count": 1,
                "h100e_weight": 0.15,
                "testnet_supported": True,
                "note_zh": "Ampere A6000 非原生 FP8（跑 32B-FP8 仅约 7 tok/s 易撞 60s 轮次超时）；云卡须严格守住 >=1.5x 安全边际",
                "note_en": "Ampere A6000 lacks native FP8 (~7 tok/s on 32B-FP8, risking 60s turn timeouts); require >=1.5x margin before renting",
            },
            {
                "id": "spheron_a6000_proxy",
                "label_zh": "Spheron 单卡 A6000 + 值守机 (0.30x 代理基准)",
                "label_en": "Spheron 1x A6000 + Watchdog (0.30 H100e Proxy)",
                "gpu_hourly_usd": 0.5555,
                "watchdog_hourly_usd": 0.12,
                "gpu_count": 1,
                "h100e_weight": 0.30,
                "testnet_supported": True,
                "note_zh": "@mycndota 实测成本 $0.5555/hr + $0.12/hr 值守 = $16.212/天",
                "note_en": "@mycndota measured $0.5555/hr + $0.12/hr watchdog = $16.212/day",
            },
            {
                "id": "mycndota_dual_a6000",
                "label_zh": "@mycndota 实测双卡栈 (2x A6000 + 值守机)",
                "label_en": "@mycndota Dual A6000 Stack (2x A6000 + Watchdog)",
                "gpu_hourly_usd": 0.5555,
                "watchdog_hourly_usd": 0.12,
                "gpu_count": 2,
                "h100e_weight": 0.30,
                "testnet_supported": True,
                "note_zh": "实测 m1($0.576) + m2($0.535) + 值守($0.12) = $29.544/天",
                "note_en": "Measured m1($0.576) + m2($0.535) + watchdog($0.12) = $29.544/day",
            },
            {
                "id": "cloud_h100_monthly",
                "label_zh": "云端 H100 80GB 包月 (1.00 H100e)",
                "label_en": "Cloud H100 80GB Monthly (1.00 H100e)",
                "gpu_hourly_usd": 2.9903,
                "watchdog_hourly_usd": 0.0,
                "gpu_count": 1,
                "h100e_weight": 1.00,
                "testnet_supported": True,
                "note_zh": "$71.77/天 ($6,028/84天)，前置现金流压力最大",
                "note_en": "$71.77/day ($6,028/84d), highest upfront cash burn",
            },
            {
                "id": "cloud_mi300x_blocked",
                "label_zh": "AMD MI300X (测试网 ROCm 不可运行 — 仅理论参考)",
                "label_en": "AMD MI300X (Testnet ROCm Blocked — Ref Only)",
                "gpu_hourly_usd": 1.9903,
                "watchdog_hourly_usd": 0.0,
                "gpu_count": 1,
                "h100e_weight": 1.32,
                "testnet_supported": False,
                "note_zh": "官方矿工镜像强制 NVIDIA CUDA，gpus.flop.finance 标注 blocked (#296)",
                "note_en": "Official miner pack requires NVIDIA CUDA; gpus.flop.finance marks blocked (#296)",
            },
        ],
    }


def select_probe_targets(
    candidates: list[dict[str, Any]],
    max_probes: int,
    *,
    registry_by_slug: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Prioritize high-G_n, actively settling, and offer-bearing endpoints when capping probe count."""
    reg = registry_by_slug or {}

    def _model_tier(model_slug: str | None) -> int:
        slug = _normalize_model_slug(model_slug)
        if not slug:
            return 2
        gn = (reg.get(slug) or {}).get("gn_per_token")
        if gn is None:
            gn = MODEL_GN_PER_TOKEN.get(slug)
        if gn is not None and gn >= 30:
            return 0  # High-G_n tier: 32B-FP8 (66), 27B (52), DeepSeek (33), 14B (30)
        if gn is not None and gn >= 15:
            return 1  # Mid tier: 8B / 7B
        return 2  # Low G_n / MoE (<= 9) or unknown

    def priority_key(c: dict[str, Any]) -> tuple[int, int, int, int, int, int, str]:
        sources = set(c.get("sources") or [])
        # Always include explicitly submitted operator PR / curated directory nodes in probe budget
        is_curated = 0 if (sources - {"trackingport"}) else 1
        tier = _model_tier(c.get("model"))
        onchain = c.get("onchain") or {}
        settled = _safe_int(onchain.get("settled_24h")) or 0
        has_settled = 0 if settled > 0 else 1
        starter = (
            0
            if (
                c.get("min_escrow_flop") is not None
                and DUST_ESCROW_FLOOR_FLOP <= c["min_escrow_flop"] <= STARTER_SAFE_MAX_ESCROW_FLOP
            )
            else 1
        )
        has_offer = 0 if c.get("has_active_offer") else 1
        return (is_curated, tier, has_settled, starter, has_offer, -settled, c["endpoint"])

    ordered = sorted(candidates, key=priority_key)
    return ordered[:max_probes]


def _count_raw_directory_rows(kind: str, payload: Any) -> int:
    """Count total raw records in a directory feed response prior to URL filtering/dedup."""
    if kind == "trackingport_api" and isinstance(payload, dict):
        items = payload.get("miners")
        return len(items) if isinstance(items, list) else 0
    if isinstance(payload, dict):
        items = payload.get("data")
        if not isinstance(items, list) or not items:
            items = payload.get("miners")
        return len(items) if isinstance(items, list) else 0
    if isinstance(payload, list):
        return len(payload)
    return 0


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via sibling temporary file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def build_routes_feed(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build compact read-only routes.json feed for third-party Agents and diagnostic tools."""
    gas = snapshot.get("gas_radar") or {}
    net = snapshot.get("network") or {}
    rt = net.get("runtime") or {}
    verified_routes = []
    for m in snapshot.get("miners") or []:
        probe = m.get("probe") or {}
        if not probe.get("verified"):
            continue
        op = m.get("offer_probe") if isinstance(m.get("offer_probe"), dict) else {}
        verified_routes.append(
            {
                "endpoint": m.get("endpoint"),
                "miner": m.get("miner"),
                "model": m.get("model"),
                "precision": m.get("precision"),
                "gn_per_token": m.get("gn_per_token"),
                "recommended_max_tokens": m.get("recommended_max_tokens"),
                "route_eligible": bool(m.get("route_eligible") is True),
                "route_ineligible_reasons": m.get("route_ineligible_reasons") or [],
                "registry_verified": bool(m.get("registry_verified", False)),
                "verification_tier": m.get("verification_tier"),
                "crypto_verified": probe.get("crypto_verified"),
                "latency_ms": probe.get("latency_ms"),
                "offer_status": op.get("status") if op else ("directory" if m.get("has_active_offer") else "unprobed"),
                "offer_crypto_verified": op.get("crypto_verified") if op else None,
                "cross_artifact_match": op.get("cross_artifact_match") if op else None,
                "min_escrow_flop": m.get("min_escrow_flop"),
                "max_duration_blocks": op.get("max_duration_blocks") if op else m.get("max_duration_blocks"),
                "expiry_block": op.get("expiry_block") if op else None,
                "starter_safe": m.get("starter_safe"),
                "dust_quote_warning": m.get("dust_quote_warning"),
                "gn_per_flop_index": m.get("gn_per_flop_index"),
                "health_score": m.get("health_score"),
                "settled_24h": (m.get("onchain") or {}).get("settled_24h"),
                "done_rate_24h": (m.get("onchain") or {}).get("done_rate_24h"),
                "sources": m.get("sources") or [],
            }
        )
    return {
        "schema_version": "1.1.0",
        "snapshot_id": snapshot.get("snapshot_id"),
        "generated_at_utc": snapshot.get("generated_at_utc"),
        "collector": snapshot.get("collector"),
        "finalized_block": net.get("finalized_block"),
        "finalized_hash": net.get("finalized_hash"),
        "finalized_head_trusted": bool(net.get("finalized_head_trusted", False)),
        "spec_version": rt.get("spec_version"),
        "runtime_compatibility": rt.get("compatibility"),
        "gas_radar": {
            "next_fee_multiplier": gas.get("next_fee_multiplier"),
            "tier": gas.get("tier"),
            "agent_window": gas.get("agent_window"),
            "sdk_preopen_ceiling": gas.get("sdk_preopen_ceiling", SDK_PREOPEN_FEE_CEILING),
            "est_open_channel_fee_flop": gas.get("est_open_channel_fee_flop"),
            "est_settle_fee_flop": gas.get("est_settle_fee_flop"),
        },
        "counts": net.get("summary"),
        "routes": verified_routes,
    }


def build_health_feed(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build compact health.json feed covering source health, directory discovery/probe budgets, and gas."""
    net = snapshot.get("network") or {}
    return {
        "schema_version": "1.1.0",
        "snapshot_id": snapshot.get("snapshot_id"),
        "generated_at_utc": snapshot.get("generated_at_utc"),
        "collector": snapshot.get("collector"),
        "finalized_block": net.get("finalized_block"),
        "finalized_hash": net.get("finalized_hash"),
        "finalized_head_trusted": bool(net.get("finalized_head_trusted", False)),
        "runtime": net.get("runtime"),
        "gas_radar": snapshot.get("gas_radar"),
        "source_health": snapshot.get("source_health"),
        "directories": snapshot.get("directories"),
        "summary": net.get("summary"),
    }


def compute_snapshot_id(generated_at_utc: str, payload_bytes: bytes) -> str:
    """Create a deterministic UTC-prefixed snapshot_id suitable for immutable R2 object prefixes."""
    ts = re.sub(r"[^0-9TZ]", "", generated_at_utc or utc_now_iso())
    digest = hashlib.sha256(payload_bytes).hexdigest()[:8]
    return f"{ts}-{digest}"


def build_manifest(
    snapshot: dict[str, Any],
    *,
    snapshot_id: str,
    policy: dict[str, Any] | None = None,
    upstream: dict[str, Any] | None = None,
    versioned_paths: bool = False,
) -> dict[str, Any]:
    """Build atomic manifest.json pointer for R2 / static polling frontends."""
    net = snapshot.get("network") or {}
    rt = net.get("runtime") or {}
    summary = net.get("summary") or {}
    pol = policy or {}
    safety = pol.get("routing_safety") if isinstance(pol.get("routing_safety"), dict) else {}
    prefix = f"snapshots/{snapshot_id}/" if versioned_paths else ""
    return {
        "schema_version": "1.1.0",
        "snapshot_id": snapshot_id,
        "generated_at_utc": snapshot.get("generated_at_utc"),
        "collector_version": (snapshot.get("collector") or {}).get("version", COLLECTOR_VERSION),
        "policy_version": pol.get("policy_version") or (snapshot.get("policy_meta") or {}).get("policy_version"),
        "finalized_block": net.get("finalized_block"),
        "finalized_hash": net.get("finalized_hash"),
        "finalized_head_trusted": bool(net.get("finalized_head_trusted", False)),
        "spec_version": rt.get("spec_version"),
        "runtime_compatibility": rt.get("compatibility"),
        "offer_stale_after_seconds": _safe_int(safety.get("offer_stale_after_seconds")) or 480,
        "counts": {
            "route_eligible_miners": summary.get("route_eligible_miners", 0),
            "crypto_verified_miners": summary.get("crypto_verified_miners", 0),
            "verified_ready_miners": summary.get("verified_ready_miners", 0),
            "discovered_direct_miners": summary.get("discovered_direct_miners", 0),
            "identity_mismatch_miners": summary.get("identity_mismatch_miners", 0),
        },
        "upstream_checked_at_utc": (upstream or {}).get("checked_at_utc"),
        "files": {
            "snapshot": f"{prefix}snapshot.json",
            "routes": f"{prefix}routes.json",
            "health": f"{prefix}health.json",
            "upstream": "upstream.json",
            "latest_snapshot": "snapshot.json",
            "latest_routes": "routes.json",
            "latest_health": "health.json",
        },
    }


def collect_snapshot(
    seed_path: Path,
    *,
    policy_path: Path | None = None,
    state: dict[str, Any] | None = None,
    max_probes: int = 320,
    probe_workers: int = 28,
    probe_timeout: float = 5.0,
    offer_timeout: float = 4.5,
    skip_probes: bool = False,
    skip_offer_probes: bool = False,
    skip_crypto_verify: bool = False,
) -> dict[str, Any]:
    """Run the full FlopPulse collection, cryptographic sr25519 verification, and live /session/offer pipeline."""
    seed_cfg = json.loads(seed_path.read_text(encoding="utf-8"))
    policy = load_policy(policy_path)
    compat_cfg = policy.get("compatibility") if isinstance(policy.get("compatibility"), dict) else {}
    safety_cfg = policy.get("routing_safety") if isinstance(policy.get("routing_safety"), dict) else {}
    dust_floor = _safe_float(safety_cfg.get("dust_escrow_floor_flop")) or DUST_ESCROW_FLOOR_FLOP
    starter_max = _safe_float(safety_cfg.get("starter_safe_max_escrow_flop")) or STARTER_SAFE_MAX_ESCROW_FLOP
    offer_stale_sec = _safe_int(safety_cfg.get("offer_stale_after_seconds")) or 480
    port_allowlist = (
        safety_cfg.get("non_443_port_allowlist")
        if isinstance(safety_cfg.get("non_443_port_allowlist"), list)
        else []
    )
    tested_specs = (
        compat_cfg.get("tested_runtime_spec_versions")
        if isinstance(compat_cfg.get("tested_runtime_spec_versions"), list)
        else [1014047, 1014049]
    )
    cli_tested_version = str(compat_cfg.get("cli_command_tested_version") or "0.12.0")

    genesis_hash = _clean_hex(seed_cfg.get("testnet_genesis_hash") or TESTNET_GENESIS_HASH)
    directories = seed_cfg.get("directories", [])
    seed_endpoints = seed_cfg.get("seed_endpoints", [])

    source_health: dict[str, dict[str, Any]] = {}

    # 1. Fetch official endpoints, pinned finalized RPC bundle (block+runtime+fee), & community directories concurrently
    fetch_jobs: dict[str, tuple[str, float]] = {
        key: (url, OFFICIAL_ENDPOINT_TIMEOUTS.get(key, 10.0))
        for key, url in OFFICIAL_ENDPOINTS.items()
    }
    for d in directories:
        dir_timeout = _safe_float(d.get("timeout_seconds")) or (
            4.5 if d.get("id") == "flopmesh" else 9.0
        )
        fetch_jobs[f"dir:{d['id']}"] = (d["url"], dir_timeout)

    prev_fin_block_hint = (
        _safe_int(state.get("last_finalized_block"))
        if isinstance(state, dict)
        else None
    )
    raw_results: dict[str, dict[str, Any]] = {}
    chain_bundle: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=18) as pool:
        future_map = {
            pool.submit(http_json_request, url, timeout=t): key
            for key, (url, t) in fetch_jobs.items()
        }
        chain_fut = pool.submit(
            fetch_chain_finalized_rpc,
            TESTNET_RPC_URL,
            timeout=10.0,
            min_block=prev_fin_block_hint,
        )
        future_map[chain_fut] = "rpc:chain_bundle"
        for fut in concurrent.futures.as_completed(future_map):
            key = future_map[fut]
            if key == "rpc:chain_bundle":
                chain_bundle = fut.result()
            else:
                raw_results[key] = fut.result()

    # 2. Parse official endpoints (including authoritative flopscan /api/models) & same-block pinned RPC
    fm_res = raw_results["flopscan_models"]
    registry_by_slug, registry_by_hash, ref_price_per_gn = (
        parse_flopscan_models(fm_res["data"])
        if fm_res["ok"]
        else ({}, {}, TESTNET_FLOP_PER_GN)
    )
    source_health["flopscan_models"] = {
        "url": OFFICIAL_ENDPOINTS["flopscan_models"],
        "status": "ok" if fm_res["ok"] and registry_by_slug else "degraded",
        "http_status": fm_res["http_status"],
        "latency_ms": fm_res["latency_ms"],
        "acao": fm_res["acao"],
        "item_count": len(registry_by_slug),
        "error": fm_res["error"],
    }

    gw_res = raw_results["gateway_models"]
    models, hash_to_slug = (
        parse_gateway_models(
            gw_res["data"],
            registry_by_slug=registry_by_slug,
            registry_by_hash=registry_by_hash,
        )
        if gw_res["ok"]
        else ([], {h: r["id"] for h, r in registry_by_hash.items() if r.get("id")})
    )
    gateway_models_count = len(models)
    source_health["gateway_models"] = {
        "url": OFFICIAL_ENDPOINTS["gateway_models"],
        "status": "ok" if gw_res["ok"] and gateway_models_count > 0 else "degraded",
        "http_status": gw_res["http_status"],
        "latency_ms": gw_res["latency_ms"],
        "acao": gw_res["acao"],
        "item_count": gateway_models_count,
        "error": gw_res["error"] or ("empty_gateway_model_list" if gateway_models_count == 0 else None),
    }

    if not models and registry_by_slug:
        for slug_key, reg in sorted(
            registry_by_slug.items(),
            key=lambda kv: (-(kv[1].get("gn_per_token") or 0), kv[0]),
        ):
            gn = reg.get("gn_per_token")
            price = _safe_float(reg.get("epoch_price_per_gflop_flop")) or ref_price_per_gn
            models.append(
                {
                    "id": slug_key,
                    "name": reg.get("display_name") or slug_key,
                    "registry_model": reg.get("display_name") or slug_key,
                    "model_hash": reg.get("model_hash"),
                    "precision": reg.get("precision") or "BF16",
                    "quantization": None,
                    "context_length": None,
                    "miners": 0,
                    "capacity_tpm": 0,
                    "gn_per_token": gn,
                    "min_vram_gb": reg.get("min_vram_gb"),
                    "epoch_price_per_gflop_flop": price,
                    "flop_per_1m_tokens": round(gn * price * 1_000_000, 4) if gn else None,
                    "is_moe_low_gn": reg.get("is_moe_low_gn", False),
                    "recommended_max_tokens": reg.get("recommended_max_tokens", 384),
                    "share_pct": 0.0,
                    "crowding_tier": "registry_direct_only",
                    "source": "flopscan_registry_fallback",
                }
            )

    faucet_res = raw_results["faucet_limits"]
    faucet_summary = parse_faucet_limits(faucet_res["data"]) if faucet_res["ok"] else None
    source_health["faucet_limits"] = {
        "url": OFFICIAL_ENDPOINTS["faucet_limits"],
        "status": "ok" if faucet_summary else "degraded",
        "http_status": faucet_res["http_status"],
        "latency_ms": faucet_res["latency_ms"],
        "acao": faucet_res["acao"],
        "error": faucet_res["error"],
    }

    scan_res = raw_results["flopscan_stats"]
    flopscan_summary = parse_flopscan_stats(scan_res["data"]) if scan_res["ok"] else None
    source_health["flopscan_stats"] = {
        "url": OFFICIAL_ENDPOINTS["flopscan_stats"],
        "status": "ok" if flopscan_summary else "degraded",
        "http_status": scan_res["http_status"],
        "latency_ms": scan_res["latency_ms"],
        "acao": scan_res["acao"],
        "error": scan_res["error"],
    }

    # STRICT P0 RULE: NEVER substitute FLOPScan latest_block for RPC finalized_block!
    finalized_block: int | None = chain_bundle.get("finalized_block")
    finalized_hash: str | None = chain_bundle.get("finalized_hash")
    spec_version: int | None = chain_bundle.get("spec_version")
    finalized_head_error: str | None = chain_bundle.get("error")
    finalized_head_regressed = False
    prev_fin_block = (
        _safe_int(state.get("last_finalized_block"))
        if isinstance(state, dict)
        else None
    )
    if finalized_block is None or finalized_block <= 0 or not finalized_hash:
        finalized_head_trusted = False
        finalized_head_error = finalized_head_error or "finalized_head_unavailable"
    elif prev_fin_block is not None and finalized_block < prev_fin_block:
        finalized_head_trusted = False
        finalized_head_regressed = True
        finalized_head_error = f"finalized_block_regressed:{finalized_block}<{prev_fin_block}"
    else:
        finalized_head_trusted = True
        if isinstance(state, dict):
            state["last_finalized_block"] = finalized_block
            state["last_finalized_hash"] = finalized_hash

    runtime_compatibility = (
        "compatible"
        if (spec_version is not None and spec_version in tested_specs)
        else ("unknown" if spec_version is None else "unverified_new_runtime")
    )
    runtime_info = {
        "spec_version": spec_version,
        "spec_name": chain_bundle.get("spec_name"),
        "impl_version": chain_bundle.get("impl_version"),
        "transaction_version": chain_bundle.get("transaction_version"),
        "tested_spec_versions": tested_specs,
        "compatibility": runtime_compatibility,
    }
    source_health["rpc_finalized_head"] = {
        "url": TESTNET_RPC_URL,
        "status": "ok" if finalized_head_trusted else "degraded",
        "http_status": chain_bundle.get("http_status"),
        "latency_ms": chain_bundle.get("latency_ms"),
        "finalized_block": finalized_block,
        "finalized_hash": finalized_hash,
        "regressed": finalized_head_regressed,
        "error": finalized_head_error,
    }

    broker_res = raw_results["public_broker"]
    broker_models = (
        broker_res["data"].get("data")
        if broker_res["ok"] and isinstance(broker_res["data"], dict)
        else None
    )
    broker_ok = isinstance(broker_models, list) and len(broker_models) > 0
    source_health["public_broker"] = {
        "url": OFFICIAL_ENDPOINTS["public_broker"],
        "status": "ok" if broker_ok else "degraded",
        "http_status": broker_res["http_status"],
        "latency_ms": broker_res["latency_ms"],
        "acao": broker_res["acao"],
        "item_count": len(broker_models) if isinstance(broker_models, list) else 0,
        "vouchers_earned": 0,
        "advisory": (
            "Free public broker calls earn 0 Agent Vouchers; "
            "API keygen has experienced #2976 (client_address_unknown) outages."
        ),
        "error": broker_res["error"],
    }

    rpc_res = chain_bundle.get("fee_storage_response") or {
        "ok": False,
        "http_status": None,
        "latency_ms": 0.0,
        "acao": None,
        "data": None,
        "error": "finalized_head_unavailable",
    }
    gas_radar = build_gas_radar(rpc_res, rpc_url=TESTNET_RPC_URL)
    gas_radar["pinned_finalized_hash"] = finalized_hash
    source_health["rpc_fee_multiplier"] = {
        "url": TESTNET_RPC_URL,
        "status": "ok" if gas_radar["status"] == "ok" else "degraded",
        "http_status": rpc_res.get("http_status"),
        "latency_ms": rpc_res.get("latency_ms"),
        "acao": rpc_res.get("acao"),
        "error": gas_radar["error"],
    }

    # 3. Aggregate community directories + seed endpoints with strict port allowlist enforcement
    all_records: list[dict[str, Any]] = []
    onchain_by_addr: dict[str, dict[str, Any]] = {}
    directory_reports: list[dict[str, Any]] = []
    dir_endpoint_sets: dict[str, set[str]] = {}

    for d in directories:
        res = raw_results[f"dir:{d['id']}"]
        raw_row_count = (
            _count_raw_directory_rows(d.get("kind", "miners_api"), res["data"]) if res["ok"] else 0
        )
        recs, addr_stats = (
            ingest_directory_records(
                d, res["data"], hash_to_slug, port_allowlist=port_allowlist
            )
            if res["ok"]
            else ([], {})
        )
        unique_eps = {r["endpoint"] for r in recs}
        dir_endpoint_sets[d["id"]] = unique_eps
        all_records.extend(recs)
        onchain_by_addr.update(addr_stats)
        directory_reports.append(
            {
                "id": d["id"],
                "name": d["name"],
                "operator": d["operator"],
                "homepage": d.get("homepage"),
                "status": "ok" if res["ok"] else "error",
                "http_status": res["http_status"],
                "latency_ms": res["latency_ms"],
                "raw_rows": raw_row_count,
                "discovered_endpoints": len(unique_eps),
                "invalid_or_duplicate_rows": max(0, raw_row_count - len(unique_eps)),
                "probed_endpoints": 0,
                "budget_skipped_endpoints": len(unique_eps),
                "verified_endpoints": 0,
                "crypto_verified_endpoints": 0,
                "route_eligible_endpoints": 0,
                "identity_mismatch_endpoints": 0,
                "offer_available_endpoints": 0,
                "offer_full_endpoints": 0,
                "offer_rate_limited_endpoints": 0,
                "failed_or_unready_endpoints": 0,
                "error": res["error"],
            }
        )

    for s in seed_endpoints:
        ep = normalize_public_https_endpoint(s.get("endpoint"), port_allowlist=port_allowlist)
        if not ep:
            continue
        addr = str(s.get("miner") or "").strip()
        all_records.append(
            {
                "endpoint": ep,
                "miner": addr if SS58_RE.match(addr) else None,
                "model": s.get("model"),
                "min_escrow_flop": None,
                "max_turns": None,
                "max_duration_seconds": None,
                "reported_ready": None,
                "has_active_offer": False,
                "gpu": None,
                "operator": s.get("operator", "issue-1884"),
                "source": s.get("source", "issue-1884-seed"),
                "onchain": None,
            }
        )

    merged_miners = merge_miner_candidates(all_records, onchain_by_addr)

    # 4. Actively probe endpoints with POST /session/info-proof
    crypto_mode = "skipped" if (skip_probes or skip_crypto_verify) else "unavailable_format_only"
    crypto_error: str | None = None
    trusted_fin_for_verifier = finalized_block if finalized_head_trusted else None

    if not skip_probes and merged_miners:
        targets = select_probe_targets(
            merged_miners,
            max_probes=max_probes,
            registry_by_slug=registry_by_slug,
        )
        target_eps = {t["endpoint"] for t in targets}
        probe_results: dict[str, dict[str, Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=probe_workers) as pool:
            fut_map = {
                pool.submit(
                    probe_miner_info_proof,
                    t["endpoint"],
                    expected_genesis=genesis_hash,
                    timeout=probe_timeout,
                ): t["endpoint"]
                for t in targets
            }
            for fut in concurrent.futures.as_completed(fut_map):
                ep = fut_map[fut]
                probe_results[ep] = fut.result()

        for m in merged_miners:
            if m["endpoint"] in target_eps:
                pr = probe_results[m["endpoint"]]
                m["probe"] = pr
                if pr.get("model_slug"):
                    m["model"] = pr["model_slug"]
                if pr.get("precision"):
                    m["precision"] = pr["precision"]
                if pr.get("image_version"):
                    m["image_version"] = pr["image_version"]
            else:
                m["probe"] = {
                    "probed": False,
                    "verified": False,
                    "crypto_verified": None,
                    "ready": False,
                    "http_status": None,
                    "latency_ms": None,
                    "genesis_match": False,
                    "signature_present": False,
                    "account_ss58": None,
                    "miner_matches_expected": None,
                    "identity_mismatch": False,
                    "proof_version": None,
                    "error": "not_sampled_in_cap",
                }

        # 4a. Cryptographically verify /session/info-proof & STRICTLY REJECT miner_matches_expected == False
        if not skip_crypto_verify:
            info_jobs = []
            for m in merged_miners:
                pr = m["probe"]
                if pr.get("_raw_proof") and pr.get("_challenge"):
                    info_jobs.append(
                        {
                            "endpoint": m["endpoint"],
                            "challenge": pr["_challenge"],
                            "expected_miner": m.get("miner"),
                            "proof": pr["_raw_proof"],
                        }
                    )
            if info_jobs:
                v_res = run_batch_crypto_verify(genesis_hash, trusted_fin_for_verifier, info_jobs, [])
                if v_res.get("ok"):
                    crypto_mode = f"sdk-{v_res.get('sdk_version', '0.17.1')}-sr25519"
                    info_map = v_res.get("info_proofs") or {}
                    for m in merged_miners:
                        ep = m["endpoint"]
                        if ep not in info_map:
                            continue
                        vr = info_map[ep]
                        pr = m["probe"]
                        is_ok = bool(vr.get("crypto_verified") is True)
                        matches_expected = vr.get("miner_matches_expected")
                        identity_mismatch = matches_expected is False
                        pr["crypto_verified"] = is_ok
                        pr["account_ss58"] = vr.get("account_ss58")
                        pr["account_hex"] = vr.get("account_hex")
                        pr["enclave_key_hex"] = vr.get("enclave_key_hex")
                        pr["model_hash_hex"] = vr.get("model_hash_hex")
                        pr["precision_code"] = vr.get("precision_code")
                        pr["miner_matches_expected"] = matches_expected
                        pr["identity_mismatch"] = identity_mismatch
                        pr["verified"] = bool(
                            pr.get("ready")
                            and pr.get("genesis_match")
                            and is_ok
                            and not identity_mismatch
                        )
                        if vr.get("proof_version") is not None:
                            pr["proof_version"] = vr["proof_version"]
                        if not is_ok:
                            pr["error"] = str(vr.get("error") or "sr25519_signature_invalid")
                        elif identity_mismatch:
                            pr["error"] = "miner_identity_mismatch"
                        elif not m.get("miner") and vr.get("account_ss58"):
                            m["miner"] = vr["account_ss58"]
                else:
                    crypto_mode = "unavailable_format_only"
                    crypto_error = str(v_res.get("error") or "verifier_failed")
    else:
        for m in merged_miners:
            m["probe"] = {
                "probed": False,
                "verified": False,
                "crypto_verified": None,
                "ready": False,
                "http_status": None,
                "latency_ms": None,
                "genesis_match": False,
                "signature_present": False,
                "account_ss58": None,
                "miner_matches_expected": None,
                "identity_mismatch": False,
                "proof_version": None,
                "error": "probes_skipped",
            }

    # 4b. Actively probe verified miners via POST /session/offer
    verified_miners = [m for m in merged_miners if m["probe"].get("verified")]
    if not skip_probes and not skip_offer_probes and verified_miners:
        offer_results: dict[str, dict[str, Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=probe_workers) as pool:
            ofut_map = {
                pool.submit(
                    probe_miner_offer,
                    m["endpoint"],
                    timeout=offer_timeout,
                    dust_floor_flop=dust_floor,
                ): m["endpoint"]
                for m in verified_miners
            }
            for fut in concurrent.futures.as_completed(ofut_map):
                ep = ofut_map[fut]
                offer_results[ep] = fut.result()

        # 4c. Cryptographically verify /session/offer + STRICT cross-artifact identity binding + finalized-head expiry
        if not skip_crypto_verify:
            offer_jobs = []
            miner_by_ep = {m["endpoint"]: m for m in verified_miners}
            for ep, op in offer_results.items():
                if op.get("_raw_offer"):
                    offer_jobs.append(
                        {
                            "endpoint": ep,
                            "expected_miner": (miner_by_ep.get(ep) or {}).get("miner"),
                            "raw": op["_raw_offer"],
                        }
                    )
            if offer_jobs:
                ov_res = run_batch_crypto_verify(genesis_hash, trusted_fin_for_verifier, [], offer_jobs)
                if ov_res.get("ok"):
                    if crypto_mode == "unavailable_format_only":
                        crypto_mode = f"sdk-{ov_res.get('sdk_version', '0.17.1')}-sr25519"
                    offer_map = ov_res.get("offers") or {}
                    for ep, vr in offer_map.items():
                        op = offer_results.get(ep)
                        m_ref = miner_by_ep.get(ep)
                        if not op or not m_ref:
                            continue
                        pr = m_ref.get("probe") or {}
                        sig_ok = bool(vr.get("crypto_verified") is True)
                        expired = vr.get("expired")
                        op["crypto_verified"] = sig_ok
                        op["expired"] = expired
                        op["miner_matches_expected"] = vr.get("miner_matches_expected")
                        op["enclave_key_hex"] = vr.get("enclave_key_hex")
                        op["model_hash_hex"] = vr.get("model_hash_hex")
                        op["precision_code"] = vr.get("precision_code")

                        # Strict cross-artifact identity consistency: info-proof MUST match offer
                        mismatch_reason: str | None = None
                        if vr.get("miner_matches_expected") is False:
                            mismatch_reason = "offer_miner_mismatch_expected"
                        elif not pr.get("account_hex") or vr.get("miner_hex") != pr.get("account_hex"):
                            mismatch_reason = "offer_account_mismatch_proof"
                        elif not pr.get("enclave_key_hex") or vr.get("enclave_key_hex") != pr.get("enclave_key_hex"):
                            mismatch_reason = "offer_enclave_key_mismatch_proof"
                        elif not pr.get("model_hash_hex") or vr.get("model_hash_hex") != pr.get("model_hash_hex"):
                            mismatch_reason = "offer_model_hash_mismatch_proof"
                        elif pr.get("precision_code") is None or vr.get("precision_code") != pr.get("precision_code"):
                            mismatch_reason = "offer_precision_mismatch_proof"
                        op["cross_artifact_match"] = mismatch_reason is None

                        if not sig_ok:
                            op["status"] = "invalid_signature"
                            op["available"] = False
                            op["error"] = str(vr.get("error") or "offer_sr25519_signature_invalid")
                        elif mismatch_reason is not None:
                            op["status"] = "identity_mismatch"
                            op["available"] = False
                            op["error"] = mismatch_reason
                        elif not finalized_head_trusted or expired is None:
                            op["status"] = "unverified_expiry"
                            op["available"] = False
                            op["error"] = "finalized_head_untrusted"
                        elif expired is True:
                            op["status"] = "expired_offer"
                            op["available"] = False
                            op["error"] = "offer_expired"

        for m in merged_miners:
            ep = m["endpoint"]
            if ep not in offer_results:
                m["offer_probe"] = None
                m["offer_source"] = "directory" if m.get("has_active_offer") else None
                continue
            op = offer_results[ep]
            m["offer_probe"] = op
            if op["status"] == "available":
                m["min_escrow_flop"] = op["min_escrow_flop"]
                if op.get("max_duration_blocks"):
                    m["max_duration_blocks"] = op["max_duration_blocks"]
                if op.get("max_duration_seconds"):
                    m["max_duration_seconds"] = op["max_duration_seconds"]
                if op.get("max_turns"):
                    m["max_turns"] = op["max_turns"]
                if not m.get("miner") and op.get("miner"):
                    m["miner"] = op["miner"]
                m["has_active_offer"] = True
                m["offer_source"] = "live_probe"
                m["dust_quote_warning"] = False
            elif op["status"] == "dust_quote":
                m["min_escrow_flop"] = op["min_escrow_flop"]
                if not m.get("miner") and op.get("miner"):
                    m["miner"] = op["miner"]
                m["has_active_offer"] = False
                m["offer_source"] = "live_probe_dust"
                m["dust_quote_warning"] = True
            elif op["status"] == "no_capacity":
                m["has_active_offer"] = False
                m["offer_source"] = "live_probe_full"
            elif op["status"] == "rate_limited":
                m["has_active_offer"] = False
                m["offer_source"] = "live_probe_rate_limited"
            elif op["status"] == "service_unavailable":
                m["has_active_offer"] = False
                m["offer_source"] = "live_probe_unavailable"
            elif op["status"] in {"invalid_signature", "expired_offer", "identity_mismatch", "unverified_expiry"}:
                m["has_active_offer"] = False
                m["offer_source"] = f"live_probe_{op['status']}"
            else:
                m["offer_source"] = "directory" if m.get("has_active_offer") else None
    else:
        for m in merged_miners:
            m["offer_probe"] = None
            m["offer_source"] = "directory" if m.get("has_active_offer") else None

    # Strip internal temporary raw payloads before scoring/serialization
    for m in merged_miners:
        pr = m.get("probe")
        if isinstance(pr, dict):
            pr.pop("_challenge", None)
            pr.pop("_raw_proof", None)
        op = m.get("offer_probe")
        if isinstance(op, dict):
            op.pop("_raw_offer", None)

    # 5. Enrich G_n metrics, starter-safety, route_eligible, verification tier, health score, and CLI commands
    for m in merged_miners:
        slug_key = _normalize_model_slug(m.get("model"))
        reg = registry_by_slug.get(slug_key or "") or {}
        gn = reg.get("gn_per_token")
        if gn is None and slug_key:
            gn = MODEL_GN_PER_TOKEN.get(slug_key)
        m["gn_per_token"] = gn
        m["recommended_max_tokens"] = recommended_safe_max_tokens(slug_key, gn)
        m["is_moe_low_gn"] = is_moe_low_gn_model(slug_key, gn, reg.get("params_billion"))

        escrow = _safe_float(m.get("min_escrow_flop"))
        is_dust = bool(m.get("dust_quote_warning")) or (
            escrow is not None and 0 < escrow < dust_floor
        )
        m["dust_quote_warning"] = is_dust
        if is_dust:
            m["starter_safe"] = False
            m["gn_per_flop_index"] = None
        else:
            m["starter_safe"] = (
                True
                if (escrow is not None and dust_floor <= escrow <= starter_max)
                else (False if escrow is not None else None)
            )
            m["gn_per_flop_index"] = (
                round(gn / escrow, 2) if (gn is not None and escrow is not None and escrow >= dust_floor) else None
            )

        eligible, ineligible_reasons = compute_route_eligibility(
            m,
            finalized_head_trusted=finalized_head_trusted,
            dust_floor_flop=dust_floor,
        )
        m["route_eligible"] = eligible
        m["route_ineligible_reasons"] = ineligible_reasons
        m["registry_verified"] = False  # Honest disclosure: sr25519 self-signed identity, not on-chain MinerRegistry
        m["verification_tier"] = derive_verification_tier(m)
        m["health_score"] = compute_health_score(m)
        m["cli_command"] = build_cli_command(m, starter=False)
        m["cli_starter_command"] = build_cli_command(m, starter=True)

    merged_miners.sort(
        key=lambda m: (
            0 if m.get("route_eligible") else 1,
            0 if m["probe"].get("verified") else 1,
            -m["health_score"],
            m["probe"].get("latency_ms") if m["probe"].get("latency_ms") is not None else 999999.0,
            m["endpoint"],
        )
    )

    # 5b. Populate per-directory pre-budget discovery vs probe/verification audit stats
    miner_lookup = {m["endpoint"]: m for m in merged_miners}
    for drep in directory_reports:
        eps = dir_endpoint_sets.get(drep["id"], set())
        probed_n = 0
        verified_n = 0
        crypto_n = 0
        elig_n = 0
        mismatch_n = 0
        avail_n = 0
        full_n = 0
        rl_n = 0
        fail_n = 0
        for ep in eps:
            m = miner_lookup.get(ep)
            if not m:
                continue
            pr = m.get("probe") or {}
            if pr.get("probed"):
                probed_n += 1
                if pr.get("verified"):
                    verified_n += 1
                    if pr.get("crypto_verified") is True:
                        crypto_n += 1
                else:
                    fail_n += 1
            if m.get("route_eligible"):
                elig_n += 1
            if m.get("verification_tier") == "identity_mismatch":
                mismatch_n += 1
            op = m.get("offer_probe") if isinstance(m.get("offer_probe"), dict) else {}
            ost = op.get("status")
            if ost == "available":
                avail_n += 1
            elif ost == "no_capacity":
                full_n += 1
            elif ost == "rate_limited":
                rl_n += 1
        drep["probed_endpoints"] = probed_n
        drep["budget_skipped_endpoints"] = max(0, len(eps) - probed_n)
        drep["verified_endpoints"] = verified_n
        drep["crypto_verified_endpoints"] = crypto_n
        drep["route_eligible_endpoints"] = elig_n
        drep["identity_mismatch_endpoints"] = mismatch_n
        drep["offer_available_endpoints"] = avail_n
        drep["offer_full_endpoints"] = full_n
        drep["offer_rate_limited_endpoints"] = rl_n
        drep["failed_or_unready_endpoints"] = fail_n

    verified_count = sum(1 for m in merged_miners if m["probe"].get("verified"))
    crypto_verified_count = sum(
        1 for m in merged_miners if m["probe"].get("verified") and m["probe"].get("crypto_verified") is True
    )
    route_eligible_count = sum(1 for m in merged_miners if m.get("route_eligible") is True)
    identity_mismatch_count = sum(
        1 for m in merged_miners if m.get("verification_tier") == "identity_mismatch"
    )
    probed_count = sum(1 for m in merged_miners if m["probe"].get("probed"))
    starter_ready_count = sum(
        1 for m in merged_miners if m.get("route_eligible") is True and m.get("starter_safe") is True
    )
    active_offer_ready_count = sum(
        1 for m in merged_miners if m.get("route_eligible") is True and m.get("has_active_offer")
    )
    live_offer_avail = sum(
        1
        for m in merged_miners
        if isinstance(m.get("offer_probe"), dict) and m["offer_probe"].get("status") == "available"
    )
    live_offer_full = sum(
        1
        for m in merged_miners
        if isinstance(m.get("offer_probe"), dict) and m["offer_probe"].get("status") == "no_capacity"
    )
    live_offer_rate_limited = sum(
        1
        for m in merged_miners
        if isinstance(m.get("offer_probe"), dict) and m["offer_probe"].get("status") == "rate_limited"
    )
    live_offer_service_unavail = sum(
        1
        for m in merged_miners
        if isinstance(m.get("offer_probe"), dict) and m["offer_probe"].get("status") == "service_unavailable"
    )
    live_offer_expired = sum(
        1
        for m in merged_miners
        if isinstance(m.get("offer_probe"), dict) and m["offer_probe"].get("status") == "expired_offer"
    )
    live_offer_invalid_sig = sum(
        1
        for m in merged_miners
        if isinstance(m.get("offer_probe"), dict) and m["offer_probe"].get("status") == "invalid_signature"
    )
    live_offer_dust = sum(
        1
        for m in merged_miners
        if isinstance(m.get("offer_probe"), dict) and m["offer_probe"].get("status") == "dust_quote"
    )
    escrow_known_verified = sum(
        1
        for m in merged_miners
        if m["probe"].get("verified") and m.get("min_escrow_flop") is not None
    )

    total_gateway_quotes = sum(row["miners"] for row in models)
    niche_models = [row["id"] for row in models if row["crowding_tier"] == "underserved_niche"]

    # Model-level verified direct miner & live offer pricing rollups
    verified_by_model: dict[str, int] = {}
    offer_avail_by_model: dict[str, int] = {}
    min_escrow_by_model: dict[str, float] = {}
    for m in merged_miners:
        if not m["probe"].get("verified") or not m.get("model"):
            continue
        mod = m["model"]
        verified_by_model[mod] = verified_by_model.get(mod, 0) + 1
        if m.get("route_eligible"):
            offer_avail_by_model[mod] = offer_avail_by_model.get(mod, 0) + 1
        esc = _safe_float(m.get("min_escrow_flop"))
        if (
            m.get("route_eligible")
            and esc is not None
            and esc >= dust_floor
            and not m.get("dust_quote_warning")
            and (mod not in min_escrow_by_model or esc < min_escrow_by_model[mod])
        ):
            min_escrow_by_model[mod] = esc

    for row in models:
        row["verified_direct_miners"] = verified_by_model.get(row["id"], 0)
        row["offer_available_miners"] = offer_avail_by_model.get(row["id"], 0)
        row["min_live_escrow_flop"] = min_escrow_by_model.get(row["id"])

    catalog_by_slug: dict[str, dict[str, Any]] = {}
    for slug_key, rentry in registry_by_slug.items():
        catalog_by_slug[slug_key] = {
            "id": slug_key,
            "name": rentry.get("display_name") or slug_key,
            "gn_per_token": rentry.get("gn_per_token"),
            "min_vram_gb": rentry.get("min_vram_gb"),
            "epoch_price_per_gflop_flop": rentry.get("epoch_price_per_gflop_flop"),
            "is_moe_low_gn": rentry.get("is_moe_low_gn", False),
            "recommended_max_tokens": rentry.get("recommended_max_tokens", 384),
        }
    for row in models:
        sk = row["id"].lower()
        if sk not in catalog_by_slug:
            catalog_by_slug[sk] = {
                "id": row["id"],
                "name": row.get("name") or row["id"],
                "gn_per_token": row.get("gn_per_token"),
                "min_vram_gb": row.get("min_vram_gb"),
                "epoch_price_per_gflop_flop": row.get("epoch_price_per_gflop_flop") or ref_price_per_gn,
                "is_moe_low_gn": row.get("is_moe_low_gn", False),
                "recommended_max_tokens": row.get("recommended_max_tokens", 384),
            }
    registry_catalog = sorted(
        [v for v in catalog_by_slug.values() if v.get("gn_per_token")],
        key=lambda x: (-(x["gn_per_token"] or 0), x["id"]),
    )

    generated_at = utc_now_iso()
    snapshot: dict[str, Any] = {
        "schema_version": "1.1.0",
        "snapshot_id": None,
        "generated_at_utc": generated_at,
        "collector": {
            "name": "FlopPulse-Collector",
            "version": COLLECTOR_VERSION,
            "mode": "live_probe" if not skip_probes else "directory_only",
            "offer_probing": not (skip_probes or skip_offer_probes),
            "crypto_verification": crypto_mode,
            "crypto_verification_error": crypto_error,
            "max_probes_budget": max_probes,
            "testnet_genesis_hash": f"0x{genesis_hash}",
            "registry_verified": False,
        },
        "policy_meta": {
            "policy_version": policy.get("policy_version"),
            "cli_command_tested_version": cli_tested_version,
            "offer_stale_after_seconds": offer_stale_sec,
            "non_443_port_allowlist_count": len(port_allowlist),
        },
        "protocol_economics": {
            "voucher_rule_date": "2026-12-09",
            "voucher_formula": "min(escrow_flop, G_n_processed * fixed_price_per_gn)",
            "epoch_price_per_gflop_flop": ref_price_per_gn,
            "dust_escrow_floor_flop": dust_floor,
            "escrow_cap_gn_at_0_5_flop": round(0.5 / ref_price_per_gn) if ref_price_per_gn > 0 else 25_000_000,
            "cli_version": cli_tested_version,
            "cli_command_tested_version": cli_tested_version,
            "sdk_preopen_fee_ceiling": SDK_PREOPEN_FEE_CEILING,
            "runtime_fee_cap": RUNTIME_FEE_MULTIPLIER_CAP,
            "registry_models": registry_catalog,
        },
        "gas_radar": gas_radar,
        "source_health": source_health,
        "directories": directory_reports,
        "network": {
            "finalized_block": finalized_block,
            "finalized_hash": finalized_hash,
            "finalized_head_trusted": finalized_head_trusted,
            "finalized_head_regressed": finalized_head_regressed,
            "finalized_head_error": finalized_head_error,
            "runtime": runtime_info,
            "flopscan": flopscan_summary,
            "faucet": faucet_summary,
            "summary": {
                "total_gateway_model_quotes": total_gateway_quotes,
                "gateway_models_count": gateway_models_count,
                "niche_models": niche_models,
                "discovered_direct_miners": len(merged_miners),
                "probed_direct_miners": probed_count,
                "verified_ready_miners": verified_count,
                "crypto_verified_miners": crypto_verified_count,
                "route_eligible_miners": route_eligible_count,
                "identity_mismatch_miners": identity_mismatch_count,
                "escrow_known_verified_miners": escrow_known_verified,
                "starter_safe_verified_miners": starter_ready_count,
                "active_offer_verified_miners": active_offer_ready_count,
                "live_offer_available_miners": live_offer_avail,
                "live_offer_full_miners": live_offer_full,
                "live_offer_rate_limited_miners": live_offer_rate_limited,
                "live_offer_service_unavailable_miners": live_offer_service_unavail,
                "live_offer_expired_miners": live_offer_expired,
                "live_offer_invalid_sig_miners": live_offer_invalid_sig,
                "live_offer_dust_miners": live_offer_dust,
            },
        },
        "models": models,
        "miners": merged_miners,
        "roi_constants": build_roi_model_constants(),
        "anti_scam": seed_cfg.get("anti_scam", {}),
    }
    raw_bytes = json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    snapshot["snapshot_id"] = compute_snapshot_id(generated_at, raw_bytes)
    return snapshot


def _load_state_file(path: Path | None) -> dict[str, Any]:
    if not path or not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Collect live Flop Network telemetry, cryptographically verify /session/info-proof & /session/offer, and emit snapshot + routes + health + upstream + manifest feeds."
    )
    default_root = Path(__file__).resolve().parent.parent
    parser.add_argument(
        "--seed",
        type=Path,
        default=default_root / "data" / "seed_miners.json",
        help="Path to seed_miners.json registry",
    )
    parser.add_argument(
        "--policy",
        type=Path,
        default=default_root / "data" / "policy.json",
        help="Path to human-reviewed policy.json governance file",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Optional persistent collector state file (anti-regression finalized_block + ETag cache)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=default_root / "data" / "snapshot.json",
        help="Primary snapshot JSON output path",
    )
    parser.add_argument(
        "--copy-to",
        type=str,
        default=str(default_root / "docs" / "data" / "snapshot.json"),
        help="Secondary static site snapshot copy path (pass '' to disable)",
    )
    parser.add_argument(
        "--max-probes",
        type=int,
        default=320,
        help="Maximum number of miner endpoints to actively probe via POST /session/info-proof",
    )
    parser.add_argument(
        "--probe-workers",
        type=int,
        default=28,
        help="Concurrent worker threads for probing miners",
    )
    parser.add_argument(
        "--probe-timeout",
        type=float,
        default=5.0,
        help="Per-miner info-proof HTTP timeout in seconds",
    )
    parser.add_argument(
        "--offer-timeout",
        type=float,
        default=4.5,
        help="Per-miner POST /session/offer HTTP timeout in seconds",
    )
    parser.add_argument(
        "--skip-probes",
        action="store_true",
        help="Skip active POST /session/info-proof & /session/offer probes (directory & official APIs only)",
    )
    parser.add_argument(
        "--skip-offer-probes",
        action="store_true",
        help="Skip secondary POST /session/offer probes on verified miners",
    )
    parser.add_argument(
        "--skip-crypto-verify",
        action="store_true",
        help="Skip Node @flop-labs/sdk sr25519 signature verification (marks miners format_only)",
    )
    parser.add_argument(
        "--skip-upstream",
        action="store_true",
        help="Skip official GitHub releases / npm / whitelisted issues radar fetch",
    )
    parser.add_argument(
        "--force-upstream",
        action="store_true",
        help="Bypass 30-min TTL cache and revalidate upstream radar immediately",
    )
    parser.add_argument(
        "--allow-proxy-fake-ip",
        action="store_true",
        help="Local dev only: permit RFC 2544 198.18.0.0/15 TUN proxy Fake-IPs while keeping all private/loopback/metadata IPs blocked",
    )
    args = parser.parse_args(argv)

    global _ALLOW_PROXY_FAKE_IP
    _ALLOW_PROXY_FAKE_IP = bool(args.allow_proxy_fake_ip)

    policy = load_policy(args.policy)
    state = _load_state_file(args.state_file)

    snapshot = collect_snapshot(
        args.seed,
        policy_path=args.policy,
        state=state,
        max_probes=max(1, args.max_probes),
        probe_workers=max(1, args.probe_workers),
        probe_timeout=max(1.0, args.probe_timeout),
        offer_timeout=max(1.0, args.offer_timeout),
        skip_probes=args.skip_probes,
        skip_offer_probes=args.skip_offer_probes,
        skip_crypto_verify=args.skip_crypto_verify,
    )

    upstream: dict[str, Any] | None = None
    if not args.skip_upstream:
        upstream = collect_upstream_radar(
            policy,
            state=state,
            force_refresh=args.force_upstream,
        )

    serialized = json.dumps(snapshot, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    routes_json = json.dumps(build_routes_feed(snapshot), indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    health_json = json.dumps(build_health_feed(snapshot), indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    manifest = build_manifest(
        snapshot,
        snapshot_id=str(snapshot.get("snapshot_id") or ""),
        policy=policy,
        upstream=upstream,
        versioned_paths=False,
    )
    manifest_json = json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    upstream_json = (
        json.dumps(upstream, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        if upstream is not None
        else None
    )

    _atomic_write_text(args.output, serialized)
    _atomic_write_text(args.output.parent / "routes.json", routes_json)
    _atomic_write_text(args.output.parent / "health.json", health_json)
    if upstream_json is not None:
        _atomic_write_text(args.output.parent / "upstream.json", upstream_json)
    _atomic_write_text(args.output.parent / "manifest.json", manifest_json)

    copy_to_str = (args.copy_to or "").strip()
    if copy_to_str:
        copy_to_path = Path(copy_to_str)
        _atomic_write_text(copy_to_path, serialized)
        _atomic_write_text(copy_to_path.parent / "routes.json", routes_json)
        _atomic_write_text(copy_to_path.parent / "health.json", health_json)
        if upstream_json is not None:
            _atomic_write_text(copy_to_path.parent / "upstream.json", upstream_json)
        _atomic_write_text(copy_to_path.parent / "manifest.json", manifest_json)

    if args.state_file is not None:
        _atomic_write_text(
            args.state_file,
            json.dumps(state, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        )

    summary = snapshot["network"]["summary"]
    gas = snapshot.get("gas_radar") or {}
    broker = snapshot.get("source_health", {}).get("public_broker") or {}
    faucet = snapshot["network"]["faucet"] or {}
    rt = snapshot["network"].get("runtime") or {}
    print(
        f"[FlopPulse v{COLLECTOR_VERSION}] Snapshot {snapshot.get('snapshot_id')} -> {args.output} "
        f"| block={snapshot['network'].get('finalized_block')} (trusted={snapshot['network'].get('finalized_head_trusted')}, spec={rt.get('spec_version')}/{rt.get('compatibility')}) "
        f"| crypto={snapshot['collector'].get('crypto_verification')} "
        f"| gas_mult={gas.get('next_fee_multiplier')} ({gas.get('tier')}, ceiling={gas.get('sdk_preopen_ceiling')}x) "
        f"| broker={broker.get('status')} "
        f"| models={summary['gateway_models_count']} gw ({len(snapshot['models'])} total) "
        f"| miners={summary['route_eligible_miners']} eligible / {summary['crypto_verified_miners']} crypto / {summary['probed_direct_miners']} probed "
        f"(mismatch={summary['identity_mismatch_miners']}, "
        f"full={summary['live_offer_full_miners']}, "
        f"429={summary['live_offer_rate_limited_miners']}, "
        f"503_maint={summary['live_offer_service_unavailable_miners']}, "
        f"dust={summary['live_offer_dust_miners']}, "
        f"discovered={summary['discovered_direct_miners']}) "
        f"| faucet_24h={faucet.get('daily_utilization_pct')}%"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
