"""
Let an item be kept off computers (Item.sync_forbidden, see core/services/sync_forbidden.py).

A trigger logs each change of the field in the change log of the sync clients, for the item and
for the restricted folders placed below it, whoever writes it: a client that has them removes
them, or lists them again. The streams of the users who have only that item are told.
"""

from django.contrib.postgres.indexes import GistIndex
from django.db import migrations, models

SYNC_FORBIDDEN_TRIGGER = """
CREATE OR REPLACE FUNCTION drive_item_sync_forbidden_log() RETURNS trigger AS $$
DECLARE
    concerned record;
BEGIN
    FOR concerned IN
        WITH RECURSIVE found AS (
            SELECT NEW.id AS id, NEW.path::text AS path
            UNION
            SELECT target.id, target.path::text
            FROM found
            JOIN drive_item restriction
                ON restriction.path <@ found.path::ltree AND restriction.type = 'restriction'
            JOIN drive_item target ON target.id = restriction.target_id
        )
        SELECT id, path FROM found
    LOOP
        INSERT INTO drive_item_change_log (sync_xid, created_at, item_id, kind, path, team)
        VALUES (pg_current_xact_id()::text::bigint, now(), concerned.id, 'sync_changed',
                concerned.path::ltree, '');
        PERFORM pg_notify('drive_sync', 'i:' || concerned.id::text);
    END LOOP;
    RETURN NULL;
END
$$ LANGUAGE plpgsql;

CREATE TRIGGER drive_item_sync_forbidden_log
AFTER UPDATE OF sync_forbidden ON drive_item
FOR EACH ROW WHEN (OLD.sync_forbidden IS DISTINCT FROM NEW.sync_forbidden)
EXECUTE FUNCTION drive_item_sync_forbidden_log();
"""

DROP_SYNC_FORBIDDEN_TRIGGER = """
DROP TRIGGER IF EXISTS drive_item_sync_forbidden_log ON drive_item;
DROP FUNCTION IF EXISTS drive_item_sync_forbidden_log();
"""


class Migration(migrations.Migration):
    # The index of a large table is built without locking its writes.
    atomic = False

    dependencies = [
        ("core", "0050_sync_notify"),
    ]

    operations = [
        migrations.AddField(
            model_name="item",
            name="sync_forbidden",
            field=models.BooleanField(
                default=False,
                db_default=False,
                help_text=(
                    "Nobody may sync this item, or what it contains, to a computer. It stays "
                    "in Drive on the web."
                ),
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddIndex(
                    model_name="item",
                    index=GistIndex(
                        fields=["path"],
                        condition=models.Q(sync_forbidden=True),
                        name="item_sync_forbidden_path_idx",
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS item_sync_forbidden_path_idx "
                    "ON drive_item USING gist (path) WHERE sync_forbidden",
                    "DROP INDEX CONCURRENTLY IF EXISTS item_sync_forbidden_path_idx",
                ),
            ],
        ),
        migrations.AlterField(
            model_name="itemchangelog",
            name="kind",
            field=models.CharField(
                choices=[
                    ("moved", "Moved"),
                    ("restored", "Restored"),
                    ("purged", "Purged"),
                    ("access_added", "Access added"),
                    ("access_changed", "Access changed"),
                    ("access_removed", "Access removed"),
                    ("link_added", "Link opened"),
                    ("link_removed", "Link forgotten"),
                    ("sync_changed", "Sync allowed or forbidden"),
                ],
                max_length=20,
            ),
        ),
        migrations.RunSQL(SYNC_FORBIDDEN_TRIGGER, DROP_SYNC_FORBIDDEN_TRIGGER),
    ]
