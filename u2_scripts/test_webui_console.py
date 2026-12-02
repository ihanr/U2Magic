import base64
import importlib
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from test_webui_behavior import load_webui

HASH = 'a' * 40
def line(message, stamp='2026-10-23 14:20:00.000', level='INFO'):
    return f'{stamp} | {level:8} | __main__:main:123 - {message}'


class ConsoleDataTests(unittest.TestCase):
    def module(self):
        return importlib.import_module('webui_events')

    def test_success_and_existence_are_different_and_mirrors_count_once(self):
        sent=line(f'Sent a 1x upload and 0x download magic to torrent {HASH}, tid: 123, source map, user all, duration 12h, uc usage 100, 24h total 100')
        exists=line(f'Torrent {HASH}, id: 123: 2.33x upload magic existed!',stamp='2026-10-23 14:20:01.000')
        result=self.module().summarize_logs([sent,sent,exists])
        self.assertEqual(result['summary']['sent_magics'],1)
        self.assertEqual(result['summary']['sent_torrents'],1)
        self.assertEqual(result['summary']['spent_uc'],100)
        self.assertEqual(result['summary']['skipped'],1)
        self.assertIn('全员',next(e['title'] for e in result['events'] if e['kind']=='sent'))
        self.assertIn('12 小时',next(e['detail'] for e in result['events'] if e['kind']=='sent'))

    def test_repeated_candidates_are_grouped_but_not_claimed_as_sends(self):
        result=self.module().summarize_logs([line('[CA1] 1 candidate torrent(s) passed qB filters',stamp=f'2026-10-23 14:20:{n:02}.000') for n in range(12)])
        self.assertEqual(len(result['events']),1)
        self.assertEqual(result['events'][0]['count'],12)
        self.assertEqual(result['summary']['sent_magics'],0)

    def test_known_warning_types_are_chinese_and_raw_is_redacted(self):
        messages=[
            'Failed to connect to qbittorrent on http://user:pw@host:9090/api?token=abc-secret due to ConnectTimeout',
            f'Torrent {HASH}, name: sample: U2 history did not match qB metadata, retry later.',
            'U2 API returned HTTP 404, using web fallback | https://u2.kysdm.com/api/v1/history?token=abc-secret&hash=abc',
            "Unknown response | data: {'password':'pw-secret','nexusphp_u2':'cookie-secret'}",
        ]
        result=self.module().summarize_logs([line(msg,level='WARNING',stamp=f'2026-10-23 14:20:0{i}.000') for i,msg in enumerate(messages)])
        raw=json.dumps(result,ensure_ascii=False)
        for secret in ('abc-secret','pw-secret','cookie-secret','user:pw@'):
            self.assertNotIn(secret,raw)
        kinds={e['kind'] for e in result['events']}
        self.assertTrue({'qb_error','mismatch','fallback'}.issubset(kinds))

    def test_budget_uses_rolling_events_and_pending_without_double_counting(self):
        now=int(time.time())
        data={'budget:new':dict(ts=now-30,amount=100), 'budget:old':dict(ts=now-90000,amount=500),
              'budget:pending':dict(ts=now-90000,amount=50,pending=True),
              HASH:dict(spent_uc=150,budget_managed=True), 'legacy':dict(spent_uc=20)}
        result=self.module().summarize_budget(data,dict(TOTAL_UC_MAX='1000',UC_MAX='500'),now)
        self.assertEqual(result['used'],170)
        self.assertEqual(result['reserved'],50)
        self.assertTrue(result['conservative'])
        self.assertEqual(result['limit'],1000)

    def test_node_names_in_derived_titles_are_also_redacted(self):
        result=self.module().summarize_logs([line('[http://name:secret@qb:9090?token=my-secret] 1 candidate torrent(s) passed qB filters')])
        self.assertNotIn('my-secret',json.dumps(result))
        self.assertNotIn('name:secret@',json.dumps(result))

    def test_full_unquoted_authorization_and_cookie_headers_are_hidden(self):
        for text in ('Authorization: Bearer fixture-token', 'Cookie: sid=fixture-one; uid=fixture-two'):
            with self.subTest(text=text):
                result=self.module().redact(text)
                self.assertNotIn('fixture-',result)

    def test_regular_qb_connection_test_continues_after_a_failed_node(self):
        web=load_webui()
        good=mock.Mock()
        good.app.version='v5'
        good.app.web_api_version='2.11'
        good.torrents_info.return_value=[1]
        targets=[dict(name='bad',host='http://bad',port=9090,username='',password='secret'),
                 dict(name='good',host='http://good',port=9090,username='',password='secret')]
        with mock.patch.object(web,'load_config',return_value={'QB_TARGETS':json.dumps(targets)}), \
             mock.patch.object(web.qbittorrentapi,'Client',side_effect=[RuntimeError('private-secret'),good]):
            result=web.test_qb()['targets']
        self.assertEqual([r['ok'] for r in result],[False,True])
        self.assertEqual(result[1]['torrent_count'],1)
        self.assertNotIn('private-secret',json.dumps(result))


class ConsoleHttpTests(unittest.TestCase):
    def setUp(self):
        self.web=load_webui()
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.web.ROOT=root
        self.web.CONFIG_PATH=root/'webui_config.json'
        self.web.LOG_DIR=root/'logs'
        self.web.CONFIG_PATH.write_text(json.dumps(self.web.DEFAULT_CONFIG),encoding='utf-8')
        self.web.auth_credentials=lambda:('tester','fixture-password')
        self.server=self.web.ThreadingHTTPServer(('127.0.0.1',0),self.web.Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base=f'http://127.0.0.1:{self.server.server_port}'
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self,path,auth=True):
        headers={}
        if auth: headers['Authorization']='Basic '+base64.b64encode(b'tester:fixture-password').decode()
        return self.opener.open(urllib.request.Request(self.base+path,headers=headers),timeout=5)

    def test_dashboard_requires_auth_and_does_not_connect_or_leak_credentials(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.get('/api/dashboard',False)
        self.assertEqual(error.exception.code,401)
        with mock.patch.object(self.web.qbittorrentapi,'Client',side_effect=AssertionError('must not connect')):
            with self.get('/api/dashboard') as response: result=json.load(response)
        self.assertTrue(result['ok'])
        self.assertEqual(result['summary']['sent_magics'],0)
        self.assertFalse(result['budget']['available'])

    def test_asset_routes_serve_only_allowlisted_files(self):
        for path in ('/assets/console.css','/assets/console.js'):
            with self.get(path) as response:
                self.assertEqual(response.status,200)
                self.assertIn('no-cache',response.headers.get('Cache-Control',''))
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.get('/assets/../webui_config.json')
        self.assertEqual(error.exception.code,404)

    def test_compatibility_raw_log_endpoint_also_redacts_headers(self):
        (self.web.ROOT/'auto_magic_seeds.log').write_text(line('Authorization: Bearer fixture-header-secret'),encoding='utf-8')
        with self.get('/api/logs') as response: result=json.load(response)
        self.assertNotIn('fixture-header-secret',result['logs'])

    def test_html_is_the_sidebar_design_not_the_old_scrolling_layout(self):
        with self.get('/') as response: html=response.read().decode()
        self.assertIn('id="sidebar"',html)
        self.assertIn('/assets/console.js',html)
        self.assertNotIn('id="logs"',html)


if __name__=='__main__':
    unittest.main()
