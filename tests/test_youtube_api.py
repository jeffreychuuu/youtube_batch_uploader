import json
import unittest
from types import SimpleNamespace

from googleapiclient.errors import HttpError

from youtube_uploader.youtube_api import build_video_body, is_quota_exceeded


class VideoBodyTests(unittest.TestCase):
    def test_uses_title_and_description(self):
        body = build_video_body('My Video', 'Removed ranges...', {
            'privacy_status': 'unlisted',
            'made_for_kids': False,
        })
        self.assertEqual(body['snippet']['title'], 'My Video')
        self.assertEqual(body['snippet']['description'], 'Removed ranges...')
        self.assertEqual(body['status']['privacyStatus'], 'unlisted')
        self.assertFalse(body['status']['selfDeclaredMadeForKids'])


class QuotaErrorTests(unittest.TestCase):
    def _error(self, status, payload):
        content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return HttpError(
            SimpleNamespace(status=status, reason='error'), content
        )

    def test_detects_quota_exceeded(self):
        error = self._error(403, {
            'error': {
                'errors': [{'reason': 'quotaExceeded'}],
                'status': 'RESOURCE_EXHAUSTED',
            },
        })
        self.assertTrue(is_quota_exceeded(error))

    def test_detects_upload_limit_exceeded(self):
        error = self._error(403, {
            'error': {'errors': [{'reason': 'uploadLimitExceeded'}]},
        })
        self.assertTrue(is_quota_exceeded(error))

    def test_ignores_other_403_errors(self):
        error = self._error(403, {
            'error': {'errors': [{'reason': 'forbidden'}]},
        })
        self.assertFalse(is_quota_exceeded(error))

    def test_detects_upload_limit_reported_as_400(self):
        error = self._error(400, {
            'error': {'errors': [{'reason': 'uploadLimitExceeded'}]},
        })
        self.assertTrue(is_quota_exceeded(error))

    def test_ignores_non_quota_reason_on_server_error(self):
        error = self._error(500, {
            'error': {'errors': [{'reason': 'backendError'}]},
        })
        self.assertFalse(is_quota_exceeded(error))

    def test_falls_back_to_reason_text(self):
        error = self._error(403, b'{"message":"quotaExceeded"}')
        self.assertTrue(is_quota_exceeded(error))


if __name__ == '__main__':
    unittest.main()
