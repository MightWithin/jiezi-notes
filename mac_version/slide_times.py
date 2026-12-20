"""幻灯片的时间：每张幻灯片每次显示的时段、它在时间轴里的位置、它对应哪几段讲课。

- 截取时（slide_capture.SlideStore）每张幻灯片记下每一次显示的时段 shows = [[开始, 结束], …]。
- 一次显示满 STAY 秒算“停留”，不满算“翻过”。
- 位置 t_main：第一次停留的开始；从没停留过的（只被翻过），用第一次出现的时间。
- 对应的讲课时段 spans：它的每一次停留；只被翻过的，就是第一次出现的那一下。spans[0] 从 t_main 开始，spans[1:] 是“回到此页”。
- 只被翻过的幻灯片和其他幻灯片一样保存、一样显示，只是位置和对应时段按上面算。
- 原有的 t（第一次出现）、t_end、again 不变，旧的读法照样能用。

旧版结果若没有 shows：把所有幻灯片每次出现的开始时间（t 和 again）排成一列，每次显示到下一次出现为止、
不超过这张的 t_end，近似算出来（画面中途切到黑板时，停留会估长一些；重新截取就是准确的）。
只用标准库：app.py 和 make_timeline.py 都用它，它们不需要 opencv。
"""

STAY = 8.0      # 一次显示满这么多秒算“停留”（老师讲了它）；不满算“翻过”
JOIN = 4.0      # 同一页前后两次显示之间没有别的页、间隔不超过这么多秒：算同一次（检测的短暂中断、有人从前面走过）


def _r(x):
    return round(float(x), 1)


def shows_of(slides):
    """每张幻灯片的显示时段，与 slides 一一对应：[[开始, 结束], …]，按时间排好。
    有 shows 的用它；没有的按 t / again / t_end 近似。同一页相邻两次显示之间没有别的页、间隔很短的并成一次。"""
    ev = []                                                     # [开始, 结束（未知为 None）, 序号]
    for i, s in enumerate(slides):
        sh = s.get("shows")
        if sh:
            ev += [[float(a), float(b), i] for a, b in sh]
        else:
            starts = {float(s["t"])} | {float(x) for x in s.get("again") or []}
            ev += [[a, None, i] for a in sorted(starts)]
    ev.sort(key=lambda e: (e[0], e[2]))
    for k, e in enumerate(ev):                                  # 近似：显示到下一次（任何一页）出现为止，不超过这张的 t_end
        if e[1] is None:
            nxt = next((x[0] for x in ev[k + 1:] if x[0] > e[0]), None)
            end = float(slides[e[2]].get("t_end", e[0]))
            e[1] = max(e[0], end if nxt is None else min(end, nxt))
    merged = []
    for e in ev:
        if merged and merged[-1][2] == e[2] and e[0] - merged[-1][1] <= JOIN:
            merged[-1][1] = max(merged[-1][1], e[1])
        else:
            merged.append(list(e))
    out = [[] for _ in slides]
    for a, b, i in merged:
        out[i].append([_r(a), _r(b)])
    return out


def annotate(slides, stay=STAY):
    """给每张幻灯片加上 t_main（时间轴里的位置）和 spans（对应的讲课时段）。就地修改，也返回 slides。"""
    for s, sh in zip(slides, shows_of(slides)):
        if not sh: sh = [[_r(s["t"]), _r(s.get("t_end", s["t"]))]]
        stays = [x for x in sh if x[1] - x[0] >= stay]
        spans = stays or sh[:1]
        s["t_main"] = spans[0][0]
        s["spans"] = spans
    return slides
