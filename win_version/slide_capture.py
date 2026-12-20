#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""幻灯片 / 投影画面截取 + 手动区域设置的读取。由 board_capture.py 调用。

思路：
  · 一个"来源"= 画面里显示幻灯片的一块区域：手动框出的 PPT 区域，或者（没有手动区域、画面里也没有黑板时）整个画面。
  · 只在区域里判断"是不是换了一页"；存图存的是整个画面。
  · 一页显示期间只记着最近几帧稳定的画面，翻页（或区域消失、视频结束）时才存，
    所以逐条出现的动画存下来的是最完整的一版。
  · 存之前和【所有】已存的页比较：重复的不存；新的一页包含旧的一页且内容更多，就替换旧的；
    同一页出现在不同的显示区域（投影幕 / 全屏）时，只留更清楚的那张。
"""
import base64, json, os
from collections import deque

import cv2
import numpy as np

FP_W, FP_H = 640, 360          # 指纹图大小（区域统一缩放到这个尺寸）
GR, GC = 6, 8                  # 分块：6 行 × 8 列
SETTINGS_NAME = "区域设置.json"


def _ell(k):
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))


def _fmt(t):
    t = int(round(t))
    return f"{t // 3600:02d}-{t % 3600 // 60:02d}-{t % 60:02d}"


# ------------------------------------------------------------------ 区域设置
def find_settings(video, explicit=None):
    """视频用哪个区域设置文件：命令行指定的 > 视频旁边的「视频名.区域.json」> 视频文件夹里的「区域设置.json」。"""
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    d = os.path.dirname(os.path.abspath(video))
    stem = os.path.splitext(os.path.basename(video))[0]
    for p in (os.path.join(d, stem + ".区域.json"), os.path.join(d, SETTINGS_NAME)):
        if os.path.isfile(p):
            return p
    return None


def load_settings(path, frame_w, frame_h):
    """读取区域设置，坐标换算到当前视频的分辨率。返回 dict(layouts=[...]) 或 None。"""
    try:
        with open(path, encoding="utf-8") as f: cfg = json.load(f)
    except Exception as e:
        print(f"    区域设置文件读不了（{e}），改为自动识别。")
        return None
    layouts = []
    for i, L in enumerate(cfg.get("layouts", [])):
        fw, fh = L.get("frame_size") or cfg.get("frame_size") or [frame_w, frame_h]
        sx, sy = frame_w / float(fw), frame_h / float(fh)

        def conv(r):
            x0 = int(round(max(0, r["x"]) * sx)); y0 = int(round(max(0, r["y"]) * sy))
            x1 = int(round(min(fw, r["x"] + r["w"]) * sx)); y1 = int(round(min(fh, r["y"] + r["h"]) * sy))
            return x0, y0, max(1, x1 - x0), max(1, y1 - y0)

        boards = []
        for b in L.get("boards", []):
            x, y, w, h = conv(b)
            if w < 20 or h < 20: continue
            boards.append(dict(x=x, y=y, w=w, h=h, movable=bool(b.get("movable", False)),
                               count=int(max(1, min(5, b.get("count", 1)))), name=str(b.get("name") or "")))
        ppt = []
        for j, r in enumerate(L.get("ppt", [])):
            x, y, w, h = conv(r)
            if w < 40 or h < 30: continue
            ppt.append(dict(x=x, y=y, w=w, h=h, key=f"区域{i + 1}-{j + 1}"))
        thumb = None
        if L.get("thumb"):
            try:
                thumb = cv2.imdecode(np.frombuffer(base64.b64decode(L["thumb"]), np.uint8), cv2.IMREAD_GRAYSCALE)
            except Exception:
                thumb = None
        if boards or ppt:
            layouts.append(dict(boards=boards, ppt=ppt, thumb=thumb, name=L.get("name") or f"画面{i + 1}"))
    return dict(layouts=layouts, path=path) if layouts else None


def make_thumb(frame):
    g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    return cv2.resize(g, (64, 36), interpolation=cv2.INTER_AREA)


class LayoutMatcher:
    """判断当前画面是哪一种"画面布局"（教室机位 / 电脑画面 + 小窗 ……）。
    手动框的区域只在画面和框选时的那一帧布局一致时才生效：比较区域【以外】的画面（墙、天花板、黑边、小窗），
    区域里面的内容（板书、幻灯片）会变，不参与比较。"""
    def __init__(self, settings, frame_w, frame_h):
        self.layouts = settings["layouts"]
        self.masks = []
        for L in self.layouts:
            m = np.ones((36, 64), bool)
            for r in L["boards"] + L["ppt"]:
                x0 = int(r["x"] * 64 / frame_w); x1 = int(np.ceil((r["x"] + r["w"]) * 64 / frame_w))
                if r.get("movable"):
                    y0, y1 = 0, 36                              # 推拉板：整列上下都可能变
                else:
                    y0 = int(r["y"] * 36 / frame_h); y1 = int(np.ceil((r["y"] + r["h"]) * 36 / frame_h))
                m[max(0, y0 - 1):y1 + 1, max(0, x0 - 1):x1 + 1] = False
            if m.sum() < 150: m[:] = True                       # 区域几乎占满画面：只能整幅比较
            self.masks.append(m)

    def match(self, frame):
        """返回 (布局序号 或 None, 差异值)。没有参考缩略图的布局视为始终匹配。"""
        th = make_thumb(frame).astype(np.float32)
        best, bd = None, 1e9
        for i, L in enumerate(self.layouts):
            if L["thumb"] is None or L["thumb"].shape != (36, 64):
                d = 0.0 if len(self.layouts) == 1 else 20.0
            else:
                m = self.masks[i]
                a, b = th[m], L["thumb"].astype(np.float32)[m]
                d = float(np.abs((a - a.mean()) - (b - b.mean())).mean())   # 去掉整体亮度差（白天 / 晚上）
            if d < bd: best, bd = i, d
        return (best, bd) if bd < 24.0 else (None, bd)


# ------------------------------------------------------------------ 自动找"小窗"（画中画）
class InsetFinder:
    """录像常见的两种排版：教室画面 + 角上一个幻灯片小窗；或者幻灯片大画面 + 角上一个教室小窗。
    小窗是贴着画面一角、和画面同比例的矩形，两条内边在画面上是笔直、连续的分界线。
    每帧找一次；再比较小窗内外哪边更"锐利"（电脑画面的文字边缘比摄像头拍的锐利得多），
    判断小窗里是幻灯片还是教室。"""
    W, H = 480, 270

    def __init__(self):
        self.last = None; self.run = 0; self.votes = deque(maxlen=15)

    def _find(self, g):
        W, H = self.W, self.H
        gi = g.astype(np.int16)
        dv = np.zeros((H, W), np.uint8); dh = np.zeros((H, W), np.uint8)
        dv[:, 2:-1] = np.abs(gi[:, :-3] - gi[:, 3:]) > 14          # 竖直分界线：左右两侧亮度不同
        dh[2:-1, :] = np.abs(gi[:-3, :] - gi[3:, :]) > 14
        cv_ = np.vstack([np.zeros((1, W), np.int32), np.cumsum(dv, axis=0, dtype=np.int32)])     # 沿 y 累加
        ch_ = np.hstack([np.zeros((H, 1), np.int32), np.cumsum(dh, axis=1, dtype=np.int32)])     # 沿 x 累加
        best = None
        for w in range(int(0.14 * W), int(0.34 * W)):
            h = int(round(w * H / W))
            for corner in ("右下", "右上", "左下", "左上"):
                x0 = W - w if corner[0] == "右" else 0; y0 = H - h if corner[1] == "下" else 0
                xe = x0 if corner[0] == "右" else w                 # 竖直内边所在的列
                ye = y0 if corner[1] == "下" else h
                if not (3 <= xe < W - 3 and 3 <= ye < H - 3): continue
                # 分界线可能落在相邻一两列上：取附近最大的
                sv = max((cv_[y0 + h, x] - cv_[y0, x]) for x in (xe - 1, xe, xe + 1)) / h
                sh = max((ch_[y, x0 + w] - ch_[y, x0]) for y in (ye - 1, ye, ye + 1)) / w
                sc = min(sv, sh)
                if sc >= 0.7 and (best is None or sc > best[0]): best = (sc, corner, x0, y0, w, h)
        return best

    def detect(self, frame):
        """返回 None，或 dict(corner, region=(x,y,w,h) 原分辨率, kind='幻灯片'|'教室'|None)。连续两帧位置一致才算。"""
        FH, FW = frame.shape[:2]
        g = cv2.cvtColor(cv2.resize(frame, (self.W, self.H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        b = self._find(g)
        if b is None:
            self.last = None; self.run = 0; self.votes.clear(); return None
        _, corner, x0, y0, w, h = b
        if self.last is not None and self.last[0] == corner and abs(self.last[1] - w) <= 2: self.run += 1
        else: self.run = 0; self.votes.clear()
        self.last = (corner, w)
        if self.run < 1: return None
        sx, sy = FW / self.W, FH / self.H
        reg = (int(round(x0 * sx)), int(round(y0 * sy)), int(round(w * sx)), int(round(h * sy)))
        # 小窗内 / 外谁更锐利（在 960 宽的图上比较，小窗内外用同一把尺）
        m = cv2.cvtColor(cv2.resize(frame, (960, 540), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        lap = np.abs(cv2.Laplacian(m, cv2.CV_32F))
        X0, Y0, Wd, Hd = x0 * 2, y0 * 2, w * 2, h * 2
        inner = lap[Y0 + 6:Y0 + Hd - 6, X0 + 6:X0 + Wd - 6]
        outer = lap.copy(); outer[max(0, Y0 - 6):Y0 + Hd + 6, max(0, X0 - 6):X0 + Wd + 6] = -1
        pi = float(np.percentile(inner, 99)); po = float(np.percentile(outer[outer >= 0], 99))
        # 外面几乎是一片纯色（黑屏、开机画面）时没法比，不表态
        self.votes.append(0 if min(pi, po) < 6 else (1 if pi > 1.3 * po else (-1 if po > 1.3 * pi else 0)))
        v = sum(self.votes)                                      # 看几帧再下结论，避免切换画面的一瞬间判断错
        kind = None if len(self.votes) < 3 else ("幻灯片" if v >= 2 else ("教室" if v <= -2 else None))
        return dict(corner=corner, region=reg, kind=kind)


# ------------------------------------------------------------------ 指纹与比较
def fingerprint(crop):
    """区域 → (灰度图, 线条图)。线条图 = 文字和图形的轮廓，用来比较两页内容。"""
    g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    g = cv2.resize(g, (FP_W, FP_H), interpolation=cv2.INTER_AREA)
    lo, hi = np.percentile(g, (2, 98))
    if hi - lo < 25:                                            # 几乎是纯色：空白页 / 投影关着
        return g, np.zeros((FP_H, FP_W), bool)
    gn = np.clip((g.astype(np.float32) - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)
    e = cv2.Canny(cv2.GaussianBlur(gn, (3, 3), 0), 60, 160) > 0
    return g, e


def _blocks(m):
    """每个分块里的像素数（6×8）。"""
    return m.reshape(GR, FP_H // GR, GC, FP_W // GC).sum(axis=(1, 3))


def compare(ea, eb, detail=False):
    """比较两张线条图。返回 (a 有而 b 没有的分块比例, b 有而 a 没有的分块比例, a 的内容分块数, b 的内容分块数)。
    detail=True 时再加一项：发生变化的分块横向跨了几列（一共 8 列）。"""
    da = cv2.dilate(ea.astype(np.uint8), _ell(7)) > 0
    db = cv2.dilate(eb.astype(np.uint8), _ell(7)) > 0
    na, nb = _blocks(ea), _blocks(eb)
    a_in_b = _blocks(ea & db); b_in_a = _blocks(eb & da)
    ca, cb = na >= 12, nb >= 12
    lm = ca & (a_in_b < 0.6 * np.maximum(na, 1))
    nm = cb & (b_in_a < 0.6 * np.maximum(nb, 1))
    out = (lm.sum() / max(1, ca.sum()), nm.sum() / max(1, cb.sum()), int(ca.sum()), int(cb.sum()))
    if detail:
        cols = np.where((lm | nm).any(axis=0))[0]
        out += (int(cols.max() - cols.min() + 1) if cols.size else 0,)
    return out


_HANN = None

def align(ga, gb, eb):
    """把 b 平移到和 a 对齐（实物投影下的纸、摄像头会有几个像素到十几个像素的移动）。返回对齐后的 (gb, eb)。"""
    global _HANN
    if _HANN is None: _HANN = cv2.createHanningWindow((FP_W, FP_H), cv2.CV_32F)
    a = cv2.GaussianBlur(ga, (5, 5), 0).astype(np.float32); b = cv2.GaussianBlur(gb, (5, 5), 0).astype(np.float32)
    (dx, dy), resp = cv2.phaseCorrelate(b, a, _HANN)
    if resp < 0.12 or (abs(dx) < 0.6 and abs(dy) < 0.6) or abs(dx) > 28 or abs(dy) > 28:
        return gb, eb
    M = np.float32([[1, 0, dx], [0, 1, dy]])
    g2 = cv2.warpAffine(gb, M, (FP_W, FP_H), borderMode=cv2.BORDER_REPLICATE)
    e2 = cv2.warpAffine(eb.astype(np.uint8), M, (FP_W, FP_H)) > 0
    return g2, e2


def gray_same(ga, gb):
    """两幅（已对齐的）画面是不是几乎一样：85% 以上的分块没有变化。
    用来认出"同一页，只是有人从前面走过 / 小窗里的人在动"；线条很少的画面（桌面、照片）也靠它去重。"""
    a = cv2.GaussianBlur(ga, (3, 3), 0).astype(np.int16); b = cv2.GaussianBlur(gb, (3, 3), 0).astype(np.int16)
    d = np.abs((a - int(np.median(a))) - (b - int(np.median(b))))
    blk = d.reshape(GR, FP_H // GR, GC, FP_W // GC)
    same = (blk.mean(axis=(1, 3)) < 6) & ((blk > 25).mean(axis=(1, 3)) < 0.03)
    return same.sum() >= 0.85 * GR * GC


def gray2(crop):
    """跨区域比较用的灰度图：保持比例，宽度最多 960。"""
    g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    w = min(960, g.shape[1])
    return cv2.resize(g, (w, max(1, int(round(g.shape[0] * w / g.shape[1])))), interpolation=cv2.INTER_AREA)


_SCALES = {}

def cross_same(ga, ka, gb, kb):
    """同一页显示在两个不同的区域里（角上的小窗 / 电脑大画面）：大小不同、可能被裁掉一圈，但没有变形。
    拿"显示得小"的那张的中间部分当模板，在另一张里按不同缩放比例去找；找到几乎一样的图样就是同一页。
    同一个录像里两种区域之间的缩放比例是固定的，找到一次后就记住。"""
    if ga.shape[1] > gb.shape[1]: ga, ka, gb, kb = gb, kb, ga, ka        # a = 小的（模板）
    h, w = ga.shape
    ty, tx = int(.2 * h), int(.25 * w)
    T = ga[ty:h - ty, tx:w - tx]
    if T.std() < 6: return False                                         # 中间一片空白，没法比
    known = _SCALES.get((ka, kb))
    fs = [known] if known else [w * k / gb.shape[1] for k in np.linspace(1.0, 2.3, 14)]
    best = (0.0, None, None, None)
    for f in fs:
        F = cv2.resize(gb, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_LINEAR)
        if F.shape[0] < T.shape[0] or F.shape[1] < T.shape[1]: continue
        _, r, _, loc = cv2.minMaxLoc(cv2.matchTemplate(F, T, cv2.TM_CCOEFF_NORMED))
        if r > best[0]: best = (float(r), f, loc, F.shape)
    if best[0] < 0.75: return False
    _SCALES[(ka, kb)] = best[1]
    # 小的那张里有内容的范围，在大的那张里有没有被裁掉一截？（有的录像切到电脑画面时会裁掉幻灯片的一条边）
    # 被裁掉的话两张各有所长（一张完整、一张清楚），不算重复，都留着。
    # “有内容的范围”按线条算（文字、图形、幻灯片的边），两侧的纯黑边不算
    gx = cv2.Sobel(ga, cv2.CV_32F, 1, 0); gy = cv2.Sobel(ga, cv2.CV_32F, 0, 1)
    ys, xs = np.where(np.abs(gx) + np.abs(gy) > 120)
    if xs.size:
        ox, oy = best[2][0] - tx, best[2][1] - ty                          # 小图的左上角落在大图里的位置
        x0, x1, y0, y1 = ox + xs.min(), ox + xs.max(), oy + ys.min(), oy + ys.max()
        m = 0.02 * w
        if x0 < -m or y0 < -m or x1 > best[3][1] + m or y1 > best[3][0] + m: return False
    return True


# ------------------------------------------------------------------ 存储与去重
class SlideStore:
    def __init__(self, out_dir):
        self.out = out_dir
        self.records = []           # 写进 index.json 的记录
        self.pages = []             # 与 records 一一对应：dict(e=线条图, orb=..., key=来源, quality=...)

    def _write(self, rec, jpg):
        with open(os.path.join(self.out, rec["file"]), "wb") as f:
            f.write(jpg)

    def add(self, page):
        """一页结束：与所有已存的页比较后决定 存 / 不存 / 替换。"""
        t, jpg, crop_gray, e, key, region, area = (page[k] for k in ("t", "jpg", "gray", "e", "key", "region", "area"))
        nb = int((_blocks(e) >= 12).sum())
        if nb < 2 or int(e.sum()) < 200:
            return None                                          # 空白页
        orb = None
        for i in range(len(self.pages) - 1, -1, -1):
            q = self.pages[i]; rec = self.records[i]
            same_src = q["key"] == key
            if same_src:
                g2, e2 = align(q["gray"], crop_gray, e)
                lost_q, new_p, _, _ = compare(q["e"], e2)        # 旧页里有、新页里没有 / 新页多出来的
                if (lost_q <= 0.12 or gray_same(q["gray"], g2)) and new_p <= 0.12:
                    rec["t_end"] = max(rec["t_end"], page["t_end"]); rec.setdefault("again", []).append(round(t, 1))
                    return None                                  # 同一页（翻回来了）
                if lost_q <= 0.08 and new_p > 0.12:
                    # 新页包含旧页的全部，而且内容更多（动画又多出几条 / 加了标注）：用新的替换
                    self._write(rec, jpg); q.update(e=e, quality=area, gray=crop_gray, g2=page["g2"])
                    rec["t_end"] = max(rec["t_end"], page["t_end"]); rec["region"] = region
                    return rec
                lost_p, new_q, _, _ = compare(e2, q["e"])
                if lost_p <= 0.08 and new_q > 0.12:
                    rec.setdefault("again", []).append(round(t, 1))
                    return None                                  # 旧页更完整
            else:
                if q.get("g2") is not None and cross_same(page["g2"], key, q["g2"], q["key"]):
                    if area > 1.5 * q["quality"]:                # 这次显示得更大更清楚：换成这张
                        self._write(rec, jpg); q.update(e=e, key=key, quality=area, gray=crop_gray, g2=page["g2"])
                        rec["region"] = region; rec["source"] = key
                    rec["t_end"] = max(rec["t_end"], page["t_end"]); rec.setdefault("again", []).append(round(t, 1))
                    return None
        rec = dict(file=f"slide_{len(self.records) + 1:03d}_{_fmt(t)}.jpg", t=round(t, 1), t_end=round(page["t_end"], 1),
                   source=key, region=region)
        self._write(rec, jpg)
        self.records.append(rec)
        self.pages.append(dict(e=e, key=key, quality=area, gray=crop_gray, g2=page["g2"]))
        return rec


# ------------------------------------------------------------------ 一个显示区域的翻页状态机
class SlideSource:
    def __init__(self, key, store, region=None):
        self.key, self.store, self.region = key, store, region   # region=(x,y,w,h)；None = 整个画面
        # 手动框的区域可能是教室里的投影幕：老师会从前面走过，判断翻页要更保守
        self.camera = region is not None
        self.prev_th = None; self.page = None; self.still = 0

    def _crop(self, frame):
        if self.region is None: return frame
        x, y, w, h = self.region
        return frame[y:y + h, x:x + w]

    def step(self, t, frame):
        crop = self._crop(frame)
        if crop.size == 0: return
        th = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(crop, (160, 90), interpolation=cv2.INTER_AREA),
                                           cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.int16)
        still = False
        if self.prev_th is not None:
            ch = (np.abs(th - self.prev_th) > 20).reshape(GR, 90 // GR, GC, 160 // GC).mean(axis=(1, 3)) > 0.05
            still = ch.sum() <= 0.15 * GR * GC                   # 小窗里的人、鼠标在动不算
        self.prev_th = th
        self.still = self.still + 1 if still else 0
        if not still: return                                     # 正在翻页 / 放视频：等画面停下来
        g, e = fingerprint(crop)
        if self.page is None:
            self._start(t, frame, g, e, th); return
        g2, e2 = align(self.page["g"], g, e)
        lost, new, n_ref, n_new, span = compare(self.page["e"], e2, detail=True)
        if gray_same(self.page["g"], g2):
            changed = False                                      # 画面几乎没变（有人走过 / 多写了几笔）
        elif n_ref < 2:
            changed = n_new >= 2
        elif self.camera:
            # 大部分内容都没了 → 翻页。只少了一部分时，要变化横跨大半个区域才算
            # （人站在投影前只挡住两三列；这种小变化和"小修改"一样，算同一页）
            changed = lost >= 0.35 or (lost >= 0.15 and span >= 5)
        else:
            changed = lost >= 0.15
        if changed:
            self.finish(); self._start(t, frame, g, e, th)
        else:
            p = self.page
            p["t_end"] = t; p["n"] += 1
            p["e"], p["g"] = e, g                                # 同一页：以最新的画面为准
            p["samples"].append((t, cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes(), th))

    def _start(self, t, frame, g, e, th):
        self.page = dict(t=t, t_end=t, e=e, g=g, n=1, samples=deque(maxlen=3))
        self.page["samples"].append((t, cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes(), th))

    def finish(self):
        """当前页结束（翻页 / 区域消失 / 视频结束）：挑一帧存下来。"""
        p, self.page = self.page, None
        if p is None: return
        # 教室里的投影 / 实物投影：只停了几秒的画面（挪纸、对焦、翻页途中）不存
        if self.camera and p["n"] < 3: return
        S = list(p["samples"])
        if len(S) >= 3:
            # 最近三帧里去掉离"三帧中值"最远的一帧（老师刚好走过投影前），剩下的挑最清楚的
            med = np.median(np.stack([s[2] for s in S]), axis=0)
            S = sorted(S, key=lambda s: float(np.abs(s[2] - med).mean()))[:2]
        best = None
        for _, j, _ in S:
            f = cv2.imdecode(np.frombuffer(j, np.uint8), cv2.IMREAD_COLOR)
            sharp = float(cv2.Laplacian(cv2.cvtColor(self._crop(f), cv2.COLOR_BGR2GRAY), cv2.CV_32F).var())
            if best is None or sharp > best[0]: best = (sharp, j, f)
        _, jpg, frame = best
        crop = self._crop(frame)
        g, e = fingerprint(crop)
        reg = list(self.region) if self.region is not None else None
        self.store.add(dict(t=p["t"], t_end=p["t_end"], jpg=jpg, gray=g, e=e, g2=gray2(crop), key=self.key, region=reg,
                            area=crop.shape[0] * crop.shape[1]))

    def pause(self):
        """这一帧区域不存在（画面切走了 / 又看到黑板了）。"""
        self.finish(); self.prev_th = None; self.still = 0


class SlideManager:
    """管理所有来源。每帧调用 step；结束时调用 close。"""
    def __init__(self, out_dir, settings=None, frame_w=0, frame_h=0):
        self.store = SlideStore(out_dir)
        self.auto = SlideSource("全屏", self.store)
        self.insets = InsetFinder(); self.pip = {}                # 自动找到的幻灯片小窗（按位置各一个来源）
        self.matcher = None; self.manual = {}; self.layouts = []
        if settings and any(L["ppt"] for L in settings["layouts"]):
            self.matcher = LayoutMatcher(settings, frame_w, frame_h)
            self.layouts = settings["layouts"]
            for L in self.layouts:
                for r in L["ppt"]:
                    self.manual[r["key"]] = SlideSource(r["key"], self.store, (r["x"], r["y"], r["w"], r["h"]))

    @property
    def records(self):
        return self.store.records

    def step(self, t, frame, board_seen, board_frac=0.0):
        """board_seen：这一帧画面里有没有（正在跟踪的）黑板。board_frac：画面里黑板色所占比例。"""
        active = set()
        if self.matcher is not None:
            i, _ = self.matcher.match(frame)
            if i is not None:
                active = {r["key"] for r in self.layouts[i]["ppt"]}
        for k, src in self.manual.items():
            if k in active: src.step(t, frame)
            else: src.pause()
        # 自动找角上的小窗
        ins = None if active else self.insets.detect(frame)
        pip_key = None
        if ins is not None:
            if ins["kind"] == "幻灯片":
                x, y, w, h = ins["region"]
                pip_key = f"小窗{ins['corner']}"
                src = self.pip.get(pip_key)
                if src is None or max(abs(a - b) for a, b in zip(src.region, (x, y, w, h))) > 12:
                    if src is not None: src.finish()
                    src = self.pip[pip_key] = SlideSource(pip_key, self.store, (x, y, w, h)); src.camera = False
                src.step(t, frame)
        for k, src in self.pip.items():
            if k != pip_key: src.pause()
        # 没有手动区域、没有幻灯片小窗、画面里也没有黑板：整个画面当作幻灯片（电脑画面 / 全屏 PPT）
        if not active and pip_key is None and not board_seen and board_frac < 0.12:
            self.auto.step(t, frame)
        else:
            self.auto.pause()

    def close(self):
        for src in list(self.manual.values()) + list(self.pip.values()) + [self.auto]:
            src.finish()
