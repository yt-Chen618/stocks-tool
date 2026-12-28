# Database Setup

This project assumes a local PostgreSQL instance managed by Docker Compose for development.

## Stack

- PostgreSQL 16
- SQLAlchemy 2.x
- Alembic
- `psycopg` driver

## Tables

- Accounts and ideas use `users`, `broker_accounts`, `account_snapshots`, `position_snapshots`, `watchlists`, `watchlist_items` and `trade_plans`.
- Trading uses `trade_action_intents`, `order_intents`, `orders`, `executions`, `journal_entries`, `bull_put_spreads` and `bull_put_strategy_runtime`.
- Strategy and operations use `strategy_proposals`, `strategy_runs`, `strategy_signals`, `strategy_reviews`, `strategy_advisor_runs`, `strategy_audit_events`, `scheduler_job_runs` and `scheduler_task_states`.
- Research uses `research_screens`, `research_cases`, `pre_open_assessment_runs`, `market_events` and `market_session_comparisons`.
- Offline runs use `backtest_datasets`, `backtest_runs`, `backtest_results` and `backtest_leases`. Alembic maintains `alembic_version`.

## December 2026 upgrade

The single head is `20261228_0028`. Stop application writers first. Back up an existing database and rehearse the upgrade in a new isolated restore using the [operations guide](runtime-operations.md#professional-workbench-operations). Compare the original column projections, row digests and counts for every pre-existing business table. Verify both `python scripts/check_alembic_head_current.py` and `python -m alembic check` before starting this version.

- `0026` indexes `(external_account_id, analyzed_at, id)` on pre-open assessments. The timestamp is backfilled from the original JSON, treating naive values as UTC. Invalid or missing timestamps abort the transaction. Inspect affected records before a new attempt.
- `0027` checks the four entry and exit order links on each Bull Put spread against `orders.id`. Existing equivalent constraints are retained. New constraints use `ON DELETE SET NULL` as declared by the ORM. Orphaned IDs and incompatible or unvalidated foreign keys abort the upgrade. No missing orders are fabricated or links removed. Compare the affected links to the original ledger and broker evidence before any separate repair.
- `0028` gives orders a separate `exposure_changed_at` watermark and an account/mode index. The migration uses the last persisted update for each legacy row. Fills, quantity, price and order-state changes advance the watermark. A refresh that only updates metadata leaves it intact.
- To roll back to the October 4 release, stop writers, back up the upgraded state and rehearse `python -m alembic downgrade 20261004_0025` in isolation. Revision 0028 drops its derived order index and timestamp. Revision 0027 drops only constraints carrying its own ownership comment. Revision 0026 drops its derived index and timestamp, retaining the original assessment JSON. Use the matching older code with the older schema. If integrity verification fails, retain both copies and recover from the verified backup.

The connection URL remains URL-encoded. Alembic escapes percent signs at the configuration boundary, so use normal SQLAlchemy URL encoding in the environment. [Alembic configuration guidance](https://alembic.sqlalchemy.org/en/latest/tutorial.html) and [PostgreSQL constraint validation](https://www.postgresql.org/docs/16/sql-altertable.html) describe the underlying mechanisms.

## Local startup

1. Copy `.env.example` to `.env`.
2. Start PostgreSQL:

```bash
docker compose up -d db
```

3. Install the locked development environment:

```bash
python scripts/setup_environment.py --skip-browser
```

For an existing environment, run `uv sync --locked --extra dev`. Do not regenerate `uv.lock` implicitly.

4. Apply migrations:

```bash
.venv/Scripts/python.exe -m alembic upgrade head
```

5. Start the API:

```bash
.venv/Scripts/python.exe -m uvicorn --app-dir src stocks_tool.main:app --reload
```

## Notes

- Revision `0017` preserves unknown-order coverage evidence, `0018` adds scoped history/decision indexes, and `0019` adds the Bull Put account/mode/created/id keyset index. Earlier migrations remain required for clean installs and upgrades.
- Use `.venv/bin/python` on Linux/macOS. Apply migrations to an isolated fixture database before upgrading an existing operator database; back up and compare row counts/full-row digests as described in `runtime-operations.md`.

- All timestamps are stored in UTC-capable columns.
- Monetary and quantity fields use fixed-point numeric columns.
- Broker-facing raw payloads are stored as `JSONB` to preserve reconciliation detail.
- On Windows, `127.0.0.1` is a safer default than `localhost` for PostgreSQL because `localhost` may resolve to IPv6 first and stall connection attempts.
- The schema is single-user friendly, but `user_id` and `broker_account_id` are already present so the app can expand later without a schema reset.
