"""Build the hash-pinned player minutes of the seed and backfill snapshots (roster weighting).

    python research/build_seed_rosters.py [--players research/inputs/sleeper_first_players_2026-27_2026-12-08.csv]

Roster-similarity weighting of the team fit (`matchup.roster_weighting`, implemented 9 December
2026, not active) compares each history game's Sleeper projected rotation with each team's current
one. The legacy seed and the outage backfill keep only team totals, so their per-player projected
minutes come from the pinned extract of nba-matchups' archived first snapshots
(`data/nba_sleeper.csv`, kind `first`), the same source as the seed and `seed_team_minutes`.

For every seed and backfill observation, each team's player points must reproduce the pinned
projected score and its player minutes the pinned team minutes, or nothing is written. Nothing
here writes a forecast, selection, grade or ledger record.
"""

from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sleeper_nba.common import digest, dt, iso, load_config, team  # noqa: E402

OUT = "data/calibration_seeds/seed_rosters_2026-27.json"
PLAYERS = "research/inputs/sleeper_first_players_2026-27_2026-12-08.csv"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--players", default=PLAYERS)
    parser.add_argument("--out", default=OUT)
    args = parser.parse_args(argv)
    config = load_config(ROOT)
    settings = config["matchup"]
    source = ROOT / args.players
    snapshots = collections.defaultdict(list)
    with open(source, newline="") as handle:
        for r in csv.DictReader(handle):
            snapshots[(r["game_id"], dt(r["snapshot_utc"]))].append(r)
    team_minutes = json.loads((ROOT / settings["seed_minutes"]["file"]).read_text())
    pinned_minutes = {
        (r["game_id"], iso(dt(r["snapshot_utc"]))): r["team_minutes"] for r in team_minutes["rows"]
    }

    files = [settings["seed_file"]] + [e["file"] for e in settings.get("backfill_files", [])]
    rows, covered = [], {}
    for name in files:
        seed = json.loads((ROOT / name).read_text())
        covered[name] = seed["sha256"]
        for o in seed["observations"]:
            players = snapshots.get((o["game_id"], dt(o["snapshot_utc"])))
            if not players:
                raise SystemExit(f"{o['game_id']}: no source snapshot at {o['snapshot_utc']}")
            rosters = {}
            for side in ("home", "away"):
                code = o[side]
                own = [r for r in players if team(r["team"]) == code]
                points = sum(float(r["pts"] or 0) for r in own)
                minutes = sum(float(r["minutes"]) for r in own)
                if abs(points - o[f"projected_{side}_score"]) > 0.05:
                    raise SystemExit(f"{o['game_id']} {code}: source points do not reproduce the seed")
                expected = pinned_minutes[(o["game_id"], iso(dt(o["snapshot_utc"])))][code]
                if abs(minutes - expected) > 0.01:
                    raise SystemExit(
                        f"{o['game_id']} {code}: source minutes do not reproduce the pinned minutes"
                    )
                rosters[code] = {r["sleeper_id"]: float(r["minutes"]) for r in own if float(r["minutes"]) > 0}
            rows.append({"game_id": o["game_id"], "snapshot_utc": o["snapshot_utc"], "rosters": rosters})
    body = {
        "schema_version": 1,
        "provenance": "seed-rosters",
        "purpose": "Sleeper projected minutes per player of the pinned seed and backfill snapshots, for "
        "roster-similarity weighting of the team fit (matchup.roster_weighting). Team-fit input only; "
        "never a forecast, selection, grade or ledger record.",
        "created_at": iso(datetime.now(UTC)),
        "source_repository": "Dave356w/nba-matchups",
        "source_file": "data/nba_sleeper.csv (kind first), extract " + args.players,
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "covers": covered,
        "team_minutes_sha256": team_minutes["sha256"],
        "rows": sorted(rows, key=lambda r: (r["snapshot_utc"], r["game_id"])),
    }
    out = ROOT / args.out
    out.write_text(json.dumps({**body, "sha256": digest(body)}, indent=1) + "\n")
    print(json.dumps({"rows": len(rows), "sha256": digest(body), "out": str(out)}))


if __name__ == "__main__":
    main()
