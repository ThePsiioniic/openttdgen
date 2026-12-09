"use strict";

const STORE = "openttdgen.gui";
// Loaded on the first start, when nothing is stored yet.
const FIRST_SCENARIO = "luxembourg_2048";
const BBOX_DIGITS = 4;
const PREVIEW_DELAY_MS = 80;
const POLL_MS = 1000;
// Below this many pixels a drawn box is taken as a stray click.
const MIN_BOX_PX = 6;
const ACCENT = "#d9480f";

const $ = (id) => document.getElementById(id);
const els = {
  map: $("map"), panel: $("panel"), bbox: $("bbox"), draw: $("draw"), fit: $("fit"),
  template: $("template"), diagonal: $("diagonal"), readout: $("readout"), error: $("error"),
  scenario: $("scenario"), name: $("name"), out: $("out"), common: $("common"), more: $("more"),
  extra: $("extra"), save: $("save"), status: $("status"), yaml: $("yaml"),
  generate: $("generate"), job: $("job"), jobStatus: $("job-status"), cancel: $("cancel"),
  hideLog: $("hide-log"), log: $("log"), logLines: $("log-lines"), logPartial: $("log-partial"),
  outPath: $("out-path"), openFolder: $("open-folder"),
};

// Where the key alone reads badly or clashes with the file name field.
const LABELS = {
  "density": "Building density",
  "name": "Town names from",
  "no-dem": "Flat, no elevation",
  "reference": "Reference scenario",
};

const map = L.map("map", {boxZoom: false}).setView([47, 8.3], 7);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19,
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
}).addTo(map);

// Transparent tiles with tracks and stations only, drawn over the map.
const railways = L.tileLayer("https://{s}.tiles.openrailwaymap.org/standard/{z}/{x}/{y}.png", {
  maxZoom: 19,
  attribution: 'Railways: <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors, '
    + 'style <a href="https://creativecommons.org/licenses/by-sa/2.0/">CC-BY-SA 2.0</a> '
    + '<a href="https://www.openrailwaymap.org/">OpenRailwayMap</a>',
});
L.control.layers(null, {"Railways": railways}, {collapsed: false}).addTo(map);
if ((load() || {}).railways) {
  railways.addTo(map);
}
map.on("overlayadd overlayremove", save);

const overlay = L.layerGroup().addTo(map);
const box = L.rectangle([[0, 0], [1, 1]], {color: "#1d1d1f", weight: 1, fill: false, interactive: false});
const corners = [0, 1, 2, 3].map(() => handle("handle"));
const mover = handle("handle move");

let bounds = null;
let square = null;
let drawStart = null;
let timer = null;
let request = 0;
let outRequest = 0;
// The scenario file the form came from; saving back to it needs no confirm.
let loadedName = null;
// Set once the output path is typed, so the file name stops filling it in.
let outTouched = false;
let defaultTemplate = "";
const optionInputs = new Map();
// The job the log shows, and the first line not fetched yet.
let jobId = null;
let logNext = 0;
let following = false;
let followAgain = false;

function handle(className) {
  return L.marker([0, 0], {draggable: true, icon: L.divIcon({className, iconSize: [12, 12]})});
}

function cornerPoints(b) {
  return [b.getSouthWest(), b.getNorthWest(), b.getNorthEast(), b.getSouthEast()];
}

function formatBbox(b) {
  return [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()]
    .map((v) => +v.toFixed(BBOX_DIGITS)).join(",");
}

function parseBbox(text) {
  const v = text.split(",").map((part) => Number(part.trim()));
  if (v.length !== 4 || v.some((n) => !Number.isFinite(n))) {
    return null;
  }
  return L.latLngBounds([v[1], v[0]], [v[3], v[2]]);
}

// The dragged handle follows the mouse, so it is left where it is.
function setBounds(b, dragged) {
  bounds = b;
  box.setBounds(b);
  if (!map.hasLayer(box)) {
    box.addTo(map);
    corners.forEach((m) => m.addTo(map));
    mover.addTo(map);
  }
  cornerPoints(b).forEach((point, i) => {
    if (corners[i] !== dragged) {
      corners[i].setLatLng(point);
    }
  });
  if (mover !== dragged) {
    mover.setLatLng(b.getCenter());
  }
  els.bbox.value = formatBbox(b);
  clearSaved();
  schedulePreview();
}

corners.forEach((marker, i) => {
  let fixed = null;
  marker.on("dragstart", () => { fixed = cornerPoints(bounds)[(i + 2) % 4]; });
  marker.on("drag", () => setBounds(L.latLngBounds(fixed, marker.getLatLng()), marker));
  marker.on("dragend", () => setBounds(bounds));
});

{
  let start = null;
  let origin = null;
  mover.on("dragstart", () => {
    start = mover.getLatLng();
    origin = bounds;
  });
  mover.on("drag", () => {
    const now = mover.getLatLng();
    const dLat = now.lat - start.lat;
    const dLng = now.lng - start.lng;
    setBounds(L.latLngBounds(
      [origin.getSouth() + dLat, origin.getWest() + dLng],
      [origin.getNorth() + dLat, origin.getEast() + dLng]), mover);
  });
}

function setDrawing(on) {
  els.draw.classList.toggle("active", on);
  els.map.classList.toggle("drawing", on);
  if (on) {
    map.dragging.disable();
  } else {
    map.dragging.enable();
    drawStart = null;
  }
}

els.draw.addEventListener("click", () => setDrawing(!els.draw.classList.contains("active")));

map.on("mousedown", (e) => {
  if (els.draw.classList.contains("active")) {
    drawStart = e.latlng;
  }
});

map.on("mousemove", (e) => {
  if (drawStart) {
    setBounds(L.latLngBounds(drawStart, e.latlng));
  }
});

map.on("mouseup", (e) => {
  if (!drawStart) {
    return;
  }
  const a = map.latLngToContainerPoint(drawStart);
  const b = map.latLngToContainerPoint(e.latlng);
  if (Math.abs(a.x - b.x) >= MIN_BOX_PX && Math.abs(a.y - b.y) >= MIN_BOX_PX) {
    setBounds(L.latLngBounds(drawStart, e.latlng));
  }
  setDrawing(false);
});

els.bbox.addEventListener("change", () => {
  const b = parseBbox(els.bbox.value);
  if (!b) {
    els.error.textContent = "expected min_lon,min_lat,max_lon,max_lat";
    return;
  }
  setBounds(b);
  map.fitBounds(b, {padding: [40, 40]});
});

els.fit.addEventListener("click", () => {
  if (square) {
    setBounds(square);
  }
});

els.template.addEventListener("change", schedulePreview);
els.diagonal.addEventListener("change", schedulePreview);

function selectedSize() {
  const option = els.template.selectedOptions[0];
  return option ? Number(option.dataset.size) : 0;
}

function schedulePreview() {
  clearTimeout(timer);
  timer = setTimeout(preview, PREVIEW_DELAY_MS);
}

async function getJson(url, init) {
  try {
    const response = await fetch(url, init);
    return await response.json();
  } catch (err) {
    return {error: "request failed: " + err.message};
  }
}

async function preview() {
  save();
  if (!bounds) {
    return;
  }
  const size = selectedSize();
  if (!size) {
    render({error: "no readable template selected"});
    return;
  }
  const id = ++request;
  const query = new URLSearchParams({
    bbox: els.bbox.value, size, diagonal: els.diagonal.checked ? "1" : "0",
  });
  const data = await getJson("/api/preview?" + query);
  // Only the newest answer counts; an older one may arrive after it.
  if (id === request) {
    render(data);
  }
}

function render(data) {
  overlay.clearLayers();
  els.error.textContent = data.error || "";
  if (data.error) {
    square = null;
    els.fit.disabled = true;
    els.readout.replaceChildren();
    return;
  }
  square = L.latLngBounds(data.square);
  els.fit.disabled = false;

  const quiet = {interactive: false};
  L.polygon([data.box, data.outline],
    {...quiet, stroke: false, fillColor: "#000", fillOpacity: 0.3}).addTo(overlay);
  if (data.diagonal) {
    L.polygon(data.square,
      {...quiet, color: "#1d1d1f", weight: 1, dashArray: "4 4", fill: false}).addTo(overlay);
  }
  L.polygon(data.outline, {...quiet, color: ACCENT, weight: 2, fill: false}).addTo(overlay);
  L.circleMarker(data.top, {radius: 5, color: ACCENT, fillColor: ACCENT, fillOpacity: 1})
    .bindTooltip("tile 0,0, the top corner in game").addTo(overlay);

  const [mapW, mapH] = data.map_km;
  const [boxW, boxH] = data.box_km;
  const rows = [
    ["Map", `${data.size} × ${data.size} tiles`],
    ["Tile", `${meters(data.meters_per_tile)}`],
    ["Map side", `${km(mapW)} × ${km(mapH)}`],
    ["Map area", `${Math.round(mapW * mapH).toLocaleString("en-US")} km²`],
    ["Box", `${km(boxW)} × ${km(boxH)}`],
    ["Cropped", data.dropped_km >= 0.05 ? `${km(data.dropped_km)} of ${data.dropped}` : "nothing"],
  ];
  els.readout.replaceChildren(...rows.flatMap(([term, value]) => [
    Object.assign(document.createElement("dt"), {textContent: term}),
    Object.assign(document.createElement("dd"), {textContent: value}),
  ]));
}

function km(value) {
  return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} km`;
}

function meters(value) {
  return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} m`;
}

function load() {
  try {
    return JSON.parse(localStorage.getItem(STORE));
  } catch {
    return null;
  }
}

// Unsaved work survives a reload.
function save() {
  try {
    localStorage.setItem(STORE, JSON.stringify({
      bbox: els.bbox.value, diagonal: els.diagonal.checked, template: els.template.value,
      scenario: loadedName, name: els.name.value, out: els.out.value, outTouched,
      options: optionValues(), extra: els.extra.value, railways: map.hasLayer(railways),
    }));
  } catch {
    // Private windows may refuse storage; the page works without it.
  }
}

function labelFor(key) {
  return LABELS[key] || key[0].toUpperCase() + key.slice(1).replaceAll("-", " ");
}

async function loadOptions() {
  const data = await getJson("/api/options");
  if (data.error) {
    showStatus(data.error, true);
    return;
  }
  for (const option of data.options) {
    const input = document.createElement(option.kind === "choice" ? "select" : "input");
    input.id = "option-" + option.key;
    const label = Object.assign(document.createElement("label"), {htmlFor: input.id});
    label.title = input.title = option.help || "";
    const group = option.common ? els.common : els.more;
    if (option.kind === "flag") {
      input.type = "checkbox";
      label.className = "check";
      label.append(input, labelFor(option.key));
      group.append(label);
    } else {
      if (option.kind === "choice") {
        option.choices.forEach((choice) => input.add(new Option(choice, choice)));
      } else if (option.kind === "text") {
        Object.assign(input, {spellcheck: false, autocomplete: "off"});
      } else {
        Object.assign(input, {type: "number", step: option.kind === "int" ? "1" : "any"});
      }
      label.textContent = labelFor(option.key);
      group.append(label, input);
    }
    optionInputs.set(option.key, {option, input});
  }
}

function setOptionValues(values) {
  for (const [key, {option, input}] of optionInputs) {
    const value = key in values ? values[key] : option.default;
    if (option.kind === "flag") {
      input.checked = value === true;
    } else {
      input.value = value == null ? "" : String(value);
    }
  }
}

function optionValues() {
  const values = {};
  for (const [key, {option, input}] of optionInputs) {
    values[key] = option.kind === "flag" ? input.checked : input.value.trim();
  }
  return values;
}

function autoOut(name) {
  return name ? `scenarios/output/${name}.scn` : "";
}

// The full path of the output file, or of the default folder while it has none.
async function showOutPath() {
  const id = ++outRequest;
  const data = await getJson("/api/output?" + new URLSearchParams({out: els.out.value}));
  if (id === outRequest) {
    els.outPath.textContent = data.error ? "" : data.path || data.folder;
  }
}

async function openFolder() {
  const data = await postJson("/api/output/open", {out: els.out.value});
  if (data.error) {
    showStatus(data.error, true);
  }
}

function showStatus(text, isError = false) {
  els.status.textContent = text;
  els.status.classList.toggle("error", isError);
}

function clearSaved() {
  els.yaml.hidden = true;
  showStatus("");
}

async function loadScenarioList() {
  const data = await getJson("/api/scenarios");
  if (data.error) {
    showStatus(data.error, true);
    return;
  }
  els.scenario.replaceChildren(new Option("New scenario", ""),
    ...data.scenarios.map((name) => new Option(name, name)));
  if (!data.scenarios.includes(loadedName)) {
    loadedName = null;
  }
  els.scenario.value = loadedName || "";
}

// A template outside the templates folder is not in the list yet.
function selectTemplate(name, size) {
  if (![...els.template.options].some((option) => option.value === name)) {
    const option = new Option(name, name);
    option.dataset.size = size || 0;
    els.template.add(option);
  }
  els.template.value = name;
}

async function loadScenario(name) {
  const data = await getJson("/api/scenario?" + new URLSearchParams({name}));
  if (data.error) {
    showStatus(data.error, true);
    els.scenario.value = loadedName || "";
    return;
  }
  loadedName = data.name;
  els.name.value = data.name;
  els.out.value = data.out;
  outTouched = data.out !== autoOut(data.name);
  showOutPath();
  els.diagonal.checked = data.diagonal;
  if (data.template) {
    selectTemplate(data.template, data.template_size);
  } else {
    els.template.value = defaultTemplate;
  }
  setOptionValues(data.options);
  els.extra.value = data.extra;
  const b = parseBbox(data.bbox);
  if (b) {
    setBounds(b);
    map.fitBounds(b, {padding: [40, 40]});
  } else {
    schedulePreview();
  }
}

function newScenario() {
  loadedName = null;
  els.name.value = "";
  els.out.value = "";
  outTouched = false;
  showOutPath();
  setOptionValues({});
  els.extra.value = "";
  save();
}

function postJson(url, body) {
  return getJson(url, {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  });
}

async function saveScenario(overwrite = false) {
  const name = els.name.value.trim();
  if (!els.out.value.trim()) {
    els.out.value = autoOut(name);
    showOutPath();
  }
  const data = await postJson("/api/scenario", {
    name, out: els.out.value, bbox: els.bbox.value, template: els.template.value,
    diagonal: els.diagonal.checked, options: optionValues(), extra: els.extra.value,
    overwrite: overwrite || name === loadedName,
  });
  if (data.exists) {
    if (confirm(`${data.error}. Overwrite it?`)) {
      return saveScenario(true);
    }
    showStatus("Not saved.");
    return false;
  }
  if (data.error) {
    showStatus(data.error, true);
    return false;
  }
  loadedName = data.name;
  await loadScenarioList();
  showStatus(`Saved ${data.path}`);
  els.yaml.textContent = data.text;
  els.yaml.hidden = false;
  save();
  return true;
}

async function startJob(overwrite = false) {
  const data = await postJson("/api/generate", {name: loadedName, overwrite});
  if (data.exists) {
    if (confirm(`${data.error}. Overwrite it?`)) {
      return startJob(true);
    }
    showStatus("Saved, not generated.");
    return;
  }
  if (data.error) {
    showStatus(data.error, true);
    return;
  }
  follow();
}

async function generateScenario() {
  if (await saveScenario()) {
    await startJob();
  }
}

function duration(seconds) {
  const s = Math.floor(seconds);
  const hms = [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60];
  return (hms[0] ? hms : hms.slice(1))
    .map((part, i) => (i ? String(part).padStart(2, "0") : String(part))).join(":");
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function showJob(visible) {
  if (els.job.hidden === visible) {
    els.job.hidden = !visible;
    map.invalidateSize();
  }
}

// Returns false when the lines belong to another job than the log shows.
function renderJob(data) {
  if (data.id !== jobId) {
    jobId = data.id;
    logNext = 0;
    els.logLines.replaceChildren();
    els.logPartial.textContent = "";
    return false;
  }
  const log = els.log;
  // Follow the end only if the reader is there already.
  const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
  if (data.lines.length) {
    els.logLines.append(data.lines.join("\n") + "\n");
  }
  logNext = data.next;
  els.logPartial.textContent = data.partial;
  if (atEnd) {
    log.scrollTop = log.scrollHeight;
  }

  const time = duration(data.elapsed);
  let text = `Generating ${data.name} · ${time}`;
  let tone = "";
  if (data.cancelled) {
    text = `Cancelled ${data.name} after ${time}`;
    tone = "error";
  } else if (!data.running && data.returncode === 0) {
    text = `Generated ${data.name} in ${time}`;
    tone = "ok";
  } else if (!data.running) {
    text = `${data.name} failed with exit code ${data.returncode} after ${time}`;
    tone = "error";
  }
  els.jobStatus.textContent = text;
  els.jobStatus.className = tone;
  els.cancel.hidden = !data.running;
  els.generate.disabled = data.running;
  return true;
}

// Polls the running job, or shows the last one once. A call while polling
// makes the loop look again before it stops, in case a new job started.
async function follow() {
  followAgain = true;
  if (following) {
    return;
  }
  following = true;
  try {
    while (followAgain) {
      followAgain = false;
      for (;;) {
        const data = await getJson("/api/job?since=" + logNext);
        if (data.error) {
          els.jobStatus.textContent = data.error;
          els.jobStatus.className = "error";
          break;
        }
        if (data.id === null) {
          break;
        }
        showJob(true);
        if (!renderJob(data)) {
          continue;
        }
        if (!data.running) {
          break;
        }
        await sleep(POLL_MS);
      }
    }
  } finally {
    following = false;
  }
}

els.generate.addEventListener("click", generateScenario);

els.cancel.addEventListener("click", async () => {
  if (confirm("Stop generating? The output file may be left half written.")) {
    await postJson("/api/job/cancel", {});
  }
});

els.hideLog.addEventListener("click", () => showJob(false));

els.scenario.addEventListener("change", () => {
  if (els.scenario.value) {
    loadScenario(els.scenario.value);
  } else {
    newScenario();
  }
});

els.name.addEventListener("input", () => {
  if (!outTouched) {
    els.out.value = autoOut(els.name.value.trim());
  }
});

els.out.addEventListener("input", () => { outTouched = els.out.value.trim() !== ""; });

els.save.addEventListener("click", () => saveScenario());

els.openFolder.addEventListener("click", openFolder);

for (const type of ["input", "change"]) {
  els.panel.addEventListener(type, (event) => {
    clearSaved();
    save();
    // Typing a file name fills in the output too.
    if (event.target === els.name || event.target === els.out) {
      showOutPath();
    }
  });
}

async function loadTemplates(wanted) {
  const data = await getJson("/api/templates");
  if (data.error) {
    els.error.textContent = data.error;
    return;
  }
  let group = null;
  for (const t of data.templates) {
    if (!group || group.dataset.size !== String(t.size)) {
      group = Object.assign(document.createElement("optgroup"), {label: `${t.size} × ${t.size}`});
      group.dataset.size = t.size;
      els.template.append(group);
    }
    const option = new Option(t.name, t.path);
    option.dataset.size = t.size;
    group.append(option);
  }
  const names = data.templates.map((t) => t.path);
  defaultTemplate = names.includes(data.default) ? data.default : names[0] || "";
  els.template.value = names.includes(wanted) ? wanted : defaultTemplate;
}

async function init() {
  const first = load() === null;
  const stored = load() || {};
  els.diagonal.checked = Boolean(stored.diagonal);
  loadedName = stored.scenario || null;
  await Promise.all([loadOptions(), loadTemplates(stored.template), loadScenarioList()]);
  setOptionValues(stored.options || {});
  els.name.value = stored.name || "";
  els.out.value = stored.out || "";
  outTouched = Boolean(stored.outTouched);
  showOutPath();
  els.extra.value = stored.extra || "";
  // Unless a box was drawn while the lists loaded.
  const b = stored.bbox && parseBbox(stored.bbox);
  if (b && !bounds) {
    setBounds(b);
    map.fitBounds(b, {padding: [40, 40]});
  }
  if (first && !bounds && [...els.scenario.options].some((o) => o.value === FIRST_SCENARIO)) {
    els.scenario.value = FIRST_SCENARIO;
    await loadScenario(FIRST_SCENARIO);
  }
  // Inert until here, so nothing picked meanwhile is overwritten above.
  els.panel.inert = false;
  // A job started before a reload is still running, or has a log to show.
  follow();
}

init();