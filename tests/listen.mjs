// For stream.sh: measures recordings (16 bits, stereo, 44.1 kHz) as calibration.html does.
// Arguments: the plan as JSON, then file:gain for each one to mix.
import { readFileSync } from "node:fs";
import { compare, listen } from "../probe/calibration.mjs";

const [plan, ...inputs] = process.argv.slice(2);
let mix;
for (const input of inputs) {
  const [file, gain] = input.split(":"), data = readFileSync(file);
  mix ||= new Float32Array(data.length / 4);
  for (let i = 0; i < mix.length; i++) mix[i] += data.readInt16LE(i * 4) / 32768 * gain;
}
const speakers = listen(mix.map(x => x + (Math.random() - 0.5) / 500), 44100, JSON.parse(plan));
console.log(JSON.stringify({ arrivals: speakers.map(s => s.arrivals || null), compared: compare(speakers, 0) }));
