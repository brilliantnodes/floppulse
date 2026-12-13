/**
 * FlopPulse R2 Ingest Worker (Least-Privilege Data Plane Writer)
 *
 * Security invariants:
 * - Bound ONLY to R2 bucket `floppulse-data` (no Zone/DNS/Account privileges).
 * - Requires constant-time Bearer token matching encrypted Worker secret `INGEST_TOKEN`.
 * - Strictly allowlists `.json` telemetry keys; blocks HTML/JS/SVG/arbitrary paths.
 * - Validates JSON syntax & 5 MiB payload ceiling before writing.
 * - Enforces atomic manifest cutover: refuses `manifest.json` unless `files.snapshot` already exists in R2.
 */

const MAX_BYTES = 5 * 1024 * 1024;
const ALLOWED_KEY_RE =
  /^(?:(manifest|snapshot|routes|health|upstream)\.json|snapshots\/[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\/(snapshot|routes|health)\.json)$/;

const textEncoder = new TextEncoder();

async function constantTimeBearerMatch(headerValue, expectedToken) {
  if (typeof headerValue !== "string" || typeof expectedToken !== "string" || !expectedToken) {
    return false;
  }
  if (!headerValue.startsWith("Bearer ")) {
    return false;
  }
  const provided = headerValue.slice(7).trim();
  if (!provided) return false;

  const [aBuf, bBuf] = await Promise.all([
    crypto.subtle.digest("SHA-256", textEncoder.encode(provided)),
    crypto.subtle.digest("SHA-256", textEncoder.encode(expectedToken)),
  ]);
  const a = new Uint8Array(aBuf);
  const b = new Uint8Array(bBuf);
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) {
    diff |= a[i] ^ b[i];
  }
  return diff === 0;
}

function cacheControlForKey(key) {
  if (key.startsWith("snapshots/")) {
    return "public, max-age=3600, immutable";
  }
  if (key === "manifest.json") {
    return "public, max-age=15, must-revalidate";
  }
  return "public, max-age=60";
}

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const key = url.pathname.replace(/^\/+/, "");

    if (request.method === "GET" && key === "healthz") {
      return jsonResponse({ ok: true, service: "floppulse-ingest", bucket: "floppulse-data" }, 200);
    }

    if (request.method !== "PUT") {
      return jsonResponse({ ok: false, error: "method_not_allowed" }, 405);
    }

    const authed = await constantTimeBearerMatch(
      request.headers.get("Authorization"),
      env.INGEST_TOKEN
    );
    if (!authed) {
      return jsonResponse({ ok: false, error: "unauthorized" }, 401);
    }

    if (!ALLOWED_KEY_RE.test(key)) {
      return jsonResponse({ ok: false, error: "key_not_allowed", key }, 400);
    }

    const rawBytes = await request.arrayBuffer();
    if (rawBytes.byteLength === 0 || rawBytes.byteLength > MAX_BYTES) {
      return jsonResponse(
        { ok: false, error: "invalid_payload_size", bytes: rawBytes.byteLength },
        413
      );
    }

    let parsed;
    try {
      const text = new TextDecoder("utf-8", { fatal: true }).decode(rawBytes);
      parsed = JSON.parse(text);
    } catch {
      return jsonResponse({ ok: false, error: "invalid_utf8_json" }, 400);
    }

    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return jsonResponse({ ok: false, error: "root_must_be_json_object" }, 400);
    }

    // Atomic cutover guard: manifest.json can only point to a snapshot already stored in R2
    if (key === "manifest.json") {
      const targetSnap = parsed?.files?.snapshot;
      if (typeof targetSnap !== "string" || !ALLOWED_KEY_RE.test(targetSnap)) {
        return jsonResponse({ ok: false, error: "invalid_manifest_snapshot_ref" }, 400);
      }
      const existing = await env.FLOPPULSE_BUCKET.head(targetSnap);
      if (!existing) {
        return jsonResponse(
          { ok: false, error: "manifest_target_snapshot_missing", target: targetSnap },
          409
        );
      }
    }

    const cacheControl = cacheControlForKey(key);
    await env.FLOPPULSE_BUCKET.put(key, rawBytes, {
      httpMetadata: {
        contentType: "application/json; charset=utf-8",
        cacheControl,
      },
      customMetadata: {
        collectorVersion: String(parsed?.collector?.version || parsed?.collector_version || "unknown"),
        uploadedAtUtc: new Date().toISOString(),
      },
    });

    console.log(
      JSON.stringify({
        event: "floppulse_r2_put",
        key,
        bytes: rawBytes.byteLength,
        cacheControl,
      })
    );

    return jsonResponse(
      { ok: true, key, bytes: rawBytes.byteLength, cache_control: cacheControl },
      200
    );
  },
};
