import asyncio
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from test_webui_behavior import load_auto_magic_seeds, load_webui


class MapQbConfigTests(unittest.TestCase):
    def setUp(self):
        self.webui = load_webui()
        self.auto = load_auto_magic_seeds()
        self.targets = [
            dict(name='map A', host='http://map-a', port=9090, username='user', password='secret-a'),
            dict(name='map B', host='http://map-b', port=9091, username='user', password='secret-b'),
        ]

    def test_runtime_uses_only_the_map_list(self):
        with mock.patch.dict(os.environ, {
            'QB_TARGETS': json.dumps([dict(host='http://regular')]),
            'MAGIC_ALL_QB_TARGETS': json.dumps(self.targets),
            'MAGIC_ALL_QB_HOST': 'http://old-map',
        }):
            parsed = self.auto.parse_map_magic_qbs()
            self.assertEqual([{k: v for k, v in target.items() if k != 'rules'} for target in parsed], self.targets)

    def test_legacy_single_qb_migrates_and_explicit_empty_stays_empty(self):
        legacy = dict(MAGIC_ALL_QB_HOST='http://old-map', MAGIC_ALL_QB_PORT='9090',
                      MAGIC_ALL_QB_USERNAME='user', MAGIC_ALL_QB_PASSWORD='legacy-secret')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'webui_config.json'
            path.write_text(json.dumps(legacy), encoding='utf-8')
            with mock.patch.object(self.webui, 'CONFIG_PATH', path):
                config = self.webui.load_config()
            migrated = json.loads(config['MAGIC_ALL_QB_TARGETS'])
            self.assertEqual(migrated[0]['password'], 'legacy-secret')
            with mock.patch.dict(os.environ, {**legacy, 'MAGIC_ALL_QB_TARGETS': ''}):
                self.assertEqual(self.auto.parse_map_magic_qbs(), migrated)
            with mock.patch.dict(os.environ, {**legacy, 'MAGIC_ALL_QB_TARGETS': '[]'}):
                self.assertEqual(self.auto.parse_map_magic_qbs(), [])
            self.assertEqual(self.webui.map_magic_qb_targets({**legacy, 'MAGIC_ALL_QB_TARGETS': '[]'}), [])

    def test_masked_save_keeps_passwords_after_rename_reorder_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'webui_config.json'
            path.write_text(json.dumps({**self.webui.DEFAULT_CONFIG,
                                        'MAGIC_ALL_QB_TARGETS': json.dumps(self.targets)}), encoding='utf-8')
            with mock.patch.object(self.webui, 'ROOT', root), mock.patch.object(self.webui, 'CONFIG_PATH', path):
                visible = self.webui.public_config(self.webui.load_config())
                self.assertNotIn('secret-a', json.dumps(visible))
                self.assertNotIn('secret-b', json.dumps(visible))
                targets = list(reversed(json.loads(visible['MAGIC_ALL_QB_TARGETS'])))
                targets[0]['name'] = 'renamed'
                targets[1]['password'] = 'replacement'
                visible['MAGIC_ALL_QB_TARGETS'] = json.dumps(targets)
                self.webui.save_config(visible)
                saved = json.loads(self.webui.load_config()['MAGIC_ALL_QB_TARGETS'])
                self.assertEqual([t['password'] for t in saved], ['secret-b', 'replacement'])
                self.assertEqual(saved[0]['name'], 'renamed')
                visible['MAGIC_ALL_QB_TARGETS'] = '[]'
                self.webui.save_config(visible)
                self.assertEqual(self.webui.map_magic_qb_targets(self.webui.load_config()), [])

    def test_legacy_save_moves_secret_to_the_list_without_public_leak(self):
        legacy = dict(MAGIC_ALL_QB_HOST='http://old', MAGIC_ALL_QB_PASSWORD='old-secret')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'webui_config.json'
            path.write_text(json.dumps(legacy), encoding='utf-8')
            with mock.patch.object(self.webui, 'ROOT', root), mock.patch.object(self.webui, 'CONFIG_PATH', path):
                incoming = self.webui.public_config(self.webui.load_config())
                self.assertNotIn('old-secret', json.dumps(incoming))
                self.webui.save_config(incoming)
                config = self.webui.load_config()
                self.assertEqual(config['MAGIC_ALL_QB_PASSWORD'], '')
                self.assertEqual(json.loads(config['MAGIC_ALL_QB_TARGETS'])[0]['password'], 'old-secret')

    def test_invalid_map_list_is_rejected_before_saving(self):
        for raw in ('{invalid', '{}', '[null]', '[{"host":"http://map","port":70000}]',
                    '[{"host":"http://map","port":0}]', '[{"host":"http://map","port":1.5}]'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.webui.map_magic_qb_targets({'MAGIC_ALL_QB_TARGETS': raw})
            with self.subTest(runtime=raw), mock.patch.dict(os.environ, {'MAGIC_ALL_QB_TARGETS': raw}), self.assertRaises(ValueError):
                self.auto.parse_map_magic_qbs()

    def test_connection_test_reports_each_qb_when_one_fails(self):
        healthy = mock.Mock()
        healthy.app.version = 'v5'
        healthy.torrents_info.return_value = [1, 2]
        with mock.patch.object(self.webui, 'load_config', return_value={'MAGIC_ALL_QB_TARGETS': json.dumps(self.targets)}), \
                mock.patch.object(self.webui.qbittorrentapi, 'Client', side_effect=[RuntimeError('secret-a'), healthy]):
            result = self.webui.test_map_magic_qb()['targets']
        self.assertEqual(result, [dict(name='map A', ok=False, error='RuntimeError'),
                                  dict(name='map B', ok=True, version='v5', torrent_count=2)])


class MapQbScanTests(unittest.TestCase):
    def setUp(self):
        self.auto = load_auto_magic_seeds()
        self.run = self.auto.Run.__new__(self.auto.Run)
        self.run.magic_info = self.auto.MagicInfo({})
        self.run.check_torrent = mock.AsyncMock(side_effect=lambda h, name: (h, None, False))
        self.auto.CONFIG['magic_for_all'].update(torrent_num=1, max_seeder_num=2)

    def client(self, name, torrents):
        return types.SimpleNamespace(target_name=name, seeding_torrents_info=mock.Mock(return_value=torrents))

    def torrent(self, name, seeds=1, tracker='http://daydream.dmhy.best/announce'):
        return dict(name=name, total_seeds=seeds, tracker=tracker)

    def test_same_hash_is_checked_once_across_map_qbs(self):
        self.auto.CONFIG['magic_for_all']['torrent_num'] = 10
        self.run.map_clients = [self.client('A', {'same': self.torrent('same'), 'a': self.torrent('a')}),
                                self.client('B', {'same': self.torrent('same'), 'b': self.torrent('b')})]
        asyncio.run(self.run.main())
        hashes = [call.args[0] for call in self.run.check_torrent.await_args_list]
        self.assertEqual(len(hashes), 3)
        self.assertEqual(set(hashes), {'same', 'a', 'b'})

    def test_each_map_qb_gets_one_candidate_when_limit_is_one(self):
        self.run.map_clients = [self.client('A', {'a': self.torrent('a')}),
                                self.client('B', {'b': self.torrent('b')})]
        asyncio.run(self.run.main())
        hashes = [call.args[0] for call in self.run.check_torrent.await_args_list]
        self.assertEqual(hashes, ['a', 'b'])

    def test_limit_is_applied_to_each_map_qb(self):
        self.auto.CONFIG['magic_for_all']['torrent_num'] = 2
        self.run.map_clients = [self.client('A', {h: self.torrent(h) for h in ('a', 'b', 'c')}),
                                self.client('B', {h: self.torrent(h) for h in ('d', 'e', 'f')})]
        with mock.patch.object(self.auto.random, 'sample', side_effect=lambda items, n: items[:n]):
            asyncio.run(self.run.main())
        hashes = [call.args[0] for call in self.run.check_torrent.await_args_list]
        self.assertEqual(hashes, ['a', 'b', 'd', 'e'])

    def test_shared_torrent_does_not_waste_another_nodes_slot(self):
        self.run.map_clients = [self.client('A', {'same': self.torrent('same')}),
                                self.client('B', {'same': self.torrent('same'), 'b': self.torrent('b')})]
        with mock.patch.object(self.auto.random, 'sample', side_effect=lambda items, n: items[:n]):
            asyncio.run(self.run.main())
        self.assertEqual([call.args[0] for call in self.run.check_torrent.await_args_list], ['same', 'b'])

    def test_unused_slots_are_not_added_to_another_qbs_limit(self):
        self.auto.CONFIG['magic_for_all']['torrent_num'] = 2
        self.run.map_clients = [self.client('A', {}),
                                self.client('B', {h: self.torrent(h) for h in ('a', 'b', 'c')})]
        with mock.patch.object(self.auto.random, 'sample', side_effect=lambda items, n: items[:n]):
            asyncio.run(self.run.main())
        self.assertEqual([call.args[0] for call in self.run.check_torrent.await_args_list], ['a', 'b'])

    def test_failed_node_does_not_prevent_another_node_scan(self):
        bad = self.client('offline', {})
        bad.seeding_torrents_info.side_effect = RuntimeError('offline')
        self.run.map_clients = [bad, self.client('online', {'good': self.torrent('good')})]
        asyncio.run(self.run.main())
        self.run.check_torrent.assert_awaited_once_with('good', 'good')

    def test_recent_map_excluded_self_magic_allowed_and_seed_count_is_conservative(self):
        now = int(self.auto.time())
        self.auto.CONFIG['magic_for_all']['torrent_num'] = 10
        self.run.magic_info = self.auto.MagicInfo({
            'map_all:blocked': {'ts': now}, 'self': {'ts': now, 'tid': 123},
            'map_all:expired': {'ts': now - 86400},
        })
        self.run.map_clients = [
            self.client('A', {h: self.torrent(h) for h in ('blocked', 'self', 'expired', 'many')}),
            self.client('B', {'many': self.torrent('many', 9), 'other': self.torrent('other', tracker=None)}),
        ]
        asyncio.run(self.run.main())
        self.assertEqual({call.args[0] for call in self.run.check_torrent.await_args_list}, {'self', 'expired'})


if __name__ == '__main__':
    unittest.main()
