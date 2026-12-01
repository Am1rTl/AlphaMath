"""HTTP Basic access control for deployments served over HTTPS."""
import hashlib
import hmac
import os
import secrets
from urllib.parse import urlsplit

from flask import Response, jsonify, request
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash


def configure_web_access(app):
    password_hash = os.getenv("ALPHAMATH_PASSWORD_HASH")
    if os.getenv("ALPHAMATH_REQUIRE_AUTH") == "1" and not password_hash:
        raise RuntimeError("ALPHAMATH_PASSWORD_HASH is required in this deployment")

    if password_hash:
        username = os.getenv("ALPHAMATH_USERNAME", "admin")
        key = secrets.token_bytes(32)
        accepted = None

        @app.before_request
        def require_login():
            nonlocal accepted
            auth = request.authorization
            if auth and auth.type == "basic" and auth.username == username and auth.password:
                digest = hmac.digest(key, auth.password.encode(), hashlib.sha256)
                if (accepted is not None and hmac.compare_digest(digest, accepted)) or (
                    accepted is None and check_password_hash(password_hash, auth.password)
                ):
                    accepted = digest
                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                        origin = request.headers.get("Origin")
                        if request.headers.get("Sec-Fetch-Site") == "cross-site" or (
                            origin and urlsplit(origin).netloc != request.host
                        ):
                            return jsonify(error="Cross-origin write rejected"), 403
                    return None
            return Response("Authentication required", status=401, headers={
                "WWW-Authenticate": 'Basic realm="AlphaMath", charset="UTF-8"',
                "Cache-Control": "no-store",
            })

    @app.errorhandler(HTTPException)
    def http_error(exc):
        if request.path.startswith("/api/"):
            response = exc.get_response()
            response.set_data(app.json.dumps({"error": exc.description}))
            response.content_type = "application/json"
            return response
        return exc

    @app.errorhandler(500)
    def server_error(exc):
        if request.path.startswith("/api/"):
            return jsonify(error="Internal server error. Check the service log."), 500
        return "Internal server error", 500
