"""LAN peer discovery (UDP broadcast), 6-digit PIN auth, and HTTP sync client."""

from __future__ import annotations

import base64
import hmac
import json
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__


DEFAULT_HTTP_PORT = 18432
DEFAULT_DISCOVERY_PORT = 18433
PEER_TTL_SECONDS = 18.0


class LanSyncError(RuntimeError):
    """Raised when LAN peer communication or authentication fails."""


def _is_lan_ipv4(addr: str) -> bool:
    parts = addr.split(".")
    if len(parts) != 4:
        return False
    try:
        a, b = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    if a == 127 or (a == 169 and b == 254):
        return False
    # Exclude Clash/Mihomo TUN virtual range (198.18.0.0/15)
    if a == 198 and b in (18, 19):
        return False
    return True


def _is_rfc1918(addr: str) -> bool:
    parts = addr.split(".")
    if len(parts) != 4:
        return False
    try:
        a, b = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return a == 10 or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31)


def get_local_ipv4_addresses() -> list[str]:
    """Return usable LAN IPv4 addresses (prioritizing RFC 1918 and skipping TUN/loopback)."""
    candidates: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            primary = s.getsockname()[0]
            if primary and _is_lan_ipv4(primary):
                candidates.append(primary)
        finally:
            s.close()
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr and _is_lan_ipv4(addr) and addr not in candidates:
                candidates.append(addr)
    except OSError:
        pass

    # Prioritize RFC 1918 private LAN addresses first
    candidates.sort(key=lambda ip: (0 if _is_rfc1918(ip) else 1))
    return candidates or ["127.0.0.1"]


class PinAuthManager:
    """Manages the local 6-digit pairing PIN and issued peer bearer tokens."""

    def __init__(self, initial_pin: str | None = None) -> None:
        self._lock = threading.Lock()
        self._pin = initial_pin.strip() if initial_pin else self._generate_pin()
        self._tokens: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _generate_pin() -> str:
        return f"{secrets.randbelow(1_000_000):06d}"

    @property
    def pin(self) -> str:
        with self._lock:
            return self._pin

    def rotate_pin(self) -> str:
        with self._lock:
            self._pin = self._generate_pin()
            return self._pin

    def pair(self, submitted_pin: str, peer_name: str, peer_ip: str) -> str:
        with self._lock:
            if not submitted_pin or not hmac.compare_digest(submitted_pin.strip(), self._pin):
                raise LanSyncError("配对失败：6 位 PIN 码不正确。")
            token = secrets.token_urlsafe(32)
            self._tokens[token] = {
                "peer_name": peer_name or "Unknown",
                "peer_ip": peer_ip,
                "paired_at": time.time(),
            }
            return token

    def verify_token(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            return token in self._tokens


class LanDiscovery:
    """Zero-dependency UDP broadcast peer discovery for AGY-Sync on LAN."""

    def __init__(
        self,
        device_id: str,
        device_name: str,
        http_port: int,
        discovery_port: int = DEFAULT_DISCOVERY_PORT,
    ) -> None:
        self.device_id = device_id
        self.device_name = device_name
        self.http_port = http_port
        self.discovery_port = discovery_port
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._peers: dict[str, dict[str, Any]] = {}
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        t_listen = threading.Thread(target=self._listen_loop, name="agy-lan-listen", daemon=True)
        t_beacon = threading.Thread(target=self._beacon_loop, name="agy-lan-beacon", daemon=True)
        self._threads = [t_listen, t_beacon]
        t_listen.start()
        t_beacon.start()

    def stop(self) -> None:
        self._stop.set()

    def list_peers(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            expired = [k for k, v in self._peers.items() if now - v["last_seen"] > PEER_TTL_SECONDS]
            for k in expired:
                del self._peers[k]
            return sorted(
                [
                    {
                        "device_id": p["device_id"],
                        "device_name": p["device_name"],
                        "host": p["host"],
                        "http_port": p["http_port"],
                        "version": p.get("version", ""),
                        "last_seen": p["last_seen"],
                    }
                    for p in self._peers.values()
                ],
                key=lambda x: x["device_name"].lower(),
            )

    def _beacon_loop(self) -> None:
        payload = json.dumps(
            {
                "app": "agy-sync",
                "version": __version__,
                "device_id": self.device_id,
                "device_name": self.device_name,
                "http_port": self.http_port,
            }
        ).encode("utf-8")

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(1.0)
            while not self._stop.is_set():
                try:
                    sock.sendto(payload, ("255.255.255.255", self.discovery_port))
                except OSError:
                    pass
                self._stop.wait(3.0)
        finally:
            sock.close()

    def _listen_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("", self.discovery_port))
            except OSError:
                return
            sock.settimeout(1.0)
            while not self._stop.is_set():
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    msg = json.loads(data.decode("utf-8"))
                except Exception:
                    continue
                if msg.get("app") != "agy-sync":
                    continue
                peer_id = str(msg.get("device_id") or "")
                if not peer_id or peer_id == self.device_id:
                    continue
                with self._lock:
                    self._peers[peer_id] = {
                        "device_id": peer_id,
                        "device_name": str(msg.get("device_name") or addr[0]),
                        "host": addr[0],
                        "http_port": int(msg.get("http_port") or DEFAULT_HTTP_PORT),
                        "version": str(msg.get("version") or ""),
                        "last_seen": time.time(),
                    }
        finally:
            sock.close()


class LanClient:
    """HTTP client for talking to a remote AGY-Sync LAN instance."""

    def __init__(self, host: str, port: int, timeout: float = 30.0) -> None:
        self.host = host.strip()
        self.port = int(port)
        self.timeout = timeout
        self.base_url = f"http://{self.host}:{self.port}"

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json"}
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if token:
            headers["X-AGY-Token"] = token

        req = urllib.request.Request(
            f"{self.base_url}{path}", data=raw_body, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="ignore")
            try:
                err_json = json.loads(err_text)
                msg = err_json.get("error") or err_text
            except Exception:
                msg = err_text or str(exc)
            raise LanSyncError(f"对端返回错误 ({exc.code}): {msg}") from exc
        except urllib.error.URLError as exc:
            raise LanSyncError(
                f"无法连接到 {self.host}:{self.port}（请确认对端已启动 AGY-Sync 且防火墙放行端口）: {exc.reason}"
            ) from exc

    def ping(self) -> dict[str, Any]:
        return self._request_json("GET", "/lan/ping")

    def pair(self, pin: str, local_device_name: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            "/lan/pair",
            body={"pin": pin, "device_name": local_device_name},
        )

    def fetch_catalog(self, token: str) -> dict[str, Any]:
        return self._request_json("GET", "/lan/catalog", token=token)

    def pull_bundle(
        self,
        token: str,
        conversation_ids: list[str],
        output_zip: Path,
        include_children: bool = True,
    ) -> Path:
        raw_body = json.dumps(
            {"conversation_ids": conversation_ids, "include_children": include_children}
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/lan/export",
            data=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-AGY-Token": token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180.0) as resp:
                output_zip.parent.mkdir(parents=True, exist_ok=True)
                with output_zip.open("wb") as fh:
                    while True:
                        chunk = resp.read(262144)
                        if not chunk:
                            break
                        fh.write(chunk)
            return output_zip
        except urllib.error.HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="ignore")
            try:
                msg = json.loads(err_text).get("error") or err_text
            except Exception:
                msg = err_text or str(exc)
            raise LanSyncError(f"从对端拉取对话失败 ({exc.code}): {msg}") from exc
        except urllib.error.URLError as exc:
            raise LanSyncError(f"拉取连接中断: {exc.reason}") from exc

    def push_bundle(
        self,
        token: str,
        bundle_path: Path,
        *,
        selected_ids: list[str] | None = None,
        project_overrides: dict[str, str] | None = None,
        auto_create_projects: bool = True,
    ) -> dict[str, Any]:
        options = {
            "selected_ids": selected_ids,
            "project_overrides": project_overrides or {},
            "auto_create_projects": auto_create_projects,
        }
        opt_b64 = base64.b64encode(json.dumps(options, ensure_ascii=False).encode("utf-8")).decode("ascii")
        zip_bytes = bundle_path.read_bytes()
        req = urllib.request.Request(
            f"{self.base_url}/lan/import",
            data=zip_bytes,
            headers={
                "Content-Type": "application/zip",
                "X-AGY-Token": token,
                "X-AGY-Options": opt_b64,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="ignore")
            try:
                msg = json.loads(err_text).get("error") or err_text
            except Exception:
                msg = err_text or str(exc)
            raise LanSyncError(f"推送到对端失败 ({exc.code}): {msg}") from exc
        except urllib.error.URLError as exc:
            raise LanSyncError(f"推送连接中断: {exc.reason}") from exc
