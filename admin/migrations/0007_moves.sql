-- The owner's confirmed cross-domain moves (POST /api/roasters/{roaster_id}/move): a roaster whose home page
-- redirects off its own site to a host its products were never read under is held, never crawled, until the owner
-- confirms that host for it (dbt and the crawl: macros/roaster_alias.sql, move_held). One row per change: `confirm`
-- names the host, `undo` takes the roaster's confirmation back (host null). The latest row per roaster is in effect.
-- A confirmation reaches the crawl and the build once a draft carrying it is published (the snapshot's `moves`, dbt
-- var confirmed_moves). Append-only like every control table.
create table control.move_confirmations (
    id         bigserial primary key,
    roaster_id text not null,
    action     text not null check (action in ('confirm', 'undo')),
    host       text check ((action = 'confirm') = (host is not null)),
    reason     text not null check (length(reason) between 3 and 500),
    actor      text not null,
    client     text not null default 'ui',
    at         timestamptz not null default now()
);
create index move_confirmations_roaster on control.move_confirmations (roaster_id, id desc);
create trigger move_confirmations_append_only before update or delete or truncate on control.move_confirmations
    for each statement execute function control.append_only();
