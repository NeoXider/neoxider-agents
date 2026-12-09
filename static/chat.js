/* Chat thread rendering: the WHOLE conversation of a task, Claude-Code style -- every
   run/reply step in order (user/orchestrator messages, assistant text, system notes), tool calls
   grouped by step in a collapsible list with individual input/output controls,
   thinking hidden by default (one thin marker; a global toggle plus a per-message toggle),
   messages still queued in the inbox at the bottom, and the outcome of a finished task.
   History is paged from the end: "load earlier" (button or scrolling to the top) grows the
   window by 30 steps, keeping the reading position. Auto-scroll only when already at the bottom.
   Data comes from /api/dialog (gui.py parses every engine's log format, redacts secrets and
   falls back to raw text). Uses $/esc/spin/base/fmtDur from util.js, t() from i18n.js. */

const DLG_PAGE = 30;
const TOOL_PREVIEW = 4000;   // chars of a tool's input/output shown before "show all"
const PROMPT_PREVIEW = 700;  // chars of a long prompt shown before "show all"
let dlgLimit = DLG_PAGE, dlgHasMore = false, dlgLoadingEarlier = false;
let dlgData = null, dlgBlocks = new Map();
let shownThoughts = new Set(), fullTools = new Set(), fullPrompts = new Set();
const expandedToolGroups = new Set();
let dlgPreviewTask = null, dlgComposerTask = "", dialogQuery = "", lastChatHeader = "";
const DLG_STORAGE_KEY = "agentgui_dialog_v1";
const dlgScope = document.documentElement.dataset.dialogScope;
/* D8: sessionStorage keeps only minimal UI state (task + revision/seq hints), written at most
   once per 30 s per task -- never the dialog payload itself (was up to 512 KB every 5 s). */
const dlgSnapshotAt = new Map();
let dlgLastSeq = 0, dlgFirstSeq = 0, dlgRevisionHint = "";
const dlgRecords = new Map(); // seq -> C1 record (records mode), keyed DOM source
let dlgRecordsMode = false, dlgCapabilities = null, dlgStickBottom = true, dlgActivityOpen = false;
const dlgOptimistic = []; // {id, task, text, phase, afterSeq, afterStep}
let dlgStepCache = new Map(); // stepKey -> {node, head, agent, who, segs: Map}
const DLG_RECORDS_PAGE = 200;

function dialogSnapshots() {
  try {
    const stored = JSON.parse(sessionStorage.getItem(DLG_STORAGE_KEY));
    if (dlgScope && stored?.scope === dlgScope && Array.isArray(stored.entries)) return stored.entries;
  } catch (_) { /* storage unavailable */ }
  return [];
}

function dialogSnapshot(name) {
  return dialogSnapshots().find(entry => entry.task?.name === name &&
    typeof entry.revision === "string" && entry.revision &&
    Number.isInteger(entry.limit) && entry.limit >= DLG_PAGE && entry.limit <= 1000);
}

function rememberDialog(task, data, limit) {
  if (!dlgScope || !data.revision || !task?.name) return;
  const now = Date.now();
  if (now - (dlgSnapshotAt.get(task.name) || 0) < 30000) return; // throttled minimal write
  dlgSnapshotAt.set(task.name, now);
  try {
    const entry = {task: {name: task.name, state: task.state, engine: task.engine, parent: task.parent,
        dir: task.dir, paths: task.paths, model: task.model, model_resolved: task.model_resolved,
        effort: task.effort, files: task.files, title: task.title},
      revision: data.revision, lastSeq: dlgLastSeq || data.last_seq || 0, limit, full: dlgFull, at: now};
    const rest = dialogSnapshots().filter(item => item.task?.name !== task.name).slice(0, 5)
      .map(item => ({task: item.task, revision: item.revision,
        lastSeq: item.lastSeq || 0, limit: item.limit, full: !!item.full, at: item.at || 0}));
    sessionStorage.setItem(DLG_STORAGE_KEY, JSON.stringify({scope: dlgScope, entries: [entry, ...rest]}));
  } catch (_) { /* quota/private mode */ }
}

function forgetDialog(name) {
  try {
    const entries = dialogSnapshots().filter(entry => entry.task?.name !== name);
    sessionStorage.setItem(DLG_STORAGE_KEY, JSON.stringify({scope: dlgScope, entries}));
  } catch (_) { /* storage unavailable */ }
}

function md(src, diffId, partial = false) {
  src = src || "";
  const fence = /^ {0,3}(`{3,})([^`\r\n]*)\r?\n([\s\S]*?)(^ {0,3}\1`*[ \t]*\r?(?:\n|$)|(?![\s\S]))/gm;
  const fallback = text => '<pre class="code"><code>' + esc(text) + "</code></pre>";
  let html = "", start = 0, n = 0;
  for (const match of src.matchAll(fence)) {
    const [, , language, code, closing] = match;
    const diff = diffId && language.trim().toLowerCase() === "diff";
    if (!closing && !(diff && partial)) break;
    if (start < match.index) html += mdProse(src.slice(start, match.index).replace(/\r?\n$/, ""));
    html += diff
      ? renderDiff(code, diffId + ":f" + n, fallback, {allowUnnamed: true, partial: !closing})
      : fallback(code);
    n++;
    start = match.index + match[0].length;
  }
  return html + (start < src.length || !html ? mdProse(src.slice(start)) : "");
}

function mdProse(src) {
  let out = [], inList = false;
  for (let raw of src.split("\n")) {
    let line = raw.trim();
    let l = esc(raw).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
    let h = l.match(/^(#{1,6})\s+(.*)/);
    if (h) {
      if (inList) { out.push("</ul>"); inList = false; }
      out.push('<div class="mh' + Math.min(h[1].length, 3) + '">' + h[2] + "</div>");
      continue;
    }
    let li = l.match(/^\s*[-*]\s+(.*)/);
    if (li) {
      if (!inList) { out.push("<ul>"); inList = true; }
      out.push("<li>" + li[1] + "</li>");
      continue;
    }
    if (inList) { out.push("</ul>"); inList = false; }
    out.push(line === "" ? "<br>" : "<div>" + l + "</div>");
  }
  if (inList) out.push("</ul>");
  return out.join("");
}

/* One-line summary of a tool call's argument. JSON inputs show their most telling field
   (command, file path, pattern, URL, query, description); anything else its first line. */
const ARG_KEYS = ["command", "cmd", "filePath", "file_path", "path", "pattern", "url", "query",
  "description", "prompt", "action", "name"];
function shortArg(arg) {
  let s = String(arg || "").trim();
  if (s.startsWith("{")) {
    try {
      const o = JSON.parse(s);
      if (o && typeof o === "object") {
        const key = ARG_KEYS.find(k => typeof o[k] === "string" && o[k].trim());
        if (key) s = o[key];
        else {
          const first = Object.entries(o).find(([, v]) => typeof v === "string" || typeof v === "number");
          s = first ? first[0] + ": " + first[1] : s;
        }
      }
    } catch (_) { /* not JSON: keep the raw text */ }
  }
  s = String(s).split("\n").map(l => l.trim()).filter(Boolean)[0] || "";
  return s.length > 120 ? s.slice(0, 120) + "…" : s;
}

/* Status chip for a collapsed tool call: running spinner, ok tick, error cross + exit code. */
function toolStatus(b) {
  const code = b.code !== null && b.code !== undefined && b.code !== "" ? b.code : null;
  if (b.status === "running") return `<span class="tstat run" title="${esc(t("chat.tool_running"))}">${spin()}</span>`;
  if (b.status === "error" || (code !== null && +code !== 0))
    return `<span class="tstat err" title="${esc(t("chat.tool_failed"))}">✗${code !== null ? " " + esc(t("chat.exit_code").replace("{code}", code)) : ""}</span>`;
  if (b.status === "ok") return `<span class="tstat ok" title="${esc(t("chat.tool_ok"))}">✓${code !== null ? " " + esc(code) : ""}</span>`;
  return "";
}

function clipped(text, id, limit) {
  text = String(text || "");
  if (text.length <= limit || fullTools.has(id)) return {text, more: ""};
  return {text: text.slice(0, limit),
    more: `<button class="linkbtn" data-full-tool="${esc(id)}">${esc(t("chat.show_all").replace("{n}", text.length.toLocaleString()))}</button>`};
}

/* N16: journal (records-mode) tools store no input/output -- fetch on demand once per
   tool id, cached in-session; errors are retryable on re-expand. Steps mode keeps inline. */
const dlgToolIO = new Map(); // provider tool id -> {state: loading|ok|unavailable|error, data?, error?}
function toolNeedsFetch(b) {
  return !!(dlgRecordsMode && b && toolBlockId(b) && !b.result);
}
async function fetchToolIO(tid) {
  dlgToolIO.set(tid, {state: "loading"});
  try {
    const d = await jget("/api/dialog/tool?task=" + encodeURIComponent(dlgTask || SEL) + "&id=" + encodeURIComponent(tid));
    if (d && d.available === false) dlgToolIO.set(tid, {state: "unavailable", error: d.error || ""});
    else if (d && (d.input || d.output || d.result || d.arg)) dlgToolIO.set(tid, {state: "ok", data: d});
    else dlgToolIO.set(tid, {state: "unavailable", error: (d && d.error) || ""});
  } catch (err) {
    dlgToolIO.set(tid, {state: "error", error: apiErrorMessage(err)});
  }
}
function ensureToolIO(b) {
  if (!toolNeedsFetch(b)) return;
  const tid = toolBlockId(b), cur = dlgToolIO.get(tid);
  if (cur && cur.state !== "error") return; // loading/ok/unavailable: fetch once
  fetchToolIO(tid).then(() => { if (dlgData) rebuildChat({passive: true}); });
}
function toolBody(b, id) {
  if (toolNeedsFetch(b)) {
    const entry = dlgToolIO.get(toolBlockId(b));
    if (entry && entry.state === "ok") {
      const d = entry.data;
      b = {...b, arg: d.input ?? d.arg ?? b.arg ?? "", result: d.output ?? d.result ?? "",
        truncated: b.truncated || !!d.truncated};
    } else if (entry && entry.state === "unavailable") {
      return `<div class="tio dim">${esc(t("chat.tool_unavailable"))}</div>`;
    } else if (entry && entry.state === "error") {
      return `<div class="tio dim">${esc(t("chat.tool_fetch_failed"))} ${esc(entry.error || "")}</div>`;
    } else {
      return `<div class="tio dim">${spin(t("chat.tool_loading"))}</div>`;
    }
  }
  const input = clipped(b.arg, id, TOOL_PREVIEW), output = clipped(b.result, id, TOOL_PREVIEW);
  let h = "";
  if (b.arg) h += `<div class="tio"><div class="tlabel">${esc(t("chat.tool_input"))}</div><pre>${esc(input.text)}</pre>${input.more}</div>`;
  if (b.result) {
    const rendered = renderDiff(output.text, id + ":result", text => "<pre>" + esc(text) + "</pre>",
      {partial: Boolean(output.more || b.truncated)});
    h += `<div class="tio"><div class="tlabel">${esc(t("chat.tool_output"))}</div>${rendered}${output.more}</div>`;
  }
  if (!b.arg && !b.result) h = `<div class="tio dim">${esc(t(b.status === "running" ? "chat.tool_running" : "chat.tool_no_output"))}</div>`;
  if (b.truncated) h += `<button class="linkbtn" data-show-whole>${esc(t("chat.truncated"))}</button>`;
  return h;
}

function renderTool(b, id) {
  const open = expandedTools.has(id);
  const td = b.duration ? `<span class="tdur">${esc(b.duration)}</span>` : "";
  return `<div class="tool${open ? " open" : ""} ts-${esc(b.status || "unknown")}" data-tid="${esc(id)}">
    <button class="tool-h" type="button" data-toggle-tool aria-expanded="${open}">
      <span class="tw" aria-hidden="true">▸</span><b>${esc(b.name)}</b><span class="targ">${esc(shortArg(b.arg))}</span>${toolStatus(b)}${td}
    </button>
    <div class="tool-b">${open ? toolBody(b, id) : ""}</div></div>`;
}

function renderToolGroup(tools, id) {
  let running = 0, failed = 0;
  const rows = tools.map(([tool, toolId]) => {
    if (tool.status === "running") running++;
    if (tool.status === "error") failed++;
    return renderTool(tool, toolId);
  }).join("");
  return `<details class="tool-group" data-tool-group="${esc(id)}"${expandedToolGroups.has(id) ? " open" : ""}>
    <summary class="tool-group-summary"><span>${esc(t("chat.tools_count").replace("{n}", tools.length))}</span>
      ${running ? `<span class="tool-group-running">${spin(t("chat.tools_running").replace("{n}", running))}</span>` : ""}
      ${failed ? `<span class="tool-group-failed">${esc(t("chat.tools_failed").replace("{n}", failed))}</span>` : ""}
    </summary>
    <div class="tool-group-list">${rows}</div>
  </details>`;
}

/* Consecutive thinking blocks share one thin marker; the text is in the DOM only when shown.
   Records-mode thinking carries no text (C1: marker + char count only). */
function renderThinking(texts, id, chars = 0) {
  const shown = showThinking || shownThoughts.has(id);
  const count = chars || texts.reduce((n, s) => n + String(s || "").length, 0);
  const label = t(shown ? "chat.thinking_shown" : "chat.thinking_hidden") + (count ? ` (${count})` : "");
  const body = texts.filter(Boolean).join("\n\n");
  return `<div class="think${shown ? " shown" : ""}" data-thid="${esc(id)}">
    <button class="think-h" type="button" data-toggle-think aria-expanded="${shown}">💭 ${esc(label)}</button>
    ${shown && body ? `<div class="think-b">${esc(body)}</div>` : ""}</div>`;
}

function renderPrompt(st, task) {
  const id = `${task.name}:${st.i}:p`;
  const long = st.prompt.length > PROMPT_PREVIEW && !fullPrompts.has(id);
  const who = st.prompt_label === "ANSWER" ? t("chat.you") : st.i === 0 || st.kind === "run" ? t("chat.task_prompt") : st.kind;
  return `<div class="msg user"><div class="who">${esc(who)}</div>
    <div class="bubble${long ? " clipped" : ""}">${md(long ? st.prompt.slice(0, PROMPT_PREVIEW) + "…" : st.prompt)}</div>
    ${long ? `<button class="linkbtn" data-full-prompt="${esc(id)}">${esc(t("chat.show_all").replace("{n}", st.prompt.length.toLocaleString()))}</button>` : ""}</div>`;
}

function toolBlockId(b) {
  return b.id || b.tool_id || b.call_id || b.toolCallId || b.callId || "";
}

/* D3b: repeated updates for one tool call id fold into the first occurrence (position kept),
   never a second row. */
function mergeToolUpdates(blocks) {
  const out = [], byId = new Map();
  for (const b of blocks || []) {
    if (b.type !== "tool") { out.push(b); continue; }
    const tid = toolBlockId(b);
    if (tid && byId.has(tid)) {
      const prev = byId.get(tid);
      for (const [k, v] of Object.entries(b)) if (v !== undefined && v !== null && v !== "") prev[k] = v;
      continue;
    }
    const copy = {...b};
    out.push(copy);
    if (tid) byId.set(tid, copy);
  }
  return out;
}

/* Agent-side segments of one step, in order. D4: only CONSECUTIVE tools group (single tool =
   one collapsed card); any text/system/thinking between tools breaks the run, order preserved. */
function stepAgentSegments(task, st, isLastLive) {
  const segs = [];
  const blocks = mergeToolUpdates(st.blocks || []);
  let thoughts = [], thoughtId = "", thoughtChars = 0, toolRun = [], groupOrdinal = 0;
  const flushThinking = () => {
    if (!thoughts.length) return;
    flushTools(); // earlier tools precede this thinking segment
    segs.push({key: "think:" + thoughtId, html: renderThinking(thoughts, thoughtId, thoughtChars)});
    thoughts = []; thoughtChars = 0; thoughtId = "";
  };
  const flushTools = () => {
    if (!toolRun.length) return;
    if (toolRun.length === 1) {
      const [tool, id] = toolRun[0];
      segs.push({key: "tool:" + (toolBlockId(tool) || id), html: renderTool(tool, id)});
    } else {
      const gid = groupOrdinal === 0 ? `${task.name}:${st.i}` : `${task.name}:${st.i}:g${groupOrdinal}`;
      segs.push({key: "tools:" + toolRun.map(([tool, id]) => toolBlockId(tool) || id).join("|"),
        html: renderToolGroup(toolRun, gid)});
    }
    groupOrdinal++; toolRun = [];
  };
  blocks.forEach((b, j) => {
    const id = `${task.name}:${st.i}:${j}`;
    if (b.type === "thinking") {
      if (!thoughts.length) thoughtId = id;
      thoughts.push(b.text || "");
      thoughtChars += b.chars || 0;
      return;
    }
    if (b.type === "tool") {
      flushThinking(); // thinking between tools breaks the run
      // a call that never reported back in a step that is over did not "keep running"
      const shown = b.status === "running" && !isLastLive ? Object.assign({}, b, {status: ""}) : b;
      dlgBlocks.set(id, shown);
      toolRun.push([shown, id]);
    } else if (b.type === "system") {
      flushThinking();
      flushTools();
      segs.push({key: "sys:" + j, html: `<div class="sysnote" role="note">⚠ ${esc(b.text)}</div>`});
    } else {
      flushThinking(); flushTools();
      const trunc = b.truncated ? `<button class="linkbtn" data-show-whole>… ${esc(t("chat.truncated"))}</button>` : "";
      segs.push({key: "text:" + j, html: `<div class="bubble">${md(b.text, id, b.truncated)}</div>${trunc}`});
    }
  });
  flushThinking(); flushTools();
  return segs;
}

function renderStep(task, st, isLastLive) {
  const dur = isLastLive && st.epoch
    ? `<span class="dur" data-t0live="${st.epoch}">${esc(st.duration || "")}</span>`
    : (st.duration ? `<span class="dur">${esc(st.duration)}</span>` : "");
  let h = `<div class="step-sep" role="separator"><span>${esc(st.kind)}${st.ts ? " · " + esc(st.ts) : ""}</span>${dur}</div>`;
  if (st.prompt) h += renderPrompt(st, task);
  const segs = stepAgentSegments(task, st, isLastLive);
  if (segs.length) h += `<div class="msg agent"><div class="who">${esc(t("chat.assistant"))}</div>${segs.map(s => s.html).join("")}</div>`;
  return h;
}

function normDlgText(s) { return String(s || "").replace(/\s+/g, " ").trim(); }

/* D3a: a pending entry whose sequence already appears as a user record/step is hidden
   (the real bubble owns it). Old steps carry no sequence: fall back to exact text match
   only when no step carries a sequence at all. */
function filterPending(pending, steps) {
  if (!pending || !pending.length) return [];
  const seqs = new Set(), texts = new Set();
  let anySeq = false;
  for (const st of steps || []) {
    for (const v of [st.user_sequence, st.sequence, st.prompt_sequence]) if (v != null) { seqs.add(v); anySeq = true; }
    if (st.prompt) texts.add(normDlgText(st.prompt));
  }
  return pending.filter(p =>
    !(p.sequence != null && seqs.has(p.sequence)) &&
    !(!anySeq && p.text && texts.has(normDlgText(p.text))));
}

function renderPending(pending, steps) {
  pending = filterPending(pending, steps);
  if (!pending.length) return "";
  return pending.map(p => `<div class="msg user pending">
      <div class="who">${esc(t(p.delivery_status === "unknown" ? "composer.unknown" : p.inflight ? "chat.pending_inflight" : "chat.pending"))} · #${esc(p.sequence)}${p.id ? " · " + esc(p.id.slice(0, 8)) : ""}${p.receipt_state ? " · " + esc(p.receipt_state) : ""}</div>
      <div class="bubble">${md(p.text)}${p.truncated ? "…" : ""}</div></div>`).join("");
}

/* D5/D3a optimistic user bubbles (composer.js): shown instantly, reconciled away once the
   real user record/step (or the pending bubble carrying the same receipt id) owns the text. */
function renderOptimistic(entry) {
  const failed = entry.phase === "failed";
  const label = failed ? t("composer.send_failed_retry")
    : entry.phase === "queued" ? t("chat.pending") : t("composer.sending");
  return `<div class="msg user pending optimistic${failed ? " failed" : ""}" data-optimistic="${esc(entry.id)}">
      <div class="who">${esc(label)}${entry.id ? " · " + esc(entry.id.slice(0, 8)) : ""}</div>
      <div class="bubble">${md(entry.text)}</div></div>`;
}

function optimisticVisible(taskName, steps, pending) {
  return dlgOptimistic.filter(entry => {
    if (entry.task !== taskName || entry.phase === "failed") return entry.task === taskName;
    if ((pending || []).some(p => p.id && p.id === entry.id)) return false;
    return !(steps || []).some(st => {
      if (!st.prompt || normDlgText(st.prompt) !== normDlgText(entry.text)) return false;
      if (st.seq != null && entry.afterSeq) return st.seq > entry.afterSeq;
      if (st.i != null && entry.afterStep != null) return st.i > entry.afterStep;
      return entry.afterSeq === 0 && entry.afterStep == null ? false : true;
    });
  });
}

function pruneOptimistic(taskName, steps, pending) {
  const keep = new Set(optimisticVisible(taskName, steps, pending));
  for (let i = dlgOptimistic.length - 1; i >= 0; i--)
    if (dlgOptimistic[i].task === taskName && !keep.has(dlgOptimistic[i])) dlgOptimistic.splice(i, 1);
}

function addOptimisticBubble(task, text, id) {
  for (let i = dlgOptimistic.length - 1; i >= 0; i--)
    if (dlgOptimistic[i].task === task && dlgOptimistic[i].phase === "failed" &&
        normDlgText(dlgOptimistic[i].text) === normDlgText(text)) dlgOptimistic.splice(i, 1);
  const steps = dlgData?.steps || [];
  const entry = {id, task, text, phase: "sending", afterSeq: dlgLastSeq || 0,
    afterStep: steps.length ? steps[steps.length - 1].i ?? steps.length - 1 : -1};
  dlgOptimistic.push(entry);
  if (dlgTask === task && dlgData) rebuildChat({});
  return entry;
}

function settleOptimisticBubble(task, id, phase) {
  const entry = dlgOptimistic.find(e => e.task === task && e.id === id);
  if (entry) entry.phase = phase;
  if (dlgTask === task && dlgData) rebuildChat({});
  return entry;
}

function renderOutcome(o) {
  if (!o || !o.state) return "";
  const parts = [t("chat.outcome").replace("{state}", stateLabel(o.state))];
  if (o.exit !== "" && o.exit !== undefined && o.exit !== null) parts.push(t("chat.exit_code").replace("{code}", o.exit));
  if (o.reason) parts.push(o.reason);
  return `<div class="sysnote outcome ${stateClass(o.state)}" role="note">${esc(parts.join(" · "))}</div>`;
}

/* ---- C1 records -> steps shape (records mode), incremental merge, history-regress guard ---- */
function dialogWouldRegress(prevMax, incomingMax) {
  return Number.isFinite(+prevMax) && Number.isFinite(+incomingMax) && +incomingMax < +prevMax;
}

function recordsToSteps(records) {
  const sorted = [...records].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
  const steps = [], byTurn = new Map();
  let cur = null, outcome = null;
  const openStep = rec => {
    cur = {i: rec.turn != null ? rec.turn : steps.length, kind: "run", prompt: "", prompt_label: "",
      blocks: [], ts: "", epoch: rec.at || null, duration: "", seq: rec.seq ?? 0, last_seq: rec.seq ?? 0};
    steps.push(cur);
    if (rec.turn != null) byTurn.set(rec.turn, cur);
    return cur;
  };
  for (const rec of sorted) {
    if (rec.turn != null && byTurn.has(rec.turn)) cur = byTurn.get(rec.turn);
    else if (!cur || rec.kind === "user") openStep(rec);
    if (rec.seq != null) { cur.last_seq = Math.max(cur.last_seq ?? rec.seq, rec.seq); }
    if (rec.kind === "user") {
      if (cur.prompt || cur.blocks.length) openStep(rec);
      cur.turn = rec.turn; cur.prompt = rec.text || "";
      cur.user_sequence = rec.sequence;
      cur.kind = rec.turn ? "reply" : "run";
      cur.prompt_label = rec.turn ? "ANSWER" : "PROMPT";
      if (rec.source === "run") { cur.kind = "run"; cur.prompt_label = "PROMPT"; }
      if (rec.turn != null) byTurn.set(rec.turn, cur);
    } else if (rec.kind === "assistant") {
      cur.blocks.push({type: "text", text: rec.text || "", seq: rec.seq, final: !!rec.final});
    } else if (rec.kind === "tool") {
      const tid = rec.id || ("t" + rec.seq);
      let b = cur.blocks.find(x => x.type === "tool" && toolBlockId(x) === tid);
      if (!b) { b = {type: "tool", id: tid, name: "", arg: "", result: "", status: "", code: null, duration: ""}; cur.blocks.push(b); }
      if (rec.name) b.name = rec.name;
      if (rec.arg) b.arg = rec.arg;
      if (rec.result || rec.output) b.result = rec.result || rec.output;
      if (rec.status) b.status = rec.status;
      if (rec.exit !== undefined && rec.exit !== null) b.code = rec.exit;
      if (rec.duration !== undefined && rec.duration !== null) b.duration = typeof rec.duration === "number" ? fmtDur(rec.duration) : rec.duration;
    } else if (rec.kind === "thinking") {
      cur.blocks.push({type: "thinking", text: rec.text || "", chars: rec.chars || 0});
    } else if (rec.kind === "system") {
      cur.blocks.push({type: "system", text: rec.text || ""});
    } else if (rec.kind === "turn_end") {
      outcome = {state: rec.state || "", exit: rec.exit ?? "", reason: rec.reason || ""};
      cur._turnDone = true;
    }
  }
  for (const st of steps) { delete st._turnDone; delete st.turn; }
  return {steps, outcome};
}

function maxStepSeq(steps) {
  let n = -Infinity;
  for (const st of steps || []) n = Math.max(n, st.last_seq ?? st.seq ?? st.i ?? -Infinity);
  return n;
}

/* Merge one /api/dialog payload into dlgData. Records payloads append by seq into dlgRecords
   (older-page payloads prepend); steps payloads (old/fallback server) replace the window.
   A payload whose tail seq is behind what is rendered is ignored for records/steps
   (history-regress guard) but may still refresh state/pending/capabilities. */
function mergeDialogPayload(d, opts = {}) {
  const prev = dlgData && dlgData.name === d.name ? dlgData : null;
  let steps = prev?.steps || [], outcome = d.outcome ?? prev?.outcome ?? null;
  if (Array.isArray(d.records)) {
    dlgRecordsMode = true;
    const incomingMax = d.records.reduce((n, r) => Math.max(n, r.seq ?? -Infinity), -Infinity);
    const regressed = opts.beforeSeq == null && dialogWouldRegress(dlgLastSeq, incomingMax) && dlgRecords.size;
    let returnedMax = incomingMax;
    if (!regressed) {
      if (opts.replace) dlgRecords.clear();
      let synth = dlgLastSeq;
      for (const rec of d.records) {
        const r = rec.seq != null ? rec : {...rec, seq: ++synth};
        if (rec.seq == null) returnedMax = Math.max(returnedMax, synth);
        dlgRecords.set(r.seq, r);
      }
      const converted = recordsToSteps([...dlgRecords.values()]);
      steps = converted.steps;
      if (converted.outcome && d.outcome == null) outcome = converted.outcome;
    }
    // r2: d.last_seq is the journal HEAD. Advancing the cursor to it when the page was
    // truncated (has_more_after) would skip the middle -- advance only to the last
    // RETURNED record; loadThread chains the next fetch to drain the remainder.
    if (!regressed && opts.beforeSeq == null) dlgLastSeq = Math.max(dlgLastSeq, returnedMax);
    if (d.first_seq != null) dlgFirstSeq = dlgRecords.size ? Math.min(...dlgRecords.keys()) : d.first_seq;
    else if (dlgRecords.size) dlgFirstSeq = Math.min(...dlgRecords.keys());
  } else if (Array.isArray(d.steps)) {
    const prevMax = prev ? maxStepSeq(prev.steps) : -Infinity;
    const incMax = maxStepSeq(d.steps);
    const regressed = opts.beforeSeq == null && Number.isFinite(prevMax) && Number.isFinite(incMax) && incMax < prevMax && dlgRecordsMode === false && prev?.steps?.length && d.steps.length;
    if (!regressed) {
      steps = d.steps;
      if (d.last_seq != null) dlgLastSeq = d.last_seq;
    }
  }
  const merged = {...prev, ...d, steps, outcome, pending: d.pending ?? prev?.pending ?? [],
    capabilities: d.capabilities ?? prev?.capabilities ?? null,
    state: d.state ?? prev?.state, records: undefined};
  merged.has_more_after = !!d.has_more_after;
  if (dlgRecordsMode) {
    merged.offset = dialogEarlierCount(merged);
    merged.has_more = dialogEarlierCount(merged) > 0;
    merged.total_steps = d.total_steps ?? steps.length;
  }
  if (merged.capabilities) dlgCapabilities = merged.capabilities;
  pruneOptimistic(d.name, steps, merged.pending);
  return merged;
}

/* ---- interaction (delegated on #chat: survives every rebuild) ---- */
function toggleTool(box) {
  const id = box.dataset.tid, open = !box.classList.contains("open");
  box.classList.toggle("open", open);
  box.querySelector(".tool-h").setAttribute("aria-expanded", open);
  if (open) expandedTools.add(id);
  else expandedTools.delete(id);
  const b = dlgBlocks.get(id);
  if (open && b) ensureToolIO(b); // N16: loading state first, body re-renders when fetched
  box.querySelector(".tool-b").innerHTML = open && b ? toolBody(b, id) : "";
}
function setAllTools(open) {
  document.querySelectorAll("#chat .tool-group").forEach(group => {
    group.open = open;
    if (open) expandedToolGroups.add(group.dataset.toolGroup);
    else expandedToolGroups.delete(group.dataset.toolGroup);
  });
  document.querySelectorAll("#chat .tool").forEach(box => {
    if (box.classList.contains("open") !== open) toggleTool(box);
  });
}
function toggleThinking() {
  showThinking = !showThinking;
  try { localStorage.setItem("agentgui_show_thinking", showThinking ? "1" : "0"); } catch (_) { /* ignore */ }
  const b = $("#btn-think");
  if (b) { b.classList.toggle("on", showThinking); b.setAttribute("aria-pressed", showThinking); }
  rebuildChat({passive: true});
}
function showWholeDialog() {
  dlgFull = true;
  lastLog = "";
  const task = SEL ? CURRENT_TASKS.get(SEL) : null;
  if (task) loadThread(task);
  else if (SEL) clearDeletedSelection();
}
function loadEarlier() {
  if (!dlgHasMore || dlgLoadingEarlier || dlgFull) return;
  const task = SEL ? CURRENT_TASKS.get(SEL) : null;
  if (!task) return;
  dlgLoadingEarlier = true;
  const btn = $("#chat [data-load-earlier]");
  if (btn) btn.innerHTML = spin(t("chat.loading"));
  if (dlgRecordsMode && dlgRecords.size) {
    loadThread(task, {keepPosition: true, beforeSeq: dlgFirstSeq}).finally(() => { dlgLoadingEarlier = false; });
    return;
  }
  if (dlgLimit >= 1000) { dlgLoadingEarlier = false; return; }
  dlgLimit = Math.min(dlgLimit + DLG_PAGE, 1000);
  lastLog = "";
  loadThread(task, {keepPosition: true}).finally(() => { dlgLoadingEarlier = false; });
}

$("#chat").addEventListener("toggle", event => {
  if (event.target.classList?.contains?.("chat-activity") && event.target.isConnected)
    dlgActivityOpen = !!event.target.open;
  const group = event.target.dataset?.toolGroup;
  if (group && event.target.isConnected) {
    if (event.target.open) expandedToolGroups.add(group);
    else expandedToolGroups.delete(group);
  }
  const id = event.target.dataset?.diffHunk;
  if (!id) return;
  if (event.target.open) openDiffHunks.add(id);
  else openDiffHunks.delete(id);
}, true);

$("#chat").addEventListener("click", event => {
  const el = event.target.closest("button, [data-toggle-tool]");
  if (!el) return;
  if (el.matches("[data-toggle-tool]")) return toggleTool(el.closest(".tool"));
  if (el.matches("[data-toggle-think]")) {
    const box = el.closest(".think"), id = box.dataset.thid;
    if (showThinking) return toggleThinking();
    if (shownThoughts.has(id)) shownThoughts.delete(id); else shownThoughts.add(id);
    return rebuildChat({passive: true});
  }
  if (el.matches("[data-full-tool]")) {
    fullTools.add(el.dataset.fullTool);
    const box = el.closest(".tool");
    const b = dlgBlocks.get(el.dataset.fullTool);
    if (box && b) box.querySelector(".tool-b").innerHTML = toolBody(b, el.dataset.fullTool);
    return;
  }
  if (el.matches("[data-full-prompt]")) { fullPrompts.add(el.dataset.fullPrompt); return rebuildChat({passive: true}); }
  if (el.matches("[data-show-whole]")) return showWholeDialog();
  if (el.matches("[data-load-earlier]")) return loadEarlier();
  if (el.matches("[data-goto-handoff]")) return select(el.dataset.gotoHandoff);
});

function chatNearBottom(box) {
  return box.scrollTop + box.clientHeight > box.scrollHeight - 60;
}
$("#chat").addEventListener("scroll", () => {
  const box = $("#chat");
  dlgStickBottom = chatNearBottom(box); // D8: only stick while the reader is at the bottom
  if (dlgStickBottom) { $("#chat-jump").hidden = true; box.dataset.userScrolled = "0"; }
  if (box.scrollTop < 40 && dlgHasMore && !dlgLoadingEarlier && box.dataset.userScrolled === "1") loadEarlier();
}, {passive: true});
["wheel", "touchmove", "keydown"].forEach(kind =>
  $("#chat").addEventListener(kind, () => { $("#chat").dataset.userScrolled = "1"; dlgStickBottom = false; }, {passive: true}));
$("#chat-jump").addEventListener("click", () => {
  const box = $("#chat");
  box.scrollTop = box.scrollHeight;
  dlgStickBottom = true;
  $("#chat-jump").hidden = true;
});

/* Live elapsed time on the still-running last step (and nothing else — a finished step shows
   the fixed duration the backend measured; a step with no timestamps shows nothing). */
setInterval(() => {
  if (document.hidden) return;
  document.querySelectorAll("#chat [data-t0live]").forEach(el => {
    el.textContent = fmtDur(Date.now() / 1000 + clockSkew - +el.dataset.t0live);
  });
}, 1000);

function activityHtml(d) {
  const rows = d.activity.slice().reverse().map(row => {
    const when = new Date(row.epoch * 1000);
    const time = Number.isFinite(when.getTime()) ? `<time datetime="${esc(when.toISOString())}">${esc(when.toLocaleString())}</time>` : "";
    return `<li>${time} ${esc(row.detail)}</li>`;
  }).join("");
  return `<details class="chat-activity"${dlgActivityOpen ? " open" : ""}><summary>${esc(t("chat.activity_log"))} (${d.activity.length})</summary><ul>${rows}</ul></details>`;
}

/* D3c: the saved reply fragment is dropped once the same text already renders as a step
   text bubble (the live bubble that becomes the final node) -- never shown twice. */
function partialIsDuplicatesStep(d) {
  if (!d.partial_reply) return false;
  const cand = normDlgText(d.partial_reply);
  if (!cand) return true;
  return (d.steps || []).some(st => (st.blocks || []).some(b =>
    b.type === "text" && normDlgText(b.text) && (normDlgText(b.text).includes(cand) || cand.includes(normDlgText(b.text)))));
}

/* Records/steps actually earlier than what is rendered (0 = nothing earlier, so no
   phantom paging controls). Records: has_more_before/first_seq vs rendered head;
   steps (legacy): offset into the full step list. */
function dialogEarlierCount(d) {
  if (!d || dlgFull) return 0;
  if (d.has_more_before != null || d.first_seq != null || Array.isArray(d.records)) {
    // Server has_more_before governs. Positive seqs are 1-based contiguous so the exact
    // earlier count is first_seq-1; with prepended fallback seqs (<=0) that arithmetic
    // no longer counts records -- fall back to "at least one earlier" when server says so.
    if (d.has_more_before === false) return 0;
    const fs = d.first_seq ?? dlgFirstSeq;
    const bySeq = fs != null ? Math.max(0, fs - 1) : 0;
    return bySeq > 0 ? bySeq : (d.has_more_before ? 1 : 0);
  }
  if (dlgRecordsMode) return dlgFirstSeq > 1 ? dlgFirstSeq - 1 : 0;
  return d.has_more === false ? 0 : Math.max(0, d.offset || 0);
}

/* Ordered top-level blocks for reconciliation. Step blocks carry their step for segment
   building; everything else is an html block keyed so its node survives polls. */
function chatBlocks(task, d) {
  dlgBlocks = new Map();
  const live = isLive(d.state), blocks = [];
  const optimistic = optimisticVisible(task.name, d.steps, d.pending);
  const earlierCount = dialogEarlierCount(d);
  if (earlierCount > 0) {
    const showWhole = d.total_steps == null || d.steps.length < d.total_steps || dlgRecordsMode;
    const loadBtn = dlgRecordsMode || dlgLimit < 1000
      ? `<button class="mini" data-load-earlier>${esc(t("chat.load_earlier").replace("{n}", earlierCount))}</button>` : "";
    const wholeBtn = showWhole
      ? `<button class="mini ghost" data-show-whole>${esc(t("chat.show_whole").replace("{n}", d.total_steps))}</button>` : "";
    if (loadBtn || wholeBtn) blocks.push({key: "earlier", html: `<div class="earlier">${loadBtn}${wholeBtn}</div>`});
  }
  const last = d.steps[d.steps.length - 1];
  for (const st of d.steps) blocks.push({key: "step:" + (st.seq ?? st.i), step: st, lastLive: live && st === last});
  if (d.partial_reply && !partialIsDuplicatesStep(d))
    blocks.push({key: "partial", html: `<div class="msg agent"><div class="who">${esc(t("chat.saved_reply_fragment"))}</div><div class="bubble">${md(d.partial_reply)}</div></div>`});
  if (d.activity?.length) blocks.push({key: "activity", html: activityHtml(d)});
  if (!d.steps.length && !d.partial_reply && !d.activity?.length)
    blocks.push({key: "empty", html: `<div class="empty">${esc(t(live ? "chat.waiting_first" : "chat.empty_thread"))}</div>`});
  if (live && d.steps.length) blocks.push({key: "typing", html: `<div class="typing" aria-live="polite">${spin(t("chat.agent_working"))}</div>`});
  for (const p of filterPending(d.pending, d.steps))
    blocks.push({key: "pending:" + (p.id || p.sequence), html: renderPending([p], d.steps)});
  for (const e of optimistic) blocks.push({key: "optimistic:" + e.id, html: renderOptimistic(e)});
  if (!live && renderOutcome(d.outcome)) blocks.push({key: "outcome", html: renderOutcome(d.outcome)});
  return blocks;
}

function chatHtml(task, d) {
  return chatBlocks(task, d).map(b => b.step ? renderStep(task, b.step, b.lastLive) : b.html).join("");
}

/* ---- keyed DOM reconciliation (D2): unchanged blocks keep their exact node; changed blocks
   keep their wrapper node and only swap innerHTML; new blocks are inserted in place. ---- */
function dlgDomOk(box) {
  return !!(box && typeof box.appendChild === "function" && box.childNodes != null &&
    typeof document.createElement === "function");
}
function reconcileChildren(parent, nodes) {
  const kids = parent.childNodes;
  let index = 0;
  for (const node of nodes) {
    const current = kids[index];
    if (current !== node) parent.insertBefore(node, current || null);
    index++;
  }
  while (kids.length > nodes.length) kids[kids.length - 1].remove();
}
function makeNode(cls, key) {
  const node = document.createElement("div");
  if (cls) node.className = cls;
  if (key) node.dataset.dlgKey = key;
  return node;
}
function buildStepNode(task, st, isLastLive) {
  const key = "step:" + (st.seq ?? st.i);
  let entry = dlgStepCache.get(key);
  if (!entry) {
    entry = {node: makeNode("dlg-step", key), head: makeNode("dlg-seg"), agent: null, who: null, segs: new Map()};
    dlgStepCache.set(key, entry);
    entry.node.appendChild(entry.head);
  }
  const dur = isLastLive && st.epoch
    ? `<span class="dur" data-t0live="${st.epoch}">${esc(st.duration || "")}</span>`
    : (st.duration ? `<span class="dur">${esc(st.duration)}</span>` : "");
  const headHtml = `<div class="step-sep" role="separator"><span>${esc(st.kind)}${st.ts ? " · " + esc(st.ts) : ""}</span>${dur}</div>` +
    (st.prompt ? renderPrompt(st, task) : "");
  if (entry.head._dlgHtml !== headHtml) { entry.head.innerHTML = headHtml; entry.head._dlgHtml = headHtml; }
  const segs = stepAgentSegments(task, st, isLastLive);
  if (segs.length) {
    if (!entry.agent) {
      entry.agent = makeNode("msg agent");
      entry.who = makeNode("who");
      entry.who.innerHTML = esc(t("chat.assistant"));
      entry.agent.appendChild(entry.who);
      entry.node.appendChild(entry.agent);
    }
    const nodes = [];
    for (const seg of segs) {
      let wrap = entry.segs.get(seg.key);
      if (!wrap) { wrap = makeNode("dlg-seg", seg.key); entry.segs.set(seg.key, wrap); }
      if (wrap._dlgHtml !== seg.html) { wrap.innerHTML = seg.html; wrap._dlgHtml = seg.html; }
      nodes.push(wrap);
    }
    const wanted = new Set(nodes);
    for (const [k, wrap] of entry.segs) if (!wanted.has(wrap)) { wrap.remove(); entry.segs.delete(k); }
    const kids = entry.agent.childNodes;
    nodes.forEach((node, i) => {
      const current = kids[i + 1];
      if (current !== node) entry.agent.insertBefore(node, current || null);
    });
  } else if (entry.agent) {
    entry.agent.remove(); entry.agent = null; entry.who = null; entry.segs.clear();
  }
  return entry.node;
}

function reconcileChat(task, d, box) {
  const blocks = chatBlocks(task, d);
  const nodes = [], seen = new Set();
  for (const b of blocks) {
    let node;
    if (b.step) node = buildStepNode(task, b.step, b.lastLive);
    else {
      node = [...box.childNodes].find(n => n.dataset?.dlgKey === b.key && !n.classList?.contains?.("dlg-step")) ||
        makeNode("dlg-seg", b.key);
      if (node._dlgHtml !== b.html) { node.innerHTML = b.html; node._dlgHtml = b.html; }
    }
    nodes.push(node); seen.add(node);
  }
  const wantedKeys = new Set(blocks.map(b => b.key));
  dlgStepCache.forEach((entry, k) => { if (!wantedKeys.has(k)) dlgStepCache.delete(k); });
  reconcileChildren(box, nodes);
}

/* Continued-from card is PINNED outside the reconciled #chat container (r9): rendered
   deterministically from task-row/payload handoff_from on every header/dialog render,
   so incremental records updates can never drop it. innerHTML is only rewritten when
   the source actually changes (collapsed default + user-opened state preserved). */
let lastHandoffPinHtml = null;
function updateHandoffPin(task, d) {
  const pin = typeof document !== "undefined" ? document.querySelector("#handoff-pin") : null;
  if (!pin) return;
  const from = (task && task.handoff_from) || (d && d.handoff_from) || "";
  if (!from) {
    if (lastHandoffPinHtml !== null) { pin.innerHTML = ""; lastHandoffPinHtml = null; }
    pin.hidden = true;
    return;
  }
  pin.hidden = false;
  const html = `<details class="handoff-card"><summary><button type="button" class="linkbtn" data-goto-handoff="${esc(from)}">↩ ${esc(t("handoff.continued_from").replace("{name}", from))}</button></summary><div class="subtitle">${esc(t("handoff.continued_from_hint").replace("{name}", from))}</div></details>`;
  if (html !== lastHandoffPinHtml) { pin.innerHTML = html; lastHandoffPinHtml = html; }
}
document.querySelector("#handoff-pin")?.addEventListener("click", event => {
  const el = event.target.closest?.("[data-goto-handoff]");
  if (el) select(el.dataset.gotoHandoff);
});

function rebuildChat(opts) {
  const task = CURRENT_TASKS.get(SEL) || dlgPreviewTask;
  if (!task || !dlgData || dlgData.name !== task.name) return;
  updateHandoffPin(task, dlgData);
  const box = $("#chat");
  if (chatNearBottom(box)) dlgStickBottom = true;
  const prevHeight = box.scrollHeight, prevTop = box.scrollTop;
  if (dlgDomOk(box)) reconcileChat(task, dlgData, box);
  else box.innerHTML = chatHtml(task, dlgData);
  const newHeight = box.scrollHeight;
  if (opts && opts.forceBottom) { box.scrollTop = newHeight; dlgStickBottom = true; $("#chat-jump").hidden = true; }
  else if (opts && opts.keepPosition) box.scrollTop = Math.max(0, prevTop + (newHeight - prevHeight)); // anchor restore on prepend
  else if (opts && opts.passive) box.scrollTop = dlgStickBottom ? newHeight : Math.min(prevTop, Math.max(0, newHeight - box.clientHeight));
  else if (dlgStickBottom) box.scrollTop = newHeight;
  else { box.scrollTop = prevTop; if (newHeight > prevHeight) $("#chat-jump").hidden = false; }
}

function taskRunSettings(task) {
  const effort = task.effort;
  const oldModel = task.model === "?" ? "" : (task.model || "");
  const suffix = effort ? "-" + effort : "";
  const model = task.model_resolved || (suffix && oldModel.endsWith(suffix)
    ? oldModel.slice(0, -suffix.length) : oldModel);
  return {
    model, modelLabel: model === "default" ? t("composer.setting_default") : model || t("composer.setting_unknown"),
    effortLabel: effort == null ? t("composer.setting_unknown") : effort || t("composer.setting_default"),
  };
}

function renderChatHeader(task) {
  const settings = taskRunSettings(task);
  const parent = task.parent && CURRENT_TASKS.has(task.parent)
    ? `<button class="crumb" data-goto="${esc(task.parent)}" title="${esc(t("chat.parent"))}">↑ ${esc(task.parent)}</button>`
    : task.parent ? `<span class="pill" title="${esc(t("tree.parent_missing").replace("{parent}", task.parent))}">↑ ${esc(task.parent)}</span>` : "";
  const kids = treeModel && treeModel.byName.has(task.name) ? treeModel.byName.get(task.name).counts.total - 1 : 0;
  const stateBadge = `<span class="badge ${stateClass(task.state)}">${isLive(task.state) ? spin() + " " : ""}${esc(stateLabel(task.state, task.idle_sec))}</span>`;
  const handoffTo = task.handoff_to || dlgData?.handoff_to;
  const handoffChip = handoffTo ? `<button class="crumb" data-goto-handoff="${esc(handoffTo)}" title="${esc(t("handoff.continued_in").replace("{name}", handoffTo))}">↪ ${esc(t("handoff.continued_in").replace("{name}", handoffTo))}</button>` : "";
  const html = `<div class="ctitle">${parent}<b title="${esc(task.name)}">${esc(task.title || task.name)}</b>${stateBadge}${handoffChip}
      <span class="sp"></span>
      <button class="mini ghost" data-transfer="1">${esc(t("handoff.transfer"))}</button>
      <button class="mini ghost" data-tools="expand">${esc(t("chat.expand_all"))}</button>
      <button class="mini ghost" data-tools="collapse">${esc(t("chat.collapse_all"))}</button>
      <button class="mini ghost${showThinking ? " on" : ""}" id="btn-think" aria-pressed="${showThinking}">💭 ${esc(t("chat.thinking"))}</button></div>
    <div class="cmeta">
      <span class="pill mono" title="${esc(task.name)}">${esc(task.name)}</span>
      <span class="pill pe-${esc(task.engine)}" title="${esc(settings.modelLabel)}">${esc(task.engine)}/${esc(settings.modelLabel)}</span>
      <span class="pill">${esc(t("composer.effort_label").replace("{effort}", settings.effortLabel))}</span>
      ${kids ? `<span class="pill">${esc(t("chat.subagents").replace("{n}", kids))}</span>` : ""}
      <span class="pill">${esc(task.files)} ${esc(t("chat.files"))}</span>
      ${task.queued ? `<span class="pill warn">${esc(t("chat.queued").replace("{n}", task.queued))}</span>` : ""}
      ${task.last_activity && task.last_activity.kind ? `<span class="pill">${esc(t("chat.activity").replace("{kind}", task.last_activity.kind).replace("{age}", task.last_activity.age_sec))}</span>` : ""}
      ${task.state === "error" && task.timeout ? `<span class="pill err">${esc(t("chat.timeout").replace("{s}", task.timeout))}</span>` : ""}
      ${task.reason ? `<span class="pill err" title="${esc(task.reason)}">${esc(task.reason)}</span>` : ""}
      <span class="pill" title="${esc(task.dir)}">${esc(base(task.dir))}</span>
    </div>`;
  const paths = taskPathRows(task.paths);
  const header = html + (paths.length ? `<dl class="task-paths">${paths.map(([label, path]) =>
    `<dt>${esc(label)}</dt><dd><code>${esc(path)}</code></dd>`).join("")}</dl>` : "");
  if (header !== lastChatHeader) $("#chead").innerHTML = lastChatHeader = header;
  updateHandoffPin(task, dlgData);
}

$("#chead").addEventListener("click", event => {
  const el = event.target.closest("button");
  if (!el) return;
  if (el.dataset.tools) return setAllTools(el.dataset.tools === "expand");
  if (el.id === "btn-think") return toggleThinking();
  if (el.dataset.gotoHandoff) return select(el.dataset.gotoHandoff);
  if (el.dataset.transfer) {
    const task = CURRENT_TASKS.get(SEL) || dlgPreviewTask;
    if (task && typeof openHandoffModal === "function") return openHandoffModal(task);
    return;
  }
  if (el.dataset.goto) return select(el.dataset.goto);
});

function resetDialogState() {
  dlgData = null; dlgLastSeq = 0; dlgFirstSeq = 0; dlgRevisionHint = ""; lastHandoffPinHtml = null;
  dlgRecords.clear(); dlgRecordsMode = false; dlgCapabilities = null; dlgToolIO.clear();
  dlgStepCache = new Map(); dlgStickBottom = true; dlgActivityOpen = false;
}

async function loadThread(task, opts = {}) {
  const name = task.name;
  if (dlgTask !== task.name) {
    const cached = dialogSnapshot(name);
    dlgTask = name; dlgFull = cached?.full === true; dlgLimit = cached?.limit || DLG_PAGE;
    resetDialogState();
    dlgRevisionHint = cached?.revision || "";
    dlgPreviewTask = task;
    lastLog = "";
    dlgHasMore = false;
    $("#chat").dataset.userScrolled = "0";
    $("#chat-jump").hidden = true;
    $("#replybar").hidden = true;
    const box = $("#chat");
    while (box.childNodes?.length) box.childNodes[box.childNodes.length - 1].remove();
    box.innerHTML = `<div class="empty">${spin(t("chat.loading"))}</div>`;
  }
  renderChatHeader(task);
  if (CURRENT_TASKS.has(name)) {
    if (dlgComposerTask !== name && typeof onComposerTask === "function") {
      dlgComposerTask = name;
      onComposerTask(task);
    }
    if (typeof updateComposer === "function") updateComposer(task);
    $("#replybar").hidden = false;
    $("#btn-reply").disabled = typeof composerSending !== "undefined" && composerSending.has(name);
  }
  const fullForRequest = dlgFull, limitForRequest = dlgLimit, beforeSeq = opts.beforeSeq ?? null;
  const seqBeforeFetch = dlgLastSeq, chainStep = opts._chain || 0;
  const fetchMode = dlgFull ? "full" : String(dlgLimit);
  const modeChanged = dlgData && dlgData._fetchMode !== undefined && dlgData._fetchMode !== fetchMode && beforeSeq == null;
  if (modeChanged) { dlgRecords.clear(); dlgLastSeq = 0; dlgFirstSeq = 0; dlgRecordsMode = false; }
  let query = "/api/dialog?task=" + encodeURIComponent(name);
  if (beforeSeq != null) query += "&before=" + beforeSeq + "&limit=" + DLG_RECORDS_PAGE;
  else if (fullForRequest) query += "&full=1&limit=" + DLG_RECORDS_PAGE;
  else if (dlgData && dlgLastSeq > 0 && !modeChanged) query += "&after=" + dlgLastSeq + "&limit=" + DLG_RECORDS_PAGE;
  else query += "&limit=" + limitForRequest;
  if (dialogController && dialogQuery === query) return;
  // since= is the legacy steps-mode revalidation only; records mode polls by after=seq.
  const revision = !dlgLastSeq && beforeSeq == null && dlgData && !dlgRecordsMode && dlgData.requestQuery === query
    ? dlgData.revision || "" : "";
  const requestId = ++dialogRequestId;
  if (dialogController) dialogController.abort();
  const controller = new AbortController();
  dialogController = controller;
  dialogQuery = query;
  let d;
  try {
    d = await jget(query + (revision ? "&since=" + encodeURIComponent(revision) : ""), {signal: controller.signal});
  } catch (err) {
    if (err.name === "AbortError" || requestId !== dialogRequestId || name !== SEL) return;
    if (err.status === 404) clearDeletedSelection();
    else {
      if (!dlgData) $("#chat").innerHTML = `<div class="empty">${esc(apiErrorMessage(err))}</div>`;
      surfaceApiError(err);
    }
    return;
  } finally {
    if (dialogController === controller) dialogController = null;
  }
  if (requestId !== dialogRequestId || controller.signal.aborted || name !== SEL ||
      fullForRequest !== dlgFull || limitForRequest !== dlgLimit) return;
  clockSkew = (d.now || Date.now() / 1000) - Date.now() / 1000;
  if (d.unchanged) return;
  const pendingKey = (d.pending || []).map(p => p.sequence + "/" + (p.receipt_state || "") + (p.inflight ? "i" : "")).join(",");
  const first = !dlgData;
  const merged = mergeDialogPayload(d, {beforeSeq, replace: fullForRequest || modeChanged || undefined});
  dlgHasMore = dialogEarlierCount(merged) > 0;
  const key = [merged.revision || "", dlgLastSeq, pendingKey, merged.state || "", dlgRecords.size].join(":");
  if (key === lastLog && !first && beforeSeq == null) { dlgData = {...merged, requestQuery: query, _fetchMode: fetchMode}; return; }
  lastLog = key;
  dlgData = {...merged, requestQuery: query, _fetchMode: fetchMode};
  if (dlgData.revision) dlgRevisionHint = dlgData.revision;
  const currentTask = CURRENT_TASKS.get(name) || task;
  const updatedTask = {...currentTask, paths: d.paths || currentTask.paths,
    engine: d.engine || currentTask.engine, model: d.model || currentTask.model,
    parent: d.parent ?? currentTask.parent,
    capabilities: d.capabilities || currentTask.capabilities};
  dlgPreviewTask = updatedTask;
  renderChatHeader(updatedTask);
  if (typeof updateComposer === "function" && CURRENT_TASKS.has(name)) updateComposer(updatedTask);
  rememberDialog(updatedTask, dlgData, dlgLimit);
  rebuildChat(first ? {forceBottom: true} : opts);
  // r2: page was truncated -> keep fetching immediately until drained (bounded chain;
  // any remainder is picked up by the next poll tick). Only chain on actual progress.
  if (merged.has_more_after && dlgRecordsMode && beforeSeq == null && !fullForRequest &&
      dlgLastSeq > seqBeforeFetch && chainStep < 20)
    return loadThread(task, {...opts, _chain: chainStep + 1});
}

showThinking = (() => { try { return localStorage.getItem("agentgui_show_thinking") === "1"; } catch (_) { return false; } })();
