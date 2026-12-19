from __future__ import annotations

import copy
import json
import shutil
from datetime import timedelta

import pytest

from sleeper_nba.common import dt, iso
from sleeper_nba.evaluation import latest_grades, summarize
from sleeper_nba.models import DEFAULTS, adaptive_defaults
from sleeper_nba.pipeline import assign_instance, capture, grade, next_wake, refit, validate
from sleeper_nba.research import walk_forward
from sleeper_nba.site import build_site
from sleeper_nba.sources import HTTP, SourceError, espn_quotes, schedule
from sleeper_nba.storage import Ledger

AT = "2026-11-07T17:00:00+00:00"


class FixtureHTTP:
    def __init__(self, rows):
        self.rows = rows
        self.final = False
        self.correction = False
        self.at = AT
        self.fail = False
        self.summary_fail = False

    def request(self, url, params=None):
        if self.fail:
            raise SourceError("fixture outage")
        if "state/nba" in url:
            payload = {"season": "2026", "week": 3}
        elif "projections/nba" in url:
            payload = self.rows if "/2026/3" in url else []
        elif "scoreboard" in url:
            payload = {"events": [self.event()] if params["dates"] == "20261107" else []}
        elif "summary" in url:
            if self.summary_fail:
                raise SourceError("fixture summary outage")
            event = self.event()
            payload = {
                "header": {"competitions": [{**event["competitions"][0], "status": event["status"]}]},
                "pickcenter": [
                    {
                        "provider": {"name": "DraftKings"},
                        "moneyline": {
                            "home": {"open": {"odds": "-190"}, "close": {"odds": "-220"}},
                            "away": {"open": {"odds": "+160"}, "close": {"odds": "+180"}},
                        },
                    }
                ],
            }
        else:
            raise AssertionError(url)
        return {"url": url, "requested_at": self.at, "captured_at": self.at, "payload": payload}

    def event(self):
        return {
            "id": "fixture-1",
            "date": "2026-11-07T22:00Z",
            "season": {"type": 2, "year": 2027},
            "status": {
                "type": {
                    "state": "post" if self.final else "pre",
                    "name": "STATUS_FINAL" if self.final else "STATUS_SCHEDULED",
                    "completed": self.final,
                }
            },
            "competitions": [
                {
                    "competitors": [
                        {
                            "homeAway": "home",
                            "team": {"abbreviation": "BOS", "displayName": "Boston Celtics"},
                            "score": "125" if self.correction else "120" if self.final else "0",
                        },
                        {
                            "homeAway": "away",
                            "team": {"abbreviation": "NYK", "displayName": "New York Knicks"},
                            "score": "110" if self.final else "0",
                        },
                    ],
                    "odds": [
                        {
                            "provider": {"name": "Draft Kings"},
                            "moneyline": {
                                "home": {"close": {"odds": "-200"}},
                                "away": {"close": {"odds": "+170"}},
                            },
                            "pointSpread": {
                                "home": {"close": {"line": "-5.5", "odds": "-110"}},
                                "away": {"close": {"line": "+5.5", "odds": "-110"}},
                            },
                            "total": {
                                "over": {"close": {"line": "o225.5", "odds": "-110"}},
                                "under": {"close": {"line": "u225.5", "odds": "-110"}},
                            },
                        }
                    ],
                }
            ],
        }


def test_full_capture_grade_report_and_correction(root, rows, config, monkeypatch):
    http = FixtureHTTP(rows)
    # Use the fixture clock for capture, verification, and correction availability.
    monkeypatch.setattr("sleeper_nba.common.utcnow", lambda: dt(http.at))
    monkeypatch.setattr("sleeper_nba.pipeline.utcnow", lambda: dt(http.at))
    result = capture(root, config, http=http, now=dt(AT))
    assert result["forecasts"] == 2  # First and lock share the same valid capture.
    ledger = Ledger(root)
    forecasts = ledger.records("forecast")
    assert len(forecasts) == 2
    assert all(f["market_availability"] == "qualifying" for f in forecasts)
    assert all(f["variants"]["fixed"]["selections"] for f in forecasts)
    original = copy.deepcopy(forecasts)
    count = len(ledger.records())
    assert capture(root, config, http=http, now=dt(AT))["forecasts"] == 0
    assert len(ledger.records()) == count
    assert validate(root)["status"] == "valid"
    # No outcomes exist before verified completion.
    assert summarize(ledger.records())["forecast"] == {}
    http.final = True
    http.at = "2026-11-08T02:00:00+00:00"
    http.summary_fail = True
    outcome = grade(root, config, http=http)
    assert (outcome["graded"], outcome["closing_lines"]) == (2, 0)  # retried on the next run
    http.summary_fail = False
    assert grade(root, config, http=http)["closing_lines"] == 1
    (close,) = ledger.records("closing_line")
    assert close["moneyline"] == {"home": -220.0, "away": 180.0}
    assert close["open_moneyline"] == {"home": -190.0, "away": 160.0}
    assert close["unavailable_reason"] is None and close["game_id"] == "fixture-1"
    assert grade(root, config, http=http)["closing_lines"] == 0
    assert validate(root)["status"] == "valid"
    metrics = summarize(ledger.records())
    assert metrics["forecast"]["first:fixed"]["accuracy"] == 1
    # Games frozen in one capture share captured_at; reporting must not depend on ledger order.
    records = ledger.records()
    first = next(f for f in records if f["kind"] == "forecast" and f["stage"] == "first")
    twin = copy.deepcopy(first)
    twin["id"] += ":twin"
    twin["game"] = {**twin["game"], "tip_utc": "2026-11-07T23:30:00+00:00"}
    graded = copy.deepcopy(
        next(g for g in records if g["kind"] == "grade" and g["forecast_id"] == first["id"])
    )
    graded["id"] += ":twin"
    graded["forecast_id"] = twin["id"]
    for variant in graded["variants"].values():
        for selection in variant["selections"]:
            selection.update(outcome="loss", units=-1.0)
    synthetic = [*records, twin, graded]
    assert summarize(synthetic) == summarize(list(reversed(synthetic)))
    assert metrics["forecast"]["first:adaptive"]["margin"]["mae"] == 0
    assert grade(root, config, http=http)["graded"] == 0
    http.correction = True
    http.at = "2026-11-08T03:00:00+00:00"
    assert grade(root, config, http=http)["graded"] == 2
    assert len(ledger.records("result")) == 2
    assert all(g["result"]["home_score"] == 125 for g in latest_grades(ledger.records()).values())
    assert ledger.records("forecast") == original
    # One native game is far below the minimum; without the season history nothing refits.
    legacy = {k: v for k, v in config.items() if k != "calibration"}
    assert refit(root, legacy, now=dt(http.at))["calibration_versions"] == 0
    assert build_site(root)["pages"] == 4
    site_data = json.loads((root / "site" / "data.json").read_text())
    assert site_data["performance"]["forecast"]["first:fixed"]["n"] == 1
    assert "raw_rows" not in site_data["forecasts"][0]["raw"]
    assert "players" not in site_data["forecasts"][0]["raw"]
    assert site_data["forecasts"][0]["lineup"]
    assert set(site_data["forecasts"][0]["lineup"][0]) == {
        "name",
        "team",
        "projection_status",
        "points",
        "minutes",
        "injury_status",
    }
    assert walk_forward(root, config)["replay_rows"] == 4
    assert validate(root)["status"] == "valid"
    # Durable restore reproduces record counts and forecast hashes.
    backup = root / "restored"
    shutil.copytree(root / "data", backup / "data")
    assert Ledger(backup).records() == ledger.records()


def test_dry_run_has_no_writes(root, rows, config):
    before = sorted(p.relative_to(root) for p in root.rglob("*"))
    assert capture(root, config, dry_run=True, http=FixtureHTTP(rows), now=dt(AT))["forecasts"] == 2
    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before


def test_outage_preserves_accepted_forecasts(root, rows, config):
    http = FixtureHTTP(rows)
    capture(root, config, http=http, now=dt(AT))
    original = Ledger(root).records("forecast")
    http.fail = True
    result = capture(root, config, http=http, now=dt(AT))
    assert result["status"] == "sleeper_unavailable"
    assert Ledger(root).records("forecast") == original
    # Retry outage is idempotent as well.
    capture(root, config, http=http, now=dt(AT))
    assert Ledger(root).records("forecast") == original


def test_schedule_change_retires_then_reschedules(game):
    original, schedules = assign_instance(game, [])
    shifted = {**game, "tip_utc": "2026-11-07T23:00:00+00:00", "schedule_revision": "r2"}
    new, additions = assign_instance(shifted, schedules)
    assert new["instance_id"] != original["instance_id"]
    assert any(a["kind"] == "retired" for a in additions)
    minor = {**game, "tip_utc": "2026-11-07T22:10:00+00:00", "schedule_revision": "r3"}
    same, additions = assign_instance(minor, schedules)
    assert same["instance_id"] == original["instance_id"]
    assert not any(a["kind"] == "retired" for a in additions)


def test_tip_revision_after_start_keeps_the_played_instance(game):
    original, schedules = assign_instance(game, [])
    for state, name in (("in", "STATUS_IN_PROGRESS"), ("post", "STATUS_FINAL")):
        late = {
            **game,
            "tip_utc": "2026-11-07T22:40:00+00:00",
            "status": state,
            "status_name": name,
            "schedule_revision": "late-" + state,
        }
        same, additions = assign_instance(late, schedules)
        assert same["instance_id"] == original["instance_id"]
        assert not any(a["kind"] == "retired" for a in additions)
        (flag,) = [a for a in additions if a["kind"] == "quality"]
        assert flag["code"] == "tip_revision_after_start" and flag["reported_tip"] == late["tip_utc"]
        # Seen again, the change is not flagged twice.
        again, more = assign_instance(late, schedules + additions)
        assert not any(a["kind"] == "quality" for a in more)
    # A postponement still retires the instance whatever the status.
    postponed = {**game, "status": "post", "status_name": "STATUS_POSTPONED", "schedule_revision": "pp"}
    _, additions = assign_instance(postponed, schedules)
    assert [a["reason"] for a in additions if a["kind"] == "retired"] == ["postponed_or_cancelled"]


def test_final_reported_with_a_moved_tip_is_graded_not_voided(root, rows, config, monkeypatch):
    class Moved(FixtureHTTP):
        def event(self):
            event = super().event()
            if self.final:
                event["date"] = "2026-11-07T22:30Z"  # Start time rewritten after the game.
            return event

    http = Moved(rows)
    monkeypatch.setattr("sleeper_nba.pipeline.utcnow", lambda: dt(http.at))
    capture(root, config, http=http, now=dt(AT))
    http.final = True
    http.at = "2026-11-08T02:00:00+00:00"
    assert grade(root, config, http=http)["graded"] == 2
    records = Ledger(root).records()
    assert not any(r["kind"] == "retired" for r in records)
    grades = latest_grades(records).values()
    assert all(not g["void"] and g["result"]["home_score"] == 120 for g in grades)
    assert [r["code"] for r in records if r["kind"] == "quality"] == ["tip_revision_after_start"]
    assert grade(root, config, http=http)["graded"] == 0
    assert validate(root)["status"] == "valid"


def test_v1_32_scales_an_over_240_team_down_before_the_team_terms(root, rows, config):
    assert config["matchup"]["team_minutes_cap"] == 240
    extra = {**rows[0], "player_id": "BOS-extra", "player": {"full_name": "Fixture BOS extra"}}
    http = FixtureHTTP([*rows, extra])  # BOS: 9 x 30 = 270 minutes, 135 points.
    capture(root, config, http=http, now=dt(AT))
    first = next(f for f in Ledger(root).records("forecast") if f["stage"] == "first")
    assert first["raw"]["home_score"] == 135 and first["raw"]["team_minutes"]["BOS"] == 270
    fixed, adaptive = first["variants"]["fixed"], first["variants"]["adaptive"]
    assert fixed["scoring"]["home_score"] == 135  # Raw and the fixed control are unchanged.
    adjustment = adaptive["matchup_adjustment"]
    assert adjustment["home_minutes_scale"] == pytest.approx(240 / 270)
    assert adjustment["away_minutes_scale"] == 1.0  # NYK at 240 minutes is untouched.
    expected = 135 * 240 / 270 + adjustment["home_correction"]
    assert adaptive["scoring"]["home_score"] == pytest.approx(expected)
    assert validate(root)["status"] == "valid"


def test_v1_32_capped_score_validates_against_a_fitted_team_version(root, rows, config, monkeypatch):
    # Regression (22 November 2026): validation reproduced fitted-team scores without the
    # 240-minute cap, so a team projected above 240 minutes failed "Matchup score not reproducible".
    extra = {**rows[0], "player_id": "BOS-extra", "player": {"full_name": "Fixture BOS extra"}}
    http = FixtureHTTP([*rows, extra])  # BOS: 270 minutes.
    http.at = "2026-11-07T21:40:00Z"
    monkeypatch.setattr("sleeper_nba.common.utcnow", lambda: dt(http.at))
    monkeypatch.setattr("sleeper_nba.pipeline.utcnow", lambda: dt(http.at))
    refit(root, config, now=dt(http.at))
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 1
    adaptive = Ledger(root).records("forecast")[0]["variants"]["adaptive"]
    assert not adaptive["matchup_id"].startswith("matchup-defaults:")
    assert adaptive["matchup_adjustment"]["home_minutes_scale"] == pytest.approx(240 / 270)
    assert validate(root)["status"] == "valid"


def test_postponement_voids_research_selections(root, rows, config):
    http = FixtureHTTP(rows)
    capture(root, config, http=http, now=dt(AT))
    ledger = Ledger(root)
    forecast = ledger.records("forecast")[0]
    ledger.append(
        [
            {
                "id": "retired:" + forecast["instance_id"],
                "kind": "retired",
                "instance_id": forecast["instance_id"],
                "at": AT,
                "reason": "postponed",
            }
        ]
    )
    grade(root, config, http=http)
    grades = latest_grades(ledger.records())
    assert all(g["void"] for g in grades.values())
    assert all(
        s["outcome"] == "void"
        for g in grades.values()
        for v in g["variants"].values()
        for s in v["selections"]
    )
    assert not summarize(ledger.records())["forecast"]


def test_espn_parser_timestamp_and_line_pairing(rows):
    http = FixtureHTTP(rows)
    games, _ = schedule(http, "2026-11-07")
    game, event = games[0]
    quotes = espn_quotes(game, event)
    assert len(quotes) == 3
    assert all(q["captured_at"] == AT and q["updated_at"] is None for q in quotes)
    assert next(q for q in quotes if q["market"] == "ats")["line"] == -5.5
    event["competitions"][0]["odds"][0]["pointSpread"]["away"]["close"]["line"] = "6.5"
    assert not any(q["market"] == "ats" for q in espn_quotes(game, event))


def test_bounded_http_failure(monkeypatch):
    import httpx

    calls = []
    http = HTTP()

    def bad(*args, **kwargs):
        calls.append(1)
        raise httpx.ConnectError("failure")

    monkeypatch.setattr(http.client, "get", bad)
    monkeypatch.setattr("sleeper_nba.sources.time.sleep", lambda _: None)
    with pytest.raises(SourceError):
        http.request("https://api.sleeper.app/v1/state/nba")
    assert len(calls) == 3
    http.close()


def test_daily_refit_manifest_and_future_application(root, config):
    from sleeper_nba.common import digest
    from sleeper_nba.models import active_calibration

    # A configuration frozen before v1.24: native games of its own tag only.
    config = {k: v for k, v in config.items() if k != "calibration"}

    ledger = Ledger(root)
    additions = []
    for i in range(35):
        captured = dt(AT) - timedelta(days=40 - i)
        tip = captured + timedelta(hours=5)
        verified = tip + timedelta(hours=3)
        instance = f"training-{i}"
        game = {
            "game_id": str(i),
            "instance_id": instance,
            "tip_utc": iso(tip),
            "slate_date": tip.date().isoformat(),
            "status": "post",
            "status_name": "STATUS_FINAL",
            "completed": True,
            "competition_class": "regular",
        }
        additions.extend(
            [
                {
                    "id": "schedule:" + instance,
                    "kind": "schedule",
                    "instance_id": instance,
                    "at": iso(verified),
                    "game": game,
                },
                {
                    "id": "forecast:" + instance,
                    "kind": "forecast",
                    "instance_id": instance,
                    "stage": "first",
                    "provenance": "native",
                    "captured_at": iso(captured),
                    "game": {**game, "status": "pre"},
                    "raw": {"margin": 4, "total": 230},
                    "config": {"methodology": config["methodology"]},
                    "variants": {"adaptive": {"scoring": {"margin": 4, "total": 230}}},
                },
                {
                    "id": "result:" + instance,
                    "kind": "result",
                    "instance_id": instance,
                    "verified_at": iso(verified),
                    "home_score": 120 if i % 3 else 105,
                    "away_score": 110,
                },
            ]
        )
    ledger.append(additions)
    now = dt(AT)
    assert refit(root, config, now=now)["calibration_versions"] == 1
    cal = ledger.records("calibration")[0]
    assert cal["training_count"] == 35
    assert cal["manifest"][-1]["weight"] == 1
    assert digest(cal["config"]) == cal["config_hash"]
    assert (
        active_calibration(ledger.records(), "first", iso(now - timedelta(seconds=1)))["params"] == DEFAULTS
    )
    assert active_calibration(ledger.records(), "first", iso(now))["id"] == cal["id"]
    assert active_calibration(ledger.records(), "lock", iso(now))["params"] == DEFAULTS
    assert refit(root, config, now=now)["calibration_versions"] == 0


def test_v1_24_calibration_starts_from_the_season_replay_and_scores_locks(root, config):
    from sleeper_nba.models import active_calibration
    from sleeper_nba.season import calibration_observations

    ledger = Ledger(root)
    now = dt("2026-11-08T13:00:00+00:00")
    replayed = calibration_observations(ledger.records(), root, config, iso(now))
    # No native game exists, yet the season's replayed games already exceed the minimum.
    assert len(replayed) >= config["minimum_games"]
    assert all(o["provenance"] == "replay" and dt(o["verified_at"]) <= now for o in replayed)
    # Only results usable at the cutoff are read.
    early = calibration_observations(ledger.records(), root, config, "2026-10-24T13:00:00+00:00")
    assert 0 < len(early) < len(replayed)
    assert [o["game_id"] for o in early] == [o["game_id"] for o in replayed][: len(early)]

    assert refit(root, config, now=now)["calibration_versions"] == 1
    cal = ledger.records("calibration")[0]
    assert cal["stage"] == "first" and cal["training_count"] == len(replayed)
    assert cal["statuses"]["wp"] == "accepted"
    # The registered daily cap still applies: one step of at most 10% from the default,
    # which from v1.33 is the configured prior centre (13.3), not 10.
    start = adaptive_defaults(config)["wp_a"]
    assert start == config["wp_prior_centre"] == 13.3
    assert 0.9 * start <= cal["params"]["wp_a"] <= 1.1 * start and cal["params"]["wp_a"] != start
    records = ledger.records()
    method = config["methodology"]
    # Locks are scored with the first-stage calibration; no lock-only version is created.
    assert active_calibration(records, "lock", iso(now), method, config)["id"] == cal["id"]
    assert active_calibration(records, "lock", iso(now), method)["params"] == DEFAULTS
    assert active_calibration(records, "first", iso(now - timedelta(seconds=1)), method, config)[
        "params"
    ] == adaptive_defaults(config)
    assert refit(root, config, now=now)["calibration_versions"] == 0
    assert validate(root)["status"] == "valid"


def test_late_lock_is_qualifying_and_immutable(root, rows, config):
    # Frozen v1.20.1 policy: locks were accepted until strictly before tip.
    config = {**config, "lock_policy": "five_hours_to_tip_v1"}
    http = FixtureHTTP(rows)
    http.at = "2026-11-07T21:59:59+00:00"
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 2
    forecasts = Ledger(root).records("forecast")
    lock = next(f for f in forecasts if f["stage"] == "lock")
    assert lock["lead_hours"] == pytest.approx(1 / 3600)
    assert all(m["eligible"] for m in lock["variants"]["adaptive"]["markets"])
    assert validate(root)["status"] == "valid"
    http.at = "2026-11-07T22:00:00+00:00"
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 0
    assert Ledger(root).records("forecast") == forecasts


def test_latest_pregame_fallback_survives_tip_invalid_feed_and_outage(root, rows, config):
    from sleeper_nba.matchup import load_previews

    http = FixtureHTTP(rows)
    http.at = "2026-11-07T16:00:00+00:00"
    capture(root, config, http=http, now=dt(http.at))
    http.at = "2026-11-07T16:30:00+00:00"
    capture(root, config, http=http, now=dt(http.at))
    saved = load_previews(root)["forecasts"]
    assert len(saved) == 1 and dt(saved[0]["captured_at"]) == dt(http.at)
    assert saved[0]["lineup"] and "player_id" not in saved[0]["lineup"][0]
    assert all(not v["selections"] and v["recommendations"] for v in saved[0]["variants"].values())
    assert not any(f["stage"] == "lock" for f in Ledger(root).records("forecast"))
    http.rows = []
    http.at = "2026-11-07T21:00:00+00:00"
    capture(root, config, http=http, now=dt(http.at))
    assert load_previews(root)["forecasts"] == saved
    http.at = "2026-11-07T22:00:00+00:00"
    capture(root, config, http=http, now=dt(http.at))
    assert load_previews(root)["forecasts"] == saved
    http.fail = True
    capture(root, config, http=http, now=dt(http.at))
    assert load_previews(root)["forecasts"] == saved
    build_site(root)
    data = json.loads((root / "site" / "data.json").read_text())
    assert data["previews"] == saved  # Remains visible after tip, without new bets.
    assert len(Ledger(root).records("forecast")) == 1


def test_watcher_wakes_at_lock_target_retries_in_window_and_ticks(root, rows, config):
    # Pins the v2 narrow window, which still governs every lock frozen under it (v1.29 adds late locks).
    config = {**config, "lock_policy": "five_hours_15min_v2"}
    http = FixtureHTTP(rows)
    http.at = "2026-11-07T15:00:00+00:00"
    capture(root, config, http=http, now=dt(http.at))  # First snapshot; lock target is 17:00.
    ledger = Ledger(root)

    def wake(at, **kwargs):
        return next_wake(ledger.records(), config, dt(at), **kwargs)

    assert wake("2026-11-07T15:00:00+00:00") == {"seconds": 600, "reason": "tick", "game_id": None}
    near = wake("2026-11-07T16:56:00+00:00")
    assert near == {"seconds": 245, "reason": "lock_target", "game_id": "fixture-1"}
    assert wake("2026-11-07T16:59:59.500000+00:00")["seconds"] == 15  # Floor; never a busy loop.
    assert wake("2026-11-07T17:03:00+00:00")["reason"] == "lock_window_open"
    assert wake("2026-11-07T17:03:00+00:00", retry_seconds=60)["seconds"] == 60
    assert wake("2026-11-07T17:15:01+00:00")["reason"] == "tick"  # Window closed.
    # Schedule-aware pace: slow when no game is near, brisk from 8h before tip.
    assert wake("2026-11-07T09:00:00+00:00") == {"seconds": 3600, "reason": "idle_tick", "game_id": None}
    early = wake("2026-11-07T13:40:00+00:00")
    assert early == {"seconds": 1200, "reason": "active_start", "game_id": "fixture-1"}
    assert wake("2026-11-07T14:00:00+00:00")["reason"] == "tick"
    assert wake("2026-11-07T23:30:00+00:00")["reason"] == "tick"  # In play, awaiting the final.
    assert wake("2026-11-08T04:00:01+00:00")["reason"] == "idle_tick"  # Bounded even with no result.
    assert wake("2026-11-07T09:00:00+00:00", idle_seconds=120)["seconds"] == 600  # Never below the tick.
    count = len(ledger.records())

    http.at = "2026-11-07T17:00:05+00:00"
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 1
    lock = next(f for f in ledger.records("forecast") if f["stage"] == "lock")
    assert lock["lead_hours"] == pytest.approx(5 - 5 / 3600)
    assert lock["config"]["lock_policy"] == "five_hours_15min_v2"
    assert wake("2026-11-07T17:03:00+00:00")["reason"] == "tick"  # Locked; nothing left to chase.
    assert len(ledger.records()) == count + 2  # Frozen lock and its source candidate.
    assert validate(root)["status"] == "valid"
    http.final = True
    http.at = "2026-11-08T00:40:00+00:00"
    grade(root, config, http=http)
    assert wake("2026-11-08T00:41:00+00:00")["reason"] == "idle_tick"  # Graded; nothing near.


def test_capture_after_narrow_window_records_a_missed_lock(root, rows, config):
    # Pins the v2 narrow window, which still governs every lock frozen under it (v1.29 adds late locks).
    config = {**config, "lock_policy": "five_hours_15min_v2"}
    http = FixtureHTTP(rows)
    http.at = "2026-11-07T16:00:00+00:00"
    early = FixtureHTTP([])
    early.at = http.at
    capture(root, config, http=early, now=dt(http.at))
    http.at = "2026-11-07T17:15:01+00:00"
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 1
    ledger = Ledger(root)
    assert [f["stage"] for f in ledger.records("forecast")] == ["first"]
    assert sum(q["code"] == "missed_lock" for q in ledger.records("quality")) == 1


def test_methodology_transition_captures_fresh_forecasts_once(root, rows, config):
    http = FixtureHTTP(rows)
    previous = copy.deepcopy(config)
    previous["methodology"] = "sleeper_only_v1_22"
    assert capture(root, previous, http=http, now=dt(AT))["forecasts"] == 2
    originals = copy.deepcopy(Ledger(root).records("forecast"))
    http.at = "2026-11-07T17:01:00+00:00"
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 2
    forecasts = Ledger(root).records("forecast")
    assert all(f in forecasts for f in originals)
    current = [f for f in forecasts if f["methodology"] == config["methodology"]]
    assert len(current) == 2
    assert all(f["captured_at"] == http.at for f in current)
    assert len({f["id"] for f in forecasts}) == 4
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 0
    validate(root)


def test_cutoff_replay_rejects_wrong_candidate_price_or_settlement(root, config, rows):
    from sleeper_nba.audit import replay_ledger

    class UnpricedHTTP(FixtureHTTP):
        def event(self):
            event = super().event()
            event["competitions"][0]["odds"] = []
            return event

    early = UnpricedHTTP(rows)
    early.at = "2026-11-07T16:00:00Z"
    assert capture(root, config, http=early, now=dt(early.at))["forecasts"] == 0
    http = FixtureHTTP(rows)
    capture(root, config, http=http, now=dt(AT))
    http.final = True
    http.at = "2026-11-08T02:00:00Z"
    grade(root, config, http=http)
    records = Ledger(root).records()
    assert validate(root)["audit"]["snapshot_candidate"] == 2
    first = next(r for r in records if r["kind"] == "forecast" and r["stage"] == "first")
    candidate = first["candidate_id"]
    first["candidate_id"] = next(
        r["id"] for r in records if r["kind"] == "snapshot_candidate" and r["id"] != candidate
    )
    with pytest.raises(ValueError, match="earliest eligible"):
        replay_ledger(root, records)
    first["candidate_id"] = candidate
    market = first["variants"]["adaptive"]["markets"][0]
    market["prices"]["home"] += 1
    with pytest.raises(ValueError, match="forecast and price"):
        replay_ledger(root, records)
    market["prices"]["home"] -= 1
    grade_record = next(r for r in records if r["kind"] == "grade" and r["forecast_id"] == first["id"])
    grade_record["variants"]["adaptive"]["selections"][0]["units"] += 1
    with pytest.raises(ValueError, match="grade differs"):
        replay_ledger(root, records)
    with pytest.raises(ValueError, match="missing grade"):
        replay_ledger(root, [r for r in records if r is not grade_record])


def test_cutoff_replay_refits_confidence_from_independent_history(root, config):
    from sleeper_nba.audit import replay_ledger

    refit(root, config, now=dt("2026-11-08T13:00:00Z"))
    records = Ledger(root).records()
    version = next(r for r in records if r["kind"] == "calibration")
    original = version["params"]["wp_a"]
    # Optimizer drift between CPUs and SciPy builds stays within tolerance.
    version["params"]["wp_a"] = original * (1 + 5e-7)
    replay_ledger(root, records)
    version["params"]["wp_a"] = original + 0.25
    with pytest.raises(ValueError, match="confidence fit"):
        replay_ledger(root, records)
    version["manifest"][0]["verified_at"] = "2026-11-09T00:00:00Z"
    with pytest.raises(ValueError, match="confidence training history"):
        replay_ledger(root, records)


def test_frozen_first_replays_both_fits_raw_price_and_revised_grade(root, config, rows, monkeypatch):
    from sleeper_nba.audit import replay_ledger

    http = FixtureHTTP(rows)
    http.at = "2026-11-07T21:40:00Z"
    monkeypatch.setattr("sleeper_nba.common.utcnow", lambda: dt(http.at))
    monkeypatch.setattr("sleeper_nba.pipeline.utcnow", lambda: dt(http.at))
    assert refit(root, config, now=dt(http.at))["calibration_versions"] == 1
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 1
    forecast = Ledger(root).records("forecast")[0]
    adaptive = forecast["variants"]["adaptive"]
    assert adaptive["matchup_training_count"] > 0 and adaptive["training_count"] >= config["minimum_games"]
    assert adaptive["selections"][0]["odds"] == -200
    http.final = True
    http.at = "2026-11-08T02:00:00Z"
    grade(root, config, http=http)
    http.correction = True
    http.at = "2026-11-08T03:00:00Z"
    grade(root, config, http=http)
    audit = validate(root)["audit"]
    assert audit["grade"] == 2
    assert audit["legacy_without_candidate_history"] == audit["legacy_results_without_raw_event"] == 0

    records = Ledger(root).records()
    team_fit = next(r for r in records if r["kind"] == "matchup_calibration")
    team_fit["manifest"][0]["actual_home_score"] += 1
    with pytest.raises(ValueError, match="team training history"):
        replay_ledger(root, records)


@pytest.mark.parametrize("failure", ["missing_score", "reversed_sides", "different_team"])
def test_final_source_is_settled_against_frozen_teams(root, rows, config, monkeypatch, failure):
    class FinalFeed(FixtureHTTP):
        def event(self):
            raw = super().event()
            if self.final and not self.correction:
                home, away = raw["competitions"][0]["competitors"]
                if failure == "missing_score":
                    home.pop("score")
                elif failure == "reversed_sides":
                    home["homeAway"], away["homeAway"] = "away", "home"
                else:
                    away["team"]["abbreviation"] = "POR"
            return raw

    http = FinalFeed(rows)
    monkeypatch.setattr("sleeper_nba.common.utcnow", lambda: dt(http.at))
    monkeypatch.setattr("sleeper_nba.pipeline.utcnow", lambda: dt(http.at))
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 2
    http.final = True
    http.at = "2026-11-08T02:00:00Z"
    ledger = Ledger(root)
    grade(root, config, http=http)
    validate(root)
    build_site(root)
    data = json.loads((root / "site/data.json").read_text())
    if failure == "reversed_sides":
        assert len(data["grades"]) == 2
        for g in data["grades"].values():
            assert (g["result"]["home_score"], g["result"]["away_score"]) == (120, 110)
            assert g["variants"]["adaptive"]["selections"][0]["units"] == 0.5
    else:
        assert not data["grades"] and not ledger.records("result")
    http.correction = True
    http.at = "2026-11-08T03:00:00Z"
    grade(root, config, http=http)
    assert grade(root, config, http=http)["graded"] == 0
    validate(root)
    build_site(root)
    data = json.loads((root / "site/data.json").read_text())
    assert len(data["grades"]) == 2
    for g in data["grades"].values():
        assert (g["result"]["home_score"], g["result"]["away_score"]) == (125, 110)
        for v in g["variants"].values():
            pick = v["selections"][0]
            assert pick["side"] == "home" and pick["outcome"] == "win" and pick["units"] == 0.5
    row = next(r for r in data["season"]["rows"] if r["game_id"] == "fixture-1")
    assert (row["home"], row["actual_home_score"], row["away"], row["actual_away_score"]) == (
        "BOS",
        125,
        "NYK",
        110,
    )


@pytest.mark.parametrize("failed_dates", [{"20261106"}, {"20261106", "20261107", "20261108"}, set()])
def test_watcher_run_reports_partial_and_total_schedule_outages(
    root, rows, monkeypatch, failed_dates, capsys
):
    from sleeper_nba.cli import main

    class Feed(FixtureHTTP):
        def request(self, url, params=None):
            if "scoreboard" in url and params["dates"] in failed_dates:
                raise SourceError("fixture outage")
            return super().request(url, params)

    http = Feed(rows)
    monkeypatch.setattr("sleeper_nba.pipeline.HTTP", lambda: http)
    monkeypatch.setattr("sleeper_nba.pipeline.utcnow", lambda: dt(AT))
    monkeypatch.setattr("sleeper_nba.common.utcnow", lambda: dt(AT))
    if failed_dates:
        with pytest.raises(SystemExit) as stopped:
            main(["--root", str(root), "run"])
        assert stopped.value.code == 1
    else:
        main(["--root", str(root), "run"])
    report = json.loads(capsys.readouterr().out)
    assert {d.replace("-", "") for d in report["capture"]["schedule_failures"]} == failed_dates
    assert report["validation"]["status"] == "valid"
    assert report["capture"]["forecasts"] == (0 if "20261107" in failed_dates else 2)


def test_v1_29_late_lock_after_a_failed_on_time_window(root, rows, config):
    from sleeper_nba.pipeline import lock_outcomes
    from sleeper_nba.site import summarize_lock_outcomes

    early = FixtureHTTP([])  # No valid projection through the on-time window.
    early.at = "2026-11-07T16:00:00+00:00"
    capture(root, config, http=early, now=dt(early.at))
    early.at = "2026-11-07T17:05:00+00:00"
    capture(root, config, http=early, now=dt(early.at))
    ledger = Ledger(root)
    assert not ledger.records("forecast")
    # During the late window the watcher ticks instead of retrying every minute.
    late_wake = next_wake(ledger.records(), config, dt("2026-11-07T17:20:00+00:00"))
    assert late_wake["seconds"] == 600 and late_wake["reason"] in ("tick", "late_lock_window")
    on_time_wake = next_wake(ledger.records(), config, dt("2026-11-07T17:05:00+00:00"))
    assert on_time_wake["reason"] == "lock_window_open"
    http = FixtureHTTP(rows)
    http.at = "2026-11-07T18:30:00+00:00"
    capture(root, config, http=http, now=dt(http.at))
    lock = next(f for f in ledger.records("forecast") if f["stage"] == "lock")
    assert lock["lock_timing"] == "late" and lock["lead_hours"] == pytest.approx(3.5)
    assert lock["variants"]["adaptive"]["selections"]  # A late lock is a tracked, graded forecast.
    assert not any(q["code"] == "missed_lock" for q in ledger.records("quality"))
    assert validate(root)["status"] == "valid"
    (outcome,) = lock_outcomes(ledger.records(), config, dt("2026-11-07T21:00:00+00:00")).values()
    assert outcome["status"] == "locked" and outcome["late"] is True
    (row,) = summarize_lock_outcomes({outcome["instance_id"]: outcome})
    assert (row["games"], row["locked"], row["late"], row["missed"]) == (1, 1, 1, 0)


def test_validate_allows_refit_float_ulp_drift_in_matchup_score(root, rows, config, monkeypatch):
    # Regression (19 December 2026): roster-weighted refits can differ by ~1 ULP (~1.4e-14)
    # across BLAS/runner builds; validate() should tolerate 1e-10 float noise like matchup_calibration,
    # while still rejecting real score discrepancies.
    http = FixtureHTTP(rows)
    http.at = "2026-11-07T21:40:00Z"
    monkeypatch.setattr("sleeper_nba.common.utcnow", lambda: dt(http.at))
    monkeypatch.setattr("sleeper_nba.pipeline.utcnow", lambda: dt(http.at))
    refit(root, config, now=dt(http.at))
    assert capture(root, config, http=http, now=dt(http.at))["forecasts"] == 1

    from sleeper_nba import matchup

    orig_apply = matchup.apply

    def apply_with_ulp(raw, game, version, settings=None):
        score, adj = orig_apply(raw, game, version, settings)
        return {**score, "home_score": score["home_score"] + 1.4210854715202004e-14}, adj

    monkeypatch.setattr("sleeper_nba.pipeline.matchup.apply", apply_with_ulp)
    assert validate(root)["status"] == "valid"

    def apply_with_real_drift(raw, game, version, settings=None):
        score, adj = orig_apply(raw, game, version, settings)
        return {**score, "home_score": score["home_score"] + 1e-6}, adj

    monkeypatch.setattr("sleeper_nba.pipeline.matchup.apply", apply_with_real_drift)
    with pytest.raises(ValueError, match="Matchup score not reproducible"):
        validate(root)
