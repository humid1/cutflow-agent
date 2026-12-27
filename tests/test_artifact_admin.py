import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
from local_revisions import LocalRevisions
from instance_identity import bind, components


class ArtifactAdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'artifacts'
        self.root.mkdir()
        self.projects = Path(self.tmp.name) / 'projects.sqlite'
        LocalRevisions(self.projects)
        identity = bind(components(projects=self.projects, artifacts=self.root))
        env = patch.dict(os.environ, {'CUTFLOW_INSTANCE_ID': identity, 'CUTFLOW_RECOVERY_ID': ''})
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args):
        if args and args[0] == 'remove':
            args = (*args, '--projects-db', str(self.projects))
        return subprocess.run([sys.executable, str(ROOT / 'workers/media/artifact_admin.py'),
                               str(self.root), *args],
                              cwd=ROOT, capture_output=True, text=True, timeout=15)

    def age(self, path, hours):
        stamp = time.time() - hours * 3600
        os.utime(path, (stamp, stamp))

    def test_list_and_remove_only_old_known_legacy_layouts(self):
        old_render = self.root / '.cutflow-render-legacy01'
        old_render.mkdir()
        (old_render / 'candidate.mp4').write_bytes(b'video')
        (old_render / 'captions.ass').write_text('subtitle')
        self.age(old_render, 48)
        new_render = self.root / '.cutflow-render-legacy02'
        new_render.mkdir()
        (new_render / 'candidate.mp4').write_bytes(b'video')
        old_analysis = self.root / '.cf-a-legacy03'
        old_analysis.mkdir()
        (old_analysis / 'speech.wav').write_bytes(b'audio')
        self.age(old_analysis, 48)
        old_unexpected = self.root / '.cutflow-render-legacy04'
        old_unexpected.mkdir()
        (old_unexpected / 'unexpected').write_text('keep')
        self.age(old_unexpected, 48)
        managed = self.root / f'.cutflow-render-{"a" * 32}-{"b" * 32}-abcdefgh'
        managed.mkdir()
        unknown = self.root / 'notes.txt'
        unknown.write_text('keep')

        listed = self.cli('list')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        entries = {item['name']: item for item in json.loads(listed.stdout)['entries']}
        self.assertEqual(entries[old_render.name]['kind'], 'legacy_render')
        self.assertEqual(entries[old_analysis.name]['kind'], 'legacy_analysis')
        self.assertEqual(entries[old_unexpected.name]['kind'], 'legacy_render')
        self.assertEqual(entries[unknown.name]['kind'], 'unknown')
        self.assertNotIn(managed.name, entries)

        refused_confirm = self.cli('remove', old_render.name)
        self.assertEqual(refused_confirm.returncode, 1)
        self.assertEqual(json.loads(refused_confirm.stdout)['error'], 'CONFIRMATION_REQUIRED')
        self.assertTrue(old_render.exists())

        removed = self.cli('remove', old_render.name, '--confirm')
        self.assertEqual(removed.returncode, 0, removed.stdout)
        self.assertTrue(json.loads(removed.stdout)['removed'])
        self.assertFalse(old_render.exists())
        self.assertEqual(self.cli('remove', old_analysis.name, '--confirm').returncode, 0)
        self.assertFalse(old_analysis.exists())

        too_recent = self.cli('remove', new_render.name, '--confirm')
        self.assertEqual(too_recent.returncode, 1)
        self.assertEqual(json.loads(too_recent.stdout)['error'], 'TOO_RECENT')
        self.assertTrue(new_render.exists())
        unexpected = self.cli('remove', old_unexpected.name, '--confirm')
        self.assertEqual(unexpected.returncode, 1)
        self.assertEqual(json.loads(unexpected.stdout)['error'], 'UNEXPECTED_LAYOUT')
        self.assertTrue(old_unexpected.exists())
        not_legacy = self.cli('remove', unknown.name, '--confirm')
        self.assertEqual(not_legacy.returncode, 1)
        self.assertEqual(json.loads(not_legacy.stdout)['error'], 'NOT_LEGACY')
        self.assertTrue(unknown.exists())
        traversal = self.cli('remove', '../outside', '--confirm')
        self.assertEqual(traversal.returncode, 1)
        self.assertEqual(json.loads(traversal.stdout)['error'], 'INVALID_NAME')
        self.assertTrue(managed.exists())


if __name__ == '__main__':
    unittest.main()
