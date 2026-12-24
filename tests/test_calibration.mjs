// Synthetic recordings of what calibration.py really plays: node tests/test_calibration.mjs
import assert from "node:assert";
import { execFileSync } from "node:child_process";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { compare, correction, equalizers, levels, listen, moves, phases, stability, timbre } from "../probe/calibration.mjs";

const python = code => execFileSync("python3", ["-c", `import json, sys; sys.path.insert(0, sys.argv[1]); import calibration as c; ${code}`,
  fileURLToPath(new URL("../probe", import.meta.url))], { maxBuffer: 1 << 26 });
const PLAN = [2, 3, 4].reduce((all, n) => ({ ...all, [n]: JSON.parse(python(`print(json.dumps(c.plan(${n})))`)) }), {});
const track = (k, n) => {
  const bytes = python(`sys.stdout.buffer.write(c.track(${k}, ${n}))`);
  return Float64Array.from({ length: bytes.length / 4 }, (_, i) => bytes.readInt16LE(i * 4) / 32768);
};
const TRACKS = { 2: [0, 1].map(k => track(k, 2)), 3: [0, 1, 2].map(k => track(k, 3)), 4: [0, 1, 2, 3].map(k => track(k, 4)) };

let seed = Number(process.env.SEED || 1);
const random = () => (seed = seed * 16807 % 2147483647) / 2147483647;
const gauss = () => Math.sqrt(-2 * Math.log(random())) * Math.cos(2 * Math.PI * random());

// A speaker in a room: { delay in ms, db, echoes: [[ms, gain]], tail: gain of a reverberation of 0.4 s }
function record(speakers, { rate = 48000, ppm = 0, noise = 0, hum = 0, began = 1.234 } = {}) {
  const tracks = TRACKS[speakers.length], length = Math.round((tracks[0].length / 44100 + began + 1) * rate), out = new Float32Array(length);
  speakers.forEach((speaker, k) => {
    if (!speaker) return;
    const dry = new Float64Array(length), step = 44100 / (rate * (1 + ppm / 1e6)), gain = 10 ** ((speaker.db || 0) / 20);
    for (let j = 0; j < length; j++) {
      const at = j * step - (began + (speaker.delay || 0) / 1000) * 44100, i = Math.floor(at);
      for (let n = i - 7; n <= i + 8; n++) if (tracks[k][n]) {
        const x = Math.PI * (at - n);
        dry[j] += tracks[k][n] * (x ? Math.sin(x) / x : 1) * Math.cos(x / 17) ** 2;
      }
    }
    const taps = [[0, 1], ...(speaker.echoes || [])];
    for (let i = 0; speaker.tail && i < 150; i++) {
      const ms = 3 + 397 * random();
      taps.push([ms, speaker.tail * gauss() * 10 ** (-3 * ms / 400)]);
    }
    for (const [ms, tap] of taps) {
      const shift = Math.round(ms * rate / 1000);
      for (let j = shift; j < length; j++) out[j] += dry[j - shift] * tap * gain;
    }
  });
  for (let j = 0; j < length; j++) out[j] += noise * gauss() + hum * Math.sin(2 * Math.PI * 50 * j / rate);
  return { out, rate };
}
const measure = (speakers, options, reference = 0) => {
  const { out, rate } = record(speakers, options);
  return compare(listen(out, rate, PLAN[speakers.length]), reference);
};
const near = (value, expected, tolerance, what) => assert(Math.abs(value - expected) <= tolerance, `${what}: ${value}, expected ${expected}`);

test("delays of both signs, and the level", () => {
  for (const delay of [-350, -12.3, 0, 0.4, 87, 600]) for (const rate of [44100, 48000]) {
    const [one, two] = measure([{}, { delay, db: -9 }], { rate, noise: 0.002 });
    near(one.delay, 0, 0, "reference");
    near(two.delay, delay, 0.1, "delay");
    near(two.level, -9, 0.3, "level");
    assert(two.doubt < 0.5 && two.rounds == 5);
  }
});

test("a delay longer than a round is not mistaken for a short one", () => {
  near(measure([{}, { delay: 1400 }])[1].delay, 1400, 0.1, "delay");
});

test("three and four speakers, any reference", () => {
  const three = measure([{ delay: 20 }, { delay: -5, db: 6 }, { delay: 41, db: -6 }], { noise: 0.005 }, 1);
  [25, 0, 46].forEach((delay, k) => near(three[k].delay, delay, 0.1, `speaker ${k}`));
  [-6, 0, -12].forEach((level, k) => near(three[k].level, level, 0.5, `level ${k}`));
  const four = measure([{}, { delay: 3 }, { delay: -3 }, { delay: 9 }]);
  [0, 3, -3, 9].forEach((delay, k) => near(four[k].delay, delay, 0.1, `speaker ${k}`));
});

test("a noisy room, a hum and a clock that drifts", () => {
  // The noise is as loud as the sweeps, over the whole band
  const [, two] = measure([{}, { delay: 33, db: -3 }], { noise: 0.14, hum: 0.2, ppm: 150 });
  near(two.delay, 33, 0.3, "delay");
  near(two.level, -3, 1.5, "level");
});

test("reverberation, and a reflection louder than the direct sound", () => {
  for (let i = 0; i < 2; i++) {
    const [, two] = measure([{ tail: 0.35 }, { delay: -40, tail: 0.35, echoes: [[4, 1.2], [11, 0.6]] }], { noise: 0.003 });
    near(two.delay, -40, 0.5, "delay");
  }
});

test("a wall is not taken for the speaker: 30 ms later and louder, for the reference too", () => {
  for (const wall of [0.9, 1.1, 1.8, 2.5]) {
    near(measure([{}, { delay: 2, echoes: [[29.6, wall]] }], { noise: 0.004 })[1].delay, 2, 0.2, `wall ${wall}`);
    near(measure([{ echoes: [[29.6, wall]], tail: 0.2 }, { delay: -3, tail: 0.2 }], { noise: 0.004, ppm: 80 })[1].delay, -3, 0.5, `wall ${wall} of the reference`);
  }
});

test("failures are told, not measured", () => {
  const errors = (...args) => measure(...args).map(one => one.error);
  assert.deepEqual(errors([{}, null], { noise: 0.002 }), [undefined, "silent"]);
  assert.deepEqual(errors([{}, null]), [undefined, "silent"]);  // no noise either: it must not see the other's sweeps
  assert.deepEqual(errors([null, {}, {}], { noise: 0.002 }), ["silent", "reference", "reference"]);
  assert.deepEqual(errors([null, null], { noise: 0.1 }), ["silent", "silent"]);
  assert.deepEqual(errors([{}, { db: -20 }], { noise: 0.5 }), [undefined, "silent"]);  // drowned in the noise
  assert.deepEqual(errors([{}, { echoes: [[8, 4.5]] }]), [undefined, "echo"]);  // which one is the speaker?
  assert.throws(() => listen(new Float32Array(48000 * 9), 48000, PLAN[2]), /mute/);
});

test("too loud for the microphone: a delay but no level", () => {
  const { out, rate } = record([{ db: 20 }, { delay: 5, db: 20 }]);
  const [, two] = compare(listen(out.map(x => Math.max(-1, Math.min(1, x))), rate, PLAN[2]), 0);
  near(two.delay, 5, 0.1, "delay");
  assert.equal(two.level, null);
});

test("the correction", () => {
  assert.equal(correction(0, 12.44), -12.4);  // heard too late: play earlier
  assert.equal(correction(-30, -12.4), -17.6);
  assert.equal(correction(4, 3.99), 0);
});

test("the levels", () => {
  assert.deepEqual(levels([{ level: 0 }, { level: 6.2 }, { level: -3.1 }]), [-3, -9.5, 0]);  // the quietest sets it
  assert.equal(levels([{ level: 0 }, { error: "silent" }]), null);  // half a balance is none
  assert.equal(levels([{ level: 0 }, { level: null }]), null);
  assert.deepEqual(levels([{ level: 14 }, { level: 2 }, { level: 0 }], [false, true, true]), [null, -2, 0]);  // the WiiM's is set elsewhere
  assert.equal(levels([{ level: 14 }, { level: 2 }], [false, true]), null);
});

test("how far the speakers move between recordings, even where an echo hides when they arrive", () => {
  const echo = [[3, 0.9], [8, 4.5]], room = [[5, 0.7], [11, 0.5]], phases = ["nothing", "nothing", "pause", "pause"];
  // the middle one is the microphone's: a recording doesn't begin at the same time as another
  const recordings = [[0, 0], [0, 0], [6.2, -4], [-20, 9.5]].map(([wiim, other], n) => {
    const { out, rate } = record([{ delay: wiim, echoes: room }, { delay: 12 + other, echoes: echo, db: n - 2 }, { delay: 30, db: -3 }], { noise: 0.004, began: 1.2 + n * 0.0137 });
    return listen(out, rate, PLAN[3]);
  });
  [[0, 0, 0], [0, 0, 0], [0, -10.2, -6.2], [0, 29.5, 20]].forEach((expected, n) =>
    expected.forEach((move, k) => near(moves(recordings, 0)[n][k], move, 0.15, `recording ${n}, speaker ${k}`)));
  const [wiim, one, two] = stability(recordings, phases, 0);
  assert.equal(one.delays, null);  // an echo louder than the direct sound: no delay to propose, but it moves
  near(one.spreads.nothing, 0, 0.1, "still"); near(one.spreads.pause, 39.7, 0.2, "after a pause");
  near(two.middle, (30 - 6.2 + 30 + 20) / 2, 0.2, "middle"); near(two.spreads.pause, 26.2, 0.2, "after a pause");
  assert.equal(wiim.spreads.pause, 0);
  const [, , later] = stability(recordings, ["reconnect", "later", "reconnect", "later"], 0);  // it moved alone from the 3rd to the 4th
  near(later.spreads.later, 26.2, 0.2, "by itself"); near(later.spreads.reconnect, 6.2, 0.2, "after a connection");
  assert.equal(stability(recordings.slice(0, 1), phases, 0)[1].spreads.nothing, null);
  const other = record([{ echoes: room }, { delay: 12, echoes: [[21, 3], [44, 4]] }, { delay: 30 }], { noise: 0.004 });
  const [wiimToo, changed, same] = moves([recordings[0], listen(other.out, other.rate, PLAN[3])], 0)[1];
  assert.deepEqual([wiimToo, changed], [0, null]);  // the room itself has changed: not measured
  near(same, 0, 0.15, "the others still are");
});

test("how they sound: the equalizer undoes what makes a speaker different, whatever its level and its delay", () => {
  const plan = JSON.parse(python("print(json.dumps(c.plan(3, 'timbre')))")), rate = 44100, room = [[7, 0.4], [13, -0.3], [31, 0.25], [58, -0.15]];
  const filtered = (x, eq) => JSON.parse(python(`print(json.dumps(c.sound.filters(${JSON.stringify(eq)})))`)).reduce((y, [b0, b1, b2, a1, a2]) => {
    let p = 0, q = 0;
    return y.map(v => { const w = b0 * v + p; p = b1 * v - a1 * w + q; q = b2 * v - a2 * w; return w; });
  }, x);
  const given = [[0, 6, 0, 3, 0], [-12, 0, -4, 0, 4], [0, 0, 0, 0, 0]], out = new Float32Array(Math.round(40.5 * rate));
  given.forEach((eq, k) => {
    const bytes = python(`sys.stdout.buffer.write(c.track(${k}, 3, 'timbre'))`);
    const y = filtered(Float64Array.from({ length: bytes.length / 4 }, (_, i) => bytes.readInt16LE(i * 4) / 32768), eq);
    for (const [ms, gain] of [[0, 1], ...room]) {
      const at = Math.round((0.7 + (4 * k + ms) / 1000) * rate);
      for (let i = 0; i < y.length && at + i < out.length; i++) out[at + i] += y[i] * gain * [0.3, 0.15, 0.4][k];
    }
  });
  for (let i = 0; i < out.length; i++) out[i] += 0.001 * gauss() + 0.01 * Math.sin(2 * Math.PI * 50 * i / rate);
  const heard = timbre(out, rate, plan, listen(out, rate, plan)), [one, two, itself] = equalizers([heard, heard], 2, plan.tone);
  assert.equal(itself, null);
  assert(one.before > 1.4 && one.after < 0.8, `${one.before} -> ${one.after}`);
  near(one.eq[1] - one.eq[2], -5, 1.5, "250 Hz against 1 kHz"); near(one.eq[3] - one.eq[2], -2.5, 1.5, "4 kHz");
  assert.equal(two.eq[0], 0);  // a small speaker without bass is not pushed
  near(two.eq[2] - two.eq[1], 4, 1.5, "1 kHz");
  assert(two.after < two.before - 0.5);
  const [same] = equalizers([[heard[2], heard[2]]], 1, plan.tone);
  assert.deepEqual(same.eq, [0, 0, 0, 0, 0]);
  assert.deepEqual(equalizers([[null, heard[2]]], 1, plan.tone)[0], null);
});

test("the phase of a subwoofer", () => {
  const plan = JSON.parse(python("print(json.dumps(c.plan(1, 'bass')))")), rate = 44100, bytes = python("sys.stdout.buffer.write(c.track(0, 1, 'bass'))");
  const played = Float64Array.from({ length: bytes.length / 4 }, (_, i) => bytes.readInt16LE(i * 4) / 32768);
  // Filters of the 2nd order at f: low, high, or all but turned (a quarter at f for each half of an allpass)
  const filter = (x, kind, f) => {
    const w = 2 * Math.PI * f / rate, c = Math.cos(w), alpha = Math.sin(w) / Math.SQRT2, a0 = 1 + alpha;
    const b = { low: [(1 - c) / 2, 1 - c, (1 - c) / 2], high: [(1 + c) / 2, -1 - c, (1 + c) / 2] }[kind], out = new Float64Array(x.length);
    for (let i = 0; i < x.length; i++) out[i] = (b[0] * x[i] + b[1] * (x[i - 1] || 0) + b[2] * (x[i - 2] || 0) + 2 * c * (out[i - 1] || 0) - (1 - alpha) * (out[i - 2] || 0)) / a0;
    return out;
  };
  const quarter = (x, f) => {  // a turn of 90 degrees at f, nothing else
    const k = Math.tan(Math.PI * f / rate), a = (k - 1) / (k + 1), out = new Float64Array(x.length);
    for (let i = 0; i < x.length; i++) out[i] = a * x[i] + (x[i - 1] || 0) - a * (out[i - 1] || 0);
    return out;
  };
  const twice = (x, kind, f) => filter(filter(x, kind, f), kind, f);  // 24 dB per octave: in step when nothing turns them
  const main = twice(played, "high", 80), low = twice(played, "low", 80);
  const hear = (turn, { late = 0, noise = 0, db = 0 } = {}) => {
    const sub = turn % 180 ? quarter(low, 80) : low, sign = turn >= 180 ? -1 : 1, began = Math.round(0.9 * rate), out = new Float32Array(played.length + 2 * rate);
    for (let i = 0; i < out.length; i++) {
      const at = i - began, x = (main[at] || 0) + sign * 10 ** (db / 20) * (sub[at - late] || 0);
      out[i] = 0.3 * x + noise * gauss();
    }
    for (let i = out.length - 1; i > 900; i--) out[i] += 0.3 * out[i - 900];  // a wall
    return timbre(out, rate, plan, listen(out, rate, plan))[0];
  };
  const turns = [0, 90, 180, 270], of = options => phases(turns.map(turn => hear(turn, options)), plan.tone.thirds);
  const clean = of({ noise: 0.001 });
  assert.equal(turns[clean.best], 0);
  assert(clean.sure && clean.next > 1 && clean.from > 35 && clean.to < 160, JSON.stringify(clean));
  assert.equal(turns[of({ late: Math.round(rate / 160), noise: 0.001 }).best], 180);  // half a turn late at 80 Hz
  assert.equal(turns[of({ late: Math.round(rate / 160), noise: 0.01, db: 6 }).best], 180);  // louder than the speakers
  const same = phases([hear(0, { noise: 0.002 }), hear(0, { noise: 0.002 })], plan.tone.thirds);
  assert.equal(same.gains, null);  // the same setting twice
  assert.equal(phases([hear(0, { noise: 0.5 }), hear(180, { noise: 0.5 })].map(m => m || plan.tone.thirds.map(() => null)), plan.tone.thirds).gains, null);
  assert.equal(phases([clean].map(() => plan.tone.thirds.map(() => 0)), plan.tone.thirds).gains, null);
  console.log(clean);
});
