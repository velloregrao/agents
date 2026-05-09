"""
One-time OAuth flow to generate ~/.schwab_token.json

Run this script whenever your token expires (every 7 days) or on first setup:
    source stock-analysis-agent/.env
    stock-analysis-agent/.venv/bin/python scripts/schwab_oauth.py

What it does:
  1. Opens your browser to the Schwab login page
  2. You log in and approve access
  3. Schwab redirects to https://127.0.0.1:8182 (callback URL)
  4. schwab-py captures the code, exchanges it for tokens
  5. Tokens saved to ~/.schwab_token.json (access + refresh token)

The access token auto-refreshes every 30 minutes via schwab-py.
The refresh token lasts 7 days — re-run this script when it expires.
"""

import os
import sys
from pathlib import Path

# Load env
_AGENTS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_AGENTS_ROOT / "stock-analysis-agent" / "src"))

from dotenv import load_dotenv
load_dotenv(_AGENTS_ROOT / "stock-analysis-agent" / ".env")

import schwab

APP_KEY      = os.environ["SCHWAB_APP_KEY"]
APP_SECRET   = os.environ["SCHWAB_APP_SECRET"]
CALLBACK_URL = os.environ.get("SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182")
TOKEN_PATH   = os.environ.get("SCHWAB_TOKEN_PATH", str(Path.home() / ".schwab_token.json"))

print(f"Starting Schwab OAuth flow...")
print(f"App key:      {APP_KEY[:8]}...")
print(f"Callback URL: {CALLBACK_URL}")
print(f"Token path:   {TOKEN_PATH}")
print()
print("A browser window will open. Log in with your Schwab credentials.")
print("After approval, you'll be redirected to a localhost URL.")
print("schwab-py will capture the token automatically.")
print()

client = schwab.auth.client_from_login_flow(
    api_key      = APP_KEY,
    app_secret   = APP_SECRET,
    callback_url = CALLBACK_URL,
    token_path   = TOKEN_PATH,
    interactive  = False,   # opens browser directly, no Enter prompt
)

# Quick smoke test
resp = client.get_account_numbers()
resp.raise_for_status()
accounts = resp.json()

print(f"\nOAuth successful!")
print(f"Token saved to: {TOKEN_PATH}")
print(f"Accounts found: {len(accounts)}")
for a in accounts:
    print(f"  Account: ...{str(a.get('accountNumber', ''))[-4:]}")

print("\nYou can now use the Schwab Options MCP server in Claude Desktop.")
