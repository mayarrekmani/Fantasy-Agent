"""
Dynasty trade and league strength tool.

Blends open dynasty value sources into one number per player (0 to 100), scores a trade against it, and ranks
every team in a Sleeper dynasty league slot by slot (WR1, WR2, WR3, then RB, TE, QB). Prints to the console and
writes dynasty.html in the same style as lineups.html.

Sources (each joined on Sleeper ID, never on names):
    DynastyProcess   open CSVs on GitHub; FantasyPros expert consensus turned into values. Also the ID crosswalk.
    FantasyCalc      values from real dynasty trades; public JSON feed with Sleeper IDs.
Dynasty Dealer and KeepTradeCut have no public API, so they are not used.

Run:
    py dynasty.py                                     league table for your dynasty league
    py dynasty.py --give "Ja'Marr Chase" --get "Bijan Robinson" "2027 1st"
    py dynasty.py --mode rebuild --give ... --get ...  (default mode is contend)
    py dynasty.py --check                              data checks and the hand-checked self test
Options: --user NAME, --league ID.
"""
import argparse
import bisect
import json
import os
import re
import statistics
import sys
import time
import webbrowser
from datetime import date, datetime

import fantasy as F
from fantasy import esc

# --------------------------------------------------------------------------
# Settings. Every number here is a starting guess from the brief; tune it against trades made in the league.
# --------------------------------------------------------------------------
SOURCE_WEIGHTS = {"DynastyProcess": 1.0, "FantasyCalc": 1.0}
PACKAGE_R = 0.8            # each extra asset on a side counts this much of the one before it
TIMELINE_H = 0.10          # contend: +h at 27 and older, -h/2 at 23 and younger; rebuild flips the signs
LAMBDA = {"contend": 0.5, "rebuild": 0.1}  # weight on the change in your starting lineup
EVEN_SHARE = 0.10          # a score within this share of the bigger package is roughly even
SLOT_WEIGHTS = (1.0, 0.8, 0.6)  # group score = 1.0 x1 + 0.8 x2 + 0.6 x3
BENCH_WEIGHT = 0.2
MAX_AGE_DAYS = 7           # refuse values older than this
PICK_YEARS = 3             # future drafts each team holds picks in
OUTPUT_FILE = "dynasty.html"

DP = "https://raw.githubusercontent.com/dynastyprocess/data/master/files/"
FC = "https://api.fantasycalc.com/values/current?isDynasty=true&numQbs={qbs}&numTeams={teams}&ppr={ppr}"
POSITIONS = ("WR", "RB", "TE", "QB")  # order of the slot tables
ORD = {1: "1st", 2: "2nd", 3: "3rd"}


# --------------------------------------------------------------------------
# Picks: both sources name them differently, so they share one key, e.g. "pick:2027:1:early"
# --------------------------------------------------------------------------
def pick_key(name):
    """'2027 Early 1st', '2027 1st (Early)', '2027 round 1' -> 'pick:2027:1:early'. None if not a pick name."""
    s = (name or "").lower()
    m = re.fullmatch(r"\s*(20\d\d)\s+(?:(early|mid|late)\s+)?(?:(\d)(?:st|nd|rd|th)|round\s*(\d))"
                     r"\s*(?:\((early|mid|late)\))?\s*", s)
    if not m:
        return None
    return f"pick:{m[1]}:{m[3] or m[4]}:{m[2] or m[5] or ''}"


def pick_name(key):
    _, year, rnd, tier = key.split(":")
    r = int(rnd)
    return f"{year} {tier.title() + ' ' if tier else ''}{ORD.get(r, f'{r}th')}"


# --------------------------------------------------------------------------
# Task 1 and 2: load each source as {asset_id: raw value}
# --------------------------------------------------------------------------
def load_dynastyprocess(sf):
    rows = F.download_csv(DP + "values-players.csv", "dp_values_players.csv", 24)
    picks = F.download_csv(DP + "values-picks.csv", "dp_values_picks.csv", 24)
    ids = F.download_csv(DP + "db_playerids.csv", "dp_playerids.csv", 24 * 7)
    if not rows or not ids:
        sys.exit("Could not load DynastyProcess values. Check the internet connection and try again.")
    scraped = max(r["scrape_date"] for r in rows)
    old = (date.today() - date.fromisoformat(scraped)).days
    if old > MAX_AGE_DAYS:
        sys.exit(f"DynastyProcess values are {old} days old (scraped {scraped}); refusing values older than "
                 f"{MAX_AGE_DAYS} days.")
    fp2sl = {r["fantasypros_id"]: r["sleeper_id"] for r in ids
             if r["fantasypros_id"] not in ("", "NA") and r["sleeper_id"] not in ("", "NA")}
    col = "2qb" if sf else "1qb"
    vals, ages, dups, unmatched = {}, {}, [], []
    for r in rows:
        sid = fp2sl.get(r["fp_id"])
        if not sid:
            unmatched.append(r["player"])
            continue
        if sid in vals:
            dups.append(r["player"])
        vals[sid] = max(vals.get(sid, 0.0), float(r["value_" + col]))
        if r["age"] not in ("", "NA"):
            ages[sid] = float(r["age"])
    # The picks file has rankings only; turn them into values with the players' own ranking-to-value curve.
    curve = sorted((float(r["ecr_" + col]), float(r["value_" + col])) for r in rows if r["ecr_" + col] not in ("", "NA"))
    xs = [c[0] for c in curve]
    for r in picks or []:
        key = pick_key(r["player"])
        if key and r["ecr_" + col] not in ("", "NA"):
            vals[key] = interp(xs, [c[1] for c in curve], float(r["ecr_" + col]))
    stats = {"file_rows": len(rows), "players": len(vals) - sum(k.startswith("pick:") for k in vals),
             "dups": dups, "unmatched": unmatched, "scraped": scraped}
    return vals, ages, stats


def interp(xs, ys, x):
    i = bisect.bisect_left(xs, x)
    if i <= 0:
        return ys[0]
    if i >= len(xs):
        return ys[-1]
    t = (x - xs[i - 1]) / ((xs[i] - xs[i - 1]) or 1)
    return ys[i - 1] + t * (ys[i] - ys[i - 1])


def load_fantasycalc(sf, teams, ppr):
    """FantasyCalc's feed, cached a day. Returns ({}, {}, note) if it is down and the cache is too old."""
    qbs = 2 if sf else 1
    path = os.path.join(F.CACHE_DIR, f"fantasycalc_{qbs}qb_{teams}t_{ppr:g}ppr.json")
    age_h = (time.time() - os.path.getmtime(path)) / 3600 if os.path.exists(path) else None
    note = ""
    if age_h is None or age_h > 24:
        try:
            r = F.HTTP.get(FC.format(qbs=qbs, teams=teams, ppr=f"{ppr:g}"), timeout=60)
            r.raise_for_status()
            data = r.json()
            os.makedirs(F.CACHE_DIR, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            age_h = 0
        except (F.requests.RequestException, ValueError) as e:
            note = f"FantasyCalc could not be reached ({type(e).__name__})"
    if age_h is None or age_h > MAX_AGE_DAYS * 24:
        return {}, {}, (note or "FantasyCalc values are too old") + "; it is left out of the blend."
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    vals, ages = {}, {}
    for row in data:
        p = row["player"]
        key = pick_key(p["name"]) if p.get("position") == "PICK" else p.get("sleeperId")
        if key:
            vals[key] = float(row["value"])
            if p.get("maybeAge"):
                ages[key] = float(p["maybeAge"])
    return vals, ages, note + ("; using a cached copy." if note else "")


# --------------------------------------------------------------------------
# Formulas 1 to 4
# --------------------------------------------------------------------------
def blend(sources, weights):
    """Formula 1: scale each source so its top asset is 100, then a weighted average over the sources listing it."""
    tops = {s: max(v.values()) for s, v in sources.items() if v}
    out = {}
    for a in set().union(*(sources[s] for s in tops)):
        have = [s for s in tops if a in sources[s]]
        out[a] = sum(weights[s] * 100 * sources[s][a] / tops[s] for s in have) / sum(weights[s] for s in have)
    return out


def timeline(v, age, mode):
    """Formula 2: V' = V * (1 + h)."""
    h = 0.0
    if age is not None:
        h = TIMELINE_H if age >= 27 else -TIMELINE_H / 2 if age <= 23 else 0.0
    return v * (1 + (h if mode == "contend" else -h))


def package(vals, r=PACKAGE_R):
    """Formula 3: best asset at full value, each next one discounted by r."""
    return sum(v * r ** k for k, v in enumerate(sorted(vals, reverse=True)))


def lineup(sids, slots, V, pos):
    """Best starting lineup by value, using the main script's slot filler (flex gets the best leftover)."""
    cands = [{"sid": s, "pos": pos.get(s), "proj": V.get(s, 0.0)} for s in sids if pos.get(s) in POSITIONS]
    chosen, used = F.build_lineup([s for s in slots if s in F.ELIGIBLE and s not in ("K", "DEF")], cands)
    return used


# --------------------------------------------------------------------------
# Task 5: the league
# --------------------------------------------------------------------------
def find_league(username, league_id):
    user = F.find_user(username)
    if league_id:
        return user, F.sleeper(f"/league/{league_id}")
    season = F.sleeper("/state/nfl")["season"]
    dyn = [lg for lg in F.user_leagues(user, season) if (lg.get("settings") or {}).get("type") == 2]
    if not dyn:
        sys.exit(f"{username} has no dynasty league on Sleeper for {season}. Pass --league ID to pick one.")
    if len(dyn) > 1:
        sys.exit("Several dynasty leagues found; pass --league with one of:\n" +
                 "\n".join(f"  {lg['league_id']}  {lg['name']}" for lg in dyn))
    return user, dyn[0]


def load_teams(lg, user_id):
    lid = lg["league_id"]
    users = {u["user_id"]: (u.get("metadata") or {}).get("team_name") or u.get("display_name") or "Team"
             for u in F.sleeper(f"/league/{lid}/users") or []}
    teams = {}
    for r in F.sleeper(f"/league/{lid}/rosters"):
        teams[r["roster_id"]] = {
            "name": users.get(r.get("owner_id"), f"Team {r['roster_id']}"),
            "mine": r.get("owner_id") == user_id or user_id in (r.get("co_owners") or []),
            "players": list(r.get("players") or []), "picks": []}
    # Each team holds its own picks for the next drafts unless traded; traded_picks says who holds them now.
    season = int(lg["season"])
    done = any(d.get("season") == lg["season"] and d.get("status") == "complete"
               for d in F.sleeper(f"/league/{lid}/drafts") or [])
    years = [str(y) for y in range(season + done, season + done + PICK_YEARS)]
    rounds = (lg.get("settings") or {}).get("draft_rounds") or 4
    owner = {(y, rd, rid): rid for y in years for rd in range(1, rounds + 1) for rid in teams}
    for t in F.sleeper(f"/league/{lid}/traded_picks") or []:
        k = (str(t["season"]), t["round"], t["roster_id"])
        if k in owner and t.get("owner_id") in teams:
            owner[k] = t["owner_id"]
    for (y, rd, _), holder in sorted(owner.items()):
        teams[holder]["picks"].append(f"pick:{y}:{rd}:")
    return list(teams.values())


# --------------------------------------------------------------------------
# Task 6: formula 5, league strength by slot
# --------------------------------------------------------------------------
def zscores(xs):
    mu, sd = statistics.mean(xs), statistics.pstdev(xs)
    return [(x - mu) / sd if sd else 0.0 for x in xs]


def ranks(xs):
    return [1 + sum(y > x for y in xs) for x in xs]  # ties share the better rank


def slot_tables(teams, V, pos, slots):
    n = len(SLOT_WEIGHTS)
    tables = {}
    for P in POSITIONS:
        grid = [(sorted((V.get(s, 0.0) for s in t["players"] if pos.get(s) == P), reverse=True) + [0.0] * n)[:n]
                for t in teams]
        cols = list(zip(*grid))
        group = [sum(w * x for w, x in zip(SLOT_WEIGHTS, row)) for row in grid]
        tables[P] = {"x": grid, "rank": list(zip(*[ranks(c) for c in cols])), "z": list(zip(*[zscores(c) for c in cols])),
                     "group": group, "group_rank": ranks(group), "group_z": zscores(group)}
    overall = []
    for t in teams:
        start = lineup(t["players"], slots, V, pos)
        s_val = sum(V.get(s, 0.0) for s in start)
        b_val = sum(V.get(s, 0.0) for s in t["players"] if s not in start)
        p_val = sum(V.get(k, 0.0) for k in t["picks"])
        overall.append({"lineup": s_val, "bench": b_val, "picks": p_val, "total": s_val + BENCH_WEIGHT * b_val + p_val})
    tot = [o["total"] for o in overall]
    for o, r, z in zip(overall, ranks(tot), zscores(tot)):
        o.update(rank=r, z=z)
    return tables, overall


# --------------------------------------------------------------------------
# Trade scoring (formula 4)
# --------------------------------------------------------------------------
def resolve(names, index, V, rostered):
    """Turn typed names into asset ids. Exits with suggestions when a name is not found."""
    out = []
    for name in names:
        key = pick_key(name)
        if key:
            generic = key if key in V else re.sub(r":[a-z]*$", ":", key)
            if generic not in V:
                sys.exit(f"No value for the pick '{name}'. Known picks: " +
                         ", ".join(sorted({pick_name(k) for k in V if k.startswith('pick:')})))
            out.append(generic)
            continue
        hits = index.get(F.norm_name(name), [])
        if not hits:
            import difflib
            near = difflib.get_close_matches(F.norm_name(name), list(index), n=3)
            sys.exit(f"Could not find '{name}' in the value sources." +
                     (f" Did you mean: {', '.join(index[n][0][1] for n in near)}?" if near else ""))
        out.append(max(hits, key=lambda h: (h[0] in rostered, V.get(h[0], 0)))[0])  # same name: league roster first
    return out


def score_trade(give, get, V, ages, mode, me, slots, pos):
    vt = {a: timeline(V.get(a, 0.0), ages.get(a), mode) for a in give + get}
    p_get, p_give = package([vt[a] for a in get]), package([vt[a] for a in give])
    before = sum(V.get(s, 0.0) for s in lineup(me["players"], slots, V, pos))
    after_roster = [s for s in me["players"] if s not in give] + [a for a in get if not a.startswith("pick:")]
    after = sum(V.get(s, 0.0) for s in lineup(after_roster, slots, V, pos))
    lam = LAMBDA[mode]
    score = p_get - p_give + lam * (after - before)
    band = EVEN_SHARE * max(p_get, p_give)
    verdict = "Roughly even" if abs(score) <= band else "You win this trade" if score > 0 else "You lose this trade"
    return {"vt": vt, "p_get": p_get, "p_give": p_give, "before": before, "after": after, "lam": lam,
            "score": score, "band": band, "verdict": verdict, "not_mine": [a for a in give if a not in me["players"]
                                                                            and not a.startswith("pick:")]}


# --------------------------------------------------------------------------
# Console output
# --------------------------------------------------------------------------
def print_trade(T, give, get, raw, V, ages, label):
    def side(title, ids, pkg):
        F.log(f"\n{title}")
        F.log(f"  {'Asset':<26}{'Age':>5}" + "".join(f"{s[:8]:>10}" for s in raw) + f"{'Value':>8}{'Adj.':>8}")
        for a in sorted(ids, key=lambda a: -T["vt"][a]):
            src = "".join(f"{raw[s][a]:>10.0f}" if a in raw[s] else f"{'-':>10}" for s in raw)
            age = f"{ages[a]:.1f}" if a in ages else "-"
            F.log(f"  {label(a)[:25]:<26}{age:>5}{src}{V.get(a, 0):>8.1f}{T['vt'][a]:>8.1f}")
        F.log(f"  Package (each extra asset x{PACKAGE_R}): {pkg:.1f}")
    side("You give", give, T["p_give"])
    side("You get", get, T["p_get"])
    d = T["after"] - T["before"]
    F.log(f"\nStarting lineup value {T['before']:.1f} -> {T['after']:.1f} ({d:+.1f}), x lambda {T['lam']} = "
          f"{T['lam'] * d:+.1f}")
    F.log(f"Score {T['p_get']:.1f} - {T['p_give']:.1f} {T['lam'] * d:+.1f} = {T['score']:+.1f}   "
          f"(even within +/-{T['band']:.1f})")
    F.log(f">>> {T['verdict']}")
    if T["not_mine"]:
        F.log("Note: not on your roster, so it does not change your lineup: " + ", ".join(map(label, T["not_mine"])))


def print_tables(teams, tables, overall):
    w = max(len(t["name"]) for t in teams) + 2
    for P, tb in tables.items():
        F.log(f"\n{P} strength (value #rank z-score; group = " +
              " + ".join(f"{x:g} {P}{i + 1}" for i, x in enumerate(SLOT_WEIGHTS)) + ")")
        F.log(f"  {'Team':<{w}}" + "".join(f"{P + str(i + 1):>18}" for i in range(len(SLOT_WEIGHTS))) + f"{'Group':>14}")
        for i in sorted(range(len(teams)), key=lambda i: tb["group_rank"][i]):
            cells = "".join(f"{x:>7.1f} #{r:<2} {z:+5.1f}" for x, r, z in zip(tb["x"][i], tb["rank"][i], tb["z"][i]))
            F.log(f"  {teams[i]['name'][:w - 1]:<{w}}{cells}{tb['group'][i]:>9.1f} #{tb['group_rank'][i]:<2}")
    F.log(f"\nOverall (starters + {BENCH_WEIGHT:g} x bench + picks)")
    F.log(f"  {'Team':<{w}}{'Roster':>7}{'Starters':>10}{'Bench':>8}{'Picks':>8}{'Total':>8}{'Rank':>6}{'z':>7}")
    for i in sorted(range(len(teams)), key=lambda i: overall[i]["rank"]):
        o, t = overall[i], teams[i]
        F.log(f"  {t['name'][:w - 1]:<{w}}{len(t['players']):>7}{o['lineup']:>10.1f}{o['bench']:>8.1f}"
              f"{o['picks']:>8.1f}{o['total']:>8.1f}{o['rank']:>6}{o['z']:>+7.2f}")


# --------------------------------------------------------------------------
# HTML output, in the lineups.html style (same CSS, masthead and table classes)
# --------------------------------------------------------------------------
def z_cell(z):
    cls = "up" if z >= 0.5 else "dn" if z <= -0.5 else ""
    return f'<span class="fx {cls}">{z:+.1f}</span>'


def trade_section(T, give, get, raw, V, ages, label):
    def side(title, ids, pkg):
        rows = ""
        for a in sorted(ids, key=lambda a: -T["vt"][a]):
            src = "".join(f'<td class="num">{raw[s][a]:.0f}</td>' if a in raw[s] else '<td class="num">-</td>' for s in raw)
            rows += (f'<tr><th scope="row">{esc(label(a))}</th><td>{ages[a]:.1f}</td>' if a in ages else
                     f'<tr><th scope="row">{esc(label(a))}</th><td>-</td>')
            rows += f'{src}<td class="num">{V.get(a, 0):.1f}</td><td class="num">{T["vt"][a]:.1f}</td></tr>'
        head = "".join(f'<th class="num">{esc(s)}</th>' for s in raw)
        return (f'<h4 class="sub-title">{title}</h4><div class="ahead-wrap"><table class="ahead"><thead><tr>'
                f'<th>Asset</th><th>Age</th>{head}<th class="num">Value</th><th class="num">Adj.</th></tr></thead>'
                f'<tbody>{rows}<tr class="sum"><th scope="row">Package</th><td></td>{"<td></td>" * len(raw)}<td></td>'
                f'<td class="num">{pkg:.1f}</td></tr></tbody></table></div>')
    d = T["after"] - T["before"]
    note = (f'<p class="note">Not on your roster, so it does not change your lineup: '
            f'{esc(", ".join(map(label, T["not_mine"])))}.</p>' if T["not_mine"] else "")
    return ('<h3 class="section-title">Trade check</h3>'
            f'<div class="lede"><p><span class="total">{esc(T["verdict"])}</span></p>'
            f'<p>Score <b>{T["score"]:+.1f}</b> = get {T["p_get"]:.1f} minus give {T["p_give"]:.1f}, plus '
            f'{T["lam"]} x lineup change {d:+.1f}. Anything within {T["band"]:.1f} is roughly even.</p>'
            f'<p>Your starting lineup goes from {T["before"]:.1f} to {T["after"]:.1f}.</p></div>'
            + side("You give", give, T["p_give"]) + side("You get", get, T["p_get"]) + note +
            f'<p class="legend">Value is the 0-100 blend; Adj. adds the timeline adjustment for your mode. '
            f'Each extra asset on a side counts x{PACKAGE_R} of the one before it, so three mid players do not '
            f'equal one star.</p>')


def tables_section(teams, tables, overall):
    out = '<h3 class="section-title">League strength by slot</h3>'
    out += ('<p class="legend">Each cell is the value of that team\'s best, second and third player at the '
            'position, with its rank in the league and how far it sits from the league average (z-score). '
            f'Group = {" + ".join(f"{x:g} x{i + 1}" for i, x in enumerate(SLOT_WEIGHTS))}.</p>')
    for P, tb in tables.items():
        heads = "".join(f'<th>{P}{i + 1}</th>' for i in range(len(SLOT_WEIGHTS)))
        rows = ""
        for i in sorted(range(len(teams)), key=lambda i: tb["group_rank"][i]):
            t = teams[i]
            cells = "".join(f'<td><b>{x:.1f}</b><span class="g">#{r} {z_cell(z)}</span></td>'
                            for x, r, z in zip(tb["x"][i], tb["rank"][i], tb["z"][i]))
            mine = ' class="played"' if t["mine"] else ""
            rows += (f'<tr><th scope="row"{mine}>{esc(t["name"])}</th>{cells}'
                     f'<td><b>{tb["group"][i]:.1f}</b><span class="g">#{tb["group_rank"][i]} '
                     f'{z_cell(tb["group_z"][i])}</span></td></tr>')
        out += (f'<h4 class="sub-title">{P}</h4><div class="ahead-wrap"><table class="ahead"><thead><tr>'
                f'<th>Team</th>{heads}<th>Group</th></tr></thead><tbody>{rows}</tbody></table></div>')
    rows = ""
    for i in sorted(range(len(teams)), key=lambda i: overall[i]["rank"]):
        o, t = overall[i], teams[i]
        mine = ' class="played"' if t["mine"] else ""
        rows += (f'<tr><th scope="row"{mine}>{esc(t["name"])}</th><td class="num">{len(t["players"])}</td>'
                 f'<td class="num">{o["lineup"]:.1f}</td><td class="num">{o["bench"]:.1f}</td>'
                 f'<td class="num">{o["picks"]:.1f}</td><td class="num">{o["total"]:.1f}</td>'
                 f'<td>#{o["rank"]} {z_cell(o["z"])}</td></tr>')
    out += ('<h4 class="sub-title">Overall</h4>'
            f'<p class="legend">Total = starters + {BENCH_WEIGHT:g} x bench + picks at face value. Roster is the '
            'number of players, to compare with the Sleeper app.</p><div class="ahead-wrap"><table class="ahead">'
            '<thead><tr><th>Team</th><th class="num">Roster</th><th class="num">Starters</th><th class="num">Bench</th>'
            '<th class="num">Picks</th><th class="num">Total</th><th>Rank</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>')
    return out


def render_page(lg, fmt, mode, trade_html, tables_html, sources_note):
    now = datetime.now()
    method = ('<details class="method"><summary>How the values work</summary>'
              f'<p>{esc(sources_note)}</p>'
              '<p>Each source is rescaled so its top asset is 100, then averaged over the sources that list the '
              'player, with weights set in <code>SOURCE_WEIGHTS</code> at the top of <code>dynasty.py</code>. '
              'Players are matched across sources by Sleeper ID, never by name. Picks use the DynastyProcess and '
              'FantasyCalc pick values; a team\'s own pick counts as that year\'s generic pick.</p>'
              f'<p>In a trade, contenders get +{TIMELINE_H:.0%} on players 27 and older and '
              f'-{TIMELINE_H / 2:.0%} on players 23 and younger; rebuilders get the opposite. The lineup change '
              f'counts {LAMBDA["contend"]} for contenders and {LAMBDA["rebuild"]} for rebuilders. These defaults '
              'are guesses to tune against trades already made in the league.</p>'
              '<p>Values are estimates from public sources, not advice.</p></details>')
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>The Gridiron Gazette, dynasty desk</title>'
        '<link rel="preconnect" href="https://fonts.googleapis.com">'
        '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
        '<link href="https://fonts.googleapis.com/css2?family=Playfair+Display:ital,wght@0,700;0,800;0,900;1,700'
        '&family=Source+Serif+4:ital,wght@0,400;0,600;0,700;1,400&family=UnifrakturCook:wght@700&display=swap" '
        'rel="stylesheet">'
        f'<style>{F.CSS}</style></head><body><div class="wrap">'
        '<header class="masthead"><h1>The Gridiron Gazette</h1>'
        f'<div class="dateline"><span>Dynasty desk</span><span>{esc(f"{now:%A, %B} {now.day}, {now.year}")}</span>'
        f'<span>{esc("Updated " + now.strftime("%I:%M %p").lstrip("0"))}</span></div></header>'
        '<p class="lede-note">Blended dynasty values, trade scoring and league strength by slot, built from your '
        'Sleeper league and open value sources.</p>'
        f'<section class="panel"><h2>{esc(lg["name"])}</h2>'
        f'<p class="deck">{esc(fmt)}. Mode: {esc(mode)}. Your team is shaded in the tables.</p>'
        f'{trade_html}{tables_html}</section>{method}</div></body></html>')


# --------------------------------------------------------------------------
# Checks (task acceptance)
# --------------------------------------------------------------------------
def self_test():
    """Hand-calculated numbers for the formulas, so a change that breaks them fails loudly."""
    b = blend({"A": {"x": 50, "y": 100}, "B": {"x": 10, "z": 20}}, {"A": 1, "B": 1})
    assert b == {"x": 50.0, "y": 100.0, "z": 100.0}, b          # x: (50 + 50) / 2
    b = blend({"A": {"x": 50, "y": 100}, "B": {"x": 10, "z": 20}}, {"A": 3, "B": 1})
    assert abs(b["x"] - 50.0) < 1e-9, b                          # both sources agree at 50
    assert abs(package([50, 100, 50]) - (100 + 40 + 32)) < 1e-9  # 100 + 0.8*50 + 0.64*50
    assert abs(timeline(50, 28, "contend") - 55) < 1e-9 and abs(timeline(50, 22, "contend") - 47.5) < 1e-9
    assert abs(timeline(50, 28, "rebuild") - 45) < 1e-9 and timeline(50, 25, "contend") == 50
    assert ranks([5, 9, 5, 1]) == [2, 1, 2, 4]
    assert pick_key("2027 Early 1st") == pick_key("2027 1st (Early)") == "pick:2027:1:early"
    assert pick_key("2028 round 2") == pick_key("2028 2nd") == "pick:2028:2:" and pick_key("Josh Allen") is None
    F.log("Self test passed: blend, package, timeline, ranks and pick names match hand calculations.")


def print_checks(dp_stats, raw, V):
    F.log(f"\nDynastyProcess: {dp_stats['file_rows']} rows in the file, {dp_stats['players']} matched to a Sleeper "
          f"ID, {len(dp_stats['unmatched'])} without one, {len(dp_stats['dups'])} duplicate IDs "
          f"(scraped {dp_stats['scraped']}).")
    if dp_stats["unmatched"]:
        F.log("  without a Sleeper ID: " + ", ".join(dp_stats["unmatched"][:15]))
    top = sorted((a for a in V if not a.startswith("pick:")), key=lambda a: -V[a])[:200]
    for s, vals in raw.items():
        F.log(f"  {s}: {len(vals)} assets, lists {sum(a in vals for a in top)} of the top {len(top)} blended players")
    both = sum(all(a in v for v in raw.values()) for a in top)
    F.log(f"  Listed by every source: {both} of {len(top)} ({both / max(len(top), 1):.0%}; the brief asks for 95%).")


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Dynasty trade and league strength tool")
    ap.add_argument("--give", nargs="*", default=[], help="players or picks you give")
    ap.add_argument("--get", nargs="*", default=[], help="players or picks you get")
    ap.add_argument("--mode", choices=sorted(LAMBDA), default="contend")
    ap.add_argument("--user", default=F.SLEEPER_USERNAME)
    ap.add_argument("--league", help="Sleeper league ID (default: your only dynasty league)")
    ap.add_argument("--check", action="store_true", help="run the self test and print data checks")
    args = ap.parse_args()
    if bool(args.give) != bool(args.get):
        ap.error("a trade needs both --give and --get")
    if args.check:
        self_test()

    F.ensure_network()
    user, lg = find_league(args.user, args.league)
    slots = lg.get("roster_positions") or []
    sf = "SUPER_FLEX" in slots or slots.count("QB") > 1
    ppr = float((lg.get("scoring_settings") or {}).get("rec", 0))
    fmt = f"{'Superflex' if sf else '1QB'}, {lg['total_rosters']} teams, {ppr:g} PPR"
    F.log(f"{lg['name']}: {fmt}")

    dp, dp_ages, dp_stats = load_dynastyprocess(sf)
    fc, fc_ages, fc_note = load_fantasycalc(sf, lg["total_rosters"], ppr)
    raw = {"DynastyProcess": dp, "FantasyCalc": fc}
    raw = {s: v for s, v in raw.items() if v}
    if fc_note:
        F.log(fc_note)
    V = blend(raw, SOURCE_WEIGHTS)
    ages = {**fc_ages, **dp_ages}
    db = F.load_sleeper_players()
    pos = {sid: m.get("position") for sid, m in db.items()}
    label = lambda a: pick_name(a) if a.startswith("pick:") else F.meta_name(db.get(a, {}), a)
    if args.check:
        print_checks(dp_stats, raw, V)

    teams = load_teams(lg, user["user_id"])
    me = next((t for t in teams if t["mine"]), None)
    if me is None:
        sys.exit(f"{args.user} has no team in {lg['name']}.")
    tables, overall = slot_tables(teams, V, pos, slots)

    trade_html = ""
    if args.give:
        rostered = {s for t in teams for s in t["players"]}
        index = {}
        for sid in set(V) | rostered:
            if not sid.startswith("pick:") and sid in db:
                index.setdefault(F.norm_name(label(sid)), []).append((sid, label(sid)))
        give, get = resolve(args.give, index, V, rostered), resolve(args.get, index, V, rostered)
        T = score_trade(give, get, V, ages, args.mode, me, slots, pos)
        print_trade(T, give, get, raw, V, ages, label)
        trade_html = trade_section(T, give, get, raw, V, ages, label)
    print_tables(teams, tables, overall)

    note = ("Sources: " + ", ".join(f"{s} ({len(v)} assets)" for s, v in raw.items()) +
            f". DynastyProcess values scraped {dp_stats['scraped']}." + (f" {fc_note}" if fc_note else ""))
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), OUTPUT_FILE)
    with open(out, "w", encoding="utf-8") as f:
        f.write(render_page(lg, fmt, args.mode, trade_html, tables_section(teams, tables, overall), note))
    F.log(f"\nWrote {out}")
    if F.OPEN_WHEN_DONE:
        webbrowser.open("file:///" + out.replace("\\", "/"))


if __name__ == "__main__":
    main()
