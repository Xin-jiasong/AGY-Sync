# AGY-Sync

面向 Windows 平台的 **Antigravity 独立对话迁移与局域网选择性同步工具**（零第三方运行时依赖，纯 Python 3.11+ 标准库 + 本地 Web UI）。

## 核心功能

1. **本地跨工作区移动对话**：
   - 支持**按工作区分组折叠**与**平铺列表**两种视图，目标工作区与当前工作区一致时自动失能迁移按钮并智能跳过同区项。
   - 无损改写 `conversations/<id>.db`、`conversation_summaries.db`（含 FTS5 全文搜索元数据）与 `agyhub_summaries_proto.pb` 中的工作区 URI 与 `project_id`。
2. **历史会话浏览器（仿 CC Switch 双栏设计，只读、可在 Antigravity 运行时直接使用）**：
   - 左侧支持按工作区分组/按时间平铺 + **FTS5 全文检索**（同时搜索标题与对话正文并展示匹配片段）。
   - 右侧支持结构化对话时间线、Markdown 渲染、可折叠的思考过程与工具调用、关联 **Artifacts 文件预览**，以及一键导出可读 Markdown。
3. **局域网选择性同步（Pull / Push）**：
   - 支持 UDP 局域网自动发现与手动输入 `IP:Port`。
   - 6 位动态 PIN 码配对认证，防止局域网内未授权访问；本地管理页面仅允许本机（`127.0.0.1`）访问。
   - 双端按 `last_modified_time`、`step_count` 与文件哈希自动比对（仅本端 / 仅对端 / 本端较新 / 对端较新 / 已一致 / 双端冲突）。
   - 同步导入时，按一致的本地工作区路径**自动重映射目标设备的 `project_id`（UUID）**；若目标设备尚未注册该项目，支持自动创建配置。
4. **离线 `.agysync.zip` 导入 / 导出**：可导出自包含对话包（含 `.db`、`brain/`、`annotations/` 与索引数据），用于重装系统冷备或 U 盘迁移。
5. **安全保护与一键回滚**：
   - 写入前强制检测 `Antigravity.exe` / `language_server.exe` 进程，未彻底关闭时拒绝写入。
   - Schema 指纹自检，若未来 Antigravity 升级导致表或 Protobuf 结构变更则自动中止。
   - 每次写入前自动创建快照至 `%USERPROFILE%\.agy-sync\backups\`，支持在 Web UI 或 CLI 一键回滚。

## 快速启动（PowerShell 7）

```powershell
# 启动 Web 控制台并自动打开浏览器（默认端口 18432）
pwsh .\start.ps1

# 自定义端口与固定 6 位配对 PIN
pwsh .\start.ps1 -Port 18432 -Pin 246810
```

或直接使用命令行：

```powershell
python -m agy_sync serve
python -m agy_sync list
python -m agy_sync move --to "D:\data\Code\vsCode\RPI" <conversation_id>
python -m agy_sync export -o D:\backup.agysync.zip <conversation_id>
python -m agy_sync import D:\backup.agysync.zip
python -m agy_sync snapshots
python -m agy_sync rollback <snapshot_id>
```

## 局域网同步步骤

1. **两台 Windows 电脑均彻底退出 Antigravity**（注意检查右下角系统托盘图标）。
2. 两台电脑各自运行 `pwsh .\start.ps1`（若 Windows 防火墙弹窗，请勾选「专用网络」允许访问；或以管理员身份在 `pwsh` 中放行端口）：
   ```powershell
   New-NetFirewallRule -DisplayName "AGY-Sync TCP" -Direction Inbound -Protocol TCP -LocalPort 18432 -Profile Private -Action Allow
   New-NetFirewallRule -DisplayName "AGY-Sync UDP Discovery" -Direction Inbound -Protocol UDP -LocalPort 18433 -Profile Private -Action Allow
   ```
3. 在设备 A 的 Web UI 中切换到 **「局域网同步」**，选择自动发现的设备 B（或手动填入设备 B 顶部显示的局域网 IP），输入设备 B 顶部显示的 **6 位 PIN 码**，点击 **「连接并比对」**。
4. 勾选需要同步的对话，点击 **「拉取选中到本地」** 或 **「推送选中到对端」**。

## 打包为独立 `.exe`（可选）

```powershell
pwsh .\build_exe.ps1
```

## 使用边界与安全说明

1. **冷同步约束**：所有写盘操作（迁移、导入、同步、回滚）前都会检测 `Antigravity.exe` / `language_server.exe`（检测失败时按 Fail-Closed 拒绝写入），请确保两端 Antigravity 已彻底退出。
2. **局域网传输安全**：局域网同步基于本地 HTTP + 6 位 PIN 令牌鉴权（含按来源 IP 失败限速、令牌 IP 绑定、30 分钟空闲过期与刷新 PIN 自动吊销），但包体本身为明文 HTTP，请**仅在可信私有局域网中使用，同步完毕后关闭服务**。
3. **跨 Windows 用户名同步提示**：若两台电脑的 Windows 用户名不同（例如 `C:\Users\Alice` 与 `C:\Users\Bob`），对话本身、续聊与侧边栏 Artifacts 面板均正常工作，但历史消息气泡中已写死的旧用户目录 `file:///` 绝对链接可能无法直接点击打开。

## 运行自动化测试

```powershell
python -m unittest discover -s tests -v
```
