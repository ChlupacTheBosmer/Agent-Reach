"""Where each browser account goes out from: proxy addresses (the team's list) and members' own Tailscale tunnels.

Two kinds of proxy, one table (`proxies`):
- address: a fixed proxy from a provider's list (lines ip:port:user:password), owned by the team ("V4AIR");
- tailscale: a member's own tunnel. The publisher runs one tailscaled per tunnel (userspace networking, no privileges)
  logged into that member's tailnet; its local proxy http://127.0.0.1:<port> leaves through the exit device the member
  picks (a computer or phone at home). Signing in happens in the member's browser through Tailscale's login link.

An account points at its proxy by URL (accounts.proxy); a proxy's `host` is that URL without the login, so the two
meet on core.masked(). Passwords never leave this module: list() returns no URL with a login and no secret.
Permissions (who may pick a tunnel, who may add addresses) are checked by the app before a request gets here.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import core, store

FIRST_PORT, LAST_PORT = 1055, 1099  # 1055 was the port of the old single tunnel: accounts on it keep their URL
RECHECK = 6 * 3600  # addresses are probed again after this long (one per scheduler round)


def ts_bin(name: str) -> str:
    return str(Path(os.environ.get("PUBLISHER_TAILSCALE", "/data/tools/tailscale")) / name)


def tunnel_dir(pid: str) -> Path:
    return store.data_dir() / "tunnels" / pid


def sock(pid: str) -> str:
    # a short path outside the network volume: a Unix socket path may not exceed ~100 characters
    return str(Path(os.environ.get("PUBLISHER_TS_SOCKETS", "/tmp")) / f"ts-{pid}.sock")


# ── reading ──

def row(db, pid: str) -> dict:
    r = db.execute("SELECT * FROM proxies WHERE id=?", (pid,)).fetchone()
    if not r:
        raise core.Refused(f"no proxy {pid!r}")
    return dict(r)


def for_account(db, acc: dict) -> dict | None:
    host = core.masked(acc.get("proxy") or "")
    r = db.execute("SELECT * FROM proxies WHERE host=?", (host,)).fetchone() if host else None
    return dict(r) if r else None


def _public(p: dict, used: list, live: bool) -> dict:
    out = {k: p[k] for k in ("id", "kind", "label", "owner", "country", "city", "org", "timezone", "ok", "error", "checked", "created")}
    out["household"] = None if p["household"] is None else bool(p["household"])
    out["shared"] = bool(p.get("shared"))
    out["used_by"] = used
    if p["kind"] == "address":
        out["address"] = urlsplit(p["url"]).hostname or ""
    else:
        out.update(tunnel_status(p) if live else {"state": "unknown"})
    return out


def list_all(db, live: bool = True) -> list:
    accs = store.rows(db.execute("SELECT id, proxy FROM accounts WHERE proxy != ''"))
    out = []
    for p in store.rows(db.execute("SELECT * FROM proxies ORDER BY kind DESC, owner, created, label")):
        used = [a["id"] for a in accs if core.masked(a["proxy"]) == p["host"]]
        out.append(_public(p, used, live))
    return out


# ── addresses ──

def parse_line(line: str) -> str | None:
    """ip:port:user:password (the provider's download) or http(s)/socks5://user:pass@host:port -> proxy URL."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "://" in line:
        u = urlsplit(line)
        return line if u.scheme in ("http", "https", "socks5") and u.hostname and u.port else None
    parts = line.split(":")
    if len(parts) == 4 and parts[1].isdigit():
        return f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
    if len(parts) == 2 and parts[1].isdigit():
        return f"http://{parts[0]}:{parts[1]}"
    return None


def add_addresses(db, text: str, actor: str, owner: str = "V4AIR") -> dict:
    """Add the addresses in `text` (one per line). Known ones are skipped; new ones are probed in the background."""
    urls = [u for u in (parse_line(x) for x in str(text or "").splitlines()) if u]
    if not urls:
        raise core.Refused("no address found: paste lines like ip:port:user:password or http://user:pass@host:port")
    n = db.execute("SELECT COUNT(*) FROM proxies WHERE kind='address'").fetchone()[0]
    added = []
    for url in urls:
        host = core.masked(url)
        if db.execute("SELECT 1 FROM proxies WHERE host=?", (host,)).fetchone():
            continue
        n += 1
        pid = f"addr-{n}"
        while db.execute("SELECT 1 FROM proxies WHERE id=?", (pid,)).fetchone():
            n += 1
            pid = f"addr-{n}"
        db.execute("INSERT INTO proxies(id, kind, label, owner, url, host, created) VALUES (?,?,?,?,?,?,?)",
                   (pid, "address", f"Address {n}", owner, url, host, time.time()))
        added.append(pid)
    store.log(db, actor, "proxy.add", {"added": added, "skipped": len(urls) - len(added)})
    if added:
        threading.Thread(target=_check_many, args=(added,), daemon=True).start()
    return {"added": len(added), "skipped": len(urls) - len(added)}


def seed_from_file(db) -> int:
    """Addresses in the team's list file (PUBLISHER_PROXIES, from the Secret) that the table does not hold yet."""
    path = os.environ.get("PUBLISHER_PROXIES", "")
    if not path or not os.path.isfile(path):
        return 0
    with contextlib.suppress(core.Refused):
        return add_addresses(db, open(path, encoding="utf-8").read(), "publisher")["added"]
    return 0


def _check_many(ids: list) -> None:
    db = store.connect()
    try:
        for pid in ids:
            with contextlib.suppress(Exception):
                check(db, pid, "publisher")
    finally:
        db.close()


def check(db, pid: str, actor: str) -> dict:
    """Probe the proxy: does it answer, where does it exit, is that a household network."""
    p = row(db, pid)
    try:
        info = core._probe(p["url"])
        household = not any(w in (info.get("org") or "").lower() for w in core.HOSTING)
        db.execute("UPDATE proxies SET ok=1, error='', country=?, city=?, org=?, timezone=?, household=?, checked=? WHERE id=?",
                   (info.get("country", ""), info.get("city", ""), info.get("org", ""), info.get("timezone", ""),
                    int(household), time.time(), pid))
    except Exception as exc:  # noqa: BLE001 - any failure means: not usable now
        db.execute("UPDATE proxies SET ok=0, error=?, checked=? WHERE id=?", (f"{type(exc).__name__}: {str(exc)[:160]}", time.time(), pid))
    store.log(db, actor, "proxy.check", {"proxy": pid, "ok": bool(row(db, pid)["ok"])})
    return _public(row(db, pid), [], live=True)


def recheck_due(db) -> None:
    """Probe the address that was checked longest ago, if that is older than RECHECK (one per scheduler round)."""
    r = db.execute("SELECT id FROM proxies WHERE kind='address' AND (checked IS NULL OR checked < ?) ORDER BY checked LIMIT 1",
                   (time.time() - RECHECK,)).fetchone()
    if r:
        check(db, r["id"], "publisher")


def rename(db, pid: str, label: str, actor: str) -> dict:
    label = str(label or "").strip()[:60]
    if not label:
        raise core.Refused("a name is required")
    row(db, pid)
    db.execute("UPDATE proxies SET label=? WHERE id=?", (label, pid))
    store.log(db, actor, "proxy.rename", {"proxy": pid, "label": label})
    return {"ok": True}


def share(db, pid: str, shared: bool, actor: str) -> dict:
    """A member's tunnel offered to the whole team (any member may then give it to accounts), or taken back. Taking
    it back leaves accounts already on it there; the owner moves them if they want to."""
    p = row(db, pid)
    if p["kind"] != "tailscale":
        raise core.Refused("only a home tunnel can be shared; team addresses are everyone's already")
    db.execute("UPDATE proxies SET shared=? WHERE id=?", (1 if shared else 0, pid))
    store.log(db, actor, "proxy.share", {"proxy": pid, "shared": bool(shared)})
    return {"ok": True, "shared": bool(shared)}


def delete(db, pid: str, actor: str) -> dict:
    p = row(db, pid)
    used = [a["id"] for a in store.rows(db.execute("SELECT id, proxy FROM accounts")) if core.masked(a["proxy"]) == p["host"]]
    if used:
        raise core.Refused(f"{p['label']} is in use by {', '.join(used)}; give those accounts another proxy first")
    if p["kind"] == "tailscale":
        with contextlib.suppress(Exception):
            _cli(p, "logout", timeout=15)
        _stop(pid)
        shutil.rmtree(tunnel_dir(pid), ignore_errors=True)
    db.execute("DELETE FROM proxies WHERE id=?", (pid,))
    store.log(db, actor, "proxy.delete", {"proxy": pid})
    return {"ok": True}


# ── tunnels: one tailscaled per tunnel, children of the publisher ──

_procs: dict = {}  # id -> tailscaled Popen
_ups: dict = {}    # id -> the `tailscale up` waiting for the member's sign-in
_lock = threading.Lock()


def create_tunnel(db, owner: str, actor: str, start: bool = True) -> dict:
    """A member's own tunnel (one each). Its tailscaled starts at once; the member signs in through login()."""
    owner = str(owner or "").strip()
    if not owner or owner == "V4AIR":
        raise core.Refused("a tunnel belongs to one member")
    have = db.execute("SELECT id FROM proxies WHERE kind='tailscale' AND owner=?", (owner,)).fetchone()
    if have:
        return {"id": have["id"]}
    pid = f"ts-{core.slug(owner) or 'member'}"
    used = {r[0] for r in db.execute("SELECT port FROM proxies WHERE port IS NOT NULL")}
    port = next((p for p in range(FIRST_PORT, LAST_PORT + 1) if p not in used), None)
    if port is None:
        raise core.Refused("no free local port for another tunnel")
    url = f"http://127.0.0.1:{port}"
    db.execute("INSERT INTO proxies(id, kind, label, owner, url, host, port, created) VALUES (?,?,?,?,?,?,?,?)",
               (pid, "tailscale", f"{owner}'s tunnel", owner, url, core.masked(url), port, time.time()))
    store.log(db, actor, "tunnel.create", {"proxy": pid, "owner": owner, "port": port})
    if start:
        _start(row(db, pid))
    return {"id": pid}


def _start(p: dict) -> None:
    d = tunnel_dir(p["id"])
    d.mkdir(parents=True, exist_ok=True)
    addr = f"127.0.0.1:{p['port']}"
    with _lock:
        if p["id"] in _procs and _procs[p["id"]].poll() is None:
            return
        logf = open(d / "tailscaled.log", "ab")
        _procs[p["id"]] = subprocess.Popen(
            [ts_bin("tailscaled"), f"--socket={sock(p['id'])}", f"--statedir={d}", f"--state={d / 'tailscaled.state'}",
             "--tun=userspace-networking", f"--socks5-server={addr}", f"--outbound-http-proxy-listen={addr}", "--port=0"],
            stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)


def _stop(pid: str) -> None:
    with _lock:
        for procs in (_ups, _procs):
            proc = procs.pop(pid, None)
            if proc and proc.poll() is None:
                proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(10)


def keep_running(db) -> None:
    """Start every tunnel's tailscaled that is not running, stop those whose tunnel is gone (at start and every round)."""
    rows = store.rows(db.execute("SELECT * FROM proxies WHERE kind='tailscale'"))
    for pid in set(_procs) - {p["id"] for p in rows}:
        _stop(pid)
    for p in rows:
        with contextlib.suppress(OSError):
            _start(p)


def _cli(p: dict, *args, timeout: float = 10) -> subprocess.CompletedProcess:
    return subprocess.run([ts_bin("tailscale"), f"--socket={sock(p['id'])}", *args], capture_output=True, text=True, timeout=timeout)


def _status_json(p: dict) -> dict | None:
    try:
        r = _cli(p, "status", "--json", timeout=6)
        return json.loads(r.stdout) if r.stdout.strip().startswith("{") else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def tunnel_status(p: dict) -> dict:
    """Live state of a tunnel, read from its tailscaled:
    starting | needs-login (auth_url once a sign-in was started) | needs-exit-node | exit-offline | ready."""
    st = _status_json(p)
    if st is None:
        return {"state": "starting", "detail": "the tunnel program is starting (or not running)"}
    backend = st.get("BackendState", "")
    self_ = st.get("Self") or {}
    user = (st.get("User") or {}).get(str(self_.get("UserID")), {}) if self_.get("UserID") is not None else {}
    # a device that joined with an auth key is "tagged": its user is a placeholder named after the device, not a person
    base = {"tailnet": ((st.get("CurrentTailnet") or {}).get("Name") or ""), "login": "" if self_.get("Tags") else user.get("LoginName", ""),
            "device": self_.get("HostName", ""), "key_expiry": self_.get("KeyExpiry") or ""}
    if backend in ("NeedsLogin", "NoState", "Stopped") or not self_.get("ID"):
        return {**base, "state": "needs-login", "auth_url": st.get("AuthURL") or "",
                "detail": "sign in to Tailscale with your own account"}
    if backend == "NeedsMachineAuth":
        return {**base, "state": "needs-login", "auth_url": "", "detail": "approve this device in your Tailscale admin console"}
    nodes = [{"name": x.get("HostName", ""), "ip": (x.get("TailscaleIPs") or [""])[0], "os": x.get("OS", ""),
              "online": bool(x.get("Online")), "current": bool(x.get("ExitNode"))}
             for x in (st.get("Peer") or {}).values() if x.get("ExitNodeOption")]
    nodes.sort(key=lambda n: (not n["current"], not n["online"], n["name"].lower()))
    cur = next((n for n in nodes if n["current"]), None)
    base.update(exit_nodes=nodes, exit_node=cur["name"] if cur else "")
    if not cur:
        return {**base, "state": "needs-exit-node",
                "detail": "pick the device at home that the traffic leaves through" if nodes else
                          "no exit device yet: set a computer or phone at home as an exit node and approve it in the Tailscale admin console"}
    if not cur["online"]:
        return {**base, "state": "exit-offline", "detail": f"{cur['name']} is offline: switch it on, or pick another device"}
    return {**base, "state": "ready", "detail": f"leaves through {cur['name']}"}


def login(db, pid: str, actor: str) -> dict:
    """Start Tailscale's interactive sign-in; the login link then appears in tunnel_status()['auth_url']."""
    p = row(db, pid)
    if p["kind"] != "tailscale":
        raise core.Refused("only a tunnel signs in")
    _start(p)
    with _lock:
        running = pid in _ups and _ups[pid].poll() is None
    if not running:
        hostname = f"v4air-publisher-{core.slug(p['owner'])}"
        proc = subprocess.Popen([ts_bin("tailscale"), f"--socket={sock(pid)}", "up", "--reset", f"--hostname={hostname}",
                                 "--accept-dns=false", "--accept-routes=false"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, start_new_session=True)
        with _lock:
            _ups[pid] = proc
    end = time.time() + 15
    while time.time() < end:
        st = tunnel_status(p)
        if st.get("auth_url") or st["state"] != "needs-login":
            break
        time.sleep(0.5)
    store.log(db, actor, "tunnel.login", {"proxy": pid})
    return tunnel_status(p)


def set_exit_node(db, pid: str, node: str, actor: str) -> dict:
    """Send the tunnel's traffic through one of the member's exit devices (by name or Tailscale IP)."""
    p = row(db, pid)
    st = tunnel_status(p)
    match = next((n for n in st.get("exit_nodes", []) if node in (n["name"], n["ip"])), None)
    if not match:
        raise core.Refused(f"{node!r} is not an exit device of this tunnel")
    r = _cli(p, "set", f"--exit-node={match['ip']}", "--exit-node-allow-lan-access=false", timeout=20)
    if r.returncode != 0:
        raise core.Refused(f"Tailscale refused: {(r.stderr or r.stdout).strip()[:200]}")
    store.log(db, actor, "tunnel.exit", {"proxy": pid, "exit": match["name"]})
    time.sleep(1.5)
    with contextlib.suppress(Exception):
        check(db, pid, actor)
    return _public(row(db, pid), [], live=True)


def route_problem(db, account_id: str) -> str:
    """Why an account must not open its browser now ('' = fine): its tunnel would not leave through the member's home.
    A tunnel without a working exit device would send the traffic straight from the server; this stops that."""
    acc = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    if not acc or acc["route"] != "browser":
        return ""
    p = for_account(db, dict(acc))
    if not p or p["kind"] != "tailscale":
        return ""
    st = tunnel_status(p)
    return "" if st["state"] == "ready" else f"{p['label']} is not ready ({st['state']}): {st.get('detail', '')}"


# ── an account's proxy ──

def assign(db, account_id: str, pid: str, actor: str) -> dict:
    """Give a browser account another proxy. The proxy is probed first (works, household, allowed country); the
    account's browser settings follow its time zone; the browser language stays the account's own."""
    acc = core.account(db, account_id)
    if acc["route"] != "browser":
        raise core.Refused(f"{acc['label']} is not a browser account; it needs no proxy")
    if acc.get("via"):
        raise core.Refused(f"{acc['label']} goes out the way its Facebook login ({acc['home']}) does; change that account's proxy instead")
    p = row(db, pid)
    old = for_account(db, acc)
    if old and old["id"] == pid:
        return {**core.public(acc), "proxy_id": pid, "changed": False}
    if p["kind"] == "tailscale":
        st = tunnel_status(p)
        if st["state"] != "ready":
            raise core.Refused(f"{p['label']} is not ready ({st['state']}): {st.get('detail', '')}")
    if db.execute("SELECT 1 FROM posts WHERE account=? AND status='running'", (account_id,)).fetchone():
        raise core.Refused(f"{acc['label']} is sending a post right now; try again when it is done")
    with core._browser_lock:
        if core._browser["account"] == account_id and core._browser["until"] > time.time():
            raise core.Refused(f"{acc['label']} has its browser open (login view or a running step); close it first")
    setup = core._proxy_setup(p["url"])
    out = core.in_home(account_id, "configure", {"proxy": p["url"], "browser_timezone": setup["browser_timezone"]})
    if not out.get("ok"):
        raise core.Refused(out.get("error") or "the account's settings could not be saved")
    db.execute("UPDATE accounts SET proxy=? WHERE id=?", (p["url"], account_id))
    with contextlib.suppress(Exception):
        check(db, pid, actor)
    store.log(db, actor, "account.proxy", {"account": account_id, "from": old["id"] if old else core.masked(acc["proxy"]),
                                            "to": pid, "country": setup.get("country", "")})
    return {**core.public(core.account(db, account_id)), "proxy_id": pid, "changed": True}


def adopt_state(pid: str, state: dict) -> None:
    """One-off, before the tunnel's tailscaled first starts (create_tunnel(start=False)): give it the login state of an
    earlier tailscaled (key -> base64 value, as tailscaled's file store and a Kubernetes state Secret both keep it), so
    the device keeps its identity and needs no new sign-in. The scheduler's keep_running() then starts it."""
    d = tunnel_dir(pid)
    d.mkdir(parents=True, exist_ok=True)
    f = d / "tailscaled.state"
    f.write_text(json.dumps(state))
    f.chmod(0o600)
