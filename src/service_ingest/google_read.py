"""What the Google readers (Search Console and GA4) share: the login check and the errors.

Both read with the Google login of scripts/google_auth.py, through Google's synchronous client.
An error says what went wrong in APEX's own words: never Google's, which can quote the request,
and never a token.
"""
from contextlib import contextmanager

from src.integrations import google
from src.service_ingest.base import IngestError


def need_scope(login, scope: str, name: str) -> None:
    """IngestError when the login was not allowed this read."""
    if scope not in set(login.scopes or ()):
        raise IngestError(f"The Google login has no {name} read: rerun scripts/google_auth.py "
                          "and allow it")


@contextmanager
def google_errors(name: str, refused: str, missing: str, statuses: dict | None = None):
    """Turns what Google's client raises inside the block into IngestError.

    refused: the words for a 403; missing: the words for a 404; statuses: words for other HTTP
    statuses (a 400 or a 429). IngestError raised inside the block goes through as it is."""
    import httplib2
    from google.auth.exceptions import GoogleAuthError as GoogleLibraryError
    from google.auth.exceptions import RefreshError, TransportError
    from googleapiclient.errors import HttpError

    try:
        yield
    except google.GoogleAuthError as e:
        raise IngestError(str(e)) from None  # its words never hold a token
    except HttpError as e:
        status = getattr(e.resp, "status", None)
        if status == 403:
            raise IngestError(refused) from None
        if status == 404:
            raise IngestError(missing) from None
        if statuses and status in statuses:
            raise IngestError(statuses[status]) from None
        raise IngestError(f"{name} answered {status or 'with an error'}") from None
    except RefreshError:
        # A refresh can also fail inside build(), which _execute does not wrap
        raise IngestError(google.EXPIRED) from None
    except (OSError, httplib2.HttpLib2Error, TransportError) as e:
        # TransportError: google-auth's, a token refresh that could not reach Google
        # DNS, TLS and connection errors (httplib2's are not OSErrors): its type, never its words
        raise IngestError(f"Could not reach {name} ({type(e).__name__})") from None
    except GoogleLibraryError as e:
        # Any other google-auth error is the login itself, not the network
        raise IngestError(f"The Google login could not be used ({type(e).__name__}); "
                          f"{google.RERUN}") from None
