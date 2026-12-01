import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from werkzeug.security import generate_password_hash

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from web_security import configure_web_access


class TestWebSecurity(unittest.TestCase):
    def test_password_covers_pages_and_functions(self):
        app = Flask(__name__)
        app.add_url_rule("/api/action", view_func=lambda: "ok", methods=["POST"])
        with patch.dict(os.environ, {"ALPHAMATH_PASSWORD_HASH": generate_password_hash("test-secret"),
                                     "ALPHAMATH_USERNAME": "admin"}):
            configure_web_access(app)
        client = app.test_client()
        self.assertEqual(client.get("/").status_code, 401)
        self.assertEqual(client.post("/api/action").status_code, 401)
        self.assertEqual(client.post("/api/action", auth=("admin", "test-secret")).status_code, 200)
        self.assertEqual(client.post("/api/action", auth=("admin", "wrong")).status_code, 401)
        response = client.post("/api/action", auth=("admin", "test-secret"),
                               headers={"Origin": "https://other.invalid"})
        self.assertEqual(response.status_code, 403)

    def test_required_secret(self):
        with patch.dict(os.environ, {"ALPHAMATH_REQUIRE_AUTH": "1"}, clear=True):
            with self.assertRaises(RuntimeError):
                configure_web_access(Flask(__name__))
