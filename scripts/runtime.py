#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
运行时能力探测 · 按「能力」而非硬编码路径找解释器。

背景：本机 Whisper 在 Python 3.12、RapidOCR 在 Python 3.13，两者依赖互不重叠；
硬编码绝对路径会让 skill 换台机器就废。本模块扫描候选解释器，逐个试探能否
import 目标模块，输出 runtime.json 缓存，供上层脚本编排。

用法：
  python runtime.py --json            # 打印探测结果（stdout 只有 JSON）
  python runtime.py --write <path>    # 写缓存文件
  python runtime.py --role asr        # 只输出该角色的解释器路径
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# 需要探测的「能力角色」：角色名 -> 必须能 import 的模块
ROLES = {
    "asr": ("faster_whisper",),
    "ocr": ("rapidocr_onnxruntime", "PIL", "numpy"),
    "fusion": (),  # 纯标准库，任意 Python 3.9+ 均可
}


def candidate_pythons() -> list[str]:
    """收集候选解释器：当前解释器 + PATH + py -0p + 常见安装位置。"""
    found: list[str] = []

    def add(p: str | None):
        if p and p not in found:
            p = str(Path(p).resolve()) if Path(p).is_absolute() else p
            if p not in found:
                found.append(p)

    # Windows 官方 launcher：py -0p 列出的是真实解释器路径，优先加入
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["py", "-0p"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10,
            ).stdout
            for line in out.splitlines():
                line = line.strip()
                if line.endswith("python.exe") or line.endswith("python3.exe"):
                    add(line.split()[-1])
        except (OSError, subprocess.SubprocessError):
            pass

    add(sys.executable)
    # 注意：不要把 Windows launcher(py.exe) 当解释器——它转发到默认版本，
    # 在子进程里传参有歧义，且 --version 返回的是 launcher 自己。
    for name in ("python", "python3"):
        p = shutil.which(name)
        if p and Path(p).name.lower() not in ("py.exe", "py"):
            add(p)

    # 常见安装根（跨机器时也能覆盖到）
    home = Path.home()
    patterns = [
        home / "AppData/Local/Programs/Python",
        home / ".workbuddy/binaries/python/versions",
        home / ".workbuddy/binaries/python/envs",
        home / "AppData/Roaming/uv/python",
    ]
    for root in patterns:
        if not root.exists():
            continue
        for exe in root.rglob("python.exe"):
            add(str(exe))
        for exe in root.rglob("python"):
            if os.name != "nt":
                add(str(exe))

    return found[:24]  # 上限，避免极端环境扫描过久


# 用真实 import 验证，而非 find_spec：onnxruntime/ctranslate2 常出现
# 「文件在但 DLL 加载失败」，find_spec 会误判为可用。
PROBE = (
    "import importlib;"
    "mods={mods!r};"
    "[importlib.import_module(m) for m in mods];"
    "print('OK')"
)


def probe(exe: str, mods: tuple[str, ...], timeout: int = 20) -> bool:
    if not mods:  # fusion 纯标准库
        return True
    code = PROBE.format(mods=list(mods))
    try:
        r = subprocess.run(
            [exe, "-c", code], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        return r.returncode == 0 and "OK" in r.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def version_of(exe: str) -> str:
    try:
        r = subprocess.run(
            [exe, "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=8,
        )
        return (r.stdout or r.stderr).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def detect_node() -> dict:
    exe = shutil.which("node")
    if not exe:
        return {"available": False, "path": None, "version": None}
    try:
        r = subprocess.run(
            [exe, "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=8,
        )
        v = r.stdout.strip().lstrip("v")
        major = int(v.split(".")[0]) if v else 0
        return {"available": major >= 22, "path": exe,
                "version": v, "reason": None if major >= 22 else f"需要 Node>=22，当前 {v}"}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"available": False, "path": exe, "version": None, "reason": "版本探测失败"}


def detect() -> dict:
    pythons = candidate_pythons()
    result: dict = {
        "node": detect_node(),
        "ffmpeg": {"available": bool(shutil.which("ffmpeg")), "path": shutil.which("ffmpeg")},
        "asr": {"available": False, "path": None, "version": None},
        "ocr": {"available": False, "path": None, "version": None},
        "fusion": {"available": True, "path": sys.executable, "version": version_of(sys.executable)},
        "scanned": len(pythons),
    }
    # 为每个角色找第一个满足能力的解释器；一个解释器可身兼多角色
    for exe in pythons:
        if not Path(exe).exists():
            continue
        for role in ("asr", "ocr"):
            if result[role]["available"]:
                continue
            if probe(exe, ROLES[role]):
                result[role] = {"available": True, "path": exe, "version": version_of(exe)}
    # 若 OCR/ASR 都没专属解释器，fusion 退回当前解释器（结论：只能跑 L0/L1）
    return result


def capabilities(d: dict) -> dict:
    """推导当前环境能跑到哪一层，供优雅降级决策。"""
    l0 = d["node"]["available"]
    l2 = d["asr"]["available"] and d["ocr"]["available"] and d["ffmpeg"]["available"]
    l3 = l2  # 融合依赖双路产物
    if not l0:
        level = "none"
    elif not l2:
        level = "L1"  # 零依赖：互动数据 + 元数据 + API 字幕轨
    else:
        level = "L3"
    return {"level": level, "l0": l0, "l2_download": l2, "l3_fusion": l3,
            "note": "缺 ASR/OCR 组件时自动降级为 L0/L1 零依赖模式，不报错中断"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true", help="stdout 输出完整探测 JSON")
    ap.add_argument("--write", metavar="PATH", help="写入 runtime.json 缓存")
    ap.add_argument("--role", choices=["asr", "ocr", "fusion", "node"], help="只输出该角色路径")
    ap.add_argument("--refresh", action="store_true", help="忽略缓存重新探测")
    args = ap.parse_args()

    cache = Path(args.write) if args.write else Path(__file__).with_name("runtime.json")
    if args.role:
        d = detect()
        if args.role == "node":
            print(d["node"]["path"] or "")
        else:
            print(d[args.role]["path"] or "")
        return

    d = detect()
    d["capabilities"] = capabilities(d)
    payload = json.dumps(d, ensure_ascii=False, indent=2)
    if args.write:
        cache.write_text(payload, encoding="utf-8")
    if args.json or not args.write:
        print(payload)


if __name__ == "__main__":
    main()
