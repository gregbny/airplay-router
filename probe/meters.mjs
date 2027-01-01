// What is heard right now: the channels of the 5.1, and what each speaker gets of them. Asks for nothing while it is closed.
const T = {
  en: { kinds:{ film:"The film's own 5.1", guess:"5.1 made out of the stereo", stereo:"Stereo on all the speakers" }, none:"Stereo on all the speakers, nothing to share out.", idle:"Nothing is playing.",
    source:"The sound", channels:["Front left", "Front right", "Centre", "Subwoofer", "Surround left", "Surround right"], parts:{ voices:"Voices", front:"Front", surround:"Surrounds", bass:"Bass" },
    stereo:"Stereo", both:"", left:"left only", right:"right only", swapped:"swapped", mono:"mono", ambience:"ambience", help:"In dB, before the volume of each speaker. “Bass” takes the low end of all the channels." },
  fr: { kinds:{ film:"Le vrai 5.1 du film", guess:"5.1 deviné à partir de la stéréo", stereo:"Stéréo sur toutes les enceintes" }, none:"Stéréo sur toutes les enceintes, rien à répartir.", idle:"Rien en lecture.",
    source:"Le son", channels:["Avant gauche", "Avant droite", "Centre", "Caisson", "Arrière gauche", "Arrière droite"], parts:{ voices:"Voix", front:"Avant", surround:"Arrière", bass:"Graves" },
    stereo:"Stéréo", both:"", left:"gauche seule", right:"droite seule", swapped:"inversées", mono:"mono", ambience:"ambiance", help:"En dB, avant le volume de chaque enceinte. « Graves » reprend le bas de tous les canaux." },
};
const t = T[globalThis.navigator?.language?.startsWith("fr") ? "fr" : "en"], LOWEST = -60;
const PARTS = ["voices", "front", "surround", "bass"];  // in the order of sound.PARTS
const ORDER = [0, 2, 1, 4, 5, 3], KINDS = ["front", "front", "voices", "bass", "surround", "surround"];  // of the channels
const make = (tag, className = "", text = "") => { const e = document.createElement(tag); e.className = className; e.textContent = text; return e; };
const mean = ([l, r]) => 10 * Math.log10((10 ** (l / 10) + 10 ** (r / 10)) / 2);

// What the speaker's channel setting leaves of a part, from its left and right
export function heard(part, sides, channel) {
  if (channel == "left") return sides[0];
  if (channel == "right") return sides[1];
  return channel == "ambience" && part == "voices" ? null : mean(sides);  // the voices are in the middle
}
// The last one whose time has come; `age`: ms since the answer
export const current = (levels, age) => levels.findLast(x => x.start <= age && x.start > age - 300);

// The bars for this kind of sound: [{ title, soft, rows: [{ name, kind, level: what was measured -> dB or null }] }]
export function plan(kind, speakers, equalizer) {
  const source = kind == "stereo" ? [0, 1].map(i => ({ name:t.channels[i], kind:"plain", level:x => x.stereo[i] }))
    : ORDER.map(i => ({ name:t.channels[i], kind:KINDS[i], level:x => x.channels[i] }));
  return [{ title:t.source, soft:"", rows:source }, ...speakers.map(s => {
    const own = kind != "stereo" && s.film != "stereo" && s.place, extra = equalizer ? s.level : 0;
    const part = (k, sides) => { const level = sides && heard(k, sides, s.channel); return level == null ? null : level + extra; };
    return { title:s.name, soft:t[s.channel], rows:own ? PARTS.map((k, i) => ({ name:t.parts[k], kind:k, level:x => part(k, x.slots[s.place - 1]?.[i]) }))
      : [{ name:t.stereo, kind:"plain", level:x => part("", x.stereo) }] };
  })];
}

// `details`: what opens them, `at`: where they go. Returns what to call with each state of the router and of the speakers
export function mount(details, at) {
  let levels = [], received = 0, speakers = [], equalizer = false, playing = false, shown = "", bars = [], written = 0, asking = false, drawing = false;
  const open = () => details.open && !document.hidden;

  function build(kind) {
    bars = [];
    const row = ({ name, kind, level }) => {
      const div = make("div", "meter"), track = make("div", "track"), fill = make("div", `fill ${kind}`), value = make("output");
      track.ariaHidden = "true"; track.append(fill); div.append(make("span", "", name), track, value);
      bars.push({ fill, value, level });
      return div;
    };
    const box = ({ title, soft, rows }) => { const div = make("div", "meters"), h = make("h3", "", title); h.append(make("span", "soft", soft)); div.append(h, ...rows.map(row)); return div; };
    at.replaceChildren(make("p", "soft", t.kinds[kind]), ...plan(kind, speakers, equalizer).map(box), make("p", "soft", t.help));
  }
  function draw() {
    if (!(drawing = open())) return;
    requestAnimationFrame(draw);
    const now = performance.now(), age = now - received, level = current(levels, age);
    const quiet = !level && age < 2000 && bars.length;  // between two songs: the bars stay, empty
    const key = quiet ? shown : level ? JSON.stringify([level.kind, equalizer, speakers]) : playing ? "none" : "idle";
    if (key != shown) {
      shown = key; written = 0;
      if (level) build(level.kind); else { bars = []; at.replaceChildren(make("p", "soft", t[key])); }
    }
    const write = now - written > 300;  // slow enough to be read
    if (write) written = now;
    for (const bar of bars) {
      const dB = level ? bar.level(level) : null;
      bar.fill.style.transform = `scaleX(${dB == null ? 0 : Math.max(0, Math.min(1, 1 - dB / LOWEST))})`;
      if (write) bar.value.textContent = dB == null || dB <= LOWEST ? "–" : Math.round(dB);
    }
  }
  async function ask() {
    try {
      const r = await fetch("/api/levels");
      if (r.ok) { const next = await r.json(); if (next.length) { levels = next; received = performance.now(); } }
    } catch {}
    if (asking = open()) setTimeout(ask, 500);
  }
  function start() {
    if (!open()) return;
    if (!asking) { asking = true; ask(); }
    if (!drawing) draw();
  }
  details.ontoggle = start; document.addEventListener("visibilitychange", start);
  return { router(on) { playing = on; }, speakers(s) {
    equalizer = s.sound;
    speakers = (s.speakers || []).filter(x => x.chosen).map(({ name, film, place, channel, level }) => ({ name, film, place, channel, level }));
  } };
}
