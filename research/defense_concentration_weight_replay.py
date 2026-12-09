"""Scale the opponent-defense adjustment by the offense's top-3 share of Sleeper projected points (2026-27).

Owner requests, 9 December 2026: should top-heavy offenses get less (or more) of the opponent's fitted
defense term than balanced ones? Research only: nothing here writes a ledger record or changes a
forecast, selection, grade or the public record. The 2025-26 results in
docs/research_review_2026-12-08.md (addendum) came from the hindsight Sleeper archive, which is not
committed; this script reproduces the 2026-27 half. Tercile cut points are the 2025-26 ones, fixed in
advance (top-3 share 0.466 and 0.505); the cross-season slope is the 2025-26 fit (+0.029 per SD).

    python research/defense_concentration_weight_replay.py
"""
import json, sys
from pathlib import Path
import numpy as np
from scipy.special import ndtr
sys.path.insert(0, "research")
import gwb_structure_study as G
from sleeper_nba import matchup, season as S
from sleeper_nba.common import load_config
from sleeper_nba.storage import Ledger
root = Path("."); records = Ledger(root).records(); config = load_config(root)
pos = json.load(open("research/inputs/sleeper_positions_2026-12-08.json"))
obs = G.season_observations(records, root, config)
P, _, _ = G.player_lists(records, obs, "research/inputs/espn_box_2026-27_2026-12-08.csv",
                         "research/inputs/sleeper_first_players_2026-27_2026-12-08.csv", pos)
orig = matchup.apply; CAP = {}
def patched(raw, game, version, settings=None):
    sc, adj = orig(raw, game, version, settings)
    CAP[game["game_id"]] = adj; return sc, adj
matchup.apply = patched
def build(obs, P, config):
    CAP.clear(); rows = S.replay_rows(obs, config); out = []
    for r in rows:
        g = r["game_id"]
        if not P.get((g, "home")) or not P.get((g, "away")): continue
        adj = CAP[g]; rec = dict(slate=r["slate_date"], a=r["wp_a"], am=r["actual_margin"], at=r["actual_total"],
                                 hs=r["actual_home_score"], as_=r["actual_away_score"])
        for side in ("home", "away"):
            p = np.sort([x["pp"] for x in P[(g, side)]])[::-1]
            rec[f"{side}_top3"] = p[:3].sum() / p.sum()
            rec[f"{side}_def"] = adj[f"{side}_opponent_defense"]
        rec["h"] = (r["total"] + r["margin"]) / 2; rec["aw"] = (r["total"] - r["margin"]) / 2
        out.append(rec)
    return {k: np.array([x[k] for x in out]) for k in out[0]}
D = {"2026-27": build(obs, P, config)}
cut = np.array([0.466, 0.505])  # 2025-26 terciles, fixed in advance
rng = np.random.default_rng(0)
def score(d, wh, wa):
    """Rescale each side's opponent-defense adjustment by weight w (1 = production)."""
    h = d["h"] + (wh - 1) * d["home_def"]; a = d["aw"] + (wa - 1) * d["away_def"]
    m = h - a; p = np.clip(ndtr(m / d["a"]), 1e-9, 1 - 1e-9); y = d["am"] > 0
    return dict(ll=-np.where(y, np.log(p), np.log(1 - p)), mar=abs(d["am"] - m), tot=abs(d["at"] - h - a),
                pts=(abs(d["hs"] - h) + abs(d["as_"] - a)) / 2)
def ci(x, sl):
    ix = [np.flatnonzero(sl == s) for s in sorted(set(sl))]
    b = [x[np.concatenate([ix[j] for j in rng.integers(0, len(ix), len(ix))])].mean() for _ in range(1000)]
    lo, hi = np.quantile(b, [.025, .975]); return f"{x.mean():+.4f} [{lo:+.4f},{hi:+.4f}]{'*' if lo > 0 or hi < 0 else ' '}"
for season, d in D.items():
    print(f"\n==================== {season}  ({len(d['h'])} games)")
    allz = np.r_[d["home_def"], d["away_def"]]
    print(f"opponent-defense adjustment applied to a team's score: SD {allz.std():.2f} pts, 90% range [{np.quantile(allz,.05):+.2f},{np.quantile(allz,.95):+.2f}]")
    # 1. diagnostic: does the realized effect of the defense term depend on concentration?
    #    y = actual - (prediction without the defense term) regressed on def, def x top3(z)
    y = np.r_[d["hs"] - (d["h"] - d["home_def"]), d["as_"] - (d["aw"] - d["away_def"])]
    df = np.r_[d["home_def"], d["away_def"]]; t3 = np.r_[d["home_top3"], d["away_top3"]]; z = (t3 - t3.mean()) / t3.std()
    sl = np.r_[d["slate"], d["slate"]]; X = np.c_[np.ones(len(y)), df, z, df * z]
    b = np.linalg.lstsq(X, y, rcond=None)[0]; ix = [np.flatnonzero(sl == s) for s in sorted(set(sl))]
    bs = np.array([np.linalg.lstsq(X[i], y[i], rcond=None)[0] for i in (np.concatenate([ix[j] for j in rng.integers(0, len(ix), len(ix))]) for _ in range(1000))])
    q = np.quantile(bs, [.025, .975], axis=0)
    print(f"1. realized weight on the defense term: {b[1]:.2f} [{q[0,1]:.2f},{q[1,1]:.2f}] (1 = production is right on average)")
    print(f"   change in that weight per 1 SD more top-heavy: {b[3]:+.2f} [{q[0,3]:+.2f},{q[1,3]:+.2f}]  (hypothesis: negative)")
    terc = np.digitize(t3, cut)
    for j, lab in enumerate(("balanced", "middle", "top-heavy")):
        m = terc == j; Xm = np.c_[np.ones(m.sum()), df[m]]; bm = np.linalg.lstsq(Xm, y[m], rcond=None)[0][1]
        bsm = []
        for _ in range(500):
            ii = np.concatenate([ix[k] for k in rng.integers(0, len(ix), len(ix))]); ii = ii[m[ii]]
            bsm.append(np.linalg.lstsq(np.c_[np.ones(len(ii)), df[ii]], y[ii], rcond=None)[0][1])
        print(f"   {lab:9} n {m.sum():5d}  realized defense weight {bm:.2f} [{np.quantile(bsm,.025):.2f},{np.quantile(bsm,.975):.2f}]")
    # 2. fixed rules (cut points from 2025-26): weight by tercile of the OFFENSE side's top-3 share
    print("2. fixed rules, change vs production (negative = better), 95% slate bootstrap")
    base = score(d, 1.0, 1.0)
    th, ta = np.digitize(d["home_top3"], cut), np.digitize(d["away_top3"], cut)
    rules = {"top-heavy 0.5, middle 0.75, balanced 1": (0.5, 0.75, 1.0)[::-1],
             "top-heavy 0, middle 0.5, balanced 1": (0.0, 0.5, 1.0)[::-1],
             "top-heavy 0.5, others 1": (1.0, 1.0, 0.5),
             "balanced 1.5, others 1 (reverse check)": (1.5, 1.0, 1.0),
             "everyone 0.5 (control: just shrink defense)": (0.5, 0.5, 0.5)}
    for name, w in rules.items():
        wv = np.array(w); s_ = score(d, wv[th], wv[ta])
        print(f"   {name:44} log loss {ci(s_['ll'] - base['ll'], d['slate'])}  margin {ci(s_['mar'] - base['mar'], d['slate'])}  team pts {ci(s_['pts'] - base['pts'], d['slate'])}")
    # 3. walk-forward: learn the interaction gamma (weight = 1 + gamma * z, clipped 0..1.5) from earlier slates
    print("3. walk-forward: weight = 1 + g x (top-3 share z), g learned from earlier slates")
    zh = (d["home_top3"] - t3.mean()) / t3.std(); za = (d["away_top3"] - t3.mean()) / t3.std()
    yh = d["hs"] - d["h"]; ya = d["as_"] - d["aw"]
    for shrink in (0, 1000, 5000):
        wh, wa = np.ones(len(zh)), np.ones(len(za))
        for s in sorted(set(d["slate"])):
            tr = d["slate"] < s; te = d["slate"] == s
            if tr.sum() < 60: continue
            xx = np.r_[zh[tr] * d["home_def"][tr], za[tr] * d["away_def"][tr]]; yy = np.r_[yh[tr], ya[tr]]
            g = xx @ yy / (xx @ xx + shrink)
            wh[te] = np.clip(1 + g * zh[te], 0, 1.5); wa[te] = np.clip(1 + g * za[te], 0, 1.5)
        s_ = score(d, wh, wa)
        print(f"   shrink {shrink:5d}: final g {g:+.3f}  log loss {ci(s_['ll'] - base['ll'], d['slate'])}  margin {ci(s_['mar'] - base['mar'], d['slate'])}")

def zs(d):
    t3 = np.r_[d["home_top3"], d["away_top3"]]; mu, sd = t3.mean(), t3.std()
    return (d["home_top3"] - mu) / sd, (d["away_top3"] - mu) / sd
g25 = 0.029  # learned on all of 2025-26 (hindsight archive)
print("\n######## INCREASING / DECREASING BY CONCENTRATION")
for season, d in D.items():
    print(f"\n==================== {season}  ({len(d['h'])} games)  change vs production (negative = better)")
    base = score(d, 1.0, 1.0); th, ta = np.digitize(d["home_top3"], cut), np.digitize(d["away_top3"], cut); zh, za = zs(d)
    print(f"   {'rule':52} {'log loss':>28} {'margin MAE':>28} {'team pts MAE':>28}")
    def show(name, wh, wa):
        s_ = score(d, wh, wa)
        print(f"   {name:52} {ci(s_['ll'] - base['ll'], d['slate']):>28} {ci(s_['mar'] - base['mar'], d['slate']):>28} {ci(s_['pts'] - base['pts'], d['slate']):>28}")
    for name, w in {"tercile: top-heavy 1.25, others 1": (1, 1, 1.25),
                    "tercile: top-heavy 1.5, others 1": (1, 1, 1.5),
                    "tercile: top-heavy 2.0, others 1": (1, 1, 2.0),
                    "tercile: balanced 0.75, middle 1, top-heavy 1.25": (0.75, 1, 1.25),
                    "tercile: balanced 0.5, middle 1, top-heavy 1.5": (0.5, 1, 1.5),
                    "control: everyone 1.25": (1.25, 1.25, 1.25),
                    "control: everyone 1.5": (1.5, 1.5, 1.5)}.items():
        wv = np.array(w, float); show(name, wv[th], wv[ta])
    for g in (0.25, 0.5, 1.0):
        show(f"continuous: weight = 1 + {g} x top-3 z (clip 0..2)", np.clip(1 + g * zh, 0, 2), np.clip(1 + g * za, 0, 2))
    if season == "2026-27":
        show(f"cross-season: g = {g25:+.3f} learned on 2025-26", np.clip(1 + g25 * zh, 0, 2), np.clip(1 + g25 * za, 0, 2))
    # walk-forward with g constrained >= 0 (only increases for top-heavy), continuing from last season for 2026-27
    for shrink in (0, 1000):
        wh, wa = np.ones(len(zh)), np.ones(len(za))
        for s in sorted(set(d["slate"])):
            tr = d["slate"] < s; te = d["slate"] == s
            if tr.sum() < 60: continue
            x_ = np.r_[zh[tr] * d["home_def"][tr], za[tr] * d["away_def"][tr]]; y_ = np.r_[d["hs"][tr] - d["h"][tr], d["as_"][tr] - d["aw"][tr]]
            g = max(0.0, x_ @ y_ / (x_ @ x_ + shrink))
            wh[te] = np.clip(1 + g * zh[te], 0, 2); wa[te] = np.clip(1 + g * za[te], 0, 2)
        show(f"walk-forward g>=0, shrink {shrink} (final g {g:+.3f})", wh, wa)
