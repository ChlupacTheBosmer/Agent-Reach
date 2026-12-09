"""One publisher step, run as its own process with HOME = the account's home (see core.in_home).

    python -m agent_reach.publisher.job configure|check|publish   (JSON on stdin, one JSON line on stdout)
"""
from __future__ import annotations

import contextlib
import json
import re
import time
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

CONFIG_KEYS = ("proxy", "browser_locale", "browser_timezone", "browser_platform", "bluesky_handle", "bluesky_app_password")
MAX_MEDIA = 1024 * 1024 * 1024  # the app stores videos and documents as files, up to 1 GB


def configure(payload: dict) -> dict:
    from agent_reach.config import Config
    cfg = Config()
    for key, value in payload.items():
        if key not in CONFIG_KEYS:
            raise SystemExit(f"not a setting: {key}")
        cfg.set(key, value)
    return {"ok": True, "result": f"saved {', '.join(sorted(payload))}"}


LOGIN_URL = {"twitter": "https://x.com/login", "facebook": "https://www.facebook.com/",
             "facebookpage": "https://www.facebook.com/", "instagram": "https://www.instagram.com/accounts/login/",
             "linkedin": "https://www.linkedin.com/login", "linkedinpage": "https://www.linkedin.com/login"}
PASSWORD_FIELD = "!!document.querySelector('input[type=password]')"


BUSINESS_SUITE = "https://business.facebook.com/latest/home"


def network() -> str:
    return os.environ.get("PUBLISHER_ACCOUNT", "").split("-")[0]


def setup_home() -> None:
    """Point this account home at the one shared copy of the tools (PUBLISHER_TOOLS): OpenCLI, the CloakBrowser
    launcher and binary, the OpenCLI extension. The profile, cookies, proxy and pacing stay this account's own."""
    shared = os.environ.get("PUBLISHER_TOOLS")
    if not shared:
        return
    shared, ar = Path(shared), Path.home() / ".agent-reach"
    (ar / "browser").mkdir(parents=True, exist_ok=True)
    for link, target in ((ar / "tools", shared / "tools"), (ar / "cloak-binaries", shared / "cloak-binaries"),
                         (ar / "browser" / "extension", shared / "extension")):
        if not link.exists() and target.exists():
            link.symlink_to(target)
    _drop_stale_profile_lock(ar / "browser" / "profile")
    exe = next(iter(sorted((shared / "cloak-binaries").glob("chromium-*/chrome"))
                    + sorted((shared / "cloak-binaries").glob("chromium-*/Chromium.app/Contents/MacOS/Chromium"))), None)
    from agent_reach.runtime import browser
    if exe and browser._load_state().get("executable") != str(exe):
        browser.update_state(backend="cloakbrowser", profile_backend="cloakbrowser", executable=str(exe),
                             launcher_python=str(shared / "tools" / "cloakbrowser" / "venv" / "bin" / "python"))


def _drop_stale_profile_lock(profile: Path) -> None:
    """Chromium's SingletonLock names "<host>-<pid>". A pod restart leaves one naming the old pod, and Chromium then
    refuses the profile ("in use on another computer"). Only one browser runs per pod, so a lock from another host is stale."""
    import socket
    lock = profile / "SingletonLock"
    try:
        owner = os.readlink(lock)
    except OSError:
        return
    if owner.rsplit("-", 1)[0] != socket.gethostname():
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            with contextlib.suppress(OSError):
                (profile / name).unlink()


def open_view(payload: dict) -> dict:
    """Open the account's browser (headless, through its proxy) on the login page; the server streams it."""
    from agent_reach.runtime import browser, cdp
    browser.ensure_running()
    url = payload.get("url") or (BUSINESS_SUITE if os.environ.get("PUBLISHER_VIA") else LOGIN_URL[network()])
    target = (cdp.call("Target.createTarget", {"url": "about:blank"}) or {}).get("targetId")
    if not target:
        raise SystemExit("could not open a page in the account's browser")
    import time
    time.sleep(1.0)  # let the launcher attach (it answers the proxy's login), then load the page
    # the window keeps CloakBrowser's size (a maximised 1080p screen): resizing only the outer window gave sites a
    # 1280 px window holding a 1920 px page, which no real browser shows
    cdp.call("Page.navigate", {"url": url}, target_id=target)
    browser.touch()
    return {"ok": True, "result": target}


def close_browser(_payload: dict | None = None) -> dict:
    from agent_reach.runtime import browser
    if browser.is_running():
        browser.save_session()
        browser.stop()
    return {"ok": True, "result": "closed"}


def _business_suite_check(acc: dict) -> dict:
    """A Business Suite account: the Facebook login opens Business Suite and it lists this Page or Instagram account."""
    from agent_reach import outbox
    want = acc.get("handle") if network() == "instagram" else acc.get("label")
    tab = outbox.Tab(BUSINESS_SUITE, "facebook")
    try:
        tab.wait("document.readyState === 'complete'", 30)
        time.sleep(8)
        if tab.js(PASSWORD_FIELD) or "business.facebook.com" not in (tab.js("location.host") or ""):
            return {"ok": False, "error": "the Facebook login is not signed in to Meta Business Suite: log in on that Facebook account"}
        seen = tab.js("(document.body.innerText || '').replace(/\\s+/g, ' ')") or ""
        if not want or want.lower() not in seen.lower():
            return {"ok": False, "error": f"Meta Business Suite does not list {want!r} for this Facebook login"}
        return {"ok": True, "result": f"Meta Business Suite lists {want}"}
    finally:
        tab.failed = False
        tab.close()


def _browser_check() -> dict:
    from agent_reach import outbox
    net = network()
    acc = json.loads(os.environ.get("PUBLISHER_ACCOUNT_JSON") or "{}")
    if os.environ.get("PUBLISHER_VIA"):
        return _business_suite_check(acc)
    url = {"twitter": "https://x.com/home", "facebook": "https://www.facebook.com/", "instagram": "https://www.instagram.com/",
           "linkedin": "https://www.linkedin.com/feed/", "linkedinpage": "https://www.linkedin.com/feed/",
           "facebookpage": f"https://www.facebook.com/{acc.get('handle', '')}"}[net]
    tab = outbox.Tab(url, net.replace("page", ""))
    try:
        tab.wait("document.readyState === 'complete'", 30)
        time.sleep(4)
        if tab.js(PASSWORD_FIELD) or tab.js(r"/\/(login|authwall|checkpoint|accounts\/login)/.test(location.pathname)"):
            return {"ok": False, "error": "not logged in: open the login view and log in"}
        if net == "linkedinpage":  # the person's login must be an admin of the page: its admin view opens
            tab.js(f"location.href = {json.dumps('https://www.linkedin.com/company/' + acc.get('handle', '') + '/')}")
            time.sleep(10)  # an admin lands on the admin view by itself
            if "/admin" not in (tab.js("location.href") or ""):
                return {"ok": False, "error": f"this LinkedIn login is not an admin of linkedin.com/company/{acc.get('handle', '')}"}
            return {"ok": True, "result": f"admin of linkedin.com/company/{acc.get('handle', '')}"}
        if net == "facebookpage":
            if tab.js(outbox.SWITCH_PROMPT):
                return {"ok": False, "error": "logged in as a person: in the login view open the Page and press Switch"}
            if tab.js(outbox.BLOCKING_DIALOG):
                return {"ok": False, "error": "Facebook shows a welcome dialog: answer it in the login view"}
            return ({"ok": True, "result": "acting as the Page"} if tab.js(f"!!({outbox.PAGE_PROMPT})")
                    else {"ok": False, "error": "the Page's own composer is missing: is this login a Page manager?"})
        if net == "instagram":
            me = (tab.js(outbox.IG_ME) or "").lower()
            want = (acc.get("handle") or "").lower()
            if not me:
                return {"ok": False, "error": "not logged in (or Instagram asks about cookies): open the login view"}
            found = re.search(r"/([\w.]+)/", me)
            if not want and found:  # no handle given: the logged-in one becomes the account's handle
                return {"ok": True, "result": f"logged in as @{found.group(1)}", "handle": found.group(1)}
            return {"ok": True, "result": f"logged in as @{want}"} if f"/{want}/" in me else \
                {"ok": False, "error": f"logged in, but not as @{want} ({me[:40]!r})"}
        if net == "twitter":
            me = (tab.js("(document.querySelector('[data-testid=SideNav_AccountSwitcher_Button]') || {}).innerText || ''") or "").lower()
            want = (acc.get("handle") or "").lower()
            if not me:
                return {"ok": False, "error": "not logged in: open the login view and log in"}
            found = re.search(r"@(\w+)", me)
            if not want and found:
                return {"ok": True, "result": f"logged in as @{found.group(1)}", "handle": found.group(1)}
            return {"ok": True, "result": f"logged in as @{want}"} if f"@{want}" in me else \
                {"ok": False, "error": f"logged in, but not as @{want}"}
        if net == "linkedin" and not acc.get("handle"):  # /in/me/ redirects to the member's own profile address
            tab.js("location.href = 'https://www.linkedin.com/in/me/'")
            for _ in range(15):
                time.sleep(1.5)
                found = re.search(r"linkedin\.com/in/([^/?#]+)", tab.js("location.href") or "")
                if found and found.group(1) != "me":
                    return {"ok": True, "result": f"logged in as {found.group(1)}", "handle": found.group(1)}
        return {"ok": True, "result": "logged in"}
    finally:
        tab.close()


def check(_payload: dict) -> dict:
    net = network()
    if net != "bluesky":
        return _browser_check()
    if net == "bluesky":
        from agent_reach import outbox
        from agent_reach.config import Config
        cfg = Config(read_only=True)
        if not cfg.get("bluesky_handle") or not cfg.get("bluesky_app_password"):
            return {"ok": False, "error": "no app password yet: create one in Bluesky (Settings > Privacy and security > "
                                          "App passwords, tick direct messages) and enter it on the accounts page"}
        sess = outbox._bsky_session()
        return {"ok": True, "result": f"logged in as @{sess['handle']}", "handle": sess["handle"]}
    return {"ok": False, "error": f"no check for {net}"}


EXT = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "video/mp4": ".mp4", "application/pdf": ".pdf"}


def _download(media: list, folder: Path) -> list:
    out = []
    for i, m in enumerate(media):
        req = urllib.request.Request(m["url"], headers={"User-Agent": "v4air-publisher"})
        with urllib.request.urlopen(req, timeout=120) as r:
            mime = r.headers.get_content_type()
            path = folder / f"media-{i + 1}{EXT.get(mime, '.jpg')}"
            size = 0
            with open(path, "wb") as f:  # straight to disk: a video never sits in memory
                while chunk := r.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_MEDIA:
                        raise SystemExit(f"media {i + 1} is over 1 GB")
                    f.write(chunk)
        out.append({"path": str(path), "alt": m.get("alt") or "", "mime": mime})
    return out


def groups(_payload: dict) -> dict:
    from agent_reach.backends.opencli import opencli_call
    rows = opencli_call("facebook", ["groups", "--limit", "60"], timeout=120)
    rows = rows if isinstance(rows, list) else rows.get("data", []) if isinstance(rows, dict) else []
    return {"ok": True, "result": [{"name": r.get("name", ""), "url": r.get("url", "")} for r in rows
                                   if r.get("url", "").startswith("https://www.facebook.com/groups/")]}


def _rows(out) -> list:
    return out if isinstance(out, list) else out.get("data", []) if isinstance(out, dict) else []


def people(payload: dict) -> dict:
    from agent_reach.backends.opencli import opencli_call
    if not payload.get("query", "").strip():
        raise SystemExit("people search needs a query")
    rows = _rows(opencli_call("linkedin", ["people-search", payload["query"], "--limit", str(min(payload.get("limit") or 5, 10))], timeout=180))
    return {"ok": True, "result": [{k: r.get(k, "") for k in ("name", "headline", "location", "profile_url")} for r in rows]}


def connections(payload: dict) -> dict:
    from agent_reach.backends.opencli import opencli_call
    rows = _rows(opencli_call("linkedin", ["connections", "--limit", str(payload.get("limit") or 40)], timeout=180))
    return {"ok": True, "result": [{k: r.get(k, "") for k in ("name", "public_id", "connected_at", "url")} for r in rows]}


LOOK_JS = """(() => { const seen = (e) => e.offsetParent !== null;
  const t = [...document.querySelectorAll('button, [role=button], [role=menuitem], [role=tab], a, label, input[type=checkbox]')].filter(seen)
    .map(e => (e.innerText || e.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ')).filter(x => x && x.length < 70);
  const d = document.querySelector('[role=dialog]');
  const main = document.querySelector('main');
  const acts = [...document.querySelectorAll('button, [role=button], a, [role=menuitem]')].filter(seen).map(e => ({
      text: (e.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 40), aria: (e.getAttribute('aria-label') || '').slice(0, 70),
      tag: e.tagName, main: !!(main && main.contains(e)), y: Math.round(e.getBoundingClientRect().top)}))
    .filter(a => /^(more|follow|message|connect|pending|invite|withdraw)/i.test(a.text || a.aria)).slice(0, 25);
  return {url: location.href, title: document.title, labels: [...new Set(t)].slice(0, 140), acts, dialog: d ? d.innerText.slice(0, 1500) : ''}; })()"""


def page_look(payload: dict) -> dict:
    """What a LinkedIn company page's admin screen shows (labels of the visible controls), after opening the named
    controls one by one. For building the page-invitation flow; it refuses any control that sends or confirms."""
    from agent_reach import outbox
    query = str(payload.get("query") or "")
    person = query.startswith("in/")          # "in/<profile>" looks at a person's profile instead (why is there no Connect button?)
    slug = re.sub(r"[^A-Za-z0-9_%-]", "", query[3:] if person else query)
    if not slug:
        raise SystemExit("which company page?")
    tab = outbox.Tab(f"https://www.linkedin.com/in/{slug}/" if person else f"https://www.linkedin.com/company/{slug}/admin/", "linkedin")
    try:
        time.sleep(8)
        steps = [tab.js(LOOK_JS)]
        for text in (payload.get("clicks") or [])[:4]:
            if re.search(r"^invite \d|^send|^post|delete|remove|^confirm|^done", str(text), re.I):
                raise SystemExit(f"refusing to press {text!r}")
            hit = tab.click("[...document.querySelectorAll('button, [role=button], [role=menuitem], a')].find(e => e.offsetParent !== null && "
                            f"(e.innerText || e.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ') === {json.dumps(str(text))})")
            time.sleep(5)
            steps.append({"clicked": text, "found": bool(hit), **(tab.js(LOOK_JS) or {})})
        return {"ok": True, "result": steps}
    finally:
        tab.close()


def collect(payload: dict) -> dict:
    from . import collect as c
    return c.run(payload)


def _first_comment(post: dict, result: str, send: bool = True) -> str:
    """The first comment under our own new post. Bluesky / X: a reply to the post's link. Instagram, Facebook,
    LinkedIn: the newest post on the account's own page, which must show the text just posted."""
    from agent_reach import outbox
    text = post["options"]["first_comment"]
    site = post["kind"].split("-")[0]
    try:
        if site in ("instagram", "facebook", "linkedin"):
            return " + first comment " + outbox.own_comment(post, text, send)
        url = result.split("posted: ", 1)[1].split()[0] if "posted: " in result else ""
        if site == "twitter":
            m = re.search(r"https://(?:x|twitter)\.com/[^\s\"']+/status/\d+", result)
            url = m.group(0) if m else ""
        if not send:
            return " + first comment (rehearsed on the networks' side only when the post is real)"
        if not url.startswith("https://"):
            return " (first comment not sent: the post's link is unknown)"
        kind = "bluesky-reply" if site == "bluesky" else "twitter-reply"
        d = {"kind": kind, "target": url, "expected_name": post["expected_name"], "text": text,
             "media": [], "status": "approved", "created": "", "result": ""}
        return " + first comment " + outbox.SENDERS[kind](d, True)
    except SystemExit as exc:
        return f" (first comment failed: {exc})"


def publish(payload: dict, send: bool = True) -> dict:
    from agent_reach import outbox
    from agent_reach.runtime import pacing
    post = payload["post"]
    d = {**post, "status": "approved", "created": "", "result": ""}
    outbox.validate(d)
    if post["kind"].startswith("bluesky"):
        from agent_reach.config import Config
        cfg = Config(read_only=True)
        if not cfg.get("bluesky_handle") or not cfg.get("bluesky_app_password"):
            raise SystemExit("this Bluesky account has no app password yet: enter it on the accounts page")
    # follows have their own budget (the queue already spaces them, see actions.py); posts keep theirs
    follow = post["kind"].endswith("-follow")
    site = post["kind"].split("-")[0] + (":follow" if follow else ":write")
    gap, extra, cap = (300, 120, 30) if follow else outbox.WRITE_LIMITS[site]
    pacing.LIMITS.setdefault(site, (gap, extra, cap))
    with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp:
        d["media"] = _download(post.get("media") or [], Path(tmp))
        if (post.get("options") or {}).get("cover"):
            (Path(tmp) / "cover").mkdir()
            d["cover_path"] = _download([{"url": post["options"]["cover"]}], Path(tmp) / "cover")[0]["path"]
        if send:
            pacing.before(site)  # this account's write budget: a few a day, never a burst
        sender = outbox.business_suite if os.environ.get("PUBLISHER_VIA") == "business-suite" else outbox.SENDERS[post["kind"]]
        result = sender(d, send)
        if (post.get("options") or {}).get("first_comment"):
            result += _first_comment(post, result, send)
        return {"ok": True, "result": result}


def search(payload: dict) -> dict:
    """Instagram profiles for a query: one profile for an @handle, else the authors of the keyword results
    (each hit is one paced page view)."""
    from agent_reach.channels.instagram import InstagramChannel
    ch, q, limit = InstagramChannel(), payload["query"], int(payload.get("limit") or 5)
    if q.startswith("@"):
        items = ch._page_profile(username=q[1:], timeout=120)
        return {"ok": True, "result": [{"handle": i["author"], "name": i.get("title") or "", "bio": (i.get("raw") or {}).get("bio", "")[:300],
                                         "followers": (i.get("raw") or {}).get("followers", ""), "url": i["url"]} for i in items]}
    seen, out = set(), []
    for i in ch._page_search(query=q, limit=limit, timeout=300):
        if i.get("author") and i["author"].lower() not in seen:
            seen.add(i["author"].lower())
            out.append({"handle": i["author"], "name": "", "bio": "", "found_in": i["url"], "post": (i.get("text") or "")[:200],
                        "url": f"https://www.instagram.com/{i['author']}/"})
    return {"ok": True, "result": out}


def rehearse(payload: dict) -> dict:
    """The same steps as publish, stopping before the button that sends: the draft is thrown away."""
    return publish(payload, send=False)


def look(payload: dict) -> dict:
    """Developer tool (PUBLISHER_DEV=1 on the server): open a page in the account's browser and run steps:
    {"js": expr} | {"click": expr} | {"upload": [expr, [urls]]} | {"type": text} | {"key": name} | {"sleep": s} |
    {"shot": name}. Results come back in order; screenshots land in ~/looks/<name>.jpg."""
    from agent_reach import outbox
    url = str(payload.get("url") or "")
    tab = outbox.Tab(url, network().replace("page", ""))
    out = []
    try:
        with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp:
            for step in payload.get("steps") or []:
                (name, arg), = step.items()
                try:
                    out.append(_look_step(tab, name, arg, Path(tmp)))
                except SystemExit as exc:  # one step failing still shows what the others saw
                    out.append(f"FAILED: {exc}")
        return {"ok": True, "result": out}
    finally:
        tab.failed = False  # a look that stops half way is not a failed post: no failure picture
        tab.close()


def _look_step(tab, name: str, arg, tmp: Path):
    if name == "js":
        return tab.js(arg)
    if name == "click":
        return tab.click(arg)
    if name == "drag":
        return tab.drag(arg[0], arg[1])
    if name == "upload":
        files = _download([{"url": u} for u in arg[1]], tmp)
        tab.upload(arg[0], [f["path"] for f in files])
        return "uploaded"
    if name == "choose":
        files = _download([{"url": u} for u in arg[1]], tmp)
        tab.choose(arg[0], [f["path"] for f in files])
        return "chosen"
    if name == "type":
        tab.type_lines(arg, newline_shift=False)
    elif name == "key":
        tab.key(arg)
    elif name == "sleep":
        time.sleep(float(arg))
    elif name == "shot":
        (Path.home() / "looks").mkdir(exist_ok=True)
        tab.shot(Path.home() / "looks" / f"{re.sub(r'[^A-Za-z0-9_-]', '', str(arg))}.jpg")
    return name


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    payload = json.loads(sys.stdin.read() or "{}")
    step = {"configure": configure, "check": check, "publish": publish, "groups": groups,
            "open": open_view, "close": close_browser, "collect": collect,
            "people": people, "connections": connections, "page_look": page_look,
            "rehearse": rehearse, "look": look, "search": search}.get(command)
    browser_step = network() not in ("bluesky", "") and command in ("check", "publish", "groups", "collect", "people", "connections", "page_look", "rehearse", "look", "search")
    try:
        if network() not in ("bluesky", ""):
            setup_home()
        out = step(payload) if step else {"ok": False, "error": f"unknown command {command!r}"}
    except SystemExit as exc:
        out = {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - report, never crash the queue
        # an unexpected error during publish may come after the post went out
        prefix = "UNKNOWN: " if command == "publish" else ""
        out = {"ok": False, "error": f"{prefix}{type(exc).__name__}: {exc}"[:600]}
    finally:
        if browser_step:  # one browser at a time on the server: close it, keep its cookies
            try:
                close_browser()
            except Exception as exc:  # noqa: BLE001
                print(f"close: {exc}", file=sys.stderr)
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
