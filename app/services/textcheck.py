"""누락 검사.

원본 문서의 전체 글자와 PDF에 실제로 찍힌 글자를 단어 단위로 비교해서,
원본에는 있는데 PDF에는 없는 단어가 얼마나 되는지 계산합니다.

(실제 시험에서 오픈소스 변환이 글상자의 넘친 부분을 잘라 약 11%의 글자가 사라진 일이 있었어요.)
"""
import re
from collections import Counter

# 한글 덩어리, 영문 덩어리, 숫자 덩어리를 따로 나눠서 셉니다.
# (PDF에서는 "3차"가 "3 차"처럼 글꼴 경계에서 띄어지는 일이 있어서, 글자 종류별로 나누면 이런 차이가 없어져요.)
# 한 글자짜리는 비교에서 뺍니다.
_WORD = re.compile(r"[가-힣]{2,}|[A-Za-z]{2,}|[0-9]{2,}")


def words(text: str) -> Counter:
    return Counter(_WORD.findall(text))


def missing_ratio(original_text: str, pdf_text: str) -> tuple[float, int, int]:
    """(누락 비율, 원본 단어 수, 누락 단어 수)를 돌려줍니다."""
    o = words(original_text)
    p = words(pdf_text)
    total = sum(o.values())
    if total == 0:
        return 0.0, 0, 0
    missing = sum(max(0, n - p.get(w, 0)) for w, n in o.items())
    return missing / total, total, missing
