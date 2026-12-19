import { BedroomRenderer, CAMERA_PRESETS, FixturePhotometricState } from "./renderer.js";

const byId = (id) => document.getElementById(id);
const audio = byId("audio");
const canvas = byId("room");
const poster = byId("poster");
const track = byId("track");
const position = byId("position");
const still = byId("still");
const play = byId("play");
const mute = byId("mute");
const status = byId("status");
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const lights = new FixturePhotometricState();
const extras = { accentA: [0.45, 0.21, 0.6], accentB: [0.67, 0.38, 0.12], songEnergy: 0, playProgress: 0, monitorDim: 0.35 };
let renderer;
let show;
let request = 0;
let frameRequest = 0;
let audioURL;
let started = false;
let lastFrame = -1;
let showUnavailable = false;

function draw() {
  const visible = Boolean(started && renderer && show && !reduced.matches && !still.checked);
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
  extras.playProgress = audio.currentTime / (audio.duration || 24);
  renderer.render(lights.current, null, CAMERA_PRESETS.wide_alcove, extras, 0);
}

function tick() {
  cancelAnimationFrame(frameRequest);
  position.value = audio.currentTime;
  draw();
  if (!audio.paused && show && renderer && !reduced.matches && !still.checked) {
    frameRequest = requestAnimationFrame(tick);
  }
}

async function loadTrack() {
  const id = ++request;
  const name = track.value;
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  if (audioURL) URL.revokeObjectURL(audioURL);
  audioURL = undefined;
  show = undefined;
  showUnavailable = false;
  started = false;
  play.disabled = true;
  play.textContent = "Play";
  position.disabled = true;
  tick();
  status.textContent = "Loading sample…";
  if (renderer) loadShow(name, id);
  try {
    const response = await fetch(`./${name}.wav`);
    if (!response.ok) throw new Error("Missing audio");
    const blob = await response.blob();
    if (id !== request) return;
    audioURL = URL.createObjectURL(blob);
    audio.src = audioURL;
    play.disabled = false;
    if (!renderer) {
      status.textContent = "The 3D room is unavailable on this device. You can still listen.";
    } else if (!showUnavailable) {
      status.textContent = "";
    }
  } catch {
    if (id !== request) return;
    status.textContent = "This track could not load.";
    play.textContent = "Retry";
    play.disabled = false;
  }
}

async function loadShow(name, id) {
  try {
    const response = await fetch(`./${name}.json`);
    if (!response.ok) throw new Error("Missing show");
    const next = await response.json();
    if (id !== request) return;
    show = next;
    tick();
  } catch {
    if (id === request) {
      showUnavailable = true;
      status.textContent = "This lighting preview is unavailable. You can still listen.";
    }
  }
}

try {
  renderer = new BedroomRenderer(canvas);
} catch {
  status.textContent = "The 3D room is unavailable on this device. You can still listen.";
}
canvas.addEventListener("webglcontextlost", () => {
  renderer = undefined;
  tick();
  status.textContent = "The 3D room is unavailable on this device. You can still listen.";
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
    if (error.name !== "AbortError") status.textContent = "Audio could not play. Try pressing Play again.";
  }
});
mute.addEventListener("click", () => {
  audio.muted = !audio.muted;
  mute.textContent = audio.muted ? "Unmute" : "Mute";
  mute.setAttribute("aria-pressed", String(audio.muted));
});
track.addEventListener("change", loadTrack);
position.addEventListener("input", () => {
  if (Number.isFinite(audio.duration)) audio.currentTime = Number(position.value);
  tick();
});
for (const event of ["play", "pause", "ended", "timeupdate", "seeked"]) {
  audio.addEventListener(event, () => {
    if (event === "play") started = true;
    play.textContent = audio.ended ? "Replay" : audio.paused ? "Play" : "Pause";
    tick();
  });
}
audio.addEventListener("loadedmetadata", () => {
  position.max = audio.duration;
  position.disabled = false;
});
audio.addEventListener("error", () => { status.textContent = "This track could not load."; });
still.addEventListener("change", tick);
reduced.addEventListener("change", tick);
window.addEventListener("resize", () => {
  lastFrame = -1;
  tick();
});
loadTrack();
