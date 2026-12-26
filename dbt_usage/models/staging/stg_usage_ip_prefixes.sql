-- One row per event: its IP prefix, as masked at collection (IPv4 /24, IPv6 /40). The only model besides raw that
-- holds the prefix, and only int_usage_location reads it (ip_prefix_only_in_location; design section 4). Ephemeral:
-- nothing is stored here, the prefix stays in raw alone.
select cast(event_id as varchar) as event_id, cast(ip_prefix as varchar) as ip_prefix
from {{ usage_raw() }}
{{ one_copy_per_event() }}
