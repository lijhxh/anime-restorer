"""Runs only in the configured restoration interpreter. No second GPU worker."""
from __future__ import annotations
import argparse
import json
import math
import os
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from integration.common import PipelineError, digest, key, read_json, write_json
from restore.config import ENGINE, MODELS, MODEL_NAMES, NO_WINDOW, ffmpeg, ffprobe
from restore.engine import engine_signature, environment
from restore.media import probe, dimensions, concat_compatible
from restore.worker import manifest_entry

def run(args, timeout=7200):
    proc = subprocess.Popen([str(x) for x in args],stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,creationflags=NO_WINDOW)
    try:
        out,err = proc.communicate(timeout=timeout)
        if proc.returncode:
            raise PipelineError('FFmpeg/FFprobe 失败：'+err.decode('utf-8','replace')[-1800:])
        return out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

def timing(path):
    """Stream packet timestamps instead of loading a season of packets into memory."""
    cmd = [ffprobe(),'-v','error','-show_packets','-show_entries',
           'packet=stream_index,pts_time,dts_time,duration_time','-of','compact=p=0',str(path)]
    proc = subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=NO_WINDOW)
    result = {}
    try:
        for line in proc.stdout:
            fields = dict(p.split('=',1) for p in line.decode('utf-8','replace').strip().split('|') if '=' in p)
            if 'stream_index' not in fields:
                continue
            index = int(fields['stream_index'])
            state = result.setdefault(index,{'packets':0,'first':None,'end':None,'last_dts':None,'monotonic_dts':True})
            state['packets'] += 1
            try:
                pts = float(fields['pts_time'])
                duration = float(fields.get('duration_time','0'))
                if not math.isfinite(pts+duration):
                    raise PipelineError('媒体时间戳不是有限数')
                state['first'] = pts if state['first'] is None else min(state['first'],pts)
                state['end'] = pts+duration if state['end'] is None else max(state['end'],pts+duration)
            except (KeyError,ValueError):
                pass
            try:
                dts = float(fields['dts_time'])
                if state['last_dts'] is not None and dts < state['last_dts']-1e-6:
                    state['monotonic_dts'] = False
                state['last_dts'] = dts
            except (KeyError,ValueError):
                pass
        err = proc.stderr.read()
        if proc.wait():
            raise PipelineError('读取时间戳失败：'+err.decode('utf-8','replace')[-1000:])
        return {str(k):v for k,v in result.items()}
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()

def inspect(path):
    result = probe(path)
    if result['kind']!='video':
        raise PipelineError('统一流程只接收视频：'+str(path))
    raw = json.loads(run([ffprobe(),'-v','error','-show_streams','-show_format',
                         '-show_data_hash','sha256','-of','json',path],timeout=120))
    result['streams'] = raw['streams']
    result['subtitles'] = [s for s in raw['streams'] if s['codec_type']=='subtitle']
    result['attachments'] = [s for s in raw['streams'] if s['codec_type']=='attachment']
    result['timing'] = timing(path)
    video_timing = result['timing'].get(str(result['video_index']),{})
    if video_timing.get('end') is None or video_timing.get('first') is None:
        raise PipelineError('无法验证视频时间戳：'+str(path))
    result['duration'] = video_timing['end']-video_timing['first']
    if result['duration']<=0 or not video_timing['monotonic_dts']:
        raise PipelineError('视频时间戳无效或解码时间倒退：'+str(path))
    result['video_start'] = video_timing['first']
    result['container_duration'] = float(raw.get('format',{}).get('duration') or result['duration'])
    return result

def verify(request):
    info = inspect(request['path'])
    expect = request.get('expected',{})
    tolerance = expect.get('tolerance',max(.1,2/float(Fraction(info['fps']))))
    if expect.get('duration') is not None and abs(info['duration']-expect['duration'])>tolerance:
        raise PipelineError(f"画面时长不完整：预期 {expect['duration']:.6f}s，实际 {info['duration']:.6f}s")
    if expect.get('target') and [info['width'],info['height']] != expect['target']:
        raise PipelineError('输出尺寸不符')
    for field in ('audio','subtitles','attachments'):
        if field in expect and len(info[field])!=expect[field]:
            raise PipelineError(f'{field} 流数量不符：预期 {expect[field]}，实际 {len(info[field])}')
    expected_audio = expect.get('audio_metadata')
    if expected_audio:
        for actual,wanted in zip(info['audio'],expected_audio):
            if actual['language']!=wanted['language'] or actual['default']!=wanted['default']:
                raise PipelineError('音轨语言或默认轨标记未保留')
    for stream in info['streams']:
        if stream['codec_type'] not in ('video','audio'):
            continue
        packets = info['timing'].get(str(stream['index']),{})
        if not packets.get('monotonic_dts',False):
            raise PipelineError('输出音视频解码时间戳倒退或为空')
        if stream['codec_type']=='audio' and packets.get('end') is not None:
            if packets['end'] > info['video_start']+info['duration']+max(tolerance,.15):
                raise PipelineError('输出音频拖尾超过视频，可能造成拼接边界错位')
    base = [ffmpeg(),'-v','error','-xerror','-nostdin','-err_detect','explode']
    if request.get('full_decode'):
        run([*base,'-i',request['path'],'-map','0:v:0','-map','0:a?','-f','null','-'])
    else:
        points = [0,max(0,info['duration']/2-1),max(0,info['duration']-2)]
        for boundary in request.get('boundaries',[]):
            points.append(max(0,boundary-1))
        for start in sorted(set(points)):
            run([*base,'-ss',str(start),'-i',request['path'],'-t','2',
                 '-map','0:v:0','-map','0:a?','-f','null','-'],timeout=180)
    info['validation'] = {'packet_timestamps':'passed',
                          'decode':'full' if request.get('full_decode') else 'head/middle/tail/concat-boundaries'}
    return info

def track_keys(info):
    occurrences = {}
    result = []
    for track in info['audio']:
        lang = track['language']
        ordinal = occurrences.get(lang,0)
        occurrences[lang] = ordinal+1
        result.append(f'{lang}:{ordinal}')
    return result

def container(info, policy='preserve'):
    subtitles = info['subtitles'] if policy=='preserve' else []
    if subtitles and all(s['codec_name']=='mov_text' for s in subtitles):
        return 'mp4'
    return 'mkv' if subtitles or info['attachments'] else 'mp4'

def normalize(request):
    info = request['info']
    target, fps, audio_keys = request['target'],request['fps'],request['audio_keys']
    args = [ffmpeg(),'-y','-v','error','-xerror','-nostdin','-i',info['path']]
    own_keys = track_keys(info)
    missing = any(k not in own_keys for k in audio_keys)
    if missing:
        args += ['-f','lavfi','-i','anullsrc=channel_layout=stereo:sample_rate=48000']
    args += ['-map',f"0:{info['video_index']}"]
    for k in audio_keys:
        args += ['-map',f"0:{info['audio'][own_keys.index(k)]['index']}"] if k in own_keys else ['-map','1:a:0']
    if request['subtitle_policy']=='preserve':
        args += ['-map','0:s?','-map','0:t?']
    ratio = min(target[0]/info['width'],target[1]/info['height'])
    fit = [max(2,2*math.floor(x*ratio/2)) for x in (info['width'],info['height'])]
    args += ['-vf',f"scale={fit[0]}:{fit[1]},setsar=1,pad={target[0]}:{target[1]}:(ow-iw)/2:(oh-ih)/2,"
                     f'setpts=PTS-STARTPTS,fps={fps},format=yuv420p',
             '-c:v','libx264','-preset','fast','-crf',str(request.get('crf',18)),
             '-pix_fmt','yuv420p','-video_track_timescale','90000','-c:s','copy','-c:t','copy',
             '-t',f"{info['duration']:.9f}"]
    offset = info['video_start']-info.get('format_start_time',0)
    for index,k in enumerate(audio_keys):
        track_offset=offset if k in own_keys else 0
        args += [f'-c:a:{index}','aac',f'-ar:a:{index}','48000',f'-ac:a:{index}','2',
                 f'-filter:a:{index}',f'asetpts=PTS-({track_offset})/TB,aresample=async=1:first_pts=0,apad',
                 f'-metadata:s:a:{index}','language='+k.rsplit(':',1)[0],
                 f'-disposition:a:{index}','default' if index==request.get('default_audio',0) else '0']
    run([*args,request['output']])
    return inspect(request['output'])

def mux(request):
    info,processed = request['info'],request['processed']
    args = [ffmpeg(),'-y','-v','error','-xerror','-nostdin','-i',processed]
    if request.get('sources'):
        manifest = Path(request['output']).with_suffix('.concat.txt')
        manifest.write_text(''.join(f"file '{manifest_entry(i['path'])}'\nduration {i['duration']:.9f}\n"
                                    for i in request['sources']),encoding='utf-8')
        args += ['-f','concat','-safe','0','-i',manifest]
    else:
        offset = info['video_start']-info.get('format_start_time',0)
        args += ['-itsoffset',str(-offset),'-i',info['path']]
    args += ['-map','0:v:0','-map','0:a?']
    if request['subtitle_policy']=='preserve':
        args += ['-map','1:s?']
    # Attachments from the first source, already checked identical across episodes.
    if info['attachments']:
        args += ['-i',info['path'],'-map','2:t?']
    args += ['-c','copy','-map_metadata','1','-metadata:s:v:0','rotate=0',
             '-t',str(request['duration'])]
    for index,audio in enumerate(info['audio']):
        args += [f'-metadata:s:a:{index}','language='+audio['language'],
                 f'-disposition:a:{index}','default' if audio['default'] else '0']
    args += [request['output']]
    run(args)
    return inspect(request['output'])

def dispatch(request):
    action = request['action']
    if action=='doctor':
        env = environment()
        env.update(python=sys.executable,engine_path=str(ENGINE),models_path=str(MODELS),
                   ffmpeg=ffmpeg(),ffprobe=ffprobe(),
                   engine_signatures={m:engine_signature(m) for m in MODEL_NAMES})
        env['processing_revision'] = key({p.name:digest(p) for p in (Path(__file__).resolve().parents[1]/'restore').glob('*.py')})
        env['ffmpeg_signature']=digest(ffmpeg())
        return env
    if action=='inspect':
        return inspect(request['path'])
    if action=='verify':
        return verify(request)
    if action=='normalize':
        return normalize(request)
    if action=='mux':
        return mux(request)
    if action=='plan':
        clips=request['clips']
        fps = request.get('fps','max')
        fps = max(Fraction(c['fps']) for c in clips) if fps=='max' else Fraction(clips[0]['fps']) if fps=='first' else Fraction(str(fps))
        if not 1<=fps<=240:
            raise PipelineError('统一帧率必须在 1～240 fps 范围')
        target=request.get('target') or [clips[0]['width'],clips[0]['height']]
        if len(target)!=2 or any(not isinstance(n,int) or n<2 or n>8192 or n%2 for n in target):
            raise PipelineError('拼接尺寸必须为 2～8192 范围内的偶数宽高')
        audio_keys=list(dict.fromkeys(k for c in clips for k in track_keys(c)))
        streams_match = len({key([(a['language'],a['default'],a['codec'],a['channels']) for a in c['audio']]) for c in clips})==1
        return {'copy_compatible':concat_compatible(clips) and streams_match,
                'fps':str(fps),'target':target,'audio_keys':audio_keys,
                'default_audio':next((i for i,a in enumerate(clips[0]['audio']) if a['default']),0)}
    raise PipelineError('未知媒体操作 '+action)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--request',required=True)
    ap.add_argument('--result',required=True)
    args=ap.parse_args()
    try:
        result=dispatch(read_json(args.request))
        write_json(args.result,{'ok':True,'result':result})
        return 0
    except Exception as exc:
        write_json(args.result,{'ok':False,'error':str(exc)})
        print('[媒体处理失败]',str(exc),flush=True)
        return 2

if __name__=='__main__':
    raise SystemExit(main())
