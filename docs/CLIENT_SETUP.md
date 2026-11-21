# Client setup invites and drafts

Chunk 2 adds the first browser entry at `/client-setup` on the FastAPI origin. Manzil creates one invitation for one coordinator and one onboarding draft. Cognito sends a sign-in code to the coordinator’s email. Once the email is verified, the invite attaches the Cognito account to its draft. The coordinator can sign in again from `/client-setup` and see the same saved step.

The setup records live in `onboarding_draft`, `onboarding_invitation`, `onboarding_membership`, and `onboarding_session`. Draft IDs are independent of live agency IDs. Invite acceptance writes only onboarding records and leaves WhatsApp routing inactive for the draft. Postgres row policies limit access to the current coordinator's draft. FastAPI derives that coordinator from a session created after Cognito authorizes the user. The browser holds a short-lived, HTTP-only session cookie. The API exchanges the OAuth code using S256 PKCE and asks Cognito’s `userInfo` endpoint for the verified email and stable subject. The application stores the hash of the session token and discards the Cognito tokens. [Cognito authorization code with PKCE](https://docs.aws.amazon.com/cognito/latest/developerguide/using-pkce-in-authorization-code.html) · [Cognito userInfo](https://docs.aws.amazon.com/cognito/latest/developerguide/userinfo-endpoint.html)

## Configure staging

1. Obtain SES production access in the sending region before testing Cognito email codes. Verify either a sending address with an inbox you control or a domain by publishing the SES DNS records. A verified domain can send from an address on that domain without provisioning a mailbox. Use a monitored address as the contact for the SES production-access request and select transactional email. [SES sending setup](https://docs.aws.amazon.com/ses/latest/dg/getting-started-sending.html) · [Cognito SES configuration](https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-email.html)
2. Use a separate staging database and deploy [`deploy/onboarding-cognito.yml`](../deploy/onboarding-cognito.yml) in the approved AWS account. Set `PortalOrigin` to the staging HTTPS address clients open in their browser. Set the Cognito domain prefix, `SesIdentityArn`, and `SesFromAddress` from the verified sender setup. The pool uses Essentials, managed login version 2, email OTP, and administrator-created users. [Cognito passwordless authentication](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-authentication-flow-methods.html)
3. Apply migrations with the existing migration-owner procedure before starting the matching FastAPI build. Run FastAPI as `manzil_app`. The latest release line requires migrations through `027_verified_whatsapp_routing.sql`. Follow the [post-pilot routing cutover](WHATSAPP_ROUTING.md) before enabling database routing.
4. Set `ONBOARDING_ORIGIN` to the same public HTTPS origin used for `PortalOrigin`. For a Vercel preview, set `ONBOARDING_API_ORIGIN` in Vercel to the HTTPS FastAPI upstream. Set `ONBOARDING_COGNITO_ORIGIN`, `ONBOARDING_COGNITO_POOL_ID`, and `ONBOARDING_COGNITO_CLIENT_ID` from the stack outputs. Put the app client secret into `ONBOARDING_COGNITO_CLIENT_SECRET` in the web service's protected configuration. Generate an independent random secret for `ONBOARDING_COOKIE_SECRET` using at least 32 bytes of randomness. Enable `ONBOARDING_ENABLED=true` on the web service after migrations and settings are in place. Preserve redaction of query strings on `/client-setup/callback` if enabling access logs at a proxy.
5. In the Cognito staging pool, create each test profile by email without a password. Leave the email unverified. Cognito marks it verified after a successful email OTP. Create an invitation for the same address and give the link to that coordinator through the agreed private channel.

## Issue or replace an invitation

In an authorized operator session, load `ONBOARDING_OPERATOR_DATABASE_URL` using the same private migration-owner credentials and set `ONBOARDING_ORIGIN`. Use a private destination outside the repository for the link file. The CLI creates the file exclusively and prints the draft ID only.

```bash
python -m app.onboarding_invite --agency 'Pearl Realty' --email 'coordinator@example.test' --private-link-file /path/to/private/pearl-invite.txt
```

The link expires after 72 hours by default and is consumed once. For an expired, lost or revoked link whose draft is still pending, reissue against the same draft to invalidate the old link. If a draft already has a coordinator, direct them to sign in again.

```bash
python -m app.onboarding_invite --reissue DRAFT_UUID --private-link-file /path/to/private/replacement-invite.txt
```

## Draft API

| Method and path | Behavior |
| --- | --- |
| `GET /client-setup/api/draft` | Returns the signed-in coordinator’s draft, saved step and revision. |
| `GET /client-setup/api/drafts/{id}` | Returns the matching owned draft. Unknown IDs and IDs belonging to other agencies return `404`. |
| `PATCH /client-setup/api/drafts/{id}/progress` | Persists `current_step` from 1 through 5 using `expected_revision`. A stale revision returns `409`; reload before retrying. Browser writes require the portal origin and its session cookie. |
| `GET /client-setup/api/questionnaire` | Returns the current coordinator’s draft, validated completion state, verified invite email, and question definitions. |
| `PUT /client-setup/api/drafts/{id}/questionnaire/{step}` | Replaces the answers to one section using `{answers, expected_revision, advance}`. `advance: true` validates applicable required fields before advancing. Stale edits return `409`, and field validation returns `422`. |

`/client-setup` remains the default destination while the API is released. After the website’s `/onboarding` route and `/client-setup` proxy are deployed and checked, set `ONBOARDING_QUESTIONNAIRE_ENABLED=true` in that environment. For Vercel, set `ONBOARDING_ORIGIN` and Cognito’s `PortalOrigin` to the same public website origin. Register exactly that origin plus `/client-setup/callback`. Vercel forwards `/client-setup` to FastAPI, including auth and draft API requests. This lets the browser use the same secure cookies throughout the flow.

## Private uploads

Apply `023_onboarding_uploads.sql` before releasing the API. Deploy [the upload bucket template](../deploy/onboarding-uploads.yml) in the `S3_REGION` configured for the web service. Set `PortalOrigin` to the exact public HTTPS portal origin and set `ONBOARDING_UPLOAD_BUCKET` to the template's `OnboardingUploadBucket` output. The bucket is private, encrypted and versioned. Its browser CORS rule allows uploads from that origin.

Grant the portal's AWS credentials `s3:PutObject` and `s3:GetObject` for the configured bucket's `staged/*` objects, and `s3:ListBucket` on the bucket so verification can distinguish a missing upload from a permissions error. Scope those permissions to the portal runtime at deployment and verify the WhatsApp worker has no access to the staging bucket. The application requires a separate bucket from the live `S3_BUCKET` and keeps upload metadata exclusively in `onboarding_upload`. A later reviewer or importer must read the pinned object version with `s3:GetObjectVersion`.

The existing Compose services use the same environment file. Keep staging permissions off shared credentials. If the web runtime shares its default credentials with the worker, provide a separate named AWS profile to the web container only and set `ONBOARDING_UPLOAD_AWS_PROFILE` in its service environment. The upload client uses that profile while live media uses its existing credentials.

The portal accepts inventory as XLSX or CSV up to 10 MB, property photos as JPG, PNG or WebP up to 10 MB, logos in those image formats up to 5 MB, and PDF brochures up to 15 MB. Each photo needs the matching inventory reference. The portal checks file integrity and format before staging. Matching photo references against actual rows and validating inventory for import happen during activation.

A grant lasts five minutes and binds one object key, type, size, and SHA-256 digest. If a transfer fails, retry from the inventory section or reselect the same file after reopening the draft. If the transfer succeeded but verification failed temporarily, use **Check upload**. Files with format errors can be replaced with a new upload. To pause new uploads, unset `ONBOARDING_UPLOAD_BUCKET` and restart the web service. Keep the database records and bucket versions available for recovery. Any cleanup must preserve the exact object versions recorded for staged files.

## Submission and review

After deploying the API and website, create the Manzil reviewers' email accounts in the same Cognito user pool using the managed sign-in setup above. Set `ONBOARDING_REVIEW_ENABLED=true` and `ONBOARDING_REVIEWER_EMAILS` to their comma-separated verified email addresses. Give the team the direct `/onboarding-review` link. Reviewer sign-in uses its own portal session. Removing an address from the configuration and restarting the web service revokes that reviewer's access, including any existing session.

The coordinator submits from the final review screen once all five sections are valid. Each submission saves a timestamped snapshot of the answers and the verified S3 file versions at that point. Repeating a request with the same draft revision returns the current receipt without creating a duplicate. The team queue lists submitted agencies with their coordinator, reviewer, status and next action.

A reviewer can assign the submission to themselves, leave a note for the coordinator, return one named section with a note, or approve the review. The coordinator can edit only a returned section and then resubmit. The prior submission and decisions remain in the history. Review approval makes assisted activation available.

If a decision conflicts with another update, reload the submission for the current status. To pause the queue, set `ONBOARDING_REVIEW_ENABLED=false` and restart. Previously submitted drafts keep their status, history, and edit restrictions. Resume with the same database and reviewer allowlist. Do not roll back to a version without review edit restrictions after publishing the queue. A migration owner can remove expired rows from `onboarding_reviewer_session`; retain `onboarding_review_event` for the audit history.

## Assisted activation

Set `ONBOARDING_ACTIVATION_ENABLED=true` on the web service and worker after staging configuration is ready. Load the supported Karachi location gazetteer. Grant the portal's separate staging credentials `s3:GetObjectVersion` on `staged/*`. The portal uses the version and SHA-256 captured in the submitted snapshot. The normal web media credentials must be able to put private derivatives under `tenant/{agency_id}/activation/*` in the active media bucket. Keep that prefix private. Reviewer download links expire after two minutes. [S3 version permissions](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html)

1. From an approved review, choose one submitted inventory file and preview it. Use the pilot inventory template with one row per property, the first visible worksheet in Excel, and at most 500 records. Use explicit sale or monthly rent, whole PKR prices, supported units, and a known area or location code. Convert Excel formulas to values. The preview flags invalid rows and duplicate references, matches photos by reference, and shows sharing restrictions. If the source needs correction, reopen the inventory section before preparing the agency. [Excel worksheet and cell format](https://learn.microsoft.com/en-us/office/open-xml/spreadsheet/working-with-sheets)
2. Select the valid rows Manzil approves and explicitly select eligible photos for customer sharing. Rows marked with sharing restrictions are held back from customer search. Photos with unresolved references, sharing restrictions, or unconfirmed permission stay in private staging. Approved photos become EXIF-stripped WhatsApp derivatives in the private tenant media prefix. Branding files and brochures remain in staging.
3. Prepare the inactive agency with its Meta phone number ID, the agency's authorized launch broker, a separate Manzil customer test number, and the applicable marla basis. This pilot provisions one broker. Run the import. The transaction writes the approved listings, media references, and import receipt once. The original property reference and free-text inventory details stay in internal listing notes.
4. Complete the WhatsApp call to verify the registered business number and enter any provider code directly in Meta. In environment mode, first append the displayed `phone_number_id=agency_uuid` entry to `WEBHOOK_SENDER_AGENCIES`, preserving every existing mapping, and restart the services. In database mode, the recorded call registers the verified sender. Recording the call opens a one-hour window for the two designated accounts in either mode.
5. From the customer test account, check a reply about approved inventory and request a viewing. At the launch broker account, check the brief and accept the handoff. Manzil records both outcomes. The API checks for successful message jobs and outbound sends to those numbers within the test window. With the agency's recorded sign-off, choose **Mark agency live**. The API rechecks the sender mapping and gates, closes the test window, and enables the agency in one transaction.

After a failed import, check the storage error and retry the same approved set. The database rolls back a failed import and a retry reuses the same private media keys. If the call or exchange fails, verify the mapping and repeat the call and checks in a fresh window. Disabling `ONBOARDING_ACTIVATION_ENABLED` closes access to new assisted activations and inactive-agency tests. For a launched agency, an authorized reviewer can use **Pause this agency** in the queue. Use the [pilot runbook](CLIENT_SETUP_PILOT.md) to rehearse the pause, record support responsibilities and schedule the live pilot.

## Local results

### Chunk 6

- Ten focused checks passed using disposable Postgres and simulated storage and worker outcomes. They covered Excel parsing, invalid and duplicate rows, unmatched and restricted photos, import failure and retry, inactive sender isolation, signed webhook test traffic, and launch gates.
- Ruff and the Vite production build passed. Desktop and mobile Chrome checks covered the inventory preview, failed import and retry, and the sign-off flow using simulated API responses. Live Meta routing, real customer and broker checks, S3 permissions, and full release verification are deferred.

### Chunk 5

- Seven focused checks passed against disposable Postgres. They covered role and tenant isolation, duplicate submissions, review decisions, a returned section, resubmission with separate snapshots and pinned files, approval, and prior questionnaire and upload behavior. Ruff and the Vite production build passed.
- Chrome passed the mobile retry and resubmission flow, the desktop review flow, and the mobile queue layout against simulated API responses.
- Stage Cognito team sign-in and the deployed Vercel queue during the full release verification.

### Chunk 4

- Five focused checks passed against disposable Postgres with simulated S3. They covered migration and row security, the upgrade from an existing draft, tenant isolation, retry, stale attempts, invalid file rejection, photo references, and staging without creating live inventory or media.
- Ruff and the Vite production build passed. A Chrome smoke check at desktop and mobile widths covered failed transfer, retry, and the staged file in the final review with simulated storage. Full testing and staging verification with AWS are deferred to the release review.

### Chunk 3

- Ruff and 121 focused tests passed, covering the questionnaire API, migrations, row security, and the existing webhook handlers. A draft created before migration 022 kept its progress and gained an empty questionnaire.
- The Vite production build and Chrome smoke test passed against FastAPI and disposable Postgres with simulated Cognito. Saved answers resumed on a phone. A simulated failed save and a conflicting revision both preserved the entered answers.
- The Cognito SES template parsed locally. Live code delivery and a deployed Vercel preview still need review.

### Chunk 2

- All 104 focused pytest checks passed against disposable Postgres, covering onboarding, migration integrity, and row security. The onboarding tests cover two coordinators, draft ownership, saved progress, stale saves, expired and consumed invites, a mismatched email, and concurrent acceptance. Inviting and signing in left the live agency and WhatsApp tables empty in the test database.
- Chrome passed invite acceptance and sign-out on desktop, followed by sign-in and resume of the same saved draft in a fresh mobile browser session. The browser test simulated Cognito and used a separate database for its fixtures.
- The repository-wide run finished with 4,091 passes, 42 skips, and three assertions that expected the previous schema. The 104-check rerun passed after updating all three assertions for migration 021. The 26 existing webhook tests also passed independently. Ruff passed.
- The Cognito template passed local YAML and settings checks. Live email delivery, the Cognito callback on the staging origin, and the staging deployment still need review.

## Verification and recovery

- In staging, use separate browser sessions for two fictional agencies. Accept a valid invite with its email OTP, sign out, then sign in on a fresh device or browser profile and check the draft ID and saved step. Try a valid invite with the other verified account, an expired link, and an already consumed link. Verify each is rejected.
- Sign in as the second coordinator and try reading and updating the first draft by ID. Verify both return `404`. Check the existing marketing demo and existing webhook health. From the staging database, verify invite issue and acceptance wrote only onboarding records and left existing sender routing as it was.
- If the setup fails to start, inspect configuration, database access, and the Cognito callback registration. For a link that expired before acceptance, reissue for the same draft. For a failed Cognito code exchange, let the coordinator restart sign-in from the invite. For a stale edit, reload the current revision before retrying.
- Set `ONBOARDING_QUESTIONNAIRE_ENABLED=false` to return sign-in to the setup summary. The additive migration keeps all saved answers available for recovery after a frontend rollback.
- Set `ONBOARDING_ENABLED=false` and restart the web service to close the portal while preserving invitations and progress. Keep the additive migration in place if reverting the application image. To invalidate all active portal sessions, have the migration owner delete the rows from `onboarding_session` while the portal is disabled. The migration owner can periodically remove expired rows with `DELETE FROM onboarding_session WHERE expires_at <= now()`.
