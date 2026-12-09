# AGY-Sync 迁移安全性检查报告

对话：`75e19afc-f808-4254-9b93-5370d97c9981`（标题「这是一次测试」）
检查方式：**全程只读**。把 4 个迁移前快照和当前实时文件都复制到 scratch 后再分析，没有改动 Antigravity 的数据。脚本：agy_inspect.py、agy_inspect2.py、agy_inspect3.py

## 1. 迁移历史（来自 `~/.agy-sync/backups`）

| 时间 (本地) | 快照 | 迁移前工作区 | 迁移后工作区 |
|---|---|---|---|
| 12:40:52 | `..._move_to_work` | `D:\data\Code\vsCode\Antigravity` (53fe12d2) | `D:\data\Code\vsCode\work` (97620a3f) |
| 13:08:08 | `..._move_to_Antigravity` | `vsCode\work` | `D:\data\Code\vsCode\Antigravity` (53fe12d2) |
| 15:51:39 | `..._move_to_Antigravity` | `vsCode\Antigravity` | `D:\data\Code\Antigravity` (85ea0b65) |
| 16:21:49 | `..._move_to_normal` | `D:\data\Code\Antigravity` (85ea0b65) | **`D:\data\Code\Antigravity\normal` (96bcb9f6)** |

> [!NOTE]
> 最后一次迁移的目标是 `D:\data\Code\Antigravity`（项目 85ea0b65），**用户已确认这是主动操作，结果符合预期**。不过这两个项目都叫「Antigravity」，快照名也都是 `move_to_Antigravity`，从记录上分不出来（见风险 #6）。

## 2. 当前文件状态（第 4 次迁移后，21:08 复查）：一致、完好

| 检查项 | 结果 |
|---|---|
| `conversations/<id>.db` `PRAGMA integrity_check` | ✅ ok |
| `trajectory_metadata_blob.main` 字段 1 / 7 / 18 | ✅ `file:///d:/data/Code/Antigravity/normal`、`file:///d%3A/data/Code/Antigravity/normal`、`96bcb9f6-…`（normal） |
| 字段 6（conversation_id）及其他字段 2/3/15/25 | ✅ 每次迁移都逐字节保留，字段顺序不变 |
| 每次迁移改动的字段 | ✅ 只有 1、7、18（和设计一致） |
| `conversation_summaries.db` integrity / FTS5 integrity-check | ✅ ok / ok |
| `workspace_uris` / `project_id` / `raw_summary` f9、f17 | ✅ 都指向新工作区，相互一致 |
| FTS 元数据行（chunk_index = -1） | ✅ 存在，workspace/project 都是 `normal` |
| `agyhub_summaries_proto.pb` 条目 | ✅ 存在，与 `raw_summary` 逐字节相同，没有重复条目 |
| 其他对话的 project/workspace | ✅ 4 次迁移都没有被误改；索引中 24 条对话都没有指向已删除项目 |
| 对话历史 `steps` | ✅ 前 3 次迁移后历史都被完整保留（2→5→12→15）；第 4 次见下方说明 |
| 迁移后能否继续使用 | ✅ 每次迁移后 Antigravity 都能继续写入（最近一次在 16:25:08） |
| `brain/`、`annotations/` | ✅ 迁移不会改动它们，内容完好 |

> [!NOTE]
> `gen_metadata` 每次都有一行变化：上一状态的**最后一行** `data` 从约 100 KB 变成约 1.4 KB。这一行在 Antigravity 继续对话时被它自己压缩了。AGY-Sync 的代码只会 `UPDATE trajectory_metadata_blob`，不涉及这张表。`raw_summary.f17` 比主 blob 少一个字段 15，这在迁移前的原生数据里就是这样，不是迁移造成的。

### 第 4 次迁移后观察到的两个变化：都由 Antigravity 自己造成，与 AGY-Sync 无关

> [!NOTE]
> 用户已确认：下面的「回退到第 11 步」和「删除项目 85ea0b65」都是用户在 Antigravity 里主动做的操作，符合预期。

**① 第 4 轮对话（「这是四次测试」，step 12–14）被第 5 轮（「这是五次对话」）替换了**：step 总数仍是 15，trajectory_id 从 `9f6d3067…` 变成 `fea0cbbf…`，并新增了一条 `parent_references`（父轨迹 `9f6d3067`，分叉点 step 11）。依据：
- `language_server.log` 16:25:00 有一条 `RevertToCascadeStep requested: cascade_id="75e19afc…" step_index=11`，请求来自本机 UI；8 秒后发送了第 5 条消息。
- 第 5 轮的 `input_tokens` = 16753，和第 4 轮的 16749 几乎相同，说明模型上下文里已经不含第 4 轮。
- AGY-Sync 只会改写 `trajectory_metadata_blob` 的字段 1/7/18，也不会调用 Antigravity 的 RPC；迁移前快照 → 当前状态的 blob diff 也只有这 3 个字段。

这符合 Antigravity 自带「编辑消息 / 回退到某一步」的行为，不是迁移导致的。第 4 轮的原始内容仍保存在快照 `20261207_082149_067273_move_to_normal` 和 `brain/.../transcript.jsonl` 中。

**② 项目 `85ea0b65`（`D:\data\Code\Antigravity`）的配置文件被删除**：`language_server.log` 16:23:55 有一条 `DeleteProject: deleting project "85ea0b65…"`，是 Antigravity 自己删的（AGY-Sync 没有任何删除项目的代码）。之后的 `missing project file` 报错无害；剩下的引用只出现在两条对话（包括本对话）的正文里，是文字提及，不是绑定关系。

**结论（针对这条对话）：4 次迁移的结果都正确，没有造成数据丢失或损坏；观察到的其他变化都是用户确认过的主动操作，没有未解释的异常。**

## 3. 迁移功能的代码层面风险

| # | 风险 | 位置 | 严重度 |
|---|---|---|---|
| 1 | **三处存储的写入不是原子的**：先逐个提交各对话的 `.db`，再写 summaries（单事务），最后写 hub.pb。中途出错时（例如第 N 条对话的 `raw_summary` 指纹校验失败），已经改过的 `.db` 不会被撤销，也**不会自动回滚**，结果是三处不一致。`raw_summary` 的指纹校验没有放进写入前的预检。 | [store.py#L431-L511](../agy_sync/store.py#L431-L511) | 中高 |
| 2 | **回滚是整文件覆盖**：快照里存的是整个 `conversation_summaries.db` 和 `agyhub_summaries_proto.pb`。比如现在回滚到 12:40 的快照，会丢掉之后新建的 3 条对话的索引（18 vs 21 条），这条对话之后追加的 13 个 step 也会丢。确认框没有提示这一点。 | [safety.py#L256-L297](../agy_sync/safety.py#L256-L297) | 中高 |
| 3 | **进程检测失败时默认放行**：`tasklist` 抛异常就返回 `[]`，等于允许写入。（进程名本身没问题：本机进程是 `Antigravity.exe` / `language_server.exe`。） | [safety.py#L56-L65](../agy_sync/safety.py#L56-L65) | 中 |
| 4 | **本地 API 没有 CSRF / Origin / Host 校验**：只检查来源 IP 是不是回环地址。浏览器里的恶意网页可以用 `text/plain` 发 POST 到 `127.0.0.1:18432/api/move`（不触发预检），或者通过 DNS rebinding 调用。服务还绑定在 `0.0.0.0`。 | [server.py#L142-L196](../agy_sync/server.py#L142-L196)、[#L410-L443](../agy_sync/server.py#L410-L443) | 中 |
| 5 | **多根工作区会丢信息**：重复的字段 1 被丢弃，子字段 3（git 根）被清空。本对话是单根、git 根本来就是空，所以没受影响。 | [proto_wire.py#L134-L187](../agy_sync/proto_wire.py#L134-L187) | 低 |
| 6 | 项目重名时在 UI 和快照名里无法区分（见第 1 节）。这次的迁移目标已确认无误，但事后看快照记录分不清是哪个项目。 | UI / `create_snapshot` action 名 | 低 |

## 4. 修复建议

1. 写入前先把所有 `.db` blob、`raw_summary` 和 hub 的新内容**全部算好、全部校验通过**，然后再落盘。写入阶段只要有异常，就自动调用 `restore_snapshot(snapshot_id)`。
2. 回滚前先检测「快照之后有没有新变化」（对比 summaries 行数 / `last_modified_time`），并明确提示用户。也可以改成只回滚这条对话相关的**行**（用 SQL 只还原目标行），不覆盖整个文件。
3. `detect_running_antigravity_processes` 失败时抛 `SafetyError`，不再返回空列表。
4. 本地 API 要求 `Content-Type: application/json`，校验 `Host` 和 `Origin` 是 `127.0.0.1:<port>` / `localhost:<port>`，并加一个启动时随机生成的 token 头。
5. UI 和快照名里同时显示项目名和路径（或项目 ID 前缀）。
