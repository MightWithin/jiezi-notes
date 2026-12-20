"""教学网课程、课堂实录与应用自身的登录会话。仅使用 Python 标准库。"""
import base64
import hashlib
import http.cookiejar
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

import app_paths

TOOL = Path(__file__).resolve().parent
IDENTITY = hashlib.sha256(str(TOOL).encode()).hexdigest()[:16]
if os.name == 'nt':
    # Windows：放在本人的 AppData\Local 下（只有本人能访问）；用英文目录名，避免 ffmpeg 读本地播放清单时遇到编码问题。
    _LOCAL = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
    _SESSION = app_paths.app_path(_LOCAL, 'teaching', IDENTITY, windows=True)
    _CACHE = app_paths.app_path(_LOCAL, 'cache', IDENTITY, windows=True)
else:
    _SESSION = app_paths.session_dir('教学网', IDENTITY)
    _CACHE = app_paths.app_path(Path.home() / 'Library/Caches', '教学网', IDENTITY)
SESSION_DIR = Path(os.environ.get('NOTES_TEACHING_SESSION_DIR') or _SESSION)
SESSION_FILE = SESSION_DIR / 'session.json'
NEW_CACHE = Path(os.environ.get('NOTES_REPLAY_CACHE') or _CACHE)
COURSE_ROOT = 'https://course.pku.edu.cn'
MEDIA_API = 'https://yjapise.pku.edu.cn'
LOGIN_URL = COURSE_ROOT + '/webapps/bb-sso-BBLEARN/login.html'
PORTAL_PATH = '/webapps/portal/execute/tabs/tabAction?tab_tab_group_id=_1_1'
VIDEO_PATH = '/webapps/bb-streammedia-hqy-BBLEARN/videoList.action'
USER_AGENT = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.6 Safari/605.1.15'
SESSION_LOCK = threading.RLock()


class ReplayError(RuntimeError):
    pass


class LoginAccessError(ReplayError):
    pass


def log(text):
    print(time.strftime('[%H:%M:%S] ') + text, flush=True)


def allowed_url(url):
    p = urlsplit(url)
    if p.username or p.password:
        return False
    if p.scheme == 'https' and p.port in (None, 443):
        return p.hostname == 'pku.edu.cn' or bool(p.hostname and p.hostname.endswith('.pku.edu.cn'))
    # 模拟服务只在显式测试模式下允许；生产代码不会向本机以外的 HTTP 地址发凭据。
    return (os.environ.get('NOTES_TEACHING_TEST') == '1' and p.scheme == 'http'
            and p.hostname in ('127.0.0.1', 'localhost'))


def wire_url(url):
    """浏览器会编码中文 URL，urllib 需要显式完成同一编码；保留已有百分号编码和签名。"""
    parts = urlsplit(url)
    if parts.username or parts.password:
        raise ReplayError('回放地址格式不正确。')
    scheme, netloc = parts.scheme, parts.netloc
    if scheme == 'http' and parts.hostname and (parts.hostname == 'pku.edu.cn' or parts.hostname.endswith('.pku.edu.cn')):
        if parts.port in (None, 80):
            scheme = 'https'
            netloc = parts.hostname
    return urlunsplit((scheme, netloc, quote(parts.path, safe="/%:@!$&'()*+,;=-._~"),
                       quote(parts.query, safe="=&?/:;+,%@!$'()*-._~"), ''))


def clean_name(value):
    value = re.sub(r'[/\\:*?"<>|\x00-\x1f\x7f]', '_', str(value)).strip(' ._')
    while len(value.encode('utf-8')) > 170:
        value = value[:-1]
    return value or '未命名'


def course_label(course):
    # 教学网不提供教师姓名：空的一项不参与拼接，避免出现“课程 ·  · 学期”。
    return ' · '.join(x for x in (str(course.get(k) or '').strip() for k in
                                  ('course_name', 'course_teacher', 'course_term')) if x)


def lesson_label(lesson):
    return str(lesson.get('sub_title') or lesson.get('id') or '课堂实录')


def lesson_ended(lesson):
    return bool(lesson.get('available', True))


def private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        if hasattr(os, 'fchmod'):          # Windows 没有 fchmod；那里靠 AppData 目录本身的访问权限
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(value, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def normalized_cookies(rows):
    if not isinstance(rows, list) or len(rows) > 200:
        raise ReplayError('登录会话格式不正确。')
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        domain = str(row.get('domain') or '').lower()
        host = domain.lstrip('.')
        if host != 'pku.edu.cn' and not host.endswith('.pku.edu.cn'):
            if not (os.environ.get('NOTES_TEACHING_TEST') == '1' and host in ('127.0.0.1', 'localhost')):
                continue
        name, value = str(row.get('name') or ''), str(row.get('value') or '')
        if not name or re.search(r'[\s;=\x00-\x1f\x7f]', name) or re.search(r'[\r\n\x00]', value) or len(value) > 32768:
            continue
        path = str(row.get('path') or '/')
        if not path.startswith('/') or re.search(r'[\r\n\x00]', path):
            continue
        expires = row.get('expires')
        try:
            expires = int(expires) if expires is not None else None
        except (ValueError, TypeError, OverflowError):
            continue
        if expires is not None and expires <= time.time():
            continue
        result.append(dict(name=name, value=value, domain=domain, path=path,
                           secure=bool(row.get('secure', True)), expires=expires))
    return result


def save_session(rows):
    cookies = normalized_cookies(rows)
    if not cookies:
        raise LoginAccessError('尚未获取教学网会话，请在登录窗口完成统一认证。')
    with SESSION_LOCK:
        private_json(SESSION_FILE, dict(cookies=cookies, updated=time.time()))


def session_status():
    try:
        with SESSION_LOCK:
            data = json.loads(SESSION_FILE.read_text(encoding='utf-8'))
        cookies = normalized_cookies(data.get('cookies'))
        return dict(ok=True, logged_in=bool(cookies), updated=data.get('updated', 0))
    except (OSError, ValueError, ReplayError):
        return dict(ok=True, logged_in=False, updated=0)


def clear_session():
    with SESSION_LOCK:
        SESSION_FILE.unlink(missing_ok=True)


class Page(HTMLParser):
    """仅解析页面给出的链接和表格，不猜测课程或回放地址。"""
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.links, self.rows, self.frames = [], [], []
        self._a = self._row = self._cell = None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        # HTMLParser 会把属性中的 &timestamp 当成无分号实体 &times；浏览器不会。
        # 从原始标签恢复 URL 属性，只解码完整实体，避免破坏官方签名参数。
        raw = self.get_starttag_text() or ''
        pattern = r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))"""
        for match in re.finditer(pattern, raw):
            key = match[1].lower()
            if key in ('href', 'src'):
                value = next((v for v in match.groups()[1:] if v is not None), '')
                attrs[key] = re.sub(r'&(?:#[0-9]+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);',
                                    lambda m: unescape(m[0]), value)
        if tag == 'a' and attrs.get('href'):
            self._a = dict(href=attrs['href'], text='')
        elif tag == 'iframe' and attrs.get('src'):
            self.frames.append(attrs['src'])
        elif tag == 'tr':
            self._row = dict(cells=[], links=[])
        elif tag in ('td', 'th') and self._row is not None:
            self._cell = ''

    def handle_data(self, data):
        if self._a is not None:
            self._a['text'] += data
        if self._cell is not None:
            self._cell += data

    def handle_endtag(self, tag):
        if tag == 'a' and self._a is not None:
            self._a['text'] = re.sub(r'\s+', ' ', self._a['text']).strip()
            self.links.append(self._a)
            if self._row is not None:
                self._row['links'].append(self._a)
            self._a = None
        elif tag in ('td', 'th') and self._cell is not None:
            self._row['cells'].append(re.sub(r'\s+', ' ', self._cell).strip())
            self._cell = None
        elif tag == 'tr' and self._row is not None:
            self.rows.append(self._row)
            self._row = self._cell = None


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = wire_url(newurl)
        if not allowed_url(newurl):
            raise ReplayError('教学网跳转到了不受支持的站点，已停止请求。')
        follow = super().redirect_request(req, fp, code, msg, headers, newurl)
        if follow and urlsplit(req.full_url).hostname != urlsplit(newurl).hostname:
            follow.remove_header('Authorization')
        return follow


class CourseAPI:
    def __init__(self, session_file=None, cookies=None):
        self.session_file = Path(session_file) if session_file else SESSION_FILE
        try:
            data = {'cookies': cookies} if cookies is not None else json.loads(self.session_file.read_text(encoding='utf-8'))
            rows = normalized_cookies(data.get('cookies'))
        except (OSError, ValueError, ReplayError):
            rows = []
        if not rows:
            raise LoginAccessError('请登录北大教学网后读取课程。')
        self.jar = http.cookiejar.CookieJar()
        for c in rows:
            self.jar.set_cookie(http.cookiejar.Cookie(0, c['name'], c['value'], None, False,
                c['domain'], c['domain'].startswith('.'), c['domain'].startswith('.'),
                c['path'], True, c['secure'], c['expires'], c['expires'] is None,
                None, None, {}, False))
        self.opener = urllib.request.build_opener(SafeRedirect(), urllib.request.HTTPCookieProcessor(self.jar))
        self.lock = threading.RLock()
        self.course_root = os.environ.get('NOTES_TEACHING_COURSE_ROOT', COURSE_ROOT) if os.environ.get('NOTES_TEACHING_TEST') == '1' else COURSE_ROOT
        self.media_root = os.environ.get('NOTES_TEACHING_MEDIA_ROOT', MEDIA_API) if os.environ.get('NOTES_TEACHING_TEST') == '1' else MEDIA_API

    def bearer(self):
        for cookie in self.jar:
            if cookie.name == '_token' and not cookie.is_expired():
                match = re.search(r'eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', unquote(cookie.value))
                if match:
                    return match[0]
        return ''

    def open(self, url, headers=None, authorized=False):
        url = wire_url(url)
        if not allowed_url(url):
            raise ReplayError('回放地址不属于受支持的北大服务。')
        h = {'User-Agent': USER_AGENT, 'Referer': 'https://onlineroomse.pku.edu.cn/', **(headers or {})}
        if authorized and self.bearer():
            h['Authorization'] = 'Bearer ' + self.bearer()
        try:
            # CookieJar 的作用域决定哪些 Cookie 可发给该地址；不拼接跨域 Cookie 头。
            # 这里不加锁：CookieJar 自身带锁；若在等待服务器响应期间持锁，几个分片的请求会排成一队，并行下载形同虚设。
            return self.opener.open(urllib.request.Request(url, headers=h), timeout=25)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                e.close()
                raise LoginAccessError('教学网或媒资登录已失效，请重新登录教学网。') from None
            raise

    def text(self, url, authorized=False):
        try:
            with self.open(url, authorized=authorized) as response:
                data = response.read(8 * 1024 * 1024 + 1)
                final_url = response.geturl()
            if len(data) > 8 * 1024 * 1024:
                raise ReplayError('课程服务返回的数据过大。')
            return data.decode('utf-8-sig'), final_url
        except LoginAccessError:
            raise
        except (urllib.error.URLError, OSError, UnicodeError):
            raise ReplayError('无法连接教学网，请检查网络后重试。') from None

    @staticmethod
    def require_page(text, final_url):
        if ('iaaa.pku.edu.cn' in urlsplit(final_url).netloc or '/webapps/login/' in final_url
                or re.search(r'<title[^>]*>[^<]*(?:统一身份认证|Unified Authentication|登录)', text, re.I)):
            raise LoginAccessError('教学网登录已失效，请重新登录。')

    def courses(self):
        text, final = self.text(self.course_root + PORTAL_PATH)
        self.require_page(text, final)
        result, seen = [], set()
        for link in Page(text).links:
            href = urljoin(final, link['href'])
            if urlsplit(href).hostname != urlsplit(self.course_root).hostname:
                continue
            query = parse_qs(urlsplit(href).query)
            cid = (query.get('course_id') or [''])[0]
            if not cid:
                match = re.search(r'PkId\{key=(_\d+_\d+)', unquote(href))
                cid = match[1] if match else ''
            if not re.fullmatch(r'_\d+_\d+', cid) or cid in seen:
                continue
            title = re.sub(r'^[^:：]*[:：]\s*', '', link['text']) if ':' in link['text'] or '：' in link['text'] else link['text']
            match = re.search(r'[（(]((?:\d{2}|\d{4})-(?:\d{2}|\d{4})学年第\d学期[^）)]*)[）)]\s*$', title)
            term = match[1] if match else ''
            name = title[:match.start()].strip() if match else title
            seen.add(cid)
            result.append(dict(course_id=cid, course_name=name or title, course_term=term, course_teacher=''))
        if not result and not any(x in text for x in ('当前学期课程', '历史课程', '我的课程', 'My Courses', '没有课程', 'not enrolled')):
            raise ReplayError('未识别到教学网课程区域，请确认已进入“我的主页”。')
        return result

    @staticmethod
    def token_ids(token):
        try:
            part = token.split('.')[1]
            obj = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
            cid, sid = str(obj['hqyCourseId']), str(obj['hqySubId'])
            if cid.isdigit() and sid.isdigit():
                return cid, sid
        except (ValueError, KeyError, IndexError, TypeError):
            pass
        raise ReplayError('回放入口格式发生变化，请更新程序。')

    def lesson_entries(self, course):
        cid = str(course.get('course_id') or '')
        if not re.fullmatch(r'_\d+_\d+', cid):
            raise ReplayError('课程编号不正确，请重新读取课程。')
        text, final = self.text(self.course_root + VIDEO_PATH + '?' + urlencode({'course_id': cid, 'mode': 'view'}))
        self.require_page(text, final)
        page = Page(text)
        result, seen = [], set()
        for row in page.rows:
            for link in row['links']:
                url = urljoin(final, link['href'])
                if not urlsplit(url).path.endswith('/playVideo.action'):
                    continue
                token = (parse_qs(urlsplit(url).query).get('token') or [''])[0]
                media_cid, sid = self.token_ids(token)
                if sid in seen:
                    continue
                seen.add(sid)
                cells = row['cells']
                title = cells[0] if cells else '课次 ' + sid
                result.append((dict(id=sid, media_course_id=media_cid, sub_title=title,
                                    date=cells[1] if len(cells) > 1 else '', available=True), url))
        if not result and '课堂实录' not in text and 'videoList' not in text:
            raise ReplayError('未识别到课堂实录列表，请确认该课程已开通回放。')
        return sorted(result, key=lambda x: (x[0]['date'], x[0]['sub_title'], x[0]['id']))

    def lessons(self, course):
        return [lesson for lesson, _ in self.lesson_entries(course)]

    def replay(self, course, lesson):
        # 每次下载重新读取签名入口，队列和缓存均不保存易失效的 token。
        entry = next(((item, url) for item, url in self.lesson_entries(course)
                      if item['id'] == str(lesson.get('id'))), None)
        if not entry:
            raise ReplayError('该课次已不在课堂实录列表中，请重新读取。')
        item, url = entry
        text, final = self.text(url)
        self.require_page(text, final)
        frames = [urljoin(final, f) for f in Page(text).frames
                  if 'yjapise.pku.edu.cn/casapi/' in f or 'onlineroomse.pku.edu.cn/player' in f
                  or (os.environ.get('NOTES_TEACHING_TEST') == '1' and '/casapi/' in f)]
        if not frames:
            raise ReplayError('未找到课堂实录播放器入口。')
        text, player_url = self.text(frames[0])
        if '签名失效' in text:
            raise LoginAccessError('媒资登录签名已失效，请重新登录教学网。')
        params = parse_qs(urlsplit(player_url).query)
        # 某些版本由 HTML 跳转，仍只接受页面明确给出的官方地址。
        if not params.get('auth_data'):
            targets = Page(text).frames
            targets += re.findall(r'(?:location(?:\.href)?\s*=|location\.replace\()\s*[\"\x27]([^\"\x27]+)', text)
            for target in targets:
                candidate = urljoin(player_url, target)
                if allowed_url(candidate) and '/player' == urlsplit(candidate).path:
                    _, player_url = self.text(candidate)
                    params = parse_qs(urlsplit(player_url).query)
                    if params.get('auth_data'):
                        break
        query = {'all': 1, 'course_id': item['media_course_id'], 'sub_id': item['id'], 'with_sub_data': 1}
        for name in ('app_id', 'auth_data'):
            if params.get(name):
                query[name] = params[name][0]
        text, _ = self.text(self.media_root + '/courseapi/v2/schedule/get-sub-info-by-auth-data?' + urlencode(query), authorized=True)
        try:
            data = json.loads(text)
            if data.get('code') not in (0, '0') or not isinstance(data.get('list'), list) or not data['list']:
                raise LoginAccessError('尚未获得该课次的播放权限，请在教学网确认可正常观看。')
            return data['list'][0]
        except (ValueError, TypeError, KeyError):
            raise ReplayError('媒资服务未返回有效的回放信息。') from None


def media_options(replay):
    try:
        content = replay.get('sub_content') or {}
        content = json.loads(content) if isinstance(content, str) else content
        rows = (content.get('save_playback') or {}).get('contents') or []
        rows = [rows] if isinstance(rows, (str, dict)) else rows
        result = []
        for row in rows:
            url = row if isinstance(row, str) else row.get('preview')
            if url and allowed_url(url):
                resolution = re.findall(r'\d+', str(row.get('resolution') or '')) if isinstance(row, dict) else []
                result.append(dict(url=url, size=None, tag='课堂实录', quality=int(resolution[0]) if resolution else 0))
        return result
    except (ValueError, AttributeError, TypeError):
        raise ReplayError('回放信息格式发生变化。') from None
