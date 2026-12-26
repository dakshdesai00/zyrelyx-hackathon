import os
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


@dataclass(frozen=True)
class Settings:
    database_url: str
    checkpoint_url: str
    signing_key: Ed25519PrivateKey = field(repr=False)
    session_secret: bytes = field(repr=False)
    gemini_api_key: str | None = field(repr=False, default=None)
    gemini_model: str = "gemini-3.5-flash-lite"
    llm_daily_cap: int = 400
    llm_sandbox_cap: int = 60
    secure_cookies: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        def need(name: str) -> str:
            value = os.environ.get(name)
            if not value:
                raise RuntimeError(f"{name} is not set")
            return value

        secret = need("TK_SESSION_SECRET").encode()
        if len(secret) < 32:
            raise RuntimeError("TK_SESSION_SECRET must be at least 32 characters")
        url = need("TK_DATABASE_URL")
        return cls(database_url=url, checkpoint_url=os.environ.get("TK_CHECKPOINT_URL") or url,
                   signing_key=Ed25519PrivateKey.from_private_bytes(bytes.fromhex(need("TK_SIGNING_KEY"))),
                   session_secret=secret, gemini_api_key=os.environ.get("GEMINI_API_KEY") or None,
                   gemini_model=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                   llm_daily_cap=int(os.environ.get("TK_LLM_DAILY_CAP", "400")),
                   secure_cookies=os.environ.get("TK_INSECURE_COOKIES") != "1")
