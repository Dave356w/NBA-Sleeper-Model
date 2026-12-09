"""Roster-similarity weighting of the team fit, replayed through the production code (research only).

Owner request, 9 December 2026; the evidence for v1.34, which adopted the rule the same day. Nothing
here writes a ledger record or changes a forecast, selection, grade or the public record. The baseline
is the v1.33 configuration as frozen (tag `sleeper_only_v1_33`, no `roster_weighting`); the variant is
the same configuration with the v1.34 key, so both pool the same live v1.33 forecasts.

Games: the pooled v1.33 season record (season replay plus live first-stage v1.33 forecasts), minutes
capped as in v1.32, each scored walk-forward by `season.replay_rows` with its confidence scale. The
variant turns on `matchup.roster_weighting` (method `projected_minutes_overlap_v1`, exponent 2,
pinned seed rosters): every history team-game is weighted by sim(scorer)^2 * sim(defender)^2, where
sim is the share of the past snapshot's Sleeper projected minutes held by players in each team's
latest projected rotation known at the scored game's snapshot.

Comparisons (95% slate-bootstrap intervals; negative is better):
- against production v1.33;
- against controls that only raise the offense and defense priors (x1.5, x2, x3), because roster
  weights also shrink the team terms; the control closest in how far it moves margins is the fair one;
- by season half and by replayed vs live games.

    python research/roster_weighting_replay.py --root .
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path

import numpy as np

from sleeper_nba import matchup
from sleeper_nba import season as S
from sleeper_nba.common import dt, load_config
from sleeper_nba.storage import Ledger

OUTPUT = "research/output/roster_weighting_replay_2026-27.json"
SEED_ROSTERS = "data/calibration_seeds/seed_rosters_2026-27.json"
BOOT = 2000
CONTROLS = (1.5, 2.0, 3.0)


STUDY_TAG = "sleeper_only_v1_33"


def frozen_v1_33(config):
    out = copy.deepcopy(config)
    out["methodology"] = STUDY_TAG
    out["matchup"].pop("roster_weighting", None)
    return out


def weighted_config(config, root, exponent=2.0):
    sha = json.loads((Path(root) / SEED_ROSTERS).read_text())["sha256"]
    out = copy.deepcopy(config)
    out["matchup"]["roster_weighting"] = {
        "method": matchup.ROSTER_METHOD,
        "exponent": exponent,
        "seed_rosters": {"file": SEED_ROSTERS, "sha256": sha},
    }
    return out


def prior_config(config, factor):
    out = copy.deepcopy(config)
    out["matchup"]["offense_prior"] *= factor
    out["matchup"]["defense_prior"] *= factor
    return out


def pooled_observations(records, root, config):
    """Replay observations plus the live first-stage forecasts of the current tag, with rosters."""
    season = max(matchup.season_of(r["game"]) for r in records if r["kind"] in ("forecast", "schedule"))
    obs, _ = S._replay(records, root, config, season)
    live = {r["game_id"]: r for r in S.live_rows(records, config, season)}
    obs = [o for o in obs if o["game_id"] not in live]
    revisions = S._result_revisions(records)
    settings = config["matchup"]
    for f in records:
        if not (f["kind"] == "forecast" and f["stage"] == "first" and f.get("provenance") == "native"):
            continue
        if S._method(f) != config["methodology"] or f["game"]["game_id"] not in live:
            continue
        row = live[f["game"]["game_id"]]
        o = {
            **{k: row[k] for k in ("game_id", "home", "away", "tip_utc", "available_at")},
            "snapshot_utc": f["captured_at"],
            "projected_home_score": f["raw"]["home_score"],
            "projected_away_score": f["raw"]["away_score"],
            "actual_home_score": row["actual_home_score"],
            "actual_away_score": row["actual_away_score"],
            "revisions": [
                (r["verified_at"], r["home_score"], r["away_score"])
                for r in revisions.get(f["instance_id"], [])
            ],
            "segment": "live",
            "snapshot_stage": "first",
            "provenance": "native",
            "markets": {k: row[k] for k in ("ml", "spread", "total_line")},
        }
        minutes = f["raw"].get("team_minutes", {})
        o = matchup.capped(o, minutes.get(o["home"]), minutes.get(o["away"]), settings)
        if matchup.roster_weighting(settings):
            o["rosters"] = matchup.team_rosters(f["raw"].get("players", []), (o["home"], o["away"]))
        obs.append(o)
    return sorted(obs, key=lambda o: (dt(o["snapshot_utc"]), o["game_id"]))


def scores(rows):
    margin = np.array([r["margin"] for r in rows])
    actual = np.array([r["actual_margin"] for r in rows])
    total = np.array([r["total"] for r in rows])
    actual_total = np.array([r["actual_total"] for r in rows])
    p = np.clip(np.array([r["wp_home"] for r in rows]), 1e-12, 1 - 1e-12)
    won = actual > 0
    return {
        "log_loss": -np.where(won, np.log(p), np.log(1 - p)),
        "margin_mae": np.abs(actual - margin),
        "total_mae": np.abs(actual_total - total),
        "margin": margin,
    }


def interval(diff, mask, slates, rng):
    idx = np.flatnonzero(mask)
    groups = {}
    for i in idx:
        groups.setdefault(slates[i], []).append(i)
    keys = sorted(groups)
    draws = []
    for _ in range(BOOT):
        pick = np.concatenate([groups[keys[j]] for j in rng.integers(0, len(keys), len(keys))])
        draws.append(diff[pick].mean())
    lo, hi = np.quantile(draws, [0.025, 0.975])
    return {"estimate": float(diff[idx].mean()), "ci95": [float(lo), float(hi)]}


def compare(a, b, mask, slates, rng):
    return {k: interval(a[k] - b[k], mask, slates, rng) for k in ("log_loss", "margin_mae", "total_mae")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    root = Path(args.root)
    records = Ledger(root).records()
    config = frozen_v1_33(load_config(root))
    weighted = weighted_config(config, root)
    base_obs = pooled_observations(records, root, config)
    weighted_obs = pooled_observations(records, root, weighted)
    base_rows = S.replay_rows(base_obs, config)
    weighted_rows = S.replay_rows(weighted_obs, weighted)
    if [r["game_id"] for r in base_rows] != [r["game_id"] for r in weighted_rows]:
        raise SystemExit("Replays cover different games")
    base, variant = scores(base_rows), scores(weighted_rows)
    controls = {k: scores(S.replay_rows(base_obs, prior_config(config, k))) for k in CONTROLS}
    slates = np.array([r["slate_date"] for r in base_rows])
    rng = np.random.default_rng(1209)
    everything = np.ones(len(slates), bool)
    shift = lambda s: float((s["margin"] - base["margin"]).std())  # noqa: E731
    nearest = min(controls, key=lambda k: abs(shift(controls[k]) - shift(variant)))
    segments = {
        "22 Oct - 15 Nov": slates < "2026-11-16",
        "16 Nov onward": slates >= "2026-11-16",
        "replayed games": np.array([r["segment"] != "live" for r in base_rows]),
        "live games": np.array([r["segment"] == "live" for r in base_rows]),
    }
    result = {
        "generated_for": "roster-similarity weighting through production code (owner request, 9 December "
        "2026); retrospective research on previously inspected games, not adopted",
        "methodology": config["methodology"],
        "variant": weighted["matchup"]["roster_weighting"],
        "games": len(base_rows),
        "slates": len(set(slates)),
        "production": {k: float(v.mean()) for k, v in base.items() if k != "margin"},
        "variant_vs_production": compare(variant, base, everything, slates, rng),
        "margin_shift_sd": {
            "variant": shift(variant),
            **{f"priors_x{k}": shift(c) for k, c in controls.items()},
        },
        "controls_vs_production": {
            f"priors_x{k}": compare(c, base, everything, slates, rng) for k, c in controls.items()
        },
        "equal_shrinkage_control": f"priors_x{nearest}",
        "variant_vs_equal_shrinkage_control": compare(variant, controls[nearest], everything, slates, rng),
        "segments": {
            name: {
                "games": int(mask.sum()),
                "vs_production": compare(variant, base, mask, slates, rng),
                "vs_equal_shrinkage_control": compare(variant, controls[nearest], mask, slates, rng),
            }
            for name, mask in segments.items()
        },
    }
    (root / OUTPUT).write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
