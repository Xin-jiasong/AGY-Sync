const state = {
  status: null,
  moveSelected: new Set(),
  expSelected: new Set(),
  lanPeer: null,
  lanDiff: [],
  lanFilter: "all",
  lanSelected: new Set(),
  impUploadId: null,
  impItems: [],
  impSelected: new Set(),
  impOverrides: {},
};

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

async function apiJson(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error || `请求失败 (${res.status})`);
  }
  return data;
}

// ---------- Load & Render Local Status ----------
async function refreshStatus() {
  try {
    const data = await apiJson("/api/status");
    state.status = data;
    renderHeader(data);
    renderProjectSelectors(data.projects);
    renderMoveTable();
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
  if (data.antigravity_running) {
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
  const prevFilter = filterSel.value;
  const prevTarget = targetSel.value;

  filterSel.innerHTML = `<option value="">全部工作区 (${projects.length})</option>`;
  targetSel.innerHTML = `<option value="">-- 请选择目标工作区 --</option>`;

  for (const p of projects) {
    const label = `${p.name} (${p.local_path})${p.exists_on_disk ? "" : " [目录不存在]"}`;
    const opt1 = new Option(label, p.id);
    const opt2 = new Option(label, p.id);
    filterSel.add(opt1);
    targetSel.add(opt2);
  }
  filterSel.value = prevFilter;
  targetSel.value = prevTarget;
}

// ---------- Tab 1: Workspace Move ----------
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

function renderMoveTable() {
  const list = getFilteredMoveConvs();
  const tbody = document.getElementById("moveTableBody");
  if (!list.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">没有匹配的本地对话</td></tr>`;
  } else {
    tbody.innerHTML = list
      .map((c) => {
        const checked = state.moveSelected.has(c.conversation_id) ? "checked" : "";
        const tags = [
          c.pinned ? `<span class="tag-mini">置顶</span>` : "",
          c.archived ? `<span class="tag-mini">归档</span>` : "",
          c.child_ids?.length ? `<span class="tag-mini">+${c.child_ids.length} 子对话</span>` : "",
        ].join("");
        return `
          <tr>
            <td class="col-check"><input type="checkbox" class="move-cb" data-id="${esc(c.conversation_id)}" ${checked} /></td>
            <td>
              <div class="conv-title">${esc(c.title)}${tags}</div>
              <div class="conv-id">${esc(c.conversation_id)}</div>
            </td>
            <td>
              <span class="ws-badge">${esc(c.project_name)}</span>
              <div class="ws-path">${esc(c.local_path)}</div>
            </td>
            <td class="col-num">${c.step_count}</td>
            <td class="col-size">${fmtSize((c.db_size || 0) + (c.brain_size || 0))}</td>
            <td class="col-time">${fmtTime(c.last_modified_time)}</td>
          </tr>
        `;
      })
      .join("");
  }

  tbody.querySelectorAll(".move-cb").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      if (e.target.checked) state.moveSelected.add(id);
      else state.moveSelected.delete(id);
      updateMoveButtons();
    });
  });
  updateMoveButtons();
}

function updateMoveButtons() {
  const count = state.moveSelected.size;
  document.getElementById("moveSelectedCount").textContent = `已选 ${count} 条`;
  const target = document.getElementById("moveTargetProject").value;
  const blocked = Boolean(state.status?.antigravity_running);
  document.getElementById("btnDoMove").disabled = blocked || count === 0 || !target;
}

// ---------- Tab 2: LAN Sync ----------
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

// ---------- Tab 3: Offline Archive ----------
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

// ---------- Tab 4: Snapshots ----------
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
        <td>${esc(s.action)}</td>
        <td>${(s.conversation_ids || []).length} 条</td>
        <td class="col-time">${fmtTime(s.created_at)}</td>
        <td>
          <button class="btn btn-danger btn-rollback" data-id="${esc(s.snapshot_id)}" ${blocked ? "disabled" : ""}>
            回滚到此快照
          </button>
        </td>
      </tr>
    `
    )
    .join("");

  tbody.querySelectorAll(".btn-rollback").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      const snapId = e.target.dataset.id;
      if (!confirm(`确定回滚到快照 ${snapId} 吗？这将还原当时受影响的数据库和文件。`)) return;
      try {
        const res = await apiJson("/api/snapshots/rollback", {
          method: "POST",
          body: JSON.stringify({ snapshot_id: snapId }),
        });
        toast(`回滚完成：还原 ${res.restored_count} 项，清理新增 ${res.removed_count} 项`);
        await refreshStatus();
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });
}

// ---------- Wire Up Events ----------
function initEvents() {
  // Tabs
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      tab.classList.add("active");
      document.getElementById(`tab-${tab.dataset.tab}`).classList.add("active");
    });
  });

  document.getElementById("btnRefreshAll").addEventListener("click", refreshStatus);

  document.getElementById("btnRotatePin").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/pin/rotate", { method: "POST" });
      document.getElementById("localPin").textContent = res.pin;
      toast(`已生成新的配对 PIN：${res.pin}`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Move tab
  document.getElementById("moveFilterProject").addEventListener("change", renderMoveTable);
  document.getElementById("moveSearch").addEventListener("input", renderMoveTable);
  document.getElementById("moveTargetProject").addEventListener("change", updateMoveButtons);

  document.getElementById("moveCheckAll").addEventListener("change", (e) => {
    const list = getFilteredMoveConvs();
    list.forEach((c) => {
      if (e.target.checked) state.moveSelected.add(c.conversation_id);
      else state.moveSelected.delete(c.conversation_id);
    });
    renderMoveTable();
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
    const targetName = document.getElementById("moveTargetProject").selectedOptions[0]?.text || targetId;
    if (!confirm(`确定将选中的 ${ids.length} 条对话移动到：\n${targetName}\n\n（移动前会自动备份快照）`)) {
      return;
    }
    try {
      const res = await apiJson("/api/move", {
        method: "POST",
        body: JSON.stringify({ conversation_ids: ids, target_project_id: targetId }),
      });
      state.moveSelected.clear();
      document.getElementById("moveCheckAll").checked = false;
      toast(`已成功移动 ${res.moved_ids.length} 条对话至「${res.target_project.name}」（快照 ${res.snapshot_id}）`);
      await refreshStatus();
    } catch (err) {
      toast(err.message, "err");
    }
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
        headers: { "Content-Type": "application/json" },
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
        headers: { "Content-Type": "application/zip" },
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
}

initEvents();
refreshStatus();
// Auto-refresh status & discovered LAN peers every 6 seconds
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
