// What the meters of the page show: node tests/test_meters.mjs
import assert from "node:assert";
import { test } from "node:test";
import { current, heard, plan } from "../probe/meters.mjs";

const speaker = values => ({ name:"A", film:{ voices:0 }, place:2, channel:"both", level:0, ...values });
const level = { kind:"film", stereo:[-20, -30], channels:[-30, -31, -25, -40, -35, -36], slots:[null, [[-28, -28], [-30, -40], [-35, -100], [-45, -45]], null, null] };
const shown = (kind, s, equalizer = false) => plan(kind, [s], equalizer)[1].rows.map(r => r.level(level));

test("a speaker shows its own side of its own mix", () => {
  assert.deepEqual(shown("film", speaker({ channel:"left" })), [-28, -30, -35, -45]);
  assert.deepEqual(shown("film", speaker({ channel:"right", level:-3 }), true), [-31, -43, -103, -48]);
  assert.deepEqual(shown("film", speaker({ channel:"right", level:-3 })), [-28, -40, -100, -45]);
  assert.equal(shown("film", speaker({ channel:"ambience" }))[0], null);
  assert.ok(Math.abs(heard("front", [-30, -30], "both") + 30) < 1e-9);
});
test("the stereo, for a speaker without a part or when there is no 5.1", () => {
  for (const [kind, s] of [["film", speaker({ film:"stereo", place:0 })], ["film", speaker({ place:0 })], ["stereo", speaker()]])
    assert.equal(shown(kind, { ...s, channel:"left" })[0], -20);
  assert.equal(plan("stereo", [], false)[0].rows.length, 2);
  assert.deepEqual(plan("guess", [], false)[0].rows.map(r => r.level(level)), [-30, -25, -31, -35, -36, -40]);
  assert.deepEqual(shown("film", speaker({ place:3 })), [null, null, null, null]);  // its mix is on its way
});
test("each level at the time it is heard", () => {
  const levels = [{ start:-50 }, { start:50 }, { start:150 }];
  assert.equal(current(levels, 0), levels[0]);
  assert.equal(current(levels, 160), levels[2]);
  assert.equal(current(levels, 500), undefined);
});
