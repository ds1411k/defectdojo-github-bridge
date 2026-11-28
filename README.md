# GitHub–DefectDojo Bridge

A Python bridge that synchronizes DefectDojo findings with GitHub issues.

The bridge runs as a one-shot process. It performs one synchronization cycle and exits, so it can be invoked from Jenkins, cron, or another scheduler. It does not require a dedicated Jenkinsfile.

## Features

- Creates GitHub issues for active, non-duplicate DefectDojo findings.
- Prevents duplicate GitHub issues by storing finding-to-issue mappings in PostgreSQL.
- Closes GitHub issues when DefectDojo findings are mitigated, inactive, or deleted.
- Reopens issues when findings become active again.
- Synchronizes supported GitHub state changes back to DefectDojo.
- Supports configurable severity filtering.
- Retries transient HTTP failures.
- Runs as a non-root user inside Docker.

## Project files

| File | Purpose |
|---|---|
| `orchestrator.py` | Runs the synchronization workflow |
| `dojo_client.py` | Communicates with the DefectDojo API |
| `github_client.py` | Communicates with the GitHub API |
| `mapping_store.py` | Stores finding-to-issue mappings in PostgreSQL |
| `issue_formatter.py` | Builds GitHub issue titles, bodies, and labels |
| `config.py` | Loads and validates environment configuration |
| `Dockerfile` | Builds the bridge container |
| `docker-compose.yml` | Runs the bridge with PostgreSQL |
| `requirements.txt` | Python dependencies |
| `tests/` | Automated tests |

## PostgreSQL schema

The bridge automatically creates the following table when it connects to PostgreSQL:

```sql
CREATE TABLE IF NOT EXISTS public.finding_mapping (
    dojo_finding_id     BIGINT PRIMARY KEY,
    github_issue_number BIGINT NOT NULL,
    github_repo         TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    last_synced_at      TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_finding_mapping_issue_number
    ON public.finding_mapping (github_issue_number, github_repo);
```

The table provides the bridge’s idempotency layer. A DefectDojo finding ID can have only one mapping, which prevents repeated runs from creating duplicate GitHub issues.

## Configuration

The bridge reads configuration from environment variables. A local `.env` file can be used for development.

Never commit real tokens or passwords.

Example `.env`:

```dotenv
DOJO_API_URL=https://defectdojo.example.com
DOJO_API_TOKEN=replace-with-defectdojo-token

# Configure either the product ID or product name.
DOJO_PRODUCT_ID=1
# DOJO_PRODUCT_NAME=Example Application

GITHUB_TOKEN=replace-with-github-token
GITHUB_OWNER=example-organization
GITHUB_REPO=example-repository

MIN_SEVERITY=High

BRIDGE_DB_HOST=db
BRIDGE_DB_PORT=5432
BRIDGE_DB_NAME=bridge
BRIDGE_DB_USER=bridge
BRIDGE_DB_PASSWORD=replace-with-database-password
# BRIDGE_DB_SSLMODE=require

LAST_SYNC_STATE_PATH=/data/last_sync_state.json

HTTP_MAX_RETRIES=5
HTTP_BACKOFF_BASE_SECONDS=1
HTTP_TIMEOUT_SECONDS=30
LOG_LEVEL=INFO
```

### Required variables

| Variable | Description |
|---|---|
| `DOJO_API_URL` | DefectDojo base URL |
| `DOJO_API_TOKEN` | DefectDojo API token |
| `DOJO_PRODUCT_ID` or `DOJO_PRODUCT_NAME` | DefectDojo product to synchronize |
| `GITHUB_TOKEN` | GitHub access token |
| `GITHUB_OWNER` | GitHub organization or account |
| `GITHUB_REPO` | Target GitHub repository |
| `BRIDGE_DB_HOST` | PostgreSQL hostname |
| `BRIDGE_DB_NAME` | PostgreSQL database |
| `BRIDGE_DB_USER` | PostgreSQL user |
| `BRIDGE_DB_PASSWORD` | PostgreSQL password |

### Optional variables

| Variable | Default | Description |
|---|---:|---|
| `BRIDGE_DB_PORT` | `5432` | PostgreSQL port |
| `BRIDGE_DB_SSLMODE` | unset | PostgreSQL SSL mode |
| `MIN_SEVERITY` | `High` | Minimum finding severity |
| `LAST_SYNC_STATE_PATH` | `./last_sync_state.json` | Two-way synchronization state file |
| `HTTP_MAX_RETRIES` | `5` | Maximum HTTP retries |
| `HTTP_BACKOFF_BASE_SECONDS` | `1.0` | Retry backoff base |
| `HTTP_TIMEOUT_SECONDS` | `30.0` | HTTP request timeout |
| `LOG_LEVEL` | `INFO` | Application logging level |

Valid severity values are:

- `Info`
- `Low`
- `Medium`
- `High`
- `Critical`

## Run with Docker Compose

Start PostgreSQL:

```bash
docker compose up -d db
```

Run one synchronization cycle:

```bash
docker compose run --rm bridge
```

The Compose configuration uses named volumes:

- `bridge_pg_data` stores PostgreSQL data.
- `bridge_state` stores the last synchronization state.

Do not remove these volumes unless the stored mapping and synchronization state are no longer needed.

## Run without Docker

Install the dependencies:

```bash
python -m pip install -r requirements.txt
```

Configure the required environment variables, then run:

```bash
python orchestrator.py
```

A reachable PostgreSQL instance must be available.

## Jenkins integration

The bridge does not require a dedicated Jenkinsfile. Add it as a stage in an application’s existing pipeline.

Example:

```groovy
stage('Sync DefectDojo Findings to GitHub') {
    steps {
        withCredentials([
            string(
                credentialsId: 'defectdojo-api-token',
                variable: 'DOJO_API_TOKEN'
            ),
            string(
                credentialsId: 'github-api-token',
                variable: 'GITHUB_TOKEN'
            ),
            usernamePassword(
                credentialsId: 'bridge-postgres',
                usernameVariable: 'BRIDGE_DB_USER',
                passwordVariable: 'BRIDGE_DB_PASSWORD'
            )
        ]) {
            sh '''
                docker run --rm \
                  -e DOJO_API_URL="$DOJO_API_URL" \
                  -e DOJO_API_TOKEN="$DOJO_API_TOKEN" \
                  -e DOJO_PRODUCT_ID="$DOJO_PRODUCT_ID" \
                  -e GITHUB_TOKEN="$GITHUB_TOKEN" \
                  -e GITHUB_OWNER="$GITHUB_OWNER" \
                  -e GITHUB_REPO="$GITHUB_REPO" \
                  -e BRIDGE_DB_HOST="$BRIDGE_DB_HOST" \
                  -e BRIDGE_DB_PORT="${BRIDGE_DB_PORT:-5432}" \
                  -e BRIDGE_DB_NAME="$BRIDGE_DB_NAME" \
                  -e BRIDGE_DB_USER="$BRIDGE_DB_USER" \
                  -e BRIDGE_DB_PASSWORD="$BRIDGE_DB_PASSWORD" \
                  -e MIN_SEVERITY="${MIN_SEVERITY:-High}" \
                  your-registry/defectdojo-github-bridge:latest
            '''
        }
    }
}
```

Store tokens and database credentials in Jenkins Credentials. Do not place credentials directly in the Jenkinsfile.

The exact Docker image name, environment settings, network configuration, and credential IDs should be adjusted for the target Jenkins environment.

## Docker image

Build the image:

```bash
docker build -t defectdojo-github-bridge:latest .
```

The container runs:

```text
python orchestrator.py
```

It performs one synchronization cycle and exits. Jenkins or another external scheduler controls how often it runs.

## Security notes

- Do not commit `.env` files containing real credentials.
- Use credentials with the minimum required permissions.
- Keep PostgreSQL inaccessible from untrusted networks.
- Use PostgreSQL SSL when connecting over a network.
- Store Jenkins secrets in Jenkins Credentials.
- Do not print API tokens or database passwords in build logs.
