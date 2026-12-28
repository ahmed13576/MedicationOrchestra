# Medication Orchestra household design

Date: 2026-12-28
Repo: MedicationOrchestra
Base: `handoff/fixes-phase1` at `a7b536c`
Status: design only. This document does not change product code.

Medication Orchestra will keep one household medicine record, a backend-verified daily schedule, dose logs, interaction warnings, refill tracking, adherence history, multi-patient households, SOS to a linked caregiver, and offline use. The backend remains the safety authority. Flutter displays backend results and never marks a schedule verified on its own.

Work stays off `main`. Later implementation uses one final branch for this repo.

## Measured baseline

These facts were checked on `a7b536c`. Flutter was not run in this environment. Client notes below come from reading Dart source.

- Handoff tip previously confirmed `a7b536c`. This spec branch starts at that commit.
- C-1 still reproduces. OD `07:00` and BD `07:00` and `19:00` can return `schedule_status: verified` with empty `dose_times`. A TestClient run against the in-memory fakes produced that result for Dolo 650 OD `07:00` and Brufen 400 BD `07:00` and `19:00`. Both responses had `unscheduled: []`, `verification.verified_against_rules: true`, and `checked_at_slots: 0`.
- Root cause in `backend/services/clinical_engine.py`. The payload loop iterates only the five default slots `08:00`, `13:00`, `17:00`, `20:00`, `22:00`. `_doses_per_day` keeps explicit times such as `07:00`, and the solver can assign them, but those assignments never enter `dose_times`. `verify_schedule` checks gaps and co-administration among doses that appear in `dose_times`. It does not check that every prescribed dose is present.
- `GET /api/v1/profiles`, `GET /api/v1/profiles/{profile_id}/medications`, `GET /api/v1/profiles/{profile_id}/allergies`, and `GET /api/v1/family` lacked `_require_consent` on that tip. With an empty consent record those four reads returned 200. `GET /api/v1/interactions` returned 403 `consent_required`.
- A source read of `backend/main.py` on the same tip shows `_require_consent` on scan, confirm, manual add, interactions, schedule generate, family add, and SOS. Other reads and writes also omit that gate, including profile create, medication edit, allergy write, export, and settings.
- Family add still takes a pasted `fcm_token`. `FamilyMemberPayload` accepts the field. `FamilyScreen` asks the user to copy a device token from Settings and paste it.
- SOS is still tied to a persisted interaction `alert_id`. `POST /api/v1/sos/alert` returns 404 when that alert document is missing.
- FCM send was treated as delivered. `notification_service.send_sos_alert` counts a successful `messaging.send` as `sent`, and the API message says "Alert delivered".
- Offline cache was SharedPreferences for interactions and schedule only. `LocalCacheService` stores those two envelopes. It does not store the medicine list, and it has no pending-write queue.
- The current account model is one Firebase user with nested profiles. Linked caregiver accounts do not exist yet.
- `_today()` in `backend/main.py` uses the UTC date. The Flutter schedule cache key uses the device local date. Whose timezone defines "today" is still open.
- SOS currently returns 409 when the account has no family contacts, and 409 when every contact is skipped.

`HANDOFF.md` uses C-1 for iOS. In this spec, C-1 means the disappearing-dose bug above.

## Goals

The first finished household bar is:

- household med list
- verified daily schedule
- dose logging
- interaction warnings
- SOS in the app and by push to a linked caregiver, with location only if the patient allows it, default off
- safety, privacy, and C-1 fixed
- refill tracking
- adherence history
- multi-patient households
- offline use

Caregiver and patient see different views of the same household records.

## Non-goals

- Clinic or care-team sync, except a later consented hook
- Household Android work in `ahmed13576/medication`
- Token-paste linking
- Flutter-side schedule verification
- SMS or voice SOS fallback
- Work on `main`, merge, or deploy from this spec branch

## Layered order

Implement in this order. Do not start a later layer while an earlier layer still fails closed incorrectly.

1. Safety and C-1, plus consent on health-data reads and writes for the signed-in account
2. Household records for patients owned by that signed-in account, covering the med list, schedule, dose logs, warnings, refills, adherence, and multi-patient support
3. Linked caregivers and SOS, including cross-account membership
4. Offline cache and pending writes

Layer 2 does not add a second Firebase login. Cross-account caregiver reads wait for layer 3.

## Architecture

```text
Flutter client
  patient view | caregiver view
  local cache + pending writes
        |
        | Firebase ID token
        v
FastAPI backend  (safety authority)
  auth, consent, household membership
  clinical_engine schedule + verifier
  dose-event log, refill counts, SOS inbox
        |
        +--> Firestore
        +--> FCM ping, which is not proof of delivery
        +--> Gemini, used to read images and phrase findings only
```

Rules that stay in force:

- The deterministic engine decides clinical findings. Gemini does not.
- The client never sets `schedule_status` to `verified`.
- `verified` is allowed only when every dose the engine must place today is present in the returned schedule, including times outside the five default slots.
- A dose the engine is required to withhold is not a missing prescribed dose. Those doses stay named in `as_needed`, `blocked_medications`, `awaiting_confirmation`, or later taper steps. Allergy-blocked and unconfirmed medicines still keep the schedule from `verified`, as the current engine already does.
- Two patients' medicines are never paired.
- Coverage that is incomplete cannot render as a clean check.
- The knowledge base on this tip is still marked `DEMONSTRATION SET - not clinician-reviewed`.

## Components

### Backend

- Auth uses Firebase ID token verification, already in `auth_service.py`.
- Consent extends `_require_consent` to every health-data read and write named in Security.
- Household membership uses invite, approval, and revoke. Family add stops taking a pasted `fcm_token`.
- The clinical engine emits every assigned dose time, including non-default times. `verify_schedule` fails closed if any dose the engine must place today is missing.
- Dose events are append-only and idempotent.
- Refill records store a remaining count per medicine.
- The SOS inbox stores a durable record per linked caregiver. FCM carries the inbox id.
- Audit keeps the existing append-only trail for membership, consent, dose, refill, and SOS events.

### Flutter client

- The patient view shows that patient's med list, today's schedule, dose log, warnings, SOS, location permission, and refill counts.
- The caregiver view shows linked patients, each patient's list and schedule, adherence, and the SOS inbox. List-edit controls appear only when the patient granted edit.
- The cache stores the medicine list, today's schedule, and current warnings, each with a saved-at time and coverage block.
- Pending writes store dose logs and SOS, each with a client event id.
- Reminders stay planned on device from backend `dose_times`. The client does not invent missing times.
- When a schedule becomes stale, the client cancels reminders planned from that schedule. Reminders resume only after a new backend schedule arrives.

### Existing pieces to keep

- Exact ingredient identity in `medication_registry.py`
- Deterministic interaction and schedule engine
- Coverage ledger and the ban on a bare "safe" claim
- Tenant-scoped Firestore paths and deny-by-default rules
- Image MIME sniff, size cap, and EXIF strip

## Data model

Current storage is `users/{uid}/...`. Household linking needs records that two Firebase users can share without copying one user's tree into the other.

Proposed records:

| Record | Key fields | Notes |
| --- | --- | --- |
| `users/{uid}` | consent, settings | Unchanged owner of the login |
| `households/{household_id}` | created_by | One household can hold several patients |
| `households/{household_id}/members/{uid}` | role `patient` or `caregiver`, status | Invite starts as pending |
| `households/{household_id}/patients/{patient_id}` | display name, linked uid if the patient has a login, location_share default false | A patient record may exist before that person has a login. Who consents for that person is still open |
| `households/{household_id}/patients/{patient_id}/medications/{med_id}` | brand, generic, dose, frequency, timing[], status | Timing may be any `HH:MM` |
| `households/{household_id}/patients/{patient_id}/schedules/{date}` | dose_times, schedule_status, verification, coverage | Written only by the backend |
| `households/{household_id}/patients/{patient_id}/dose_events/{event_id}` | med_id, scheduled_date, scheduled_time, status `taken` or `skipped`, actor_uid, client_event_id, recorded_at | Append only. `scheduled_date` is the schedule day the dose belongs to, stored when the dose is logged |
| `households/{household_id}/patients/{patient_id}/refills/{med_id}` | remaining_count, updated_by, updated_at | How the count is captured is still open |
| `households/{household_id}/patients/{patient_id}/warnings` | current interaction payload | Same coverage rules as today |
| `invites/{invite_id}` | household_id, role, created_by, status | No device token in the invite. `invite_id` is unguessable. Lifetime is still open |
| `sos_events/{sos_id}` | patient_id, household_id, created_by, created_at, location or null | Inbox source of truth |
| `sos_events/{sos_id}/receipts/{caregiver_uid}` | ping_attempted_at, opened_at | FCM success is not `opened_at` |
| `device_index/{token_hash}` | uid | Written when that user registers their own device |

The client generates `client_event_id` for each dose event. A second write with the same id returns the stored event and does not append a duplicate. An offline log sent after midnight keeps the `scheduled_date` recorded at log time. Whose timezone defines that date is still open.

A dose the engine must place today is a fixed or current-taper dose that is not as-needed, not allergy-blocked, and not awaiting identity confirmation. Later taper steps stay in `tapers` and are not required in today's `dose_times`.

Schedule status after the C-1 fix:

- `verified` means every dose the engine must place today is present, no checked rule is violated, and the coverage rules already required by the engine still hold
- `partial` means some of those doses are missing or unplaced, or a medicine is allergy-blocked or awaiting confirmation, and the response names them
- `unsafe_conflict` means the verifier found a violated constraint

The client shows `verified` only when the backend sent that status.

## Caregiver and patient flows

### Sign-in and household

1. Each person signs in with Firebase.
2. A signed-in user creates a household they belong to, or joins one by invite.
3. The person whose records would be shared must approve the link. Until that approval, the caregiver cannot read patient records.
4. A household can contain more than one patient. Checks stay per patient.
5. After revoke, the next caregiver read is refused. Once the client learns of the revoke, it stops showing that patient's cached health data. While the caregiver is offline and has not yet learned of the revoke, the cache may still display with its age. The next failed membership check ends that display.

### Patient

1. The signed-in patient records consent for the scopes the next action needs. Consent for a dependent is still an open decision.
2. Add or scan medicines onto the patient list.
3. Open today's schedule. The backend generates and verifies it.
4. Log a dose as taken or skipped.
5. Read interaction warnings with the coverage block.
6. Update a refill count.
7. Trigger SOS. Location is omitted unless the patient turned location share on.
8. Review adherence history for their own record.

### Caregiver

1. Accept an invite. Access still waits until the person whose records would be shared has approved the link.
2. Open a linked patient's list, schedule, warnings, adherence, and refill state. Each of those reads requires approved membership and the patient's `caregiver_sharing` scope.
3. A caregiver cannot silently edit a patient list unless the patient granted that edit. Other caregiver write tiers are still open. Until those tiers are decided, a caregiver cannot log a dose, change a refill count, or trigger SOS for the patient.
4. Receive an SOS ping, then open the SOS inbox. The inbox row is the record. A missing push does not mean the SOS failed to record.

### Linking

Linking uses invite and approval. The caregiver never pastes an FCM token. Each signed-in device registers its own token through `POST /api/v1/devices/register`. SOS looks up linked caregiver uids, then their registered devices.

## Error handling

- Missing or invalid Firebase token returns 401. The body carries no health data.
- Missing consent scope returns 403 `consent_required` with the missing scope name. Reads and writes use the same refusal.
- Unknown household, patient, or invite returns 404.
- Caregiver list edit without grant returns 403. The list stays unchanged.
- Invite already used or revoked returns 409.
- A schedule missing a dose the engine must place today returns `partial`. The backend does not return `verified`. The client shows the missing doses. `unsafe_conflict` is reserved for a violated constraint. As-needed medicines, later taper steps, allergy-blocked medicines, and unconfirmed identities are not missing prescribed doses.
- If `verify_schedule` finds that a required dose is absent, `build_schedule` keeps `schedule_status` at `partial`. That finding is not remapped to `unsafe_conflict`.
- Verifier disagreement on a violated constraint returns `unsafe_conflict`. The client does not offer a verified tick.
- Duplicate `client_event_id` returns 200 with the original event.
- SOS with no linked caregiver still stores the SOS row if the write reached the backend. The patient view says no caregiver is linked. The API does not claim a push was sent.
- FCM failure leaves the inbox row in place. The receipt stays unopened. The API does not say delivered.
- An offline write is stored locally as pending. The UI labels it pending. Server safety stays pending until the write completes.
- An offline SOS is not recorded on the server and is not delivered until reconnect. The patient view says the SOS is pending, not sent.
- After consent withdrawal, the next health-data read is refused. Once the client learns of the withdrawal, cached medicine lists, schedules, and warnings are not shown. While the device is offline and has not yet learned of the withdrawal, the cache may still display with its age. The next failed consent check ends that display.
- Export and deletion of the signed-in account's own data stay available after withdrawal. Those two routes are data-subject rights, not clinical processing.
- An unloadable knowledge base makes the service refuse to start, as today.

Fail closed on C-1. If a dose the engine must place today is absent from `dose_times`, including a dose at `07:00` or `19:00`, the backend must not return `verified`.

## Offline conflicts

Cache, when a network read last succeeded:

- medicine list
- today's schedule
- current warnings

Each cache entry stores the coverage block and the saved-at time. A cache without coverage renders as not fully checked. Cached data is labeled with its age. The client does not re-verify a cached schedule.

Queue while offline:

- dose logs
- SOS

On reconnect the client sends queued writes in recorded order. The backend applies each write by `client_event_id`.

Conflict rules:

- Two dose logs for the same medicine, `scheduled_date`, and scheduled time stay as two events if the client ids differ. Adherence history shows both. The later event does not delete the earlier one.
- Medicine-list edits need the network. They are not part of the offline write queue.
- A schedule is stale after a change to any input the engine uses, including the medicine list, a recorded allergy, meal times, or identity confirmation. After reconnect the client fetches a new backend schedule. Until that fetch succeeds, the UI keeps the stale label, does not call the schedule verified, and does not keep reminders from the stale `dose_times`.
- SOS queued offline is sent on reconnect. The inbox row is created when the backend accepts it. FCM is attempted after that write.
- Server safety stays pending until queued dose logs and SOS writes complete. The client does not treat a pending write as a completed safety check.

The current SharedPreferences cache is not enough for this bar. Implementation needs a store that can hold the medicine list and a durable pending-write queue.

## Testing

Pin each layer with tests that fail if the rule is undone.

Safety and C-1:

- After the fix, OD `07:00` appears in `dose_times`. If the engine cannot place that dose, the status is `partial` and the response names the dose. Empty `dose_times` plus `verified` fails the test.
- BD `07:00` and `19:00` follow the same rule for both doses.
- `verify_schedule` fails when a dose the engine must place today is absent, even if no interaction gap is violated. The test uses a schedule payload that `build_schedule` actually emits, then removes the placed dose from `dose_times`. It does not rely on a top-level field that real schedules omit.
- An as-needed medicine, a later taper step, an allergy-blocked medicine, and an unconfirmed identity are absent from `dose_times` without being treated as a C-1 missing dose. Allergy-blocked and unconfirmed medicines still keep the schedule from `verified`.
- A Flutter widget or unit test checks that the client never writes `verified` itself and displays the backend status. That test calls the schedule-screen or cache path that applies `schedule_status`. A literal map assertion that never touches client code does not satisfy this rule.
- After a list change, allergy change, meal-time change, or identity confirmation, reminders from the previous `dose_times` are cancelled until a new backend schedule arrives.

Privacy:

- The four GET routes named in the measured baseline return 403 without consent.
- These health-data handlers also refuse without the matching scope: profile create and delete, meal-time write, allergy write and delete, medication edit, identity confirm, medication delete, interaction acknowledge and un-acknowledge, family delete, SOS, schedule generate, scan, confirm, and manual add.
- `GET /api/v1/users/export` and `DELETE /api/v1/users/data` stay available to the signed-in owner after withdrawal. The deletion test calls `DELETE` with `confirm=DELETE_MY_DATA` and asserts success. A request without that confirm token is not evidence that deletion stayed available.
- Consent withdrawal blocks the next health-data read.
- A revoked membership cannot read the patient list.

Household records:

- Dose event replay with the same `client_event_id` does not create a second row.
- A dose logged offline and sent after midnight stays on the `scheduled_date` recorded at log time.
- Adherence history is derived from the event log.
- Two patients in one household never share an interaction pair.
- Refill count updates are audited.

Caregivers and SOS:

- Invite without approval cannot read the patient list.
- A caregiver read of another person's list, schedule, warnings, adherence, or refill state without the patient's `caregiver_sharing` scope returns 403.
- Caregiver list edit without grant is refused.
- Until caregiver write tiers are decided, caregiver dose log, refill edit, and SOS for the patient are refused.
- Family add rejects a pasted `fcm_token` as the linking method.
- SOS without an interaction `alert_id` is accepted.
- Successful `messaging.send` does not set inbox `opened_at`.
- Location is absent unless the patient enabled share.

Offline:

- Cache miss shows empty, not a verified schedule.
- Queued dose log stays pending until the backend ack.
- Queued SOS stays pending and unsent until the backend ack.
- Reconnect replay is idempotent.
- After consent withdrawal, cached health data is not shown once the client learns of the withdrawal.
- After revoke, cached caregiver copies of that patient's health data are not shown once the client learns of the revoke.

This environment did not run Flutter. Client tests belong in CI on the implementation branch. Real FCM still needs a device check.

## Security

- Firebase identity only. No token-paste linking.
- Consent on reads as well as writes. Health-data handlers check the scope before reading or writing.
- Caregiver access requires an approved membership row.
- Caregiver cannot silently edit a patient list unless granted.
- Clients still do not write clinical collections directly. Firestore rules stay deny-by-default. New household collections need explicit rules before any client read.
- SOS inbox reads are limited to the patient and approved linked caregivers.
- Location is stored on an SOS row only when the patient allowed it. Default is off.
- Device tokens stay in `device_index` and the owning user's device records. They are not copied into invite or family-add payloads.
- Audit membership changes, consent, dose events, refill edits, SOS create, and SOS open.
- Images stay processed and discarded, as today.

Consent scopes on this tip are `medication_review`, `photo_storage`, `caregiver_sharing`, and `sos_contacts`. Household reads of another person's list, schedule, warnings, adherence, and refill state need `caregiver_sharing` on the patient side, or a recorded dependent-consent decision. That dependent decision is still open.

Until who consents for a dependent is decided, a caregiver on another account cannot read or write a patient record that has no linked login. Patient records that already exist under the signed-in account stay on that account. This spec does not invent a dependent-consent default.

Invite ids are unguessable. Guessing an invite id returns 404 and does not reveal household membership.

## GitHub repo page work for later

Do this after implementation, not on this spec branch:

- Update the README first screen so it describes the household caregiver and patient product, the verified-schedule rule, and the demonstration-set knowledge label.
- Update the GitHub About text and topics to match that README.
- Keep the medical disclaimer.
- Claim clinician review, clinic sync, or emergency-service dispatch only after those later decisions say so.
- Point contributors at this spec and at `HANDOFF.md`. Call out that HANDOFF C-1 is iOS, and that this spec's C-1 is the disappearing-dose bug.

## Out of scope

- Implementing product features in this change
- `ahmed13576/medication` household Android work
- Clinic or care-team live sync
- iOS
- Localisation, TalkBack, and the rest of the HANDOFF client list, unless a later plan pulls an item into the household bar
- Pharmacist review tier, ABDM import, WhatsApp flows
- Shared rate limiting, load rehearsal, and other HANDOFF platform tasks
- Merge to `main` and deploy

## Remaining decisions

These are open. This spec does not choose them.

- Caregiver permission tiers beyond the approved rule. The approved rule is that a caregiver cannot silently edit a patient list unless granted.
- Who consents for a dependent.
- Whether SOS also prompts emergency services.
- Clinic hook format later.
- Whether knowledge-base clinical review is a ship blocker.

Also undecided, and left open so this spec does not invent them:

- Invite lifetime
- Whether one patient can belong to two households
- Whose timezone defines "today" when caregiver and patient differ
- Whether a refill count can come from a strip scan or only from typed entry
- Whether one signed-in person can be both a patient and a caregiver in the same household
- Whether a caregiver may log doses, edit refill counts, or trigger SOS for a patient
- The role of the household creator. Until that is decided, layer 2 keeps the current single-account profiles.
