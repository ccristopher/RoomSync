import { BedroomRenderer, FixturePhotometricState } from "../roomsync/simulator_web/renderer.js";

const byId = (id) => document.getElementById(id);
const audio = byId("audio");
const canvas = byId("room");
const poster = byId("poster");
const trackButtons = [...document.querySelectorAll("[data-track]")];
const play = byId("play");
const mute = byId("mute");
const status = byId("status");
const elapsedTime = byId("time-elapsed");
const totalTime = byId("time-duration");
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const lights = new FixturePhotometricState();
const camera = { yaw: 0.30, pitch: 0.19, dist: 1.65, target: [-0.13, 0.38, -0.45], fov: 54 };
const extras = { accentA: [0.45, 0.21, 0.6], accentB: [0.67, 0.38, 0.12], songEnergy: 0, playProgress: 0, monitorDim: 0.35, roomFill: 0.85 };
const emptyScore = { duration: null, position: null, section: "", sections: [], events: [], envelope: null, available: false };
let renderer;
let show;
let request;
let frameRequest = 0;
let audioURL;
let started = false;
let lastFrame = -1;
let lastPosition = null;
let track = "afterglow";
let showUnavailable = false;

function message(text = "") {
  status.textContent = text;
  status.hidden = !text;
}

function draw() {
  const visible = Boolean(started && renderer && show && !reduced.matches);
  canvas.hidden = !visible;
  poster.hidden = visible;
  if (!visible) {
    lastFrame = -1;
    return;
  }
  const frame = Math.min(show.frames.length - 1, Math.floor(audio.currentTime * show.fps));
  if (frame === lastFrame) return;
  lastFrame = frame;
  lights.ingestSnapshot(show.frames[frame]);
  lights.step(0, false);
  extras.playProgress = audio.currentTime / show.duration;
  renderer.render(lights.current, null, camera, extras, 0);
}

function formatTime(seconds) {
  const whole = Math.floor(seconds);
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

function updateScore(force = false) {
  const duration = Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : null;
  const position = duration === null ? null : Math.floor(audio.currentTime * 10) / 10;
  if (!force && position === lastPosition) return;
  lastPosition = position;
  elapsedTime.textContent = formatTime(position ?? 0);
  totalTime.textContent = ` / ${formatTime(duration ?? show?.duration ?? 24)}`;
  window.dispatchEvent(new CustomEvent("showcase-score", { detail: {
    ...emptyScore, ...show?.score, duration, position, available: Boolean(show),
  } }));
}

function tick() {
  cancelAnimationFrame(frameRequest);
  updateScore();
  draw();
  if (!audio.paused && show && renderer && !canvas.hidden) frameRequest = requestAnimationFrame(tick);
}

function setPlaybackAction(action) {
  play.dataset.action = action.toLowerCase();
  play.setAttribute("aria-label", action);
}

async function loadTrack() {
  request?.abort();
  const controller = new AbortController();
  request = controller;
  const name = track;
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  if (audioURL) URL.revokeObjectURL(audioURL);
  audioURL = undefined;
  show = undefined;
  showUnavailable = false;
  started = false;
  play.disabled = true;
  setPlaybackAction("Play");
  updateScore(true);
  tick();
  message("Loading sample…");
  loadShow(name, controller.signal);
  try {
    const response = await fetch(`./${name}.wav`, { signal: controller.signal });
    if (!response.ok) throw new Error("Missing audio");
    const blob = await response.blob();
    if (controller.signal.aborted) return;
    audioURL = URL.createObjectURL(blob);
    audio.src = audioURL;
    play.disabled = false;
    if (!renderer) {
      message("3D room unavailable. You can still listen and seek");
    } else if (!showUnavailable) {
      message();
    }
  } catch {
    if (controller.signal.aborted) return;
    message("This track could not load");
    setPlaybackAction("Retry");
    play.disabled = false;
  }
}

async function loadShow(name, signal) {
  try {
    const response = await fetch(`./${name}.json`, { signal });
    if (!response.ok) throw new Error("Missing show");
    const next = await response.json();
    if (signal.aborted) return;
    show = next;
    updateScore(true);
    tick();
  } catch {
    if (!signal.aborted) {
      showUnavailable = true;
      message("Room preview unavailable. You can still listen");
    }
  }
}

try {
  renderer = new BedroomRenderer(canvas);
} catch {
  renderer = undefined;
}
canvas.addEventListener("webglcontextlost", () => {
  renderer = undefined;
  tick();
  message("3D room unavailable. You can still listen and seek");
});
play.addEventListener("click", async () => {
  if (!audioURL) {
    loadTrack();
    return;
  }
  if (!audio.paused) {
    audio.pause();
    return;
  }
  if (audio.ended) audio.currentTime = 0;
  try {
    await audio.play();
  } catch (error) {
    if (error.name !== "AbortError") message("Audio could not play. Try pressing Play again");
  }
});
mute.addEventListener("click", () => {
  audio.muted = !audio.muted;
  mute.setAttribute("aria-pressed", String(audio.muted));
});
for (const button of trackButtons) {
  button.addEventListener("click", () => {
    if (track === button.dataset.track) return;
    track = button.dataset.track;
    for (const option of trackButtons) option.setAttribute("aria-pressed", String(option === button));
    loadTrack();
  });
}
window.addEventListener("showcase-seek", ({ detail }) => {
  if (Number.isFinite(audio.duration) && Number.isFinite(detail)) {
    audio.currentTime = Math.max(0, Math.min(detail, audio.duration));
    updateScore(true);
    tick();
  }
});
for (const event of ["play", "pause", "ended", "timeupdate", "seeked"]) {
  audio.addEventListener(event, () => {
    if (event === "play") started = true;
    if (audioURL) setPlaybackAction(audio.ended ? "Replay" : audio.paused ? "Play" : "Pause");
    tick();
  });
}
audio.addEventListener("loadedmetadata", () => updateScore(true));
audio.addEventListener("error", () => { if (audioURL) message("This track could not load"); });
reduced.addEventListener("change", tick);
new ResizeObserver(() => {
  lastFrame = -1;
  tick();
}).observe(canvas.parentElement);
loadTrack();
