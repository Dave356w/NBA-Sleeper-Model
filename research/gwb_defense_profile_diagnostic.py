"""Does a team's defensive residual depend on the opponent's guard/wing/big profile? (2026-27 diagnostic)

Owner request, 9 December 2026. Research only: nothing here writes a ledger record or changes a
forecast, selection, grade or the public record. Inputs are the pinned 8 December extracts used by
research/gwb_structure_study.py; grouping and replay are the same. Results are summarized in the
addendum to docs/research_review_2026-12-08.md (2025-26 checks used the uncommitted hindsight archive).

    python research/gwb_defense_profile_diagnostic.py | tee research/output/gwb_defense_profile_diagnostic_2026-27.txt
"""
import sys, json, csv, numpy as np
sys.path.insert(0, 'research')
import gwb_structure_study as G
from sleeper_nba import season as S
from sleeper_nba.common import load_config
from sleeper_nba.storage import Ledger
from pathlib import Path
root = Path('.'); records = Ledger(root).records(); config = load_config(root)
pos = json.load(open('research/inputs/sleeper_positions_2026-12-08.json'))
obs = G.season_observations(records, root, config); rows = S.replay_rows(obs, config)
P, _, _ = G.player_lists(records, obs, 'research/inputs/espn_box_2026-27_2026-12-08.csv', 'research/inputs/sleeper_first_players_2026-27_2026-12-08.csv', pos)
by = {o["game_id"]: o for o in obs}
R = []
for r in rows:
    g = r["game_id"]
    if (g, "home") not in P: continue
    for dside, oside, s in (("home", "away", -1), ("away", "home", 1)):
        L = P[(g, oside)]; T = sum(x["pp"] for x in L)
        pred = (r["total"] + s * r["margin"]) / 2          # model's points for the offense side
        act = r["actual_away_score"] if oside == "away" else r["actual_home_score"]
        R.append(dict(team=r[dside], slate=r["slate_date"], res=act - pred,
                      **{k: sum(x["pp"] for x in L if x["g"] == k) / T for k in G.G3}))
team = np.array([x["team"] for x in R]); res = np.array([x["res"] for x in R]); sl = np.array([x["slate"] for x in R])
X = {k: np.array([x[k] for x in R]) for k in G.G3}
Z = {k: (v - v.mean()) / v.std() for k, v in X.items()}
teams = sorted(set(team)); rng = np.random.default_rng(0)
print(f"team-games {len(R)}, teams {len(teams)}, games per team {np.mean([np.sum(team==t) for t in teams]):.1f}")
print(f"overall: points allowed vs model mean {res.mean():+.2f}, SD {res.std():.2f}")
def team_slopes(res, z, team):
    out = {}
    for t in teams:
        m = team == t; zz = z[m]; rr = res[m] - res[m].mean()
        b = (zz - zz.mean()) @ rr / ((zz - zz.mean()) @ (zz - zz.mean()))
        resid = rr - b * (zz - zz.mean()); se = np.sqrt(resid @ resid / (m.sum() - 2) / ((zz - zz.mean()) @ (zz - zz.mean())))
        out[t] = (b, se)
    return out
def hetero(res, z):
    s = team_slopes(res, z, team); b = np.array([v[0] for v in s.values()]); w = 1 / np.array([v[1] for v in s.values()]) ** 2
    pooled = (b * w).sum() / w.sum(); return ((b - pooled) ** 2 * w).sum(), s, pooled
print("\nA. Does each team's points allowed vs model shift with the opponent's group share differently by team?")
print("   (per 1 SD of opponent share; heterogeneity Q vs permutation shuffling residuals within each team)")
for k in G.G3:
    Q, s, pooled = hetero(res, Z[k])
    perm = []
    for _ in range(2000):
        rp = res.copy()
        for t in teams:
            m = np.flatnonzero(team == t); rp[m] = res[rng.permutation(m)]
        perm.append(hetero(rp, Z[k])[0])
    p = np.mean(np.array(perm) >= Q)
    sd_b = np.std([v[0] for v in s.values()]); mean_se = np.sqrt(np.mean([v[1] ** 2 for v in s.values()]))
    top = sorted(s.items(), key=lambda kv: kv[1][0])
    print(f"   {k:5} pooled {pooled:+.2f}  team slopes SD {sd_b:.2f} vs avg SE {mean_se:.2f}  Q {Q:.1f} (perm mean {np.mean(perm):.1f}) p {p:.2f}")
    print(f"         most negative: " + ", ".join(f"{t} {b:+.1f}±{2*se:.1f}" for t, (b, se) in top[:3]) +
          " | most positive: " + ", ".join(f"{t} {b:+.1f}±{2*se:.1f}" for t, (b, se) in top[-3:]))
print("\nB. Is a team's profile sensitivity stable? split-half: slopes from odd vs even games (time order), 1st vs 2nd half")
for k in G.G3:
    out = []
    for split in ("oddeven", "halves"):
        bs = {0: [], 1: []}
        for t in teams:
            idx = np.flatnonzero(team == t); idx = idx[np.argsort(sl[idx], kind="stable")]
            parts = (idx[0::2], idx[1::2]) if split == "oddeven" else (idx[: len(idx) // 2], idx[len(idx) // 2:])
            for j, pi in enumerate(parts):
                zz = Z[k][pi] - Z[k][pi].mean(); rr = res[pi] - res[pi].mean(); bs[j].append(zz @ rr / (zz @ zz))
        out.append(np.corrcoef(bs[0], bs[1])[0, 1])
    print(f"   {k:5} odd/even r {out[0]:+.2f}   first/second half r {out[1]:+.2f}   (noise band about ±0.36 for 30 teams)")
print("\nC. Team x opponent-profile tercile table: does the spread of team means within a tercile exceed noise?")
for k in G.G3:
    q = np.digitize(X[k], np.quantile(X[k], [1/3, 2/3]))
    chi = 0; df = 0
    for t in teams:
        base = res[team == t].mean()
        for j in range(3):
            m = (team == t) & (q == j)
            if m.sum() < 3: continue
            chi += (res[m].mean() - base) ** 2 / (res.var() / m.sum()); df += 1
    df -= len(teams)
    from scipy.stats import chi2
    print(f"   {k:5} interaction chi-square {chi:.1f} on ~{df} df, p {chi2.sf(chi, df):.2f}")
print("\nD. Walk-forward: adjust points allowed by team-specific slope x opponent share (earlier slates only, shrunk)")
slates = sorted(set(sl))
for k in G.G3:
    for shrink in (10, 30, 100):
        base_e, adj_e = [], []
        for s in slates:
            tr = sl < s; te = np.flatnonzero(sl == s)
            if tr.sum() < 150: continue
            for i in te:
                m = tr & (team == team[i])
                if m.sum() < 5: base_e.append(abs(res[i])); adj_e.append(abs(res[i])); continue
                zz = Z[k][m] - Z[k][m].mean(); rr = res[m] - res[m].mean()
                b = zz @ rr / (zz @ zz + shrink)                       # ridge toward 0 (pooled ≈ 0)
                base_e.append(abs(res[i])); adj_e.append(abs(res[i] - b * (Z[k][i] - Z[k][m].mean())))
        print(f"   {k:5} shrink {shrink:3d}: n {len(base_e)}  team-points MAE {np.mean(base_e):.3f} -> {np.mean(adj_e):.3f}  ({np.mean(adj_e)-np.mean(base_e):+.3f})")
