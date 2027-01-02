# Medication Orchestra household Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the household bar in `docs/superpowers/specs/2026-12-28-medication-orchestra-household-design.md` without inventing the open decisions.

**Architecture:** The FastAPI backend stays the safety authority. Layer 1 fixes C-1 and consent on the current signed-in account. Layer 2 adds dose logs, refills, and adherence on that same account. Layer 3 adds invite linking, caregiver reads, and an SOS inbox. Layer 4 adds a durable cache and pending writes. Flutter displays backend status and never writes `verified`.

**Tech Stack:** FastAPI, Firestore, Firebase Auth, FCM, Flutter, pytest, existing in-memory fakes in `backend/tests/fakes.py`.

## Global Constraints

- Spec: `docs/superpowers/specs/2026-12-28-medication-orchestra-household-design.md`
- Base: `handoff/fixes-phase1` at `a7b536c`
- Work stays off `main`. Do not merge or deploy from this work.
- Backend is the safety authority. The client never sets `schedule_status` to `verified`.
- `verified` is allowed only when every dose the engine must place today is present in `dose_times`, including times outside `08:00`, `13:00`, `17:00`, `20:00`, `22:00`.
- A dose the engine must place today is a fixed or current-taper dose that is not as-needed, not allergy-blocked, and not awaiting identity confirmation.
- A missing dose the engine must place today returns `partial`. `unsafe_conflict` is reserved for a violated constraint.
- Allergy-blocked and unconfirmed medicines still keep the schedule from `verified`.
- Two patients' medicines are never paired.
- Invite linking only. No token-paste. Invite ids are unguessable.
- Caregiver cannot silently edit a patient list unless granted.
- Caregiver reads of another person's list, schedule, warnings, adherence, and refill state need approved membership and the patient's `caregiver_sharing` scope.
- Until open write tiers are decided, a caregiver cannot log a dose, change a refill count, or trigger SOS for the patient.
- SOS location default is off.
- Clinic sync is a later consented hook only.
- Dose events store `scheduled_date` at log time. Whose timezone defines that date stays open.
- When a schedule becomes stale, cancel reminders from the previous `dose_times`.
- Do not choose invite lifetime, dual household membership, timezone for "today", refill capture method, dual patient/caregiver role, household-creator role, dependent consent, emergency-service SOS, clinic hook format, or knowledge-base ship-blocker status.
- Layer 2 keeps current `users/{uid}` profiles. Cross-account household collections wait for layer 3.
- Until dependent consent is decided, a caregiver on another account cannot read or write a patient record that has no linked login.
- Export and deletion stay available after consent withdrawal.
- CI `pip-audit` currently fails on `pillow==12.3.0`. That failure is on the base pins. Do not bump Pillow in this household work unless a later decision says so.
- Implementation uses one later branch. This plan does not start that work.

## File map

| Path | Responsibility |
| --- | --- |
| `backend/services/clinical_engine.py` | Emit every assigned dose time. Fail closed if a dose the engine must place today is missing. |
| `backend/main.py` | Consent gates, dose events, refills, invites, SOS inbox. |
| `backend/services/consent_service.py` | Existing scopes. Do not add a dependent-consent default. |
| `backend/tests/test_clinical_engine.py` | C-1, withheld-dose, and verifier presence checks. |
| `backend/tests/test_api_contract.py` | Consent, SOS, invite, and refusal contracts. |
| `firestore.rules` | Deny-by-default rules for any new collection before a client read. |
| `medication_orchestra/lib/screens/schedule_screen.dart` | Display backend `schedule_status`. Never write `verified`. Cancel reminders when the schedule is stale. |
| `medication_orchestra/lib/services/fcm_service.dart` | `scheduleDailyDoses` and `cancelDoseReminders`. |
| `medication_orchestra/lib/screens/family_screen.dart` | Remove token paste. Invite flow only. |
| `medication_orchestra/lib/services/local_cache_service.dart` | Medicine list cache, coverage, saved-at, pending writes. |
| `medication_orchestra/test/` | Client tests that the backend status is displayed and `verified` is never written. |

Do not start a later layer while an earlier layer still fails closed incorrectly.

---

### Task 1: Fail closed on C-1 without treating withheld doses as missing

**Files:**
- Modify: `backend/services/clinical_engine.py:1278-1353`
- Modify: `backend/services/clinical_engine.py:1583-1693`
- Test: `backend/tests/test_clinical_engine.py`

**Interfaces:**
- Consumes: `build_schedule(medications, alerts, profile_id, registry=None, meal_times=None)` and `verify_schedule(schedule, alerts)`
- Produces: `dose_times` that include every assigned `HH:MM` the engine must place today, and `schedule_status` `partial` when one of those doses is absent

- [ ] **Step 1: Write the failing tests**

```python
def test_od_0700_appears_in_dose_times_or_is_named_partial(registry):
    item = med("m1", "Dolo 650", timing=["07:00"], frequency_raw="OD")
    alerts, _ = check_patient([item], "p1", registry=registry)
    schedule = build_schedule([item], [a.to_dict() for a in alerts], "p1", registry=registry)
    times = [slot["time"] for slot in schedule["dose_times"]]
    assert not (times == [] and schedule["schedule_status"] == "verified")
    if "07:00" not in times:
        assert schedule["schedule_status"] == "partial"
        assert schedule["unscheduled"]


def test_bd_0700_and_1900_follow_the_same_rule(registry):
    item = med("m1", "Brufen 400", timing=["07:00", "19:00"], frequency_raw="BD")
    alerts, _ = check_patient([item], "p1", registry=registry)
    schedule = build_schedule([item], [a.to_dict() for a in alerts], "p1", registry=registry)
    times = [slot["time"] for slot in schedule["dose_times"]]
    assert not (times == [] and schedule["schedule_status"] == "verified")
    for needed in ("07:00", "19:00"):
        if needed not in times:
            assert schedule["schedule_status"] == "partial"


def test_verify_schedule_fails_when_a_required_dose_is_absent(registry):
    item = med("m1", "Dolo 650", timing=["07:00"], frequency_raw="OD")
    alerts, _ = check_patient([item], "p1", registry=registry)
    alert_dicts = [a.to_dict() for a in alerts]
    schedule = build_schedule([item], alert_dicts, "p1", registry=registry)
    schedule["dose_times"] = []
    result = verify_schedule(schedule, alert_dicts)
    assert result["verified_against_rules"] is False


def test_missing_required_dose_stays_partial_not_unsafe_conflict(registry):
    item = med("m1", "Dolo 650", timing=["07:00"], frequency_raw="OD")
    alerts, _ = check_patient([item], "p1", registry=registry)
    schedule = build_schedule([item], [a.to_dict() for a in alerts], "p1", registry=registry)
    times = [slot["time"] for slot in schedule["dose_times"]]
    if "07:00" not in times:
        assert schedule["schedule_status"] == "partial"
        assert schedule["schedule_status"] != "unsafe_conflict"


def test_as_needed_absence_is_not_a_c1_missing_dose(registry):
    item = med("m1", "Brufen", timing=["08:00"], schedule_kind="prn")
    alerts, _ = check_patient([item], "p1", registry=registry)
    schedule = build_schedule([item], [a.to_dict() for a in alerts], "p1", registry=registry)
    assert schedule["dose_times"] == []
    assert [a["med_id"] for a in schedule["as_needed"]] == ["m1"]
```

Keep the existing as-needed, taper, allergy-blocked, and unconfirmed tests. After this task they must still pass. Allergy-blocked and unconfirmed schedules stay off `verified`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/test_clinical_engine.py::test_od_0700_appears_in_dose_times_or_is_named_partial tests/test_clinical_engine.py::test_verify_schedule_fails_when_a_required_dose_is_absent -v`

Expected: FAIL. Current C-1 returns `verified` with empty `dose_times`. Current `verify_schedule` returns `verified_against_rules: true` after `dose_times` is cleared on a real `build_schedule` payload.

- [ ] **Step 3: Write minimal implementation**

Replace the `dose_times` loop that iterates only `DEFAULT_SLOT_TIMES` with a loop over every assigned time, sorted. After the solver runs, if any dose the engine must place today is absent from `dose_times`, set `schedule_status` to `partial` and name the dose in `unscheduled`. Emit on the schedule payload the required-dose record that `verify_schedule` reads. In `verify_schedule`, fail when such a dose is absent even if no gap is violated. The verifier must inspect fields that `build_schedule` actually emits. If the only verifier finding is a missing required dose, keep `schedule_status` at `partial`. Do not remap that finding to `unsafe_conflict`. Constraint violations still become `unsafe_conflict`. Do not treat `as_needed`, later taper steps, `blocked_medications`, or `awaiting_confirmation` as C-1 missing doses. Keep the current rule that blocked and unconfirmed medicines keep the schedule from `verified`.

```python
assigned_times = sorted({
    slot
    for times in assignments.values()
    for slot in times
})
dose_times = []
for slot_time in assigned_times:
    meds_here = [
        m for m in active
        if slot_time in assignments.get(m.get("id") or m.get("brand_name", ""), [])
    ]
    if not meds_here:
        continue
    dose_times.append({
        "time": slot_time,
        "label": _slot_label(slot_time),
        "medications": [ ... existing medication payload ... ],
    })
```

Keep the existing medication payload fields. `_slot_label` already falls back to `Dose at {slot}` for non-default times.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/test_clinical_engine.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/services/clinical_engine.py backend/tests/test_clinical_engine.py
git commit -m "Fail closed when a required dose is missing from the schedule"
```

---

### Task 2: Consent on signed-in health-data routes

**Files:**
- Modify: `backend/main.py`
- Test: `backend/tests/test_api_contract.py`

**Interfaces:**
- Consumes: `_require_consent(user_id: str, scope: str) -> None`
- Produces: 403 `consent_required` on the health-data handlers named in the spec

- [ ] **Step 1: Write the failing tests**

```python
def test_profile_list_refused_without_consent(api):
    _clear_consent(api)
    response = api.get("/api/v1/profiles")
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "consent_required"


def test_medications_list_refused_without_consent(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    _clear_consent(api)
    response = api.get(f"/api/v1/profiles/{profile_id}/medications")
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "consent_required"


def test_allergies_list_refused_without_consent(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    _clear_consent(api)
    response = api.get(f"/api/v1/profiles/{profile_id}/allergies")
    assert response.status_code == 403


def test_family_list_refused_without_consent(api):
    _clear_consent(api)
    response = api.get("/api/v1/family")
    assert response.status_code == 403
    assert response.json()["detail"]["missing_scope"] == "caregiver_sharing"


def test_export_still_works_after_consent_withdrawal(api):
    api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": False, "purposes": [],
    })
    assert api.get("/api/v1/users/export").status_code == 200


def test_deletion_route_still_reachable_after_consent_withdrawal(api):
    api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": False, "purposes": [],
    })
    response = api.delete("/api/v1/users/data", params={"confirm": "DELETE_MY_DATA"})
    assert response.status_code == 200
```

Add the same 403 pin for profile create and delete, meal-time write, allergy write and delete, medication edit, identity confirm, medication delete, interaction acknowledge and un-acknowledge, and family delete. Use `medication_review` for clinical routes and `caregiver_sharing` for family routes. Keep the existing consent tests for scan, family add, interactions, schedule generate, and SOS.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/test_api_contract.py::test_profile_list_refused_without_consent -v`

Expected: FAIL with 200.

- [ ] **Step 3: Write minimal implementation**

Call `_require_consent` at the start of each named health-data handler. Do not add that gate to `GET /api/v1/users/export` or `DELETE /api/v1/users/data`. Leave `GET` and `POST /api/v1/users/settings` and `POST /api/v1/users/consent` reachable so the user can grant or withdraw consent.

```python
@app.get("/api/v1/profiles")
async def list_profiles(user_id: str = Depends(verify_firebase_token)):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    profiles = await firestore_service.get_profiles(user_id)
    return {"profiles": profiles, "count": len(profiles)}
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/test_api_contract.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/main.py backend/tests/test_api_contract.py
git commit -m "Require consent on signed-in health-data routes"
```

---

### Task 3: Client never writes verified, and stale schedules cancel reminders

**Files:**
- Modify: `medication_orchestra/lib/screens/schedule_screen.dart`
- Modify: `medication_orchestra/lib/services/fcm_service.dart`
- Create: `medication_orchestra/lib/services/schedule_status.dart`
- Test: `medication_orchestra/test/widget_test.dart`

**Interfaces:**
- Consumes: backend `schedule_status` and `dose_times`
- Produces: UI that shows the backend status, never assigns `verified` locally, and cancels reminders when the schedule is stale

- [ ] **Step 1: Write the failing test**

```dart
test('schedule screen displays backend status and never invents verified', () {
  expect(
    scheduleStatusFromBackend({'schedule_status': 'partial', 'dose_times': []}),
    'partial',
  );
  expect(scheduleStatusFromBackend(null), isNot('verified'));
});
```

`scheduleStatusFromBackend` is the function `ScheduleScreen` uses to apply `schedule_status`. The test fails if that path invents `verified`. Do not replace it with a literal map assertion that never calls client code.

Add a test that a stale schedule calls `FcmService.cancelDoseReminders` and does not call `scheduleDailyDoses` until a new backend schedule arrives. Pin the real schedule-screen path. The current `_scheduleReminders` returns early when `doseTimes` is empty and leaves old OS reminders in place.

- [ ] **Step 2: Run test to verify it fails or proves the current gap**

Run: `cd medication_orchestra && flutter test`

Expected: the new assertions exist. The stale-reminder assertion fails until cancel runs.

- [ ] **Step 3: Write minimal implementation**

Display the backend `schedule_status`. Do not recompute it. After a list, allergy, meal-time, or identity-confirmation change, mark the cached schedule stale, cancel dose reminders, and wait for a new backend schedule before planning reminders again. After the client learns of consent withdrawal, do not show cached lists, schedules, or warnings.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd medication_orchestra && flutter test`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add medication_orchestra/lib/screens/schedule_screen.dart medication_orchestra/lib/services/fcm_service.dart medication_orchestra/test/widget_test.dart
git commit -m "Show backend schedule status and cancel reminders when a schedule is stale"
```

---

### Task 4: Dose logs, refills, adherence on the signed-in account

**Files:**
- Modify: `backend/main.py`
- Test: `backend/tests/test_api_contract.py`

**Interfaces:**
- Consumes: current `users/{uid}` profiles
- Produces: append-only dose events keyed by `client_event_id`, with `scheduled_date` stored at log time, refill counts, adherence derived from the event log

- [ ] **Step 1: Write the failing tests**

```python
def test_dose_event_replay_is_idempotent(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    body = {
        "profile_id": profile_id,
        "med_id": "m1",
        "scheduled_date": "2026-12-28",
        "scheduled_time": "08:00",
        "status": "taken",
        "client_event_id": "evt-1",
    }
    first = api.post("/api/v1/dose-events", json=body)
    second = api.post("/api/v1/dose-events", json=body)
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["event_id"] == first.json()["event_id"]
    assert second.json()["scheduled_date"] == "2026-12-28"


def test_offline_dose_log_keeps_scheduled_date_after_midnight(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    body = {
        "profile_id": profile_id,
        "med_id": "m1",
        "scheduled_date": "2026-12-28",
        "scheduled_time": "22:00",
        "status": "taken",
        "client_event_id": "evt-midnight",
    }
    stored = api.post("/api/v1/dose-events", json=body).json()
    replay = api.post("/api/v1/dose-events", json=body).json()
    assert stored["scheduled_date"] == "2026-12-28"
    assert replay["scheduled_date"] == "2026-12-28"
```

Add tests that adherence is derived from the log, two patients never share an interaction pair, and refill updates are audited. Do not add a second Firebase login in this task. Do not pick the timezone that defines `scheduled_date`.

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/test_api_contract.py::test_dose_event_replay_is_idempotent -v`

Expected: FAIL with 404.

- [ ] **Step 3: Write minimal implementation**

Add dose-event and refill routes on the current account. Store events append-only. Require `scheduled_date` on each dose event. Replay of the same `client_event_id` returns the stored event, including the original `scheduled_date`. Derive adherence from that log. Keep refill capture as typed remaining count until the open scan decision is made. Audit refill edits.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/ -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/main.py backend/tests/test_api_contract.py
git commit -m "Add dose logs, refill counts, and adherence on the signed-in account"
```

---

### Task 5: Invite linking and caregiver fail-closed reads

**Files:**
- Modify: `backend/main.py`
- Modify: `backend/tests/conftest.py`
- Modify: `firestore.rules`
- Modify: `medication_orchestra/lib/screens/family_screen.dart`
- Test: `backend/tests/test_api_contract.py`

**Interfaces:**
- Consumes: Firebase uid, `caregiver_sharing`
- Produces: invite create, approve, revoke. Pending invite cannot read. Revoked membership cannot read. Caregiver health-data reads without the patient's `caregiver_sharing` return 403.

`DEV_AUTH_BYPASS` currently authenticates every request as `dev-user-123`. Layer 3 tests need a second uid. Add a test-only way to authenticate a second client against the same fake store. Do not ship that bypass.

- [ ] **Step 1: Write the failing tests**

```python
def test_pending_invite_cannot_read_patient_list(api, caregiver_api):
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    response = caregiver_api.get(f"/api/v1/households/{invite['household_id']}/patients")
    assert response.status_code in {403, 404}


def test_family_add_rejects_pasted_fcm_token(api):
    response = api.post("/api/v1/family", json={"name": "Ravi", "fcm_token": "tok"})
    assert response.status_code in {400, 422}


def test_guessed_invite_id_returns_404(api):
    response = api.get("/api/v1/invites/not-a-real-invite")
    assert response.status_code == 404
```

Add tests that caregiver list edit without grant returns 403, caregiver dose log, refill edit, and SOS for the patient return 403 while those tiers stay open, and a caregiver read of schedule, warnings, adherence, or refill without the patient's `caregiver_sharing` returns 403. Cross-account read of a patient with no linked login returns 403 until dependent consent is decided.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/test_api_contract.py::test_family_add_rejects_pasted_fcm_token -v`

Expected: FAIL. Current family add accepts `fcm_token`.

- [ ] **Step 3: Write minimal implementation**

Replace token-paste linking with invite, approval, and revoke. The person whose records would be shared must approve. Generate unguessable invite ids with `secrets.token_urlsafe`. Register each device through `POST /api/v1/devices/register`. Add deny-by-default Firestore rules for new household collections before any client read. Remove the paste field from `FamilyScreen`. Gate every caregiver health-data read on approved membership and the patient's `caregiver_sharing` scope.

Do not pick invite lifetime. Do not implement dual household membership or a combined patient/caregiver role, and do not add a product rule that allows or forbids them. Layer 2 profiles stay on the signed-in account until creator role is decided.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/test_api_contract.py -q`

Expected: PASS. Update `test_the_refusal_names_the_scope_that_is_missing` so it no longer posts a pasted `fcm_token`.

- [ ] **Step 5: Commit**

```bash
git add backend/main.py backend/tests/conftest.py firestore.rules medication_orchestra/lib/screens/family_screen.dart backend/tests/test_api_contract.py
git commit -m "Replace token-paste linking with invite approval"
```

---

### Task 6: SOS inbox without false delivery

**Files:**
- Modify: `backend/main.py`
- Modify: `backend/services/notification_service.py`
- Test: `backend/tests/test_api_contract.py`

**Interfaces:**
- Consumes: linked caregiver uids and registered devices
- Produces: durable SOS row, inbox receipts, FCM ping that is not proof of delivery

- [ ] **Step 1: Write the failing tests**

```python
def test_sos_without_interaction_alert_id_is_accepted(api):
    response = api.post("/api/v1/sos/alert", json={"patient_name": "Dad"})
    assert response.status_code == 200
    assert "delivered" not in response.json().get("message", "").lower()


def test_sos_omits_location_unless_patient_enabled_share(api):
    response = api.post("/api/v1/sos/alert", json={
        "patient_name": "Dad",
        "location": {"lat": 1, "lng": 2},
    })
    assert response.status_code == 200
    assert response.json().get("location") in (None, {})


def test_sos_with_no_linked_caregiver_stores_the_row(api):
    response = api.post("/api/v1/sos/alert", json={"patient_name": "Dad"})
    assert response.status_code == 200
    assert response.json().get("sos_id")
    assert "delivered" not in response.json().get("message", "").lower()
```

Add a test that successful `messaging.send` does not set inbox `opened_at`. Current SOS requires `alert_id`, returns 404 when that alert is missing, and returns 409 when the account has no family contacts.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/test_api_contract.py::test_sos_without_interaction_alert_id_is_accepted -v`

Expected: FAIL. Current `SosPayload` requires `alert_id`.

- [ ] **Step 3: Write minimal implementation**

Make `alert_id` optional. Store an SOS row first. Look up approved linked caregivers, then their devices. Write receipts with `ping_attempted_at`. Set `opened_at` only when the caregiver opens the inbox row. Omit location unless the patient turned share on. Do not add SMS, voice, or emergency-service dispatch. Update existing SOS tests that currently expect 404 or 409 for a missing alert or missing contact.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && PROJECT_ID=ci-project python -m pytest tests/ -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/main.py backend/services/notification_service.py backend/tests/test_api_contract.py
git commit -m "Store SOS inbox rows and stop treating FCM send as delivery"
```

---

### Task 7: Offline cache and pending writes

**Files:**
- Modify: `medication_orchestra/lib/services/local_cache_service.dart`
- Modify: `medication_orchestra/lib/screens/schedule_screen.dart`
- Test: `medication_orchestra/test/widget_test.dart`

**Interfaces:**
- Consumes: medicine list, schedule, warnings, dose logs, SOS
- Produces: durable cache with coverage and saved-at, pending dose logs and SOS keyed by `client_event_id`, each dose log carrying `scheduled_date`

- [ ] **Step 1: Write the failing test**

```dart
test('cache miss is empty and not verified', () {
  final cached = LocalCacheService.emptyMiss();
  expect(cached.scheduleStatus, isNot('verified'));
  expect(cached.medications, isEmpty);
});
```

Add tests that a queued dose log stays pending until backend ack, reconnect replay is idempotent, queued SOS stays pending and unsent until backend ack, a queued dose log keeps the `scheduled_date` recorded at log time, and after the client learns of consent withdrawal or revoke the cached health data is not shown.

- [ ] **Step 2: Run test to verify it fails**

Run: `cd medication_orchestra && flutter test`

Expected: FAIL until the cache stores the medicine list and pending writes.

- [ ] **Step 3: Write minimal implementation**

Replace the SharedPreferences-only cache with a store that holds the medicine list, today's schedule, and current warnings, each with coverage and saved-at. Queue dose logs and SOS with `client_event_id`. Store `scheduled_date` on each queued dose log at log time. Replay in recorded order on reconnect. Label pending writes. Do not queue medicine-list edits. Do not treat a stale cached schedule as verified for a new list. Cancel reminders while the schedule is stale. Do not pick the timezone for "today".

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd medication_orchestra && flutter test`

Expected: PASS. Real FCM still needs a device check.

- [ ] **Step 5: Commit**

```bash
git add medication_orchestra/lib/services/local_cache_service.dart medication_orchestra/lib/screens/schedule_screen.dart medication_orchestra/test/widget_test.dart
git commit -m "Cache household records and queue offline dose logs and SOS"
```

---

## Out of this plan

- Product work on this spec branch
- Pillow pin bumps
- Clinic sync
- `ahmed13576/medication`
- iOS, localisation, TalkBack
- README and GitHub About updates, which wait until after implementation
- Any open decision listed in the spec

## Self-review

Spec coverage: C-1, withheld doses, consent, stale reminders, household records, `scheduled_date`, invite linking, caregiver `caregiver_sharing` reads, SOS inbox, offline queue, revoke and withdrawal cache hiding, and named open decisions each have a task or an explicit "do not choose" constraint.

Open decisions stay open. The plan does not invent defaults for them.
