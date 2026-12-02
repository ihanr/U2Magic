import ast
import asyncio
import atexit
import importlib.util
import json
import tempfile
import types
from pathlib import Path
from unittest import mock


def load_webui():
    spec = importlib.util.spec_from_file_location("webui_under_test", Path(__file__).with_name("webui.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_auto_magic_seeds():
    path = Path(__file__).with_name("auto_magic_seeds.py")
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    tree.body = [
        node for node in tree.body
        if not isinstance(node, ast.With)
        and not (isinstance(node, ast.Import) and any(alias.name == "aiohttp" for alias in node.names))
        and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                 and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "add"
                 and isinstance(node.value.func.value, ast.Name) and node.value.func.value.id == "logger")
    ]

    class EmptySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    module = types.ModuleType("auto_magic_seeds_under_test")
    module.__file__ = str(path)
    module.aiohttp = types.SimpleNamespace(ClientSession=EmptySession)
    exec(compile(tree, str(path), "exec"), module.__dict__)
    module._test_directory = tempfile.TemporaryDirectory()
    atexit.register(module._test_directory.cleanup)
    module.CONFIG["data_path"] = str(Path(module._test_directory.name) / "magic.json")
    return module


def test_records_do_not_show_pending_when_timestamp_exists():
    webui = load_webui()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "auto_magic_seeds.data.txt").write_text(json.dumps({
            "a" * 40: {"uc": 1234, "ts": 1781812828, "tid": 123},
            "b" * 40: {"uc": 5678, "tid": 456},
        }), encoding="utf-8")
        with mock.patch.object(webui, "ROOT", root), mock.patch.object(webui, "LOG_DIR", root / "logs"):
            records = webui.read_magic_records()

    assert [record["tid"] for record in records if record["status"] == "待确认"] == ["456"]


def test_status_config_redacts_secrets():
    webui = load_webui()
    config = {
        "U2_COOKIE": "cookie-value",
        "U2_API_TOKEN": "token-value",
        "QB_TARGETS": json.dumps([{
            "name": "qB",
            "host": "http://127.0.0.1",
            "port": 8080,
            "username": "user",
            "password": "secret",
        }]),
    }

    redacted = webui.public_config(config)
    targets = json.loads(redacted["QB_TARGETS"])

    assert redacted["U2_COOKIE"] == ""
    assert redacted["U2_API_TOKEN"] == ""
    assert targets[0]["password"] == ""


def test_blank_secrets_are_preserved_on_save():
    webui = load_webui()
    old_targets = [{
        "name": "qB",
        "host": "http://127.0.0.1",
        "port": 8080,
        "username": "user",
        "password": "old-secret",
    }]
    new_targets = [{
        "name": "qB",
        "host": "http://127.0.0.1",
        "port": 8080,
        "username": "user",
        "password": "",
    }]

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config_path = root / "webui_config.json"
        config_path.write_text(json.dumps({
            **webui.DEFAULT_CONFIG,
            "U2_COOKIE": "old-cookie",
            "U2_API_TOKEN": "old-token",
            "QB_TARGETS": json.dumps(old_targets),
        }), encoding="utf-8")
        incoming = {
            **webui.DEFAULT_CONFIG,
            "U2_COOKIE": "",
            "U2_API_TOKEN": "",
            "QB_TARGETS": json.dumps(new_targets),
        }

        with mock.patch.object(webui, "ROOT", root), mock.patch.object(webui, "CONFIG_PATH", config_path):
            saved = webui.save_config(incoming)

    saved_targets = json.loads(saved["QB_TARGETS"])
    assert saved["U2_COOKIE"] == "old-cookie"
    assert saved["U2_API_TOKEN"] == "old-token"
    assert saved_targets[0]["password"] == "old-secret"


def test_webui_sidebar_loads_its_assets():
    webui = load_webui()

    assert 'id="sidebar"' in webui.HTML
    assert '/assets/console.css' in webui.HTML
    assert '/assets/console.js' in webui.HTML
    assert (webui.ASSET_DIR / 'console.js').is_file()
    assert (webui.ASSET_DIR / 'console.css').is_file()


def test_map_magic_records_keep_all_and_self_for_the_same_tid():
    webui = load_webui()
    torrent_hash = "f" * 40
    lines = [
        f"2026-09-17 01:00:00.000 | INFO - Sent a 1x upload and 0x download magic to torrent {torrent_hash}, tid: 123, source map, user all, duration 24h, uc usage 100, 24h total 100",
        f"2026-09-17 01:00:01.000 | INFO - Sent a 2.33x upload and 1x download magic to torrent {torrent_hash}, tid: 123, source map, user self, duration 24h, uc usage 200, 24h total 300",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "auto_magic_seeds.log").write_text("\n".join(lines), encoding="utf-8")
        with mock.patch.object(webui, "ROOT", root), mock.patch.object(webui, "LOG_DIR", root / "logs"):
            records = webui.read_magic_records()

    assert [(record["source"], record["user"]) for record in records] == [
        ("地图炮", "自己"),
        ("地图炮", "全员"),
    ]


def test_sent_record_hides_existing_record_for_the_same_tid():
    webui = load_webui()
    torrent_hash = "7" * 40
    lines = [
        f"2026-09-17 01:00:00.000 | INFO - Sent a 2.33x upload and 1x download magic to torrent {torrent_hash}, tid: 123, source regular, user self, duration 24h, uc usage 100, 24h total 100",
        f"2026-09-17 01:00:01.000 | INFO - Torrent {torrent_hash}, id: 123: 2.33x upload magic existed!",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "auto_magic_seeds.log").write_text("\n".join(lines), encoding="utf-8")
        with mock.patch.object(webui, "ROOT", root), mock.patch.object(webui, "LOG_DIR", root / "logs"):
            records = webui.read_magic_records()

    assert [(record["status"], record["tid"]) for record in records] == [("已发送", "123")]


def test_records_include_events_older_than_the_last_300_log_lines():
    webui = load_webui()
    torrent_hash = "8" * 40
    lines = [
        f"2026-09-17 01:00:00.000 | INFO - Torrent {torrent_hash}, id: 26682: 2.0x upload magic existed!",
        *[
            f"2026-09-17 01:01:{index % 60:02d}.000 | DEBUG - unrelated log line {index}"
            for index in range(300)
        ],
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "auto_magic_seeds.log").write_text("\n".join(lines), encoding="utf-8")
        with mock.patch.object(webui, "ROOT", root), mock.patch.object(webui, "LOG_DIR", root / "logs"):
            records = webui.read_magic_records()

    assert [(record["status"], record["tid"]) for record in records] == [("已存在", "26682")]


def test_map_magic_reads_only_the_dedicated_qb_target():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    calls = []

    class Client:
        def __init__(self, name, torrent_hash):
            self.target_name, self.torrent_hash = name, torrent_hash

        def seeding_torrents_info(self, _keys):
            calls.append(self.target_name)
            return {
                self.torrent_hash: {
                    "name": self.target_name,
                    "total_seeds": 1,
                    "tracker": "http://daydream.dmhy.best/announce",
                },
            }

    async def check_torrent(torrent_hash, _name):
        return torrent_hash, None, False

    auto.MagicSeed.magic_info = auto.MagicInfo({})
    run = auto.Run.__new__(auto.Run)
    run.clients = [Client("常规 qB", "a" * 40)]
    run.map_clients = [Client("地图炮 qB", "b" * 40)]
    run.check_torrent = check_torrent

    asyncio.run(run.main())

    assert calls == ["地图炮 qB"]


def test_map_magic_excludes_recent_all_map_before_sampling():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    blocked_hash = "a" * 40
    eligible_hash = "b" * 40
    checked = []

    class Client:
        @staticmethod
        def seeding_torrents_info(_keys):
            return {
                blocked_hash: {
                    "name": "already mapped",
                    "total_seeds": 1,
                    "tracker": "http://daydream.dmhy.best/announce",
                },
                eligible_hash: {
                    "name": "eligible",
                    "total_seeds": 1,
                    "tracker": "http://daydream.dmhy.best/announce",
                },
            }

    async def check_torrent(torrent_hash, name):
        checked.append((torrent_hash, name))
        return torrent_hash, None, False

    auto.CONFIG["magic_for_all"]["torrent_num"] = 1
    run = auto.Run.__new__(auto.Run)
    run.map_clients = [Client()]
    run.magic_info = auto.MagicInfo({f"map_all:{blocked_hash}": {"ts": 1000, "tid": 123}})
    run.check_torrent = check_torrent

    with mock.patch.object(auto, "time", return_value=1001), mock.patch.object(auto.random, "sample", side_effect=lambda items, _n: items):
        asyncio.run(run.main())

    assert checked == [(eligible_hash, "eligible")]


def test_expired_magic_does_not_keep_tid_reserved():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    class EmptyClient:
        @staticmethod
        def active_torrents_info(_keys):
            return {}

    with tempfile.TemporaryDirectory() as tmp:
        auto.CONFIG["data_path"] = str(Path(tmp) / "auto_magic_seeds.data.txt")
        auto.MagicSeed.reserved_tids = {"456"}
        auto.MagicSeed.magic_info = auto.MagicInfo({
            "a" * 40: {"tid": 456, "ts": 1},
        })

        asyncio.run(auto.MagicSeed(EmptyClient()).main())

    assert "456" not in auto.MagicSeed.reserved_tids


def test_completed_magic_cost_counts_spent_uc():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    info = auto.MagicInfo({
        "a" * 40: {"tid": 123, "ts": 1, "spent_uc": 1200},
        "b" * 40: {"tid": 456, "uc": 300},
    })

    assert info.cost() == 1500


def test_magic_does_not_exceed_completed_24h_budget():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "c" * 40
    auto.CONFIG["total_uc_max"] = 1000
    seed = auto.MagicSeed(None)
    seed.magic_info = auto.MagicInfo({
        "a" * 40: {"tid": 123, "ts": int(auto.time()), "spent_uc": 900},
    })
    calls = []

    async def request(url, method="get", **_kwargs):
        calls.append(url)
        if method == "get":
            return (
                '<form><input type="hidden" name="torrent" value="789">'
                '<input type="hidden" name="_csrf" value="test-token"></form>'
            )
        if "test=1" in url:
            return json.dumps({"status": "operational", "price": '<span title="200"></span>'})
        return "<script></script>"

    async def no_sleep(_seconds):
        return None

    seed.request = request
    auto.asyncio.sleep = no_sleep
    auto.logger = types.SimpleNamespace(warning=lambda _message: None)
    asyncio.run(seed.send_magic(torrent_hash, 789, {"user": "SELF", "hours": 24, "ur": 2.33, "dr": 1}))

    assert calls == [
        "https://u2.dmhy.org/promotion.php?action=magic&torrent=789",
        "https://u2.dmhy.org/promotion.php?test=1",
    ]


def test_magic_fetches_csrf_form_fields_before_submitting():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "d" * 40
    seed = auto.MagicSeed(None)
    seed.magic_info = auto.MagicInfo({})
    calls = []

    async def request(url, method="get", **kwargs):
        calls.append((url, method, kwargs.get("data", {}).copy()))
        if method == "get":
            return (
                '<form action="promotion.php" method="post">'
                '<input type="hidden" name="_csrf" value="test-token">'
                '<input type="hidden" name="base_self" value="from-form">'
                '<input type="hidden" name="torrent" value="789">'
                '</form>'
            )
        if "test=1" in url:
            return json.dumps({"status": "operational", "price": '<span title="200"></span>'})
        return "<script>ok</script>"

    seed.request = request
    seed.confirm_magic = mock.AsyncMock(return_value=731)
    asyncio.run(seed.send_magic(
        torrent_hash, 789,
        {"user": "SELF", "hours": 24, "ur": 2.33, "dr": 1},
    ))

    assert [call[:2] for call in calls] == [
        ("https://u2.dmhy.org/promotion.php?action=magic&torrent=789", "get"),
        ("https://u2.dmhy.org/promotion.php?test=1", "post"),
        ("https://u2.dmhy.org/promotion.php", "post"),
    ]
    assert calls[1][2]["_csrf"] == "test-token"
    assert calls[2][2]["_csrf"] == "test-token"


def test_magic_logs_the_qb_target_when_a_torrent_passes_qb_filters():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "e" * 40
    messages = []

    class Client:
        target_name = "UK1"

        @staticmethod
        def active_torrents_info(_keys):
            return {
                torrent_hash: {
                    "name": "candidate",
                    "tracker": "http://daydream.dmhy.best/announce",
                    "total_size": 20 * 1024 ** 3,
                    "upload_payload_rate": 10 * 1024 ** 2,
                    "state": "downloading",
                },
            }

    async def check_torrent(_hash, _name, _size):
        return torrent_hash, None, False

    auto.MagicSeed.magic_info = auto.MagicInfo({})
    seed = auto.MagicSeed(Client())
    seed.check_torrent = check_torrent
    auto.logger = types.SimpleNamespace(info=messages.append)

    asyncio.run(seed.main())

    assert any("[UK1]" in message and "1 candidate" in message for message in messages), messages


def test_legacy_hash_record_is_rechecked_for_a_qb_torrent():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "f" * 40
    checked = []

    class Client:
        target_name = "UK1"

        @staticmethod
        def active_torrents_info(_keys):
            return {
                torrent_hash: {
                    "name": "Hyperdimension",
                    "tracker": "http://daydream.dmhy.best/announce",
                    "total_size": 20 * 1024 ** 3,
                    "upload_payload_rate": 10 * 1024 ** 2,
                    "state": "downloading",
                },
            }

    async def check_torrent(*args):
        checked.append(args)
        return torrent_hash, None, False

    auto.MagicSeed.magic_info = auto.MagicInfo({
        torrent_hash: {"ts": int(auto.time()), "tid": 33025},
    })
    seed = auto.MagicSeed(Client())
    seed.check_torrent = check_torrent

    asyncio.run(seed.main())

    assert checked == [(torrent_hash, "Hyperdimension", 20 * 1024 ** 3)]


def test_expired_history_mismatch_is_rechecked_after_five_minutes():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "0" * 40
    checked = []
    size = 20 * 1024 ** 3

    class Client:
        @staticmethod
        def active_torrents_info(_keys):
            return {
                torrent_hash: {
                    "name": "candidate",
                    "tracker": "http://daydream.dmhy.best/announce",
                    "total_size": size,
                    "upload_payload_rate": 10 * 1024 ** 2,
                    "state": "downloading",
                },
            }

    async def check_torrent(*args):
        checked.append(args)
        return torrent_hash, None, False

    auto.MagicSeed.magic_info = auto.MagicInfo({
        torrent_hash: {
            "ts": int(auto.time()) - 1,
            "source_name": "candidate",
            "source_size": size,
            "error": "history_mismatch",
        },
    })
    seed = auto.MagicSeed(Client())
    seed.check_torrent = check_torrent

    asyncio.run(seed.main())

    assert checked == [(torrent_hash, "candidate", size)]


def test_second_history_mismatch_waits_fifteen_minutes():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "1" * 40
    size = 20 * 1024 ** 3
    seed = auto.MagicSeed(None)
    seed.magic_info = auto.MagicInfo({
        torrent_hash: {
            "ts": 1,
            "source_name": "candidate",
            "source_size": size,
            "error": "history_mismatch",
            "retry_count": 1,
        },
    })

    async def request(_url, **_kwargs):
        return {"data": {"history": [{
            "torrent_id": 123,
            "torrent_name": "different candidate",
            "torrent_size": size,
        }]}}

    seed.request = request
    with mock.patch.object(auto, "time", return_value=1000):
        asyncio.run(seed.info_from_api(torrent_hash, "candidate", size))

    record = seed.magic_info[torrent_hash]
    assert record["retry_count"] == 2
    assert record["ts"] == 1900


def test_history_mismatch_falls_back_to_u2_hash_lookup():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "f" * 40
    size = 20 * 1024 ** 3
    seed = auto.MagicSeed(None)

    async def request(_url, **_kwargs):
        return {"data": {"history": [{
            "torrent_id": 123,
            "torrent_name": "different candidate",
            "torrent_size": size,
        }]}}

    async def u2_hash_lookup(_id, name, total_size, require_unique=False):
        assert (_id, name, total_size) == (torrent_hash, "candidate", size)
        assert require_unique is True
        return _id, 456, False

    seed.request = request
    seed.info_from_u2 = u2_hash_lookup
    auto.CONFIG["api_token"] = "test"

    assert asyncio.run(seed.check_torrent(torrent_hash, "candidate", size)) == (torrent_hash, 456, False)


def test_recovered_history_mismatch_sends_magic_in_the_same_round():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "2" * 40
    size = 20 * 1024 ** 3
    sent = []

    class Client:
        @staticmethod
        def active_torrents_info(_keys):
            return {
                torrent_hash: {
                    "name": "candidate",
                    "tracker": "http://daydream.dmhy.best/announce",
                    "total_size": size,
                    "upload_payload_rate": 10 * 1024 ** 2,
                    "state": "uploading",
                },
            }

    async def request(url, **_kwargs):
        if url.endswith("/history"):
            return {"data": {"history": [{
                "torrent_id": 789,
                "torrent_name": "candidate",
                "torrent_size": size,
                "uploaded_at": "2010-01-01T00:00:00",
            }]}}
        return {"data": {"promotion_super": [{"private_ratio": "1.00 / 0.00"}]}}

    async def send_magic(*args):
        sent.append(args[:2])

    auto.CONFIG["api_token"] = "test"
    auto.MagicSeed.magic_info = auto.MagicInfo({
        torrent_hash: {
            "ts": int(auto.time()) - 1,
            "source_name": "candidate",
            "source_size": size,
            "error": "history_mismatch",
        },
    })
    auto.MagicSeed.reserved_tids = set()
    seed = auto.MagicSeed(Client())
    seed.request = request
    seed.send_magic = send_magic

    with tempfile.TemporaryDirectory() as tmp:
        auto.CONFIG["data_path"] = str(Path(tmp) / "magic.json")
        asyncio.run(seed.main())

    assert sent == [(torrent_hash, 789)]


def test_map_free_magic_can_follow_existing_self_magic_only_once():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "3" * 40
    tid = 123
    requests = []
    seed = auto.MagicSeed(None)
    seed.magic_info = auto.MagicInfo({
        torrent_hash: {"ts": 999, "tid": tid, "spent_uc": 100},
    })

    async def magic_form_data(_tid):
        return {}

    async def request(url, **_kwargs):
        requests.append(url)
        if url.endswith("?test=1"):
            return json.dumps({"status": "operational", "price": '<span title="100"></span>'})
        return "<script>ok</script>"

    seed.magic_form_data = magic_form_data
    seed.request = request
    seed.confirm_magic = mock.AsyncMock(return_value=731)
    magic = {"user": "ALL", "hours": 24, "ur": 1, "dr": 0}
    with mock.patch.object(auto, "time", return_value=1000):
        asyncio.run(seed.send_magic(torrent_hash, tid, magic, "map"))
        asyncio.run(seed.send_magic(torrent_hash, tid, magic, "map"))

    assert requests == [
        "https://u2.dmhy.org/promotion.php?test=1",
        "https://u2.dmhy.org/promotion.php",
    ]
    assert seed.magic_info[torrent_hash]["spent_uc"] == 200
    assert seed.magic_info[f"map_all:{torrent_hash}"]["ts"] == 1000


def test_existing_magic_keeps_a_short_remaining_time_for_map_magic():
    try:
        auto = load_auto_magic_seeds()
    except ModuleNotFoundError:
        return

    torrent_hash = "4" * 40
    now = 1700000000
    end_time = now + 1800
    zone = auto.pytz.timezone("Asia/Shanghai")
    seed = auto.MagicSeed(None)
    seed.magic_info = auto.MagicInfo({})

    async def request(url, **_kwargs):
        if url.endswith("/history"):
            return {"data": {"history": [{
                "torrent_id": 123,
                "torrent_name": "candidate",
                "torrent_size": 1024,
                "uploaded_at": "2010-01-01T00:00:00",
            }]}}
        if url.endswith("/promotion_super"):
            return {"data": {"promotion_super": [{"private_ratio": "2.33 / 0.00"}]}}
        return {"data": {"promotion": [{
            "ratio": "2.33 / 0.00",
            "for_user_id": auto.CONFIG["uid"],
            "from_time": auto.datetime.fromtimestamp(now - 60, zone).strftime("%Y-%m-%dT%H:%M:%S"),
            "expiration_time": auto.datetime.fromtimestamp(end_time, zone).strftime("%Y-%m-%dT%H:%M:%S"),
        }]}}

    seed.request = request
    with mock.patch.object(auto, "time", return_value=now):
        asyncio.run(seed.info_from_api(torrent_hash, "candidate", 1024))

    assert seed.magic_info[torrent_hash]["ts"] + 86400 - now == 1800


if __name__ == "__main__":
    test_records_do_not_show_pending_when_timestamp_exists()
    test_status_config_redacts_secrets()
    test_blank_secrets_are_preserved_on_save()
    test_webui_sidebar_loads_its_assets()
    test_map_magic_records_keep_all_and_self_for_the_same_tid()
    test_sent_record_hides_existing_record_for_the_same_tid()
    test_records_include_events_older_than_the_last_300_log_lines()
    test_map_magic_reads_only_the_dedicated_qb_target()
    test_map_magic_excludes_recent_all_map_before_sampling()
    test_expired_magic_does_not_keep_tid_reserved()
    test_completed_magic_cost_counts_spent_uc()
    test_magic_does_not_exceed_completed_24h_budget()
    test_magic_fetches_csrf_form_fields_before_submitting()
    test_magic_logs_the_qb_target_when_a_torrent_passes_qb_filters()
    test_legacy_hash_record_is_rechecked_for_a_qb_torrent()
    test_expired_history_mismatch_is_rechecked_after_five_minutes()
    test_second_history_mismatch_waits_fifteen_minutes()
    test_history_mismatch_falls_back_to_u2_hash_lookup()
    test_recovered_history_mismatch_sends_magic_in_the_same_round()
    test_map_free_magic_can_follow_existing_self_magic_only_once()
    test_existing_magic_keeps_a_short_remaining_time_for_map_magic()
