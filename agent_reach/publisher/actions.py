"""Agent actions on other accounts (following), each allowed per account by its owner and paced by the queue itself.

An account's `allow` holds a level per action: off (the publisher refuses it), ask (it waits as 'proposed' until a
person approves it in the app) or on (queued straight away). A follow never goes out when asked: it gets the next free
slot of its account, inside FOLLOW_HOURS, a random gap after the previous one and at most PER_DAY a day, so a list of
fifty targets turns into a week of quiet single follows. Every follow stays in the posts table, which is the ledger:
nobody is followed twice by the same account."""
from __future__ import annotations

import datetime as dt
import json
import random
import re
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from . import store

ACTIONS = ("follow",)
LEVELS = ("off", "ask", "on")
#: follows a day and the gap between two (minimum s, random extra s), per network
PER_DAY = {"instagram": 8, "bluesky": 25}
GAP = {"instagram": (1800, 1800), "bluesky": (300, 300)}
#: follows run between these hours (Prague): the V4AIR tunnel (Petr's laptop) is on 11:00 to 18:30.
#: ponytail: one window for every account; per-account hours if a member's laptop keeps other hours
FOLLOW_HOURS = (11, 18)
TZ = ZoneInfo("Europe/Prague")
LIVE = ("queued", "running", "sent", "unknown", "proposed")  # states that count as followed or about to be


def _core():
    from . import core
    return core


def action_of(kind: str) -> str:
    """'follow' for a follow kind, '' for a post."""
    for net in _core().NETWORKS.values():
        if kind in net["kinds"]:
            return net["kinds"][kind].get("action", "")
    return ""


def level(acc: dict, action: str) -> str:
    return json.loads(acc.get("allow") or "{}").get(action, "off")


def set_allow(db, account_id: str, body: dict, actor: str) -> dict:
    core = _core()
    acc = core.account(db, account_id)
    cur = json.loads(acc.get("allow") or "{}")
    for action, lvl in body.items():
        if action not in ACTIONS:
            raise core.Refused(f"unknown action {action!r}; one of {', '.join(ACTIONS)}")
        if lvl not in LEVELS:
            raise core.Refused(f"{action} is one of {', '.join(LEVELS)}")
        if lvl != "off" and not kind_for(acc, action):
            raise core.Refused(f"{acc['label']} cannot {action} through the publisher"
                               + (" (it posts through Meta Business Suite; use the account's own login)" if acc.get("via") else " yet"))
        cur[action] = lvl
    db.execute("UPDATE accounts SET allow=? WHERE id=?", (json.dumps(cur), account_id))
    store.log(db, actor, "account.allow", {"account": account_id, **cur})
    return core.public(core.account(db, account_id))


def kind_for(acc: dict, action: str) -> str:
    """The kind that carries this action for the account ('' when its network has none, or it posts through Business Suite)."""
    core = _core()
    if acc.get("via"):
        return ""
    return next((k for k, s in core.NETWORKS[acc["network"]]["kinds"].items() if s.get("action") == action), "")


def target(network: str, given: str) -> tuple[str, str]:
    """(profile URL, handle) from a handle, @handle or profile link."""
    core = _core()
    s = str(given or "").strip()
    if network == "instagram":
        m = re.fullmatch(r"(?:https?://(?:www\.)?instagram\.com/)?@?([A-Za-z0-9._]{1,30})/?(?:\?.*)?", s)
        if not m or m.group(1).lower() in ("p", "reel", "reels", "explore", "accounts", "stories"):
            raise core.Refused("give an Instagram handle, like partner.university or https://www.instagram.com/partner.university/")
        return f"https://www.instagram.com/{m.group(1)}/", m.group(1)
    if network == "bluesky":
        m = re.fullmatch(r"(?:https?://bsky\.app/profile/)?@?([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+|did:plc:[a-z0-9]+)/?", s)
        if not m:
            raise core.Refused("give a Bluesky handle, like university.bsky.social or https://bsky.app/profile/university.bsky.social")
        return f"https://bsky.app/profile/{m.group(1)}", m.group(1)
    raise core.Refused(f"{network} accounts cannot follow through the publisher yet")


def refuse_repeat(db, post: dict) -> None:
    """The same account never follows the same profile twice (failed and cancelled attempts do not count)."""
    for row in db.execute(f"SELECT id, status, payload FROM posts WHERE account=? AND status IN ({','.join('?' * len(LIVE))})",
                          (post["account"], *LIVE)):
        p = json.loads(row["payload"])
        if p["kind"] == post["kind"] and p["expected_name"].lower() == post["expected_name"].lower():
            raise _core().Refused(f"@{post['expected_name']} is already followed or on the way (post {row['id']}, {row['status']})")


def next_slot(db, account_id: str, network: str, now: float | None = None, rnd=random.random) -> float:
    """The account's next free follow time: inside FOLLOW_HOURS, a gap after its last follow, at most PER_DAY a day."""
    now = time.time() if now is None else now
    cap, (gap, extra) = PER_DAY.get(network, 8), GAP.get(network, (1800, 1800))
    dues = sorted(r["due"] for r in db.execute(
        f"SELECT due, payload FROM posts WHERE account=? AND status IN ({','.join('?' * len(LIVE))}) AND status != 'proposed' AND due > ?",
        (account_id, *LIVE, now - 2 * 86400)) if json.loads(r["payload"])["kind"].endswith("-follow"))
    t = max(now + 60, (dues[-1] if dues else 0) + gap + rnd() * extra)
    for _ in range(400):
        local = dt.datetime.fromtimestamp(t, TZ)
        start = local.replace(hour=FOLLOW_HOURS[0], minute=0, second=0, microsecond=0)
        end = local.replace(hour=FOLLOW_HOURS[1], minute=0, second=0, microsecond=0)
        tomorrow = (start + dt.timedelta(days=1)).replace(hour=FOLLOW_HOURS[0])  # replace keeps the day's own offset right
        if local < start:
            t = start.timestamp() + rnd() * 900
        elif local >= end or sum(start.timestamp() <= d < end.timestamp() for d in dues) >= cap:
            t = dt.datetime(tomorrow.year, tomorrow.month, tomorrow.day, FOLLOW_HOURS[0], tzinfo=TZ).timestamp() + rnd() * 900
        else:
            return t
    raise _core().Refused("no free follow slot in the next year")


def approve(db, post_id: int, actor: str) -> dict:
    core = _core()
    post = core.get_post(db, post_id)
    if post["status"] != "proposed":
        raise core.Refused("only a proposed follow waits for approval")
    acc = core.account(db, post["account"])
    due = next_slot(db, acc["id"], acc["network"])
    db.execute("UPDATE posts SET status='queued', due=? WHERE id=? AND status='proposed'", (due, post_id))
    store.log(db, actor, "post.approve", {"id": post_id, "due": due})
    return core.get_post(db, post_id)


def search(db, account_id: str, body: dict, actor: str) -> list:
    """Profiles an agent could follow: Bluesky through its public search (no browser); Instagram through the account's
    own browser (one paced page view per hit, so at most 5), or one profile when the query is an @handle."""
    core = _core()
    acc = core.account(db, account_id)
    query = str(body.get("query") or "").strip()[:100]
    if not query:
        raise core.Refused("give a query (words, or @handle for one profile)")
    limit = max(1, min(int(body.get("limit") or 5), 25 if acc["network"] == "bluesky" else 5))
    if acc["network"] == "bluesky":
        url = "https://public.api.bsky.app/xrpc/app.bsky.actor.searchActors?" + urllib.parse.urlencode({"q": query.lstrip("@"), "limit": limit})
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "agent-reach-publisher"}), timeout=20) as r:
            actors = json.loads(r.read()).get("actors", [])
        out = [{"handle": a["handle"], "name": a.get("displayName") or "", "bio": (a.get("description") or "")[:300],
                "url": f"https://bsky.app/profile/{a['handle']}"} for a in actors]
    elif acc["network"] == "instagram" and not acc.get("via"):
        res = core.in_home(account_id, "search", {"query": query, "limit": limit}, timeout=400)
        if not res.get("ok"):
            raise core.Refused(str(res.get("error") or "the search failed"))
        out = res["result"]
    else:
        raise core.Refused(f"{acc['label']} cannot search profiles to follow")
    mine = {json.loads(r["payload"])["expected_name"].lower() for r in db.execute(
        f"SELECT payload FROM posts WHERE account=? AND status IN ({','.join('?' * len(LIVE))})", (account_id, *LIVE))}
    for p in out:
        p["followed"] = p["handle"].lower() in mine  # by this account through the publisher; the network may know more
    store.log(db, actor, "account.search", {"account": account_id, "count": len(out)})
    return out


if __name__ == "__main__":  # self-check of the slot rules: python -m agent_reach.publisher.actions
    import sqlite3
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE posts (account TEXT, status TEXT, due REAL, payload TEXT)")
    noon = dt.datetime(2026, 12, 10, 12, tzinfo=TZ).timestamp()
    t, seen = noon, []
    for _ in range(20):
        t = next_slot(db, "a", "instagram", noon, rnd=lambda: 0.5)
        db.execute("INSERT INTO posts VALUES ('a', 'queued', ?, ?)", (t, json.dumps({"kind": "instagram-follow"})))
        seen.append(dt.datetime.fromtimestamp(t, TZ))
    days = {}
    for s in seen:
        assert FOLLOW_HOURS[0] <= s.hour < FOLLOW_HOURS[1], s
        days[s.date()] = days.get(s.date(), 0) + 1
    assert max(days.values()) <= PER_DAY["instagram"], days
    assert all((b - a).total_seconds() >= GAP["instagram"][0] for a, b in zip(seen, seen[1:]))
    evening = dt.datetime(2026, 12, 10, 19, tzinfo=TZ).timestamp()
    assert dt.datetime.fromtimestamp(next_slot(db, "b", "instagram", evening, rnd=lambda: 0), TZ).hour == 11
    assert target("instagram", "https://www.instagram.com/cuni.cz/?hl=cs") == ("https://www.instagram.com/cuni.cz/", "cuni.cz")
    assert target("bluesky", "@uni.bsky.social")[1] == "uni.bsky.social"
    print("ok", {str(k): v for k, v in days.items()})
