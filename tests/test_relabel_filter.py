"""Move to bundle with "apply to future": the Gmail filter for the sender."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as inbox  # noqa: E402


class _Resp:
    def __init__(self, data=None):
        self.content = b"" if data is None else b"x"
        self._data = data

    def json(self):
        if self._data is None:
            raise ValueError("no body")
        return self._data


def _gmail(monkeypatch, filters):
    """A fake Gmail that holds `filters`. An empty list answers 204 with no body."""
    calls = []

    def request(method, path, **kw):
        calls.append((method, path))
        if (method, path) == ("GET", "/settings/filters"):
            return _Resp({"filter": list(filters)} if filters else None)
        if (method, path) == ("POST", "/settings/filters"):
            f = dict(kw["json"], id="new%d" % len(filters))
            filters.append(f)
            return _Resp(f)
        if method == "DELETE":
            filters[:] = [f for f in filters if f["id"] != path.rsplit("/", 1)[1]]
            return _Resp()
        raise AssertionError((method, path))

    monkeypatch.setattr(inbox, "_request", request)
    monkeypatch.setattr(inbox, "_bundle_label_by_id", {"L_up": "Updates", "L_fin": "Finance"})
    return calls


def test_first_filter_on_an_account_with_none(monkeypatch):
    filters = []
    _gmail(monkeypatch, filters)
    assert inbox.ensure_filter("a@example.com", "L_up") is True
    assert filters == [{"criteria": {"from": "a@example.com"}, "action": {"addLabelIds": ["L_up"]}, "id": "new0"}]
    assert inbox.ensure_filter("A@Example.com", "L_up") is False and len(filters) == 1


def test_a_new_bundle_replaces_the_senders_old_bundle_filter(monkeypatch):
    filters = [
        {"id": "old", "criteria": {"from": "a@example.com"}, "action": {"addLabelIds": ["L_fin"]}},
        {"id": "other", "criteria": {"from": "b@example.com"}, "action": {"addLabelIds": ["L_fin"]}},
        {"id": "hand", "criteria": {"from": "a@example.com", "subject": "x"}, "action": {"addLabelIds": ["L_fin"]}},
        {"id": "arch", "criteria": {"from": "a@example.com"},
         "action": {"addLabelIds": ["L_fin"], "removeLabelIds": ["INBOX"]}},
        {"id": "user", "criteria": {"from": "a@example.com"}, "action": {"addLabelIds": ["Label_9"]}},
    ]
    _gmail(monkeypatch, filters)
    assert inbox.ensure_filter("a@example.com", "L_up") is True
    assert [f["id"] for f in filters] == ["other", "hand", "arch", "user", "new5"]


def test_a_filter_failure_still_reports_the_move(monkeypatch):
    monkeypatch.setattr(inbox, "ensure_bundle_label", lambda b: "L_up")
    monkeypatch.setattr(inbox, "_bundle_label_by_id", {"L_up": "Updates"})
    moved = []
    monkeypatch.setattr(inbox, "modify_thread", lambda tid, add=None, remove=None: moved.append(tid))

    def boom(sender, lid):
        raise RuntimeError("gmail said no")

    monkeypatch.setattr(inbox, "ensure_filter", boom)
    c = inbox.app.test_client()
    r = c.post("/api/relabel", json={"threadId": "t1", "bundle": "Updates", "sender": "a@example.com",
                                     "applyFuture": True}).get_json()
    assert r["ok"] and moved == ["t1"] and r["future"] is False and "gmail said no" in r["filterError"]
    monkeypatch.setattr(inbox, "ensure_filter", lambda s, lid: False)
    r = c.post("/api/relabel", json={"threadId": "t1", "bundle": "Updates", "sender": "a@example.com",
                                     "applyFuture": True}).get_json()
    assert r["future"] is True and r["filtered"] is False and "filterError" not in r
    r = c.post("/api/relabel", json={"threadId": "t1", "bundle": "Updates", "sender": "",
                                     "applyFuture": True}).get_json()
    assert r["ok"] and r["future"] is False
