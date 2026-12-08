"""Fork: proxies of the publisher (agent_reach/publisher/proxies.py): team addresses and members' Tailscale tunnels."""
import json
import os
import stat
import sys
import textwrap

import pytest

from agent_reach.publisher import core, proxies, store

FAKE_TS = textwrap.dedent('''\
    #!PYTHON
    """Stand-in for the tailscale CLI: the tunnel's state is a JSON file next to its socket."""
    import json, os, sys
    args = sys.argv[1:]
    sock = args.pop(0).split("=", 1)[1]
    f = sock + ".json"
    st = json.load(open(f)) if os.path.exists(f) else {"BackendState": "NeedsLogin", "Self": {}, "Peer": {}}
    cmd = args[0]
    if cmd == "status":
        print(json.dumps(st))
        sys.exit(0)
    if cmd == "up":
        st["AuthURL"] = "https://login.tailscale.com/a/abc123"
    elif cmd == "set":
        ip = [a for a in args if a.startswith("--exit-node=")][0].split("=", 1)[1]
        for p in st["Peer"].values():
            p["ExitNode"] = ip in p["TailscaleIPs"]
    elif cmd == "logout":
        st = {"BackendState": "NeedsLogin", "Self": {}, "Peer": {}}
    tmp = f"{f}.{os.getpid()}"
    with open(tmp, "w") as out:
        json.dump(st, out)
    os.replace(tmp, f)  # atomic: the publisher may read the status while `up` runs in the background
''').replace("PYTHON", sys.executable)


CALLS = []  # account-home steps the publisher asked for (acc, command, payload)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLISHER_DATA", str(tmp_path / "pub"))
    tsdir = tmp_path / "ts"
    tsdir.mkdir()
    for name, body in (("tailscale", FAKE_TS), ("tailscaled", f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")):
        (tsdir / name).write_text(body)
        (tsdir / name).chmod(stat.S_IRWXU)
    monkeypatch.setenv("PUBLISHER_TAILSCALE", str(tsdir))
    monkeypatch.setenv("PUBLISHER_TS_SOCKETS", str(tsdir))
    monkeypatch.setenv("PUBLISHER_PROXY_COUNTRIES", "CZ,DE")
    exits = {"http://u:p@5.6.7.8:6001": {"country": "DE", "timezone": "Europe/Berlin", "org": "AS8881 1&1 Versatel GmbH", "city": "Frankfurt"},
             "http://u:p@5.6.7.9:6002": {"country": "DE", "timezone": "Europe/Berlin", "org": "AS16276 OVH SAS", "city": "Limburg"},
             "http://127.0.0.1:1055": {"country": "CZ", "timezone": "Europe/Prague", "org": "AS5610 O2 Czech Republic", "city": "Prague"}}
    monkeypatch.setattr(core, "_probe", lambda url: exits[url])
    CALLS.clear()
    monkeypatch.setattr(core, "in_home", lambda acc, cmd, payload, timeout=120: CALLS.append((acc, cmd, payload)) or {"ok": True})
    conn = store.connect()
    yield conn
    for pid in list(proxies._procs):
        proxies._stop(pid)
    conn.close()


def _browser(db, label="V4AIR", owner="V4AIR", proxy="http://u:p@5.6.7.8:6001"):
    acc = core.create_account(db, {"network": "twitter", "label": label, "owner": owner, "proxy": proxy}, "petr")
    db.execute("UPDATE accounts SET status='ok' WHERE id=?", (acc["id"],))
    return acc["id"]


def _logged_in(pid, online=True):
    """The member signed in and has one exit device at home."""
    json.dump({"BackendState": "Running", "CurrentTailnet": {"Name": "petr.example"}, "User": {"1": {"LoginName": "petr@example.com"}},
               "Self": {"ID": "n1", "UserID": 1, "HostName": "v4air-publisher-petr", "KeyExpiry": "2027-05-12T16:58:17Z"},
               "Peer": {"k": {"HostName": "iPhone", "OS": "iOS", "TailscaleIPs": ["100.64.0.7"], "Online": online, "ExitNodeOption": True,
                              "ExitNode": False}}}, open(proxies.sock(pid) + ".json", "w"))


def test_addresses_are_parsed_deduplicated_and_never_shown_with_their_password(db):
    out = proxies.add_addresses(db, "5.6.7.8:6001:u:p\n\nnot an address\n5.6.7.8:6001:u:p\nhttp://u:p@5.6.7.9:6002", "petr")
    assert out == {"added": 2, "skipped": 1}
    shown = proxies.list_all(db, live=False)
    assert [p["label"] for p in shown] == ["Address 1", "Address 2"] and shown[0]["address"] == "5.6.7.8"
    assert ":p@" not in json.dumps(shown) and "url" not in shown[0]
    with pytest.raises(core.Refused, match="no address found"):
        proxies.add_addresses(db, "nothing here", "petr")


def test_a_probe_records_where_the_address_exits_and_whether_that_is_a_household(db):
    proxies.add_addresses(db, "5.6.7.8:6001:u:p\n5.6.7.9:6002:u:p", "petr")
    a, b = proxies.check(db, "addr-1", "petr"), proxies.check(db, "addr-2", "petr")
    assert (a["country"], a["city"], a["household"], a["ok"]) == ("DE", "Frankfurt", True, 1)
    assert b["household"] is False  # OVH is a data centre


def test_new_accounts_take_the_first_free_team_address_and_the_list_says_who_uses_it(db):
    proxies.add_addresses(db, "5.6.7.8:6001:u:p\n5.6.7.9:6002:u:p", "petr")
    acc = core.create_account(db, {"network": "twitter", "label": "V4AIR", "owner": "V4AIR"}, "petr")
    assert acc["proxy"] == "http://5.6.7.8:6001"
    assert CALLS[-1][2]["browser_locale"] == "cs-CZ"  # a German exit does not make the browser speak German
    with pytest.raises(core.Refused, match="data centre"):  # the only free one left is OVH
        core.create_account(db, {"network": "instagram", "label": "V4AIR", "owner": "V4AIR"}, "petr")
    used = {p["id"]: p["used_by"] for p in proxies.list_all(db, live=False)}
    assert used == {"addr-1": ["twitter-v4air"], "addr-2": []}
    assert core.public_accounts(db)[0]["proxy_id"] == "addr-1"


def test_tunnels_sign_in_pick_an_exit_device_and_only_then_carry_accounts(db):
    t = proxies.create_tunnel(db, "Petr", "Petr")["id"]
    assert proxies.create_tunnel(db, "Petr", "Petr")["id"] == t  # one each
    assert proxies.row(db, t)["port"] == 1055 and proxies.row(db, proxies.create_tunnel(db, "Peter", "Peter")["id"])["port"] == 1056
    st = proxies.login(db, t, "Petr")
    assert st["state"] == "needs-login" and st["auth_url"].startswith("https://login.tailscale.com/")
    _logged_in(t)
    st = proxies.tunnel_status(proxies.row(db, t))
    assert st["state"] == "needs-exit-node" and st["exit_nodes"][0]["name"] == "iPhone" and st["login"] == "petr@example.com"
    proxies.add_addresses(db, "5.6.7.8:6001:u:p", "petr")
    acc = _browser(db, "Petr", "Petr")
    with pytest.raises(core.Refused, match="not ready"):
        proxies.assign(db, acc, t, "Petr")
    with pytest.raises(core.Refused, match="not an exit device"):
        proxies.set_exit_node(db, t, "MacBook", "Petr")
    shown = proxies.set_exit_node(db, t, "iPhone", "Petr")
    assert shown["state"] == "ready" and shown["country"] == "CZ" and shown["org"].startswith("AS5610")
    out = proxies.assign(db, acc, t, "Petr")
    assert out["changed"] and out["proxy"] == "http://127.0.0.1:1055" and out["proxy_id"] == t
    # the account's home gets the new proxy and time zone; its browser language is left alone
    assert CALLS[-1] == (acc, "configure", {"proxy": "http://127.0.0.1:1055", "browser_timezone": "Europe/Prague"})
    assert proxies.assign(db, acc, t, "Petr")["changed"] is False


def test_a_browser_never_opens_through_a_tunnel_whose_exit_device_is_offline(db, monkeypatch):
    t = proxies.create_tunnel(db, "Petr", "Petr")["id"]
    _logged_in(t)
    proxies.set_exit_node(db, t, "iPhone", "Petr")
    acc = _browser(db, "Petr", "Petr", proxy="http://127.0.0.1:1055")
    assert proxies.route_problem(db, acc) == ""
    _logged_in(t, online=False)
    st = json.load(open(proxies.sock(t) + ".json"))
    st["Peer"]["k"]["ExitNode"] = True
    json.dump(st, open(proxies.sock(t) + ".json", "w"))
    assert "offline" in proxies.route_problem(db, acc)
    ran = []
    monkeypatch.setattr(core, "home", lambda a: ran.append(a))  # the first thing a job does once allowed
    out = core._run_job(acc, "publish", {}, 30)
    assert not out["ok"] and "offline" in out["error"] and not ran  # refused before any job process starts


def test_a_proxy_in_use_cannot_be_removed_and_an_account_mid_post_keeps_its_proxy(db):
    proxies.add_addresses(db, "5.6.7.8:6001:u:p\n5.6.7.9:6002:u:p", "petr")
    acc = _browser(db)
    with pytest.raises(core.Refused, match="in use by twitter-v4air"):
        proxies.delete(db, "addr-1", "petr")
    db.execute("INSERT INTO posts(account, payload, hash, author, due, status, created) VALUES (?,?,?,?,?,?,?)",
               (acc, "{}", "h", "petr", 0, "running", 0))
    with pytest.raises(core.Refused, match="sending a post"):
        proxies.assign(db, acc, "addr-2", "petr")
    assert proxies.delete(db, "addr-2", "petr") == {"ok": True}


def test_the_teams_list_file_seeds_the_table_once(db, tmp_path, monkeypatch):
    f = tmp_path / "proxies.txt"
    f.write_text("5.6.7.8:6001:u:p\n")
    monkeypatch.setenv("PUBLISHER_PROXIES", str(f))
    assert proxies.seed_from_file(db) == 1 and proxies.seed_from_file(db) == 0


def test_adopted_state_is_written_for_the_tunnel_to_start_with(db):
    t = proxies.create_tunnel(db, "Petr", "Petr", start=False)["id"]
    assert t not in proxies._procs
    proxies.adopt_state(t, {"_machinekey": "bWs="})
    f = proxies.tunnel_dir(t) / "tailscaled.state"
    assert json.loads(f.read_text()) == {"_machinekey": "bWs="} and oct(f.stat().st_mode & 0o777) == "0o600"
    proxies.keep_running(db)
    assert proxies._procs[t].poll() is None


def test_a_tunnel_removed_elsewhere_stops_and_a_tagged_device_names_no_person(db):
    t = proxies.create_tunnel(db, "Petr", "Petr")["id"]
    assert proxies._procs[t].poll() is None
    db.execute("DELETE FROM proxies WHERE id=?", (t,))
    proxies.keep_running(db)
    assert t not in proxies._procs
    t = proxies.create_tunnel(db, "Petr", "Petr", start=False)["id"]
    _logged_in(t)
    st = json.load(open(proxies.sock(t) + ".json"))
    st["Self"]["Tags"] = ["tag:publisher"]
    json.dump(st, open(proxies.sock(t) + ".json", "w"))
    shown = proxies.tunnel_status(proxies.row(db, t))
    assert shown["login"] == "" and shown["tailnet"] == "petr.example"



def test_a_home_tunnel_can_be_offered_to_the_team_and_taken_back(db):
    t = proxies.create_tunnel(db, "Peter", "Peter")["id"]
    assert proxies.list_all(db, live=False)[0]["shared"] is False
    assert proxies.share(db, t, True, "Peter")["shared"] is True
    assert [p["shared"] for p in proxies.list_all(db, live=False) if p["id"] == t] == [True]
    proxies.share(db, t, False, "Peter")
    assert proxies.row(db, t)["shared"] == 0
    proxies.add_addresses(db, "5.6.7.8:6001:u:p", "petr")
    with pytest.raises(core.Refused, match="only a home tunnel"):
        proxies.share(db, "addr-1", True, "petr")
