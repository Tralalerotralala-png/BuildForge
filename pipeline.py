"""Generic resumable multi-stage build pipeline, toolchain detection, and bottleneck analytics.

Handles discovery of Android NDKs, SDK build tools, compiler toolchains, and orchestrates
concurrent multi-process compilation pipelines with resilient error recovery.
"""
from __future__ import annotations

import concurrent.futures as cf
import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from cache_compat import GIB, atomic_json, available_ram, digest
from elf_compat import compatible_page_sizes
from resource_control import Budget, hardware


_DIAG_RE = re.compile(
    r"^(?P<file>[^:
]+):(?P<line>\d+)(?::\d+)?:\s*(?P<severity>fatal error|error|warning|note):\s*(?P<message>.+)$"
)
_LD_UNDEF_RE = re.compile(r"undefined symbol:\s*(.+)$")


def detect_ndk_paths() -> list[Path]:
    """Return discovered Android NDK root paths in priority order."""
    candidates: list[Path] = []
    for key in ("ANDROID_NDK_HOME", "ANDROID_NDK_ROOT", "NDK_HOME"):
        val = os.environ.get(key)
        if val:
            candidates.append(Path(val))
    sdk = Path(
        os.environ.get("ANDROID_SDK_ROOT")
        or os.environ.get("ANDROID_HOME")
        or Path.home() / "AppData" / "Local" / "Android" / "Sdk"
    )
    if (sdk / "ndk").is_dir():
        candidates.extend(sorted((sdk / "ndk").iterdir(), reverse=True))
    candidates.append(sdk / "ndk-bundle")
    if os.name == "nt":
        for pf in {os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")}:
            if not pf:
                continue
            hub = Path(pf) / "Unity" / "Hub" / "Editor"
            if hub.is_dir():
                for ed in sorted(hub.iterdir(), reverse=True):
                    candidates.append(ed / "Editor" / "Data" / "PlaybackEngines" / "AndroidPlayer" / "NDK")
    seen: set[str] = set()
    valid: list[Path] = []
    for p in candidates:
        try:
            rp = str(p.resolve())
        except OSError:
            continue
        if rp in seen:
            continue
        if (p / "toolchains" / "llvm" / "prebuilt").is_dir():
            seen.add(rp)
            valid.append(p)
    return valid


def _find_exe(name: str, extra_dirs: list[Path] | None = None) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for d in extra_dirs or []:
        if not d.is_dir():
            continue
        for cand in (d / name, d / f"{name}.exe", d / f"{name}.bat", d / f"{name}.cmd"):
            if cand.is_file():
                return str(cand)
    return None


def _probe_version(exe: str | None, args: tuple[str, ...] = ("--version",)) -> str | None:
    if not exe:
        return None
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        out = subprocess.check_output(
            [exe, *args], stderr=subprocess.STDOUT, timeout=10, creationflags=creationflags
        )
        lines = [ln.strip() for ln in out.decode(errors="replace").splitlines() if ln.strip()]
        return lines[0][:200] if lines else None
    except (OSError, subprocess.SubprocessError):
        return None


def detect_toolchains() -> dict[str, Any]:
    """Automatically detect local C++/Android/Java/packaging toolchains and hardware."""
    llvm_dirs = [Path(r"C:\Program Files\LLVM\bin")] if os.name == "nt" else [Path("/usr/bin"), Path("/usr/local/bin")]
    unity_jdk_dirs: list[Path] = []
    unity_bt_dirs: list[Path] = []
    unity_pt_dirs: list[Path] = []
    if os.name == "nt":
        hub = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Unity" / "Hub" / "Editor"
        if hub.is_dir():
            for ed in sorted(hub.iterdir(), reverse=True):
                ap = ed / "Editor" / "Data" / "PlaybackEngines" / "AndroidPlayer"
                if (ap / "OpenJDK" / "bin").is_dir():
                    unity_jdk_dirs.append(ap / "OpenJDK" / "bin")
                if (ap / "SDK" / "build-tools").is_dir():
                    unity_bt_dirs.extend(sorted((ap / "SDK" / "build-tools").iterdir(), reverse=True))
                if (ap / "SDK" / "platform-tools").is_dir():
                    unity_pt_dirs.append(ap / "SDK" / "platform-tools")
    sdk = Path(
