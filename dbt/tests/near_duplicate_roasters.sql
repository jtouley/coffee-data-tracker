-- Warn only (eval/dq/README.md, #12): a duplicate roaster is a registry fix (merge or drop one id), not a reason to
-- hold back this week's release, which already served the same duplicates last week.
{{ config(severity='warn', store_failures=true) }}
-- One roaster's catalog listed under two roaster_ids (an alias domain, a rebrand, a *.myshopify.com host beside the
-- custom domain), so its coffees are counted twice. Two roasters with listed, non-wholesale coffees are a pair when
-- they share at least near_duplicate_min_shared titles (lower case, anything but a-z0-9 as one space) and
--   * the shared titles are at least near_duplicate_min_containment of the smaller list, and
--   * the shared titles listed by at most near_duplicate_rare_roasters roasters are at least
--     near_duplicate_min_rare_containment of it, so that a few generic titles ("Colombia", "Decaf",
--     "House Blend") never make a pair.
-- One row per pair. On the 2026-11-02 release this was 37 pairs (every one labelled was a real duplicate); with the
-- host aliases resolved (eval/roaster_dedup) the 11-09 replay lists none.
-- A resolved alias (dim_roaster.status 'alias': the same host, or a hand-checked alias_of) is no longer a duplicate:
-- dim_coffee leaves aliases out, so what this lists is still to be decided (a rebrand whose old domain doesn't
-- redirect is set by hand in config/roasters.csv alias_of).
-- The titles are compared in ops_title_keys, and ops_shared_titles has a row for each title two roasters share
-- (contracts/models/check-steps.odcs.yaml).
with pairs as (
    select roaster_a, roaster_b, count(*) as shared,
           count(*) filter (where roasters <= {{ var('near_duplicate_rare_roasters') }}) as shared_rare
    from {{ ref('ops_shared_titles') }}
    group by roaster_a, roaster_b
)
select p.roaster_a, p.roaster_b, p.shared, p.shared_rare, sa.titles as titles_a, sb.titles as titles_b
from pairs p
inner join {{ ref('ops_roaster_titles') }} sa on sa.roaster_id = p.roaster_a
inner join {{ ref('ops_roaster_titles') }} sb on sb.roaster_id = p.roaster_b
where p.shared >= {{ var('near_duplicate_min_shared') }}
  and p.shared >= {{ var('near_duplicate_min_containment') }} * least(sa.titles, sb.titles)
  and p.shared_rare >= {{ var('near_duplicate_min_rare_containment') }} * least(sa.titles, sb.titles)
