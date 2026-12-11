"""시간 증명서(RFC 3161 토큰) 검증.

확인하는 것:
  1. 지문 일치  : 증명서 안의 지문이 우리 묶음(또는 서명 파일)의 지문과 같은지
  2. 기관 서명  : 증명서가 그 타임스탬프 기관의 인증서로 서명되어 있고, 한 글자도 바뀌지 않았는지
  3. 용도·기간  : 기관 인증서가 "시간 증명용"이고, 증명 시각에 유효했는지
  4. 신뢰 기관  : 기관 인증서가 널리 쓰이는 공인 루트 인증서(Mozilla 목록)까지 이어지는지
                  (FreeTSA처럼 자체 루트를 쓰는 곳은 서명은 정상이어도 여기서 '확인 못 함'이 나와요)
"""
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache

from asn1crypto import cms, tsp
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

HASHES = {
    "sha1": hashes.SHA1, "sha224": hashes.SHA224, "sha256": hashes.SHA256,
    "sha384": hashes.SHA384, "sha512": hashes.SHA512,
}


@dataclass
class TokenCheck:
    imprint_ok: bool = False
    signature_ok: bool = False
    usage_ok: bool = False
    trusted: bool = False
    gen_time: datetime | None = None
    tsa_name: str = ""
    issuer_name: str = ""
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """증명서 자체가 정상인지 (지문·서명·용도). 신뢰 기관 여부는 따로 보여 줘요."""
        return self.imprint_ok and self.signature_ok and self.usage_ok

    @property
    def summary(self) -> str:
        if not self.ok:
            return "검증 실패: " + " / ".join(self.problems or ["알 수 없는 문제"])
        if self.trusted:
            return f"정상 · 공인 기관 확인 ({self.tsa_name})"
        return f"정상 · 기관 서명 확인, 공인 루트는 확인 못 함 ({self.tsa_name})"


@lru_cache(maxsize=1)
def trusted_roots() -> tuple[x509.Certificate, ...]:
    """공인 루트 인증서 목록 (Mozilla 목록, certifi 패키지)."""
    try:
        import warnings

        import certifi

        with open(certifi.where(), "rb") as f, warnings.catch_warnings():
            warnings.simplefilter("ignore")   # 목록 속 오래된 인증서 형식 경고는 무시
            return tuple(x509.load_pem_x509_certificates(f.read()))
    except Exception:
        return ()


def _name(n: x509.Name) -> str:
    for oid in (NameOID.COMMON_NAME, NameOID.ORGANIZATION_NAME):
        attrs = n.get_attributes_for_oid(oid)
        if attrs:
            return str(attrs[0].value)
    return n.rfc4514_string()


def _verify_sig(public_key, signature: bytes, data: bytes, sig_algo: str, hash_cls) -> None:
    if isinstance(public_key, rsa.RSAPublicKey):
        if sig_algo == "rsassa_pss":
            pad = padding.PSS(mgf=padding.MGF1(hash_cls()), salt_length=padding.PSS.AUTO)
        else:
            pad = padding.PKCS1v15()
        public_key.verify(signature, data, pad, hash_cls())
    elif isinstance(public_key, ec.EllipticCurvePublicKey):
        public_key.verify(signature, data, ec.ECDSA(hash_cls()))
    else:
        raise InvalidSignature("지원하지 않는 키 종류")


def _chain_trusted(leaf: x509.Certificate, pool: list[x509.Certificate], roots) -> bool:
    current = leaf
    for _ in range(8):
        for root in roots:
            if root.subject == current.issuer:
                try:
                    current.verify_directly_issued_by(root)
                    return True
                except Exception:
                    continue
        parent = next((c for c in pool if c.subject == current.issuer and c is not current), None)
        if parent is None:
            return False
        try:
            current.verify_directly_issued_by(parent)
        except Exception:
            return False
        if parent.subject == parent.issuer:   # 자체 루트 (공인 목록에 없음)
            return False
        current = parent
    return False


def verify_token(token_der: bytes, expected_digest_hex: str, roots=None) -> TokenCheck:
    res = TokenCheck()
    roots = trusted_roots() if roots is None else roots
    try:
        ci = cms.ContentInfo.load(token_der)
        sd = ci["content"]
        content = sd["encap_content_info"]["content"]
        tst_bytes = content.contents if hasattr(content, "contents") else bytes(content)
        tst = tsp.TSTInfo.load(tst_bytes)
        res.gen_time = tst["gen_time"].native

        # 1. 지문
        imprint = tst["message_imprint"]["hashed_message"].native
        res.imprint_ok = imprint.hex() == expected_digest_hex.lower()
        if not res.imprint_ok:
            res.problems.append("지문이 달라요 (다른 파일의 증명서이거나 파일이 바뀌었어요)")

        # 2. 기관 서명
        if len(sd["signer_infos"]) == 0:
            res.problems.append("기관 서명이 없어요")
            return res
        si = sd["signer_infos"][0]
        certs = [c.chosen for c in sd["certificates"] if c.name == "certificate"] if sd["certificates"] else []
        sid = si["sid"]
        signer_asn1 = None
        for c in certs:
            if sid.name == "issuer_and_serial_number":
                if c.issuer == sid.chosen["issuer"] and c.serial_number == sid.chosen["serial_number"].native:
                    signer_asn1 = c
                    break
            elif c.key_identifier == sid.chosen.native:
                signer_asn1 = c
                break
        if signer_asn1 is None:
            res.problems.append("증명서 안에 기관 인증서가 없어요")
            return res
        signer = x509.load_der_x509_certificate(signer_asn1.dump())
        pool = [x509.load_der_x509_certificate(c.dump()) for c in certs]
        res.tsa_name, res.issuer_name = _name(signer.subject), _name(signer.issuer)

        hash_name = si["digest_algorithm"]["algorithm"].native
        hash_cls = HASHES.get(hash_name)
        if hash_cls is None:
            res.problems.append(f"지원하지 않는 해시 방식: {hash_name}")
            return res
        signed_attrs = si["signed_attrs"]
        if signed_attrs and len(signed_attrs):
            md = next((a["values"][0].native for a in signed_attrs if a["type"].native == "message_digest"), None)
            if md != hashlib.new(hash_name, tst_bytes).digest():
                res.problems.append("증명서 내용이 바뀌었어요 (내용 지문 불일치)")
                return res
            data = b"\x31" + signed_attrs.dump()[1:]   # 서명 대상은 SET 모양으로 바꿔서 확인
        else:
            data = tst_bytes
        try:
            _verify_sig(signer.public_key(), si["signature"].native, data,
                        si["signature_algorithm"].signature_algo, hash_cls)
            res.signature_ok = True
        except (InvalidSignature, ValueError, TypeError):
            res.problems.append("기관 서명이 맞지 않아요 (위조되었거나 바뀌었어요)")
            return res

        # 3. 용도와 기간
        try:
            eku = signer.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
            res.usage_ok = ExtendedKeyUsageOID.TIME_STAMPING in eku
        except x509.ExtensionNotFound:
            res.usage_ok = False
        if not res.usage_ok:
            res.problems.append("기관 인증서가 시간 증명용이 아니에요")
        gt = res.gen_time if res.gen_time.tzinfo else res.gen_time.replace(tzinfo=timezone.utc)
        if not (signer.not_valid_before_utc <= gt <= signer.not_valid_after_utc):
            res.usage_ok = False
            res.problems.append("증명 시각에 기관 인증서가 유효하지 않았어요")

        # 4. 신뢰 기관
        res.trusted = _chain_trusted(signer, pool, roots)
    except Exception as e:  # 깨진 파일 등
        res.problems.append(f"증명서를 읽을 수 없어요: {str(e)[:120]}")
    return res
