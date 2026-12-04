import base64
from http.client import HTTPConnection
import importlib.util
import json
from pathlib import Path
from threading import Thread


def test_logs_require_credentials_and_mask_old_entries(monkeypatch):
    source = Path(__file__).parents[1] / "log_server.py"
    spec = importlib.util.spec_from_file_location("u2magic_log_server", source)
    logs = importlib.util.module_from_spec(spec)
    monkeypatch.delenv("U2MAGIC_WEB_USERNAME", raising=False)
    monkeypatch.delenv("U2MAGIC_WEB_PASSWORD", raising=False)
    spec.loader.exec_module(logs)
    monkeypatch.setattr(logs, "tail_lines", lambda *_: "")
    monkeypatch.setattr(logs, "docker_logs", lambda *_: (
        "scope=public&token=api-secret&maximum=30\n"
        "request token=web-secret, config token=config-secret, check result: true\n"
        "https://tracker.invalid/download?id=12&passkey=tracker-secret&http=1\n"
        '{"password":"qb-secret", "apitoken": "json-secret"}\n'
        "Authorization: Bearer header-secret\n"
        "Cookie: QBT_SID_9090=qb-session; other=cookie-secret\n"
        "验证【CA1】Cookie: 状态:200\n"
    ))

    with logs.ThreadingHTTPServer(("127.0.0.1", 0), logs.Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        client = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            client.request("GET", "/logs")
            response = client.getresponse()
            assert response.status == 401
            response.read()

            monkeypatch.setattr(logs, "AUTH_USERNAME", "admin")
            monkeypatch.setattr(logs, "AUTH_PASSWORD", "测试密码")
            credentials = base64.b64encode("admin:测试密码".encode()).decode()
            client.request("GET", "/logs", headers={"Authorization": "Basic " + credentials})
            response = client.getresponse()
            assert response.status == 200
            body = json.loads(response.read())["text"]
            assert "-secret" not in body
            assert "qb-session" not in body
            assert "验证【CA1】Cookie: 状态:200" in body
            assert "check result: true" in body
        finally:
            client.close()
            server.shutdown()
            worker.join()
