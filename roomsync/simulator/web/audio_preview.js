/**
 * roomsync/simulator/web/audio_preview.js
 * ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
 * Optional zero-asset Web Audio rhythmic/energy preview synthesizer.
 * Muted by default. When unmuted, synthesizes subtle tempo-locked kick,
 * rim/snare, and warm pad swells directly from the loaded song's real
 * beat grid and energy/bass curves so you can feel drops & breakdowns
 * even without loading a local audio file.
 */

export class BeatMonitorSynth {
  constructor() {
    this.ctx = null;
    this.enabled = false;
    this.lastBeatIdx = -1;
    this.padOsc1 = null;
    this.padOsc2 = null;
    this.padGain = null;
    this.masterGain = null;
  }

  _ensureContext() {
    if (this.ctx) return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    this.ctx = new AudioCtx();
    this.masterGain = this.ctx.createGain();
    this.masterGain.gain.value = 0.24;
    this.masterGain.connect(this.ctx.destination);

    // Warm sub-pad that swells with song energy
    const filter = this.ctx.createBiquadFilter();
    filter.type = 'lowpass';
    filter.frequency.value = 420;
    this.padGain = this.ctx.createGain();
    this.padGain.gain.value = 0.0;

    this.padOsc1 = this.ctx.createOscillator();
    this.padOsc1.type = 'triangle';
    this.padOsc1.frequency.value = 110.0;

    this.padOsc2 = this.ctx.createOscillator();
    this.padOsc2.type = 'sine';
    this.padOsc2.frequency.value = 164.81; // Perfect 5th

    this.padOsc1.connect(filter);
    this.padOsc2.connect(filter);
    filter.connect(this.padGain);
    this.padGain.connect(this.masterGain);
    this.padOsc1.start();
    this.padOsc2.start();
  }

  setEnabled(on) {
    this.enabled = Boolean(on);
    if (this.enabled) {
      this._ensureContext();
      if (this.ctx && this.ctx.state === 'suspended') {
        this.ctx.resume();
      }
    } else if (this.padGain && this.ctx) {
      this.padGain.gain.setTargetAtTime(0.0, this.ctx.currentTime, 0.05);
    }
    this.lastBeatIdx = -1;
  }

  _triggerKick(strength) {
    if (!this.ctx || !this.masterGain) return;
    const now = this.ctx.currentTime;
    const osc = this.ctx.createOscillator();
    const g = this.ctx.createGain();
    osc.type = 'sine';
    osc.frequency.setValueAtTime(115, now);
    osc.frequency.exponentialRampToValueAtTime(42, now + 0.11);
    g.gain.setValueAtTime(0.45 * strength, now);
    g.gain.exponentialRampToValueAtTime(0.001, now + 0.18);
    osc.connect(g);
    g.connect(this.masterGain);
    osc.start(now);
    osc.stop(now + 0.2);
  }

  _triggerTick(isDownbeat, strength) {
    if (!this.ctx || !this.masterGain) return;
    const now = this.ctx.currentTime;
    const osc = this.ctx.createOscillator();
    const g = this.ctx.createGain();
    osc.type = 'triangle';
    osc.frequency.setValueAtTime(isDownbeat ? 660 : 440, now);
    osc.frequency.exponentialRampToValueAtTime(220, now + 0.045);
    g.gain.setValueAtTime((isDownbeat ? 0.18 : 0.1) * strength, now);
    g.gain.exponentialRampToValueAtTime(0.001, now + 0.06);
    osc.connect(g);
    g.connect(this.masterGain);
    osc.start(now);
    osc.stop(now + 0.07);
  }

  update(timeS, paused, loaded) {
    if (!this.enabled || !this.ctx || !loaded) {
      if (this.padGain && this.ctx) {
        this.padGain.gain.setTargetAtTime(0.0, this.ctx.currentTime, 0.06);
      }
      return;
    }
    if (paused) {
      this.padGain.gain.setTargetAtTime(0.0, this.ctx.currentTime, 0.05);
      this.lastBeatIdx = -1;
      return;
    }

    const dur = Math.max(1, loaded.duration_s || 1);
    const wf = loaded.waveform?.energy || [];
    const bf = loaded.waveform?.bass || [];
    const bin = Math.min(wf.length - 1, Math.max(0, Math.floor((timeS / dur) * wf.length)));
    const energy = wf[bin] ?? 0.3;
    const bass = bf[bin] ?? 0.3;

    // Modulate warm background swell with real energy curve
    this.padGain.gain.setTargetAtTime(0.03 + energy * 0.16, this.ctx.currentTime, 0.08);

    // Check beat trigger
    const beats = loaded.beats || [];
    if (!beats.length) return;
    let lo = 0,
      hi = beats.length - 1,
      idx = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (beats[mid] <= timeS) {
        idx = mid;
        lo = mid + 1;
      } else {
        hi = mid - 1;
      }
    }
    if (idx !== this.lastBeatIdx && idx >= 0) {
      const dt = timeS - beats[idx];
      if (dt >= 0 && dt < 0.14) {
        const isDb = (loaded.downbeats || []).some((d) => Math.abs(d - beats[idx]) < 0.08);
        if (isDb || bass > 0.42) {
          this._triggerKick(0.35 + 0.65 * Math.max(energy, bass));
        }
        this._triggerTick(isDb, 0.35 + 0.65 * energy);
      }
      this.lastBeatIdx = idx;
    }
  }
}
