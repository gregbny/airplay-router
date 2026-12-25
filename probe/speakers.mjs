// The speakers, their settings, the profiles and the equalizer: on the sender's own page, and on the receiver's, which
// passes everything on ("/sender" before each path).
const T = {
  en: { follow:"Follows the source's volume", followHelp:"To untick if something else drives it, such as a WiiM with wiim-volsync.",
    buffered:"Instant pause", refused:"refused by this speaker, normal mode in use",
    offset:"Delay (ms)", offsetName:"delay", offsetHelp:"Positive is later. Up to 25 ms of change is heard at once, beyond that the speaker reconnects.",
    channel:"Channel", both:"Stereo", left:"Left only", right:"Right only", swapped:"Left and right swapped", mono:"Mono (voices to the front)", ambience:"Ambience (without what is in the middle)",
    film:"5.1 film", films:{ stereo:"Stereo, as usual", front:"In front, with the voices", back:"At the back, with the bass", centre:"The voices only", rest:"Everything but the voices", own:"Made to measure" },
    parts:{ voices:"Voices (centre)", front:"Front left and right", surround:"Surrounds", bass:"Bass" }, partOff:"off", filmHelp:"In a film, heard after two seconds or so.", filmSwapped:"Left and right swapped in films",
    more:"Settings", off:"off", eq:"equalizer", level:"Level", bands:["Bass", "Low mids", "Mids", "High mids", "Treble"],
    save:"Save", saveAs:"Save the current settings", name:"Living room, film…", none_saved:"A profile keeps the chosen speakers and all their settings, delays included.", remove:"Delete the profile", playing:"Playing", idle:"Ready", starting:"Starting…", none:"No speaker found yet.",
    late:"late chunks", away:"not connected", others:"Other devices", offline:"The speakers' container doesn't answer." },
  fr: { follow:"Suit le volume de la source", followHelp:"À décocher si autre chose la pilote, comme un WiiM avec wiim-volsync.",
    buffered:"Pause immédiate", refused:"refusée par cette enceinte, mode normal utilisé",
    offset:"Délai (ms)", offsetName:"délai", offsetHelp:"Positif : plus tard. Jusqu'à 25 ms de changement s'entendent aussitôt, au-delà l'enceinte se reconnecte.",
    channel:"Canal", both:"Stéréo", left:"Gauche seule", right:"Droite seule", swapped:"Gauche et droite inversées", mono:"Mono (voix en avant)", ambience:"Ambiance (sans ce qui est au centre)",
    film:"Film 5.1", films:{ stereo:"Stéréo, comme d'habitude", front:"Devant, avec les voix", back:"Arrière, avec les graves", centre:"Les voix seules", rest:"Tout sauf les voix", own:"Sur mesure" },
    parts:{ voices:"Voix (centre)", front:"Avant gauche et droite", surround:"Arrière (ambiance)", bass:"Graves" }, partOff:"coupé", filmHelp:"Pendant un film, s'entend au bout de deux secondes environ.", filmSwapped:"Gauche et droite inversées dans les films",
    more:"Réglages", off:"désactivé", eq:"égaliseur", level:"Niveau", bands:["Graves", "Bas-médiums", "Médiums", "Hauts-médiums", "Aigus"],
    save:"Enregistrer", saveAs:"Enregistrer les réglages actuels", name:"Salon, film…", none_saved:"Un profil garde les enceintes choisies et tous leurs réglages, délais compris.", remove:"Supprimer le profil", playing:"En lecture", idle:"Prêtes", starting:"Démarrage…", none:"Aucune enceinte trouvée pour l'instant.",
    late:"blocs en retard", away:"pas connectée", others:"Autres appareils", offline:"Le conteneur des enceintes ne répond pas." },
};
// What a speaker plays of a 5.1 film, in dB, null for not at all: starting points, then each part has its slider
export const PARTS = ["voices", "front", "surround", "bass"], LOWEST = -24, HIGHEST = 6;
const MIXES = { front:[0, 0, null, null], back:[-10, -10, 0, 0], centre:[0, null, null, null], rest:[null, 0, 0, 0] };
const mixName = film => film == "stereo" ? "stereo" : Object.keys(MIXES).find(name => PARTS.every((k, i) => film[k] === MIXES[name][i])) || "own";
const lang = navigator.language.startsWith("fr") ? "fr" : "en", t = T[lang];
const make = (tag, className = "", text = "") => { const e = document.createElement(tag); e.className = className; e.textContent = text; return e; };
export const dB = v => `${v > 0 ? "+" : ""}${Number(v).toLocaleString(lang)} dB`;

// `at`: where to put each part: status, list, profiles, sound (a checkbox) and eq. `onState`: called with each state, null without an answer
export function mount(at, { base = "", onState = () => {} } = {}) {
  const timers = {}, open = new Set();
  let shown = "", shownSound = "", shownProfiles = "", sound = false;
  const later = (key, action, wait = 300) => { clearTimeout(timers[key]); timers[key] = setTimeout(action, wait); };

  async function change(values, path = "/api/speaker") {
    const r = await fetch(base + path, { method:"POST", headers:{ "Content-Type":"application/json" }, body:JSON.stringify(values) }).catch(() => null);
    shown = "";
    if (r?.ok) show(await r.json());
  }
  function field(type, text, help) {
    const label = make("label", "field"), input = make("input"), name = make("span", "", text);
    input.type = type;
    if (type == "checkbox") { if (help) name.append(make("small", "soft", help)); label.append(input, name); }
    else label.append(name, input, make("small", "soft", help));
    return [label, input];
  }
  function choice(text, options, value, send) {
    const label = make("label", "field"), select = make("select");
    select.append(...options.map(([v, name]) => new Option(name, v))); select.value = value;
    select.onchange = () => { select.blur(); send(select.value); };
    label.append(make("span", "", text), select);
    return label;
  }
  // Sliders: heard while they move, so sent as they do
  function slider(text, value, min, max, key, send) {
    const label = make("label", "band"), input = make("input"), out = make("output", "", dB(value));
    input.type = "range"; input.min = min; input.max = max; input.step = 0.5; input.value = value;
    input.oninput = () => { out.textContent = dB(input.value); later(key, () => send(Number(input.value))); };
    input.onchange = () => input.blur();
    label.append(make("span", "", text), input, out);
    return [label, input];
  }
  // One part of a film: the slider's end is "off"
  function part(name, film, key, send) {
    const show = v => Number(v) < LOWEST ? t.partOff : dB(v), [row, input] = slider(t.parts[name], film[name] ?? LOWEST - 1, LOWEST - 1, HIGHEST, key, send), out = row.lastChild;
    input.step = 1; input.value = film[name] ?? LOWEST - 1; out.textContent = show(input.value);
    input.addEventListener("input", () => out.textContent = show(input.value));
    return [row, () => Number(input.value) < LOWEST ? null : Number(input.value)];
  }
  function filmParts(s, set) {
    const names = Object.keys(t.films).filter(name => name != "own" || mixName(s.film) == "own");
    const select = choice(t.film, names.map(name => [name, t.films[name]]), mixName(s.film), name => name != "own" &&
      set({ film:name == "stereo" ? name : { ...Object.fromEntries(PARTS.map((k, i) => [k, MIXES[name][i]])), swapped:s.film.swapped === true } }));
    if (s.film == "stereo") return [select];
    const [swapped, box] = field("checkbox", t.filmSwapped), values = {}, send = () => set({ film:{ ...Object.fromEntries(PARTS.map(k => [k, values[k]()])), swapped:box.checked } });
    box.checked = s.film.swapped; box.onchange = send;
    const rows = PARTS.map(name => { const [row, value] = part(name, s.film, "film" + s.id, send); values[name] = value; return row; });
    return [select, ...rows, make("small", "soft", t.filmHelp), swapped];
  }
  function equalizer(eq, key, send) {
    const inputs = [];
    return t.bands.map((name, i) => {
      const [row, input] = slider(name, eq[i], -12, 12, key, () => send(inputs.map(x => Number(x.value))));
      inputs.push(input);
      return row;
    });
  }
  function speaker(s) {
    const div = make("div", "speaker"), [name, on] = field("checkbox", s.name), more = make("details"), set = value => change({ id:s.id, ...value });
    name.className = "name"; on.checked = s.chosen; on.onchange = () => set({ selected:on.checked });
    // What is set, without opening the settings
    const told = [s.channel != "both" && t[s.channel], s.film != "stereo" && `${t.film} : ${t.films[mixName(s.film)].toLowerCase()}`, s.offset_ms && `${t.offsetName} ${s.offset_ms.toLocaleString(lang)} ms`,
      s.level && `${dB(s.level)}${sound ? "" : ` (${t.off})`}`, s.eq.some(x => x) && `${t.eq}${sound ? "" : ` (${t.off})`}`].filter(Boolean).join(" · ");
    more.open = open.has(s.id); more.ontoggle = () => more.open ? open.add(s.id) : open.delete(s.id);
    const summary = make("summary", "soft", told || t.more);
    if (s.chosen && !s.selected) summary.prepend(make("strong", "bad", `${t.away} · `));
    const [offset, o] = field("number", t.offset, t.offsetHelp), [follow, f] = field("checkbox", t.follow, t.followHelp), [buffered, b] = field("checkbox", t.buffered, s.refused && t.refused);
    o.value = s.offset_ms; o.min = -400; o.max = 1000; o.step = 0.1;
    // The speaker may reconnect: wait for the last click on the arrows
    o.onchange = () => later("offset" + s.id, () => set({ offset_ms:Number(o.value) || 0 }), 1000);
    f.checked = s.follow; f.onchange = () => set({ follow:f.checked });
    b.checked = s.buffered; b.onchange = () => set({ buffered:b.checked });
    more.append(summary, choice(t.channel, ["both", "left", "right", "swapped", "mono", "ambience"].map(v => [v, t[v]]), s.channel, channel => set({ channel })),
      ...filmParts(s, set), offset, follow, buffered);
    if (sound) more.append(slider(t.level, s.level, -24, 0, "level" + s.id, level => set({ level }))[0], ...equalizer(s.eq, "eq" + s.id, eq => set({ eq })));
    div.append(name, more);
    return div;
  }
  function profile(name, current) {
    const span = make("span", "chip"), use = make("button", "", name), remove = make("button", "", "×");
    use.ariaPressed = name == current;
    use.onclick = async () => { use.disabled = true; await change({ action:"apply", name }, "/api/profile"); use.disabled = false; };
    remove.ariaLabel = remove.title = `${t.remove} ${name}`; remove.onclick = () => confirm(`${t.remove} ${name} ?`) && change({ action:"delete", name }, "/api/profile");
    span.append(use, remove);
    return span;
  }
  const chips = make("div", "row"), save = make("details"), saved = make("div", "row"), input = make("input"), ok = make("button", "", t.save);
  input.type = "text"; input.maxLength = 40; input.placeholder = input.ariaLabel = t.name;
  ok.onclick = async () => { if (input.value.trim()) { await change({ action:"save", name:input.value }, "/api/profile"); input.value = ""; save.open = false; } };
  input.onkeydown = e => { if (e.key == "Enter") ok.click(); };
  saved.append(input, ok); save.append(make("summary", "soft", t.saveAs), saved); at.profiles.replaceChildren(chips, save);
  at.sound.onchange = () => change({ on:at.sound.checked }, "/api/sound");

  function show(s) {
    sound = at.sound.checked = s.sound;
    const eq = JSON.stringify([s.sound, s.eq]), profiles = JSON.stringify([s.profiles, s.profile]), type = document.activeElement?.type;
    if (type != "range" && shownSound != eq) { shownSound = eq; at.eq.replaceChildren(...(sound ? equalizer(s.eq, "eq", eq => change({ eq }, "/api/sound")) : [])); }
    if (shownProfiles != profiles) { shownProfiles = profiles; chips.replaceChildren(...(s.profiles.length ? s.profiles.map(name => profile(name, s.profile)) : [make("span", "soft", t.none_saved)])); }
    at.status.textContent = !s.speakers ? t.starting : s.playing ? `${t.playing}${s.late ? ` · ${s.late} ${t.late}` : ""}` : t.idle;
    const list = s.speakers || [], key = JSON.stringify([sound, !s.speakers, list.map(({ volume, ...rest }) => rest)]);
    if (key != shown && !/number|select|range/.test(type)) {
      shown = key;
      const others = list.filter(x => !x.chosen), rest = make("details");
      rest.append(make("summary", "soft", `${t.others} (${others.length})`), ...others.map(speaker));
      rest.open = open.has("others") || others.length == list.length; rest.ontoggle = () => rest.open ? open.add("others") : open.delete("others");
      at.list.replaceChildren(...list.filter(x => x.chosen).map(speaker), ...(others.length ? [rest] : []), ...(s.speakers && !list.length ? [t.none] : []));
    }
    onState(s);
  }
  async function refresh() {
    try {
      const r = await fetch(base + "/api/state");
      if (!r.ok) throw new Error(r.status);
      show(await r.json());
    } catch { at.status.textContent = t.offline; onState(null); }
    setTimeout(refresh, 1500);
  }
  refresh();
}
