#!/usr/bin/env python3
"""Hourly READ-ONLY check. Two GETs per league (rosters + pending trades), then a phone push via ntfy.

Notifies on:
  - any completed trade anywhere in the league (players that moved from one team to another)
  - one of my players getting a worse injury status (Q, D, OUT, IR)
  - a new trade offer sent to me
State lives in alert_state/ (kept between runs by the Actions cache, never committed).
First run for a league only records state, it doesn't notify.
Env: ESPN_S2, SWID (secrets), NTFY_TOPIC (secret; if missing, messages are only printed).
Cookies are never printed.
"""
import json, os, sys, time
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "alert_state"
S2, SWID = os.environ.get("ESPN_S2", ""), os.environ.get("SWID", "")
TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
SITE = "https://ncepler.github.io/myfantasy1/"
BAD = {"QUESTIONABLE": 1, "DOUBTFUL": 2, "OUT": 3, "INJURY_RESERVE": 3, "SUSPENSION": 3}
WORD = {"QUESTIONABLE": "questionable", "DOUBTFUL": "doubtful", "OUT": "OUT", "INJURY_RESERVE": "on IR", "SUSPENSION": "suspended"}


class AuthError(Exception):
    pass


def get(base, params):
    s = requests.Session()
    s.cookies.set("espn_s2", S2); s.cookies.set("SWID", SWID)
    r = s.get(base, params=params, timeout=30)
    if r.status_code in (401, 403):
        raise AuthError(f"HTTP {r.status_code}")
    r.raise_for_status()
    return r.json()


OUTBOX = []  # (title, message, priority, tags) collected during this run


def push(title, msg, priority="default", tags=""):
    print(f"PUSH: {title} | {msg}")
    OUTBOX.append([title, msg, priority, tags])


def send_one(title, msg, priority, tags):
    """POST to ntfy with backoff on 429/5xx/network errors. True if delivered."""
    for wait in (0, 10, 30, 60):
        time.sleep(wait)
        try:
            r = requests.post(f"https://ntfy.sh/{TOPIC}", data=msg.encode(), timeout=15,
                              headers={"Title": title.encode("ascii", "ignore").decode() or "Fantasy",
                                       "Priority": priority, "Tags": tags, "Click": SITE})
            if r.ok:
                return True
            print(f"ntfy HTTP {r.status_code}")
            if r.status_code not in (429,) and r.status_code < 500:
                return False
        except requests.RequestException as e:
            print(f"ntfy failed: {type(e).__name__}")
    return False


def flush():
    """Send this run's alerts plus anything that failed before. Several alerts go as one message.
    Whatever still can't be sent is saved and retried next hour (dropped after 24 hours)."""
    qf = STATE_DIR / "outbox.json"
    queued = json.loads(qf.read_text()) if qf.exists() else []
    now = time.time()
    queued = [q for q in queued if now - q[4] < 86400] + [o + [now] for o in OUTBOX]
    if not queued:
        qf.unlink(missing_ok=True); return
    if not TOPIC:
        print("NTFY_TOPIC not set; nothing sent."); qf.unlink(missing_ok=True); return
    if len(queued) == 1:
        batches = [queued]
    else:
        batches = [queued[i:i + 8] for i in range(0, len(queued), 8)]
    left = []
    for bt in batches:
        if len(bt) == 1:
            t, m, pr, tg, _ = bt[0]
        else:
            t = f"{len(bt)} fantasy updates"
            m = "\n".join(f"- {x[0]}: {x[1]}" for x in bt)
            pr = "high" if any(x[2] == "high" for x in bt) else "default"; tg = "football"
        if not send_one(t, m, pr, tg):
            left += bt
    if left:
        qf.write_text(json.dumps(left)); print(f"{len(left)} alert(s) saved for next hour")
    else:
        qf.unlink(missing_ok=True)


def check(lg):
    slug, short = lg["slug"], lg["name"].split(" (")[0]
    base = f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{lg.get('year') or 2026}/segments/0/leagues/{lg['league_id']}"
    sf = STATE_DIR / f"{slug}.json"
    old = json.loads(sf.read_text()) if sf.exists() else None
    me = lg.get("team_id")
    if me is None:  # fall back to what the main fetch detected
        mf = ROOT / "data" / slug / "latest" / "meta.json"
        me = json.loads(mf.read_text()).get("my_team_id") if mf.exists() else None
    try:
        d = get(base, {"view": ["mRoster", "mTeam"]})
        teams = d.get("teams") or []
        if not teams:
            raise AuthError("no teams returned")
        p = get(base, {"view": "mPendingTransactions"})
    except AuthError as e:
        if not (old or {}).get("auth_failed"):
            push("ESPN cookies expired", "ESPN cookies expired, refresh them. (hourly check: %s)" % e, "high", "warning")
        sf.write_text(json.dumps(dict(old or {}, auth_failed=True)))
        return 2
    names = {t["id"]: (t.get("name") or f"{t.get('location', '')} {t.get('nickname', '')}").strip() or f"Team {t['id']}" for t in teams}
    owner, inj, pname = {}, {}, {}
    for t in teams:
        for e in (t.get("roster") or {}).get("entries", []):
            pl = (e.get("playerPoolEntry") or {}).get("player") or {}
            pid = str(e.get("playerId")); owner[pid] = t["id"]; pname[pid] = pl.get("fullName") or pid
            if t["id"] == me:
                inj[pid] = pl.get("injuryStatus") or "ACTIVE"
    pend = p.get("pendingTransactions") or p.get("transactions") or []
    offers = {x["id"]: x for x in pend if "TRADE" in str(x.get("type")) and x.get("teamId") != me
              and any(me in (i.get("fromTeamId"), i.get("toTeamId")) for i in x.get("items", []))}
    if old and old.get("auth_failed"):
        push("ESPN cookies working again", f"{short}: hourly check is back.", "low", "white_check_mark")
    new = {"owner": owner, "inj": inj, "offers": sorted(offers), "auth_failed": False}
    if old and old.get("owner"):
        # trades: players that went straight from one team to another
        moves = {}
        for pid, t in owner.items():
            was = old["owner"].get(pid)
            if was and was != t:
                moves.setdefault(tuple(sorted((was, t))), []).append((pid, was, t))
        for (a, b), mv in moves.items():
            side = lambda frm: ", ".join(pname[x] for x, f, _ in mv if f == frm) or "nothing"
            mine = me in (a, b)
            push(f"{short}: trade done" + (" (yours)" if mine else ""),
                 f"{names.get(a)} gets {side(b)}. {names.get(b)} gets {side(a)}.", "high" if mine else "default", "handshake")
        # my players getting hurt
        for pid, st in inj.items():
            before = old.get("inj", {}).get(pid, "ACTIVE")
            if BAD.get(st, 0) > BAD.get(before, 0):
                push(f"{short}: {pname[pid]} {WORD.get(st, st)}", f"{pname[pid]} is now {WORD.get(st, st)}. Check your lineup.",
                     "high" if BAD[st] >= 3 else "default", "ambulance")
        # new trade offers to me
        for oid in sorted(set(offers) - set(old.get("offers", []))):
            x = offers[oid]
            get_ = [pname.get(str(i["playerId"]), "?") for i in x.get("items", []) if i.get("toTeamId") == me]
            give = [pname.get(str(i["playerId"]), "?") for i in x.get("items", []) if i.get("fromTeamId") == me]
            push(f"{short}: trade offer", f"{names.get(x.get('teamId'))} offers {', '.join(get_) or '?'} for {', '.join(give) or '?'}. Review it in ESPN.",
                 "high", "incoming_envelope")
    sf.write_text(json.dumps(new))
    print(f"{slug}: ok ({len(owner)} rostered, {len(offers)} offers to me)")
    return 0


def main():
    if not (S2 and SWID):
        print("Missing ESPN_S2 / SWID. Nothing checked."); sys.exit(1)
    STATE_DIR.mkdir(exist_ok=True)
    rc = 0
    for lg in json.loads((ROOT / "leagues.json").read_text()):
        try:
            rc = max(rc, check(lg))
        except Exception as e:
            print(f"{lg['slug']}: failed ({type(e).__name__}: {e})"); rc = max(rc, 1)
        time.sleep(1)
    flush()
    sys.exit(rc)


if __name__ == "__main__":
    main()
