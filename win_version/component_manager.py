"""User-triggered, verified component downloads for the Windows thin distribution."""
import hashlib
import importlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
from zipfile import ZipFile

TOOL = Path(__file__).resolve().parent
ROOT = Path(os.environ.get('NOTES_COMPONENT_ROOT') or Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local') / 'ZhimaTingke/components/py313-x64')
GROUPS = {
    'security': ('安全连接', '用于教学网、语音转录的 HTTPS 证书验证。', ('certifi', 'truststore')),
    'ffmpeg': ('视频处理', '下载回放、读取视频、提取音频和生成预览时需要。', ('ffmpeg',)),
    'vision': ('板书与幻灯片识别', '在本机识别和截取板书、幻灯片；仅做下载或转写时可暂不安装。', ('numpy', 'opencv-python')),
}


class Cancelled(Exception):
    pass


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def extract_zip(archive, target):
    """Never extract traversal paths, symlinks, or excessive expanded content."""
    target = Path(target)
    with ZipFile(archive) as z:
        members = z.infolist()
        if sum(x.file_size for x in members) > 2 * 1024 ** 3:
            raise ValueError('组件解压大小异常，请重新下载。')
        for item in members:
            path = PurePosixPath(item.filename)
            if (path.is_absolute() or '..' in path.parts or '\\' in item.filename
                    or any(':' in x for x in path.parts) or (item.external_attr >> 16) & 0o170000 == 0o120000):
                raise ValueError('组件压缩包包含不支持的路径。')
        z.extractall(target)


def promote(source, target):
    """Publish a validated group; restore all prior files if any replacement fails."""
    source, target = Path(source), Path(target)
    target.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix='.rollback-', dir=target.parent))
    moved, published = [], []
    try:
        for item in list(source.iterdir()):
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


class Components:
    def __init__(self, root=ROOT, on_change=None, downloader=None, detector=None):
        self.root = Path(root)
        self.manifest = json.loads((TOOL / 'components-manifest.json').read_text(encoding='utf-8'))['packages']
        self.lock = threading.RLock()
        self.cancel_events = {key: threading.Event() for key in GROUPS}
        self.publish_lock = threading.Lock()
        self.active = set()
        self.file_lock = None
        self.on_change = on_change or (lambda: None)
        self.downloader = downloader or self._download
        self.detector = detector or self._detect
        self.processes = {}
        self.checked = threading.Event()
        self.checked.set()
        self.checking = False
        self.groups = {key: dict(ready=False, version='', detail='正在检查…') for key in GROUPS}
        self.jobs = {key: dict(status='idle', group=key, progress=0, message='', error='') for key in GROUPS}

    def _notify(self):
        # Never acquire the application lock while holding the component lock.
        self.on_change()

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
        env['NOTES_TOOL_DIR'] = str(TOOL)
        env['NOTES_COMPONENT_ROOT'] = str(self.root)
        env['PATH'] = os.pathsep.join([str(self.root / 'ffmpeg/bin'), env.get('PATH', '')])
        return env

    def _python(self):
        path = self.root / 'python/python.exe'
        return str(path) if path.is_file() else sys.executable

    def _managed_runtime(self):
        current = Path(sys.executable).resolve()
        managed = (self.root / 'python').resolve()
        return (sys.version_info[:2] == (3, 13)
                and current.parent == managed
                and current.name.lower() in ('python.exe', 'pythonw.exe'))

    def _run(self, args, **kwargs):
        return subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=40, env=self._env(), **kwargs)

    def _detect(self):
        code = '''import importlib,json,ssl
out={}
for key,names in {'vision':['numpy','cv2'],'security':['certifi','truststore']}.items():
 try:
  mods=[importlib.import_module(n) for n in names]
  if key=='security':
   import component_tls
   if not component_tls.enable(): raise RuntimeError('not active')
   c=ssl._create_default_https_context()
   if not c.check_hostname or c.verify_mode!=ssl.CERT_REQUIRED: raise RuntimeError('verification disabled')
  out[key]={'ready':True,'version':' / '.join(getattr(m,'__version__','') for m in mods),'detail':'可用'}
 except Exception as e:
  out[key]={'ready':False,'version':'','detail':'未安装或不可用（'+type(e).__name__+'）'}
print(json.dumps(out))'''
        try:
            result = self._run([self._python(), '-X', 'utf8', '-c', code])
            found = json.loads(result.stdout.strip().splitlines()[-1])
        except Exception:
            found = {key: dict(ready=False, version='', detail='组件检测失败，请重新检查。') for key in ('vision', 'security')}
        paths = [shutil.which(name, path=self._env()['PATH']) for name in ('ffmpeg', 'ffprobe')]
        ready, version = all(paths), ''
        if ready:
            try:
                for path in paths:
                    r = self._run([path, '-version'])
                    if r.returncode: raise RuntimeError('failed executable')
                    if not version: version = r.stdout.splitlines()[0].split(' ')[2]
            except Exception:
                ready = False
        found['ffmpeg'] = dict(ready=ready, version=version, detail='可用' if ready else '未找到可用的视频处理工具')
        return found

    def refresh(self):
        with self.lock:
            if self.checking or self.busy:
                return
            self.checked.clear()
            self.checking = True
        def work():
            try:
                found = self.detector()
                with self.lock:
                    self.groups.update(found)
            finally:
                with self.lock:
                    self.checking = False
                    self.checked.set()
                self._notify()
        threading.Thread(target=work, daemon=True).start()

    def wait_checked(self):
        return self.checked.wait(timeout=30)

    def ready_state(self, groups):
        with self.lock:
            if self.checking: return None
            return all(self.groups[g]['ready'] for g in groups)

    def snapshot(self):
        with self.lock:
            items = []
            for key, (title, description, packages) in GROUPS.items():
                items.append(dict(id=key, title=title, description=description,
                    size=sum(self.manifest[p].get('size', 0) for p in packages), **self.groups[key]))
            return dict(ok=True, supported=os.name == 'nt', checking=self.checking, busy=self.busy,
                python=dict(ready=True, version=sys.version.split()[0], bundled=self._managed_runtime()), root=str(self.root), items=items,
                jobs={key: dict(value) for key, value in self.jobs.items()})

    def missing(self, groups):
        with self.lock:
            if self.busy:
                return '正在安装组件，请完成后再开始任务。'
            missing = [GROUPS[g][0] for g in groups if not self.groups[g]['ready']]
        return ('请到“设置 → 依赖组件”下载并安装：' + '、'.join(missing)) if missing else ''

    def _check_runtime(self):
        if os.name != 'nt':
            raise ValueError('此下载器仅用于 Windows 64 位版本。')
        if not self._managed_runtime():
            raise ValueError('请通过新版“芥子听课.bat”启动，使用随包附带的运行环境。')

    def start(self, group):
        return self._start([group], strict=True)

    def start_many(self, groups):
        return self._start(groups, strict=False)

    def _start(self, groups, strict):
        if (not isinstance(groups, list) or not 1 <= len(groups) <= len(GROUPS)
                or any(not isinstance(g, str) or g not in GROUPS for g in groups)):
            raise ValueError('未知的组件。')
        self._check_runtime()
        with self.lock:
            if self.checking:
                raise ValueError('正在检查组件，请稍后。')
            requested = list(dict.fromkeys(groups))
            if strict and requested[0] in self.active:
                raise ValueError('该组件正在安装。')
            if strict and self.groups[requested[0]]['ready']:
                raise ValueError('该组件已可用，无需重复下载。')
            requested = [g for g in requested if g not in self.active and not self.groups[g]['ready']]
            if not requested:
                return []
            # One lease covers this manager's parallel workers. Other application
            # processes and the runtime bootstrap cannot modify the same tree.
            if not self.active:
                file_lock = None
                try:
                    self.root.mkdir(parents=True, exist_ok=True)
                    import fcntl
                    file_lock = (self.root / '.components.lock').open('a+b')
                    fcntl.flock(file_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    if file_lock: file_lock.close()
                    raise ValueError('另一个窗口正在安装组件，或组件目录不可写，请稍后重试。') from None
                self.file_lock = file_lock
            for group in requested:
                self.active.add(group)
                self.cancel_events[group].clear()
                self.jobs[group] = dict(status='downloading', group=group, progress=0, message='准备下载…', error='')
        for group in requested:
            threading.Thread(target=self._install, args=(group,), daemon=True).start()
        self._notify()
        return requested

    def cancel(self, group=None):
        processes = []
        canceled = False
        with self.lock:
            for key in ([group] if group is not None else list(self.active)):
                if key not in self.active or self.jobs[key]['status'] != 'downloading':
                    continue
                self.cancel_events[key].set()
                self.jobs[key]['message'] = '正在取消…'
                canceled = True
                if self.processes.get(key): processes.append(self.processes[key])
        for process in processes:
            try:
                if process.poll() is None: process.terminate()
            except OSError:
                pass
        if canceled: self._notify()
        return canceled

    def _finish(self, group):
        with self.lock:
            self.active.discard(group)
            if not self.active and self.file_lock:
                self.file_lock.close()
                self.file_lock = None
        self._notify()

    def _download(self, item, target, progress, *, group):
        url = urlsplit(item['url'])
        if url.scheme != 'https' or url.hostname not in ('www.python.org', 'files.pythonhosted.org', 'www.gyan.dev') or url.username or url.password:
            raise ValueError('不支持的组件下载来源。')
        if self.cancel_events[group].is_set(): raise Cancelled()
        env = self._env()
        env.update(ZHIMA_DOWNLOAD_URL=item['url'], ZHIMA_DOWNLOAD_TARGET=str(target))
        proc = subprocess.Popen(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', str(TOOL / 'download-component.ps1')],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
        with self.lock:
            self.processes[group] = proc
        try:
            if self.cancel_events[group].is_set(): raise Cancelled()
            for line in proc.stdout:
                if self.cancel_events[group].is_set():
                    proc.terminate()
                    raise Cancelled()
                if line.startswith('@download '):
                    value = json.loads(line[len('@download '):])
                    progress(min(1, value['bytes'] / max(1, value['total'])) if value['total'] > 0 else 0)
            if proc.wait() != 0:
                if self.cancel_events[group].is_set(): raise Cancelled()
                raise RuntimeError('下载失败，请检查网络或稍后重试。')
        finally:
            if proc.poll() is None: proc.terminate()
            proc.wait(timeout=10)
            with self.lock:
                self.processes.pop(group, None)

    def _install(self, group):
        stage = None
        try:
            stage = Path(tempfile.mkdtemp(prefix='.install-', dir=self.root))
            packages = GROUPS[group][2]
            payload = stage / 'payload'
            payload.mkdir()
            for index, name in enumerate(packages):
                item = self.manifest[name]
                archive = stage / item['filename']
                def progress(value, index=index):
                    self._update(group, progress=(index + value) / len(packages) * .8,
                        message='正在下载%s…' % GROUPS[group][0])
                self.downloader(item, archive, progress, group=group)
                if self.cancel_events[group].is_set(): raise Cancelled()
                if digest(archive) != item['sha256']:
                    raise RuntimeError('组件文件校验不通过，未安装。请重新下载。')
                self._update(group, message='正在校验并解压…')
                extract_zip(archive, payload)
            if self.cancel_events[group].is_set(): raise Cancelled()
            self._update(group, status='installing', progress=.85, message='正在安装并检查…')
            with self.publish_lock:
                if group == 'ffmpeg':
                    bins = list(payload.glob('*/bin/ffmpeg.exe'))
                    if len(bins) != 1 or not bins[0].with_name('ffprobe.exe').is_file():
                        raise RuntimeError('视频组件内容不完整。')
                    src = bins[0].parent.parent
                    for exe in ('ffmpeg.exe', 'ffprobe.exe'):
                        r = self._run([str(src / 'bin' / exe), '-version'])
                        if r.returncode: raise RuntimeError('视频组件无法运行，请检查 Windows 版本。')
                    promote(src, self.root / 'ffmpeg')
                else:
                    # Validate in a fresh process against staged packages before publishing.
                    names = {'vision': ['numpy', 'cv2'], 'security': ['certifi', 'truststore']}[group]
                    code = 'import sys,importlib;sys.path.insert(0,sys.argv[1]);[importlib.import_module(n) for n in sys.argv[2:]]'
                    r = self._run([self._python(), '-X', 'utf8', '-c', code, str(payload), *names])
                    if r.returncode:
                        raise RuntimeError('组件无法载入，未安装。请确认是 64 位 Windows；N/KN 版本还需系统媒体功能包。')
                    promote(payload, self.root / 'python/Lib/site-packages')
                importlib.invalidate_caches()
                if group == 'security':
                    import component_tls
                    component_tls.enable()
                found = self.detector()
                with self.lock:
                    self.groups[group] = found[group]
                if not found[group]['ready']:
                    raise RuntimeError('组件已保存但检查未通过，请重开程序后重新检查。')
            self._update(group, status='done', progress=1, message='安装完成，可以使用。', error='')
        except Cancelled:
            self._update(group, status='canceled', message='已取消，可重新下载。', error='')
        except Exception as error:
            self._update(group, status='failed', message='未完成安装', error=str(error))
        finally:
            if stage: shutil.rmtree(stage, ignore_errors=True)
            self._finish(group)
