"""AI 생성 텍스트의 문자 깨짐과 비한국어 한자 출력을 정리한다."""

from __future__ import annotations

import re


_HAN_CHARACTER_PATTERN = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]+")


def sanitize_ai_text(value: str) -> str:
    """생성 답변에서 대체 문자와 불필요한 한자를 제거하고 프로젝트 용어를 통일한다."""
    text = str(value or "")

    # 모델이 자주 섞는 중국어 표현은 문맥에 맞는 한국어로 먼저 바꾼다.
    text = text.replace("异常", " 이상").replace("異常", " 이상")

    # UTF-8 변환 과정에서 삽입된 대체 문자를 제거하고 프로젝트 용어를 통일한다.
    text = text.replace("\uFFFD", "")
    text = re.sub(r"정(?:류|료)소", "대여소", text)

    # 남은 한자만 제거한다. 숫자, 영문 약어, 한글, Markdown 기호는 유지한다.
    text = _HAN_CHARACTER_PATTERN.sub("", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([,，。.!?])", r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
