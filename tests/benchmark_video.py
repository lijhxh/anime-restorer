"""Compare legacy and optimized paths on a square-pixel 1920x1080 fixture."""
import json
import sys
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch
from PIL import Image

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from restore.config import ENGINE, ffmpeg
from restore.media import probe, run
from restore.engine import environment, engine_signature, encoder_args
from restore.store import Store
from restore import engine, worker as wm

def legacy_encode(enhanced,destination,count,target,fps,encoder):
    for path in sorted(enhanced.glob('*.png')):
        with Image.open(path) as image:
            resized=image.convert('RGB').resize(target,Image.Resampling.LANCZOS)
        resized.save(path,compress_level=1)
    run([ffmpeg(),'-y','-v','error','-nostdin','-framerate',str(fps),'-i',enhanced/'%08d.png',
         '-frames:v',str(count),*encoder_args(encoder),
         '-vf','scale=out_color_matrix=bt709:out_range=tv,format=yuv420p',
         '-pix_fmt','yuv420p','-video_track_timescale',str(fps.numerator),
         '-color_primaries','bt709','-color_trc','bt709','-colorspace','bt709','-color_range','tv',destination])

def main():
    with urllib.request.urlopen('http://127.0.0.1:8766/api/tasks') as response:
        assert not any(t['state'] in ('running','queued','pausing','cancelling') for t in json.load(response)), 'User task active; defer benchmark.'
    out=ROOT/'test-results'/'speed'
    out.mkdir(parents=True,exist_ok=True)
    source=out/'anime-1920x1080-square.mp4'
    if not source.exists():
        run([ffmpeg(),'-y','-v','error','-ss','2','-i',ENGINE.parent/'onepiece_demo.mp4',
             '-vf','scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1',
             '-frames:v','48','-an','-c:v','libx264','-crf','18',source])
    media=probe(source)
    assert [media['width'],media['height']]==[1920,1080],media
    env=environment()
    store=Store(out/'comparison-1080p.sqlite3')
    original_encode=wm.encode_video_segment
    original_popen=engine.subprocess.Popen
    reports=[]
    baseline_hashes=None
    for tag in ('baseline-1080p','optimized-1080p'):
        task=store.add({'media':media,'settings':{'resolution':'4k','custom_edge':3200,'mode':'balanced','preview_start':0},
                        'target':[3840,2160],'preview':False,'output_dir':str(out),'output_name':tag,
                        'encoder':env['encoder'],'engine_signature':engine_signature('balanced')})
        store.update(task['id'],state='running')
        def launch(args,**kwargs):
            args=list(args)
            if tag.startswith('baseline') and str(args[0])==str(ENGINE):args[args.index('-j')+1]='1:1:1'
            return original_popen(args,**kwargs)
        start=time.monotonic()
        with patch.object(wm,'encode_video_segment',legacy_encode if tag.startswith('baseline') else original_encode),patch.object(engine.subprocess,'Popen',side_effect=launch):
            wm.Worker(store,env).process(store.get(task['id']))
        elapsed=time.monotonic()-start
        result=store.get(task['id'])
        assert result['state']=='completed',result['message']
        hashes=run([ffmpeg(),'-v','error','-i',result['output'],'-map','0:v','-f','framemd5','-']).stdout
        if baseline_hashes is None:baseline_hashes=hashes
        report={'tag':tag,'seconds':elapsed,'frames':result['frames_done'],'source_size':[media['width'],media['height']],
                'target':result['target'],'output':result['output'],'identical_decoded_frames':hashes==baseline_hashes,'encoder':env['encoder']}
        assert report['identical_decoded_frames']
        reports.append(report)
        (out/f'{tag}.framemd5').write_bytes(hashes)
        print(json.dumps(report,ensure_ascii=False),flush=True)
        (out/'comparison-1080p.json').write_text(json.dumps(reports,ensure_ascii=False,indent=2),encoding='utf-8')
if __name__=='__main__':main()
