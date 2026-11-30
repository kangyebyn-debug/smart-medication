"""Opt-in migration tests against a new, isolated local PostgreSQL database.

The normal test suite skips this module. Set CHAT_SQL_TEST_DSN to a localhost
database named chat_identification_test_<suffix>, and optionally set
CHAT_SQL_TEST_PSQL to the psql executable. The database must be empty and its
connection role must be able to create the test roles. Never use a real project
database: this module creates test tables and roles, but does not clean them up.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import unittest
from urllib.parse import urlparse
from uuid import uuid4


DSN = os.getenv("CHAT_SQL_TEST_DSN", "")
BACKEND = Path(__file__).resolve().parents[1]
OWNER = "10000000-0000-0000-0000-000000000001"
OTHER = "10000000-0000-0000-0000-000000000002"
DEFAULT_PENDING = object()


@unittest.skipUnless(DSN, "CHAT_SQL_TEST_DSN is not set (isolated PostgreSQL only)")
class ChatIdentificationSqlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        parsed = urlparse(DSN)
        if (
            parsed.scheme not in {"postgres", "postgresql"}
            or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or not re.fullmatch(r"/chat_identification_test_[a-zA-Z0-9_]+", parsed.path)
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise RuntimeError("Only an explicit isolated local test DSN is allowed")
        cls.psql = os.getenv("CHAT_SQL_TEST_PSQL") or shutil.which("psql")
        if not cls.psql:
            raise RuntimeError("Set CHAT_SQL_TEST_PSQL to the local psql executable")
        existing = cls.run_sql(
            "select count(*) from pg_class c join pg_namespace n "
            "on n.oid = c.relnamespace where n.nspname = 'public';"
        )
        if existing.strip() != "0":
            raise RuntimeError("The isolated test database must have an empty public schema")
        cls.run_sql(
            """
            do $$ begin
              if not exists (select 1 from pg_roles where rolname='authenticated') then
                create role authenticated nologin;
              end if;
              if not exists (select 1 from pg_roles where rolname='anon') then
                create role anon nologin;
              end if;
              if exists (
                select 1 from pg_roles where rolname in ('authenticated','anon')
                and (rolsuper or rolbypassrls)
              ) then
                raise exception 'Test roles must not bypass RLS';
              end if;
            end $$;
            create schema auth;
            create function auth.uid() returns uuid language sql stable as $$
              select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid
            $$;
            grant usage on schema auth, public to authenticated, anon;
            grant execute on function auth.uid() to authenticated, anon;
            create table public.profiles(id uuid primary key);
            insert into public.profiles values
              ('10000000-0000-0000-0000-000000000001'),
              ('10000000-0000-0000-0000-000000000002');
            """
        )
        for name in ("0004_chat_tables.sql", "0005_chat_identification.sql"):
            cls.run_sql((BACKEND / "supabase" / "migrations" / name).read_text("utf-8"))

    @classmethod
    def command(cls):
        return [cls.psql, "-X", "--no-password", "--dbname", DSN,
                "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose", "-qAt"]

    @classmethod
    def run_sql(cls, sql, *, role=None, user=None, error=None):
        prefix = ""
        if role:
            if role not in {"authenticated", "anon"}:
                raise ValueError("Unexpected test role")
            prefix += f"set role {role};\n"
        if user:
            if user not in {OWNER, OTHER}:
                raise ValueError("Unexpected test user")
            prefix += f"set request.jwt.claim.sub = '{user}';\n"
        result = subprocess.run(cls.command(), input=prefix + sql, text=True,
                                encoding="utf-8", capture_output=True, timeout=15)
        if error:
            if result.returncode == 0 or error not in result.stderr:
                raise AssertionError(f"Expected SQLSTATE {error}: {result.stderr}")
        elif result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def session(self, user=OWNER):
        session_id = str(uuid4())
        self.run_sql(
            f"insert into public.chat_sessions (id,user_id,title) values "
            f"('{session_id}','{user}','Original title');",
            role="authenticated", user=user,
        )
        return session_id

    @staticmethod
    def messages(session_id, second_id=None):
        return [
            {"id": str(uuid4()), "session_id": session_id, "role": "user",
             "content": "Which product?", "created_at": "2026-11-30T00:00:00Z"},
            {"id": second_id or str(uuid4()), "session_id": session_id,
             "role": "assistant", "content": "Please select a candidate.",
             "created_at": "2026-11-30T00:00:01Z"},
        ]

    @staticmethod
    def rpc(session_id, messages, revision=0, pending=DEFAULT_PENDING):
        payload = json.dumps(messages).replace("'", "''")
        if pending is DEFAULT_PENDING:
            pending = {"version": 1}
        state = "null" if pending is None else json.dumps(pending).replace("'", "''")
        state_sql = "null" if pending is None else f"'{state}'::jsonb"
        return (
            "select count(*) from public.complete_chat_identification("
            f"'{session_id}',{revision},{state_sql},'{payload}'::jsonb);"
        )

    def snapshot(self, session_id):
        return self.run_sql(
            "select identification_revision || ':' || "
            "coalesce(pending_identification::text, 'null') || ':' || "
            "(select count(*) from public.chat_messages m where m.session_id=s.id) "
            f"from public.chat_sessions s where id='{session_id}';",
            role="authenticated", user=OWNER,
        )

    def test_owner_has_select_insert_and_state_update_grants(self):
        session_id = self.session()
        self.run_sql(
            "update public.chat_sessions set pending_identification='{}', "
            f"identification_revision=2 where id='{session_id}';",
            role="authenticated", user=OWNER,
        )
        self.assertEqual(self.snapshot(session_id), "2:{}:0")

    def test_owner_cannot_update_identity_or_title(self):
        session_id = self.session()
        for assignment in (f"user_id='{OTHER}'", "title='Changed title'"):
            self.run_sql(
                f"update public.chat_sessions set {assignment} where id='{session_id}';",
                role="authenticated", user=OWNER, error="42501",
            )

    def test_foreign_session_is_invisible_and_not_writable(self):
        session_id = self.session(OTHER)
        self.run_sql(
            f"insert into public.chat_messages (session_id,role,content) values "
            f"('{session_id}','user','Private foreign message');",
            role="authenticated", user=OTHER,
        )
        self.assertEqual(self.run_sql(
            f"select count(*) from public.chat_sessions where id='{session_id}';",
            role="authenticated", user=OWNER,
        ), "0")
        self.assertEqual(self.run_sql(
            f"select count(*) from public.chat_messages where session_id='{session_id}';",
            role="authenticated", user=OWNER,
        ), "0")
        self.run_sql(
            "insert into public.chat_sessions (user_id) values "
            f"('{OTHER}');", role="authenticated", user=OWNER, error="42501",
        )
        self.run_sql(
            f"update public.chat_sessions set identification_revision=8 where id='{session_id}';",
            role="authenticated", user=OWNER,
        )
        self.run_sql(
            f"insert into public.chat_messages (session_id,role,content) values "
            f"('{session_id}','user','Forbidden');",
            role="authenticated", user=OWNER, error="42501",
        )
        self.run_sql(self.rpc(session_id, self.messages(session_id)),
                     role="authenticated", user=OWNER, error="PT404")
        self.assertEqual(self.run_sql(
            f"select identification_revision from public.chat_sessions where id='{session_id}';",
            role="authenticated", user=OTHER,
        ), "0")

    def test_rpc_atomically_saves_state_and_both_messages(self):
        session_id = self.session()
        self.assertEqual(self.run_sql(
            self.rpc(session_id, self.messages(session_id)),
            role="authenticated", user=OWNER,
        ), "2")
        self.assertEqual(self.snapshot(session_id), '1:{"version": 1}:2')

    def test_completed_clarification_clears_pending_state(self):
        session_id = self.session()
        self.run_sql(self.rpc(session_id, self.messages(session_id)),
                     role="authenticated", user=OWNER)
        self.assertEqual(self.run_sql(
            self.rpc(session_id, self.messages(session_id), revision=1, pending=None),
            role="authenticated", user=OWNER,
        ), "2")
        self.assertEqual(self.snapshot(session_id), "2:null:4")

    def test_second_insert_failure_rolls_back_state_and_first_insert(self):
        session_id = self.session()
        duplicate_id = str(uuid4())
        self.run_sql(
            f"insert into public.chat_messages (id,session_id,role,content) values "
            f"('{duplicate_id}','{session_id}','assistant','Existing');",
            role="authenticated", user=OWNER,
        )
        before = self.snapshot(session_id)
        self.run_sql(self.rpc(session_id, self.messages(session_id, duplicate_id)),
                     role="authenticated", user=OWNER, error="23505")
        self.assertEqual(self.snapshot(session_id), before)

    def test_stale_revision_does_not_save_messages(self):
        session_id = self.session()
        self.run_sql(self.rpc(session_id, self.messages(session_id), revision=3),
                     role="authenticated", user=OWNER, error="PT409")
        self.assertEqual(self.snapshot(session_id), "0:null:0")

    def test_invalid_turn_and_state_are_atomic(self):
        session_id = self.session()
        messages = self.messages(session_id)
        messages[1]["session_id"] = str(uuid4())
        self.run_sql(self.rpc(session_id, messages), role="authenticated", user=OWNER,
                     error="PT422")
        self.assertEqual(self.snapshot(session_id), "0:null:0")
        self.run_sql(self.rpc(session_id, self.messages(session_id), pending=[1]),
                     role="authenticated", user=OWNER, error="23514")
        self.assertEqual(self.snapshot(session_id), "0:null:0")

    def test_anon_and_missing_authentication_are_rejected(self):
        session_id = self.session()
        sql = self.rpc(session_id, self.messages(session_id))
        self.run_sql(sql, role="anon", error="42501")
        self.run_sql(sql, role="authenticated", error="PT401")
        self.assertEqual(self.snapshot(session_id), "0:null:0")

    def test_two_connections_cannot_commit_the_same_revision(self):
        session_id = self.session()
        first = (
            "begin; set role authenticated; "
            f"set request.jwt.claim.sub='{OWNER}'; "
            + self.rpc(session_id, self.messages(session_id))
            + "select pg_sleep(2); commit;"
        )
        connection = subprocess.Popen(self.command(), stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, encoding="utf-8")
        connection.stdin.write(first)
        connection.stdin.close()
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                locked = self.run_sql(
                    "select count(*) from pg_locks where relation="
                    "'public.chat_sessions'::regclass and mode='RowExclusiveLock' "
                    "and pid<>pg_backend_pid();"
                )
                if locked != "0":
                    break
                time.sleep(0.02)
            else:
                self.fail("The first connection did not acquire its transaction lock")
            self.run_sql(self.rpc(session_id, self.messages(session_id)),
                         role="authenticated", user=OWNER, error="PT409")
            connection.wait(timeout=10)
            self.assertEqual(connection.returncode, 0, connection.stderr.read())
            self.assertEqual(self.snapshot(session_id), '1:{"version": 1}:2')
        finally:
            if connection.poll() is None:
                connection.kill()
                connection.wait(timeout=5)
            connection.stdout.close()
            connection.stderr.close()


if __name__ == "__main__":
    unittest.main()
