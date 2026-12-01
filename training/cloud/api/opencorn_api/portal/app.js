// OpenCorn portal. Plain JS, no libraries: it's viewed through an SSH tunnel.
const $ = s => document.querySelector(s);
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[c]);
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.style.opacity = 1; clearTimeout(t._h); t._h = setTimeout(() => t.style.opacity = 0, 2200); }
const when = s => s ? new Date(s).toLocaleString([], {dateStyle: "short", timeStyle: "short"}) : "–";
const dur = s => { s = Math.max(0, Math.round(s)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return h ? `${h} h ${m} min` : `${m} min`; };
const prettyClip = id => id.replace(/^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})-(\d{3})$/, "$3/$2 $4:$5:$6");

async function api(path, body) {
  const opt = body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json", "X-OpenCorn": "1"},
                                         body: JSON.stringify(body)};
  const r = await fetch(path, opt);
  let data = {};
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(data.error || `${r.status}`);
  $("#conn").textContent = "";
  return data;
}

// tabs

function showTab() {
  let name = (location.hash || "#live").slice(1);
  if (name === "training") name = "live";  // old bookmark
  document.querySelectorAll(".tab").forEach(t => t.hidden = t.id !== "tab-" + name);
  document.querySelectorAll("nav a").forEach(a => a.classList.toggle("on", a.dataset.tab === name));
  ({live: loadLive, settings: loadOverview, clips: () => clips.length || loadClips(), models: loadModels, devices: loadDevices})[name]?.();
}
window.addEventListener("hashchange", showTab);

const ago = (s, now) => {
  if (!s) return "never";
  const d = Math.max(0, ((now ? new Date(now) : new Date()) - new Date(s)) / 1000);
  return d < 60 ? `${Math.round(d)} s ago` : d < 3600 ? `${Math.round(d / 60)} min ago` : d < 86400 ? `${Math.round(d / 3600)} h ago` : when(s);
};
const clock = s => s ? new Date(s).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"}) : "";
const score = t => t ? `${t.bags_found}/${t.bags_total} bags, ${t.false_alarms} false alarm${t.false_alarms === 1 ? "" : "s"}` : "–";

// live

let live = null;

async function loadLive() {
  let o;
  try { o = await api("/api/live"); } catch (e) { $("#conn").textContent = "Can't reach the VM: " + e.message; return; }
  live = o; cfg = o.config;
  const p = o.progress || {}, now = o.now;
  $("#mode").textContent = o.mode === "train" ? "Training" : "Playing";
  $("#mode").style.color = o.mode === "train" ? "var(--warn)" : "var(--good)";
  $("#mode-sub").textContent = o.mode === "train" ? `Cameras record clips for ${dur(o.expires_in_s)} more. A camera asks when it starts: restart it to pick this up.` :
    (cfg.mode === "train" ? "Training time ran out, so cameras play" : "Cameras play the game and record nothing");
  $("#train-on").textContent = o.mode === "train" ? "Restart the 3 h" : "Start training (3 h)";
  $("#train-off").disabled = o.mode !== "train";
  const size = o.round_size, got = Math.min(p.collected || 0, size);
  $("#bar-text").textContent = `${p.collected || 0} / ${size} clips`;
  $("#bar").style.width = `${100 * got / Math.max(1, size)}%`;
  $("#bar-sub").textContent = `Round ${p.round || 1} · ${cfg.goal === "new" ? "a new model from scratch (rounds after it improve it)" : "improving the best model so far"}`;
  drawFlow(o);
  drawTraining(o);
  drawRounds(o.rounds || []);
  drawFeed(o.events || [], now);
}

// One card per step, left to right: what each part of the loop is doing now.
function drawFlow(o) {
  const now = o.now, p = o.progress || {}, lab = o.activity.labeller || {}, tr = o.activity.trainer || {};
  const steps = [];
  // camera
  const cams = o.cameras || [];
  const camLines = cams.map(c => {
    const s = c.seen || {};
    const doing = s.last_call === "clips" && s.uploading ? "uploading a clip" : s.last_call === "status" && s.training ? "watching a model train" :
      s.mode === "train" ? "recording throws" : s.mode === "play" ? "playing" : "not seen yet";
    return `<b>${esc(c.name)}</b> · ${esc(doing)}<div class="sub">last call ${esc(s.last_call || "–")} ${esc(ago(s.last_seen, now))} · model ${esc(c.model || "?")}` +
      (s.last_error ? ` · <span class="bad">${esc(s.last_error)}</span>` : "") + `</div>`;
  });
  const anyRecent = cams.some(c => c.seen && (new Date(now) - new Date(c.seen.last_seen)) < 120000);
  steps.push({title: "Camera", state: anyRecent ? "on" : cams.length ? "idle" : "bad", body: camLines.join("") || "No cameras added"});
  // collect
  steps.push({title: "Collect", state: o.mode === "train" ? "on" : "idle",
    body: `<b>${esc(p.collected || 0)} / ${esc(o.round_size)}</b> clips in round ${esc(p.round || 1)}<div class="bar"><i style="width:${100 * Math.min(p.collected || 0, o.round_size) / Math.max(1, o.round_size)}%"></i></div>` +
      `<div class="sub">${o.mode === "train" ? "every throw counts, bag or not" : "training is off"}</div>`});
  // label
  const today = lab.today || {};
  const more = (lab.working || []).length > 1 ? ` <span class="sub">and ${lab.working.length - 1} more</span>` : "";
  let lb = lab.state === "labelling" && lab.clip ? `Labelling ${esc(prettyClip(lab.clip.split("/")[1] || ""))}${more}<div class="bar"><i style="width:${100 * (lab.frames_done || 0) / Math.max(1, lab.frames_total || 1)}%"></i></div>` +
    `<div class="sub">frame ${esc(lab.frames_done || 0)} of ${esc(lab.frames_total || "?")}${lab.decided ? ` · decider on ${esc(lab.decided)}` : ""}</div>` :
    `Up to date`;
  lb += `<div class="sub">${esc(lab.queue_size || 0)} waiting · today ${esc(today.clips || 0)} clips, ${esc(today.frames || 0)} frames, decider ${esc(today.decided || 0)}` +
    `${today.errors ? `, <span class="bad">${esc(today.errors)} failed</span>` : ""}</div>`;
  steps.push({title: "Label", state: stale(lab, now) ? "bad" : lab.state === "labelling" ? "on" : "idle", body: lb + staleNote(lab, now, "labeller")});
  // train
  let tb, ts = "idle";
  if (tr.state === "training") {
    ts = "on";
    tb = `<b>${esc(tr.version)}</b> · ${esc(tr.stage || "")}${tr.stage && tr.stage.startsWith("fetching") && tr.files_fetched ? ` (${esc(tr.files_fetched)})` : ""}` + (tr.stage === "training" ? `<div class="bar"><i style="width:${100 * (tr.passes_done || 0) / Math.max(1, tr.passes || 1)}%"></i></div>` +
      `<div class="sub">pass ${esc(tr.passes_done || 0)} of ${esc(tr.passes)} · ${esc(eta(tr, now))}</div>` : `<div class="sub">since ${esc(ago(tr.stage_started_at, now))}</div>`);
  } else if (tr.state === "waiting") { ts = "wait"; tb = `Round ${esc(tr.round)}: waiting for ${esc(tr.waiting_for)}`; }
  else tb = tr.last ? `Last: round ${esc(tr.last.round)} → ${esc(tr.last.version || "failed")}` : "Nothing to train yet";
  steps.push({title: "Train", state: stale(tr, now) ? "bad" : ts, body: tb + staleNote(tr, now, "trainer")});
  // test
  const lr = o.latest_report;
  steps.push({title: "Test", state: lr ? (lr.better ? "good" : "idle") : "idle",
    body: lr ? `<b>${esc(lr.version)}</b> ${lr.better ? `<span class="tag good">better</span>` : `<span class="tag">not better</span>`}` +
      `<div class="sub">${esc(score(lr.test))}</div><div class="sub">vs ${esc(lr.parent || "nothing")}: ${esc(score(lr.current_test))}</div>` : "No model tested yet"});
  // install
  const cur = o.current || {};
  const inst = cams.map(c => {
    const last = c.last_install, s = c.seen || {};
    const st = s.install && s.install !== c.model ? `downloading ${esc(s.install)}` : last ? (last.ok ? `has ${esc(last.version)} <span class="good">✓</span>` :
      `<span class="bad">${esc(last.version)} failed</span>`) : "nothing installed yet";
    return `<b>${esc(c.name)}</b> · ${st}`;
  }).join("<br>");
  const allHave = cams.length && cams.every(c => c.model === cur.version);
  steps.push({title: "Install", state: !cur.version ? "idle" : allHave ? "good" : "wait",
    body: `Current: <b>${esc(cur.version || "none")}</b>${o.rollback && o.rollback.status === "pending" ? ` <span class="tag warn">rollback pending</span>` : ""}<div class="sub">${inst || "no cameras"}</div>`});
  $("#flow").innerHTML = steps.map(s => `<div class="step ${s.state}"><h3><span class="led"></span>${esc(s.title)}</h3><div>${s.body}</div></div>`).join("");
}

// a service that hasn't written for 3 minutes is probably down (they beat once a minute)
const stale = (a, now) => !a.updated_at || (new Date(now) - new Date(a.updated_at)) > 180000;
const staleNote = (a, now, who) => stale(a, now) ? `<div class="sub bad">no word from the ${who} ${a.updated_at ? ago(a.updated_at, now) : "yet"}</div>` : "";

function eta(tr, now) {
  if (!tr.passes_done || !tr.stage_started_at) return "starting";
  const spent = (new Date(now) - new Date(tr.stage_started_at)) / 1000, per = spent / tr.passes_done;
  return `about ${dur(per * Math.max(0, tr.passes - tr.passes_done))} left (it may stop early)`;
}

function drawTraining(o) {
  const tr = o.activity.trainer || {}, now = o.now;
  let html;
  if (tr.state === "training") {
    html = `Round <b>${esc(tr.round)}</b> → <b>${esc(tr.version)}</b> (${tr.goal === "new" ? "new, from ImageNet" : "improving " + esc(tr.started_from || tr.current || "")})` +
      ` · started ${esc(ago(tr.started_at, now))}<br>Now: <b>${esc(tr.stage)}</b>` +
      (tr.stage && tr.stage.startsWith("fetching") && tr.files_fetched ? ` · ${esc(tr.files_fetched)} files so far` : "") +
      (tr.recordings ? ` · ${esc(tr.recordings)} recordings` : "") +
      (tr.passes_done ? ` · pass ${esc(tr.passes_done)} of ${esc(tr.passes)}, loss ${esc(tr.train_loss)} train / ${esc(tr.test_loss)} test` : "") +
      (tr.stopped_early ? ` · stopped early (no more improvement)` : "") +
      (tr.test ? `<br>Test: ${esc(score(tr.test))} vs current ${esc(score(tr.current_test))} → ${tr.better ? "better" : "not better"}` : "");
  } else if (tr.state === "waiting") html = `Round ${esc(tr.round)} is full, waiting for ${esc(tr.waiting_for)}.`;
  else if (tr.last) html = tr.last.error ? `Last round (${esc(tr.last.round)}) failed: <span class="bad">${esc(tr.last.error)}</span>` :
    `Last round (${esc(tr.last.round)}) made ${esc(tr.last.version)}: ${esc(tr.last.reason || (tr.last.better ? "better" : "not better"))}`;
  else html = "No model has trained yet. A full round starts one.";
  $("#train-now").innerHTML = html;
  const on = tr.state === "training" && tr.stage === "training";
  $("#pass-bar-wrap").hidden = !on;
  if (on) $("#pass-bar").style.width = `${100 * (tr.passes_done || 0) / Math.max(1, tr.passes || 1)}%`;
  $("#loss").innerHTML = tr.state === "training" && (tr.history || []).length > 1 ? lossChart(tr.history) : "";
  $("#log-wrap").hidden = !(tr.log_tail || []).length;
  $("#log").textContent = (tr.log_tail || []).join("\n");
}

// Train (solid) and test (dashed) loss by pass, as a small inline SVG.
function lossChart(h) {
  const W = 320, H = 70, xs = h.map(r => r[0]), ys = h.flatMap(r => [r[1], r[2]]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
  const X = x => 4 + (W - 8) * (x - x0) / Math.max(1, x1 - x0), Y = y => H - 4 - (H - 8) * (y - y0) / Math.max(1e-9, y1 - y0);
  const line = i => h.map((r, j) => `${j ? "L" : "M"}${X(r[0]).toFixed(1)},${Y(r[i]).toFixed(1)}`).join("");
  return `<svg viewBox="0 0 ${W} ${H}" class="chart" role="img" aria-label="loss by pass"><path d="${line(1)}" class="l1"/><path d="${line(2)}" class="l2"/></svg>` +
    `<div class="legend"><span><i style="background:var(--accent)"></i>train loss</span><span><i style="background:var(--warn)"></i>test loss</span><span>pass ${x0}–${x1}</span></div>`;
}

function drawRounds(rows) {
  $("#rounds tbody").innerHTML = rows.map(x => {
    const r = x.result;
    const res = x.status === "failed" ? `<span class="bad" title="${esc(x.error || "")}">failed</span>` :
      r ? `${esc(r.version)} ${r.better ? `<span class="tag good">better</span>` : `<span class="tag">not better</span>`}` : "–";
    return `<tr><td>${esc(x.round)}</td><td>${esc(x.goal)}</td><td>${esc(x.clips)} / ${esc(x.round_size)}</td>` +
      `<td>${x.labelled == null ? "?" : esc(x.labelled)} / ${esc(x.clips)}</td><td>${statusTag(x.status)}</td><td>${res}</td></tr>`;
  }).join("") || `<tr><td colspan="6" class="hint">No rounds yet</td></tr>`;
}

// What each event means, in a sentence.
const EVENTS = {
  camera_started: e => [`${e.device} started and asked the mode: ${e.mode}`, e.mode === "train" ? "warn" : ""],
  clip_uploaded: e => [`${e.device} sent a clip: ${e.frames} frames (${e.trigger}) · round ${e.round}: ${e.collected}/${e.round_size}`, ""],
  clip_rejected: e => [`${e.device}'s clip was refused: ${e.error}`, "bad"],
  round_full: e => [`Round ${e.round} is full (${e.clips} clips): it trains once its clips are labelled`, "warn"],
  goal_switched: e => [`Round ${e.round} onwards improves the best model`, ""],
  clip_labelled: e => [`Labelled ${prettyClip(e.clip_id)}: bag in ${e.frames_with_bags} of ${e.frames} frames` +
    (e.decided ? `, decider on ${e.decided}` : "") + (e.errors ? `, ${e.errors} failed` : "") + ` · ${e.secs} s`, e.errors ? "bad" : ""],
  training_started: e => [`Training ${e.version} for round ${e.round} (${e.goal === "new" ? "new" : "from " + e.started_from}) on ${e.recordings} recordings`, "warn"],
  model_tested: e => [`${e.version}: ${score(e.test)} vs ${e.current || "nothing"}: ${score(e.current_test)} → ${e.better ? "better" : "not better"}`, e.better ? "good" : ""],
  published: e => [`${e.version} is on the Hub` + (e.hub && e.hub.tag ? ` (${e.hub.repo}:${e.hub.tag})` : ""), ""],
  publish_failed: e => [`${e.version} didn't reach the Hub (retrying): ${e.error}`, "bad"],
  current_moved: e => [`${e.version} is now the current model (was ${e.previous || "none"}): cameras get it`, "good"],
  training_failed: e => [`Round ${e.round} failed to train: ${e.error}`, "bad"],
  install_offered: e => [`${e.device} was offered ${e.version}` + (e.size ? ` (${Math.round(e.size / 1024)} KB)` : ""), ""],
  installed: e => e.ok ? [`${e.device} flashed ${e.version}`, "good"] : [`${e.device} couldn't flash ${e.version}: ${e.error || "?"}`, "bad"],
  training_on: e => [`Training turned on until ${when(e.until)}`, "warn"],
  training_off: e => [`Training turned off`, ""],
  settings_saved: e => [`Settings saved: goal ${e.goal}, rounds ${e.round_new}/${e.round_improve}`, ""],
  rollback_requested: e => [`Rollback asked: ${e.from_version} → ${e.to_version || "the previous better model"}`, "warn"],
  camera_added: e => [`Camera ${e.device} added`, ""],
  camera_revoked: e => [`Camera ${e.device}'s key revoked`, "bad"],
};

function drawFeed(events, now) {
  $("#feed-sub").textContent = events.length ? `last ${events.length}` : "";
  $("#feed").innerHTML = events.map(e => {
    const [text, cls] = (EVENTS[e.kind] || (x => [x.kind, ""]))(e);
    return `<li class="${cls}"><time title="${esc(when(e.at))}">${esc(clock(e.at))}</time><span>${esc(text)}</span></li>`;
  }).join("") || `<li class="hint">Nothing yet. Turn training on and start the camera.</li>`;
}

$("#train-on").onclick = async () => { try { await api("/api/training", {on: true}); toast("Training on for 3 h"); loadLive(); } catch (e) { toast(e.message); } };
$("#train-off").onclick = async () => { try { await api("/api/training", {on: false}); toast("Training off"); loadLive(); } catch (e) { toast(e.message); } };
setInterval(() => { if (!document.hidden && !$("#tab-live").hidden) loadLive(); }, 3000);

// settings

let cfg = null, formDirty = false;

async function loadOverview() {
  let o;
  try { o = await api("/api/overview"); } catch (e) { $("#conn").textContent = "Can't reach the VM: " + e.message; return; }
  cfg = o.config;
  const c = o.current;
  $("#current").innerHTML = c && c.version ? `<b>${esc(c.version)}</b> · <span class="mono">${esc((c.sha256 || "").slice(0, 12))}</span>` +
    (c.hub && c.hub.url ? ` · ${esc(c.hub.repo || "")}:${esc(c.hub.tag || "")}` : "") : "None yet";
  if (o.rollback && o.rollback.status === "pending") $("#current").innerHTML += ` · <span class="tag warn">rollback pending</span>`;
  if (!formDirty) fillForm();
}

function statusTag(s) {
  const cls = {collecting: "", ready: "warn", training: "warn", done: "good", failed: "bad"}[s] ?? "";
  return `<span class="tag ${cls}">${esc(s || "–")}</span>`;
}

function fillForm() {
  const f = $("#settings");
  if (!cfg) return;
  f.goal.value = cfg.goal;
  f.round_new.value = cfg.round_new; f.round_improve.value = cfg.round_improve;
  f.labeller0.value = cfg.labellers[0] || ""; f.labeller1.value = cfg.labellers[1] || ""; f.decider.value = cfg.decider;
  const b = cfg.better_rule || {};
  f.min_bags_found_delta.value = b.min_bags_found_delta; f.max_false_alarm_increase.value = b.max_false_alarm_increase;
  f.score_threshold.value = b.score_threshold;
  formDirty = false;
}
$("#settings").addEventListener("input", () => formDirty = true);
$("#settings-reset").onclick = () => fillForm();
$("#settings").addEventListener("submit", async e => {
  e.preventDefault();
  const f = e.target, n = x => parseInt(x.value, 10);
  try {
    const r = await api("/api/config", {goal: f.goal.value, round_new: n(f.round_new), round_improve: n(f.round_improve),
      labellers: [f.labeller0.value.trim(), f.labeller1.value.trim()], decider: f.decider.value.trim(),
      better_rule: {min_bags_found_delta: n(f.min_bags_found_delta), max_false_alarm_increase: n(f.max_false_alarm_increase),
                    score_threshold: n(f.score_threshold)}});
    cfg = r.config; formDirty = false; toast("Saved"); loadOverview();
  } catch (err) { toast("Not saved: " + err.message); }
});

// clips

let clips = [], total = 0, clip = null, idx = 0, img = new Image();
const cv = $("#cv"), ctx = cv.getContext("2d");

async function loadClips(more) {
  const dev = $("#clip-device").value;
  try {
    const r = await api(`/api/clips?offset=${more ? clips.length : 0}&limit=40&device=${encodeURIComponent(dev)}`);
    clips = more ? clips.concat(r.clips) : r.clips; total = r.total;
  } catch (e) { return toast("Clips: " + e.message); }
  $("#clips-total").textContent = `${total}`;
  $("#clips-more").hidden = clips.length >= total;
  const devs = new Set([...$("#clip-device").options].map(o => o.value));
  clips.forEach(c => { if (!devs.has(c.device)) { devs.add(c.device); $("#clip-device").append(new Option(c.device, c.device)); } });
  $("#clip-grid").innerHTML = clips.map((c, i) => {
    const pic = c.thumb ? `<img loading="lazy" alt="" src="/img/${esc(c.device)}/${esc(c.clip_id)}/${esc(c.thumb)}">` : `<div class="noimg">${c.unpacked ? "no frames" : "unpacking"}</div>`;
    const lab = !c.labelled ? `<span class="tag">not labelled</span>` :
      (c.frames_with_bags ? `<span class="tag good">bag in ${c.frames_with_bags}</span>` : `<span class="tag">no bag</span>`) +
      (c.unsure ? ` <span class="tag warn">${c.unsure} unsure</span>` : "");
    return `<div class="clip${clip && clip.clip_id === c.clip_id ? " on" : ""}" data-i="${i}">${pic}<div class="cap">` +
      `<div>${esc(prettyClip(c.clip_id))}</div><div class="sub">${esc(c.device)} · ${c.frames} fr · ${esc(c.trigger || "")}</div>${lab}</div></div>`;
  }).join("") || `<div class="hint">No clips yet. Turn training on and drop some bags.</div>`;
  document.querySelectorAll(".clip").forEach(el => el.onclick = () => openClip(clips[+el.dataset.i]));
}
$("#clips-reload").onclick = () => loadClips();
$("#clips-more").onclick = () => loadClips(true);
$("#clip-device").onchange = () => loadClips();

async function openClip(c) {
  try { clip = await api(`/api/clip/${encodeURIComponent(c.device)}/${encodeURIComponent(c.clip_id)}`); } catch (e) { return toast(e.message); }
  document.querySelectorAll(".clip").forEach(el => el.classList.toggle("on", clips[+el.dataset.i].clip_id === c.clip_id));
  $("#viewer").hidden = false;
  $("#v-title").textContent = `${clip.device} · ${prettyClip(clip.clip_id)}` + (clip.label_model ? ` · ${clip.label_model}` : "");
  $("#strip").innerHTML = clip.frames.map((f, i) => `<div class="t" data-i="${i}"><img loading="lazy" alt="" src="${src(f)}"><span></span></div>`).join("");
  document.querySelectorAll("#strip .t").forEach(t => t.onclick = () => show(+t.dataset.i));
  show(Math.max(0, clip.frames.findIndex(f => f.file === c.thumb)));  // start on the frame shown in the grid
  if (window.innerWidth <= 1100) $("#viewer").scrollIntoView({behavior: "smooth", block: "start"});
}
const src = f => `/img/${encodeURIComponent(clip.device)}/${encodeURIComponent(clip.clip_id)}/${encodeURIComponent(f.file)}`;
const kind = f => !clip.labelled ? "" : f.boxes == null ? "unsure" : f.boxes.length ? "bag" : "none";
const vote = (v, n) => { if (!v) return null; const k = Object.keys(v); return k.length > n ? v[k[n]] : null; };

function show(i) {
  if (!clip || !clip.frames.length) return;
  idx = (i + clip.frames.length) % clip.frames.length;
  const f = clip.frames[idx];
  img = new Image(); img.onload = draw; img.src = src(f);
  document.querySelectorAll("#strip .t").forEach((t, j) => {
    const g = clip.frames[j], k = kind(g);
    t.className = "t " + k + (j === idx ? " cur" : "");
    t.querySelector("span").textContent = {bag: "●", unsure: "?", none: ""}[k] || "";
  });
  const cur = $("#strip").children[idx], strip = $("#strip");
  if (cur) strip.scrollLeft = cur.offsetLeft - strip.offsetLeft - (strip.clientWidth - cur.offsetWidth) / 2;
  const k = kind(f), v = $("#verdict");
  v.textContent = !clip.labelled ? "Not labelled yet" : k === "unsure" ? "Labellers unsure: left out" :
    k === "bag" ? `${f.boxes.length} bag${f.boxes.length > 1 ? "s" : ""}` : "Nothing here";
  v.className = "verdict " + (k === "unsure" || !clip.labelled ? "warn" : "good");
  $("#detail").textContent = `Frame ${idx + 1} of ${clip.frames.length} · ${f.t_ms} ms · board score ${f.score}` +
    (f.source ? ` · ${f.source}` : "") + (f.votes ? " · " + Object.entries(f.votes).map(([n, b]) => `${n}: ${b == null ? "failed" : b.length}`).join(", ") : "");
  $("#badge").textContent = `${f.file} · ${idx + 1}/${clip.frames.length}`;
  draw();
}

function draw() {
  const f = clip && clip.frames[idx]; if (!f) return;
  ctx.clearRect(0, 0, cv.width, cv.height);
  if (!img.complete || !img.naturalWidth) return;
  ctx.drawImage(img, 0, 0, cv.width, cv.height);
  const sx = cv.width / img.naturalWidth, sy = cv.height / img.naturalHeight;
  const css = n => getComputedStyle(document.body).getPropertyValue(n);
  const rect = (b, color, width, dash) => {
    ctx.setLineDash(dash || []); ctx.lineWidth = width; ctx.strokeStyle = color;
    ctx.strokeRect(b[0] * sx, b[1] * sy, (b[2] - b[0]) * sx, (b[3] - b[1]) * sy);
  };
  if (f.votes && f.source !== "agree") {
    (vote(f.votes, 0) || []).forEach(b => rect(b, css("--first"), 2, [6, 4]));
    (vote(f.votes, 1) || []).forEach(b => rect(b, css("--glm"), 2, [2, 4]));
  }
  (f.boxes || []).forEach(b => rect(b, css("--good"), 3));
}
document.addEventListener("keydown", e => {
  if ($("#tab-clips").hidden || !clip || e.target.closest("input,select")) return;
  if (e.key === "ArrowRight") { show(idx + 1); e.preventDefault(); }
  if (e.key === "ArrowLeft") { show(idx - 1); e.preventDefault(); }
});

// models

async function loadModels() {
  let r;
  try { r = await api("/api/models"); } catch (e) { return toast("Models: " + e.message); }
  const rb = r.rollback;
  $("#rollback-state").innerHTML = rb ? `Last rollback request: ${statusTag(rb.status)} from ${esc(rb.from_version)} to ` +
    `${esc(rb.to_version || "the previous better model")} (${esc(rb.reason)}${rb.device ? ", " + esc(rb.device) : ""}) · ${esc(when(rb.requested_at))}` : "";
  const pending = rb && rb.status === "pending";
  $("#models tbody").innerHTML = r.models.map(m => {
    const t = m.test || {}, cur = m.version === r.current;
    const btn = cur ? `<button class="danger" data-rb="" ${pending ? "disabled" : ""}>Roll back</button>` :
      (m.missing_report || !m.better ? "" : `<button data-rb="${esc(m.version)}" ${pending ? "disabled" : ""}>Make current</button>`);
    return `<tr><td><b>${esc(m.version)}</b> ${cur ? `<span class="tag cur">current</span>` : ""}</td><td>${esc(when(m.created_at))}</td>` +
      `<td>${esc(m.round ?? "–")}</td><td>${esc(t.bags_found ?? "–")} / ${esc(t.bags_total ?? "–")}</td>` +
      `<td>${esc(t.false_alarms ?? "–")} in ${esc(t.frames_total ?? "–")}</td>` +
      `<td>${m.missing_report ? `<span class="tag warn">no report</span>` : m.better ? `<span class="tag good">yes</span>` : `<span class="tag">no</span>`}</td>` +
      `<td>${m.hub ? esc(`${m.hub.repo || ""}:${m.hub.tag || ""}`) : "–"}</td><td class="mono">${esc((m.sha256 || "").slice(0, 12))}</td><td>${btn}</td></tr>`;
  }).join("") || `<tr><td colspan="9" class="hint">No models yet</td></tr>`;
  document.querySelectorAll("[data-rb]").forEach(b => b.onclick = async () => {
    const to = b.dataset.rb || null;
    if (!confirm(to ? `Make ${to} the current model? Cameras will be offered it.` : `Roll back ${r.current} to the previous better model?`)) return;
    try { await api("/api/rollback", {to_version: to}); toast("Rollback requested"); loadModels(); } catch (e) { toast(e.message); }
  });
}

// devices

async function loadDevices() {
  let r;
  try { r = await api("/api/devices"); } catch (e) { return toast("Devices: " + e.message); }
  $("#devices tbody").innerHTML = r.devices.map(d => `<tr><td><b>${esc(d.name)}</b> ${d.revoked ? `<span class="tag bad">revoked</span>` : ""}</td>` +
    `<td>${d.seen ? `${esc(d.seen.last_call)} · ${esc(ago(d.seen.last_seen))}` : "never"}</td><td>${esc(when(d.added_at))}</td><td class="mono">${esc(d.key_sha256_start)}…</td><td>${esc(d.model || "–")}</td>` +
    `<td>${d.last_install ? esc(d.last_install.version) + " " + (d.last_install.ok ? `<span class="tag good">ok</span>` :
      `<span class="tag bad" title="${esc(d.last_install.error || "")}">failed</span>`) : "–"}</td>` +
    `<td>${d.revoked ? "" : `<button class="danger" data-rv="${esc(d.name)}">Revoke</button>`}</td></tr>`).join("") ||
    `<tr><td colspan="7" class="hint">No cameras yet</td></tr>`;
  document.querySelectorAll("[data-rv]").forEach(b => b.onclick = async () => {
    if (!confirm(`Revoke ${b.dataset.rv}'s key? The camera stops working until it gets a new key.`)) return;
    try { await api(`/api/devices/${encodeURIComponent(b.dataset.rv)}/revoke`, {}); toast("Revoked"); loadDevices(); } catch (e) { toast(e.message); }
  });
}
$("#add-device").addEventListener("submit", async e => {
  e.preventDefault();
  const f = e.target;
  try {
    const r = await api("/api/devices", {name: f.devname.value.trim(), sha256: f.sha256.value.trim() || null});
    f.reset();
    if (r.key) { $("#new-key-value").textContent = r.key; $("#new-key").hidden = false; }
    toast(`Added ${r.name}`); loadDevices();
  } catch (err) { toast("Not added: " + err.message); }
});
$("#copy-key").onclick = () => navigator.clipboard.writeText($("#new-key-value").textContent).then(() => toast("Copied"));
$("#hide-key").onclick = () => { $("#new-key-value").textContent = ""; $("#new-key").hidden = true; };

showTab();
