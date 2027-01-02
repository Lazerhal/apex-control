"""Keeps what was being saved out of the errors of a failed database call.

The database and its driver quote the values of a call that fails ("Failing row contains (...)",
"invalid input for query argument $1: '...'"), and an error's text goes on into logs, tracebacks and
stored failure reasons. Here it is cut down where SQLAlchemy raises it, for every engine in the
process: the kind of error stays, and so do its SQLSTATE and the names of the constraint, table and
column. src/db/__init__.py loads this, so it is in place wherever the models are.
"""
import re

from sqlalchemy import event
from sqlalchemy.engine import Engine, ExceptionContext
from sqlalchemy.exc import SQLAlchemyError, StatementError

# The SQLSTATE classes whose messages name only things of the database itself (a constraint, a
# column, a connection, a lock): these stay whole. Any other can quote a value, such as 22 (data),
# and ends where its quote starts.
NAMES_ONLY = ("08", "23", "25", "28", "3D", "40", "42", "53", "55", "57", "58")
SYNTAX = "42601"  # except this one: a search's words that make no tsquery are quoted under it too
RAISED = "P0"  # a RAISE in the database's own code: free text, with no mark where a value starts
WITHHELD = "message withheld"
QUOTE = re.compile(r"""[:"'`«»„“”‘’]""")
ARGUMENT = re.compile(r"(?:invalid input for )?query argument \$\d+(?: in element #\d+ of executemany\(\) sequence)?")


def _cut(message: str) -> str:
    return QUOTE.split(message, maxsplit=1)[0].strip() or WITHHELD


def _safe(message: str, sqlstate: str | None) -> str:
    """The message without the values it may quote. sqlstate is None when the driver itself refused."""
    if sqlstate is None:
        argument = ARGUMENT.match(message)
        return f"{argument[0]} (value withheld)" if argument else message
    if sqlstate.startswith(RAISED):
        message = WITHHELD
    elif not sqlstate.startswith(NAMES_ONLY) or sqlstate == SYNTAX:
        message = _cut(message)
    return f"{message} (SQLSTATE {sqlstate})"


def _withhold(orig: BaseException) -> None:
    """Rewrites the driver's error, and asyncpg's own error behind it, which a traceback prints too."""
    source = orig.__cause__
    if source is not None and hasattr(source, "detail"):  # asyncpg's, which SQLAlchemy's stands for
        source.args = (_safe(str(source.args[0]), getattr(source, "sqlstate", None)),)
        source.detail = source.hint = None
        source.__cause__ = None  # what Python said of the value, such as "invalid UUID '...'"
        orig.args = (f"{type(source).__name__}: {source.args[0]}",)
    elif getattr(orig, "pgcode", None):  # psycopg2's
        orig.args = (_safe(orig.diag.message_primary or "", orig.pgcode),)


@event.listens_for(Engine, "handle_error")
def keep_values_out(context: ExceptionContext) -> None:
    orig, error = context.original_exception, context.sqlalchemy_exception
    if not isinstance(error, StatementError) or isinstance(orig, SQLAlchemyError):
        return  # no answer from the server, or SQLAlchemy's own words
    if context.dialect.loaded_dbapi and isinstance(orig, context.dialect.loaded_dbapi.Error):
        _withhold(orig)
    else:  # a value that Python could not turn into what the column holds
        orig.args = (_cut(str(orig)),)
        orig.__cause__ = None
    error.args = (f"({type(orig).__module__}.{type(orig).__name__}) {orig}",)
    error.hide_parameters = True  # whatever the engine was made with
