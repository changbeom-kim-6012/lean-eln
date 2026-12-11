from app.services.textcheck import missing_ratio


def test_same_text_has_no_missing():
    ratio, total, missing = missing_ratio("연구 결과 보고서 2026", "연구 결과 보고서 2026")
    assert ratio == 0 and total == 4 and missing == 0


def test_missing_words_are_counted():
    original = "가나 다라 마바 사아 자차 카타 파하 ABC DEF GHI"
    pdf = "가나 다라 마바 사아 자차"
    ratio, total, missing = missing_ratio(original, pdf)
    assert total == 10 and missing == 5 and abs(ratio - 0.5) < 1e-9


def test_empty_original():
    assert missing_ratio("", "아무거나") == (0.0, 0, 0)


def test_spacing_between_digit_and_hangul_is_ignored():
    # PDF에서 "3차"가 "3 차"로 찍혀도 누락으로 보지 않아요.
    ratio, _, _ = missing_ratio("3차 배합 실험 2026년", "3 차 배합 실험 2026 년")
    assert ratio == 0
