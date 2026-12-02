"""python3.7及以上
脚本有两个功能，一个是给自己有上传速度的种子放魔法，一个是给孤种放地图炮吸引别人下载
支持客户端 deluge, qbittorrent, transmission, rutorrent 和 utorrent
依赖：pip3 install PyYAML requests bs4 lxml deluge-client qbittorrent-api transmission-rpc loguru pytz
Azusa 大佬的 api，见 https://github.com/kysdm/u2_api，自动获取 token: https://greasyfork.org/zh-CN/scripts/428545
因为使用了异步，放魔法速度很快，不会有反应时间，请使用前仔细检查配置
"""

import asyncio
import gc
import json
import math
import os
import random
import re
import sys
import threading
import tempfile
from functools import partial
from uuid import uuid4
from urllib.parse import parse_qs, urlsplit

from magic_control import run_controlled
from magic_settings import config_revision, load_settings, map_magic_qb_targets, parse_qb_targets

import aiohttp
import pytz
import requests
import qbittorrentapi
import transmission_rpc

from abc import abstractmethod, ABCMeta
from collections import UserDict
from concurrent.futures import ThreadPoolExecutor
from ssl import SSLError
from datetime import datetime
from time import time, sleep
from typing import Dict, List

from bs4 import BeautifulSoup
from loguru import logger

from deluge_client import FailedToReconnectException, LocalDelugeRPCClient
from qbittorrentapi.exceptions import APIConnectionError, HTTPError
from transmission_rpc.error import TransmissionTimeoutError, TransmissionConnectError


def env_bool(name, default=False, source=os.environ):
    val = source.get(name)
    if val is None:
        return default
    return str(val).lower() in ('1', 'true', 'yes', 'on')


def env_int(name, default, source=os.environ):
    val = source.get(name)
    return default if val in (None, '') else int(val)


def env_float(name, default, source=os.environ):
    val = source.get(name)
    return default if val in (None, '') else float(val)


def env_ratio(name, default=2.33, source=os.environ):
    return max(1.3, min(2.33, env_float(name, default, source)))


def parse_qb_clients():
    raw = os.environ.get('QB_TARGETS', '').strip()
    if raw:
        targets = json.loads(raw)
    else:
        targets = [{
            'host': os.environ.get('QB_HOST', 'http://127.0.0.1'),
            'port': os.environ.get('QB_PORT', '8080'),
            'username': os.environ.get('QB_USERNAME', ''),
            'password': os.environ.get('QB_PASSWORD', ''),
        }]

    clients = []
    for target in targets:
        host = str(target.get('host') or '').strip()
        if not host:
            continue
        clients.append({
            'type': 'qbittorrent',
            'name': str(target.get('name') or f'{host}:{target.get("port") or 8080}'),
            'host': host,
            'port': int(target.get('port') or 8080),
            'username': str(target.get('username') or ''),
            'password': str(target.get('password') or ''),
        })
    if not clients:
        raise ValueError('No qBittorrent targets configured')
    return clients


def parse_map_magic_qbs(settings=None):
    return map_magic_qb_targets(os.environ if settings is None else settings)


def read_group_config(path, shared_revision, mode, expected_revision):
    settings = load_settings(path, require_existing=True)
    if config_revision(settings, 'shared') != shared_revision:
        raise ValueError('Shared settings changed after engine start')
    if config_revision(settings, mode) != expected_revision:
        raise ValueError('Group settings changed after start request')
    return settings


def regular_rules(settings):
    return {
        'interval': env_int('MAGIC_SELF_INTERVAL', 60, settings),  # 检查的间隔
        'magic_downloading': env_bool('MAGIC_DOWNLOADING', True, settings),  # 是否给下载中的种子放魔
        'upload_ratio': env_ratio('MAGIC_UPLOAD_RATIO', 2.33, settings),  # 上传魔法倍率，范围 1.3 ~ 2.33
        'min_rate': env_int('MAGIC_MIN_RATE', 1024, settings),  # 最小上传速度(KiB/s)
        'min_size': env_float('MAGIC_MIN_SIZE', 5, settings),  # 最小体积(GiB)
    }


MANAGED_CONFIG_PATH = os.environ.get('U2_MAGIC_CONFIG_PATH')
# In managed mode, group-specific settings are parsed only on an accepted group start.
GROUP_ENV = {} if MANAGED_CONFIG_PATH else os.environ

CONFIG = {  # 应该跟 json 差不多，放到 ide 里方便能看出错误
    # Parse regular qB configuration only when that group is requested.
    'clients_info': None,
    'requests_args': {
        'cookies': {'nexusphp_u2': os.environ.get('U2_COOKIE', '')},  # 网站 cookie
        'headers': {
            'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                          'AppleWebKit/537.36 (KHTML, like Gecko) '
                          'Chrome/104.0.5112.102 Safari/537.36 Edg/104.0.1293.70'
        },
        'proxy': '',  # 'http://127.0.0.1:10809'
        'timeout': 10
    },
    'magic_for_self': {  # 做种中的种子，上传速度大于一定值，给自己放 2.33x 魔法
        'enable': env_bool('MAGIC_SELF_ENABLE', True),  # 是否开启
        **regular_rules(GROUP_ENV),
        'existing_skip_ratio': env_ratio('MAGIC_EXISTING_SKIP_RATIO', 2.0),  # 已有上传倍率达到此值就不再放
        'min_d': env_float('MAGIC_MIN_DAYS', 180),  # 种子最小生存天数
    },
    'magic_for_all': {  # 做种中的种子，做种人数小于一定值，放地图炮 free，吸引别人下载
        'enable': env_bool('MAGIC_ALL_ENABLE', False),  # 是否开启
        'interval': env_int('MAGIC_ALL_INTERVAL', 86400, GROUP_ENV),  # 检查的间隔
        'torrent_num': env_int('MAGIC_ALL_TORRENT_NUM', 5, GROUP_ENV),  # 一次放魔法的种子个数
        'max_seeder_num': env_int('MAGIC_ALL_MAX_SEEDER_NUM', 5, GROUP_ENV),  # 做种人数最大值
        '233_all': env_bool('MAGIC_ALL_233_ALL', True, GROUP_ENV),  # 为真时给所有人放 2.33x↑0x↓，否则给所有人 0x↓，自己放 2.33x↑
        'hours': env_int('MAGIC_ALL_HOURS', 24, GROUP_ENV),  # 魔法持续时间
        'min_rm_hr': env_float('MAGIC_ALL_MIN_RM_HR', 0, GROUP_ENV),  # 2.33x 剩余时间小于这个值(小时)还是会放 2.33x 魔法
    },
    'uc_max': env_int('UC_MAX', 30000),  # 单个魔法最大 uc 使用量
    'total_uc_max': env_int('TOTAL_UC_MAX', 200000),  # 24h 内 uc 最大使用量
    'api_token': os.environ.get('U2_API_TOKEN', ''),  # api 的 token，填了将默认使用 api 查询种子信息，不填就直接从 u2 网页获取信息
    'uid': env_int('U2_UID', 50096),  # 如果填了 api_token，则需要 uid
    'data_path': os.environ.get('AUTO_MAGIC_DATA_PATH', f'{os.path.splitext(__file__)[0]}.data.txt'),  # 数据保存路径
    'log_path': os.environ.get('AUTO_MAGIC_LOG_PATH', f'{os.path.splitext(__file__)[0]}.log'),  # 日志路径
}


class BtClient(metaclass=ABCMeta):
    """BT 客户端基类"""
    all_keys = ('name',  # str 类型，文件名 (外层文件夹名)
                'peers',  # 可迭代对象，每项为一个字典，字典为单个 peer 的信息，其中必须包含 progress 项，代表进度，类型为 float(0~1)
                'total_size',  # int 类型，种子体积 (B)
                'state',  # str 类型，种子当前状态
                'total_seeds',  # int 类型，种子当前做种数
                'tracker',  # str 类型，种子当前 tracker
                'upload_payload_rate',  # int 类型，上传速度 (B / s)
                )
    str_keys = ('name', 'tracker', 'state')
    int_keys = ('total_uploaded', 'upload_payload_rate', 'total_seeds')

    @classmethod
    def check_keys(cls, func):
        def wrapper(self, keys):
            res = func(self, keys)
            if 'checked' not in self.__dict__:
                self.checked = False
            if self.checked:
                return res

            unsupported_keys = [key for key in keys if key not in cls.all_keys]
            if unsupported_keys:
                raise ValueError(f'{unsupported_keys} not supported. '
                                 f'These are the all available keys: \n{cls.all_keys}')
            if not isinstance(res, dict) and res is not None:
                raise TypeError(f'Return value of function {func.__name__} '
                                f'of class {self.__class__} should be dict type')
            if res:
                for _id, data in res.items():
                    for key, val in data.items():
                        if key in cls.int_keys and not isinstance(val, int):
                            raise TypeError(f'The value of "{key}" should be int type')
                        elif key in cls.str_keys and not isinstance(val, str) and not (key == 'tracker' and not val):
                            raise TypeError(f'The value of "{key}" should be str type')
                        if key not in keys:
                            raise TypeError(f'Key "{key}" is not supported. Check return value {res}')

            self.checked = True
            return res

        return wrapper

    def __init_subclass__(cls, **kwargs):
        for function in 'active_torrents_info', 'seeding_torrents_info':
            setattr(cls, function, cls.check_keys(cls.__dict__[function]))

    @abstractmethod
    def call(self, method, *args, **kwargs):
        """
        :param method: 方法
        :type method: str
        """

    @abstractmethod
    def active_torrents_info(self, keys):
        """获取所有活动的种子信息
        :param keys: 包含种子信息相关键的列表，取值在 all_keys 中
        :type keys: List[str]
        :return: 以种子 hash 为键，种子信息（一个字典，键为 keys 中的值）为值的字典。
         如果使用 deluge 以外客户端，需要按照 all_keys 中的说明返回指定类型数据
        :rtype: Dict[str, Dict[str, Any]]
        """

    @abstractmethod
    def seeding_torrents_info(self, keys):
        """获取所有做种中的种子信息
        :type keys: List[str]
        :rtype: Dict[str, Dict[str, Any]]
        """


class Deluge(LocalDelugeRPCClient, BtClient):
    timeout = 10

    def __init__(self, host='127.0.0.1', port=58846, username='', password=''):
        super().__init__(host, port, username, password, decode_utf8=True, automatic_reconnect=True)

    def call(self, method, *args, **kwargs):
        if not self.connected and method != 'daemon.login':
            for i in range(6):
                try:
                    self.reconnect()
                    break
                except SSLError:
                    sleep(0.3 * 2 ** i)
        try:
            return super().call(method, *args, **kwargs)
        except FailedToReconnectException:
            logger.error(f'Failed to reconnect to deluge client on {self.host}:{self.port}')
        except TimeoutError:
            logger.error(f'Timeout when connecting to deluge client on {self.host}:{self.port}')
        except Exception as e:
            if e.__class__.__name__ == 'BadLoginError':
                logger.error(f'Failed to connect to deluge client on {self.host}:{self.port}, Password does not match')
            else:
                raise

    def active_torrents_info(self, keys):
        return self.call('core.get_torrents_status', {'state': 'Active'}, keys)

    def seeding_torrents_info(self, keys):
        return self.call('core.get_torrents_status', {'state': 'Seeding'}, keys)


class Qbittorrent(qbittorrentapi.Client, BtClient):
    de_key_to_qb = {'name': 'name', 'tracker': 'tracker', 'total_size': 'size',
                    'upload_payload_rate': 'upspeed', 'state': 'state', 'total_seeds': 'num_complete'}

    def __init__(self, host='http://127.0.0.1', port=8080, username='', password='', **kwargs):
        self.target_name = kwargs.pop('name', f'{host}:{port}')
        self.map_rules = kwargs.pop('rules', None)
        super().__init__(host=host, port=port, username=username, password=password,
                         REQUESTS_ARGS={'timeout': 10}, FORCE_SCHEME_FROM_HOST=True,
                         VERIFY_WEBUI_CERTIFICATE=True if 'verify' not in kwargs else kwargs['verify'])

    def call(self, method, *args, **kwargs):
        try:
            return self.__getattribute__(method)(*args, **kwargs, _retries=5)
        except HTTPError as e:
            logger.error(f'Failed to connect to qbittorrent on {self.host}:{self.port} due to http error: {e}')
        except APIConnectionError as e:
            logger.error(f'Failed to connect to qbittorrent on {self.host}:{self.port} due to '
                         f'qbittorrentapi.exceptions.APIConnectionError:  {e}')

    def fix_return_value(self, lst, keys):
        torrents_info = {}
        if not lst:
            logger.warning(f'No torrent data returned from qbittorrent on {self.host}:{self.port}, skipped')
            return torrents_info
        for torrent in lst:
            _id = torrent['hash']
            torrents_info[_id] = {}
            for key in keys:
                torrents_info[_id][key] = torrent.get(self.de_key_to_qb[key])
        return torrents_info

    def active_torrents_info(self, keys):
        return self.fix_return_value(self.call('torrents_info', status_filter='active'), keys)

    def seeding_torrents_info(self, keys):
        return self.fix_return_value(self.call('torrents_info', status_filter='seeding'), keys)


class Transmission(transmission_rpc.Client, BtClient):
    de_key_to_tr = {'name': 'name', 'total_size': 'total_size',
                    'upload_payload_rate': 'rate_upload', 'state': 'status'}

    def __init__(self, host='http://127.0.0.1', port=9091, username='', password=''):
        super().__init__(host=host, port=port, username=username, password=password, timeout=10)
        self.host = host
        self.port = port

    def call(self, method, *args, **kwargs):
        try:
            return self.__getattribute__(method)(*args, **kwargs)
            # 这个 rpc 模块自动尝试 10 次不好改
        except (TransmissionTimeoutError, TransmissionConnectError) as e:
            logger.error(f'Error when connect to transmission client on {self.host}:{self.port} | {e}')

    def keys_to_dict(self, keys: List[str], torrent: transmission_rpc.Torrent):
        res = {key: torrent.__getattribute__(self.de_key_to_tr[key]) for key in keys if key in self.de_key_to_tr}
        if 'tracker' in keys:
            res['tracker'] = torrent.trackers[0].announce if torrent.trackers else None
        if 'total_seeds' in keys:
            res['total_seeds'] = torrent.tracker_stats[0].seeder_count if torrent.tracker_stats else 99999
        return res

    def active_torrents_info(self, keys: List[str]):
        return {torrent.hashString: self.keys_to_dict(keys, torrent)
                for torrent in self.call('get_torrents') if torrent.rate_upload > 0}

    def seeding_torrents_info(self, keys: List[str]):
        return {torrent.hashString: self.keys_to_dict(keys, torrent)
                for torrent in self.call('get_torrents') if torrent.status == 'seeding'}


class RuTorrent(BtClient):
    tr_keys = {'tracker', 'total_seeds'}

    def __init__(self, url, username, password, **kwargs):
        self.url = url
        self.auth = (username, password)
        self.verify = False if 'verify' not in kwargs else kwargs['verify']

    def call(self, method, *args, **kwargs):
        data = {'mode': method}
        data.update(kwargs)
        res = ''
        for i in range(6):
            try:
                res = requests.post(f"{self.url.rstrip('/')}/plugins/httprpc/action.php",
                                    auth=self.auth, data=data, verify=self.verify).text
                return json.loads(res)
            except json.JSONDecodeError as e:
                if 'Authorization Required' in res:
                    logger.error(f'Failed to connect to rutorrent instance via {self.url}, '
                                 f'check your username and password.')
                    return
                else:
                    logger.error(e)
                sleep(0.3 * 2 ** i)

    @staticmethod
    def info_from_list(keys, lst):
        res = {}
        if 'name' in keys:
            res['name'] = lst[4]
        if 'total_size' in keys:
            res['total_size'] = int(lst[5])
        if 'state' in keys:
            res['state'] = 'seeding' if int(lst[19]) == 0 else 'downloading'
        if 'upload_payload_rate' in keys:
            res['upload_payload_rate'] = int(lst[11])
        return res

    def update_tracker_info(self, info, lst):
        for _id, data in self.call('trkall').items():
            if _id.lower() in info:
                update = ({'tracker': None, 'total_seeds': 99999} if not data
                          else {'tracker': data[0][0], 'total_seeds': int(data[0][4])})
                info[_id.lower()].update({key: update[key] for key in lst})

    def torrents_info(self, status, keys):
        res = {}
        for _id, data in self.call('list')['t'].items():
            if status == 'active' and int(data[11]) <= 0:
                continue
            if status == 'seeding' and int(data[19]) != 0:
                continue
            res[_id.lower()] = self.info_from_list(keys, data)
        if set(keys) & self.tr_keys:
            self.update_tracker_info(res, set(keys) & self.tr_keys)
        return res

    def active_torrents_info(self, keys):
        return self.torrents_info('active', keys)

    def seeding_torrents_info(self, keys):
        return self.torrents_info('seeding', keys)


class UTorrent(BtClient):
    key_to_index = {'name': 2, 'total_size': 3, 'total_seeds': 15, 'upload_payload_rate': 8}

    def __init__(self, host='127.0.0.1', port=8080, username='', password='', **kwargs):
        if not any(host.startswith(pre) for pre in ('http://', 'https://')):
            host = f'http://{host}'
        self.url = f'{host}:{port}/gui'
        self.verify = True if 'verif' not in kwargs else kwargs['verify']
        self.auth = (username, password)
        self.token, self.cookies = None, None
        self.err_msg = f'Failed to get utorrent web-api token via {self.url}, Check your username and password'
        self.get_token()

    def get_token(self):
        resp = requests.get(f'{self.url}/token.html', auth=self.auth, verify=self.verify)
        if resp:
            self.token = BeautifulSoup(resp.text, 'lxml').div.text
            self.cookies = {'GUID': resp.cookies['GUID']}
        else:
            logger.error(self.err_msg)

    def call(self, method, *args, **kwargs):
        if method == 'list':
            url = f'{self.url}/?list=1'
        else:
            url = f'{self.url}/?action={method}'
        params = {'token': self.token}
        params.update(kwargs)
        for i in range(6):
            resp = ''
            try:
                resp = requests.get(url, auth=self.auth, cookies=self.cookies, params=params, verify=self.verify).text
                if not resp:
                    logger.error(self.err_msg)
                    return
                else:
                    return json.loads(resp)
            except Exception as e:
                if 'invalid request' in resp:
                    self.get_token()
                else:
                    logger.error(e)
                    sleep(0.3 * 2 ** i)

    @staticmethod
    def get_state(num, rem):
        """状态有很多种，这里敷衍一下和 rutorrent 一样"""
        if num % 2 == 0:
            return 'paused'
        return 'seeding' if rem == 0 else 'downloading'

    def get_tracker(self, info):
        for torrent in self.call('getprops', hash=list(info.keys()))['props']:
            info[torrent['hash'].lower()]['tracker'] = torrent['trackers'].split('\r\n')[0]

    def active_torrents_info(self, keys):
        return self.torrents_info('active', keys)

    def seeding_torrents_info(self, keys):
        return self.torrents_info('seeding', keys)

    def torrents_info(self, status, keys):
        res = {}
        for torrent in self.call('list')['torrents']:
            if status == 'active' and torrent[8] <= 0:
                continue
            if status == 'seeding' and self.get_state(torrent[1], torrent[18]) != 'seeding':
                continue
            res[torrent[0].lower()] = {}
            for key in keys:
                if key in self.key_to_index:
                    res[torrent[0].lower()][key] = torrent[self.key_to_index[key]]
            if 'state' in keys:
                res[torrent[0].lower()]['state'] = self.get_state(torrent[1], torrent[18])
        if 'tracker' in keys:
            self.get_tracker(res)
        return res


class MagicInfo(UserDict):
    def __init__(self, dic=None, **kwargs):
        self.lock = threading.RLock()
        super(MagicInfo, self).__init__(dic, **kwargs)
        self.c = False

    def __setitem__(self, key, value):
        with self.lock:
            if key in self.data:
                if 'uc' in value and 'uc' in self.data[key]:
                    value['uc'] += self.data[key]['uc']
                self.data[key].update(value)
            else:
                self.data[key] = dict(value)
            self.c = True

    def __set__(self, instance, value):
        with self.lock:
            self.data = dict(value)
            self.c = True

    def __iter__(self):
        with self.lock:
            return iter(list(self.data))

    def values(self):
        with self.lock:
            return [dict(value) for value in self.data.values()]

    @staticmethod
    def expires(record):
        return record.get('expires_at', record.get('ts', 0) + 86400)

    def active(self, key):
        with self.lock:
            record = self.data.get(key, {})
            return bool(record and ('ts' in record or 'expires_at' in record)
                        and self.expires(record) > time())

    def blocks_submission(self, tid, scope, renew_before):
        now = time()
        with self.lock:
            for key, record in self.data.items():
                if key.startswith('budget:'):
                    if not record.get('record_key') or str(record.get('torrent_id')) != str(tid):
                        continue
                    record_scope = record.get('scope') or self.record_scope(record['record_key'])
                    if record_scope != scope:
                        continue
                    if record.get('pending'):
                        return True
                    uncertain = record.get('uncertain')
                else:
                    # Historical paid records can have only a timestamp and spend total.
                    paid_legacy = 'ts' in record and (key.startswith('map_all:') or record.get('spent_uc', 0) > 0)
                    if str(record.get('tid')) != str(tid) or ('expires_at' not in record and not paid_legacy):
                        continue
                    if self.record_scope(key) != scope:
                        continue
                    uncertain = record.get('error') == 'send_uncertain'
                remaining = self.expires(record) - now
                if uncertain and record.get('ts', 0) + 86400 > now:
                    return True
                if remaining > 0 and (uncertain or renew_before <= 0 or remaining >= renew_before):
                    return True
        return False

    @staticmethod
    def record_scope(key):
        return 'ALL' if key.startswith('map_all:') else 'SELF'

    def replace(self, key, value):
        with self.lock:
            previous = self.data.get(key, {})
            for field in ('spent_uc', 'budget_managed'):
                if field in previous and field not in value:
                    value[field] = previous[field]
            self.data[key] = value
            self.c = True

    def del_unused(self):
        with self.lock:
            for key, record in list(self.data.items()):
                if record.get('pending') or time() - record.get('reserved', 0) < 600:
                    continue
                expiry = self.expires(record)
                if key.startswith('budget:'):
                    # Keep the receipt for deduplication even after it stops using 24h UC.
                    expiry = max(expiry, record.get('ts', 0) + 86400)
                if expiry <= time():
                    del self.data[key]
                    self.c = True

    def cost(self):
        with self.lock:
            return sum((value.get('amount', 0) if value.get('pending') or value.get('ts', 0) + 86400 > time() else 0)
                       if key.startswith('budget:') else
                       (0 if value.get('budget_managed') else value.get('uc') or value.get('spent_uc') or 0)
                       for key, value in self.data.items())

    def save(self):
        with self.lock:
            if self.c:
                path = os.path.abspath(CONFIG['data_path'])
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=os.path.dirname(path),
                                                 prefix='.magic-ledger-', delete=False) as fp:
                    json.dump(self.data, fp)
                    fp.flush()
                    os.fsync(fp.fileno())
                    temp_path = fp.name
                os.replace(temp_path, path)
                self.c = False

class Request:
    u2_args = CONFIG['requests_args']
    api_args = {'timeout': CONFIG['requests_args'].get('timeout'),
                'proxy': CONFIG['requests_args'].get('proxy')}

    def __init__(self):
        self.session = None

    async def request(self, url, method='get', retries=5, **kwargs):
        """异步 http 请求
        :rtype: str | Dict[str, str | Dict[str, List[Dict[str, str | int | None]]]]

        Examples
        --------
        >>> async with aiohttp.ClientSession() as self.session:
        ...     tasks = []
        ...     for index in range(3):
        ...         tasks.append(self.request(f"https://u2.dmhy.org/torrents.php?page={index}"))
        ...     await asyncio.gather(*tasks)
        """
        if url.startswith('https://u2.dmhy.org'):
            [kwargs.setdefault(key, val) for key, val in self.u2_args.items()]
        else:
            [kwargs.setdefault(key, val) for key, val in self.api_args.items()]
        kwargs.setdefault('timeout', 10)

        for i in range(retries + 1):
            try:
                async with self.session.request(method, url, **kwargs) as resp:
                    if resp.status < 300:
                        if url.startswith('https://u2.dmhy.org') and method == 'get':
                            logger.debug(f'Downloaded page: {url}')
                        return await (resp.text() if url.startswith('https://u2.dmhy.org') else resp.json())
                    else:
                        if resp.status == 404 and method.lower() == 'get' and url.startswith('https://u2.kysdm.com/api/'):
                            logger.warning(f'U2 API returned HTTP 404, using web fallback | {url}')
                            return None
                        logger.error(f'Incorrect status code <{resp.status}> | {url}')
                        await asyncio.sleep(3)
            except Exception as e:
                if i == retries:
                    logger.error(e)
                elif isinstance(e, asyncio.TimeoutError):
                    kwargs['timeout'] += 20


class MagicSeed(Request):
    magic_info = MagicInfo({})
    instances = []
    magic_lock = threading.Lock()
    reserved_tids = set()
    # ponytail: serialize submissions for this one U2 account; scans stay independent.
    send_lock = threading.Lock()
    map_inflight = set()

    def __new__(cls, *args, **kwargs):
        _instance = super().__new__(cls)
        if cls == MagicSeed and kwargs.get('register', True):
            cls.instances.append(_instance)
        return _instance

    def __init__(self, client, stop_event=None, register=True, rules=None):
        super(MagicSeed, self).__init__()
        self.client = client
        self.stop_event = stop_event
        self.regular_rules = CONFIG['magic_for_self'] if rules is None else rules

    def stopped(self):
        stop = getattr(self, 'stop_event', None)
        return stop is not None and stop.is_set()

    def wait_interval(self, seconds):
        stop = getattr(self, 'stop_event', None)
        if stop is None:
            sleep(seconds)
        else:
            stop.wait(seconds)

    async def main(self):
        if self.stopped():
            return
        tasks = []

        for _id, data in self.client.active_torrents_info(
                ['name', 'tracker', 'total_size', 'upload_payload_rate', 'state']).items():

            record = self.magic_info.get(_id, {})
            same_source = (record.get('source_name') == data['name']
                           and record.get('source_size') == data['total_size'])
            if (_id not in self.magic_info  # 魔法还在有效期内则不加入
                    or not same_source
                    or ('uc' in record and 'ts' not in record)
                    or ('error' in record and int(time()) >= record.get('ts', 0))
                    or ('ts' in record and not self.magic_info.active(_id))):
                if data['tracker'] and ('daydream.dmhy.best' in data['tracker']
                                        or 'tracker.dmhy.org' in data['tracker']):  # 过滤不是 U2 的种子
                    magic_downloading = self.regular_rules['magic_downloading']
                    if magic_downloading or data['state'] not in ['Downloading', 'downloading']:  # 过滤下载中的种子
                        if data['upload_payload_rate'] >= self.regular_rules['min_rate'] * 1024:
                            if data['total_size'] >= self.regular_rules['min_size'] * 1024 ** 3:
                                tasks.append(self.check_torrent(_id, data['name'], data['total_size']))

        if tasks:
            logger.info(f'[{getattr(self.client, "target_name", "unknown")}] {len(tasks)} candidate torrent(s) passed qB filters')

        async with aiohttp.ClientSession() as self.session:
            res = await asyncio.gather(*tasks)
        self.magic_info.del_unused()

        magic_tasks = []
        with self.magic_lock:
            self.reserved_tids.intersection_update(
                str(data['tid']) for data in self.magic_info.values() if data.get('tid') and 'reserved' in data
            )
            for __id, _tid, ur_233 in res:
                if self.stopped():
                    break
                tid_key = str(_tid)
                if _tid and __id not in self.magic_info and tid_key not in self.reserved_tids:
                    self.reserved_tids.add(tid_key)
                    self.magic_info[__id] = {'reserved': int(time()), 'tid': _tid}
                    magic_tasks.append(self.send_magic(
                        __id,
                        _tid,
                        {'user': 'SELF', 'hours': 24, 'ur': self.regular_rules['upload_ratio'], 'dr': 1}
                    ))
        async with aiohttp.ClientSession() as self.session:
            await asyncio.gather(*magic_tasks)
        self.magic_info.save()

    async def check_torrent(self, _id, name, total_size=None):
        if not CONFIG['api_token']:
            return await self.info_from_u2(_id, name, total_size)
        else:
            try:
                result = await self.info_from_api(_id, name, total_size)
                if result is not None:
                    return result
                logger.warning(f'Torrent {_id}: U2 API returned no data, using web fallback.')
            except Exception as e:
                logger.exception(e)
            return await self.info_from_u2(_id, name, total_size)

    async def info_from_u2(self, _id, name, total_size=None, require_unique=False):
        url = f'https://u2.dmhy.org/torrents.php'
        params = {'search': _id, 'search_area': 5}
        page = await self.request(url, params=params)
        soup = BeautifulSoup(page.replace('\n', ''), 'lxml')

        '''获取时区'''
        tz_info = soup.find('a', {'href': 'usercp.php?action=tracker#timezone'})['title']
        pre_suf = [['时区', '，点击修改。'], ['時區', '，點擊修改。'], ['Current timezone is ', ', click to change.']]
        tz = [tz_info[len(pre):-len(suf)].strip() for pre, suf in pre_suf if tz_info.startswith(pre)][0]
        timezone = pytz.timezone(tz)

        table = soup.select('table.torrents')
        tid = None
        if table:
            if require_unique:
                tids = {
                    match.group(1) for link in table[0].select('a[href]')
                    if (match := re.search(r'details\.php\?id=(\d+)', link.get('href', '')))
                }
                if len(tids) != 1:
                    logger.warning(f'Torrent {_id}, name: {name}: U2 hash lookup was not unique, retry later.')
                    return _id, None, False
            cont = table[0].contents[1].contents
            tid = int(cont[1].a['href'][15:-6])

            # 判断种子是否已有目标上传倍率优惠
            for img in cont[1].select('tr')[1].td.select('img') or []:
                existing_ratio = float(img.next_element.text[:-1].replace(',', '.'))
                if img.get('class') == ['arrowup'] and existing_ratio >= CONFIG['magic_for_self']['existing_skip_ratio']:
                    logger.info(
                        f"Torrent {_id}, id: {tid}: {existing_ratio}x upload magic existed!"
                    )
                    time_tag = cont[1].time
                    if time_tag:
                        magicst = int(self.ts(time_tag.get('title') or time_tag.text, timezone) - 86400)
                        self.magic_info.replace(_id, {'ts': magicst, 'tid': tid,
                                                      'source_name': name, 'source_size': total_size})
                    else:
                        self.magic_info.replace(_id, {'ts': int(time()) + 86400 * 30, 'tid': tid,
                                                      'source_name': name, 'source_size': total_size})
                    return _id, tid, True

            # 判断种子时间是否小于最小天数
            delta = time() - self.ts(cont[3].time.get('title') or cont[3].time.get_text(' '), timezone)
            if delta < CONFIG['magic_for_self']['min_d'] * 86400:
                self.magic_info.replace(_id, {'ts': int(time()), 'tid': tid,
                                              'source_name': name, 'source_size': total_size})
                return _id, tid, False

        else:
            logger.error(f'Torrent {_id} , name: {name} was not found in u2...')
            self.magic_info.replace(_id, {'ts': int(time()) + 300,
                                          'source_name': name, 'source_size': total_size,
                                          'error': 'not_found'})
        return _id, tid, False

    async def info_from_api(self, _id, name, total_size=None):
        _param = {'uid': CONFIG['uid'], 'token': CONFIG['api_token']}

        history_data = await self.request('https://u2.kysdm.com/api/v1/history',
                                          params={**_param, 'hash': _id})
        if history_data is None:
            return None
        tid = None
        if history_data['data']['history']:
            history = history_data['data']['history'][0]
            api_name = history.get('torrent_name')
            api_size = history.get('torrent_size')
            if ((api_name and api_name != name)
                    or (api_size and total_size is not None and int(api_size) != int(total_size))):
                logger.warning(f'Torrent {_id}, name: {name}: U2 history did not match qB metadata, retry later.')
                try:
                    fallback = await self.info_from_u2(_id, name, total_size, require_unique=True)
                    if fallback[1] is not None:
                        return fallback
                except Exception as e:
                    logger.warning(f'Torrent {_id}, name: {name}: U2 hash lookup failed: {e}')
                retry_count = int(self.magic_info.get(_id, {}).get('retry_count', 0)) + 1
                retry_seconds = (300, 900, 1800, 3600)[min(retry_count - 1, 3)]
                self.magic_info.replace(_id, {'ts': int(time()) + retry_seconds,
                                              'source_name': name, 'source_size': total_size,
                                              'error': 'history_mismatch', 'retry_count': retry_count})
                return _id, None, False

            tid = history['torrent_id']
            if self.magic_info.get(_id, {}).get('error') == 'history_mismatch':
                with self.magic_info.lock:
                    self.magic_info.data.pop(_id, None)
                    self.magic_info.c = True

            res = await self.request('https://u2.kysdm.com/api/v1/promotion_super',
                                     params={**_param, 'torrent_id': tid})
            if res is None:
                return None
            existing_ratio = float(res['data']['promotion_super'][0]['private_ratio'].split(' / ')[0])
            if existing_ratio >= CONFIG['magic_for_self']['existing_skip_ratio']:
                logger.info(
                    f"Torrent {_id}, id: {tid}: {existing_ratio}x upload magic existed!"
                )

                res = await self.request('https://u2.kysdm.com/api/v1/promotion_specific',
                                         params={**_param, 'torrent_id': tid})
                if res is None:
                    return None
                pro_list = res['data']['promotion']

                pro_end_time = time()
                for pro_data in pro_list:
                    if float(pro_data['ratio'].split(' / ')[0]) >= CONFIG['magic_for_self']['existing_skip_ratio']:
                        if not pro_data['for_user_id'] or pro_data['for_user_id'] == CONFIG['uid']:
                            if not pro_data['expiration_time']:
                                pro_end_time = time() + 86400 * 31
                                break
                            else:
                                end_time = self.ts(pro_data['expiration_time'].replace('T', ' '))
                                if self.ts(pro_data['from_time'].replace('T', ' ')) < time() < end_time:
                                    if end_time > pro_end_time:
                                        pro_end_time = end_time
                self.magic_info.replace(_id, {'ts': int(pro_end_time) - 86400, 'tid': tid,
                                              'source_name': name, 'source_size': total_size})
                return _id, tid, True

            upload_date = history_data['data']['history'][0]['uploaded_at']
            if time() - self.ts(upload_date.replace('T', ' ')) < CONFIG['magic_for_self']['min_d'] * 86400:
                self.magic_info.replace(_id, {'ts': int(time()), 'tid': tid,
                                              'source_name': name, 'source_size': total_size})
                return _id, tid, False

        else:
            logger.error(f'Torrent {_id} , name: {name} was not found...')
            self.magic_info.replace(_id, {'ts': int(time()) + 300,
                                          'source_name': name, 'source_size': total_size,
                                          'error': 'not_found'})
        return _id, tid, False

    @staticmethod
    def ts(date, tz=pytz.timezone('Asia/Shanghai')):
        dt = datetime.strptime(date, '%Y-%m-%d %H:%M:%S')
        return tz.localize(dt).timestamp()

    async def magic_form_data(self, tid):
        page = await self.request(
            f'https://u2.dmhy.org/promotion.php?action=magic&torrent={tid}'
        )
        soup = BeautifulSoup(page or '', 'lxml')
        form = next((form for form in soup.select('form')
                     if form.select_one(f'input[name="torrent"][value="{tid}"]')), None)
        if form is None:
            raise RuntimeError(f'Magic form for torrent {tid} was not found')
        return {
            field['name']: field.get('value', '')
            for field in form.select('input[type="hidden"][name]')
        }

    async def confirm_magic(self, response, tid, marker):
        def links_to_torrent(container):
            for link in container.select('a[href]'):
                href = urlsplit(link['href'])
                if (href.path in ('details.php', '/details.php')
                        and parse_qs(href.query).get('id') == [str(tid)]):
                    return True
            return False

        async def matches(promotion_id, torrent_verified=False):
            page = await self.request('https://u2.dmhy.org/promotion.php', retries=0, timeout=5,
                                      params={'action': 'detail', 'id': promotion_id})
            soup = BeautifulSoup(page or '', 'lxml')
            return (torrent_verified or links_to_torrent(soup)) and any(
                marker in legend.parent.stripped_strings for legend in soup.select('legend'))

        # An ID in the POST response is only a hint. Verify the recorded comment and TID.
        hint = re.search(r'promotion\.php\?action=detail(?:&amp;|&)id=(\d+)\b',
                         response if isinstance(response, str) else '')
        if hint and await matches(int(hint[1])):
            return int(hint[1])

        page = await self.request('https://u2.dmhy.org/promotion.php', retries=0, timeout=5,
                                  params={'action': 'list', 'page': 0})
        soup = BeautifulSoup(page or '', 'lxml')
        checked = {int(hint[1])} if hint else set()
        for row in soup.select('table[width="99%"] tr'):
            cell = row.find('td', recursive=False)
            promotion_text = cell.get_text(strip=True) if cell else ''
            if not re.fullmatch(r'[0-9]{1,15}', promotion_text):
                continue
            promotion_id = int(promotion_text)
            if promotion_id in checked or not links_to_torrent(row):
                continue
            checked.add(promotion_id)
            if await matches(promotion_id, torrent_verified=True):
                return promotion_id
            if len(checked) >= 3:
                break
        return None

    async def send_magic(self, _id, tid, _data, source='regular', min_remaining=0):
        await asyncio.get_running_loop().run_in_executor(None, self.send_lock.acquire)
        try:
            if self.stopped():
                return
            return await self._send_magic_locked(_id, tid, _data, source, min_remaining)
        finally:
            try:
                if source == 'regular':
                    with self.magic_lock, self.magic_info.lock:
                        record = self.magic_info.get(_id, {})
                        if ('reserved' in record and not any(key in record for key in ('ts', 'expires_at', 'error'))
                                and str(record.get('tid')) == str(tid)):
                            self.magic_info.data.pop(_id, None)
                            self.magic_info.c = True
                            self.reserved_tids.discard(str(tid))
                    self.magic_info.save()
            finally:
                self.send_lock.release()

    async def _send_magic_locked(self, _id, tid, _data, source, min_remaining):
        """
        Args:
            _id (str): 种子 hash
            tid (str | int): 种子 id
            _data (Dict[str, None | str | int | float]): 包含 ur, dr, hours, user 魔法信息的字典
        """
        budget_key = None
        migrated_key = None
        submitted = False
        try:
            scope = _data['user']
            map_all = scope == 'ALL'
            record_key = f'map_all:{_id}' if map_all else _id
            renew_before = min_remaining if source == 'map' and scope == 'SELF' else 0
            remaining = self.magic_info.expires(self.magic_info.get(record_key, {})) - time()
            renew_self = remaining < renew_before and not self.magic_info.get(record_key, {}).get('error')
            if ((self.magic_info.active(record_key) and not renew_self)
                    or self.magic_info.blocks_submission(tid, scope, renew_before)):
                logger.info(f'Torrent {_id}, id: {tid}: magic already recorded, skipped.')
                return
            data = {'action': 'magic', 'divergence': '', 'base_everyone': '', 'base_self': '', 'base_other': '',
                    'torrent': tid, 'tsize': '', 'ttl': '', 'user_other': '', 'start': 0, 'promotion': 8, 'comment': ''}
            data.update(await self.magic_form_data(tid))
            data.update(_data)
            submission_id = uuid4().hex
            marker = f'u2-auto-{submission_id}'
            data['comment'] = marker
            if self.stopped():
                return
            p1 = await self.request('https://u2.dmhy.org/promotion.php?test=1', method='post',
                                    allow_redirects=False, data=data)
            res_json = json.loads(p1)
            if self.stopped():
                return
            if res_json['status'] == 'operational':
                uc = int(float(BeautifulSoup(res_json['price'], 'lxml').span['title'].replace(',', '')))

                if uc > CONFIG['uc_max']:
                    logger.warning(f'Torrent id: {tid} cost {uc}uc, exceeds single-magic cap; skipped')
                    return

                cost = self.magic_info.cost()
                if cost + uc > CONFIG['total_uc_max']:
                    logger.warning(f'Torrent id: {tid}: 24h UC cap reached ({cost} + {uc}); skipped this round')
                    return

                # Account events have their own 24h clock, independent of magic duration.
                previous = dict(self.magic_info.get(_id, {}))
                previous_spent_uc = previous.get('spent_uc', 0)
                if previous_spent_uc and not previous.get('budget_managed'):
                    migrated_key = 'budget:' + uuid4().hex
                    self.magic_info[migrated_key] = {
                        'amount': previous_spent_uc, 'ts': int(time())}
                self.magic_info[_id] = {'budget_managed': True}
                budget_key = 'budget:' + submission_id
                self.magic_info[budget_key] = {'amount': uc, 'ts': int(time()), 'pending': True,
                    'record_key': record_key, 'torrent_id': tid, 'scope': scope, 'source': source,
                    'expires_at': int(time()) + int(data['hours']) * 3600}
                self.magic_info.save()  # Persist reservation BEFORE the irreversible POST.

                if self.stopped():
                    return
                submitted = True
                p2 = await self.request('https://u2.dmhy.org/promotion.php', method='post', retries=0,
                                        allow_redirects=False, data=data)
                now = int(time())
                expiry = now + int(data['hours']) * 3600
                promotion_id = await self.confirm_magic(p2, tid, marker)
                if promotion_id is not None:
                    # ALL free must not mark SELF upload magic as already sent.
                    self.magic_info[_id] = {'tid': tid, 'spent_uc': previous_spent_uc + uc, 'budget_managed': True}
                    if map_all:
                        self.magic_info.replace(record_key, {'ts': now, 'tid': tid, 'expires_at': expiry,
                                                             'ur': float(data['ur'])})
                    if not map_all or float(data['ur']) >= 2.33:
                        self.magic_info.replace(_id, {'ts': now, 'tid': tid, 'expires_at': expiry})
                    self.magic_info.replace(budget_key, {'amount': uc, 'ts': now, 'pending': False,
                       'record_key': record_key, 'torrent_id': tid, 'scope': scope, 'source': source,
                       'expires_at': expiry, 'promotion_id': promotion_id})
                    self.magic_info.save()
                    logger.info(f"Sent a {data['ur']}x upload and {data['dr']}x download "
                                f"magic to torrent {_id}, tid: {tid}, source {source}, user {data['user'].lower()}, "
                                f"duration {data['hours']}h, uc usage {uc}, 24h total {cost + uc}")
                    return True
                else:
                    logger.error(f'Torrent {_id}, id: {tid}: magic POST outcome uncertain; UC reservation retained')
                    self.magic_info.replace(record_key, {'ts': now, 'tid': tid, 'expires_at': expiry,
                                                         'error': 'send_uncertain'})
                    self.magic_info[budget_key] = {'ts': now, 'expires_at': expiry, 'pending': False, 'uncertain': True}
                    self.magic_info.save()

        except Exception as e:
            if budget_key and submitted:
                logger.error(f'Torrent {_id}, id: {tid}: magic POST outcome uncertain ({type(e).__name__}); UC reservation retained')
                now = int(time())
                expiry = now + int(_data['hours']) * 3600
                self.magic_info[budget_key] = {'ts': now, 'expires_at': expiry, 'pending': False, 'uncertain': True}
                self.magic_info.replace(record_key, {'ts': now, 'tid': tid, 'expires_at': expiry, 'error': 'send_uncertain'})
                self.magic_info.save()
            else:
                logger.exception(e)
        finally:
            if budget_key and not submitted:
                with self.magic_info.lock:
                    self.magic_info.data.pop(budget_key, None)
                    if migrated_key:
                        self.magic_info.data.pop(migrated_key, None)
                    if previous:
                        self.magic_info.data[_id] = previous
                    else:
                        self.magic_info.data.pop(_id, None)
                    self.magic_info.c = True
                self.magic_info.save()

    def magic_for_self(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            while not self.stopped():
                try:
                    loop.run_until_complete(self.main())
                except Exception as e:
                    logger.exception(e)
                finally:
                    gc.collect()
                    self.wait_interval(self.regular_rules['interval'])
        finally:
            loop.close()


class Run(MagicSeed):
    def __init__(self):
        super(Run, self).__init__(None)
        try:
            with open(CONFIG['data_path'], 'r', encoding='utf-8') as fp:
                data = json.load(fp)
        except FileNotFoundError:
            data = {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError('Invalid magic ledger; worker startup blocked') from None
        if not isinstance(data, dict):
            raise ValueError('Invalid magic ledger; expected an object')
        for key, record in data.items():
            if not isinstance(record, dict) or any(
                    type(record[field]) not in (int, float) or not math.isfinite(record[field]) or record[field] < 0
                    for field in ('ts', 'expires_at', 'reserved', 'uc', 'spent_uc', 'amount') if field in record):
                raise ValueError('Invalid magic ledger record; worker startup blocked')
            if key.startswith('budget:') and not {'amount', 'ts'} <= record.keys():
                raise ValueError('Invalid magic ledger budget; worker startup blocked')
        self.magic_info = data
        for key, info in list(self.magic_info.items()):
            if 'tid' in info and 'ts' in info and 'uc' in info:
                info['spent_uc'] = info.pop('uc')
                self.magic_info.c = True
                self.magic_info.replace(key, info)
            if key.startswith('budget:') and info.get('pending'):
                if info.get('record_key'):
                    self.magic_info.replace(info['record_key'], {'ts': info['ts'], 'tid': info.get('torrent_id'),
                        'expires_at': info.get('expires_at', info['ts'] + 86400), 'error': 'send_uncertain'})
                self.magic_info.replace(key, {**info, 'pending': False, 'uncertain': True})
            if info.get('spent_uc') and not info.get('budget_managed'):
                # Legacy ts may encode promotion expiry, not spending time: count conservatively.
                self.magic_info['budget:' + uuid4().hex] = {'amount': info['spent_uc'], 'ts': int(time())}
                self.magic_info[key] = {'budget_managed': True}
        self.magic_info.save()
        self.clients = []  # 多线程调用同一个 deluge 就 segfault，没找到好的解决办法
        self.map_clients = []

    async def main(self):
        if self.stopped():
            return
        if not self.map_clients:
            logger.warning('Map magic qB is not configured; skipped')
            return

        info = {}
        pools = []
        for index, client in enumerate(self.map_clients, 1):
            node_name = getattr(client, 'target_name', f'地图炮 qB {index}')
            try:
                torrents = client.seeding_torrents_info(['name', 'total_seeds', 'tracker'])
                node_ids = []
                for _id, data in torrents.items():
                    tracker = str(data.get('tracker') or '')
                    if not ('daydream.dmhy.best' in tracker or 'tracker.dmhy.org' in tracker):
                        continue
                    if data.get('total_seeds') is None:
                        continue
                    node_ids.append(_id)
                    if _id in info:
                        info[_id]['total_seeds'] = max(info[_id]['total_seeds'], data['total_seeds'])
                    else:
                        info[_id] = dict(data)
                rules = getattr(client, 'map_rules', None) or CONFIG['magic_for_all']
                pools.append((node_name, node_ids, rules))
            except Exception as exc:
                logger.warning(f'[{node_name}] Map magic qB query failed ({type(exc).__name__}), skipped')

        _id_list = []
        selected = set()
        rules_by_id = {}
        for node_name, node_ids, rules in pools:
            num = rules['torrent_num']
            candidates = []
            for _id in node_ids:
                if _id in selected or _id in self.map_inflight:
                    continue
                if self.magic_info.active(f'map_all:{_id}'):
                    continue
                if 0 <= info[_id]['total_seeds'] <= rules['max_seeder_num']:
                    candidates.append(_id)
            with self.magic_lock:
                candidates = [h for h in candidates if h not in self.map_inflight
                              and not self.magic_info.active(f'map_all:{h}')]
                chosen = random.sample(candidates, num) if len(candidates) >= num else candidates
                self.map_inflight.update(chosen)
            selected.update(chosen)
            _id_list.extend(chosen)
            rules_by_id.update({h: rules for h in chosen})
            logger.info(f'[{node_name}] Map magic selected {len(chosen)}/{num} torrent(s), '
                        f'interval {rules["interval"]}s, seeders <= {rules["max_seeder_num"]}, '
                        f'duration {rules["hours"]}h, min remaining {rules["min_rm_hr"]}h, '
                        f'all 2.33x {rules["233_all"]} --> {chosen}')

        try:
            await self.send_map_selection(_id_list, info, rules_by_id)
        finally:
            with self.magic_lock:
                self.map_inflight.difference_update(_id_list)

    async def send_map_selection(self, _id_list, info, rules_by_id):
        tasks = [self.check_torrent(_id, info[_id]['name']) for _id in _id_list]
        async with aiohttp.ClientSession() as self.session:
            res = await asyncio.gather(*tasks, return_exceptions=True)
        self.magic_info.del_unused()

        magic_tasks = []
        for result in res:
            if self.stopped():
                break
            if isinstance(result, BaseException):
                logger.warning(f'Map magic candidate check failed ({type(result).__name__}), skipped')
                continue
            __id, _tid, ur_233 = result
            rules = rules_by_id[__id]
            hr = rules['hours']
            if _tid:
                if ur_233 and not (
                        self.magic_info.expires(self.magic_info.get(__id, {})) - time() < rules['min_rm_hr'] * 3600
                ):
                    magic_tasks.append(self.send_magic(__id, _tid, {'user': 'ALL', 'hours': hr, 'ur': 1, 'dr': 0}, 'map'))
                elif rules['233_all']:
                    magic_tasks.append(self.send_magic(__id, _tid, {'user': 'ALL', 'hours': hr, 'ur': 2.33, 'dr': 0}, 'map'))
                else:
                    magic_tasks.append(self.send_magic(__id, _tid, {'user': 'ALL', 'hours': hr, 'ur': 1, 'dr': 0}, 'map'))
                    magic_tasks.append(self.send_magic(__id, _tid, {'user': 'SELF', 'hours': hr, 'ur': 2.33, 'dr': 1},
                                                       'map', min_remaining=rules['min_rm_hr'] * 3600))

        async with aiohttp.ClientSession() as self.session:
            await asyncio.gather(*magic_tasks)
        self.magic_info.save()

    def magic_for_all(self):
        while not self.stopped():
            try:
                asyncio.run(self.main())
            except Exception as e:
                logger.exception(e)
            finally:
                gc.collect()
                rules = getattr(self.map_clients[0], 'map_rules', None) or CONFIG['magic_for_all']
                self.wait_interval(rules['interval'])

    def controlled_workers(self, mode, stop_event, settings=None):
        if mode == 'regular':
            rules = None if settings is None else regular_rules(settings)
            if settings is None:
                targets = CONFIG['clients_info']
                targets = parse_qb_clients() if targets is None else targets
            else:
                targets = [dict(type='qbittorrent', **target) for target in parse_qb_targets(settings)]
            workers = []
            for target in targets:
                options = dict(target)
                client = name_to_class[options.pop('type')](**options)
                workers.append(MagicSeed(client, stop_event=stop_event, register=False, rules=rules).magic_for_self)
            return workers
        if mode != 'map':
            raise ValueError('Unknown mode')
        workers = []
        for target in parse_map_magic_qbs(settings):
            client = Qbittorrent(**target)
            worker = Run.__new__(Run)
            MagicSeed.__init__(worker, client, stop_event=stop_event)
            worker.map_clients = [client]
            workers.append(worker.magic_for_all)
        return workers

    def run(self):
        map_workers = []
        if CONFIG['magic_for_all']['enable']:
            for client in self.map_clients:
                worker = Run.__new__(Run)
                MagicSeed.__init__(worker, client)
                worker.map_clients = [client]
                map_workers.append(worker)
        self_workers = self.instances if CONFIG['magic_for_self']['enable'] else []
        with ThreadPoolExecutor(max_workers=max(1, len(map_workers) + len(self_workers))) as executor:
            for worker in map_workers:
                executor.submit(worker.magic_for_all)
            for worker in self_workers:
                executor.submit(worker.magic_for_self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not isinstance(exc_val, KeyboardInterrupt):
            logger.exception(exc_val)
        os._exit(0)


logger.add(level='DEBUG', sink=CONFIG['log_path'], rotation="5 MB")

if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

class_to_name = {Deluge: ['de', 'Deluge', 'deluge'],
                 Qbittorrent: ['qb', 'QB', 'qbittorrent', 'qBittorrent'],
                 Transmission: ['tr', 'Transmission', 'transmission'],
                 RuTorrent: ['ru', 'RuTorrent', 'rutorrent'],
                 UTorrent: ['ut', 'UT', 'utorrent', 'uTorrent', 'µTorrent']}
name_to_class = {name: cls for cls, lst in class_to_name.items() for name in lst}

with Run() as r:
    managed = [os.environ.get(name) for name in
               ('U2_MAGIC_CONTROL_PATH', 'U2_MAGIC_STATUS_PATH', 'U2_MAGIC_SESSION')]
    if any(managed):
        if not all(managed):
            raise ValueError('Incomplete managed engine configuration')
        loader = None
        if MANAGED_CONFIG_PATH:
            loader = partial(read_group_config, MANAGED_CONFIG_PATH, config_revision(os.environ, 'shared'))
        run_controlled(r.controlled_workers, *managed, load_group_config=loader)
    else:
        if CONFIG['magic_for_self']['enable']:
            targets = CONFIG['clients_info']
            for client_info in parse_qb_clients() if targets is None else targets:
                options = dict(client_info)
                c_type = options.pop('type')
                MagicSeed(name_to_class[c_type](**options))
                r.clients.append(name_to_class[c_type](**options))
        if CONFIG['magic_for_all']['enable']:
            r.map_clients = [Qbittorrent(**target) for target in parse_map_magic_qbs()]
        r.run()
