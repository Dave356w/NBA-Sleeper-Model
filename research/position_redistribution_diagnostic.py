"""Does Sleeper hand an unavailable player's minutes to teammates at his position? (diagnostic)

Owner request, 9 December 2026. Research only: nothing here writes a ledger record or changes a
forecast, selection, grade or the public record. Nothing here is imported by the model package.

An event is one player leaving a team's projection between two Sleeper snapshots of that team: at
least `LEAVER_MIN` projected minutes before and at most 1 after (or absent). Only events with exactly
one leaver and no entrant (a teammate going from at most 1 to at least `ENTRANT_MIN` minutes) are
used, so the freed minutes have one source. Each teammate's change in projected minutes is its share
of the redistribution. Positions are Sleeper's primary `position` grouped G (PG, SG), F (SF, PF), C.

Two event sources:

* within_game: consecutive native captures of the same game (forecasts and snapshot candidates in
  the ledger, usually the first snapshot and the lock, hours apart). Positions come from each raw row.
* across_games: consecutive games of the same team in the pinned season file of first snapshots
  (`research/inputs/sleeper_first_players_2026-27_2026-12-08.csv`), positions from the pinned
  `sleeper_positions_2026-12-08.json`. This adds rotation changes unrelated to the leaver, so it is
  noisier but larger.

The position-blind benchmark is redistribution in proportion to teammates' earlier projected
minutes. Statistics (95% intervals: bootstrap over Eastern slates of the later snapshot):

1. same_share: pooled share of the net minutes gained by teammates that went to the leaver's
   group, against the benchmark share (same-group teammates' share of earlier minutes).
2. rate_ratio: minutes gained per earlier minute by same-group teammates divided by the same for
   other-group teammates. 1 means position-blind proportional redistribution.
3. permutation: same_share against 5,000 shuffles of group labels among each event's teammates.
4. top_gainer: how often the teammate gaining the most minutes shares the leaver's group, against
   the same rate under shuffled labels.

Sensitivity: `overlap` counts a teammate as same position when his Sleeper fantasy positions
overlap the leaver's (e.g. a SF/PF and a PF/C).

    python research/position_redistribution_diagnostic.py --root .
"""

from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
from pathlib import Path

import numpy as np

from sleeper_nba.common import ET, dt, team
from sleeper_nba.storage import Ledger

OUTPUT = "research/output/position_redistribution_diagnostic_2026-27.json"
SEASON_FILE = "research/inputs/sleeper_first_players_2026-27_2026-12-08.csv"
POSITION_FILE = "research/inputs/sleeper_positions_2026-12-08.json"
POSITION_GROUP = {"PG": "G", "SG": "G", "SF": "F", "PF": "F", "C": "C"}
LEAVER_MIN = 10.0
ENTRANT_MIN = 10.0
GONE = 1.0
MIN_FREED = 5.0  # net teammate gain needed for an event to count
BOOT = 2000
PERM = 5000


def group_of(position):
    return POSITION_GROUP.get(position or "", "U")


def native_snapshots(records):
    """(game_id, team) -> [(captured_at, slate, {pid: player})] from native ledger captures."""
    seen = set()
    out = collections.defaultdict(list)
    for r in records:
        if r["kind"] == "forecast":
            if r.get("provenance") != "native":
                continue
            rows = r["raw"].get("raw_rows", [])
        elif r["kind"] == "snapshot_candidate":
            rows = r.get("raw_rows") or []
        else:
            continue
        game = r["game"]
        key = (game["game_id"], r["captured_at"])
        if key in seen or not rows:
            continue
        seen.add(key)
        slate = dt(game["tip_utc"]).astimezone(ET).date().isoformat()
        teams = collections.defaultdict(dict)
        for row in rows:
            stats = row.get("stats") or {}
            player = row.get("player") or {}
            if "sp" not in stats:
                continue
            code = team(row.get("team") or player.get("team"))
            if code not in (game["home"], game["away"]):
                continue
            teams[code][str(row["player_id"])] = {
                "name": f"{player.get('first_name', '')} {player.get('last_name', '')}".strip(),
                "minutes": float(stats["sp"]) / 60,
                "group": group_of(player.get("position")),
                "positions": set(player.get("fantasy_positions") or [player.get("position")]),
            }
        for code, players in teams.items():
            out[(game["game_id"], code)].append((dt(r["captured_at"]), slate, players))
    for v in out.values():
        v.sort(key=lambda x: x[0])
    return out


def season_snapshots(path, positions):
    """team -> [(tip, slate, {pid: player})] from the pinned season file of first snapshots."""
    games = collections.defaultdict(dict)
    with open(path, newline="") as handle:
        for r in csv.DictReader(handle):
            info = positions.get(r["sleeper_id"], {})
            key = (team(r["team"]), r["game_id"])
            games[key][r["sleeper_id"]] = {
                "name": r["name"],
                "minutes": float(r["minutes"]),
                "group": group_of(info.get("position")),
                "positions": set(info.get("fantasy_positions") or [info.get("position")]),
                "tip": dt(r["tip_utc"]),
            }
    out = collections.defaultdict(list)
    for (code, _), players in games.items():
        tip = next(iter(players.values()))["tip"]
        out[code].append((tip, tip.astimezone(ET).date().isoformat(), players))
    for v in out.values():
        v.sort(key=lambda x: x[0])
    return out


def event(before, after, slate, label):
    ids = set(before) | set(after)
    m0 = {p: before.get(p, {}).get("minutes", 0.0) for p in ids}
    m1 = {p: after.get(p, {}).get("minutes", 0.0) for p in ids}
    leavers = [p for p in ids if m0[p] >= LEAVER_MIN and m1[p] <= GONE]
    entrants = [p for p in ids if m0[p] <= GONE and m1[p] >= ENTRANT_MIN]
    if len(leavers) != 1 or entrants:
        return None
    (lv,) = leavers
    info = before[lv]
    if info["group"] == "U":
        return None
    mates = []
    for p in ids - {lv}:
        meta = after.get(p) or before.get(p)
        if meta["group"] == "U":
            return None
        mates.append(
            {
                "m0": m0[p],
                "gain": m1[p] - m0[p],
                "group": meta["group"],
                "same": meta["group"] == info["group"],
                "overlap": bool(meta["positions"] & info["positions"]),
            }
        )
    freed = sum(m["gain"] for m in mates)
    if freed < MIN_FREED:
        return None
    return {
        "label": label,
        "slate": slate,
        "leaver": info["name"],
        "leaver_group": info["group"],
        "leaver_minutes": m0[lv],
        "freed": freed,
        "mates": mates,
    }


def within_game_events(records):
    events = []
    for (game_id, code), snaps in native_snapshots(records).items():
        for (_, _, a), (_, slate, b) in zip(snaps, snaps[1:]):
            e = event(a, b, slate, f"{game_id} {code}")
            if e:
                events.append(e)
    return events


def across_game_events(path, positions):
    events = []
    for code, snaps in season_snapshots(path, positions).items():
        for (_, _, a), (_, slate, b) in zip(snaps, snaps[1:]):
            e = event(a, b, slate, f"{code} {slate}")
            if e:
                events.append(e)
    return events


def stats(events, key):
    same_gain = sum(m["gain"] for e in events for m in e["mates"] if m[key])
    gain = sum(m["gain"] for e in events for m in e["mates"])
    same_m0 = sum(m["m0"] for e in events for m in e["mates"] if m[key])
    other_m0 = sum(m["m0"] for e in events for m in e["mates"] if not m[key])
    m0 = same_m0 + other_m0
    other_gain = gain - same_gain
    return {
        "same_share": same_gain / gain,
        "benchmark_share": same_m0 / m0,
        "excess_share": same_gain / gain - same_m0 / m0,
        "rate_ratio": (same_gain / same_m0) / (other_gain / other_m0) if other_gain > 0 else float("nan"),
    }


def boot(events, key, rng):
    slates = sorted({e["slate"] for e in events})
    by = collections.defaultdict(list)
    for e in events:
        by[e["slate"]].append(e)
    point = stats(events, key)
    draws = collections.defaultdict(list)
    for _ in range(BOOT):
        sample = [e for i in rng.choice(len(slates), len(slates)) for e in by[slates[i]]]
        for k, v in stats(sample, key).items():
            draws[k].append(v)
    return {
        k: {"estimate": float(v), "ci95": [float(x) for x in np.nanpercentile(draws[k], [2.5, 97.5])]}
        for k, v in point.items()
    }


def permutation(events, key, rng):
    """Shuffle same/other labels among each event's teammates; pooled same share and top-gainer rate."""
    gains = [np.array([m["gain"] for m in e["mates"]]) for e in events]
    labels = [np.array([m[key] for m in e["mates"]]) for e in events]
    total = sum(g.sum() for g in gains)
    tops = [int(np.argmax(g)) for g in gains]
    obs_share = sum(g[lab].sum() for g, lab in zip(gains, labels)) / total
    obs_top = float(np.mean([lab[t] for lab, t in zip(labels, tops)]))
    shares, top_rates = [], []
    for _ in range(PERM):
        s, t = 0.0, 0
        for g, lab, top in zip(gains, labels, tops):
            p = rng.permutation(lab)
            s += g[p].sum()
            t += p[top]
        shares.append(s / total)
        top_rates.append(t / len(events))
    shares, top_rates = np.array(shares), np.array(top_rates)
    return {
        "same_share": obs_share,
        "shuffled_mean": float(shares.mean()),
        "p_one_sided": float((1 + (shares >= obs_share).sum()) / (1 + PERM)),
        "top_gainer_same_rate": obs_top,
        "top_gainer_shuffled_mean": float(top_rates.mean()),
        "top_gainer_p_one_sided": float((1 + (top_rates >= obs_top).sum()) / (1 + PERM)),
    }


def by_group(events, rng):
    out = {}
    for g in ("G", "F", "C"):
        sub = [e for e in events if e["leaver_group"] == g]
        if len(sub) >= 10 and len({e["slate"] for e in sub}) >= 5:
            out[g] = {"events": len(sub), **boot(sub, "same", rng)}
        else:
            out[g] = {"events": len(sub)}
    return out


def summarize(events, rng):
    return {
        "events": len(events),
        "slates": len({e["slate"] for e in events}),
        "leaver_minutes_mean": float(np.mean([e["leaver_minutes"] for e in events])),
        "freed_to_leaver_minutes": float(
            sum(e["freed"] for e in events) / sum(e["leaver_minutes"] for e in events)
        ),
        "leaver_groups": dict(collections.Counter(e["leaver_group"] for e in events)),
        "primary_group": {**boot(events, "same", rng), "permutation": permutation(events, "same", rng)},
        "fantasy_position_overlap": {
            **boot(events, "overlap", rng),
            "permutation": permutation(events, "overlap", rng),
        },
        "by_leaver_group": by_group(events, rng),
    }


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".")
    parser.add_argument("--season-file", default=SEASON_FILE)
    parser.add_argument("--positions", default=POSITION_FILE)
    args = parser.parse_args(argv)
    root = Path(args.root)
    records = Ledger(root).records()
    positions = json.loads(Path(args.positions).read_text())
    rng = np.random.default_rng(1209)
    result = {
        "generated_for": "position redistribution diagnostic (owner request, 9 December 2026); research only",
        "inputs": {
            "ledger_records": len(records),
            "season_file": args.season_file,
            "season_file_sha256": sha(args.season_file),
            "positions_file": args.positions,
            "positions_file_sha256": sha(args.positions),
        },
        "rules": {
            "leaver_min_minutes": LEAVER_MIN,
            "gone_max_minutes": GONE,
            "entrant_min_minutes": ENTRANT_MIN,
            "min_net_teammate_gain": MIN_FREED,
            "bootstrap": BOOT,
            "permutations": PERM,
        },
        "within_game": summarize(within_game_events(records), rng),
        "across_games": summarize(across_game_events(args.season_file, positions), rng),
    }
    (root / OUTPUT).write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
