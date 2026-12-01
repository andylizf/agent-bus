"use strict";
// The public page's renderer (tools/board.js) on fake readings: node --test tests/v2/test_board_js.js

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../tools/board.js"), "utf8");
const T = 1795663200, H = 3600, TOTAL = 275456;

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
  return { tiles, summary: elements.get("summary").innerHTML, calendar: elements.get("calendar").innerHTML };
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
