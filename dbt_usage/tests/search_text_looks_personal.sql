-- The detector (design section 3): searches per week whose text looks like an email address, a phone number or a
-- card number. It returns only the week, the pattern's name and the count, never the text, and fails at any count
-- above 0; usage_build turns that into the triage alert "N searches in week W matched the <pattern> pattern" and
-- nothing more. Bots count too: the text is stored either way. store_failures stays off (dbt_project.yml), so no
-- failing row is ever written anywhere. One query over the searches, so no table keeps what it flags.
{{ config(severity='error', store_failures=false) }}
select s.week, p.pattern, count(*) as searches
from {{ ref('stg_usage_events') }} as s,
    unnest([
        case when {{ looks_like_email('s.query') }} then 'email' end,
        case when {{ looks_like_phone('s.query') }} then 'phone' end,
        case when {{ looks_like_card('s.query') }} then 'card' end
    ]) as p(pattern)
where s.query is not null and p.pattern is not null
group by s.week, p.pattern
