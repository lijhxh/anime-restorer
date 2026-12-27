"""Real GPU integration checks; writes only project test-results and job caches."""
import json
import math
import os
import sys
import tempfile
import time
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from PIL import Image, ImageDraw
from fastapi.testclient import TestClient
from restore.config import DATA, ENGINE, ffmpeg, ffprobe
from restore.media import dimensions, probe, run, fingerprint
from restore.engine import environment, engine_signature, validate_segment
from restore.store import Store
from restore.worker import Worker, need_space, SpaceError, read_frame
from restore import worker as worker_module

OUT = ROOT / 'test-results'
OUT.mkdir(exist_ok=True)
ENV = environment()
REPORT = json.loads((OUT / 'verification.json').read_text(encoding='utf-8')) if (OUT / 'verification.json').exists() else []

def record(name, **data):
    REPORT.append({'test': name, **data})
    print(json.dumps(REPORT[-1], ensure_ascii=False), flush=True)
    (OUT / 'verification.json').write_text(json.dumps(REPORT, ensure_ascii=False, indent=2), encoding='utf-8')

def make_task(store, path, resolution='custom', edge=128, mode='balanced', preview=False):
    media = probe(path)
    return store.add({'media': media, 'settings': {'resolution': resolution, 'custom_edge': edge, 'mode': mode, 'preview_start': 0},
                      'target': dimensions(media['width'], media['height'], resolution, edge, media['kind']=='video'),
                      'preview': preview, 'output_dir': str(OUT), 'encoder': ENV['encoder'], 'engine_signature': engine_signature(mode)})

class Checks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = Store(OUT / ('verify-' + str(time.time_ns()) + '.sqlite3'))
        cls.worker = Worker(cls.store, ENV)
        cls.image = OUT / '透明 测试.png'
        im = Image.new('RGBA', (96, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(im)
        draw.rectangle((8, 8, 87, 55), fill=(70, 160, 210, 220), outline=(255, 210, 70, 255), width=2)
        draw.line((12, 50, 80, 12), fill=(255, 255, 255, 255), width=2)
        im.save(cls.image)

    def process(self, task):
        self.store.update(task['id'], state='running')
        start = time.monotonic()
        self.worker.process(self.store.get(task['id']))
        result = self.store.get(task['id'])
        self.assertEqual(result['state'], 'completed', result['message'])
        self.assertTrue(Path(result['output']).is_file())
        return result, round(time.monotonic() - start, 2)

    def test_01_dimensions(self):
        for preset, expected in [('1080p',[1920,1080]),('1440p',[2560,1440]),('4k',[3840,2160]),('original',[640,360])]:
            self.assertEqual(dimensions(640,360,preset,video=True),expected)
        self.assertEqual(dimensions(300,400,'4k'),[2880,3840])
        self.assertEqual(dimensions(1920,800,'1080p',video=True),[1920,800])
        self.assertEqual(dimensions(96,64,'custom',65,True),[66,44])
        with self.assertRaises(ValueError): dimensions(10,10,'custom',9000)
        record('尺寸及输入边界', status='passed')

    def test_02_images_real_gpu(self):
        for preset, edge in [('original',None),('1080p',None),('1440p',None),('4k',None),('custom',320)]:
            task = make_task(self.store,self.image,preset,edge)
            result,seconds=self.process(task)
            with Image.open(result['output']) as im:
                self.assertEqual(list(im.size),task['target'])
                self.assertEqual(im.mode,'RGBA')
                self.assertEqual(im.getpixel((0,0))[3],0)
            record('真实 GPU 图片修复',resolution=preset,target=task['target'],seconds=seconds)
        for mode in ['detailed','game']:
            result,seconds=self.process(make_task(self.store,self.image,edge=128,mode=mode))
            record('真实 GPU 模型',mode=mode,seconds=seconds)

    def test_03_api_and_failures(self):
        from restore.api import app, SESSION
        client=TestClient(app,base_url='http://127.0.0.1')
        self.assertEqual(client.get('/').status_code,200)
        self.assertEqual(client.post('/api/media/analyze',json={'paths':[str(self.image)]}).status_code,403)
        self.assertEqual(client.get('/',headers={'Host':'evil.example'}).status_code,403)
        headers={'X-Session-Token':SESSION}
        self.assertEqual(client.post('/api/media/analyze',headers={**headers,'Origin':'https://example.com'},json={'paths':[str(self.image)]}).status_code,403)
        media=client.post('/api/media/analyze',headers=headers,json={'paths':[str(self.image)]}).json()['media'][0]
        self.assertEqual(client.get(f"/api/media/{media['id']}/thumbnail").status_code,200)
        self.assertEqual(client.post('/api/tasks',headers=headers,json={'media_ids':[media['id']],'resolution':'custom','custom_edge':99999}).status_code,400)
        with patch('restore.worker.shutil.disk_usage',return_value=type('Usage',(),{'free':0})()):
            with self.assertRaises(SpaceError): need_space(OUT,100)
        task=make_task(self.store,self.image)
        self.store.update(task['id'],state='running')
        self.store.recover()
        self.assertEqual(self.store.get(task['id'])['state'],'paused')
        self.worker.control(task['id'],'cancel')
        self.assertEqual(self.store.get(task['id'])['state'],'cancelled')
        self.worker.control(task['id'],'resume')
        self.assertEqual(self.store.get(task['id'])['state'],'queued')
        self.store.update(task['id'],engine_signature='wrong')
        with self.assertRaisesRegex(ValueError,'版本'):
            self.worker.process(self.store.get(task['id']))
        record('API、跨站隔离、磁盘不足、恢复与模型变更',status='passed')

    def test_08_gpu_retry_and_orientation(self):
        from restore import engine as engine_module
        source=OUT/'旋转照片.jpg'
        exif=Image.Exif()
        exif[274]=6
        Image.new('RGB',(96,64),(60,150,210)).save(source,exif=exif)
        self.assertEqual([probe(source)['width'],probe(source)['height']],[64,96])
        original=engine_module.subprocess.Popen
        attempted=[]
        def simulate_first_oom(args,**kwargs):
            if str(args[0]).endswith('realesrgan-ncnn-vulkan.exe'):
                tile=args[args.index('-t')+1]
                attempted.append(tile)
                if tile=='128':
                    kwargs['stderr'].write(b'vkAllocateMemory failed: out of memory\n')
                    kwargs['stderr'].flush()
                    return type('FailedProcess',(),{'returncode':1,'poll':lambda self:1})()
            return original(args,**kwargs)
        with patch.object(engine_module.subprocess,'Popen',side_effect=simulate_first_oom):
            result,seconds=self.process(make_task(self.store,source,edge=192))
        self.assertEqual(attempted,['128','64'])
        with Image.open(result['output']) as image:
            self.assertEqual(image.size,(128,192))
        record('显存失败后减小分块重试、EXIF 方向',status='passed',seconds=seconds)

    def test_09_audio_longer_than_video_and_video_color(self):
        source=OUT/'音频长于画面.mkv'
        run([ffmpeg(),'-y','-v','error','-f','lavfi','-i','testsrc2=s=96x64:r=24:d=1',
             '-f','lavfi','-i','sine=frequency=440:sample_rate=48000:duration=3',
             '-map','0:v','-map','1:a','-c:v','libx264','-c:a','aac',source])
        self.assertGreater(probe(source)['duration'],2)
        result,seconds=self.process(make_task(self.store,source,edge=65))
        self.assertEqual(result['frames_done'],24)
        self.assertEqual(result['target'],[66,44])
        self.assertLess(probe(result['output'])['duration'],1.1)
        encoded=json.loads(run([ffprobe(),'-v','error','-select_streams','v:0','-show_entries',
                               'stream=color_space,color_range','-of','json',result['output']]).stdout)['streams'][0]
        self.assertEqual(encoded['color_space'],'bt709')
        self.assertEqual(encoded['color_range'],'tv')
        record('MKV 音轨长于视频、奇数自定义尺寸、BT709 编码',status='passed',seconds=seconds)

    def fixture(self, name, fps='24000/1001',duration='2',audio=True):
        path=OUT/name
        args=[ffmpeg(),'-y','-v','error','-f','lavfi','-i',f'testsrc2=s=96x64:r={fps}']
        if audio:
            args+=['-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-f','lavfi','-i','sine=frequency=880:sample_rate=48000','-map','0:v','-map','1:a','-map','2:a']
        args+=['-t',duration,'-c:v','libx264','-pix_fmt','yuv420p']
        if audio: args+=['-c:a','aac','-metadata:s:a:0','language=zho','-metadata:s:a:1','language=eng']
        run(args+[path])
        return path

    def test_04_segment_resume_and_audio(self):
        path=self.fixture('分段与音轨.mp4',duration='2.1')
        task=make_task(self.store,path,edge=128)
        self.store.update(task['id'],state='running')
        checkpoint=self.worker.checkpoint
        def interrupt(task_id):
            current=self.store.get(task_id)
            if current['frames_done']>=12:
                self.store.update(task_id,state='pausing')
            return checkpoint(task_id)
        with patch.object(worker_module,'MAX_CHUNK_FRAMES',12),patch.object(self.worker,'checkpoint',side_effect=interrupt):
            self.worker.process(self.store.get(task['id']))
        paused=self.store.get(task['id'])
        self.assertEqual(paused['state'],'paused')
        first=DATA/'jobs'/task['id']/paused['segments'][0]['name']
        before=fingerprint(first)
        self.worker.control(task['id'],'resume')
        with patch.object(worker_module,'MAX_CHUNK_FRAMES',12):
            result,seconds=self.process(self.store.get(task['id']))
        self.assertEqual(before,fingerprint(first))
        metadata=probe(result['output'])
        self.assertEqual(len(metadata['audio']),2)
        self.assertEqual([x['language'] for x in metadata['audio']],['zho','eng'])
        self.assertLess(abs(metadata['duration']-probe(path)['duration']),1/float(Fraction(metadata['fps']))+.001)
        # Identical deterministic frame selection: compare resumed and uninterrupted frame hashes.
        other=make_task(self.store,path,edge=128)
        with patch.object(worker_module,'MAX_CHUNK_FRAMES',12):
            whole,_=self.process(other)
        def hashes(path):
            return run([ffmpeg(),'-v','error','-i',path,'-map','0:v','-f','framemd5','-']).stdout
        self.assertEqual(hashes(result['output']),hashes(whole['output']))
        record('分段续跑、帧一致性、双音轨和音画时长',status='passed',frames=result['frames_done'],segments=len(result['segments']),seconds=seconds)

    def test_05_rates_vfr_and_missing_audio(self):
        for fps in ['30000/1001','60']:
            path=self.fixture('fps-'+fps.replace('/','-')+'.mp4',fps=fps,duration='0.5',audio=False)
            result,seconds=self.process(make_task(self.store,path,edge=96))
            self.assertEqual(probe(result['output'])['audio'],[])
            self.assertEqual(Fraction(probe(result['output'])['fps']),Fraction(fps))
            record('帧率与无音轨',fps=fps,seconds=seconds)
        vfr=OUT/'vfr.mkv'
        run([ffmpeg(),'-y','-v','error','-f','lavfi','-i','testsrc2=s=96x64:r=30',
             '-vf',"select='if(lt(t,0.5),1,not(mod(n,3)))'",'-t','1.5','-fps_mode','vfr','-c:v','libx264',vfr])
        result,seconds=self.process(make_task(self.store,vfr,edge=96))
        self.assertTrue(Path(result['output']).exists())
        record('可变帧率输入',status='passed',frames=result['frames_done'],seconds=seconds)

    def test_06_real_anime_preview(self):
        path=ENGINE.parent/'onepiece_demo.mp4'
        result,seconds=self.process(make_task(self.store,path,'4k',preview=True))
        self.assertEqual(result['target'],[3840,2880])
        record('官方动漫片段真实 4K 预览',status='passed',seconds=seconds,output=result['output'],frames=result['frames_done'])

    @unittest.skipUnless('--long' in sys.argv,'Use --long to run the >30 minute fixture')
    def test_07_long_video(self):
        path=self.fixture('长视频31分钟.mp4',fps='1',duration='1860',audio=True)
        result,seconds=self.process(make_task(self.store,path,'original'))
        metadata=probe(result['output'])
        self.assertEqual(result['frames_done'],1860)
        self.assertEqual(len(metadata['audio']),2)
        self.assertLess(abs(metadata['duration']-1860),.1)
        record('31 分钟视频完整处理（96×64、1fps 合成素材）',status='passed',seconds=seconds,frames=result['frames_done'],segments=len(result['segments']))

if __name__=='__main__':
    # Preserve the long-test flag for the class decorator, remove before unittest parsing.
    sys.argv=[x for x in sys.argv if x!='--long']
    unittest.main(verbosity=2)
