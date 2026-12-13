#!/usr/bin/env node
/**
 * FlopPulse official sr25519 cryptographic verifier for:
 *  1) POST /session/info-proof (v1 & v2, byte-identical to @flop-labs/sdk@0.17.1 miner-admission.js)
 *  2) POST /session/offer (via @flop-labs/sdk/compute-channel/offer-crypto)
 *
 * Returns cryptographic verification booleans PLUS canonical identity-binding fields
 * (`account_ss58`, `enclave_key_hex`, `model_hash_hex`, `precision`, `miner_matches_expected`)
 * so the Python collector can enforce cross-artifact identity consistency strictly.
 */

import { ready, sessionOfferMessage, verify } from "@flop-labs/sdk/compute-channel/offer-crypto";
import { hexToU8a, isHex, u8aConcat, u8aToHex } from "@polkadot/util";
import { blake2AsU8a, decodeAddress, encodeAddress, sr25519Verify } from "@polkadot/util-crypto";

const SESSION_INFO_DOMAIN = "flop-session-info-v1";
const SESSION_INFO_V2_DOMAIN = "flop-session-info-v2";
const MODEL_IDENTITY_DOMAIN = "flop-model-identity-v1";
const textEncoder = new TextEncoder();

function u32le(n) {
  const buf = new Uint8Array(4);
  new DataView(buf.buffer).setUint32(0, n, true);
  return buf;
}

function lengthPrefixed(bytes) {
  return u8aConcat(u32le(bytes.length), bytes);
}

function hexField(value, expectedBytes) {
  if (typeof value !== "string") return undefined;
  const clean = value.trim().toLowerCase().replace(/^0x/, "");
  if (clean.length !== expectedBytes * 2 || !/^[0-9a-f]+$/.test(clean)) return undefined;
  return hexToU8a(`0x${clean}`);
}

function isAllZero(bytes) {
  for (let i = 0; i < bytes.length; i += 1) {
    if (bytes[i] !== 0) return false;
  }
  return true;
}

function bareHex(bytes) {
  return u8aToHex(bytes).slice(2).toLowerCase();
}

function modelIdentityFromWire(wire) {
  if (!wire || typeof wire !== "object") return undefined;
  const modelHash = hexField(wire.model_hash, 32);
  const decodePolicyHash = hexField(wire.decode_policy_hash, 32);
  const measuredRoot = hexField(wire.measured_root, 32);
  const strings = [
    wire.requested_slug,
    wire.registry_model,
    wire.registry_version,
    wire.backend_model_name,
  ];
  if (
    !modelHash ||
    !decodePolicyHash ||
    !measuredRoot ||
    !strings.every((s) => typeof s === "string") ||
    !Number.isInteger(wire.precision) ||
    wire.precision < 0 ||
    wire.precision > 255
  ) {
    return undefined;
  }
  return {
    requestedSlug: wire.requested_slug,
    registryModel: wire.registry_model,
    registryVersion: wire.registry_version,
    modelHash,
    precision: wire.precision,
    decodePolicyHash,
    measuredRoot,
    backendModelName: wire.backend_model_name,
  };
}

function modelIdentityHash(identity) {
  return blake2AsU8a(
    u8aConcat(
      textEncoder.encode(MODEL_IDENTITY_DOMAIN),
      lengthPrefixed(textEncoder.encode(identity.requestedSlug)),
      lengthPrefixed(textEncoder.encode(identity.registryModel)),
      lengthPrefixed(textEncoder.encode(identity.registryVersion)),
      identity.modelHash,
      new Uint8Array([identity.precision]),
      identity.decodePolicyHash,
      identity.measuredRoot,
      lengthPrefixed(textEncoder.encode(identity.backendModelName))
    ),
    256
  );
}

function sessionInfoMessage(challenge, info) {
  const domain = info.backend ? SESSION_INFO_V2_DOMAIN : SESSION_INFO_DOMAIN;
  return u8aConcat(
    textEncoder.encode(domain),
    challenge,
    info.genesisHash,
    info.account,
    info.enclaveKey,
    modelIdentityHash(info.modelIdentity),
    new Uint8Array([info.ready ? 1 : 0]),
    lengthPrefixed(textEncoder.encode(info.image.version)),
    lengthPrefixed(textEncoder.encode(info.image.revision)),
    ...(info.backend
      ? [
          lengthPrefixed(textEncoder.encode(info.backend.version)),
          lengthPrefixed(textEncoder.encode(info.backend.revision)),
          lengthPrefixed(textEncoder.encode(info.backend.chat_profile)),
        ]
      : [])
  );
}

function verifyInfoProofItem(item, expectedGenesisBytes) {
  const proof = item?.proof;
  if (!proof || typeof proof !== "object") {
    return { crypto_verified: false, error: "missing_proof_object" };
  }
  const challenge = hexField(item.challenge, 32);
  const genesisHash = hexField(proof.genesis_hash, 32);
  const account = hexField(proof.account_id, 32);
  const enclaveKey = hexField(proof.enclave_key, 32);
  const signature = hexField(proof.signature, 64);
  const modelIdentity = modelIdentityFromWire(proof.model_identity);
  const image = proof.image;
  const backend = proof.backend;

  if (!challenge) return { crypto_verified: false, error: "invalid_challenge" };
  if (!genesisHash) return { crypto_verified: false, error: "invalid_genesis_hash" };
  if (bareHex(genesisHash) !== bareHex(expectedGenesisBytes)) {
    return { crypto_verified: false, error: "genesis_mismatch" };
  }
  if (!account || isAllZero(account)) return { crypto_verified: false, error: "invalid_account_id" };
  if (!enclaveKey || isAllZero(enclaveKey)) return { crypto_verified: false, error: "invalid_enclave_key" };
  if (!signature || isAllZero(signature)) return { crypto_verified: false, error: "invalid_or_zero_signature" };
  if (!modelIdentity) return { crypto_verified: false, error: "invalid_model_identity" };
  if (typeof proof.ready !== "boolean") return { crypto_verified: false, error: "invalid_ready_flag" };
  if (!image || typeof image.version !== "string" || typeof image.revision !== "string") {
    return { crypto_verified: false, error: "invalid_image_metadata" };
  }
  if (
    backend !== undefined &&
    (!backend ||
      typeof backend !== "object" ||
      typeof backend.version !== "string" ||
      typeof backend.revision !== "string" ||
      typeof backend.chat_profile !== "string")
  ) {
    return { crypto_verified: false, error: "invalid_backend_metadata" };
  }

  let accountSs58 = null;
  try {
    accountSs58 = encodeAddress(account, 42);
  } catch {
    return { crypto_verified: false, error: "account_ss58_encode_failed" };
  }

  let minerMatchesExpected = null;
  if (typeof item.expected_miner === "string" && item.expected_miner.trim()) {
    try {
      const expPub = decodeAddress(item.expected_miner.trim());
      minerMatchesExpected = bareHex(expPub) === bareHex(account);
    } catch {
      minerMatchesExpected = false;
    }
  }

  const info = {
    genesisHash,
    account,
    enclaveKey,
    modelIdentity,
    ready: proof.ready,
    image: { version: image.version, revision: image.revision },
    ...(backend
      ? {
          backend: {
            version: backend.version,
            revision: backend.revision,
            chat_profile: backend.chat_profile,
          },
        }
      : {}),
  };

  let sigOk = false;
  try {
    sigOk = sr25519Verify(sessionInfoMessage(challenge, info), signature, enclaveKey);
  } catch {
    sigOk = false;
  }

  const identityFields = {
    account_ss58: accountSs58,
    account_hex: bareHex(account),
    enclave_key_hex: bareHex(enclaveKey),
    model_hash_hex: bareHex(modelIdentity.modelHash),
    precision_code: modelIdentity.precision,
    miner_matches_expected: minerMatchesExpected,
    proof_version: backend ? 2 : 1,
  };

  if (!sigOk) {
    return {
      crypto_verified: false,
      ...identityFields,
      error: "sr25519_signature_invalid",
    };
  }

  if (!proof.ready) {
    return {
      crypto_verified: false,
      signed_unready: true,
      ...identityFields,
      error: "signed_not_ready",
    };
  }

  return {
    crypto_verified: true,
    ...identityFields,
    error: null,
  };
}

function unsignedBigInt(value) {
  if (typeof value === "number" && Number.isSafeInteger(value) && value >= 0) {
    return BigInt(value);
  }
  if (typeof value === "string" && /^\d{1,39}$/.test(value.trim())) {
    return BigInt(value.trim());
  }
  return undefined;
}

function normalizeHex0x(val) {
  if (typeof val !== "string") return "";
  const clean = val.trim().toLowerCase();
  return clean.startsWith("0x") ? clean : `0x${clean}`;
}

function verifyOfferItem(item, expectedGenesisBytes, finalizedBlock) {
  const raw = item?.raw;
  if (!raw || typeof raw !== "object") {
    return { crypto_verified: false, error: "missing_offer_payload" };
  }
  const offerObj = raw.offer && typeof raw.offer === "object" ? raw.offer : raw;
  const sigStr = normalizeHex0x(raw.minerSignature || raw.signature || offerObj.signature || "");
  if (!isHex(sigStr, 512)) {
    return { crypto_verified: false, error: "invalid_signature_length" };
  }
  const minerSignature = hexToU8a(sigStr);
  if (isAllZero(minerSignature)) {
    return { crypto_verified: false, error: "zero_signature" };
  }

  const minerAddr = typeof offerObj.miner === "string" ? offerObj.miner.trim() : "";
  const modelHashStr = normalizeHex0x(offerObj.modelHash || offerObj.model_hash || "");
  const enclaveKeyStr = normalizeHex0x(offerObj.enclaveKey || offerObj.enclave_key || "");
  const minEscrow = unsignedBigInt(offerObj.minEscrow ?? offerObj.min_escrow);
  const maxDuration = unsignedBigInt(offerObj.maxDuration ?? offerObj.max_duration);
  const expiry = unsignedBigInt(offerObj.expiry ?? offerObj.expiryBlock ?? offerObj.expiry_block);
  const nonce = unsignedBigInt(offerObj.nonce);
  const precision = offerObj.precision;
  const maxTurns = offerObj.maxTurns ?? offerObj.max_turns;
  const reattestEvery = offerObj.reattestEvery ?? offerObj.reattest_every;
  const capacityHint = offerObj.capacityHint ?? offerObj.capacity_hint;

  if (
    !minerAddr ||
    !isHex(modelHashStr, 256) ||
    !isHex(enclaveKeyStr, 256) ||
    minEscrow === undefined ||
    maxDuration === undefined ||
    expiry === undefined ||
    nonce === undefined ||
    ![precision, maxTurns, reattestEvery, capacityHint].every(Number.isSafeInteger)
  ) {
    return { crypto_verified: false, error: "incomplete_signed_offer_fields" };
  }

  let minerPubKey;
  try {
    minerPubKey = decodeAddress(minerAddr);
  } catch {
    return { crypto_verified: false, error: "invalid_miner_ss58" };
  }

  let minerMatchesExpected = null;
  if (typeof item.expected_miner === "string" && item.expected_miner.trim()) {
    try {
      const expPub = decodeAddress(item.expected_miner.trim());
      minerMatchesExpected = bareHex(expPub) === bareHex(minerPubKey);
    } catch {
      minerMatchesExpected = false;
    }
  }

  const offer = {
    miner: minerAddr,
    modelHash: hexToU8a(modelHashStr),
    precision,
    enclaveKey: hexToU8a(enclaveKeyStr),
    minEscrow,
    maxTurns,
    maxDuration,
    reattestEvery,
    capacityHint,
    expiry,
    nonce,
    ...(offerObj.feeProfile !== undefined ? { feeProfile: offerObj.feeProfile } : {}),
    ...(offerObj.forward !== undefined ? { forward: offerObj.forward } : {}),
  };

  const identityFields = {
    miner_ss58: minerAddr,
    miner_hex: bareHex(minerPubKey),
    enclave_key_hex: bareHex(offer.enclaveKey),
    model_hash_hex: bareHex(offer.modelHash),
    precision_code: precision,
    miner_matches_expected: minerMatchesExpected,
    expiry_block: Number(expiry <= BigInt(Number.MAX_SAFE_INTEGER) ? expiry : 0n) || null,
    max_duration_blocks: Number(maxDuration <= BigInt(Number.MAX_SAFE_INTEGER) ? maxDuration : 0n) || null,
  };

  let sigOk = false;
  try {
    const msg = sessionOfferMessage(expectedGenesisBytes, offer);
    sigOk = verify(minerPubKey, msg, minerSignature);
  } catch (err) {
    return {
      crypto_verified: false,
      ...identityFields,
      error: `offer_verify_exception:${String(err?.message || err).slice(0, 100)}`,
    };
  }

  let expired = null;
  if (typeof finalizedBlock === "number" && Number.isFinite(finalizedBlock) && finalizedBlock > 0) {
    expired = expiry <= BigInt(Math.trunc(finalizedBlock));
  }

  return {
    crypto_verified: sigOk,
    expired,
    ...identityFields,
    error: !sigOk ? "offer_sr25519_signature_invalid" : expired ? "offer_expired" : null,
  };
}

async function main() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  const inputText = Buffer.concat(chunks).toString("utf8").trim();
  if (!inputText) {
    process.stdout.write(JSON.stringify({ ok: false, error: "empty_stdin" }) + "\n");
    process.exit(1);
  }
  const payload = JSON.parse(inputText);
  const genesisBytes = hexField(payload.genesis_hash, 32);
  if (!genesisBytes) {
    process.stdout.write(JSON.stringify({ ok: false, error: "invalid_genesis_hash" }) + "\n");
    process.exit(1);
  }

  await ready();

  const infoResults = {};
  for (const item of Array.isArray(payload.info_proofs) ? payload.info_proofs : []) {
    if (!item || typeof item.endpoint !== "string") continue;
    infoResults[item.endpoint] = verifyInfoProofItem(item, genesisBytes);
  }

  const offerResults = {};
  const finBlock = typeof payload.finalized_block === "number" ? payload.finalized_block : null;
  for (const item of Array.isArray(payload.offers) ? payload.offers : []) {
    if (!item || typeof item.endpoint !== "string") continue;
    offerResults[item.endpoint] = verifyOfferItem(item, genesisBytes, finBlock);
  }

  process.stdout.write(
    JSON.stringify({
      ok: true,
      sdk_version: "0.17.1",
      info_proofs: infoResults,
      offers: offerResults,
    }) + "\n"
  );
}

main().catch((err) => {
  process.stdout.write(JSON.stringify({ ok: false, error: String(err?.message || err) }) + "\n");
  process.exit(1);
});
