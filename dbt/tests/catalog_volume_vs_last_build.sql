-- The ref to int_past_builds below sits inside a var check (it is read only without var baseline_build); this line
-- keeps the dependency whatever the vars (docs/dbt/CONVENTION.md, section 5).
-- depends_on: {{ ref('int_past_builds') }}
-- A pipeline-wide break must not be published: listed coffees, in-stock coffees and roasters may move at most
-- volume_tolerance from the release customers get now (var baseline_build; after a rollback that is not the newest
-- passing build), or else the last build whose tests all passed. The first build has nothing to compare with.
{% if var('accept_volume_change') %}
{{ covenant_skips_if('true', 'the change of volume was accepted for this build') }}
{% elif var('baseline_build') %}
{{ covenant_judges_if("exists (from " ~ ref('base_builds') ~ " where kind = 'metric' and value > 0 and build_id = '" ~ var('baseline_build') ~ "')", 'the build to compare with has no figures on record') }}
{% else %}
{{ covenant_skips_if('not exists (from ' ~ ref('int_past_builds') ~ ')', 'no build passed before this one') }}
{% endif %}
with last_build as (
    {% if var('baseline_build') %}
    select '{{ var("baseline_build") }}' as build_id
    {% else %}
    select build_id from {{ ref('int_past_builds') }} order by built_at desc, build_id desc limit 1
    {% endif %}
)
select p.metric, previous.value as previous_value, p.value as current_value
from {{ ref('mart_build_profile') }} p
inner join {{ ref('base_builds') }} previous on previous.unique_id = p.metric
inner join last_build l on l.build_id = previous.build_id
where previous.kind = 'metric'
  and p.metric in ('listed_coffees', 'in_stock_coffees', 'roasters_with_coffee')
  and previous.value > 0
  and abs(p.value - previous.value) / previous.value > {{ var('volume_tolerance') }}
