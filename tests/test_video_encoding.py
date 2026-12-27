"""Video streaming must preserve legacy pixels, timing, and failure cleanup."""
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from PIL import Image
from restore.config import ffmpeg
from restore.media import run
from restore.engine import encoder_args, validate_segment
from restore.worker import encode_video_segment
from restore import worker as wm

class EncodingChecks(unittest.TestCase):
    def test_matches_legacy_pixels_and_timing(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'test-results') as directory:
            root=Path(directory)
            enhanced=root/'enhanced'
            enhanced.mkdir()
            for index in range(4):
                image=Image.new('RGB',(128,96))
                image.putdata([((x*7+index*17)%256,(y*9+index*23)%256,(x+y*3)%256)
                               for y in range(96) for x in range(128)])
                image.save(enhanced/f'{index:08d}.png')
            fps=Fraction(24000,1001)
            for target in [(128,96),(66,44),(192,144)]:
                with self.subTest(target=target):
                    legacy=root/'legacy'
                    legacy.mkdir(exist_ok=True)
                    for path in enhanced.glob('*.png'):
                        with Image.open(path) as image:
                            image.convert('RGB').resize(target,Image.Resampling.LANCZOS).save(legacy/path.name,compress_level=1)
                    before=root/'before.mp4'
                    after=root/'after.mp4'
                    run([ffmpeg(),'-y','-v','error','-nostdin','-framerate',str(fps),'-i',legacy/'%08d.png',
                         '-frames:v','4',*encoder_args('libx264'),
                         '-vf','scale=out_color_matrix=bt709:out_range=tv,format=yuv420p',
                         '-pix_fmt','yuv420p','-video_track_timescale',str(fps.numerator),
                         '-color_primaries','bt709','-color_trc','bt709','-colorspace','bt709','-color_range','tv',before])
                    encode_video_segment(enhanced,after,4,target,fps,'libx264')
                    validate_segment(after,4,list(target))
                    def hashes(path):
                        return run([ffmpeg(),'-v','error','-i',path,'-map','0:v','-f','framemd5','-']).stdout
                    self.assertEqual(hashes(before),hashes(after))

    def test_missing_frame_and_encoder_failure_leave_no_process(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'test-results') as directory:
            root=Path(directory)
            Image.new('RGB',(128,96),(90,140,220)).save(root/'00000000.png')
            original=wm.subprocess.Popen
            children=[]
            def launch(*args,**kwargs):
                process=original(*args,**kwargs)
                children.append(process)
                return process
            with patch.object(wm.subprocess,'Popen',side_effect=launch):
                with self.assertRaisesRegex(RuntimeError,'视频编码失败'):
                    encode_video_segment(root,root/'missing.mp4',2,(128,96),Fraction(24),'libx264')
                with patch.object(wm,'encoder_args',return_value=['-c:v','nonexistent_encoder']):
                    with self.assertRaisesRegex(RuntimeError,'视频编码失败'):
                        encode_video_segment(root,root/'failed.mp4',1,(192,144),Fraction(24),'libx264')
            self.assertEqual(len(children),1)
            self.assertTrue(all(p.poll() is not None and p.stdin.closed for p in children))

if __name__=='__main__':
    unittest.main(verbosity=2)
