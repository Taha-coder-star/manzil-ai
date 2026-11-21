# Manzil client setup pilot

## Release order

1. Use the approved staging API, its separate Postgres database and S3 buckets, and an assigned Vercel preview origin. Follow [Client setup configuration](CLIENT_SETUP.md). Apply migrations through 027 before updating the API and worker. Enable onboarding review and assisted activation in staging. Preserve the existing client and sender mappings and keep production on environment-based routing through the pilot.
2. Set `VITE_CLIENT_SIGN_IN_ENABLED=true` on the staging build and verify the homepage link and WhatsApp demo at desktop and phone widths. Keep the production link hidden until staging passes and a pilot coordinator is confirmed.
3. Give the two fictional agencies separate coordinator accounts, drafts, inventory, Meta senders and test participants. Use email addresses and numbers the staging team controls. For each agency, accept the invite through Cognito, resume on another device, save the five sections, upload a CSV or XLSX plus a photo, submit, review, and run assisted activation. Return a section on one draft and confirm only that section can be edited before resubmission.
4. Verify each coordinator is denied the other draft and files. Verify invalid upload and retry, an import retry, an unmatched or private photo, and a launch blocked before recorded checks. After both fictional agencies are live, pause one. Send the same checks to both routes and confirm the paused agency stops accepting new work while the other continues. Review the queue and both client statuses.
5. Record the staging results and owner sign-off. Confirm one real pilot coordinator, their exact email and agency, and who will handle their issues. The approved operator issues the invite through the agreed private channel, then enables **Client sign in** on the production homepage. Record the real pilot completion and the evidence of a per-agency pause. The first client's current workflow stays in use.

## Pilot support

Assign a named person to each role in the private pilot log before issuing the real invitation. Record every point where the coordinator asks for help, who takes it, the next action, and when it is resolved.

| Where the coordinator is stuck | Owner role | Next action |
| --- | --- | --- |
| Invite, email code, or resuming a draft | Onboarding coordinator | Check the invite status and email match. Reissue an expired unused invitation against the same draft. |
| Upload, verification, or file correction | Portal engineer | Check the failed attempt and staged filename. Verify storage access. Retry the same file or ask for a corrected file if format validation failed. |
| Missing answer, reviewer feedback, or resubmission | Assigned Manzil reviewer | Record a note in the queue and return only the section that needs correction. Confirm the updated submission and history. |
| Import, WhatsApp verification, or launch | WhatsApp operator | Check the approved set, verified sender mapping, test window, and check receipts. Decide with the reviewer whether to retry or pause the agency. |

Use this row format in the restricted pilot log. Keep invitation links, codes, passwords and unredacted client files out of the log.

| Time and time zone | Agency/draft ID | Step and observed problem | Assigned person | Next action and due time | Resolution and evidence |
| --- | --- | --- | --- | --- | --- |
| | | | | | |

## Pause drill and recovery

Open the launched agency in the Manzil review queue. Expand **Pause this agency**, enter the reason, confirm the agency and submit. The pause makes the specific agency inactive, closes any test window, and cancels its pending outbound sends. It prevents new intake, job claims and dispatch for that agency. Work already running may finish, and a provider send already admitted may still reach its recipient. Check the agency's in-flight work in the operator logs when recording a pause. The queue and coordinator show **Paused**. Record the reviewer and time from activation history, then verify a second agency still routes and sends normally.

For a failed release before the pilot, keep the homepage link flag off. A pause stays in force while assisted activation is disabled. Retain the agency data, the route entry, and the audit history while the team investigates.

## Evidence for this chunk

| Gate | Result |
| --- | --- |
| Two fictional agencies complete the API journey and one is paused | Passed in the local rehearsal with disposable Postgres, simulated Cognito and S3, and simulated worker outcomes. The rehearsal used the real signed webhook handler, job claim gate and outbound gate. |
| Homepage sign-in, demo destination, and pause controls | Passed in the local Chrome preview on desktop and mobile with simulated API responses. |
| AWS, Cognito email, Vercel preview, real WhatsApp checks | Pending access to the approved staging deployments and their provider configurations. |
| Real pilot invitation and completion | Pending staging sign-off and confirmation of the real agency and coordinator. |

All 73 focused backend checks passed, including onboarding, inventory, migrations, ingest, queue, and media dispatch. Ruff passed. The Vite build passed with the homepage link both enabled and disabled.

To rerun the isolated API rehearsal, point `TEST_DATABASE_URL` at a disposable local PostgreSQL database and run `python -m pytest -q tests/test_onboarding.py::test_two_agency_pilot_rehearsal` from the backend root. The rehearsal uses fictional contacts and local provider adapters.
