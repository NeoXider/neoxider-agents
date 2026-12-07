/* Doctor modal (cached, with a manual refresh button) + folder browser modal.
   Uses $/esc/spin/base/jget/jpost from util.js, t() from i18n.js, toast()/refresh() elsewhere. */

function closeModal(id) {
  $("#" + id).classList.remove("on");
}
document.addEventListener("keydown", e => {
  if (e.key === "Escape") { closeModal("m-doc"); closeModal("m-hist"); closeModal("m-browse"); }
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
    const estimate = e.usage?.windows || [];
    const refusal = e.limit_refusal;
    const refusalUntil = refusal?.until ?? refusal?.resets_at;
    const limited = refusal && (Number.isFinite(refusalUntil) ? refusalUntil > now : !d.stale);
    for (const w of windows) {
      const percent = w.used_percent ?? w.utilization;
      const expired = doctorWindowExpired(w, now);
      const used = !expired && !limited && typeof percent === "number" && Number.isFinite(percent)
        ? Math.max(0, Math.min(100, percent)) : null;
      const cls = used >= 80 ? "hi" : used >= 55 ? "mid" : "";
      const remaining = used === null ? null : 100 - used;
      const text = remaining === null ? t("doctor.no_limit_data") : Math.round(remaining) + "% " + t("doctor.remaining");
      const observed = Number.isFinite(limits.fetched_at) && limits.fetched_at > 0
        ? new Date(limits.fetched_at * 1000).toLocaleString() : "";
      const details = [used === null || limits.source === "provider" ? "" : t("doctor.recorded"),
        observed,
        expired ? t("doctor.window_expired") : doctorReset(w)].filter(Boolean).join(" · ");
      h += `<div class="doctor-limit"><div class="doctor-limit-head"><span>${doctorEsc(title + " · " + doctorWindowName(w))}</span><span>${doctorEsc(text)}</span></div>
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
