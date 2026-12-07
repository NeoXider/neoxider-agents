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
const DLG_STORAGE_BUDGET = 512 * 1024; // UTF-16 code units, shared across the tab's snapshots
const dlgScope = document.documentElement.dataset.dialogScope;
let lastLiveSnapshot = {name: "", at: 0};

function dialogSnapshots() {
  try {
    const stored = JSON.parse(sessionStorage.getItem(DLG_STORAGE_KEY));
    if (dlgScope && stored?.scope === dlgScope && Array.isArray(stored.entries)) return stored.entries;
  } catch (_) { /* storage unavailable */ }
  return [];
}

function dialogSnapshot(name) {
  return dialogSnapshots().find(entry => entry.task?.name === name && entry.data?.name === name &&
    Array.isArray(entry.data.steps) && typeof entry.data.revision === "string" &&
    Number.isInteger(entry.limit) && entry.limit >= DLG_PAGE && entry.limit <= 1000);
}

function rememberDialog(task, data, limit) {
  if (!dlgScope || !data.revision) return;
  try {
    const live = isLive(data.state);
    const now = Date.now();
    if (live && lastLiveSnapshot.name === task.name && now - lastLiveSnapshot.at < 5000) return;
    if (live) lastLiveSnapshot = {name: task.name, at: now};
    const prefix = '{"scope":' + JSON.stringify(dlgScope) + ',"entries":[';
    const entry = JSON.stringify({task, data, limit, full: dlgFull});
    let snapshot = prefix + entry;
    if (snapshot.length + 2 > DLG_STORAGE_BUDGET) return;
    for (const previous of dialogSnapshots().filter(item => item.task?.name !== task.name).slice(0, 5)) {
      const item = JSON.stringify(previous);
      if (snapshot.length + item.length + 3 > DLG_STORAGE_BUDGET) break;
      snapshot += "," + item;
    }
    sessionStorage.setItem(DLG_STORAGE_KEY, snapshot + "]}");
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

function toolBody(b, id) {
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

/* Consecutive thinking blocks share one thin marker; the text is in the DOM only when shown. */
function renderThinking(texts, id) {
  const shown = showThinking || shownThoughts.has(id);
  return `<div class="think${shown ? " shown" : ""}" data-thid="${esc(id)}">
    <button class="think-h" type="button" data-toggle-think aria-expanded="${shown}">💭 ${esc(t(shown ? "chat.thinking_shown" : "chat.thinking_hidden"))}</button>
    ${shown ? `<div class="think-b">${esc(texts.join("\n\n"))}</div>` : ""}</div>`;
}

function renderPrompt(st, task) {
  const id = `${task.name}:${st.i}:p`;
  const long = st.prompt.length > PROMPT_PREVIEW && !fullPrompts.has(id);
  const who = st.prompt_label === "ANSWER" ? t("chat.you") : st.i === 0 || st.kind === "run" ? t("chat.task_prompt") : st.kind;
  return `<div class="msg user"><div class="who">${esc(who)}</div>
    <div class="bubble${long ? " clipped" : ""}">${md(long ? st.prompt.slice(0, PROMPT_PREVIEW) + "…" : st.prompt)}</div>
    ${long ? `<button class="linkbtn" data-full-prompt="${esc(id)}">${esc(t("chat.show_all").replace("{n}", st.prompt.length.toLocaleString()))}</button>` : ""}</div>`;
}

function renderStep(task, st, isLastLive) {
  const dur = isLastLive && st.epoch
    ? `<span class="dur" data-t0live="${st.epoch}">${esc(st.duration || "")}</span>`
    : (st.duration ? `<span class="dur">${esc(st.duration)}</span>` : "");
  let h = `<div class="step-sep" role="separator"><span>${esc(st.kind)}${st.ts ? " · " + esc(st.ts) : ""}</span>${dur}</div>`;
  if (st.prompt) h += renderPrompt(st, task);
  const agent = [], tools = [];
  let thoughts = [], thoughtId = "", toolGroupIndex = -1;
  const flush = () => {
    if (thoughts.length) agent.push(renderThinking(thoughts, thoughtId));
    thoughts = [];
  };
  for (let j = 0; j < st.blocks.length; j++) {
    const b = st.blocks[j], id = `${task.name}:${st.i}:${j}`;
    if (b.type === "thinking") {
      if (!thoughts.length) thoughtId = id;
      thoughts.push(b.text || "");
      continue;
    }
    flush();
    if (b.type === "tool") {
      // a call that never reported back in a step that is over did not "keep running"
      const shown = b.status === "running" && !isLastLive ? Object.assign({}, b, {status: ""}) : b;
      dlgBlocks.set(id, shown);
      if (!tools.length) {
        toolGroupIndex = agent.length;
        agent.push("");
      }
      tools.push([shown, id]);
    } else if (b.type === "system") {
      agent.push(`<div class="sysnote" role="note">⚠ ${esc(b.text)}</div>`);
    } else {
      const trunc = b.truncated ? `<button class="linkbtn" data-show-whole>… ${esc(t("chat.truncated"))}</button>` : "";
      agent.push(`<div class="bubble">${md(b.text, id, b.truncated)}</div>${trunc}`);
    }
  }
  flush();
  if (tools.length) agent[toolGroupIndex] = renderToolGroup(tools, `${task.name}:${st.i}`);
  if (agent.length) h += `<div class="msg agent"><div class="who">${esc(t("chat.assistant"))}</div>${agent.join("")}</div>`;
  return h;
}

function renderPending(pending) {
  if (!pending || !pending.length) return "";
  return pending.map(p => `<div class="msg user pending">
      <div class="who">${esc(t(p.delivery_status === "unknown" ? "composer.unknown" : p.inflight ? "chat.pending_inflight" : "chat.pending"))} · #${esc(p.sequence)}${p.id ? " · " + esc(p.id.slice(0, 8)) : ""}${p.receipt_state ? " · " + esc(p.receipt_state) : ""}</div>
      <div class="bubble">${md(p.text)}${p.truncated ? "…" : ""}</div></div>`).join("");
}

function renderOutcome(o) {
  if (!o || !o.state) return "";
  const parts = [t("chat.outcome").replace("{state}", stateLabel(o.state))];
  if (o.exit !== "" && o.exit !== undefined && o.exit !== null) parts.push(t("chat.exit_code").replace("{code}", o.exit));
  if (o.reason) parts.push(o.reason);
  return `<div class="sysnote outcome ${stateClass(o.state)}" role="note">${esc(parts.join(" · "))}</div>`;
}

/* ---- interaction (delegated on #chat: survives every rebuild) ---- */
function toggleTool(box) {
  const id = box.dataset.tid, open = !box.classList.contains("open");
  box.classList.toggle("open", open);
  box.querySelector(".tool-h").setAttribute("aria-expanded", open);
  if (open) expandedTools.add(id);
  else expandedTools.delete(id);
  const b = dlgBlocks.get(id);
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
  if (!dlgHasMore || dlgLoadingEarlier || dlgFull || dlgLimit >= 1000) return;
  const task = SEL ? CURRENT_TASKS.get(SEL) : null;
  if (!task) return;
  dlgLoadingEarlier = true;
  dlgLimit = Math.min(dlgLimit + DLG_PAGE, 1000);
  lastLog = "";
  const btn = $("#chat [data-load-earlier]");
  if (btn) btn.innerHTML = spin(t("chat.loading"));
  loadThread(task, {keepPosition: true}).finally(() => { dlgLoadingEarlier = false; });
}

$("#chat").addEventListener("toggle", event => {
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
});

function chatNearBottom(box) {
  return box.scrollTop + box.clientHeight > box.scrollHeight - 60;
}
$("#chat").addEventListener("scroll", () => {
  const box = $("#chat");
  if (chatNearBottom(box)) $("#chat-jump").hidden = true;
  if (box.scrollTop < 40 && dlgHasMore && !dlgLoadingEarlier && box.dataset.userScrolled === "1") loadEarlier();
}, {passive: true});
["wheel", "touchmove", "keydown"].forEach(kind =>
  $("#chat").addEventListener(kind, () => { $("#chat").dataset.userScrolled = "1"; }, {passive: true}));
$("#chat-jump").addEventListener("click", () => {
  const box = $("#chat");
  box.scrollTop = box.scrollHeight;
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

function chatHtml(task, d) {
  dlgBlocks = new Map();
  const live = isLive(d.state);
  let html = "";
  if (d.has_more && !dlgFull) {
    html += `<div class="earlier">${dlgLimit < 1000 ? `<button class="mini" data-load-earlier>${esc(t("chat.load_earlier").replace("{n}", d.offset))}</button>` : ""}
      <button class="mini ghost" data-show-whole>${esc(t("chat.show_whole").replace("{n}", d.total_steps))}</button></div>`;
  }
  html += d.steps.length
    ? d.steps.map(st => renderStep(task, st, live && st.i === d.steps[d.steps.length - 1].i)).join("")
    : "";
  if (d.partial_reply) html += `<div class="msg agent"><div class="who">${esc(t("chat.saved_reply_fragment"))}</div>
    <div class="bubble">${md(d.partial_reply)}</div></div>`;
  if (d.activity?.length) {
    html += `<section class="chat-activity"><h3>${esc(t("chat.activity_log"))}</h3><ul>${d.activity.slice().reverse().map(row => {
      const when = new Date(row.epoch * 1000);
      const time = Number.isFinite(when.getTime()) ? `<time datetime="${esc(when.toISOString())}">${esc(when.toLocaleString())}</time>` : "";
      return `<li>${time} ${esc(row.detail)}</li>`;
    }).join("")}</ul></section>`;
  }
  if (!d.steps.length && !d.partial_reply && !d.activity?.length) {
    html += `<div class="empty">${esc(t(live ? "chat.waiting_first" : "chat.empty_thread"))}</div>`;
  }
  if (live && d.steps.length) html += `<div class="typing" aria-live="polite">${spin(t("chat.agent_working"))}</div>`;
  html += renderPending(d.pending);
  if (!live) html += renderOutcome(d.outcome);
  return html;
}

function rebuildChat(opts) {
  const task = CURRENT_TASKS.get(SEL) || dlgPreviewTask;
  if (!task || !dlgData || dlgData.name !== task.name) return;
  const box = $("#chat");
  const near = chatNearBottom(box);
  const prevHeight = box.scrollHeight, prevTop = box.scrollTop;
  box.innerHTML = chatHtml(task, dlgData);
  if (opts && opts.keepPosition) box.scrollTop = prevTop + (box.scrollHeight - prevHeight);
  else if (opts && opts.forceBottom) box.scrollTop = box.scrollHeight;
  else if (near && !(opts && opts.passive)) box.scrollTop = box.scrollHeight;
  else if (opts && opts.passive) box.scrollTop = prevTop;
  else $("#chat-jump").hidden = false;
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
  const html = `<div class="ctitle">${parent}<b title="${esc(task.name)}">${esc(task.title || task.name)}</b>${stateBadge}
      <span class="sp"></span>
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
}

$("#chead").addEventListener("click", event => {
  const el = event.target.closest("button");
  if (!el) return;
  if (el.dataset.tools) return setAllTools(el.dataset.tools === "expand");
  if (el.id === "btn-think") return toggleThinking();
  if (el.dataset.goto) return select(el.dataset.goto);
});

async function loadThread(task, opts) {
  const name = task.name;
  if (dlgTask !== task.name) {
    const cached = dialogSnapshot(name);
    dlgTask = name; dlgFull = cached?.full === true; dlgLimit = cached?.limit || DLG_PAGE; dlgData = cached?.data || null;
    dlgPreviewTask = task;
    lastLog = cached?.data.revision || "";
    dlgHasMore = !!dlgData?.has_more;
    $("#chat").dataset.userScrolled = "0";
    $("#chat-jump").hidden = true;
    $("#replybar").hidden = true;
    if (dlgData) rebuildChat({forceBottom: true});
    else $("#chat").innerHTML = `<div class="empty">${spin(t("chat.loading"))}</div>`;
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
  const fullForRequest = dlgFull, limitForRequest = dlgLimit;
  const query = "/api/dialog?task=" + encodeURIComponent(name) +
    (fullForRequest ? "&full=1" : "&limit=" + limitForRequest);
  if (dialogController && dialogQuery === query) return;
  const revision = dlgData?.revision && dlgData.requestQuery === query ? dlgData.revision : "";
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
  dlgHasMore = !!d.has_more;
  const pendingKey = (d.pending || []).map(p => p.sequence + "/" + (p.receipt_state || "") + (p.inflight ? "i" : "")).join(",");
  const key = d.revision || [d.mtime, d.log_size, d.state, d.offset, d.total_steps, dlgFull, dlgLimit, pendingKey].join(":");
  if (key === lastLog) return;
  const first = !dlgData;
  lastLog = key;
  dlgData = {...d, requestQuery: query};
  const currentTask = CURRENT_TASKS.get(name) || task;
  const updatedTask = {...currentTask, paths: d.paths || currentTask.paths};
  dlgPreviewTask = updatedTask;
  renderChatHeader(updatedTask);
  rememberDialog(updatedTask, dlgData, dlgLimit);
  rebuildChat(first ? {forceBottom: true} : opts);
}

showThinking = (() => { try { return localStorage.getItem("agentgui_show_thinking") === "1"; } catch (_) { return false; } })();
