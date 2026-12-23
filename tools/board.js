"use strict";

const HOUR = 3600;
const POLL = 15000;
const CATCH_UP = 27;
const STALE = 120;
const feed = document.querySelector('meta[name="board-feed"]').content;
const snapshot = feed === "./snapshot.json";
const el = id => document.getElementById(id);
const clock = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", hourCycle: "h23", hour: "2-digit", minute: "2-digit",
});
const date = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", dateStyle: "full" });
const day = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", weekday: "short", month: "short", day: "numeric",
});
const fmt = (format, t) => format.format(t * 1000);
const hours = t => fmt(clock, t).slice(0, 2);
const readableTime = (t, now) => (fmt(date, t) === fmt(date, now) ? "" : fmt(day, t) + " ") + fmt(clock, t);
const windowText = (start, end, now) => `${readableTime(start, now)}–${readableTime(end, now)}`;
const gib = (mb, decimals = 1) => (mb / 1024).toFixed(decimals);
const escapes = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = text => String(text).replace(/[&<>"']/g, ch => escapes[ch]);
const grouped = gpu => Object.entries(gpu.users).sort(([a, x], [b, y]) => (y - x) || a.localeCompare(b));
const stateText = state => state[0].toUpperCase() + state.slice(1);
const kindOf = entry => entry.kind === "scheduled" ? "scheduled" : "backfill";
const kindLabel = entry => kindOf(entry) === "scheduled" ? "Scheduled" : "Backfill";

const UNKNOWN = "Unknown user";
const occupantWarnings = { off: "Not on board", unknown: "Owner unknown", unresolved: "Run attribution unresolved", old: "On old board" };
const IN_USE_MB = 2048;  // a CUDA context alone stays below this; more memory, or any utilization, is someone's work
const inUse = gpu => Object.keys(gpu.users).length > 0 || gpu.exited || gpu.mem_mb > IN_USE_MB || gpu.util > 0;

// A GPU that reads as in use is never Free, whether or not anyone is listed on it.
function gpuStatus(gpu, entries) {
  if (!gpu.available) return ["unknown", "Unavailable"];
  if (gpu.unattributed) return ["unattributed", "In use, owner unknown"];
  if (!inUse(gpu)) {
    if (entries.length) return ["claimed", "Claimed"];
    return gpu.reserved ? ["reserved", "Reserved"] : ["free", "Free"];
  }
  const users = Object.keys(gpu.users).filter(user => user !== UNKNOWN);
  if (!users.length) {
    if (!Object.keys(gpu.users).length && gpu.exited) return ["busy", "In use · process exited"];
    return ["unattributed", "In use, owner unknown"];
  }
  const kinds = users.map(user => occupantKind(user, entries, gpu.old_board));
  if (kinds.includes("off")) return ["offboard", "Not on board"];
  if (Object.hasOwn(gpu.users, UNKNOWN)) return ["unattributed", "In use, some owners unknown"];
  if (kinds.includes("unresolved")) return ["unresolved", occupantWarnings.unresolved];
  if (kinds.every(kind => kind === "old")) return ["old", occupantWarnings.old];
  return ["busy", "In use"];
}

function occupantKind(user, entries, old = []) {
  if (user === UNKNOWN) return "unknown";
  if (old.includes(user)) return "old";
  const mine = entries.filter(entry => entry.user === user);
  if (!mine.length) return "off";
  const active = mine.filter(entry => entry.state !== "needs-reconcile");
  if (!active.length) return "unresolved";
  return active.some(entry => kindOf(entry) === "scheduled") ? "scheduled" : "backfill";
}

function colors(data) {
  const users = new Set([...data.gpus.flatMap(gpu => Object.keys(gpu.users)),
    ...data.entries.map(entry => entry.user), ...data.bookings.map(booking => booking.user)]);
  const slots = new Map();
  const taken = new Set();
  for (const user of Array.from(users).sort()) {
    let slot = Array.from(user).reduce((sum, ch, i) => sum + (i + 1) * ch.charCodeAt(0), 0) % 8;
    while (taken.has(slot) && taken.size < 8) slot = (slot + 1) % 8;
    taken.add(slot);
    slots.set(user, `var(--u${slot + 1})`);
  }
  return slots;
}

function tile(gpu, entries, slots, now) {
  const users = grouped(gpu);
  const [state, label] = gpuStatus(gpu, entries);
  const active = entries.filter(entry => entry.state !== "needs-reconcile");
  const exitedMb = gpu.exited?.mem_mb || 0;
  const colour = user => user === UNKNOWN ? "var(--crit)" : slots.get(user);
  let occupants = users.map(([user, mb]) => {
    const kind = occupantKind(user, entries, gpu.old_board);
    const warning = occupantWarnings[kind];
    const flag = warning ? `<span class="flag">${warning}</span>` : "";
    return `
    <li class="who ${kind}"><span class="dot" style="--c:${colour(user)}"></span>
      <span class="name">${esc(user)}</span><span class="mem">${mb ? gib(mb) + " GiB" : ""}</span>${flag}</li>`;
  }).join("");
  if (state === "unattributed" && !users.length) occupants = `
    <li class="who unknown"><span class="dot" style="--c:var(--crit)"></span>
      <span class="name">No process listed</span><span class="flag">Owner unknown</span></li>`;
  if (gpu.display_context) occupants += '<li class="hint">display context</li>';
  if (gpu.exited) {
    const count = gpu.exited.count;
    const name = count === 1 ? "Exited process" : `${count} exited processes`;
    occupants += `<li class="who"><span class="name">${name}</span></li>`;
  }
  let segments = "";
  if (gpu.total_mb) {
    segments = users.filter(([, mb]) => mb).map(([user, mb]) => `
    <span class="seg ${occupantKind(user, entries, gpu.old_board)}" style="width:${100 * mb / gpu.total_mb}%;--c:${colour(user)}"
      title="${esc(user)}: ${gib(mb)} GiB"></span>`).join("");
    if (exitedMb) segments += `
    <span class="seg" style="width:${100 * exitedMb / gpu.total_mb}%;--c:var(--muted)"
      title="Exited process: ${gib(exitedMb)} GiB"></span>`;
    const unlisted = gpu.mem_mb - users.reduce((sum, [, mb]) => sum + mb, 0) - exitedMb;
    if (state === "unattributed" && unlisted > IN_USE_MB) segments += `
    <span class="seg unknown" style="width:${100 * unlisted / gpu.total_mb}%;--c:var(--crit)"
      title="No process listed: ${gib(unlisted)} GiB"></span>`;
  }
  const owner = user => `<span class="dot" style="--c:${colour(user)}"></span><b>${esc(user)}</b>`;
  const tasks = active.sort((a, b) => kindOf(b).localeCompare(kindOf(a))).map(entry => {
    const kind = kindOf(entry);
    const until = entry.until ? kind === "scheduled" && entry.started
      ? windowText(entry.started, entry.until, now) : `until ${readableTime(entry.until, now)}` : "End unknown";
    return `<div class="task ${kind}"><div class="task-meta">${owner(entry.user)}<span class="tag ${kind}">${kindLabel(entry)}</span>
      <span class="until">${until}</span></div></div>`;
  });
  const holds = new Map();
  for (const entry of entries) {
    if (entry.state === "needs-reconcile") holds.set(entry.user, (holds.get(entry.user) || 0) + 1);
  }
  for (const [user, count] of holds) {
    tasks.push(`<div class="task"><div class="task-meta">${owner(user)}
      <span class="tag warn">Held for reconciliation</span>
      <span>${count} ${count === 1 ? "entry" : "entries"}</span></div></div>`);
  }
  if (gpu.expected_release) tasks.push(`<p class="hint">Expected release ${readableTime(gpu.expected_release, now)} ET</p>`);
  else if (gpu.eta_unknown && gpu.available) tasks.push('<p class="hint">ETA unknown</p>');
  for (const state of ["standing", "pending"]) {
    if (!gpu[state]) continue;
    const [start, end, user] = gpu[state];
    tasks.push(`<div class="task"><div class="task-meta"><b>${esc(user)}</b>
      <span class="tag ${state}">${stateText(state)} booking</span>
      <span class="until">${windowText(start, end, now)}</span></div></div>`);
  }
  const scheduled = active.some(entry => kindOf(entry) === "scheduled");
  const role = scheduled ? " has-scheduled" : active.length ? " backfill-only" : "";
  const used = gpu.total_mb ? `<b>${gib(gpu.mem_mb, 0)}</b> / ${gib(gpu.total_mb, 0)} GiB` : "Memory unavailable";
  const util = gpu.util === null ? "–" : `${Number(gpu.util)}<small>%</small>`;
  return `<article class="tile ${state}${role}" aria-label="GPU ${Number(gpu.gpu)}, ${label}">
    <header class="tile-head"><h3>GPU ${Number(gpu.gpu)}</h3><span class="state-pill ${state}">${label}</span></header>
    <ul class="whos">${occupants}</ul>
    <div class="gauge"><div class="meter" role="img" aria-label="GPU ${Number(gpu.gpu)} memory by user">${segments}</div>
      <div class="meter-legend"><span class="memtext">${used}</span>
        <span class="util"><span class="util-num">${util}</span> util</span></div></div>${tasks.join("")}</article>`;
}

function warnings(data, entries) {
  const states = data.gpus.map(g => gpuStatus(g, entries(g.gpu))[0]);
  const stalled = (data.stalled_releases || []).map(hold => `<span class="chip alert unresolved">
    ${esc(hold.user)} stopping for ${Math.floor(hold.seconds / 60)} min with empty GPUs
    ${hold.gpus.map(Number).join(", ")}</span>`).join("");
  return [["unattributed", "in use, owner unknown"], ["offboard", "not on board"],
    ["unresolved", "with unresolved run attribution"]].map(([state, text]) => {
    const n = states.filter(s => s === state).length;
    return n ? `<span class="chip alert ${state}"><b>${n}</b> GPU${n === 1 ? "" : "s"} ${text}</span>` : "";
  }).join("") + stalled;
}

function calendar(data, slots) {
  const now = data.t;
  const t0 = Math.floor(now / HOUR) * HOUR - 3 * HOUR;
  const t1 = t0 + 76 * HOUR;
  const pct = t => 100 * (Math.max(t0, Math.min(t1, t)) - t0) / (t1 - t0);
  const nowX = pct(now);
  const lines = [], days = [], ticks = [], nights = [];
  const at = (cls, t, body = "") => `<div class="${cls}" style="left:${pct(t)}%">${body}</div>`;
  const night = (a, b) => `<div class="night" style="left:${pct(a)}%;width:${pct(b) - pct(a)}%"></div>`;
  const first = Number(hours(t0));
  if (first >= 3) days.push(at("day-label first", t0, fmt(day, t0)));
  if (first < 7) nights.push(night(t0, t0 + (7 - first) * HOUR));
  if (first > 22) nights.push(night(t0, t0 + (31 - first) * HOUR));
  for (let t = t0; t <= t1; t += HOUR) {
    const h = Number(hours(t));
    if (!h) {
      lines.push(at("day-line", t));
      days.push(at("day-label", t, fmt(day, t)));
    } else if (h % 3 === 0 && t - t0 >= 2 * HOUR) {
      ticks.push(at(h % 6 ? "tick" : "tick major", t, `<span>${hours(t)}</span>`));
    }
    if (h === 22) nights.push(night(t, t + 9 * HOUR));
  }

  const rows = data.gpus.map(gpu => {
    const entries = data.entries.filter(entry => entry.gpus.includes(gpu.gpu));
    const items = data.bookings.filter(b => b.gpus.includes(gpu.gpu) && b.end > t0 && b.start < t1)
      .map(b => ({ a: b.start, b: b.end, user: b.user, type: "book", state: b.state, label: stateText(b.state),
        detail: windowText(b.start, b.end, now) }));
    for (const entry of entries) {
      if (entry.state === "needs-reconcile") continue;
      const a = Math.min(entry.started || now, now);
      const b = Math.max(entry.until || now, now);
      items.push({ a, b, user: entry.user, type: kindOf(entry), label: kindLabel(entry),
        detail: entry.until ? windowText(a, entry.until, now) : "End unknown" });
    }
    for (const [user, mb] of grouped(gpu)) {
      const label = occupantWarnings[occupantKind(user, entries, gpu.old_board)];
      if (label && label !== occupantWarnings.old) items.push({ a: now, b: now + 3 * HOUR, user, type: "unreg", label,
        detail: `${gib(mb)} GiB on GPU ${gpu.gpu}, end unknown` });
    }
    if (gpu.available && gpuStatus(gpu, entries)[0] === "unattributed" && !Object.keys(gpu.users).length) items.push({ a: now, b: now + 3 * HOUR,
      user: UNKNOWN, type: "unreg", label: "Owner unknown", detail: `${gib(gpu.mem_mb)} GiB on GPU ${gpu.gpu}, no process listed` });
    const ends = [];
    const blocks = items.sort((a, b) => a.a - b.a || a.b - b.b).map(it => {
      let lane = ends.findIndex(end => end <= it.a);
      if (lane < 0) lane = ends.length;
      ends[lane] = it.b;
      const clash = items.some(other => other.user !== it.user && [it.type, other.type].includes("book") &&
        (it.type === "unreg" ? other.a <= now && now < other.b : other.type === "unreg" ? it.a <= now && now < it.b :
          it.a < other.b && other.a < it.b));
      const title = `${it.user} · ${it.label}\n${it.detail}${clash ? "\nOverlaps a booking or another user" : ""}`;
      const left = pct(it.a);
      const text = it.type === "scheduled" ? `${it.label} ${it.detail}` : it.label;
      const unknown = it.user === UNKNOWN;
      return `<div class="blk ${it.type}${unknown ? " unknown" : ""} ${esc(it.state || "")}${clash ? " clash" : ""}"
        style="left:${left}%;width:${Math.max(0.4, pct(it.b) - left)}%;top:calc(${lane} * var(--lane));--c:${unknown ? "var(--crit)" : slots.get(it.user)}"
        title="${esc(title)}"><span class="blk-text"><b>${esc(it.user)}</b> <span class="t">${esc(text)}</span></span></div>`;
    }).join("");
    return `<div class="cal-row" style="--lanes:${Math.max(1, ends.length)}"><div class="cal-gpu">GPU ${Number(gpu.gpu)}</div>
      <div class="cal-track">${blocks}</div></div>`;
  }).join("");
  return `<div class="cal" style="min-width:calc(var(--gpucol) + 76 * var(--hour))">
    <div class="cal-axis"><div class="cal-gpu"></div><div class="cal-track">
      ${days.join("")}${lines.join("")}${ticks.join("")}${at("now-tick", now)}</div></div>
    <div class="cal-body"><div class="cal-under"><div class="cal-gpu"></div><div class="cal-track">
      ${nights.join("")}<div class="past" style="width:${nowX}%"></div>${lines.join("")}
      ${at("now-line", now, `<span>now ${fmt(clock, now)}</span>`)}</div></div>${rows}</div></div>`;
}

function bookings(data, slots) {
  if (!data.bookings.length) return '<p class="empty">No bookings in this window.</p>';
  const rows = [...data.bookings].sort((a, b) => a.start - b.start).map(b => `<tr>
    <td><span class="dot" style="--c:${slots.get(b.user)}"></span>${esc(b.user)}</td>
    <td class="num">${esc(b.gpus.join(", "))}</td><td class="num">${windowText(b.start, b.end, data.t)}</td>
    <td><span class="state-pill ${esc(b.state)}">${esc(stateText(b.state))}</span></td>
    <td class="num">${b.state === "pending" && b.objection_close ? readableTime(b.objection_close, data.t) : "–"}</td></tr>`).join("");
  return `<div class="table-scroll" tabindex="0" aria-label="Bookings, scrolls sideways">
    <table><thead><tr><th>Who</th><th>GPUs</th><th>When (ET)</th><th>State</th><th>Objections close</th></tr></thead>
    <tbody>${rows}</tbody></table></div>`;
}

function weekly(data) {
  const m = data.metrics;
  if (!m) return "";
  const num = (value, unit = "") => value == null ? "–" : Number(value) + unit;
  const table = (heads, rows) => rows.length ? '<div class="table-scroll"><table><thead><tr>' +
    heads.map(h => `<th>${esc(h)}</th>`).join("") + "</tr></thead><tbody>" +
    rows.map(row => "<tr>" + row.map(v => `<td>${esc(v)}</td>`).join("") + "</tr>").join("") +
    '</tbody></table></div>' : '<p class="hint">No observations.</p>';
  const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  const heat = m.heatmap.map((row, i) => `<tr><th scope="row">${days[i]}</th>` + row.map(value => {
    const label = num(value, "%");
    const style = value == null ? "" : `background:color-mix(in srgb, var(--accent) ${Number(value)}%, var(--wash))`;
    return `<td style="${style}" aria-label="${label}" title="${label}"></td>`;
  }).join("") + "</tr>").join("");
  const hours = Array.from({ length: 24 }, (_, i) => `<th scope="col">${String(i).padStart(2, "0")}</th>`).join("");
  const periods = [...m.busy_periods].reverse().map(([a, b]) => `<li>${windowText(a, b, data.t)} ET</li>`).join("");
  const accounts = Object.entries(m.accounts).map(([u, r]) =>
    [u, num(r.gpu_h), num(r.util_gpu_h), num(r.zero_gpu_h), num(r.registered_pct, "%"), num(r.old_pct, "%")]);
  const reservations = Object.entries(m.bookings).map(([u, r]) =>
    [u, num(r.booked_gpu_h), num(r.owner_present_pct, "%"), num(r.remaining_gpu_h)]);
  return `<div class="sec-head"><h2 id="h-week">Past 7 days</h2><p>${num(m.observed_gpu_h)} GPU-h observed</p></div>
    <div class="summary">
    <span class="chip">Occupied <b>${num(m.occupied_pct, "%")}</b></span>
    <span class="chip">Util <b>${num(m.util_pct, "%")}</b></span>
    <span class="chip">Held at 0% <b>${num(m.held_zero_gpu_h)} GPU-h</b></span></div>
    <div class="week-grid"><div><h3>Occupancy by hour (ET)</h3><div class="table-scroll">
    <table class="heatmap" aria-label="Occupancy by weekday and hour"><thead><tr><th>ET</th>${hours}</tr></thead>
    <tbody>${heat}</tbody></table></div><p class="hint">0% light · 100% dark · blank if unobserved</p></div>
    <div><h3>All-${data.gpus.length}-busy periods</h3>
    <p class="hint">${Number(m.busy_count)} periods · ${num(m.busy_hours)} h</p>
    ${m.busy_count > m.busy_periods.length ? `<p class="hint">Latest ${m.busy_periods.length}</p>` : ""}
    ${periods ? `<ol>${periods}</ol>` : '<p class="hint">No observed periods.</p>'}</div></div>
    <h3>Per account</h3>
    ${table(["Account", "GPU-h", "Util-weighted GPU-h", "Held at 0% GPU-h", "Registered share", "On old board"], accounts)}
    <h3>Booking usage</h3>
    ${table(["Account", "Booked GPU-h", "Owner present", `${num(m.budget_gpu_h)} GPU-h budget remaining`], reservations)}`;
}

function render(data) {
  const slots = colors(data);
  const entries = gpu => data.entries.filter(entry => entry.gpus.includes(gpu));
  const free = data.free_now ?? data.gpus.filter(g => gpuStatus(g, entries(g.gpu))[0] === "free").length;
  const upcoming = data.bookings.filter(b => b.start > data.t).length;
  const source = data.gpus.find(gpu => gpu.source)?.source;
  el("gpu-count").textContent = data.model ? `${data.model} ×${data.gpus.length}` :
    `${data.gpus.length} GPUs${source ? ` · ${source}` : ""}`;
  const next = data.next_four == null ? "ETA unknown" : data.next_four <= data.t ? "now" :
    readableTime(data.next_four, data.t) + " ET";
  const forecast = data.next_four === undefined ?
    `<span class="chip"><b>${upcoming}</b> booking${upcoming === 1 ? "" : "s"} ahead</span>` :
    `<span class="chip">Next 4-GPU window <b>${next}</b></span>`;
  el("summary").innerHTML = `<span class="chip free"><b>${free}</b> of ${data.gpus.length} free</span>
    ${forecast}${warnings(data, entries)}`;
  el("tiles").innerHTML = data.gpus.map(g => tile(g, entries(g.gpu), slots, data.t)).join("");
  const week = el("week-section");
  week.innerHTML = weekly(data);
  week.hidden = !data.metrics;
  el("calendar").innerHTML = calendar(data, slots);
  el("bookings").innerHTML = bookings(data, slots);
  el("board-path").innerHTML = data.board ? ` · <code>${esc(data.board)}</code>` : "";
  for (const id of ["summary", "now-section", "cal-section", "book-section"]) el(id).hidden = false;
}

let shown = null;
let fetching = false;
let caughtUpFor = null;
const age = t => Math.max(0, Math.floor(Date.now() / 1000 - t));
function stamp() {
  if (!shown) return;
  const seconds = age(shown.t);
  const stale = seconds >= STALE;
  const elapsed = seconds < 60 ? `${seconds}s` : seconds < 3600 ? `${Math.floor(seconds / 60)}m` :
    `${Math.floor(seconds / 3600)}h`;
  const time = el("stamp");
  time.dateTime = new Date(shown.t * 1000).toISOString();
  time.dataset.ts = shown.t;
  time.textContent = `Updated ${elapsed} ago${stale ? " (stale)" : ""}`;
  time.classList.toggle("stale", stale);
  // Independent collection and poll clocks can leave a fresh sample waiting between polls.
  if (!snapshot && !fetching && seconds >= CATCH_UP && caughtUpFor !== shown.t && el("status").hidden) {
    caughtUpFor = shown.t;
    poll();
  }
}

async function get(url) {
  const response = await fetch(url, { cache: "no-store", credentials: "omit", signal: AbortSignal.timeout(5000) });
  if (!response.ok) throw new Error("Board data unavailable");
  const data = await response.json();
  if (!Number.isSafeInteger(data.t) || data.t <= 0 || data.t > Date.now() / 1000 + 30 ||
      !["gpus", "entries", "bookings"].every(k => Array.isArray(data[k]))) throw new Error("Invalid board data");
  return data;
}

function show(data) {
  if (!shown || data.t > shown.t) {
    render(data);
    shown = data;
  }
  stamp();
}

async function poll() {
  if (fetching) return;
  fetching = true;
  try {
    const data = await get(feed);
    if (!snapshot && age(data.t) >= STALE) throw new Error("Live feed is stale");
    show(data);
    el("mode").textContent = snapshot ? "GPU board · Snapshot" : "GPU board · Live";
    el("status").hidden = true;
  } catch {
    if (snapshot) {
      el("status").textContent = "Snapshot unavailable.";
      return;
    }
    try { show(await get("./snapshot.json")); } catch { /* Keep the last good reading. */ }
    el("mode").textContent = shown ? "GPU board · Snapshot" : "GPU board";
    el("status").textContent = shown ? "Live data unavailable. Showing the latest available reading." : "Live data unavailable.";
    el("status").className = "warn";
    el("status").hidden = false;
  } finally {
    fetching = false;
  }
}

const series = ["shared", "files", "local"];
const shortDate = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", month: "numeric", day: "numeric" });
const storageAge = 20 * 60;
let disk = null;
let days = 7;

function storageStatus(data, now) {
  if (!data) return "Unavailable";
  return `Latest ${readableTime(data.t, now)} ET${now - data.t > storageAge ? " (stale)" : ""}`;
}

// values[i] is [free, total]: Della's shared disk (space, files), then della-tridao's own disks, which older
// snapshots lack.
const diskNames = ["Shared disk space", "Shared disk files", "della-tridao /scratch", "della-tridao /tmp",
  "della-tridao /", "della-tridao /var"];
const WARN_USED = 90, FULL_USED = 97, WARN_DAYS = 14, FULL_DAYS = 7;
const tib = bytes => bytes / 2 ** 40;
const size = bytes => bytes >= 2 ** 40 ? `${tib(bytes).toFixed(1)} TiB` : `${Math.floor(bytes / 2 ** 30).toLocaleString("en-US")} GiB`;
const count = n => `${(n / 1e6).toFixed(1)} M`;
const signed = (v, text) => v == null ? "–" : (v > 0 ? "+" : v < 0 ? "−" : "") + text(Math.abs(v));
const span = d => d < 1.5 ? "1 day" : d < 14 ? `${Math.round(d)} days` : `${Math.round(d / 7)} weeks`;

function checkPair([free, total]) {
  if (!Number.isSafeInteger(free) || !Number.isSafeInteger(total) || total <= 0 || free < 0 || free > total) throw new Error();
  return 100 * (total - free) / total;
}

// Percentage points per day for the shared disk's space (1) or files (2): the median of the last 7 days' daily
// changes, so that one large cleanup does not hide the growth on the other days. Days without a reading near both
// ends are skipped, each change is divided by the time between its two readings, and fewer than 3 days give no pace.
function dailyPace(data, column) {
  const rows = (data.history || []).filter(r => r[column] != null);
  const at = t => rows.findLast(r => r[0] <= t && r[0] > t - 6 * HOUR);
  const changes = [];
  for (let k = 0; k < 7; k++) {
    const last = at(data.t - k * 86400), first = at(data.t - (k + 1) * 86400);
    if (last && first) changes.push((last[column] - first[column]) / ((last[0] - first[0]) / 86400));
  }
  if (changes.length < 3) return null;
  changes.sort((a, b) => a - b);
  const mid = changes.length >> 1;
  return changes.length % 2 ? changes[mid] : (changes[mid - 1] + changes[mid]) / 2;
}

function disks(data) {
  if (!Array.isArray(data.values) || ![3, 6].includes(data.values.length)) throw new Error();
  return data.values.map((pair, i) => {
    const used = checkPair(pair);
    const rate = i < 2 ? dailyPace(data, i + 1) : null;
    // Rounded to a tenth of a day so that floating error at exactly 7 or 14 days does not flip the level.
    const days = pair[0] === 0 ? 0 : rate > 0 ? Math.round(10 * (100 - used) / rate) / 10 : null;
    const level = used >= FULL_USED || days != null && days <= FULL_DAYS ? "full"
      : used >= WARN_USED || days != null && days <= WARN_DAYS ? "warn" : "";
    return {name: diskNames[i], free: pair[0], total: pair[1], used, days, level};
  });
}

const eta = d => d.free === 0 ? "full now" : d.days < 1 ? "full in under a day" : `full in about ${span(d.days)}`;
const limit = d => d === 1 ? "file count" : "space";
const local = d => d.name.replace("della-tridao ", "");
const pct = d => `${Math.floor(d.used)}%`;

// The warnings, each said once: the shared disk's nearest deadline, then each della-tridao disk past 90%.
function storageAlerts(list) {
  const shared = list.slice(0, 2).map((d, i) => ({...d, i})).filter(d => d.level)
    .sort((a, b) => (b.free === 0) - (a.free === 0) || (a.days ?? 1e9) - (b.days ?? 1e9) || b.used - a.used);
  const out = [];
  if (shared.length) {
    const d = shared[0];
    out.push(d.days != null && d.days <= 30 ? `Shared disk ${eta(d)} (${limit(d.i)})` : `Shared disk ${limit(d.i)} at ${pct(d)}`);
  }
  for (const d of list.slice(2).filter(d => d.level)) out.push(d.free === 0 ? `${d.name} is full` : `${d.name} at ${pct(d)}`);
  return out;
}

function storageBanner(alerts) {
  if (!alerts.length) return "";
  const rest = alerts.slice(1).map(a => ` ${esc(a)}.`).join("");
  const dated = alerts.length === 1 && alerts[0].includes("full in");
  return `<b>${esc(alerts[0])}.</b>${rest} ${dated ? "After that, writes fail" : "When a disk fills, writes to it fail"} for everyone.`;
}

// Three cards: the shared disk's file count and space (what is left, and when it fills at the recent pace), then
// della-tridao's own disks as one card that names any disk past 90%.
function storageCards(list) {
  const total = (v, f) => f(v).replace(".0 ", " ");
  const shared = [[1, count], [0, size]].map(([i, f]) => {
    const d = list[i];
    const note = d.days != null && d.days <= 60 ? `<b>${eta(d)}</b>` : `${d.used.toFixed(1)}% used`;
    return `<article class="tile ${d.level}"><h3>Shared disk · ${limit(i)}</h3>
      <strong>${f(d.free)} <small>left of ${total(d.total, f)}</small></strong>
      <span class="storage-track"><i style="width:${d.used}%"></i></span><p class="storage-meta">${note}</p></article>`;
  }).join("");
  const own = list.slice(2);
  if (!own.length) return shared;
  const bad = own.filter(d => d.level);
  const fullest = own.reduce((a, b) => b.used > a.used ? b : a);
  return shared + `<article class="tile ${bad.length ? "full" : "good"}"><h3>della-tridao local disks</h3>
    <strong>${bad.length ? bad.map(d => `${esc(local(d))} ${pct(d)}`).join(", ") : "OK"}</strong>
    <span class="storage-track"><i style="width:${fullest.used}%"></i></span>
    <p class="storage-meta">${bad.length ? "past 90% used" : `fullest: ${esc(local(fullest))} at ${pct(fullest)}`}</p></article>`;
}

// Shared-disk files and space charged to each account, from the cluster's quota metrics, by file count, each with its
// 7-day change in its own column so the totals line up. Accounts under 1 M files whose change is under 10k files and
// 1 GiB are folded away; one with no 7-day baseline shows "–" and stays listed.
function storageUsers(users) {
  if (!users || !Array.isArray(users.rows) || !users.rows.length) return "";
  const rows = users.rows.map(([user, bytes, files, week, filesWeek]) => {
    if (!Number.isSafeInteger(bytes) || !Number.isSafeInteger(files)) throw new Error();
    return {user, bytes, files, week, filesWeek: filesWeek ?? null};
  }).sort((a, b) => b.files - a.files || b.bytes - a.bytes);
  const shown = r => r.files >= 1e6 || r.filesWeek == null || r.week == null || Math.abs(r.filesWeek) >= 10000
    || Math.abs(r.week) >= 2 ** 30;
  const delta = (v, text) => `<td class="num delta${v > 0 ? " up" : ""}">${v === 0 ? "0" : signed(v, text)}</td>`;
  const gib = v => `${Math.round(v / 2 ** 30).toLocaleString("en-US")} GiB`;
  const body = rows.filter(shown).map(r => `<tr><td><b>${esc(r.user)}</b></td><td class="num">${count(r.files)}</td>
      ${delta(r.filesWeek, v => `${(v / 1e6).toFixed(2)} M`)}<td class="num">${size(r.bytes)}</td>${delta(r.week, gib)}</tr>`).join("");
  const hidden = rows.filter(r => !shown(r));
  const more = hidden.length ? `<details class="storage-more"><summary>${hidden.length} more account${hidden.length > 1 ? "s" : ""}
    under 1 M files</summary>${hidden.map(r => `${esc(r.user)} ${count(r.files)}, ${size(r.bytes)}`).join(" · ")}</details>` : "";
  return `<h3 id="h-storage-users">Shared disk by user</h3><div class="table-scroll"><table aria-labelledby="h-storage-users">
    <thead><tr><th>User</th><th>Files</th><th class="delta">7 days</th><th>Space</th><th class="delta">7 days</th></tr></thead>
    <tbody>${body}</tbody></table></div>${more}`;
}

function storagePaths(rows, x, y) {
  return series.map((color, i) => {
    let last = 0;
    const path = rows.map(r => {
      if (r[i+1] == null) return "";
      const move = !last || Math.floor(r[0] / HOUR) !== Math.floor(last / HOUR) + 1;
      last = r[0];
      return (move ? "M" : "L") + x(r[0]).toFixed(2) + " " + y(r[i+1]).toFixed(2);
    }).join("");
    return `<path fill="none" stroke="var(--${color})" stroke-width="2" d="${path}"/>`;
  }).join("");
}

function drawStorage() {
  const svg = el("storage-chart");
  if (!disk || !el("storage-trend").open || !svg.clientWidth) return;
  const w = svg.clientWidth, end = disk.t, start = end - days * 24 * HOUR;
  const rows = disk.history.filter(r => r[0] >= start);
  const x = t => 41 + (w - 52) * (t - start) / (end - start);
  const min = rows.reduce((m, r) => Math.min(m, r[1], r[2], r[3] ?? 100), 90);
  const low = Math.floor(min / 10) * 10;
  const y = v => 14 + 165 * (100 - v) / (100 - low);
  const ticks = w < 520 ? 3 : 6;
  let markup = "";
  for (let i = 0; i <= 4; i++) {
    const v = low + i * (100 - low) / 4;
    markup += `<path d="M40 ${y(v)}H${w-10}" stroke="var(--line)"/><text y="${y(v)+4}">${v}%</text>`;
  }
  for (let i = 0; i <= ticks; i++) {
    const t = start + (end - start) * i / ticks;
    markup += `<text x="${x(t)}" y="203" text-anchor="${i === ticks ? "end" : i ? "middle" : "start"}">${fmt(shortDate, t)}</text>`;
  }
  svg.innerHTML = markup + storagePaths(rows, x, y) + '<g id="storage-cursor"></g>';
  let idx;
  function inspect(index) {
    idx = Math.max(0, Math.min(rows.length - 1, index));
    const r = rows[idx], cx = x(r[0]);
    el("storage-cursor").innerHTML = `<path d="M${cx} 10V182" stroke="var(--muted)" stroke-dasharray="3 3"/>` +
      series.map((c, i) => r[i+1] == null ? "" : `<circle cx="${cx}" cy="${y(r[i+1])}" r="4" fill="var(--${c})"/>`).join("");
    el("storage-point").innerHTML = `<span>${fmt(day, r[0])} ${fmt(clock, r[0])} ET</span>` +
      series.map((c, i) => `<span style="color:var(--${c})">${["Shared space", "Shared files", "/scratch"][i]} ${r[i+1] == null ? "–" : r[i+1].toFixed(1) + "%"}</span>`).join("");
  }
  svg.onpointermove = svg.onpointerdown = e => {
    const px = e.clientX - svg.getBoundingClientRect().left;
    let lo = 0, hi = rows.length - 1;
    while (lo < hi) {
      const m = (lo + hi) >> 1;
      if (x(rows[m][0]) < px) lo = m + 1;
      else hi = m;
    }
    inspect(lo && px - x(rows[lo-1][0]) < x(rows[lo][0]) - px ? lo - 1 : lo);
  };
  svg.onkeydown = e => {
    if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      e.preventDefault();
      inspect(idx + (e.key === "ArrowLeft" ? -1 : 1));
    }
  };
  inspect(rows.length - 1);
}

async function pollStorage() {
  try {
    const response = await fetch("./storage.json", {cache: "no-store", credentials: "omit", signal: AbortSignal.timeout(10000)});
    if (!response.ok) throw new Error();
    const next = await response.json();
    if (Number.isSafeInteger(next.t) && next.t > (disk?.t ?? 0) && next.t <= Date.now() / 1000 + 30) {
      const list = disks(next), alerts = storageAlerts(list);
      el("storage").innerHTML = storageCards(list);
      el("storage").hidden = false;
      el("storage-alert").innerHTML = storageBanner(alerts);
      el("storage-alert").hidden = el("disk-alert").hidden = !alerts.length;
      el("disk-alert").innerHTML = alerts.length ? `${alerts.map(esc).join(". ")}. <a href="#storage-section">Storage</a>` : "";
      el("storage-users").innerHTML = storageUsers(next.users);
      el("storage-users").hidden = !next.users?.rows?.length;
      disk = next;
      el("storage-trend").hidden = !next.history?.length;
      drawStorage();
    }
  } catch { /* Keep the last reading and its timestamp even when the snapshot is offline. */ }
  storageStamp();
}

function storageStamp() {
  const now = Date.now() / 1000;
  const stamp = el("storage-stamp"), text = storageStatus(disk, now);
  if (stamp.textContent !== text) {
    stamp.textContent = text;
    stamp.className = !disk || now - disk.t > storageAge ? "stale" : "";
  }
}

el("storage-trend").ontoggle = drawStorage;
el("storage-ranges").onclick = e => {
  if (!e.target.dataset.days) return;
  days = Number(e.target.dataset.days);
  for (const b of e.currentTarget.children) b.setAttribute("aria-pressed", String(b === e.target));
  drawStorage();
};
if (typeof ResizeObserver !== "undefined") new ResizeObserver(drawStorage).observe(el("storage-chart"));
pollStorage();
setInterval(pollStorage, 120000);
setInterval(storageStamp, 1000);

poll();
if (!snapshot) setInterval(poll, POLL);
setInterval(stamp, 1000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
