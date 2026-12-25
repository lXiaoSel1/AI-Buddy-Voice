"""Use a miniature, non-executable selection to exercise the install boundary without a GPU."""
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from zipfile import ZipFile

components = Path(__file__).resolve().parents[1] / 'components'
sys.path.insert(0, str(components / 'voice-shared-runtime'))
sys.path.insert(0, str(components / 'voice-breeze'))
sys.path.insert(0, str(components / 'voice-gpt-sovits'))
import gpt_worker
from worker_protocol import WorkerError
from b0_admission import admission, MiB


class Runtime(unittest.TestCase):
    def test_spoken_chinese_preserves_the_first_clause(self):
        # The Vulkan model can collapse the first syllable after a voice prompt.
        # Leave the transcript, references and already delimited inputs untouched.
        for text in ('要不要一起去湖边散步？', '好，我在湖边等你们。', '晚安，明天再见。'):
            payload = gpt_worker.synthesis_payload(text, '参考声音', 'zh', 'speaker.wav')
            self.assertEqual(payload['text'], '。' + text)
            self.assertEqual(payload['prompt_text'], '参考声音')
            self.assertEqual((payload['top_k'], payload['temperature']), (5, 0.8))
        for text in ('……接着说。', '。好。', 'Hello.', '123', '「问候」'):
            payload = gpt_worker.synthesis_payload(text, '参考声音', 'zh', 'speaker.wav')
            self.assertEqual(payload['text'], text)
            self.assertEqual((payload['top_k'], payload['temperature']), (15, 1.0))

    def setUp(self):
        temp_root = str(Path(tempfile.gettempdir()).resolve())
        if os.name == 'nt' and not temp_root.startswith('\\\\'):
            temp_root = '\\\\?\\' + temp_root
        temp = tempfile.TemporaryDirectory(dir=temp_root)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cache = root / 'cache'
        self.cache.mkdir()
        self.assets = root / 'assets'
        self.assets.mkdir()
        file = root / 'g3_assets.py'
        shutil.copyfile(components / 'voice-gpt-sovits/g3_assets.py', file)
        spec = spec_from_file_location('runtime_sample', file)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        self.prepare = lambda: module.materialize(self.assets, self.cache)
        self.name = 'python/Lib/' + 'long_component_name/' * 12 + 'fixture.txt'
        self.data = b'known payload'
        self.row = dict(path=self.name, archive='fixture.zip', bytes=len(self.data),
                        sha256=hashlib.sha256(self.data).hexdigest())
        self.config = root / 'g3-selection.json'
        self.config.write_text(json.dumps({'files': [self.row]}), encoding='utf-8')
        with ZipFile(self.assets / 'fixture.zip', 'w') as archive:
            archive.writestr('runtime/' + self.name, self.data)
            archive.writestr('runtime/unselected.txt', b'not in selection')

    def long_path(self, root):
        if os.name == 'nt' and not str(root).startswith('\\\\'):
            root = Path('\\\\?\\' + str(root.resolve()))
        return root / self.name

    def test_reuse_is_bound_to_bytes_not_file_size(self):
        root = self.prepare()
        target = self.long_path(root)
        self.assertEqual(target.read_bytes(), self.data)
        self.assertFalse((root / 'unselected.txt').exists())
        before = target.stat().st_mtime_ns
        self.assertEqual(self.prepare(), root)
        self.assertEqual(target.stat().st_mtime_ns, before)
        target.write_bytes(b'x' * len(self.data))
        self.assertEqual(self.long_path(self.prepare()).read_bytes(), self.data)
        target.unlink()
        self.assertEqual(self.long_path(self.prepare()).read_bytes(), self.data)

    def test_no_unexpected_modules_or_linked_payloads(self):
        root = self.prepare()
        extra = root / 'other.py'
        extra.write_bytes(b'')
        with self.assertRaises(WorkerError):
            self.prepare()
        extra.unlink()
        os.link(self.long_path(root), self.assets / 'second-link')
        with self.assertRaises(WorkerError):
            self.prepare()

    def test_bad_source_cannot_be_published(self):
        with ZipFile(self.assets / 'fixture.zip', 'w') as archive:
            archive.writestr('runtime/' + self.name, b'x' * len(self.data))
        with self.assertRaises(WorkerError):
            self.prepare()

    def test_low_memory_stops_before_inference(self):
        total = 16 * 1024 * MiB
        self.assertFalse(admission(12*1024*MiB, total, (7423*MiB, total)).allowed)
        self.assertTrue(admission(12*1024*MiB, total, (7424*MiB, total)).allowed)
        self.assertFalse(admission(7424*MiB, total, None).allowed)
        self.assertTrue(admission(9728*MiB, total, None).allowed)


if __name__ == '__main__':
    unittest.main()
