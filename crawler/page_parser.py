"""MacCMS HTML parsing without executing arbitrary extracted JavaScript."""
from __future__ import annotations
import base64
import json
import re
from urllib.parse import unquote, urljoin, urlsplit
from bs4 import BeautifulSoup

PLAY = re.compile(r'/vodplay/([^/]+)-(\d+)-(\d+)\.html')
DETAIL = re.compile(r'/voddetail/([^/]+)\.html')

def episode_label(name, fallback=None):
    """Use the displayed episode number, not the line's positional nid."""
    text = re.sub(r'\s+','',name)
    special = bool(re.search(r'SP|OVA|OAD|特别篇|特別篇|剧场版|劇場版|预告|預告|PV|先导|花絮|总集篇',text,re.I))
    published = not bool(re.search(r'未上线|未上線|未上映|待播|即将|即將|预告|預告|敬请|敬請',text))
    match = re.search(r'第(\d+(?:\.\d+)?)[集话話]',text) or re.match(r'(?:EP|E)?(\d+)(?:集|话|話|\(.*\)|（.*）|$)',text,re.I)
    number = int(match.group(1)) if match and match.group(1).isdigit() else None
    if number is None and not special and re.fullmatch(r'第?\d+',text):
        number = int(re.search(r'\d+',text).group())
    return {'episode_number':number,'special':special,'published':published}

def decode_player(config):
    result = dict(config)
    value = result.get('url', '')
    try:
        encrypt = int(result.get('encrypt', 0))
        if encrypt == 1:
            value = unquote(value)
        elif encrypt == 2:
            value = unquote(base64.b64decode(value).decode('utf-8'))
        elif encrypt != 0:
            result['decode_error'] = '未知播放器 URL 编码'
    except (ValueError, TypeError, UnicodeError):
        result['decode_error'] = '播放器 URL 解码失败'
    result['decoded_url'] = value
    return result

def parse_players(html):
    out = []
    for match in re.finditer(r'\bplayer_\w+\s*=\s*', html):
        try:
            value, _ = json.JSONDecoder().raw_decode(html[match.end():].lstrip())
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(decode_player(value))
    return out

def classify_url(url):
    path = urlsplit(url).path.lower()
    if url.startswith('blob:'):
        return 'blob（需观察网络请求）'
    if path.endswith('.m3u8'):
        return 'HLS 候选（待响应校验）'
    if path.endswith(('.mp4', '.m4v', '.webm')):
        return '直链视频候选'
    if path.endswith('.mpd'):
        return 'DASH（暂不支持）'
    if '/vodplay/' in path:
        return '播放页'
    return '播放器中转或未知地址'

def parse_page(html, url):
    soup = BeautifulSoup(html, 'html.parser')
    title_node = soup.select_one('.stui-content__detail .title, .myui-content__detail .title, .module-info-heading h1, h1')
    title = title_node.get_text(' ', strip=True) if title_node else (soup.title.get_text(strip=True) if soup.title else '未命名动漫')
    title = re.split(r'在线播放|在线观看|正在播放', title)[0].strip(' -_') or title
    groups, seen = {}, set()
    catalog_match = PLAY.search(urlsplit(url).path) or DETAIL.search(urlsplit(url).path)
    catalog_id = catalog_match.group(1) if catalog_match else None
    names = [e.get_text(' ', strip=True) for e in soup.select('.stui-pannel__head h3, .myui-panel__head h3, .module-tab-item span, .nav-tabs a')]
    line_names = {}
    for tab in soup.select('.module-tab-item, .nav-tabs a'):
        match = PLAY.search(tab.get('href','')) or (PLAY.search(urlsplit(url).path) if 'active' in tab.get('class',[]) else None)
        if match:
            label = tab.find('span')
            name = label.get_text(' ',strip=True) if label else ' '.join(str(t).strip() for t in tab.find_all(string=True,recursive=False)).strip()
            if name:
                line_names[int(match.group(2))] = name
    links = soup.select('a[href]')
    links.sort(key=lambda a: 0 if a.find_parent(class_=re.compile(r'playlist|play-list|module-play-list|play_list')) else 1)
    for a in links:
        # Playlist anchors outrank previous/next navigation and line tabs.
        if a.get_text(' ',strip=True) in ('上集','下集','上一集','下一集'):
            continue
        href = urljoin(url, a.get('href', ''))
        match = PLAY.search(urlsplit(href).path)
        if not match or urlsplit(href).hostname != urlsplit(url).hostname or href in seen:
            continue
        series, line, number = match.groups()
        current = PLAY.search(urlsplit(url).path)
        if catalog_id and series != catalog_id:
            continue
        # Exclude recommendation links unless they are inside a playlist.
        parent = a.find_parent(class_=re.compile(r'playlist|play-list|module-play-list|play_list'))
        if not parent and not current:
            continue
        if not parent and current and int(number) != int(current.group(3)):
            continue
        if not parent and current and int(line) != int(current.group(2)):
            continue
        seen.add(href)
        entry = groups.setdefault(int(line), {'id':int(line),'name':line_names.get(int(line), names[int(line)-1] if int(line)<=len(names) else f'线路 {line}'),'episodes':[]})
        label = a.get_text(' ',strip=True) or f'第 {number} 集'
        metadata = episode_label(label)
        if a.has_attr('disabled') or 'disabled' in a.get('class',[]) or a.get('aria-disabled')=='true':
            metadata['published'] = False
        entry['episodes'].append({'number':int(number),'name':label,'url':href,'listed':bool(parent),**metadata})
    current = PLAY.search(urlsplit(url).path)
    if current and not any(e['url'] == url for g in groups.values() for e in g['episodes']):
        _, line, num = current.groups()
        groups.setdefault(int(line), {'id':int(line),'name':f'线路 {line}','episodes':[]})['episodes'].append({'number':int(num),'name':f'第 {num} 集','url':url,'listed':False,**episode_label(f'第 {num} 集')})
    for g in groups.values():
        g['episodes'].sort(key=lambda e: e['number'])
    players = parse_players(html)
    if players and players[0].get('vod_data',{}).get('vod_name'):
        title = players[0]['vod_data']['vod_name']
    for p in players:
        p['media_type'] = classify_url(str(p.get('decoded_url', '')))
    guard = '/_guard/' in html or bool(soup.select('.slider-handle'))
    error = title.lower().startswith(('404', 'not found')) or 'chrome-error://' in html
    season_match = re.search(r'第\s*([一二三四五六七八九十\d]+)\s*季|Season\s*(\d+)|\bS(\d+)\b',title,re.I)
    return {'url': url, 'title': title, 'lines': sorted(groups.values(), key=lambda g: g['id']),
            'players':players,'guard':guard,'valid':not guard and not error and bool(players or groups),
            'catalog_id':catalog_id,'season':season_match.group(0) if season_match else '当前条目（站点未单独标注季度）'}
