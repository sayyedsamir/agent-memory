const state = {
  tab: "overview",
  memoryKind: "profile",
  selectedSessionId: null,
  scope: { actor: "", project: "" },
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];

function hideAlert() {
  $("#alert").classList.add("hidden");
}

function setLoading(on) {
  document.body.classList.toggle("loading", on);
}

async function api(path, options = {}) {
  const params = new URLSearchParams();
  if (state.scope.actor) params.set("actor", state.scope.actor);
  if (state.scope.project) params.set("project", state.scope.project);
  const scopedPath = params.toString()
    ? `${path}${path.includes("?") ? "&" : "?"}${params.toString()}`
    : path;
  const res = await fetch(scopedPath, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = data?.error?.message || res.statusText;
    throw new Error(msg);
  }
  return data;
}

function showAlert(message, { error = false } = {}) {
  const el = $("#alert");
  el.textContent = message;
  el.classList.toggle("error", error);
  el.classList.remove("hidden");
}

function renderStats(container, entries) {
  container.innerHTML = entries
    .map(([label, value]) => `<dt>${label}</dt><dd>${escapeHtml(String(value ?? "—"))}</dd>`)
    .join("");
}

function escapeHtml(text) {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function renderCategoryTags(categories) {
  if (!categories?.length) return "";
  return `<div class="tag-row">${categories
    .map((c) => `<span class="tag">${escapeHtml(c)}</span>`)
    .join("")}</div>`;
}

function renderEventTypeBadges(types) {
  if (!types?.length) return "";
  return `<div class="badge-row">${types
    .map((t) => `<span class="event-type ${escapeHtml(t)}">${escapeHtml(t)}</span>`)
    .join("")}</div>`;
}

function renderMemoryCell(record) {
  const display = record.display_text || record.text || "";
  const context = record.context && record.context !== display
    ? `<div class="memory-context">${escapeHtml(record.context)}</div>`
    : "";
  return `<div class="memory-text">${escapeHtml(display)}</div>${context}${renderCategoryTags(record.categories)}`;
}

async function loadOverview() {
  hideAlert();
  const data = await api("/api/overview");
  const spool = data.spool || {};
  const agentcore = data.agentcore || {};
  const scope = data.scope || {};

  renderStats($("#overview-spool dl"), [
    ["Pending", spool.pending],
    ["Acked", spool.acked],
    ["Dead-lettered", spool.dead_lettered],
    ["Size", `${spool.size_bytes} bytes`],
  ]);
  renderStats($("#overview-agentcore dl"), [
    ["Reachable", agentcore.reachable ? "yes" : "no"],
    ["Principal", agentcore.principal || "—"],
    ["Error", agentcore.error || "—"],
  ]);
  renderStats($("#overview-scope dl"), [
    ["Actor", scope.actor_id],
    ["Project", scope.project_id],
  ]);

  if (data.drainer_hint) showAlert(data.drainer_hint);

  const entries = data.dead_letter || [];
  const tbody = $("#overview-dead-letter tbody");
  if (!entries.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty">No dead-lettered entries</td></tr>`;
  } else {
    tbody.innerHTML = entries
      .map(
        (e) => `<tr>
          <td class="mono">${escapeHtml(e.event_id)}<br><span class="hint">${escapeHtml(e.event_type)}</span></td>
          <td>${escapeHtml(e.stream)}</td>
          <td class="mono">${escapeHtml(e.session_id)}</td>
          <td>${e.attempt_count}</td>
          <td>${escapeHtml(e.last_error || "—")}</td>
          <td>${escapeHtml(e.dead_letter_at)}</td>
        </tr>`
      )
      .join("");
  }

  const preview = data.injection_preview || {};
  const pre = $("#overview-injection pre");
  pre.textContent =
    preview.formatted_block ||
    preview.block ||
    `(no injection — status: ${preview.status})`;
}

async function loadMemories() {
  hideAlert();
  const query = $("#memory-query").value.trim();
  const params = new URLSearchParams({ kind: state.memoryKind });
  if (query) params.set("query", query);
  const data = await api(`/api/memories?${params.toString()}`);
  if (data.error) showAlert(`${data.error.code}: ${data.error.message}`, { error: true });

  const tbody = $("#memories-table tbody");
  const records = data.records || [];
  if (!records.length) {
    tbody.innerHTML = `<tr><td colspan="3" class="empty">No memories found</td></tr>`;
    return;
  }
  tbody.innerHTML = records
    .map((r) => {
      const id = r.memory_id || "";
      const rawText = r.text || "";
      return `<tr>
        <td class="mono">${escapeHtml(id)}</td>
        <td>${renderMemoryCell(r)}</td>
        <td>
          <button class="action-btn" data-edit="${escapeHtml(id)}" data-content="${escapeAttr(rawText)}">Edit</button>
          <button class="action-btn danger" data-delete="${escapeHtml(id)}">Delete</button>
        </td>
      </tr>`;
    })
    .join("");
}

function escapeAttr(text) {
  return text.replace(/"/g, "&quot;").replace(/\n/g, "&#10;");
}

async function loadSessions() {
  hideAlert();
  const since = $("#audit-since").value;
  const hideNoise = $("#audit-hide-noise").checked;
  const params = new URLSearchParams();
  if (since) params.set("since", since);
  params.set("hide_noise", hideNoise ? "true" : "false");
  const data = await api(`/api/audit/sessions?${params.toString()}`);
  if (data.error) showAlert(`${data.error.code}: ${data.error.message}`, { error: true });

  const countEl = $("#session-count");
  const sessions = data.sessions || [];
  countEl.textContent = sessions.length
    ? `${sessions.length} session(s)${data.total_events ? ` from ${data.total_events} audit events` : ""}`
    : "";

  const list = $("#session-list");
  if (!sessions.length) {
    list.innerHTML = `<li class="empty">No sessions in this window${hideNoise ? " (try disabling hook filter)" : ""}</li>`;
    return;
  }
  list.innerHTML = sessions
    .map(
      (s) => `<li data-session="${escapeHtml(s.session_id)}" class="${s.session_id === state.selectedSessionId ? "selected" : ""}${s.is_noise ? " noise" : ""}">
        <div class="mono session-id">${escapeHtml(s.session_id.slice(0, 8))}…</div>
        <div class="session-preview">${escapeHtml(s.preview || "—")}</div>
        ${renderEventTypeBadges(s.event_types)}
        <div class="session-meta">${s.event_count} events · ${escapeHtml(s.last_at || "?")}${s.harness ? ` · ${escapeHtml(s.harness)}` : ""}</div>
      </li>`
    )
    .join("");
}

async function loadSessionDetail(sessionId) {
  state.selectedSessionId = sessionId;
  $("#session-title").textContent = sessionId;
  $("#session-export").disabled = !sessionId;
  const data = await api(`/api/audit/sessions/${encodeURIComponent(sessionId)}`);
  if (data.error) showAlert(`${data.error.code}: ${data.error.message}`, { error: true });

  const timeline = $("#session-timeline");
  const events = data.events || [];
  if (!events.length) {
    timeline.innerHTML = `<li class="empty">No events for this session</li>`;
    return;
  }
  timeline.innerHTML = events
    .map((e) => {
      const harness = e.harness ? `<span class="harness-badge">${escapeHtml(e.harness)}</span>` : "";
      const payload = e.payload ? `<pre class="event-payload">${escapeHtml(JSON.stringify(e.payload, null, 2))}</pre>` : "";
      return `<li>
        <span class="event-type ${escapeHtml(e.event_type)}">${escapeHtml(e.event_type)}</span>
        ${harness}
        <span class="mono">${escapeHtml(e.timestamp || "?")}</span>
        <div class="event-summary">${escapeHtml(e.summary)}</div>
        ${payload}
      </li>`;
    })
    .join("");
  loadSessions();
}

async function loadConfig() {
  const data = await api("/api/config");
  renderStats($("#config-details dl"), [
    ["Memory ARN", data.memory_arn],
    ["Region", data.aws_region],
    ["Actor", data.scope?.actor_id],
    ["Project", data.scope?.project_id],
    ["Preferences strategy", data.strategies?.preferences || "—"],
    ["Semantic strategy", data.strategies?.semantic || "—"],
    ["Summary strategy", data.strategies?.summary || "—"],
    ["Project root", data.project_root],
  ]);

  const tbody = $("#config-harnesses tbody");
  tbody.innerHTML = (data.harnesses || [])
    .map(
      (h) => `<tr>
        <td>${escapeHtml(h.name)}</td>
        <td>${h.detected_on_path ? "yes" : "no"}</td>
        <td>${h.installed_in_project ? "yes" : "no"}</td>
      </tr>`
    )
    .join("");
}

async function refreshActiveTab() {
  setLoading(true);
  try {
    if (state.tab === "overview") await loadOverview();
    else if (state.tab === "memories") await loadMemories();
    else if (state.tab === "sessions") await loadSessions();
    else if (state.tab === "config") await loadConfig();
  } catch (err) {
    showAlert(err.message || String(err), { error: true });
  } finally {
    setLoading(false);
  }
}

function switchTab(name) {
  state.tab = name;
  $$(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  $$(".panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${name}`));
  refreshActiveTab();
}

function initTabs() {
  $$(".tab").forEach((tab) => {
    tab.addEventListener("click", () => switchTab(tab.dataset.tab));
  });
}

function initMemories() {
  $$(".kind").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.memoryKind = btn.dataset.kind;
      $$(".kind").forEach((b) => b.classList.toggle("active", b === btn));
      loadMemories();
    });
  });
  $("#memory-search").addEventListener("submit", (e) => {
    e.preventDefault();
    loadMemories();
  });
  $("#memory-refresh").addEventListener("click", loadMemories);

  $("#pin-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const content = $("#pin-content").value.trim();
    const tagsRaw = $("#pin-tags").value.trim();
    const tags = tagsRaw ? tagsRaw.split(",").map((t) => t.trim()).filter(Boolean) : undefined;
    const scope = $("#pin-scope").value;
    try {
      await api("/api/memories/pin", {
        method: "POST",
        body: JSON.stringify({ content, tags, scope }),
      });
      $("#pin-content").value = "";
      $("#pin-tags").value = "";
      showAlert("Memory pinned.");
      loadMemories();
    } catch (err) {
      showAlert(err.message, { error: true });
    }
  });

  $("#memories-table").addEventListener("click", async (e) => {
    const editBtn = e.target.closest("[data-edit]");
    const deleteBtn = e.target.closest("[data-delete]");
    if (editBtn) {
      $("#edit-memory-id").value = editBtn.dataset.edit;
      $("#edit-content").value = editBtn.dataset.content.replace(/&#10;/g, "\n");
      $("#edit-dialog").showModal();
    }
    if (deleteBtn) {
      if (!confirm("Delete this memory?")) return;
      try {
        await api(`/api/memories/${encodeURIComponent(deleteBtn.dataset.delete)}`, {
          method: "DELETE",
        });
        showAlert("Memory deleted.");
        loadMemories();
      } catch (err) {
        showAlert(err.message, { error: true });
      }
    }
  });

  $("#edit-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const memoryId = $("#edit-memory-id").value;
    const content = $("#edit-content").value;
    try {
      await api(`/api/memories/${encodeURIComponent(memoryId)}`, {
        method: "PATCH",
        body: JSON.stringify({ content }),
      });
      $("#edit-dialog").close();
      showAlert("Memory updated.");
      loadMemories();
    } catch (err) {
      showAlert(err.message, { error: true });
    }
  });
}

function initSessions() {
  $("#sessions-refresh").addEventListener("click", loadSessions);
  $("#audit-since").addEventListener("change", () => {
    loadSessions();
    if (state.selectedSessionId) loadSessionDetail(state.selectedSessionId);
  });
  $("#audit-hide-noise").addEventListener("change", loadSessions);
  $("#session-list").addEventListener("click", (e) => {
    const li = e.target.closest("[data-session]");
    if (!li) return;
    loadSessionDetail(li.dataset.session);
  });
  $("#session-export").addEventListener("click", async () => {
    if (!state.selectedSessionId) return;
    try {
      const data = await api(
        `/api/audit/sessions/${encodeURIComponent(state.selectedSessionId)}/export`
      );
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `session-${state.selectedSessionId}.json`;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch (err) {
      showAlert(err.message, { error: true });
    }
  });
}

function initScope() {
  $("#scope-apply").addEventListener("click", () => {
    state.scope.actor = $("#scope-actor").value.trim();
    state.scope.project = $("#scope-project").value.trim();
    refreshActiveTab();
  });
}

document.addEventListener("DOMContentLoaded", () => {
  initTabs();
  initMemories();
  initSessions();
  initScope();
  refreshActiveTab();
});
