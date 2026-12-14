"""Engine orchestrator managing multi-process compilation tasks and cache sync.

This module provides robust concurrency models, process isolation, and thread-safe
caching invariants for compiling Android ARM64/x86-64 objects.
"""
from __future__ import annotations
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from collections import deque
from pathlib import Path

import link_stage
from cache_compat import (
    GIB,
    atomic_json,
    available_ram,
    can_launch,
    compile_one,
    digest,
    dependencies_valid,
    header_digest,
    is_elf_object,
    private,
    units,
)
from resource_control import LiveControl, ProcessRegistry, hardware
from targeting import fingerprint, flags_for, overrides_for


def event(kind, **fields):
    """Emit structured JSON telemetry event for build progress and orchestration."""
    print(json.dumps({'event': kind, **fields}, ensure_ascii=True), flush=True)


def _read_log_tail(log_path: Path, max_chars: int = 400) -> str | None:
    """Safely read tail of compiler error logs with size capping."""
    try:
        text = log_path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    tail = '\n'.join(lines[-5:])
    if len(tail) > max_chars:
        tail = '…' + tail[-(max_chars - 1) :]
    return tail


def plan(c):
    """Validate build plan parameters, check toolchain invariants, and discover compilation units."""
    src = Path(c['source']).resolve()
    out = private(Path(c['output']))
    ndk = Path(c['ndk']).resolve()
    includes = [Path(s).resolve() for s in c.get('includes', []) if s.strip()]
    gos = bool(c.get('gos'))
    track = c.get('track_dependencies', False)
    if type(track) is not bool or (track and gos):
        raise ValueError('Strict dependency tracking requires a generic profile and a boolean setting.')
    if not src.is_dir() or not ndk.is_dir():
        raise ValueError('Source or NDK folder does not exist.')
    if any(not p.is_dir() for p in includes):
        raise ValueError('One or more include folders do not exist.')
    if any(out == p or p in out.parents or out in p.parents for p in [src, ndk, *includes]):
        raise ValueError('Output must be separate from input and NDK folders.')
    if gos:
        if len(includes) != 1:
            raise ValueError('Legacy profile needs exactly the runtime include directory.')
        sources = units(src)
        for h in ('recomp_ctx.h', 'recomp_bridge.h', 'recomp_eh.h'):
            if not (includes[0] / h).is_file():
                raise ValueError('Missing runtime header: ' + h)
        for h in ('recomp_decls.h', 'recomp_simd.h'):
            if not (src / h).is_file():
                raise ValueError('Missing generated header: ' + h)
    else:
        sources = sorted(
            {
                p
                for ext in ('*.cpp', '*.cc', '*.cxx', '*.c')
                for p in (src.rglob(ext) if c.get('recursive') else src.glob(ext))
                if p.is_file()
            }
        )
        if not sources:
            raise ValueError('No C or C++ sources found.')
        if len({p.stem.casefold() for p in sources}) != len(sources):
            raise ValueError(
                'Duplicate source basenames. Choose a narrower source folder or rename conflicting units in your own project.'
            )
    reserved = {'safe_status', 'object_manifest', 'unit_timings', 'link_status', 'link'}
    if any(p.stem.casefold() in reserved for p in sources):
        raise ValueError('Source basename conflicts with reserved BuildForge metadata or log.')
    host = (
        'windows-x86_64'
        if os.name == 'nt'
        else 'linux-x86_64'
        if sys.platform.startswith('linux')
        else 'darwin-x86_64'
    )
    tool = ndk / 'toolchains' / 'llvm' / 'prebuilt' / host
    compiler = tool / 'bin' / ('clang++.exe' if os.name == 'nt' else 'clang++')
    sysroot = tool / 'sysroot'
    if not compiler.is_file() or not sysroot.is_dir():
        raise ValueError('NDK compiler/sysroot not found.')
    api = int(c['api'])
    opt = str(c['opt'])
    workers = int(c['workers'])
    reserve = float(c['reserve'])
    headroom = float(c['headroom'])
    if (
        not 21 <= api <= 35
        or opt not in ('0', '1', '2')
        or not 1 <= workers <= 64
        or not 2 <= reserve <= 100
        or not 1 <= headroom <= 50
    ):
        raise ValueError('Invalid build configuration parameters.')
    return {
        'sources': sources,
        'compiler': compiler,
        'sysroot': sysroot,
        'host': host,
        'api': api,
        'opt': opt,
        'workers': workers,
        'reserve': reserve,
        'headroom': headroom,
        'includes': includes,
        'gos': gos,
        'track': track,
    }
