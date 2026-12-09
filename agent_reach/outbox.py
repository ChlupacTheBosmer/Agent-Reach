"""Fork: posts and messages that go out only after the user edits and approves the exact text.

    agent-reach-outbox new <kind> --target <url> [--expected-name NAME] [--text TEXT | --text-file FILE]
    agent-reach-outbox list                 drafts with status and hash
    agent-reach-outbox show <draft>         kind, target, expected name, full text and its hash
    agent-reach-outbox check <draft>        dry run on the real page: recipient/group verified, nothing published
    agent-reach-outbox send <draft> --sha <hash>
                                            send it. A Claude Code hook asks the user first and shows the exact text;
                                            the hash proves the text sent is the text approved.

Kinds:
    facebook-group-post   target = group URL; expected-name = group name (checked on the page)
    facebook-message      target = profile URL, /user/<id>/ link or messages/t/<id>; expected-name = person's name
    linkedin-message      target = messaging thread URL; expected-name = name in the thread header (OpenCLI safe-send)
    linkedin-connect      target = profile URL; expected-name = profile name; text = note, max 300 characters
    twitter-post          target = your profile URL (x.com/<you>); expected-name = your handle (checked)
    twitter-reply         target = the post URL; expected-name = its author's handle (checked)
    bluesky-post          target = your profile URL (bsky.app/profile/<you>); expected-name = your handle
    bluesky-reply         target = the post URL; expected-name = its author's handle
    bluesky-message       target = the person's profile URL; expected-name = their handle or display name
                          (Bluesky uses the official API and an app password with direct-message access:
                          `agent-reach configure bluesky-handle`, `agent-reach configure bluesky-app-password`)

Drafts live in ~/.agent-reach/outbox/<id>.md (header, a line '---', then the text). The user edits the text there.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

KINDS = ("facebook-group-post", "facebook-page-post", "facebook-post", "facebook-message", "linkedin-post", "linkedin-page-post",
         "linkedin-message", "linkedin-connect",
         "twitter-post", "twitter-reply", "bluesky-post", "bluesky-reply", "bluesky-message",
         "instagram-post", "instagram-reel",
         "facebook-comment-reply", "instagram-comment-reply", "linkedin-comment-reply",
         "bluesky-follow", "instagram-follow", "instagram-story", "facebook-page-story")
HOSTS = {"facebook": "facebook.com", "linkedin": "linkedin.com", "twitter": "x.com", "bluesky": "bsky.app",
         "instagram": "instagram.com"}
FIELDS = ("kind", "target", "expected_name", "status", "created", "result")
#: write budget per site: minimum gap (s), random extra (s), per day; separate from reads
WRITE_LIMITS = {f"{site}:write": (90, 60, 10) for site in ("facebook", "linkedin", "twitter", "bluesky", "instagram")}


def root() -> Path:
    from agent_reach.runtime import state
    return state.root() / "outbox"


# ── draft files ──

def parse(text: str) -> dict:
    head, sep, body = text.partition("\n---\n")
    if not sep:
        raise ValueError("draft has no '---' line between the header and the text")
    d = {k: "" for k in FIELDS}
    for line in head.splitlines():
        if ":" in line and not line.startswith("#"):
            k, v = line.split(":", 1)
            if k.strip() in FIELDS:
                d[k.strip()] = v.strip()
    d["text"] = body.strip("\n")
    return d


def render(d: dict) -> str:
    head = "\n".join(f"{k}: {d.get(k, '')}" for k in FIELDS)
    return (f"# Edit the text below the --- line, save, then ask the agent to send it.\n{head}\n---\n"
            f"{d['text'].strip()}\n")


def digest(d: dict) -> str:
    """Hash of everything that decides what goes out where."""
    raw = "\x1f".join([d["kind"], d["target"], d["expected_name"], d["text"].strip()])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def path_of(draft: str) -> Path:
    p = Path(draft)
    if not p.is_absolute():
        p = root() / (draft if draft.endswith(".md") else draft + ".md")
    if not p.is_file():
        raise SystemExit(f"no draft {draft} (see `agent-reach-outbox list`)")
    return p


def load(draft: str) -> tuple[Path, dict]:
    p = path_of(draft)
    return p, parse(p.read_text("utf-8"))


def weight(text: str, kind: str) -> int:
    """The length a network counts: X counts every link as 23 characters, whatever its real length."""
    if kind.startswith("twitter"):
        text = re.sub(r"https?://[^\s]+", "x" * 23, text)
    return len(text)


def validate(d: dict) -> None:
    if d["kind"] not in KINDS:
        raise SystemExit(f"unknown kind {d['kind']!r}; one of {', '.join(KINDS)}")
    if not d["text"].strip() and d["kind"] != "linkedin-connect" and not d["kind"].endswith(("-follow", "-story")):  # a connection request may go without a note
        raise SystemExit("the draft has no text")
    if not d["expected_name"]:
        raise SystemExit("expected_name is required: the name the page must show, so nothing goes to the wrong place")
    host = HOSTS[d["kind"].split("-")[0]]
    if host not in d["target"].replace("twitter.com", "x.com"):
        raise SystemExit(f"target must be a {host} URL")
    if d["kind"].startswith(("twitter", "bluesky")) and d["kind"] != "bluesky-message" and weight(d["text"], d["kind"]) > (280 if d["kind"].startswith("twitter") else 300):
        raise SystemExit(f"too long for {d['kind'].split('-')[0]} ({weight(d['text'], d['kind'])} characters)")
    if d["kind"].startswith(("twitter", "linkedin")) and d["text"].lstrip().startswith("-"):
        raise SystemExit("the text must not start with '-' (the posting tool would read it as an option)")
    if d["kind"] == "linkedin-connect" and len(d["text"]) > 300:
        raise SystemExit(f"a LinkedIn connection note is at most 300 characters (this one has {len(d['text'])})")


# ── the browser tab ──

class Tab:
    """One page in the logged-in Agent Reach browser, for the multi-step write flows."""

    def __init__(self, url: str, site: str):
        from agent_reach.runtime import browser, cdp, pacing
        self.cdp = cdp
        pacing.before(site)
        browser.ensure_running()
        self.old, cdp._TIMEOUT = cdp._TIMEOUT, 30
        # blank first: the launcher answers the proxy's login only once it is attached to the new page
        self.id = (cdp.call("Target.createTarget", {"url": "about:blank"}) or {}).get("targetId")
        if not self.id:
            raise SystemExit(f"could not open {url} in the Agent Reach browser")
        time.sleep(1.0)
        cdp.call("Page.navigate", {"url": url}, target_id=self.id)

    def js(self, expression: str):
        res = self.cdp.call("Runtime.evaluate", {"expression": f"JSON.stringify(({expression}))", "returnByValue": True,
                                                 "awaitPromise": True}, target_id=self.id) or {}
        raw = (res.get("result") or {}).get("value")
        return json.loads(raw) if raw else None

    def wait(self, expression: str, seconds: float = 25) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.js(f"!!({expression})"):
                return True
            time.sleep(1.5)
        return False

    def type_lines(self, text: str, *, newline_shift: bool) -> None:
        """Insert text into the focused editor; lines are joined with (Shift+)Enter like a person typing."""
        lines = text.split("\n")
        for i, line in enumerate(lines):
            if line:
                self.cdp.call("Input.insertText", {"text": line}, target_id=self.id)
            if i < len(lines) - 1:
                self.key("Enter", shift=newline_shift)
            time.sleep(0.3)

    def key(self, name: str, shift: bool = False) -> None:
        mods = 8 if shift else 0
        code = {"Enter": 13, "Escape": 27, "Tab": 9, "Backspace": 8}.get(name, 13)
        for kind in ("keyDown", "keyUp"):
            self.cdp.call("Input.dispatchKeyEvent", {"type": kind, "key": name, "code": name, "modifiers": mods,
                                                     "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code},
                          target_id=self.id)

    def click(self, expression: str) -> bool:
        """A real mouse click in the middle of the element `expression` returns (scrolled into view first)."""
        box = self.js(f"(() => {{ const e = ({expression}); if (!e) return null; e.scrollIntoView({{block: 'center'}}); "
                      "const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })()")
        if not box:
            return False
        time.sleep(0.4)
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.cdp.call("Input.dispatchMouseEvent", {"type": kind, "x": box[0], "y": box[1], "button": "left",
                                                       "clickCount": 0 if kind == "mouseMoved" else 1}, target_id=self.id)
            time.sleep(0.08)
        return True

    def drag(self, expression: str, to: str) -> bool:
        """Drag the element `expression` returns to the point [x, y] that `to` returns, with the mouse."""
        a = self.js(f"(() => {{ const e = ({expression}); if (!e) return null; const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; }})()")
        b = self.js(to)
        if not a or not b:
            return False
        self.cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": a[0], "y": a[1]}, target_id=self.id)
        self.cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": a[0], "y": a[1], "button": "left", "buttons": 1, "clickCount": 1}, target_id=self.id)
        for i in range(1, 11):
            x, y = a[0] + (b[0] - a[0]) * i / 10, a[1] + (b[1] - a[1]) * i / 10
            self.cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "left", "buttons": 1}, target_id=self.id)
            time.sleep(0.05)
        self.cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": b[0], "y": b[1], "button": "left", "buttons": 0, "clickCount": 1}, target_id=self.id)
        return True

    def upload(self, expression: str, paths: list, verify: bool = True) -> None:
        """Put local files into the file input that `expression` returns, as a person picking them would.
        verify=False for pages that empty the field as soon as they have read it (Facebook, X): the caller then
        checks that the files show in the editor."""
        def attach(send):  # one connection: the element found by the first command is only valid on it
            oid = ((send("Runtime.evaluate", {"expression": expression}) or {}).get("result") or {}).get("objectId")
            if not oid:
                return "no file field to attach the media to"
            send("DOM.setFileInputFiles", {"files": paths, "objectId": oid})
            n = ((send("Runtime.callFunctionOn", {"objectId": oid, "functionDeclaration": "function () { return this.files ? this.files.length : 0; }",
                                                   "returnByValue": True}) or {}).get("result") or {}).get("value")
            return "" if n == len(paths) or not verify else f"the file field took {n} of {len(paths)} files"
        try:
            problem = self.cdp.session(attach, target_id=self.id)
        except self.cdp.CdpError as exc:
            problem = str(exc)
        if problem is None:
            problem = "the browser did not answer"
        if problem:
            raise SystemExit(f"{problem}; nothing was posted")

    def shot(self, path) -> None:
        """A JPEG of the page, for debugging a step that did not finish (never of typed secrets: posting pages only)."""
        import base64
        data = (self.cdp.call("Page.captureScreenshot", {"format": "jpeg", "quality": 60}, target_id=self.id) or {}).get("data")
        if data:
            Path(path).write_bytes(base64.b64decode(data))

    def choose(self, expression: str, paths: list) -> None:
        """Click the button `expression` returns and answer the file chooser it opens with `paths` (for pages that
        make their file field only at that moment, so there is nothing to attach to beforehand)."""
        def pick(send):
            send("Page.enable")
            send("Page.setInterceptFileChooserDialog", {"enabled": True})
            try:
                box = json.loads(((send("Runtime.evaluate", {"returnByValue": True, "expression":
                    f"JSON.stringify((() => {{ const e = ({expression}); if (!e) return null; e.scrollIntoView({{block: 'center'}}); "
                    "const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })())"}) or {})
                    .get("result") or {}).get("value") or "null")
                if not box:
                    return "no button that opens the file chooser"
                for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                    send("Input.dispatchMouseEvent", {"type": kind, "x": box[0], "y": box[1], "button": "left",
                                                      "clickCount": 0 if kind == "mouseMoved" else 1})
                    time.sleep(0.08)
                for _ in range(20):
                    opened = next((e for e in send.events if e.get("method") == "Page.fileChooserOpened"), None)
                    if opened:
                        send("DOM.setFileInputFiles", {"files": paths, "backendNodeId": opened["params"]["backendNodeId"]})
                        return ""
                    time.sleep(0.5)
                    send("Runtime.evaluate", {"expression": "1"})  # reading an answer also collects waiting events
                return "the file chooser did not open"
            finally:
                send("Page.setInterceptFileChooserDialog", {"enabled": False})
        try:
            problem = self.cdp.session(pick, target_id=self.id)
        except self.cdp.CdpError as exc:
            problem = str(exc)
        if problem is None:
            problem = "the browser did not answer"
        if problem:
            raise SystemExit(f"{problem}; nothing was posted")

    failed = True  # set to False by a caller that does not want the failure picture

    def close(self) -> None:
        if self.failed and sys.exc_info()[0] is not None:  # a step stopped the flow: keep what the page showed
            with contextlib.suppress(Exception):
                self.shot(Path.home() / "last-failure.jpg")
        self.cdp.call("Target.closeTarget", {"targetId": self.id})
        self.cdp._TIMEOUT = self.old
        from agent_reach.runtime import browser
        browser.save_session()


def _uncover(tab: "Tab", expression: str, what: str) -> None:
    """A text ending in "@name" leaves a list of suggested people open, lying over the buttons below the editor: a
    click there would pick a person or do nothing. Escape closes the list; the button must then be on top."""
    covered = (f"(() => {{ const b = ({expression}); if (!b) return false; b.scrollIntoView({{block: 'center'}}); const r = b.getBoundingClientRect(); "
               "const e = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2); return !!e && !b.contains(e) && !e.contains(b); })()")
    # an empty list box (LinkedIn's page composer keeps one) is no list of suggestions
    suggestions = "[...document.querySelectorAll('[role=listbox], [data-testid=typeaheadDropdown], [role=option]')].some(e => e.offsetParent !== null && (e.innerText || '').trim())"
    if tab.js(suggestions):  # an Escape sent to the editor itself closes the list and leaves the editor open
        tab.js("(() => { (document.activeElement || document.body).dispatchEvent(new KeyboardEvent('keydown', "
               "{key: 'Escape', code: 'Escape', keyCode: 27, which: 27, bubbles: true})); return true; })()")
        time.sleep(1.5)
        if tab.js(suggestions):
            raise SystemExit(f"a list of suggestions stays open over {what}; nothing was posted")
    if not tab.js(covered):
        return
    tab.key("Escape")
    time.sleep(1.5)
    if tab.js(covered):
        raise SystemExit(f"{what} is covered by something on the page; nothing was posted")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


# ── Facebook ──

COMPOSER_BUTTON = r"""[...document.querySelectorAll('[role=main] [role=button]')].find(b => /^(napište něco|write something|vytvořte veřejný příspěvek|create a public post|co se vám honí hlavou|what's on your mind)/i.test((b.innerText || '').trim()))"""
COMPOSER_BOX = r"""[...document.querySelectorAll('[role=dialog] [role=textbox][contenteditable=true]')].find(x => /napište|write|something|honí hlavou|on your mind/i.test(x.getAttribute('aria-placeholder') || x.getAttribute('aria-label') || ''))"""
POST_BUTTON = r"""[...document.querySelectorAll('[role=dialog] [role=button][aria-label]')].find(b => /^(zveřejnit|post|publikovat)$/i.test(b.getAttribute('aria-label')))"""


#: Facebook shows this to a person who manages a Page but has not switched into it
SWITCH_PROMPT = r"/Přepněte na stránku|Switch into .{0,80}Page|Switch to .{0,80}Page|Switch now|Přepnout teď/i.test((document.querySelector('[role=main]')||document.body).innerText)"
#: the owner's composer on a Page ("What's on your mind"); a visitor sees "Write something to ..." instead
PAGE_PROMPT = r"""[...document.querySelectorAll('[role=main] [role=button] span')].find(e => /^(co se vám honí hlavou|what's on your mind)/i.test((e.innerText || '').trim()))"""
#: a dialog only a person should answer (it carries their choices, e.g. marketing e-mails)
BLOCKING_DIALOG = r"""[...document.querySelectorAll('[role=dialog]')].map(d => d.innerText).find(t => /Vítejte na své nové stránce|Welcome to your new Page/i.test(t))"""
EDITOR = f"(({COMPOSER_BOX}) || {{closest: () => null}}).closest('[role=dialog]')"
PHOTO_BUTTON = f"""[...((({EDITOR}) || document).querySelectorAll('[role=button][aria-label]'))].find(b => /photo|fotk/i.test(b.getAttribute('aria-label')))"""
DIALOG_FILE = f"""[...((({EDITOR}) || document.createElement('div')).querySelectorAll('input[type=file]'))].find(f => /image/.test(f.accept || 'image'))"""
#: photos and videos the editor shows as attached (a video is a <video>, a photo a blob: picture)
EDITOR_IMAGES = f"""(() => {{ const e = ({EDITOR}) || document.createElement('div'); return [...e.querySelectorAll('img')].filter(i => /^blob:/.test(i.src)).length + e.querySelectorAll('video').length; }})()"""
#: an upload still running on the page (Facebook and LinkedIn finish a video after the editor has closed)
UPLOADING = r"""[...document.querySelectorAll('[role=progressbar]')].some(p => p.offsetParent !== null)"""


def _is_video(m: dict) -> bool:
    return m["path"].lower().endswith(".mp4")


def _finish_upload(tab: "Tab", seconds: float = 900) -> bool:
    """After Post with a video: keep the page open until its upload bar is gone (closing it earlier loses the video)."""
    time.sleep(8)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not tab.js(UPLOADING):
            time.sleep(5)
            if not tab.js(UPLOADING):
                return True
        time.sleep(3)
    return False
POST_READY = f"(() => {{ const b = {POST_BUTTON}; return !!b && b.getAttribute('aria-disabled') !== 'true'; }})()"


def bluesky_follow(d: dict, send: bool) -> str:
    """Follow a Bluesky account (a follow record in our repository)."""
    from agent_reach.runtime import pacing
    pacing.before("bluesky")
    handle = d["expected_name"]
    sess = _bsky_session()
    token = sess["accessJwt"]
    prof = _bsky("GET", f"app.bsky.actor.getProfile?actor={handle}", token=token)
    if (prof.get("viewer") or {}).get("following"):
        return f"already following @{prof['handle']}"
    if prof.get("did") == sess["did"]:
        raise SystemExit("that is this account itself")
    if not send:
        return f"check ok: @{prof['handle']} ({prof.get('displayName') or 'no name'}) found, not followed yet; nothing done"
    _bsky("POST", "com.atproto.repo.createRecord", {"repo": sess["did"], "collection": "app.bsky.graph.follow", "record": {
        "$type": "app.bsky.graph.follow", "subject": prof["did"], "createdAt": dt.datetime.now(dt.timezone.utc).isoformat()}}, token=token)
    return f"followed @{prof['handle']}: https://bsky.app/profile/{prof['handle']}"


#: the profile header's follow button, and the states that mean "already following" (Czech and English screens)
IG_FOLLOW = r"""[...document.querySelectorAll('header button, header [role=button]')].filter(b => b.offsetParent !== null).find(b => /^(follow|follow back|sledovat|sledovat (taky|také|zpět))$/i.test((b.innerText || '').trim()))"""
IG_FOLLOWING = r"""[...document.querySelectorAll('header button, header [role=button]')].some(b => b.offsetParent !== null && /^(following|requested|sleduji|sledujete|sledováno|požádáno|žádost odeslána)$/i.test((b.innerText || '').trim()))"""
IG_MISSING = r"""/sorry, this page isn't available|tato stránka není k dispozici|stránka není dostupná/i.test(document.body.innerText)"""


def instagram_follow(d: dict, send: bool) -> str:
    """Follow an Instagram profile from its own page (the account's own login, never Business Suite)."""
    handle = d["expected_name"]
    tab = Tab(d["target"], "instagram")
    try:
        tab.wait("document.readyState === 'complete'", 40)
        time.sleep(5)
        if "/accounts/login" in (tab.js("location.href") or ""):
            raise SystemExit("the Instagram login is not signed in; nothing was done")
        if tab.js(IG_MISSING):
            raise SystemExit(f"there is no Instagram account @{handle}")
        if f"/{handle.lower()}/" not in (tab.js("location.pathname") or "").lower():
            raise SystemExit(f"the page is not @{handle}'s profile; nothing was done")
        if not tab.wait(f"({IG_FOLLOWING}) || !!({IG_FOLLOW})", 30):
            raise SystemExit(f"@{handle}'s profile shows no Follow button; nothing was done")
        if tab.js(IG_FOLLOWING):
            return f"already following @{handle}"
        if not send:
            return f"check ok: @{handle} found, Follow button ready; nothing done"
        tab.click(IG_FOLLOW)
        if not tab.wait(IG_FOLLOWING, 30):
            raise unknown(f"Instagram did not show Following on @{handle}'s profile after the click")
        return f"followed @{handle}: {d['target']}"
    finally:
        tab.close()


def unknown(why: str) -> SystemExit:
    """After Post was pressed nobody knows for sure; never send again before looking at the page."""
    return SystemExit(f"UNKNOWN: {why}. It may have been posted: look at the page before sending anything again")


#: the post box on a personal profile ("Co se vám honí hlavou?" with a question mark); the bubble on the profile picture
#: ("Co se vám honí hlavou...") opens a 24-hour Note instead, so it is never the target
PROFILE_PROMPT = r"""[...document.querySelectorAll('[role=main] [role=button] span')].filter(e => /^(co se vám honí hlavou|what's on your mind)\s*\?$/i.test((e.innerText || '').trim())).pop()"""
#: a Facebook Note ("Nová poznámka"): not a post; the flow stops if one opens
NOTE_DIALOG = r"""[...document.querySelectorAll('[role=dialog]')].some(d => /Nová poznámka|New note|poznámku na Messengeru|note on Messenger/i.test(d.innerText))"""
#: a profile's editor ends with "Přidat" / "Post" (aria-label or text), not "Zveřejnit"
PROFILE_POST_BUTTON = r"""[...((document.querySelector('[role=dialog] [role=textbox][contenteditable=true]') || {closest: () => null}).closest('[role=dialog]') || document.createElement('div')).querySelectorAll('[role=button]')].find(b => /^(přidat|post|zveřejnit)$/i.test((b.getAttribute('aria-label') || b.innerText || '').trim()))"""
#: the audience button in the post editor ("Veřejné", "Přátelé", "Public", "Friends"): reported, never changed
AUDIENCE = f"""(([...((({EDITOR}) || document).querySelectorAll('[role=button][aria-label]'))].find(b => /okruh|soukrom|privacy|audience/i.test(b.getAttribute('aria-label'))) || {{}}).innerText || '').trim()"""


def facebook_group_post(d: dict, send: bool) -> str:
    """A group post; (facebook-page-post) a post on the Page this browser is switched into; (facebook-post) a post on
    the member's own profile. Page and profile use the owner's composer ("What's on your mind")."""
    profile = d["kind"] == "facebook-post"
    page = d["kind"] == "facebook-page-post" or profile
    tab = Tab(d["target"], "facebook")
    try:
        tab.wait("document.querySelector('[role=main]')", 30)
        time.sleep(3)
        if page and not profile:
            if tab.js(SWITCH_PROMPT):
                raise SystemExit("this browser acts as a person, not as the Page: switch into the Page once in the "
                                 "login view (profile menu > the Page), then try again; nothing was posted")
            blocking = tab.js(BLOCKING_DIALOG)
            if blocking:
                raise SystemExit(f"Facebook shows a dialog a person must answer first ({_norm(blocking)[:60]!r}): open the "
                                 "login view and answer it; nothing was posted")
            if not tab.wait(PAGE_PROMPT, 20):
                raise SystemExit("no owner composer ('What's on your mind') on the Page: this browser is not acting as "
                                 "the Page; nothing was posted")
        elif profile and not tab.wait(PROFILE_PROMPT, 30):
            raise SystemExit("no 'What's on your mind' box on the profile (not logged in, or acting as a Page); nothing was posted")
        elif not tab.wait(COMPOSER_BUTTON, 30):
            raise SystemExit("no 'Write something' box on the group page (not a member, or posting is closed)")
        if _norm(d["expected_name"]).lower() not in _norm(tab.js("document.title + ' ' + (document.querySelector('[role=main]')||document.body).innerText.slice(0, 3000)") or "").lower():
            raise SystemExit(f"the page does not show the name {d['expected_name']!r}; refusing to post")
        if page:
            tab.click(PROFILE_PROMPT if profile else PAGE_PROMPT)
            time.sleep(2)
            if tab.js(NOTE_DIALOG):
                _discard(tab)
                raise SystemExit("Facebook opened a Note instead of the post editor; nothing was posted")
        else:
            tab.js(f"(() => {{ const b = {COMPOSER_BUTTON}; b.click(); return true; }})()")
        if not tab.wait(COMPOSER_BOX, 30):
            raise SystemExit("the post editor did not open")
        if page and _norm(d["expected_name"]).lower() not in _norm(tab.js(f"(({EDITOR}) || {{}}).innerText || ''") or "").lower():
            _discard(tab)
            raise SystemExit(f"the editor does not show {'you' if profile else 'the Page'} as the author; refusing to post")
        tab.js(f"(() => {{ const x = {COMPOSER_BOX}; x.focus(); x.click(); return true; }})()")
        tab.type_lines(d["text"], newline_shift=False)
        time.sleep(1.5)
        typed = tab.js(f"(() => {{ const x = {COMPOSER_BOX}; return x ? x.innerText : ''; }})()") or ""
        if _norm(d["text"])[:200] not in _norm(typed):
            raise SystemExit("the editor does not contain the approved text; nothing was posted")
        images = [m["path"] for m in d.get("media") or []]
        video = any(_is_video(m) for m in d.get("media") or [])
        if images:
            if not tab.js(f"!!({DIALOG_FILE})"):
                tab.click(PHOTO_BUTTON)
            if not tab.wait(DIALOG_FILE, 15):
                raise SystemExit("the editor has no photo field; nothing was posted")
            tab.upload(DIALOG_FILE, images, verify=False)  # Facebook empties the field once it has read it
            if not tab.wait(f"({EDITOR_IMAGES}) >= {len(images)}", 300 if video else 90):
                raise SystemExit("the photos or videos did not appear in the editor; nothing was posted")
        button = PROFILE_POST_BUTTON if profile else POST_BUTTON
        if not tab.wait(f"(() => {{ const b = {button}; return !!b && b.getAttribute('aria-disabled') !== 'true'; }})()", 600 if video else 90):
            raise SystemExit("the Post button is missing or stays disabled; nothing was posted")
        audience = _norm(tab.js(AUDIENCE) or "") if profile else ""
        seen = f"; audience: {audience or 'unknown'} (Facebook keeps your last choice)" if profile else ""
        if not send:
            _discard(tab)
            where = "profile" if profile else "Page" if page else "group"
            return (f"check ok: {where} found, editor opened{' as the author' if page else ''}, text"
                    f"{' and ' + ('video' if video else 'photos') if images else ''} in, Post button ready{seen}; draft discarded, nothing posted")
        if profile:
            tab.click(PROFILE_POST_BUTTON)
        else:
            tab.js(f"(() => {{ {POST_BUTTON}.click(); return true; }})()")
        if not tab.wait(f"!({COMPOSER_BOX})", 600 if video else 60):
            raise unknown("the editor did not close after Post")
        time.sleep(3)
        if video and not _finish_upload(tab):
            raise unknown("Facebook was still uploading the video after 15 minutes")
        pending = tab.js(r"/čeká na schválení|pending|awaiting approval|schválit/i.test(document.body.innerText)")
        return "posted, waiting for admin approval" if pending else f"posted{seen}"
    finally:
        tab.close()


def _discard(tab: Tab) -> None:
    """Close the editor and throw the draft away, with real clicks (Facebook ignores script clicks here)."""
    tab.click(r"""[...document.querySelectorAll('[role=dialog] [role=button][aria-label]')].find(b => /zavřít|close/i.test(b.getAttribute('aria-label')))""")
    time.sleep(2)
    tab.click(r"""[...document.querySelectorAll('[role=dialog] [role=button]')].find(b => /^(zahodit|discard|leave|odejít|opustit|odstranit koncept|delete draft)/i.test((b.getAttribute('aria-label') || b.innerText || '').trim()))""")
    time.sleep(1.5)


MESSAGE_BOX = r"""[...document.querySelectorAll('[role=main] [role=textbox][contenteditable=true]')].find(x => /zpráv|message|aa/i.test(x.getAttribute('aria-label') || x.getAttribute('aria-placeholder') || '')) || document.querySelector('[role=main] [role=textbox][contenteditable=true]')"""


def _messenger_url(target: str) -> str:
    m = re.search(r"/user/(\d+)", target) or re.search(r"/messages/t/([\w.]+)", target) \
        or re.search(r"[?&]id=(\d+)", target) or re.search(r"facebook\.com/([A-Za-z0-9.]{3,})/?$", target.split("?")[0])
    if not m:
        raise SystemExit("facebook-message target must be a profile URL, a /user/<id>/ link or a messages/t/<id> URL")
    return f"https://www.facebook.com/messages/t/{m.group(1)}/"


def facebook_message(d: dict, send: bool) -> str:
    tab = Tab(_messenger_url(d["target"]), "facebook")
    try:
        if not tab.wait(f"({MESSAGE_BOX}) || /PIN/.test([...document.querySelectorAll('[role=dialog]')].map(d => d.innerText).join(' '))", 35) \
                or tab.js(r"/PIN/.test([...document.querySelectorAll('[role=dialog]')].map(d => d.innerText).join(' '))"):
            if tab.js(r"/PIN/.test([...document.querySelectorAll('[role=dialog]')].map(d => d.innerText).join(' '))"):
                raise SystemExit("Messenger asks for the user's chat PIN in this browser. The user (never the agent) runs "
                                 "`agent-reach login facebook`, opens facebook.com/messages in that window, enters the PIN, "
                                 "then `agent-reach browser stop`.")
            raise SystemExit("no message box in the conversation (the person may not accept messages)")
        header = _norm(tab.js("(document.querySelector('[role=main]')||document.body).innerText.slice(0, 1500)") or "")
        if _norm(d["expected_name"]).lower() not in header.lower():
            raise SystemExit(f"the conversation does not show {d['expected_name']!r}; refusing to send")
        if not send:  # no typing in a dry run: the other person would see a typing indicator
            return "check ok: conversation with the expected person, message box present; nothing typed or sent"
        tab.js(f"(() => {{ const x = {MESSAGE_BOX}; x.focus(); x.click(); return true; }})()")
        tab.type_lines(d["text"], newline_shift=True)
        time.sleep(1)
        typed = tab.js(f"(() => {{ const x = {MESSAGE_BOX}; return x ? x.innerText : ''; }})()") or ""
        if _norm(d["text"])[:200] not in _norm(typed):
            tab.js(f"(() => {{ const x = {MESSAGE_BOX}; x.focus(); document.execCommand('selectAll'); document.execCommand('delete'); return true; }})()")
            raise SystemExit("the message box does not contain the approved text; cleared it, nothing was sent")
        tab.key("Enter")
        time.sleep(4)
        shown = _norm(tab.js("(document.querySelector('[role=main]')||document.body).innerText.slice(-3000)") or "")
        return "sent" if _norm(d["text"])[-60:] in shown else "sent (could not confirm it in the conversation view)"
    finally:
        tab.close()


# ── LinkedIn (OpenCLI's fail-closed senders) ──

def linkedin(d: dict, send: bool) -> str:
    from agent_reach.backends.opencli import opencli_call
    if d["kind"] == "linkedin-message":
        args = ["safe-send", "--thread-url", d["target"], "--expected-name", d["expected_name"], "--message", d["text"]]
    else:
        return connect(d, send)
    out = opencli_call("linkedin", args + (["--send"] if send else []), timeout=180)
    return ("sent: " if send else "check ok (OpenCLI dry run): ") + json.dumps(out, ensure_ascii=False)[:300]


TITLES = {"ph", "phd", "mgr", "ing", "bc", "dr", "prof", "doc", "rndr", "mudr", "judr", "phdr", "csc", "mba", "msc", "ma", "arch", "et", "dis"}


def same_person(expected: str, shown: str) -> bool:
    """The name the profile shows is the expected person's: diacritics, case, titles and extra middle names aside,
    every word of the shorter name is in the longer one, and at least two words agree."""
    import unicodedata

    def words(s):
        s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
        return {w for w in re.sub(r"[^a-z ]+", " ", s).split() if w not in TITLES and len(w) > 1}
    a, b = sorted((words(expected), words(shown)), key=len)
    return len(a) >= 2 and a <= b


def connect(d: dict, send: bool) -> str:
    """A LinkedIn connection request through OpenCLI's fail-closed `connect`. OpenCLI wants the profile's name letter
    for letter; a CRM name often differs from it by a title or diacritics, so on a name mismatch the name the page
    shows is compared with `same_person` and, when it is the same person at the exact profile address, used instead.
    A profile OpenCLI refuses before pressing anything is 'not sent', never UNKNOWN."""
    from agent_reach.backends.opencli import opencli_call
    from agent_reach.runtime.result import ReachError
    name = d["expected_name"]
    for attempt in (1, 2):
        args = ["connect", d["target"], "--expected-name", name] + (["--note", d["text"]] if d["text"].strip() else [])
        try:
            out = opencli_call("linkedin", args + (["--send"] if send else []), timeout=180)
            break
        except ReachError as exc:
            msg = str(getattr(exc, "message", exc))
            if "connect blocked:" not in msg:
                raise
            reason = msg.split("connect blocked:", 1)[1].strip()
            shown = re.search(r"actual (.+?) at ", str(getattr(exc, "hint", "") or ""))
            if reason == "profile_name_mismatch" and attempt == 1 and shown and same_person(name, shown.group(1)):
                name = shown.group(1).strip()
                continue
            raise SystemExit(f"not sent: {reason}" + (f" (the profile shows {shown.group(1).strip()!r})" if shown else "")) from None
    if send and _reason(out) == "connect_button_not_found" and _invited(d["target"], name):
        raise SystemExit("not sent: connection_pending (the profile shows no Connect button and is among the sent invitations)")
    return connect_result(out) if send else "check ok (OpenCLI dry run): " + json.dumps(out, ensure_ascii=False)[:300]


def _rows(out) -> list:
    if isinstance(out, dict):  # OpenCLI 2.0 wraps the rows as {ok, data: [...]}
        out = next((out[k] for k in ("data", "items") if isinstance(out.get(k), list)), [out])
    return [r for r in out if isinstance(r, dict)] if isinstance(out, list) else []


def _reason(out) -> str:
    row = (_rows(out) or [{}])[0]
    return str(row.get("reason") or row.get("blockReason") or "")


def _invited(target: str, name: str) -> bool:
    """The profile is among this account's sent invitations (a profile with a pending request can show no Connect
    button and no Pending mark the probe knows). A failed read counts as 'not found': the caller then reports what it saw."""
    from agent_reach.backends.opencli import opencli_call
    slug = lambda u: re.sub(r"/+$", "", (u or "").split("?")[0]).rsplit("/in/", 1)[-1].lower()
    try:
        rows = _rows(opencli_call("linkedin", ["sent-invitations"], timeout=120))
    except Exception:  # noqa: BLE001
        return False
    from urllib.parse import unquote
    return any(unquote(slug(r.get("profile_url"))) == unquote(slug(target)) or same_person(name, str(r.get("name") or "")) for r in rows)


def connect_result(out) -> str:
    """What OpenCLI's `connect --send` did, as the queue reads it: 'sent: ...' only when LinkedIn lists the invitation;
    'not sent: <reason>' (already_connected, connection_pending, profile_name_mismatch...) fails the post;
    a click nobody could confirm is UNKNOWN, so a person looks before anything is sent again."""
    row = (_rows(out) or [{}])[0]
    status, reason = str(row.get("status") or ""), str(row.get("reason") or row.get("blockReason") or "")
    if status == "sent_verified":
        return "sent: " + json.dumps({k: row.get(k) for k in ("recipient", "profile_url", "note_chars", "reason")}, ensure_ascii=False)
    if status == "not_connectable":
        raise SystemExit(f"not sent: {reason or 'the profile cannot be invited'}")
    # the command ran to its end with --send and did not say it held back: the click may have happened
    raise unknown(f"Send may have been clicked for {row.get('recipient') or 'the profile'} ({status or 'no status in the answer'}: {reason or 'no reason'})")


# ── X / Twitter (OpenCLI's post and reply; never its batch `reply-dm`) ──

def _handle(s: str) -> str:
    return s.strip().lstrip("@").lower()


def twitter(d: dict, send: bool) -> str:
    from agent_reach.backends.opencli import opencli_call
    want = _handle(d["expected_name"])
    if d["kind"] == "twitter-reply":
        m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]+)/status/(\d+)", d["target"])
        if not m or m.group(1).lower() != want:
            raise SystemExit(f"the reply target is not a post by @{want}; refusing")
    else:
        tab = Tab("https://x.com/home", "twitter")
        try:
            tab.wait("document.querySelector('[data-testid=SideNav_AccountSwitcher_Button]')", 30)
            me = tab.js("(document.querySelector('[data-testid=SideNav_AccountSwitcher_Button]') || {}).innerText || ''") or ""
        finally:
            tab.close()
        if f"@{want}" not in me.lower():
            raise SystemExit(f"the browser is not logged in to X as @{want} (it shows {_norm(me)[:60]!r}); refusing")
    if d["kind"] == "twitter-post" and any(_is_video(m) for m in d.get("media") or []):
        return _x_compose(d, want, send)
    if not send:
        return f"check ok: X account / target verified for @{want}; nothing posted"
    args = ["reply", d["target"], d["text"]] if d["kind"] == "twitter-reply" else ["post", d["text"]]
    images = [m["path"] for m in d.get("media") or []]
    if len(images) > 4:
        raise SystemExit("X takes at most 4 images per post")
    if images and d["kind"] == "twitter-post":
        args += ["--images", ",".join(images)]
    elif images:
        args += ["--image", images[0]]
    try:
        out = opencli_call("twitter", args, timeout=180)
    except Exception as exc:  # noqa: BLE001
        # OpenCLI waits for an English or Chinese "post sent" toast; a Czech X never shows one, so it times out
        if d["kind"] != "twitter-post" or not re.search(r"timed out|did not complete|unconfirmed", str(exc), re.I):
            raise
        url = _x_find_on_timeline(want, d["text"])
        if not url:
            raise unknown(f"X did not confirm the post and it is not on @{want}'s timeline yet ({str(exc)[:80]})") from None
        return f"posted: {url}"
    return "posted: " + json.dumps(out, ensure_ascii=False)[:300]


X_BOX = "document.querySelector('[data-testid=tweetTextarea_0]')"
X_FILE = "document.querySelector('input[data-testid=fileInput]')"
X_SEND = "document.querySelector('[role=dialog] [data-testid=tweetButton], [data-testid=tweetButton]')"
X_ATTACHED = "document.querySelectorAll('[data-testid=attachments] video, [data-testid=attachments] img').length"
#: an information sheet X lays over the composer (e.g. about downloadable videos): closed with its X, nothing chosen
X_SHEET_CLOSE = "document.querySelector('[data-testid=sheetDialog] [data-testid=app-bar-close]')"


def _x_compose(d: dict, want: str, send: bool) -> str:
    """A post with a video through x.com's own composer (the posting tool takes images only)."""
    media = [m["path"] for m in d.get("media") or []]
    tab = Tab("https://x.com/compose/post", "twitter")
    try:
        if not tab.wait(X_BOX, 40):
            raise SystemExit("X's composer did not open (not logged in?); nothing was posted")
        me = tab.js("(document.querySelector('[data-testid=SideNav_AccountSwitcher_Button]') || {}).innerText || ''") or ""
        if f"@{want}" not in me.lower():
            raise SystemExit(f"the browser is not logged in to X as @{want} (it shows {_norm(me)[:60]!r}); refusing")
        tab.click(X_BOX)
        time.sleep(1)
        tab.type_lines(d["text"], newline_shift=False)
        time.sleep(1.5)
        typed = tab.js(f"(({X_BOX}) || {{}}).innerText || ''") or ""
        if _norm(d["text"])[:200] not in _norm(typed):
            raise SystemExit("X's composer does not contain the approved text; nothing was posted")
        tab.upload(X_FILE, media, verify=False)  # X empties the field once it has read it
        if not tab.wait(f"({X_ATTACHED}) >= {len(media)}", 180):
            raise SystemExit("the video did not appear in X's composer; nothing was posted")
        time.sleep(2)
        if tab.js(f"!!({X_SHEET_CLOSE})"):
            tab.click(X_SHEET_CLOSE)
            time.sleep(1.5)
        if not tab.wait(f"(() => {{ const b = {X_SEND}; return !!b && b.getAttribute('aria-disabled') !== 'true'; }})()", 900):
            raise SystemExit("X's Post button stays disabled (the video is not ready or not accepted); nothing was posted")
        _uncover(tab, X_SEND, "X's Post button")
        typed = tab.js(f"(({X_BOX}) || {{}}).innerText || ''") or ""
        if _norm(d["text"])[:200] not in _norm(typed):
            raise SystemExit("X's composer no longer holds the approved text; nothing was posted")
        if not send:  # leaving the composer without saving throws the draft away
            return f"check ok: logged in as @{want}, text and video in X's composer, Post ready; discarded, nothing posted"
        tab.click(X_SEND)
        if not tab.wait(f"!({X_BOX}) || document.querySelector('[data-testid=toast] a[href*=\"/status/\"]')", 300):
            raise unknown("X's composer did not close after Post")
        link = tab.js("(document.querySelector('[data-testid=toast] a[href*=\"/status/\"]') || {}).href || ''") or ""
    finally:
        tab.close()
    url = link or _x_find_on_timeline(want, d["text"])
    if not url:
        raise unknown(f"X took the post but it is not on @{want}'s timeline yet")
    return f"posted: {url}"


def _x_find_on_timeline(handle: str, text: str) -> str:
    """The URL of @handle's recent post whose text starts like `text`, or ''. Read-only."""
    from agent_reach.backends.opencli import opencli_call
    want = _norm(text)[:120].lower()
    for _ in range(3):
        time.sleep(8)
        try:
            rows = opencli_call("twitter", ["tweets", handle, "--limit", "5"], timeout=120)
        except Exception:  # noqa: BLE001
            continue
        rows = rows if isinstance(rows, list) else (rows or {}).get("data", []) if isinstance(rows, dict) else []
        for t in rows:
            got = _norm(t.get("text", "")).lower()
            if got and (got.startswith(want[:60]) or want.startswith(got[:60])):
                return t.get("url", "") or f"https://x.com/{handle}"
    return ""


# ── Bluesky (official AT Protocol API with an app password) ──

def _bsky(method: str, path: str, body=None, token: str = "", proxy: str = "", base: str = "https://bsky.social",
          raw=None, mime: str = "application/json", timeout: float = 60, length: int = 0):
    import urllib.error
    import urllib.request
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(f"{base}/xrpc/{path}", method=method, data=data,
                                 headers={"Content-Type": mime, "User-Agent": "agent-reach-outbox",
                                          **({"Authorization": f"Bearer {token}"} if token else {}),
                                          **({"Content-Length": str(length)} if length else {}),
                                          **({"atproto-proxy": proxy} if proxy else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"Bluesky {path}: HTTP {exc.code} {exc.read()[:200]!r}") from None


def _bsky_session() -> dict:
    from agent_reach.config import Config
    cfg = Config(read_only=True)
    handle, password = cfg.get("bluesky_handle"), cfg.get("bluesky_app_password")
    if not handle or not password:
        raise SystemExit("Bluesky needs an app password: the user runs `agent-reach configure bluesky-handle` and "
                         "`agent-reach configure bluesky-app-password` (Settings > Privacy and security > App passwords; "
                         "tick direct messages for bluesky-message)")
    return _bsky("POST", "com.atproto.server.createSession", {"identifier": handle, "password": password})


def _resolve_handle(handle: str):
    """A Bluesky handle -> its DID through the public API, or None when it does not exist."""
    import urllib.error
    import urllib.request
    try:
        url = f"https://public.api.bsky.app/xrpc/com.atproto.identity.resolveHandle?handle={handle}"
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "agent-reach-outbox"}), timeout=20) as r:
            return json.loads(r.read()).get("did")
    except (urllib.error.URLError, ValueError, OSError):
        return None


def _facets(text: str, resolve=None) -> list:
    """Clickable links and real @mentions: Bluesky needs byte offsets (and, for mentions, the account's DID)."""
    resolve = resolve or _resolve_handle

    def span(start: int, end: int) -> dict:
        return {"byteStart": len(text[:start].encode("utf-8")), "byteEnd": len(text[:end].encode("utf-8"))}
    out = []
    for m in re.finditer(r"https?://[^\s)\]>\"']+", text):
        out.append({"index": span(m.start(), m.end()), "features": [{"$type": "app.bsky.richtext.facet#link", "uri": m.group(0)}]})
    for m in re.finditer(r"(?<![\w@/.])@([a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+)", text):
        did = resolve(m.group(1).rstrip(".").lower())
        if did:  # an unknown handle stays plain text
            out.append({"index": span(m.start(), m.start() + 1 + len(m.group(1).rstrip("."))),
                        "features": [{"$type": "app.bsky.richtext.facet#mention", "did": did}]})
    return out


VIDEO_HOST = "https://video.bsky.app"


def mp4_size(path) -> tuple:
    """(width, height) of an MP4's picture, read from its track header; (0, 0) when not found."""
    import mmap
    import struct
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        at = 0
        while (at := mm.find(b"tkhd", at + 1)) > 3:
            size = struct.unpack(">I", mm[at - 4:at])[0]
            end = at - 4 + size
            if 84 <= size <= 104 and end <= len(mm):
                w, h = (v >> 16 for v in struct.unpack(">II", mm[end - 8:end]))
                if w and h:  # the sound track's header carries 0 x 0
                    return w, h
    return 0, 0


def _bsky_video_token(sess: dict, token: str, lxm: str, aud: str = "") -> str:
    """A short-lived token for Bluesky's video service, issued by the account's own server."""
    pds = next((x.get("serviceEndpoint", "") for x in (sess.get("didDoc") or {}).get("service", [])
                if x.get("type") == "AtprotoPersonalDataServer"), "") or "https://bsky.social"
    aud = aud or "did:web:" + pds.split("://", 1)[-1].strip("/")
    return _bsky("GET", f"com.atproto.server.getServiceAuth?aud={aud}&lxm={lxm}&exp={int(time.time()) + 1500}",
                 token=token, base=pds)["token"]


def _bsky_video(sess: dict, token: str, m: dict, send: bool):
    """Upload one MP4 to Bluesky's video service and wait until it is processed; returns the embed (None on a check)."""
    path = Path(m["path"])
    size = path.stat().st_size
    if size > 100_000_000:
        raise SystemExit(f"the video is {size // 1_000_000} MB; Bluesky takes at most 100 MB (and 3 minutes)")
    try:
        limits = _bsky("GET", "app.bsky.video.getUploadLimits", base=VIDEO_HOST,
                       token=_bsky_video_token(sess, token, "app.bsky.video.getUploadLimits", "did:web:video.bsky.app"))
    except SystemExit as exc:
        if "unconfirmed_email" in str(exc):
            raise SystemExit("Bluesky takes videos only from accounts with a confirmed e-mail address: confirm it in "
                             "Bluesky (Settings > Account), then try again; nothing was posted") from None
        raise
    if not limits.get("canUpload"):
        raise SystemExit(f"Bluesky does not let this account upload video now ({limits.get('message') or 'no reason given'}); nothing was posted")
    if not send:
        return None
    with open(path, "rb") as f:
        up = _bsky("POST", f"app.bsky.video.uploadVideo?did={sess['did']}&name={path.name}", base=VIDEO_HOST, raw=f,
                   mime="video/mp4", timeout=900, length=size,
                   token=_bsky_video_token(sess, token, "com.atproto.repo.uploadBlob"))
    job = up.get("jobStatus") or up
    end = time.monotonic() + 900
    while not job.get("blob"):
        if job.get("state") == "JOB_STATE_FAILED" or time.monotonic() > end:
            raise SystemExit(f"Bluesky could not process the video ({job.get('error') or job.get('message') or job.get('state')}); nothing was posted")
        time.sleep(4)
        job = _bsky("GET", f"app.bsky.video.getJobStatus?jobId={job['jobId']}", base=VIDEO_HOST)["jobStatus"]
    embed = {"$type": "app.bsky.embed.video", "video": job["blob"], "alt": m.get("alt") or ""}
    w, h = mp4_size(path)
    if w and h:
        embed["aspectRatio"] = {"width": w, "height": h}
    return embed


def bluesky(d: dict, send: bool) -> str:
    from agent_reach.channels.bluesky import bsky_uri
    from agent_reach.runtime import pacing
    pacing.before("bluesky")
    sess = _bsky_session()
    token, me = sess["accessJwt"], sess["handle"].lower()
    want = _handle(d["expected_name"])
    record = {"$type": "app.bsky.feed.post", "text": d["text"], "createdAt": dt.datetime.now(dt.timezone.utc).isoformat(),
              "facets": _facets(d["text"])}
    if d["kind"] == "bluesky-post":
        if me != want:
            raise SystemExit(f"the app password belongs to @{me}, not @{want}; refusing")
    elif d["kind"] == "bluesky-reply":
        uri = bsky_uri(d["target"])
        posts = _bsky("GET", f"app.bsky.feed.getPosts?uris={uri}", token=token).get("posts") or []
        if not posts:
            raise SystemExit("the post to reply to was not found")
        parent = posts[0]
        if parent["author"]["handle"].lower() != want:
            raise SystemExit(f"the post is by @{parent['author']['handle']}, not @{want}; refusing")
        ref = {"uri": parent["uri"], "cid": parent["cid"]}
        record["reply"] = {"root": (parent.get("record") or {}).get("reply", {}).get("root", ref), "parent": ref}
    else:  # bluesky-message
        actor = re.search(r"bsky\.app/profile/([^/?#]+)", d["target"])
        if not actor:
            raise SystemExit("bluesky-message target must be a bsky.app/profile/<handle> URL")
        prof = _bsky("GET", f"app.bsky.actor.getProfile?actor={actor.group(1)}", token=token)
        names = {prof.get("handle", "").lower(), _norm(prof.get("displayName", "")).lower()}
        if want not in names and _norm(d["expected_name"]).lower() not in names:
            raise SystemExit(f"the profile is @{prof.get('handle')} ({prof.get('displayName')}), not {d['expected_name']!r}")
        chat = "did:web:api.bsky.chat#bsky_chat"
        convo = _bsky("GET", f"chat.bsky.convo.getConvoForMembers?members={prof['did']}", token=token, proxy=chat)["convo"]
        if not send:
            return f"check ok: logged in as @{me}; conversation with @{prof['handle']} available; nothing sent"
        _bsky("POST", "chat.bsky.convo.sendMessage", {"convoId": convo["id"], "message": {"text": d["text"],
              "facets": _facets(d["text"])}}, token=token, proxy=chat)
        return f"sent to @{prof['handle']}"
    media = d.get("media") or []
    video = [m for m in media if m["path"].lower().endswith(".mp4")]
    if video and len(media) > 1:
        raise SystemExit("a Bluesky post takes one video or up to 4 images, not both")
    if len(media) > 4:
        raise SystemExit("Bluesky takes at most 4 images per post")
    for m in media:
        if not video and Path(m["path"]).stat().st_size > 1_000_000:
            raise SystemExit(f"{Path(m['path']).name} is over Bluesky's 1 MB image limit; resize it first")
    if video:
        embed = _bsky_video(sess, token, video[0], send)
        if embed:
            record["embed"] = embed
    if not send:
        return f"check ok: logged in as @{me}; target verified{'; Bluesky accepts a video from this account' if video else ''}; nothing posted"
    if media and not video:
        images = []
        for m in media:
            blob = _bsky("POST", "com.atproto.repo.uploadBlob", token=token, raw=Path(m["path"]).read_bytes(),
                         mime=m.get("mime") or "image/jpeg")["blob"]
            images.append({"alt": m.get("alt") or "", "image": blob})
        record["embed"] = {"$type": "app.bsky.embed.images", "images": images}
    out = _bsky("POST", "com.atproto.repo.createRecord", {"repo": sess["did"], "collection": "app.bsky.feed.post",
                                                          "record": record}, token=token)
    rkey = out["uri"].rsplit("/", 1)[-1]
    return f"posted: https://bsky.app/profile/{me}/post/{rkey}"


# ── Instagram (instagram.com's own Create flow in the account's browser, like a person) ──

#: the sidebar's Profile link points to the logged-in account
IG_ME = r"""[...document.querySelectorAll('a[href]')].filter(a => /^(profile|profil)$/i.test((a.textContent || '').trim())).map(a => a.getAttribute('href')).join(' ')"""
IG_COOKIES = r"""[...document.querySelectorAll('[role=dialog]')].some(d => /soubory cookie|cookies/i.test(d.innerText) && /povolit|allow|odmítnout|decline/i.test(d.innerText))"""
#: "Zapnout upozornění" / "Turn on notifications": answered "Teď ne" / "Not now" (no setting changes)
IG_NOTIFY_LATER = r"""(() => { const d = [...document.querySelectorAll('[role=dialog]')].find(d => /zapnout upozornění|turn on notifications/i.test(d.innerText)); return d ? [...d.querySelectorAll('button, [role=button]')].find(b => /^(teď ne|not now)$/i.test((b.innerText || '').trim())) : null; })()"""
IG_CREATE = r"""(([...document.querySelectorAll('svg[aria-label]')].find(s => /^(nový příspěvek|new post|vytvořit|create)$/i.test(s.getAttribute('aria-label'))) || {closest: () => null}).closest('a, [role=link], [role=button]'))"""
IG_TOP = r"""[...document.querySelectorAll('[role=dialog]')].pop()"""


def _ig_button(pattern: str) -> str:
    return (r"""[...((""" + IG_TOP + r""") || document).querySelectorAll('[role=button], button')].reverse()"""
            rf""".find(b => /^({pattern})$/i.test(((b.innerText || '').trim() || b.getAttribute('aria-label') || '')))""")


IG_FILE = r"""[...document.querySelectorAll('[role=dialog] input[type=file]')].pop()"""
#: the share step's "Add collaborators" field, the tick box of the suggested account whose handle (first line) is
#: exactly HANDLE (a JSON string), and the list's Done
IG_COLLAB = r"""[...document.querySelectorAll('[role=dialog] input')].find(i => /spolupracovník|collaborator/i.test(i.placeholder || i.getAttribute('aria-label') || ''))"""
IG_COLLAB_BOX = r"""[...document.querySelectorAll('input[type=checkbox]')].filter(c => c.offsetParent !== null).find(c => { let p = c; for (let k = 0; k < 7 && p; k++, p = p.parentElement) { const t = (p.innerText || '').trim(); if (t) return t.split('\n')[0].trim().toLowerCase() === HANDLE.toLowerCase(); } return false; })"""
IG_COLLAB_DONE = r"""[...document.querySelectorAll('[role=dialog] [role=button], [role=dialog] button')].filter(e => e.offsetParent !== null).find(b => /^(hotovo|done)$/i.test((b.innerText || '').trim()))"""
#: the Edit step of a video: its "Cover photo > Select from computer" field (takes pictures only)
IG_COVER_FILE = r"""[...document.querySelectorAll('[role=dialog] input[type=file]')].find(f => /image/.test(f.accept || '') && !/video/.test(f.accept || ''))"""
IG_CAPTION = r"""[...document.querySelectorAll('[role=dialog] [contenteditable=true]')].find(x => /popis|caption/i.test(x.getAttribute('aria-label') || x.getAttribute('aria-placeholder') || ''))"""
IG_ALT = r"""[...document.querySelectorAll('[role=dialog] input')].filter(i => /alternativní|alt text/i.test(i.getAttribute('placeholder') || i.getAttribute('aria-label') || ''))"""
#: Instagram's own "could not share" message: the post is not out
IG_FAILED = r"""/nepodařilo se (sdílet|zveřejnit|nahrát)|could not be shared|couldn't (share|post|upload)|něco se pokazilo|something went wrong/i.test(((""" + IG_TOP + r""") || {}).innerText || '')"""
IG_DONE = r"""/byl sdílen|byla sdílena|byl zveřejněn|sdílený reel|sdílený příspěvek|reel se sdílí|has been shared|is being shared|post shared|reel shared|was shared/i.test(((""" + IG_TOP + r""") || {}).innerText || '')"""


def _ig_close(tab: "Tab") -> None:
    tab.click(_ig_button("zavřít|close"))
    time.sleep(1.5)
    tab.click(_ig_button("zahodit|discard"))
    time.sleep(1.5)


def instagram(d: dict, send: bool) -> str:
    want = _handle(d["expected_name"])
    media = [m["path"] for m in d.get("media") or []]
    if not media:
        raise SystemExit("an Instagram post needs a photo or a video")
    tab = Tab("https://www.instagram.com/", "instagram")
    try:
        tab.wait("document.querySelector('svg[aria-label]')", 30)
        time.sleep(3)
        if tab.js(IG_COOKIES):
            raise SystemExit("Instagram asks about cookies: a person answers that once in the login view; nothing was posted")
        me = (tab.js(IG_ME) or "").lower()
        if f"/{want}/" not in me:
            raise SystemExit(f"the browser is not logged in to Instagram as @{want} (it shows {me[:60]!r}); refusing")
        if tab.js(f"!!({IG_NOTIFY_LATER})"):
            tab.click(IG_NOTIFY_LATER)
            time.sleep(1.5)
        if not tab.click(IG_CREATE):
            raise SystemExit("no Create button on Instagram; nothing was posted")
        time.sleep(2)
        tab.click(_ig_button("příspěvek|post"))  # newer layouts open a small menu first
        if not tab.wait(IG_FILE, 8) and tab.js(f"!!({IG_NOTIFY_LATER})"):
            tab.click(IG_NOTIFY_LATER)  # the notifications prompt can appear a few seconds after the page, over Create
            time.sleep(1.5)
            tab.click(IG_CREATE)
            time.sleep(2)
            tab.click(_ig_button("příspěvek|post"))
        if not tab.wait(IG_FILE, 20):
            raise SystemExit("Instagram's Create dialog did not open; nothing was posted")
        tab.upload(IG_FILE, media)
        time.sleep(6)
        tab.click(_ig_button("ok|rozumím"))  # "video posts are now shared as reels"
        if tab.click(r"""[...document.querySelectorAll('[role=dialog] svg[aria-label]')].find(s => /oříznutí|crop/i.test(s.getAttribute('aria-label')))"""):
            time.sleep(1)
            tab.click(_ig_button("původní|original"))  # keep the picture as approved, no square crop
        cover, cover_set = d.get("cover_path"), False
        for _ in range(3):
            if tab.js(f"!!({IG_CAPTION})"):
                break
            if cover and not cover_set and tab.js(f"!!({IG_COVER_FILE})"):  # the video's Edit step: "Cover photo"
                tab.upload(IG_COVER_FILE, [cover], verify=False)
                cover_set = True
                time.sleep(3)
            if not tab.click(_ig_button("další|next")):
                break
            time.sleep(4)
        if cover and not cover_set:
            _ig_close(tab)
            raise SystemExit("Instagram offered no cover photo field for this video; nothing was posted")
        if not tab.wait(IG_CAPTION, 30):
            _ig_close(tab)
            raise SystemExit("Instagram did not reach the caption step; nothing was posted")
        if d["text"]:
            tab.js(f"(() => {{ const x = {IG_CAPTION}; x.focus(); x.click(); return true; }})()")
            tab.type_lines(d["text"], newline_shift=False)
            time.sleep(1.5)
            typed = tab.js(f"(() => {{ const x = {IG_CAPTION}; return x ? x.innerText : ''; }})()") or ""
            if _norm(d["text"])[:200] not in _norm(typed):
                _ig_close(tab)
                raise SystemExit("the caption field does not contain the approved text; nothing was posted")
        alts = [m.get("alt") or "" for m in d.get("media") or []]
        if any(alts):
            tab.click(_ig_button("přístupnost|accessibility"))
            time.sleep(1.5)
            n = tab.js(f"({IG_ALT}).length") or 0
            for i, alt in enumerate(alts[:n]):
                if alt:
                    tab.js(f"(() => {{ const x = ({IG_ALT})[{i}]; x.focus(); x.click(); return true; }})()")
                    tab.cdp.call("Input.insertText", {"text": alt}, target_id=tab.id)
        collabs = [h for h in ((d.get("options") or {}).get("collaborators") or "").split(",") if h]
        if collabs:  # invite collaborators: type each handle, tick exactly that account, then Done
            if not tab.wait(IG_COLLAB, 15):
                _ig_close(tab)
                raise SystemExit("no 'Add collaborators' field in Instagram's dialog; nothing was posted")
            tab.click(IG_COLLAB)
            for h in collabs:
                tab.js(f"(() => {{ const i = {IG_COLLAB}; i.focus(); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ''); "
                       "i.dispatchEvent(new Event('input', {bubbles: true})); return true; })()")
                tab.type_lines(h, newline_shift=False)
                box = IG_COLLAB_BOX.replace("HANDLE", json.dumps(h))
                if not tab.wait(box, 20):
                    _ig_close(tab)
                    raise SystemExit(f"Instagram does not offer the account @{h} as a collaborator; nothing was posted")
                if not tab.js(f"({box}).checked"):
                    tab.click(box)
                    time.sleep(1)
                if not tab.js(f"({box}).checked"):
                    _ig_close(tab)
                    raise SystemExit(f"@{h} could not be ticked as a collaborator; nothing was posted")
            tab.click(IG_COLLAB_DONE)
            time.sleep(2)
        share = _ig_button("sdílet|share")
        if not tab.js(f"!!({share})"):
            _ig_close(tab)
            raise SystemExit("no Share button in Instagram's dialog; nothing was posted")
        if not send:
            _ig_close(tab)
            invited = f", collaborators {', '.join('@' + h for h in collabs)}" if collabs else ""
            return f"check ok: logged in as @{want}, {len(media)} file(s) in{', cover set' if cover_set else ''}, caption typed{invited}, Share present; discarded, nothing posted"
        tab.click(share)
        if not tab.wait(f"({IG_DONE}) || ({IG_FAILED})", 240):
            seen = _norm(tab.js(f"((({IG_TOP}) || {{}}).innerText || '')") or "")[:120]
            tab.shot(Path.home() / "last-instagram-share.jpg")  # for debugging; replaced by the next attempt
            raise unknown(f"Instagram did not confirm the post within 4 minutes (the dialog shows {seen!r})")
        if tab.js(IG_FAILED) and not tab.js(IG_DONE):
            seen = _norm(tab.js(f"((({IG_TOP}) || {{}}).innerText || '')") or "")[:120]
            raise SystemExit(f"Instagram could not share the post ({seen!r}); nothing was posted")
        time.sleep(2)
        tab.click(_ig_button("zavřít|close"))
        return f"posted: https://www.instagram.com/{want}/"
    finally:
        tab.close()


# ── LinkedIn posts: the profile's "Start a post", or a company page's admin "Create" ──

LI_START = r"""[...document.querySelectorAll('main button, main [role=button], [role=main] button, [role=main] [role=button], main a, main div[tabindex], button, [role=button]')].find(b => /^(start a post|začít příspěvek|začněte příspěvek|vytvořit příspěvek|create a post|create|vytvořit)$/i.test((b.innerText || b.getAttribute('aria-label') || '').trim()))"""
#: a page's Create menu: the item whose first line is "Start a post" (a description line follows it)
LI_MENU_POST = r"""[...document.querySelectorAll('[role=menu] [role=menuitem], [role=menu] button, .artdeco-dropdown__content button, .artdeco-dropdown__content [role=button], [role=dialog] button, [role=dialog] a, [role=dialog] [role=button]')].filter(e => e.offsetParent !== null).find(b => /^(start a post|začít příspěvek|příspěvek|post)$/i.test(((b.innerText || '').split('\n')[0] || '').trim()))"""
#: the editor: in a dialog (older layout) or LinkedIn's composer at /sharing/compose (a tiptap/ProseMirror box, no
#: dialog role); comment boxes under feed posts sit in forms and are never it
LI_BOX = r"""[...document.querySelectorAll('[role=dialog] [role=textbox][contenteditable=true], [contenteditable=true].ProseMirror, [contenteditable=true][role=textbox]')].filter(x => !x.closest('form, .comments-comment-box')).pop()"""
#: the keyboard focus is in the editor
LI_FOCUSED = f"""(() => {{ const x = {LI_BOX}; const a = document.activeElement; return !!x && !!a && (a === x || x.contains(a)); }})()"""
#: the composer around the editor: the nearest block that also holds the Post button (it shows the author too)
LI_DIALOG = f"""(() => {{ let e = ({LI_BOX}); while (e && !(e.querySelectorAll && [...e.querySelectorAll('button')].some(b => /^(post|zveřejnit|publikovat)$/i.test((b.innerText || '').trim())))) e = e.parentElement; return e; }})()"""
LI_MEDIA = f"""[...((({LI_DIALOG}) || document.createElement('div')).querySelectorAll('button[aria-label]'))].find(b => /media|photo|médi|fotk/i.test(b.getAttribute('aria-label')))"""
LI_FILE = r"""[...document.querySelectorAll('input[type=file]')].filter(f => /image/.test(f.accept || 'image')).pop()"""
#: the media or document step's Next / Done: the button that has a Back button beside it (the feed has other "Next"
#: buttons); OFF = also while it is still disabled (a video loading)
LI_STEP = r"""(() => { const t = (b) => (b.innerText || '').trim(); const near = (b) => { for (let i = 0, p = b.parentElement; i < 3 && p; i++, p = p.parentElement) if ([...p.querySelectorAll('button')].some(x => /^(back|zpět)$/i.test(t(x)))) return true; return false; };
  return [...document.querySelectorAll('button')].find(b => b.offsetParent !== null && (OFF || !b.disabled) && /^(next|další|done|hotovo)$/i.test(t(b)) && near(b)) || null; })()"""
LI_NEXT = LI_STEP.replace("OFF", "false")
LI_STEP_OPEN = LI_STEP.replace("OFF", "true")
#: the composer shows the author's name above the editor: walk up from the editor while the block stays small (the
#: page itself also shows the name, in the profile card) until it holds both the name and the Post button
LI_AUTHOR = f"""(() => {{ const name = NAME; let e = ({LI_BOX});
  for (let i = 0; e && i < 16 && (e.innerText || '').length < 2000; i++, e = e.parentElement) {{
    const t = (e.innerText || '').replace(/\\s+/g, ' ').toLowerCase();
    if (t.includes(name) && [...e.querySelectorAll('button')].some(b => /^(post|zveřejnit|publikovat)$/i.test((b.innerText || '').trim()))) return true;
  }}
  return false; }})()"""
LI_POST = f"""[...((({LI_DIALOG}) || document.createElement('div')).querySelectorAll('button'))].find(b => /^(post|zveřejnit|publikovat)$/i.test((b.innerText || '').trim()))"""


#: the composer's row of content types is folded behind this button ("More" in a page's editor); "Document" ("Add a
#: document" for a page) is a link or button in that row
LI_MORE = f"""[...((({LI_DIALOG}) || document.createElement('div')).querySelectorAll('button[aria-label]'))].find(b => /^(expand content types|rozbalit typy obsahu|more$|další$)/i.test(b.getAttribute('aria-label')))"""
LI_DOCUMENT = r"""[...document.querySelectorAll('a[aria-label], button[aria-label]')].filter(e => e.offsetParent !== null).find(b => /^(document|dokument|add a document|přidat dokument)$/i.test(b.getAttribute('aria-label')))"""
LI_CHOOSE = r"""[...document.querySelectorAll('button, label, a')].filter(e => e.offsetParent !== null).find(b => /^(choose file|vybrat soubor|zvolit soubor)$/i.test((b.innerText || '').trim()))"""
LI_DOC_TITLE = r"""[...document.querySelectorAll('input')].filter(e => e.offsetParent !== null).find(i => /title|název|titul/i.test(i.getAttribute('aria-label') || i.placeholder || ''))"""
LI_POSTED = r"""/post successful|view post|příspěvek byl úspěšně|zobrazit příspěvek/i.test(document.body.innerText)"""


#: the video editor's Thumbnail button, the panel's "Add video thumbnail" (opens the file chooser) and its Add
LI_THUMB = r"""[...document.querySelectorAll('button')].filter(e => e.offsetParent !== null).find(b => /^(video thumbnail|thumbnail|miniatura videa|miniatura|náhled)$/i.test((b.getAttribute('aria-label') || b.innerText || '').trim()))"""  # a page's editor says "Video thumbnail"
LI_THUMB_PICK = r"""[...document.querySelectorAll('button, a, label, [role=button]')].filter(e => e.offsetParent !== null).find(b => /^(add video thumbnail|change video thumbnail|přidat miniaturu videa|změnit miniaturu videa)$/i.test((b.innerText || '').trim()))"""
LI_THUMB_ADD = r"""[...document.querySelectorAll('button')].filter(e => e.offsetParent !== null).find(b => /^(add|přidat)$/i.test((b.innerText || '').trim()))"""


def _li_document(tab: "Tab", path: str, title: str) -> None:
    """LinkedIn's "Share a document": choose the PDF, give it a title, Done; ends back in the post editor."""
    _uncover(tab, LI_MORE, "LinkedIn's content types button")
    tab.click(LI_MORE)
    time.sleep(2)
    if not tab.click(LI_DOCUMENT):
        raise SystemExit("LinkedIn's editor offers no Document here; nothing was posted")
    if not tab.wait(LI_CHOOSE, 20):
        raise SystemExit("LinkedIn's 'Share a document' step did not open; nothing was posted")
    tab.choose(LI_CHOOSE, [path])
    if not tab.wait(LI_DOC_TITLE, 180):
        raise SystemExit("LinkedIn did not take the document (no title field appeared); nothing was posted")
    tab.click(LI_DOC_TITLE)
    time.sleep(0.5)
    tab.cdp.call("Input.insertText", {"text": title}, target_id=tab.id)
    time.sleep(1)
    if _norm(tab.js(f"(({LI_DOC_TITLE}) || {{}}).value || ''") or "") != _norm(title):
        raise SystemExit("the document's title field does not hold the title; nothing was posted")
    if not tab.wait(LI_NEXT, 120) or not tab.click(LI_NEXT):
        raise SystemExit("no Done button after the document's title; nothing was posted")


def linkedin_post(d: dict, send: bool) -> str:
    page = d["kind"] == "linkedin-page-post"
    # a page's own address takes its admin to the admin view (LinkedIn's admin address works only with the page's number)
    url = d["target"] if page else "https://www.linkedin.com/feed/"
    tab = Tab(url, "linkedin")
    try:
        tab.wait("document.querySelector('main, [role=main]')", 30)
        time.sleep(4)
        if page and "/admin" not in (tab.js("location.href") or ""):
            raise SystemExit("this LinkedIn login does not open the page's admin view (not an admin?); nothing was posted")
        if not tab.click(LI_START):
            raise SystemExit("no 'Start a post' / 'Create' button (not a page admin, or not logged in); nothing was posted")
        time.sleep(2)
        if page and not tab.js(f"!!({LI_BOX})"):
            tab.click(LI_MENU_POST)
        if not tab.wait(LI_BOX, 30):
            raise SystemExit("the post editor did not open; nothing was posted")
        if not tab.js(LI_AUTHOR.replace("NAME", json.dumps(_norm(d["expected_name"]).lower()))):
            tab.key("Escape")
            raise SystemExit(f"the editor does not show {d['expected_name']!r} as the author; refusing to post")
        images = [m["path"] for m in d.get("media") or []]
        video = any(_is_video(m) for m in d.get("media") or [])
        document = images and images[0].lower().endswith(".pdf")
        if document:
            _li_document(tab, images[0], (d.get("options") or {}).get("document_title") or "Document")
            if not tab.wait(LI_BOX, 60):
                raise SystemExit("LinkedIn's editor did not come back after the document; nothing was posted")
        elif images:
            _uncover(tab, LI_MEDIA, "LinkedIn's Media button")
            tab.click(LI_MEDIA)
            if not tab.wait(LI_FILE, 15):
                raise SystemExit("no photo field in LinkedIn's editor; nothing was posted")
            tab.upload(LI_FILE, images)
            if not tab.wait(LI_STEP_OPEN, 120):  # LinkedIn shows the files in a step of their own (Back / Next)
                raise SystemExit("LinkedIn did not take the files (its media step did not open); nothing was posted")
            time.sleep(2)
            if video and d.get("cover_path"):  # Editor > Thumbnail > Add video thumbnail > Add
                if not tab.wait(LI_THUMB, 120):
                    raise SystemExit("LinkedIn's video editor has no Thumbnail button; nothing was posted")
                tab.click(LI_THUMB)
                if not tab.wait(LI_THUMB_PICK, 20):
                    raise SystemExit("LinkedIn's thumbnail panel did not open; nothing was posted")
                tab.choose(LI_THUMB_PICK, [d["cover_path"]])
                if not tab.wait(f"(() => {{ const b = {LI_THUMB_ADD}; return !!b && !b.disabled; }})()", 60):
                    raise SystemExit("LinkedIn did not take the thumbnail picture; nothing was posted")
                tab.click(LI_THUMB_ADD)
                time.sleep(3)
            end = time.monotonic() + (600 if video else 60)  # the media step's Next waits for a video to load
            while time.monotonic() < end:
                if tab.js(f"!!({LI_BOX})") and not tab.js(f"!!({LI_STEP_OPEN})"):
                    break
                tab.click(LI_NEXT)
                time.sleep(3)
            if not tab.wait(LI_BOX, 30):
                raise SystemExit("LinkedIn's editor did not come back after the photos; nothing was posted")
        # files first, text after: a link typed into an editor without files becomes a link card, and LinkedIn then
        # offers no Media button any more
        typed = ""
        for attempt in range(2):  # LinkedIn redraws the composer after files; text typed before it has focus is lost
            time.sleep(1.5)
            for _ in range(5):
                tab.click(LI_BOX)
                time.sleep(0.6)
                if tab.js(LI_FOCUSED):
                    break
            # always from an empty editor: LinkedIn brings back an unsent draft, and a second try follows a first
            if attempt or _norm(tab.js(f"(({LI_BOX}) || {{}}).innerText || ''") or ""):
                tab.js(f"(() => {{ const x = {LI_BOX}; x.focus(); document.execCommand('selectAll'); document.execCommand('delete'); return true; }})()")
                time.sleep(0.5)
            tab.type_lines(d["text"], newline_shift=False)
            time.sleep(1.5)
            typed = tab.js(f"(() => {{ const x = {LI_BOX}; return x ? x.innerText : ''; }})()") or ""
            if _norm(d["text"])[:200] in _norm(typed):
                break
        else:
            raise SystemExit(f"the editor does not contain the approved text (it shows {_norm(typed)[:60]!r}); nothing was posted")
        _uncover(tab, LI_POST, "LinkedIn's Post button")
        if not tab.js(f"!!({LI_BOX})"):
            raise SystemExit("LinkedIn's editor closed while its suggestions were being closed; nothing was posted")
        if images:  # the text must have survived the photo step
            typed = tab.js(f"(() => {{ const x = {LI_BOX}; return x ? x.innerText : ''; }})()") or ""
            if _norm(d["text"])[:200] not in _norm(typed):
                raise SystemExit(f"LinkedIn dropped the text while adding the photos (it shows {_norm(typed)[:60]!r}); nothing was posted")
        if not tab.wait(f"(() => {{ const b = {LI_POST}; return !!b && !b.disabled; }})()", 600 if video else 60):
            raise SystemExit("the Post button is missing or disabled; nothing was posted")
        if not send:  # empty the editor first, so LinkedIn has no draft to keep
            tab.js(f"(() => {{ const x = {LI_BOX}; x.focus(); document.execCommand('selectAll'); document.execCommand('delete'); return true; }})()")
            time.sleep(1)
            tab.key("Escape")
            time.sleep(1)
            tab.click(r"""[...document.querySelectorAll('[role=alertdialog] button, [role=dialog] button, button')].find(b => /^(discard|zahodit|zrušit)$/i.test((b.innerText || '').trim()))""")
            what = " and document" if document else (" and video with thumbnail" if d.get("cover_path") else " and video") if video else " and photos" if images else ""
            return f"check ok: editor opened as {d['expected_name']}, text{what} in, Post ready; discarded, nothing posted"
        tab.click(LI_POST)
        if not tab.wait(f"!({LI_BOX})", 120):
            raise unknown("LinkedIn's editor did not close after Post")
        if video:  # LinkedIn uploads the video after the editor closes; leaving the page earlier loses it
            if not tab.wait(LI_POSTED, 900):
                raise unknown("LinkedIn did not say the video post went up within 15 minutes")
        return "posted"
    finally:
        tab.close()


# ── replies to comments (inbox): Facebook, Instagram, LinkedIn, in the account's browser ──

#: the comment block that shows the commenter's name, its own Reply link, and the text box that opens under it
REPLY_LINK = r"""((name) => {
  const blocks = [...document.querySelectorAll('[role=article], li, article, .comments-comment-item, .comments-comment-entity')]
    .filter(b => (b.innerText || '').toLowerCase().includes(name.toLowerCase()));
  blocks.sort((a, b) => a.innerText.length - b.innerText.length);  // the innermost block = that comment
  for (const b of blocks) {
    const r = [...b.querySelectorAll('[role=button], button, span[role=button]')].find(x => /^(odpovědět|reply|odpověď)$/i.test((x.innerText || x.getAttribute('aria-label') || '').trim()));
    if (r) return r;
  }
  return null;
})"""
FOCUSED_BOX = r"""(() => { const a = document.activeElement; return a && (a.isContentEditable || a.tagName === 'TEXTAREA') ? a : null; })()"""
SUBMIT = {"instagram": r"""[...document.querySelectorAll('[role=button], button')].find(b => /^(zveřejnit|post|odeslat)$/i.test((b.innerText || '').trim()) && !b.disabled)""",
          "linkedin": r"""(() => { const a = document.activeElement; const f = a && a.closest('form'); return f && [...f.querySelectorAll('button')].find(b => /^(odpovědět|reply|zveřejnit|post)$/i.test((b.innerText || '').trim()) && !b.disabled); })()"""}


def comment_reply(d: dict, send: bool) -> str:
    site = d["kind"].split("-")[0]
    name = _norm(d["expected_name"])
    tab = Tab(d["target"], site)
    try:
        tab.wait("document.readyState === 'complete'", 30)
        time.sleep(4)
        link = f"({REPLY_LINK})({json.dumps(name)})"
        if not tab.wait(link, 20):
            raise SystemExit(f"no comment by {name!r} with a Reply button on that page; nothing was posted")
        tab.click(link)
        if not tab.wait(FOCUSED_BOX, 15):
            raise SystemExit("the reply box did not open; nothing was posted")
        tab.type_lines(d["text"], newline_shift=True)
        time.sleep(1.5)
        typed = tab.js(f"(() => {{ const x = {FOCUSED_BOX}; return x ? (x.innerText || x.value || '') : ''; }})()") or ""
        if _norm(d["text"])[:200] not in _norm(typed):
            raise SystemExit("the reply box does not contain the approved text; nothing was posted")
        if not send:
            tab.js(f"(() => {{ const x = {FOCUSED_BOX}; if (x) {{ if (x.isContentEditable) x.innerText = ''; else x.value = ''; }} return true; }})()")
            return f"check ok: comment by {name} found, reply box opened, text typed; cleared, nothing posted"
        if site == "facebook":
            tab.key("Enter")  # Facebook sends a comment reply with Enter (new lines were Shift+Enter)
        elif not tab.click(SUBMIT[site]):
            raise SystemExit("no enabled Post/Reply button next to the reply box; nothing was posted")
        time.sleep(4)
        if tab.js(f"(() => {{ const x = {FOCUSED_BOX}; return !!x && (x.innerText || x.value || '').trim().length > 0; }})()"):
            raise unknown("the reply text is still in the box after sending")
        return "posted"
    finally:
        tab.close()


#: of the elements `ELS`, the first one that sits in a block showing `snippet` (the post it belongs to)
IN_POST = r"""((els, snippet) => els.find(e => { if (!snippet) return true;
  for (let i = 0, p = e; i < 16 && p; i++, p = p.parentElement) {
    const t = (p.innerText || '').replace(/\s+/g, ' ').toLowerCase();
    if (t.length > 9000) return false;
    if (t.includes(snippet)) return true; }
  return false; }))"""
FB_COMMENT_BOXES = r"""[...document.querySelectorAll('[role=main] [role=textbox][contenteditable=true]')].filter(e => e.offsetParent !== null && /koment|comment/i.test(e.getAttribute('aria-label') || e.getAttribute('aria-placeholder') || ''))"""
LI_COMMENT_BUTTONS = r"""[...document.querySelectorAll('main button, [role=main] button')].filter(e => e.offsetParent !== null && /^(comment|komentovat|okomentovat|komentář)$/i.test((e.getAttribute('aria-label') || e.innerText || '').trim()))"""
LI_COMMENT_SEND = r"""(() => { let p = document.activeElement; for (let i = 0; i < 8 && p; i++, p = p.parentElement) { const b = [...p.querySelectorAll('button')].find(x => x.offsetParent !== null && !x.disabled && /^(comment|komentovat|okomentovat|post|zveřejnit|přidat komentář)$/i.test((x.innerText || '').trim())); if (b) return b; } return null; })()"""
IG_GRID = r"""[...document.querySelectorAll('main a[href*="/p/"], main a[href*="/reel/"]')].filter(a => !a.querySelector('svg[aria-label*="ipnut"], svg[aria-label*="inned"]')).map(a => a.href)"""
IG_COMMENT = r"""[...document.querySelectorAll('textarea')].find(t => /koment|comment/i.test(t.getAttribute('aria-label') || t.placeholder || ''))"""


def _typed(tab: "Tab") -> str:
    return tab.js(f"(() => {{ const x = {FOCUSED_BOX}; return x ? (x.innerText || x.value || '') : ''; }})()") or ""


def own_comment(post: dict, text: str, send: bool) -> str:
    """The first comment under the account's own newest post (Instagram, Facebook, LinkedIn). When sending, the post
    must show the text that was just posted, so the comment can never land under an older post; a check (send=False)
    opens the comment box of the newest post and leaves it empty."""
    site = post["kind"].split("-")[0]
    snippet = _norm(post["text"])[:60].lower() if send else ""
    if post["kind"] == "linkedin-page-post":
        raise SystemExit("first comments on a LinkedIn company page are not built yet (LinkedIn may post them as the person)")
    url = post["target"].rstrip("/") + "/recent-activity/all/" if site == "linkedin" else post["target"]
    tab = Tab(url, site)
    try:
        for attempt in range(10 if send else 1):  # a video shows on the page only after the network has processed it
            if attempt:
                time.sleep(30)
                tab.js("location.reload() || true")
            tab.wait("document.readyState === 'complete'", 30)
            time.sleep(6)
            if site == "instagram":
                links = (tab.js(IG_GRID) or [])[:1]
                if not links:
                    continue
                tab.js(f"location.href = {json.dumps(links[0])}")
                if not tab.wait(IG_COMMENT, 30):
                    continue
                caption = _norm(tab.js("(document.querySelector('h1') || document.querySelector('article') || {}).innerText || ''") or "").lower()
                if snippet and snippet not in caption:
                    tab.js(f"location.href = {json.dumps(url)}")
                    continue
                box = IG_COMMENT
            elif site == "facebook":
                tab.js("window.scrollBy(0, 700) || true")
                time.sleep(3)
                box = f"({IN_POST})({FB_COMMENT_BOXES}, {json.dumps(snippet)})"
            else:
                box = f"({IN_POST})({LI_COMMENT_BUTTONS}, {json.dumps(snippet)})"
            if tab.js(f"!!({box})"):
                break
        else:
            raise SystemExit("the new post is not on the account's page yet" if send else "no post with a comment box on the account's page")
        if site == "facebook":  # the box names who comments ("Comment as <name>"): the Page or the person, as expected
            label = _norm(tab.js(f"(({box}) || {{getAttribute: () => ''}}).getAttribute('aria-label') || ''") or "").lower()
            if _norm(post["expected_name"]).lower() not in label:
                raise SystemExit(f"Facebook's comment box says {label[:60]!r}, not {post['expected_name']!r}; refusing")
        tab.click(box)
        if not tab.wait(FOCUSED_BOX, 15):
            raise SystemExit("the comment box did not open")
        if site == "facebook" and not send:  # Facebook's box cannot be emptied by script, so a check types nothing
            return "check ok: the newest post's comment box opens; nothing typed"
        tab.type_lines(text, newline_shift=True)
        time.sleep(1.5)
        if _norm(text)[:200] not in _norm(_typed(tab)):
            raise SystemExit("the comment box does not contain the approved text")
        if not send:
            tab.js(f"(() => {{ const x = {FOCUSED_BOX}; if (!x) return true; if (x.isContentEditable) {{ document.execCommand('selectAll'); document.execCommand('delete'); }} "
                   "else { Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(x, ''); x.dispatchEvent(new Event('input', {bubbles: true})); } return true; })()")
            return "check ok: the newest post's comment box opened, text typed and cleared; nothing posted"
        if site == "facebook":
            tab.key("Enter")
        elif not tab.click(SUBMIT["instagram"] if site == "instagram" else LI_COMMENT_SEND):
            raise SystemExit("no enabled button to send the comment")
        time.sleep(5)
        if _norm(_typed(tab)):
            raise unknown("the comment is still in its box after sending")
        return "posted"
    finally:
        tab.failed = False  # the post itself is out; a failed comment must not look like a failed post
        tab.close()


# ── Meta Business Suite: Instagram and Facebook Page posts through business.facebook.com, in the browser of a
# Facebook login that manages the Page (the Instagram account is linked to it there, so its own login is not needed) ──

MBS_POST = "https://business.facebook.com/latest/composer/"
MBS_REEL = "https://business.facebook.com/latest/reels_composer/"
#: the "Publish via" picker: which of the Page and its Instagram account the post goes to
MBS_VIA = r"""[...document.querySelectorAll('[role=combobox]')].find(e => e.offsetParent !== null && e.getBoundingClientRect().y < 400 && !e.isContentEditable && !e.querySelector('[contenteditable]') && e.tagName !== 'INPUT')"""
MBS_OPTIONS = r"""[...document.querySelectorAll('[role=option]')].filter(o => o.offsetParent !== null && !/^(uložit předvolby|save preferences)/i.test((o.innerText || '').trim()))"""
MBS_TEXT = r"""[...document.querySelectorAll('[contenteditable=true]')].filter(e => e.offsetParent !== null)[0]"""


def _mbs_button(pattern: str, where: str = "") -> str:
    """The visible button whose own text matches `pattern` (zero-width spaces ignored); `where` filters by position."""
    return (r"""[...document.querySelectorAll('[role=button], button')].filter(b => b.offsetParent !== null"""
            + (f" && ({where})" if where else "")
            + r""").find(b => new RegExp('""" + pattern + r"""', 'i').test((b.innerText || b.getAttribute('aria-label') || '').replace(/[​\s]+/g, ' ').trim()))""")


MBS_ADD_MEDIA = _mbs_button("^(přidat fotku/video|add photo/video)$")
MBS_ADD_VIDEO = _mbs_button("^(přidání videa|přidat video|add video)$")
MBS_ADD_COVER = _mbs_button("^(nahrát obrázek|upload image)$")  # the thumbnail section's tab
#: inside that tab, the link that opens the file chooser
MBS_COVER_LINK = r"""[...document.querySelectorAll('a')].filter(a => a.offsetParent !== null).find(a => /^(nahrát obrázek|upload image)$/i.test((a.innerText || '').trim()))"""
MBS_REMOVE = r"""[...document.querySelectorAll('[role=button], button')].filter(b => b.offsetParent !== null && /^(odebrat fotku|odebrat video|odstranit|remove photo|remove video|remove)$/i.test((b.innerText || b.getAttribute('aria-label') || '').replace(/[​\s]+/g, ' ').trim())).length"""
MBS_NEXT = _mbs_button("^(další|next)$", "b.getBoundingClientRect().y > 600")
MBS_SHARE_NOW = _mbs_button("^(sdílet nyní|share now)$")
MBS_PUBLISH_POST = _mbs_button("^(zveřejnit|publish)$")
MBS_PUBLISH_REEL = _mbs_button("^(sdílet|share)$", "b.getBoundingClientRect().y > 600")
MBS_CANCEL = _mbs_button("^(zrušit|cancel|zpět|back)$", "b.getBoundingClientRect().y > 600")
MBS_DISCARD = _mbs_button("^(zahodit změny|discard changes|discard|zahodit)$")
MBS_PROBLEM = r"""[...document.querySelectorAll('[role=alert], [role=dialog]')].map(e => e.innerText).join(' ')"""
MBS_FAILED = r"""/nepodařilo|nelze zveřejnit|could not|couldn't|something went wrong|něco se pokazilo/i.test(""" + MBS_PROBLEM + ")"


def _mbs_ready(button: str) -> str:
    return f"(() => {{ const b = {button}; return !!b && b.getAttribute('aria-disabled') !== 'true'; }})()"


def _mbs_pick(tab: "Tab", asset: str) -> None:
    """Leave exactly `asset` ticked in "Publish via" (Business Suite remembers the last choice)."""
    if not tab.wait(MBS_VIA, 40):
        raise SystemExit("Meta Business Suite did not open its composer (is the Facebook login signed in?); nothing was posted")
    tab.click(MBS_VIA)
    if not tab.wait(f"({MBS_OPTIONS}).length > 0", 15):
        raise SystemExit("the 'Publish via' list did not open; nothing was posted")
    names = tab.js(f"({MBS_OPTIONS}).map(o => (o.innerText || '').trim())") or []
    if asset not in names:
        tab.key("Escape")
        raise SystemExit(f"Meta Business Suite does not offer {asset!r} here (it offers {names}); nothing was posted")
    for name in names:
        one = f"({MBS_OPTIONS}).find(o => (o.innerText || '').trim() === {json.dumps(name)})"
        on = tab.js(f"(() => {{ const o = {one}; return !!o && o.getAttribute('aria-selected') === 'true'; }})()")
        if bool(on) != (name == asset):
            tab.click(one)
            time.sleep(1.5)
    tab.key("Escape")
    time.sleep(1.5)
    shown = _norm((tab.js(f"(({MBS_VIA}) || {{}}).innerText || ''") or "").replace("​", ""))
    if shown != asset:
        raise SystemExit(f"'Publish via' shows {shown!r}, not only {asset!r}; nothing was posted")


MBS_STORY = "https://business.facebook.com/latest/story_composer/"
MBS_MEDIA_EDIT = _mbs_button("^(upravit|edit)$", "b.getBoundingClientRect().x > 250")  # the file's own Edit, not the menu's
MBS_FB_LINK = _mbs_button("^(přidejte odkaz|přidat odkaz|add link)$")
MBS_DIALOG = "[...document.querySelectorAll('[role=dialog]')].filter(e => e.offsetParent !== null).pop()"
MBS_MORE_STICKERS = _mbs_button("^(další samolepky|more stickers)$", "!!b.closest('[role=dialog]')")
MBS_LINK_STICKER = _mbs_button("^(odkaz|link)$", "!!b.closest('[role=dialog]')")
MBS_INPUTS = "[...document.querySelectorAll('input:not([type]), input[type=text], input[type=url]')].filter(e => e.offsetParent !== null)"
MBS_APPLY = _mbs_button("^(použít|apply)$", "b.getAttribute('aria-disabled') !== 'true'")
MBS_SHARE_NOW_STORY = _mbs_button("^(sdílet|share)$", "b.getBoundingClientRect().y < 600 && b.getBoundingClientRect().x > 250")
MBS_SHARE_STORY = _mbs_button("^(sdílet|share)$", "b.getBoundingClientRect().y > 600")
MBS_MENTION = _mbs_button("^(zmínit|mention)$", "!!b.closest('[role=dialog]')")
#: a story file is taken once its own Edit button is there (Remove shows while it still uploads) and no upload is running
MBS_STORY_EDITS = MBS_MEDIA_EDIT.replace(".find(", ".filter(").rstrip() + ".length"
MBS_UPLOADING = r"""/nahrávají se média|nahrává se|uploading media|uploading/i.test(document.body.innerText)"""


def _mbs_sticker(text: str) -> str:
    """The sticker on the story picture (right side of the editor) that shows `text` (case ignored)."""
    # the sticker is a box marked data-interactable, placed by its margins; wrappers around it have no size
    return ("[...document.querySelectorAll('[role=dialog] [data-interactable]')].filter(e => e.getBoundingClientRect().width > 0 "
            f"&& (e.innerText || '').toLowerCase().includes({json.dumps(text.lower())}) && e.getBoundingClientRect().x > 1000)"
            ".sort((a, b) => a.getBoundingClientRect().width - b.getBoundingClientRect().width)[0]")


def _mbs_spot(share: float) -> str:
    """The point at `share` of the story picture's height, in its middle."""
    return ("(() => { const p = [...document.querySelectorAll('[role=dialog] img, [role=dialog] canvas, [role=dialog] video')]"
            ".filter(e => e.offsetParent !== null && e.getBoundingClientRect().x > 1000).sort((a, b) => b.getBoundingClientRect().height - a.getBoundingClientRect().height)[0]; "
            f"if (!p) return null; const r = p.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height * {share}]; }})()")


#: the link sticker's own little window (inside the editor), and the mention search box
MBS_LINK_POP = r"""[...document.querySelectorAll('div')].filter(e => e.offsetParent !== null && e.querySelector('input') && /^(přidat samolepku odkazu|add link sticker)/i.test((e.innerText || '').trim())).sort((a, b) => a.innerText.length - b.innerText.length)[0]"""
MBS_MENTION_BOX = f"({MBS_INPUTS}).find(i => /hledat|search/i.test(i.placeholder || i.getAttribute('aria-label') || ''))"


def _type_into(tab: "Tab", field, text: str, what: str) -> None:
    """Click a text field (an index among the visible ones, or an expression) and type `text` into it."""
    field = f"({MBS_INPUTS})[{field}]" if isinstance(field, int) else field
    if not tab.click(field):
        raise SystemExit(f"no field for the {what}; nothing was posted")
    time.sleep(0.5)
    tab.type_lines(text, newline_shift=False)
    time.sleep(0.8)
    if text not in (tab.js(f"(({field}) || {{}}).value || ''") or ""):
        raise SystemExit(f"the {what} field does not hold {text!r}; nothing was posted")


def _moved(tab: "Tab", sticker: str, to: str) -> None:
    """Drag a sticker and make sure it really went down (it starts in the middle of the picture)."""
    y = lambda: tab.js(f"(() => {{ const e = {sticker}; return e ? e.getBoundingClientRect().y : null; }})()")  # noqa: E731
    before = y()
    tab.drag(sticker, to)
    time.sleep(1)
    after = y()
    if before is None or after is None or after - before < 40:
        raise SystemExit(f"could not move the sticker down on the picture ({before} -> {after}); nothing was posted")


def _mbs_story_frame(tab: "Tab", i: int, mention: str, link: str, label: str, instagram: bool = True) -> str:
    """Stickers on frame i in Business Suite's picture editor: a mention (the account or Page whose first line in
    the search list is exactly `mention`) moved low, and a link sticker moved just above it. Both start in the middle,
    over the picture's own text."""
    edit = f"[...document.querySelectorAll('[role=button], button')].filter(b => b.offsetParent !== null && b.getBoundingClientRect().x > 250 && /^(upravit|edit)$/i.test((b.innerText || '').trim()))[{i}]"
    if not tab.click(edit) or not tab.wait(MBS_MENTION, 20):
        raise SystemExit(f"the editor of story frame {i + 1} did not open (a video?); nothing was posted")
    if mention:
        tab.click(MBS_MENTION)
        if not tab.wait(f"({MBS_INPUTS}).length >= 1", 15):
            raise SystemExit("the mention sticker asks for no name; nothing was posted")
        if not tab.wait(MBS_MENTION_BOX, 15):
            raise SystemExit("the mention sticker has no search box; nothing was posted")
        _type_into(tab, MBS_MENTION_BOX, mention, "mention")
        items = "[...document.querySelectorAll('[role=option], li, [role=button]')].filter(e => e.offsetParent !== null)"
        lines = "(e.innerText || '').trim().split('\\n').map(l => l.trim())"
        item = f"{items}.filter(e => {lines}[0].toLowerCase() === {json.dumps(mention.lower())}).pop()"
        if not instagram:  # the Page search finds Pages by handle only; the Page shows under its name: the first Page listed
            item = f"{items}.find(e => /^(stránka|page)\\b/i.test({lines}[1] || ''))"
        if not tab.wait(item, 20):
            raise SystemExit(f"the mention list does not offer {mention!r}; nothing was posted")
        mention = tab.js(f"(e => {lines}[0])({item})") or mention
        tab.click(item)
        time.sleep(2)
        if not tab.wait(_mbs_sticker(mention), 10):
            raise SystemExit(f"the mention of {mention!r} is not on frame {i + 1}; nothing was posted")
        _moved(tab, _mbs_sticker(mention), _mbs_spot(0.88))
    if link:
        tab.click(_mbs_button("^(další samolepky|more stickers)$", "!!b.closest('[role=dialog]')"))
        if not tab.wait(MBS_LINK_STICKER, 15):
            raise SystemExit("the story editor offers no link sticker; nothing was posted")
        tab.click(MBS_LINK_STICKER)
        if not tab.wait(MBS_LINK_POP, 15):
            raise SystemExit("the link sticker asks for no link; nothing was posted")
        _type_into(tab, f"({MBS_LINK_POP}).querySelectorAll('input')[0]", link, "sticker link")
        if label:
            _type_into(tab, f"({MBS_LINK_POP}).querySelectorAll('input')[1]", label, "sticker text")
        apply = f"[...({MBS_LINK_POP}).querySelectorAll('[role=button], button')].find(b => /^(použít|apply)$/i.test((b.innerText || '').trim()) && b.getAttribute('aria-disabled') !== 'true')"
        if not tab.wait(apply, 10) or not tab.click(apply) or not tab.wait(f"!({MBS_LINK_POP})", 10):
            raise SystemExit("the link sticker's Apply did not take the link; nothing was posted")
        sticker = _mbs_sticker(label or "🔗")
        if not tab.wait(sticker, 10):
            raise SystemExit("the link sticker is not on the picture; nothing was posted")
        _moved(tab, sticker, _mbs_spot(0.76))
    if not tab.click(MBS_APPLY):
        raise SystemExit("the story editor's Apply did not respond; nothing was posted")
    if not tab.wait(f"!({MBS_DIALOG})", 15):
        raise SystemExit("the story editor did not close after Apply; nothing was posted")
    return mention


def _mbs_fb_link(tab: "Tab", link: str) -> None:
    """Facebook's swipe-up link on the first frame ('Add link'; Instagram does not show it)."""
    field = f"(({MBS_DIALOG}) || document).querySelector('input[type=url]')"
    for _ in range(3):  # right after the sticker editor closes, the first click only shows a hint bubble
        time.sleep(3)
        if tab.click(MBS_FB_LINK) and tab.wait(field, 10):
            break
    else:
        raise SystemExit("the story's 'Add link' did not open; nothing was posted")
    _type_into(tab, field, link, "story link")
    tab.click(MBS_APPLY)
    if not tab.wait(f"!({MBS_DIALOG})", 15):
        raise SystemExit("the link window did not close after Apply; nothing was posted")


def business_suite(d: dict, send: bool) -> str:
    """An Instagram post or reel, or a Facebook Page post, through Meta Business Suite."""
    acc = json.loads(os.environ.get("PUBLISHER_ACCOUNT_JSON") or "{}")
    instagram = d["kind"].startswith("instagram")
    asset = (acc.get("handle") if instagram else acc.get("label")) or d["expected_name"]
    files = [m["path"] for m in d.get("media") or []]
    # a single video on the Page is a reel too (Facebook turns every video into one); reels take a cover
    reel = d["kind"] == "instagram-reel" or (d["kind"] == "facebook-page-post" and len(files) == 1 and _is_video(d["media"][0]))
    cover = d.get("cover_path")
    if d["kind"].endswith("-story"):
        return _mbs_story(d, send, asset, files, instagram)
    tab = Tab(MBS_REEL if reel else MBS_POST, "facebook")
    try:
        tab.wait("document.readyState === 'complete'", 40)
        time.sleep(6)
        if "business.facebook.com" not in (tab.js("location.host") or ""):
            raise SystemExit("the Facebook login is not signed in to Meta Business Suite; nothing was posted")
        _mbs_pick(tab, asset)
        for i, f in enumerate(files):
            if reel:
                tab.choose(MBS_ADD_VIDEO, [f])
                if not tab.wait(r"/100\s*%|1080\s*x/.test(document.body.innerText)", 600):
                    raise SystemExit("Meta Business Suite did not finish taking the video; nothing was posted")
            else:
                before = tab.js(MBS_REMOVE) or 0
                tab.choose(MBS_ADD_MEDIA, [f])
                if not tab.wait(f"({MBS_REMOVE}) > {before}", 600 if f.lower().endswith(".mp4") else 120):
                    raise SystemExit(f"Meta Business Suite did not take file {i + 1}; nothing was posted")
            time.sleep(2)
        if cover:
            if not reel:
                raise SystemExit("a cover picture goes with a reel; nothing was posted")
            if not tab.wait(MBS_ADD_COVER, 180):  # the thumbnail choices appear once the video is processed
                raise SystemExit("no 'Upload image' for the reel's cover in Meta Business Suite; nothing was posted")
            tab.click(MBS_ADD_COVER)
            if not tab.wait(MBS_COVER_LINK, 20):
                raise SystemExit("the reel's 'Upload image' tab shows no upload link; nothing was posted")
            tab.choose(MBS_COVER_LINK, [cover])
            time.sleep(8)
        if d["text"]:
            tab.click(MBS_TEXT)
            time.sleep(1)
            tab.type_lines(d["text"], newline_shift=False)
            time.sleep(2)
            typed = tab.js(f"(({MBS_TEXT}) || {{}}).innerText || ''") or ""
            if _norm(d["text"])[:200] not in _norm(typed):
                raise SystemExit("the text box does not hold the approved text; nothing was posted")
            _uncover(tab, MBS_TEXT, "the text box")  # closes the list of suggested accounts after "@VisegradFund"
        if reel:
            for _ in range(3):  # Create > (Edit) > Share
                if tab.js(f"!!({MBS_SHARE_NOW})"):
                    break
                if not tab.wait(_mbs_ready(MBS_NEXT), 600):
                    raise SystemExit("the reel's Next button stays disabled; nothing was posted")
                tab.click(MBS_NEXT)
                time.sleep(6)
            if not tab.js(f"!!({MBS_SHARE_NOW})"):
                raise SystemExit("the reel did not reach its Share step; nothing was posted")
            tab.click(MBS_SHARE_NOW)  # publish now, not scheduled in Meta's own planner
            time.sleep(1.5)
        button = MBS_PUBLISH_REEL if reel else MBS_PUBLISH_POST
        if not tab.wait(_mbs_ready(button), 600):
            raise SystemExit("the Publish button stays disabled (a file not accepted?); nothing was posted")
        what = f"{len(files)} file(s)" + (", cover" if cover else "")
        if not send:
            for _ in range(3):  # Cancel (a reel steps back first), then confirm throwing the draft away
                if tab.js(f"!!({MBS_DISCARD})"):
                    break
                tab.click(MBS_CANCEL)
                time.sleep(2.5)
            tab.click(MBS_DISCARD)
            time.sleep(2)
            return f"check ok: Meta Business Suite, {asset} only, {what}, text in, {'Share' if reel else 'Publish'} ready; discarded, nothing posted"
        start = tab.js("location.href")
        tab.click(button)
        # Success shows as a new address, a toast, or the composer closing (the button and the text box are gone);
        # the 9 Dec 2026 reel went out with none of the first two, so the composer closing counts too
        said = (f"/zveřejněn|byl sdílen|byl publikován|sdílí se|se sdílí|nahrává se|published|shared|is live|ve frontě|zpracovávání reelu|zveřejní se|processing (your )?reel|will be (published|shared)/i.test("
                + MBS_PROBLEM.replace("[role=alert], [role=dialog]", "[role=alert], [role=status], [role=dialog]") + ")")
        closed = f"!({button}) && !({MBS_TEXT})"
        done = f"location.href !== {json.dumps(start)} || {said} || ({closed})"
        if not tab.wait(f"({done}) || ({MBS_FAILED})", 900):
            seen = _norm(tab.js("document.body.innerText.slice(0, 400)") or "")[:300]
            raise unknown(f"Meta Business Suite did not confirm within 15 minutes (the page shows {seen!r})")
        if tab.js(MBS_FAILED):
            raise unknown(f"Meta Business Suite reported a problem: {_norm(tab.js(MBS_PROBLEM) or '')[:120]!r}")
        return f"posted through Meta Business Suite to {asset}"
    finally:
        tab.close()


def _mbs_story(d: dict, send: bool, asset: str, files: list, instagram: bool) -> str:
    """A story (one frame per file) on the Page or its Instagram, shared now through Business Suite."""
    tab = Tab(MBS_STORY, "facebook")
    try:
        tab.wait("document.readyState === 'complete'", 40)
        time.sleep(6)
        if "business.facebook.com" not in (tab.js("location.host") or ""):
            raise SystemExit("the Facebook login is not signed in to Meta Business Suite; nothing was posted")
        _mbs_pick(tab, asset)
        for i, f in enumerate(files):
            before = tab.js(MBS_STORY_EDITS) or 0
            tab.choose(MBS_ADD_MEDIA, [f])
            if not tab.wait(f"({MBS_STORY_EDITS}) > {before} && !{MBS_UPLOADING}", 600 if f.lower().endswith(".mp4") else 120):
                raise SystemExit(f"Meta Business Suite did not take file {i + 1}; nothing was posted")
            time.sleep(2)
        opts = d.get("options") or {}
        mentioned = opts.get("mention", "")
        pictures = [i for i, m in enumerate(d.get("media") or []) if not _is_video(m)]  # a video's editor has no stickers
        for i in pictures:  # the mention on every picture frame; the link on the first one (a sticker on Instagram)
            link = opts.get("link", "") if i == pictures[0] and instagram else ""
            if opts.get("mention") or link:
                mentioned = _mbs_story_frame(tab, i, opts.get("mention", ""), link, opts.get("link_text", ""), instagram)
        if opts.get("link") and not instagram:
            _mbs_fb_link(tab, opts["link"])
        if not tab.wait(_mbs_ready(MBS_SHARE_STORY), 600):
            raise SystemExit("the story's Share button stays disabled (a file not accepted?); nothing was posted")
        what = f"{len(files)} frame(s)" + (", link" if opts.get("link") else "") + (f", mention {mentioned} on {len(pictures)} of {len(files)} frame(s)" if mentioned else "")
        if not send:
            for _ in range(3):
                if tab.js(f"!!({MBS_DISCARD})"):
                    break
                tab.click(MBS_CANCEL)
                time.sleep(2.5)
            tab.click(MBS_DISCARD)
            time.sleep(2)
            return f"check ok: Meta Business Suite story, {asset} only, {what}, Share ready; discarded, nothing posted"
        if tab.js(f"!!({MBS_SHARE_NOW_STORY})"):
            tab.click(MBS_SHARE_NOW_STORY)  # now, not in Meta's own planner
            time.sleep(1.5)
        start = tab.js("location.href")
        tab.click(MBS_SHARE_STORY)
        said = (f"/zveřejněn|byl sdílen|byl publikován|sdílí se|se sdílí|nahrává se|published|shared|is live/i.test("
                + MBS_PROBLEM.replace("[role=alert], [role=dialog]", "[role=alert], [role=status], [role=dialog]") + ")")
        done = f"location.href !== {json.dumps(start)} || {said} || !({MBS_SHARE_STORY})"
        if not tab.wait(f"({done}) || ({MBS_FAILED})", 900):
            seen = _norm(tab.js("document.body.innerText.slice(0, 400)") or "")[:300]
            raise unknown(f"Meta Business Suite did not confirm the story within 15 minutes (the page shows {seen!r})")
        if tab.js(MBS_FAILED):
            raise unknown(f"Meta Business Suite reported a problem: {_norm(tab.js(MBS_PROBLEM) or '')[:120]!r}")
        return f"story shared through Meta Business Suite to {asset}: {what}"
    finally:
        tab.close()


SENDERS = {"facebook-group-post": facebook_group_post, "linkedin-post": linkedin_post, "linkedin-page-post": linkedin_post, "facebook-page-post": facebook_group_post, "facebook-post": facebook_group_post,
           "instagram-post": instagram, "instagram-reel": instagram,
           "bluesky-follow": bluesky_follow, "instagram-follow": instagram_follow,
           "facebook-comment-reply": comment_reply, "instagram-comment-reply": comment_reply, "linkedin-comment-reply": comment_reply,
           "facebook-message": facebook_message,
           "linkedin-message": linkedin, "linkedin-connect": linkedin,
           "twitter-post": twitter, "twitter-reply": twitter,
           "bluesky-post": bluesky, "bluesky-reply": bluesky, "bluesky-message": bluesky}


# ── commands ──

def cmd_new(argv: list) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="agent-reach-outbox new")
    ap.add_argument("kind", choices=KINDS)
    ap.add_argument("--target", required=True)
    ap.add_argument("--expected-name", default="")
    ap.add_argument("--text", default="")
    ap.add_argument("--text-file")
    a = ap.parse_args(argv)
    text = Path(a.text_file).read_text("utf-8") if a.text_file else a.text
    d = {"kind": a.kind, "target": a.target.strip(), "expected_name": a.expected_name.strip(), "status": "draft",
         "created": dt.datetime.now().isoformat(timespec="seconds"), "result": "", "text": text}
    root().mkdir(parents=True, exist_ok=True)
    stamp = f"{dt.datetime.now():%Y%m%d-%H%M%S}-{a.kind}"
    p = root() / f"{stamp}.md"
    n = 2
    while p.exists():  # never overwrite another draft
        p = root() / f"{stamp}-{n}.md"
        n += 1
    p.write_text(render(d), "utf-8")
    print(f"draft: {p}\nOpen it, edit the text below the --- line, save. Then: agent-reach-outbox show {p.stem}")
    return 0


def cmd_show(draft: str) -> int:
    p, d = load(draft)
    print(f"draft:    {p}\nkind:     {d['kind']}\ntarget:   {d['target']}\nexpected: {d['expected_name']}\n"
          f"status:   {d['status']}\nsha:      {digest(d)}\n--- text ---\n{d['text']}\n--- end ---")
    return 0


def cmd_list() -> int:
    for p in sorted(root().glob("*.md")) if root().exists() else []:
        d = parse(p.read_text("utf-8"))
        print(f"{p.stem:42} {d['status']:8} {digest(d)}  {d['kind']:20} {d['expected_name'][:30]}")
    return 0


def _run(draft: str, send: bool, sha: str = "") -> int:
    from agent_reach.runtime import pacing
    p, d = load(draft)
    validate(d)
    if send:
        if d["status"] in ("sent", "unknown"):
            raise SystemExit(f"this draft was {d['status']}{' (it may have gone out)' if d['status'] == 'unknown' else ''}; "
                             "look at the page, then make a new draft if needed")
        if sha != digest(d):
            raise SystemExit(f"--sha {sha!r} does not match the draft ({digest(d)}): it changed since it was shown; "
                             "show it again and get a new approval")
        site = d["kind"].split("-")[0] + ":write"
        gap, extra, cap = WRITE_LIMITS[site]
        pacing.LIMITS.setdefault(site, (gap, extra, cap))
        pacing.before(site)  # at most a few posts/messages a day, never in a burst
    try:
        result = SENDERS[d["kind"]](d, send)
    except BaseException as exc:  # noqa: BLE001 - whatever happened, the draft records it
        if send:
            state = "unknown" if str(exc).startswith("UNKNOWN") or not isinstance(exc, SystemExit) else "failed"
            d.update(status=state, result=f"{dt.datetime.now():%Y-%m-%d %H:%M} {type(exc).__name__}: {exc}")
            p.write_text(render(d), "utf-8")
        raise
    if send:
        d.update(status="sent", result=f"{dt.datetime.now():%Y-%m-%d %H:%M} {result}")
        p.write_text(render(d), "utf-8")
    print(result)
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    cmd, rest = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "new":
        return cmd_new(rest)
    if cmd == "list":
        return cmd_list()
    if cmd == "show" and len(rest) == 1:
        return cmd_show(rest[0])
    if cmd == "check" and len(rest) == 1:
        return _run(rest[0], send=False)
    if cmd == "send" and len(rest) == 3 and rest[1] == "--sha":
        return _run(rest[0], send=True, sha=rest[2])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
