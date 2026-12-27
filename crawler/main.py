"""Unified Windows-friendly command line: parse / download / verify / doctor."""
from __future__ import annotations
import argparse
import importlib.metadata
import json
import re
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from browser_session import BrowserSession, ROOT
from page_parser import parse_page, PLAY
from media_resolver import resolve_media
from net import Client, DownloadError, load_cookies, public_url, http_url
from m3u8_download import download_media, verify_file, write_json, digest

def safe_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', value).strip(' .')
    if re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', value, re.I):
        value = '_'+value
    return value[:80].rstrip(' .') or '未命名'

def episode_numbers(spec):
    selected = set()
    try:
        for part in spec.split(','):
            ends = part.split('-')
            if len(ends)>2:
                raise ValueError
            first = int(ends[0])
            last = int(ends[-1])
            if first<1 or last<first or last-first>1000:
                raise ValueError
            selected.update(range(first,last+1))
    except ValueError:
        raise DownloadError('集数格式错误，请使用 1、1-3 或 1,3-5') from None
    return selected

def choose(page, args):
    current = PLAY.search(urlsplit(args.url).path)
    line_id = args.line if args.line is not None else (int(current.group(2)) if current else None)
    line = next((g for g in page['lines'] if g['id']==line_id), None) if line_id else next(iter(page['lines']),None)
    if not line:
        raise DownloadError('没有找到所选播放线路')
    wanted = episode_numbers(args.episodes) if args.episodes else {int(current.group(3)) if current else 1}
    episodes = [e for e in line['episodes'] if e['number'] in wanted]
    missing = wanted-{e['number'] for e in episodes}
    if missing:
        raise DownloadError('线路中不存在集数：'+','.join(map(str,sorted(missing))))
    return line,episodes

def show_page(page):
    print(f"动漫：{page['title']}")
    for line in page['lines']:
        print(f"线路 {line['id']}：{line['name']}，{len(line['episodes'])} 集")
        print('  '+', '.join(f"{e['number']}: {e['name']}" for e in line['episodes']))
    for p in page['players']:
        print(f"播放器来源：{p.get('from','未知')}；地址类型：{p['media_type']}")

def doctor():
    packages = {p:importlib.metadata.version(p) for p in ['requests','selenium','beautifulsoup4','numpy','scipy','Pillow']}
    chrome = [Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe'),Path(r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe')]
    result = {'python':sys.executable,'version':sys.version.split()[0], 'packages':packages,
              'chrome':next((str(p) for p in chrome if p.exists()),None),
              'ffmpeg':shutil.which('ffmpeg'),'ffprobe':shutil.which('ffprobe')}
    print(json.dumps(result,ensure_ascii=False,indent=2))
    (ROOT/'verification').mkdir(exist_ok=True)
    write_json(ROOT/'verification'/'environment.json',result)
    return 0 if result['chrome'] and result['ffmpeg'] and result['ffprobe'] else 2

def receipt_skip(out, args, episode_url):
    if args.force or not out.exists():
        return None
    try:
        receipt = json.loads(out.with_name(out.name+'.verified.json').read_text(encoding='utf-8'))
        if receipt.get('episode_url')!=episode_url or receipt['sha256']!=digest(out):
            return None
        verified = verify_file(out,args.ffprobe,args.ffmpeg,receipt['verification']['duration'])
        return {'status':'skipped','path':str(out),'verification':verified}
    except (OSError,ValueError,KeyError,DownloadError):
        return None

def workflow(args):
    browser = None
    client = Client(cookies=load_cookies(args.cookies),user_agent=args.user_agent,
                    timeout=args.timeout,retries=args.retries,interval=args.request_interval)
    rows = []
    try:
        if not args.http_only:
            browser = BrowserSession(args.headless,args.profile,args.chrome,args.driver,
                                     args.manual_timeout,args.timeout,args.keep_browser,args.browser_no_sandbox,args.attach)
            client.user_agent = browser.user_agent
        def open_page(url,refresh=False):
            if browser:
                page = browser.open(url,refresh=refresh)
                client.cookies = browser.cookies()
                return page
            r = client.get(url,max_bytes=8*1024*1024)
            page = parse_page(r.text,r.url)
            if page['guard']:
                raise DownloadError('HTTP 模式遇到验证页，请取消 --http-only，在可见 Chrome 中手动验证')
            if not page['valid']:
                raise DownloadError('未得到有效动漫页面')
            return page
        page = open_page(args.url)
        if args.command=='season':
            from season_download import download_season
            return download_season(args,page,open_page,browser,client,Path(args.download_dir)/safe_name(page['title']))
        show_page(page)
        if args.command=='parse' and not args.resolve:
            if args.out:
                write_json(args.out,page)
            return 0
        line,episodes = choose(page,args)
        title = safe_name(page['title'])
        for index,episode in enumerate(episodes):
            out = Path(args.download_dir)/title/f"线路{line['id']}_{episode['number']:03d}_{safe_name(episode['name'])}.mp4"
            try:
                result = receipt_skip(out,args,episode['url']) if args.command=='download' else None
                if result:
                    print(f"[跳过] 已重新验证：{out.name}")
                else:
                    if episode['url'] != page['url']:
                        page = open_page(episode['url'])
                    media = resolve_media(page,client,browser,args.media_wait)
                    print(f"[媒体] 第 {episode['number']} 集：{media['type']}，{public_url(media['url'])}")
                    if args.command=='parse':
                        result = {'status':'resolved','media':media}
                    else:
                        result = download_media(media,out,client,args.ffmpeg,args.ffprobe,args.force,args.process_timeout)
                        receipt_path = out.with_name(out.name+'.verified.json')
                        receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
                        receipt['episode_url'] = episode['url']
                        write_json(receipt_path,receipt)
                        print(f"[通过] {out.name}，{result['verification']['duration']:.2f} 秒，音视频流及采样解码检查完成")
                rows.append({'line':line['id'],'episode':episode['number'],**result})
            except DownloadError as e:
                print(f"[失败] 第 {episode['number']} 集：{e}")
                rows.append({'line':line['id'],'episode':episode['number'],'status':'failed','error':str(e)})
                # The first selected episode must pass before continuing a batch.
                if index==0 or not args.continue_on_error:
                    break
            if index+1<len(episodes):
                time.sleep(args.episode_interval)
        report = {'title':title,'results':rows,'selected_count':len(episodes)}
        if args.out:
            write_json(args.out,report)
        if args.command=='download':
            Path(args.download_dir).mkdir(parents=True,exist_ok=True)
            write_json(Path(args.download_dir)/'last_run.json',report)
        return 2 if len(rows)!=len(episodes) or any(r['status']=='failed' for r in rows) else 0
    finally:
        if browser:
            browser.close()
        client.close()

def parser():
    ap = argparse.ArgumentParser(description='直接传入网址或无参数粘贴网址，即下载当前季度全部已上线正片；也保留高级命令',epilog='最简单用法：python main.py "https://www.fsdm03.com/vodplay/xxx-1-1.html"')
    sub = ap.add_subparsers(dest='command',required=True)
    sub.add_parser('doctor',help='检查 Python、依赖、Chrome、FFmpeg')
    verify = sub.add_parser('verify',help='检查本地成品及采样解码')
    verify.add_argument('file')
    verify.add_argument('--ffmpeg')
    verify.add_argument('--ffprobe')
    for command in ('parse','download','season'):
        p = sub.add_parser(command,help={'parse':'仅解析页面/媒体','download':'指定线路/集数下载','season':'自动下载当前季度全部已上线集数'}[command])
        p.add_argument('--url',required=True)
        if command!='season':
            p.add_argument('--line',type=int)
            p.add_argument('--episodes',help='如 1 或 1-3 或 1,3-5；默认输入播放页当前集')
        p.add_argument('--out',help='JSON 报告路径（不包含 Cookie）')
        p.add_argument('--download-dir',default=str(ROOT/'downloads'))
        p.add_argument('--profile')
        p.add_argument('--chrome')
        p.add_argument('--driver')
        p.add_argument('--attach',type=int,help='连接已开放的本机 Chrome 调试端口')
        p.add_argument('--cookies',help='导入带域名信息的 Cookie 数组')
        p.add_argument('--user-agent',default=__import__('net').UA)
        p.add_argument('--headless',action='store_true')
        p.add_argument('--http-only',action='store_true',help='仅用于无需浏览器验证的已授权页面')
        p.add_argument('--keep-browser',action='store_true')
        p.add_argument('--browser-no-sandbox',action='store_true',help='受管环境启动故障诊断选项；普通运行不要启用')
        p.add_argument('--manual-timeout',type=int,default=300)
        p.add_argument('--timeout',type=float,default=30)
        p.add_argument('--retries',type=int,default=3)
        p.add_argument('--media-wait',type=float,default=15)
        p.add_argument('--request-interval',type=float,default=.25)
        p.add_argument('--episode-interval',type=float,default=3)
        p.add_argument('--process-timeout',type=int,default=3600)
        p.add_argument('--ffmpeg')
        p.add_argument('--ffprobe')
        p.add_argument('--force',action='store_true')
        p.add_argument('--continue-on-error',action='store_true')
        if command=='season':
            p.add_argument('--line-retries',type=int,default=2,help='每集每条线路的尝试次数')
            p.set_defaults(keep_browser=True,media_wait=25,episode_interval=3,request_interval=.5)
        if command=='parse':
            p.add_argument('--resolve',action='store_true',help='确认所选集数的实际媒体响应')
    return ap

def main(argv=None):
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8',line_buffering=True)
    try:
        argv = list(sys.argv[1:] if argv is None else argv)
        if not argv:
            try:
                url = input('请粘贴动漫播放页网址，按回车开始当前季度全部集数下载：').strip().strip('"\'')
            except EOFError:
                raise DownloadError('没有收到网址，请使用 python main.py "网址"') from None
            http_url(url)
            argv = ['season','--url',url]
        elif argv[0].startswith(('http://','https://')):
            argv = ['season','--url',argv[0],*argv[1:]]
        args = parser().parse_args(argv)
        if args.command=='doctor':
            return doctor()
        if args.command=='verify':
            print(json.dumps(verify_file(args.file,args.ffprobe,args.ffmpeg),ensure_ascii=False,indent=2))
            return 0
        if args.manual_timeout<0 or args.media_wait<0 or args.episode_interval<0 or args.process_timeout<=0:
            raise DownloadError('等待时间和超时参数无效')
        if args.command=='season' and args.line_retries<1:
            raise DownloadError('--line-retries 必须大于 0')
        return workflow(args)
    except DownloadError as e:
        print('[失败]',e)
        return 2
    except KeyboardInterrupt:
        print('[中断] 临时资源已保留，可重新运行')
        return 130
    except Exception as e:
        print(f'[失败] {type(e).__name__}：请检查环境、Chrome 会话或文件权限；详细信息可使用 tools/browser_check.py 获取')
        return 2

if __name__=='__main__':
    raise SystemExit(main())
