"""Command-line entry point for AGY-Sync."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import __version__
from .lan_sync import DEFAULT_DISCOVERY_PORT, DEFAULT_HTTP_PORT, get_local_ipv4_addresses
from .paths import AntigravityPaths, normalize_windows_path_key
from .safety import list_snapshots, prune_snapshots, restore_snapshot
from .server import AgySyncApp, create_http_server
from .store import (
    export_bundle,
    import_bundle,
    list_conversations,
    list_projects,
    move_conversations,
)


def _cmd_serve(args: argparse.Namespace) -> int:
    paths = AntigravityPaths.default()
    app = AgySyncApp(
        paths=paths,
        http_port=args.port,
        discovery_port=args.discovery_port,
        initial_pin=args.pin,
        enable_discovery=not args.no_discovery,
        device_name=args.name,
    )
    httpd = create_http_server(app, bind_host=args.bind)
    app.start_background()

    ips = get_local_ipv4_addresses()
    local_url = f"http://127.0.0.1:{app.http_port}"
    print("=" * 60)
    print(f"  AGY-Sync v{__version__} 已启动")
    print(f"  本地 Web 控制台 : {local_url}")
    print(f"  本机局域网地址  : {', '.join(f'{ip}:{app.http_port}' for ip in ips)}")
    print(f"  6 位配对 PIN 码 : {app.pin_auth.pin}")
    print("  按 Ctrl+C 停止服务")
    print("=" * 60)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(local_url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭 AGY-Sync...")
    finally:
        app.stop_background()
        httpd.server_close()
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    paths = AntigravityPaths.default()
    projects = list_projects(paths)
    convs = list_conversations(paths, include_hashes=False)
    if args.json:
        print(
            json.dumps(
                {"projects": [p.to_dict() for p in projects], "conversations": convs},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print("=== 已注册工作区 ===")
    for p in projects:
        print(f"  {p.id}  |  {p.name:<18} |  {p.local_path}")
    print(f"\n=== 本地对话 ({len(convs)} 条) ===")
    for c in convs:
        print(
            f"  {c['conversation_id']}  |  [{c['project_name']}]  steps={c['step_count']:<4} |  {c['title']}"
        )
    return 0


def _cmd_move(args: argparse.Namespace) -> int:
    paths = AntigravityPaths.default()
    projects = list_projects(paths)
    target_id = args.to
    if not any(p.id == target_id for p in projects):
        key = normalize_windows_path_key(target_id)
        matched = [p for p in projects if p.path_key == key or p.name.lower() == target_id.lower()]
        if not matched:
            print(f"错误：找不到目标工作区 `{target_id}`（可传 project_id、项目名或本地路径）。", file=sys.stderr)
            return 1
        target_id = matched[0].id

    res = move_conversations(paths, args.conversation_ids, target_id)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    paths = AntigravityPaths.default()
    res = export_bundle(
        paths,
        args.conversation_ids,
        Path(args.output),
        include_side_questions=not args.no_side_questions,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    paths = AntigravityPaths.default()
    res = import_bundle(
        paths,
        Path(args.bundle),
        auto_create_projects=not args.no_auto_project,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_snapshots(args: argparse.Namespace) -> int:
    paths = AntigravityPaths.default()
    if args.prune is not None:
        pruned = prune_snapshots(paths, args.prune)
        print(f"已清理 {len(pruned)} 个旧快照。")
    snaps = list_snapshots(paths)
    if not snaps:
        print("暂无备份快照。")
        return 0
    for s in snaps:
        ver = f"AGY v{s['antigravity_version']}" if s.get("antigravity_version") else "-"
        guard = " [guard]" if s.get("is_rollback_guard") else ""
        print(
            f"  {s['snapshot_id']}  |  {s['action']}{guard}  |  {ver}  |  convs={len(s['conversation_ids'])}"
        )
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    paths = AntigravityPaths.default()
    res = restore_snapshot(paths, args.snapshot_id, mode=args.mode, create_safety_backup=True)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-sync",
        description="Antigravity 对话工作区迁移与局域网选择性同步工具",
    )
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="启动本地 Web UI 与局域网同步服务（默认）")
    p_serve.add_argument("--port", type=int, default=DEFAULT_HTTP_PORT, help="HTTP 服务端口")
    p_serve.add_argument(
        "--discovery-port", type=int, default=DEFAULT_DISCOVERY_PORT, help="UDP 发现端口"
    )
    p_serve.add_argument("--bind", default="0.0.0.0", help="监听地址（默认 0.0.0.0 支持局域网同步）")
    p_serve.add_argument("--pin", default=None, help="自定义 6 位配对 PIN 码（默认随机生成）")
    p_serve.add_argument("--name", default=None, help="自定义本机设备显示名")
    p_serve.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    p_serve.add_argument("--no-discovery", action="store_true", help="禁用 UDP 局域网广播发现")
    p_serve.set_defaults(func=_cmd_serve)

    p_list = sub.add_parser("list", help="列出本机工作区与对话")
    p_list.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_list.set_defaults(func=_cmd_list)

    p_move = sub.add_parser("move", help="将指定对话移动到另一个本地工作区")
    p_move.add_argument("--to", required=True, help="目标工作区 project_id、项目名或本地路径")
    p_move.add_argument("conversation_ids", nargs="+", help="要移动的对话 ID")
    p_move.set_defaults(func=_cmd_move)

    p_exp = sub.add_parser("export", help="将指定对话导出为 .agysync.zip")
    p_exp.add_argument("-o", "--output", required=True, help="输出 .agysync.zip 路径")
    p_exp.add_argument("--no-side-questions", action="store_true", help="不包含 /btw 侧边提问对话")
    p_exp.add_argument("conversation_ids", nargs="+", help="要导出的对话 ID")
    p_exp.set_defaults(func=_cmd_export)

    p_imp = sub.add_parser("import", help="从 .agysync.zip 导入对话")
    p_imp.add_argument("bundle", help="输入 .agysync.zip 路径")
    p_imp.add_argument("--no-auto-project", action="store_true", help="禁止自动注册缺失的本地工作区")
    p_imp.set_defaults(func=_cmd_import)

    p_snaps = sub.add_parser("snapshots", help="列出或清理操作前自动创建的备份快照")
    p_snaps.add_argument("--prune", type=int, default=None, help="保留最新 N 个快照并删除其余旧快照")
    p_snaps.set_defaults(func=_cmd_snapshots)

    p_rb = sub.add_parser("rollback", help="回滚到指定快照（默认行级精准回滚）")
    p_rb.add_argument("snapshot_id", help="快照 ID")
    p_rb.add_argument(
        "--mode",
        choices=("surgical", "full"),
        default="surgical",
        help="回滚模式：surgical 仅还原该快照涉及的对话（默认），full 整文件还原",
    )
    p_rb.set_defaults(func=_cmd_rollback)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = sys.argv[1:] if argv is None else argv
    if not raw_argv:
        raw_argv = ["serve"]
    args = parser.parse_args(raw_argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
