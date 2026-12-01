# AlphaMath deployment

The production entry point is https://31.56.227.165/. Nginx terminates HTTPS and forwards requests to Gunicorn on 127.0.0.1:8750. The Flask application authenticates pages, static assets and API routes. The username is `admin`. Passwords and provider credentials belong in the root-owned, mode-0600 file `/etc/alphamath/alphamath.env`.

Keep exactly one Gunicorn worker. HTTP threads share the scheduler and the provider concurrency limit. Set the desired parallelism in the web settings. The systemd service runs with the `alphamath` user, read-only application code under `/opt/alphamath/app`, and writable session data under `/var/lib/alphamath`. Keep that directory when updating the application. Keep the pinned Mathlib library cache under `/opt/alphamath/app/Lean/.lake`.

The deployed virtual environment uses Python 3.11, Gunicorn 27.0.1 and CPU PyTorch 2.8.0. Install the CPU wheel before `deploy/requirements.txt` on hosts without a GPU. Lean needs the pinned toolchain from `Lean/lean-toolchain`, `lake exe cache get` in the Lean project, Bubblewrap, util-linux and enabled user namespaces. Keep the toolchain at `/opt/alphamath/tools/lean` for the supplied systemd unit.

## Configuration

Set `ALPHAMATH_REQUIRE_AUTH=1`, `ALPHAMATH_USERNAME`, `ALPHAMATH_PASSWORD_HASH`, `OPENROUTER_BASE_URL`, `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`, and `LLM_WIRE_API` in the service environment. Generate a replacement credential hash locally using the app virtual environment and an interactive prompt:

```sh
/opt/alphamath/venv/bin/python -c 'from getpass import getpass; from werkzeug.security import generate_password_hash; print(generate_password_hash(getpass()))'
```

The IP certificate uses the Let's Encrypt short-lived profile and HTTP-01 validation. Leave the public challenge directory `/var/www/alphamath-acme` accessible on port 80. The renewal timer checks four times daily and reloads Nginx after a successful renewal.

## Operations

```sh
systemctl status alphamath nginx alphamath-cert-renew.timer
journalctl -u alphamath --since '15 minutes ago'
systemctl restart alphamath
curl --user admin https://31.56.227.165/api/health
```

After updating the service or timer files in `/etc/systemd/system`, run `systemctl daemon-reload`. Validate changes to the site configuration with `nginx -t` before reloading Nginx. Use SQLite's backup API or `.backup` to capture a consistent session database while the service is running.
