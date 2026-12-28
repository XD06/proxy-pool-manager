from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from .engine import _windows_pids_by_name, _windows_process_details
from .httpclient import shared_ssl_context
from .settings import BIN_DIR, ROOT_DIR, current_pool_router_control_addr, go_subprocess_env


class PoolRouterError(RuntimeError):
    pass


class PoolRouterManager:
    """Lifecycle and local-control client for the Go edge router."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.process: subprocess.Popen | None = None
        self.started_at: float | None = None
        self.last_error: str | None = None
        self._orphan_pids: list[int] = []
        self._runtime_checked_at: float | None = None
        # Serialize start(); concurrent starts spawn duplicate processes that
        # fight over the same listener ports.
        self._start_lock = asyncio.Lock()
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop: asyncio.AbstractEventLoop | None = None

    async def _control_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http_client is not None and not self._http_client.is_closed and self._http_client_loop is loop:
            return self._http_client
        if self._http_client is not None and not self._http_client.is_closed:
            try:
                await self._http_client.aclose()
            except Exception:
                pass
        self._http_client = httpx.AsyncClient(timeout=2.0, verify=shared_ssl_context())
        self._http_client_loop = loop
        return self._http_client

    def binary_path(self) -> Path:
        configured = os.environ.get("PPM_POOL_ROUTER_PATH")
        if configured:
            return Path(configured)
        suffix = ".exe" if platform.system().lower() == "windows" else ""
        in_bin = BIN_DIR / f"pool-router{suffix}"
        if in_bin.exists():
            return in_bin
        return ROOT_DIR / "proxycheck-api" / f"pool-router{suffix}"

    def available(self) -> bool:
        return self.binary_path().exists()

    def control_url(self) -> str:
        return f"http://{current_pool_router_control_addr()}"

    def _managed_processes(self) -> list[int]:
        if platform.system().lower() != "windows":
            try:
                completed = subprocess.run(
                    ["ps", "-eo", "pid=,args="],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
            except Exception:
                return []
            if completed.returncode != 0:
                return []
            pids: list[int] = []
            config = str(self.config_path)
            for line in completed.stdout.splitlines():
                parts = line.strip().split(maxsplit=1)
                if len(parts) != 2 or "pool-router" not in parts[1] or config not in parts[1]:
                    continue
                try:
                    pids.append(int(parts[0]))
                except ValueError:
                    continue
            return pids
        pids = _windows_pids_by_name("pool-router.exe")
        if not pids:
            return []
        config = str(self.config_path)
        return [
            int(item["ProcessId"])
            for item in _windows_process_details(pids)
            if item.get("ProcessId") and config in str(item.get("CommandLine") or "")
        ]

    def _stop_managed_orphans(self, keep_pid: int | None = None) -> None:
        for pid in self._managed_processes():
            if pid == keep_pid:
                continue
            if platform.system().lower() != "windows":
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    continue
                except Exception:
                    continue
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    except Exception:
                        break
                    time.sleep(0.05)
                else:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except Exception:
                        pass
                continue
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except Exception:
                continue

    async def start(self, config_path: Path | None = None) -> None:
        async with self._start_lock:
            await self._start_unlocked(config_path)

    async def _start_unlocked(self, config_path: Path | None = None) -> None:
        path = config_path or self.config_path
        if not path.exists():
            raise PoolRouterError(f"Pool router config does not exist: {path}")
        binary = self.binary_path()
        if not binary.exists():
            raise PoolRouterError(
                f"Pool router binary not found: {binary}. Build it with: cd proxycheck-api && go build -o {binary.name} ./cmd/pool-router"
            )
        await self.stop()
        await self._wait_for_listener_ports_available(path)
        flags = subprocess.CREATE_NO_WINDOW if platform.system().lower() == "windows" else 0
        # Avoid unread PIPE deadlocks; keep stderr on disk for startup diagnostics.
        stderr_log = path.with_name(f"{path.stem}.stderr.log")
        try:
            stderr_file = open(stderr_log, "wb")
        except OSError as exc:
            raise PoolRouterError(f"Could not open pool router log: {exc}") from exc
        try:
            process = subprocess.Popen(
                [str(binary), "-config", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
                env=go_subprocess_env(),
                creationflags=flags,
            )
        except OSError as exc:
            raise PoolRouterError(f"Could not start pool router: {exc}") from exc
        finally:
            # Child keeps the fd; parent only needs to close its copy once.
            stderr_file.close()
        self.process = process
        self.started_at = time.monotonic()
        self.last_error = None
        for _ in range(50):
            await asyncio.sleep(0.04)
            if self.process is not process:
                raise PoolRouterError("Pool router start was interrupted")
            if process.poll() is not None:
                stderr_output = _tail_text(stderr_log)
                if self.process is process:
                    self.process = None
                    self.started_at = None
                self.last_error = (
                    stderr_output
                    if stderr_output
                    else "Pool router exited immediately; check the port configuration"
                )
                raise PoolRouterError(self.last_error)
            try:
                await self.status()
                return
            except PoolRouterError:
                continue
        if self.process is process:
            await self.stop()
        raise PoolRouterError("Pool router did not expose its control endpoint")

    async def _wait_for_listener_ports_available(
        self, config_path: Path, timeout_seconds: float = 3.0
    ) -> None:
        """Pre-check listener ports before launching the binary.

        The Go binary now skips occupied ports and continues with the rest,
        so this pre-check only logs a warning instead of blocking startup.
        It still waits briefly in case a previous process is releasing ports.
        """
        listeners = _parse_router_listeners(config_path)
        if not listeners:
            return
        deadline = time.monotonic() + timeout_seconds
        while True:
            unavailable = _unavailable_router_listeners(listeners)
            if not unavailable:
                return
            if time.monotonic() >= deadline:
                details = "; ".join(
                    f"{item['id']} on {item['listen']}" for item in unavailable
                )
                import logging
                logging.getLogger("pool_router").warning(
                    "Pool router listener ports unavailable (will be skipped): %s", details
                )
                return
            await asyncio.sleep(0.04)

    async def stop(self) -> None:
        process = self.process
        self.process = None
        self.started_at = None
        self._orphan_pids = []
        if not process or process.poll() is not None:
            await asyncio.to_thread(self._stop_managed_orphans)
            return
        process.terminate()
        try:
            await asyncio.to_thread(process.wait, 3)
        except subprocess.TimeoutExpired:
            process.kill()
            await asyncio.to_thread(process.wait, 3)
        await asyncio.to_thread(self._stop_managed_orphans, keep_pid=process.pid)
        if (
            self._http_client is not None
            and not self._http_client.is_closed
            and self._http_client_loop is asyncio.get_running_loop()
        ):
            try:
                await self._http_client.aclose()
            except Exception:
                pass
            self._http_client = None
            self._http_client_loop = None

    async def status(self) -> dict[str, Any]:
        try:
            client = await self._control_client()
            response = await client.get(f"{self.control_url()}/status", timeout=1.5)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PoolRouterError(f"Pool router status unavailable: {exc}") from exc

    async def refresh_runtime_payload(self) -> dict[str, Any]:
        """Refresh orphan-process state away from request handling paths."""
        running = bool(self.process and self.process.poll() is None)
        if running:
            self._orphan_pids = []
        else:
            self._orphan_pids = await asyncio.to_thread(self._managed_processes)
        self._runtime_checked_at = time.time()
        return self.payload()

    async def advance(self, listener_id: str) -> dict[str, Any]:
        try:
            client = await self._control_client()
            response = await client.post(f"{self.control_url()}/listeners/{listener_id}/advance", timeout=3.0)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PoolRouterError(f"Could not advance pool: {exc}") from exc

    def payload(self) -> dict[str, Any]:
        running = bool(self.process and self.process.poll() is None)
        pid = self.process.pid if running and self.process else None
        if not running:
            running = bool(self._orphan_pids)
            pid = self._orphan_pids[0] if self._orphan_pids else None
        return {
            "available": self.available(),
            "running": running,
            "pid": pid,
            "last_error": self.last_error,
            "runtime_checked_at": self._runtime_checked_at,
        }


def _tail_text(path: Path, limit: int = 4000) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if not data:
        return ""
    return data[-limit:].decode(errors="replace").strip()


def _parse_router_listeners(config_path: Path) -> list[dict[str, str]]:
    """Extract (id, listen) pairs from a pool-router JSON config."""
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    result: list[dict[str, str]] = []
    for item in config.get("listeners", []):
        if not isinstance(item, dict):
            continue
        listener_id = str(item.get("id") or "")
        listen = str(item.get("listen") or "")
        if listener_id and listen:
            result.append({"id": listener_id, "listen": listen})
    return result


def _unavailable_router_listeners(
    listeners: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Return listeners whose TCP port cannot be bound right now."""
    unavailable: list[dict[str, str]] = []
    for item in listeners:
        host, port = _parse_listen_addr(item["listen"])
        if port is None:
            continue
        if not _can_bind_tcp_port(host, port):
            unavailable.append(item)
    return unavailable


def _parse_listen_addr(addr: str) -> tuple[str, int | None]:
    """Parse a host:port or [ipv6]:port listen address, returning (host, port)."""
    match = re.match(r"^\[([^\]]+)\]:([0-9]+)$", addr)
    if match:
        return match.group(1), int(match.group(2))
    match = re.match(r"^(.+):([0-9]+)$", addr)
    if not match:
        return addr, None
    return match.group(1), int(match.group(2))


def _can_bind_tcp_port(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
        return True
