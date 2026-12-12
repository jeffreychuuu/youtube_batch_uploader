import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from youtube_uploader import smb
from youtube_uploader.files import build_upload_jobs, natural_sort_key
from youtube_uploader.rename import (
    apply_source_renames, order_jobs_by_rename_number, plan_source_renames,
)


def _jobs(folder):
    files = sorted(Path(folder).glob('*.mp4'), key=natural_sort_key)
    return build_upload_jobs(files, set(), combine=False)


class LocalRenameTests(unittest.TestCase):
    def test_assigns_numbers_and_updates_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'b.mp4').write_bytes(b'bb')
            (root / 'a.mp4').write_bytes(b'a')
            names_file = root / 'state' / 'rename_names.json'
            config = {
                'source': 'local',
                'root_folder': str(root),
                'rename_prefix': 'Trip-',
            }
            jobs = _jobs(root)
            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                plan = plan_source_renames(jobs, config)
                renames = apply_source_renames(plan)

            self.assertEqual(
                sorted(path.name for path in root.glob('*.mp4')),
                ['Trip-1.mp4', 'Trip-2.mp4'],
            )
            self.assertEqual(
                [job['title'] for job in jobs], ['Trip-1', 'Trip-2']
            )
            self.assertEqual(len(renames), 2)
            saved = json.loads(names_file.read_text(encoding='utf-8'))
            self.assertEqual(saved['upload']['next_number'], 3)

    def test_cancel_before_apply_leaves_files_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'a.mp4').write_bytes(b'a')
            names_file = root / 'state' / 'rename_names.json'
            config = {
                'source': 'local',
                'root_folder': str(root),
                'rename_prefix': 'Trip-',
            }
            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                plan_source_renames(_jobs(root), config)
            self.assertTrue((root / 'a.mp4').exists())
            self.assertFalse(names_file.exists())


class MountRenameTests(unittest.TestCase):
    def _config(self, root, folder, prefix='Trip-'):
        return {
            'source': 'mount',
            'root_folder': str(root),
            'rename_prefix': prefix,
            'smb': {
                'server': 'nas',
                'share': 'home',
                'folder': folder,
            },
        }

    def test_reuses_existing_smb_numbers_and_updates_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Photos' / 'Uploads'
            root.mkdir(parents=True)
            (root / 'a.mp4').write_bytes(b'a')
            (root / 'b.mp4').write_bytes(b'b')
            config = self._config(root, 'Photos\\Uploads')
            settings = config['smb']
            names_file = Path(tmp) / 'state' / 'rename_names.json'
            old_id = smb.remote_id(settings, 'b.mp4')
            names_file.parent.mkdir(parents=True)
            names_file.write_text(json.dumps({
                'upload': {
                    'next_number': 3,
                    'files': {old_id: 'Trip-2.mp4'},
                },
            }), encoding='utf-8')

            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                plan = plan_source_renames(_jobs(root), config)
                apply_source_renames(plan)
                saved = json.loads(names_file.read_text(encoding='utf-8'))

            self.assertEqual(
                sorted(path.name for path in root.glob('*.mp4')),
                ['Trip-2.mp4', 'Trip-3.mp4'],
            )
            new_id = smb.remote_id(settings, 'Trip-2.mp4')
            self.assertEqual(
                saved['upload']['files'][new_id], 'Trip-2.mp4'
            )
            self.assertNotIn(old_id, saved['upload']['files'])

            # A second pass sees the numbered files and renames nothing
            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                plan = plan_source_renames(_jobs(root), config)
            self.assertFalse(any(item['rename'] for item in plan['items']))

    def test_matches_existing_numbers_by_filename_without_smb_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Photos' / 'Uploads'
            root.mkdir(parents=True)
            (root / 'VID_001.mp4').write_bytes(b'a')
            names_file = Path(tmp) / 'state' / 'rename_names.json'
            names_file.parent.mkdir(parents=True)
            names_file.write_text(json.dumps({
                'upload': {
                    'next_number': 2,
                    'files': {
                        '//nas/home/Photos/Uploads/VID_001.mp4':
                            'Trip-1.mp4',
                    },
                },
            }), encoding='utf-8')
            config = {
                'source': 'mount',
                'root_folder': str(root),
                'rename_prefix': 'Trip-',
                'smb': {},
            }
            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                plan = plan_source_renames(_jobs(root), config)
            item = plan['items'][0]
            self.assertEqual(item['new_name'], 'Trip-1.mp4')
            self.assertEqual(plan['next_number'], 2)

    def test_adopts_already_numbered_file_without_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Photos' / 'Uploads'
            root.mkdir(parents=True)
            (root / 'Trip-7.mp4').write_bytes(b'x')
            config = self._config(root, 'Photos\\Uploads')
            names_file = Path(tmp) / 'state' / 'rename_names.json'
            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                plan = plan_source_renames(_jobs(root), config)
                apply_source_renames(plan)
            self.assertTrue((root / 'Trip-7.mp4').exists())
            self.assertFalse(any(item['rename'] for item in plan['items']))

    def test_new_folder_starts_at_one_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Photos' / 'Trip2'
            root.mkdir(parents=True)
            (root / 'clip.mp4').write_bytes(b'x')
            names_file = Path(tmp) / 'state' / 'rename_names.json'
            names_file.parent.mkdir(parents=True)
            names_file.write_text(json.dumps({
                'upload': {
                    'next_number': 287,
                    'files': {
                        '//nas/home/Photos/Trip1/a.mp4': 'Trip-286.mp4',
                    },
                },
            }), encoding='utf-8')
            config = self._config(root, 'Photos\\Trip2')
            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                plan = plan_source_renames(_jobs(root), config)
                apply_source_renames(plan)
                saved = json.loads(names_file.read_text(encoding='utf-8'))

            self.assertTrue((root / 'Trip-1.mp4').exists())
            self.assertEqual(
                saved['upload']['folders']['//nas/home/Photos/Trip2'], 2
            )


class JobOrderTests(unittest.TestCase):
    def _config(self, root, folder, prefix='日日 - '):
        return {
            'source': 'mount',
            'root_folder': str(root),
            'rename_prefix': prefix,
            'smb': {
                'server': 'nas',
                'share': 'home',
                'folder': folder,
            },
        }

    def test_orders_jobs_by_stored_rename_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Photos' / 'Uploads'
            root.mkdir(parents=True)
            (root / 'VID_001.mp4').write_bytes(b'v')
            (root / '日日 - 2.mp4').write_bytes(b'x')
            config = self._config(root, 'Photos\\Uploads')
            settings = config['smb']
            names_file = Path(tmp) / 'state' / 'rename_names.json'
            names_file.parent.mkdir(parents=True)
            names_file.write_text(json.dumps({
                'upload': {
                    'next_number': 4,
                    'files': {
                        smb.remote_id(settings, 'VID_001.mp4'):
                            '日日 - 3.mp4',
                        smb.remote_id(settings, '日日 - 2.mp4'):
                            '日日 - 2.mp4',
                    },
                },
            }), encoding='utf-8')

            jobs = _jobs(root)
            # Natural name order puts the ASCII camera name first
            self.assertEqual(jobs[0]['files'][0].name, 'VID_001.mp4')

            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                ordered = order_jobs_by_rename_number(jobs, config)

            self.assertEqual(
                [job['files'][0].name for job in ordered],
                ['日日 - 2.mp4', 'VID_001.mp4'],
            )

    def test_adopted_numbers_keep_their_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'VID_001.mp4').write_bytes(b'v')
            (root / '日日 - 1.mp4').write_bytes(b'x')
            config = {
                'source': 'local',
                'root_folder': str(root),
                'rename_prefix': '日日 - ',
            }
            jobs = _jobs(root)
            self.assertEqual(jobs[0]['files'][0].name, 'VID_001.mp4')
            ordered = order_jobs_by_rename_number(jobs, config)
            self.assertEqual(
                [job['files'][0].name for job in ordered],
                ['日日 - 1.mp4', 'VID_001.mp4'],
            )

    def test_orders_smb_jobs_by_planned_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            for name in (
                'VID_002.mp4', '日日 - 1.mp4', '日日 - 2.mp4', 'Trip.mp4',
            ):
                (staging / name).write_bytes(b'v')
            config = {
                'source': 'smb',
                'root_folder': str(staging),
                'rename_prefix': '日日 - ',
                'smb': {
                    'server': 'nas',
                    'share': 'home',
                    'folder': 'videos',
                },
            }
            jobs = _jobs(staging)
            names_file = Path(tmp) / 'state' / 'rename_names.json'
            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                ordered = order_jobs_by_rename_number(jobs, config)
            self.assertEqual(
                [job['files'][0].name for job in ordered],
                ['日日 - 1.mp4', '日日 - 2.mp4', 'Trip.mp4', 'VID_002.mp4'],
            )

    def test_keeps_natural_order_without_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'VID_001.mp4').write_bytes(b'v')
            (root / '日日 - 2.mp4').write_bytes(b'x')
            config = {
                'source': 'local',
                'root_folder': str(root),
                'rename_prefix': '',
            }
            jobs = _jobs(root)
            ordered = order_jobs_by_rename_number(jobs, config)
            self.assertEqual(
                [job['files'][0].name for job in ordered],
                [job['files'][0].name for job in jobs],
            )


if __name__ == '__main__':
    unittest.main()
