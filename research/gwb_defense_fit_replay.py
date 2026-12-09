"""Replace each team's single defense term with guard/wing/big defense terms, walk-forward (2026-27).

Owner request, 9 December 2026. Research only: nothing here writes a ledger record or changes a
forecast, selection, grade or the public record. Inputs are the pinned 8 December extracts used by
research/gwb_structure_study.py; grouping and replay are the same. Results are summarized in the
addendum to docs/research_review_2026-12-08.md (2025-26 checks used the uncommitted hindsight archive).

    python research/gwb_defense_fit_replay.py | tee research/output/gwb_defense_fit_replay_2026-27.txt
"""
import sys, json, copy, numpy as np
from datetime import datetime
from scipy.special import ndtr
sys.path.insert(0, 'research')
import gwb_structure_study as G
from sleeper_nba import season as S
from sleeper_nba.common import load_config
from sleeper_nba.storage import Ledger
from pathlib import Path
root = Path('.'); records = Ledger(root).records(); config = load_config(root)
pos = json.load(open('research/inputs/sleeper_positions_2026-12-08.json'))
obs = G.season_observations(records, root, config)
P, _, _ = G.player_lists(records, obs, 'research/inputs/espn_box_2026-27_2026-12-08.csv', 'research/inputs/sleeper_first_players_2026-27_2026-12-08.csv', pos)
prod = {r["game_id"]: r for r in S.replay_rows(obs, config)}
cfg = copy.deepcopy(config); cfg["matchup"]["defense_prior"] = 1e12
nodef = {r["game_id"]: r for r in S.replay_rows(obs, cfg)}
games = [g for g in nodef if (g, "home") in P and (g, "away") in P]
games.sort(key=lambda g: (nodef[g]["tip_utc"], g))
print(f"games {len(games)}")
# defensive observations: defending team faces the other side's offense
D = []
for g in games:
    r = nodef[g]
    for dside, oside, s in (("home", "away", -1), ("away", "home", 1)):
        L = P[(g, oside)]
        pred = (r["total"] + s * r["margin"]) / 2
        act = r["actual_away_score"] if oside == "away" else r["actual_home_score"]
        D.append(dict(g=g, slate=r["slate_date"], t=datetime.fromisoformat(r["slate_date"]).toordinal(), team=r[dside], oside=oside,
                      res=act - pred, x=np.array([sum(x["pp"] for x in L if x["g"] == k) for k in G.G3])))
team = np.array([d["team"] for d in D]); slate = np.array([d["slate"] for d in D]); tday = np.array([d["t"] for d in D])
res = np.array([d["res"] for d in D]); Xg = np.array([d["x"] for d in D]) / 100.0     # opponent projected pts by group, per 100
FEATS = {
    "additive (one number, like production)": np.ones((len(D), 1)),
    "scalar x opponent projected points": Xg.sum(1, keepdims=True),
    "G/W/B: per guard/wing/big projected point": Xg,
}
def predict(F, n0, hl=25.0):
    pred = np.zeros(len(D)); slates = sorted(set(slate))
    lam = n0 * (F ** 2).mean(0)                                # prior = n0 games of zero effect, per feature
    for s in slates:
        te = np.flatnonzero(slate == s); tr = slate < s
        if not tr.any(): continue
        for i in te:
            m = tr & (team == team[i])
            if not m.any(): continue
            w = 0.5 ** ((tday[i] - tday[m]) / hl)
            A = (F[m] * w[:, None]).T @ F[m] + np.diag(lam); b = (F[m] * w[:, None]).T @ res[m]
            pred[i] = F[i] @ np.linalg.solve(A, b)
    return pred
def evaluate(pred):
    adj = {(d["g"], d["oside"]): p for d, p in zip(D, pred)}
    out = dict(mar=[], tot=[], ll=[], pts=[])
    for g in games[len(games) // 5:]:        # skip the first fifth (cold start) for every variant
        r = nodef[g]
        h = (r["total"] + r["margin"]) / 2 + adj[(g, "home")]; a = (r["total"] - r["margin"]) / 2 + adj[(g, "away")]
        m = h - a; p = np.clip(ndtr(m / r["wp_a"]), 1e-9, 1 - 1e-9); y = r["actual_margin"] > 0
        out["mar"].append(abs(r["actual_margin"] - m)); out["tot"].append(abs(r["actual_total"] - h - a))
        out["ll"].append(-np.log(p if y else 1 - p)); out["pts"] += [abs(r["actual_home_score"] - h), abs(r["actual_away_score"] - a)]
    return {k: np.array(v) for k, v in out.items()}
base = evaluate(np.zeros(len(D)))
pr = dict(mar=[], tot=[], ll=[])
for g in games[len(games) // 5:]:
    r = prod[g]; p = np.clip(r["wp_home"], 1e-9, 1 - 1e-9); y = r["actual_margin"] > 0
    pr["mar"].append(abs(r["actual_margin"] - r["margin"])); pr["tot"].append(abs(r["actual_total"] - r["total"])); pr["ll"].append(-np.log(p if y else 1 - p))
pr = {k: np.array(v) for k, v in pr.items()}
sl_eval = np.array([nodef[g]["slate_date"] for g in games[len(games) // 5:]])
rng = np.random.default_rng(0); idx = [np.flatnonzero(sl_eval == s) for s in sorted(set(sl_eval))]
BS = [np.concatenate([idx[j] for j in rng.integers(0, len(idx), len(idx))]) for _ in range(1000)]
def ci(d): v = [d[i].mean() for i in BS]; lo, hi = np.quantile(v, [.025, .975]); return f"{d.mean():+.4f} [{lo:+.4f},{hi:+.4f}]{'*' if lo > 0 or hi < 0 else ''}"
n = len(sl_eval)
print(f"\nevaluated on {n} games (first fifth of the season left out as warm-up for every variant); offense terms, global and venue kept in all")
print(f"{'variant':52} {'log loss':>8} {'margin MAE':>10} {'total MAE':>9} {'team pts MAE':>12}")
print(f"{'PRODUCTION (fitted defense term, prior 20)':52} {pr['ll'].mean():8.4f} {pr['mar'].mean():10.3f} {pr['tot'].mean():9.3f} {'':>12}")
print(f"{'no defense term':52} {base['ll'].mean():8.4f} {base['mar'].mean():10.3f} {base['tot'].mean():9.3f} {base['pts'].mean():12.3f}")
results = {}
for name, F in FEATS.items():
    for n0 in (5, 20, 40):
        e = evaluate(predict(F, n0)); results[(name, n0)] = e
        print(f"{name[:44] + ' n0=' + str(n0):52} {e['ll'].mean():8.4f} {e['mar'].mean():10.3f} {e['tot'].mean():9.3f} {e['pts'].mean():12.3f}")
print("\nchanges vs PRODUCTION (negative = better), 95% slate bootstrap")
for (name, n0), e in results.items():
    print(f"   {name[:40]:40} n0={n0:2d}  log loss {ci(e['ll'] - pr['ll'])}  margin {ci(e['mar'] - pr['mar'])}  total {ci(e['tot'] - pr['tot'])}")
print("\nG/W/B vs scalar-points version at the same prior (isolates the position split)")
for n0 in (5, 20, 40):
    a, b = results[(list(FEATS)[2], n0)], results[(list(FEATS)[1], n0)]
    print(f"   n0={n0:2d}  log loss {ci(a['ll'] - b['ll'])}  margin {ci(a['mar'] - b['mar'])}  total {ci(a['tot'] - b['tot'])}")
# how different are the learned group coefficients at season end, and are they stable?
F = Xg; lam = 20 * (F ** 2).mean(0); co = {}
for t in sorted(set(team)):
    m = team == t; w = 0.5 ** ((tday.max() - tday[m]) / 25)
    co[t] = np.linalg.solve((F[m] * w[:, None]).T @ F[m] + np.diag(lam), (F[m] * w[:, None]).T @ res[m])
C = np.array(list(co.values()))
print("\nseason-end G/W/B defense coefficients (points allowed per projected point above/below model; n0=20):")
print("   spread across teams  " + "  ".join(f"{k} SD {C[:, j].std():.3f}" for j, k in enumerate(G.G3)))
print("   correlation between a team's groups  " + "  ".join(f"{G.G3[a]}-{G.G3[b]} {np.corrcoef(C[:, a], C[:, b])[0, 1]:+.2f}" for a, b in ((0, 1), (0, 2), (1, 2))))
