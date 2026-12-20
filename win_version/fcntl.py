"""Windows 上没有 fcntl 这个模块。transcribe.py 只用它给一个文件加锁（防止同一个视频被重复处理），
这里用 msvcrt 提供同样的名字，transcribe.py 就可以原样使用。在其他系统上，这个文件会让位给系统自带的 fcntl。"""
import os, sys

if os.name != "nt":
    import importlib.machinery, importlib.util
    _here = os.path.dirname(os.path.abspath(__file__))
    _spec = importlib.machinery.PathFinder.find_spec("fcntl", [p for p in sys.path if os.path.abspath(p or ".") != _here])
    _real = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(_real)
    sys.modules[__name__] = _real
else:
    import msvcrt
    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

    def flock(f, op):
        """只支持整个文件的独占锁：锁住文件的第一个字节。拿不到锁时和 fcntl 一样抛 BlockingIOError。"""
        fd = f if isinstance(f, int) else f.fileno()
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK if op & LOCK_UN else (msvcrt.LK_NBLCK if op & LOCK_NB else msvcrt.LK_LOCK), 1)
        except OSError as e:
            if op & LOCK_UN: return
            raise BlockingIOError(e.errno, "文件已被另一个进程锁住") from None
