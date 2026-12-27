"""Separate player configuration, intermediary pages and confirmed media."""
from __future__ import annotations
import re
import time
from urllib.parse import urljoin, urlsplit, parse_qs
from bs4 import BeautifulSoup
from net import DownloadError, http_url

def check_media(response):
    data = response.content
    if data.lstrip(b'\xef\xbb\xbf\r\n \t').startswith(b'#EXTM3U'):
        return 'hls'
    mime = response.headers.get('Content-Type', '').lower()
    # Require actual MP4/ISO BMFF signature, not a misleading video MIME type.
    if len(data) >= 12 and data[4:8] == b'ftyp':
        return 'mp4'
    if 'dash+xml' in mime or b'<MPD' in data[:500]:
        raise DownloadError('DASH 暂不支持')
    return None

def resolve_media(page, client, browser=None, wait=10):
    referer = page['url']
    metadata = {}
    candidates = [(p.get('decoded_url'), referer) for p in page['players'] if not p.get('decode_error')]
    if browser:
        observed = browser.media_candidates()
        metadata.update({c['url']:c for c in observed if c.get('duration')})
        candidates = [(c['url'],c['referer']) for c in observed] + candidates
        client.cookies = browser.cookies()
    seen = set()
    last_error = ''
    def try_candidates(queue):
        nonlocal last_error
        for value, ref in queue:
            if not isinstance(value, str):
                continue
            value = urljoin(ref or referer,value)
            token = (value,ref)
            if token in seen or len(seen) >= 24 or not value.startswith(('http://', 'https://')):
                continue
            seen.add(token)
            try:
                r = client.get(http_url(value), ref, max_bytes=16 * 1024 * 1024, prefix_bytes=1024*1024)
                kind = check_media(r)
                if kind:
                    return {'type':kind,'url':r.url,'referer':ref,'expected_duration':metadata.get(value,{}).get('duration')}
                if 'html' not in r.headers.get('Content-Type', '').lower():
                    continue
                soup = BeautifulSoup(r.content, 'html.parser')
                for node in soup.select('iframe[src], video[src], video source[src]'):
                    queue.append((urljoin(r.url, node['src']), r.url))
                # Query url is a candidate only: still validate its real response.
                for item in parse_qs(urlsplit(r.url).query).get('url', []):
                    queue.append((item, r.url))
                text = r.text.replace('\\/', '/')
                for u in re.findall(r'https?://[^\s\"\'<>]+?\.m3u8(?:\?[^\s\"\'<>]*)?', text):
                    queue.append((u, r.url))
            except DownloadError as e:
                last_error = str(e)
                # Observed CDN requires a media Range request without a Referer.
                # Keep this bounded probe explicit; never disable TLS or copy cookies globally.
                if browser and 'HTTP 403:' in str(e):
                    try:
                        r = client.get(value,None,{'Range':'bytes=0-1048575'},prefix_bytes=1048576)
                        if check_media(r)=='mp4':
                            return {'type':'mp4','url':r.url,'referer':None,'headers':{'Range':'bytes=0-'},'expected_duration':metadata.get(value,{}).get('duration')}
                    except DownloadError as retry_error:
                        last_error = str(retry_error)
        return None
    result = try_candidates(candidates)
    if result:
        return result
    if browser:
        end = time.monotonic() + wait
        while time.monotonic() < end:
            time.sleep(2)
            fresh = browser.media_candidates()
            metadata.update({c['url']:c for c in fresh if c.get('duration')})
            client.cookies = browser.cookies()
            result = try_candidates([(c['url'],c['referer']) for c in fresh])
            if result:
                return result
    raise DownloadError('未确认实际媒体地址；请在浏览器中正常开始播放后重试。' + (' 最后检查：' + last_error if last_error else ''))
