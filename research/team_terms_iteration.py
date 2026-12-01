"""Walk-forward test of iterations on the v1.33 team offense/defense terms.

Every game of the current season with a game-day snapshot (seed, backfill and every native
tag, minutes-capped as in v1.32) is scored from a fit built at the noon-UTC cutoff before its
snapshot, from results usable by then, exactly as the season replay does. The current
setting (defense 20 / offense 20 applied, 25-day half-life, global and venue prior 100) is the
baseline. Variants change one thing at a time:

* priors: defense and offense prior strength;
* decay: calendar half-life;
* application: team terms applied to the margin only (total keeps raw + global), to the
  total only, or the offense term at half weight;
* global: the strength of the league-wide total bias prior;
* history: native snapshots only (no seed or backfill);
* controls: raw Sleeper, global+venue only, defense only (v1.24 style).

Win probability uses the fixed v1.33 starting scale a = 13.3 so only the point model is
compared. Paired differences against the baseline use a slate-clustered bootstrap, on all
games and on the later half of the season (fits with more history).

Retrospective research on previously inspected data: many variants on one season, so the
best one is selected with optimism. It writes no ledger record, creates no forecast,
selection or grade, and is never native forward evidence. Any change would need an owner
decision and a new prospective version.

    python research/team_terms_iteration.py --root .
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
from scipy.special import ndtr

from sleeper_nba import matchup
from sleeper_nba import season as S
from sleeper_nba.common import ET, digest, dt, iso, load_config
from sleeper_nba.storage import Ledger

OUTPUT = "research/output/team_terms_iteration_2026-27.json"
STUDY_TAG = "team_terms_iteration_study"  # Matches no forecast, so every native tag replays.
NONE = 1e12
WP_SCALE = 13.3
BASELINE = "current: def 20 / off 20, hl 25"


def training(obs, cutoff, native_only=False):
    out = []
    for x in obs:
        if native_only and x["provenance"] != "native":
            continue
        if dt(x["available_at"]) <= cutoff and dt(x["tip_utc"]) <= cutoff:
            home, away = S._scores_at(x, cutoff)
            if home != away:
                out.append({**x, "actual_home_score": home, "actual_away_score": away})
    return out


def run(obs, histories, cutoffs, settings, mode="both", offense_weight=1.0, defense=True):
    """Corrected margins and totals; `mode` says where the team terms are applied."""
    fits, margin, total = {}, [], []
    for o, cutoff in zip(obs, cutoffs, strict=True):
        if cutoff not in fits:
            fits[cutoff] = matchup.fit(histories[cutoff], settings, iso(cutoff))["params"]
        p = fits[cutoff]
        d = p["defense"] if defense else dict.fromkeys(p["defense"], 0.0)
        f = {t: offense_weight * v for t, v in p["offense_control"].items()}
        team_h, team_a = d[o["away"]] + f[o["home"]], d[o["home"]] + f[o["away"]]
        base_h, base_a = p["global"] + 0.5 * p["venue"], p["global"] - 0.5 * p["venue"]
        raw_h, raw_a = o["projected_home_score"], o["projected_away_score"]
        in_margin = mode in ("both", "margin")
        in_total = mode in ("both", "total")
        margin.append(raw_h - raw_a + base_h - base_a + (team_h - team_a if in_margin else 0.0))
        total.append(raw_h + raw_a + base_h + base_a + (team_h + team_a if in_total else 0.0))
    return np.array(margin), np.array(total)


def score(obs, margin, total):
    actual_m = np.array([o["actual_home_score"] - o["actual_away_score"] for o in obs])
    actual_t = np.array([o["actual_home_score"] + o["actual_away_score"] for o in obs])
    p = np.clip(ndtr(margin / WP_SCALE), 1e-12, 1 - 1e-12)
    won = actual_m > 0
    log_loss = -np.where(won, np.log(p), np.log1p(-p))
    losses = {
        "margin": abs(actual_m - margin),
        "total": abs(actual_t - total),
        "log_loss": log_loss,
        "correct": ((margin > 0) == won).astype(float),
    }
    return losses


def summary(losses, mask):
    return {
        "margin_mae": float(losses["margin"][mask].mean()),
        "total_mae": float(losses["total"][mask].mean()),
        "log_loss": float(losses["log_loss"][mask].mean()),
        "accuracy": float(losses["correct"][mask].mean()),
    }


def paired(a, b, slates, rng, draws=2000):
    diff = a - b
    groups = [np.flatnonzero(slates == s) for s in sorted(set(slates))]
    samples = [
        np.mean(np.concatenate([diff[groups[j]] for j in rng.integers(0, len(groups), len(groups))]))
        for _ in range(draws)
    ]
    return {"mean": float(diff.mean()), "ci95": [float(x) for x in np.quantile(samples, [0.025, 0.975])]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path.cwd())
    root = parser.parse_args(argv).root.resolve()
    config = load_config(root)
    records = Ledger(root).records()
    season = max(matchup.season_of(r["game"]) for r in records if r["kind"] in ("forecast", "schedule"))
    study = {**config, "methodology": STUDY_TAG}
    obs = sorted(
        S.replay_observations(records, root, study, season), key=lambda o: (dt(o["tip_utc"]), o["game_id"])
    )
    cutoffs = [S._noon_cutoff(dt(o["snapshot_utc"])) for o in obs]
    histories = {c: training(obs, c) for c in sorted(set(cutoffs))}
    native_histories = {c: training(obs, c, native_only=True) for c in sorted(set(cutoffs))}
    slates = np.array([dt(o["tip_utc"]).astimezone(ET).date().isoformat() for o in obs])
    ordered_slates = sorted(set(slates))
    late = slates >= ordered_slates[len(ordered_slates) // 2]
    every = np.ones(len(obs), bool)
    base = {**config["matchup"], "coefficient_bound": float("inf")}

    variants = {}

    def add(name, margin, total):
        variants[name] = score(obs, margin, total)

    raw_m = np.array([o["projected_home_score"] - o["projected_away_score"] for o in obs])
    raw_t = np.array([o["projected_home_score"] + o["projected_away_score"] for o in obs])
    add("raw Sleeper (capped)", raw_m, raw_t)
    add(
        "global+venue only",
        *run(obs, histories, cutoffs, {**base, "defense_prior": NONE, "offense_prior": NONE}),
    )
    add(BASELINE, *run(obs, histories, cutoffs, base))
    add("defense only applied (v1.24 style, def 20)", *run(obs, histories, cutoffs, base, offense_weight=0.0))
    for dp in [10.0, 20.0, 40.0, 80.0, 160.0]:
        for op in [10.0, 20.0, 40.0, 80.0, 160.0]:
            if (dp, op) == (20.0, 20.0):
                continue
            add(
                f"priors: def {dp:g} / off {op:g}",
                *run(obs, histories, cutoffs, {**base, "defense_prior": dp, "offense_prior": op}),
            )
    for hl in [10.0, 15.0, 40.0, 60.0, 1e9]:
        label = "none" if hl == 1e9 else f"{hl:g}"
        add(f"decay: half-life {label}", *run(obs, histories, cutoffs, {**base, "half_life_days": hl}))
    add("apply: team terms to margin only", *run(obs, histories, cutoffs, base, mode="margin"))
    add("apply: team terms to total only", *run(obs, histories, cutoffs, base, mode="total"))
    add("apply: offense at half weight", *run(obs, histories, cutoffs, base, offense_weight=0.5))
    for gp in [10.0, 30.0, 300.0, NONE]:
        label = "none (fixed 0)" if gp == NONE else f"{gp:g}"
        add(f"global prior {label}", *run(obs, histories, cutoffs, {**base, "global_prior": gp}))
    add("history: native only", *run(obs, native_histories, cutoffs, base))
    add(
        "combo: def 40 / off 40, margin only",
        *run(obs, histories, cutoffs, {**base, "defense_prior": 40.0, "offense_prior": 40.0}, mode="margin"),
    )

    rng = np.random.default_rng(2027)
    b = variants[BASELINE]
    table = {}
    for name, losses in variants.items():
        row = {"all": summary(losses, every), "later_half": summary(losses, late)}
        if name != BASELINE:
            row["versus_baseline"] = {
                k: {
                    "all": paired(losses[k], b[k], slates, rng),
                    "later_half": paired(losses[k][late], b[k][late], slates[late], rng),
                }
                for k in ("margin", "total", "log_loss")
            }
        table[name] = row
    report = {
        "generated_for": "team offense/defense iteration study (owner request, 1 December 2026); "
        "retrospective and previously inspected",
        "season": season,
        "games": len(obs),
        "native_games": int(sum(o["provenance"] == "native" for o in obs)),
        "slates": len(ordered_slates),
        "later_half_from": ordered_slates[len(ordered_slates) // 2],
        "later_half_games": int(late.sum()),
        "wp_scale": WP_SCALE,
        "ledger_records_sha256": digest(sorted(r["id"] for r in records)),
        "baseline": BASELINE,
        "variants": table,
        "limitations": [
            "One season, inspected before the study; about 40 variants compared, so the best is optimistic.",
            "Seed and backfill results use the assumed next-day 12:00 UTC availability.",
            "Point accuracy and log loss only; no betting-profit search was performed.",
        ],
    }
    path = root / OUTPUT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: report[k] for k in ("games", "native_games", "slates", "later_half_games")}))
    print(
        f"{'variant':46} {'mMAE':>6} {'tMAE':>6} {'LL':>6} {'acc':>5} | late {'mMAE':>6} {'tMAE':>6} {'LL':>6}"
    )
    for name, row in sorted(table.items(), key=lambda kv: kv[1]["all"]["log_loss"]):
        a, z = row["all"], row["later_half"]
        print(
            f"{name:46} {a['margin_mae']:6.2f} {a['total_mae']:6.2f} {a['log_loss']:6.4f} {a['accuracy']:5.3f} |"
            f"      {z['margin_mae']:6.2f} {z['total_mae']:6.2f} {z['log_loss']:6.4f}"
        )


if __name__ == "__main__":
    main()
