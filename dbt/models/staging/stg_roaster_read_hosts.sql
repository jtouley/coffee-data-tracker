-- Each host a roaster's products were read under (roaster_id, host key), from every stored product's url: a
-- cross-domain move to one of them is grandfathered (macro move_held). The rule is macros/roaster_alias.sql's
-- read_hosts, which registry.STATE_SQL renders over the same raw rows.
{{ read_hosts(ref('base_snapshots')) }}
