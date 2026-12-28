"""Converge freshly migrated and pre-existing Bull Put order links."""

from alembic import op

revision = "20261228_0027"
down_revision = "20261228_0026"
branch_labels = None
depends_on = None

COLUMNS = ("long_entry_order_id", "short_entry_order_id", "long_exit_order_id", "short_exit_order_id")
OWNER = "stocks-tool:20261228_0027"


def upgrade() -> None:
    # Some installations already had the ORM's FKs. Catalog checks also
    # work in SQL rendered offline. Never rewrite orphaned historical links.
    for column in COLUMNS:
        name = f"fk_bull_put_spreads_{column}_orders"
        op.execute(f"""
            DO $$
            DECLARE
                source_key smallint := (
                    SELECT attnum FROM pg_attribute
                    WHERE attrelid = 'bull_put_spreads'::regclass AND attname = '{column}'
                );
                target_key smallint := (
                    SELECT attnum FROM pg_attribute
                    WHERE attrelid = 'orders'::regclass AND attname = 'id'
                );
                link record;
                found_link boolean := false;
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM bull_put_spreads AS s
                    LEFT JOIN orders AS o ON o.id = s.{column}
                    WHERE s.{column} IS NOT NULL AND o.id IS NULL
                ) THEN
                    RAISE EXCEPTION 'Orphan bull_put_spreads.{column}. Reconcile historical links before upgrading.';
                END IF;
                FOR link IN
                    SELECT * FROM pg_constraint
                    WHERE conrelid = 'bull_put_spreads'::regclass
                      AND (conname = '{name}' OR (contype = 'f' AND conkey = ARRAY[source_key]))
                LOOP
                    IF NOT (
                        link.contype = 'f' AND link.conkey = ARRAY[source_key]
                        AND link.confrelid = 'orders'::regclass AND link.confkey = ARRAY[target_key]
                        AND link.confdeltype = 'n' AND link.confupdtype = 'a'
                        AND link.confmatchtype = 's' AND NOT link.condeferrable
                        AND link.convalidated
                    ) THEN
                        RAISE EXCEPTION 'Incompatible or unvalidated constraint for bull_put_spreads.{column}.';
                    END IF;
                    found_link := true;
                END LOOP;
                IF NOT found_link THEN
                    ALTER TABLE bull_put_spreads ADD CONSTRAINT {name}
                        FOREIGN KEY ({column}) REFERENCES orders(id) ON DELETE SET NULL NOT VALID;
                    ALTER TABLE bull_put_spreads VALIDATE CONSTRAINT {name};
                    COMMENT ON CONSTRAINT {name} ON bull_put_spreads IS '{OWNER}';
                END IF;
            END $$;
        """)


def downgrade() -> None:
    # Leave constraints that predated this migration untouched.
    for column in reversed(COLUMNS):
        name = f"fk_bull_put_spreads_{column}_orders"
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conrelid = 'bull_put_spreads'::regclass AND conname = '{name}'
                      AND obj_description(oid, 'pg_constraint') = '{OWNER}'
                ) THEN
                    ALTER TABLE bull_put_spreads DROP CONSTRAINT {name};
                END IF;
            END $$;
        """)
