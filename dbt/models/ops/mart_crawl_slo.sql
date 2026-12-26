-- Report only (tag report_only): `coffeedata build` builds it after the gate, so it can never hold back a release.
{{ config(tags=['report_only']) }}
-- The crawl success SLO (#96): more than crawl_slo_target (99%) of the known roasters fetched ok, as one aggregate
-- over every connector, measured every run. A benchmark, never a gate: nothing here fails a build (the owner's
-- decision, 2026-11-02; the gate's floors are run_ok_rate and adapter_ok_rate). The definition, and which stored
-- runs are scored, are dec_crawl_slo_roasters'.
--
-- One row per scored run (up to the run being built) and platform ('all': the SLO itself; a connector: where a
-- miss comes from), counted from dec_crawl_slo_roasters: the stored runs alone, never the clock or an earlier
-- build's output, so the same raw gives the same rows and an older run built again gives its numbers again.
-- is_build_run marks the run being built; mart_crawl_slo_profile is its row, as the build records it.
--   sli, sli_low, sli_high: ok / roasters, and its Wilson 95% interval (shares and ratios are rounded to 6 places).
--   met: sli is above the target. burn_rate: (1 - sli) / (1 - target); 1 spends the budget exactly as fast as the
--     target allows, and about crawl_slo_window_runs spends a whole window's budget in one run.
--   window_*: the window is anchored on the row's run, not on a date: that run and the scored runs before it,
--     crawl_slo_window_runs in all (fewer for the first runs), the same runs for every platform. A week with no
--     scored run is not in it (a crawl that never started spends no budget; the release's age reports that).
--     window_budget: the failures the target allows over the window's roasters. budget_remaining: the share of it
--     left, 1 - window_failed / window_budget (below 0: overspent).
{%- set target = var('crawl_slo_target') %}
{%- set z = 1.959964 %}
with counts as (
    -- a run's roasters and those it fetched, per platform and in all, and over the window that ends at the run
    select
        c.run_date, r.run_no, r.is_build_run, coalesce(c.platform, 'all') as platform,
        cast(count(*) as double) as roasters,
        cast(count(*) filter (where c.ok) as double) as ok,
        sum(cast(count(*) as double)) over budget_window as window_roasters,
        sum(cast(count(*) filter (where c.ok) as double)) over budget_window as window_ok
    from {{ ref('dec_crawl_slo_roasters') }} as c
    inner join {{ ref('dec_slo_runs') }} as r on r.run_date = c.run_date
    where c.counted
    group by grouping sets ((c.run_date, r.run_no, r.is_build_run, c.platform), (c.run_date, r.run_no, r.is_build_run))
    window budget_window as (
        partition by c.platform order by r.run_no
        range between {{ var('crawl_slo_window_runs') - 1 }} preceding and current row
    )
)
select
    run_date, platform, cast(roasters as bigint) as roasters, cast(ok as bigint) as ok,
    cast(roasters - ok as bigint) as failed,
    {{ covenant_round('ok / roasters', 6) }} as sli,
    {%- for name, sign in [('sli_low', '-'), ('sli_high', '+')] %}
    {%- set bound %}
        (
            ok / roasters + {{ z * z }} / (2 * roasters)
            {{ sign }} {{ z }} * sqrt(
                ok / roasters * (1 - ok / roasters) / roasters + {{ z * z }} / (4 * roasters * roasters)
            )
        ) / (1 + {{ z * z }} / roasters)
    {%- endset %}
    {{ covenant_round(bound, 6) }} as {{ name }},
    {%- endfor %}
    cast({{ target }} as double) as target,
    ok / roasters > {{ target }} as met,
    {{ covenant_round('(roasters - ok) / ((1 - ' ~ target ~ ') * roasters)', 6) }} as burn_rate,
    cast(least(run_no, {{ var('crawl_slo_window_runs') }}) as bigint) as window_runs,
    cast(window_roasters as bigint) as window_roasters,
    cast(window_roasters - window_ok as bigint) as window_failed,
    {{ covenant_round('window_ok / window_roasters', 6) }} as window_sli,
    {{ covenant_round('(1 - ' ~ target ~ ') * window_roasters', 6) }} as window_budget,
    {{ covenant_round(
        '1 - (window_roasters - window_ok) / ((1 - ' ~ target ~ ') * window_roasters)', 6
    ) }} as budget_remaining,
    is_build_run
from counts
