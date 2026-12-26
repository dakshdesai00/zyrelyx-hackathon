"""Create .env with fresh random secrets. Refuses to overwrite an existing file."""
import pathlib
import secrets

root = pathlib.Path(__file__).resolve().parent.parent
text = (root / ".env.example").read_text()
for name in ("TK_SIGNING_KEY", "TK_SESSION_SECRET"):
    text = text.replace(f"{name}=\n", f"{name}={secrets.token_hex(32)}\n")
with open(root / ".env", "x") as f:
    f.write(text)
(root / ".env").chmod(0o600)
print("created .env")
