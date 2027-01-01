"""
Tell the sync event streams that something changed (see core/services/sync_events.py).

The change feed's triggers send a notification on the `drive_sync` channel, which PostgreSQL
delivers to the listening processes only when the transaction commits, and once per distinct
payload in a transaction: a folder of a thousand new files sends one. A payload is the parent
path of what changed (`p:<path>`, its own path for a root), the user (`u:<id>`) or the team
(`t:<name>`) whose accesses changed, and the item itself (`i:<id>`) when it is shared on its own:
who sees only that item of a folder hears of it, never of its siblings.

PostgreSQL refuses a payload of 8,000 bytes or more, and with it the user's change: a path is cut
to its first 200 levels (of 37 bytes). The streams of the roots above still wake.
"""

import re

from django.db import migrations

SYNC_XID_TRIGGER = """
CREATE OR REPLACE FUNCTION drive_item_sync_xid() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'INSERT'
        OR (NEW.title, NEW.deleted_at, NEW.hard_deleted_at, NEW.upload_state, NEW.blob_id,
            NEW.size, NEW.mimetype, NEW.type, NEW.link_reach, NEW.link_role, NEW.target_id)
           IS DISTINCT FROM
           (OLD.title, OLD.deleted_at, OLD.hard_deleted_at, OLD.upload_state, OLD.blob_id,
            OLD.size, OLD.mimetype, OLD.type, OLD.link_reach, OLD.link_role, OLD.target_id)
        OR (CASE WHEN nlevel(NEW.path) > 1 THEN subpath(NEW.path, nlevel(NEW.path) - 2, 1) END)
           IS DISTINCT FROM
           (CASE WHEN nlevel(OLD.path) > 1 THEN subpath(OLD.path, nlevel(OLD.path) - 2, 1) END)
    THEN
        NEW.sync_xid := pg_current_xact_id()::text::bigint;
        PERFORM pg_notify('drive_sync', 'p:' || drive_sync_parent(NEW.path));
        -- A new item is shared by nobody yet: its accesses notify when they come.
        IF TG_OP = 'UPDATE' AND nlevel(NEW.path) > 1 AND (
            EXISTS (SELECT 1 FROM drive_item_access WHERE item_id = NEW.id)
            OR EXISTS (SELECT 1 FROM drive_link_trace WHERE item_id = NEW.id)
        ) THEN
            PERFORM pg_notify('drive_sync', 'i:' || NEW.id::text);
        END IF;
    ELSE
        NEW.sync_xid := OLD.sync_xid;
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;
"""

# The change log holds what an item row cannot tell: a move (its old path), a restore, a purge,
# and the accesses and link traces, whoever writes them.
NOTIFY_FUNCTIONS = """
CREATE OR REPLACE FUNCTION drive_sync_parent(path ltree) RETURNS text AS $$
    SELECT CASE WHEN nlevel(path) > 1 THEN subpath(path, 0, LEAST(nlevel(path) - 1, 200))::text
           ELSE path::text END
$$ LANGUAGE sql IMMUTABLE;

CREATE OR REPLACE FUNCTION drive_item_change_log_notify() RETURNS trigger AS $$
BEGIN
    IF NEW.path IS NOT NULL THEN
        PERFORM pg_notify('drive_sync', 'p:' || drive_sync_parent(NEW.path));
    END IF;
    IF NEW.user_id IS NOT NULL THEN
        PERFORM pg_notify('drive_sync', 'u:' || NEW.user_id::text);
    END IF;
    IF NEW.team <> '' THEN
        PERFORM pg_notify('drive_sync', 't:' || NEW.team);
    END IF;
    RETURN NULL;
END
$$ LANGUAGE plpgsql;

CREATE TRIGGER drive_item_change_log_notify
AFTER INSERT ON drive_item_change_log
FOR EACH ROW EXECUTE FUNCTION drive_item_change_log_notify();
"""

# The function as migration 0047 wrote it, without the notifications.
PREVIOUS_SYNC_XID_TRIGGER = re.sub(
    r"        PERFORM pg_notify.*?(?=    ELSE\n)", "", SYNC_XID_TRIGGER, flags=re.DOTALL
)

DROP_NOTIFY_FUNCTIONS = """
DROP TRIGGER IF EXISTS drive_item_change_log_notify ON drive_item_change_log;
DROP FUNCTION IF EXISTS drive_item_change_log_notify();
DROP FUNCTION IF EXISTS drive_sync_parent(ltree);
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0049_presence"),
    ]

    operations = [
        migrations.RunSQL(NOTIFY_FUNCTIONS, DROP_NOTIFY_FUNCTIONS),
        migrations.RunSQL(
            SYNC_XID_TRIGGER,
            PREVIOUS_SYNC_XID_TRIGGER,
        ),
    ]
