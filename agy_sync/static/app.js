const VIEW_GROUP_OPTIONS = [
  { value: "project", label: "按项目分组", short: "按项目" },
  { value: "none", label: "无（平铺）", short: "平铺" },
];

const VIEW_SORT_OPTIONS = [
  { value: "updated", label: "按最近更新", short: "最近更新" },
  { value: "created", label: "按创建时间", short: "创建时间" },
  { value: "title", label: "按标题名称", short: "标题" },
  { value: "steps", label: "按步骤数", short: "步骤数" },
  { value: "size", label: "按体积大小", short: "体积" },
];

function defaultViewOpts() {
  return { groupBy: "project", sortBy: "updated", forkTree: true, showArchived: true };
}

const state = {
  status: null,
  viewOpts: {
    move: defaultViewOpts(),
    sess: defaultViewOpts(),
    lan: defaultViewOpts(),
  },
  moveCollapsedGroups: new Set(),
  moveSelected: new Set(),
  // Session browser
  sessCollapsedGroups: new Set(),
  sessExpandedChildren: new Set(),
  sessActiveId: null,
  sessDetail: null,
  sessPane: "timeline", // "timeline" | "artifacts" | "children"
  sessActiveArtifact: null,
  sessFtsMap: null, // Map<conv_id, snippet> when search active
  // Archive
  expSelected: new Set(),
  impUploadId: null,
  impItems: [],
  impSelected: new Set(),
  impOverrides: {},
  // LAN sync (dual-pane aligned + per-child selective sync)
  lanPeer: null,
  lanVersionCheck: null,
  lanLocalDeviceName: "",
  lanLocalProjects: [],
  lanDiff: [],
  lanFilter: "all",
  lanCollapsedGroups: new Set(),
  lanExpandedChildren: new Set(),
  lanPushSelected: new Set(),       // main conversation IDs selected on left (local -> remote)
  lanPullSelected: new Set(),       // main conversation IDs selected on right (remote -> local)
  lanPushChildSelected: new Set(),  // child IDs (SubAgent or /btw) selected on left
  lanPullChildSelected: new Set(),  // child IDs (SubAgent or /btw) selected on right
  // Rollback modal
  pendingRollbackPreview: null,
};

const LOCAL_CSRF = document.querySelector('meta[name="agy-csrf"]')?.content || "";

const DIFF_LABELS = {
  only_remote: "仅对端",
  only_local: "仅本端",
  remote_newer: "← 对端较新",
  local_newer: "本端较新 →",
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

function isMainConversation(c) {
  return Boolean(c) && !c.is_subagent && !c.parent_conversation_id;
}

function getChildSummary(c) {
  if (!c) return { total: 0, subagentCount: 0, sideQCount: 0, tooltip: "" };
  const sub = Number(c.subagent_count ?? c.subagent_ids?.length ?? 0);
  const sq = Number(c.side_question_count ?? c.side_question_ids?.length ?? 0);
  const childrenLen = Array.isArray(c.children) ? c.children.length : 0;
  const legacyLen = Array.isArray(c.child_ids) ? c.child_ids.length : 0;
  const total = Math.max(sub + sq, childrenLen, legacyLen);
  const parts = [];
  if (sub > 0) parts.push(`${sub} 个 SubAgent`);
  if (sq > 0) parts.push(`${sq} 个侧边提问 (/btw)`);
  if (!parts.length && total > 0) parts.push(`${total} 个子对话`);
  return { total, subagentCount: sub, sideQCount: sq, tooltip: parts.join("，") };
}

function compareBySort(a, b, sortBy, getters) {
  if (sortBy === "created") {
    return String(getters.created(b) || "").localeCompare(String(getters.created(a) || ""));
  }
  if (sortBy === "title") {
    return String(getters.title(a) || "").localeCompare(String(getters.title(b) || ""), "zh-CN");
  }
  if (sortBy === "steps") {
    const diff = Number(getters.steps(b) || 0) - Number(getters.steps(a) || 0);
    if (diff !== 0) return diff;
  }
  if (sortBy === "size") {
    const diff = Number(getters.size(b) || 0) - Number(getters.size(a) || 0);
    if (diff !== 0) return diff;
  }
  return String(getters.updated(b) || "").localeCompare(String(getters.updated(a) || ""));
}

const CONV_SORT_GETTERS = {
  updated: (c) => c.last_modified_time || "",
  created: (c) => c.created_time || c.last_modified_time || "",
  title: (c) => c.title || "",
  steps: (c) => Number(c.step_count || 0),
  size: (c) => Number(c.db_size || 0) + Number(c.brain_size || 0),
};

const LAN_DIFF_SORT_GETTERS = {
  updated: (x) => x.sort_time || x.local?.last_modified_time || x.remote?.last_modified_time || "",
  created: (x) => x.created_time || x.sort_time || "",
  title: (x) => x.title || "",
  steps: (x) => Math.max(Number(x.local?.step_count || 0), Number(x.remote?.step_count || 0)),
  size: (x) =>
    Math.max(
      Number(x.local?.db_size || 0) + Number(x.local?.brain_size || 0),
      Number(x.remote?.db_size || 0) + Number(x.remote?.brain_size || 0)
    ),
};

function buildForkTreeRows(
  items,
  getId,
  getForkParentId,
  getTime,
  allTitleMap = null,
  rootComparator = null
) {
  const byId = new Map();
  for (const it of items) {
    byId.set(getId(it), it);
  }

  const childrenMap = new Map();
  const roots = [];
  for (const it of items) {
    const id = getId(it);
    const pid = getForkParentId(it) || "";
    if (pid && pid !== id && byId.has(pid)) {
      if (!childrenMap.has(pid)) childrenMap.set(pid, []);
      childrenMap.get(pid).push(it);
    } else {
      roots.push(it);
    }
  }

  if (rootComparator) {
    roots.sort(rootComparator);
  } else {
    roots.sort((a, b) => String(getTime(b) || "").localeCompare(String(getTime(a) || "")));
  }
  for (const arr of childrenMap.values()) {
    arr.sort((a, b) => String(getTime(a) || "").localeCompare(String(getTime(b) || "")));
  }

  const rows = [];
  const visited = new Set();

  function walk(it, depth, isLast, ancestorHasNext) {
    const id = getId(it);
    if (visited.has(id)) return;
    visited.add(id);

    const pid = getForkParentId(it) || "";
    let externalParentTitle = "";
    if (depth === 0 && pid && !byId.has(pid)) {
      externalParentTitle = allTitleMap?.get(pid) || pid.slice(0, 8);
    }

    rows.push({
      item: it,
      depth,
      isLast,
      ancestorHasNext: [...ancestorHasNext],
      externalParentTitle,
    });

    const kids = childrenMap.get(id) || [];
    kids.forEach((child, idx) => {
      const childIsLast = idx === kids.length - 1;
      const nextAnc = depth === 0 ? [] : [...ancestorHasNext, !isLast];
      walk(child, depth + 1, childIsLast, nextAnc);
    });
  }

  roots.forEach((r, idx) => walk(r, 0, idx === roots.length - 1, []));

  // Safety net: if a cycle existed in data, emit any unvisited items as roots
  for (const it of items) {
    if (!visited.has(getId(it))) {
      walk(it, 0, true, []);
    }
  }
  return rows;
}

function renderForkPrefixHtml(treeMeta) {
  if (!treeMeta || treeMeta.depth <= 0) return "";
  let prefix = "";
  for (const hasNext of treeMeta.ancestorHasNext || []) {
    prefix += hasNext ? "│  " : "   ";
  }
  prefix += treeMeta.isLast ? "└─ " : "├─ ";
  return `<span class="fork-prefix" title="Fork 分支对话">${esc(prefix)}</span>`;
}

function groupConversationsByWorkspace(convs, sortBy = "updated") {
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
        totalSteps: 0,
        maxUpdated: "",
        maxCreated: "",
      });
    }
    const g = groups.get(key);
    g.items.push(c);
    g.totalSize += (c.db_size || 0) + (c.brain_size || 0);
    g.totalSteps += Number(c.step_count || 0);
    const u = c.last_modified_time || "";
    const cr = c.created_time || u;
    if (u > g.maxUpdated) g.maxUpdated = u;
    if (cr > g.maxCreated) g.maxCreated = cr;
  }

  const list = [...groups.values()];
  for (const g of list) {
    g.items.sort((a, b) => compareBySort(a, b, sortBy, CONV_SORT_GETTERS));
  }
  list.sort((a, b) => {
    if (sortBy === "title") return a.project_name.localeCompare(b.project_name, "zh-CN");
    if (sortBy === "created") return b.maxCreated.localeCompare(a.maxCreated);
    if (sortBy === "steps") return b.totalSteps - a.totalSteps || b.maxUpdated.localeCompare(a.maxUpdated);
    if (sortBy === "size") return b.totalSize - a.totalSize || b.maxUpdated.localeCompare(a.maxUpdated);
    return b.maxUpdated.localeCompare(a.maxUpdated);
  });
  return list;
}

// ---------- Shared Antigravity-style View Options Popover ----------
function updateViewSummary(scope) {
  const opts = state.viewOpts[scope];
  const el = document.getElementById(`${scope}ViewSummary`);
  if (!el || !opts) return;
  const gShort = VIEW_GROUP_OPTIONS.find((x) => x.value === opts.groupBy)?.short || opts.groupBy;
  const sShort = VIEW_SORT_OPTIONS.find((x) => x.value === opts.sortBy)?.short || opts.sortBy;
  const extras = [];
  if (opts.forkTree) extras.push("分支树");
  if (!opts.showArchived) extras.push("隐藏归档");
  el.textContent = [gShort, sShort, ...extras].join(" · ");
}

function renderViewMenu(scope) {
  const opts = state.viewOpts[scope];
  const pop = document.getElementById(`${scope}ViewPopover`);
  if (!pop || !opts) return;

  const groupHtml = VIEW_GROUP_OPTIONS.map((o) => {
    const active = opts.groupBy === o.value;
    return `
      <button type="button" class="view-menu-option ${active ? "active" : ""}" data-vm-group="${o.value}">
        <span>${esc(o.label)}</span>
        <span class="view-menu-check">${active ? "✓" : ""}</span>
      </button>
    `;
  }).join("");

  const sortHtml = VIEW_SORT_OPTIONS.map((o) => {
    const active = opts.sortBy === o.value;
    return `
      <button type="button" class="view-menu-option ${active ? "active" : ""}" data-vm-sort="${o.value}">
        <span>${esc(o.label)}</span>
        <span class="view-menu-check">${active ? "✓" : ""}</span>
      </button>
    `;
  }).join("");

  pop.innerHTML = `
    <div class="view-menu-section">
      <div class="view-menu-heading">分组方式</div>
      ${groupHtml}
    </div>
    <div class="view-menu-section">
      <div class="view-menu-heading">排序方式</div>
      ${sortHtml}
    </div>
    <div class="view-menu-section">
      <div class="view-menu-heading">显示设置</div>
      <label class="view-menu-checkbox">
        <input type="checkbox" data-vm-toggle="forkTree" ${opts.forkTree ? "checked" : ""} />
        <span>以 Fork 分支树显示</span>
      </label>
      <label class="view-menu-checkbox">
        <input type="checkbox" data-vm-toggle="showArchived" ${opts.showArchived ? "checked" : ""} />
        <span>显示归档项目</span>
      </label>
    </div>
  `;

  const applyChange = () => {
    updateViewSummary(scope);
    renderViewMenu(scope);
    if (scope === "move") renderMoveView();
    else if (scope === "sess") renderSessionList();
    else if (scope === "lan") renderLanDualView();
  };

  pop.querySelectorAll("[data-vm-group]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      opts.groupBy = btn.dataset.vmGroup;
      applyChange();
    });
  });

  pop.querySelectorAll("[data-vm-sort]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      opts.sortBy = btn.dataset.vmSort;
      applyChange();
    });
  });

  pop.querySelectorAll("[data-vm-toggle]").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      e.stopPropagation();
      opts[cb.dataset.vmToggle] = cb.checked;
      applyChange();
    });
  });
}

function closeAllViewMenus(exceptScope = null) {
  for (const sc of ["move", "sess", "lan"]) {
    if (sc === exceptScope) continue;
    document.getElementById(`${sc}ViewPopover`)?.classList.add("hidden");
  }
}

function initViewMenus() {
  for (const sc of ["move", "sess", "lan"]) {
    updateViewSummary(sc);
    renderViewMenu(sc);
  }
  document.querySelectorAll(".btn-view-trigger").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const sc = btn.dataset.viewScope;
      const pop = document.getElementById(`${sc}ViewPopover`);
      const willOpen = pop.classList.contains("hidden");
      closeAllViewMenus();
      if (willOpen) {
        renderViewMenu(sc);
        pop.classList.remove("hidden");
      }
    });
  });
  document.querySelectorAll(".view-menu-popover").forEach((pop) => {
    pop.addEventListener("click", (e) => e.stopPropagation());
  });
  document.addEventListener("click", () => closeAllViewMenus());
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeAllViewMenus();
  });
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
    renderSnapshots(data.snapshots, data.snapshots_total_size);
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

  const verEl = document.getElementById("localVerText");
  if (verEl) {
    const agyVer = data.antigravity_version ? `AGY v${data.antigravity_version}` : "AGY 未知";
    verEl.textContent = `${agyVer} · Sync v${data.version || ""}`;
  }

  const totalEl = document.getElementById("snapTotalSize");
  if (totalEl) {
    totalEl.textContent = fmtSize(data.snapshots_total_size || 0);
  }
  const maxInp = document.getElementById("settingMaxSnapshots");
  if (maxInp && data.settings && document.activeElement !== maxInp) {
    maxInp.value = String(data.settings.max_snapshots ?? 20);
  }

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

// ---------- Tab 1: Workspace Move (Unified View Options + Smart Button) ----------
function getFilteredMoveConvs() {
  const opts = state.viewOpts.move;
  const convs = (state.status?.conversations || []).filter(isMainConversation);
  const projId = document.getElementById("moveFilterProject").value;
  const q = document.getElementById("moveSearch").value.trim().toLowerCase();
  const filtered = convs.filter((c) => {
    if (!opts.showArchived && c.archived) return false;
    if (projId && c.project_id !== projId) return false;
    if (q && !c.title.toLowerCase().includes(q) && !c.conversation_id.toLowerCase().includes(q)) {
      return false;
    }
    return true;
  });
  filtered.sort((a, b) => compareBySort(a, b, opts.sortBy, CONV_SORT_GETTERS));
  return filtered;
}

function buildMoveRowHtml(c, showWorkspaceCol, treeMeta = null) {
  const checked = state.moveSelected.has(c.conversation_id) ? "checked" : "";
  const childSum = getChildSummary(c);
  const forkTag =
    treeMeta && treeMeta.depth > 0
      ? `<span class="tag-fork">Fork</span>`
      : treeMeta?.externalParentTitle
      ? `<span class="tag-fork" title="分支自 ${esc(treeMeta.externalParentTitle)}">⑂ 分支自 ${esc(treeMeta.externalParentTitle.slice(0, 14))}</span>`
      : !treeMeta && c.fork_parent_id
      ? `<span class="tag-fork" title="由 ${esc(c.fork_parent_id)} Fork 而来">⑂ Fork</span>`
      : "";
  const tags = [
    c.pinned ? `<span class="tag-mini">置顶</span>` : "",
    c.archived ? `<span class="tag-mini">归档</span>` : "",
    forkTag,
    childSum.total > 0
      ? `<span class="tag-mini" title="${esc(childSum.tooltip)}">+${childSum.total} 子对话</span>`
      : "",
  ].join("");
  const wsTd = showWorkspaceCol
    ? `<td><span class="ws-badge">${esc(c.project_name)}</span><div class="ws-path">${esc(c.local_path)}</div></td>`
    : "";
  const prefixHtml = renderForkPrefixHtml(treeMeta);
  return `
    <tr>
      <td class="col-check"><input type="checkbox" class="move-cb" data-id="${esc(c.conversation_id)}" ${checked} /></td>
      <td>
        <div class="conv-title">${prefixHtml}${esc(c.title)}${tags}</div>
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
  const opts = state.viewOpts.move;
  const list = getFilteredMoveConvs();
  const flatWrap = document.getElementById("moveFlatWrap");
  const groupedWrap = document.getElementById("moveGroupedWrap");
  const titleMap = new Map(
    (state.status?.conversations || []).map((x) => [x.conversation_id, x.title])
  );
  const rootCmp = (a, b) => compareBySort(a, b, opts.sortBy, CONV_SORT_GETTERS);

  if (opts.groupBy === "none") {
    flatWrap.classList.remove("hidden");
    groupedWrap.classList.add("hidden");
    const tbody = document.getElementById("moveTableBody");
    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">没有匹配的本地对话</td></tr>`;
    } else if (opts.forkTree) {
      const treeRows = buildForkTreeRows(
        list,
        (c) => c.conversation_id,
        (c) => c.fork_parent_id,
        (c) => c.last_modified_time,
        titleMap,
        rootCmp
      );
      tbody.innerHTML = treeRows.map((row) => buildMoveRowHtml(row.item, true, row)).join("");
    } else {
      tbody.innerHTML = list.map((c) => buildMoveRowHtml(c, true, null)).join("");
    }
    bindMoveRowHandlers(tbody);
  } else {
    flatWrap.classList.add("hidden");
    groupedWrap.classList.remove("hidden");
    const groups = groupConversationsByWorkspace(list, opts.sortBy);
    if (!groups.length) {
      groupedWrap.innerHTML = `<div class="card empty-cell">没有匹配的本地对话</div>`;
    } else {
      groupedWrap.innerHTML = groups
        .map((g) => {
          const collapsed = state.moveCollapsedGroups.has(g.key);
          const idsAttr = g.items.map((x) => x.conversation_id).join(",");
          let innerRows = "";
          if (!collapsed) {
            if (opts.forkTree) {
              const treeRows = buildForkTreeRows(
                g.items,
                (c) => c.conversation_id,
                (c) => c.fork_parent_id,
                (c) => c.last_modified_time,
                titleMap,
                rootCmp
              );
              innerRows = treeRows.map((row) => buildMoveRowHtml(row.item, false, row)).join("");
            } else {
              innerRows = g.items.map((c) => buildMoveRowHtml(c, false, null)).join("");
            }
          }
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
                  <tbody>${innerRows}</tbody>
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
  const opts = state.viewOpts.sess;
  const all = (state.status?.conversations || []).filter(isMainConversation);
  const projId = document.getElementById("sessFilterProject").value;
  const q = document.getElementById("sessSearch").value.trim().toLowerCase();

  const filtered = all.filter((c) => {
    if (!opts.showArchived && c.archived) return false;
    if (projId && c.project_id !== projId) return false;
    if (!q) return true;
    if (state.sessFtsMap && state.sessFtsMap.has(c.conversation_id)) return true;
    if (
      c.title.toLowerCase().includes(q) ||
      c.conversation_id.toLowerCase().includes(q) ||
      c.project_name.toLowerCase().includes(q)
    ) {
      return true;
    }
    return (c.children || []).some(
      (ch) =>
        (ch.title || "").toLowerCase().includes(q) ||
        (ch.conversation_id || "").toLowerCase().includes(q)
    );
  });
  filtered.sort((a, b) => compareBySort(a, b, opts.sortBy, CONV_SORT_GETTERS));
  return filtered;
}

function buildSessItemHtml(c, treeMeta = null) {
  const active = state.sessActiveId === c.conversation_id ? "active" : "";
  const snip = state.sessFtsMap?.get(c.conversation_id) || "";
  const children = c.children || [];
  const childSum = getChildSummary(c);
  const hasActiveChild = children.some((ch) => ch.conversation_id === state.sessActiveId);
  const expanded = state.sessExpandedChildren.has(c.conversation_id) || hasActiveChild;
  const prefixHtml = renderForkPrefixHtml(treeMeta);
  const forkChip =
    treeMeta && treeMeta.depth > 0
      ? `<span class="tag-fork">Fork</span>`
      : treeMeta?.externalParentTitle
      ? `<span class="tag-fork" title="分支自 ${esc(treeMeta.externalParentTitle)}">⑂</span>`
      : !treeMeta && c.fork_parent_id
      ? `<span class="tag-fork" title="Fork 分支对话">⑂</span>`
      : "";

  const childToggleHtml =
    childSum.total > 0
      ? `<button type="button" class="sess-children-toggle" data-parent-id="${esc(c.conversation_id)}" title="${esc(childSum.tooltip)}">+${childSum.total} 子对话 ${expanded ? "▾" : "▸"}</button>`
      : "";

  let childrenHtml = "";
  if (expanded && children.length > 0) {
    childrenHtml = `
      <div class="sess-children-list">
        ${children
          .map((ch) => {
            const chActive = state.sessActiveId === ch.conversation_id ? "active" : "";
            const isBtw = ch.child_type === "side_question";
            const badge = isBtw
              ? `<span class="tag-btw">侧边提问</span>`
              : `<span class="tag-subagent">SubAgent</span>`;
            return `
              <div class="sess-child-item ${chActive}" data-id="${esc(ch.conversation_id)}" title="${esc(ch.title)}">
                <div class="sess-child-head">
                  ${badge}
                  <span class="sess-child-title">${esc(ch.title || ch.conversation_id.slice(0, 8))}</span>
                </div>
                <div class="sess-child-meta">
                  <span>${ch.step_count || 0} 步</span>
                  <span>${fmtTime(ch.last_modified_time)}</span>
                </div>
              </div>
            `;
          })
          .join("")}
      </div>
    `;
  }

  return `
    <div class="sess-item-wrap">
      <div class="sess-item ${active}" data-id="${esc(c.conversation_id)}">
        <div class="sess-item-title">${prefixHtml}${esc(c.title)}${forkChip}</div>
        <div class="sess-item-meta">
          <span>${esc(c.project_name)} · ${c.step_count} 步${childToggleHtml}</span>
          <span>${fmtTime(c.last_modified_time)}</span>
        </div>
        ${snip ? `<div class="sess-snippet">${esc(snip)}</div>` : ""}
      </div>
      ${childrenHtml}
    </div>
  `;
}

function renderSessionList() {
  const opts = state.viewOpts.sess;
  const list = getFilteredSessions();
  const wrap = document.getElementById("sessListWrap");
  const q = document.getElementById("sessSearch").value.trim();
  document.getElementById("sessCountBar").textContent = q
    ? `匹配 ${list.length} 条会话（含 FTS5）`
    : `共 ${list.length} 条会话`;

  if (!list.length) {
    wrap.innerHTML = `<div class="empty-cell">没有匹配的会话</div>`;
    return;
  }

  const titleMap = new Map(
    (state.status?.conversations || []).map((x) => [x.conversation_id, x.title])
  );
  const rootCmp = (a, b) => compareBySort(a, b, opts.sortBy, CONV_SORT_GETTERS);

  const renderItems = (items) => {
    if (opts.forkTree) {
      const treeRows = buildForkTreeRows(
        items,
        (c) => c.conversation_id,
        (c) => c.fork_parent_id,
        (c) => c.last_modified_time,
        titleMap,
        rootCmp
      );
      return treeRows.map((row) => buildSessItemHtml(row.item, row)).join("");
    }
    return items.map((c) => buildSessItemHtml(c, null)).join("");
  };

  if (opts.groupBy === "none") {
    wrap.innerHTML = renderItems(list);
  } else {
    const groups = groupConversationsByWorkspace(list, opts.sortBy);
    wrap.innerHTML = groups
      .map((g) => {
        const collapsed = state.sessCollapsedGroups.has(g.key);
        return `
          <div class="sess-group">
            <div class="sess-group-title" data-gkey="${esc(g.key)}">
              <span>${collapsed ? "▸" : "▾"} ${esc(g.project_name)}</span>
              <span class="muted">${g.items.length}</span>
            </div>
            ${collapsed ? "" : renderItems(g.items)}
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

  wrap.querySelectorAll(".sess-children-toggle").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const pid = btn.dataset.parentId;
      if (state.sessExpandedChildren.has(pid)) state.sessExpandedChildren.delete(pid);
      else state.sessExpandedChildren.add(pid);
      renderSessionList();
    });
  });

  wrap.querySelectorAll(".sess-item").forEach((el) => {
    el.addEventListener("click", () => openSessionDetail(el.dataset.id));
  });

  wrap.querySelectorAll(".sess-child-item").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      openSessionDetail(el.dataset.id);
    });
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

  // Context banner for child conversations (SubAgent / /btw) or Forked conversations
  const ctxBanner = document.getElementById("sessContextBanner");
  const ctxParts = [];
  if (c.child_type === "side_question") {
    ctxParts.push(`<span class="tag-btw">/btw 侧边提问</span>`);
    if (c.parent_conversation_id) {
      ctxParts.push(
        `<button type="button" class="context-link-btn" data-jump-id="${esc(c.parent_conversation_id)}">← 返回主对话：${esc(c.parent_title || c.parent_conversation_id.slice(0, 8))}</button>`
      );
    }
  } else if (c.child_type === "subagent") {
    ctxParts.push(`<span class="tag-subagent">SubAgent 子代理</span>`);
    if (c.parent_conversation_id) {
      ctxParts.push(
        `<button type="button" class="context-link-btn" data-jump-id="${esc(c.parent_conversation_id)}">← 返回主对话：${esc(c.parent_title || c.parent_conversation_id.slice(0, 8))}</button>`
      );
    }
  }
  if (c.fork_parent_id) {
    ctxParts.push(
      `<button type="button" class="context-link-btn" data-jump-id="${esc(c.fork_parent_id)}">⑂ 分支自：${esc(c.fork_parent_title || c.fork_parent_id.slice(0, 8))}</button>`
    );
  }
  if (ctxParts.length) {
    ctxBanner.innerHTML = ctxParts.join("");
    ctxBanner.classList.remove("hidden");
    ctxBanner.querySelectorAll(".context-link-btn").forEach((btn) => {
      btn.addEventListener("click", () => openSessionDetail(btn.dataset.jumpId));
    });
  } else {
    ctxBanner.innerHTML = "";
    ctxBanner.classList.add("hidden");
  }

  const modelTxt = st.models?.length ? ` · 模型: ${st.models.join(", ")}` : "";
  const tokTxt =
    st.total_input_tokens || st.total_output_tokens
      ? ` · Tokens: 入 ${(st.total_input_tokens / 1000).toFixed(1)}k / 出 ${(st.total_output_tokens / 1000).toFixed(1)}k`
      : "";
  document.getElementById("sessMetaStats").textContent =
    `${st.user_turns} 轮提问 · ${st.tool_calls_count} 次工具调用${modelTxt}${tokTxt}`;

  document.getElementById("sessArtifactCount").textContent = String((d.artifacts || []).length);
  document.getElementById("sessChildCount").textContent = String((c.children || []).length);

  const retCount = st.retracted_count || 0;
  document.getElementById("retractedCountTag").textContent = retCount > 0 ? `(${retCount})` : "";

  // Pane switch buttons
  document.querySelectorAll("#sessPaneSwitch .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.pane === state.sessPane);
  });
  const isTimeline = state.sessPane === "timeline";
  const isArtifacts = state.sessPane === "artifacts";
  const isChildren = state.sessPane === "children";
  document.getElementById("sessTimelineWrap").classList.toggle("hidden", !isTimeline);
  document.getElementById("sessTimelineToggles").classList.toggle("hidden", !isTimeline);
  document.getElementById("sessInChatSearch").classList.toggle("hidden", !isTimeline);
  document.getElementById("sessArtifactsPane").classList.toggle("hidden", !isArtifacts);
  document.getElementById("sessChildrenPane").classList.toggle("hidden", !isChildren);

  if (isTimeline) {
    renderSessionTimeline();
  } else if (isArtifacts) {
    renderSessionArtifacts();
  } else {
    renderSessionChildren();
  }
}

function renderSessionChildren() {
  const pane = document.getElementById("sessChildrenPane");
  const children = state.sessDetail?.conversation?.children || [];
  if (!children.length) {
    pane.innerHTML = `<div class="empty-cell">该对话没有关联的 SubAgent 或 /btw 侧边提问子对话</div>`;
    return;
  }
  pane.innerHTML = children
    .map((ch) => {
      const isBtw = ch.child_type === "side_question";
      const badge = isBtw
        ? `<span class="tag-btw">/btw 侧边提问</span>`
        : `<span class="tag-subagent">SubAgent${ch.agent_name ? ` · ${esc(ch.agent_name)}` : ""}</span>`;
      return `
        <div class="child-detail-card">
          <div class="child-detail-info">
            <div class="child-detail-title">
              ${badge}
              <span>${esc(ch.title || ch.conversation_id)}</span>
            </div>
            <div class="child-detail-meta">
              <code>${esc(ch.conversation_id)}</code> · ${ch.step_count || 0} 步 · ${fmtSize(ch.db_size_bytes || 0)} · ${fmtTime(ch.last_modified_time)}
            </div>
          </div>
          <button type="button" class="btn btn-primary btn-xs btn-open-child" data-id="${esc(ch.conversation_id)}">查看内容</button>
        </div>
      `;
    })
    .join("");

  pane.querySelectorAll(".btn-open-child").forEach((btn) => {
    btn.addEventListener("click", () => {
      const parentId = state.sessDetail?.conversation?.conversation_id;
      if (parentId) state.sessExpandedChildren.add(parentId);
      openSessionDetail(btn.dataset.id);
    });
  });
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
    if (m.role === "system" && !showSystem && !m.is_subagent_prompt) continue;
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
        : m.is_subagent_prompt
        ? "SubAgent 任务指令"
        : "系统消息";

    const cardRoleClass = m.is_subagent_prompt ? "role-subagent-prompt" : `role-${esc(m.role)}`;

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
      <article class="msg-card ${cardRoleClass} ${m.retracted ? "is-retracted" : ""}" ${turnAttrs}>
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

// ---------- Tab 3: LAN Sync (Dual-Pane Side-by-Side Aligned View) ----------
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
    state.lanVersionCheck = res.version_check || null;
    state.lanLocalDeviceName = res.local_device_name || state.status?.device_name || "本端";
    state.lanLocalProjects = res.local_projects || state.status?.projects || [];
    state.lanDiff = res.diff || [];
    state.lanPushSelected.clear();
    state.lanPullSelected.clear();
    state.lanPushChildSelected.clear();
    state.lanPullChildSelected.clear();
    state.lanExpandedChildren.clear();
    renderLanPeerStatus();
    renderLanDualView();
    document.getElementById("lanDiffSection").classList.remove("hidden");
    toast(`已连接对端设备：${res.peer.device_name}（共比对 ${state.lanDiff.length} 条对话）`);
  } catch (err) {
    toast(err.message, "err");
  }
}

function renderLanPeerStatus() {
  const p = state.lanPeer;
  const box = document.getElementById("lanPeerStatus");
  const warnBox = document.getElementById("lanVersionWarn");
  if (!p) {
    box.classList.add("hidden");
    warnBox.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  const agyTxt = p.antigravity_running
    ? `<span style="color:#fca5a5;font-weight:700;">⚠ 对端 Antigravity 仍在运行（需关闭后才能推送/拉取）</span>`
    : `<span style="color:#34d399;font-weight:700;">✔ 对端 Antigravity 已关闭（可安全同步）</span>`;
  const peerAgyVer = p.antigravity_version ? `AGY v${esc(p.antigravity_version)}` : "AGY 版本未知";
  const peerSyncVer = p.agy_sync_version ? `Sync v${esc(p.agy_sync_version)}` : "";
  box.innerHTML = `
    <div>
      已连接：<strong>${esc(p.device_name)}</strong> (<code>${esc(p.host)}:${p.port}</code>) ·
      <span class="tag-version">${peerAgyVer}${peerSyncVer ? ` · ${peerSyncVer}` : ""}</span> ·
      对端工作区 ${p.projects?.length || 0} 个
    </div>
    <div>${agyTxt}</div>
  `;

  const vc = state.lanVersionCheck;
  const warnings = [];
  if (vc && vc.antigravity_match === false) {
    warnings.push(
      `Antigravity 客户端版本不一致：本端 <strong>v${esc(vc.local_antigravity_version)}</strong> vs 对端 <strong>v${esc(vc.remote_antigravity_version)}</strong>`
    );
  }
  if (vc && vc.agy_sync_match === false) {
    warnings.push(
      `AGY-Sync 版本不一致：本端 <strong>v${esc(vc.local_agy_sync_version)}</strong> vs 对端 <strong>v${esc(vc.remote_agy_sync_version)}</strong>`
    );
  }
  if (warnings.length) {
    warnBox.innerHTML = `⚠ <strong>版本差异提示：</strong>${warnings.join("；")}。此提示仅作兼容性提醒，您仍可正常执行同步。`;
    warnBox.classList.remove("hidden");
  } else {
    warnBox.classList.add("hidden");
    warnBox.innerHTML = "";
  }
}

function matchesLanStatusFilter(status, filter) {
  if (filter === "all") return true;
  if (filter === "newer") return status === "local_newer" || status === "remote_newer";
  return status === filter;
}

function getFilteredLanDiff() {
  const opts = state.viewOpts.lan;
  const q = document.getElementById("lanSearch").value.trim().toLowerCase();
  return state.lanDiff.filter((item) => {
    if (!opts.showArchived && item.archived) return false;
    if (state.lanFilter === "synced") {
      if (item.status !== "synced" || item.children_has_diff) return false;
    } else if (state.lanFilter !== "all") {
      const mainMatch = matchesLanStatusFilter(item.status, state.lanFilter);
      const childMatch = (item.children_diff || []).some((ch) =>
        matchesLanStatusFilter(ch.status, state.lanFilter)
      );
      if (!mainMatch && !childMatch) return false;
    }
    if (q) {
      const childHay = (item.children_diff || [])
        .map((ch) => `${ch.title || ""} ${ch.conversation_id || ""}`)
        .join(" ");
      const hay = [
        item.title || "",
        item.conversation_id || "",
        item.project_name || "",
        item.local_path || "",
        childHay,
      ]
        .join(" ")
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function isLanParentReadyOnTarget(parentItem, direction) {
  if (!parentItem) return false;
  if (direction === "push") {
    return Boolean(parentItem.remote) || state.lanPushSelected.has(parentItem.conversation_id);
  }
  return Boolean(parentItem.local) || state.lanPullSelected.has(parentItem.conversation_id);
}

function setLanParentSelection(parentItem, direction, checked) {
  if (!parentItem) return;
  const isPush = direction === "push";
  const mainSet = isPush ? state.lanPushSelected : state.lanPullSelected;
  const childSet = isPush ? state.lanPushChildSelected : state.lanPullChildSelected;
  const sideKey = isPush ? "local" : "remote";
  const cid = parentItem.conversation_id;

  if (checked) {
    if (!parentItem[sideKey]) return;
    mainSet.add(cid);
    // Default select-all for all children present on this side
    for (const ch of parentItem.children_diff || []) {
      if (ch[sideKey]) childSet.add(ch.conversation_id);
    }
  } else {
    mainSet.delete(cid);
    for (const ch of parentItem.children_diff || []) {
      childSet.delete(ch.conversation_id);
    }
  }
}

function buildLanSideCardHtml(conv, side, item, treeMeta = null) {
  if (!conv) {
    return `<div class="lan-empty-slot">${side === "local" ? "本端无此对话" : "对端无此对话"}</div>`;
  }
  const cid = conv.conversation_id;
  const isPush = side === "local";
  const selected = isPush ? state.lanPushSelected.has(cid) : state.lanPullSelected.has(cid);
  const cbClass = isPush ? "lan-push-cb" : "lan-pull-cb";
  const cardSelClass = selected ? (isPush ? "selected-push" : "selected") : "";
  const prefixHtml = renderForkPrefixHtml(treeMeta);
  const forkChip =
    treeMeta && treeMeta.depth > 0
      ? `<span class="tag-fork">Fork</span>`
      : treeMeta?.externalParentTitle
      ? `<span class="tag-fork" title="分支自 ${esc(treeMeta.externalParentTitle)}">⑂</span>`
      : !treeMeta && conv.fork_parent_id
      ? `<span class="tag-fork">⑂</span>`
      : "";
  const archivedTag = conv.archived ? `<span class="tag-mini">归档</span>` : "";

  const childrenDiff = item.children_diff || [];
  const sideChildCount = childrenDiff.filter((ch) => Boolean(isPush ? ch.local : ch.remote)).length;
  const totalChildDiffs = childrenDiff.length;
  const expanded = state.lanExpandedChildren.has(cid);
  let childToggleHtml = "";
  if (totalChildDiffs > 0) {
    const diffCount = Number(item.children_diff_count || 0);
    const diffBadge = diffCount > 0 ? ` · ${diffCount}差异` : "";
    const label = sideChildCount > 0 ? `+${sideChildCount} 子对话${diffBadge}` : `对端+${totalChildDiffs}子对话`;
    childToggleHtml = `<button type="button" class="lan-children-toggle ${diffCount > 0 ? "has-diff" : ""}" data-parent-id="${esc(cid)}" title="点击展开/折叠双端子对话对比">${esc(label)} ${expanded ? "▾" : "▸"}</button>`;
  }

  const sizeVal = (conv.db_size || 0) + (conv.brain_size || 0);

  return `
    <label class="lan-conv-card ${cardSelClass}">
      <input type="checkbox" class="${cbClass}" data-id="${esc(cid)}" ${selected ? "checked" : ""} />
      <div class="lan-conv-body">
        <div class="lan-conv-title">${prefixHtml}${esc(conv.title || "(无标题对话)")}${archivedTag}${forkChip}${childToggleHtml}</div>
        <div class="lan-conv-meta">
          <span>${conv.step_count || 0} 步 · ${fmtSize(sizeVal)} · <code>${esc(cid.slice(0, 8))}</code></span>
          <span>${fmtTime(conv.last_modified_time)}</span>
        </div>
      </div>
    </label>
  `;
}

function buildLanChildSideCardHtml(chConv, side, chItem, parentItem) {
  if (!chConv) {
    return `<div class="lan-empty-slot">${side === "local" ? "本端无此子对话" : "对端无此子对话"}</div>`;
  }
  const chId = chItem.conversation_id;
  const isPush = side === "local";
  const direction = isPush ? "push" : "pull";
  const parentReady = isLanParentReadyOnTarget(parentItem, direction);
  const childSet = isPush ? state.lanPushChildSelected : state.lanPullChildSelected;
  const selected = parentReady && childSet.has(chId);
  const cbClass = isPush ? "lan-push-child-cb" : "lan-pull-child-cb";
  const cardSelClass = selected ? (isPush ? "selected-push" : "selected") : "";
  const disabledClass = parentReady ? "" : "disabled-card";
  const disabledAttr = parentReady ? "" : "disabled";
  const titleTip = parentReady
    ? "点击勾选/取消同步此子对话"
    : "目标端尚无主对话，请先勾选或同步主对话后再选择子对话";
  const isBtw = chItem.child_type === "side_question";
  const typeBadge = isBtw
    ? `<span class="tag-btw">侧边提问</span>`
    : `<span class="tag-subagent">SubAgent</span>`;
  const sizeVal = (chConv.db_size || 0) + (chConv.brain_size || 0);

  return `
    <label class="lan-conv-card lan-child-card ${cardSelClass} ${disabledClass}" title="${esc(titleTip)}">
      <input type="checkbox" class="${cbClass}" data-id="${esc(chId)}" data-parent-id="${esc(parentItem.conversation_id)}" ${selected ? "checked" : ""} ${disabledAttr} />
      <div class="lan-conv-body">
        <div class="lan-conv-title">${typeBadge}<span>${esc(chConv.title || chId.slice(0, 8))}</span></div>
        <div class="lan-conv-meta">
          <span>${chConv.step_count || 0} 步 · ${fmtSize(sizeVal)} · <code>${esc(chId.slice(0, 8))}</code></span>
          <span>${fmtTime(chConv.last_modified_time)}</span>
        </div>
      </div>
    </label>
  `;
}

function buildLanPairRowHtml(item, treeMeta = null) {
  const leftHtml = buildLanSideCardHtml(item.local, "local", item, treeMeta);
  const rightHtml = buildLanSideCardHtml(item.remote, "remote", item, treeMeta);
  const statusLabel = DIFF_LABELS[item.status] || item.status;
  const childrenDiff = item.children_diff || [];
  const expanded = state.lanExpandedChildren.has(item.conversation_id);
  const midChildBtn =
    childrenDiff.length > 0
      ? `<button type="button" class="lan-mid-child-btn lan-children-toggle ${item.children_has_diff ? "has-diff" : ""}" data-parent-id="${esc(item.conversation_id)}">${expanded ? "▾" : "▸"} ${childrenDiff.length}子${item.children_diff_count ? `/${item.children_diff_count}异` : ""}</button>`
      : "";

  let html = `
    <div class="lan-pair-row">
      <div class="lan-cell">${leftHtml}</div>
      <div class="lan-cell-mid">
        <span class="diff-badge diff-${esc(item.status)}">${esc(statusLabel)}</span>
        ${midChildBtn}
      </div>
      <div class="lan-cell">${rightHtml}</div>
    </div>
  `;

  if (expanded && childrenDiff.length > 0) {
    html += childrenDiff
      .map((ch) => {
        const cLeft = buildLanChildSideCardHtml(ch.local, "local", ch, item);
        const cRight = buildLanChildSideCardHtml(ch.remote, "remote", ch, item);
        const cStatus = DIFF_LABELS[ch.status] || ch.status;
        return `
          <div class="lan-pair-row lan-child-row">
            <div class="lan-cell">${cLeft}</div>
            <div class="lan-cell-mid">
              <span class="diff-badge diff-${esc(ch.status)}">${esc(cStatus)}</span>
            </div>
            <div class="lan-cell">${cRight}</div>
          </div>
        `;
      })
      .join("");
  }
  return html;
}

function sortLanItems(items, sortBy, preferPaired = true) {
  const rank = (it) => {
    if (it.local && it.remote) return 0;
    if (it.local) return 1;
    return 2;
  };
  return [...items].sort((a, b) => {
    if (preferPaired) {
      const r = rank(a) - rank(b);
      if (r !== 0) return r;
    }
    return compareBySort(a, b, sortBy, LAN_DIFF_SORT_GETTERS);
  });
}

function renderLanDualView() {
  const opts = state.viewOpts.lan;
  const list = getFilteredLanDiff();
  const body = document.getElementById("lanDualBody");
  const localCount = list.filter((x) => Boolean(x.local)).length;
  const remoteCount = list.filter((x) => Boolean(x.remote)).length;

  document.getElementById("lanLocalColTitle").textContent = `💻 本端 · ${state.lanLocalDeviceName || "本机"}`;
  document.getElementById("lanRemoteColTitle").textContent = `🌐 对端 · ${state.lanPeer?.device_name || "对端"}`;
  document.getElementById("lanLocalColMeta").textContent = `${localCount} 条`;
  document.getElementById("lanRemoteColMeta").textContent = `${remoteCount} 条`;

  if (!list.length) {
    body.innerHTML = `<div class="empty-cell">当前筛选条件下无对话</div>`;
    syncLanHeaderCheckboxes(list);
    updateLanButtons();
    return;
  }

  const byId = new Map(state.lanDiff.map((x) => [x.conversation_id, x]));
  const titleMap = new Map(state.lanDiff.map((x) => [x.conversation_id, x.title]));
  const rootCmp = (a, b) => {
    const rank = (it) => (it.local && it.remote ? 0 : it.local ? 1 : 2);
    const r = rank(a) - rank(b);
    if (r !== 0) return r;
    return compareBySort(a, b, opts.sortBy, LAN_DIFF_SORT_GETTERS);
  };

  const renderRows = (items) => {
    if (opts.forkTree) {
      const treeRows = buildForkTreeRows(
        items,
        (x) => x.conversation_id,
        (x) => x.fork_parent_id || x.local?.fork_parent_id || x.remote?.fork_parent_id || "",
        (x) => x.sort_time || x.local?.last_modified_time || x.remote?.last_modified_time || "",
        titleMap,
        rootCmp
      );
      return treeRows.map((row) => buildLanPairRowHtml(row.item, row)).join("");
    }
    return sortLanItems(items, opts.sortBy, true)
      .map((it) => buildLanPairRowHtml(it, null))
      .join("");
  };

  if (opts.groupBy === "none") {
    body.innerHTML = `<div class="lan-ws-group">${renderRows(list)}</div>`;
  } else {
    // Workspace-grouped dual-pane view: shared workspaces first, linked with sortBy within each tier
    const localProjKeys = new Set(
      (state.lanLocalProjects || []).map((p) => String(p.path_key || p.local_path || "").toLowerCase()).filter(Boolean)
    );
    const remoteProjKeys = new Set(
      (state.lanPeer?.projects || []).map((p) => String(p.path_key || p.local_path || "").toLowerCase()).filter(Boolean)
    );

    const groupMap = new Map();
    for (const item of list) {
      const pkey = String(item.path_key || item.local_path || item.project_name || "__unbound__").toLowerCase();
      if (!groupMap.has(pkey)) {
        groupMap.set(pkey, {
          key: pkey,
          project_name: item.project_name || "未绑定工作区",
          local_path: item.local_path || "",
          items: [],
          localIds: [],
          remoteIds: [],
          maxUpdated: "",
          maxCreated: "",
          totalSteps: 0,
          totalSize: 0,
        });
      }
      const g = groupMap.get(pkey);
      g.items.push(item);
      if (item.local) g.localIds.push(item.conversation_id);
      if (item.remote) g.remoteIds.push(item.conversation_id);
      const u = LAN_DIFF_SORT_GETTERS.updated(item);
      const cr = LAN_DIFF_SORT_GETTERS.created(item);
      if (u > g.maxUpdated) g.maxUpdated = u;
      if (cr > g.maxCreated) g.maxCreated = cr;
      g.totalSteps += LAN_DIFF_SORT_GETTERS.steps(item);
      g.totalSize += LAN_DIFF_SORT_GETTERS.size(item);
    }

    const groups = [...groupMap.values()].map((g) => {
      const hasLocal = g.localIds.length > 0 || localProjKeys.has(g.key);
      const hasRemote = g.remoteIds.length > 0 || remoteProjKeys.has(g.key);
      const tier = hasLocal && hasRemote ? 0 : hasLocal ? 1 : 2;
      return { ...g, hasLocal, hasRemote, tier };
    });

    groups.sort((a, b) => {
      if (a.tier !== b.tier) return a.tier - b.tier;
      if (opts.sortBy === "title") return a.project_name.localeCompare(b.project_name, "zh-CN");
      if (opts.sortBy === "created") return b.maxCreated.localeCompare(a.maxCreated);
      if (opts.sortBy === "steps") return b.totalSteps - a.totalSteps || b.maxUpdated.localeCompare(a.maxUpdated);
      if (opts.sortBy === "size") return b.totalSize - a.totalSize || b.maxUpdated.localeCompare(a.maxUpdated);
      return b.maxUpdated.localeCompare(a.maxUpdated);
    });

    body.innerHTML = groups
      .map((g) => {
        const collapsed = state.lanCollapsedGroups.has(g.key);
        const tierBadge =
          g.tier === 0
            ? `<span class="lan-ws-badge-shared">双端共有</span>`
            : g.tier === 1
            ? `<span class="lan-ws-badge-local">仅本端</span>`
            : `<span class="lan-ws-badge-remote">仅对端</span>`;
        const localGrpCb = g.localIds.length
          ? `<input type="checkbox" class="lan-grp-push-cb" data-ids="${esc(g.localIds.join(","))}" title="全选此工作区本端对话及子对话" />`
          : "";
        const remoteGrpCb = g.remoteIds.length
          ? `<input type="checkbox" class="lan-grp-pull-cb" data-ids="${esc(g.remoteIds.join(","))}" title="全选此工作区对端对话及子对话" />`
          : "";
        const rowsHtml = collapsed ? "" : renderRows(g.items);

        return `
          <div class="lan-ws-group">
            <div class="lan-ws-header ${collapsed ? "collapsed" : ""}">
              <div class="lan-ws-side">
                ${localGrpCb}
                <button type="button" class="ws-group-toggle lan-ws-toggle" data-gkey="${esc(g.key)}">${collapsed ? "▸" : "▾"}</button>
                <span class="lan-ws-name lan-ws-toggle" data-gkey="${esc(g.key)}">${esc(g.project_name)}</span>
                <span class="lan-ws-path" title="${esc(g.local_path)}">${esc(g.local_path)}</span>
                <span class="muted">${g.localIds.length}</span>
              </div>
              <div class="lan-ws-mid">${tierBadge}</div>
              <div class="lan-ws-side">
                ${remoteGrpCb}
                <span class="lan-ws-name lan-ws-toggle" data-gkey="${esc(g.key)}">${esc(g.project_name)}</span>
                <span class="lan-ws-path" title="${esc(g.local_path)}">${esc(g.local_path)}</span>
                <span class="muted">${g.remoteIds.length}</span>
              </div>
            </div>
            ${rowsHtml}
          </div>
        `;
      })
      .join("");

    body.querySelectorAll(".lan-ws-toggle").forEach((el) => {
      el.addEventListener("click", () => {
        const k = el.dataset.gkey;
        if (state.lanCollapsedGroups.has(k)) state.lanCollapsedGroups.delete(k);
        else state.lanCollapsedGroups.add(k);
        renderLanDualView();
      });
    });

    body.querySelectorAll(".lan-grp-push-cb").forEach((gcb) => {
      gcb.addEventListener("change", (e) => {
        const ids = (e.target.dataset.ids || "").split(",").filter(Boolean);
        ids.forEach((id) => setLanParentSelection(byId.get(id), "push", e.target.checked));
        renderLanDualView();
      });
    });

    body.querySelectorAll(".lan-grp-pull-cb").forEach((gcb) => {
      gcb.addEventListener("change", (e) => {
        const ids = (e.target.dataset.ids || "").split(",").filter(Boolean);
        ids.forEach((id) => setLanParentSelection(byId.get(id), "pull", e.target.checked));
        renderLanDualView();
      });
    });
  }

  // Expand / collapse children in lockstep across both columns
  body.querySelectorAll(".lan-children-toggle").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const pid = btn.dataset.parentId;
      if (state.lanExpandedChildren.has(pid)) state.lanExpandedChildren.delete(pid);
      else state.lanExpandedChildren.add(pid);
      renderLanDualView();
    });
  });

  // Main conversation checkboxes (auto-select / lock children)
  body.querySelectorAll(".lan-push-cb").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      setLanParentSelection(byId.get(id), "push", e.target.checked);
      renderLanDualView();
    });
  });

  body.querySelectorAll(".lan-pull-cb").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      setLanParentSelection(byId.get(id), "pull", e.target.checked);
      renderLanDualView();
    });
  });

  // Individual child checkboxes (SubAgent & /btw side-questions)
  body.querySelectorAll(".lan-push-child-cb").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const cid = e.target.dataset.id;
      if (e.target.checked) state.lanPushChildSelected.add(cid);
      else state.lanPushChildSelected.delete(cid);
      e.target.closest(".lan-conv-card")?.classList.toggle("selected-push", e.target.checked);
      updateLanButtons();
    });
  });

  body.querySelectorAll(".lan-pull-child-cb").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const cid = e.target.dataset.id;
      if (e.target.checked) state.lanPullChildSelected.add(cid);
      else state.lanPullChildSelected.delete(cid);
      e.target.closest(".lan-conv-card")?.classList.toggle("selected", e.target.checked);
      updateLanButtons();
    });
  });

  syncLanHeaderCheckboxes(list);
  updateLanButtons();
}

function syncLanHeaderCheckboxes(filteredList) {
  const localIds = filteredList.filter((x) => Boolean(x.local)).map((x) => x.conversation_id);
  const remoteIds = filteredList.filter((x) => Boolean(x.remote)).map((x) => x.conversation_id);

  const lcb = document.getElementById("lanLocalCheckAll");
  if (lcb) {
    const sel = localIds.filter((id) => state.lanPushSelected.has(id)).length;
    lcb.checked = localIds.length > 0 && sel === localIds.length;
    lcb.indeterminate = sel > 0 && sel < localIds.length;
  }

  const rcb = document.getElementById("lanRemoteCheckAll");
  if (rcb) {
    const sel = remoteIds.filter((id) => state.lanPullSelected.has(id)).length;
    rcb.checked = remoteIds.length > 0 && sel === remoteIds.length;
    rcb.indeterminate = sel > 0 && sel < remoteIds.length;
  }

  document.querySelectorAll(".lan-grp-push-cb").forEach((gcb) => {
    const ids = (gcb.dataset.ids || "").split(",").filter(Boolean);
    const sel = ids.filter((id) => state.lanPushSelected.has(id)).length;
    gcb.checked = ids.length > 0 && sel === ids.length;
    gcb.indeterminate = sel > 0 && sel < ids.length;
  });

  document.querySelectorAll(".lan-grp-pull-cb").forEach((gcb) => {
    const ids = (gcb.dataset.ids || "").split(",").filter(Boolean);
    const sel = ids.filter((id) => state.lanPullSelected.has(id)).length;
    gcb.checked = ids.length > 0 && sel === ids.length;
    gcb.indeterminate = sel > 0 && sel < ids.length;
  });
}

function collectLanTransferPayload(direction) {
  const isPush = direction === "push";
  const mainSet = isPush ? state.lanPushSelected : state.lanPullSelected;
  const childSet = isPush ? state.lanPushChildSelected : state.lanPullChildSelected;
  const sideKey = isPush ? "local" : "remote";

  const mainIds = [];
  const subagentIds = [];
  const sideQuestionIds = [];
  let hasConflict = false;

  for (const item of state.lanDiff) {
    const cid = item.conversation_id;
    const parentChecked = mainSet.has(cid) && Boolean(item[sideKey]);
    if (parentChecked) {
      mainIds.push(cid);
      if (item.status === "conflict") hasConflict = true;
    }
    const parentReady = isLanParentReadyOnTarget(item, direction);
    if (!parentReady) continue;

    for (const ch of item.children_diff || []) {
      if (!ch[sideKey] || !childSet.has(ch.conversation_id)) continue;
      if (ch.status === "conflict") hasConflict = true;
      if (ch.child_type === "side_question") {
        sideQuestionIds.push(ch.conversation_id);
      } else {
        subagentIds.push(ch.conversation_id);
      }
    }
  }

  return {
    mainIds,
    subagentIds,
    sideQuestionIds,
    allSummaryIds: [...mainIds, ...subagentIds],
    childCount: subagentIds.length + sideQuestionIds.length,
    totalCount: mainIds.length + subagentIds.length + sideQuestionIds.length,
    hasConflict,
  };
}

function formatLanCountLabel(payload) {
  if (payload.totalCount === 0) return "0";
  if (payload.childCount > 0 && payload.mainIds.length > 0) {
    return `${payload.mainIds.length}主+${payload.childCount}子`;
  }
  if (payload.childCount > 0 && payload.mainIds.length === 0) {
    return `${payload.childCount}子`;
  }
  return String(payload.mainIds.length);
}

function updateLanButtons() {
  const pullInfo = collectLanTransferPayload("pull");
  const pushInfo = collectLanTransferPayload("push");
  const localBlocked = Boolean(state.status?.antigravity_running);
  const remoteBlocked = Boolean(state.lanPeer?.antigravity_running);

  const btnPull = document.getElementById("btnLanPull");
  const btnPush = document.getElementById("btnLanPush");
  btnPull.disabled = !state.lanPeer || localBlocked || remoteBlocked || pullInfo.totalCount === 0;
  btnPush.disabled = !state.lanPeer || localBlocked || remoteBlocked || pushInfo.totalCount === 0;
  btnPull.textContent = `← 拉取选中到本地 (${formatLanCountLabel(pullInfo)})`;
  btnPush.textContent = `推送选中到对端 → (${formatLanCountLabel(pushInfo)})`;
}

async function doLanTransfer(direction) {
  if (!state.lanPeer) return;
  const payload = collectLanTransferPayload(direction);
  if (payload.totalCount === 0) return;

  const vc = state.lanVersionCheck;
  if (vc && vc.antigravity_match === false) {
    const okVer = confirm(
      `⚠ 两端 Antigravity 客户端版本不一致（本端 v${vc.local_antigravity_version} vs 对端 v${vc.remote_antigravity_version}）。\n\n这仅作兼容性提醒，操作前会自动备份快照。确认继续${direction === "pull" ? "拉取" : "推送"}吗？`
    );
    if (!okVer) return;
  }

  if (payload.hasConflict) {
    const ok = confirm(
      `选中的对话或子对话中包含「双端冲突」项，继续${direction === "pull" ? "拉取" : "推送"}将覆盖目标端版本（操作前会自动备份快照）。确认继续吗？`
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
        conversation_ids: payload.allSummaryIds,
        side_question_ids: payload.sideQuestionIds,
        include_children: false,
        auto_create_projects: autoCreate,
      }),
    });
    const sqNote = res.side_question_count ? `（含 ${res.side_question_count} 条侧边提问）` : "";
    toast(
      `${direction === "pull" ? "拉取" : "推送"}成功：共处理 ${res.count} 条对话${sqNote}（快照 ${res.snapshot_id}）`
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
    .filter(isMainConversation)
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

  const snapVerLabel = preview.snapshot_antigravity_version
    ? `Antigravity v${esc(preview.snapshot_antigravity_version)}`
    : "未记录";
  const curVerLabel = preview.current_antigravity_version
    ? `Antigravity v${esc(preview.current_antigravity_version)}`
    : "未知";

  let html = `
    <div class="impact-box">
      <div><strong>快照 ID：</strong><code>${esc(preview.snapshot_id)}</code>${preview.is_rollback_guard ? `<span class="tag-guard">回滚保护快照</span>` : ""}</div>
      <div><strong>操作说明：</strong>${esc(preview.details || preview.action)}</div>
      <div><strong>创建时间：</strong>${fmtTime(preview.created_at)} · 当时共 ${preview.snapshot_total_count} 条对话（当前 ${preview.current_total_count} 条）</div>
      <div><strong>版本信息：</strong>快照 ${snapVerLabel} / 当前本机 ${curVerLabel}</div>
    </div>
  `;

  if (preview.version_mismatch) {
    html += `
      <div class="impact-box warn">
        <strong>⚠ 客户端版本不一致：</strong>
        <div>该快照创建于 <strong>Antigravity v${esc(preview.snapshot_antigravity_version)}</strong>，而当前本机为 <strong>Antigravity v${esc(preview.current_antigravity_version)}</strong>。跨版本回滚可能存在 Schema 差异，此提示仅作警告，您仍可确认继续。</div>
      </div>
    `;
  }

  if (preview.is_rollback_guard) {
    html += `
      <div class="impact-box info">
        <strong>🔄 撤销上一次回滚（防嵌套保护）：</strong>
        <div>您正在恢复一份回滚保护快照，本次操作将直接还原到回滚前的状态，<strong>不会再生成新的嵌套 <code>pre_rollback</code> 快照</strong>。</div>
      </div>
    `;
  }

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
    ${
      preview.is_rollback_guard
        ? ""
        : `<div class="muted" style="font-size:12px;">💡 执行回滚前，AGY-Sync 会自动先创建一份 <code>pre_rollback</code> 保护快照（并自动替换更早的保护快照，避免无限嵌套）。</div>`
    }
  `;

  body.innerHTML = html;
  document.getElementById("rollbackModal").classList.remove("hidden");
}

function renderSnapshots(snapshots, totalSize = null) {
  const tbody = document.getElementById("snapTableBody");
  if (totalSize !== null) {
    const totalEl = document.getElementById("snapTotalSize");
    if (totalEl) totalEl.textContent = fmtSize(totalSize);
  }
  if (!snapshots || !snapshots.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">暂无备份快照（执行迁移或导入时将自动生成）</td></tr>`;
    return;
  }
  const blocked = Boolean(state.status?.antigravity_running);
  tbody.innerHTML = snapshots
    .map((s) => {
      const verBadge = s.antigravity_version
        ? `<span class="tag-version">AGY v${esc(s.antigravity_version)}</span>`
        : `<span class="muted">-</span>`;
      const guardTag = s.is_rollback_guard ? `<span class="tag-guard">回滚保护</span>` : "";
      return `
      <tr>
        <td><code>${esc(s.snapshot_id)}</code></td>
        <td>
          <div>${esc(s.action)}${guardTag}</div>
          ${s.details ? `<div class="ws-path">${esc(s.details)}</div>` : ""}
        </td>
        <td>${verBadge}</td>
        <td>${(s.conversation_ids || []).length} 条 · ${fmtSize(s.size_bytes || 0)}</td>
        <td class="col-time">${fmtTime(s.created_at)}</td>
        <td>
          <div class="snap-actions">
            <button class="btn btn-danger btn-xs btn-rollback" data-id="${esc(s.snapshot_id)}" ${blocked ? "disabled" : ""}>
              回滚预览
            </button>
            <button class="btn btn-secondary btn-xs btn-delete-snap" data-id="${esc(s.snapshot_id)}" title="永久删除此快照">
              删除
            </button>
          </div>
        </td>
      </tr>
    `;
    })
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

  tbody.querySelectorAll(".btn-delete-snap").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      const snapId = e.target.dataset.id;
      if (!confirm(`确定永久删除快照 ${snapId} 吗？删除后将无法通过该快照回滚。`)) return;
      try {
        const res = await apiJson("/api/snapshots/delete", {
          method: "POST",
          body: JSON.stringify({ snapshot_id: snapId }),
        });
        toast(`已删除快照 ${snapId}（释放 ${fmtSize(res.freed_bytes || 0)}）`);
        await refreshStatus();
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

  // Unified Antigravity-style view options menus (Move, Sessions, LAN)
  initViewMenus();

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
  document.getElementById("lanSearch").addEventListener("input", renderLanDualView);

  document.querySelectorAll("#lanFilterPills .pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      document.querySelectorAll("#lanFilterPills .pill").forEach((p) => p.classList.remove("active"));
      pill.classList.add("active");
      state.lanFilter = pill.dataset.filter;
      renderLanDualView();
    });
  });

  document.getElementById("lanLocalCheckAll").addEventListener("change", (e) => {
    getFilteredLanDiff()
      .filter((item) => Boolean(item.local))
      .forEach((item) => setLanParentSelection(item, "push", e.target.checked));
    renderLanDualView();
  });

  document.getElementById("lanRemoteCheckAll").addEventListener("change", (e) => {
    getFilteredLanDiff()
      .filter((item) => Boolean(item.remote))
      .forEach((item) => setLanParentSelection(item, "pull", e.target.checked));
    renderLanDualView();
  });

  document.getElementById("btnLanPull").addEventListener("click", () => doLanTransfer("pull"));
  document.getElementById("btnLanPush").addEventListener("click", () => doLanTransfer("push"));

  // Snapshot settings save & prune
  document.getElementById("btnSaveSnapSettings").addEventListener("click", async () => {
    const raw = Number(document.getElementById("settingMaxSnapshots").value);
    if (!Number.isFinite(raw) || raw < 0 || raw > 200) {
      toast("保留上限需为 0 ~ 200 之间的整数", "err");
      return;
    }
    try {
      const res = await apiJson("/api/settings", {
        method: "POST",
        body: JSON.stringify({ max_snapshots: Math.floor(raw) }),
      });
      const prunedCnt = (res.pruned_snapshot_ids || []).length;
      const limitTxt = res.settings.max_snapshots === 0 ? "不限制" : `最多 ${res.settings.max_snapshots} 个`;
      toast(`快照策略已保存（${limitTxt}）${prunedCnt ? `，已自动清理 ${prunedCnt} 个旧快照` : ""}`);
      await refreshStatus();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Offline archive tab
  document.getElementById("expSearch").addEventListener("input", renderExportTable);
  document.getElementById("expCheckAll").addEventListener("change", (e) => {
    const convs = (state.status?.conversations || []).filter(isMainConversation);
    convs.forEach((c) => {
      if (e.target.checked) state.expSelected.add(c.conversation_id);
      else state.expSelected.delete(c.conversation_id);
    });
    renderExportTable();
  });

  document.getElementById("btnArchiveExport").addEventListener("click", async () => {
    const ids = [...state.expSelected];
    if (!ids.length) return;
    const includeSideQuestions = document.getElementById("expIncludeSideQuestions").checked;
    try {
      const res = await fetch("/api/export/download", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(LOCAL_CSRF ? { "X-AGY-CSRF": LOCAL_CSRF } : {}),
        },
        body: JSON.stringify({
          conversation_ids: ids,
          include_side_questions: includeSideQuestions,
        }),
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
      const srcVer = data.source_antigravity_version
        ? ` · 来源 AGY v${data.source_antigravity_version}`
        : "";
      const sqCnt = data.side_question_count ? ` · 含 ${data.side_question_count} 条侧边提问` : "";
      const verWarn =
        data.source_antigravity_version &&
        state.status?.antigravity_version &&
        data.source_antigravity_version !== state.status.antigravity_version
          ? ` ⚠（与本机 v${state.status.antigravity_version} 不一致）`
          : "";
      meta.textContent = `来源设备：${data.source_device || "未知"}${srcVer}${verWarn} · 导出时间：${fmtTime(data.exported_at)} · 包含 ${state.impItems.length} 条对话${sqCnt}`;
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
      const backupNote = res.safety_snapshot_id
        ? `（已自动备份 ${res.safety_snapshot_id}）`
        : res.skipped_safety_backup
        ? "（撤销保护快照，未生成嵌套快照）"
        : "";
      toast(
        `${mode === "surgical" ? "行级精准回滚" : "整文件回滚"}完成：还原 ${res.restored_count} 项，清理 ${res.removed_count} 项${backupNote}`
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
      renderSnapshots(data.snapshots, data.snapshots_total_size);
    }
  } catch {
    // ignore background polling error
  }
}, 6000);
