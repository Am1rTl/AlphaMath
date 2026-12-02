# AlphaMath in Docker

The Compose service binds to loopback and runs one Gunicorn worker. The container ceiling is four CPUs and 10 GiB of RAM. Runtime data lives under `/home/amir/math` by default.

| Host path | Purpose |
|---|---|
| `data/sessions.db` | Saved searches, settings, and verified results |
| `results/` | Exact verified Lean source exported as a file per completed session |
| `runtime/lean/` | The pinned Lean toolchain with `bin/lean` |
| `runtime/lake/` | Mathlib package cache and built project modules |
| `config/alphamath.env` | Private model and web settings |

Set `ALPHAMATH_HOME` to choose a different data directory. Give the service user write access to `data/` and `results/`; `ALPHAMATH_UID` and `ALPHAMATH_GID` default to 1000. Place the environment file outside the source checkout with permission `0600`. Set `ALPHAMATH_PASSWORD_HASH` as described in [the deployment guide](../README.md).

## Lean runtime

Install the exact toolchain in `Lean/lean-toolchain`. From the matching `Lean` project, run `lake exe cache get Mathlib` and `lake build`. Place the toolchain and resulting `.lake` at the paths above. Compose mounts both read-only.

Docker's default seccomp and AppArmor settings can block Bubblewrap's nested namespaces. On a host with AppArmor, install the dedicated profile and generate the seccomp configuration:

```sh
sudo install -m 0644 deploy/docker/apparmor.profile /etc/apparmor.d/alphamath-docker
sudo apparmor_parser -r -T /etc/apparmor.d/alphamath-docker
python3 deploy/docker/prepare-seccomp.py "${ALPHAMATH_HOME:-/home/amir/math}/config/seccomp.json"
docker compose -f deploy/docker/compose.yaml -f deploy/docker/compose.bubblewrap.yaml up -d --build
```

The seccomp generator extends a checksum-pinned Moby default with the namespace and mount calls Bubblewrap uses. `ALPHAMATH_APPARMOR_PROFILE` can select an existing host profile that permits them.

If Docker masks paths needed for the nested `/proc` mount, append `-f deploy/docker/compose.nested-proc.yaml` before `up`. This per-container option removes Docker's masked and read-only kernel path list, so use it only where the nested `/proc` mount needs it. The container runs as a regular user with all capabilities dropped. Bubblewrap still provides the dedicated PID, mount and network namespaces for Lean and gives Lean only the read-only toolchain and libraries.

## Connect

```sh
ssh -N -L 8750:127.0.0.1:8750 amir
```

Open `http://127.0.0.1:8750` locally. Set `ALPHAMATH_PORT` when the host already uses 8750. Source proof files are also downloadable from the application after verification.
