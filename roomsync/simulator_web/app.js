const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
/**
 * roomsync/simulator_web/app.js
 * ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
 * Live controller for the Photorealistic RoomSync Bedroom Concert Simulator.
 *
 * Modes:
 *   - `live`: Real-time 1-to-1 virtual bedroom mirror of your running
 *             RoomSync Desktop / Autopilot app (and direct Cider fallback),
 *             with live album artwork rendered directly on the 3D center monitor.
 *   - `solo`: Interactive Maestro V6 concert preview with waveform scrubber,
 *             dramatic landmarks, and 6-axis scorecard.
 */

import { BedroomRenderer, CAMERA_PRESETS, FixturePhotometricState } from "/static/renderer.js";
import { BeatMonitorSynth } from "/static/audio_preview.js";

const ENGINE_META = {
  v6: { label: "Maestro V6", pillClass: "v6", badgeClass: "v6" },
};

const state = {
  viewMode: "live", // "live" or "solo" (Maestro V6)
  pwmSmoothing: true,
  monitorDim: 0.75,
  syncCider: true,
  activeSongId: "",
  catalogVersion: 0,
  camera: { ...CAMERA_PRESETS.desk_pov, target: [...CAMERA_PRESETS.desk_pov.target] },
  targetCamera: { ...CAMERA_PRESETS.desk_pov, target: [...CAMERA_PRESETS.desk_pov.target] },
  loaded: null,
  timeS: 0.0,
  durationS: 180.0,
  paused: true,
  speed: 1.0,
  liveV6: null,
  liveRoom: null,
  hasAudioFile: false,
  artworkKey: "",
  artworkRetryTimer: null,
};

const photoV6 = new FixturePhotometricState();
const photoLive = new FixturePhotometricState();
const synth = new BeatMonitorSynth();

let rendererA = null;
let eventSource = null;
let refreshingState = false;

// DOM refs
const $ = (id) => document.getElementById(id);
const stageWrap = $("stage-wrap");
const timelineCanvas = $("timeline-canvas");
const timelineWrap = $("timeline-wrap");
const localAudio = $("local-audio");

function getEngineSnap() {
  return state.liveV6;
}

function getEngineScorecard() {
  return state.loaded?.scorecard_v6;
}

function fmtTime(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const m = Math.floor(s / 60);
  const rem = s - m * 60;
  return `${m}:${rem < 10 ? "0" : ""}${rem.toFixed(1)}`;
}

function fmtTimeShort(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const m = Math.floor(s / 60);
  const rem = Math.floor(s - m * 60);
  return `${m}:${rem < 10 ? "0" : ""}${rem}`;
}

function showToast(msg) {
  const el = $("loading-toast");
  el.textContent = msg;
  el.classList.add("show");
}

function hideToast() {
  $("loading-toast").classList.remove("show");
}

function buildSegmentDots(containerId, count) {
  const el = $(containerId);
  el.innerHTML = "";
  for (let i = 0; i < count; i++) {
    const d = document.createElement("div");
    d.className = "seg-dot";
    el.appendChild(d);
  }
}

function rgbCss(rgb, bri) {
  const scale = bri > 0 ? (0.22 + 0.78 * (bri / 100)) : 0.0;
  const r = Math.round((rgb?.[0] ?? 0) * scale);
  const g = Math.round((rgb?.[1] ?? 0) * scale);
  const b = Math.round((rgb?.[2] ?? 0) * scale);
  return `rgb(${r},${g},${b})`;
}

// ---------------------------------------------------------------------------
// Live Album Artwork Loader (Center 3D Monitor Texture)
// ---------------------------------------------------------------------------
function syncArtwork(key, attempt = 0) {
  const cleanKey = key || "";
  if (attempt === 0 && cleanKey === state.artworkKey) return;
  if (state.artworkRetryTimer) {
    clearTimeout(state.artworkRetryTimer);
    state.artworkRetryTimer = null;
  }
  state.artworkKey = cleanKey;

  const thumb = $("live-art-thumb");
  const fallback = $("live-art-fallback");

  if (!cleanKey) {
    rendererA?.setArtworkImage(null);
    thumb.style.display = "none";
    fallback.style.display = "";
    return;
  }

  const img = new Image();
  img.crossOrigin = "anonymous";
  img.onload = () => {
    if (state.artworkKey !== cleanKey) return;
    rendererA?.setArtworkImage(img);
    thumb.src = img.src;
    thumb.style.display = "";
    fallback.style.display = "none";
  };
  img.onerror = () => {
    if (state.artworkKey !== cleanKey) return;
    if (attempt < 5) {
      state.artworkRetryTimer = setTimeout(() => syncArtwork(cleanKey, attempt + 1), 450);
    }
  };
  img.src = `/api/artwork?key=${encodeURIComponent(cleanKey)}&t=${attempt}`;
}

// ---------------------------------------------------------------------------
// API Helpers
// ---------------------------------------------------------------------------
async function postJson(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return res.json();
}

async function sendTransport(action, extra = {}) {
  const res = await postJson("/api/transport", { action, ...extra });
  if (typeof res.time_s === "number") state.timeS = res.time_s;
  if (typeof res.paused === "boolean") state.paused = res.paused;
  if (typeof res.speed === "number") state.speed = res.speed;
  if (typeof res.sync_cider === "boolean") state.syncCider = res.sync_cider;
  updateTransportButtons();
  updateCiderSyncButton();
  return res;
}

async function setCiderSync(enabled) {
  const res = await postJson("/api/sync", { sync_cider: Boolean(enabled) });
  state.syncCider = Boolean(res.sync_cider);
  updateCiderSyncButton();
}

async function loadSong(songId, palette, density) {
  showToast(palette ? "Compiling Maestro V6…" : "Loading saved show…");
  try {
    const data = await postJson("/api/load", { song_id: songId, palette, density });
    applyFullState(data, false);
    if (state.hasAudioFile) {
      localAudio.pause();
      localAudio.currentTime = 0;
    }
  } finally {
    hideToast();
  }
}

async function refreshFullStateInBackground() {
  if (refreshingState) return;
  refreshingState = true;
  try {
    const res = await fetch("/api/state");
    const data = await res.json();
    applyFullState(data, false);
  } catch {
    // ignore transient poll errors
  } finally {
    refreshingState = false;
  }
}

function applyFullState(data, applyInitialViewMode = false) {
  const selSong = $("sel-song");
  const incomingCatVer = Number(data.catalog_version || 1);
  if (data.songs && (!selSong.options.length || incomingCatVer !== state.catalogVersion)) {
    state.catalogVersion = incomingCatVer;
    selSong.innerHTML = "";
    for (const s of data.songs) {
      const opt = document.createElement("option");
      opt.value = s.song_id;
      opt.dataset.source = s.source;
      const suffix = s.source === "learned" ? " · Learned" : (s.has_rhythm ? "" : " (DSP Beat)");
      opt.textContent = `${s.artist} — ${s.title}${suffix}`;
      selSong.appendChild(opt);
    }
  }
  state.activeSongId = data.active_song_id || selSong.value;
  selSong.value = state.activeSongId;

  const selPal = $("sel-palette");
  if (!selPal.options.length && data.palettes) {
    for (const p of data.palettes) {
      const opt = document.createElement("option");
      opt.value = p;
      opt.textContent = p === "auto" ? "Automatic" : p.replace(/_/g, " ");
      selPal.appendChild(opt);
    }
  }
  const saved = data.can_recompose === false || data.loaded?.song?.source === "learned";
  const defaults = data.preview_defaults;
  selPal.value = defaults?.palette || data.active_palette || "auto";

  const selDen = $("sel-density");
  if (!selDen.options.length && data.densities) {
    for (const d of data.densities) {
      const opt = document.createElement("option");
      opt.value = d;
      opt.textContent = d[0].toUpperCase() + d.slice(1);
      selDen.appendChild(opt);
    }
  }
  selDen.value = defaults?.density || data.active_density || "concert";
  selPal.disabled = selDen.disabled = saved;
  $("palette-field").hidden = $("density-field").hidden = saved;
  $("saved-settings").hidden = !saved;
  if (saved) {
    const palette = data.loaded?.v6?.palette_name;
    const density = data.can_recompose === false && data.active_density;
    $("saved-preset").textContent = [palette, density && density + " density"].filter(Boolean).join(" · ");
  }

  if (typeof data.sync_cider === "boolean") state.syncCider = data.sync_cider;

  state.loaded = data.loaded || null;
  if (data.transport) {
    state.timeS = data.transport.time_s;
    state.durationS = data.transport.duration_s;
    state.paused = data.transport.paused;
    state.speed = data.transport.speed;
  }
  if (data.live) {
    state.liveV6 = data.live.v6;
    photoV6.ingestSnapshot(state.liveV6);
  }
  if (data.live_room) {
    state.liveRoom = data.live_room;
    photoLive.ingestSnapshot(state.liveRoom);
    syncArtwork(state.liveRoom.playback?.artwork_key || "");
  }

  if (state.loaded) {
    const ld = state.loaded;
    renderLandmarks(ld.landmarks || []);
    renderScorecard(ld.scorecard_v6, ld.v6);
  }

  if (applyInitialViewMode) {
    const params = new URLSearchParams(window.location.search);
    const requested = params.get("mode") || data.initial_mode || "live";
    setViewMode(requested === "solo" ? "solo" : "live");
  }

  updateCiderSyncButton();
  updateTransportButtons();
  updateHeaderStatus();
  updatePaneHUDs();
  drawTimeline();
}

function renderLandmarks(landmarks) {
  const bar = $("landmarks-bar");
  bar.innerHTML = "";
  for (const lm of landmarks) {
    const btn = document.createElement("button");
    btn.className = "lm-btn" + (lm.role === "climax" ? " climax" : "");
    btn.textContent = lm.label;
    btn.title = `Jump to ${fmtTime(lm.time_s)} (section at ${fmtTime(lm.exact_s)})`;
    btn.addEventListener("click", async () => {
      await seekTo(lm.time_s);
      if (state.paused) {
        await playToggle(true);
      }
    });
    bar.appendChild(btn);
  }
}

function renderScorecard(sc6, sum6) {
  if (!sc6) return;
  $("sc-delta").textContent = `Maestro V6 ${sc6.overall_score.toFixed(1)} / 100`;

  const axes = [
    ["dynamic_arc", "Dynamic Arc & Headroom"],
    ["musical_alignment", "Beat & Structural Sync"],
    ["spatial_choreography", "Spatial 3D Choreography"],
    ["color_craft", "OKLCH Color & Contrast"],
    ["expressive_pacing", "Expressive Pacing"],
    ["hardware_cleanliness", "Hardware / BLE Budget"],
  ];

  const rows = $("sc-rows");
  rows.innerHTML = axes.map(([key, label]) => {
    const rawVal = sc6.axes[key];
    const v6 = typeof rawVal === "number" ? rawVal : null;
    const textVal = v6 === null ? "N/A" : v6.toFixed(0);
    const widthPct = v6 === null ? 0 : v6;
    return `
      <div class="sc-row">
        <div class="sc-row-head">
          <span>${label}</span>
          <span class="sc-vals"><span class="v6">${textVal}</span></span>
        </div>
        <div class="sc-bars">
          <div class="sc-track"><div class="sc-fill-v6" style="width:${widthPct}%"></div></div>
        </div>
      </div>
    `;
  }).join("");

  $("sc-meta").innerHTML = `
    <div><strong>Maestro V6:</strong> ${sum6?.palette_name || "—"} (${sum6?.cues?.length ?? 0} cues · ${sum6?.generation_ms ?? 0} ms)</div>
  `;
}

// ---------------------------------------------------------------------------
// Live HUD Updates
// ---------------------------------------------------------------------------
function updateFixtureStrip(prefix, snap) {
  if (!snap) return;
  const h6 = snap.h6076;
  const h1 = snap.h617a;
  const zg = snap.zengge;

  if (h6) {
    const dots = $(`dots-${prefix}-6076`).children;
    for (let i = 0; i < dots.length; i++) {
      dots[i].style.backgroundColor = rgbCss(h6.segments?.[i] || h6.color, h6.brightness);
    }
    $(`bri-${prefix}-6076`).textContent = h6.virtual ? `${h6.brightness}%·V` : (h6.connected === false ? "Off" : `${h6.brightness}%`);
  }
  if (h1) {
    const dots = $(`dots-${prefix}-617a`).children;
    for (let i = 0; i < dots.length; i++) {
      dots[i].style.backgroundColor = rgbCss(h1.segments?.[i] || h1.color, h1.brightness);
    }
    $(`bri-${prefix}-617a`).textContent = h1.virtual ? `${h1.brightness}%·V` : (h1.connected === false ? "Off" : `${h1.brightness}%`);
  }
  if (zg) {
    $(`dot-${prefix}-zengge`).style.backgroundColor = rgbCss(zg.color, zg.brightness);
    $(`bri-${prefix}-zengge`).textContent = zg.virtual ? `${zg.brightness}%·V` : (zg.connected === false ? "Off" : `${zg.brightness}%`);
  }
}

function updateEnginePane(prefix, engineKey) {
  const meta = ENGINE_META[engineKey] || ENGINE_META.v6;
  const snap = getEngineSnap(engineKey);
  const scorecard = getEngineScorecard(engineKey);

  $(`badge-${prefix}`).className = `engine-badge ${meta.badgeClass}`.trim();
  $(`pill-${prefix}`).className = `badge-pill ${meta.pillClass}`;
  $(`pill-${prefix}`).textContent = meta.label;

  if (!snap) return;
  const tel = snap.telemetry || {};
  $(`sec-${prefix}`).textContent = tel.active_section || "Opening";
  $(`cue-${prefix}`).textContent = tel.active_cue_label || "—";
  $(`score-${prefix}`).innerHTML = scorecard
    ? `Score <strong>${scorecard.overall_score.toFixed(1)}</strong>`
    : "Score <strong>—</strong>";
  $(`pkt-${prefix}`).textContent = `${tel.cues_executed || 0} cues · ${tel.total_packets || 0} packets`;

  const fxEl = $(`fx-${prefix}`);
  if (tel.is_effect_active && tel.active_effect_type) {
    fxEl.textContent = tel.active_effect_type;
    fxEl.classList.add("visible");
  } else {
    fxEl.classList.remove("visible");
  }

  updateFixtureStrip(prefix, snap);
}

function updateHeaderStatus() {
  const lr = state.liveRoom;
  const mark = $("brand-mark");
  const sub = $("song-dna-sub");

  if (state.viewMode === "live") {
    const src = lr?.source || "offline";
    mark.className = "brand-mark" + (src === "roomsync_app" ? " live-ok" : src === "cider_direct" ? " live-cider" : "");
    if (src === "roomsync_app") {
      sub.textContent = "Desktop mirror";
    } else if (src === "cider_direct") {
      sub.textContent = "Cider direct";
    } else {
      sub.textContent = "Waiting for RoomSync Desktop or Cider…";
    }

    const modeChip = $("chip-live-mode");
    modeChip.textContent = lr?.mode_label || "Waiting…";
    modeChip.className = "status-chip" + (src === "offline" || !lr?.power_enabled ? " chip-warn" : "");

    const masterChip = $("chip-live-master");
    if (src === "roomsync_app") {
      const chillTag = lr.chill ? " · Chill" : "";
      masterChip.textContent = `Master ${lr.master_brightness ?? 100}%${chillTag}`;
      masterChip.style.display = "";
    } else {
      masterChip.style.display = "none";
    }

    const learnChip = $("chip-live-learn");
    const gen = lr?.generation || {};
    if (src === "roomsync_app" && gen.enabled && (gen.stage || gen.state === "capturing" || gen.state === "analyzing")) {
      const stageTxt = gen.stage ? `Generating Maestro V6 (${gen.stage})` : "Learning song…";
      learnChip.textContent = stageTxt;
      learnChip.style.display = "";
    } else {
      learnChip.style.display = "none";
    }

    const pb = lr?.playback || {};
    const hasTrack = Boolean(pb.title);
    $("live-track-title").textContent = hasTrack
      ? pb.title
      : (src === "roomsync_app" ? "Connected to RoomSync Desktop" : "Waiting for RoomSync Desktop or Cider");
    $("live-track-artist").textContent = hasTrack
      ? `${pb.artist || "Unknown Artist"}${pb.clock_source ? ` · ${pb.clock_source === "cider" ? "Cider" : pb.clock_source} clock` : ""}`
      : (src === "roomsync_app"
        ? "Play a song in Cider"
        : "Open RoomSync or Cider");

    const pos = Number(pb.position_s || 0);
    const dur = Number(pb.duration_s || 0);
    $("live-time-cur").textContent = fmtTimeShort(pos);
    $("live-time-dur").textContent = fmtTimeShort(dur);
    $("live-progress-fill").style.width = `${dur > 0 ? Math.min(100, (pos / dur) * 100) : 0}%`;

    const cta = $("btn-live-compare-cta");
    cta.style.display = pb.matched_song_id ? "" : "none";
  } else {
    mark.className = "brand-mark" + (state.syncCider && lr?.playback?.matched_song_id ? " live-cider" : "");
    if (state.loaded) {
      const ld = state.loaded;
      const syncTag = state.syncCider && lr?.playback?.matched_song_id === state.activeSongId ? " · Cider synced" : "";
      sub.textContent =
        `${ld.bpm.toFixed(1)} BPM (${ld.tempo_source === "ml_rhythm" ? "Beat This" : "DSP"}) · ${ld.key_name} · DR ${ld.dynamic_range_db} dB${syncTag}`;
    }
  }
}

function updateCiderSyncButton() {
  const btn = $("btn-cider-sync");
  if (!btn) return;
  const matched = Boolean(state.liveRoom?.playback?.matched_song_id);
  setSelected(btn, state.syncCider);
  btn.textContent = state.syncCider
    ? (matched ? "Cider synced" : "Auto sync")
    : "Sync off";
}

function updatePaneHUDs() {
  if (state.viewMode === "live") {
    const lr = state.liveRoom;
    const src = lr?.source || "offline";
    // Source, mode and track already live in the header and transport.
    const section = lr?.telemetry?.active_section;
    const cue = lr?.telemetry?.active_cue_label;
    const playback = lr?.playback;
    const trackLabel = playback?.artist + " — " + playback?.title;
    const detail = cue && cue !== trackLabel && cue !== playback?.title ? cue : "";
    const heading = section && section !== lr?.mode_label ? section : "";
    $("badge-a").hidden = !heading && !detail;
    $("sec-a").textContent = heading;
    $("cue-a").textContent = detail;
    $("fx-a").classList.remove("visible");
    if (lr) {
      updateFixtureStrip("a", lr);
      const rev = lr.revision || 0;
      $("pkt-a").textContent = src === "roomsync_app" ? `30 Hz · rev ${rev}` : src === "cider_direct" ? "Cider direct" : "Listening on :8765";
    }
  } else {
    $("badge-a").hidden = false;
    updateEnginePane("a", "v6");
  }
}

function updateTransportButtons() {
  $("btn-play").textContent = state.paused ? "Play" : "Pause";
  $("btn-play").classList.toggle("playing", !state.paused);
  $("time-readout").innerHTML = `${fmtTime(state.timeS)} <span>/ ${fmtTimeShort(state.durationS)}</span>`;
  document.querySelectorAll("#speed-bar .seg-btn").forEach((b) => {
    setSelected(b, Math.abs(parseFloat(b.dataset.speed) - state.speed) < 0.05);
  });
}

// ---------------------------------------------------------------------------
// 2-Track Interactive Timeline & Audio Waveform Canvas
// ---------------------------------------------------------------------------
function drawTimeline() {
  if (state.viewMode === "live") return;
  const ctx = timelineCanvas.getContext("2d");
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const w = timelineWrap.clientWidth || 800;
  const h = timelineWrap.clientHeight || 92;
  if (timelineCanvas.width !== Math.floor(w * dpr) || timelineCanvas.height !== Math.floor(h * dpr)) {
    timelineCanvas.width = Math.floor(w * dpr);
    timelineCanvas.height = Math.floor(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const ld = state.loaded;
  const dur = Math.max(1, state.durationS || 1);
  const xAt = (t) => (t / dur) * w;

  // 2 horizontal tracks: top half waveform, bottom half Maestro V6
  const rowH = Math.floor(h / 2);
  ctx.fillStyle = "rgba(255,255,255,0.06)";
  ctx.fillRect(0, rowH, w, 1);

  if (ld) {
    const wf = ld.waveform?.energy || [];
    const bw = w / Math.max(1, wf.length);
    for (let i = 0; i < wf.length; i++) {
      const e = wf[i];
      const bh = Math.max(2, e * (rowH - 4));
      ctx.fillStyle = `rgba(173, 179, 190, ${0.14 + 0.36 * e})`;
      ctx.fillRect(i * bw, rowH - 2 - bh, Math.max(1, bw - 0.8), bh);
    }

    for (const m of ld.markers || []) {
      const mx = xAt(m.time_s);
      ctx.fillStyle = m.event_type === "drop" ? "rgba(255,177,101,0.85)" : "rgba(255,177,101,0.35)";
      ctx.fillRect(mx - 0.75, 2, 1.5, rowH - 3);
    }

    const drawTrack = (summary, yTop, rh, tintFallback, accentTick) => {
      if (!summary) return;
      for (const s of summary.sections || []) {
        const x0 = xAt(s.start_s);
        const x1 = xAt(s.end_s);
        const low = (s.name || "").toLowerCase();
        let fill = tintFallback;
        if (low.includes("climax")) fill = "rgba(248, 168, 72, 0.44)";
        else if (low.includes("chorus") || low.includes("drop")) fill = "rgba(255, 177, 101, 0.30)";
        else if (low.includes("buildup") || low.includes("riser")) fill = "rgba(255, 177, 101, 0.25)";
        else if (low.includes("breakdown") || low.includes("outro") || low.includes("curtain")) fill = "rgba(173, 179, 190, 0.24)";
        else if (low.includes("solo") || low.includes("bridge")) fill = "rgba(173, 179, 190, 0.30)";
        ctx.fillStyle = fill;
        ctx.fillRect(x0 + 0.5, yTop + 1, Math.max(1, x1 - x0 - 1), rh - 2);
      }
      for (const c of summary.cues || []) {
        const cx = xAt(c.target_hit_time_s ?? c.time_s);
        if (c.effect_type === "impact") {
          ctx.fillStyle = "#ffffff";
          ctx.fillRect(cx - 1, yTop + 2, 2, rh - 4);
        } else if (c.effect_type) {
          ctx.fillStyle = accentTick;
          ctx.fillRect(cx - 0.75, yTop + 3, 1.5, rh - 6);
        } else if (!c.is_overlay) {
          ctx.fillStyle = "rgba(255,255,255,0.28)";
          ctx.fillRect(cx, yTop + 3, 1, rh - 6);
        }
      }
    };

    drawTrack(ld.v6, rowH, rowH, "rgba(173, 179, 190, 0.20)", "rgba(246, 184, 96, 0.90)");
  }

  const px = xAt(state.timeS);
  ctx.fillStyle = "#f2a148";
  ctx.fillRect(px - 1, 0, 2, h);
  ctx.beginPath();
  ctx.moveTo(px - 5, 0);
  ctx.lineTo(px + 5, 0);
  ctx.lineTo(px, 6);
  ctx.closePath();
  ctx.fill();
}

// ---------------------------------------------------------------------------
// SSE Live Stream Connection
// ---------------------------------------------------------------------------
function connectStream() {
  if (eventSource) eventSource.close();
  eventSource = new EventSource("/api/stream");
  eventSource.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      state.timeS = msg.time_s;
      state.durationS = msg.duration_s || state.durationS;
      state.paused = msg.paused;
      state.speed = msg.speed;
      if (typeof msg.sync_cider === "boolean") state.syncCider = msg.sync_cider;

      if (
        (msg.song_id && msg.song_id !== state.activeSongId) ||
        (msg.catalog_version && msg.catalog_version !== state.catalogVersion)
      ) {
        if (msg.song_id) state.activeSongId = msg.song_id;
        refreshFullStateInBackground();
      }

      state.liveV6 = msg.v6;
      photoV6.ingestSnapshot(msg.v6);

      if (msg.live_room) {
        state.liveRoom = msg.live_room;
        photoLive.ingestSnapshot(msg.live_room);
        syncArtwork(msg.live_room.playback?.artwork_key || "");
        updateConsoleHealth();
      }

      if (typeof msg.console_seq === "number" && msg.console_seq !== consoleState.seq) {
        void fetchConsoleUpdates();
      }

      updateCiderSyncButton();
      updateHeaderStatus();
      updateTransportButtons();
      updatePaneHUDs();
      drawTimeline();
    } catch {
      // Ignore malformed chunk
    }
  };
}

// ---------------------------------------------------------------------------
// Transport & Local Audio Sync
// ---------------------------------------------------------------------------
async function playToggle(forcePlay = null) {
  const wantPlay = forcePlay !== null ? forcePlay : state.paused;
  if (state.hasAudioFile) {
    if (wantPlay) {
      localAudio.currentTime = Math.min(localAudio.duration || state.durationS, state.timeS);
      localAudio.playbackRate = state.speed;
      await localAudio.play().catch(() => {});
    } else {
      localAudio.pause();
    }
  }
  await sendTransport(wantPlay ? "play" : "pause");
}

async function seekTo(t) {
  const clamped = Math.max(0, Math.min(state.durationS, t));
  if (state.hasAudioFile && Number.isFinite(localAudio.duration)) {
    localAudio.currentTime = Math.min(localAudio.duration, clamped);
  }
  await sendTransport("seek", { time_s: clamped });
}

// ---------------------------------------------------------------------------
// Main 60 FPS WebGL2 Animation Loop
// ---------------------------------------------------------------------------
let lastFrameMs = performance.now();
let lastAudioSyncMs = 0;

function makeExtras(photo, energy, progress) {
  return {
    accentA: photo.current.h6076Segs[3],
    accentB: photo.current.zenggeColor,
    songEnergy: energy,
    playProgress: progress,
    monitorDim: state.monitorDim,
  };
}

function animate(nowMs) {
  const dt = Math.min(0.05, Math.max(0.001, (nowMs - lastFrameMs) / 1000));
  lastFrameMs = nowMs;

  const cLerp = reducedMotion.matches ? 1 : 1.0 - Math.exp(-dt * 8.5);
  state.camera.yaw += (state.targetCamera.yaw - state.camera.yaw) * cLerp;
  state.camera.pitch += (state.targetCamera.pitch - state.camera.pitch) * cLerp;
  state.camera.dist += (state.targetCamera.dist - state.camera.dist) * cLerp;
  state.camera.fov += (state.targetCamera.fov - state.camera.fov) * cLerp;
  for (let i = 0; i < 3; i++) {
    state.camera.target[i] += (state.targetCamera.target[i] - state.camera.target[i]) * cLerp;
  }

  photoLive.step(dt, state.pwmSmoothing);
  photoV6.step(dt, state.pwmSmoothing);

  if (state.hasAudioFile && !localAudio.paused && (nowMs - lastAudioSyncMs) > 100) {
    lastAudioSyncMs = nowMs;
    postJson("/api/transport", {
      action: "sync_time",
      time_s: localAudio.currentTime,
      playing: !localAudio.paused,
    }).catch(() => {});
  }

  if (state.viewMode !== "live") {
    synth.update(state.timeS, state.paused, state.loaded);
  }

  const wf = state.loaded?.waveform?.energy || [];
  const bin = wf.length ? Math.min(wf.length - 1, Math.max(0, Math.floor((state.timeS / Math.max(1, state.durationS)) * wf.length))) : 0;
  const energy = wf[bin] ?? 0.35;
  const playProgress = state.durationS > 0 ? Math.min(1, state.timeS / state.durationS) : 0;

  const livePb = state.liveRoom?.playback || {};
  const liveProgress = livePb.duration_s > 0 ? Math.min(1, (livePb.position_s || 0) / livePb.duration_s) : 0;

  const tVis = nowMs * 0.001;
  if (state.viewMode === "live") {
    rendererA.render(photoLive.current, null, state.camera, makeExtras(photoLive, 0.45, liveProgress), tVis, -1.0);
  } else {
    rendererA.render(photoV6.current, null, state.camera, makeExtras(photoV6, energy, playProgress), tVis, -1.0);
  }

  requestAnimationFrame(animate);
}

// ---------------------------------------------------------------------------
// Wire UI Interactions & Keyboard Shortcuts
// ---------------------------------------------------------------------------
function setSelected(button, active) {
  button.classList.toggle("active", active);
  const stateKey = button.hasAttribute("aria-controls") ? "aria-expanded" : "aria-pressed";
  button.setAttribute(stateKey, String(Boolean(active)));
}

function setViewMode(mode) {
  const cleanMode = mode === "solo" ? "solo" : "live";
  state.viewMode = cleanMode;
  const isLive = cleanMode === "live";
  stageWrap.className = `stage-wrap mode-${cleanMode}`;
  $("live-status-chips").style.display = isLive ? "flex" : "none";
  $("compare-controls").style.display = isLive ? "none" : "flex";
  $("btn-scorecard").style.display = isLive ? "none" : "inline-flex";
  $("live-console").style.display = isLive ? "flex" : "none";
  $("compare-console").style.display = isLive ? "none" : "flex";
  if (isLive) {
    $("scorecard-drawer").classList.remove("open");
    setSelected($("btn-scorecard"), false);
  }
  document.querySelectorAll("[data-mode]").forEach((b) => {
    setSelected(b, b.dataset.mode === cleanMode);
  });
  updateHeaderStatus();
  updatePaneHUDs();
  if (!isLive) {
    requestAnimationFrame(() => drawTimeline());
  }
}

function syncMonitorDimmer(val) {
  state.monitorDim = Math.max(0, Math.min(1, val / 100.0));
  $("rng-monitors").value = String(val);
  $("rng-monitors-live").value = String(val);
}

function togglePwmSmoothing() {
  state.pwmSmoothing = !state.pwmSmoothing;
  for (const id of ["btn-pwm", "btn-pwm-live"]) {
    const el = $(id);
    setSelected(el, state.pwmSmoothing);
    el.textContent = state.pwmSmoothing ? "Smooth PWM" : "Raw packets";
  }
}

function setupCameraOrbit(paneEl) {
  let dragging = false;
  let lastX = 0, lastY = 0;

  paneEl.addEventListener("pointerdown", (e) => {
    if (e.target.closest("button") || e.target.closest(".wipe-handle")) return;
    dragging = true;
    lastX = e.clientX;
    lastY = e.clientY;
    paneEl.setPointerCapture(e.pointerId);
  });

  paneEl.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    const dx = e.clientX - lastX;
    const dy = e.clientY - lastY;
    lastX = e.clientX;
    lastY = e.clientY;
    state.targetCamera.yaw = Math.max(-0.95, Math.min(0.95, state.targetCamera.yaw - dx * 0.0045));
    state.targetCamera.pitch = Math.max(-0.12, Math.min(0.68, state.targetCamera.pitch + dy * 0.0038));
    document.querySelectorAll(".cam-btn").forEach((b) => setSelected(b, false));
  });

  const endDrag = () => { dragging = false; };
  paneEl.addEventListener("pointerup", endDrag);
  paneEl.addEventListener("pointercancel", endDrag);

  paneEl.addEventListener("wheel", (e) => {
    e.preventDefault();
    state.targetCamera.dist = Math.max(0.95, Math.min(2.65, state.targetCamera.dist + e.deltaY * 0.0012));
  }, { passive: false });
}

function setupTimelineScrub() {
  let scrubbing = false;
  const scrubAt = (clientX) => {
    const rect = timelineWrap.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    seekTo(frac * state.durationS);
  };
  timelineWrap.addEventListener("pointerdown", (e) => {
    scrubbing = true;
    timelineWrap.setPointerCapture(e.pointerId);
    scrubAt(e.clientX);
  });
  timelineWrap.addEventListener("pointermove", (e) => {
    if (scrubbing) scrubAt(e.clientX);
  });
  const stop = () => { scrubbing = false; };
  timelineWrap.addEventListener("pointerup", stop);
  timelineWrap.addEventListener("pointercancel", stop);
}

async function init() {
  buildSegmentDots("dots-a-6076", 7);
  buildSegmentDots("dots-a-617a", 15);

  rendererA = new BedroomRenderer($("canvas-a"));

  setupCameraOrbit($("pane-main"));
  setupTimelineScrub();

  const reloadFromSelectors = () => {
    const song = $("sel-song");
    if (song.selectedOptions[0]?.dataset.source === "learned") {
      loadSong(song.value);
    } else {
      loadSong(song.value, $("sel-palette").value, $("sel-density").value);
    }
  };
  $("sel-song").addEventListener("change", reloadFromSelectors);
  $("sel-palette").addEventListener("change", reloadFromSelectors);
  $("sel-density").addEventListener("change", reloadFromSelectors);

  document.querySelectorAll("[data-mode]").forEach((b) => {
    b.addEventListener("click", () => setViewMode(b.dataset.mode));
  });

  $("btn-cider-sync").addEventListener("click", () => setCiderSync(!state.syncCider));
  $("btn-live-compare-cta").addEventListener("click", async () => {
    await setCiderSync(true);
    setViewMode("solo");
  });

  document.querySelectorAll(".cam-btn").forEach((b) => {
    b.addEventListener("click", () => {
      const preset = CAMERA_PRESETS[b.dataset.cam];
      if (!preset) return;
      state.targetCamera = { ...preset, target: [...preset.target] };
      document.querySelectorAll(".cam-btn").forEach((btn) => setSelected(btn, btn === b));
    });
  });

  $("btn-scorecard").addEventListener("click", () => {
    const dr = $("scorecard-drawer");
    const opening = !dr.classList.contains("open");
    dr.classList.toggle("open", opening);
    setSelected($("btn-scorecard"), opening);
    if (opening && consoleState.open) setConsoleOpen(false);
  });

  $("btn-console").addEventListener("click", () => setConsoleOpen(!consoleState.open));
  $("btn-console-close").addEventListener("click", () => setConsoleOpen(false));
  $("btn-console-raw").addEventListener("click", () => {
    consoleState.raw = !consoleState.raw;
    setSelected($("btn-console-raw"), consoleState.raw);
    renderConsole();
  });
  $("btn-console-clear").addEventListener("click", async () => {
    try {
      const r = await fetch("/api/console/clear", { method: "POST" });
      const d = await r.json();
      consoleState.entries = [];
      consoleState.seq = d.seq || consoleState.seq;
      consoleState.unread = 0;
      updateConsoleBadge();
      renderConsole();
    } catch {
      // ignore
    }
  });
  $("btn-console-jump").addEventListener("click", () => {
    consoleState.autoScroll = true;
    $("btn-console-jump").style.display = "none";
    const body = $("console-body");
    body.scrollTop = body.scrollHeight;
  });
  $("console-body").addEventListener("scroll", () => {
    const body = $("console-body");
    const nearBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 32;
    consoleState.autoScroll = nearBottom;
    $("btn-console-jump").style.display = nearBottom ? "none" : "inline-flex";
  });
  document.querySelectorAll("[data-cf]").forEach((btn) => {
    btn.addEventListener("click", () => {
      consoleState.filter = btn.dataset.cf;
      document.querySelectorAll("[data-cf]").forEach((b) => setSelected(b, b === btn));
      renderConsole();
    });
  });

  $("btn-play").addEventListener("click", () => playToggle());
  $("btn-back").addEventListener("click", () => seekTo(state.timeS - 5.0));
  $("btn-fwd").addEventListener("click", () => seekTo(state.timeS + 5.0));

  document.querySelectorAll("#speed-bar .seg-btn").forEach((b) => {
    b.addEventListener("click", async () => {
      const sp = parseFloat(b.dataset.speed);
      if (state.hasAudioFile) localAudio.playbackRate = sp;
      await sendTransport("speed", { speed: sp });
    });
  });

  $("rng-monitors").addEventListener("input", (e) => syncMonitorDimmer(parseFloat(e.target.value)));
  $("rng-monitors-live").addEventListener("input", (e) => syncMonitorDimmer(parseFloat(e.target.value)));
  $("btn-pwm").addEventListener("click", togglePwmSmoothing);
  $("btn-pwm-live").addEventListener("click", togglePwmSmoothing);

  $("btn-synth").addEventListener("click", () => {
    const next = !synth.enabled;
    synth.setEnabled(next);
    setSelected($("btn-synth"), next);
    $("btn-synth").textContent = next ? "Beat monitor on" : "Beat monitor off";
  });

  $("btn-audio-file").addEventListener("click", () => $("inp-audio-file").click());
  $("inp-audio-file").addEventListener("change", (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    localAudio.src = URL.createObjectURL(file);
    state.hasAudioFile = true;
    $("btn-audio-file").classList.add("active");
    $("btn-audio-file").textContent = `Audio: ${file.name.slice(0, 16)}`;
    if (synth.enabled) {
      synth.setEnabled(false);
      setSelected($("btn-synth"), false);
      $("btn-synth").textContent = "Beat monitor off";
    }
  });

  window.addEventListener("keydown", (e) => {
    if (e.target.tagName === "SELECT" || e.target.tagName === "INPUT") return;
    if (e.key === "0" || e.key === "l" || e.key === "L") {
      setViewMode("live");
    } else if (e.key === "1") {
      setViewMode("solo");
    } else if (e.key === "c" || e.key === "C" || e.key === "`") {
      e.preventDefault();
      setConsoleOpen(!consoleState.open);
    } else if (e.key === "Escape") {
      if (consoleState.open) setConsoleOpen(false);
      if ($("scorecard-drawer").classList.contains("open")) {
        $("scorecard-drawer").classList.remove("open");
        setSelected($("btn-scorecard"), false);
      }
    } else if (state.viewMode !== "live") {
      if (e.code === "Space" && e.target.tagName !== "BUTTON") {
        e.preventDefault();
        playToggle();
      } else if (e.code === "ArrowLeft") {
        e.preventDefault();
        seekTo(state.timeS - 5.0);
      } else if (e.code === "ArrowRight") {
        e.preventDefault();
        seekTo(state.timeS + 5.0);
      }
    }
  });

  window.addEventListener("resize", () => drawTimeline());

  const initRes = await fetch("/api/state");
  const initData = await initRes.json();
  applyFullState(initData, true);
  updateConsoleHealth();
  void fetchConsoleUpdates(true);
  connectStream();
  requestAnimationFrame(animate);
}

// ---------------------------------------------------------------------------
// Live Activity Console Drawer (Translated Studio Feed + Raw Mode)
// ---------------------------------------------------------------------------
const consoleState = {
  open: false,
  seq: 0,
  clearedSeq: 0,
  entries: [],
  filter: "all",
  raw: false,
  autoScroll: true,
  unread: 0,
  fetching: false,
  pendingFetch: false,
};

function escHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function setConsoleOpen(open) {
  consoleState.open = Boolean(open);
  const drawer = $("console-drawer");
  drawer.classList.toggle("open", consoleState.open);
  drawer.setAttribute("aria-hidden", consoleState.open ? "false" : "true");
  setSelected($("btn-console"), consoleState.open);
  if (consoleState.open) {
    $("scorecard-drawer").classList.remove("open");
    setSelected($("btn-scorecard"), false);
    consoleState.unread = 0;
    updateConsoleBadge();
    renderConsole();
    void fetchConsoleUpdates();
    const body = $("console-body");
    body.scrollTop = body.scrollHeight;
  }
}

function updateConsoleBadge() {
  const badge = $("console-unread");
  if (!consoleState.open && consoleState.unread > 0) {
    badge.textContent = consoleState.unread > 99 ? "99+" : String(consoleState.unread);
    badge.style.display = "inline-block";
  } else {
    badge.style.display = "none";
  }
  const latest = consoleState.entries[consoleState.entries.length - 1];
  const dot = $("console-dot");
  dot.classList.remove("warn", "err");
  if (latest?.level === "error") dot.classList.add("err");
  else if (latest?.level === "warn") dot.classList.add("warn");
}

function updateConsoleHealth() {
  const lr = state.liveRoom;
  if (!lr) return;
  const ciderPill = $("health-cider");
  const modePill = $("health-mode");
  const lightsPill = $("health-lights");
  const pb = lr.playback || {};
  const src = lr.source || "offline";

  ciderPill.className = "health-pill";
  if (src === "offline") {
    ciderPill.textContent = "App: Offline";
    ciderPill.classList.add("warn");
  } else if (pb.state === "playing") {
    ciderPill.textContent = "Cider: Playing";
    ciderPill.classList.add("ok");
  } else if (pb.state === "paused") {
    ciderPill.textContent = "Cider: Paused";
  } else {
    ciderPill.textContent = "Cider: Waiting";
  }

  modePill.className = "health-pill";
  const m = lr.lighting_mode || "disconnected";
  if (m === "provisional-concert" || m === "cached-concert") {
    modePill.textContent = "Concert · Locked";
    modePill.classList.add("accent");
  } else if (m === "provisional-startup") {
    modePill.textContent = "Concert · Syncing";
    modePill.classList.add("accent");
  } else if (m === "album-art-ambient") {
    modePill.textContent = "Album Art";
    modePill.classList.add("ok");
  } else if (m === "paused") {
    modePill.textContent = "Paused";
  } else {
    modePill.textContent = "Standby";
  }

  const online = [lr.h6076, lr.h617a, lr.zengge].filter((f) => f && f.connected).length;
  lightsPill.className = "health-pill" + (online > 0 ? " ok" : " warn");
  lightsPill.textContent = `Lights: ${online}/3 online`;

  const simBtn = $("btn-sim-lights");
  if (simBtn) {
    const connectedToApp = lr.source === "roomsync_app";
    const active = Boolean(lr.dev_virtual_lights);
    simBtn.disabled = !connectedToApp;
    setSelected(simBtn, connectedToApp && active);
    simBtn.textContent = active ? "UI preview on" : "UI preview off";
  }
}

async function fetchConsoleUpdates(full = false) {
  if (consoleState.fetching) {
    consoleState.pendingFetch = true;
    return;
  }
  consoleState.fetching = true;
  try {
    const since = full ? 0 : consoleState.seq;
    const res = await fetch(`/api/console?since=${since}`);
    if (!res.ok) return;
    const data = await res.json();
    const incoming = Array.isArray(data.entries) ? data.entries : [];
    const wasEmpty = consoleState.entries.length === 0;
    if (full || data.cleared_seq !== consoleState.clearedSeq) {
      consoleState.entries = incoming;
      consoleState.clearedSeq = data.cleared_seq || 0;
    } else if (incoming.length > 0) {
      const byId = new Map(consoleState.entries.map((e) => [e.id, e]));
      let addedNew = 0;
      for (const item of incoming) {
        if (byId.has(item.id)) {
          Object.assign(byId.get(item.id), item);
        } else {
          consoleState.entries.push(item);
          byId.set(item.id, item);
          if (!item.noisy) addedNew++;
        }
      }
      if (consoleState.entries.length > 260) {
        consoleState.entries = consoleState.entries.slice(-260);
      }
      if (!consoleState.open && !wasEmpty && addedNew > 0) {
        consoleState.unread += addedNew;
      }
    }
    consoleState.seq = data.seq || consoleState.seq;
    updateConsoleBadge();
    if (consoleState.open) renderConsole();
  } catch {
    // ignore transient console fetch error
  } finally {
    consoleState.fetching = false;
    if (consoleState.pendingFetch) {
      consoleState.pendingFetch = false;
      void fetchConsoleUpdates();
    }
  }
}

function renderConsole() {
  const list = $("console-list");
  if (!list) return;
  const items = consoleState.entries.filter((e) => {
    if (!consoleState.raw && e.noisy) return false;
    if (consoleState.filter !== "all" && e.category !== consoleState.filter) return false;
    return true;
  });

  if (items.length === 0) {
    list.innerHTML = `<div class="console-empty">No matching events</div>`;
    return;
  }

  if (consoleState.raw) {
    list.innerHTML = items.map((e) => {
      const cnt = e.count > 1 ? ` (×${e.count})` : "";
      return `<div class="ce-raw lvl-${escHtml(e.level)}">[${escHtml(e.ts)}] ${escHtml(e.raw)}${cnt}</div>`;
    }).join("");
  } else {
    list.innerHTML = items.map((e) => {
      const cat = escHtml(e.category);
      const lvl = escHtml(e.level);
      const tagClass = (lvl === "warn" || lvl === "error") ? `lvl-${lvl}` : `cat-${cat}`;
      const countHtml = e.count > 1 ? `<span class="ce-count">×${e.count}</span>` : "";
      const detailHtml = e.detail ? `<div class="ce-detail">${escHtml(e.detail)}</div>` : "";
      return `<article class="ce-card cat-${cat} lvl-${lvl}">
        <span class="ce-ts">${escHtml(e.ts)}</span>
        <div class="ce-main">
          <div class="ce-top">
            <span class="ce-tag ${tagClass}">${cat}</span>
            <span class="ce-title">${escHtml(e.title)}</span>
            ${countHtml}
          </div>
          ${detailHtml}
        </div>
      </article>`;
    }).join("");
  }

  if (consoleState.autoScroll) {
    const body = $("console-body");
    body.scrollTop = body.scrollHeight;
  }
}

const simLightsBtn = $("btn-sim-lights");
if (simLightsBtn) {
  simLightsBtn.addEventListener("click", async () => {
    const next = !Boolean(state.liveRoom?.dev_virtual_lights);
    simLightsBtn.disabled = true;
    try {
      const res = await postJson("/api/dev/virtual-lights", { enabled: next });
      if (state.liveRoom) state.liveRoom.dev_virtual_lights = Boolean(res.enabled);
      updateConsoleHealth(state.liveRoom);
    } catch (err) {
      showToast(`UI Preview toggle failed: ${err.message}`);
      setTimeout(hideToast, 2200);
    } finally {
      simLightsBtn.disabled = false;
    }
  });
}

init().catch((err) => {
  console.error(err);
  showToast(`Simulator error: ${err.message}`);
});
