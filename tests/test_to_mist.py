"""Send to MIST: /api/to_mist asks the MIST Console for a chat about one thread."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as inbox  # noqa: E402


class _Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def _client(monkeypatch, answer):
    seen = {"posts": [], "runs": []}

    def post(url, json=None, timeout=None):
        seen["posts"].append((url, json, timeout))
        if isinstance(answer, Exception):
            raise answer
        return _Resp(answer)

    monkeypatch.setattr(inbox.requests, "post", post)
    monkeypatch.setattr(inbox.subprocess, "run", lambda argv, **kw: seen["runs"].append(argv))
    return inbox.app.test_client(), seen


def test_sends_the_thread_and_raises_the_console(monkeypatch):
    c, seen = _client(monkeypatch, {"ok": True, "sid": "s9"})
    r = c.post("/api/to_mist", json={"threadId": "19b2c3d4e5f60718", "subject": "Lease",
                                     "sender": "Office", "snippet": "Sign it", "extra": "x"})
    assert r.get_json() == {"ok": True, "sid": "s9"}
    url, body, timeout = seen["posts"][0]
    assert url.endswith("/mail/chat") and url.startswith("http://127.0.0.1:")
    assert body == {"threadId": "19b2c3d4e5f60718", "focus": True, "subject": "Lease",
                    "sender": "Office", "snippet": "Sign it"}
    assert timeout
    assert seen["runs"] == [["open", "-b", "com.exobrain.mist-console"]]


def test_console_down_or_refusal_is_an_error_and_opens_nothing(monkeypatch):
    c, seen = _client(monkeypatch, inbox.requests.ConnectionError("down"))
    r = c.post("/api/to_mist", json={"threadId": "19b2c3d4e5f60718"})
    assert r.status_code == 502 and "not reachable" in r.get_json()["error"]
    assert seen["runs"] == []
    c, seen = _client(monkeypatch, {"ok": False, "error": "The thread id is missing or not valid."})
    r = c.post("/api/to_mist", json={})
    assert r.status_code == 502 and "thread id" in r.get_json()["error"]
    assert seen["runs"] == []
