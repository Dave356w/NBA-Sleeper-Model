from __future__ import annotations

import copy
import json
from datetime import timedelta

import numpy as np
import pytest
from test_pipeline import FixtureHTTP

from sleeper_nba import matchup
from sleeper_nba.common import digest, dt, iso
from sleeper_nba.models import DEFAULTS, fit_parameters, training_observations
from sleeper_nba.pipeline import capture, validate
from sleeper_nba.storage import Ledger


def seed(root, config):
    return json.loads((root / config["matchup"]["seed_file"]).read_text())


def after_seed(root, config):
    data = seed(root, config)
    return max(dt(data["created_at"]), *(dt(o["verified_at"]) for o in data["observations"])) + timedelta(
        seconds=60
    )


def test_calendar_half_life_is_distinct_from_sample_shrinkage(config):
    observations = [{"tip_utc": "2026-11-01T12:00:00Z"}, {"tip_utc": "2026-11-26T12:00:00Z"}]
    weights = matchup.calendar_weights(observations, "2026-11-26T12:00:00Z", 25)
    assert weights.tolist() == [0.5, 1.0]
    with pytest.raises(ValueError, match="Future game"):
        matchup.calendar_weights(observations, "2026-11-25T12:00:00Z", 25)
    assert config["matchup"]["defense_prior"] == 20 and config["matchup"]["offense_prior"] == 20


def test_seed_is_first_only_known_before_use_and_hashed(root, config):
    at = after_seed(root, config)
    observations = matchup.seed_observations(root, config, "first", 2026, iso(at))
    assert len(observations) == 117
    assert not matchup.seed_observations(root, config, "lock", 2026, iso(at))
    assert not matchup.seed_observations(root, config, "first", 2025, iso(at))
    assert not matchup.seed_observations(root, config, "first", 2026, "2026-11-01T00:00:00Z")
    path = root / config["matchup"]["seed_file"]
    data = json.loads(path.read_text())
    data["observations"][0]["actual_home_score"] += 1
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="integrity"):
        matchup.seed_observations(root, config, "first", 2026, iso(at))


def test_shrinkage_centers_team_effects_and_changes_magnitude(root, config):
    at = iso(after_seed(root, config))
    observations = matchup.seed_observations(root, config, "first", 2026, at)
    fitted = matchup.fit(observations, config["matchup"], at)
    stronger = matchup.fit(observations, {**config["matchup"], "defense_prior": 80}, at)
    assert abs(sum(fitted["params"]["defense"].values())) < 1e-8
    assert abs(sum(fitted["params"]["offense_control"].values())) < 1e-8
    assert fitted["seed_count"] == 117 and fitted["native_count"] == 0
    assert np.linalg.norm(list(stronger["params"]["defense"].values())) < np.linalg.norm(
        list(fitted["params"]["defense"].values())
    )
    # Configurations frozen before v1.23 waited for 30 games.
    legacy = {**config["matchup"], "minimum_games": 30}
    assert matchup.fit(observations[:29], legacy, at)["status"] == "insufficient_history"
    assert set(matchup.fit(observations[:29], legacy, at)["params"]["defense"].values()) == {0.0}


def test_opponent_defense_is_applied_and_offense_control_is_not(game):
    params = {
        "global": -1.0,
        "venue": 2.0,
        "defense": dict.fromkeys(matchup.TEAMS_SORTED, 0),
        "offense_control": dict.fromkeys(matchup.TEAMS_SORTED, 100),
    }
    params["defense"]["NYK"] = -3
    params["defense"]["BOS"] = 2
    raw = {"home_score": 120, "away_score": 110, "margin": 10, "total": 230}
    scoring, adjustment = matchup.apply(raw, game, {"params": params})
    assert scoring == {"home_score": 117, "away_score": 110, "margin": 7, "total": 227}
    assert adjustment["home_opponent_defense"] == -3
    assert raw["margin"] == 10


def test_native_observation_replaces_seed_without_duplicate(root, config):
    at = after_seed(root, config)
    old = seed(root, config)["observations"][0]
    game = {
        "game_id": old["game_id"],
        "home": old["home"],
        "away": old["away"],
        "tip_utc": old["tip_utc"],
        "season": 2026,
    }
    forecast = {
        "id": "native-f",
        "kind": "forecast",
        "instance_id": "native-instance",
        "stage": "first",
        "provenance": "native",
        "game": game,
        "captured_at": old["snapshot_utc"],
        "raw": {"home_score": old["projected_home_score"], "away_score": old["projected_away_score"]},
    }
    result = {
        "id": "native-result",
        "kind": "result",
        "instance_id": "native-instance",
        "verified_at": iso(at),
        "home_score": old["actual_home_score"] + 1,
        "away_score": old["actual_away_score"],
    }
    obs = matchup.eligible_observations([forecast, result], root, config, "first", 2026, iso(at))
    assert len(obs) == 117
    assert next(r for r in obs if r["game_id"] == old["game_id"])["provenance"] == "native"
    result["verified_at"] = iso(at + timedelta(days=1))
    obs = matchup.eligible_observations([forecast, result], root, config, "first", 2026, iso(at))
    assert next(r for r in obs if r["game_id"] == old["game_id"])["provenance"] == "legacy-first"


def test_confidence_fits_only_new_method_frozen_corrected_targets():
    f = {
        "id": "f",
        "kind": "forecast",
        "instance_id": "g",
        "stage": "first",
        "provenance": "native",
        "captured_at": "2026-11-01T05:00:00Z",
        "game": {"game_id": "g", "tip_utc": "2026-11-01T23:00:00Z", "status": "pre"},
        "config": {"methodology": "sleeper_only_v1_20"},
        "raw": {"margin": 10, "total": 230},
        "variants": {"adaptive": {"scoring": {"margin": 6, "total": 226}}},
    }
    r = {
        "id": "r",
        "kind": "result",
        "instance_id": "g",
        "verified_at": "2026-11-02T03:00:00Z",
        "home_score": 120,
        "away_score": 110,
    }
    observations = training_observations([f, r], "first", "2026-11-02T04:00:00Z", "sleeper_only_v1_20")
    assert observations[0]["margin"] == 6
    assert observations[0]["ats_residual"] == observations[0]["totals_residual"] == 4
    assert not training_observations([f, r], "first", "2026-11-02T04:00:00Z", "sleeper_only_v1_19")
    assert not training_observations([f, r], "first", "2026-11-01T22:00:00Z", "sleeper_only_v1_20")


def test_no_second_global_bias_is_learned(config):
    observations = [
        {"margin": i % 10 - 5, "home_won": i % 3 != 0, "ats_residual": 4, "totals_residual": -5}
        for i in range(50)
    ]
    params, _, _ = fit_parameters(observations, DEFAULTS, config)
    assert params["ats_bias"] == params["totals_bias"] == 0
    assert params["ats_sigma"] > 0 and params["totals_sigma"] > 0


def test_prospective_transition_preserves_frozen_records_and_previews_do_not_bet(root, rows, config):
    http = FixtureHTTP(rows)
    old = {
        **config,
        "methodology": "sleeper_only_v1_19",
        "learn_scalar_biases": True,
        "matchup": {**config["matchup"], "enabled": False},
    }
    capture(root, old, http=http, now=dt(http.at))
    ledger = Ledger(root)
    original = copy.deepcopy(ledger.records("forecast"))
    at = after_seed(root, config)
    http.at = iso(at)
    result = capture(root, config, http=http, now=at)
    assert result["forecasts"] == 1  # Fresh first snapshot; lock window already closed.
    assert all(f in ledger.records("forecast") for f in original)
    current = [f for f in ledger.records("forecast") if f["methodology"] == config["methodology"]]
    assert len(current) == 1 and current[0]["captured_at"] == iso(at)
    preview = matchup.load_previews(root)["forecasts"][0]
    assert preview["methodology"] == matchup.METHOD == config["methodology"]
    assert preview["lineup"] and "source_hash" not in preview["lineup"][0]
    assert preview["variants"]["adaptive"]["scoring"]["home_score"] != preview["raw"]["home_score"]
    assert preview["variants"]["fixed"]["scoring"]["home_score"] == preview["raw"]["home_score"]
    assert all(v["selections"] == [] for v in preview["variants"].values())
    assert validate(root)["status"] == "valid"
    versions = ledger.records("matchup_calibration")
    assert [v["stage"] for v in versions] == ["first"]  # v1.23: no lock-only fit
    assert versions[0]["training_count"] == 117
    count = len(ledger.records())
    capture(root, config, http=http, now=at)
    assert len(ledger.records()) == count


def test_failed_team_refit_preserves_last_accepted_version(root, config, monkeypatch):
    # The daily cadence attempts a refit with an unchanged manifest.
    config = {**config, "matchup": {k: v for k, v in config["matchup"].items() if k != "refit"}}
    at = after_seed(root, config)
    versions = matchup.prepare_versions([], root, config, iso(at))
    accepted = matchup.active(versions, "first", iso(at), 2026, config)
    later = at + timedelta(days=1)

    def fail(*args, **kwargs):
        raise np.linalg.LinAlgError("fixture unstable fit")

    monkeypatch.setattr(matchup, "fit", fail)
    rejected = matchup.prepare_versions(versions, root, config, iso(later))
    assert rejected and all(r["kind"] == "quality" for r in rejected)
    assert matchup.active(versions + rejected, "first", iso(later), 2026, config)["id"] == accepted["id"]
    assert (
        matchup.active(versions + rejected, "first", iso(later), 2026, config)["params"] == accepted["params"]
    )


def test_v1_21_prior_shrinks_seed_corrections_and_starts_its_own_history(root, config):
    at = iso(after_seed(root, config))
    observations = matchup.seed_observations(root, config, "first", 2026, at)
    v121 = {**config["matchup"], "defense_prior": 40.0}
    current = matchup.fit(observations, v121, at)["params"]["defense"]
    previous = matchup.fit(observations, {**config["matchup"], "defense_prior": 5.0}, at)["params"]["defense"]
    assert max(map(abs, current.values())) < 0.5 * max(map(abs, previous.values()))
    # A v1.20 version in the ledger is never reused for v1.21 scoring.
    old = {
        **config,
        "methodology": "sleeper_only_v1_20",
        "matchup": {**config["matchup"], "defense_prior": 5.0},
    }
    stale = matchup.prepare_versions([], root, old, at)
    assert stale and matchup.active(stale, "first", at, 2026, old)["training_count"] == 117
    assert matchup.active(stale, "first", at, 2026, config)["id"].startswith("matchup-defaults:")
    fresh = matchup.prepare_versions(stale, root, config, at)
    assert {v["stage"] for v in fresh} == {"first"}
    assert all(v["settings"]["defense_prior"] == config["matchup"]["defense_prior"] for v in fresh)


def native(game_id, home, away, tip, slate, stage="first", captured=None):
    game = {
        "game_id": game_id,
        "home": home,
        "away": away,
        "tip_utc": tip,
        "slate_date": slate,
        "season": 2026,
    }
    return {
        "id": f"forecast:{game_id}:{stage}",
        "kind": "forecast",
        "stage": stage,
        "provenance": "native",
        "instance_id": game_id,
        "captured_at": captured or iso(dt(tip) - timedelta(hours=6)),
        "game": game,
        "raw": {"home_score": 110.0, "away_score": 108.0},
    }


def final(game_id, at, home=121, away=104):
    return {
        "id": f"result:{game_id}",
        "kind": "result",
        "instance_id": game_id,
        "verified_at": at,
        "home_score": home,
        "away_score": away,
    }


def test_v1_23_corrects_from_the_first_graded_game(config):
    settings = {k: v for k, v in config["matchup"].items() if k != "seed_file"}
    assert settings["minimum_games"] == 1
    records = [
        native("g1", "BOS", "NYK", "2026-10-21T23:00:00+00:00", "2026-10-21"),
        final("g1", "2026-10-22T02:00:00+00:00"),
    ]
    cfg = {**config, "matchup": settings}
    observations = matchup.eligible_observations(
        records, ".", cfg, "first", 2026, "2026-10-22T03:00:00+00:00"
    )
    fitted = matchup.fit(observations, settings, "2026-10-22T03:00:00+00:00")
    assert fitted["status"] == "fit" and fitted["training_count"] == 1
    defense = fitted["params"]["defense"]
    # One game moves a team's defense by a fraction of a point, not by its 11-point residual.
    assert 0 < abs(defense["NYK"]) < 0.5 and abs(sum(defense.values())) < 1e-8
    assert matchup.fit([], settings, "2026-10-22T03:00:00+00:00")["status"] == "insufficient_history"


def test_v1_23_lock_scores_with_the_first_stage_fit(root, config):
    at = after_seed(root, config)
    versions = matchup.prepare_versions([], root, config, iso(at))
    first = matchup.active(versions, "first", iso(at), 2026, config)
    lock = matchup.active(versions, "lock", iso(at), 2026, config)
    assert lock["id"] == first["id"] and lock["stage"] == "first" and lock["seed_count"] == 117
    assert matchup.source_stage(config, "lock") == "first" and matchup.fitted_stages(config) == ["first"]
    # A configuration frozen before v1.23 keeps a lock-only history.
    legacy = {**config, "matchup": {k: v for k, v in config["matchup"].items() if k != "stage_source"}}
    assert matchup.source_stage(legacy, "lock") == "lock"
    assert matchup.active(versions, "lock", iso(at), 2026, legacy)["id"].startswith("matchup-defaults:")


def test_v1_23_captured_lock_carries_the_first_stage_correction(root, rows, config):
    # The replay must be able to recover the fit's original observations.
    fixture_seed = seed(root, config)
    fixture_seed.pop("sha256")
    fixture_seed["created_at"] = "2026-11-06T03:00:00+00:00"
    fixture_seed["observations"] = [
        dict(fixture_seed["observations"][0], verified_at=fixture_seed["created_at"])
    ]
    fixture_seed["sha256"] = digest(fixture_seed)
    (root / "fixture_seed.json").write_text(json.dumps(fixture_seed))
    cfg = {
        **config,
        "matchup": {
            **config["matchup"],
            "seed_file": "fixture_seed.json",
            "seed_sha256": fixture_seed["sha256"],
            "backfill_files": [],
        },
    }
    http = FixtureHTTP(rows)
    capture(root, cfg, http=http, now=dt(http.at))
    versions = Ledger(root).records("matchup_calibration")
    forecasts = {f["stage"]: f for f in Ledger(root).records("forecast")}
    assert set(forecasts) == {"first", "lock"}
    for forecast in forecasts.values():
        out = forecast["variants"]["adaptive"]
        assert out["matchup_id"] == versions[0]["id"] and out["matchup_training_count"] == 1
        assert out["scoring"]["home_score"] != forecast["raw"]["home_score"]
        assert forecast["variants"]["fixed"]["scoring"]["home_score"] == forecast["raw"]["home_score"]
    assert (
        forecasts["lock"]["variants"]["adaptive"]["scoring"]
        == forecasts["first"]["variants"]["adaptive"]["scoring"]
    )
    assert validate(root)["status"] == "valid"


def test_v1_23_refits_once_each_slate_is_fully_graded(config):
    cfg = {**config, "matchup": {k: v for k, v in config["matchup"].items() if not k.startswith("seed")}}
    early = native("g1", "BOS", "NYK", "2026-10-21T23:00:00+00:00", "2026-10-21")
    late = native("g2", "LAL", "DEN", "2026-10-22T02:30:00+00:00", "2026-10-21")
    old = [
        native("g0", "MIA", "CHI", "2026-10-20T23:00:00+00:00", "2026-10-20"),
        final("g0", "2026-10-21T02:00:00+00:00"),
    ]
    records = old + [early, late]
    # Nothing graded yet: no version. First graded slate: fit, even on one game.
    assert not matchup.prepare_versions([early], ".", cfg, "2026-10-21T12:00:00+00:00")
    v1 = matchup.prepare_versions(records, ".", cfg, "2026-10-21T12:00:00+00:00")
    assert [v["training_count"] for v in v1] == [1]
    records += v1
    # Same manifest later, or the next UTC day: no new version.
    assert not matchup.prepare_versions(records, ".", cfg, "2026-10-21T20:00:00+00:00")
    # The early game is graded while the late game of the same slate is unplayed, then live.
    records.append(final("g1", "2026-10-22T01:40:00+00:00"))
    assert matchup.slate_pending(records, "first", 2026, "2026-10-22T01:45:00+00:00")
    assert not matchup.prepare_versions(records, ".", cfg, "2026-10-22T01:45:00+00:00")
    assert not matchup.prepare_versions(records, ".", cfg, "2026-10-22T04:00:00+00:00")
    # The slate completes after the UTC day has already changed: refit at once.
    records.append(final("g2", "2026-10-22T05:10:00+00:00"))
    assert not matchup.slate_pending(records, "first", 2026, "2026-10-22T05:15:00+00:00")
    v2 = matchup.prepare_versions(records, ".", cfg, "2026-10-22T05:15:00+00:00")
    assert [v["training_count"] for v in v2] == [3]
    records += v2
    assert not matchup.prepare_versions(records, ".", cfg, "2026-10-22T05:25:00+00:00")
    assert matchup.active(records, "lock", "2026-10-22T05:25:00+00:00", 2026, cfg)["id"] == v2[0]["id"]


def test_v1_23_ungraded_game_stops_blocking_after_a_day(config):
    cfg = {**config, "matchup": {k: v for k, v in config["matchup"].items() if not k.startswith("seed")}}
    records = [
        native("g1", "BOS", "NYK", "2026-10-21T23:00:00+00:00", "2026-10-21"),
        native("g2", "LAL", "DEN", "2026-10-22T02:30:00+00:00", "2026-10-21"),
        final("g1", "2026-10-22T01:40:00+00:00"),
    ]
    records += matchup.prepare_versions(records[:1] + records[2:], ".", cfg, "2026-10-22T01:45:00+00:00")
    assert matchup.slate_pending(records, "first", 2026, "2026-10-23T02:00:00+00:00")
    assert not matchup.slate_pending(records, "first", 2026, "2026-10-23T02:31:00+00:00")
    # A retired instance never blocks.
    retired = records + [{"id": "retired:g2", "kind": "retired", "instance_id": "g2"}]
    assert not matchup.slate_pending(retired, "first", 2026, "2026-10-22T03:00:00+00:00")


def test_outage_backfill_is_pinned_prospective_and_replayed(root, config):
    """Owner update, 17 November 2026: missed-capture games from archived early-day snapshots."""
    from sleeper_nba import season

    entry = config["matchup"]["backfill_files"][0]
    path = root / entry["file"]
    data = json.loads(path.read_text())
    legacy = seed(root, config)
    assert data["provenance"] == "gap-backfill-first" and data["observations"]
    assert not {o["game_id"] for o in data["observations"]} & {o["game_id"] for o in legacy["observations"]}
    assert all(dt(o["snapshot_utc"]) < dt(o["tip_utc"]) for o in data["observations"])
    # Never visible to a fit before the backfill existed.
    assert len(matchup.seed_observations(root, config, "first", 2026, iso(after_seed(root, config)))) == 117
    at = iso(
        max(dt(data["created_at"]), *(dt(o["verified_at"]) for o in data["observations"]))
        + timedelta(minutes=1)
    )
    observations = matchup.seed_observations(root, config, "first", 2026, at)
    assert len(observations) == 117 + len(data["observations"])
    fitted = matchup.fit(observations, config["matchup"], at)
    assert fitted["backfill_count"] == len(data["observations"]) and fitted["seed_count"] == 117
    # Replay scores them like legacy seed games; nothing reaches the ledger.
    replayed = season.replay_observations([], root, config, 2026)
    backfilled = [o for o in replayed if o["provenance"] == "gap-backfill-first"]
    assert len(backfilled) == len(data["observations"])
    assert all(o["segment"] == "replay_legacy" for o in backfilled)
    data["observations"][0]["actual_home_score"] += 1
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="integrity"):
        matchup.seed_observations(root, config, "first", 2026, at)


def test_v1_25_applies_offense_and_earlier_fits_keep_defense_only(root, config):
    assert config["matchup"]["apply_offense"] is True and config["methodology"] == matchup.METHOD
    params = {
        "global": -1.0,
        "venue": 2.0,
        "offense_control": {t: 0.0 for t in matchup.TEAMS_SORTED} | {"BOS": 3.0, "NYK": -1.0},
        "defense": {t: 0.0 for t in matchup.TEAMS_SORTED} | {"BOS": -2.0, "NYK": 0.5},
    }
    raw = {"home_score": 110.0, "away_score": 105.0}
    game = {"home": "BOS", "away": "NYK"}
    v125 = {"params": params, "settings": config["matchup"]}
    scored, adjustment = matchup.apply(raw, game, v125)
    # Home: raw + global + venue/2 + offense(BOS) + defense(NYK); away mirrors it.
    assert scored["home_score"] == 110 - 1 + 1 + 3 + 0.5
    assert scored["away_score"] == 105 - 1 - 1 - 1 - 2
    assert adjustment["home_offense"] == 3.0 and adjustment["away_offense"] == -1.0
    # A fit record frozen under v1.24 settings reproduces without offense, whatever the live config says.
    v124 = {
        "params": params,
        "settings": {k: v for k, v in config["matchup"].items() if k != "apply_offense"},
    }
    legacy, legacy_adjustment = matchup.apply(raw, game, v124, config["matchup"])
    assert legacy["home_score"] == 110 - 1 + 1 + 0.5 and legacy["away_score"] == 105 - 1 - 1 - 2
    assert "home_offense" not in legacy_adjustment
    # A replay fit carries no settings and follows the settings it is given.
    bare = {"params": params}
    assert matchup.apply(raw, game, bare, config["matchup"])[0] == scored
    assert matchup.apply(raw, game, bare)[0] == legacy


def test_v1_25_replay_uses_the_latest_earlier_version_snapshot_whatever_the_ledger_order(config):
    from sleeper_nba import season

    cfg = {
        **config,
        "matchup": {k: v for k, v in config["matchup"].items() if not k.startswith(("seed", "backfill"))},
    }

    def snapshot(method, captured, home_score):
        f = native("g1", "BOS", "NYK", "2026-11-12T00:30:00+00:00", "2026-11-11", captured=captured)
        f["id"] = f"forecast:g1:first:{method}"
        f["raw"]["home_score"] = home_score
        return f | {"methodology": method, "variants": {"fixed": {"markets": []}}}

    early = snapshot("sleeper_only_v1_23", "2026-11-10T22:00:00+00:00", 111.0)
    late = snapshot("sleeper_only_v1_24", "2026-11-11T18:30:00+00:00", 114.0)
    result = final("g1", "2026-11-12T03:00:00+00:00")
    for records in ([early, late, result], [late, early, result]):
        (o,) = season.replay_observations(records, ".", cfg, 2026)
        assert o["projected_home_score"] == 114.0 and o["snapshot_utc"] == late["captured_at"]


def test_v1_28_fit_history_uses_the_latest_native_first_snapshot(config):
    # Pins v1.28 `latest`, which still governs every fit recorded under it (v1.31 adds game-day only).
    cfg = {
        **config,
        "matchup": {
            **{k: v for k, v in config["matchup"].items() if not k.startswith(("seed", "backfill"))},
            "history_snapshot": "latest",
        },
    }
    early = native(
        "g1", "BOS", "NYK", "2026-11-12T00:30:00+00:00", "2026-11-11", captured="2026-11-10T08:00:00+00:00"
    )
    late = native(
        "g1", "BOS", "NYK", "2026-11-12T00:30:00+00:00", "2026-11-11", captured="2026-11-11T18:00:00+00:00"
    )
    early["id"], late["id"] = "forecast:g1:first:v1_24", "forecast:g1:first:v1_27"
    early["raw"] = {**early["raw"], "home_score": 101.0}
    late["raw"] = {**late["raw"], "home_score": 109.0}
    result = final("g1", "2026-11-12T03:00:00+00:00")
    cutoff = "2026-11-12T04:00:00+00:00"
    for records in ([early, late, result], [late, early, result]):
        (o,) = matchup.eligible_observations(records, ".", cfg, "first", 2026, cutoff)
        assert o["projected_home_score"] == 109.0 and o["snapshot_utc"] == late["captured_at"]
    # Configurations frozen without the key keep the ledger-order choice.
    legacy = {**cfg, "matchup": {k: v for k, v in cfg["matchup"].items() if k != "history_snapshot"}}
    (o,) = matchup.eligible_observations([late, early, result], ".", legacy, "first", 2026, cutoff)
    assert o["projected_home_score"] == 101.0


def test_v1_31_fit_history_uses_game_day_snapshots_only(config):
    assert config["matchup"]["history_snapshot"] == "game_day_latest"
    cfg = {
        **config,
        "matchup": {k: v for k, v in config["matchup"].items() if not k.startswith(("seed", "backfill"))},
    }
    tip, slate = "2026-11-12T00:30:00+00:00", "2026-11-11"  # 19:30 ET on 11 November.
    early = native("g1", "BOS", "NYK", tip, slate, captured="2026-11-10T18:00:00+00:00")
    today = native("g1", "BOS", "NYK", tip, slate, captured="2026-11-11T16:00:00+00:00")
    lock = native("g1", "BOS", "NYK", tip, slate, captured="2026-11-11T19:30:00+00:00")
    early["id"], today["id"], lock["id"] = (
        "forecast:g1:first:v1_24",
        "forecast:g1:first:v1_27",
        "forecast:g1:lock",
    )
    lock["stage"] = "lock"
    for f, score in ((early, 101.0), (today, 105.0), (lock, 109.0)):
        f["raw"] = {**f["raw"], "home_score": score}
    result = final("g1", "2026-11-12T03:00:00+00:00")
    cutoff = "2026-11-12T04:00:00+00:00"

    def fitted(records, settings=cfg):
        return matchup.eligible_observations(records, ".", settings, "first", 2026, cutoff)

    # A game-day lock stands in for a first snapshot captured the day before.
    for records in ([early, lock, result], [lock, early, result]):
        (o,) = fitted(records)
        assert (o["projected_home_score"], o["snapshot_stage"], o["stage"]) == (109.0, "lock", "first")
    # A game-day first snapshot outranks a later lock.
    (o,) = fitted([lock, today, early, result])
    assert (o["projected_home_score"], o["snapshot_stage"]) == (105.0, "first")
    # With no game-day capture the game is left out.
    assert fitted([early, result]) == []
    # v1.28 `latest` keeps the latest first snapshot whenever captured, and no stage field.
    latest = {**cfg, "matchup": {**cfg["matchup"], "history_snapshot": "latest"}}
    (o,) = fitted([early, lock, result], latest)
    assert o["projected_home_score"] == 101.0 and "snapshot_stage" not in o
    # Lock-stage fits are unchanged: locks only, never first snapshots.
    (o,) = matchup.eligible_observations([early, lock, result], ".", cfg, "lock", 2026, cutoff)
    assert o["projected_home_score"] == 109.0
    # The seed is captured on game day, so all 117 seed games still train the fit.
    seeded = matchup.eligible_observations([], ".", config, "first", 2026, "2026-11-30T00:00:00+00:00")
    assert sum(o["provenance"] == "legacy-first" for o in seeded) == 117


def test_v1_32_minutes_cap_scales_down_only_in_the_fit_and_replay(root, config):
    from sleeper_nba.season import _replay

    settings = config["matchup"]
    assert matchup.minutes_scale(249.0, settings) == pytest.approx(240 / 249)
    assert matchup.minutes_scale(215.0, settings) == 1.0  # Never scaled up.
    assert matchup.minutes_scale(None, settings) == 1.0
    assert matchup.minutes_scale(249.0, {}) == 1.0  # Configurations without the key.
    # Seed and backfill teams take their minutes from the pinned file: MIA projected 249 minutes.
    seeded = {
        o["game_id"]: o
        for o in matchup.eligible_observations([], root, config, "first", 2026, "2026-12-01T00:00:00+00:00")
    }
    seed = json.loads((root / settings["seed_file"]).read_text())
    raw = next(o for o in seed["observations"] if o["game_id"] == "401909871")
    side = "home" if raw["home"] == "MIA" else "away"
    o = seeded["401909871"]
    assert o[f"{side}_minutes_scale"] == pytest.approx(240 / 249)
    assert o[f"projected_{side}_score"] == pytest.approx(raw[f"projected_{side}_score"] * 240 / 249)
    assert sum(o["home_minutes_scale"] < 1 or o["away_minutes_scale"] < 1 for o in seeded.values()) == 5
    # The season replay applies the same cap; configurations frozen without it do not.
    capped = {o["game_id"]: o for o in _replay([], root, config, 2026)[0]}
    assert capped["401909871"][f"projected_{side}_score"] == pytest.approx(o[f"projected_{side}_score"])
    legacy = {**config, "matchup": {k: v for k, v in settings.items() if k != "team_minutes_cap"}}
    plain = {o["game_id"]: o for o in _replay([], root, legacy, 2026)[0]}
    assert plain["401909871"][f"projected_{side}_score"] == raw[f"projected_{side}_score"]
    # A seed game without pinned minutes is an integrity failure, not a silent pass.
    broken = {**settings, "seed_minutes": {**settings["seed_minutes"], "sha256": "0" * 64}}
    with pytest.raises(ValueError):
        matchup.cap_seed([raw], root, broken)


SEED_ROSTERS = "data/calibration_seeds/seed_rosters_2026-27.json"


def roster_config(config, root, exponent=2.0):
    sha = json.loads((root / SEED_ROSTERS).read_text())["sha256"]
    weighting = {
        "method": matchup.ROSTER_METHOD,
        "exponent": exponent,
        "seed_rosters": {"file": SEED_ROSTERS, "sha256": sha},
    }
    return {**config, "matchup": {**config["matchup"], "roster_weighting": weighting}}


def unweighted(config):
    """The configuration as frozen before v1.34, without roster weighting."""
    return {**config, "matchup": {k: v for k, v in config["matchup"].items() if k != "roster_weighting"}}


def test_v1_34_roster_weighting_is_live_and_earlier_configurations_are_unweighted(root, config):
    assert config["methodology"] == matchup.METHOD == "sleeper_only_v1_34"
    assert config["matchup"]["roster_weighting"] == roster_config(config, root)["matchup"]["roster_weighting"]
    assert matchup.roster_weighting(unweighted(config)["matchup"]) is None
    with pytest.raises(ValueError):
        matchup.roster_weighting({"roster_weighting": {"method": "knn", "exponent": 2}})
    # A fit record frozen without the key is refitted by nobody: forecasts score it as recorded.
    version = {"id": "matchup:old", "settings": unweighted(config)["matchup"], "manifest": [{}]}
    assert matchup.roster_weighted(version, {"BOS": {"x": 240.0}}) == (version, None)


def test_roster_similarity_and_row_factors(root, config):
    full = {"a": 36.0, "b": 34.0, "c": 30.0, "d": 140.0}
    assert matchup.similarity(full, full) == 1.0
    assert matchup.similarity(full, {"x": 240.0}) == 0.0
    # The star (36 of 240 minutes) is out today: his past games keep 204/240 of their minutes.
    assert matchup.similarity(full, {k: v for k, v in full.items() if k != "a"}) == pytest.approx(204 / 240)
    # A role that shrank counts in part; a missing roster on either side means no reweighting.
    assert matchup.similarity(full, {**full, "c": 10.0}) == pytest.approx(220 / 240)
    assert matchup.similarity(None, full) == matchup.similarity(full, {}) == 1.0
    settings = roster_config(config, root)["matchup"]
    o = {"home": "BOS", "away": "NYK", "rosters": {"BOS": full, "NYK": {"n": 240.0}}}
    current = {"BOS": {k: v for k, v in full.items() if k != "a"}, "NYK": {"n": 240.0}}
    home_row, away_row = matchup.roster_factors([o], current, settings)
    # Each row carries the scorer's and the defender's factors, squared.
    assert home_row == away_row == pytest.approx((204 / 240) ** 2)


def test_roster_weighting_with_exponent_zero_is_the_unweighted_fit(root, config):
    at = after_seed(root, config)
    weighted = roster_config(config, root, exponent=0.0)
    observations = matchup.eligible_observations([], root, weighted, "first", 2026, iso(at))
    assert all(o["rosters"][o["home"]] and o["rosters"][o["away"]] for o in observations)
    current = {o["home"]: {"x": 240.0} for o in observations}  # Shares nothing with any history.
    plain = matchup.fit(observations, unweighted(config)["matchup"], iso(at))["params"]
    zero = matchup.fit(observations, weighted["matchup"], iso(at), current)["params"]
    assert zero == plain
    squared = matchup.fit(observations, roster_config(config, root)["matchup"], iso(at), current)["params"]
    assert squared != plain
    # The recorded slate fit passes no rosters and stays unweighted.
    assert matchup.fit(observations, roster_config(config, root)["matchup"], iso(at))["params"] == plain


def test_roster_weighting_seed_rosters_are_pinned_and_reproduce_the_seed(root, config):
    weighted = roster_config(config, root)
    rosters = matchup.seed_rosters(root, weighted["matchup"])
    minutes = matchup.seed_minutes(root, config["matchup"])
    assert len(rosters) == len(minutes) == 125
    for key, teams in rosters.items():
        for code, players in teams.items():
            assert sum(players.values()) == pytest.approx(minutes[key][code])
    broken = {
        **weighted["matchup"],
        "roster_weighting": {
            **weighted["matchup"]["roster_weighting"],
            "seed_rosters": {"file": SEED_ROSTERS, "sha256": "0" * 64},
        },
    }
    with pytest.raises(ValueError):
        matchup.seed_rosters(root, broken)


def test_roster_weighting_current_rosters_never_look_ahead():
    def forecast(fid, at, home, away, minutes):
        players = [
            {"player_id": f"{t}-{i}", "team": t, "minutes": minutes, "projection_status": "projected"}
            for t in (home, away)
            for i in range(2)
        ]
        game = {"home": home, "away": away}
        return {
            "kind": "forecast",
            "provenance": "native",
            "id": fid,
            "captured_at": at,
            "game": game,
            "raw": {"players": players},
        }

    records = [
        forecast("early", "2026-12-01T15:00:00+00:00", "LAL", "DEN", 20.0),
        forecast("same-run", "2026-12-02T15:00:00+00:00", "LAL", "DEN", 25.0),
        forecast("later", "2026-12-02T18:00:00+00:00", "LAL", "DEN", 30.0),
    ]
    game = {"home": "BOS", "away": "NYK"}
    raw = {"players": [{"player_id": "b", "team": "BOS", "minutes": 240.0, "projection_status": "projected"}]}
    current, sources = matchup.current_rosters(records, game, raw, "2026-12-02T15:00:00+00:00")
    assert sources == {"LAL": "early", "DEN": "early", "BOS": "this_capture"}
    assert current["LAL"] == {"LAL-0": 20.0, "LAL-1": 20.0} and current["BOS"] == {"b": 240.0}
    assert "NYK" not in current  # No valid players: no roster, so no reweighting.


def fixture_seed_config(root, config):
    """A three-game seed (PHI-CLE, BOS-NYK, BOS-CHI) known before the fixture captures."""
    fixture_seed = seed(root, config)
    fixture_seed.pop("sha256")
    fixture_seed["created_at"] = "2026-11-06T03:00:00+00:00"
    picked = [fixture_seed["observations"][i] for i in (0, 2, 31)]
    fixture_seed["observations"] = [dict(o, verified_at=fixture_seed["created_at"]) for o in picked]
    fixture_seed["sha256"] = digest(fixture_seed)
    (root / "fixture_seed.json").write_text(json.dumps(fixture_seed))
    return {
        **config,
        "matchup": {
            **config["matchup"],
            "seed_file": "fixture_seed.json",
            "seed_sha256": fixture_seed["sha256"],
            "backfill_files": [],
        },
    }


def test_roster_weighting_capture_refits_per_game_and_validates(root, rows, config):
    cfg = roster_config(fixture_seed_config(root, config), root)
    http = FixtureHTTP(rows)
    capture(root, cfg, http=http, now=dt(http.at))
    version = Ledger(root).records("matchup_calibration")[0]
    assert all("rosters" in o for o in version["manifest"]) and "roster_weighting" in version["settings"]
    for forecast in Ledger(root).records("forecast"):
        out = forecast["variants"]["adaptive"]
        weighting = out["matchup_adjustment"]["roster_weighting"]
        assert weighting["status"] == "weighted" and weighting["base_fit"] == version["id"]
        assert weighting["sources"] == {"BOS": "this_capture", "NYK": "this_capture"}
        # The fixture players share no minutes with the seed's BOS and NYK rotations, so every
        # BOS or NYK history game gets zero weight. Their team terms fall to the prior, apart from
        # the small share the centered team effects take from the PHI-CLE game.
        adjustment = out["matchup_adjustment"]
        for key in ("home_offense", "away_offense", "home_opponent_defense", "away_opponent_defense"):
            assert abs(adjustment[key]) < 0.05
        assert max(abs(version["params"]["offense_control"][t]) for t in ("BOS", "NYK")) > 0.05
        slate, _ = matchup.apply(
            matchup.capped_raw(forecast["raw"], forecast["game"], cfg["matchup"])[0],
            forecast["game"],
            version,
            cfg["matchup"],
        )
        assert out["scoring"] != slate  # The per-game refit differs from the slate fit.
    assert validate(root)["status"] == "valid"


class TwoGameHTTP(FixtureHTTP):
    """The BOS-NYK fixture plus a later PHI-CLE game; `games` sets which are on the scoreboard."""

    def __init__(self, rows, games):
        extra = [
            {
                **row,
                "game_id": "sleeper-fixture-2",
                "player_id": row["player_id"].replace("BOS", "PHI").replace("NYK", "CLE"),
                "team": {"BOS": "PHI", "NYK": "CLE"}[row["team"]],
                "opponent": {"BOS": "PHI", "NYK": "CLE"}[row["opponent"]],
            }
            for row in rows
        ]
        super().__init__(rows + extra)
        self.games = games

    def second(self):
        event = copy.deepcopy(self.event())
        event["id"], event["date"] = "fixture-2", "2026-11-07T23:00Z"
        home, away = event["competitions"][0]["competitors"]
        home["team"] = {"abbreviation": "PHI", "displayName": "Philadelphia 76ers"}
        away["team"] = {"abbreviation": "CLE", "displayName": "Cleveland Cavaliers"}
        return event

    def request(self, url, params=None):
        out = super().request(url, params)
        if "scoreboard" in url and params["dates"] == "20261107":
            events = {"fixture-1": self.event, "fixture-2": self.second}
            out["payload"] = {"events": [events[g]() for g in self.games]}
        return out


def test_roster_weighting_validation_rebuilds_other_teams_earlier_rosters(root, rows, config):
    # A forecast weights its fit with every other team's latest earlier forecast. The cutoff
    # replay must rebuild those rosters from the ledger too, not only the game's own capture.
    cfg = roster_config(fixture_seed_config(root, config), root)
    early = TwoGameHTTP(rows, ("fixture-2",))
    early.at = "2026-11-07T15:00:00+00:00"
    capture(root, cfg, http=early, now=dt(early.at))
    later = TwoGameHTTP(rows, ("fixture-1", "fixture-2"))
    capture(root, cfg, http=later, now=dt(later.at))
    forecasts = {f["game"]["game_id"]: f for f in Ledger(root).records("forecast")}
    sources = forecasts["fixture-1"]["variants"]["adaptive"]["matchup_adjustment"]["roster_weighting"][
        "sources"
    ]
    second = forecasts["fixture-2"]["id"]
    assert sources == {"PHI": second, "CLE": second, "BOS": "this_capture", "NYK": "this_capture"}
    assert validate(root)["status"] == "valid"


def test_roster_weighting_replay_follows_the_same_rule(root, config):
    from sleeper_nba.season import _replay, replay_rows

    plain = unweighted(config)
    plain_rows = replay_rows(_replay([], root, plain, 2026)[0], plain)
    zero = roster_config(config, root, exponent=0.0)
    zero_obs = _replay([], root, zero, 2026)[0]
    assert all(o["rosters"] for o in zero_obs)
    assert [r["margin"] for r in replay_rows(zero_obs, zero)] == pytest.approx(
        [r["margin"] for r in plain_rows]
    )
    weighted = roster_config(config, root)
    weighted_rows = replay_rows(_replay([], root, weighted, 2026)[0], weighted)
    assert [r["game_id"] for r in weighted_rows] == [r["game_id"] for r in plain_rows]
    assert [r["margin"] for r in weighted_rows] != pytest.approx([r["margin"] for r in plain_rows])
    # Rosters known at a snapshot never come from a later snapshot.
    obs = _replay([], root, weighted, 2026)[0]
    index = matchup.replay_roster_index(obs)
    first = matchup.replay_current_rosters(index, obs[0])
    assert set(first) == {obs[0]["home"], obs[0]["away"]}
