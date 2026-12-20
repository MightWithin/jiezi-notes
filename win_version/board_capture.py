#!/usr/bin/env python3
"""
board_capture.py — 从固定机位的板书课视频里，在擦黑板之前自动截取完整、去掉老师遮挡的板书；
PPT 画面另存为幻灯片。支持多块、可上下推拉的黑板。

用法:
    python board_capture.py 课程.mp4                       # 输出到 “课程_板书/”
    python board_capture.py 课程.mp4 -o 输出文件夹 --debug   # 额外输出调试视频
    python board_capture.py 课程.mp4 --start 600 --end 1800 # 只处理 10:00–30:00

原理（每块黑板独立处理）:
  1. 第一遍快速扫描：找出画面里的黑板（绿色/深色大矩形），确定每块板的左右范围和高度。
  2. 逐帧跟踪每块板的上下位置（推拉黑板），把板子"摆正"到它自己的坐标系里。
  3. 虚拟黑板：每个像素只在没被挡住（老师、投影仪等）时才更新，取最近 3 次可见观测的中值，
     所以虚拟黑板上没有人，被挡住的字也不会丢。
  4. 在虚拟黑板上提取粉笔字迹；已有字迹大面积消失（擦黑板）时，保存消失之前内容最满的那一帧。
  5. 去重：一张截图的内容几乎完全包含在同一块板的另一张截图里，就删掉它。
  6. 输出原图（去人）、增强版、白底打印版、PPT 幻灯片，以及 index.html 预览。
"""
import argparse, copy, functools, json, os, pickle, shutil, subprocess, sys, time, html
from collections import deque
import numpy as np
import cv2
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slide_capture

# ============================================================================ 工具函数

def nfr(seconds, fps, minimum=1):
    """把"秒"换算成"帧数"（分析帧率可调，所有时间相关的阈值都按秒定义）。"""
    return max(minimum, int(round(seconds * fps)))

def odd(x):
    x = max(3, int(round(x)))
    return x if x % 2 else x + 1

def ell(k):
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))

def fmt_t(t):
    t = int(round(t)); return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"

def fmt_tf(t):
    return fmt_t(t).replace(":", "-")

def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,r_frame_rate:stream_side_data=rotation:stream_tags=rotate:format=duration",
                        "-of", "json", path], capture_output=True, text=True)
    if r.returncode != 0:      # 不同版本的 ffprobe 参数不一样
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height,r_frame_rate:stream_tags=rotate:format=duration",
                            "-of", "json", path], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"无法读取视频：{r.stderr.strip()}")
    j = json.loads(r.stdout); s = j["streams"][0]
    w, h = int(s["width"]), int(s["height"])
    rot = 0
    for sd in s.get("side_data_list", []) or []:
        if "rotation" in sd: rot = int(float(sd["rotation"]))
    if "tags" in s and "rotate" in s["tags"]: rot = int(s["tags"]["rotate"])
    if abs(rot) % 180 == 90: w, h = h, w
    n, d = s["r_frame_rate"].split("/")
    return dict(w=w, h=h, fps=float(n) / max(1.0, float(d)), dur=float(j["format"].get("duration", 0) or 0))

USE_HWACCEL = sys.platform == "darwin"     # Mac 上用 VideoToolbox 硬件解码

def read_frames(path, info, fps=None, width=None, keyframes=False, start=0.0, end=None):
    """用 ffmpeg 解码，逐帧产出 (t, BGR 图像)。Mac 上先试硬件解码，一帧都解不出来就自动退回软件解码。"""
    global USE_HWACCEL
    got = False
    if USE_HWACCEL:
        for item in _read_frames(path, info, fps, width, keyframes, start, end, hw=True):
            got = True
            yield item
        if got: return
        USE_HWACCEL = False
    yield from _read_frames(path, info, fps, width, keyframes, start, end, hw=False)

def _read_frames(path, info, fps, width, keyframes, start, end, hw):
    args = ["ffmpeg", "-v", "error", "-nostdin"]
    if hw: args += ["-hwaccel", "videotoolbox"]
    if keyframes: args += ["-skip_frame", "nokey"]
    if start: args += ["-ss", f"{start:.3f}"]
    args += ["-i", path]
    if end: args += ["-t", f"{end - start:.3f}"]
    ow, oh = info["w"], info["h"]
    vf = []
    if fps: vf.append(f"fps={fps}")
    if width and width < ow:
        oh = int(round(info["h"] * width / info["w"] / 2)) * 2; ow = width
        vf.append(f"scale={ow}:{oh}:flags=area")
    if vf: args += ["-vf", ",".join(vf)]
    if keyframes: args += ["-vsync", "vfr"]
    args += ["-an", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=ow * oh * 3 * 4)
    n = ow * oh * 3; i = 0
    try:
        while True:
            buf = p.stdout.read(n)
            if len(buf) < n: break
            t = start + (i / fps if fps else 0.0)
            yield t, np.frombuffer(buf, np.uint8).reshape(oh, ow, 3)
            i += 1
    finally:
        p.stdout.close(); p.kill(); p.wait()

def keyframe_interval(path, start=0.0):
    """视频的关键帧间隔（秒）。只看开头 60 秒。"""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
                        "-show_entries", "frame=best_effort_timestamp_time", "-of", "csv=p=0",   # 新旧版 ffprobe 都有这个字段
                        "-read_intervals", f"{start:.3f}%+60", path], capture_output=True, text=True)
    ts = []
    for line in r.stdout.split():
        try: ts.append(float(line.strip(",").split(",")[0]))
        except ValueError: pass
    if len(ts) < 3: return None
    return float(np.median(np.diff(ts)))

def _pack(m):
    return np.packbits(m.astype(bool), axis=None)

def _unpack(b, shape):
    return np.unpackbits(b, count=shape[0] * shape[1]).reshape(shape).astype(bool)

def lab_f(img):
    return cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)

def vmax(img):
    b, g, r = cv2.split(img)
    return cv2.max(cv2.max(b, g), r)

def med3(a, b, c):
    return np.maximum(np.minimum(a, b), np.minimum(np.maximum(a, b), c))

def remove_small(mask, min_area):
    n, lab, st, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    if n <= 1: return mask.astype(bool)
    keep = st[:, cv2.CC_STAT_AREA] >= min_area; keep[0] = False
    return keep[lab]

def text_like(mask):
    """只保留像字的笔画：去掉很小的噪点、很长的横线（板框边缘）和很长的竖线（擦痕、板边）。"""
    H, W = mask.shape
    n, lab, st, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    if n <= 1: return mask.astype(bool)
    w, h, a = st[:, 2], st[:, 3], st[:, 4]
    keep = (a >= 8) & (w < 0.3 * W) & (h < 0.45 * H) & ~((w > 0.1 * W) & (w > 6 * h))
    keep[0] = False
    return keep[lab]

def containment(a, b_dil):
    na = int(a.sum())
    return 1.0 if na == 0 else float((a & b_dil).sum()) / na

# ============================================================================ 黑板颜色模型

class BoardColor:
    """判断像素是否"黑板色"。绿板用 Lab 的 a 通道（偏绿），黑板用亮度。"""
    def __init__(self, mode, a_thr=120.0, L_thr=90.0):
        self.mode, self.a_thr, self.L_thr = mode, a_thr, L_thr

    def mask(self, lab, loose=False):
        if self.mode == "green":
            thr = getattr(self, "a_loose", self.a_thr) if loose else self.a_thr
            return (lab[..., 1] < thr) & (lab[..., 0] > 25) & (lab[..., 0] < 175)
        return lab[..., 0] < self.L_thr

    @staticmethod
    def estimate(labs):
        a = np.concatenate([l[..., 1].ravel()[::7] for l in labs])
        L = np.concatenate([l[..., 0].ravel()[::7] for l in labs])
        green = a < 121
        if green.mean() > 0.06:
            ab = float(np.median(a[green]))
            bc = BoardColor("green", a_thr=float(np.clip((ab + 128) / 2, 112, 124)))
            bc.a_loose = float(np.clip(128 - 0.2 * (128 - ab), 118, 126))   # 板边偏灰时用的宽松阈值
            return bc
        t, _ = cv2.threshold(L.astype(np.uint8).reshape(-1, 1), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return BoardColor("dark", L_thr=float(min(t, 110)))

def board_color_from(crops):
    """手动框出了黑板时，直接用框里的像素确定板面颜色（有的摄像头颜色很淡，绿板只比灰墙偏绿一点点）。"""
    px = np.concatenate([c.reshape(-1, 3)[::5] for c in crops])
    L, a = px[:, 0], px[:, 1]
    core = px[(L > np.percentile(L, 10)) & (L < np.percentile(L, 70))]      # 去掉粉笔字和反光
    a0 = float(np.median(core[:, 1])); L90 = float(np.percentile(core[:, 0], 90))
    if a0 < 126.5:
        bc = BoardColor("green", a_thr=float(min(127.0, a0 + max(2.5, 0.5 * (128 - a0)))))
        bc.a_loose = float(min(127.5, bc.a_thr + max(1.0, 0.2 * (128 - a0))))
        return bc
    return BoardColor("dark", L_thr=float(min(L90 + 20, 140)))

def fit_bg(lab_img, size=160, init_mask=None):
    """鲁棒二次曲面拟合板面底色（Lab）。粉笔、人、投影仪都作为离群点剔除。"""
    H, W = lab_img.shape[:2]
    h = max(8, int(round(H * size / W)))
    s = cv2.resize(lab_img, (size, h), interpolation=cv2.INTER_AREA).reshape(-1, 3)
    ys, xs = np.mgrid[0:h, 0:size].astype(np.float32)
    xs = (xs / size * 2 - 1).ravel(); ys = (ys / h * 2 - 1).ravel()
    A = np.stack([np.ones_like(xs), xs, ys, xs * xs, xs * ys, ys * ys], 1)
    Ls = s[:, 0]
    if init_mask is not None:            # 用"黑板色"像素做初始内点（深色衣服不会被当成黑板）
        mask = cv2.resize(init_mask.astype(np.uint8), (size, h), interpolation=cv2.INTER_NEAREST).ravel() > 0
        if mask.mean() < 0.2: mask = Ls <= np.percentile(Ls, 70)
    else:
        mask = Ls <= np.percentile(Ls, 70)
    coef = None
    for _ in range(4):
        if mask.sum() < 30: break
        coef, *_ = np.linalg.lstsq(A[mask], s[mask], rcond=None)
        res = np.linalg.norm(s - A @ coef, axis=1)
        sig = 1.4826 * np.median(res[mask]) + 1e-3
        mask = res < max(2.5 * sig, 6.0)
    if coef is None:
        coef, *_ = np.linalg.lstsq(A, s, rcond=None)
    pred = (A @ coef).reshape(h, size, 3).astype(np.float32)
    return cv2.resize(pred, (W, H), interpolation=cv2.INTER_LINEAR)

# ============================================================================ 黑板矩形检测

DET_W = 960   # 检测用的缩小宽度

def find_rects(lab, bc, min_w=0.15, min_h=0.08):
    """在缩小图里找"黑板色"的大矩形（每块板一个）。被老师挡成两半的同一块板会被合并。
    min_w / min_h：板最小的宽 / 高（占画面的比例）；手动框了比较小的板时会调小。"""
    H, W = lab.shape[:2]
    m = bc.mask(lab).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, ell(3))
    m = cv2.erode(m, ell(5))                               # 切断相邻板块之间的细边框
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    rects = []
    for c in cnts:
        x, y, w, h = cv2.boundingRect(c)
        if w < 0.4 * min_w * W or h < min_h * H: continue
        filled = np.zeros((h, w), np.uint8); cv2.drawContours(filled, [c - [x, y]], -1, 1, -1)
        if filled.mean() < 0.7: continue
        rects.append([x - 2, y - 2, w + 4, h + 4])
    # 合并同一行、上下边对齐、左右相邻的矩形（老师站在板前把板切成两半）
    rects.sort(key=lambda r: r[0])
    merged = []
    for r in rects:
        for q in merged:
            if abs(q[1] - r[1]) <= 4 and abs(q[3] - r[3]) <= 5 and r[0] - (q[0] + q[2]) < 0.12 * W:
                x0 = min(q[0], r[0]); x1 = max(q[0] + q[2], r[0] + r[2])
                q[0], q[2] = x0, x1 - x0; q[1] = min(q[1], r[1]); break
        else:
            merged.append(list(r))
    return [tuple(r) for r in merged if r[2] >= min_w * W]

def rect_limits(cinfo, info):
    """找板时用的最小宽 / 高：比最小的那块板再小一些。自动识别的板都比默认值大，结果不变。"""
    if not cinfo: return 0.15, 0.08
    mw = min((c["x1"] - c["x0"]) for c in cinfo) / info["w"]
    mh = min(min(c["heights"]) for c in cinfo) / info["h"]
    return min(0.15, 0.6 * mw), min(0.08, 0.5 * mh)

def manual_columns(settings, frames, labs, info):
    """把手动框的黑板变成"列"。返回 (列, 板面颜色)；框选时的画面在这个视频里找不到时返回 None（改用自动识别）。
    手动框的位置不用很准：会用同一位置自动找到的板边来校正左右边界和板高。"""
    s = info["w"] / DET_W
    layouts = settings["layouts"]
    matcher = slide_capture.LayoutMatcher(settings, info["w"], info["h"])
    with_boards = {i for i, L in enumerate(layouts) if L["boards"]}
    hit = [i for i, f in enumerate(frames) if matcher.match(f)[0] in with_boards]
    if len(hit) < max(2, 0.03 * len(frames)):
        print("    手动框的黑板位置和这个视频的画面对不上（换了教室或机位？），改为自动找黑板。")
        return None
    boards = [b for L in layouts for b in L["boards"]]
    crops = []
    for i in hit[:60]:
        for b in boards:
            c = labs[i][int(b["y"] / s):int((b["y"] + b["h"]) / s), int(b["x"] / s):int((b["x"] + b["w"]) / s)]
            if c.size: crops.append(c)
    bc = board_color_from(crops)
    W, H = info["w"] / s, info["h"] / s
    mw = min(0.15, 0.6 * min(b["w"] for b in boards) / info["w"]); mh = min(0.08, 0.5 * min(b["h"] for b in boards) / info["h"])
    per_frame = [find_rects(labs[i], bc, mw, mh) for i in hit]
    out = []
    for b in boards:
        x0, x1, y, h = b["x"], b["x"] + b["w"], b["y"], b["h"]
        got = []
        for rs in per_frame:
            for (rx, ry, rw, rh) in rs:
                RX0, RX1, RY, RH = rx * s, (rx + rw) * s, ry * s, rh * s
                if min(RX1, x1) - max(RX0, x0) < 0.7 * (x1 - x0): continue
                if abs((RX1 - RX0) - (x1 - x0)) > 0.25 * (x1 - x0) or abs(RH - h) > 0.2 * h: continue
                if not b["movable"] and abs(RY - y) > 0.15 * h: continue
                got.append((RX0, RX1, RY, RH))
        refined = len(got) >= 3
        if refined:
            g = np.median(np.array(got), axis=0)
            x0, x1, h = int(g[0]), int(g[1]), float(g[3])
            if not b["movable"]: y = int(round(g[2]))
        out.append(dict(x0=int(max(0, x0)), x1=int(min(info["w"], x1)), heights=[float(h)],
                        fixed_y=None if b["movable"] else int(y),
                        max_tracks=int(b["count"] + 1) if b["movable"] else 1, seen=len(hit) / len(frames),
                        manual=True, h_tol=0.04 if refined else 0.12, _name=b["name"], _y=y))
    # 命名：按左右顺序；同一左右位置上下有几块固定板时再加"上/下"
    out.sort(key=lambda c: (c["x0"], c["_y"]))
    groups = []
    for c in out:
        for g in groups:
            if min(c["x1"], g[0]["x1"]) - max(c["x0"], g[0]["x0"]) > 0.5 * min(c["x1"] - c["x0"], g[0]["x1"] - g[0]["x0"]):
                g.append(c); break
        else:
            groups.append([c])
    base = {1: ["板"], 2: ["左", "右"], 3: ["左", "中", "右"]}.get(len(groups), [f"第{i + 1}列" for i in range(len(groups))])
    used = set()
    for gi, g in enumerate(groups):
        g.sort(key=lambda c: c["_y"])
        sub = [""] if len(g) == 1 else ({2: ["上", "下"], 3: ["上", "中", "下"]}.get(len(g)) or [str(k + 1) for k in range(len(g))])
        for c, sfx in zip(g, sub):
            nm = c.pop("_name") or (base[gi] + sfx)
            nm = "".join(ch for ch in nm if ch not in '\\/:*?"<>| ')[:8] or (base[gi] + sfx)
            while nm in used: nm += "'"
            used.add(nm); c["name"] = nm; c.pop("_y")
    out = [c for g in groups for c in g]
    for c in out:
        kind = "固定" if c["fixed_y"] is not None else f"可推拉，{c['max_tracks'] - 1} 块"
        print(f"    {c['name']}（手动，{kind}）: x={c['x0']}–{c['x1']}，板高 {int(c['heights'][0])}")
    return out, bc

def pass1(path, info, args, settings=None):
    print("[1/3] 快速扫描视频，寻找黑板 ...", flush=True)
    s = info["w"] / DET_W
    frames = []
    start, end = args.start, args.end
    span = (end or info["dur"]) - start
    # 只解码关键帧来取样（不用把整个视频解码一遍）；关键帧太稀疏时才退回按时间间隔取样
    gop = keyframe_interval(path, start)
    if gop is not None and gop <= 15:
        stride = max(1, int(round(span / gop / 150)))
        for i, (t, f) in enumerate(read_frames(path, info, width=DET_W, keyframes=True, start=start, end=end)):
            if i % stride == 0: frames.append(f.copy())
    if len(frames) < 20:
        frames = []
        for t, f in read_frames(path, info, width=DET_W, fps=max(0.02, min(1.0, 150.0 / max(span, 1))), start=start, end=end):
            frames.append(f.copy())
            if len(frames) >= 150: break
    frames = frames[:200]
    if not frames: sys.exit("视频解码失败。")
    labs = [lab_f(f) for f in frames]
    bc = BoardColor.estimate(labs)
    if args.roi:
        x, y, w, h = args.roi
        return [dict(name="板", x0=x, x1=x + w, heights=[h], fixed_y=y, max_tracks=1, seen=1.0)], bc, frames
    if settings and any(L["boards"] for L in settings["layouts"]):
        mc = manual_columns(settings, frames, labs, info)
        if mc is not None:
            return mc[0], mc[1], frames
    per_frame = [find_rects(l, bc) for l in labs]
    # 按左右范围聚类成"列"
    cols = []
    for i, rs in enumerate(per_frame):
        for (x, y, w, h) in rs:
            for c in cols:
                cx0, cx1 = np.median(c["x0"]), np.median(c["x1"])
                inter = max(0, min(cx1, x + w) - max(cx0, x)); uni = max(cx1, x + w) - min(cx0, x)
                if inter / uni > 0.7:
                    c["x0"].append(x); c["x1"].append(x + w); c["h"].append(h); c["y"].append(y); c["f"].append(i); break
            else:
                cols.append(dict(x0=[x], x1=[x + w], h=[h], y=[y], f=[i]))
    nfr = len(frames)
    # 黑板只在一小部分时间里出现（大部分时间是电脑画面）也要找到：出现在 4% 以上的取样画面里就算
    cols = [c for c in cols if len(set(c["f"])) >= max(4, 0.04 * nfr)]
    cols.sort(key=lambda c: -len(c["f"]))
    out = []
    for c in cols:
        xs0, xs1 = sorted(c["x0"]), sorted(c["x1"])
        k = min(2, len(xs0) - 1)
        x0, x1 = float(xs0[k]), float(xs1[-1 - k])            # 光斑、老师会让检测偏窄，取接近最宽的
        if any(min(x1, o["x1"] / s) - max(x0, o["x0"] / s) > 0.3 * (x1 - x0) for o in out): continue
        # 高度可能有几种（比如大小不同的板），聚类后保留常见的
        hs = sorted(c["h"]); classes = []
        for h in hs:
            if classes and h - classes[-1][-1] <= max(3, 0.03 * h): classes[-1].append(h)
            else: classes.append([h])
        heights = [float(np.median(k)) * s for k in classes if len(k) >= max(3, 0.1 * len(hs))]
        if not heights: continue
        heights = [h for h in heights if h >= 0.85 * max(heights)]    # 被挡住一半的板不算一种"板高"
        # 用"黑板色"列剖面把左右边界往外扩到真正的板边（板边常有阴影、光斑，检测框会偏窄）
        X0, X1 = int(x0), int(x1)
        prof = []
        for (fi, yy, hh) in zip(c["f"], c["y"], c["h"]):
            band = bc.mask(labs[fi][int(yy + 0.15 * hh):int(yy + 0.85 * hh)], loose=True)
            prof.append(band.mean(axis=0))
        if prof:
            pf = np.median(np.stack(prof[:60]), axis=0)
            lim = int(0.05 * (X1 - X0))
            L0, L1 = X0, X1
            while X0 > 0 and L0 - X0 < lim and pf[X0 - 1] >= 0.5: X0 -= 1
            while X1 < len(pf) and X1 - L1 < lim and pf[X1] >= 0.5: X1 += 1
            x0, x1 = float(X0), float(X1)
        cnt = np.bincount(c["f"]).max()
        out.append(dict(x0=int(max(0, x0 * s)), x1=int(min(info["w"], x1 * s)), heights=heights, fixed_y=None,
                        max_tracks=int(min(6, cnt + 1)), seen=len(set(c["f"])) / nfr))
    if not out:
        print("    没有找到黑板：只截幻灯片 / 投影画面。如果其实有黑板，可以运行「选择区域」手动框出来。")
        return [], bc, frames
    out.sort(key=lambda c: c["x0"])
    names = {1: ["板"], 2: ["左", "右"], 3: ["左", "中", "右"]}.get(len(out), [f"第{i + 1}列" for i in range(len(out))])
    for i, c in enumerate(out):
        c["name"] = names[i]
        print(f"    {c['name']}: x={c['x0']}–{c['x1']}，板高 {', '.join(str(int(h)) for h in c['heights'])}，"
              f"同时最多 {c['max_tracks'] - 1} 块，出现在 {c['seen']:.0%} 的画面中")
    return out, bc, frames

# ============================================================================ 板块：定位 + 虚拟黑板 + 擦除检测

class Canvas:
    """板块坐标系里的"去人"黑板：每个像素 = 最近 3 次可见观测的中值。
    从没被看见过的像素（一直被挡着）用板面底色填充，并且不参与字迹判断。"""
    def __init__(self, shape):
        z = np.zeros(shape, np.uint8)
        self.o0, self.o1, self.o2, self.img = z.copy(), z.copy(), z.copy(), z.copy()
        self.seen = np.zeros(shape[:2], bool); self.n = 0

    def update(self, frame, vis, bg_bgr):
        first = vis & ~self.seen
        m = np.repeat(vis[..., None], 3, axis=2)
        np.copyto(self.o2, self.o1, where=m)
        np.copyto(self.o1, self.o0, where=m)
        np.copyto(self.o0, frame, where=m)
        if first.any():
            f = np.repeat(first[..., None], 3, axis=2)
            np.copyto(self.o1, frame, where=f); np.copyto(self.o2, frame, where=f)
        self.seen |= vis
        self.img = med3(self.o0, self.o1, self.o2)
        if not self.seen.all():
            self.img = np.where(self.seen[..., None], self.img, bg_bgr)
        self.n += 1

class Segmenter:
    """擦除检测状态机：维护本段内容最满的状态 best。
    已有字迹消失超过 erase_frac（默认 30%）并持续 1.5 秒 → 判定擦黑板，输出 best。
    消失得比这少（擦掉一部分改写）一律当作正常修改，没有时间限制。"""
    def __init__(self, area, args, sink):
        self.lam = args.erase_frac
        self.eps_abs = max(60, int(area * 0.0002))
        self.theta_abs = max(300, int(area * args.erase_min_area))
        self.hist_len = nfr(12, args.fps, 6)          # 保留最近约 12 秒的状态
        self.persist = nfr(1.5, args.fps, 2)          # 字迹消失要持续约 1.5 秒（至少 2 帧）才算擦除
        self.sink = sink
        self.first_t = None                           # 每个笔画像素在本段第一次出现的时间（用来算"写到一半"的时间）
        self.reset()

    def reset(self):
        self.best = None; self.cool = False; self.above = 0
        self.streak = None; self.hist = deque(maxlen=self.hist_len); self.prev_ink = None; self.last_loss = 0
        self.seg_start = None; self.cool_since = 0
        # first_t 不在这里清空：切 PPT、推走再推回来之后，板上的字还是原来那些时间写的

    def _mark(self, t, ink):
        if self.first_t is None or self.first_t.shape != ink.shape:
            self.first_t = np.full(ink.shape, np.inf, np.float32)
        new = ink & np.isinf(self.first_t)
        if new.any(): self.first_t[new] = t

    def t_half(self, rec):
        """这张截图上的字大约写到一半的时间 = 笔画像素第一次出现时间的中位数。"""
        if self.first_t is None or self.first_t.shape != rec["ink"].shape: return rec["t"]
        v = self.first_t[rec["ink"]]
        v = v[np.isfinite(v)]
        return float(np.median(v)) if v.size else rec["t"]

    def _set_best(self, cur):
        """更新"最满"的状态。t_done = 板面最后一次有明显新字的时间。"""
        b = self.best
        if b is None:
            cur["t_done"] = cur["t"]
        else:
            new = int((cur["ink"] & ~cv2.dilate(b["ink"].astype(np.uint8), ell(5)).astype(bool)).sum())
            cur["t_done"] = cur["t"] if new > max(40, 0.004 * b["n"]) else b.get("t_done", b["t"])
        self.best = cur

    def _out(self, rec, reason):
        rec.setdefault("t_done", rec["t"])
        rec["t_half"] = min(self.t_half(rec), rec["t_done"])
        self.sink(rec, self.seg_start, reason)

    def step(self, t, S, ink, img, known=None, extra=None):
        """known：虚拟黑板上"确实看见过"的区域。没看见的地方（一直被挡、或刚被判为老师残影）
        没有字不代表字被擦了，不能算作"消失"。"""
        cur = dict(t=t, S=S, ink=ink, img=img, n=int(ink.sum()))
        if extra: cur.update(extra)
        self.hist.append(cur)
        self._mark(t, ink)
        if self.best is None:
            self._set_best(cur); self.seg_start = t; self.prev_ink = ink
            return 0, 0
        Smax = cv2.dilate(S, ell(7))
        if self.cool:
            lm = self.prev_ink & (Smax < 1)
            if known is not None: lm &= known
            lost_prev = int(lm.sum())
            self.prev_ink = ink
            if lost_prev > self.eps_abs: self.last_loss = t
            if t - self.last_loss >= 3.0 or t - self.cool_since > 90:
                self.cool = False; self._set_best(cur); self.seg_start = t; self.streak = None
                # 擦掉的地方重新计时；没擦的字保留原来的书写时间
                if self.first_t is not None and self.first_t.shape == ink.shape:
                    self.first_t[~cv2.dilate(ink.astype(np.uint8), ell(5)).astype(bool)] = np.inf
            return 0, 0
        self.prev_ink = ink
        b = self.best
        lm = b["ink"] & (Smax < 0.5 * b["S"])
        if known is not None: lm &= known
        lost = int(lm.sum())
        eps = max(self.eps_abs, 0.008 * b["n"])
        theta = max(self.theta_abs, self.lam * b["n"])
        if lost < theta:
            # 没擦，或者只擦了一小部分（改写、擦掉一个圈）：正常内容。
            # best 只在字不比它少时更新，所以慢慢擦也会累积到阈值，不会被"小修改"一点点吃掉。
            self.above = 0; self.streak = None
            if cur["n"] >= b["n"] - eps: self._set_best(cur)
        else:
            if self.streak is None: self.streak = t
            self.above += 1
            if self.above >= self.persist:
                self.emit("擦除前", self.streak)
                self.cool = True; self.cool_since = t; self.last_loss = t
        return lost, theta

    def emit(self, reason, before=None):
        b = self.best
        if b is None: return
        self._out(b, reason)
        pool = [h for h in self.hist if (before is None or h["t"] < before) and h["t"] > b["t"]]
        if pool:
            h = max(pool, key=lambda z: z["n"])
            if h["n"] > b["n"]:
                self._out(h, reason)

    def flush(self, reason):
        if self.best is not None and not self.cool:
            self.emit(reason)
            if self.hist and self.hist[-1]["t"] != self.best["t"]:
                h = self.hist[-1]
                more = int((h["ink"] & ~cv2.dilate(self.best["ink"].astype(np.uint8), ell(5)).astype(bool)).sum())
                h.setdefault("t_done", h["t"] if more > max(40, 0.004 * self.best["n"]) else self.best.get("t_done", h["t"]))
                self._out(h, reason)
        elif self.cool and self.hist:
            self._out(self.hist[-1], reason)
        self.reset()

class Track:
    """一块板（在它自己的坐标系里）：虚拟黑板 + 擦除检测。"""
    def __init__(self, tid, col, Hp, y, info, bc, args, sink):
        self.col = col; self.tid = tid; self.name = f"{col['name']}{tid}"
        mx = int(round((col["x1"] - col["x0"]) * 0.002)); self.my = int(round(Hp * 0.012))
        self.x0, self.x1 = col["x0"] + mx, col["x1"] - mx
        self.Hfull = int(Hp); self.Hp = self.Hfull - 2 * self.my
        self.y = int(y); self.dx = 0; self.stable = 0; self.last_seen = -1e9
        self.W = self.x1 - self.x0
        self.FH = info["h"]
        self.bc = bc; self.args = args
        Wp, Hp = self.W, self.Hp
        self.k_top = odd(Wp / 70)
        self.k_thick = odd(Wp / 85)
        self.k_dil = odd(Wp / 40 * args.occ_margin)
        self.band = max(4, int(round(0.01 * Wp)))
        self.motion = deque(maxlen=nfr(4, args.fps, 2)); self.prev_gray = None; self.prev_occ = None
        self.warm = nfr(4, args.fps, 4)                # 虚拟黑板至少更新这么多次后才开始判断擦除
        self.bg_every = nfr(1.5, args.fps, 1)          # 板面底色多久重新拟合一次
        self.edge_every = nfr(10, args.fps, 5)
        self.scan_every = nfr(2, args.fps, 1)
        self.bg = None; self.bg_age = 99
        self.abs_thr = 20.0; self.ratio_thr = 0.25
        self.min_comp = max(4, int(Wp * Hp / 120000))
        self.canvas = None; self.quick = None; self.ref = None
        self.lastS = None; self.win = None; self.reg_dbg = None; self.edge_cut = None; self.edge_age = 0
        self.cover = None; self.reg_score = 0.0; self.scan_tick = 0
        self.last_raw = None; self.last_cov = None; self.last_refine = -1e9
        self.last_g4 = None; self.last_pos = None; self.last_full = -1e9; self.n_skip = 0; self.n_full = 0; self.n_ghost = 0
        self.seg = Segmenter(Wp * Hp, args, functools.partial(sink, self))
        # 真实画面库：最近 2 分钟的每一帧 + 更早的每 10 秒一帧（最多约 25 分钟）
        self.bank = deque(maxlen=nfr(120, args.fps, 20)); self.bank_old = deque(maxlen=150)
        self.last_dbg = None

    def crop(self, frame, y=None, dx=None):
        """按板的位置（上下 y、左右微小偏移 dx）裁出板面。超出画面的部分补 0 并标为不可见。"""
        y0 = (self.y if y is None else y) + self.my; y1 = y0 + self.Hp
        x0 = self.x0 + (self.dx if dx is None else dx); x1 = x0 + self.W
        FH, FW = frame.shape[:2]
        if y0 >= 0 and y1 <= FH and x0 >= 0 and x1 <= FW:
            return np.ascontiguousarray(frame[y0:y1, x0:x1]), None
        out = np.zeros((self.Hp, self.W, 3), np.uint8); valid = np.zeros((self.Hp, self.W), bool)
        a, b = max(0, y0), min(FH, y1); c, d = max(0, x0), min(FW, x1)
        if b > a and d > c:
            out[a - y0:b - y0, c - x0:d - x0] = frame[a:b, c:d]; valid[a - y0:b - y0, c - x0:d - x0] = True
        return out, valid

    # ---------------------------------------------------------------- 上下位置配准
    M, S = 16, 12

    def profile(self, frame, r0, r1):
        a, b = int(self.x0 + 0.05 * self.W), int(self.x1 - 0.05 * self.W)
        out = np.zeros(r1 - r0, np.float32)
        q0, q1 = max(0, r0), min(self.FH, r1)
        if q1 > q0:
            out[q0 - r0:q1 - r0] = self.bc.mask(lab_f(frame[q0:q1, a:b:6])).mean(axis=1)
        return out

    def set_ref(self, frame, y):
        self.ref = self.profile(frame, y - self.M, y + self.Hfull + self.M)
        # 用剖面找到板面内部（去掉上下板框和粉笔槽），再往里收一点
        inside = np.nonzero(self.ref >= 0.35)[0]
        if len(inside) > 0.5 * self.Hfull:
            top, bot = inside[0] - self.M, inside[-1] - self.M
            pad = 3
            self.my = int(top + pad); self.Hp = int(bot - top + 1 - 2 * pad)

    def covered_frame_rows(self, r0, r1, cover):
        """帧里 [r0, r1) 这些行中，被别的（前面的）板挡住的行。"""
        m = np.zeros(r1 - r0, bool)
        for a, b in cover or ():
            a, b = max(a, r0), min(b, r1)
            if b > a: m[a - r0:b - r0] = True
        return m

    def cover_rows(self, y, cover):
        """板面裁剪图（Hp 行）里被前面的板挡住的行。"""
        r0 = y + self.my
        return self.covered_frame_rows(r0, r0 + self.Hp, cover)

    def register(self, frame, y0, cover=None):
        """用"黑板色"行剖面的梯度（主要是上下板框两条边）做一维匹配，精确到 1 像素。失败返回 None。
        cover：被前面的板挡住的帧行区间。这些行不参与匹配（交错的推拉黑板，后面那块只露出一部分）。"""
        M, S, L = self.M, self.S, len(self.ref)
        r0 = y0 - M - S
        p = self.profile(frame, r0, r0 + L + 2 * S)
        valid = ~self.covered_frame_rows(r0, r0 + L + 2 * S, cover)
        dp = np.diff(p); vd = valid[1:] & valid[:-1]
        dr_full = np.diff(self.ref)
        best, k = -1.0, 0
        for j in range(2 * S + 1):
            v = vd[j:j + L - 1]
            if v.sum() < 0.25 * L: continue
            seg = dp[j:j + L - 1][v]; dr = dr_full[v]
            seg = seg - seg.mean(); dr = dr - dr.mean()
            c = float(seg @ dr) / (np.linalg.norm(seg) * np.linalg.norm(dr) + 1e-6)
            if c > best: best, k = c, j
        self.reg_score = best
        if best < 0.5: return None
        # 注意：参考剖面不随时间更新。若用"当前对齐结果"去更新参考，对齐有一两个像素的偏差就会
        # 被写进参考，下一次再偏一点，位置会越漂越远（实测上板曾从 228 漂到 280）。
        return y0 - S + k

    def quick_ink(self, img):
        """用于"这是哪块板"匹配的粗略字迹图（半分辨率）。"""
        sm = cv2.resize(img, (img.shape[1] // 2, img.shape[0] // 2), interpolation=cv2.INTER_AREA)
        V = vmax(sm)
        th = V.astype(np.int16) - cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(odd(self.W / 140))).astype(np.int16)
        return th >= self.abs_thr

    # ---------------------------------------------------------------- 遮挡（老师、投影仪等）
    def occluder(self, img):
        """找出挡住板面的东西（老师、投影仪、话筒……）。在半分辨率上算（遮挡区本来就要外扩二三十像素，
        半分辨率足够），最后放大回原尺寸。"""
        H0, W0 = img.shape[:2]
        h2 = cv2.resize(img, (W0 // 2, H0 // 2), interpolation=cv2.INTER_AREA)
        lab = lab_f(h2)
        if self.bg is None or self.bg_age >= self.bg_every:
            bgh = fit_bg(lab, init_mask=self.bc.mask(lab)); self.bg_age = 0
            self.bg_half = bgh
            self.bg = cv2.resize(bgh, (W0, H0), interpolation=cv2.INTER_LINEAR)
            self.bg_bgr = cv2.cvtColor(np.clip(self.bg, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR)
        self.bg_age += 1
        d = lab - self.bg_half
        D = np.sqrt((0.5 * d[..., 0]) ** 2 + (1.5 * d[..., 1]) ** 2 + (1.5 * d[..., 2]) ** 2)
        bb = max(2, self.band // 2)                               # 边缘一圈（板框）不参与判断
        D[:bb] = 0; D[-bb:] = 0; D[:, :bb] = 0; D[:, -bb:] = 0
        gray = cv2.cvtColor(h2, cv2.COLOR_BGR2GRAY)
        if self.prev_gray is not None and self.prev_gray.shape == gray.shape:
            mv = (cv2.absdiff(gray, self.prev_gray) > 18).astype(np.uint8)
            self.motion.append(cv2.morphologyEx(mv, cv2.MORPH_OPEN, ell(3)))
        self.prev_gray = gray
        motion = np.zeros_like(gray, np.uint8)
        for m in self.motion: motion |= m
        kt = max(3, int(self.k_thick / 2) | 1)                  # 原分辨率核大小的一半（向下取奇数）
        motion = cv2.dilate(motion, ell(kt))
        Hh, Ww = gray.shape
        k = ell(kt)
        hi = cv2.morphologyEx((D > 24).astype(np.uint8), cv2.MORPH_OPEN, k)
        n, lab_cc, st, _ = cv2.connectedComponentsWithStats(hi, connectivity=8)
        occ = np.zeros((Hh, Ww), np.uint8)
        if n > 1:
            x, y, w, h, a = st[:, 0], st[:, 1], st[:, 2], st[:, 3], st[:, 4]
            e = bb + 2
            keep = (y + h >= Hh - e) | (y <= e) | (x <= e) | (x + w >= Ww - e) | (a > 0.15 * Hh * Ww)
            mov = np.bincount(lab_cc[motion > 0].ravel(), minlength=n)
            keep |= mov > 0.02 * a
            keep[0] = False
            occ = keep[lab_cc].astype(np.uint8)
        # 滞后阈值：和老师主体相连、颜色差异小一些的部分（比如深色裤子在偏灰的板边）也算遮挡
        mid = cv2.morphologyEx((D > 13).astype(np.uint8), cv2.MORPH_OPEN, k)
        n2, lab2, st2, _ = cv2.connectedComponentsWithStats(mid, connectivity=8)
        if n2 > 1:
            hit = np.bincount(lab2[(occ > 0) | (motion > 0)].ravel(), minlength=n2) > 0
            hit[0] = False
            occ |= hit[lab2].astype(np.uint8)
        occ = cv2.morphologyEx(occ, cv2.MORPH_CLOSE, ell(kt))
        # 逐像素的颜色检查：明显比板面暗、或者带颜色但不亮的像素，不可能是粉笔或板面，
        # 一律当作遮挡（漏检的深色衣服、头发、皮肤等）。粉笔比板面亮，擦痕也偏亮，都不受影响。
        dL = self.bg_half[..., 0] - lab[..., 0]
        chroma = np.sqrt(d[..., 1] ** 2 + d[..., 2] ** 2)
        odd_px = ((dL > 20) | ((chroma > 20) & (dL > -15))).astype(np.uint8)
        odd_px[:bb] = 0; odd_px[-bb:] = 0; odd_px[:, :bb] = 0; odd_px[:, -bb:] = 0
        odd_px = cv2.morphologyEx(odd_px, cv2.MORPH_OPEN, ell(3))
        occ |= cv2.dilate(odd_px, ell(5))
        # 和上一帧的遮挡区合并（老师的边缘容易漏掉）
        if self.prev_occ is not None and self.prev_occ.shape == occ.shape:
            occ_now = occ.copy(); occ |= self.prev_occ
            self.prev_occ = occ_now
        else:
            self.prev_occ = occ.copy()
        occ = cv2.dilate(occ, ell((int(self.k_dil / 2) | 1) + 2))
        return cv2.resize(occ, (W0, H0), interpolation=cv2.INTER_NEAREST).astype(bool)

    def drop_dark_ghosts(self):
        """黑板上不会有"比板面暗很多的一大块"——那只能是漏检、被画进虚拟黑板的老师（深色衣服、头发）。
        把这些像素当作"没看见过"：不参与字迹判断（否则它们的边缘会被当成字，消失时又被当成擦黑板），
        截图里用板面底色填充；等下次露出来时直接用新画面覆盖。"""
        H0, W0 = self.canvas.img.shape[:2]
        L = cv2.cvtColor(cv2.resize(self.canvas.img, (W0 // 2, H0 // 2), interpolation=cv2.INTER_AREA),
                         cv2.COLOR_BGR2LAB)[..., 0].astype(np.float32)
        dark = ((self.bg_half[..., 0] - L) > 22).astype(np.uint8)
        kt = max(3, int(self.k_thick / 2) | 1)
        dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, ell(kt))
        if not dark.any(): return
        dark = cv2.dilate(dark, ell(5))
        m = cv2.resize(dark, (W0, H0), interpolation=cv2.INTER_NEAREST).astype(bool)
        self.canvas.seen[m] = False
        self.canvas.img[m] = self.bg_bgr[m]
        self.n_ghost += 1

    # ---------------------------------------------------------------- 粉笔
    def strength(self, img):
        V = vmax(img)
        op = cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(self.k_top))
        th = V.astype(np.float32) - op.astype(np.float32)
        ratio = th / np.maximum(op.astype(np.float32), 20.0)
        ink = (th >= self.abs_thr) & (ratio >= self.ratio_thr)
        # 粉笔字是细笔画（1080p 下一般 3–6 像素宽）。实心的亮块（手、粉笔头、磁贴、反光点）不算字。
        dist = cv2.distanceTransform(ink.astype(np.uint8), cv2.DIST_L2, 3)
        core = (dist > 4).astype(np.uint8)
        if core.any():
            ink &= ~(cv2.dilate(core, ell(11)).astype(bool))
        bx, by = max(3, int(round(0.008 * ink.shape[1]))), max(3, int(round(0.015 * ink.shape[0])))
        ink[:by] = False; ink[-by:] = False; ink[:, :bx] = False; ink[:, -bx:] = False   # 边缘的板框不算字
        # 靠边的整行/整列如果大部分不是黑板色（板框、粉笔槽、相邻的板），也不算字
        if self.edge_cut is None or self.edge_age > self.edge_every:
            bm = self.bc.mask(lab_f(img), loose=True)
            H, W = bm.shape
            rows = bm.mean(axis=1) < 0.4; cols = bm.mean(axis=0) < 0.25
            t = 0
            for i in range(int(0.08 * H)):
                if rows[i]: t = i + 1
            b = H
            for i in range(H - 1, int(0.92 * H), -1):
                if rows[i]: b = i
            l = 0
            for j in range(int(0.025 * W)):
                if cols[j]: l = j + 1
            r = W
            for j in range(W - 1, int(0.975 * W), -1):
                if cols[j]: r = j
            self.edge_cut = (t, b, l, r); self.edge_age = 0
        self.edge_age += 1
        t, b, l, r = self.edge_cut
        pad = 3
        ink[:t + pad] = False; ink[max(0, b - pad):] = False; ink[:, :l + pad] = False; ink[:, max(0, r - pad):] = False
        ink = remove_small(ink, self.min_comp)
        return np.where(ink, th, 0).astype(np.float32), ink

    def calibrate(self, img):
        V = vmax(img)
        op = cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(self.k_top))
        th = V.astype(np.float32) - op
        low = th[th < np.percentile(th, 85)]
        if low.size == 0: return
        med = float(np.median(low)); mad = float(np.median(np.abs(low - med))) * 1.4826
        self.abs_thr = float(np.clip(med + 7 * mad, 16, 40))

    # ---------------------------------------------------------------- 每帧
    def chalk_map(self, img):
        V = vmax(img)
        th = V.astype(np.float32) - cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(self.k_top)).astype(np.float32)
        return np.where(th >= self.abs_thr, th, 0).astype(np.float32)

    def refine_by_content(self, frame, y):
        """用板面上的字和虚拟黑板做相位相关，把位置校准到 1 像素以内。
        推拉黑板时板子左右也会晃几个像素，所以同时校准左右偏移。返回 (y, dx, 是否可信)。"""
        dx = self.dx; y_anchor = y
        if self.lastS is None or self.seg.best is None or self.seg.best["n"] < 300:
            return y, dx, False
        if self.win is None or self.win.shape != self.lastS.shape:
            self.win = cv2.createHanningWindow((self.W, self.Hp), cv2.CV_32F)
        ref = self.lastS
        for _ in range(3):
            a = self.chalk_map(self.crop(frame, y, dx)[0])
            if self.cover:
                cr = self.cover_rows(y, self.cover)
                if cr.mean() > 0.75: return y_anchor, self.dx, False
                a[cr] = 0; ref = self.lastS.copy(); ref[cr] = 0
            (sx, sy), resp = cv2.phaseCorrelate(ref, a, self.win)
            self.reg_dbg = (round(sx, 1), round(sy, 1), round(resp, 2))
            if resp < 0.12 or abs(sy) > 24 or abs(sx) > 24: return y_anchor, self.dx, False
            ey, ex = int(round(sy)), int(round(sx))
            if ey == 0 and ex == 0: break
            y += ey; dx += ex
        # 内容校准只允许在板框位置附近微调，避免越漂越远
        if abs(y - y_anchor) > 4 or abs(dx) > 16: return y_anchor, self.dx, False
        return y, dx, True

    def observe(self, t, frame, y, extra_occ=None, cover=None):
        """y = 这一帧检测到的板上沿。位置变了就等它停稳（连续 2 帧不变）再更新。
        cover = 被前面的板挡住的帧行区间（交错推拉黑板时，后面那块只露出一部分）。"""
        self.last_seen = t
        self.cover = cover
        raw = int(y)
        # 用板上的字校准位置（相位相关）比较费时：只在刚动过、边框定位的结果变了、被挡情况变了，
        # 或者距上次校准超过 10 秒时才做；否则沿用上次校准的位置。
        cov_sig = tuple(cover) if cover else None
        if (self.stable < 3 or raw != self.last_raw or cov_sig != self.last_cov
                or t - self.last_refine >= 10):
            y, dx, sure = self.refine_by_content(frame, raw)
            self.last_refine = t
        else:
            y, dx, sure = self.y, self.dx, True
        self.last_raw = raw; self.last_cov = cov_sig
        tol = 4 if cover else 2                          # 被挡住一部分时边缘少，位置抖动稍大
        if ((y != self.y or dx != self.dx) if sure else (abs(y - self.y) > tol)):
            self.y = int(y); self.dx = dx; self.stable = 0; self.prev_gray = None; self.motion.clear(); self.prev_occ = None
            return
        self.stable += 1
        if self.stable < 2: return
        img, valid = self.crop(frame)
        if self.canvas is None:
            self.canvas = Canvas(img.shape)
        # 板面和上次完整处理时几乎一样（没人、没写字）：跳过这一帧。每 10 秒至少完整处理一次。
        g4 = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (self.W // 4, self.Hp // 4), interpolation=cv2.INTER_AREA)
        pos = (self.y, self.dx, cov_sig)
        if (self.canvas.n >= self.warm and self.last_g4 is not None and self.last_pos == pos
                and t - self.last_full < 10):
            if int((cv2.absdiff(g4, self.last_g4) > 10).sum()) <= max(3, int(0.0005 * g4.size)):
                self.n_skip += 1
                return
        self.last_g4 = g4; self.last_pos = pos; self.last_full = t; self.n_full += 1
        occ = self.occluder(img)
        if valid is not None: occ |= ~valid
        if extra_occ is not None:
            occ |= extra_occ
        if cover:
            cr = self.cover_rows(self.y, cover)
            if cr.mean() > 0.75: return                 # 几乎整块被挡住：这一帧不更新
            pad = max(4, int(0.02 * self.Hp))
            cr = cv2.dilate(cr.astype(np.uint8)[:, None], np.ones((2 * pad + 1, 1), np.uint8)).ravel() > 0
            occ[cr] = True
        vis = ~occ if valid is None else (~occ & valid)
        self.canvas.update(img, vis, self.bg_bgr)
        self.drop_dark_ghosts()
        if self.canvas.n in (self.warm, 5 * self.warm):
            self.calibrate(self.canvas.img)
        if self.canvas.n < self.warm:
            return
        S, ink = self.strength(self.canvas.img)
        known = None
        if not self.canvas.seen.all():
            unseen = cv2.dilate((~self.canvas.seen).astype(np.uint8), ell(7)).astype(bool)
            ink &= ~unseen; S[unseen] = 0
            known = ~unseen
        self.lastS = S
        # 真实画面库：最近几分钟每一帧的板面原图 + 当时哪里被挡住 + 当时板上有哪些字。
        # 存图时从这里挑一张"字露出得最多"的真实画面，而不是输出拼出来的虚拟黑板。
        if len(self.bank) == self.bank.maxlen:
            old = self.bank[0]
            if not self.bank_old or old["t"] - self.bank_old[-1]["t"] >= 10: self.bank_old.append(old)
        self.bank.append(dict(t=t, jpg=cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes(),
                              occ=_pack(occ), shape=occ.shape))
        lost, theta = self.seg.step(t, S, ink, self.canvas.img, known)
        self.quick = None
        if self.args.debug:
            top = img.copy(); top[occ] = (top[occ] * 0.5 + np.array([0, 0, 160])).astype(np.uint8)
            bot = self.canvas.img.copy(); bot[ink] = (0, 255, 255)
            if self.seg.best is not None and not self.seg.cool:
                lm = self.seg.best["ink"] & (cv2.dilate(S, ell(5)) < 0.5 * self.seg.best["S"])
                bot[lm] = (0, 0, 255)
            if self.args.debug_log is not None:
                self.args.debug_log.write(f"{t:.1f},{self.name},{self.y},{int(ink.sum())},{lost},{int(theta)},{int(self.seg.cool)},{self.seg.best['n'] if self.seg.best else 0},{self.reg_dbg}\n")
            txt = f"{self.name} {fmt_t(t)} y={self.y} ink={int(ink.sum())} lost={lost}/{int(theta)} {'ERASING' if self.seg.cool else ''}"
            cv2.putText(top, txt, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
            self.last_dbg = np.vstack([top, bot])

    def flush(self, reason):
        self.seg.flush(reason)

    def raw_strength(self, img):
        """直接从一帧真实画面里算字迹强度（不改变跟踪状态），用来核对这一帧里字到底露出了多少。"""
        V = vmax(img)
        op = cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(self.k_top))
        return cv2.dilate(V.astype(np.float32) - op.astype(np.float32), ell(5))

    def _frames(self, shape, t_from):
        fs = [h for h in list(self.bank_old) + list(self.bank) if h["shape"] == shape]
        if any(h["t"] >= t_from - 1 for h in fs): fs = [h for h in fs if h["t"] >= t_from - 1]
        return fs

    def _visible(self, rec, h):
        """rec 的字在帧 h 里实际露出了哪些：该处的笔画强度至少有虚拟黑板上的一半（和判断"擦掉"用同一个标准）。
        直接看画面，所以幕布放下来、老师正在擦、被别的板挡住……都能发现。"""
        img = cv2.imdecode(np.frombuffer(h["jpg"], np.uint8), cv2.IMREAD_COLOR)
        vis = rec["ink"] & (self.raw_strength(img) >= 0.5 * rec["S"])
        return img, vis

    def real_frame(self, rec, t_from):
        """为截图 rec 挑一张真实画面：rec 的字在这一帧里实际露出得最多；差不多多的几帧里挑人挡得最少的，
        再一样取更晚的。库里每一帧都直接在画面上核对。返回 (图, 露出比例, 帧时间, 没露出来的字)。"""
        target = rec["ink"]
        nt = int(target.sum())
        if nt == 0: return None
        res = []
        for h in self._frames(target.shape, t_from):
            img, vis = self._visible(rec, h)
            res.append((int(vis.sum()) / nt, h["t"], h, float(_unpack(h["occ"], h["shape"]).mean())))
        if not res: return None
        top = max(z[0] for z in res)
        sc, t_h, h, _ = min((z for z in res if z[0] >= top - 0.02), key=lambda z: (round(z[3], 2), -z[1]))
        img, vis = self._visible(rec, h)
        return img, sc, t_h, target & ~vis

    def second_frame(self, rec, t_from, missing, t_first):
        """第一帧里有一部分字被挡住时，另找一帧真实画面，让被挡住的那些字在这一帧里露出得最多。
        返回 (图, 帧时间, 两帧合起来的露出比例)；找不到能多露出字的就返回 None。"""
        target = rec["ink"]; nt = max(1, int(target.sum())); nm = int(missing.sum())
        if nm == 0: return None
        best = None
        for h in self._frames(target.shape, t_from):
            if h["t"] == t_first: continue
            img, vis = self._visible(rec, h)
            if int(vis.sum()) < 0.6 * nt: continue               # 这一帧里大部分字都对不上：多半是别的板推到了这个位置
            got = int((missing & vis).sum())
            if best is None or got > best[0] or (got == best[0] and h["t"] > best[1]):
                best = (got, h["t"], img)
        # 要能多看到不少字才值得多存一张（话筒之类一直挡着的东西，换一帧也没用）
        if best is None or best[0] < max(30, 0.4 * nm, 0.03 * nt): return None
        return best[2], best[1], (nt - nm + best[0]) / nt

# ============================================================================ 每列：检测板块 + 认出是哪块板

def refine_edges(frame, x0, x1, y_s, h_s, bc):
    """在原分辨率上精确找板的上沿和下沿（"黑板色"比例跨过 50% 的行）。"""
    H = frame.shape[0]; W = x1 - x0
    a, b = int(x0 + 0.05 * W), int(x1 - 0.05 * W)
    r0, r1 = max(0, int(y_s) - 12), min(H, int(y_s + h_s) + 12)
    if r1 - r0 < 20: return None
    f = bc.mask(lab_f(frame[r0:r1, a:b:6])).mean(axis=1) >= 0.35
    n = len(f); ys = int(y_s) - r0
    top = next((i for i in range(max(0, ys - 12), min(n - 3, ys + 12)) if f[i] and f[i + 1] and f[i + 2]), None)
    ye = int(y_s + h_s) - r0
    bot = next((i for i in range(min(n - 1, ye + 12), max(2, ye - 12), -1) if f[i] and f[i - 1] and f[i - 2]), None)
    if top is None or bot is None or bot <= top: return None
    return r0 + top, bot - top + 1

class Column:
    def __init__(self, c, info, bc, args, sink):
        self.c = c; self.info = info; self.bc = bc; self.args = args; self.sink = sink
        self.tracks = []; self.next_id = 1; self.pending_new = []; self.sums = deque(maxlen=400)
        self.s = info["w"] / DET_W

    def candidates(self, rects, frame):
        """属于本列、高度合理的矩形 → [(y, h)]（原分辨率）。"""
        c = self.c; out = []
        if c["fixed_y"] is not None:
            return [(c["fixed_y"], c["heights"][0])]
        cw = c["x1"] - c["x0"]
        for (x, y, w, h) in rects:
            X0, X1, Y, Hh = x * self.s, (x + w) * self.s, y * self.s, h * self.s
            if min(X1, c["x1"]) - max(X0, c["x0"]) < 0.7 * cw: continue
            if not any(abs(Hh - hc) <= max(6, c.get("h_tol", 0.04) * hc) for hc in c["heights"]): continue
            out.append((int(round(Y)), int(round(Hh))))
        return out

    def partial_candidates(self, rects):
        """本列里比整块板矮的"黑板色"矩形：被前面的板挡住、只露出一截的后板。"""
        c = self.c; cw = c["x1"] - c["x0"]; H = max(c["heights"]); out = []
        for (x, y, w, h) in rects:
            X0, X1, Y, Hh = x * self.s, (x + w) * self.s, y * self.s, h * self.s
            if min(X1, c["x1"]) - max(X0, c["x0"]) < 0.7 * cw: continue
            if 0.15 * H < Hh < 0.92 * H:
                out.append((int(round(Y)), int(round(Hh))))
        return out

    def _hok(self, h, tr):
        return abs(h - tr.Hfull) <= max(6, 0.03 * tr.Hfull)

    def foreign(self, tr, frame, y):
        """这个位置上现在是不是"另一块板"（推拉后换了一块板过来）。
        只看"有很多新字"还不够：老师擦掉重写、而虚拟黑板因为被挡着还没更新时也会这样。
        所以还要求这些字在同一列另一块板的虚拟黑板里找得到——确实是那块板被推到了这里。"""
        if tr.canvas is None or tr.seg.best is None or tr.seg.best["n"] < 800: return False
        if tr.quick is None: tr.quick = tr.quick_ink(tr.canvas.img)
        A = tr.quick_ink(tr.crop(frame, y, tr.dx)[0]); B = tr.quick
        na = int(A.sum())
        if na < 300: return False
        k = ell(7)
        newf = int((A & ~cv2.dilate(B.astype(np.uint8), k).astype(bool)).sum()) / na
        if newf <= 0.6: return False
        for o in self.tracks:
            if o is tr or o.canvas is None or o.seg.best is None or o.seg.best["n"] < 300: continue
            if o.quick is None: o.quick = o.quick_ink(o.canvas.img)
            Q = o.quick
            h, w = min(A.shape[0], Q.shape[0]), min(A.shape[1], Q.shape[1])
            if int((A[:h, :w] & cv2.dilate(Q[:h, :w].astype(np.uint8), ell(9)).astype(bool)).sum()) / na >= 0.5:
                return True
        return False

    # ------------------------------------------------------------------ 推拉黑板的联动关系
    def counterweight(self):
        """同一列上下两块板常用滑轮连在一起：y上 + y下 ≈ C。多次推拉后仍成立才启用。"""
        if len(self.sums) < 10: return None
        s = np.array([v for v, _ in self.sums], np.float32)
        conf = np.array([c for _, c in self.sums], np.float32)
        C = float(np.median(s))
        if np.median(np.abs(s - C)) > 3 or conf.max() - conf.min() < 60: return None
        return C

    def _cover_of(self, placed, except_tr=None):
        pad = 4
        return [(y - pad, y + tr.Hfull + pad) for tr, y in placed.items() if tr is not except_tr]

    def _sim(self, tr, frame, y, cover=None):
        if tr.canvas is None: return 0.5
        if tr.quick is None: tr.quick = tr.quick_ink(tr.canvas.img)
        A = tr.quick_ink(tr.crop(frame, y)[0]); B = tr.quick.copy()
        if cover:
            cr = tr.cover_rows(y, cover)[::2][:A.shape[0]]
            A[:len(cr)][cr] = False; B[:len(cr)][cr] = False
        na, nb = int(A.sum()), int(B.sum())
        if na + nb < 150: return 0.5                       # 两块都几乎是空板：分不出
        k = ell(5)
        return (int((A & cv2.dilate(B.astype(np.uint8), k).astype(bool)).sum()) +
                int((B & cv2.dilate(A.astype(np.uint8), k).astype(bool)).sum())) / (na + nb)

    def handle(self, t, frame, rects, person=None):
        cands = self.candidates(rects, frame)
        placed, covers = {}, {}
        if self.c["fixed_y"] is not None:
            if self.c.get("manual"):
                # 手动框的固定板：画面切走（比如切成电脑画面）时这个位置就不是黑板了
                y0, h0 = cands[0]
                roi = frame[max(0, y0):y0 + int(h0):4, self.c["x0"]:self.c["x1"]:4]
                if roi.size == 0 or self.bc.mask(lab_f(roi), loose=True).mean() < 0.3:
                    return False
            if not self.tracks:
                y, h = cands[0]
                tr = Track(self.next_id, self.c, h, y, self.info, self.bc, self.args, self.sink)
                self.next_id += 1; self.tracks.append(tr)
            placed[self.tracks[0]] = self.c["fixed_y"]
        else:
            # 1) 完整露出的板：在原位置附近精确配准（板没动或只动了一点）
            regs = []
            recent = 2.5 / self.args.fps
            for tr in self.tracks:
                y = tr.register(frame, tr.y)
                if y is not None:
                    # 边框最清楚（完整露出）的先定；上一帧就在这里的板优先（避免两个"板"轮流占同一块物理黑板）
                    regs.append((tr.reg_score + (0.15 if t - tr.last_seen <= recent else 0.0), tr, y))
            for _, tr, y in sorted(regs, key=lambda z: -z[0]):
                if all(abs(y - v) > 12 for v in placed.values()) and not self.foreign(tr, frame, y) \
                        and not any(min(y + tr.Hfull, v + o.Hfull) - max(y, v) > 20 for o, v in placed.items()):
                    placed[tr] = y
            # 检测框就在某块已知板的原位置（配准失败，比如老师挡住大半）：认为就是它，位置不变
            for tr in self.tracks:
                if tr in placed: continue
                if any(abs(c[0] - tr.y) <= 4 and self._hok(c[1], tr) for c in cands) and \
                        all(abs(tr.y - v) > 12 for v in placed.values()) and not self.foreign(tr, frame, tr.y):
                    placed[tr] = tr.y
            # 记录联动关系：两块板都完整露出时 y1 + y2
            full = list(placed.items())
            if len(full) == 2 and len(self.tracks) >= 2:
                (a1, y1), (a2, y2) = full
                self.sums.append((y1 + y2, min(y1, y2)))
            # 2) 被前面的板挡住一部分的板：用露出的那一截定位
            #    猜测位置来源：联动关系 y后 = C - y前；露出部分的检测框（露出的是哪条边就用哪条边）；
            #    上次的位置；必要时在附近扫描。最后都用剖面配准（只看没被挡的行）+ 板面内容确认。
            partial = self.partial_candidates(rects)
            for tr in self.tracks:
                if tr in placed: continue
                cover = self._cover_of(placed)
                if not cover: continue
                guesses = []
                if self.sums and len(placed) == 1:
                    C = self.counterweight()
                    C = C if C is not None else float(np.median([v for v, _ in self.sums]))
                    guesses.append(int(round(C - next(iter(placed.values())))))
                for (py, ph) in partial:
                    guesses += [py, py + ph - tr.Hfull]
                guesses.append(tr.y)
                tr.scan_tick += 1
                if tr.scan_tick % tr.scan_every == 0:
                    guesses += list(range(tr.y - tr.Hfull, tr.y + tr.Hfull + 1, 20))
                best = None
                for g in dict.fromkeys(int(v) for v in guesses):
                    y = tr.register(frame, g, cover)
                    if y is None: continue
                    if 1 - tr.cover_rows(y, cover).mean() < 0.25: continue
                    if best is None or tr.reg_score > best[0] + 0.02: best = (tr.reg_score, y)
                if best is None: continue
                y = best[1]
                if self._sim(tr, frame, y, cover) < 0.3 and tr.seg.best is not None and tr.seg.best["n"] > 800: continue
                placed[tr] = y; covers[tr] = cover; tr.scan_tick = 0
            rest = [c for c in cands if all(abs(c[0] - v) > 14 for v in placed.values())
                    and all(abs(c[0] - tr.y) > 14 for tr in self.tracks if t - tr.last_seen < 5)]
            # 3) 推拉过、完整露出的板：比对板面内容，认出是哪一块
            T = [tr for tr in self.tracks if tr not in placed]
            R = list(range(len(rest)))
            if R and T:
                sims = sorted(((self._sim(tr, frame, rest[i][0]), i, tr) for i in R for tr in T
                               if self._hok(rest[i][1], tr)), key=lambda z: -z[0])
                for sim, i, tr in sims:
                    if sim < 0.3: break
                    if i in R and tr in T:
                        y = tr.register(frame, rest[i][0])
                        if y is not None and all(abs(y - v) > 12 for v in placed.values()):
                            placed[tr] = y; R.remove(i); T.remove(tr)
                # 两块都是空板、分不出时：联动关系 + 剩下的只有一种对应方式
                if R and len(T) == 1 and len(R) == 1:
                    tr = T[0]; y = tr.register(frame, rest[R[0]][0])
                    if y is not None and self._sim(tr, frame, y) >= 0.3:
                        placed[tr] = y; R = []; T = []
            # 4) 剩下的：完整的板、位置稳定两帧 → 新的一块板
            new_pending = []
            for i in R:
                y, h = rest[i]
                if len(self.tracks) >= self.c["max_tracks"]: break
                if any(abs(y - py) <= 3 and abs(h - ph) <= 4 for py, ph in self.pending_new):
                    tr = Track(self.next_id, self.c, h, y, self.info, self.bc, self.args, self.sink)
                    tr.set_ref(frame, y)
                    self.next_id += 1; self.tracks.append(tr); placed[tr] = y
                else:
                    new_pending.append((y, h))
            self.pending_new = new_pending
        # 长时间没出现、而它原来的位置已被别的板占着的"板"：多半是同一块物理黑板被认成了两块。
        # 先把它的内容存下来，再删掉，避免以后两个"板"轮流占同一块黑板、把两份内容混在一起。
        for tr in list(self.tracks):
            if tr in placed or t - tr.last_seen < 120: continue
            if any(min(tr.y + tr.Hfull, v + o.Hfull) - max(tr.y, v) > 0.7 * tr.Hfull for o, v in placed.items()):
                tr.flush("换板前"); self.tracks.remove(tr)
        if not placed: return False
        for tr, y in placed.items():
            extra = None
            if person is not None:
                extra = tr.crop(np.repeat(person[..., None], 3, axis=2), y)[0][..., 0] > 0
            tr.observe(t, frame, y, extra, covers.get(tr))
        return True

    def flush(self, reason):
        for tr in self.tracks: tr.flush(reason)

    def pause(self):
        for tr in self.tracks: tr.prev_gray = None; tr.prev_occ = None; tr.motion.clear(); tr.stable = 0

# ============================================================================ 输出增强

def trim_frame(img, bc):
    """把图片边上残留的板框、粉笔槽、相邻的板切掉（靠边、大部分不是黑板色的行/列）。"""
    bm = bc.mask(lab_f(img), loose=True)
    H, W = bm.shape
    rows = bm.mean(axis=1) < 0.4; cols = bm.mean(axis=0) < 0.25
    t = max([i + 1 for i in range(int(0.08 * H)) if rows[i]], default=0)
    b = min([i for i in range(H - 1, int(0.92 * H), -1) if rows[i]], default=H)
    l = max([j + 1 for j in range(int(0.025 * W)) if cols[j]], default=0)
    r = min([j for j in range(W - 1, int(0.975 * W), -1) if cols[j]], default=W)
    return img[t:b, l:r]

def enhance(img, abs_thr):
    """返回 (增强版, 白底打印版)。"""
    H, W = img.shape[:2]
    V = vmax(img)
    k = odd(W / 70)
    op = cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(k))
    bgc = cv2.GaussianBlur(cv2.morphologyEx(img, cv2.MORPH_OPEN, ell(k)), (0, 0), k / 2)
    th = V.astype(np.float32) - op
    ratio = th / np.maximum(op.astype(np.float32), 20.0)
    # 增强版：拉平光照（去光斑）+ 提高粉笔对比度
    target = np.median(bgc.reshape(-1, 3), axis=0)
    flat = img.astype(np.float32) - bgc.astype(np.float32) + target
    flat = np.clip(target + (flat - target) * 1.5, 0, 255).astype(np.uint8)
    lab = cv2.cvtColor(flat, cv2.COLOR_BGR2LAB)
    lab[..., 0] = cv2.createCLAHE(1.6, (8, 8)).apply(lab[..., 0])
    enh = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
    # 打印版：白底；白粉笔 → 深灰黑；彩色粉笔 → 保留色相的深色
    a = np.clip((th - abs_thr * 0.55) / (abs_thr * 1.8), 0, 1) * np.clip((ratio - 0.12) / 0.3, 0, 1)
    core = remove_small(a > 0.5, max(6, W * H // 150000))
    keep = cv2.dilate(core.astype(np.uint8), ell(5)).astype(bool)
    a = cv2.GaussianBlur(a * keep, (0, 0), 0.6)[..., None]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
    bg_hsv = cv2.cvtColor(bgc, cv2.COLOR_BGR2HSV).astype(np.float32)
    colored = (hsv[..., 1] - bg_hsv[..., 1] * 0.5) > 70
    ink = np.zeros_like(hsv)
    ink[..., 0] = hsv[..., 0]; ink[..., 1] = np.where(colored, 230, 0); ink[..., 2] = np.where(colored, 150, 30)
    ink = cv2.cvtColor(ink.astype(np.uint8), cv2.COLOR_HSV2BGR).astype(np.float32)
    pr = (255 * (1 - a) + ink * a).astype(np.uint8)
    return enh, pr

# ============================================================================ 主流程

VIDEO_EXT = (".mp4", ".mkv", ".mov", ".avi", ".flv", ".m4v", ".ts", ".webm")

def _worker(job):
    video, out, args, threads = job
    cv2.setNumThreads(threads)
    a = copy.copy(args); a.video = video; a.out = out
    try:
        run(a)
        return video, None
    except SystemExit as e:
        return video, str(e)
    except Exception as e:                       # 一个视频出错不影响其它视频
        return video, f"{type(e).__name__}: {e}"

def main():
    ap = argparse.ArgumentParser(description="从板书课视频中，在擦黑板前自动截取完整板书")
    ap.add_argument("videos", nargs="+", help="视频文件，或包含视频的文件夹（可以给多个）")
    ap.add_argument("-o", "--out", default=None,
                    help="输出文件夹。只处理一个视频时就是结果文件夹；处理多个时，每个视频在其中建一个子文件夹")
    ap.add_argument("-j", "--jobs", type=int, default=1, help="同时处理几个视频（批量处理时用，默认 1）")
    ap.add_argument("--roi", type=lambda s: [int(v) for v in s.split(",")], help="手动指定一块固定黑板 x,y,w,h")
    ap.add_argument("--fps", type=float, default=0.5, help="分析帧率，默认 0.5（每 2 秒一帧）")
    ap.add_argument("--start", type=float, default=0.0); ap.add_argument("--end", type=float, default=None)
    ap.add_argument("--erase-frac", type=float, default=0.30, help="已有字迹消失超过这个比例才算擦黑板（保留 70%% 以上都算小修改）")
    ap.add_argument("--erase-min-area", type=float, default=0.0012, help="擦除的最小面积（占板面比例）")
    ap.add_argument("--min-visible", type=float, default=0.85, help="真实画面里字露出不到这么多时，另附一帧能看到被挡住部分的画面")
    ap.add_argument("--composite", action="store_true", help="输出拼出来的“去人”黑板（旧做法），而不是真实画面")
    ap.add_argument("--settle", type=float, default=0, help=argparse.SUPPRESS)   # 已不用：小修改不再有时间限制
    ap.add_argument("--dedup", type=float, default=0.95, help="一张截图被另一张包含超过此比例即删除")
    ap.add_argument("--occ-margin", type=float, default=1.0, help="遮挡区域外扩倍数（老师边缘残影多时调大）")
    ap.add_argument("--yolo", action="store_true", help="额外用 YOLOv8-seg 检测人（需 pip install ultralytics）")
    ap.add_argument("--no-ppt", action="store_true", help="不导出 PPT 画面")
    ap.add_argument("--regions", default=None, help="手动区域设置文件（默认自动找视频旁边的「视频名.区域.json」或「区域设置.json」）")
    ap.add_argument("--no-regions", action="store_true", help="忽略手动区域设置，全部自动识别")
    ap.add_argument("--no-hwaccel", action="store_true", help="不用 Mac 的硬件解码")
    ap.add_argument("--budget", type=float, default=None,
                    help="每次最多运行多少秒，到时把进度存起来；再运行同一命令会接着处理（运行时长受限的环境用）")
    ap.add_argument("--save-cands", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--debug", action="store_true", help="输出调试视频 debug.mp4")
    args = ap.parse_args()
    global USE_HWACCEL
    if args.no_hwaccel: USE_HWACCEL = False

    videos = []
    for p in args.videos:
        if os.path.isdir(p):
            videos += sorted(os.path.join(p, f) for f in os.listdir(p)
                             if f.lower().endswith(VIDEO_EXT) and not f.startswith("."))
        else:
            videos.append(p)
    if not videos: sys.exit("没有找到视频文件。")
    if len(videos) == 1:
        a = copy.copy(args); a.video = videos[0]; a.out = args.out
        if run(a) == "partial": sys.exit(3)
        return
    jobs = []
    for v in videos:
        name = os.path.splitext(os.path.basename(v))[0] + "_板书"
        out = os.path.join(args.out, name) if args.out else os.path.join(os.path.dirname(v), name)
        jobs.append((v, out))
    n = max(1, min(args.jobs, len(jobs)))
    threads = max(1, (os.cpu_count() or 2) // n)
    print(f"共 {len(jobs)} 个视频，同时处理 {n} 个", flush=True)
    t0 = time.time(); fails = []
    if n == 1:
        for v, out in jobs:
            print(f"\n===== {os.path.basename(v)} =====", flush=True)
            _, err = _worker((v, out, args, threads))
            if err: fails.append((v, err)); print("出错：", err, flush=True)
    else:
        import multiprocessing as mp
        with mp.get_context("spawn").Pool(n) as pool:
            for v, err in pool.imap_unordered(_worker, [(v, out, args, threads) for v, out in jobs]):
                print(f"===== {os.path.basename(v)}：{'完成' if not err else '出错：' + err}", flush=True)
                if err: fails.append((v, err))
    print(f"\n全部完成：{len(jobs) - len(fails)} 个成功，{len(fails)} 个出错，总用时 {(time.time() - t0) / 60:.1f} 分钟")

def run(args):
    info = probe(args.video)
    settings = None
    if not args.no_regions and not args.roi:
        sp = slide_capture.find_settings(args.video, args.regions)
        if sp:
            settings = slide_capture.load_settings(sp, info["w"], info["h"])
            if settings: print(f"使用手动区域设置：{sp}", flush=True)
    args.debug_log = None
    out = args.out or os.path.splitext(args.video)[0] + "_板书"
    for sub in ("board", "board_enhanced", "board_print", "ppt"):
        os.makedirs(os.path.join(out, sub), exist_ok=True)
    # 中间结果放在输出文件夹的 .work 里；用 --budget 分段运行时，进度也存在这里，下次接着跑
    tmp = os.path.join(out, ".work"); os.makedirs(tmp, exist_ok=True)
    state_path = os.path.join(tmp, "state.pkl")
    if args.debug and not args.budget: args.debug_log = open(os.path.join(out, "debug.csv"), "w")
    t0 = time.time()
    resume = None
    if os.path.exists(state_path):
        with open(state_path, "rb") as f: resume = pickle.load(f)
        if resume.get("video") != os.path.abspath(args.video) or not isinstance(resume.get("sg"), slide_capture.SlideManager):
            resume = None
    if resume is not None:
        cinfo, bc = resume["cinfo"], resume["bc"]
        print(f"[续跑] 从 {fmt_t(resume['t_next'])} 继续（之前已用 {resume['elapsed'] / 60:.1f} 分钟）", flush=True)
    else:
        for f in os.listdir(tmp): os.remove(os.path.join(tmp, f))
        cinfo, bc, samples = pass1(args.video, info, args, settings)
        prev = samples[len(samples) // 2].copy(); s = prev.shape[1] / info["w"]
        for c in cinfo:
            cv2.rectangle(prev, (int(c["x0"] * s), 2), (int(c["x1"] * s), prev.shape[0] - 3), (0, 0, 255), 2)
            cv2.putText(prev, c["name"], (int(c["x0"] * s) + 8, 40), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 255), 3)
        cv2.imwrite(os.path.join(out, "roi_preview.jpg"), prev)
        del samples

    rect_min = rect_limits(cinfo, info)
    cands = resume["cands"] if resume else []
    def sink(tr, rec, seg_start, reason):
        p = os.path.join(tmp, f"c{len(cands):04d}.png")
        # 输出真实画面，不拼接：挑这块板的字露出得最多、人挡得最少的一帧，允许有少量遮挡。
        # 最好的一帧也挡住了 15% 以上的字时，再另存一帧（被挡住的那些字露出得最多的一帧），两张一起给出。
        img, vis_frac, t_frame = rec["img"], 0.0, rec["t"]
        p2 = t_frame2 = vis2 = None
        rf = tr.real_frame(rec, seg_start if seg_start is not None else rec["t"]) if not args.composite else None
        if rf is not None:
            img, vis_frac, t_frame, missing = rf
            if vis_frac < args.min_visible:
                sf = tr.second_frame(rec, seg_start if seg_start is not None else rec["t"], missing, t_frame)
                if sf is not None:
                    img2, t_frame2, vis2 = sf
                    p2 = p[:-4] + "_2.png"; cv2.imwrite(p2, img2)
        # 整段时间的真实画面里都几乎找不到这些字：不是真的板书（幕布、影子、反光在虚拟黑板上留下的假字迹）
        ss = seg_start if seg_start is not None else rec["t"]
        fr0 = tr._frames(rec["ink"].shape, ss)
        phantom = (rf is not None and vis_frac < 0.3 and (vis2 is None or vis2 < 0.5)
                   and bool(fr0) and fr0[0]["t"] <= ss + 30)
        cv2.imwrite(p, img)
        # 命名/排序用的时间 = min(板面最后一次更新完成, 擦除/结束)，避免没擦的板排到最后
        cands.append(dict(path=p, col=tr.col["name"], track=tr.name, y=tr.y,
                          t=min(rec.get("t_done", rec["t"]), rec["t"]), t_event=rec["t"],
                          t_half=rec.get("t_half", rec["t"]), t_frame=t_frame, visible=round(vis_frac, 3),
                          phantom=phantom, path2=p2, t_frame2=t_frame2, visible2=None if vis2 is None else round(vis2, 3),
                          seg_start=seg_start if seg_start is not None else rec["t"],
                          ink=rec["ink"].copy(), strong=text_like(rec["S"] >= 1.6 * tr.abs_thr),
                          n=rec["n"], reason=reason, abs_thr=tr.abs_thr,
                          area=tr.W * tr.Hp))

    if resume:
        cols, sg = resume["cols"], resume["sg"]
        sg.store.out = os.path.join(out, "ppt")
        for c in cols:                          # 重新接上回调和参数（它们不存进进度文件）
            c.sink = sink; c.args = args
            for tr in c.tracks:
                tr.seg.sink = functools.partial(sink, tr); tr.args = args
        was_board, miss, start = resume["was_board"], resume["miss"], resume["t_next"]
        elapsed0 = resume["elapsed"]
    else:
        cols = [Column(c, info, bc, args, sink) for c in cinfo]
        sg = slide_capture.SlideManager(os.path.join(out, "ppt"), settings, info["w"], info["h"])
        was_board, miss, start = True, 0, args.start
        elapsed0 = 0.0
    yolo = None
    if args.yolo:
        try:
            from ultralytics import YOLO
            yolo = YOLO("yolov8n-seg.pt")
        except Exception as e:
            print("    YOLO 不可用，改用内置方法：", e)

    dbg = None
    print(f"[2/3] 逐帧分析（约每 {1 / args.fps:.1f} 秒一帧）...", flush=True)
    last_print = start; last_prog = start
    for t, frame in read_frames(args.video, info, fps=args.fps, start=start, end=args.end):
        if t - last_print >= 300:
            print(f"    已处理到 {fmt_t(t)}  （用时 {elapsed0 + time.time() - t0:.0f}s）", flush=True); last_print = t
        if PROGRESS and t - last_prog >= 16:                    # 给图形界面用的进度（视频时间 / 总时长）
            print(f"@进度 {t:.0f} {(args.end or info['dur']):.0f}", flush=True); last_prog = t
        if args.budget and time.time() - t0 > args.budget:
            # 时间到：把进度存下来，下次用同样的命令接着跑
            for c in cols:
                c.sink = None
                for tr in c.tracks: tr.seg.sink = None; tr.args = None
                c.args = None
            with open(state_path + ".tmp", "wb") as f:
                pickle.dump(dict(video=os.path.abspath(args.video), cinfo=cinfo, bc=bc, cols=cols, sg=sg,
                                 cands=cands, was_board=was_board, miss=miss, t_next=t,
                                 elapsed=elapsed0 + time.time() - t0), f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(state_path + ".tmp", state_path)
            print(f"[未完成] 已处理到 {fmt_t(t)}，进度已保存。再运行同一条命令即可继续。", flush=True)
            return "partial"
        small = cv2.resize(frame, (DET_W, int(round(info["h"] * DET_W / info["w"]))), interpolation=cv2.INTER_AREA)
        small_lab = lab_f(small)
        rects = find_rects(small_lab, bc, *rect_min) if (cols and not args.roi) else []
        person = None
        if yolo is not None:
            r = yolo(frame, classes=[0], verbose=False)[0]
            person = np.zeros(frame.shape[:2], np.uint8)
            if r.masks is not None:
                for poly in r.masks.xy:
                    if len(poly) >= 3: cv2.fillPoly(person, [poly.astype(np.int32)], 1)
            person = cv2.dilate(person, ell(31))
        seen = False
        for c in cols:
            seen |= c.handle(t, frame, rects, person)
        if seen:
            was_board = True; miss = 0
        else:
            miss += 1
            if was_board and miss >= 2:                       # 连续两帧没有黑板 → PPT / 其它画面
                # 画面切走了（电脑画面 / PPT）：板没有被擦，只是暂时看不到。不在这里截图，
                # 等画面切回来接着同一版板书继续；如果切走期间板被擦了，切回来时会按"擦除"截下之前那一版。
                for c in cols: c.pause()
                was_board = False
        if not args.no_ppt:
            # 幻灯片：手动框的 PPT 区域随时都在看（可以和板书同时出现）；没有手动区域在用、也看不到黑板时看整个画面
            bfrac = float(bc.mask(small_lab).mean()) if (cols and bc.mode == "green") else 0.0
            sg.step(t, frame, was_board and bool(cols), bfrac)
        if args.debug:
            tiles = [tr.last_dbg for c in cols for tr in c.tracks if tr.last_dbg is not None and tr.last_seen == t]
            DH = 700 * max(1, sum(len(c.tracks) for c in cols))
            DH = min(2800, DH)
            canvas_img = np.zeros((DH, 960, 3), np.uint8)
            yy = 0
            for x in tiles:
                x = cv2.resize(x, (960, int(x.shape[0] * 960 / x.shape[1])))
                if yy + x.shape[0] > DH: break
                canvas_img[yy:yy + x.shape[0]] = x; yy += x.shape[0]
            if dbg is None:
                dbg_h = 2800
                dbg = cv2.VideoWriter(os.path.join(out, "debug.mp4"), cv2.VideoWriter_fourcc(*"mp4v"), max(1.0, args.fps), (960, dbg_h))
            canvas_img = np.vstack([canvas_img, np.zeros((dbg_h - canvas_img.shape[0], 960, 3), np.uint8)])
            dbg.write(canvas_img)
    for c in cols: c.flush("视频结束")
    sg.close(); slides = sg.records
    if dbg is not None: dbg.release()
    nf = sum(tr.n_full for c in cols for tr in c.tracks); ns = sum(tr.n_skip for c in cols for tr in c.tracks)
    print(f"    板面画面没有变化而跳过的比例：{ns / max(1, nf + ns):.0%}", flush=True)

    # ------------------------------------------------------------- 去重 + 输出
    print("[3/3] 去重并导出图片 ...", flush=True)
    if args.debug or args.save_cands:
        np.savez_compressed(os.path.join(out, "debug_cands.npz"),
                            **{f"{k}_{i}": c[k] for i, c in enumerate(cands) for k in ("ink", "strong")},
                            meta=json.dumps([{k: c.get(k) for k in ("col", "track", "t", "n", "reason", "t_event", "seg_start", "area", "path")} for c in cands], ensure_ascii=False))
    kept = select_boards(cands, [c["name"] for c in cinfo], args.dedup, keep_frac=1 - args.erase_frac)
    kept.sort(key=lambda c: c.get("t_half", c["t"]))
    boards = []
    for i, c in enumerate(kept, 1):
        img = trim_frame(cv2.imread(c["path"]), bc)
        base = f"board_{i:03d}_{fmt_tf(c.get('t_half', c['t']))}_{c['col']}"
        cv2.imwrite(os.path.join(out, "board", base + ".jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 95])
        enh, pr = enhance(img, c["abs_thr"])
        cv2.imwrite(os.path.join(out, "board_enhanced", base + ".jpg"), enh, [cv2.IMWRITE_JPEG_QUALITY, 95])
        cv2.imwrite(os.path.join(out, "board_print", base + ".png"), pr)
        file2 = None
        if c.get("path2"):
            # 第一帧有不少字被挡住：另一帧（被挡住的字在这一帧里露出来了），文件名后加“_另一帧”
            file2 = base + "_另一帧"
            img2 = trim_frame(cv2.imread(c["path2"]), bc)
            cv2.imwrite(os.path.join(out, "board", file2 + ".jpg"), img2, [cv2.IMWRITE_JPEG_QUALITY, 95])
            enh2, pr2 = enhance(img2, c["abs_thr"])
            cv2.imwrite(os.path.join(out, "board_enhanced", file2 + ".jpg"), enh2, [cv2.IMWRITE_JPEG_QUALITY, 95])
            cv2.imwrite(os.path.join(out, "board_print", file2 + ".png"), pr2)
        boards.append(dict(file=base, panel=c["col"], track=c["track"], t=round(c["t"], 1), t_event=round(c["t_event"], 1),
                           t_start=round(c["seg_start"], 1), t_half=round(c.get("t_half", c["t"]), 1),
                           t_frame=round(c.get("t_frame", c["t"]), 1), visible=c.get("visible"),
                           file2=file2, t_frame2=None if file2 is None else round(c["t_frame2"], 1),
                           visible_both=c.get("visible2") if file2 else None,
                           reason=c["reason"], ink_pixels=c["n"]))
    if not args.save_cands: shutil.rmtree(tmp, ignore_errors=True)
    elapsed_total = elapsed0 + time.time() - t0
    meta = dict(video=os.path.abspath(args.video), columns=cinfo, boards=boards, slides=slides, candidates=len(cands))
    json.dump(meta, open(os.path.join(out, "index.json"), "w"), ensure_ascii=False, indent=1)
    write_html(out, meta)
    print(f"完成：{len(boards)} 张板书，{len(slides)} 张幻灯片 → {out}  （总用时 {elapsed_total:.0f}s）")

# ------------------------------------------------------------------ 截图筛选（去重）
def _pad_to(a, H, W):
    A = np.zeros((H, W), np.uint8); A[:a.shape[0], :a.shape[1]] = a
    return A

def _best_shift(t, region):
    """t 在 region 里滑动（region 比 t 每边大 R），返回 (最大重合像素数, dy, dx)，dy/dx 相对居中位置。"""
    m = cv2.matchTemplate(region, t, cv2.TM_CCORR)
    _, mx, _, loc = cv2.minMaxLoc(m)
    R = (region.shape[0] - t.shape[0]) // 2
    return int(round(mx)), loc[1] - R, loc[0] - R

PROGRESS = bool(os.environ.get("BOARD_PROGRESS"))
STRICT = (3, 2, 0.9)      # 严格比对：b 的笔画加粗多少、子块微调几个像素、子块里多大比例对上才算

def contain(a, b, r=6, ty=3, tx=6, masks=False, quick=0.0, ret_na=False):
    """a 的笔画有多少落在 b 里，返回 (比例, 严格意义下没找到的笔画像素数)。
    先整体平移对齐（同一块板不同时刻、或被认成两块板时，位置可能差几十个像素），
    再分块各自微调几个像素（推拉板在上/下位置时透视比例略有不同，整体平移对不齐边上的字）。
    比例用宽松标准（笔画落在 b 的字迹附近即可）；没找到的像素数用严格标准：
    笔画要和 b 的笔画在 2–3 像素内重合，而且一小块里 90% 以上都对得上才算，
    否则密密麻麻的板面上任何一笔都能在附近“碰到”别的字。
    只统计对齐后落在 b 板面内部的笔画：两张图的边缘一圈（板框、粉笔槽残留）都不算。
    masks=True 时另外返回 a 坐标下的 (参与比较的笔画, 严格意义下找到的笔画)。
    quick>0：粗对齐后的比例低于它就直接返回（省时间）。"""
    H, W = max(a.shape[0], b.shape[0]), max(a.shape[1], b.shape[1])
    A, Bm = _pad_to(a, H, W), _pad_to(b, H, W)
    mh, mw = int(0.07 * H), int(0.03 * W)
    A[:mh] = 0; A[a.shape[0] - mh:] = 0; A[:, :mw] = 0; A[:, a.shape[1] - mw:] = 0
    Z = np.zeros(a.shape, np.uint8)
    if not A.any(): return (1.0, 0, Z, Z) if masks else ((1.0, 0, 0) if ret_na else (1.0, 0))
    inner = np.zeros((H, W), np.uint8); inner[mh:b.shape[0] - mh, mw:b.shape[1] - mw] = 1
    Bd = cv2.dilate(Bm, ell(7))
    As = cv2.resize(A, (W // 4, H // 4), interpolation=cv2.INTER_AREA).astype(np.float32)
    Bs = cv2.resize(Bd, (W // 4, H // 4), interpolation=cv2.INTER_AREA).astype(np.float32)
    # 整体粗对齐：1/4 分辨率，dy ±12、dx ±8（原分辨率 ±48、±32）
    Bsp = cv2.copyMakeBorder(Bs, 12, 12, 8, 8, cv2.BORDER_CONSTANT, value=0)
    m = cv2.matchTemplate(Bsp, As, cv2.TM_CCORR)
    _, mx, _, loc = cv2.minMaxLoc(m)
    gy, gx = (loc[1] - 12) * 4, (loc[0] - 8) * 4
    A = np.roll(np.roll(A, gy, 0), gx, 1) & inner
    na = int(A.sum())
    if na == 0: return (1.0, 0, Z, Z) if masks else ((1.0, 0, 0) if ret_na else (1.0, 0))
    if quick > 0:
        v0 = int((A & Bd).sum()) / na
        if v0 < 0.8 * quick:                                   # 整体对齐后都差得远：肯定不是同一块板，不用细比
            return (v0, na, Z, Z) if masks else ((v0, na, na) if ret_na else (v0, na))
    R = r + 2
    Af = A.astype(np.float32)
    P = cv2.copyMakeBorder(Bd, R, R, R, R, cv2.BORDER_CONSTANT, value=0).astype(np.float32)
    SK, SR, ST = STRICT
    Ps = cv2.copyMakeBorder(cv2.dilate(Bm, ell(SK)), R + SR, R + SR, R + SR, R + SR, cv2.BORDER_CONSTANT, value=0)
    Psf = Ps.astype(np.float32)
    hit = np.zeros((H, W), np.uint8)
    tot = 0
    ys = np.linspace(0, H, ty + 1).astype(int); xs = np.linspace(0, W, tx + 1).astype(int)
    for i in range(ty):
        for j in range(tx):
            y0, y1, x0, x1 = ys[i], ys[i + 1], xs[j], xs[j + 1]
            t = Af[y0:y1, x0:x1]
            if not t.any(): continue
            bb, by, bx = _best_shift(t, P[y0:y1 + 2 * R, x0:x1 + 2 * R])
            tot += bb
            # 2×2 子块，在这个位置附近 ±2 像素内严格比对
            for sy0, sy1 in ((y0, (y0 + y1) // 2), ((y0 + y1) // 2, y1)):
                for sx0, sx1 in ((x0, (x0 + x1) // 2), ((x0 + x1) // 2, x1)):
                    u = Af[sy0:sy1, sx0:sx1]
                    nu = int(u.sum())
                    if nu == 0: continue
                    q = R + SR
                    reg = Psf[sy0 + q + by - SR:sy1 + q + by + SR, sx0 + q + bx - SR:sx1 + q + bx + SR]
                    bn, ddy, ddx = _best_shift(u, reg)
                    if bn >= ST * nu:
                        oy, ox = by + ddy, bx + ddx
                        hit[sy0:sy1, sx0:sx1] = A[sy0:sy1, sx0:sx1] & Ps[sy0 + q + oy:sy1 + q + oy, sx0 + q + ox:sx1 + q + ox]
    miss = na - int(hit.sum())
    if ret_na: return tot / na, miss, na
    if not masks: return tot / na, miss
    back = lambda m: np.roll(np.roll(m, -gy, 0), -gx, 1)[:a.shape[0], :a.shape[1]]
    return tot / na, miss, back(A), back(hit)

def select_boards(cands, col_names, dedup=0.95, log=None, keep_frac=0.7):
    kept = []
    for cname in col_names:
        mine = [c for c in cands if c["col"] == cname]
        for c in mine:
            H, W = c["strong"].shape; m = c["strong"].copy()
            m[:int(0.04 * H)] = 0; m[-int(0.04 * H):] = 0; m[:, :int(0.03 * W)] = 0; m[:, -int(0.03 * W):] = 0
            c["core"] = int(m.sum())
            c["ncomp"] = cv2.connectedComponents(c["strong"].astype(np.uint8))[0] - 1
        # 几乎是空板（只有擦痕、反光）的不要：字迹太少，或者连通块（笔画）太少
        mine = [c for c in mine if c["core"] >= max(400, int(0.003 * c["area"])) and c["ncomp"] >= 15
                and not c.get("phantom")]
        # 老师分几次擦黑板（擦一遍、停一下、再擦干净）时，两次之间会被存下一张"半擦状态"：
        # 只有上一版板书的残迹（最多再加刚开头的几个字）。去掉这种过渡截图。
        same_col = [c for c in cands if c["col"] == cname]
        trans = set()
        for i, c in enumerate(mine):
            prevs = [d for d in same_col if d is not c and d["track"] == c["track"] and d["reason"].startswith("擦除")
                     and d["t_event"] <= c["seg_start"] + 1]
            if not prevs: continue
            p = max(prevs, key=lambda d: d["t_event"])
            if c["seg_start"] - p["t_event"] > 40 or c["t_event"] - c["seg_start"] > 90: continue
            v, _ = contain(c["strong"], p["ink"])
            new_px = (1 - v) * int(c["strong"].sum())          # 不在上一版里的笔画像素（新写的字）
            if v >= 0.75 and new_px < 400: trans.add(i)
        mine = [c for i, c in enumerate(mine) if i not in trans]
        # 从最晚的截图往前看：如果某张截图的内容在一张【更晚、已保留】的截图里几乎都有，
        # 只差一小块（擦掉一个式子改写、擦掉一个圈之类的小修改），就不单独保留它。
        # 只和已保留的比，所以连续多次小修改不会累积丢掉大量内容。
        # 互相包含（同一块板被存了两次，例如推走前和下课时）也在这里去掉较早的那张。
        mine.sort(key=lambda c: c["t"], reverse=True)
        out = []
        for c in mine:
            n_small = 0.0015 * c["area"]                    # 大约一两个符号的笔画量（一行式子通常是它的 1.5 倍以上）
            drop = None
            for d in out:
                if c["core"] > 1.6 * d["core"] + 300: continue
                v, miss, na = contain(c["strong"], d["ink"], quick=0.75, ret_na=True)
                strict = 1 - miss / max(1, na)
                # 小修改都算同一版：这张的字有 70% 以上（和擦除判定同一个标准）在更晚那张里还在，就只留更晚那张
                if ((v >= dedup and miss < 2 * n_small) or (v >= 0.75 and miss < n_small)
                        or (v >= 0.8 and strict >= keep_frac)):
                    v2, _ = contain(c["strong"], d["strong"])
                    if v2 >= 0.85 * v:                       # 排除 d 里擦痕残影造成的误判
                        drop = d; break
            if drop is None:
                # 反过来：更晚的那张如果被这张包含（例如下课时存下的、已经被擦掉一部分的同一块板），去掉更晚的那张
                for d in list(out):
                    if d["core"] > 1.6 * c["core"] + 300: continue
                    n_d = 0.0015 * d["area"]
                    v, miss = contain(d["strong"], c["ink"], quick=0.75)
                    if (v >= dedup and miss < 2 * n_d) or (v >= 0.75 and miss < n_d):
                        v2, _ = contain(d["strong"], c["strong"])
                        _, miss_c = contain(c["strong"], d["ink"])
                        # 只有这张明显多出不少内容时才换掉更晚的那张；两张各有一点不同（一张多个标题，
                        # 一张多写了最后一行）时两张都留，宁可重复也不丢内容
                        if v2 >= 0.85 * v and miss_c >= 3 * max(miss, 50):
                            out.remove(d); c["seg_start"] = min(c["seg_start"], d["seg_start"])
                            if log: log(d, c)
                out.append(c)
            else:
                drop["seg_start"] = min(drop["seg_start"], c["seg_start"])
                if log: log(c, drop)
        # 再看每张截图是否能被其余几张【合起来】覆盖：例如擦了一半又开始写的过渡状态
        # （上半是上一版的残迹，下半是下一版刚开头的几个字），或者下课时存下的、内容早就截过的板。
        # 从字少的开始，每删一张都用剩下的重新判断，不会出现两张互相抵消、内容丢失。
        changed = True
        while changed and len(out) > 1:
            changed = False
            for c in sorted(out, key=lambda c: c["core"]):
                n_small = 0.001 * c["area"]                 # 比两两比较更严：拼起来覆盖更容易“碰巧”成立
                ev = np.zeros(c["strong"].shape, np.uint8); hit = ev.copy()
                for d in out:
                    if d is c: continue
                    v, miss, e, h = contain(c["strong"], d["ink"], masks=True, quick=0.6)
                    if v < 0.6: continue                          # 只和明显是同一块板（不同时刻）的截图合并
                    ev |= e; hit |= h
                if not ev.any(): continue
                rest = int((ev & (1 - hit)).sum())
                if rest < n_small and ev.sum() >= 0.8 * c["core"]:
                    out.remove(c); changed = True
                    if log: log(c, None)
                    break
        kept += out
    return kept

def write_html(out, meta):
    items = [("board", b.get("t_half", b["t"]), b) for b in meta["boards"]] + [("ppt", s["t"], s) for s in meta["slides"]]
    items.sort(key=lambda z: z[1])
    cards = []
    for kind, t, r in items:
        if kind == "board":
            f = r["file"]
            vis = r.get("visible")
            note = ""
            if r.get("file2"):
                note = (f"（这一帧约 {1 - vis:.0%} 的字被挡住，下面另附 {fmt_t(r['t_frame2'])} 的一帧，"
                        f"两帧合起来能看到 {r['visible_both']:.0%}）")
            elif vis is not None and vis < 0.85:
                note = f"（约 {1 - vis:.0%} 的字被挡住，没有找到能看到这些字的其它画面）"
            extra = ""
            if r.get("file2"):
                f2 = r["file2"]
                extra = (f'<div class="tabs" style="margin-top:8px">另一帧（{fmt_t(r["t_frame2"])}）：'
                         f'<a href="board/{f2}.jpg" target="_blank">原图</a><a href="board_enhanced/{f2}.jpg" target="_blank">增强</a>'
                         f'<a href="board_print/{f2}.png" target="_blank">打印版</a></div><img src="board_enhanced/{f2}.jpg" loading="lazy">')
            cards.append(f"""<div class="card"><div class="h">{html.escape(r['panel'])} · 写到一半 {fmt_t(r.get('t_half', r['t']))}
<span>写于 {fmt_t(r['t_start'])} – {fmt_t(r['t'])} · 画面取自 {fmt_t(r.get('t_frame', r['t']))}{note} · {html.escape(r['reason'].replace('前', ''))}于 {fmt_t(r['t_event'])}</span></div>
<div class="tabs"><a href="board/{f}.jpg" target="_blank">原图</a><a href="board_enhanced/{f}.jpg" target="_blank">增强</a>
<a href="board_print/{f}.png" target="_blank">打印版</a></div>
<img src="board_enhanced/{f}.jpg" loading="lazy">{extra}</div>""")
        else:
            cards.append(f"""<div class="card"><div class="h">PPT · {fmt_t(r['t'])}</div><img src="ppt/{r['file']}" loading="lazy"></div>""")
    doc = f"""<!doctype html><meta charset="utf-8"><title>板书截图</title>
<style>body{{font-family:-apple-system,"PingFang SC",sans-serif;background:#f4f4f2;margin:0;padding:16px;color:#222}}
.card{{background:#fff;border-radius:10px;padding:10px;margin:0 auto 16px;max-width:1400px;box-shadow:0 1px 3px #0002}}
.h{{font-weight:600;margin-bottom:6px}} .h span{{font-weight:400;color:#888;margin-left:8px;font-size:13px}}
.tabs a{{margin-right:12px;font-size:13px}} img{{width:100%;border-radius:6px;margin-top:6px}}</style>
<h2>{html.escape(os.path.basename(meta['video']))}：{len(meta['boards'])} 张板书，{len(meta['slides'])} 张幻灯片</h2>
{''.join(cards)}"""
    open(os.path.join(out, "index.html"), "w", encoding="utf-8").write(doc)

if __name__ == "__main__":
    main()
