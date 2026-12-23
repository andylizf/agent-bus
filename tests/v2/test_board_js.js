"use strict";
// The public page's renderer (tools/board.js) on fake readings: node --test tests/v2/test_board_js.js

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../tools/board.js"), "utf8");
const T = 1795663200, H = 3600, TOTAL = 275456;

test("storage renders aggregate totals, preserves gaps and ages independently of GPU data", () => {
  const elements = new Map();
  const document = { querySelector: () => ({ content: "./snapshot.json" }), addEventListener() {},
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, {});
      return elements.get(id);
    } };
  const context = { document, fetch: () => new Promise(() => {}), setInterval() {}, AbortSignal };
  vm.runInNewContext(source, context);
  // One reading a day, oldest first, for the shared disk's file count.
  const daily = files => files.map((v, i) => [T - (files.length - 1 - i) * 86400, 50, v, 10]);
  // Shared files grew 10 points in 7 days from 80% to 90%: 10 points left at ~1.43 points/day is 7 days.
  const week = (from, to) => daily(Array.from({length: 8}, (_, i) => from + (to - from) * i / 7));
  const history = week(80, 90);
  const list = context.disks({t: T, history, values: [[2 ** 40, 2 ** 41], [1000, 10000], [0, 2 ** 30],
    [2 ** 30, 2 ** 31], [2 ** 34, 2 ** 35], [2 ** 30, 2 ** 31]]});
  assert.deepEqual(list.map(d => d.level), ["", "full", "full", "", "", ""]);
  assert.equal(Math.round(list[1].days), 7);
  const alerts = context.storageAlerts(list);
  assert.deepEqual(Array.from(alerts), ["Shared disk full in about 7 days (file count)", "della-tridao /scratch is full"]);
  assert.equal(context.storageBanner(alerts), "<b>Shared disk full in about 7 days (file count).</b> della-tridao /scratch " +
    "is full. When a disk fills, writes to it fail for everyone.");
  assert.equal(context.storageBanner(alerts.slice(0, 1)), "<b>Shared disk full in about 7 days (file count).</b> After " +
    "that, writes fail for everyone.");
  assert.equal(context.storageBanner(["Shared disk file count at 91%"]), "<b>Shared disk file count at 91%.</b> When a " +
    "disk fills, writes to it fail for everyone.");
  assert.equal(context.storageBanner([]), "");
  // A cleanup of 6 points on one day leaves the pace of the other days: 1 point a day, 8 points left.
  const files = (h, free = 800) => context.disks({t: T, history: h, values: [[1, 2], [free, 10000], [1, 2]]})[1];
  assert.equal(files(daily([92, 93, 94, 95, 96, 90, 91, 92])).days, 8);
  // Readings up to 6 hours early are scaled by the time between them: 0.96 points a day, 13 days left, still warned.
  const uneven = files([[72, 84.64], [50, 85.52], [28, 86.4], [0, 87.52]].map(([h, v]) => [T - h * H, 50, v, 10]), 1248);
  assert.equal(uneven.days, 13);
  assert.equal(uneven.level, "warn");
  // A limit already reached is named before one that is hours away, and without a deadline the fuller one is named.
  const both = (space, count, h) => context.storageAlerts(context.disks({t: T, history: h,
    values: [[space, 10000], [count, 10000], [1, 2]]}))[0];
  const rising = [3, 2, 1, 0].map(k => [T - k * 86400, 99.96 - k, 100 - k, 10]);
  assert.equal(both(4, 0, rising), "Shared disk full now (file count)");
  assert.equal(both(4, 100, rising), "Shared disk full in under a day (space)");
  assert.equal(both(1000, 100, []), "Shared disk file count at 99%");
  // Shrinking on most days projects nothing; neither do two days of history or a gap that leaves fewer than three.
  assert.equal(files(daily([97, 96, 95, 94, 93, 92, 91, 92])).days, null);
  assert.equal(files(daily([90, 91, 92])).days, null);
  assert.equal(files(daily([85, 86, 87, 88, 89, 90, 91, 92]).filter((_, i) => i < 2 || i > 5)).days, null);
  const html = context.storageCards(list);
  // File count first, then space, then della-tridao's own disks naming the one past 90%.
  assert.match(html, /Shared disk · file count[\s\S]*Shared disk · space[\s\S]*della-tridao local disks/);
  assert.match(html, /0.0 M <small>left of 0 M<\/small>[\s\S]*<b>full in about 7 days<\/b>/);
  assert.match(html, /1.0 TiB <small>left of 2 TiB<\/small>[\s\S]*50.0% used/);
  assert.match(html, /tile full"><h3>della-tridao local disks<\/h3>\s+<strong>\/scratch 100%<\/strong>/);
  const calm = context.storageCards(context.disks({t: T, values: [[1, 2], [1, 2], [1, 2], [1, 4], [2, 10], [1, 2]]}));
  assert.match(calm, /tile good"><h3>della-tridao local disks<\/h3>\s+<strong>OK<\/strong>[\s\S]*fullest: \/ at 80%/);
  // A full disk says so instead of projecting a day.
  const full = context.disks({t: T, history: daily([62, 67, 72, 77]),
    values: [[0, 2 ** 40], [23, 100], [1, 2]]});
  assert.equal(context.storageAlerts(full)[0], "Shared disk full now (space)");
  assert.match(context.storageCards(full), /<b>full now<\/b>/);
  // 84.7% to 89.8% over exactly 7 days leaves 14.0 days: a warning despite floating error.
  const edge = context.disks({t: T, history: week(84.7, 89.8), values: [[1, 2], [10200000, 100000000], [1, 2]]});
  assert.equal(edge[1].level, "warn");
  // An older snapshot has only three disks and no history: nothing is projected and no local line beyond /scratch.
  const old = context.disks({t: T, values: [[1, 2], [1, 2], [1, 2]]});
  assert.equal(old.length, 3);
  assert.equal(old[0].days, null);
  assert.throws(() => context.disks({t: T, values: [[1, 0], [1, 1], [0, 1]]}));
  assert.throws(() => context.disks({t: T, values: [[1, 2], [1, 2]]}));
  assert.match(context.storageStatus(null, T), /Unavailable/);
  assert.equal(context.storageUsers(undefined), "");
  assert.equal(context.storageUsers({t: T, rows: []}), "");
  const users = context.storageUsers({t: T, rows: [["ab<1", 2 ** 39, 1500000, -3 * 2 ** 30, 0],
    ["cd2", 2 ** 41, 5e7, null, 900000], ["ef3", 2 ** 30, 7, 0, 9999], ["gh4", 2 ** 31, 9, 2 ** 31],
    ["ij5", 2 ** 30, 1, null, null], ["kl6", 2 ** 30, 8, 0, 0]]});
  // By file count; a total and its 7-day change sit in separate columns.
  assert.match(users, /<b>cd2<\/b>[\s\S]*<b>ab&lt;1<\/b>[\s\S]*<b>gh4<\/b>[\s\S]*<b>ij5<\/b>/);
  assert.match(users, /<b>cd2<\/b><\/td><td class="num">50.0 M<\/td>\s+<td class="num delta up">\+0.90 M<\/td><td class="num">2.0 TiB<\/td><td class="num delta">–<\/td>/);
  assert.match(users, /<b>ab&lt;1<\/b><\/td><td class="num">1.5 M<\/td>\s+<td class="num delta">0<\/td><td class="num">512 GiB<\/td><td class="num delta">−3 GiB<\/td>/);
  assert.match(users, /<b>ij5<\/b><\/td><td class="num">0.0 M<\/td>\s+<td class="num delta">–<\/td>/);
  // Small accounts with little change are folded into a closed list.
  assert.doesNotMatch(users, /<b>(ef3|kl6)<\/b>/);
  assert.match(users, /<summary>2 more accounts\s+under 1 M files<\/summary>(kl6|ef3) 0.0 M, 1 GiB · (ef3|kl6) 0.0 M, 1 GiB<\/details>/);
  assert.throws(() => context.storageUsers({t: T, rows: [["ab", 1.5, 0, null]]}));
  assert.doesNotMatch(context.storageStatus({t: T}, T + 900), /stale/);
  assert.match(context.storageStatus({t: T}, T + 1201), /stale/);
  const paths = context.storagePaths([[T, 10, 20, null], [T + H, 11, 21, 33], [T + 4*H, 14, 24, 34]],
    t => (t - T) / H, v => v);
  assert.match(paths, /M0.00 10.00L1.00 11.00M4.00 14.00/);
  assert.match(paths, /local\)"[^>]*d="M1.00 33.00M4.00 34.00"/);
  const gap = context.storagePaths([[10*H + 3000, 1, 2, 3], [12*H, 4, 5, 6]], t => t/H, v => v);
  assert.match(gap, /M10.83 1.00M12.00 4.00/);
});

function render(data) {
  const elements = new Map();
  const document = {
    querySelector: () => ({ content: "./snapshot.json" }),
    getElementById: id => {
      if (!elements.has(id)) elements.set(id, {});
      return elements.get(id);
    },
    addEventListener: () => {},
  };
  const context = { document, data, fetch: () => new Promise(() => {}), setInterval: () => {}, AbortSignal };
  vm.runInNewContext(source + "\nrender(data);", context);
  const html = elements.get("tiles").innerHTML;
  const tiles = {};
  for (const m of html.matchAll(/<article class="tile[^"]*" aria-label="GPU (\d+),[\s\S]*?<\/article>/g)) tiles[m[1]] = m[0];
  return { tiles, summary: elements.get("summary").innerHTML, calendar: elements.get("calendar").innerHTML,
    weekly: elements.get("week-section").innerHTML, bookings: elements.get("bookings").innerHTML };
}

const gpu = (id, mem_mb, util, users) => ({ gpu: id, mem_mb, util, total_mb: TOTAL, users, available: true });
const reading = () => ({
  t: T,
  bookings: [{ user: "alice", gpus: [0], start: T - H, end: T + 3 * H, state: "standing", objection_close: null }],
  entries: [{ user: "alice", gpus: [0], started: T - H, until: T + 3 * H, kind: "scheduled" },
            { user: "bob", gpus: [1], started: T - H, until: T + 8 * H, kind: "backfill" }],
  gpus: [gpu(0, 120000, 98, { alice: 119900 }), gpu(1, 80000, 90, { bob: 79900 }),
         gpu(2, 140000, 1, { carol: 139800 }), gpu(3, 0, 0, {})],
});

test("telemetry keeps unattributed GPUs out of the free count", () => {
  const data = reading();
  data.entries = [{ user: "alice", gpus: [1, 2], kind: "backfill" }];
  data.gpus = [[154624, 0], [0, 1], [0, 0], [2048, null]].map(([mem_mb, util], id) => gpu(id, mem_mb, util, {}));
  const { tiles, summary } = render(data);
  assert.match(tiles[0], /aria-label="GPU 0, In use, owner unknown"/);
  assert.match(tiles[1], /aria-label="GPU 1, In use, owner unknown"/);
  assert.match(tiles[2], /aria-label="GPU 2, Claimed"/);
  assert.match(tiles[3], /aria-label="GPU 3, Free"/);
  assert.match(summary, /<b>1<\/b> of 4 free/);
});

test("the board shows expired stopping entries on empty GPUs", () => {
  const data = reading();
  data.stalled_releases = [{ user: "alice", gpus: [3], seconds: 901 }];
  assert.match(render(data).summary, /alice stopping for 15 min with empty GPUs\s+3/);
});

test("a scheduled tile names its owner and window", () => {
  const t = render(reading()).tiles[0];
  assert.match(t, /class="tile busy has-scheduled"/);
  assert.match(t, /<li class="who scheduled">/);
  assert.match(t, /class="task scheduled"><div class="task-meta"><span class="dot"[^>]*><\/span><b>alice<\/b>/);
  assert.match(t, /<span class="until">\d\d:\d\d–[^<]*\d\d:\d\d<\/span>/);
});

test("a backfill tile is muted and names its owner", () => {
  const t = render(reading()).tiles[1];
  assert.match(t, /class="tile busy backfill-only"/);
  assert.match(t, /<li class="who backfill">/);
  assert.match(t, /class="seg backfill"/);
  const task = t.slice(t.indexOf('class="task backfill"'));
  assert.match(task, /<b>bob<\/b>/);
  assert.match(task, /<span class="tag backfill">Backfill<\/span>/);
  assert.match(task, /until /);
});

test("GPU use with no board entry is a warning", () => {
  const { tiles, summary, calendar } = render(reading());
  assert.match(tiles[2], /class="tile offboard"/);
  assert.match(tiles[2], /<span class="state-pill offboard">Not on board<\/span>/);
  assert.match(tiles[2], /<li class="who off">/);
  assert.match(tiles[2], /<span class="flag">Not on board<\/span>/);
  assert.match(summary, /class="chip alert offboard"><b>1<\/b> GPU not on board/);
  assert.match(summary, /<b>1<\/b> of 4 free/);
  assert.match(calendar, /class="blk unreg /);
});

test("a GPU in use with no owner is never Free", () => {
  const data = reading();
  data.gpus[1] = gpu(1, 150000, 100, { "Unknown user": 149900 });
  data.entries = data.entries.filter(entry => entry.user !== "bob");
  data.gpus[3] = gpu(3, 154624, 1, {});  // memory and utilization, no process listed
  const { tiles, summary, calendar } = render(data);
  for (const id of [1, 3]) {
    assert.match(tiles[id], new RegExp(`aria-label="GPU ${id}, In use, owner unknown"`));
    assert.match(tiles[id], /class="tile unattributed/);
    assert.match(tiles[id], /<span class="flag">Owner unknown<\/span>/);
    assert.doesNotMatch(tiles[id], /Free/);
  }
  assert.match(tiles[3], /class="seg unknown"/);
  assert.match(summary, /class="chip alert unattributed"><b>2<\/b> GPUs in use, owner unknown/);
  assert.match(summary, /<b>0<\/b> of 4 free/);
  assert.match(calendar, /class="blk unreg unknown/);
});

test("exited processes keep a GPU busy while live unknown owners still warn", () => {
  const data = reading();
  data.entries = [];
  data.bookings = [];
  const exited = { count: 1, mem_mb: 12 };
  data.gpus = [{ ...gpu(0, 0, 0, {}), exited }, { ...gpu(1, 0, 0, { "Unknown user": 20 }), exited }];
  const { tiles, summary } = render(data);
  assert.match(tiles[0], /In use · process exited/);
  assert.match(tiles[0], /Exited process/);
  assert.doesNotMatch(tiles[0], /Owner unknown/);
  assert.match(tiles[1], /Owner unknown/);
  assert.match(summary, /<b>0<\/b> of 2 free/);
});

test("mixed known and unknown use keeps the known user on board", () => {
  const data = reading();
  data.gpus[1].users["Unknown user"] = 4800;
  const { tiles } = render(data);
  assert.match(tiles[1], /aria-label="GPU 1, In use, some owners unknown"/);
  assert.match(tiles[1], /<li class="who backfill">/);
  assert.match(tiles[1], /<span class="flag">Owner unknown<\/span>/);
  assert.doesNotMatch(tiles[1], /Not on board/);
});

test("reconciliation holds outlive the estimated end", () => {
  const data = reading();
  data.gpus[1] = gpu(1, 0, 0, {});
  const hold = { ...data.entries[1], state: "needs-reconcile", until: T - H / 2 };
  data.entries = [hold, { ...hold, until: T + H }];
  const { tiles, calendar } = render(data);
  assert.match(tiles[1], /aria-label="GPU 1, Claimed"/);
  assert.match(tiles[1], /<b>bob<\/b>/);
  assert.equal(tiles[1].match(/Held for reconciliation/g).length, 1);
  assert.match(tiles[1], /2 entries/);
  assert.doesNotMatch(tiles[1], /until /);
  assert.doesNotMatch(calendar, /class="blk backfill/);

  data.gpus[1] = gpu(1, 80000, 90, { bob: 79900 });
  const occupied = render(data);
  assert.match(occupied.tiles[1], /aria-label="GPU 1, Run attribution unresolved"/);
  assert.match(occupied.tiles[1], /<span class="flag">Run attribution unresolved<\/span>/);
  assert.doesNotMatch(occupied.tiles[1], /Not on board/);
  assert.match(occupied.calendar, /bob · Run attribution unresolved/);
  assert.match(occupied.summary, /<b>1<\/b> of 4 free/);

  Object.assign(data.gpus[1], { source: "nvidia-smi", unattributed: true, mem_mb: 83000 });
  const unattributed = render(data).tiles[1];
  assert.match(unattributed, /aria-label="GPU 1, In use, owner unknown"/);
  assert.match(unattributed, /Held for reconciliation/);
  assert.match(unattributed, /<span class="flag">Run attribution unresolved<\/span>/);
  data.gpus[1].unattributed = false;

  data.entries.push({ ...hold, state: "running" });
  const active = render(data).tiles[1];
  assert.match(active, /aria-label="GPU 1, In use"/);
  assert.doesNotMatch(active, /Run attribution unresolved/);
});

test("weekly metrics, availability, and both display fixes use the feed projection", () => {
  const data = reading();
  data.free_now = 1;
  data.next_four = T + 3 * H;
  data.gpus[2].old_board = ["carol"];
  data.gpus[3].display_context = true;
  data.gpus[0].standing = [T - H, T + 3 * H, "alice"];
  data.gpus[1].pending = [T + H, T + 3 * H, "bob"];
  data.bookings.push({ user: "bob", start: T - H, end: T - 1800, gpus: [3], state: "released" });
  data.metrics = {
    observed_gpu_h: 10, occupied_pct: 50, util_pct: 20, held_zero_gpu_h: 2,
    heatmap: Array.from({ length: 7 }, () => [null, 50, ...Array(22).fill(0)]),
    busy_count: 1, busy_hours: 0.5, busy_periods: [[T - H, T - 1800]],
    accounts: { alice: { gpu_h: 5, util_gpu_h: 2, zero_gpu_h: 2, registered_pct: 80, old_pct: 10 } },
    bookings: { alice: { booked_gpu_h: 2, owner_present_pct: 75, remaining_gpu_h: 94 } },
    budget_gpu_h: 96,
  };
  const result = render(data);
  assert.match(result.summary, /Next 4-GPU window <b>[^<]*\d\d:\d\d ET<\/b>/);
  assert.match(result.tiles[2], /aria-label="GPU 2, On old board"/);
  assert.match(result.tiles[3], /aria-label="GPU 3, Free"/);
  assert.match(result.tiles[3], /display context/);
  assert.match(result.tiles[0], /Standing booking/);
  assert.match(result.tiles[1], /Pending booking/);
  assert.doesNotMatch(result.summary, /not on board/);
  assert.match(result.weekly, /Past 7 days/);
  assert.match(result.weekly, /aria-label="50%"/);
  assert.match(result.weekly, /Registered share/);
  assert.match(result.weekly, /96 GPU-h budget remaining/);
  assert.match(result.weekly, /<td>75%<\/td><td>94<\/td>/);
  assert.match(result.bookings, /Released/);
});
