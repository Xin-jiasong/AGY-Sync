w# AGY-Sync 迁移安全性检查报告（迁至 `normal` 工作区复检）

对话：`75e19afc-f808-4254-9b93-5370d97c9981`（标题「这是一次测试」）
复检时间：2026-12-07 16:36（本地）
检查方式：**全程只读**。将全部 4 个迁移前快照和当前实时文件复制到临时目录后再做分析，未改动任何 Antigravity 原始数据。脚本：audit_normal.py、deep_diff.py、verify_extra.py、check_branch.py、check_fts_and_strings.py、check_gen_ws.py。

## 1. 完整迁移历史（来自 `~/.agy-sync/backups`）

| # | 时间 (本地) | 快照 | 迁移前工作区 | 迁移后工作区 |
|---|---|---|---|---|
| 1 | 12:40:52 | `20261207_044052_466490_move_to_work` | `D:\data\Code\vsCode\Antigravity` (`53fe12d2`) | `D:\data\Code\vsCode\work` (`97620a3f`) |
| 2 | 13:08:08 | `20261207_050808_591080_move_to_Antigravity` | `D:\data\Code\vsCode\work` (`97620a3f`) | `D:\data\Code\vsCode\Antigravity` (`53fe12d2`) |
| 3 | 15:51:39 | `20261207_075139_060395_move_to_Antigravity` | `D:\data\Code\vsCode\Antigravity` (`53fe12d2`) | `D:\data\Code\Antigravity` (`85ea0b65`) |
| 4 | 16:21:49 | `20261207_082149_067273_move_to_normal` | `D:\data\Code\Antigravity` (`85ea0b65`) | **`D:\data\Code\Antigravity\normal` (`96bcb9f6`)** |

> [!NOTE]
> 旧项目 `85ea0b65`（`D:\data\Code\Antigravity`）已从 `~/.gemini/config/projects/` 移除，新项目 `96bcb9f6`（`normal`，目录 `D:\data\Code\Antigravity\normal` 实际存在于磁盘）于 16:21:38 注册。目前 `conversation_summaries.db` 中**没有任何对话残留引用已删除或未注册的 `project_id`**。

## 2. 当前文件状态检查结果：全部通过

| 检查项 | 结果 | 详情 |
|---|---|---|
| 目标目录与项目配置 | ✅ 正常 | `D:\data\Code\Antigravity\normal` 存在，项目 JSON `96bcb9f6-4c8d-434c-9952-812cfebbc735.json` 正常 |
| `conversations/<id>.db` 完整性 | ✅ ok | `PRAGMA integrity_check` = `ok`，WAL 模式，大小 688,128 B |
| `trajectory_metadata_blob.main` 字段 1 / 7 / 18 | ✅ 一致 | `file:///d:/data/Code/Antigravity/normal`、`file:///d%3A/data/Code/Antigravity/normal`、`96bcb9f6-4c8d-434c-9952-812cfebbc735` |
| `main` blob 字段顺序与非目标字段 | ✅ 完好 | 字段顺序保持 `[1, 2, 3, 6, 7, 15, 18, 25]`；第 4 次迁移前后仅字段 `[1, 7, 18]` 发生变化，无任何旧路径或旧 `project_id` 残留 |
| `conversation_summaries.db` / FTS5 完整性 | ✅ ok / ok | `PRAGMA integrity_check` 与 FTS5 `integrity-check` 均通过 |
| 索引表与 `raw_summary` 一致性 | ✅ 一致 | `workspace_uris`、`project_id`、`raw_summary` 的 field 9 和 field 17 全部指向 `normal` (`96bcb9f6`)，无旧路径残留 |
| FTS5 元数据与检索 | ✅ 正常 | `chunk_index = -1` 行 `workspace='normal'`、`project='normal'`；`MATCH 'workspace:normal'` 与 `'project:normal'` 均可命中该对话 |
| `agyhub_summaries_proto.pb` | ✅ 一致 | 共 22 条记录、无重复 key，该对话条目与 `conversation_summaries.raw_summary` 逐字节一致 |
| 其他对话是否受影响 | ✅ 无影响 | 4 次迁移均未修改其他任何对话的 `project_id` / `workspace_uris`，也无记录丢失（总数 22 条） |
| 历史记录完整性 | ✅ 正常 | steps 0–11 与迁移前逐字节完全一致；steps 12–14 在 16:25:08 更新（见下方说明） |
| 迁移后 Antigravity 实际运行验证 | ✅ 正常 | 16:25:08 在新工作区完成第 5 轮对话，`gen_metadata[5]` 中 Antigravity 注入的活跃工作区路径确认为 `d:\data\Code\Antigravity\normal` |
| `brain/`、`annotations/` 及 AGY-Sync 只读解析 | ✅ 完好 | `brain/`（11 个文件，33,997 B）与 `annotations/<id>.pbtxt` 完好；`list_conversations` 与 `read_conversation_detail` 均可无报错解析 |

> [!NOTE]
> **关于 steps 12–14 与 `parent_references` 的变化说明**：
> 与 `16:21:49` 迁移前快照相比，当前库的 steps 0–11 逐字节一致，但 steps 12–14 发生了替换、`trajectory_meta.trajectory_id` 由 `9f6d3067-...` 变为 `fea0cbbf-...`，且 `parent_references` 新增了 1 条指向旧轨迹 `9f6d3067-...`（分支点 step 11）的记录。对照 `transcript.jsonl` 可确认：这是迁移 3 分钟后（`16:25:08`）你在 Antigravity 中对第 12 步执行回退/重发（由「这是四次测试」改为「这是五次对话」）产生的原生轨迹分支行为，属于正常使用，并非 AGY-Sync 改动。

## 3. 代码层面安全性复核

`D:\data\Code\vsCode\AGY-Sync` 仓库仍停留在提交 `3a81e73`（工作区干净，未作新修改），因此前一次审计识别出的 6 项代码风险仍然存在：

| # | 风险 | 位置 | 严重度 |
|---|---|---|---|
| 1 | **三处存储写入非原子且无失败自动回滚**：先逐个改写对话 `.db`，再写 `conversation_summaries.db`，最后写 `agyhub_summaries_proto.pb`；`raw_summary` 指纹校验未前置，若中途报错会留下跨文件不一致状态 | [store.py#L431-L511](../agy_sync/store.py#L431-L511) | 中高 |
| 2 | **回滚为整文件覆盖且无丢失提示**：快照存的是整个索引库与 hub 文件，若此时回滚到早期快照（如 12:40 的快照），会丢失之后新增的 4 条对话索引（18 vs 22 条）以及本对话后续轮次 | [safety.py#L256-L297](../agy_sync/safety.py#L256-L297) | 中高 |
| 3 | **进程检测失败时默认放行**：`tasklist` 执行异常会返回空列表而非报错中止 | [safety.py#L56-L65](../agy_sync/safety.py#L56-L65) | 中 |
| 4 | **本地控制 API 缺少 Origin / Host / CSRF 令牌校验**：仅限制回环 IP，浏览器侧恶意页面仍可能通过 `text/plain` POST 或 DNS rebinding 触发 `/api/move` | [server.py#L142-L196](../agy_sync/server.py#L142-L196)、[#L410-L443](../agy_sync/server.py#L410-L443) | 中 |
| 5 | **多根工作区与 Git 根信息会被裁剪/清空**：重复的 field 1 会被丢弃，subfield 3 会被置空（本对话为单根且原为空，无影响） | [proto_wire.py#L134-L187](../agy_sync/proto_wire.py#L134-L187) | 低 |
| 6 | **同名项目在 UI 与快照名中难以区分**：快照名仅使用 `target.name`，未附带路径或 `project_id` 前缀 | UI / `create_snapshot` | 低 |

## 4. 综合结论

1. **当前对话（迁至 `normal` 后）状态：完全安全、健康、一致。** 三处元数据存储与实际目录/项目配置完全对齐，无旧工作区残留、无孤立项目引用、无数据库或 FTS5 损坏；迁移后 Antigravity 已在 `d:\data\Code\Antigravity\normal` 下正常续聊并更新索引，可以放心继续使用。
2. **AGY-Sync 迁移功能本身：正常路径下可靠，但边界/异常场景仍有隐患。** 只要在彻底关闭 Antigravity 的前提下正常迁移单根工作区对话，实测连续 4 次迁移均无损；不过在未修复风险 #1（原子写入与失败自动回滚）和风险 #2（回滚防覆盖提示/行级还原）前，仍建议**避免随意回滚到较早的旧快照**，并保持仅在 Antigravity 完全退出时执行迁移。
