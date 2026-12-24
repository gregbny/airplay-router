// Finds the sweeps of calibration.py in a recording: when each speaker is heard, and how loud.
// Used by calibration.html, in the browser: the recording stays on the computer.

const HEARD = 0.12;      // likeness (0 to 1) of the recording and the sweep: noise alone stays below 0.07
const ROUNDS = 3;        // needed, that agree within AGREE seconds
const AGREE = 0.0005;
const DOUBT = 0.003;     // echoes that make the arrival less certain than this are a failure
const ECHO = 0.06;       // how long before the loudest arrival the direct sound may be, for a way of 20 m more by the walls
const DIRECT = 0.25;     // what the direct sound has at least, of the loudest arrival's amplitude. The sweep alone makes 0.05
const NOISE = 6;         // the energy of an arrival, at least, compared with what is heard before
const DRIFT = 200e-6;    // between the clocks of the speaker and of the microphone, at most
const AROUND = 0.08;     // what is kept around the arrival, to see how far it moves in another recording
const SAME = 0.85;       // likeness of a speaker's two recordings, below which nothing is said of its movement
const ROOM = 0.05;       // the level counts the reflections that the ear adds to the direct sound

const median = list => [...list].sort((a, b) => a - b)[list.length >> 1];

// The same samples as calibration.py's, at the microphone's rate
export function sweep(plan, legs, rate) {
  const count = Math.round(plan.seconds * rate), samples = new Float64Array(count);
  for (let i = 0, phase = 0; i < count; i++) {
    let place = (i + 0.5) / count * Math.abs(legs);
    place = 1 - Math.abs(place % 2 - 1);
    if (legs < 0) place = 1 - place;
    samples[i] = Math.sin(phase) * Math.min(1, i / rate / plan.fade, (count - i) / rate / plan.fade);
    phase += 2 * Math.PI * (plan.low + (plan.high - plan.low) * place) / rate;
  }
  return samples;
}

// In place, the length is a power of 2. The inverse isn't divided by the length.
function fft(re, im, inverse) {
  const n = re.length, swap = (a, i, j) => { const x = a[i]; a[i] = a[j]; a[j] = x; };
  for (let i = 1, j = 0; i < n; i++) {
    let bit = n >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) { swap(re, i, j); swap(im, i, j); }
  }
  const cos = new Float64Array(n / 2), sin = new Float64Array(n / 2);
  for (let i = 0; i < n / 2; i++) {
    cos[i] = Math.cos(2 * Math.PI * i / n);
    sin[i] = Math.sin(2 * Math.PI * i / n) * (inverse ? 1 : -1);
  }
  for (let half = 1; half < n; half *= 2)
    for (let start = 0, step = n / half / 2; start < n; start += 2 * half)
      for (let k = 0; k < half; k++) {
        const a = start + k, b = a + half, c = cos[k * step], s = sin[k * step];
        const x = re[b] * c - im[b] * s, y = re[b] * s + im[b] * c;
        re[b] = re[a] - x; im[b] = im[a] - y; re[a] += x; im[a] += y;
      }
}

// Each speaker's arrivals: [{ heard, likeness, arrivals: [s or null for each round], doubt, level }]
// An arrival is counted from when the sweep would be heard if the first one of the plan was due at 0.
export function listen(recording, rate, plan) {
  const loudest = recording.reduce((max, x) => Math.max(max, Math.abs(x)), 0);
  if (!loudest) throw new Error("mute");
  const size = 2 ** Math.ceil(Math.log2(recording.length + plan.seconds * rate)), zeros = () => new Float64Array(size);
  const re = zeros(), im = zeros();
  re.set(recording);
  fft(re, im);
  const first = Math.ceil(plan.low * size / rate), last = Math.floor(plan.high * size / rate);

  // The recording between the two frequencies, seen through a filter. Its square is an energy, without ripple.
  const through = (fre, fim) => {
    const a = zeros(), b = zeros(), energy = new Float64Array(recording.length);
    for (let i = first; i <= last; i++) {
      a[i] = (re[i] * fre[i] + im[i] * fim[i]) * 2 / size;
      b[i] = (im[i] * fre[i] - re[i] * fim[i]) * 2 / size;
    }
    fft(a, b, true);
    return energy.map((_, i) => a[i] * a[i] + b[i] * b[i]);
  };
  const sums = new Float64Array(recording.length + 1);
  through(zeros().fill(1), zeros()).forEach((x, i) => { sums[i + 1] = sums[i] + x; });
  const between = (from, to) => sums[Math.min(to, recording.length)] - sums[from];

  return plan.sweeps.map(({ legs, times }) => {
    const samples = sweep(plan, legs, rate), fre = zeros(), fim = zeros();
    fre.set(samples);
    fft(fre, fim);
    const found = through(fre, fim), own = samples.reduce((sum, x) => sum + x * x, 0);
    // Compared with what is heard just before and after too: the end of another speaker's sweep, alone, looks like anything
    const n = samples.length, likeness = i => Math.sqrt(2 * found[i] / own / (1e-12 + Math.max(
      between(Math.max(0, i - n), i), between(i, i + n), between(Math.min(i + n, recording.length), i + 2 * n))));

    // Where all the rounds look the most like the sweep: by bins of 2 ms, the clocks differ a little
    const bin = Math.round(rate / 500), bins = new Float64Array(Math.ceil(found.length / bin));
    for (let i = 0; i < found.length; i++) bins[Math.floor(i / bin)] = Math.max(bins[Math.floor(i / bin)], likeness(i));
    let best = 0, score = -1;
    for (let at = 0; at < bins.length; at++) {
      let sum = 0;
      for (const time of times) {
        const i = at + Math.round(time * rate / bin);
        sum += Math.max(bins[i - 1] || 0, bins[i] || 0, bins[i + 1] || 0);
      }
      if (sum > score) { score = sum; best = at; }
    }

    const middle = (best + 0.5) * bin, top = (list, from, to) => {
      let at = Math.max(0, Math.round(from));
      for (let i = at; i < Math.min(to, list.length); i++) if (list[i] > list[at]) at = i;
      return at;
    };
    const isHeard = times.map(time => likeness(top(found, middle + time * rate - 2.5 * bin, middle + time * rate + 2.5 * bin)) >= HEARD);

    // All the rounds in one: the noise evens out, the arrivals stay. They stay sharp with the right drift.
    const start = middle - 2 * ECHO * rate, place = (time, drift) => Math.round(start + (time * (1 + drift) - times[0] * drift) * rate);
    let whole = null, peak = 0, drift = 0;
    for (let d = -DRIFT; d <= DRIFT * 1.01; d += DRIFT / 8) {
      const sum = new Float64Array(Math.round(2 * ECHO * rate + 3 * bin));
      times.forEach((time, k) => { for (let i = 0, at = place(time, d); isHeard[k] && i < sum.length; i++) sum[i] += found[at + i] || 0; });
      const at = top(sum, 2 * ECHO * rate - 3 * bin, sum.length);
      if (!whole || sum[at] > whole[peak]) { whole = sum; peak = at; drift = d; }
    }
    // The direct sound comes first, and a wall that reflects several sounds at once may be louder. So the first
    // arrival is the right one. If it is so weak that it is hardly one, nobody knows.
    const before = whole.slice(0, Math.round(ECHO * rate * 0.9)), quiet = before.reduce((sum, x) => sum + x, 0) / before.length;
    const arrival = part => {
      const least = Math.max(part * part * whole[peak], NOISE * quiet);
      let i = Math.max(1, Math.round(peak - ECHO * rate));
      while (i < peak && !(whole[i] >= least && whole[i] >= whole[i - 1] && whole[i] > whole[i + 1])) i++;
      return i;
    };
    const direct = arrival(DIRECT), hidden = NOISE * quiet > whole[peak] / 4;  // the noise would hide a direct sound of half the loudest
    const doubt = (hidden ? 2 * DOUBT : 0) + (arrival(DIRECT * 1.4) - arrival(DIRECT / 1.6)) / rate;

    const rounds = times.map((time, k) => {
      if (!isHeard[k]) return null;
      const near = place(time, drift) + direct, at = top(found, near - rate / 1000, near + rate / 1000 + 1);
      const sum = (from, to) => found.slice(Math.max(0, Math.round(at + from * rate)), Math.round(at + to * rate)).reduce((a, b) => a + b, 0);
      return { at: at / rate - time, energy: sum(-0.002, ROOM) - sum(-0.008 - ROOM, -0.01) };
    });

    const good = rounds.filter(r => r);
    // The room's answer: which reflection is the loudest may change, the whole hardly does
    const from = Math.round(middle - AROUND * rate), answer = new Float64Array(Math.round(2 * AROUND * rate));
    rounds.forEach((r, k) => { for (let i = 0, at = from + Math.round(times[k] * rate); r && i < answer.length; i++) answer[i] += Math.sqrt(Math.max(0, found[at + i] || 0)); });
    if (good.length < ROUNDS) return { heard: false, likeness: score / times.length };
    return {
      answer, from, rate, heard: true, likeness: score / times.length, arrivals: rounds.map(r => r && r.at), doubt,
      level: loudest < 0.99 ? 10 * Math.log10(Math.max(1e-12, median(good.map(r => r.energy)))) : null,
    };
  });
}

// How much later (ms) and louder (dB) than the reference each speaker is, or why it isn't known
export function compare(speakers, reference) {
  const ref = speakers[reference];
  return speakers.map(one => {
    if (!one.heard) return { error: "silent" };
    if (!ref.heard) return { error: "reference" };
    const delays = one.arrivals.map((at, r) => at === null || ref.arrivals[r] === null ? null : at - ref.arrivals[r]).filter(d => d !== null);
    const delay = delays.length ? median(delays) : 0, agreeing = delays.filter(d => Math.abs(d - delay) <= AGREE);
    const doubt = one === ref ? 0 : Math.max(one.doubt, ref.doubt, ...agreeing.map(d => Math.abs(d - delay)));
    if (agreeing.length < ROUNDS) return { error: "unstable" };
    if (doubt > DOUBT) return { error: "echo", delay: delay * 1000, doubt: doubt * 1000 };
    return { delay: delay * 1000, doubt: doubt * 1000, rounds: agreeing.length,
      level: one.level === null || ref.level === null ? null : one.level - ref.level };
  });
}

// The delay setting that brings a speaker in time with the reference: positive is later
export const correction = (offset, delay) => Math.round((offset - delay) * 10) / 10 + 0;

// How much later (ms) a speaker is heard in another recording: where the room's two answers fit the best
function shift(before, after) {
  const { answer: a, rate } = before, b = after.answer, most = a.length / 2;
  let best = 0, score = -1;
  const fit = lag => {
    let sum = 0;
    for (let i = Math.max(0, -lag); i < Math.min(a.length, b.length - lag); i++) sum += a[i] * b[i + lag];
    return sum;
  };
  const look = (from, to, step) => { for (let lag = from; lag <= to; lag += step) { const sum = fit(lag); if (sum > score) { score = sum; best = lag; } } };
  look(-most, most, 4);
  look(best - 4, best + 4, 1);
  const own = list => list.reduce((sum, x) => sum + x * x, 0);
  if (score < SAME * Math.sqrt(own(a) * own(b))) return null;  // the room answered otherwise: something else has moved
  return (after.from - before.from + best) / rate * 1000;
}

// Several recordings of the same speakers, the microphone hasn't moved: how much later (ms) than in the
// first one each speaker is, compared with the reference. Null where one of them wasn't heard.
export function moves(recordings, reference) {
  return recordings.map(speakers => speakers.map((one, k) => {
    const pairs = [[recordings[0][k], one], [recordings[0][reference], speakers[reference]]];
    if (!pairs.flat().every(s => s.heard)) return null;
    const [own, its] = pairs.map(pair => shift(...pair));
    return own === null || its === null ? null : own - its;
  }));
}

const spread = list => list.length < 2 ? null : Math.max(...list) - Math.min(...list);

// For each speaker: by how much (ms) it moves between the recordings of each phase ("later": since the
// recording just before, as nothing was touched in between: it then corrects itself), and the middle of all
// its delays, from which none is far. `delays` is null if its delay isn't known in any recording: an echo
// hides when it arrives, not whether it moves.
export function stability(recordings, phases, reference) {
  const compared = recordings.map(r => compare(r, reference)), moved = moves(recordings, reference);
  return recordings[0].map((_, k) => {
    const known = compared.findIndex((c, n) => !c[k].error && moved[n][k] !== null);
    const all = moved.map(m => m[k]), delays = known < 0 ? null : all.filter(m => m !== null).map(m => compared[known][k].delay + m - all[known]);
    return { delays, middle: delays && (Math.max(...delays) + Math.min(...delays)) / 2,
      spreads: Object.fromEntries([...new Set(phases)].map(phase => [phase, phase == "later"
        ? all.reduce((most, m, n) => phases[n] != phase || m === null || all[n - 1] === null ? most : Math.max(most ?? 0, Math.abs(m - all[n - 1])), null)
        : spread(all.filter((m, n) => m !== null && phases[n] == phase))])) };
  });
}

// The level settings (dB) that bring them all down to the quietest, null where it isn't known.
// The test sounds don't go through the settings in use, so these replace them. `ours`: whether each
// speaker follows our volume. Null for one that doesn't: something else sets its level.
export function levels(compared, ours = compared.map(() => true)) {
  const chosen = compared.filter((_, k) => ours[k]), known = chosen.filter(one => !one.error && one.level !== null).map(one => one.level);
  if (known.length < 2 || known.length < chosen.length) return null;
  const quietest = Math.min(...known);
  return compared.map((one, k) => !ours[k] ? null : Math.max(-24, Math.round((quietest - one.level) * 2) / 2));
}

// ---- How they sound: each speaker compared with the reference, and the equalizer that brings it closer.
// The microphone's own colour is the same for all: it goes away in the comparison.

const CLEAR = 4;         // times the noise: below this nothing is said of a frequency
const EAR = [160, 12500]; // Hz: below, small speakers can't follow, and above a microphone only hears what faces it
const GAINS = [[-8, 0], [-8, 4], [-8, 4], [-8, 4], [-8, 4]];  // dB: to amplify the bass would only strain a small speaker
const CAUTION = 0.15;    // the least gain that explains the difference, rather than the last tenth of a dB

// For each speaker its power (dB) in each third of an octave, null where the noise covers it
export function timbre(recording, rate, plan, heard) {
  const { tone } = plan, octaves = Math.log(tone.high / tone.low), third = Math.log(2) / 3;
  const when = f => tone.seconds * Math.log(f / tone.low) / octaves;  // the sweep goes through f
  const power = (at, f) => {  // only while the sweep is around f, and the room answers
    const from = Math.max(0, Math.round((at + when(f / 2 ** (1 / 6)) - 0.03) * rate)), n = Math.round((tone.seconds * third / octaves + 0.03 + 0.35) * rate);
    if (from + n > recording.length) return null;
    const size = 2 ** Math.ceil(Math.log2(n)), re = new Float64Array(size), im = new Float64Array(size), edge = 0.01 * rate;
    for (let i = 0; i < n; i++) re[i] = recording[from + i] * Math.min(1, i / edge, (n - i) / edge);
    fft(re, im);
    let sum = 0;
    for (let i = Math.ceil(f / 2 ** (1 / 6) * size / rate); i < f * 2 ** (1 / 6) * size / rate; i++) sum += (re[i] ** 2 + im[i] ** 2) / size;
    return sum;
  };
  const delays = heard.map(s => s.heard ? median(s.arrivals.filter(a => a !== null)) : null), any = median(delays.filter(d => d !== null));
  return heard.map((_, k) => delays[k] === null ? null : tone.thirds.map(f => {
    const all = tone.times[k].map(at => power(at + delays[k], f)), noise = power(tone.quiet + any, f);
    if (noise === null || all.includes(null)) return null;
    const mean = all.reduce((a, b) => a + b) / all.length;
    return mean > CLEAR * noise ? 10 * Math.log10(mean - noise) : null;
  }));
}

// `heard`: what timbre() gave, for each place of the microphone. For each speaker: the equalizer's gains (dB), and how
// far it is from the reference (dB) before and after. Its level isn't a matter for the equalizer. Null: not known.
export function equalizers(heard, reference, { thirds, shapes }) {
  return heard[0].map((_, k) => {
    if (k == reference) return null;
    const missing = thirds.map((_, i) => {  // on average over the places
      const known = heard.filter(place => place[k] && place[reference] && place[k][i] !== null && place[reference][i] !== null).map(place => place[reference][i] - place[k][i]);
      return known.length ? known.reduce((a, b) => a + b) / known.length : null;
    });
    const used = thirds.map((f, i) => i).filter(i => missing[i] !== null && thirds[i] >= EAR[0] && thirds[i] <= EAR[1]);
    if (used.length < 12) return null;
    const mean = list => list.reduce((a, b) => a + b, 0) / list.length;
    const left = gains => {
      const rest = missing.map((m, i) => m === null ? null : m - gains.reduce((sum, g, b) => sum + g * shapes[b][i], 0)), level = mean(used.map(i => rest[i]));
      return rest.map(r => r === null ? null : r - level);
    };
    const gains = shapes.map(() => 0);
    for (let turn = 0; turn < 200; turn++) shapes.forEach((shape, b) => {
      const rest = left(gains), own = mean(used.map(i => shape[i]));
      // Below what the ear is asked about, only a bass that is too strong counts
      const all = [...used, ...missing.keys()].filter((i, n) => n < used.length || (missing[i] !== null && thirds[i] < EAR[0] && (rest[i] < 0 || gains[0] < 0)));
      let up = 0, down = CAUTION;
      for (const i of all) { const s = shape[i] - own; up += s * rest[i]; down += s * s; }
      gains[b] = Math.max(GAINS[b][0], Math.min(GAINS[b][1], gains[b] + (up - CAUTION * gains[b]) / down));
    });
    const eq = gains.map(g => Math.round(g * 2) / 2 + 0), far = rest => Math.sqrt(mean(used.map(i => rest[i] ** 2)));
    const before = far(left(eq.map(() => 0))), after = far(left(eq));
    return { eq: before - after < 0.3 ? eq.map(() => 0) : eq, before, after: before - after < 0.3 ? before : after, missing: left(eq.map(() => 0)) };
  });
}

// ---- A subwoofer's settings, compared by the bass that is heard with each: its own phase against the other speakers'.
// Only where the settings make a difference does the subwoofer meet them. The microphone's colour is the same for all.

const DIFFERS = 2;       // dB between the loudest setting and the faintest: where it matters
const SURE = 1;          // dB from the best setting to the next one, below which either is as good

// `measures`: for each setting, the power (dB) at each of the frequencies, null where the noise covers it.
// `gains`: dB above the average of the settings, null if they can't be told apart. `next`: from the best one to the second
export function phases(measures, frequencies) {
  const known = frequencies.map((_, i) => i).filter(i => measures.every(m => m[i] !== null));
  const where = known.filter(i => Math.max(...measures.map(m => m[i])) - Math.min(...measures.map(m => m[i])) >= DIFFERS);
  if (measures.length < 2 || known.length < frequencies.length / 3 || where.length < 4) return { gains: null, known: known.length };
  const sums = measures.map(m => where.reduce((sum, i) => sum + m[i], 0) / where.length), mean = sums.reduce((a, b) => a + b) / sums.length;
  const order = sums.map((_, k) => k).sort((a, b) => sums[b] - sums[a]), next = sums[order[0]] - sums[order[1]];
  return { gains: sums.map(s => s - mean), best: order[0], second: order[1], next, sure: next >= SURE, from: frequencies[where[0]], to: frequencies[where.at(-1)], known: known.length };
}
