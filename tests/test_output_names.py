"""Output naming integration tests with an isolated task store and real inference."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from PIL import Image
from fastapi.testclient import TestClient
from restore import api as api_module
from restore.config import DATA, ffmpeg
from restore.media import run, probe
from restore.naming import output_stem, publish_result
from restore.store import Store
from restore.worker import Worker, clean_work

class OutputNameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT/'test-results').mkdir(exist_ok=True)
        cls.temp=tempfile.TemporaryDirectory(prefix='output-names-',dir=ROOT/'test-results')
        cls.folder=Path(cls.temp.name)
        cls.image=cls.folder/'input.png'
        Image.new('RGB',(48,32),(60,120,190)).save(cls.image)
        cls.video=cls.folder/'input.mp4'
        run([ffmpeg(),'-y','-v','error','-f','lavfi','-i','testsrc2=s=48x32:r=6:d=0.5','-c:v','libx264','-pix_fmt','yuv420p',cls.video])
        cls.store=Store(cls.folder/'tasks.sqlite3')
        cls.worker=Worker(cls.store,api_module.env)
        cls.client=TestClient(api_module.app,base_url='http://127.0.0.1')
        cls.media={}
        for path in (cls.image,cls.video):
            item=probe(path)
            item['id']='a'*32 if item['kind']=='image' else 'b'*32
            cls.media[item['id']]=item

    @classmethod
    def tearDownClass(cls):
        for task in cls.store.list():
            clean_work(DATA/'jobs'/task['id'])
        cls.client.close()
        cls.temp.cleanup()

    def create(self,names=None,ids=None,preview=False):
        with patch.object(api_module,'store',self.store),patch.object(api_module,'get_media',side_effect=lambda key:self.media[key]):
            return self.client.post('/api/tasks',headers={'X-Session-Token':api_module.SESSION},json={
                'media_ids':ids or list(self.media),'resolution':'original','output_dir':str(self.folder),
                'output_names':names or {},'preview':preview})

    def test_validation(self):
        self.assertEqual(output_stem('  我的动画.MP4  '),'我的动画')
        self.assertEqual(output_stem('海报.jpg'),'海报')
        self.assertIsNone(output_stem('  '))
        for name in ['../escape',r'C:\escape','CON','NUL.png','COM1','LPT9','bad:name','trail.','*','a'*121]:
            with self.subTest(name=name),self.assertRaises(ValueError): output_stem(name)

    def test_batch_api_and_no_partial_creation(self):
        before=len(self.store.list())
        response=self.create({'a'*32:'海报.png','b'*32:'../bad'})
        self.assertEqual(response.status_code,400)
        self.assertEqual(len(self.store.list()),before)
        tasks=self.create({'a'*32:'海报.png','b'*32:'第一集.mp4'}).json()
        self.assertEqual([x['output_name'] for x in tasks],['海报','第一集'])
        self.assertEqual(self.store.get(tasks[0]['id'])['output_name'],'海报')
        preview=self.create({'a'*32:'正式名称'},ids=['a'*32],preview=True).json()[0]
        self.assertIsNone(preview['output_name'])
        legacy=self.create(ids=['a'*32]).json()[0]
        self.assertIsNone(legacy['output_name'])

    def test_collision_publication(self):
        target=self.folder/'已经存在.png'
        target.write_bytes(b'original')
        for expected in ['已经存在 (2).png','已经存在 (3).png']:
            temp=self.folder/'test.part.png'
            temp.write_bytes(b'new')
            actual=publish_result(temp,target)
            self.assertEqual(actual.name,expected)
            self.assertEqual(actual.read_bytes(),b'new')
        self.assertEqual(target.read_bytes(),b'original')

    def test_real_image_video_export_and_download_name(self):
        tasks=self.create({'a'*32:'自定义 图片','b'*32:'自定义 视频.mp4'}).json()
        source_bytes=self.image.read_bytes()
        # An existing image of the same name must survive the actual export.
        existing=self.folder/'自定义 图片.png'
        existing.write_bytes(b'keep this file')
        for task,expected in zip(tasks,['自定义 图片 (2).png','自定义 视频.mp4']):
            self.store.update(task['id'],state='running')
            self.worker.process(self.store.get(task['id']))
            result=self.store.get(task['id'])
            self.assertEqual(result['state'],'completed')
            self.assertEqual(Path(result['output']).name,expected)
            self.assertEqual(probe(result['output'])['kind'],task['media']['kind'])
            with patch.object(api_module,'store',self.store):
                download=self.client.get('/api/tasks/'+task['id']+'/result?download=true')
            self.assertEqual(download.status_code,200)
            from urllib.parse import unquote
            self.assertIn(expected,unquote(download.headers['content-disposition']))
        self.assertEqual(existing.read_bytes(),b'keep this file')
        self.assertEqual(self.image.read_bytes(),source_bytes)

if __name__=='__main__':
    unittest.main(verbosity=2)
