# AGY-Sync 跨设备局域网拉取测试报告

- **测试对象**：`AGY-Sync` 局域网同步（LAN Pull / `import_bundle`）
- **被测仓库版本**：`D:\data\Code\vsCode\AGY-Sync`（提交 `3a81e73`，工作区干净）
- **被测对话 ID**：`08292c9f-d547-4888-a12e-828c4fdd4ac0`（标题：「Radio Communication Test Reply」）
- **测试时间**：2026-12-07 19:55（UTC+8）
- **检查方式**：**全程只读**。所有实时数据库、Hub 文件与拉取前快照均复制到临时目录后再解析与校验，未改动 Antigravity 原始数据。
  - 验证脚本：audit_pull.py、audit_pull_deep.py、check_f3.py

---

## 1. 测试结论摘要

- **本次拉取数据结果：✅ 全部通过，无损且可正常续聊。**
  跨电脑拉取的对话已准确重映射到本机工作区 `D:\data\Code\vsCode\Antigravity`（`project_id` `53fe12d2-523f-4940-a699-180990331064`），对话库、索引库（含 FTS5）、`agyhub_summaries_proto.pb`、`annotations/` 与 `brain/`（含 Artifact 文件）全部完整一致，本机 Antigravity 打开后已成功完成第 3 轮续聊。
- **代码实现安全性：⚠️ 存在 5 项局域网同步 / 导入链路特有风险（含 1 项中高风险、1 项中风险）。**
  建议开发结合此前提交的本地迁移报告一并加固（详见第 4、5 节）。

---

## 2. 端到端测试时间线

| 时间（本地） | 阶段 | 关键事实 |
|---|---|---|
| 19:44:19 – 19:48:00 | 源电脑创建对话 | 完成第 1–2 轮对话，生成 Artifact `radio_comms_handbook.md` 及 `.metadata.json` |
| 19:50:14 | 本机执行 LAN Pull | 生成快照 `20261207_115014_006634_import_1_convs`，按路径键 `d:/data/code/vscode/antigravity` 自动匹配到本机已有项目 `53fe12d2-...`，未重复注册新项目 |
| 19:50:45 | 本机 Antigravity 打开 | 创建 `presence/08292c9f-....lock`，正常加载历史消息与 Artifact |
| 19:52:43 – 19:52:55 | 本机续聊并查看 | 完成第 3 轮对话（「洞勾收到，效果理想，继续待命，完毕。」），更新 `step_count=11`、`last_modified_time` 与 `annotations` 的 `last_user_view_time` |

---

## 3. 数据与文件状态详细核验

| 检查维度 | 结果 | 实测详情 |
|---|---|---|
| **目标项目重映射** | ✅ 通过 | `project_id` 已重写为本机 `53fe12d2-523f-4940-a699-180990331064`（`Antigravity`），工作区目录 `D:\data\Code\vsCode\Antigravity` 存在；全库无任何未注册 `project_id` 残留 |
| **对话库 `.db` 完整性** | ✅ 通过 | `conversations/08292c9f-....db`（655,360 B）`PRAGMA integrity_check` = `ok`，WAL 模式，无异常 `-wal`/`-shm` 残留；`steps` 共 11 行（`idx` `0..10`），与 `step_count=11` 一致 |
| **Protobuf 字段无损性** | ✅ 通过 | `trajectory_metadata_blob(id='main')`（690 B）字段顺序保持 `[1, 2, 3, 6, 7, 15, 18, 25]`；`f1` = `file:///d:/data/Code/vsCode/Antigravity`，`f6` = `08292c9f-...`，`f7` = `file:///d%3A/data/Code/vsCode/Antigravity`，`f18` = `53fe12d2-...` |
| **索引库与 FTS5 完整性** | ✅ 通过 | `conversation_summaries.db` `PRAGMA integrity_check` = `ok`；FTS5 `integrity-check` = `ok` |
| **三处元数据一致性** | ✅ 通过 | `conversation_summaries` 的 `workspace_uris`、`project_id`、`raw_summary`（f9/f17）与对话库 `main` blob 完全一致（仅原生 `f15` 差异：0 vs 467 B）；`agyhub_summaries_proto.pb` 共 24 条、无重复 key，该条目与 `raw_summary` 逐字节相同 |
| **FTS5 元数据与搜索** | ✅ 通过 | `chunk_index = -1` 行 `workspace='Antigravity'`、`project='Antigravity'`、`step_count=11`；`chunk_index = 0` 完整包含 3 轮对话正文；`MATCH workspace:"Antigravity"` 与 `project:"Antigravity"` 均正常命中 |
| **隔离性（既有对话）** | ✅ 通过 | 对比拉取前快照：索引与 Hub 总数 `23 → 24`，仅新增 `08292c9f-...`，原有 23 条对话零删除、零 `project_id`/`workspace_uris` 误改 |
| **`brain/` 与 Artifacts** | ✅ 通过 | 共导入 10 个文件（37,720 B），包含 `radio_comms_handbook.md`、`.metadata.json`、`transcript.jsonl`、`transcript_full.jsonl`、`steps/4,6/output.txt`；对话内 `file:///` 链接在本机均可命中实际文件 |
| **`annotations/`** | ✅ 通过 | `08292c9f-....pbtxt`（97 B）内容完整，包含标题与更新后的 `last_user_view_time` |
| **Antigravity 实机上下文** | ✅ 通过 | 第 3 轮续聊记录 `gen_metadata[4]`（116,177 B）中，Antigravity 注入的活跃工作区路径确认为 `d:\data\Code\vsCode\Antigravity` |
| **拉取前快照记录** | ✅ 通过 | `20261207_115014_006634_import_1_convs` 正确记录了该对话 `.db`、`annotations` 与 `brain/` 为 `existed=False`（回滚时可清理新增项） |
| **AGY-Sync 只读解析** | ✅ 通过 | `list_conversations` 与 `read_conversation_detail` 均无报错（识别出 3 轮用户/3 轮助手、2 次工具调用、1 个 Artifact） |

---

## 4. 局域网拉取 / 导入链路代码风险清单

> [!NOTE]
> 以下聚焦本次新测试涉及的 **`import_bundle` 与 `lan_sync` 链路**；此前已提交的本地迁移通用风险（如「快照回滚整文件覆盖索引库与 Hub」「进程检测异常放行」「本地 API 缺 CSRF 校验」）同样影响导入/回滚，此处不重复展开。

| 编号 | 风险描述 | 涉及位置 | 严重度 |
|---|---|---|---|
| **L1** | **导入流程非原子，失败后磁盘残留脏状态且不自动回滚**：`import_bundle` 在 SQLite `with con:` 循环内部直接覆写 `conversations/<cid>.db`、`annotations/<cid>.pbtxt`，并用 `shutil.rmtree` + `copytree` 替换 `brain/<cid>/`，之后才执行 `rewrite_raw_summary`、SQLite 写入和 `agyhub_summaries_proto.pb` 落盘。批量导入若中途抛出异常（如某条对话 `raw_summary` 指纹校验失败），仅 SQLite 事务回滚，已落盘/覆盖的文件与先前自动注册的项目 JSON 均不会自动还原。 | [store.py#L820-L969](../agy_sync/store.py#L820-L969) | **中高** |
| **L2** | **局域网认证与传输安全薄弱**：① `/lan/pair` 无失败次数限制或退避冷却，6 位纯数字 PIN（$10^6$ 空间）在局域网内易被暴力枚举；② 签发的 Bearer Token 永不过期、`verify_token()` 不校验是否与配对时的 `peer_ip` 一致，且调用 `rotate_pin()` 不会吊销既有 Token；③ PIN、Token 及完整对话包（含代码与上下文）全程经明文 HTTP 传输。 | [lan_sync.py#L84-L123](../agy_sync/lan_sync.py#L84-L123)、[server.py#L348-L408](../agy_sync/server.py#L348-L408) | **中** |
| **L3** | **ZIP 路径安全校验存在 Windows 盘符绕过隐患，且接口无大小上限**：`_validate_zip_safety` 仅拦截前导 `/`、`\` 与 `..`，未拦截带盘符前缀的路径（如 `C:foo`，Windows 下 `Path(base) / "C:foo"` 可能脱离目标目录）；同时 `server.py` 的 `_read_body()` 直接按 `Content-Length` 一次性读入内存，无体积上限保护，大包或恶意请求易导致 OOM。 | [store.py#L674-L678](../agy_sync/store.py#L674-L678)、[server.py#L146-L150](../agy_sync/server.py#L146-L150) | **低中** |
| **L4** | **不同设备重映射 `project_id` 后 `db_sha256` 必然不同**：导入会改写 `.db` 内的 `project_id` 为本机 UUID，导致双端同一对话的 `.db` 哈希永久不一致。当前 `_classify_pair` 依靠 `step_count` 与 `last_modified_time` 相等兜底判为 `synced`；若未来出现时间戳精度或格式微小差异，可能误判为冲突或需重复同步。 | [store.py#L986-L1002](../agy_sync/store.py#L986-L1002) | **低** |
| **L5** | **跨 Windows 用户名同步时，历史 Artifact 绝对路径未重映射**：本次测试两台设备用户名均为 `<User>`，因此历史回复与 `transcript.jsonl` 中的 `file:///C:/Users/<User>/.gemini/antigravity/brain/...` 链接全部有效；若同步到**不同用户名**的电脑（例如 `C:\Users\Other`），对话本身可继续使用，但历史消息中的旧 Artifact 链接将失效。 | [store.py#L885-L903](../agy_sync/store.py#L885-L903) | **低** |

---

## 5. 给开发的修复建议

1. **修复 L1（优先）**：采用「先全部在临时目录完成解压、`.db` 重写、`raw_summary` 校验与新 `hub.pb` 构建 → 全部校验通过后再统一落盘」的两阶段提交；在落盘阶段包裹 `try/except`，任何失败自动调用 `restore_snapshot(snapshot_id)`。
2. **修复 L2（优先）**：
   - 为 `PinAuthManager.pair()` 增加按来源 IP 计数的失败限速/锁定（例如连续输错 5 次锁定 5 分钟，或失败后自动轮换 PIN）。
   - Token 绑定 `peer_ip` 并设置有效期（例如 30 分钟无活动过期），`rotate_pin()` 时提供一键清空旧 Token 的逻辑。
   - 在 UI 显眼位置提示「仅在可信局域网使用，同步完毕请关闭服务」（若后续升级，可考虑自签名 TLS 或基于 PIN 派生的包体加密）。
3. **修复 L3**：
   - `_validate_zip_safety` 中额外检查 `PureWindowsPath(name).drive` 非空、`":" in name`，并在写出每个文件前校验 `out_file.resolve().is_relative_to(tmp_brain.resolve())`。
   - 为 `/lan/import` 与本地上传接口设置合理的体积上限（如 512 MB）并改为流式分块落盘到临时文件，避免整包读入内存。
4. **优化 L4 / L5（可选增强）**：
   - 比对哈希时可额外计算不含 `trajectory_metadata_blob` 的内容摘要，或在清单中记录逻辑指纹，减少跨机 `project_id` 差异带来的哈希失配。
   - 在 README / 导入提示中注明跨 Windows 用户名场景下历史 Artifact 绝对路径链接的局限，或按需对 `transcript*.jsonl` / Artifact Markdown 中的旧 `%USERPROFILE%\.gemini\antigravity\brain\<cid>` 前缀做可选替换。
