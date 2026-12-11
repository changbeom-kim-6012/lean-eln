"""로그인에 필요한 도구들 (5단계).

- 비밀번호: 원래 글자를 저장하지 않고, 되돌릴 수 없는 지문(scrypt)만 저장해요.
- OTP: 휴대폰 인증 앱(Google Authenticator, 네이버 등)의 6자리 숫자 (TOTP, RFC 6238).
- 로그인 상태: 브라우저 쿠키에 무작위 열쇠를 넣고, 서버에는 그 지문만 저장해요.
"""
import base64
import hashlib
import hmac
import io
import os
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .db import get_db
from .models import LoginSession, Person

COOKIE_NAME = "eln_session"
SESSION_HOURS = 12
MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 10
INVITE_DAYS = 7
MIN_PASSWORD_LEN = 10


def now() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime | None) -> datetime | None:
    """SQLite는 시간대 정보를 빼고 돌려줘서, 비교 전에 UTC로 맞춥니다."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# ---------- 비밀번호 ----------
def hash_password(password: str) -> str:
    salt = os.urandom(16)
    n, r, p = 2**14, 8, 1
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        test = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                              dklen=len(digest) // 2)
        return hmac.compare_digest(test.hex(), digest)
    except (ValueError, TypeError):
        return False


def password_problem(password: str) -> str:
    """비밀번호 규칙에 안 맞으면 이유를, 맞으면 빈 글자를 돌려줘요."""
    if len(password) < MIN_PASSWORD_LEN:
        return f"비밀번호는 {MIN_PASSWORD_LEN}자 이상이어야 해요."
    if password.isdigit() or password.isalpha():
        return "비밀번호에 글자와 숫자(또는 기호)를 섞어 주세요."
    return ""


# ---------- 무작위 열쇠 ----------
def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------- OTP (TOTP) ----------
def new_totp_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode().rstrip("=")


def totp_code(secret: str, for_time: float | None = None, step: int = 30) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    counter = int((for_time if for_time is not None else time.time()) // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def verify_totp(secret: str, code: str, window: int = 1) -> bool:
    """앞뒤 30초까지 허용해요 (휴대폰 시계가 조금 틀려도 되게)."""
    code = code.strip().replace(" ", "")
    if not secret or len(code) != 6 or not code.isdigit():
        return False
    t = time.time()
    return any(hmac.compare_digest(totp_code(secret, t + i * 30), code) for i in range(-window, window + 1))


def otpauth_uri(secret: str, email: str, issuer: str = "Lean ELN") -> str:
    return f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}&issuer={quote(issuer)}"


def qr_svg(text: str) -> str:
    """QR 코드를 SVG 그림 글자로 만들어요 (화면에 바로 넣을 수 있게)."""
    import qrcode
    import qrcode.image.svg

    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode()
    return svg[svg.index("<svg"):]


# ---------- 로그인 상태 ----------
class LoginRedirect(Exception):
    """로그인이 필요하거나, OTP 확인이 필요할 때 다른 화면으로 보내요."""

    def __init__(self, url: str):
        self.url = url


def start_session(db: Session, person: Person, request: Request, otp_ok: bool) -> str:
    token = new_token()
    db.add(LoginSession(
        token_hash=token_hash(token), person_id=person.id, otp_ok=otp_ok,
        expires_at=now() + timedelta(hours=SESSION_HOURS),
        ip=(request.client.host if request.client else "")[:64],
        user_agent=request.headers.get("user-agent", "")[:300],
    ))
    return token


def set_session_cookie(response, request: Request, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME, token, max_age=SESSION_HOURS * 3600, httponly=True, samesite="lax",
        secure=request.url.scheme == "https",
    )


def get_session(db: Session, request: Request) -> LoginSession | None:
    token = request.cookies.get(COOKIE_NAME, "")
    if not token:
        return None
    sess = db.scalar(
        select(LoginSession)
        .where(LoginSession.token_hash == token_hash(token))
        .options(selectinload(LoginSession.person).selectinload(Person.company))
    )
    if sess is None or aware(sess.expires_at) < now() or not sess.person.active:
        return None
    return sess


def any_account_exists(db: Session) -> bool:
    return db.scalar(select(Person.id).where(Person.password_hash != "").limit(1)) is not None


def current_user(request: Request, db: Session = Depends(get_db)) -> Person:
    """로그인한 사람. 로그인 안 했으면 로그인 화면으로 보내요."""
    sess = get_session(db, request)
    if sess is None:
        if not any_account_exists(db):
            raise LoginRedirect("/setup")
        next_url = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise LoginRedirect(f"/login?next={quote(next_url)}")
    me = sess.person
    if me.totp_enabled and not sess.otp_ok:
        raise LoginRedirect("/login/otp")
    if me.company.otp_required and not me.totp_enabled and not request.url.path.startswith("/account"):
        raise LoginRedirect("/account?otp_required=1")
    request.state.me = me
    return me


def admin_user(me: Person = Depends(current_user)) -> Person:
    if not me.is_admin:
        raise HTTPException(403, "기업 관리자만 할 수 있어요.")
    return me


def super_user(me: Person = Depends(current_user)) -> Person:
    """수퍼관리자 (서비스 운영자). 안전을 위해 OTP를 켠 경우에만 들어갈 수 있어요."""
    if not me.is_super:
        raise HTTPException(403, "수퍼관리자만 들어갈 수 있어요.")
    if not me.totp_enabled:
        raise LoginRedirect("/account?super_otp=1")
    return me
