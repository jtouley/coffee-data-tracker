{%- set columns = var('compared_columns')['public_price_event'] | join(', ') %}
-- One row per price event only one of the two releases has (every column compared): removed, the previous release's;
-- added, this build's.
(
    select {{ columns }}, 'removed' as change from {{ ref('rpt_previous_events') }}
    except all
    select {{ columns }}, 'removed' as change from {{ ref('public_price_event') }}
)
union all by name
(
    select {{ columns }}, 'added' as change from {{ ref('public_price_event') }}
    except all
    select {{ columns }}, 'added' as change from {{ ref('rpt_previous_events') }}
)
