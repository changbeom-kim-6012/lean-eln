"""RFC 3161 타임스탬프(시간 증명) 받기.

묶음 기록의 지문(해시)만 타임스탬프 서버에 보내고, 서버가 서명한 "시간 증명서(토큰)"를 받습니다.
파일 내용은 밖으로 나가지 않아요. 지문만 나갑니다.
"""
import os
from dataclasses import dataclass
from datetime import datetime

import httpx
from asn1crypto import algos, core, tsp

from .. import config


@dataclass
class TimestampResult:
    tsa_url: str
    ok: bool
    token: bytes = b""
    gen_time: datetime | None = None
    error: str = ""
    paid: bool = False  # 유료 서버에서 받은 것


def build_request(digest_hex: str) -> bytes:
    """타임스탬프 요청서를 만듭니다."""
    req = tsp.TimeStampReq(
        {
            "version": 1,
            "message_imprint": tsp.MessageImprint(
                {
                    "hash_algorithm": algos.DigestAlgorithm({"algorithm": "sha256"}),
                    "hashed_message": bytes.fromhex(digest_hex),
                }
            ),
            "nonce": core.Integer(int.from_bytes(os.urandom(8), "big")),
            # 서버 인증서도 함께 받아 두면 나중에 검증할 때 편해요.
            "cert_req": True,
        }
    )
    return req.dump()


def parse_response(data: bytes, digest_hex: str) -> tuple[bytes, datetime]:
    """서버 응답을 확인하고 (토큰, 증명 시각)을 돌려줍니다. 문제가 있으면 ValueError."""
    resp = tsp.TimeStampResp.load(data)
    status = resp["status"]["status"].native
    if status not in ("granted", "granted_with_mods"):
        raise ValueError(f"타임스탬프 서버가 거절했어요 (상태: {status}).")
    token = resp["time_stamp_token"]
    tst_info = token["content"]["encap_content_info"]["content"].parsed
    imprint = tst_info["message_imprint"]["hashed_message"].native
    if imprint.hex() != digest_hex.lower():
        raise ValueError("받은 증명서의 지문이 보낸 지문과 달라요.")
    return token.dump(), tst_info["gen_time"].native


def request_timestamp(tsa_url: str, digest_hex: str, client: httpx.Client | None = None,
                      auth: tuple[str, str] | None = None) -> TimestampResult:
    try:
        body = build_request(digest_hex)
        own = client is None
        client = client or httpx.Client(timeout=config.TSA_TIMEOUT, follow_redirects=True, auth=auth)
        try:
            r = client.post(
                tsa_url, content=body, headers={"Content-Type": "application/timestamp-query"}
            )
        finally:
            if own:
                client.close()
        r.raise_for_status()
        token, gen_time = parse_response(r.content, digest_hex)
        return TimestampResult(tsa_url, True, token, gen_time)
    except Exception as e:  # 한 서버가 실패해도 다른 서버는 계속 시도합니다.
        return TimestampResult(tsa_url, False, error=str(e)[:500])


def request_all(digest_hex: str, request=None) -> list[TimestampResult]:
    """기본 서버들에 요청하고, 성공이 목표(2곳)보다 적으면 예비 서버를 차례로 시도합니다.

    실패한 시도도 기록으로 남겨서 화면에 보여 줍니다.
    """
    request = request or request_timestamp
    results = [request(url, digest_hex) for url in config.TSA_URLS]
    for url in config.TSA_BACKUP_URLS:
        if sum(r.ok for r in results) >= config.TSA_TARGET:
            break
        if url in config.TSA_URLS:
            continue
        results.append(request(url, digest_hex))
    return results


def request_paid(digest_hex: str, request=None) -> list[TimestampResult]:
    """유료 타임스탬프 서버에 요청해요. 한 곳에서 성공하면 멈춰요. (실패도 기록으로 돌려줘요)"""
    auth = (config.PAID_TSA_USER, config.PAID_TSA_PASSWORD) if config.PAID_TSA_USER else None
    request = request or (lambda url, d: request_timestamp(url, d, auth=auth))
    results = []
    for url in config.PAID_TSA_URLS:
        r = request(url, digest_hex)
        r.paid = True
        results.append(r)
        if r.ok:
            break
    return results


def token_info(token_der: bytes) -> dict:
    """저장된 토큰에서 지문과 시각을 읽습니다 (검증 화면용)."""
    ci = tsp.ContentInfo.load(token_der)
    tst_info = ci["content"]["encap_content_info"]["content"].parsed
    return {
        "digest": tst_info["message_imprint"]["hashed_message"].native.hex(),
        "gen_time": tst_info["gen_time"].native,
        "serial": tst_info["serial_number"].native,
    }
