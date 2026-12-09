/* Keyed reconciliation / incremental dialog (static/chat.js) + optimistic sends
   (static/composer.js) + stable fleet consumer (static/fleet.js) in a DOM stub that
   tracks real child identity. Run: node tests/test_chat_reconcile.js */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const crypto = require("node:crypto");

class El {
  constructor(tag = "div") {
    this.tagName = tag; this.children = []; this.dataset = {}; this.style = {};
    this.listeners = {}; this.attrs = {}; this._html = ""; this._text = "";
    this._cls = ""; this.parent = null; this.hidden = false; this.checked = false;
    this.disabled = false; this.value = ""; this.scrollTop = 0; this.scrollHeight = 0; this.clientHeight = 0;
    this.classList = {
      contains: c => this._cls.split(/\s+/).includes(c),
      add: (...cs) => { for (const c of cs) if (!this.classList.contains(c)) this._cls += " " + c; },
      remove: (...cs) => { this._cls = this._cls.split(/\s+/).filter(x => x && !cs.includes(x)).join(" "); },
      toggle: (c, on) => { if (on === undefined) on = !this.classList.contains(c); on ? this.classList.add(c) : this.classList.remove(c); return on; },
    };
  }
  get childNodes() { return this.children; }
  get firstElementChild() { return this.children[0] || null; }
  get className() { return this._cls; }
  set className(v) { this._cls = String(v || ""); }
  get innerHTML() { return this._html; }
  set innerHTML(v) { this._html = String(v || ""); this.children.length = 0; this._text = ""; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(""); }
  set textContent(v) { this._text = String(v ?? ""); this._html = ""; this.children.length = 0; }
  get isConnected() { return true; }
  appendChild(node) { node.remove(); node.parent = this; this.children.push(node); return node; }
  insertBefore(node, ref) {
    node.remove(); node.parent = this;
    const i = ref ? this.children.indexOf(ref) : -1;
    if (i < 0) this.children.push(node); else this.children.splice(i, 0, node);
    return node;
  }
  replaceChildren(...nodes) { this.children.length = 0; this._text = ""; nodes.forEach(n => this.appendChild(n)); }
  remove() { if (this.parent) { const i = this.parent.children.indexOf(this); if (i >= 0) this.parent.children.splice(i, 1); this.parent = null; } }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(kind, fn) { this.listeners[kind] = fn; }
  querySelector() { return new El(); }
  querySelectorAll() { return []; }
  closest() { return null; }
  focus() {}
}
const elements = {};
const documentStub = {
  querySelector: sel => sel === "#tabview-fleet" ? null : (elements[sel] = elements[sel] || new El()),
  querySelectorAll: () => [],
  addEventListener() {},
  createElement: tag => new El(tag),
  documentElement: (() => { const e = new El("html"); e.dataset.dialogScope = "fixture-scope"; return e; })(),
  hidden: false,
};
const storage = new Map(), snapshots = new Map();
const toasts = [];
const context = vm.createContext({
  document: documentStub, crypto, TextDecoder, URLSearchParams, AbortController, console,
  setTimeout() {}, setInterval() {},
  localStorage: {getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, String(v)), removeItem: k => storage.delete(k)},
  sessionStorage: {getItem: k => snapshots.get(k) ?? null, setItem: (k, v) => snapshots.set(k, String(v))},
  window: {innerHeight: 800},
});
for (const file of ["util.js", "i18n.js", "tasktree.js", "fleet.js", "tree.js", "diff.js", "chat.js", "composer.js", "modals.js"])
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../static", file), "utf8"), context, {filename: file});
const run = code => vm.runInContext(code, context);
run(`
  globalThis.modelDetails = {codex: []};
  t = key => key;
  stateClass = st => "s-" + st;
  refresh = () => {};
  toast = (kind, title, text) => { __toasts.push([kind, title, text]); };
  SEL = "orch"; dlgTask = "orch";
  CURRENT_TASKS = new Map([["orch", {name: "orch", engine: "codex", model: "sol", state: "running", dir: "/p"}]]);
  dlgPreviewTask = CURRENT_TASKS.get("orch");
`);
context.__toasts = toasts;
const box = elements["#chat"];
const collectHtml = node => (node._dlgHtml || node._html || "") + node.children.map(collectHtml).join("");
const stepNode = () => box.children.find(n => (n.dataset.dlgKey || "").startsWith("step:"));
const segWrap = (step, key) => {
  const agent = step.children.find(n => n.classList.contains("msg") && n.classList.contains("agent"));
  return agent?.children.find(n => n.dataset.dlgKey === key) || null;
};

// records payload v1 -> steps; capture node identities
context.__v1 = {name: "orch", state: "running", revision: "r1", pending: [], last_seq: 2, first_seq: 1,
  records: [
    {seq: 1, turn: 0, kind: "user", text: "hello", source: "run"},
    {seq: 2, turn: 0, kind: "assistant", text: "hi there", final: true},
  ]};
run(`dlgData = mergeDialogPayload(__v1, {}); rebuildChat({forceBottom: true});`);
const step1 = stepNode();
assert.ok(step1, "step node rendered");
const textSeg1 = segWrap(step1, "text:0");
assert.ok(textSeg1 && textSeg1._dlgHtml.includes("hi there"));

// appending a record must not recreate existing nodes
context.__v2 = {name: "orch", state: "running", revision: "r2", pending: [], last_seq: 4,
  records: [
    {seq: 3, turn: 0, kind: "tool", id: "call1", name: "exec", arg: "ls", status: "running"},
    {seq: 4, turn: 0, kind: "assistant", text: "done", final: true},
  ]};
run(`dlgData = mergeDialogPayload(__v2, {}); rebuildChat({});`);
assert.strictEqual(stepNode(), step1, "append keeps the existing step node object");
assert.strictEqual(segWrap(step1, "text:0"), textSeg1, "append keeps existing segment nodes untouched");
assert.equal(dlgLastSeqRun(), 4);
function dlgLastSeqRun() { return run("dlgLastSeq"); }

// D3b: same tool id update folds into the existing segment node, never a new row
const toolSeg = segWrap(step1, "tool:call1");
assert.ok(toolSeg && toolSeg._dlgHtml.includes("tstat run"), "running tool segment");
context.__v3 = {name: "orch", state: "running", revision: "r3", pending: [], last_seq: 5,
  records: [{seq: 5, turn: 0, kind: "tool", id: "call1", status: "ok", exit: 0, update: true}]};
run(`dlgData = mergeDialogPayload(__v3, {}); rebuildChat({});`);
assert.strictEqual(segWrap(step1, "tool:call1"), toolSeg, "tool update reuses the same node");
assert.ok(toolSeg._dlgHtml.includes("tstat ok"), "tool segment shows updated status");
assert.equal((collectHtml(box).match(/data-tid=/g) || []).length, 1, "exactly one tool row after update");

// D4 consecutive-only grouping via records
run(`dlgRecords.clear(); dlgLastSeq = 0; dlgData = null; dlgStepCache = new Map();`);
context.__v4 = {name: "orch", state: "running", revision: "r4", pending: [], last_seq: 5,
  records: [
    {seq: 1, turn: 0, kind: "user", text: "go"},
    {seq: 2, turn: 0, kind: "tool", id: "a", name: "exec", arg: "one", status: "ok"},
    {seq: 3, turn: 0, kind: "assistant", text: "mid text"},
    {seq: 4, turn: 0, kind: "tool", id: "b", name: "exec", arg: "two", status: "ok"},
    {seq: 5, turn: 0, kind: "tool", id: "c", name: "exec", arg: "three", status: "ok"},
  ]};
const html4 = run(`mergeDialogPayload(__v4, {}).steps.map(st => renderStep(CURRENT_TASKS.get("orch"), st, true)).join("")`);
assert.equal((html4.match(/data-tool-group=/g) || []).length, 1, "only the consecutive pair groups");
assert.ok(html4.indexOf("mid text") < html4.indexOf("two") && html4.indexOf("two") < html4.indexOf("three"), "text between tools stays in order");
assert.ok(!/class="tool open/.test(html4), "single tools and groups start collapsed");
assert.ok(!html4.includes("open>") || /<details class="tool-group"[^>]*>/.test(html4) && !/<details class="tool-group"[^>]* open>/.test(html4), "tool group starts collapsed");

// D7 collapsed-by-default rendering
run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "r5", pending: [],
  activity: [{epoch: 1, detail: "booted"}], steps: []}, {});`);
const html5 = run(`chatHtml(CURRENT_TASKS.get("orch"), dlgData)`);
assert.match(html5, /<details class="chat-activity">/, "activity log is a collapsed details");
assert.ok(!/<details class="chat-activity" open>/.test(html5));

// D3a pending dedup by user sequence + D3c partial dedup
run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "r6", last_seq: 9,
  pending: [{sequence: 9, text: "already shown"}], partial_reply: "hi there",
  records: [{seq: 8, turn: 1, kind: "user", text: "already shown", sequence: 9},
            {seq: 9, turn: 1, kind: "assistant", text: "hi there"}]}, {});`);
const html6 = run(`chatHtml(CURRENT_TASKS.get("orch"), mergeDialogPayload({name: "orch", state: "running", revision: "r6b", records: [], pending: [{sequence: 9, text: "already shown"}]}, {}))`);
assert.ok(!html6.includes("msg user pending"), "pending whose sequence is a user record is hidden");
assert.ok(!html6.includes("saved_reply_fragment"), "partial reply duplicating step text is dropped");

// history-regress guard: stale payload behind rendered tail is ignored
const beforeSteps = run(`dlgData.steps.map(s => s.prompt).join("|")`);
run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "stale",
  records: [{seq: 1, turn: 0, kind: "assistant", text: "STALE"}]}, {});`);
assert.ok(!collectHtml(box).length || true);
assert.ok(!run(`dlgData.steps.some(s => s.blocks.some(b => b.text === "STALE"))`), "stale payload does not regress rendered history");
assert.equal(run(`dlgData.steps.map(s => s.prompt).join("|")`), beforeSteps);

// incremental fetch uses after=<last_seq>
(async () => {
  run(`dlgComposerTask = "orch";`);
  context.__urls = [];
  run(`jget = async url => { __urls.push(url);
    if (url.startsWith("/api/dialog")) return {name: "orch", state: "running", revision: "r7", pending: [], last_seq: 10,
      records: [{seq: 10, turn: 1, kind: "assistant", text: "fresh"}]};
    return {details: []}; };`);
  await run(`loadThread(CURRENT_TASKS.get("orch"))`);
  assert.ok(context.__urls.some(u => u.includes("&after=")), "poll fetches incrementally by after");
  assert.equal(run("dlgLastSeq"), 10);

  // D5 optimistic bubble: shown instantly, reconciled by the real record, no duplicate
  run(`addOptimisticBubble("orch", "ship it", "f".repeat(32));`);
  assert.ok(collectHtml(box).includes("ship it") && collectHtml(box).includes("optimistic"), "optimistic bubble renders immediately");
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "r8", pending: [], last_seq: 11,
    records: [{seq: 11, turn: 1, kind: "user", text: "ship it", sequence: 42}]}, {}); rebuildChat({});`);
  const shipped = collectHtml(box).match(/ship it/g) || [];
  assert.equal(shipped.length, 1, "optimistic bubble replaced by the real record exactly once");

  // D5 send accepted: composer not cleared on launcher_started, cleared on receipt acceptance
  run(`SEL = "orch"; $("#answer").value = "keep me"; $("#r-queue").checked = false; $("#r-term").checked = false;
    $("#r-model").value = ""; $("#r-effort").value = "";
    jpost = async (url, body) => ({ok: true, launcher_started: true, accepted: false, message_id: body.message_id});`);
  await run("sendReply()");
  assert.equal(elements["#answer"].value, "keep me", "full text kept until durable acceptance");
  const entry = run(`taskOutbox.get("orch").at(-1)`);
  context.__entry = entry;
  await run(`pollOutboxEntry(__entry, async () => ({task: "orch", message_id: __entry.id, status: "ok",
    receipt: {id: __entry.id, accepted: true, delivered: false}}))`);
  assert.equal(elements["#answer"].value, "", "composer cleared only after receipt acceptance");

  // D5 failure: full text restored + failed optimistic bubble with retry label
  run(`$("#answer").value = ""; jpost = async () => { throw new Error("boom"); };`);
  run(`$("#answer").value = "retry me";`);
  await run("sendReply()");
  assert.equal(elements["#answer"].value, "retry me", "failure restores the full text into the composer");
  assert.ok(run(`dlgOptimistic.find(o => o.text === "retry me").phase === "failed"`), "failed bubble kept as retry affordance");
  assert.ok(toasts.some(t2 => t2[0] === "error"), "failure surfaces a toast");

  // r2 paging: truncated after-page must NOT advance cursor to journal head; chained fetch drains remainder
  run(`dlgRecords.clear(); dlgLastSeq = 0; dlgFirstSeq = 0; dlgData = null; dlgRecordsMode = false; dlgStepCache = new Map(); dlgComposerTask = "orch";`);
  context.__seed = Array.from({length: 200}, (_, i) => ({seq: i + 1, turn: 0, kind: "assistant", text: "msg " + (i + 1)}));
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "seed", pending: [], last_seq: 200, records: __seed}, {});`);
  assert.equal(run("dlgLastSeq"), 200);
  context.__page1 = Array.from({length: 200}, (_, i) => ({seq: 201 + i, turn: 0, kind: "assistant", text: "msg " + (201 + i)}));
  context.__page2 = Array.from({length: 50}, (_, i) => ({seq: 401 + i, turn: 0, kind: "assistant", text: "msg " + (401 + i)}));
  context.__urls2 = [];
  run(`jget = async url => { __urls2.push(url);
    if (url.includes("after=200")) return {name: "orch", state: "running", revision: "p1", pending: [], last_seq: 450, has_more_after: true, records: __page1};
    if (url.includes("after=400")) return {name: "orch", state: "running", revision: "p2", pending: [], last_seq: 450, has_more_after: false, records: __page2};
    return {details: []}; };`);
  await run(`loadThread(CURRENT_TASKS.get("orch"))`);
  const dlgUrls = context.__urls2.filter(u => u.startsWith("/api/dialog"));
  assert.ok(dlgUrls[0].includes("after=200"), "first fetch after=200: " + dlgUrls[0]);
  assert.ok(dlgUrls[1] && dlgUrls[1].includes("after=400"), "chained fetch advances to last RETURNED seq, not head 450: " + dlgUrls[1]);
  assert.equal(run("dlgLastSeq"), 450, "cursor reaches head only after draining");
  assert.ok(run(`dlgRecords.has(250) && dlgRecords.has(450) && dlgRecords.size >= 450`), "no skipped middle records");
  // empty page with head beyond cursor must not advance either
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "p3", pending: [], last_seq: 999, has_more_after: true, records: []}, {});`);
  assert.equal(run("dlgLastSeq"), 450, "empty page does not advance cursor to head");

  // r2 parity fields: outcome chip + paths + activity from records payload
  run(`dlgData = mergeDialogPayload({name: "orch", state: "done", revision: "p4", pending: [], last_seq: 451,
    outcome: {state: "done", exit: "0", reason: ""}, paths: {workdir: "/w", log: "/l.log"},
    activity: [{epoch: 1, detail: "booted"}], records: [{seq: 451, turn: 0, kind: "assistant", text: "bye"}]}, {});`);
  assert.equal(run("dlgData.outcome.state"), "done");
  assert.equal(run("dlgData.paths.workdir"), "/w");
  const htmlParity = run(`chatHtml(CURRENT_TASKS.get("orch"), dlgData)`);
  assert.ok(htmlParity.includes("chat.outcome"), "settled outcome chip renders from payload");
  assert.match(htmlParity, /<details class="chat-activity">/, "records-mode activity renders in collapsed details");
  assert.ok(htmlParity.includes("booted"), "payload activity rows rendered");

  // r9 defect1: phantom paging controls gated on real earlier count
  context.__taskRef = {name: "orch", engine: "codex", state: "running"};
  const cntOf = obj => { context.__cntD = obj; return run("dialogEarlierCount(__cntD)"); };
  const htmlOf = obj => { context.__cntD = obj; return run("chatHtml(__taskRef, __cntD)"); };
  const oneStep = {i: 0, kind: "run", prompt: "x", blocks: []};
  let d = {name: "orch", state: "running", steps: [oneStep], pending: [], has_more_before: false, first_seq: 1, has_more: true, total_steps: 1, offset: 0};
  assert.equal(cntOf(d), 0, "records first_seq=1/no has_more_before -> 0 earlier");
  assert.ok(!htmlOf(d).includes("data-load-earlier") && !htmlOf(d).includes("data-show-whole"), "no phantom paging controls at 0 earlier");
  d = {...d, has_more_before: true, first_seq: 41};
  assert.equal(cntOf(d), 40, "records earlier count = first_seq-1");
  assert.ok(htmlOf(d).includes("data-load-earlier") && htmlOf(d).includes("data-show-whole"), "controls shown when earlier exist");
  run("dlgRecordsMode = false");
  d = {name: "orch", state: "running", steps: [oneStep], pending: [], offset: 0, total_steps: 1, has_more: true};
  assert.equal(cntOf(d), 0, "steps offset=0 -> 0 earlier even if has_more set");
  assert.ok(!htmlOf(d).includes("data-load-earlier") && !htmlOf(d).includes("data-show-whole"), "whole-dialog hidden when already all shown (steps)");
  d = {name: "orch", state: "running", steps: [oneStep, {...oneStep, i: 1}], pending: [], offset: 30, total_steps: 32, has_more: true};
  assert.equal(cntOf(d), 30, "steps earlier count = offset");
  assert.ok(htmlOf(d).includes("data-load-earlier") && htmlOf(d).includes("data-show-whole"), "steps paging shown when earlier exist");
  run("dlgRecordsMode = true");

  // r9 defect2: continued-from pin survives incremental records updates, outside #chat
  run(`CURRENT_TASKS.get("orch").handoff_from = "src";
    dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "pin1", pending: [],
      records: [{seq: 452, turn: 0, kind: "assistant", text: "pincheck"}]}, {}); rebuildChat({});`);
  const pinEl = elements["#handoff-pin"];
  assert.equal(pinEl.hidden, false, "pin visible on first render");
  assert.ok(pinEl.innerHTML.includes("handoff.continued_from") && pinEl.innerHTML.includes('data-goto-handoff="src"'), "pin card links to source");
  const pinHtml1 = pinEl.innerHTML;
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "pin2", pending: [],
    records: [{seq: 453, turn: 0, kind: "assistant", text: "more"}]}, {}); rebuildChat({});`);
  assert.equal(pinEl.hidden, false, "pin still visible after incremental update");
  assert.equal(pinEl.innerHTML, pinHtml1, "pin node content untouched by records reconciliation");
  assert.ok(!box.children.includes(pinEl), "pin lives outside the reconciled chat container");
  assert.ok(!collectHtml(box).includes("handoff-card"), "continued card not part of chat blocks anymore");

  // r9 defect3: ONE capability rule drives placeholder AND button label
  for (const [caps, branch] of [[{supports_steer: true}, "steer"], [{supports_interrupt: true}, "interrupt"], [{}, "after"], [null, "after"]]) {
    context.__caps = caps;
    run(`dlgCapabilities = null; CURRENT_TASKS.get("orch").capabilities = __caps; $("#r-queue").checked = false;
      updateComposer(CURRENT_TASKS.get("orch"));`);
    assert.equal(elements["#answer"].placeholder, "composer.ph_" + branch, "placeholder follows capability rule: " + branch);
    assert.equal(elements["#btn-reply"].textContent, "composer.send_" + (branch === "after" ? "delivers_after" : branch), "button label follows same rule: " + branch);
  }
  run(`CURRENT_TASKS.get("orch").capabilities = {supports_steer: true}; $("#r-queue").checked = true;
    updateComposer(CURRENT_TASKS.get("orch"));`);
  assert.equal(elements["#answer"].placeholder, "composer.ph_after", "explicit queue overrides to after-turn wording");
  run(`$("#r-queue").checked = false;`);
  for (const loc of ["en", "ru"]) {
    const dict = JSON.parse(fs.readFileSync(path.join(__dirname, "../locales", loc + ".json"), "utf8"));
    for (const k of ["composer.ph_steer", "composer.ph_interrupt", "composer.ph_after",
      "composer.send_steer", "composer.send_interrupt", "composer.send_delivers_after",
      "fleet.send_steer", "fleet.send_interrupt", "fleet.send_delivers_after"]) {
      assert.ok(typeof dict[k] === "string" && dict[k].length > 0, loc + " has " + k);
    }
    if (loc === "en") {
      assert.ok(dict["composer.ph_steer"].includes("delivers into the running turn"));
      assert.ok(dict["composer.ph_interrupt"].includes("interrupts the turn and delivers now"));
      assert.ok(dict["composer.ph_after"].includes("delivers after this turn"));
      assert.ok(dict["fleet.send_steer"].includes("Delivers into the running turn"));
    }
  }

  // r10 N16: on-demand tool input/output (records mode): loading -> fetched once -> cached; unavailable; error retries
  const tick = () => new Promise(r => setImmediate(r));
  const toolFetches = {};
  context.__toolImpl = async url => {
    const id = new URLSearchParams(url.split("?")[1]).get("id");
    toolFetches[id] = (toolFetches[id] || 0) + 1;
    if (id === "callX") return {available: true, id, name: "exec", input: "ls -la", output: "file1"};
    if (id === "callY") return {available: false, error: "no longer available"};
    if (id === "callZ") {
      if (toolFetches[id] === 1) throw new Error("network down");
      return {available: true, id, input: "in2", output: "out2"};
    }
    return {available: false};
  };
  run(`jget = async url => url.startsWith("/api/dialog/tool") ? __toolImpl(url) : {};`);
  const makeToolBox = tid => {
    const body = {innerHTML: ""};
    let open = false;
    return {dataset: {tid}, _body: body,
      classList: {contains: () => open, toggle: (c, v) => { open = v !== undefined ? v : !open; }},
      querySelector: sel => sel.includes("tool-b") ? body : {setAttribute() {}}};
  };
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "t1", pending: [],
    records: [{seq: 454, turn: 1, kind: "user", text: "do tools", sequence: 50},
              {seq: 455, turn: 1, kind: "tool", id: "callX", name: "exec", arg: "ls", status: "ok"}]}, {}); rebuildChat({});`);
  assert.equal(toolFetches.callX || 0, 0, "collapsed tool does not fetch");
  context.__box1 = makeToolBox("orch:1:0");
  run("toggleTool(__box1)");
  assert.ok(context.__box1._body.innerHTML.includes("chat.tool_loading"), "expanding shows loading state");
  await tick(); await tick();
  assert.equal(toolFetches.callX, 1, "expand fetches tool IO once");
  assert.ok(collectHtml(box).includes("ls -la") && collectHtml(box).includes("file1"), "fetched input/output rendered");
  run("toggleTool(__box1); toggleTool(__box1)"); // close + reopen
  assert.ok(context.__box1._body.innerHTML.includes("file1"), "cached IO renders immediately on re-expand");
  assert.equal(toolFetches.callX, 1, "cache: no refetch on re-expand");
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "t2", pending: [],
    records: [{seq: 456, turn: 1, kind: "tool", id: "callY", name: "read", arg: "f", status: "ok"}]}, {}); rebuildChat({});`);
  context.__box2 = makeToolBox("orch:1:1");
  run("toggleTool(__box2)");
  await tick(); await tick();
  assert.ok(collectHtml(box).includes("chat.tool_unavailable"), "available:false renders unavailable message");
  run("toggleTool(__box2); toggleTool(__box2)");
  assert.equal(toolFetches.callY, 1, "unavailable also fetched once");
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "t3", pending: [],
    records: [{seq: 457, turn: 1, kind: "tool", id: "callZ", name: "exec", arg: "z", status: "ok"}]}, {}); rebuildChat({});`);
  context.__box3 = makeToolBox("orch:1:2");
  run("toggleTool(__box3)");
  await tick(); await tick();
  assert.ok(collectHtml(box).includes("chat.tool_fetch_failed"), "network failure shows error text in card");
  run("toggleTool(__box3); toggleTool(__box3)");
  await tick(); await tick();
  assert.equal(toolFetches.callZ, 2, "error retries on re-expand");
  assert.ok(collectHtml(box).includes("out2"), "retry success renders output");

  // r10 N6: server-prepended fallback records + journal records renumbered contiguous render all, no boundary dedupe
  run(`dlgRecords.clear(); dlgLastSeq = 0; dlgFirstSeq = 0; dlgData = null; dlgRecordsMode = false;`);
  context.__merged6 = [
    {seq: 1, turn: 0, kind: "user", text: "fallback hello", source: "run"},
    {seq: 2, turn: 0, kind: "assistant", text: "fallback answer"},
    {seq: 3, turn: 1, kind: "user", text: "second ask", sequence: 5},
    {seq: 4, turn: 1, kind: "assistant", text: "second ans"},
    {seq: 5, turn: 2, kind: "user", text: "journal ask", sequence: 9},
    {seq: 6, turn: 2, kind: "assistant", text: "journal ans"},
  ];
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "n6", pending: [], last_seq: 6, records: __merged6}, {});`);
  assert.equal(run("dlgData.steps.map(s => s.prompt).join('|')"), "fallback hello|second ask|journal ask", "fallback + journal turns all render in order");
  const html6r = run("chatHtml(CURRENT_TASKS.get('orch'), dlgData)");
  assert.ok(html6r.includes("fallback answer") && html6r.includes("second ans") && html6r.includes("journal ans"), "all answers rendered across the boundary");
  assert.equal((html6r.match(/journal ask/g) || []).length, 1, "turn2 user record rendered exactly once");

  // r11: negative/zero fallback seqs (server renumbers prepended fallback BELOW journal seqs)
  run(`dlgRecords.clear(); dlgLastSeq = 0; dlgFirstSeq = 0; dlgData = null; dlgRecordsMode = false; dlgStepCache = new Map();`);
  context.__neg6 = [
    {seq: -2, turn: 0, kind: "user", text: "fb ask", source: "run"},
    {seq: -1, turn: 0, kind: "assistant", text: "fb ans"},
    {seq: 0, turn: 0, kind: "assistant", text: "zero ans"},
    {seq: 1, turn: 1, kind: "user", text: "journal ask", sequence: 3},
    {seq: 2, turn: 1, kind: "assistant", text: "journal ans"},
  ];
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "neg1", pending: [], last_seq: 2, first_seq: -2, has_more_before: true, records: __neg6}, {}); rebuildChat({forceBottom: true});`);
  assert.equal(run("dlgData.steps.map(s => s.prompt).join('|')"), "fb ask|journal ask", "negative fallback + journal render in order");
  const htmlNeg = run("chatHtml(CURRENT_TASKS.get('orch'), dlgData)");
  assert.ok(htmlNeg.includes("fb ans") && htmlNeg.includes("zero ans") && htmlNeg.includes("journal ans"), "seq -1 and seq 0 records render");
  assert.equal((htmlNeg.match(/journal ask/g) || []).length, 1, "boundary user record once");
  assert.equal(run("dlgFirstSeq"), -2);
  assert.equal(run("dlgLastSeq"), 2, "cursor tracks journal head, unaffected by negative fallback seqs");
  assert.ok(run("dlgRecords.has(0) && dlgRecords.has(-2)"), "seq 0 / negative kept as-is (no synth reassignment)");
  assert.equal(run("dialogEarlierCount(dlgData)"), 1, "has_more_before governs count for negative first_seq (not clamped to 0)");
  const fbNode = box.children.find(n => n.dataset.dlgKey === "step:-2");
  assert.ok(fbNode, "fallback step node keyed by negative seq");

  // incremental journal append must not recreate fallback nodes
  run(`dlgData = mergeDialogPayload({name: "orch", state: "running", revision: "neg2", pending: [], last_seq: 3,
    records: [{seq: 3, turn: 1, kind: "assistant", text: "journal more"}]}, {}); rebuildChat({});`);
  assert.strictEqual(box.children.find(n => n.dataset.dlgKey === "step:-2"), fbNode, "fallback node preserved across incremental append");
  assert.equal(run("dlgLastSeq"), 3);

  // load-earlier with negative first rendered seq sends before=<negative> and prepends
  context.__urls11 = [];
  run(`dlgHasMore = true; dlgFull = false;
    jget = async url => { __urls11.push(url);
      return {name: "orch", state: "running", revision: "neg0", pending: [], last_seq: 3, first_seq: -4, has_more_before: false,
        records: [{seq: -4, turn: 0, kind: "user", text: "earlier ask", source: "run"},
                  {seq: -3, turn: 0, kind: "assistant", text: "earlier ans"}]}; };`);
  run("loadEarlier()");
  await tick(); await tick(); await tick();
  assert.ok(context.__urls11.some(u => u.includes("before=-2")), "load-earlier sends before=<first rendered seq> negative: " + context.__urls11.join(" | "));
  assert.equal(run("dlgFirstSeq"), -4, "prepended page becomes new first seq");
  assert.equal(run("dlgData.steps.map(s => s.prompt).join('|')"), "earlier ask|fb ask|journal ask", "prepended page renders before existing, all turns kept");

  // B19 stable fleet consumer
  run(`localStorage.removeItem("agentgui_fleet_consumer");`);
  const c1 = run("stableConsumerId()"), c2 = run("stableConsumerId()");
  assert.equal(c1, c2, "consumer id stable per browser profile");
  assert.match(c1, /^gui-[0-9a-f]{32}$/);
  run(`localStorage.setItem("agentgui_fleet_consumer", "bogus");`);
  const c3 = run("stableConsumerId()");
  assert.match(c3, /^gui-[0-9a-f]{32}$/);
  assert.notEqual(c3, "bogus", "invalid stored consumer regenerated");

  console.log("test_chat_reconcile.js: ok");
})().catch(err => { console.error(err); process.exit(1); });
