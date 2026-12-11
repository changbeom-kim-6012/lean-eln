"""Lean ELN 웹 서버 (2단계).

화면 목록:
  /                 홈 (최근 기록)
  /projects         프로젝트 목록과 새 프로젝트 등록
  /projects/{id}    프로젝트 상세 (기본 정보 수정, 참여자와 역할 관리)
  /settings/people  설정 → 구성원 명부 (기업 관리자가 회사 사람을 등록)
  /inbox            서명함 (내가 서명할 기록, 점검할 기록)
  /archive/export.xlsx  기록 목록 엑셀로 받기
  /projects/{id}/export.zip  프로젝트 통째로 내보내기 (원본·PDF·증명·서명·엑셀)
  /setup /login /logout /invite/{token} /account   처음 설정, 로그인, 초대, 내 정보(비밀번호·OTP)
  /upload           기록 올리기
  /records/{id}     기록 상세 (묶음, 지문, 시간 증명, 누락 검사)
  /archive          기록 보관함 (검색)
  /verify           파일 검증 (그때 그 파일이 맞는지)

5단계부터 로그인이 필요해요. 인터넷에 열 때는 HTTPS(자물쇠 주소)로만 여세요 (README 참고).
"""
import io
import tempfile
import zipfile
from contextlib import asynccontextmanager
from datetime import date
from urllib.parse import quote
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, inspect, or_, select, text
from sqlalchemy.orm import Session, selectinload

from . import auth, config
from .auth import LoginRedirect, admin_user, current_user
from .db import Base, SessionLocal, engine, get_db
from .models import (
    ROLE_HELP, ROLES, SIGN_KIND, SIGN_STATUS, Company, Person, Project, ProjectMember, Record,
    COMPANY_STATUS, AuditLog, CreditLedger, LoginSession, Signature, Timestamp, utcnow,
)
from .services import bundle as bundle_service
from .services import excel, signing, tsverify
from .services import export as export_service
from .services.timestamp import request_all as _request_all_timestamps
from .services.timestamp import request_paid as _request_paid_timestamps
from .services.hashing import sha256_file

APP_DIR = Path(__file__).parent


@asynccontextmanager
async def lifespan(_app):
    startup()
    yield


app = FastAPI(title="Lean ELN", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")


@app.exception_handler(LoginRedirect)
async def _login_redirect(_request: Request, exc: LoginRedirect):
    return RedirectResponse(exc.url, status_code=303)


@app.middleware("http")
async def security_guard(request: Request, call_next):
    """다른 사이트에서 몰래 보내는 요청(CSRF)을 막고, 보안 머리말을 붙입니다."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin") or request.headers.get("referer") or ""
        if origin:
            from urllib.parse import urlsplit

            if urlsplit(origin).netloc != request.headers.get("host", ""):
                return PlainTextResponse("다른 사이트에서 온 요청은 받지 않아요.", status_code=403)
    response = await call_next(request)
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response

PDF_SOURCE_LABEL = {
    "converted": "자동 변환본 (원본과 모양이 다를 수 있음)",
    "user_pdf": "직접 올린 PDF",
    "original": "원본이 PDF",
    "none": "PDF 없음",
}


def kst(dt):
    """시각을 한국 시간으로 보기 좋게 바꿉니다."""
    if dt is None:
        return "-"
    from datetime import timedelta, timezone

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S")


templates.env.filters["kst"] = kst
templates.env.globals["PDF_SOURCE_LABEL"] = PDF_SOURCE_LABEL
templates.env.globals["ROLES"] = ROLES
templates.env.globals["ROLE_HELP"] = ROLE_HELP
templates.env.globals["SIGN_STATUS"] = SIGN_STATUS
templates.env.globals["SIGN_KIND"] = SIGN_KIND

# 서명에 시간 증명을 받는 함수 (시험할 때 가짜로 바꿔 끼울 수 있게 따로 둠)
sign_timestamps = _request_all_timestamps
# 유료 건에 쓰는 유료 서버 요청 함수 (시험할 때 가짜로 바꿔 끼울 수 있게)
paid_timestamps = _request_paid_timestamps


def startup() -> None:
    """서버가 켜질 때 한 번: 폴더와 표를 만들고, 예전 자료를 새 구조로 옮깁니다."""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # 서버 안의 일꾼(worker) 여러 개가 동시에 켜지면서 표를 동시에 만들다 부딪히지 않게,
    # PostgreSQL에서는 "자물쇠"를 잡은 일꾼 하나만 준비 작업을 하고 나머지는 기다립니다.
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(7240611)"))
        Base.metadata.create_all(conn)
        _add_missing_columns(conn)
        with Session(bind=conn) as db:
            # 지금은 회사가 하나뿐이에요. 없으면 하나 만듭니다.
            if db.scalar(select(Company).limit(1)) is None:
                db.add(Company(name="우리회사"))
                db.flush()
            _move_old_leaders(db)
            db.flush()
            _link_members_to_people(db)
            db.flush()
            _link_records_to_writers(db)
            db.flush()
            _ensure_super_admin(db)
            db.flush()


def _ensure_super_admin(db: Session) -> None:
    """수퍼관리자가 아무도 없으면, 첫 회사(운영사)의 첫 관리자를 수퍼관리자로 정해요."""
    if db.scalar(select(Person.id).where(Person.is_super.is_(True)).limit(1)) is not None:
        return
    first = db.scalar(
        select(Person).where(Person.is_admin.is_(True), Person.password_hash != "", Person.active.is_(True))
        .order_by(Person.company_id, Person.id).limit(1)
    )
    if first is not None:
        first.is_super = True


def audit(db: Session, action: str, detail: str = "", *, person: Person | None = None,
          company_id: int | None = None, actor: str = "", request: Request | None = None) -> None:
    """중요한 일을 기록해요 (로그인, 수퍼관리자 작업 등)."""
    db.add(AuditLog(
        action=action, detail=detail[:2000],
        person_id=person.id if person else None,
        company_id=company_id if company_id is not None else (person.company_id if person else None),
        actor=(actor or (f"{person.name} <{person.email}>" if person else ""))[:200],
        ip=(request.client.host if request is not None and request.client else "")[:64],
    ))


def change_credits(db: Session, company: Company, delta: int, kind: str, reason: str, *,
                   actor: str = "", record_id: int | None = None, invoice_id: int | None = None) -> None:
    """크레딧을 늘리거나 줄이고, 내역을 한 줄 남겨요."""
    if conn_is_pg(db):
        db.execute(select(Company.id).where(Company.id == company.id).with_for_update())
        db.refresh(company)
    company.credit_balance = (company.credit_balance or 0) + delta
    db.add(CreditLedger(company_id=company.id, delta=delta, balance_after=company.credit_balance, kind=kind,
                        reason=reason[:300], actor=actor[:200], record_id=record_id, invoice_id=invoice_id))


def conn_is_pg(db: Session) -> bool:
    return db.bind is not None and db.bind.dialect.name == "postgresql"


def paid_enabled() -> bool:
    return bool(config.PAID_TSA_URLS)


def _require_writable(me: Person) -> None:
    """회사가 읽기 전용·해지 예정이면 올리기·서명·새 프로젝트를 막아요 (열람·내보내기는 가능)."""
    if not me.company.can_write:
        raise HTTPException(
            403, f"회사 계정이 '{me.company.status_label}' 상태라 지금은 열람·내려받기만 할 수 있어요. "
                 "서비스 운영사에 문의해 주세요.")


def _add_missing_columns(conn) -> None:
    """이미 있는 표에 새 칸이 필요하면 덧붙입니다 (기존 자료는 그대로)."""
    insp = inspect(conn)
    cols = {c["name"] for c in insp.get_columns("project_members")}
    if "person_id" not in cols:
        conn.execute(text("ALTER TABLE project_members ADD COLUMN person_id INTEGER REFERENCES people(id)"))
    cols = {c["name"] for c in insp.get_columns("records")}
    if "writer_member_id" not in cols:
        conn.execute(text("ALTER TABLE records ADD COLUMN writer_member_id INTEGER REFERENCES project_members(id)"))
    # 5단계: 로그인용 칸
    new_cols = {
        "companies": [
            ("otp_required", "BOOLEAN NOT NULL DEFAULT FALSE"),
            # 6단계: 수퍼관리자용
            ("status", "VARCHAR(20) NOT NULL DEFAULT 'active'"),
            ("status_note", "TEXT NOT NULL DEFAULT ''"),
            ("status_changed_at", "TIMESTAMP WITH TIME ZONE"),
            ("terminate_on", "DATE"),
            ("monthly_fee", "INTEGER NOT NULL DEFAULT 0"),
            ("business_no", "VARCHAR(20) NOT NULL DEFAULT ''"),
            ("billing_name", "VARCHAR(100) NOT NULL DEFAULT ''"),
            ("billing_email", "VARCHAR(200) NOT NULL DEFAULT ''"),
            ("billing_phone", "VARCHAR(50) NOT NULL DEFAULT ''"),
            ("admin_memo", "TEXT NOT NULL DEFAULT ''"),
            # 7단계: 크레딧
            ("credit_balance", "INTEGER NOT NULL DEFAULT 0"),
            ("credit_price", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "timestamps": [("paid", "BOOLEAN NOT NULL DEFAULT FALSE")],
        "invoices": [
            ("credits", "INTEGER NOT NULL DEFAULT 0"),
            ("credits_granted", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ],
        "people": [
            ("is_super", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("is_admin", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("password_hash", "VARCHAR(300) NOT NULL DEFAULT ''"),
            ("totp_secret", "VARCHAR(64) NOT NULL DEFAULT ''"),
            ("totp_enabled", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("invite_token_hash", "VARCHAR(64) NOT NULL DEFAULT ''"),
            ("invite_expires", "TIMESTAMP WITH TIME ZONE"),
            ("failed_logins", "INTEGER NOT NULL DEFAULT 0"),
            ("locked_until", "TIMESTAMP WITH TIME ZONE"),
            ("last_login_at", "TIMESTAMP WITH TIME ZONE"),
        ],
    }
    for table, columns in new_cols.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for name, ddl in columns:
            if name not in have:
                if conn.dialect.name == "sqlite":
                    ddl = ddl.replace("TIMESTAMP WITH TIME ZONE", "DATETIME").replace("FALSE", "0")
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def _link_records_to_writers(db: Session) -> None:
    """예전 기록(기록자 이름만 있음)을 같은 프로젝트의 같은 이름 참여자와 연결합니다."""
    loose = db.scalars(
        select(Record).where(Record.writer_member_id.is_(None), Record.writer_name != "")
    ).all()
    for r in loose:
        member = db.scalar(
            select(ProjectMember)
            .where(ProjectMember.project_id == r.project_id, ProjectMember.name == r.writer_name)
            .order_by(ProjectMember.active.desc(), ProjectMember.id)
            .limit(1)
        )
        if member:
            r.writer_member_id = member.id


def _move_old_leaders(db: Session) -> None:
    """1단계에서 이름만 적어 둔 연구책임자를 참여자 표로 옮깁니다 (한 번만 일어나요)."""
    projects_without_members = db.scalars(
        select(Project).where(~Project.members.any()).where(Project.leader_name != "")
    ).all()
    for p in projects_without_members:
        db.add(ProjectMember(project_id=p.id, name=p.leader_name, role="leader"))


def _link_members_to_people(db: Session) -> None:
    """명부와 연결 안 된 참여자를 구성원 명부로 옮깁니다.

    같은 회사에서 이메일이 같으면(이메일이 없으면 이름이 같으면) 같은 사람으로 봅니다.
    """
    loose = db.scalars(
        select(ProjectMember).where(ProjectMember.person_id.is_(None)).options(selectinload(ProjectMember.project))
    ).all()
    for m in loose:
        company_id = m.project.company_id
        stmt = select(Person).where(Person.company_id == company_id)
        stmt = stmt.where(Person.email == m.email) if m.email else stmt.where(Person.name == m.name, Person.email == "")
        person = db.scalar(stmt.limit(1))
        if person is None:
            person = Person(company_id=company_id, name=m.name, email=m.email)
            db.add(person)
            db.flush()
        m.person_id = person.id


def render(request: Request, name: str, **ctx):
    ctx["active"] = ctx.get("active", "")
    ctx.setdefault("me", getattr(request.state, "me", None))
    return templates.TemplateResponse(request, name, ctx)


def _scope(stmt, me: Person):
    """보이는 범위: 같은 회사 + (관리자는 전체, 일반 구성원은 참여 중인 프로젝트만)."""
    stmt = stmt.where(Project.company_id == me.company_id)
    if not me.is_admin:
        stmt = stmt.where(Project.members.any(
            and_(ProjectMember.person_id == me.id, ProjectMember.active.is_(True))
        ))
    return stmt


def _my_membership(project: Project, me: Person) -> ProjectMember | None:
    return next((m for m in project.active_members if m.person_id == me.id), None)


def _require_manager(project: Project, me: Person) -> None:
    """프로젝트 관리(참여자·기본 정보)는 기업 관리자나 그 프로젝트의 연구책임자만."""
    mine = _my_membership(project, me)
    if not (me.is_admin or (mine and mine.role == "leader")):
        raise HTTPException(403, "기업 관리자나 이 프로젝트의 연구책임자만 할 수 있어요.")


# ---------- 처음 설정 · 로그인 · 초대 · 내 정보 ----------
def _safe_next(next_url: str) -> str:
    """로그인 뒤 돌아갈 주소는 우리 사이트 안쪽만 허용해요."""
    return next_url if next_url.startswith("/") and not next_url.startswith("//") else "/"


def _login_response(db: Session, request: Request, person: Person, otp_ok: bool, next_url: str = "/"):
    token = auth.start_session(db, person, request, otp_ok=otp_ok)
    person.failed_logins, person.locked_until = 0, None
    if otp_ok or not person.totp_enabled:
        person.last_login_at = utcnow()
    db.commit()
    target = _safe_next(next_url) if (otp_ok or not person.totp_enabled) else "/login/otp"
    resp = RedirectResponse(target, status_code=303)
    auth.set_session_cookie(resp, request, token)
    return resp


@app.get("/setup")
def setup_form(request: Request, db: Session = Depends(get_db)):
    """처음 한 번: 회사 이름과 기업 관리자 계정을 만들어요. 계정이 하나라도 있으면 닫혀요."""
    if auth.any_account_exists(db):
        return RedirectResponse("/login", status_code=303)
    company = db.scalar(select(Company).order_by(Company.id).limit(1))
    return render(request, "setup.html", company_name=company.name if company else "", error="")


@app.post("/setup")
def setup_submit(
    request: Request,
    company_name: str = Form(""),
    name: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
    db: Session = Depends(get_db),
):
    if auth.any_account_exists(db):
        return RedirectResponse("/login", status_code=303)
    error = ""
    try:
        email = _clean_email(email)
    except ValueError as e:
        error = str(e)
    if not error and not (company_name.strip() and name.strip() and email):
        error = "회사 이름, 이름, 이메일을 모두 입력해 주세요."
    if not error:
        error = auth.password_problem(password) or ("" if password == password2 else "비밀번호 확인이 달라요.")
    if error:
        return render(request, "setup.html", company_name=company_name, error=error)
    company = db.scalar(select(Company).order_by(Company.id).limit(1))
    if company is None:
        company = Company(name=company_name.strip())
        db.add(company)
        db.flush()
    company.name = company_name.strip()[:200]
    # 명부에 같은 이메일(없으면 같은 이름)이 있으면 그 사람을 관리자로 만들어요.
    person = db.scalar(select(Person).where(Person.company_id == company.id, Person.email == email).limit(1))
    if person is None:
        person = db.scalar(select(Person).where(
            Person.company_id == company.id, Person.name == name.strip(), Person.email == "").limit(1))
    if person is None:
        person = Person(company_id=company.id, name=name.strip()[:100])
        db.add(person)
    person.name, person.email, person.active = name.strip()[:100], email, True
    person.is_admin = True
    person.password_hash = auth.hash_password(password)
    db.flush()
    _ensure_super_admin(db)   # 처음 설정한 사람(운영사 관리자)이 수퍼관리자가 돼요
    audit(db, "setup", f"처음 설정: {company.name}", person=person, request=request)
    return _login_response(db, request, person, otp_ok=False)


@app.get("/login")
def login_form(request: Request, next: str = "/", db: Session = Depends(get_db)):
    if not auth.any_account_exists(db):
        return RedirectResponse("/setup", status_code=303)
    return render(request, "login.html", next=next, error="", email="")


@app.post("/login")
def login_submit(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    email = email.strip().lower()
    fail = "이메일 또는 비밀번호가 맞지 않아요."
    person = db.scalar(
        select(Person).where(Person.email == email, Person.password_hash != "", Person.active.is_(True)).limit(1)
    ) if email else None
    if person is not None and auth.aware(person.locked_until) and auth.aware(person.locked_until) > auth.now():
        return render(request, "login.html", next=next, email=email,
                      error=f"비밀번호를 여러 번 틀려서 잠시 잠겼어요. {auth.LOCK_MINUTES}분 뒤에 다시 해 주세요.")
    if person is None or not auth.verify_password(password, person.password_hash):
        locked = False
        if person is not None:
            person.failed_logins += 1
            if person.failed_logins >= auth.MAX_FAILED_LOGINS:
                person.locked_until = auth.now() + auth.timedelta(minutes=auth.LOCK_MINUTES)
                person.failed_logins = 0
                locked = True
        audit(db, "login_lock" if locked else "login_fail", "비밀번호 틀림" if person else "없는 이메일",
              person=person, actor=email if person is None else "", request=request)
        db.commit()
        return render(request, "login.html", next=next, email=email, error=fail)
    audit(db, "login_ok", "비밀번호 확인" + (" (OTP 대기)" if person.totp_enabled else ""), person=person, request=request)
    return _login_response(db, request, person, otp_ok=False, next_url=next)


@app.get("/login/otp")
def login_otp_form(request: Request, db: Session = Depends(get_db)):
    sess = auth.get_session(db, request)
    if sess is None:
        return RedirectResponse("/login", status_code=303)
    return render(request, "login_otp.html", error="")


@app.post("/login/otp")
def login_otp_submit(request: Request, code: str = Form(""), db: Session = Depends(get_db)):
    sess = auth.get_session(db, request)
    if sess is None:
        return RedirectResponse("/login", status_code=303)
    person = sess.person
    if auth.aware(person.locked_until) and auth.aware(person.locked_until) > auth.now():
        return render(request, "login_otp.html", error=f"여러 번 틀려서 잠시 잠겼어요. {auth.LOCK_MINUTES}분 뒤에 다시 해 주세요.")
    if not auth.verify_totp(person.totp_secret, code):
        person.failed_logins += 1
        if person.failed_logins >= auth.MAX_FAILED_LOGINS:
            person.locked_until = auth.now() + auth.timedelta(minutes=auth.LOCK_MINUTES)
            person.failed_logins = 0
        audit(db, "otp_fail", "OTP 틀림", person=person, request=request)
        db.commit()
        return render(request, "login_otp.html", error="인증 앱의 6자리 숫자가 맞지 않아요.")
    sess.otp_ok = True
    person.failed_logins, person.last_login_at = 0, utcnow()
    db.commit()
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    sess = auth.get_session(db, request)
    if sess is not None:
        db.delete(sess)
        db.commit()
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE_NAME)
    return resp


def _person_by_invite(db: Session, token: str) -> Person | None:
    person = db.scalar(select(Person).where(Person.invite_token_hash == auth.token_hash(token)).limit(1))
    if person is None or not person.active or not person.invite_expires:
        return None
    if auth.aware(person.invite_expires) < auth.now():
        return None
    return person


@app.get("/invite/{token}")
def invite_form(token: str, request: Request, db: Session = Depends(get_db)):
    person = _person_by_invite(db, token)
    return render(request, "invite.html", person=person, token=token, error="")


@app.post("/invite/{token}")
def invite_submit(
    token: str, request: Request, password: str = Form(""), password2: str = Form(""),
    db: Session = Depends(get_db),
):
    person = _person_by_invite(db, token)
    if person is None:
        return render(request, "invite.html", person=None, token=token, error="")
    error = auth.password_problem(password) or ("" if password == password2 else "비밀번호 확인이 달라요.")
    if error:
        return render(request, "invite.html", person=person, token=token, error=error)
    person.password_hash = auth.hash_password(password)
    person.invite_token_hash, person.invite_expires = "", None
    person.failed_logins, person.locked_until = 0, None
    # 비밀번호를 바꾸면 다른 곳에 로그인된 것은 모두 끊어요.
    for old in db.scalars(select(LoginSession).where(LoginSession.person_id == person.id)).all():
        db.delete(old)
    db.flush()
    return _login_response(db, request, person, otp_ok=False)


@app.get("/account")
def account_page(
    request: Request, msg: str = "", error: str = "", otp_required: int = 0,
    db: Session = Depends(get_db), me: Person = Depends(current_user),
):
    setup_secret, qr = "", ""
    if not me.totp_enabled:
        # OTP 등록용 비밀값을 만들어 두고 (아직 켜지지 않음) QR로 보여 줘요.
        if not me.totp_secret:
            me.totp_secret = auth.new_totp_secret()
            db.commit()
        setup_secret = me.totp_secret
        qr = auth.qr_svg(auth.otpauth_uri(me.totp_secret, me.email))
    return render(request, "account.html", active="account", msg=msg, error=error,
                  otp_required=bool(otp_required), setup_secret=setup_secret, qr=qr)


def _account_back(msg: str = "", error: bool = False) -> RedirectResponse:
    return RedirectResponse(f"/account?{'error' if error else 'msg'}={quote(msg)}", status_code=303)


@app.post("/account/password")
def change_password(
    request: Request, current: str = Form(""), password: str = Form(""), password2: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(current_user),
):
    if not auth.verify_password(current, me.password_hash):
        return _account_back("지금 비밀번호가 맞지 않아요.", error=True)
    error = auth.password_problem(password) or ("" if password == password2 else "새 비밀번호 확인이 달라요.")
    if error:
        return _account_back(error, error=True)
    me.password_hash = auth.hash_password(password)
    this = auth.get_session(db, request)
    for old in db.scalars(select(LoginSession).where(LoginSession.person_id == me.id)).all():
        if this is None or old.id != this.id:
            db.delete(old)
    db.commit()
    return _account_back("비밀번호를 바꿨어요. 다른 곳의 로그인은 모두 끊었어요.")


@app.post("/account/otp/enable")
def otp_enable(
    request: Request, code: str = Form(""), db: Session = Depends(get_db),
    me: Person = Depends(current_user),
):
    if me.totp_enabled:
        return _account_back("이미 OTP를 쓰고 있어요.")
    if not auth.verify_totp(me.totp_secret, code):
        return _account_back("인증 앱의 6자리 숫자가 맞지 않아요. 휴대폰 시간이 맞는지도 확인해 주세요.", error=True)
    me.totp_enabled = True
    sess = auth.get_session(db, request)
    if sess is not None:
        sess.otp_ok = True
    db.commit()
    return _account_back("OTP를 켰어요. 다음 로그인부터 인증 앱 숫자를 물어봐요.")


@app.post("/account/otp/disable")
def otp_disable(
    password: str = Form(""), db: Session = Depends(get_db), me: Person = Depends(current_user),
):
    if me.company.otp_required:
        return _account_back("회사에서 OTP를 필수로 정해서 끌 수 없어요.", error=True)
    if not auth.verify_password(password, me.password_hash):
        return _account_back("비밀번호가 맞지 않아요.", error=True)
    me.totp_enabled, me.totp_secret = False, ""
    db.commit()
    return _account_back("OTP를 껐어요.")


# ---------- 홈 ----------
@app.get("/")
def home(request: Request, db: Session = Depends(get_db), me: Person = Depends(current_user)):
    company = me.company
    recent = db.scalars(
        _scope(select(Record).join(Project), me)
        .options(selectinload(Record.project), selectinload(Record.timestamps),
                 selectinload(Record.signatures))
        .order_by(Record.id.desc())
        .limit(10)
    ).all()
    project_count = len(db.scalars(_scope(select(Project.id), me)).all())
    # 서명 대기: 내가 지금 서명하거나 점검해야 하는 기록 수
    pending = db.scalars(
        _scope(select(Record).join(Project), me)
        .options(
            selectinload(Record.project).selectinload(Project.members),
            selectinload(Record.signatures),
            selectinload(Record.writer_member),
        )
    ).all()
    pending_count = sum(
        1 for r in pending
        if any(m.person_id == me.id for m in eligible_signers(r, "write") + eligible_signers(r, "review"))
    )
    return render(
        request, "home.html", active="home", company=company, recent=recent,
        project_count=project_count, pending_count=pending_count,
    )


# ---------- 설정 → 구성원 명부 ----------
def _clean_email(email: str) -> str:
    email = email.strip()
    if email and ("@" not in email or " " in email or len(email) > 200):
        raise ValueError(f"이메일 형식이 이상해요: {email}")
    return email.lower()


def _people_back(msg: str = "", error: bool = False) -> RedirectResponse:
    url = "/settings/people"
    if msg:
        url += f"?{'error' if error else 'msg'}={quote(msg)}"
    return RedirectResponse(url, status_code=303)


def _email_taken(db: Session, company_id: int, email: str, except_id: int | None = None) -> bool:
    if not email:
        return False
    stmt = select(Person).where(Person.company_id == company_id, Person.email == email)
    if except_id:
        stmt = stmt.where(Person.id != except_id)
    return db.scalar(stmt.limit(1)) is not None


def _active_people(db: Session, company: Company) -> list[Person]:
    return db.scalars(
        select(Person).where(Person.company_id == company.id, Person.active.is_(True)).order_by(Person.name)
    ).all()


@app.get("/settings")
def settings_home(me: Person = Depends(admin_user)):
    return RedirectResponse("/settings/people", status_code=303)


@app.get("/settings/people")
def people_page(request: Request, msg: str = "", error: str = "", db: Session = Depends(get_db), me: Person = Depends(admin_user)):
    company = me.company
    people = db.scalars(
        select(Person)
        .where(Person.company_id == company.id)
        .options(selectinload(Person.memberships).selectinload(ProjectMember.project))
        .order_by(Person.active.desc(), Person.name)
    ).all()
    from .models import Invoice

    invoices = db.scalars(
        select(Invoice).where(Invoice.company_id == company.id).order_by(Invoice.id.desc()).limit(36)
    ).all()
    ledger = db.scalars(
        select(CreditLedger).where(CreditLedger.company_id == company.id).order_by(CreditLedger.id.desc()).limit(50)
    ).all()
    from .models import CREDIT_KIND

    return render(request, "people.html", active="settings", people=people, msg=msg, error=error,
                  invoices=invoices, ledger=ledger, CREDIT_KIND=CREDIT_KIND,
                  credit_price=company.credit_price or config.CREDIT_PRICE, paid_enabled=paid_enabled())


@app.post("/settings/people")
def add_people(
    name: str = Form(""),
    email: str = Form(""),
    department: str = Form(""),
    bulk: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(admin_user),
):
    """한 명 추가 또는 여러 줄 한꺼번에 추가 (한 줄에: 이름, 이메일, 부서)."""
    company = me.company
    rows = []
    if name.strip():
        rows.append((name, email, department))
    for line in bulk.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if parts and parts[0]:
            rows.append((parts[0], parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else ""))
    if not rows:
        return _people_back("이름을 입력해 주세요.", error=True)
    added, skipped = [], []
    for n, e, d in rows:
        try:
            e = _clean_email(e)
        except ValueError as err:
            return _people_back(str(err), error=True)
        if _email_taken(db, company.id, e) or (e and e in [x[1] for x in added]):
            skipped.append(f"{n}({e})")
            continue
        db.add(Person(company_id=company.id, name=n.strip()[:100], email=e, department=d.strip()[:100]))
        added.append((n, e))
    db.commit()
    msg = f"{len(added)}명을 등록했어요."
    if skipped:
        msg += f" 이미 같은 이메일이 있어 건너뜀: {', '.join(skipped)}"
    return _people_back(msg, error=not added)


def _get_person(db: Session, me: Person, person_id: int) -> Person:
    person = db.scalar(
        select(Person).where(Person.id == person_id).options(selectinload(Person.memberships))
    )
    if person is None or person.company_id != me.company_id:
        raise HTTPException(404, "구성원을 찾을 수 없어요.")
    return person


@app.post("/settings/people/{person_id}/edit")
def edit_person(
    person_id: int,
    name: str = Form(""),
    email: str = Form(""),
    department: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(admin_user),
):
    person = _get_person(db, me, person_id)
    if not name.strip():
        return _people_back("이름을 입력해 주세요.", error=True)
    try:
        email = _clean_email(email)
    except ValueError as err:
        return _people_back(str(err), error=True)
    if _email_taken(db, person.company_id, email, except_id=person.id):
        return _people_back(f"{email} 은(는) 다른 구성원이 쓰고 있어요.", error=True)
    person.name, person.email, person.department = name.strip()[:100], email, department.strip()[:100]
    # 프로젝트 참여자 목록의 이름·이메일도 함께 맞춥니다. (이미 올린 기록의 이름은 그대로 남아요.)
    for m in person.memberships:
        m.name, m.email = person.name, person.email
    db.commit()
    return _people_back(f"{person.name} 님 정보를 저장했어요.")


@app.post("/settings/people/{person_id}/deactivate")
def deactivate_person(person_id: int, db: Session = Depends(get_db), me: Person = Depends(admin_user)):
    """퇴사 등: 사용 중지. 참여 중인 프로젝트도 모두 '참여 종료'가 되고, 로그인도 막혀요."""
    person = _get_person(db, me, person_id)
    if person.id == me.id:
        return _people_back("본인은 사용 중지할 수 없어요.", error=True)
    for m in person.memberships:
        if m.active and m.role == "leader":
            project = _get_project(db, me, m.project_id)
            if len(project.leaders) <= 1:
                return _people_back(
                    f"{person.name} 님은 '{project.name}'의 유일한 연구책임자예요. "
                    "그 프로젝트에서 다른 연구책임자를 먼저 지정해 주세요.", error=True)
    now = utcnow()
    for m in person.memberships:
        if m.active:
            m.active, m.left_at = False, now
    person.active, person.left_at = False, now
    person.invite_token_hash, person.invite_expires = "", None
    for old in db.scalars(select(LoginSession).where(LoginSession.person_id == person.id)).all():
        db.delete(old)
    db.commit()
    return _people_back(f"{person.name} 님을 사용 중지했어요. 이미 올린 기록은 그대로 남아요.")


@app.post("/settings/people/{person_id}/activate")
def activate_person(person_id: int, db: Session = Depends(get_db), me: Person = Depends(admin_user)):
    person = _get_person(db, me, person_id)
    person.active, person.left_at = True, None
    db.commit()
    return _people_back(f"{person.name} 님을 다시 사용으로 바꿨어요. 프로젝트에는 다시 추가해 주세요.")


@app.post("/settings/people/{person_id}/invite")
def make_invite(
    person_id: int, request: Request, db: Session = Depends(get_db), me: Person = Depends(admin_user),
):
    """초대(처음 비밀번호 정하기) 또는 비밀번호 재설정 링크를 만들어요. 관리자가 복사해서 전달해요."""
    person = _get_person(db, me, person_id)
    if not person.active:
        return _people_back("사용 중지된 사람은 초대할 수 없어요.", error=True)
    if not person.email:
        return _people_back(f"{person.name} 님의 이메일을 먼저 입력해 주세요. 이메일이 로그인 아이디예요.", error=True)
    other = db.scalar(select(Person).where(
        Person.email == person.email, Person.id != person.id, Person.password_hash != "").limit(1))
    if other is not None:
        return _people_back(f"{person.email} 은(는) 다른 회사 계정에서 이미 쓰고 있어요.", error=True)
    token = auth.new_token()
    person.invite_token_hash = auth.token_hash(token)
    person.invite_expires = auth.now() + auth.timedelta(days=auth.INVITE_DAYS)
    db.commit()
    link = str(request.base_url).rstrip("/") + f"/invite/{token}"
    kind = "비밀번호 재설정" if person.password_hash else "초대"
    return render(request, "invite_link.html", active="settings", person=person, link=link, kind=kind,
                  days=auth.INVITE_DAYS)


@app.post("/settings/people/{person_id}/admin")
def toggle_admin(person_id: int, make: int = Form(0), db: Session = Depends(get_db), me: Person = Depends(admin_user)):
    person = _get_person(db, me, person_id)
    if not make and person.id == me.id:
        return _people_back("본인의 관리자 권한은 스스로 뺄 수 없어요. 다른 관리자에게 부탁해 주세요.", error=True)
    person.is_admin = bool(make)
    db.commit()
    return _people_back(f"{person.name} 님을 {'기업 관리자로 지정' if make else '일반 구성원으로 변경'}했어요.")


@app.post("/settings/people/{person_id}/reset-otp")
def reset_otp(person_id: int, db: Session = Depends(get_db), me: Person = Depends(admin_user)):
    """휴대폰을 잃어버린 사람의 OTP를 초기화해요. 다음 로그인 때 다시 등록해요."""
    person = _get_person(db, me, person_id)
    person.totp_enabled, person.totp_secret = False, ""
    for old in db.scalars(select(LoginSession).where(LoginSession.person_id == person.id)).all():
        db.delete(old)
    db.commit()
    return _people_back(f"{person.name} 님의 OTP를 초기화했어요.")


@app.post("/settings/company")
def company_settings(
    name: str = Form(""), otp_required: str = Form(""), db: Session = Depends(get_db),
    me: Person = Depends(admin_user),
):
    company = me.company
    if otp_required and not me.totp_enabled:
        return _people_back("OTP 필수를 켜려면 먼저 내 정보에서 본인 OTP를 켜 주세요.", error=True)
    if name.strip():
        company.name = name.strip()[:200]
    company.otp_required = bool(otp_required)
    db.commit()
    return _people_back("회사 설정을 저장했어요." + (" 모든 구성원이 다음 화면부터 OTP를 등록해야 해요." if company.otp_required else ""))


# ---------- 프로젝트 ----------
def _get_project(db: Session, me: Person, project_id: int) -> Project:
    company = me.company
    project = db.scalar(
        select(Project)
        .where(Project.id == project_id)
        .options(
            selectinload(Project.members).selectinload(ProjectMember.person),
            selectinload(Project.records),
        )
    )
    if project is None or project.company_id != company.id:
        raise HTTPException(404, "프로젝트를 찾을 수 없어요.")
    if not me.is_admin and _my_membership(project, me) is None:
        raise HTTPException(404, "프로젝트를 찾을 수 없어요.")
    return project


def _back(project_id: int, msg: str = "", error: bool = False) -> RedirectResponse:
    url = f"/projects/{project_id}"
    if msg:
        url += f"?{'error' if error else 'msg'}={quote(msg)}"
    return RedirectResponse(url, status_code=303)


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise HTTPException(400, f"날짜 형식이 이상해요: {value}")


def _add_membership(db: Session, project: Project, person: Person, role: str) -> None:
    db.add(ProjectMember(project_id=project.id, person_id=person.id, name=person.name,
                         email=person.email, role=role))


@app.get("/projects")
def projects(request: Request, error: str = "", db: Session = Depends(get_db), me: Person = Depends(current_user)):
    company = me.company
    rows = db.scalars(
        _scope(select(Project), me)
        .options(selectinload(Project.records), selectinload(Project.members))
        .order_by(Project.id.desc())
    ).all()
    return render(
        request, "projects.html", active="projects", projects=rows, today=date.today(),
        error=error, people=_active_people(db, company),
    )


@app.post("/projects")
async def create_project(request: Request, db: Session = Depends(get_db), me: Person = Depends(admin_user)):
    """새 프로젝트. 화면의 구성원 목록에서 사람마다 role_<번호> 로 역할이 넘어와요."""
    _require_writable(me)
    form = await request.form()
    name = str(form.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "과제명을 입력해 주세요.")
    company = me.company
    people = {p.id: p for p in _active_people(db, company)}
    picks = []
    for key, value in form.items():
        if key.startswith("role_") and value in ROLES:
            person = people.get(int(key[5:])) if key[5:].isdigit() else None
            if person:
                picks.append((person, value))
    if not any(role == "leader" for _, role in picks):
        return RedirectResponse(
            f"/projects?error={quote('연구책임자를 1명 이상 골라 주세요.')}", status_code=303
        )
    project = Project(
        company_id=company.id,
        name=name,
        start_date=_parse_date(str(form.get("start_date", ""))),
        end_date=_parse_date(str(form.get("end_date", ""))),
        leader_name=", ".join(p.name for p, r in picks if r == "leader")[:100],
    )
    db.add(project)
    db.flush()
    for person, role in picks:
        _add_membership(db, project, person, role)
    db.commit()
    return RedirectResponse(f"/projects/{project.id}?msg={quote('프로젝트를 등록했어요.')}", status_code=303)


@app.get("/projects/{project_id}")
def project_detail(
    project_id: int, request: Request, msg: str = "", error: str = "", db: Session = Depends(get_db), me: Person = Depends(current_user)
):
    project = _get_project(db, me, project_id)
    ended = [m for m in project.members if not m.active]
    in_project = {m.person_id for m in project.active_members}
    candidates = [p for p in _active_people(db, me.company) if p.id not in in_project]
    mine = _my_membership(project, me)
    can_manage = me.is_admin or bool(mine and mine.role == "leader")
    return render(
        request, "project.html", active="projects", project=project, ended=ended,
        candidates=candidates, msg=msg, error=error, can_manage=can_manage,
    )


@app.post("/projects/{project_id}/edit")
def edit_project(
    project_id: int,
    name: str = Form(...),
    start_date: str = Form(""),
    end_date: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(current_user),
):
    project = _get_project(db, me, project_id)
    _require_manager(project, me)
    if not name.strip():
        return _back(project_id, "과제명을 입력해 주세요.", error=True)
    project.name = name.strip()
    project.start_date = _parse_date(start_date)
    project.end_date = _parse_date(end_date)
    db.commit()
    return _back(project_id, "기본 정보를 저장했어요.")


@app.post("/projects/{project_id}/members")
def add_member(
    project_id: int,
    person_id: int | None = Form(None),
    role: str = Form("member"),
    db: Session = Depends(get_db), me: Person = Depends(current_user),
):
    project = _get_project(db, me, project_id)
    _require_manager(project, me)
    if role not in ROLES:
        return _back(project_id, "역할을 골라 주세요.", error=True)
    person = db.get(Person, person_id) if person_id else None
    if person is None or person.company_id != project.company_id or not person.active:
        return _back(project_id, "구성원 명부에서 사람을 골라 주세요.", error=True)
    if any(m.person_id == person.id for m in project.active_members):
        return _back(project_id, f"{person.name} 님은 이미 참여 중이에요.", error=True)
    _add_membership(db, project, person, role)
    db.commit()
    return _back(project_id, f"{person.name} 님을 {ROLES[role]}(으)로 추가했어요.")


def _get_member(project: Project, member_id: int) -> ProjectMember:
    member = next((m for m in project.members if m.id == member_id), None)
    if member is None:
        raise HTTPException(404, "참여자를 찾을 수 없어요.")
    return member


def _is_last_leader(project: Project, member: ProjectMember) -> bool:
    return member.active and member.role == "leader" and len(project.leaders) <= 1


@app.post("/projects/{project_id}/members/{member_id}/role")
def change_role(project_id: int, member_id: int, role: str = Form(...), db: Session = Depends(get_db), me: Person = Depends(current_user)):
    project = _get_project(db, me, project_id)
    _require_manager(project, me)
    member = _get_member(project, member_id)
    if role not in ROLES:
        return _back(project_id, "역할을 골라 주세요.", error=True)
    if role != "leader" and _is_last_leader(project, member):
        return _back(project_id, "연구책임자는 최소 1명 있어야 해요. 다른 사람을 먼저 연구책임자로 지정해 주세요.", error=True)
    member.role = role
    db.commit()
    return _back(project_id, f"{member.name} 님의 역할을 {ROLES[role]}(으)로 바꿨어요.")


@app.post("/projects/{project_id}/members/{member_id}/leave")
def member_leave(project_id: int, member_id: int, db: Session = Depends(get_db), me: Person = Depends(current_user)):
    project = _get_project(db, me, project_id)
    _require_manager(project, me)
    member = _get_member(project, member_id)
    if _is_last_leader(project, member):
        return _back(project_id, "연구책임자는 최소 1명 있어야 해요. 다른 사람을 먼저 연구책임자로 지정해 주세요.", error=True)
    member.active = False
    member.left_at = utcnow()
    db.commit()
    return _back(project_id, f"{member.name} 님을 참여 종료로 바꿨어요. 이미 올린 기록은 그대로 남아요.")


@app.post("/projects/{project_id}/members/{member_id}/rejoin")
def member_rejoin(project_id: int, member_id: int, db: Session = Depends(get_db), me: Person = Depends(current_user)):
    project = _get_project(db, me, project_id)
    _require_manager(project, me)
    member = _get_member(project, member_id)
    if member.person and not member.person.active:
        return _back(project_id, f"{member.name} 님은 구성원 명부에서 사용 중지 상태예요. 설정에서 먼저 다시 사용으로 바꿔 주세요.", error=True)
    if any(m.person_id == member.person_id for m in project.active_members):
        return _back(project_id, f"{member.name} 님은 이미 참여 중이에요.", error=True)
    member.active = True
    member.left_at = None
    db.commit()
    return _back(project_id, f"{member.name} 님이 다시 참여해요.")


@app.get("/projects/{project_id}/export.zip")
def export_project(project_id: int, db: Session = Depends(get_db), me: Person = Depends(current_user)):
    """프로젝트 통째로 내보내기. 기업 관리자와 그 프로젝트의 연구책임자만 받을 수 있어요."""
    project = _get_project(db, me, project_id)
    _require_manager(project, me)
    records = db.scalars(
        select(Record)
        .where(Record.project_id == project.id)
        .options(selectinload(Record.project), selectinload(Record.timestamps), selectinload(Record.signatures))
        .order_by(Record.id)
    ).all()
    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    tmp.close()
    now_kst = kst(utcnow())
    export_service.build_project_zip(
        Path(tmp.name), project, records, project.members, me.company.name, kst, now_kst, ROLES,
    )
    from starlette.background import BackgroundTask

    filename = quote(f"{export_service.safe_name(project.name, 40)}_내보내기_{now_kst[:10].replace('-', '')}.zip")
    return FileResponse(
        tmp.name, media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
        background=BackgroundTask(lambda: Path(tmp.name).unlink(missing_ok=True)),
    )


# ---------- 기록 올리기 ----------
@app.get("/upload")
def upload_form(request: Request, project_id: int | None = None, db: Session = Depends(get_db), me: Person = Depends(current_user)):
    company = me.company
    rows = db.scalars(
        select(Project)
        .where(Project.company_id == company.id)
        .options(selectinload(Project.members))
        .order_by(Project.id.desc())
    ).all()
    # 내가 연구책임자·참여연구원으로 참여 중인 프로젝트에만 올릴 수 있어요.
    rows = [p for p in rows if any(m.person_id == me.id for m in p.writers)]
    return render(request, "upload.html", active="upload", projects=rows, selected_id=project_id,
                  paid_enabled=paid_enabled(), credit_balance=company.credit_balance or 0)


def _save_upload(upload: UploadFile, folder: Path, name: str) -> Path:
    path = folder / name
    size = 0
    with open(path, "wb") as f:
        while chunk := upload.file.read(1024 * 1024):
            size += len(chunk)
            if size > config.MAX_UPLOAD_BYTES:
                raise HTTPException(413, "파일이 너무 커요.")
            f.write(chunk)
    return path


@app.post("/upload")
def upload(
    project_id: int = Form(...),
    memo: str = Form(""),
    plan: str = Form("free"),
    sign_now: str = Form(""),
    file: UploadFile = File(...),
    user_pdf: UploadFile | None = File(None),
    db: Session = Depends(get_db), me: Person = Depends(current_user),
):
    company = me.company
    _require_writable(me)
    project = _get_project(db, me, project_id)
    # 기록자 = 로그인한 나. 이 프로젝트의 연구책임자·참여연구원이어야 해요 (열람자는 못 올려요).
    writer = next((m for m in project.writers if m.person_id == me.id), None)
    if writer is None:
        raise HTTPException(403, "이 프로젝트에 연구책임자나 참여연구원으로 참여 중이어야 기록을 올릴 수 있어요.")
    writer_name = writer.name
    if not file.filename:
        raise HTTPException(400, "파일을 골라 주세요.")
    plan = "paid" if plan == "paid" else "free"
    if plan == "paid":
        if not paid_enabled():
            raise HTTPException(400, "유료 시간 증명은 아직 준비 중이에요. 무료로 올려 주세요.")
        if (company.credit_balance or 0) < 1:
            raise HTTPException(400, "크레딧이 없어요. 관리자에게 충전을 요청하거나 무료로 올려 주세요.")

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        original_path = _save_upload(file, tmpdir, "upload" + Path(file.filename).suffix.lower())
        user_pdf_path = None
        if user_pdf is not None and user_pdf.filename:
            if not user_pdf.filename.lower().endswith(".pdf"):
                raise HTTPException(400, "함께 올리는 파일은 PDF여야 해요.")
            user_pdf_path = _save_upload(user_pdf, tmpdir, "user.pdf")

        result = bundle_service.create_bundle(
            original_path=original_path,
            original_name=Path(file.filename).name,
            user_pdf_path=user_pdf_path,
            meta={
                "company": company.name,
                "project": {"id": project.id, "name": project.name},
                "writer": {"name": writer_name, "email": writer.email, "role": ROLES[writer.role]},
                "memo": memo.strip(),
                "plan": plan,
            },
            extra_timestamps=paid_timestamps if plan == "paid" else None,
        )

    record = Record(
        project_id=project.id,
        writer_member_id=writer.id,
        writer_name=writer_name,
        memo=memo.strip(),
        plan=plan,
        original_name=Path(file.filename).name,
        original_sha256=result.original_sha256,
        original_size=result.original_size,
        pdf_name=result.pdf_name,
        pdf_sha256=result.pdf_sha256,
        pdf_source=result.pdf_source,
        text_check=result.text_check,
        text_missing_ratio=result.text_missing_ratio,
        convert_error=result.convert_error,
        bundle_sha256=result.bundle_sha256,
        storage_dir=str(result.storage_dir),
    )
    db.add(record)
    db.flush()
    for i, t in enumerate(result.timestamps, start=1):
        db.add(
            Timestamp(
                record_id=record.id,
                tsa_url=t.tsa_url,
                status="granted" if t.ok else "failed",
                gen_time=t.gen_time,
                token_file=f"tsa_{i}.tsr" if t.ok else "",
                error=t.error,
                paid=getattr(t, "paid", False),
            )
        )
    db.flush()
    if plan == "paid":
        # 유료 서버에서 증명을 받았을 때만 크레딧 1건을 써요. 실패하면 쓰지 않아요.
        if any(getattr(t, "paid", False) and t.ok for t in result.timestamps):
            change_credits(db, company, -1, "use", f"유료 시간 증명: {record.original_name}",
                           actor=f"{me.name} <{me.email}>", record_id=record.id)
        else:
            record.plan = "free"
            record.memo = (record.memo + " " if record.memo else "") + "(유료 증명 실패로 무료 처리, 크레딧 차감 없음)"
    if sign_now:
        # 올리면서 바로 기록자 서명
        _add_signature(db, record, project, writer, "write", comment="")
    db.commit()
    return RedirectResponse(f"/records/{record.id}?new=1", status_code=303)


# ---------- 기록 상세와 내려받기 ----------
def _get_record(db: Session, me: Person, record_id: int) -> Record:
    company = me.company
    record = db.scalar(
        select(Record)
        .where(Record.id == record_id)
        .options(
            selectinload(Record.project).selectinload(Project.members).selectinload(ProjectMember.person),
            selectinload(Record.timestamps),
            selectinload(Record.signatures),
            selectinload(Record.writer_member),
        )
    )
    if record is None or record.project.company_id != company.id:
        raise HTTPException(404, "기록을 찾을 수 없어요.")
    if not me.is_admin and _my_membership(record.project, me) is None:
        raise HTTPException(404, "기록을 찾을 수 없어요.")
    return record


def _check_record_timestamps(record: Record) -> tuple[dict, dict]:
    """기록 묶음과 서명들의 시간 증명서를 검증해요. (timestamp.id → 결과, signature.id → 결과 목록)"""
    folder = Path(record.storage_dir)
    ts_checks = {}
    for t in record.timestamps:
        if t.status == "granted" and t.token_file and (folder / t.token_file).exists():
            ts_checks[t.id] = tsverify.verify_token((folder / t.token_file).read_bytes(), record.bundle_sha256)
    sig_checks = {}
    for sig in record.signatures:
        sig_checks[sig.id] = [
            tsverify.verify_token((folder / t["file"]).read_bytes(), sig.payload_sha256)
            for t in sig.timestamp_results
            if t.get("ok") and t.get("file") and (folder / t["file"]).exists()
        ]
    return ts_checks, sig_checks


@app.get("/records/{record_id}")
def record_detail(
    record_id: int, request: Request, new: int = 0, msg: str = "", error: str = "",
    db: Session = Depends(get_db), me: Person = Depends(current_user),
):
    record = _get_record(db, me, record_id)
    ts_checks, sig_checks = _check_record_timestamps(record)
    return render(
        request, "record.html", active="archive", record=record, is_new=bool(new),
        ts_checks=ts_checks, sig_checks=sig_checks,
        warn_ratio=config.TEXT_MISSING_WARN_RATIO, msg=msg, error=error,
        can_write=[m for m in eligible_signers(record, "write") if m.person_id == me.id],
        can_review=[m for m in eligible_signers(record, "review") if m.person_id == me.id],
    )


def _stored(record: Record, name: str) -> Path:
    path = Path(record.storage_dir) / name
    if not path.exists():
        raise HTTPException(404, "파일이 없어요.")
    return path


@app.get("/records/{record_id}/original")
def download_original(record_id: int, db: Session = Depends(get_db), me: Person = Depends(current_user)):
    record = _get_record(db, me, record_id)
    folder = Path(record.storage_dir)
    original = next(folder.glob("original*"), None)
    if original is None:
        raise HTTPException(404, "원본이 없어요.")
    return FileResponse(original, filename=record.original_name)


@app.get("/records/{record_id}/pdf")
def download_pdf(record_id: int, db: Session = Depends(get_db), me: Person = Depends(current_user)):
    record = _get_record(db, me, record_id)
    if record.pdf_source == "original":
        return download_original(record_id, db, me)
    path = _stored(record, "bundle.pdf")
    return FileResponse(path, filename=record.pdf_name, media_type="application/pdf")


@app.get("/records/{record_id}/proof")
def download_proof(record_id: int, db: Session = Depends(get_db), me: Person = Depends(current_user)):
    """증명 파일 묶음(zip): 묶음 기록 + 시간 증명서 + 확인 방법 안내."""
    record = _get_record(db, me, record_id)
    folder = Path(record.storage_dir)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(folder / "manifest.json", "manifest.json")
        lines = [
            "Lean ELN 증명 파일 안내",
            "",
            f"묶음 지문(SHA-256): {record.bundle_sha256}",
            "",
            "manifest.json  : 원본 파일과 PDF의 지문, 올린 시각, 프로젝트 정보가 담긴 묶음 기록",
            "tsa_N.tsr      : 위 묶음 지문에 찍힌 RFC 3161 시간 증명서",
            "",
            "직접 확인하는 방법 (OpenSSL):",
            "  openssl ts -reply -in tsa_1.tsr -token_in -text",
            "  → 'Message data' 값이 위 묶음 지문과 같고, 'Time stamp' 가 증명 시각이에요.",
            "",
        ]
        for t in record.timestamps:
            if t.status == "granted" and t.token_file:
                z.write(folder / t.token_file, t.token_file)
                lines.append(f"{t.token_file}: {t.tsa_url} / {kst(t.gen_time)} (한국 시간)")
        if record.signatures:
            lines += ["", "서명:", "  sig_N.json       : 누가, 어떤 역할로, 어떤 묶음 지문에 서명했는지",
                      "  sig_N_tsa_M.tsr  : 위 서명 파일의 지문에 찍힌 시간 증명서", ""]
        for sig in record.signatures:
            if sig.payload_file and (folder / sig.payload_file).exists():
                z.write(folder / sig.payload_file, sig.payload_file)
            lines.append(f"{sig.payload_file}: {SIGN_KIND[sig.kind]} · {sig.signer_name} · {kst(sig.signed_at)}"
                         f" · 지문 {sig.payload_sha256}")
            for t in sig.timestamp_results:
                if t.get("ok") and t.get("file") and (folder / t["file"]).exists():
                    z.write(folder / t["file"], t["file"])
        z.writestr("README.txt", "\n".join(lines))
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="proof_{record.id}.zip"'},
    )


# ---------- 서명 ----------
def eligible_signers(record: Record, kind: str) -> list[ProjectMember]:
    """이 기록에 지금 서명할 수 있는 사람 목록.

    기록자 서명: 기록을 올린 사람 (예전 기록이라 연결이 없으면 연구책임자·참여연구원 누구나)
    점검 서명: 기록자 서명이 끝난 뒤, 연구책임자. 본인 기록은 다른 연구책임자가 점검해요.
              (연구책임자가 본인 한 명뿐이면 본인 점검을 허용하고 "본인 점검"으로 표시해요.)
    """
    project = record.project
    if kind == "write":
        if record.write_signature:
            return []
        wm = record.writer_member
        if wm is not None:
            return [wm] if wm.active else []
        return project.writers
    if kind == "review":
        if record.write_signature is None or record.review_signature:
            return []
        leaders = project.leaders
        writer_person = record.writer_member.person_id if record.writer_member else None
        others = [m for m in leaders if writer_person is None or m.person_id != writer_person]
        return others or leaders
    return []


def _add_signature(db: Session, record: Record, project: Project, member: ProjectMember,
                   kind: str, comment: str) -> Signature:
    writer_person = record.writer_member.person_id if record.writer_member else None
    sig = Signature(
        record_id=record.id, kind=kind, member_id=member.id, person_id=member.person_id,
        signer_name=member.name, signer_email=member.email, signer_role=member.role,
        self_review=(kind == "review" and writer_person is not None and member.person_id == writer_person),
        comment=comment.strip()[:1000], signed_at=utcnow(),
    )
    db.add(sig)
    db.flush()
    payload = {
        "signature_id": sig.id,
        "kind": kind,
        "record": {"id": record.id, "bundle_sha256": record.bundle_sha256,
                   "original_name": record.original_name, "original_sha256": record.original_sha256},
        "project": {"id": project.id, "name": project.name},
        "signer": {"name": member.name, "email": member.email, "role": ROLES.get(member.role, member.role)},
        "self_review": sig.self_review,
        "comment": sig.comment,
        "signed_at": sig.signed_at.isoformat(),
    }
    sig.payload_file, sig.payload_sha256, sig.timestamps_json = signing.create_signature_files(
        Path(record.storage_dir), sig.id, payload, get_timestamps=sign_timestamps
    )
    return sig


@app.post("/records/{record_id}/sign")
def sign_record(
    record_id: int,
    kind: str = Form(...),
    password: str = Form(""),
    comment: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(current_user),
):
    _require_writable(me)
    record = _get_record(db, me, record_id)
    back = f"/records/{record_id}"
    if kind not in SIGN_KIND:
        raise HTTPException(400, "서명 종류가 이상해요.")
    member = next((m for m in eligible_signers(record, kind) if m.person_id == me.id), None)
    if member is None:
        msg = "지금 이 서명을 할 수 없어요."
        return RedirectResponse(f"{back}?error={quote(msg)}", status_code=303)
    # 서명은 본인 확인을 위해 비밀번호를 한 번 더 입력해요.
    if not auth.verify_password(password, me.password_hash):
        msg = "서명하려면 내 비밀번호를 정확히 입력해 주세요."
        return RedirectResponse(f"{back}?error={quote(msg)}", status_code=303)
    _add_signature(db, record, record.project, member, kind, comment)
    db.commit()
    msg = f"{member.name} 님의 {SIGN_KIND[kind]}을 남겼어요."
    return RedirectResponse(f"{back}?msg={quote(msg)}", status_code=303)


@app.get("/inbox")
def inbox(request: Request, db: Session = Depends(get_db), me: Person = Depends(current_user)):
    """서명함: 로그인한 내가 서명할 기록, 점검할 기록, 서명한 기록."""
    to_write, to_review, done = [], [], []
    if True:
        records = db.scalars(
            _scope(select(Record).join(Project), me)
            .options(
                selectinload(Record.project).selectinload(Project.members),
                selectinload(Record.signatures),
                selectinload(Record.writer_member),
                selectinload(Record.timestamps),
            )
            .order_by(Record.id.desc())
        ).all()
        for r in records:
            if any(m.person_id == me.id for m in eligible_signers(r, "write")):
                to_write.append(r)
            elif any(m.person_id == me.id for m in eligible_signers(r, "review")):
                to_review.append(r)
            elif any(sig.person_id == me.id for sig in r.signatures):
                done.append(r)
    return render(request, "inbox.html", active="inbox",
                  to_write=to_write, to_review=to_review, done=done[:50])


# ---------- 기록 보관함 ----------
def _archive_records(db: Session, me: Person, q: str, project_id: int | None,
                     status: str = "", limit: int | None = 500) -> list[Record]:
    stmt = (
        _scope(select(Record).join(Project), me)
        .options(selectinload(Record.project), selectinload(Record.timestamps),
                 selectinload(Record.signatures))
        .order_by(Record.id.desc())
    )
    if project_id:
        stmt = stmt.where(Record.project_id == project_id)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(Record.original_name.ilike(like), Record.memo.ilike(like), Record.writer_name.ilike(like))
        )
    if limit:
        stmt = stmt.limit(limit)
    rows = db.scalars(stmt).all()
    if status in SIGN_STATUS:
        rows = [r for r in rows if r.sign_status == status]
    return rows


@app.get("/archive")
def archive(
    request: Request, q: str = "", project_id: int | None = None, status: str = "",
    db: Session = Depends(get_db), me: Person = Depends(current_user),
):
    company = me.company
    rows = _archive_records(db, me, q, project_id, status)
    project_rows = db.scalars(_scope(select(Project), me).order_by(Project.id.desc())).all()
    return render(
        request, "archive.html", active="archive", records=rows, projects=project_rows,
        q=q, project_id=project_id, status=status,
    )


@app.get("/archive/export.xlsx")
def archive_export(
    q: str = "", project_id: int | None = None, status: str = "", db: Session = Depends(get_db), me: Person = Depends(current_user)
):
    """보관함에서 보고 있는 목록을 그대로 엑셀 파일로 내려줍니다 (개수 제한 없음)."""
    company = me.company
    rows = _archive_records(db, me, q, project_id, status, limit=None)
    data = excel.records_workbook(rows, company.name, kst)
    stamp = kst(utcnow())[:10].replace("-", "")
    filename = quote(f"LeanELN_기록목록_{stamp}.xlsx")
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


# ---------- 파일 검증 ----------
@app.get("/verify")
def verify_form(request: Request, me: Person = Depends(current_user)):
    return render(request, "verify.html", active="verify", result=None)


@app.post("/verify")
def verify(request: Request, file: UploadFile = File(...), db: Session = Depends(get_db), me: Person = Depends(current_user)):
    with tempfile.TemporaryDirectory() as tmp:
        path = _save_upload(file, Path(tmp), "check")
        digest = sha256_file(path)
    company = me.company
    record = db.scalar(
        _scope(select(Record).join(Project), me)
        .where(
            or_(
                Record.original_sha256 == digest,
                Record.pdf_sha256 == digest,
                Record.bundle_sha256 == digest,
            )
        )
        .options(selectinload(Record.project), selectinload(Record.timestamps), selectinload(Record.signatures))
        .limit(1)
    )
    matched_as = None
    ts_checks, sig_checks = (_check_record_timestamps(record) if record is not None else ({}, {}))
    if record is not None:
        if record.original_sha256 == digest:
            matched_as = "원본 파일"
        elif record.pdf_sha256 == digest:
            matched_as = "보기용 PDF"
        else:
            matched_as = "묶음 기록(manifest.json)"
    return render(
        request, "verify.html", active="verify",
        result={"digest": digest, "record": record, "matched_as": matched_as, "name": file.filename,
                "ts_checks": ts_checks, "sig_checks": sig_checks},
    )


# 수퍼관리자 화면 (6단계) — 맨 끝에서 불러와요.
from . import superadmin  # noqa: E402,F401
