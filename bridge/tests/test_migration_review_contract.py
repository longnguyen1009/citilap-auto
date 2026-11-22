"""Historical migrations must not inherit future ORM metadata."""
from importlib import import_module

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Column, Integer, Table, inspect

from app.core.models import Base
from app.db import make_engine


def test_baseline_revision_does_not_create_future_model_tables(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'migration-review.sqlite'}")
    future = Table("review_future_revision_only", Base.metadata, Column("id", Integer, primary_key=True))
    try:
        revision = import_module("migrations.versions.0001_baseline_schema")
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
            assert inspect(connection).has_table("accounts")
            assert not inspect(connection).has_table(future.name)
    finally:
        Base.metadata.remove(future)
        engine.dispose()
