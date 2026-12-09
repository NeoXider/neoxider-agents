/* Transfer (handoff) modal + continued chips + storage panel (static/modals.js, chat.js)
   in a DOM stub with mocked fetch (jget/jpost). Run: node tests/test_handoff_storage.js */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const crypto = require("node:crypto");

class El {
  constructor(tag = "div") {
    this.tagName = tag; this.children = []; this.dataset = {}; this.attrs = {};
    this.listeners = {}; this._html = ""; this._text = ""; this._cls = "";
    this.parent = null; this.hidden = false; this.checked = false; this.disabled = false;
    this.value = ""; this.scrollTop = 0; this.scrollHeight = 0; this.clientHeight = 0;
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
  set innerHTML(v) { this._html = String(v || ""); this.children.length = 0; }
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
const storage = new Map();
let confirmCalls = 0;
const context = vm.createContext({
  document: documentStub, crypto, TextDecoder, URLSearchParams, AbortController, console,
  setTimeout: (fn) => 0, setInterval: () => {},
  confirm: () => { confirmCalls++; throw new Error("confirm() must not be used"); },
  localStorage: {getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, String(v))},
  sessionStorage: {getItem: () => null, setItem() {}},
  window: {innerHeight: 800},
});
for (const file of ["util.js", "i18n.js", "tasktree.js", "fleet.js", "tree.js", "diff.js", "chat.js", "modals.js"])
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../static", file), "utf8"), context, {filename: file});
const run = code => vm.runInContext(code, context);
const tick = () => new Promise(r => setImmediate(r));
const toasts = [];
context.__posts = [];
context.__storagePayload = {
  kinds: {baselines: {files: 2, bytes: 1500000}, raw_logs: {files: 5, bytes: 500000},
    activity: {files: 1, bytes: 1000}, journals: {files: 3, bytes: 2000}, leftovers: {files: 0, bytes: 0}},
  tasks: 3, total_bytes: 2003000, older_than_days: 0,
};
run(`
  globalThis.modelDetails = {};
  t = key => key;
  stateClass = st => "s-" + st;
  toast = (kind, title, text) => { __toasts.push([kind, title, text]); };
  ENGINES = ["claude", "codex"];
  PROVIDERS = {claude: {label: "Claude", models: ["s1"], efforts: ["high"]}, codex: {label: "Codex", models: ["c1"], efforts: []}};
  SEL = "src";
  CURRENT_TASKS = new Map([["src", {name: "src", engine: "claude", state: "running"}]]);
  refresh = async () => { CURRENT_TASKS.set("new1", {name: "new1", engine: "claude", state: "running"}); };
  select = n => { globalThis.__selected = n; };
  jget = async url => {
    if (url.startsWith("/api/models?engine=claude")) return {models: ["sonnet", "opus"],
      details: [{id: "sonnet", efforts: ["high", "max"], effort_source: "cli-advertised"}, {id: "opus", efforts: ["low"]}]};
    if (url.startsWith("/api/models")) return {models: ["c1"], details: []};
    if (url.startsWith("/api/storage")) { globalThis.__storageGets = (globalThis.__storageGets || 0) + 1; return __storagePayload; }
    if (url.startsWith("/api/dialog")) return {name: "src", state: "running", steps: [], pending: []};
    return {};
  };
  jpost = async (url, body) => { __posts.push([url, JSON.parse(JSON.stringify(body))]); return __postImpl(url, body); };
`);
context.__toasts = toasts;
const el = sel => elements[sel];

(async () => {
  // modal population from stubbed models data + live gating
  run(`openHandoffModal({name: "src", engine: "claude", state: "running"})`);
  await tick(); await tick();
  assert.deepEqual(el("#ho-model").children.map(o => o.value), ["", "sonnet", "opus"], "models populated from /api/models");
  assert.equal(el("#ho-engine").value, "claude");
  assert.equal(el("#ho-stop-wrap").hidden, false, "live source shows stop-first row");
  assert.equal(el("#ho-stop-hint").hidden, false);
  assert.ok(el("#ho-stop-hint").textContent.includes("handoff.stop_hint"));
  assert.equal(el("#btn-ho-submit").disabled, true, "submit gated until stop_source checked");
  el("#ho-stop").checked = true;
  el("#ho-stop").listeners.change();
  assert.equal(el("#btn-ho-submit").disabled, false, "checking stop_source enables submit");
  el("#ho-model").value = "sonnet";
  el("#ho-model").listeners.change();
  assert.deepEqual(el("#ho-effort").children.map(o => o.value), ["", "high", "max"], "efforts from advertised model details");

  // settled source: no gate, row hidden
  run(`openHandoffModal({name: "done1", engine: "codex", state: "done"})`);
  await tick(); await tick();
  assert.equal(el("#ho-stop-wrap").hidden, true, "settled source hides stop row");
  assert.equal(el("#btn-ho-submit").disabled, false, "settled source is not gated");

  // submit success: body shape, select new task, modal closes
  run(`openHandoffModal({name: "src", engine: "claude", state: "running"})`);
  await tick(); await tick();
  el("#ho-model").value = "sonnet"; el("#ho-model").listeners.change();
  el("#ho-effort").value = "high";
  el("#ho-messages").value = "12";
  el("#ho-message").value = "focus on tests";
  el("#ho-stop").checked = true; el("#ho-stop").listeners.change();
  context.__postImpl = async () => ({ok: true, task: "new1", source: "src", handoff: "/h.md", chars: 100, messages: 12, launched: true});
  await run("submitHandoff()");
  const [url, body] = context.__posts.at(-1);
  assert.equal(url, "/api/task/handoff");
  assert.deepEqual({task: body.task, engine: body.engine, model: body.model, effort: body.effort,
    messages: body.messages, message: body.message, stop_source: body.stop_source},
    {task: "src", engine: "claude", model: "sonnet", effort: "high", messages: 12, message: "focus on tests", stop_source: true});
  assert.equal(context.__selected, "new1", "successful handoff selects the new task");
  assert.equal(el("#m-handoff").classList.contains("on"), false, "modal closes on success");
  assert.ok(toasts.some(t2 => t2[0] === "success"), "success toast shown");

  // submit failure: visible error in modal, no silent close
  run(`openHandoffModal({name: "src", engine: "claude", state: "running"})`);
  await tick(); await tick();
  el("#ho-stop").checked = true; el("#ho-stop").listeners.change();
  context.__postImpl = async () => { const e = new Error("refused: source is live"); e.status = 409; throw e; };
  await run("submitHandoff()");
  assert.ok(el("#ho-error").textContent.includes("refused: source is live"), "server error shown in modal");
  assert.equal(el("#m-handoff").classList.contains("on"), true, "modal stays open on failure");

  // continued chips: from-card + to-chip present, absent renders nothing
  context.__chipTask = {name: "t2", engine: "codex", state: "done", dir: "/p", handoff_from: "src", handoff_to: "dst"};
  context.__dlg = {name: "t2", state: "done", steps: [], pending: []};
  const htmlFrom = run("chatHtml(__chipTask, __dlg)");
  assert.ok(!htmlFrom.includes("handoff-card"), "r9: continued-from card is NOT inside the reconciled chat");
  run("renderChatHeader(__chipTask)");
  assert.equal(el("#handoff-pin").hidden, false, "r9: pinned continued-from card visible");
  assert.ok(el("#handoff-pin").innerHTML.includes("handoff.continued_from") && el("#handoff-pin").innerHTML.includes('data-goto-handoff="src"'), "pinned card renders with link");
  assert.ok(el("#chead").innerHTML.includes("handoff.continued_in") && el("#chead").innerHTML.includes('data-goto-handoff="dst"'), "continued-in chip renders in header");
  assert.ok(el("#chead").innerHTML.includes("data-transfer"), "Transfer button in chat header");
  context.__chipTask2 = {name: "t3", engine: "codex", state: "done", dir: "/p"};
  const htmlNone = run("chatHtml(__chipTask2, __dlg)");
  assert.ok(!htmlNone.includes("handoff-card") && !htmlNone.includes("continued_from"), "absent handoff_from renders nothing");
  run("renderChatHeader(__chipTask2)");
  assert.ok(!el("#chead").innerHTML.includes("continued_in"), "absent handoff_to renders no chip");
  assert.equal(el("#handoff-pin").hidden, true, "absent handoff_from hides the pin");

  // storage: render, dry-run preview, confirm posts dry_run:false, refresh; confirm() never called
  await run("loadStorage()");
  const expectedTotal = run("fmtBytes(2003000)");
  assert.ok(el("#storage-body").innerHTML.includes("storage.kind_baselines"), "kind rows rendered");
  assert.ok(el("#storage-body").innerHTML.includes(expectedTotal), "human total bytes rendered: " + expectedTotal);
  assert.ok(el("#storage-body").innerHTML.includes('value="baselines" checked'), "non-journal kinds checked by default");
  assert.ok(el("#storage-body").innerHTML.includes('value="journals">'), "journals checkbox UNCHECKED by default");
  assert.ok(!el("#storage-body").innerHTML.includes('value="journals" checked'), "journals not pre-checked");
  assert.ok(el("#storage-body").innerHTML.includes("storage.journals_kept"), "kept-record hint shown on journals row");
  context.__postImpl = async () => ({tasks: 3, total_bytes: 2000000});
  await run("previewStorageFree()");
  let last = context.__posts.at(-1);
  assert.equal(last[0], "/api/storage/free");
  assert.equal(last[1].dry_run, true, "preview is a dry run");
  assert.equal((last[1].kinds || []).join(","), "baselines,raw_logs,activity,leftovers", "default free body excludes journals");
  assert.equal(el("#storage-preview").hidden, false, "preview shown inline");
  assert.ok(el("#storage-preview").textContent.includes("storage.preview"), "preview text rendered (real locale carries {bytes}/{tasks})");
  assert.equal(el("#btn-storage-confirm").hidden, false, "in-page confirm button appears");
  const getsBefore = context.__storageGets;
  context.__postImpl = async () => ({freed: {bytes: 2000000}});
  await run("confirmStorageFree()");
  last = context.__posts.at(-1);
  assert.equal(last[1].dry_run, false, "confirm posts dry_run:false");
  assert.ok(context.__storageGets > getsBefore, "sizes refreshed after freeing");
  assert.equal(el("#btn-storage-confirm").hidden, true, "confirm hidden after freeing");
  assert.equal(confirmCalls, 0, "window confirm() never used");

  // explicit journals check IS honored
  documentStub.querySelectorAll = sel => sel.includes("storage-kind")
    ? [{checked: true, value: "baselines"}, {checked: true, value: "journals"}] : [];
  context.__postImpl = async () => ({tasks: 3, total_bytes: 2001000});
  await run("previewStorageFree()");
  last = context.__posts.at(-1);
  assert.equal((last[1].kinds || []).join(","), "baselines,journals", "explicit journals check includes journals");
  documentStub.querySelectorAll = () => [];

  // r8 QA LOW: unchecking ALL kinds disables Free-space and sends nothing; one check re-enables
  documentStub.querySelectorAll = sel => sel.includes("storage-kind")
    ? [{checked: false, value: "baselines"}, {checked: false, value: "journals"}] : [];
  run("updateStorageFreeGate()");
  assert.equal(el("#btn-storage-free").disabled, true, "zero kinds checked disables Free-space");
  const postsBeforeGate = context.__posts.length;
  await run("previewStorageFree()");
  assert.equal(context.__posts.length, postsBeforeGate, "attempted free with zero kinds sends no POST");
  documentStub.querySelectorAll = sel => sel.includes("storage-kind")
    ? [{checked: true, value: "baselines"}, {checked: false, value: "journals"}] : [];
  run("updateStorageFreeGate()");
  assert.equal(el("#btn-storage-free").disabled, false, "checking one kind re-enables Free-space");
  documentStub.querySelectorAll = () => [];
  run("updateStorageFreeGate()");

  // storage loading state: spinner + buttons disabled while in flight, error shown on failure
  let resolveStorage;
  context.__storageImpl = () => new Promise(r => { resolveStorage = r; });
  run(`jget = async url => url.startsWith("/api/storage") ? __storageImpl() : {};`);
  const loadingP = run("loadStorage()");
  assert.ok(el("#storage-body").innerHTML.includes("storage.loading_report"), "loading text shown while report in flight");
  assert.equal(el("#btn-storage-refresh").disabled, true, "refresh disabled while loading");
  assert.equal(el("#btn-storage-free").disabled, true, "free disabled while loading");
  resolveStorage(context.__storagePayload);
  await loadingP;
  assert.ok(el("#storage-body").innerHTML.includes("storage.kind_baselines"), "loaded state renders report");
  assert.equal(el("#btn-storage-refresh").disabled, false, "refresh re-enabled after load");
  assert.equal(el("#btn-storage-free").disabled, false, "free re-enabled after load (no checkbox DOM in stub)");
  context.__storageImpl = async () => { throw new Error("report boom"); };
  await run("loadStorage()");
  assert.ok(el("#storage-body").innerHTML.includes("report boom"), "load failure shows error in panel");
  assert.equal(el("#btn-storage-refresh").disabled, false, "buttons restored after failure");
  assert.equal(el("#btn-storage-free").disabled, false, "free restored after failure");

  // autoclean save body
  el("#storage-days").value = "7";
  context.__postImpl = async () => ({older_than_days: 7});
  await run("saveStorageAutoclean()");
  last = context.__posts.at(-1);
  assert.equal(last[0], "/api/storage/autoclean");
  assert.equal(last[1].days, 7, "autoclean body {days:7}");
  assert.ok(el("#storage-autoclean-state").textContent.includes("storage.autoclean_saved"), "saved state shown");

  console.log("test_handoff_storage.js: ok");
})().catch(err => { console.error(err); process.exit(1); });
