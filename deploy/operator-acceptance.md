# Operator acceptance and privacy procedures

Use this worksheet for the installation being released. Keep the completed record in the operator's restricted workspace. Record the environment, tested revision, date, responsible role, result and a reference to redacted evidence. Use fictitious records and local mail transports for rehearsals.

## Installation record

| What the operator records | Details |
| --- | --- |
| Privacy contact | Organization, responsible role, request mailbox, deputy or escalation path and secure delivery channel for data copies. |
| Event data | Record why the team needs each category and who receives it. Registration, assignments, check-ins and equipment support event operations. For guardian details, signed documents, emergency contacts, support needs and free text, specify purpose, basis, authorized roles and retention. |
| Future contact | Identify the optional consent text/version, expiry and reminder lead time. A renewed contact retains the address, optional salutation/pronouns and consent evidence. Event history has its own deletion date. |
| Copies and providers | Inventory the database, document storage, mail transport and mailboxes, logs, backups, downloaded CSVs and printed lists. For each, record location, recipients, access, retention trigger/duration and the role that deletes or destroys the copy. Include copies of guardian documents returned by email. |
| Cleanup | Record approved rules, whether each runs automatically or by confirmation, confirmation mailbox and audit retention. Record operator decisions on unresolved deliveries, outstanding tasks and exceptions. |

## Access request and deletion rehearsal

1. Prepare two event registrations for one fictitious person and a registration for a second person. Include a signed sample guardian document on one registration, a note and a local outbox message. Track any downloaded copy separately.
2. Verify the requester's identity using the organization's procedure. Review matches across events and any independent future-contact record. Resolve changed or shared addresses and old duplicates before issuing a copy. An address match alone does not establish who owns each registration.
3. Review the export, including notes, messages and attachments. Protect third-party information and exclude usable access links and credentials. Check other recorded locations for relevant data and supply the organization's processing information. Hand the reviewed copy to the verified requester through the agreed channel and remove temporary working copies.
4. Preview deletion of the selected registration. After an authorized confirmation, check that its record and signed document are gone, and the other event and person remain intact. Check the effect separately on the outbox and an independent future-contact record. A full person deletion must include that contact. Confirm that the deletion audit contains the rule, time, role or automation and counts by category.
5. Account for copies already downloaded, printed, received by email or held in backups. Assign the copy holder and record the disposition. Deleting a database entry cannot retract a delivered message or a printout.

## Ingress, logging and restore

- For Azure EasyAuth, inspect the active Container App's effective authentication and ingress configuration. Confirm the expected tenant and audience, HTTPS and all routes by which the backend is reachable. Check that the trusted authentication layer handles administrative traffic and that clients cannot reach the application port through another path. On self-hosted OIDC, verify the trusted proxy, HTTPS callback origin and the documented process/replica limit. See [Authentication](../README.md#authentication).
- Record effective request-size and rate limits at the ingress and the retention and redaction settings of each proxy and log sink. Review synthetic traffic in private operator tooling. Keep cookies, identity payloads, complete request paths containing tokens and personal data out of tickets.
- Restore a representative backup into an isolated destination with mail delivery and public access disabled. Verify the schema, document storage, readiness and representative records. Before reopening service, the responsible operator must reconcile deletions since the backup, including consent withdrawals. An audit that stores counts alone cannot identify individual records for replay. Document how the organization reconciles them and who approves reopening. Record the recovery point, elapsed time and result. See [Database migrations and backups](../README.md#database-migrations-and-backups).

Keep unresolved items with their responsible role. Link the redacted results to the relevant issue and obtain the operator's release decision for the tested revision.
