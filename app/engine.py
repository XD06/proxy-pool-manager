from __future__ import annotations

import asyncio
import ctypes
import errno
import json
import logging
import os
import platform
import re
import signal
import shutil
import socket
import struct
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx

from .httpclient import shared_ssl_context
from .models import EngineStatus
from .settings import BIN_DIR, SING_BOX_CONFIG_PATH, go_subprocess_env

logger = logging.getLogger(__name__)


class EngineError(RuntimeError):
    pass


class EngineManager:
    def __init__(self, managed_config_path: Path | None = None) -> None:
        self.process: subprocess.Popen | None = None
        self.managed_config_path = managed_config_path
        self.started_at: float | None = None
        self.last_error: str | None = None
        self.fatal = False
        # Proxy inbound ports skipped at the last start because they were held
        # by a foreign process. Surfaced in status; recomputed every start.
        self.skipped_ports: list[int] = []
        self._lock = asyncio.Lock()
        self._update_lock = asyncio.Lock()
        self._monitor_failures = 0
        self._orphan_processes: list[dict[str, Any]] = []
        self.runtime_checked_at: float | None = None

    def _binary_name(self) -> str:
        return "sing-box.exe" if platform.system().lower() == "windows" else "sing-box"

    def binary_path(self) -> Path:
        return BIN_DIR / self._binary_name()

    def _managed_processes(self, config_path: Path | None = None) -> list[dict[str, Any]]:
        target_config = config_path or self.managed_config_path
        if not target_config:
            return []
        config = str(target_config)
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
            if completed.returncode != 0 or not completed.stdout.strip():
                return []
            managed: list[dict[str, Any]] = []
            for line in completed.stdout.splitlines():
                stripped = line.strip()
                if not stripped or config not in stripped or "sing-box" not in stripped:
                    continue
                match = re.match(r"^(\d+)\s+(.*)$", stripped)
                if not match:
                    continue
                managed.append(
                    {
                        "ProcessId": int(match.group(1)),
                        "ExecutablePath": None,
                        "CommandLine": match.group(2),
                    }
                )
            return managed

        pids = _windows_pids_by_name("sing-box.exe")
        if not pids:
            return []
        return [
            item
            for item in _windows_process_details(pids)
            if config in str(item.get("CommandLine") or "")
        ]

    def _kill_managed_orphans(self, keep_pid: int | None = None, config_path: Path | None = None) -> None:
        for item in self._managed_processes(config_path):
            pid = item.get("ProcessId")
            if not pid or pid == keep_pid:
                continue
            if platform.system().lower() == "windows":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                continue
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            except Exception:
                continue
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                except Exception:
                    break
                time.sleep(0.1)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass

    def _platform_spec(self) -> tuple[str, str, str]:
        system = {
            "windows": "windows",
            "linux": "linux",
            "darwin": "darwin",
        }.get(platform.system().lower())
        machine = {
            "amd64": "amd64",
            "x86_64": "amd64",
            "arm64": "arm64",
            "aarch64": "arm64",
            "x86": "386",
            "i386": "386",
            "i686": "386",
            "armv7l": "armv7",
        }.get(platform.machine().lower())
        if not system or not machine:
            raise EngineError(
                f"Unsupported platform for sing-box download: "
                f"{platform.system().lower()}/{platform.machine().lower()}"
            )
        return system, machine, ".zip" if system == "windows" else ".tar.gz"

    def backup_path(self) -> Path:
        binary = self.binary_path()
        return binary.with_name(f"{binary.stem}.backup{binary.suffix}")

    def _binary_version(self, binary: Path) -> str:
        try:
            completed = subprocess.run(
                [str(binary), "version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW if platform.system().lower() == "windows" else 0,
            )
        except Exception as exc:
            raise EngineError(f"Could not run sing-box binary: {exc}") from exc
        output = f"{completed.stdout}\n{completed.stderr}"
        match = re.search(r"sing-box version ([^\s]+)", output)
        if completed.returncode != 0 or not match:
            raise EngineError(f"Could not detect sing-box version: {output.strip()[-1000:]}")
        return match.group(1).lstrip("v")

    @staticmethod
    def _version_key(version: str | None) -> tuple[int, ...]:
        return tuple(int(item) for item in re.findall(r"\d+", version or ""))

    async def _latest_release(self) -> dict[str, Any]:
        api_url = "https://api.github.com/repos/SagerNet/sing-box/releases/latest"
        last_error: httpx.HTTPError | None = None
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=True, verify=shared_ssl_context()) as client:
                    response = await client.get(api_url, headers={"User-Agent": "ProxyPoolManager"})
                    response.raise_for_status()
                    return response.json()
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(attempt + 1)
        assert last_error is not None
        raise EngineError(
            f"Could not check sing-box releases: {type(last_error).__name__}: {last_error}"
        ) from last_error

    def _release_asset(self, release: dict[str, Any]) -> tuple[dict[str, Any], str]:
        system, machine, extension = self._platform_spec()
        version = str(release.get("tag_name") or "").lstrip("v")
        expected = f"sing-box-{version}-{system}-{machine}{extension}"
        for asset in release.get("assets", []):
            if asset.get("name") == expected:
                return asset, version
        raise EngineError(f"No sing-box release asset found for {system}/{machine}: {expected}")

    async def _download_release_binary(self, release: dict[str, Any], destination: Path) -> str:
        asset, version = self._release_asset(release)
        system, _, _ = self._platform_spec()
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix="sing-box-update-", dir=BIN_DIR) as temp_dir:
                archive_path = Path(temp_dir) / str(asset["name"])
                last_error: httpx.HTTPError | None = None
                for attempt in range(3):
                    try:
                        async with httpx.AsyncClient(timeout=120, follow_redirects=True, verify=shared_ssl_context()) as client:
                            response = await client.get(asset["browser_download_url"])
                            response.raise_for_status()
                            archive_path.write_bytes(response.content)
                        break
                    except httpx.HTTPError as exc:
                        last_error = exc
                        if attempt < 2:
                            await asyncio.sleep(attempt + 1)
                else:
                    assert last_error is not None
                    raise last_error
                extracted = self._extract_binary(archive_path, system)
                shutil.copy2(extracted, destination)
        except httpx.HTTPError as exc:
            raise EngineError(
                f"Could not download sing-box {version}: {type(exc).__name__}: {exc}"
            ) from exc
        if system != "windows":
            destination.chmod(0o755)
        detected = await asyncio.to_thread(self._binary_version, destination)
        if detected != version:
            destination.unlink(missing_ok=True)
            raise EngineError(f"Downloaded sing-box version mismatch: expected {version}, got {detected}")
        return version

    async def ensure_binary(self) -> Path:
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        configured = os.environ.get("SING_BOX_PATH")
        if configured:
            path = Path(configured)
            if path.exists():
                return path
            raise EngineError(f"SING_BOX_PATH does not exist: {path}")

        binary = self.binary_path()
        if binary.exists():
            return binary
        system_binary = shutil.which("sing-box")
        if system_binary:
            return Path(system_binary)
        await self._download_latest(binary)
        return binary

    async def _download_latest(self, target: Path, system: str | None = None) -> None:
        release = await self._latest_release()
        await self._download_release_binary(release, target)

    def _extract_binary(self, archive_path: Path, system: str) -> Path:
        expected = "sing-box.exe" if system == "windows" else "sing-box"
        extract_dir = archive_path.parent / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        if archive_path.name.endswith(".zip"):
            with zipfile.ZipFile(archive_path) as archive:
                self._safe_extract(extract_dir, archive.namelist(), archive.extractall)
        elif archive_path.name.endswith(".tar.gz"):
            with tarfile.open(archive_path) as archive:
                self._safe_extract(extract_dir, archive.getnames(), archive.extractall)
        else:
            raise EngineError(f"Unsupported archive: {archive_path.name}")
        for path in extract_dir.rglob(expected):
            return path
        raise EngineError("Downloaded archive did not contain sing-box binary")

    @staticmethod
    def _safe_extract(extract_dir: Path, names: list[str], extractall) -> None:
        # Guard against path traversal ("zip slip"): a malicious/compromised
        # archive could carry members like ../../evil that extractall would
        # happily write outside extract_dir. Verify every member resolves inside
        # the destination before extracting anything.
        base = extract_dir.resolve()
        for name in names:
            target = (extract_dir / name).resolve()
            if target != base and base not in target.parents:
                raise EngineError(f"Unsafe path in archive: {name}")
        extractall(extract_dir)

    async def _check_config_with_binary(self, binary: Path, config_path: Path) -> None:
        proc = await asyncio.create_subprocess_exec(
            str(binary),
            "check",
            "-c",
            str(config_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            output = (stderr or stdout).decode(errors="replace")[-4000:]
            hint = _failing_outbound_hint(config_path, output)
            raise EngineError(f"sing-box check failed{hint}: {output}")

    async def binary_info(self, *, check_latest: bool = False) -> dict[str, Any]:
        configured = os.environ.get("SING_BOX_PATH")
        managed_path = self.binary_path()
        if configured:
            path = Path(configured)
            managed = False
        elif managed_path.exists():
            path = managed_path
            managed = True
        else:
            system_binary = shutil.which("sing-box")
            path = Path(system_binary) if system_binary else managed_path
            managed = False
        current_version = await asyncio.to_thread(self._binary_version, path) if path.exists() else None
        backup = self.backup_path()
        backup_version = None
        if backup.exists():
            try:
                backup_version = await asyncio.to_thread(self._binary_version, backup)
            except EngineError:
                backup_version = None
        latest_version = None
        if check_latest:
            _, latest_version = self._release_asset(await self._latest_release())
        return {
            "path": str(path),
            "managed": managed,
            "platform": platform.system().lower(),
            "architecture": platform.machine().lower(),
            "current_version": current_version,
            "latest_version": latest_version,
            "update_available": bool(
                latest_version
                and (not current_version or self._version_key(latest_version) > self._version_key(current_version))
            ),
            "rollback_available": managed and backup_version is not None,
            "backup_version": backup_version,
        }

    async def update_binary(self) -> dict[str, Any]:
        async with self._update_lock:
            if os.environ.get("SING_BOX_PATH"):
                raise EngineError("Cannot update a binary configured through SING_BOX_PATH")
            target = self.binary_path()
            if not target.exists():
                await self.ensure_binary()
            if not target.exists():
                raise EngineError("Automatic update requires a managed binary in bin/")
            current_version = await asyncio.to_thread(self._binary_version, target)
            release = await self._latest_release()
            _, latest_version = self._release_asset(release)
            if self._version_key(latest_version) <= self._version_key(current_version):
                info = await self.binary_info()
                return {**info, "updated": False, "previous_version": current_version, "restarted": False}

            candidate = target.with_name(f"{target.stem}.download{target.suffix}")
            candidate.unlink(missing_ok=True)
            config_path = self.managed_config_path or SING_BOX_CONFIG_PATH
            try:
                await self._download_release_binary(release, candidate)
                if config_path.exists():
                    await self._check_config_with_binary(candidate, config_path)
            except Exception:
                candidate.unlink(missing_ok=True)
                raise
            was_running = self.status().running
            if was_running:
                await self.stop(config_path=config_path)
            backup = self.backup_path()
            shutil.copy2(target, backup)
            replaced = False
            try:
                os.replace(candidate, target)
                replaced = True
                if platform.system().lower() != "windows":
                    target.chmod(0o755)
                if was_running:
                    await self.start(config_path)
            except Exception as exc:
                if replaced:
                    shutil.copy2(backup, target)
                    if platform.system().lower() != "windows":
                        target.chmod(0o755)
                if was_running:
                    try:
                        await self.start(config_path)
                    except Exception:
                        pass
                raise EngineError(f"sing-box update failed and was rolled back: {exc}") from exc
            finally:
                candidate.unlink(missing_ok=True)
            info = await self.binary_info()
            return {**info, "updated": True, "previous_version": current_version, "restarted": was_running}

    async def rollback_binary(self) -> dict[str, Any]:
        async with self._update_lock:
            if os.environ.get("SING_BOX_PATH"):
                raise EngineError("Cannot roll back a binary configured through SING_BOX_PATH")
            target = self.binary_path()
            backup = self.backup_path()
            if not target.exists() or not backup.exists():
                raise EngineError("No sing-box backup is available")
            config_path = self.managed_config_path or SING_BOX_CONFIG_PATH
            if config_path.exists():
                await self._check_config_with_binary(backup, config_path)
            previous_version = await asyncio.to_thread(self._binary_version, target)
            rollback_version = await asyncio.to_thread(self._binary_version, backup)
            was_running = self.status().running
            if was_running:
                await self.stop(config_path=config_path)
            swap = target.with_name(f"{target.stem}.swap{target.suffix}")
            swap.unlink(missing_ok=True)
            swapped = False
            try:
                os.replace(target, swap)
                os.replace(backup, target)
                os.replace(swap, backup)
                swapped = True
                if platform.system().lower() != "windows":
                    target.chmod(0o755)
                    backup.chmod(0o755)
                if was_running:
                    await self.start(config_path)
            except Exception as exc:
                if swapped:
                    os.replace(target, swap)
                    os.replace(backup, target)
                    os.replace(swap, backup)
                elif swap.exists():
                    if target.exists():
                        os.replace(target, backup)
                    os.replace(swap, target)
                if was_running:
                    try:
                        await self.start(config_path)
                    except Exception:
                        pass
                raise EngineError(f"sing-box rollback failed: {exc}") from exc
            info = await self.binary_info()
            return {
                **info,
                "rolled_back": True,
                "previous_version": previous_version,
                "current_version": rollback_version,
                "restarted": was_running,
            }

    async def check_config(self, config_path: Path) -> None:
        binary = await self.ensure_binary()
        await self._check_config_with_binary(binary, config_path)

    async def start(
        self,
        config_path: Path,
        *,
        check: bool = True,
        settle_seconds: float = 1.0,
        port_wait_timeout: float = 6.0,
    ) -> None:
        async with self._lock:
            if check:
                await self.check_config(config_path)
            await self._stop_unlocked(config_path=config_path)
            await self._wait_for_config_ports_available(config_path, timeout_seconds=port_wait_timeout)
            self.managed_config_path = config_path
            binary = await self.ensure_binary()
            # Keep the child off pipes: an unread PIPE fills up (~64KB) and
            # blocks sing-box mid-run. stderr goes to a file for diagnostics.
            stderr_log = _stderr_log_path(config_path)
            with open(stderr_log, "wb") as stderr_file:
                proc = subprocess.Popen(
                    [str(binary), "run", "-c", str(config_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                    cwd=str(config_path.parent.parent),
                    env=go_subprocess_env(),
                    creationflags=subprocess.CREATE_NO_WINDOW if platform.system().lower() == "windows" else 0,
                )
            self.process = proc
            self.started_at = time.time()
            if settle_seconds > 0:
                tcp_ports, udp_ports = _config_protocol_ports(config_path)
                probe_tcp = sorted(tcp_ports)[:3]
                probe_udp = sorted(udp_ports)[:3]
                deadline = time.monotonic() + settle_seconds
                min_ready = time.monotonic() + min(settle_seconds, 0.08)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or proc.poll() is not None:
                        break
                    await asyncio.sleep(min(0.04, remaining))
                    if proc.poll() is not None:
                        break
                    if time.monotonic() >= min_ready and (probe_tcp or probe_udp):
                        # Exit settle wait early as soon as sing-box claims any configured socket.
                        if any(not _can_bind_tcp_port(p) for p in probe_tcp) or any(
                            not _can_bind_udp_port(p) for p in probe_udp
                        ):
                            break
            if proc.poll() is not None:
                err = _tail_text(stderr_log)
                self.last_error = err or "sing-box exited immediately"
                if self.process is proc:
                    self.process = None
                raise EngineError(self.last_error)
            if self.process is proc:
                self.fatal = False
                self.last_error = None
                self._monitor_failures = 0

    async def stop(self, config_path: Path | None = None) -> None:
        async with self._lock:
            await self._stop_unlocked(config_path=config_path)

    async def _stop_unlocked(self, config_path: Path | None = None) -> None:
        # An intentional stop clears the crash streak so the monitor does not
        # try to auto-recover an engine the operator shut down on purpose.
        self.fatal = False
        self._monitor_failures = 0
        self._orphan_processes = []
        if not self.process:
            await asyncio.to_thread(self._kill_managed_orphans, config_path=config_path)
            return
        proc = self.process
        self.process = None
        if proc.poll() is not None:
            await asyncio.to_thread(self._kill_managed_orphans, config_path=config_path)
            return
        proc.terminate()
        try:
            await asyncio.to_thread(proc.wait, 1)
        except subprocess.TimeoutExpired:
            proc.kill()
            await asyncio.to_thread(proc.wait, 1)
        await asyncio.to_thread(self._kill_managed_orphans, config_path=config_path)

    async def _wait_for_config_ports_available(self, config_path: Path, timeout_seconds: float = 6.0) -> None:
        self.skipped_ports = []
        ports = _config_listen_ports(config_path)
        if not ports:
            return
        tcp_ports, udp_ports = _config_protocol_ports(config_path)
        def _probe_unavailable() -> list[int]:
            if not tcp_ports and not udp_ports:
                return _unavailable_ports(ports)
            busy = set(_unavailable_ports(sorted(tcp_ports)))
            if udp_ports:
                busy.update(_unavailable_udp_ports(sorted(udp_ports)))
            return sorted(busy)
        deadline = time.monotonic() + timeout_seconds
        unavailable = _probe_unavailable()
        while unavailable and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            unavailable = _probe_unavailable()
        if not unavailable:
            return
        # Some configured ports are still held by a foreign process. Rather than
        # refusing to start the whole engine (one taken port would block every
        # node), skip just the occupied proxy inbounds and launch with the rest.
        # Control ports (clash_api) cannot be dropped, so those stay fatal, and
        # if nothing bindable remains there is nothing to run. The full port set
        # is regenerated on the next restart, so freed ports are retried.
        unavailable_set = set(unavailable)
        config = _read_config_dict(config_path)
        inbound_ports = _config_inbound_ports(config)
        unavailable_control = unavailable_set - inbound_ports
        remaining_inbounds = inbound_ports - unavailable_set
        if unavailable_control or not remaining_inbounds:
            joined = ", ".join(str(port) for port in sorted(unavailable_set))
            raise EngineError(
                f"Ports are not available: {joined}. "
                "Stop the process using them, wait a few seconds, or change the port mapping."
            )
        trimmed, dropped = _drop_unavailable_inbounds(config, unavailable_set)
        _atomic_write_json(config_path, trimmed)
        self.skipped_ports = dropped
        logger.warning(
            "Skipped %d occupied proxy port(s) at engine start: %s",
            len(dropped),
            ", ".join(str(port) for port in dropped),
        )

    def managed_pids(self) -> set[int]:
        pids: set[int] = set()
        if self.process and self.process.poll() is None:
            pids.add(int(self.process.pid))
        for item in self._orphan_processes:
            pid = item.get("pid") if isinstance(item, dict) else None
            if isinstance(pid, int) and pid > 0:
                pids.add(pid)
        return pids

    def status(self) -> EngineStatus:
        running = self.process is not None and self.process.poll() is None
        if not running:
            if self._orphan_processes:
                return EngineStatus(
                    running=True,
                    pid=self._orphan_processes[0].get("ProcessId"),
                    uptime_seconds=None,
                    fatal=self.fatal,
                    last_error=None,
                    skipped_ports=list(self.skipped_ports),
                )
        return EngineStatus(
            running=running,
            pid=self.process.pid if running and self.process else None,
            uptime_seconds=int(time.time() - self.started_at) if running and self.started_at else None,
            fatal=self.fatal,
            last_error=self.last_error,
            skipped_ports=list(self.skipped_ports),
        )

    async def refresh_runtime_status(self, config_path: Path | None = None) -> EngineStatus:
        """Refresh orphan-process state away from API request paths."""
        running = self.process is not None and self.process.poll() is None
        if running:
            self._orphan_processes = []
        else:
            self._orphan_processes = await asyncio.to_thread(self._managed_processes, config_path)
        self.runtime_checked_at = time.time()
        return self.status()

    async def monitor(self, config_path: Path) -> None:
        while True:
            await asyncio.sleep(5)
            if not self.process:
                if self.fatal:
                    # Crash streak: keep retrying slowly instead of giving up
                    # forever; a successful start() resets the fatal flag.
                    await asyncio.sleep(55)
                    if self.fatal and not self.process:
                        try:
                            await self.start(config_path)
                        except Exception as exc:
                            self.last_error = str(exc)
                continue
            if self.process.poll() is None:
                if not self.fatal and self._monitor_failures > 0:
                    self._monitor_failures = 0
                continue
            self._monitor_failures += 1
            self.last_error = "sing-box process exited"
            if self._monitor_failures >= 3:
                self.fatal = True
                self.process = None
                continue
            try:
                await self.start(config_path)
            except Exception as exc:
                self.last_error = str(exc)


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


_WINDOWS_CMDLINE_CACHE: dict[int, tuple[float, dict[str, Any]]] = {}


def _windows_pids_by_name(exe_name: str) -> list[int]:
    """Return PIDs matching exe_name on Windows via Win32 snapshot (~1ms)."""
    if platform.system().lower() != "windows":
        return []
    try:
        import ctypes.wintypes as wt

        class _ProcessEntry32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.c_void_p]
        kernel32.Process32FirstW.restype = wt.BOOL
        kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.c_void_p]
        kernel32.Process32NextW.restype = wt.BOOL
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        kernel32.CloseHandle.restype = wt.BOOL

        snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        invalid_handle = wt.HANDLE(-1).value
        if not snap or snap == invalid_handle:
            return []
        target = exe_name.lower()
        pids: list[int] = []
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    if str(entry.szExeFile).lower() == target and entry.th32ProcessID:
                        pids.append(int(entry.th32ProcessID))
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            kernel32.CloseHandle(snap)
        return pids
    except Exception:
        return []


def _windows_process_details(pids: list[int]) -> list[dict[str, Any]]:
    """Inspect Win32_Process details only for specific PIDs, with short TTL cache."""
    if platform.system().lower() != "windows" or not pids:
        return []
    now = time.monotonic()
    live_set = set(pids)
    stale = [pid for pid, (exp, _) in _WINDOWS_CMDLINE_CACHE.items() if exp <= now or pid not in live_set]
    for pid in stale:
        _WINDOWS_CMDLINE_CACHE.pop(pid, None)

    results: list[dict[str, Any]] = []
    missing: list[int] = []
    for pid in pids:
        cached = _WINDOWS_CMDLINE_CACHE.get(pid)
        if cached and cached[0] > now:
            results.append(cached[1])
        else:
            missing.append(pid)

    if missing:
        pid_filter = " OR ".join(f"ProcessId = {int(pid)}" for pid in missing)
        script = (
            f"Get-CimInstance Win32_Process -Filter \"{pid_filter}\" | "
            "Select-Object ProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress"
        )
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if completed.returncode == 0 and completed.stdout.strip():
                data = json.loads(completed.stdout)
                items = [data] if isinstance(data, dict) else ([item for item in data if isinstance(item, dict)] if isinstance(data, list) else [])
                for item in items:
                    item_pid = item.get("ProcessId")
                    if isinstance(item_pid, int):
                        _WINDOWS_CMDLINE_CACHE[item_pid] = (now + 10.0, item)
                    results.append(item)
        except Exception:
            pass
    return results


def _config_listen_ports(config_path: Path) -> list[int]:
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    ports: set[int] = set()
    for inbound in config.get("inbounds", []):
        if isinstance(inbound, dict) and isinstance(inbound.get("listen_port"), int):
            ports.add(inbound["listen_port"])
    clash_api = config.get("experimental", {}).get("clash_api", {})
    if isinstance(clash_api, dict):
        controller = str(clash_api.get("external_controller") or "")
        match = re.search(r":(\d+)$", controller)
        if match:
            ports.add(int(match.group(1)))
    return sorted(ports)


_UDP_ONLY_INBOUND_TYPES = {"hysteria2", "tuic"}
_DUAL_STACK_INBOUND_TYPES = {"shadowsocks"}


def _config_protocol_ports(config_path: Path) -> tuple[set[int], set[int]]:
    config = _read_config_dict(config_path)
    tcp_ports: set[int] = set()
    udp_ports: set[int] = set()
    for inbound in config.get("inbounds", []) or []:
        if not isinstance(inbound, dict):
            continue
        port = inbound.get("listen_port")
        if not isinstance(port, int):
            continue
        itype = str(inbound.get("type") or "").strip().lower()
        if itype in _UDP_ONLY_INBOUND_TYPES:
            udp_ports.add(port)
        elif itype in _DUAL_STACK_INBOUND_TYPES:
            tcp_ports.add(port)
            udp_ports.add(port)
        else:
            tcp_ports.add(port)
    clash_api = (config.get("experimental") or {}).get("clash_api") or {}
    if isinstance(clash_api, dict):
        controller = str(clash_api.get("external_controller") or "")
        match = re.search(r":(\d+)$", controller)
        if match:
            tcp_ports.add(int(match.group(1)))
    return tcp_ports, udp_ports


def _unavailable_ports(ports: list[int]) -> list[int]:
    return [port for port in ports if not _can_bind_tcp_port(port)]


def _unavailable_udp_ports(ports: list[int]) -> list[int]:
    return [port for port in ports if not _can_bind_udp_port(port)]


def _read_config_dict(config_path: Path) -> dict:
    try:
        data = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _config_inbound_ports(config: dict) -> set[int]:
    ports: set[int] = set()
    for inbound in config.get("inbounds", []) or []:
        if isinstance(inbound, dict) and isinstance(inbound.get("listen_port"), int):
            ports.add(inbound["listen_port"])
    return ports


def _drop_unavailable_inbounds(config: dict, unavailable: set[int]) -> tuple[dict, list[int]]:
    """Return a config copy with inbounds bound to unavailable ports removed.

    Route rules referencing a dropped inbound tag are pruned too, so sing-box
    does not fail on a rule pointing at a missing inbound. Outbounds are left
    untouched: sing-box tolerates unreferenced outbounds, and pool members can
    share one outbound across several inbounds.
    """
    dropped_tags: set[str] = set()
    dropped_ports: list[int] = []
    kept_inbounds: list = []
    for inbound in config.get("inbounds", []) or []:
        port = inbound.get("listen_port") if isinstance(inbound, dict) else None
        if isinstance(port, int) and port in unavailable:
            dropped_ports.append(port)
            tag = inbound.get("tag")
            if isinstance(tag, str):
                dropped_tags.add(tag)
            continue
        kept_inbounds.append(inbound)
    new_config = dict(config)
    new_config["inbounds"] = kept_inbounds
    route = config.get("route")
    if isinstance(route, dict) and dropped_tags:
        kept_rules: list = []
        for rule in route.get("rules", []) or []:
            rule_inbounds = rule.get("inbound") if isinstance(rule, dict) else None
            if isinstance(rule_inbounds, list):
                filtered = [tag for tag in rule_inbounds if tag not in dropped_tags]
                if not filtered:
                    # Rule only targeted dropped inbounds; drop the rule too.
                    continue
                if len(filtered) != len(rule_inbounds):
                    rule = {**rule, "inbound": filtered}
            kept_rules.append(rule)
        new_route = dict(route)
        new_route["rules"] = kept_rules
        new_config["route"] = new_route
    return new_config, sorted(dropped_ports)


def _atomic_write_json(config_path: Path, data: dict) -> None:
    path = Path(config_path)
    serialized = json.dumps(data, ensure_ascii=False, indent=2)
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_text(serialized, encoding="utf-8")
    os.replace(tmp_path, path)


_IPV6_UNSUPPORTED_ERRNOS = {
    value
    for value in (
        getattr(errno, "EAFNOSUPPORT", None),
        getattr(errno, "EPROTONOSUPPORT", None),
        getattr(errno, "EADDRNOTAVAIL", None),
    )
    if value is not None
}

_WIN_TCP_STATE_NAMES = {
    2: "LISTEN",
    6: "FIN_WAIT_1",
    7: "FIN_WAIT_2",
    8: "CLOSE_WAIT",
    9: "CLOSING",
    10: "LAST_ACK",
    11: "TIME_WAIT",
}

_LINUX_TCP_STATE_NAMES = {
    "0A": "LISTEN",
    "04": "FIN_WAIT_1",
    "05": "FIN_WAIT_2",
    "06": "TIME_WAIT",
    "08": "CLOSE_WAIT",
    "09": "LAST_ACK",
    "0B": "CLOSING",
}


def _windows_process_name(pid: int) -> str | None:
    if pid <= 0:
        return None
    if pid == 4:
        return "System"
    try:
        import ctypes.wintypes as wt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        kernel32.OpenProcess.restype = wt.HANDLE
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wt.HANDLE,
            wt.DWORD,
            wt.LPWSTR,
            ctypes.POINTER(wt.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wt.BOOL

        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = wt.DWORD(520)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value) or None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None
    return None


def _inspect_tcp_ports_windows(target_ports: set[int]) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    if not target_ports:
        return result
    try:
        import ctypes.wintypes as wt

        class _TcpRow(ctypes.Structure):
            _fields_ = [
                ("dwState", wt.DWORD),
                ("dwLocalAddr", wt.DWORD),
                ("dwLocalPort", wt.DWORD),
                ("dwRemoteAddr", wt.DWORD),
                ("dwRemotePort", wt.DWORD),
                ("dwOwningPid", wt.DWORD),
            ]

        class _Tcp6Row(ctypes.Structure):
            _fields_ = [
                ("ucLocalAddr", ctypes.c_ubyte * 16),
                ("dwLocalScopeId", wt.DWORD),
                ("dwLocalPort", wt.DWORD),
                ("ucRemoteAddr", ctypes.c_ubyte * 16),
                ("dwRemoteScopeId", wt.DWORD),
                ("dwRemotePort", wt.DWORD),
                ("dwState", wt.DWORD),
                ("dwOwningPid", wt.DWORD),
            ]

        iphlpapi = ctypes.WinDLL("iphlpapi")
        pid_names: dict[int, str | None] = {}
        for af, row_cls in ((socket.AF_INET, _TcpRow), (socket.AF_INET6, _Tcp6Row)):
            size = wt.DWORD(0)
            iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, af, 5, 0)
            if size.value <= 0:
                continue
            buf = (ctypes.c_ubyte * size.value)()
            if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, af, 5, 0) != 0:
                continue
            count = ctypes.cast(buf, ctypes.POINTER(wt.DWORD)).contents.value
            row_size = ctypes.sizeof(row_cls)
            base = ctypes.addressof(buf) + ctypes.sizeof(wt.DWORD)
            for idx in range(count):
                row = row_cls.from_address(base + idx * row_size)
                port = socket.ntohs(row.dwLocalPort & 0xFFFF)
                if port not in target_ports:
                    continue
                state_name = _WIN_TCP_STATE_NAMES.get(int(row.dwState))
                if not state_name:
                    continue
                if af == socket.AF_INET:
                    addr = socket.inet_ntoa(struct.pack("<I", row.dwLocalAddr))
                else:
                    addr = socket.inet_ntop(socket.AF_INET6, bytes(row.ucLocalAddr))
                entry = result.setdefault(
                    port,
                    {"listening": [], "draining_states": set()},
                )
                if state_name == "LISTEN":
                    pid = int(row.dwOwningPid)
                    if pid not in pid_names:
                        pid_names[pid] = _windows_process_name(pid)
                    entry["listening"].append(
                        {"pid": pid, "process": pid_names[pid], "address": addr}
                    )
                else:
                    entry["draining_states"].add(state_name)
    except Exception:
        return {}
    return result


def _inspect_tcp_ports_linux(target_ports: set[int]) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    if not target_ports:
        return result
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                lines = handle.readlines()[1:]
        except OSError:
            continue
        for line in lines:
            columns = line.split()
            if len(columns) < 4:
                continue
            state_name = _LINUX_TCP_STATE_NAMES.get(columns[3].upper())
            if not state_name:
                continue
            try:
                port = int(columns[1].rsplit(":", 1)[-1], 16)
            except ValueError:
                continue
            if port not in target_ports:
                continue
            entry = result.setdefault(port, {"listening": [], "draining_states": set()})
            if state_name == "LISTEN":
                entry["listening"].append({"pid": None, "process": None, "address": columns[1]})
            else:
                entry["draining_states"].add(state_name)
    return result


def inspect_tcp_ports(ports: list[int] | set[int] | tuple[int, ...]) -> dict[int, dict[str, Any]]:
    """Return live LISTEN owners and draining TCP states for the requested ports."""
    target_ports = {int(port) for port in ports if 1 <= int(port) <= 65535}
    if not target_ports:
        return {}
    if os.name == "nt":
        raw = _inspect_tcp_ports_windows(target_ports)
    else:
        raw = _inspect_tcp_ports_linux(target_ports)
    cleaned: dict[int, dict[str, Any]] = {}
    for port, info in raw.items():
        cleaned[port] = {
            "listening": info["listening"],
            "draining_states": sorted(info["draining_states"]),
        }
    return cleaned


def _bind_probe_error(port: int) -> int | None:
    targets = (
        (socket.AF_INET, "0.0.0.0"),
        (socket.AF_INET, "127.0.0.1"),
        (socket.AF_INET6, "::"),
        (socket.AF_INET6, "::1"),
    )
    for family, host in targets:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                if os.name != "nt":
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((host, port))
        except OSError as exc:
            err_code = getattr(exc, "winerror", None) or exc.errno
            if family == socket.AF_INET6 and exc.errno in _IPV6_UNSUPPORTED_ERRNOS:
                continue
            return int(err_code) if err_code is not None else -1
    return None


def diagnose_bind_failure(
    port: int,
    tcp_info: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify why a TCP port cannot be bound (foreign process, draining, or OS reserved)."""
    if tcp_info is None:
        info = inspect_tcp_ports([port]).get(port, {})
    else:
        info = tcp_info.get(port, {})
    listeners = info.get("listening") or []
    if listeners:
        primary = listeners[0]
        pid = primary.get("pid")
        process = primary.get("process")
        if process and pid:
            label = f"被 {process} (PID {pid}) 占用"
        elif pid:
            label = f"被其他程序占用 (PID {pid})"
        else:
            label = "已被其他程序监听"
        extra: dict[str, Any] = {}
        if pid:
            extra["owner_pid"] = pid
        if process:
            extra["owner_process"] = process
        return {"available": False, "reason": "busy", "label": label, **extra}

    draining = info.get("draining_states") or []
    err_code = _bind_probe_error(port)
    if draining:
        return {
            "available": False,
            "reason": "releasing",
            "label": f"端口释放中 ({'/'.join(draining)})",
        }
    if os.name == "nt" and err_code == 10013:
        return {
            "available": False,
            "reason": "system-reserved",
            "label": "系统保留端口段 (Hyper-V/WinNAT)",
        }
    return {"available": False, "reason": "busy", "label": "系统不可绑定"}


def _can_bind_tcp_port(port: int) -> bool:
    """Return True when the port can be bound across IPv4 and IPv6 wildcard/loopback.

    Checking only 0.0.0.0 misses exclusive 127.0.0.1 listeners on some stacks,
    checking only IPv4 misses IPv6 (:: / ::1) listeners, and checking only
    loopback misses foreign wildcard binds.

    On Windows, do NOT enable SO_REUSEADDR here: Winsock SO_REUSEADDR lets a
    probe bind over an active listener. On Linux/POSIX, enable SO_REUSEADDR so
    recently closed TIME_WAIT sockets do not falsely fail allocation.
    """
    return _bind_probe_error(port) is None


def _inspect_udp_ports_windows(target_ports: set[int]) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    if not target_ports:
        return result
    try:
        import ctypes.wintypes as wt

        class _UdpRow(ctypes.Structure):
            _fields_ = [
                ("dwLocalAddr", wt.DWORD),
                ("dwLocalPort", wt.DWORD),
                ("dwOwningPid", wt.DWORD),
            ]

        class _Udp6Row(ctypes.Structure):
            _fields_ = [
                ("ucLocalAddr", ctypes.c_ubyte * 16),
                ("dwLocalScopeId", wt.DWORD),
                ("dwLocalPort", wt.DWORD),
                ("dwOwningPid", wt.DWORD),
            ]

        iphlpapi = ctypes.WinDLL("iphlpapi")
        pid_names: dict[int, str | None] = {}
        for af, row_cls in ((socket.AF_INET, _UdpRow), (socket.AF_INET6, _Udp6Row)):
            size = wt.DWORD(0)
            iphlpapi.GetExtendedUdpTable(None, ctypes.byref(size), False, af, 1, 0)
            if size.value <= 0:
                continue
            buf = (ctypes.c_ubyte * size.value)()
            if iphlpapi.GetExtendedUdpTable(buf, ctypes.byref(size), False, af, 1, 0) != 0:
                continue
            count = ctypes.cast(buf, ctypes.POINTER(wt.DWORD)).contents.value
            row_size = ctypes.sizeof(row_cls)
            base = ctypes.addressof(buf) + ctypes.sizeof(wt.DWORD)
            for idx in range(count):
                row = row_cls.from_address(base + idx * row_size)
                port = socket.ntohs(row.dwLocalPort & 0xFFFF)
                if port not in target_ports:
                    continue
                if af == socket.AF_INET:
                    addr = socket.inet_ntoa(struct.pack("<I", row.dwLocalAddr))
                else:
                    addr = socket.inet_ntop(socket.AF_INET6, bytes(row.ucLocalAddr))
                pid = int(row.dwOwningPid)
                if pid not in pid_names:
                    pid_names[pid] = _windows_process_name(pid)
                entry = result.setdefault(port, {"listening": []})
                entry["listening"].append({"pid": pid, "process": pid_names[pid], "address": addr})
    except Exception:
        return {}
    return result


def _inspect_udp_ports_linux(target_ports: set[int]) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    if not target_ports:
        return result
    for path in ("/proc/net/udp", "/proc/net/udp6"):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                lines = handle.readlines()[1:]
        except OSError:
            continue
        for line in lines:
            columns = line.split()
            if len(columns) < 4 or columns[3].upper() != "07":
                continue
            try:
                port = int(columns[1].rsplit(":", 1)[-1], 16)
            except ValueError:
                continue
            if port not in target_ports:
                continue
            entry = result.setdefault(port, {"listening": []})
            entry["listening"].append({"pid": None, "process": None, "address": columns[1]})
    return result


def inspect_udp_ports(ports: list[int] | set[int] | tuple[int, ...]) -> dict[int, dict[str, Any]]:
    """Return live bound UDP socket owners for the requested ports."""
    target_ports = {int(port) for port in ports if 1 <= int(port) <= 65535}
    if not target_ports:
        return {}
    if os.name == "nt":
        return _inspect_udp_ports_windows(target_ports)
    return _inspect_udp_ports_linux(target_ports)


def _bind_udp_probe_error(port: int) -> int | None:
    targets = (
        (socket.AF_INET, "0.0.0.0"),
        (socket.AF_INET, "127.0.0.1"),
        (socket.AF_INET6, "::"),
        (socket.AF_INET6, "::1"),
    )
    for family, host in targets:
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.bind((host, port))
        except OSError as exc:
            err_code = getattr(exc, "winerror", None) or exc.errno
            if family == socket.AF_INET6 and exc.errno in _IPV6_UNSUPPORTED_ERRNOS:
                continue
            return int(err_code) if err_code is not None else -1
    return None


def _can_bind_udp_port(port: int) -> bool:
    return _bind_udp_probe_error(port) is None


def listening_udp_ports(
    ports: list[int] | set[int] | tuple[int, ...],
    *,
    allowed_pids: set[int] | None = None,
) -> list[int]:
    target = sorted({int(p) for p in ports if 1 <= int(p) <= 65535})
    if not target:
        return []
    info = inspect_udp_ports(target)
    found: list[int] = []
    for port in target:
        listeners = (info.get(port) or {}).get("listening") or []
        if os.name == "nt" and allowed_pids is not None:
            if any(item.get("pid") in allowed_pids for item in listeners):
                found.append(port)
        elif listeners or not _can_bind_udp_port(port):
            found.append(port)
    return found


def diagnose_udp_bind_failure(
    port: int,
    udp_info: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if udp_info is None:
        info = inspect_udp_ports([port]).get(port, {})
    else:
        info = udp_info.get(port, {})
    listeners = info.get("listening") or []
    if listeners:
        primary = listeners[0]
        pid = primary.get("pid")
        process = primary.get("process")
        if process and pid:
            label = f"UDP 被 {process} (PID {pid}) 占用"
        elif pid:
            label = f"UDP 被其他程序占用 (PID {pid})"
        else:
            label = "UDP 已被其他程序占用"
        extra: dict[str, Any] = {}
        if pid:
            extra["owner_pid"] = pid
        if process:
            extra["owner_process"] = process
        return {"available": False, "reason": "busy", "label": label, **extra}
    err_code = _bind_udp_probe_error(port)
    if os.name == "nt" and err_code == 10013:
        return {"available": False, "reason": "system-reserved", "label": "系统保留 UDP 端口段"}
    return {"available": False, "reason": "busy", "label": "UDP 端口不可绑定"}


def _stderr_log_path(config_path: Path) -> Path:
    return config_path.with_name(f"{config_path.stem}.stderr.log")


def _tail_text(path: Path, limit: int = 4000) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if not data:
        return ""
    return data[-limit:].decode(errors="replace").strip()


def _failing_outbound_hint(config_path: Path, output: str) -> str:
    """Best-effort hint naming the outbound that made sing-box reject the config."""
    match = re.search(r"outbounds\[(\d+)\]", output)
    if not match:
        return ""
    index = int(match.group(1))
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        outbound = (config.get("outbounds") or [])[index]
    except Exception:
        return f" (outbounds[{index}])"
    if not isinstance(outbound, dict):
        return f" (outbounds[{index}])"
    tag = outbound.get("tag")
    server = outbound.get("server")
    if tag and server:
        return f" (outbound {tag} @ {server})"
    if tag:
        return f" (outbound {tag})"
    return f" (outbounds[{index}])"
