#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""幻灯片 / 投影画面截取 + 手动区域设置的读取。由 board_capture.py 调用。

思路：
  · 一个"来源"= 画面里显示幻灯片的一块区域：手动框出的 PPT 区域，或者（没有手动区域、画面里也没有黑板时）整个画面。
  · 只在区域里判断"是不是换了一页"；存图存的是整个画面。
  · 一页显示期间只记着最近几帧稳定的画面，翻页（或区域消失、视频结束）时才存，
    所以逐条出现的动画存下来的是最完整的一版。
  · 存之前和最近 25 分钟内显示过的页比较：重复的不存；新的一页包含旧的一页且内容更多，就替换旧的；
    同一页出现在不同的显示区域（投影幕 / 全屏）时，只留更清楚的那张。
  · 每张幻灯片记下每一次显示的时段（shows）；结束时据此算出它在时间轴里的位置（t_main）和对应的讲课时段（spans），
    见 slide_times.py。只是多记时间，存哪些图、存成什么样都不受影响。
"""
import base64, json, os
import sys
from collections import deque

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slide_times

FP_W, FP_H = 640, 360          # 指纹图大小（区域统一缩放到这个尺寸）
GR, GC = 6, 8                  # 分块：6 行 × 8 列
FAST = False                   # 快速模式（board_capture --fast 时设为 True）：电脑画面不做“对齐”这一步
STILL_REFRESH = 10.0           # 画面没变时沿用上次的幻灯片分析结果（SlideManager._same_as_last），但至少每这么多秒完整分析一次
STILL_PIXELS = 20              # 160×90 的缩略图里明显变了（灰度差 > 10）的像素不超过这么多，算“画面没变”（鼠标指针大约几个像素）
PRESET = False                 # 预设布局（board_capture --preset）：小窗只在右上（教室）、右下（电脑画面）找，见 InsetFinder
FLIP_FRAC = 0.02               # 电脑画面的缩略图里有这么多像素明显变了（和半秒前比）：算翻了页，接下来几秒加密查看（SlideManager.flipped）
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

    # 预设布局（北大录播的排版）：全屏幻灯片时教室小窗在右上角，教室画面时电脑小窗在右下角，都约占画面宽度的四分之一
    # （4 节测试录像里没有例外：[1440, 808, 480, 272] 等）。只在这两个角、这一档大小里找，按角判断里面是什么，
    # 不再比较内外锐度；也不会把左下角的白色讲台之类认成小窗。别处的录像把小窗放在其他角时，关掉这一项。
    PRESET_CORNERS = {"右下": "幻灯片", "右上": "教室"}
    PRESET_W = (0.20, 0.31)

    def _find(self, g):
        W, H = self.W, self.H
        gi = g.astype(np.int16)
        dv = np.zeros((H, W), np.uint8); dh = np.zeros((H, W), np.uint8)
        dv[:, 2:-1] = np.abs(gi[:, :-3] - gi[:, 3:]) > 14          # 竖直分界线：左右两侧亮度不同
        dh[2:-1, :] = np.abs(gi[:-3, :] - gi[3:, :]) > 14
        cv_ = np.vstack([np.zeros((1, W), np.int32), np.cumsum(dv, axis=0, dtype=np.int32)])     # 沿 y 累加
        ch_ = np.hstack([np.zeros((H, 1), np.int32), np.cumsum(dh, axis=1, dtype=np.int32)])     # 沿 x 累加
        best = None
        lo, hi = (self.PRESET_W if PRESET else (0.14, 0.34))
        corners = tuple(self.PRESET_CORNERS) if PRESET else ("右下", "右上", "左下", "左上")
        for w in range(int(lo * W), int(hi * W)):
            h = int(round(w * H / W))
            for corner in corners:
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

    @staticmethod
    def _kind(votes):
        v = sum(votes)
        return None if len(votes) < 3 else ("幻灯片" if v >= 2 else ("教室" if v <= -2 else None))

    def state(self):
        return (self.last, self.run, deque(self.votes, maxlen=self.votes.maxlen))

    def restore(self, st):
        self.last, self.run, self.votes = st[0], st[1], deque(st[2], maxlen=st[2].maxlen)

    def repeat(self):
        """画面和上一帧一样时，代替 detect 更新内部的计数（结论不变）；结论会变（刚开始认出小窗、判断改了）就返回 False，不改任何东西。"""
        if self.last is None: return True                        # 上一帧没找到：再找一次还是没有，计数本来就是清零的
        if self.run < 1: return False                            # 上一帧是第一次看到：这一帧会开始报告，结论变了
        if PRESET:
            self.run += 1; return True
        if not self.votes: return False
        before = self._kind(self.votes); v = deque(self.votes, maxlen=self.votes.maxlen); v.append(self.votes[-1])
        if self._kind(v) != before: return False
        self.votes = v; self.run += 1
        return True

    def detect(self, frame):
        """返回 None，或 dict(corner, region=(x,y,w,h) 原分辨率, kind='幻灯片'|'教室'|None)。连续两帧位置一致才算。"""
        FH, FW = frame.shape[:2]
        src = half(frame) if FAST else frame
        g = cv2.cvtColor(cv2.resize(src, (self.W, self.H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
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
        if PRESET:                                               # 按角判断，不比锐度（电脑小窗里是不是真的电脑画面，仍由 SlideManager._is_screen 核对）
            return dict(corner=corner, region=reg, kind=self.PRESET_CORNERS[corner])
        # 小窗内 / 外谁更锐利（在 960 宽的图上比较，小窗内外用同一把尺）
        m = cv2.cvtColor(src if src.shape[:2] == (540, 960) else cv2.resize(src, (960, 540), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        lap = np.abs(cv2.Laplacian(m, cv2.CV_32F))
        X0, Y0, Wd, Hd = x0 * 2, y0 * 2, w * 2, h * 2
        inner = lap[Y0 + 6:Y0 + Hd - 6, X0 + 6:X0 + Wd - 6]
        outer = lap.copy(); outer[max(0, Y0 - 6):Y0 + Hd + 6, max(0, X0 - 6):X0 + Wd + 6] = -1
        pi = float(np.percentile(inner, 99)); po = float(np.percentile(outer[outer >= 0], 99))
        # 外面几乎是一片纯色（黑屏、开机画面）时没法比，不表态
        self.votes.append(0 if min(pi, po) < 6 else (1 if pi > 1.3 * po else (-1 if po > 1.3 * pi else 0)))
        kind = self._kind(self.votes)                            # 看几帧再下结论，避免切换画面的一瞬间判断错
        return dict(corner=corner, region=reg, kind=kind)


# ------------------------------------------------------------------ 指纹与比较
_HALF = dict(frame=None, img=None)

def half(frame):
    """这一帧缩小一半的图（快速模式用）：同一帧里找小窗、算缩略图、算指纹各要缩一次全高清画面，
    先缩一次、其余都从这张小图再缩。留着这一帧的引用，所以不会认错帧。画面不到 1600 宽时不缩。"""
    if frame.shape[1] < 1600: return frame
    if _HALF["frame"] is not frame:
        _HALF["frame"] = frame
        _HALF["img"] = cv2.resize(frame, (frame.shape[1] // 2, frame.shape[0] // 2), interpolation=cv2.INTER_AREA)
    return _HALF["img"]


def fingerprint(crop):
    """区域 → (灰度图, 线条图)。线条图 = 文字和图形的轮廓，用来比较两页内容。"""
    g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    g = cv2.resize(g, (FP_W, FP_H), interpolation=cv2.INTER_AREA)
    lo, hi = np.percentile(g[::2, ::2] if FAST else g, (2, 98))            # 快速模式：分位数在四分之一的像素上估
    if hi - lo < 25:
        # 98% 的像素都是一个颜色。可能是空白页 / 投影关着；也可能是只有一两行字的页（字只占百分之一的面积）。
        # 后一种情况下最深和最浅的那一点点像素之间反差很大（白底黑字）；空白画面上的噪点没有这么大的反差。
        lo, hi = np.percentile(g, (0.2, 99.8))
        if hi - lo < 60:                                        # 几乎是纯色：空白页 / 投影关着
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


def uncovered(ea, eb):
    """ea 的内容分块里，有多大比例的块，其线条没有落在 eb 的线条上（只放宽 1 个像素）。
    compare 放宽了 3 个像素、每块对上六成就算有：拿它判断“这一页是不是另一页的一部分”太松——
    只有两三行公式的页，和一张写满字的页放在一起，每一块都“对得上”，于是被当成那一页的早期状态丢掉。
    真正的同一页（或同一页少几条）线条是逐处重合的，这个比例接近 0；不同的两页在 0.3 以上。"""
    db = cv2.dilate(eb.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    na = _blocks(ea); ca = na >= 12
    return float((ca & (_blocks(ea & db) < 0.85 * np.maximum(na, 1))).sum()) / max(1, int(ca.sum()))


def digital(key):
    """电脑直接输出的画面（全屏 / 角上的小窗）：同一页每次出现都逐像素一样。手动框的投影幕是摄像头拍的，不能这样要求。"""
    return key == "全屏" or str(key).startswith("小窗")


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

def _tm(F, T):
    if F.shape[0] < T.shape[0] or F.shape[1] < T.shape[1]: return 0.0, None
    _, r, _, loc = cv2.minMaxLoc(cv2.matchTemplate(F, T, cv2.TM_CCOEFF_NORMED))
    return float(r), loc


def _scaled(g, f):
    return cv2.resize(g, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_LINEAR)


def cross_score(ga, ka, gb, kb):
    """同一页显示在两个不同的区域里（角上的小窗 / 电脑大画面）：大小不同、可能被裁掉一圈，但没有变形。
    拿"显示得小"的那张的中间部分当模板，在另一张里按不同缩放比例去找。返回相似度（0–1）；不是同一页、
    或者大的那张把内容裁掉了一截时返回 0。0.75 以上算同一页。
    缩放比例要准到百分之一：差百分之几，模板两头就错开好几个像素，同一页也只有 0.6 上下（原来按 0.1 一档去试，
    小窗和全屏的同一页大多因此对不上，两张都存了下来）。所以先在缩小一半的图上粗找，再在原图上按 0.01 一档细找。
    小窗的范围每次找到的可能差一圈，比例也跟着变，所以记住的是用过的几个比例，先试它们。"""
    if ga.shape[1] > gb.shape[1]: ga, ka, gb, kb = gb, kb, ga, ka        # a = 小的（模板）
    h, w = ga.shape
    ty, tx = int(.2 * h), int(.25 * w)
    T = ga[ty:h - ty, tx:w - tx]
    if T.std() < 6: return 0.0                                           # 中间一片空白，没法比
    base = w / gb.shape[1]                                               # 把大的缩到和小的一样宽
    known = _SCALES.setdefault((ka, kb), [])
    best = (0.0, None, None, None)
    def fine(k0, span):
        nonlocal best
        for k in np.arange(k0 - span, k0 + span + 1e-6, 0.01):
            if k < 0.95: continue
            F = _scaled(gb, base * k); r, loc = _tm(F, T)
            if r > best[0]: best = (r, float(k), loc, F.shape)
    for k0 in known:
        fine(k0, 0.01)
        if best[0] >= 0.75: break
    if best[0] < 0.75:
        Th = cv2.resize(T, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
        gh = cv2.resize(gb, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
        coarse = max(((_tm(_scaled(gh, base * k), Th)[0], float(k)) for k in np.arange(1.0, 2.31, 0.04)), default=(0.0, 1.0))
        if coarse[0] >= 0.35: fine(coarse[1], 0.04)
    if best[0] < 0.75: return 0.0
    if not any(abs(best[1] - k0) < 0.015 for k0 in known): known.append(best[1])
    # 小的那张里有内容的范围，在大的那张里有没有被裁掉一截？（有的录像切到电脑画面时会裁掉幻灯片的一条边）
    # 被裁掉的话两张各有所长（一张完整、一张清楚），不算重复，都留着。
    # “有内容的范围”按线条算（文字、图形、幻灯片的边），两侧的纯黑边不算
    gx = cv2.Sobel(ga, cv2.CV_32F, 1, 0); gy = cv2.Sobel(ga, cv2.CV_32F, 0, 1)
    ys, xs = np.where(np.abs(gx) + np.abs(gy) > 120)
    if xs.size:
        ox, oy = best[2][0] - tx, best[2][1] - ty                          # 小图的左上角落在大图里的位置
        x0, x1, y0, y1 = ox + xs.min(), ox + xs.max(), oy + ys.min(), oy + ys.max()
        m = 0.02 * w
        if x0 < -m or y0 < -m or x1 > best[3][1] + m or y1 > best[3][0] + m: return 0.0
    return best[0]


def cross_same(ga, ka, gb, kb):
    return cross_score(ga, ka, gb, kb) >= 0.75


# ------------------------------------------------------------------ 存储与去重
DEDUP_WINDOW = 25 * 60      # 同一来源和跨区域都从上一次显示结束时算起


class SlideStore:
    def __init__(self, out_dir):
        self.out = out_dir
        self.records = []           # 写进 index.json 的记录
        self.pages = []             # 与 records 一一对应，存比对用的图像和未舍入的结束时间

    def _write(self, rec, jpg):
        with open(os.path.join(self.out, rec["file"]), "wb") as f:
            f.write(jpg)

    @staticmethod
    def _shown(q, rec, page, again=True):
        """合并显示时段。即使保留旧图，也要从这次结束重新计算去重时间。"""
        start = round(page["t"], 1)
        q["last_end"] = max(q["last_end"], page["t_end"])
        rec["t_end"] = max(rec["t_end"], q["last_end"])
        if again: rec.setdefault("again", []).append(start)
        rec.setdefault("shows", []).append([start, round(page["t_end"], 1)])

    def add(self, page):
        """一页结束：与最近显示过的页比较后决定 存 / 不存 / 替换。"""
        t, jpg, crop_gray, e, key, region, area = (page[k] for k in ("t", "jpg", "gray", "e", "key", "region", "area"))
        nb = int((_blocks(e) >= 12).sum())
        if nb < 2 or int(e.sum()) < 200:
            return None                                          # 空白页
        cross = None                                             # 显示在另一种区域里的同一页：(相似度, 序号)，挑最像的
        exact = digital(key)
        for i in range(len(self.pages) - 1, -1, -1):
            q = self.pages[i]; rec = self.records[i]
            # 记录按首次存图排列，早期的页可能刚翻回来过，遇到过期页不能结束遍历。
            if "last_end" not in q:                              # 兼容旧的续跑进度
                q["last_end"] = max([rec["t_end"]] + [end for _, end in rec.get("shows", [])])
            if t > q["last_end"] + DEDUP_WINDOW: continue
            if q["key"] == key:
                g2, e2 = align(q["gray"], crop_gray, e)
                lost_q, new_p, _, _ = compare(q["e"], e2)        # 旧页里有、新页里没有 / 新页多出来的
                gs = new_p <= 0.12 and gray_same(q["gray"], g2)
                if (lost_q <= 0.12 or gs) and new_p <= 0.12 and \
                        not (exact and not gs and max(uncovered(q["e"], e2), uncovered(e2, q["e"])) > 0.2):
                    self._shown(q, rec, page)
                    return None                                  # 同一页（翻回来了）
                if lost_q <= 0.08 and new_p > 0.12 and not (exact and uncovered(q["e"], e2) > 0.2):
                    # 新页包含旧页的全部，而且内容更多（动画又多出几条 / 加了标注）：用新的替换
                    self._write(rec, jpg); q.update(e=e, quality=area, gray=crop_gray, g2=page["g2"])
                    rec["region"] = region
                    self._shown(q, rec, page, again=False)
                    return rec
                # compare 已同时算出两个方向，反过来比只会交换这两个比例。
                if new_p <= 0.08 and lost_q > 0.12 and not (exact and uncovered(e2, q["e"]) > 0.2):
                    self._shown(q, rec, page)
                    return None                                  # 旧页更完整
            elif q.get("g2") is not None:
                sc_ = cross_score(page["g2"], key, q["g2"], q["key"])
                if sc_ >= 0.75 and (cross is None or sc_ > cross[0]): cross = (sc_, i)
        if cross is not None:
            # 版式相同、只差几个符号的两页彼此也有 0.7 上下，所以不是“碰到一张过线的就算”，而是在所有过线的里挑最像的
            q = self.pages[cross[1]]; rec = self.records[cross[1]]
            if area > 1.5 * q["quality"]:                        # 这次显示得更大更清楚：换成这张
                self._write(rec, jpg); q.update(e=e, key=key, quality=area, gray=crop_gray, g2=page["g2"])
                rec["region"] = region; rec["source"] = key
            self._shown(q, rec, page)
            return None
        rec = dict(file=f"slide_{len(self.records) + 1:03d}_{_fmt(t)}.jpg", t=round(t, 1), t_end=round(page["t_end"], 1),
                   source=key, region=region, shows=[[round(t, 1), round(page["t_end"], 1)]])
        self._write(rec, jpg)
        self.records.append(rec)
        self.pages.append(dict(e=e, key=key, quality=area, gray=crop_gray, g2=page["g2"], last_end=page["t_end"]))
        return rec


# ------------------------------------------------------------------ 一个显示区域的翻页状态机
class SlideSource:
    def __init__(self, key, store, region=None):
        self.key, self.store, self.region = key, store, region   # region=(x,y,w,h)；None = 整个画面
        # 手动框的区域可能是教室里的投影幕：老师会从前面走过，判断翻页要更保守
        self.camera = region is not None
        self.verify = False                                      # 自动找到的小窗才设为 True：见 SlideManager._is_screen
        self.prev_th = None; self.page = None; self.still = 0

    def _crop(self, frame):
        if self.region is None: return frame
        x, y, w, h = self.region
        return frame[y:y + h, x:x + w]

    def step(self, t, frame):
        crop = self._crop(frame)
        if crop.size == 0: return
        small = half(frame) if (FAST and self.region is None) else crop      # 快速模式下全屏画面的缩略图和指纹从缩小一半的图上算
        th = self.thumb(small)
        still = self.is_still(th)
        self.prev_th = th
        self.still = self.still + 1 if still else 0
        if not still: return                                     # 正在翻页 / 放视频：等画面停下来
        g, e = fingerprint(small)
        if self.page is None:
            self._start(t, frame, g, e, th); return
        # 对齐是给摄像头拍的投影（纸会挪、镜头会晃）用的；电脑画面每次都在同一个位置，快速模式下省掉
        g2, e2 = (g, e) if (FAST and digital(self.key)) else align(self.page["g"], g, e)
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
            # 原来那页的内容大半没了 → 翻页。另外：从内容少的页翻到写满字的页时，按分块粗看“原来的内容都还在”，
            # 会被当成同一页多了几条，前一页就不存了；所以再要求原来的线条确实逐处还在。
            changed = lost >= 0.15 or uncovered(self.page["e"], e2) > 0.2
        if changed:
            self.finish(); self._start(t, frame, g, e, th)
        else:
            p = self.page
            p["t_end"] = t; p["n"] += 1
            p["e"], p["g"] = e, g                                # 同一页：以最新的画面为准
            p["samples"].append((t, frame, th))                  # 先留着画面本身，到这一页结束时才压成 JPEG（见 finish）

    @staticmethod
    def thumb(small):
        return cv2.GaussianBlur(cv2.cvtColor(cv2.resize(small, (160, 90), interpolation=cv2.INTER_AREA),
                                             cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.int16)

    def is_still(self, th):
        """和上一帧比画面停住了没有（小窗里的人、鼠标在动不算）。"""
        if self.prev_th is None: return False
        ch = (np.abs(th - self.prev_th) > 20).reshape(GR, 90 // GR, GC, 160 // GC).mean(axis=(1, 3)) > 0.05
        return ch.sum() <= 0.15 * GR * GC

    def extend(self, t, frame, th):
        """画面和上一帧一样时（见 SlideManager._same_as_last）：只把正在记的页延长到 t，不重算指纹、不再比对。"""
        p = self.page
        self.prev_th = th; self.still += 1
        p["t_end"] = t; p["n"] += 1
        p["samples"].append((t, frame, th))

    def _start(self, t, frame, g, e, th):
        self.page = dict(t=t, t_end=t, e=e, g=g, n=1, samples=deque(maxlen=3))
        self.page["samples"].append((t, frame, th))

    def finish(self):
        """当前页结束（翻页 / 区域消失 / 视频结束）：挑一帧存下来。"""
        p, self.page = self.page, None
        if p is None: return
        # 教室里的投影 / 实物投影：只停了几秒的画面（挪纸、对焦、翻页途中）不存
        # （还要求停留满 4 秒：画面刚切换时会每 0.5 秒看一帧，三帧只有一秒多；按平时每 2 秒一帧，三帧本来就是 4 秒以上。）
        if self.camera and (p["n"] < 3 or p["t_end"] - p["t"] < 4.0): return
        # 角上的小窗：停留不到 10 秒的不存。真的幻灯片小窗一页总要停十几秒以上；
        # 而画面角上碰巧像小窗的东西（坐在角落的人、桌角，加上录像的水印字）时有时无，每次只有几秒。
        if str(self.key).startswith("小窗") and p["t_end"] - p["t"] < 10.0: return
        if getattr(self, "verify", False) and not p.get("ok"): return     # 没被确认是电脑画面
        S = list(p["samples"])
        if len(S) >= 3:
            # 最近三帧里去掉离"三帧中值"最远的一帧（老师刚好走过投影前），剩下的挑最清楚的
            med = np.median(np.stack([s[2] for s in S]), axis=0)
            S = sorted(S, key=lambda s: float(np.abs(s[2] - med).mean()))[:2]
        best = None
        for _, j, _ in S:
            # 原来每看一帧就把整个画面压一次 JPEG（一页停一分钟就压三十次，只有最后三次用得上）。
            # 现在只在这里压要比较的那两三张；压完再解回来比清晰度，和原来的结果一字不差。
            if not isinstance(j, (bytes, bytearray)): j = cv2.imencode(".jpg", j, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes()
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
        self.steady = {}                                          # 每个小窗位置：最近十来次“和上一帧比有没有变”的记录
        self.probe = {}                                           # flipped：每个正在看的电脑画面上一帧的缩略图
        self.cover = None                                         # 全屏画面角上的教室小窗（里面的人在动，不算翻页）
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

    def _is_screen(self, key, t, frame, region):
        """这个“小窗”里是不是电脑输出的画面。电脑画面（幻灯片）不翻页时前后两帧一模一样；摄像头拍的画面总在变
        （噪点、有人在动）。画面的一角碰巧像小窗的东西——讲台的白色面板、坐在角落的人，加上录像的水印字——
        会被 InsetFinder 当成幻灯片小窗，里面的人一动就被当成“翻页”，同一个教室画面被存几十次。
        做法：记下最近十来次“和上一帧比有没有变”，其中八成以上没变才算电脑画面；记录不满 8 次时先不表态（返回 None）。
        还没表态的那十几秒里照常记页（不推迟页面的起始时间），但一页要被确认过是电脑画面才会存；一旦判定不是，正在记的那页作废。
        实测：真的幻灯片小窗相邻两帧 100% 没变；误认的两种（讲台、同学）只有两成多没变。"""
        x, y, w, h = region
        crop = frame[y:y + h, x:x + w]
        if crop.size == 0: return None
        th = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(crop, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.int16)
        steady = self.__dict__.setdefault("steady", {})           # 续跑时读回来的旧进度里没有这一项
        st = steady.get(key)
        if st is None:
            steady[key] = dict(t=t, th=th, hist=deque(maxlen=12))
            return None
        # 小窗的范围每次找到的可能差一圈，那一次会被记成“变了”，不影响大局，所以不为此清空记录
        if 0 < t - st["t"] <= 6.0:                              # 隔得太久（中间小窗不见了）的不比
            st["hist"].append(float((np.abs(th - st["th"]) > 12).mean()) < 0.01)
        st["t"], st["th"] = t, th
        if len(st["hist"]) < 8: return None
        return sum(st["hist"]) >= 0.8 * len(st["hist"])

    def _same_as_last(self, t, thumb, board_seen, board_frac):
        """画面和上一次完整分析时几乎一模一样（同一页幻灯片停着没动）：可以沿用上次的结果。
        thumb：board_capture 算好的整个画面的 160×90 灰度缩略图。至少每 STILL_REFRESH 秒完整分析一次。"""
        last = self.__dict__.get("_last")
        if thumb is None or last is None or t - last["t"] > STILL_REFRESH: return False
        if last["flags"] != (bool(board_seen), board_frac >= 0.12) or last["th"].shape != thumb.shape: return False
        return int((np.abs(thumb - last["th"]) > 10).sum()) <= STILL_PIXELS

    def _extend(self, t, frame):
        """沿用上次的结果：上次在看的那几个来源，正在记的页延长到 t（和“画面没变”时 SlideSource.step 做的一样）。
        有哪个来源还没开始记页（刚翻页、画面还没停稳），就做不到，返回 False。"""
        last = self._last
        srcs = [s for s in last["srcs"]]
        if not all(s.page is not None and s.still > 0 for s in srcs): return False
        ths = []
        for s in srcs:                                            # 每个来源自己的缩略图照常算（很便宜），按它自己的标准也得是“停住了”
            crop = s._crop(frame)
            if crop.size == 0: return False
            th = s.thumb(half(frame) if (FAST and s.region is None) else crop)
            if not s.is_still(th): return False
            ths.append(th)
        # 下面两步会改动记录；结论和上次不一样时（后面的分支会不同）全部退回去，改走完整的分析
        fin = self.insets.state() if last["detect"] else None
        keep = {}
        def undo():
            if fin is not None: self.insets.restore(fin)
            for key, old in keep.items():
                if old is None: self.steady.pop(key, None)
                else: self.steady[key] = old
            return False
        if last["detect"] and not self.insets.repeat(): return False      # 找小窗的计数照常推进（见 InsetFinder.repeat）
        screens = {}
        for key, region, was_false in last["pips"]:               # 小窗“是不是电脑画面”：和完整分析时一样照常检验
            old = self.steady.get(key)
            keep[key] = None if old is None else dict(t=old["t"], th=old["th"], hist=deque(old["hist"], maxlen=old["hist"].maxlen))
            screens[key] = self._is_screen(key, t, frame, region)
            if (screens[key] is False) != was_false: return undo()
        for s, th in zip(srcs, ths): s.extend(t, frame, th)
        for key, ok in screens.items():
            if ok and key in self.pip and self.pip[key].page is not None: self.pip[key].page["ok"] = True
        self.n_still = self.__dict__.get("n_still", 0) + 1
        return True

    def step(self, t, frame, board_seen, board_frac=0.0, thumb=None):
        """board_seen：这一帧画面里有没有（正在跟踪的）黑板。board_frac：画面里黑板色所占比例。
        thumb：整个画面的 160×90 灰度缩略图（board_capture 算好的）。给了的话，画面和上次完整分析时一样就沿用上次的结果。"""
        if self._same_as_last(t, thumb, board_seen, board_frac) and self._extend(t, frame): return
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
        self.cover = ins["region"] if (ins is not None and ins["kind"] != "幻灯片") else None
        pip_key = None; checks = []
        if ins is not None:
            screen = self._is_screen(f"小窗{ins['corner']}", t, frame, ins["region"]) if ins["kind"] == "幻灯片" else None
            if ins["kind"] == "幻灯片": checks.append((f"小窗{ins['corner']}", ins["region"], screen is False))
            if ins["kind"] == "幻灯片" and screen is False:
                old = self.pip.get(f"小窗{ins['corner']}")
                if old is not None: old.page = None              # 不是电脑画面：正在记的那页作废，不存
            if ins["kind"] == "幻灯片" and screen is not False:
                x, y, w, h = ins["region"]
                pip_key = f"小窗{ins['corner']}"
                src = self.pip.get(pip_key)
                if src is None or max(abs(a - b) for a, b in zip(src.region, (x, y, w, h))) > 12:
                    if src is not None: src.finish()
                    src = self.pip[pip_key] = SlideSource(pip_key, self.store, (x, y, w, h)); src.camera = False
                    src.verify = True                            # 这个来源的页要确认过是电脑画面才存
                src.step(t, frame)
                if screen and src.page is not None: src.page["ok"] = True
        for k, src in self.pip.items():
            if k != pip_key: src.pause()
        # 没有手动区域、没有幻灯片小窗、画面里也没有黑板：整个画面当作幻灯片（电脑画面 / 全屏 PPT）
        auto = not active and pip_key is None and not board_seen and board_frac < 0.12
        if auto:
            self.auto.step(t, frame)
        else:
            self.auto.pause()
        if thumb is not None:                                     # 记下这次完整分析：下一帧画面没变就沿用（见 _same_as_last）
            srcs = [self.manual[k] for k in active] + ([self.pip[pip_key]] if pip_key else []) + ([self.auto] if auto else [])
            self._last = dict(t=t, th=thumb, flags=(bool(board_seen), board_frac >= 0.12), srcs=srcs, pips=checks, detect=not active)

    def _thumbs(self, frame, thumb=None):
        """正在看的电脑画面（全屏 / 角上的幻灯片小窗）各自的 160×90 灰度缩略图：{来源: 图}。"""
        out = {}
        if self.auto.prev_th is not None:
            out["全屏"] = thumb if thumb is not None else \
                cv2.cvtColor(cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.int16)
        for k, src in self.pip.items():
            if src.prev_th is None: continue
            x, y, w, h = src.region; crop = frame[y:y + h, x:x + w]
            if crop.size: out[k] = cv2.cvtColor(cv2.resize(crop, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.int16)
        return out

    def _differs(self, k, a, b, shape):
        """两张缩略图之间是不是翻了页：有 FLIP_FRAC 以上的像素明显变了。全屏画面角上的教室小窗不算（里面的人在动）。"""
        if a is None or b is None or a.shape != b.shape: return False
        d = np.abs(a - b) > 25
        cover = self.__dict__.get("cover")
        if k == "全屏" and cover is not None:
            H, W = shape[:2]; x, y, w, h = cover
            d[int(y * 90 / H):int(np.ceil((y + h) * 90 / H)), int(x * 160 / W):int(np.ceil((x + w) * 160 / W))] = False
        return float(d.mean()) > FLIP_FRAC

    def flipped(self, frame, thumb=None):
        """每个解码出来的帧（每 0.5 秒）都调用：正在看的电脑画面（全屏 / 角上的幻灯片小窗）是不是翻了页。
        原来只有整个画面大变（三成以上像素，如切换镜头）之后的几秒才每 0.5 秒看一次幻灯片；全屏幻灯片之间翻页只变一成左右，
        其余时候每 2 秒才看一次，而一页要连续两帧不动才记，老师快速翻页时停一两秒的页就存不到。
        这里只拿一张 160×90 的缩略图和半秒前的比，很便宜；返回 True 时 board_capture 接下来几秒每 0.5 秒都看幻灯片。
        thumb：整个画面的 160×90 灰度缩略图（board_capture 已经算好的，省一次缩放）。
        手动框的投影幕（摄像头拍的）不在此列：那里停留不到 4 秒的页本来就不存（见 SlideSource.finish）。"""
        cur = self._thumbs(frame, thumb)
        prev = self.__dict__.get("probe") or {}                   # 续跑时读回来的旧进度里没有这一项
        self.probe = cur
        return any(self._differs(k, prev.get(k), th, frame.shape) for k, th in cur.items())

    def changed_between(self, f0, th0, f1, th1):
        """快速模式只解关键帧时用（board_capture 的 keyframe_frames）：两个相邻关键帧之间，正在看的电脑画面翻没翻页。
        和 flipped 的判断一样，但不改动任何记录（之后还要按时间顺序逐帧调用 flipped / step）。"""
        a, b = self._thumbs(f0, th0), self._thumbs(f1, th1)
        return any(self._differs(k, a.get(k), th, f1.shape) for k, th in b.items())

    def close(self):
        for src in list(self.manual.values()) + list(self.pip.values()) + [self.auto]:
            src.finish()
        slide_times.annotate(self.store.records)                  # 时间轴里的位置（t_main）和对应的讲课时段（spans）
