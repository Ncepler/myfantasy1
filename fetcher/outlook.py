#!/usr/bin/env python3
"""Reads data/<slug>/latest/*.json and writes outlook.json: live win probabilities,
per-week matchups, and a playoff-race simulation. No ESPN login needed. The only
network call is ESPN's public NFL scoreboard (game status + bye weeks), read-only.

Model (all assumptions, shown in the output):
- Remaining players: score ~ Normal(ESPN projection, position sd), never below 0.
- A matchup at >=99% win probability counts as a win (<=1% as a loss).
- Future week team scores ~ Normal(projected optimal lineup, 22 pts).
- Seeding: wins, then total points (league tiebreak).
"""
import json, math, random, sys, time, datetime as dt
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent.parent
SD_POS = {"QB": 7.5, "RB": 6.5, "WR": 7.0, "TE": 5.5, "K": 3.5, "D/ST": 4.5}
TEAM_SD = 22.0
N = 20000
LOCK = 0.99


def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def nfl_games(weeks):
    """{week: {"state": {teamId: pre|in|post}, "detail": {teamId: str}, "bye": [teamId]}} from ESPN's public scoreboard."""
    out = {}
    for w in weeks:
        try:
            r = requests.get("https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
                             params={"week": w, "seasontype": 2}, timeout=20)
            r.raise_for_status()
            d = r.json()
            st, de = {}, {}
            for e in d.get("events", []):
                s = e["status"]["type"]
                for c in e["competitions"][0]["competitors"]:
                    st[int(c["team"]["id"])] = s["state"]
                    de[int(c["team"]["id"])] = s.get("shortDetail", "")
            out[w] = {"state": st, "detail": de, "bye": [int(t["id"]) for t in d.get("week", {}).get("teamsOnBye", [])]}
            time.sleep(0.5)
        except Exception as ex:
            print(f"[warn] scoreboard week {w}: {type(ex).__name__}")
    return out


def pos_of(e):
    for s in e.get("eligibleSlots", []):
        if s in SD_POS:
            return s


def best_lineup(rows, slots):
    avail = [r for r in rows if r["slot"] != "IR" and r["inj"] not in ("OUT", "INJURY_RESERVE") and r["proj"] > 0]
    by = {}
    for r in avail:
        by.setdefault(r["pos"], []).append(r)
    total, used = 0.0, set()
    for p in ("QB", "RB", "WR", "TE", "D/ST", "K"):
        for r in sorted(by.get(p, []), key=lambda r: -r["proj"])[:slots.get(p, 0)]:
            total += r["proj"]; used.add(r["id"])
    flex = sorted([r for r in avail if r["pos"] in ("RB", "WR", "TE") and r["id"] not in used], key=lambda r: -r["proj"])
    total += sum(r["proj"] for r in flex[:slots.get("FLEX", 0)])
    return total



def perf_stats(h, upto):
    """From a player's history {week: [proj, act]}: recent form and how he does versus ESPN's projection."""
    if not h:
        return None
    wk = sorted((int(k), v[0], v[1]) for k, v in h["w"].items() if int(k) <= upto and v[1] is not None)
    # a game counts if he was projected to play, or (no projection on file) if he scored anything
    games = [(w, pj, ac) for w, pj, ac in wk if (pj or 0) > 0 or (pj is None and ac != 0)]
    if not games:
        return {"games": 0}
    acts = [ac for _, _, ac in games[-4:]]
    out = {"games": len(games), "avg4": round(sum(acts) / len(acts), 1), "avg": round(sum(ac for _, _, ac in games) / len(games), 1)}
    withp = [(pj, ac) for _, pj, ac in games if pj is not None][-6:]
    if withp:
        res = [ac - pj for pj, ac in withp]
        out.update(resid6=round(sum(res) / len(res), 1), beat6=sum(1 for r in res if r > 0), n6=len(res))
    return out


# Backtest on this season (2,054 player-games, weeks 5-13, both leagues): ESPN's projection alone had the
# lowest error (MAE 5.87). Blending in recent form or past misses made it worse (5.88-6.13). So we use it as is.
# How far real scores land from the projection (SD of actual - projected), measured the same way:
MISS_SD = {"QB": 8.3, "RB": 8.0, "WR": 7.7, "TE": 6.2, "K": 4.9, "D/ST": 5.7}
P_START = 0.60  # a lineup swap is worth making if the new player outscores the old one at least this often
P_ADD = 0.65    # a pickup also costs a roster spot, so it needs a clearer edge


def adjust(proj, ps):
    return proj


def p_beats(a_proj, a_pos, b_proj, b_pos):
    """Chance player A outscores player B this week (checked against this season's real results)."""
    sd = math.sqrt(MISS_SD.get(a_pos, 7.5) ** 2 + MISS_SD.get(b_pos, 7.5) ** 2)
    return phi((a_proj - b_proj) / sd)


def team_rows(t, rosters, PN, bye, H, upto):
    out = []
    for e in rosters[str(t)]:
        p = PN.get(e["playerId"], {})
        pr = p.get("projected_week") or 0.0
        reason = None
        if e.get("proTeamId") in bye: reason = "bye week"
        elif e["injuryStatus"] == "OUT": reason = "out"
        elif e["injuryStatus"] == "INJURY_RESERVE": reason = "on IR"
        elif pr <= 0: reason = "projected 0"
        ps = perf_stats(H.get(str(e["playerId"])), upto)
        a = adjust(pr, ps) if reason is None else 0.0
        out.append(dict(id=e["playerId"], name=e["name"], pos=pos_of(e), slot=e["lineupSlot"], inj=e["injuryStatus"], team=e.get("proTeamId"),
                        proj=round(pr, 1), adj=round(a, 1), ready=reason is None, reason=reason,
                        value=max(pr, (p.get("season_points") or 0) / 13.0), season=p.get("season_points") or 0,
                        ppg=(ps or {}).get("avg") or 0.0, games=(ps or {}).get("games") or 0,
                        av=(p.get("season_points") or 0) / 10 + 0.5 * (p.get("auctionValueAverage") or 0)))
    return out


def optimize(rows, slots):
    """Best lineup by trend-adjusted projection. Returns (slot list, used ids, total)."""
    pool = [r for r in rows if r["ready"] and r["slot"] != "IR"]
    opt, used = [], set()
    for pos in ("QB", "RB", "WR", "TE", "D/ST", "K"):
        c = sorted([r for r in pool if r["pos"] == pos], key=lambda r: -r["adj"])
        for k in range(slots.get(pos, 0)):
            if k < len(c): opt.append(dict(c[k], slot=pos)); used.add(c[k]["id"])
            else: opt.append(dict(slot=pos, name=None, pos=pos, proj=0.0, adj=0.0, id=None))
    fl = sorted([r for r in pool if r["pos"] in ("RB", "WR", "TE") and r["id"] not in used], key=lambda r: -r["adj"])
    for k in range(slots.get("FLEX", 0)):
        if k < len(fl): opt.append(dict(fl[k], slot="FLEX")); used.add(fl[k]["id"])
        else: opt.append(dict(slot="FLEX", name=None, pos="FLEX", proj=0.0, adj=0.0, id=None))
    return opt, used, sum(o["adj"] for o in opt)


def build_lineup(me, opp, rosters, PN, fa_next, slots, bye, deadline_ms, week, H, upto, T, race_p):
    rows = team_rows(me, rosters, PN, bye, H, upto)
    starters = [r for r in rows if r["slot"] not in ("BE", "IR")]
    total_slots = sum(slots.get(k, 0) for k in ("QB", "RB", "WR", "TE", "FLEX", "D/ST", "K"))
    capacity = total_slots + slots.get("BE", 0) + slots.get("IR", 0)
    ready_n = sum(1 for r in starters if r["ready"])
    opt, used, opt_total = optimize(rows, slots)
    cur_ids = {r["id"] for r in starters}
    for o in opt:
        o["change"] = "new" if o["id"] is not None and o["id"] not in cur_ids else ""
    cur_total = sum(r["adj"] for r in starters if r["ready"])
    ins = [o for o in opt if o["change"] == "new"]
    outs = [r for r in starters if r["id"] not in used]
    swaps = []
    for o in sorted(ins, key=lambda o: -o["adj"]):
        same = [r for r in outs if r["pos"] == o["pos"]] or outs
        out = same[0] if same else None
        if out: outs.remove(out)
        pb = 1.0 if (not out or out["reason"]) else p_beats(o["adj"], o["pos"], out["adj"], out["pos"])
        swaps.append({"in": o["name"], "in_proj": o["adj"], "out": out["name"] if out else None, "out_proj": out["adj"] if out else 0,
                      "out_reason": out["reason"] if out else None, "slot": o["slot"], "p": round(pb, 2), "tossup": pb < P_START})
    holes = [o["slot"] for o in opt if o["id"] is None]

    # matchup check: both teams start their best players
    opp_total = None; p_win = None
    if opp is not None:
        _, _, opp_total = optimize(team_rows(opp, rosters, PN, bye, H, upto), slots)
        p_win = phi((opt_total - opp_total) / (TEAM_SD * math.sqrt(2)))
    TARGET = 0.60
    margin = 0.2533 * TEAM_SD * math.sqrt(2)  # points ahead needed for a 60% chance
    short = opp_total is not None and p_win < TARGET
    short_by = round(opp_total - opt_total + margin, 1) if short else 0.0

    # pickups: real lineup gain from adding each free agent (greedy, up to 3)
    fa_rows = []
    for f in fa_next:
        pr = f.get("projected_week") or 0
        if pr <= 0 or f.get("injuryStatus") in ("OUT", "INJURY_RESERVE", "SUSPENSION") or f.get("proTeamId") in bye:
            continue
        ps = perf_stats(H.get(str(f["playerId"])), upto)
        fa_rows.append(dict(id=f["playerId"], name=f["name"], pos=f["pos"], slot="BE", inj=f.get("injuryStatus"), team=f.get("proTeamId"),
                            proj=round(pr, 1), adj=round(adjust(pr, ps), 1), ready=True, reason=None, value=pr, season=f.get("season_points") or 0,
                            ppg=(ps or {}).get("avg") or 0.0, games=(ps or {}).get("games") or 0,
                            kind="free agent" if f.get("status") == "FREEAGENT" else "waiver claim"))
    fa_rows = sorted(fa_rows, key=lambda r: -r["adj"])[:60]
    picks, close, cur_rows, base = [], [], list(rows), opt_total
    tried = set()
    for _ in range(6):
        if len(picks) == 3: break
        opt_now = optimize(cur_rows, slots)[0]
        best = None
        for f in fa_rows:
            if f["id"] in tried: continue
            o2, u2, t2 = optimize(cur_rows + [f], slots)
            if f["id"] not in u2: continue
            g = t2 - base
            if best is None or g > best[1]: best = (f, g, t2, o2)
        if not best or best[1] <= 0.05: break
        f, g, t2, o2 = best
        tried.add(f["id"])
        hole = any(o["id"] is None and (o["slot"] == f["pos"] or (o["slot"] == "FLEX" and f["pos"] in ("RB", "WR", "TE"))) for o in opt_now)
        # who he pushes out of the lineup, and how often he'd actually outscore that player
        ids2 = {o["id"] for o in o2}
        bumped = next((o for o in opt_now if o["id"] is not None and o["id"] not in ids2), None)
        pb = 1.0 if hole or not bumped else p_beats(f["adj"], f["pos"], bumped["adj"], bumped["pos"])
        # who to drop: a bench player who isn't needed this week AND isn't a better player over the season
        need_drop = len(cur_rows) >= capacity
        d = None
        if need_drop:
            cands = [r for r in cur_rows if r["slot"] != "IR" and r["id"] not in ids2]
            ok = [r for r in cands if r["ppg"] <= max(f["ppg"], f["adj"]) or r["games"] == 0 or (r["reason"] in ("out", "on IR") and r["ppg"] < f["adj"] + 3)]
            d = min(ok, key=lambda r: (r["ppg"], r["adj"])) if ok else None
        item = {"slot": f["pos"], "add": f["name"], "add_pos": f["pos"], "add_team": f["team"], "add_proj": f["adj"], "add_ppg": round(f["ppg"], 1),
                "replaces": bumped["name"] if bumped else None, "replaces_proj": bumped["adj"] if bumped else 0,
                "gain": round(g, 1), "p": round(pb, 2), "kind": f["kind"], "drop": d["name"] if d else None,
                "drop_ppg": round(d["ppg"], 1) if d else None, "fills_hole": hole, "id": f["id"]}
        if not hole and pb < P_ADD:
            item["why_not"] = f"beats {bumped['name'] if bumped else 'your starter'} only {round(pb * 100)}% of the time"
            close.append(item); continue
        if need_drop and not d:
            item["why_not"] = "everyone you could drop is a better player over the season"
            close.append(item); continue
        picks.append(item)
        cur_rows = [r for r in cur_rows if not d or r["id"] != d["id"]] + [f]
        base = t2
    pick_gain = round(sum(p_["gain"] for p_ in picks), 1)

    # trade ideas (only while the deadline is open): 1-for-1, 2-for-1 and 1-for-2 with every team.
    # Judged two ways: this week (best lineup totals -> win chance) and the rest of the season (points per game played).
    deadline_open = bool(deadline_ms) and deadline_ms > time.time() * 1000
    trades, by_team = [], {}
    from itertools import combinations

    def ros_total(rws):
        """Best lineup using each player's season points per game (healthy players, IR excluded)."""
        pool = [dict(r, adj=r["ppg"], ready=True) for r in rws if r["slot"] != "IR" and r.get("reason") != "on IR"]
        return optimize(pool, slots)[2]
    my_ros0 = ros_total(rows)

    def perceived(side):
        """How a manager tends to value a package: season points plus name value; a second player counts half."""
        v = sorted((x["av"] for x in side), reverse=True)
        return v[0] + 0.5 * sum(v[1:]) if v else 0.0
    def wp(total):
        return phi((total - opp_total) / (TEAM_SD * math.sqrt(2))) if opp_total is not None else None
    p_now = wp(opt_total)
    if deadline_open:
        give_pool = [r for r in rows if r["slot"] != "IR" and r["games"] > 0]
        gives = [(b,) for b in give_pool] + list(combinations(sorted(give_pool, key=lambda r: -r["ppg"])[:10], 2))
        for t in T:
            if t == me: continue
            their = team_rows(t, rosters, PN, bye, H, upto)
            _, _, their_base = optimize(their, slots)
            their_ros0 = ros_total(their)
            pool = [g for g in their if g["slot"] != "IR" and g["games"] > 0]
            gets = [(g,) for g in pool] + [c for c in combinations(sorted(pool, key=lambda r: -r["ppg"])[:10], 2)]
            cands = []
            for give in gives:
                gid = {x["id"] for x in give}
                for get in gets:
                    if len(give) == 2 and len(get) == 2: continue
                    mine2 = [r for r in rows if r["id"] not in gid] + [dict(g, slot="BE") for g in get]
                    _, u2, m2 = optimize(mine2, slots)
                    my_gain = m2 - opt_total
                    ros = ros_total(mine2) - my_ros0
                    if (my_gain < 2 and not (ros >= 2 and my_gain >= -0.5)) or ros < -2: continue
                    their2 = [r for r in their if r["id"] not in {g["id"] for g in get}] + [dict(x, slot="BE") for x in give]
                    _, tu2, t2 = optimize(their2, slots)
                    their_gain = t2 - their_base
                    their_ros = ros_total(their2) - their_ros0
                    fair = perceived(give) / max(perceived(get), 0.1)
                    if their_gain < -3 or their_ros < -1 or fair < 0.85: continue
                    pa = wp(m2)
                    dp = (pa - p_now) if pa is not None else my_gain / 40
                    score = 100 * dp + 0.6 * ros + 0.5 * their_ros + 0.3 * their_gain + 4 * min(fair, 1.2)
                    cands.append({"team": t, "give": [x["name"] for x in give], "give_ids": [x["id"] for x in give],
                                  "get": [g["name"] for g in get], "get_ids": [g["id"] for g in get],
                                  "give_pos": "/".join(x["pos"] for x in give), "get_pos": "/".join(g["pos"] for g in get),
                                  "my_gain": round(my_gain, 1), "their_gain": round(their_gain, 1), "ros": round(ros, 1), "their_ros": round(their_ros, 1),
                                  "p_after": round(pa, 3) if pa is not None else None, "fair": round(fair, 2), "rival": 0.05 < race_p.get(t, 0) < 0.95, "score": round(score, 2)})
            cands.sort(key=lambda x: -x["score"])
            top, seen = [], set()
            for x in cands:
                k = tuple(x["get_ids"])
                if k in seen: continue
                seen.add(k); top.append(x)
                if len(top) == 3: break
            by_team[str(t)] = top
            trades += top[:1]
        trades = sorted([x for x in trades if x["my_gain"] >= 3], key=lambda x: -x["score"])[:3]
        # keep the old single-name fields the page already reads
        for x in [y for v in by_team.values() for y in v]:
            x["give_team"] = None; x["get_team"] = None

    not_ready = [r for r in starters if not r["ready"]]
    unfixed = [h for h in holes if not any(p_["fills_hole"] and (p_["slot"] == h or h == "FLEX") for p_ in picks)]
    fix = None
    if short:
        fix = "pickup" if pick_gain >= short_by else ("trade" if trades else ("pickup" if picks else None))
    trade = {"recommended": bool(trades) and (short and pick_gain < short_by or bool(unfixed)), "deadline_open": deadline_open,
             "reason": ("No usable free agent for " + ", ".join(unfixed)) if unfixed else ("Pickups don't close the gap" if short and pick_gain < short_by else "Not needed for this week")}
    swap_gain = round(opt_total - cur_total, 1)
    real_swaps = [w for w in swaps if not w["tossup"]]
    status = "red" if (not_ready or holes or short) else ("yellow" if real_swaps else "green")
    if holes and any(p_["fills_hole"] for p_ in picks):
        head, action = f"Needs a pickup: {', '.join(holes)}", "pickups"
    elif not_ready:
        head, action = f"{len(not_ready)} starter{'s' if len(not_ready) != 1 else ''} can't play: fix lineup", "lineup"
    elif real_swaps:
        head, action = f"Lineup not optimized (+{swap_gain} pts)", "lineup"
    elif short:
        head, action = f"Best lineup still ~{short_by} pts short", "fix"
    else:
        head, action = "Lineup is optimized", "lineup"
    return {"week": week, "slots": total_slots, "ready": ready_n, "status": status, "headline": head, "action": action,
            "not_ready": [{"name": r["name"], "slot": r["slot"], "reason": r["reason"]} for r in not_ready],
            "optimal": [{k: v for k, v in o.items() if k not in ("value", "season")} for o in opt],
            "current_total": round(cur_total, 1), "optimal_total": round(opt_total, 1),
            "swaps": swaps, "holes": holes, "pickups": picks, "pickup_gain": pick_gain, "trade": trade, "trades": trades,
            "matchup": {"opp": opp, "my_best": round(opt_total, 1), "opp_best": round(opt_total if opp_total is None else opp_total, 1),
                        "p_win": round(p_win, 3) if p_win is not None else None, "target": TARGET, "short": short, "short_by": short_by, "fix": fix},
            "close_calls": close, "trades_by_team": by_team, "p_now": round(p_now, 3) if p_now is not None else None,
            "method": "ESPN projection (most accurate of the methods backtested on this season). A move is recommended only if the new player outscores the old one at least 60% of the time (lineup swap) or 65% (pickup), using how far real scores landed from projections this season."}


def run(slug):
    d = ROOT / "data" / slug / "latest"
    J = lambda k: json.loads((d / f"{k}.json").read_text())
    meta, league, teams = J("meta"), J("league"), J("teams")
    rosters, players, pnext = J("rosters"), J("players"), J("players_next")
    sched, box = J("matchups"), J("boxscores_current")
    T = {t["id"]: t for t in teams}
    me = meta.get("my_team_id")
    W = meta["scoring_period"]; NXT = meta.get("next_period", W + 1)
    FINAL = league["playoff"]["matchupPeriodCount"]; CUT = league["playoff"]["playoffTeamCount"]
    slots = {k: v for k, v in league["roster_slots"].items()}
    games = nfl_games([W, NXT])
    gW, gN = games.get(W, {"state": {}, "bye": [], "detail": {}}), games.get(NXT, {"state": {}, "bye": [], "detail": {}})
    PW = {p["playerId"]: p for p in players}; PN = {p["playerId"]: p for p in pnext}
    byname = {}
    for t, ros in rosters.items():
        for e in ros:
            byname[e["name"]] = e
    rnd = random.Random(7)

    # ---- current week: live scores + remaining players
    live = {}
    for g in box:
        sides = {}
        for s in ("home", "away"):
            cur, rem, played = 0.0, [], []
            for x in g[s]["lineup"]:
                if x["slot"] in ("BE", "IR"):
                    continue
                e = byname.get(x["name"], {})
                pid = x.get("playerId") or e.get("playerId"); tm = x.get("proTeamId") or e.get("proTeamId")
                pts = x["points"] or 0.0
                cur += pts
                st = gW["state"].get(tm)
                proj = (PW.get(pid, {}).get("projected_week") or 0.0)
                pos = pos_of(e) if e else None
                if st in ("pre", "in") and tm not in gW["bye"]:
                    mean = proj if st == "pre" else max(proj - pts, proj * 0.4)
                    sd = SD_POS.get(pos, 6.0) * (1 if st == "pre" else 0.7)
                    rem.append({"name": x["name"], "pos": pos, "team": tm, "mean": round(mean, 1), "sd": sd, "when": gW["detail"].get(tm, ""), "state": st})
            sides[s] = {"teamId": g[s]["teamId"], "current": round(cur, 2), "remaining": rem}
        live[frozenset((sides["home"]["teamId"], sides["away"]["teamId"]))] = sides

    def sample_side(sd_):
        return [sd_["current"] + sum(max(0.0, rnd.gauss(p["mean"], p["sd"])) for p in sd_["remaining"]) for _ in range(N)]

    w13 = {}
    for key, sd_ in live.items():
        h, a = sd_["home"], sd_["away"]
        sh, sa = sample_side(h), sample_side(a)
        p = sum(1 for x, y in zip(sh, sa) if x > y) / N
        status = "win_home" if p >= LOCK else "win_away" if p <= 1 - LOCK else "open"
        w13[(h["teamId"], a["teamId"])] = dict(h=h, a=a, sh=sh, sa=sa, p=p, status=status)

    # ---- next-week projections (optimal lineup from ESPN projections)
    H = J("player_history") if (d / "player_history.json").exists() else {}
    mu = {t: optimize(team_rows(t, rosters, PN, gN["bye"], H, W - 1), slots)[2] for t in T}

    # ---- schedule by week
    weeks = {}
    for g in sched:
        wk = g["matchupPeriodId"]
        if "away" not in g:
            continue
        weeks.setdefault(wk, []).append(g)

    # ---- simulate the rest of the regular season
    sims = []
    base = {t: dict(w=T[t]["record"]["wins"] + 0.5 * (T[t]["record"]["ties"] or 0), pf=T[t]["record"]["pointsFor"]) for t in T}
    g14 = [(g["home"]["teamId"], g["away"]["teamId"]) for g in weeks.get(NXT, [])] if NXT <= FINAL else []
    for i in range(N):
        wins = {t: base[t]["w"] for t in T}; pf = {t: base[t]["pf"] for t in T}
        res = {}; scores = {}
        for (h, a), m in w13.items():
            x, y = m["sh"][i], m["sa"][i]
            pf[h] += x; pf[a] += y
            hw = True if m["status"] == "win_home" else False if m["status"] == "win_away" else x > y
            wins[h if hw else a] += 1; res[("w%d" % W, h, a)] = hw
            if not g14: scores[h], scores[a] = x, y
        for h, a in g14:
            x, y = max(0, rnd.gauss(mu[h], TEAM_SD)), max(0, rnd.gauss(mu[a], TEAM_SD))
            pf[h] += x; pf[a] += y; scores[h], scores[a] = x, y
            wins[h if x > y else a] += 1; res[("w%d" % NXT, h, a)] = x > y
        order = sorted(T, key=lambda t: (-wins[t], -pf[t]))
        seed = {t: k + 1 for k, t in enumerate(order)}
        sims.append((wins, pf, seed, res, scores))

    def p_game(k, home_wins=True):
        v = sum(1 for s_ in sims if s_[3][k]) / N
        return v if home_wins else 1 - v

    race = {"teams": [], "cut": CUT}
    for t in T:
        race["teams"].append({"id": t, "name": T[t]["name"].strip(), "p_playoffs": round(sum(1 for s in sims if s[2][t] <= CUT) / N, 3),
                              "exp_wins": round(sum(s[0][t] for s in sims) / N, 2)})
    race["teams"].sort(key=lambda r: -r["p_playoffs"])

    try:
        opp = next((g["away"]["teamId"] if g["home"]["teamId"] == me else g["home"]["teamId"] for g in weeks.get(NXT, []) if me in (g["home"]["teamId"], g["away"]["teamId"])), None) if me is not None else None
        rp = {r["id"]: r["p_playoffs"] for r in race["teams"]}
        my_lineup = build_lineup(me, opp, rosters, PN, J("free_agents_next"), slots, gN["bye"], (league.get("trade") or {}).get("deadlineDate"), NXT, H, W - 1, T, rp) if me is not None else None
    except Exception as ex:
        import traceback; traceback.print_exc(); my_lineup = None

    # player performance for the Players tab (my roster + free agents in the history file)
    perf = {}
    FAP = {f["playerId"]: f.get("projected_week") or 0 for f in J("free_agents_next")}
    for pid, h in H.items():
        ps = perf_stats(h, W)
        perf[pid] = {"name": h["name"], "pos": h["pos"], "team": h["team"], "w": h["w"], "stats": ps,
                     "proj_next": round((PN.get(int(pid), {}) or {}).get("projected_week") or FAP.get(int(pid), 0), 1)}
    (d / "performance.json").write_text(json.dumps(perf))

    my = {}
    LW = NXT if g14 else W                      # last regular-season week still to be decided
    lastg = g14 or list(w13.keys())
    if me is not None and lastg and any(me in k for k in lastg):
        mk = lambda s: s[2][me] <= CUT
        keyL = next(k for k in lastg if me in k)
        w14me = lambda s: s[3][("w%d" % LW,) + keyL] == (keyL[0] == me)
        if g14 and any(me in k for k in w13):
            key13 = next(k for k in w13 if me in k)
            w13me = lambda s: s[3][("w%d" % W,) + key13] == (key13[0] == me)
            sc = []
            for a in (True, False):
                for b in (True, False):
                    sub = [s for s in sims if w13me(s) == a and w14me(s) == b]
                    sc.append({"w13_win": a, "w14_win": b, "share": round(len(sub) / N, 3), "p_playoffs": round(sum(map(mk, sub)) / len(sub), 3) if sub else None})
            my["scenarios"] = sc
        # by final win total
        fw = {}
        for s in sims:
            fw.setdefault(s[0][me], []).append(mk(s))
        my["by_wins"] = [{"wins": w, "share": round(len(v) / N, 3), "p_playoffs": round(sum(v) / len(v), 3)} for w, v in sorted(fw.items())]
        # score buckets given a week-14 win
        wins14 = [s for s in sims if w14me(s)]
        buckets = []
        for lo, hi in ((0, 100), (100, 115), (115, 130), (130, 999)):
            sub = [s for s in wins14 if lo <= s[4][me] < hi]
            if len(sub) > 200:
                buckets.append({"lo": lo, "hi": hi if hi < 999 else None, "p_playoffs": round(sum(map(mk, sub)) / len(sub), 3), "n": len(sub)})
        my["w14_win_by_score"] = buckets
        # rooting guide: swing in my playoff odds if another game goes each way, given I win week 14
        root = []
        cond = [s for s in sims if w14me(s)]
        for k in cond[0][3]:
            if me in (k[1], k[2]):
                continue
            yes = [s for s in cond if s[3][k]]; no = [s for s in cond if not s[3][k]]
            if len(yes) < 300 or len(no) < 300:
                continue
            py, pn = sum(map(mk, yes)) / len(yes), sum(map(mk, no)) / len(no)
            root.append({"week": k[0][1:], "home": k[1], "away": k[2], "if_home_wins": round(py, 3), "if_away_wins": round(pn, 3), "swing": round(abs(py - pn), 3)})
        root.sort(key=lambda r: -r["swing"])
        my["rooting"] = root[:6]
        my["decided_week"] = LW
        my["p_if_win"] = round(sum(map(mk, cond)) / len(cond), 3) if cond else None
        lose = [s for s in sims if not w14me(s)]
        my["p_if_lose"] = round(sum(map(mk, lose)) / len(lose), 3) if lose else None
        # paths in: my game plus the 3 biggest other games, every combination, with my odds in each
        top = [("w" + r["week"], r["home"], r["away"]) for r in root[:3]]
        mykey = ("w%d" % LW,) + keyL
        combos = {}
        for s in sims:
            c = (s[3][mykey] == (keyL[0] == me),) + tuple(s[3][k] for k in top)
            combos.setdefault(c, []).append(s)
        paths = []
        for c, sub in combos.items():
            pin = sum(map(mk, sub)) / len(sub)
            if len(sub) < 100 or pin < 0.05: continue
            ins = [s for s in sub if mk(s)]
            need = sorted(s[4].get(me, 0) for s in ins)
            games = [{"week": int(mykey[0][1:]), "home": mykey[1], "away": mykey[2], "winner": me if c[0] else (mykey[2] if mykey[1] == me else mykey[1]), "mine": True,
                      "p": round(p_game(mykey, (mykey[1] == me) == c[0]), 3)}]
            for k, hw in zip(top, c[1:]):
                games.append({"week": int(k[0][1:]), "home": k[1], "away": k[2], "winner": k[1] if hw else k[2], "mine": False, "p": round(p_game(k, hw), 3)})
            paths.append({"games": games, "share": round(len(sub) / N, 3), "p_playoffs": round(pin, 3),
                          "score_typical": round(need[len(need) // 4]) if need and pin < 0.97 else None})
        paths.sort(key=lambda x: -x["p_playoffs"])
        my["paths"] = paths[:5]
        my["cut_gap"] = {"my_pf": round(T[me]["record"]["pointsFor"], 1), "sixth_pf": next(round(T[t]["record"]["pointsFor"], 1) for t in sorted(T, key=lambda t: T[t]["playoffSeed"]) if T[t]["playoffSeed"] == CUT)}

    # ---- the same "what has to happen" detail for every team (Playoffs tab: tap any team)
    def team_detail(t):
        if not lastg or not any(t in k for k in lastg): return None
        mk_ = lambda s_: s_[2][t] <= CUT
        kL = next(k for k in lastg if t in k); tkey = ("w%d" % LW,) + kL
        won = lambda s_: s_[3][tkey] == (kL[0] == t)
        pall = sum(map(mk_, sims)) / N
        W_ = [s_ for s_ in sims if won(s_)]; L_ = [s_ for s_ in sims if not won(s_)]
        out_ = {"decided_week": LW, "p": round(pall, 3), "opp": kL[1] if kL[0] == t else kL[0],
                "p_if_win": round(sum(map(mk_, W_)) / len(W_), 3) if W_ else None,
                "p_if_lose": round(sum(map(mk_, L_)) / len(L_), 3) if L_ else None}
        if pall >= 0.995 or pall <= 0.005:
            out_["rooting"] = []; out_["paths"] = []; return out_
        base_ = W_ if (out_["p_if_lose"] or 0) < 0.01 else sims
        rt = []
        for k in sims[0][3]:
            if t in (k[1], k[2]): continue
            yes = [s_ for s_ in base_ if s_[3][k]]; no = [s_ for s_ in base_ if not s_[3][k]]
            if len(yes) < 300 or len(no) < 300: continue
            py, pn = sum(map(mk_, yes)) / len(yes), sum(map(mk_, no)) / len(no)
            rt.append({"week": k[0][1:], "home": k[1], "away": k[2], "if_home_wins": round(py, 3), "if_away_wins": round(pn, 3), "swing": round(abs(py - pn), 3)})
        rt.sort(key=lambda r: -r["swing"])
        out_["rooting"] = rt[:4]; out_["rooting_given_win"] = base_ is W_
        top = [("w" + r["week"], r["home"], r["away"]) for r in rt[:3]]
        combos = {}
        for s_ in sims:
            combos.setdefault((won(s_),) + tuple(s_[3][k] for k in top), []).append(s_)
        ps = []
        for c, sub in combos.items():
            if len(sub) < 100: continue
            pin = sum(map(mk_, sub)) / len(sub)
            need = sorted(s_[4].get(t, 0) for s_ in sub if mk_(s_))
            games = [{"week": LW, "home": kL[0], "away": kL[1], "winner": t if c[0] else out_["opp"], "mine": True,
                      "p": round(p_game(tkey, (kL[0] == t) == c[0]), 3)}]
            for k, hw in zip(top, c[1:]):
                games.append({"week": int(k[0][1:]), "home": k[1], "away": k[2], "winner": k[1] if hw else k[2], "mine": False, "p": round(p_game(k, hw), 3)})
            ps.append({"games": games, "share": round(len(sub) / N, 3), "p_playoffs": round(pin, 3),
                       "score_typical": round(need[len(need) // 4]) if need and 0.05 <= pin < 0.97 else None})
        ps.sort(key=lambda x: -x["p_playoffs"])
        out_["paths"] = ps
        return out_
    team_detail_all = {str(t): team_detail(t) for t in T}

    # ---- "what needs to happen": the sequence that gets me in (or, if I'm likely in, the sequence that knocks me out)
    if me is not None and my:
        pm = my_p = next(r["p_playoffs"] for r in race["teams"] if r["id"] == me)
        mk = lambda s_: s_[2][me] <= CUT
        if pm >= 0.999: seq = {"mode": "clinched", "steps": [], "facts": []}
        elif pm <= 0.001: seq = {"mode": "out", "steps": [], "facts": []}
        else:
            mode = "need" if pm < 0.5 else "avoid"
            S = [s_ for s_ in sims if mk(s_) == (mode == "need")]
            keys = list(sims[0][3].keys())
            facts, steps = [], []
            for k in keys:
                b = sum(1 for s_ in sims if s_[3][k]) / N
                f = sum(1 for s_ in S if s_[3][k]) / len(S)
                involves_me = me in (k[1], k[2])
                if k[0] == "w%d" % W and (k[1], k[2]) in w13 and w13[(k[1], k[2])]["status"] != "open" and involves_me:
                    facts.append({"week": W, "home": k[1], "away": k[2], "winner": k[1] if w13[(k[1], k[2])]["status"] == "win_home" else k[2]})
                    continue
                if max(f, 1 - f) >= 0.8 and abs(f - b) >= 0.1:
                    winner = k[1] if f >= 0.5 else k[2]
                    steps.append({"week": int(k[0][1:]), "home": k[1], "away": k[2], "winner": winner, "p_given": round(max(f, 1 - f), 3),
                                  "mine": involves_me, "i_win": winner == me})
            steps.sort(key=lambda x: (x["week"], not x["mine"], -x["p_given"]))
            sc = sorted(s_[4][me] for s_ in S if w14me(s_))
            score = round(sc[len(sc) // 4], 0) if sc else None
            # chance that the whole listed sequence happens, and my odds if it does
            def ok(s_):
                for x in steps:
                    k = ("w%d" % x["week"], x["home"], x["away"])
                    if s_[3][k] != (x["winner"] == x["home"]): return False
                return score is None or s_[4].get(me, 0) >= score or mode == "avoid"
            allm = [s_ for s_ in sims if ok(s_)]
            seq = {"mode": mode, "share_of_outcomes": round(len(S) / N, 3), "facts": facts, "steps": steps,
                   "my_score_typical": score, "all_steps_share": round(len(allm) / N, 3),
                   "p_result_if_all": round(sum(1 for s_ in allm if mk(s_) == (mode == "need")) / len(allm), 3) if allm else None}
        my["sequence"] = seq

    # ---- assemble per-week matchup lists
    mw = {}
    for wk, gs in sorted(weeks.items()):
        rows = []
        for g in gs:
            h, a = g["home"]["teamId"], g["away"]["teamId"]
            row = {"home": h, "away": a, "hs": g["home"]["totalPoints"], "as": g["away"]["totalPoints"], "winner": g["winner"]}
            if wk == W and (h, a) in w13:
                m = w13[(h, a)]
                row.update(hs=m["h"]["current"], **{"as": m["a"]["current"]}, live=True, p_home=round(m["p"], 3), status=m["status"],
                           rem_home=[{k: v for k, v in r.items() if k != "sd"} for r in m["h"]["remaining"]],
                           rem_away=[{k: v for k, v in r.items() if k != "sd"} for r in m["a"]["remaining"]])
            elif wk == NXT and wk <= FINAL:
                row.update(proj=True, mu_home=round(mu[h], 1), mu_away=round(mu[a], 1), p_home=round(phi((mu[h] - mu[a]) / (TEAM_SD * math.sqrt(2))), 3))
            rows.append(row)
        mw[wk] = rows
    # everything the page's trade tool needs to re-run the lineup math in the browser
    try:
        opp_of = {}
        for g in weeks.get(NXT, []):
            opp_of[g["home"]["teamId"]] = g["away"]["teamId"]; opp_of[g["away"]["teamId"]] = g["home"]["teamId"]
        keep = ("id", "name", "pos", "team", "slot", "proj", "ready", "reason", "ppg", "games", "av", "inj")
        sc = [x for x in (my or {}).get("scenarios", []) if x.get("p_playoffs") is not None and x.get("share")]
        def pin(win):
            v = [x for x in sc if x["w14_win"] == win]
            tot = sum(x["share"] for x in v)
            return round(sum(x["share"] * x["p_playoffs"] for x in v) / tot, 3) if tot else None
        tdata = {"week": NXT, "me": me, "slots": slots, "team_sd": TEAM_SD, "miss_sd": MISS_SD,
                 "deadline": (league.get("trade") or {}).get("deadlineDate"), "opp_of": {str(k_): v for k_, v in opp_of.items()},
                 "p_in_if_win": pin(True), "p_in_if_lose": pin(False),
                 "race": {str(r["id"]): r["p_playoffs"] for r in race["teams"]},
                 "teams": {str(t): [{k_: (round(v, 2) if isinstance(v, float) else v) for k_, v in r.items() if k_ in keep}
                                    for r in team_rows(t, rosters, PN, gN["bye"], H, W - 1)] for t in T}}
        (d / "trade.json").write_text(json.dumps(tdata))
    except Exception:
        import traceback; traceback.print_exc()

    out = {"generated_utc": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat() + "Z", "current_week": W, "next_week": NXT, "final_regular_week": FINAL,
           "playoff_weeks": [FINAL + 1, league.get("finalScoringPeriod") or FINAL + 3], "my_team_id": me, "matchups": mw, "race": race, "race_detail": team_detail_all, "my": my, "lineup": my_lineup,
           "assumptions": {"remaining_player_sd": SD_POS, "team_sd_future_week": TEAM_SD, "lock_threshold": LOCK, "sims": N,
                           "notes": "Win >=99% counts as a win. Players never score below 0. Week-14+ scores use ESPN projections, so they are rough."}}
    (d / "outlook.json").write_text(json.dumps(out, indent=1))
    print(slug, "ok; my playoff odds:", next((r["p_playoffs"] for r in race["teams"] if r["id"] == me), None))


if __name__ == "__main__":
    slugs = [l["slug"] for l in json.loads((ROOT / "leagues.json").read_text())]
    for s in (sys.argv[1:] or slugs):
        try:
            run(s)
        except Exception as e:
            import traceback; traceback.print_exc(); print(f"[FAIL] outlook {s}: {type(e).__name__}: {e}")
