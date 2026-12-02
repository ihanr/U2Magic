import asyncio
import unittest
from unittest import mock

from test_webui_behavior import load_auto_magic_seeds


class ApiFallbackTests(unittest.TestCase):
    def setUp(self):
        with mock.patch('loguru.logger.add'):
            self.auto = load_auto_magic_seeds()

    def test_api_404_stops_after_one_request(self):
        response = mock.MagicMock()
        response.status = 404
        response.__aenter__ = mock.AsyncMock(return_value=response)
        response.__aexit__ = mock.AsyncMock(return_value=False)
        request = self.auto.Request()
        request.session = mock.Mock()
        request.session.request.return_value = response
        with mock.patch.object(self.auto.asyncio, 'sleep', new_callable=mock.AsyncMock) as sleep:
            result = asyncio.run(request.request('https://u2.kysdm.com/api/v1/promotion_specific'))
        self.assertIsNone(result)
        self.assertEqual(request.session.request.call_count, 1)
        sleep.assert_not_awaited()

    def test_temporary_http_failure_still_retries(self):
        response = mock.MagicMock()
        response.status = 503
        response.__aenter__ = mock.AsyncMock(return_value=response)
        response.__aexit__ = mock.AsyncMock(return_value=False)
        request = self.auto.Request()
        request.session = mock.Mock()
        request.session.request.return_value = response
        with mock.patch.object(self.auto.asyncio, 'sleep', new_callable=mock.AsyncMock):
            result = asyncio.run(request.request('https://u2.kysdm.com/api/v1/promotion_specific', retries=1))
        self.assertIsNone(result)
        self.assertEqual(request.session.request.call_count, 2)

    def test_empty_api_response_uses_web_fallback_without_exception(self):
        responses = [
            {'data': {'history': [{'torrent_id': 18486, 'torrent_name': 'candidate', 'torrent_size': 1024}]}},
            {'data': {'promotion_super': [{'private_ratio': '2.33 / 0.00'}]}},
            None,
        ]
        for failed_stage in range(3):
            with self.subTest(failed_stage=failed_stage):
                seed = self.auto.MagicSeed(None)
                seed.magic_info = self.auto.MagicInfo({})
                seed.request = mock.AsyncMock(side_effect=responses[:failed_stage] + [None])
                seed.info_from_u2 = mock.AsyncMock(return_value=('hash', 18486, True))
                self.auto.CONFIG['api_token'] = 'test'
                with mock.patch.object(self.auto.logger, 'exception') as exception:
                    result = asyncio.run(seed.check_torrent('hash', 'candidate', 1024))
                self.assertEqual(result, ('hash', 18486, True))
                seed.info_from_u2.assert_awaited_once_with('hash', 'candidate', 1024)
                exception.assert_not_called()


if __name__ == '__main__':
    unittest.main()
