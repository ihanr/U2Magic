"""Saved WebUI configuration and separate worker snapshot identities."""

import hashlib
import json
from pathlib import Path

from map_magic_config import map_rule_defaults, normalize_map_rules


DEFAULT_CONFIG = {
    'U2_COOKIE': '',
    'U2_UID': '50096',
    'U2_API_TOKEN': '',
    'QB_TARGETS': json.dumps([
        {
            'name': 'qB 1',
            'host': 'http://127.0.0.1',
            'port': 8080,
            'username': '',
            'password': ''
        }
    ], ensure_ascii=False, indent=2),
    'MAGIC_SELF_ENABLE': '1',
    'MAGIC_SELF_INTERVAL': '60',
    'MAGIC_DOWNLOADING': '1',
    'MAGIC_UPLOAD_RATIO': '2.33',
    'MAGIC_EXISTING_SKIP_RATIO': '2.0',
    'MAGIC_MIN_RATE': '1024',
    'MAGIC_MIN_SIZE': '5',
    'MAGIC_MIN_DAYS': '180',
    'UC_MAX': '30000',
    'TOTAL_UC_MAX': '200000',
    'MAGIC_ALL_ENABLE': '0',
    'MAGIC_ALL_INTERVAL': '86400',
    'MAGIC_ALL_TORRENT_NUM': '5',
    'MAGIC_ALL_MAX_SEEDER_NUM': '5',
    'MAGIC_ALL_233_ALL': '1',
    'MAGIC_ALL_HOURS': '24',
    'MAGIC_ALL_MIN_RM_HR': '0',
    'MAGIC_ALL_QB_TARGETS': '',
    'MAGIC_ALL_QB_HOST': '',
    'MAGIC_ALL_QB_PORT': '8080',
    'MAGIC_ALL_QB_USERNAME': '',
    'MAGIC_ALL_QB_PASSWORD': '',
}


def parse_qb_targets(config):
    targets = json.loads(str(config.get('QB_TARGETS') or '').strip())
    if isinstance(targets, dict):
        targets = [targets]
    if not isinstance(targets, list) or any(not isinstance(target, dict) for target in targets):
        raise ValueError('常规放魔 qB 配置必须是列表')
    normalized = []
    for index, target in enumerate(targets, start=1):
        host = str(target.get('host') or '').strip()
        if not host:
            continue
        normalized.append({
            'name': str(target.get('name') or f'qB {index}'),
            'host': host,
            'port': int(target.get('port') or 8080),
            'username': str(target.get('username') or ''),
            'password': str(target.get('password') or ''),
        })
    if not normalized:
        raise ValueError('No qBittorrent targets configured')
    return normalized


def map_magic_qb_targets(config):
    raw = str(config.get('MAGIC_ALL_QB_TARGETS') or '').strip()
    if raw:
        try:
            targets = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError('地图炮 qB 列表格式错误') from None
    else:
        host = str(config.get('MAGIC_ALL_QB_HOST') or '').strip()
        targets = [{
            'host': host, 'port': config.get('MAGIC_ALL_QB_PORT', 8080),
            'username': config.get('MAGIC_ALL_QB_USERNAME', ''),
            'password': config.get('MAGIC_ALL_QB_PASSWORD', ''),
        }] if host else []
    if not isinstance(targets, list) or any(not isinstance(target, dict) for target in targets):
        raise ValueError('地图炮 qB 配置必须是列表')
    normalized = []
    for index, target in enumerate(targets, 1):
        host = str(target.get('host') or '').strip()
        if not host:
            continue
        try:
            raw_port = target.get('port')
            port = 8080 if raw_port in (None, '') else int(str(raw_port))
        except (TypeError, ValueError):
            raise ValueError('地图炮 qB 端口必须是整数') from None
        if not 1 <= port <= 65535:
            raise ValueError('地图炮 qB 端口必须在 1 到 65535 之间')
        normalized.append({
            'name': str(target.get('name') or f'地图炮 qB {index}'),
            'host': host, 'port': port,
            'username': str(target.get('username') or ''),
            'password': str(target.get('password') or ''),
            'rules': normalize_map_rules(target.get('rules', {}), map_rule_defaults(config)),
        })
    return normalized


CONFIG_KEYS = {
    'shared': ('U2_COOKIE', 'U2_UID', 'U2_API_TOKEN', 'UC_MAX', 'TOTAL_UC_MAX',
               'MAGIC_EXISTING_SKIP_RATIO', 'MAGIC_MIN_DAYS'),
    'regular': ('QB_TARGETS', 'MAGIC_SELF_INTERVAL', 'MAGIC_DOWNLOADING',
                'MAGIC_UPLOAD_RATIO', 'MAGIC_MIN_RATE', 'MAGIC_MIN_SIZE'),
    'map': ('MAGIC_ALL_QB_TARGETS',),
}
RATIO_KEYS = {'shared': 'MAGIC_EXISTING_SKIP_RATIO', 'regular': 'MAGIC_UPLOAD_RATIO'}


def load_settings(path, *, require_existing=False):
    try:
        saved = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        if require_existing:
            raise
        saved = {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError('配置文件不是有效的 JSON') from None
    if not isinstance(saved, dict):
        raise ValueError('配置文件必须是 JSON 对象')
    config = {key: str(saved.get(key, default)) for key, default in DEFAULT_CONFIG.items()}
    config['MAGIC_ALL_QB_TARGETS'] = json.dumps(map_magic_qb_targets(config), ensure_ascii=False, indent=2)
    return config


def config_revision(config, area):
    values = {key: str(config.get(key, DEFAULT_CONFIG[key])) for key in CONFIG_KEYS[area]}
    ratio_key = RATIO_KEYS.get(area)
    if ratio_key:
        try:
            values[ratio_key] = float(values[ratio_key] or DEFAULT_CONFIG[ratio_key])
        except ValueError:
            pass
    if area == 'regular':
        try:
            values['QB_TARGETS'] = parse_qb_targets(config)
        except (TypeError, ValueError):
            # A malformed regular group still has an identity and can be stopped.
            pass
    elif area == 'map':
        values['MAGIC_ALL_QB_TARGETS'] = map_magic_qb_targets(config)
    encoded = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()
