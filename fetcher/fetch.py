#!/usr/bin/env python3
"""READ-ONLY ESPN fantasy football fetcher. Only HTTP GET requests are made.

Env: ESPN_S2, SWID, LEAGUE_ID, YEAR (default 2026), TEAM_ID (optional; auto-detected from SWID).
Writes JSON to data/latest/. Cookies are never printed or written anywhere.
Exit codes: 0 ok (maybe partial), 2 auth failure / empty data (ALERT written).
"""
import json, os, sys, time, datetime as dt
from pathlib import Path
import requests

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

ROOT = Path(__file__).resolve().parent.parent
S2, SWID = os.environ.get("ESPN_S2", ""), os.environ.get("SWID", "")
LEAGUES = json.loads((ROOT / "leagues.json").read_text())
_slug = sys.argv[1] if len(sys.argv) > 1 else None
if _slug is None:  # no arg: run every league in its own process
    import subprocess
    rc = 0
    for lg in LEAGUES:
        rc = max(rc, subprocess.call([sys.executable, __file__, lg["slug"]]))
    sys.exit(rc)
LG = next(l for l in LEAGUES if l["slug"] == _slug)
OUT = ROOT / "data" / LG["slug"] / "latest"
LEAGUE_ID, YEAR = str(LG["league_id"]), int(LG.get("year") or 2026)
os.environ.setdefault("TEAM_ID", str(LG.get("team_id") or ""))
BASE = f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{YEAR}/segments/0/leagues/{LEAGUE_ID}"
# defaultPositionId (NOT the same ids as lineup slots)
POS = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "D/ST"}
SLOT = {0: "QB", 2: "RB", 3: "RB/WR", 4: "WR", 5: "WR/TE", 6: "TE", 7: "OP", 16: "D/ST",
        17: "K", 20: "BE", 21: "IR", 23: "FLEX"}
STATUS, PROBLEMS = {}, []


class AuthError(Exception):
    pass


def log(msg):
    print(msg, flush=True)


def get(params=None, headers=None, path=""):
    """Single GET, one gentle retry only on 5xx/network. 401/403 -> AuthError (no retry)."""
    sess = requests.Session()
    sess.cookies.set("espn_s2", S2); sess.cookies.set("SWID", SWID)
    for attempt in (1, 2):
        try:
            r = sess.get(BASE + path, params=params, headers=headers, timeout=30)
        except requests.RequestException as e:
            if attempt == 2: raise
            time.sleep(3); continue
        if r.status_code in (401, 403):
            raise AuthError(f"HTTP {r.status_code}")
        if r.status_code >= 500 and attempt == 1:
            time.sleep(3); continue
        r.raise_for_status()
        return r.json()
    time.sleep(0.5)


def save(name, data):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(data, indent=1, default=str))


def step(name, fn):
    """Run one data section; failure of one never kills the rest (except auth)."""
    try:
        data = fn()
        empty = data in (None, [], {})
        STATUS[name] = "empty" if empty else "ok"
        if empty: PROBLEMS.append(f"{name}: empty")
        save(name, data)
        log(f"[{STATUS[name]}] {name}")
        return data
    except AuthError:
        raise
    except Exception as e:
        STATUS[name] = f"failed: {type(e).__name__}: {str(e)[:120]}"
        PROBLEMS.append(f"{name}: {STATUS[name]}")
        log(f"[FAIL] {name}: {STATUS[name]}")
        time.sleep(0.5)
        return None


def need(d, key, where):
    if not isinstance(d, dict) or key not in d:
        PROBLEMS.append(f"missing field {where}.{key}")
        return None
    return d[key]


def alert(msg):
    dash = ROOT / "DASHBOARD.md"  # ALERT lines go to the root dashboard
    old = dash.read_text() if dash.exists() else "# Fantasy Dashboard\n"
    line = f"> **ALERT ({dt.datetime.utcnow():%Y-%m-%d %H:%M} UTC):** {msg}\n"
    lines = [l for l in old.splitlines(True) if not l.startswith("> **ALERT")]
    dash.write_text(line + "\n" + "".join(lines))
    log("ALERT: " + msg)


# ---------- sections ----------
def settings_section():
    d = get({"view": "mSettings"})
    s = need(d, "settings", "mSettings") or {}
    sched = s.get("scheduleSettings", {}); trade = s.get("tradeSettings", {})
    acq = s.get("acquisitionSettings", {}); ros = s.get("rosterSettings", {})
    return {
        "name": s.get("name"), "size": s.get("size"), "scoringPeriodId": d.get("scoringPeriodId"),
        "currentMatchupPeriod": d.get("status", {}).get("currentMatchupPeriod"),
        "latestScoringPeriod": d.get("status", {}).get("latestScoringPeriod"),
        "finalScoringPeriod": d.get("status", {}).get("finalScoringPeriod"),
        "isActive": d.get("status", {}).get("isActive"),
        "scoring_items": s.get("scoringSettings", {}).get("scoringItems"),
        "scoring_type": s.get("scoringSettings", {}).get("scoringType"),
        "roster_slots": {SLOT.get(int(k), k): v for k, v in ros.get("lineupSlotCounts", {}).items() if v},
        "roster_limits": {k: ros.get(k) for k in ("positionLimits", "rosterLocktimeType")},
        "playoff": {k: sched.get(k) for k in ("playoffTeamCount", "matchupPeriodCount",
                    "playoffMatchupPeriodLength", "matchupPeriods", "playoffSeedingRule")},
        "trade": {"deadlineDate": trade.get("deadlineDate"), "raw": trade},
        "waivers": {"type": acq.get("acquisitionType"), "budget": acq.get("acquisitionBudget"),
                    "limit": acq.get("acquisitionLimit"), "waiverHours": acq.get("waiverHours"),
                    "waiverOrderReset": acq.get("waiverOrderReset"), "raw": acq},
        "raw_settings_keys": sorted(s.keys()),
    }


def teams_section():
    d = get({"view": ["mTeam", "mStandings"]})
    teams = need(d, "teams", "mTeam") or []
    members = {m["id"]: m for m in d.get("members", [])}
    out = []
    for t in teams:
        owners = [members.get(o, {}).get("displayName") or o for o in t.get("owners", [])]
        r = t.get("record", {}).get("overall", {})
        tr = t.get("transactionCounter", {})
        out.append({"id": t["id"], "name": t.get("name") or f"{t.get('location','')} {t.get('nickname','')}".strip(),
                    "abbrev": t.get("abbrev"), "owner_ids": t.get("owners"), "owners": owners,
                    "record": {k: r.get(k) for k in ("wins", "losses", "ties", "pointsFor", "pointsAgainst", "streakLength", "streakType")},
                    "standing": t.get("playoffSeed") or t.get("rankCalculatedFinal"),
                    "playoffSeed": t.get("playoffSeed"), "clinch": t.get("playoffClinchType"),
                    "points": t.get("points"), "waiverRank": t.get("waiverRank"),
                    "faab_spent": tr.get("acquisitionBudgetSpent"), "acquisitions": tr.get("acquisitions"),
                    "drops": tr.get("drops"), "trades": tr.get("trades"), "moveToActive": tr.get("moveToActive"),
                    "faab_remaining": (STATUS.get("_budget") or 0) - (tr.get("acquisitionBudgetSpent") or 0) if STATUS.get("_budget") else None})
    return out


def roster_section(week=None):
    p = {"view": "mRoster"}
    if week: p["scoringPeriodId"] = week
    d = get(p)
    out = {}
    for t in need(d, "teams", "mRoster") or []:
        entries = []
        for e in t.get("roster", {}).get("entries", []):
            pl = e.get("playerPoolEntry", {}).get("player", {})
            entries.append({"playerId": e.get("playerId"), "name": pl.get("fullName"),
                            "pos": POS.get(pl.get("defaultPositionId")), "proTeamId": pl.get("proTeamId"),
                            "lineupSlot": SLOT.get(e.get("lineupSlotId"), e.get("lineupSlotId")),
                            "injuryStatus": pl.get("injuryStatus"), "active": pl.get("active"),
                            "acquisitionType": e.get("acquisitionType"), "acquisitionDate": e.get("acquisitionDate"),
                            "eligibleSlots": [SLOT.get(s, s) for s in pl.get("eligibleSlots", [])],
                            "status": e.get("status")})
        out[str(t["id"])] = entries
    return out


def matchups_section():
    d = get({"view": ["mMatchupScore", "mScoreboard"]})
    sched = need(d, "schedule", "mMatchupScore") or []
    games = []
    for g in sched:
        row = {"matchupPeriodId": g.get("matchupPeriodId"), "playoffTierType": g.get("playoffTierType"),
               "winner": g.get("winner")}
        for side in ("home", "away"):
            s = g.get(side)
            if s: row[side] = {"teamId": s.get("teamId"), "totalPoints": s.get("totalPoints"),
                               "pointsByScoringPeriod": s.get("pointsByScoringPeriod")}
        games.append(row)
    return games


def boxscores_section(week):
    d = get({"view": ["mMatchupScore", "mBoxscore"], "scoringPeriodId": week})
    out = []
    for g in need(d, "schedule", "mBoxscore") or []:
        if g.get("matchupPeriodId") != week: continue
        row = {"matchupPeriodId": week}
        for side in ("home", "away"):
            s = g.get(side)
            if not s: continue
            ents = s.get("rosterForCurrentScoringPeriod", {}).get("entries", [])
            # ESPN leaves totalPoints at 0 until the week is final, so also keep a live sum of starters
            live = sum((e.get("playerPoolEntry", {}).get("appliedStatTotal") or 0) for e in ents if SLOT.get(e.get("lineupSlotId")) not in ("BE", "IR"))
            row[side] = {"teamId": s.get("teamId"), "totalPoints": s.get("totalPoints"), "liveTotal": round(live, 2),
                         "lineup": [{"name": e.get("playerPoolEntry", {}).get("player", {}).get("fullName"),
                                     "playerId": e.get("playerId"), "proTeamId": e.get("playerPoolEntry", {}).get("player", {}).get("proTeamId"),
                                     "slot": SLOT.get(e.get("lineupSlotId")), "points": e.get("playerPoolEntry", {}).get("appliedStatTotal")}
                                    for e in ents]}
        out.append(row)
    return out


def player_filter(status, limit, offset=0, extra=None):
    f = {"players": {"filterStatus": {"value": status}, "limit": limit, "offset": offset,
                     "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}}
    if extra: f["players"].update(extra)
    return {"x-fantasy-filter": json.dumps(f)}


def summarize_player(entry, week):
    pl = entry.get("player", {})
    own = pl.get("ownership", {})
    proj = actual = season = None
    for st in pl.get("stats", []):
        if st.get("scoringPeriodId") == week and st.get("statSourceId") == 1: proj = st.get("appliedTotal")
        if st.get("scoringPeriodId") == week and st.get("statSourceId") == 0: actual = st.get("appliedTotal")
        if st.get("scoringPeriodId") == 0 and st.get("statSourceId") == 0 and st.get("seasonId") == YEAR: season = st.get("appliedTotal")
    return {"playerId": entry.get("id"), "name": pl.get("fullName"), "pos": POS.get(pl.get("defaultPositionId")),
            "proTeamId": pl.get("proTeamId"), "injuryStatus": pl.get("injuryStatus"),
            "percentOwned": own.get("percentOwned"), "percentOwnedChange": own.get("percentChange"),
            "percentStarted": own.get("percentStarted"), "auctionValueAverage": own.get("auctionValueAverage"),
            "projected_week": proj, "actual_week": actual, "season_points": season,
            "onTeamId": entry.get("onTeamId"), "status": entry.get("status")}


def free_agents_section(week):
    out, offset = [], 0
    while offset < 300:  # gentle: 3 requests max
        d = get({"view": "kona_player_info", "scoringPeriodId": week},
                player_filter(["FREEAGENT", "WAIVERS"], 100, offset))
        rows = d.get("players", []) if isinstance(d, dict) else d
        out += [summarize_player(r, week) for r in rows]
        if len(rows) < 100: break
        offset += 100; time.sleep(1)
    return out


def players_section(week, rostered_ids):
    """Rostered players with weekly projection + season stats."""
    ids = list(rostered_ids)
    out = []
    for i in range(0, len(ids), 100):
        d = get({"view": "kona_player_info", "scoringPeriodId": week},
                player_filter(["ONTEAM"], 100, 0, {"filterIds": {"value": ids[i:i+100]}}))
        rows = d.get("players", []) if isinstance(d, dict) else d
        out += [summarize_player(r, week) for r in rows]
        time.sleep(1)
    return out


def history_section(week, ids):
    """Week-by-week projected vs actual points for the given players (kona_playercard, like espn-api's player_info)."""
    ids = [i for i in ids if i is not None]
    out = {}
    for i in range(0, len(ids), 50):
        f = {"players": {"filterIds": {"value": ids[i:i + 50]},
                         "filterStatsForTopScoringPeriodIds": {"value": week, "additionalValue": [f"00{YEAR}", f"10{YEAR}"]}}}
        d = get({"view": "kona_playercard"}, {"x-fantasy-filter": json.dumps(f)})
        for entry in (d.get("players", []) if isinstance(d, dict) else d):
            pl = entry.get("player", {})
            w = {}
            for st in pl.get("stats", []):
                sp = st.get("scoringPeriodId") or 0
                if st.get("seasonId") != YEAR or st.get("statSplitTypeId") != 1 or not (1 <= sp <= week):
                    continue
                row = w.setdefault(str(sp), [None, None])
                if st.get("statSourceId") == 1: row[0] = round(st.get("appliedTotal") or 0, 2)
                if st.get("statSourceId") == 0: row[1] = round(st.get("appliedTotal") or 0, 2)
            out[str(entry.get("id") or pl.get("id"))] = {"name": pl.get("fullName"), "pos": POS.get(pl.get("defaultPositionId")),
                                                       "team": pl.get("proTeamId"), "w": w}
        time.sleep(1)
    # ESPN's player card has no past-week projections; those live in each week's box scores.
    proj = weekly_projections(week)
    for pid, h in out.items():
        for wk, pts in proj.items():
            if pid in pts:
                h["w"].setdefault(wk, [None, None])[0] = pts[pid]
    if out and not any(v["w"] for v in out.values()):
        PROBLEMS.append("player_history: no weekly stats in response")
    return out


def weekly_projections(week):
    """{week: {playerId: ESPN projection}} for every rostered player, read from each week's box scores.
    Completed weeks never change, so they are cached in data/<slug>/proj_cache.json and fetched once."""
    cache_f = OUT.parent / "proj_cache.json"
    cache = json.loads(cache_f.read_text()) if cache_f.exists() else {}
    for wk in range(1, week + 1):
        if str(wk) in cache and wk < week:
            continue
        try:
            d = get({"view": ["mMatchupScore", "mBoxscore"], "scoringPeriodId": wk})
        except AuthError:
            raise
        except Exception as e:
            PROBLEMS.append(f"proj week {wk}: {type(e).__name__}")
            continue
        pts = {}
        for g in (d.get("schedule") or []):
            if g.get("matchupPeriodId") != wk: continue
            for side in ("home", "away"):
                for e in ((g.get(side) or {}).get("rosterForCurrentScoringPeriod") or {}).get("entries", []):
                    pl = e.get("playerPoolEntry", {}).get("player", {})
                    for st in pl.get("stats", []):
                        if st.get("statSourceId") == 1 and st.get("scoringPeriodId") == wk:
                            pts[str(e.get("playerId"))] = round(st.get("appliedTotal") or 0, 2)
        if pts:
            cache[str(wk)] = pts
        time.sleep(1)
    cache_f.write_text(json.dumps(cache))
    return cache


def transactions_section(week):
    out = {"mTransactions2": None, "activity_feed": None}
    d = get({"view": "mTransactions2", "scoringPeriodId": week})
    out["mTransactions2"] = d.get("transactions", [])
    try:
        f = {"topics": {"filterType": {"value": ["ACTIVITY_TRANSACTIONS"]}, "limit": 100, "limitPerMessageSet": {"value": 100},
                        "offset": 0, "sortMessageDate": {"sortPriority": 1, "sortAsc": False},
                        "sortFor": {"sortPriority": 2, "sortAsc": False},
                        "filterIncludeMessageTypeIds": {"value": [178, 180, 179, 239, 181, 244, 183, 184, 185]}}}
        a = get({"view": "kona_league_communication"}, {"x-fantasy-filter": json.dumps(f)}, path="/communication/")
        out["activity_feed"] = a.get("topics", a)
    except AuthError:
        raise
    except Exception as e:
        PROBLEMS.append(f"activity_feed: {type(e).__name__}")
    return out


def draft_section():
    d = get({"view": "mDraftDetail"})
    return need(d, "draftDetail", "mDraftDetail")


def pending_section():
    d = get({"view": "mPendingTransactions"})
    return d.get("pendingTransactions", d.get("transactions", []))


def messages_section():
    # espn-api style: plain view, no filter header (the filtered form returned HTTP 400)
    d = get({"view": "kona_league_messageboard"}, path="/communication")
    return d.get("topicsByType", d)


def detect_team(teams):
    if os.environ.get("TEAM_ID"):
        return int(os.environ["TEAM_ID"]), "env TEAM_ID"
    swid = SWID.strip().lower()
    for t in teams or []:
        if swid and swid in [o.lower() for o in (t.get("owner_ids") or [])]:
            return t["id"], "matched SWID to team owner"
    hint = (LG.get("team_name") or "").lower()
    for t in teams or []:
        if hint and hint in (t.get("name") or "").lower():
            return t["id"], "matched team name hint"
    return None, "could not detect"


def main():
    if not (S2 and SWID):
        log("Missing ESPN_S2 / SWID in environment (.env or secrets). Nothing fetched.")
        sys.exit(1)
    try:
        s = step("league", settings_section)
        if not s:
            raise AuthError("league settings empty/failed")
        week = s.get("scoringPeriodId") or 1
        STATUS["_budget"] = (s.get("waivers") or {}).get("budget")
        teams = step("teams", teams_section)
        if not teams:
            raise AuthError("no teams returned")
        rosters = step("rosters", roster_section)
        step("matchups", matchups_section)
        step("boxscores_current", lambda: boxscores_section(s.get("currentMatchupPeriod") or week))
        step("free_agents", lambda: free_agents_section(week))
        ids = {e["playerId"] for r in (rosters or {}).values() for e in r}
        step("players", lambda: players_section(week, ids))
        # next scoring period: lineup decisions are made for the upcoming week
        nxt = min(week + 1, s.get("finalScoringPeriod") or week + 1)
        step("players_next", lambda: players_section(nxt, ids))
        step("free_agents_next", lambda: free_agents_section(nxt))
        # history for every rostered player + the best few free agents at each position
        fa_n = json.loads((OUT / "free_agents_next.json").read_text()) if (OUT / "free_agents_next.json").exists() else []
        fa_ids = []
        for pos in POS.values():
            fa_ids += [p["playerId"] for p in sorted([p for p in fa_n if p["pos"] == pos], key=lambda p: -(p["projected_week"] or 0))[:6]]
        step("player_history", lambda: history_section(week, list(ids) + fa_ids))
        step("transactions", lambda: transactions_section(week))
        step("draft", draft_section)
        step("pending_trades", pending_section)
        step("messages", messages_section)
    except AuthError as e:
        STATUS.pop("_budget", None)
        alert("ESPN cookies expired, refresh them. (fetch auth/empty failure: %s)" % e)
        sys.exit(2)
    team_id, how = detect_team(teams)
    STATUS.pop("_budget", None)
    save("meta", {"fetched_at_utc": dt.datetime.utcnow().isoformat() + "Z", "year": YEAR, "league_id": LEAGUE_ID,
                  "scoring_period": week, "next_period": nxt, "my_team_id": team_id, "my_team_detect": how,
                  "status": STATUS, "problems": PROBLEMS})
    log(f"my team id: {team_id} ({how}); week {week}")
    log("problems: " + (", ".join(PROBLEMS) or "none"))


if __name__ == "__main__":
    main()
