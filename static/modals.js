/* Doctor modal (cached, with a manual refresh button) + folder browser modal.
   Uses $/esc/spin/base/jget/jpost from util.js, t() from i18n.js, toast()/refresh() elsewhere. */

function closeModal(id) {
  $("#" + id).classList.remove("on");
}
document.addEventListener("keydown", e => {
  if (e.key === "Escape") { closeConfirm(false); closeModal("m-doc"); closeModal("m-hist"); closeModal("m-browse"); closeModal("m-handoff"); }
});

/* ---------- doctor (cache-first; structured data, background refresh) ---------- */
function doctorEsc(s) { const x = document.createElement("span"); x.textContent = s == null ? "" : String(s); return x.innerHTML; }
function doctorWindowName(w) { return w.label || (w.window_minutes ? (w.window_minutes % 1440 === 0 ? (w.window_minutes / 1440) + "d" : (w.window_minutes / 60) + "h") : t("doctor.window")); }
function doctorReset(w) { if (!w.resets_at) return ""; const sec = Math.max(0, Math.floor(w.resets_at - Date.now() / 1000)); if (!sec) return t("doctor.reset_soon"); const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60); return t("doctor.reset_in").replace("{time}", h + "h " + m + "m"); }
function doctorTokens(n) { if (n >= 1e9) return (n / 1e9).toFixed(1) + "B"; if (n >= 1e6) return (n / 1e6).toFixed(1) + "M"; if (n >= 1e3) return Math.round(n / 1e3) + "k"; return String(n || 0); }
function doctorWindowExpired(window, now = Date.now() / 1000) {
  return !!window.stale || (Number.isFinite(window.resets_at) && window.resets_at > 0 && window.resets_at <= now);
}
function doctorLoginLabel(row) {
  return row.engine === "claude" && (row.state === "not_logged_in" || row.login === "not logged in")
    ? t("doctor.claude_cli_signed_out") : row.login;
}
function renderDoctor(d) {
  const p = $("#doc"), engines = d.engines || [];
  const generated = Number.isFinite(d.generated_at) && d.generated_at > 0
    ? new Date(d.generated_at * 1000).toLocaleString() : "";
  const status = d.cached ? (generated ? t("doctor.checked_at").replace("{time}", generated) : t("doctor.cached"))
    : t(d.refreshing ? "doctor.checking" : "doctor.refresh_failed");
  let h = '<div class="doctor-status">' + esc(status) + (d.refreshing ? " · " + t("doctor.stale") : "") + '</div><div class="doctor-limits">';
  const engineRows = [], now = Date.now() / 1000;
  for (const e of engines) {
    const title = PROVIDERS[e.engine]?.label || e.engine;
    const limits = e.limits || {};
    const windows = limits.windows?.length ? limits.windows : [limits.primary, limits.secondary].filter(Boolean);
    const go = limits.plan_type === "OpenCode Go";
    const estimate = e.usage?.windows || [];
    const refusal = e.limit_refusal;
    const refusalUntil = refusal?.until ?? refusal?.resets_at;
    const limited = refusal && (Number.isFinite(refusalUntil) ? refusalUntil > now : !d.stale);
    for (const w of windows) {
      const percent = w.used_percent ?? w.utilization;
      const expired = doctorWindowExpired(w, now);
      const used = !expired && (!limited || go) && typeof percent === "number" && Number.isFinite(percent)
        ? Math.max(0, Math.min(100, percent)) : null;
      const cls = used >= 80 ? "hi" : used >= 55 ? "mid" : "";
      const remaining = used === null ? null : 100 - used;
      const text = remaining === null ? t("doctor.no_limit_data") : Math.round(remaining) + "% " + t("doctor.remaining");
      const observed = Number.isFinite(limits.fetched_at) && limits.fetched_at > 0
        ? new Date(limits.fetched_at * 1000).toLocaleString() : "";
      const details = [used === null || limits.source === "provider" ? "" : t("doctor.recorded"),
        observed,
        expired ? t("doctor.window_expired") : doctorReset(w)].filter(Boolean).join(" · ");
      h += `<div class="doctor-limit"><div class="doctor-limit-head"><span>${doctorEsc((go ? limits.plan_type : title) + " · " + doctorWindowName(w))}</span><span>${doctorEsc(text)}</span></div>
        ${remaining === null ? "" : '<div class="bar"><i class="' + cls + '" style="width:' + remaining + '%"></i></div>'}
        <div class="doctor-limit-meta">${doctorEsc(details)}</div></div>`;
    }
    if (limited) {
      const reset = doctorReset(refusal) || refusal.reset || "";
      h += `<div class="doctor-limit"><div class="doctor-limit-head"><span>${doctorEsc(title + " · " + t("doctor.limit_refusal"))}</span><span>${doctorEsc(t("doctor.limit_exhausted"))}</span></div>${reset ? `<div class="doctor-limit-meta">${doctorEsc(reset)}</div>` : ""}</div>`;
    }
    if (!windows.length && estimate.length) {
      h += `<div class="doctor-limit"><div class="doctor-limit-head"><span>${doctorEsc(title + " · " + t("doctor.estimate"))}</span><span>${t("doctor.no_limit_data")}</span></div>`;
      h += estimate.map(w => '<div class="doctor-limit-meta">' + doctorEsc(doctorWindowName(w) + ': ' + doctorTokens(w.input_output_tokens) + ' ' + t("doctor.input_output") + ' +' + doctorTokens(w.cache_tokens) + ' ' + t("doctor.cache")) + '</div>').join("");
      h += '<div class="doctor-note">' + doctorEsc(e.note || t("doctor.estimate_note")) + '</div></div>';
    }
    const hasLimits = limited || windows.some(w => !doctorWindowExpired(w, now) && Number.isFinite(w.used_percent ?? w.utilization));
    const state = e.state || "checking";
    const version = state === "not_installed" ? t("doctor.not_installed") : e.version || t("doctor.checking");
    const detail = [doctorLoginLabel(e), hasLimits ? "" : t("doctor.no_limit_data")].filter(Boolean).join(" · ");
    engineRows.push(`<div class="doctor-engine" title="${esc(e.note)}"><span class="doctor-dot ${esc(state)}"></span><span class="doctor-engine-name">${doctorEsc(title)}</span><span class="doctor-engine-meta">${doctorEsc(version)}</span><span class="doctor-engine-meta">${doctorEsc(detail)}</span></div>`);
  }
  h += '</div><div class="doctor-section">' + t("doctor.engines") + '</div><div class="doctor-engines">' + engineRows.join("") + '</div>';
  if (d.raw) h += '<details class="doctor-raw"><summary>' + t("doctor.show_raw") + '</summary><pre>' + doctorEsc(d.raw) + '</pre></details>';
  p.innerHTML = h;
}
let doctorRefresh = 0;
async function openDoctor(force) {
  const modal = $("#m-doc");
  modal.classList.add("on");
  const refresh = ++doctorRefresh;
  const current = () => refresh === doctorRefresh && modal.classList.contains("on");
  $("#doc-busy").innerHTML = spin();
  try {
    let d = await jget("/api/doctor" + (force ? "?force=1" : ""));
    while (current()) {
      renderDoctor(d);
      if (!d.refreshing) break;
      await new Promise(r => setTimeout(r, 1000));
      if (!current()) break;
      d = await jget("/api/doctor?cached=1");
    }
  } finally {
    if (refresh === doctorRefresh) $("#doc-busy").innerHTML = "";
  }
}
function refreshDoctor() {
  openDoctor(true);
}
async function deepDoctor() { const p = $("#doc"); $("#doc-busy").innerHTML = spin(); try { const d = await jget("/api/doctor?deep=1"); p.innerHTML += '<details class="doctor-raw" open><summary>' + t("doctor.deep_result") + '</summary><pre>' + doctorEsc(d.raw || "") + '</pre></details>'; } finally { $("#doc-busy").innerHTML = ""; } }

/* ---------- folder browser ---------- */
async function openBrowse(mode) {
  BROWSE_MODE = mode;
  $("#m-browse").classList.add("on");
  const start = mode === "pick-field" ? $("#f-dir").value || CWD
    : mode === "pick-bridge" ? $("#brg-dir").value || CWD
    : activeDir;
  await goBrowse(start);
}
async function goBrowse(path) {
  $("#br-list").innerHTML = `<div class="direntry">${spin(t("browse.loading"))}</div>`;
  const d = await jget("/api/browse?path=" + encodeURIComponent(path || ""));
  $("#br-path").value = d.path;
  $("#br-shortcuts").innerHTML = (d.shortcuts || [])
    .map(s => `<button class="mini" data-browse="${esc(s)}">${esc(base(s))}</button>`)
    .join("");
  $("#br-shortcuts").querySelectorAll("[data-browse]").forEach(button =>
    button.addEventListener("click", () => goBrowse(button.dataset.browse)));
  const parts = d.path.split("/").filter(Boolean);
  let acc = d.path.match(/^[A-Za-z]:/) ? "" : "/";
  $("#br-crumbs").innerHTML = parts
    .map((p, i) => {
      acc += i === 0 ? p : "/" + p;
      const full = acc;
      return `<span data-browse="${esc(full)}">${esc(p)}</span>${i < parts.length - 1 ? " / " : ""}`;
    })
    .join("");
  $("#br-crumbs").querySelectorAll("[data-browse]").forEach(part =>
    part.addEventListener("click", () => goBrowse(part.dataset.browse)));
  const up = d.parent ? `<div class="direntry" data-browse="${esc(d.parent)}">⬆ .. (${esc(t("browse.up"))})</div>` : "";
  $("#br-list").innerHTML =
    up +
    (d.dirs.length
      ? d.dirs
          .map(x => {
            const full = d.path.replace(/\/$/, "") + "/" + x;
            return `<div class="direntry" data-browse="${esc(full)}">📁 ${esc(x)}</div>`;
          })
          .join("")
      : `<div class="direntry" style="cursor:default;color:var(--dim)">${t("browse.no_subdirs")}</div>`);
  $("#br-list").querySelectorAll("[data-browse]").forEach(entry =>
    entry.addEventListener("click", () => goBrowse(entry.dataset.browse)));
}
/* ---------- task handoff (transfer) modal ---------- */
let hoTask = null, hoRequest = 0;
function setSelectOptions(sel, pairs) {
  if (!sel) return;
  const previous = sel.value;
  sel.replaceChildren(...pairs.map(([value, label]) => {
    const o = document.createElement("option");
    o.value = value; o.textContent = label;
    return o;
  }));
  sel.value = pairs.some(p => p[0] === previous) ? previous : "";
}
function handoffModelPairs(engine) {
  const details = (typeof modelDetails !== "undefined" && modelDetails[engine]) || [];
  const ids = details.length ? details.map(d => d && d.id).filter(Boolean)
    : (((PROVIDERS || {})[engine] || {}).models || []).map(String);
  return [["", t("form.auto")], ...ids.map(id => [id, id])];
}
function handoffEffortPairs(engine, model) {
  const details = (typeof modelDetails !== "undefined" && modelDetails[engine]) || [];
  const found = details.find(d => d && d.id === model);
  const modes = found && found.effort_source === "cli-advertised" && (found.efforts || []).length
    ? found.efforts : (((PROVIDERS || {})[engine] || {}).efforts || []);
  return [["", t("form.auto")], ...modes.map(m => [m, m])];
}
async function populateHandoffModels(engine) {
  const request = ++hoRequest;
  const modelSel = $("#ho-model"), effortSel = $("#ho-effort");
  if (!modelSel || !effortSel) return;
  setSelectOptions(modelSel, handoffModelPairs(engine));
  setSelectOptions(effortSel, handoffEffortPairs(engine, modelSel.value));
  try {
    const data = await jget("/api/models?engine=" + encodeURIComponent(engine));
    if (request !== hoRequest || $("#ho-engine")?.value !== engine) return;
    if (typeof modelDetails !== "undefined") modelDetails[engine] = data.details || (data.models || []).map(id => ({id: String(id)}));
    if (data.models && data.models.length) setSelectOptions(modelSel, [["", t("form.auto")], ...data.models.map(id => [String(id), String(id)])]);
    else setSelectOptions(modelSel, handoffModelPairs(engine));
    setSelectOptions(effortSel, handoffEffortPairs(engine, modelSel.value));
  } catch (_) { /* provider fallbacks already shown */ }
}
function updateHandoffGating() {
  const live = !!(hoTask && isLive(hoTask.state));
  const wrap = $("#ho-stop-wrap"), stop = $("#ho-stop"), hint = $("#ho-stop-hint"), submit = $("#btn-ho-submit");
  if (wrap) wrap.hidden = !live;
  if (hint) { hint.hidden = !live; if (live) hint.textContent = t("handoff.stop_hint"); }
  if (submit) submit.disabled = live && !(stop && stop.checked);
}
function openHandoffModal(task) {
  if (!task) return;
  hoTask = task;
  const modal = $("#m-handoff");
  if (modal) modal.classList.add("on");
  const err = $("#ho-error"); if (err) err.textContent = "";
  const stop = $("#ho-stop"); if (stop) stop.checked = false;
  const messages = $("#ho-messages"); if (messages) messages.value = "30";
  const name = $("#ho-name"); if (name) name.value = "";
  const message = $("#ho-message"); if (message) message.value = "";
  const engines = (typeof ENGINES !== "undefined" && ENGINES.length ? ENGINES : Object.keys(PROVIDERS || {}));
  const engineSel = $("#ho-engine");
  setSelectOptions(engineSel, engines.map(e => [e, (PROVIDERS || {})[e]?.label || e]));
  if (engineSel) engineSel.value = engines.includes(task.engine) ? task.engine : (engines[0] || "");
  updateHandoffGating();
  populateHandoffModels(engineSel?.value || task.engine || "");
}
function buildHandoffBody() {
  const body = {task: hoTask.name, engine: $("#ho-engine")?.value || hoTask.engine || ""};
  const model = $("#ho-model")?.value || "";
  if (model) body.model = model;
  const effort = $("#ho-effort")?.value || "";
  if (effort) body.effort = effort;
  const name = ($("#ho-name")?.value || "").trim();
  if (name) body.name = name;
  const messages = parseInt($("#ho-messages")?.value || "30", 10);
  body.messages = Number.isFinite(messages) && messages > 0 ? messages : 30;
  const message = ($("#ho-message")?.value || "").trim();
  if (message) body.message = message;
  body.stop_source = !!(isLive(hoTask.state) && $("#ho-stop")?.checked);
  return body;
}
async function submitHandoff() {
  if (!hoTask) return;
  if (isLive(hoTask.state) && !$("#ho-stop")?.checked) return;
  const submit = $("#btn-ho-submit");
  if (submit) submit.disabled = true;
  const errBox = $("#ho-error");
  try {
    const r = await jpost("/api/task/handoff", buildHandoffBody());
    if (!r || r.error) throw new Error((r && r.error) || "handoff failed");
    if (typeof toast === "function") toast("success", t("handoff.started"), r.task || hoTask.name);
    closeModal("m-handoff");
    if (r.task) {
      try { await refresh(); } catch (_) { /* select below still guarded */ }
      if (typeof CURRENT_TASKS !== "undefined" && CURRENT_TASKS.has(r.task)) select(r.task);
    }
  } catch (err) {
    if (errBox) errBox.textContent = apiErrorMessage(err);
    if (typeof err === "object" && err) err.reported = true;
  } finally {
    updateHandoffGating();
  }
}

/* ---------- storage panel ---------- */
const STORAGE_KINDS = ["baselines", "raw_logs", "activity", "journals", "leftovers"];
let storagePreviewBody = null;
function fmtBytes(n) {
  n = Number(n) || 0;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (Math.abs(n) >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return (i ? n.toFixed(1) : String(Math.round(n))) + " " + units[i];
}
function storageKindsMap(d) {
  if (!d || typeof d !== "object") return null;
  for (const key of ["kinds", "by_kind", "kind_bytes", "sizes"])
    if (d[key] && typeof d[key] === "object") return d[key];
  return null;
}
function storageKindOf(d, kind) {
  const map = storageKindsMap(d), v = map ? map[kind] : null;
  if (typeof v === "number") return {files: 0, bytes: v};
  if (!v || typeof v !== "object") return {files: 0, bytes: 0};
  return {files: Number(v.files ?? v.count ?? v.n ?? 0) || 0,
    bytes: Number(v.bytes ?? v.size ?? v.total_bytes ?? 0) || 0};
}
function storageKindKeys(d) {
  const map = storageKindsMap(d);
  const extra = map ? Object.keys(map).filter(k => !STORAGE_KINDS.includes(k)) : [];
  return [...STORAGE_KINDS, ...extra];
}
function storageTasksCount(d) {
  if (!d) return 0;
  const tasks = d.tasks ?? d.task_count;
  if (typeof tasks === "number") return tasks;
  return Number(tasks?.count ?? tasks?.total ?? 0) || 0;
}
function renderStorage(d) {
  const body = $("#storage-body");
  if (!body || !d || typeof d !== "object") return;
  const rows = storageKindKeys(d).map(kind => {
    const {files, bytes} = storageKindOf(d, kind);
    // PERF keeps dialog journals by default (the kept record of a task): journals start
    // UNCHECKED with a hint; the user may still choose them explicitly.
    const checked = kind === "journals" ? "" : " checked";
    const hint = kind === "journals" ? ` <span class="subtitle">${esc(t("storage.journals_kept"))}</span>` : "";
    return `<tr><td><label class="chk"><input type="checkbox" class="storage-kind" value="${esc(kind)}"${checked}> ${esc(t("storage.kind_" + kind))}</label>${hint}</td><td>${files}</td><td>${esc(fmtBytes(bytes))}</td></tr>`;
  }).join("");
  const total = d.total_bytes != null ? Number(d.total_bytes) || 0
    : storageKindKeys(d).reduce((n, k) => n + storageKindOf(d, k).bytes, 0);
  body.innerHTML = `<table class="storage-table"><thead><tr><th>${esc(t("storage.kind"))}</th><th>${esc(t("storage.files"))}</th><th>${esc(t("storage.size"))}</th></tr></thead><tbody>${rows}
    <tr><td><b>${esc(t("storage.total"))}</b></td><td></td><td><b>${esc(fmtBytes(total))}</b></td></tr></tbody></table>
    <p class="subtitle">${esc(t("storage.tasks"))}: ${storageTasksCount(d)}</p>`;
  const daysInput = $("#storage-days");
  const days = Number(d.older_than_days) || 0;
  if (daysInput && document.activeElement !== daysInput) daysInput.value = String(days);
  const state = $("#storage-autoclean-state");
  if (state) state.textContent = days > 0
    ? t("storage.autoclean_on").replace("{days}", days) : t("storage.autoclean_off");
  const chatDaysInput = $("#storage-chat-days");
  if (chatDaysInput && document.activeElement !== chatDaysInput && d.chat_retention_days != null) {
    chatDaysInput.value = String(d.chat_retention_days);
  }
  updateStorageFreeGate();
}
async function loadStorage() {
  // Report can take minutes on huge stores: show loading + disable actions while in
  // flight (non-blocking for the rest of the UI), always restore in finally.
  const body = $("#storage-body"), refreshBtn = $("#btn-storage-refresh"), freeBtn = $("#btn-storage-free");
  if (body) body.innerHTML = `<span class="empty">${spin(t("storage.loading_report"))}</span>`;
  if (refreshBtn) refreshBtn.disabled = true;
  if (freeBtn) freeBtn.disabled = true;
  try {
    const d = await jget("/api/storage");
    renderStorage(d);
    return d;
  } catch (err) {
    if (body) body.innerHTML = `<span class="empty">${esc(apiErrorMessage(err))}</span>`;
  } finally {
    if (refreshBtn) refreshBtn.disabled = false;
    updateStorageFreeGate();
  }
}
function storageCheckedKinds() {
  try {
    const all = [...document.querySelectorAll(".storage-kind")];
    return {sawBoxes: all.length > 0, boxes: all.filter(c => c.checked).map(c => c.value)};
  } catch (_) { return {sawBoxes: false, boxes: []}; }
}
/* QA LOW r8: zero kinds checked must NOT fall through to the server/PERF default set --
   disable Free-space (and re-enable on any check); previewStorageFree also refuses. */
function updateStorageFreeGate() {
  const btn = $("#btn-storage-free");
  if (!btn) return;
  const {sawBoxes, boxes} = storageCheckedKinds();
  btn.disabled = sawBoxes && boxes.length === 0;
}
function storageFreeBody(dryRun) {
  const body = {dry_run: !!dryRun};
  const {sawBoxes, boxes} = storageCheckedKinds();
  // Default (no checkbox state) EXCLUDES journals; an explicit journals check is
  // honored because its checked value lands in boxes. Zero-checked never reaches
  // here from the UI (button gated); if it does, kinds stays omitted only in the
  // no-checkbox-DOM fallback.
  if (sawBoxes) { if (boxes.length) body.kinds = boxes; }
  else body.kinds = STORAGE_KINDS.filter(k => k !== "journals");
  const days = parseInt($("#storage-days")?.value || "0", 10);
  if (Number.isFinite(days) && days > 0) body.older_than = days;
  return body;
}
function storagePreviewText(d) {
  const bytes = d?.total_bytes ?? d?.bytes ?? (typeof d?.freed === "number" ? d.freed : d?.freed?.bytes) ??
    (d ? storageKindKeys(d).reduce((n, k) => n + storageKindOf(d, k).bytes, 0) : 0);
  return t("storage.preview").replace("{bytes}", fmtBytes(bytes)).replace("{tasks}", storageTasksCount(d));
}
async function previewStorageFree() {
  const {sawBoxes, boxes} = storageCheckedKinds();
  if (sawBoxes && boxes.length === 0) return; // gated: no kinds selected, send nothing
  storagePreviewBody = storageFreeBody(true);
  const preview = $("#storage-preview"), confirmBtn = $("#btn-storage-confirm");
  try {
    const d = await jpost("/api/storage/free", storagePreviewBody);
    if (d && d.error) throw new Error(d.error);
    if (preview) { preview.hidden = false; preview.textContent = storagePreviewText(d); }
    if (confirmBtn) confirmBtn.hidden = false;
  } catch (err) {
    if (preview) { preview.hidden = false; preview.textContent = apiErrorMessage(err); }
  }
}
async function confirmStorageFree() {
  const body = {...(storagePreviewBody || storageFreeBody(false)), dry_run: false};
  const preview = $("#storage-preview"), confirmBtn = $("#btn-storage-confirm");
  try {
    const d = await jpost("/api/storage/free", body);
    if (d && d.error) throw new Error(d.error);
    const freed = (typeof d?.freed === "number" ? d.freed : d?.freed?.bytes) ?? d?.total_bytes ?? d?.bytes;
    if (preview) { preview.hidden = false; preview.textContent = t("storage.freed").replace("{bytes}", fmtBytes(freed || 0)); }
    if (confirmBtn) confirmBtn.hidden = true;
    await loadStorage();
  } catch (err) {
    if (preview) { preview.hidden = false; preview.textContent = apiErrorMessage(err); }
  }
}
async function saveStorageAutoclean() {
  let days = parseInt($("#storage-days")?.value || "0", 10);
  if (!Number.isFinite(days) || days < 0) days = 0;
  const state = $("#storage-autoclean-state");
  try {
    const d = await jpost("/api/storage/autoclean", {days});
    if (d && d.error) throw new Error(d.error);
    const saved = Number(d?.older_than_days ?? d?.days ?? days) || 0;
    if (state) state.textContent = t("storage.autoclean_saved") + " · " +
      (saved > 0 ? t("storage.autoclean_on").replace("{days}", saved) : t("storage.autoclean_off"));
  } catch (err) {
    if (state) state.textContent = apiErrorMessage(err);
  }
}
async function saveChatRetention() {
  const input = $("#storage-chat-days");
  if (!input.value || !input.reportValidity()) return;
  const state = $("#storage-chat-retention-state");
  try {
    await jpost("/api/storage/chat-retention", {days: input.valueAsNumber});
    state.textContent = t("storage.autoclean_saved");
  } catch (err) {
    state.textContent = apiErrorMessage(err);
  }
}
function onEl(id, event, fn) {
  const el = typeof $ === "function" ? $("#" + id) : null;
  if (el && el.addEventListener) el.addEventListener(event, fn);
}
onEl("btn-ho-submit", "click", () => { submitHandoff(); });
onEl("ho-stop", "change", updateHandoffGating);
onEl("ho-engine", "change", () => { populateHandoffModels($("#ho-engine")?.value || ""); });
onEl("ho-model", "change", () => {
  setSelectOptions($("#ho-effort"), handoffEffortPairs($("#ho-engine")?.value || "", $("#ho-model")?.value || ""));
});
onEl("storage-body", "change", updateStorageFreeGate);
onEl("btn-storage-refresh", "click", () => { loadStorage(); });
onEl("btn-storage-free", "click", () => { previewStorageFree(); });
onEl("btn-storage-confirm", "click", () => { confirmStorageFree(); });
onEl("btn-storage-autoclean", "click", () => { saveStorageAutoclean(); });
onEl("btn-storage-chat-retention", "click", saveChatRetention);

/* Generic in-page confirmation for destructive actions: resolves true/false. */
let _confirmResolve = null;
function openConfirm({title, text, okLabel = null, cancelLabel = null} = {}) {
  return new Promise(resolve => {
    _confirmResolve = resolve;
    $("#confirm-title").textContent = title || "";
    $("#confirm-text").textContent = text || "";
    $("#btn-confirm-ok").textContent = okLabel || t("confirm.ok");
    $("#btn-confirm-cancel").textContent = cancelLabel || t("confirm.cancel");
    $("#m-confirm").classList.add("on");
    $("#btn-confirm-cancel").focus({preventScroll: true});
  });
}
function closeConfirm(value) {
  closeModal("m-confirm");
  if (_confirmResolve) { const resolve = _confirmResolve; _confirmResolve = null; resolve(value); }
}
onEl("btn-confirm-ok", "click", () => closeConfirm(true));
onEl("btn-confirm-cancel", "click", () => closeConfirm(false));
onEl("btn-confirm-close", "click", () => closeConfirm(false));

async function chooseBrowsed() {
  const path = $("#br-path").value;
  if (BROWSE_MODE === "add-project") {
    const r = await jpost("/api/project", { dir: path });
    if (r.error) toast("error", t("toast.not_added"), r.error);
    else {
      activeDir = path;
      toast("success", t("toast.project_added"), base(path));
    }
    setTimeout(refresh, 300);
  } else if (BROWSE_MODE === "pick-bridge") {
    $("#brg-dir").value = path;
  } else {
    $("#f-dir").value = path;
  }
  closeModal("m-browse");
}
