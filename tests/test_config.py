import json
import tempfile
import unittest
from pathlib import Path

from youtube_uploader.config import (
    load_convert_config, load_upload_config, rename_prefix_for,
)


def _write(tmp, name, data):
    path = Path(tmp) / name
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


class ConvertConfigTests(unittest.TestCase):
    def test_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_convert_config(
                _write(tmp, 'convert_config.json', {})
            )
        self.assertFalse(config['remove_original_after_conversion'])
        self.assertFalse(config['remove_original_permanent'])
        self.assertTrue(config['combine'])

    def test_remove_empty_folders_defaults_to_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_convert_config(_write(tmp, 'convert_config.json', {}))
        self.assertFalse(config['remove_empty_folders'])

    def test_remove_empty_folders_must_be_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'remove_empty_folders': 'yes',
                }))

    def test_output_folder_defaults_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_convert_config(_write(tmp, 'convert_config.json', {}))
        self.assertEqual(config['output_folder'], '')

    def test_output_folder_must_be_a_string(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'output_folder': 123,
                }))

    def test_combined_name_source_defaults_to_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_convert_config(_write(tmp, 'convert_config.json', {}))
        self.assertEqual(config['combined_name_source'], 'folder')

    def test_rejects_unknown_combined_name_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'combined_name_source': 'filename',
                }))

    def test_encoder_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_convert_config(_write(tmp, 'convert_config.json', {}))
        self.assertEqual(config['convert_encoder'], 'libx264')
        self.assertEqual(config['convert_quality'], 20)

    def test_rejects_unknown_convert_encoder(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'convert_encoder': 'libx265',
                }))

    def test_rejects_invalid_convert_quality(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'convert_quality': 101,
                }))

    def test_remove_original_needs_no_export_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_convert_config(_write(tmp, 'convert_config.json', {
                'remove_original_after_conversion': True,
            }))
        self.assertTrue(config['remove_original_after_conversion'])

    def test_flags_must_be_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'remove_original_after_conversion': 'yes',
                }))

    def test_combine_must_be_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'combine': 'yes',
                }))



class UploadConfigTests(unittest.TestCase):
    def test_upload_config_is_independent(self):
        with tempfile.TemporaryDirectory() as tmp:
            upload = _write(tmp, 'upload_config.json', {
                'root_folder': '/videos',
                'video_extensions': ['.mp4'],
                'playlist_name': 'P',
            })
            config = load_upload_config(upload)
        self.assertEqual(config['root_folder'], '/videos')
        self.assertEqual(config['playlist_name'], 'P')
        self.assertNotIn('convert_extensions', config)

    def test_missing_config_uses_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            upload = _write(tmp, 'upload_config.json', {})
            config = load_upload_config(upload)
        self.assertEqual(config['privacy_status'], 'unlisted')
        self.assertEqual(config['video_extensions'][0], '.mp4')

    def test_video_extensions_must_start_with_dot(self):
        with tempfile.TemporaryDirectory() as tmp:
            upload = _write(tmp, 'upload_config.json', {
                'video_extensions': ['mp4'],
            })
            with self.assertRaises(SystemExit):
                load_upload_config(upload)

    def test_rejects_invalid_privacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            upload = _write(tmp, 'upload_config.json', {
                'privacy_status': 'secret',
            })
            with self.assertRaises(SystemExit):
                load_upload_config(upload)

    def test_flags_must_be_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            upload = _write(tmp, 'upload_config.json', {
                'remove_local_after_upload': 'yes',
            })
            with self.assertRaises(SystemExit):
                load_upload_config(upload)


class SmbSourceConfigTests(unittest.TestCase):
    def test_convert_source_defaults_to_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_convert_config(_write(tmp, 'convert_config.json', {}))
        self.assertEqual(config['source'], 'local')
        self.assertEqual(config['smb']['server'], '')

    def test_upload_source_defaults_to_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_upload_config(_write(tmp, 'upload_config.json', {}))
        self.assertEqual(config['source'], 'local')
        self.assertEqual(config['smb']['share'], '')

    def test_rejects_unknown_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'source': 'ftp',
                }))

    def test_smb_source_requires_server_share_and_folder(self):
        for key in ('server', 'share', 'folder'):
            with tempfile.TemporaryDirectory() as tmp:
                smb_settings = {'server': 'nas', 'share': 'home', 'folder': 'v'}
                smb_settings.pop(key)
                with self.assertRaises(SystemExit):
                    load_upload_config(_write(tmp, 'upload_config.json', {
                        'source': 'smb',
                        'smb': smb_settings,
                    }))

    def test_smb_source_accepts_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_upload_config(_write(tmp, 'upload_config.json', {
                'source': 'smb',
                'smb': {
                    'server': 'nas',
                    'share': 'home',
                    'folder': 'Photos/Insta360',
                    'username': 'user',
                    'password': 'secret',
                },
            }))
        self.assertEqual(config['source'], 'smb')
        self.assertEqual(config['smb']['folder'], 'Photos/Insta360')

    def test_partial_smb_block_is_filled_with_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_upload_config(_write(tmp, 'upload_config.json', {
                'source': 'smb',
                'smb': {'server': 'nas', 'share': 'home', 'folder': 'v'},
            }))
        self.assertEqual(config['smb']['username'], '')
        self.assertEqual(config['smb']['password'], '')

    def test_rename_prefix_is_shared_and_defaults_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_upload_config(_write(tmp, 'upload_config.json', {
                'rename_prefix': 'Trip-',
            }))
        self.assertEqual(config['rename_prefix'], 'Trip-')
        self.assertEqual(rename_prefix_for(config), 'Trip-')

    def test_legacy_smb_rename_prefix_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_upload_config(_write(tmp, 'upload_config.json', {
                'smb': {'rename_prefix': 'Old-'},
            }))
        self.assertEqual(config['rename_prefix'], '')
        self.assertEqual(rename_prefix_for(config), 'Old-')

    def test_upload_accepts_mount_without_smb_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_upload_config(_write(tmp, 'upload_config.json', {
                'source': 'mount',
                'root_folder': '/Volumes/home/Photos',
            }))
        self.assertEqual(config['source'], 'mount')

    def test_convert_rejects_mount_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'source': 'mount',
                }))

    def test_smb_must_be_an_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'smb': 'nas',
                }))

    def test_root_folder_must_not_be_empty(self):
        for loader, name in (
            (load_convert_config, 'convert_config.json'),
            (load_upload_config, 'upload_config.json'),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(SystemExit):
                    loader(_write(tmp, name, {'root_folder': '   '}))

    def test_root_folder_must_be_a_string(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_convert_config(_write(tmp, 'convert_config.json', {
                    'root_folder': 123,
                }))

    def test_rename_prefix_defaults_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_upload_config(_write(tmp, 'upload_config.json', {}))
        self.assertEqual(config['rename_prefix'], '')

    def test_rename_prefix_must_be_a_string(self):
        for data in ({'rename_prefix': 123}, {'smb': {'rename_prefix': 123}}):
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(SystemExit):
                    load_upload_config(_write(
                        tmp, 'upload_config.json', data
                    ))


if __name__ == '__main__':
    unittest.main()
