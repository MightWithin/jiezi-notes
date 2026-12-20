"""过热保护：读处理器最热处的温度，热了就放慢，太热就停下来等它凉。

每次取最热的 3 个传感器的平均，再和前几次的读数做平滑
（约 5 秒的时间常数）。原来只看最热的那一个，某个核心一两秒的尖峰就会让它歇下来，而系统的风扇看的是平滑过的温度。
另外单个传感器的读数比暂停温度高 5°C 以上时，不等平滑，立刻暂停（防备平滑把真的急升拖慢）。

做法（都在 Guard 里）：
- 低于 soft：照常跑。
- soft 到 hard 之间：每干一段活就歇一段，越接近 hard 歇得越久（占用从约三分之二降到约三分之一）。
- 到了 hard：停下，等温度回落到 resume 再继续；等了 max_wait 秒还没凉下来（多半是别的程序在发热），改成慢速继续，不无限期等。
- 读不到温度（不是 Mac、系统不让读、机型的传感器名字不认识）：什么都不做，和没有这层保护时一样。

温度读的是 AppleSMC 里处理器各核心的传感器（和常见的温度监控软件读的是同一处），不需要管理员权限。
环境变量：NOTES_HEAT_GUARD=0 关掉；NOTES_HEAT_SOFT / NOTES_HEAT_HARD / NOTES_HEAT_RESUME 改门槛（摄氏度）。
图形界面里选的“暂停温度”就是经这几个环境变量传进来的（app.py 的 board_args：暂停 = 所选温度，放慢 = 减 8，恢复 = 减 12）。
"""
import os
import struct
import sys
import time

SOFT, HARD, RESUME = 92.0, 100.0, 88.0     # 默认门槛（摄氏度）：暂停 100，放慢 = 减 8，恢复 = 减 12
TOP_N = 3                                   # 取最热的几个传感器的平均
SMOOTH = 0.4                                # 平滑：新读数占的比例（每 2 秒读一次时，时间常数约 5 秒）
SPIKE = 5.0                                 # 单个传感器比暂停温度高出这么多：立刻暂停
CHECK_EVERY = 2.0                           # 每隔这么多秒看一次温度
MAX_WAIT = 600.0                            # 一次最多停这么久

_smc = None          # (调用函数, 温度键列表)；False = 试过了，读不了


def _open_smc():
    """打开 AppleSMC，并找出里面的处理器温度键。失败返回 False。"""
    if sys.platform != "darwin": return False
    try:
        import ctypes, ctypes.util
        io = ctypes.CDLL(ctypes.util.find_library("IOKit")); libc = ctypes.CDLL(ctypes.util.find_library("c"))
        io.IOServiceMatching.restype = ctypes.c_void_p; io.IOServiceMatching.argtypes = [ctypes.c_char_p]
        io.IOServiceGetMatchingService.restype = ctypes.c_uint32; io.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        io.IOServiceOpen.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
        io.IOConnectCallStructMethod.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t,
                                                 ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]

        class Vers(ctypes.Structure):
            _fields_ = [("major", ctypes.c_uint8), ("minor", ctypes.c_uint8), ("build", ctypes.c_uint8), ("reserved", ctypes.c_uint8), ("release", ctypes.c_uint16)]

        class PLimit(ctypes.Structure):
            _fields_ = [("version", ctypes.c_uint16), ("length", ctypes.c_uint16), ("cpu", ctypes.c_uint32), ("gpu", ctypes.c_uint32), ("mem", ctypes.c_uint32)]

        class KeyInfo(ctypes.Structure):
            _fields_ = [("dataSize", ctypes.c_uint32), ("dataType", ctypes.c_uint32), ("dataAttributes", ctypes.c_uint8)]

        class KeyData(ctypes.Structure):
            _fields_ = [("key", ctypes.c_uint32), ("vers", Vers), ("pLimitData", PLimit), ("keyInfo", KeyInfo), ("result", ctypes.c_uint8),
                        ("status", ctypes.c_uint8), ("data8", ctypes.c_uint8), ("data32", ctypes.c_uint32), ("bytes", ctypes.c_uint8 * 32)]

        task = ctypes.c_uint32.in_dll(libc, "mach_task_self_").value
        svc = io.IOServiceGetMatchingService(0, io.IOServiceMatching(b"AppleSMC")); conn = ctypes.c_uint32()
        if not svc or io.IOServiceOpen(svc, task, 0, ctypes.byref(conn)) != 0: return False

        def call(inp):
            out = KeyData(); n = ctypes.c_size_t(ctypes.sizeof(KeyData))
            r = io.IOConnectCallStructMethod(conn, 2, ctypes.byref(inp), ctypes.sizeof(KeyData), ctypes.byref(out), ctypes.byref(n))
            return out if r == 0 and out.result == 0 else None

        def info(key):
            a = KeyData(); a.key = key; a.data8 = 9; o = call(a)
            return None if o is None else (o.keyInfo.dataSize, struct.pack(">I", o.keyInfo.dataType))

        def value(key, size, ty):
            b = KeyData(); b.key = key; b.keyInfo.dataSize = size; b.data8 = 5; v = call(b)
            if v is None: return None
            raw = bytes(v.bytes[:size])
            if ty == b"flt " and size == 4: return struct.unpack("<f", raw)[0]
            if ty == b"sp78" and size == 2: return struct.unpack(">h", raw)[0] / 256.0
            return None

        count_key = struct.unpack(">I", b"#KEY")[0]
        b = KeyData(); b.key = count_key; b.keyInfo.dataSize = 4; b.data8 = 5; r = call(b)
        if r is None: return False
        total = struct.unpack(">I", bytes(r.bytes[:4]))[0]
        keys = []
        for i in range(min(total, 6000)):
            q = KeyData(); q.data8 = 8; q.data32 = i; r = call(q)
            if r is None: continue
            name = struct.pack(">I", r.key)
            # Tp / Te：Apple 芯片的性能核和能效核；TC：处理器（Intel 机型上也是这个前缀）
            if name[:2] in (b"Tp", b"Te", b"TC"):
                inf = info(r.key)
                if inf and inf[1] in (b"flt ", b"sp78"):
                    v = value(r.key, *inf)
                    if v is not None and 10.0 < v < 125.0: keys.append((r.key, inf[0], inf[1]))
        if not keys: return False
        return (value, keys)
    except Exception:
        return False


def read_temps():
    """处理器各传感器的温度（摄氏度）列表；读不到返回 None。"""
    global _smc
    if _smc is None: _smc = _open_smc()
    if not _smc: return None
    value, keys = _smc
    out = []
    try:
        for k, size, ty in keys:
            v = value(k, size, ty)
            if v is not None and 10.0 < v < 125.0: out.append(v)
    except Exception:
        return None
    return out or None


def read_temp():
    """处理器最热处的温度（摄氏度）；读不到返回 None。"""
    vs = read_temps()
    return None if vs is None else max(vs)


def read_level():
    """Guard 用的读数：(最热的 TOP_N 个传感器的平均, 最热的那一个)；读不到返回 None。"""
    vs = read_temps()
    if vs is None: return None
    top = sorted(vs, reverse=True)[:TOP_N]
    return (sum(top) / len(top), top[0])


def _env(name, default):
    try: return float(os.environ[name])
    except Exception: return default


class Guard:
    """在处理循环中调用 check()。report 分别报告减速、暂停降温和恢复。"""

    def __init__(self, report=None, read=read_level, sleep=time.sleep, clock=time.time,
                 soft=None, hard=None, resume=None, max_wait=MAX_WAIT, every=CHECK_EVERY):
        self.enabled = os.environ.get("NOTES_HEAT_GUARD", "1") != "0"
        self.soft = _env("NOTES_HEAT_SOFT", SOFT) if soft is None else soft
        self.hard = _env("NOTES_HEAT_HARD", HARD) if hard is None else hard
        self.resume = _env("NOTES_HEAT_RESUME", RESUME) if resume is None else resume
        if not (self.resume < self.soft < self.hard): self.soft, self.hard, self.resume = SOFT, HARD, RESUME
        self.report, self.read, self.sleep, self.clock = report, read, sleep, clock
        self.max_wait, self.every = max_wait, every
        self.last = None            # 上次看温度的时刻
        self.slow = False           # 正在减速处理，只在切换状态时通知界面
        self.paused = 0.0           # 一共停了多少秒
        self.peak = None            # 见过的最高温度（单个传感器）
        self.level = None           # 平滑后的温度

    def _read(self):
        """读一次：返回 (这次的温度, 最热的单个传感器)。read 可以返回一个数，也可以返回 (温度, 最热的)。"""
        r = self.read()
        if r is None: return None, None
        return (float(r), float(r)) if not isinstance(r, tuple) else (float(r[0]), float(r[1]))

    def _say(self, state, temp):
        if self.report:
            try: self.report(state, temp)
            except Exception: pass

    def _resume(self):
        self.slow = False
        self._say("继续", self.level)

    def check(self):
        """看一次温度（两次之间至少隔 every 秒），需要时在这里歇着。返回这次歇了多少秒。"""
        if not self.enabled: return 0.0
        now = self.clock()
        if self.last is None: self.last = now; return 0.0
        worked = now - self.last
        if worked < self.every: return 0.0
        raw, top = self._read()
        if raw is None:
            if self.slow: self._resume()
            self.level = None
            self.last = now; return 0.0
        if self.peak is None or top > self.peak: self.peak = top
        # 最热处都已降至恢复线时，避免上次的高温读数继续引发减速。
        self.level = raw if self.level is None or top <= self.resume else SMOOTH * raw + (1 - SMOOTH) * self.level
        temp = self.level
        rested = 0.0
        if temp >= self.hard or top >= self.hard + SPIKE:
            # 太热：停下来等它凉
            self._say("降温", top if top >= self.hard + SPIKE else temp)
            t2 = raw
            while rested < self.max_wait:
                self.sleep(2.0); rested += 2.0
                t2, top2 = self._read()
                if t2 is None: break
                if top2 > self.peak: self.peak = top2
                self.level = t2                                  # 停着时直接看当下的读数，凉了就继续
                if t2 <= self.resume and top2 < self.hard + SPIKE: break
                self._say("降温", top2 if top2 >= self.hard + SPIKE else t2)
            # 退出等待就已开始工作，无需等下一次取样才撤下“降温中”。
            self._resume()
            if t2 is None: self.level = None
        elif temp >= self.soft:
            # 偏热：干一段歇一段，越接近上限歇得越久（歇的时间是刚才干活时间的 0.5 到 2 倍）
            k = 0.5 + 1.5 * (temp - self.soft) / (self.hard - self.soft)
            rested = min(10.0, worked * k)
            if not self.slow: self.slow = True; self._say("减速", temp)
            self.sleep(rested)
        elif self.slow:
            self._resume()
        self.paused += rested
        self.last = self.clock()
        return rested


if __name__ == "__main__":
    t = read_temp()
    print("读不到处理器温度（这台电脑上过热保护不起作用）。" if t is None else "处理器最热处：%.1f°C（%d 个传感器）" % (t, len(_smc[1])))
