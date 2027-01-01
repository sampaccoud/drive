from django.db import migrations, models

# A content of one 16 MiB block has the SHA-256 of its SHA-256 as content hash: the existing
# blobs of this size get it from their key without a read. A task computes the other ones.
FILL_ONE_BLOCK_BLOBS = """
UPDATE drive_blob
SET content_hash = encode(sha256(decode(hash, 'hex')), 'hex')
WHERE content_hash IS NULL AND size <= 16777216
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0045_blobmigration_blobsource"),
    ]

    operations = [
        migrations.AddField(
            model_name="blob",
            name="content_hash",
            field=models.CharField(
                blank=True,
                db_index=True,
                help_text=(
                    "SHA-256 of the SHA-256 digests of the 16 MiB blocks of the content, or "
                    "empty until a task computes it for a large file."
                ),
                max_length=64,
                null=True,
                verbose_name="content hash",
            ),
        ),
        migrations.RunSQL(FILL_ONE_BLOCK_BLOBS, migrations.RunSQL.noop),
    ]
