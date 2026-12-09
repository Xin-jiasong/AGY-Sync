# AGY-Sync 安全加固验收报告（提交 `f663641d`）

检验目标：`D:\data\Code\vsCode\AGY-Sync` 提交 `f663641d`（`security: harden atomic writes, surgical rollback, fail-closed process check, CSRF/Host guards, and multi-root support`）。
检验方式：逐文件代码审计 + 运行全部 18 项单元测试 + 在隔离沙盒中复制本机真实数据与 9 份真实快照（含旧版无 `index_snapshot` 快照）做实测回滚、故障注入与边界探测（未改动任何真实 Antigravity 数据）。脚本：verify_hardening.py。

## 1. 验收总览：6 项原审计风险全部通过

| # | 原风险 | 修复情况 | 实测验证 |
|---|---|---|---|
| 1 | 三处存储非原子写入、缺少失败自动回滚 | ✅ **通过** | `move_conversations` 与 `import_bundle` 均改为两阶段提交：Phase 1 纯只读预计算并完成全部 DB/raw_summary/hub 指纹校验；Phase 2 写入异常时自动调用 `restore_snapshot(mode="full")`。在真实数据沙盒（含 WAL/SHM）中注入 `agyhub_summaries_proto.pb` 写入失败后，对话 `.db` 与索引库均完整回滚，`PRAGMA integrity_check` 与 FTS5 `integrity-check` 全为 `ok`。 |
| 2 | 回滚整文件覆盖导致丢失后续对话/消息且无提示 | ✅ **通过** | 新增 `preview_rollback`、前端回滚影响预览弹窗、默认 `surgical` 行级精准回滚，并在回滚前自动创建 `pre_rollback_*` 保护快照。在真实数据沙盒中将全部 9 份真实快照逐一预览（兼容旧版快照），并向最早的 12:40 快照（18 条 vs 当前 28 条）执行行级回滚：仅目标对话回退到 2 步，其余 27 条对话在索引库与 `hub.pb` 中逐字节完整保留；再通过 `pre_rollback_surgical` 成功撤销回滚，健康检查全为 `ok`。 |
| 3 | `tasklist` 异常时默认放行写入 | ✅ **通过** | `detect_running_antigravity_processes` 改为 fail-closed（加 10 秒超时，异常直接抛 `SafetyError`）；`server.py` 与前端均在检测失败时锁定写入并展示告警。 |
| 4 | 本地控制 API 缺少 CSRF / Origin / Host / Content-Type 校验 | ✅ **通过** | `_require_loopback` 校验回环 IP 与本地 `Host` 白名单（防 DNS Rebinding）；`_require_local_csrf` 校验 `Origin`、非简单请求 `Content-Type`（`application/json` 或 `application/zip`）及启动随机 256-bit `X-AGY-CSRF`（`hmac.compare_digest`）；前端所有 `apiJson`、`export/download`、`import/inspect` 均已携带令牌。实测跨源 `Origin`、`Origin: null`、`text/plain` POST、伪造 `Host`、`OPTIONS` 预检、缺失 CSRF 均被拒绝。 |
| 5 | 多根工作区裁剪与 Git 根清空 | ✅ **通过** | `list_projects` 读取全部 `folderUri` 根路径；`rewrite_trajectory_metadata` / `rewrite_raw_summary` 保留多根条目并在同路径重映射时保留主根的 `field 3`（git root）。 |
| 6 | 同名项目在 UI 与快照中难以区分 | ✅ **通过** | 快照名追加 8 位 `project_id` 前缀，元数据与表格增加含完整路径的 `details` 字段；前端工作区下拉框与确认框均显示 `[id前8位] — 完整路径`，同名项目在会话筛选器中也自动附带路径。 |

> [!TIP]
> 全部 18 项单元测试（含新增的 [test_hardening.py](../tests/test_hardening.py) 6 项测试）均通过：`Ran 18 tests in 3.950s — OK`。

## 2. 复检发现的新增细节与待完善项（非阻塞，建议顺手补齐）

以下 4 项为深度审计时发现的边界问题，**不影响当前日常迁移安全性**，建议作为后续小修补提交：

| # | 级别 | 问题与位置 | 复现/影响 | 建议修法 |
|---|---|---|---|---|
| A | 中 | **`snapshot_id` 缺少路径穿越校验**<br>[safety.py#L352](../agy_sync/safety.py#L352)、[#L594](../agy_sync/safety.py#L594) | 实测 `preview_rollback(paths, "../../outside_snap")` 与传入绝对路径均可绕过 `backup_root` 读取外部目录的 `meta.json`；若用于 `restore_snapshot`，会按 `meta.json` 覆盖或删除任意路径（虽有本机+CSRF 防护，仍应做纵深防御）。 | 增加 `_resolve_snapshot_dir(paths, snapshot_id)`：拒绝含 `/`、`\`、`..` 或绝对路径的 `snapshot_id`，并断言 `snap_dir.resolve().parent == paths.backup_root.resolve()`。 |
| B | 低中 | **`pre_rollback` 保护快照在两类场景下不够完整**<br>[safety.py#L603-L611](../agy_sync/safety.py#L603-L611) | ① 回滚 `import` 快照时会删除导入自动创建的项目 JSON，但 `pre_rollback` 未把这些 `extra_files` 纳入保护快照，撤销回滚后无法还原该项目配置；② 执行 `mode="full"` 回滚生成的 `pre_rollback_full` 仅记录了原快照的 `target_ids`，若用户后续按默认 `surgical` 模式去撤销 `pre_rollback_full`，无法找回被 `full` 覆盖掉的其他新对话。 | ① 生成 `pre_rollback` 时把待还原快照 `entries` 中的非全局额外文件也传入 `extra_files`；② 对 `pre_rollback_full` 标记 `recommended_mode="full"`（或把当时全量对话 ID 写入），避免误用 `surgical` 撤销。 |
| C | 低 | **其他轻微边界项** | ① [server.py#L225](../agy_sync/server.py#L225)：`if host and host not in ...` 放行了空 `Host` 头的 HTTP/1.0 请求（实测返回 200），建议改为 `if not host or host not in ...`；② [safety.py#L557](../agy_sync/safety.py#L557)：若快照时 `agyhub_summaries_proto.pb` 尚不存在（`snap_hub is None`），行级回滚不会从后来新建的 `hub.pb` 中移除导入条目；③ [safety.py#L221](../agy_sync/safety.py#L221)：项目名超过 ~39 字符时 `[:56]` 截断会切掉末尾 `_{target.id[:8]}`，建议把 `id[:8]` 放前面或先截断项目名；④ [proto_wire.py#L200-L203](../agy_sync/proto_wire.py#L200-L203)：多根项目第 2 个及以后的根在同路径重映射时仍会清空 `field 3`，且离线导出 `manifest.json` 尚未记录多根数组。 | 按需在下次维护时顺带修复即可。 |

## 3. 验收结论

**验收通过，可以放心用于日常本地跨工作区迁移与回滚。** 此前指出的 6 项安全与可靠性风险（尤其是两项中高风险：非原子写入与整文件回滚覆盖）均已按高标准落地，并经真实数据沙盒验证有效；仅剩 1 项中低风险纵深防御（`snapshot_id` 路径校验）和若干小边界问题，可在后续迭代顺手补齐。
