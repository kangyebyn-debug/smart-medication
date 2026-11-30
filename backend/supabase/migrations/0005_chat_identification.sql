-- Phase 4 Round 3: 확인 대기 상태와 질문/응답을 같은 트랜잭션으로 저장한다.
-- 기존 0004는 이미 적용된 마이그레이션이므로 수정하지 않는다.
alter table public.chat_sessions
  add column pending_identification jsonb,
  add column identification_revision bigint not null default 0,
  add constraint chat_identification_revision_nonnegative check (identification_revision >= 0),
  add constraint chat_identification_state_object check (
    pending_identification is null or (
      jsonb_typeof(pending_identification) = 'object'
      and octet_length(pending_identification::text) <= 65536
    )
  );

create policy "chat_sessions_update_identification_own" on public.chat_sessions
  for update to authenticated
  using (auth.uid() = user_id) with check (auth.uid() = user_id);

-- SECURITY INVOKER: 관리자 키나 RLS 우회 없이 사용자 JWT의 권한만 사용한다.
-- 상태는 비신뢰 입력으로 취급하고 백엔드에서 로컬 품목 인덱스로 다시 검증한다.
grant update (pending_identification, identification_revision)
  on public.chat_sessions to authenticated;

create function public.complete_chat_identification(
  p_session_id uuid,
  p_expected_revision bigint,
  p_pending jsonb,
  p_messages jsonb
) returns setof public.chat_messages
language plpgsql security invoker set search_path = '' as $$
declare
  current_revision bigint;
begin
  if auth.uid() is null then
    raise sqlstate 'PT401' using message = 'Authentication required';
  end if;

  select identification_revision into current_revision
    from public.chat_sessions
    where id = p_session_id and user_id = auth.uid()
    for update;
  if not found then
    raise sqlstate 'PT404' using message = 'Session not found';
  end if;
  if p_expected_revision is null or current_revision <> p_expected_revision then
    raise sqlstate 'PT409' using message = 'Conversation state changed';
  end if;
  if jsonb_typeof(p_messages) is distinct from 'array' then
    raise sqlstate 'PT422' using message = 'Invalid turn';
  end if;
  if jsonb_array_length(p_messages) <> 2
     or p_messages->0->>'role' is distinct from 'user'
     or p_messages->1->>'role' is distinct from 'assistant'
     or (p_messages->0->>'id') is not distinct from (p_messages->1->>'id')
     or exists (
       select 1 from jsonb_array_elements(p_messages) as m
       where m->>'session_id' is distinct from p_session_id::text
         or nullif(btrim(m->>'content'), '') is null
     ) then
    raise sqlstate 'PT422' using message = 'Invalid turn';
  end if;

  -- INSERT가 실패하면 상태 변경도, 상태 변경이 실패하면 두 INSERT도 모두 롤백된다.
  update public.chat_sessions
    set pending_identification = p_pending,
        identification_revision = identification_revision + 1
    where id = p_session_id and user_id = auth.uid();

  return query
    insert into public.chat_messages (id, session_id, role, content, created_at)
    select r.id, r.session_id, r.role, r.content, r.created_at
      from jsonb_to_recordset(p_messages) as r(
        id uuid, session_id uuid, role text, content text, created_at timestamptz
      )
    returning *;
end;
$$;

revoke all on function public.complete_chat_identification(uuid, bigint, jsonb, jsonb)
  from public, anon;
grant execute on function public.complete_chat_identification(uuid, bigint, jsonb, jsonb)
  to authenticated;
