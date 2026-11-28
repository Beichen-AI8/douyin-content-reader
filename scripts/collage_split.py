#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拼贴图自动切分 · 让每一格单独 OCR，而不是把并排的卡片串成一行

问题：图文笔记里常见「四套模板效果图」这类并排拼贴。整图 OCR 时，左右两张卡
在同一 y 高度的文字会被 group_lines 按 y 聚成同一行，结果是文字不丢但顺序全乱
（实测「极简蓝白文档卡」和「奶油信息卡」两个标题被拼成一行）。

思路：不依赖 OCR 返回值，直接在**像素层面**找分割线。以图像四边中位色为页面底色，
把「与底色接近」的像素视为空白，做递归 XY-cut（先横向后竖向），再合并同列相邻块，
最后校验「是否真的存在 ≥2 个有效列」——只有多列才判定为拼贴，避免把表格/多栏
正文误切成格子。

对外只有 detect_collage() 一个函数，返回 None 表示不是拼贴图。
"""
from __future__ import annotations

import numpy as np

# 与页面底色的最大通道差；卡片白(255) vs 页面浅灰(250) 差 5，会被判为「空白」，
# 这是期望行为——卡片内部的纯白不该干扰分割线检测。
BG_TOL = 10
# 空白带内的内容占比上限（低于此值算「空」）
EMPTY_RATIO = 0.02
# 切出来的子块最小边长；太小就不值得再切（也防止把单行文字切成一块）
MIN_CUT = 110
MAX_DEPTH = 6
# 判定「有效列」的门槛：该列累计高度 ≥ 图高 40%，宽度 ≥ 图宽 20%
COL_MIN_H = 0.40
COL_MIN_W = 0.20


def _bg_color(img: np.ndarray) -> np.ndarray:
    edge = np.concatenate([img[0, :], img[-1, :], img[:, 0], img[:, -1]])
    return np.median(edge, axis=0)


def _bands(proj: np.ndarray, min_len: int) -> list[tuple[int, int]]:
    """在内容占比投影里找连续「空」区间。贴边的区间是页边距，不算分割线。"""
    out, start, n = [], None, len(proj)
    for i, v in enumerate(proj):
        if v < EMPTY_RATIO:
            if start is None:
                start = i
        elif start is not None:
            if i - start >= min_len:
                out.append((start, i))
            start = None
    if start is not None and n - start >= min_len:
        out.append((start, n))
    return [(s, e) for s, e in out if s > 3 and e < n - 3]


def _xycut(mask: np.ndarray, box: tuple, depth: int = 0) -> list[tuple]:
    x1, y1, x2, y2 = box
    w, h = x2 - x1, y2 - y1
    if w < MIN_CUT * 2 or h < MIN_CUT * 2 or depth >= MAX_DEPTH:
        return [box]

    sub = mask[y1:y2, x1:x2]
    # 先横后竖：横跨全宽的标题必须优先切出去，否则竖切会把标题劈成两半
    for axis in (1, 0):
        proj = sub.mean(axis=axis)
        length = h if axis == 1 else w
        cands = _bands(proj, max(6, int(length * 0.004)))
        cands.sort(key=lambda b: b[0] - b[1])       # 最宽的空白带最可能是真分界
        for s, e in cands:
            mid = (s + e) // 2
            if mid < MIN_CUT or length - mid < MIN_CUT:
                continue
            if axis == 1:
                head, tail = sub[:mid], sub[mid:]
            else:
                head, tail = sub[:, :mid], sub[:, mid:]
            # 两侧都必须有实质内容，否则是切到了大片留白
            if head.mean() < 0.003 or tail.mean() < 0.003:
                continue
            if axis == 1:
                a, b = (x1, y1, x2, y1 + mid), (x1, y1 + mid, x2, y2)
            else:
                a, b = (x1, y1, x1 + mid, y2), (x1 + mid, y1, x2, y2)
            return _xycut(mask, a, depth + 1) + _xycut(mask, b, depth + 1)
    return [box]


def _merge_column_blocks(cells: list[tuple], H: int,
                         tol: int = 12, max_ratio: float = 0.55) -> list[tuple]:
    """把同一列里上下紧邻的碎块合回一张卡片。

    XY-cut 会在一张卡片内部继续切（卡片里有段落留白），切完是 4-5 个碎块。
    这些碎块左右边界完全一致、y 首尾相接，按 y 顺序 OCR 本来就是对的，
    合并只是为了让下游排版知道「这是一张卡」而不是四段话。

    max_ratio 是合并上限（默认图高 55%）：不加这条限制，2x2 拼贴的整列
    （两张卡叠起来 = 图高 90%+）会被并成一块，输出顺序退化成
    「左上+左下 → 右上+右下」，不符合「从左到右、从上到下」。
    """
    cells = sorted(cells, key=lambda c: (c[0], c[1]))
    merged: list[list] = []
    for x1, y1, x2, y2 in cells:
        hit = None
        for m in reversed(merged):
            if (abs(m[0] - x1) <= tol and abs(m[2] - x2) <= tol
                    and abs(m[3] - y1) <= tol
                    and max(m[3], y2) - m[1] <= H * max_ratio):
                hit = m
                break
        if hit is None:
            merged.append([x1, y1, x2, y2])
        else:
            hit[3] = max(hit[3], y2)
    return [tuple(m) for m in merged]


def _valid_columns(cells: list[tuple], W: int, H: int, tol: int = 12) -> list[dict]:
    cols: list[dict] = []
    for x1, y1, x2, y2 in sorted(cells, key=lambda c: c[0]):
        for col in cols:
            if abs(col["x1"] - x1) <= tol:
                col["cells"].append((x1, y1, x2, y2))
                col["x2"] = max(col["x2"], x2)
                break
        else:
            cols.append({"x1": x1, "x2": x2, "cells": [(x1, y1, x2, y2)]})
    return [c for c in cols
            if sum(b[3] - b[1] for b in c["cells"]) >= H * COL_MIN_H
            and (c["x2"] - c["x1"]) >= W * COL_MIN_W]


def detect_collage(img: np.ndarray) -> dict | None:
    """判断是否为并排拼贴图。是则返回切分结果，否则 None。

    判定条件（必须同时满足）：
      1. 递归切分后存在 ≥2 个「有效列」（累计高度 ≥ 图高 40%、宽 ≥ 图宽 20%）
      2. 每列至少有一块高度 ≥ 图高 20%（排除表格：表格的列分隔只在表格那一小段）
    """
    H, W = img.shape[:2]
    bg = _bg_color(img)
    diff = np.abs(img.astype(np.int16) - bg.astype(np.int16)).max(axis=2)
    mask = diff > BG_TOL

    cells = _xycut(mask, (0, 0, W, H))
    if len(cells) < 2:
        return None
    cells = _merge_column_blocks(cells, H)

    cols = _valid_columns(cells, W, H)
    if len(cols) < 2:
        return None
    for col in cols:
        if max(b[3] - b[1] for b in col["cells"]) < H * 0.20:
            return None

    ordered = sorted(cells, key=lambda c: (c[1], c[0]))
    boxes = []
    for i, (x1, y1, x2, y2) in enumerate(ordered, 1):
        boxes.append({
            "i": i, "box": [int(x1), int(y1), int(x2), int(y2)],
            "w": int(x2 - x1), "h": int(y2 - y1),
        })
    # 行列号只用于给用户读位置（第 2 行第 1 列），不参与排序
    xs = sorted({round(b["box"][0] / W, 3) for b in boxes})
    for b in boxes:
        b["col"] = xs.index(round(b["box"][0] / W, 3)) + 1
    ys_sorted = sorted({round(b["box"][1] / H, 3) for b in boxes})
    for b in boxes:
        b["row"] = ys_sorted.index(round(b["box"][1] / H, 3)) + 1

    return {
        "cols": len(cols),
        "count": len(boxes),
        "size": [int(W), int(H)],
        "boxes": boxes,
    }
