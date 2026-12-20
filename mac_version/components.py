"""芥子听课的依赖组件（macOS）：检查本机已有的，缺少的在用户点击后安装。

- Python 组件（numpy、opencv-python）用当前 Python 自带的 pip 装进本应用自己的目录
  （~/Library/Application Support/芥子听课/组件/<Python 版本-芯片>/site-packages），不改动系统或用户的 Python 环境。
- ffmpeg 优先使用本机已有的；没有时从固定地址下载固定版本，核对 SHA-256 后放进本应用自己的目录（…/ffmpeg/bin）。
- 打开程序、进入设置页或点击设置页左下角的刷新按钮时，只检查本机，不下载任何东西。
"""
import hashlib
import http.client
import importlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import app_paths

TOOL = Path(__file__).resolve().parent
TAG = 'py%d%d-%s' % (sys.version_info[0], sys.version_info[1], platform.machine() or 'unknown')
ROOT = Path(os.environ.get('NOTES_COMPONENT_ROOT') or app_paths.support_path('组件', TAG))
SITE = ROOT / 'site-packages'
BIN = ROOT / 'ffmpeg' / 'bin'
EXTRA_PATH = ('/opt/homebrew/bin', '/usr/local/bin')
# 组件：标题、说明、安装方式、要装的包
GROUPS = {
    'vision': ('板书与幻灯片识别', '截取板书和幻灯片、框选位置时需要。', 'pip', ('numpy', 'opencv-python')),
    'ffmpeg': ('视频处理', '下载回放、读取视频、提取音频和生成预览时需要。', 'download', ('ffmpeg', 'ffprobe')),
}


# ffmpeg 的可执行文件：Martin Riedl 的构建站（ffmpeg.martin-riedl.de）发布的 9.0.2 版，地址和校验值固定，不自动升级。
FFMPEG_HOST = 'ffmpeg.martin-riedl.de'
FFMPEG_VERSION = '9.0.2'
FFMPEG_FILES = {
    'arm64': {
        'ffmpeg': dict(url='https://ffmpeg.martin-riedl.de/download/macos/arm64/1789931890_9.0.2/ffmpeg.zip', size=28395699,
                       sha256='c8ed4c4e6978a03c485edbfe4e0a5dc2380f8a30bba5150531b31b094492d924'),
        'ffprobe': dict(url='https://ffmpeg.martin-riedl.de/download/macos/arm64/1789931890_9.0.2/ffprobe.zip', size=28317701,
                        sha256='fcbe839537485eaee7a7a8bc5cbc0f90d53617e80943e8a5b2e31cb851197ea6'),
    },
    'x86_64': {
        'ffmpeg': dict(url='https://ffmpeg.martin-riedl.de/download/macos/amd64/1789931006_9.0.2/ffmpeg.zip', size=33816391,
                       sha256='7c6b4125b191cbf773832dc51f424cf2b6bb7da43007d1e066f95909e47cacd4'),
        'ffprobe': dict(url='https://ffmpeg.martin-riedl.de/download/macos/amd64/1789931006_9.0.2/ffprobe.zip', size=33719233,
                        sha256='2322438ed2f6319a691291b247d09c69dcaa3a982460d1f269a7e1af335cfdfd'),
    },
}


def digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


class Cancelled(Exception):
    pass


def activate():
    """让本进程和它启动的子进程都能找到装在应用目录里的组件。重复调用无妨。"""
    site = str(SITE)
    if site not in sys.path:
        sys.path.insert(1, site)                    # 紧跟在程序自己的目录后面，和子进程里 PYTHONPATH 的次序一致：
                                                    # 否则本进程可能拿系统的 numpy 配这里装的 cv2（版本对不上），而检查用的子进程却显示“已就绪”
    parts = [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p]
    if site not in parts:
        os.environ['PYTHONPATH'] = os.pathsep.join(parts + [site])
    path = os.environ.get('PATH', '').split(os.pathsep)
    os.environ['PATH'] = os.pathsep.join(path + [p for p in EXTRA_PATH + (str(BIN),) if p not in path])    # 本机已有的 ffmpeg 优先，自己下载的排在最后


def find(name, extra=()):
    return shutil.which(name) or next((os.path.join(d, name) for d in EXTRA_PATH + tuple(extra) if os.access(os.path.join(d, name), os.X_OK)), None)


def promote(source, target):
    """把装好并检查过的文件挪进正式目录；中途出错就把原来的文件全部放回去。"""
    source, target = Path(source), Path(target)
    target.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix='.rollback-', dir=target.parent))
    moved, published = [], []
    try:
        for item in sorted(source.iterdir()):
            dest = target / item.name
            if dest.exists():
                os.replace(dest, backup / item.name)
                moved.append(item.name)
            os.replace(item, dest)
            published.append(item.name)
    except BaseException:
        for name in reversed(published):
            p = target / name
            shutil.rmtree(p) if p.is_dir() else p.unlink(missing_ok=True)
        for name in reversed(moved):
            os.replace(backup / name, target / name)
        raise
    finally:
        shutil.rmtree(backup, ignore_errors=True)


DETECT = r'''import importlib, json
out = {}
try:
    mods = [importlib.import_module(n) for n in ("numpy", "cv2")]
    out["vision"] = dict(ready=True, version=" / ".join(getattr(m, "__version__", "") for m in mods), detail="可用")
except Exception as e:
    out["vision"] = dict(ready=False, version="", detail="尚未安装" if isinstance(e, ModuleNotFoundError) else "已安装但无法使用（" + type(e).__name__ + "）")
print(json.dumps(out))'''


class Components:
    def __init__(self, root=ROOT, on_change=None, pip_runner=None, fetcher=None, detector=None):
        self.root = Path(root)
        self.site = self.root / 'site-packages'
        self.bin = self.root / 'ffmpeg' / 'bin'
        self.retry_delay = 2
        self.lock = threading.RLock()
        self.publish_lock = threading.Lock()
        self.cancel_events = {key: threading.Event() for key in GROUPS}
        self.processes = {}
        self.active = set()
        self.file_lock = None
        self.on_change = on_change or (lambda: None)
        self.pip_runner = pip_runner or self._pip
        self.fetcher = fetcher or self._fetch
        self.detector = detector or self._detect
        self.checking = False
        self.first_check = threading.Event()        # 第一次检查完成之前，“未检查”不能当成“未安装”
        self.groups = {key: dict(ready=False, version='', detail='正在检查…') for key in GROUPS}
        self.jobs = {key: dict(status='idle', group=key, message='', error='') for key in GROUPS}

    # ---------- 状态
    def _notify(self):
        self.on_change()                            # 不在持有本模块的锁时调用

    @property
    def busy(self):
        with self.lock:
            return bool(self.active)

    def _update(self, group, **values):
        with self.lock:
            self.jobs[group].update(values)
        self._notify()

    def _env(self):
        env = dict(os.environ)
        parts = [p for p in env.get('PYTHONPATH', '').split(os.pathsep) if p]
        if str(self.site) not in parts:
            env['PYTHONPATH'] = os.pathsep.join(parts + [str(self.site)])
        path = env.get('PATH', '').split(os.pathsep)
        env['PATH'] = os.pathsep.join(path + [p for p in EXTRA_PATH + (str(self.bin),) if p not in path])
        return env

    def _detect(self):
        try:
            r = subprocess.run([sys.executable, '-c', DETECT], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60, env=self._env())
            found = json.loads(r.stdout.strip().splitlines()[-1])
        except Exception:
            found = {'vision': dict(ready=False, version='', detail='检查未成功，请点击设置页左下角的刷新按钮。')}
        paths = [find(name, (str(self.bin),)) for name in ('ffmpeg', 'ffprobe')]
        ready, version = all(paths), ''
        if ready:
            try:
                for path in paths:
                    r = subprocess.run([path, '-version'], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20)
                    if r.returncode: raise RuntimeError('failed')
                    if not version:
                        first = r.stdout.splitlines()[0].split(' ')[2]
                        number = re.match(r'n?(\d+(?:\.\d+)*)', first)
                        version = number[1] if number else first[:24]
            except Exception:
                ready = False
        found['ffmpeg'] = dict(ready=ready, version=version, detail='可用' if ready else '尚未安装')
        return found

    def _apply(self, found):
        with self.lock:
            for key in GROUPS:
                if key in found: self.groups[key] = found[key]
                if self.groups[key]['ready'] and key not in self.active and self.jobs[key]['status'] in ('failed', 'canceled'):
                    self.jobs[key] = dict(status='idle', group=key, message='', error='')      # 之前装失败、后来已经有了（比如用户自己装的）：不再显示旧的出错信息

    def refresh(self):
        with self.lock:
            if self.checking or self.active:
                return
            self.checking = True
        def work():
            try:
                self._apply(self.detector())
            finally:
                with self.lock:
                    self.checking = False
                self.first_check.set()
                self._notify()
        threading.Thread(target=work, daemon=True).start()

    def _unknown(self):
        return self.checking and not self.first_check.is_set()

    def wait_checked(self, timeout=20):
        """提交任务前等第一次检查完成（通常一两秒）；不要在持有应用锁时调用。"""
        if self._unknown():
            self.first_check.wait(timeout)

    def ready_state(self, groups):
        """True / False；第一次检查完成前返回 None，界面据此暂不判断。"""
        with self.lock:
            if self._unknown():
                return None
        return not bool(self.missing(groups))

    def missing(self, groups):
        with self.lock:
            if groups and self._unknown():
                return '正在检查组件，请稍后再试。'
            busy = [GROUPS[g][0] for g in groups if g in self.active]
            if busy:
                return '正在安装：' + '、'.join(busy) + '，请待其完成后再试。'
            missing = [GROUPS[g][0] for g in groups if not self.groups[g]['ready']]
        return ('请先在“设置 → 依赖组件”中安装：' + '、'.join(missing)) if missing else ''

    def snapshot(self):
        with self.lock:
            items = []
            for key, (title, description, kind, packages) in GROUPS.items():
                can, how = True, ''
                if kind == 'download':
                    files = FFMPEG_FILES.get(platform.machine())
                    can = bool(files)
                    how = ('从 %s 下载 %s 版（约 %d MB），核对校验值后安装在本应用自己的目录中。'
                           % (FFMPEG_HOST, FFMPEG_VERSION, round(sum(x['size'] for x in files.values()) / 1048576)) if can
                           else '此机型没有可直接下载的版本，请自行安装 ffmpeg 后点击设置页左下角的刷新按钮。')
                items.append(dict(id=key, title=title, description=description, can_install=can, how=how, **self.groups[key]))
            return dict(ok=True, checking=self.checking, busy=bool(self.active), items=items,
                        python=dict(version=sys.version.split()[0], path=sys.executable), root=str(self.root),
                        jobs={key: dict(value) for key, value in self.jobs.items()})

    # ---------- 安装
    def start(self, groups):
        if not isinstance(groups, list) or not groups or any(not isinstance(g, str) or g not in GROUPS for g in groups):
            raise ValueError('未知的组件。')
        with self.lock:
            if self.checking:
                raise ValueError('正在检查组件，请稍后。')
            requested = [g for g in dict.fromkeys(groups) if g not in self.active and not self.groups[g]['ready']]
            if not requested:
                return []
            for g in requested:
                if GROUPS[g][2] == 'download' and platform.machine() not in FFMPEG_FILES:
                    raise ValueError('此机型没有可直接下载的“%s”，请自行安装 ffmpeg。' % GROUPS[g][0])
            if not self.active:                     # 一把跨进程的锁：另一个窗口在安装时不重复安装
                file_lock = None
                try:
                    import fcntl
                    self.root.mkdir(parents=True, exist_ok=True)
                    file_lock = (self.root / '.components.lock').open('a+b')
                    fcntl.flock(file_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    if file_lock: file_lock.close()
                    raise ValueError('另一个窗口正在安装组件，或组件目录不可写，请稍后重试。') from None
                self.file_lock = file_lock
                for stale in list(self.root.glob('.install-*')) + list(self.root.glob('.rollback-*')):
                    if stale.is_dir(): shutil.rmtree(stale, ignore_errors=True)     # 上次安装途中退出留下的
            for g in requested:
                self.active.add(g)
                self.cancel_events[g].clear()
                self.jobs[g] = dict(status='installing', group=g, message='准备安装…', error='')
        for g in requested:
            threading.Thread(target=self._install, args=(g,), daemon=True).start()
        self._notify()
        return requested

    def cancel(self, group=None):
        processes, canceled = [], False
        with self.lock:
            for key in ([group] if group is not None else list(self.active)):
                if key not in self.active:
                    continue
                self.cancel_events[key].set()
                self.jobs[key]['message'] = '正在取消…'
                canceled = True
                if self.processes.get(key): processes.append(self.processes[key])
        for process in processes:
            self._stop(process)
        if canceled: self._notify()
        return canceled

    @staticmethod
    def _stop(process):
        try:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)          # 连同它启动的子进程
        except (OSError, ProcessLookupError):
            try: process.terminate()
            except OSError: pass

    def _stream(self, group, command, describe, env=None):
        """运行安装命令，把它的输出翻译成一句进度说明。返回输出的最后几行，供出错时显示。"""
        if self.cancel_events[group].is_set(): raise Cancelled()
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   encoding='utf-8', errors='replace', env=env or self._env(), start_new_session=True)
        with self.lock:
            self.processes[group] = process
        tail = []
        try:
            for line in process.stdout:
                line = line.strip()
                if not line: continue
                tail = (tail + [line])[-6:]
                message = describe(line)
                if message: self._update(group, message=message)
            code = process.wait()
            if self.cancel_events[group].is_set(): raise Cancelled()
            return code, tail
        finally:
            self._stop(process)
            with self.lock:
                self.processes.pop(group, None)

    def _pip(self, group, packages, target):
        def describe(line):
            m = re.match(r'Downloading (\S+?)(?:-[0-9][^ ]*)? \(([^)]+)\)', line)
            if m: return '正在下载 %s（%s）…' % (m[1].split('-')[0], m[2])
            if line.startswith('Collecting '): return '正在查找 %s…' % re.split(r'[<>=!~;\[ ]', line.split()[1])[0]
            if line.startswith('Installing collected packages'): return '正在安装…'
            return ''
        command = [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check', '--no-input', '--no-warn-script-location',
                   '--only-binary=:all:', '--target', str(target), *packages]
        env = self._env(); env.pop('PYTHONPATH', None)          # 不让已装的组件影响 pip 自己
        code, tail = self._stream(group, command, describe, env)
        if code:
            raise RuntimeError('安装未成功：' + (tail[-1][:200] if tail else '请检查网络后重试。'))

    def _fetch(self, group, name, item, target, report):
        """下载一个文件到 target。只访问固定的下载站；中断时从已下载处续传。"""
        url = urlsplit(item['url'])
        if url.scheme != 'https' or url.hostname != FFMPEG_HOST or url.username or url.password:
            raise ValueError('不支持的下载来源。')
        have = target.stat().st_size if target.exists() else 0
        headers = {'User-Agent': 'JieziTingke/1.0 (macOS; component download)'}
        if have: headers['Range'] = 'bytes=%d-' % have
        try:
            with urllib.request.urlopen(urllib.request.Request(item['url'], headers=headers), timeout=30) as response:
                if urlsplit(response.geturl()).scheme != 'https': raise RuntimeError('下载地址被改为非加密连接，已停止。')
                if have and response.status != 206: have = 0              # 服务器不支持续传：从头下载
                total = have + int(response.headers.get('Content-Length') or 0) or item.get('size') or 0
                with open(target, 'ab' if have else 'wb') as out:
                    done, last = have, 0.0
                    while True:
                        if self.cancel_events[group].is_set(): raise Cancelled()
                        block = response.read(256 * 1024)
                        if not block: break
                        out.write(block); done += len(block)
                        if time.monotonic() - last > 0.3:
                            last = time.monotonic(); report(done, total)
                    report(done, total)
            if item.get('size') and done < item['size']:                 # 连接提前断开时 read 只是读到空，不报错：当作中断，由调用处续传
                raise RuntimeError('下载中断，请检查网络后重试。')
        except urllib.error.HTTPError as e:
            if e.code == 416: target.unlink(missing_ok=True)            # 已下载的部分与服务器对不上：下次从头来
            raise RuntimeError('下载失败（HTTP %d），请稍后重试。' % e.code) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            raise RuntimeError('下载中断，请检查网络后重试。') from None

    def _install(self, group):
        stage = None
        try:
            title, _, kind, packages = GROUPS[group]
            if kind == 'pip':
                stage = Path(tempfile.mkdtemp(prefix='.install-', dir=self.root))
                payload = stage / 'payload'
                self.pip_runner(group, packages, payload)
                if self.cancel_events[group].is_set(): raise Cancelled()
                self._update(group, message='正在检查…')
                names = ['numpy', 'cv2']
                code = 'import sys, importlib; sys.path.insert(0, sys.argv[1]); [importlib.import_module(n) for n in sys.argv[2:]]'
                r = subprocess.run([sys.executable, '-c', code, str(payload), *names], capture_output=True, text=True, timeout=120)
                if r.returncode:
                    raise RuntimeError('组件无法载入，未安装。')
                with self.publish_lock:
                    promote(payload, self.site)
                importlib.invalidate_caches()               # 组件目录是刚建的时，本进程可能已记下“这里没有东西”：清掉，不必重启就能载入
            else:
                files = FFMPEG_FILES[platform.machine()]
                stage = Path(tempfile.mkdtemp(prefix='.install-', dir=self.root))
                payload = stage / 'payload'; payload.mkdir()
                total_all = sum(files[n].get('size', 0) for n in packages) or 1
                before = 0
                for name in packages:
                    item, archive = files[name], stage / (name + '.zip')
                    def report(done, total, before=before, name=name):
                        self._update(group, message='正在下载 %s… %d%%' % (name, min(99, round((before + done) / total_all * 100))))
                    for attempt in range(3):                # 网络中断时自动重试，从已下载处续传
                        try:
                            self.fetcher(group, name, item, archive, report); break
                        except RuntimeError:
                            if attempt == 2 or self.cancel_events[group].is_set(): raise
                            self._update(group, message='下载中断，正在重试（第 %d 次，共 3 次）…' % (attempt + 2))
                            if self.cancel_events[group].wait(self.retry_delay * (attempt + 1)): raise Cancelled()
                    if self.cancel_events[group].is_set(): raise Cancelled()
                    if digest(archive) != item['sha256']:
                        raise RuntimeError('下载的文件校验不通过，未安装。请重试。')
                    with zipfile.ZipFile(archive) as z:      # 压缩包里只应有一个同名的可执行文件
                        members = [m for m in z.infolist() if not m.is_dir()]
                        if [m.filename for m in members] != [name] or members[0].file_size > 400 * 1024 * 1024:
                            raise RuntimeError('下载的文件内容不符合预期，未安装。')
                        with z.open(members[0]) as src, open(payload / name, 'wb') as dst:
                            shutil.copyfileobj(src, dst)
                    os.chmod(payload / name, 0o755)
                    before += item.get('size', 0)
                self._update(group, message='正在检查…')
                for name in packages:
                    r = subprocess.run([str(payload / name), '-version'], capture_output=True, text=True, timeout=60)
                    if r.returncode or FFMPEG_VERSION not in r.stdout.splitlines()[0]:
                        raise RuntimeError('下载的程序无法在本机运行，未安装。')
                with self.publish_lock:
                    promote(payload, self.bin)
            found = self.detector()
            self._apply(found)
            if not found.get(group, {}).get('ready'):
                raise RuntimeError('已安装但检查未通过，请重新打开本程序后再检查。')
            self._update(group, status='done', message='安装完成。', error='')
        except Cancelled:
            self._update(group, status='canceled', message='已取消。', error='')
        except Exception as error:
            self._update(group, status='failed', message='未完成安装', error=str(error)[:300])
        finally:
            if stage: shutil.rmtree(stage, ignore_errors=True)
            with self.lock:
                self.active.discard(group)
                if not self.active and self.file_lock:
                    self.file_lock.close()
                    self.file_lock = None
            self._notify()
