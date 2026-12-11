"""시간 증명서 서명 검증 시험."""
from app.services.timestamp import parse_response
from app.services.tsverify import verify_token
from tests.conftest import TEST_ROOT, make_fake_tsa_response

DIGEST = "ab" * 32


def token(**kw):
    return parse_response(make_fake_tsa_response(DIGEST, **kw), DIGEST)[0]


def test_valid_token_trusted_when_root_known():
    check = verify_token(token(), DIGEST, roots=[TEST_ROOT])
    assert check.ok and check.trusted and check.tsa_name == "Test TSA"
    assert "공인 기관 확인" in check.summary


def test_valid_token_but_unknown_root():
    check = verify_token(token(), DIGEST, roots=[])
    assert check.ok and not check.trusted
    assert "공인 루트는 확인 못 함" in check.summary


def test_wrong_digest():
    check = verify_token(token(), "cd" * 32, roots=[TEST_ROOT])
    assert not check.imprint_ok and not check.ok


def test_tampered_signature_fails():
    from asn1crypto import cms
    ci = cms.ContentInfo.load(token())
    si = ci["content"]["signer_infos"][0]
    sig = bytearray(si["signature"].native)
    sig[10] ^= 0x01
    si["signature"] = bytes(sig)
    check = verify_token(ci.dump(force=True), DIGEST, roots=[TEST_ROOT])
    assert not check.signature_ok and "기관 서명이 맞지 않아요" in check.summary


def test_tampered_time_fails():
    """증명 시각을 바꿔치기하면 내용 지문이 안 맞아서 실패해요."""
    from datetime import datetime, timezone

    from asn1crypto import cms, core, tsp
    ci = cms.ContentInfo.load(token())
    eci = ci["content"]["encap_content_info"]
    tst = tsp.TSTInfo.load(eci["content"].contents)
    tst["gen_time"] = datetime(2020, 1, 2, tzinfo=timezone.utc)
    eci["content"] = core.ParsableOctetString(tst.dump(force=True))
    check = verify_token(ci.dump(force=True), DIGEST, roots=[TEST_ROOT])
    assert not check.ok and "내용이 바뀌었어요" in check.summary


def test_unsigned_token():
    check = verify_token(token(signed=False), DIGEST, roots=[TEST_ROOT])
    assert not check.ok and "기관 서명이 없어요" in check.problems
