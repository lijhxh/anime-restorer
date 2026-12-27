"""Process-local adapters to the original CLI; no crawler source is edited."""
from __future__ import annotations
import argparse
import importlib.util
import json
import sys
from pathlib import Path

INTEGRATION_ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(INTEGRATION_ROOT))
from integration.common import read_json, write_json

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--request',required=True)
    request=read_json(parser.parse_args().request)
    project=Path(request['project'])
    sys.path.insert(0,str(project))
    import m3u8_download as media
    import season_download as season
    from net import DownloadError
    spec=importlib.util.spec_from_file_location('crawler_original_cli',project/'main.py')
    cli=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    policy=request['subtitle_policy']
    allow_loss=request.get('allow_stream_loss',False)
    warnings=[]
    old_run,old_playlist=media.run_media,media.playlist_text
    old_download,old_existing,old_season=season.download_media,season.verified_existing,season.download_season
    stream_policy={'version':1,'subtitle_policy':policy,'allow_stream_loss':allow_loss}
    def playlist(response):
        text=old_playlist(response)
        groups={}
        extra_subs=False
        for line in text.splitlines():
            if line.startswith('#EXT-X-MEDIA:'):
                attrs=media.attributes(line)
                kind=media.attr_value(attrs,'TYPE')
                group=media.attr_value(attrs,'GROUP-ID')
                if kind=='AUDIO':
                    groups[group]=groups.get(group,0)+1
                if kind in ('SUBTITLES','CLOSED-CAPTIONS'):
                    extra_subs=True
        if any(count>1 for count in groups.values()) or extra_subs:
            message='原下载器无法保存 HLS 多语言音轨/独立字幕；默认拒绝丢失，请使用本地完整视频，或显式允许流丢失'
            if not allow_loss:
                raise DownloadError(message)
            warnings.append(message)
            print('[音轨/字幕限制]',message,flush=True)
        return text
    def run(args,timeout):
        # Only the downloader's final remux command, not probes or decoder checks.
        args=list(args)
        if '-c' in args and 'copy' in args and '0:a:0?' in args:
            source=args[args.index('-i')+1]
            source_raw=json.loads(old_run([media.binary('ffprobe',request.get('options',{}).get('ffprobe')),'-v','error',
                                         '-protocol_whitelist','file,crypto,data','-allowed_extensions','ALL',
                                         '-show_streams','-of','json',source],60))
            subtitles=[s for s in source_raw['streams'] if s['codec_type']=='subtitle']
            attachments=[s for s in source_raw['streams'] if s['codec_type']=='attachment']
            if policy=='preserve' and (attachments or any(s['codec_name']!='mov_text' for s in subtitles)):
                message='下载入口目前封装 MP4，当前字幕/附件无法无损保存；默认停止，可改用本地 MKV 或显式 subtitle_policy=drop'
                if not allow_loss:
                    raise DownloadError(message)
                warnings.append(message)
                print('[音轨/字幕限制]',message,flush=True)
            args[args.index('0:a:0?')]='0:a?'
            if subtitles and policy=='preserve' and not attachments and all(s['codec_name']=='mov_text' for s in subtitles):
                args[-1:-1]=['-map','0:s?']
            args[-1:-1]=['-map_metadata','0']
        return old_run(args,timeout)
    def download(*args,**kwargs):
        args=list(args)
        dest=Path(args[1])
        try:
            prior=read_json(dest.with_name(dest.name+'.verified.json'))
        except (OSError,ValueError):
            prior={}
        if dest.exists() and prior.get('integration_stream_policy')!=stream_policy:
            import shutil
            from integration.common import digest
            backup=dest.with_name(dest.stem+'.previous-'+digest(dest)[:12]+dest.suffix)
            if not backup.exists():
                shutil.copy2(dest,backup)
            args[5]=True
        result=old_download(*args,**kwargs)
        path=Path(result['path'])
        receipt_path=path.with_name(path.name+'.verified.json')
        receipt=read_json(receipt_path)
        receipt['integration_stream_policy']=stream_policy
        receipt['stream_warnings']=list(dict.fromkeys(warnings))
        write_json(receipt_path,receipt)
        return result
    def existing(folder,task,identity,args):
        path=Path(folder)/f"{task['number']:03d}.mp4.verified.json"
        try:
            if read_json(path).get('integration_stream_policy')!=stream_policy:
                return None
        except (OSError,ValueError):
            return None
        return old_existing(folder,task,identity,args)
    def whole(args,page,open_page,browser,client,folder):
        plan=season.season_plan(page)
        write_json(request['plan'],{'title':page['title'],'season':page.get('season'),
                                    'url':args.url,**plan,'warnings':warnings})
        return old_season(args,page,open_page,browser,client,folder)
    media.run_media,media.playlist_text=run,playlist
    season.download_media,season.verified_existing,season.download_season=download,existing,whole
    args=['season','--url',request['url'],'--download-dir',request['download_dir'],'--out',request['report']]
    for name,value in request.get('options',{}).items():
        if isinstance(value,bool):
            if value:
                args.append('--'+name.replace('_','-'))
        elif value is not None:
            args.extend(['--'+name.replace('_','-'),str(value)])
    try:
        return cli.main(args)
    finally:
        if Path(request['plan']).is_file():
            plan=read_json(request['plan'])
            plan['warnings']=list(dict.fromkeys(warnings))
            write_json(request['plan'],plan)

if __name__=='__main__':
    raise SystemExit(main())
