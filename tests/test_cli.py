import io
import json
import ntpath
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from youtube_uploader import cli, smb


SMB_SETTINGS = {
    'server': 'nas',
    'share': 'home',
    'folder': 'videos',
    'username': 'user',
    'password': 'secret',
    'rename_prefix': '',
}

CUT_SETTINGS = {'cut_encoder': 'libx264', 'cut_quality': 20}


class FakeClient:
    """Minimal smbclient stand-in that counts opened files"""

    def __init__(self, files):
        self.files = files
        self.opens = 0

    def walk(self, top):
        folders = {ntpath.dirname(path) for path in self.files}
        for folder in sorted(folders):
            if folder == top or folder.startswith(top + '\\'):
                yield folder, [], [
                    ntpath.basename(path) for path in self.files
                    if ntpath.dirname(path) == folder
                ]

    def stat(self, path):
        content, mtime = self.files[path]
        return SimpleNamespace(
            st_size=len(content), st_mtime=mtime, st_atime=mtime,
        )

    def open_file(self, path, mode='rb'):
        self.opens += 1
        return io.BytesIO(self.files[path][0])

    def rename(self, old_path, new_path):
        self.files[new_path] = self.files.pop(old_path)


class StreamingUploadTests(unittest.TestCase):
    def test_smb_upload_downloads_one_file_at_a_time_and_cleans_up(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({
            ntpath.join(root, 'a.mp4'): (b'aaa', 1000.0),
            ntpath.join(root, 'b.mp4'): (b'bb', 1001.0),
        })
        state = {}
        uploads = []

        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            config = {
                'source': 'smb',
                'smb': dict(SMB_SETTINGS),
                'root_folder': str(staging),
                'video_extensions': ['.mp4'],
                'playlist_name': '',
                'privacy_status': 'unlisted',
                'made_for_kids': False,
                'chunk_size_mb': 32,
                'max_retries': 5,
                'remove_local_after_upload': False,
                'remove_local_permanent': True,
            }

            def fake_upload(youtube, media_path, title, display_name,
                            config, entry, state_arg, description=''):
                media_path = Path(media_path)
                self.assertTrue(media_path.exists())
                self.assertLessEqual(len(list(staging.iterdir())), 1)
                uploads.append(media_path.name)
                entry.update({
                    'video_id': f'id-{title}',
                    'playlist_added': True,
                })

            patches = [
                mock.patch.object(
                    smb, 'create_smb_client', return_value=client
                ),
                mock.patch.object(
                    cli, 'load_upload_state', return_value=state
                ),
                mock.patch.object(cli, 'save_upload_state'),
                mock.patch.object(
                    cli, 'load_convert_state', return_value={}
                ),
                mock.patch.object(
                    cli, 'load_cut_config',
                    return_value=(CUT_SETTINGS, {}),
                ),
                mock.patch.object(
                    cli, 'get_authenticated_service',
                    return_value=object(),
                ),
                mock.patch.object(
                    cli, 'upload_video', side_effect=fake_upload
                ),
            ]
            with patches[0], patches[1], patches[2], patches[3], \
                    patches[4], patches[5], patches[6]:
                cli.main(dict(config))
                self.assertEqual(uploads, ['a.mp4', 'b.mp4'])
                self.assertEqual(list(staging.iterdir()), [])
                opens_after_first_run = client.opens

                cli.main(dict(config))

        self.assertEqual(client.opens, opens_after_first_run)
        self.assertEqual(uploads, ['a.mp4', 'b.mp4'])


class MountUploadTests(unittest.TestCase):
    def test_mount_mode_uploads_without_deleting_sources(self):
        state = {}
        uploads = []

        def fake_upload(youtube, media_path, title, display_name,
                        config, entry, state_arg, description=''):
            uploads.append(Path(media_path).name)
            self.assertTrue(Path(media_path).exists())
            entry.update({
                'video_id': f'id-{title}',
                'playlist_added': True,
            })

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'a.mp4').write_bytes(b'aaa')
            config = {
                'source': 'mount',
                'root_folder': str(root),
                'video_extensions': ['.mp4'],
                'playlist_name': '',
                'privacy_status': 'unlisted',
                'made_for_kids': False,
                'chunk_size_mb': 32,
                'max_retries': 5,
                'remove_local_after_upload': True,
                'remove_local_permanent': True,
            }

            with mock.patch.object(
                cli, 'load_upload_state', return_value=state
            ), mock.patch.object(cli, 'save_upload_state'), \
                    mock.patch.object(
                        cli, 'load_convert_state', return_value={}
                    ), mock.patch.object(
                        cli, 'load_cut_config',
                        return_value=(CUT_SETTINGS, {}),
                    ), mock.patch.object(
                        cli, 'get_authenticated_service',
                        return_value=object(),
                    ), mock.patch.object(
                        cli, 'upload_video', side_effect=fake_upload
                    ):
                cli.main(dict(config))
                self.assertEqual(uploads, ['a.mp4'])
                self.assertTrue((root / 'a.mp4').exists())

                cli.main(dict(config))

        self.assertEqual(uploads, ['a.mp4'])


class MountRenameMigrationTests(unittest.TestCase):
    def test_renames_nas_file_and_keeps_uploaded_entry(self):
        uploads = []

        def fake_upload(youtube, media_path, title, display_name,
                        config, entry, state_arg, description=''):
            uploads.append(Path(media_path).name)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Photos' / 'Uploads'
            root.mkdir(parents=True)
            source = root / 'VID_001.mp4'
            source.write_bytes(b'abc')
            stat = source.stat()
            staging_key = str(Path(tmp) / 'staging' / 'uploaded-copy.mp4')
            state = {
                staging_key: {
                    'size': 3,
                    'mtime': stat.st_mtime,
                    'video_id': 'old-id',
                    'cuts': [],
                    'local_removed': True,
                    'source_name': 'VID_001.mp4',
                },
            }
            names_file = Path(tmp) / 'state' / 'rename_names.json'
            config = {
                'source': 'mount',
                'root_folder': str(root),
                'rename_prefix': 'Trip-',
                'smb': {
                    'server': 'nas',
                    'share': 'home',
                    'folder': 'Photos\\Uploads',
                },
                'video_extensions': ['.mp4'],
                'playlist_name': '',
                'privacy_status': 'unlisted',
                'made_for_kids': False,
                'chunk_size_mb': 32,
                'max_retries': 5,
                'remove_local_after_upload': False,
                'remove_local_permanent': True,
            }

            with mock.patch.object(
                smb, 'RENAME_NAMES_FILE', names_file
            ), mock.patch.object(
                cli, 'load_upload_state', return_value=state
            ), mock.patch.object(cli, 'save_upload_state'), \
                    mock.patch.object(
                        cli, 'load_convert_state', return_value={}
                    ), mock.patch.object(
                        cli, 'load_cut_config',
                        return_value=(CUT_SETTINGS, {}),
                    ), mock.patch.object(
                        cli, 'get_authenticated_service',
                        return_value=object(),
                    ), mock.patch.object(
                        cli, 'upload_video', side_effect=fake_upload
                    ):
                cli.main(dict(config))

            self.assertTrue((root / 'Trip-1.mp4').exists())
            self.assertFalse((root / 'VID_001.mp4').exists())
            self.assertEqual(uploads, [])
            target_key = str((root / 'Trip-1.mp4').resolve())
            self.assertIn(target_key, state)
            self.assertEqual(
                state[target_key].get('source_name'), 'VID_001.mp4'
            )
            self.assertEqual(
                state[target_key].get('renamed_name'), 'Trip-1.mp4'
            )


class SMBRenameUploadTests(unittest.TestCase):
    def _config(self, staging):
        return {
            'source': 'smb',
            'smb': dict(SMB_SETTINGS, rename_prefix='Trip-'),
            'root_folder': str(staging),
            'video_extensions': ['.mp4'],
            'playlist_name': '',
            'privacy_status': 'unlisted',
            'made_for_kids': False,
            'chunk_size_mb': 32,
            'max_retries': 5,
            'remove_local_after_upload': False,
            'remove_local_permanent': True,
        }

    def _run_cli(self, config, client, state, uploads, names_file):
        def fake_upload(youtube, media_path, title, display_name,
                        config, entry, state_arg, description=''):
            uploads.append(Path(media_path).name)
            entry.update({
                'video_id': f'id-{title}',
                'playlist_added': True,
            })

        with mock.patch.object(
            smb, 'RENAME_NAMES_FILE', names_file
        ), mock.patch.object(
            smb, 'create_smb_client', return_value=client
        ), mock.patch.object(
            cli, 'load_upload_state', return_value=state
        ), mock.patch.object(cli, 'save_upload_state'), \
                mock.patch.object(
                    cli, 'load_convert_state', return_value={}
                ), mock.patch.object(
                    cli, 'load_cut_config',
                    return_value=(CUT_SETTINGS, {}),
                ), mock.patch.object(
                    cli, 'get_authenticated_service',
                    return_value=object(),
                ), mock.patch.object(
                    cli, 'upload_video', side_effect=fake_upload
                ):
            cli.main(dict(config))

    def test_renames_share_files_before_downloading(self):
        root = smb.unc_path('nas', 'home', 'videos')
        client = FakeClient({
            ntpath.join(root, 'a.mp4'): (b'aaa', 1000.0),
            ntpath.join(root, 'b.mp4'): (b'bb', 1001.0),
        })
        uploads = []
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            names_file = Path(tmp) / 'rename_names.json'
            self._run_cli(
                self._config(staging), client, {}, uploads, names_file
            )
            saved = json.loads(names_file.read_text(encoding='utf-8'))
        self.assertEqual(uploads, ['Trip-1.mp4', 'Trip-2.mp4'])
        self.assertEqual(
            sorted(ntpath.basename(path) for path in client.files),
            ['Trip-1.mp4', 'Trip-2.mp4'],
        )
        self.assertEqual(saved['upload']['next_number'], 3)

    def test_already_uploaded_file_is_renamed_without_downloading(self):
        root = smb.unc_path('nas', 'home', 'videos')
        remote = ntpath.join(root, 'a.mp4')
        client = FakeClient({remote: (b'aaa', 1000.0)})
        uploads = []
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'staging'
            staging.mkdir(parents=True)
            key = str((staging / 'Trip-1.mp4').resolve())
            state = {
                key: {
                    'size': 3,
                    'mtime': 1000.0,
                    'video_id': 'old-id',
                    'cuts': [],
                    'local_removed': True,
                    'source_name': 'a.mp4',
                },
            }
            names_file = Path(tmp) / 'rename_names.json'
            self._run_cli(
                self._config(staging), client, state, uploads, names_file
            )
        self.assertEqual(uploads, [])
        self.assertEqual(
            list(client.files), [ntpath.join(root, 'Trip-1.mp4')]
        )
        self.assertEqual(client.opens, 0)
        self.assertEqual(
            state[key].get('source_name'), 'a.mp4'
        )


if __name__ == '__main__':
    unittest.main()
