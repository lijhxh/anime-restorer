"""HTTP with TLS verification, bounded retries and strictly scoped cookies."""
from __future__ import annotations
import json
import time
import os
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit, urljoin
import requests

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/154.0.0.0 Safari/537.36'

class DownloadError(RuntimeError):
    pass

def process_alive(pid):
    if pid<=0:
        return False
    if os.name=='nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE,wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x100000,False,pid)  # SYNCHRONIZE; never send a signal.
        if not handle:
            return ctypes.get_last_error()==5  # Access denied: conservatively treat as active.
        try:
            return kernel.WaitForSingleObject(handle,0)!=0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid,0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

def acquire_lock(path):
    path = Path(path)
    try:
        handle = path.open('x')
    except FileExistsError:
        try:
            content = path.read_text(encoding='utf-8')
            pid = int(content)
        except (OSError,ValueError):
            raise DownloadError('锁文件无法确认归属；确认没有任务运行后移除 '+path.name) from None
        if process_alive(pid):
            raise DownloadError('已有下载任务正在运行：'+path.name)
        if path.read_text(encoding='utf-8')!=content:
            raise DownloadError('锁文件已被其他任务更新，请稍后重试')
        path.unlink()
        try:
            handle = path.open('x')
        except FileExistsError:
            raise DownloadError('另一下载任务已启动，请稍后重试') from None
        print('[恢复] 已确认原进程退出，清理残留锁：'+path.name,flush=True)
    handle.write(str(os.getpid()))
    handle.close()

def http_url(url: str) -> str:
    p = urlsplit(url)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise DownloadError('只接受不含用户名密码的 HTTP(S) 地址')
    if any(c in url for c in '\r\n'):
        raise DownloadError('地址包含非法换行')
    return url

def public_url(url: str) -> str:
    p = urlsplit(url)
    return f'{p.scheme}://{p.netloc}{p.path}'  # signed query strings stay out of logs

def load_cookies(path: str | None) -> list[dict]:
    if not path:
        return []
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(data, list) or any(not isinstance(c, dict) or not all(k in c for k in ('name', 'value', 'domain')) for c in data):
        raise DownloadError('Cookie 必须是带 domain/path/secure 的浏览器 Cookie 数组；拒绝无域名字典')
    return data

def cookie_header(cookies: list[dict], url: str) -> str:
    p = urlsplit(url)
    host, path = (p.hostname or '').lower(), p.path or '/'
    matched = []
    for c in cookies:
        domain = c['domain'].lower()
        host_only = c.get('hostOnly', not domain.startswith('.'))
        domain = domain.lstrip('.')
        cp = c.get('path', '/') or '/'
        valid_path = path == cp or (path.startswith(cp) and (cp.endswith('/') or path[len(cp):].startswith('/')))
        valid_domain = host == domain or (not host_only and host.endswith('.' + domain))
        if not valid_domain or not valid_path or (c.get('secure') and p.scheme != 'https'):
            continue
        if c.get('expiry') is not None and c['expiry'] <= time.time():
            continue
        if any(ch in str(c['name']) + str(c['value']) for ch in '\r\n;'):
            raise DownloadError('Cookie 包含非法字符')
        matched.append(c)
    matched.sort(key=lambda c: -len(c.get('path', '/')))
    return '; '.join(f"{c['name']}={c['value']}" for c in matched)

class Client:
    def __init__(self, user_agent=UA, cookies=None, timeout=30, retries=3, interval=0.25):
        if timeout <= 0 or retries < 1 or interval < 0:
            raise DownloadError('timeout/retries/interval 参数无效')
        if any(c in user_agent for c in '\r\n'):
            raise DownloadError('User-Agent 包含非法换行')
        self.user_agent, self.cookies = user_agent, cookies or []
        self.timeout, self.retries, self.interval = timeout, retries, interval
        self.last = 0.0
        self.session = requests.Session()

    def get(self, url, referer=None, extra=None, max_bytes=256 * 1024 * 1024, prefix_bytes=None, target=None, progress=None):
        http_url(url)
        if referer:
            http_url(referer)
        for attempt in range(self.retries):
            try:
                current = url
                for redirect in range(6):
                    time.sleep(max(0, self.interval - (time.monotonic() - self.last)))
                    headers = {'User-Agent': self.user_agent, **(extra or {})}
                    if referer:
                        headers['Referer'] = referer
                    ck = cookie_header(self.cookies, current)
                    if ck:
                        headers['Cookie'] = ck
                    # Never let Requests' permissive cookie policy weaken host-only scoping.
                    self.session.cookies.clear()
                    self.last = time.monotonic()
                    r = self.session.get(current, headers=headers, timeout=self.timeout,
                                         allow_redirects=False, stream=True)
                    with r:
                        for cookie in r.cookies:
                            new_cookie = {'name':cookie.name, 'value':cookie.value, 'domain':cookie.domain,
                                          'hostOnly':not cookie.domain_specified, 'path':cookie.path,
                                          'secure':cookie.secure, 'expiry':cookie.expires}
                            self.cookies = [c for c in self.cookies if (c['name'],c['domain'],c.get('path','/')) != (cookie.name,cookie.domain,cookie.path)]
                            self.cookies.append(new_cookie)
                        if r.status_code in (301, 302, 303, 307, 308):
                            current = http_url(urljoin(current, r.headers.get('Location', '')))
                            continue
                        if r.status_code == 429 or r.status_code >= 500:
                            raise requests.exceptions.ConnectionError('retryable status')
                        if r.status_code >= 400:
                            raise DownloadError(f'HTTP {r.status_code}: {public_url(current)}')
                        chunks, size = [], 0
                        total = int(r.headers.get('Content-Length','0')) if r.headers.get('Content-Length','0').isdigit() else None
                        if progress and target:
                            progress(0,total)
                        with open(target,'wb') if target else nullcontext() as output:
                            for chunk in r.iter_content(65536):
                                size += len(chunk)
                                if size > max_bytes:
                                    raise DownloadError('响应超过大小上限')
                                if output:
                                    output.write(chunk)
                                    if progress:
                                        progress(size,total)
                                else:
                                    chunks.append(chunk)
                                if prefix_bytes and size >= prefix_bytes:
                                    break
                        r._content = b''.join(chunks)
                        r._content_consumed = True
                        r.url = current
                        return r
                raise DownloadError('重定向过多')
            except requests.RequestException as e:
                if attempt + 1 == self.retries:
                    raise DownloadError(f'{type(e).__name__}: {public_url(url)}（TLS 保持校验）') from None
                time.sleep(min(8, 2 ** attempt))
        raise DownloadError('请求失败')

    def close(self):
        self.session.close()
