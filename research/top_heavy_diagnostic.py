"""Top-heavy vs balanced Sleeper point distribution vs outcomes, the market and the model (2026-27).

Owner request, 9 December 2026. Research only: nothing here writes a ledger record or changes a
forecast, selection, grade or the public record. Inputs are the pinned 8 December extracts used by
research/gwb_structure_study.py; grouping and replay are the same. Results are summarized in the
addendum to docs/research_review_2026-12-08.md (2025-26 checks used the uncommitted hindsight archive).

    python research/top_heavy_diagnostic.py | tee research/output/top_heavy_diagnostic_2026-27.txt
"""
import sys, json, csv, numpy as np
from scipy.special import ndtr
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
close = {r["game_id"]: r for r in csv.DictReader(open('research/inputs/draftkings_close_lines_2026-27_2026-12-08.csv'))}
def feats(L):
    p = np.sort([x["pp"] for x in L])[::-1]; T = p.sum(); s = p / T
    return dict(top1=s[0], top2=s[:2].sum(), top3=s[:3].sum(), top5=s[:5].sum(), eff=1 / (s ** 2).sum(), proj=T,
                top1_act=0)
TG = []
for r in rows:
    g = r["game_id"]
    if (g, "home") not in P: continue
    for side, sg in (("home", 1), ("away", -1)):
        f = feats(P[(g, side)]); o = feats(P[(g, "away" if side == "home" else "home")])
        pred = (r["total"] + sg * r["margin"]) / 2; act = r["actual_home_score"] if side == "home" else r["actual_away_score"]
        cs = close.get(str(g), {}).get("close_spread"); ct = close.get(str(g), {}).get("close_ou_line")
        TG.append(dict(slate=r["slate_date"], **f, **{f"opp_{k}": v for k, v in o.items()},
                       pts=act - pred, mar=sg * (r["actual_margin"] - r["margin"]), tot=r["actual_total"] - r["total"],
                       absmar=abs(r["actual_margin"] - r["margin"]), abspts=abs(act - pred),
                       win=float(sg * r["actual_margin"] > 0), wp=r["wp_home"] if side == "home" else 1 - r["wp_home"],
                       cover=sg * (r["actual_margin"] + float(cs)) if cs else np.nan,
                       ou=r["actual_total"] - float(ct) if ct else np.nan, sm=sg * r["margin"]))
d = {k: np.array([x[k] for x in TG]) for k in TG[0]}
print(f"team-games {len(TG)}")
print("Sleeper distribution: " + "  ".join(f"{k} mean {d[k].mean():.3f} SD {d[k].std():.3f}" for k in ("top1", "top3", "top5", "eff")) + "  (eff = effective number of scorers)")
print(f"correlation with team strength (own projected pts): top1 {np.corrcoef(d['top1'], d['proj'])[0,1]:+.2f} top3 {np.corrcoef(d['top3'], d['proj'])[0,1]:+.2f} eff {np.corrcoef(d['eff'], d['proj'])[0,1]:+.2f};"
      f" with model margin: top1 {np.corrcoef(d['top1'], d['sm'])[0,1]:+.2f} top3 {np.corrcoef(d['top3'], d['sm'])[0,1]:+.2f}")
sl = d["slate"]; idx = [np.flatnonzero(sl == s) for s in sorted(set(sl))]; rng = np.random.default_rng(0)
BS = [np.concatenate([idx[j] for j in rng.integers(0, len(idx), len(idx))]) for _ in range(1000)]
def eff(f, y, ctrl=("proj", "opp_proj")):
    ok = ~np.isnan(d[y]); z = lambda c: (d[c][ok] - d[c][ok].mean()) / d[c][ok].std()
    X = np.c_[(np.ones(ok.sum()), z(f)) + tuple(z(c) for c in ctrl)]; Y = d[y][ok]
    okidx = np.flatnonzero(ok); pos_ = {j: i for i, j in enumerate(okidx)}
    b = np.linalg.lstsq(X, Y, rcond=None)[0][1]; bs = []
    for B in BS:
        ii = [pos_[j] for j in B if j in pos_]; bs.append(np.linalg.lstsq(X[ii], Y[ii], rcond=None)[0][1])
    lo, hi = np.quantile(bs, [.025, .975]); return f"{b:+5.2f} [{lo:+5.2f},{hi:+5.2f}]{'*' if lo > 0 or hi < 0 else ' '}"
print("\nA. per 1 SD of concentration, controlling for both teams' projected points (team-game rows; * = 95% excludes 0)")
print(f"   {'measure':22} {'own pts vs model':>22} {'margin vs model':>22} {'win - model WP':>22} {'cover (close)':>22} {'game total vs model':>22} {'actual - close O/U':>22}")
d["winres"] = d["win"] - d["wp"]
for f, nm in (("top1", "top-1 share"), ("top2", "top-2 share"), ("top3", "top-3 share"), ("top5", "top-5 share"), ("eff", "effective # scorers")):
    print(f"   {nm:22} {eff(f,'pts'):>22} {eff(f,'mar'):>22} {eff(f,'winres'):>22} {eff(f,'cover'):>22} {eff(f,'tot'):>22} {eff(f,'ou'):>22}")
d["diff3"] = d["top3"] - d["opp_top3"]
print(f"   {'top-3 share own-opp':22} {'':>22} {eff('diff3','mar'):>22} {eff('diff3','winres'):>22} {eff('diff3','cover'):>22}")
print("\nB. TERCILES of top-3 share (team-games)")
q = np.digitize(d["top3"], np.quantile(d["top3"], [1/3, 2/3]))
for j, lab in enumerate(("balanced", "middle", "top-heavy")):
    m = q == j; c = m & ~np.isnan(d["cover"]) & (d["cover"] != 0)
    print(f"   {lab:9} n{m.sum():4d} top3 {d['top3'][m].mean():.1%}  win {d['win'][m].mean():.0%} vs model {d['wp'][m].mean():.0%}  margin vs model {d['mar'][m].mean():+5.2f}  "
          f"own pts vs model {d['pts'][m].mean():+5.2f}  covers {np.mean(d['cover'][c] > 0):.0%}  |margin miss| {d['absmar'][m].mean():5.2f}  |own pts miss| {d['abspts'][m].mean():5.2f}")
print("\nC. VARIANCE: are top-heavy teams' outcomes noisier? (absolute misses, per 1 SD)")
for f in ("top1", "top3", "eff"):
    print(f"   {f:5} |own pts miss| {eff(f,'abspts')}   |margin miss| {eff(f,'absmar')}")
# D. walk-forward: learn margin adjustment k * (top3 diff z) from earlier slates
print("\nD. WALK-FORWARD margin adjustment from top-3 share difference (earlier slates only, game level)")
games = {}
for x, s_ in zip(TG, range(len(TG))): pass
G2 = [(r, ) for r in rows]
rr = [r for r in rows if (r["game_id"], "home") in P]
hd = np.array([feats(P[(r["game_id"], "home")])["top3"] - feats(P[(r["game_id"], "away")])["top3"] for r in rr])
res = np.array([r["actual_margin"] - r["margin"] for r in rr]); gs = np.array([r["slate_date"] for r in rr])
y = np.array([r["actual_margin"] > 0 for r in rr]); a = np.array([r["wp_a"] for r in rr]); m0 = np.array([r["margin"] for r in rr])
for shrink in (0, 100, 300):
    adj = np.zeros(len(rr))
    for s in sorted(set(gs)):
        tr = gs < s; te = gs == s
        if tr.sum() < 60: continue
        x = hd[tr]; k = x @ res[tr] / (x @ x + shrink * x.var()); adj[te] = k * hd[te]
    ev = np.array([(gs < s).sum() >= 60 for s in gs])
    p0 = np.clip(ndtr(m0 / a), 1e-9, 1 - 1e-9); p1 = np.clip(ndtr((m0 + adj) / a), 1e-9, 1 - 1e-9)
    ll = lambda p: -np.where(y, np.log(p), np.log(1 - p))
    dl = (ll(p1) - ll(p0))[ev]; dm = (abs(res - adj) - abs(res))[ev]
    esl = gs[ev]; ix = [np.flatnonzero(esl == s) for s in sorted(set(esl))]
    bl = [dl[np.concatenate([ix[j] for j in rng.integers(0, len(ix), len(ix))])].mean() for _ in range(1000)]
    print(f"   shrink {shrink:3d}: n {ev.sum()}  log loss {dl.mean():+.4f} [{np.quantile(bl,.025):+.4f},{np.quantile(bl,.975):+.4f}]  margin MAE {dm.mean():+.3f}")
print("\nE. ATS: bet the more BALANCED side (lower top-3 share) vs closing spread, by size of top-3 gap")
cs = np.array([float(close.get(str(r["game_id"]), {}).get("close_spread") or np.nan) for r in rr])
cov = np.array([r["actual_margin"] for r in rr]) + cs          # home cover margin
ok = ~np.isnan(cov) & (cov != 0)
for thr in (0.0, 0.02, 0.04, 0.06):
    m = ok & (abs(hd) >= thr)
    hit = np.mean(np.sign(-hd[m]) == np.sign(cov[m]))       # home more balanced (hd<0) -> bet home
    sl2 = gs[m]; ix = [np.flatnonzero(sl2 == s) for s in sorted(set(sl2))]; h = (np.sign(-hd[m]) == np.sign(cov[m])).astype(float)
    b = [h[np.concatenate([ix[j] for j in rng.integers(0, len(ix), len(ix))])].mean() for _ in range(1000)]
    print(f"   |gap| >= {thr:.2f}: n {m.sum():3d} hit {hit:.1%} [{np.quantile(b,.025):.1%},{np.quantile(b,.975):.1%}]  (break-even 52.4%)")
