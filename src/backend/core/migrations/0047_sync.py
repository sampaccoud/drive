import django.db.models.functions.comparison
import django_ltree.fields
from django.db import migrations, models

# Stamp an item with its transaction when a field a sync client sees changes. The parent counts,
# not the full path: moving a folder changes the path of its descendants, not their parent.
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
    ELSE
        NEW.sync_xid := OLD.sync_xid;
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

CREATE TRIGGER drive_item_sync_xid
BEFORE INSERT OR UPDATE ON drive_item
FOR EACH ROW EXECUTE FUNCTION drive_item_sync_xid();
"""

# The accesses and the roots opened through a link, however they are written, bulk included.
ACCESS_TRIGGERS = """
CREATE OR REPLACE FUNCTION drive_item_access_change_log() RETURNS trigger AS $$
DECLARE
    access record;
    change text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        access := OLD;
        change := CASE TG_TABLE_NAME WHEN 'drive_link_trace' THEN 'link_removed'
                  ELSE 'access_removed' END;
    ELSIF TG_OP = 'INSERT' THEN
        access := NEW;
        change := CASE TG_TABLE_NAME WHEN 'drive_link_trace' THEN 'link_added'
                  ELSE 'access_added' END;
    ELSIF TG_TABLE_NAME = 'drive_item_access' AND NEW.role IS DISTINCT FROM OLD.role THEN
        access := NEW;
        change := 'access_changed';
    ELSE
        RETURN NULL;
    END IF;
    INSERT INTO drive_item_change_log (sync_xid, created_at, item_id, kind, path, user_id, team)
    SELECT pg_current_xact_id()::text::bigint, now(), item.id, change, item.path, access.user_id,
           CASE TG_TABLE_NAME WHEN 'drive_item_access' THEN to_jsonb(access)->>'team'
           ELSE '' END
    FROM drive_item item WHERE item.id = access.item_id;
    RETURN NULL;
END
$$ LANGUAGE plpgsql;

CREATE TRIGGER drive_item_access_change_log
AFTER INSERT OR UPDATE OR DELETE ON drive_item_access
FOR EACH ROW EXECUTE FUNCTION drive_item_access_change_log();

CREATE TRIGGER drive_link_trace_change_log
AFTER INSERT OR DELETE ON drive_link_trace
FOR EACH ROW EXECUTE FUNCTION drive_item_access_change_log();
"""

DROP_ACCESS_TRIGGERS = """
DROP TRIGGER IF EXISTS drive_item_access_change_log ON drive_item_access;
DROP TRIGGER IF EXISTS drive_link_trace_change_log ON drive_link_trace;
DROP FUNCTION IF EXISTS drive_item_access_change_log();
"""

DROP_SYNC_XID_TRIGGER = """
DROP TRIGGER IF EXISTS drive_item_sync_xid ON drive_item;
DROP FUNCTION IF EXISTS drive_item_sync_xid();
"""


class Migration(migrations.Migration):
    # The index of a large table is built without locking its writes.
    atomic = False

    dependencies = [
        ("core", "0046_blob_content_hash"),
    ]

    operations = [
        migrations.CreateModel(
            name="ItemChangeLog",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "sync_xid",
                    models.BigIntegerField(
                        db_default=django.db.models.functions.comparison.Cast(
                            django.db.models.functions.comparison.Cast(
                                models.Func(function="pg_current_xact_id"), models.TextField()
                            ),
                            models.BigIntegerField(),
                        ),
                        db_index=True,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("item_id", models.UUIDField()),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("moved", "Moved"),
                            ("restored", "Restored"),
                            ("purged", "Purged"),
                            ("access_added", "Access added"),
                            ("access_changed", "Access changed"),
                            ("access_removed", "Access removed"),
                            ("link_added", "Link opened"),
                            ("link_removed", "Link forgotten"),
                        ],
                        max_length=20,
                    ),
                ),
                ("path", django_ltree.fields.PathField(blank=True, null=True)),
                ("user_id", models.UUIDField(blank=True, null=True)),
                ("team", models.CharField(blank=True, max_length=100)),
            ],
            options={
                "verbose_name": "Item change",
                "verbose_name_plural": "Item changes",
                "db_table": "drive_item_change_log",
            },
        ),
        migrations.AddField(
            model_name="item",
            name="sync_xid",
            field=models.BigIntegerField(
                blank=True,
                editable=False,
                help_text=(
                    "Transaction of the last change a sync client sees, set by a database "
                    "trigger."
                ),
                null=True,
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddIndex(
                    model_name="item",
                    index=models.Index(fields=["sync_xid"], name="drive_item_sync_xid_idx"),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS drive_item_sync_xid_idx "
                    "ON drive_item (sync_xid)",
                    "DROP INDEX CONCURRENTLY IF EXISTS drive_item_sync_xid_idx",
                ),
            ],
        ),
        migrations.RunSQL(SYNC_XID_TRIGGER, DROP_SYNC_XID_TRIGGER),
        migrations.RunSQL(ACCESS_TRIGGERS, DROP_ACCESS_TRIGGERS),
        migrations.CreateModel(
            name='SyncLogPurge',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('purged_below', models.BigIntegerField(help_text='Every change logged by a transaction below this id was deleted.')),
                ('purged_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'verbose_name': 'Change log purge',
                'verbose_name_plural': 'Change log purges',
                'db_table': 'drive_sync_log_purge',
            },
        ),
    ]
