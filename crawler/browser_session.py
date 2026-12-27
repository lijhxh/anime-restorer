"""Real Chrome sessions; manual verification is the stable default."""
from __future__ import annotations
import json
import os
import time
import shutil
import subprocess
from pathlib import Path
import requests
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.common.exceptions import TimeoutException, WebDriverException
from net import DownloadError, UA, http_url, acquire_lock
from page_parser import parse_page

ROOT = Path(__file__).resolve().parent

def profile_debug_port(profile):
    """Only reuse the live endpoint whose browser ID matches this profile's file."""
    try:
        lines = (Path(profile) / 'DevToolsActivePort').read_text().splitlines()
        if len(lines) < 2 or not lines[1].startswith('/devtools/browser/'):
            return None
        port = int(lines[0])
        if not 1 <= port <= 65535:
            return None
        with requests.Session() as local:
            local.trust_env = False
            response = local.get(f'http://127.0.0.1:{port}/json/version', timeout=1)
            info = response.json() if response.ok else {}
        if info.get('Browser', '').startswith('Chrome/') and info.get('webSocketDebuggerUrl', '').endswith(lines[1]):
            return port
    except (OSError, ValueError, requests.RequestException):
        pass
    return None

def chrome_binary(explicit=None):
    if explicit:
        path = Path(explicit).resolve()
        if not path.is_file():
            raise DownloadError(f'指定的 Chrome 不存在：{path}')
        return str(path)
    candidates = [Path(os.environ.get('PROGRAMFILES', r'C:\Program Files')) / 'Google/Chrome/Application/chrome.exe',
                  Path(os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)')) / 'Google/Chrome/Application/chrome.exe',
                  Path(os.environ.get('LOCALAPPDATA', '')) / 'Google/Chrome/Application/chrome.exe']
    found = next((str(path) for path in candidates if path.is_file()), None)
    found = found or shutil.which('chrome') or shutil.which('google-chrome') or shutil.which('chromium')
    if not found:
        raise DownloadError('未找到 Chrome，请安装 Chrome 或使用 --chrome 指定可执行文件')
    return found

def launch_chrome(binary, profile, headless, no_sandbox, timeout, env):
    # ChromeDriver's automated launch crashes on this machine. Starting Chrome
    # normally and attaching retains its sandbox, profile and real browser flow.
    command = [binary, f'--user-data-dir={profile}', '--remote-debugging-address=127.0.0.1',
               '--remote-debugging-port=0', '--no-first-run', '--no-default-browser-check',
               '--window-size=1280,900']
    if headless:
        command.append('--headless=new')
    if no_sandbox:
        command.append('--no-sandbox')
    command.append('about:blank')
    process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.monotonic() + max(5, timeout)
    while time.monotonic() < end:
        port = profile_debug_port(profile)
        if port:
            return port
        code = process.poll()
        if code is not None:
            raise DownloadError(f'Chrome 启动后退出（退出码 {code} / 0x{code & 0xffffffff:08X}）。'
                                f'请关闭使用配置目录 {profile} 的 Chrome 后重试；配置文件不会删除。')
        time.sleep(.25)
    raise DownloadError(f'Chrome 启动超过 {max(5, timeout):g} 秒仍未提供调试端口。'
                        f'请检查配置目录 {profile} 是否被另一个未开启调试的 Chrome 占用。')

class BrowserSession:
    def __init__(self, headless=False, profile=None, chrome=None, driver_path=None,
                 manual_timeout=300, timeout=30, keep_browser=False, no_sandbox=False, attach=None):
        os.environ.setdefault('SE_CACHE_PATH', str(ROOT / '.selenium_cache'))
        runtime_tmp = ROOT / '.runtime_tmp'
        runtime_tmp.mkdir(exist_ok=True)
        browser_env = {**os.environ, 'TEMP': str(runtime_tmp), 'TMP': str(runtime_tmp)}
        opts = Options()
        self.profile = str(Path(profile or ROOT / '_browser_profile').resolve())
        Path(self.profile).mkdir(parents=True, exist_ok=True)
        self._owns_chrome = False
        self.startup_mode = 'webdriver'
        opts.add_argument(f'--user-data-dir={self.profile}')
        opts.add_argument('--window-size=1280,900')
        if no_sandbox:
            opts.add_argument('--no-sandbox')
        opts.add_experimental_option('detach', True)
        opts.set_capability('goog:loggingPrefs', {'performance': 'ALL'})
        if headless:
            opts.add_argument('--headless=new')
        if chrome:
            opts.binary_location = chrome
        lock = None
        lock_acquired = False
        try:
            if not attach:
                lock = Path(self.profile) / '.browser.start.lock'
                acquire_lock(lock)
                lock_acquired = True
                attach = profile_debug_port(self.profile)
                if attach:
                    self.startup_mode = 'reused'
                elif os.name == 'nt':
                    chrome = chrome_binary(chrome)
                    attach = launch_chrome(chrome, self.profile, headless, no_sandbox, timeout, browser_env)
                    self._owns_chrome = True
                    self.startup_mode = 'native'
            else:
                self.startup_mode = 'attached'
            if attach:
                opts = Options()
                opts.debugger_address = f'127.0.0.1:{int(attach)}'
                opts.set_capability('goog:loggingPrefs', {'performance':'ALL'})
                if chrome:
                    opts.binary_location = chrome
            # Driver INFO logs can contain GetCookies replies; discard them.
            service = Service(executable_path=driver_path, log_output=subprocess.DEVNULL,
                              env=browser_env, popen_kw={'cwd': str(ROOT)})
            self.driver = webdriver.Chrome(service=service, options=opts)
        except Exception as exc:
            reason = str(exc).split('Stacktrace:')[0].split('; For documentation')[0].strip()
            report_path = ROOT / 'verification/browser_startup_error.json'
            report_path.parent.mkdir(exist_ok=True)
            report_path.write_text(json.dumps({'error_type': type(exc).__name__, 'reason': reason,
                                              'cwd': str(Path.cwd()), 'profile': self.profile,
                                              'chrome': chrome, 'driver': driver_path,
                                              'startup_mode': self.startup_mode}, ensure_ascii=False, indent=2), encoding='utf-8')
            raise DownloadError(f'浏览器启动失败：{reason}\n启动诊断：{report_path}') from None
        finally:
            if lock_acquired:
                # Never remove a lock belonging to another concurrently starting process.
                try:
                    if lock.read_text().strip() == str(os.getpid()):
                        lock.unlink()
                except OSError:
                    pass
        self.driver.set_page_load_timeout(timeout)
        self.driver.set_script_timeout(timeout)
        self.manual_timeout = 0 if headless else manual_timeout
        self.keep_browser = keep_browser
        self.user_agent = self.driver.execute_script('return navigator.userAgent') or UA
        self.loaded_url = None
        self.frame_cookies = []
        print(f'[浏览器] {"复用已有会话" if self.startup_mode in ("reused", "attached") else "已启动 Chrome"}。', flush=True)

    def open(self, url, require_page=True, refresh=False):
        http_url(url)
        self.driver.get_log('performance')  # clear previous episode's media
        if refresh or self.driver.current_url != url or not parse_page(self.driver.page_source,url)['valid']:
            self.frame_cookies = []
            try:
                self.driver.get(url)
            except TimeoutException:
                pass
        time.sleep(1)
        page = parse_page(self.driver.page_source, self.driver.current_url)
        if page['guard']:
            if not self.manual_timeout:
                self.keep_browser = True
                raise DownloadError('页面需要手动验证；请使用可见浏览器模式')
            print(f'[浏览器] 请在打开的 Chrome 中手动完成验证。等待 {self.manual_timeout} 秒，完成后自动继续。', flush=True)
            end = time.monotonic() + self.manual_timeout
            while time.monotonic() < end:
                time.sleep(2)
                page = parse_page(self.driver.page_source, self.driver.current_url)
                if page['valid'] or (not require_page and not page['guard']):
                    break
            else:
                self.keep_browser = True
                raise DownloadError('手动验证等待超时；保留 Chrome 和会话，完成验证后用同一 profile 重跑')
        if require_page and not page['valid']:
            self.keep_browser = True
            raise DownloadError('未得到有效动漫页面（可能是失效地址、错误页或站点结构变化）')
        self.loaded_url = url
        return page

    def cookies(self):
        records = self.frame_cookies + self.driver.get_cookies()
        unique = {(c['name'],c['domain'],c.get('path','/')):c for c in records}
        return [{**c,'hostOnly':not c['domain'].startswith('.')} for c in unique.values()]

    def media_candidates(self):
        candidates = []
        requests_by_id = {}
        for item in self.driver.get_log('performance'):
            try:
                message = json.loads(item['message'])['message']
                if message['method']=='Network.requestWillBeSent':
                    request = message['params']['request']
                    headers = request.get('headers',{})
                    requests_by_id[message['params']['requestId']] = headers.get('Referer') or headers.get('referer')
                if message['method'] != 'Network.responseReceived':
                    continue
                response = message['params']['response']
                url, mime = response['url'], response.get('mimeType', '').lower()
                if response.get('status', 0) < 400 and ('mpegurl' in mime or 'video/' in mime or '.m3u8' in url.split('?')[0]):
                    if url.startswith(('http://', 'https://')):
                        candidates.append({'url':url,'referer':requests_by_id[message['params']['requestId']] if message['params']['requestId'] in requests_by_id else self.driver.current_url})
            except (ValueError, KeyError):
                continue
        network_candidates = candidates
        candidates = []
        def frame_resources(depth=0):
            if depth>3:
                return
            data = self.driver.execute_script("""
                const videos=Array.from(document.querySelectorAll('video'));
                const active=videos.map(v=>v.currentSrc||v.src).filter(u=>/^https?:/.test(u));
                const urls=active.length?active:Array.from(document.querySelectorAll('video,video source')).map(e=>e.currentSrc||e.src);
                if(!active.length) {
                    urls.push(...performance.getEntriesByType('resource').map(e=>e.name).filter(u=>/\\.m3u8(?:[?#]|$)|\\.mp4(?:[?#]|$)/i.test(u)));
                    if (window.MacPlayer && typeof window.MacPlayer.PlayUrl==='string') urls.push(window.MacPlayer.PlayUrl);
                }
                const policies=Array.from(document.querySelectorAll('meta[name="referrer"]'));
                const policy=policies.length?policies[policies.length-1].content:'strict-origin-when-cross-origin';
                return urls.filter(Boolean).map(url=>{
                    let referer=location.href;
                    if(policy==='no-referrer') referer=null;
                    else if(policy!=='unsafe-url' && new URL(url,location.href).origin!==location.origin) referer=location.origin+'/';
                    const v=videos.find(v=>(v.currentSrc||v.src)===url);
                    return {url,referer,duration:v&&Number.isFinite(v.duration)?v.duration:null};
                });
            """)
            candidates.extend(data)
            self.frame_cookies.extend(self.driver.get_cookies())
            frames = self.driver.find_elements('css selector','.MacPlayer iframe[src]:not([src=""]), #playleft iframe[src]:not([src=""]), #player iframe[src]:not([src=""])') if depth==0 else []
            if not frames:
                frames = self.driver.find_elements('css selector','iframe[src]:not([src=""])')
            for frame in frames:
                try:
                    self.driver.switch_to.frame(frame)
                    frame_resources(depth+1)
                except Exception:
                    pass
                finally:
                    self.driver.switch_to.parent_frame()
        try:
            frame_resources()
        finally:
            self.driver.switch_to.default_content()
        candidates.extend(network_candidates)
        # Preserve the DOM's active source and duration over later network duplicates.
        unique = {}
        for c in candidates:
            if c['url'].startswith(('http://','https://')):
                unique.setdefault((c['url'],c['referer']),c)
        return list(unique.values())

    def close(self):
        if self.keep_browser:
            # detach keeps the authenticated Chrome available for the user.
            self.driver.service.stop()
        else:
            if self._owns_chrome:
                try:
                    self.driver.execute_cdp_cmd('Browser.close', {})
                except WebDriverException:
                    pass
            self.driver.quit()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
