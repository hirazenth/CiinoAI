/* ambient.js — calm generative pad, straight from the Web Audio API.
 * No audio files: a slow four-voice pad drifting through a few warm chords,
 * a soft low-pass, a long echo, and sparse bell notes on a pentatonic scale.
 */
(() => {
  "use strict";

  const button = document.getElementById("musicToggle");
  const STORE_KEY = "ciino-ambient";
  let ctx = null;
  let master = null;
  let voices = [];
  let chordTimer = null;
  let bellTimer = null;
  let chordIndex = 0;
  let playing = false;

  // Fmaj7 · Cmaj7 · Am9 · G6 — slow, consonant, nothing that asks anything of you
  const CHORDS = [
    [174.61, 220.0, 261.63, 329.63],
    [130.81, 196.0, 246.94, 329.63],
    [110.0, 164.81, 246.94, 261.63],
    [98.0, 146.83, 246.94, 329.63],
  ];
  const BELLS = [523.25, 587.33, 659.25, 783.99, 880.0, 1046.5];
  const VOICE_GAINS = [0.2, 0.14, 0.1, 0.07];

  function buildGraph() {
    // "playback" tells the browser latency does not matter here — it picks the
    // cheaper, bigger-buffer path instead of the low-latency interactive one.
    ctx = new (window.AudioContext || window.webkitAudioContext)({ latencyHint: "playback" });

    master = ctx.createGain();
    master.gain.value = 0.0001;
    master.connect(ctx.destination);

    // ── shared warmth: low-pass with a very slow sweep ───────────────────
    const lowpass = ctx.createBiquadFilter();
    lowpass.type = "lowpass";
    lowpass.frequency.value = 950;
    lowpass.Q.value = 0.4;
    const sweep = ctx.createOscillator();
    const sweepDepth = ctx.createGain();
    sweep.frequency.value = 0.035;
    sweepDepth.gain.value = 260;
    sweep.connect(sweepDepth).connect(lowpass.frequency);
    sweep.start();
    lowpass.connect(master);

    // ── long, dark echo → space without a convolver ──────────────────────
    const delay = ctx.createDelay(2.0);
    delay.delayTime.value = 0.62;
    const feedback = ctx.createGain();
    feedback.gain.value = 0.42;
    const damp = ctx.createBiquadFilter();
    damp.type = "lowpass";
    damp.frequency.value = 1400;
    delay.connect(damp);
    damp.connect(feedback);
    feedback.connect(delay);
    const wet = ctx.createGain();
    wet.gain.value = 0.35;
    damp.connect(wet).connect(master);

    // ── the pad: four detuned pairs, one per chord tone ──────────────────
    voices = CHORDS[0].map((freq, index) => {
      const gain = ctx.createGain();
      gain.gain.value = VOICE_GAINS[index];
      gain.connect(lowpass);

      const focus = ctx.createBiquadFilter();
      focus.type = "lowpass";
      focus.frequency.value = 1200;
      focus.connect(gain);

      // phones get one oscillator per chord tone; desktop keeps the detuned
      // pair that gives the pad its chorus shimmer (half the CPU on mobile).
      const detunes = window.matchMedia("(max-width: 820px)").matches ? [0] : [-5, 5];
      const oscs = detunes.map((cents) => {
        const osc = ctx.createOscillator();
        osc.type = index === 2 ? "triangle" : "sine";
        osc.frequency.value = freq;
        osc.detune.value = cents;
        osc.connect(focus);
        osc.start();
        return osc;
      });

      return { oscs, gain, focus, base: VOICE_GAINS[index] };
    });

    // ── bell bus: quiet, feeds the echo ──────────────────────────────────
    const bellBus = ctx.createGain();
    bellBus.gain.value = 0.55;
    bellBus.connect(lowpass);
    bellBus.connect(delay);
    ctx.__bellBus = bellBus;
  }

  function setChord(index) {
    if (!ctx) return;
    const chord = CHORDS[index % CHORDS.length];
    const now = ctx.currentTime;
    chord.forEach((freq, voiceIndex) => {
      const voice = voices[voiceIndex];
      if (!voice) return;
      voice.oscs.forEach((osc, oscIndex) => {
        const target = freq * (oscIndex === 1 ? 1.0025 : 1);
        osc.frequency.cancelScheduledValues(now);
        osc.frequency.setTargetAtTime(target, now, 1.8);
      });
      // gentle swell: each change breathes in and back out
      voice.gain.gain.cancelScheduledValues(now);
      voice.gain.gain.setTargetAtTime(voice.base * 1.5, now + 0.1, 2.2);
      voice.gain.gain.setTargetAtTime(voice.base, now + 6.5, 3.4);
    });
    // a little movement in the tone of the pad
    const focus = voices[0] && voices[0].focus;
    if (focus) {
      focus.frequency.setTargetAtTime(900 + (index % 2 ? 420 : -160), now, 3);
    }
  }

  function bell(now) {
    if (!ctx || !ctx.__bellBus) return;
    const freq = BELLS[Math.floor(Math.random() * BELLS.length)];
    const osc = ctx.createOscillator();
    osc.type = "sine";
    osc.frequency.value = freq;

    const overtone = ctx.createOscillator();
    overtone.type = "sine";
    overtone.frequency.value = freq * 2.005;

    const gain = ctx.createGain();
    gain.gain.value = 0.0001;
    const overtoneGain = ctx.createGain();
    overtoneGain.gain.value = 0.22;

    osc.connect(gain);
    overtone.connect(overtoneGain).connect(gain);
    gain.connect(ctx.__bellBus);

    const peak = 0.075 + Math.random() * 0.045;
    gain.gain.setValueAtTime(0.0001, now);
    gain.gain.exponentialRampToValueAtTime(peak, now + 0.04);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + 4.2);

    osc.start(now);
    overtone.start(now);
    osc.stop(now + 4.4);
    overtone.stop(now + 4.4);
  }

  function scheduleBells() {
    clearTimeout(bellTimer);
    if (!playing) return;
    const wait = 4200 + Math.random() * 5200;
    bellTimer = setTimeout(() => {
      if (playing && ctx) bell(ctx.currentTime + 0.05);
      scheduleBells();
    }, wait);
  }

  function scheduleChords() {
    clearInterval(chordTimer);
    if (!playing) return;
    chordTimer = setInterval(() => {
      chordIndex = (chordIndex + 1) % CHORDS.length;
      setChord(chordIndex);
    }, 15000);
  }

  async function start() {
    if (!ctx) buildGraph();
    if (ctx.state === "suspended") await ctx.resume();
    playing = true;
    setChord(chordIndex);
    const now = ctx.currentTime;
    master.gain.cancelScheduledValues(now);
    master.gain.setValueAtTime(Math.max(master.gain.value, 0.0001), now);
    master.gain.exponentialRampToValueAtTime(0.95, now + 2.4);
    scheduleChords();
    scheduleBells();
    button.setAttribute("aria-pressed", "true");
    button.querySelector(".music-label").textContent = "ambient on";
    try { localStorage.setItem(STORE_KEY, "on"); } catch (_) { /* private mode */ }
  }

  function stop() {
    playing = false;
    clearInterval(chordTimer);
    clearTimeout(bellTimer);
    if (ctx && master) {
      const now = ctx.currentTime;
      master.gain.cancelScheduledValues(now);
      master.gain.setValueAtTime(Math.max(master.gain.value, 0.0001), now);
      master.gain.exponentialRampToValueAtTime(0.0001, now + 1.2);
      setTimeout(() => {
        if (!playing && ctx && ctx.state === "running") ctx.suspend();
      }, 1400);
    }
    button.setAttribute("aria-pressed", "false");
    button.querySelector(".music-label").textContent = "ambient";
    try { localStorage.setItem(STORE_KEY, "off"); } catch (_) { /* private mode */ }
  }

  function toggle() {
    if (playing) stop();
    else start();
  }

  if (button) {
    button.addEventListener("click", toggle);
  }

  // Browsers only allow audio after a gesture: if it was on last time, honour it
  // on the first tap or key press anywhere (and never twice).
  try {
    if (localStorage.getItem(STORE_KEY) === "on") {
      button.querySelector(".music-label").textContent = "ambient on";
      const kick = () => {
        window.removeEventListener("pointerdown", kick);
        window.removeEventListener("keydown", kick);
        if (!playing) start();
      };
      window.addEventListener("pointerdown", kick, { once: true });
      window.addEventListener("keydown", kick, { once: true });
    }
  } catch (_) { /* private mode */ }
})();
