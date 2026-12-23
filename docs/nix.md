# Local development with Nix

Instead of Docker, the services of `compose.yaml` can run straight on your
machine from the Nix flake at the root of the repository: PostgreSQL,
Redis, RustFS, Keycloak, nginx, Mailpit, the backend, Celery and the
frontend, on the same ports as with Docker.

## Start

```sh
nix develop                # or `direnv allow` once, with nix-direnv
bin/nix-dev up             # every service, in the process-compose UI
```

The first start installs the backend's locked dependencies with `uv`,
the frontend and mail templates' with `yarn`, runs the migrations and
creates the superuser `admin@example.com` / `admin`. Then:

| What | Where |
|---|---|
| Frontend | http://localhost:3000 (Keycloak users as with Docker, e.g. `drive` / `drive`) |
| Backend API, Django admin | http://localhost:8071 |
| Keycloak (through nginx) | http://localhost:8083 (admin console: `admin` / `admin`; for `kcadm.sh`, the client `admin-dev` / `admin`) |
| RustFS console | http://localhost:9001 (`drive` / `password`) |
| Mailpit | http://localhost:1081 |

`bin/nix-dev up -t=false` runs without the UI, with every log on stdout.
Stop with `Ctrl+C` (or `F10` in the UI).

## Commands

```sh
bin/nix-dev manage <args>   # python manage.py <args>, e.g. createsuperuser
bin/nix-dev env <command>   # any command with the development settings,
                            # e.g. bin/nix-dev env src/backend/.venv/bin/pytest
```

## Settings

`bin/nix-dev` loads the env files of `compose.yaml` with
`ENV_OVERRIDE=nix`: `env.d/development/common` then `common.nix`, and
`postgresql` then `postgresql.nix`. The `.nix` files only point the host
names of the containers to `localhost`. Put your own settings in
`env.d/development/common.nix.local`, loaded last and ignored by git.

## Data

Everything the services store is in `data/nix/`: the database, the
buckets, Keycloak (realm imported from `docker/auth/realm.json` at each
start), nginx and Mailpit. Delete that folder to start from scratch.

## Not included

The office editors (Collabora, OnlyOffice) do not run with Nix yet:
`WOPI_CLIENTS` is empty, so files open for download only.
