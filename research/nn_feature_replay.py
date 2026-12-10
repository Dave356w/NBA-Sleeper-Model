"""Experimental neural network on Sleeper matchup data points, walk-forward (research only).

Owner request, 10 December 2026. Nothing here writes a ledger record or changes a forecast,
selection, grade, fit, calibration or the public record, and nothing it produces may feed them.
It asks whether a small neural network given every pregame Sleeper data point of a matchup beats
the v1.34 model on the same games.

Games: the pooled v1.34 season (`season.replay_rows` under the live configuration, 305 games).
Each slate is predicted by models trained only on games graded before that slate's noon-ET cutoff,
the same rule the replay uses. Slates whose training set has fewer than `MIN_TRAIN` games are not
scored, and every comparison uses the same games.

Features (home perspective, all known at the snapshot; no market prices, closing lines, results,
box scores, schedule-derived rest or anything outside Sleeper and the model's own walk-forward fit):
- core: raw and minutes-capped projected scores, team projected minutes, rotation size, top-5
  minutes share, top-3 points share, each team's rotation overlap with its previous snapshot, and
  the v1.34 adjusted margin and total (themselves walk-forward);
- players: each team's top 10 players by projected minutes, their projected minutes and points;
- teams: home and away team indicators.

Models (hyperparameters fixed before the run, not tuned): v1.34 as published by the replay;
ridge on core; ridge on all; an MLP (one hidden layer of 16, L2 alpha 1.0, lbfgs, 5-seed
average) on core and on all. Each predicts margin and total; its win probability is
Phi(margin / s), with s chosen on the last 20% of its own training games by a model refitted on
the first 80%.

Comparisons: log loss, Brier, margin MAE and total MAE against v1.34, with 95% slate-bootstrap
intervals (negative is better). The DraftKings no-vig log loss on priced games is context only.

    pip install scikit-learn
    python research/nn_feature_replay.py --root .
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.special import ndtr

sys.path.insert(0, str(Path(__file__).resolve().parent))

from roster_weighting_replay import interval, pooled_observations  # noqa: E402

from sleeper_nba import matchup  # noqa: E402
from sleeper_nba import season as S  # noqa: E402
from sleeper_nba.common import dt, load_config  # noqa: E402
from sleeper_nba.storage import Ledger  # noqa: E402

OUTPUT = "research/output/nn_feature_replay_2026-27.json"
SEED_PLAYERS = "research/inputs/sleeper_first_players_2026-27_2026-12-08.csv"
MIN_TRAIN = 100
TOP_PLAYERS = 10
SEEDS = 5
SCALES = np.arange(6.0, 30.01, 0.25)


def player_points(records, root):
    """(game_id, snapshot instant) -> team -> player id -> (minutes, points)."""
    out = defaultdict(lambda: defaultdict(dict))
    with (Path(root) / SEED_PLAYERS).open(newline="") as handle:
        for row in csv.DictReader(handle):
            key = (row["game_id"], dt(row["snapshot_utc"]))
            out[key][matchup.team(row["team"])][row["sleeper_id"]] = (
                float(row["minutes"]),
                float(row["pts"]),
            )
    for f in records:
        if f["kind"] != "forecast":
            continue
        key = (f["game"]["game_id"], dt(f["captured_at"]))
        if key in out:
            continue
        for p in f["raw"].get("players", []):
            if p.get("projection_status", "projected") == "projected" and (p.get("minutes") or 0) > 0:
                out[key][matchup.team(p["team"])][str(p["player_id"])] = (
                    float(p["minutes"]),
                    float(p["points"] or 0),
                )
    return out


def overlap(previous, current):
    if not previous:
        return 1.0
    return sum(min(m, current.get(p, 0.0)) for p, m in previous.items()) / sum(previous.values())


def features(obs, rows, players):
    teams = sorted({o["home"] for o in obs} | {o["away"] for o in obs})
    last_roster, out = {}, []
    by_id = {r["game_id"]: r for r in rows}
    for o in sorted(obs, key=lambda o: (dt(o["snapshot_utc"]), o["game_id"])):
        snap = players.get((o["game_id"], dt(o["snapshot_utc"])))
        if snap is None:
            raise SystemExit(f"No player points for {o['game_id']} at {o['snapshot_utc']}")
        core, block = [], []
        for side in ("home", "away"):
            code = o[side]
            plist = sorted(snap[code].values(), key=lambda x: (-x[0], -x[1]))
            minutes = np.array([m for m, _ in plist])
            points = np.array([p for _, p in plist])
            # The pooled observations already carry the v1.32 capped score; the raw projection is
            # recovered by undoing the recorded scale (never above 1, so never zero).
            capped = o[f"projected_{side}_score"]
            proj = capped / o.get(f"{side}_minutes_scale", 1.0)
            roster = {pid: m for pid, (m, _) in snap[code].items()}
            core += [
                proj,
                capped,
                minutes.sum(),
                len(plist),
                minutes[:5].sum() / minutes.sum(),
                np.sort(points)[::-1][:3].sum() / max(points.sum(), 1e-9),
                overlap(last_roster.get(code), roster),
            ]
            last_roster[code] = roster
            pad = TOP_PLAYERS - len(plist)
            block += list(minutes[:TOP_PLAYERS]) + [0.0] * max(pad, 0)
            block += list(points[:TOP_PLAYERS]) + [0.0] * max(pad, 0)
        r = by_id[o["game_id"]]
        core += [r["margin"], r["total"]]
        onehot = [1.0 if t == o["home"] else 0.0 for t in teams] + [
            1.0 if t == o["away"] else 0.0 for t in teams
        ]
        out.append((o["game_id"], core, block, onehot))
    return {g: (np.array(c), np.array(b), np.array(h)) for g, c, b, h in out}


def make_models():
    from sklearn.linear_model import Ridge
    from sklearn.neural_network import MLPRegressor
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    class Average:
        def __init__(self, factory):
            self.factory = factory

        def fit(self, x, y):
            self.mu, self.sd = y.mean(0), y.std(0)
            self.members = [self.factory(s).fit(x, (y - self.mu) / self.sd) for s in range(SEEDS)]
            return self

        def predict(self, x):
            return np.mean([m.predict(x) for m in self.members], axis=0) * self.sd + self.mu

    def mlp(seed):
        return make_pipeline(
            StandardScaler(),
            MLPRegressor(
                hidden_layer_sizes=(16,), alpha=1.0, solver="lbfgs", max_iter=2000, random_state=seed
            ),
        )

    return {
        "ridge_core": ("core", lambda: make_pipeline(StandardScaler(), Ridge(alpha=10.0))),
        "ridge_all": ("all", lambda: make_pipeline(StandardScaler(), Ridge(alpha=10.0))),
        "mlp_core": ("core", lambda: Average(mlp)),
        "mlp_all": ("all", lambda: Average(mlp)),
    }


def best_scale(margin, won):
    p = np.clip(ndtr(margin[:, None] / SCALES[None, :]), 1e-12, 1 - 1e-12)
    loss = -np.where(won[:, None], np.log(p), np.log(1 - p)).mean(0)
    return float(SCALES[loss.argmin()])


def no_vig_home(ml):
    if not ml or ml.get("home") is None or ml.get("away") is None:
        return None
    implied = [100 / (v + 100) if v > 0 else -v / (-v + 100) for v in (ml["home"], ml["away"])]
    return implied[0] / sum(implied)


def score(p, margin, total, rows):
    actual = np.array([r["actual_margin"] for r in rows])
    won = actual > 0
    p = np.clip(p, 1e-12, 1 - 1e-12)
    return {
        "log_loss": -np.where(won, np.log(p), np.log(1 - p)),
        "brier": (p - won) ** 2,
        "margin_mae": np.abs(actual - margin),
        "total_mae": np.abs(np.array([r["actual_total"] for r in rows]) - total),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    root = Path(args.root)
    records = Ledger(root).records()
    config = load_config(root)
    obs = pooled_observations(records, root, config)
    rows = S.replay_rows(obs, config)
    feats = features(obs, rows, player_points(records, root))
    sets = {
        "core": lambda g: feats[g][0],
        "all": lambda g: np.concatenate(feats[g]),
    }
    models = make_models()
    preds = {name: {} for name in models}
    cutoffs = sorted({S._noon_cutoff(dt(o["snapshot_utc"])) for o in obs})
    snap_of = {o["game_id"]: dt(o["snapshot_utc"]) for o in obs}
    train_sizes = {}
    for cutoff in cutoffs:
        target = [r for r in rows if S._noon_cutoff(snap_of[r["game_id"]]) == cutoff]
        train = sorted(
            (r for r in rows if dt(r["available_at"]) <= cutoff and dt(r["tip_utc"]) <= cutoff),
            key=lambda r: (dt(r["available_at"]), r["game_id"]),
        )
        if len(train) < MIN_TRAIN or not target:
            continue
        train_sizes[cutoff.isoformat()] = len(train)
        y = np.array([[r["actual_margin"], r["actual_total"]] for r in train], float)
        split = int(len(train) * 0.8)
        for name, (fset, factory) in models.items():
            x = np.array([sets[fset](r["game_id"]) for r in train])
            xt = np.array([sets[fset](r["game_id"]) for r in target])
            held = factory().fit(x[:split], y[:split]).predict(x[split:])[:, 0]
            scale = best_scale(held, y[split:, 0] > 0)
            out = factory().fit(x, y).predict(xt)
            for r, (m, t) in zip(target, out):
                preds[name][r["game_id"]] = (float(ndtr(m / scale)), float(m), float(t), scale)
    scored = [r for r in rows if all(r["game_id"] in preds[n] for n in models)]
    slates = np.array([r["slate_date"] for r in scored])
    base = score(
        np.array([r["wp_home"] for r in scored]),
        np.array([r["margin"] for r in scored]),
        np.array([r["total"] for r in scored]),
        scored,
    )
    rng = np.random.default_rng(1210)
    everything = np.ones(len(scored), bool)
    result = {
        "generated_for": "experimental neural network on Sleeper matchup data points (owner request, "
        "10 December 2026); retrospective research on previously inspected games, not adopted",
        "methodology": config["methodology"],
        "games_scored": len(scored),
        "slates_scored": len(set(slates)),
        "first_slate_scored": min(slates.tolist()),
        "minimum_training_games": MIN_TRAIN,
        "training_games_by_cutoff": train_sizes,
        "v1_34": {k: float(v.mean()) for k, v in base.items()},
        "models": {},
    }
    for name in models:
        p, m, t, s = (np.array(v) for v in zip(*(preds[name][r["game_id"]] for r in scored)))
        sc = score(p, m, t, scored)
        result["models"][name] = {
            "features": models[name][0],
            "mean": {k: float(v.mean()) for k, v in sc.items()},
            "vs_v1_34": {k: interval(sc[k] - base[k], everything, slates, rng) for k in sc},
            "winners_agree_with_v1_34": float(np.mean(np.sign(m) == np.sign([r["margin"] for r in scored]))),
            "scale_range": [float(s.min()), float(s.max())],
        }
    priced = [(i, no_vig_home(r.get("ml"))) for i, r in enumerate(scored)]
    priced = [(i, q) for i, q in priced if q is not None]
    idx = np.array([i for i, _ in priced])
    market = score(
        np.array([q for _, q in priced]), np.zeros(len(idx)), np.zeros(len(idx)), [scored[i] for i in idx]
    )
    result["market_context"] = {
        "priced_games": len(idx),
        "draftkings_no_vig_log_loss": float(market["log_loss"].mean()),
        "v1_34_log_loss_same_games": float(base["log_loss"][idx].mean()),
        **{
            f"{name}_log_loss_same_games": float(
                score(
                    np.array([preds[name][scored[i]["game_id"]][0] for i in idx]),
                    np.zeros(len(idx)),
                    np.zeros(len(idx)),
                    [scored[i] for i in idx],
                )["log_loss"].mean()
            )
            for name in models
        },
    }
    (root / OUTPUT).write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
