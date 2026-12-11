import secrets
import string
import io
import re
import math
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from decimal import Decimal

from beanie import PydanticObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi import File, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ...core.dependencies import require_role
from ...core.security import hash_password, verify_password
from ...models.user import User, UserRole
from ...models.club import Club
from ...models.professional_society import ProfessionalSociety
from ...models.department import Department
from ...models.event import Event
from ...models.certificate import Certificate, CertStatus
from ...models.dept_certificate import DeptCertificate
from ...models.dept_event import DeptEvent
from ...models.guest_session import GuestSession
from ...models.email_log import EmailLog, EmailStatus
from ...models.scan_log import ScanLog
from ...models.credit_rule import CreditRule
from ...models.student_credit import StudentCredit
from ...models.manual_credit_submission import ManualCreditSubmission, ManualSubmissionStatus
from ...models.student_club_membership import StudentClubMembership, MembershipStatus
from ...services.semester_service import get_current_semester, set_current_semester
from ...services.credit_service import recalculate_credit_rule_cap
from ...schemas.club import ClubCreate, ClubUpdate, ClubResponse
from ...schemas.professional_society import SocietyCreate, SocietyUpdate, SocietyResponse
from ...schemas.department import DepartmentCreate, DepartmentUpdate, DepartmentResponse
from ...schemas.credit import CreditRuleSchema, CreditRulesUpdateRequest, CreditRuleResponse
from ...schemas.user import UserCreate, UserUpdate, UserResponse, TutorClassRequest, FacultyRoleRequest

router = APIRouter(prefix="/admin", tags=["Admin"])

_admin = Depends(require_role(UserRole.SUPER_ADMIN))


class TutorStudentItem(BaseModel):
    name: str
    email: str
    registration_number: str


class TutorStudentAssignRequest(BaseModel):
    students: List[TutorStudentItem]


class TutorReassignRequest(BaseModel):
    new_tutor_id: PydanticObjectId
    student_emails: Optional[List[str]] = None
    student_ids: Optional[List[str]] = None


class CreditResetRequest(BaseModel):
    semester: str = Field(min_length=1, max_length=50)
    admin_password: str = Field(min_length=1, max_length=256)


async def _assign_student_to_tutor(
    *,
    tutor: User,
    name: str,
    email: str,
    registration_number: str,
) -> None:
    email_norm = email.strip().lower()
    reg_norm = registration_number.strip()
    if not email_norm or not reg_norm:
        raise ValueError("email and registration_number are required")
    if not email_norm.endswith("@psgitech.ac.in"):
        raise ValueError(f"Student email '{email_norm}' must be a @psgitech.ac.in address")

    existing = await StudentCredit.find_one(
        StudentCredit.student_email == email_norm,
    )

    if existing:
        updates = {
            "tutor_email": tutor.email,
            "last_updated": datetime.utcnow(),
        }
        if not existing.student_name and name.strip():
            updates["student_name"] = name.strip()
        if not existing.registration_number:
            updates["registration_number"] = reg_norm
        if not existing.department and tutor.department:
            updates["department"] = tutor.department
        if not existing.batch and tutor.batch:
            updates["batch"] = tutor.batch
        if not existing.section and tutor.section:
            updates["section"] = tutor.section
        await existing.set(updates)
        return

    await StudentCredit(
        student_email=email_norm,
        tutor_email=tutor.email,
        registration_number=reg_norm,
        student_name=name.strip(),
        department=tutor.department,
        batch=tutor.batch,
        section=tutor.section,
        total_credits=0,
        credit_history=[],
        last_updated=datetime.utcnow(),
    ).insert()


async def _find_tutor_by_email(email: str | None) -> User | None:
    email_norm = (email or "").strip().lower()
    if not email_norm:
        return None
    tutor = await User.find_one(User.email == email_norm)
    if not tutor or tutor.role != UserRole.TUTOR:
        return None
    return tutor


# ── Helper: Build UserResponse from User document ────────────────────────────

def _tutor_classes(u: User) -> List[dict]:
    classes = []
    if u.department and u.batch and u.section:
        classes.append({"department": u.department, "batch": u.batch, "section": u.section})
    if getattr(u, "assigned_classes", None):
        for c in u.assigned_classes:
            if isinstance(c, dict) and c.get("department") and c.get("batch") and c.get("section"):
                if not any(
                    (x.get("department") or "").lower() == (c.get("department") or "").lower() and
                    (x.get("batch") or "").lower() == (c.get("batch") or "").lower() and
                    (x.get("section") or "").lower() == (c.get("section") or "").lower()
                    for x in classes
                ):
                    classes.append({
                        "department": c.get("department"),
                        "batch": c.get("batch"),
                        "section": c.get("section"),
                    })
    return classes


def _class_key(department: str | None, batch: str | None, section: str | None) -> tuple[str, str, str]:
    return tuple((value or "").strip().casefold() for value in (department, batch, section))


async def _find_tutor_for_class(department: str | None, batch: str | None, section: str | None) -> User | None:
    """Resolve the active class owner; latest creation breaks ties."""
    target = _class_key(department, batch, section)
    if not all(target):
        return None
    tutors = await User.find(User.role == UserRole.TUTOR, User.is_active == True).to_list()
    matching = [
        tutor for tutor in tutors
        if any(
            _class_key(c.get("department"), c.get("batch"), c.get("section")) == target
            for c in _tutor_classes(tutor)
        )
    ]
    if not matching:
        return None

    by_email = {(tutor.email or "").strip().casefold(): tutor for tutor in matching if tutor.email}
    pattern = lambda value: {"$regex": f"^{re.escape((value or '').strip())}$", "$options": "i"}
    class_credits = await StudentCredit.find({
        "department": pattern(department),
        "batch": pattern(batch),
        "section": pattern(section),
    }).to_list()
    assignment_counts: dict[str, int] = {}
    for credit in class_credits:
        email = (credit.tutor_email or "").strip().casefold()
        if email in by_email:
            assignment_counts[email] = assignment_counts.get(email, 0) + 1
    return max(
        matching,
        key=lambda tutor: (
            assignment_counts.get((tutor.email or "").strip().casefold(), 0),
            tutor.created_at or datetime.min,
            str(tutor.id),
        ),
    )


async def _link_student_to_tutor(
    student: User,
    tutor: User | None,
    *,
    update_pending_submissions: bool = True,
    clear_if_missing: bool = False,
) -> None:
    """Create/update the student's tutor link while preserving the credit ledger."""
    email = (student.email or "").strip().lower()
    if not email:
        return

    existing = await StudentCredit.find_one({
        "student_email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}
    })
    if not existing:
        await StudentCredit(
            student_email=email,
            tutor_email=tutor.email if tutor else None,
            registration_number=student.registration_number or "",
            student_name=student.name or "",
            department=student.department,
            batch=student.batch,
            section=student.section,
            total_credits=0,
            credit_history=[],
            last_updated=datetime.utcnow(),
        ).insert()
    elif tutor or clear_if_missing:
        await existing.set({
            "tutor_email": tutor.email if tutor else None,
            "registration_number": student.registration_number or existing.registration_number,
            "student_name": student.name or existing.student_name,
            "department": student.department or existing.department,
            "batch": student.batch or existing.batch,
            "section": student.section or existing.section,
            "last_updated": datetime.utcnow(),
        })

    if update_pending_submissions and (tutor or clear_if_missing):
        await ManualCreditSubmission.find({
            "student_email": {"$regex": f"^{re.escape(email)}$", "$options": "i"},
            "status": ManualSubmissionStatus.PENDING,
        }).update_many({"$set": {"tutor_email": tutor.email if tutor else ""}})


async def _assign_class_students_to_tutor(
    tutor: User,
    department: str,
    batch: str,
    section: str,
    *,
    replace_existing: bool = True,
) -> int:
    """Assign every student in a class to this tutor, replacing earlier tutor links."""
    target = _class_key(department, batch, section)
    students = await User.find(User.role == UserRole.STUDENT).to_list()
    assigned_emails = []
    for student in students:
        if _class_key(student.department, student.batch, student.section) != target:
            continue
        email = (student.email or "").strip().lower()
        if not email:
            continue
        current = await StudentCredit.find_one({
            "student_email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}
        })
        if current and current.tutor_email and not replace_existing:
            continue
        await _link_student_to_tutor(student, tutor, update_pending_submissions=False)
        assigned_emails.append(email)

    if assigned_emails:
        patterns = [re.compile(f"^{re.escape(email)}$", re.IGNORECASE) for email in assigned_emails]
        await ManualCreditSubmission.find({
            "student_email": {"$in": patterns},
            "status": ManualSubmissionStatus.PENDING,
        }).update_many({"$set": {"tutor_email": tutor.email}})
    return len(assigned_emails)


def _user_response(u: User) -> UserResponse:
    user_departments = getattr(u, "departments", None)
    if not user_departments and u.role == UserRole.HOD and u.department:
        user_departments = [u.department]

    assigned_classes = _tutor_classes(u) if u.role == UserRole.TUTOR else None

    return UserResponse(
        id=str(u.id),
        username=u.username,
        name=u.name,
        email=u.email,
        role=u.role.value,
        is_active=u.is_active,
        created_at=u.created_at,
        club_id=str(u.club_id) if u.club_id else None,
        society_id=str(u.society_id) if getattr(u, "society_id", None) else None,
        event_id=str(u.event_id) if u.event_id else None,
        department=u.department,
        departments=user_departments,
        registration_number=u.registration_number,
        batch=u.batch,
        section=u.section,
        assigned_classes=assigned_classes,
    )


def _society_response(s: ProfessionalSociety) -> SocietyResponse:
    assets = getattr(s, "assets", None)
    return SocietyResponse(
        id=str(s.id),
        name=s.name,
        slug=s.slug,
        slug_locked=getattr(s, "slug_locked", False) or False,
        contact_email=s.contact_email or "",
        is_active=s.is_active,
        created_at=s.created_at,
        logo_url=getattr(assets, "logo_url", None) if assets else None,
        signature_url=getattr(assets, "signature_url", None) if assets else None,
        signature2_url=getattr(assets, "signature2_url", None) if assets else None,
    )


def _club_response(c: Club) -> ClubResponse:
    return ClubResponse(
        id=str(c.id),
        name=c.name,
        slug=c.slug,
        slug_locked=getattr(c, "slug_locked", False) or False,
        contact_email=c.contact_email or "",
        is_active=c.is_active,
        created_at=c.created_at,
    )


def _department_response(d: Department) -> DepartmentResponse:
    slug_value = getattr(d, "slug", None) or _normalize_department_slug(getattr(d, "name", "")) or "DEPT"
    return DepartmentResponse(
        id=str(d.id),
        name=d.name,
        slug=slug_value,
        is_active=d.is_active,
        created_at=d.created_at,
    )


def _normalize_department_name(value: str | None) -> str:
    text = re.sub(r"\s+", " ", (value or "").strip())
    return text


def _normalize_department_slug(value: str | None) -> str:
    text = re.sub(r"[^A-Za-z0-9]", "", (value or "").strip())
    return text.upper()


async def _resolve_department_name(raw_value: str | None) -> str | None:
    raw_text = _normalize_department_name(raw_value)
    if not raw_text:
        return None

    normalized_slug = _normalize_department_slug(raw_text)
    escaped_slug = re.escape(normalized_slug)
    escaped_name = re.escape(raw_text)

    existing = await Department.find_one(
        {
            "$and": [
                {"is_active": True},
                {
                    "$or": [
                        {"slug": {"$regex": f"^{escaped_slug}$", "$options": "i"}},
                        {"name": {"$regex": f"^{escaped_name}$", "$options": "i"}},
                    ]
                },
            ]
        }
    )
    if not existing:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Department not found or inactive")
    return existing.name


def _normalize_cert_type(value: str | None) -> str:
    return (value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _excel_cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return str(int(value))
        text = format(value.normalize(), "f")
        return text.rstrip("0").rstrip(".")
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        if value.is_integer():
            return str(int(value))
        text = format(value, "f")
        return text.rstrip("0").rstrip(".")
    return str(value).strip()


def _excel_row_is_empty(row_vals) -> bool:
    return all(_excel_cell_text(v) == "" for v in row_vals)


async def _find_credit_rule(cert_type_raw: str) -> Optional[CreditRule]:
    normalized = _normalize_cert_type(cert_type_raw)
    spaced = normalized.replace("_", " ")
    display = spaced.title() if normalized else cert_type_raw

    candidates = [cert_type_raw, normalized, spaced, display]
    seen = set()
    for candidate in candidates:
        key = (candidate or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        existing = await CreditRule.find_one({
            "cert_type": {"$regex": f"^{re.escape(candidate)}$", "$options": "i"}
        })
        if existing:
            return existing
    return None


# ═══ CLUBS ═══════════════════════════════════════════════════════════════════


@router.post("/clubs", response_model=ClubResponse, status_code=201)
async def create_club(body: ClubCreate, _user: User = _admin):
    slug_upper = body.slug.upper()

    if await Club.find_one(Club.slug == slug_upper):
        raise HTTPException(status.HTTP_409_CONFLICT, "Slug already exists")

    club = Club(
        name=body.name,
        slug=slug_upper,
    )
    await club.insert()

    return _club_response(club)


@router.get("/clubs", response_model=List[ClubResponse])
async def list_clubs(
    is_active: Optional[bool] = None,
    search: Optional[str] = None,
    _user: User = _admin,
):
    query = {}
    if is_active is not None:
        query["is_active"] = is_active
    if search:
        import re
        pattern = re.compile(re.escape(search), re.IGNORECASE)
        query["$or"] = [{"name": pattern}, {"slug": pattern}]

    clubs = await Club.find(query).to_list()
    return [_club_response(c) for c in clubs]


@router.get("/clubs/{club_id}", response_model=ClubResponse)
async def get_club(club_id: PydanticObjectId, _user: User = _admin):
    club = await Club.get(club_id)
    if not club:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Club not found")
    return _club_response(club)


@router.patch("/clubs/{club_id}", response_model=ClubResponse)
async def update_club(
    club_id: PydanticObjectId,
    body: ClubUpdate,
    _user: User = _admin,
):
    club = await Club.get(club_id)
    if not club:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Club not found")

    update_data = body.model_dump(exclude_none=True)

    # One-time slug editing: only allow if slug hasn't already been confirmed (tracked by slug_locked flag)
    if "slug" in update_data:
        new_slug = update_data["slug"].upper()
        if getattr(club, "slug_locked", False):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Club slug has already been edited once and cannot be changed again."
            )
        # Check uniqueness
        existing_with_slug = await Club.find_one(Club.slug == new_slug)
        if existing_with_slug and str(existing_with_slug.id) != str(club_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "Slug already in use by another club.")
        update_data["slug"] = new_slug
        update_data["slug_locked"] = True  # mark as locked after first edit

    # If deactivating club, cascade to all users belonging to this club
    if update_data.get("is_active") is False and club.is_active is True:
        await User.find(
            User.club_id == club_id,
            User.is_active == True,
        ).update_many({"$set": {"is_active": False}})

    if update_data:
        await club.set(update_data)
        club = await Club.get(club_id)

    return _club_response(club)


@router.patch("/clubs/{club_id}/toggle-active", response_model=ClubResponse)
async def toggle_club_active(club_id: PydanticObjectId, _user: User = _admin):
    club = await Club.get(club_id)
    if not club:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Club not found")

    club.is_active = not club.is_active
    if club.is_active is False:
        await User.find(User.club_id == club_id).update_many({"$set": {"is_active": False}})

    await club.save()
    return _club_response(club)


@router.get("/clubs/{club_id}/users", response_model=List[UserResponse])
async def get_club_users(club_id: PydanticObjectId, _user: User = _admin):
    club = await Club.get(club_id)
    if not club:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Club not found")

    users = await User.find(User.club_id == club_id).to_list()
    return [_user_response(u) for u in users]


@router.delete("/clubs/{club_id}", status_code=204)
async def delete_club(club_id: PydanticObjectId, _user: User = _admin):
    """Delete a club and cascade-delete its associated coordinator user(s)."""
    club = await Club.get(club_id)
    if not club:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Club not found")

    # Delete associated club coordinator(s) to avoid orphan accounts
    coordinator_users = await User.find(
        User.club_id == club_id,
        User.role == UserRole.CLUB_COORDINATOR,
    ).to_list()
    for cu in coordinator_users:
        await cu.delete()

    # Delete all users linked to this club (guests, etc.)
    # Only delete coordinators to avoid accidentally removing students
    # already handled above via CLUB_COORDINATOR filter

    await club.delete()
    return None


# ═══ PROFESSIONAL SOCIETIES ═════════════════════════════════════════════════


@router.post("/professional-societies", response_model=SocietyResponse, status_code=201)
async def create_professional_society(body: SocietyCreate, _user: User = _admin):
    slug_upper = body.slug.upper()

    if await ProfessionalSociety.find_one(ProfessionalSociety.slug == slug_upper):
        raise HTTPException(status.HTTP_409_CONFLICT, "Slug already exists")

    society = ProfessionalSociety(
        name=body.name,
        slug=slug_upper,
        contact_email=body.contact_email,
    )
    await society.insert()

    return _society_response(society)


@router.get("/professional-societies", response_model=List[SocietyResponse])
async def list_professional_societies(
    is_active: Optional[bool] = None,
    search: Optional[str] = None,
    _user: User = _admin,
):
    query = {}
    if is_active is not None:
        query["is_active"] = is_active
    if search:
        import re
        pattern = re.compile(re.escape(search), re.IGNORECASE)
        query["$or"] = [{"name": pattern}, {"slug": pattern}]

    societies = await ProfessionalSociety.find(query).to_list()
    return [_society_response(s) for s in societies]


@router.get("/professional-societies/{society_id}", response_model=SocietyResponse)
async def get_professional_society(society_id: PydanticObjectId, _user: User = _admin):
    society = await ProfessionalSociety.get(society_id)
    if not society:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Professional Society not found")
    return _society_response(society)


@router.patch("/professional-societies/{society_id}", response_model=SocietyResponse)
async def update_professional_society(
    society_id: PydanticObjectId,
    body: SocietyUpdate,
    _user: User = _admin,
):
    society = await ProfessionalSociety.get(society_id)
    if not society:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Professional Society not found")

    update_data = body.model_dump(exclude_none=True)

    if "slug" in update_data:
        new_slug = update_data["slug"].upper()
        if getattr(society, "slug_locked", False):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Society slug has already been edited once and cannot be changed again."
            )
        existing_with_slug = await ProfessionalSociety.find_one(ProfessionalSociety.slug == new_slug)
        if existing_with_slug and str(existing_with_slug.id) != str(society_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "Slug already in use by another society.")
        update_data["slug"] = new_slug
        update_data["slug_locked"] = True

    if update_data.get("is_active") is False and society.is_active is True:
        await User.find(
            User.society_id == society_id,
            User.is_active == True,
        ).update_many({"$set": {"is_active": False}})

    if update_data:
        await society.set(update_data)
        society = await ProfessionalSociety.get(society_id)

    return _society_response(society)


@router.patch("/professional-societies/{society_id}/toggle-active", response_model=SocietyResponse)
async def toggle_professional_society_active(society_id: PydanticObjectId, _user: User = _admin):
    society = await ProfessionalSociety.get(society_id)
    if not society:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Professional Society not found")

    society.is_active = not society.is_active
    if society.is_active is False:
        await User.find(User.society_id == society_id).update_many({"$set": {"is_active": False}})

    await society.save()
    return _society_response(society)


@router.get("/professional-societies/{society_id}/users", response_model=List[UserResponse])
async def get_professional_society_users(society_id: PydanticObjectId, _user: User = _admin):
    society = await ProfessionalSociety.get(society_id)
    if not society:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Professional Society not found")

    users = await User.find(User.society_id == society_id).to_list()
    return [_user_response(u) for u in users]


@router.delete("/professional-societies/{society_id}", status_code=204)
async def delete_professional_society(society_id: PydanticObjectId, _user: User = _admin):
    society = await ProfessionalSociety.get(society_id)
    if not society:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Professional Society not found")

    coordinator_users = await User.find(
        User.society_id == society_id,
        User.role == UserRole.PROFESSIONAL_SOCIETY_COORDINATOR,
    ).to_list()
    for cu in coordinator_users:
        await cu.delete()

    await society.delete()
    return None




@router.post("/departments", response_model=DepartmentResponse, status_code=201)
async def create_department(body: DepartmentCreate, _user: User = _admin):
    normalized_name = _normalize_department_name(body.name)
    normalized_slug = _normalize_department_slug(body.slug)
    if not normalized_name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department name is required")
    if not normalized_slug:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department slug is required")
    if not re.fullmatch(r"[A-Z0-9]{2,20}", normalized_slug):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department slug must use uppercase letters and digits only")

    escaped_name = re.escape(normalized_name)
    escaped_slug = re.escape(normalized_slug)
    existing = await Department.find_one({
        "$or": [
            {"name": {"$regex": f"^{escaped_name}$", "$options": "i"}},
            {"slug": {"$regex": f"^{escaped_slug}$", "$options": "i"}},
        ]
    })
    if existing and existing.name.lower() == normalized_name.lower():
        raise HTTPException(status.HTTP_409_CONFLICT, "Department already exists")
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, "Department slug already exists")

    department = Department(name=normalized_name, slug=normalized_slug)
    await department.insert()
    return _department_response(department)


@router.get("/departments", response_model=List[DepartmentResponse])
async def list_departments(
    is_active: Optional[bool] = None,
    search: Optional[str] = None,
    _user: User = _admin,
):
    query = {}
    if is_active is not None:
        query["is_active"] = is_active
    if search:
        pattern = re.compile(re.escape(search), re.IGNORECASE)
        query["$or"] = [{"name": pattern}, {"slug": pattern}]

    departments = await Department.find(query).sort("name").to_list()

    # Backfill slug for legacy records that were created before slug support.
    for d in departments:
        if getattr(d, "slug", None):
            continue

        base_slug = _normalize_department_slug(getattr(d, "name", "")) or "DEPT"
        slug_candidate = base_slug[:20]
        suffix = 1
        while True:
            duplicate = await Department.find_one({"slug": slug_candidate})
            if not duplicate or duplicate.id == d.id:
                break
            suffix_str = str(suffix)
            keep = max(1, 20 - len(suffix_str))
            slug_candidate = f"{base_slug[:keep]}{suffix_str}"
            suffix += 1

        await d.set({"slug": slug_candidate})

    if departments:
        departments = await Department.find(query).sort("name").to_list()

    return [_department_response(d) for d in departments]


@router.patch("/departments/{department_id}", response_model=DepartmentResponse)
async def update_department(
    department_id: PydanticObjectId,
    body: DepartmentUpdate,
    _user: User = _admin,
):
    department = await Department.get(department_id)
    if not department:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Department not found")

    update_data = body.model_dump(exclude_none=True)

    if "name" in update_data:
        normalized_name = _normalize_department_name(update_data["name"])
        if not normalized_name:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department name is required")

        escaped = re.escape(normalized_name)
        duplicate = await Department.find_one({"name": {"$regex": f"^{escaped}$", "$options": "i"}})
        if duplicate and duplicate.id != department.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "Department already exists")

        old_name = department.name
        if normalized_name != old_name:
            update_data["name"] = normalized_name
            await User.find(User.department == old_name).update_many({"$set": {"department": normalized_name}})

    if "slug" in update_data:
        normalized_slug = _normalize_department_slug(update_data["slug"])
        if not normalized_slug:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department slug is required")
        if not re.fullmatch(r"[A-Z0-9]{2,20}", normalized_slug):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department slug must use uppercase letters and digits only")

        escaped_slug = re.escape(normalized_slug)
        duplicate_slug = await Department.find_one({"slug": {"$regex": f"^{escaped_slug}$", "$options": "i"}})
        if duplicate_slug and duplicate_slug.id != department.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "Department slug already exists")

        update_data["slug"] = normalized_slug

    if update_data:
        await department.set(update_data)

    updated = await Department.get(department_id)
    if not updated:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Department not found")
    return _department_response(updated)


@router.delete("/departments/{department_id}")
async def delete_department(department_id: PydanticObjectId, _user: User = _admin):
    department = await Department.get(department_id)
    if not department:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Department not found")

    if await User.find_one(User.department == department.name):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Department is assigned to existing users. Reassign them before deleting.",
        )

    await department.delete()
    return {"message": "Department deleted"}


# ═══ USERS ═══════════════════════════════════════════════════════════════════


@router.post("/users", response_model=UserResponse, status_code=201)
async def create_user(body: UserCreate, _user: User = _admin):
    username = body.username.strip()
    email = body.email.strip().lower()
    name = body.name.strip()
    if body.role == "faculty":
        password_input = (body.password or "").strip() or email
    else:
        password_input = (body.password or "").strip()
        if len(password_input) < 8:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Password must be at least 8 characters")

    # Uniqueness checks
    if await User.find_one(User.username == username):
        raise HTTPException(status.HTTP_409_CONFLICT, "Username already taken")
    if await User.find_one(User.email == email):
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already in use")

    # Club validation
    club_oid = None
    if body.club_id and body.role != "guest":
        club_oid = PydanticObjectId(body.club_id)
        club = await Club.get(club_oid)
        if not club or not club.is_active:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "Club not found or inactive",
            )

    # Professional society validation
    society_oid = None
    if body.society_id:
        society_oid = PydanticObjectId(body.society_id)
        society = await ProfessionalSociety.get(society_oid)
        if not society or not society.is_active:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "Professional Society not found or inactive",
            )

    # Event validation
    event_oid = None
    if body.event_id and body.role != "guest":
        event_oid = PydanticObjectId(body.event_id)
        event = await Event.get(event_oid)
        if not event:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
        if club_oid and event.club_id != club_oid:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "Event does not belong to the specified club",
            )

    # Student registration_number uniqueness
    if body.role == "student" and body.registration_number:
        if await User.find_one(
            User.registration_number == body.registration_number
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Registration number already registered",
            )

    department_name = None
    department_names = None
    if body.role in ["dept_coordinator", "hod", "student", "tutor", "faculty"]:
        if body.role == "hod":
            raw_departments = list(body.departments or [])
            if body.department:
                raw_departments.append(body.department)

            resolved_departments = []
            seen_departments = set()
            for raw_dep in raw_departments:
                resolved = await _resolve_department_name(raw_dep)
                if not resolved:
                    continue
                key = resolved.lower()
                if key in seen_departments:
                    continue
                seen_departments.add(key)
                resolved_departments.append(resolved)

            if not resolved_departments:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "At least one department is required for HOD role")

            department_names = resolved_departments
            department_name = resolved_departments[0]
        else:
            department_name = await _resolve_department_name(body.department)
            if not department_name:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department is required for this role")

    # Enforce only one HOD account per department assignment.
    if body.role == "hod":
        for dep_name in (department_names or []):
            existing_hod = await User.find_one(
                {
                    "$and": [
                        {"role": UserRole.HOD.value},
                        {
                            "$or": [
                                {"department": dep_name},
                                {"departments": dep_name},
                            ]
                        },
                    ]
                }
            )
            if existing_hod:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"HOD already exists for department '{dep_name}'",
                )

    new_user = User(
        username=username,
        name=name,
        email=email,
        password_hash=hash_password(password_input),
        role=UserRole(body.role),
        first_login_completed=(body.role not in {"faculty", "tutor", "hod", "principal", "club_coordinator", "professional_society_coordinator"}),
        is_active=body.is_active,
        club_id=club_oid,
        society_id=society_oid,
        event_id=event_oid,
        department=department_name,
        departments=department_names if body.role == "hod" else None,
        registration_number=body.registration_number.strip() if body.registration_number and body.role not in ["guest", "club_coordinator", "dept_coordinator", "tutor", "faculty", "professional_society_coordinator"] else None,
        batch=body.batch.strip() if body.batch and body.role not in ["guest", "club_coordinator", "dept_coordinator", "hod", "faculty", "professional_society_coordinator"] else None,
        section=body.section.strip() if body.section and body.role not in ["guest", "club_coordinator", "dept_coordinator", "hod", "faculty", "professional_society_coordinator"] else None,
    )
    await new_user.insert()

    if new_user.role == UserRole.TUTOR and new_user.is_active:
        await _assign_class_students_to_tutor(
            new_user,
            new_user.department or "",
            new_user.batch or "",
            new_user.section or "",
        )
    elif new_user.role == UserRole.STUDENT:
        class_tutor = await _find_tutor_for_class(
            new_user.department,
            new_user.batch,
            new_user.section,
        )
        await _link_student_to_tutor(new_user, class_tutor)

    return _user_response(new_user)


@router.post("/users/bulk-import", status_code=200)
async def bulk_import_students(
    file: UploadFile = File(...),
    _user: User = _admin,
):
    """Import multiple students from an .xlsx file.

        Expected columns (case-insensitive, in any order):
            name, email, username, password, department, registration_number, batch, section
        Optional:
            tutor_email  (used to map imported students to tutor accounts)

    Returns: { created: int, skipped: int, errors: [ { row: int, reason: str } ] }
    """
    if not file.filename.endswith(".xlsx"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only .xlsx files are accepted")

    import openpyxl
    contents = await file.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
        ws = wb.active
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Could not parse the Excel file. Ensure it is a valid .xlsx.")

    # Read headers from row 1, normalize to lowercase
    header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
    if not header_row:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Excel file is empty or has no header row")
    headers = [str(h).strip().lower() if h is not None else "" for h in header_row]

    REQUIRED = {"name", "email", "username", "password", "department", "registration_number", "batch", "section"}
    missing = REQUIRED - set(headers)
    if missing:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Missing required columns: {', '.join(sorted(missing))}. Found: {', '.join(h for h in headers if h)}"
        )

    def col(row_vals, field):
        try:
            idx = headers.index(field)
            v = row_vals[idx]
            return _excel_cell_text(v)
        except (ValueError, IndexError):
            return ""

    created = 0
    skipped = 0
    errors = []

    for row_idx, row_vals in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        # Skip fully empty rows
        if _excel_row_is_empty(row_vals):
            continue

        name      = col(row_vals, "name")
        email     = col(row_vals, "email").lower()
        username  = col(row_vals, "username")
        password  = col(row_vals, "password")
        dept      = col(row_vals, "department")
        reg_no    = col(row_vals, "registration_number")
        batch     = col(row_vals, "batch")
        section   = col(row_vals, "section")
        tutor_email = col(row_vals, "tutor_email").lower()

        try:
            # Validate required fields
            missing_fields = [f for f, v in [
                ("name", name), ("email", email), ("username", username),
                ("password", password), ("department", dept),
                ("registration_number", reg_no), ("batch", batch), ("section", section)
            ] if not v]
            if missing_fields:
                raise ValueError(f"Missing: {', '.join(missing_fields)}")

            if len(password) < 8:
                raise ValueError("Password must be at least 8 characters")

            if not email.endswith("@psgitech.ac.in"):
                raise ValueError(f"Student email '{email}' must be a @psgitech.ac.in address")

            if tutor_email and not tutor_email.endswith("@psgitech.ac.in"):
                raise ValueError(f"Tutor email '{tutor_email}' must be a @psgitech.ac.in address")

            resolved_dept = await _resolve_department_name(dept)
            if not resolved_dept:
                raise ValueError("Department is required")

            tutor = None
            if tutor_email:
                tutor = await _find_tutor_by_email(tutor_email)
                if not tutor:
                    raise ValueError(f"Tutor email '{tutor_email}' not found")
            tutor = await _find_tutor_for_class(resolved_dept, batch, section) or tutor

            # Uniqueness checks
            if await User.find_one(User.username == username):
                skipped += 1
                errors.append({"row": row_idx, "reason": f"Username '{username}' already exists — skipped"})
                continue
            if await User.find_one(User.email == email):
                skipped += 1
                errors.append({"row": row_idx, "reason": f"Email '{email}' already exists — skipped"})
                continue
            if await User.find_one(User.registration_number == reg_no):
                skipped += 1
                errors.append({"row": row_idx, "reason": f"Registration number '{reg_no}' already exists — skipped"})
                continue

            # Create User
            new_user = User(
                username=username,
                name=name,
                email=email,
                password_hash=hash_password(password),
                role=UserRole.STUDENT,
                is_active=True,
                department=resolved_dept,
                registration_number=reg_no,
                batch=batch,
                section=section,
            )
            await new_user.insert()

            await _link_student_to_tutor(new_user, tutor)

            created += 1

        except ValueError as ve:
            skipped += 1
            errors.append({"row": row_idx, "reason": str(ve)})
        except Exception as exc:
            skipped += 1
            errors.append({"row": row_idx, "reason": f"Unexpected error: {exc}"})

    return {"created": created, "skipped": skipped, "errors": errors}


@router.get("/users/bulk-import-tutors/sample")
async def download_tutor_import_sample(_user: User = _admin):
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Tutors"

    headers = ["name", "username", "email", "password", "department", "batch", "section"]
    ws.append(headers)
    ws.append(["Jane Tutor", "jane_tutor", "jane.tutor@example.com", "Passw0rd!", "CSE", "2024-2028", "A"])

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)

    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=tutor_bulk_import_sample.xlsx"},
    )


@router.post("/users/bulk-import-tutors", status_code=200)
async def bulk_import_tutors(
    file: UploadFile = File(...),
    _user: User = _admin,
):
    if not file.filename.endswith(".xlsx"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only .xlsx files are accepted")

    import openpyxl
    contents = await file.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
        ws = wb.active
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Could not parse the Excel file. Ensure it is a valid .xlsx.")

    header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
    if not header_row:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Excel file is empty or has no header row")

    headers = [str(h).strip().lower() if h is not None else "" for h in header_row]
    required = {"name", "username", "email", "password", "department", "batch", "section"}
    missing = required - set(headers)
    if missing:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Missing required columns: {', '.join(sorted(missing))}. Found: {', '.join(h for h in headers if h)}",
        )

    def col(row_vals, field):
        try:
            idx = headers.index(field)
            v = row_vals[idx]
            return _excel_cell_text(v)
        except (ValueError, IndexError):
            return ""

    created = 0
    skipped = 0
    errors = []

    for row_idx, row_vals in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if _excel_row_is_empty(row_vals):
            continue

        name = col(row_vals, "name")
        username = col(row_vals, "username")
        email = col(row_vals, "email").lower()
        password = col(row_vals, "password")
        department = col(row_vals, "department")
        batch = col(row_vals, "batch")
        section = col(row_vals, "section")

        try:
            missing_fields = [
                f for f, v in [
                    ("name", name),
                    ("username", username),
                    ("email", email),
                    ("password", password),
                    ("department", department),
                    ("batch", batch),
                    ("section", section),
                ] if not v
            ]
            if missing_fields:
                raise ValueError(f"Missing: {', '.join(missing_fields)}")

            if len(password) < 8:
                raise ValueError("Password must be at least 8 characters")

            if not email.endswith("@psgitech.ac.in"):
                raise ValueError(f"Tutor email '{email}' must be a @psgitech.ac.in address")

            resolved_dept = await _resolve_department_name(department)
            if not resolved_dept:
                raise ValueError("Department is required")

            if await User.find_one(User.username == username):
                skipped += 1
                errors.append({"row": row_idx, "reason": f"Username '{username}' already exists — skipped"})
                continue

            if await User.find_one(User.email == email):
                skipped += 1
                errors.append({"row": row_idx, "reason": f"Email '{email}' already exists — skipped"})
                continue

            tutor = User(
                username=username,
                name=name,
                email=email,
                password_hash=hash_password(password),
                role=UserRole.TUTOR,
                first_login_completed=False,
                is_active=True,
                department=resolved_dept,
                batch=batch.strip(),
                section=section.strip().upper(),
            )
            await tutor.insert()
            await _assign_class_students_to_tutor(
                tutor,
                tutor.department,
                tutor.batch,
                tutor.section,
            )
            created += 1

        except ValueError as ve:
            skipped += 1
            errors.append({"row": row_idx, "reason": str(ve)})
        except Exception as exc:
            skipped += 1
            errors.append({"row": row_idx, "reason": f"Unexpected error: {exc}"})

    return {"created": created, "skipped": skipped, "errors": errors}


@router.get("/users/bulk-import-faculty/sample")
async def download_faculty_import_sample(_user: User = _admin):
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Faculty"

    headers = [
        "name",
        "faculty id",
        "email",
        "department",
        "username (faculty id)",
        "password (faculty id)",
    ]
    ws.append(headers)
    ws.append([
        "Dr. Jane Doe",
        "FAC101",
        "jane.doe@psgitech.ac.in",
        "Computer Science and Engineering",
        "FAC101",
        "FAC101",
    ])

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)

    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=faculty_bulk_import_sample.xlsx"},
    )


@router.post("/users/bulk-import-faculty", status_code=200)
async def bulk_import_faculty(
    file: UploadFile = File(...),
    _user: User = _admin,
):
    if not file.filename.endswith(".xlsx"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only .xlsx files are accepted")

    import openpyxl
    contents = await file.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
        ws = wb.active
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Could not parse the Excel file. Ensure it is a valid .xlsx.")

    header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
    if not header_row:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Excel file is empty or has no header row")

    raw_headers = [re.sub(r"\s+", " ", str(h).strip().lower()) if h is not None else "" for h in header_row]

    exact_required_headers = [
        "name",
        "faculty id",
        "email",
        "department",
        "username (faculty id)",
        "password (faculty id)",
    ]

    non_empty_headers = [h for h in raw_headers if h]
    missing = [h for h in exact_required_headers if h not in non_empty_headers]
    unexpected = [h for h in non_empty_headers if h not in exact_required_headers]

    if missing or unexpected:
        error_parts = []
        if missing:
            error_parts.append(f"Missing required header(s): {', '.join(missing)}")
        if unexpected:
            error_parts.append(f"Unexpected header(s): {', '.join(unexpected)}")
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"{'; '.join(error_parts)}. The following excel headers only should be accepted: {', '.join(exact_required_headers)}",
        )

    name_idx = raw_headers.index("name")
    fac_id_idx = raw_headers.index("faculty id")
    email_idx = raw_headers.index("email")
    dept_idx = raw_headers.index("department")
    user_idx = raw_headers.index("username (faculty id)")
    pass_idx = raw_headers.index("password (faculty id)")

    def get_cell(row_vals, idx):
        if idx >= 0 and idx < len(row_vals):
            return _excel_cell_text(row_vals[idx])
        return ""

    created = 0
    skipped = 0
    errors = []

    for row_idx, row_vals in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if _excel_row_is_empty(row_vals):
            continue

        name = get_cell(row_vals, name_idx)
        faculty_id = get_cell(row_vals, fac_id_idx)
        email = get_cell(row_vals, email_idx).lower()
        department = get_cell(row_vals, dept_idx)
        username = get_cell(row_vals, user_idx)
        password = get_cell(row_vals, pass_idx)

        try:
            missing_fields = [
                field for field, value in [
                    ("name", name),
                    ("faculty id", faculty_id),
                    ("email", email),
                    ("department", department),
                    ("username (faculty id)", username),
                    ("password (faculty id)", password),
                ] if not value
            ]
            if missing_fields:
                raise ValueError(f"Missing: {', '.join(missing_fields)}")

            if not email.endswith("@psgitech.ac.in"):
                raise ValueError(f"Faculty email '{email}' must be a @psgitech.ac.in address")

            resolved_dept = await _resolve_department_name(department)
            if not resolved_dept:
                raise ValueError(f"Invalid department '{department}'")

            if await User.find_one(User.username == username):
                skipped += 1
                errors.append({"row": row_idx, "reason": f"Faculty ID/Username '{username}' already exists — skipped"})
                continue

            if await User.find_one(User.email == email):
                skipped += 1
                errors.append({"row": row_idx, "reason": f"Email '{email}' already exists — skipped"})
                continue

            faculty = User(
                username=username,
                name=name,
                email=email,
                password_hash=hash_password(password),
                role=UserRole.FACULTY,
                first_login_completed=False,
                is_active=True,
                department=resolved_dept,
            )
            await faculty.insert()
            created += 1

        except ValueError as ve:
            skipped += 1
            errors.append({"row": row_idx, "reason": str(ve)})
        except Exception as exc:
            skipped += 1
            errors.append({"row": row_idx, "reason": f"Unexpected error: {exc}"})

    return {"created": created, "skipped": skipped, "errors": errors}


@router.post("/tutors/{tutor_id}/students")
async def assign_tutor_students(
    tutor_id: PydanticObjectId,
    body: TutorStudentAssignRequest,
    _user: User = _admin,
):
    tutor = await User.get(tutor_id)
    if not tutor or tutor.role != UserRole.TUTOR:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tutor not found")

    created_or_updated = 0
    errors = []
    for idx, item in enumerate(body.students, start=1):
        try:
            await _assign_student_to_tutor(
                tutor=tutor,
                name=item.name,
                email=item.email,
                registration_number=item.registration_number,
            )
            created_or_updated += 1
        except Exception as exc:
            errors.append({"row": idx, "reason": str(exc)})

    return {
        "assigned": created_or_updated,
        "errors": errors,
    }


@router.post("/tutors/{tutor_id}/students/import")
async def bulk_import_tutor_students(
    tutor_id: PydanticObjectId,
    file: UploadFile = File(...),
    _user: User = _admin,
):
    tutor = await User.get(tutor_id)
    if not tutor or tutor.role != UserRole.TUTOR:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tutor not found")

    if not file.filename.endswith(".xlsx"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only .xlsx files are accepted")

    import openpyxl
    contents = await file.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
        ws = wb.active
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Could not parse the Excel file. Ensure it is a valid .xlsx.")

    header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
    if not header_row:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Excel file is empty or has no header row")

    raw_headers = [str(h).strip() if h is not None else "" for h in header_row]
    norm_headers = [re.sub(r"[^a-z0-9]", "", h.lower()) for h in raw_headers]

    def idx_for(*aliases: str) -> int:
        for alias in aliases:
            alias_norm = re.sub(r"[^a-z0-9]", "", alias.lower())
            if alias_norm in norm_headers:
                return norm_headers.index(alias_norm)
        return -1

    name_idx = idx_for("name", "student_name")
    email_idx = idx_for("email", "student_email")
    reg_idx = idx_for("registration number", "registration_number", "reg_no", "registrationno")

    if name_idx < 0 or email_idx < 0 or reg_idx < 0:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Missing required columns: name, email, registration number",
        )

    assigned = 0
    skipped = 0
    errors = []

    for row_idx, row_vals in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if _excel_row_is_empty(row_vals):
            continue

        name = _excel_cell_text(row_vals[name_idx]) if name_idx < len(row_vals) else ""
        email = (_excel_cell_text(row_vals[email_idx]) if email_idx < len(row_vals) else "").lower()
        reg_no = _excel_cell_text(row_vals[reg_idx]) if reg_idx < len(row_vals) else ""

        if not name or not email or not reg_no:
            skipped += 1
            errors.append({"row": row_idx, "reason": "Missing name/email/registration number"})
            continue

        try:
            await _assign_student_to_tutor(
                tutor=tutor,
                name=name,
                email=email,
                registration_number=reg_no,
            )
            assigned += 1
        except Exception as exc:
            skipped += 1
            errors.append({"row": row_idx, "reason": str(exc)})

    return {
        "assigned": assigned,
        "skipped": skipped,
        "errors": errors,
    }


@router.post("/tutors/{tutor_id}/reassign")
async def reassign_tutor_students(
    tutor_id: PydanticObjectId,
    body: TutorReassignRequest,
    _user: User = _admin,
):
    from_tutor = await User.get(tutor_id)
    if not from_tutor or from_tutor.role != UserRole.TUTOR:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Source tutor not found")

    to_tutor = await User.get(body.new_tutor_id)
    if not to_tutor or to_tutor.role != UserRole.TUTOR:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Target tutor not found")

    if from_tutor.id == to_tutor.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Source and target tutor cannot be the same")

    target_emails = set()
    if body.student_emails:
        target_emails.update(e.strip().lower() for e in body.student_emails if e and e.strip())
    if body.student_ids:
        st_oids = []
        for sid in body.student_ids:
            try:
                st_oids.append(PydanticObjectId(sid))
            except Exception:
                pass
        if st_oids:
            st_users = await User.find({"_id": {"$in": st_oids}}).to_list()
            target_emails.update((u.email or "").strip().lower() for u in st_users if u.email)

    import re
    now = datetime.utcnow()
    moved = 0

    if target_emails:
        email_patterns = [re.compile(f"^{re.escape(e)}$", re.IGNORECASE) for e in target_emails]
        existing_docs = await StudentCredit.find({"student_email": {"$in": email_patterns}}).to_list()
        updated_emails = set()
        for doc in existing_docs:
            updates = {
                "tutor_email": to_tutor.email,
                "last_updated": now,
            }
            if not doc.department and to_tutor.department:
                updates["department"] = to_tutor.department
            if not doc.batch and to_tutor.batch:
                updates["batch"] = to_tutor.batch
            if not doc.section and to_tutor.section:
                updates["section"] = to_tutor.section

            await doc.set(updates)
            if doc.student_email:
                updated_emails.add(doc.student_email.strip().lower())
            moved += 1

        missing_emails = target_emails - updated_emails
        if missing_emails:
            missing_patterns = [re.compile(f"^{re.escape(e)}$", re.IGNORECASE) for e in missing_emails]
            users_missing = await User.find({
                "email": {"$in": missing_patterns},
                "role": UserRole.STUDENT,
            }).to_list()
            for u in users_missing:
                await StudentCredit(
                    student_email=u.email.strip().lower(),
                    tutor_email=to_tutor.email,
                    registration_number=u.registration_number or "",
                    student_name=u.name,
                    department=u.department or to_tutor.department,
                    batch=u.batch or to_tutor.batch,
                    section=u.section or to_tutor.section,
                    total_credits=0,
                    credit_history=[],
                    last_updated=now,
                ).insert()
                moved += 1

        # Reassign pending verification submissions of moved students to the new tutor
        await ManualCreditSubmission.find({
            "student_email": {"$in": email_patterns},
            "status": ManualSubmissionStatus.PENDING,
        }).update_many({"$set": {"tutor_email": to_tutor.email}})
    else:
        tutor_pattern = re.compile(f"^{re.escape(from_tutor.email.strip())}$", re.IGNORECASE)
        mapped = await StudentCredit.find({"tutor_email": tutor_pattern}).to_list()
        for doc in mapped:
            updates = {
                "tutor_email": to_tutor.email,
                "last_updated": now,
            }
            if not doc.department and to_tutor.department:
                updates["department"] = to_tutor.department
            if not doc.batch and to_tutor.batch:
                updates["batch"] = to_tutor.batch
            if not doc.section and to_tutor.section:
                updates["section"] = to_tutor.section

            await doc.set(updates)
            moved += 1

        # Reassign all pending submissions of from_tutor to the new tutor
        await ManualCreditSubmission.find({
            "tutor_email": tutor_pattern,
            "status": ManualSubmissionStatus.PENDING,
        }).update_many({"$set": {"tutor_email": to_tutor.email}})

    return {
        "moved": moved,
        "from_tutor": from_tutor.email,
        "to_tutor": to_tutor.email,
    }


@router.post("/students/assign-tutor")
async def assign_unassigned_students_to_tutor(
    body: TutorReassignRequest,
    _user: User = _admin,
):
    """Assign selected, currently unassigned students to a tutor."""
    tutor = await User.get(body.new_tutor_id)
    if not tutor or tutor.role != UserRole.TUTOR:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tutor not found")

    student_ids = []
    for student_id in body.student_ids or []:
        try:
            student_ids.append(PydanticObjectId(student_id))
        except Exception:
            continue

    if not student_ids:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "At least one student is required")

    students = await User.find({
        "_id": {"$in": student_ids},
        "role": UserRole.STUDENT,
    }).to_list()

    assigned = 0
    skipped = 0
    assigned_emails = []
    now = datetime.utcnow()

    for student in students:
        email = (student.email or "").strip().lower()
        if not email:
            skipped += 1
            continue

        credit = await StudentCredit.find_one(StudentCredit.student_email == email)
        if credit and credit.tutor_email:
            skipped += 1
            continue

        if credit:
            await credit.set({
                "tutor_email": tutor.email,
                "last_updated": now,
            })
        else:
            await StudentCredit(
                student_email=email,
                tutor_email=tutor.email,
                registration_number=student.registration_number or "",
                student_name=student.name,
                department=student.department,
                batch=student.batch,
                section=student.section,
                total_credits=0,
                credit_history=[],
                last_updated=now,
            ).insert()

        assigned += 1
        assigned_emails.append(email)

    if assigned_emails:
        import re
        email_patterns = [re.compile(f"^{re.escape(email)}$", re.IGNORECASE) for email in assigned_emails]
        await ManualCreditSubmission.find({
            "student_email": {"$in": email_patterns},
            "status": ManualSubmissionStatus.PENDING,
        }).update_many({"$set": {"tutor_email": tutor.email}})

    return {
        "assigned": assigned,
        "skipped": skipped,
        "tutor": tutor.email,
    }


@router.post("/tutors/{tutor_id}/classes", response_model=UserResponse)
async def add_tutor_class(
    tutor_id: PydanticObjectId,
    body: TutorClassRequest,
    _user: User = _admin,
):
    tutor = await User.get(tutor_id)
    if not tutor or tutor.role != UserRole.TUTOR:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tutor not found")

    resolved_dept = await _resolve_department_name(body.department)
    if not resolved_dept:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department is required")

    batch = body.batch.strip()
    section = body.section.strip().upper()
    if not batch or not section:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Batch and Section are required")

    if not tutor.department:
        tutor.department = resolved_dept
        tutor.batch = batch
        tutor.section = section

    assigned = list(tutor.assigned_classes or [])
    exists = any(
        (c.get("department") or "").lower() == resolved_dept.lower() and
        (c.get("batch") or "").lower() == batch.lower() and
        (c.get("section") or "").lower() == section.lower()
        for c in assigned
    ) or (
        (tutor.department or "").lower() == resolved_dept.lower() and
        (tutor.batch or "").lower() == batch.lower() and
        (tutor.section or "").lower() == section.lower()
    )

    if not exists:
        assigned.append({
            "department": resolved_dept,
            "batch": batch,
            "section": section,
        })
        tutor.assigned_classes = assigned

    await tutor.save()

    if body.assign_unassigned_students:
        await _assign_class_students_to_tutor(
            tutor,
            resolved_dept,
            batch,
            section,
            replace_existing=False,
        )

    return _user_response(tutor)


@router.delete("/tutors/{tutor_id}/classes", response_model=UserResponse)
async def remove_tutor_class(
    tutor_id: PydanticObjectId,
    department: str = Query(...),
    batch: str = Query(...),
    section: str = Query(...),
    _user: User = _admin,
):
    tutor = await User.get(tutor_id)
    if not tutor or tutor.role != UserRole.TUTOR:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tutor not found")

    assigned = [
        c for c in (tutor.assigned_classes or [])
        if not (
            (c.get("department") or "").lower() == department.strip().lower() and
            (c.get("batch") or "").lower() == batch.strip().lower() and
            (c.get("section") or "").lower() == section.strip().lower()
        )
    ]
    tutor.assigned_classes = assigned

    if (
        (tutor.department or "").lower() == department.strip().lower() and
        (tutor.batch or "").lower() == batch.strip().lower() and
        (tutor.section or "").lower() == section.strip().lower()
    ):
        if assigned:
            tutor.department = assigned[0]["department"]
            tutor.batch = assigned[0]["batch"]
            tutor.section = assigned[0]["section"]
        else:
            tutor.department = None
            tutor.batch = None
            tutor.section = None

    await tutor.save()
    return _user_response(tutor)


@router.post("/faculty/{faculty_id}/make-role", response_model=UserResponse)
async def make_faculty_tutor(
    faculty_id: PydanticObjectId,
    body: FacultyRoleRequest,
    _user: User = _admin,
):
    user = await User.get(faculty_id)
    if not user:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Faculty user not found")
    if user.role not in (UserRole.FACULTY, UserRole.TUTOR):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"User with role '{user.role}' cannot be assigned this role")

    resolved_dept = await _resolve_department_name(body.department)
    if not resolved_dept:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department is required")

    if body.role == "hod":
        existing_hod = await User.find_one({
            "$and": [
                {"role": UserRole.HOD.value},
                {"$or": [{"department": resolved_dept}, {"departments": resolved_dept}]},
                {"_id": {"$ne": user.id}},
            ]
        })
        if existing_hod and not body.replace_existing_hod:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"HOD already exists for department '{resolved_dept}'",
            )
        if existing_hod:
            remaining_departments = [
                dep for dep in (existing_hod.departments or [])
                if dep.lower() != resolved_dept.lower()
            ]
            if remaining_departments:
                existing_hod.departments = remaining_departments
                existing_hod.department = remaining_departments[0]
            else:
                existing_hod.role = UserRole.FACULTY
                existing_hod.departments = None
                existing_hod.department = None
            await existing_hod.save()

        user.role = UserRole.HOD
        user.department = resolved_dept
        user.departments = [resolved_dept]
        user.batch = None
        user.section = None
        user.assigned_classes = None
        await user.save()
        return _user_response(user)

    batch = (body.batch or "").strip()
    section = (body.section or "").strip().upper()
    if not batch or not section:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Batch and Section are required")

    # Upgrade/update role to TUTOR
    user.role = UserRole.TUTOR
    user.department = resolved_dept
    user.batch = batch
    user.section = section

    # Ensure assigned_classes contains this class
    assigned = list(user.assigned_classes or [])
    exists = any(
        (c.get("department") or "").lower() == resolved_dept.lower() and
        (c.get("batch") or "").lower() == batch.lower() and
        (c.get("section") or "").lower() == section.lower()
        for c in assigned
    )
    if not exists:
        assigned.append({
            "department": resolved_dept,
            "batch": batch,
            "section": section,
        })
    user.assigned_classes = assigned
    await user.save()

    # Tutor assignment owns the class roster: transfer all matching students,
    # including students previously linked to another tutor.
    await _assign_class_students_to_tutor(user, resolved_dept, batch, section)

    return _user_response(user)


@router.get("/users", response_model=List[UserResponse])
async def list_users(
    role: Optional[str] = None,
    club_id: Optional[str] = None,
    society_id: Optional[str] = None,
    department: Optional[str] = None,
    is_active: Optional[bool] = None,
    search: Optional[str] = None,
    _user: User = _admin,
):
    filters = []
    if role:
        # Tutors and HODs inherit faculty permissions, so include them in the
        # Faculty management view while preserving their primary role.
        if role == UserRole.FACULTY.value:
            filters.append({"role": {"$in": [UserRole.FACULTY.value, UserRole.TUTOR.value, UserRole.HOD.value]}})
        else:
            filters.append({"role": role})
    if club_id:
        filters.append({"club_id": PydanticObjectId(club_id)})
    if society_id:
        filters.append({"society_id": PydanticObjectId(society_id)})
    if department:
        filters.append({"$or": [{"department": department}, {"departments": department}]})
    if is_active is not None:
        filters.append({"is_active": is_active})
    if search:
        import re
        pattern = re.compile(re.escape(search), re.IGNORECASE)
        filters.append(
            {
                "$or": [
                    {"name": pattern},
                    {"username": pattern},
                    {"email": pattern},
                ]
            }
        )

    query = {"$and": filters} if len(filters) > 1 else (filters[0] if filters else {})

    users = await User.find(query).to_list()
    responses = [_user_response(u) for u in users]

    has_students = any(u.role == UserRole.STUDENT for u in users)
    if has_students:
        tutors = await User.find(User.role == UserRole.TUTOR).to_list()
        tutor_by_email = {(t.email or "").strip().lower(): t for t in tutors if t.email}

        student_emails = [
            (u.email or "").strip().lower()
            for u in users
            if u.role == UserRole.STUDENT and u.email
        ]
        credits = (
            await StudentCredit.find({"student_email": {"$in": student_emails}}).to_list()
            if student_emails
            else []
        )
        credit_by_email = {
            (c.student_email or "").strip().lower(): c
            for c in credits
            if c.student_email
        }

        user_by_id = {str(u.id): u for u in users}
        for resp in responses:
            if resp.role != "student":
                continue
            u = user_by_id.get(resp.id)
            if not u:
                continue
            sc = credit_by_email.get((u.email or "").strip().lower())
            tutor = None
            if sc and sc.tutor_email:
                tutor = tutor_by_email.get(sc.tutor_email.strip().lower())

            if tutor:
                resp.tutor_id = str(tutor.id)
                resp.tutor_name = tutor.name
                resp.tutor_email = tutor.email
                resp.tutor_username = tutor.username
            elif sc and sc.tutor_email:
                resp.tutor_email = sc.tutor_email
                resp.tutor_name = sc.tutor_email

    return responses


@router.get("/users/{user_id}/club-memberships")
async def get_student_club_memberships(
    user_id: PydanticObjectId,
    _user: User = _admin,
):
    """Return all club memberships (any status) for a given student user."""
    student = await User.get(user_id)
    if not student or student.role != UserRole.STUDENT:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Student not found")

    memberships = await StudentClubMembership.find(
        StudentClubMembership.student_id == student.id
    ).sort("-applied_at").to_list()

    return [
        {
            "id": str(m.id),
            "club_id": str(m.club_id),
            "club_name": m.club_name or "",
            "status": m.status.value,
            "applied_at": m.applied_at,
            "updated_at": m.updated_at,
        }
        for m in memberships
    ]


@router.get("/student-certificates/search")
async def search_student_certificates(
    q: str = Query(..., min_length=1),
    _user: User = _admin,
):
    query_text = q.strip()
    if not query_text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Search query is required")

    pattern = re.compile(re.escape(query_text), re.IGNORECASE)

    students = await User.find({
        "role": UserRole.STUDENT,
        "$or": [
            {"name": pattern},
            {"email": pattern},
            {"registration_number": pattern},
        ],
    }).to_list()

    if not students:
        credits = await StudentCredit.find({
            "$or": [
                {"student_email": {"$regex": f"^{re.escape(query_text.lower())}$", "$options": "i"}},
                {"registration_number": query_text},
            ]
        }).to_list()
        emails = {c.student_email for c in credits if c.student_email}
        if emails:
            students = await User.find({"role": UserRole.STUDENT, "email": {"$in": list(emails)}}).to_list()

    results = []
    for student in students:
        email = (student.email or "").strip().lower()
        reg_no = (student.registration_number or "").strip()

        generated_certs = await Certificate.find({
            "snapshot.email": {"$regex": f"^{re.escape(email)}$", "$options": "i"},
        }).sort("-issued_at").to_list()

        manual_submissions = await ManualCreditSubmission.find({
            "student_email": {"$regex": f"^{re.escape(email)}$", "$options": "i"},
        }).sort("-submitted_at").to_list()

        credit_doc = await StudentCredit.find_one({
            "$or": [
                {"student_email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}},
                {"registration_number": reg_no} if reg_no else {"_id": None},
            ]
        })

        credit_points_by_cert: dict[str, int] = {}
        if credit_doc:
            for entry in credit_doc.credit_history or []:
                if entry.cert_number:
                    credit_points_by_cert[entry.cert_number] = int(entry.points_awarded or 0)

        certificates = []
        for cert in generated_certs:
            certificates.append({
                "source_type": "generated",
                "cert_number": cert.cert_number,
                "event_name": cert.snapshot.event_name if cert.snapshot else "",
                "club_name": cert.snapshot.club_name if cert.snapshot else "",
                "status": cert.status.value,
                "issued_at": cert.issued_at,
                "credit_points": int(credit_points_by_cert.get(cert.cert_number, 0)),
            })

        for submission in manual_submissions:
            cert_number = f"STU-MANUAL-{str(submission.id)[-8:].upper()}"
            certificates.append({
                "source_type": "manual_upload",
                "cert_number": cert_number,
                "event_name": "Student Manual Submission",
                "club_name": "Student Upload",
                "status": submission.status.value,
                "issued_at": submission.submitted_at,
                "credit_points": int(submission.points_awarded or 0),
            })

        certificates.sort(key=lambda item: item.get("issued_at") or datetime.min, reverse=True)

        results.append({
            "student": _user_response(student),
            "total_certificates": len(certificates),
            "generated_count": len(generated_certs),
            "manual_upload_count": len(manual_submissions),
            "verified_manual_count": sum(1 for s in manual_submissions if s.status == ManualSubmissionStatus.VERIFIED),
            "certificates": certificates,
        })

    return {
        "query": query_text,
        "count": len(results),
        "results": results,
    }


@router.get("/tutors/mapping-summary")
async def tutor_mapping_summary(
    _user: User = _admin,
):
    tutors = await User.find(User.role == UserRole.TUTOR).to_list()
    active_students = await User.find(
        User.role == UserRole.STUDENT,
        User.is_active == True,
    ).to_list()
    active_student_emails = {
        (s.email or "").strip().lower()
        for s in active_students
        if (s.email or "").strip()
    }

    credits = await StudentCredit.find_all().to_list()

    mapped_by_tutor = {}
    for credit in credits:
        student_email = (credit.student_email or "").strip().lower()
        if student_email not in active_student_emails:
            continue
        email = (credit.tutor_email or "").strip().lower()
        if not email:
            continue
        mapped_by_tutor[email] = mapped_by_tutor.get(email, 0) + 1

    items = []
    total_mapped = 0
    for tutor in tutors:
        tutor_email = (tutor.email or "").strip().lower()
        mapped_count = int(mapped_by_tutor.get(tutor_email, 0))
        total_mapped += mapped_count
        items.append(
            {
                "id": str(tutor.id),
                "name": tutor.name,
                "email": tutor.email,
                "department": tutor.department,
                "batch": tutor.batch,
                "section": tutor.section,
                "mapped_students": mapped_count,
            }
        )

    items.sort(key=lambda x: x["mapped_students"], reverse=True)

    return {
        "total_tutors": len(tutors),
        "total_mapped_students": total_mapped,
        "items": items,
    }


@router.get("/users/{user_id}", response_model=UserResponse)
async def get_user(user_id: PydanticObjectId, _user: User = _admin):
    target = await User.get(user_id)
    if not target:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return _user_response(target)


@router.patch("/users/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: PydanticObjectId,
    body: UserUpdate,
    _user: User = _admin,
):
    target = await User.get(user_id)
    if not target:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    updates = body.model_dump(exclude_none=True)
    old_class = _class_key(target.department, target.batch, target.section)

    if target.role == UserRole.HOD and "departments" in updates:
        requested_departments = [str(department).strip() for department in updates["departments"] if str(department).strip()]
        if not requested_departments:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "An HOD must be assigned to at least one department")

        resolved_departments = []
        for department in requested_departments:
            resolved_department = await _resolve_department_name(department)
            if not resolved_department:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Department '{department}' was not found")
            if resolved_department not in resolved_departments:
                resolved_departments.append(resolved_department)

        updates["departments"] = resolved_departments
        updates["department"] = resolved_departments[0]

    if "society_id" in updates:
        updates["society_id"] = PydanticObjectId(updates["society_id"]) if updates["society_id"] else None

    if target.role in {UserRole.TUTOR, UserRole.STUDENT} and "department" in updates:
        resolved_department = await _resolve_department_name(updates["department"])
        if not resolved_department:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Department was not found")
        updates["department"] = resolved_department
    if target.role in {UserRole.TUTOR, UserRole.STUDENT}:
        if "batch" in updates:
            updates["batch"] = updates["batch"].strip()
        if "section" in updates:
            updates["section"] = updates["section"].strip().upper()

    # Username uniqueness check
    if "username" in updates and updates["username"] != target.username:
        if await User.find_one(User.username == updates["username"]):
            raise HTTPException(status.HTTP_409_CONFLICT, "Username already taken")

    # Email uniqueness check
    if "email" in updates and updates["email"] != target.email:
        if await User.find_one(User.email == updates["email"]):
            raise HTTPException(status.HTTP_409_CONFLICT, "Email already in use")

    if updates:
        await target.set(updates)

    new_class = _class_key(target.department, target.batch, target.section)
    if target.role == UserRole.TUTOR and new_class != old_class and all(new_class):
        await _assign_class_students_to_tutor(
            target,
            target.department or "",
            target.batch or "",
            target.section or "",
        )
    elif target.role == UserRole.STUDENT and new_class != old_class:
        class_tutor = await _find_tutor_for_class(
            target.department,
            target.batch,
            target.section,
        )
        await _link_student_to_tutor(target, class_tutor, clear_if_missing=True)

    return _user_response(target)


@router.patch("/users/{user_id}/toggle-active", response_model=UserResponse)
async def toggle_user_active(user_id: PydanticObjectId, _user: User = _admin):
    target = await User.get(user_id)
    if not target:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if target.role == UserRole.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cannot toggle the super admin account")

    target.is_active = not target.is_active
    await target.save()
    return _user_response(target)


@router.post("/users/{user_id}/reset-password")
async def reset_user_password(user_id: PydanticObjectId, _user: User = _admin):
    target = await User.get(user_id)
    if not target:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    tmp_pw = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(12))
    target.password_hash = hash_password(tmp_pw)
    if target.role in {UserRole.TUTOR, UserRole.HOD, UserRole.PRINCIPAL}:
        target.first_login_completed = False
    await target.save()

    return {"message": "Password reset successfully", "temp_password": tmp_pw}

@router.delete("/users/{user_id}")
async def delete_user(user_id: PydanticObjectId, _user: User = _admin):
    target = await User.get(user_id)
    if not target:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if target.role == UserRole.SUPER_ADMIN:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Cannot delete the super admin account",
        )

    user_email = (target.email or "").strip().lower()

    # Remove student credit profile, club memberships and manual submissions when deleting a student account.
    if target.role == UserRole.STUDENT and user_email:
        await StudentCredit.find(StudentCredit.student_email == user_email).delete()
        await StudentClubMembership.find(StudentClubMembership.student_email == user_email).delete()
        await ManualCreditSubmission.find(ManualCreditSubmission.student_email == user_email).delete()

    # Detach tutor mappings when deleting a tutor account.
    if target.role == UserRole.TUTOR and user_email:
        email_pattern = re.compile(f"^{re.escape(user_email)}$", re.IGNORECASE)
        await StudentCredit.find({"tutor_email": email_pattern}).update_many(
            {
                "$set": {
                    "tutor_email": None,
                    "last_updated": datetime.utcnow(),
                }
            }
        )
        await ManualCreditSubmission.find({
            "tutor_email": email_pattern,
            "status": ManualSubmissionStatus.PENDING,
        }).update_many({"$set": {"tutor_email": ""}})

    await target.delete()
    return {"message": "User deleted successfully"}


class BulkDeleteUsersRequest(BaseModel):
    user_ids: List[PydanticObjectId]


@router.post("/users/bulk-delete")
async def bulk_delete_users(payload: BulkDeleteUsersRequest, _user: User = _admin):
    if not payload.user_ids:
        return {"message": "No users provided", "deleted_count": 0}

    targets = await User.find({"_id": {"$in": payload.user_ids}}).to_list()
    deletable = [u for u in targets if u.role != UserRole.SUPER_ADMIN]
    if not deletable:
        return {"message": "No eligible users to delete", "deleted_count": 0}

    student_emails = [
        (u.email or "").strip().lower()
        for u in deletable
        if u.role == UserRole.STUDENT and u.email
    ]
    tutor_emails = [
        (u.email or "").strip().lower()
        for u in deletable
        if u.role == UserRole.TUTOR and u.email
    ]

    if student_emails:
        await StudentCredit.find({"student_email": {"$in": student_emails}}).delete()
        await StudentClubMembership.find({"student_email": {"$in": student_emails}}).delete()
        await ManualCreditSubmission.find({"student_email": {"$in": student_emails}}).delete()

    if tutor_emails:
        tutor_patterns = [re.compile(f"^{re.escape(email)}$", re.IGNORECASE) for email in tutor_emails]
        await StudentCredit.find({"tutor_email": {"$in": tutor_patterns}}).update_many(
            {
                "$set": {
                    "tutor_email": None,
                    "last_updated": datetime.utcnow(),
                }
            }
        )
        await ManualCreditSubmission.find({
            "tutor_email": {"$in": tutor_patterns},
            "status": ManualSubmissionStatus.PENDING,
        }).update_many({"$set": {"tutor_email": ""}})

    deletable_ids = [u.id for u in deletable]
    await User.find({"_id": {"$in": deletable_ids}}).delete()

    return {
        "message": f"Successfully deleted {len(deletable_ids)} users",
        "deleted_count": len(deletable_ids),
    }



@router.post("/users/purge-inactive")
async def purge_inactive_users(
    dry_run: bool = Query(False),
    older_than_days: Optional[int] = Query(None, ge=0),
    _user: User = _admin,
):
    filters = [
        User.is_active == False,
        User.role != UserRole.SUPER_ADMIN,
    ]
    cutoff = None
    if older_than_days is not None:
        cutoff = datetime.utcnow() - timedelta(days=int(older_than_days))
        filters.append(User.created_at <= cutoff)

    inactive_users = await User.find(*filters).to_list()
    if not inactive_users:
        return {
            "message": "No inactive users matched the purge criteria.",
            "dry_run": dry_run,
            "older_than_days": older_than_days,
            "matched_users": 0,
            "deleted_users": 0,
            "student_credit_docs_deleted": 0,
            "student_credit_mappings_cleared": 0,
            "matched_roles": {},
        }

    role_counts = {}
    user_ids = []
    student_emails = []
    tutor_emails = []

    for user in inactive_users:
        role_key = user.role.value
        role_counts[role_key] = role_counts.get(role_key, 0) + 1
        user_ids.append(user.id)
        email = (user.email or "").strip().lower()
        if not email:
            continue
        if user.role == UserRole.STUDENT:
            student_emails.append(email)
        elif user.role == UserRole.TUTOR:
            tutor_emails.append(email)

    if dry_run:
        return {
            "message": "Dry run completed. No records were deleted.",
            "dry_run": True,
            "older_than_days": older_than_days,
            "cutoff_utc": cutoff,
            "matched_users": len(user_ids),
            "deleted_users": 0,
            "student_credit_docs_deleted": 0,
            "student_credit_mappings_cleared": 0,
            "matched_roles": role_counts,
        }

    student_credit_docs_deleted = 0
    if student_emails:
        student_email_set = list(set(student_emails))
        student_credit_docs_deleted = await StudentCredit.find(
            {"student_email": {"$in": student_email_set}}
        ).count()
        if student_credit_docs_deleted > 0:
            await StudentCredit.find(
                {"student_email": {"$in": student_email_set}}
            ).delete()

    student_credit_mappings_cleared = 0
    if tutor_emails:
        tutor_email_set = list(set(tutor_emails))
        student_credit_mappings_cleared = await StudentCredit.find(
            {"tutor_email": {"$in": tutor_email_set}}
        ).count()
        if student_credit_mappings_cleared > 0:
            await StudentCredit.find(
                {"tutor_email": {"$in": tutor_email_set}}
            ).update_many(
                {
                    "$set": {
                        "tutor_email": None,
                        "last_updated": datetime.utcnow(),
                    }
                }
            )

    deleted_users = len(user_ids)
    await User.find({"_id": {"$in": user_ids}}).delete()

    return {
        "message": "Inactive users purged successfully.",
        "dry_run": False,
        "older_than_days": older_than_days,
        "cutoff_utc": cutoff,
        "matched_users": len(user_ids),
        "deleted_users": deleted_users,
        "student_credit_docs_deleted": student_credit_docs_deleted,
        "student_credit_mappings_cleared": student_credit_mappings_cleared,
        "matched_roles": role_counts,
    }


# ═══ CERTIFICATES ════════════════════════════════════════════════════════════


@router.get("/certificates")
async def list_certificates(
    club_id: Optional[str] = None,
    event_id: Optional[str] = None,
    cert_status: Optional[CertStatus] = Query(None, alias="status"),
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    _user: User = _admin,
):
    query = {}
    if club_id:
        query["club_id"] = PydanticObjectId(club_id)
    if event_id:
        query["event_id"] = PydanticObjectId(event_id)
    if cert_status:
        query["status"] = cert_status.value
    if date_from or date_to:
        date_q = {}
        if date_from:
            date_q["$gte"] = date_from
        if date_to:
            date_q["$lte"] = date_to
        query["issued_at"] = date_q

    skip = (page - 1) * page_size
    certs = await Certificate.find(query).skip(skip).limit(page_size).to_list()
    total = await Certificate.find(query).count()
    return {"total": total, "page": page, "page_size": page_size, "items": [
        {"id": str(c.id), "cert_number": c.cert_number, "status": c.status.value,
         "snapshot": c.snapshot.model_dump(), "issued_at": c.issued_at}
        for c in certs
    ]}


@router.patch("/certificates/{cert_number}/revoke")
async def revoke_certificate(cert_number: str, admin: User = _admin):
    cert = await Certificate.find_one(Certificate.cert_number == cert_number)
    if not cert:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Certificate not found")

    if cert.status == CertStatus.EMAILED:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Emailed certificates cannot be revoked",
        )

    if cert.status == CertStatus.REVOKED:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Certificate is already revoked")

    await cert.set({
        "status": CertStatus.REVOKED,
        "revoked_at": datetime.utcnow(),
        "revoked_by": admin.id,
    })
    return {"message": f"Certificate {cert_number} revoked"}


# ═══ SCAN LOGS ═══════════════════════════════════════════════════════════════


@router.get("/scan-logs")
async def list_scan_logs(
    cert_number: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    _user: User = _admin,
):
    query = {}
    if cert_number:
        query["cert_number"] = cert_number
    if date_from or date_to:
        date_q = {}
        if date_from:
            date_q["$gte"] = date_from
        if date_to:
            date_q["$lte"] = date_to
        query["scanned_at"] = date_q

    skip = (page - 1) * page_size
    logs = await ScanLog.find(query).skip(skip).limit(page_size).to_list()
    total = await ScanLog.find(query).count()
    return {"total": total, "page": page, "items": [
        {"id": str(l.id), "cert_number": l.cert_number, "ip_address": l.ip_address,
         "user_agent": l.user_agent, "scanned_at": l.scanned_at}
        for l in logs
    ]}


@router.get("/activity")
async def recent_activity(_user: User = _admin):
    certs = await Certificate.find_all().sort("-issued_at").limit(20).to_list()

    return [
        {
            "action": "Certificate Issued",
            "actor": cert.snapshot.name if cert.snapshot else "Unknown",
            "target": cert.snapshot.event_name if cert.snapshot else "",
            "cert_number": cert.cert_number,
            "timestamp": cert.issued_at,
            "club_name": cert.snapshot.club_name if cert.snapshot else "",
        }
        for cert in certs
    ]


# ═══ CREDIT RULES ════════════════════════════════════════════════════════════


@router.get("/credit-rules", response_model=List[CreditRuleResponse])
async def get_credit_rules(_user: User = _admin):
    rules = await CreditRule.find_all().to_list()
    return [CreditRuleResponse(id=str(r.id), cert_type=r.cert_type, points=r.points,
                               max_certificates=r.max_certificates,
                               updated_by=str(r.updated_by) if r.updated_by else None,
                               updated_at=r.updated_at) for r in rules]


@router.put("/credit-rules")
async def upsert_credit_rules(body: CreditRulesUpdateRequest, admin: User = _admin):
    recalculation = {"students_updated": 0, "certificates_updated": 0, "points_adjusted": 0}
    for rule in body.rules:
        existing = await _find_credit_rule(rule.cert_type)
        if existing:
            previous_cap = existing.max_certificates
            updates = {
                "cert_type": rule.cert_type,
                "points": rule.points,
                "updated_by": admin.id,
                "updated_at": datetime.utcnow(),
            }
            if "max_certificates" in rule.model_fields_set:
                updates["max_certificates"] = rule.max_certificates
            await existing.set(updates)
            if (
                "max_certificates" in rule.model_fields_set
                and previous_cap != rule.max_certificates
            ):
                result = await recalculate_credit_rule_cap(existing)
                for key in recalculation:
                    recalculation[key] += result[key]
        else:
            created = await CreditRule(
                cert_type=rule.cert_type,
                points=rule.points,
                max_certificates=rule.max_certificates,
                updated_by=admin.id,
                updated_at=datetime.utcnow(),
            ).insert()
            if "max_certificates" in rule.model_fields_set and rule.max_certificates is not None:
                result = await recalculate_credit_rule_cap(created)
                for key in recalculation:
                    recalculation[key] += result[key]
    return {
        "message": (
            f"{len(body.rules)} credit rules upserted. "
            f"Recalculated {recalculation['certificates_updated']} existing certificate entries; "
            f"{recalculation['points_adjusted']} credit points adjusted."
        ),
        **recalculation,
    }


@router.delete("/credit-rules/{rule_id}")
async def delete_credit_rule(rule_id: PydanticObjectId, _user: User = _admin):
    rule = await CreditRule.get(rule_id)
    if not rule:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Credit rule not found")

    await rule.delete()
    return {"message": f"Credit rule '{rule.cert_type}' deleted"}


@router.post("/credits/reset")
async def reset_credit_points(body: CreditResetRequest, admin: User = _admin):
    semester = body.semester.strip()
    if not semester:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Semester is required")

    if not verify_password(body.admin_password, admin.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid super admin password")

    previous_semester = await get_current_semester()

    student_credit_docs = await StudentCredit.find_all().to_list()
    student_docs_updated = 0
    history_semester_backfilled = 0
    for doc in student_credit_docs:
        history_changed = False
        updated_history = []
        if previous_semester:
            for entry in doc.credit_history or []:
                if not entry.semester:
                    history_changed = True
                    history_semester_backfilled += 1
                    updated_history.append(entry.model_copy(update={"semester": previous_semester}))
                else:
                    updated_history.append(entry)
            if history_changed:
                await doc.set({"credit_history": updated_history})

        if int(doc.total_credits or 0) == 0:
            continue
        await doc.set({
            "total_credits": 0,
            "last_updated": datetime.utcnow(),
        })
        student_docs_updated += 1

    await set_current_semester(semester, updated_by=admin.email)

    return {
        "message": f"Current semester set to {semester}. Current semester totals reset to 0.",
        "semester": semester,
        "student_documents_updated": student_docs_updated,
        "history_semester_backfilled": history_semester_backfilled,
        "requested_by": admin.email,
    }


# ═══ PLATFORM STATS ══════════════════════════════════════════════════════════


@router.get("/stats")
async def platform_stats(_user: User = _admin):
    """Return aggregated platform-wide statistics for the admin overview dashboard."""
    from datetime import time as _time

    # Today 00:00:00 — support both UTC and IST (UTC+5:30) bounds so today's emails are counted accurately
    now_utc = datetime.utcnow()
    ist_now = now_utc + timedelta(hours=5, minutes=30)
    ist_today_start = ist_now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)
    today_start = min(now_utc.replace(hour=0, minute=0, second=0, microsecond=0), ist_today_start)

    # ── Simple counts ────────────────────────────────────────────────────
    total_clubs = await Club.find(Club.is_active == True).count()
    total_users = await User.find(
        User.role != UserRole.SUPER_ADMIN,
        User.is_active == True,
    ).count()
    total_students = await User.find(
        User.role == UserRole.STUDENT,
        User.is_active == True,
    ).count()
    club_certificates = await Certificate.find_all().count()
    dept_certificates = await DeptCertificate.find_all().count()
    guest_sessions = await GuestSession.find_all().to_list()
    guest_certificates = sum(len(session.guest_generated_certs or []) for session in guest_sessions)
    total_certificates = club_certificates + dept_certificates + guest_certificates

    club_certificates_today = await Certificate.find(
        {"issued_at": {"$gte": today_start}}
    ).count()

    dept_certificates_today = await DeptCertificate.find(
        {"created_at": {"$gte": today_start}}
    ).count()

    guest_sessions_today = await GuestSession.find(
        {"created_at": {"$gte": today_start}}
    ).to_list()
    guest_certificates_today = sum(
        len(session.guest_generated_certs or []) for session in guest_sessions_today
    )
    certificates_today = club_certificates_today + dept_certificates_today + guest_certificates_today

    # ── Count emails sent today across all modules (Clubs, Departments, Faculty/Guest) ──
    # 1. Club emails sent today
    club_emails_log = await EmailLog.find(
        {"sent_at": {"$gte": today_start}, "status": EmailStatus.SENT.value}
    ).count()
    club_certs_emailed = await Certificate.find(
        {"emailed_at": {"$gte": today_start}}
    ).count()

    # 2. Department emails sent today (genuine department events only)
    dept_emails_today = await DeptCertificate.find({
        "emailed_at": {"$gte": today_start},
        "department": {"$not": {"$regex": r"^(Faculty|Guest)\s+Ev(e|a)nt", "$options": "i"}},
    }).count()

    # 3. Faculty and Guest session emails sent today
    candidate_sessions = await GuestSession.find(
        {"$or": [
            {"guest_emails_sent": True},
            {"created_at": {"$gte": today_start}},
            {"guest_email_statuses": {"$elemMatch": {"status": {"$in": ["emailed", "sent"]}}}},
        ]}
    ).to_list()

    candidate_session_ids = [s.id for s in candidate_sessions]
    session_emails_in_log = 0
    if candidate_session_ids:
        session_emails_in_log = await EmailLog.find(
            {"certificate_id": {"$in": candidate_session_ids}, "sent_at": {"$gte": today_start}, "status": EmailStatus.SENT.value}
        ).count()

    guest_faculty_emails_today = 0
    for s in candidate_sessions:
        if s.guest_email_statuses:
            for entry in s.guest_email_statuses:
                if entry.get("status") in ("emailed", "sent"):
                    sent_at = entry.get("sent_at")
                    if isinstance(sent_at, str):
                        try:
                            sent_at_dt = datetime.fromisoformat(sent_at.replace("Z", "+00:00"))
                            if sent_at_dt.tzinfo:
                                sent_at_dt = sent_at_dt.astimezone(timezone.utc).replace(tzinfo=None)
                            if sent_at_dt >= today_start:
                                guest_faculty_emails_today += 1
                        except Exception:
                            if s.created_at and s.created_at >= today_start:
                                guest_faculty_emails_today += 1
                    elif isinstance(sent_at, datetime):
                        sent_dt = sent_at.replace(tzinfo=None) if sent_at.tzinfo else sent_at
                        if sent_dt >= today_start:
                            guest_faculty_emails_today += 1
                    elif not sent_at and s.created_at and s.created_at >= today_start:
                        guest_faculty_emails_today += 1
        elif s.guest_emails_sent and s.created_at and s.created_at >= today_start:
            guest_faculty_emails_today += len(s.guest_generated_certs or [])

    guest_dept_certs_emailed = await DeptCertificate.find({
        "emailed_at": {"$gte": today_start},
        "department": {"$regex": r"^(Faculty|Guest)\s+Ev(e|a)nt", "$options": "i"},
    }).count()

    effective_guest_emails = max(session_emails_in_log, guest_faculty_emails_today, guest_dept_certs_emailed)
    effective_club_emails = max(max(0, club_emails_log - session_emails_in_log), club_certs_emailed)

    emails_sent_today = effective_club_emails + dept_emails_today + effective_guest_emails

    certs_by_source = [
        {"slug": "clubs", "name": "Clubs", "count": club_certificates},
        {"slug": "departments", "name": "Departments", "count": dept_certificates},
        {"slug": "guest", "name": "Guest", "count": guest_certificates},
    ]

    def _summarize_status(status_counts: dict[str, int], mailed_count: int, total_count: int) -> str:
        if total_count > 0 and mailed_count == total_count:
            return "emailed"
        if status_counts.get("generated", 0) > 0:
            return "generated"
        if status_counts.get("pending", 0) > 0:
            return "pending"
        if status_counts.get("failed", 0) > 0:
            return "failed"
        if status_counts.get("revoked", 0) > 0:
            return "revoked"
        return "generated"

    grouped_recent: dict[tuple[str, str, str], dict] = {}

    recent_club_certs = await Certificate.find_all().sort("-issued_at").limit(1200).to_list()
    for cert in recent_club_certs:
        generated_at = cert.issued_at
        if not generated_at:
            continue
        source_name = (cert.snapshot.club_name or "Club").strip() or "Club"
        event_name = (cert.snapshot.event_name or "Club Event").strip() or "Club Event"
        key = ("club", source_name, event_name)
        bucket = grouped_recent.get(key)
        if not bucket:
            bucket = {
                "source_type": "club",
                "source_name": source_name,
                "event_name": event_name,
                "generated_at": generated_at,
                "count": 0,
                "mailed_count": 0,
                "status_counts": {},
            }
            grouped_recent[key] = bucket
        if generated_at > bucket["generated_at"]:
            bucket["generated_at"] = generated_at
        bucket["count"] += 1
        status_key = cert.status.value
        bucket["status_counts"][status_key] = bucket["status_counts"].get(status_key, 0) + 1
        if status_key == CertStatus.EMAILED.value:
            bucket["mailed_count"] += 1

    recent_dept_certs = await DeptCertificate.find_all().sort("-created_at").limit(1200).to_list()
    dept_event_ids: list[PydanticObjectId] = []
    for cert in recent_dept_certs:
        dept_str = (cert.department or "").strip()
        # Skip guest / faculty session certs stored in DeptCertificate
        if re.match(r"^(Faculty|Guest)\s+Ev(e|a)nt", dept_str, re.IGNORECASE):
            continue
        if cert.event_id:
            try:
                dept_event_ids.append(PydanticObjectId(cert.event_id))
            except Exception:
                continue

    dept_event_map: dict[str, str] = {}
    if dept_event_ids:
        events = await DeptEvent.find({"_id": {"$in": dept_event_ids}}).to_list()
        dept_event_map = {str(evt.id): evt.name for evt in events}

    for cert in recent_dept_certs:
        dept_str = (cert.department or "").strip()
        if re.match(r"^(Faculty|Guest)\s+Ev(e|a)nt", dept_str, re.IGNORECASE):
            continue
        generated_at = cert.created_at
        source_name = dept_str or "Department"
        event_name = dept_event_map.get(str(cert.event_id), "Department Event") if cert.event_id else "Department Event"
        key = ("department", source_name, event_name)
        bucket = grouped_recent.get(key)
        if not bucket:
            bucket = {
                "source_type": "department",
                "source_name": source_name,
                "event_name": event_name,
                "generated_at": generated_at,
                "count": 0,
                "mailed_count": 0,
                "status_counts": {},
            }
            grouped_recent[key] = bucket
        if generated_at > bucket["generated_at"]:
            bucket["generated_at"] = generated_at
        bucket["count"] += 1
        status_key = "emailed" if cert.emailed_at else "generated"
        bucket["status_counts"][status_key] = bucket["status_counts"].get(status_key, 0) + 1
        if cert.emailed_at:
            bucket["mailed_count"] += 1

    recent_guest_sessions = await GuestSession.find_all().sort("-created_at").limit(600).to_list()
    session_user_ids = []
    for s in recent_guest_sessions:
        if s.user_id:
            try:
                session_user_ids.append(PydanticObjectId(str(s.user_id)))
            except Exception:
                pass
    session_users = await User.find({"_id": {"$in": session_user_ids}}).to_list() if session_user_ids else []
    session_user_map = {str(u.id): u for u in session_users}

    for session in recent_guest_sessions:
        generated_count = len(session.guest_generated_certs or [])
        if generated_count <= 0:
            count_in_dept = await DeptCertificate.find(DeptCertificate.event_id == str(session.id)).count()
            if count_in_dept > 0:
                generated_count = count_in_dept
            else:
                continue

        u = session_user_map.get(str(session.user_id)) if session.user_id else None
        u_role = u.role if u else None
        is_fac = u_role in (UserRole.FACULTY, UserRole.TUTOR, UserRole.HOD) if u else (
            "faculty" in (session.event_name or "").lower()
        )
        source_type = "faculty" if is_fac else "guest"
        if is_fac:
            fac_id = (u.username if u else "").strip()
            fac_name = (u.name if u else "").strip()
            if fac_id and fac_name and fac_id.lower() != fac_name.lower():
                source_name = f"{fac_id} - {fac_name}"
            elif fac_name:
                source_name = fac_name
            elif fac_id:
                source_name = fac_id
            else:
                source_name = "Faculty Member"
        else:
            source_name = (u.name if u and u.name else (u.username if u else "Guest")).strip() or "Guest"

        default_event = "Faculty Event" if is_fac else "Guest Event"
        event_name = (session.event_name or default_event).strip() or default_event
        key = (source_type, source_name, event_name)
        bucket = grouped_recent.get(key)
        if not bucket:
            bucket = {
                "source_type": source_type,
                "source_name": source_name,
                "event_name": event_name,
                "generated_at": session.created_at,
                "count": 0,
                "mailed_count": 0,
                "status_counts": {},
            }
            grouped_recent[key] = bucket
        if session.created_at > bucket["generated_at"]:
            bucket["generated_at"] = session.created_at
        bucket["count"] += generated_count

        if session.guest_email_statuses:
            mailed_for_session = sum(
                1 for e in session.guest_email_statuses
                if e.get("status") in ("emailed", "sent")
            )
        elif session.guest_emails_sent:
            mailed_for_session = generated_count
        else:
            mailed_for_session = await DeptCertificate.find(
                DeptCertificate.event_id == str(session.id),
                DeptCertificate.emailed_at != None,
            ).count()

        bucket["mailed_count"] += mailed_for_session
        status_key = "emailed" if (session.guest_emails_sent or (bucket["mailed_count"] >= bucket["count"] and bucket["count"] > 0)) else "generated"
        bucket["status_counts"][status_key] = bucket["status_counts"].get(status_key, 0) + generated_count

    recent_certificates = []
    for bucket in grouped_recent.values():
        total = int(bucket["count"] or 0)
        mailed = int(bucket["mailed_count"] or 0)
        recent_certificates.append({
            "source_type": bucket["source_type"],
            "source_name": bucket["source_name"],
            "event_name": bucket["event_name"],
            "generated_at": bucket["generated_at"],
            "count": total,
            "mailed_count": mailed,
            "status": _summarize_status(bucket["status_counts"], mailed, total),
        })

    recent_certificates.sort(key=lambda x: x["generated_at"] or datetime.min, reverse=True)
    recent_certificates = recent_certificates[:12]

    return {
        "total_clubs": total_clubs,
        "total_users": total_users,
        "total_students": total_students,
        "total_certificates": total_certificates,
        "certificates_today": certificates_today,
        "emails_sent_today": emails_sent_today,
        "certs_by_source": certs_by_source,
        "recent_certificates": recent_certificates,
    }
