const state = {
  status: null,
  moveViewMode: "grouped", // "grouped" | "flat"
  moveCollapsedGroups: new Set(),
  moveSelected: new Set(),
  // Session browser
  sessViewMode: "grouped",
  sessCollapsedGroups: new Set(),
  sessActiveId: null,
  sessDetail: null,
  sessPane: "timeline", // "timeline" | "artifacts"
  sessActiveArtifact: null,
  sessFtsMap: null, // Map<conv_id, snippet> when search active
  // Archive
  expSelected: new Set(),
  impUploadId: null,
  impItems: [],
  impSelected: new Set(),
  impOverrides: {},
  // LAN sync
  lanPeer: null,
  lanDiff: [],
  lanFilter: "all",
  lanSelected: new Set(),
  // Rollback modal
  pendingRollbackPreview: null,
};

const LOCAL_CSRF = document.querySelector('meta[name="agy-csrf"]')?.content || "";

const DIFF_LABELS = {
  only_remote: "仅对端",
  only_local: "仅本端",
  remote_newer: "对端较新",
  local_newer: "本端较新",
  synced: "已一致",
  conflict: "双端冲突",
};

function esc(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmtSize(bytes) {
  if (!bytes) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1048576).toFixed(2)} MB`;
}

function fmtTime(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 19);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function toast(msg, type = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  document.getElementById("toastContainer").appendChild(el);
  setTimeout(() => el.remove(), 4800);
}

async function copyText(text, label = "内容") {
  try {
    await navigator.clipboard.writeText(text);
    toast(`已复制${label}`);
  } catch {
    toast("复制失败，请手动选中复制", "err");
  }
}

async function apiJson(url, opts = {}) {
  const headers = {
    "Content-Type": "application/json",
    ...(LOCAL_CSRF ? { "X-AGY-CSRF": LOCAL_CSRF } : {}),
    ...(opts.headers || {}),
  };
  const res = await fetch(url, {
    ...opts,
    headers,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error || `请求失败 (${res.status})`);
  }
  return data;
}

function switchTab(tabName) {
  document.querySelectorAll(".tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabName}`);
  });
}

// ---------- Lightweight Safe Markdown Renderer ----------
function renderMarkdown(md, highlightTerm = "") {
  if (!md) return "";
  const codeBlocks = [];
  let text = String(md).replace(/\r\n/g, "\n");
  text = text.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = codeBlocks.length;
    codeBlocks.push(`<pre><code class="lang-${esc(lang)}">${esc(code.replace(/\n$/, ""))}</code></pre>`);
    return `@@CODEBLOCK_${idx}@@`;
  });

  const lines = text.split("\n");
  const out = [];
  let inUl = false;
  let inOl = false;

  const closeLists = () => {
    if (inUl) { out.push("</ul>"); inUl = false; }
    if (inOl) { out.push("</ol>"); inOl = false; }
  };

  const inlineFmt = (s) => {
    let r = esc(s);
    r = r.replace(/`([^`]+)`/g, "<code>$1</code>");
    r = r.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    r = r.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    r = r.replace(/\[([^\]]+)\]\((https?:\/\/[^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    r = r.replace(/\[([^\]]+)\]\((file:\/\/[^)]+)\)/g, '<code>$1</code>');
    if (highlightTerm) {
      const re = new RegExp(`(${highlightTerm.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "gi");
      r = r.replace(re, "<mark>$1</mark>");
    }
    return r;
  };

  for (const line of lines) {
    const cbMatch = line.trim().match(/^@@CODEBLOCK_(\d+)@@$/);
    if (cbMatch) {
      closeLists();
      out.push(codeBlocks[Number(cbMatch[1])]);
      continue;
    }
    if (/^---+$/.test(line.trim())) {
      closeLists();
      out.push("<hr />");
      continue;
    }
    const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      closeLists();
      const lvl = hMatch[1].length;
      out.push(`<h${lvl}>${inlineFmt(hMatch[2])}</h${lvl}>`);
      continue;
    }
    const bqMatch = line.match(/^>\s?(.*)$/);
    if (bqMatch) {
      closeLists();
      out.push(`<blockquote>${inlineFmt(bqMatch[1])}</blockquote>`);
      continue;
    }
    const ulMatch = line.match(/^\s*[-*+]\s+(.+)$/);
    if (ulMatch) {
      if (inOl) { out.push("</ol>"); inOl = false; }
      if (!inUl) { out.push("<ul>"); inUl = true; }
      out.push(`<li>${inlineFmt(ulMatch[1])}</li>`);
      continue;
    }
    const olMatch = line.match(/^\s*\d+\.\s+(.+)$/);
    if (olMatch) {
      if (inUl) { out.push("</ul>"); inUl = false; }
      if (!inOl) { out.push("<ol>"); inOl = true; }
      out.push(`<li>${inlineFmt(olMatch[1])}</li>`);
      continue;
    }
    if (!line.trim()) {
      closeLists();
      continue;
    }
    closeLists();
    out.push(`<p>${inlineFmt(line)}</p>`);
  }
  closeLists();
  return out.join("\n").replace(/@@CODEBLOCK_(\d+)@@/g, (_, idx) => codeBlocks[Number(idx)] || "");
}

function groupConversationsByWorkspace(convs) {
  const groups = new Map();
  for (const c of convs) {
    const key = c.project_id || c.local_path || "__unbound__";
    if (!groups.has(key)) {
      groups.set(key, {
        key,
        project_id: c.project_id || "",
        project_name: c.project_name || "未绑定工作区",
        local_path: c.local_path || "",
        items: [],
        totalSize: 0,
      });
    }
    const g = groups.get(key);
    g.items.push(c);
    g.totalSize += (c.db_size || 0) + (c.brain_size || 0);
  }
  return [...groups.values()].sort((a, b) => a.project_name.localeCompare(b.project_name));
}

// ---------- Load & Render Local Status ----------
async function refreshStatus() {
  try {
    const data = await apiJson("/api/status");
    state.status = data;
    renderHeader(data);
    renderProjectSelectors(data.projects);
    renderMoveView();
    renderSessionList();
    renderExportTable();
    renderPeersDropdown(data.peers);
    renderSnapshots(data.snapshots);
  } catch (err) {
    toast(err.message, "err");
  }
}

function renderHeader(data) {
  const lanList = (data.lan_ips || []).map((ip) => `${ip}:${data.http_port}`).join(" / ");
  document.getElementById("localLanAddr").textContent = lanList || `127.0.0.1:${data.http_port}`;
  document.getElementById("localPin").textContent = data.pin || "------";
  document.getElementById("backupRootPath").textContent = data.backup_root || "";
  document.getElementById("snapCountBadge").textContent = String((data.snapshots || []).length);

  const pill = document.getElementById("agyStatusPill");
  const runBanner = document.getElementById("runningBanner");
  if (data.process_check_error) {
    pill.className = "status-pill blocked";
    pill.textContent = "进程检测失败（写入已锁）";
    document.getElementById("runningProcText").textContent = data.process_check_error;
    runBanner.classList.remove("hidden");
  } else if (data.antigravity_running) {
    pill.className = "status-pill blocked";
    pill.textContent = "Antigravity 运行中（写入已锁）";
    const procs = (data.running_processes || [])
      .slice(0, 4)
      .map((p) => `${p.name}(${p.pid})`)
      .join(", ");
    document.getElementById("runningProcText").textContent = procs;
    runBanner.classList.remove("hidden");
  } else {
    pill.className = "status-pill ok";
    pill.textContent = "Antigravity 已关闭（可安全写入）";
    runBanner.classList.add("hidden");
  }

  const schemaBanner = document.getElementById("schemaBanner");
  if (!data.schema_ok) {
    document.getElementById("schemaErrText").textContent = data.schema_error || "未知结构错误";
    schemaBanner.classList.remove("hidden");
  } else {
    schemaBanner.classList.add("hidden");
  }
}

function renderProjectSelectors(projects) {
  const filterSel = document.getElementById("moveFilterProject");
  const targetSel = document.getElementById("moveTargetProject");
  const sessFilterSel = document.getElementById("sessFilterProject");
  const prevFilter = filterSel.value;
  const prevTarget = targetSel.value;
  const prevSess = sessFilterSel.value;

  filterSel.innerHTML = `<option value="">全部工作区 (${projects.length})</option>`;
  targetSel.innerHTML = `<option value="">-- 请选择目标工作区 --</option>`;
  sessFilterSel.innerHTML = `<option value="">全部工作区 (${projects.length})</option>`;

  const nameCounts = {};
  for (const p of projects) {
    const k = p.name.toLowerCase();
    nameCounts[k] = (nameCounts[k] || 0) + 1;
  }

  for (const p of projects) {
    const isDup = nameCounts[p.name.toLowerCase()] > 1;
    const idTag = `[${p.id.slice(0, 8)}]`;
    const multiTag = (p.local_paths?.length || 1) > 1 ? ` [+${p.local_paths.length - 1}根]` : "";
    const label = `${p.name} ${idTag} — ${p.local_path}${multiTag}${p.exists_on_disk ? "" : " [目录不存在]"}`;
    const sessLabel = isDup ? `${p.name} (${p.local_path})` : p.name;
    filterSel.add(new Option(label, p.id));
    targetSel.add(new Option(label, p.id));
    sessFilterSel.add(new Option(sessLabel, p.id));
  }
  filterSel.value = prevFilter;
  targetSel.value = prevTarget;
  sessFilterSel.value = prevSess;
}

// ---------- Tab 1: Workspace Move (Flat & Grouped + Smart Button) ----------
function getFilteredMoveConvs() {
  const convs = (state.status?.conversations || []).filter((c) => !c.parent_conversation_id);
  const projId = document.getElementById("moveFilterProject").value;
  const q = document.getElementById("moveSearch").value.trim().toLowerCase();
  return convs.filter((c) => {
    if (projId && c.project_id !== projId) return false;
    if (q && !c.title.toLowerCase().includes(q) && !c.conversation_id.toLowerCase().includes(q)) {
      return false;
    }
    return true;
  });
}

function buildMoveRowHtml(c, showWorkspaceCol) {
  const checked = state.moveSelected.has(c.conversation_id) ? "checked" : "";
  const tags = [
    c.pinned ? `<span class="tag-mini">置顶</span>` : "",
    c.archived ? `<span class="tag-mini">归档</span>` : "",
    c.child_ids?.length ? `<span class="tag-mini">+${c.child_ids.length} 子对话</span>` : "",
  ].join("");
  const wsTd = showWorkspaceCol
    ? `<td><span class="ws-badge">${esc(c.project_name)}</span><div class="ws-path">${esc(c.local_path)}</div></td>`
    : "";
  return `
    <tr>
      <td class="col-check"><input type="checkbox" class="move-cb" data-id="${esc(c.conversation_id)}" ${checked} /></td>
      <td>
        <div class="conv-title">${esc(c.title)}${tags}</div>
        <div class="conv-id">${esc(c.conversation_id)}</div>
      </td>
      ${wsTd}
      <td class="col-num">${c.step_count}</td>
      <td class="col-size">${fmtSize((c.db_size || 0) + (c.brain_size || 0))}</td>
      <td class="col-time">${fmtTime(c.last_modified_time)}</td>
      <td class="col-action"><button class="btn btn-secondary btn-xs btn-inspect-conv" data-id="${esc(c.conversation_id)}">查看</button></td>
    </tr>
  `;
}

function bindMoveRowHandlers(container) {
  container.querySelectorAll(".move-cb").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      if (e.target.checked) state.moveSelected.add(id);
      else state.moveSelected.delete(id);
      updateMoveButtons();
      syncGroupCheckboxes();
    });
  });
  container.querySelectorAll(".btn-inspect-conv").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      const id = e.target.dataset.id;
      switchTab("sessions");
      openSessionDetail(id);
    });
  });
}

function syncGroupCheckboxes() {
  document.querySelectorAll(".ws-group-cb").forEach((gcb) => {
    const ids = (gcb.dataset.ids || "").split(",").filter(Boolean);
    const sel = ids.filter((id) => state.moveSelected.has(id)).length;
    gcb.checked = ids.length > 0 && sel === ids.length;
    gcb.indeterminate = sel > 0 && sel < ids.length;
  });
}

function renderMoveView() {
  const list = getFilteredMoveConvs();
  const flatWrap = document.getElementById("moveFlatWrap");
  const groupedWrap = document.getElementById("moveGroupedWrap");

  if (state.moveViewMode === "flat") {
    flatWrap.classList.remove("hidden");
    groupedWrap.classList.add("hidden");
    const tbody = document.getElementById("moveTableBody");
    tbody.innerHTML = list.length
      ? list.map((c) => buildMoveRowHtml(c, true)).join("")
      : `<tr><td colspan="7" class="empty-cell">没有匹配的本地对话</td></tr>`;
    bindMoveRowHandlers(tbody);
  } else {
    flatWrap.classList.add("hidden");
    groupedWrap.classList.remove("hidden");
    const groups = groupConversationsByWorkspace(list);
    if (!groups.length) {
      groupedWrap.innerHTML = `<div class="card empty-cell">没有匹配的本地对话</div>`;
    } else {
      groupedWrap.innerHTML = groups
        .map((g) => {
          const collapsed = state.moveCollapsedGroups.has(g.key);
          const idsAttr = g.items.map((x) => x.conversation_id).join(",");
          const rowsHtml = collapsed
            ? ""
            : `
              <div class="ws-group-body">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th class="col-check"></th>
                      <th>对话标题</th>
                      <th class="col-num">步骤数</th>
                      <th class="col-size">大小</th>
                      <th class="col-time">最后修改</th>
                      <th class="col-action">浏览</th>
                    </tr>
                  </thead>
                  <tbody>${g.items.map((c) => buildMoveRowHtml(c, false)).join("")}</tbody>
                </table>
              </div>
            `;
          return `
            <div class="ws-group-card">
              <div class="ws-group-header ${collapsed ? "collapsed" : ""}">
                <div class="ws-group-left">
                  <input type="checkbox" class="ws-group-cb" data-ids="${esc(idsAttr)}" title="全选此工作区对话" />
                  <button class="ws-group-toggle" data-gkey="${esc(g.key)}">${collapsed ? "▸" : "▾"}</button>
                  <span class="ws-group-title" data-gkey="${esc(g.key)}">${esc(g.project_name)}</span>
                  <span class="ws-group-path">${esc(g.local_path)}</span>
                </div>
                <div class="ws-group-meta">
                  <span>${g.items.length} 条对话</span>
                  <span>${fmtSize(g.totalSize)}</span>
                </div>
              </div>
              ${rowsHtml}
            </div>
          `;
        })
        .join("");

      groupedWrap.querySelectorAll(".ws-group-toggle, .ws-group-title").forEach((el) => {
        el.addEventListener("click", () => {
          const key = el.dataset.gkey;
          if (state.moveCollapsedGroups.has(key)) state.moveCollapsedGroups.delete(key);
          else state.moveCollapsedGroups.add(key);
          renderMoveView();
        });
      });

      groupedWrap.querySelectorAll(".ws-group-cb").forEach((gcb) => {
        gcb.addEventListener("change", (e) => {
          const ids = (e.target.dataset.ids || "").split(",").filter(Boolean);
          ids.forEach((id) => {
            if (e.target.checked) state.moveSelected.add(id);
            else state.moveSelected.delete(id);
          });
          renderMoveView();
        });
      });

      bindMoveRowHandlers(groupedWrap);
      syncGroupCheckboxes();
    }
  }
  updateMoveButtons();
}

function updateMoveButtons() {
  const selectedIds = [...state.moveSelected];
  const convById = Object.fromEntries(
    (state.status?.conversations || []).map((c) => [c.conversation_id, c])
  );
  const targetId = document.getElementById("moveTargetProject").value;
  const blocked = Boolean(state.status?.antigravity_running);

  document.getElementById("moveSelectedCount").textContent = `已选 ${selectedIds.length} 条`;

  const btn = document.getElementById("btnDoMove");
  const hint = document.getElementById("moveHintBadge");

  if (!selectedIds.length || !targetId) {
    btn.disabled = true;
    btn.textContent = "移动到目标工作区";
    hint.classList.add("hidden");
    return;
  }

  const movable = selectedIds.filter((id) => convById[id]?.project_id !== targetId);
  const sameCount = selectedIds.length - movable.length;

  if (movable.length === 0) {
    // Target workspace is identical to all selected conversations' current workspace -> disable button!
    btn.disabled = true;
    btn.textContent = "移动到目标工作区";
    hint.textContent = "所选对话均已在目标工作区";
    hint.classList.remove("hidden");
    return;
  }

  btn.disabled = blocked;
  if (sameCount > 0) {
    btn.textContent = `移动到目标工作区 (${movable.length})`;
    hint.textContent = `将自动跳过 ${sameCount} 条同区对话`;
    hint.classList.remove("hidden");
  } else {
    btn.textContent = `移动到目标工作区 (${movable.length})`;
    hint.classList.add("hidden");
  }
}

// ---------- Tab 2: CC Switch-style Session Browser ----------
function getFilteredSessions() {
  const all = (state.status?.conversations || []).filter((c) => !c.parent_conversation_id);
  const projId = document.getElementById("sessFilterProject").value;
  const q = document.getElementById("sessSearch").value.trim().toLowerCase();

  return all.filter((c) => {
    if (projId && c.project_id !== projId) return false;
    if (!q) return true;
    if (state.sessFtsMap && state.sessFtsMap.has(c.conversation_id)) return true;
    return (
      c.title.toLowerCase().includes(q) ||
      c.conversation_id.toLowerCase().includes(q) ||
      c.project_name.toLowerCase().includes(q)
    );
  });
}

function buildSessItemHtml(c) {
  const active = state.sessActiveId === c.conversation_id ? "active" : "";
  const snip = state.sessFtsMap?.get(c.conversation_id) || "";
  return `
    <div class="sess-item ${active}" data-id="${esc(c.conversation_id)}">
      <div class="sess-item-title">${esc(c.title)}</div>
      <div class="sess-item-meta">
        <span>${esc(c.project_name)} · ${c.step_count} 步</span>
        <span>${fmtTime(c.last_modified_time)}</span>
      </div>
      ${snip ? `<div class="sess-snippet">${esc(snip)}</div>` : ""}
    </div>
  `;
}

function renderSessionList() {
  const list = getFilteredSessions();
  const wrap = document.getElementById("sessListWrap");
  const q = document.getElementById("sessSearch").value.trim();
  document.getElementById("sessCountBar").textContent = q
    ? `匹配 ${list.length} 条会话（含 FTS5 全文检索）`
    : `共 ${list.length} 条会话`;

  if (!list.length) {
    wrap.innerHTML = `<div class="empty-cell">没有匹配的会话</div>`;
    return;
  }

  if (state.sessViewMode === "flat") {
    wrap.innerHTML = list.map(buildSessItemHtml).join("");
  } else {
    const groups = groupConversationsByWorkspace(list);
    wrap.innerHTML = groups
      .map((g) => {
        const collapsed = state.sessCollapsedGroups.has(g.key);
        return `
          <div class="sess-group">
            <div class="sess-group-title" data-gkey="${esc(g.key)}">
              <span>${collapsed ? "▸" : "▾"} ${esc(g.project_name)}</span>
              <span class="muted">${g.items.length}</span>
            </div>
            ${collapsed ? "" : g.items.map(buildSessItemHtml).join("")}
          </div>
        `;
      })
      .join("");

    wrap.querySelectorAll(".sess-group-title").forEach((el) => {
      el.addEventListener("click", () => {
        const k = el.dataset.gkey;
        if (state.sessCollapsedGroups.has(k)) state.sessCollapsedGroups.delete(k);
        else state.sessCollapsedGroups.add(k);
        renderSessionList();
      });
    });
  }

  wrap.querySelectorAll(".sess-item").forEach((el) => {
    el.addEventListener("click", () => openSessionDetail(el.dataset.id));
  });
}

async function openSessionDetail(convId) {
  state.sessActiveId = convId;
  state.sessPane = "timeline";
  state.sessActiveArtifact = null;
  renderSessionList();

  document.getElementById("sessEmptyState").classList.add("hidden");
  document.getElementById("sessDetailContent").classList.remove("hidden");
  document.getElementById("sessTimelinePane").innerHTML = `<div class="empty-cell">正在加载对话记录...</div>`;

  try {
    const detail = await apiJson(`/api/conversations/detail?id=${encodeURIComponent(convId)}`);
    state.sessDetail = detail;
    renderSessionDetail();
  } catch (err) {
    document.getElementById("sessTimelinePane").innerHTML = `<div class="empty-cell">加载失败：${esc(err.message)}</div>`;
    toast(err.message, "err");
  }
}

function renderSessionDetail() {
  const d = state.sessDetail;
  if (!d) return;
  const c = d.conversation;
  const st = d.stats;

  document.getElementById("sessDetailTitle").textContent = c.title || "(无标题对话)";
  document.getElementById("sessMetaProject").textContent = c.project_name || "未绑定";
  document.getElementById("sessMetaPath").textContent = c.local_path || "-";
  document.getElementById("sessMetaId").textContent = c.conversation_id;

  const modelTxt = st.models?.length ? ` · 模型: ${st.models.join(", ")}` : "";
  const tokTxt =
    st.total_input_tokens || st.total_output_tokens
      ? ` · Tokens: 入 ${(st.total_input_tokens / 1000).toFixed(1)}k / 出 ${(st.total_output_tokens / 1000).toFixed(1)}k`
      : "";
  document.getElementById("sessMetaStats").textContent =
    `${st.user_turns} 轮提问 · ${st.tool_calls_count} 次工具调用${modelTxt}${tokTxt}`;

  document.getElementById("sessArtifactCount").textContent = String((d.artifacts || []).length);

  const retCount = st.retracted_count || 0;
  document.getElementById("retractedCountTag").textContent = retCount > 0 ? `(${retCount})` : "";

  // Pane switch buttons
  document.querySelectorAll("#sessPaneSwitch .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.pane === state.sessPane);
  });
  const isTimeline = state.sessPane === "timeline";
  document.getElementById("sessTimelineWrap").classList.toggle("hidden", !isTimeline);
  document.getElementById("sessTimelineToggles").classList.toggle("hidden", !isTimeline);
  document.getElementById("sessInChatSearch").classList.toggle("hidden", !isTimeline);
  document.getElementById("sessArtifactsPane").classList.toggle("hidden", isTimeline);

  if (isTimeline) {
    renderSessionTimeline();
  } else {
    renderSessionArtifacts();
  }
}

function updateActiveTurnNode() {
  const pane = document.getElementById("sessTimelinePane");
  const cards = [...pane.querySelectorAll("[data-turn-idx]")];
  if (!cards.length) return;

  const scrollTop = pane.scrollTop;
  let activeTurn = cards[0].dataset.turnIdx;
  for (const el of cards) {
    if (el.offsetTop - 90 <= scrollTop) {
      activeTurn = el.dataset.turnIdx;
    } else {
      break;
    }
  }
  document.querySelectorAll("#sessTurnDots .turn-dot").forEach((d) => {
    d.classList.toggle("active", d.dataset.turnIdx === activeTurn);
  });
  document.querySelectorAll("#sessTurnList .turn-pop-item").forEach((item) => {
    item.classList.toggle("active", item.dataset.turnIdx === activeTurn);
  });
}

function jumpToTurn(turnIdx) {
  const target = document.getElementById(`sess-turn-${turnIdx}`);
  if (!target) return;
  target.scrollIntoView({ behavior: "smooth", block: "start" });
  target.classList.remove("jump-flash");
  void target.offsetWidth;
  target.classList.add("jump-flash");
  document.querySelectorAll("#sessTurnDots .turn-dot").forEach((d) => {
    d.classList.toggle("active", d.dataset.turnIdx === String(turnIdx));
  });
  document.querySelectorAll("#sessTurnList .turn-pop-item").forEach((item) => {
    item.classList.toggle("active", item.dataset.turnIdx === String(turnIdx));
  });
}

function renderTurnNavigator(turns) {
  const rail = document.getElementById("sessTurnRail");
  const dotsEl = document.getElementById("sessTurnDots");
  const listEl = document.getElementById("sessTurnList");
  const countEl = document.getElementById("turnPopoverCount");

  if (!turns.length) {
    rail.classList.add("hidden");
    dotsEl.innerHTML = "";
    listEl.innerHTML = "";
    return;
  }

  rail.classList.remove("hidden");
  countEl.textContent = `${turns.length} 轮`;

  dotsEl.innerHTML = turns
    .map(
      (t) =>
        `<button class="turn-dot" data-turn-idx="${t.idx}" title="#${t.idx}: ${esc(t.preview)}">${t.idx}</button>`
    )
    .join("");

  listEl.innerHTML = turns
    .map(
      (t) => `
      <button class="turn-pop-item" data-turn-idx="${t.idx}">
        <span class="turn-pop-num">${t.idx}</span>
        <div class="turn-pop-body">
          <div class="turn-pop-text">${esc(t.preview)}${t.retracted ? ' <span class="retracted-badge">已撤回</span>' : ""}</div>
          <div class="turn-pop-time">${fmtTime(t.created_at)}</div>
        </div>
      </button>
    `
    )
    .join("");

  dotsEl.querySelectorAll(".turn-dot").forEach((btn) => {
    btn.addEventListener("click", () => jumpToTurn(btn.dataset.turnIdx));
  });
  listEl.querySelectorAll(".turn-pop-item").forEach((btn) => {
    btn.addEventListener("click", () => jumpToTurn(btn.dataset.turnIdx));
  });

  updateActiveTurnNode();
}

function renderSessionTimeline() {
  const d = state.sessDetail;
  if (!d) return;
  const showThinking = document.getElementById("togShowThinking").checked;
  const showTools = document.getElementById("togShowTools").checked;
  const showSystem = document.getElementById("togShowSystem").checked;
  const showRetracted = document.getElementById("togShowRetracted").checked;
  const kw = document.getElementById("sessInChatSearch").value.trim();
  const kwLower = kw.toLowerCase();

  const pane = document.getElementById("sessTimelinePane");
  const blocks = [];
  const turns = [];
  let turnCounter = 0;

  for (const m of d.messages || []) {
    if (m.retracted && !showRetracted) continue;
    if (m.role === "system" && !showSystem) continue;
    if (m.role === "tool" && !showTools) continue;
    if (m.role === "assistant") {
      const hasBody = Boolean(m.content);
      const hasThink = showThinking && Boolean(m.thinking);
      const hasCalls = showTools && m.tool_calls?.length > 0;
      if (!hasBody && !hasThink && !hasCalls) continue;
    }

    if (kwLower) {
      const haystack = [
        m.content || "",
        showThinking ? m.thinking || "" : "",
        showTools ? JSON.stringify(m.tool_calls || []) : "",
      ]
        .join("\n")
        .toLowerCase();
      if (!haystack.includes(kwLower)) continue;
    }

    let turnAttrs = "";
    let turnPrefix = "";
    if (m.role === "user") {
      turnCounter += 1;
      const cleanOneLine = String(m.content || "").replace(/\s+/g, " ").trim();
      const preview = cleanOneLine.length > 44 ? `${cleanOneLine.slice(0, 44)}…` : cleanOneLine;
      turns.push({
        idx: turnCounter,
        preview: preview || "(空提问)",
        created_at: m.created_at || "",
        retracted: Boolean(m.retracted),
      });
      turnAttrs = `id="sess-turn-${turnCounter}" data-turn-idx="${turnCounter}"`;
      turnPrefix = ` #${turnCounter}`;
    }

    const roleLabel =
      m.role === "user"
        ? `用户${turnPrefix}`
        : m.role === "assistant"
        ? `助手${m.model ? ` · ${m.model}` : ""}`
        : m.role === "tool"
        ? "工具输出"
        : "系统消息";

    const retractedBadge = m.retracted ? `<span class="retracted-badge">已撤回</span>` : "";

    let innerHtml = "";
    if (showThinking && m.thinking) {
      innerHtml += `
        <details class="msg-fold">
          <summary>思考过程 (${m.thinking.length} 字)</summary>
          <pre>${esc(m.thinking)}</pre>
        </details>
      `;
    }
    if (showTools && m.tool_calls?.length) {
      const callsHtml = m.tool_calls
        .map(
          (tc) =>
            `<div class="tool-call-item"><span class="tool-call-name">${esc(tc.name)}</span> ${esc(JSON.stringify(tc.args || {}))}</div>`
        )
        .join("");
      innerHtml += `
        <details class="msg-fold" open>
          <summary>工具调用 (${m.tool_calls.length})</summary>
          ${callsHtml}
        </details>
      `;
    }
    if (m.role === "tool") {
      innerHtml += `
        <details class="msg-fold">
          <summary>点击展开工具输出${m.truncated ? "（已截断预览）" : ""}</summary>
          <pre>${esc(m.content)}</pre>
        </details>
      `;
    } else if (m.content) {
      innerHtml += `<div class="md-body">${renderMarkdown(m.content, kw)}</div>`;
    }

    blocks.push(`
      <article class="msg-card role-${esc(m.role)} ${m.retracted ? "is-retracted" : ""}" ${turnAttrs}>
        <div class="msg-head">
          <div><span class="msg-role-tag">${esc(roleLabel)}</span>${retractedBadge}</div>
          <span class="muted">Step #${m.step_index}${m.created_at ? ` · ${fmtTime(m.created_at)}` : ""}</span>
        </div>
        ${innerHtml}
      </article>
    `);
  }

  pane.innerHTML = blocks.length
    ? blocks.join("")
    : `<div class="empty-cell">当前过滤条件下没有可显示的消息</div>`;

  renderTurnNavigator(turns);
}

function renderSessionArtifacts() {
  const d = state.sessDetail;
  const tabsEl = document.getElementById("sessArtifactTabs");
  const viewerEl = document.getElementById("sessArtifactViewer");
  const artifacts = d?.artifacts || [];

  if (!artifacts.length) {
    tabsEl.innerHTML = "";
    viewerEl.innerHTML = `<div class="empty-cell">该对话没有保存的 Artifact 文件</div>`;
    return;
  }

  if (!state.sessActiveArtifact || !artifacts.some((a) => a.name === state.sessActiveArtifact)) {
    state.sessActiveArtifact = artifacts[0].name;
  }

  tabsEl.innerHTML = artifacts
    .map(
      (a) =>
        `<button class="artifact-tab ${a.name === state.sessActiveArtifact ? "active" : ""}" data-name="${esc(a.name)}">${esc(a.name)} (${fmtSize(a.size)})</button>`
    )
    .join("");

  tabsEl.querySelectorAll(".artifact-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.sessActiveArtifact = btn.dataset.name;
      renderSessionArtifacts();
    });
  });

  loadArtifactContent(d.conversation.conversation_id, state.sessActiveArtifact);
}

async function loadArtifactContent(convId, filename) {
  const viewerEl = document.getElementById("sessArtifactViewer");
  viewerEl.innerHTML = `<div class="muted">正在读取 ${esc(filename)}...</div>`;
  try {
    const res = await apiJson(
      `/api/conversations/artifact?id=${encodeURIComponent(convId)}&name=${encodeURIComponent(filename)}`
    );
    if (res.kind === "image") {
      viewerEl.innerHTML = `<img src="${res.data_uri}" alt="${esc(res.name)}" />`;
    } else if (res.kind === "markdown") {
      viewerEl.innerHTML = `<div class="md-body">${renderMarkdown(res.content)}</div>`;
    } else {
      viewerEl.innerHTML = `<pre style="margin:0;white-space:pre-wrap;font-family:Consolas,monospace;font-size:12.5px;">${esc(res.content)}</pre>`;
    }
  } catch (err) {
    viewerEl.innerHTML = `<div class="muted">读取失败：${esc(err.message)}</div>`;
  }
}

// ---------- Tab 3: LAN Sync ----------
function renderPeersDropdown(peers) {
  const sel = document.getElementById("lanPeerSelect");
  const prev = sel.value;
  sel.innerHTML = `<option value="">-- 手动输入 IP 或选择已发现设备 (${peers.length}) --</option>`;
  for (const p of peers) {
    const val = `${p.host}:${p.http_port}`;
    sel.add(new Option(`${p.device_name} (${val})`, val));
  }
  if ([...sel.options].some((o) => o.value === prev)) {
    sel.value = prev;
  }
}

async function connectLanPeer() {
  const host = document.getElementById("lanHost").value.trim();
  const port = Number(document.getElementById("lanPort").value || 18432);
  const pin = document.getElementById("lanPin").value.trim();
  if (!host) {
    toast("请输入对端 IP 地址", "err");
    return;
  }
  try {
    const res = await apiJson("/api/lan/connect", {
      method: "POST",
      body: JSON.stringify({ host, port, pin }),
    });
    state.lanPeer = res.peer;
    state.lanDiff = res.diff || [];
    state.lanSelected.clear();
    renderLanPeerStatus();
    renderLanTable();
    document.getElementById("lanDiffSection").classList.remove("hidden");
    toast(`已连接对端设备：${res.peer.device_name}（共比对 ${state.lanDiff.length} 条对话）`);
  } catch (err) {
    toast(err.message, "err");
  }
}

function renderLanPeerStatus() {
  const p = state.lanPeer;
  const box = document.getElementById("lanPeerStatus");
  if (!p) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  const agyTxt = p.antigravity_running
    ? `<span style="color:#fca5a5;font-weight:700;">⚠ 对端 Antigravity 仍在运行（需关闭后才能推送/拉取）</span>`
    : `<span style="color:#34d399;font-weight:700;">✔ 对端 Antigravity 已关闭（可安全同步）</span>`;
  box.innerHTML = `
    <div>已连接：<strong>${esc(p.device_name)}</strong> (<code>${esc(p.host)}:${p.port}</code>) · 对端工作区 ${p.projects?.length || 0} 个</div>
    <div>${agyTxt}</div>
  `;
}

function getFilteredLanDiff() {
  const q = document.getElementById("lanSearch").value.trim().toLowerCase();
  return state.lanDiff.filter((item) => {
    if (state.lanFilter === "newer") {
      if (item.status !== "local_newer" && item.status !== "remote_newer") return false;
    } else if (state.lanFilter !== "all" && item.status !== state.lanFilter) {
      return false;
    }
    if (q && !item.title.toLowerCase().includes(q) && !item.conversation_id.toLowerCase().includes(q)) {
      return false;
    }
    return true;
  });
}

function renderLanTable() {
  const list = getFilteredLanDiff();
  const tbody = document.getElementById("lanTableBody");
  if (!list.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">当前筛选条件下无对话</td></tr>`;
  } else {
    tbody.innerHTML = list
      .map((item) => {
        const checked = state.lanSelected.has(item.conversation_id) ? "checked" : "";
        const lInfo = item.local
          ? `${item.local.step_count} 步 · ${fmtTime(item.local.last_modified_time)}`
          : `<span class="muted">-</span>`;
        const rInfo = item.remote
          ? `${item.remote.step_count} 步 · ${fmtTime(item.remote.last_modified_time)}`
          : `<span class="muted">-</span>`;
        return `
          <tr>
            <td class="col-check"><input type="checkbox" class="lan-cb" data-id="${esc(item.conversation_id)}" ${checked} /></td>
            <td><span class="diff-badge diff-${esc(item.status)}">${esc(DIFF_LABELS[item.status] || item.status)}</span></td>
            <td>
              <div class="conv-title">${esc(item.title)}</div>
              <div class="conv-id">${esc(item.conversation_id)}</div>
            </td>
            <td>
              <span class="ws-badge">${esc(item.project_name)}</span>
              <div class="ws-path">${esc(item.local_path)}</div>
            </td>
            <td>${lInfo}</td>
            <td>${rInfo}</td>
          </tr>
        `;
      })
      .join("");
  }

  tbody.querySelectorAll(".lan-cb").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      if (e.target.checked) state.lanSelected.add(id);
      else state.lanSelected.delete(id);
      updateLanButtons();
    });
  });
  updateLanButtons();
}

function updateLanButtons() {
  const selectedIds = [...state.lanSelected];
  const byId = Object.fromEntries(state.lanDiff.map((x) => [x.conversation_id, x]));
  const canPullIds = selectedIds.filter((id) => Boolean(byId[id]?.remote));
  const canPushIds = selectedIds.filter((id) => Boolean(byId[id]?.local));
  const localBlocked = Boolean(state.status?.antigravity_running);
  const remoteBlocked = Boolean(state.lanPeer?.antigravity_running);

  const btnPull = document.getElementById("btnLanPull");
  const btnPush = document.getElementById("btnLanPush");
  btnPull.disabled = !state.lanPeer || localBlocked || remoteBlocked || canPullIds.length === 0;
  btnPush.disabled = !state.lanPeer || localBlocked || remoteBlocked || canPushIds.length === 0;
  btnPull.textContent = `拉取选中到本地 (${canPullIds.length})`;
  btnPush.textContent = `推送选中到对端 (${canPushIds.length})`;
}

async function doLanTransfer(direction) {
  if (!state.lanPeer) return;
  const byId = Object.fromEntries(state.lanDiff.map((x) => [x.conversation_id, x]));
  const ids = [...state.lanSelected].filter((id) =>
    direction === "pull" ? Boolean(byId[id]?.remote) : Boolean(byId[id]?.local)
  );
  if (!ids.length) return;

  const hasConflict = ids.some((id) => byId[id]?.status === "conflict");
  if (hasConflict) {
    const ok = confirm(
      `选中的对话中包含「双端冲突」项，继续${direction === "pull" ? "拉取" : "推送"}将覆盖目标端版本（操作前会自动备份快照）。确认继续吗？`
    );
    if (!ok) return;
  }

  const autoCreate = document.getElementById("lanAutoCreateProj").checked;
  const endpoint = direction === "pull" ? "/api/lan/pull" : "/api/lan/push";
  try {
    const res = await apiJson(endpoint, {
      method: "POST",
      body: JSON.stringify({
        host: state.lanPeer.host,
        port: state.lanPeer.port,
        conversation_ids: ids,
        auto_create_projects: autoCreate,
      }),
    });
    toast(
      `${direction === "pull" ? "拉取" : "推送"}成功：共处理 ${res.count} 条对话（快照 ${res.snapshot_id}）`
    );
    await refreshStatus();
    await connectLanPeer();
  } catch (err) {
    toast(err.message, "err");
  }
}

// ---------- Tab 4: Offline Archive ----------
function renderExportTable() {
  const q = document.getElementById("expSearch").value.trim().toLowerCase();
  const convs = (state.status?.conversations || [])
    .filter((c) => !c.parent_conversation_id)
    .filter((c) => !q || c.title.toLowerCase().includes(q) || c.project_name.toLowerCase().includes(q));

  const tbody = document.getElementById("expTableBody");
  if (!convs.length) {
    tbody.innerHTML = `<tr><td colspan="4" class="empty-cell">无本地对话</td></tr>`;
  } else {
    tbody.innerHTML = convs
      .map((c) => {
        const checked = state.expSelected.has(c.conversation_id) ? "checked" : "";
        return `
          <tr>
            <td class="col-check"><input type="checkbox" class="exp-cb" data-id="${esc(c.conversation_id)}" ${checked} /></td>
            <td><div class="conv-title">${esc(c.title)}</div></td>
            <td><span class="ws-badge">${esc(c.project_name)}</span></td>
            <td class="col-size">${fmtSize((c.db_size || 0) + (c.brain_size || 0))}</td>
          </tr>
        `;
      })
      .join("");
  }
  tbody.querySelectorAll(".exp-cb").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      if (e.target.checked) state.expSelected.add(id);
      else state.expSelected.delete(id);
      updateArchiveButtons();
    });
  });
  updateArchiveButtons();
}

function renderImportPreview() {
  const tbody = document.getElementById("impTableBody");
  const projects = state.status?.projects || [];
  if (!state.impItems.length) {
    tbody.innerHTML = `<tr><td colspan="4" class="empty-cell">请先选择一个 .agysync.zip 文件</td></tr>`;
    updateArchiveButtons();
    return;
  }

  tbody.innerHTML = state.impItems
    .map((item) => {
      const checked = state.impSelected.has(item.conversation_id) ? "checked" : "";
      const overrideVal = state.impOverrides[item.conversation_id] || "";
      const autoLabel = item.matched_local_project
        ? `自动匹配: ${item.matched_local_project.name}`
        : `按原路径自动注册 (${item.source_project_name || "未命名"})`;
      const options = [
        `<option value="">${esc(autoLabel)}</option>`,
        ...projects.map(
          (p) =>
            `<option value="${esc(p.id)}" ${overrideVal === p.id ? "selected" : ""}>改映射到: ${esc(p.name)} (${esc(p.local_path)})</option>`
        ),
      ].join("");
      return `
        <tr>
          <td class="col-check"><input type="checkbox" class="imp-cb" data-id="${esc(item.conversation_id)}" ${checked} /></td>
          <td>
            <div class="conv-title">${esc(item.title)}</div>
            <div class="ws-path">${esc(item.source_local_path)}</div>
          </td>
          <td><span class="diff-badge diff-${esc(item.diff_status)}">${esc(DIFF_LABELS[item.diff_status] || item.diff_status)}</span></td>
          <td><select class="input imp-map-sel" data-id="${esc(item.conversation_id)}">${options}</select></td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll(".imp-cb").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      if (e.target.checked) state.impSelected.add(id);
      else state.impSelected.delete(id);
      updateArchiveButtons();
    });
  });
  tbody.querySelectorAll(".imp-map-sel").forEach((sel) => {
    sel.addEventListener("change", (e) => {
      state.impOverrides[e.target.dataset.id] = e.target.value;
    });
  });
  updateArchiveButtons();
}

function updateArchiveButtons() {
  const blocked = Boolean(state.status?.antigravity_running);
  document.getElementById("expSelectedCount").textContent = `已选 ${state.expSelected.size} 条`;
  document.getElementById("btnArchiveExport").disabled = blocked || state.expSelected.size === 0;
  document.getElementById("btnArchiveImport").disabled =
    blocked || !state.impUploadId || state.impSelected.size === 0;
}

// ---------- Tab 5: Snapshots & Rollback Preview Modal ----------
function closeRollbackModal() {
  state.pendingRollbackPreview = null;
  document.getElementById("rollbackModal").classList.add("hidden");
}

function openRollbackModal(preview) {
  state.pendingRollbackPreview = preview;
  const body = document.getElementById("rollbackModalBody");

  const addedOthers = (preview.added_since_snapshot || []).filter((x) => !x.is_target);
  const modOthers = preview.modified_other_since_snapshot || [];
  const modTargets = preview.modified_targets_since_snapshot || [];

  let html = `
    <div class="impact-box">
      <div><strong>快照 ID：</strong><code>${esc(preview.snapshot_id)}</code></div>
      <div><strong>操作说明：</strong>${esc(preview.details || preview.action)}</div>
      <div><strong>创建时间：</strong>${fmtTime(preview.created_at)} · 当时共 ${preview.snapshot_total_count} 条对话（当前 ${preview.current_total_count} 条）</div>
    </div>
  `;

  if (modTargets.length > 0) {
    const items = modTargets
      .map((t) => `<li>${esc(t.title)}（步数 ${t.old_step_count} → ${t.new_step_count}）</li>`)
      .join("");
    html += `
      <div class="impact-box warn">
        <strong>⚠ 目标对话在快照之后有新进展（共 ${modTargets.length} 条）：</strong>
        <div>无论选择哪种回滚模式，以下目标对话都将退回到快照当时的内容与步数：</div>
        <ul class="impact-list">${items}</ul>
      </div>
    `;
  }

  if (addedOthers.length > 0 || modOthers.length > 0) {
    const lostItems = [
      ...addedOthers.map((x) => `<li>[新增对话] ${esc(x.title)}（${x.step_count} 步）</li>`),
      ...modOthers.map((x) => `<li>[已有对话新轮次] ${esc(x.title)}（步数 ${x.old_step_count} → ${x.new_step_count}）</li>`),
    ].join("");
    html += `
      <div class="impact-box danger">
        <strong>🛡 检测到快照之后有 ${addedOthers.length} 条新增对话、${modOthers.length} 条其他对话更新：</strong>
        <div>使用默认的<strong>「行级精准回滚」</strong>可完整保留它们；若改选「整文件完全回滚」，以下记录将被覆盖丢失：</div>
        <ul class="impact-list">${lostItems}</ul>
      </div>
    `;
  }

  const canSurg = Boolean(preview.can_surgical);
  const recFull = preview.recommended_mode === "full";
  html += `
    <label class="mode-option">
      <input type="radio" name="rollbackMode" value="surgical" ${canSurg && !recFull ? "checked" : ""} ${canSurg ? "" : "disabled"} />
      <div>
        <strong>行级精准回滚${recFull ? "" : "（推荐）"}</strong>
        <div class="muted">仅还原该快照涉及的 ${preview.target_conversation_ids.length} 条对话及其索引行，完全不影响快照之后新建或更新的其他对话。</div>
      </div>
    </label>
    <label class="mode-option">
      <input type="radio" name="rollbackMode" value="full" ${!canSurg || recFull ? "checked" : ""} />
      <div>
        <strong>整文件完全回滚${recFull ? "（推荐：完整撤销此前整文件回滚）" : "（高风险）"}</strong>
        <div class="muted">将整个 conversation_summaries.db 与 agyhub_summaries_proto.pb 整文件覆盖回快照时刻。</div>
      </div>
    </label>
    <div class="muted" style="font-size:12px;">💡 执行回滚前，AGY-Sync 会自动先创建一份 <code>pre_rollback</code> 保护快照，确保本次回滚本身也可撤销。</div>
  `;

  body.innerHTML = html;
  document.getElementById("rollbackModal").classList.remove("hidden");
}

function renderSnapshots(snapshots) {
  const tbody = document.getElementById("snapTableBody");
  if (!snapshots || !snapshots.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="empty-cell">暂无备份快照（执行迁移或导入时将自动生成）</td></tr>`;
    return;
  }
  const blocked = Boolean(state.status?.antigravity_running);
  tbody.innerHTML = snapshots
    .map(
      (s) => `
      <tr>
        <td><code>${esc(s.snapshot_id)}</code></td>
        <td>
          <div>${esc(s.action)}</div>
          ${s.details ? `<div class="ws-path">${esc(s.details)}</div>` : ""}
        </td>
        <td>${(s.conversation_ids || []).length} 条</td>
        <td class="col-time">${fmtTime(s.created_at)}</td>
        <td>
          <button class="btn btn-danger btn-rollback" data-id="${esc(s.snapshot_id)}" ${blocked ? "disabled" : ""}>
            回滚预览
          </button>
        </td>
      </tr>
    `
    )
    .join("");

  tbody.querySelectorAll(".btn-rollback").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      const snapId = e.target.dataset.id;
      try {
        const preview = await apiJson("/api/snapshots/preview", {
          method: "POST",
          body: JSON.stringify({ snapshot_id: snapId }),
        });
        openRollbackModal(preview);
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });
}

// ---------- Wire Up Events ----------
function initEvents() {
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => switchTab(tab.dataset.tab));
  });

  document.getElementById("btnRefreshAll").addEventListener("click", refreshStatus);

  document.getElementById("btnRotatePin").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/pin/rotate", { method: "POST" });
      document.getElementById("localPin").textContent = res.pin;
      toast(`已生成新的配对 PIN：${res.pin}（原有局域网令牌已吊销）`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Move tab view switch
  document.querySelectorAll("#moveViewMode .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#moveViewMode .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.moveViewMode = btn.dataset.mode;
      renderMoveView();
    });
  });

  document.getElementById("moveFilterProject").addEventListener("change", renderMoveView);
  document.getElementById("moveSearch").addEventListener("input", renderMoveView);
  document.getElementById("moveTargetProject").addEventListener("change", updateMoveButtons);

  document.getElementById("moveCheckAll").addEventListener("change", (e) => {
    getFilteredMoveConvs().forEach((c) => {
      if (e.target.checked) state.moveSelected.add(c.conversation_id);
      else state.moveSelected.delete(c.conversation_id);
    });
    renderMoveView();
  });

  document.getElementById("btnToggleAddProject").addEventListener("click", () => {
    document.getElementById("addProjectBox").classList.toggle("hidden");
  });
  document.getElementById("btnCancelAddProject").addEventListener("click", () => {
    document.getElementById("addProjectBox").classList.add("hidden");
  });
  document.getElementById("btnRegisterProject").addEventListener("click", async () => {
    const local_path = document.getElementById("newProjPath").value.trim();
    const name = document.getElementById("newProjName").value.trim() || null;
    if (!local_path) return toast("请输入本地工作区路径", "err");
    try {
      const res = await apiJson("/api/projects/register", {
        method: "POST",
        body: JSON.stringify({ local_path, name }),
      });
      document.getElementById("newProjPath").value = "";
      document.getElementById("newProjName").value = "";
      document.getElementById("addProjectBox").classList.add("hidden");
      toast(`已注册工作区：${res.project.name}`);
      await refreshStatus();
      document.getElementById("moveTargetProject").value = res.project.id;
      updateMoveButtons();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  document.getElementById("btnDoMove").addEventListener("click", async () => {
    const ids = [...state.moveSelected];
    const targetId = document.getElementById("moveTargetProject").value;
    if (!ids.length || !targetId) return;
    const convById = Object.fromEntries(
      (state.status?.conversations || []).map((c) => [c.conversation_id, c])
    );
    const movable = ids.filter((id) => convById[id]?.project_id !== targetId);
    if (!movable.length) return;
    const targetName = document.getElementById("moveTargetProject").selectedOptions[0]?.text || targetId;
    if (!confirm(`确定将 ${movable.length} 条对话移动到：\n${targetName}\n\n（移动前会自动备份快照）`)) {
      return;
    }
    try {
      const res = await apiJson("/api/move", {
        method: "POST",
        body: JSON.stringify({ conversation_ids: movable, target_project_id: targetId }),
      });
      state.moveSelected.clear();
      document.getElementById("moveCheckAll").checked = false;
      const skipNote = res.skipped_ids?.length ? `，跳过 ${res.skipped_ids.length} 条同区` : "";
      toast(`已成功移动 ${res.moved_ids.length} 条对话至「${res.target_project.name}」${skipNote}（快照 ${res.snapshot_id}）`);
      await refreshStatus();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Session browser events
  document.querySelectorAll("#sessViewMode .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#sessViewMode .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.sessViewMode = btn.dataset.mode;
      renderSessionList();
    });
  });

  document.getElementById("sessFilterProject").addEventListener("change", renderSessionList);

  let searchTimer = null;
  document.getElementById("sessSearch").addEventListener("input", () => {
    clearTimeout(searchTimer);
    const q = document.getElementById("sessSearch").value.trim();
    if (!q) {
      state.sessFtsMap = null;
      renderSessionList();
      return;
    }
    searchTimer = setTimeout(async () => {
      try {
        const res = await apiJson(`/api/conversations/search?q=${encodeURIComponent(q)}`);
        state.sessFtsMap = new Map((res.matches || []).map((m) => [m.conversation_id, m.snippet || ""]));
      } catch {
        state.sessFtsMap = null;
      }
      renderSessionList();
    }, 220);
  });

  document.querySelectorAll("#sessPaneSwitch .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.sessPane = btn.dataset.pane;
      renderSessionDetail();
    });
  });

  document.getElementById("togShowThinking").addEventListener("change", renderSessionTimeline);
  document.getElementById("togShowTools").addEventListener("change", renderSessionTimeline);
  document.getElementById("togShowSystem").addEventListener("change", renderSessionTimeline);
  document.getElementById("togShowRetracted").addEventListener("change", renderSessionTimeline);
  document.getElementById("sessInChatSearch").addEventListener("input", renderSessionTimeline);

  document.getElementById("sessTimelinePane").addEventListener("scroll", () => {
    updateActiveTurnNode();
  });
  document.getElementById("btnTurnTop").addEventListener("click", () => {
    const pane = document.getElementById("sessTimelinePane");
    pane.scrollTo({ top: 0, behavior: "smooth" });
  });
  document.getElementById("btnTurnBottom").addEventListener("click", () => {
    const pane = document.getElementById("sessTimelinePane");
    pane.scrollTo({ top: pane.scrollHeight, behavior: "smooth" });
  });

  document.getElementById("sessCopyPath").addEventListener("click", () => {
    if (state.sessDetail?.conversation?.local_path) {
      copyText(state.sessDetail.conversation.local_path, "工作区路径");
    }
  });
  document.getElementById("sessCopyId").addEventListener("click", () => {
    if (state.sessDetail?.conversation?.conversation_id) {
      copyText(state.sessDetail.conversation.conversation_id, "Conversation ID");
    }
  });

  document.getElementById("btnSessExportMd").addEventListener("click", () => {
    if (!state.sessActiveId) return;
    const incTools = document.getElementById("togShowTools").checked ? "1" : "0";
    const incRetracted = document.getElementById("togShowRetracted").checked ? "1" : "0";
    window.location.href = `/api/conversations/markdown?id=${encodeURIComponent(state.sessActiveId)}&include_tools=${incTools}&include_retracted=${incRetracted}`;
  });

  // LAN tab
  document.getElementById("lanPeerSelect").addEventListener("change", (e) => {
    const val = e.target.value;
    if (!val) return;
    const [host, port] = val.split(":");
    document.getElementById("lanHost").value = host || "";
    document.getElementById("lanPort").value = port || "18432";
  });

  document.getElementById("btnLanConnect").addEventListener("click", connectLanPeer);
  document.getElementById("lanSearch").addEventListener("input", renderLanTable);

  document.querySelectorAll("#lanFilterPills .pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      document.querySelectorAll("#lanFilterPills .pill").forEach((p) => p.classList.remove("active"));
      pill.classList.add("active");
      state.lanFilter = pill.dataset.filter;
      renderLanTable();
    });
  });

  document.getElementById("lanCheckAll").addEventListener("change", (e) => {
    getFilteredLanDiff().forEach((item) => {
      if (e.target.checked) state.lanSelected.add(item.conversation_id);
      else state.lanSelected.delete(item.conversation_id);
    });
    renderLanTable();
  });

  document.getElementById("btnLanPull").addEventListener("click", () => doLanTransfer("pull"));
  document.getElementById("btnLanPush").addEventListener("click", () => doLanTransfer("push"));

  // Offline archive tab
  document.getElementById("expSearch").addEventListener("input", renderExportTable);
  document.getElementById("expCheckAll").addEventListener("change", (e) => {
    const convs = (state.status?.conversations || []).filter((c) => !c.parent_conversation_id);
    convs.forEach((c) => {
      if (e.target.checked) state.expSelected.add(c.conversation_id);
      else state.expSelected.delete(c.conversation_id);
    });
    renderExportTable();
  });

  document.getElementById("btnArchiveExport").addEventListener("click", async () => {
    const ids = [...state.expSelected];
    if (!ids.length) return;
    try {
      const res = await fetch("/api/export/download", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(LOCAL_CSRF ? { "X-AGY-CSRF": LOCAL_CSRF } : {}),
        },
        body: JSON.stringify({ conversation_ids: ids }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.error || `导出失败 (${res.status})`);
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `antigravity_export_${ids.length}convs.agysync.zip`;
      a.click();
      URL.revokeObjectURL(url);
      toast(`已导出 ${ids.length} 条对话为 .agysync.zip`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  document.getElementById("importFileInput").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const buf = await file.arrayBuffer();
      const res = await fetch("/api/import/inspect", {
        method: "POST",
        headers: {
          "Content-Type": "application/zip",
          ...(LOCAL_CSRF ? { "X-AGY-CSRF": LOCAL_CSRF } : {}),
        },
        body: buf,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `解析失败 (${res.status})`);

      state.impUploadId = data.upload_id;
      state.impItems = data.conversations || [];
      state.impSelected = new Set(state.impItems.map((x) => x.conversation_id));
      state.impOverrides = {};

      const meta = document.getElementById("impMetaInfo");
      meta.textContent = `来源设备：${data.source_device || "未知"} · 导出时间：${fmtTime(data.exported_at)} · 包含 ${state.impItems.length} 条对话`;
      meta.classList.remove("hidden");
      document.getElementById("impCheckAll").checked = true;
      renderImportPreview();
      toast(`已解析导出包：共 ${state.impItems.length} 条对话`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  document.getElementById("impCheckAll").addEventListener("change", (e) => {
    state.impItems.forEach((x) => {
      if (e.target.checked) state.impSelected.add(x.conversation_id);
      else state.impSelected.delete(x.conversation_id);
    });
    renderImportPreview();
  });

  document.getElementById("btnArchiveImport").addEventListener("click", async () => {
    const ids = [...state.impSelected];
    if (!state.impUploadId || !ids.length) return;
    const overrides = {};
    for (const id of ids) {
      if (state.impOverrides[id]) overrides[id] = state.impOverrides[id];
    }
    try {
      const res = await apiJson("/api/import/apply", {
        method: "POST",
        body: JSON.stringify({
          upload_id: state.impUploadId,
          selected_ids: ids,
          project_overrides: overrides,
          auto_create_projects: document.getElementById("impAutoCreateProj").checked,
        }),
      });
      toast(`导入成功：共导入 ${res.count} 条对话（快照 ${res.snapshot_id}）`);
      await refreshStatus();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Rollback modal events
  document.getElementById("btnCloseRollbackModal").addEventListener("click", closeRollbackModal);
  document.getElementById("btnCancelRollback").addEventListener("click", closeRollbackModal);
  document.getElementById("btnConfirmRollback").addEventListener("click", async () => {
    const preview = state.pendingRollbackPreview;
    if (!preview) return;
    const mode =
      document.querySelector('input[name="rollbackMode"]:checked')?.value || "surgical";
    try {
      const res = await apiJson("/api/snapshots/rollback", {
        method: "POST",
        body: JSON.stringify({ snapshot_id: preview.snapshot_id, mode }),
      });
      closeRollbackModal();
      toast(
        `${mode === "surgical" ? "行级精准回滚" : "整文件回滚"}完成：还原 ${res.restored_count} 项，清理 ${res.removed_count} 项（已自动备份 ${res.safety_snapshot_id}）`
      );
      await refreshStatus();
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

initEvents();
refreshStatus();
setInterval(async () => {
  try {
    const data = await apiJson("/api/status");
    const prevRunning = state.status?.antigravity_running;
    state.status = data;
    renderHeader(data);
    renderPeersDropdown(data.peers);
    if (prevRunning !== data.antigravity_running) {
      updateMoveButtons();
      updateLanButtons();
      updateArchiveButtons();
      renderSnapshots(data.snapshots);
    }
  } catch {
    // ignore background polling error
  }
}, 6000);
