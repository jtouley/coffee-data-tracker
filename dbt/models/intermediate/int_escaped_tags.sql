-- One row per distinct tag in the lake that holds a '&', with its decoded form (macros/html_entities.sql). Tags are
-- decoded here and nowhere else, each once: a few thousand of them, where the snapshots repeat them in every run.
select t.raw_tag, {{ decode_html_entities('t.raw_tag') }} as tag
from {{ ref('base_snapshots') }} as s
cross join unnest(s.tags) as t (raw_tag)
where contains(t.raw_tag, '&')
group by t.raw_tag
