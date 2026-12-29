#!/usr/bin/env python3
"""One-time Google login for APEX: Calendar, Gmail, Search Console and Analytics, read-only.

    .venv/bin/python scripts/google_auth.py

Opens Google's consent page (or prints its URL) and listens on localhost:8765 for the answer.
Needs the OAuth client file (a "Desktop app" client) at ~/.config/apex/google-client.json.
Saves the login to ~/.config/apex/google-token.json, readable by its owner only, and prints the
account and the scopes granted. It never prints a token.

While the Google app is in Testing mode, a login lasts 7 days: then run this script again. Once
the app is published (infra/site/README.md), that 7-day limit goes, though Google can still end a
login, for example after six months unused, a password change, or a revoke.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.oauth2.credentials import Credentials  # noqa: E402
from google_auth_oauthlib.flow import InstalledAppFlow  # noqa: E402

from src.integrations.google import (  # noqa: E402
    CLIENT_FILE, OPTIONAL_SCOPES, SCOPES, TOKEN_FILE, account_email, save_token)

PORT = 8765


def main(client_file: Path = CLIENT_FILE, token_file: Path = TOKEN_FILE) -> int:
    if not client_file.exists():
        print(f"No OAuth client file at {client_file}. Download the Desktop app client JSON "
              "from Google Cloud Console (APIs & Services > Credentials) and save it there.")
        return 1
    # Without this, oauthlib raises if a scope was unticked on the consent page, before the
    # check below could say which one
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), scopes=list(SCOPES + OPTIONAL_SCOPES))
    try:
        # prompt=consent: Google sends a new refresh token on every run, not only the first
        creds = flow.run_local_server(
            host="localhost", port=PORT, prompt="consent",
            authorization_prompt_message="Open this URL in a browser to sign in to Google:\n{url}\n",
            success_message="APEX is signed in. You can close this window.")
    except OSError as e:
        print(f"Could not listen on localhost:{PORT} ({e.strerror or type(e).__name__}). Is another "
              "run of this script still waiting? Stop it and try again.")
        return 1
    granted = set(creds.granted_scopes or creds.scopes or ())
    if missing := sorted(set(SCOPES) - granted):
        print("These scopes were not granted, so nothing was saved: " + ", ".join(missing))
        print("Run the script again and allow both.")
        return 1
    if not creds.refresh_token:
        print("Google sent no refresh token, so nothing was saved. Run the script again.")
        return 1
    if set(creds.scopes or ()) != granted:
        # google-auth keeps every scope asked for in scopes and the ones allowed in granted_scopes,
        # and saves scopes: a Search Console or Analytics read that was not allowed must not
        # look allowed
        creds = Credentials.from_authorized_user_info(
            {**json.loads(creds.to_json()), "scopes": sorted(granted)})
    save_token(creds, token_file)
    if not_granted := sorted(set(OPTIONAL_SCOPES) - granted):
        # Calendar and Gmail work without them; only the Search Console and GA4 ingestors need them
        print("Not granted (Calendar and Gmail still work): " + ", ".join(not_granted))
    try:
        account = account_email(creds)
    except Exception as e:  # the login is saved; only the name is unknown. Never e's message.
        account = f"(could not read the account: {type(e).__name__})"
    print(f"Signed in as {account}")
    print("Scopes granted:")
    for scope in sorted(granted):
        print(f"  - {scope}")
    print(f"Saved to {token_file} (readable by you only).")
    print("While the Google app is in Testing mode, this login lasts 7 days: then run "
          "scripts/google_auth.py again. Once the app is published, there is no 7-day limit "
          "(Google can still end it, for example after a password change).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
