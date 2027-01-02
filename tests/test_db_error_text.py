"""What a failed database call says: which error, where and its constraint, never the words being saved."""
import traceback
import uuid

import pytest
from sqlalchemy import Enum, bindparam, create_engine, insert, text
from sqlalchemy.exc import DBAPIError, IntegrityError, StatementError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.db.models import Idea
from tests.conftest import DATABASE_URL

WORDS = "Zebra words"  # made up; capitalized and short, so no message cuts them off unseen
ASYNC_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
TABLE = ("create temp table kept_words (id int primary key, words text not null, other text not null, "
         "short varchar(5), constraint uq_kept_words unique (words), "
         "constraint ck_kept_words check (other <> 'bad'))")
ROW = "insert into kept_words (id, words, other, short) values (:id, :words, :other, :short)"


def row(**changes) -> dict:
    return {"id": 2, "words": WORDS, "other": "fine", "short": None} | changes


# (the statement, its values, what its error still has to say)
REFUSED = {
    "check": (ROW, row(other="bad"), "ck_kept_words"),
    "not null": (ROW, row(other=None), 'null value in column "other"'),
    "unique": (ROW, row(id=1, words="first"), "kept_words_pkey"),
    "unique words": (ROW, row(), "uq_kept_words"),
    "too long": (ROW, row(short=WORDS), "value too long for type character varying(5)"),
    "cast": ("select cast(cast(:words as text) as int)", {"words": WORDS},
             "invalid input syntax for type integer (SQLSTATE 22P02)"),
    "json": ("select cast(cast(:words as text) as json)", {"words": WORDS}, "invalid input syntax for type json"),
    "date": ("select cast(cast(:words as text) as date)", {"words": WORDS}, "invalid input syntax for type date"),
    "tsquery": ("select to_tsquery('simple', :words)", {"words": WORDS}, "syntax error in tsquery (SQLSTATE 42601)"),
    "a value as a name": ("select set_config(:words, 'x', false)", {"words": WORDS},
                          "unrecognized configuration parameter (SQLSTATE 42704)"),
    "raised": ("do $$ begin raise exception 'no %', (select words from kept_words where id = 1); end $$", {},
               "message withheld (SQLSTATE P0001)"),
}
# These never reach the server: asyncpg refuses the value, and quotes it
NOT_SENT = {
    "argument": ("select cast(:words as int)", {"words": WORDS}, "invalid input for query argument $1 (value withheld)"),
    "uuid": ("select cast(:words as uuid)", {"words": WORDS}, "invalid input for query argument $1 (value withheld)"),
    "date by asyncpg": ("select cast(:words as date)", {"words": WORDS},
                        "$1 ('str' object has no attribute 'toordinal')"),
    "uuid in a list": ("select cast(:words as uuid[])", {"words": [WORDS]}, "query argument $1"),
}


def everything(error: BaseException) -> str:
    """All the ways an error is logged, stored or shown."""
    return "\n".join([str(error), repr(error), str(error.orig), repr(error.orig),
                      *traceback.format_exception(error)])


def check(error: BaseException, says: str) -> None:
    told = everything(error)
    assert WORDS not in told and "Zebra" not in told
    assert says in str(error) and says in str(error.orig)
    assert "DETAIL" not in told


@pytest.mark.parametrize("case", [*REFUSED, *NOT_SENT])
async def test_asyncpg_errors_leave_the_words_out(client, case):
    statement, values, says = (REFUSED | NOT_SENT)[case]
    engine = create_async_engine(ASYNC_URL, poolclass=NullPool)  # an engine with no setting of its own
    async with engine.connect() as connection:
        await connection.execute(text(TABLE))
        await connection.execute(text(ROW), row(id=1))
        with pytest.raises(DBAPIError) as failed:
            await connection.execute(text(statement), values)
    check(failed.value, says)


@pytest.mark.parametrize("case", REFUSED)
def test_psycopg2_errors_leave_the_words_out(client, case):
    """The scheduler's job store and the migrations use psycopg2."""
    statement, values, says = REFUSED[case]
    with create_engine(DATABASE_URL, poolclass=NullPool).connect() as connection:
        connection.execute(text(TABLE))
        connection.execute(text(ROW), row(id=1))
        with pytest.raises(DBAPIError) as failed:
            connection.execute(text(statement), values)
    check(failed.value, says)


async def test_a_constraint_checked_at_the_commit_leaves_the_words_out(client):
    engine = create_async_engine(ASYNC_URL, poolclass=NullPool)
    async with engine.connect() as connection:
        await connection.execute(text("create temp table late (words text constraint uq_late unique "
                                      "deferrable initially deferred)"))
        await connection.execute(text("insert into late values (:words), (:words)"), {"words": WORDS})
        with pytest.raises(IntegrityError) as failed:
            await connection.commit()
    check(failed.value, "uq_late")


async def test_a_value_its_type_refuses_is_left_out(client):
    """Refused by SQLAlchemy itself, before any driver sees it."""
    from src.db.session import engine
    color = Enum("red", "blue", native_enum=False, validate_strings=True)
    kind = text("select :kind").bindparams(bindparam("kind", type_=color))
    async with engine.connect() as connection:
        with pytest.raises(StatementError) as failed:
            await connection.execute(kind, {"kind": WORDS})
    assert "Zebra" not in everything(failed.value)
    assert "LookupError" in str(failed.value)


async def test_a_row_without_all_its_values_does_not_show_the_others(client):
    """SQLAlchemy's own error, which lists the rows it was given."""
    engine = create_async_engine(ASYNC_URL, poolclass=NullPool)
    async with engine.connect() as connection:
        with pytest.raises(StatementError) as failed:
            await connection.execute(text("select :words, :other"), [{"words": WORDS, "other": "a"}, {"words": WORDS}])
    assert "Zebra" not in everything(failed.value)
    assert "required for bind parameter 'other'" in str(failed.value)


async def test_an_idea_the_database_refuses_stays_out_of_the_error(client):
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        with pytest.raises(IntegrityError) as failed:
            await db.execute(insert(Idea).values(id=uuid.uuid4(), title=None, raw_description=WORDS))
    check(failed.value, 'null value in column "title"')


async def test_an_error_that_quotes_no_value_stays_whole(client):
    from src.db.session import engine
    async with engine.connect() as connection:
        with pytest.raises(DBAPIError) as failed:
            await connection.execute(text("select nothere from ideas"))
    assert 'column "nothere" does not exist' in str(failed.value)


async def test_a_database_that_does_not_answer_still_says_so():
    engine = create_async_engine("postgresql+asyncpg://x:x@127.0.0.1:1/unreachable_test")
    with pytest.raises(OSError, match="127.0.0.1"):
        async with engine.connect():
            pass
