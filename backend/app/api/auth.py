"""
Auth API — simple email/password login with JWT tokens.

POST /auth/login        — email + password → token
GET  /auth/me           — validate token, return current user
POST /auth/setup        — create first admin (only if no users exist)
GET  /auth/users        — list all users (admin only)
POST /auth/users        — create a user (admin only)
PUT  /auth/users/{id}   — update user name/email/role/active (admin only)
POST /auth/change-password            — change your own password (any logged-in user)
POST /auth/users/{id}/reset-password  — set new password (admin only)
"""
import hmac
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt as _bcrypt
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from pydantic import BaseModel

from app.core.config import settings
from app.core.database import Database

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)


def _hash_pw(password: str) -> str:
    return _bcrypt.hashpw(password.encode(), _bcrypt.gensalt()).decode()


def _verify_pw(password: str, hashed: str) -> bool:
    return _bcrypt.checkpw(password.encode(), hashed.encode())

ALGORITHM = "HS256"

# ── Shared DB instance ────────────────────────────────────────────────────────
_db = Database()

async def get_db() -> Database:
    if _db._db is None:
        await _db.connect()
    return _db


# ── Token helpers ─────────────────────────────────────────────────────────────

def _make_token(user_id: int, email: str, role: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(hours=settings.TOKEN_EXPIRE_HOURS)
    return jwt.encode(
        {"sub": str(user_id), "email": email, "role": role, "exp": expire},
        settings.SECRET_KEY,
        algorithm=ALGORITHM,
    )


async def _get_current_user(
    token: Optional[str] = Depends(oauth2_scheme),
    db: Database = Depends(get_db),
) -> dict:
    """Dependency — validates JWT and returns the user row."""
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
        user_id = int(payload["sub"])
    except (JWTError, KeyError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    rows = await db._q("SELECT * FROM users WHERE id = ? AND active = 1", [user_id])
    if not rows:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    return rows[0]


async def _require_admin(user: dict = Depends(_get_current_user)) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


async def _lookup_active_user(db: Database, ident: str) -> Optional[dict]:
    """Resolve an identity string to an active user row — numeric id or email (case-insensitive)."""
    ident = (ident or "").strip()
    if not ident:
        return None
    if ident.isdigit():
        rows = await db._q("SELECT * FROM users WHERE id = ? AND active = 1", [int(ident)])
    else:
        rows = await db._q("SELECT * FROM users WHERE lower(email) = lower(?) AND active = 1", [ident])
    return rows[0] if rows else None


async def _resolve_actor(
    x_api_key: Optional[str],
    act_as: Optional[str],
    token: Optional[str],
    db: Database,
    *,
    allow_service_fallback: bool,
) -> dict:
    """Shared auth resolver. Precedence:
      1. A valid user JWT → that user (the office frontend path).
      2. The service API key + an X-Act-As-User header → the named rep (server-to-server
         callers like the MCP connector acting ON BEHALF OF a specific person).
      3. The service API key alone → the generic 'service' principal, only where
         allow_service_fallback is True (endpoints that don't need a specific person).
    The act-as header is only honoured together with a valid service key, so only a trusted
    server-side caller can assert an identity; it never escalates admin endpoints, which keep
    their own JWT-only `_get_current_user` guard."""
    # 1) JWT identity wins when present
    if token:
        try:
            payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
            user_id = int(payload["sub"])
        except (JWTError, KeyError, ValueError):
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        rows = await db._q("SELECT * FROM users WHERE id = ? AND active = 1", [user_id])
        if not rows:
            raise HTTPException(status_code=401, detail="User not found or inactive")
        return rows[0]

    # 2/3) Service key paths
    svc = settings.SERVICE_API_KEY
    service_ok = bool(svc and x_api_key and secrets.compare_digest(x_api_key, svc))
    if service_ok:
        if act_as:
            user = await _lookup_active_user(db, act_as)
            if not user:
                raise HTTPException(status_code=400,
                    detail=f"X-Act-As-User '{act_as}' did not match an active user")
            return user
        if allow_service_fallback:
            return {"id": 0, "email": "service", "role": "service", "name": "Service"}
        raise HTTPException(status_code=400,
            detail="This endpoint is per-user: supply a user JWT, or the service key with an X-Act-As-User header")

    raise HTTPException(status_code=401, detail="Not authenticated")


async def require_access(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    x_act_as_user: Optional[str] = Header(default=None, alias="X-Act-As-User"),
    token: Optional[str] = Depends(oauth2_scheme),
    db: Database = Depends(get_db),
) -> dict:
    """Gate for protected endpoints. Passes with EITHER a valid user JWT (office frontend) OR the
    service API key (server-to-server callers like the MCP connector). When the service key is
    accompanied by an X-Act-As-User header, the returned principal is that specific rep — so
    created-by / assignee attribution lands on the real person. Anonymous callers get 401; field
    (no-login) pages don't use this dependency."""
    return await _resolve_actor(x_api_key, x_act_as_user, token, db, allow_service_fallback=True)


async def current_actor(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    x_act_as_user: Optional[str] = Header(default=None, alias="X-Act-As-User"),
    token: Optional[str] = Depends(oauth2_scheme),
    db: Database = Depends(get_db),
) -> dict:
    """Like require_access but requires a CONCRETE person (JWT, or service key + X-Act-As-User).
    Used by per-user endpoints (e.g. 'my worklist') where a generic service principal makes no
    sense. The service key alone (no act-as) is rejected with 400."""
    return await _resolve_actor(x_api_key, x_act_as_user, token, db, allow_service_fallback=False)


async def optional_actor(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    x_act_as_user: Optional[str] = Header(default=None, alias="X-Act-As-User"),
    token: Optional[str] = Depends(oauth2_scheme),
    db: Database = Depends(get_db),
) -> Optional[dict]:
    """Resolve the actor if the request is authenticated, else return None — never raises. For
    endpoints open to both logged-in users and no-login field pages (e.g. push subscribe), so a
    signed-in user gets stamped while anonymous callers still work."""
    try:
        return await _resolve_actor(x_api_key, x_act_as_user, token, db, allow_service_fallback=True)
    except HTTPException:
        return None


# ── Pydantic models ───────────────────────────────────────────────────────────

# Divisions a user can belong to (many-per-user). is_default = pre-checked in the
# notify list for that division's conversations.
VALID_DIVISIONS = (
    "Construction",
    "Residential Maintenance",
    "Commercial Maintenance",
    "Irrigation",
)

class DivisionMembership(BaseModel):
    division:   str
    is_default: bool = False

class UserCreate(BaseModel):
    email:     str
    name:      str
    password:  str
    role:      str = "staff"
    phone:     Optional[str] = None
    divisions: Optional[list[DivisionMembership]] = None
    areas:     Optional[list[str]] = None   # access areas (app.api.permissions.AREAS)

class UserUpdate(BaseModel):
    name:      Optional[str] = None
    email:     Optional[str] = None
    role:      Optional[str] = None
    active:    Optional[bool] = None
    phone:     Optional[str] = None
    divisions: Optional[list[DivisionMembership]] = None
    areas:     Optional[list[str]] = None

class PasswordReset(BaseModel):
    password: str

class EmergencyReset(BaseModel):
    pin:      str
    email:    str
    password: str
    name:     str = "Admin"

class ChangePassword(BaseModel):
    current_password: str
    new_password:     str


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _clean_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    if not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Enter a valid email address")
    return email


# ── Welcome / credentials email ───────────────────────────────────────────────
# Unambiguous alphabet — no 0/O/1/l/I — so a temporary password is easy to type on a phone.
_TEMP_PW_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"


def _portal_base() -> str:
    return (getattr(settings, "PORTAL_BASE_URL", "") or "https://darios-ap.pages.dev").rstrip("/")


def _gen_temp_password(length: int = 10) -> str:
    return "".join(secrets.choice(_TEMP_PW_ALPHABET) for _ in range(length))


def _welcome_email_html(name: str, login_email: str, temp_pw: str) -> str:
    import html as _html
    e = _html.escape
    first = e((name or "there").split()[0] if name else "there")
    base = _portal_base()
    training_link = f"{base}/training"
    account_link = f"{base}/account"
    return f"""<div style="font-family:Arial,Helvetica,sans-serif;max-width:560px">
  <div style="background:#1f4d2b;color:#fff;padding:14px 18px;border-radius:10px 10px 0 0">
    <div style="font-size:17px;font-weight:800">Welcome to Darios training</div>
  </div>
  <div style="border:1px solid #e5e7eb;border-top:none;border-radius:0 0 10px 10px;padding:16px 18px;color:#111827;font-size:15px;line-height:1.5">
    <p style="margin:0 0 12px">Hi {first},</p>
    <p style="margin:0 0 12px">You have an account for your Darios training courses. Here are your sign-in details:</p>
    <table style="margin:0 0 14px;border-collapse:collapse;font-size:15px">
      <tr><td style="padding:4px 12px 4px 0;color:#6b7280">Username</td><td style="padding:4px 0;font-weight:700">{e(login_email)}</td></tr>
      <tr><td style="padding:4px 12px 4px 0;color:#6b7280">Temporary password</td><td style="padding:4px 0;font-weight:700;font-family:monospace;letter-spacing:0.5px">{e(temp_pw)}</td></tr>
    </table>
    <p style="margin:0 0 14px;background:#fef3c7;border:1px solid #fde68a;border-radius:8px;padding:10px 12px;color:#92400e">
      <b>Please change your password</b> the first time you sign in — open <b>My account &rarr; Change password</b>.
    </p>
    <p style="margin:0 0 4px"><a href="{e(training_link)}" style="display:inline-block;background:#1f4d2b;color:#fff;text-decoration:none;font-weight:700;padding:11px 18px;border-radius:8px">Sign in &amp; start training</a></p>
    <p style="margin:12px 0 0;font-size:13px;color:#6b7280">Your courses are under <b>My Work &rarr; Training</b>, and you can also reach them from the <b>Training</b> tile in the field app. It all works on your phone. Questions? Ask your supervisor.</p>
    <p style="margin:12px 0 0;font-size:12px;color:#9ca3af">Change your password here any time: {e(account_link)}</p>
  </div>
</div>"""


async def _send_welcome_email(user_row: dict, temp_pw: str) -> Optional[str]:
    """Email one person their username + temporary password. Returns the mailbox it sent from,
    or None if it couldn't be sent. Reuses the training mailer (sends from the training sender,
    paul@darios.ca by default, with the app-wide sender as a fallback)."""
    email = (user_row.get("email") or "").strip()
    if "@" not in email:
        return None
    from app.api.training import _Mailer   # lazy: training imports from this module
    html_body = _welcome_email_html(user_row.get("name") or "", email, temp_pw)
    return await _Mailer().email([email], "Your Darios training login", html_body,
                                 who=f"welcome user {user_row.get('id')}")


# ── Brute-force guard ─────────────────────────────────────────────────────────
# In-memory (single Railway instance): failed attempts per key within a window.
_FAILS: dict[str, list[float]] = {}


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() or (request.client.host if request.client else "?")


def _check_rate(keys: list[tuple[str, int, int]]) -> None:
    """keys = [(key, max_failures, window_seconds)]; 429 if any is over its limit."""
    now = time.time()
    for key, limit, window in keys:
        recent = [t for t in _FAILS.get(key, []) if t > now - window]
        _FAILS[key] = recent
        if len(recent) >= limit:
            raise HTTPException(status_code=429, detail="Too many attempts. Wait a few minutes and try again.")


def _record_fail(keys: list[tuple[str, int, int]]) -> None:
    now = time.time()
    for key, _, _ in keys:
        _FAILS.setdefault(key, []).append(now)


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/login")
async def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    db: Database = Depends(get_db),
):
    """Email + password → JWT access token."""
    limits = [(f"login:ip:{_client_ip(request)}", 30, 900),
              (f"login:email:{form.username.strip().lower()}", 10, 900)]
    _check_rate(limits)
    rows = await db._q(
        "SELECT * FROM users WHERE LOWER(email) = LOWER(?) AND active = 1",
        [form.username],
    )
    if not rows or not _verify_pw(form.password, rows[0]["password_hash"]):
        _record_fail(limits)
        raise HTTPException(status_code=401, detail="Invalid email or password")

    user = rows[0]
    await db._x(
        "UPDATE users SET last_login = ? WHERE id = ?",
        [datetime.now(timezone.utc).isoformat(), user["id"]],
    )
    token = _make_token(user["id"], user["email"], user["role"])
    logger.info(f"Login: {user['email']} (role={user['role']})")
    return {
        "access_token": token,
        "token_type":   "bearer",
        "id":           user["id"],
        "name":         user["name"],
        "email":        user["email"],
        "role":         user["role"],
        "phone":        user.get("phone"),
        "areas":        _areas_list(user),
    }


@router.get("/me")
async def me(user: dict = Depends(current_actor)):
    """Return the current actor — the JWT user, or the rep named via X-Act-As-User with the
    service key. Used by the frontend (token) and by the MCP connector to confirm identity."""
    return {
        "id":    user["id"],
        "email": user["email"],
        "name":  user.get("name"),
        "role":  user["role"],
        "areas": _areas_list(user),
    }


@router.post("/setup")
async def setup_first_admin(body: UserCreate, db: Database = Depends(get_db)):
    """
    Create the first admin user. Only works when no users exist yet.
    Call this once after deployment to bootstrap the account.
    """
    try:
        existing = await db._q("SELECT id FROM users LIMIT 1")
        if existing:
            raise HTTPException(status_code=403, detail="Setup already complete — use admin panel to add users")

        pw_hash = _hash_pw(body.password)
        uid = await db._x(
            "INSERT INTO users (email, name, password_hash, role) VALUES (?, ?, ?, ?)",
            [body.email.lower(), body.name, pw_hash, "admin"],
        )
        token = _make_token(uid, body.email.lower(), "admin")
        logger.info(f"First admin created: {body.email}")
        return {"access_token": token, "token_type": "bearer", "name": body.name, "role": "admin"}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("setup_first_admin failed")
        raise HTTPException(status_code=500, detail=f"Setup error: {exc}") from exc


async def _set_user_divisions(db: Database, user_id: int, divisions: list[DivisionMembership]):
    """Replace a user's division memberships with the provided list."""
    await db._x("DELETE FROM user_divisions WHERE user_id = ?", [user_id])
    for d in divisions:
        if d.division not in VALID_DIVISIONS:
            continue
        await db._x(
            """INSERT INTO user_divisions (user_id, division, is_default)
               VALUES (?, ?, ?)
               ON CONFLICT(user_id, division) DO UPDATE SET is_default = excluded.is_default""",
            [user_id, d.division, 1 if d.is_default else 0],
        )


async def _divisions_by_user(db: Database) -> dict[int, list[dict]]:
    """Return {user_id: [{division, is_default}, ...]} for all users."""
    try:
        rows = await db._q("SELECT user_id, division, is_default FROM user_divisions")
    except Exception:
        rows = []
    out: dict[int, list[dict]] = {}
    for r in rows or []:
        out.setdefault(r["user_id"], []).append(
            {"division": r["division"], "is_default": bool(r["is_default"])}
        )
    return out


def _areas_list(user: dict) -> list[str]:
    from app.api.permissions import AREAS, user_areas   # lazy: permissions imports this module
    held = user_areas(user)
    return [a for a in AREAS if a in held]


async def _set_user_areas(db: Database, user_id: int, areas: Optional[list[str]]) -> None:
    from app.api.permissions import parse_areas
    stored = parse_areas(areas)
    if stored is not None:
        await db._x("UPDATE users SET areas = ? WHERE id = ?", [stored, user_id])


@router.get("/users")
async def list_users(
    _: dict = Depends(_require_admin),
    db: Database = Depends(get_db),
):
    """List all users (admin only)."""
    try:   # aspire_contact_id / welcome_sent_at may not be migrated yet on an old DB
        rows = await db._q("SELECT id, email, name, phone, role, active, created_at, last_login, aspire_contact_id, welcome_sent_at FROM users ORDER BY name")
    except Exception:
        rows = await db._q("SELECT id, email, name, phone, role, active, created_at, last_login FROM users ORDER BY name")
    div_map = await _divisions_by_user(db)
    try:   # separate query: the areas column may not be migrated yet
        area_rows = await db._q("SELECT id, areas FROM users")
        stored = {r["id"]: r.get("areas") for r in area_rows or []}
    except Exception:
        stored = {}
    for r in rows or []:
        r["divisions"] = div_map.get(r["id"], [])
        r["areas"] = _areas_list({**r, "areas": stored.get(r["id"])})
    return {"users": rows}


@router.post("/users/link-aspire")
async def link_aspire_contacts(
    dry_run: bool = False,
    _: dict = Depends(_require_admin),
    db: Database = Depends(get_db),
):
    """Email-match app users to Aspire employees and store each match's ContactID on
    users.aspire_contact_id — the identity bridge so one person resolves across app login,
    task assignee, CX role owner, and Aspire crew/clock-in/job-lead. Admin-only, idempotent;
    run after adding staff. Pass ?dry_run=true to preview without writing. Returns the matches
    made, app users with no Aspire email match, and Aspire employees with no app user."""
    try:
        from app.services.aspire import AspireClient
        aspire = AspireClient(sandbox=settings.ASPIRE_DASHBOARD_SANDBOX)
        employees = await aspire.get_aspire_employees()
    except Exception as e:
        logger.warning(f"link-aspire: could not load Aspire employees: {e}")
        raise HTTPException(status_code=502, detail="Could not reach Aspire to load employees")

    # Aspire email → {ContactID, FullName}. Skip employees with no email or no ContactID.
    emp_by_email: dict[str, dict] = {}
    for e in employees:
        em = (e.get("Email") or "").strip().lower()
        cid = e.get("ContactID")
        if em and cid:
            emp_by_email[em] = {"contact_id": cid, "name": e.get("FullName") or ""}

    users = await db._q("SELECT id, email, name, aspire_contact_id FROM users WHERE active = 1")
    linked: list[dict] = []
    unchanged: list[dict] = []
    unmatched_users: list[dict] = []
    matched_emails: set[str] = set()

    for u in users or []:
        em = (u.get("email") or "").strip().lower()
        match = emp_by_email.get(em) if em else None
        if not match:
            unmatched_users.append({"id": u["id"], "name": u.get("name"), "email": u.get("email")})
            continue
        matched_emails.add(em)
        cid = match["contact_id"]
        entry = {"id": u["id"], "name": u.get("name"), "email": u.get("email"),
                 "aspire_contact_id": cid, "aspire_name": match["name"]}
        if u.get("aspire_contact_id") == cid:
            unchanged.append(entry)
            continue
        if not dry_run:
            await db._x("UPDATE users SET aspire_contact_id = ? WHERE id = ?", [cid, u["id"]])
        linked.append(entry)

    unmatched_employees = [
        {"contact_id": v["contact_id"], "name": v["name"], "email": k}
        for k, v in emp_by_email.items() if k not in matched_emails
    ]
    logger.info(f"link-aspire: {'preview' if dry_run else 'linked'} {len(linked)} "
                f"({len(unchanged)} already linked, {len(unmatched_users)} app users unmatched)")
    return {
        "dry_run": dry_run,
        "counts": {
            "app_users": len(users or []),
            "aspire_employees_with_email": len(emp_by_email),
            "linked": len(linked),
            "already_linked": len(unchanged),
            "unmatched_users": len(unmatched_users),
            "unmatched_employees": len(unmatched_employees),
        },
        "linked": linked,
        "already_linked": unchanged,
        "unmatched_users": unmatched_users,
        "unmatched_employees": sorted(unmatched_employees, key=lambda x: x["name"]),
    }


@router.post("/users")
async def create_user(
    body: UserCreate,
    _: dict = Depends(_require_admin),
    db: Database = Depends(get_db),
):
    """Create a new user (admin only)."""
    body.email = _clean_email(body.email)
    existing = await db._q("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", [body.email])
    if existing:
        raise HTTPException(status_code=409, detail="Email already exists")

    if body.role not in ("admin", "staff"):
        raise HTTPException(status_code=400, detail="Role must be admin or staff")

    pw_hash = _hash_pw(body.password)
    uid = await db._x(
        "INSERT INTO users (email, name, password_hash, role, phone) VALUES (?, ?, ?, ?, ?)",
        [body.email.lower(), body.name, pw_hash, body.role, body.phone or None],
    )
    if body.divisions is not None:
        await _set_user_divisions(db, uid, body.divisions)
    await _set_user_areas(db, uid, body.areas)
    logger.info(f"User created: {body.email} (role={body.role})")
    return {"id": uid, "email": body.email, "name": body.name, "role": body.role, "phone": body.phone}


@router.put("/users/{user_id}")
async def update_user(
    user_id: int,
    body: UserUpdate,
    _: dict = Depends(_require_admin),
    db: Database = Depends(get_db),
):
    """Update name, email, role, phone, or active status (admin only)."""
    rows = await db._q("SELECT * FROM users WHERE id = ?", [user_id])
    if not rows:
        raise HTTPException(status_code=404, detail="User not found")

    u = rows[0]
    new_name   = body.name   if body.name   is not None else u["name"]
    new_role   = body.role   if body.role   is not None else u["role"]
    new_active = int(body.active) if body.active is not None else u["active"]
    new_phone  = body.phone  if body.phone  is not None else u.get("phone")
    new_email  = u["email"]
    if body.email is not None and body.email.strip().lower() != (u["email"] or "").lower():
        new_email = _clean_email(body.email)
        taken = await db._q("SELECT id FROM users WHERE LOWER(email) = LOWER(?) AND id != ?",
                            [new_email, user_id])
        if taken:
            raise HTTPException(status_code=409, detail="Another user already has that email")

    if new_role not in ("admin", "staff"):
        raise HTTPException(status_code=400, detail="Role must be admin or staff")

    await db._x(
        "UPDATE users SET name = ?, email = ?, role = ?, active = ?, phone = ? WHERE id = ?",
        [new_name, new_email, new_role, new_active, new_phone or None, user_id],
    )
    if new_email != u["email"]:
        logger.info(f"User {user_id} email changed: {u['email']} -> {new_email}")
    if body.divisions is not None:
        await _set_user_divisions(db, user_id, body.divisions)
    await _set_user_areas(db, user_id, body.areas)
    return {"id": user_id, "name": new_name, "email": new_email, "role": new_role, "active": bool(new_active), "phone": new_phone}


@router.post("/emergency-reset")
async def emergency_reset(body: EmergencyReset, request: Request, db: Database = Depends(get_db)):
    """
    Emergency admin password reset — protected by ADMIN_RESET_PIN env var.
    Use this when locked out and no admin token is available.
    Creates user if not found, or updates password if found.
    """
    limits = [(f"reset:ip:{_client_ip(request)}", 5, 3600), ("reset:all", 20, 3600)]
    _check_rate(limits)
    pin = os.environ.get("ADMIN_RESET_PIN", "")
    if not pin or not hmac.compare_digest(body.pin.encode(), pin.encode()):
        _record_fail(limits)
        logger.warning(f"Emergency reset: wrong PIN from {_client_ip(request)} for {body.email}")
        raise HTTPException(status_code=403, detail="Invalid PIN")

    pw_hash = _hash_pw(body.password)
    rows = await db._q("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", [body.email])
    if rows:
        await db._x(
            "UPDATE users SET password_hash = ?, active = 1, role = 'admin' WHERE id = ?",
            [pw_hash, rows[0]["id"]],
        )
        uid = rows[0]["id"]
        logger.warning(f"Emergency password reset for {body.email}")
    else:
        uid = await db._x(
            "INSERT INTO users (email, name, password_hash, role) VALUES (?, ?, ?, 'admin')",
            [body.email.lower(), body.name, pw_hash],
        )
        logger.warning(f"Emergency admin created: {body.email}")

    token = _make_token(uid, body.email.lower(), "admin")
    return {"access_token": token, "token_type": "bearer", "name": body.name, "role": "admin"}


@router.post("/change-password")
async def change_password(
    body: ChangePassword,
    user: dict = Depends(_get_current_user),
    db:   Database = Depends(get_db),
):
    """Let any logged-in user change their own password."""
    limits = [(f"chpw:user:{user['id']}", 10, 900)]
    _check_rate(limits)
    rows = await db._q("SELECT * FROM users WHERE id = ?", [user["id"]])
    if not rows or not _verify_pw(body.current_password, rows[0]["password_hash"]):
        _record_fail(limits)
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters")
    pw_hash = _hash_pw(body.new_password)
    await db._x("UPDATE users SET password_hash = ? WHERE id = ?", [pw_hash, user["id"]])
    logger.info(f"Password changed for {user['email']}")
    return {"changed": True}


@router.post("/users/{user_id}/reset-password")
async def reset_password(
    user_id: int,
    body: PasswordReset,
    _: dict = Depends(_require_admin),
    db: Database = Depends(get_db),
):
    """Set a new password for any user (admin only)."""
    rows = await db._q("SELECT id FROM users WHERE id = ?", [user_id])
    if not rows:
        raise HTTPException(status_code=404, detail="User not found")

    pw_hash = _hash_pw(body.password)
    await db._x("UPDATE users SET password_hash = ? WHERE id = ?", [pw_hash, user_id])
    return {"reset": True}


class ProvisionTraining(BaseModel):
    name:  str
    email: str
    phone: Optional[str] = None


@router.post("/users/provision-training")
async def provision_training_user(
    body: ProvisionTraining,
    _: dict = Depends(_require_admin),
    db: Database = Depends(get_db),
):
    """Create a training-only account (access area = training) with a temporary password, then
    email the person their username + temp password + a request to change it. Admin only."""
    email = _clean_email(body.email)
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    existing = await db._q("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", [email])
    if existing:
        raise HTTPException(status_code=409,
                            detail="A user with that email already exists — use “Welcome email” on their row to re-send a login.")
    temp_pw = _gen_temp_password()
    uid = await db._x(
        "INSERT INTO users (email, name, password_hash, role, phone) VALUES (?, ?, ?, 'staff', ?)",
        [email, name, _hash_pw(temp_pw), body.phone or None],
    )
    await _set_user_areas(db, uid, ["training"])
    sent_from = await _send_welcome_email({"id": uid, "name": name, "email": email}, temp_pw)
    sent_at = None
    if sent_from:
        sent_at = datetime.now(timezone.utc).isoformat()
        await db._x("UPDATE users SET welcome_sent_at = ? WHERE id = ?", [sent_at, uid])
    logger.info(f"Training user provisioned: {email} (welcome email {'sent from ' + sent_from if sent_from else 'FAILED'})")
    return {"id": uid, "email": email, "name": name, "areas": ["training"],
            "sent": bool(sent_from), "from": sent_from, "welcome_sent_at": sent_at}


@router.post("/users/{user_id}/send-welcome")
async def send_welcome(
    user_id: int,
    _: dict = Depends(_require_admin),
    db: Database = Depends(get_db),
):
    """Email a user a fresh temporary password + welcome. The email is sent FIRST; the password is
    only changed if the email actually goes out, so a send failure never locks anyone out. Admin only."""
    rows = await db._q("SELECT id, name, email FROM users WHERE id = ?", [user_id])
    if not rows:
        raise HTTPException(status_code=404, detail="User not found")
    temp_pw = _gen_temp_password()
    sent_from = await _send_welcome_email(rows[0], temp_pw)
    if not sent_from:
        raise HTTPException(status_code=502,
                            detail="Couldn't send the email — check Email Settings. The password was left unchanged.")
    sent_at = datetime.now(timezone.utc).isoformat()
    await db._x("UPDATE users SET password_hash = ?, welcome_sent_at = ? WHERE id = ?", [_hash_pw(temp_pw), sent_at, user_id])
    logger.info(f"Welcome email sent to user {user_id} (from {sent_from})")
    return {"sent": True, "from": sent_from, "email": rows[0]["email"], "welcome_sent_at": sent_at}
