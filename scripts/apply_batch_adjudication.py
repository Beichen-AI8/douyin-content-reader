#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把「攒批一次裁决」的结果按 videoDir 拆分回填到各视频目录。

输入：
  <out_dir>/_批次存疑清单.json   batch.py merge_doubt() 产物（每条含 videoDir）
  <adjudication.json>           LLM 返回的数组，id 对应清单里的 id
输出：每个目录下 adjudication.json，随后逐目录调用 fuse_transcript.py 重算产物。

用法：
  python apply_batch_adjudication.py <out_dir> <adjudication.json>
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("adjudication")
    args = ap.parse_args()

    out_dir = Path(args.out_dir).resolve()
    merged_path = out_dir / "_批次存疑清单.json"
    adj_path = Path(args.adjudication).resolve()
    if not merged_path.exists():
        print(json.dumps({"ok": False, "error": f"缺少 {merged_path}"}, ensure_ascii=False))
        return 1
    if not adj_path.exists():
        print(json.dumps({"ok": False, "error": f"缺少 {adj_path}"}, ensure_ascii=False))
        return 1

    merged = json.loads(merged_path.read_text(encoding="utf-8"))
    items = merged.get("items", [])
    try:
        adj = json.loads(adj_path.read_text(encoding="utf-8"))
        if isinstance(adj, dict):
            adj = adj.get("items") or adj.get("results") or []
    except json.JSONDecodeError as e:
        print(json.dumps({"ok": False, "error": f"裁决文件非 JSON: {e}"}, ensure_ascii=False))
        return 1

    by_id = {int(r.get("id", -1)): r for r in adj if isinstance(r, dict)}
    # 攒批清单的 id 是「全局唯一裁决 id」；localId 是该视频 doubt.json 的原始 id。
    # 回填必须按 localId 写进各目录，fuse_transcript.py 才能对应上本地 doubt.json。
    # 旧清单没有 localId（单视频时组内顺序恰等于本地 id），按组内顺序兼容。
    grouped: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        vd = str(item.get("videoDir") or "")
        if not vd:
            continue
        gid = int(item.get("id", -1))
        row = by_id.get(gid, {"id": gid, "verdict": "keep_both", "note": "未裁决"})
        local_id = item.get("localId")
        if local_id is None:
            local_id = len(grouped[vd])
        grouped[vd].append({**row, "id": int(local_id)})

    results = []
    for vd, rows in grouped.items():
        target = Path(vd)
        if not target.exists():
            results.append({"videoDir": vd, "ok": False, "reason": "目录不存在"})
            continue
        local = target / "adjudication.json"
        local.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        p = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "fuse_transcript.py"), str(target),
             "--adjudication", str(local)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
        )
        results.append({"videoDir": vd, "ok": p.returncode == 0,
                        "items": len(rows), "summary": (p.stdout or p.stderr or "")[:200]})

    # 未裁决项会被当作 keep_both 静默放过。攒批清单的 id 是全局顺序分配的，
    # 脚本升级或重新跑 batch 都会重排，拿旧裁决套新清单就会整批错配 —— 必须显式告警。
    missing = [int(i.get("id", -1)) for i in items if int(i.get("id", -1)) not in by_id]

    out = {
        "ok": True, "totalItems": len(items), "adjudicated": len(by_id),
        "unadjudicated": len(missing), "dirs": len(grouped), "results": results,
    }
    if missing:
        out["warning"] = (f"清单 {len(items)} 条 / 裁决 {len(by_id)} 条不一致，"
                          f"{len(missing)} 条未裁决按 keep_both 处理："
                          "请确认裁决文件对应的是本次生成的 _批次存疑清单.json")
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
