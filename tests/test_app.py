"""웹 화면 전체 시험 (5단계: 로그인 포함).

시험용 데이터베이스는 시험 전체가 같이 써요. 그래서 시험마다 이름을 다르게 씁니다.
"""
import io
import re
import zipfile

import pytest
from fastapi.testclient import TestClient

from app import auth, main
from app.services import bundle

ADMIN_EMAIL = "admin@test.kr"
PW = "Passw0rd-123"


@pytest.fixture
def patched(monkeypatch, fake_timestamps):
    original = bundle.create_bundle
    monkeypatch.setattr(main.bundle_service, "create_bundle",
                        lambda **kw: original(**{**kw, "get_timestamps": fake_timestamps}))
    monkeypatch.setattr(main, "sign_timestamps", fake_timestamps)


def login(c: TestClient, email: str, password: str = PW, follow=True):
    return c.post("/login", data={"email": email, "password": password}, follow_redirects=follow)


@pytest.fixture
def client(patched):
    """기업 관리자로 로그인한 브라우저. 처음이면 '처음 설정'부터 해요."""
    c = TestClient(main.app)
    c.__enter__()
    if "처음 설정" in c.get("/setup").text:
        r = c.post("/setup", data={"company_name": "시험회사", "name": "관리자", "email": ADMIN_EMAIL,
                                   "password": PW, "password2": PW}, follow_redirects=False)
        assert r.status_code == 303
    else:
        login(c, ADMIN_EMAIL)
    yield c
    c.__exit__(None, None, None)


def new_browser() -> TestClient:
    c = TestClient(main.app)
    c.__enter__()
    return c


# ---------- 도우미 ----------
def person_id(name):
    from app.db import SessionLocal
    from app.models import Person
    with SessionLocal() as db:
        return db.query(Person).filter_by(name=name).order_by(Person.id.desc()).first().id


def member_id(name, project_id):
    from app.db import SessionLocal
    from app.models import ProjectMember
    with SessionLocal() as db:
        return db.query(ProjectMember).filter_by(name=name, project_id=project_id) \
            .order_by(ProjectMember.id.desc()).first().id


def add_people(client, *rows):
    """rows: '이름, 이메일, 부서' 문자열들"""
    client.post("/settings/people", data={"bulk": "\n".join(rows)})


def make_project(client, name="과제A", **roles):
    """roles: {이름: 역할}"""
    data = {"name": name}
    for person_name, role in roles.items():
        data[f"role_{person_id(person_name)}"] = role
    r = client.post("/projects", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].split("/")[2].split("?")[0])


def invite_link(admin, name) -> str:
    page = admin.post(f"/settings/people/{person_id(name)}/invite").text
    return re.search(r"/invite/[A-Za-z0-9_\-]+", page).group(0)


def browser_for(admin, name, password=PW) -> TestClient:
    """관리자가 초대 링크를 만들고, 그 사람이 비밀번호를 정해 로그인한 브라우저."""
    c = new_browser()
    r = c.post(invite_link(admin, name), data={"password": password, "password2": password},
               follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


def upload_file(c, pid, name="노트.txt", sign_now=True, expect=303):
    data = {"project_id": pid, "memo": "메모"}
    if sign_now:
        data["sign_now"] = "1"
    r = c.post("/upload", data=data, files={"file": (name, "실험 기록 내용".encode())}, follow_redirects=False)
    assert r.status_code == expect, r.text
    if expect == 303:
        return int(r.headers["location"].split("/")[2].split("?")[0])


# ---------- 시험 ----------
def test_full_flow(client):
    assert client.get("/").status_code == 200
    add_people(client, "김연구, kim@flow.kr, 연구소", "최대표")
    r = client.post("/projects", data={"name": "스마트 처방 시스템", "start_date": "2026-01-01",
                                        "end_date": "2026-12-31",
                                        f"role_{person_id('관리자')}": "leader",
                                        f"role_{person_id('김연구')}": "member",
                                        f"role_{person_id('최대표')}": "viewer"}, follow_redirects=False)
    assert r.status_code == 303
    assert "스마트 처방 시스템" in client.get("/projects").text
    pid = int(r.headers["location"].split("/")[2].split("?")[0])

    content = "주간 회의록\n배합 비율 검토\n".encode("utf-8")
    r = client.post("/upload", data={"project_id": pid, "memo": "1차"},
                    files={"file": ("회의록.txt", content, "text/plain")}, follow_redirects=False)
    assert r.status_code == 303
    detail_url = r.headers["location"]
    page = client.get(detail_url).text
    assert "회의록.txt" in page and "확인" in page and "관리자" in page
    record_id = detail_url.split("/")[2].split("?")[0]
    assert client.get(f"/records/{record_id}/original").content == content

    assert "일치해요" in client.post("/verify", files={"file": ("x.txt", content)}).text
    assert "일치하는 기록이 없어요" in client.post("/verify", files={"file": ("x.txt", content + b"!")}).text

    z = zipfile.ZipFile(io.BytesIO(client.get(f"/records/{record_id}/proof").content))
    assert {"manifest.json", "README.txt", "tsa_1.tsr", "tsa_2.tsr"} <= set(z.namelist())

    assert "회의록.txt" in client.get("/archive", params={"q": "회의"}).text
    assert "회의록.txt" not in client.get("/archive", params={"q": "없는말"}).text


def test_login_required_setup_closed_and_lockout(client):
    anon = new_browser()
    r = anon.get("/archive", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    # 처음 설정은 계정이 생긴 뒤에는 닫혀요
    assert anon.get("/setup", follow_redirects=False).headers["location"] == "/login"
    # 틀린 비밀번호
    assert "맞지 않아요" in login(anon, ADMIN_EMAIL, "wrong-pass-1").text
    # 5번 틀리면 맞는 비밀번호도 잠겨요
    add_people(client, "잠금이, lock@test.kr")
    lock = browser_for(client, "잠금이")
    lock.post("/logout")
    for _ in range(auth.MAX_FAILED_LOGINS):
        login(lock, "lock@test.kr", "wrong-pass-1")
    assert "잠겼어요" in login(lock, "lock@test.kr").text
    # 다른 사이트에서 온 요청은 막아요 (CSRF)
    r = client.post("/settings/people", data={"name": "x"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_permissions_for_members(client):
    add_people(client, "권책임, kwon@test.kr", "권연구, kwon2@test.kr", "권열람, kwon3@test.kr", "권외부, kwon4@test.kr")
    pid = make_project(client, "권한과제", 권책임="leader", 권연구="member", 권열람="viewer")
    other = make_project(client, "남의과제", 관리자="leader")

    member = browser_for(client, "권연구")
    # 관리자 메뉴는 못 들어가요
    assert member.get("/settings/people").status_code == 403
    assert "설정 · 구성원" not in member.get("/").text
    assert member.post("/projects", data={"name": "몰래"}).status_code == 403
    # 참여 안 한 프로젝트는 안 보여요
    assert member.get(f"/projects/{other}").status_code == 404
    assert "남의과제" not in member.get("/projects").text
    assert upload_file(member, other, expect=404) is None
    # 내 프로젝트에는 내 이름으로 올려요
    rid = upload_file(member, pid, name="연구원기록.txt", sign_now=False)
    assert "권연구" in member.get(f"/records/{rid}").text
    # 참여자 관리는 못 해요
    lead = member_id("권책임", pid)
    assert member.post(f"/projects/{pid}/members/{lead}/role", data={"role": "viewer"}).status_code == 403

    viewer = browser_for(client, "권열람")
    assert "연구원기록.txt" in viewer.get("/archive").text   # 보기는 돼요
    upload_file(viewer, pid, expect=403)                     # 올리기는 안 돼요

    # 연구책임자는 자기 프로젝트 참여자를 관리할 수 있어요
    leader = browser_for(client, "권책임")
    r = leader.post(f"/projects/{pid}/members", data={"person_id": person_id("권외부"), "role": "viewer"})
    assert "권외부 님을 열람자(으)로 추가했어요" in r.text

    # 사용 중지하면 바로 로그아웃돼요
    client.post(f"/settings/people/{person_id('권열람')}/deactivate")
    assert viewer.get("/archive", follow_redirects=False).status_code == 303


def test_otp_login_and_company_requirement(client):
    add_people(client, "오티피, otp@test.kr")
    c = browser_for(client, "오티피")
    page = c.get("/account").text
    assert "<svg" in page                       # QR 코드
    secret = re.search(r'<div class="mono" style="font-size: 15px">([A-Z2-7]+)</div>', page).group(1)
    assert "맞지 않아요" in c.post("/account/otp/enable", data={"code": "000000"}).text
    assert "OTP를 켰어요" in c.post("/account/otp/enable", data={"code": auth.totp_code(secret)}).text
    c.post("/logout")
    # 다시 로그인하면 OTP를 물어봐요
    r = login(c, "otp@test.kr", follow=False)
    assert r.headers["location"] == "/login/otp"
    assert c.get("/", follow_redirects=False).headers["location"] == "/login/otp"
    assert "맞지 않아요" in c.post("/login/otp", data={"code": "123456"}).text
    r = c.post("/login/otp", data={"code": auth.totp_code(secret)}, follow_redirects=False)
    assert r.headers["location"] == "/"
    assert c.get("/").status_code == 200

    # 회사 전체 OTP 필수 → OTP 없는 사람은 내 정보 화면으로 보내져요
    add_people(client, "필수이, must@test.kr")
    must = browser_for(client, "필수이")
    # 관리자 본인이 OTP를 안 켰으면 필수로 못 바꿔요 (스스로 잠기는 것 방지)
    assert "먼저 내 정보에서" in client.post("/settings/company", data={"name": "시험회사", "otp_required": "1"}).text
    set_otp_required(True)
    assert must.get("/archive", follow_redirects=False).headers["location"].startswith("/account")
    assert must.get("/account").status_code == 200
    set_otp_required(False)   # 원래대로
    assert must.get("/archive").status_code == 200


def set_otp_required(value: bool):
    from app.db import SessionLocal
    from app.models import Company
    with SessionLocal() as db:
        db.query(Company).filter_by(name="시험회사").one().otp_required = value
        db.commit()


def test_password_change_and_reset(client):
    add_people(client, "비번이, pw@test.kr")
    a = browser_for(client, "비번이")
    b = new_browser()
    login(b, "pw@test.kr")
    assert "지금 비밀번호가 맞지 않아요" in a.post("/account/password", data={
        "current": "wrong", "password": "NewPassw0rd!", "password2": "NewPassw0rd!"}).text
    assert "10자 이상" in a.post("/account/password", data={
        "current": PW, "password": "short1", "password2": "short1"}).text
    assert "바꿨어요" in a.post("/account/password", data={
        "current": PW, "password": "NewPassw0rd!", "password2": "NewPassw0rd!"}).text
    # 다른 브라우저의 로그인은 끊겨요
    assert b.get("/", follow_redirects=False).status_code == 303
    assert login(b, "pw@test.kr", "NewPassw0rd!").status_code == 200
    # 재설정 링크는 한 번만 써요
    link = invite_link(client, "비번이")
    c = new_browser()
    c.post(link, data={"password": "Reset-Passw0rd", "password2": "Reset-Passw0rd"})
    assert "쓸 수 없어요" in new_browser().get(link).text


def test_people_directory(client):
    add_people(client, "가나다, gnd@t.kr, 연구소", "라마바, rmb@t.kr", "가나다2, GND@t.kr")
    page = client.get("/settings/people").text
    assert "가나다" in page and "라마바" in page
    assert "건너뜀" in client.post("/settings/people", data={"bulk": "중복, gnd@t.kr"}).text
    assert "이메일 형식" in client.post("/settings/people", data={"name": "x", "email": "잘못"}).text

    pid = make_project(client, "명부과제", 가나다="leader", 라마바="member")
    client.post(f"/settings/people/{person_id('라마바')}/edit",
                data={"name": "라마바(개명)", "email": "rmb@t.kr", "department": "품질"})
    page = client.get(f"/projects/{pid}").text
    assert "라마바(개명)" in page and "품질" in page

    assert "유일한 연구책임자" in client.post(f"/settings/people/{person_id('가나다')}/deactivate").text
    assert "사용 중지했어요" in client.post(f"/settings/people/{person_id('라마바(개명)')}/deactivate").text
    assert f"role_{person_id('라마바(개명)')}" not in client.get("/projects").text
    # 본인은 사용 중지·관리자 해제 못 해요
    assert "본인은" in client.post(f"/settings/people/{person_id('관리자')}/deactivate").text
    assert "스스로 뺄 수 없어요" in client.post(f"/settings/people/{person_id('관리자')}/admin", data={"make": 0}).text
    # 이메일 없는 사람은 초대 못 해요
    add_people(client, "메일없음")
    assert "이메일을 먼저" in client.post(f"/settings/people/{person_id('메일없음')}/invite").text


def test_project_members_and_roles(client):
    add_people(client, "김책임, kim@test.kr", "이연구, lee@roles.kr", "최대표2", "정연구, jung@test.kr", "남책임")
    r = client.post("/projects", data={"name": "책임자없음", f"role_{person_id('이연구')}": "member"})
    assert "연구책임자를 1명 이상" in r.text

    pid = make_project(client, 김책임="leader", 이연구="member", 최대표2="viewer")
    page = client.get(f"/projects/{pid}").text
    for text in ["김책임", "kim@test.kr", "이연구", "최대표2", "연구책임자", "참여연구원", "열람자"]:
        assert text in page

    leader = member_id("김책임", pid)
    assert "최소 1명" in client.post(f"/projects/{pid}/members/{leader}/role", data={"role": "member"}).text
    assert "최소 1명" in client.post(f"/projects/{pid}/members/{leader}/leave").text

    client.post(f"/projects/{pid}/members", data={"person_id": person_id("정연구"), "role": "leader"})
    assert "이미 참여 중" in client.post(f"/projects/{pid}/members",
                                        data={"person_id": person_id("정연구"), "role": "member"}).text
    assert "참여연구원(으)로 바꿨어요" in client.post(f"/projects/{pid}/members/{leader}/role",
                                                 data={"role": "member"}).text

    lee = member_id("이연구", pid)
    client.post(f"/projects/{pid}/members/{lee}/leave")
    lee_browser = browser_for(client, "이연구")
    assert lee_browser.get(f"/projects/{pid}").status_code == 404      # 참여 종료하면 안 보여요
    client.post(f"/projects/{pid}/members/{lee}/rejoin")
    assert lee_browser.get(f"/projects/{pid}").status_code == 200

    r = client.post(f"/projects/{pid}/edit", data={"name": "과제A 개정", "start_date": "2026-03-01", "end_date": ""})
    assert "과제A 개정" in r.text


def test_leader_name_from_stage1_is_moved_to_members(client):
    from app.db import SessionLocal
    from app.main import startup
    from app.models import Company, Project
    with SessionLocal() as db:
        company = db.query(Company).first()
        db.add(Project(company_id=company.id, name="옛 과제", leader_name="옛책임"))
        db.commit()
    startup()
    startup()  # 두 번 켜져도 한 번만 옮겨요
    with SessionLocal() as db:
        p = db.query(Project).filter_by(name="옛 과제").one()
        assert [(m.name, m.role) for m in p.members] == [("옛책임", "leader")]
        assert p.members[0].person is not None and p.members[0].person.name == "옛책임"


def test_signatures_inbox_and_proof(client):
    add_people(client, "서책임, seo@sig.kr", "서연구, seo2@sig.kr")
    pid = make_project(client, "서명과제", 서책임="leader", 서연구="member")
    writer = browser_for(client, "서연구")
    leader = browser_for(client, "서책임")

    rid = upload_file(writer, pid, sign_now=False)
    assert "기록자 서명 대기" in writer.get(f"/records/{rid}").text
    assert "노트.txt" in writer.get("/inbox").text
    # 점검은 기록자 서명 전에 못 하고, 남이 기록자 서명도 못 해요
    assert "할 수 없어요" in leader.post(f"/records/{rid}/sign", data={"kind": "review", "password": PW}).text
    assert "할 수 없어요" in leader.post(f"/records/{rid}/sign", data={"kind": "write", "password": PW}).text
    # 비밀번호가 틀리면 서명 안 돼요
    assert "비밀번호를 정확히" in writer.post(f"/records/{rid}/sign", data={"kind": "write", "password": "x"}).text
    r = writer.post(f"/records/{rid}/sign", data={"kind": "write", "password": PW})
    assert "기록자 서명을 남겼어요" in r.text and "점검 대기" in r.text
    assert "할 수 없어요" in writer.post(f"/records/{rid}/sign", data={"kind": "write", "password": PW}).text

    assert "노트.txt" in leader.get("/inbox").text
    assert "서명 대기" in leader.get("/").text
    r = leader.post(f"/records/{rid}/sign", data={"kind": "review", "password": PW, "comment": "확인함"})
    assert "점검 서명을 남겼어요" in r.text and "서명 완료" in r.text and "확인함" in r.text

    z = zipfile.ZipFile(io.BytesIO(leader.get(f"/records/{rid}/proof").content))
    names = set(z.namelist())
    sig_files = sorted(n for n in names if n.startswith("sig_") and n.endswith(".json"))
    assert len(sig_files) == 2 and any(n.endswith(".tsr") and n.startswith("sig_") for n in names)
    import json
    kinds = {json.loads(z.read(n))["kind"]: json.loads(z.read(n))["signer"]["name"] for n in sig_files}
    assert kinds == {"write": "서연구", "review": "서책임"}

    rid2 = upload_file(writer, pid, name="두번째.txt", sign_now=True)
    assert "점검 대기" in writer.get(f"/records/{rid2}").text
    page = writer.get("/archive", params={"status": "review_pending", "project_id": pid}).text
    assert "두번째.txt" in page and "노트.txt" not in page


def test_self_review_when_only_leader(client):
    pid = make_project(client, "혼자과제", 관리자="leader")
    rid = upload_file(client, pid, sign_now=True)
    r = client.post(f"/records/{rid}/sign", data={"kind": "review", "password": PW})
    assert "본인 점검" in r.text and "서명 완료" in r.text


def test_excel_export(client):
    from openpyxl import load_workbook
    pid = make_project(client, "엑셀과제", 관리자="leader")
    upload_file(client, pid, name="=수식처럼.txt", sign_now=True)
    r = client.get("/archive/export.xlsx", params={"project_id": pid})
    assert r.status_code == 200 and "spreadsheetml" in r.headers["content-type"]
    ws = load_workbook(io.BytesIO(r.content))["기록 목록"]
    header = [c.value for c in ws[1]]
    row = [c.value for c in ws[2]]
    assert row[header.index("파일명")] == "=수식처럼.txt"
    assert row[header.index("서명 상태")] == "점검 대기"
    assert row[header.index("기록자 서명")] == "관리자"
    assert ws.max_row == 2


def test_manage_create_company(client, capsys):
    from app import manage
    manage.main(["create-company", "고객사A", "고객관리자", "boss@customer.kr"])
    out = capsys.readouterr().out
    link = re.search(r"/invite/[A-Za-z0-9_\-]+", out).group(0)
    c = new_browser()
    c.post(link, data={"password": PW, "password2": PW})
    page = c.get("/").text
    assert "고객사A" in page
    # 다른 회사 자료는 안 보여요
    assert "권한과제" not in c.get("/projects").text and "회의록.txt" not in c.get("/archive").text
    assert c.get("/settings/people").status_code == 200   # 그 회사의 관리자
    assert "관리자@" not in c.get("/settings/people").text


def test_timestamp_verification_shown(client):
    """가짜 기관이 진짜로 서명한 증명서 → '정상' (공인 루트 목록에는 없으니 공인 기관은 아님)."""
    pid = make_project(client, "검증과제", 관리자="leader")
    content = "검증용 기록".encode()
    r = client.post("/upload", data={"project_id": pid, "sign_now": "1"},
                    files={"file": ("검증.txt", content)}, follow_redirects=False)
    rid = int(r.headers["location"].split("/")[2].split("?")[0])
    page = client.get(f"/records/{rid}").text
    assert "증명서 검증" in page and "Test TSA" in page and "기관 서명 확인" in page
    assert "검증 정상" in page    # 서명의 시간 증명도
    page = client.post("/verify", files={"file": ("검증.txt", content)}).text
    assert "시간 증명서 검증" in page and "정상" in page


def test_project_export_zip(client):
    import json
    add_people(client, "내보내기연구, exp@test.kr")
    pid = make_project(client, "내보내기/과제", 관리자="leader", 내보내기연구="member")
    upload_file(client, pid, name="첫번째.txt", sign_now=True)
    upload_file(client, pid, name="두번째.txt", sign_now=False)
    r = client.get(f"/projects/{pid}/export.zip")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = z.namelist()
    assert {"README.txt", "기록목록.xlsx", "project.json"} <= set(names)
    assert any(n.startswith("records/0001_첫번째/") and n.endswith("manifest.json") for n in names)
    assert any(n.startswith("records/0001_첫번째/sig_") for n in names)
    assert any(n.startswith("records/0002_두번째/original") for n in names)
    summary = json.loads(z.read("project.json"))
    assert summary["project"]["name"] == "내보내기/과제"
    assert {m["name"] for m in summary["members"]} == {"관리자", "내보내기연구"}
    assert [rec["original_name"] for rec in summary["records"]] == ["첫번째.txt", "두번째.txt"]
    # manifest 지문이 기록의 묶음 지문과 같아요
    import hashlib
    m = z.read([n for n in names if n.startswith("records/0001_") and n.endswith("manifest.json")][0])
    assert hashlib.sha256(m).hexdigest() == summary["records"][0]["bundle_sha256"]
    # 참여연구원은 통째로 내보내기를 못 해요
    member = browser_for(client, "내보내기연구")
    assert member.get(f"/projects/{pid}/export.zip").status_code == 403


def super_browser(client):
    """수퍼관리자 브라우저 (OTP 켠 상태)."""
    from app.db import SessionLocal
    from app.models import Person
    if not hasattr(super_browser, "secret"):
        add_people(client, "운영자, ops@test.kr")
        with SessionLocal() as db:
            p = db.query(Person).filter_by(email="ops@test.kr").one()
            p.is_super = True
            db.commit()
        c = browser_for(client, "운영자")
        page = c.get("/account").text
        super_browser.secret = re.search(r'<div class="mono" style="font-size: 15px">([A-Z2-7]+)</div>', page).group(1)
        c.post("/account/otp/enable", data={"code": auth.totp_code(super_browser.secret)})
        return c
    c = new_browser()
    login(c, "ops@test.kr")
    c.post("/login/otp", data={"code": auth.totp_code(super_browser.secret)})
    return c


def test_super_admin_access(client):
    add_people(client, "일반이, normal@super.kr")
    normal = browser_for(client, "일반이")
    assert normal.get("/super").status_code == 403
    # 수퍼관리자라도 OTP를 안 켰으면 내 정보로 보내요 (처음 설정한 관리자는 자동으로 수퍼관리자)
    r = client.get("/super", follow_redirects=False)
    assert r.status_code == 303 and "super_otp" in r.headers["location"]
    s = super_browser(client)
    assert s.get("/super").status_code == 200
    assert s.get("/super/security").status_code == 200
    page = s.get("/super/system").text
    assert "데이터베이스" in page and "타임스탬프 서버" in page


def test_super_company_billing_and_status(client):
    from datetime import date, timedelta
    s = super_browser(client)
    page = s.post("/super/companies", data={"name": "미납고객", "admin_name": "미납관리자",
                                            "admin_email": "boss@late.kr", "monthly_fee": "30,000"}).text
    link = re.search(r"/invite/[A-Za-z0-9_\-]+", page).group(0)
    cust = new_browser()
    cust.post(link, data={"password": PW, "password2": PW})
    # 고객사 관리자가 프로젝트를 만들고 기록을 올려요
    pid = make_project(cust, "고객과제", 미납관리자="leader")
    rid = upload_file(cust, pid, name="고객기록.txt", sign_now=False)

    from app.db import SessionLocal
    from app.models import Company, Invoice
    with SessionLocal() as db:
        cid = db.query(Company).filter_by(name="미납고객").one().id

    # 기한이 지난 청구서 → 권장 단계 표시
    overdue = (date.today() - timedelta(days=35)).isoformat()
    r = s.post(f"/super/companies/{cid}/invoices", data={"period": "2026-10", "amount": "30000", "due_date": overdue})
    assert "33,000원" in r.text            # 부가세 10% 포함
    page = s.get("/super").text
    assert "미납고객" in page and "읽기 전용" in page   # 30일 넘게 지남 → 읽기 전용 권장

    # 고객사 관리자 화면에 청구 내역
    assert "2026-10" in cust.get("/settings/people").text

    # 읽기 전용으로 바꾸면: 올리기·서명·새 프로젝트 막힘, 열람·내보내기는 가능
    r = s.post(f"/super/companies/{cid}/status", data={"status": "readonly", "note": "10월분 미납"})
    assert "읽기 전용" in r.text
    assert "읽기 전용" in cust.get("/").text                     # 안내 표시
    upload_file(cust, pid, expect=403)
    assert cust.post(f"/records/{rid}/sign", data={"kind": "write", "password": PW}).status_code == 403
    assert cust.post("/projects", data={"name": "새과제"}).status_code == 403
    assert cust.get(f"/records/{rid}").status_code == 200
    assert cust.get(f"/records/{rid}/original").status_code == 200
    assert cust.get(f"/projects/{pid}/export.zip").status_code == 200

    # 입금 확인 → 세금계산서 기록 → 정상 복구
    with SessionLocal() as db:
        inv_id = db.query(Invoice).filter_by(company_id=cid, period="2026-10").one().id
    r = s.post(f"/super/invoices/{inv_id}/paid", data={"paid_amount": "33000", "payer_name": "미납고객(주)"})
    assert "입금을 확인했어요" in r.text
    r = s.post(f"/super/invoices/{inv_id}/tax", data={"tax_invoice_no": "20261211-1234"})
    assert "20261211-1234" in r.text
    assert "취소할 수 없어요" in s.post(f"/super/invoices/{inv_id}/void").text
    s.post(f"/super/companies/{cid}/status", data={"status": "active"})
    assert upload_file(cust, pid, name="복구후.txt") > 0

    # 해지 예정: 날짜 안내
    s.post(f"/super/companies/{cid}/status", data={"status": "terminating", "terminate_on": "2027-01-31"})
    assert "2027-01-31" in cust.get("/").text
    s.post(f"/super/companies/{cid}/status", data={"status": "active"})

    # 월 일괄 청구: 같은 달은 두 번 안 만들어요
    r = s.post("/super/invoices/generate", data={"period": "2026-12"})
    assert "청구서" in r.text
    with SessionLocal() as db:
        n1 = db.query(Invoice).filter_by(company_id=cid, period="2026-12").count()
    s.post("/super/invoices/generate", data={"period": "2026-12"})
    with SessionLocal() as db:
        assert db.query(Invoice).filter_by(company_id=cid, period="2026-12").count() == n1 == 1

    # 기록(감사 로그)에 남아요
    page = s.get(f"/super/companies/{cid}").text
    assert "상태 변경" in page and "입금 확인" in page


def test_super_cannot_lock_own_company(client):
    s = super_browser(client)
    from app.db import SessionLocal
    from app.models import Person
    with SessionLocal() as db:
        cid = db.query(Person).filter_by(email="ops@test.kr").one().company_id
    assert "바꿀 수 없어요" in s.post(f"/super/companies/{cid}/status", data={"status": "readonly"}).text


def test_login_failures_are_logged(client):
    anon = new_browser()
    login(anon, "nobody@nowhere.kr", "wrong-pass-1")
    s = super_browser(client)
    page = s.get("/super/security").text
    assert "nobody@nowhere.kr" in page


def test_credits_paid_upload(client, monkeypatch):
    from app import config
    from app.services.timestamp import TimestampResult, parse_response
    from tests.conftest import make_fake_tsa_response

    s = super_browser(client)
    page = s.post("/super/companies", data={"name": "크레딧고객", "admin_name": "크관리",
                                            "admin_email": "boss@credit.kr"}).text
    cust = new_browser()
    cust.post(re.search(r"/invite/[A-Za-z0-9_\-]+", page).group(0), data={"password": PW, "password2": PW})
    pid = make_project(cust, "크레딧과제", 크관리="leader")
    from app.db import SessionLocal
    from app.models import Company, Invoice, Record
    with SessionLocal() as db:
        cid = db.query(Company).filter_by(name="크레딧고객").one().id

    # 유료 서버가 설정 안 되어 있으면 유료 선택이 꺼지고, 보내도 거절돼요
    assert "준비 중" in cust.get("/upload").text
    r = cust.post("/upload", data={"project_id": pid, "plan": "paid"}, files={"file": ("a.txt", b"x")})
    assert r.status_code == 400

    # 유료 서버 설정 (가짜)
    paid_ok = {"value": True}

    def fake_paid(digest):
        if not paid_ok["value"]:
            return [TimestampResult("https://paid-tsa.example", False, error="거절", paid=True)]
        token, t = parse_response(make_fake_tsa_response(digest), digest)
        return [TimestampResult("https://paid-tsa.example", True, token, t, paid=True)]

    monkeypatch.setattr(config, "PAID_TSA_URLS", ["https://paid-tsa.example"])
    monkeypatch.setattr(main, "paid_timestamps", fake_paid)

    # 크레딧이 없으면 거절
    r = cust.post("/upload", data={"project_id": pid, "plan": "paid"}, files={"file": ("a.txt", b"x")})
    assert r.status_code == 400 and "크레딧이 없어요" in r.text

    # 충전 청구서 → 입금 확인 → 지급
    r = s.post(f"/super/companies/{cid}/credits", data={"credits": "10", "mode": "invoice", "unit_price": "500"})
    assert "5,500원" in r.text   # 10건 × 500원 + 부가세
    with SessionLocal() as db:
        inv = db.query(Invoice).filter_by(company_id=cid, credits=10).one()
    r = s.post(f"/super/invoices/{inv.id}/paid", data={"paid_amount": "5500"})
    assert "크레딧 10건을 지급했어요" in r.text
    s.post(f"/super/invoices/{inv.id}/paid", data={"paid_amount": "5500"})   # 두 번 눌러도 한 번만 지급
    with SessionLocal() as db:
        assert db.get(Company, cid).credit_balance == 10

    # 유료로 올리면 1건 차감 + 유료 증명 표시
    rid = upload_file_plan(cust, pid, "유료기록.txt", "paid")
    page = cust.get(f"/records/{rid}").text
    assert "유료" in page and "paid-tsa.example" in page
    with SessionLocal() as db:
        assert db.get(Company, cid).credit_balance == 9
        assert db.get(Record, rid).plan == "paid"

    # 유료 서버가 실패하면 차감 없이 무료로 처리
    paid_ok["value"] = False
    rid2 = upload_file_plan(cust, pid, "실패기록.txt", "paid")
    with SessionLocal() as db:
        assert db.get(Company, cid).credit_balance == 9
        assert db.get(Record, rid2).plan == "free"

    # 회사 관리자 화면에 잔액과 내역
    page = cust.get("/settings/people").text
    assert "남은 크레딧" in page and "유료 시간 증명: 유료기록.txt" in page

    # 조정: 0보다 적게는 못 해요, 사유 필수
    assert "사유" in s.post(f"/super/companies/{cid}/credits", data={"credits": "-1", "mode": "adjust"}).text
    assert "0보다 적어질" in s.post(f"/super/companies/{cid}/credits",
                                   data={"credits": "-100", "mode": "adjust", "reason": "x"}).text
    assert "바로 지급" in s.post(f"/super/companies/{cid}/credits", data={"credits": "5", "mode": "now"}).text
    with SessionLocal() as db:
        assert db.get(Company, cid).credit_balance == 14


def upload_file_plan(c, pid, name, plan):
    r = c.post("/upload", data={"project_id": pid, "plan": plan}, files={"file": (name, "내용".encode())},
               follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].split("/")[2].split("?")[0])


def test_html_is_escaped(client):
    """메모·파일명에 넣은 글자가 화면에서 코드로 실행되지 않아요 (XSS 방지)."""
    pid = make_project(client, "<b>굵게</b>과제", 관리자="leader")
    r = client.post("/upload", data={"project_id": pid, "memo": "<script>alert(1)</script>"},
                    files={"file": ("<img src=x onerror=alert(1)>.txt", b"x")}, follow_redirects=False)
    rid = int(r.headers["location"].split("/")[2].split("?")[0])
    page = client.get(f"/records/{rid}").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert "<img src=x" not in page
    assert "<b>굵게</b>" not in client.get("/projects").text


def test_pdf_original_download(client):
    """원본이 PDF인 기록의 'PDF 보기'도 잘 열려요."""
    from pypdf import PdfWriter
    buf = io.BytesIO()
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.write(buf)
    pid = make_project(client, "PDF과제", 관리자="leader")
    r = client.post("/upload", data={"project_id": pid}, files={"file": ("문서.pdf", buf.getvalue())},
                    follow_redirects=False)
    rid = int(r.headers["location"].split("/")[2].split("?")[0])
    r = client.get(f"/records/{rid}/pdf")
    assert r.status_code == 200 and r.content == buf.getvalue()
