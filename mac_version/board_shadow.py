#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""影子模式：给每一处笔迹记下“何时写上、何时消失”，处理完后列出“存在过一段时间、但没有被任何一张已存板书拍到”的内容。

只旁听、不干预：board_capture.py 在每块板每一帧算出字迹之后把结果递给这里（一行调用），
这里不改动传进来的任何数据，也不影响擦除判断、去重和输出的图片。只有加了 --shadow 才启用；
结果写在输出文件夹的「影子模式/」里（漏截清单.json、漏截清单.html 和每一条的示意图）。

做法（思路来自板书摘要的论文里“笔迹存活表”的想法，但不输出拼接图，只用来检查）：
  · 逐像素记：这一点从什么时候起有字（on）、最后一次确认有字是什么时候（off）。
    “还有字”按膨胀后的字迹判断，容忍笔画边缘一两个像素的抖动；看不见的地方（被挡、从没看见过）不算消失。
  · 一点连续 PERSIST 秒确认没有字了，才算消失，记下一条（位置、on、off）。存在不到 MIN_LIFE 秒的不记（残影、笔误）。
  · 结束时，对每一条看有没有“同一块板、时间落在 [on, off] 里、且那个位置有字”的已存板书。没有的就是可能漏截的。
  · 把可能漏截的点按消失时间和位置归并成块，太小的不报。
"""
import json, os, pickle, sys

import cv2
import numpy as np

PERSIST = 4.0          # 连续这么多秒确认没有字，才算消失
NEAR = 9               # 判断“字还在不在”时放宽的范围（像素直径）
REVIVE = 60.0          # 消失后这么多秒内原处又有字，当作没消失过
MIN_LIFE = 20.0        # 存在不到这么多秒的笔迹不算内容
TOL = 3.0              # 已存板书的时间与存活区间比较时的宽限（秒）
GAP = 20.0             # 消失时间相隔超过这么多秒的，分成不同的块
MIN_FRAC = 0.00035     # 一块至少占板面这么大比例才报
MIN_PX = 120           # 一块至少这么多个笔迹像素才报
SAME = 0.75            # 一块的形状有这么大比例出现在某张已存板书里（允许错开几个像素），就算已经拍到
SHIFT = 10             # 比较形状时允许错开的像素数（推拉黑板后重新对位会差几个像素）


def _ell(k):
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))


def _clock(t):
    t = int(round(t)); return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


class _TrackState:
    def __init__(self, shape):
        self.shape = shape
        self.on = np.full(shape, np.inf, np.float32)       # 从何时起有字（inf = 现在没有）
        self.ok = np.zeros(shape, np.float32)              # 最后一次确认有字的时间
        self.miss = np.full(shape, np.inf, np.float32)     # 这一轮“没看到字”是从何时开始的（inf = 没有在缺）
        self.gone = np.full(shape, np.inf, np.float32)     # 何时被判为消失、进入观察期（inf = 不在观察期）
        self.rid = np.full(shape, -1, np.int32)            # 消失时配的示意图在 refs 里的序号
        self.batches = []                                  # 消失记录：dict(ys, xs, on, off, rid)
        self.last_t = None
        self.refs = []                                     # 示意图用的真实画面
        self.last_ref_t = -1e9


class Shadow:
    def __init__(self, record=None):
        self.tracks = {}
        self.areas = {}
        self.rec = open(record, "wb") if record else None

    # ------------------------------------------------------------ 逐帧旁听
    def observe(self, tr, t, ink, known):
        """tr：board_capture 的 Track；ink：这一帧虚拟黑板上的字迹（bool）；known：确实看见过的区域（None = 全部）。"""
        if self.rec is not None:                            # 调试用：把每一帧的字迹存下来，之后可以不重跑视频、反复试验这里的规则
            pickle.dump((tr.name, tr.col["name"], t, ink.shape, np.packbits(ink), None if known is None else np.packbits(known)), self.rec, protocol=pickle.HIGHEST_PROTOCOL)
        st = self.tracks.get(tr.name)
        if st is None or st.shape != ink.shape:
            st = self.tracks[tr.name] = _TrackState(ink.shape); self.areas[tr.name] = int(ink.size)
        st.last_t = t; st.tr = tr; st.col = tr.col["name"]
        u8 = ink.astype(np.uint8)
        near = cv2.dilate(u8, _ell(NEAR)).astype(bool)      # 判断“还在不在”：放宽几个像素（推拉黑板后重新对位会差一点）
        tight = cv2.dilate(u8, _ell(5)).astype(bool)        # 判断“又回来了”：要基本在原处
        held = np.isfinite(st.gone)                         # 已判为消失、还在观察期里的点
        alive = np.isfinite(st.on) & ~held
        present = alive & near
        st.ok[present] = t; st.miss[present] = np.inf
        absent = alive & ~near
        if known is not None:
            hidden = absent & ~known                        # 看不见：不算缺，也不延续之前的“缺”
            st.miss[hidden] = np.inf
            absent &= known
        st.miss[absent & np.isinf(st.miss)] = t
        dead = absent & (t - st.miss >= PERSIST)
        if dead.any():                                      # 先进观察期：REVIVE 秒内原处又有字，就当作没消失过（字迹检测的短暂抖动）
            st.rid[dead] = self._ref(tr, st, t, dead)
            st.gone[dead] = t; st.miss[dead] = np.inf
        back = held & tight
        if back.any(): st.gone[back] = np.inf; st.ok[back] = t
        over = held & ~back & (t - st.gone >= REVIVE)
        if over.any(): self._close(st, over)
        new = ink & ~np.isfinite(st.on)
        if new.any(): st.on[new] = t; st.ok[new] = t

    @staticmethod
    def _close(st, mask):
        """观察期满仍没回来：记为消失。存在不到 MIN_LIFE 秒的不记。"""
        keep = mask & (st.ok - st.on >= MIN_LIFE)
        if keep.any():
            ys, xs = np.nonzero(keep)
            st.batches.append(dict(ys=ys.astype(np.uint16), xs=xs.astype(np.uint16), on=st.on[keep].copy(), off=st.ok[keep].copy(), rid=st.rid[keep].copy()))
        st.on[mask] = np.inf; st.gone[mask] = np.inf; st.rid[mask] = -1

    def _ref(self, tr, st, t, mask):
        """消失之前的一张真实画面，做示意图用：从这块板最近的画面里挑这些点被挡得最少的一张。返回它在 st.refs 里的序号（没有则 -1）。"""
        if t - st.last_ref_t < 6 and st.refs: return len(st.refs) - 1
        t_before = float(st.miss[mask].min()) - 1.0; t_after = float(np.median(st.on[mask]))
        frames = [h for h in getattr(tr, "bank", ()) if t_after <= h["t"] <= t_before and h["shape"] == mask.shape]
        if not frames: return -1
        best = None
        for h in frames[-30:]:
            occ = np.unpackbits(np.asarray(h["occ"], np.uint8), count=mask.size).reshape(mask.shape).astype(bool)
            score = (round(float(occ[mask].mean()), 2), -h["t"])
            if best is None or score < best[0]: best = (score, h)
        st.refs.append(dict(t=best[1]["t"], jpg=best[1]["jpg"], off=best[1].get("off", (0, 0)))); st.last_ref_t = t
        return len(st.refs) - 1

    @staticmethod
    def _last_ref(st, mask):
        """这块板最后还看得到时的一张真实画面（给“结束时仍在板上”的条目做示意图）。"""
        tr = getattr(st, "tr", None)
        frames = [h for h in (tr.bank if tr is not None else []) if h["shape"] == mask.shape]
        best = None
        for h in frames[-30:]:
            occ = np.unpackbits(np.asarray(h["occ"], np.uint8), count=mask.size).reshape(mask.shape).astype(bool)
            score = (round(float(occ[mask].mean()), 2), -h["t"])
            if best is None or score < best[0]: best = (score, h)
        return None if best is None else dict(t=best[1]["t"], jpg=best[1]["jpg"], off=best[1].get("off", (0, 0)))

    # ------------------------------------------------------------ 结束时汇总
    def finish(self, kept, out_dir):
        """kept：最终保存的板书（board_capture 去重之后的那些）。返回汇总；结果写进 out_dir。"""
        os.makedirs(out_dir, exist_ok=True)
        for st in self.tracks.values():                    # 先取好“结束时”的示意图，之后不再需要 Track 对象
            if not hasattr(st, "end_ref"):
                st.end_ref = self._last_ref(st, np.isfinite(st.on)); st.tr = None
        for st in self.tracks.values():                    # 汇总要用的“结束时”的状态先定下来（观察期里的点按消失记）
            held = np.isfinite(st.gone)
            if held.any(): self._close(st, held)
        if os.environ.get("NOTES_SHADOW_DUMP"):            # 调试用：把记录存下来，之后可以不重跑视频、只重做汇总（python3 board_shadow.py 记录.pkl 输出文件夹）
            with open(os.path.join(out_dir, "记录.pkl"), "wb") as f:
                pickle.dump(dict(tracks=self.tracks, areas=self.areas,
                                 kept=[{k: c.get(k) for k in ("track", "col", "ink", "t", "t_event")} for c in kept]), f, protocol=pickle.HIGHEST_PROTOCOL)
        for f in os.listdir(out_dir):
            if f.startswith("漏截_") and f.endswith(".jpg"): os.remove(os.path.join(out_dir, f))
        items, total_px, covered_px, per_track = [], 0, 0, {}
        if self.rec is not None: self.rec.close(); self.rec = None
        for name, st in self.tracks.items():
            held = np.isfinite(st.gone)
            if held.any(): self._close(st, held)            # 结束时还在观察期里的：按消失记
            # 视频结束时还在板上的字：也要有已存的板书拍到
            alive = np.isfinite(st.on) & ((st.last_t or 0) - st.on >= MIN_LIFE)
            batches = list(st.batches)
            if alive.any():
                ys, xs = np.nonzero(alive)
                batches.append(dict(ys=ys.astype(np.uint16), xs=xs.astype(np.uint16), on=st.on[alive].copy(),
                                    off=np.full(int(alive.sum()), st.last_t, np.float32), rid=np.full(int(alive.sum()), -2, np.int32), end=True))
            if not batches: continue
            ys = np.concatenate([b["ys"] for b in batches]).astype(np.int32)
            xs = np.concatenate([b["xs"] for b in batches]).astype(np.int32)
            on = np.concatenate([b["on"] for b in batches]); off = np.concatenate([b["off"] for b in batches])
            rid = np.concatenate([b["rid"] for b in batches])
            covered = np.zeros(len(ys), bool)
            caps = [c for c in kept if c.get("track") == name and c["ink"].shape == st.shape]
            inkds = [cv2.dilate(c["ink"].astype(np.uint8), _ell(7)).astype(bool) for c in caps]
            Hs, Ws = st.shape
            # 比形状时看同一列的全部已存板书：同一块板被推走再推回来后，程序可能给它换了编号（左1 → 左2），坐标也可能差几个像素
            inkd5 = []
            for c in kept:
                if c.get("col") != getattr(st, "col", None): continue
                d = cv2.dilate(c["ink"].astype(np.uint8), _ell(5))
                if d.shape != st.shape:
                    pad = np.zeros(st.shape, np.uint8); hh, ww = min(Hs, d.shape[0]), min(Ws, d.shape[1])
                    pad[:hh, :ww] = d[:hh, :ww]; d = pad
                inkd5.append(d.astype(bool))

            def shape_match(py, px):
                """这些点的形状在已存板书里出现了多大比例：对每张板书试着上下左右错开几个像素，取最好的。
                逐像素按时间核对会被两种情况骗过：字迹检测短暂抖动（同一处字“消失又出现”），以及黑板推拉后对位差了几个像素。"""
                best = 0.0
                for d in inkd5:
                    for dy in range(-SHIFT, SHIFT + 1, 2):
                        yy = py + dy; oky = (yy >= 0) & (yy < Hs)
                        for dx in range(-SHIFT, SHIFT + 1, 2):
                            xx = px + dx; ok = oky & (xx >= 0) & (xx < Ws)
                            if ok.sum() < 0.8 * len(py): continue
                            v = float(d[yy[ok], xx[ok]].sum()) / len(py)
                            if v > best: best = v
                return best
            for c, inkd in zip(caps, inkds):
                tk = float(c.get("t_event", c["t"]))
                covered |= inkd[ys, xs] & (on - TOL <= tk) & (tk <= off + TOL)
            miss = ~covered; rescued = 0
            if not miss.any():
                total_px += len(ys); covered_px += len(ys)
                per_track[name] = dict(pixels=int(len(ys)), covered=int(len(ys)), captures=len(caps)); continue
            min_px = max(MIN_PX, int(MIN_FRAC * st.shape[0] * st.shape[1]))
            order = np.argsort(off[miss]); idx = np.nonzero(miss)[0][order]
            cuts = np.nonzero(np.diff(off[idx]) > GAP)[0] + 1
            for group in np.split(idx, cuts):
                m = np.zeros(st.shape, np.uint8); m[ys[group], xs[group]] = 1
                k = max(15, int(st.shape[1] / 45)) | 1
                n, lab, stats, _ = cv2.connectedComponentsWithStats(cv2.morphologyEx(m, cv2.MORPH_CLOSE, _ell(k)), connectivity=8)
                labs = lab[ys[group], xs[group]]
                for j in range(1, n):
                    sel = group[labs == j]
                    if len(sel) < min_px: continue
                    x, y, w, h = (int(v) for v in stats[j, :4])
                    r = int(np.bincount(rid[sel] + 2).argmax()) - 2      # 这块里最多的点用的是哪张示意图（-2 = 结束时仍在，-1 = 没有）
                    ref = st.end_ref if r == -2 else (st.refs[r] if 0 <= r < len(st.refs) else None)
                    pm = np.zeros(st.shape, np.uint8); pm[ys[sel], xs[sel]] = 1
                    # 三个用来分辨误报的量：这块的形状在别的已存板书里还在不在（字迹检测抖动）；笔画粗不粗（擦痕、粉笔灰是成片的）；是不是贴着板边的细条
                    same = shape_match(ys[sel], xs[sel])
                    thick = float(cv2.erode(pm, _ell(5)).sum()) / len(sel)
                    H, W = st.shape; mx, my = max(6, int(0.012 * W)), max(6, int(0.02 * H))
                    edge = bool((x + w <= 3 * mx) or (x >= W - 3 * mx) or (y + h <= 3 * my) or (y >= H - 3 * my))
                    if same >= SAME:                      # 形状还在某张已存板书里：不是漏截，按已拍到计
                        covered[sel] = True; rescued += len(sel); continue
                    if edge: continue                     # 贴着板边的细条：板框、粉笔槽的反光
                    items.append(dict(track=name, box=[x, y, w, h], pixels=int(len(sel)), same=round(same, 3), thick=round(thick, 3),
                                      t_on=float(np.median(on[sel])), t_off=float(np.median(off[sel])),
                                      at_end=r == -2, ref=ref, shape=list(st.shape)))
            total_px += len(ys); covered_px += int(covered.sum())
            per_track[name] = dict(pixels=int(len(ys)), covered=int(covered.sum()), captures=len(caps))
        items.sort(key=lambda z: (z["t_off"], z["track"]))
        for i, it in enumerate(items, 1):
            ref = it.pop("ref"); it["id"] = i; it["image"] = None
            if ref is not None:
                img = cv2.imdecode(np.frombuffer(ref["jpg"], np.uint8), cv2.IMREAD_COLOR)
                oy, ox = ref.get("off", (0, 0)); img = np.ascontiguousarray(img[oy:, ox:])     # 存的画面四周多留了一圈：框的位置是按板面算的
                x, y, w, h = it["box"]; pad = 12
                cv2.rectangle(img, (max(0, x - pad), max(0, y - pad)), (min(img.shape[1] - 1, x + w + pad), min(img.shape[0] - 1, y + h + pad)), (0, 0, 255), 3)
                if img.shape[1] > 1500: img = cv2.resize(img, (1500, int(img.shape[0] * 1500 / img.shape[1])), interpolation=cv2.INTER_AREA)
                it["image"] = f"漏截_{i:03d}_{_clock(it['t_off']).replace(':', '-')}_{it['track']}.jpg"; it["image_t"] = round(ref["t"], 1)
                cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tofile(os.path.join(out_dir, it["image"]))
            it["t_on"] = round(it["t_on"], 1); it["t_off"] = round(it["t_off"], 1)
        summary = dict(tracks=per_track, content_pixels=total_px, covered_pixels=covered_px,
                       coverage=round(covered_px / total_px, 4) if total_px else None, items=items,
                       params=dict(persist=PERSIST, min_life=MIN_LIFE, tol=TOL, gap=GAP, min_frac=MIN_FRAC, min_px=MIN_PX))
        with open(os.path.join(out_dir, "漏截清单.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
        self._html(summary, out_dir)
        return summary

    @staticmethod
    def _html(s, out_dir):
        rows = []
        for it in s["items"]:
            when = ("视频结束时仍在板上" if it["at_end"] else f"约 {_clock(it['t_off'])} 消失")
            pic = f'<img src="{it["image"]}" loading="lazy">' if it["image"] else '<p class="none">没有可用的示意图</p>'
            rows.append(f'<section><h3>{it["id"]}. 板 {it["track"]} · 约 {_clock(it["t_on"])} 写上 · {when}</h3>'
                        f'<p>笔迹像素 {it["pixels"]}，位置 {it["box"]}' + (f'；示意图取自 {_clock(it["image_t"])}' if it["image"] else "") + f'</p>{pic}</section>')
        cov = "—" if s["coverage"] is None else f'{s["coverage"]:.1%}'
        page = ('<!doctype html><meta charset="utf-8"><title>影子模式 · 漏截清单</title>'
                '<style>body{font:15px/1.7 -apple-system,"PingFang SC",sans-serif;margin:24px auto;max-width:1100px;padding:0 20px;color:#1d1f1e}'
                'img{max-width:100%;border-radius:8px}section{margin:26px 0}h3{margin:0 0 4px}p{margin:0 0 8px;color:#5b605d}.none{color:#999}</style>'
                f'<h2>影子模式 · 漏截清单</h2><p>存在超过 {s["params"]["min_life"]:.0f} 秒的笔迹中，被已存板书拍到的比例（按像素）：{cov}。'
                f'以下 {len(s["items"])} 处存在过但没有出现在任何一张已存板书里，红框是它的位置。请对照录像判断是真的漏截，还是残影、反光等误报。</p>'
                + ("".join(rows) or "<p>没有发现可能漏截的内容。</p>"))
        with open(os.path.join(out_dir, "漏截清单.html"), "w", encoding="utf-8") as f: f.write(page)


if __name__ == "__main__":
    # 调试入口，都不需要重跑视频：
    #   python3 board_shadow.py 记录.pkl 输出文件夹                 用存下的消失记录重做汇总
    #   python3 board_shadow.py --replay 逐帧.pkl 记录.pkl 输出文件夹   用存下的逐帧字迹从头重放（改了逐帧规则之后用）
    if sys.argv[1] == "--replay":
        with open(sys.argv[3], "rb") as f: kept = pickle.load(f)["kept"]
        sh = Shadow()
        class _T: pass
        with open(sys.argv[2], "rb") as f:
            while True:
                try: name, col, t, shape, ink, known = pickle.load(f)
                except EOFError: break
                tr = _T(); tr.name = name; tr.col = dict(name=col); tr.bank = ()
                n = shape[0] * shape[1]
                sh.observe(tr, t, np.unpackbits(ink, count=n).reshape(shape).astype(bool),
                           None if known is None else np.unpackbits(known, count=n).reshape(shape).astype(bool))
        r = sh.finish(kept, sys.argv[4])
    else:
        with open(sys.argv[1], "rb") as f: saved = pickle.load(f)
        sh = Shadow(); sh.tracks, sh.areas = saved["tracks"], saved["areas"]
        r = sh.finish(saved["kept"], sys.argv[2])
    print("覆盖率", r["coverage"], "| 可能漏截", len(r["items"]), "处")
