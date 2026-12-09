"""Fork: the publisher service (agent_reach/publisher)."""
import json
import os
import sys
import threading
import time

import pytest

from agent_reach import outbox
from agent_reach.publisher import core, insights, job, server, store


@pytest.fixture
def home_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "in_home", lambda acc, cmd, payload, timeout=120: calls.append((acc, cmd, payload)) or {"ok": True, "result": "done"})
    return calls


@pytest.fixture
def db(tmp_path, monkeypatch, home_calls):
    monkeypatch.setenv("PUBLISHER_DATA", str(tmp_path / "pub"))
    monkeypatch.setattr(core, "_probe", lambda proxy: {"country": "CZ", "timezone": "Europe/Prague"})
    conn = store.connect()
    yield conn
    conn.close()


def _bluesky(db):
    acc = core.create_account(db, {"network": "bluesky", "label": "V4AIR", "owner": "petr", "handle": "v4air.bsky.social"}, "petr")
    db.execute("UPDATE accounts SET status='ok' WHERE id=?", (acc["id"],))
    return acc


def test_signature_must_match_body_and_be_fresh():
    body, secret = b'{"a":1}', "s" * 40
    sig = server.sign(secret, body)
    assert server.verify(secret, sig, body)
    assert not server.verify(secret, sig, b'{"a":2}')
    assert not server.verify("t" * 40, sig, body)
    assert not server.verify(secret, server.sign(secret, body, int(time.time()) - 3600), body)
    assert not server.verify(secret, "", body)


def test_browser_accounts_need_one_fixed_proxy_and_never_expose_it(db, home_calls):
    with pytest.raises(core.Refused, match="proxy"):
        core.create_account(db, {"network": "twitter", "label": "V4AIR", "owner": "petr"}, "petr")
    acc = core.create_account(db, {"network": "twitter", "label": "V4AIR", "owner": "petr", "handle": "v4air",
                                   "proxy": "http://user:secret@1.2.3.4:8000"}, "petr")
    assert acc["id"] == "twitter-v4air" and acc["proxy"] == "http://1.2.3.4:8000" and "secret" not in json.dumps(acc)
    assert home_calls[-1] == ("twitter-v4air", "configure", {"proxy": "http://user:secret@1.2.3.4:8000",
                                                             "browser_locale": "cs-CZ", "browser_timezone": "Europe/Prague"})


def test_preview_derives_own_target_and_hash_is_stable(db):
    acc = _bluesky(db)
    body = {"account": acc["id"], "kind": "bluesky-post", "text": "Open call is live https://v4air.eu/apply",
            "media": [{"url": "https://v4air-social.v4air.workers.dev/media/a.png", "alt": "poster"}]}
    p1, p2 = core.preview(db, body), core.preview(db, body)
    assert p1["hash"] == p2["hash"] and p1["post"]["target"] == "https://bsky.app/profile/v4air.bsky.social"
    assert p1["post"]["expected_name"] == "v4air.bsky.social" and not p1["warnings"]
    assert core.preview(db, {**body, "text": body["text"] + "!"})["hash"] != p1["hash"]


@pytest.mark.parametrize("change,msg", [({"text": "x" * 301}, "at most 300"), ({"media": [{"url": "https://x/1"}] * 5}, "at most 4"),
                                        ({"media": [{"url": "http://x/1"}]}, "https"), ({"text": " "}, "no text"),
                                        ({"kind": "facebook-group-post"}, "supports")])
def test_preview_refuses_what_the_network_cannot_take(db, change, msg):
    acc = _bluesky(db)
    with pytest.raises(core.Refused, match=msg):
        core.preview(db, {"account": acc["id"], "kind": "bluesky-post", "text": "hi", **change})


def test_only_the_confirmed_content_is_queued(db):
    acc = _bluesky(db)
    body = {"account": acc["id"], "kind": "bluesky-post", "text": "Hello"}
    h = core.preview(db, body)["hash"]
    with pytest.raises(core.Refused, match="not confirmed"):
        core.enqueue(db, {**body, "text": "Hello!", "confirm": h, "author": "petr"}, "petr")
    with pytest.raises(core.Refused, match="author"):
        core.enqueue(db, {**body, "confirm": h}, "petr")
    post = core.enqueue(db, {**body, "confirm": h, "author": "petr"}, "petr")
    assert post["status"] == "queued" and post["author"] == "petr" and post["hash"] == h


def test_queue_runs_due_posts_once_and_a_failure_waits_for_its_next_try(db, monkeypatch):
    acc = _bluesky(db)
    body = {"account": acc["id"], "kind": "bluesky-post", "text": "Later"}
    h = core.preview(db, body)["hash"]
    later = core.enqueue(db, {**body, "confirm": h, "author": "petr", "at": "2099-01-01T10:00:00Z"}, "petr")
    now = core.enqueue(db, {**body, "confirm": h, "author": "petr"}, "petr")
    monkeypatch.setattr(core, "in_home", lambda *a, **k: {"ok": False, "error": "Bluesky: HTTP 401"})
    done = core.run_due(db)
    assert done["id"] == now["id"] and done["status"] == "queued" and "401" in done["result"]
    assert core.run_due(db) is None  # the failed post waits for its next try, the future one is not due
    assert core.get_post(db, later["id"])["status"] == "queued"


def test_job_publishes_bluesky_images_through_the_official_api(tmp_path, monkeypatch):
    from agent_reach.config import Config
    Config().set("bluesky_handle", "v4air.bsky.social")
    Config().set("bluesky_app_password", "test-app-password")
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG fake")
    monkeypatch.setattr(job, "_download", lambda media, folder: [{"path": str(img), "alt": "poster", "mime": "image/png"}])
    monkeypatch.setattr(outbox, "_bsky_session", lambda: {"accessJwt": "t", "handle": "v4air.bsky.social", "did": "did:plc:x"})
    calls = []

    def fake(method, path, body=None, token="", proxy="", base="", raw=None, mime=""):
        calls.append((path, body, mime))
        if path == "com.atproto.repo.uploadBlob":
            return {"blob": {"ref": "cid1", "mimeType": mime}}
        return {"uri": "at://did:plc:x/app.bsky.feed.post/abc"}
    monkeypatch.setattr(outbox, "_bsky", fake)
    post = {"account": "bluesky-v4air", "kind": "bluesky-post", "target": "https://bsky.app/profile/v4air.bsky.social",
            "expected_name": "v4air.bsky.social", "text": "Hi", "media": [{"url": "https://x/a.png", "alt": "poster"}]}
    out = job.publish({"post": post})
    assert out["ok"] and out["result"].endswith("/post/abc")
    record = calls[-1][1]["record"]
    assert calls[0][0] == "com.atproto.repo.uploadBlob" and calls[0][2] == "image/png"
    assert record["embed"]["images"] == [{"alt": "poster", "image": {"ref": "cid1", "mimeType": "image/png"}}]


def test_http_api_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLISHER_DATA", str(tmp_path / "pub"))
    secret = "k" * 40
    server.Handler.secret = secret
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def call(method, path, body=None, signed=True):
        import http.client
        raw = json.dumps(body).encode() if body is not None else b""
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        conn.request(method, path, body=raw or None,
                     headers={"X-Publisher-Actor": "petr", **({"X-Publisher-Signature": server.sign(secret, raw)} if signed else {})})
        r = conn.getresponse()
        return r.status, json.loads(r.read())
    try:
        assert call("GET", "/v1/networks", signed=False)[0] == 401
        code, nets = call("GET", "/v1/networks")
        assert code == 200 and "bluesky-post" in nets["bluesky"]["kinds"]
        code, err = call("POST", "/v1/accounts", {"network": "facebook", "label": "Petr", "owner": "petr"})
        assert code == 422 and "proxy" in err["error"]
        assert call("GET", "/healthz", signed=False) == (200, {"ok": True})
    finally:
        httpd.shutdown()


def test_accounts_that_are_not_ready_cannot_queue(db):
    acc = core.create_account(db, {"network": "bluesky", "label": "New", "owner": "petr", "handle": "n.bsky.social"}, "petr")
    body = {"account": acc["id"], "kind": "bluesky-post", "text": "Hi"}
    with pytest.raises(core.Refused, match="not ready"):
        core.enqueue(db, {**body, "confirm": core.preview(db, body)["hash"], "author": "petr"}, "petr")



# ── Facebook Page and Instagram through the browser; the team's proxy list ──

def test_browser_accounts_take_a_free_address_from_the_proxy_list(db, tmp_path, monkeypatch):
    pool = tmp_path / "proxies.txt"
    pool.write_text("1.1.1.1:5000:u1:p1\n2.2.2.2:5001:u2:p2\n")
    monkeypatch.setenv("PUBLISHER_PROXIES", str(pool))
    a = core.create_account(db, {"network": "instagram", "label": "V4AIR", "owner": "V4AIR", "handle": "v4air.eu"}, "petr")
    b = core.create_account(db, {"network": "facebookpage", "label": "V4AIR AI Meetup", "owner": "V4AIR", "handle": "v4air"}, "petr")
    assert (a["proxy"], b["proxy"]) == ("http://1.1.1.1:5000", "http://2.2.2.2:5001")
    with pytest.raises(core.Refused, match="no free working address"):
        core.create_account(db, {"network": "twitter", "label": "V4AIR", "owner": "V4AIR"}, "petr")


def test_page_and_instagram_rules(db):
    for net, label, handle in [("facebookpage", "V4AIR AI Meetup", "v4air"), ("instagram", "V4AIR", "v4air.eu")]:
        acc = core.create_account(db, {"network": net, "label": label, "owner": "V4AIR", "handle": handle,
                                       "proxy": f"http://u:p@{net}.example:8000"}, "petr")
        db.execute("UPDATE accounts SET status='ok' WHERE id=?", (acc["id"],))
    page = core.preview(db, {"account": "facebookpage-v4air-ai-meetup", "kind": "facebook-page-post", "text": "Hi"})["post"]
    assert page["target"] == "https://www.facebook.com/v4air" and page["expected_name"] == "V4AIR AI Meetup"
    ig = {"account": "instagram-v4air", "text": "Hi", "media": [{"url": "https://app/media/photos/a.jpg"}]}
    with pytest.raises(core.Refused, match="MP4"):
        core.preview(db, {**ig, "kind": "instagram-reel"})
    with pytest.raises(core.Refused, match="at least 1"):
        core.preview(db, {**ig, "kind": "instagram-post", "media": []})
    with pytest.raises(core.Refused, match="4:5"):
        core.preview(db, {**ig, "kind": "instagram-post", "media": [{"url": "https://app/a.jpg", "width": 1080, "height": 1920}]})


def test_instagram_refuses_another_logged_in_account(monkeypatch):
    class FakeTab:
        def __init__(self, url, site): pass
        def wait(self, expression, seconds=25): return True
        def js(self, expression): return False if "cookie" in expression else "/someone.else/"
        def click(self, expression): raise AssertionError("must not click anything")
        def close(self): pass
    monkeypatch.setattr(outbox, "Tab", FakeTab)
    d = {"kind": "instagram-post", "expected_name": "v4_air", "text": "Hi", "media": [{"path": "/tmp/a.jpg"}]}
    with pytest.raises(SystemExit, match="not logged in to Instagram as @v4_air"):
        outbox.instagram(d, True)


def test_proxies_that_fail_or_exit_abroad_are_skipped(db, tmp_path, monkeypatch):
    pool = tmp_path / "proxies.txt"
    pool.write_text("1.1.1.1:5000:u1:p1\r\n2.2.2.2:5001:u2:p2\r\n3.3.3.3:5002:u3:p3\r\n")  # Webshare sends CRLF

    def probe(proxy):
        if "1.1.1.1" in proxy:
            raise OSError("Tunnel connection failed: 402")
        return {"country": "US" if "2.2.2.2" in proxy else "CZ", "timezone": "Europe/Prague"}
    monkeypatch.setattr(core, "_probe", probe)
    monkeypatch.setenv("PUBLISHER_PROXIES", str(pool))
    monkeypatch.setenv("PUBLISHER_PROXY_COUNTRIES", "CZ,SK")
    acc = core.create_account(db, {"network": "instagram", "label": "V4AIR", "owner": "V4AIR", "handle": "v4air.eu"}, "petr")
    assert acc["proxy"] == "http://3.3.3.3:5002"
    with pytest.raises(core.Refused, match="exits in US"):
        core.create_account(db, {"network": "twitter", "label": "X", "owner": "V4AIR", "proxy": "http://u:p@2.2.2.2:5001"}, "petr")


def test_group_list_comes_from_opencli_and_keeps_only_group_links(monkeypatch):
    from agent_reach.backends import opencli
    monkeypatch.setattr(opencli, "opencli_call", lambda site, args, timeout: [
        {"index": 1, "name": "AI Prague", "url": "https://www.facebook.com/groups/aiprague/"},
        {"index": 2, "name": "Ad", "url": "https://www.facebook.com/ads/"}])
    assert job.groups({}) == {"ok": True, "result": [{"name": "AI Prague", "url": "https://www.facebook.com/groups/aiprague/"}]}


def test_only_facebook_accounts_have_groups(db):
    acc = _bluesky(db)
    with pytest.raises(core.Refused, match="only Facebook"):
        core.groups(db, acc["id"], "petr")


def test_a_crash_or_timeout_during_publish_is_unknown_not_failed(db, monkeypatch):
    acc = _bluesky(db)
    p = core.preview(db, {"account": acc["id"], "kind": "bluesky-post", "text": "Hi"})
    core.enqueue(db, {"account": acc["id"], "kind": "bluesky-post", "text": "Hi", "confirm": p["hash"], "author": "petr"}, "petr")
    monkeypatch.setattr(core, "in_home", lambda *a, **k: {"ok": False, "error": "UNKNOWN: the publish step did not finish in 1800 s"})
    assert core.run_due(db)["status"] == "unknown"


def test_browser_accounts_take_turns_and_the_view_stays_on_its_site(db, monkeypatch):
    monkeypatch.setattr(core, "_run_job", lambda acc, cmd, payload, timeout: {"ok": True, "result": "T1"} if cmd == "open" else {"ok": True})
    sent = []

    class Live:  # the kept connection of the view: commands go to the page it was opened for
        def __init__(self, target): self.target = target
        def send(self, method, params=None): sent.append((method, self.target))
    monkeypatch.setattr(core, "_live", lambda target: Live(target))
    monkeypatch.setattr(core, "_stop_stream", lambda: None)

    class Now:  # Done finishes in a background thread; run it at once here
        def __init__(self, target, daemon=None): self.target = target
        def start(self): self.target()
    monkeypatch.setattr(core.threading, "Thread", Now)
    a = core.create_account(db, {"network": "twitter", "label": "A", "owner": "V4AIR", "handle": "a", "proxy": "http://u:p@h:1"}, "petr")
    b = core.create_account(db, {"network": "twitter", "label": "B", "owner": "V4AIR", "handle": "b", "proxy": "http://u:p@h:2"}, "petr")
    core._release(a["id"]), core._release(b["id"])
    core.view_start(db, a["id"], "petr")
    with pytest.raises(core.Refused, match="busy with twitter-a"):
        core._claim(b["id"], 60, wait=0)
    core.view_input(db, a["id"], {"type": "click", "x": 10, "y": 20})
    assert sent and all(t == "T1" for _, t in sent)
    with pytest.raises(core.Refused, match="only opens x.com"):
        core.view_input(db, a["id"], {"type": "goto", "url": "https://evil.example/login"})
    with pytest.raises(core.Refused, match="not open"):
        core.view_input(db, b["id"], {"type": "text", "text": "secret"})
    monkeypatch.setattr(core, "check_account", lambda db_, acc, actor: {"ok": True})
    core.view_stop(db, a["id"], "petr")
    core._claim(b["id"], 60, wait=0)  # free again
    core._release(b["id"])
    assert "secret" not in json.dumps(store.rows(db.execute("SELECT * FROM log")))


def test_data_centre_exits_are_refused_and_accounts_can_be_removed(db, monkeypatch):
    monkeypatch.setattr(core, "_probe", lambda p: {"country": "DE", "timezone": "Europe/Berlin", "org": "AS212238 Datacamp Limited"})
    with pytest.raises(core.Refused, match="data centre"):
        core.create_account(db, {"network": "twitter", "label": "DC", "owner": "V4AIR", "proxy": "http://u:p@h:1"}, "petr")
    monkeypatch.setattr(core, "_probe", lambda p: {"country": "CZ", "timezone": "Europe/Prague", "org": "AS5610 O2 Czech Republic"})
    acc = core.create_account(db, {"network": "twitter", "label": "Home", "owner": "V4AIR", "proxy": "http://u:p@h:1"}, "petr")
    assert core.delete_account(db, acc["id"], "petr") == {"ok": True}
    assert not db.execute("SELECT 1 FROM accounts WHERE id=?", (acc["id"],)).fetchone()


def test_the_clusters_own_network_is_never_a_household(db, monkeypatch):
    monkeypatch.setattr(core, "_probe", lambda p: {"country": "CZ", "timezone": "Europe/Prague", "org": "AS2852 CESNET z.s.p.o."})
    with pytest.raises(core.Refused, match="data centre"):
        core.create_account(db, {"network": "twitter", "label": "Leak", "owner": "V4AIR", "proxy": "http://127.0.0.1:1055"}, "petr")


def test_an_account_brought_over_from_a_mac_presents_as_a_mac(db, home_calls):
    core.create_account(db, {"network": "linkedin", "label": "Petr Chlup", "owner": "Petr", "handle": "petr", "proxy": "http://127.0.0.1:1055",
                             "browser_platform": "macos"}, "petr")
    assert home_calls[-1][2]["browser_platform"] == "macos"
    with pytest.raises(core.Refused, match="macos or windows"):
        core.create_account(db, {"network": "twitter", "label": "X", "owner": "Petr", "proxy": "http://127.0.0.1:1055", "browser_platform": "linux"}, "petr")


def test_facebook_profile_post_needs_no_handle(tmp_path, monkeypatch):
    """facebook-post goes to facebook.com/me and checks the account's name (label), so an empty handle is fine."""
    from agent_reach.publisher import core
    acc = {"id": "facebook-petr", "network": "facebook", "label": "Petr Chlup", "handle": "", "route": "browser", "status": "ok"}
    monkeypatch.setattr(core, "account", lambda db, i: acc)
    post = core.normalize(None, {"account": "facebook-petr", "kind": "facebook-post", "text": "Hello"})
    assert (post["target"], post["expected_name"]) == ("https://www.facebook.com/me", "Petr Chlup")


def test_resolve_unknown_post(tmp_path, monkeypatch):
    import sqlite3
    from agent_reach.publisher import core, insights, store
    monkeypatch.setattr(store, "log", lambda *a, **k: None)
    monkeypatch.setattr(insights, "mark_sent", lambda *a, **k: None)
    db = sqlite3.connect(":memory:"); db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE posts (id INTEGER PRIMARY KEY, account, payload, hash, author, due, status, result, created, finished, meta, url)")
    db.execute("INSERT INTO posts (id, account, payload, status, url) VALUES (6, 'twitter-x', '{}', 'unknown', '')")
    import pytest
    with pytest.raises(core.Refused):
        core.resolve(db, 6, {"outcome": "maybe"}, "Petr")
    out = core.resolve(db, 6, {"outcome": "sent", "url": "https://x.com/a/status/1"}, "Petr")
    assert out["status"] == "sent" and out["url"] == "https://x.com/a/status/1" and "checked by Petr" in out["result"]
    with pytest.raises(core.Refused):  # only once, only from unknown
        core.resolve(db, 6, {"outcome": "failed"}, "Petr")


def test_every_answer_says_the_connection_closes():
    """A client that pools connections must not reuse one this server has closed (the socials app got HTTP 500)."""
    import http.client
    import threading
    from http.server import ThreadingHTTPServer
    from agent_reach.publisher import server
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.request("GET", "/healthz")
        r = c.getresponse()
        r.read()
        assert r.status == 200 and r.getheader("Connection") == "close"
    finally:
        srv.shutdown()


def test_bluesky_email_signs_in_but_the_handle_comes_from_bluesky(db, monkeypatch):
    monkeypatch.setattr(core, "in_home", lambda acc, cmd, payload, timeout=120: {"ok": True, "result": "logged in as @v4air.bsky.social", "handle": "v4air.bsky.social"} if cmd == "check" else {"ok": True})
    acc = core.create_account(db, {"network": "bluesky", "label": "V4AIR", "owner": "V4AIR", "handle": "v4air.bsky.social"}, "petr")
    core.set_credentials(db, acc["id"], {"bluesky_handle": "info@v4air.eu", "bluesky_app_password": "x"}, "petr")
    assert core.account(db, acc["id"])["handle"] == "v4air.bsky.social"  # an e-mail never becomes the handle
    db.execute("UPDATE accounts SET handle='info@v4air.eu' WHERE id=?", (acc["id"],))  # as saved before this fix
    core.check_account(db, acc["id"], "petr")
    assert core.account(db, acc["id"])["handle"] == "v4air.bsky.social"


def test_a_connection_request_may_go_without_a_note_and_only_a_listed_invitation_counts_as_sent(db):
    from agent_reach import outbox
    acc = core.create_account(db, {"network": "linkedin", "label": "Ada L", "owner": "Ada", "proxy": "http://u:p@1.2.3.4:1"}, "t")
    body = {"account": acc["id"], "kind": "linkedin-connect", "target": "https://www.linkedin.com/in/bob/", "expected_name": "Bob B", "text": ""}
    assert core.preview(db, body)["post"]["text"] == ""
    with pytest.raises(core.Refused):
        core.preview(db, {**body, "kind": "linkedin-message", "target": "https://www.linkedin.com/messaging/thread/1/"})
    assert outbox.connect_result([{"status": "sent_verified", "recipient": "Bob B"}]).startswith("sent: ")
    with pytest.raises(SystemExit, match="not sent: already_connected"):
        outbox.connect_result([{"status": "not_connectable", "reason": "already_connected"}])
    with pytest.raises(SystemExit, match="^UNKNOWN"):
        outbox.connect_result([{"status": "send_unverified", "recipient": "Bob B"}])
    assert outbox.connect_result({"ok": True, "data": [{"status": "sent_verified", "recipient": "Bob B"}]}).startswith("sent: ")   # OpenCLI 2.0's wrapper
    with pytest.raises(SystemExit, match="not sent: connection_pending"):
        outbox.connect_result({"ok": True, "data": [{"status": "not_connectable", "reason": "connection_pending"}]})
    for odd in ({}, [], {"ok": True, "data": []}, [{"status": "something_new"}]):      # an answer nobody can read is never 'not sent'
        with pytest.raises(SystemExit, match="^UNKNOWN"):
            outbox.connect_result(odd)


def test_people_search_runs_only_on_a_ready_linkedin_profile_account(db, monkeypatch):
    acc = core.create_account(db, {"network": "linkedin", "label": "Ada L", "owner": "Ada", "proxy": "http://u:p@1.2.3.4:1"}, "t")
    with pytest.raises(core.Refused, match="not ready"):
        core.linkedin_read(db, acc["id"], "people", {"query": "Bob"}, "t")
    db.execute("UPDATE accounts SET status='ok' WHERE id=?", (acc["id"],))
    seen = {}
    monkeypatch.setattr(core, "in_home", lambda a, c, p, timeout=0: seen.update(c=c, p=p) or {"ok": True, "result": [{"name": "Bob B"}]})
    assert core.linkedin_read(db, acc["id"], "people", {"query": "Bob B Uni", "limit": 500}, "t") == [{"name": "Bob B"}]
    assert seen == {"c": "people", "p": {"query": "Bob B Uni", "limit": 100, "clicks": []}}


def test_connect_takes_the_name_the_profile_shows_when_it_is_the_same_person(monkeypatch):
    from agent_reach import outbox
    from agent_reach.backends import opencli
    from agent_reach.runtime.result import ReachError
    assert outbox.same_person("Patricia Schmidtová", "Patricia Schmidtova, Ph.D.") and outbox.same_person("Jan Novák", "Ing. Jan Karel Novák")
    assert not outbox.same_person("Jan Novák", "Jana Nováková") and not outbox.same_person("Jan Novák", "Jan") and not outbox.same_person("Novák", "Jan Novák")
    calls = []

    def fake(site, args, timeout=0):
        calls.append(args)
        if args[3] == "Jan Novák":
            raise ReachError("UPSTREAM_BROKEN", "LinkedIn connect blocked: profile_name_mismatch", "Expected Jan Novák; actual " + shown + " at https://www.linkedin.com/in/jn/\nButtons: Connect")
        return [{"status": "sent_verified", "recipient": args[3]}]
    monkeypatch.setattr(opencli, "opencli_call", fake)
    d = {"kind": "linkedin-connect", "target": "https://www.linkedin.com/in/jn/", "expected_name": "Jan Novák", "text": ""}
    shown = "Ing. Jan Novak"
    assert outbox.connect(d, True).startswith("sent: ") and calls[1][3] == "Ing. Jan Novak" and "--note" not in calls[1]
    shown = "Petr Svoboda"
    with pytest.raises(SystemExit, match="not sent: profile_name_mismatch .*Petr Svoboda"):
        outbox.connect(d, True)


def test_no_connect_button_on_a_profile_among_the_sent_invitations_is_pending(monkeypatch):
    from agent_reach import outbox
    from agent_reach.backends import opencli
    sent = [{"name": "Jan Novák", "profile_url": "https://www.linkedin.com/in/jn/"}]

    def fake(site, args, timeout=0):
        if args[0] == "sent-invitations":
            return {"ok": True, "data": sent}
        return {"ok": True, "data": [{"status": "not_connectable", "reason": "connect_button_not_found"}]}
    monkeypatch.setattr(opencli, "opencli_call", fake)
    d = {"kind": "linkedin-connect", "target": "https://www.linkedin.com/in/jn", "expected_name": "Jan Novak", "text": ""}
    with pytest.raises(SystemExit, match="not sent: connection_pending"):
        outbox.connect(d, True)
    sent = [{"name": "Eva Malá", "profile_url": "https://www.linkedin.com/in/em/"}]
    with pytest.raises(SystemExit, match="not sent: connect_button_not_found"):
        outbox.connect(d, True)


def test_video_and_document_rules(db):
    for net, label, handle in [("linkedin", "Petr Chlup", "petr"), ("facebook", "Petr Chlup", ""), ("twitter", "V4AIR", "v4air")]:
        acc = core.create_account(db, {"network": net, "label": label, "owner": "petr", "handle": handle,
                                       "proxy": f"http://u:p@{net}.example:8000"}, "petr")
        db.execute("UPDATE accounts SET status='ok' WHERE id=?", (acc["id"],))
    bsky = _bluesky(db)
    mp4, png, pdf = ({"url": f"https://app/media/x.{e}"} for e in ("mp4", "png", "pdf"))
    li = {"account": "linkedin-petr-chlup", "kind": "linkedin-post", "text": "Pick your angle\nmore"}
    # a video goes alone on Bluesky, X and LinkedIn; Facebook mixes photos and videos
    assert core.preview(db, {"account": bsky["id"], "kind": "bluesky-post", "text": "hi", "media": [mp4]})["post"]["media"]
    assert core.preview(db, {"account": "twitter-v4air", "kind": "twitter-post", "text": "hi", "media": [mp4]})
    assert core.preview(db, {"account": "facebook-petr-chlup", "kind": "facebook-post", "text": "hi", "media": [mp4, png]})
    with pytest.raises(core.Refused, match="goes alone"):
        core.preview(db, {**li, "media": [mp4, png]})
    with pytest.raises(core.Refused, match="images only"):
        core.preview(db, {"account": bsky["id"], "kind": "bluesky-reply", "text": "hi", "target": "https://bsky.app/profile/a/post/1",
                          "expected_name": "a", "media": [mp4]})
    # a PDF is a LinkedIn document: alone, with a title (the first line of the text when none is given)
    doc = core.preview(db, {**li, "media": [pdf]})["post"]
    assert doc["options"]["document_title"] == "Pick your angle"
    assert core.preview(db, {**li, "media": [pdf], "options": {"document_title": "Angles"}})["post"]["options"]["document_title"] == "Angles"
    with pytest.raises(core.Refused, match="no PDF"):
        core.preview(db, {"account": "facebook-petr-chlup", "kind": "facebook-post", "text": "hi", "media": [pdf]})
    with pytest.raises(core.Refused, match="goes alone"):
        core.preview(db, {**li, "media": [pdf, png]})
    # a first comment is offered on every network's own post, within the network's comment length
    assert core.preview(db, {**li, "options": {"first_comment": "Apply at v4air.eu"}})["post"]["options"] == {"first_comment": "Apply at v4air.eu"}
    with pytest.raises(core.Refused, match="first comment is longer than 1250"):
        core.preview(db, {**li, "options": {"first_comment": "x" * 1300}})


def test_rehearsal_runs_the_post_without_sending_and_reports(db, home_calls):
    acc = _bluesky(db)
    r = core.rehearse(db, {"account": acc["id"], "kind": "bluesky-post", "text": "hi"}, "petr")
    for _ in range(50):
        if core.rehearsal_status(r["id"])["state"] == "done":
            break
        time.sleep(0.05)
    done = core.rehearsal_status(r["id"])
    assert done["ok"] and done["result"] == "done"
    assert home_calls[-1][1] == "rehearse" and home_calls[-1][2]["post"]["text"] == "hi"
    assert not db.execute("SELECT COUNT(*) FROM posts").fetchone()[0]  # nothing was queued
    with pytest.raises(core.Refused, match="no such rehearsal"):
        core.rehearsal_status("nope")


def test_mp4_size_reads_the_picture_track(tmp_path):
    import struct
    from agent_reach import outbox
    def tkhd(w, h):
        body = b"tkhd" + bytes(76) + struct.pack(">II", w << 16, h << 16)
        return struct.pack(">I", len(body) + 4) + body
    f = tmp_path / "a.mp4"
    f.write_bytes(b"\x00\x00\x00\x18ftypmp42" + bytes(12) + tkhd(0, 0) + tkhd(1080, 1920))
    assert outbox.mp4_size(f) == (1080, 1920)


def test_x_counts_a_link_as_23_characters():
    from agent_reach import outbox
    link = "https://v4air.eu/apply/?utm_source=x&utm_medium=social&utm_campaign=v4air-2027-call&utm_content=car-is-this-for-me"
    text = "a" * 250 + " " + link
    assert len(text) > 280 and outbox.weight(text, "twitter-post") == 274
    assert outbox.weight(text, "bluesky-post") == len(text)  # Bluesky counts the link as written
    outbox.validate({"kind": "twitter-post", "text": text, "expected_name": "v4air", "target": "https://x.com/v4air"})
    with pytest.raises(SystemExit, match="too long"):
        outbox.validate({"kind": "twitter-post", "text": "a" * 260 + " " + link, "expected_name": "v4air", "target": "https://x.com/v4air"})


def test_instagram_cover_goes_with_a_video_only(db):
    acc = core.create_account(db, {"network": "instagram", "label": "V4AIR", "owner": "V4AIR", "handle": "v4air.eu", "proxy": "http://u:p@ig.example:8000"}, "petr")
    db.execute("UPDATE accounts SET status='ok' WHERE id=?", (acc["id"],))
    reel = {"account": acc["id"], "kind": "instagram-reel", "text": "Hi", "media": [{"url": "https://app/media/videos/a.mp4"}]}
    assert core.preview(db, {**reel, "options": {"cover": "https://app/media/photos/c.jpg"}})["post"]["options"] == {"cover": "https://app/media/photos/c.jpg"}
    with pytest.raises(core.Refused, match="JPEG or PNG"):
        core.preview(db, {**reel, "options": {"cover": "https://app/media/videos/c.mp4"}})
    with pytest.raises(core.Refused, match="goes with a video"):
        core.preview(db, {"account": acc["id"], "kind": "instagram-post", "text": "Hi", "media": [{"url": "https://app/a.jpg"}],
                          "options": {"cover": "https://app/c.jpg"}})


def test_a_post_that_could_not_go_out_is_tried_again_that_day_only(db, monkeypatch):
    acc = _bluesky(db)
    body = {"account": acc["id"], "kind": "bluesky-post", "text": "Hi"}
    h = core.preview(db, body)["hash"]
    now = [1_800_000_000.0]  # a fixed clock
    monkeypatch.setattr(core.time, "time", lambda: now[0])
    day_end = core.end_of_day(now[0])
    calls = []
    def job(acc, cmd, payload, timeout=120, wait=1200):
        calls.append(wait)
        return answers.pop(0)
    monkeypatch.setattr(core, "in_home", job)
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
    # hours late (publisher was down) but the same day: still sent
    answers = [{"ok": True, "result": "posted"}]
    assert day_end - now[0] > 14 * 3600  # the clock stands at 09:00 in Prague
    core.enqueue(db, {**body, "confirm": h, "author": "petr", "at": iso(now[0] - 3 * 3600)}, "petr")
    assert core.run_due(db)["status"] == "sent"
    # a failed attempt is queued again 10, 20, 30, then every 60 minutes
    answers = [{"ok": False, "error": "no Create button on Instagram; nothing was posted"}] * 3 + [{"ok": True, "result": "posted"}]
    p = core.enqueue(db, {**body, "confirm": h, "author": "petr", "at": iso(now[0])}, "petr")
    for gap in (10, 20, 30):
        r = core.run_due(db)
        assert r["status"] == "queued" and r["due"] == now[0] + gap * 60 and "next try" in r["result"]
        assert core.run_due(db) is None  # not before its next try
        now[0] = r["due"]
    assert core.run_due(db)["status"] == "sent"
    # an unknown outcome is never repeated
    answers = [{"ok": False, "error": "UNKNOWN: X's composer did not close after Post"}]
    core.enqueue(db, {**body, "confirm": h, "author": "petr", "at": iso(now[0])}, "petr")
    assert core.run_due(db)["status"] == "unknown"
    # a busy browser counts as a failed attempt, and no post is left running
    def busy(*a, **k):
        raise core.Refused("the browser is busy with x")
    monkeypatch.setattr(core, "in_home", busy)
    core.enqueue(db, {**body, "confirm": h, "author": "petr", "at": iso(now[0])}, "petr")
    assert core.run_due(db)["status"] == "queued"
    assert not db.execute("SELECT COUNT(*) FROM posts WHERE status='running'").fetchone()[0]
    # an offline tunnel (nothing opened) is tried again every few minutes, whatever the attempt count
    db.execute("DELETE FROM posts WHERE status='queued'")
    monkeypatch.setattr(core, "in_home", job)
    answers = [{"ok": False, "error": "Petr's tunnel is not ready (exit-offline)", "route": True}] * 6
    t = core.enqueue(db, {**body, "confirm": h, "author": "petr", "at": iso(now[0])}, "petr")
    for _ in range(6):
        r = core.run_due(db)
        assert r["id"] == t["id"] and r["status"] == "queued" and r["due"] == now[0] + core.ROUTE_RETRY_MINUTES * 60
        now[0] = r["due"]
    db.execute("DELETE FROM posts WHERE id=?", (t["id"],))
    monkeypatch.setattr(core, "in_home", busy)
    core.enqueue(db, {**body, "confirm": h, "author": "petr", "at": iso(now[0])}, "petr")
    assert core.run_due(db)["status"] == "queued"
    # when the day is over it gives up, and never tries on the next day
    now[0] = core.end_of_day(now[0]) + 60
    r = core.run_due(db)
    assert r["status"] == "failed" and "day ended" in r["result"]
    # a failed post can be scheduled again for another day; its attempts start over
    with pytest.raises(core.Refused, match="past"):
        core.reschedule(db, r["id"], {"at": iso(now[0] - 3600)}, "petr")
    again = core.reschedule(db, r["id"], {"at": iso(now[0] + 86400)}, "petr")
    assert again["status"] == "queued" and again["due"] == int(now[0] + 86400) and "tries" not in json.loads(again["meta"])
    with pytest.raises(core.Refused, match="only a failed"):
        core.reschedule(db, r["id"], {"at": iso(now[0] + 86400)}, "petr")
    db.execute("DELETE FROM posts WHERE status='queued'")
    assert core.run_due(db) is None


def test_business_suite_accounts_borrow_a_facebook_login(db, monkeypatch, home_calls):
    fb = core.create_account(db, {"network": "facebook", "label": "Petr Chlup", "owner": "Petr", "proxy": "http://u:p@fb.example:8000"}, "petr")
    ig = core.create_account(db, {"network": "instagram", "label": "V4AIR Instagram", "owner": "V4AIR", "handle": "@v4_air",
                                  "via": "business-suite", "home": fb["id"]}, "petr")
    assert ig["handle"] == "v4_air" and ig["via"] == "business-suite" and ig["home"] == fb["id"] and ig["proxy"] == fb["proxy"]
    assert core.home_of(db, ig["id"]) == fb["id"] and core.home_of(db, fb["id"]) == fb["id"]
    with pytest.raises(core.Refused, match="Facebook login"):
        core.create_account(db, {"network": "facebookpage", "label": "X", "owner": "V4AIR", "via": "business-suite", "home": ig["id"]}, "petr")
    with pytest.raises(core.Refused, match="only instagram"):
        core.create_account(db, {"network": "twitter", "label": "X", "owner": "V4AIR", "via": "business-suite", "home": fb["id"]}, "petr")
    db.execute("UPDATE accounts SET status='ok' WHERE id=?", (ig["id"],))
    reel = {"account": ig["id"], "kind": "instagram-reel", "text": "Hi", "media": [{"url": "https://app/media/videos/a.mp4"}]}
    assert core.preview(db, {**reel, "options": {"cover": "https://app/media/photos/c.jpg"}})["post"]["expected_name"] == "v4_air"
    with pytest.raises(core.Refused, match="first comment"):
        core.preview(db, {**reel, "options": {"first_comment": "Apply"}})
    with pytest.raises(core.Refused, match="reel only"):
        core.preview(db, {"account": ig["id"], "kind": "instagram-post", "text": "Hi", "media": [{"url": "https://app/a.mp4"}],
                          "options": {"cover": "https://app/c.jpg"}})
    with pytest.raises(core.Refused, match="not read yet"):
        insights.collect_account(db, ig["id"])
    from agent_reach.publisher import proxies
    with pytest.raises(core.Refused, match="goes out the way its login"):
        proxies.assign(db, ig["id"], "anything", "petr")
    # removing it never deletes the Facebook login's browser home
    core.home(fb["id"]).mkdir(parents=True)
    core.delete_account(db, ig["id"], "petr")
    assert core.home(fb["id"]).exists()


def test_video_covers_by_network(db, home_calls):
    fb = core.create_account(db, {"network": "facebook", "label": "Petr Chlup", "owner": "Petr", "proxy": "http://u:p@fb.example:8000"}, "petr")
    page = core.create_account(db, {"network": "facebookpage", "label": "V4 AI Researchers Meetup", "owner": "V4AIR", "handle": "V4AIRmeetup",
                                    "via": "business-suite", "home": fb["id"]}, "petr")
    li = core.create_account(db, {"network": "linkedin", "label": "Petr Chlup", "owner": "Petr", "handle": "petr", "proxy": "http://u:p@li.example:8000"}, "petr")
    bsky = _bluesky(db)
    for a in (page, li):
        db.execute("UPDATE accounts SET status='ok' WHERE id=?", (a["id"],))
    mp4, png = {"url": "https://app/media/videos/a.mp4"}, {"url": "https://app/media/photos/b.png"}
    cover = {"cover": "https://app/media/photos/c.jpg"}
    assert core.preview(db, {"account": page["id"], "kind": "facebook-page-post", "text": "Hi", "media": [mp4], "options": cover})["post"]["options"] == cover
    assert core.preview(db, {"account": li["id"], "kind": "linkedin-post", "text": "Hi", "media": [mp4], "options": cover})["post"]["options"] == cover
    with pytest.raises(core.Refused, match="single video"):
        core.preview(db, {"account": page["id"], "kind": "facebook-page-post", "text": "Hi", "media": [mp4, png], "options": cover})
    with pytest.raises(core.Refused, match="takes no cover"):
        core.preview(db, {"account": bsky["id"], "kind": "bluesky-post", "text": "Hi", "media": [mp4], "options": cover})
    with pytest.raises(core.Refused, match="goes with a video"):
        core.preview(db, {"account": li["id"], "kind": "linkedin-post", "text": "Hi", "media": [png], "options": cover})


def test_a_page_can_use_the_login_of_the_person_who_manages_it(db, home_calls):
    li = core.create_account(db, {"network": "linkedin", "label": "Petr Chlup", "owner": "Petr", "proxy": "http://u:p@li.example:8000"}, "petr")
    page = core.create_account(db, {"network": "linkedinpage", "label": "V4 AI Researchers Meetup", "owner": "V4AIR", "handle": "v4air", "home": li["id"]}, "petr")
    assert page["home"] == li["id"] and page["proxy"] == li["proxy"] and not page["via"] and core.home_of(db, page["id"]) == li["id"]
    with pytest.raises(core.Refused, match="can use the login of a linkedin"):
        core.create_account(db, {"network": "linkedinpage", "label": "X", "owner": "V4AIR", "home": page["id"]}, "petr")
    from agent_reach.publisher import proxies
    with pytest.raises(core.Refused, match="goes out the way its login"):
        proxies.assign(db, page["id"], "anything", "petr")


def test_instagram_collaborators(db, home_calls):
    acc = core.create_account(db, {"network": "instagram", "label": "V4AIR", "owner": "V4AIR", "handle": "v4_air", "proxy": "http://u:p@ig.example:8000"}, "petr")
    db.execute("UPDATE accounts SET status='ok' WHERE id=?", (acc["id"],))
    reel = {"account": acc["id"], "kind": "instagram-reel", "text": "Hi", "media": [{"url": "https://app/media/videos/a.mp4"}]}
    got = core.preview(db, {**reel, "options": {"collaborators": "@cuni.cz, prg.ai"}})["post"]["options"]
    assert got == {"collaborators": "cuni.cz,prg.ai"}
    with pytest.raises(core.Refused, match="up to 5"):
        core.preview(db, {**reel, "options": {"collaborators": "a b c d e f"}})
    with pytest.raises(core.Refused, match="up to 5"):
        core.preview(db, {**reel, "options": {"collaborators": "not a/handle"}})

    # changed later on the scheduled post, with the same checks
    post = core.enqueue(db, {**reel, "confirm": core.preview(db, reel)["hash"], "author": "petr", "at": "2099-01-01T10:00:00+01:00"}, "petr")
    assert core.set_collaborators(db, post["id"], {"collaborators": "@prg.ai"}, "petr")["payload"]["options"] == {"collaborators": "prg.ai"}
    assert core.set_collaborators(db, post["id"], {"collaborators": ""}, "petr")["payload"]["options"] == {}
    with pytest.raises(core.Refused, match="up to 5"):
        core.set_collaborators(db, post["id"], {"collaborators": "a/b"}, "petr")
    core.cancel(db, post["id"], "petr")
    with pytest.raises(core.Refused, match="not gone out"):
        core.set_collaborators(db, post["id"], {"collaborators": "prg.ai"}, "petr")


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc (Linux)")
def test_leftover_account_browser_is_ended(db):
    import subprocess as sp
    left = sp.Popen([sys.executable, "-c", "import time; time.sleep(60)", f"--user-data-dir={store.data_dir() / 'accounts'}/x/profile"])
    other = sp.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    core._end_leftovers()
    assert left.wait(15) is not None and other.poll() is None
    other.kill()


def test_follow_needs_the_owners_permission_and_is_paced(db):
    from agent_reach.publisher import actions
    import datetime as dt
    acc = _bluesky(db)
    follow = {"account": acc["id"], "kind": "bluesky-follow", "target": "@uni.bsky.social"}
    with pytest.raises(core.Refused, match="its owner switches it on"):
        core.preview(db, follow)
    actions.set_allow(db, acc["id"], {"follow": "ask"}, "petr")
    prev = core.preview(db, follow)
    assert prev["post"]["target"] == "https://bsky.app/profile/uni.bsky.social" and prev["post"]["expected_name"] == "uni.bsky.social"
    p = core.enqueue(db, {**follow, "confirm": prev["hash"], "author": "Claude", "at": "2020-01-01T00:00:00+00:00"}, "claude")
    assert p["status"] == "proposed"  # 'ask': waits for a person
    with pytest.raises(core.Refused, match="already followed or on the way"):
        core.enqueue(db, {**follow, "confirm": prev["hash"], "author": "Claude"}, "claude")
    assert core.run_due(db, now=time.time() + 10 * 86400) is None  # a proposal never runs
    p = actions.approve(db, p["id"], "petr")
    local = dt.datetime.fromtimestamp(p["due"], actions.TZ)
    assert p["status"] == "queued" and p["due"] > time.time() and actions.FOLLOW_HOURS[0] <= local.hour < actions.FOLLOW_HOURS[1]
    actions.set_allow(db, acc["id"], {"follow": "on"}, "petr")
    other = {**follow, "target": "https://bsky.app/profile/lab.bsky.social"}
    q = core.enqueue(db, {**other, "confirm": core.preview(db, other)["hash"], "author": "Claude"}, "claude")
    assert q["status"] == "queued" and q["due"] - p["due"] >= actions.GAP["bluesky"][0]
    assert core.cancel(db, q["id"], "petr")["status"] == "cancelled"
    with pytest.raises(core.Refused, match="one of off, ask, on"):
        actions.set_allow(db, acc["id"], {"follow": "yes"}, "petr")


def test_follow_not_through_business_suite(db):
    from agent_reach.publisher import actions
    fb = core.create_account(db, {"network": "facebook", "label": "Petr", "owner": "petr", "proxy": "http://u:p@fb.example:8000"}, "petr")
    ig = core.create_account(db, {"network": "instagram", "label": "V4AIR Instagram", "owner": "V4AIR", "handle": "v4_air",
                                  "via": "business-suite", "home": fb["id"]}, "petr")
    with pytest.raises(core.Refused, match="Meta Business Suite"):
        actions.set_allow(db, ig["id"], {"follow": "on"}, "petr")


def test_stories_go_through_business_suite(db):
    fb = core.create_account(db, {"network": "facebook", "label": "Petr", "owner": "petr", "proxy": "http://u:p@fb.example:8000"}, "petr")
    ig = core.create_account(db, {"network": "instagram", "label": "V4AIR Instagram", "owner": "V4AIR", "handle": "v4_air",
                                  "via": "business-suite", "home": fb["id"]}, "petr")
    story = {"account": ig["id"], "kind": "instagram-story", "media": [{"url": "https://app/media/a.jpg", "width": 1080, "height": 1920}],
             "options": {"link": "https://v4air.eu/apply/", "link_text": "Apply by 15 January"}}
    got = core.preview(db, story)["post"]
    assert got["options"] == {"link": "https://v4air.eu/apply/", "link_text": "Apply by 15 January"} and got["text"] == ""
    with pytest.raises(core.Refused, match="at most 25"):
        core.preview(db, {**story, "options": {"link": "https://v4air.eu/", "link_text": "x" * 26}})
    with pytest.raises(core.Refused, match="at least 1"):
        core.preview(db, {**story, "media": []})
    with pytest.raises(core.Refused, match="goes on a picture frame"):
        core.preview(db, {**story, "media": [{"url": "https://app/media/v.mp4"}]})
    mixed = {**story, "media": [{"url": "https://app/media/v.mp4"}, story["media"][0]]}
    assert core.preview(db, mixed)["post"]["options"]["link"]
    own = core.create_account(db, {"network": "instagram", "label": "Own", "owner": "V4AIR", "handle": "v4_air", "proxy": "http://u:p@ig.example:8000"}, "petr")
    with pytest.raises(core.Refused, match="stories go through Meta Business Suite"):
        core.preview(db, {**story, "account": own["id"]})
