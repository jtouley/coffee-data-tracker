{#- The anomaly bands (build_metrics_in_band, fill_and_freshness_in_band, adapter_volume_in_band): the metrics of
    mart_build_profile that `banded` (a condition on r.metric) selects, each against median +/- band_k x 1.4826 x
    MAD of its values in the recent passing builds since the last reset, or the minimum half-width when that is
    wider (band_min_volume_halfwidth x the median for a volume metric, else `min_share_halfwidth`, by default
    band_min_share_halfwidth). The volume metrics are judged both sides, every other metric (a share or a ratio)
    only below. A per-adapter metric (adapter_<name>:<adapter>) is judged only when this build's adapter has at
    least min_adapter_roasters roasters with a catalog. One row per metric out of band. The rules are in
    tests/build_metrics_in_band.sql. -#}
{% macro metrics_out_of_band(banded, min_share_halfwidth=none) -%}
-- depends_on: {{ ref('int_build_marks') }}
-- depends_on: {{ ref('int_metric_bands') }}
-- depends_on: {{ ref('mart_build_profile') }}
{# The refs below sit inside the var check (as_of_run); the three lines above declare them whatever the vars, so a
    test that calls this macro depends on its models in dbt's graph (docs/dbt/CONVENTION.md, section 5). #}
{%- set share_halfwidth = min_share_halfwidth if min_share_halfwidth is not none else var('band_min_share_halfwidth') %}
{%- if var('accept_volume_change') %}
{{ covenant_skips_if('true', 'the change of volume was accepted for this build') }}
select 1 as skipped where false
{%- elif var('as_of_run') %}
{{ covenant_skips_if('not exists (from ' ~ ref('int_metric_bands') ~ ' where builds >= ' ~ var('band_min_builds') ~ ')', 'too few builds passed before this one for a band') }}
select
    r.metric, r.value as current_value, b.median_value, b.mad, b.builds,
    r.metric in ('listed_coffees', 'in_stock_coffees', 'roasters_with_coffee') as is_volume,
    greatest(
        {{ var('band_k') }} * 1.4826 * b.mad,
        case
            when is_volume then {{ var('band_min_volume_halfwidth') }} * abs(b.median_value) else {{ share_halfwidth }}
        end
    ) as halfwidth
from {{ ref('mart_build_profile') }} as r
inner join {{ ref('int_metric_bands') }} as b on b.metric = r.metric
left join {{ ref('mart_build_profile') }} as n
    on n.metric = regexp_replace(r.metric, '^adapter_[a-z_]+:', 'adapter_roasters:')
where
    ({{ banded }})
    and b.builds >= {{ var('band_min_builds') }}
    and (not regexp_matches(r.metric, '^adapter_[a-z_]+:') or n.value >= {{ var('min_adapter_roasters') }})
    and (current_value < b.median_value - halfwidth or (is_volume and current_value > b.median_value + halfwidth))
    -- a build that is itself a reset (a new accept override, or --accept-volume-change above) is not judged
    and not exists (
        select 1 from {{ ref('mart_build_profile') }} as o
        where o.metric = 'accepted_overrides'
            and o.value > (select max(accepted_overrides) from {{ ref('int_build_marks') }})
    )
{% else %}
{{ covenant_not_evaluated('no run was named to check (as_of_run)') }}
{% endif %}
{%- endmacro %}
