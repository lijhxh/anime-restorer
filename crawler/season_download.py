"""Whole-current-season orchestration on top of the existing media pipeline."""
from __future__ import annotations
import hashlib
import json
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit, parse_qsl, urlencode
from net import DownloadError, acquire_lock
from page_parser import PLAY, episode_label
from m3u8_download import digest, download_media, verify_file, write_json

def season_plan(page):
    match = PLAY.search(urlsplit(page['url']).path)
    catalog = page.get('catalog_id') or (match.group(1) if match else None)
    if not catalog:
        raise DownloadError('无法确认当前季度的条目 ID，拒绝混合其他动漫的分集')
    preferred = int(match.group(2)) if match else None
    lines = sorted(page['lines'],key=lambda g:(g['id']!=preferred,g['id']))
    tasks, excluded = {}, []
    for line in lines:
        for e in line['episodes']:
            route = PLAY.search(urlsplit(e['url']).path)
            if not route or route.group(1)!=catalog:
                continue
            metadata = {**episode_label(e['name']),**e}
            number = metadata.get('episode_number')
            if not metadata.get('listed',True) or not metadata.get('published',True) or metadata.get('special') or not number or number<=0:
                excluded.append({'name':e['name'],'line':line['id'],'reason':'未上线、特别篇或无法确定集号'})
                continue
            task = tasks.setdefault(number,{'number':number,'name':f'第{number:03d}集','candidates':[]})
            candidate = {**e,'line':line['id'],'line_name':line['name'],'route_number':int(route.group(3))}
            if not any(c['url']==candidate['url'] for c in task['candidates']):
                task['candidates'].append(candidate)
    if not tasks:
        raise DownloadError('当前季度没有可确认已上线的正片分集')
    return {'catalog_id':catalog,'origin':urlsplit(page['url']).netloc.lower(),'preferred_line':preferred,
            'tasks':[tasks[n] for n in sorted(tasks)],'excluded':excluded}

def media_identity(url):
    p = urlsplit(url)
    query = urlencode([(k,v) for k,v in parse_qsl(p.query,keep_blank_values=True) if k.lower()!='filename'])
    return hashlib.sha256((p.scheme+'://'+p.netloc+p.path+'?'+query).encode()).hexdigest()

class EpisodeProgress:
    def __init__(self, index, total, number):
        self.label = f'[总进度 {index}/{total} | 第 {number:03d} 集]'
        self.last = 0
        self.last_stage = None
    def __call__(self,stage,done,total):
        now = time.monotonic()
        if stage=='resource' and now-self.last<2:
            return
        if stage=='segments' and now-self.last<2 and done!=total:
            return
        self.last = now
        if stage=='resource':
            pct = f'{done/total:.1%}' if total else '大小未知'
            print(f'{self.label} 下载 {pct}，{done/1048576:.1f} MiB',flush=True)
        elif stage=='segments':
            print(f'{self.label} HLS 分片 {done}/{total}',flush=True)
        elif stage in ('mux','verify'):
            print(f'{self.label} '+('正在封装' if stage=='mux' else '正在校验时长、音视频流和首中尾解码'),flush=True)

def verified_existing(folder, task, identity, args):
    """Verify before adopting old line-based filenames; never trust mere existence."""
    dest = folder/f"{task['number']:03d}.mp4"
    if args.force:
        return None
    receipts = [dest.with_name(dest.name+'.verified.json')]
    receipts += [p for p in sorted(folder.glob('*.verified.json')) if p not in receipts]
    urls = {c['url'] for c in task['candidates']}
    for receipt_path in receipts:
        try:
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            episode_identity = receipt.get('episode_identity')
            if episode_identity!=identity and not (episode_identity is None and receipt.get('episode_url') in urls):
                continue
            file = receipt_path.with_name(receipt_path.name[:-len('.verified.json')])
            if not file.is_file() or digest(file)!=receipt['sha256']:
                continue
            audio = any(s.get('type')=='audio' for s in receipt['verification']['streams'])
            verification = verify_file(file,args.ffprobe,args.ffmpeg,receipt['verification']['duration'],audio)
            if file!=dest:
                if dest.exists():
                    # Keep any preexisting unknown file rather than overwrite it during migration.
                    backup = dest.with_name(dest.stem+'.unverified.'+str(time.time_ns())+'.mp4')
                    os.replace(dest,backup)
                os.replace(file,dest)
            receipt.update(episode_identity=identity,verification=verification)
            write_json(dest.with_name(dest.name+'.verified.json'),receipt)
            if receipt_path!=dest.with_name(dest.name+'.verified.json'):
                receipt_path.unlink()
            return {'status':'skipped','path':str(dest),'verification':verification,
                    'line':receipt.get('line'),'media_identity':receipt.get('media_identity')}
        except (OSError,ValueError,KeyError,DownloadError):
            continue
    return None

def check_episode_page(page, catalog, candidate, number):
    actual = PLAY.search(urlsplit(page['url']).path)
    wanted = PLAY.search(urlsplit(candidate['url']).path)
    if not actual or actual.groups()!=wanted.groups() or actual.group(1)!=catalog:
        raise DownloadError('播放页跳转到了不同条目/集数，拒绝串集')
    for player in page['players']:
        for key,expected in (('id',catalog),('sid',candidate['line']),('nid',candidate['route_number'])):
            if key in player and str(player[key])!=str(expected):
                raise DownloadError('播放器配置与所选条目/线路/集数不一致')
    matching = [e for g in page['lines'] for e in g['episodes'] if e['url']==candidate['url']]
    if matching and matching[0].get('episode_number') not in (None,number):
        raise DownloadError('当前页的实际集号与任务不一致，拒绝按线路序号猜测')

def download_season(args, initial, open_page, browser, client, folder):
    from media_resolver import resolve_media
    plan = season_plan(initial)
    folder = Path(folder).resolve()
    folder.mkdir(parents=True,exist_ok=True)
    season_key = plan['origin']+'/'+plan['catalog_id']
    state_path = folder/'season.json'
    if state_path.exists():
        old = json.loads(state_path.read_text(encoding='utf-8'))
        if old.get('season_key')!=season_key:
            raise DownloadError('同名目录已属于另一个季度/条目，拒绝覆盖；请用高级命令另选下载目录')
    lock_path = folder/'.season.lock'
    acquire_lock(lock_path)
    tasks = plan['tasks']
    report = {'title':initial['title'],'season':initial.get('season'),'season_key':season_key,
              'input_url':args.url,'started_at':datetime.now(timezone(timedelta(hours=8))).isoformat(),
              'save_directory':str(folder),'excluded':plan['excluded'],'preferred_line':plan['preferred_line'],
              'results':[{'episode':t['number'],'status':'pending','attempts':[]} for t in tasks]}
    def checkpoint(state='running'):
        rows = report['results']
        report['state'] = state
        report['counts'] = {'discovered':len(tasks),'downloaded':sum(r['status']=='downloaded' for r in rows),
                            'skipped':sum(r['status']=='skipped' for r in rows),'failed':sum(r['status']=='failed' for r in rows),
                            'remaining':sum(r['status'] in ('pending','downloading') for r in rows)}
        report['counts']['verified'] = report['counts']['downloaded']+report['counts']['skipped']
        write_json(state_path,report)
        write_json(folder/'last_run.json',report)
        write_json(Path(args.download_dir)/'last_run.json',report)
        if args.out:
            write_json(args.out,report)
    page, used_media = initial, {}
    print(f"动漫：{initial['title']} | 季度范围：{initial.get('season','当前条目')} | 条目：{plan['catalog_id']}",flush=True)
    print(f"发现 {len(tasks)} 集："+', '.join(str(t['number']) for t in tasks),flush=True)
    print(f'保存位置：{folder}\n优先当前页面线路；单线程下载，失败自动尝试其他线路中的同一集。',flush=True)
    checkpoint()
    try:
        for index,task in enumerate(tasks,1):
            row = report['results'][index-1]
            identity = f"{season_key}/{task['number']}"
            dest = folder/f"{task['number']:03d}.mp4"
            progress = EpisodeProgress(index,len(tasks),task['number'])
            existing = verified_existing(folder,task,identity,args)
            if existing:
                row.update(existing)
                if existing.get('media_identity'):
                    used_media[existing['media_identity']] = task['number']
                print(f'{progress.label} 已验证完整，跳过：{dest.name}',flush=True)
                checkpoint()
                continue
            row['status'] = 'downloading'
            checkpoint()
            for candidate in task['candidates']:
                if row['status']=='downloaded':
                    break
                for attempt in range(1,args.line_retries+1):
                    print(f"{progress.label} 线路 {candidate['line']} {candidate['line_name']}，尝试 {attempt}/{args.line_retries}",flush=True)
                    record = {'line':candidate['line'],'attempt':attempt}
                    try:
                        if page['url']!=candidate['url'] or attempt>1:
                            time.sleep(args.episode_interval)
                            page = open_page(candidate['url'],refresh=attempt>1)
                        check_episode_page(page,plan['catalog_id'],candidate,task['number'])
                        media = resolve_media(page,client,browser,args.media_wait)
                        media_id = media_identity(media['url'])
                        if media_id in used_media and used_media[media_id]!=task['number']:
                            raise DownloadError('解析地址已用于另一集，拒绝重复媒体或串集，尝试其他线路')
                        result = download_media(media,dest,client,args.ffmpeg,args.ffprobe,args.force,args.process_timeout,progress)
                        receipt_path = dest.with_name(dest.name+'.verified.json')
                        receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
                        receipt.update(episode_identity=identity,episode_url=candidate['url'],line=candidate['line'],media_identity=media_id)
                        write_json(receipt_path,receipt)
                        used_media[media_id] = task['number']
                        row.update(result,status='downloaded',line=candidate['line'],media_identity=media_id)
                        record['status'] = 'passed'
                        row['attempts'].append(record)
                        print(f"{progress.label} 完成 {dest.name}，{result['verification']['duration']:.2f} 秒",flush=True)
                        break
                    except Exception as e:
                        reason = str(e) if isinstance(e,DownloadError) else f'{type(e).__name__}（浏览器或本地处理失败）'
                        record.update(status='failed',reason=reason)
                        row['attempts'].append(record)
                        print(f'{progress.label} 本次失败：{reason}',flush=True)
                        checkpoint()
            if row['status']!='downloaded':
                row['status'] = 'failed'
                row['reason'] = '已重试可用线路仍失败；下次运行会重新尝试'
                write_json(dest.with_name(dest.name+'.failed.json'),row)
                print(f'{progress.label} 失败已记录，继续其他集',flush=True)
            checkpoint()
        checkpoint('complete' if report['counts']['failed']==0 else 'incomplete')
        counts = report['counts']
        print(f"[统计] 发现 {counts['discovered']}，新下载 {counts['downloaded']}，跳过 {counts['skipped']}，失败 {counts['failed']}，已验证 {counts['verified']}",flush=True)
        print('[整部下载完成]' if counts['verified']==counts['discovered'] else '[尚未全部完成] 请重跑同一命令继续失败集数',flush=True)
        return 0 if counts['verified']==counts['discovered'] else 2
    except BaseException:
        checkpoint('interrupted')
        raise
    finally:
        lock_path.unlink(missing_ok=True)
