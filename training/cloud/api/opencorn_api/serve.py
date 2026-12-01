"""Start one of the two servers.

  python -m opencorn_api.serve api      HTTPS on 0.0.0.0:443 (OPENCORN_API_PORT), cert and key from
                                        OPENCORN_TLS_CERT and OPENCORN_TLS_KEY
  python -m opencorn_api.serve portal   HTTP on 127.0.0.1:8080 only (OPENCORN_PORTAL_PORT)
"""
import os
import sys

import uvicorn


def main(argv):
    which = argv[1] if len(argv) > 1 else ""
    common = {"server_header": False, "date_header": False, "log_level": os.environ.get("LOG_LEVEL", "info"),
              "proxy_headers": False}
    if which == "api":
        cert, key = os.environ.get("OPENCORN_TLS_CERT"), os.environ.get("OPENCORN_TLS_KEY")
        port = int(os.environ.get("OPENCORN_API_PORT", "443"))
        tls = {"ssl_certfile": cert, "ssl_keyfile": key} if cert and key else {}
        if not tls and os.environ.get("OPENCORN_ALLOW_HTTP") != "1":
            sys.exit("set OPENCORN_TLS_CERT and OPENCORN_TLS_KEY (or OPENCORN_ALLOW_HTTP=1 for local testing)")
        uvicorn.run("opencorn_api.device_app:app", host=os.environ.get("OPENCORN_API_HOST", "0.0.0.0"), port=port,
                    timeout_keep_alive=5, limit_concurrency=64, **tls, **common)
    elif which == "portal":
        # 127.0.0.1 only, never 0.0.0.0: the portal has no login and must not be reachable from outside
        uvicorn.run("opencorn_api.portal_app:app", host="127.0.0.1",
                    port=int(os.environ.get("OPENCORN_PORTAL_PORT", "8080")), **common)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
