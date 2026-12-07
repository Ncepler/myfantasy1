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


SLOT_ORDER = ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "D/ST", "K"]


def build_lineup(me, rosters, pnext, fa_next, slots, bye, deadline_ms, week):
    """My lineup for `week`: readiness, optimized lineup, pickups, and whether a trade is worth trying."""
    PN = {p["playerId"]: p for p in pnext}
    rows = []
    for e in rosters[str(me)]:
        p = PN.get(e["playerId"], {})
        pr = p.get("projected_week") or 0.0
        reason = None
        if e.get("proTeamId") in bye: reason = "bye week"
        elif e["injuryStatus"] in ("OUT",): reason = "out"
        elif e["injuryStatus"] in ("INJURY_RESERVE",): reason = "on IR"
        elif pr <= 0: reason = "projected 0"
        rows.append(dict(id=e["playerId"], name=e["name"], pos=pos_of(e), slot=e["lineupSlot"], inj=e["injuryStatus"],
                         proj=round(pr, 1), ready=reason is None, reason=reason,
                         value=max(pr, (p.get("season_points") or 0) / 13.0)))
    starters = [r for r in rows if r["slot"] not in ("BE", "IR")]
    total_slots = sum(slots.get(k, 0) for k in ("QB", "RB", "WR", "TE", "FLEX", "D/ST", "K"))
    ready_n = sum(1 for r in starters if r["ready"])
    # optimal lineup from ready players
    pool = [r for r in rows if r["ready"] and r["slot"] != "IR"]
    opt, used = [], set()
    for pos in ("QB", "RB", "WR", "TE", "D/ST", "K"):
        c = sorted([r for r in pool if r["pos"] == pos], key=lambda r: -r["proj"])
        for k in range(slots.get(pos, 0)):
            if k < len(c): opt.append(dict(c[k], slot=pos)); used.add(c[k]["id"])
            else: opt.append(dict(slot=pos, name=None, pos=pos, proj=0.0, id=None))
    fl = sorted([r for r in pool if r["pos"] in ("RB", "WR", "TE") and r["id"] not in used], key=lambda r: -r["proj"])
    for k in range(slots.get("FLEX", 0)):
        if k < len(fl): opt.append(dict(fl[k], slot="FLEX")); used.add(fl[k]["id"])
        else: opt.append(dict(slot="FLEX", name=None, pos="FLEX", proj=0.0, id=None))
    cur_ids = {r["id"] for r in starters}
    for o in opt:
        o["change"] = "new" if o["id"] is not None and o["id"] not in cur_ids else ""
    cur_total = sum(r["proj"] for r in starters if r["ready"])
    opt_total = sum(o["proj"] for o in opt)
    ins = [o for o in opt if o["change"] == "new"]
    outs = [r for r in starters if r["id"] not in used]
    swaps = []
    for o in sorted(ins, key=lambda o: -o["proj"]):
        same = [r for r in outs if r["pos"] == o["pos"]] or outs
        out = same[0] if same else None
        if out: outs.remove(out)
        swaps.append({"in": o["name"], "in_proj": o["proj"], "out": out["name"] if out else None, "out_proj": out["proj"] if out else 0,
                      "out_reason": out["reason"] if out else None, "slot": o["slot"]})
    holes = [o["slot"] for o in opt if o["id"] is None]
    # free-agent pickups
    # drop candidates: lowest long-term value (not just this week's projection, so a bye-week star is protected)
    bench = sorted([r for r in rows if r["slot"] == "BE" and r["id"] not in used], key=lambda r: r["value"])
    capacity = total_slots + slots.get("BE", 0) + slots.get("IR", 0)
    fas = [f for f in fa_next if (f["projected_week"] or 0) > 0 and f["injuryStatus"] not in ("OUT", "INJURY_RESERVE", "SUSPENSION")]
    picks, taken, drops = [], set(), []
    for o in sorted(opt, key=lambda o: o["proj"]):
        elig = ("RB", "WR", "TE") if o["slot"] == "FLEX" else (o["slot"],)
        c = [f for f in fas if f["pos"] in elig and f["playerId"] not in taken]
        if not c: continue
        f = max(c, key=lambda f: f["projected_week"])
        gain = f["projected_week"] - o["proj"]
        if o["id"] is None or gain >= (3.5 if o["slot"] in ("QB", "K", "D/ST") else 1.9):
            d = None
            if len(rows) + len(picks) >= capacity:
                d = next((b for b in bench if b["id"] not in drops), None)
                if d: drops.append(d["id"])
            picks.append({"slot": o["slot"], "add": f["name"], "add_pos": f["pos"], "add_proj": round(f["projected_week"], 1), "add_team": f.get("proTeamId"),
                          "replaces": o["name"], "gain": round(gain, 1), "kind": "free agent" if f["status"] == "FREEAGENT" else "waiver claim",
                          "drop": d["name"] if d else None, "fills_hole": o["id"] is None})
            taken.add(f["playerId"])
    picks.sort(key=lambda p: -p["gain"])
    unfixed = [h for h in holes if not any(p["slot"] == h and p["fills_hole"] for p in picks)]
    deadline_open = bool(deadline_ms) and deadline_ms > time.time() * 1000
    not_ready = [r for r in starters if not r["ready"]]
    if unfixed or len(not_ready) - len(swaps) >= 2:
        trade = {"recommended": deadline_open, "deadline_open": deadline_open,
                 "reason": ("No usable free agent for " + ", ".join(unfixed) if unfixed else "Several starters can't play") + ("; try a trade." if deadline_open else "; trade deadline has passed.")}
    else:
        trade = {"recommended": False, "deadline_open": deadline_open, "reason": "Free agents and your bench cover it." if picks or swaps else "No trade needed."}
    swap_gain = round(opt_total - cur_total, 1)
    if not_ready or holes:
        status = "red"
    elif swap_gain >= 0.5:
        status = "yellow"
    else:
        status = "green"
    if status == "green":
        head, action = "Lineup is optimized", "lineup"
    elif holes and picks and any(p["fills_hole"] for p in picks):
        head, action = f"Needs a pickup: {', '.join(holes)}", "pickups"
    elif unfixed and trade["recommended"]:
        head, action = "Try a trade to fill " + ", ".join(unfixed), "trade"
    elif status == "red":
        head, action = f"{len(not_ready)} starter{'s' if len(not_ready) != 1 else ''} can't play: fix lineup", "lineup"
    else:
        head, action = f"Lineup not optimized (+{swap_gain} pts)", "lineup"
    return {"week": week, "slots": total_slots, "ready": ready_n, "status": status, "headline": head, "action": action,
            "not_ready": [{"name": r["name"], "slot": r["slot"], "reason": r["reason"]} for r in not_ready],
            "current": [{k: v for k, v in r.items() if k != "value"} for r in starters], "optimal": [{k: v for k, v in o.items() if k != "value"} for o in opt], "current_total": round(cur_total, 1), "optimal_total": round(opt_total, 1),
            "swaps": swaps, "holes": holes, "pickups": picks, "trade": trade}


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
    def proj_rows(t):
        out = []
        for e in rosters[str(t)]:
            p = PN.get(e["playerId"], {})
            pr = p.get("projected_week") or 0.0
            if e.get("proTeamId") in gN["bye"]:
                pr = 0.0
            out.append(dict(id=e["playerId"], pos=pos_of(e), slot=e["lineupSlot"], inj=e["injuryStatus"], proj=pr))
        return out
    mu = {t: best_lineup(proj_rows(t), slots) for t in T}

    try:
        my_lineup = build_lineup(me, rosters, pnext, J("free_agents_next"), slots, gN["bye"], (league.get("trade") or {}).get("deadlineDate"), NXT) if me is not None else None
    except Exception as ex:
        import traceback; traceback.print_exc(); my_lineup = None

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
        res = {}
        for (h, a), m in w13.items():
            x, y = m["sh"][i], m["sa"][i]
            pf[h] += x; pf[a] += y
            hw = True if m["status"] == "win_home" else False if m["status"] == "win_away" else x > y
            wins[h if hw else a] += 1; res[("w13", h, a)] = hw
        scores = {}
        for h, a in g14:
            x, y = max(0, rnd.gauss(mu[h], TEAM_SD)), max(0, rnd.gauss(mu[a], TEAM_SD))
            pf[h] += x; pf[a] += y; scores[h], scores[a] = x, y
            wins[h if x > y else a] += 1; res[("w14", h, a)] = x > y
        order = sorted(T, key=lambda t: (-wins[t], -pf[t]))
        seed = {t: k + 1 for k, t in enumerate(order)}
        sims.append((wins, pf, seed, res, scores))

    race = {"teams": [], "cut": CUT}
    for t in T:
        race["teams"].append({"id": t, "name": T[t]["name"].strip(), "p_playoffs": round(sum(1 for s in sims if s[2][t] <= CUT) / N, 3),
                              "exp_wins": round(sum(s[0][t] for s in sims) / N, 2)})
    race["teams"].sort(key=lambda r: -r["p_playoffs"])
    my = {}
    if me is not None and g14:
        mk = lambda s: s[2][me] <= CUT
        key13 = next(k for k in w13 if me in k); key14 = next(k for k in g14 if me in k)
        w13me = lambda s: s[3][("w13",) + key13] == (key13[0] == me)
        w14me = lambda s: s[3][("w14",) + key14] == (key14[0] == me)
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
        my["cut_gap"] = {"my_pf": round(T[me]["record"]["pointsFor"], 1), "sixth_pf": next(round(T[t]["record"]["pointsFor"], 1) for t in sorted(T, key=lambda t: T[t]["playoffSeed"]) if T[t]["playoffSeed"] == CUT)}

    # ---- "what needs to happen": the sequence that gets me in (or, if I'm likely in, the sequence that knocks me out)
    if me is not None and g14:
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
                if k[0] == "w13" and (k[1], k[2]) in w13 and w13[(k[1], k[2])]["status"] != "open" and involves_me:
                    facts.append({"week": 13, "home": k[1], "away": k[2], "winner": k[1] if w13[(k[1], k[2])]["status"] == "win_home" else k[2]})
                    continue
                if max(f, 1 - f) >= 0.8 and abs(f - b) >= 0.1:
                    winner = k[1] if f >= 0.5 else k[2]
                    steps.append({"week": int(k[0][1:]), "home": k[1], "away": k[2], "winner": winner, "p_given": round(max(f, 1 - f), 3),
                                  "mine": involves_me, "i_win": winner == me})
            steps.sort(key=lambda x: (x["week"], not x["mine"], -x["p_given"]))
            sc = sorted(s_[4][me] for s_ in S if s_[3][("w14",) + key14] == (key14[0] == me)) if key14 else []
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
    out = {"generated_utc": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat() + "Z", "current_week": W, "next_week": NXT, "final_regular_week": FINAL,
           "playoff_weeks": [FINAL + 1, league.get("finalScoringPeriod") or FINAL + 3], "my_team_id": me, "matchups": mw, "race": race, "my": my, "lineup": my_lineup,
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
