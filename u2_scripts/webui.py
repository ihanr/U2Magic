import base64
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import math
from uuid import uuid4
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from time import time

from magic_settings import DEFAULT_CONFIG, config_revision, load_settings, map_magic_qb_targets, parse_qb_targets
from webui_events import redact, summarize_budget, summarize_logs
from magic_control import read_json as read_control_json, write_json as write_control_json

import qbittorrentapi


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get('U2_WEBUI_CONFIG_PATH', ROOT / 'webui_config.json'))
LOG_DIR = Path(os.environ.get('U2_WEBUI_LOG_DIR', ROOT / 'webui_logs'))
PYTHON = ROOT / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')

SENSITIVE_CONFIG_KEYS = {'U2_COOKIE', 'U2_API_TOKEN', 'MAGIC_ALL_QB_PASSWORD'}

PROCESS = None
LOCK = threading.Lock()
CONTROL_SESSION = ''
CONTROL_COMMAND = None
PROCESS_CONFIG = None
PROCESS_STARTED = 0.0
MODES = ('regular', 'map')
MODE_LABELS = {'regular': '常规放魔', 'map': '地图炮'}
AUTH_REALM = 'Auto Magic Seeds'

ASSET_DIR = Path(__file__).resolve().parent / 'webui_assets'
HTML = (ASSET_DIR / 'index.html').read_text(encoding='utf-8')


def load_config():
    return load_settings(CONFIG_PATH)


def preserve_qb_passwords(new_raw, old_raw):
    new_targets = json.loads(new_raw)
    old_targets = json.loads(old_raw or '[]')
    if isinstance(new_targets, dict):
        new_targets = [new_targets]
    if isinstance(old_targets, dict):
        old_targets = [old_targets]

    old_passwords = {}
    for target in old_targets:
        key = (
            str(target.get('host') or ''),
            str(target.get('port') or ''),
            str(target.get('username') or ''),
        )
        old_passwords[key] = str(target.get('password') or '')

    for target in new_targets:
        key = (
            str(target.get('host') or ''),
            str(target.get('port') or ''),
            str(target.get('username') or ''),
        )
        if not str(target.get('password') or '') and key in old_passwords:
            target['password'] = old_passwords[key]

    return json.dumps(new_targets, ensure_ascii=False, indent=2)


def save_config(config):
    with LOCK:
        return _save_config(config)


def _save_config(config):
    old_config = load_config()
    cleaned = DEFAULT_CONFIG.copy()
    for key in cleaned:
        value = str(config.get(key, old_config.get(key, cleaned[key])))
        if key in SENSITIVE_CONFIG_KEYS and not value:
            value = str(old_config.get(key, ''))
        cleaned[key] = value
    cleaned['QB_TARGETS'] = preserve_qb_passwords(cleaned['QB_TARGETS'], old_config.get('QB_TARGETS', '[]'))
    map_config = cleaned.copy()
    if 'MAGIC_ALL_QB_HOST' in config and 'MAGIC_ALL_QB_TARGETS' not in config:
        map_config['MAGIC_ALL_QB_TARGETS'] = ''
    cleaned['MAGIC_ALL_QB_TARGETS'] = preserve_qb_passwords(
        json.dumps(map_magic_qb_targets(map_config), ensure_ascii=False), old_config['MAGIC_ALL_QB_TARGETS'])
    for key in ('MAGIC_ALL_QB_HOST', 'MAGIC_ALL_QB_PORT', 'MAGIC_ALL_QB_USERNAME', 'MAGIC_ALL_QB_PASSWORD'):
        cleaned[key] = DEFAULT_CONFIG[key]
    ratio = float(cleaned['MAGIC_UPLOAD_RATIO'])
    if ratio < 1.3 or ratio > 2.33:
        raise ValueError('上传倍率必须在 1.3 到 2.33 之间')
    cleaned['MAGIC_UPLOAD_RATIO'] = str(ratio)
    existing_skip_ratio = float(cleaned['MAGIC_EXISTING_SKIP_RATIO'])
    if existing_skip_ratio < 1.3 or existing_skip_ratio > 2.33:
        raise ValueError('已有上传跳过倍率必须在 1.3 到 2.33 之间')
    cleaned['MAGIC_EXISTING_SKIP_RATIO'] = str(existing_skip_ratio)
    if CONFIG_PATH.exists():
        CONFIG_PATH.with_name(CONFIG_PATH.name + '.bak').write_text(CONFIG_PATH.read_text(encoding='utf-8'), encoding='utf-8')
    write_control_json(CONFIG_PATH, cleaned)
    return cleaned


def env_from_config():
    env = os.environ.copy()
    env.update(load_config())
    env['PYTHONUTF8'] = '1'
    return env


def public_config(config):
    visible = config.copy()
    visible['U2_COOKIE'] = ''
    visible['U2_API_TOKEN'] = ''
    visible['MAGIC_ALL_QB_PASSWORD'] = ''
    visible['MAGIC_ALL_QB_TARGETS'] = json.dumps(map_magic_qb_targets(config), ensure_ascii=False)
    for key in ('QB_TARGETS', 'MAGIC_ALL_QB_TARGETS'):
        try:
            targets = json.loads(str(visible.get(key) or '[]'))
            if isinstance(targets, dict):
                targets = [targets]
            for target in targets:
                target['password'] = ''
            visible[key] = json.dumps(targets, ensure_ascii=False, indent=2)
        except (TypeError, json.JSONDecodeError):
            visible[key] = '[]'
    return visible


def control_paths():
    return LOG_DIR / 'auto_magic_control.json', LOG_DIR / 'auto_magic_status.json'


def _process_status(config=None):
    code = PROCESS.poll() if PROCESS else None
    running = PROCESS is not None and code is None
    command = CONTROL_COMMAND or {'requested': dict.fromkeys(MODES, False),
                                   'revisions': dict.fromkeys(MODES, 0)}
    result = {'running': running, 'pid': PROCESS.pid if PROCESS else None,
              'returncode': code, 'control_ready': False, 'config_pending': False,
              'shared_config_pending': False, 'modes': {}}
    compare_config = running and PROCESS_CONFIG is not None
    if compare_config:
        config = load_config() if config is None else config
        result['shared_config_pending'] = config_revision(config, 'shared') != config_revision(PROCESS_CONFIG, 'shared')
    snapshot = read_control_json(control_paths()[1]) if running else {}
    updated = snapshot.get('updated_at')
    # Windows venv python.exe can launch the interpreter as its direct child.
    owned_pid = running and (snapshot.get('pid') == PROCESS.pid
                             or (os.name == 'nt' and snapshot.get('parent_pid') == PROCESS.pid))
    valid = (owned_pid and bool(CONTROL_SESSION) and snapshot.get('session') == CONTROL_SESSION
             and isinstance(updated, (int, float))
             and math.isfinite(updated) and -1 <= time() - updated <= 5
             and isinstance(snapshot.get('modes'), dict))
    if valid:
        valid = all(isinstance(snapshot['modes'].get(mode), dict)
                    and snapshot['modes'][mode].get('state') in
                    ('stopped', 'starting', 'running', 'stopping', 'error')
                    and type(snapshot['modes'][mode].get('requested')) is bool
                    and type(snapshot['modes'][mode].get('revision')) is int
                    for mode in MODES)
    result['control_ready'] = bool(valid)
    for mode in MODES:
        requested = command['requested'][mode]
        error = ''
        pending = False
        applied = None
        if not running:
            state = 'error' if PROCESS and requested else 'stopped'
            error = 'WorkerExited' if state == 'error' else ''
        elif valid:
            item = snapshot['modes'][mode]
            applied = item.get('config_revision')
            if (item['revision'] != command['revisions'][mode] or item['requested'] != requested):
                state = 'starting' if requested else 'stopping'
            else:
                state = item['state']
                raw_error = item.get('error') or ''
                error = raw_error if isinstance(raw_error, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.]{0,79}', raw_error) else ''
                if state == 'running' and applied != command.get('config_revisions', {}).get(mode):
                    state, error, pending = 'unknown', 'ConfigurationRevisionMismatch', True
        elif time() - PROCESS_STARTED < 5 and CONTROL_SESSION:
            state = 'starting' if requested else 'unknown'
        else:
            state = 'unknown'
        if compare_config:
            applied = applied or config_revision(PROCESS_CONFIG, mode)
            pending = pending or config_revision(config, mode) != applied
        result['modes'][mode] = {'state': state, 'requested': requested, 'error': error,
                                 'config_pending': pending}
    result['config_pending'] = result['shared_config_pending'] or any(
        item['config_pending'] for item in result['modes'].values())
    return result


def process_status():
    with LOCK:
        try:
            config = load_config()
        except (ValueError, OSError):
            # Stop responses still need usable worker state if the saved file is damaged.
            return _process_status(PROCESS_CONFIG)
        return _process_status(config)


def test_qb():
    results = []
    for target in parse_qb_targets(load_config()):
        try:
            client = qbittorrentapi.Client(
                host=target['host'], port=target['port'], username=target['username'],
                password=target['password'], REQUESTS_ARGS={'timeout': 10})
            client.auth_log_in()
            torrents = client.torrents_info()
            results.append({'name': target['name'], 'ok': True, 'version': client.app.version,
                            'api_version': client.app.web_api_version, 'torrent_count': len(torrents)})
        except Exception as exc:
            results.append({'name': target['name'], 'ok': False, 'error': type(exc).__name__})
    return {'targets': results}


def test_map_magic_qb():
    targets = map_magic_qb_targets(load_config())
    if not targets:
        raise ValueError('请至少添加一个地图炮 qB')
    results = []
    for target in targets:
        connection = {key: value for key, value in target.items() if key not in ('name', 'rules')}
        try:
            client = qbittorrentapi.Client(**connection, REQUESTS_ARGS={'timeout': 10})
            client.auth_log_in()
            results.append({'name': target['name'], 'ok': True, 'version': client.app.version,
                            'torrent_count': len(client.torrents_info())})
        except Exception as exc:
            results.append({'name': target['name'], 'ok': False, 'error': type(exc).__name__})
    return {'targets': results}


def stop_external_auto_magic():
    """Do not kill an unowned worker: it may be completing a paid request."""
    current_pid = str(PROCESS.pid) if PROCESS and PROCESS.poll() is None else ''
    if os.name != 'nt':
        pattern = 'auto_magic_seeds.py'
        try:
            output = subprocess.check_output(['pgrep', '-f', pattern], text=True)
        except (subprocess.CalledProcessError, FileNotFoundError):
            return
        if any(pid and pid != current_pid for pid in output.split()):
            raise RuntimeError('检测到未受本页面管理的放魔进程，请先安全停止旧进程，避免重复施魔')
        return

    script = (
        "$current = '" + current_pid + "'; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*auto_magic_seeds.py*' "
        "-and ($current -eq '' -or $_.ProcessId -ne [int]$current) } | "
        "Select-Object -ExpandProperty ProcessId"
    )
    output = subprocess.check_output(
        ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', script],
        cwd=str(ROOT),
        stderr=subprocess.DEVNULL,
        text=True,
    )
    if output.strip():
        raise RuntimeError('检测到未受本页面管理的放魔进程，请先安全停止旧进程，避免重复施魔')


def validate_mode(mode):
    if mode not in (*MODES, 'all'):
        raise ValueError('功能类型必须是 regular、map 或 all')


def _publish_command(selected, enabled, shutdown=False, config=None):
    command = json.loads(json.dumps(CONTROL_COMMAND))
    for mode in selected:
        command['requested'][mode] = enabled
        command['revisions'][mode] += 1
        if enabled:
            command['config_revisions'][mode] = config_revision(config, mode)
    command['shutdown'] = shutdown
    write_control_json(control_paths()[0], command)
    # Assign only after the atomic write succeeds.
    CONTROL_COMMAND.update(command)


def start_auto_magic(mode='all'):
    global PROCESS, CONTROL_SESSION, CONTROL_COMMAND, PROCESS_CONFIG, PROCESS_STARTED
    validate_mode(mode)
    with LOCK:
        config = load_config()
        selected = ([item for item, key in [('regular', 'MAGIC_SELF_ENABLE'), ('map', 'MAGIC_ALL_ENABLE')]
                     if str(config.get(key)).lower() in ('1', 'true', 'yes', 'on')]) if mode == 'all' else [mode]
        if not selected:
            raise ValueError('请先选择一键启动的功能，或单独启动常规放魔或地图炮')
        if not config.get('U2_COOKIE'):
            raise RuntimeError('请先填写 U2 Cookie')
        if 'regular' in selected:
            parse_qb_targets(config)
        if 'map' in selected and not map_magic_qb_targets(config):
            raise ValueError('请至少添加一个地图炮 qB')
        if not PYTHON.exists():
            raise RuntimeError(f'Python venv not found: {PYTHON}')

        if PROCESS and PROCESS.poll() is None:
            status = _process_status(config)
            if not CONTROL_COMMAND or not CONTROL_SESSION:
                raise RuntimeError('当前后台不支持独立控制，请先安全停止旧后台')
            if CONTROL_COMMAND.get('shutdown'):
                raise RuntimeError('后台正在安全退出，请等待停止完成')
            if status['shared_config_pending']:
                if not status['control_ready'] or any(item['state'] != 'stopped' for item in status['modes'].values()):
                    raise RuntimeError('共享配置已变更，请先停止常规和地图炮，待两类都已停止后再启动所需功能')
                _publish_command(MODES, False, shutdown=True)
                # Both groups confirmed idle: request clean exit before a new config snapshot.
                try:
                    PROCESS.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    raise RuntimeError('后台正在退出以应用配置，请稍后再启动') from None
                if PROCESS.poll() is None:
                    raise RuntimeError('后台尚未退出，请稍后再启动')
            else:
                if not status['control_ready'] and time() - PROCESS_STARTED >= 5:
                    raise RuntimeError('后台状态回报已中断，暂不启动新任务；可先请求全部停止')
                if any(status['modes'][item]['state'] == 'stopping' for item in selected):
                    raise RuntimeError('所选功能正在停止，请等待已发请求记账完成后再启动')
                changed = [item for item in selected if not CONTROL_COMMAND['requested'][item]
                           or status['modes'][item]['state'] in ('stopped', 'error')]
                if changed:
                    _publish_command(changed, True, config=config)
                    return '启动请求已提交，等待后台确认'
                if any(status['modes'][item]['config_pending'] for item in selected):
                    return '所选功能已在运行或启动中，停止后再启动该功能即可应用新配置'
                return '所选功能已在运行或启动中'

        stop_external_auto_magic()
        LOG_DIR.mkdir(exist_ok=True)
        CONTROL_SESSION = uuid4().hex
        CONTROL_COMMAND = {'session': CONTROL_SESSION, 'requested': {item: item in selected for item in MODES},
                           'revisions': {item: int(item in selected) for item in MODES}, 'shutdown': False,
                           'config_revisions': {item: config_revision(config, item) for item in MODES}}
        command_path, status_path = control_paths()
        write_control_json(command_path, CONTROL_COMMAND)
        env = os.environ.copy()
        env.update(config)
        env.update(PYTHONUTF8='1', U2_MAGIC_CONTROL_PATH=str(command_path),
                   U2_MAGIC_STATUS_PATH=str(status_path), U2_MAGIC_SESSION=CONTROL_SESSION,
                   U2_MAGIC_CONFIG_PATH=str(CONFIG_PATH))
        PROCESS_CONFIG = config.copy()
        PROCESS_STARTED = time()
        try:
            with (LOG_DIR / 'auto_magic.out.log').open('ab', buffering=0) as log:
                PROCESS = subprocess.Popen(
                    [str(PYTHON), str(ROOT / 'auto_magic_seeds.py')], cwd=str(ROOT), env=env,
                    stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        except Exception:
            PROCESS = None
            _publish_command(MODES, False, shutdown=True)
            raise
    return '启动请求已提交，等待后台确认'


def stop_auto_magic(mode='all'):
    validate_mode(mode)
    with LOCK:
        if not PROCESS or PROCESS.poll() is not None:
            return '自动放魔法没有运行'
        if not CONTROL_COMMAND or not CONTROL_SESSION:
            raise RuntimeError('当前后台不支持安全独立停止，请先检查旧后台状态')
        selected = list(MODES) if mode == 'all' else [mode]
        changed = [item for item in selected if CONTROL_COMMAND['requested'][item]]
        if changed or (mode == 'all' and not CONTROL_COMMAND.get('shutdown')):
            _publish_command(changed, False, shutdown=mode == 'all' or CONTROL_COMMAND.get('shutdown', False))
    return '停止请求已提交；已发请求完成记账后才显示已停止'


def magic_log_path():
    return Path(os.environ.get('AUTO_MAGIC_LOG_PATH', ROOT / 'auto_magic_seeds.log'))


def magic_data_path():
    return Path(os.environ.get('AUTO_MAGIC_DATA_PATH', ROOT / 'auto_magic_seeds.data.txt'))


def read_logs():
    chunks = []
    for path in [LOG_DIR / 'auto_magic.out.log', magic_log_path()]:
        if path.exists():
            chunks.append(f'===== {path.name} =====\n')
            chunks.append(path.read_bytes()[-50000:].decode('utf-8', errors='replace'))
    return redact('\n'.join(chunks))


def format_ts(ts):
    try:
        return datetime.fromtimestamp(int(ts)).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return ''


def read_recent_log_lines(path, max_bytes=5 * 1024 * 1024):
    with path.open('rb') as fp:
        fp.seek(max(0, path.stat().st_size - max_bytes))
        return fp.read().decode('utf-8', errors='replace').splitlines()


def read_console_snapshot():
    lines = []
    for path in (magic_log_path(), LOG_DIR / 'auto_magic.out.log'):
        try:
            lines.extend(read_recent_log_lines(path, max_bytes=512 * 1024))
        except FileNotFoundError:
            pass
    result = summarize_logs(lines)
    try:
        ledger = json.loads((magic_data_path()).read_text(encoding='utf-8'))
        if not isinstance(ledger, dict) or any(not isinstance(row, dict) for row in ledger.values()):
            ledger = None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        ledger = None
    with LOCK:
        config = PROCESS_CONFIG if PROCESS and PROCESS.poll() is None and PROCESS_CONFIG is not None else load_config()
    result['budget'] = summarize_budget(ledger, config)
    result['snapshot_at'] = int(time())
    return result


def read_magic_records():
    records = []
    data_path = magic_data_path()
    if data_path.exists():
        try:
            data = json.loads(data_path.read_text(encoding='utf-8') or '{}')
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        for torrent_hash, info in data.items():
            if not isinstance(info, dict):
                continue
            if torrent_hash.startswith('budget:'):
                if info.get('pending') or info.get('uncertain'):
                    record_key = str(info.get('record_key') or '')
                    scope = info.get('scope') or ('ALL' if record_key.startswith('map_all:') else 'SELF')
                    records.append({
                        'status': '待确认',
                        'time': format_ts(info.get('ts')),
                        'tid': str(info.get('torrent_id') or ''),
                        'hash': record_key.removeprefix('map_all:'),
                        'source': MODE_LABELS.get(info.get('source'), '地图炮' if scope == 'ALL' else '历史记录'),
                        'user': {'ALL': '全员', 'SELF': '自己'}.get(scope, '未知'),
                        'note': f"{'回执未核实' if info.get('uncertain') else '提交待核实'}，报价 UC {info.get('amount', 0)}",
                        'sort': info.get('ts') if type(info.get('ts')) in (int, float) else 0,
                        '_event_key': torrent_hash,
                    })
                continue
            if 'uc' in info and 'ts' not in info:
                records.append({
                    'status': '待确认',
                    'time': '',
                    'tid': str(info.get('tid') or ''),
                    'hash': torrent_hash,
                    'note': f"估算 UC {info['uc']}",
                    'sort': 0,
                })

    log_pattern = re.compile(
        r'^(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+ .*? - (?P<msg>.*)$'
    )
    sent_pattern = re.compile(
        r"Sent a .*? magic to torrent (?P<hash>[0-9a-f]{40}), tid: (?P<tid>\d+),(?: source (?P<source>\w+),)? user (?P<user>\w+),.*?uc usage (?P<uc>-?\d+), 24h total (?P<total>-?\d+)"
    )
    existed_pattern = re.compile(
        r"Torrent (?P<hash>[0-9a-f]{40}), id: (?P<tid>\d+): (?P<ratio>[\d.]+)x upload magic existed!"
    )
    failed_pattern = re.compile(
        r"Failed to send magic to torrent (?P<hash>[0-9a-f]{40}), id: (?P<tid>\d+)"
    )

    for path in [magic_log_path(), LOG_DIR / 'auto_magic.out.log']:
        if not path.exists():
            continue
        lines = read_recent_log_lines(path)
        for line in lines:
            match = log_pattern.match(line)
            if not match:
                continue
            msg = match.group('msg')
            item = None
            sent = sent_pattern.search(msg)
            existed = existed_pattern.search(msg)
            failed = failed_pattern.search(msg)
            if sent:
                source = {'map': '地图炮', 'regular': '常规'}.get(sent.group('source'), '历史记录')
                user = {'all': '全员', 'self': '自己'}.get(sent.group('user'), sent.group('user') or '未知')
                item = {
                    'status': '已发送',
                    'source': source,
                    'user': user,
                    'tid': sent.group('tid'),
                    'hash': sent.group('hash'),
                    'note': f"消耗 UC {sent.group('uc')}，24h 合计 {sent.group('total')}",
                }
            elif existed:
                item = {
                    'status': '已存在',
                    'tid': existed.group('tid'),
                    'hash': existed.group('hash'),
                    'note': f"检测到 {existed.group('ratio')}x 上传魔法已存在，未重复放",
                }
            elif failed:
                item = {
                    'status': '失败',
                    'tid': failed.group('tid'),
                    'hash': failed.group('hash'),
                    'note': '发送魔法失败，查看日志详情',
                }
            if item:
                item['time'] = match.group('time')
                try:
                    item['sort'] = int(datetime.strptime(item['time'], '%Y-%m-%d %H:%M:%S').timestamp())
                except ValueError:
                    item['sort'] = 0
                records.append(item)

    records.sort(key=lambda item: item.get('sort', 0), reverse=True)
    sent_tids = {item.get('tid') for item in records if item['status'] == '已发送' and item.get('tid')}
    records = [item for item in records if not (item['status'] == '已存在' and item.get('tid') in sent_tids)]
    merged = {}
    for item in records:
        tid = item.get('tid') or ''
        note = item.get('note') or ''
        if not item.get('time'):
            rank = 0
        elif '24h' in note:
            rank = 3
        elif 'x ' in note:
            rank = 1
        elif note:
            rank = 2
        else:
            rank = 0
        key = item.pop('_event_key', None) or (
            f"tid:{tid}:{item.get('source', '')}:{item.get('user', '')}" if tid
            else f"raw:{item.get('status')}:{item.get('time')}:{item.get('hash')}:{note}")
        existing = merged.get(key)
        if not existing or rank > existing.get('_rank', 0):
            item['_rank'] = rank
            merged[key] = item

    unique = sorted(merged.values(), key=lambda item: item.get('sort', 0), reverse=True)
    for item in unique:
        item.pop('sort', None)
        item.pop('_rank', None)
    return unique[:100]

    unique = []
    seen = set()
    for item in records:
        if item['status'] == '已存在':
            key = (item['status'], item.get('tid'), item.get('hash'), item.get('note'))
        else:
            key = (item['status'], item.get('time'), item.get('tid'), item.get('hash'), item.get('note'))
        if key in seen:
            continue
        seen.add(key)
        item.pop('sort', None)
        unique.append(item)
    return unique[:100]


def send_json(handler, payload, status=200):
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    handler.send_response(status)
    handler.send_header('Content-Type', 'application/json; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def auth_credentials():
    username = os.environ.get('U2_WEBUI_USERNAME', '').strip()
    password = os.environ.get('U2_WEBUI_PASSWORD', '')
    if not username and not password:
        return None
    return username or 'admin', password


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        LOG_DIR.mkdir(exist_ok=True)
        with (LOG_DIR / 'webui.out.log').open('a', encoding='utf-8') as fp:
            fp.write('%s - %s\n' % (self.address_string(), fmt % args))

    def read_json(self):
        length = int(self.headers.get('Content-Length', '0') or '0')
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode('utf-8'))

    def is_authorized(self):
        credentials = auth_credentials()
        if not credentials:
            return True
        expected_username, expected_password = credentials
        header = self.headers.get('Authorization', '')
        if not header.startswith('Basic '):
            return False
        try:
            decoded = base64.b64decode(header[6:], validate=True).decode('utf-8')
            username, password = decoded.split(':', 1)
        except Exception:
            return False
        return (
            hmac.compare_digest(username, expected_username)
            and hmac.compare_digest(password, expected_password)
        )

    def require_auth(self):
        self.send_response(401)
        self.send_header('WWW-Authenticate', f'Basic realm="{AUTH_REALM}", charset="UTF-8"')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        if not self.is_authorized():
            self.require_auth()
            return
        parsed = urlparse(self.path)
        if parsed.path == '/':
            body = HTML.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(body)
            return
        assets = {'/assets/console.css': ('console.css', 'text/css; charset=utf-8'),
                  '/assets/console.js': ('console.js', 'text/javascript; charset=utf-8')}
        if parsed.path in assets:
            filename, content_type = assets[parsed.path]
            body = (ASSET_DIR / filename).read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path in ('/api/dashboard', '/api/status'):
            try:
                if parsed.path == '/api/dashboard':
                    payload = read_console_snapshot()
                else:
                    with LOCK:
                        config = load_config()
                        payload = {'config': public_config(config), 'process': _process_status(config)}
            except (ValueError, OSError):
                send_json(self, {'ok': False, 'error': '无法读取 WebUI 配置，请检查配置文件'}, 500)
            else:
                send_json(self, {'ok': True, **payload})
            return
        if parsed.path == '/api/logs':
            send_json(self, {'ok': True, 'logs': read_logs()})
            return
        if parsed.path == '/api/records':
            send_json(self, {'ok': True, 'records': read_magic_records()})
            return
        send_json(self, {'ok': False, 'error': 'Not found'}, 404)

    def do_POST(self):
        if not self.is_authorized():
            self.require_auth()
            return
        parsed = urlparse(self.path)
        try:
            if parsed.path == '/api/config':
                send_json(self, {'ok': True, 'config': public_config(save_config(self.read_json()))})
                return
            if parsed.path == '/api/test-qb':
                send_json(self, {'ok': True, **test_qb()})
                return
            if parsed.path == '/api/test-map-qb':
                send_json(self, {'ok': True, **test_map_magic_qb()})
                return
            if parsed.path in ('/api/start', '/api/stop'):
                modes = parse_qs(parsed.query, keep_blank_values=True).get('mode', ['all'])
                if len(modes) != 1:
                    raise ValueError('每次请求只能指定一个功能类型')
                mode = modes[0]
                validate_mode(mode)
                action = start_auto_magic if parsed.path == '/api/start' else stop_auto_magic
                message = action(mode)
                send_json(self, {'ok': True, 'message': message, 'process': process_status()})
                return
            send_json(self, {'ok': False, 'error': 'Not found'}, 404)
        except ValueError as exc:
            send_json(self, {'ok': False, 'error': redact(str(exc))}, 400)
        except RuntimeError as exc:
            send_json(self, {'ok': False, 'error': redact(str(exc))}, 409)
        except Exception as exc:
            send_json(self, {'ok': False, 'error': exc.__class__.__name__}, 500)


def main():
    host = os.environ.get('U2_WEBUI_HOST', '127.0.0.1')
    port = int(os.environ.get('U2_WEBUI_PORT', '18765'))
    LOG_DIR.mkdir(exist_ok=True)
    if not CONFIG_PATH.exists():
        save_config(DEFAULT_CONFIG)
    server = ThreadingHTTPServer((host, port), Handler)
    print(f'Auto Magic Seeds WebUI: http://{host}:{port}')
    if auth_credentials():
        print('WebUI basic auth: enabled')
    else:
        print('WebUI basic auth: disabled')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_auto_magic()
        server.server_close()


if __name__ == '__main__':
    sys.exit(main())
