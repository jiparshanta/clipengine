/* ClipEngine editor: live voice effects for the preview (AudioWorklet).
   The export uses ffmpeg filters (editor.VOICES); this file makes the browser preview sound close to them.
   Modes:
     pitch  delay-line pitch shifter (two taps crossfaded), ratio 0.8 deep, 1.45 higher, 1.8 chipmunk
     robot  zero-phase resynthesis (FFT 512, hop 128), like ffmpeg's afftfilt robot recipe
     gate   a gentle noise gate that follows the noise floor, standing in for afftdn in the preview
   Plain JS, no build step. Loadable in Node for tests (registerProcessor is optional). */
'use strict';

class PitchShift {
  constructor(ratio, sr) {
    this.ratio = ratio;
    this.win = Math.round(sr * 0.045);           // ~45 ms grain
    this.size = 1 << Math.ceil(Math.log2(this.win * 2 + 4));
    this.buf = new Float32Array(this.size);
    this.w = 0;
    this.phase = 0;
  }
  read(d) {
    const pos = this.w - d; const i = Math.floor(pos); const f = pos - i; const m = this.size - 1;
    const a = this.buf[(i + this.size) & m], b = this.buf[(i + 1 + this.size) & m];
    return a + (b - a) * f;
  }
  process(x, y) {
    const inc = (1 - this.ratio) / this.win;
    for (let n = 0; n < x.length; n++) {
      this.buf[this.w & (this.size - 1)] = x[n];
      let p = this.phase; p -= Math.floor(p);
      let q = p + 0.5; q -= Math.floor(q);
      const g1 = Math.sin(Math.PI * p) ** 2, g2 = Math.sin(Math.PI * q) ** 2;   // sum to 1
      y[n] = g1 * this.read(p * this.win + 1) + g2 * this.read(q * this.win + 1);
      this.phase = p + inc;
      this.w++;
    }
  }
}

function fft(re, im, inv) {
  const n = re.length;
  for (let i = 1, j = 0; i < n; i++) {
    let bit = n >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) { [re[i], re[j]] = [re[j], re[i]]; [im[i], im[j]] = [im[j], im[i]]; }
  }
  for (let len = 2; len <= n; len <<= 1) {
    const ang = 2 * Math.PI / len * (inv ? 1 : -1); const wr = Math.cos(ang), wi = Math.sin(ang);
    for (let i = 0; i < n; i += len) {
      let cr = 1, ci = 0;
      for (let k = 0; k < len / 2; k++) {
        const a = i + k, b = a + len / 2;
        const tr = re[b] * cr - im[b] * ci, ti = re[b] * ci + im[b] * cr;
        re[b] = re[a] - tr; im[b] = im[a] - ti; re[a] += tr; im[a] += ti;
        const nr = cr * wr - ci * wi; ci = cr * wi + ci * wr; cr = nr;
      }
    }
  }
  if (inv) for (let i = 0; i < n; i++) { re[i] /= n; im[i] /= n; }
}

class Robot {
  constructor() {
    this.N = 512; this.hop = 128;
    this.outBuf = new Float32Array(this.N + this.hop);
    this.win = new Float32Array(this.N);
    for (let i = 0; i < this.N; i++) this.win[i] = 0.5 - 0.5 * Math.cos(2 * Math.PI * i / this.N);
    this.re = new Float64Array(this.N); this.im = new Float64Array(this.N);
    this.ring = new Float32Array(this.N); this.ri = 0;
    this.fill = 0; this.outPos = 0;
  }
  frame() {
    const N = this.N, re = this.re, im = this.im;
    for (let i = 0; i < N; i++) { re[i] = this.ring[(this.ri + i) % N] * this.win[i]; im[i] = 0; }
    fft(re, im, false);
    for (let i = 0; i < N; i++) { re[i] = Math.hypot(re[i], im[i]); im[i] = 0; }   // keep the level, drop the phase
    fft(re, im, true);
    // the zero-phase grain is a pulse at index 0: centre it in the window, then overlap-add
    for (let i = 0; i < N; i++) this.outBuf[i] += re[(i + N / 2) % N] * this.win[i] / 1.5;
  }
  process(x, y) {
    for (let n = 0; n < x.length; n++) {
      this.ring[this.ri] = x[n]; this.ri = (this.ri + 1) % this.N;
      y[n] = this.outBuf[this.outPos];
      this.outPos++;
      if (++this.fill === this.hop) {
        this.fill = 0;
        this.outBuf.copyWithin(0, this.hop); this.outBuf.fill(0, this.N); this.outPos = 0;
        this.frame();
      }
    }
  }
}

class Gate {
  constructor(sr) { this.floor = 1e-3; this.g = 1; this.k = Math.exp(-1 / (sr * 0.03)); this.env = 0; }
  process(x, y) {
    let s = 0; for (let n = 0; n < x.length; n++) s += x[n] * x[n];
    const rms = Math.sqrt(s / Math.max(1, x.length)) + 1e-9;
    this.floor = rms < this.floor ? rms : this.floor * 1.002;           // follows the quietest blocks
    const want = rms < this.floor * 3 ? 0.18 : 1;                       // about -15 dB on noise-only blocks
    for (let n = 0; n < x.length; n++) { this.g = want + (this.g - want) * this.k; y[n] = x[n] * this.g; }
  }
}

function makeFx(mode, ratio, sr) {
  if (mode === 'pitch') return new PitchShift(ratio || 1, sr);
  if (mode === 'robot') return new Robot();
  return new Gate(sr);
}

if (typeof AudioWorkletProcessor !== 'undefined' && typeof registerProcessor === 'function') {
  class CeFx extends AudioWorkletProcessor {
    constructor(options) {
      super();
      const o = (options && options.processorOptions) || {};
      this.mode = o.mode; this.ratio = o.ratio; this.ch = [];
    }
    process(inputs, outputs) {
      const inp = inputs[0], out = outputs[0];
      for (let c = 0; c < out.length; c++) {
        const x = inp[c] || inp[0];
        if (!x) { out[c].fill(0); continue; }
        if (!this.ch[c]) this.ch[c] = makeFx(this.mode, this.ratio, sampleRate);
        this.ch[c].process(x, out[c]);
      }
      return true;
    }
  }
  registerProcessor('ce-fx', CeFx);
}
if (typeof module !== 'undefined') module.exports = {PitchShift, Robot, Gate, makeFx, fft};
