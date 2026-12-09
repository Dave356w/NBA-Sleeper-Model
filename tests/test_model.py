from __future__ import annotations

import copy
import math

import numpy as np
import pytest

from sleeper_nba.common import digest, dt, team
from sleeper_nba.markets import (
    evaluate,
    expected_value,
    freshness,
    half_point,
    implied,
    no_vig,
    payout,
    settle,
)
from sleeper_nba.models import (
    DEFAULTS,
    adaptive_defaults,
    fit_parameters,
    probabilities,
    training_observations,
    weights,
)
from sleeper_nba.projections import InvalidProjection, aggregate, eligible_stages, public_player_snapshot
from sleeper_nba.storage import Ledger

AT = "2026-11-07T17:00:00+00:00"


def test_scoring_and_probabilities(game, rows, config):
    raw = aggregate(game, rows, AT, config)
    assert (raw["home_score"], raw["away_score"], raw["margin"], raw["total"]) == (120, 110, 10, 230)
    p = probabilities(raw, DEFAULTS)
    assert p["wp_home"] == pytest.approx(0.841344746)
    assert p["wp_home"] + p["wp_away"] == 1
    assert probabilities({"margin": 0, "total": 200}, DEFAULTS)["winner"] is None


@pytest.mark.parametrize("field,value", [("pts", None), ("pts", float("nan")), ("sp", -1), ("pts", True)])
def test_invalid_fields(game, rows, config, field, value):
    rows[0]["stats"][field] = value
    with pytest.raises(InvalidProjection):
        aggregate(game, rows, AT, config)


def test_missing_is_not_zero(game, rows, config):
    del rows[0]["stats"]["pts"]
    with pytest.raises(InvalidProjection):
        aggregate(game, rows, AT, config)


def test_empty_roster_placeholder_retained(game, rows, config):
    placeholder = copy.deepcopy(rows[0])
    placeholder.update(player_id="unprojected", stats={})
    result = aggregate(game, rows + [placeholder], AT, config)
    assert result["home_score"] == 120
    assert result["players"][-1]["points"] is None
    assert result["players"][-1]["projection_status"] == "unprojected"


def test_public_player_snapshot_keeps_only_display_fields_and_sorts_by_minutes(game, rows, config):
    players = aggregate(game, rows, AT, config)["players"]
    snapshot = public_player_snapshot(players)
    assert set(snapshot[0]) == {
        "name",
        "team",
        "projection_status",
        "points",
        "minutes",
        "injury_status",
    }
    assert "player_id" not in snapshot[0] and "source_hash" not in snapshot[0]
    for team_name in {player["team"] for player in snapshot}:
        minutes = [
            player["minutes"]
            for player in snapshot
            if player["team"] == team_name and player["projection_status"] == "projected"
        ]
        assert minutes == sorted(minutes, reverse=True)


def test_zero_minutes_inconsistent(game, rows, config):
    rows[0]["stats"]["sp"] = 0
    with pytest.raises(InvalidProjection):
        aggregate(game, rows, AT, config)
    rows[0]["stats"]["pts"] = 0
    result = aggregate(game, rows, AT, config)
    assert result["players"][0]["points"] == 0


def test_duplicates(game, rows, config):
    result = aggregate(game, rows + [rows[0]], AT, config)
    assert result["exact_duplicates_collapsed"] == 1
    changed = copy.deepcopy(rows[0])
    changed["stats"]["pts"] = 22
    with pytest.raises(InvalidProjection):
        aggregate(game, rows + [changed], AT, config)


def test_missing_team_and_ambiguous_game(game, rows, config):
    with pytest.raises(InvalidProjection):
        aggregate(game, rows[:8], AT, config)
    rows[0]["game_id"] = "other"
    with pytest.raises(InvalidProjection):
        aggregate(game, rows, AT, config)


@pytest.mark.parametrize(
    "at,expected",
    [
        ("16:59:59", ["first"]),
        ("17:00:00", ["first", "lock"]),
        ("17:15:00", ["first", "lock"]),
        ("17:15:01", ["first"]),
        ("22:00:00", []),
    ],
)
@pytest.mark.parametrize("policy", [None, "five_hours_15min_v2"])
def test_snapshot_window(game, config, at, expected, policy):
    # Unlabeled historical forecasts and the current policy share the narrow window.
    config = {**config, "lock_policy": policy}
    assert config["lock_tolerance_minutes"] == 15
    assert eligible_stages(game, "2026-11-07T" + at + "+00:00", set(), config) == expected
    assert not eligible_stages(game, "2026-11-07T" + at + "+00:00", {"first", "lock"}, config)


@pytest.mark.parametrize(
    "a,b",
    [
        ("CHO", "CHA"),
        ("BRK", "BKN"),
        ("PHO", "PHX"),
        ("GS", "GSW"),
        ("SA", "SAS"),
        ("NY", "NYK"),
        ("UTH", "UTA"),
    ],
)
def test_alias(a, b):
    assert team(a) == b


def quote(market, line=None, prices=None, **kw):
    return {
        "quote_id": "fixture-q",
        "market": market,
        "book": "draftkings",
        "line": line,
        "prices": prices
        or ({"over": -110, "under": -110} if market == "totals" else {"home": -110, "away": -110}),
        "captured_at": AT,
        "updated_at": AT,
        **kw,
    }


ALL_MARKETS = ["moneyline", "ats", "totals"]


def test_market_equations_and_signs(game, config):
    # The value series applies to forecasts frozen before v1.27, which retired it.
    config = {k: v for k, v in config.items() if k != "selection_series"}
    # Spread and totals series as registered before v1.22.
    config = {**config, "selection_markets": ALL_MARKETS}
    out = probabilities({"margin": 10, "total": 230}, DEFAULTS)
    markets, selections = evaluate(
        out, DEFAULTS, [quote("ats", -5.5), quote("totals", 225.5)], AT, game, config, "lock"
    )
    assert markets[0]["probabilities"]["home"] == pytest.approx(0.626, abs=0.001)
    assert markets[1]["probabilities"]["over"] == pytest.approx(0.5936103573)
    assert any(s["series"] == "edge_3plus" for s in selections)
    assert all(m["eligible"] for m in markets)


def test_integer_line_excluded(game, config):
    out = probabilities({"margin": 10, "total": 230}, DEFAULTS)
    markets, selections = evaluate(out, DEFAULTS, [quote("totals", 225)], AT, game, config, "first")
    assert not selections
    assert markets[0]["unavailable_reason"] == "unsupported_line_increment"
    assert "probabilities" not in markets[0]


def test_espn_fetch_timestamp_qualifies_without_provider_update(game, config):
    config = {**config, "selection_markets": ALL_MARKETS}
    out = probabilities({"margin": 10, "total": 230}, DEFAULTS)
    markets, selections = evaluate(
        out, DEFAULTS, [quote("ats", -5.5, updated_at=None)], AT, game, config, "first"
    )
    assert selections
    assert markets[0]["eligible"]
    assert markets[0]["updated_at"] is None
    assert "probabilities" in markets[0]


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"book": "other"}, "different_book"),
        ({"updated_at": "2026-11-07T16:40:00+00:00"}, "stale_quote"),
        ({"updated_at": "2026-11-07T17:02:00+00:00"}, "future_timestamp"),
        ({"captured_at": "2026-11-07T17:06:00+00:00"}, "unpaired_quote"),
    ],
)
def test_quote_freshness(config, changes, reason):
    assert freshness(quote("moneyline", **changes), AT, config) == reason


def test_moneyline_value_can_select_projected_loser(game, config):
    # The value series applies to forecasts frozen before v1.27, which retired it.
    config = {k: v for k, v in config.items() if k != "selection_series"}
    out = probabilities({"margin": 1, "total": 230}, DEFAULTS)
    _, selections = evaluate(
        out, DEFAULTS, [quote("moneyline", prices={"home": -300, "away": 250})], AT, game, config, "first"
    )
    assert any(s["side"] == "away" and s["series"] == "value" and s["ev"] > 0 for s in selections)
    assert any(s["side"] == "home" and s["series"] == "directional" for s in selections)


def test_odds_ev_and_payouts():
    assert implied(-200) == pytest.approx(2 / 3)
    assert implied(200) == pytest.approx(1 / 3)
    assert no_vig(-110, -110) == (0.5, 0.5)
    assert payout(200) == 2 and payout(-200) == 0.5
    assert expected_value(0.6, -110) == pytest.approx(0.6 * 100 / 110 - 0.4)
    assert expected_value(0.5, 100, push=0.1) == pytest.approx(0.1)
    assert half_point(225.5) and not half_point(225)
    with pytest.raises(ValueError):
        implied(-50)


@pytest.mark.parametrize(
    "market,side,line,h,a,outcome,units",
    [
        ("moneyline", "away", None, 100, 110, "win", 2),
        ("ats", "home", -5, 110, 105, "push", 0),
        ("ats", "away", -5.5, 110, 105, "win", 2),
        ("totals", "over", 215, 110, 105, "push", 0),
        ("totals", "under", 214.5, 110, 105, "loss", -1),
    ],
)
def test_grading(market, side, line, h, a, outcome, units):
    assert settle({"market": market, "side": side, "line": line, "odds": 200}, h, a) == {
        "outcome": outcome,
        "units": units,
    }


def observations(n=500):
    rng = np.random.default_rng(19)
    margins = rng.normal(0, 9, n)
    residuals = rng.normal(0, 12, n)
    return [
        {
            "margin": float(m),
            "home_won": bool(m + e > 0),
            "ats_residual": float(e),
            "totals_residual": float(t),
        }
        for m, e, t in zip(margins, residuals, rng.normal(-4, 19, n), strict=True)
    ]


def test_weight_age_and_persistent_prior():
    w, neff = weights(76)
    assert w[0] == 0.5 and w[-1] == 1
    assert neff == pytest.approx(w.sum() ** 2 / (w * w).sum())
    w, neff = weights(5000)
    assert float(w.sum()) == pytest.approx(108.702898, rel=0.001)
    assert neff == pytest.approx(216.405, rel=0.001)


def test_regularization_caps_and_independent_components(config):
    config = {**config, "learn_scalar_biases": True}  # Retain v1.19 failure semantics.
    accepted, statuses, diag = fit_parameters(observations(), DEFAULTS, config)
    assert statuses == {"wp": "accepted", "ats": "accepted", "totals": "accepted"}
    assert 9 <= accepted["wp_a"] <= 11
    assert abs(accepted["totals_bias"]) <= 1
    assert 17.1 <= accepted["totals_sigma"] <= 20.9
    assert 0 < diag["alpha"] < 1
    assert fit_parameters(observations(), DEFAULTS, config) == (accepted, statuses, diag)
    broken = observations()
    for o in broken:
        o["ats_residual"] = 1000
    accepted, statuses, _ = fit_parameters(broken, DEFAULTS, config)
    assert statuses["ats"] == "rejected_bias"
    assert accepted["ats_sigma"] == 14 and accepted["ats_bias"] == 0
    assert statuses["totals"] == "accepted"


def test_insufficient_history_and_flat_objective(config):
    assert fit_parameters(observations(29), DEFAULTS, config)[0] == adaptive_defaults(config)
    obs = observations(40)
    for o in obs:
        o["margin"] = 0
    p, status, _ = fit_parameters(obs, DEFAULTS, config)
    assert status["wp"] == "rejected_unidentified" and p["wp_a"] == 10


def test_no_lookahead_and_stage_separation():
    f = {
        "id": "f1",
        "kind": "forecast",
        "instance_id": "g1",
        "stage": "first",
        "provenance": "native",
        "captured_at": AT,
        "game": {"tip_utc": "2026-11-07T22:00:00+00:00", "status": "pre", "game_id": "g1"},
        "raw": {"margin": 10, "total": 230},
    }
    r = {
        "id": "r1",
        "kind": "result",
        "instance_id": "g1",
        "verified_at": "2026-11-08T01:00:00+00:00",
        "home_score": 120,
        "away_score": 110,
    }
    assert not training_observations([f, r], "first", "2026-11-08T00:59:59+00:00")
    obs = training_observations([f, r], "first", "2026-11-08T01:00:00+00:00")
    assert len(obs) == 1 and obs[0]["ats_residual"] == 0
    assert not training_observations([f, r], "lock", "2026-11-08T02:00:00+00:00")
    assert not training_observations(
        [f, r, {"kind": "retired", "instance_id": "g1"}], "first", "2026-11-08T02:00:00+00:00"
    )
    with pytest.raises(ValueError):
        dt("2026-11-07T17:00:00")


def test_atomic_immutable_storage(root):
    ledger = Ledger(root)
    record = {"kind": "test", "id": "immutable", "value": 1}
    assert ledger.append([record]) == 1
    assert ledger.append([record]) == 0
    assert ledger.records() == [record]
    with pytest.raises(ValueError):
        ledger.append([{**record, "value": 2}])
    path = next(ledger.path.glob("*.json"))
    path.write_text(path.read_text().replace('"value":1', '"value":2'))
    with pytest.raises(ValueError):
        ledger.records()
    assert not list(ledger.path.glob(".pending-*"))


def test_canonical_hash():
    assert digest({"b": 1, "a": 2}) == digest({"a": 2, "b": 1})
    assert math.isfinite(expected_value(0.5, -110))


@pytest.mark.parametrize(
    "at,locked",
    [
        ("16:59:59", False),
        ("17:00:00", True),
        ("17:15:01", True),
        ("21:59:59", True),
        ("22:00:00", False),
        ("22:00:01", False),
    ],
)
def test_full_pregame_lock_window(game, config, at, locked):
    # v1.20.1 forecasts keep the through-tip window they were frozen with.
    config = {**config, "lock_policy": "five_hours_to_tip_v1"}
    stages = eligible_stages(game, "2026-11-07T" + at + "+00:00", set(), config)
    assert ("lock" in stages) == locked


def test_registered_lock_policy_and_unknown_policy(game, config):
    # Pins the v2 narrow window, which still governs every lock frozen under it (v1.29 adds late locks).
    config = {**config, "lock_policy": "five_hours_15min_v2"}
    from sleeper_nba.common import dt, lock_window_end

    assert config["lock_policy"] == "five_hours_15min_v2"
    assert lock_window_end(game, config) == dt("2026-11-07T17:15:00+00:00")
    with pytest.raises(ValueError, match="Unknown lock policy"):
        lock_window_end(game, {**config, "lock_policy": "typo"})


def test_v1_22_selects_moneyline_only_and_keeps_spread_and_total_as_context(game, config):
    assert config["selection_markets"] == ["moneyline"]
    # Pin the v1.22-v1.26 series; v1.27 retired the value series (tested below).
    config = {k: v for k, v in config.items() if k != "selection_series"}
    out = probabilities({"margin": 10, "total": 230}, DEFAULTS)
    quotes = [
        quote("moneyline", None, prices={"home": -150, "away": 130}),
        quote("ats", -5.5),
        quote("totals", 225.5),
    ]
    markets, selections = evaluate(out, DEFAULTS, quotes, AT, game, config, "first")
    assert {s["market"] for s in selections} == {"moneyline"}
    assert {s["series"] for s in selections} == {"directional", "value"}
    assert [m["selects"] for m in markets] == [True, False, False]
    # The lines and the model's view of them stay available for forecast-versus-market checks.
    assert all(m["eligible"] and "probabilities" in m for m in markets)
    # A forecast frozen before v1.22 has no key and still registers every market.
    legacy = {k: v for k, v in config.items() if k != "selection_markets"}
    _, older = evaluate(out, DEFAULTS, quotes, AT, game, legacy, "first")
    assert {s["market"] for s in older} == {"moneyline", "ats", "totals"}
    with pytest.raises(ValueError, match="Unknown selection market"):
        evaluate(out, DEFAULTS, quotes, AT, game, {**config, "selection_markets": ["props"]}, "first")


@pytest.mark.parametrize(
    "at,policy,expected",
    [
        # 7 November 2026 is EST (UTC-5): the game's Eastern date starts at 05:00 UTC.
        ("2026-11-06T12:00:00+00:00", "game_day_et_v1", []),
        ("2026-11-07T04:59:59+00:00", "game_day_et_v1", []),
        ("2026-11-07T05:00:00+00:00", "game_day_et_v1", ["first"]),
        ("2026-11-07T17:00:00+00:00", "game_day_et_v1", ["first", "lock"]),
        # Configurations frozen before v1.26 keep the earliest valid capture.
        ("2026-11-06T12:00:00+00:00", None, ["first"]),
    ],
)
def test_v1_26_first_snapshot_waits_for_the_game_day(game, config, at, policy, expected):
    from sleeper_nba.common import first_window_open

    frozen = (
        {**config, "first_policy": policy}
        if policy
        else {k: v for k, v in config.items() if k != "first_policy"}
    )
    assert eligible_stages(game, at, set(), frozen) == expected
    assert first_window_open(game, frozen, at) == ("first" in expected)
    with pytest.raises(ValueError, match="Unknown first policy"):
        first_window_open(game, {**config, "first_policy": "typo"}, at)


@pytest.mark.parametrize(
    "at,priced,expected",
    [
        # Before the game's Eastern date nothing freezes, priced or not.
        ("2026-11-07T04:59:59+00:00", True, False),
        # On game day a priced capture freezes; an unpriced one waits ...
        ("2026-11-07T05:00:00+00:00", True, True),
        ("2026-11-07T05:00:00+00:00", False, False),
        ("2026-11-07T16:59:59+00:00", False, False),
        # ... until the lock target (T-5h), when it freezes unpriced.
        ("2026-11-07T17:00:00+00:00", False, True),
    ],
)
def test_v1_27_first_snapshot_waits_for_a_moneyline(game, config, at, priced, expected):
    from sleeper_nba.common import first_is_priced, first_window_open

    assert config["first_policy"] == "game_day_priced_et_v1"
    assert first_window_open(game, config, at, priced) is expected
    variants = {"fixed": {"markets": [{"market": "moneyline", "eligible": priced}]}}
    assert first_is_priced(variants) is priced
    assert not first_is_priced({"fixed": {"markets": [{"market": "ats", "eligible": True}]}})


def test_v1_27_retires_the_value_series(game, config):
    assert config["selection_series"] == ["directional"]
    out = probabilities({"margin": 10, "total": 230}, DEFAULTS)
    quotes = [quote("moneyline", None, prices={"home": -150, "away": 130}), quote("ats", -5.5)]
    markets, selections = evaluate(out, DEFAULTS, quotes, AT, game, config, "first")
    # Only the model pick registers; the edges and EV stay on the market record as context.
    assert [(s["market"], s["series"], s["side"]) for s in selections] == [
        ("moneyline", "directional", "home")
    ]
    ml = next(m for m in markets if m["market"] == "moneyline")
    assert ml["edges"]["home"] >= config["value_probability_edge"] and ml["ev"]["home"] > 0
    # Forecasts frozen before v1.27 keep the value series.
    legacy = {k: v for k, v in config.items() if k != "selection_series"}
    _, older = evaluate(out, DEFAULTS, quotes, AT, game, legacy, "first")
    assert {s["series"] for s in older} == {"directional", "value"}


def test_rejected_team_minutes_are_journaled(game, rows, config):
    short = [r for r in rows if not (r["team"] == "NYK" and r["player_id"] in ("NYK-6", "NYK-7"))]
    with pytest.raises(InvalidProjection, match="incomplete_team_minutes") as rejected:
        aggregate(game, short, AT, config)
    # NYK keeps 6 of 8 players at 30 minutes: 180, below the 200-minute floor.
    assert rejected.value.details == {
        "team_minutes": {"BOS": 240.0, "NYK": 180.0},
        "projected_players": {"BOS": 8, "NYK": 6},
        "bounds": config["team_minutes_bounds"],
    }


def test_v1_29_late_lock_window_and_timing_labels(game, config):
    from sleeper_nba.common import dt, lock_primary_end, lock_timing, lock_window_end

    # Tip 22:00 UTC: on time 17:00-17:15, late until T-2h (20:00).
    assert config["lock_policy"] == "five_hours_late_v3" and config["lock_late_hours"] == 2
    assert lock_primary_end(game, config) == dt("2026-11-07T17:15:00+00:00")
    assert lock_window_end(game, config) == dt("2026-11-07T20:00:00+00:00")
    assert lock_timing(game, config, "2026-11-07T17:15:00+00:00") == "on_time"
    assert lock_timing(game, config, "2026-11-07T17:15:01+00:00") == "late"
    assert "lock" in eligible_stages(game, "2026-11-07T19:59:59+00:00", {"first"}, config)
    assert "lock" not in eligible_stages(game, "2026-11-07T20:00:01+00:00", {"first"}, config)
    assert "lock" not in eligible_stages(game, "2026-11-07T16:59:59+00:00", {"first"}, config)
    # Earlier policies carry no timing label and keep their windows.
    v2 = {**config, "lock_policy": "five_hours_15min_v2"}
    assert lock_timing(game, v2, "2026-11-07T17:10:00+00:00") is None
    assert lock_window_end(game, v2) == dt("2026-11-07T17:15:00+00:00")


def test_v1_33_scale_starts_at_and_shrinks_toward_its_prior_centre(config):
    assert config["methodology"] >= "sleeper_only_v1_33"  # Unchanged by later versions.
    assert config["wp_prior_centre"] == config["wp_initial"] == 13.3
    assert adaptive_defaults(config) == {**DEFAULTS, "wp_a": 13.3}
    assert adaptive_defaults(None) == DEFAULTS  # The fixed control and legacy configs keep 10.
    obs = observations(200)
    legacy = {k: v for k, v in config.items() if k != "wp_prior_centre"}
    uncapped = {**config, "daily_scale_movement": 10.0}
    legacy_uncapped = {**legacy, "daily_scale_movement": 10.0}
    new, status, diag = fit_parameters(obs, adaptive_defaults(config), uncapped)
    old, old_status, old_diag = fit_parameters(obs, DEFAULTS, legacy_uncapped)
    assert status["wp"] == old_status["wp"] == "accepted"
    assert diag["wp_fit"] == pytest.approx(old_diag["wp_fit"])  # The data fit is unchanged.
    alpha, fitted = diag["alpha"], diag["wp_fit"]
    assert new["wp_a"] == pytest.approx(math.exp((1 - alpha) * math.log(13.3) + alpha * math.log(fitted)))
    assert old["wp_a"] == pytest.approx(math.exp((1 - alpha) * math.log(10.0) + alpha * math.log(fitted)))
    # Configurations frozen without the key keep the v1.32 rule exactly.
    assert (
        fit_parameters(obs, DEFAULTS, legacy)[0]
        == fit_parameters(obs, DEFAULTS, {**legacy, "wp_prior_centre": None})[0]
    )
