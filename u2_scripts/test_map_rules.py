import asyncio
import json
import os
import tempfile
import types
import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from test_webui_behavior import load_auto_magic_seeds, load_webui


class MapRuleTests(unittest.TestCase):
    def setUp(self):
        self.auto = load_auto_magic_seeds()
        self.web = load_webui()

    def test_legacy_rules_are_copied_and_overrides_survive(self):
        config = dict(MAGIC_ALL_INTERVAL='2100', MAGIC_ALL_TORRENT_NUM='1',
                      MAGIC_ALL_MAX_SEEDER_NUM='6', MAGIC_ALL_HOURS='24',
                      MAGIC_ALL_MIN_RM_HR='1', MAGIC_ALL_233_ALL='0',
                      MAGIC_ALL_QB_TARGETS=json.dumps([
                          dict(host='http://a'),
                          dict(host='http://b', rules=dict(interval=3600, hours=12, min_rm_hr=0, **{'233_all': True}))]))
        targets = self.web.map_magic_qb_targets(config)
        self.assertEqual(targets[0]['rules'], dict(interval=2100, torrent_num=1,
                         max_seeder_num=6, hours=24, min_rm_hr=1.0, **{'233_all': False}))
        self.assertEqual(targets[1]['rules']['interval'], 3600)
        self.assertEqual(targets[1]['rules']['min_rm_hr'], 0)
        with mock.patch.dict(os.environ, config):
            self.assertEqual(self.auto.parse_map_magic_qbs(), targets)

    def test_invalid_rules_are_rejected(self):
        for rules in ([], {'interval': 0}, {'torrent_num': 1.5}, {'hours': -1},
                      {'min_rm_hr': 'NaN'}, {'233_all': 'maybe'}, {'max_seeder_num': -1}):
            config = {'MAGIC_ALL_QB_TARGETS': json.dumps([dict(host='http://a', rules=rules)])}
            with self.subTest(rules=rules), self.assertRaises(ValueError):
                self.web.map_magic_qb_targets(config)

    def test_partial_save_inherits_saved_custom_rules_and_keeps_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            path=root/'webui_config.json'
            path.write_text(json.dumps(dict(self.web.DEFAULT_CONFIG, MAGIC_ALL_INTERVAL='2100',
                MAGIC_ALL_TORRENT_NUM='1', MAGIC_ALL_MAX_SEEDER_NUM='6', MAGIC_ALL_233_ALL='0',
                MAGIC_ALL_QB_TARGETS=json.dumps([dict(host='http://a', password='fixture-secret')]))))
            with mock.patch.object(self.web, 'ROOT', root), mock.patch.object(self.web, 'CONFIG_PATH', path):
                saved=self.web.save_config({'MAGIC_ALL_QB_TARGETS': json.dumps([dict(host='http://a')])})
            target=json.loads(saved['MAGIC_ALL_QB_TARGETS'])[0]
            self.assertEqual(target['rules']['interval'], 2100)
            self.assertEqual(target['rules']['torrent_num'], 1)
            self.assertFalse(target['rules']['233_all'])
            self.assertEqual(target['password'], 'fixture-secret')

    def test_map_round_uses_each_nodes_rules_and_lifetime(self):
        run = self.auto.Run.__new__(self.auto.Run)
        run.magic_info = self.auto.MagicInfo({})
        def client(name, hours, seeds, all233):
            return types.SimpleNamespace(target_name=name, map_rules=dict(interval=2100, torrent_num=1,
                max_seeder_num=seeds, hours=hours, min_rm_hr=1, **{'233_all': all233}),
                seeding_torrents_info=lambda keys: {name: dict(name=name, total_seeds=3, tracker='http://daydream.dmhy.best/announce')})
        run.map_clients = [client('a', 12, 2, False), client('b', 48, 5, True)]
        run.check_torrent = mock.AsyncMock(side_effect=lambda h, name: (h, 123, False))
        run.send_magic = mock.AsyncMock()
        asyncio.run(run.main())
        run.check_torrent.assert_awaited_once_with('b', 'b')
        run.send_magic.assert_awaited_once_with('b', 123, dict(user='ALL', hours=48, ur=2.33, dr=0), 'map')

    def test_magic_expiry_is_not_the_budget_window(self):
        now = int(self.auto.time())
        ledger = self.auto.MagicInfo({'map_all:long': {'ts': now-90000, 'expires_at': now+80000},
                                    'map_all:short': {'ts': now-100, 'expires_at': now-1}})
        ledger.del_unused()
        self.assertIn('map_all:long', ledger)
        self.assertNotIn('map_all:short', ledger)

    def test_pending_cost_cannot_be_deleted_by_another_worker(self):
        ledger = self.auto.MagicInfo({'budget:one': {'amount': 900, 'ts': int(self.auto.time()), 'pending': True},
                                     'hash': {'reserved': int(self.auto.time()), 'tid': 1}})
        ledger.del_unused()
        self.assertEqual(ledger.cost(), 900)
        self.assertIn('hash', ledger)

    def sender(self, price=600, reply='<script>ok</script>'):
        seed = self.auto.MagicSeed(None)
        seed.magic_form_data = mock.AsyncMock(return_value={})
        seed.confirm_magic = mock.AsyncMock(return_value=731 if reply == '<script>ok</script>' else None)
        seed.magic_info = self.auto.MagicInfo({})
        async def request(url, **kwargs):
            if '?test=1' in url:
                await asyncio.sleep(0.01)
                return json.dumps(dict(status='operational', price=f'<span title="{price}"></span>'))
            # Reservation must already be durable when U2 receives the POST.
            saved = json.loads(Path(self.auto.CONFIG['data_path']).read_text())
            reservations = [r for r in saved.values() if r.get('pending')]
            self.assertTrue(reservations)
            self.assertTrue(kwargs['data']['comment'].startswith('u2-auto-'))
            seed.magic_info.del_unused()
            return reply
        seed.request = mock.AsyncMock(side_effect=request)
        return seed

    def test_concurrent_workers_share_one_atomic_budget(self):
        seed = self.sender()
        other = self.auto.MagicSeed(None)
        other.request, other.magic_form_data = seed.request, seed.magic_form_data
        other.confirm_magic = seed.confirm_magic
        self.auto.CONFIG['total_uc_max'] = 1000
        data = dict(user='ALL', hours=12, ur=1, dr=0)
        with ThreadPoolExecutor(2) as executor:
            futures = [executor.submit(asyncio.run, worker.send_magic(h, tid, data, 'map'))
                       for worker, h, tid in ((seed, 'a', 1), (other, 'b', 2))]
            [f.result(timeout=5) for f in futures]
        actual = [c for c in seed.request.await_args_list if '?test=1' not in c.args[0]]
        self.assertEqual(len(actual), 1)
        self.assertEqual(seed.magic_info.cost(), 600)

    def test_uncertain_post_keeps_cost_and_blocks_duplicate(self):
        seed = self.sender(reply=None)
        data = dict(user='ALL', hours=12, ur=1, dr=0)
        asyncio.run(seed.send_magic('a', 1, data, 'map'))
        asyncio.run(seed.send_magic('a', 1, data, 'map'))
        self.assertEqual(seed.request.await_count, 2)
        self.assertEqual(seed.magic_info.cost(), 600)
        self.assertEqual(seed.magic_info['map_all:a']['error'], 'send_uncertain')

    def test_same_tid_and_scope_is_blocked_across_hashes_and_restart(self):
        seed = self.sender(price=100)
        all_free = dict(user='ALL', hours=48, ur=1, dr=0)
        asyncio.run(seed.send_magic('a', 42, all_free, 'map'))
        self.auto.Run()
        now = int(self.auto.time())
        with mock.patch.object(self.auto, 'time', return_value=now + 25 * 3600):
            seed.magic_info.del_unused()
            asyncio.run(seed.send_magic('b', '42', all_free, 'map'))
            asyncio.run(seed.send_magic('b', 42, dict(user='SELF', hours=24, ur=2.33, dr=1), 'map'))
        self.assertEqual(seed.request.await_count, 4)
        self.assertNotIn('map_all:b', seed.magic_info)
        self.assertTrue(seed.magic_info['b'].get('expires_at'))

    def test_legacy_paid_record_blocks_only_its_scope_across_hashes(self):
        seed = self.sender(price=100)
        path = Path(self.auto.CONFIG['data_path'])
        path.write_text(json.dumps({'a': dict(tid=42, ts=int(self.auto.time()), uc=100)}), encoding='utf-8')
        self.auto.Run()
        asyncio.run(seed.send_magic('b', 42, dict(user='SELF', hours=24, ur=2.33, dr=1)))
        self.assertEqual(seed.request.await_count, 0)
        asyncio.run(seed.send_magic('b', 42, dict(user='ALL', hours=24, ur=1, dr=0), 'map'))
        self.assertEqual(seed.request.await_count, 2)

    def test_uncertain_receipt_blocks_a_different_hash_in_the_same_scope(self):
        seed = self.sender(reply='<script>/* unknown outcome */</script>')
        seed.confirm_magic = mock.AsyncMock(return_value=None)
        data = dict(user='ALL', hours=12, ur=1, dr=0)
        self.assertIsNone(asyncio.run(seed.send_magic('a', 1, data, 'map')))
        asyncio.run(seed.send_magic('b', 1, data, 'map'))
        self.assertEqual(seed.request.await_count, 2)
        self.assertEqual(seed.magic_info.cost(), 600)
        self.assertEqual(seed.magic_info['map_all:a']['error'], 'send_uncertain')

    def test_receipt_requires_the_submission_marker_and_matching_torrent(self):
        seed = self.auto.MagicSeed(None)
        def detail(tid, marker):
            return (f'<table><tr><td><a href="details.php?id={tid}">Torrent</a></td></tr></table>'
                    f'<fieldset><legend>Comment</legend><div>{marker}</div></fieldset>')
        body = '<script>location.href="promotion.php?action=detail&id=98";</script>'
        seed.request = mock.AsyncMock(side_effect=[detail(99, 'u2-auto-abc'), '',
            detail(42, 'u2-auto-other'), '', detail(42, 'u2-auto-abc')])
        self.assertIsNone(asyncio.run(seed.confirm_magic(body, 42, 'u2-auto-abc')))
        self.assertIsNone(asyncio.run(seed.confirm_magic(body, 42, 'u2-auto-abc')))
        self.assertEqual(asyncio.run(seed.confirm_magic(body, 42, 'u2-auto-abc')), 98)

    def test_ambiguous_post_is_confirmed_by_matching_promotion_history(self):
        seed = self.auto.MagicSeed(None)
        seed.magic_form_data = mock.AsyncMock(return_value={})
        marker = ''
        async def request(url, method='get', **kwargs):
            nonlocal marker
            if '?test=1' in url:
                return json.dumps(dict(status='operational', price='<span title="100"></span>'))
            if method == 'post':
                marker = kwargs['data']['comment']
                return None  # The POST may have completed at U2 despite the missing response.
            params = kwargs['params']
            if params['action'] == 'list':
                return ('<table width="99%"><tr><td>98</td>'
                        '<td><a href="details.php?id=42">Torrent</a></td></tr></table>')
            self.assertEqual(params, dict(action='detail', id=98))
            return f'<fieldset><legend>Comment</legend><div>{marker}</div></fieldset>'
        seed.request = mock.AsyncMock(side_effect=request)
        self.assertTrue(asyncio.run(seed.send_magic('a', 42, dict(user='ALL', hours=24, ur=1, dr=0), 'map')))
        sends = [call for call in seed.request.await_args_list if call.kwargs.get('method') == 'post'
                 and '?test=1' not in call.args[0]]
        self.assertEqual(len(sends), 1)
        self.assertIs(sends[0].kwargs.get('allow_redirects'), False)
        quote, = [call for call in seed.request.await_args_list if '?test=1' in call.args[0]]
        self.assertIs(quote.kwargs.get('allow_redirects'), False)
        self.assertEqual(seed.magic_info['budget:' + marker.removeprefix('u2-auto-')]['promotion_id'], 98)

    def test_corrupt_or_wrong_shape_ledger_stops_startup_without_overwrite(self):
        path = Path(self.auto.CONFIG['data_path'])
        for content in ('', '{"budget:crash":', '[]', '{"hash":null}',
                        '{"budget:bad":{"amount":"broken","ts":1}}'):
            with self.subTest(content=content):
                path.write_text(content, encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'ledger'):
                    self.auto.Run()
                self.assertEqual(path.read_text(encoding='utf-8'), content)

    def test_records_show_pending_and_uncertain_uc_from_durable_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = int(self.auto.time())
            (root / 'auto_magic_seeds.data.txt').write_text(json.dumps({
                'budget:pending': dict(amount=200, ts=now, pending=True, record_key='map_all:ha', torrent_id=1),
                'budget:uncertain': dict(amount=300, ts=now, uncertain=True, record_key='hb', torrent_id=2,
                                         source='map', scope='SELF'),
            }), encoding='utf-8')
            with mock.patch.object(self.web, 'ROOT', root), mock.patch.object(self.web, 'LOG_DIR', root / 'logs'):
                rows = {row['tid']: row for row in self.web.read_magic_records()}
            self.assertEqual(set(rows), {'1', '2'})
            self.assertEqual({row['status'] for row in rows.values()}, {'待确认'})
            self.assertIn('200', rows['1']['note'])
            self.assertIn('300', rows['2']['note'])
            self.assertEqual((rows['2']['source'], rows['2']['user']), ('地图炮', '自己'))

    def test_invalid_ledger_leaves_dashboard_available_with_unknown_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / 'auto_magic_seeds.data.txt'
            with mock.patch.object(self.web, 'ROOT', root), mock.patch.object(self.web, 'LOG_DIR', root / 'logs'), \
                    mock.patch.object(self.web, 'load_config', return_value={}):
                for content in (b'\xff', b'{"hash":null}'):
                    with self.subTest(content=content):
                        ledger.write_bytes(content)
                        self.assertFalse(self.web.read_console_snapshot()['budget']['available'])

    def test_short_own_magic_is_renewed_at_the_nodes_threshold(self):
        seed = self.sender(price=100)
        now = int(self.auto.time())
        seed.magic_info = self.auto.MagicInfo({'a': {'tid': 1, 'ts': now-84600, 'expires_at': now+1800}})
        asyncio.run(seed.send_magic('a', 1, dict(user='SELF', hours=12, ur=2.33, dr=1),
                                    'map', min_remaining=3600))
        self.assertEqual(seed.request.await_count, 2)
        self.assertAlmostEqual(seed.magic_info['a']['expires_at']-now, 43200, delta=2)

    def test_each_map_worker_sleeps_its_own_interval(self):
        for interval in (2100, 3600):
            run = self.auto.Run.__new__(self.auto.Run)
            run.map_clients = [types.SimpleNamespace(map_rules={'interval': interval})]
            run.main = mock.AsyncMock()
            with mock.patch.object(self.auto, 'sleep', side_effect=KeyboardInterrupt) as sleep:
                with self.assertRaises(KeyboardInterrupt):
                    run.magic_for_all()
                sleep.assert_called_once_with(interval)

    def test_runtime_creates_separate_workers_without_starting_regular(self):
        run = self.auto.Run.__new__(self.auto.Run)
        run.map_clients = [types.SimpleNamespace(target_name='a'), types.SimpleNamespace(target_name='b')]
        self.auto.CONFIG['magic_for_all']['enable'] = True
        self.auto.CONFIG['magic_for_self']['enable'] = False
        with mock.patch.object(self.auto, 'ThreadPoolExecutor') as executor:
            run.run()
        submitted = executor.return_value.__enter__.return_value.submit.call_args_list
        self.assertEqual([c.args[0].__self__.map_clients for c in submitted], [[run.map_clients[0]], [run.map_clients[1]]])

    def test_restart_recovers_unknown_post_without_resending_or_refreshing_cost(self):
        now = int(self.auto.time())
        path = Path(self.auto.CONFIG['data_path'])
        path.write_text(json.dumps({'budget:crash': dict(amount=100, ts=now-30, pending=True,
            record_key='map_all:a', torrent_id=1, expires_at=now+43200)}))
        run = self.auto.Run()
        self.assertTrue(run.magic_info.active('map_all:a'))
        self.assertEqual(run.magic_info['budget:crash']['ts'], now-30)
        self.assertFalse(run.magic_info['budget:crash'].get('pending'))
        self.assertEqual(run.magic_info.cost(), 100)

    def test_cost_expires_after24h_while48h_map_remains_active(self):
        seed = self.sender(price=100)
        now = int(self.auto.time())
        with mock.patch.object(self.auto, 'time', return_value=now):
            asyncio.run(seed.send_magic('a', 1, dict(user='ALL', hours=48, ur=1, dr=0), 'map'))
        with mock.patch.object(self.auto, 'time', return_value=now+90000):
            seed.magic_info.del_unused()
            self.assertTrue(seed.magic_info.active('map_all:a'))
            self.assertEqual(seed.magic_info.cost(), 0)

    def test_separate_worker_threads_share_hash_lease_and_choose_alternate(self):
        entered, release = threading.Event(), threading.Event()
        checked = []
        self.auto.CONFIG['magic_for_all']['torrent_num'] = 1
        self.auto.MagicSeed.magic_info = self.auto.MagicInfo({})
        def worker(name, hashes):
            run = self.auto.Run.__new__(self.auto.Run)
            run.map_clients = [types.SimpleNamespace(target_name=name, seeding_torrents_info=lambda keys:
                {h:dict(name=h,total_seeds=1,tracker='http://daydream.dmhy.best/announce') for h in hashes})]
            async def check(h, name):
                checked.append(h)
                if h == 'shared':
                    entered.set()
                    await asyncio.get_running_loop().run_in_executor(None, release.wait, 3)
                return h, None, False
            run.check_torrent = check
            return run
        a,b=worker('A',['shared']),worker('B',['shared','alternate'])
        with ThreadPoolExecutor(2) as executor:
            first=executor.submit(asyncio.run,a.main())
            try:
                self.assertTrue(entered.wait(3))
                executor.submit(asyncio.run,b.main()).result(timeout=3)
            finally:
                release.set()
            first.result(timeout=3)
        self.assertEqual(checked,['shared','alternate'])
        self.assertEqual(self.auto.MagicSeed.map_inflight,set())

    def test_legacy_cost_migration_is_once_only_across_restarts(self):
        now=int(self.auto.time())
        Path(self.auto.CONFIG['data_path']).write_text(json.dumps({'a':dict(tid=1,ts=now,spent_uc=100)}))
        with mock.patch.object(self.auto,'time',return_value=now):
            self.auto.Run()
        with mock.patch.object(self.auto,'time',return_value=now+60):
            run=self.auto.Run()
            events=[r for k,r in run.magic_info.items() if k.startswith('budget:')]
            self.assertEqual(len(events),1)
            self.assertEqual(events[0]['ts'],now)
            self.assertEqual(run.magic_info.cost(),100)


if __name__ == '__main__':
    unittest.main()
