from io import StringIO
from pathlib import Path

from alembic import command
from alembic.config import Config

from stocks_tool.core import config


def test_alembic_percent_encoded_url_renders_offline_without_leaking_credentials(monkeypatch):
    # Alembic's CLI fileConfig replaces all root handlers in-process.
    # Keep pytest's log capture and the application's loggers intact.
    monkeypatch.setattr("logging.config.fileConfig", lambda *_args, **_kwargs: None)
    root = Path(__file__).parents[1]
    rendered = StringIO()
    cfg = Config(str(root / "alembic.ini"), output_buffer=rendered)
    synthetic = "postgresql+psycopg://fixture:fixture%40token%25@localhost/sample?host=%2Ftmp%2Ffake"
    settings = config.Settings(_env_file=None, database_url=synthetic)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    command.upgrade(cfg, "20261004_0025:head", sql=True)
    sql = rendered.getvalue()
    assert "ALTER TABLE pre_open_assessment_runs" in sql
    assert "fixture" not in sql
    assert cfg.get_main_option("sqlalchemy.url") == synthetic
