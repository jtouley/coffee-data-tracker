-- One row: int_escaped_tags as a map, a tag as the lake has it to its decoded form (null when no tag has a '&').
-- decode_tags_with looks a list of tags up in it.
select count(*) as escaped_tags, map_from_entries(list(struct_pack(k := raw_tag, v := tag) order by raw_tag)) as tag_map
from {{ ref('int_escaped_tags') }}
