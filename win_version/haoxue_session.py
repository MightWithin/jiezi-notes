"""芥子听课自己的好学会话。凭据不依赖好学容器，也不写入设置或任务日志。"""
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import app_paths
import pku_teaching as teaching

IDENTITY = hashlib.sha256(str(Path(__file__).resolve().parent).encode()).hexdigest()[:16]
SESSION_DIR = Path(os.environ.get('NOTES_HAOXUE_SESSION_DIR') or app_paths.session_dir('好学', IDENTITY))
SESSION_FILE = SESSION_DIR / 'session.json'
LOCK = threading.RLock()
API_ROOT = 'https://yjapise.pku.edu.cn/courseapi/v3/course/'


class LoginError(RuntimeError):
    pass


def normalized_tokens(value):
    if not isinstance(value, dict):
        raise LoginError('未收到好学登录信息，请重新登录。')
    result = {}
    for name in ('_token', '_cookieToken'):
        token = value.get(name)
        if not isinstance(token, str) or not token or len(token) > 32768 or re.search(r'[\x00-\x20\x7f;]', token):
            raise LoginError('好学登录信息不完整或已失效，请重新登录。')
        result[name] = token
    return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise LoginError('好学登录验证发生了重定向，请重新登录。')


def verify_tokens(value):
    tokens = normalized_tokens(value)
    root = API_ROOT
    if os.environ.get('NOTES_HAOXUE_AUTH_TEST') == '1':
        from urllib.parse import urlsplit
        candidate = os.environ.get('NOTES_REPLAY_API', root)
        parts = urlsplit(candidate)
        if parts.scheme == 'http' and parts.hostname in ('127.0.0.1', 'localhost'):
            root = candidate
    request = urllib.request.Request(root + 'get-use-member?page=1&pageSize=1', headers={
        'token': tokens['_token'], 'Accept': 'application/json', 'User-Agent': 'PKUniversity/1.0.3'})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
            payload = response.read(1024 * 1024 + 1)
        if len(payload) > 1024 * 1024:
            raise LoginError('好学登录验证返回的内容过大，请稍后重试。')
        result = json.loads(payload)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise LoginError('好学登录已失效，请重新登录。') from None
        raise LoginError('好学登录验证失败（HTTP %d），请稍后重试。' % error.code) from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise LoginError('无法连接好学课程服务，请检查网络后重试。') from None
    except (ValueError, UnicodeError):
        raise LoginError('好学登录验证返回了无法识别的内容，请重试。') from None
    if not isinstance(result, dict) or result.get('success') is not True or not isinstance(result.get('data'), dict) or not isinstance(result['data'].get('lists'), list):
        raise LoginError('好学未接受此次登录，请重新认证。')
    return tokens


def save_session(tokens):
    tokens = normalized_tokens(tokens)
    with LOCK:
        teaching.private_json(SESSION_FILE, dict(tokens=tokens, updated=time.time()))


def load_tokens():
    try:
        with LOCK:
            data = json.loads(SESSION_FILE.read_text(encoding='utf-8'))
        return normalized_tokens(data.get('tokens'))
    except (OSError, ValueError, AttributeError, LoginError):
        raise LoginError('请登录好学后查看课程。') from None


def session_status():
    try:
        with LOCK:
            data = json.loads(SESSION_FILE.read_text(encoding='utf-8'))
        normalized_tokens(data.get('tokens'))
        return dict(ok=True, logged_in=True, updated=data.get('updated', 0))
    except (OSError, ValueError, AttributeError, LoginError):
        return dict(ok=True, logged_in=False, updated=0)


def clear_session():
    with LOCK:
        SESSION_FILE.unlink(missing_ok=True)
