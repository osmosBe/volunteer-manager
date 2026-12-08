# Volunteer Manager

An open-source web application for planning events and coordinating volunteers—from public registration to shift assignment, briefing, check-in, materials, and operational communication.

The application is organization-neutral and can run without Microsoft Azure or any vendor-specific infrastructure. The user interface is currently German; setup and operations documentation is English.

[![CI](https://github.com/osmosBe/volunteer-manager/actions/workflows/ci.yml/badge.svg)](https://github.com/osmosBe/volunteer-manager/actions/workflows/ci.yml)
[![Deploy to Azure](https://aka.ms/deploytoazurebutton)](https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2Fraw.githubusercontent.com%2FosmosBe%2Fvolunteer-manager%2Fmain%2Finfra%2Fazuredeploy.json)

## Contents

- [Overview](#overview)
- [Features](#features)
- [Architecture](#architecture)
- [Choose a deployment](#choose-a-deployment)
- [Quick start: local development](#quick-start-local-development)
- [Docker Compose with SQLite](#docker-compose-with-sqlite)
- [Docker Compose with PostgreSQL](#docker-compose-with-postgresql)
- [Authentication](#authentication)
- [Permission management](#permission-management)
- [Transactional mail and Microsoft 365](#transactional-mail-and-microsoft-365)
- [Azure Container Apps](#azure-container-apps)
- [Database migrations and backups](#database-migrations-and-backups)
- [Diagnostics and troubleshooting](#diagnostics-and-troubleshooting)
- [Development and CI](#development-and-ci)
- [Security notes](#security-notes)
- [Operator acceptance and privacy procedures](deploy/operator-acceptance.md)

## Overview

Volunteer Manager provides one operational workspace for an event team and a privacy-conscious self-service flow for volunteers.

Volunteers can discover published events, select non-overlapping shifts, register, verify their email address, edit their registration through a random token, and cancel assignments. Administrators and managers can build event structures, manage capacities and waiting lists, review volunteers, assign shifts, prepare briefings, generate print/CSV views, and operate event-day check-in with QR codes and material hand-out/return tracking.

The application deliberately separates four concerns:

```text
Identity provider             Application                    Data and delivery
-----------------             -----------                    -----------------
EasyAuth or generic OIDC ---> AuthenticatedUser ----┐
                                                    ├─> permission engine -> routes/services
roles, groups, email -------> database mappings ----┘

business workflow ----------> MailService -----------> console or Microsoft Graph
SQLAlchemy/Alembic ----------> DATABASE_URL ----------> SQLite or PostgreSQL
```

That separation keeps the same application image usable in Azure Container Apps, Docker Compose, and Kubernetes. Azure EasyAuth, Microsoft Graph, PostgreSQL, and SQLite are provider choices rather than business-code dependencies.

### Current boundaries

- The UI is German; this README and operational documentation are English.
- SQLite is supported only for one application replica on a local disk.
- Generic OIDC login sessions are server-side but currently process-local; use one application replica until a shared session store is implemented.
- The `police` permission exists as a reserved placeholder and currently grants no routes.
- Administrators choose SMTP or Microsoft Graph under **Outbox**. Existing installations retain SMTP. Graph requires the configured shared mailbox and client-secret credentials. Console is available for local test mail.
- No local username/password database, bundled identity provider, Redis, Celery, or newsletter system is included.

## Features

### Volunteer experience

- Public event pages and multi-shift registration
- Capacity, waiting-list, age, and overlapping-shift validation
- Double opt-in email verification
- Token-protected registration editing and assignment cancellation
- Registration and assignment confirmation pages with QR codes

### Event operations

- Events, teams/areas, roles/tasks, shifts, and capacities
- Volunteer approval, rejection, assignment, and bulk actions
- Waiting-list promotion and briefing status
- Mobile event check-in, QR scan, check-out, material returns, and optional
  Goodiebag hand-out tracking with event defaults and per-shift overrides
- Print views for shift plans, check-in lists, and QR cards
- Contact and shift exports: use the XLSX download in the admin UI for spreadsheet work. Cells are written as text, preserving phone prefixes and leading zeroes. The legacy comma-delimited UTF-8 CSV URLs remain available for imports. Formula-like values, including phone numbers beginning with +, receive a leading apostrophe, so validate existing imports before relying on unchanged field values. Do not rely on that CSV protection after resaving in a spreadsheet.

### Guardian consent at check-in

When a minor verifies the registration address, or a manager creates a minor’s registration, the configured guardian-consent mail asks for the signed document by email. Configure the event contact address and the mail template with your organisation’s return instructions. Under **Mailflow & Vorlagen → Blankoformular für die Einwilligung**, template editors can attach an optional blank PDF (up to 1 MiB) to new requests. A queued request keeps the version selected when it was created, including when sent manually from the outbox. Volunteer managers or administrators record the guardian details, upload the returned PDF (up to 5 MiB) on that event registration, review it and explicitly approve it. Changes to the signed document, guardian details, name, registration address or date of birth require a fresh approval for future check-ins. Managers can verify a corrected date of birth when it changes a minor’s registration to 18+. Check-in staff see what is missing on both the list and the QR view. The PDF is stored with that registration in SQLite or PostgreSQL and is removed when the registration is deleted or anonymised.

### Administration and platform

- Database-backed role, group, and email permission mappings
- Audited permission and configuration changes
- Configurable database-backed logo/branding
- Mail templates, controlled outbox batches, and provider-neutral test mail
- Safe liveness, readiness, database, authentication, and mail diagnostics
- PostgreSQL and SQLite schema management through the same Alembic history

Demo data is fictional, uses only `example.invalid` addresses, and is never enabled by default outside the development deployment. Set `DEMO_MODE=true` to show a prominent warning on every HTML page. This visual mode is deliberately independent from `SEED_DEMO_DATA`: the former labels an environment, while the latter changes database contents.

### Outbox operation

For SMTP, use the relay hostname covered by its TLS certificate. Both STARTTLS
and implicit TLS (SMTPS) verify the hostname and certificate chain against the
application runtime's CA trust store. For a self-hosted relay with a private CA,
install its CA certificate in the application's trust store. In a Debian-based
container image, add the CA certificate as a PEM-encoded `.crt` file under
`/usr/local/share/ca-certificates/` and run `update-ca-certificates` during the
image build. Plain SMTP remains available for a trusted local relay when both
TLS options are switched off.

Registration queues `email_verification`; a change of address queues
`email_changed_verification`. Both default to automatic. Registration updates
and cancellations default to manual. Rejections and waitlist promotions default
to automatic. Administrators and managers can adjust the mode under **Mailflow & Vorlagen**.
A disabled template creates no new outbox entry. Saving a briefing creates a draft.
In the event’s **Briefings** page, review the audience and explicitly publish a
version to queue one mail per eligible address. The editable **Briefing veröffentlicht**
template includes the briefing text. Event-wide notices go to currently confirmed
participants who agreed to event contact. Team and role notices require a matching
confirmed or checked-in assignment. Public registrations also need a verified
address. The delivery worker rechecks the audience before handoff.

Automatic mode starts this publication’s deliveries immediately. The existing
hourly operating task can resume unattempted messages from published batches.
Manual mode leaves the batch in the outbox. Failed or ambiguous handoffs remain
visible there. Saving an event, recording that someone has read a briefing, or
deploying an update does not publish a briefing or send its contents.

Verification and registration-management links use the application's external
`APP_BASE_URL` when the message is queued. Azure DEV deploys the URL from the
GitHub development environment into the running Container App. For self-hosting,
set `APP_BASE_URL` to the public HTTPS address in the deployment environment.
To offer another domain, first bind its DNS name and TLS certificate to the
same deployment. Add its exact hostname to `MAIL_LINK_ALLOWED_HOSTS` in the
GitHub `development` environment or in the self-hosted environment and redeploy.
An invalid entry disables all additional domains. The app logs a warning and
uses its configured app address until the list is corrected and redeployed.
This optional comma-separated list accepts names such as
`anmeldung.example.org,events.example.org`. Under **Admin → Outbox → Domain
für Links in neuen E-Mails**, administrators can select one of these HTTPS
addresses or return to **App-Adresse**. Removing a name from the deployed
list makes the app fall back to `APP_BASE_URL` until another approved address
is selected or the name is approved again. Login continues to use `APP_BASE_URL`.

The selection applies when a message is created. Retrying an existing outbox
entry sends the text that was originally saved. Keep previously used domains
reachable for the lifetime of links already sent.

New workflow events still trigger eligible automatic messages for that person.
For an existing backlog, open **Outbox** and explicitly submit the displayed
batch (up to 25 automatic entries). Saving a transport or deploying an upgrade
does not start the batch. Manual messages use the individual send button.
Both paths use the displayed transport and show its acceptance time. For a
reported rejection, check the configuration and retry the individual entry.
#### Reconcile an interrupted submission

1. Open **Outbox**, note the entry ID, transport and attempt time. Confirm the
   request has finished or that its process has stopped. Leave the row reserved
   while an attempt is running or its outcome is uncertain.
2. Check the original transport privately. For SMTP, correlate submission and
   the relay queue record by sender, recipient and attempt time. For Graph,
   consult Exchange message trace and the sending mailbox's Sent Items.
   A timeout or an empty search does not establish rejection.
3. Record the provider evidence in the restricted operations log. Keep message
   bodies, recipient addresses and verification links out of GitHub.
4. An operator with database access can reconcile **one** confirmed outcome
   using a transaction. Match the row's `id`, original `attempted_via` and
   exact stored `attempted_at`, and require `sent_at IS NULL`. Commit only
   when exactly one row matches.
   - Confirmed acceptance: set `sent_at` to the verified transport acceptance
     time and clear `last_error`. Preserve the attempt fields.
   - Confirmed non-acceptance: clear `attempted_at` and `attempted_via`,
     set `last_error = 'provider_rejection_confirmed'` and keep `sent_at`
     empty. This excludes the row from automatic batches. After checking the
     selected transport and recipient, use the individual send button.
   - Unresolved: leave the database row reserved.

Rows from before the reservation migration have no attempt timestamp. Consult
the original transport records before retrying legacy entries with errors.

## Architecture

### Application stack

- FastAPI and Uvicorn
- SQLAlchemy 2 and Alembic
- PostgreSQL via psycopg 3 or SQLite
- Jinja2 server-rendered UI
- Authlib for generic OpenID Connect
- MSAL plus Microsoft Graph REST for app-only mail delivery
- Docker/OCI image based on Python 3.13

### Azure delivery path

```text
GitHub dev branch
  -> GitHub Actions CI
  -> GitHub Actions OIDC (no Azure deployment client secret)
  -> Azure Container Registry
  -> Azure Container Apps revision
  -> Container Apps migration job: alembic upgrade head
  -> PostgreSQL Flexible Server
  -> exact commit SHA, liveness, and readiness verification
```

`DATABASE_URL` is the only database selector. Importing the application does not connect to a database, create tables, seed data, or run migrations. The web container starts Uvicorn only; migrations are an explicit deployment step.

## Choose a deployment

| Scenario               | Authentication | Database                   | Replicas           | Recommended for             |
| ---------------------- | -------------- | -------------------------- | ------------------ | --------------------------- |
| Local development      | `disabled`     | SQLite                     | 1                  | isolated development and CI |
| Simple self-hosted     | generic OIDC   | SQLite local volume        | 1                  | small installations         |
| Production self-hosted | generic OIDC   | PostgreSQL                 | 1 currently        | durable self-hosting        |
| Kubernetes             | generic OIDC   | PostgreSQL                 | 1 currently        | platform-managed deployment |
| Azure Container Apps   | Entra EasyAuth | PostgreSQL Flexible Server | existing DEV model | Azure deployments           |

The one-replica limitation for generic OIDC is caused by the current in-process server-side session store, not PostgreSQL. Horizontal scaling needs a shared session backend first.

## Quick start: local development

Requirements: Python 3.13 and a shell. Docker is optional.

```bash
git clone https://github.com/osmosBe/volunteer-manager.git
cd volunteer-manager
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
alembic upgrade head
uvicorn app.main:app --reload
```

Open <http://localhost:8000>. The example uses `AUTH_MODE=disabled`, which creates the local development identity and grants it all permissions.

> **Never expose `AUTH_MODE=disabled` to an untrusted network.** Outside development/test the application refuses to start unless `ALLOW_INSECURE_AUTH=true` is explicitly set.

Optional fictional demo data:

```bash
python -m scripts.seed_default_event
```

To mark a local installation visibly as a demo without changing its data:

```dotenv
APP_NAME="Volunteer Manager"
DEMO_MODE=true
```

`APP_NAME` controls the neutral product label used in browser titles and the
administration dashboard. The bundled fallback logo is
`app/static/images/logo.png`; administrators can still replace it through the
database-backed Branding page.

Optional privacy and imprint links are also stored in the application database.
Administrators configure them under `/admin/einstellungen/rechtliches`. Each
target must be either an external `https://` URL or an intentional
application-relative path beginning with `/`; leaving a field empty hides that
link in the global footer. No organization URL is built into the application,
and changes are recorded in the audit log without storing the complete target.

Never use the banner as a security boundary. It is presentation-only; authentication, authorization, mail delivery, and data retention continue to follow their normal configuration.

Useful checks:

```bash
curl --fail http://localhost:8000/healthz
curl --fail http://localhost:8000/health/live
curl --fail http://localhost:8000/health/ready
```

The root development Compose file binds port 8000 to IPv4 loopback. The self-hosting files under `deploy/` run with `ENVIRONMENT=production` and default to OIDC. Configure the external origin and identity provider before starting either edition. Both editions pass the optional SMTP and Graph settings from the deployment environment to the application.

## Docker Compose with SQLite

This is the smallest self-hosted installation. It stores `/data/volunteer.db` in the named volume `volunteer-data` and does not need PostgreSQL or Azure.

```bash
cp .env.example .env
# Configure AUTH_MODE=oidc, APP_BASE_URL, SESSION_SECRET, and OIDC_* in .env.

docker compose -f deploy/docker-compose.sqlite.yml build
docker compose -f deploy/docker-compose.sqlite.yml run --rm volunteer-manager alembic upgrade head
docker compose -f deploy/docker-compose.sqlite.yml up -d
docker compose -f deploy/docker-compose.sqlite.yml ps
```

Operational rules:

- Run exactly one application replica.
- Keep the database on a local Docker volume or bind mount.
- Do not use SMB, NFS, Azure Files, or another network filesystem.
- Run migrations explicitly before starting an upgraded image.
- Back up with SQLite's online backup mechanism or while the container is stopped.

The port is configurable with `APP_PORT` and defaults to `8000`.

## Docker Compose with PostgreSQL

The PostgreSQL edition starts the application and PostgreSQL 17 with separate persistent storage. Protect `.env`; it contains deployment secrets and is gitignored.

```dotenv
POSTGRES_DB=volunteer
POSTGRES_USER=volunteer
POSTGRES_PASSWORD=<strong-raw-password>
DATABASE_URL=postgresql+psycopg://volunteer:<url-encoded-password>@postgres:5432/volunteer

AUTH_MODE=oidc
APP_BASE_URL=https://volunteer.example.org
SESSION_SECRET=<long-random-value>
OIDC_ISSUER_URL=https://auth.example.org/application/o/volunteer/
OIDC_CLIENT_ID=<client-id>
OIDC_CLIENT_SECRET=<client-secret>
```

Use the raw password for `POSTGRES_PASSWORD` and its URL-encoded form inside `DATABASE_URL`.

```bash
docker compose -f deploy/docker-compose.postgres.yml build
docker compose -f deploy/docker-compose.postgres.yml up -d postgres
docker compose -f deploy/docker-compose.postgres.yml run --rm volunteer-manager alembic upgrade head
docker compose -f deploy/docker-compose.postgres.yml up -d
docker compose -f deploy/docker-compose.postgres.yml ps
```

The application waits for PostgreSQL health before starting, but it deliberately does not run schema migrations automatically.

## Authentication

Select one provider centrally with `AUTH_MODE`:

| Mode       | Purpose                            | Configuration                            |
| ---------- | ---------------------------------- | ---------------------------------------- |
| `disabled` | isolated local development/CI only | no external identity provider            |
| `easyauth` | Azure Container Apps EasyAuth      | trusted `X-MS-CLIENT-PRINCIPAL` headers  |
| `oidc`     | generic OpenID Connect             | discovery, Authorization Code Flow, PKCE |

Every provider produces the same internal `AuthenticatedUser` with `user_id`, `name`, `email`, `roles`, `groups`, and `claims`. Routes and permission checks do not contain provider-specific role logic.

### Generic OIDC

The implementation uses standards-based discovery at `{OIDC_ISSUER_URL}/.well-known/openid-configuration`, Authorization Code Flow, state and nonce validation, and PKCE. The callback URI is derived from `APP_BASE_URL`:

```text
<APP_BASE_URL>/auth/callback
```

Example:

```dotenv
AUTH_MODE=oidc
APP_BASE_URL=https://volunteer.example.org
SESSION_SECRET=<long-random-secret>
OIDC_ISSUER_URL=https://auth.example.org/application/o/volunteer/
OIDC_CLIENT_ID=<client-id>
OIDC_CLIENT_SECRET=<client-secret>
OIDC_SCOPES="openid profile email"
OIDC_ROLE_CLAIMS="roles,realm_access.roles"
OIDC_GROUP_CLAIMS="groups"
OIDC_USER_ID_CLAIM="sub"
OIDC_NAME_CLAIM="name"
OIDC_EMAIL_CLAIMS="email,preferred_username"
```

Dotted paths such as `realm_access.roles` support Keycloak-style nested claims. The same generic adapter can be configured for Authentik, Keycloak, Zitadel, or direct Entra OIDC when the provider supports standard discovery.

Tokens exist only during callback processing and are never exposed to templates, diagnostics, or logs. The browser receives an opaque signed, `HttpOnly`, `SameSite=Lax` session cookie; HTTPS also enables `Secure`.

### Azure EasyAuth

Set `AUTH_MODE=easyauth`. Generic `OIDC_*` credentials are neither read nor required. Configure Entra authentication on the Container App and expose the appropriate App Roles/groups through EasyAuth. Existing login/logout routes remain `/auth/login` and `/auth/logout`.

### Browser and non-browser form submissions

For writes, the application requires same-origin browser metadata. Current browsers send this automatically. If a browser does not send Fetch Metadata, the application validates the request's Origin or Referer against the external `APP_BASE_URL` (scheme, hostname and port). Reverse proxies must preserve these headers. A missing or unverified origin returns HTTP 403 before form processing.

A non-browser client that submits forms must send an `Origin` header equal to the configured external origin in addition to its normal authentication. Public registration forms and administrative forms use the same check. Read-only navigation, OIDC GET callbacks and health probes continue to work without these headers.

## Permission management

The application database is the single source of truth for authorization. No YAML file is loaded or written at runtime.

Alembic creates the four system permissions and their initial App Role mappings idempotently:

| Permission | Initial role        | Effective access                                                                                  |
| ---------- | ------------------- | ------------------------------------------------------------------------------------------------- |
| `admin`    | `Volunteer.Admin`   | all application and technical administration                                                      |
| `manager`  | `Volunteer.Manager` | event and volunteer operations, mail templates and their delivery modes, outbox preview and individual delivery |
| `checkin`  | `Volunteer.CheckIn` | event check-in, QR scan, check-in/check-out                                                       |
| `police`   | `Volunteer.Police`  | reserved; no current routes                                                                       |

Every new admin route must admit the database-mapped `admin` permission on its own.
Mail diagnostics, test delivery, SMTP settings, transport selection and batch delivery require `admin`.
Managers can retry one eligible outbox entry at a time.

Administrators manage mappings at `/admin/permissions`. A permission may match any of:

- an exact App Role;
- an exact group object ID (UUID); or
- a normalized email address as an emergency/fallback mapping.

App Roles are preferred. Group IDs are authoritative; optional labels are display-only. Authorization fails closed for database errors, missing permissions, and permissions without mappings. The last `admin` mapping cannot be removed. All mapping and metadata changes are audited.

## Transactional mail and Microsoft 365

New installations default to `MAIL_PROVIDER=console`. The console provider never sends a message and logs only safe metadata—never bodies, tokens, secrets, or attachment contents.

```text
business workflow -> MailService -> MailProvider
                                  -> ConsoleMailProvider
                                  -> MicrosoftGraphMailProvider
                                     -> GraphTokenProvider
```

The Graph provider uses app-only authentication and always sends through:

```text
POST /users/{MAIL_FROM_ADDRESS}/sendMail
```

It never uses `/me/sendMail`. The API request supports To/CC/BCC, HTML or text bodies, Reply-To, small file attachments, and Sent Items. The application requests only the Graph `Mail.Send` capability and does not read mailboxes.

### Quick step: configure Exchange Online Application RBAC

`Mail.Send` application access is powerful. An unscoped Entra grant permits sending as mailboxes across the tenant. The preferred modern design is a resource-scoped **Exchange Online Application RBAC** assignment. Microsoft documents that Entra app grants and Exchange RBAC grants are additive; remove an unscoped Entra `Mail.Send` grant when the scoped Exchange assignment is the intended authorization source.

Prerequisites:

- a shared mailbox;
- a dedicated Entra application and Enterprise Application/service principal;
- Exchange Online PowerShell;
- the application/client ID and the **service-principal Object ID** from Enterprise Applications (not the App Registration object ID).

Choose an organization-specific custom-attribute marker and verify it is not used by another mailbox:

```powershell
Connect-ExchangeOnline

$SharedMailbox = "shared-mailbox@example.org"
$ApplicationId = "<ENTRA-APPLICATION-CLIENT-ID>"
$ServicePrincipalObjectId = "<ENTERPRISE-APP-SERVICE-PRINCIPAL-OBJECT-ID>"
$ScopeName = "Volunteer Manager sender"
$ScopeMarker = "VolunteerManagerMailSender"

Set-Mailbox -Identity $SharedMailbox -CustomAttribute15 $ScopeMarker

New-ManagementScope `
  -Name $ScopeName `
  -RecipientRestrictionFilter "CustomAttribute15 -eq '$ScopeMarker'"

New-ServicePrincipal `
  -AppId $ApplicationId `
  -ObjectId $ServicePrincipalObjectId `
  -DisplayName "Volunteer Manager mail"

New-ManagementRoleAssignment `
  -Name "Volunteer Manager scoped Mail.Send" `
  -App $ServicePrincipalObjectId `
  -Role "Application Mail.Send" `
  -CustomResourceScope $ScopeName

Test-ServicePrincipalAuthorization `
  -Identity $ApplicationId `
  -Resource $SharedMailbox | Format-Table

Test-ServicePrincipalAuthorization `
  -Identity $ApplicationId `
  -Resource "known-unauthorized-mailbox@example.org" | Format-Table
```

The intended mailbox must report `InScope=True`; the negative test must report `InScope=False`. `Test-ServicePrincipalAuthorization` evaluates Exchange RBAC only and does not include separate Entra grants. Permission caches can take 30 minutes to two hours, so finish with a real negative Graph test after propagation.

References: [RBAC for Applications in Exchange Online](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac) and [Microsoft Graph `user: sendMail`](https://learn.microsoft.com/en-us/graph/api/user-sendmail?view=graph-rest-1.0).

### Quick step: configure the runtime

Non-secret values:

```dotenv
MAIL_PROVIDER=graph
MAIL_FROM_ADDRESS=shared-mailbox@example.org
MAIL_FROM_NAME="Volunteer Team"
MAIL_REPLY_TO=volunteers@example.org
M365_TENANT_ID=<tenant-id>
M365_CLIENT_ID=<application-client-id>
M365_AUTH_MODE=client_secret
```

Secret:

```text
M365_CLIENT_SECRET=<client-secret>
```

In Azure, store it as the Container App secret `m365-client-secret` and expose it only through `M365_CLIENT_SECRET=secretref:m365-client-secret`. Never commit it or put it in a diagnostic endpoint.

Then:

1. Open `/admin/mail` as an administrator.
2. Confirm provider, sender, auth mode, and configured state.
3. Send a test to an explicitly supplied address.
4. Verify the shared mailbox Sent Items.
5. Verify the unauthorized-mailbox Graph test returns `403` after permission propagation.

Graph `202 Accepted` means Exchange accepted the request; it does not prove final delivery. Client secrets need an owner, expiry alert, and overlap-based rotation. `managed_identity` is reserved behind the token-provider abstraction but intentionally fails closed today.

## Azure Container Apps

### Quick step: provision a new environment

The Deploy to Azure button provisions the compiled `infra/azuredeploy.json`. `infra/main.bicep` and its modules are the source of truth. The template creates or explicitly reuses:

- Azure Container Registry;
- Log Analytics and Container Apps environment;
- bootstrap Container App and manual migration job;
- PostgreSQL Flexible Server and database;
- optional storage for future files/exports (never for SQLite/PostgreSQL database files).

For CLI use, review the change first and provide a strong PostgreSQL password through a secure parameter path:

```bash
az deployment group what-if \
  --resource-group <RESOURCE-GROUP> \
  --template-file infra/main.bicep \
  --parameters infra/parameters/dev.bicepparam

az deployment group create \
  --resource-group <RESOURCE-GROUP> \
  --template-file infra/main.bicep \
  --parameters infra/parameters/dev.bicepparam \
  postgresqlAdministratorPassword='<STRONG-PASSWORD>'
```

See [infra/README.md](infra/README.md) for existing-resource parameters and networking boundaries.

### Quick step: run `bootstrap.ps1`

Provision Azure first. Then authenticate Azure CLI and GitHub CLI and run the idempotent bootstrap:

```powershell
az login
gh auth login

pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\bootstrap.ps1
```

For repeatable administration:

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\bootstrap.ps1 `
  -GitHubOwner "<OWNER>" `
  -GitHubRepository "<REPOSITORY>" `
  -AzureSubscriptionId "<SUBSCRIPTION-ID>" `
  -DevResourceGroup "<DEV-RESOURCE-GROUP>" `
  -AzureTenantId "<TENANT-ID>" `
  -EnvironmentName "development"
```

Bootstrap discovers unambiguous resource names, preserves matching GitHub OIDC and Container App secrets, and configures GitHub Environment variables. If a required resource or value is ambiguous, it stops instead of guessing.

The GitHub Actions federated credential must use:

```text
issuer:   https://token.actions.githubusercontent.com
subject:  repo:<owner>/<repository>:environment:development
audience: api://AzureADTokenExchange
```

Contributor on the selected Resource Group is sufficient for deployment but usually cannot create role assignments. If that operation fails, bootstrap prints the exact Resource Group-scoped command for an authorized administrator and does not escalate itself.

### DEV deployment behavior

A push to `dev` deploys only after all CI jobs pass. The reusable workflow builds the exact tested SHA, deploys it, runs Alembic in the migration job, optionally seeds fictional DEV data, and checks:

- exact commit SHA from `/healthz`;
- `/health/live`;
- PostgreSQL connectivity through `/health/ready`;
- successful migration-job execution.

The `production` GitHub Environment and `main` deployment remain separate; configure manual approval/required reviewers before enabling production delivery.

## Database migrations and backups

Alembic is the schema authority for both databases.

```bash
DATABASE_URL="sqlite:///./volunteer.db" alembic upgrade head
DATABASE_URL="postgresql+psycopg://.../volunteer?sslmode=require" alembic upgrade head
```

Do not run `Base.metadata.create_all()` in production and do not add migrations to application startup.

### SQLite backup

Prefer SQLite's online backup API:

```bash
sqlite3 /data/volunteer.db '.backup /backup/volunteer.db'
```

Alternatively stop the application before copying the file. Never blindly copy a database while it is being written.

### PostgreSQL backup

Use a consistent dump and test restores:

```bash
pg_dump -Fc -h <host> -U <user> volunteer > volunteer.dump
createdb volunteer_restore_test
pg_restore -d volunteer_restore_test volunteer.dump
```

## Diagnostics and troubleshooting

### Safe endpoints

| Endpoint             | Purpose                                    | Access            |
| -------------------- | ------------------------------------------ | ----------------- |
| `/healthz`           | health plus deployed version/SHA           | public            |
| `/health/live`       | process liveness                           | public            |
| `/health/ready`      | database readiness                         | public            |
| `/admin/db`          | Alembic revision and required-table status | admin             |
| `/admin/mail`        | provider status and test mail              | admin             |
| `/admin/permissions` | permission mappings                        | admin             |
| `/debug/config`      | safe configuration flags                   | `DEBUG=true` only |
| `/debug/db`          | safe database status                       | `DEBUG=true` only |
| `/debug/easyauth`    | safe EasyAuth diagnostics                  | `DEBUG=true` only |
| `/debug/oidc`        | safe OIDC diagnostics                      | `DEBUG=true` only |
| `/debug/mail`        | safe mail configuration flags              | admin and `DEBUG=true` |

Debug endpoints return `404` when `DEBUG=false`. They never expose database URLs, client secrets, access/ID/refresh tokens, Graph bearer tokens, raw authorization responses, or a full environment dump.

### Common problems

#### OIDC redirect or state failure

- Confirm `APP_BASE_URL` exactly matches the externally visible HTTPS origin.
- Register `<APP_BASE_URL>/auth/callback` at the provider.
- Confirm reverse-proxy scheme/host handling and that one process handles the session.

#### EasyAuth login works but access is denied

- Confirm `AUTH_MODE=easyauth` and the Container App issuer/audience.
- Inspect safe `/debug/easyauth` output with `DEBUG=true`.
- Check role/group/email mappings at `/admin/permissions`.

#### Database schema is pending

- Inspect `/admin/db`.
- Run `alembic upgrade head` using the same `DATABASE_URL` as the application.
- In Azure, inspect the migration-job execution; the web container will not repair schema automatically.

#### Azure OIDC subject mismatch

- Confirm the workflow uses the `development` GitHub Environment.
- Confirm the federated subject exactly matches `repo:<owner>/<repository>:environment:development`.

#### DEV returns an old revision

- The deployment workflow requires `/healthz` to return the exact tested SHA, not merely HTTP 200.
- Inspect the latest Container App revision and workflow diagnostic logs.

#### Graph returns 403

- Confirm the configured sender exactly matches the mailbox in the Exchange scope.
- Confirm `Application Mail.Send` is assigned to the correct Enterprise Application service principal.
- Re-run `Test-ServicePrincipalAuthorization`; allow for permission-cache propagation.

## Development and CI

Run the complete local gate before opening a pull request:

```bash
black .
black --check .
ruff check .
pytest
```

Validate Compose files when Docker Compose is available:

```bash
docker compose -f deploy/docker-compose.sqlite.yml config
docker compose -f deploy/docker-compose.postgres.yml config
```

GitHub Actions additionally verifies repeatable SQLite migrations, migrations and model semantics against a disposable PostgreSQL 16 service, Bicep compilation, and PowerShell parsing. Tests require no Azure, Microsoft 365, external OIDC provider, production PostgreSQL, or real secrets.

### Repository layout

```text
app/                    FastAPI routes, auth, models, services, templates
app/auth/               disabled, EasyAuth, and generic OIDC adapters
app/mail/               provider-neutral mail models/service/providers
deploy/                 SQLite and PostgreSQL Docker Compose editions
infra/                  Bicep source, modules, parameters, compiled ARM JSON
migrations/             shared Alembic schema history
scripts/bootstrap.ps1   idempotent Azure/GitHub/OIDC bootstrap
scripts/deploy_database.py
                        deployment-time migration and optional DEV seed
tests/                  SQLite tests and PostgreSQL integration tests
.github/workflows/      CI and post-CI DEV deployment
```

Architecture rationale is recorded in [DECISIONS.md](DECISIONS.md). [DEMO.md](DEMO.md) contains a product walkthrough.

## Security notes

- Never expose `AUTH_MODE=disabled` to an untrusted network.
- Protect `.env`, OIDC client secrets, PostgreSQL credentials, and Graph credentials; never bake them into an image.
- Keep `DEBUG=false` in public deployments.
- Use HTTPS for OIDC and all public deployments.
- Restrict Microsoft 365 application mail access at Exchange Online level and prove the negative mailbox test.
- Keep SQLite on local storage and at one replica.
- Treat public registration edit links and QR links as bearer-style secrets. The packaged web entrypoint disables Uvicorn access logs because request targets can contain those tokens. Application and error logs remain available. If you start Uvicorn directly, use `--no-access-log` or redact sensitive paths before storage. Apply the same redaction at your ingress and to any upstream telemetry.
- Review reverse-proxy headers, request-size limits, TLS, backups, restore tests, and update procedures before production use.
- State-changing HTTP methods require a verified same origin. See [Browser and non-browser form submissions](#browser-and-non-browser-form-submissions) for reverse proxy and client requirements.

## License

This project is licensed under the [MIT License](LICENSE).

### Datenschutzdashboard und Löschlauf

Unter **Datenschutz** prüft das Team Löschungen vor der Bestätigung. Einzelne
Anmeldungen lassen sich über die Personendetailseite, archivierte Veranstaltungen
über die Veranstaltungsseite und einzelne Mails über die Outbox auswählen. Die
vollständige Personenlöschung zeigt die zur eingegebenen Adresse gehörenden
Anmeldungen. Bei historischen Dubletten oder geteilten Adressen zuerst die
betroffenen Veranstaltungen und die Identität klären.

Die Administration prüft und speichert Frist, Ausführungsmodus und
Bestätigungsadresse je Regel. Jede Installation startet mit deaktivierten Regeln.
Bei Bestätigung per Mail führt der Link zur Vorschau, die Ausführung erfordert
eine angemeldete berechtigte Person.

Unter **Archivierte Veranstaltungen und Fristbeginn anzeigen** stehen auch
Veranstaltungen, für die der Löschtermin noch aussteht. Bei einem fehlenden
Fristbeginn können Berechtigte den letzten protokollierten Archivstatus prüfen
und dessen Zeitpunkt übernehmen oder die Frist ab jetzt starten. Bis zur Auswahl
bleibt das Event von der zeitgesteuerten Löschung ausgenommen.

Die Löschfrist für erfolgreich versendete Mails beginnt bei der Übergabe an
SMTP oder Graph. Unklare
Übergaben erfordern die Klärung beim Versanddienst.

Die laufende Anwendung prüft die aktivierten Regeln stündlich, erstmals zur
nächsten vollen Stunde. Der Start der Anwendung führt keinen Regellauf aus.
Ein Lauf prüft je Regel bis zu 50 fällige Einträge sowie ihre abhängigen Daten.
Für einen separaten Azure Container Apps Job oder Self-Hosting-Zeitplan den
Webprozess mit `RETENTION_SCHEDULER_ENABLED=false` betreiben und im Job mit der
Anwendungskonfiguration `python -m app.services.retention_schedule` ausführen.
Fehler über Jobstatus und Anwendungslogs überwachen. Beim Wiederherstellen
einer Sicherung den Regellauf und Versand pausieren, bis die zuständige Stelle
zwischenzeitliche Löschungen geprüft hat.
### Freiwillige für weitere Einsätze kontaktieren

Unter **Mail → Weitere Einsätze ankündigen** wählen Volunteer-Manager:innen bestätigte Kontakte mit aktiver Einwilligung aus. Die Vorschau zeigt die Adressen und die Nachricht vor der Freigabe. Unter **System → Wiederkontakt & Versandlimit** setzt die Administration zuvor Nachrichtenanzahl und Zeitfenster für Aussendungen. Das Limit gilt installationsweit für SMTP und Graph, auch bei manuellem Einzelversand aus der Outbox. Bei erreichtem Limit bleiben weitere Nachrichten eingereiht.

Im Löschmenü können Organisationen die Dauer ab der letzten aktiven Zustimmung, den Vorlauf der **Erinnerungsmail zur Kontaktverlängerung** sowie die Löschung automatisch oder nach Freigabe konfigurieren. Die Vorschau zeigt beide Termine. Der regelmäßige Betriebslauf für Löschregeln verarbeitet Erinnerungsmails sowie ausdrücklich eingereihte Aussendungen. Neue Installationen und Migrationen übernehmen keine historischen Kontakte. Die Kontaktregel ist anfangs deaktiviert.

Ein Widerruf über den persönlichen Link wirkt organisationsweit für künftige Aussendungen. Nach aktiver Verlängerung bleiben E-Mail-Adresse, freiwillige Anrede bzw. Pronomen und der Einwilligungsnachweis unabhängig von Eventdaten erhalten. Eine Linkvorschau erteilt keine Zustimmung.
