#!/usr/bin/env python3
"""Build non-Docker portable or standalone release archives for Windows & Linux.

Modes:
- portable: Cross-compiles Go binaries (pool-router, proxycheck) + bundles sing-box
  + Python app & scripts. Can build Windows & Linux (amd64/arm64) from ANY OS with Go.
  Ideal for ultra-low-spec VPS (256MB-512MB RAM, no Docker, no Go compiler needed).
- standalone: Uses PyInstaller (--onedir) on the matching host OS to bundle the Python
  runtime as well -> zero Python, zero Go, zero Docker needed on the target machine.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SING_BOX_VERSION = "1.14.8"
TARGETS = {
    "windows-amd64": ("windows", "amd64"),
    "windows-arm64": ("windows", "arm64"),
    "linux-amd64": ("linux", "amd64"),
    "linux-arm64": ("linux", "arm64"),
}

PYINSTALLER_HIDDEN_IMPORTS = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "socksio",
    "anyio._backends._asyncio",
]


def host_target_name() -> str:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    os_part = "windows" if sys_name == "windows" else "linux"
    arch_part = "arm64" if machine in {"arm64", "aarch64"} else "amd64"
    return f"{os_part}-{arch_part}"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_lf_bytes(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def copy_tree_filtered(src: Path, dst: Path, *, force_lf_exts: set[str] | None = None) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        parts = set(rel.parts)
        if "__pycache__" in parts or ".pytest_cache" in parts:
            continue
        if item.suffix in {".pyc", ".pyo"}:
            continue
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if force_lf_exts and item.suffix.lower() in force_lf_exts:
            target.write_bytes(ensure_lf_bytes(item.read_bytes()))
        else:
            shutil.copy2(item, target)


def build_go_binaries(target_os: str, target_arch: str, bin_dir: Path) -> None:
    go_exe = shutil.which("go")
    if not go_exe:
        raise RuntimeError("Go toolchain not found on PATH; required to cross-compile pool-router and proxycheck.")
    go_dir = ROOT / "proxycheck-api"
    suffix = ".exe" if target_os == "windows" else ""
    env = os.environ.copy()
    env["CGO_ENABLED"] = "0"
    env["GOOS"] = target_os
    env["GOARCH"] = target_arch

    for name, pkg in (("pool-router", "./cmd/pool-router"), ("proxycheck", "./cmd/proxycheck")):
        out_path = bin_dir / f"{name}{suffix}"
        print(f"  [go] building {name}{suffix} ({target_os}/{target_arch})...", flush=True)
        subprocess.run(
            [go_exe, "build", "-trimpath", "-ldflags=-s -w", "-o", str(out_path), pkg],
            cwd=str(go_dir),
            env=env,
            check=True,
        )
        if target_os != "windows":
            out_path.chmod(0o755)


def fetch_sing_box_binary(
    target_os: str,
    target_arch: str,
    version: str,
    bin_dir: Path,
    cache_dir: Path,
    *,
    local_override: Path | None = None,
) -> None:
    suffix = ".exe" if target_os == "windows" else ""
    target_bin = bin_dir / f"sing-box{suffix}"

    # Fast path: reuse local host sing-box binary if explicitly requested and matching OS/arch.
    if local_override and local_override.is_file():
        print(f"  [sing-box] using local binary {local_override}", flush=True)
        shutil.copy2(local_override, target_bin)
        if target_os != "windows":
            target_bin.chmod(0o755)
        return

    ext = "zip" if target_os == "windows" else "tar.gz"
    asset = f"sing-box-{version}-{target_os}-{target_arch}.{ext}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    archive = cache_dir / asset

    if not archive.exists():
        url = f"https://github.com/SagerNet/sing-box/releases/download/v{version}/{asset}"
        tmp_dl = archive.with_suffix(archive.suffix + ".part")
        last_err: Exception | None = None
        for attempt in range(1, 3):
            print(f"  [sing-box] downloading {url} (attempt {attempt}/2)...", flush=True)
            req = urllib.request.Request(url, headers={"User-Agent": "proxy-pool-manager-packager/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=45) as resp, tmp_dl.open("wb") as out:
                    shutil.copyfileobj(resp, out)
                tmp_dl.replace(archive)
                last_err = None
                break
            except Exception as exc:
                tmp_dl.unlink(missing_ok=True)
                last_err = exc
        if last_err is not None:
            raise last_err
    else:
        print(f"  [sing-box] using cached archive {archive.name}", flush=True)

    wanted = f"sing-box{suffix}"
    if ext == "zip":
        with zipfile.ZipFile(archive, "r") as zf:
            match = next((m for m in zf.namelist() if Path(m).name == wanted), None)
            if not match:
                raise RuntimeError(f"{wanted} not found in {archive}")
            with zf.open(match) as src, target_bin.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    else:
        with tarfile.open(archive, "r:gz") as tf:
            member = next((m for m in tf.getmembers() if m.isfile() and Path(m.name).name == wanted), None)
            if not member:
                raise RuntimeError(f"{wanted} not found in {archive}")
            src = tf.extractfile(member)
            assert src is not None
            with src, target_bin.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        target_bin.chmod(0o755)


def build_standalone_executable(target_os: str, stage_dir: Path) -> None:
    if f"{target_os}-{ 'arm64' if platform.machine().lower() in {'arm64', 'aarch64'} else 'amd64' }" != host_target_name():
        raise RuntimeError(
            f"Standalone PyInstaller mode can only build for the current host OS ({host_target_name()}). "
            f"Use --mode portable for cross-platform builds or run standalone on a {target_os} runner."
        )
    pyinstaller = shutil.which("pyinstaller")
    cmd_prefix = [pyinstaller] if pyinstaller else [sys.executable, "-m", "PyInstaller"]
    # Quick import check
    probe = subprocess.run([sys.executable, "-c", "import PyInstaller"], capture_output=True)
    if probe.returncode != 0 and not pyinstaller:
        raise RuntimeError("PyInstaller is not installed. Install it first: python -m pip install pyinstaller")

    app_name = "ProxyPoolManager" if target_os == "windows" else "proxy-pool-manager"
    sep = ";" if target_os == "windows" else ":"
    with tempfile.TemporaryDirectory(prefix="ppm_pyi_") as build_tmp:
        tmp_path = Path(build_tmp)
        dist_tmp = tmp_path / "dist"
        work_tmp = tmp_path / "work"
        cmd = [
            *cmd_prefix,
            "--noconfirm",
            "--clean",
            "--onedir",
            "--contents-directory",
            "_internal",
            "--name",
            app_name,
            "--distpath",
            str(dist_tmp),
            "--workpath",
            str(work_tmp),
            "--specpath",
            str(tmp_path),
            "--add-data",
            f"{ROOT / 'templates'}{sep}templates",
            "--add-data",
            f"{ROOT / 'static'}{sep}static",
        ]
        for mod in PYINSTALLER_HIDDEN_IMPORTS:
            cmd.extend(["--hidden-import", mod])
        cmd.append(str(ROOT / "main.py"))

        print(f"  [pyinstaller] building {app_name} (--onedir)...")
        subprocess.run(cmd, cwd=str(ROOT), check=True)

        built_dir = dist_tmp / app_name
        for child in built_dir.iterdir():
            dest = stage_dir / child.name
            if child.is_dir():
                shutil.copytree(child, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(child, dest)


def write_launchers(stage_dir: Path, target_os: str, mode: str) -> None:
    if target_os == "windows":
        wrappers = {
            "start.bat": r'call "%~dp0scripts\start-service.bat" -Open %*',
            "stop.bat": r'call "%~dp0scripts\stop-service.bat" %*',
            "status.bat": r'call "%~dp0scripts\status-service.bat" %*',
            "doctor.bat": r'call "%~dp0scripts\doctor.bat" %*',
        }
        if mode == "portable":
            wrappers["install.bat"] = r'call "%~dp0scripts\install-windows.bat" %*'
        for fname, call_line in wrappers.items():
            content = f"@echo off\r\nsetlocal\r\n{call_line}\r\nexit /b %ERRORLEVEL%\r\n"
            (stage_dir / fname).write_bytes(content.encode("ascii"))
    else:
        wrappers = {
            "install.sh": '#!/usr/bin/env bash\nset -euo pipefail\nDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\nexec bash "$DIR/scripts/install-linux.sh" "$@"\n',
            "start.sh": '#!/usr/bin/env bash\nset -euo pipefail\nDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\nexec bash "$DIR/scripts/start-service.sh" "$@"\n',
            "stop.sh": '#!/usr/bin/env bash\nset -euo pipefail\nDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\nexec bash "$DIR/scripts/stop-service.sh" "$@"\n',
            "status.sh": '#!/usr/bin/env bash\nset -euo pipefail\nDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\nexec bash "$DIR/scripts/status-service.sh" "$@"\n',
            "doctor.sh": '#!/usr/bin/env bash\nset -euo pipefail\nDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\nexec bash "$DIR/scripts/doctor.sh" "$@"\n',
        }
        for fname, content in wrappers.items():
            p = stage_dir / fname
            p.write_bytes(content.encode("utf-8"))
            p.chmod(0o755)


def copy_common_files(stage_dir: Path, target_os: str, mode: str) -> None:
    (stage_dir / "bin").mkdir(parents=True, exist_ok=True)
    (stage_dir / "config").mkdir(parents=True, exist_ok=True)
    (stage_dir / "tmp").mkdir(parents=True, exist_ok=True)
    (stage_dir / "docs").mkdir(parents=True, exist_ok=True)
    (stage_dir / "scripts").mkdir(parents=True, exist_ok=True)

    # Example configs & docs (NEVER private config/*.json, *.db, .env, AGENTS.md)
    for rel in (
        "config/app.example.json",
        "config/app.lowspec.example.json",
        "config/app.docker.example.json",
        ".env.example",
        "README.md",
        "docs/operation.md",
    ):
        src = ROOT / rel
        if src.is_file():
            shutil.copy2(src, stage_dir / rel)

    if mode == "portable":
        shutil.copy2(ROOT / "main.py", stage_dir / "main.py")
        shutil.copy2(ROOT / "requirements.txt", stage_dir / "requirements.txt")
        copy_tree_filtered(ROOT / "app", stage_dir / "app")
        copy_tree_filtered(ROOT / "templates", stage_dir / "templates")
        copy_tree_filtered(ROOT / "static", stage_dir / "static")

    # Copy target-appropriate scripts (normalize .sh to LF!)
    scripts_src = ROOT / "scripts"
    for item in sorted(scripts_src.iterdir()):
        if not item.is_file():
            continue
        ext = item.suffix.lower()
        if target_os == "windows" and ext in {".ps1", ".bat"}:
            shutil.copy2(item, stage_dir / "scripts" / item.name)
        elif target_os == "linux" and ext == ".sh":
            out = stage_dir / "scripts" / item.name
            out.write_bytes(ensure_lf_bytes(item.read_bytes()))
            out.chmod(0o755)


def archive_stage(stage_dir: Path, archive_name: str, out_dir: Path, target_os: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    if target_os == "windows":
        archive_path = out_dir / f"{archive_name}.zip"
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for item in sorted(stage_dir.rglob("*")):
                rel = Path(archive_name) / item.relative_to(stage_dir)
                if item.is_dir():
                    continue
                zf.write(item, rel.as_posix())
        return archive_path

    archive_path = out_dir / f"{archive_name}.tar.gz"
    exec_names = {"sing-box", "pool-router", "proxycheck", "proxy-pool-manager"}
    with tarfile.open(archive_path, "w:gz") as tf:
        for item in sorted(stage_dir.rglob("*")):
            rel = Path(archive_name) / item.relative_to(stage_dir)
            info = tf.gettarinfo(str(item), arcname=rel.as_posix())
            if item.is_dir():
                info.mode = 0o755
            elif item.suffix == ".sh" or item.name in exec_names:
                info.mode = 0o755
            else:
                info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            if item.is_file():
                with item.open("rb") as f:
                    tf.addfile(info, f)
            else:
                tf.addfile(info)
    return archive_path


def package_one(
    target_key: str,
    *,
    mode: str,
    version_tag: str,
    sing_box_version: str,
    out_dir: Path,
    cache_dir: Path,
    skip_sing_box: bool,
    use_local_sing_box: bool,
) -> Path:
    target_os, target_arch = TARGETS[target_key]
    suffix_tag = f"-{version_tag}" if version_tag else ""
    archive_name = f"proxy-pool-manager{suffix_tag}-{target_os}-{target_arch}-{mode}"
    print(f"\n==> Packaging {archive_name}", flush=True)

    with tempfile.TemporaryDirectory(prefix=f"ppm_stage_{target_key}_") as tmp:
        stage = Path(tmp) / archive_name
        stage.mkdir(parents=True, exist_ok=True)

        copy_common_files(stage, target_os, mode)
        if mode == "standalone":
            build_standalone_executable(target_os, stage)
        build_go_binaries(target_os, target_arch, stage / "bin")
        if not skip_sing_box:
            local_sb: Path | None = None
            if use_local_sing_box and target_key == host_target_name():
                candidate = ROOT / "bin" / ("sing-box.exe" if target_os == "windows" else "sing-box")
                if candidate.is_file():
                    local_sb = candidate
            fetch_sing_box_binary(
                target_os,
                target_arch,
                sing_box_version,
                stage / "bin",
                cache_dir,
                local_override=local_sb,
            )
        write_launchers(stage, target_os, mode)
        archive_path = archive_stage(stage, archive_name, out_dir, target_os)

    size_mb = archive_path.stat().st_size / (1024 * 1024)
    digest = sha256_file(archive_path)
    print(f"  [done] {archive_path.name} ({size_mb:.2f} MiB) sha256={digest[:16]}...", flush=True)
    return archive_path


def write_checksums(out_dir: Path) -> Path:
    sums_path = out_dir / "SHA256SUMS.txt"
    entries = []
    for item in sorted(out_dir.iterdir()):
        if item.is_file() and (item.name.endswith(".zip") or item.name.endswith(".tar.gz")):
            entries.append(f"{sha256_file(item)}  {item.name}")
    sums_path.write_text("\n".join(entries) + ("\n" if entries else ""), encoding="utf-8")
    return sums_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Package non-Docker Proxy Pool Manager releases")
    parser.add_argument(
        "--target",
        action="append",
        choices=[*TARGETS.keys(), "all"],
        help="Target platform (repeatable). Default: current host target.",
    )
    parser.add_argument(
        "--mode",
        choices=["portable", "standalone"],
        default="portable",
        help="portable (Go+sing-box+Python source) or standalone (PyInstaller zero-Python bundle).",
    )
    parser.add_argument("--version", default="", help="Optional version tag in filename (e.g. v1.2.0).")
    parser.add_argument("--sing-box-version", default=DEFAULT_SING_BOX_VERSION, help=f"sing-box version (default: {DEFAULT_SING_BOX_VERSION}).")
    parser.add_argument("--out-dir", default=str(ROOT / "dist"), help="Output directory (default: dist/).")
    parser.add_argument("--cache-dir", default=str(ROOT / "tmp" / "release-cache"), help="sing-box download cache dir.")
    parser.add_argument("--skip-sing-box", action="store_true", help="Skip bundling sing-box binary.")
    parser.add_argument("--use-local-sing-box", action="store_true", help="Reuse bin/sing-box(.exe) when building for host OS.")
    args = parser.parse_args(argv)

    raw_targets = args.target or [host_target_name()]
    selected: list[str] = []
    for t in raw_targets:
        if t == "all":
            for k in ("windows-amd64", "linux-amd64", "linux-arm64"):
                if k not in selected:
                    selected.append(k)
        elif t not in selected:
            selected.append(t)

    out_dir = Path(args.out_dir).resolve()
    cache_dir = Path(args.cache_dir).resolve()

    built: list[Path] = []
    for target_key in selected:
        built.append(
            package_one(
                target_key,
                mode=args.mode,
                version_tag=args.version.strip(),
                sing_box_version=args.sing_box_version.strip(),
                out_dir=out_dir,
                cache_dir=cache_dir,
                skip_sing_box=args.skip_sing_box,
                use_local_sing_box=args.use_local_sing_box,
            )
        )

    sums = write_checksums(out_dir)
    print(f"\nBuilt {len(built)} archive(s) in {out_dir}")
    print(f"Checksums written to {sums}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
