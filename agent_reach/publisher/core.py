"""Publisher logic: networks, accounts and their homes, preview + hash, confirmed queue, running a post."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import store

#: What each network can do through the publisher. `target`: own = the account itself, else what the user picks.
NETWORKS = {
    # media: what a post takes ("image" when absent). A video stands alone unless "mix" (several files, photos and
    # videos together). "document" = one PDF shown as swipeable pages (LinkedIn). images = the most files in one post.
    "bluesky": {"route": "api", "kinds": {
        "bluesky-post": {"text": 300, "images": 4, "target": "own", "media": "image or video", "options": ["first_comment"]},
        "bluesky-reply": {"text": 300, "images": 4, "target": "post"},
        "bluesky-message": {"text": 1000, "images": 0, "target": "person"},
        "bluesky-follow": {"text": 0, "images": 0, "target": "account", "action": "follow"}}},
    "twitter": {"route": "browser", "kinds": {
        "twitter-post": {"text": 280, "images": 4, "target": "own", "media": "image or video", "options": ["first_comment"]},
        "twitter-reply": {"text": 280, "images": 1, "target": "post"}}},
    "facebook": {"route": "browser", "kinds": {
        "facebook-post": {"text": 5000, "images": 10, "target": "own", "media": "image or video", "mix": True, "options": ["first_comment"]},
        "facebook-group-post": {"text": 5000, "images": 10, "target": "group", "media": "image or video", "mix": True},
        "facebook-comment-reply": {"text": 2000, "images": 0, "target": "comment"},
        "facebook-message": {"text": 2000, "images": 0, "target": "person"}}},
    "facebookpage": {"route": "browser", "kinds": {
        "facebook-page-post": {"text": 5000, "images": 10, "target": "own", "media": "image or video", "mix": True, "options": ["first_comment", "cover"]},
        "facebook-page-story": {"text": 0, "images": 10, "min_media": 1, "target": "own", "media": "image or video", "mix": True, "options": ["link", "mention"]},
        "facebook-comment-reply": {"text": 2000, "images": 0, "target": "comment"}}},
    "instagram": {"route": "browser", "kinds": {
        "instagram-post": {"text": 2200, "images": 10, "min_media": 1, "target": "own", "media": "image or video", "mix": True, "options": ["first_comment", "cover", "collaborators"]},
        "instagram-reel": {"text": 2200, "images": 1, "min_media": 1, "target": "own", "media": "video", "options": ["first_comment", "cover", "collaborators"]},
        "instagram-comment-reply": {"text": 2200, "images": 0, "target": "comment"},
        "instagram-follow": {"text": 0, "images": 0, "target": "account", "action": "follow"},
        # a story: one frame per file (pictures best 1080x1920), through Meta Business Suite only; `link` = a link sticker
        "instagram-story": {"text": 0, "images": 10, "min_media": 1, "target": "own", "media": "image or video", "mix": True, "options": ["link", "link_text", "mention"]}}},
    "linkedinpage": {"route": "browser", "kinds": {
        "linkedin-page-post": {"text": 3000, "images": 9, "target": "own", "media": "image, video or document", "options": ["first_comment", "document_title", "cover"]},
        "linkedin-comment-reply": {"text": 1250, "images": 0, "target": "comment"}}},
    "linkedin": {"route": "browser", "kinds": {
        "linkedin-post": {"text": 3000, "images": 9, "target": "own", "media": "image, video or document", "options": ["first_comment", "document_title", "cover"]},
        "linkedin-comment-reply": {"text": 1250, "images": 0, "target": "comment"},
        "linkedin-message": {"text": 2000, "images": 0, "target": "thread"},
        "linkedin-connect": {"text": 300, "images": 0, "target": "person", "text_optional": True}}},
}
#: the length limit of a first comment, where it is not the post's own
COMMENT_LIMIT = {"instagram": 2200, "facebook": 2000, "facebookpage": 2000, "linkedin": 1250, "linkedinpage": 1250}
OWN_URL = {"bluesky": "https://bsky.app/profile/{h}", "twitter": "https://x.com/{h}", "facebook": "https://www.facebook.com/me",
           "facebookpage": "https://www.facebook.com/{h}", "instagram": "https://www.instagram.com/{h}/",
           "linkedin": "https://www.linkedin.com/in/{h}/", "linkedinpage": "https://www.linkedin.com/company/{h}/"}
#: networks whose posts are checked against the name the page shows (the account's label), not the handle
NAMED = {"facebook", "facebookpage", "linkedin", "linkedinpage"}
#: Account-home settings each network accepts (written to that home's Agent Reach config, never returned).
CREDENTIALS = {"bluesky": ("bluesky_handle", "bluesky_app_password")}


class Refused(Exception):
    """A request the publisher will not carry out; the message says why."""


# ── accounts ──

def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40]


def home(account_id: str):
    return store.data_dir() / "accounts" / account_id


#: an account posted through Meta Business Suite: these post kinds, in the browser of a Facebook login that manages
#: the Page; first comments are not built for it
VIA = {"business-suite": {"instagram": {"instagram-post", "instagram-reel", "instagram-story"}, "facebookpage": {"facebook-page-post", "facebook-page-story"}}}


def home_of(db, account_id: str) -> str:
    """The account whose browser home this account uses: its own, or the Facebook login's for Business Suite."""
    r = db.execute("SELECT home FROM accounts WHERE id=?", (account_id,)).fetchone()
    return (r[0] if r and r[0] else account_id)


#: browser language by exit country; anywhere else the browser speaks the team's Czech (a Czech person abroad), never
#: the exit's language: the senders read the sites' Czech and English labels
LOCALES = {"CZ": "cs-CZ", "SK": "sk-SK", "PL": "pl-PL", "HU": "hu-HU"}


def _probe(proxy: str) -> dict:
    """Ask a what-is-my-IP service through the proxy: it must answer, and it tells the exit country and timezone."""
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    with opener.open(urllib.request.Request("https://ipinfo.io/json", headers={"User-Agent": "curl/8"}), timeout=25) as r:
        info = json.loads(r.read())
    return {"country": info.get("country", ""), "timezone": info.get("timezone", ""), "org": info.get("org", ""),
            "city": info.get("city", "")}


#: words in the exit network's name that mean a data centre, not a household.
#: ponytail: keyword heuristic; a real IP-type service if it lets one through
HOSTING = ("hosting", "host", "datacamp", "data center", "datacenter", "data centre", "leaseweb", "server", "cloud",
           "ovh", "hetzner", "digitalocean", "amazon", "aws", "google", "microsoft", "azure", "linode", "vultr",
           "contabo", "m247", "choopa", "colo", "vps", "egihosting", "b2 net",
           # academic and research networks (the cluster itself sits on CESNET): never a household
           "cesnet", "geant", "university", "univerzita", "research", "academ")


def _proxy_setup(proxy: str) -> dict:
    """Probe a proxy; refuse it if it does not work or exits outside PUBLISHER_PROXY_COUNTRIES (e.g. CZ,SK,PL,HU)."""
    try:
        info = _probe(proxy)
    except Exception as exc:  # noqa: BLE001 - any failure means: not usable
        raise Refused(f"the proxy {masked(proxy)} does not work ({type(exc).__name__}: {str(exc)[:80]})") from None
    allowed = [c.strip().upper() for c in os.environ.get("PUBLISHER_PROXY_COUNTRIES", "").split(",") if c.strip()]
    org = (info.get("org") or "").lower()
    if any(w in org for w in HOSTING):
        raise Refused(f"the proxy {masked(proxy)} exits from a data centre ({info.get('org')}), not a household")
    if allowed and info["country"] not in allowed:
        raise Refused(f"the proxy {masked(proxy)} exits in {info['country'] or 'an unknown country'}, "
                      f"not in {', '.join(allowed)}")
    return {"proxy": proxy, "browser_locale": LOCALES.get(info["country"], "cs-CZ"), "browser_timezone": info["timezone"],
            "country": info["country"]}


def _pool_proxy(db) -> dict:
    """The first team address (proxies table, see proxies.py) that no account uses yet and that works. One address
    per account by default, so each account keeps appearing from the same place; broken or refused ones are skipped."""
    from . import proxies
    proxies.seed_from_file(db)
    used = {masked(r[0]) for r in db.execute("SELECT proxy FROM accounts WHERE proxy != ''")}
    skipped = []
    for p in store.rows(db.execute("SELECT * FROM proxies WHERE kind='address' ORDER BY created, id")):
        if p["host"] in used:
            continue
        try:
            return _proxy_setup(p["url"])
        except Refused as exc:
            skipped.append(str(exc))
    raise Refused("no free working address in the proxy list" + (f" ({'; '.join(skipped)[:400]})" if skipped else ""))


def _check_proxy(proxy: str) -> None:
    u = urlsplit(proxy)
    if u.scheme not in ("http", "https", "socks5") or not u.hostname or not u.port:
        raise Refused("proxy must look like http://user:pass@host:port (one fixed address for this account)")


def masked(proxy: str) -> str:
    u = urlsplit(proxy) if proxy else None
    return f"{u.scheme}://{u.hostname}:{u.port}" if u and u.hostname else ""


def public(acc: dict) -> dict:
    return {**acc, "proxy": masked(acc["proxy"])}


def public_accounts(db) -> list:
    """Every account, each with the id of its proxy (proxies table) when it has one."""
    hosts = {r[0]: r[1] for r in db.execute("SELECT host, id FROM proxies")}
    return [{**public(a), "proxy_id": hosts.get(masked(a["proxy"]), "")}
            for a in store.rows(db.execute("SELECT * FROM accounts ORDER BY network, label"))]


def create_account(db, body: dict, actor: str) -> dict:
    network = body.get("network")
    if network not in NETWORKS:
        raise Refused(f"unknown network {network!r}; one of {', '.join(NETWORKS)}")
    label, owner = (body.get("label") or "").strip(), (body.get("owner") or "").strip()
    if not label or not owner:
        raise Refused("label and owner are required")
    route = NETWORKS[network]["route"]
    if body.get("via"):
        return _create_via(db, network, label, owner, body, actor)
    if body.get("home"):
        return _create_borrowed(db, network, label, owner, body, actor)
    proxy = (body.get("proxy") or "").strip()
    setup = {}
    platform = body.get("browser_platform")
    if platform not in (None, "", "macos", "windows"):
        raise Refused("browser_platform is macos or windows")
    if route == "browser":
        if body.get("proxy_id"):  # a proxy the app's picker chose (permission checked there)
            from . import proxies
            p = proxies.row(db, str(body["proxy_id"]))
            if p["kind"] == "tailscale" and proxies.tunnel_status(p)["state"] != "ready":
                raise Refused(f"{p['label']} is not ready: {proxies.tunnel_status(p).get('detail', '')}")
            setup = _proxy_setup(p["url"])
        elif proxy:
            _check_proxy(proxy)
            setup = _proxy_setup(proxy)
        else:
            setup = _pool_proxy(db)
        proxy = setup["proxy"]
        if platform:
            setup["browser_platform"] = platform  # browser accounts never go out from the server's own address
    acc = {"id": f"{network}-{slug(label)}", "network": network, "label": label, "owner": owner, "route": route,
           "handle": (body.get("handle") or "").strip().lstrip("@"), "proxy": proxy,
           "status": "needs-login" if route == "browser" else "needs-credentials", "created": time.time(), "via": "", "home": ""}
    if db.execute("SELECT 1 FROM accounts WHERE id=?", (acc["id"],)).fetchone():
        raise Refused(f"account {acc['id']} exists")
    db.execute("INSERT INTO accounts(id, network, label, owner, route, handle, proxy, status, created, via, home) "
               "VALUES (:id,:network,:label,:owner,:route,:handle,:proxy,:status,:created,:via,:home)", acc)
    if setup:
        in_home(acc["id"], "configure", {k: v for k, v in setup.items() if k != "country"})
    store.log(db, actor, "account.create", {**public(acc), "proxy_country": setup.get("country", "")})
    return public(acc)


#: a page posted by a person's login: the page account uses that login's browser home (no login of its own)
BORROWS = {"linkedinpage": "linkedin", "facebookpage": "facebook"}


def _create_borrowed(db, network: str, label: str, owner: str, body: dict, actor: str) -> dict:
    """A company page or Facebook Page that a person's login manages: it lives in that login's browser home, so it needs
    no login and no proxy of its own (it goes out the way that login does)."""
    login = account(db, str(body.get("home") or ""))
    if BORROWS.get(network) != login["network"] or login.get("via") or login.get("home"):
        raise Refused(f"a {network} account can use the login of a {BORROWS.get(network, 'matching')} account that manages it")
    acc = {"id": f"{network}-{slug(label)}", "network": network, "label": label, "owner": owner, "route": "browser",
           "handle": (body.get("handle") or "").strip().lstrip("@"), "proxy": login["proxy"], "created": time.time(),
           "status": "new", "via": "", "home": login["id"]}
    if db.execute("SELECT 1 FROM accounts WHERE id=?", (acc["id"],)).fetchone():
        raise Refused(f"account {acc['id']} exists")
    db.execute("INSERT INTO accounts(id, network, label, owner, route, handle, proxy, status, created, via, home) "
               "VALUES (:id,:network,:label,:owner,:route,:handle,:proxy,:status,:created,:via,:home)", acc)
    store.log(db, actor, "account.create", public(acc))
    return public(acc)


def _create_via(db, network: str, label: str, owner: str, body: dict, actor: str) -> dict:
    """An account posted through Meta Business Suite: it lives in the browser of an existing Facebook login (`home`),
    so it needs no login and no proxy of its own (it goes out the way that login does)."""
    via = str(body.get("via"))
    if network not in VIA.get(via, {}):
        raise Refused(f"through {via} only {', '.join(VIA.get(via, {})) or 'nothing'} can be added")
    login = account(db, str(body.get("home") or ""))
    if login["network"] != "facebook" or login.get("via"):
        raise Refused("Business Suite needs a Facebook login that manages the Page: give that account as home")
    acc = {"id": f"{network}-{slug(label)}", "network": network, "label": label, "owner": owner, "route": "browser",
           "handle": (body.get("handle") or "").strip().lstrip("@"), "proxy": login["proxy"], "created": time.time(),
           "status": "new", "via": via, "home": login["id"]}
    if db.execute("SELECT 1 FROM accounts WHERE id=?", (acc["id"],)).fetchone():
        raise Refused(f"account {acc['id']} exists")
    db.execute("INSERT INTO accounts(id, network, label, owner, route, handle, proxy, status, created, via, home) "
               "VALUES (:id,:network,:label,:owner,:route,:handle,:proxy,:status,:created,:via,:home)", acc)
    store.log(db, actor, "account.create", public(acc))
    return public(acc)


def delete_account(db, account_id: str, actor: str) -> dict:
    """Remove an account and its home (browser profile, cookies, settings). Its proxy address becomes free again."""
    import shutil
    account(db, account_id)
    if db.execute("SELECT 1 FROM posts WHERE account=? AND status IN ('queued','running')", (account_id,)).fetchone():
        raise Refused("the account has queued posts; cancel them first")
    with _browser_lock:
        holding = _browser["account"] == account_id
    if holding:
        _run_job(account_id, "close", {}, 120)
        _release(account_id)
    shared_home = home_of(db, account_id) != account_id  # a Business Suite account borrows a login: never delete that
    db.execute("DELETE FROM accounts WHERE id=?", (account_id,))
    if not shared_home:
        shutil.rmtree(home(account_id), ignore_errors=True)
    store.log(db, actor, "account.delete", {"account": account_id})
    return {"ok": True}


def account(db, account_id: str) -> dict:
    row = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    if not row:
        raise Refused(f"no account {account_id!r}")
    return dict(row)


def set_credentials(db, account_id: str, body: dict, actor: str) -> dict:
    acc = account(db, account_id)
    allowed = CREDENTIALS.get(acc["network"], ())
    values = {k: str(v) for k, v in body.items() if k in allowed and v}
    if not values:
        raise Refused(f"{acc['network']} takes credentials {', '.join(allowed) or '(none: log in in the live view)'}")
    in_home(account_id, "configure", values)
    # Bluesky signs in with a handle or the account's e-mail; an e-mail is only the sign-in name, the account's handle
    # then comes from Bluesky itself at the next check
    if values.get("bluesky_handle") and "@" not in values["bluesky_handle"].lstrip("@"):
        db.execute("UPDATE accounts SET handle=? WHERE id=?", (values["bluesky_handle"].lstrip("@"), account_id))
    db.execute("UPDATE accounts SET status='unchecked' WHERE id=?", (account_id,))
    store.log(db, actor, "account.credentials", {"account": account_id, "keys": sorted(values)})
    return public(account(db, account_id))


def groups(db, account_id: str, actor: str) -> list:
    """The Facebook groups this account is a member of, for the composer's group dropdown (one paced read)."""
    acc = account(db, account_id)
    if acc["network"] != "facebook":
        raise Refused("only Facebook accounts have groups")
    out = in_home(account_id, "groups", {})
    if not out.get("ok"):
        raise Refused(out.get("error") or "could not read the groups")
    store.log(db, actor, "account.groups", {"account": account_id, "count": len(out["result"])})
    return out["result"]


def linkedin_read(db, account_id: str, command: str, body: dict, actor: str) -> list:
    """People search or the newest connections through a LinkedIn profile account (paced reads, one browser turn)."""
    acc = account(db, account_id)
    if acc["network"] != "linkedin":
        raise Refused("only a LinkedIn profile account can search people or list connections")
    if acc["status"] != "ok":
        raise Refused(f"account {acc['label']} is not ready ({acc['status']})")
    out = in_home(account_id, command, {"query": str(body.get("query") or "")[:120], "limit": min(int(body.get("limit") or 5), 100),
                                         "clicks": [str(c)[:70] for c in body.get("clicks") or []][:4]}, timeout=240)
    store.log(db, actor, f"linkedin.{command}", {"account": account_id, "ok": bool(out.get("ok"))})  # never the query: it names a person
    if not out.get("ok"):
        raise Refused(str(out.get("error") or "the read failed"))
    return out["result"]


def check_account(db, account_id: str, actor: str) -> dict:
    _ACCOUNTS_CACHE[account_id] = account(db, account_id)["handle"]
    out = in_home(account_id, "check", {})
    acc = account(db, account_id)
    # a found handle fills an empty one; on Bluesky the signed-in session is the truth (the account may hold an e-mail)
    if out.get("ok") and out.get("handle") and (not acc["handle"] or (acc["network"] == "bluesky" and acc["handle"] != out["handle"])):
        db.execute("UPDATE accounts SET handle=? WHERE id=?", (str(out["handle"]).lstrip("@")[:80], account_id))
    status = "ok" if out.get("ok") else ("needs-login" if account(db, account_id)["route"] == "browser" else "needs-credentials")
    db.execute("UPDATE accounts SET status=? WHERE id=?", (status, account_id))
    store.log(db, actor, "account.check", {"account": account_id, **out})
    return out


# ── preview, confirm, queue ──

def normalize(db, body: dict) -> dict:
    acc = account(db, body.get("account", ""))
    net = NETWORKS[acc["network"]]
    kind = body.get("kind")
    if kind not in net["kinds"]:
        raise Refused(f"{acc['network']} supports {', '.join(net['kinds'])}")
    spec = net["kinds"][kind]
    if spec.get("action"):  # following another account: allowed per account by its owner (actions.py)
        from . import actions
        if actions.level(acc, spec["action"]) == "off":
            raise Refused(f"agents may not {spec['action']} with {acc['label']}: its owner switches it on in the app (Settings, Accounts)")
        if acc.get("via"):
            raise Refused(f"{acc['label']} posts through Meta Business Suite, which cannot {spec['action']}: use the account's own login")
        url, handle = actions.target(acc["network"], body.get("target") or body.get("expected_name"))
        post = {"account": acc["id"], "kind": kind, "target": url, "expected_name": handle, "text": "", "media": [], "options": {}}
        from agent_reach import outbox
        outbox.validate({**post, "status": "", "created": "", "result": ""})
        return post
    if kind.endswith("-story") and not acc.get("via"):
        raise Refused("stories go through Meta Business Suite: use the account that posts through it")
    if acc.get("via"):
        if kind not in VIA[acc["via"]].get(acc["network"], ()):
            raise Refused(f"{kind} cannot go through Meta Business Suite; it takes {', '.join(sorted(VIA[acc['via']].get(acc['network'], ())))}")
        if (body.get("options") or {}).get("first_comment"):
            raise Refused("a first comment is not available through Meta Business Suite yet; leave it empty")
        if (body.get("options") or {}).get("collaborators"):
            raise Refused("collaborators are not available through Meta Business Suite yet; use the Instagram account's own login")
        if (body.get("options") or {}).get("cover") and kind == "instagram-post":
            raise Refused("through Meta Business Suite a cover picture goes with a reel only (one video, kind instagram-reel)")
    text = (body.get("text") or "").strip()
    if not text and spec["text"] and not spec.get("text_optional"):
        raise Refused("the post has no text")
    from agent_reach.outbox import weight
    if weight(text, kind) > spec["text"]:
        raise Refused(f"{kind}: {weight(text, kind)} characters, at most {spec['text']}")
    media = [{"url": m["url"], "alt": (m.get("alt") or "").strip()} for m in body.get("media") or []]
    if len(media) > spec["images"]:
        raise Refused(f"{kind} takes at most {spec['images']} media files")
    if len(media) < spec.get("min_media", 0):
        raise Refused(f"{kind} needs at least {spec['min_media']} media file(s)")
    ext = lambda m: m["url"].lower().split("?")[0].rsplit(".", 1)[-1]  # noqa: E731
    video = [m for m in media if ext(m) == "mp4"]
    docs = [m for m in media if ext(m) == "pdf"]
    takes = spec.get("media", "image")
    if takes == "video" and len(video) != len(media):
        raise Refused(f"{kind} needs an MP4 video")
    if video and "video" not in takes:
        raise Refused(f"{kind} takes images only")
    if docs and "document" not in takes:
        raise Refused(f"{kind} takes no PDF documents")
    if (video or docs) and len(media) > 1 and not (spec.get("mix") and not docs):
        raise Refused(f"{kind}: a {'document' if docs else 'video'} goes alone, without other files")
    if acc["network"] == "instagram" and not kind.endswith("-story"):  # a story is 9:16
        for i, m in enumerate(body.get("media") or []):
            w, h = m.get("width"), m.get("height")
            if w and h and not 0.8 <= w / h <= 1.91:
                raise Refused(f"image {i + 1} is {w}x{h}: Instagram takes 4:5 (portrait) to 1.91:1 (landscape) without cropping")
    for m in media:
        if urlsplit(m["url"]).scheme != "https":
            raise Refused("media must be https URLs")
    if spec["target"] == "own":
        if not acc["handle"] and "{h}" in OWN_URL[acc["network"]]:  # facebook.com/me needs none
            raise Refused("the account has no handle yet; set its credentials or handle first")
        target = OWN_URL[acc["network"]].format(h=acc["handle"])
        expected = acc["label"] if acc["network"] in NAMED else acc["handle"]  # pages and profiles show a name
    else:
        target, expected = (body.get("target") or "").strip(), (body.get("expected_name") or "").strip()
        if not target or not expected:
            raise Refused(f"{kind} needs a target ({spec['target']}) and the exact name the page shows")
    allowed = set(spec.get("options", []))
    if (body.get("options") or {}).get("cover") and "cover" not in allowed:
        raise Refused(f"{kind} takes no cover picture (the network has no custom thumbnail for it here)")
    options = {k: str(v).strip() for k, v in (body.get("options") or {}).items() if k in allowed and str(v).strip()}
    limit = COMMENT_LIMIT.get(acc["network"], spec["text"])
    if options.get("first_comment") and len(options["first_comment"]) > limit:
        raise Refused(f"the first comment is longer than {limit} characters")
    if options.get("cover"):  # a picture shown for the video in the grid, instead of its first frame
        if not video or ext(media[0]) != "mp4":
            raise Refused("a cover picture goes with a video (the first file)")
        if kind == "facebook-page-post" and (len(media) != 1 or not acc.get("via")):
            raise Refused("on a Facebook Page a cover picture goes with a single video, posted through Meta Business Suite")
        if urlsplit(options["cover"]).scheme != "https" or options["cover"].lower().split("?")[0].rsplit(".", 1)[-1] not in ("jpg", "jpeg", "png"):
            raise Refused("the cover must be a JPEG or PNG picture at an https address")
    if options.get("collaborators"):  # Instagram collab post: up to 5 accounts are invited to share it on their profile
        handles = [h.lstrip("@") for h in re.split(r"[\s,]+", options["collaborators"]) if h.strip("@")]
        if len(handles) > 5 or not all(re.fullmatch(r"[A-Za-z0-9._]{1,30}", h) for h in handles):
            raise Refused("collaborators are up to 5 Instagram handles, like partner_university or @partner.university")
        options["collaborators"] = ",".join(handles)
    if options.get("link") and urlsplit(options["link"]).scheme != "https":
        raise Refused("the story link must be an https address")
    if len(options.get("link_text", "")) > 25:
        raise Refused("the link sticker's text is at most 25 characters")
    if options.get("link_text") and not options.get("link"):
        raise Refused("a link sticker text needs the link")
    stickers = [k for k in ("mention", "link" if kind == "instagram-story" else "") if options.get(k)]
    if kind.endswith("-story") and stickers and len(video) == len(media):  # Business Suite edits videos with Trim and Crop only
        raise Refused(f"the story's {' and '.join(stickers)} sticker goes on a picture frame, and this story has only videos: "
                      "add a picture frame, or put the mention or link into the video itself")
    if docs and not options.get("document_title"):
        options["document_title"] = (text.splitlines() or ["Document"])[0][:58]  # LinkedIn asks for a title
    if not docs:
        options.pop("document_title", None)
    post = {"account": acc["id"], "kind": kind, "target": target, "expected_name": expected, "text": text,
            "media": media, "options": options}
    from agent_reach import outbox
    outbox.validate({**post, "status": "", "created": "", "result": ""})
    return post


def digest(post: dict) -> str:
    return hashlib.sha256(json.dumps(post, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def preview(db, body: dict) -> dict:
    post = normalize(db, body)
    acc = account(db, post["account"])
    warnings = [] if acc["status"] == "ok" else [f"account status is {acc['status']}; run Check first"]
    return {"post": post, "hash": digest(post), "warnings": warnings}


_REHEARSALS: dict = {}  # id -> {"state": running|done, "ok", "result"}; kept in memory, a restart forgets them


def rehearse(db, body: dict, actor: str) -> dict:
    """Walk a post through the network's own screens up to the Post button, then throw it away: nothing goes out.
    Says whether today's screens still match what the sender expects (and tries the file upload for real).
    Takes minutes, so it runs in the background: the answer carries an id for rehearsal_status."""
    post = normalize(db, body)
    acc = account(db, post["account"])
    if acc["status"] != "ok":
        raise Refused(f"account {acc['label']} is not ready ({acc['status']}): press Check on the accounts page first")
    rid = hashlib.sha256(os.urandom(16)).hexdigest()[:20]
    _REHEARSALS[rid] = {"state": "running", "account": acc["id"], "kind": post["kind"]}
    for old in list(_REHEARSALS)[:-50]:
        _REHEARSALS.pop(old, None)

    def run() -> None:
        try:
            out = in_home(acc["id"], "rehearse", {"post": post}, timeout=1500)
        except Exception as exc:  # noqa: BLE001 - e.g. the browser stayed busy
            out = {"ok": False, "error": str(exc)}
        result = str(out.get("result") or out.get("error") or "")
        _REHEARSALS[rid].update(state="done", ok=bool(out.get("ok")), result=result)
        log_db = store.connect()
        try:
            store.log(log_db, actor, "post.rehearse", {"account": acc["id"], "kind": post["kind"], "ok": bool(out.get("ok")), "result": result[:300]})
        finally:
            log_db.close()

    threading.Thread(target=run, daemon=True).start()
    return {"id": rid, **_REHEARSALS[rid]}


def rehearsal_status(rid: str) -> dict:
    if rid not in _REHEARSALS:
        raise Refused("no such rehearsal (the publisher restarted, or it is too old): start it again")
    return {"id": rid, **_REHEARSALS[rid]}


def look(db, account_id: str, body: dict, actor: str) -> dict:
    """Developer's eyes for building a sender (only with PUBLISHER_DEV=1): open a page of the account's network and
    run the given steps. Not reachable from the app."""
    if os.environ.get("PUBLISHER_DEV") != "1":
        raise Refused("the look tool is switched off (PUBLISHER_DEV)")
    acc = account(db, account_id)
    out = in_home(account_id, "look", body, timeout=600)
    store.log(db, actor, "dev.look", {"account": acc["id"], "url": str(body.get("url"))[:200], "ok": bool(out.get("ok"))})
    return out


def enqueue(db, body: dict, actor: str) -> dict:
    post = normalize(db, body)
    if body.get("confirm") != digest(post):
        raise Refused("this content was not confirmed as previewed: preview it again and confirm the new version")
    author = (body.get("author") or "").strip()
    if not author:
        raise Refused("author is required")
    acc = account(db, post["account"])
    if acc["status"] in ("needs-credentials", "needs-login", "paused", "new"):
        raise Refused(f"account {acc['label']} is not ready ({acc['status']}): set it up on the accounts page and press Check")
    if acc["route"] == "browser" and not acc["proxy"]:
        raise Refused("this browser account has no proxy; it never posts from the server's own address")
    due, status = time.time(), "queued"
    if body.get("at"):
        import datetime as dt
        due = dt.datetime.fromisoformat(str(body["at"]).replace("Z", "+00:00")).timestamp()
    action = NETWORKS[acc["network"]]["kinds"][post["kind"]].get("action")
    if action:  # never at a chosen time: the next free slot of the account; 'ask' waits for a person's approval
        from . import actions
        actions.refuse_repeat(db, post)
        due = actions.next_slot(db, acc["id"], acc["network"])
        status = "proposed" if actions.level(acc, action) == "ask" else "queued"
    # app metadata, outside the confirmed content: tags, the group of per-network variants, the inbox item answered
    meta = {"tags": [str(t).strip()[:40] for t in (body.get("tags") or []) if str(t).strip()][:10],
            "group": str(body.get("group") or "")[:40], "inbox": str(body.get("inbox") or "")[:200],
            **({"why": str(body["why"])[:300]} if body.get("why") else {})}  # why an agent wants to follow someone
    cur = db.execute("INSERT INTO posts(account, payload, hash, author, due, created, meta, status) VALUES (?,?,?,?,?,?,?,?)",
                     (acc["id"], json.dumps(post, ensure_ascii=False), digest(post), author, due, time.time(),
                      json.dumps(meta, ensure_ascii=False), status))
    store.log(db, actor, "post.queue", {"id": cur.lastrowid, "author": author, "account": acc["id"], "kind": post["kind"],
                                        "hash": digest(post), "due": due, "status": status})
    return get_post(db, cur.lastrowid)


def get_post(db, post_id: int) -> dict:
    row = db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
    if not row:
        raise Refused(f"no post {post_id}")
    return {**dict(row), "payload": json.loads(row["payload"])}


def cancel(db, post_id: int, actor: str) -> dict:
    n = db.execute("UPDATE posts SET status='cancelled', finished=? WHERE id=? AND status IN ('queued','proposed')", (time.time(), post_id)).rowcount
    if not n:
        raise Refused("only a queued post (or a proposed follow) can be cancelled")
    store.log(db, actor, "post.cancel", {"id": post_id})
    return get_post(db, post_id)


def reschedule(db, post_id: int, body: dict, actor: str) -> dict:
    """Put a post that did not go out (failed or cancelled) back in the queue for a new time; its day starts over.
    Never for sent or unknown posts: those may be out already."""
    import datetime as dt
    post = get_post(db, post_id)
    if post["status"] not in ("failed", "cancelled"):
        raise Refused("only a failed or cancelled post can be scheduled again")
    try:
        due = dt.datetime.fromisoformat(str(body.get("at") or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise Refused("give the new time, like 2026-12-20T12:00:00+01:00") from None
    if due < time.time() - 60:
        raise Refused("the new time is in the past")
    meta = {k: v for k, v in json.loads(post.get("meta") or "{}").items() if k not in ("planned", "tries", "last_error")}
    db.execute("UPDATE posts SET status='queued', due=?, result='', finished=NULL, meta=? WHERE id=? AND status IN ('failed','cancelled')",
               (due, json.dumps(meta, ensure_ascii=False), post_id))
    store.log(db, actor, "post.reschedule", {"id": post_id, "due": due, "was": post["status"]})
    return get_post(db, post_id)


def set_collaborators(db, post_id: int, body: dict, actor: str) -> dict:
    """Change who is invited as a collaborator on a scheduled Instagram post (empty = none), up to the moment it goes out.
    The post goes through the same checks as a new one."""
    post = get_post(db, post_id)
    if post["status"] != "queued":
        raise Refused("only a scheduled post that has not gone out can be changed")
    if not post["payload"]["kind"].startswith("instagram-"):
        raise Refused("collaborators are for Instagram posts only")
    new = normalize(db, {**post["payload"], "options": {**post["payload"]["options"], "collaborators": str(body.get("collaborators") or "")}})
    n = db.execute("UPDATE posts SET payload=?, hash=? WHERE id=? AND status='queued'",
                   (json.dumps(new, ensure_ascii=False), digest(new), post_id)).rowcount
    if not n:
        raise Refused("the post started going out just now; it was not changed")
    store.log(db, actor, "post.collaborators", {"id": post_id, "collaborators": new["options"].get("collaborators", "")})
    return get_post(db, post_id)


def resolve(db, post_id: int, body: dict, actor: str) -> dict:
    """A person looked at the account: an 'unknown' post did go out (sent, maybe with its link) or did not (failed)."""
    outcome, url = body.get("outcome"), str(body.get("url") or "").strip()
    if outcome not in ("sent", "failed"):
        raise Refused("outcome is sent or failed")
    if url and not url.startswith("https://"):
        raise Refused("the link must start with https://")
    note = f"{'went out' if outcome == 'sent' else 'did not go out'}, checked by {actor}"
    n = db.execute("UPDATE posts SET status=?, result=?, url=COALESCE(NULLIF(?, ''), url) WHERE id=? AND status='unknown'",
                   (outcome, f"{note}{': ' + url if url else ''}", url, post_id)).rowcount
    if not n:
        raise Refused("only a post with an unknown outcome can be resolved")
    store.log(db, actor, "post.resolve", {"id": post_id, "outcome": outcome, "url": url})
    if outcome == "sent" and url:
        from . import insights
        insights.mark_sent(db, get_post(db, post_id), f"posted: {url}")
    return get_post(db, post_id)


# ── running ──

# ── one browser at a time ──
# All account browsers share the debugging port and OpenCLI's bridge port, so they take turns. A job holds the browser
# while it runs (and closes it at the end); the live login view holds it while someone looks, at most VIEW_HOLD seconds
# after the last frame. ponytail: one global browser; per-account ports if several must run at once.

VIEW_HOLD = 300
_browser_lock = threading.Lock()
_browser = {"account": None, "until": 0.0, "target": None}


def _claim(account_id: str, seconds: float, wait: float = 1200) -> None:
    end = time.time() + wait
    while True:
        with _browser_lock:
            holder, now = _browser["account"], time.time()
            if holder in (None, account_id) or _browser["until"] < now:
                stale = holder if holder not in (None, account_id) else None
                _browser.update(account=account_id, until=now + seconds)
                break
        if time.time() > end:
            raise Refused(f"the browser is busy with {holder}; try again in a few minutes")
        time.sleep(2)
    if stale:  # someone left a login view open: save that account's cookies and close its browser
        _run_job(stale, "close", {}, 120)
    if holder != account_id:
        _end_leftovers()


def _end_leftovers() -> None:
    """Nobody holds the browser, yet one may still run (a job whose close did not finish). Every browser in this pod is an
    account's own, so whatever is left is ended; otherwise the next account finds the shared port taken and fails."""
    import signal
    homes = f"--user-data-dir={store.data_dir() / 'accounts'}/".encode()
    def left() -> list[int]:
        pids = []
        for f in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                args = f.read_bytes().split(b"\0")
            except OSError:
                continue
            if any(x.startswith(homes) for x in args) and not any(x.startswith(b"--type=") for x in args):
                pids.append(int(f.parent.name))
        return pids
    for pid in left():
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    end = time.time() + 10
    while left() and time.time() < end:
        time.sleep(0.5)
    for pid in left():
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _release(account_id: str) -> None:
    with _browser_lock:
        if _browser["account"] == account_id:
            _browser.update(account=None, until=0.0, target=None)


def in_home(account_id: str, command: str, payload: dict, timeout: float = 120, wait: float = 1200) -> dict:
    """Run one job step in that account's own Agent Reach home; browser accounts take turns for the browser
    (waiting at most `wait` seconds for it)."""
    if account_id.split("-")[0] == "bluesky" or command == "configure":
        return _run_job(account_id, command, payload, timeout)
    _claim(account_id, timeout + 60, wait)
    try:
        return _run_job(account_id, command, payload, timeout)
    finally:
        _release(account_id)


def _run_job(account_id: str, command: str, payload: dict, timeout: float) -> dict:
    if command not in ("configure", "close"):  # a browser never opens through a tunnel that would not leave from home
        from . import proxies
        db = store.connect()
        try:
            problem = proxies.route_problem(db, account_id)
        finally:
            db.close()
        if problem:
            return {"ok": False, "error": problem, "route": True}
    db = store.connect()
    try:
        owner_home = home_of(db, account_id)
        row = db.execute("SELECT via, label, handle FROM accounts WHERE id=?", (account_id,)).fetchone()
        via, about = (row[0], {"label": row[1], "handle": row[2]}) if row else ("", {})
    finally:
        db.close()
    h = home(owner_home)
    h.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "HOME": str(h), "PUBLISHER_ACCOUNT": account_id, "PUBLISHER_DATA": str(store.data_dir()),
           "PUBLISHER_VIA": via or ""}
    with contextlib.suppress(Exception):
        env["PUBLISHER_ACCOUNT_JSON"] = json.dumps({**about, "handle": _ACCOUNTS_CACHE.get(account_id, about.get("handle", ""))})
    try:
        p = subprocess.run([sys.executable, "-m", "agent_reach.publisher.job", command], input=json.dumps(payload),
                           capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"UNKNOWN: the {command} step did not finish in {timeout:.0f} s"}
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "error": (p.stderr or p.stdout).strip()[-600:] or f"exit {p.returncode}"}


#: a post that could not go out at its time (the publisher was down, the browser busy, or an attempt failed before
#: anything was posted) is tried again later the same day, in the team's time zone, and never after that day ends.
#: An attempt whose outcome is unknown (it may be out) is never repeated.
DAY_TZ = "Europe/Prague"
RETRY_MINUTES = (10, 20, 30, 60)  # gaps between attempts; the last one repeats until the day ends
ROUTE_RETRY_MINUTES = 5  # while the account's tunnel is offline


def end_of_day(t: float) -> float:
    """The first moment of the day after the one `t` falls on, in DAY_TZ."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(DAY_TZ)
    day = dt.datetime.fromtimestamp(t, tz).date() + dt.timedelta(days=1)
    return dt.datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()


def _hhmm(t: float) -> str:
    import datetime as dt
    from zoneinfo import ZoneInfo
    return dt.datetime.fromtimestamp(t, ZoneInfo(DAY_TZ)).strftime("%d %b %H:%M")


def _try_later(db, post: dict, meta: dict, why: str, soon: bool = False) -> dict:
    """Queue the post again for later today, or give up when its day is over. `soon`: nothing was opened (the tunnel was
    offline), so it is tried every few minutes and goes out shortly after the tunnel is back."""
    planned = meta.get("planned", post["due"])
    tries = int(meta.get("tries", 0)) + 1
    nxt = time.time() + 60 * (ROUTE_RETRY_MINUTES if soon else RETRY_MINUTES[min(tries, len(RETRY_MINUTES)) - 1])
    meta = {**meta, "planned": planned, "tries": tries, "last_error": why[:300]}
    if nxt >= end_of_day(planned):
        db.execute("UPDATE posts SET status='failed', result=?, finished=?, meta=? WHERE id=?",
                   (f"not sent: its day ended after {tries} attempt{'s' if tries > 1 else ''} (planned {_hhmm(planned)}); last: {why}",
                    time.time(), json.dumps(meta, ensure_ascii=False), post["id"]))
        store.log(db, "publisher", "post.failed", {"id": post["id"], "tries": tries, "why": why[:300]})
    else:
        db.execute("UPDATE posts SET status='queued', due=?, result=?, meta=? WHERE id=?",
                   (nxt, f"attempt {tries} did not go out ({why}); next try {_hhmm(nxt)} (planned {_hhmm(planned)})",
                    json.dumps(meta, ensure_ascii=False), post["id"]))
        store.log(db, "publisher", "post.retry", {"id": post["id"], "tries": tries, "next": nxt, "why": why[:300]})
    return get_post(db, post["id"])


def run_due(db, now=None) -> dict | None:
    """Publish the oldest due post, one at a time (human pace is enforced inside the job). A post that could not go
    out is tried again later the same day (see RETRY_MINUTES), never on a later day."""
    now = time.time() if now is None else now
    row = db.execute("SELECT id FROM posts WHERE status='queued' AND due<=? ORDER BY due, id LIMIT 1", (now,)).fetchone()
    if not row:
        return None
    if not db.execute("UPDATE posts SET status='running' WHERE id=? AND status='queued'", (row["id"],)).rowcount:
        return None
    post = get_post(db, row["id"])
    meta = json.loads(post.get("meta") or "{}")
    end = end_of_day(meta.get("planned", post["due"]))
    if time.time() >= end:  # e.g. the publisher was down past midnight
        return _try_later(db, post, meta, "the publisher could not start it that day")
    try:  # waits for the browser at most 20 minutes, and never past the end of the day
        out = in_home(post["account"], "publish", {"post": post["payload"]}, timeout=1800, wait=min(1200, end - time.time()))
    except Refused as exc:  # the browser stayed busy: nothing was started
        return _try_later(db, post, meta, str(exc))
    err = str(out.get("error") or "")
    # 'unknown' = it may be out: never repeated, a person looks; a plain failure stopped before anything was posted
    status = "sent" if out.get("ok") else "unknown" if err.startswith("UNKNOWN") or "Traceback" in err else "failed"
    if status == "failed":
        return _try_later(db, post, meta, err or "failed", soon=bool(out.get("route")))
    db.execute("UPDATE posts SET status=?, result=?, finished=? WHERE id=?",
               (status, out.get("result") or out.get("error") or "", time.time(), row["id"]))
    store.log(db, "publisher", f"post.{status}", {"id": row["id"], **out})
    if status == "sent" and not NETWORKS[account(db, post["account"])["network"]]["kinds"][post["payload"]["kind"]].get("action"):
        from . import insights
        insights.mark_sent(db, get_post(db, row["id"]), str(out.get("result") or ""))
    return get_post(db, row["id"])


# ── live login view: a person logs in to a browser account through the app (they type; the agent never does) ──

_ACCOUNTS_CACHE: dict = {}  # account id -> handle, for the browser check
KEYS = {"Enter": 13, "Tab": 9, "Backspace": 8, "Escape": 27, "ArrowDown": 40, "ArrowUp": 38, "ArrowLeft": 37, "ArrowRight": 39,
        "Delete": 46, "Home": 36, "End": 35, "PageUp": 33, "PageDown": 34}
HOSTS = {"twitter": ("x.com", "twitter.com"), "facebook": ("facebook.com",), "facebookpage": ("facebook.com",),
         "instagram": ("instagram.com",), "linkedin": ("linkedin.com",), "linkedinpage": ("linkedin.com",)}


def _view_account(db, account_id: str) -> dict:
    acc = account(db, account_id)
    if acc["route"] != "browser":
        raise Refused("only browser accounts log in through the view")
    _ACCOUNTS_CACHE[account_id] = acc["handle"]
    return acc


def _holding(account_id: str) -> str:
    with _browser_lock:
        if _browser["account"] != account_id or not _browser["target"]:
            raise Refused("the login view is not open (it closes after 5 minutes without a look)")
        _browser["until"] = time.time() + VIEW_HOLD
        return _browser["target"]


def view_start(db, account_id: str, actor: str) -> dict:
    _view_account(db, account_id)
    t0 = time.time()
    _claim(account_id, VIEW_HOLD, wait=30)
    t1 = time.time()
    out = _run_job(account_id, "open", {}, 120)
    if not out.get("ok"):
        _release(account_id)
        raise Refused(out.get("error") or "the browser did not open")
    with _browser_lock:
        _browser["target"] = out["result"]
    store.log(db, actor, "view.start", {"account": account_id, "waited_s": round(t1 - t0, 1), "opened_s": round(time.time() - t1, 1)})
    return {"ok": True}


def _cdp(method: str, params: dict, target: str):
    from agent_reach.runtime import cdp
    return cdp.call(method, params, target_id=target)


def _follow_popup(account_id: str, target: str) -> str:
    """A login that opens a window (captcha, 'continue with') is shown instead of the page that opened it."""
    infos = (_cdp("Target.getTargets", {}, None) or {}).get("targetInfos", [])
    pages = {t["targetId"] for t in infos if t.get("type") == "page"}
    child = [t["targetId"] for t in infos if t.get("type") == "page" and t.get("openerId") == target]
    new = child[-1] if child else target if target in pages else next(iter(pages), target)
    if new != target:
        with _browser_lock:
            if _browser["account"] == account_id:
                _browser["target"] = new
    return new


# The view streams: Chromium pushes a JPEG over one kept connection whenever the page changes (Page.startScreencast),
# the app long-polls for a frame newer than the one it has. Inputs go over the same connection.
_stream = {"target": None, "live": None, "frame": None, "seq": 0, "meta": {}, "url": ""}
_stream_cond = threading.Condition()
STREAM = {"format": "jpeg", "quality": 60, "maxWidth": 1280, "maxHeight": 900, "everyNthFrame": 1}


def _on_event(live, method: str, params: dict) -> None:
    if method == "Page.screencastFrame":
        live.send("Page.screencastFrameAck", {"sessionId": params.get("sessionId")})
        with _stream_cond:
            if _stream["live"] is live:
                _stream.update(frame=params.get("data"), meta=params.get("metadata") or {}, seq=_stream["seq"] + 1)
                _stream_cond.notify_all()
    elif method == "Page.frameNavigated" and not (params.get("frame") or {}).get("parentId"):
        with _stream_cond:
            if _stream["live"] is live:
                _stream["url"] = (params.get("frame") or {}).get("url", "")


def _live(target: str):
    """The stream for `target`, started (or restarted, after a popup or a dropped connection) when needed."""
    from agent_reach.runtime import cdp
    with _stream_cond:
        live = _stream["live"]
        if live and not live.closed and _stream["target"] == target:
            return live
        if live:
            live.close()
        box = {}
        live = cdp.Live(target, lambda m, p: _on_event(box["live"], m, p))
        box["live"] = live
        _stream.update(target=target, live=live, frame=None, meta={})
    live.send("Page.enable")
    live.send("Page.startScreencast", STREAM)
    return live


def _stop_stream() -> None:
    with _stream_cond:
        if _stream["live"]:
            _stream["live"].close()
        _stream.update(target=None, live=None, frame=None, meta={}, url="")
        _stream_cond.notify_all()


def view_frame(db, account_id: str, body: dict | None = None) -> dict:
    """The newest picture; with {"since": n} wait up to 2.5 s for one newer than n ({"same": true} if none came)."""
    target = _follow_popup(account_id, _holding(account_id))
    _live(target)
    since = int((body or {}).get("since") or 0)
    with _stream_cond:
        _stream_cond.wait_for(lambda: _stream["frame"] and _stream["seq"] > since, timeout=2.5 if since else 8)
        frame, seq, meta, url = _stream["frame"], _stream["seq"], _stream["meta"], _stream["url"]
    if not frame:
        raise Refused("no picture from the browser yet (still loading?)")
    if since and seq <= since:
        return {"same": True, "seq": seq}
    # the picture is scaled to at most 1280 px; clicks come back in page pixels (CSS width/height of the page)
    return {"image": frame, "seq": seq, "width": meta.get("deviceWidth", 0), "height": meta.get("deviceHeight", 0), "url": url}


def view_input(db, account_id: str, body: dict) -> dict:
    """Clicks, typed text and a few keys from the person looking at the view. Typed text is never logged."""
    target, kind = _holding(account_id), body.get("type")
    live = _live(target)  # the kept connection: no new connection per keystroke
    if kind == "click":
        x, y = float(body["x"]), float(body["y"])
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            live.send("Input.dispatchMouseEvent", {"type": t, "x": x, "y": y, "button": "left", "clickCount": 0 if t == "mouseMoved" else 1})
    elif kind == "text":
        live.send("Input.insertText", {"text": str(body.get("text", ""))[:500]})
    elif kind == "key" and body.get("key") in KEYS:
        k = body["key"]
        for t in ("keyDown", "keyUp"):
            live.send("Input.dispatchKeyEvent", {"type": t, "key": k, "code": k, "windowsVirtualKeyCode": KEYS[k]})
    elif kind == "scroll":
        live.send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": float(body.get("x", 200)), "y": float(body.get("y", 300)),
                                               "deltaX": 0, "deltaY": max(-2000.0, min(2000.0, float(body.get("dy", 400))))})
    elif kind == "goto":
        acc = account(db, account_id)
        host = (urlsplit(str(body.get("url", ""))).hostname or "").lower()
        if not any(host == d or host.endswith("." + d) for d in HOSTS[acc["network"]]):
            raise Refused(f"the view only opens {', '.join(HOSTS[acc['network']])}")
        _cdp("Page.navigate", {"url": body["url"]}, target)
    else:
        raise Refused("unknown input")
    return {"ok": True}


def view_stop(db, account_id: str, actor: str) -> dict:
    """Done: the login is saved and the browser closed in the background, then checked; the person does not wait."""
    _view_account(db, account_id)
    with _browser_lock:
        mine = _browser["account"] == account_id
    db.execute("UPDATE accounts SET status='checking' WHERE id=?", (account_id,))
    store.log(db, actor, "view.stop", {"account": account_id})

    def finish():
        bg = store.connect()
        try:
            if mine:
                _stop_stream()
                _run_job(account_id, "close", {}, 120)  # saves the session
                _release(account_id)
            check_account(bg, account_id, actor)
        except Exception as exc:  # noqa: BLE001
            bg.execute("UPDATE accounts SET status='needs-login' WHERE id=? AND status='checking'", (account_id,))
            store.log(bg, actor, "view.stop.error", {"account": account_id, "error": str(exc)[:300]})
        finally:
            with contextlib.suppress(Exception):
                bg.close()

    threading.Thread(target=finish, daemon=True).start()
    return {"ok": True, "result": "saving the login; the check runs in the background"}
