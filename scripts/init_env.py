"""Generate local-only credentials. Does not replace an existing .env."""

import secrets
from pathlib import Path

path = Path(".env")
if path.exists():
    raise SystemExit(".env already exists; preserved")
password = secrets.token_hex(20)
text = Path(".env.example").read_text().replace("replace-with-local-random-password", password)
text = text.replace("replace-with-a-random-secret-at-least-32-characters", secrets.token_hex(32))
text = text.replace("replace-with-a-strong-admin-password", secrets.token_urlsafe(24))
text = text.replace("replace-with-local-random-broker-password", secrets.token_hex(24))
with path.open("x") as output:
    output.write(text)
path.chmod(0o600)
print("Created .env (0600) with local random credentials")
