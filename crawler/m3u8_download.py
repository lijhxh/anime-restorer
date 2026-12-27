"""Validated HLS/MP4 downloads: scoped HTTP, resumable staging, local FFmpeg."""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urljoin
from net import Client, DownloadError, load_cookies, acquire_lock

def write_json(path, value):
    path = Path(path)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)

def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()

def binary(name, explicit=None):
    value = explicit or shutil.which(name)
    if not value or not Path(value).is_file():
        raise DownloadError(f'缺少 {name}，请加入 PATH 或指定路径')
    return str(value)

def run_media(args, timeout):
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise DownloadError('FFmpeg/FFprobe 超时；保留临时文件，可重新运行') from None
    if p.returncode:
        raise DownloadError('FFmpeg/FFprobe 处理失败（退出码 %d），请检查源媒体与格式支持' % p.returncode)
    return p.stdout

def probe_file(path, ffprobe=None, timeout=60):
    raw = run_media([binary('ffprobe', ffprobe), '-v', 'error', '-show_format', '-show_streams',
                     '-of', 'json', str(Path(path).resolve())], timeout)
    try:
        info = json.loads(raw)
        duration = float(info.get('format', {}).get('duration', 0))
    except (ValueError, TypeError):
        raise DownloadError('FFprobe 未返回有效媒体信息') from None
    if not math.isfinite(duration) or duration <= 0 or not any(s.get('codec_type') == 'video' for s in info.get('streams', [])):
        raise DownloadError('成品没有有效的视频流或时长')
    return info

def verify_file(path, ffprobe=None, ffmpeg=None, expected_duration=None, require_audio=False):
    info = probe_file(path, ffprobe)
    duration, streams = float(info['format']['duration']), info['streams']
    if require_audio and not any(s.get('codec_type') == 'audio' for s in streams):
        raise DownloadError('成品缺少预期音频流')
    if expected_duration and abs(duration-expected_duration) > max(1., min(3., expected_duration*.02)):
        raise DownloadError(f'成品时长不完整：预期 {expected_duration:.2f}s，实际 {duration:.2f}s')
    ffmpeg = binary('ffmpeg', ffmpeg)
    for start in sorted(set([0, max(0, duration/2-2), max(0, duration-5)])):
        run_media([ffmpeg, '-v', 'error', '-nostdin', '-xerror', '-err_detect', 'explode',
                   '-ss', str(start), '-i', str(Path(path).resolve()), '-t', '5',
                   '-map', '0:v:0', '-map', '0:a:0?', '-f', 'null', '-'], 90)
    return {'duration':duration, 'size':Path(path).stat().st_size,
            'streams':[{'type':s.get('codec_type'),'codec':s.get('codec_name'),
                        'width':s.get('width'),'height':s.get('height')} for s in streams],
            'sample_decode':'beginning/middle/end passed'}

def attributes(line):
    return dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.split(':',1)[-1]))

def attr_value(attrs, name, default=''):
    return attrs.get(name, default).strip('"')

def parse_master(text, base):
    out, current = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('#EXT-X-STREAM-INF:'):
            current = attributes(line)
        elif line and not line.startswith('#') and current is not None:
            try:
                bandwidth = int(attr_value(current,'BANDWIDTH','0'))
            except ValueError:
                raise DownloadError('HLS 码率属性无效') from None
            out.append({'bandwidth':bandwidth,'resolution':attr_value(current,'RESOLUTION'),
                        'audio':attr_value(current,'AUDIO'),'url':urljoin(base,line)})
            current = None
    def quality(v):
        resolution = re.fullmatch(r'(\d+)[xX](\d+)',v['resolution'])
        area = int(resolution[1])*int(resolution[2]) if resolution else 0
        return -area,-v['bandwidth']
    return sorted(out,key=quality)

def playlist_text(response):
    try:
        text = response.content.decode('utf-8-sig').strip()
    except UnicodeError:
        raise DownloadError('响应不是 UTF-8 HLS 播放列表') from None
    if not text.startswith('#EXTM3U') or text.splitlines()[0].strip() != '#EXTM3U':
        raise DownloadError('响应不是 HLS 播放列表，拒绝下载错误页')
    return text

class Stager:
    def __init__(self, client, folder, referer, progress=None):
        self.client,self.folder,self.referer = client,Path(folder),referer
        self.folder.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.folder/'cache.json'
        try:
            self.cache = json.loads(self.manifest_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            self.cache = {}
        self.count = 0
        self.progress = progress

    def resource(self, url, suffix='.bin', byte_range=None, key=False, extra_headers=None):
        token = hashlib.sha256((url+str(byte_range)).encode()).hexdigest()
        dest = self.folder/(token+suffix)
        record = self.cache.get(token,{})
        if dest.is_file() and dest.stat().st_size == record.get('size') and digest(dest) == record.get('sha256'):
            if self.progress:
                self.progress('resource',record['size'],record['size'])
            return dest.name
        headers = dict(extra_headers or {})
        if byte_range:
            start,length = byte_range
            headers['Range'] = f'bytes={start}-{start+length-1}'
        tmp = dest.with_name(dest.name+'.part')
        progress = (lambda done,total:self.progress('resource',done,total)) if self.progress else None
        r = self.client.get(url,self.referer,headers,target=tmp,max_bytes=10*1024*1024*1024,progress=progress)
        size = tmp.stat().st_size
        with tmp.open('rb') as f:
            data = f.read(512)
        if byte_range:
            start,length = byte_range
            if r.status_code != 206 or not r.headers.get('Content-Range','').startswith(f'bytes {start}-{start+length-1}/') or size != length:
                raise DownloadError('服务器没有正确返回 HLS 字节范围')
        elif r.status_code==206:
            cr = re.fullmatch(r'bytes 0-(\d+)/(\d+)',r.headers.get('Content-Range',''))
            if not cr or int(cr.group(1))+1!=int(cr.group(2)) or size!=int(cr.group(2)):
                raise DownloadError('服务器只返回了部分视频，拒绝生成截断成品')
        if not data or (key and size != 16):
            raise DownloadError('资源为空或 AES-128 密钥长度错误')
        if not key and (data.lstrip().lower().startswith((b'<!doctype',b'<html',b'<script')) or 'text/html' in r.headers.get('Content-Type','').lower()):
            raise DownloadError('视频资源返回了 HTML 错误页')
        os.replace(tmp,dest)
        self.cache[token] = {'size':size,'sha256':digest(dest)}
        write_json(self.manifest_path,self.cache)
        self.count += 1
        if self.count % 20 == 0:
            print(f'[下载] 已缓存 {self.count} 个资源',flush=True)
        return dest.name

    def stage(self, url, name='index.m3u8', depth=0):
        if depth > 3:
            raise DownloadError('HLS 嵌套播放列表过深')
        r = self.client.get(url,self.referer,max_bytes=8*1024*1024)
        text,base = playlist_text(r),r.url
        if '#EXT-X-SESSION-KEY:' in text:
            raise DownloadError('HLS SESSION-KEY 暂不支持')
        if '#EXT-X-STREAM-INF:' in text:
            variants = parse_master(text,base)
            if not variants:
                raise DownloadError('多码率 HLS 中没有可用线路')
            last_error = ''
            for chosen in variants:
                try:
                    video,duration,has_audio = self.stage(chosen['url'],f'video_{depth+1}.m3u8',depth+1)
                    audios = [attributes(l) for l in text.splitlines() if l.startswith('#EXT-X-MEDIA:')]
                    audios = [a for a in audios if attr_value(a,'TYPE')=='AUDIO' and attr_value(a,'GROUP-ID')==chosen['audio'] and attr_value(a,'URI')]
                    if audios:
                        selected = next((a for a in audios if attr_value(a,'DEFAULT')=='YES'),audios[0])
                        audio,audio_duration,_ = self.stage(urljoin(base,attr_value(selected,'URI')),f'audio_{depth+1}.m3u8',depth+1)
                        if abs(audio_duration-duration)>max(3,duration*.02):
                            raise DownloadError('独立音轨和视频时长不一致')
                        group = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="audio",DEFAULT=YES,AUTOSELECT=YES,URI="%s"' % audio
                        local = f'#EXTM3U\n{group}\n#EXT-X-STREAM-INF:BANDWIDTH={chosen["bandwidth"]},AUDIO="audio"\n{video}\n'
                        has_audio = True
                    else:
                        local = f'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH={chosen["bandwidth"]}\n{video}\n'
                    (self.folder/name).write_text(local,encoding='utf-8')
                    return name,duration,has_audio
                except DownloadError as e:
                    last_error = str(e)
                    print('[HLS] 当前清晰度不可用，尝试下一候选',flush=True)
            raise DownloadError('HLS 清晰度全部不可用：'+last_error)
        if '#EXT-X-ENDLIST' not in text:
            raise DownloadError('直播或未结束的 HLS 暂不支持，拒绝生成截断成品')
        allowed = {'EXTM3U','EXTINF','EXT-X-VERSION','EXT-X-TARGETDURATION','EXT-X-MEDIA-SEQUENCE',
                   'EXT-X-DISCONTINUITY-SEQUENCE','EXT-X-ENDLIST','EXT-X-PLAYLIST-TYPE','EXT-X-KEY',
                   'EXT-X-MAP','EXT-X-BYTERANGE','EXT-X-DISCONTINUITY','EXT-X-PROGRAM-DATE-TIME',
                   'EXT-X-INDEPENDENT-SEGMENTS','EXT-X-DATERANGE','EXT-X-ALLOW-CACHE'}
        total_segments = sum(1 for l in text.splitlines() if l.strip() and not l.strip().startswith('#'))
        lines,duration,segments = [],0.,0
        pending_duration = pending_range = None
        previous_url = previous_end = None
        encryption,iv = False,''
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            tag = line[1:].split(':',1)[0] if line.startswith('#') else ''
            if line.startswith('#EXT') and tag not in allowed:
                raise DownloadError(f'HLS 特性暂不支持：{tag}')
            if tag=='EXTINF':
                if pending_duration is not None:
                    raise DownloadError('HLS 分片缺少 URI')
                try:
                    pending_duration = float(line.split(':',1)[1].split(',')[0])
                except ValueError:
                    raise DownloadError('HLS 分片时长无效') from None
                if not math.isfinite(pending_duration) or pending_duration<=0:
                    raise DownloadError('HLS 分片时长必须大于 0')
            elif tag=='EXT-X-BYTERANGE':
                pending_range = line.split(':',1)[1]
                continue
            elif tag=='EXT-X-KEY':
                a = attributes(line)
                method = attr_value(a,'METHOD')
                if method not in ('NONE','AES-128') or attr_value(a,'KEYFORMAT','identity')!='identity':
                    raise DownloadError('DRM/SAMPLE-AES/非 identity 加密暂不支持')
                encryption,iv = method=='AES-128',attr_value(a,'IV')
                if encryption:
                    uri = attr_value(a,'URI')
                    if not uri:
                        raise DownloadError('AES-128 缺少密钥 URI')
                    key = self.resource(urljoin(base,uri),'.key',key=True)
                    line = re.sub(r'URI="[^"]*"',f'URI="{key}"',line)
            elif tag=='EXT-X-MAP':
                if encryption and not iv:
                    raise DownloadError('加密初始化片段必须指定 IV')
                a = attributes(line)
                uri = attr_value(a,'URI')
                if not uri:
                    raise DownloadError('初始化片段缺少 URI')
                br = self.parse_range(attr_value(a,'BYTERANGE'),None) if 'BYTERANGE' in a else None
                local = self.resource(urljoin(base,uri),'.mp4',br)
                line = f'#EXT-X-MAP:URI="{local}"'
            elif not line.startswith('#'):
                if pending_duration is None:
                    raise DownloadError('媒体 URI 缺少 EXTINF')
                media_url = urljoin(base,line)
                br = self.parse_range(pending_range,previous_end if previous_url==media_url else None) if pending_range else None
                line = self.resource(media_url,'.ts',br)
                duration += pending_duration
                pending_duration = pending_range = None
                previous_url,previous_end = media_url,(br[0]+br[1] if br else None)
                segments += 1
                if self.progress:
                    self.progress('segments',segments,total_segments)
            lines.append(line)
        if not segments or pending_duration is not None or pending_range is not None:
            raise DownloadError('HLS 播放列表为空或最后一个分片不完整')
        (self.folder/name).write_text('\n'.join(lines)+'\n',encoding='utf-8')
        return name,duration,False

    @staticmethod
    def parse_range(value, previous_end):
        try:
            pieces = value.split('@')
            length = int(pieces[0])
            start = int(pieces[1]) if len(pieces)==2 else previous_end
            if len(pieces)>2 or start is None or length<=0 or start<0:
                raise ValueError
            return start,length
        except (ValueError,TypeError):
            raise DownloadError('HLS 字节范围无效或隐式偏移没有前一同 URI 分片') from None

def download_media(media, out, client=None, ffmpeg=None, ffprobe=None, force=False, process_timeout=3600, progress=None):
    out = Path(out).resolve()
    out.parent.mkdir(parents=True,exist_ok=True)
    if out.suffix.lower() not in ('.mp4','.mkv','.ts'):
        raise DownloadError('输出扩展名必须为 .mp4/.mkv/.ts')
    ffmpeg,ffprobe = binary('ffmpeg',ffmpeg),binary('ffprobe',ffprobe)
    owned = client is None
    client = client or Client()
    identity = hashlib.sha256(media['url'].encode()).hexdigest()
    receipt_path = out.with_name(out.name+'.verified.json')
    lock_path = out.with_name(out.name+'.lock')
    try:
        acquire_lock(lock_path)
    except DownloadError:
        if owned:
            client.close()
        raise
    tmp = out.with_name(out.stem+'.partial'+out.suffix)
    folder = out.parent/'.parts'/identity
    try:
        if out.exists() and not force:
            try:
                receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
                if receipt['source_hash']==identity and receipt['sha256']==digest(out):
                    result = verify_file(out,ffprobe,ffmpeg,receipt['verification']['duration'])
                    return {'status':'skipped','path':str(out),'verification':result}
            except (OSError,ValueError,KeyError,DownloadError):
                pass
        stager = Stager(client,folder,media.get('referer'),progress)
        if force:
            stager.cache = {}
        if media['type']=='hls':
            name,expected,external_audio = stager.stage(media['url'])
            source = folder/name
        elif media['type']=='mp4':
            source = folder/stager.resource(media['url'],'.mp4',extra_headers=media.get('headers'))
            expected = float(probe_file(source,ffprobe)['format']['duration'])
            external_audio = False
        else:
            raise DownloadError('媒体类型暂不支持')
        source_info = json.loads(run_media([ffprobe,'-v','error','-protocol_whitelist','file,crypto,data',
                             '-allowed_extensions','ALL','-show_streams','-of','json',str(source)],60))
        require_audio = external_audio or any(s.get('codec_type')=='audio' for s in source_info.get('streams',[]))
        args = [ffmpeg,'-v','error','-nostdin','-y','-xerror','-protocol_whitelist','file,crypto,data']
        if media['type']=='hls':
            args += ['-allowed_extensions','ALL']
        args += ['-i',str(source),'-map','0:v:0','-map','0:a:0?','-c','copy']
        if out.suffix.lower()=='.mp4':
            args += ['-movflags','+faststart']
        if progress:
            progress('mux',0,None)
        run_media(args+[str(tmp)],process_timeout)
        if progress:
            progress('verify',0,None)
        verified = verify_file(tmp,ffprobe,ffmpeg,expected,require_audio)
        if media.get('expected_duration'):
            if abs(verified['duration']-media['expected_duration'])>max(3,media['expected_duration']*.01):
                raise DownloadError('媒体时长与当前播放器不一致，拒绝保存可能串集的文件')
        checksum = digest(tmp)
        os.replace(tmp,out)
        write_json(receipt_path,{'source_hash':identity,'sha256':checksum,'verification':verified})
        out.with_name(out.name+'.failed.json').unlink(missing_ok=True)
        return {'status':'downloaded','path':str(out),'verification':verified}
    except (Exception,KeyboardInterrupt) as e:
        if isinstance(e,DownloadError) and any(word in str(e) for word in ('FFmpeg','FFprobe','时长','音频流','视频流')):
            # Invalid media may have a correct byte hash; do not reuse it on retry.
            if folder.exists():
                write_json(folder/'cache.json',{})
        write_json(out.with_name(out.name+'.failed.json'),{'error_type':type(e).__name__,
                    'error':str(e) if isinstance(e,DownloadError) else '任务中断或本地处理失败','source_hash':identity})
        raise
    finally:
        lock_path.unlink(missing_ok=True)
        if owned:
            client.close()

def download(url, out, referer=None, workers=1, retries=3, probe_only=False, cookies=None, user_agent=None,
             timeout=30, ffmpeg=None, ffprobe=None, force=False):
    if workers!=1:
        raise DownloadError('当前版本按顺序缓存分片，--workers 只接受 1')
    kwargs = {'cookies':cookies,'timeout':timeout,'retries':retries}
    if user_agent:
        kwargs['user_agent'] = user_agent
    client = Client(**kwargs)
    try:
        if probe_only:
            r = client.get(url,referer)
            text = playlist_text(r)
            variants = parse_master(text,r.url)
            print(json.dumps([{'bandwidth':v['bandwidth'],'resolution':v['resolution']} for v in variants] or {'media_playlist':True},ensure_ascii=False))
            return 0
        result = download_media({'type':'hls','url':url,'referer':referer},out,client,ffmpeg,ffprobe,force)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    finally:
        client.close()

def main(argv=None):
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8',line_buffering=True)
    ap = argparse.ArgumentParser(description='经验证的 HLS 下载器（顺序缓存，FFmpeg 封装）')
    ap.add_argument('--url',required=True)
    ap.add_argument('--out',default='downloads/output.mp4')
    ap.add_argument('--referer')
    ap.add_argument('--cookies',help='带域名信息的浏览器 Cookie 数组')
    ap.add_argument('--user-agent')
    ap.add_argument('--workers',type=int,default=1)
    ap.add_argument('--retries',type=int,default=3)
    ap.add_argument('--timeout',type=float,default=30)
    ap.add_argument('--ffmpeg')
    ap.add_argument('--ffprobe')
    ap.add_argument('--probe',action='store_true')
    ap.add_argument('--force',action='store_true')
    args = ap.parse_args(argv)
    try:
        return download(args.url,args.out,args.referer,args.workers,args.retries,args.probe,
                        load_cookies(args.cookies),args.user_agent,args.timeout,args.ffmpeg,args.ffprobe,args.force)
    except DownloadError as e:
        print('[失败]',e)
        return 2

if __name__=='__main__':
    raise SystemExit(main())
