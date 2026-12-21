#!/usr/bin/env python3
from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import math
import multiprocessing
import os
import shutil
import struct
import sys
import tempfile
import time
import unittest
import zlib
from unittest import mock
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugins" / "monozukuri-next"
PLUGIN_PYTHON_DIR = PLUGIN_ROOT / "python"
SETUP_SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "monozukuri-next-setup" / "scripts"
TESTS_DIR = REPO_ROOT / "tests"

# 理由: 単体テストからmnx_core・CLIスクリプト・既存ゲート検査関数を直接検証するため
for _p in (PLUGIN_PYTHON_DIR, SETUP_SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import _smoke_worker as smoke_worker
import check_env as check_env_cli
import setup_env as setup_env_cli
import test_manifests as repo_gate
from mnx_core import env_setup


def _make_png(
    width: int,
    height: int,
    fg_fraction: float,
    fg_rgb: Tuple[int, int, int] = (29, 78, 216),
    bg_rgb: Tuple[int, int, int] = (248, 250, 252),
    filter_mode: int = 0,
) -> bytes:
    total = width * height
    fg_target = int(round(total * fg_fraction))
    pixels: List[Tuple[int, int, int]] = []
    for idx in range(total):
        pixels.append(fg_rgb if idx < fg_target else bg_rgb)

    bpp = 3
    stride = width * bpp
    raw_rows = bytearray()
    prev = bytearray(stride)
    for y in range(height):
        row = bytearray(stride)
        for x in range(width):
            r, g, b = pixels[y * width + x]
            row[x * 3 : x * 3 + 3] = bytes((r, g, b))
        raw_rows.append(filter_mode)
        if filter_mode == 0:
            raw_rows.extend(row)
        elif filter_mode == 1:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                raw_rows.append((row[i] - a) & 0xFF)
        elif filter_mode == 2:
            for i in range(stride):
                raw_rows.append((row[i] - prev[i]) & 0xFF)
        elif filter_mode == 3:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                raw_rows.append((row[i] - ((a + b) >> 1)) & 0xFF)
        elif filter_mode == 4:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                pr = smoke_worker._paeth_predictor(a, b, c)
                raw_rows.append((row[i] - pr) & 0xFF)
        prev = row

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _sample_pkg_versions() -> Dict[str, str]:
    return {
        "build123d": "0.13.0",
        "ezdxf": "1.4.5",
        "lxml": "6.2.0",
        "manifold3d": "3.5.5",
        "networkx": "3.7",
        "numpy": "2.5.5",
        "playwright": "1.65.2",
        "pypdf": "7.2.0",
        "scipy": "1.18.1",
        "shapely": "2.2.0",
        "trimesh": "5.2.2",
    }


def _lock_holder_entry(lock_str: str, info_str: str, ready_file: str, release_file: str) -> None:
    lock_p = Path(lock_str)
    info_p = Path(info_str)
    with env_setup.SetupFileLock(lock_p, info_p, timeout_sec=5.0, pid=42424):
        Path(ready_file).write_text("ready\n", encoding="utf-8")
        deadline = time.monotonic() + 5.0
        while not Path(release_file).exists() and time.monotonic() < deadline:
            time.sleep(0.02)


class TestSetupEnvConditionMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mnx_test_setup_")
        self.base = Path(self._tmp.name)
        self.fake_home = self.base / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        (self.fake_home / ".monozukuri").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_paths(
        self,
        env: Optional[Mapping[str, str]] = None,
        pinfo: Optional[env_setup.PlatformInfo] = None,
        plugin_root: Optional[Path] = None,
    ) -> env_setup.EnvPaths:
        return env_setup.resolve_env_paths(
            env={} if env is None else env,
            home_dir=self.fake_home,
            plugin_root=PLUGIN_ROOT if plugin_root is None else plugin_root,
            platform_info=env_setup.PlatformInfo("darwin", "arm64") if pinfo is None else pinfo,
        )

    def _seed_healthy_state(
        self,
        paths: env_setup.EnvPaths,
        chromium_ok: bool = True,
        venv_arch: str = "arm64",
        cjk_font_ok: bool = True,
    ) -> Dict[str, object]:
        paths.venv_python.parent.mkdir(parents=True, exist_ok=True)
        paths.venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(str(paths.venv_python), 0o755)
        env_setup.ensure_library_skeleton(paths.library_dir)
        paths.browsers_dir.mkdir(parents=True, exist_ok=True)

        font_path: Optional[str] = None
        if cjk_font_ok:
            paths.fonts_dir.mkdir(parents=True, exist_ok=True)
            f_file = paths.fonts_dir / env_setup.NOTO_CJK_FILENAME
            f_file.write_bytes(b"OTTO-dummy-font")
            font_path = str(f_file)

        req_sha = env_setup.compute_requirements_sha256(paths.requirements_path)
        pkgs = _sample_pkg_versions()
        record: Dict[str, object] = {
            "schema_version": 1,
            "python": str(paths.venv_python),
            "python_posix": paths.venv_python_posix,
            "python_version": "3.13.9",
            "venv_dir": str(paths.venv_dir),
            "venv_arch": venv_arch,
            "host_platform": "darwin",
            "host_machine": "arm64",
            "ocp_version": "8.0.1.1.0",
            "build123d_version": pkgs["build123d"],
            "requirements_sha256": req_sha,
            "package_versions": pkgs,
            "browsers_dir": str(paths.browsers_dir),
            "chromium_ok": chromium_ok,
            "swiftshader_enabled": False,
            "fallback_mode": "none" if chromium_ok else "M2_2d_orthographic",
            "chromium_reason": None if chromium_ok else "libnss3.so missing in container",
            "cjk_font_ok": cjk_font_ok,
            "cjk_font_path": font_path,
            "threejs_dir": str(paths.threejs_dir),
            "library_dir": str(paths.library_dir),
            "smoke_ok": True,
            "verified_at": "2026-11-28T18:00:00Z",
        }
        env_setup.atomic_write_json(paths.env_json_path, record)
        return record

    def _healthy_probe_runner(
        self,
        recorded_envs: Optional[List[Mapping[str, str]]] = None,
        machine: str = "arm64",
        missing: Optional[List[str]] = None,
        major_minor: Tuple[int, int] = (3, 13),
    ) -> env_setup.CommandRunner:
        def _runner(
            cmd: Sequence[str],
            env: Optional[Mapping[str, str]],
            cwd: Optional[Path],
            timeout_sec: float,
        ) -> env_setup.CmdResult:
            if recorded_envs is not None and env is not None:
                recorded_envs.append(dict(env))
            if "--out-json" in cmd:
                idx = list(cmd).index("--out-json")
                out_p = Path(cmd[idx + 1])
                out_p.write_text(
                    json.dumps(
                        {
                            "smoke_ok": True,
                            "python_version": "3.13.9",
                            "venv_arch": machine,
                            "ocp_version": "8.0.1.1.0",
                            "package_versions": _sample_pkg_versions(),
                            "chromium_ok": "--skip-chromium" not in cmd,
                            "chromium_reason": "skipped" if "--skip-chromium" in cmd else None,
                        }
                    ),
                    encoding="utf-8",
                )
                return env_setup.CmdResult(0, "", "")
            payload = {
                "major": major_minor[0],
                "minor": major_minor[1],
                "version": f"{major_minor[0]}.{major_minor[1]}.9",
                "machine": machine,
                "build123d_version": "0.13.0",
                "missing": [] if missing is None else missing,
            }
            return env_setup.CmdResult(0, json.dumps(payload) + "\n", "")

        return _runner

    def test_tc01_path_boundary_validation(self) -> None:
        default_paths = self._make_paths()
        self.assertEqual(
            default_paths.mnx_home,
            Path(os.path.realpath(str(self.fake_home / ".monozukuri-next"))),
        )
        self.assertEqual(
            default_paths.cache_dir,
            Path(os.path.realpath(str(self.fake_home / ".cache" / "monozukuri-next"))),
        )

        sym_legacy = self.base / "sym_to_legacy"
        sym_legacy.symlink_to(self.fake_home / ".monozukuri")

        bad_inputs = [
            {"MNX_HOME": "~/.monozukuri"},
            {"MNX_HOME": "~/.Monozukuri"},
            {"MNX_HOME": "~/.monozukuri/shelf"},
            {"MNX_HOME": str(sym_legacy)},
            {"MNX_HOME": "relative/path"},
            {"MNX_HOME": "/"},
            {"MNX_CACHE_DIR": "~/.monozukuri/cache"},
            {"MNX_CACHE_DIR": "rel_cache"},
            {"MNX_CACHE_DIR": "/"},
        ]
        for bad_env in bad_inputs:
            with self.subTest(bad_env=bad_env):
                with self.assertRaises(env_setup.EnvBoundaryError):
                    self._make_paths(env=bad_env)

        old_home = os.environ.get("MNX_HOME")
        os.environ["MNX_HOME"] = "relative/forbidden"
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = check_env_cli.main([])
            self.assertEqual(rc, env_setup.EXIT_ERROR)
        finally:
            if old_home is None:
                os.environ.pop("MNX_HOME", None)
            else:
                os.environ["MNX_HOME"] = old_home

    def test_tc02_check_env_healthy_and_zero_mutation(self) -> None:
        paths = self._make_paths()
        self._seed_healthy_state(paths, chromium_ok=True)
        before_mtime = paths.env_json_path.stat().st_mtime_ns
        recorded_envs: List[Mapping[str, str]] = []

        report = env_setup.check_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("darwin", "arm64"),
            runner=self._healthy_probe_runner(recorded_envs=recorded_envs),
        )
        self.assertTrue(report.ok)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.lines[-1], paths.venv_python_posix)
        self.assertEqual(recorded_envs[0].get("PYTHONDONTWRITEBYTECODE"), "1")
        self.assertEqual(paths.env_json_path.stat().st_mtime_ns, before_mtime)
        self.assertFalse(paths.lock_path.exists())

    def test_tc03_check_env_m2_degraded_mode_returns_zero(self) -> None:
        paths = self._make_paths()
        self._seed_healthy_state(paths, chromium_ok=False)
        report = env_setup.check_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("linux", "x86_64"),
            runner=self._healthy_probe_runner(machine="x86_64"),
        )
        self.assertTrue(report.ok)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.fallback_mode, "M2_2d_orthographic")
        self.assertTrue(any("M2_2d_orthographic" in ln for ln in report.lines))
        self.assertEqual(report.lines[-1], paths.venv_python_posix)

    def test_tc04_check_env_deep_mode_leaves_mnx_home_untouched(self) -> None:
        paths = self._make_paths()
        self._seed_healthy_state(paths, chromium_ok=True)
        snap_before = sorted(str(p) for p in paths.mnx_home.rglob("*"))
        cache_mtime = paths.env_json_path.stat().st_mtime_ns

        report = env_setup.check_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("darwin", "arm64"),
            deep=True,
            runner=self._healthy_probe_runner(),
        )
        self.assertTrue(report.ok)
        self.assertEqual(report.exit_code, 0)
        snap_after = sorted(str(p) for p in paths.mnx_home.rglob("*"))
        self.assertEqual(snap_before, snap_after)
        self.assertEqual(paths.env_json_path.stat().st_mtime_ns, cache_mtime)

        def _broken_chromium_deep_runner(
            cmd: Sequence[str],
            env: Optional[Mapping[str, str]],
            cwd: Optional[Path],
            timeout_sec: float,
        ) -> env_setup.CmdResult:
            if "--out-json" in cmd:
                out_p = Path(cmd[list(cmd).index("--out-json") + 1])
                out_p.write_text(
                    json.dumps(
                        {
                            "smoke_ok": True,
                            "python_version": "3.13.9",
                            "venv_arch": "arm64",
                            "ocp_version": "8.0.1.1.0",
                            "package_versions": _sample_pkg_versions(),
                            "chromium_ok": False,
                            "chromium_reason": "WebGL crashed",
                        }
                    ),
                    encoding="utf-8",
                )
                return env_setup.CmdResult(0, "", "")
            return self._healthy_probe_runner()(cmd, env, cwd, timeout_sec)

        rep_bad_chrom = env_setup.check_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("darwin", "arm64"),
            deep=True,
            runner=_broken_chromium_deep_runner,
        )
        self.assertEqual(rep_bad_chrom.exit_code, 1)
        self.assertTrue(any("Chromium" in i for i in rep_bad_chrom.issues))

    def test_tc05_check_env_missing_or_broken_stays_readonly(self) -> None:
        fresh_paths = self._make_paths(env={"MNX_HOME": str(self.base / "unbuilt")})
        rep_unbuilt = env_setup.check_environment(
            paths=fresh_paths,
            platform_info=env_setup.PlatformInfo("darwin", "arm64"),
            runner=self._healthy_probe_runner(),
        )
        self.assertFalse(rep_unbuilt.ok)
        self.assertEqual(rep_unbuilt.exit_code, 1)
        self.assertFalse(fresh_paths.mnx_home.exists())

        paths = self._make_paths()
        self._seed_healthy_state(paths)
        rep_mod = env_setup.check_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("darwin", "arm64"),
            runner=self._healthy_probe_runner(missing=["ezdxf: No module named 'ezdxf'"]),
        )
        self.assertEqual(rep_mod.exit_code, 1)
        self.assertTrue(any("ezdxf" in issue for issue in rep_mod.issues))

        shutil.rmtree(paths.library_dir / "theory")
        rep_lib = env_setup.check_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("darwin", "arm64"),
            runner=self._healthy_probe_runner(),
        )
        self.assertEqual(rep_lib.exit_code, 1)
        self.assertFalse((paths.library_dir / "theory").exists())

    def test_tc06_bundled_threejs_missing_or_relocated(self) -> None:
        fake_plug = self.base / "fake_plugin"
        three_dir = fake_plug / "assets" / "vendor" / "three"
        for rel in env_setup.REQUIRED_THREE_FILES:
            if rel == "examples/jsm/utils/BufferGeometryUtils.js":
                continue
            p = three_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("// stub\n", encoding="utf-8")
        req_dir = fake_plug / "skills" / "monozukuri-next-setup"
        (req_dir / "scripts").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            PLUGIN_ROOT / "skills" / "monozukuri-next-setup" / "requirements-venv.txt",
            req_dir / "requirements-venv.txt",
        )
        (req_dir / "scripts" / "_smoke_worker.py").write_text("# stub\n", encoding="utf-8")

        bad_paths = self._make_paths(plugin_root=fake_plug)
        chk = env_setup.check_environment(bad_paths)
        self.assertEqual(chk.exit_code, 1)
        self.assertTrue(any("BufferGeometryUtils.js" in i for i in chk.issues))

        stp = env_setup.provision_environment(bad_paths, skip_disk_check=True)
        self.assertEqual(stp.exit_code, 1)

        real_paths = self._make_paths()
        rec = self._seed_healthy_state(real_paths)
        rec["threejs_dir"] = "/old/plugin/location/assets/vendor/three"
        env_setup.atomic_write_json(real_paths.env_json_path, rec)
        chk_stale = env_setup.check_environment(
            real_paths,
            runner=self._healthy_probe_runner(),
        )
        self.assertEqual(chk_stale.exit_code, 1)
        self.assertTrue(any("STALE" in i and "threejs_dir" in i for i in chk_stale.issues))

    def test_tc07_env_json_strict_schema_and_sha256_mismatch(self) -> None:
        paths = self._make_paths()
        base_rec = self._seed_healthy_state(paths)

        mutations: List[Dict[str, object]] = [
            dict(base_rec, schema_version=2),
            dict(base_rec, extra_unexpected_key="boom"),
            dict(base_rec, smoke_ok=1),
            dict(base_rec, smoke_ok=False),
            dict(base_rec, chromium_ok=False, fallback_mode="none", chromium_reason="err"),
            dict(base_rec, chromium_ok=True, fallback_mode="M2_2d_orthographic", chromium_reason=None),
            dict(base_rec, python_version="3.12.8"),
            dict(base_rec, venv_arch="AMD64"),
        ]
        self.assertEqual(env_setup.validate_env_record(base_rec), [])
        for idx, bad_rec in enumerate(mutations):
            with self.subTest(case=idx):
                errs = env_setup.validate_env_record(bad_rec)
                self.assertTrue(len(errs) > 0)

        stale_sha_rec = dict(base_rec, requirements_sha256="0" * 64)
        env_setup.atomic_write_json(paths.env_json_path, stale_sha_rec)
        rep = env_setup.check_environment(paths, runner=self._healthy_probe_runner())
        self.assertEqual(rep.exit_code, 1)
        self.assertTrue(any("requirements_sha256" in i for i in rep.issues))

    def test_tc08_disk_space_check_including_separate_cache_volume(self) -> None:
        paths = self._make_paths()
        rep_low_home = env_setup.provision_environment(
            paths=paths,
            disk_free_fn=lambda _p: int(2.1 * (1024 ** 3)),
            dev_id_fn=lambda _p: 1,
        )
        self.assertEqual(rep_low_home.exit_code, 1)
        self.assertIn("2.50 GiB", rep_low_home.error or "")

        def _free_split(p: Path) -> int:
            if p == paths.cache_dir:
                return 100 * 1024 * 1024
            return 5 * (1024 ** 3)

        def _dev_split(p: Path) -> int:
            return 200 if p == paths.cache_dir else 100

        rep_low_cache = env_setup.provision_environment(
            paths=paths,
            disk_free_fn=_free_split,
            dev_id_fn=_dev_split,
        )
        self.assertEqual(rep_low_cache.exit_code, 1)
        self.assertIn("cache volume", rep_low_cache.error or "")

    def test_tc09_uv_missing_exit_10_vs_argparse_exit_2(self) -> None:
        paths = self._make_paths()
        rep = env_setup.provision_environment(
            paths=paths,
            skip_disk_check=True,
            home_dir=self.fake_home,
            which_fn=lambda _name: None,
        )
        self.assertEqual(rep.exit_code, env_setup.EXIT_UV_CONFIRM_REQUIRED)
        self.assertEqual(rep.exit_code, 10)
        self.assertFalse(paths.lock_info_path.exists())

        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            with self.assertRaises(SystemExit) as ctx:
                setup_env_cli.main(["--lock-timeout", "abc"])
        self.assertEqual(ctx.exception.code, env_setup.EXIT_USAGE)
        self.assertEqual(ctx.exception.code, 2)

    def test_tc10_install_uv_failure_returns_exit_1(self) -> None:
        paths = self._make_paths()
        self._seed_healthy_state(paths)

        def _fail_installer(
            cmd: Sequence[str],
            _env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            return env_setup.CmdResult(1, "", "curl failed")

        rep = env_setup.provision_environment(
            paths=paths,
            install_uv=True,
            skip_disk_check=True,
            home_dir=self.fake_home,
            which_fn=lambda _name: None,
            runner=_fail_installer,
        )
        self.assertEqual(rep.exit_code, 1)
        self.assertFalse(paths.env_json_path.exists())

    def test_tc11_python313_bootstrap_success_and_wrong_version_rejected(self) -> None:
        paths = self._make_paths()
        fake_py313 = self.base / "python3.13"
        fake_py313.write_text("#!/bin/sh\n", encoding="utf-8")
        font_file = self.base / "DummyJP.otf"
        font_file.write_bytes(b"OTTO")

        def _py313_runner(
            cmd: Sequence[str],
            _env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            if cmd[:2] == [str(fake_py313), "-c"]:
                return env_setup.CmdResult(0, json.dumps({"ver": [3, 13, 8], "arch": "arm64"}), "")
            if "-m" in cmd and "venv" in cmd:
                paths.venv_python.parent.mkdir(parents=True, exist_ok=True)
                paths.venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
                return env_setup.CmdResult(0, "", "")
            if "--out-json" in cmd:
                out_p = Path(cmd[list(cmd).index("--out-json") + 1])
                out_p.write_text(
                    json.dumps(
                        {
                            "smoke_ok": True,
                            "python_version": "3.13.8",
                            "venv_arch": "arm64",
                            "ocp_version": "8.0.1.1.0",
                            "package_versions": _sample_pkg_versions(),
                            "chromium_ok": True,
                            "chromium_reason": None,
                        }
                    ),
                    encoding="utf-8",
                )
            return env_setup.CmdResult(0, "", "")

        rep_ok = env_setup.provision_environment(
            paths=paths,
            python313_path=fake_py313,
            skip_disk_check=True,
            font_candidates_override=[font_file],
            runner=_py313_runner,
        )
        self.assertEqual(rep_ok.exit_code, 0)
        self.assertTrue(paths.env_json_path.is_file())

        def _py312_runner(
            _cmd: Sequence[str],
            _env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            return env_setup.CmdResult(0, json.dumps({"ver": [3, 12, 8], "arch": "arm64"}), "")

        rep_bad = env_setup.provision_environment(
            paths=paths,
            python313_path=fake_py313,
            skip_disk_check=True,
            runner=_py312_runner,
        )
        self.assertEqual(rep_bad.exit_code, 1)
        self.assertFalse(paths.env_json_path.exists())

        rep_missing = env_setup.provision_environment(
            paths=paths,
            python313_path=self.base / "nonexistent_py313",
            skip_disk_check=True,
            runner=_py312_runner,
        )
        self.assertEqual(rep_missing.exit_code, 1)

    def test_tc12_exclusive_lock_timeout_pid_info_and_d4_cleanup(self) -> None:
        paths = self._make_paths()
        ready_file = self.base / "holder_ready"
        release_file = self.base / "holder_release"
        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(
            target=_lock_holder_entry,
            args=(str(paths.lock_path), str(paths.lock_info_path), str(ready_file), str(release_file)),
        )
        proc.start()
        try:
            deadline = time.monotonic() + 5.0
            while not ready_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready_file.exists())

            rep_timeout = env_setup.provision_environment(
                paths=paths,
                lock_timeout_sec=0.25,
                skip_disk_check=True,
            )
            self.assertEqual(rep_timeout.exit_code, env_setup.EXIT_LOCK_TIMEOUT)
            self.assertEqual(rep_timeout.exit_code, 11)
            self.assertIn("42424", rep_timeout.error or "")
        finally:
            release_file.write_text("go\n", encoding="utf-8")
            proc.join(timeout=5.0)
            if proc.is_alive():
                proc.terminate()

        self.assertFalse(paths.lock_info_path.exists())
        with env_setup.SetupFileLock(paths.lock_path, paths.lock_info_path, timeout_sec=1.0):
            self.assertTrue(paths.lock_info_path.is_file())
        self.assertFalse(paths.lock_info_path.exists())

        with self.assertRaises(RuntimeError):
            with env_setup.SetupFileLock(paths.lock_path, paths.lock_info_path, timeout_sec=1.0):
                raise RuntimeError("boom inside lock")
        self.assertFalse(paths.lock_info_path.exists())

    def test_tc13_os_arch_selection_clear_flag_and_isolation_env(self) -> None:
        mac_info = env_setup.PlatformInfo("darwin", "arm64")
        win_arm_info = env_setup.PlatformInfo("win32", "AMD64", processor_arch_w6432="ARM64")
        self.assertEqual(env_setup.select_uv_python_spec(mac_info), "3.13")
        self.assertEqual(
            env_setup.select_uv_python_spec(win_arm_info),
            "cpython-3.13-windows-x86_64-none",
        )

        paths = self._make_paths(pinfo=win_arm_info)
        fake_uv = self.base / "uv.exe"
        fake_uv.write_text("stub", encoding="utf-8")
        font_file = self.base / "YuGothM.ttc"
        font_file.write_bytes(b"OTTO")

        seen_cmds: List[List[str]] = []
        seen_envs: List[Mapping[str, str]] = []
        cmd_envs: List[Tuple[List[str], Dict[str, str]]] = []

        def _win_arm_runner(
            cmd: Sequence[str],
            env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            seen_cmds.append(list(cmd))
            cmd_envs.append((list(cmd), dict(env or {})))
            if env is not None:
                seen_envs.append(dict(env))
            if "venv" in cmd:
                paths.venv_python.parent.mkdir(parents=True, exist_ok=True)
                paths.venv_python.write_text("stub", encoding="utf-8")
            if "--out-json" in cmd:
                out_p = Path(cmd[list(cmd).index("--out-json") + 1])
                out_p.write_text(
                    json.dumps(
                        {
                            "smoke_ok": True,
                            "python_version": "3.13.9",
                            "venv_arch": "AMD64",
                            "ocp_version": "8.0.1.1.0",
                            "package_versions": _sample_pkg_versions(),
                            "chromium_ok": True,
                            "chromium_reason": None,
                        }
                    ),
                    encoding="utf-8",
                )
            return env_setup.CmdResult(0, "", "")

        rep = env_setup.provision_environment(
            paths=paths,
            platform_info=win_arm_info,
            skip_disk_check=True,
            which_fn=lambda _n: str(fake_uv),
            font_candidates_override=[font_file],
            runner=_win_arm_runner,
        )
        self.assertEqual(rep.exit_code, 0)
        assert rep.env_record is not None
        self.assertEqual(rep.env_record["venv_arch"], "amd64")
        venv_cmd = next(c for c in seen_cmds if "venv" in c)
        self.assertIn("--clear", venv_cmd)
        self.assertIn("cpython-3.13-windows-x86_64-none", venv_cmd)
        pip_cmd = next(c for c in seen_cmds if "pip" in c and "install" in c)
        self.assertIn("--compile-bytecode", pip_cmd)
        self.assertTrue(any(e.get("UV_PYTHON_INSTALL_DIR") == str(paths.uv_python_dir) for e in seen_envs))
        self.assertTrue(any(e.get("PLAYWRIGHT_BROWSERS_PATH") == str(paths.browsers_dir) for e in seen_envs))
        pw_env = next(e for c, e in cmd_envs if "playwright" in c and "install" in c)
        self.assertEqual(pw_env.get("PLAYWRIGHT_BROWSERS_PATH"), str(paths.browsers_dir))
        uv_pip_env = next(e for c, e in cmd_envs if "pip" in c and "install" in c)
        self.assertEqual(uv_pip_env.get("UV_CACHE_DIR"), str(paths.uv_cache_dir))
        self.assertEqual(uv_pip_env.get("UV_PYTHON_INSTALL_DIR"), str(paths.uv_python_dir))
        self.assertEqual(rep.lines[-1], paths.venv_python_posix)
        self.assertNotIn("\\", rep.env_record["python_posix"])

        fake_arm_py = self.base / "py_arm64.exe"
        fake_arm_py.write_text("stub", encoding="utf-8")
        rep_arm_reject = env_setup.provision_environment(
            paths=paths,
            platform_info=win_arm_info,
            python313_path=fake_arm_py,
            skip_disk_check=True,
            runner=lambda _c, _e, _w, _t: env_setup.CmdResult(
                0, json.dumps({"ver": [3, 13, 9], "arch": "arm64"}), ""
            ),
        )
        self.assertEqual(rep_arm_reject.exit_code, 1)

    def test_tc14_windows_path_normalization_and_final_line(self) -> None:
        raw_win = r"C:\Users\dev\.monozukuri-next\venv\Scripts\python.exe"
        posix_win = env_setup.to_posix_path_str(raw_win, is_windows=True)
        self.assertEqual(posix_win, "C:/Users/dev/.monozukuri-next/venv/Scripts/python.exe")
        self.assertNotIn("\\", posix_win)

        win_pinfo = env_setup.PlatformInfo("win32", "AMD64")
        win_paths = self._make_paths(pinfo=win_pinfo)
        self.assertTrue(win_paths.venv_python_posix.endswith("/venv/Scripts/python.exe"))
        self.assertNotIn("\\", win_paths.venv_python_posix)

        self._seed_healthy_state(win_paths, chromium_ok=True, venv_arch="amd64")
        chk_win = env_setup.check_environment(
            paths=win_paths,
            platform_info=win_pinfo,
            runner=self._healthy_probe_runner(machine="amd64"),
        )
        self.assertEqual(chk_win.exit_code, 0)
        self.assertEqual(chk_win.lines[-1], win_paths.venv_python_posix)
        self.assertNotIn("\\", chk_win.lines[-1])

    def test_tc15_library_idempotent_initialization_preserves_existing_files(self) -> None:
        paths = self._make_paths()
        machines_dir = paths.library_dir / "machines"
        theory_dir = paths.library_dir / "theory"
        machines_dir.mkdir(parents=True, exist_ok=True)
        theory_dir.mkdir(parents=True, exist_ok=True)
        printer_json = machines_dir / "printer.json"
        card_md = theory_dir / "card.md"
        printer_json.write_text('{"id": "bambu_a1"}\n', encoding="utf-8")
        card_md.write_text("# Beam card\n", encoding="utf-8")
        os.utime(str(printer_json), (1700000000, 1700000000))
        before_mtime = printer_json.stat().st_mtime_ns

        env_setup.ensure_library_skeleton(paths.library_dir)
        for sub in env_setup.LIBRARY_SUBDIRS:
            self.assertTrue((paths.library_dir / sub).is_dir())
        self.assertEqual(printer_json.read_text(encoding="utf-8"), '{"id": "bambu_a1"}\n')
        self.assertEqual(card_md.read_text(encoding="utf-8"), "# Beam card\n")
        self.assertEqual(printer_json.stat().st_mtime_ns, before_mtime)

    def test_tc16_offline_install_failure_invalidates_stale_env_json(self) -> None:
        paths = self._make_paths()
        self._seed_healthy_state(paths)
        self.assertTrue(paths.env_json_path.is_file())
        fake_uv = self.base / "uv"
        fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(str(fake_uv), 0o755)

        def _offline_runner(
            cmd: Sequence[str],
            _env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            if "-c" in cmd:
                return env_setup.CmdResult(0, json.dumps({"ver": [3, 13, 9], "arch": "arm64"}), "")
            return env_setup.CmdResult(1, "", "Failed to fetch wheel: network unreachable")

        rep = env_setup.provision_environment(
            paths=paths,
            skip_disk_check=True,
            which_fn=lambda _n: str(fake_uv),
            runner=_offline_runner,
        )
        self.assertEqual(rep.exit_code, 1)
        self.assertFalse(paths.env_json_path.exists())

    def test_tc17_smoke_exact_theoretical_volume_rejects_missing_fillet_or_chamfer(self) -> None:
        ok_exact, _ = smoke_worker.verify_volume_mm3(smoke_worker.THEORETICAL_VOLUME_MM3)
        self.assertTrue(ok_exact)

        missing_fillet_vol = smoke_worker.THEORETICAL_VOLUME_MM3 + 10.0 * (1.0 - math.pi / 4.0)
        ok_no_fillet, err_f = smoke_worker.verify_volume_mm3(missing_fillet_vol)
        self.assertFalse(ok_no_fillet)
        self.assertIn("deviates", err_f)

        missing_chamfer_vol = smoke_worker.THEORETICAL_VOLUME_MM3 + 2.5
        ok_no_chamfer, _ = smoke_worker.verify_volume_mm3(missing_chamfer_vol)
        self.assertFalse(ok_no_chamfer)

    def test_tc18_smoke_5_format_check_units_catches_inch_and_meter_scaling(self) -> None:
        good = {
            "step": (20.0, 15.0, 10.0),
            "stl": (20.01, 14.99, 10.0),
            "3mf": (20.0, 15.0, 10.0),
            "glb": (20.0, 15.0, 10.0),
            "dxf": (20.0, 15.0),
        }
        self.assertTrue(smoke_worker.verify_unit_extents(good)[0])

        inch_scaled = dict(good, step=(20.0 * 25.4, 15.0 * 25.4, 10.0 * 25.4))
        self.assertFalse(smoke_worker.verify_unit_extents(inch_scaled)[0])

        meter_scaled = dict(good, dxf=(0.02, 0.015))
        self.assertFalse(smoke_worker.verify_unit_extents(meter_scaled)[0])

    def test_tc19_smoke_manifold3d_failure_invalidates_env_json(self) -> None:
        self.assertTrue(smoke_worker.verify_manifold_volume(500.0)[0])
        self.assertFalse(smoke_worker.verify_manifold_volume(499.5)[0])

        paths = self._make_paths()
        self._seed_healthy_state(paths)
        fake_uv = self.base / "uv"
        fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(str(fake_uv), 0o755)

        def _bad_smoke_runner(
            cmd: Sequence[str],
            _env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            if "-c" in cmd:
                return env_setup.CmdResult(0, json.dumps({"ver": [3, 13, 9], "arch": "arm64"}), "")
            if "--out-json" in cmd:
                return env_setup.CmdResult(1, "", "manifold3d volume mismatch")
            return env_setup.CmdResult(0, "", "")

        rep = env_setup.provision_environment(
            paths=paths,
            skip_disk_check=True,
            skip_chromium=True,
            skip_font_download=True,
            which_fn=lambda _n: str(fake_uv),
            runner=_bad_smoke_runner,
        )
        self.assertEqual(rep.exit_code, 1)
        self.assertFalse(paths.env_json_path.exists())

    def test_tc20_chromium_blank_white_or_solid_black_png_rejected(self) -> None:
        for fmode in (0, 1, 2, 3, 4):
            valid_png = _make_png(256, 256, fg_fraction=0.35, filter_mode=fmode)
            ok, err, ratio = smoke_worker.verify_rendered_png_bytes(valid_png)
            self.assertTrue(ok, msg=f"filter={fmode} failed: {err}")
            self.assertAlmostEqual(ratio, 0.35, places=2)

        blank_bg = _make_png(256, 256, fg_fraction=0.0)
        self.assertTrue(len(blank_bg) > 200)
        self.assertFalse(smoke_worker.verify_rendered_png_bytes(blank_bg)[0])

        solid_black = _make_png(256, 256, fg_fraction=1.0, fg_rgb=(0, 0, 0))
        self.assertTrue(len(solid_black) > 200)
        self.assertFalse(smoke_worker.verify_rendered_png_bytes(solid_black)[0])

    def test_tc21_ssh_container_degradation_and_d1_swiftshader_flag(self) -> None:
        paths = self._make_paths()
        fake_uv = self.base / "uv"
        fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(str(fake_uv), 0o755)
        seen_smoke_cmds: List[List[str]] = []

        def _degraded_runner(
            cmd: Sequence[str],
            _env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            if "-c" in cmd:
                return env_setup.CmdResult(0, json.dumps({"ver": [3, 13, 9], "arch": "x86_64"}), "")
            if "venv" in cmd:
                paths.venv_python.parent.mkdir(parents=True, exist_ok=True)
                paths.venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
            if "--out-json" in cmd:
                seen_smoke_cmds.append(list(cmd))
                out_p = Path(cmd[list(cmd).index("--out-json") + 1])
                out_p.write_text(
                    json.dumps(
                        {
                            "smoke_ok": True,
                            "python_version": "3.13.9",
                            "venv_arch": "x86_64",
                            "ocp_version": "8.0.1.1.0",
                            "package_versions": _sample_pkg_versions(),
                            "chromium_ok": False,
                            "chromium_reason": "BrowserType.launch: libnss3.so missing",
                        }
                    ),
                    encoding="utf-8",
                )
            return env_setup.CmdResult(0, "", "")

        rep_default = env_setup.provision_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("linux", "x86_64"),
            skip_disk_check=True,
            skip_font_download=True,
            font_candidates_override=[],
            which_fn=lambda _n: str(fake_uv),
            runner=_degraded_runner,
        )
        self.assertEqual(rep_default.exit_code, 0)
        assert rep_default.env_record is not None
        self.assertFalse(rep_default.env_record["chromium_ok"])
        self.assertFalse(rep_default.env_record["swiftshader_enabled"])
        self.assertEqual(rep_default.env_record["fallback_mode"], "M2_2d_orthographic")
        self.assertNotIn("--allow-swiftshader", seen_smoke_cmds[-1])

        rep_swift = env_setup.provision_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("linux", "x86_64"),
            allow_swiftshader=True,
            skip_disk_check=True,
            skip_font_download=True,
            font_candidates_override=[],
            which_fn=lambda _n: str(fake_uv),
            runner=_degraded_runner,
        )
        self.assertEqual(rep_swift.exit_code, 0)
        assert rep_swift.env_record is not None
        self.assertTrue(rep_swift.env_record["swiftshader_enabled"])
        self.assertIn("--allow-swiftshader", seen_smoke_cmds[-1])

        rep_skip_and_swift = env_setup.provision_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("linux", "x86_64"),
            skip_chromium=True,
            allow_swiftshader=True,
            skip_disk_check=True,
            skip_font_download=True,
            font_candidates_override=[],
            which_fn=lambda _n: str(fake_uv),
            runner=_degraded_runner,
        )
        self.assertEqual(rep_skip_and_swift.exit_code, 0)
        assert rep_skip_and_swift.env_record is not None
        self.assertFalse(rep_skip_and_swift.env_record["swiftshader_enabled"])

    def test_tc22_cjk_font_resolution_and_sha256_verification(self) -> None:
        paths = self._make_paths()
        pinfo = env_setup.PlatformInfo("linux", "x86_64")

        os_font = self.base / "sys_font.ttc"
        os_font.write_bytes(b"system-font")
        ok1, p1 = env_setup.resolve_cjk_font(paths, pinfo, font_candidates_override=[os_font])
        self.assertTrue(ok1)
        self.assertEqual(p1, str(os_font))

        tampered = b"corrupted-font-bytes"
        ok_bad, p_bad = env_setup.resolve_cjk_font(
            paths,
            pinfo,
            font_candidates_override=[],
            fetcher_fn=lambda _u, _t, _m: tampered,
        )
        self.assertFalse(ok_bad)
        self.assertIsNone(p_bad)
        self.assertFalse((paths.fonts_dir / env_setup.NOTO_CJK_FILENAME).exists())

        ok_skip, p_skip = env_setup.resolve_cjk_font(
            paths,
            pinfo,
            skip_download=True,
            font_candidates_override=[],
        )
        self.assertFalse(ok_skip)
        self.assertIsNone(p_skip)

        fake_good = b"valid-font-payload"
        orig_sha = env_setup.NOTO_CJK_SHA256
        env_setup.NOTO_CJK_SHA256 = hashlib.sha256(fake_good).hexdigest()
        try:
            ok_dl, p_dl = env_setup.resolve_cjk_font(
                paths,
                pinfo,
                font_candidates_override=[],
                fetcher_fn=lambda _u, _t, _m: fake_good,
            )
        finally:
            env_setup.NOTO_CJK_SHA256 = orig_sha
        self.assertTrue(ok_dl)
        self.assertEqual(p_dl, str(paths.fonts_dir / env_setup.NOTO_CJK_FILENAME))
        self.assertTrue(Path(p_dl or "").is_file())

    def test_tc23_layer_boundary_no_nodejs_and_comment_conventions(self) -> None:
        core_py_files = sorted((PLUGIN_PYTHON_DIR / "mnx_core").rglob("*.py"))
        all_py_files = sorted(PLUGIN_PYTHON_DIR.rglob("*.py"))
        script_py_files = sorted(SETUP_SCRIPTS_DIR.rglob("*.py"))
        self.assertTrue(len(core_py_files) >= 2)
        self.assertTrue(len(script_py_files) >= 3)

        for py_path in core_py_files:
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name == "mnx_pro" or alias.name.startswith("mnx_pro."),
                            f"forbidden mnx_pro import in {py_path}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(
                        node.module == "mnx_pro" or node.module.startswith("mnx_pro."),
                        f"forbidden mnx_pro from-import in {py_path}",
                    )
                elif isinstance(node, ast.Name):
                    self.assertNotIn(node.id, ("export_step", "export_dxf", "ExportDXF"))

        forbidden_node_bins = {"node", "npm", "npx", "node.exe", "npm.cmd", "npx.cmd"}
        for py_path in all_py_files + script_py_files:
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotIn(
                        node.value.strip().lower(),
                        forbidden_node_bins,
                        f"forbidden Node.js binary literal in {py_path}",
                    )

        comment_errs = repo_gate.check_python_comments(
            all_py_files + script_py_files + [Path(__file__).resolve()]
        )
        self.assertEqual(comment_errs, [])

    def test_review_repro_python313_clears_existing_uv_venv_without_pip(self) -> None:
        paths = self._make_paths()
        paths.venv_python.parent.mkdir(parents=True, exist_ok=True)
        paths.venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(str(paths.venv_python), 0o755)
        fake_py313 = self.base / "python3.13"
        fake_py313.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(str(fake_py313), 0o755)

        state = {"cleared": False}

        def _uv_seeded_venv_runner(
            cmd: Sequence[str],
            _env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            if len(cmd) >= 2 and cmd[1] == "-c":
                return env_setup.CmdResult(0, json.dumps({"ver": [3, 13, 9], "arch": "arm64"}), "")
            if list(cmd) == [str(fake_py313), "-m", "venv", "--clear", str(paths.venv_dir)]:
                state["cleared"] = True
                return env_setup.CmdResult(0, "", "")
            if "-m" in cmd and "pip" in cmd:
                if not state["cleared"]:
                    return env_setup.CmdResult(1, "", "No module named pip")
                return env_setup.CmdResult(0, "", "")
            if "--out-json" in cmd:
                out_p = Path(cmd[list(cmd).index("--out-json") + 1])
                out_p.write_text(
                    json.dumps(
                        {
                            "smoke_ok": True,
                            "python_version": "3.13.9",
                            "venv_arch": "arm64",
                            "ocp_version": "8.0.1.1.0",
                            "package_versions": _sample_pkg_versions(),
                            "chromium_ok": False,
                            "chromium_reason": "skipped via --skip-chromium",
                        }
                    ),
                    encoding="utf-8",
                )
                return env_setup.CmdResult(0, "", "")
            return env_setup.CmdResult(0, "", "")

        rep = env_setup.provision_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("darwin", "arm64"),
            python313_path=fake_py313,
            skip_disk_check=True,
            skip_chromium=True,
            skip_font_download=True,
            runner=_uv_seeded_venv_runner,
        )
        self.assertTrue(state["cleared"], msg="expected --python313 to run venv --clear")
        self.assertEqual(rep.exit_code, 0, msg=rep.error)
        self.assertTrue(paths.env_json_path.is_file())

    def test_review_repro_default_run_command_handles_oserror_and_timeout(self) -> None:
        res_missing = env_setup.default_run_command([str(self.base / "missing_bin")])
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertTrue(bool(res_missing.stderr.strip()))

        res_timeout = env_setup.default_run_command(
            [sys.executable, "-c", "import time; time.sleep(2)"],
            timeout_sec=0.1,
        )
        self.assertNotEqual(res_timeout.returncode, 0)
        self.assertIn("timed out", res_timeout.stderr)

        paths = self._make_paths()
        self._seed_healthy_state(paths)
        os.chmod(str(paths.venv_python), 0o644)
        self.assertFalse(
            env_setup._venv_matches_target(
                paths,
                env_setup.PlatformInfo("darwin", "arm64"),
                env_setup.default_run_command,
            )
        )
        rep_perm = env_setup.check_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("darwin", "arm64"),
        )
        self.assertFalse(rep_perm.ok)
        self.assertEqual(rep_perm.exit_code, 1)
        self.assertTrue(any(i.startswith("BROKEN:") for i in rep_perm.issues))
        json.dumps(rep_perm.to_dict())

        paths.venv_python.write_text("#!/bin/sh\nsleep 2\n", encoding="utf-8")
        os.chmod(str(paths.venv_python), 0o755)
        orig_timeout = env_setup.PROBE_TIMEOUT_SEC
        env_setup.PROBE_TIMEOUT_SEC = 0.1
        try:
            rep_to = env_setup.check_environment(
                paths=paths,
                platform_info=env_setup.PlatformInfo("darwin", "arm64"),
            )
        finally:
            env_setup.PROBE_TIMEOUT_SEC = orig_timeout
        self.assertFalse(rep_to.ok)
        self.assertEqual(rep_to.exit_code, 1)
        self.assertTrue(any(i.startswith("BROKEN:") for i in rep_to.issues))

        non_exec_py = self.base / "non_exec_py313"
        non_exec_py.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(str(non_exec_py), 0o644)
        self.assertTrue(paths.env_json_path.is_file())
        rep_setup_perm = env_setup.provision_environment(
            paths=paths,
            platform_info=env_setup.PlatformInfo("darwin", "arm64"),
            python313_path=non_exec_py,
            skip_disk_check=True,
            skip_chromium=True,
            skip_font_download=True,
        )
        self.assertFalse(rep_setup_perm.ok)
        self.assertEqual(rep_setup_perm.exit_code, 1)
        self.assertTrue(any(ln.startswith("ERROR:") for ln in rep_setup_perm.lines))
        self.assertFalse(paths.env_json_path.exists())


    def _fake_uv(self) -> Path:
        fake_uv = self.base / "uv"
        fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(str(fake_uv), 0o755)
        return fake_uv

    def test_review2_gitignore_keeps_bundled_threejs_files(self) -> None:
        git_bin = shutil.which("git")
        if git_bin is None or not (REPO_ROOT / ".git").exists():
            self.skipTest("git checkout of the public repo is not available")
        paths = self._make_paths()
        for rel in env_setup.REQUIRED_THREE_FILES:
            target = paths.threejs_dir / rel
            with self.subTest(rel=rel):
                res = env_setup.default_run_command(
                    [git_bin, "-C", str(REPO_ROOT), "check-ignore", "-q", str(target)]
                )
                self.assertEqual(res.returncode, 1, msg=f"{rel} is ignored by .gitignore")

    def test_review2_run_command_drops_inherited_pythonpath(self) -> None:
        probe = [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps([os.environ.get(k) for k in ('PYTHONPATH', 'VIRTUAL_ENV')]))",
        ]
        poisoned = {"PYTHONPATH": str(self.base / "poison"), "VIRTUAL_ENV": str(self.base / "other_venv")}
        with mock.patch.dict(os.environ, poisoned):
            res = env_setup.default_run_command(probe)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(json.loads(res.stdout), [None, None])
            res_explicit = env_setup.default_run_command(probe, env={"PYTHONPATH": "explicit"})
            self.assertEqual(json.loads(res_explicit.stdout)[0], "explicit")

    def test_review2_non_utf8_env_json_and_lock_info_report_broken(self) -> None:
        paths = self._make_paths()
        self._seed_healthy_state(paths)
        paths.env_json_path.write_bytes(b"\xff\xfe\x00bad")
        rep = env_setup.check_environment(paths, runner=self._healthy_probe_runner())
        self.assertEqual(rep.exit_code, 1)
        self.assertTrue(any(i.startswith("BROKEN:") for i in rep.issues), msg=rep.issues)

        bad_info = self.base / "lock.info.json"
        bad_info.write_bytes(b"\xff\xfe\x00bad")
        self.assertIsNone(env_setup._read_lock_holder_pid(bad_info))

    def test_review2_font_http_exception_falls_back_without_tmp(self) -> None:
        import http.client

        paths = self._make_paths()

        def _broken_fetch(_url: str, _timeout: float, _max: int) -> bytes:
            raise http.client.IncompleteRead(b"abc", 10)

        ok, font_path = env_setup.resolve_cjk_font(
            paths,
            env_setup.PlatformInfo("linux", "x86_64"),
            home_dir=self.fake_home,
            font_candidates_override=[],
            fetcher_fn=_broken_fetch,
        )
        self.assertFalse(ok)
        self.assertIsNone(font_path)
        self.assertEqual(sorted(os.listdir(paths.fonts_dir)), [])

    def test_review2_env_json_invalidated_before_destructive_rebuild(self) -> None:
        paths = self._make_paths()
        self._seed_healthy_state(paths)
        fake_uv = self._fake_uv()

        def _interrupted_install(
            cmd: Sequence[str],
            _env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            if "-c" in cmd:
                return env_setup.CmdResult(0, json.dumps({"ver": [3, 13, 9], "arch": "arm64"}), "")
            if "install" in cmd:
                raise KeyboardInterrupt
            return env_setup.CmdResult(0, "", "")

        with self.assertRaises(KeyboardInterrupt):
            env_setup.provision_environment(
                paths=paths,
                skip_disk_check=True,
                skip_chromium=True,
                skip_font_download=True,
                which_fn=lambda _n: str(fake_uv),
                runner=_interrupted_install,
            )
        self.assertFalse(paths.env_json_path.exists())

        self._seed_healthy_state(paths)
        rep_no_uv = env_setup.provision_environment(
            paths=paths,
            skip_disk_check=True,
            home_dir=self.fake_home,
            which_fn=lambda _n: None,
            runner=self._healthy_probe_runner(),
        )
        self.assertEqual(rep_no_uv.exit_code, env_setup.EXIT_UV_CONFIRM_REQUIRED)
        self.assertTrue(paths.env_json_path.is_file(), msg="uv-missing exit must not touch a healthy env.json")

    def test_review2_uv_installer_env_and_failure_reason(self) -> None:
        paths = self._make_paths()
        calls: List[Tuple[List[str], Dict[str, str]]] = []

        def _silent_curl_failure(
            cmd: Sequence[str],
            env: Optional[Mapping[str, str]],
            _cwd: Optional[Path],
            _timeout: float,
        ) -> env_setup.CmdResult:
            calls.append((list(cmd), dict(env or {})))
            return env_setup.CmdResult(0, "", "curl: (6) Could not resolve host: astral.sh")

        rep = env_setup.provision_environment(
            paths=paths,
            install_uv=True,
            skip_disk_check=True,
            home_dir=self.fake_home,
            which_fn=lambda _n: None,
            runner=_silent_curl_failure,
        )
        self.assertEqual(rep.exit_code, 1)
        self.assertIn("Could not resolve host", rep.error or "")
        installer_cmd, installer_env = calls[0]
        self.assertEqual(installer_env.get("UV_NO_MODIFY_PATH"), "1")
        self.assertNotIn("| sh", " ".join(installer_cmd))

    def test_review2_smoke_thresholds_are_pinned_at_their_boundaries(self) -> None:
        ref_v = smoke_worker.THEORETICAL_VOLUME_MM3
        self.assertTrue(smoke_worker.verify_volume_mm3(ref_v + 0.049)[0])
        self.assertTrue(smoke_worker.verify_volume_mm3(ref_v - 0.049)[0])
        self.assertFalse(smoke_worker.verify_volume_mm3(ref_v + 0.051)[0])
        self.assertFalse(smoke_worker.verify_volume_mm3(ref_v - 0.051)[0])

        good = {
            "step": (20.0, 15.0, 10.0),
            "stl": (20.0, 15.0, 10.0),
            "3mf": (20.0, 15.0, 10.0),
            "glb": (20.0, 15.0, 10.0),
            "dxf": (20.0, 15.0),
        }
        self.assertTrue(smoke_worker.verify_unit_extents(dict(good, stl=(20.049, 15.0, 10.0)))[0])
        self.assertFalse(smoke_worker.verify_unit_extents(dict(good, stl=(20.051, 15.0, 10.0)))[0])
        self.assertFalse(smoke_worker.verify_unit_extents(dict(good, dxf=(20.0, 15.051)))[0])

        self.assertTrue(smoke_worker.verify_manifold_volume(500.0009)[0])
        self.assertFalse(smoke_worker.verify_manifold_volume(500.0011)[0])

        for frac, expect_ok in ((0.04, False), (0.06, True), (0.79, True), (0.81, False)):
            with self.subTest(fg_fraction=frac):
                ok, err, _ratio = smoke_worker.verify_rendered_png_bytes(_make_png(256, 256, fg_fraction=frac))
                self.assertEqual(ok, expect_ok, msg=err)

    def test_review2_provision_keeps_library_and_prints_python_posix_last(self) -> None:
        paths = self._make_paths()
        machines_dir = paths.library_dir / "machines"
        machines_dir.mkdir(parents=True, exist_ok=True)
        printer_json = machines_dir / "printer.json"
        printer_json.write_text('{"id": "bambu_a1"}\n', encoding="utf-8")
        os.utime(str(printer_json), (1700000000, 1700000000))
        before_mtime = printer_json.stat().st_mtime_ns

        rep = env_setup.provision_environment(
            paths=paths,
            skip_disk_check=True,
            skip_chromium=True,
            skip_font_download=True,
            which_fn=lambda _n: str(self._fake_uv()),
            runner=self._healthy_probe_runner(),
        )
        self.assertEqual(rep.exit_code, 0, msg=rep.error)
        self.assertEqual(printer_json.read_text(encoding="utf-8"), '{"id": "bambu_a1"}\n')
        self.assertEqual(printer_json.stat().st_mtime_ns, before_mtime)
        self.assertEqual(rep.lines[-1], paths.venv_python_posix)
        self.assertEqual(rep.python_posix, paths.venv_python_posix)
        assert rep.env_record is not None
        self.assertEqual(rep.env_record["python"], str(paths.venv_python))
        self.assertEqual(rep.env_record["python_posix"], paths.venv_python_posix)

    def test_review3_deep_smoke_output_non_utf8_or_non_object_reports_broken(self) -> None:
        paths = self._make_paths()
        self._seed_healthy_state(paths, chromium_ok=True)

        for payload in (b"\xff\xfe\x00bad", b"[1, 2]"):

            def _bad_deep_runner(
                cmd: Sequence[str],
                env: Optional[Mapping[str, str]],
                cwd: Optional[Path],
                timeout_sec: float,
                _payload: bytes = payload,
            ) -> env_setup.CmdResult:
                if "--out-json" in cmd:
                    Path(cmd[list(cmd).index("--out-json") + 1]).write_bytes(_payload)
                    return env_setup.CmdResult(0, "", "")
                return self._healthy_probe_runner()(cmd, env, cwd, timeout_sec)

            with self.subTest(payload=payload):
                rep = env_setup.check_environment(
                    paths=paths,
                    platform_info=env_setup.PlatformInfo("darwin", "arm64"),
                    deep=True,
                    runner=_bad_deep_runner,
                )
                self.assertEqual(rep.exit_code, 1)
                self.assertTrue(any(i.startswith("BROKEN: deep smoke") for i in rep.issues), msg=rep.issues)

if __name__ == "__main__":
    unittest.main()
