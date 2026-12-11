"""수퍼관리자 화면 (6단계): 서비스 운영사가 고객 회사 전체를 관리해요.

  /super              회사 목록 (상태, 사용량, 미납, 권장 단계)
  /super/companies/{id}  회사 상세 (정보, 상태 변경, 청구서, 관리자 초대, 기록)
  /super/invoices     청구서 전체, 월 일괄 청구
  /super/security     보안 (로그인 실패, 잠긴 계정, OTP 안 쓰는 관리자)
  /super/system       시스템 상태 (DB, 디스크, 타임스탬프 서버 성공률, 변환기)

미납 처리 원칙: 정상 → 유예 → 읽기 전용 → 해지 예정. 어떤 단계에서도 열람·내보내기는 막지 않아요.
상태는 수퍼관리자가 직접 바꿔요 (화면에 '권장 단계'만 알려 줌).
"""
import shutil
from datetime import date, timedelta
from urllib.parse import quote

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, selectinload

from . import auth, config
from .auth import super_user
from .db import get_db
from .main import _clean_email, app, audit, change_credits, kst, paid_enabled, render
from .models import (
    COMPANY_STATUS, COMPANY_STATUS_HELP, CREDIT_KIND, INVOICE_STATUS, AuditLog, Company, CreditLedger, Invoice,
    LoginSession, Person, Project, Record, Timestamp, utcnow,
)

# 미납 며칠이면 어느 단계를 권할지
SUGGEST_AFTER_DAYS = [(60, "terminating"), (30, "readonly"), (1, "grace")]
ACTION_LABEL = {
    "setup": "처음 설정", "login_ok": "로그인", "login_fail": "로그인 실패", "login_lock": "계정 잠김",
    "otp_fail": "OTP 실패", "super_company_new": "회사 추가", "super_company_edit": "회사 정보 수정",
    "super_status": "상태 변경", "super_invite": "관리자 링크 발급", "super_invoice_new": "청구서 발행",
    "super_invoice_paid": "입금 확인", "super_invoice_tax": "세금계산서 기록", "super_invoice_void": "청구서 취소",
    "super_invoice_batch": "월 일괄 청구", "super_credit": "크레딧 충전·조정",
}


def today_kst() -> date:
    return (utcnow() + timedelta(hours=9)).date()


def won(n) -> str:
    return f"{int(n or 0):,}원"


def _back(url: str, msg: str = "", error: bool = False) -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    return RedirectResponse(f"{url}{sep}{'error' if error else 'msg'}={quote(msg)}", status_code=303)


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise HTTPException(400, f"날짜 형식이 이상해요: {value}")


def _int(value: str, default: int = 0) -> int:
    value = (value or "").replace(",", "").replace("원", "").strip()
    try:
        return int(value) if value else default
    except ValueError:
        raise HTTPException(400, f"숫자를 넣어 주세요: {value}")


def suggest_status(max_overdue: int) -> str:
    for days, status in SUGGEST_AFTER_DAYS:
        if max_overdue >= days:
            return status
    return "active"


def company_rows(db: Session) -> list[dict]:
    today = today_kst()
    companies = db.scalars(select(Company).order_by(Company.id)).all()
    rows = []
    for c in companies:
        persons = db.scalars(select(Person).where(Person.company_id == c.id, Person.active.is_(True))).all()
        project_count = db.scalar(select(func.count(Project.id)).where(Project.company_id == c.id)) or 0
        rec = db.execute(
            select(func.count(Record.id), func.coalesce(func.sum(Record.original_size), 0))
            .join(Project).where(Project.company_id == c.id)
        ).one()
        invoices = db.scalars(select(Invoice).where(Invoice.company_id == c.id, Invoice.status == "unpaid")).all()
        max_overdue = max((i.overdue_days(today) for i in invoices), default=0)
        rows.append({
            "company": c,
            "people": len(persons),
            "accounts": sum(1 for p in persons if p.password_hash),
            "admins": [p for p in persons if p.is_admin],
            "projects": project_count,
            "records": rec[0],
            "storage_mb": round(rec[1] / 1024 / 1024, 1),
            "unpaid": sum(i.total for i in invoices),
            "max_overdue": max_overdue,
            "suggest": suggest_status(max_overdue),
            "credits": c.credit_balance or 0,
        })
    return rows


# ---------- 회사 목록 ----------
@app.get("/super")
def super_home(request: Request, msg: str = "", error: str = "", db: Session = Depends(get_db),
               me: Person = Depends(super_user)):
    rows = company_rows(db)
    totals = {
        "companies": len(rows), "people": sum(r["people"] for r in rows),
        "records": sum(r["records"] for r in rows), "unpaid": sum(r["unpaid"] for r in rows),
        "overdue_companies": sum(1 for r in rows if r["max_overdue"] > 0),
    }
    return render(request, "super_home.html", active="super", rows=rows, totals=totals, msg=msg, error=error,
                  COMPANY_STATUS=COMPANY_STATUS, won=won)


@app.post("/super/companies")
def super_company_new(
    request: Request,
    name: str = Form(""), admin_name: str = Form(""), admin_email: str = Form(""),
    monthly_fee: str = Form("0"), business_no: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(super_user),
):
    try:
        email = _clean_email(admin_email)
    except ValueError as e:
        return _back("/super", str(e), error=True)
    if not (name.strip() and admin_name.strip() and email):
        return _back("/super", "회사 이름, 관리자 이름, 관리자 이메일을 모두 넣어 주세요.", error=True)
    if db.scalar(select(Person).where(Person.email == email, Person.password_hash != "").limit(1)):
        return _back("/super", f"{email} 은(는) 이미 다른 계정에서 쓰고 있어요.", error=True)
    company = Company(name=name.strip()[:200], monthly_fee=_int(monthly_fee), business_no=business_no.strip()[:20],
                      billing_name=admin_name.strip()[:100], billing_email=email)
    db.add(company)
    db.flush()
    admin = Person(company_id=company.id, name=admin_name.strip()[:100], email=email, is_admin=True)
    db.add(admin)
    db.flush()
    link = _make_invite(db, request, admin)
    audit(db, "super_company_new", f"{company.name} / 관리자 {email}", person=me, company_id=company.id,
          request=request)
    db.commit()
    return render(request, "invite_link.html", active="super", person=admin, link=link, kind="고객사 관리자 초대",
                  days=auth.INVITE_DAYS, back_url=f"/super/companies/{company.id}")


def _make_invite(db: Session, request: Request, person: Person) -> str:
    token = auth.new_token()
    person.invite_token_hash = auth.token_hash(token)
    person.invite_expires = auth.now() + timedelta(days=auth.INVITE_DAYS)
    base = config.PUBLIC_URL if config.PUBLIC_URL and "localhost" not in config.PUBLIC_URL else str(request.base_url)
    return base.rstrip("/") + f"/invite/{token}"


# ---------- 회사 상세 ----------
def _company(db: Session, company_id: int) -> Company:
    c = db.get(Company, company_id)
    if c is None:
        raise HTTPException(404, "회사를 찾을 수 없어요.")
    return c


@app.get("/super/companies/{company_id}")
def super_company(company_id: int, request: Request, msg: str = "", error: str = "",
                  db: Session = Depends(get_db), me: Person = Depends(super_user)):
    c = _company(db, company_id)
    row = next(r for r in company_rows(db) if r["company"].id == c.id)
    invoices = db.scalars(select(Invoice).where(Invoice.company_id == c.id).order_by(Invoice.id.desc())).all()
    logs = db.scalars(select(AuditLog).where(AuditLog.company_id == c.id).order_by(AuditLog.id.desc()).limit(30)).all()
    ledger = db.scalars(select(CreditLedger).where(CreditLedger.company_id == c.id)
                        .order_by(CreditLedger.id.desc()).limit(30)).all()
    today = today_kst()
    return render(request, "super_company.html", active="super", c=c, row=row, invoices=invoices, logs=logs,
                  ledger=ledger, CREDIT_KIND=CREDIT_KIND, credit_price=c.credit_price or config.CREDIT_PRICE,
                  paid_enabled=paid_enabled(),
                  msg=msg, error=error, today=today, COMPANY_STATUS=COMPANY_STATUS,
                  COMPANY_STATUS_HELP=COMPANY_STATUS_HELP, won=won, ACTION_LABEL=ACTION_LABEL,
                  default_period=today.strftime("%Y-%m"), default_due=(today + timedelta(days=14)).isoformat())


@app.post("/super/companies/{company_id}/edit")
def super_company_edit(
    company_id: int, request: Request,
    name: str = Form(""), monthly_fee: str = Form("0"), business_no: str = Form(""),
    billing_name: str = Form(""), billing_email: str = Form(""), billing_phone: str = Form(""),
    admin_memo: str = Form(""), credit_price: str = Form("0"),
    db: Session = Depends(get_db), me: Person = Depends(super_user),
):
    c = _company(db, company_id)
    url = f"/super/companies/{c.id}"
    try:
        billing_email = _clean_email(billing_email)
    except ValueError as e:
        return _back(url, str(e), error=True)
    if name.strip():
        c.name = name.strip()[:200]
    c.monthly_fee, c.business_no = _int(monthly_fee), business_no.strip()[:20]
    c.billing_name, c.billing_email, c.billing_phone = billing_name.strip()[:100], billing_email, billing_phone.strip()[:50]
    c.admin_memo = admin_memo.strip()
    c.credit_price = _int(credit_price)
    audit(db, "super_company_edit", f"월 기본료 {won(c.monthly_fee)}", person=me, company_id=c.id, request=request)
    db.commit()
    return _back(url, "회사 정보를 저장했어요.")


@app.post("/super/companies/{company_id}/status")
def super_company_status(
    company_id: int, request: Request,
    status: str = Form(...), note: str = Form(""), terminate_on: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(super_user),
):
    c = _company(db, company_id)
    url = f"/super/companies/{c.id}"
    if status not in COMPANY_STATUS:
        return _back(url, "상태를 골라 주세요.", error=True)
    if c.id == me.company_id and status in ("readonly", "terminating"):
        return _back(url, "운영사(내 회사)는 읽기 전용·해지 예정으로 바꿀 수 없어요.", error=True)
    old = c.status_label
    c.status, c.status_note, c.status_changed_at = status, note.strip()[:1000], utcnow()
    c.terminate_on = _date(terminate_on) if status == "terminating" else None
    if status == "terminating" and c.terminate_on is None:
        c.terminate_on = today_kst() + timedelta(days=30)
    audit(db, "super_status", f"{old} → {c.status_label}" + (f" / {note.strip()}" if note.strip() else ""),
          person=me, company_id=c.id, request=request)
    db.commit()
    return _back(url, f"상태를 '{c.status_label}'(으)로 바꿨어요.")


@app.post("/super/companies/{company_id}/invite/{person_id}")
def super_invite(company_id: int, person_id: int, request: Request,
                 db: Session = Depends(get_db), me: Person = Depends(super_user)):
    c = _company(db, company_id)
    person = db.get(Person, person_id)
    if person is None or person.company_id != c.id or not person.active or not person.email:
        raise HTTPException(404, "사람을 찾을 수 없어요.")
    link = _make_invite(db, request, person)
    audit(db, "super_invite", f"{person.name} <{person.email}>", person=me, company_id=c.id, request=request)
    db.commit()
    kind = "비밀번호 재설정" if person.password_hash else "고객사 관리자 초대"
    return render(request, "invite_link.html", active="super", person=person, link=link, kind=kind,
                  days=auth.INVITE_DAYS, back_url=f"/super/companies/{c.id}")


# ---------- 청구서 ----------
@app.post("/super/companies/{company_id}/invoices")
def super_invoice_new(
    company_id: int, request: Request,
    period: str = Form(""), amount: str = Form(""), title: str = Form(""), due_date: str = Form(""),
    vat_included: str = Form(""), memo: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(super_user),
):
    c = _company(db, company_id)
    url = f"/super/companies/{c.id}"
    amt = _int(amount, c.monthly_fee)
    if amt <= 0:
        return _back(url, "청구 금액을 넣어 주세요.", error=True)
    inv = Invoice(company_id=c.id, period=(period or today_kst().strftime("%Y-%m"))[:7],
                  title=title.strip()[:200] or "Lean ELN 이용료", amount=amt,
                  vat=0 if vat_included else round(amt * 0.1),
                  due_date=_date(due_date) or today_kst() + timedelta(days=14), memo=memo.strip())
    db.add(inv)
    audit(db, "super_invoice_new", f"{inv.period} {won(inv.amount + inv.vat)}", person=me, company_id=c.id,
          request=request)
    db.commit()
    return _back(url, f"{inv.period} 청구서를 만들었어요 ({won(inv.total)}, 부가세 포함).")


@app.post("/super/invoices/generate")
def super_invoice_batch(
    request: Request, period: str = Form(""), due_date: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(super_user),
):
    """이번 달 청구서 일괄 생성: 월 기본료가 있고, 그 달 청구서가 없고, 해지 예정이 아닌 회사."""
    period = (period or today_kst().strftime("%Y-%m"))[:7]
    due = _date(due_date) or today_kst() + timedelta(days=14)
    made = []
    for c in db.scalars(select(Company).where(Company.monthly_fee > 0, Company.status != "terminating")).all():
        exists = db.scalar(select(Invoice.id).where(
            Invoice.company_id == c.id, Invoice.period == period, Invoice.status != "void").limit(1))
        if exists:
            continue
        db.add(Invoice(company_id=c.id, period=period, title="Lean ELN 이용료", amount=c.monthly_fee,
                       vat=round(c.monthly_fee * 0.1), due_date=due))
        made.append(c.name)
    audit(db, "super_invoice_batch", f"{period}: {len(made)}곳 ({', '.join(made)})", person=me, request=request)
    db.commit()
    return _back("/super/invoices", f"{period} 청구서 {len(made)}장을 만들었어요." +
                 (" (이미 있거나 월 기본료가 없는 회사는 건너뛰었어요)" if not made else ""))


def _invoice(db: Session, invoice_id: int) -> Invoice:
    inv = db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "청구서를 찾을 수 없어요.")
    return inv


def _invoice_back(inv: Invoice, back: str, msg: str, error: bool = False):
    return _back(back or f"/super/companies/{inv.company_id}", msg, error)


@app.post("/super/invoices/{invoice_id}/paid")
def super_invoice_paid(
    invoice_id: int, request: Request,
    paid_at: str = Form(""), paid_amount: str = Form(""), payer_name: str = Form(""), back: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(super_user),
):
    inv = _invoice(db, invoice_id)
    if inv.status == "void":
        return _invoice_back(inv, back, "취소된 청구서예요.", error=True)
    inv.status, inv.paid_at = "paid", _date(paid_at) or today_kst()
    inv.paid_amount, inv.payer_name = _int(paid_amount, inv.total), payer_name.strip()[:100]
    note = "" if inv.paid_amount == inv.total else f" (청구액 {won(inv.total)}과 다름)"
    if inv.credits and not inv.credits_granted:
        change_credits(db, inv.company, inv.credits, "charge", f"충전 청구서 {inv.period} 입금 확인",
                       actor=f"{me.name} <{me.email}>", invoice_id=inv.id)
        inv.credits_granted = True
        note += f" 크레딧 {inv.credits}건을 지급했어요."
    audit(db, "super_invoice_paid", f"{inv.period} {won(inv.paid_amount)} {inv.payer_name}{note}", person=me,
          company_id=inv.company_id, request=request)
    db.commit()
    return _invoice_back(inv, back, f"{inv.period} 입금을 확인했어요.{note}")


@app.post("/super/invoices/{invoice_id}/tax")
def super_invoice_tax(
    invoice_id: int, request: Request,
    tax_invoice_no: str = Form(""), tax_invoice_date: str = Form(""), back: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(super_user),
):
    inv = _invoice(db, invoice_id)
    inv.tax_invoice_no = tax_invoice_no.strip()[:50]
    inv.tax_invoice_date = _date(tax_invoice_date) or today_kst()
    audit(db, "super_invoice_tax", f"{inv.period} 승인번호 {inv.tax_invoice_no}", person=me,
          company_id=inv.company_id, request=request)
    db.commit()
    return _invoice_back(inv, back, "세금계산서 발행 기록을 저장했어요.")


@app.post("/super/invoices/{invoice_id}/void")
def super_invoice_void(invoice_id: int, request: Request, back: str = Form(""),
                       db: Session = Depends(get_db), me: Person = Depends(super_user)):
    inv = _invoice(db, invoice_id)
    if inv.status == "paid":
        return _invoice_back(inv, back, "입금 완료된 청구서는 취소할 수 없어요.", error=True)
    inv.status = "void"
    audit(db, "super_invoice_void", f"{inv.period} {won(inv.total)}", person=me, company_id=inv.company_id,
          request=request)
    db.commit()
    return _invoice_back(inv, back, "청구서를 취소했어요.")


@app.get("/super/invoices")
def super_invoices(request: Request, status: str = "", period: str = "", msg: str = "", error: str = "",
                   db: Session = Depends(get_db), me: Person = Depends(super_user)):
    stmt = select(Invoice).options(selectinload(Invoice.company)).order_by(Invoice.id.desc())
    if status in INVOICE_STATUS:
        stmt = stmt.where(Invoice.status == status)
    if period:
        stmt = stmt.where(Invoice.period == period[:7])
    invoices = db.scalars(stmt.limit(500)).all()
    today = today_kst()
    return render(request, "super_invoices.html", active="super", invoices=invoices, status=status, period=period,
                  msg=msg, error=error, today=today, INVOICE_STATUS=INVOICE_STATUS, won=won,
                  default_period=today.strftime("%Y-%m"), default_due=(today + timedelta(days=14)).isoformat(),
                  sums={"unpaid": sum(i.total for i in invoices if i.status == "unpaid"),
                        "paid": sum(i.paid_amount for i in invoices if i.status == "paid")})


# ---------- 크레딧 ----------
@app.post("/super/companies/{company_id}/credits")
def super_credit(
    company_id: int, request: Request,
    credits: str = Form(""), mode: str = Form("invoice"), unit_price: str = Form(""), reason: str = Form(""),
    db: Session = Depends(get_db), me: Person = Depends(super_user),
):
    """크레딧 충전.
    mode=invoice : 충전 청구서를 만들고, 입금 확인할 때 크레딧을 지급해요 (기본)
    mode=now     : 바로 지급 (이미 입금받았거나 무상 제공)
    mode=adjust  : 늘리거나 줄이기 (음수 가능, 사유 필수)
    """
    c = _company(db, company_id)
    url = f"/super/companies/{c.id}"
    n = _int(credits)
    actor = f"{me.name} <{me.email}>"
    if mode == "adjust":
        if n == 0 or not reason.strip():
            return _back(url, "조정할 건수(+/-)와 사유를 넣어 주세요.", error=True)
        if (c.credit_balance or 0) + n < 0:
            return _back(url, "크레딧이 0보다 적어질 수는 없어요.", error=True)
        change_credits(db, c, n, "adjust", reason.strip(), actor=actor)
        msg = f"크레딧을 {n:+d}건 조정했어요."
    elif n <= 0:
        return _back(url, "충전할 건수를 넣어 주세요.", error=True)
    elif mode == "now":
        change_credits(db, c, n, "charge", reason.strip() or "바로 지급", actor=actor)
        msg = f"크레딧 {n}건을 바로 지급했어요."
    else:
        price = _int(unit_price, c.credit_price or config.CREDIT_PRICE)
        inv = Invoice(company_id=c.id, period=today_kst().strftime("%Y-%m"), title=f"크레딧 {n}건 충전",
                      amount=n * price, vat=round(n * price * 0.1), due_date=today_kst() + timedelta(days=14),
                      credits=n, memo=f"건당 {won(price)}")
        db.add(inv)
        msg = f"크레딧 {n}건 충전 청구서를 만들었어요 ({won(inv.amount + inv.vat)}). 입금 확인하면 지급돼요."
    audit(db, "super_credit", msg, person=me, company_id=c.id, request=request)
    db.commit()
    return _back(url, msg)


# ---------- 보안 ----------
@app.get("/super/security")
def super_security(request: Request, db: Session = Depends(get_db), me: Person = Depends(super_user)):
    since = utcnow() - timedelta(days=7)
    fails = db.scalars(
        select(AuditLog).where(AuditLog.action.in_(["login_fail", "login_lock", "otp_fail"]), AuditLog.at >= since)
        .order_by(AuditLog.id.desc()).limit(200)
    ).all()
    now = auth.now()
    locked = [p for p in db.scalars(select(Person).where(Person.locked_until.isnot(None))).all()
              if auth.aware(p.locked_until) > now]
    no_otp_admins = db.scalars(
        select(Person).options(selectinload(Person.company))
        .where(Person.is_admin.is_(True), Person.active.is_(True), Person.password_hash != "",
               Person.totp_enabled.is_(False))
    ).all()
    sessions = db.execute(
        select(Company.name, func.count(LoginSession.id))
        .join(Person, LoginSession.person_id == Person.id).join(Company, Person.company_id == Company.id)
        .where(LoginSession.expires_at > now).group_by(Company.name)
    ).all()
    ip_counts: dict[str, int] = {}
    for f in fails:
        ip_counts[f.ip] = ip_counts.get(f.ip, 0) + 1
    recent = db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(50)).all()
    return render(request, "super_security.html", active="super", fails=fails, locked=locked,
                  no_otp_admins=no_otp_admins, sessions=sessions, ACTION_LABEL=ACTION_LABEL,
                  top_ips=sorted(ip_counts.items(), key=lambda x: -x[1])[:10], recent=recent)


# ---------- 시스템 상태 ----------
@app.get("/super/system")
def super_system(request: Request, db: Session = Depends(get_db), me: Person = Depends(super_user)):
    checks = []
    try:
        db.execute(text("SELECT 1"))
        checks.append(("데이터베이스", True, db.bind.dialect.name))
    except Exception as e:  # pragma: no cover
        checks.append(("데이터베이스", False, str(e)[:200]))
    soffice = shutil.which(config.SOFFICE_BIN) or shutil.which("soffice")
    checks.append(("문서 변환기 (LibreOffice)", bool(soffice), soffice or "없음 — 한글·워드 PDF 변환이 안 돼요"))
    pdftotext = shutil.which("pdftotext")
    checks.append(("PDF 글자 추출 (누락 검사)", bool(pdftotext), pdftotext or "없음 — 대신 느린 방식을 써요"))
    checks.append(("유료 시간 증명 서버", paid_enabled(),
                   ", ".join(config.PAID_TSA_URLS) if paid_enabled() else "설정 안 됨 — 업체 계약 후 .env 의 PAID_TSA_URLS 에 넣으면 유료 건이 켜져요"))
    try:
        du = shutil.disk_usage(config.DATA_DIR)
        free_pct = du.free / du.total * 100
        checks.append(("저장 공간", free_pct > 15,
                       f"남은 공간 {du.free / 1024**3:.1f}GB / 전체 {du.total / 1024**3:.1f}GB ({free_pct:.0f}% 남음)"))
    except OSError as e:
        checks.append(("저장 공간", False, str(e)[:200]))

    since = utcnow() - timedelta(days=7)
    tsa = db.execute(
        select(Timestamp.tsa_url, Timestamp.status, func.count(Timestamp.id))
        .join(Record).where(Record.created_at >= since).group_by(Timestamp.tsa_url, Timestamp.status)
    ).all()
    tsa_stats: dict[str, dict] = {}
    for url, st, n in tsa:
        tsa_stats.setdefault(url, {"granted": 0, "failed": 0})[st] = n
    counts = {
        "회사": db.scalar(select(func.count(Company.id))),
        "구성원 (사용 중)": db.scalar(select(func.count(Person.id)).where(Person.active.is_(True))),
        "로그인 계정": db.scalar(select(func.count(Person.id)).where(Person.password_hash != "")),
        "프로젝트": db.scalar(select(func.count(Project.id))),
        "기록": db.scalar(select(func.count(Record.id))),
        "최근 7일 기록": db.scalar(select(func.count(Record.id)).where(Record.created_at >= since)),
        "원본 파일 합계": f"{(db.scalar(select(func.coalesce(func.sum(Record.original_size), 0))) or 0) / 1024**2:.1f}MB",
    }
    return render(request, "super_system.html", active="super", checks=checks, tsa_stats=tsa_stats,
                  counts=counts, tsa_urls=config.TSA_URLS, backup_urls=config.TSA_BACKUP_URLS,
                  now=kst(utcnow()))
