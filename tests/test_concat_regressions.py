"""Real FFmpeg regressions: clocks, audio boundaries, display aspect and drafts."""
import sys
import json
import tempfile
import unittest
from array import array
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from PIL import Image
from fastapi.testclient import TestClient
from restore.config import ffmpeg, ffprobe
from restore.media import probe, run, concat_canvas, concat_compatible
from restore.store import Store
from restore import worker as wm, api

class Regressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory(prefix='concat-regression-',dir=ROOT/'test-results')
        cls.out=Path(cls.temp.name)
        cls.data_patch=patch.object(wm,'DATA',cls.out/'cache')
        cls.data_patch.start()
        cls.store=Store(cls.out/'tasks.sqlite3')
        cls.worker=wm.Worker(cls.store,{'encoder':'libx264'})
        cls.a=cls.fixture('a')
        cls.b=cls.fixture('b',color='blue',timescale='90000')
        cls.wide=cls.fixture('wide',sar='2')
        cls.long=cls.fixture('long',audio='1.6')
        cls.short=cls.fixture('short',audio='0.4')

    @classmethod
    def tearDownClass(cls):
        cls.data_patch.stop()
        cls.temp.cleanup()

    @classmethod
    def fixture(cls,name,color='red',sar='1',timescale='12288',audio=None):
        path=cls.out/(name+'.mp4')
        args=[ffmpeg(),'-y','-v','error','-f','lavfi','-i',f'color=c={color}:s=128x96:r=24:d=1']
        if audio is not None:
            args+=['-f','lavfi','-i',f'sine=frequency=440:sample_rate=48000:duration={audio}','-c:a','aac']
        run([*args,'-vf',f'setsar={sar}','-c:v','libx264','-pix_fmt','yuv420p','-video_track_timescale',timescale,path])
        return path

    def joined(self,paths,method='smart'):
        clips=[probe(p) for p in paths]
        task=self.store.add({'kind':'concat','parts':[],'clips':clips,'clip_count':len(clips),
             'media':{'kind':'video','name':'check','path':'','duration':sum(c['duration'] for c in clips)},
             'target':concat_canvas(clips),'settings':{'method':method},'preview':False,
             'output_dir':str(self.out),'output_name':'result','encoder':'libx264'})
        self.store.update(task['id'],state='running')
        self.worker.process(self.store.get(task['id']))
        result=self.store.get(task['id'])
        self.assertEqual(result['state'],'completed')
        return result

    def assert_continuous(self,result):
        info=probe(result['output'])
        self.assertAlmostEqual(info['duration'],2,delta=0.045)
        frames=json.loads(run([ffprobe(),'-v','error','-select_streams','v:0','-show_frames',
                    '-show_entries','frame=best_effort_timestamp_time','-of','json',result['output']]).stdout)['frames']
        pts=[float(f['best_effort_timestamp_time']) for f in frames]
        self.assertEqual(len(pts),48)
        self.assertLess(max(y-x for x,y in zip(pts,pts[1:])),1/24+.002)

    def test_different_timestamp_units_fall_back_to_encode(self):
        self.assertFalse(concat_compatible([probe(self.a),probe(self.b)]))
        result=self.joined([self.a,self.b])
        self.assert_continuous(result)
        self.assertEqual(len(result['parts']),2)

    def test_wrong_copy_duration_is_rejected_even_if_compatibility_passes(self):
        with patch.object(wm,'concat_compatible',return_value=True):
            result=self.joined([self.a,self.b])
        self.assert_continuous(result)
        self.assertEqual(len(result['parts']),2)

    def test_audio_is_trimmed_or_padded_to_video_eof(self):
        for path in (self.long,self.short):
            for method in ('smart','encode'):
                with self.subTest(path=path.name,method=method):
                    result=self.joined([path,self.a],method)
                    self.assert_continuous(result)
                    pcm=run([ffmpeg(),'-v','error','-i',result['output'],'-map','0:a:0','-ac','1','-ar','48000','-f','s16le','-']).stdout
                    samples=array('h',pcm)
                    silent=samples[int(1.2*48000):int(1.8*48000)]
                    self.assertTrue(silent)
                    self.assertLess(max(abs(x) for x in silent),10)
                    if path==self.short:
                        self.assertLess(max(abs(x) for x in samples[int(.6*48000):int(.9*48000)]),10)

    def test_container_audio_tail_does_not_extend_video(self):
        mkv=self.out/'tail.mkv'
        run([ffmpeg(),'-y','-v','error','-i',self.long,'-c','copy',mkv])
        self.assert_continuous(self.joined([mkv,self.a],'encode'))

    def test_anamorphic_frame_is_letterboxed(self):
        result=self.joined([self.a,self.wide],'encode')
        pixels=run([ffmpeg(),'-v','error','-ss','1.5','-i',result['output'],'-frames:v','1',
                    '-f','rawvideo','-pix_fmt','rgb24','-']).stdout
        image=Image.frombytes('RGB',(128,96),pixels)
        self.assertLess(max(image.getpixel((64,0))),10)
        self.assertLess(max(image.getpixel((64,95))),10)
        self.assertGreater(image.getpixel((64,48))[0],200)
        self.assert_continuous(result)

    def test_restore_material_ids_checks_missing_and_changed_files(self):
        valid=dict(probe(self.a),id='a'*32)
        changed=dict(valid,id='b'*32,fingerprint={})
        missing=dict(valid,id='c'*32,path=str(self.out/'missing.mp4'))
        rows={m['id']:m for m in (valid,changed,missing)}
        client=TestClient(api.app,base_url='http://127.0.0.1')
        try:
            with patch.object(api,'get_media',side_effect=lambda key:rows[key]):
                response=client.post('/api/media/restore',headers={'X-Session-Token':api.SESSION},
                                     json={'media_ids':list(rows)})
        finally:
            client.close()
        self.assertEqual(response.status_code,200)
        data=response.json()
        self.assertEqual([m['id'] for m in data['media']],['a'*32])
        self.assertEqual({e['media_id'] for e in data['errors']},{'b'*32,'c'*32})

if __name__=='__main__':unittest.main(verbosity=2)
