"""Guard / wing / big projection structure vs outcomes, the market and the model (diagnostic).

Owner requests, 8 December 2026: does a team's guard/wing/big (G/W/B) distribution of Sleeper
projected points relate to the market total or spread, to median margins, totals and win rates,
and does any group need its own scaling? Research only: nothing here writes a ledger record or
changes a forecast, selection, grade or the public record. 2026-27 only (the 2025-26 archive has
no O/U lines; owner instruction to test this season only).

Games: the pooled v1.33 season record (season replay plus live first-stage forecasts), minutes
capped as in v1.32, scored walk-forward by `season.replay_rows`. Player rows: the native
forecast's raw players where the ledger holds them, otherwise nba-matchups' archived first
snapshot (`--players`, extract of `data/nba_sleeper.csv`). Projected points carry the team's
v1.32 minutes-cap factor.

Grouping (Sleeper `fantasy_positions`, `--positions`): guard = only PG/SG eligible; wing = SF
eligible and not C; big = C eligible, or PF without SF. Actual player points come from the ESPN
box-score extract (`--box`), matched within a team-game on a normalized name; a projected player
absent from the box score scored 0. Games missing from the box-score extract are left out.

Lines: DraftKings at the frozen snapshot (`markets` of each replay row) and the DraftKings close
(`--close`, extract of nba-matchups' `data/nba_ledger.csv`). All intervals are 95% bootstraps
over slates (Eastern tip dates).

Sections of the output:
1. scaling: actual/projected points and minutes by group, and a walk-forward test of group
   scale factors applied to the model (mix only, and absolute), fitted on earlier slates only.
2. totals: combined G/W/B shares and home/away share gaps vs actual - line, model - line and
   actual - model; big-share permutation test and walk-forward O/U picks.
3. spread: home - away share differences vs the home cover margin, model - line and
   actual - model; permutation tests.
4. profiles: each team-game's profile (group furthest above league share) and share terciles vs
   win rate, model win chance, median margin and median total.

    python research/gwb_structure_study.py --root . \\
        --box research/inputs/espn_box_2026-27_2026-12-08.csv \\
        --players research/inputs/sleeper_first_players_2026-27_2026-12-08.csv \\
        --positions research/inputs/sleeper_positions_2026-12-08.json \\
        --close research/inputs/draftkings_close_lines_2026-27_2026-12-08.csv
"""

from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
from scipy.special import ndtr
from scipy.stats import kruskal

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "research"))

from player_projection_error import norm  # noqa: E402

from sleeper_nba import matchup  # noqa: E402
from sleeper_nba import season as S  # noqa: E402
from sleeper_nba.common import dt, load_config, team  # noqa: E402
from sleeper_nba.storage import Ledger  # noqa: E402

G3 = ("guard", "wing", "big")
OUT = "research/output/gwb_structure_study_2026-27.json"


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def group(pos, pid):
    v = pos.get(str(pid)) or {}
    fp = set(v.get("fantasy_positions") or []) or ({v["position"]} if v.get("position") else set())
    if not fp & {"PG", "SG", "SF", "PF", "C"}:
        return "other"
    if "C" in fp:
        return "big"
    if "SF" in fp:
        return "wing"
    if "PF" in fp:
        return "big"
    return "guard"


def season_observations(records, root, config):
    """Pooled season record: replayed earlier games plus live first-stage forecasts, capped."""
    yr = max(matchup.season_of(r["game"]) for r in records if r["kind"] in ("forecast", "schedule"))
    obs, _ = S._replay(records, root, config, yr)
    live = S.live_rows(records, config, yr)
    live_by = {r["game_id"]: r for r in live}
    obs = [o for o in obs if o["game_id"] not in live_by]
    revs = S._result_revisions(records)
    for f in records:
        if not (f["kind"] == "forecast" and f["stage"] == "first" and f.get("provenance") == "native"):
            continue
        if S._method(f) != config["methodology"] or f["game"]["game_id"] not in live_by:
            continue
        lr = live_by[f["game"]["game_id"]]
        o = {
            "game_id": lr["game_id"],
            "home": lr["home"],
            "away": lr["away"],
            "tip_utc": lr["tip_utc"],
            "snapshot_utc": f["captured_at"],
            "projected_home_score": f["raw"]["home_score"],
            "projected_away_score": f["raw"]["away_score"],
            "actual_home_score": lr["actual_home_score"],
            "actual_away_score": lr["actual_away_score"],
            "available_at": lr["available_at"],
            "revisions": [
                (r["verified_at"], r["home_score"], r["away_score"]) for r in revs.get(f["instance_id"], [])
            ],
            "segment": "live",
            "snapshot_stage": "first",
            "provenance": "native",
            "markets": {k: lr[k] for k in ("ml", "spread", "total_line")},
        }
        m = f["raw"].get("team_minutes", {})
        obs.append(matchup.capped(o, m.get(o["home"]), m.get(o["away"]), config["matchup"]))
    obs.sort(key=lambda o: (dt(o["snapshot_utc"]), o["game_id"]))
    return obs


def player_lists(records, obs, box_path, players_path, pos):
    natives = {
        (f["game"]["game_id"], f["stage"], dt(f["captured_at"])): f
        for f in records
        if f["kind"] == "forecast" and f.get("provenance") == "native" and "players" in f.get("raw", {})
    }
    legacy = collections.defaultdict(list)
    for r in csv.DictReader(open(players_path)):
        legacy[(r["game_id"], dt(r["snapshot_utc"]))].append(r)
    box = collections.defaultdict(dict)
    for r in csv.DictReader(open(box_path)):
        try:
            t = team(r["team"])
        except ValueError:
            continue
        box[(r["game_id"], t)][norm(r["name"])] = (float(r["minutes"]), float(r["points"]))
    out, missing, no_box = {}, 0, 0
    for o in obs:
        key = (o["game_id"], o.get("snapshot_stage", "first"), dt(o["snapshot_utc"]))
        if key in natives:
            rows = [
                (p["player_id"], p["name"], team(p["team"]), float(p["minutes"]), float(p["points"] or 0))
                for p in natives[key]["raw"]["players"]
                if p.get("minutes")
            ]
        else:
            rows = [
                (r["sleeper_id"], r["name"], team(r["team"]), float(r["minutes"]), float(r["pts"] or 0))
                for r in legacy.get((o["game_id"], dt(o["snapshot_utc"])), [])
            ]
        if not rows:
            missing += 1
            continue
        if (o["game_id"], o["home"]) not in box or (o["game_id"], o["away"]) not in box:
            no_box += 1
            continue
        for side in ("home", "away"):
            b = box.get((o["game_id"], o[side]), {})
            sc = o.get(f"{side}_minutes_scale", 1)
            out[(o["game_id"], side)] = [
                dict(
                    g=group(pos, i),
                    pm=m,
                    pp=p * sc,
                    am=b.get(norm(n), (0, 0))[0],
                    ap=b.get(norm(n), (0, 0))[1],
                )
                for i, n, t, m, p in rows
                if t == o[side]
            ]
    return out, missing, no_box


class Boot:
    def __init__(self, slates, n=1000, seed=0):
        self.rng = np.random.default_rng(seed)
        keys = sorted(set(slates))
        idx = [np.flatnonzero(np.asarray(slates) == s) for s in keys]
        self.samples = [
            np.concatenate([idx[j] for j in self.rng.integers(0, len(idx), len(idx))]) for _ in range(n)
        ]

    def ci(self, stat):
        v = [stat(i) for i in self.samples]
        return [round(float(np.quantile(v, 0.025)), 3), round(float(np.quantile(v, 0.975)), 3)]


def slope_sd(x, y, boot):
    """OLS effect of a 1-SD change in x on y, with a slate-bootstrap interval."""
    z = (x - x.mean()) / x.std()
    X = np.c_[np.ones(len(z)), z]

    def b(i):
        return np.linalg.lstsq(X[i], y[i], rcond=None)[0][1]

    est = b(np.arange(len(z)))
    lo, hi = boot.ci(b)
    return {"per_sd": round(float(est), 3), "ci95": [lo, hi], "excludes_zero": bool(lo > 0 or hi < 0)}


def perm_p(x, y, rng, n=5000):
    r0 = abs(np.corrcoef(x, y)[0, 1])
    return round(float(np.mean([abs(np.corrcoef(rng.permutation(x), y)[0, 1]) >= r0 for _ in range(n)])), 4)


def games_table(rows, P, close):
    out = []
    for r in rows:
        g = r["game_id"]
        if (g, "home") not in P or (g, "away") not in P:
            continue
        rec = dict(
            gid=g,
            slate=r["slate_date"],
            margin=r["margin"],
            total=r["total"],
            wp=r["wp_home"],
            a=r["wp_a"],
            act_margin=r["actual_margin"],
            act_total=r["actual_total"],
            snap_total=np.nan if r.get("total_line") is None else r["total_line"],
            snap_spread=np.nan if r.get("spread") is None else r["spread"],
            close_total=close.get(str(g), {}).get("total", np.nan),
            close_spread=close.get(str(g), {}).get("spread", np.nan),
        )
        grp = {}
        for s in ("home", "away"):
            L = P[(g, s)]
            T = sum(x["pp"] for x in L)
            for k in G3:
                grp[(s, k)] = sum(x["pp"] for x in L if x["g"] == k)
                rec[f"{s}_{k}"] = grp[(s, k)] / T
            rec[f"{s}_proj"] = T
        for k in G3:
            rec[f"comb_{k}"] = (grp[("home", k)] + grp[("away", k)]) / (rec["home_proj"] + rec["away_proj"])
            rec[f"diff_{k}"] = rec[f"home_{k}"] - rec[f"away_{k}"]
            rec[f"gap_{k}"] = abs(rec[f"diff_{k}"])
        out.append(rec)
    return {k: np.array([r[k] for r in out]) for k in out[0]}


def scaling(rows, P, boot_seed=5):
    by_game = {r["game_id"]: r for r in rows}
    tg = []
    for (gid, side), L in P.items():
        if gid not in by_game:
            continue
        rec = dict(gid=gid, side=side, slate=by_game[gid]["slate_date"])
        for k in G3:
            for f, c in (("pp", "p"), ("ap", "a"), ("pm", "pm"), ("am", "am")):
                rec[f"{c}_{k}"] = sum(x[f] for x in L if x["g"] == k)
        tg.append(rec)
    col = {k: np.array([r[k] for r in tg]) for k in tg[0]}
    boot = Boot(col["slate"], seed=boot_seed)
    P_all = sum(col[f"p_{k}"] for k in G3)
    A_all = sum(col[f"a_{k}"] for k in G3)
    team_ratio = A_all.sum() / P_all.sum()
    groups = {}
    for k in G3:
        p, a, pm, am = col[f"p_{k}"], col[f"a_{k}"], col[f"pm_{k}"], col[f"am_{k}"]
        groups[k] = {
            "projected_mean": round(float(p.mean()), 2),
            "actual_mean": round(float(a.mean()), 2),
            "points_ratio": round(float(a.sum() / p.sum()), 4),
            "points_ratio_ci95": boot.ci(lambda i, p=p, a=a: a[i].sum() / p[i].sum()),
            "ratio_relative_to_team": round(float(a.sum() / p.sum() / team_ratio), 4),
            "minutes_ratio": round(float(am.sum() / pm.sum()), 4),
            "points_per_minute_projected": round(float(p.sum() / pm.sum()), 4),
            "points_per_minute_actual": round(float(a.sum() / am.sum()), 4),
            "slope_actual_on_projected": round(float(np.polyfit(p, a, 1)[0]), 3),
        }
    # walk-forward: factors from earlier slates, applied additively to the model's team scores
    slates = sorted(set(col["slate"]))
    idx = {(g, s): i for i, (g, s) in enumerate(zip(col["gid"], col["side"], strict=True))}
    variants = {}
    for mode in ("mix_only", "absolute"):
        for shrink in (0, 50, 200):
            m0, m1, t0, t1, am_, at_, a_, sl_ = [], [], [], [], [], [], [], []
            for s in slates:
                tr = col["slate"] < s
                if tr.sum() < 120:
                    continue
                base = A_all[tr].sum() / P_all[tr].sum()
                k_ = {}
                for k in G3:
                    ratio = col[f"a_{k}"][tr].sum() / col[f"p_{k}"][tr].sum()
                    if mode == "mix_only":
                        ratio /= base
                    n = int(tr.sum())
                    k_[k] = (n * ratio + shrink) / (n + shrink)
                for gid in sorted(set(col["gid"][col["slate"] == s])):
                    r = by_game[gid]
                    adj = {
                        side: sum((k_[k] - 1) * col[f"p_{k}"][idx[(gid, side)]] for k in G3)
                        for side in ("home", "away")
                        if (gid, side) in idx
                    }
                    if len(adj) < 2:
                        continue
                    m0.append(r["margin"])
                    m1.append(r["margin"] + adj["home"] - adj["away"])
                    t0.append(r["total"])
                    t1.append(r["total"] + adj["home"] + adj["away"])
                    am_.append(r["actual_margin"])
                    at_.append(r["actual_total"])
                    a_.append(r["wp_a"])
                    sl_.append(s)
            m0, m1, t0, t1, am_, at_, a_ = map(np.array, (m0, m1, t0, t1, am_, at_, a_))
            y = (am_ > 0).astype(float)

            def ll(p, y=y):
                p = np.clip(p, 1e-9, 1 - 1e-9)
                return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))

            b = Boot(sl_, seed=7)
            dm = np.abs(am_ - m1) - np.abs(am_ - m0)
            dtt = np.abs(at_ - t1) - np.abs(at_ - t0)
            variants[f"{mode}_shrink_{shrink}"] = {
                "games": len(m0),
                "margin_mae": [
                    round(float(np.abs(am_ - m0).mean()), 3),
                    round(float(np.abs(am_ - m1).mean()), 3),
                ],
                "margin_mae_change_ci95": b.ci(lambda i, dm=dm: dm[i].mean()),
                "total_mae": [
                    round(float(np.abs(at_ - t0).mean()), 3),
                    round(float(np.abs(at_ - t1).mean()), 3),
                ],
                "total_mae_change_ci95": b.ci(lambda i, dtt=dtt: dtt[i].mean()),
                "log_loss": [round(ll(ndtr(m0 / a_)), 4), round(ll(ndtr(m1 / a_)), 4)],
            }
    return {
        "team_games": len(tg),
        "team_points_ratio": round(float(team_ratio), 4),
        "groups": groups,
        "walk_forward": variants,
    }


def totals(d, rng):
    out = {}
    for basis in ("snap", "close"):
        ok = ~np.isnan(d[f"{basis}_total"])
        x = {k: v[ok] for k, v in d.items()}
        line = x[f"{basis}_total"]
        act_line, model_line, act_model = (
            x["act_total"] - line,
            x["total"] - line,
            x["act_total"] - x["total"],
        )
        boot = Boot(x["slate"], seed=11)
        push = act_line == 0
        res = {
            "games": int(ok.sum()),
            "actual_minus_line": round(float(act_line.mean()), 3),
            "over_rate": round(float(np.mean(act_line[~push] > 0)), 4),
            "model_minus_line": round(float(model_line.mean()), 3),
            "model_pick_hit": round(
                float(np.mean(np.sign(model_line[~push]) == np.sign(act_line[~push]))), 4
            ),
            "mae_line": round(float(np.abs(act_line).mean()), 3),
            "mae_model": round(float(np.abs(act_model).mean()), 3),
            "effects": {},
        }
        for f in [f"comb_{k}" for k in G3] + [f"gap_{k}" for k in G3]:
            res["effects"][f] = {
                "actual_minus_line": slope_sd(x[f], act_line, boot),
                "model_minus_line": slope_sd(x[f], model_line, boot),
                "actual_minus_model": slope_sd(x[f], act_model, boot),
            }
        res["big_share_permutation_p"] = perm_p(x["comb_big"], act_line, rng)
        # walk-forward: actual - line ~ combined big share, fitted on earlier slates (min 60 games)
        pr, yt, base = [], [], []
        for s in sorted(set(x["slate"])):
            tr, te = x["slate"] < s, x["slate"] == s
            if tr.sum() < 60:
                continue
            c = np.polyfit(x["comb_big"][tr], act_line[tr], 1)
            pr += list(np.polyval(c, x["comb_big"][te]))
            yt += list(act_line[te])
            base += [act_line[tr].mean()] * int(te.sum())
        pr, yt, base = map(np.array, (pr, yt, base))
        m = yt != 0
        res["walk_forward_big_share"] = {
            "games": int(len(yt)),
            "mae_line": round(float(np.abs(yt).mean()), 3),
            "mae_line_plus_correction": round(float(np.abs(yt - pr).mean()), 3),
            "pick_hit": round(float(np.mean(np.sign(pr[m]) == np.sign(yt[m]))), 4),
            "under_share_of_picks": round(float(np.mean(pr[m] < 0)), 4),
            "intercept_only_pick_hit": round(float(np.mean(np.sign(base[m]) == np.sign(yt[m]))), 4),
        }
        out[basis] = res
    return out


def spread(d, rng):
    out = {}
    for basis in ("snap", "close"):
        ok = ~np.isnan(d[f"{basis}_spread"])
        x = {k: v[ok] for k, v in d.items()}
        line = x[f"{basis}_spread"]
        cover, model_line, act_model = (
            x["act_margin"] + line,
            x["margin"] + line,
            x["act_margin"] - x["margin"],
        )
        boot = Boot(x["slate"], seed=13)
        push = cover == 0
        res = {
            "games": int(ok.sum()),
            "spread_sign_check_corr_with_model_margin": round(float(np.corrcoef(line, x["margin"])[0, 1]), 3),
            "home_cover_margin": round(float(cover.mean()), 3),
            "home_cover_rate": round(float(np.mean(cover[~push] > 0)), 4),
            "model_minus_line": round(float(model_line.mean()), 3),
            "model_pick_hit": round(float(np.mean(np.sign(model_line[~push]) == np.sign(cover[~push]))), 4),
            "mae_line": round(float(np.abs(cover).mean()), 3),
            "mae_model": round(float(np.abs(act_model).mean()), 3),
            "effects": {},
            "permutation_p": {},
        }
        feats = [f"diff_{k}" for k in G3] + [f"home_{k}" for k in G3] + [f"away_{k}" for k in G3]
        for f in feats:
            res["effects"][f] = {
                "cover": slope_sd(x[f], cover, boot),
                "model_minus_line": slope_sd(x[f], model_line, boot),
                "actual_minus_model": slope_sd(x[f], act_model, boot),
            }
        for k in G3:
            res["permutation_p"][f"diff_{k}"] = perm_p(x[f"diff_{k}"], cover, rng, 3000)
        out[basis] = res
    return out


def profiles(d, rng):
    rows = []
    for i in range(len(d["gid"])):
        for s, sg in (("home", 1), ("away", -1)):
            rows.append(
                dict(
                    slate=d["slate"][i],
                    mar=sg * d["act_margin"][i],
                    mmar=sg * d["margin"][i],
                    tot=d["act_total"][i],
                    mtot=d["total"][i],
                    win=float(sg * d["act_margin"][i] > 0),
                    wp=d["wp"][i] if s == "home" else 1 - d["wp"][i],
                    **{k: d[f"{s}_{k}"][i] for k in G3},
                )
            )
    col = {k: np.array([r[k] for r in rows]) for k in rows[0]}
    z = np.c_[tuple((col[k] - col[k].mean()) / col[k].std() for k in G3)]
    col["profile"] = np.array([f"{G3[j]}-heavy" for j in z.argmax(1)])

    def summary(mask):
        x = {k: v[mask] for k, v in col.items()}
        boot = [np.median(rng.choice(x["mar"], len(x["mar"]))) for _ in range(1000)]
        return {
            "team_games": int(mask.sum()),
            "win_rate": round(float(x["win"].mean()), 4),
            "model_win_chance": round(float(x["wp"].mean()), 4),
            "median_margin": float(np.median(x["mar"])),
            "median_margin_ci95": [float(np.quantile(boot, 0.025)), float(np.quantile(boot, 0.975))],
            "model_median_margin": round(float(np.median(x["mmar"])), 2),
            "median_total": float(np.median(x["tot"])),
            "model_median_total": round(float(np.median(x["mtot"])), 2),
            "median_margin_minus_model": round(float(np.median(x["mar"] - x["mmar"])), 2),
            "median_total_minus_model": round(float(np.median(x["tot"] - x["mtot"])), 2),
        }

    names = [f"{k}-heavy" for k in G3]
    out = {
        "team_games": len(rows),
        "league_share_mean": {k: round(float(col[k].mean()), 4) for k in G3},
        "league_share_sd": {k: round(float(col[k].std()), 4) for k in G3},
        "profile": {p: summary(col["profile"] == p) for p in names},
        "terciles": {},
        "favourite_underdog": {},
    }
    for k in G3:
        q = np.quantile(col[k], [1 / 3, 2 / 3])
        t = np.digitize(col[k], q)
        out["terciles"][k] = {lab: summary(t == j) for j, lab in enumerate(("low", "mid", "high"))}
    for fav in (True, False):
        for p in names:
            m = (col["profile"] == p) & ((col["wp"] >= 0.5) == fav)
            out["favourite_underdog"][f"{'favourite' if fav else 'underdog'}_{p}"] = {
                "team_games": int(m.sum()),
                "win_rate": round(float(col["win"][m].mean()), 4),
                "model_win_chance": round(float(col["wp"][m].mean()), 4),
            }
    groups = [col["profile"] == p for p in names]
    res = col["win"] - col["wp"]
    obs = np.var([res[g].mean() for g in groups])
    perm = []
    for _ in range(3000):
        lab = rng.permutation(col["profile"])
        perm.append(np.var([res[lab == p].mean() for p in names]))
    out["tests"] = {
        "kruskal_p_margin": round(float(kruskal(*[col["mar"][g] for g in groups]).pvalue), 4),
        "kruskal_p_margin_minus_model": round(
            float(kruskal(*[(col["mar"] - col["mmar"])[g] for g in groups]).pvalue), 4
        ),
        "kruskal_p_total": round(float(kruskal(*[col["tot"][g] for g in groups]).pvalue), 4),
        "kruskal_p_total_minus_model": round(
            float(kruskal(*[(col["tot"] - col["mtot"])[g] for g in groups]).pvalue), 4
        ),
        "permutation_p_win_minus_model": round(float(np.mean(np.array(perm) >= obs)), 4),
    }
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--box", required=True)
    parser.add_argument("--players", required=True)
    parser.add_argument("--positions", required=True)
    parser.add_argument("--close", required=True)
    parser.add_argument("--out", default=OUT)
    args = parser.parse_args(argv)

    records = Ledger(args.root).records()
    config = load_config(args.root)
    pos = json.load(open(args.positions))
    close = {}
    for r in csv.DictReader(open(args.close)):
        close[r["game_id"]] = {
            "spread": float(r["close_spread"]) if r["close_spread"] else np.nan,
            "total": float(r["close_ou_line"]) if r["close_ou_line"] else np.nan,
        }
    obs = season_observations(records, args.root, config)
    rows = S.replay_rows(obs, config)
    P, missing, no_box = player_lists(records, obs, args.box, args.players, pos)
    d = games_table(rows, P, close)
    rng = np.random.default_rng(0)
    result = {
        "description": __doc__.splitlines()[0],
        "methodology": config["methodology"],
        "season": "2026-27",
        "games": len(d["gid"]),
        "games_without_player_rows": missing,
        "games_without_box_score": no_box,
        "last_slate": str(max(d["slate"])),
        "grouping": "guard = only PG/SG eligible; wing = SF eligible and not C; big = C eligible or PF without SF",
        "inputs": {
            "box": {"file": args.box, "sha256": sha(args.box)},
            "players": {"file": args.players, "sha256": sha(args.players)},
            "positions": {"file": args.positions, "sha256": sha(args.positions)},
            "close": {"file": args.close, "sha256": sha(args.close)},
        },
        "scaling": scaling(rows, P),
        "totals": totals(d, rng),
        "spread": spread(d, rng),
        "profiles": profiles(d, rng),
    }
    Path(args.out).write_text(json.dumps(result, indent=2) + "\n")
    print(
        json.dumps(
            {
                k: result[k]
                for k in ("games", "games_without_player_rows", "games_without_box_score", "last_slate")
            }
        )
    )
    return result


if __name__ == "__main__":
    main()
