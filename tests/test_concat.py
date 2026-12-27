"""Video joining: canvas maths, compatibility, real joins, reuse, and API validation."""
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from PIL import Image, ImageStat
from fastapi.testclient import TestClient
from restore import api as api_module
from restore.config import DATA, ffmpeg
from restore.media import concat_canvas, concat_compatible, concat_fps, probe, run
from restore.store import Store
from restore.worker import Worker, check_part, clean_work, concat_audio_tracks, manifest_entry, read_progress

def clip(path,size,rate,seconds,audio=True):
    args=[ffmpeg(),'-y','-v','error','-f','lavfi','-i',f'testsrc2=s={size}:r={rate}:d={seconds}']
    if audio:
        args+=['-f','lavfi','-i',f'sine=frequency=330:duration={seconds}','-c:a','aac','-ar','48000','-ac','2']
    else:
        args+=['-an']
    run([*args,'-c:v','libx264','-preset','ultrafast','-pix_fmt','yuv420p',
         '-video_track_timescale','90000',path])
    return path

def hashes(path):
    lines=run([ffmpeg(),'-v','error','-i',path,'-map','0:v','-f','framemd5','-']).stdout.decode().splitlines()
    return [line.split(',')[-1].strip() for line in lines if line and not line.startswith('#')]

def pattern(width=96,height=64,audio=None,vcodec='h264',pix='yuv420p',fps='24/1'):
    return {'kind':'video','width':width,'height':height,'fps':fps,'vcodec':vcodec,'pix_fmt':pix,
            'time_base':'1/90000','duration':1,'container_duration':1,'video_duration_known':True,
            'audio':[{'codec':'aac','channels':2,'sample_rate':'48000','time_base':'1/48000','duration':1}]*audio if audio is not None else []}

class HelperChecks(unittest.TestCase):
    def test_manifest_entries_and_progress(self):
        self.assertEqual(manifest_entry(r'D:\剧场 版\第一集.mp4'),'D:/剧场 版/第一集.mp4')
        self.assertEqual(manifest_entry("it's.mp4"),"it'\\''s.mp4")
        with tempfile.TemporaryDirectory(dir=ROOT/'test-results') as folder:
            path=Path(folder)/'p.progress'
            self.assertIsNone(read_progress(path))
            path.write_text('frame=10\nout_time=00:01:02.500000\nprogress=continue\n',encoding='utf-8')
            self.assertAlmostEqual(read_progress(path),62.5,places=3)
            path.write_text('out_time=00:00:00.000000\nprogress=end\n',encoding='utf-8')
            self.assertEqual(read_progress(path),0)

    def test_canvas_tracks_and_compatibility(self):
        self.assertEqual(concat_canvas([pattern(641,361,1),pattern(96,64,1)]),[642,362])
        self.assertEqual(concat_canvas([pattern(96,64,1),pattern(1920,1080,0)]),[96,64])
        with self.assertRaises(ValueError): concat_canvas([pattern(96,64,1)])
        with self.assertRaises(ValueError): concat_canvas([pattern(96,64,1),{'kind':'image'}])
        self.assertEqual(concat_fps([pattern(96,64,1,fps='24000/1001'),pattern(96,64,1,fps='30/1')]),Fraction(30))
        self.assertEqual(concat_audio_tracks([pattern(96,64,2),pattern(96,64,2)]),2)
        self.assertEqual(concat_audio_tracks([pattern(96,64,1),pattern(96,64,0)]),1)
        self.assertEqual(concat_audio_tracks([pattern(96,64,0),pattern(96,64,0)]),0)
        self.assertTrue(concat_compatible([pattern(96,64,2),pattern(96,64,2)]))
        for other in [pattern(96,64,1),pattern(64,64,2),pattern(96,64,2,vcodec='vp9'),
                      pattern(96,64,2,pix='yuv444p'),pattern(96,64,2,pix=None),pattern(96,64,2,fps='30/1')]:
            with self.subTest(other=other): self.assertFalse(concat_compatible([pattern(96,64,2),other]))

class ConcatChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT/'test-results').mkdir(exist_ok=True)
        cls.temp=tempfile.TemporaryDirectory(prefix='concat-',dir=ROOT/'test-results')
        cls.folder=Path(cls.temp.name)
        cls.out=cls.folder/'out'
        cls.out.mkdir()
        cls.store=Store(cls.folder/'tasks.sqlite3')
        cls.worker=Worker(cls.store,api_module.env)
        cls.first=clip(cls.folder/'first.mp4','96x64',12,1.0)
        cls.small=clip(cls.folder/'small.mp4','64x48',24,0.8)
        cls.mute=clip(cls.folder/'mute.mp4','96x64',12,0.5,audio=False)
        cls.twin=clip(cls.folder/'twin.mp4','96x64',12,0.5)
        cls.still=cls.folder/'still.png'
        Image.new('RGB',(48,32),(60,120,190)).save(cls.still)

    @classmethod
    def tearDownClass(cls):
        for task in cls.store.list():
            clean_work(DATA/'jobs'/task['id'])
        cls.temp.cleanup()

    def task(self,paths,method='encode',name=None):
        clips=[probe(path) for path in paths]
        return self.store.add({'kind':'concat','parts':[],
            'media':{'kind':'video','name':'拼接测试','path':'','fingerprint':{},'width':1,'height':1,
                     'duration':0,'fps':'0/1','audio':[],'warnings':[]},
            'clips':clips,'clip_count':len(clips),'target':concat_canvas(clips),
            'settings':{'method':method,'resolution':'original','custom_edge':None,'mode':'balanced','preview_start':0},
            'preview':False,'output_dir':str(self.out),'output_name':name,
            'encoder':api_module.env['encoder'],'engine_signature':None})

    def run_task(self,task):
        self.store.update(task['id'],state='running')
        self.worker.process(self.store.get(task['id']))
        result=self.store.get(task['id'])
        self.assertEqual(result['state'],'completed',result['message'])
        self.assertTrue(Path(result['output']).is_file())
        return result

    def test_mixed_sources_share_the_first_canvas(self):
        result=self.run_task(self.task([self.first,self.small,self.mute],name='混合素材'))
        output=Path(result['output'])
        self.assertEqual(output.name,'混合素材.mp4')
        info=probe(output)
        self.assertEqual([info['width'],info['height']],[96,64])
        self.assertEqual(info['vcodec'],'h264')
        self.assertEqual(len(info['audio']),1)
        self.assertAlmostEqual(info['duration'],2.3,delta=0.4)
        self.assertGreater(len(hashes(output)),30)
        self.assertEqual([x['source'] for x in result['parts']],['first.mp4','small.mp4','mute.mp4'])
        frame=self.folder/'frame.png'
        run([ffmpeg(),'-y','-v','error','-ss','1.3','-i',output,'-frames:v','1',frame])
        with Image.open(frame) as image:
            grey=image.convert('L')
            bar=ImageStat.Stat(grey.crop((0,0,5,64))).mean[0]
            middle=ImageStat.Stat(grey.crop((44,0,52,64))).mean[0]
        self.assertLess(bar,25,'4:3 片段应按比例缩放并补黑边')
        self.assertGreater(middle,40,'画布中间应保留真实画面')
        self.assertLess(bar,middle-20)

    def test_identical_encoding_is_joined_without_re_encoding(self):
        self.assertTrue(concat_compatible([probe(self.first),probe(self.twin)]))
        result=self.run_task(self.task([self.first,self.twin],method='smart',name='无损合并'))
        output=Path(result['output'])
        self.assertEqual(probe(output)['width'],96)
        self.assertEqual(hashes(output),hashes(self.first)+hashes(self.twin))

    def test_registered_parts_are_reused_on_resume(self):
        task=self.task([self.first,self.small],name='断点续跑')
        result=self.run_task(task)
        parts=[x['name'] for x in self.store.get(task['id'])['parts']]
        self.assertEqual(len(parts),2)
        work=DATA/'jobs'/task['id']
        self.assertEqual([check_part(work/name,result['target']) for name in parts],
                         [x['seconds'] for x in self.store.get(task['id'])['parts']])
        stamps={name:(work/name).stat().st_mtime_ns for name in parts}
        self.worker.process(self.store.get(task['id']))
        again=self.store.get(task['id'])
        self.assertEqual(again['state'],'completed',again['message'])
        self.assertEqual(Path(again['output']).name,'断点续跑 (2).mp4')
        self.assertEqual({name:(work/name).stat().st_mtime_ns for name in parts},stamps)

    def test_api_validation_and_joining_a_finished_task(self):
        source=self.run_task(self.task([self.first,self.small],name='API 素材'))
        client=TestClient(api_module.app,base_url='http://127.0.0.1')
        posted=lambda body: client.post('/api/concat',headers={'X-Session-Token':api_module.SESSION},json=body)
        missing=KeyError('素材不存在，请重新导入。')
        try:
            with patch.object(api_module,'store',self.store),patch.object(api_module,'get_media',side_effect=missing):
                self.assertEqual(posted({'clips':[{'task_id':source['id']}]}).status_code,422)
                self.assertEqual(posted({'clips':[{'task_id':source['id']}]*2,'method':'nope'}).status_code,400)
                self.assertEqual(posted({'clips':[{'media_id':'f'*32,'task_id':source['id']},
                                                  {'task_id':source['id']}]}).status_code,400)
                self.assertEqual(posted({'clips':[{'media_id':'f'*32},{'task_id':source['id']}]}).status_code,404)
                created=posted({'clips':[{'task_id':source['id']},{'task_id':source['id']}],
                                'output_dir':str(self.out),'output_name':'任务结果拼接'})
            self.assertEqual(created.status_code,200)
            task=created.json()
            self.assertEqual(task['state'],'queued')
            self.assertEqual((task['kind'],task['clip_count'],task['target'],task['parts']),
                             ('concat',2,[96,64],[]))
            self.assertEqual(task['clips'][0]['name'],Path(source['output']).name+' · 修复结果')
            with patch.object(api_module,'store',self.store),patch.object(api_module,'get_media',return_value=probe(self.still)):
                self.assertEqual(posted({'clips':[{'media_id':'f'*32},{'task_id':source['id']}]}).status_code,400)
            self.run_task(self.store.get(task['id']))
            done=self.store.get(task['id'])
            self.assertEqual(Path(done['output']).name,'任务结果拼接.mp4')
            self.assertAlmostEqual(probe(done['output'])['duration'],2*probe(source['output'])['duration'],delta=0.4)
            self.assertEqual(hashes(done['output']),hashes(source['output'])*2)
        finally:
            client.close()

    def test_preview_and_missing_files_are_refused(self):
        source=self.run_task(self.task([self.first,self.small],name='失效检查'))
        client=TestClient(api_module.app,base_url='http://127.0.0.1')
        posted=lambda body: client.post('/api/concat',headers={'X-Session-Token':api_module.SESSION},json=body)
        body={'clips':[{'task_id':source['id']},{'task_id':source['id']}],'output_dir':str(self.out)}
        try:
            with patch.object(api_module,'store',self.store):
                # A preview only holds a few seconds, so it must never pass as a clip.
                self.store.update(source['id'],preview=True)
                refused=posted(body)
                self.assertEqual(refused.status_code,400)
                self.assertIn('预览',refused.json()['detail'])
                self.store.update(source['id'],preview=False)
                moved=Path(source['output']).with_suffix('.moved')
                Path(source['output']).rename(moved)
                try:
                    refused=posted(body)
                    self.assertEqual(refused.status_code,400)
                    self.assertIn('结果文件仍在',refused.json()['detail'])
                    # A material whose file was deleted outside the app must be reported too.
                    stale=dict(probe(self.first),path=str(self.folder/'missing.mp4'))
                    with patch.object(api_module,'get_media',return_value=stale):
                        refused=posted({'clips':[{'media_id':'a'*32}]*2,'output_dir':str(self.out)})
                    self.assertEqual(refused.status_code,400)
                    self.assertIn('源文件已被移动或删除',refused.json()['detail'])
                finally:
                    moved.rename(source['output'])
                accepted=posted(body)
            self.assertEqual(accepted.status_code,200)
            task=accepted.json()
            self.assertEqual(task['clip_count'],2)
            self.run_task(self.store.get(task['id']))
        finally:
            client.close()

    def test_queue_reports_missing_files_and_removal(self):
        media=probe(self.first)
        media['path']=str(self.folder/'deleted.mp4')
        task=self.store.add({'media':media,'settings':{},'target':[96,64],'output_dir':str(self.out),
                             'preview':False,'output_name':None,'encoder':'libx264','engine_signature':None})
        client=TestClient(api_module.app,base_url='http://127.0.0.1')
        try:
            with patch.object(api_module,'store',self.store):
                row={x['id']:x for x in client.get('/api/tasks').json()}[task['id']]
            self.assertTrue(row['source_missing'],'源文件缺失应在队列里标出')
            self.assertFalse(row['output_missing'])
            self.store.update(task['id'],state='completed',output=str(self.folder/'gone.mp4'))
            with patch.object(api_module,'store',self.store):
                row={x['id']:x for x in client.get('/api/tasks').json()}[task['id']]
            self.assertTrue(row['output_missing'],'结果文件缺失应在队列里标出')
            self.worker.control(task['id'],'remove')
            self.assertNotIn(task['id'],[x['id'] for x in self.store.list()],'移除记录应删除该任务')
            with self.assertRaises(KeyError): self.worker.control(task['id'],'remove')
            with patch.object(api_module,'store',self.store):
                self.assertNotIn(task['id'],[x['id'] for x in client.get('/api/tasks').json()])
        finally:
            client.close()

if __name__=='__main__':
    unittest.main(verbosity=2)
