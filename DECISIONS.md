# Architecture decisions

## Authentication is provider-neutral

The application supports Azure Container Apps EasyAuth and standards-based
OpenID Connect behind one authentication-provider boundary. Every provider
produces the same `AuthenticatedUser`; routes and database-backed permission
checks do not contain provider-specific role logic. EasyAuth remains the Azure
deployment boundary, while generic OIDC enables self-hosted installations.
`AUTH_MODE=disabled` exists only for isolated local development and CI and must
not be exposed to an untrusted network.

Generic OIDC sessions are server-side but currently process-local. OIDC
deployments therefore run one application replica until a shared session store
is introduced.

## Form submissions require the same origin

The application checks the origin of state-changing HTTP requests before routing.
It accepts same-origin browser Fetch Metadata or, when that header is absent,
a matching Origin or Referer against the external APP_BASE_URL. Browser form
protection is applied in the application for both EasyAuth and generic OIDC.
Callback navigation and existing token-bearing email links use GET.

## PostgreSQL is the shared Azure database

Azure deployments use PostgreSQL Flexible Server through `DATABASE_URL` and
psycopg 3. SQLite remains a lightweight option for local development and small
single-replica self-hosted installations. SQLite must use local storage; Azure
Files and other network filesystems are not supported database transports.
Existing file shares are retained for possible future exports/uploads and are
not deleted automatically.

Alembic is the production schema authority. The web image starts deterministically
without migrating or seeding. A manual Container Apps Job runs the same image and
must finish `alembic upgrade head` before deployment health verification.

Password authentication with TLS is the first PostgreSQL milestone. Web and job
resources already have managed identities so Entra database authentication can
replace the password later without redesigning the application boundary.

## Provisional assignments and shift capacity

A pending assignment records interest and leaves the place available to other
volunteers. Only confirmed, checked-in and attended assignments count towards
capacity in public registration, administrative allocation and waitlist promotion.
Confirming a pending assignment checks the remaining capacity at that point.

## Public editing uses random bearer-style tokens

Public registrations receive a cryptographically random edit token. Only its
SHA-256 hash is stored. The token can be revoked and possession is required to
read or change the registration. Looking up an e-mail address never exposes a
different person's data.

One normalized e-mail address can register once per event and can select
several shifts. The address can register again for another event. Public and
administrative creation and changes of address serialize claims on the event.
Existing duplicate records keep their individual links and assignments.

The public receipt contains no personal link. A second valid submission with
the same address has the same receipt and queues no new message. For an
existing public registration, a separate request sends an activation link to
the stored address. It expires after 30 minutes. During this interval another
request cannot replace it. Opening the link does not change anything until the
recipient confirms. Confirmation replaces the previous edit token. A changed
address, revoked access, or anonymization invalidates a pending recovery link.
If historical records share an address, the event team must resolve the
ambiguity before link recovery can identify a single registration.

## Messages use a persistent outbox

Application workflows queue messages according to the template's current delivery
mode. SQLite and PostgreSQL persist the selected outbox transport. SMTP is the
upgrade default and keeps its database configuration and environment password.
Administrators can switch to configured Microsoft Graph. Selection only changes
subsequent submissions. Graph outbox delivery delegates to MailService with a
single submission attempt. Console remains available for local diagnostic mail.

The outbox reserves each eligible message before submission and marks it sent
only after transport acceptance. Ambiguous submissions stay reserved for
reconciliation with the transport's records. An administrator can explicitly
process a displayed batch of up to 25 pending automatic messages. Deployment
and application startup only prepare the schema and the transport selection.

For Microsoft 365, Exchange Online Application RBAC is the authorization source
of truth. A scoped `Application Mail.Send` role replaces—not supplements—an
unscoped Entra `Mail.Send` grant, because permissions from both authorities are
additive. Client secrets are supported initially; managed identity is the future
credential model behind the existing token-provider boundary.

## Historical assignments are retained

Assignments are status-driven instead of hard-deleted. Anonymization removes
personal data and edit access irreversibly while preserving staffing history.
Relevant administrative changes are recorded in the audit log.

## Branding assets are portable database state

The bundled logo remains the immutable fallback inside the application image.
An administrator can configure a render-only HTTP(S) URL or upload a small,
validated logo. Uploaded bytes live in the application database rather than the
container filesystem so the same feature survives revisions and works with
SQLite, PostgreSQL, Docker Compose, Azure Container Apps and Kubernetes without
a second storage dependency. The 2 MB limit keeps this singleton BLOB
operationally modest.

The server does not proxy or cache remote URLs because that would introduce an
SSRF-capable fetcher. Browsers load and cache the remote asset and fall back to
the bundled logo on failure. Raster uploads are re-encoded; SVG is accepted only
after strict active-content and external-resource validation.

## Open points for the next phase

- Replace PostgreSQL password authentication with managed identity/Entra auth
  after operational validation.
- Replace the process-local OIDC session store before horizontal scaling.
- Add finer-grained Entra groups and automated data retention.
