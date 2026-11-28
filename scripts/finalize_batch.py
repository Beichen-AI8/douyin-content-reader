#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量成品编排：把已回填裁决的各视频目录，批量跑回填 + 排版。

前置链路（攒批裁决仍需 AI/人，本脚本不调模型）：
  batch.py → _批次存疑清单.json → [AI 裁决 → adjudication.json]
  → apply_batch_adjudication.py → 各目录 adjudication.json
  → finalize_batch.py（本脚本）→ 干净稿_排版.md

状态分支（单条隔离，一条失败不中断其余）：
  - 有 adjudication.json          → finalize_transcript.py + typeset.py   [full]
  - 无裁决且 doubt.json.count==0  → 仅 typeset.py（融合稿即正文）        [typeset-only]
  - 无裁决且存在存疑              → 跳过，提示先跑 apply_batch_adjudication.py
  - 无 融合稿.txt                 → 跳过（提取/融合未完成或失败）

规则文件优先级：各目录的 clean_rules.json（视频专属） > --rules（全局） > 不加载。
--no-rules 可完全禁用。

用法：
  python scripts/finalize_batch.py <out_dir> [--dry-run] [--rules <file>] [--no-rules]
         [--no-insert] [--no-concat] [--unsafe-concat] [--timeout 120]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
VIDEO_DIR_RE = re.compile(r"^\d{8,}$")


def read_doubt_count(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return int(d.get("count", len(d.get("items", []))))
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return 0


def parse_summary(raw: str) -> dict:
    """子进程 stdout 按低 token 契约只输出一行摘要 JSON；解析失败不致命。"""
    try:
        obj = json.loads(raw.strip().splitlines()[-1])
        return obj if isinstance(obj, dict) else {"raw": raw.strip()[:200]}
    except (json.JSONDecodeError, IndexError, AttributeError):
        return {"raw": raw.strip()[:200]}


def call(argv: list[str], timeout: int) -> tuple[bool, dict]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        out = parse_summary(p.stdout or p.stderr or "")
        out["exit"] = p.returncode
        return p.returncode == 0 and out.get("ok", True) is not False, out
    except subprocess.TimeoutExpired:
        return False, {"error": f"超时 {timeout}s"}
    except OSError as e:
        return False, {"error": str(e)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--dry-run", action="store_true", help="只判断状态、不执行脚本")
    ap.add_argument("--rules", default=None, help="全局规则文件（本地 clean_rules.json 优先）")
    ap.add_argument("--no-rules", action="store_true", help="完全不加载校对规则")
    ap.add_argument("--no-insert", action="store_true")
    ap.add_argument("--no-concat", action="store_true")
    ap.add_argument("--unsafe-concat", action="store_true")
    ap.add_argument("--timeout", type=int, default=120, help="单条脚本超时（秒）")
    args = ap.parse_args()

    out_dir = Path(args.out_dir).resolve()
    if not out_dir.is_dir():
        print(json.dumps({"ok": False, "error": f"目录不存在: {out_dir}"}, ensure_ascii=False))
        return 1
    global_rules = Path(args.rules).resolve() if args.rules else None
    if global_rules and not global_rules.exists():
        print(json.dumps({"ok": False, "error": f"规则文件不存在: {global_rules}"}, ensure_ascii=False))
        return 1

    dirs = sorted(p for p in out_dir.iterdir() if p.is_dir() and VIDEO_DIR_RE.match(p.name))
    results = []
    for d in dirs:
        fused = d / "融合稿.txt"
        adj = d / "adjudication.json"
        count = read_doubt_count(d / "doubt.json")

        # 图文笔记走另一条链：没有融合稿与裁决，只有逐页 OCR → 排版
        if (d / "note_pages.jsonl").exists():
            if (d / "图文笔记_排版.md").exists():
                results.append({"videoId": d.name, "status": "skip", "reason": "already-done",
                                "hint": "图文笔记_排版.md 已存在"})
                continue
            if args.dry_run:
                results.append({"videoId": d.name, "status": "dry-run", "mode": "note"})
                continue
            ok, summary = call([sys.executable, str(SCRIPT_DIR / "typeset_note.py"), str(d)], args.timeout)
            results.append({"videoId": d.name, "status": "ok" if ok else "failed", "mode": "note",
                            "steps": [{"step": "typeset_note", "ok": ok, **summary}]})
            continue

        if not fused.exists():
            results.append({"videoId": d.name, "status": "skip", "reason": "no-fused",
                            "hint": "提取/融合未完成或失败；图文笔记请确认已跑 ocr_note_images.py"})
            continue
        if not adj.exists() and count > 0:
            results.append({"videoId": d.name, "status": "skip",
                            "reason": "pending-adjudication", "doubtful": count,
                            "hint": "先跑 apply_batch_adjudication.py 回填裁决"})
            continue

        mode = "full" if adj.exists() else "typeset-only"
        plan = {"videoId": d.name, "status": "planned", "mode": mode,
                "doubtful": count, "steps": []}

        rules_path = None
        if not args.no_rules:
            local_rules = d / "clean_rules.json"
            if local_rules.exists():
                rules_path = local_rules
            elif global_rules:
                rules_path = global_rules
        if args.dry_run:
            plan["status"] = "dry-run"
            plan["rules"] = str(rules_path) if rules_path else None
            results.append(plan)
            continue

        if mode == "full":
            argv = [sys.executable, str(SCRIPT_DIR / "finalize_transcript.py"), str(d)]
            if rules_path:
                argv += ["--rules", str(rules_path)]
            if args.no_insert:
                argv.append("--no-insert")
            if args.no_concat:
                argv.append("--no-concat")
            if args.unsafe_concat:
                argv.append("--unsafe-concat")
            ok, summary = call(argv, args.timeout)
            plan["steps"].append({"step": "finalize", "ok": ok, **summary})
            if not ok:
                plan["status"] = "failed"
                results.append(plan)
                continue

        ok, summary = call([sys.executable, str(SCRIPT_DIR / "typeset.py"), str(d)], args.timeout)
        plan["steps"].append({"step": "typeset", "ok": ok, **summary})
        plan["status"] = "ok" if ok else "failed"
        results.append(plan)

    report = out_dir / "_batch_finalize.json"
    if not args.dry_run:
        report.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print(json.dumps({
        "ok": True, "totalDirs": len(dirs), "counts": counts,
        "dryRun": args.dry_run, "reportPath": str(report), "items": results,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
