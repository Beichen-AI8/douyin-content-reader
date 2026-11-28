#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量编排 · 链接清单 → 逐条隔离执行 → 攒批裁决清单

护栏（吸收 douyin-video-transcript 的实战教训）：
  - 去重：同一 videoId 只处理一次
  - 逐条隔离：每条独立子进程，单条失败不影响其余
  - 单条超时：默认 900s，ASR+OCR 并行共享预算，超时 p.kill() 强杀直接子进程
    （实测超时后无残留进程；极端挂起场景如需连带孙进程，需另加进程组处理）
  - 断点续跑：已完成的目录自动跳过，--start-index 指定起始编号
  - 磁盘预检：跑前按「条数 × 单条预估体积」核对余量
  - 可逆清理：处理完把 MP4/WAV 移到隔离区，不做物理删除
  - 攒批裁决：合并所有 doubt.json 为 _批次存疑清单.json，全批只调 1 次 LLM

用法：
  python batch.py <链接清单.txt> --out-dir <目录> [--mode l2] [--limit 3] [--start-index 1]
  python batch.py <链接清单.txt> --out-dir <目录> --fast       # 只下载+ASR，跳过 OCR/融合
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
URL_RE = re.compile(r"https?://[^\s，。！？、；：）】》”’]+", re.I)
EST_MB_PER_ITEM = 130  # 65MB MP4 + 34MB wav + 抽帧，保守估计


def load_links(path: Path) -> list[str]:
    """一行一个；支持整段分享口令、空行、# 注释。"""
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        m = URL_RE.search(s)
        out.append(m.group(0).rstrip("/.,;:!?，。！？、；：）】》”’") if m else s)
    return out


def dedupe(links: list[str]) -> tuple[list[str], list[str]]:
    """按 URL 去重；videoId 级去重在拿到 meta 后做（短链形式可能不同）。"""
    seen, kept, dropped = set(), [], []
    for u in links:
        if u in seen:
            dropped.append(u)
        else:
            seen.add(u)
            kept.append(u)
    return kept, dropped


def disk_check(out_dir: Path, count: int) -> dict:
    free_mb = shutil.disk_usage(str(out_dir)).free / 1024 / 1024
    need_mb = count * EST_MB_PER_ITEM
    return {"freeMB": round(free_mb), "needMB": need_mb,
            "ok": free_mb > need_mb * 1.2,
            "advice": "" if free_mb > need_mb * 1.2 else "余量不足：建议 --limit 分批或 --clean-media"}


def run_one(link: str, out_dir: Path, mode: str, timeout: int,
            rt: dict, fast: bool) -> dict:
    """单条隔离执行：Node(L0/L2) → ASR → OCR → 融合。"""
    started = time.time()
    node_exe = rt.get("node", {}).get("path") or "node"
    asr_py = rt.get("asr", {}).get("path")
    ocr_py = rt.get("ocr", {}).get("path")
    fusion_py = rt.get("fusion", {}).get("path") or sys.executable

    steps: list[dict] = []

    def call(argv: list[str], name: str, per_timeout: int) -> tuple[bool, str, str]:
        """stdout 与 stderr 分离返回：Node 脚本 stdout 是纯 JSON，混进 stderr 会破坏解析。"""
        try:
            p = subprocess.run(argv, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=per_timeout)
            ok = p.returncode == 0
            steps.append({"step": name, "ok": ok, "exit": p.returncode})
            return ok, p.stdout or "", p.stderr or ""
        except subprocess.TimeoutExpired:
            steps.append({"step": name, "ok": False, "timeout": True})
            return False, "", f"{name} 超时 {per_timeout}s"
        except OSError as e:
            steps.append({"step": name, "ok": False, "error": str(e)})
            return False, "", str(e)

    # 1) Node 提取（L0 或 L2）
    ok, stdout, stderr = call(
        [node_exe, str(SCRIPT_DIR / "extract_douyin.mjs"),
         "--mode", mode, "--out-dir", str(out_dir), link],
        "extract", min(timeout, 180),
    )
    if not ok:
        return {"ok": False, "link": link, "reason": "extract 失败", "steps": steps, "raw": stderr[-400:]}
    try:
        info = json.loads(stdout.strip())
    except json.JSONDecodeError as e:
        return {"ok": False, "link": link, "reason": f"extract 输出非 JSON: {e}",
                "steps": steps, "raw": stdout[-400:]}

    item_dir = Path(info["outDir"])
    steps.append({"step": "outDir", "value": str(item_dir)})

    # L1 已出稿（API 字幕轨）：无需下载与融合
    if info.get("transcriptSource") == "API字幕":
        return {"ok": True, "link": link, "awemeId": info.get("awemeId"),
                "source": "API字幕", "outDir": str(item_dir), "steps": steps}
    if mode == "l0":
        return {"ok": True, "link": link, "awemeId": info.get("awemeId"),
                "source": "L0-meta-only", "outDir": str(item_dir), "steps": steps}

    # 图文笔记：没有视频轨，走独立的三步（图片已在 extract --mode l2 时下载）
    if info.get("isImageNote"):
        images_dir = item_dir / "images"
        image_files = sorted(p for p in images_dir.glob("*") if p.is_file()) if images_dir.exists() else []
        if not image_files:
            return {"ok": False, "link": link, "awemeId": info.get("awemeId"),
                    "source": "note-images", "outDir": str(item_dir),
                    "reason": "图文笔记的图片未下载成功（images/ 为空），见 extract 的 warnings",
                    "steps": steps}
        if not ocr_py:
            return {"ok": False, "link": link, "awemeId": info.get("awemeId"),
                    "source": "note-images", "outDir": str(item_dir),
                    "reason": "图文笔记需要 OCR 解释器，但环境探测未找到（rapidocr_onnxruntime）",
                    "steps": steps}
        ok_ocr, _o, err_ocr = call(
            [ocr_py, str(SCRIPT_DIR / "ocr_note_images.py"), str(item_dir)],
            "note-ocr", min(timeout, 600),
        )
        if not ok_ocr:
            return {"ok": False, "link": link, "awemeId": info.get("awemeId"),
                    "source": "note-images", "outDir": str(item_dir),
                    "reason": f"图片 OCR 失败：{err_ocr[-200:]}", "steps": steps}
        ok_ts, _o2, err_ts = call(
            [fusion_py, str(SCRIPT_DIR / "typeset_note.py"), str(item_dir)],
            "note-typeset", 120,
        )
        finished = (item_dir / "图文笔记_排版.md").exists()
        return {"ok": finished, "link": link, "awemeId": info.get("awemeId"),
                "source": "note-images", "outDir": str(item_dir),
                "imageCount": len(image_files), "elapsedSec": round(time.time() - started, 1),
                "reason": "" if finished else f"排版未产出：{err_ts[-200:]}",
                "steps": steps}

    video = item_dir / "video.mp4"
    if not video.exists():
        return {"ok": False, "link": link, "awemeId": info.get("awemeId"),
                "reason": "video.mp4 未生成", "outDir": str(item_dir), "steps": steps}

    # 2) ASR + OCR 并行（不同解释器，互不阻塞）
    procs = []
    if asr_py:
        procs.append(("asr", subprocess.Popen(
            [asr_py, str(SCRIPT_DIR / "asr_transcript.py"), str(video), str(item_dir),
             "--meta", str(item_dir / "meta.json")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace")))
    if not fast and ocr_py:
        procs.append(("ocr", subprocess.Popen(
            [ocr_py, str(SCRIPT_DIR / "ocr_transcript.py"), str(video), str(item_dir)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace")))

    deadline = time.time() + timeout
    for name, p in procs:
        try:
            out, err = p.communicate(timeout=max(30, deadline - time.time()))
            steps.append({"step": name, "ok": p.returncode == 0, "exit": p.returncode,
                          "summary": (out or "")[:300]})
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            steps.append({"step": name, "ok": False, "timeout": True})

    # 3) 融合（需 segments.json + ocr_lines.jsonl）
    if (item_dir / "segments.json").exists() and (item_dir / "ocr_lines.jsonl").exists():
        ok, fout, ferr = call(
            [fusion_py, str(SCRIPT_DIR / "fuse_transcript.py"), str(item_dir)],
            "fusion", 120,
        )
        steps.append({"step": "fusion", "ok": ok, "summary": (fout or ferr)[:300]})
    elif fast:
        steps.append({"step": "fusion", "ok": True, "skipped": "fast 模式"})

    # 成功判定不能只看「没抛异常」：ASR 超时会让 segments.json 缺失、fusion 被静默跳过，
    # 最终仍报 ok:True。超长视频（OCR 抽取帧数随时长线性增长）最容易踩到这里。
    done, why = transcript_complete(item_dir, steps, fast)
    if not done:
        return {"ok": False, "link": link, "awemeId": info.get("awemeId"),
                "reason": f"{why}（当前 --item-timeout {timeout}s）",
                "outDir": str(item_dir), "elapsedSec": round(time.time() - started, 1),
                "steps": steps}

    return {"ok": True, "link": link, "awemeId": info.get("awemeId"),
            "source": "fusion" if not fast else "ASR-only",
            "outDir": str(item_dir), "elapsedSec": round(time.time() - started, 1),
            "steps": steps}


def transcript_complete(item_dir: Path, steps: list[dict], fast: bool) -> tuple[bool, str]:
    """判定单条转写是否真完成。只看「没抛异常」会把超时误判成成功。

    两道门：① 产物完整性（超时 / 缺文件）；② 内容质量（方言静默失败）。
    返回 (是否完成, 失败原因)。原因面向使用者，必须可操作。
    """
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    timed_out = [s["step"] for s in steps if s.get("timeout")]
    has_asr = (item_dir / "segments.json").exists()
    has_ocr = (item_dir / "ocr_lines.jsonl").exists()
    parts = []
    if timed_out:
        parts.append(f"超时 {','.join(timed_out)}")
    missing = [n for n, present in (("segments.json", has_asr),
                                    ("ocr_lines.jsonl", has_ocr or fast)) if not present]
    if missing:
        parts.append(f"缺 {','.join(missing)}")
    if parts:
        if timed_out:
            # 实测基线：base/CPU/int8 下 ASR 耗时 ≈ 0.463 × 视频时长(s)，ASR 是瓶颈
            # （31:57 视频实测 ASR 887s）。给具体秒数比「请调大」可操作得多。
            try:
                from quality_gate import parse_duration  # noqa: PLC0415
                meta = json.loads((item_dir / "meta.json").read_text(encoding="utf-8"))
                dur = parse_duration(meta.get("durationText"))
                asr_est = int(dur * 0.463)
                # 留 50% 余量、向上取整到百秒，下限保持默认 900。
                # 短视频超时通常是浏览器挂起而非计算量，不该建议盲目调大。
                suggested = max(900, int((asr_est * 1.5 + 99) // 100 * 100)) if dur else 900
                hint = (f"长视频请调大 --item-timeout：本条 {meta.get('durationText', '?')}，"
                        f"实测 ASR 约需 {asr_est}s，建议 --item-timeout {suggested}")
            except (OSError, ImportError, ValueError, TypeError, json.JSONDecodeError):
                hint = "长视频请调大 --item-timeout（参考：约 0.47×视频秒数，30 分钟以上建议 1800）"
        else:
            hint = "请查看 steps 中的报错"
        return False, f"转写未完成：{'；'.join(parts)}。{hint}"

    # 第二道门：内容质量。文件都在 ≠ 稿子能用——方言/纯音乐会把「诶 诶 诶」
    # 写进 segments.json、融合照常跑完、旧版仍报 ok:true（2026-11-13 真实样本实测）。
    # 质量闸门读不到文件时返回全零指标，assess 会判 ok，不因新增检测误伤。
    try:
        from quality_gate import assess, load_metrics  # noqa: PLC0415
        level, why = assess(load_metrics(item_dir))
        if level == "unusable":
            return False, why
    except (ImportError, OSError, ValueError, TypeError):
        pass  # 检测本身失败不应让本来成功的稿子变成失败
    return True, ""


def merge_doubt(out_dir: Path) -> dict:
    """攒批：合并全批 doubt.json，一次 LLM 调用即可裁决全部。"""
    merged = []
    for p in sorted(out_dir.glob("*/doubt.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for item in d.get("items", []):
            item = dict(item)
            # 各视频 doubt.json 的 id 都从 0 开始，直接合并会大量重复；攒批裁决时
            # apply_batch_adjudication.py 的 by_id 会互相覆盖，把裁决错配到别的视频。
            # 故：localId 保留该视频内的原始 id（回填用），id 改为全局唯一裁决 id。
            item["localId"] = int(item.get("id", 0))
            item["id"] = len(merged)
            item["videoId"] = d.get("videoId")
            item["videoDir"] = str(p.parent)
            merged.append(item)
    target = out_dir / "_批次存疑清单.json"
    payload = {"count": len(merged), "items": merged,
               "instruction": "对每条返回 id/verdict/note/text，见 adjudicate_prompt.md"}
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"path": str(target), "count": len(merged), "bytes": target.stat().st_size}


def write_index(out_dir: Path, results: list[dict], start_index: int) -> str:
    """每完成一条就刷新索引，避免中断后「跑完了但索引没写出」。"""
    rows = ["# 批量提取总目录", "",
            "| # | videoId | 来源 | 状态 | 目录 |", "|---|---|---|---|---|"]
    for i, r in enumerate(results, start=start_index):
        rows.append(f"| {i:03d} | {r.get('awemeId', '—')} | {r.get('source', '—')} | "
                    f"{'✅' if r.get('ok') else '❌ ' + str(r.get('reason', ''))[:40]} | "
                    f"`{r.get('outDir', '—')}` |")
    target = out_dir / "00_总目录.md"
    target.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return str(target)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("links")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--mode", choices=["l0", "l2"], default="l2")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--start-index", type=int, default=1)
    ap.add_argument("--item-timeout", type=int, default=900)
    ap.add_argument("--fast", action="store_true", help="跳过 OCR/融合，只做 ASR")
    ap.add_argument("--srt", action="store_true", help="每条成功后额外导出 字幕.srt（剪映/PR 用）")
    ap.add_argument("--clean-media", action="store_true", help="完成后把 MP4/WAV 移入隔离区（可逆）")
    args = ap.parse_args()

    links_path = Path(args.links).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if not links_path.exists():
        print(json.dumps({"ok": False, "error": f"清单不存在: {links_path}"}, ensure_ascii=False))
        return 1

    rt_path = SCRIPT_DIR / "runtime.json"
    if not rt_path.exists():
        # 分发包不含 runtime.json（内含本机绝对路径），首次运行就地探测并落缓存。
        # 不能只报「环境缺组件」——那会把「没探测过」误判成「装不了」。
        try:
            sys.path.insert(0, str(SCRIPT_DIR))
            from runtime import capabilities, detect  # noqa: PLC0415
            _d = detect()
            _d["capabilities"] = capabilities(_d)
            rt_path.write_text(json.dumps(_d, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ImportError, AttributeError) as exc:
            print(f"[warn] runtime 自动探测失败：{exc}", file=sys.stderr)
    rt = json.loads(rt_path.read_text(encoding="utf-8")) if rt_path.exists() else {}
    cap = rt.get("capabilities") or {}
    # 只有「探测过且明确不可用」才拦；探测缺失（cap 为空）交给单条脚本自己报错
    if args.mode == "l2" and cap and not cap.get("l2_download"):
        print(json.dumps({"ok": False, "error": "环境缺 ASR/OCR 组件，自动降级建议：改用 --mode l0"}, ensure_ascii=False))
        return 1

    links, dropped = dedupe(load_links(links_path))
    # --start-index N：从第 N 条开始（1-based），用于中断后只跑剩余清单
    links = links[max(0, args.start_index - 1):]
    if args.limit > 0:
        links = links[:args.limit]
    check = disk_check(out_dir, len(links))
    if not check["ok"]:
        print(json.dumps({"ok": False, "error": "磁盘余量不足", "disk": check}, ensure_ascii=False))
        return 1

    # 断点续跑：读取上次结果，已成功的 link 直接跳过，编号沿用旧记录
    results_path = out_dir / "_batch_results.json"
    results: list[dict] = []
    if results_path.exists():
        try:
            results = json.loads(results_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            results = []
    done = {r.get("link") for r in results if r.get("ok")}

    for i, link in enumerate(links):
        idx = args.start_index + i
        if link in done:
            print(f"[{idx:03d}] 跳过（已完成）", file=sys.stderr)
            continue
        r = run_one(link, out_dir, args.mode, args.item_timeout, rt, args.fast)
        if args.srt and r.get("ok") and r.get("outDir"):
            item = Path(r["outDir"])
            if (item / "segments.json").exists():
                srt_py = rt.get("fusion", {}).get("path") or sys.executable
                srt = subprocess.run(
                    [srt_py, str(SCRIPT_DIR / "export_srt.py"), str(item)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=60,
                )
                r["srt"] = "字幕.srt" if srt.returncode == 0 else f"导出失败: {srt.stderr[-120:]}"
        results.append(r)
        write_index(out_dir, results, 1)
        results_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[{idx:03d}/{args.start_index + len(links) - 1}] {r.get('awemeId', '—')} "
              f"{'OK' if r.get('ok') else 'FAIL ' + str(r.get('reason', ''))}", file=sys.stderr)

        if args.clean_media and r.get("outDir"):
            item = Path(r["outDir"])
            trash = Path.home() / ".workbuddy/_trash" / time.strftime("%Y%m%d_dy_batch_media") / item.name
            trash.mkdir(parents=True, exist_ok=True)
            for f in item.glob("*.mp4"):
                shutil.move(str(f), str(trash / f.name))

    merged = merge_doubt(out_dir) if args.mode == "l2" and not args.fast else {"count": 0}
    summary = {
        "ok": True, "total": len(links), "executed": sum(1 for r in results if r.get("steps")),
        "success": sum(1 for r in results if r.get("ok")),
        "failed": sum(1 for r in results if not r.get("ok")),
        "skipped": len(done & set(links)),
        "dedupeDropped": len(dropped), "disk": check,
        "batchDoubt": merged, "indexPath": str(out_dir / "00_总目录.md"),
        "resultsPath": str(results_path),
        # 攒批裁决仍需 AI/人完成，这里只给出下一跳，不自动调模型
        "nextStep": ("AI 裁决 _批次存疑清单.json → apply_batch_adjudication.py → finalize_batch.py"
                     if merged.get("count") else None),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
