"""테스트 준비: 임시 폴더에 데이터베이스와 파일 저장소를 만들고, 진짜 타임스탬프 서버 대신 가짜를 씁니다."""
import os
import tempfile
from datetime import datetime, timezone

_TMP = tempfile.mkdtemp(prefix="lean_eln_test_")
# TEST_DATABASE_URL 을 주면 PostgreSQL로도 시험할 수 있어요.
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", f"sqlite:///{_TMP}/test.db")
os.environ["DATA_DIR"] = f"{_TMP}/files"
os.environ["TSA_URLS"] = "https://tsa-one.example,https://tsa-two.example"

import pytest  # noqa: E402
from asn1crypto import algos, cms, core, tsp  # noqa: E402


def _make_test_pki():
    """시험용 가짜 인증 기관: 루트 → 타임스탬프 기관 인증서 (시간 증명용)."""
    from datetime import timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    def name(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    start = datetime(2020, 1, 1, tzinfo=timezone.utc)
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root = (x509.CertificateBuilder().subject_name(name("Test Root CA")).issuer_name(name("Test Root CA"))
            .public_key(root_key.public_key()).serial_number(1).not_valid_before(start)
            .not_valid_after(start + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(root_key, hashes.SHA256()))
    tsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    tsa = (x509.CertificateBuilder().subject_name(name("Test TSA")).issuer_name(root.subject)
           .public_key(tsa_key.public_key()).serial_number(2).not_valid_before(start)
           .not_valid_after(start + timedelta(days=3650))
           .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
           .sign(root_key, hashes.SHA256()))
    return root, tsa, tsa_key


TEST_ROOT, TEST_TSA_CERT, TEST_TSA_KEY = _make_test_pki()


def make_fake_tsa_response(digest_hex: str, gen_time: datetime | None = None, status: str = "granted",
                           signed: bool = True) -> bytes:
    """진짜 TSA 응답과 같은 모양의 가짜 응답. signed=True 면 시험용 기관이 진짜로 서명해요."""
    import hashlib

    from asn1crypto import x509 as ax509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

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
    tst_der = tst.dump()
    signer_infos, certificates, digest_algos = [], [], []
    if signed:
        cert = ax509.Certificate.load(TEST_TSA_CERT.public_bytes(serialization.Encoding.DER))
        root = ax509.Certificate.load(TEST_ROOT.public_bytes(serialization.Encoding.DER))
        attrs = cms.CMSAttributes([
            {"type": "content_type", "values": ["tst_info"]},
            {"type": "message_digest", "values": [hashlib.sha256(tst_der).digest()]},
        ])
        signature = TEST_TSA_KEY.sign(attrs.dump(), padding.PKCS1v15(), hashes.SHA256())
        signer_infos = [{
            "version": "v1",
            "sid": cms.SignerIdentifier({"issuer_and_serial_number": {
                "issuer": cert.issuer, "serial_number": cert.serial_number}}),
            "digest_algorithm": {"algorithm": "sha256"},
            "signed_attrs": attrs,
            "signature_algorithm": {"algorithm": "sha256_rsa"},
            "signature": signature,
        }]
        certificates = [cert, root]
        digest_algos = [{"algorithm": "sha256"}]
    sd = {
        "version": "v3",
        "digest_algorithms": digest_algos,
        "encap_content_info": {"content_type": "tst_info", "content": core.ParsableOctetString(tst_der)},
        "signer_infos": signer_infos,
    }
    if certificates:
        sd["certificates"] = certificates
    token = cms.ContentInfo({"content_type": "signed_data", "content": cms.SignedData(sd)})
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
