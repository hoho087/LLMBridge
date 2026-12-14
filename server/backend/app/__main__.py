"""Run the server: python -m app"""

import logging

import uvicorn

from .config import Config
from .http_api import create_app


def main() -> None:
    cfg = Config.from_env()
    logging.basicConfig(
        level=cfg.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # aioice logs every connectivity check at INFO; keep it quieter unless debugging.
    # HTTP client libraries log every request (including Hugging Face model checks) at INFO.
    if cfg.log_level.lower() != "debug":
        for name in ("aioice", "httpx", "httpx2", "httpcore", "huggingface_hub"):
            logging.getLogger(name).setLevel(logging.WARNING)
    uvicorn.run(
        create_app(cfg),
        host=cfg.bind_host,
        port=cfg.bind_port,
        log_level=cfg.log_level,
        ws_ping_interval=20,       # keeps idle WebSockets alive through Cloudflare (100 s idle limit)
        proxy_headers=False,       # every request arrives from frpc on 127.0.0.1 anyway
    )


if __name__ == "__main__":
    main()
