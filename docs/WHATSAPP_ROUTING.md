# Verified WhatsApp sender routing

## Post-pilot cutover

Start this cutover after the pilot sign-off. Use the current application environment and its runtime database connection. Retain the existing `WEBHOOK_SENDER_AGENCIES` mapping for rollback until the release owner has verified the cutover.

1. Apply migration `027_verified_whatsapp_routing.sql` before deploying the matching web service and worker. Keep `WHATSAPP_SENDER_SOURCE=environment` during this deployment.
2. Validate each existing mapping against its agency record. Then import and independently verify the full mapping.

   ```text
   python -m app.migrate_whatsapp_routes
   python -m app.migrate_whatsapp_routes --apply
   python -m app.migrate_whatsapp_routes --verify
   ```

   The import is atomic and safe to retry. A mismatched sender rejects the batch. The tool preserves agency activation and pause states. It only prints the number of validated routes.
3. Set `WHATSAPP_SENDER_SOURCE=database` on the web service and worker and restart both. The signed webhook reads the verified directory. The worker discovers additional verified agencies on its polling cycle. Recheck one signed inbound message and an outbound response on each existing route. Check that unknown senders and inactive agencies still behave as expected. Keep new agency launches on hold until this cutover check passes.
4. Continue assisted onboarding from the review queue. Recording the WhatsApp verification call registers the approved agency's sender and opens its two-account test window. The normal customer route still requires approved inventory, both successful checks, and launch sign-off. An inactive agency retains only the test access associated with its open window.

For rollback during the cutover, restore `WHATSAPP_SENDER_SOURCE=environment` on both services and restart with the preserved mapping. If any database-only sender has launched since cutover, reconcile the environment map against its verified agency record before switching. Retain the migration, directory, and audit records. Use the existing per-agency pause control for an isolated agency problem.

## Meta Embedded Signup access gate

Manzil confirmed Embedded Signup is unavailable for the current business. This release keeps assisted setup. Revisit Embedded Signup when Manzil is eligible for the required Meta provider access.

The Embedded Signup phase starts when the Manzil provider role, Meta test app, and advanced access for WhatsApp management and messaging are confirmed. The Meta v4 Cloud API setup also needs a Facebook Login for Business configuration, approved HTTPS domains, and the required webhook configuration. Meta documents different customer onboarding steps for Tech Providers and Solution Partners. Confirm which applies before choosing the registration, subscription, and billing flow. [Meta Embedded Signup v4](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/version-4) · [Meta implementation and provider paths](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/implementation/)

Acceptance on the approved test app must show completion, cancellation, expired or failed exchange, and retry with a new attempt. An abandoned or failed connection must leave the draft pending with no verified route. A successful connection must bind the correct provider assets to the draft and still require the Manzil launch decision. Keep assisted setup available during the rollout.

## Local status

The verified directory, migration tool, worker discovery, and assisted registration are implemented locally. The Vite build passed. Chrome verified both routing modes on desktop and mobile with simulated activation responses.

The initial full backend run recorded 4,095 passes, 42 skips, nine failures from worker startup fixtures that patched the old resolver, and one local Postgres connection timeout during row-security test setup. After switching those fixtures to valid environment mappings, all 48 checks in the affected-path rerun passed, including the nine startup cases, the row-security case, and the routing and onboarding regressions.

Live directory backfill and routing cutover are pending the pilot sign-off and approved staging access. GitHub authentication and remote access could not be verified from the local session.
