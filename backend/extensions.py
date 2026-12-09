import os

from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_migrate import Migrate


APP_ENV = os.environ.get(
    "APP_ENV",
    "production" if os.environ.get("RENDER") else "development"
).lower()

IS_PRODUCTION = APP_ENV == "production"

storage_uri = os.environ.get("RATELIMIT_STORAGE_URI", "").strip()

if IS_PRODUCTION:
    if not storage_uri:
        raise RuntimeError(
            "RATELIMIT_STORAGE_URI must be configured in production."
        )

    if not storage_uri.startswith(("redis://", "rediss://")):
        raise RuntimeError(
            "Production RATELIMIT_STORAGE_URI must use redis:// or rediss://."
        )
else:
    storage_uri = storage_uri or "memory://"


limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[
        "200 per day",
        "50 per hour"
    ],
    storage_uri=storage_uri
)

migrate = Migrate()
