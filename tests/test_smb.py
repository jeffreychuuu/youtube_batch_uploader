import errno
import io
import json
import ntpath
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from youtube_uploader import smb


SMB_SETTINGS = {
    'server': 'nas',
    'share': 'home',
    'folder': 'videos',
    'username': 'user',
    'password': 'secret',
}


class FakeClient:
    """Minimal stand-in for the smbclient module functions used by smb.py"""

    def __init__(self, files, fail_names=()):
        # remote path -> (content bytes, mtime)
        self.files = files
        self.fail_names = set(fail_names)
        self.opens = 0

    def walk(self, top):
        folders = {ntpath.dirname(path) for path in self.files}
        for folder in sorted(folders):
            if folder == top or folder.startswith(top + '\\'):
                names = [
                    ntpath.basename(path) for path in self.files
                    if ntpath.dirname(path) == folder
                ]
                yield folder, [], names

    def stat(self, path):
        content, mtime = self.files[path]
        return SimpleNamespace(
            st_size=len(content), st_mtime=mtime, st_atime=mtime,
        )

    def open_file(self, path, mode='rb'):
        self.opens += 1
        if ntpath.basename(path) in self.fail_names:
            raise OSError('connection reset')
        return io.BytesIO(self.files[path][0])


def _remote(*parts):
    return ntpath.join(*parts)


class FetchFolderTests(unittest.TestCase):
    def test_downloads_only_matching_extensions(self):
        root = smb.unc_path('nas', 'home', 'videos')
        files = {
            _remote(root, 'a.mp4'): (b'aaa', 1000.0),
            _remote(root, 'notes.txt'): (b'bbb', 1000.0),
            _remote(root, 'sub', 'c.mp4'): (b'cccc', 1001.0),
        }
        client = FakeClient(files)
        with tempfile.TemporaryDirectory() as tmp:
            summary = smb.fetch_folder(
                SMB_SETTINGS, tmp, ['.mp4'],
                client_factory=lambda settings: client,
            )
            self.assertEqual(
                summary, {'downloaded': 2, 'skipped': 0, 'failed': 0}
            )
            self.assertEqual((Path(tmp) / 'a.mp4').read_bytes(), b'aaa')
            self.assertEqual(
                (Path(tmp) / 'sub' / 'c.mp4').read_bytes(), b'cccc'
            )
            self.assertFalse((Path(tmp) / 'notes.txt').exists())

    def test_skips_existing_file_with_same_size(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({_remote(root, 'a.mp4'): (b'aaa', 1000.0)})
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'a.mp4').write_bytes(b'aaa')
            summary = smb.fetch_folder(
                SMB_SETTINGS, tmp, ['.mp4'],
                client_factory=lambda settings: client,
            )
        self.assertEqual(summary, {'downloaded': 0, 'skipped': 1, 'failed': 0})

    def test_redownloads_when_size_differs(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({_remote(root, 'a.mp4'): (b'aaaa', 1000.0)})
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'a.mp4').write_bytes(b'aa')
            summary = smb.fetch_folder(
                SMB_SETTINGS, tmp, ['.mp4'],
                client_factory=lambda settings: client,
            )
            self.assertEqual(
                summary, {'downloaded': 1, 'skipped': 0, 'failed': 0}
            )
            self.assertEqual((Path(tmp) / 'a.mp4').read_bytes(), b'aaaa')

    def test_failed_download_leaves_no_partial_file(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient(
            {_remote(root, 'a.mp4'): (b'aaa', 1000.0)},
            fail_names={'a.mp4'},
        )
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(smb.time, 'sleep'):
                summary = smb.fetch_folder(
                    SMB_SETTINGS, tmp, ['.mp4'],
                    client_factory=lambda settings: client,
                )
            self.assertEqual(
                summary, {'downloaded': 0, 'skipped': 0, 'failed': 1}
            )
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_preserves_remote_mtime(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({_remote(root, 'a.mp4'): (b'aaa', 1000.0)})
        with tempfile.TemporaryDirectory() as tmp:
            smb.fetch_folder(
                SMB_SETTINGS, tmp, ['.mp4'],
                client_factory=lambda settings: client,
            )
            self.assertAlmostEqual(
                (Path(tmp) / 'a.mp4').stat().st_mtime, 1000.0, places=3
            )

    def test_returns_zero_counts_for_empty_folder(self):
        client = FakeClient({})
        with tempfile.TemporaryDirectory() as tmp:
            summary = smb.fetch_folder(
                SMB_SETTINGS, tmp, ['.mp4'],
                client_factory=lambda settings: client,
            )
        self.assertEqual(summary, {'downloaded': 0, 'skipped': 0, 'failed': 0})


class PlanUploadsTests(unittest.TestCase):
    def _config(self, staging, rename_prefix=''):
        return {
            'source': 'smb',
            'smb': dict(SMB_SETTINGS, rename_prefix=rename_prefix),
            'root_folder': str(staging),
            'video_extensions': ['.mp4'],
        }

    def test_plan_assigns_names_without_downloading(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({
            _remote(root, 'b.mp4'): (b'bb', 1000.0),
            _remote(root, 'a.mp4'): (b'a', 1000.0),
        })
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            names_file = Path(tmp) / 'rename_names.json'
            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                plan = smb.plan_smb_uploads(
                    self._config(staging, 'Trip-'),
                    client_factory=lambda settings: client,
                )
            self.assertEqual(
                [item['local_path'].name for item in plan['items']],
                ['Trip-1.mp4', 'Trip-2.mp4'],
            )
            self.assertEqual(plan['items'][0]['stat'].st_size, 1)
            self.assertFalse(staging.exists() and any(staging.iterdir()))

    def test_download_item_fetches_one_file_at_a_time(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({_remote(root, 'a.mp4'): (b'aaa', 1000.0)})
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            plan = smb.plan_smb_uploads(
                self._config(staging),
                client_factory=lambda settings: client,
            )
            item = plan['items'][0]
            self.assertEqual(
                smb.download_item(item, plan['client']), 'downloaded'
            )
            self.assertEqual(item['local_path'].read_bytes(), b'aaa')
            self.assertEqual(
                smb.download_item(item, plan['client']), 'skipped'
            )

    def test_stale_partial_download_is_removed_before_space_check(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({_remote(root, 'a.mp4'): (b'aaa', 1000.0)})
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            plan = smb.plan_smb_uploads(
                self._config(staging),
                client_factory=lambda settings: client,
            )
            item = plan['items'][0]
            part = item['local_path'].with_name(
                item['local_path'].name + '.part'
            )
            part.write_bytes(b'xx')
            usage = SimpleNamespace(total=10, used=10, free=0)
            with mock.patch.object(
                smb.shutil, 'disk_usage', return_value=usage
            ):
                result = smb.download_item(item, plan['client'])
            self.assertEqual(result, 'skipped_no_space')
            self.assertFalse(part.exists())

    def test_download_item_resumes_from_verified_partial(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({
            _remote(root, 'a.mp4'): (b'abcdefgh', 1000.0),
        })
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            plan = smb.plan_smb_uploads(
                self._config(staging),
                client_factory=lambda settings: client,
            )
            item = plan['items'][0]
            part = item['local_path'].with_name(
                item['local_path'].name + '.part'
            )
            meta = part.with_name(part.name + '.json')
            part.write_bytes(b'abc')
            meta.write_text(json.dumps({
                'remote_path': item['remote_path'],
                'size': 8,
                'mtime': 1000.0,
            }), encoding='utf-8')
            self.assertEqual(
                smb.download_item(item, plan['client']), 'downloaded'
            )
            self.assertEqual(
                item['local_path'].read_bytes(), b'abcdefgh'
            )
            self.assertFalse(part.exists())
            self.assertFalse(meta.exists())

    def test_enospc_discards_partial_and_stops_retrying(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({
            _remote(root, 'a.mp4'): (b'abcdefgh', 1000.0),
        })

        def full_disk(source, target, length):
            target.write(b'abc')
            raise OSError(errno.ENOSPC, 'No space left on device')

        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            plan = smb.plan_smb_uploads(
                self._config(staging),
                client_factory=lambda settings: client,
            )
            item = plan['items'][0]
            with mock.patch.object(
                smb.shutil, 'copyfileobj', side_effect=full_disk
            ):
                with self.assertRaises(OSError):
                    smb.download_item(item, plan['client'])
            part = item['local_path'].with_name(
                item['local_path'].name + '.part'
            )
            meta = part.with_name(part.name + '.json')
            self.assertFalse(part.exists())
            self.assertFalse(meta.exists())
            self.assertEqual(client.opens, 1)

    def test_download_item_skips_when_local_space_is_low(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({_remote(root, 'a.mp4'): (b'aaa', 1000.0)})
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            plan = smb.plan_smb_uploads(
                self._config(staging),
                client_factory=lambda settings: client,
            )
            item = plan['items'][0]
            usage = SimpleNamespace(
                total=10,
                used=10,
                free=smb.SPACE_MARGIN_BYTES,
            )
            with mock.patch.object(
                smb.shutil, 'disk_usage', return_value=usage
            ):
                result = smb.download_item(item, plan['client'])
            self.assertEqual(result, 'skipped_no_space')
            self.assertFalse(item['local_path'].exists())
            self.assertEqual(client.opens, 0)


class UncPathTests(unittest.TestCase):
    def test_builds_windows_unc_path(self):
        self.assertEqual(
            smb.unc_path('nas', 'home', '/videos/cut/'),
            r'\\nas\home\videos\cut',
        )

    def test_handles_empty_folder(self):
        self.assertEqual(smb.unc_path('nas', 'home', ''), r'\\nas\home')


class StageConfigTests(unittest.TestCase):
    def test_local_source_is_unchanged(self):
        config = {'source': 'local', 'root_folder': '/videos'}
        self.assertIs(smb.stage_config(config, 'upload'), config)

    def test_smb_source_downloads_to_root_folder(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({_remote(root, 'a.mp4'): (b'aaa', 1000.0)})
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            config = {
                'source': 'smb',
                'smb': SMB_SETTINGS,
                'root_folder': str(staging),
                'video_extensions': ['.mp4'],
            }
            staged = smb.stage_config(
                config, 'upload',
                client_factory=lambda settings: client,
            )
            expected = staging.resolve()
            self.assertEqual(staged['root_folder'], str(expected))
            self.assertTrue((expected / 'a.mp4').exists())

    def test_convert_uses_convert_extensions(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({
            _remote(root, 'a.avi'): (b'aaa', 1000.0),
            _remote(root, 'b.mp4'): (b'bbb', 1000.0),
        })
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            config = {
                'source': 'smb',
                'smb': SMB_SETTINGS,
                'root_folder': str(staging),
                'convert_extensions': ['.avi'],
            }
            smb.stage_config(
                config, 'convert',
                client_factory=lambda settings: client,
            )
            self.assertEqual(
                sorted(p.name for p in staging.iterdir()),
                ['a.avi'],
            )

    def test_staging_folder_uses_root_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = smb.staging_folder({'root_folder': tmp})
        self.assertEqual(folder, Path(tmp))


class RenameTests(unittest.TestCase):
    def test_renamed_filename_uses_prefix_verbatim(self):
        self.assertEqual(
            smb.renamed_filename('Trip', 1, '.mp4'), 'Trip1.mp4'
        )

    def test_renamed_filename_keeps_user_separator(self):
        self.assertEqual(
            smb.renamed_filename('Day-', 2, '.mp4'), 'Day-2.mp4'
        )

    def test_fetch_assigns_numbers_in_natural_order_and_flattens(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({
            _remote(root, 'b.mp4'): (b'b', 1000.0),
            _remote(root, 'a.mp4'): (b'a', 1000.0),
            _remote(root, 'sub', 'c.mp4'): (b'c', 1001.0),
        })
        names = {'next_number': 1, 'files': {}}
        with tempfile.TemporaryDirectory() as tmp:
            smb.fetch_folder(
                SMB_SETTINGS, tmp, ['.mp4'],
                client_factory=lambda settings: client,
                rename_prefix='Trip-', names=names,
                save_names=lambda state: None,
            )
            local_names = sorted(p.name for p in Path(tmp).iterdir())
            self.assertEqual(
                local_names, ['Trip-1.mp4', 'Trip-2.mp4', 'Trip-3.mp4']
            )
            self.assertEqual(
                (Path(tmp) / 'Trip-1.mp4').read_bytes(), b'a'
            )
            self.assertEqual(
                (Path(tmp) / 'Trip-3.mp4').read_bytes(), b'c'
            )
        self.assertEqual(names['next_number'], 4)

    def test_numbers_are_stable_when_new_files_arrive(self):
        root = smb.unc_path('nas', 'home', 'videos')
        first = _remote(root, 'a.mp4')
        second = _remote(root, 'b.mp4')
        names = {'next_number': 1, 'files': {}}

        client = FakeClient({first: (b'a', 1000.0)})
        with tempfile.TemporaryDirectory() as tmp:
            smb.fetch_folder(
                SMB_SETTINGS, tmp, ['.mp4'],
                client_factory=lambda settings: client,
                rename_prefix='Trip-', names=names,
                save_names=lambda state: None,
            )
            self.assertEqual(
                names['files'][smb.remote_id(SMB_SETTINGS, 'a.mp4')],
                'Trip-1.mp4',
            )

            client = FakeClient({
                first: (b'a', 1000.0),
                second: (b'bb', 1001.0),
            })
            smb.fetch_folder(
                SMB_SETTINGS, tmp, ['.mp4'],
                client_factory=lambda settings: client,
                rename_prefix='Trip-', names=names,
                save_names=lambda state: None,
            )
            self.assertEqual(
                sorted(p.name for p in Path(tmp).iterdir()),
                ['Trip-1.mp4', 'Trip-2.mp4'],
            )
        self.assertEqual(
            names['files'][smb.remote_id(SMB_SETTINGS, 'b.mp4')],
            'Trip-2.mp4',
        )

    def test_stage_config_persists_renamed_names(self):
        root = smb.unc_path('nas', 'home', 'videos')
        names_file = Path(tempfile.mkdtemp()) / 'rename_names.json'
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            config = {
                'source': 'smb',
                'smb': dict(SMB_SETTINGS, rename_prefix='Trip-'),
                'root_folder': str(staging),
                'video_extensions': ['.mp4'],
            }
            with mock.patch.object(smb, 'RENAME_NAMES_FILE', names_file):
                smb.stage_config(
                    config, 'upload',
                    client_factory=lambda settings: FakeClient({
                        _remote(root, 'a.mp4'): (b'a', 1000.0),
                    }),
                )
                smb.stage_config(
                    config, 'upload',
                    client_factory=lambda settings: FakeClient({
                        _remote(root, 'a.mp4'): (b'a', 1000.0),
                        _remote(root, 'b.mp4'): (b'bb', 1001.0),
                    }),
                )
            self.assertEqual(
                sorted(p.name for p in staging.iterdir()),
                ['Trip-1.mp4', 'Trip-2.mp4'],
            )

        saved = json.loads(names_file.read_text(encoding='utf-8'))
        self.assertEqual(saved['upload']['next_number'], 3)


if __name__ == '__main__':
    unittest.main()
