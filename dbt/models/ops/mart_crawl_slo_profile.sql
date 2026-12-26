-- Report only (tag report_only): `coffeedata build` builds it after the gate, so it can never hold back a release.
{{ config(tags=['report_only']) }}
-- The crawl success SLO of the run being built, as metric rows (#96): what the build appends to the lake's builds
-- table beside mart_build_profile's (quality.record_build), for the production health check to read. No build
-- reads them back. Empty when the run being built is not a scored run (dec_crawl_slo_roasters), or has none.
--   crawl_slo_roasters[:<platform>], crawl_slo_ok[:<platform>]: the counts; crawl_slo_share[:<platform>] and
--   crawl_slo_met[:<platform>] (1: above the target): the share; crawl_slo_burn_rate, crawl_slo_budget_remaining
--   and crawl_slo_window_runs: the error budget over the window that ends at this run.
--   crawl_slo_not_fetched:<outcome>: the run's counted roasters that weren't fetched ok, by how the run left them
--   (dec_crawl_slo_roasters.outcome: unavailable, quarantined, challenged, failed, not_attempted). Each outcome has
--   a row, 0 included, so a count that falls back to 0 is recorded too. They add up to roasters - ok: the why
--   behind a missed target, which the share alone doesn't give.
select
    'crawl_slo_' || m.name || case when s.platform = 'all' then '' else ':' || s.platform end as metric,
    m.value
from {{ ref('mart_crawl_slo') }} as s
cross join
    lateral (
        values
            ('roasters', cast(s.roasters as double), true), ('ok', cast(s.ok as double), true), ('share', s.sli, true),
            ('met', cast(cast(s.met as int) as double), true), ('burn_rate', s.burn_rate, false),
            ('budget_remaining', s.budget_remaining, false), ('window_runs', cast(s.window_runs as double), false)
    ) as m (name, value, per_platform)
where s.is_build_run and (m.per_platform or s.platform = 'all')
union all by name
select 'crawl_slo_not_fetched:' || o.outcome as metric, cast(count(r.roaster_id) as double) as value
from (values ('unavailable'), ('quarantined'), ('challenged'), ('failed'), ('not_attempted')) as o (outcome)
left join {{ ref('dec_crawl_slo_roasters') }} as r on r.outcome = o.outcome and r.counted and r.is_build_run
where exists (select 1 from {{ ref('mart_crawl_slo') }} as s where s.is_build_run)
group by o.outcome
