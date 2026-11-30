from __future__ import annotations

import hashlib
import json
import os
import platform as _platform_mod
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import http.client
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

# 理由: Windowsではmsvcrtのみ、POSIXではfcntlのみが標準ライブラリに存在するためOS分岐で読み込む
if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_UV_CONFIRM_REQUIRED = 10
EXIT_LOCK_TIMEOUT = 11

SCHEMA_VERSION = 1
NEW_BUILD_MIN_FREE_BYTES = 2_684_354_560
REPAIR_OR_CACHE_MIN_FREE_BYTES = 536_870_912
NOTO_CJK_MAX_BYTES = 33_554_432
DEFAULT_LOCK_TIMEOUT_SEC = 300.0
LOCK_POLL_INTERVAL_SEC = 0.5
PROBE_TIMEOUT_SEC = 15.0
FONT_DOWNLOAD_TIMEOUT_SEC = 60.0

NOTO_CJK_URL = (
    "https://github.com/notofonts/noto-cjk/raw/Sans2.004/"
    "Sans/OTF/Japanese/NotoSansCJKjp-Regular.otf"
)
NOTO_CJK_SHA256 = "68a3fc98800b2a27b371f2fb79991daf3633bd89309d4ffaa6946fd587f375b5"
NOTO_CJK_FILENAME = "NotoSansCJKjp-Regular.otf"

UV_INSTALL_SH_URL = "https://astral.sh/uv/install.sh"
UV_INSTALL_PS1_URL = "https://astral.sh/uv/install.ps1"

REQUIRED_PIP_PACKAGES: Tuple[str, ...] = (
    "build123d",
    "manifold3d",
    "trimesh",
    "shapely",
    "networkx",
    "numpy",
    "scipy",
    "pypdf",
    "playwright",
    "ezdxf",
    "lxml",
)

REQUIRED_IMPORT_MODULES: Tuple[str, ...] = (
    "build123d",
    "OCP",
    "manifold3d",
    "trimesh",
    "shapely",
    "networkx",
    "numpy",
    "scipy",
    "pypdf",
    "playwright",
    "ezdxf",
    "lxml",
)

LIBRARY_SUBDIRS: Tuple[str, ...] = (
    "machines",
    "materials",
    "parts",
    "suppliers",
    "theory",
)

REQUIRED_THREE_FILES: Tuple[str, ...] = (
    "build/three.module.min.js",
    "build/three.core.js",
    "examples/jsm/loaders/GLTFLoader.js",
    "examples/jsm/utils/BufferGeometryUtils.js",
    "examples/jsm/utils/SkeletonUtils.js",
    "LICENSE",
)

VALID_VENV_ARCHES = frozenset({"arm64", "aarch64", "x86_64", "amd64"})
X64_VENV_ARCHES = frozenset({"x86_64", "amd64"})

EXPECTED_ENV_KEYS = frozenset(
    {
        "schema_version",
        "python",
        "python_posix",
        "python_version",
        "venv_dir",
        "venv_arch",
        "host_platform",
        "host_machine",
        "ocp_version",
        "build123d_version",
        "requirements_sha256",
        "package_versions",
        "browsers_dir",
        "chromium_ok",
        "swiftshader_enabled",
        "fallback_mode",
        "chromium_reason",
        "cjk_font_ok",
        "cjk_font_path",
        "threejs_dir",
        "library_dir",
        "smoke_ok",
        "verified_at",
    }
)

_PY313_VER_RE = re.compile(r"^3\.13\.\d+\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_UTC_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_REQ_LINE_RE = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s#]+)\Z")


class EnvBoundaryError(ValueError):
    pass


class LockTimeoutError(RuntimeError):
    def __init__(self, lock_path: Path, timeout_sec: float, holder_pid: Optional[int]) -> None:
        self.lock_path = lock_path
        self.timeout_sec = timeout_sec
        self.holder_pid = holder_pid
        holder_desc = f" (held by pid={holder_pid})" if holder_pid is not None else ""
        super().__init__(
            f"timed out after {timeout_sec:.1f}s waiting for setup lock {lock_path}{holder_desc}"
        )


@dataclass(frozen=True)
class PlatformInfo:
    sys_platform: str
    machine: str
    processor_arch: str = ""
    processor_arch_w6432: str = ""

    @classmethod
    def current(cls, env: Optional[Mapping[str, str]] = None) -> PlatformInfo:
        environ = os.environ if env is None else env
        return cls(
            sys_platform=sys.platform,
            machine=_platform_mod.machine(),
            processor_arch=environ.get("PROCESSOR_ARCHITECTURE", ""),
            processor_arch_w6432=environ.get("PROCESSOR_ARCHITEW6432", ""),
        )

    @property
    def is_windows(self) -> bool:
        return self.sys_platform.lower().startswith("win")

    @property
    def is_macos(self) -> bool:
        return self.sys_platform.lower() == "darwin"

    @property
    def is_windows_arm64(self) -> bool:
        if not self.is_windows:
            return False
        candidates = (self.machine, self.processor_arch, self.processor_arch_w6432)
        return any(c.strip().lower() in ("arm64", "aarch64") for c in candidates if c)


@dataclass(frozen=True)
class EnvPaths:
    mnx_home: Path
    venv_dir: Path
    venv_python: Path
    venv_python_posix: str
    uv_python_dir: Path
    browsers_dir: Path
    library_dir: Path
    fonts_dir: Path
    lock_path: Path
    lock_info_path: Path
    cache_dir: Path
    uv_cache_dir: Path
    env_json_path: Path
    plugin_root: Path
    threejs_dir: Path
    requirements_path: Path
    smoke_worker_path: Path
    uv_bin_override: Optional[Path] = None


@dataclass(frozen=True)
class CmdResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str], Optional[Mapping[str, str]], Optional[Path], float], CmdResult]
DiskFreeFn = Callable[[Path], int]
DevIdFn = Callable[[Path], int]
FontFetcherFn = Callable[[str, float, int], bytes]


@dataclass(frozen=True)
class CheckReport:
    ok: bool
    exit_code: int
    python_posix: str
    fallback_mode: str
    lines: Tuple[str, ...]
    issues: Tuple[str, ...]
    env_record: Optional[Dict[str, object]] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "python_posix": self.python_posix,
            "fallback_mode": self.fallback_mode,
            "lines": list(self.lines),
            "issues": list(self.issues),
            "env_record": self.env_record,
        }


@dataclass(frozen=True)
class SetupReport:
    ok: bool
    exit_code: int
    python_posix: str
    fallback_mode: str
    lines: Tuple[str, ...]
    error: Optional[str] = None
    env_record: Optional[Dict[str, object]] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "python_posix": self.python_posix,
            "fallback_mode": self.fallback_mode,
            "lines": list(self.lines),
            "error": self.error,
            "env_record": self.env_record,
        }


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_posix_path_str(raw_path: str, is_windows: bool = False) -> str:
    if is_windows or bool(_WIN_ABS_RE.match(raw_path)):
        return PureWindowsPath(raw_path).as_posix()
    return Path(raw_path).as_posix()


def default_plugin_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _expand_with_home(raw: str, home_dir: Path) -> Path:
    if raw == "~":
        return home_dir
    if raw.startswith("~/") or raw.startswith("~\\"):
        return home_dir / raw[2:]
    return Path(raw).expanduser()


def _validate_isolated_dir(raw: str, label: str, home_dir: Path) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise EnvBoundaryError(f"{label} must be a non-empty single-line path, got {raw!r}")
    expanded = _expand_with_home(raw.strip(), home_dir)
    if not expanded.is_absolute():
        raise EnvBoundaryError(f"{label} must be an absolute path after '~' expansion, got {raw!r}")
    resolved = Path(os.path.realpath(str(expanded)))
    if len(resolved.parts) <= 1:
        raise EnvBoundaryError(f"{label} must not be the filesystem root: {resolved}")

    legacy_resolved = Path(os.path.realpath(str(home_dir / ".monozukuri")))
    cand_fold = tuple(part.casefold() for part in resolved.parts)
    leg_fold = tuple(part.casefold() for part in legacy_resolved.parts)
    if len(cand_fold) >= len(leg_fold) and cand_fold[: len(leg_fold)] == leg_fold:
        raise EnvBoundaryError(
            f"{label} must not point to or inside legacy ~/.monozukuri: {raw!r} -> {resolved}"
        )
    return resolved


def resolve_env_paths(
    env: Optional[Mapping[str, str]] = None,
    home_dir: Optional[Path] = None,
    plugin_root: Optional[Path] = None,
    platform_info: Optional[PlatformInfo] = None,
) -> EnvPaths:
    environ = os.environ if env is None else env
    pinfo = PlatformInfo.current(environ) if platform_info is None else platform_info
    effective_home = Path.home() if home_dir is None else Path(os.path.realpath(str(home_dir)))
    if len(effective_home.parts) <= 1:
        raise EnvBoundaryError(f"home_dir must not be filesystem root: {effective_home}")

    raw_mnx_home = environ.get("MNX_HOME")
    if raw_mnx_home is not None:
        mnx_home = _validate_isolated_dir(raw_mnx_home, "MNX_HOME", effective_home)
    else:
        mnx_home = _validate_isolated_dir(str(effective_home / ".monozukuri-next"), "MNX_HOME", effective_home)

    raw_cache_dir = environ.get("MNX_CACHE_DIR")
    if raw_cache_dir is not None:
        cache_dir = _validate_isolated_dir(raw_cache_dir, "MNX_CACHE_DIR", effective_home)
    else:
        cache_dir = _validate_isolated_dir(
            str(effective_home / ".cache" / "monozukuri-next"), "MNX_CACHE_DIR", effective_home
        )

    uv_override: Optional[Path] = None
    raw_uv_bin = environ.get("MNX_UV_BIN")
    if raw_uv_bin is not None:
        if not raw_uv_bin.strip() or "\x00" in raw_uv_bin or "\n" in raw_uv_bin or "\r" in raw_uv_bin:
            raise EnvBoundaryError(f"MNX_UV_BIN must be a valid file path, got {raw_uv_bin!r}")
        cand_uv = _expand_with_home(raw_uv_bin.strip(), effective_home)
        if not cand_uv.is_absolute() or not cand_uv.is_file() or not os.access(str(cand_uv), os.X_OK):
            raise EnvBoundaryError(
                f"MNX_UV_BIN must point to an existing executable file: {raw_uv_bin!r}"
            )
        uv_override = Path(os.path.realpath(str(cand_uv)))

    venv_dir = mnx_home / "venv"
    if pinfo.is_windows:
        venv_python = venv_dir / "Scripts" / "python.exe"
    else:
        venv_python = venv_dir / "bin" / "python"
    venv_python_posix = to_posix_path_str(str(venv_python), is_windows=pinfo.is_windows)
    if "\\" in venv_python_posix:
        raise EnvBoundaryError(f"venv python path must not contain backslashes: {venv_python_posix!r}")

    plug = default_plugin_root() if plugin_root is None else Path(os.path.realpath(str(plugin_root)))
    setup_skill_dir = plug / "skills" / "monozukuri-next-setup"
    return EnvPaths(
        mnx_home=mnx_home,
        venv_dir=venv_dir,
        venv_python=venv_python,
        venv_python_posix=venv_python_posix,
        uv_python_dir=mnx_home / "python",
        browsers_dir=mnx_home / "browsers",
        library_dir=mnx_home / "library",
        fonts_dir=mnx_home / "assets" / "fonts",
        lock_path=mnx_home / ".setup.lock",
        lock_info_path=mnx_home / ".setup.lock.info.json",
        cache_dir=cache_dir,
        uv_cache_dir=cache_dir / "uv",
        env_json_path=cache_dir / "env.json",
        plugin_root=plug,
        threejs_dir=plug / "assets" / "vendor" / "three",
        requirements_path=setup_skill_dir / "requirements-venv.txt",
        smoke_worker_path=setup_skill_dir / "scripts" / "_smoke_worker.py",
        uv_bin_override=uv_override,
    )


def compute_requirements_sha256(requirements_path: Path) -> str:
    if not requirements_path.is_file():
        raise FileNotFoundError(f"requirements file missing: {requirements_path}")
    raw_text = requirements_path.read_text(encoding="utf-8")
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    seen_pkgs: Dict[str, str] = {}
    for lineno, line in enumerate(normalized.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        match = _REQ_LINE_RE.match(stripped)
        if match is None:
            raise ValueError(
                f"{requirements_path}:{lineno}: requirement must be pinned with '==': {line!r}"
            )
        pkg_name = match.group(1).lower()
        if pkg_name in seen_pkgs:
            raise ValueError(f"{requirements_path}:{lineno}: duplicate package {pkg_name!r}")
        seen_pkgs[pkg_name] = match.group(2)

    expected_lower = {p.lower() for p in REQUIRED_PIP_PACKAGES}
    if set(seen_pkgs.keys()) != expected_lower:
        missing = sorted(expected_lower - set(seen_pkgs.keys()))
        extra = sorted(set(seen_pkgs.keys()) - expected_lower)
        raise ValueError(
            f"{requirements_path}: pinned packages mismatch (missing={missing}, extra={extra})"
        )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def verify_bundled_assets(paths: EnvPaths) -> List[str]:
    issues: List[str] = []
    if not paths.threejs_dir.is_dir():
        issues.append(f"MISSING: bundled Three.js directory {paths.threejs_dir}")
    else:
        for rel in REQUIRED_THREE_FILES:
            target = paths.threejs_dir / rel
            if not target.is_file() or target.stat().st_size == 0:
                issues.append(f"MISSING: bundled Three.js asset {target}")
    if not paths.requirements_path.is_file():
        issues.append(f"MISSING: pinned requirements file {paths.requirements_path}")
    else:
        try:
            compute_requirements_sha256(paths.requirements_path)
        except ValueError as exc:
            issues.append(f"BROKEN: {exc}")
    if not paths.smoke_worker_path.is_file():
        issues.append(f"MISSING: smoke worker script {paths.smoke_worker_path}")
    return issues


def _is_strict_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_strict_bool(val: object) -> bool:
    return isinstance(val, bool)


def _is_nonempty_str(val: object) -> bool:
    return isinstance(val, str) and bool(val.strip()) and "\n" not in val and "\r" not in val and "\x00" not in val


def _is_abs_path_str(val: object) -> bool:
    if not _is_nonempty_str(val):
        return False
    s = str(val)
    return Path(s).is_absolute() or bool(_WIN_ABS_RE.match(s))


def validate_env_record(
    record: object,
    is_windows_arm64: bool = False,
) -> List[str]:
    if not isinstance(record, dict):
        return ["env.json root must be a JSON object"]

    errors: List[str] = []
    actual_keys = set(record.keys())
    missing_keys = sorted(EXPECTED_ENV_KEYS - actual_keys)
    extra_keys = sorted(actual_keys - EXPECTED_ENV_KEYS)
    if missing_keys:
        errors.append(f"env.json missing required keys: {missing_keys}")
    if extra_keys:
        errors.append(f"env.json contains unknown keys: {extra_keys}")
    if errors:
        return errors

    schema_ver = record.get("schema_version")
    if not _is_strict_int(schema_ver) or schema_ver != SCHEMA_VERSION:
        errors.append(f"schema_version must be integer {SCHEMA_VERSION}, got {schema_ver!r}")

    for path_key in ("python", "venv_dir", "browsers_dir", "threejs_dir", "library_dir"):
        if not _is_abs_path_str(record.get(path_key)):
            errors.append(f"'{path_key}' must be a non-empty absolute path string")

    py_posix = record.get("python_posix")
    if not _is_abs_path_str(py_posix) or "\\" in str(py_posix):
        errors.append("'python_posix' must be a forward-slash absolute path without backslashes")

    py_ver = record.get("python_version")
    if not _is_nonempty_str(py_ver) or _PY313_VER_RE.match(str(py_ver)) is None:
        errors.append(f"'python_version' must match 3.13.x, got {py_ver!r}")

    venv_arch = record.get("venv_arch")
    if not _is_nonempty_str(venv_arch) or str(venv_arch) != str(venv_arch).lower() or str(venv_arch) not in VALID_VENV_ARCHES:
        errors.append(f"'venv_arch' must be lowercase one of {sorted(VALID_VENV_ARCHES)}, got {venv_arch!r}")
    elif is_windows_arm64 and str(venv_arch) not in X64_VENV_ARCHES:
        errors.append(f"Windows ARM64 requires x86_64/amd64 venv_arch, got {venv_arch!r}")

    for str_key in ("host_platform", "host_machine", "ocp_version", "build123d_version"):
        if not _is_nonempty_str(record.get(str_key)):
            errors.append(f"'{str_key}' must be a non-empty string")

    req_sha = record.get("requirements_sha256")
    if not _is_nonempty_str(req_sha) or _SHA256_RE.match(str(req_sha)) is None:
        errors.append(f"'requirements_sha256' must be a 64-char lowercase hex SHA-256, got {req_sha!r}")

    pkg_vers = record.get("package_versions")
    if not isinstance(pkg_vers, dict):
        errors.append("'package_versions' must be an object")
    else:
        if set(pkg_vers.keys()) != set(REQUIRED_PIP_PACKAGES):
            errors.append(
                f"'package_versions' keys must match {sorted(REQUIRED_PIP_PACKAGES)}, got {sorted(pkg_vers.keys())}"
            )
        for k, v in pkg_vers.items():
            if not _is_nonempty_str(v):
                errors.append(f"package_versions[{k!r}] must be a non-empty string")
        if _is_nonempty_str(record.get("build123d_version")) and pkg_vers.get("build123d") != record.get("build123d_version"):
            errors.append("'build123d_version' must equal package_versions['build123d']")

    for bool_key in ("chromium_ok", "swiftshader_enabled", "cjk_font_ok", "smoke_ok"):
        if not _is_strict_bool(record.get(bool_key)):
            errors.append(f"'{bool_key}' must be a strict boolean, got {record.get(bool_key)!r}")

    if record.get("smoke_ok") is not True:
        errors.append("'smoke_ok' must be true in a healthy env.json")

    chromium_ok = record.get("chromium_ok")
    fallback_mode = record.get("fallback_mode")
    chromium_reason = record.get("chromium_reason")
    if chromium_ok is True:
        if fallback_mode != "none":
            errors.append(f"when chromium_ok is true, fallback_mode must be 'none', got {fallback_mode!r}")
        if chromium_reason is not None:
            errors.append("when chromium_ok is true, chromium_reason must be null")
    elif chromium_ok is False:
        if fallback_mode != "M2_2d_orthographic":
            errors.append(
                f"when chromium_ok is false, fallback_mode must be 'M2_2d_orthographic', got {fallback_mode!r}"
            )
        if not _is_nonempty_str(chromium_reason):
            errors.append("when chromium_ok is false, chromium_reason must be a non-empty string")

    cjk_ok = record.get("cjk_font_ok")
    cjk_path = record.get("cjk_font_path")
    if cjk_ok is True:
        if not _is_abs_path_str(cjk_path):
            errors.append("when cjk_font_ok is true, cjk_font_path must be an absolute path string")
    elif cjk_ok is False:
        if cjk_path is not None:
            errors.append("when cjk_font_ok is false, cjk_font_path must be null")

    verified_at = record.get("verified_at")
    if not _is_nonempty_str(verified_at) or _UTC_ISO_RE.match(str(verified_at)) is None:
        errors.append(f"'verified_at' must match YYYY-MM-DDTHH:MM:SSZ, got {verified_at!r}")

    return errors


def atomic_write_json(target_path: Path, payload: Mapping[str, object]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target_path))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def invalidate_env_json(env_json_path: Path) -> None:
    try:
        env_json_path.unlink()
    except FileNotFoundError:
        pass


def _read_lock_holder_pid(lock_info_path: Path) -> Optional[int]:
    try:
        raw = json.loads(lock_info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    pid = raw.get("pid")
    return pid if _is_strict_int(pid) and pid > 0 else None


def _try_lock_fd(fd: int) -> bool:
    try:
        if sys.platform == "win32":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


class SetupFileLock:
    def __init__(
        self,
        lock_path: Path,
        lock_info_path: Path,
        timeout_sec: float = DEFAULT_LOCK_TIMEOUT_SEC,
        poll_interval_sec: float = LOCK_POLL_INTERVAL_SEC,
        pid: Optional[int] = None,
    ) -> None:
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or timeout_sec <= 0:
            raise ValueError(f"lock timeout_sec must be > 0, got {timeout_sec!r}")
        self._lock_path = lock_path
        self._lock_info_path = lock_info_path
        self._timeout_sec = float(timeout_sec)
        self._poll_interval_sec = float(poll_interval_sec)
        self._pid = os.getpid() if pid is None else pid
        self._fd: Optional[int] = None

    def __enter__(self) -> SetupFileLock:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        # 理由: Windowsの強制範囲ロック中に既存ファイルを切り詰めないようO_CREAT|O_RDWRで開く
        fd = os.open(str(self._lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.fstat(fd).st_size == 0:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, b"@")
                    os.lseek(fd, 0, os.SEEK_SET)
                except OSError:
                    pass

            deadline = time.monotonic() + self._timeout_sec
            while not _try_lock_fd(fd):
                now = time.monotonic()
                if now >= deadline:
                    holder_pid = _read_lock_holder_pid(self._lock_info_path)
                    raise LockTimeoutError(self._lock_path, self._timeout_sec, holder_pid)
                sleep_dur = min(self._poll_interval_sec, max(0.01, deadline - now))
                time.sleep(sleep_dur)

            self._fd = fd
            atomic_write_json(
                self._lock_info_path,
                {"pid": self._pid, "started_at": utc_now_iso()},
            )
            return self
        except BaseException:
            if self._fd is None:
                os.close(fd)
            else:
                self.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            try:
                self._lock_info_path.unlink()
            except FileNotFoundError:
                pass
        finally:
            try:
                _unlock_fd(fd)
            finally:
                os.close(fd)


def _nearest_existing_ancestor(path: Path) -> Path:
    cur = path
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            return cur
        cur = parent
    return cur


def default_disk_free_bytes(path: Path) -> int:
    target = _nearest_existing_ancestor(path)
    return int(shutil.disk_usage(str(target)).free)


def default_device_id(path: Path) -> int:
    target = _nearest_existing_ancestor(path)
    return int(os.stat(str(target)).st_dev)


def check_disk_space(
    paths: EnvPaths,
    disk_free_fn: DiskFreeFn = default_disk_free_bytes,
    dev_id_fn: DevIdFn = default_device_id,
) -> Optional[str]:
    is_new_build = not paths.venv_python.is_file()
    required_home = NEW_BUILD_MIN_FREE_BYTES if is_new_build else REPAIR_OR_CACHE_MIN_FREE_BYTES
    free_home = disk_free_fn(paths.mnx_home)
    if free_home < required_home:
        return (
            f"insufficient free disk space for {paths.mnx_home}: "
            f"required >= {required_home} bytes ({required_home / (1024 ** 3):.2f} GiB), "
            f"available {free_home} bytes ({free_home / (1024 ** 3):.2f} GiB)"
        )

    if dev_id_fn(paths.cache_dir) != dev_id_fn(paths.mnx_home):
        free_cache = disk_free_fn(paths.cache_dir)
        if free_cache < REPAIR_OR_CACHE_MIN_FREE_BYTES:
            return (
                f"insufficient free disk space for cache volume {paths.cache_dir}: "
                f"required >= {REPAIR_OR_CACHE_MIN_FREE_BYTES} bytes (0.50 GiB), "
                f"available {free_cache} bytes ({free_cache / (1024 ** 3):.2f} GiB)"
            )
    return None


INHERITED_ENV_DROP: Tuple[str, ...] = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")


def _coerce_subproc_text(raw: object) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def default_run_command(
    cmd: Sequence[str],
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[Path] = None,
    timeout_sec: float = 600.0,
) -> CmdResult:
    # 理由: 呼び出し元の PYTHONPATH・PYTHONHOME・VIRTUAL_ENV が venv の Python に混ざると、正常な venv が BROKEN と判定される（反証レビュー 2 回目 C2-1）
    merged_env = {k: v for k, v in os.environ.items() if k not in INHERITED_ENV_DROP}
    if env is not None:
        merged_env.update(env)
    merged_env.setdefault("PYTHONUTF8", "1")
    try:
        completed = subprocess.run(
            list(cmd),
            env=merged_env,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        out_text = _coerce_subproc_text(exc.stdout)
        err_parts = [
            _coerce_subproc_text(exc.stderr).strip(),
            f"command timed out after {timeout_sec}s",
        ]
        return CmdResult(
            returncode=-1,
            stdout=out_text,
            stderr="\n".join(p for p in err_parts if p),
        )
    except OSError as exc:
        return CmdResult(
            returncode=-1,
            stdout="",
            stderr=f"{type(exc).__name__}: {exc}",
        )
    return CmdResult(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def discover_uv_binary(
    paths: EnvPaths,
    platform_info: PlatformInfo,
    home_dir: Optional[Path] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
) -> Optional[Path]:
    if paths.uv_bin_override is not None:
        return paths.uv_bin_override
    found = which_fn("uv")
    if found:
        cand = Path(found)
        if cand.is_file():
            return cand
    effective_home = Path.home() if home_dir is None else home_dir
    exe_name = "uv.exe" if platform_info.is_windows else "uv"
    candidates = [
        effective_home / ".local" / "bin" / exe_name,
        effective_home / ".cargo" / "bin" / exe_name,
    ]
    if platform_info.is_windows:
        candidates.append(effective_home / "AppData" / "Local" / "uv" / exe_name)
    for cand in candidates:
        if cand.is_file() and (platform_info.is_windows or os.access(str(cand), os.X_OK)):
            return cand
    return None


def select_uv_python_spec(platform_info: PlatformInfo) -> str:
    if platform_info.is_windows_arm64:
        return "cpython-3.13-windows-x86_64-none"
    return "3.13"


def ensure_library_skeleton(library_dir: Path) -> None:
    library_dir.mkdir(parents=True, exist_ok=True)
    for sub in LIBRARY_SUBDIRS:
        (library_dir / sub).mkdir(parents=True, exist_ok=True)


def _system_cjk_font_candidates(platform_info: PlatformInfo, home_dir: Path) -> List[Path]:
    if platform_info.is_macos:
        return [
            Path("/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc"),
            Path("/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc"),
            Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
        ]
    if platform_info.is_windows:
        win_fonts = Path(os.environ.get("WINDIR", "C:\\Windows")) / "Fonts"
        return [
            win_fonts / "YuGothM.ttc",
            win_fonts / "meiryo.ttc",
            win_fonts / "msgothic.ttc",
        ]
    linux_roots = (
        Path("/usr/share/fonts"),
        Path("/usr/local/share/fonts"),
        home_dir / ".local" / "share" / "fonts",
    )
    prefixes = ("notosanscjkjp", "notosanscjk", "notosansjp", "ipaexg.ttf", "ipag.ttf")
    matched: List[Path] = []
    for root in linux_roots:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(str(root)):
            dirnames.sort()
            for fname in sorted(filenames):
                lower = fname.lower()
                if any(lower.startswith(pref) for pref in prefixes) and lower.endswith(
                    (".otf", ".ttf", ".ttc")
                ):
                    matched.append(Path(dirpath) / fname)
    return matched


def default_fetch_font_bytes(url: str, timeout_sec: float, max_bytes: int) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "monozukuri-next-setup/0.1"})
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        chunks: List[bytes] = []
        total = 0
        while True:
            block = resp.read(65536)
            if not block:
                break
            total += len(block)
            if total > max_bytes:
                raise ValueError(f"downloaded font exceeds max size ({max_bytes} bytes)")
            chunks.append(block)
    return b"".join(chunks)


def resolve_cjk_font(
    paths: EnvPaths,
    platform_info: PlatformInfo,
    skip_download: bool = False,
    home_dir: Optional[Path] = None,
    font_candidates_override: Optional[Sequence[Path]] = None,
    fetcher_fn: FontFetcherFn = default_fetch_font_bytes,
) -> Tuple[bool, Optional[str]]:
    cached_font = paths.fonts_dir / NOTO_CJK_FILENAME
    if cached_font.is_file() and cached_font.stat().st_size > 0:
        return True, str(cached_font)

    effective_home = Path.home() if home_dir is None else home_dir
    candidates = (
        list(font_candidates_override)
        if font_candidates_override is not None
        else _system_cjk_font_candidates(platform_info, effective_home)
    )
    for cand in candidates:
        if cand.is_file() and cand.stat().st_size > 0:
            return True, str(cand)

    if skip_download:
        return False, None

    paths.fonts_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".font.",
        suffix=".tmp",
        dir=str(paths.fonts_dir),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        data = fetcher_fn(NOTO_CJK_URL, FONT_DOWNLOAD_TIMEOUT_SEC, NOTO_CJK_MAX_BYTES)
        digest = hashlib.sha256(data).hexdigest()
        if digest != NOTO_CJK_SHA256:
            raise ValueError(
                f"CJK font SHA-256 mismatch: expected {NOTO_CJK_SHA256}, got {digest}"
            )
        tmp_path.write_bytes(data)
        os.replace(str(tmp_path), str(cached_font))
        return True, str(cached_font)
    except (OSError, ValueError, http.client.HTTPException):
        return False, None
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


def _build_fast_probe_code() -> str:
    mods_json = json.dumps(list(REQUIRED_IMPORT_MODULES))
    return (
        "import importlib, json, platform, sys\n"
        f"mods = {mods_json}\n"
        "missing = []\n"
        "b_ver = ''\n"
        "for name in mods:\n"
        "    try:\n"
        "        m = importlib.import_module(name)\n"
        "        if name == 'build123d':\n"
        "            b_ver = getattr(m, '__version__', '')\n"
        "    except Exception as exc:\n"
        "        missing.append(f'{name}: {exc}')\n"
        "print(json.dumps({\n"
        "    'major': sys.version_info[0],\n"
        "    'minor': sys.version_info[1],\n"
        "    'version': f'{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}',\n"
        "    'machine': platform.machine().strip().lower(),\n"
        "    'build123d_version': b_ver,\n"
        "    'missing': missing,\n"
        "}))\n"
    )


def check_environment(
    paths: EnvPaths,
    platform_info: Optional[PlatformInfo] = None,
    deep: bool = False,
    allow_swiftshader: bool = False,
    runner: CommandRunner = default_run_command,
) -> CheckReport:
    pinfo = PlatformInfo.current() if platform_info is None else platform_info
    issues: List[str] = []
    lines: List[str] = []

    issues.extend(verify_bundled_assets(paths))
    if issues:
        lines.extend(issues)
        lines.append("Run: python3 scripts/setup_env.py")
        return CheckReport(
            ok=False,
            exit_code=EXIT_ERROR,
            python_posix="",
            fallback_mode="",
            lines=tuple(lines),
            issues=tuple(issues),
            env_record=None,
        )

    req_sha = compute_requirements_sha256(paths.requirements_path)

    if not paths.venv_python.is_file():
        issues.append(f"MISSING: virtual environment python {paths.venv_python}")

    for sub in LIBRARY_SUBDIRS:
        sub_dir = paths.library_dir / sub
        if not sub_dir.is_dir():
            issues.append(f"MISSING: library subdirectory {sub_dir}")

    record: Optional[Dict[str, object]] = None
    if not paths.env_json_path.is_file():
        issues.append(f"MISSING: environment record {paths.env_json_path}")
    else:
        try:
            loaded = json.loads(paths.env_json_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            issues.append(f"BROKEN: invalid JSON in {paths.env_json_path}: {exc}")
        else:
            schema_errs = validate_env_record(loaded, is_windows_arm64=pinfo.is_windows_arm64)
            if schema_errs:
                for err in schema_errs:
                    issues.append(f"BROKEN: env.json {err}")
            elif isinstance(loaded, dict):
                record = loaded

    if record is not None:
        expected_pairs = (
            ("python", str(paths.venv_python)),
            ("python_posix", paths.venv_python_posix),
            ("venv_dir", str(paths.venv_dir)),
            ("library_dir", str(paths.library_dir)),
            ("browsers_dir", str(paths.browsers_dir)),
            ("threejs_dir", str(paths.threejs_dir)),
        )
        for key, expected_val in expected_pairs:
            if record.get(key) != expected_val:
                issues.append(
                    f"STALE: env.json '{key}'={record.get(key)!r} != current {expected_val!r}"
                )
        if record.get("requirements_sha256") != req_sha:
            issues.append(
                "STALE: env.json 'requirements_sha256' does not match requirements-venv.txt"
            )
        cjk_path = record.get("cjk_font_path")
        if isinstance(cjk_path, str) and not Path(cjk_path).is_file():
            issues.append(f"MISSING: recorded cjk_font_path no longer exists: {cjk_path}")

    if issues:
        lines.extend(issues)
        lines.append("Run: python3 scripts/setup_env.py")
        return CheckReport(
            ok=False,
            exit_code=EXIT_ERROR,
            python_posix="",
            fallback_mode="",
            lines=tuple(lines),
            issues=tuple(issues),
            env_record=record,
        )

    assert record is not None
    probe_env = {
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "PLAYWRIGHT_BROWSERS_PATH": str(paths.browsers_dir),
    }
    probe_res = runner(
        [str(paths.venv_python), "-c", _build_fast_probe_code()],
        probe_env,
        None,
        PROBE_TIMEOUT_SEC,
    )
    if probe_res.returncode != 0:
        issues.append(
            f"BROKEN: venv probe exited with {probe_res.returncode}: {probe_res.stderr.strip()}"
        )
    else:
        try:
            probe_data = json.loads(probe_res.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError) as exc:
            issues.append(f"BROKEN: invalid probe output: {exc}")
        else:
            if (probe_data.get("major"), probe_data.get("minor")) != (3, 13):
                issues.append(
                    f"BROKEN: venv Python must be 3.13, got {probe_data.get('version')!r}"
                )
            live_arch = str(probe_data.get("machine", "")).lower()
            if pinfo.is_windows_arm64 and live_arch not in X64_VENV_ARCHES:
                issues.append(
                    f"BROKEN: Windows ARM64 requires x86_64 venv Python, got {live_arch!r}"
                )
            missing_mods = probe_data.get("missing") or []
            for m_err in missing_mods:
                issues.append(f"MISSING: module import failed ({m_err})")
            live_b_ver = str(probe_data.get("build123d_version", ""))
            if not missing_mods and live_b_ver != record.get("build123d_version"):
                issues.append(
                    f"STALE: live build123d {live_b_ver!r} != recorded {record.get('build123d_version')!r}"
                )

    if not issues and deep:
        with tempfile.TemporaryDirectory(prefix="mnx_check_deep_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            out_json = tmp_dir / "smoke_result.json"
            worker_cmd: List[str] = [
                str(paths.venv_python),
                str(paths.smoke_worker_path),
                "--threejs-dir",
                str(paths.threejs_dir),
                "--out-json",
                str(out_json),
            ]
            if record.get("chromium_ok") is False and not allow_swiftshader:
                worker_cmd.append("--skip-chromium")
            if allow_swiftshader:
                worker_cmd.append("--allow-swiftshader")
            deep_res = runner(worker_cmd, probe_env, tmp_dir, 120.0)
            if deep_res.returncode != 0 or not out_json.is_file():
                issues.append(
                    f"BROKEN: deep smoke verification failed (rc={deep_res.returncode}): "
                    f"{deep_res.stderr.strip() or deep_res.stdout.strip()}"
                )
            else:
                try:
                    smoke_payload = json.loads(out_json.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    issues.append(f"BROKEN: deep smoke JSON parse error: {exc}")
                else:
                    if not isinstance(smoke_payload, dict) or smoke_payload.get("smoke_ok") is not True:
                        issues.append(f"BROKEN: deep smoke reported failure: {smoke_payload}")
                    elif record.get("chromium_ok") is True and smoke_payload.get("chromium_ok") is not True:
                        issues.append(
                            f"BROKEN: deep smoke Chromium check failed: {smoke_payload.get('chromium_reason')}"
                        )

    if issues:
        lines.extend(issues)
        lines.append("Run: python3 scripts/setup_env.py")
        return CheckReport(
            ok=False,
            exit_code=EXIT_ERROR,
            python_posix="",
            fallback_mode="",
            lines=tuple(lines),
            issues=tuple(issues),
            env_record=record,
        )

    fallback_mode = str(record["fallback_mode"])
    py_posix = str(record["python_posix"])
    lines.append(
        f"OK: venv Python {record['python_version']} ({record['venv_arch']}) "
        f"build123d={record['build123d_version']} ocp={record['ocp_version']}"
    )
    lines.append(f"OK: library {paths.library_dir}")
    if record["chromium_ok"] is True:
        lines.append("OK: rendering headless Chromium ready (fallback_mode=none)")
    else:
        lines.append(
            f"OK: rendering degraded ({fallback_mode}: {record.get('chromium_reason')})"
        )
    if record["cjk_font_ok"] is True:
        lines.append(f"OK: cjk_font {record['cjk_font_path']}")
    else:
        lines.append("WARN: cjk_font unavailable (ASCII numeric annotations remain active)")
    lines.append(py_posix)
    return CheckReport(
        ok=True,
        exit_code=EXIT_OK,
        python_posix=py_posix,
        fallback_mode=fallback_mode,
        lines=tuple(lines),
        issues=(),
        env_record=record,
    )


def _probe_existing_python313(
    py_path: Path,
    platform_info: PlatformInfo,
    runner: CommandRunner,
) -> Tuple[bool, str]:
    if not py_path.is_file():
        return False, f"specified --python313 interpreter does not exist: {py_path}"
    probe_cmd = [
        str(py_path),
        "-c",
        "import json, platform, sys; print(json.dumps({'ver': list(sys.version_info[:3]), 'arch': platform.machine().strip().lower()}))",
    ]
    res = runner(probe_cmd, {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}, None, PROBE_TIMEOUT_SEC)
    if res.returncode != 0:
        return False, f"failed to execute --python313 {py_path}: {res.stderr.strip()}"
    try:
        info = json.loads(res.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        return False, f"invalid probe output from --python313 {py_path}: {exc}"
    ver = info.get("ver")
    arch = str(info.get("arch", "")).lower()
    if not isinstance(ver, list) or len(ver) < 2 or (ver[0], ver[1]) != (3, 13):
        return False, f"--python313 must be Python 3.13.x, got {ver!r}"
    if platform_info.is_windows_arm64 and arch not in X64_VENV_ARCHES:
        return (
            False,
            f"Windows ARM64 requires an x86_64 Python 3.13 interpreter for cadquery-ocp-novtk, got {arch!r}",
        )
    return True, arch


def _venv_matches_target(
    paths: EnvPaths,
    platform_info: PlatformInfo,
    runner: CommandRunner,
) -> bool:
    if not paths.venv_python.is_file():
        return False
    ok, _ = _probe_existing_python313(paths.venv_python, platform_info, runner)
    return ok


def _install_uv(
    platform_info: PlatformInfo,
    home_dir: Path,
    runner: CommandRunner,
) -> Tuple[bool, str]:
    install_env = {"UV_NO_MODIFY_PATH": "1"}
    if platform_info.is_windows:
        cmd = [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "ByPass",
            "-Command",
            f"irm {UV_INSTALL_PS1_URL} | iex",
        ]
    else:
        # 理由: 「curl | sh」では curl の失敗が sh の終了コード 0 に隠れるため、一時ファイルに取得してから実行する
        cmd = [
            "sh",
            "-c",
            f'tmp="$(mktemp)" && curl -LsSf {UV_INSTALL_SH_URL} -o "$tmp" && sh "$tmp"; rc=$?; rm -f "$tmp"; exit $rc',
        ]
    res = runner(cmd, install_env, home_dir, 180.0)
    if res.returncode != 0:
        return False, f"uv installer failed (rc={res.returncode}): {res.stderr.strip() or res.stdout.strip()}"
    return True, res.stderr.strip() or res.stdout.strip()


def provision_environment(
    paths: EnvPaths,
    platform_info: Optional[PlatformInfo] = None,
    install_uv: bool = False,
    python313_path: Optional[Path] = None,
    lock_timeout_sec: float = DEFAULT_LOCK_TIMEOUT_SEC,
    skip_chromium: bool = False,
    allow_swiftshader: bool = False,
    skip_font_download: bool = False,
    skip_disk_check: bool = False,
    home_dir: Optional[Path] = None,
    runner: CommandRunner = default_run_command,
    disk_free_fn: DiskFreeFn = default_disk_free_bytes,
    dev_id_fn: DevIdFn = default_device_id,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    font_candidates_override: Optional[Sequence[Path]] = None,
    font_fetcher_fn: FontFetcherFn = default_fetch_font_bytes,
) -> SetupReport:
    pinfo = PlatformInfo.current() if platform_info is None else platform_info
    effective_home = Path.home() if home_dir is None else home_dir
    lines: List[str] = []

    asset_issues = verify_bundled_assets(paths)
    if asset_issues:
        return SetupReport(
            ok=False,
            exit_code=EXIT_ERROR,
            python_posix="",
            fallback_mode="",
            lines=tuple(asset_issues),
            error="; ".join(asset_issues),
        )

    req_sha = compute_requirements_sha256(paths.requirements_path)

    if not skip_disk_check:
        disk_err = check_disk_space(paths, disk_free_fn=disk_free_fn, dev_id_fn=dev_id_fn)
        if disk_err is not None:
            return SetupReport(
                ok=False,
                exit_code=EXIT_ERROR,
                python_posix="",
                fallback_mode="",
                lines=(f"ERROR: {disk_err}",),
                error=disk_err,
            )

    paths.mnx_home.mkdir(parents=True, exist_ok=True)
    paths.cache_dir.mkdir(parents=True, exist_ok=True)

    try:
        lock_ctx = SetupFileLock(
            lock_path=paths.lock_path,
            lock_info_path=paths.lock_info_path,
            timeout_sec=lock_timeout_sec,
        )
    except ValueError as exc:
        return SetupReport(
            ok=False,
            exit_code=EXIT_ERROR,
            python_posix="",
            fallback_mode="",
            lines=(f"ERROR: {exc}",),
            error=str(exc),
        )

    try:
        with lock_ctx:
            ensure_library_skeleton(paths.library_dir)
            lines.append(f"OK: library skeleton initialized at {paths.library_dir}")

            if python313_path is not None:
                ok_py, detail = _probe_existing_python313(python313_path, pinfo, runner)
                if not ok_py:
                    invalidate_env_json(paths.env_json_path)
                    return SetupReport(
                        ok=False,
                        exit_code=EXIT_ERROR,
                        python_posix="",
                        fallback_mode="",
                        lines=(f"ERROR: {detail}",),
                        error=detail,
                    )
                invalidate_env_json(paths.env_json_path)
                venv_res = runner(
                    [str(python313_path), "-m", "venv", "--clear", str(paths.venv_dir)],
                    {"PYTHONUTF8": "1"},
                    None,
                    180.0,
                )
                if venv_res.returncode != 0:
                    err = f"venv creation failed: {venv_res.stderr.strip() or venv_res.stdout.strip()}"
                    return SetupReport(
                        ok=False,
                        exit_code=EXIT_ERROR,
                        python_posix="",
                        fallback_mode="",
                        lines=(f"ERROR: {err}",),
                        error=err,
                    )
                pip_up = runner(
                    [str(paths.venv_python), "-m", "pip", "install", "--upgrade", "pip"],
                    {"PYTHONUTF8": "1"},
                    None,
                    300.0,
                )
                if pip_up.returncode != 0:
                    err = f"pip upgrade failed: {pip_up.stderr.strip() or pip_up.stdout.strip()}"
                    return SetupReport(
                        ok=False,
                        exit_code=EXIT_ERROR,
                        python_posix="",
                        fallback_mode="",
                        lines=(f"ERROR: {err}",),
                        error=err,
                    )
                pip_res = runner(
                    [
                        str(paths.venv_python),
                        "-m",
                        "pip",
                        "install",
                        "--compile",
                        "-r",
                        str(paths.requirements_path),
                    ],
                    {"PYTHONUTF8": "1"},
                    None,
                    900.0,
                )
                if pip_res.returncode != 0:
                    err = f"package installation failed: {pip_res.stderr.strip() or pip_res.stdout.strip()}"
                    return SetupReport(
                        ok=False,
                        exit_code=EXIT_ERROR,
                        python_posix="",
                        fallback_mode="",
                        lines=(f"ERROR: {err}",),
                        error=err,
                    )
            else:
                uv_bin = discover_uv_binary(paths, pinfo, home_dir=effective_home, which_fn=which_fn)
                if uv_bin is None:
                    if not install_uv:
                        msg = (
                            "uv was not found. Confirm with the user and re-run with --install-uv, "
                            "or pass --python313 <path-to-python3.13>."
                        )
                        return SetupReport(
                            ok=False,
                            exit_code=EXIT_UV_CONFIRM_REQUIRED,
                            python_posix="",
                            fallback_mode="",
                            lines=(f"UV_MISSING: {msg}",),
                            error=msg,
                        )
                    ok_uv, uv_detail = _install_uv(pinfo, effective_home, runner)
                    if not ok_uv:
                        invalidate_env_json(paths.env_json_path)
                        return SetupReport(
                            ok=False,
                            exit_code=EXIT_ERROR,
                            python_posix="",
                            fallback_mode="",
                            lines=(f"ERROR: {uv_detail}",),
                            error=uv_detail,
                        )
                    uv_bin = discover_uv_binary(paths, pinfo, home_dir=effective_home, which_fn=which_fn)
                    if uv_bin is None:
                        invalidate_env_json(paths.env_json_path)
                        err = "uv installer exited 0 but the uv binary was still not found"
                        if uv_detail:
                            err = f"{err}: {uv_detail[-400:]}"
                        return SetupReport(
                            ok=False,
                            exit_code=EXIT_ERROR,
                            python_posix="",
                            fallback_mode="",
                            lines=(f"ERROR: {err}",),
                            error=err,
                        )

                paths.uv_python_dir.mkdir(parents=True, exist_ok=True)
                paths.uv_cache_dir.mkdir(parents=True, exist_ok=True)
                uv_env = {
                    "UV_PYTHON_INSTALL_DIR": str(paths.uv_python_dir),
                    "UV_CACHE_DIR": str(paths.uv_cache_dir),
                    "UV_NO_CONFIG": "1",
                    "PYTHONUTF8": "1",
                }
                invalidate_env_json(paths.env_json_path)
                if not _venv_matches_target(paths, pinfo, runner):
                    py_spec = select_uv_python_spec(pinfo)
                    venv_cmd = [
                        str(uv_bin),
                        "venv",
                        "--clear",
                        "--python",
                        py_spec,
                        str(paths.venv_dir),
                    ]
                    venv_res = runner(venv_cmd, uv_env, None, 300.0)
                    if venv_res.returncode != 0:
                        err = f"uv venv failed: {venv_res.stderr.strip() or venv_res.stdout.strip()}"
                        return SetupReport(
                            ok=False,
                            exit_code=EXIT_ERROR,
                            python_posix="",
                            fallback_mode="",
                            lines=(f"ERROR: {err}",),
                            error=err,
                        )

                install_cmd = [
                    str(uv_bin),
                    "pip",
                    "install",
                    "--python",
                    str(paths.venv_python),
                    "--compile-bytecode",
                    "-r",
                    str(paths.requirements_path),
                ]
                inst_res = runner(install_cmd, uv_env, None, 900.0)
                if inst_res.returncode != 0:
                    err = f"uv pip install failed: {inst_res.stderr.strip() or inst_res.stdout.strip()}"
                    return SetupReport(
                        ok=False,
                        exit_code=EXIT_ERROR,
                        python_posix="",
                        fallback_mode="",
                        lines=(f"ERROR: {err}",),
                        error=err,
                    )

            lines.append(f"OK: packages provisioned in {paths.venv_dir}")

            paths.browsers_dir.mkdir(parents=True, exist_ok=True)
            playwright_install_err: Optional[str] = None
            if not skip_chromium:
                pw_env = {
                    "PLAYWRIGHT_BROWSERS_PATH": str(paths.browsers_dir),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONUTF8": "1",
                }
                pw_res = runner(
                    [str(paths.venv_python), "-m", "playwright", "install", "chromium"],
                    pw_env,
                    None,
                    600.0,
                )
                if pw_res.returncode != 0:
                    playwright_install_err = (
                        pw_res.stderr.strip() or pw_res.stdout.strip() or f"playwright install rc={pw_res.returncode}"
                    )

            cjk_ok, cjk_path = resolve_cjk_font(
                paths,
                pinfo,
                skip_download=skip_font_download,
                home_dir=effective_home,
                font_candidates_override=font_candidates_override,
                fetcher_fn=font_fetcher_fn,
            )

            with tempfile.TemporaryDirectory(prefix="mnx_setup_smoke_") as tmp_dir_str:
                tmp_dir = Path(tmp_dir_str)
                out_json = tmp_dir / "smoke_result.json"
                smoke_cmd: List[str] = [
                    str(paths.venv_python),
                    str(paths.smoke_worker_path),
                    "--threejs-dir",
                    str(paths.threejs_dir),
                    "--out-json",
                    str(out_json),
                ]
                if skip_chromium or playwright_install_err is not None:
                    smoke_cmd.append("--skip-chromium")
                if allow_swiftshader:
                    smoke_cmd.append("--allow-swiftshader")

                smoke_env = {
                    "PLAYWRIGHT_BROWSERS_PATH": str(paths.browsers_dir),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONUTF8": "1",
                }
                smoke_res = runner(smoke_cmd, smoke_env, tmp_dir, 180.0)
                if smoke_res.returncode != 0 or not out_json.is_file():
                    err = (
                        f"smoke verification failed (rc={smoke_res.returncode}): "
                        f"{smoke_res.stderr.strip() or smoke_res.stdout.strip()}"
                    )
                    return SetupReport(
                        ok=False,
                        exit_code=EXIT_ERROR,
                        python_posix="",
                        fallback_mode="",
                        lines=(f"ERROR: {err}",),
                        error=err,
                    )
                try:
                    smoke_data = json.loads(out_json.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    err = f"invalid smoke JSON output: {exc}"
                    return SetupReport(
                        ok=False,
                        exit_code=EXIT_ERROR,
                        python_posix="",
                        fallback_mode="",
                        lines=(f"ERROR: {err}",),
                        error=err,
                    )

            if not isinstance(smoke_data, dict) or smoke_data.get("smoke_ok") is not True:
                err = f"B-rep / unit / manifold3d smoke test failed: {smoke_data}"
                return SetupReport(
                    ok=False,
                    exit_code=EXIT_ERROR,
                    python_posix="",
                    fallback_mode="",
                    lines=(f"ERROR: {err}",),
                    error=err,
                )

            chromium_ok = bool(smoke_data.get("chromium_ok") is True)
            if skip_chromium:
                chromium_ok = False
                chromium_reason: Optional[str] = "skipped via --skip-chromium"
            elif playwright_install_err is not None:
                chromium_ok = False
                chromium_reason = f"playwright install failed: {playwright_install_err[:240]}"
            elif chromium_ok:
                chromium_reason = None
            else:
                raw_reason = str(smoke_data.get("chromium_reason") or "headless Chromium WebGL unavailable")
                chromium_reason = raw_reason[:240]

            fallback_mode = "none" if chromium_ok else "M2_2d_orthographic"
            venv_arch = str(smoke_data.get("venv_arch", "")).strip().lower()
            pkg_versions = smoke_data.get("package_versions")
            if not isinstance(pkg_versions, dict):
                pkg_versions = {}

            record: Dict[str, object] = {
                "schema_version": SCHEMA_VERSION,
                "python": str(paths.venv_python),
                "python_posix": paths.venv_python_posix,
                "python_version": str(smoke_data.get("python_version", "")),
                "venv_dir": str(paths.venv_dir),
                "venv_arch": venv_arch,
                "host_platform": pinfo.sys_platform.lower(),
                "host_machine": pinfo.machine.strip().lower() or "unknown",
                "ocp_version": str(smoke_data.get("ocp_version", "")),
                "build123d_version": str(pkg_versions.get("build123d", "")),
                "requirements_sha256": req_sha,
                "package_versions": pkg_versions,
                "browsers_dir": str(paths.browsers_dir),
                "chromium_ok": chromium_ok,
                "swiftshader_enabled": bool(allow_swiftshader and not skip_chromium and playwright_install_err is None),
                "fallback_mode": fallback_mode,
                "chromium_reason": chromium_reason,
                "cjk_font_ok": cjk_ok,
                "cjk_font_path": cjk_path,
                "threejs_dir": str(paths.threejs_dir),
                "library_dir": str(paths.library_dir),
                "smoke_ok": True,
                "verified_at": utc_now_iso(),
            }

            validation_errs = validate_env_record(record, is_windows_arm64=pinfo.is_windows_arm64)
            if validation_errs:
                err = f"constructed env.json failed boundary validation: {validation_errs}"
                return SetupReport(
                    ok=False,
                    exit_code=EXIT_ERROR,
                    python_posix="",
                    fallback_mode="",
                    lines=(f"ERROR: {err}",),
                    error=err,
                )

            atomic_write_json(paths.env_json_path, record)
            lines.append(f"OK: smoke test passed and recorded at {paths.env_json_path}")
            if chromium_ok:
                lines.append("OK: headless Chromium GLB rendering verified")
            else:
                lines.append(f"OK: fallback_mode={fallback_mode} ({chromium_reason})")
            lines.append(paths.venv_python_posix)

            return SetupReport(
                ok=True,
                exit_code=EXIT_OK,
                python_posix=paths.venv_python_posix,
                fallback_mode=fallback_mode,
                lines=tuple(lines),
                error=None,
                env_record=record,
            )
    except LockTimeoutError as exc:
        return SetupReport(
            ok=False,
            exit_code=EXIT_LOCK_TIMEOUT,
            python_posix="",
            fallback_mode="",
            lines=(f"LOCK_TIMEOUT: {exc}",),
            error=str(exc),
        )
