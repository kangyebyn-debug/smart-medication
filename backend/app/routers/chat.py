from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.auth import CurrentUser, get_current_user
from app.services.chat_evidence import INSUFFICIENT_DRUGS_REPLY, collect_chat_evidence
from app.services.chat_store import complete_identification_turn, list_chat_rows, request_chat
from app.services.chat_identification import prepare_identification
from app.services.gemini_chat import generate_grounded_reply
from app.services.gemini_rag import generate_rag_reply
from app.services.rag_evidence import collect_rag_evidence
from app.services.saved_drugs import request_saved_drugs


router = APIRouter(prefix="/chat", tags=["chat"])
SESSION_FIELDS = "id,title,created_at"
MESSAGE_FIELDS = "id,session_id,role,content,created_at"


class ChatSessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None

    @field_validator("title")
    @classmethod
    def normalize_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class ChatSession(BaseModel):
    id: UUID
    title: str | None
    created_at: datetime


class SessionIdentification(ChatSession):
    # API의 세션 목록/생성 응답에는 내부 확인 상태를 노출하지 않는다.
    pending_identification: dict | None = None
    identification_revision: int = Field(default=0, strict=True, ge=0)


class ChatMessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str

    @field_validator("content")
    @classmethod
    def require_content(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("질문을 입력해주세요.")
        return value


class ChatMessage(BaseModel):
    id: UUID
    session_id: UUID
    role: Literal["user", "assistant"]
    content: str
    created_at: datetime


def _parse_rows(model, rows: list[dict]):
    try:
        return [model.model_validate(row) for row in rows]
    except ValidationError as exc:
        raise HTTPException(status_code=502, detail="대화 저장소 응답을 확인할 수 없습니다.") from exc


async def _require_session(session_id: UUID, user: CurrentUser) -> SessionIdentification:
    rows = await request_chat(
        "chat_sessions", "GET", user,
        params={
            "select": SESSION_FIELDS + ",pending_identification,identification_revision",
            "id": f"eq.{session_id}",
            "user_id": f"eq.{user.id}",
        },
    )
    if not rows:
        # 타인 소유와 실제 부재를 구별해 노출하지 않는다.
        raise HTTPException(status_code=404, detail="대화 세션을 찾을 수 없습니다.")
    sessions = _parse_rows(SessionIdentification, rows)
    if len(sessions) != 1 or sessions[0].id != session_id:
        raise HTTPException(status_code=502, detail="대화 저장소 응답을 확인할 수 없습니다.")
    return sessions[0]


async def _all_registered(products: list[dict], user: CurrentUser) -> bool:
    """Named saved products still use the unchanged Phase 3 DUR explanation."""
    missing = {product["product_code"]: product["drug_name"] for product in products}
    offset = 0
    while missing:
        rows = await request_saved_drugs("GET", user, params={
            "select": "drug_name,product_code", "user_id": f"eq.{user.id}",
            "order": "created_at.asc,id.asc", "limit": "100", "offset": str(offset),
        })
        if not rows:
            return False
        for row in rows:
            code = row.get("product_code")
            if isinstance(code, str):
                missing.pop(code, None)
            elif code is None:
                # 기존 저장약은 품목코드가 선택값이다. 이름까지 정확히 같은
                # 공식 제품에 한해서만 기존 경로를 유지하고 유사명은 추정하지 않는다.
                for resolved_code, name in list(missing.items()):
                    if row.get("drug_name") == name:
                        missing.pop(resolved_code)
        offset += len(rows)
    return True


@router.post("/sessions", response_model=ChatSession, status_code=201)
async def create_session(
    session: ChatSessionCreate = ChatSessionCreate(),
    user: CurrentUser = Depends(get_current_user),
):
    rows = await request_chat(
        "chat_sessions", "POST", user,
        params={"select": SESSION_FIELDS},
        body={"id": str(uuid4()), "user_id": str(user.id), "title": session.title},
        return_rows=True,
    )
    sessions = _parse_rows(ChatSession, rows)
    if len(sessions) != 1:
        raise HTTPException(status_code=502, detail="대화 저장소 응답을 확인할 수 없습니다.")
    return sessions[0]


@router.get("/sessions", response_model=list[ChatSession])
async def list_sessions(user: CurrentUser = Depends(get_current_user)):
    rows = await list_chat_rows(
        "chat_sessions", user,
        params={
            "select": SESSION_FIELDS,
            "user_id": f"eq.{user.id}",
            "order": "created_at.desc,id.desc",
        },
    )
    return _parse_rows(ChatSession, rows)


@router.get("/sessions/{session_id}/messages", response_model=list[ChatMessage])
async def list_messages(session_id: UUID, user: CurrentUser = Depends(get_current_user)):
    await _require_session(session_id, user)
    rows = await list_chat_rows(
        "chat_messages", user,
        params={
            "select": MESSAGE_FIELDS,
            "session_id": f"eq.{session_id}",
            "order": "created_at.asc,id.asc",
        },
    )
    messages = _parse_rows(ChatMessage, rows)
    if any(message.session_id != session_id for message in messages):
        raise HTTPException(status_code=502, detail="대화 저장소 응답을 확인할 수 없습니다.")
    return messages


@router.post("/sessions/{session_id}/messages", response_model=ChatMessage, status_code=201)
async def send_message(
    session_id: UUID,
    message: ChatMessageCreate,
    user: CurrentUser = Depends(get_current_user),
):
    session = await _require_session(session_id, user)
    user_time = datetime.now(timezone.utc)
    identification = prepare_identification(message.content, session.pending_identification)
    if identification is not None:
        answer, pending, products, original_question = identification
        if answer is None:
            if await _all_registered(products, user):
                evidence = await collect_chat_evidence(user)
                answer = (await generate_grounded_reply(original_question, evidence)
                          if evidence["pairs"] else INSUFFICIENT_DRUGS_REPLY)
            else:
                evidence = await collect_rag_evidence(original_question, products)
                if evidence["chunks"]:
                    answer = await generate_rag_reply(original_question, evidence)
                else:
                    names = ", ".join(product["drug_name"] for product in products)
                    answer = (
                        f"확인한 제품: {names}\n"
                        "이번 검색 범위에서 질문에 답할 정확한 공공 근거를 찾지 못했습니다. "
                        "병용금기 질문은 비교할 두 약의 제품명을 모두 알려주세요. "
                        "검색 결과가 없다는 이유로 안전하다고 판단하지 않습니다. 실제 복용은 의사·약사와 상담해주세요."
                    )
    else:
        # Phase 3 등록약 경로의 조회 범위·프롬프트·개수 제한은 변경하지 않는다.
        evidence = await collect_chat_evidence(user)
        if not evidence["pairs"]:
            answer = INSUFFICIENT_DRUGS_REPLY
        else:
            answer = await generate_grounded_reply(message.content, evidence)

    # 생성 실패 시 반쪽 대화를 남기지 않는다. 두 행을 한 INSERT 트랜잭션으로 저장한다.
    assistant_time = max(datetime.now(timezone.utc), user_time + timedelta(microseconds=1))
    user_id, assistant_id = uuid4(), uuid4()
    body = [
        {"id": str(user_id), "session_id": str(session_id), "role": "user",
         "content": message.content, "created_at": user_time.isoformat()},
        {"id": str(assistant_id), "session_id": str(session_id), "role": "assistant",
         "content": answer, "created_at": assistant_time.isoformat()},
    ]
    if identification is not None:
        rows = await complete_identification_turn(
            user, session_id=str(session_id), expected_revision=session.identification_revision,
            pending=pending, messages=body,
        )
    else:
        rows = await request_chat(
            "chat_messages", "POST", user,
            params={"select": MESSAGE_FIELDS}, body=body, return_rows=True,
        )
    saved = _parse_rows(ChatMessage, rows)
    expected = {UUID(row["id"]): row for row in body}
    if len(saved) != 2 or {row.id for row in saved} != set(expected):
        raise HTTPException(status_code=502, detail="대화 저장소 응답을 확인할 수 없습니다.")
    for row in saved:
        original = expected[row.id]
        if row.session_id != session_id or row.role != original["role"] or row.content != original["content"]:
            raise HTTPException(status_code=502, detail="대화 저장소 응답을 확인할 수 없습니다.")
    return next(row for row in saved if row.id == assistant_id)
