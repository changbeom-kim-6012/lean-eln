"""관리 명령 (서버 터미널에서 실행).

새 고객 회사 추가 (6단계 수퍼관리자 화면이 생기기 전까지 이 명령을 써요):
    docker compose exec app python -m app.manage create-company "고객사 이름" "관리자 이름" admin@customer.com

회사 목록 보기:
    docker compose exec app python -m app.manage list-companies

관리자 초대(비밀번호 재설정) 링크 다시 만들기:
    docker compose exec app python -m app.manage invite admin@customer.com
"""
import sys

from sqlalchemy import select

from . import auth, config
from .db import SessionLocal
from .main import _clean_email, startup
from .models import Company, Person


def _invite_link(db, person: Person) -> str:
    token = auth.new_token()
    person.invite_token_hash = auth.token_hash(token)
    person.invite_expires = auth.now() + auth.timedelta(days=auth.INVITE_DAYS)
    db.commit()
    return f"{config.PUBLIC_URL}/invite/{token}"


def create_company(name: str, admin_name: str, admin_email: str) -> None:
    admin_email = _clean_email(admin_email)
    if not admin_email:
        raise SystemExit("관리자 이메일이 필요해요.")
    with SessionLocal() as db:
        if db.scalar(select(Person).where(Person.email == admin_email, Person.password_hash != "").limit(1)):
            raise SystemExit(f"{admin_email} 은(는) 이미 다른 계정에서 쓰고 있어요.")
        company = Company(name=name.strip())
        db.add(company)
        db.flush()
        person = Person(company_id=company.id, name=admin_name.strip(), email=admin_email, is_admin=True)
        db.add(person)
        db.flush()
        link = _invite_link(db, person)
        print(f"회사를 만들었어요: {company.name} (번호 {company.id})")
        print(f"관리자: {person.name} <{person.email}>")
        print(f"아래 초대 링크를 관리자에게 보내 주세요 ({auth.INVITE_DAYS}일 동안 한 번만 쓸 수 있어요):")
        print(link)


def list_companies() -> None:
    with SessionLocal() as db:
        for c in db.scalars(select(Company).order_by(Company.id)).all():
            admins = [p.email for p in c.people if p.is_admin and p.active]
            print(f"{c.id}\t{c.name}\t사람 {len(c.people)}명\t관리자 {', '.join(admins) or '-'}")


def invite(email: str) -> None:
    with SessionLocal() as db:
        person = db.scalar(select(Person).where(Person.email == email.strip().lower(), Person.active.is_(True)).limit(1))
        if person is None:
            raise SystemExit("그 이메일의 사용 중인 구성원이 없어요.")
        print(_invite_link(db, person))


def main(argv: list[str]) -> None:
    startup()
    if len(argv) == 4 and argv[0] == "create-company":
        create_company(argv[1], argv[2], argv[3])
    elif argv == ["list-companies"]:
        list_companies()
    elif len(argv) == 2 and argv[0] == "invite":
        invite(argv[1])
    else:
        print(__doc__)
        raise SystemExit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
