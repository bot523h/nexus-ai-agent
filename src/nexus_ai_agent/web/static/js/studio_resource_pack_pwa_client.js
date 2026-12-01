/**
 * NAGAR Studio Mobile PWA Resource Pack Installer & PROMETHEUS Playground Client (ES2022).
 *
 * Implements:
 * 1. PubgResourceGateController: Fresh-device PUBG-style mandatory core gate &
 *    selective category drawer (Hair, Makeup, Skin, Grime & FX, Facial Features, Wardrobe).
 * 2. OpfsPackInstaller: Device-side Origin Private File System (OPFS) + IndexedDB +
 *    HTTP 206 Range resume + WebCrypto SHA-256 & RFC 6962 Merkle proof verification.
 * 3. PrometheusPlaygroundClient: Interactive 2x2 Counterfactual Universe Quadrant
 *    controller (U0 -> U1, U2, U3) with multi-physics & MORPHEUS intervention controls.
 */

export const DEVICE_PACK_STATES = Object.freeze({
  NOT_INSTALLED: "NOT_INSTALLED",
  PLANNED: "PLANNED",
  DOWNLOADING: "DOWNLOADING",
  VERIFYING: "VERIFYING",
  INSTALLED: "INSTALLED",
  ACTIVE: "ACTIVE",
  FAILED: "FAILED",
  CORRUPT: "CORRUPT",
  UPDATE_AVAILABLE: "UPDATE_AVAILABLE",
});

export const VALID_STATE_TRANSITIONS = Object.freeze({
  NOT_INSTALLED: Object.freeze(["PLANNED"]),
  PLANNED: Object.freeze(["DOWNLOADING", "FAILED"]),
  DOWNLOADING: Object.freeze(["DOWNLOADING", "VERIFYING", "FAILED", "CORRUPT"]),
  VERIFYING: Object.freeze(["INSTALLED", "CORRUPT", "FAILED"]),
  INSTALLED: Object.freeze(["ACTIVE", "FAILED"]),
  ACTIVE: Object.freeze(["UPDATE_AVAILABLE", "NOT_INSTALLED"]),
  UPDATE_AVAILABLE: Object.freeze(["PLANNED", "ACTIVE"]),
  FAILED: Object.freeze(["PLANNED", "NOT_INSTALLED"]),
  CORRUPT: Object.freeze(["PLANNED", "NOT_INSTALLED"]),
});

const DB_NAME = "nagar_studio_appearance_opfs_v2";
const DB_VERSION = 1;
const STORE_PACKS = "pack_states";
const STORE_OFFSETS = "range_offsets";

function bytesToHex(uint8) {
  let out = "";
  for (let i = 0; i < uint8.length; i += 1) {
    out += uint8[i].toString(16).padStart(2, "0");
  }
  return out;
}

function hexToBytes(hex) {
  if (typeof hex !== "string" || hex.length % 2 !== 0) {
    throw new Error("Invalid hex digest length");
  }
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i += 1) {
    out[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

function constantTimeHexEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

async function sha256Bytes(uint8) {
  const digestBuffer = await crypto.subtle.digest("SHA-256", uint8);
  return new Uint8Array(digestBuffer);
}

async function verifyRfc6962MerkleProof(assetId, contentHashHex, merkleRootHex, proofSteps) {
  const encoder = new TextEncoder();
  const body = encoder.encode(`${assetId}:${contentHashHex}`);
  const leafInput = new Uint8Array(1 + body.length);
  leafInput[0] = 0x00;
  leafInput.set(body, 1);

  let current = await sha256Bytes(leafInput);
  for (const step of proofSteps) {
    const [direction, siblingHex] = step;
    const sibling = hexToBytes(siblingHex);
    const nodeInput = new Uint8Array(1 + current.length + sibling.length);
    nodeInput[0] = 0x01;
    if (direction === "L") {
      nodeInput.set(sibling, 1);
      nodeInput.set(current, 1 + sibling.length);
    } else if (direction === "R") {
      nodeInput.set(current, 1);
      nodeInput.set(sibling, 1 + current.length);
    } else {
      return false;
    }
    current = await sha256Bytes(nodeInput);
  }
  return constantTimeHexEqual(bytesToHex(current), merkleRootHex);
}

function openPackIndexedDb() {
  return new Promise((resolve, reject) => {
    const req = globalThis.indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_PACKS)) {
        db.createObjectStore(STORE_PACKS, { keyPath: "packKey" });
      }
      if (!db.objectStoreNames.contains(STORE_OFFSETS)) {
        db.createObjectStore(STORE_OFFSETS, { keyPath: "partKey" });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

function idbPut(db, storeName, record) {
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, "readwrite");
    tx.objectStore(storeName).put(record);
    tx.oncomplete = () => resolve(record);
    tx.onerror = () => reject(tx.error);
  });
}

function idbGet(db, storeName, key) {
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, "readonly");
    const req = tx.objectStore(storeName).get(key);
    req.onsuccess = () => resolve(req.result || null);
    req.onerror = () => reject(req.error);
  });
}

export class OpfsPackInstaller {
  constructor({ apiBase = "/api/studio/v2", chunkSizeBytes = 65536, safetyMarginBytes = 1048576 } = {}) {
    this.apiBase = apiBase;
    this.chunkSizeBytes = chunkSizeBytes;
    this.safetyMarginBytes = safetyMarginBytes;
  }

  assertTransition(fromState, toState) {
    const allowed = VALID_STATE_TRANSITIONS[fromState];
    if (!allowed || !allowed.includes(toState)) {
      throw new Error(`Illegal device pack state transition: ${fromState} -> ${toState}`);
    }
  }

  async checkQuotaPreflight(netRequiredBytes) {
    const estimate = await navigator.storage.estimate();
    const usage = Number(estimate.usage || 0);
    const quota = Number(estimate.quota || 0);
    const totalNeeded = usage + netRequiredBytes + this.safetyMarginBytes;
    return {
      allowed: quota > 0 && totalNeeded <= quota,
      usage,
      quota,
      availableBytes: Math.max(0, quota - usage),
      totalNeeded,
    };
  }

  async getOpfsSubdir(name) {
    const root = await navigator.storage.getDirectory();
    return root.getDirectoryHandle(name, { create: true });
  }

  async installOrResumePack(packBundle, proofsByAssetId = {}) {
    const db = await openPackIndexedDb();
    const packKey = `${packBundle.pack_id}@${packBundle.version}`;
    const existing = await idbGet(db, STORE_PACKS, packKey);
    let currentState = existing ? existing.state : DEVICE_PACK_STATES.NOT_INSTALLED;

    if (currentState !== DEVICE_PACK_STATES.DOWNLOADING) {
      this.assertTransition(currentState, DEVICE_PACK_STATES.PLANNED);
      currentState = DEVICE_PACK_STATES.PLANNED;
      await idbPut(db, STORE_PACKS, { packKey, packId: packBundle.pack_id, version: packBundle.version, state: currentState });

      const quotaCheck = await this.checkQuotaPreflight(packBundle.total_bytes);
      if (!quotaCheck.allowed) {
        this.assertTransition(currentState, DEVICE_PACK_STATES.FAILED);
        await idbPut(db, STORE_PACKS, {
          packKey,
          packId: packBundle.pack_id,
          version: packBundle.version,
          state: DEVICE_PACK_STATES.FAILED,
          reason: "INSUFFICIENT_DEVICE_STORAGE_QUOTA",
        });
        throw new Error("INSUFFICIENT_DEVICE_STORAGE_QUOTA");
      }
      this.assertTransition(currentState, DEVICE_PACK_STATES.DOWNLOADING);
      currentState = DEVICE_PACK_STATES.DOWNLOADING;
      await idbPut(db, STORE_PACKS, { packKey, packId: packBundle.pack_id, version: packBundle.version, state: currentState });
    }

    const partsDir = await this.getOpfsSubdir("parts");
    const casDir = await this.getOpfsSubdir("cas");
    const quarantineDir = await this.getOpfsSubdir("quarantine");

    const assembledBuffers = new Map();
    for (const asset of packBundle.assets) {
      const partKey = `${packBundle.pack_id}_${packBundle.version}_${asset.asset_id}`;
      const savedOffsetRec = await idbGet(db, STORE_OFFSETS, partKey);
      let offset = savedOffsetRec ? Number(savedOffsetRec.offset) : 0;
      const fullBuffer = new Uint8Array(asset.size_bytes);

      if (offset > 0) {
        const partHandle = await partsDir.getFileHandle(`${partKey}.part`, { create: true });
        const partFile = await partHandle.getFile();
        const persisted = new Uint8Array(await partFile.arrayBuffer());
        fullBuffer.set(persisted.subarray(0, offset), 0);
      }

      while (offset < asset.size_bytes) {
        const end = Math.min(offset + this.chunkSizeBytes - 1, asset.size_bytes - 1);
        const rangeUrl = `${this.apiBase}/marketplace/packs/${encodeURIComponent(packBundle.pack_id)}/assets/${encodeURIComponent(asset.asset_id)}/range`;
        const response = await fetch(rangeUrl, {
          method: "GET",
          headers: { Range: `bytes=${offset}-${end}` },
        });
        if (response.status !== 206) {
          this.assertTransition(currentState, DEVICE_PACK_STATES.FAILED);
          await idbPut(db, STORE_PACKS, { packKey, state: DEVICE_PACK_STATES.FAILED, reason: `HTTP_${response.status}` });
          throw new Error(`Unexpected range response status: ${response.status}`);
        }
        const sliceBytes = new Uint8Array(await response.arrayBuffer());
        fullBuffer.set(sliceBytes, offset);
        offset += sliceBytes.length;

        const partHandle = await partsDir.getFileHandle(`${partKey}.part`, { create: true });
        const writable = await partHandle.createWritable();
        await writable.write(fullBuffer.subarray(0, offset));
        await writable.close();
        await idbPut(db, STORE_OFFSETS, { partKey, offset });
      }
      assembledBuffers.set(asset.asset_id, fullBuffer);
    }

    this.assertTransition(currentState, DEVICE_PACK_STATES.VERIFYING);
    currentState = DEVICE_PACK_STATES.VERIFYING;
    await idbPut(db, STORE_PACKS, { packKey, packId: packBundle.pack_id, version: packBundle.version, state: currentState });

    for (const asset of packBundle.assets) {
      const bytes = assembledBuffers.get(asset.asset_id);
      const digestHex = bytesToHex(await sha256Bytes(bytes));
      const proof = proofsByAssetId[asset.asset_id] || [];
      const merkleOk = await verifyRfc6962MerkleProof(
        asset.asset_id,
        digestHex,
        packBundle.merkle_root,
        proof,
      );
      if (!constantTimeHexEqual(digestHex, asset.content_hash) || !merkleOk) {
        this.assertTransition(currentState, DEVICE_PACK_STATES.CORRUPT);
        const corruptHandle = await quarantineDir.getFileHandle(
          `${packBundle.pack_id}_${packBundle.version}_${asset.asset_id}.corrupt`,
          { create: true },
        );
        const corruptWriter = await corruptHandle.createWritable();
        await corruptWriter.write(bytes);
        await corruptWriter.close();
        await idbPut(db, STORE_PACKS, { packKey, packId: packBundle.pack_id, version: packBundle.version, state: DEVICE_PACK_STATES.CORRUPT });
        throw new Error(`CORRUPT_PACK_ASSET:${asset.asset_id}`);
      }
      const casHandle = await casDir.getFileHandle(asset.content_hash, { create: true });
      const casWriter = await casHandle.createWritable();
      await casWriter.write(bytes);
      await casWriter.close();
    }

    this.assertTransition(currentState, DEVICE_PACK_STATES.INSTALLED);
    currentState = DEVICE_PACK_STATES.INSTALLED;
    await idbPut(db, STORE_PACKS, { packKey, packId: packBundle.pack_id, version: packBundle.version, state: currentState });

    this.assertTransition(currentState, DEVICE_PACK_STATES.ACTIVE);
    currentState = DEVICE_PACK_STATES.ACTIVE;
    await idbPut(db, STORE_PACKS, {
      packKey,
      packId: packBundle.pack_id,
      version: packBundle.version,
      merkleRoot: packBundle.merkle_root,
      state: currentState,
    });
    return { packId: packBundle.pack_id, version: packBundle.version, state: currentState };
  }
}

export class PubgResourceGateController {
  constructor({ installer, apiBase = "/api/studio/v2" }) {
    this.installer = installer;
    this.apiBase = apiBase;
    this.categories = Object.freeze([
      "hair",
      "makeup",
      "skin",
      "grime_fx",
      "facial_features",
      "wardrobe",
      "color_lut",
    ]);
  }

  async fetchGateStatus() {
    const resp = await fetch(`${this.apiBase}/marketplace/gate-status`, { method: "GET" });
    if (!resp.ok) {
      throw new Error(`Gate status request failed: ${resp.status}`);
    }
    return resp.json();
  }

  async fetchCatalog() {
    const resp = await fetch(`${this.apiBase}/marketplace/catalog`, { method: "GET" });
    if (!resp.ok) {
      throw new Error(`Catalog request failed: ${resp.status}`);
    }
    return resp.json();
  }

  renderGateModal(container, gateReport, catalogData) {
    while (container.firstChild) {
      container.removeChild(container.firstChild);
    }
    const wrapper = document.createElement("section");
    wrapper.className = "nagar-pubg-resource-gate";

    const heading = document.createElement("h2");
    heading.textContent =
      gateReport.gate_status === "READY"
        ? "NAGAR Appearance Marketplace Ready"
        : `Core Resource Pack Action: ${gateReport.gate_status}`;
    wrapper.appendChild(heading);

    const drawer = document.createElement("div");
    drawer.className = "nagar-pack-drawer";
    for (const pack of catalogData.packs || []) {
      const card = document.createElement("article");
      card.className = "nagar-pack-card";
      const title = document.createElement("h3");
      title.textContent = `${pack.title_en} (${pack.version})`;
      card.appendChild(title);
      drawer.appendChild(card);
    }
    wrapper.appendChild(drawer);
    container.appendChild(wrapper);
    return wrapper;
  }
}

export class PrometheusPlaygroundClient {
  constructor({ apiBase = "/api/studio/v2" } = {}) {
    this.apiBase = apiBase;
    this.interventions = {
      keyLightAzimuthDeg: 35.0,
      fogExtinctionSigmaT: 0.04,
      anamorphicSqueezeRatio: 1.8,
      cameraPositionDeltaM: [0.25, 0.05, -0.35],
      actorInterpersonalDistanceM: 1.6,
      roomRt60Seconds: 0.85,
      chronosRainRateMmHr: 12.0,
      selectedHairAssetId: "hair.curly.long.001",
      selectedMakeupAssetId: "makeup.lipstick.satin.001",
    };
  }

  updateSliderIntervention(key, value) {
    if (!(key in this.interventions)) {
      throw new Error(`Unknown playground intervention slider: ${key}`);
    }
    this.interventions = { ...this.interventions, [key]: value };
    return this.interventions;
  }

  async runCounterfactualQuadrant(requestPayload) {
    const resp = await fetch(`${this.apiBase}/playground/counterfactual-run`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(requestPayload),
    });
    if (!resp.ok) {
      throw new Error(`Counterfactual playground run failed: ${resp.status}`);
    }
    return resp.json();
  }

  async verifyL4Certification(runPayload) {
    const resp = await fetch(`${this.apiBase}/playground/verify-l4`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(runPayload),
    });
    if (!resp.ok) {
      throw new Error(`L4 verification failed: ${resp.status}`);
    }
    return resp.json();
  }

  renderQuadrantViewer(container, runReceipt) {
    while (container.firstChild) {
      container.removeChild(container.firstChild);
    }
    const grid = document.createElement("div");
    grid.className = "prometheus-quadrant-2x2";
    for (const branchLabel of ["U0", "U1", "U2", "U3"]) {
      const cell = document.createElement("div");
      cell.className = "prometheus-quadrant-cell";
      cell.textContent = `${branchLabel} :: W1=${String(runReceipt.wasserstein_by_branch?.[branchLabel] ?? 0)}`;
      grid.appendChild(cell);
    }
    container.appendChild(grid);
    return grid;
  }
}
