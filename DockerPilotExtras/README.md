# DockerPilot Extras - CI/CD Manager (Web)

Web application complementing [DockerPilot](https://github.com/DozeyUDK/DockerPilot) - graphical interface for managing CI/CD workflows for GitLab and Jenkins.

## Quick Start

> **Stability notice:** DockerPilotExtras is not yet stable and is under active development.

### 1. Install Dependencies

**One-time setup (recommended on Ubuntu/Debian 24.04+):**
```bash
cd DockerPilotExtras
chmod +x setup_extras.sh && ./setup_extras.sh
```
This creates a `.venv`, installs Python dependencies (avoids PEP 668 error), and optionally runs `npm install` in `frontend/` if Node.js is installed.

**Node.js** is not installed by the script. Install it if you need the frontend:
- Debian/Ubuntu: `sudo apt install nodejs npm`
- Or: https://nodejs.org/

**Manual install (if you prefer):**
```bash
# Backend (use venv on systems with PEP 668)
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# Frontend
cd frontend && npm install
```

### 2. Development Mode

**Terminal 1 - Backend Flask:**
```bash
python run_dev.py
```
Backend will be available at `http://localhost:5000`

**Terminal 2 - Frontend React:**
```bash
cd frontend
npm run dev
```
Frontend will be available at `http://localhost:3000`

### 3. Local Built-Frontend Mode

**1. Build frontend:**
```bash
cd frontend
npm run build
```

**2. Run backend locally (also serves frontend; not a production WSGI server):**
```bash
python run_dev.py
```

For production, use the authenticated HTTPS Nginx/Gunicorn configuration below.

### Security Configuration

Extras binds to `127.0.0.1` by default. Set allowed browser origins and secure cookies explicitly in production. Any direct non-loopback backend bind requires web authentication:

```bash
# Comma-separated list of allowed origins
export CORS_ORIGINS="https://extras.example.com"

# Ensure cookies are marked Secure when behind HTTPS
export SESSION_COOKIE_SECURE=true

# Enable web-panel authentication before any direct non-loopback bind
export WEB_AUTH_ENABLED=true
export WEB_AUTH_USERNAME=admin
export WEB_AUTH_PASSWORD=change-me-now

# Keep HOST on loopback; use the HTTPS reverse proxy recipe below for network access.

# Optional TOTP MFA (Google/Microsoft Authenticator, Base32 secret)
export WEB_AUTH_TOTP_SECRET=JBSWY3DPEHPK3PXP

# Session inactivity timeout (minutes)
export APP_SESSION_IDLE_MINUTES=45

# Login abuse protection (failed attempts per client IP / window)
export AUTH_LOGIN_MAX_FAILURES=5
export AUTH_LOGIN_WINDOW_SECONDS=60

# If Extras is behind a reverse proxy, explicitly trust only the direct proxy
# IP/CIDR so X-Forwarded-For can be used for per-client login limiting.
# Example for nginx proxy_pass to 127.0.0.1:5000:
export AUTH_TRUSTED_PROXY_CIDRS="127.0.0.1/32"
export CORS_ORIGINS="https://your-domain.com"

# Required for stable production sessions (do not use a generated-per-start value)
export SECRET_KEY=replace-with-a-long-random-value

# Optional: provide the Fernet master key from a secret manager.
# If omitted, Extras creates ~/.dockerpilot_extras/.secrets.key with mode 0600.
# export DOCKERPILOT_EXTRAS_SECRET_KEY='<fernet-key>'
```

`X-Forwarded-For` is ignored unless the direct socket peer belongs to `AUTH_TRUSTED_PROXY_CIDRS`.
Do not trust broad client networks; `0.0.0.0/0` and `::/0` are rejected.

### 4. Using Loader Script (Recommended)

For easier startup, use the loader script that starts both backend and frontend:

```bash
.venv/bin/python loader.py
# or after: source .venv/bin/activate
python loader.py
```

This will automatically:
- Check dependencies
- Start Flask backend
- Start React frontend
- Handle port conflicts
- Stop both servers on Ctrl+C

## Features

- **CI/CD Pipeline Generator** - Create pipelines for GitLab CI and Jenkins
- **Pipeline Workbench** - Start from Node.js CI, Python CI or delivery profiles, inspect the ordered stages, and resolve configuration errors before generation
- **Preview Freshness** - Editing the configuration marks the previous output as outdated; regenerate before saving or downloading it
- **Saved Pipeline Library** - List, open and download allowlisted pipeline artifacts without executing or publishing them
- **Container CI/CD Flow** - Build, test, scan, deploy, smoke and rollback-ready templates
- **Environment Promotion** - Workflow dev → staging → prod
- **Status and Monitoring** - Check Docker and DockerPilot status

## Architecture

### Pipeline profiles

In **CI/CD Pipelines**, choose a profile and apply it to fill the stages and test
settings. Project name, image, Dockerfile and selected CI provider are retained.
CI profiles build, test and scan without deployment. The delivery profile also
deploys and runs a smoke test; supply your application's HTTP(S) health URL.
Profiles are editable starting points, not running CI integrations.

Tests run inside the image, so it must contain the selected test tools and code.
Runners need Docker and registry credentials; deployment jobs additionally need
DockerPilot and a deployment configuration. Review the generated file and add it
to your GitLab or Jenkins repository to run it. Generating or downloading a file
does not execute a pipeline. **Save** writes it to the Extras server's configured
pipeline directory, not to your source repository.

Stage order is always build → test → scan → deploy → smoke. Smoke tests require
deployment, an HTTP(S) URL and 1–60 retries. The `{env}` URL placeholder is only
supported by GitLab with multi-environment deployment enabled. API generation and
integration return HTTP 400 with field errors for invalid configurations.

Frontend checks: `cd DockerPilotExtras/frontend && npm ci && npm test && npm run build`.

### Components

- **Backend**: Flask (Python) - REST API
- **Frontend**: React + Vite - Single Page Application
- **Integration**: DockerPilot CLI
- **State Storage**: file JSON (legacy/default) or PostgreSQL (single source of truth)

## State Storage (Single Source Of Truth)

DockerPilot Extras now supports PostgreSQL as persistent state backend for:
- servers configuration
- environment → server mapping
- deployment history

Default mode is still file-based (`~/.dockerpilot_extras/*.json`), but you can switch to PostgreSQL.

### PostgreSQL schema (versioned)

Schema is managed with migration metadata + checksum validation to avoid silent table drift.

Tables:
- `dp_schema_migrations` - migration version/checksum history
- `dp_servers` - servers and auth payload (JSONB for secrets/metadata)
- `dp_settings` - global settings (for example `default_server`)
- `dp_env_servers` - environment mapping (`dev/staging/prod` → `server_id`)
- `dp_deployment_history` - deployment execution history

If migration checksum doesn't match expected schema version, backend refuses to continue in PostgreSQL mode.

### Configure storage backend

Using environment variables:

```bash
export DP_STORAGE_BACKEND=postgres
export DP_POSTGRES_HOST=127.0.0.1
export DP_POSTGRES_PORT=5432
export DP_POSTGRES_DB=dockerpilot_extras
export DP_POSTGRES_USER=postgres
export DP_POSTGRES_PASSWORD=your-password
export DP_POSTGRES_SSLMODE=prefer
export DP_POSTGRES_SCHEMA=DockerPilot
export DP_POSTGRES_TABLE_PREFIX=dp_
export DP_POSTGRES_AUTO_CREATE_SCHEMA=false
python run_dev.py
```

PostgreSQL layout controls:
- `schema` (default: `DockerPilot`)
- `table_prefix` (default: `dp_`)
- `tables` (optional explicit names per role)
- `auto_create_schema` (default: `false`; set `true` only when account can create schema)

This allows using a restricted DB account (DevOps/AppOps) without full DBA privileges.

Or using API:
- `POST /api/storage/configure` with `{"backend":"postgres","postgres":{...},"migrate_from_file":true}`
- `POST /api/storage/configure` with `{"backend":"file"}` to switch back

Example with explicit schema and table prefix:
```bash
curl -X POST http://localhost:5000/api/storage/configure \
  -H "Content-Type: application/json" \
  -d '{
    "backend":"postgres",
    "postgres":{
      "host":"127.0.0.1",
      "port":5432,
      "database":"dockerpilot_extras",
      "user":"postgres",
      "password":"secret",
      "schema":"DockerPilot",
      "table_prefix":"dp_",
      "auto_create_schema":true
    },
    "migrate_from_file":true
  }'
```

### Use existing local container (`postgres-dozeyserver`)

1. Discover runtime params:
```bash
curl http://localhost:5000/api/storage/discover-local-postgres?container_name=postgres-dozeyserver
```

2. Configure PostgreSQL storage:
```bash
curl -X POST http://localhost:5000/api/storage/configure \
  -H "Content-Type: application/json" \
  -d '{"backend":"postgres","container_name":"postgres-dozeyserver","migrate_from_file":true}'
```

### Bootstrap PostgreSQL container next to app

The bootstrap API requires an explicit PostgreSQL password. Generate a strong random secret instead of relying on a product default:

```bash
POSTGRES_BOOTSTRAP_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"

curl -X POST http://localhost:5000/api/storage/bootstrap-local-postgres \
  -H "Content-Type: application/json" \
  -d "$(cat <<JSON
{
  \"container_name\":\"postgres-dozeyserver\",
  \"image\":\"postgres:16-alpine\",
  \"host_port\":5432,
  \"database\":\"dockerpilot_extras\",
  \"user\":\"dockerpilot\",
  \"password\":\"${POSTGRES_BOOTSTRAP_PASSWORD}\",
  \"configure_storage\":true,
  \"migrate_from_file\":true
}
JSON
)"
```

## Requirements

- Python 3.10+
- Node.js 18+ and npm
- Docker 20.10+
- DockerPilot installed and available in PATH

## Installation

### 1. Backend (Flask)

```bash
# Install Python dependencies
pip install -r requirements.txt

# Optionally export configuration before starting the app
export PORT=5000
export CORS_ORIGINS="http://localhost:3000,http://localhost:5000"
```

### 2. Frontend (React)

```bash
cd frontend

# Install Node.js dependencies
npm install

# Or if you use yarn
yarn install
```

### 3. DockerPilot Verification

```bash
# Check if DockerPilot is installed
dockerpilot --version

# If not, install from: https://github.com/DozeyUDK/DockerPilot
```

## Basic Usage

### Pipeline Generator

1. Open `http://localhost:3000` (dev) or `http://localhost:5000` (prod)
2. Select **"CI/CD Pipelines"** tab
3. Fill in the form:
   - Type: GitLab CI or Jenkins
   - Project name
   - Docker Image
   - Stages (build, test, scan, deploy, smoke)
4. Click **"Generate Pipeline"**
5. View preview and save/download
6. Use **"Saved Pipelines"** to refresh, open, or download artifacts previously saved on the Extras server

### Environment Promotion

1. Go to **"Environments"** tab
2. Use promotion buttons: DEV → STAGING → PROD
3. Confirm promotion
4. If DEV and Pre-Prod share one server, UI uses environment-scoped assignments to avoid duplicate full-host container lists.

### Status

1. Go to **"Status"** tab
2. Check Docker and DockerPilot status (local or selected remote server scope)
3. Run **Setup Preflight** to verify local Extras dependencies (Python/Node/npm/Docker/DockerPilot)
4. View container list

## Hosting

### On the Same Host as DockerPilot

Extras listens on `127.0.0.1:5000` by default:

```bash
export PORT=5000
python run_dev.py
```

Unauthenticated mode is intentionally direct-loopback only. Do not expose it through
`flask run`, an external WSGI bind, or a reverse proxy; enable web authentication first.

Do not expose Extras directly over plaintext LAN/HTTP. For network access, keep Gunicorn on loopback and put it behind an HTTPS reverse proxy as shown below. This keeps credentials and session cookies off cleartext transport.

The Vite development server is for local development only and should remain on loopback.

### Configuration with Reverse Proxy (Nginx)

If nginx connects to Extras over loopback, configure the backend to trust only loopback as the
forwarding proxy. For Docker or another network topology, use the exact proxy IP/CIDR instead.

```bash
export WEB_AUTH_ENABLED=true
export WEB_AUTH_USERNAME=admin
export WEB_AUTH_PASSWORD='replace-with-a-strong-secret'
# Generate once, store securely, and reuse the same value across restarts:
# python -c 'import secrets; print(secrets.token_urlsafe(64))'
export SECRET_KEY='replace-with-a-persistent-random-secret'
export SESSION_COOKIE_SECURE=true
export FLASK_ENV=production
export AUTH_TRUSTED_PROXY_CIDRS="127.0.0.1/32"
export CORS_ORIGINS="https://your-domain.com"
gunicorn --worker-class gthread --threads 4 --timeout 360 --bind 127.0.0.1:5000 backend.app:app
```

Then configure a dedicated HTTPS hostname (not a /extras/ subpath) and append the real client address:

```nginx
# /etc/nginx/sites-available/dockerpilot-extras
server {
    listen 80;
    server_name your-domain.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name your-domain.com;

    ssl_certificate /etc/letsencrypt/live/your-domain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/your-domain.com/privkey.pem;

    # Extras is built for root-relative /assets and /api paths.
    # Use a dedicated hostname and proxy the entire root.
    location / {
        proxy_pass http://127.0.0.1:5000/;
        proxy_read_timeout 360s;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }
}
```

Extras ignores `X-Forwarded-For` from peers outside `AUTH_TRUSTED_PROXY_CIDRS`. This prevents a
direct client from rotating spoofed forwarding headers to bypass login throttling. Conversely, omitting
the trusted proxy configuration behind nginx makes all proxied logins share nginx's socket IP and can
allow one client to exhaust that shared rate-limit bucket.

### Configuration with DockerPilot

If DockerPilot runs on port 8080, you can configure DockerPilot Extras on port 5000:

```bash
# Set environment variable
export PORT=5000

# Local development only
python run_dev.py
```

## Project Structure

```
DockerPilotExtras/
├── backend/
│   ├── app.py              # Flask main application
│   ├── config.py           # Configuration
│   └── __init__.py
├── frontend/
│   ├── src/
│   │   ├── pages/          # Page components
│   │   ├── services/       # API services
│   │   ├── App.jsx         # Main component
│   │   └── main.jsx
│   ├── package.json
│   └── vite.config.js
├── utils/
│   └── pipeline_generator.py
├── requirements.txt
├── run_dev.py
└── README.md
```

## API Endpoints

### Pipeline
- `POST /api/pipeline/generate` - Generate pipeline
- `POST /api/pipeline/save` - Save pipeline
- `GET /api/pipeline/saved` - List saved pipeline artifacts and metadata
- `GET /api/pipeline/saved/<filename>` - Read one saved pipeline artifact

Saved artifacts are limited to `.gitlab-ci.yml`, `Jenkinsfile`, and `pipeline.yml`.
The maximum UTF-8 encoded size is 1 MiB. Save responses expose only the artifact
name in `path`, never the host's absolute filesystem path.

### Deployment
- `GET /api/deployment/config` - Get configuration
- `POST /api/deployment/config` - Save configuration
- `POST /api/deployment/execute` - Execute deployment
- `GET /api/deployment/history` - Deployment history

### Environment
- `POST /api/environment/promote` - Promote environment
- `GET /api/environment/container-bindings` - Get explicit environment → container assignment map
- `PUT /api/environment/container-bindings` - Update explicit environment → container assignment map

### Status
- `GET /api/status` - Docker and DockerPilot status with context (local/remote)
- `GET /api/preflight` - Setup preflight checks (Python deps, Node/npm, Docker, DockerPilot)
- `GET /api/containers` - Container list
- `GET /api/health` - Health check

### Container migrations

- `POST /api/containers/migrate` - Legacy synchronous migration endpoint
- `POST /api/containers/migrations` - Queue an asynchronous migration (`202`)
- `GET /api/containers/migrations` - List active asynchronous migrations
- `GET /api/containers/migrations/<migration_id>` - Read one migration job
- `DELETE /api/containers/migrations/<migration_id>` - Request cooperative cancellation

Asynchronous migration state and the bounded queue are process-local and kept
in memory. Jobs do not survive a backend restart and are not shared between
multiple WSGI workers. Run a single Extras backend process when using these
endpoints; a multi-process deployment requires a shared durable queue/store.

### Storage
- `GET /api/storage/status` - Active storage backend and health/schema info
- `POST /api/storage/test-postgres` - Test PostgreSQL connectivity
- `GET /api/storage/discover-local-postgres` - Inspect existing local PostgreSQL container
- `POST /api/storage/bootstrap-local-postgres` - Create/start local PostgreSQL container
- `POST /api/storage/configure` - Switch storage backend (`file`/`postgres`) and migrate state

## Troubleshooting

### Backend won't start

```bash
# Check if all dependencies are installed
pip install -r requirements.txt

# Check if port 5000 is free
netstat -an | grep 5000
```

### Frontend doesn't connect to backend

- Check if backend is running on port 5000
- Check proxy configuration in `frontend/vite.config.js`
- In production mode, make sure frontend is built

### DockerPilot not found

```bash
# Check if DockerPilot is in PATH
which dockerpilot  # Linux/Mac
where dockerpilot  # Windows

# Check if it works
dockerpilot --version
```

### CORS Errors

Backend allows the local development origins on ports 3000 and 5000 by default. In production,
set `CORS_ORIGINS` in the process environment to the exact HTTPS origins that host the web panel.

## Security

- **SECRET_KEY**: Change `SECRET_KEY` in production (set via `SECRET_KEY` environment variable)
- **CORS**: Configure `CORS_ORIGINS` to limit access (set via `CORS_ORIGINS` environment variable)
- **HTTPS**: Use HTTPS in production
- **Authentication**: Web auth with session + MFA TOTP is optional only for loopback-only use and required for any direct non-loopback bind (`WEB_AUTH_ENABLED=true`)
- **CSRF**: When web auth is enabled, all mutating `/api/*` requests require a session-bound `X-CSRF-Token`; the bundled frontend sends it automatically
- **Login rate limiting**: Failed login attempts are bounded per client IP (`AUTH_LOGIN_MAX_FAILURES`, `AUTH_LOGIN_WINDOW_SECONDS`). Behind a reverse proxy, set `AUTH_TRUSTED_PROXY_CIDRS` to only the direct trusted proxy IP/CIDR; forwarded headers from other peers are ignored
- **Credentials at rest**: Server passwords, private keys, key passphrases and stored server TOTP secrets are encrypted before file/PostgreSQL persistence. The Fernet master key comes from `DOCKERPILOT_EXTRAS_SECRET_KEY` or `~/.dockerpilot_extras/.secrets.key` (mode `0600`)
- **SSH host identity**: Remote SSH connections use a managed `~/.dockerpilot_extras/known_hosts`; unknown hosts must be explicitly trusted by SHA256 fingerprint and mismatches fail closed. Managed host-key updates are serialized and atomically replaced so readers never observe a partially written file
- **Privilege elevation**: The browser/API never accepts or stores an OS sudo password. Backed-up promotion uses a short-lived, one-time, session-bound authorization capability scoped to one container/from-env/to-env operation; the capability can authorize the existing privileged Docker backup helper but does not grant Docker or sudo authority by itself

### Environment Variables

Set configuration in the shell or service environment before starting Extras. The application does
not load a `.env` file automatically. For Linux/macOS, for example:
```bash
export PORT=5000
export FLASK_ENV=development
export SECRET_KEY=your-secret-key-here
export CORS_ORIGINS=http://localhost:3000,http://localhost:5000
export SESSION_COOKIE_SECURE=false

# Web auth is optional only while Extras stays on loopback
export WEB_AUTH_ENABLED=false

# Backend bind; defaults to 127.0.0.1. Non-loopback requires WEB_AUTH_ENABLED=true.
export HOST=127.0.0.1

# Vite dev bind; defaults to 127.0.0.1. Non-loopback requires WEB_AUTH_ENABLED=true.
export VITE_HOST=127.0.0.1
export WEB_AUTH_USERNAME=admin
export WEB_AUTH_PASSWORD=change-me
# Prefer PBKDF2 hash in production:
# export WEB_AUTH_PASSWORD_HASH='pbkdf2_sha256$600000$your-salt$your-hex-digest'

# MFA TOTP (optional)
export WEB_AUTH_TOTP_SECRET=

# Session inactivity timeout in minutes
export APP_SESSION_IDLE_MINUTES=45

# Failed-login limiter
export AUTH_LOGIN_MAX_FAILURES=5
export AUTH_LOGIN_WINDOW_SECONDS=60

# Only when running behind a trusted reverse proxy. Use exact proxy IP/CIDRs.
# X-Forwarded-For is otherwise ignored.
# export AUTH_TRUSTED_PROXY_CIDRS='127.0.0.1/32'

# Optional secret-store master key. If omitted, a persistent mode-0600 key file is generated.
# export DOCKERPILOT_EXTRAS_SECRET_KEY='<fernet-key>'

# Elevation token TTL in seconds (for privileged operations)
export ELEVATION_TOKEN_TTL_SECONDS=120
```

In PowerShell, set the same values with `$env:NAME = "value"`. For persistent deployments, define
them in the systemd unit, container configuration, or process manager that launches Extras.

### SSH host-key trust

When adding or testing a remote server for the first time, Extras does not silently accept the SSH host key. The API returns the observed SHA256 fingerprint; verify it out-of-band, then use **Trust this fingerprint** in the server form. The accepted key is stored in `~/.dockerpilot_extras/known_hosts`. A later key mismatch is rejected until the operator deliberately updates trust.

Legacy plaintext server credentials are migrated to encrypted-at-rest values on backend startup. Back up the secret-store master key together with persistent Extras state; losing that key makes encrypted server credentials unrecoverable.

## API Documentation

The endpoint reference is maintained above. `/api/health` is a health check, while request and
response implementations live in `backend/api.py` and `backend/resources/`.

## Support

If you encounter issues:
1. Check backend and frontend logs
2. Verify Docker and DockerPilot status
3. Report an issue in the repository

## License

MIT License - see [LICENSE](LICENSE)

## Related Projects

- [DockerPilot](https://github.com/DozeyUDK/DockerPilot) - Main Docker management tool

---

**DockerPilot Extras** - Web-based CI/CD Manager for DockerPilot

## Observability and centralized logging

DockerPilot Extras writes structured JSONL application logs to `~/.dockerpilot_extras/logs/extras.jsonl` by default. Console output is intentionally concise; successful GET polling requests are not emitted as access-log entries. Logs rotate locally and can be collected by Grafana Alloy and queried in an existing Loki/Grafana deployment.

See the [Grafana Loki integration guide](docs/observability/grafana-loki.md) for log configuration, permissions, Alloy setup, LogQL examples, and the importable dashboard under `observability/grafana/`.

### Migration recovery journal

Before tracked target mutations, the backend persists a private JSON recovery
record under `~/.dockerpilot_extras/migration-recovery/<journal_id>.json`.
A failed migration response (and its async job metadata, while available)
contains the journal ID. Records also survive backend restarts. Inspect
`in_progress` records after a crash and `failed` records after an error; neither
status proves that any listed resource was created by this operation. An
`attempted` stage can mean a command was never executed or its response was
lost. Never delete resources solely on the basis of this journal.

The backend writes a temporary file, fsyncs it, atomically replaces the
previous record and fsyncs the containing directory on POSIX. The journal
directory must be owned by the backend with no group/other access (0700),
and files are 0600. A failed journal write blocks the next tracked mutation.
Windows uses inherited ACLs and does not provide portable directory fsync.
Power-loss durability depends on the underlying filesystem and storage.
The journal is an observation log, not a transactional rollback or durable
job queue. Records are retained; administrators should archive/remove
reviewed records according to local retention policy. No automated cleanup
of Docker resources is performed.

Recovery journals can also be inspected through the read-only authenticated
API (disabled in demo mode):

- `GET /api/containers/migration-recovery` — list journal IDs and statuses;
  use the returned `next_cursor` as `?after=...` for the next page (100 entries).
- `GET /api/containers/migration-recovery/<journal_id>` — read a journal
  without contacting Docker hosts.
- `GET /api/containers/migration-recovery/<journal_id>?reconcile=true` —
  observe resources on the currently configured target. This checks Docker
  inventories and host bind path metadata, without modifying resources.

Version 1 journals record a server registration ID, not an immutable engine
identity. The report therefore identifies the currently observed Docker
engine but never claims it is the original destination. A name match is not
proof of ownership; an ID mismatch may mean the name was reused. Inventory
failure is `unknown`, not absence. `not_observed` only describes a successful
inventory at the time of the request. A bind path stat is a host observation,
not proof of the filesystem mounted inside the Docker engine. In-progress
records may belong to a live operation. No journal status is changed by
reconciliation, and no cleanup is authorized.

New migration journals use schema v2 and bind the target Docker Engine ID
before image import. The backend rechecks that ID at tracked mutation
checkpoints and before source cutover. Reconciliation refuses resource probes
on a mismatched engine and discards observations if the engine changes during
the scan. Version 1 journals remain readable with unverified target identity.
These are observation-based checks, not atomic engine locks; an engine ID
does not authenticate a host or establish resource ownership.

New production journals use schema v3, pinning distinct source and target
Docker Engine IDs. Local Docker SDK and CLI must report the same engine ID.
The executor rechecks engine identity at export, mount-transfer, target
mutation and cutover checkpoints. Older v1 and v2 journals remain readable;
reconciliation is still a read-only observation of the target, not a source
ownership proof. These checks are not atomic locks and cannot detect a
transient engine switch between observations.

### Runtime healthcheck preservation

Migration and Copy to Host recreate the effective source Docker healthcheck,
including shell-form commands, explicit disabling and interval, timeout,
retry, start-period and start-interval settings. Durations use integer
nanoseconds. Exec-form healthchecks are inherited from the immutable image
only when the argument vector matches exactly; a different runtime exec
override requires manual deployment because Docker CLI cannot reproduce it.
Unsupported or malformed configurations fail closed. The destination CLI
and engine must support the requested healthcheck options (including
start-interval on sufficiently recent versions).

The classic migration compares the target's inspected healthcheck config
with the source before cutover, and requires a configured healthcheck to
actually report healthy. A stopped Copy to Host verifies its created
container's config before returning success; it does not start the copy
or claim that its check has run. The readiness polling budget remains
bounded, so slow-starting applications may require manual intervention.
This concerns runtime migration, not the separate saved deployment YAML
format. No automatic rollback or target deletion is introduced.

### Mount archive extraction safety

Before upload or restore, the source TAR is validated against its intended
restore namespace. Directory and volume archives must contain a directory
root and explicit directory ancestors. A file bind archive must contain
exactly its expected regular file, without sibling entries or parent
metadata. Absolute paths, parent traversal, writes beneath non-directory
entries, forward hardlinks and absolute or parent-relative symlink targets
are rejected. Safe relative leaf symlinks and in-archive hardlinks remain
supported. Device nodes, set-ID regular files, sparse and PAX extensions
are not supported by this conservative restore policy; use a reviewed
manual migration for these cases.

Restore helpers mount the explicit destination, disable networking, use a
read-only container root filesystem, drop MKNOD, and enable
no-new-privileges. They refuse nonempty directory/volume destinations or
an existing file-bind destination and use TAR's no-overwrite option.
Generated Copy to Host volume names are also checked for collisions.
Bind directory creation requires the SSH/local account to have permission
to create the destination path; root-level file binds require manual
deployment. These checks reduce extraction risk but are not an atomic
filesystem sandbox: concurrent host writers, mount aliases, differences
between TAR implementations and changes between checks remain limitations.
Failed restores can leave partial data for manual recovery.
