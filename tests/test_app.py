"""웹 화면 전체 흐름 시험: 프로젝트 등록 → 기록 올리기 → 상세 → 검증 → 증명 파일."""
import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from app import main
from app.services import bundle


@pytest.fixture
def client(monkeypatch, fake_timestamps):
    original = bundle.create_bundle
    monkeypatch.setattr(main.bundle_service, "create_bundle",
                        lambda **kw: original(**{**kw, "get_timestamps": fake_timestamps}))
    monkeypatch.setattr(main, "sign_timestamps", fake_timestamps)
    with TestClient(main.app) as c:
        yield c


def member_id(client, name, project_id=None):
    from app.db import SessionLocal
    from app.models import ProjectMember
    with SessionLocal() as db:
        q = db.query(ProjectMember).filter_by(name=name)
        if project_id:
            q = q.filter_by(project_id=project_id)
        return q.order_by(ProjectMember.id.desc()).first().id


def person_id(name):
    from app.db import SessionLocal
    from app.models import Person
    with SessionLocal() as db:
        return db.query(Person).filter_by(name=name).order_by(Person.id.desc()).first().id


def add_people(client, *rows):
    """rows: '이름, 이메일, 부서' 문자열들"""
    client.post("/settings/people", data={"bulk": "\n".join(rows)})


def make_project(client, name="과제A", **roles):
    """roles: {이름: 역할}"""
    data = {"name": name}
    for person_name, role in roles.items():
        data[f"role_{person_id(person_name)}"] = role
    r = client.post("/projects", data=data, follow_redirects=False)
    return int(r.headers["location"].split("/")[2].split("?")[0])


def test_full_flow(client):
    assert client.get("/").status_code == 200
    add_people(client, "김연구, kim@flow.kr, 연구소", "이연구, lee@flow.kr", "최대표")
    r = client.post("/projects", data={"name": "스마트 처방 시스템", "start_date": "2026-01-01",
                                        "end_date": "2026-12-31",
                                        f"role_{person_id('김연구')}": "leader",
                                        f"role_{person_id('이연구')}": "member",
                                        f"role_{person_id('최대표')}": "viewer"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/projects/1")
    page = client.get("/projects").text
    assert "스마트 처방 시스템" in page

    content = "주간 회의록\n배합 비율 검토\n".encode("utf-8")
    r = client.post("/upload", data={"project_id": "1", "writer_member_id": str(member_id(client, "이연구")), "memo": "1차", "plan": "free"},
                    files={"file": ("회의록.txt", content, "text/plain")}, follow_redirects=False)
    assert r.status_code == 303
    detail_url = r.headers["location"]
    page = client.get(detail_url).text
    assert "회의록.txt" in page and "확인" in page

    record_id = detail_url.split("/")[2].split("?")[0]
    assert client.get(f"/records/{record_id}/original").content == content

    # 같은 파일로 검증하면 일치
    page = client.post("/verify", files={"file": ("x.txt", content)}).text
    assert "일치해요" in page
    # 한 글자라도 다르면 불일치
    page = client.post("/verify", files={"file": ("x.txt", content + b"!")}).text
    assert "일치하는 기록이 없어요" in page

    # 증명 파일 zip
    z = zipfile.ZipFile(io.BytesIO(client.get(f"/records/{record_id}/proof").content))
    assert {"manifest.json", "README.txt", "tsa_1.tsr", "tsa_2.tsr"} <= set(z.namelist())

    # 보관함 검색
    assert "회의록.txt" in client.get("/archive", params={"q": "회의"}).text
    assert "회의록.txt" not in client.get("/archive", params={"q": "없는말"}).text


def test_upload_to_unknown_project_is_rejected(client):
    r = client.post("/upload", data={"project_id": "999"}, files={"file": ("a.txt", b"x")})
    assert r.status_code == 404


def test_people_directory(client):
    add_people(client, "가나다, gnd@t.kr, 연구소", "라마바, rmb@t.kr", "가나다2, GND@t.kr")
    page = client.get("/settings/people").text
    assert "가나다" in page and "라마바" in page
    assert "건너뜀" in client.post("/settings/people", data={"bulk": "중복, gnd@t.kr"}).text
    assert "이메일 형식" in client.post("/settings/people", data={"name": "x", "email": "잘못"}).text

    # 명부에서 이름을 고치면 프로젝트 참여자 이름도 바뀌어요
    pid = make_project(client, "명부과제", 가나다="leader", 라마바="member")
    client.post(f"/settings/people/{person_id('라마바')}/edit",
                data={"name": "라마바(개명)", "email": "rmb@t.kr", "department": "품질"})
    page = client.get(f"/projects/{pid}").text
    assert "라마바(개명)" in page and "품질" in page

    # 유일한 연구책임자는 사용 중지할 수 없어요
    r = client.post(f"/settings/people/{person_id('가나다')}/deactivate")
    assert "유일한 연구책임자" in r.text
    # 사용 중지하면 프로젝트에서도 참여 종료
    r = client.post(f"/settings/people/{person_id('라마바(개명)')}/deactivate")
    assert "사용 중지했어요" in r.text
    upload = client.get(f"/upload?project_id={pid}").text
    assert "라마바(개명)" not in upload
    # 사용 중지한 사람은 새 프로젝트 후보에도 안 나와요
    assert f"role_{person_id('라마바(개명)')}" not in client.get("/projects").text


def test_project_members_and_roles(client):
    add_people(client, "김책임, kim@test.kr", "이연구", "최대표", "정연구, jung@test.kr", "남책임")
    # 연구책임자 없이는 등록 안 돼요
    r = client.post("/projects", data={"name": "책임자없음", f"role_{person_id('이연구')}": "member"})
    assert "연구책임자를 1명 이상" in r.text

    pid = make_project(client, 김책임="leader", 이연구="member", 최대표="viewer")
    page = client.get(f"/projects/{pid}").text
    for text in ["김책임", "kim@test.kr", "이연구", "최대표", "연구책임자", "참여연구원", "열람자"]:
        assert text in page

    leader, viewer = member_id(client, "김책임", pid), member_id(client, "최대표", pid)
    # 하나뿐인 연구책임자는 역할을 바꾸거나 참여 종료할 수 없어요
    assert "최소 1명" in client.post(f"/projects/{pid}/members/{leader}/role", data={"role": "member"}).text
    assert "최소 1명" in client.post(f"/projects/{pid}/members/{leader}/leave").text

    # 명부에서 골라 추가, 이미 참여 중이면 막아요
    client.post(f"/projects/{pid}/members", data={"person_id": person_id("정연구"), "role": "leader"})
    r = client.post(f"/projects/{pid}/members", data={"person_id": person_id("정연구"), "role": "member"})
    assert "이미 참여 중" in r.text

    # 책임자가 2명이 되면 원래 책임자를 연구원으로 바꿀 수 있어요
    r = client.post(f"/projects/{pid}/members/{leader}/role", data={"role": "member"})
    assert "참여연구원(으)로 바꿨어요" in r.text

    # 열람자는 기록을 올릴 수 없어요
    r = client.post("/upload", data={"project_id": pid, "writer_member_id": viewer},
                    files={"file": ("a.txt", b"x")})
    assert r.status_code == 400
    # 다른 프로젝트 참여자로도 올릴 수 없어요
    other = make_project(client, "과제B", 남책임="leader")
    r = client.post("/upload", data={"project_id": other, "writer_member_id": member_id(client, "이연구", pid)},
                    files={"file": ("a.txt", b"x")})
    assert r.status_code == 400

    # 참여 종료 → 기록자 목록에서 빠지고, 다시 참여하면 돌아와요
    lee = member_id(client, "이연구", pid)
    client.post(f"/projects/{pid}/members/{lee}/leave")
    assert f'value="{lee}"' not in client.get(f"/upload?project_id={pid}").text
    r = client.post("/upload", data={"project_id": pid, "writer_member_id": lee}, files={"file": ("a.txt", b"x")})
    assert r.status_code == 400
    client.post(f"/projects/{pid}/members/{lee}/rejoin")
    assert f'value="{lee}"' in client.get(f"/upload?project_id={pid}").text

    # 기본 정보 수정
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
        # 구성원 명부에도 옮겨져요
        assert p.members[0].person is not None and p.members[0].person.name == "옛책임"


def upload_file(client, pid, writer_mid, name="노트.txt", sign_now=True):
    data = {"project_id": pid, "writer_member_id": writer_mid, "memo": "메모"}
    if sign_now:
        data["sign_now"] = "1"
    r = client.post("/upload", data=data, files={"file": (name, "실험 기록 내용".encode())},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].split("/")[2].split("?")[0])


def test_signatures_inbox_and_proof(client):
    add_people(client, "서책임, seo@sig.kr", "서연구, seo2@sig.kr", "서열람")
    pid = make_project(client, "서명과제", 서책임="leader", 서연구="member", 서열람="viewer")
    writer = member_id(client, "서연구", pid)
    leader = member_id(client, "서책임", pid)

    # 1) 올릴 때 서명 안 함 → 기록자 서명 대기
    rid = upload_file(client, pid, writer, sign_now=False)
    page = client.get(f"/records/{rid}").text
    assert "기록자 서명 대기" in page
    # 서명함: 기록자에게 보임
    page = client.get(f"/inbox?person_id={person_id('서연구')}").text
    assert "노트.txt" in page
    # 점검은 기록자 서명 전에 못 함
    r = client.post(f"/records/{rid}/sign", data={"kind": "review", "member_id": leader, "confirm_name": "서책임"})
    assert "할 수 없어요" in r.text
    # 다른 사람은 기록자 서명 못 함
    r = client.post(f"/records/{rid}/sign", data={"kind": "write", "member_id": leader, "confirm_name": "서책임"})
    assert "할 수 없어요" in r.text
    # 이름 확인이 틀리면 안 됨
    r = client.post(f"/records/{rid}/sign", data={"kind": "write", "member_id": writer, "confirm_name": "다른이름"})
    assert "정확히 입력" in r.text
    r = client.post(f"/records/{rid}/sign", data={"kind": "write", "member_id": writer, "confirm_name": "서연구"})
    assert "기록자 서명을 남겼어요" in r.text and "점검 대기" in r.text
    # 같은 서명 두 번은 안 됨
    r = client.post(f"/records/{rid}/sign", data={"kind": "write", "member_id": writer, "confirm_name": "서연구"})
    assert "할 수 없어요" in r.text

    # 2) 연구책임자 서명함에 점검 요청
    page = client.get(f"/inbox?person_id={person_id('서책임')}").text
    assert "노트.txt" in page
    r = client.post(f"/records/{rid}/sign", data={"kind": "review", "member_id": leader,
                                                  "confirm_name": "서 책임", "comment": "확인함"})
    assert "점검 서명을 남겼어요" in r.text and "서명 완료" in r.text and "확인함" in r.text

    # 3) 증명 파일에 서명 파일과 서명 시간 증명이 들어감
    z = zipfile.ZipFile(io.BytesIO(client.get(f"/records/{rid}/proof").content))
    names = set(z.namelist())
    assert {"sig_1.json", "sig_2.json"} <= names or any(n.startswith("sig_") and n.endswith(".json") for n in names)
    assert any(n.startswith("sig_") and n.endswith(".tsr") for n in names)
    import json
    sig = json.loads(z.read(sorted(n for n in names if n.endswith(".json") and n.startswith("sig_"))[-1]))
    assert sig["kind"] == "review" and sig["signer"]["name"] == "서책임"

    # 4) 올리면서 서명 → 바로 점검 대기
    rid2 = upload_file(client, pid, writer, name="두번째.txt", sign_now=True)
    assert "점검 대기" in client.get(f"/records/{rid2}").text
    # 보관함 서명 상태 필터
    page = client.get("/archive", params={"status": "review_pending", "project_id": pid}).text
    assert "두번째.txt" in page and "노트.txt" not in page


def test_self_review_when_only_leader(client):
    add_people(client, "혼자책임")
    pid = make_project(client, "혼자과제", 혼자책임="leader")
    me = member_id(client, "혼자책임", pid)
    rid = upload_file(client, pid, me, sign_now=True)
    r = client.post(f"/records/{rid}/sign", data={"kind": "review", "member_id": me, "confirm_name": "혼자책임"})
    assert "본인 점검" in r.text and "서명 완료" in r.text


def test_excel_export(client):
    from openpyxl import load_workbook
    add_people(client, "엑셀책임")
    pid = make_project(client, "엑셀과제", 엑셀책임="leader")
    me = member_id(client, "엑셀책임", pid)
    upload_file(client, pid, me, name="=수식처럼.txt", sign_now=True)
    r = client.get("/archive/export.xlsx", params={"project_id": pid})
    assert r.status_code == 200 and "spreadsheetml" in r.headers["content-type"]
    wb = load_workbook(io.BytesIO(r.content))
    ws = wb["기록 목록"]
    header = [c.value for c in ws[1]]
    assert "파일명" in header and "서명 상태" in header and "묶음 지문(SHA-256)" in header
    row = [c.value for c in ws[2]]
    assert row[header.index("파일명")] == "=수식처럼.txt"   # 수식이 아니라 글자로
    assert row[header.index("서명 상태")] == "점검 대기"
    assert row[header.index("기록자 서명")] == "엑셀책임"
    assert ws.max_row == 2
