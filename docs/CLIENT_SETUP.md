# Client setup invites and drafts

Chunk 2 adds the first browser entry at `/client-setup` on the FastAPI origin. Manzil creates one invitation for one coordinator and one onboarding draft. Cognito sends a sign-in code to the coordinator’s email. Once the email is verified, the invite attaches the Cognito account to its draft. The coordinator can sign in again from `/client-setup` and see the same saved step.

The setup records live in `onboarding_draft`, `onboarding_invitation`, `onboarding_membership`, and `onboarding_session`. Draft IDs are independent of live agency IDs. Invite acceptance writes only onboarding records and leaves WhatsApp routing inactive for the draft. Postgres row policies limit access to the current coordinator's draft. FastAPI derives that coordinator from a session created after Cognito authorizes the user. The browser holds a short-lived, HTTP-only session cookie. The API exchanges the OAuth code using S256 PKCE and asks Cognito’s `userInfo` endpoint for the verified email and stable subject. The application stores the hash of the session token and discards the Cognito tokens. [Cognito authorization code with PKCE](https://docs.aws.amazon.com/cognito/latest/developerguide/using-pkce-in-authorization-code.html) · [Cognito userInfo](https://docs.aws.amazon.com/cognito/latest/developerguide/userinfo-endpoint.html)

## Configure staging

1. Use a separate staging database and deploy [`deploy/onboarding-cognito.yml`](../deploy/onboarding-cognito.yml) in the approved AWS account. Set the staging browser origin, Cognito domain prefix, `SesIdentityArn`, and `SesFromAddress`. Use a verified SES identity in a supported region and an address it covers. SES sandbox delivery is limited to verified recipients. The pool uses Essentials, managed login version 2, email OTP, and administrator-created users. [Cognito passwordless authentication](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-authentication-flow-methods.html) · [Cognito SES configuration](https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-email.html)
2. Apply migrations through `022_onboarding_questionnaire.sql` with the existing migration-owner procedure. Run FastAPI as `manzil_app`. The staging stack requires migrations `018` through `021` from the same backend release line before `022`.
3. Set `ONBOARDING_ORIGIN` to the public HTTPS FastAPI origin. Set `ONBOARDING_COGNITO_ORIGIN`, `ONBOARDING_COGNITO_POOL_ID`, and `ONBOARDING_COGNITO_CLIENT_ID` from the stack outputs. Put the app client secret into `ONBOARDING_COGNITO_CLIENT_SECRET` in the web service's protected configuration. Generate an independent random secret for `ONBOARDING_COOKIE_SECRET` using at least 32 bytes of randomness. Enable `ONBOARDING_ENABLED=true` on the web service after migrations and settings are in place. Preserve redaction of query strings on `/client-setup/callback` if enabling access logs at a proxy.
4. In the Cognito staging pool, create each test profile by email without a password. Leave the email unverified. Cognito marks it verified after a successful email OTP. Create an invitation for the same address and give the link to that coordinator through the agreed private channel.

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

## Local results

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
