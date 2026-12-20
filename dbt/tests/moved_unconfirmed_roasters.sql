-- Warn (eval/redirect_moves): a roaster held at a domain it moved to. Its home page redirects off its own site to a
-- host the owner hasn't confirmed and its products were never read under (macros/roaster_alias.sql, move_held), so
-- it isn't crawled (status moved_unconfirmed; registry.STATE_SQL decides the same). A lapsed domain bought by a
-- stranger redirects too (2026-12-14: kairoscoffeeroaster.com to a gambling site), so the crawl never adopts a new
-- domain on the redirect's word. One row per held roaster, with the host it moved to: the weekly triage confirms a
-- real move (the admin's POST /api/roasters/{roaster_id}/move), points a rebrand to a roaster already listed with
-- alias_of, or flags a takeover not a roaster in the admin (RUNBOOK, "Held moves"). Warn only: a held store is safe,
-- just not read.
{{ config(severity='warn', store_failures=true) }}
select s.roaster_id, s.roaster_name, s.host as moved_to, s.platform, s.last_probed, s.last_ok_run
from {{ ref('int_roaster_state') }} s
where s.status = 'moved_unconfirmed'  -- an alias is never crawled anyway: its store is its canonical id's
