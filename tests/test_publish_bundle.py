"""Test atomic single-commit private publishing, ref-race retry and no-op on unchanged content."""

import hashlib

import publish_bundle_to_private_repo as pb


class Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def test_bundle_creates_one_commit_and_skips_unchanged():
    unchanged = b'{"a": 1}'
    changed = b'{"b": 2}'
    writes = []

    def fake_http(method, url, headers, json_body=None, allow_404=False):
        if method == "GET" and "/git/ref/heads/main" in url:
            return Resp(200, {"object": {"sha": "parent1"}})
        if method == "GET" and "/git/commits/parent1" in url:
            return Resp(200, {"tree": {"sha": "tree0"}})
        if method == "GET" and "/git/trees/tree0" in url:
            return Resp(200, {"tree": [{"path": "scan_stats.json", "type": "blob", "sha": _git_blob_sha(unchanged)}]})
        writes.append((method, url, json_body))
        if url.endswith("/git/blobs"):
            return Resp(201, {"sha": "blob_new"})
        if url.endswith("/git/trees"):
            assert json_body["base_tree"] == "tree0"
            assert json_body["tree"] == [{"path": "watchlist.json", "mode": "100644", "type": "blob", "sha": "blob_new"}]
            return Resp(201, {"sha": "tree1"})
        if url.endswith("/git/commits"):
            assert json_body["parents"] == ["parent1"]
            return Resp(201, {"sha": "commit1"})
        if method == "PATCH" and url.endswith("/git/refs/heads/main"):
            assert json_body == {"sha": "commit1", "force": False}
            return Resp(200, {})
        raise AssertionError(f"{method} {url}")

    res = pb.publish_bundle(
        {"scan_stats.json": unchanged, "watchlist.json": changed},
        "exodus611/pmcw-private",
        "tok",
        http=fake_http,
    )
    assert res == {"committed": True, "commit_sha": "commit1", "files_updated": 1, "unchanged": 1}
    assert [(m, u.split("/")[-1]) for m, u, _ in writes] == [
        ("POST", "blobs"), ("POST", "trees"), ("POST", "commits"), ("PATCH", "main")
    ]


def test_bundle_noop_when_nothing_changed():
    same = b"hello"

    def fake_http(method, url, headers, json_body=None, allow_404=False):
        assert method == "GET", "must not write when unchanged"
        if "/git/ref/" in url:
            return Resp(200, {"object": {"sha": "p1"}})
        if "/git/commits/" in url:
            return Resp(200, {"tree": {"sha": "t0"}})
        return Resp(200, {"tree": [{"path": "a.json", "type": "blob", "sha": _git_blob_sha(same)}]})

    res = pb.publish_bundle({"a.json": same}, "o/r", "tok", http=fake_http)
    assert res["committed"] is False


def test_bundle_retries_on_non_fast_forward(monkeypatch):
    monkeypatch.setattr(pb.time, "sleep", lambda _: None)
    head = {"sha": "p1"}

    def fake_http(method, url, headers, json_body=None, allow_404=False):
        if method == "GET" and "/git/ref/" in url:
            return Resp(200, {"object": {"sha": head["sha"]}})
        if method == "GET" and "/git/commits/" in url:
            return Resp(200, {"tree": {"sha": "t0"}})
        if method == "GET" and "/git/trees/t0" in url:
            return Resp(200, {"tree": []})
        if method == "POST" and url.endswith("/git/blobs"):
            return Resp(201, {"sha": "b1"})
        if method == "POST" and url.endswith("/git/trees"):
            return Resp(201, {"sha": "t1"})
        if method == "POST" and url.endswith("/git/commits"):
            assert json_body["parents"] == [head["sha"]]
            return Resp(201, {"sha": "c_" + head["sha"]})
        if method == "PATCH":
            if head["sha"] == "p1":
                head["sha"] = "p2"  # dashboard committed concurrently
                return Resp(422, {"message": "Update is not a fast forward"})
            return Resp(200, {})
        raise AssertionError(f"{method} {url}")

    res = pb.publish_bundle({"watchlist.json": b"{}"}, "o/r", "tok", http=fake_http)
    assert res["committed"] is True
    assert res["commit_sha"] == "c_p2"
