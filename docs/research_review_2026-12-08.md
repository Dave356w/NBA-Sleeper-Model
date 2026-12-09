# Model research review, 8 December 2026

Owner-requested sanity checks and research questions about the v1.33 model, run on 8 December 2026.
Everything here is retrospective research. Nothing changed a forecast, selection, grade, ledger
record, configuration or the public record, and no finding below has been adopted. Under the
repository rules, adopting any of them would need a prospective, versioned methodology change that
the owner authorizes; several would also add an external scoring feature.

**Data.**
- 2026–27: the pooled v1.33 season record, 303 games from 22 October to 7 December. That is
  189 replayed games plus 114 live games since 20 November, rerun walk-forward with the production
  code. The rerun reproduces the published log loss of 0.6138.
- 2025–26, used as a second season where noted: 1,225 games from Sleeper's archived projections,
  with results and closing moneylines from nba-matchups' reconstructed ledger. The archive can't
  show when each value was set, so its projections may contain late news. It has no total lines.
- Player outcomes come from ESPN box scores.

**Statistics.** Unless stated otherwise:
- ranges are 95% bootstraps that resample whole slates (Eastern tip dates);
- "walk-forward" means fitted only on earlier slates;
- negative changes in log loss or average miss (MAE) mean better than production.

Only the guard/wing/big study (section 4) is committed as a reproducible script:
`research/gwb_structure_study.py`, with its inputs in `research/inputs/` and its output in
`research/output/gwb_structure_study_2026-27.json`. The other sections record the results of
exploratory scripts that were not committed.

## Summary

Production v1.33 is close to the best setting tested, and the model works as intended. None of
these improves forecasts robustly across both seasons:
- the prior or decay settings;
- rolling team terms;
- win-loss record, rest or travel;
- day of the week or NBA Cup games;
- scoring with the lock snapshot;
- redistributing low-minute players;
- any guard/wing/big feature.

The one recurring issue is the size of the predicted spread:
- This season the model's margins and totals vary too much. The margin slope of actual on
  predicted is 0.77, and predicted margins of 13+ points come in 6.6 points short.
- Last season they varied too little (slope 1.12).
- A fix tuned to one season hurts the other.

## 1. Season performance (2026–27, 303 games)

| | Model | Market |
|---|---|---|
| Picked the winner | 67.0% | — |
| Log loss | 0.614 | 0.609 |
| Margin MAE | 10.87 | 10.51 |
| Total MAE | 14.92 | 14.49 |

**Overall**
- Win chances are calibrated: picks got 67.1% on average and won 67.0%.
- Margins are unbiased overall (−0.14 points).
- A 50/50 average of model and market (log loss 0.607) beats either alone.

**Live games (114)**
- Log loss is 0.637 for the model, against 0.652 for the market and 0.667 for the fixed control.
- The market also got worse in this stretch (0.55 → 0.67).

**Spread of predictions**
- Margin slope is 0.77 over the season: 0.50 live and 0.99 on replayed games.
- The market's live margin slope is 0.59, so most of the live compression is a hard stretch of
  games rather than the model.
- Total slope is 0.65, against 0.95 for the market. The model's totals vary too much on top of
  the period effect.

**Team residuals**
- No team's average miss is outside chance.
- Team averages vary less than noise (chi-square 15.7 against about 30 expected).
- A team's first-half miss predicts the opposite in its second half (correlation −0.51; the
  market's is −0.19). That fits team terms chasing recent results, most clearly for offense.

**Disagreements with the market**
- When the model and market pick different winners (36 games), the model wins 17 and loses 19.
- Where the model differs from the market by 5+ points, results move back toward the market.
- On home court the model is closer than the market: home teams won 52.0%, the model predicted
  52.5% and the market 55.0%.

## 2. Team terms, priors and decay

**Replay without team terms**

| Version (2026–27) | Log loss | Margin MAE | Total MAE | Margin slope |
|---|---|---|---|---|
| Production | 0.6138 | 10.87 | 14.90 | 0.77 |
| Defense terms only | 0.6202 | 10.88 | 14.81 | 0.79 |
| No team terms | 0.6183 | 10.80 | 14.84 | 0.86 |
| Raw Sleeper | 0.6171 | 10.78 | 14.93 | 0.87 |

Removing the team terms is not clearly better or worse: log loss +0.0045 [−0.006, +0.015].

**Prior and decay grid**

The grid covered 48 settings: decay of 25, 40 or 60 days × defense priors of 20/40/80/160 ×
offense priors of 20/40/80/160.

| Setting (decay/defense/offense) | 2026–27 log loss change | 2025–26 log loss change |
|---|---|---|
| 60/80/20 (best this season) | −0.0018 [−0.008, +0.005] | — |
| 60/80/40 | −0.0002 | −0.0011 [−0.004, +0.002] |
| 60/160/160 | +0.0028 | −0.0034 |
| No team terms | +0.0045 | −0.0040 |

- The offense prior is the trade-off. Raising it moves slopes toward 1 but costs win-chance
  accuracy this season.
- Last season the effect reverses: Sleeper's raw margins varied too little (slope 1.38), so
  widening them helped.
- Only 60/80/40 is better than production in both seasons, and both gains are within noise.

**Recommendation:** keep production.

**Rolling team terms instead of fitted ones**
- A blend toward rolling points scored and allowed helps this season and significantly hurts
  margins last season (+0.15 to +0.21 points).
- Short-window residual versions chase noise: margins worsen by about 0.5 points in both seasons.
- A 20-game residual version with 25% weight is the only one safe in both seasons
  (−0.002 / −0.001 in log loss). It is a cruder copy of the fitted terms and ignores opponent
  strength.

## 3. Other signals tested

**Win-loss record**
- Adds nothing. Walk-forward log loss changes by +0.0003 last season and +0.0019 this season.
- Teams winning more than their point differential suggests give back 0.7–1.3 points per 10
  points of win %, but it doesn't improve forecasts.

**Rest and back-to-backs**
- Sleeper already accounts for rest. Teams on a back-to-back miss the model by −0.5 ± 1.4 points
  last season and −0.1 ± 2.6 this season.
- A walk-forward back-to-back adjustment changes log loss by +0.0000 and +0.0013.

**Home court and travel**
- The home-court miss is within noise in both seasons, and no team has a consistent home edge.
- Visitors flying east do 1.6–2.3 points worse per time zone, and the market misses this too.
- An adjustment for eastbound time zones only changes log loss by −0.0003 and −0.0010. The full
  travel set is worse.

**Day of the week**
- No effect. Permutation p-values are 0.59–0.84.

**NBA Cup**
- Group games are level with the market (pooled log loss 0.583 for both).
- Favorites beat their predicted margin by 2.3 points more than in non-Cup games over the same
  weeks (permutation p = 0.10).
- Recheck after next season.

**Cycles**
- Neither teams nor players show cycles, momentum or a hot hand. The next-game correlation of team
  misses is −0.02 to +0.04.
- This season, player minutes misses carry over one game (+0.12). The cause is the early game-day
  snapshot.

**Does Sleeper follow carryover?**
- In last season's archive, minutes follow real carryover exactly.
- This season's earliest game-day snapshot under-reacts: it moves 0.16 minutes per minute of miss
  against 0.40 of real carryover. By the lock it moves 0.22 against 0.31.

**Scoring with the lock snapshot**
- Not better on the 125 games that have a lock: log loss +0.0064 [−0.018, +0.031], margin −0.04.

**Dropping low-minute players and rescaling the rest**
- Worse at every threshold in both seasons.
- At 8+ minutes, margins get significantly worse (+0.11 to +0.28 points this season).

**Team over/under trends**
- Team total tendencies don't persist: the first-half to second-half correlation is +0.02 last
  season and −0.46 this season.
- Following them walk-forward makes totals worse at every strength.

**nba-matchups composite model**
- On 302 shared games, the composite's log loss is worse than the Sleeper model's:
  0.6216 against 0.6135 (+0.0081 [−0.015, +0.030]).
- A 50/50 average of the two scores 0.6122.
- The composite's margins have a better slope (0.92 against 0.77).

## 4. Guard / wing / big structure

**Grouping (Sleeper `fantasy_positions`)**
- Guard: only PG/SG eligible.
- Wing: SF eligible and not C.
- Big: C eligible, or PF without SF.

Sections 4.1–4.4 cover both seasons. Sections 4.5–4.8 cover 2026–27 only, at the owner's
instruction, and are reproduced by `research/gwb_structure_study.py`.

**4.1 Projection error**
- Every group is over-projected by about 4% this season. Last season the figures were 1.6% for
  guards, 2.4% for wings and 4.3% for bigs.
- The groups' errors offset each other inside a team (pairwise correlations of −0.2 to −0.4).
  Team-total error is 12.5–13.3 points, against 17–18 if the groups were independent.

**4.2 Grid of 9 profile cells (wing share × big share)**
- Worse in every version.
- This season every version makes margins significantly worse, by +0.03 to +0.20 points.

**4.3 Profile matchups and model stability**
- Error size and log loss relative to the market don't depend on how different the two teams'
  profiles are. None of the 24 permutation p-values is below 0.10.

**4.4 Wing-heavy effect**
- Wing-heavy teams beat the model's margin by +0.83 per SD of wing gap last season and +0.46 this
  season.
- Walk-forward, it worsens log loss in every version, by +0.0004 to +0.0032.
- Learning the effect on last season and applying it to this season costs +0.0015.

**4.5 Group point correction and scaling**
- Actual divided by projected points is 0.959 for guards, 0.960 for wings and 0.958 for bigs.
  Relative to the team-wide ratio that is 1.000, 1.001 and 0.998.
- The gap comes from minutes: projected and actual points per minute match.
- Bigs' actual-on-projected slope is 0.92.
- Walk-forward, mix-only scaling worsens margin MAE by +0.03 to +0.05 and log loss by +0.002 to
  +0.004.
- Absolute scaling double-counts the over-projection the model already removes: total MAE goes
  from 14.54 to 15.6–17.0.
- Last season's final group factors applied to this season: log loss ±0.0001.

**4.6 Market total**
- Higher combined big share leans over: +2.0 points per SD [+0.3, +3.8] on the closing line,
  permutation p = 0.07.
- That is one of six measures tested (p ≈ 0.4 after correction).
- The model already moves its total the same way (+0.8).
- Walk-forward, big share hits 54.8% of over/under picks, against 52.2% for taking every under,
  over 186 games.

**4.7 Market spread**
- No relationship. Home-minus-away share correlations with the cover margin are −0.03 to +0.03,
  with p-values of 0.58–0.96.

**4.8 Median outcomes by profile**
- Wing-heavy teams win 54% and guard-heavy teams 47%. The model expected 53% and 48%.
- After the model, the differences vanish: margin p = 0.70, total p = 0.73, wins p = 0.74.

**Conclusion:** within-team position structure carries no usable signal beyond Sleeper's team
projection and the team terms. Close this line of research.

## Things worth watching

- The spread of predicted margins and totals as live games accumulate:
  - the 13+ margin overshoot;
  - the model's total slope against the market's.
- The NBA Cup favorite margin, after next season's group stage.
- Eastbound travel and the big-share over lean on totals. Both are weak; recheck with more data.

## Addendum, 9 December 2026: defense and concentration

These are follow-up owner questions on the same data and conventions. The 2026–27 parts are
reproduced by the scripts named below, which read the inputs pinned for section 4 and write text
output to `research/output/`. The 2025–26 parts used the uncommitted hindsight Sleeper archive.

### 5.1 Does a team's defense vary with the opponent's G/W/B profile?

No. This is 2026–27 only (`research/gwb_defense_profile_diagnostic.py`, 606 team-games, about 20
per team).

| Opponent share | Spread of team effects vs noise (per SD) | Permutation p |
|---|---|---|
| Guard | 2.8 vs 2.9 | 0.46 |
| Wing | 3.0 vs 2.9 | 0.18 |
| Big | 2.6 vs 2.9 | 0.76 |

- Each team's sensitivity is unstable between halves of its games: correlations of −0.14 to
  +0.17, against a noise band of about ±0.36.
- A walk-forward team × profile adjustment worsens team-points MAE at every shrinkage, by up to
  +0.19 points.

### 5.2 G/W/B defense terms instead of the single defense term

Worse. This is 2026–27 only (`research/gwb_defense_fit_replay.py`): defense switched off, then
refitted walk-forward per team with a 25-day decay, scored on 243 games after a warm-up.

| Version | Log loss | Margin MAE |
|---|---|---|
| Production | 0.6215 | 11.03 |
| No defense term | 0.6195 | 10.97 |
| One number per team, n0 = 40 | 0.6227 | 10.99 |
| G/W/B, n0 = 20 | 0.6437 | 11.24 |
| G/W/B, n0 = 40 | 0.6314 | 11.09 |

- G/W/B is significantly worse than production at every prior strength.
- Against one percentage per team at the same prior, the split costs +0.009 to +0.031 in log loss.
- A team's guard, wing and big terms correlate at +0.4 to +0.6, so the split mostly adds noise.

### 5.3 Top-heavy vs balanced offenses

No signal across seasons (`research/top_heavy_diagnostic.py` for 2026–27). Concentration is each
team's top-1, top-3 or top-5 share of Sleeper projected points, controlling for both teams'
projected points.

| Per 1 SD of top-1 share | 2026–27 | 2025–26 |
|---|---|---|
| Own points vs model | **−1.07** | −0.21 |
| Cover vs closing spread | **−1.26** | +0.01 |
| Game total vs model | **−1.45** | −0.74 |

Bold figures have 95% ranges that exclude zero.

- This season top-heavy teams fell short of the model and the closing spread, but none of it
  repeats last season.
- Walk-forward margin corrections from the top-3 share difference:
  - 2026–27: log loss +0.013 [+0.000, +0.026], worse.
  - 2025–26: within ±0.0005 of production.
- Backing the more balanced team against the closing spread:
  - 2026–27: hit 54–62%, but the rule was chosen in-sample.
  - 2025–26: the same rule fixed in advance hit 48–52%, below the 52.4% break-even.

### 5.4 Weighting the opponent's defense term by the offense's concentration

No. `research/defense_concentration_weight_replay.py` covers 2026–27; tercile cut points come
from 2025–26.

**Realized weight on the defense term** (1 means production applies it at the right size):

| | 2025–26 | 2026–27 |
|---|---|---|
| All teams | 1.06 [0.62, 1.48] | 0.25 [−0.78, 1.24] |
| Change per SD more top-heavy | +0.03 [−0.29, +0.39] | +0.75 [+0.09, +1.54] |
| Balanced / middle / top-heavy | 0.81 / 1.09 / 1.25 | −0.65 / 0.03 / 1.28 |

Top-heavy offenses respond at least as much as balanced ones, the opposite of the hypothesis that
they need less of the adjustment.

**Less for top-heavy offenses:**
- Top-heavy 0, middle 0.5, balanced 1 worsens 2025–26 log loss by +0.0038 (significant).
- In 2026–27 it gains no more than shrinking every team's defense term by half.

**More for top-heavy offenses:**
- Tercile weights of 1.25 to 2.0 are within ±0.002 in log loss in both seasons.
- Smooth versions worsen 2025–26 margins by +0.025 to +0.080 (significant).
- Learning the slope on 2025–26 (+0.029 per SD) and applying it to 2026–27 changes log loss by
  −0.0001.

**Conclusion:** keep one defense term per team, applied in full to every offense. Concentration
and position structure don't refine it.
