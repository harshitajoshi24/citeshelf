/* Main application controller for CiteShelf. */

import { apiRequest, streamQuery } from "./api.js";
import { escapeHtml, formatBytes, formatNumber, renderCitedMarkdown, showToast } from "./ui.js";
import { SourceViewer } from "./viewer.js";

const ROLE_RANK = { viewer: 1, editor: 2, owner: 3 };

const state = {
  user: null,
  workspaces: [],
  activeWorkspaceId: null,
  activeRole: "viewer",
  activeView: "chat",
  documents: [],
  jobs: [],
  conversations: [],
  activeConversationId: null,
  messages: [],
  members: [],
  viewerOpen: true,
  streamController: null,
  pollTimer: null,
  setViewerOpen(open) {
    this.viewerOpen = open;
    const shell = document.getElementById("app-shell");
    const toggleBtn = document.getElementById("btn-toggle-viewer");
    shell.classList.toggle("viewer-hidden", !open);
    toggleBtn.textContent = open ? "Hide Source Pane" : "Show Source Pane";
  },
};

const viewer = new SourceViewer(state);

const el = (id) => document.getElementById(id);

function initTheme() {
  const saved = window.localStorage.getItem("citeshelf_theme") || "dark";
  document.documentElement.setAttribute("data-theme", saved);
}

function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme");
  const next = current === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  window.localStorage.setItem("citeshelf_theme", next);
}

/* --- Auth --- */

let authMode = "login";

function setAuthMode(mode) {
  authMode = mode;
  el("tab-login").classList.toggle("active", mode === "login");
  el("tab-register").classList.toggle("active", mode === "register");
  el("auth-name-field").hidden = mode !== "register";
  el("auth-submit").textContent = mode === "register" ? "Create account" : "Sign in";
  el("auth-password").setAttribute("autocomplete", mode === "register" ? "new-password" : "current-password");
  el("auth-error").hidden = true;
}

function showAuthError(message) {
  const box = el("auth-error");
  box.textContent = message;
  box.hidden = false;
}

async function handleAuthSubmit(event) {
  event.preventDefault();
  el("auth-error").hidden = true;
  const email = el("auth-email").value.trim();
  const password = el("auth-password").value;
  const name = el("auth-name").value.trim();

  try {
    if (authMode === "register") {
      if (name.length < 2) return showAuthError("Please enter your name.");
      await apiRequest("/api/auth/register", { method: "POST", body: { name, email, password } });
    } else {
      await apiRequest("/api/auth/login", { method: "POST", body: { email, password } });
    }
    await bootAuthenticated();
  } catch (err) {
    showAuthError(err.message);
  }
}

async function loginDemo(email, password) {
  el("auth-error").hidden = true;
  try {
    await apiRequest("/api/auth/login", { method: "POST", body: { email, password } });
    await bootAuthenticated();
  } catch (err) {
    showAuthError(err.message);
  }
}

async function handleLogout() {
  stopPolling();
  try {
    await apiRequest("/api/auth/logout", { method: "POST" });
  } catch {
    // Ignore logout errors when session already expired.
  }
  state.user = null;
  state.workspaces = [];
  state.activeWorkspaceId = null;
  el("app-shell").hidden = true;
  el("auth-screen").hidden = false;
}

/* --- Boot & Workspace Loading --- */

async function boot() {
  initTheme();
  bindGlobalEvents();
  try {
    const readiness = await apiRequest("/api/ready");
    el("demo-login-box").hidden = !readiness.demo_seeded;
  } catch {
    el("demo-login-box").hidden = true;
  }

  try {
    await bootAuthenticated();
  } catch {
    el("auth-screen").hidden = false;
    el("app-shell").hidden = true;
  }
}

async function bootAuthenticated() {
  const me = await apiRequest("/api/auth/me");
  state.user = me.user;
  el("user-display-name").textContent = me.user.name;
  el("engine-label").textContent = `Engine: ${me.engine.llm}`;
  el("dropzone-sub").textContent =
    `or click to browse · Max ${me.limits.max_upload_mb} MB per file · Indexed asynchronously with page citations`;

  const wsData = await apiRequest("/api/workspaces");
  state.workspaces = wsData.workspaces || [];

  el("auth-screen").hidden = true;
  el("app-shell").hidden = false;

  if (window.innerWidth <= 960) {
    state.setViewerOpen(false);
  } else {
    state.setViewerOpen(true);
  }

  if (state.workspaces.length) {
    const savedWs = window.localStorage.getItem("citeshelf_ws");
    const target = state.workspaces.find((w) => w.id === savedWs) || state.workspaces[0];
    renderWorkspaceSelect();
    await selectWorkspace(target.id);
  }
}

function renderWorkspaceSelect() {
  el("workspace-select").innerHTML = state.workspaces
    .map((w) => `<option value="${escapeHtml(w.id)}">${escapeHtml(w.name)}</option>`)
    .join("");
}

async function selectWorkspace(workspaceId) {
  state.activeWorkspaceId = workspaceId;
  window.localStorage.setItem("citeshelf_ws", workspaceId);
  el("workspace-select").value = workspaceId;

  const ws = state.workspaces.find((w) => w.id === workspaceId);
  state.activeRole = ws?.role || "viewer";
  el("user-display-role").textContent = `${state.activeRole} role`;
  el("active-role-badge").textContent = state.activeRole;

  state.activeConversationId = null;
  state.messages = [];
  await Promise.all([loadDocuments(), loadConversations(), loadMembers(), loadUsage()]);

  const readyDoc = state.documents.find((d) => d.status === "ready");
  if (readyDoc) {
    await viewer.openDocument(readyDoc.id, 1, "");
    if (window.innerWidth <= 960) state.setViewerOpen(false);
  } else {
    viewer.currentDoc = null;
    viewer.pages = [];
    viewer.render();
  }
  renderChat();
}

/* --- Views --- */

function switchView(view) {
  state.activeView = view;
  const titles = {
    chat: "Ask Workspace",
    documents: "Documents & Ingestion",
    team: "Team & RBAC",
    usage: "Usage & Quotas",
  };
  el("topbar-title").textContent = titles[view] || "CiteShelf";

  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === view);
  });
  ["chat", "documents", "team", "usage"].forEach((name) => {
    el(`view-${name}`).hidden = name !== view;
  });

  closeMobileSidebar();

  if (view === "documents") loadDocuments();
  if (view === "team") loadMembers();
  if (view === "usage") loadUsage();
}

function closeMobileSidebar() {
  el("sidebar").classList.remove("open");
  el("mobile-backdrop").hidden = true;
}

/* --- Documents & Polling --- */

async function loadDocuments() {
  const wsId = state.activeWorkspaceId;
  if (!wsId) return;

  const [docData, jobData] = await Promise.all([
    apiRequest(`/api/workspaces/${wsId}/documents`),
    apiRequest(`/api/workspaces/${wsId}/jobs`),
  ]);

  state.documents = docData.documents || [];
  state.jobs = jobData.jobs || [];
  el("nav-doc-count").textContent = state.documents.length;
  viewer.syncDocumentOptions(state.documents);
  syncChatScopeOptions(state.documents);
  renderDocuments();
  renderJobs();

  const hasActiveJobs = state.documents.some((d) => d.status === "queued" || d.status === "processing");
  if (hasActiveJobs) {
    startPolling();
  } else {
    stopPolling();
  }
}

function startPolling() {
  if (state.pollTimer) return;
  state.pollTimer = window.setInterval(() => {
    if (state.activeWorkspaceId) loadDocuments().catch(() => {});
  }, 1500);
}

function stopPolling() {
  if (state.pollTimer) {
    window.clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

function syncChatScopeOptions(documents) {
  const sel = el("chat-doc-scope");
  if (!sel) return;
  const previous = sel.value;
  const ready = documents.filter((d) => d.status === "ready");
  sel.innerHTML =
    `<option value="">All ready documents (${ready.length})</option>` +
    ready
      .map(
        (d) =>
          `<option value="${escapeHtml(d.id)}" ${d.id === previous ? "selected" : ""}>${escapeHtml(d.title)}</option>`
      )
      .join("");
}

function renderDocuments() {
  const canEdit = ROLE_RANK[state.activeRole] >= ROLE_RANK.editor;
  el("dropzone").hidden = !canEdit;

  const wrap = el("documents-table-wrap");
  if (!state.documents.length) {
    wrap.innerHTML = `<div class="empty-state">No documents uploaded yet. Drop a PDF or Markdown file above to start indexing.</div>`;
    return;
  }

  wrap.innerHTML = `
    <table class="data-table">
      <thead>
        <tr>
          <th>Document</th>
          <th>Status</th>
          <th>Pages</th>
          <th>Chunks</th>
          <th>Size</th>
          <th style="text-align:right;">Actions</th>
        </tr>
      </thead>
      <tbody>
        ${state.documents
          .map((d) => {
            const badgeClass = `badge-${d.status}`;
            const progressHtml =
              d.status === "queued" || d.status === "processing"
                ? `<div class="doc-sub">${escapeHtml(d.job_stage || d.status)} (${d.job_progress || 0}%)</div>
                   <div class="progress-track"><div class="progress-fill" style="width:${d.job_progress || 10}%"></div></div>`
                : d.error_message
                  ? `<div class="doc-sub" style="color:var(--danger);">${escapeHtml(d.error_message)}</div>`
                  : "";
            return `
              <tr>
                <td>
                  <div class="doc-title-cell">${escapeHtml(d.title)}</div>
                  <div class="doc-sub">${escapeHtml(d.filename)}</div>
                </td>
                <td>
                  <span class="badge ${badgeClass}">${escapeHtml(d.status)}</span>
                  ${progressHtml}
                </td>
                <td class="doc-sub">${d.page_count}</td>
                <td class="doc-sub">${d.chunk_count}</td>
                <td class="doc-sub">${formatBytes(d.byte_size)}</td>
                <td style="text-align:right;">
                  <div style="display:inline-flex;gap:6px;">
                    <button class="btn btn-sm" data-open-doc="${escapeHtml(d.id)}" ${d.status !== "ready" ? "disabled" : ""}>View</button>
                    ${canEdit && d.status === "failed" ? `<button class="btn btn-sm" data-retry-doc="${escapeHtml(d.id)}">Retry</button>` : ""}
                    ${canEdit ? `<button class="btn btn-danger btn-sm" data-delete-doc="${escapeHtml(d.id)}">Delete</button>` : ""}
                  </div>
                </td>
              </tr>
            `;
          })
          .join("")}
      </tbody>
    </table>
  `;

  wrap.querySelectorAll("[data-open-doc]").forEach((btn) => {
    btn.addEventListener("click", () => viewer.openDocument(btn.dataset.openDoc, 1, ""));
  });
  wrap.querySelectorAll("[data-retry-doc]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await apiRequest(`/api/workspaces/${state.activeWorkspaceId}/documents/${btn.dataset.retryDoc}/retry`, {
          method: "POST",
        });
        showToast("Re-queued document for ingestion.", "success");
        await loadDocuments();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  });
  wrap.querySelectorAll("[data-delete-doc]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!window.confirm("Delete this document and its indexed chunks?")) return;
      try {
        await apiRequest(`/api/workspaces/${state.activeWorkspaceId}/documents/${btn.dataset.deleteDoc}`, {
          method: "DELETE",
        });
        showToast("Document deleted.", "success");
        await loadDocuments();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  });
}

function renderJobs() {
  const wrap = el("jobs-table-wrap");
  if (!state.jobs.length) {
    wrap.innerHTML = `<div class="empty-state">No ingestion jobs recorded yet.</div>`;
    return;
  }

  wrap.innerHTML = `
    <table class="data-table">
      <thead>
        <tr>
          <th>Document</th>
          <th>Stage</th>
          <th>Progress</th>
          <th>Attempts</th>
          <th>Status</th>
        </tr>
      </thead>
      <tbody>
        ${state.jobs
          .slice(0, 10)
          .map(
            (j) => `
            <tr>
              <td>
                <div class="doc-title-cell">${escapeHtml(j.title)}</div>
                <div class="doc-sub">${escapeHtml(j.filename)}</div>
              </td>
              <td class="doc-sub">${escapeHtml(j.stage)}</td>
              <td class="doc-sub">${j.progress_pct}%</td>
              <td class="doc-sub">${j.attempts}/${j.max_attempts}</td>
              <td><span class="badge badge-${j.status === "completed" ? "ready" : j.status === "running" ? "processing" : j.status}">${escapeHtml(j.status)}</span></td>
            </tr>
          `
          )
          .join("")}
      </tbody>
    </table>
  `;
}

async function uploadFiles(fileList) {
  const wsId = state.activeWorkspaceId;
  if (!wsId || !fileList?.length) return;

  for (const file of Array.from(fileList)) {
    const form = new FormData();
    form.append("file", file);
    try {
      await apiRequest(`/api/workspaces/${wsId}/documents`, { method: "POST", body: form });
      showToast(`Queued '${file.name}' for ingestion.`, "success");
    } catch (err) {
      showToast(`${file.name}: ${err.message}`, "error");
    }
  }
  await loadDocuments();
}

/* --- Conversations & Streaming Chat --- */

async function loadConversations() {
  const wsId = state.activeWorkspaceId;
  if (!wsId) return;
  const data = await apiRequest(`/api/workspaces/${wsId}/conversations`);
  state.conversations = data.conversations || [];
  renderConversationList();
}

function renderConversationList() {
  const list = el("conversation-list");
  if (!state.conversations.length) {
    list.innerHTML = `<div class="doc-sub" style="padding:6px;">No threads yet</div>`;
    return;
  }
  list.innerHTML = state.conversations
    .map(
      (c) =>
        `<div class="conv-row ${c.id === state.activeConversationId ? "active" : ""}">
          <button type="button" class="conv-item" data-conv-id="${escapeHtml(c.id)}">${escapeHtml(c.title)}</button>
          <button type="button" class="conv-del-btn" data-del-conv="${escapeHtml(c.id)}" title="Delete thread">×</button>
        </div>`
    )
    .join("");
  list.querySelectorAll("[data-conv-id]").forEach((btn) => {
    btn.addEventListener("click", () => openConversation(btn.dataset.convId));
  });
  list.querySelectorAll("[data-del-conv]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const cid = btn.dataset.delConv;
      try {
        await apiRequest(`/api/workspaces/${state.activeWorkspaceId}/conversations/${cid}`, {
          method: "DELETE",
        });
        if (state.activeConversationId === cid) {
          state.activeConversationId = null;
          state.messages = [];
          renderChat();
        }
        await loadConversations();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  });
}

async function openConversation(conversationId) {
  const wsId = state.activeWorkspaceId;
  const data = await apiRequest(`/api/workspaces/${wsId}/conversations/${conversationId}`);
  state.activeConversationId = conversationId;
  state.messages = data.messages || [];
  switchView("chat");
  renderConversationList();
  renderChat();
}

function renderChat() {
  const container = el("chat-messages");
  if (!state.messages.length) {
    const suggestions = [
      "What is the target acknowledgement time for a SEV-1 incident?",
      "How are passwords and session tokens protected?",
      "What are the permissions for Owner, Editor, and Viewer roles?",
      "What happens when the ingestion queue depth exceeds 500 jobs?",
    ];
    container.innerHTML = `
      <div class="chat-empty">
        <h2>Ask questions grounded in your docs</h2>
        <p>Every answer streams live with hybrid BM25 + vector retrieval and exact clickable page citations.</p>
        <div class="prompt-grid">
          ${suggestions.map((q) => `<button type="button" class="prompt-card" data-prompt="${escapeHtml(q)}">${escapeHtml(q)}</button>`).join("")}
        </div>
      </div>
    `;
    container.querySelectorAll("[data-prompt]").forEach((btn) => {
      btn.addEventListener("click", () => {
        el("chat-input").value = btn.dataset.prompt;
        sendQuestion(btn.dataset.prompt);
      });
    });
    return;
  }

  container.innerHTML = state.messages
    .map((msg, idx) => renderMessageHtml(msg, idx))
    .join("");

  container.querySelectorAll("[data-citation-index]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const msgEl = btn.closest("[data-msg-idx]");
      const msg = state.messages[Number(msgEl.dataset.msgIdx)];
      const citation = (msg.citations || []).find((c) => String(c.index) === btn.dataset.citationIndex);
      if (citation) {
        viewer.openDocument(citation.document_id, citation.page_number, citation.quote);
      }
    });
  });

  container.querySelectorAll("[data-source-card]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const msgEl = btn.closest("[data-msg-idx]");
      const msg = state.messages[Number(msgEl.dataset.msgIdx)];
      const citation = (msg.citations || [])[Number(btn.dataset.sourceCard)];
      if (citation) {
        viewer.openDocument(citation.document_id, citation.page_number, citation.quote);
      }
    });
  });

  container.scrollTop = container.scrollHeight;
}

function renderMessageHtml(msg, idx) {
  if (msg.role === "user") {
    return `
      <div class="message-row user" data-msg-idx="${idx}">
        <div class="message-bubble">${escapeHtml(msg.content)}</div>
      </div>
    `;
  }

  const citations = msg.citations || [];
  const bodyHtml = renderCitedMarkdown(msg.content, citations);
  const cursor = msg.streaming ? `<span class="stream-cursor"></span>` : "";

  const sourcesHtml = citations.length
    ? `<div class="sources-strip">
        ${citations
          .map(
            (c, cIdx) => `
              <button type="button" class="source-card" data-source-card="${cIdx}">
                <div class="source-card-head">
                  <span>[${c.index}] ${escapeHtml(c.title)}</span>
                  <span class="source-card-meta">p.${c.page_number}</span>
                </div>
                <div class="source-card-quote">${escapeHtml(c.quote)}</div>
              </button>
            `
          )
          .join("")}
      </div>`
    : "";

  const metaHtml = !msg.streaming && msg.model
    ? `<div class="message-meta">
        <span>model: ${escapeHtml(msg.model)}</span>
        <span>tokens: ${formatNumber(msg.prompt_tokens)} in / ${formatNumber(msg.completion_tokens)} out</span>
        <span>latency: ${msg.latency_ms} ms</span>
      </div>`
    : "";

  return `
    <div class="message-row assistant" data-msg-idx="${idx}">
      <div class="message-bubble">
        <div class="message-content">${bodyHtml}${cursor}</div>
        ${sourcesHtml}
        ${metaHtml}
      </div>
    </div>
  `;
}

async function sendQuestion(rawQuestion) {
  const question = rawQuestion.trim();
  if (!question || state.streamController) return;

  el("chat-input").value = "";
  el("chat-input").style.height = "auto";
  switchView("chat");

  state.messages.push({ role: "user", content: question });
  const assistantMsg = {
    role: "assistant",
    content: "",
    citations: [],
    streaming: true,
    model: null,
    prompt_tokens: 0,
    completion_tokens: 0,
    latency_ms: 0,
  };
  state.messages.push(assistantMsg);
  renderChat();

  const controller = new AbortController();
  state.streamController = controller;
  el("btn-send").disabled = true;
  el("btn-stop-stream").hidden = false;

  const scopedDocId = el("chat-doc-scope")?.value || "";
  const queryBody = {
    question,
    conversation_id: state.activeConversationId,
    document_ids: scopedDocId ? [scopedDocId] : null,
    top_k: 5,
  };

  try {
    const activeIdx = state.messages.length - 1;
    const patchActiveMessage = () => {
      const container = el("chat-messages");
      const node = container.querySelector(`[data-msg-idx="${activeIdx}"]`);
      if (!node) {
        renderChat();
        return;
      }
      const temp = document.createElement("div");
      temp.innerHTML = renderMessageHtml(assistantMsg, activeIdx);
      const updated = temp.firstElementChild;
      if (!updated) return;
      updated.querySelectorAll("[data-citation-index]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const citation = (assistantMsg.citations || []).find(
            (c) => String(c.index) === btn.dataset.citationIndex
          );
          if (citation) viewer.openDocument(citation.document_id, citation.page_number, citation.quote);
        });
      });
      updated.querySelectorAll("[data-source-card]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const citation = (assistantMsg.citations || [])[Number(btn.dataset.sourceCard)];
          if (citation) viewer.openDocument(citation.document_id, citation.page_number, citation.quote);
        });
      });
      node.replaceWith(updated);
      container.scrollTop = container.scrollHeight;
    };

    await streamQuery(
      `/api/workspaces/${state.activeWorkspaceId}/query/stream`,
      queryBody,
      {
        onMeta: (meta) => {
          state.activeConversationId = meta.conversation_id;
          assistantMsg.model = meta.model;
          assistantMsg.citations = meta.citations || [];
          patchActiveMessage();
        },
        onToken: (tok) => {
          assistantMsg.content += tok.text || "";
          const contentEl = el("chat-messages").querySelector(
            `[data-msg-idx="${activeIdx}"] .message-content`
          );
          if (contentEl) {
            contentEl.innerHTML =
              renderCitedMarkdown(assistantMsg.content, assistantMsg.citations) +
              `<span class="stream-cursor"></span>`;
            contentEl.querySelectorAll("[data-citation-index]").forEach((btn) => {
              btn.addEventListener("click", () => {
                const citation = (assistantMsg.citations || []).find(
                  (c) => String(c.index) === btn.dataset.citationIndex
                );
                if (citation) viewer.openDocument(citation.document_id, citation.page_number, citation.quote);
              });
            });
            el("chat-messages").scrollTop = el("chat-messages").scrollHeight;
          } else {
            patchActiveMessage();
          }
        },
        onDone: (done) => {
          assistantMsg.streaming = false;
          assistantMsg.model = done.model;
          assistantMsg.prompt_tokens = done.prompt_tokens;
          assistantMsg.completion_tokens = done.completion_tokens;
          assistantMsg.latency_ms = done.latency_ms;
          patchActiveMessage();
        },
        onError: (err) => {
          assistantMsg.streaming = false;
          assistantMsg.content += `\n\nError: ${err.detail || "Generation failed."}`;
          patchActiveMessage();
        },
      },
      controller.signal
    );
    await Promise.all([loadConversations(), loadUsage()]);
  } catch (err) {
    assistantMsg.streaming = false;
    if (err.name === "AbortError") {
      assistantMsg.content = assistantMsg.content || "Generation stopped.";
    } else {
      assistantMsg.content = err.message;
      showToast(err.message, "error");
    }
    renderChat();
  } finally {
    state.streamController = null;
    el("btn-send").disabled = false;
    el("btn-stop-stream").hidden = true;
  }
}

/* --- Team & RBAC --- */

async function loadMembers() {
  const wsId = state.activeWorkspaceId;
  if (!wsId) return;
  const data = await apiRequest(`/api/workspaces/${wsId}/members`);
  state.members = data.members || [];
  el("nav-member-count").textContent = state.members.length;

  const isOwner = state.activeRole === "owner";
  el("invite-card").hidden = !isOwner;
  el("audit-card").hidden = !isOwner;

  const wrap = el("members-table-wrap");
  wrap.innerHTML = `
    <table class="data-table">
      <thead>
        <tr>
          <th>Member</th>
          <th>Email</th>
          <th>Role</th>
          ${isOwner ? `<th style="text-align:right;">Manage</th>` : ""}
        </tr>
      </thead>
      <tbody>
        ${state.members
          .map(
            (m) => `
            <tr>
              <td class="doc-title-cell">${escapeHtml(m.name)}</td>
              <td class="doc-sub">${escapeHtml(m.email)}</td>
              <td>
                ${
                  isOwner
                    ? `<select class="select" style="width:110px;padding:4px 6px;" data-role-select="${escapeHtml(m.id)}">
                        <option value="viewer" ${m.role === "viewer" ? "selected" : ""}>Viewer</option>
                        <option value="editor" ${m.role === "editor" ? "selected" : ""}>Editor</option>
                        <option value="owner" ${m.role === "owner" ? "selected" : ""}>Owner</option>
                       </select>`
                    : `<span class="badge badge-role">${escapeHtml(m.role)}</span>`
                }
              </td>
              ${
                isOwner
                  ? `<td style="text-align:right;">
                      <button class="btn btn-danger btn-sm" data-remove-member="${escapeHtml(m.id)}" ${m.id === state.user?.id ? "disabled" : ""}>Remove</button>
                     </td>`
                  : ""
              }
            </tr>
          `
          )
          .join("")}
      </tbody>
    </table>
  `;

  if (isOwner) {
    wrap.querySelectorAll("[data-role-select]").forEach((sel) => {
      sel.addEventListener("change", async () => {
        try {
          await apiRequest(`/api/workspaces/${wsId}/members/${sel.dataset.roleSelect}`, {
            method: "PATCH",
            body: { role: sel.value },
          });
          showToast("Member role updated.", "success");
          await loadMembers();
        } catch (err) {
          showToast(err.message, "error");
          await loadMembers();
        }
      });
    });

    wrap.querySelectorAll("[data-remove-member]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await apiRequest(`/api/workspaces/${wsId}/members/${btn.dataset.removeMember}`, {
            method: "DELETE",
          });
          showToast("Member removed.", "success");
          await loadMembers();
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });

    const audit = await apiRequest(`/api/workspaces/${wsId}/audit`);
    const auditWrap = el("audit-table-wrap");
    const events = audit.events || [];
    auditWrap.innerHTML = events.length
      ? `
        <table class="data-table">
          <thead><tr><th>Action</th><th>Actor</th><th>Time (UTC)</th></tr></thead>
          <tbody>
            ${events
              .slice(0, 15)
              .map(
                (ev) => `
                <tr>
                  <td class="doc-sub">${escapeHtml(ev.action)}</td>
                  <td>${escapeHtml(ev.user_name || ev.user_email || "System")}</td>
                  <td class="doc-sub">${escapeHtml(ev.created_at)}</td>
                </tr>
              `
              )
              .join("")}
          </tbody>
        </table>
      `
      : `<div class="empty-state">No audit events recorded.</div>`;
  }
}

/* --- Usage & Quotas --- */

async function loadUsage() {
  const wsId = state.activeWorkspaceId;
  if (!wsId) return;
  const data = await apiRequest(`/api/workspaces/${wsId}/usage`);
  const u = data.usage;

  el("quota-hint").textContent = `Quota today: ${formatNumber(u.today_tokens)} / ${formatNumber(u.daily_token_quota)} tokens`;
  el("quota-summary-label").textContent = `${formatNumber(u.today_tokens)} / ${formatNumber(u.daily_token_quota)} tokens (${u.quota_used_pct}%)`;
  el("quota-bar-fill").style.width = `${u.quota_used_pct}%`;

  const kpis = [
    ["Documents", `${u.ready_documents}/${u.documents}`, "ready / total"],
    ["Pages Indexed", formatNumber(u.pages_indexed), formatBytes(u.storage_bytes)],
    ["Search Chunks", formatNumber(u.chunks_indexed), "BM25 + Vector"],
    ["Queries Run", formatNumber(u.queries_run), `${u.avg_query_latency_ms} ms avg`],
    ["Total Tokens", formatNumber(u.total_tokens), `${formatNumber(u.prompt_tokens)} in · ${formatNumber(u.completion_tokens)} out`],
    ["Estimated Cost", `$${Number(u.estimated_cost_usd).toFixed(4)}`, data.engine.llm],
  ];

  el("usage-kpis").innerHTML = kpis
    .map(
      ([label, value, sub]) => `
        <div class="kpi-card">
          <div class="kpi-label">${escapeHtml(label)}</div>
          <div class="kpi-value">${escapeHtml(value)}</div>
          <div class="kpi-sub">${escapeHtml(sub)}</div>
        </div>
      `
    )
    .join("");

  const chart = el("usage-chart");
  const days = u.recent_days || [];
  if (!days.length) {
    chart.innerHTML = `<div class="empty-state" style="width:100%;">No usage data yet.</div>`;
    return;
  }
  const maxTokens = Math.max(1, ...days.map((d) => d.tokens));
  chart.innerHTML = days
    .map((d) => {
      const pct = Math.max(4, Math.round((d.tokens / maxTokens) * 100));
      return `
        <div class="bar-col" title="${escapeHtml(d.day)}: ${formatNumber(d.tokens)} tokens">
          <div class="bar-fill" style="height:${pct}%"></div>
          <div class="bar-label">${escapeHtml(d.day.slice(5))}</div>
        </div>
      `;
    })
    .join("");
}

/* --- Events --- */

function bindGlobalEvents() {
  el("tab-login").addEventListener("click", () => setAuthMode("login"));
  el("tab-register").addEventListener("click", () => setAuthMode("register"));
  el("auth-form").addEventListener("submit", handleAuthSubmit);
  el("btn-demo-owner").addEventListener("click", () => loginDemo("demo@citeshelf.dev", "CiteShelf2026!"));
  el("btn-demo-viewer").addEventListener("click", () => loginDemo("viewer@citeshelf.dev", "Viewer2026!"));
  el("btn-logout").addEventListener("click", handleLogout);
  el("btn-theme-toggle").addEventListener("click", toggleTheme);

  el("workspace-select").addEventListener("change", (e) => selectWorkspace(e.target.value));
  el("btn-new-workspace").addEventListener("click", () => {
    el("workspace-modal").hidden = false;
    el("ws-name").focus();
  });
  el("btn-cancel-ws").addEventListener("click", () => {
    el("workspace-modal").hidden = true;
  });
  el("workspace-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const data = await apiRequest("/api/workspaces", {
        method: "POST",
        body: { name: el("ws-name").value.trim(), description: el("ws-desc").value.trim() },
      });
      state.workspaces.push(data.workspace);
      renderWorkspaceSelect();
      el("workspace-modal").hidden = true;
      el("workspace-form").reset();
      showToast("Workspace created.", "success");
      await selectWorkspace(data.workspace.id);
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  el("btn-mobile-menu").addEventListener("click", () => {
    el("sidebar").classList.add("open");
    el("mobile-backdrop").hidden = false;
  });
  el("mobile-backdrop").addEventListener("click", closeMobileSidebar);

  el("btn-toggle-viewer").addEventListener("click", () => state.setViewerOpen(!state.viewerOpen));
  el("btn-close-viewer").addEventListener("click", () => state.setViewerOpen(false));

  el("btn-new-chat").addEventListener("click", () => {
    state.activeConversationId = null;
    state.messages = [];
    switchView("chat");
    renderConversationList();
    renderChat();
    el("chat-input").focus();
  });

  el("chat-form").addEventListener("submit", (e) => {
    e.preventDefault();
    sendQuestion(el("chat-input").value);
  });
  el("chat-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendQuestion(el("chat-input").value);
    }
  });
  el("chat-input").addEventListener("input", (e) => {
    e.target.style.height = "auto";
    e.target.style.height = `${Math.min(e.target.scrollHeight, 140)}px`;
  });
  el("btn-stop-stream").addEventListener("click", () => {
    if (state.streamController) state.streamController.abort();
  });

  // Drag & drop upload
  const dropzone = el("dropzone");
  const fileInput = el("file-input");
  dropzone.addEventListener("click", () => fileInput.click());
  dropzone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropzone.classList.add("dragover");
  });
  dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragover");
    uploadFiles(e.dataTransfer?.files);
  });
  fileInput.addEventListener("change", (e) => {
    uploadFiles(e.target.files);
    fileInput.value = "";
  });
  el("btn-refresh-docs").addEventListener("click", loadDocuments);

  el("add-member-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiRequest(`/api/workspaces/${state.activeWorkspaceId}/members`, {
        method: "POST",
        body: { email: el("member-email").value.trim(), role: el("member-role").value },
      });
      el("add-member-form").reset();
      showToast("Member added to workspace.", "success");
      await loadMembers();
    } catch (err) {
      showToast(err.message, "error");
    }
  });
}

boot();
