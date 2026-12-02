import json
import sys
import tempfile
import time
import unittest
import base64
import threading
import urllib.request
import urllib.error
from pathlib import Path
from unittest import mock

from test_webui_behavior import load_webui


class Process:
    pid = 81234

    def __init__(self):
        self.code = None
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = 0

    def wait(self, timeout=None):
        return self.code


class IndependentWebuiTests(unittest.TestCase):
    def setUp(self):
        self.web = load_webui()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.web.ROOT = self.root
        self.web.LOG_DIR = self.root / 'logs'
        self.web.CONFIG_PATH = self.root / 'webui_config.json'
        self.web.PYTHON = Path(sys.executable)
        self.config = dict(self.web.DEFAULT_CONFIG, U2_COOKIE='fixture-cookie')
        self.config['QB_TARGETS'] = json.dumps([dict(name='regular',host='http://fixture.invalid',port=9090)])
        self.config['MAGIC_ALL_QB_TARGETS'] = json.dumps([dict(name='map',host='http://fixture.invalid',port=9091)])
        self.save()
        self.child = Process()
        self.launches = []

        def launch(*args, **kwargs):
            self.launches.append((args, kwargs))
            return self.child

        patcher = mock.patch.object(self.web.subprocess, 'Popen', side_effect=launch)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(self.web, 'stop_external_auto_magic')
        patcher.start()
        self.addCleanup(patcher.stop)

    def save(self):
        self.web.CONFIG_PATH.write_text(json.dumps(self.config), encoding='utf-8')

    def command(self):
        env = self.launches[-1][1]['env']
        return json.loads(Path(env['U2_MAGIC_CONTROL_PATH']).read_text(encoding='utf-8'))

    def heartbeat(self, regular='running', map_state='stopped', **overrides):
        env = self.launches[-1][1]['env']
        cmd = self.command()
        data = dict(session=cmd['session'], pid=self.child.pid, updated_at=time.time(),
                    modes={mode:dict(state=state, requested=cmd['requested'][mode],
                                     revision=cmd['revisions'][mode], error='',
                                     config_revision=cmd.get('config_revisions', {}).get(mode))
                           for mode, state in [('regular', regular), ('map', map_state)]})
        data.update(overrides)
        Path(env['U2_MAGIC_STATUS_PATH']).write_text(json.dumps(data), encoding='utf-8')

    def test_explicit_map_start_does_not_start_or_require_regular(self):
        self.config['QB_TARGETS'] = '[]'
        self.save()
        self.web.start_auto_magic('map')
        self.assertEqual(self.command()['requested'], {'regular': False, 'map': True})
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.web.process_status()['modes']['map']['state'], 'starting')

    def test_start_second_group_reuses_process_and_duplicate_start_is_idempotent(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.web.start_auto_magic('map')
        after_first = self.command()
        self.web.start_auto_magic('map')
        self.assertEqual(self.command(), after_first)
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.command()['requested'], {'regular': True, 'map': True})

    def test_stop_one_group_waits_for_confirmation_and_preserves_other(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.web.start_auto_magic('map')
        self.heartbeat(map_state='running')
        self.web.stop_auto_magic('map')
        self.assertEqual(self.command()['requested'], {'regular': True, 'map': False})
        status = self.web.process_status()
        self.assertEqual(status['modes']['map']['state'], 'stopping')
        self.assertEqual(status['modes']['regular']['state'], 'running')
        self.assertFalse(self.child.terminated)
        self.heartbeat(map_state='stopped')
        self.assertEqual(self.web.process_status()['modes']['map']['state'], 'stopped')

    def test_all_stop_is_cooperative_and_does_not_terminate_requests(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.web.stop_auto_magic()
        self.assertTrue(self.command()['shutdown'])
        self.assertEqual(self.command()['requested'], {'regular': False, 'map': False})
        self.assertFalse(self.child.terminated)
        self.assertEqual(self.web.process_status()['modes']['regular']['state'], 'stopping')

    def test_stale_wrong_session_or_wrong_pid_cannot_claim_running(self):
        self.web.start_auto_magic('regular')
        for overrides in [dict(updated_at=time.time()-30), dict(session='old-session'), dict(pid=999),
                          dict(modes=[]), dict(modes={'regular':None,'map':{}})]:
            with self.subTest(overrides=overrides):
                self.heartbeat(**overrides)
                status = self.web.process_status()
                self.assertFalse(status['control_ready'])
                self.assertNotEqual(status['modes']['regular']['state'], 'running')

    def test_dead_worker_never_claims_running_and_retains_exit_code(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.child.code = 3
        status = self.web.process_status()
        self.assertFalse(status['running'])
        self.assertEqual(status['returncode'], 3)
        self.assertEqual(status['modes']['regular']['state'], 'error')

    def test_running_requires_the_selected_configuration_revision(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.web.start_auto_magic('map')
        for incorrect in (None, '0' * 64):
            self.heartbeat(map_state='running')
            status_path = self.web.control_paths()[1]
            snapshot = json.loads(status_path.read_text(encoding='utf-8'))
            snapshot['modes']['map']['config_revision'] = incorrect
            status_path.write_text(json.dumps(snapshot), encoding='utf-8')
            status = self.web.process_status()
            self.assertEqual(status['modes']['regular']['state'], 'running')
            self.assertEqual(status['modes']['map']['state'], 'unknown')
            self.assertTrue(status['modes']['map']['config_pending'])
        self.heartbeat(map_state='running')
        self.assertEqual(self.web.process_status()['modes']['map']['state'], 'running')

    def test_windows_venv_child_heartbeat_requires_matching_parent_and_session(self):
        self.web.start_auto_magic('regular')
        for platform, parent_pid, session, expected in [
            ('nt', self.child.pid, self.command()['session'], True),
            ('nt', 999, self.command()['session'], False),
            ('nt', self.child.pid, 'old-session', False),
            ('posix', self.child.pid, self.command()['session'], False),
        ]:
            with self.subTest(platform=platform, parent=parent_pid, session=session):
                self.heartbeat(pid=self.child.pid + 1, parent_pid=parent_pid, session=session)
                platform_os = mock.Mock()
                platform_os.name = platform
                with mock.patch.object(self.web, 'os', platform_os):
                    status = self.web.process_status()
                self.assertEqual(status['control_ready'], expected)
                self.assertEqual(status['modes']['regular']['state'] == 'running', expected)

    def test_explicit_start_retries_confirmed_stopped_group_after_fail_closed(self):
        self.web.start_auto_magic('regular')
        self.heartbeat(regular='stopped')
        before = self.command()
        self.assertTrue(before['requested']['regular'])
        self.web.start_auto_magic('regular')
        self.assertEqual(self.command()['revisions']['regular'], before['revisions']['regular'] + 1)
        self.assertEqual(self.command()['revisions']['map'], before['revisions']['map'])
        self.assertEqual(len(self.launches), 1)

    def test_changed_config_cannot_reload_under_running_other_group(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        before = self.command()
        self.config['TOTAL_UC_MAX'] = '8000'
        self.save()
        self.assertTrue(self.web.process_status()['config_pending'])
        with self.assertRaisesRegex(RuntimeError, '配置'):
            self.web.start_auto_magic('map')
        self.assertEqual(self.command(), before)
        self.assertEqual(len(self.launches), 1)

    def test_map_restart_applies_only_map_change_on_same_engine(self):
        self.config['MAGIC_ALL_ENABLE'] = '1'
        self.save()
        self.web.start_auto_magic('all')
        self.heartbeat(map_state='running')
        before = self.command()
        self.web.stop_auto_magic('map')
        self.heartbeat()
        targets = json.loads(self.config['MAGIC_ALL_QB_TARGETS'])
        targets[0]['rules'] = {'interval': 900}
        targets[0]['password'] = 'fake-password'
        self.config['MAGIC_ALL_QB_TARGETS'] = json.dumps(targets)
        self.save()
        status = self.web.process_status()
        self.assertFalse(status['shared_config_pending'])
        self.assertTrue(status['modes']['map']['config_pending'])
        self.assertFalse(status['modes']['regular']['config_pending'])
        self.web.start_auto_magic('map')
        after = self.command()
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(after['revisions']['regular'], before['revisions']['regular'])
        self.assertNotEqual(after['config_revisions']['map'], before['config_revisions']['map'])
        self.assertNotIn('fake-password', json.dumps(after))
        self.heartbeat(map_state='running')
        self.assertFalse(self.web.process_status()['config_pending'])

    def test_regular_changes_do_not_block_starting_map(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.config['MAGIC_MIN_RATE'] = '8000'
        self.save()
        self.web.start_auto_magic('map')
        self.heartbeat(map_state='running')
        status = self.web.process_status()
        self.assertTrue(status['modes']['regular']['config_pending'])
        self.assertFalse(status['modes']['map']['config_pending'])
        self.web.stop_auto_magic('regular')
        self.heartbeat(regular='stopped', map_state='running')
        self.web.start_auto_magic('regular')
        self.heartbeat(map_state='running')
        self.assertEqual(len(self.launches), 1)
        self.assertFalse(self.web.process_status()['config_pending'])

    def test_global_start_selection_does_not_change_running_configuration(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.config.update(MAGIC_SELF_ENABLE='0', MAGIC_ALL_ENABLE='1')
        self.save()
        self.assertFalse(self.web.process_status()['config_pending'])
        self.web.start_auto_magic('all')
        self.assertEqual(self.command()['requested'], {'regular': True, 'map': True})
        self.assertEqual(len(self.launches), 1)

    def test_saving_map_does_not_mark_unchanged_ratios_as_pending(self):
        self.config.update(MAGIC_EXISTING_SKIP_RATIO='2.00', MAGIC_UPLOAD_RATIO='2.330')
        self.save()
        self.web.start_auto_magic('regular')
        self.heartbeat()
        targets = json.loads(self.config['MAGIC_ALL_QB_TARGETS'])
        targets[0]['rules'] = {'interval': 900}
        self.web.save_config({'MAGIC_ALL_QB_TARGETS': json.dumps(targets)})
        status = self.web.process_status()
        self.assertTrue(status['modes']['map']['config_pending'])
        self.assertFalse(status['modes']['regular']['config_pending'])
        self.assertFalse(status['shared_config_pending'])

    def test_invalid_saved_config_does_not_prevent_a_cooperative_stop(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.web.CONFIG_PATH.write_text('{', encoding='utf-8')
        self.web.stop_auto_magic('regular')
        self.assertEqual(self.web.process_status()['modes']['regular']['state'], 'stopping')
        self.assertFalse(self.command()['requested']['regular'])

    def test_invalid_mode_has_no_process_or_control_side_effects(self):
        for action in (self.web.start_auto_magic, self.web.stop_auto_magic):
            with self.assertRaises(ValueError):
                action('wrong')
        self.assertFalse(self.launches)
        self.assertFalse(self.web.LOG_DIR.exists())

    def test_no_sources_does_not_launch_or_spend(self):
        self.config['MAGIC_ALL_QB_TARGETS'] = '[]'
        self.save()
        with self.assertRaises(ValueError):
            self.web.start_auto_magic('map')
        self.assertFalse(self.launches)

    def test_restart_with_new_configuration_only_after_both_confirm_stopped(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.web.stop_auto_magic('regular')
        self.heartbeat(regular='stopped')
        first_session = self.command()['session']
        self.config['TOTAL_UC_MAX'] = '8000'
        self.save()
        old_child = self.child
        def exit_idle(timeout=None):
            self.assertTrue(self.command()['shutdown'])
            old_child.code = 0
            return 0
        old_child.wait = exit_idle
        self.child = Process()
        self.web.start_auto_magic('map')
        self.assertEqual(len(self.launches), 2)
        self.assertNotEqual(self.command()['session'], first_session)
        self.assertEqual(self.launches[-1][1]['env']['TOTAL_UC_MAX'], '8000')
        self.assertEqual(self.command()['requested'], {'regular': False, 'map': True})
        self.assertFalse(old_child.terminated)

    def test_start_while_stopping_rejected_without_changing_pending_stop(self):
        self.web.start_auto_magic('regular')
        self.heartbeat()
        self.web.stop_auto_magic('regular')
        command = self.command()
        with self.assertRaises(RuntimeError):
            self.web.start_auto_magic('regular')
        self.assertEqual(self.command(), command)

    def test_http_routes_validate_auth_and_mode_before_publishing_command(self):
        self.web.LOG_DIR.mkdir()
        self.web.auth_credentials = lambda: ('test', 'fixture')
        server = self.web.ThreadingHTTPServer(('127.0.0.1', 0), self.web.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        headers = {'Authorization': 'Basic ' + base64.b64encode(b'test:fixture').decode()}
        base = f'http://127.0.0.1:{server.server_port}'
        for path, auth, status in [('/api/start?mode=map', False, 401),
                                   ('/api/start?mode=wrong', True, 400),
                                   ('/api/stop?mode=', True, 400),
                                   ('/api/start?mode=map&mode=regular', True, 400)]:
            with self.subTest(path=path):
                request = urllib.request.Request(base + path, method='POST', headers=headers if auth else {})
                with self.assertRaises(urllib.error.HTTPError) as error:
                    opener.open(request, timeout=5)
                self.assertEqual(error.exception.code, status)
                self.assertFalse(self.launches)
        request = urllib.request.Request(base + '/api/start?mode=map', method='POST', headers=headers)
        with opener.open(request, timeout=5) as response:
            result = json.load(response)
        self.assertTrue(result['ok'])
        self.assertEqual(self.command()['requested'], {'regular': False, 'map': True})
        self.assertNotIn('fixture-cookie', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
