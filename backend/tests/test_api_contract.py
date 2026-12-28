"""API contract tests.

Each test here corresponds to a finding in docs/ADVERSARIAL_REVIEW.md. Before
the fix these behaviours were either wrong or absent; the tests exist so they
cannot regress silently.
"""

from __future__ import annotations

from services import consent_service

# ---------------------------------------------------------------------------
# Health & fail-loud behaviour
# ---------------------------------------------------------------------------

def test_health_reports_knowledge_base_that_is_actually_loaded(api):
    body = api.get("/health").json()
    assert body["status"] == "ok"
    kb = body["knowledge_base"]
    # F-01: the shipped image must contain a real corpus, not zero records.
    assert kb["ingredients"] > 50
    assert kb["interaction_rules"] > 10
    assert "not clinician-reviewed" in body["review_status"]


def test_readyz_checks_dependencies(api):
    body = api.get("/readyz").json()
    assert body["ready"] is True
    assert body["checks"]["knowledge_base"] is True


def test_empty_household_never_claims_safety(api):
    """F-02/F-13: no medications must not look like 'all clear'."""
    body = api.get("/api/v1/interactions").json()
    assert body["count"] == 0
    coverage = body["coverage"]
    assert coverage["coverage_percent"] == 0.0
    assert coverage["is_complete"] is False
    assert "No medications found" in body["message"]


def test_health_declares_that_no_model_makes_clinical_decisions(api):
    body = api.get("/health").json()
    assert body["decision_engine"] == "deterministic"
    assert body["model_calls_in_decision_path"] == 0


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def test_requests_without_a_token_are_rejected(api, monkeypatch):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "false")
    response = api.get("/api/v1/profiles", headers={"Authorization": ""})
    assert response.status_code == 401


def test_invalid_token_is_rejected(api, monkeypatch):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "false")
    import services.auth_service as auth

    def _boom(token, check_revoked=False):
        raise auth.firebase_admin.auth.InvalidIdTokenError("nope")

    monkeypatch.setattr(auth.firebase_admin.auth, "verify_id_token", _boom)
    response = api.get("/api/v1/profiles")
    assert response.status_code == 401


def test_dev_bypass_is_disabled_in_a_managed_runtime(api, monkeypatch):
    """DEV_AUTH_BYPASS=true must not open the door on Cloud Run."""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("K_SERVICE", "medication-orchestra")
    import services.auth_service as auth

    assert auth._dev_bypass_enabled() is False


# ---------------------------------------------------------------------------
# Profiles and medications
# ---------------------------------------------------------------------------

def test_profile_crud_round_trip(api):
    created = api.post("/api/v1/profiles", json={
        "name": "Dad", "age": 78, "conditions": ["atrial fibrillation"],
    })
    assert created.status_code == 200
    profile_id = created.json()["profile_id"]

    listing = api.get("/api/v1/profiles").json()
    assert any(p["profile_id"] == profile_id for p in listing["profiles"])

    assert api.delete(f"/api/v1/profiles/{profile_id}").status_code == 200
    assert api.get("/api/v1/profiles").json()["count"] == 0


def test_manual_medication_is_stored_and_checked(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Mom"}).json()["profile_id"]
    response = api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id,
        "brand_name": "Brufen 400",
        "dosage": "400mg",
        "frequency_english": "Twice daily",
        "timing": ["08:00", "20:00"],
    })
    assert response.status_code == 200
    assert response.json()["saved"] is True
    assert response.json()["medication_id"]

    meds = api.get(f"/api/v1/profiles/{profile_id}/medications").json()
    assert meds["count"] == 1
    # The registry resolves it, so the record is fully checked, not a guess.
    assert meds["medications"][0]["generic_name"]


def test_medication_edit_and_soft_delete(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    med_id = api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    }).json()["medication_id"]

    patched = api.patch(f"/api/v1/profiles/{profile_id}/medications/{med_id}",
                        json={"frequency_raw": "TDS"})
    assert patched.status_code == 200

    assert api.delete(f"/api/v1/profiles/{profile_id}/medications/{med_id}").status_code == 200
    assert api.get(f"/api/v1/profiles/{profile_id}/medications").json()["count"] == 0


def test_unknown_profile_is_a_404_not_an_empty_list(api):
    response = api.get("/api/v1/interactions", params={"profile_id": "does-not-exist"})
    assert response.status_code == 404


def test_payload_size_and_control_characters_are_rejected(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Mom"}).json()["profile_id"]
    response = api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id,
        "brand_name": "a" * 500,
        "dosage": "1\u0000mg",
    })
    assert response.status_code in (400, 422)


# ---------------------------------------------------------------------------
# F-04: duplicate salt over the ceiling
# ---------------------------------------------------------------------------

def test_duplicate_paracetamol_across_two_brands_is_flagged(api):
    """Dolo 650 + Combiflam = 1300 mg per dose-time, over the 1000 mg ceiling."""
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    for brand, dosage, timing in (
        ("Dolo 650", "650mg", ["08:00", "13:00", "20:00"]),
        ("Combiflam", "1 tablet", ["08:00", "20:00"]),
    ):
        api.post("/api/v1/medications/manual", json={
            "profile_id": profile_id, "brand_name": brand,
            "dosage": dosage, "frequency_raw": "BD" if brand == "Combiflam" else "TDS",
            "timing": timing,
        })

    body = api.get("/api/v1/interactions").json()
    duplicates = [a for a in body["interactions"]
                  if a["kind"] in ("duplicate_ingredient", "dose_ceiling")
                  and a["ingredients"] == ["paracetamol"]]
    assert duplicates, "duplicate paracetamol was not detected"
    alert = duplicates[0]
    assert "paracetamol" in alert["detail"].lower()
    # The alert must state the arithmetic that makes it dangerous: 650 mg from
    # Dolo plus the 325 mg hidden inside Combiflam, and the daily exposure.
    detail = alert["detail"].replace(",", "")
    assert "975" in detail, "the per-dose-time arithmetic must be shown"
    assert "2600" in detail, "the daily total must be shown, not just one dose-time"


def test_paracetamol_alert_carries_a_citation(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    for brand in ("Dolo 650", "Combiflam"):
        api.post("/api/v1/medications/manual", json={
            "profile_id": profile_id, "brand_name": brand, "dosage": "650mg",
        })
    body = api.get("/api/v1/interactions").json()
    for alert in body["interactions"]:
        assert alert["source"], f"{alert['id']} has no source"
        assert alert["citation"], f"{alert['id']} has no citation"
        assert alert["severity"] in ("contraindicated", "major", "moderate", "minor")


# ---------------------------------------------------------------------------
# F-04b: cross-patient contamination
# ---------------------------------------------------------------------------

def _two_patients(api) -> tuple[str, str]:
    dad = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    mom = api.post("/api/v1/profiles", json={"name": "Mom"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": dad, "brand_name": "Warfarin 5mg", "dosage": "5mg",
        "frequency_raw": "OD", "timing": ["20:00"],
    })
    api.post("/api/v1/medications/manual", json={
        "profile_id": mom, "brand_name": "Brufen 400", "dosage": "400mg",
        "frequency_raw": "BD", "timing": ["08:00", "20:00"],
    })
    return dad, mom


def test_household_check_never_pairs_two_peoples_medicines(api):
    _two_patients(api)
    body = api.get("/api/v1/interactions").json()
    assert body["interactions"] == [], (
        "dad's warfarin was paired with mom's ibuprofen - medicines belonging to "
        "different patients must never be combined"
    )
    assert body["coverage"]["medications_total"] == 2


def test_single_patient_check_still_finds_that_patients_own_risk(api):
    dad, _ = _two_patients(api)
    # Two paracetamol products for the *same* patient: a genuine duplicate.
    for brand, dosage in (("Combiflam", "1 tablet"), ("Dolo 650", "650mg")):
        api.post("/api/v1/medications/manual", json={
            "profile_id": dad, "brand_name": brand, "dosage": dosage,
        })
    body = api.get("/api/v1/interactions", params={"profile_id": dad}).json()
    kinds = {a["kind"] for a in body["interactions"]}
    assert kinds & {"duplicate_ingredient", "dose_ceiling"}
    assert all(a["profile_id"] == dad for a in body["interactions"])


# ---------------------------------------------------------------------------
# F-03: identity is exact, so the real aspirin + clopidogrel pair is found
# ---------------------------------------------------------------------------

def test_aspirin_clopidogrel_is_found_from_free_text(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    for brand, generic, dosage in (
        ("Ecosprin 75", "Aspirin (Acetylsalicylic Acid) 75mg", "75mg"),
        ("Clopilet 75", "Clopidogrel 75mg", "75mg"),
    ):
        api.post("/api/v1/medications/manual", json={
            "profile_id": profile_id, "brand_name": brand,
            "generic_name": generic, "dosage": dosage,
        })
    body = api.get("/api/v1/interactions").json()
    found = any(
        any("Ecosprin" in name for name in a["medications"])
        and any("Clopilet" in name for name in a["medications"])
        for a in body["interactions"]
    )
    assert found, (
        "aspirin+clopidogrel was missed; got "
        f"{[a['medications'] for a in body['interactions']]}"
    )


def test_unreadable_medicine_is_reported_unchecked_never_assumed_safe(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Illegible tablet", "dosage": "1",
    })
    body = api.get("/api/v1/interactions").json()
    assert body["coverage"]["is_complete"] is False
    assert body["coverage"]["medications_unchecked"] == 1
    assert body["unchecked"][0]["reason"]


def test_coverage_ledger_names_the_unchecked_medicine(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Warfarin 5mg", "dosage": "5mg",
    })
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Illegible tablet", "dosage": "1",
    })
    coverage = api.get("/api/v1/interactions").json()["coverage"]
    assert coverage["medications_total"] == 2
    assert coverage["medications_fully_checked"] == 1
    assert f"{coverage['coverage_percent']:.0f}" == "50"


# ---------------------------------------------------------------------------
# Acknowledgement persistence (F-05: it used to be hardcoded False)
# ---------------------------------------------------------------------------

def test_acknowledgement_persists_and_merges_back(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    for brand in ("Dolo 650", "Combiflam"):
        api.post("/api/v1/medications/manual", json={
            "profile_id": profile_id, "brand_name": brand, "dosage": "650mg",
        })

    alerts = api.get("/api/v1/interactions").json()["interactions"]
    assert alerts and all(a["acknowledged"] is False for a in alerts)
    alert_id = alerts[0]["id"]

    assert api.post(f"/api/v1/interactions/{alert_id}/acknowledge").status_code == 200
    refreshed = api.get("/api/v1/interactions").json()["interactions"]
    assert any(a["id"] == alert_id and a["acknowledged"] for a in refreshed)

    api.delete(f"/api/v1/interactions/{alert_id}/acknowledge")
    refreshed = api.get("/api/v1/interactions").json()["interactions"]
    assert all(not a["acknowledged"] for a in refreshed if a["id"] == alert_id)


# ---------------------------------------------------------------------------
# F-05: SOS
# ---------------------------------------------------------------------------

def _sos_setup(api, *, link_device: bool = True) -> str:
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    for brand in ("Dolo 650", "Combiflam"):
        api.post("/api/v1/medications/manual", json={
            "profile_id": profile_id, "brand_name": brand, "dosage": "650mg",
        })
    api.post("/api/v1/family", json={
        "name": "Anita", "relationship": "daughter",
        "phone": "+919000000000",
    })
    alerts = api.get("/api/v1/interactions").json()["interactions"]
    assert alerts, "expected a finding to raise an SOS about"
    return alerts[0]["id"]


def test_sos_uses_the_alert_id_the_api_itself_issued(api):
    alert_id = _sos_setup(api)
    response = api.post("/api/v1/sos/alert", json={
        "alert_id": alert_id, "patient_name": "Dad",
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sos_id"]
    assert body["alert_id"] == alert_id
    assert "delivered" not in body.get("message", "").lower()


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
    stored = api.store.collection("sos_events").document(response.json()["sos_id"]).get()
    assert stored.exists


def test_sos_accepts_an_unknown_alert_id_without_claiming_delivery(api):
    """SOS is no longer tied to a current interaction finding."""
    api.post("/api/v1/family", json={"name": "Anita"})
    response = api.post("/api/v1/sos/alert", json={
        "alert_id": "a-fabricated-id", "patient_name": "Dad",
    })
    assert response.status_code == 200
    assert response.json().get("sos_id")
    assert "delivered" not in response.json().get("message", "").lower()


def test_sos_with_no_contact_still_stores_the_row(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    for brand in ("Dolo 650", "Combiflam"):
        api.post("/api/v1/medications/manual", json={
            "profile_id": profile_id, "brand_name": brand, "dosage": "650mg",
        })
    alert_id = api.get("/api/v1/interactions").json()["interactions"][0]["id"]
    response = api.post("/api/v1/sos/alert", json={"alert_id": alert_id})
    assert response.status_code == 200
    assert response.json().get("sos_id")


def test_sos_reports_a_caregiver_without_a_device_instead_of_pretending(api, caregiver_api):
    _approve_caregiver(api, caregiver_api)
    response = api.post("/api/v1/sos/alert", json={"patient_name": "Dad"})
    assert response.status_code == 200
    body = response.json()
    assert body.get("sos_id")
    assert "delivered" not in body.get("message", "").lower()


def test_sos_never_scans_other_users_devices(api, monkeypatch):
    """F-05: the old code used collection_group('devices') across all users.

    FakeFirestore raises AssertionError if collection_group is ever used, so a
    regression fails here rather than in production.
    """
    calls = {"group": 0}
    original = api.store.collection_group

    def _spy(name):
        calls["group"] += 1
        return original(name)

    monkeypatch.setattr(api.store, "collection_group", _spy)
    alert_id = _sos_setup(api)
    assert api.post("/api/v1/sos/alert", json={"alert_id": alert_id}).status_code == 200
    assert calls["group"] == 0


def test_sos_repeat_still_stores_a_new_inbox_row(api):
    alert_id = _sos_setup(api)
    first = api.post("/api/v1/sos/alert", json={"alert_id": alert_id})
    second = api.post("/api/v1/sos/alert", json={"alert_id": alert_id})
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["sos_id"] != second.json()["sos_id"]


def test_sos_records_an_audit_row(api):
    alert_id = _sos_setup(api)
    api.post("/api/v1/sos/alert", json={"alert_id": alert_id})
    events = [e for e in _audit_events(api) if e["event"] == "sos.sent"]
    assert events, "an emergency alert must be recorded in the audit trail"


def test_successful_fcm_send_does_not_set_inbox_opened_at(api, caregiver_api, monkeypatch):
    _approve_caregiver(api, caregiver_api)
    caregiver_api.post("/api/v1/devices/register", json={
        "fcm_token": "caregiver-device-1", "platform": "android",
    })
    import firebase_admin.messaging as messaging

    monkeypatch.setattr(messaging, "send", lambda *a, **k: "message-id")
    response = api.post("/api/v1/sos/alert", json={"patient_name": "Dad"})
    assert response.status_code == 200
    sos_id = response.json()["sos_id"]
    receipt = (
        api.store.collection("sos_events").document(sos_id)
        .collection("receipts").document(caregiver_api.user_id).get()
    )
    assert receipt.exists
    data = receipt.to_dict() or {}
    assert data.get("ping_attempted_at")
    assert not data.get("opened_at")
    opened = caregiver_api.post(f"/api/v1/sos/{sos_id}/open")
    assert opened.status_code == 200
    after = (
        api.store.collection("sos_events").document(sos_id)
        .collection("receipts").document(caregiver_api.user_id).get().to_dict()
    )
    assert after.get("opened_at")


# ---------------------------------------------------------------------------
# Device registration
# ---------------------------------------------------------------------------

def test_device_registration_writes_a_lookup_index(api):
    response = api.post("/api/v1/devices/register", json={
        "fcm_token": "token-abc", "platform": "android",
    })
    assert response.status_code == 200
    indexed = [p for p in api.store.docs if p[:1] == ("device_index",)]
    assert len(indexed) == 1, "a token index is required to avoid cross-user scans"


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------

def test_schedule_is_verified_and_reports_partial_feasibility(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Warfarin 5mg", "dosage": "5mg",
        "frequency_raw": "OD", "timing": ["08:00"],
    })
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Brufen 400", "dosage": "400mg",
        "frequency_raw": "BD", "timing": ["08:00", "20:00"],
    })
    body = api.post("/api/v1/schedule/generate").json()
    schedule = body["schedules"][0]
    assert schedule["verification"]["verified_against_rules"] is True
    assert schedule["verification"]["violations"] == []
    assert schedule["schedule_status"] != "unsafe_conflict"
    assert schedule["generated_by"] == "deterministic_solver"
    # Warfarin and ibuprofen need a 6-hour gap: the API must have separated them
    # rather than serving the prescription verbatim.
    for slot in schedule["dose_times"]:
        names = [m["med_name"] for m in slot["medications"]]
        assert not (any("Warfarin" in n for n in names) and any("Brufen" in n for n in names)), (
            f"warfarin and ibuprofen were scheduled together at {slot['time']}"
        )
    assert body["model_calls_in_decision_path"] == 0


def test_low_confidence_survives_json_and_gates_the_schedule(api):
    """S-7: the confidence of a reading must survive storage and serialization
    (the usual place this field is lost), and a medicine we are not sure about
    must reach the client as "please check", not as a reminder time."""
    profile_id = api.post("/api/v1/profiles", json={"name": "Mum"}).json()["profile_id"]
    saved = api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Squiggle pill", "dosage": "1 tab",
        "frequency_raw": "OD", "timing": ["08:00"],
    }).json()
    med_id = saved["medication_id"]

    listed = api.get(f"/api/v1/profiles/{profile_id}/medications").json()["medications"][0]
    assert listed["resolution_confidence"] == "none"

    schedule = api.post("/api/v1/schedule/generate").json()["schedules"][0]
    assert [w["med_id"] for w in schedule["awaiting_confirmation"]] == [med_id]
    assert schedule["dose_times"] == []

    # A person confirms the identity; only then does it get a reminder time.
    assert api.post(
        f"/api/v1/profiles/{profile_id}/medications/{med_id}/confirm-identity"
    ).status_code == 200
    after = api.post("/api/v1/schedule/generate").json()["schedules"][0]
    assert after["awaiting_confirmation"] == []
    assert [m["med_id"] for d in after["dose_times"] for m in d["medications"]] == [med_id]


def test_schedule_with_no_medications_says_so(api):
    body = api.post("/api/v1/schedule/generate").json()
    assert body["schedules"] == []
    assert "No medications found" in body["message"]


# ---------------------------------------------------------------------------
# Privacy: consent, export, deletion
# ---------------------------------------------------------------------------

def test_consent_is_recorded_with_a_version(api):
    response = api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": True,
        "purposes": ["medication_review"],
    })
    assert response.status_code == 200
    settings = api.get("/api/v1/users/settings").json()
    assert settings["consent"]["accepted"] is True
    assert settings["consent"]["consent_version"] == "1.0"


def test_withdrawing_consent_is_recorded(api):
    api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": True,
    })
    api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": False,
    })
    events = [e for e in _audit_events(api) if e["event"] == "consent.recorded"]
    assert len(events) == 2


def test_export_returns_the_users_own_data(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    })
    body = api.get("/api/v1/users/export").json()
    assert body["profiles"] and body["medications"]
    assert body["user_id"] == api.user_id


def test_deletion_requires_an_explicit_confirmation(api):
    assert api.delete("/api/v1/users/data").status_code == 422
    assert api.delete("/api/v1/users/data", params={"confirm": "yes"}).status_code == 400


def test_deletion_removes_health_data_and_keeps_the_audit_trail(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    })
    response = api.delete("/api/v1/users/data", params={"confirm": "DELETE_MY_DATA"})
    assert response.status_code == 200
    remaining_profiles = list(
        api.store.collection("users").document(api.user_id).collection("profiles").stream()
    )
    assert remaining_profiles == []
    # The record that a deletion happened must survive the deletion (DPDP
    # requires a demonstrable audit trail; it contains no health data).
    assert any(e["event"] == "data.deleted" for e in _audit_events(api))


def test_every_health_data_read_is_audited(api):
    api.post("/api/v1/profiles", json={"name": "Dad"})
    api.get("/api/v1/interactions")
    events = {e["event"] for e in _audit_events(api)}
    assert {"interaction.checked"} <= events


def test_one_users_data_is_never_visible_to_another(api, store):
    from fakes import FakeFirestore
    from fastapi.testclient import TestClient

    import main
    import services.firestore_service as fs

    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    })

    other = FakeFirestore()
    other.collection("users").document(api.user_id).set({
        "consent": {
            "consent_version": "test-1",
            "accepted": True,
            "purposes": sorted(consent_service.SCOPES),
        },
    })
    original = main.db
    try:
        main.db = other
        fs.db = other
        intruder = TestClient(main.app)
        intruder.headers.update({"Authorization": "Bearer test-token"})
        intruder.user_id = api.user_id
        assert intruder.get("/api/v1/profiles").json()["count"] == 0
    finally:
        main.db = original
        fs.db = original


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _audit_events(api) -> list[dict]:
    import services.audit_service as audit

    return audit.list_events(api.user_id, limit=500, db=api.store)


# ── D-1 · Consent gates processing ───────────────────────────────────────────


def _clear_consent(api):
    api.store.collection("users").document(api.user_id).set({"consent": {}}, merge=True)


def test_scan_is_refused_without_a_recorded_consent(api):
    _clear_consent(api)
    response = api.post(
        "/api/v1/medications/scan",
        files={"image": ("rx.jpg", b"not-an-image", "image/jpeg")},
        data={"profile_id": "p1"},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "consent_required"


def test_the_refusal_names_the_scope_that_is_missing(api):
    api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": True,
        "purposes": ["medication_review"],
    })
    # Caregiver sharing was never agreed to, so adding a caregiver is refused,
    # and the refusal says exactly which agreement is missing.
    response = api.post("/api/v1/family", json={
        "name": "Ravi", "phone": "", "relationship": "son",
    })
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["missing_scope"] == "caregiver_sharing"
    assert detail["what_this_covers"]


def test_withdrawing_consent_blocks_the_next_scan(api):
    api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": True,
        "purposes": ["medication_review"],
    })
    assert api.get("/api/v1/interactions").status_code == 200

    withdrawal = api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": False,
        "purposes": ["medication_review"],
    })
    assert withdrawal.status_code == 200
    # Withdrawal grants nothing, whatever the body listed, and starts a
    # retention-limited deletion clock.
    assert withdrawal.json()["consent"]["purposes"] == []
    assert withdrawal.json()["consent"]["deletion_due_at"]
    assert api.get("/api/v1/interactions").status_code == 403


def test_an_empty_consent_version_is_not_consent(api):
    """A consent that cannot be tied to a notice the user saw is not a consent."""
    api.store.collection("users").document(api.user_id).set({
        "consent": {"accepted": True, "consent_version": "", "purposes": ["medication_review"]},
    }, merge=True)
    assert api.get("/api/v1/interactions").status_code == 403

    # And the endpoint itself refuses to record one.
    response = api.post("/api/v1/users/consent", json={
        "consent_version": "", "accepted": True, "purposes": ["medication_review"],
    })
    assert response.status_code == 422


def test_an_unknown_consent_purpose_is_refused(api):
    response = api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": True, "purposes": ["everything"],
    })
    assert response.status_code == 400


# ── D-3 · The export is complete, not capped ─────────────────────────────────


def _seed_audit(api, count: int) -> None:
    """Write `count` audit entries with distinct, ordered timestamps."""
    from datetime import UTC, datetime, timedelta

    base = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(count):
        api.store.collection("users").document(api.user_id) \
            .collection("audit").document(f"seed-{i:05d}").set({
                "event": "interaction.checked", "actor": api.user_id,
                "profile_id": "", "subject_id": "", "detail": {"i": i},
                "at": base + timedelta(seconds=i),
            })


def test_the_export_says_when_there_is_more_history_to_come(api):
    _seed_audit(api, 640)
    body = api.get("/api/v1/users/export").json()
    trail = body["audit_trail"]
    assert trail["complete"] is False
    assert trail["next_cursor"]
    assert trail["how_to_continue"]


def test_the_whole_audit_trail_can_be_exported_by_paging(api):
    _seed_audit(api, 640)
    seen, cursor, pages = [], "", 0
    while True:
        body = api.get("/api/v1/users/export",
                       params={"audit_cursor": cursor} if cursor else {}).json()
        trail = body["audit_trail"]
        seen.extend(trail["entries"])
        pages += 1
        cursor = trail["next_cursor"]
        if not cursor:
            assert trail["complete"] is True
            break
        assert pages < 10, "pagination is not terminating"
    ids = [e["audit_id"] for e in seen]
    # Every seeded entry appears exactly once, including the oldest - the ones
    # the old 500-entry cap silently dropped.
    assert len(ids) == len(set(ids))
    assert "seed-00000" in ids and "seed-00639" in ids


def test_entries_come_back_oldest_first_and_never_repeat_across_pages(api):
    _seed_audit(api, 12)
    first = api.get("/api/v1/users/export",
                    params={"audit_page_size": 5}).json()["audit_trail"]
    assert [e["detail"]["i"] for e in first["entries"]] == [0, 1, 2, 3, 4]
    second = api.get("/api/v1/users/export", params={
        "audit_page_size": 5, "audit_cursor": first["next_cursor"],
    }).json()["audit_trail"]
    assert [e["detail"]["i"] for e in second["entries"]] == [5, 6, 7, 8, 9]


def test_a_failed_history_read_refuses_rather_than_exporting_a_partial_copy(api,
                                                                            monkeypatch):
    import services.audit_service as audit

    def boom(*args, **kwargs):
        raise RuntimeError("firestore unavailable")

    monkeypatch.setattr(audit, "page_events", boom)
    response = api.get("/api/v1/users/export")
    assert response.status_code == 503
    # No body pretending to be an export.
    assert "audit_trail" not in response.json()


# ── D-4 · Deletion covers every store ────────────────────────────────────────


def _populate_household(api) -> str:
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    })
    api.post(f"/api/v1/profiles/{profile_id}/allergies", json={"label": "Brufen"})
    api.post("/api/v1/devices/register", json={"fcm_token": "device-token-1", "platform": "android"})
    api.post("/api/v1/family", json={
        "name": "Ravi", "phone": "",
        "relationship": "son",
    })
    api.post("/api/v1/schedule/generate", json={"profile_id": profile_id})
    api.get("/api/v1/interactions")
    return profile_id


def test_deletion_removes_the_medicines_under_a_profile(api):
    """A subcollection outlives its parent document, so deleting the profile is
    not enough - the medicines were still readable after a 'full' deletion."""
    profile_id = _populate_household(api)
    meds = api.store.collection("users").document(api.user_id) \
        .collection("profiles").document(profile_id).collection("medications")
    assert list(meds.stream())

    api.delete("/api/v1/users/data", params={"confirm": "DELETE_MY_DATA"})
    assert list(meds.stream()) == []


def test_deletion_removes_allergies_devices_family_and_the_device_index(api):
    profile_id = _populate_household(api)
    body = api.delete("/api/v1/users/data",
                      params={"confirm": "DELETE_MY_DATA"}).json()

    user = api.store.collection("users").document(api.user_id)
    profile = user.collection("profiles").document(profile_id)
    for ref in (profile.collection("allergies"), user.collection("devices"),
                user.collection("family_members"), user.collection("schedules"),
                user.collection("profiles"), user.collection("consent_history")):
        assert list(ref.stream()) == []
    # The device index maps a device back to this user; leaving it behind leaves
    # an identifier behind.
    left = [d for d in api.store.collection("device_index").stream()
            if (d.to_dict() or {}).get("user_id") == api.user_id]
    assert left == []
    assert body["by_store"]["medications"] >= 1
    assert body["by_store"]["device_index"] >= 1


def test_deletion_reports_the_stores_it_checked(api):
    _populate_household(api)
    body = api.delete("/api/v1/users/data",
                      params={"confirm": "DELETE_MY_DATA"}).json()
    for store in ("medications", "allergies", "devices", "device_index",
                  "family_members", "consent_history", "schedules"):
        assert store in body["stores_checked"]
    assert body["audit_trail_retained"] is True


def test_an_incomplete_deletion_is_never_reported_as_done(api, monkeypatch):
    import main

    _populate_household(api)
    monkeypatch.setattr(main, "_remaining_health_data",
                        lambda uid: {"devices": 2})
    response = api.delete("/api/v1/users/data", params={"confirm": "DELETE_MY_DATA"})
    assert response.status_code == 500
    assert response.json()["detail"]["error"] == "deletion_incomplete"
    events = [e for e in _audit_events(api) if e["event"] == "data.deleted"]
    assert events and events[-1]["detail"]["complete"] is False


def test_the_audit_trail_survives_the_deletion(api):
    _populate_household(api)
    api.delete("/api/v1/users/data", params={"confirm": "DELETE_MY_DATA"})
    events = [e for e in _audit_events(api) if e["event"] == "data.deleted"]
    assert events and events[-1]["detail"]["complete"] is True


def _assert_consent_required(response, scope="medication_review"):
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["error"] == "consent_required"
    assert detail["missing_scope"] == scope


def test_profile_list_refused_without_consent(api):
    _clear_consent(api)
    response = api.get("/api/v1/profiles")
    _assert_consent_required(response)


def test_medications_list_refused_without_consent(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    _clear_consent(api)
    response = api.get(f"/api/v1/profiles/{profile_id}/medications")
    _assert_consent_required(response)


def test_allergies_list_refused_without_consent(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    _clear_consent(api)
    response = api.get(f"/api/v1/profiles/{profile_id}/allergies")
    _assert_consent_required(response)


def test_family_list_refused_without_consent(api):
    _clear_consent(api)
    response = api.get("/api/v1/family")
    _assert_consent_required(response, "caregiver_sharing")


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


def test_remaining_health_writes_refused_without_consent(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    med_id = api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    }).json()["medication_id"]
    allergy = api.post(
        f"/api/v1/profiles/{profile_id}/allergies", json={"label": "ibuprofen"},
    ).json()["allergy"]
    family = api.post("/api/v1/family", json={"name": "Ravi"}).json()
    alerts = api.get("/api/v1/interactions").json().get("interactions") or []
    alert_id = alerts[0]["id"] if alerts else "missing-alert"
    _clear_consent(api)

    _assert_consent_required(api.post("/api/v1/profiles", json={"name": "Mom"}))
    _assert_consent_required(api.delete(f"/api/v1/profiles/{profile_id}"))
    _assert_consent_required(api.post(
        f"/api/v1/profiles/{profile_id}/meal-times",
        json={"breakfast": "08:00", "lunch": "13:00", "dinner": "20:00"},
    ))
    _assert_consent_required(api.post(
        f"/api/v1/profiles/{profile_id}/allergies", json={"label": "aspirin"},
    ))
    _assert_consent_required(api.delete(
        f"/api/v1/profiles/{profile_id}/allergies/{allergy['id']}",
    ))
    _assert_consent_required(api.patch(
        f"/api/v1/profiles/{profile_id}/medications/{med_id}",
        json={"dosage": "500mg"},
    ))
    _assert_consent_required(api.post(
        f"/api/v1/profiles/{profile_id}/medications/{med_id}/confirm-identity",
    ))
    _assert_consent_required(api.post("/api/v1/medications/confirm", json={
        "profile_id": profile_id,
        "medications": [{"brand_name": "Dolo 650"}],
    }))
    _assert_consent_required(api.delete(
        f"/api/v1/profiles/{profile_id}/medications/{med_id}",
    ))
    _assert_consent_required(api.post(f"/api/v1/interactions/{alert_id}/acknowledge"))
    _assert_consent_required(api.delete(f"/api/v1/interactions/{alert_id}/acknowledge"))
    _assert_consent_required(
        api.delete(f"/api/v1/family/{family['member_id']}"),
        "caregiver_sharing",
    )


# ---------------------------------------------------------------------------
# Task 4: dose logs, refills, adherence on the signed-in account
# ---------------------------------------------------------------------------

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


def test_dose_event_requires_scheduled_date(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    response = api.post("/api/v1/dose-events", json={
        "profile_id": profile_id,
        "med_id": "m1",
        "scheduled_time": "08:00",
        "status": "taken",
        "client_event_id": "evt-no-date",
    })
    assert response.status_code == 422


def test_adherence_is_derived_from_the_dose_log(api):
    dad = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    mom = api.post("/api/v1/profiles", json={"name": "Mom"}).json()["profile_id"]
    api.post("/api/v1/dose-events", json={
        "profile_id": dad, "med_id": "m1", "scheduled_date": "2026-12-28",
        "scheduled_time": "08:00", "status": "taken", "client_event_id": "dad-1",
    })
    api.post("/api/v1/dose-events", json={
        "profile_id": dad, "med_id": "m1", "scheduled_date": "2026-12-28",
        "scheduled_time": "08:00", "status": "skipped", "client_event_id": "dad-2",
    })
    api.post("/api/v1/dose-events", json={
        "profile_id": mom, "med_id": "m2", "scheduled_date": "2026-12-28",
        "scheduled_time": "08:00", "status": "taken", "client_event_id": "mom-1",
    })
    dad_log = api.get(f"/api/v1/profiles/{dad}/adherence").json()
    mom_log = api.get(f"/api/v1/profiles/{mom}/adherence").json()
    assert dad_log["taken"] == 1
    assert dad_log["skipped"] == 1
    assert len(dad_log["events"]) == 2
    assert {e["client_event_id"] for e in dad_log["events"]} == {"dad-1", "dad-2"}
    assert mom_log["taken"] == 1
    assert mom_log["skipped"] == 0
    assert [e["client_event_id"] for e in mom_log["events"]] == ["mom-1"]


def test_two_patients_never_share_an_interaction_pair_after_dose_logs(api):
    dad, mom = _two_patients(api)
    api.post("/api/v1/dose-events", json={
        "profile_id": dad, "med_id": "warfarin", "scheduled_date": "2026-12-28",
        "scheduled_time": "20:00", "status": "taken", "client_event_id": "pair-dad",
    })
    api.post("/api/v1/dose-events", json={
        "profile_id": mom, "med_id": "brufen", "scheduled_date": "2026-12-28",
        "scheduled_time": "20:00", "status": "taken", "client_event_id": "pair-mom",
    })
    household = api.get("/api/v1/interactions", params={"profile_id": "all"}).json()
    assert household["interactions"] == []
    dad_only = api.get("/api/v1/interactions", params={"profile_id": dad}).json()
    assert all(
        "Brufen" not in (a.get("med_a_name", "") + a.get("med_b_name", ""))
        for a in dad_only["interactions"]
    )


def test_refill_update_is_audited(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    med_id = api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    }).json()["medication_id"]
    response = api.put(
        f"/api/v1/profiles/{profile_id}/medications/{med_id}/refill",
        json={"remaining_count": 12},
    )
    assert response.status_code == 200
    assert response.json()["remaining_count"] == 12
    stored = api.get(
        f"/api/v1/profiles/{profile_id}/medications/{med_id}/refill"
    ).json()
    assert stored["remaining_count"] == 12
    events = [e for e in _audit_events(api) if e["event"] == "refill.updated"]
    assert events
    assert events[-1]["subject_id"] == med_id


def test_dose_and_refill_routes_refused_without_consent(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    med_id = api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    }).json()["medication_id"]
    _clear_consent(api)
    _assert_consent_required(api.post("/api/v1/dose-events", json={
        "profile_id": profile_id, "med_id": med_id, "scheduled_date": "2026-12-28",
        "scheduled_time": "08:00", "status": "taken", "client_event_id": "no-consent",
    }))
    _assert_consent_required(api.get(f"/api/v1/profiles/{profile_id}/adherence"))
    _assert_consent_required(api.put(
        f"/api/v1/profiles/{profile_id}/medications/{med_id}/refill",
        json={"remaining_count": 3},
    ))


# ---------------------------------------------------------------------------
# Task 5: invite linking and caregiver fail-closed reads
# ---------------------------------------------------------------------------

def _approve_caregiver(api, caregiver_api) -> dict:
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    accepted = caregiver_api.post(f"/api/v1/invites/{invite['invite_id']}/accept")
    assert accepted.status_code == 200, accepted.text
    approved = api.post(f"/api/v1/invites/{invite['invite_id']}/approve")
    assert approved.status_code == 200, approved.text
    return invite


def test_pending_invite_cannot_read_patient_list(api, caregiver_api):
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    response = caregiver_api.get(f"/api/v1/households/{invite['household_id']}/patients")
    assert response.status_code in {403, 404}


def test_accepted_but_unapproved_invite_cannot_read_patient_list(api, caregiver_api):
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    caregiver_api.post(f"/api/v1/invites/{invite['invite_id']}/accept")
    response = caregiver_api.get(f"/api/v1/households/{invite['household_id']}/patients")
    assert response.status_code in {403, 404}


def test_family_add_rejects_pasted_fcm_token(api):
    response = api.post("/api/v1/family", json={"name": "Ravi", "fcm_token": "tok"})
    assert response.status_code in {400, 422}


def test_guessed_invite_id_returns_404(api):
    response = api.get("/api/v1/invites/not-a-real-invite")
    assert response.status_code == 404


def test_invite_id_is_unguessable(api):
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    assert invite["invite_id"]
    assert invite["invite_id"] != "not-a-real-invite"
    assert len(invite["invite_id"]) >= 22
    assert "fcm_token" not in invite


def test_revoked_membership_cannot_read(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    listed = caregiver_api.get(f"/api/v1/households/{invite['household_id']}/patients")
    assert listed.status_code == 200
    api.post(f"/api/v1/households/{invite['household_id']}/members/{caregiver_api.user_id}/revoke")
    response = caregiver_api.get(f"/api/v1/households/{invite['household_id']}/patients")
    assert response.status_code in {403, 404}


def test_caregiver_list_edit_without_grant_returns_403(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    med_id = api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    }).json()["medication_id"]
    response = caregiver_api.patch(
        f"/api/v1/households/{invite['household_id']}/patients/{api.user_id}/medications/{med_id}",
        json={"dosage": "500mg"},
    )
    assert response.status_code == 403
    meds = api.get(f"/api/v1/profiles/{profile_id}/medications").json()
    stored = next(m for m in meds["medications"] if m.get("id") == med_id or m.get("medication_id") == med_id)
    assert stored.get("dosage") == "650mg"


def test_caregiver_writes_for_the_patient_are_refused_while_tiers_are_open(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    hid = invite["household_id"]
    patient = api.user_id
    dose = caregiver_api.post(
        f"/api/v1/households/{hid}/patients/{patient}/dose-events",
        json={
            "profile_id": patient, "med_id": "m1", "scheduled_date": "2026-12-28",
            "scheduled_time": "08:00", "status": "taken", "client_event_id": "cg-dose",
        },
    )
    refill = caregiver_api.put(
        f"/api/v1/households/{hid}/patients/{patient}/medications/m1/refill",
        json={"remaining_count": 4},
    )
    sos = caregiver_api.post("/api/v1/sos/alert", json={
        "patient_name": "Dad", "household_id": hid, "patient_id": patient,
    })
    assert dose.status_code == 403
    assert refill.status_code == 403
    assert sos.status_code == 403


def test_caregiver_read_without_patient_caregiver_sharing_returns_403(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    hid = invite["household_id"]
    patient = api.user_id
    api.post("/api/v1/users/consent", json={
        "consent_version": "1.0", "accepted": True,
        "purposes": ["medication_review", "photo_storage", "sos_contacts"],
    })
    for path in (
        f"/api/v1/households/{hid}/patients/{patient}/medications",
        f"/api/v1/households/{hid}/patients/{patient}/schedule",
        f"/api/v1/households/{hid}/patients/{patient}/warnings",
        f"/api/v1/households/{hid}/patients/{patient}/adherence",
        f"/api/v1/households/{hid}/patients/{patient}/refills",
    ):
        response = caregiver_api.get(path)
        assert response.status_code == 403, path


def test_cross_account_read_of_unlinked_patient_returns_403(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    profile_id = api.post("/api/v1/profiles", json={"name": "Dependent"}).json()["profile_id"]
    response = caregiver_api.get(
        f"/api/v1/households/{invite['household_id']}/patients/{profile_id}/medications"
    )
    assert response.status_code == 403


def test_invite_accept_does_not_overwrite_approved_membership(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    second = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    response = caregiver_api.post(f"/api/v1/invites/{second['invite_id']}/accept")
    assert response.status_code == 409
    listed = caregiver_api.get(f"/api/v1/households/{invite['household_id']}/patients")
    assert listed.status_code == 200


def test_later_invite_accept_cannot_steal_approval(api, caregiver_api, other_api):
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    first = caregiver_api.post(f"/api/v1/invites/{invite['invite_id']}/accept")
    assert first.status_code == 200
    stolen = other_api.post(f"/api/v1/invites/{invite['invite_id']}/accept")
    assert stolen.status_code == 409
    approved = api.post(f"/api/v1/invites/{invite['invite_id']}/approve")
    assert approved.status_code == 200
    caregiver_read = caregiver_api.get(
        f"/api/v1/households/{invite['household_id']}/patients"
    )
    other_read = other_api.get(f"/api/v1/households/{invite['household_id']}/patients")
    assert caregiver_read.status_code == 200
    assert other_read.status_code in {403, 404}


def test_revoked_membership_cannot_be_restored_by_reapproving(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    api.post(
        f"/api/v1/households/{invite['household_id']}/members/{caregiver_api.user_id}/revoke"
    )
    restored = api.post(f"/api/v1/invites/{invite['invite_id']}/approve")
    assert restored.status_code == 409
    response = caregiver_api.get(f"/api/v1/households/{invite['household_id']}/patients")
    assert response.status_code in {403, 404}


def test_approved_patient_member_cannot_read_another_patients_records(
    api, other_api
):
    invite = api.post("/api/v1/invites", json={"role": "patient"}).json()
    accepted = other_api.post(f"/api/v1/invites/{invite['invite_id']}/accept")
    assert accepted.status_code == 200, accepted.text
    approved = api.post(f"/api/v1/invites/{invite['invite_id']}/approve")
    assert approved.status_code == 200, approved.text
    response = other_api.get(
        f"/api/v1/households/{invite['household_id']}/patients/{api.user_id}/medications"
    )
    assert response.status_code == 403


def test_caregiver_read_does_not_include_unlinked_dependent_profiles(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    own = api.post("/api/v1/profiles", json={"name": "Me"}).json()["profile_id"]
    dependent = api.post("/api/v1/profiles", json={"name": "Dependent"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": own, "brand_name": "Dolo 650", "dosage": "650mg",
    })
    api.post("/api/v1/medications/manual", json={
        "profile_id": dependent, "brand_name": "Brufen 400", "dosage": "400mg",
    })
    response = caregiver_api.get(
        f"/api/v1/households/{invite['household_id']}/patients/{api.user_id}/medications"
    )
    assert response.status_code == 403


def test_partial_settings_save_keeps_location_share(api):
    saved = api.post("/api/v1/users/settings", json={
        "sos_rate_limit_hours": 2, "location_share": True,
    })
    assert saved.status_code == 200
    assert saved.json()["location_share"] is True
    partial = api.post("/api/v1/users/settings", json={"sos_rate_limit_hours": 4})
    assert partial.status_code == 200
    assert partial.json()["location_share"] is True
    assert api.get("/api/v1/users/settings").json()["location_share"] is True


def test_dose_event_replay_keeps_a_single_stored_row(api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    body = {
        "profile_id": profile_id,
        "med_id": "m1",
        "scheduled_date": "2026-12-28",
        "scheduled_time": "08:00",
        "status": "taken",
        "client_event_id": "evt-unique-1",
    }
    first = api.post("/api/v1/dose-events", json=body).json()
    second = api.post("/api/v1/dose-events", json=body).json()
    assert first["event_id"] == second["event_id"]
    keyed = (
        api.store.collection("users").document(api.user_id)
        .collection("profiles").document(profile_id)
        .collection("dose_events").document("evt-unique-1").get()
    )
    assert keyed.exists
    stored = list(
        api.store.collection("users").document(api.user_id)
        .collection("profiles").document(profile_id)
        .collection("dose_events").stream()
    )
    matching = [
        doc for doc in stored
        if (doc.to_dict() or {}).get("client_event_id") == "evt-unique-1"
    ]
    assert len(matching) == 1


def test_caregiver_can_read_a_single_linked_profile(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    })
    response = caregiver_api.get(
        f"/api/v1/households/{invite['household_id']}/patients/{api.user_id}/medications"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["profiles"]) == 1
    meds = body["medications"][profile_id]
    assert any(m.get("brand_name") == "Dolo 650" for m in meds)


def test_export_includes_household_health_records(api, caregiver_api):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    med_id = api.post("/api/v1/medications/manual", json={
        "profile_id": profile_id, "brand_name": "Dolo 650", "dosage": "650mg",
    }).json()["medication_id"]
    api.post("/api/v1/dose-events", json={
        "profile_id": profile_id, "med_id": med_id, "scheduled_date": "2026-12-28",
        "scheduled_time": "08:00", "status": "taken", "client_event_id": "evt-export",
    })
    refill = api.put(
        f"/api/v1/profiles/{profile_id}/medications/{med_id}/refill",
        json={"remaining_count": 5},
    )
    assert refill.status_code == 200, refill.text
    _approve_caregiver(api, caregiver_api)
    api.post("/api/v1/sos/alert", json={"patient_name": "Dad"})
    body = api.get("/api/v1/users/export").json()
    assert body["dose_events"][profile_id]
    assert body["refills"][profile_id]
    assert body["sos_events"]
    assert body["household"]["members"]


def test_deletion_removes_household_links(api, caregiver_api):
    invite = _approve_caregiver(api, caregiver_api)
    hid = invite["household_id"]
    api.post("/api/v1/sos/alert", json={"patient_name": "Dad"})
    deleted = api.delete("/api/v1/users/data", params={"confirm": "DELETE_MY_DATA"})
    assert deleted.status_code == 200, deleted.text
    member = api.store.collection("households").document(hid) \
        .collection("members").document(api.user_id).get()
    caregiver = api.store.collection("households").document(hid) \
        .collection("members").document(caregiver_api.user_id).get()
    assert not member.exists
    assert (caregiver.to_dict() or {}).get("status") != "approved"
    leftover = caregiver_api.get(f"/api/v1/households/{hid}/patients")
    assert leftover.status_code in {403, 404}


def test_created_invites_can_be_listed_for_later_approval(api, caregiver_api):
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    listed = api.get("/api/v1/invites").json()
    ids = [row["invite_id"] for row in listed["invites"]]
    assert invite["invite_id"] in ids
    caregiver_api.post(f"/api/v1/invites/{invite['invite_id']}/accept")
    pending = api.get("/api/v1/invites").json()["invites"]
    match = next(row for row in pending if row["invite_id"] == invite["invite_id"])
    assert match["status"] == "accepted"


def test_sos_inbox_lists_only_the_callers_visible_events(api, caregiver_api, other_api):
    _approve_caregiver(api, caregiver_api)
    own = api.post("/api/v1/sos/alert", json={"patient_name": "Dad"}).json()["sos_id"]
    other_api.post("/api/v1/sos/alert", json={"patient_name": "Other"})
    inbox = caregiver_api.get("/api/v1/sos/inbox").json()
    ids = [row["sos_id"] for row in inbox["events"]]
    assert own in ids
    assert inbox["count"] == 1


def test_confirm_without_consent_does_not_create_a_ghost_profile(api):
    _clear_consent(api)
    response = api.post("/api/v1/medications/confirm", json={
        "profile_id": "ghost-profile",
        "medications": [{"brand_name": "Dolo 650"}],
    })
    _assert_consent_required(response)
    leftover = (
        api.store.collection("users").document(api.user_id)
        .collection("profiles").document("ghost-profile").get()
    )
    assert not leftover.exists


def test_sos_retry_with_the_same_client_event_id_is_idempotent(api):
    body = {"patient_name": "Dad", "client_event_id": "sos-retry-1"}
    first = api.post("/api/v1/sos/alert", json=body)
    second = api.post("/api/v1/sos/alert", json=body)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["sos_id"] == second.json()["sos_id"]
    stored = list(api.store.collection("sos_events").stream())
    assert len(stored) == 1


def test_caregiver_sos_without_patient_id_is_not_recorded_as_the_patients_sos(
    api, caregiver_api
):
    invite = _approve_caregiver(api, caregiver_api)
    response = caregiver_api.post("/api/v1/sos/alert", json={
        "patient_name": "Dad",
        "household_id": invite["household_id"],
    })
    assert response.status_code == 200, response.text
    sos_id = response.json()["sos_id"]
    stored = api.store.collection("sos_events").document(sos_id).get().to_dict() or {}
    assert stored.get("created_by") == caregiver_api.user_id
    assert stored.get("patient_id") == caregiver_api.user_id
    assert stored.get("patient_id") != api.user_id
    patient_inbox = api.get("/api/v1/sos/inbox").json()
    assert sos_id not in [row["sos_id"] for row in patient_inbox["events"]]


def test_sos_inbox_does_not_stream_the_unfiltered_event_collection(
    api, caregiver_api, monkeypatch
):
    import main

    _approve_caregiver(api, caregiver_api)
    api.post("/api/v1/sos/alert", json={"patient_name": "Dad"})
    other_calls = {"unfiltered": 0}
    original = main.db.collection

    def wrapped(name):
        col = original(name)
        if name != "sos_events":
            return col
        real_stream = col.stream

        def stream():
            other_calls["unfiltered"] += 1
            return real_stream()

        col.stream = stream
        return col

    monkeypatch.setattr(main.db, "collection", wrapped)
    response = caregiver_api.get("/api/v1/sos/inbox")
    assert response.status_code == 200
    assert other_calls["unfiltered"] == 0


def test_sos_retry_finishes_receipts_when_the_first_attempt_stopped(
    api, caregiver_api
):
    invite = _approve_caregiver(api, caregiver_api)
    hid = invite["household_id"]
    api.store.collection("sos_events").document("sos-partial").set({
        "sos_id": "sos-partial",
        "patient_id": api.user_id,
        "household_id": hid,
        "created_by": api.user_id,
        "created_at": "2026-12-28T00:00:00",
        "alert_id": "",
        "patient_name": "Dad",
        "location": None,
        "client_event_id": "sos-partial-1",
    })
    retry = api.post("/api/v1/sos/alert", json={
        "patient_name": "Dad",
        "client_event_id": "sos-partial-1",
    })
    assert retry.status_code == 200, retry.text
    assert retry.json()["sos_id"] == "sos-partial"
    stored = list(api.store.collection("sos_events").stream())
    assert len(stored) == 1
    receipt = (
        api.store.collection("sos_events").document("sos-partial")
        .collection("receipts").document(caregiver_api.user_id).get()
    )
    assert receipt.exists
    inbox = caregiver_api.get("/api/v1/sos/inbox").json()
    assert "sos-partial" in [row["sos_id"] for row in inbox["events"]]


def test_sos_retry_pings_a_caregiver_whose_receipt_already_exists(
    api, caregiver_api, monkeypatch
):
    invite = _approve_caregiver(api, caregiver_api)
    hid = invite["household_id"]
    caregiver_api.post("/api/v1/devices/register", json={
        "fcm_token": "caregiver-device-retry", "platform": "android",
    })
    api.store.collection("sos_events").document("sos-unsent").set({
        "sos_id": "sos-unsent",
        "patient_id": api.user_id,
        "household_id": hid,
        "created_by": api.user_id,
        "created_at": "2026-12-28T00:00:00",
        "alert_id": "",
        "patient_name": "Dad",
        "location": None,
        "client_event_id": "sos-unsent-1",
    })
    api.store.collection("sos_events").document("sos-unsent") \
        .collection("receipts").document(caregiver_api.user_id).set({
            "caregiver_uid": caregiver_api.user_id,
            "ping_attempted_at": "2026-12-28T00:00:00",
            "opened_at": None,
        })
    sent = []

    def _record_send(*args, **kwargs):
        sent.append(kwargs.get("sos_id") or (args[0] if args else None))
        return "message-id"

    import firebase_admin.messaging as messaging
    monkeypatch.setattr(messaging, "send", _record_send)

    retry = api.post("/api/v1/sos/alert", json={
        "patient_name": "Dad",
        "client_event_id": "sos-unsent-1",
    })
    assert retry.status_code == 200, retry.text
    assert sent, "retry must ping a caregiver whose first push never went out"
    stored = (
        api.store.collection("sos_events").document("sos-unsent").get().to_dict()
        or {}
    )
    assert stored.get("notify_finished") is True


def test_deletion_clears_invites_the_user_accepted(api, caregiver_api):
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    accepted = caregiver_api.post(f"/api/v1/invites/{invite['invite_id']}/accept")
    assert accepted.status_code == 200, accepted.text
    deleted = caregiver_api.delete(
        "/api/v1/users/data", params={"confirm": "DELETE_MY_DATA"}
    )
    assert deleted.status_code == 200, deleted.text
    leftover = api.store.collection("invites").document(invite["invite_id"]).get()
    data = leftover.to_dict() or {}
    assert data.get("accepted_by") != caregiver_api.user_id
    remaining_ids = [
        doc.id
        for doc in api.store.collection("invites").stream()
        if (doc.to_dict() or {}).get("accepted_by") == caregiver_api.user_id
    ]
    assert remaining_ids == []


def test_approval_does_not_recreate_a_deleted_membership(api, caregiver_api):
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    accepted = caregiver_api.post(f"/api/v1/invites/{invite['invite_id']}/accept")
    assert accepted.status_code == 200, accepted.text
    hid = invite["household_id"]
    api.store.collection("households").document(hid) \
        .collection("members").document(caregiver_api.user_id).delete()
    approved = api.post(f"/api/v1/invites/{invite['invite_id']}/approve")
    assert approved.status_code == 409, approved.text
    member = api.store.collection("households").document(hid) \
        .collection("members").document(caregiver_api.user_id).get()
    assert not member.exists


def test_current_household_matches_the_household_sos_uses(
    api, caregiver_api
):
    invite = api.post("/api/v1/invites", json={"role": "caregiver"}).json()
    accepted = caregiver_api.post(f"/api/v1/invites/{invite['invite_id']}/accept")
    assert accepted.status_code == 200, accepted.text
    approved = api.post(f"/api/v1/invites/{invite['invite_id']}/approve")
    assert approved.status_code == 200, approved.text
    created = caregiver_api.post("/api/v1/invites", json={"role": "caregiver"})
    assert created.status_code == 200, created.text
    current = caregiver_api.get("/api/v1/households/current")
    assert current.status_code == 200, current.text
    sos = caregiver_api.post("/api/v1/sos/alert", json={"patient_name": "Caregiver"})
    assert sos.status_code == 200, sos.text
    stored = (
        caregiver_api.store.collection("sos_events")
        .document(sos.json()["sos_id"]).get().to_dict() or {}
    )
    assert current.json()["household_id"] == stored.get("household_id")
    assert current.json()["household_id"] == created.json()["household_id"]


def test_household_list_includes_caregiver_membership_when_current_is_own_household(
    api, caregiver_api
):
    invite = _approve_caregiver(api, caregiver_api)
    created = caregiver_api.post("/api/v1/invites", json={"role": "caregiver"})
    assert created.status_code == 200, created.text
    current = caregiver_api.get("/api/v1/households/current")
    assert current.status_code == 200, current.text
    assert current.json()["household_id"] == created.json()["household_id"]
    listed = caregiver_api.get("/api/v1/households")
    assert listed.status_code == 200, listed.text
    rows = {
        row["household_id"]: row
        for row in listed.json()["households"]
    }
    caregiver_row = rows[invite["household_id"]]
    own_row = rows[created.json()["household_id"]]
    assert caregiver_row["role"] == "caregiver"
    assert caregiver_row["status"] == "approved"
    assert own_row["role"] == "patient"
    assert own_row["status"] == "approved"


def test_household_list_requires_caregiver_sharing_consent(api):
    _clear_consent(api)
    response = api.get("/api/v1/households")
    _assert_consent_required(response, scope="caregiver_sharing")


def test_sender_inbox_reports_caregiver_review_without_a_sender_receipt(
    api, caregiver_api
):
    _approve_caregiver(api, caregiver_api)
    sos_id = api.post("/api/v1/sos/alert", json={"patient_name": "Dad"}).json()["sos_id"]
    before = api.get("/api/v1/sos/inbox").json()
    sender_row = next(row for row in before["events"] if row["sos_id"] == sos_id)
    assert sender_row["has_receipt"] is False
    assert sender_row["opened_at"] is None
    assert sender_row["caregiver_opened_at"] is None
    opened = caregiver_api.post(f"/api/v1/sos/{sos_id}/open")
    assert opened.status_code == 200, opened.text
    after = api.get("/api/v1/sos/inbox").json()
    reviewed = next(row for row in after["events"] if row["sos_id"] == sos_id)
    assert reviewed["has_receipt"] is False
    assert reviewed["opened_at"] is None
    assert reviewed["caregiver_opened_at"]
    sender_open = api.post(f"/api/v1/sos/{sos_id}/open")
    assert sender_open.status_code == 200, sender_open.text
    caregiver_receipt = (
        api.store.collection("sos_events").document(sos_id)
        .collection("receipts").document(caregiver_api.user_id).get().to_dict()
        or {}
    )
    sender_receipt = (
        api.store.collection("sos_events").document(sos_id)
        .collection("receipts").document(api.user_id).get()
    )
    assert caregiver_receipt.get("opened_at")
    assert not sender_receipt.exists


def test_dose_event_replay_of_the_same_client_event_id_does_not_append(
    api,
):
    profile_id = api.post("/api/v1/profiles", json={"name": "Dad"}).json()["profile_id"]
    body = {
        "profile_id": profile_id,
        "med_id": "m1",
        "scheduled_date": "2026-12-28",
        "scheduled_time": "08:00",
        "status": "taken",
        "client_event_id": "slot-retry-1",
    }
    first = api.post("/api/v1/dose-events", json=body)
    second = api.post("/api/v1/dose-events", json=body)
    assert first.status_code == 200
    assert second.status_code == 200
    log = api.get(f"/api/v1/profiles/{profile_id}/adherence")
    assert log.status_code == 200, log.text
    events = [
        event for event in log.json()["events"]
        if event.get("client_event_id") == "slot-retry-1"
    ]
    assert len(events) == 1
