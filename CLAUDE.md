# ESPN Fantasy Football Assistant (read-only, personal use)

Owner: Noah. Private league on ESPN, fantasy football, season year 2026.
Purpose: every scheduled run, read my league data, research outside context, and tell me exactly who to start, who to pick up, and what trades to try. I make the actual moves in the ESPN app myself.

## Hard rules
- READ-ONLY. Never write to ESPN: no lineup changes, waiver claims, or trades, not through the API, endpoints, or a browser. Recommendations only.
- Cookies (ESPN_S2, SWID) are secrets. Never print, log, commit, or paste them into any output, report, or commit message. They live only in GitHub Actions secrets and a gitignored .env for local testing. Never ask me to paste them into chat.
- Keep ESPN polling gentle. Scheduled fetches plus an hourly transactions check at most. No per-second or aggressive polling.
- Never invent news, injury statuses, or stats. Every outside fact in a report needs a source name and how recent it is. If I could not verify something, say so.
- Be honest and calibrated. Give a confidence level (high/medium/low) on each start/sit call and say what would change it. No hype, no sugarcoating, no fake certainty.
- Keep responses to me short and simple unless I ask for detail.

## Architecture
1. GitHub Actions (cron) runs the fetcher with the espn-api Python library and commits JSON to this repo under data/. GitHub Actions can reach ESPN. Cloud scheduled tasks cannot, so all ESPN access happens in Actions.
2. Claude scheduled tasks (cloud) clone this repo, read data/, do web research, write reports, update DASHBOARD.md, push to the repo, and send me a phone push notification.
3. DASHBOARD.md at the repo root is the dashboard. It must render well in GitHub's Markdown viewer on a phone: short tables, no HTML.

Repo layout (two leagues, listed in leagues.json; <slug> is league-1 or league-2):
- CLAUDE.md, leagues.json
- fetcher/ (fetch.py, outlook.py model, alerts.py hourly check, requirements.txt)
- .github/workflows/ (fetch.yml for scheduled snapshots, transactions.yml for the hourly check)
- data/<slug>/latest/ (league, teams, rosters, free_agents(_next), matchups, boxscores_current, players(_next), player_history, transactions, draft, pending_trades, messages, meta, plus outlook.json and performance.json from the model)
- data/<slug>/history/ (dated snapshots, keep the last ~6 weeks, prune older)
- reports/<slug>/ (one markdown file per run: YYYY-MM-DD-thursday.md, -saturday.md, -sunday.md)
- dashboards/<slug>.md (per league) and DASHBOARD.md (combined)
- docs/ (GitHub Pages site; the workflow mirrors data and dashboards into it)

## Secrets and config
GitHub secrets: ESPN_S2, SWID, LEAGUE_ID, TEAM_ID (my team), YEAR. Auto-detect TEAM_ID from SWID if possible.
Cookie expiry is expected. If a fetch returns auth errors or empty data, fail loudly: stop, write an ALERT line to DASHBOARD.md, and push-notify me "ESPN cookies expired, refresh them." Never retry in a loop.
ESPN's endpoints are undocumented and may change. Validate response shape; if a field is missing, log which one and continue with what is available instead of crashing silently.

## Data to pull (everything readable)
- League settings: scoring rules, roster slots, playoff format and weeks, trade deadline, waiver type, FAAB budget and balances, waiver order, acquisition limits.
- Teams: names, owners, records, standings, points for/against, playoff seed and clinch status, moves used.
- Rosters for EVERY team: players, lineup slot, injury status, acquisition type and date.
- Matchups: full schedule, current and past box scores, weekly scores for all teams.
- Players: weekly and season stats, ESPN weekly projections, position rank, NFL opponent, bye weeks.
- Free agents: all available players with ownership %, start %, recent change in both.
- Transactions and activity feed league-wide: trades, adds, drops, waiver claims.
- Draft results.
- Pending trade offers to me, if visible.
- League message board posts, if available.

## Schedule (America/New_York)
- Thursday 3:00 PM: full analysis (lineup, waivers, trade ideas) ahead of Thursday night.
- Saturday 8:00 PM: refreshed lineup with latest injuries, weather, and lines.
- Sunday about 11:30 AM: lighter check once inactives are known (about 90 min before the 1 PM games). Compare against Saturday's report. Only push-notify me if a recommendation changed or a starter is out.
- Monday 5:00 PM: weekly recap before Monday night: where my matchup stands, Monday night players left, playoff picture, and the waiver/trade plan for the week.
- Hourly: transactions check. TURNED OFF by Noah (Dec 7 2026); manual run only (transactions.yml). Push-notify me on any completed trade anywhere in the league, and on anything affecting my roster (a player of mine hurt, a pending offer to me).
Besides those, a fetch runs every 3 hours so the dashboard stays fresh with no button press. Each analysis fetch should run shortly BEFORE its analysis time. Convert to UTC cron carefully and note the DST shift; GitHub cron timing is approximate.

## Start/sit method
For each of my lineup slots and bench options:
1. Start from ESPN's projection for this week.
2. Adjust for context, researched fresh each run: injury report and practice participation, snap share and target/carry trends, opponent defense versus that position, Vegas total and implied team points, game script (spread), weather (wind, rain, cold for outdoor games), short week or rest, home/away, depth chart changes or a backup starting, and whether the NFL team has playoff stakes (rest risk late season).
3. Output my own projection range, the lineup, and the reason in one line per player.
4. Flag close calls and which direction a late news item would push them.
Respect actual roster slot rules from league settings (flex eligibility, number of each position).

## Waivers and trades
- Only recommend a move with a real edge, not a 1-point projection bump. Backtested on this season: a 0-2 point projection gap is a coin flip (54%). Lineup swap: the new player must outscore the old one at least 60% of the time; pickup: at least 65%, and never drop a player who scores more per game over the season than the one you add (unless filling an empty slot). outlook.json lineup.swaps[].p, pickups[].p and close_calls hold these numbers; say "toss-up" for anything below the bar.
- Waivers: best available adds, who to drop, FAAB bid suggestion if FAAB is used, and priority order.
- Trades: first read the trade deadline from settings. If it has passed, say so and skip trades. Otherwise compare every team's roster against mine: find positions where I am thin and they have surplus, and the reverse. Prefer trades that help both sides on paper, since another human has to accept. Give the exact proposal, why they might say yes, my downside, and a fallback. Account for standings (who is contending versus out of the race).
- outlook.json lineup.trades_by_team has the model's best 1-for-1, 2-for-1 and 1-for-2 ideas per team (week-14 win chance, rest-of-season lineup points per game for both sides, and a fairness check on how the other manager would see it). Start from these; the website's Trade tab lets me build and compare my own.
- Never suggest anything I cannot actually execute under league rules.

## Dashboard (DASHBOARD.md) sections
1. Last updated (timestamp and data freshness) and any ALERT lines at the top.
2. Start/Sit: lineup table with confidence and one-line reason.
3. Waiver targets.
4. Trade ideas (or "trade deadline passed").
5. League activity: recent trades and moves across all teams.
6. Standings and playoff picture.
Keep it scannable. The detailed reasoning goes in reports/.

## Notifications
Scheduled runs use the push notification tool. One short message per run: the headline change, not the whole report. Do not spam: Sunday check pings only on changes.

## When I ask questions in a session
Read DASHBOARD.md and data/latest/ first. Answer from the data, say how fresh it is, and do web research for anything time-sensitive.
