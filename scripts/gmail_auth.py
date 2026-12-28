"""One-time Gmail OAuth consent to mint a refresh token (read Garmin codes, send the report).

Run locally once after creating an OAuth client in Google Cloud:

    python scripts/gmail_auth.py path/to/client_secret.json [--out FILE] [--no-browser]

Opens a browser for consent, then prints the three values to put in your .env:
GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET, GMAIL_REFRESH_TOKEN. With --out they are
written to FILE instead of the console. Nothing is committed.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from garminscrap.gmail_mfa import CONSENT_SCOPES  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("secrets", nargs="?", default="client_secret.json")
    ap.add_argument("--out", help="write the values to this file instead of printing them")
    ap.add_argument("--no-browser", action="store_true",
                    help="print the consent URL instead of opening a browser")
    args = ap.parse_args()
    if not Path(args.secrets).is_file():
        sys.exit(f"client secret file not found: {args.secrets}")

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(args.secrets, CONSENT_SCOPES)
    # access_type=offline + prompt=consent guarantees a refresh token is returned.
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent",
                                  open_browser=not args.no_browser)

    if not creds.refresh_token:
        sys.exit("No refresh token returned. Re-run; ensure prompt=consent worked.")

    lines = [f"GMAIL_CLIENT_ID={creds.client_id}",
             f"GMAIL_CLIENT_SECRET={creds.client_secret}",
             f"GMAIL_REFRESH_TOKEN={creds.refresh_token}"]
    if args.out:
        Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\nWrote GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN to {args.out}")
        return
    print("\nPaste these into your .env (and later GitHub secrets):\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
