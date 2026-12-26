{#- One row per event of raw (usage_raw), over its columns as stored. Both staging models over raw end in it, so they keep
    the same copy of an event the collector stored twice (event_id is its retry id). The order leaves no tie: the
    earliest received_at, then the row's content (md5 of its JSON; received_at as a plain UTC timestamp, so the text
    doesn't depend on the session's zone), then the file's name, which is the only thing two copies of one retry can
    differ in. It is written into both because a table of the copies kept would hold the masked address, which only raw
    does (design section 4). -#}
{% macro one_copy_per_event() -%}
where event_id is not null
qualify row_number() over (
    partition by event_id
    order by
        cast(received_at as timestamp),
        md5(to_json(struct_pack(
            event, surface, release, device, query, cities, states, origin, process, state, in_stock, sort, results_n,
            zero_results, roaster_id, coffee_id, rank, source, referrer_domain, utm_source, utm_medium, utm_campaign,
            ip_prefix, bot
        ))),
        parse_filename(filename)
) = 1
{%- endmacro %}
