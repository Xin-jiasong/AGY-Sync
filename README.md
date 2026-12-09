# AGY-Sync

面向 Windows 平台的 **Google Antigravity 独立对话迁移、历史浏览与局域网选择性同步工具**（零第三方运行时依赖，纯 Python 3.11+ 标准库 + 本地 Web UI）。

## 核心功能

1. **本地跨工作区移动对话**：
   - 支持**按工作区分组折叠**与**平铺列表**两种视图；目标工作区与当前工作区一致时自动失能迁移按钮并智能跳过同区项；同名项目同时展示项目短码与完整路径。
   - 无损改写 `conversations/<id>.db`、`conversation_summaries.db`（含 FTS5 全文搜索元数据）与 `agyhub_summaries_proto.pb` 中的工作区 URI 与 `project_id`（支持多根工作区保留与同路径 Git 根保留）。
2. **历史会话浏览器（仿 CC Switch 双栏设计，只读、可在 Antigravity 运行时直接使用）**：
   - 左侧支持按工作区分组 / 按时间平铺 + **FTS5 全文检索**（同时搜索标题与对话正文并展示匹配片段）。
   - 右侧支持结构化对话时间线、Markdown 渲染、**默认屏蔽已撤回/覆盖的旧消息**（可随时勾选查看）、可折叠的思考过程与工具调用、**右侧滚动条旁提问节点浮窗导航**、关联 **Artifacts 文件预览**，以及一键导出可读 Markdown。
3. **局域网选择性同步（Pull / Push）**：
   - 支持 UDP 局域网自动发现（自动过滤 Clash TUN `198.18.x.x` 虚拟网卡）与手动输入 `IP:Port`。
   - 6 位动态 PIN 码配对认证（含按来源 IP 失败 5 次锁定、IP 绑定令牌、30 分钟空闲过期、刷新 PIN 自动吊销旧令牌）；本地管理界面仅限 `127.0.0.1` 访问，并开启 `Host` / `Origin` / `Content-Type` / `X-AGY-CSRF` 防护。
   - 双端按内容逻辑指纹、`step_count`、`last_modified_time` 自动比对（仅本端 / 仅对端 / 本端较新 / 对端较新 / 已一致 / 双端冲突）。
   - 同步导入时，按一致的本地工作区路径**自动重映射目标设备的 `project_id`（UUID）**；目标设备尚未注册该项目时支持自动创建配置。
4. **离线 `.agysync.zip` 导入 / 导出**：可导出自包含对话包（含 `.db`、`brain/`、`annotations/` 与索引数据），用于重装系统冷备或 U 盘迁移（内置盘符/路径穿越校验与 512 MB 流式体积保护）。
5. **安全保护与行级精准回滚**：
   - 写入前强制检测 `Antigravity.exe` / `language_server.exe` 进程（Fail-Closed：检测异常直接拒绝写入）。
   - **两阶段预计算写入**：落盘前先在内存中完成全部 Protobuf 指纹校验与重写，写入中途任意异常自动回滚。
   - 每次写入前自动创建快照至 `%USERPROFILE%\.agy-sync\backups\`；回滚前支持**影响差异预览**，默认执行**行级精准回滚**（完整保留快照之后新建/更新的其他对话），且回滚前自动生成 `pre_rollback` 保护快照。

## 环境要求与安装

* **操作系统**：Windows 10 / 11
* **运行时**：Python 3.11+（仅需标准库，无需 `pip install` 第三方运行时依赖）
* **推荐终端**：PowerShell 7（`pwsh`）

```powershell
git clone https://github.com/Xin-jiasong/AGY-Sync.git
cd AGY-Sync
```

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
python -m agy_sync move --to "D:\Projects\MyApp" <conversation_id>
python -m agy_sync export -o D:\backup.agysync.zip <conversation_id>
python -m agy_sync import D:\backup.agysync.zip
python -m agy_sync snapshots
python -m agy_sync rollback <snapshot_id> --mode surgical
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

## 独立安全审计与测试报告

项目在开发与加固过程中由独立测试对真实迁移与跨机拉取场景进行了只读数据核验，相关报告归档于 [`doc/`](doc/)：

* [`doc/migration_safety_report.md`](doc/migration_safety_report.md) — 本地连续 4 次工作区迁移安全性复检报告
* [`doc/migration_safety_report(opus).md`](doc/migration_safety_report(opus).md) — 本地迁移交叉独立复核报告
* [`doc/lan_pull_test_report.md`](doc/lan_pull_test_report.md) — 跨设备局域网拉取（LAN Pull）端到端测试与代码风险审计
* [`doc/hardening_verification_report.md`](doc/hardening_verification_report.md) — 安全加固（两阶段原子写入、行级回滚、CSRF/Host/Fail-Closed）沙盒验收报告

## 运行自动化测试

```powershell
python -m unittest discover -s tests -v
```

## 作者与致谢

* **Xin-jiasong**（[@Xin-jiasong](https://github.com/Xin-jiasong)）— 需求设计、实机测试与项目维护
* **Antigravity (Google DeepMind)** — 架构调研、核心实现与安全加固

历史会话浏览交互参考了开源项目 [CC Switch](https://github.com/farion1231/cc-switch) 的 Session Manager 设计。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
