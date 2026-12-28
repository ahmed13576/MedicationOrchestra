"""
Medication Orchestra — FastAPI backend.

Auth: Firebase ID tokens (verified with firebase-admin). No API keys are used
for Google Cloud services; ADC supplies credentials in Cloud Run.

Design rules enforced here (see docs/ADVERSARIAL_REVIEW.md):
  * The service refuses to start if the clinical knowledge base is missing or
    too small. There is no degraded mode that answers "no interactions found"
    from an empty database.
  * Every response carries a `coverage` block, so a medication the engine could
    not identify can never be presented as checked-and-clear.
  * The API never returns a bare "safe". The client renders coverage and the
    worst unfixed finding together, always.
  * All clinical decisions come from the deterministic engine. The model only
    rephrases (services/explanation_service.py).
  * Health data access is written to an audit trail.
  * Per-user rate limits bound the cost of the vision and model calls.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sys
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from google.cloud import firestore
from pydantic import BaseModel, Field

from agents.agent_security import sanitize_text_input
from services import audit_service, consent_service, firestore_service, rate_limit
from services.auth_service import verify_firebase_token
from services.clinical_engine import build_schedule, check_household
from services.explanation_service import SUPPORTED_LANGUAGES, rewrite_findings
from services.image_service import UnsupportedImage, prepare_image
from services.medication_registry import KnowledgeBaseError, get_registry

PROJECT_ID = os.getenv("PROJECT_ID")
if not PROJECT_ID:
    raise RuntimeError(
        "PROJECT_ID is not set. Refusing to start: without it the service cannot "
        "reach Firestore or Vertex AI, and any answer it gave would be wrong."
    )


# ---------------------------------------------------------------------------
# Logging — JSON in production (Cloud Logging), readable in dev
# ---------------------------------------------------------------------------

class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        for key in ("user_id", "profile_id", "event"):
            value = getattr(record, key, None)
            if value:
                payload[key] = value
        return json.dumps(payload)


_dev_mode = os.getenv("DEV_MODE", "false").lower() == "true"
if _dev_mode:
    logging.basicConfig(level=logging.INFO)
else:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(_JsonFormatter())
    logging.root.setLevel(logging.INFO)
    logging.root.handlers = [_handler]

logger = logging.getLogger(__name__)

app = FastAPI(
    title="Medication Orchestra API",
    version="2.0.0",
    description=(
        "Household medication safety. Deterministic clinical checks with a "
        "pharmacist-auditable knowledge base; the language model only phrases "
        "explanations."
    ),
)

# ---------------------------------------------------------------------------
# CORS — explicit origins only. `allow_origins=["*"]` with credentials is both
# invalid per the CORS spec and an open door on a public, unauthenticated host.
# ---------------------------------------------------------------------------

_default_origins = "http://localhost:8080,http://localhost:3000"
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", _default_origins).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

db = firestore.Client(project=PROJECT_ID)


# ---------------------------------------------------------------------------
# Knowledge base — loaded at import; failure is fatal by design
# ---------------------------------------------------------------------------

try:
    REGISTRY = get_registry()
except KnowledgeBaseError as exc:  # pragma: no cover - startup guard
    logger.critical("Clinical knowledge base unavailable: %s", exc)
    raise RuntimeError(
        "Refusing to start without a clinical knowledge base. An empty or partial "
        "knowledge base produces false 'no interactions found' answers, which is the "
        "one failure mode this product must never have."
    ) from exc


def _guard(user_id: str, key: str) -> None:
    rate_limit.limiter.check(key, user_id)


def _stored_consent(user_id: str) -> dict:
    try:
        doc = _user_ref(user_id).get()
        return (doc.to_dict() or {}).get("consent") or {} if doc.exists else {}
    except Exception:
        # A read failure is never treated as consent.
        return {}


def _require_consent(user_id: str, scope: str) -> None:
    """Refuse the request unless this exact purpose has been agreed to.

    Checked before any health data is read, written or sent to a sub-processor.
    An account with no record is re-prompted, not grandfathered.
    """
    consent_service.require(_stored_consent(user_id), scope)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    """Liveness + knowledge-base readiness.

    Cloud Run health checks (and the deploy script) must fail when the KB is not
    loaded, so a bad build never receives traffic.
    """
    return {
        "status": "ok",
        "service": "medication-orchestra",
        "version": app.version,
        "decision_engine": "deterministic",
        "knowledge_base": REGISTRY.describe(),
        "review_status": REGISTRY.review_status,
        "model_calls_in_decision_path": 0,
    }


@app.get("/readyz")
async def readyz():
    counts = REGISTRY.describe()
    # Minimum thresholds, not merely "non-empty": a knowledge base with three
    # ingredients would pass a >0 check and still be clinically useless.
    kb_ok = counts["ingredients"] >= 50 and counts["interaction_rules"] >= 10
    checks = {
        "knowledge_base": kb_ok,
        "brand_table": counts["brand_presentations"] >= 20,
        "review_status": bool(REGISTRY.review_status),
    }
    ready = all(checks.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"ready": ready, "checks": checks, "knowledge_base": counts},
    )


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class ProfilePayload(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    avatar_color: str = Field(default="#1A73E8", max_length=16)
    age_band: str | None = Field(default=None, max_length=24)
    is_elderly: bool = True
    language: str = Field(default="en", max_length=12)


class AllergyPayload(BaseModel):
    """An allergy as the household recorded it - a belief, not a diagnosis."""
    label: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=300)
    ingredient_id: str = Field(default="", max_length=80)


class MealTimesPayload(BaseModel):
    """When this household actually eats. Never inferred, only stated."""
    breakfast: str = Field(default="", max_length=5)
    lunch: str = Field(default="", max_length=5)
    dinner: str = Field(default="", max_length=5)


class MedicationPayload(BaseModel):
    profile_id: str = Field(min_length=1, max_length=64)
    brand_name: str = Field(min_length=1, max_length=120)
    generic_name: str = Field(default="", max_length=200)
    dosage: str = Field(default="", max_length=80)
    frequency_raw: str = Field(default="", max_length=40)
    frequency_english: str = Field(default="", max_length=60)
    timing: list[str] = Field(default_factory=list, max_length=8)
    duration: str = Field(default="", max_length=60)
    instruction: str = Field(default="", max_length=200)
    notes: str = Field(default="", max_length=500)
    # fixed | taper | prn. Anything else falls back to fixed and is disclosed.
    schedule_kind: str = Field(default="", max_length=16)
    # before_food | after_food | with_food | empty_stomach. Anything else is
    # disclosed as unrecognised rather than guessed at.
    food_relation: str = Field(default="", max_length=24)
    taper_steps: list[dict] = Field(default_factory=list, max_length=12)


class ConfirmPayload(BaseModel):
    profile_id: str = Field(min_length=1, max_length=64)
    medications: list[dict] = Field(default_factory=list, max_length=50)
    consent_version: str = Field(default="", max_length=32)


class MedicationEditPayload(BaseModel):
    brand_name: str | None = Field(default=None, max_length=120)
    generic_name: str | None = Field(default=None, max_length=200)
    dosage: str | None = Field(default=None, max_length=80)
    frequency_raw: str | None = Field(default=None, max_length=40)
    frequency_english: str | None = Field(default=None, max_length=60)
    timing: list[str] | None = Field(default=None, max_length=8)
    instruction: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=500)
    status: str | None = Field(default=None, max_length=16)


class DevicePayload(BaseModel):
    fcm_token: str = Field(min_length=8, max_length=4096)
    platform: str = Field(default="android", max_length=16)


class FamilyMemberPayload(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    phone: str = Field(default="", max_length=20)
    fcm_token: str = Field(default="", max_length=4096)
    relationship: str = Field(default="", max_length=40)


class SosPayload(BaseModel):
    alert_id: str = Field(default="", max_length=200)
    patient_name: str = Field(default="", max_length=80)
    household_id: str = Field(default="", max_length=80)
    patient_id: str = Field(default="", max_length=80)
    location: dict | None = None
    client_event_id: str = Field(default="", max_length=80)


class DoseEventPayload(BaseModel):
    profile_id: str = Field(min_length=1, max_length=80)
    med_id: str = Field(min_length=1, max_length=80)
    scheduled_date: str = Field(min_length=10, max_length=10)
    scheduled_time: str = Field(min_length=4, max_length=5)
    status: str = Field(min_length=1, max_length=16)
    client_event_id: str = Field(min_length=1, max_length=80)


class RefillPayload(BaseModel):
    remaining_count: int = Field(ge=0, le=10000)


class SettingsPayload(BaseModel):
    sos_rate_limit_hours: int | None = Field(default=None, ge=1, le=24)
    language: str | None = Field(default=None, max_length=12)
    preferred_contact: str | None = Field(default=None, max_length=16)
    location_share: bool | None = None


class ConsentPayload(BaseModel):
    consent_version: str = Field(min_length=1, max_length=32)
    accepted: bool
    purposes: list[str] = Field(default_factory=list, max_length=10)
    #: For data about someone who is not the app user (a parent, a child):
    #: on whose authority this consent was given.
    authority_note: str = Field(default="", max_length=200)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _user_ref(user_id: str):
    return db.collection("users").document(user_id)


def _profile_ref(user_id: str, profile_id: str):
    return _user_ref(user_id).collection("profiles").document(profile_id)


def _medications_ref(user_id: str, profile_id: str):
    return _profile_ref(user_id, profile_id).collection("medications")


def _now() -> datetime:
    return datetime.now(UTC)


def _clean_fields(data: dict, allowed: set[str], max_len: int = 200) -> dict:
    """Sanitise every user-supplied string before it reaches Firestore or a prompt."""
    out = {}
    for key, value in data.items():
        if key not in allowed or value is None:
            continue
        if isinstance(value, str):
            cleaned = sanitize_text_input(value, max_length=max_len)
            out[key] = cleaned
        elif isinstance(value, list):
            out[key] = [
                sanitize_text_input(str(v), max_length=40) if isinstance(v, str) else v
                for v in value
            ][:8]
        else:
            out[key] = value
    return out


def _clean_taper_steps(raw: object) -> list[dict]:
    """Sanitise the stated steps of a reducing course.

    Only the stated steps are stored; nothing is filled in from a neighbour,
    because inventing a step the prescription did not state is a dosing error.
    """
    steps: list[dict] = []
    if not isinstance(raw, list):
        return steps
    for index, step in enumerate(raw[:12], start=1):
        if not isinstance(step, dict):
            continue
        steps.append({
            "step": index,
            "dose": sanitize_text_input(str(step.get("dose") or step.get("dosage") or ""),
                                        max_length=80),
            "duration": sanitize_text_input(str(step.get("duration") or ""), max_length=60),
            "timing": [
                sanitize_text_input(str(t), max_length=10)
                for t in (step.get("timing") or [])[:8] if t
            ],
            "instruction": sanitize_text_input(str(step.get("instruction") or ""),
                                               max_length=200),
        })
    return steps


def _resolve_for_storage(clean: dict) -> dict:
    """Attach the deterministic ingredient resolution to a medication record.

    Resolving at save time (rather than only at check time) means the medicines
    list, the coverage ledger and the interaction check all agree about what a
    brand actually contains, and the user sees the active ingredient immediately
    instead of after a round trip. The model is not involved: this is the
    registry's exact-match lookup.
    """
    resolution = REGISTRY.resolve_medication(clean.get("brand_name"), clean.get("generic_name"))
    if resolution.ingredients:
        names = [i["name"] for i in resolution.to_dict()["ingredients"]]
        if not (clean.get("generic_name") or "").strip():
            clean["generic_name"] = " + ".join(names)
        clean["ingredient_ids"] = [i.ingredient_id for i in resolution.ingredients]
        clean["resolved_by"] = resolution.resolved_by
        clean["resolution_confidence"] = resolution.confidence
    else:
        # Store the record, but mark it as not checked. The coverage ledger
        # reports it, so the app can never present it as safe.
        clean["resolution_confidence"] = "none"
        clean["unresolved_parts"] = list(resolution.unresolved)
    return clean


def _fetch_medications(user_id: str, profile_id: str | None = None) -> list[dict]:
    """Active medications for one profile, or for every profile when None."""
    profiles_ref = _user_ref(user_id).collection("profiles")
    target_profiles = (
        [profile_id] if profile_id and profile_id != "all"
        else [doc.id for doc in profiles_ref.stream()]
    )
    meds: list[dict] = []
    for pid in target_profiles:
        for doc in _medications_ref(user_id, pid).where("status", "==", "active").stream():
            data = doc.to_dict() or {}
            data["id"] = doc.id
            data["profile_id"] = pid
            data.setdefault("brand_name", "")
            data.setdefault("generic_name", "")
            meds.append(data)
    return meds


def _profile_names(user_id: str) -> dict[str, str]:
    try:
        return {
            doc.id: (doc.to_dict() or {}).get("name", "")
            for doc in _user_ref(user_id).collection("profiles").stream()
        }
    except Exception:
        return {}


def _meal_times(user_id: str, profile_id: str) -> dict:
    """Stated meal times for a profile, or nothing. Never a default."""
    try:
        doc = _profile_ref(user_id, profile_id).get()
        return (doc.to_dict() or {}).get("meal_times") or {} if doc.exists else {}
    except Exception:
        return {}


def _allergies_ref(user_id: str, profile_id: str):
    return _profile_ref(user_id, profile_id).collection("allergies")


def _profile_allergies(user_id: str, profile_id: str | None = None) -> dict[str, list[dict]]:
    """Recorded allergies per profile, for the deterministic check.

    A read failure returns nothing recorded, and the engine then reports the
    check as incomplete - it never means "no allergies".
    """
    out: dict[str, list[dict]] = {}
    try:
        ids = [profile_id] if profile_id else list(_profile_names(user_id))
        for pid in ids:
            entries = [
                {"id": doc.id, **(doc.to_dict() or {})}
                for doc in _allergies_ref(user_id, pid).stream()
            ]
            if entries:
                out[pid] = entries
    except Exception:
        return out
    return out


def _acknowledged_ids(user_id: str) -> set[str]:
    """Alert ids the user has already dismissed.

    The previous backend wrote these and never read them back, so every
    acknowledgement silently reverted on the next refresh.
    """
    try:
        return {
            doc.id
            for doc in _user_ref(user_id).collection("acknowledged_interactions").stream()
        }
    except Exception as exc:
        logger.warning("Could not read acknowledgements for %s: %s", user_id, exc)
        return set()


async def _run_check(
    user_id: str,
    profile_id: str | None,
    language: str = "en",
    persist_alerts: bool = True,
) -> dict:
    """Run the deterministic engine and prepare the API payload."""
    meds = _fetch_medications(user_id, profile_id)
    names = _profile_names(user_id)

    if not meds:
        return {
            "alerts": [],
            "unchecked": [],
            "coverage": {
                "medications_total": 0,
                "medications_fully_checked": 0,
                "medications_unchecked": 0,
                "coverage_percent": 0.0,
                "is_complete": False,
                "unmatched_allergies": [],
                "patients": [],
            },
            "unmatched_allergies": [],
            "critical_count": 0,
            "knowledge_base": REGISTRY.describe(),
            "review_status": REGISTRY.review_status,
            "explanation_language": language,
            "message": "No medications found. Scan or add your medicines first.",
        }

    result = check_household(
        meds, names, REGISTRY, _profile_allergies(user_id, profile_id)
    )

    acknowledged = _acknowledged_ids(user_id)
    for alert in result["alerts"]:
        alert["acknowledged"] = alert["id"] in acknowledged

    # Persist the current findings so SOS can reference a real, stable id
    # (the old implementation looked up ids the payload never contained).
    if persist_alerts:
        _persist_alerts(user_id, result["alerts"])

    # Phrase the most important findings in the user's language. Purely
    # cosmetic: severity, facts and citations are already fixed.
    top = [a for a in result["alerts"] if not a["acknowledged"]][:8]
    if top and language != "en":
        rewrites = await rewrite_findings(top, language=language)
        for alert in result["alerts"]:
            improved = rewrites.get(alert["id"])
            if improved:
                alert["title"] = improved["title"]
                alert["detail"] = improved["detail"]
                alert["explanation"] = improved["detail"]

    result["explanation_language"] = language
    result["model_calls_in_decision_path"] = 0
    return result


def _persist_alerts(user_id: str, alerts: list[dict]) -> None:
    try:
        batch = db.batch()
        col = _user_ref(user_id).collection("alerts")
        for alert in alerts:
            doc = col.document(alert["id"])
            batch.set(doc, {
                "alert": alert,
                "profile_id": alert.get("profile_id", ""),
                "severity": alert.get("severity", ""),
                "kind": alert.get("kind", ""),
                "generated_at": _now(),
            })
        batch.commit()
    except Exception as exc:
        logger.warning("Could not persist alerts for %s: %s", user_id, exc)


# ---------------------------------------------------------------------------
# Skill 2: medication scanning
# ---------------------------------------------------------------------------

@app.post("/api/v1/medications/scan")
async def scan_medication_image(
    request: Request,
    image: UploadFile = File(...),
    profile_id: str = Form(...),
    image_type: str = Form(default="auto"),
    language: str = Form(default="en"),
    user_id: str = Depends(verify_firebase_token),
):
    """Extract medications from a prescription or strip photo. Does not save."""
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _guard(user_id, "scan")
    if image_type not in ("auto", "prescription", "blister_pack"):
        raise HTTPException(400, "Invalid image_type. Use: auto, prescription, blister_pack.")
    if language not in SUPPORTED_LANGUAGES:
        language = "en"

    raw = await image.read()
    try:
        prepared = prepare_image(raw)
    except UnsupportedImage as exc:
        raise HTTPException(400, str(exc)) from exc

    from services.gemini_service import parse_medication_image

    try:
        medications, detected_type, requires_review = await parse_medication_image(
            prepared.data, image_type, mime_type=prepared.mime_type, language=language,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logger.error("scan failed for %s: %s", user_id, exc)
        raise HTTPException(
            503,
            "We could not read that prescription right now. Please try again in a "
            "moment - your previous medicines are unaffected.",
        ) from exc

    if not medications:
        raise HTTPException(
            422,
            "We could not find any medicine in that photo. Try again with more light, "
            "or add the medicine by hand.",
        )

    audit_service.record(
        user_id, audit_service.EVENT_SCAN, profile_id=profile_id,
        detail={"image_type": detected_type, "count": len(medications),
                "bytes": len(prepared.data), "notes": prepared.notes},
    )
    return {
        "medications": medications,
        "count": len(medications),
        "profile_id": profile_id,
        "detected_type": detected_type,
        "requires_review": requires_review,
        "image": {
            "width": prepared.width,
            "height": prepared.height,
            "size_kb": prepared.size_kb,
            "metadata_stripped": prepared.re_encoded,
            "notes": prepared.notes,
        },
    }


@app.post("/api/v1/medications/scan-blister")
async def scan_blister_pack(
    image: UploadFile = File(...),
    profile_id: str = Form(...),
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _guard(user_id, "scan")
    raw = await image.read()
    try:
        prepared = prepare_image(raw)
    except UnsupportedImage as exc:
        raise HTTPException(400, str(exc)) from exc

    from services.gemini_service import parse_blister_pack

    try:
        medications = await parse_blister_pack(prepared.data, mime_type=prepared.mime_type)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logger.error("blister scan failed for %s: %s", user_id, exc)
        raise HTTPException(
            503, "We could not read that strip right now. Please try again."
        ) from exc

    if not medications:
        raise HTTPException(422, "We could not find medicine information on that strip.")

    audit_service.record(
        user_id, audit_service.EVENT_SCAN, profile_id=profile_id,
        detail={"image_type": "blister_pack", "count": len(medications)},
    )
    return {
        "medications": medications,
        "count": len(medications),
        "profile_id": profile_id,
        "detected_type": "blister_pack",
    }


@app.post("/api/v1/medications/confirm")
async def confirm_medications(
    payload: ConfirmPayload,
    user_id: str = Depends(verify_firebase_token),
):
    """Save reviewed medications after the user confirms them."""
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _guard(user_id, "confirm")

    profile_ref = _profile_ref(user_id, payload.profile_id)
    # Firestore stream() only returns existing documents, so the profile document
    # must exist for its medications subcollection to be readable later.
    profile_ref.set({"profile_id": payload.profile_id, "updated_at": _now()}, merge=True)
    col = _medications_ref(user_id, payload.profile_id)
    saved_ids: list[str] = []
    for med in payload.medications[:50]:
        med_id = str(uuid.uuid4())
        clean = _clean_fields(
            {k: v for k, v in med.items() if not k.startswith("_")},
            {"brand_name", "generic_name", "dosage", "frequency_raw", "frequency_english",
             "timing", "duration", "condition", "instruction", "notes", "source_type",
             "total_tablets", "expiry_date", "batch_no", "manufacturer", "confidence",
             "schedule_kind", "food_relation"},
            max_len=200,
        )
        if not clean.get("brand_name"):
            continue
        clean = _resolve_for_storage(clean)
        steps = _clean_taper_steps(med.get("taper_steps"))
        if steps:
            clean["taper_steps"] = steps
        clean.update({
            "status": "active",
            "source": clean.get("source_type", "photo"),
            "created_at": _now(),
        })
        col.document(med_id).set(clean)
        saved_ids.append(med_id)

    firestore_service.touch_household_updated_at(user_id)
    audit_service.record(
        user_id, audit_service.EVENT_MEDICATION_CREATED, profile_id=payload.profile_id,
        detail={"count": len(saved_ids), "consent_version": payload.consent_version},
    )
    return {"saved": len(saved_ids), "medication_ids": saved_ids}


@app.post("/api/v1/medications/manual")
async def add_medication_manually(
    payload: MedicationPayload,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _guard(user_id, "confirm")
    med_id = str(uuid.uuid4())
    data = _clean_fields(payload.model_dump(), {
        "brand_name", "generic_name", "dosage", "frequency_raw", "frequency_english",
        "timing", "duration", "instruction", "notes", "schedule_kind",
        "food_relation",
    })
    data = _resolve_for_storage(data)
    steps = _clean_taper_steps(payload.taper_steps)
    if steps:
        data["taper_steps"] = steps
    data.update({"status": "active", "source": "manual", "source_type": "manual",
                 "created_at": _now()})

    _profile_ref(user_id, payload.profile_id).set(
        {"profile_id": payload.profile_id, "updated_at": _now()}, merge=True
    )
    _medications_ref(user_id, payload.profile_id).document(med_id).set(data)
    firestore_service.touch_household_updated_at(user_id)
    audit_service.record(
        user_id, audit_service.EVENT_MEDICATION_CREATED, profile_id=payload.profile_id,
        subject_id=med_id, detail={"source": "manual"},
    )
    return {"saved": True, "medication_id": med_id}


# ---------------------------------------------------------------------------
# Profiles & medication CRUD
# ---------------------------------------------------------------------------

@app.get("/api/v1/profiles")
async def list_profiles(user_id: str = Depends(verify_firebase_token)):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    profiles = await firestore_service.get_profiles(user_id)
    return {"profiles": profiles, "count": len(profiles)}


@app.post("/api/v1/profiles")
async def create_profile(
    payload: ProfilePayload,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    profile_id = str(uuid.uuid4())
    _profile_ref(user_id, profile_id).set({
        "profile_id": profile_id,
        "name": sanitize_text_input(payload.name, max_length=80),
        "avatar_color": payload.avatar_color,
        "age_band": payload.age_band or "",
        "is_elderly": payload.is_elderly,
        "language": payload.language if payload.language in SUPPORTED_LANGUAGES else "en",
        "created_at": _now(),
    })
    audit_service.record(user_id, audit_service.EVENT_MEDICATION_CREATED,
                         profile_id=profile_id, detail={"action": "profile_created"})
    return {"profile_id": profile_id, "name": payload.name}


@app.delete("/api/v1/profiles/{profile_id}")
async def remove_profile(
    profile_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    await firestore_service.delete_profile(user_id, profile_id)
    audit_service.record(user_id, audit_service.EVENT_DELETION, profile_id=profile_id,
                         detail={"action": "profile_deleted"})
    return {"deleted": profile_id}


@app.post("/api/v1/profiles/{profile_id}/meal-times")
async def set_meal_times(
    profile_id: str,
    payload: MealTimesPayload,
    user_id: str = Depends(verify_firebase_token),
):
    """Record when this household eats, so meal instructions can be honoured.

    Without this the scheduler reports a meal instruction as unmet; it never
    assumes a breakfast time.
    """
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    if not _profile_ref(user_id, profile_id).get().exists:
        raise HTTPException(404, "Profile not found")
    meals = {
        k: v for k, v in payload.model_dump().items()
        if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(v or "").strip())
    }
    _profile_ref(user_id, profile_id).set({"meal_times": meals}, merge=True)
    audit_service.record(user_id, audit_service.EVENT_MEDICATION_UPDATED,
                         profile_id=profile_id, detail={"action": "meal_times_set"})
    return {"profile_id": profile_id, "meal_times": meals}


@app.get("/api/v1/profiles/{profile_id}/allergies")
async def list_allergies(
    profile_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    entries = _profile_allergies(user_id, profile_id).get(profile_id, [])
    return {"allergies": entries, "count": len(entries)}


@app.post("/api/v1/profiles/{profile_id}/allergies")
async def record_allergy(
    profile_id: str,
    payload: AllergyPayload,
    user_id: str = Depends(verify_firebase_token),
):
    """Record an allergy against a profile.

    Stored with who recorded it and when, because it is the household's own
    record. The engine phrases every alert as "you recorded", never as fact.
    """
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    if not _profile_ref(user_id, profile_id).get().exists:
        raise HTTPException(404, "Profile not found")
    allergy_id = str(uuid.uuid4())
    entry = {
        "id": allergy_id,
        "label": sanitize_text_input(payload.label, max_length=120),
        "note": sanitize_text_input(payload.note, max_length=300),
        "ingredient_id": sanitize_text_input(payload.ingredient_id, max_length=80).lower(),
        "recorded_by": user_id,
        "recorded_at": _now().isoformat(),
    }
    _allergies_ref(user_id, profile_id).document(allergy_id).set(entry)
    audit_service.record(user_id, audit_service.EVENT_MEDICATION_UPDATED,
                         profile_id=profile_id, detail={"action": "allergy_recorded"})
    return {"allergy": entry}


@app.delete("/api/v1/profiles/{profile_id}/allergies/{allergy_id}")
async def remove_allergy(
    profile_id: str,
    allergy_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _allergies_ref(user_id, profile_id).document(allergy_id).delete()
    audit_service.record(user_id, audit_service.EVENT_DELETION, profile_id=profile_id,
                         detail={"action": "allergy_removed"})
    return {"deleted": allergy_id}


@app.get("/api/v1/profiles/{profile_id}/medications")
async def list_medications(
    profile_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    meds = await firestore_service.get_medications_for_profile(user_id, profile_id)
    for item in meds:
        resolution = REGISTRY.resolve_medication(item.get("brand_name"), item.get("generic_name"))
        item["ingredients"] = resolution.to_dict()["ingredients"]
        item["resolution"] = {
            "resolved_by": resolution.resolved_by,
            "confidence": resolution.confidence,
            "unresolved": resolution.unresolved,
            "unrecognised_labels": resolution.unrecognised_labels,
        }
    return {"medications": meds, "count": len(meds)}


@app.patch("/api/v1/profiles/{profile_id}/medications/{med_id}")
async def edit_medication(
    profile_id: str,
    med_id: str,
    payload: MedicationEditPayload,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    allowed = {"brand_name", "generic_name", "dosage", "frequency_raw",
               "frequency_english", "timing", "instruction", "notes", "status"}
    updates = _clean_fields(payload.model_dump(exclude_none=True), allowed)
    if not updates:
        raise HTTPException(400, "No valid fields to update.")
    await firestore_service.update_medication(user_id, profile_id, med_id, updates)
    audit_service.record(user_id, audit_service.EVENT_MEDICATION_UPDATED,
                         profile_id=profile_id, subject_id=med_id,
                         detail={"fields": sorted(updates)})
    return {"updated": med_id}


@app.post("/api/v1/profiles/{profile_id}/medications/{med_id}/confirm-identity")
async def confirm_medication_identity(
    profile_id: str,
    med_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    """Record that a person checked this medicine and says the identity is right.

    A medicine read with low confidence is kept out of the timetable until this
    is recorded. The confirmation is evidence about the *human act* only - it is
    stored against the record with who and when, and never treated as evidence
    about the drug itself.
    """
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _guard(user_id, "confirm")
    await firestore_service.update_medication(user_id, profile_id, med_id, {
        "identity_confirmed": True,
        "identity_confirmed_at": _now(),
        "identity_confirmed_by": user_id,
    })
    audit_service.record(
        user_id, audit_service.EVENT_MEDICATION_UPDATED, profile_id=profile_id,
        subject_id=med_id, detail={"action": "identity_confirmed"},
    )
    return {"confirmed": med_id}


@app.delete("/api/v1/profiles/{profile_id}/medications/{med_id}")
async def remove_medication(
    profile_id: str,
    med_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    await firestore_service.delete_medication(user_id, profile_id, med_id)
    firestore_service.touch_household_updated_at(user_id)
    audit_service.record(user_id, audit_service.EVENT_MEDICATION_DELETED,
                         profile_id=profile_id, subject_id=med_id)
    return {"deleted": med_id}


# ---------------------------------------------------------------------------
# Interaction checking
# ---------------------------------------------------------------------------

@app.get("/api/v1/interactions")
async def get_interactions(
    profile_id: str = Query(default="all", max_length=64),
    language: str = Query(default="en", max_length=12),
    user_id: str = Depends(verify_firebase_token),
):
    """Run the deterministic check.

    `profile_id` is honoured: "all" checks each patient independently and never
    pairs two people's medicines. The client's on-device cache is keyed the same
    way, so the two layers finally agree.
    """
    _guard(user_id, "interactions")
    if profile_id != "all":
        profile = _profile_ref(user_id, profile_id).get()
        if not profile.exists:
            raise HTTPException(404, "Profile not found")

    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    result = await _run_check(user_id, None if profile_id == "all" else profile_id, language)
    audit_service.record(
        user_id, audit_service.EVENT_INTERACTION_CHECK,
        profile_id=profile_id, detail={
            "alerts": len(result["alerts"]),
            "critical": result["critical_count"],
            "coverage": result["coverage"]["coverage_percent"],
        },
    )
    return {
        "interactions": result["alerts"],
        "count": len(result["alerts"]),
        "critical_count": result["critical_count"],
        "unchecked": result["unchecked"],
        "unmatched_allergies": result.get("unmatched_allergies", []),
        "coverage": result["coverage"],
        "knowledge_base": result["knowledge_base"],
        "review_status": result["review_status"],
        "explanation_language": result["explanation_language"],
        "profile_id": profile_id,
        "user_id": user_id,
        "decision_engine": "deterministic",
        "model_calls_in_decision_path": result.get("model_calls_in_decision_path", 0),
        **({"message": result["message"]} if "message" in result else {}),
    }


@app.post("/api/v1/interactions/{alert_id}/acknowledge")
async def acknowledge_interaction(
    alert_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    """Acknowledge (dismiss) an alert. The acknowledgement now persists and is
    merged back into every subsequent check response."""
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    if len(alert_id) > 200 or "/" in alert_id:
        raise HTTPException(400, "Invalid alert id")
    _user_ref(user_id).collection("acknowledged_interactions").document(alert_id).set({
        "acknowledged_at": _now(),
        "interaction_id": alert_id,
    })
    audit_service.record(user_id, audit_service.EVENT_ALERT_ACKNOWLEDGED,
                         subject_id=alert_id)
    return {"status": "acknowledged", "interaction_id": alert_id}


@app.delete("/api/v1/interactions/{alert_id}/acknowledge")
async def unacknowledge_interaction(
    alert_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    if len(alert_id) > 200 or "/" in alert_id:
        raise HTTPException(400, "Invalid alert id")
    _user_ref(user_id).collection("acknowledged_interactions").document(alert_id).delete()
    return {"status": "unacknowledged", "interaction_id": alert_id}


# ---------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------

@app.post("/api/v1/devices/register")
async def register_device(
    payload: DevicePayload,
    user_id: str = Depends(verify_firebase_token),
):
    token = payload.fcm_token.strip()
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    _user_ref(user_id).collection("devices").document(token_hash).set({
        "token": token,
        "platform": payload.platform,
        "updated_at": _now(),
    }, merge=True)
    # Indexed lookup so notifications never need a collection-group scan across
    # every user's devices (which is both slow and a tenancy boundary violation).
    db.collection("device_index").document(token_hash).set({
        "user_id": user_id,
        "platform": payload.platform,
        "updated_at": _now(),
    }, merge=True)
    audit_service.record(user_id, audit_service.EVENT_DEVICE_REGISTERED,
                         detail={"platform": payload.platform})
    return {"registered": True}


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------

@app.post("/api/v1/schedule/generate")
async def generate_schedule_endpoint(
    profile_id: str = Query(default="all", max_length=64),
    language: str = Query(default="en", max_length=12),
    user_id: str = Depends(verify_firebase_token),
):
    """Generate verified daily schedules - one per patient, deterministically."""
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _guard(user_id, "schedule")
    meds = _fetch_medications(user_id, None if profile_id == "all" else profile_id)
    if not meds:
        return {
            "schedules": [], "schedule": None, "coverage": None,
            "message": "No medications found. Scan or add your medicines first.",
        }

    names = _profile_names(user_id)
    check = check_household(meds, names, REGISTRY, _profile_allergies(user_id, profile_id))
    _persist_alerts(user_id, check["alerts"])

    schedules = []
    for pid in sorted({m["profile_id"] for m in meds}):
        patient_meds = [m for m in meds if m["profile_id"] == pid]
        schedule = build_schedule(
            patient_meds, check["alerts"], pid, REGISTRY, _meal_times(user_id, pid)
        )
        schedule["patient_name"] = names.get(pid, "")
        _user_ref(user_id).collection("schedules").document(f"{pid}_{_today()}").set({
            **schedule, "generated_at": _now(), "date": _today(),
        })
        schedules.append(schedule)

    audit_service.record(
        user_id, audit_service.EVENT_SCHEDULE_GENERATED, profile_id=profile_id,
        detail={
            "statuses": [s["schedule_status"] for s in schedules],
            "coverage": check["coverage"]["coverage_percent"],
        },
    )
    return {
        "schedules": schedules,
        "schedule": schedules[0] if len(schedules) == 1 else None,
        "interactions": check["alerts"],
        "interaction_count": len(check["alerts"]),
        "critical_count": check["critical_count"],
        "unchecked": check["unchecked"],
        "coverage": check["coverage"],
        "knowledge_base": check["knowledge_base"],
        "review_status": check["review_status"],
        "model_calls_in_decision_path": 0,
    }


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


# ---------------------------------------------------------------------------
# Family & SOS
# ---------------------------------------------------------------------------

@app.get("/api/v1/family")
async def list_family_members(user_id: str = Depends(verify_firebase_token)):
    _require_consent(user_id, consent_service.SCOPE_CAREGIVER_SHARING)
    members = await firestore_service.get_family_members(user_id)
    for member in members:
        token = member.get("fcm_token") or ""
        member["has_device"] = bool(token)
        member["fcm_token"] = (token[:6] + "...") if token else ""
    return {"members": members}


@app.post("/api/v1/family")
async def add_family_member(
    payload: FamilyMemberPayload,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_CAREGIVER_SHARING)
    if payload.fcm_token.strip():
        raise HTTPException(
            422,
            "Family linking uses an invite. Register each device through "
            "POST /api/v1/devices/register. Do not paste an FCM token.",
        )
    member_id = await firestore_service.add_family_member(
        user_id,
        sanitize_text_input(payload.name, max_length=80),
        "",
        phone=sanitize_text_input(payload.phone, max_length=20),
        relationship=sanitize_text_input(payload.relationship, max_length=40),
    )
    audit_service.record(user_id, audit_service.EVENT_FAMILY_CHANGED,
                         subject_id=member_id, detail={"action": "added"})
    return {
        "member_id": member_id,
        "name": payload.name,
        "has_device": bool(payload.fcm_token.strip()),
        "note": (
            "" if payload.fcm_token.strip()
            else "No device linked yet. This contact will be skipped when you send an "
                 "SOS until they install the app and accept your invite."
        ),
    }


@app.delete("/api/v1/family/{member_id}")
async def remove_family_member(
    member_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_CAREGIVER_SHARING)
    await firestore_service.delete_family_member(user_id, member_id)
    audit_service.record(user_id, audit_service.EVENT_FAMILY_CHANGED,
                         subject_id=member_id, detail={"action": "removed"})
    return {"deleted": member_id}


@app.post("/api/v1/sos/alert")
async def trigger_sos_alert(
    payload: SosPayload,
    user_id: str = Depends(verify_firebase_token),
):
    """Store an SOS inbox row, then ping approved linked caregivers.

    The inbox row is the record. An FCM send is not proof of delivery, and a
    missing caregiver does not drop the row.
    """
    _require_consent(user_id, consent_service.SCOPE_SOS_CONTACTS)
    if payload.patient_id and payload.patient_id != user_id:
        raise HTTPException(
            403, "A caregiver cannot trigger SOS for the patient until write tiers are decided."
        )
    _guard(user_id, "sos")
    _guard(user_id, "sos_outbound")

    alert = {}
    if payload.alert_id:
        alert_doc = _user_ref(user_id).collection("alerts").document(payload.alert_id).get()
        if alert_doc.exists:
            alert = (alert_doc.to_dict() or {}).get("alert", {})

    settings = (_user_ref(user_id).get().to_dict() or {})
    if payload.client_event_id:
        existing = list(
            db.collection("sos_events")
            .where("created_by", "==", user_id)
            .where("client_event_id", "==", payload.client_event_id)
            .stream()
        )
        if existing:
            stored = existing[0].to_dict() or {}
            sos_id = stored.get("sos_id") or existing[0].id
            if not stored.get("notify_finished"):
                stored = _finish_sos_notifications(
                    sos_id=sos_id,
                    user_id=user_id,
                    household_id=stored.get("household_id") or "",
                    patient_name=stored.get("patient_name") or payload.patient_name,
                    alert_id=stored.get("alert_id") or payload.alert_id or "",
                    alert=alert,
                )
            return {
                "sos_id": sos_id,
                "alert_id": stored.get("alert_id") or "",
                "location": stored.get("location"),
                "linked_caregivers": stored.get("linked_caregivers", 0),
                "skipped": stored.get("skipped") or [],
                "message": stored.get("message") or "SOS recorded.",
            }
    location_share = bool(settings.get("location_share"))
    household_id = _patient_household_id(user_id)
    if household_id:
        patient_doc = _household_patient_ref(household_id, user_id).get()
        if patient_doc.exists:
            location_share = bool((patient_doc.to_dict() or {}).get("location_share"))

    stored_location = None
    if location_share and isinstance(payload.location, dict):
        stored_location = {
            "lat": payload.location.get("lat"),
            "lng": payload.location.get("lng"),
        }

    sos_id = str(uuid.uuid4())
    now = _now()
    db.collection("sos_events").document(sos_id).set({
        "sos_id": sos_id,
        "patient_id": user_id,
        "household_id": household_id,
        "created_by": user_id,
        "created_at": now.isoformat(),
        "alert_id": payload.alert_id or "",
        "patient_name": sanitize_text_input(payload.patient_name, max_length=80),
        "location": stored_location,
        "client_event_id": payload.client_event_id or "",
    })

    finished = _finish_sos_notifications(
        sos_id=sos_id,
        user_id=user_id,
        household_id=household_id,
        patient_name=payload.patient_name,
        alert_id=payload.alert_id or "",
        alert=alert,
    )
    return {
        "sos_id": sos_id,
        "alert_id": payload.alert_id or "",
        "location": stored_location,
        "linked_caregivers": finished.get("linked_caregivers", 0),
        "skipped": finished.get("skipped") or [],
        "message": finished.get("message") or "SOS recorded.",
    }


def _finish_sos_notifications(
    *,
    sos_id: str,
    user_id: str,
    household_id: str,
    patient_name: str,
    alert_id: str,
    alert: dict,
) -> dict:
    """Write missing receipts and attempt FCM. Safe to call again on retry."""
    caregivers = _approved_caregivers(household_id, user_id)
    from services.notification_service import send_sos_alert

    now = _now()
    recipients = []
    skipped = []
    sos_ref = db.collection("sos_events").document(sos_id)
    for caregiver_uid in caregivers:
        receipt_ref = sos_ref.collection("receipts").document(caregiver_uid)
        tokens = _device_tokens_for(caregiver_uid)
        if not receipt_ref.get().exists:
            receipt_ref.set({
                "caregiver_uid": caregiver_uid,
                "ping_attempted_at": now.isoformat(),
                "opened_at": None,
            })
        if not tokens:
            skipped.append({"member_id": caregiver_uid, "reason": "no_device_linked"})
            continue
        # A receipt is the inbox row, not proof the push was attempted.
        # Retry while notify_finished is false must still ping this caregiver.
        for token in tokens:
            recipients.append({
                "token": token, "name": caregiver_uid, "member_id": caregiver_uid,
            })

    if recipients:
        send_sos_alert(
            recipients=recipients,
            patient_name=sanitize_text_input(patient_name, max_length=80)
            or (alert.get("patient_name") or "A family member"),
            drug_a=alert.get("med_a_name", ""),
            drug_b=alert.get("med_b_name", ""),
            severity=alert.get("severity", "major"),
            explanation=alert.get("detail", "") or alert.get("explanation", ""),
            interaction_id=alert_id or sos_id,
            sos_id=sos_id,
        )

    audit_service.record(
        user_id, audit_service.EVENT_SOS_SENT, subject_id=sos_id,
        detail={"caregivers": len(caregivers), "pings_attempted": len(recipients),
                "skipped": len(skipped)},
    )
    if not caregivers:
        message = "SOS recorded. No caregiver is linked."
    else:
        message = (
            f"SOS recorded for {len(caregivers)} linked caregiver(s). "
            "Open the inbox to confirm a caregiver has seen it."
        )
    finished = {
        "linked_caregivers": len(caregivers),
        "skipped": skipped,
        "message": message,
        "notify_finished": True,
    }
    sos_ref.set(finished, merge=True)
    stored = sos_ref.get().to_dict() or {}
    stored.update(finished)
    return stored


def _approved_caregivers(household_id: str, patient_uid: str) -> list[str]:
    if not household_id or not _household_ref(household_id).get().exists:
        return []
    out = []
    for doc in _household_ref(household_id).collection("members").stream():
        data = doc.to_dict() or {}
        uid = data.get("uid") or doc.id
        if uid == patient_uid:
            continue
        if data.get("status") == "approved" and data.get("role") == "caregiver":
            out.append(uid)
    return out


def _device_tokens_for(uid: str) -> list[str]:
    tokens = []
    for doc in _user_ref(uid).collection("devices").stream():
        token = ((doc.to_dict() or {}).get("token") or "").strip()
        if token:
            tokens.append(token)
    return tokens


def _sos_visible_to(sos_id: str, uid: str) -> dict:
    doc = db.collection("sos_events").document(sos_id).get()
    if not doc.exists:
        raise HTTPException(404, "That SOS is not on file.")
    data = doc.to_dict() or {}
    if data.get("created_by") == uid or data.get("patient_id") == uid:
        return data
    receipt = (
        db.collection("sos_events").document(sos_id)
        .collection("receipts").document(uid).get()
    )
    if receipt.exists:
        household_id = data.get("household_id") or ""
        if household_id and _member_status(household_id, uid) == "approved":
            return data
    raise HTTPException(404, "That SOS is not on file.")


def _user_household_ids(uid: str) -> list[str]:
    data = _user_ref(uid).get().to_dict() or {}
    ids = [hid for hid in (data.get("household_ids") or []) if hid]
    current = data.get("household_id") or ""
    if current and current not in ids:
        ids.append(current)
    return ids


def _active_household_id(uid: str) -> str:
    """Household used for SOS and the family screen.

    Dual membership stays an open decision. Prefer the stored household_id
    when that membership is approved. If it is unset and exactly one approved
    household exists, use that one. If several approved households exist and
    none is stored as current, fail closed rather than picking the first.
    """
    data = _user_ref(uid).get().to_dict() or {}
    current = data.get("household_id") or ""
    if current and _member_status(current, uid) == "approved":
        return current
    approved = [
        hid for hid in _user_household_ids(uid)
        if _member_status(hid, uid) == "approved"
    ]
    if len(approved) == 1:
        return approved[0]
    return ""


def _patient_household_id(uid: str) -> str:
    """Household whose caregivers receive this account's own SOS.

    A caregiver membership is not used here: that would file the caregiver's
    SOS under the patient's household. Dual membership stays undecided, so
    more than one approved patient household with no stored household_id
    fails closed.
    """
    data = _user_ref(uid).get().to_dict() or {}
    current = data.get("household_id") or ""
    if (
        current
        and _member_status(current, uid) == "approved"
        and _member_role(current, uid) == "patient"
    ):
        return current
    approved = [
        hid for hid in _user_household_ids(uid)
        if _member_status(hid, uid) == "approved" and _member_role(hid, uid) == "patient"
    ]
    if len(approved) == 1:
        return approved[0]
    return ""


def _remember_household(uid: str, household_id: str) -> None:
    ids = _user_household_ids(uid)
    if household_id not in ids:
        ids.append(household_id)
    _user_ref(uid).set({"household_ids": ids}, merge=True)


def _caregiver_opened_at(sos_id: str, household_id: str, patient_id: str) -> str | None:
    """Earliest approved-caregiver open time for this SOS, or None.

    The sender's inbox must not treat the sender's own receipt as caregiver
    review. Only receipts that belong to an approved caregiver in the SOS
    household count.
    """
    if not household_id:
        return None
    opened: list[str] = []
    receipts = (
        db.collection("sos_events").document(sos_id).collection("receipts").stream()
    )
    for doc in receipts:
        uid = doc.id
        if not uid or uid == patient_id:
            continue
        if _member_status(household_id, uid) != "approved":
            continue
        if _member_role(household_id, uid) != "caregiver":
            continue
        stamp = (doc.to_dict() or {}).get("opened_at")
        if stamp:
            opened.append(str(stamp))
    if not opened:
        return None
    opened.sort()
    return opened[0]


def _sos_inbox_candidates(uid: str) -> dict:
    found = {}
    for doc in db.collection("sos_events").where("created_by", "==", uid).stream():
        found[doc.id] = doc
    for doc in db.collection("sos_events").where("patient_id", "==", uid).stream():
        found[doc.id] = doc
    for household_id in _user_household_ids(uid):
        if _member_status(household_id, uid) != "approved":
            continue
        for doc in db.collection("sos_events").where("household_id", "==", household_id).stream():
            found[doc.id] = doc
    return found


@app.get("/api/v1/sos/inbox")
async def list_sos_inbox(user_id: str = Depends(verify_firebase_token)):
    _require_consent(user_id, consent_service.SCOPE_SOS_CONTACTS)
    rows = []
    for doc in _sos_inbox_candidates(user_id).values():
        data = doc.to_dict() or {}
        sos_id = data.get("sos_id") or doc.id
        try:
            _sos_visible_to(sos_id, user_id)
        except HTTPException:
            continue
        receipt = (
            db.collection("sos_events").document(sos_id)
            .collection("receipts").document(user_id).get()
        )
        household_id = str(data.get("household_id") or "")
        patient_id = str(data.get("patient_id") or "")
        rows.append({
            "sos_id": sos_id,
            "patient_id": data.get("patient_id"),
            "created_at": data.get("created_at"),
            "location": data.get("location"),
            "opened_at": (receipt.to_dict() or {}).get("opened_at") if receipt.exists else None,
            "has_receipt": receipt.exists,
            "caregiver_opened_at": _caregiver_opened_at(sos_id, household_id, patient_id),
        })
    return {"events": rows, "count": len(rows)}


@app.post("/api/v1/sos/{sos_id}/open")
async def open_sos_inbox_row(
    sos_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_SOS_CONTACTS)
    data = _sos_visible_to(sos_id, user_id)
    opened_at = _now().isoformat()
    receipt_ref = (
        db.collection("sos_events").document(sos_id)
        .collection("receipts").document(user_id)
    )
    if receipt_ref.get().exists:
        receipt_ref.set({"opened_at": opened_at}, merge=True)
    audit_service.record(
        user_id, audit_service.EVENT_SOS_OPENED, subject_id=sos_id,
        detail={"patient_id": data.get("patient_id")},
    )
    return {"sos_id": sos_id, "opened_at": opened_at}


# ---------------------------------------------------------------------------
# Household invites and caregiver reads
# ---------------------------------------------------------------------------

class InvitePayload(BaseModel):
    role: str = Field(default="caregiver", max_length=16)


def _household_ref(household_id: str):
    return db.collection("households").document(household_id)


def _invite_ref(invite_id: str):
    return db.collection("invites").document(invite_id)


def _member_ref(household_id: str, uid: str):
    return _household_ref(household_id).collection("members").document(uid)


def _household_patient_ref(household_id: str, patient_id: str):
    return _household_ref(household_id).collection("patients").document(patient_id)


def _ensure_household(user_id: str) -> str:
    """Return this account's household, creating one the signer belongs to.

    Creator role stays an open decision: the signer is stored as created_by
    and as a linked patient, without a product rule about who may create.
    """
    user_doc = _user_ref(user_id).get()
    existing = (user_doc.to_dict() or {}).get("household_id") if user_doc.exists else None
    if existing and _household_ref(existing).get().exists:
        return existing
    household_id = str(uuid.uuid4())
    _household_ref(household_id).set({
        "household_id": household_id,
        "created_by": user_id,
        "created_at": _now().isoformat(),
    })
    _member_ref(household_id, user_id).set({
        "uid": user_id,
        "role": "patient",
        "status": "approved",
    })
    _household_patient_ref(household_id, user_id).set({
        "patient_id": user_id,
        "linked_uid": user_id,
        "display_name": "",
        "location_share": False,
    })
    _user_ref(user_id).set({"household_id": household_id}, merge=True)
    _remember_household(user_id, household_id)
    return household_id


def _member_status(household_id: str, uid: str) -> str:
    doc = _member_ref(household_id, uid).get()
    if not doc.exists:
        return ""
    return str((doc.to_dict() or {}).get("status") or "")


def _require_approved_member(household_id: str, uid: str) -> dict:
    household = _household_ref(household_id).get()
    if not household.exists:
        raise HTTPException(404, "That household is not on file.")
    status = _member_status(household_id, uid)
    if status != "approved":
        raise HTTPException(403, "This invite is not approved.")
    return household.to_dict() or {}


def _linked_patient_uid(household_id: str, patient_id: str) -> str:
    doc = _household_patient_ref(household_id, patient_id).get()
    if not doc.exists:
        # A profile id with no linked login is a dependent record. Cross-account
        # reads stay closed until dependent consent is decided.
        raise HTTPException(403, "This patient record has no linked login.")
    linked = (doc.to_dict() or {}).get("linked_uid") or ""
    if not linked:
        raise HTTPException(403, "This patient record has no linked login.")
    return linked


def _member_role(household_id: str, uid: str) -> str:
    doc = _member_ref(household_id, uid).get()
    if not doc.exists:
        return ""
    return str((doc.to_dict() or {}).get("role") or "")


def _require_caregiver_read(household_id: str, patient_id: str, reader_uid: str) -> str:
    _require_approved_member(household_id, reader_uid)
    linked = _linked_patient_uid(household_id, patient_id)
    if reader_uid != linked:
        if _member_role(household_id, reader_uid) != "caregiver":
            raise HTTPException(403, "Only an approved caregiver can read another patient's records.")
        _require_consent(linked, consent_service.SCOPE_CAREGIVER_SHARING)
        _require_consent(reader_uid, consent_service.SCOPE_CAREGIVER_SHARING)
    else:
        _require_consent(linked, consent_service.SCOPE_MEDICATION_REVIEW)
    return linked


async def _profiles_for_linked_read(linked: str, reader_uid: str) -> list:
    profiles = await firestore_service.get_profiles(linked)
    if reader_uid != linked and len(profiles) > 1:
        # Dependent consent is still open. Fail closed rather than guessing
        # which nested profile belongs to the linked login.
        raise HTTPException(
            403, "A caregiver cannot read a patient record that has no linked login."
        )
    return profiles


def _refuse_mixed_account_health(linked: str, reader_uid: str) -> None:
    if reader_uid == linked:
        return
    profiles = list(_user_ref(linked).collection("profiles").stream())
    if len(profiles) > 1:
        raise HTTPException(
            403, "A caregiver cannot read a patient record that has no linked login."
        )


@app.post("/api/v1/invites")
async def create_invite(
    payload: InvitePayload,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_CAREGIVER_SHARING)
    role = payload.role if payload.role in {"caregiver", "patient"} else "caregiver"
    household_id = _ensure_household(user_id)
    invite_id = secrets.token_urlsafe(32)
    _invite_ref(invite_id).set({
        "invite_id": invite_id,
        "household_id": household_id,
        "role": role,
        "created_by": user_id,
        "status": "pending",
        "accepted_by": "",
    })
    audit_service.record(
        user_id, audit_service.EVENT_MEMBERSHIP, subject_id=invite_id,
        detail={"action": "invite_created", "role": role},
    )
    return {
        "invite_id": invite_id,
        "household_id": household_id,
        "role": role,
        "status": "pending",
    }


@app.get("/api/v1/invites")
async def list_invites(user_id: str = Depends(verify_firebase_token)):
    _require_consent(user_id, consent_service.SCOPE_CAREGIVER_SHARING)
    rows = []
    for doc in db.collection("invites").where("created_by", "==", user_id).stream():
        data = doc.to_dict() or {}
        rows.append({
            "invite_id": data.get("invite_id") or doc.id,
            "household_id": data.get("household_id"),
            "role": data.get("role"),
            "status": data.get("status"),
            "accepted_by": data.get("accepted_by") or "",
        })
    return {"invites": rows, "count": len(rows)}


@app.get("/api/v1/households")
async def list_households(user_id: str = Depends(verify_firebase_token)):
    """Memberships for the signed-in account.

    Dual membership stays an open decision, so this lists every household the
    caller belongs to instead of guessing a single current household. Caregiver
    routing uses the approved caregiver rows. Pending and revoked rows stay
    visible so the client can fail closed rather than invent a link.
    """
    _require_consent(user_id, consent_service.SCOPE_CAREGIVER_SHARING)
    rows = []
    for household_id in _user_household_ids(user_id):
        status = _member_status(household_id, user_id)
        if not status:
            continue
        rows.append({
            "household_id": household_id,
            "role": _member_role(household_id, user_id),
            "status": status,
        })
    return {"households": rows, "count": len(rows)}


@app.get("/api/v1/households/current")
async def get_current_household(user_id: str = Depends(verify_firebase_token)):
    _require_consent(user_id, consent_service.SCOPE_CAREGIVER_SHARING)
    household_id = _active_household_id(user_id)
    members = []
    if household_id:
        for doc in _household_ref(household_id).collection("members").stream():
            data = doc.to_dict() or {}
            members.append({
                "uid": data.get("uid") or doc.id,
                "role": data.get("role") or "",
                "status": data.get("status") or "",
            })
    invites = (await list_invites(user_id))["invites"]
    caregivers = [
        row for row in members
        if row.get("role") == "caregiver" and row.get("status") == "approved"
    ]
    return {
        "household_id": household_id,
        "members": members,
        "caregivers": caregivers,
        "invites": invites,
    }


@app.get("/api/v1/invites/{invite_id}")
async def get_invite(
    invite_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    doc = _invite_ref(invite_id).get()
    if not doc.exists:
        raise HTTPException(404, "That invite is not on file.")
    data = doc.to_dict() or {}
    return {
        "invite_id": invite_id,
        "household_id": data.get("household_id"),
        "role": data.get("role"),
        "status": data.get("status"),
    }


@app.post("/api/v1/invites/{invite_id}/accept")
async def accept_invite(
    invite_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    doc = _invite_ref(invite_id).get()
    if not doc.exists:
        raise HTTPException(404, "That invite is not on file.")
    data = doc.to_dict() or {}
    if data.get("status") != "pending":
        raise HTTPException(409, "That invite is no longer open.")
    if data.get("created_by") == user_id:
        raise HTTPException(409, "The person who created this invite cannot accept it.")
    household_id = data["household_id"]
    existing = _member_ref(household_id, user_id).get()
    if existing.exists:
        status = str((existing.to_dict() or {}).get("status") or "")
        if status in {"approved", "pending"}:
            raise HTTPException(409, "This account is already a member of that household.")
    _member_ref(household_id, user_id).set({
        "uid": user_id,
        "role": data.get("role") or "caregiver",
        "status": "pending",
        "invite_id": invite_id,
    })
    _invite_ref(invite_id).set({"accepted_by": user_id, "status": "accepted"}, merge=True)
    _remember_household(user_id, household_id)
    audit_service.record(
        user_id, audit_service.EVENT_MEMBERSHIP, subject_id=invite_id,
        detail={"action": "invite_accepted"},
    )
    return {"invite_id": invite_id, "status": "accepted", "household_id": household_id}


@app.post("/api/v1/invites/{invite_id}/approve")
async def approve_invite(
    invite_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    """The person whose records would be shared must approve the link."""
    _require_consent(user_id, consent_service.SCOPE_CAREGIVER_SHARING)
    doc = _invite_ref(invite_id).get()
    if not doc.exists:
        raise HTTPException(404, "That invite is not on file.")
    data = doc.to_dict() or {}
    if data.get("created_by") != user_id:
        raise HTTPException(403, "Only the person whose records would be shared can approve.")
    if data.get("status") != "accepted":
        raise HTTPException(409, "That invite is not waiting for approval.")
    accepted_by = data.get("accepted_by") or ""
    if not accepted_by:
        raise HTTPException(409, "That invite has not been accepted yet.")
    household_id = data["household_id"]
    member = _member_ref(household_id, accepted_by).get()
    if not member.exists:
        raise HTTPException(409, "That membership is not on file.")
    member_status = str((member.to_dict() or {}).get("status") or "")
    if member_status == "revoked":
        raise HTTPException(409, "That membership was revoked.")
    if member_status != "pending":
        raise HTTPException(409, "That membership is not waiting for approval.")
    _member_ref(household_id, accepted_by).set({"status": "approved"}, merge=True)
    _invite_ref(invite_id).set({"status": "approved"}, merge=True)
    audit_service.record(
        user_id, audit_service.EVENT_MEMBERSHIP, subject_id=invite_id,
        detail={"action": "invite_approved", "member": accepted_by},
    )
    return {"invite_id": invite_id, "status": "approved", "household_id": household_id}


@app.post("/api/v1/households/{household_id}/members/{member_uid}/revoke")
async def revoke_membership(
    household_id: str,
    member_uid: str,
    user_id: str = Depends(verify_firebase_token),
):
    household = _household_ref(household_id).get()
    if not household.exists:
        raise HTTPException(404, "That household is not on file.")
    created_by = (household.to_dict() or {}).get("created_by")
    if user_id != created_by and user_id != member_uid:
        raise HTTPException(403, "Only a household member can revoke this link.")
    member = _member_ref(household_id, member_uid).get()
    if not member.exists:
        raise HTTPException(404, "That membership is not on file.")
    _member_ref(household_id, member_uid).set({"status": "revoked"}, merge=True)
    invite_id = (member.to_dict() or {}).get("invite_id") or ""
    if invite_id:
        _invite_ref(invite_id).set({"status": "revoked"}, merge=True)
    audit_service.record(
        user_id, audit_service.EVENT_MEMBERSHIP, subject_id=member_uid,
        detail={"action": "revoked", "household_id": household_id},
    )
    return {"household_id": household_id, "member_uid": member_uid, "status": "revoked"}


@app.get("/api/v1/households/{household_id}/patients")
async def list_household_patients(
    household_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_approved_member(household_id, user_id)
    patients = []
    for doc in _household_ref(household_id).collection("patients").stream():
        data = doc.to_dict() or {}
        linked = data.get("linked_uid") or ""
        if user_id != linked:
            if not linked:
                continue
            _require_consent(linked, consent_service.SCOPE_CAREGIVER_SHARING)
        patients.append({
            "patient_id": data.get("patient_id") or doc.id,
            "linked_uid": linked,
            "display_name": data.get("display_name") or "",
        })
    return {"patients": patients, "count": len(patients)}


@app.get("/api/v1/households/{household_id}/patients/{patient_id}/medications")
async def caregiver_list_medications(
    household_id: str,
    patient_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    linked = _require_caregiver_read(household_id, patient_id, user_id)
    profiles = await _profiles_for_linked_read(linked, user_id)
    medications = {}
    for profile in profiles:
        pid = profile.get("profile_id") or profile.get("id")
        if pid:
            medications[pid] = await firestore_service.get_medications_for_profile(linked, pid)
    return {"patient_id": patient_id, "profiles": profiles, "medications": medications}


@app.get("/api/v1/households/{household_id}/patients/{patient_id}/schedule")
async def caregiver_read_schedule(
    household_id: str,
    patient_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    linked = _require_caregiver_read(household_id, patient_id, user_id)
    _refuse_mixed_account_health(linked, user_id)
    schedules = []
    for doc in _user_ref(linked).collection("schedules").stream():
        data = doc.to_dict() or {}
        if data.get("date") == _today():
            schedules.append(data)
    return {
        "patient_id": patient_id,
        "schedules": schedules,
        "schedule": schedules[0] if len(schedules) == 1 else None,
    }


@app.get("/api/v1/households/{household_id}/patients/{patient_id}/warnings")
async def caregiver_read_warnings(
    household_id: str,
    patient_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    linked = _require_caregiver_read(household_id, patient_id, user_id)
    _refuse_mixed_account_health(linked, user_id)
    alerts = []
    for doc in _user_ref(linked).collection("alerts").stream():
        stored = doc.to_dict() or {}
        alert = stored.get("alert") or stored
        if alert:
            alerts.append(alert)
    return {
        "patient_id": patient_id,
        "interactions": alerts,
        "count": len(alerts),
    }


@app.get("/api/v1/households/{household_id}/patients/{patient_id}/adherence")
async def caregiver_read_adherence(
    household_id: str,
    patient_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    linked = _require_caregiver_read(household_id, patient_id, user_id)
    profiles = await _profiles_for_linked_read(linked, user_id)
    logs = []
    for profile in profiles:
        pid = profile.get("profile_id") or profile.get("id")
        if pid:
            logs.append(await get_adherence(pid, user_id=linked))
    return {"patient_id": patient_id, "profiles": logs}


@app.get("/api/v1/households/{household_id}/patients/{patient_id}/refills")
async def caregiver_read_refills(
    household_id: str,
    patient_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    linked = _require_caregiver_read(household_id, patient_id, user_id)
    profiles = await _profiles_for_linked_read(linked, user_id)
    refills = []
    for profile in profiles:
        pid = profile.get("profile_id") or profile.get("id")
        if not pid:
            continue
        for doc in _refills_ref(linked, pid).stream():
            refills.append(doc.to_dict() or {})
    return {"patient_id": patient_id, "refills": refills}


@app.patch("/api/v1/households/{household_id}/patients/{patient_id}/medications/{med_id}")
async def caregiver_edit_medication(
    household_id: str,
    patient_id: str,
    med_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_approved_member(household_id, user_id)
    raise HTTPException(403, "A caregiver cannot edit this list unless the patient granted edit.")


@app.post("/api/v1/households/{household_id}/patients/{patient_id}/dose-events")
async def caregiver_log_dose(
    household_id: str,
    patient_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_approved_member(household_id, user_id)
    raise HTTPException(403, "Caregiver dose logging stays closed until write tiers are decided.")


@app.put("/api/v1/households/{household_id}/patients/{patient_id}/medications/{med_id}/refill")
async def caregiver_edit_refill(
    household_id: str,
    patient_id: str,
    med_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_approved_member(household_id, user_id)
    raise HTTPException(403, "Caregiver refill edits stay closed until write tiers are decided.")


# ---------------------------------------------------------------------------
# Dose logs, refills, adherence (signed-in account)
# ---------------------------------------------------------------------------

_SCHEDULED_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SCHEDULED_TIME = re.compile(r"^\d{2}:\d{2}$")
_CLIENT_EVENT_DOC = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")


def _dose_event_doc_id(client_event_id: str) -> str:
    if _CLIENT_EVENT_DOC.match(client_event_id):
        return client_event_id
    return hashlib.sha256(client_event_id.encode()).hexdigest()


def _require_profile(user_id: str, profile_id: str) -> None:
    if not _profile_ref(user_id, profile_id).get().exists:
        raise HTTPException(404, "That profile is not on this account.")


def _dose_events_ref(user_id: str, profile_id: str):
    return _profile_ref(user_id, profile_id).collection("dose_events")


def _refills_ref(user_id: str, profile_id: str):
    return _profile_ref(user_id, profile_id).collection("refills")


def _dose_event_body(data: dict) -> dict:
    return {
        "event_id": data.get("event_id"),
        "profile_id": data.get("profile_id"),
        "med_id": data.get("med_id"),
        "scheduled_date": data.get("scheduled_date"),
        "scheduled_time": data.get("scheduled_time"),
        "status": data.get("status"),
        "client_event_id": data.get("client_event_id"),
        "actor_uid": data.get("actor_uid"),
        "recorded_at": data.get("recorded_at"),
    }


@app.post("/api/v1/dose-events")
async def log_dose_event(
    payload: DoseEventPayload,
    user_id: str = Depends(verify_firebase_token),
):
    """Append a taken/skipped dose. Replay of the same client_event_id returns
    the stored event, including the scheduled_date recorded at log time."""
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _require_profile(user_id, payload.profile_id)
    if payload.status not in {"taken", "skipped"}:
        raise HTTPException(422, "status must be taken or skipped.")
    if not _SCHEDULED_DATE.match(payload.scheduled_date):
        raise HTTPException(422, "scheduled_date must be YYYY-MM-DD.")
    if not _SCHEDULED_TIME.match(payload.scheduled_time):
        raise HTTPException(422, "scheduled_time must be HH:MM.")

    for profile in _user_ref(user_id).collection("profiles").stream():
        existing = list(
            _dose_events_ref(user_id, profile.id)
            .where("client_event_id", "==", payload.client_event_id)
            .stream()
        )
        if existing:
            return _dose_event_body(existing[0].to_dict())

    event_id = _dose_event_doc_id(payload.client_event_id)
    recorded_at = _now().isoformat()
    data = {
        "event_id": event_id,
        "profile_id": payload.profile_id,
        "med_id": payload.med_id,
        "scheduled_date": payload.scheduled_date,
        "scheduled_time": payload.scheduled_time,
        "status": payload.status,
        "client_event_id": payload.client_event_id,
        "actor_uid": user_id,
        "recorded_at": recorded_at,
    }
    ref = _dose_events_ref(user_id, payload.profile_id).document(event_id)
    stored = ref.get()
    if stored.exists:
        return _dose_event_body(stored.to_dict() or {})
    try:
        ref.create(data)
    except Exception:
        stored = ref.get()
        if stored.exists:
            return _dose_event_body(stored.to_dict() or {})
        raise
    audit_service.record(
        user_id, audit_service.EVENT_DOSE_LOGGED, profile_id=payload.profile_id,
        subject_id=event_id, detail={"status": payload.status,
                                     "scheduled_date": payload.scheduled_date},
    )
    return _dose_event_body(data)


@app.get("/api/v1/profiles/{profile_id}/adherence")
async def get_adherence(
    profile_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    """Adherence is counted from the append-only dose log, never stored as a
    separate score that could drift from the events."""
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _require_profile(user_id, profile_id)
    events = [
        _dose_event_body(doc.to_dict() or {})
        for doc in _dose_events_ref(user_id, profile_id).stream()
    ]
    events.sort(key=lambda e: (e.get("recorded_at") or "", e.get("event_id") or ""))
    taken = sum(1 for e in events if e.get("status") == "taken")
    skipped = sum(1 for e in events if e.get("status") == "skipped")
    return {
        "profile_id": profile_id,
        "events": events,
        "taken": taken,
        "skipped": skipped,
        "count": len(events),
    }


@app.put("/api/v1/profiles/{profile_id}/medications/{med_id}/refill")
async def update_refill(
    profile_id: str,
    med_id: str,
    payload: RefillPayload,
    user_id: str = Depends(verify_firebase_token),
):
    """Typed remaining count. Scan capture stays an open decision."""
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _require_profile(user_id, profile_id)
    if not _medications_ref(user_id, profile_id).document(med_id).get().exists:
        raise HTTPException(404, "That medicine is not on this profile.")
    data = {
        "med_id": med_id,
        "remaining_count": payload.remaining_count,
        "updated_by": user_id,
        "updated_at": _now().isoformat(),
    }
    _refills_ref(user_id, profile_id).document(med_id).set(data)
    audit_service.record(
        user_id, audit_service.EVENT_REFILL_UPDATED, profile_id=profile_id,
        subject_id=med_id, detail={"remaining_count": payload.remaining_count},
    )
    return data


@app.get("/api/v1/profiles/{profile_id}/medications/{med_id}/refill")
async def get_refill(
    profile_id: str,
    med_id: str,
    user_id: str = Depends(verify_firebase_token),
):
    _require_consent(user_id, consent_service.SCOPE_MEDICATION_REVIEW)
    _require_profile(user_id, profile_id)
    doc = _refills_ref(user_id, profile_id).document(med_id).get()
    if not doc.exists:
        raise HTTPException(404, "No refill count is on file for that medicine.")
    return doc.to_dict()


# ---------------------------------------------------------------------------
# Settings, consent, privacy controls
# ---------------------------------------------------------------------------

@app.get("/api/v1/users/settings")
async def get_user_settings(user_id: str = Depends(verify_firebase_token)):
    doc = _user_ref(user_id).get()
    data = doc.to_dict() or {} if doc.exists else {}
    return {
        "sos_rate_limit_hours": data.get("sos_rate_limit_hours", 2),
        "language": data.get("language", "en"),
        "preferred_contact": data.get("preferred_contact", "whatsapp"),
        "location_share": bool(data.get("location_share", False)),
        "consent": data.get("consent", {}),
        "supported_languages": SUPPORTED_LANGUAGES,
    }


@app.post("/api/v1/users/settings")
async def update_user_settings(
    payload: SettingsPayload,
    user_id: str = Depends(verify_firebase_token),
):
    current = (_user_ref(user_id).get().to_dict() or {})
    updates = {}
    if payload.sos_rate_limit_hours is not None:
        updates["sos_rate_limit_hours"] = payload.sos_rate_limit_hours
    if payload.language is not None:
        updates["language"] = (
            payload.language if payload.language in SUPPORTED_LANGUAGES else "en"
        )
    if payload.preferred_contact is not None:
        updates["preferred_contact"] = payload.preferred_contact
    if payload.location_share is not None:
        updates["location_share"] = payload.location_share
    if updates:
        _user_ref(user_id).set(updates, merge=True)
    household_id = (_user_ref(user_id).get().to_dict() or {}).get("household_id")
    if household_id and "location_share" in updates:
        _household_patient_ref(household_id, user_id).set(
            {"location_share": updates["location_share"]}, merge=True
        )
    stored = (_user_ref(user_id).get().to_dict() or current)
    return {
        "sos_rate_limit_hours": stored.get("sos_rate_limit_hours", 2),
        "language": stored.get("language", "en"),
        "preferred_contact": stored.get("preferred_contact", "whatsapp"),
        "location_share": bool(stored.get("location_share", False)),
    }


@app.post("/api/v1/users/consent")
async def record_consent(
    payload: ConsentPayload,
    user_id: str = Depends(verify_firebase_token),
):
    """Record the user's consent decision, with version and timestamp.

    Prescriptions and medicine lists are the most sensitive category of personal
    data; processing them without a recorded, versioned consent is not defensible
    under India's DPDP Act 2023.
    """
    unknown = [p for p in payload.purposes if p not in consent_service.SCOPES]
    if unknown:
        raise HTTPException(
            400,
            "Unknown consent purpose(s): " + ", ".join(sorted(unknown))
            + ". Known purposes: " + ", ".join(sorted(consent_service.SCOPES)),
        )
    entry = {
        "consent_version": payload.consent_version,
        "accepted": payload.accepted,
        # Withdrawal grants nothing, whatever the body says. Processing stops on
        # the very next request, because every gated endpoint reads this record.
        "purposes": payload.purposes if payload.accepted else [],
        "recorded_by": user_id,
        "authority_note": payload.authority_note,
        "at": _now(),
    }
    if not payload.accepted:
        # Withdrawal starts a retention-limited deletion clock rather than
        # leaving the data in place indefinitely.
        entry["withdrawn_at"] = entry["at"]
        entry["deletion_due_at"] = entry["at"] + timedelta(days=30)
    _user_ref(user_id).set({"consent": entry}, merge=True)
    _user_ref(user_id).collection("consent_history").add(dict(entry))
    audit_service.record(user_id, audit_service.EVENT_CONSENT,
                         detail={"version": payload.consent_version,
                                 "accepted": payload.accepted})
    out = {**entry, "at": entry["at"].isoformat()}
    for key in ("withdrawn_at", "deletion_due_at"):
        if key in out:
            out[key] = out[key].isoformat()
    return {"recorded": True, "consent": out, "known_scopes": consent_service.SCOPES}


@app.get("/api/v1/users/export")
async def export_user_data(
    audit_cursor: str = Query("", max_length=64),
    audit_page_size: int = Query(audit_service.MAX_PAGE_SIZE, ge=1,
                                 le=audit_service.MAX_PAGE_SIZE),
    user_id: str = Depends(verify_firebase_token),
):
    """Data-subject access request: everything we hold, in one JSON document.

    The audit trail can outgrow a single response, so it is paged rather than
    cut off at 500 entries: follow `audit_trail.next_cursor` until it is empty
    and the export is complete. `audit_trail.complete` says, in the document
    itself, whether the caller is holding the whole trail.
    """
    _guard(user_id, "interactions")

    try:
        entries, next_cursor = audit_service.page_events(
            user_id, page_size=audit_page_size, cursor=audit_cursor
        )
    except Exception as exc:
        # A partial export that looks complete is worse than a failed one.
        logger.error("Export failed to read the audit trail for %s: %s", user_id, exc)
        raise HTTPException(
            503, "We could not read the full history, so we did not send a "
                 "partial export. Please try again."
        ) from exc

    profiles = await firestore_service.get_profiles(user_id)
    household_id = (_user_ref(user_id).get().to_dict() or {}).get("household_id") or ""
    household = {"household_id": household_id, "members": [], "patients": []}
    if household_id and _household_ref(household_id).get().exists:
        household["members"] = [
            doc.to_dict() or {}
            for doc in _household_ref(household_id).collection("members").stream()
        ]
        household["patients"] = [
            doc.to_dict() or {}
            for doc in _household_ref(household_id).collection("patients").stream()
        ]
    payload = {
        "exported_at": _now().isoformat(),
        "user_id": user_id,
        "profiles": profiles,
        "medications": {},
        "dose_events": {},
        "refills": {},
        "sos_events": [
            doc.to_dict() or {}
            for doc in db.collection("sos_events").where("created_by", "==", user_id).stream()
        ],
        "household": household,
        "settings": ( _user_ref(user_id).get().to_dict() or {}),
        "audit_trail": {
            "entries": entries,
            "count": len(entries),
            "next_cursor": next_cursor,
            "complete": not next_cursor,
            "how_to_continue": (
                "Call this endpoint again with audit_cursor set to next_cursor "
                "to receive the rest of the history."
            ) if next_cursor else "",
        },
    }
    for profile in profiles:
        pid = profile.get("profile_id") or profile.get("id")
        if pid:
            payload["medications"][pid] = _fetch_medications(user_id, pid)
            payload["dose_events"][pid] = [
                _dose_event_body(doc.to_dict() or {})
                for doc in _dose_events_ref(user_id, pid).stream()
            ]
            payload["refills"][pid] = [
                doc.to_dict() or {}
                for doc in _refills_ref(user_id, pid).stream()
            ]
    audit_service.record(user_id, audit_service.EVENT_EXPORT)
    return payload



# ── Deletion: every store, or it is not a deletion ───────────────────────────

#: Subcollections hanging off users/{uid}. "audit" is deliberately absent: the
#: record that a deletion happened must survive it (DPDP requires a
#: demonstrable trail) and it holds no health data.
_USER_SUBCOLLECTIONS = (
    "profiles", "alerts", "acknowledged_interactions", "schedules",
    "interactions", "family_members", "devices", "consent_history",
)

#: Subcollections hanging off users/{uid}/profiles/{pid}. Deleting the profile
#: document does NOT delete these - in Firestore a subcollection outlives its
#: parent document, so the medicines of a "deleted" household stayed readable.
_PROFILE_SUBCOLLECTIONS = ("medications", "allergies", "dose_events", "refills")


def _delete_all(collection_ref) -> int:
    count = 0
    for doc in collection_ref.stream():
        doc.reference.delete()
        count += 1
    return count


def _erase_everything(user_id: str) -> dict[str, int]:
    """Delete every store that holds this household's data. Returns the counts."""
    deleted: dict[str, int] = {}

    # Profiles first, reaching into their subcollections before the parent goes.
    profile_ids = [doc.id for doc in _user_ref(user_id).collection("profiles").stream()]
    for name in _PROFILE_SUBCOLLECTIONS:
        total = 0
        for pid in profile_ids:
            total += _delete_all(_profile_ref(user_id, pid).collection(name))
        deleted[name] = total

    for name in _USER_SUBCOLLECTIONS:
        deleted[name] = _delete_all(_user_ref(user_id).collection(name))

    # The device index is a top-level collection keyed by token hash; it maps a
    # device back to this user, so leaving it behind leaves an identifier behind.
    index_removed = 0
    for doc in db.collection("device_index").where("user_id", "==", user_id).stream():
        doc.reference.delete()
        index_removed += 1
    deleted["device_index"] = index_removed

    sos_removed = 0
    for doc in db.collection("sos_events").where("created_by", "==", user_id).stream():
        _delete_all(doc.reference.collection("receipts"))
        doc.reference.delete()
        sos_removed += 1
    deleted["sos_events"] = sos_removed

    household_links = 0
    invites_removed = 0
    household_ids = set(_user_household_ids(user_id))
    for doc in db.collection("households").stream():
        household_ids.add(doc.id)
    for household_id in household_ids:
        household = _household_ref(household_id).get()
        if not household.exists:
            continue
        created_by = (household.to_dict() or {}).get("created_by")
        member = _member_ref(household_id, user_id).get()
        if created_by == user_id:
            for other in _household_ref(household_id).collection("members").stream():
                other.reference.delete()
                household_links += 1
            household_links += _delete_all(
                _household_ref(household_id).collection("patients")
            )
            household.reference.delete()
            household_links += 1
            for invite in db.collection("invites").where("household_id", "==", household_id).stream():
                invite.reference.delete()
                invites_removed += 1
        elif member.exists:
            member.reference.delete()
            household_links += 1
        for sos in db.collection("sos_events").where("household_id", "==", household_id).stream():
            receipt = sos.reference.collection("receipts").document(user_id)
            if receipt.get().exists:
                receipt.delete()
                household_links += 1
    for invite in db.collection("invites").where("created_by", "==", user_id).stream():
        invite.reference.delete()
        invites_removed += 1
    for invite in db.collection("invites").where("accepted_by", "==", user_id).stream():
        invite.reference.set({"accepted_by": "", "status": "revoked"}, merge=True)
        invites_removed += 1
    deleted["household_links"] = household_links
    deleted["invites"] = invites_removed

    # The user document itself keeps only the tombstone and the withdrawn
    # consent; every other field is health-adjacent settings and goes.
    _user_ref(user_id).set({
        "deleted_at": _now(),
        "consent": {"accepted": False, "consent_version": "withdrawn", "purposes": []},
    })
    return deleted


def _remaining_health_data(user_id: str) -> dict[str, int]:
    """Re-read every store after the delete. Anything left is a failed deletion."""
    left: dict[str, int] = {}
    for pid in [doc.id for doc in _user_ref(user_id).collection("profiles").stream()]:
        for name in _PROFILE_SUBCOLLECTIONS:
            n = len(list(_profile_ref(user_id, pid).collection(name).stream()))
            if n:
                left[f"profiles/{name}"] = left.get(f"profiles/{name}", 0) + n
    for name in _USER_SUBCOLLECTIONS:
        n = len(list(_user_ref(user_id).collection(name).stream()))
        if n:
            left[name] = n
    n = len(list(db.collection("device_index").where("user_id", "==", user_id).stream()))
    if n:
        left["device_index"] = n
    sos_left = len(list(db.collection("sos_events").where("created_by", "==", user_id).stream()))
    if sos_left:
        left["sos_events"] = sos_left
    household_left = 0
    for doc in db.collection("households").stream():
        data = doc.to_dict() or {}
        if data.get("created_by") == user_id:
            household_left += 1
        if _member_ref(doc.id, user_id).get().exists:
            household_left += 1
        if _household_patient_ref(doc.id, user_id).get().exists:
            household_left += 1
    if household_left:
        left["household_links"] = household_left
    invites_left = len(list(db.collection("invites").where("created_by", "==", user_id).stream()))
    invites_left += len(list(db.collection("invites").where("accepted_by", "==", user_id).stream()))
    if invites_left:
        left["invites"] = invites_left
    return left


@app.delete("/api/v1/users/data")
async def delete_user_data(
    confirm: str = Query(..., max_length=32),
    user_id: str = Depends(verify_firebase_token),
):
    """Delete all household health data. Requires an explicit confirmation token
    so an accidental tap cannot erase a medication history."""
    if confirm != "DELETE_MY_DATA":
        raise HTTPException(
            400, "Pass confirm=DELETE_MY_DATA to erase all data for this account."
        )
    try:
        deleted = _erase_everything(user_id)
        remaining = _remaining_health_data(user_id)
    except Exception as exc:
        logger.error("Data deletion failed for %s: %s", user_id, exc)
        raise HTTPException(
            500, "We could not complete the deletion. Please contact support."
        ) from exc

    if remaining:
        # Reporting a deletion that did not happen is the one outcome worse
        # than failing it, so the leftovers are named rather than swallowed.
        logger.error("Data deletion left documents behind for %s: %s", user_id, remaining)
        audit_service.record(user_id, audit_service.EVENT_DELETION,
                             detail={"documents": sum(deleted.values()),
                                     "complete": False, "remaining": remaining})
        raise HTTPException(500, {
            "error": "deletion_incomplete",
            "message": "Some of your data could not be erased. Support has been "
                       "alerted; nothing is being reported as deleted that is not.",
            "remaining": remaining,
        })

    audit_service.record(user_id, audit_service.EVENT_DELETION,
                         detail={"documents": sum(deleted.values()),
                                 "complete": True, "by_store": deleted})
    return {
        "deleted_documents": sum(deleted.values()),
        "by_store": deleted,
        "stores_checked": sorted(_USER_SUBCOLLECTIONS + _PROFILE_SUBCOLLECTIONS
                                 + ("device_index", "sos_events",
                                    "household_links", "invites")),
        "audit_trail_retained": True,
        "message": "All health data erased.",
    }
