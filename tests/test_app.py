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
    with TestClient(main.app) as c:
        yield c


def test_full_flow(client):
    assert client.get("/").status_code == 200
    r = client.post("/projects", data={"name": "스마트 처방 시스템", "start_date": "2026-01-01",
                                        "end_date": "2026-12-31", "leader_name": "김연구"}, follow_redirects=False)
    assert r.status_code == 303
    page = client.get("/projects").text
    assert "스마트 처방 시스템" in page

    content = "주간 회의록\n배합 비율 검토\n".encode("utf-8")
    r = client.post("/upload", data={"project_id": "1", "writer_name": "이연구", "memo": "1차", "plan": "free"},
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
