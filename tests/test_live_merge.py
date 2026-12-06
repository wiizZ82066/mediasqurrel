"""Real FFmpeg repair and source preservation. Collection coverage lives in test_live_collections."""
import hashlib
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import live_merge, live_recorder


class VideoRepairTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='mediasquirrel-repair-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source=self.root/'fixture.mp4'
        subprocess.run([live_recorder.ffmpeg_exe(),'-v','error','-f','lavfi','-i','color=c=blue:s=160x90:r=10',
            '-t','1','-c:v','libx264','-threads','1',str(self.source)],check=True,
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=live_recorder.CREATE_HIDDEN)

    def audio_fixture(self):
        subprocess.run([live_recorder.ffmpeg_exe(),'-v','error','-y','-f','lavfi','-i',
            'testsrc2=s=160x90:r=10','-f','lavfi','-i','sine=frequency=440:sample_rate=48000',
            '-t','2','-c:v','libx264','-threads','1','-c:a','aac','-ac','2',str(self.source)],
            check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            creationflags=live_recorder.CREATE_HIDDEN)

    def test_real_corrupt_packet_repairs_to_strictly_decodable_video(self):
        self.audio_fixture()
        damaged=self.root/'damaged.mp4'
        subprocess.run([live_recorder.ffmpeg_exe(),'-v','error','-i',str(self.source),
            '-c','copy','-bsf:v',r'noise=amount=if(eq(n\,3)\,100\,0)',str(damaged)],
            check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            creationflags=live_recorder.CREATE_HIDDEN)
        before=hashlib.sha256(damaged.read_bytes()).hexdigest()
        self.assertNotEqual(before,hashlib.sha256(self.source.read_bytes()).hexdigest())
        repaired=self.root/'repaired.mp4'
        measured=live_merge.repair_video(damaged,repaired,threading.Event())
        # repair_video uses the real strict decoder; no mock can hide a broken
        # output. Duration, AAC audio, and original bytes are verified as well.
        self.assertAlmostEqual(measured,2,delta=.2)
        self.assertEqual(live_merge.probe(repaired)[1][1],('aac','48000','stereo'))
        self.assertEqual(hashlib.sha256(damaged.read_bytes()).hexdigest(),before)

    def test_repair_rejects_changed_timeline_and_cleans_derived_output(self):
        destination=self.root/'repaired.mp4'
        def encode(args,*a,**k):
            destination.write_bytes(b'generated derivative')
        before=self.source.read_bytes()
        with patch.object(live_merge,'probe',side_effect=[(10,()),(5,())]), patch.object(live_merge,'_run',side_effect=encode):
            with self.assertRaisesRegex(ValueError,'时间轴'):
                live_merge.repair_video(self.source,destination,threading.Event())
        self.assertFalse(destination.exists())
        self.assertEqual(self.source.read_bytes(),before)
        with self.assertRaisesRegex(ValueError,'相同'):
            live_merge.repair_video(self.source,self.source,threading.Event())
        cancel=threading.Event();cancel.set()
        with self.assertRaisesRegex(ValueError,'中止'):
            live_merge.repair_video(self.source,destination,cancel)
        self.assertFalse(destination.exists())

    def test_repair_supports_video_without_an_audio_track(self):
        destination=self.root/'silent-repaired.mp4'
        before=hashlib.sha256(self.source.read_bytes()).hexdigest()
        measured=live_merge.repair_video(self.source,destination,threading.Event())
        self.assertAlmostEqual(measured,1,delta=.1)
        self.assertIsNone(live_merge.probe(destination)[1][1])
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),before)
