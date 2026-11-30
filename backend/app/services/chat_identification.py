"""Deterministic clarification turns; no vector search or LLM identifies a drug."""

import re

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.services.product_identity import get_identity_index, identify_drug_mentions


NOT_FOUND = (
    "확인된 제품을 찾지 못했습니다. 약 봉투나 포장의 제품명·함량·제형을 알려주세요. "
    "비슷한 약으로 추측하거나 복용 가능 여부를 판단하지 않습니다."
)


class MentionState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mention: str = Field(min_length=1, max_length=1000)
    total: int = Field(ge=1)
    candidate_codes: list[str] = Field(max_length=8)
    selected_code: str | None = None


class PendingIdentification(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(default=1, ge=1, le=1)
    question: str = Field(min_length=1)
    groups: list[MentionState] = Field(min_length=1, max_length=4)


def _candidate_label(product: dict) -> str:
    # 원문에 없는 제형/함량은 추정하지 않는다. 제품명 자체의 표기도 유지한다.
    extra = " · ".join(str(product[key]) for key in ("form", "strength") if product.get(key))
    return f"{product['drug_name']} ({extra or '제형·함량은 제품명/포장 확인'}) · 품목코드 {product['product_code']}"


def _prompt(state: PendingIdentification, index) -> str:
    group = next(group for group in state.groups if group.selected_code is None)
    if group.total > 8:
        return (
            f"‘{group.mention}’에 해당하는 제품이 {group.total}개입니다. "
            "후보가 8개를 넘어 일부 제품을 임의로 고르지 않습니다. "
            "이 약의 더 구체적인 제품명·함량·제형을 알려주세요. (선택 취소: 취소)"
        )
    lines = [f"‘{group.mention}’의 제품을 확인해주세요. 번호 또는 정확한 제품명으로 답해주세요."]
    for number, code in enumerate(group.candidate_codes, 1):
        lines.append(f"{number}. {_candidate_label(index.get_product(code))}")
    lines.append("제품을 선택하기 전에는 근거 검색이나 복용 판단을 하지 않습니다. (선택 취소: 취소)")
    return "\n".join(lines)


def _validated_state(raw: dict, index) -> PendingIdentification:
    try:
        state = PendingIdentification.model_validate(raw)
        original_groups = index.identify(state.question)
        if len(original_groups) != len(state.groups):
            raise ValueError("untrusted question")
        for group, original in zip(state.groups, original_groups):
            if group.mention != original["mention"] or not original["total"]:
                raise ValueError("untrusted mention")
            if (len(set(group.candidate_codes)) != len(group.candidate_codes)
                    or (group.total <= 8 and len(group.candidate_codes) != group.total)
                    or (group.selected_code is not None and group.selected_code not in group.candidate_codes)):
                raise ValueError("invalid candidates")
            for code in group.candidate_codes:
                original_codes = [product["product_code"] for product in original["candidates"]]
                if (index.get_product(code) is None or not index.matches(code, group.mention)
                        or (original["total"] <= 8 and code not in original_codes)):
                    raise ValueError("catalog changed or untrusted state")
        return state
    except (ValidationError, ValueError, TypeError):
        # 손상/구버전 상태를 의료 근거로 사용하거나 조용히 다른 약으로 치환하지 않는다.
        raise HTTPException(status_code=409, detail="약품 확인 상태가 변경되었습니다. ‘취소’ 후 다시 질문해주세요.") from None


def prepare_identification(question: str, pending: dict | None):
    """Return None for legacy flow, otherwise (reply, next_state, products, original).

    A reply is deterministic when clarification/identification fails. With resolved
    products, the caller retrieves evidence before committing any state transition.
    """
    if pending is not None and question.strip() in ("취소", "선택 취소"):
        return "약품 확인을 취소했습니다. 새 질문을 입력해주세요.", None, [], question
    if pending is None:
        groups = identify_drug_mentions(question)
        if not groups:
            return None
        if any(group["total"] == 0 for group in groups):
            return NOT_FOUND, None, [], question
        state = PendingIdentification(question=question, groups=[MentionState(
            mention=group["mention"], total=group["total"],
            candidate_codes=[product["product_code"] for product in group["candidates"]],
            selected_code=(group["candidates"][0]["product_code"] if group["total"] == 1 else None),
        ) for group in groups])
        index = get_identity_index()
    else:
        index = get_identity_index()
        state = _validated_state(pending, index)
        active = next((group for group in state.groups if group.selected_code is None), None)
        if active is None:
            raise HTTPException(status_code=409, detail="약품 확인 상태가 올바르지 않습니다. ‘취소’ 후 다시 질문해주세요.")
        # 숫자가 포함된 새 함량을 번호로 오인하지 않는다(‘500mg’ 등).
        number = re.fullmatch(r"(\d{1,2})\s*(?:번(?:으로)?(?:\s*(?:할게요|해주세요|선택|선택할게요))?)?[.!]?", question.strip())
        if number and active.total <= 8:
            offset = int(number[1]) - 1
            if 0 <= offset < len(active.candidate_codes):
                active.selected_code = active.candidate_codes[offset]
        elif not number:
            refined = index.identify(question)
            if not refined:
                # ‘500mg 정제’처럼 제품명을 반복하지 않은 구체화 응답도 처리한다.
                narrowed = index.search(f"{active.mention} {question}")
                refined = [narrowed] if narrowed["total"] else []
            if len(refined) == 1 and 0 < refined[0]["total"] <= 8:
                candidates = refined[0]["candidates"]
                # 새 이름도 이전 언급에 속하는 제품이어야 한다. 다른 약으로 바꾸지 않는다.
                candidates = [product for product in candidates
                              if index.matches(product["product_code"], active.mention)
                              and (active.total > 8 or product["product_code"] in active.candidate_codes)]
                if candidates:
                    active.total = len(candidates)
                    active.candidate_codes = [product["product_code"] for product in candidates]
                    if len(candidates) == 1:
                        active.selected_code = candidates[0]["product_code"]
        if active.selected_code is None:
            return "선택을 확정하지 못했습니다.\n" + _prompt(state, index), state.model_dump(), [], state.question

    if any(group.selected_code is None for group in state.groups):
        return _prompt(state, index), state.model_dump(), [], state.question
    codes = list(dict.fromkeys(group.selected_code for group in state.groups))
    products = [index.get_product(code) for code in codes]
    return None, None, products, state.question
