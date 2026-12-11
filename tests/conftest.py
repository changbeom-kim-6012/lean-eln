"""테스트 준비: 임시 폴더에 데이터베이스와 파일 저장소를 만들고, 진짜 타임스탬프 서버 대신 가짜를 씁니다."""
import os
import tempfile
from datetime import datetime, timezone

_TMP = tempfile.mkdtemp(prefix="lean_eln_test_")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
os.environ["DATA_DIR"] = f"{_TMP}/files"
os.environ["TSA_URLS"] = "https://tsa-one.example,https://tsa-two.example"

import pytest  # noqa: E402
from asn1crypto import algos, cms, core, tsp  # noqa: E402


def make_fake_tsa_response(digest_hex: str, gen_time: datetime | None = None, status: str = "granted") -> bytes:
    """진짜 TSA 응답과 같은 모양의 가짜 응답 (서명은 없음)."""
    gen_time = gen_time or datetime(2026, 12, 11, 2, 0, 0, tzinfo=timezone.utc)
    tst = tsp.TSTInfo({
        "version": 1,
        "policy": "1.2.3.4",
        "message_imprint": {
            "hash_algorithm": algos.DigestAlgorithm({"algorithm": "sha256"}),
            "hashed_message": bytes.fromhex(digest_hex),
        },
        "serial_number": 42,
        "gen_time": gen_time,
    })
    signed = cms.SignedData({
        "version": "v3",
        "digest_algorithms": [],
        "encap_content_info": {"content_type": "tst_info", "content": core.ParsableOctetString(tst.dump())},
        "signer_infos": [],
    })
    token = cms.ContentInfo({"content_type": "signed_data", "content": signed})
    resp = tsp.TimeStampResp({"status": {"status": status}, "time_stamp_token": token if status == "granted" else None})
    return resp.dump()


@pytest.fixture
def fake_timestamps():
    from app.services.timestamp import TimestampResult, parse_response

    def _get(digest_hex):
        out = []
        for url in ("https://tsa-one.example", "https://tsa-two.example"):
            token, t = parse_response(make_fake_tsa_response(digest_hex), digest_hex)
            out.append(TimestampResult(url, True, token, t))
        return out

    return _get
