import asyncio
import importlib
import json
import os
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from magic_settings import config_revision, load_settings
from test_webui_behavior import load_auto_magic_seeds

try:
    control = importlib.import_module('magic_control')
except ModuleNotFoundError:
    control = None


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(control, 'Independent group controller is missing')
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.command = Path(self.directory.name) / 'command.json'
        self.status = Path(self.directory.name) / 'status.json'
        self.desired = dict(regular=False, map=False)
        self.revisions = dict(regular=0, map=0)
        self.config_revisions = dict(regular='', map='')
        self.release = threading.Event()
        self.started = []
        self.events = {}
        self.thread = None
        self.publish()
        self.addCleanup(self.shutdown)

    def publish(self, shutdown=False, **changes):
        for mode, requested in changes.items():
            self.desired[mode] = requested
            self.revisions[mode] += 1
        control.write_json(self.command, dict(session='fixture', requested=self.desired,
                           revisions=self.revisions, config_revisions=self.config_revisions, shutdown=shutdown))

    def launch(self, factory=None, **options):
        def default_factory(mode, stop):
            self.started.append(mode)
            self.events[mode] = stop
            return [stop.wait]
        self.thread = threading.Thread(target=control.run_controlled,
            args=(factory or default_factory, self.command, self.status, 'fixture'), kwargs=options, daemon=True)
        self.thread.start()

    def wait(self, condition, timeout=3):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            status = control.read_json(self.status)
            if condition(status):
                return status
            time.sleep(0.01)
        self.fail(f'Controller state did not converge: {control.read_json(self.status)}')

    def state(self, mode, state):
        return self.wait(lambda status: status.get('modes', {}).get(mode, {}).get('state') == state)

    def shutdown(self):
        self.release.set()
        if self.thread:
            self.publish(shutdown=True)
            self.thread.join(3)
            self.assertFalse(self.thread.is_alive(), 'Controller did not drain')

    def test_atomic_json_reader_rejects_non_objects_and_corruption(self):
        self.assertEqual(control.read_json(self.status), {})
        for value in ('[]', 'null', '{broken'):
            self.status.write_text(value)
            self.assertEqual(control.read_json(self.status), {})
        control.write_json(self.status, {'value': '中文'})
        self.assertEqual(control.read_json(self.status), {'value': '中文'})

    def test_atomic_write_retries_transient_windows_reader_sharing_violation(self):
        replace = os.replace
        with mock.patch.object(control.os, 'replace', side_effect=[PermissionError(), None]) as patched:
            def replace_after_reader_closes(source, destination):
                if patched.call_count == 1:
                    raise PermissionError('temporary reader sharing violation')
                return replace(source, destination)
            patched.side_effect = replace_after_reader_closes
            control.write_json(self.status, {'state': 'running'})
        self.assertEqual(control.read_json(self.status), {'state': 'running'})

    def test_atomic_read_retries_transient_windows_replacement_sharing_violation(self):
        with mock.patch.object(Path, 'read_text', side_effect=[PermissionError(), '{"state":"running"}']):
            self.assertEqual(control.read_json(self.status), {'state': 'running'})

    def test_only_requested_group_starts_and_stop_leaves_other_running(self):
        self.launch()
        self.publish(map=True)
        self.state('map', 'running')
        self.assertEqual(self.started, ['map'])
        self.publish(regular=True)
        self.state('regular', 'running')
        regular_event = self.events['regular']
        self.publish(map=False)
        state = self.state('map', 'stopped')
        self.assertEqual(state['modes']['regular']['state'], 'running')
        self.assertFalse(regular_event.is_set())
        self.assertEqual(state['pid'], os.getpid())
        self.assertEqual(state['parent_pid'], os.getppid())

    def test_new_group_start_uses_its_requested_snapshot_and_keeps_other_worker(self):
        loaded = []
        workers = {}
        def load_config(mode, revision):
            loaded.append((mode, revision))
            return {'fixture': revision}

        def factory(mode, stop, settings):
            workers[mode] = (stop, settings)
            return [stop.wait]

        self.config_revisions['regular'] = 'a' * 64
        self.publish(regular=True)
        self.launch(factory, load_group_config=load_config)
        self.state('regular', 'running')
        regular_event, regular_settings = workers['regular']
        self.config_revisions.update(regular='b' * 64, map='c' * 64)
        self.publish(map=True)
        status = self.state('map', 'running')['modes']
        self.assertEqual(loaded, [('regular', 'a' * 64), ('map', 'c' * 64)])
        self.assertIs(workers['regular'][0], regular_event)
        self.assertEqual(regular_settings['fixture'], 'a' * 64)
        self.assertFalse(regular_event.is_set())
        self.assertEqual(workers['map'][1]['fixture'], 'c' * 64)
        self.assertEqual(status['regular']['config_revision'], 'a' * 64)
        self.assertEqual(status['map']['config_revision'], 'c' * 64)

    def test_failed_reinitialization_keeps_last_applied_config_revision(self):
        def factory(mode, stop, settings):
            return [stop.wait] if settings == 'a' * 64 else []

        self.config_revisions['map'] = 'a' * 64
        self.publish(map=True)
        self.launch(factory, load_group_config=lambda mode, revision: revision)
        self.state('map', 'running')
        self.publish(map=False)
        self.assertEqual(self.state('map', 'stopped')['modes']['map']['config_revision'], 'a' * 64)
        self.config_revisions['map'] = 'b' * 64
        self.publish(map=True)
        self.assertEqual(self.state('map', 'error')['modes']['map']['config_revision'], 'a' * 64)

    def test_heartbeat_continues_during_initialization_and_stop_drains_it(self):
        entered = threading.Event()
        called = []
        def factory(mode, stop):
            entered.set()
            self.release.wait(3)
            return [lambda: called.append(mode)]
        self.publish(map=True)
        self.launch(factory)
        self.assertTrue(entered.wait(2))
        first = self.state('map', 'starting')['updated_at']
        self.wait(lambda status: status.get('updated_at', 0) > first, timeout=1)
        self.publish(map=False)
        self.state('map', 'stopping')
        self.release.set()
        self.state('map', 'stopped')
        self.assertEqual(called, [])

    def test_repeated_start_does_not_duplicate_and_restart_waits_for_drain(self):
        def factory(mode, stop):
            self.started.append(mode)
            def work():
                stop.wait()
                self.release.wait(3)
            return [work]
        self.publish(regular=True)
        self.launch(factory)
        self.state('regular', 'running')
        self.publish(regular=True)
        self.wait(lambda s: s.get('modes', {}).get('regular', {}).get('revision') == 2)
        self.assertEqual(self.started, ['regular'])
        self.publish(regular=False)
        self.state('regular', 'stopping')
        self.publish(regular=True)
        self.wait(lambda s: s.get('modes', {}).get('regular', {}).get('revision') == 4)
        self.assertEqual(self.started, ['regular'])
        self.release.set()
        self.wait(lambda s: len(self.started) == 2
                  and s.get('modes', {}).get('regular', {}).get('state') == 'running')

    def test_failed_start_has_safe_error_and_never_retries_same_revision(self):
        def factory(mode, stop):
            self.started.append(mode)
            raise ValueError('fixture-secret-host-and-password')
        self.publish(map=True)
        self.launch(factory)
        status = self.state('map', 'error')
        self.assertEqual(status['modes']['map']['error'], 'ValueError')
        first = status['updated_at']
        self.wait(lambda s: s.get('updated_at', 0) > first + 0.3)
        self.assertEqual(self.started, ['map'])
        self.assertNotIn('fixture-secret', self.status.read_text())
        self.publish(map=True)
        self.wait(lambda s: len(self.started) == 2
                  and s.get('modes', {}).get('map', {}).get('state') == 'error')

    def test_stop_after_failed_start_clears_error_and_acknowledges_stopped(self):
        self.publish(map=True)
        self.launch(lambda mode, stop: [])
        self.state('map', 'error')
        self.publish(map=False)
        status = self.state('map', 'stopped')
        self.assertEqual(status['modes']['map']['revision'], 2)
        self.assertEqual(status['modes']['map']['error'], '')
        self.assertFalse(status['modes']['map']['requested'])

    def test_empty_group_and_unexpected_worker_exit_report_errors(self):
        self.publish(regular=True, map=True)
        self.launch(lambda mode, stop: [] if mode == 'regular' else [lambda: None])
        self.state('regular', 'error')
        status = self.state('map', 'error')
        self.assertEqual(status['modes']['regular']['error'], 'ValueError')
        self.assertEqual(status['modes']['map']['error'], 'RuntimeError')

    def test_wrong_session_and_stale_revision_fail_closed_without_resurrection(self):
        self.publish(regular=True)
        self.launch()
        self.state('regular', 'running')
        control.write_json(self.command, dict(session='stale', requested=self.desired,
            revisions=self.revisions, shutdown=False))
        self.state('regular', 'stopped')
        self.publish()
        first = control.read_json(self.status)['updated_at']
        self.wait(lambda s: s.get('updated_at', 0) > first + 0.3)
        self.assertEqual(self.started, ['regular'])
        self.publish(regular=True)
        self.state('regular', 'running')
        control.write_json(self.command, dict(session='fixture', requested=self.desired,
            revisions=dict(regular=1, map=0), shutdown=False))
        self.state('regular', 'stopped')

    def test_shutdown_acknowledges_stop_revision_while_submitted_work_drains(self):
        def factory(mode, stop):
            def work():
                stop.wait()
                self.release.wait(3)
            return [work]
        self.publish(regular=True)
        self.launch(factory)
        self.state('regular', 'running')
        self.publish(shutdown=True, regular=False, map=False)
        status = self.state('regular', 'stopping')
        self.assertEqual(status['modes']['regular']['revision'], 2)
        self.assertTrue(self.thread.is_alive())
        first = status['updated_at']
        self.wait(lambda s: s.get('updated_at', 0) > first, timeout=1)
        self.release.set()
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())

    def test_after_invalid_command_one_group_can_restart_without_resurrecting_other(self):
        self.publish(regular=True, map=True)
        self.launch()
        self.state('regular', 'running')
        self.state('map', 'running')
        control.write_json(self.command, {})
        self.state('regular', 'stopped')
        self.state('map', 'stopped')
        self.publish(regular=True)
        status = self.state('regular', 'running')
        self.assertEqual(status['modes']['map']['state'], 'stopped')
        self.assertEqual(self.started.count('regular'), 2)
        self.assertEqual(self.started.count('map'), 1)


class EngineStopTests(unittest.TestCase):
    def setUp(self):
        self.auto = load_auto_magic_seeds()
        self.stop = threading.Event()
        self.seed = self.auto.MagicSeed(None)
        self.seed.stop_event = self.stop
        self.seed.magic_info = self.auto.MagicInfo({
            'hash': {'reserved': int(time.time()), 'tid': 1}})
        self.seed.reserved_tids.add('1')
        self.calls = []
        self.seed.magic_form_data = mock.AsyncMock(return_value={})
        self.seed.confirm_magic = mock.AsyncMock(return_value=731)
        async def request(url, **kwargs):
            self.calls.append(url)
            if '?test=1' in url:
                return json.dumps(dict(status='operational', price='<span title="100"></span>'))
            return '<script>ok</script>'
        self.seed.request = request
        self.data = dict(user='SELF', hours=24, ur=2.33, dr=1)

    def send(self):
        return asyncio.run(self.seed.send_magic('hash', 1, self.data))

    def assert_unspent(self):
        self.assertNotIn('https://u2.dmhy.org/promotion.php', self.calls)
        self.assertEqual(self.seed.magic_info.cost(), 0)
        self.assertNotIn('hash', self.seed.magic_info)
        self.assertNotIn('1', self.seed.reserved_tids)

    def test_stop_while_waiting_for_shared_lock_releases_regular_reservation(self):
        self.seed.send_lock.acquire()
        thread = threading.Thread(target=self.send)
        thread.start()
        try:
            self.stop.set()
        finally:
            self.seed.send_lock.release()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assert_unspent()

    def test_cleanup_save_failure_still_releases_shared_send_lock(self):
        self.stop.set()
        with mock.patch.object(self.seed.magic_info, 'save', side_effect=OSError('fixture disk failure')):
            with self.assertRaises(OSError):
                self.send()
        available = self.seed.send_lock.acquire(blocking=False)
        self.seed.send_lock.release()
        self.assertTrue(available, 'Ledger save failure leaked the shared submission lock')

    def test_stop_during_form_or_preflight_prevents_spending(self):
        for phase in ('form', 'preflight'):
            with self.subTest(phase=phase):
                self.setUp()
                original = self.seed.request
                async def form(_tid):
                    if phase == 'form':
                        self.stop.set()
                    return {}
                async def request(url, **kwargs):
                    result = await original(url, **kwargs)
                    if phase == 'preflight' and '?test=1' in url:
                        self.stop.set()
                    return result
                self.seed.magic_form_data = form
                self.seed.request = request
                self.send()
                self.assert_unspent()

    def test_stop_after_durable_budget_reservation_cancels_unsubmitted_cost(self):
        original = self.seed.magic_info.save
        def save():
            original()
            if any(r.get('pending') for r in self.seed.magic_info.values()):
                self.stop.set()
        with mock.patch.object(self.seed.magic_info, 'save', side_effect=save):
            self.send()
        self.assert_unspent()
        self.assertEqual(json.loads(Path(self.auto.CONFIG['data_path']).read_text()), {})

    def test_stop_during_submitted_post_finishes_accounting(self):
        original = self.seed.request
        async def request(url, **kwargs):
            result = await original(url, **kwargs)
            if '?test=1' not in url:
                self.stop.set()
            return result
        self.seed.request = request
        self.assertTrue(self.send())
        self.assertEqual(self.seed.magic_info.cost(), 100)
        self.assertTrue(self.seed.magic_info.active('hash'))
        saved = json.loads(Path(self.auto.CONFIG['data_path']).read_text())
        self.assertFalse(any(record.get('pending') for record in saved.values()))

    def test_map_only_initialization_ignores_invalid_regular_qb_and_restarts_do_not_leak_workers(self):
        with mock.patch.dict(os.environ, {'QB_TARGETS': '{broken',
                'MAGIC_ALL_QB_TARGETS': '[{"host":"http://fixture-map"}]'}):
            try:
                auto = load_auto_magic_seeds()
            except (ValueError, TypeError) as exc:
                self.fail(f'Map-only import eagerly parsed regular qB: {type(exc).__name__}')
            run = auto.Run()
            self.assertTrue(callable(getattr(run, 'controlled_workers', None)), 'Lazy group factory is missing')
            with mock.patch.object(auto, 'Qbittorrent', return_value=types.SimpleNamespace()) as qb:
                workers = run.controlled_workers('map', self.stop)
                self.assertEqual(len(workers), 1)
                self.assertEqual(qb.call_args.kwargs['host'], 'http://fixture-map')
            with self.assertRaises(ValueError):
                run.controlled_workers('regular', self.stop)
        auto.CONFIG['clients_info'] = [dict(type='qbittorrent', host='http://fixture-regular')]
        with mock.patch.dict(auto.name_to_class, {'qbittorrent': lambda **kwargs: object()}):
            first = run.controlled_workers('regular', self.stop)
            second = run.controlled_workers('regular', threading.Event())
        self.assertEqual(len(auto.MagicSeed.instances), 0)
        self.assertIs(first[0].__self__.send_lock, workers[0].__self__.send_lock)
        self.assertIs(first[0].__self__.magic_info, second[0].__self__.magic_info)

    def test_managed_countdown_is_interruptible(self):
        entered = threading.Event()
        async def main():
            entered.set()
        self.seed.main = main
        self.auto.CONFIG['magic_for_self']['interval'] = 600
        thread = threading.Thread(target=self.seed.magic_for_self, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(2))
        self.stop.set()
        thread.join(1)
        self.assertFalse(thread.is_alive(), 'Stop waited for the next long countdown')

    def test_map_workers_use_new_snapshot_rules_and_credentials_when_recreated(self):
        run = self.auto.Run()
        settings = {'MAGIC_ALL_QB_TARGETS': json.dumps([{
            'host': 'http://fixture-map', 'password': 'fixture-before', 'rules': {'interval': 7},
        }])}
        with mock.patch.object(self.auto, 'Qbittorrent', side_effect=lambda **target: types.SimpleNamespace(
                password=target['password'], map_rules=target['rules'])):
            first = run.controlled_workers('map', self.stop, settings)
            settings['MAGIC_ALL_QB_TARGETS'] = json.dumps([{
                'host': 'http://fixture-map', 'password': 'fixture-after', 'rules': {'interval': 13},
            }])
            second = run.controlled_workers('map', self.stop, settings)
        for worker, password, interval in [(first[0], 'fixture-before', 7), (second[0], 'fixture-after', 13)]:
            engine = worker.__self__
            self.assertEqual(engine.client.password, password)
            engine.main = mock.AsyncMock()
            with mock.patch.object(engine, 'wait_interval', side_effect=lambda seconds: self.stop.set()) as wait:
                self.stop.clear()
                worker()
                wait.assert_called_once_with(interval)

    def test_requested_snapshot_rejects_group_or_shared_configuration_changed_after_submit(self):
        fixture = {
            'U2_COOKIE': 'fixture-cookie',
            'MAGIC_ALL_QB_TARGETS': json.dumps([{'host': 'http://fixture-map', 'rules': {'interval': 7}}]),
        }
        path = Path(self.auto._test_directory.name) / 'settings.json'
        control.write_json(path, fixture)
        original = load_settings(path)
        shared = config_revision(original, 'shared')
        requested = config_revision(original, 'map')
        self.assertEqual(self.auto.read_group_config(path, shared, 'map', requested), original)

        control.write_json(path, {**fixture, 'MAGIC_MIN_RATE': '25'})
        accepted = self.auto.read_group_config(path, shared, 'map', requested)
        self.assertEqual(accepted['MAGIC_MIN_RATE'], '25')

        for changes in ({'U2_COOKIE': 'fixture-different'}, {'MAGIC_ALL_QB_TARGETS': '[]'}):
            control.write_json(path, {**fixture, **changes})
            with self.assertRaises(ValueError):
                self.auto.read_group_config(path, shared, 'map', requested)

    def test_regular_workers_keep_restart_snapshot_filters_and_interval(self):
        run = self.auto.Run()
        settings = {
            'QB_TARGETS': json.dumps({'host': 'http://fixture-regular'}),
            'MAGIC_SELF_INTERVAL': '7', 'MAGIC_DOWNLOADING': '0', 'MAGIC_MIN_RATE': '16',
            'MAGIC_MIN_SIZE': '2', 'MAGIC_UPLOAD_RATIO': '1.5',
        }
        class FixtureQb:
            def __init__(self, **target):
                self.target_name = target['name']

            def active_torrents_info(self, keys):
                candidate = dict(name='fixture', tracker='daydream.dmhy.best', total_size=3 * 1024 ** 3,
                                 upload_payload_rate=24 * 1024, state='Uploading')
                return {'good': candidate, 'low_rate': {**candidate, 'upload_payload_rate': 1024},
                        'small': {**candidate, 'total_size': 1024 ** 3},
                        'downloading': {**candidate, 'state': 'Downloading'}}

        with mock.patch.dict(self.auto.name_to_class, {'qbittorrent': FixtureQb}):
            first = run.controlled_workers('regular', self.stop, settings)[0]
            settings.update(MAGIC_SELF_INTERVAL='13', MAGIC_MIN_RATE='32')
            second = run.controlled_workers('regular', self.stop, settings)[0]
        for worker, interval, selected in [(first, 7, ['good']), (second, 13, [])]:
            engine = worker.__self__
            async def check(candidate, name, size):
                return candidate, 123, False
            engine.check_torrent = mock.AsyncMock(side_effect=check)
            engine.send_magic = mock.AsyncMock()
            engine.magic_info = self.auto.MagicInfo({})
            with mock.patch.object(engine, 'wait_interval', side_effect=lambda seconds: self.stop.set()) as wait:
                self.stop.clear()
                worker()
                wait.assert_called_once_with(interval)
            self.assertEqual([call.args[0] for call in engine.check_torrent.call_args_list], selected)
            if selected:
                self.assertEqual(engine.send_magic.call_args.args[2]['ur'], 1.5)


if __name__ == '__main__':
    unittest.main()
