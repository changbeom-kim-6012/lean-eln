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
