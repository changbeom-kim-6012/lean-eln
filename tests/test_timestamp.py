import httpx
import pytest

from app.services import timestamp
from tests.conftest import make_fake_tsa_response

DIGEST = "ab" * 32


def test_request_is_valid_der():
    from asn1crypto import tsp
    req = tsp.TimeStampReq.load(timestamp.build_request(DIGEST))
    assert req["message_imprint"]["hashed_message"].native.hex() == DIGEST
    assert req["cert_req"].native is True


def test_parse_good_response():
    token, gen_time = timestamp.parse_response(make_fake_tsa_response(DIGEST), DIGEST)
    assert gen_time.year == 2026
    assert timestamp.token_info(token)["digest"] == DIGEST


def test_wrong_digest_is_rejected():
    with pytest.raises(ValueError):
        timestamp.parse_response(make_fake_tsa_response("cd" * 32), DIGEST)


def test_rejected_status():
    with pytest.raises(ValueError):
        timestamp.parse_response(make_fake_tsa_response(DIGEST, status="rejection"), DIGEST)


def test_request_timestamp_over_http():
    def handler(request: httpx.Request):
        assert request.headers["content-type"] == "application/timestamp-query"
        return httpx.Response(200, content=make_fake_tsa_response(DIGEST))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = timestamp.request_timestamp("https://tsa.example", DIGEST, client=client)
    assert result.ok and result.gen_time is not None


def test_server_failure_does_not_crash():
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    result = timestamp.request_timestamp("https://tsa.example", DIGEST, client=client)
    assert not result.ok and result.error


def test_backup_server_used_when_one_fails(monkeypatch):
    from app import config
    from app.services import timestamp as ts

    monkeypatch.setattr(config, "TSA_URLS", ["https://a", "https://b"])
    monkeypatch.setattr(config, "TSA_BACKUP_URLS", ["https://c", "https://d"])
    monkeypatch.setattr(config, "TSA_TARGET", 2)
    calls = []

    def fake(url, digest):
        calls.append(url)
        return ts.TimestampResult(url, url != "https://a", error="" if url != "https://a" else "500")

    results = ts.request_all("00" * 32, request=fake)
    assert calls == ["https://a", "https://b", "https://c"]  # d 까지는 안 감
    assert sum(r.ok for r in results) == 2 and len(results) == 3

    calls.clear()
    ts.request_all("00" * 32, request=lambda u, d: (calls.append(u), ts.TimestampResult(u, True))[1])
    assert calls == ["https://a", "https://b"]  # 둘 다 성공하면 예비 서버는 안 씀
