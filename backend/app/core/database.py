from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings

database_url = settings.database_url
if database_url.startswith("postgresql://"):
    database_url = database_url.replace("postgresql://", "postgresql+psycopg2://", 1)

connect_args = {}
engine_kwargs = {"pool_pre_ping": True, "future": True}
if database_url.startswith("sqlite"):
    connect_args["check_same_thread"] = False
    if database_url == "sqlite:///:memory:":
        engine_kwargs["poolclass"] = StaticPool
else:
    # Keep total client connections below Supabase Session Pooler's 15-client cap
    # and recycle idle connections before SSL drops.
    engine_kwargs.update(
        {
            "pool_size": 10,
            "max_overflow": 4,
            "pool_timeout": 30,
            "pool_recycle": 180,
        }
    )

engine = create_engine(
    database_url,
    connect_args=connect_args,
    **engine_kwargs,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
