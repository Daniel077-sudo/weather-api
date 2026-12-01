import asyncio
import base64
import hashlib
import hmac
import json
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives import hashes
from fastapi import HTTPException
from fastapi.testclient import TestClient

import auth
import disaster_service
import event_service
import main
from chat_service import CHAT_LOGS_TABLE, LOCAL_PENDING_EVENTS, build_chat_log_rows, build_clarify_response, build_local_fallback, build_memory_summary, create_event_from_chat, dedupe_chat_history, expand_chat_history_row, get_event_query_answer, normalize_chat_history_row, normalize_chat_response, prepare_chat_response, sanitize_event_title
import gemini_service
from gemini_service import parse_json_object
from transport_service import build_tdx_status
from weather_service import CWA_SSL_ERROR_MARKERS, analyze_weather_risk, build_weather_suggestion, compare_weather_snapshots, parse_weather_periods, resolve_event_location_parts


def make_test_jwt(user_id: str, secret: str = "test-secret", lifetime_seconds: int = 3600) -> str:
    def encode(value):
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    header = encode({"alg": "HS256", "typ": "JWT"})
    payload = encode({"sub": user_id, "exp": int(time.time()) + lifetime_seconds})
    signed = f"{header}.{payload}".encode("ascii")
    signature = base64.urlsafe_b64encode(hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).digest()).decode("ascii").rstrip("=")
    return f"{header}.{payload}.{signature}"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def make_test_es256_jwt(user_id: str, private_key, kid: str = "test-kid", lifetime_seconds: int = 3600) -> str:
    def encode(value):
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        return b64url(raw)

    header = encode({"alg": "ES256", "kid": kid, "typ": "JWT"})
    payload = encode({"sub": user_id, "exp": int(time.time()) + lifetime_seconds})
    signed = f"{header}.{payload}".encode("ascii")
    der_signature = private_key.sign(signed, ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der_signature)
    raw_signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{header}.{payload}.{b64url(raw_signature)}"


def public_key_to_jwk(private_key, kid: str = "test-kid") -> dict:
    numbers = private_key.public_key().public_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "kid": kid,
        "x": b64url(numbers.x.to_bytes(32, "big")),
        "y": b64url(numbers.y.to_bytes(32, "big")),
    }


class CoreLogicTests(unittest.TestCase):
    def test_chat_log_rows_are_written_as_user_assistant_pair(self):
        rows = build_chat_log_rows(
            "user-1",
            "明天去高雄",
            {"reply": "要做什麼、幾點出發呢？", "action_type": "CREATE_EVENT"},
            "2026-09-24T12:00:00+08:00",
        )
        self.assertEqual([row["role"] for row in rows], ["user", "assistant"])
        self.assertEqual(rows[0]["content"], "明天去高雄")
        self.assertEqual(rows[1]["content"], "要做什麼、幾點出發呢？")

    def test_memory_summary_preserves_profile_and_removes_legacy_draft_keys(self):
        summary = build_memory_summary(
            {
                "preferred_transport": "tra",
                "pending_event": {"title": "開會"},
                "last_event_title": "開會",
                "last_event_start": "2026-09-24T15:00:00+08:00",
            },
            {"action_type": "CREATE_EVENT", "has_alert": False},
        )
        self.assertEqual(summary["preferred_transport"], "tra")
        self.assertNotIn("pending_event", summary)
        self.assertNotIn("last_event_title", summary)
        self.assertNotIn("last_event_start", summary)

    def test_event_description_is_returned_by_normalizer(self):
        event = event_service.normalize_event({
            "id": 1,
            "title": "開會",
            "description": "攜帶簡報",
            "start_time": "2026-09-24T15:00:00+08:00",
            "end_time": "2026-09-24T16:00:00+08:00",
        })
        self.assertEqual(event["description"], "攜帶簡報")

    def test_event_list_returns_series_fields_for_recurring_and_standalone_events(self):
        series_id = "f0bda093-41c6-43b9-b88a-d5966cf17f77"
        db = Mock()
        query = db.table.return_value
        query.select.return_value = query.order.return_value = query.limit.return_value = query.eq.return_value = query
        query.execute.return_value.data = [
            {"id": 1, "title": "練球", "series_id": series_id, "series_rule": "WEEKLY;I=1;D=3"},
            {"id": 2, "title": "開會"},
        ]
        context = auth.AuthContext(user_id="jwt-user", authenticated=True)
        with patch.object(main, "supabase", db):
            with self.assertRaises(StopIteration) as completed:
                main.get_events(None, None, None, 100, context).send(None)

        result = completed.exception.value
        self.assertEqual(result["status"], "success")
        recurring, standalone = result["data"]
        self.assertEqual(recurring["series_id"], series_id)
        self.assertEqual(recurring["series_rule"], "WEEKLY;I=1;D=3")
        self.assertIsNone(standalone["series_id"])
        self.assertIsNone(standalone["series_rule"])

    def test_create_event_compatibility_fallback_keeps_description(self):
        inserted = []

        class FakeResult:
            def __init__(self, data):
                self.data = data

        class FakeQuery:
            def __init__(self, payload):
                self.payload = dict(payload)

            def execute(self):
                inserted.append(self.payload)
                if "location" in self.payload:
                    raise RuntimeError("simulated incompatible location column")
                return FakeResult([{**self.payload, "id": 321}])

        class FakeTable:
            def insert(self, payload):
                return FakeQuery(payload)

        class FakeSupabase:
            def table(self, _name):
                return FakeTable()

        async def fake_enrich(payload, **_kwargs):
            return {**payload, "weather_checked_at": "2026-09-24T12:00:00+08:00"}

        event = main.EventCreate(
            user_id="00000000-0000-0000-0000-000000000001",
            title="開會",
            description="攜帶簡報",
            start_time="2026-09-24T15:00:00+08:00",
            end_time="2026-09-24T16:00:00+08:00",
            city="臺南市",
            district="左鎮區",
            location="桃園市八德區",
        )
        background_tasks = main.BackgroundTasks()
        enrich_mock = AsyncMock(side_effect=fake_enrich)
        with patch.object(main, "supabase", FakeSupabase()), patch.object(
            main, "enrich_event_payload_with_risk", new=enrich_mock
        ):
            response = asyncio.run(main.create_event(event, background_tasks))

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["data"]["description"], "攜帶簡報")
        self.assertEqual(inserted[-1]["description"], "攜帶簡報")
        self.assertEqual(inserted[-1]["city"], "臺南市")
        self.assertEqual(inserted[-1]["district"], "左鎮區")
        enrich_mock.assert_not_awaited()
        self.assertEqual(len(background_tasks.tasks), 1)

    def test_parse_weather_periods(self):
        dist_data = {
            "weatherElement": [
                {
                    "elementName": "Wx",
                    "time": [
                        {
                            "startTime": "2026-06-04T09:00:00+08:00",
                            "endTime": "2026-06-04T12:00:00+08:00",
                            "elementValue": [{"value": "多雲"}],
                        }
                    ],
                },
                {
                    "elementName": "PoP",
                    "time": [
                        {
                            "startTime": "2026-06-04T09:00:00+08:00",
                            "endTime": "2026-06-04T12:00:00+08:00",
                            "elementValue": [{"value": "80"}],
                        }
                    ],
                },
            ]
        }
        parsed = parse_weather_periods(dist_data)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["description"], "多雲")
        self.assertEqual(parsed[0]["pop"], 80)

    def test_compare_weather_snapshots_detects_rain_increase(self):
        old_snapshot = {"weather": {"description": "晴", "pop": 10, "temp": 28}, "risk_level": "low", "risk_tags": []}
        new_snapshot = {"weather": {"description": "大雨", "pop": 80, "temp": 27}, "risk_level": "high", "risk_tags": ["heavy_rain"]}
        comparison = compare_weather_snapshots(old_snapshot, new_snapshot)
        self.assertTrue(comparison["should_notify"])
        self.assertIn("降雨機率增加 70%", comparison["reasons"])

    def test_gemini_json_fallback(self):
        parsed = parse_json_object("not json")
        self.assertEqual(parsed, {})

    def test_tdx_fallback_when_not_configured(self):
        status = asyncio.run(build_tdx_status("tra"))
        self.assertIn(status["tdx_status"], ["not_configured", "error", "success"])

    def test_timetree_missing_token(self):
        client = TestClient(main.app)
        response = client.post("/api/integrations/timetree/sync")
        self.assertEqual(response.status_code, 200)
        self.assertIn(response.json()["status"], ["not_configured", "partial_success", "success"])

    def test_api_smoke_health(self):
        client = TestClient(main.app)
        response = client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_api_chat_contract_add_event(self):
        client = TestClient(main.app)
        response = client.post(
            "/api/chat",
            json={"user_id": "test-user", "message": "我這週末想要去阿里山露營！"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        expected_keys = {
            "reply",
            "has_alert",
            "alert_title",
            "alert_url",
            "action_type",
            "event_title",
            "event_start",
            "event_end",
            "event_id_to_delete",
        }
        self.assertTrue(expected_keys.issubset(set(body.keys())))
        self.assertIn(body["action_type"], ["ADD_EVENT", "CREATE_EVENT", "DELETE_EVENT", "CLARIFY", "NONE"])
        if body["action_type"] == "ADD_EVENT":
            self.assertTrue(body["event_title"])
            self.assertIn("+08:00", body["event_start"])
            self.assertIn("+08:00", body["event_end"])

    def test_api_chat_includes_timing_contract(self):
        client = TestClient(main.app)
        response = client.post(
            "/api/chat",
            json={"user_id": "timing-user", "message": "來一個防災小遊戲"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("x-process-time", response.headers)
        body = response.json()
        self.assertIn("timing", body)
        self.assertIn("total_ms", body["timing"])

    def test_chat_deferred_persist_keeps_pending_event_available(self):
        user_id = "pending-user"
        LOCAL_PENDING_EVENTS.pop(user_id, None)
        clarify = build_clarify_response({"event_title": "爬山"}, ["location"])
        response = prepare_chat_response(user_id, "我禮拜六想去爬山", clarify, defer_persist=True)
        self.assertEqual(response["action_type"], "CLARIFY")
        self.assertIn(user_id, LOCAL_PENDING_EVENTS)
        self.assertIn("_persist_chat_turn", response)
        LOCAL_PENDING_EVENTS.pop(user_id, None)

    def test_chat_local_fallback_detects_complete_event(self):
        body = build_local_fallback("test-user", "明天下午三點我要去台南市東區的公園跑步")
        self.assertEqual(body["action_type"], "ADD_EVENT")
        self.assertTrue(body["event_title"])
        self.assertIn("+08:00", body["event_start"])
        self.assertIn("15:00:00", body["event_start"])

    def test_chat_detects_absolute_date_event(self):
        body = build_local_fallback("absolute-date-user", "9月12號早上十點高雄前鎮區路跑")
        self.assertEqual(body["action_type"], "ADD_EVENT")
        self.assertEqual(body["event_title"], "路跑")
        self.assertEqual(body["event_city"], "高雄市")
        self.assertEqual(body["event_district"], "前鎮區")
        self.assertIn("10:00:00", body["event_start"])

    def test_event_title_sanitizer_removes_quotes_and_spaces(self):
        self.assertEqual(sanitize_event_title(" 「 路跑 」 "), "路跑")
        fallback = {"action_type": "ADD_EVENT", "event_title": "「 路跑 」", "event_start": "2027-09-12T10:00:00+08:00", "event_end": "2027-09-12T12:00:00+08:00"}
        body = normalize_chat_response({"action_type": "ADD_EVENT", "event_title": " 「 路跑 」 "}, fallback)
        self.assertEqual(body["event_title"], "路跑")

    def test_chat_create_event_reply_includes_year(self):
        inserted_payloads = []

        class FakeResult:
            def __init__(self, data):
                self.data = data

        class FakeQuery:
            def __init__(self, action, payload=None):
                self.action = action
                self.payload = payload or {}

            def select(self, *_args, **_kwargs):
                return self

            def eq(self, *_args, **_kwargs):
                return self

            def limit(self, *_args, **_kwargs):
                return self

            def insert(self, payload):
                return FakeQuery("insert", payload)

            def execute(self):
                if self.action == "insert":
                    inserted_payloads.append(dict(self.payload))
                    return FakeResult([{**self.payload, "id": 999}])
                return FakeResult([])

        class FakeSupabase:
            def table(self, _table_name):
                return FakeQuery("select")

        import chat_service

        original_supabase = chat_service.supabase
        try:
            chat_service.supabase = FakeSupabase()
            response = asyncio.run(create_event_from_chat("not-a-uuid", {
                "event_title": " 「 路跑 」 ",
                "event_start": "2027-09-12T10:00:00+08:00",
                "event_end": "2027-09-12T12:00:00+08:00",
                "event_city": "高雄市",
                "event_district": "前鎮區",
                "event_location": "高雄市前鎮區",
            }, defer_risk=True))
            self.assertEqual(response["action_type"], "CREATE_EVENT")
            self.assertEqual(inserted_payloads[0]["title"], "路跑")
            self.assertEqual(response["event_title"], "路跑")
            self.assertIn("2027-09-12 10:00", response["reply"])
        finally:
            chat_service.supabase = original_supabase

    def test_chat_clarifies_destination_phrase_without_history(self):
        body = build_local_fallback("creek-user", "我要去溪邊")
        self.assertEqual(body["action_type"], "CLARIFY")
        self.assertIn("time", body["missing_slots"])
        self.assertTrue(body["event_title"])

    def test_chat_new_complete_message_ignores_old_pending_title(self):
        user_id = "pending-pollution-user"
        LOCAL_PENDING_EVENTS[user_id] = {
            "event_title": "墾丁玩",
            "event_city": "屏東縣",
            "event_district": "恆春鎮",
            "event_location": "屏東縣恆春鎮",
        }
        try:
            body = build_local_fallback(user_id, "明天早上八點台中西屯區運動")
            self.assertEqual(body["action_type"], "ADD_EVENT")
            self.assertEqual(body["event_title"], "運動")
            self.assertEqual(body["event_city"], "臺中市")
            self.assertEqual(body["event_district"], "西屯區")
        finally:
            LOCAL_PENDING_EVENTS.pop(user_id, None)

    def test_chat_clarifies_city_only_event_location(self):
        body = build_local_fallback("test-user", "我明天下午三點要去台南爬山")
        self.assertEqual(body["action_type"], "CLARIFY")
        self.assertIn("district", body["missing_slots"])
        self.assertEqual(body["event_city"], "臺南市")
        self.assertEqual(body["event_district"], "")
        self.assertIn("行政區", body["reply"])

    def test_location_resolver_does_not_mix_city_with_default_district(self):
        parts = resolve_event_location_parts({"city": "臺南市", "district": "", "location": "臺南市"})
        self.assertEqual(parts["city"], "臺南市")
        self.assertEqual(parts["district"], "")

    def test_location_resolver_treats_structured_city_as_authoritative(self):
        parts = resolve_event_location_parts({
            "city": "臺南市",
            "district": "左鎮區",
            "location": "桃園市八德區",
        })
        self.assertEqual(parts["city"], "臺南市")
        self.assertEqual(parts["district"], "左鎮區")

        city_only = resolve_event_location_parts({
            "city": "臺南市",
            "district": "",
            "location": "桃園市八德區",
        })
        self.assertEqual(city_only["city"], "臺南市")
        self.assertEqual(city_only["district"], "")

    def test_location_resolver_does_not_default_empty_event_to_taipei(self):
        parts = resolve_event_location_parts({"title": "沒有地點的行程"})
        self.assertEqual(parts["city"], "")
        self.assertEqual(parts["district"], "")

    def test_location_resolver_does_not_default_unknown_venue_to_taipei(self):
        parts = resolve_event_location_parts({"location": "新光三越"})
        self.assertEqual(parts["city"], "")
        self.assertEqual(parts["district"], "")

    def test_chat_local_fallback_answers_disaster_qa(self):
        body = build_local_fallback("test-user", "地震來的時候應該怎麼辦")
        self.assertEqual(body["action_type"], "DISASTER_GUIDE")
        self.assertIn("趴下", body["reply"])
        self.assertNotIn("目前不會更動行事曆", body["reply"])

    def test_chat_normalizer_does_not_downgrade_local_event(self):
        fallback = build_local_fallback("test-user", "明天下午三點我要去台南市東區的公園跑步")
        body = normalize_chat_response({"action_type": "NONE", "reply": "一般對話"}, fallback)
        self.assertEqual(body["action_type"], "ADD_EVENT")

    def test_api_smoke_chat_history(self):
        client = TestClient(main.app)
        response = client.get("/api/chat/history?user_id=test-user&limit=5")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "error"])
        self.assertIn("errors", body)
        self.assertNotEqual(body.get("source"), "chat_messages")

    def test_chat_history_uses_existing_chat_logs_table(self):
        self.assertEqual(CHAT_LOGS_TABLE, "chat_logs")

    def test_chat_log_rows_and_history_preserve_channel(self):
        rows = build_chat_log_rows(
            "user-id",
            "明天下午三點開會",
            {"reply": "收到", "action_type": "CREATE_EVENT"},
            "2026-10-22T10:00:00+08:00",
            "line",
        )
        self.assertEqual([row["channel"] for row in rows], ["line", "line"])
        normalized = normalize_chat_history_row(rows[0], "user-id")
        self.assertEqual(normalized["channel"], "line")

        internal_payload = normalize_chat_history_row({
            "user_id": "user-id",
            "role": "assistant",
            "content": "請問上午還是下午？",
            "response_payload": {"draft_id": "draft-1", "_ambiguous_times": ["03:00"]},
        }, "user-id")
        self.assertNotIn("_ambiguous_times", internal_payload["response_payload"])

        duplicated_text = [
            {"user_id": "user-id", "sender": "user", "message": "同一句", "channel": "app"},
            {"user_id": "user-id", "sender": "user", "message": "同一句", "channel": "line"},
        ]
        self.assertEqual(len(dedupe_chat_history(duplicated_text)), 2)

    def test_chat_history_supports_legacy_rows_and_never_returns_null_message(self):
        legacy = {
            "id": 1,
            "user_id": None,
            "user_input": "[user-id] 明天辦護照",
            "ai_response": "我幫你整理全天草稿。",
            "role": None,
            "content": None,
            "channel": "line",
        }
        rows = expand_chat_history_row(legacy, "user-id")
        self.assertEqual([row["sender"] for row in rows], ["user", "assistant"])
        self.assertEqual([row["message"] for row in rows], ["明天辦護照", "我幫你整理全天草稿。"])
        self.assertTrue(all(isinstance(row["message"], str) and row["message"] for row in rows))

        empty = normalize_chat_history_row(
            {"id": 2, "user_id": "user-id", "role": "assistant", "content": None, "ai_response": None},
            "user-id",
        )
        self.assertEqual(empty["message"], "")
        self.assertEqual(dedupe_chat_history([empty]), [])

    def test_chat_history_expands_xiaolan_user_text(self):
        row = {
            "id": 99,
            "user_id": "user-id",
            "role": "assistant",
            "content": "小藍的回答",
            "action_type": None,
            "response_payload": {"action_type": "XIAOLAN_CHAT", "user_text": "使用者原句"},
            "channel": "line",
        }
        rows = expand_chat_history_row(row, "user-id")
        self.assertEqual([item["sender"] for item in rows], ["user", "assistant"])
        self.assertEqual([item["message"] for item in rows], ["使用者原句", "小藍的回答"])
        self.assertEqual([item["channel"] for item in rows], ["line", "line"])

    def test_chat_history_dedupe_preserves_message_newlines(self):
        message = "第一段\n第二段\n- 項目一"
        rows = [
            {"user_id": "user-id", "sender": "assistant", "message": message, "channel": "line", "action_type": ""},
            {"user_id": "user-id", "sender": "assistant", "message": message, "channel": "line", "action_type": "XIAOLAN_CHAT"},
        ]
        deduped = dedupe_chat_history(rows)
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["message"], message)
        self.assertEqual(deduped[0]["action_type"], "XIAOLAN_CHAT")

    def test_event_query_answer_returns_real_events(self):
        class Query:
            def select(self, *_args): return self
            def eq(self, *_args): return self
            def gte(self, *_args): return self
            def lte(self, *_args): return self
            def order(self, *_args, **_kwargs): return self
            def limit(self, *_args): return self
            def execute(self):
                return type("Result", (), {"data": [{
                    "id": 7,
                    "user_id": "user-id",
                    "title": "開會",
                    "start_time": "2026-11-16T15:00:00+08:00",
                    "end_time": "2026-11-16T16:00:00+08:00",
                    "location": "公司",
                }]})()

        class Client:
            def table(self, _name): return Query()

        with patch("chat_service.supabase", Client()):
            answer = get_event_query_answer(
                "user-id",
                {"start_date": "2026-11-16", "end_date": "2026-11-16", "activity": None},
            )
        self.assertEqual(answer["status"], "success")
        self.assertEqual(len(answer["events"]), 1)
        self.assertIn("開會", answer["reply"])
        self.assertIn("15:00", answer["reply"])

    def test_rain_suggestion_threshold_is_thirty_percent(self):
        low_risk = analyze_weather_risk({"description": "短暫雨", "pop": 20})
        self.assertEqual(low_risk["risk_level"], "low")
        low_text = build_weather_suggestion("臺南市", "東區", "散步", {"description": "短暫雨", "pop": 20}, low_risk)
        self.assertNotIn("降雨機會", low_text)
        self.assertNotIn("帶雨", low_text)

        medium_risk = analyze_weather_risk({"description": "多雲", "pop": 30})
        self.assertEqual(medium_risk["risk_level"], "medium")
        medium_text = build_weather_suggestion("臺南市", "東區", "散步", {"description": "多雲", "pop": 30}, medium_risk)
        self.assertIn("可能會下雨，帶把傘備用", medium_text)

        high_risk = analyze_weather_risk({"description": "短暫雨", "pop": 50})
        high_text = build_weather_suggestion("臺南市", "東區", "散步", {"description": "短暫雨", "pop": 50}, high_risk)
        self.assertIn("很可能下雨，帶傘或雨衣", high_text)

    def test_event_database_failure_never_creates_local_event(self):
        class FailingQuery:
            def select(self, *_args): return self
            def insert(self, *_args): return self
            def order(self, *_args, **_kwargs): return self
            def limit(self, *_args): return self
            def eq(self, *_args): return self
            def gte(self, *_args): return self
            def lte(self, *_args): return self
            def execute(self): raise RuntimeError("database unavailable")

        class FailingClient:
            def table(self, *_args): return FailingQuery()

        event = main.EventCreate(
            user_id="test-user",
            title="測試行程",
            start_time="2026-11-25T15:00:00+08:00",
            end_time="2026-11-25T16:00:00+08:00",
        )
        auth_context = auth.AuthContext(user_id="test-user", claims={"sub": "test-user"}, authenticated=True)
        with patch.object(main, "supabase", FailingClient()):
            create_call = main.create_event(event, main.BackgroundTasks())
            list_call = main.get_events("test-user", None, None, 100, auth_context)
            try:
                create_call.send(None)
            except StopIteration as completed:
                created = completed.value
            try:
                list_call.send(None)
            except StopIteration as completed:
                listed = completed.value

        self.assertEqual(created["status"], "error")
        self.assertEqual(created["source"], "supabase")
        self.assertIsNone(created["data"])
        self.assertEqual(listed["status"], "error")
        self.assertEqual(listed["data"], [])
        self.assertNotIn("memory_fallback", json.dumps({"created": created, "listed": listed}))

    def test_draft_event_conversion_uses_taipei_time_and_idempotency_fields(self):
        event = main.draft_event_to_event_create(
            "f0bda093-41c6-43b9-b88a-d5966cf17f77",
            "draft-test",
            {
                "title": "開會",
                "date": "2026-10-23",
                "start_time": "15:00",
                "city": "高雄市",
                "district": "前鎮區",
                "location": "高雄市前鎮區",
            },
        )
        self.assertEqual(event.start_time, "2026-10-23T15:00:00+08:00")
        self.assertEqual(event.end_time, "2026-10-23T16:00:00+08:00")
        self.assertEqual(event.external_source, "chat_draft")
        self.assertEqual(event.external_event_id, "draft-test")

    def test_internal_chat_requires_key_and_marks_line_channel(self):
        client = TestClient(main.app)
        user_id = "f0bda093-41c6-43b9-b88a-d5966cf17f77"
        payload = {
            "user_id": user_id,
            "channel": "line",
            "contract_version": 2,
            "message": "明天下午三點去高雄前鎮區開會",
            "client_now": "2026-10-22T10:00:00+08:00",
        }
        with patch.object(main, "BACKEND_INTERNAL_KEY", "shared-test-key"):
            denied = client.post("/api/chat/internal", json=payload, headers={"X-Internal-Key": "wrong"})
            self.assertEqual(denied.status_code, 401)

            with patch.object(main, "persist_chat_turn", return_value=None) as persist:
                allowed = client.post(
                    "/api/chat/internal",
                    json=payload,
                    headers={"X-Internal-Key": "shared-test-key"},
                )
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["channel"], "line")
        self.assertEqual(allowed.json()["intent"], "CREATE_EVENT")
        self.assertEqual(persist.call_args.args[3], "line")

    def test_public_chat_cannot_spoof_line_channel(self):
        client = TestClient(main.app)
        payload = {
            "user_id": "test-user",
            "channel": "line",
            "contract_version": 2,
            "message": "明天下午三點去高雄前鎮區開會",
            "client_now": "2026-10-22T10:00:00+08:00",
        }
        with patch.object(main, "persist_chat_turn", return_value=None) as persist:
            response = client.post("/api/chat", json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["channel"], "app")
        self.assertEqual(persist.call_args.args[3], "app")

    def test_confirmed_line_draft_is_idempotent(self):
        user_id = "f0bda093-41c6-43b9-b88a-d5966cf17f77"
        existing_event = {
            "id": 99,
            "user_id": user_id,
            "title": "開會",
            "start_time": "2026-10-23T15:00:00+08:00",
            "end_time": "2026-10-23T16:00:00+08:00",
            "city": "高雄市",
            "district": "前鎮區",
            "location": "高雄市前鎮區",
            "external_source": "chat_draft",
            "external_event_id": "draft-repeat",
        }

        class FakeResult:
            data = [existing_event]

        class FakeQuery:
            def select(self, *_args, **_kwargs):
                return self

            def eq(self, *_args, **_kwargs):
                return self

            def limit(self, *_args, **_kwargs):
                return self

            def execute(self):
                return FakeResult()

        class FakeSupabase:
            def table(self, _name):
                return FakeQuery()

        body = {
            "user_id": user_id,
            "channel": "line",
            "draft_event": {
                "title": "開會",
                "date": "2026-10-23",
                "start_time": "15:00",
                "city": "高雄市",
                "district": "前鎮區",
                "location": "高雄市前鎮區",
            },
        }
        client = TestClient(main.app)
        with patch.object(main, "BACKEND_INTERNAL_KEY", "shared-test-key"), patch.object(
            main, "supabase", FakeSupabase()
        ), patch.object(main, "create_event", new=AsyncMock()) as create:
            response = client.post(
                "/api/chat/drafts/draft-repeat/confirm",
                json=body,
                headers={"X-Internal-Key": "shared-test-key"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["data"]["idempotent_replay"])
        self.assertEqual(response.json()["data"]["event"]["id"], 99)
        create.assert_not_awaited()

    def test_cwa_ssl_fallback_is_scoped_to_certificate_errors(self):
        self.assertIn("CERTIFICATE_VERIFY_FAILED", CWA_SSL_ERROR_MARKERS)
        self.assertIn("Missing Subject Key Identifier", CWA_SSL_ERROR_MARKERS)

    def test_api_smoke_chat_memory(self):
        client = TestClient(main.app)
        response = client.get("/api/chat/memory?user_id=test-user")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "error"])
        self.assertIn("data", body)

    def test_api_smoke_debug_status(self):
        client = TestClient(main.app)
        response = client.get("/api/debug/status")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "partial_success", "error"])
        self.assertIn("data", body)

    def test_api_smoke_sync_logs(self):
        client = TestClient(main.app)
        response = client.get("/api/sync-logs?limit=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "error"])
        self.assertIn("errors", body)

    def test_api_smoke_disaster_alerts(self):
        client = TestClient(main.app)
        response = client.get("/api/disaster-alerts?city=臺南市&limit=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "error"])
        self.assertIn("errors", body)

    def test_disaster_alerts_filter_by_affected_areas(self):
        calls = []

        class FakeResult:
            def __init__(self, data):
                self.data = data

        class FakeQuery:
            def select(self, *args, **kwargs):
                calls.append(("select", args, kwargs))
                return self

            def gte(self, *args, **kwargs):
                calls.append(("gte", args, kwargs))
                return self

            def order(self, *args, **kwargs):
                calls.append(("order", args, kwargs))
                return self

            def limit(self, *args, **kwargs):
                calls.append(("limit", args, kwargs))
                return self

            def eq(self, *args, **kwargs):
                calls.append(("eq", args, kwargs))
                raise AssertionError("city/district DB filters should not be used")

            def execute(self):
                return FakeResult([
                    {
                        "title": "臺南市大雨特報",
                        "severity": "medium",
                        "type": "rain",
                        "starts_at": "2026-09-17T10:00:00+08:00",
                        "expires_at": "2099-01-01T00:00:00+08:00",
                        "affected_areas": [{"city": "臺南市", "district": ""}],
                    },
                    {
                        "title": "臺北市強風特報",
                        "severity": "medium",
                        "type": "wind",
                        "starts_at": "2026-09-17T10:00:00+08:00",
                        "expires_at": "2099-01-01T00:00:00+08:00",
                        "affected_areas": [{"city": "臺北市", "district": ""}],
                    },
                ])

        class FakeSupabase:
            def table(self, table_name):
                self.table_name = table_name
                return FakeQuery()

        original_supabase = disaster_service.supabase
        try:
            disaster_service.supabase = FakeSupabase()
            result = disaster_service.get_active_disaster_alerts(city="臺南市", limit=10)
            self.assertEqual(result["status"], "success")
            self.assertEqual(len(result["data"]), 1)
            self.assertEqual(result["data"][0]["city"], "臺南市")
            ordered_columns = [call[1][0] for call in calls if call[0] == "order"]
            self.assertIn("starts_at", ordered_columns)
            self.assertNotIn("started_at", ordered_columns)
        finally:
            disaster_service.supabase = original_supabase

    def test_cwa_alert_normalizes_to_current_schema(self):
        payload = disaster_service.normalize_cwa_alert(
            "臺南市",
            {"info": {"phenomena": "大雨", "significance": "特報", "effectiveTime": "2026-09-17T10:00:00+08:00"}},
            {"locationName": "臺南市"},
        )
        self.assertIn("starts_at", payload)
        self.assertIn("affected_areas", payload)
        self.assertNotIn("started_at", payload)
        self.assertNotIn("city", payload)
        self.assertEqual(payload["affected_areas"][0]["city"], "臺南市")
        self.assertEqual(payload["alert_type"], "大雨特報")

    def test_typhoon_alert_type_is_stable_for_android_notifications(self):
        payload = disaster_service.normalize_cwa_alert(
            "臺南市",
            {
                "info": {
                    "phenomena": "海上陸上颱風",
                    "significance": "警報",
                    "description": "海上及陸上警戒區域",
                }
            },
            {"locationName": "臺南市"},
        )
        self.assertEqual(payload["alert_type"], "海上陸上颱風警報")
        self.assertIn("颱風", payload["alert_type"])

    def test_home_safety_vision_contract_uses_top_level_fields(self):
        client = TestClient(main.app)
        fake_result = {
            "score": 72,
            "safety_level": "WARNING",
            "risks": ["櫥櫃未固定"],
            "advice": "請將櫥櫃固定於牆面。",
        }
        with patch("main.call_gemini_vision", new=AsyncMock(return_value=fake_result)) as vision:
            response = client.post(
                "/api/home-safety/vision-check",
                json={
                    "mode": "earthquake_safety",
                    "image_base64": base64.b64encode(b"test-image").decode("ascii"),
                    "mime_type": "image/jpeg",
                },
            )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["score"], fake_result["score"])
        self.assertEqual(body["safety_level"], fake_result["safety_level"])
        self.assertEqual(body["risks"], fake_result["risks"])
        self.assertEqual(body["risk_items"][0]["finding"], "櫥櫃未固定")
        self.assertEqual(vision.await_args.kwargs["timeout_seconds"], 25.0)

    def test_home_safety_vision_failure_is_explicit_error(self):
        client = TestClient(main.app)
        failure = {
            "_vision_status": "error",
            "_vision_error_code": "http_404",
            "_vision_model": "invalid-model",
        }
        with patch("main.call_gemini_vision", new=AsyncMock(return_value=failure)):
            response = client.post(
                "/api/home-safety/vision-check",
                json={
                    "mode": "fire_safety",
                    "image_base64": base64.b64encode(b"test-image").decode("ascii"),
                    "mime_type": "image/jpeg",
                },
            )
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["error_code"], "http_404")
        self.assertEqual(body["risks"], [])
        self.assertEqual(body["risk_items"], [])

    def test_home_safety_advice_normalizes_lists_and_python_list_strings(self):
        fallback = "請人工確認。"
        self.assertEqual(
            main.normalize_home_safety_advice(["固定家具", "清空動線"], fallback),
            "固定家具；清空動線",
        )
        self.assertEqual(
            main.normalize_home_safety_advice("['檢查陽台', '關閉窗戶']", fallback),
            "檢查陽台；關閉窗戶",
        )

    def test_emergency_kit_vision_failure_is_not_saved(self):
        calls = []

        class FakeResult:
            data = []

        class FakeQuery:
            def select(self, *_args, **_kwargs):
                return self

            def eq(self, *_args, **_kwargs):
                return self

            def order(self, *_args, **_kwargs):
                return self

            def limit(self, *_args, **_kwargs):
                return self

            def execute(self):
                return FakeResult()

            def insert(self, *_args, **_kwargs):
                calls.append("insert")
                raise AssertionError("failed vision result must not be inserted")

        class FakeSupabase:
            def table(self, _table_name):
                return FakeQuery()

        failure = {
            "_vision_status": "error",
            "_vision_error_code": "timeout",
            "_vision_model": "gemini-3.5-flash-lite",
        }
        original_supabase = main.supabase
        try:
            main.supabase = FakeSupabase()
            client = TestClient(main.app)
            with patch("main.call_gemini_vision", new=AsyncMock(return_value=failure)) as vision:
                response = client.post(
                    "/api/emergency-kit/vision-check",
                    json={
                        "image_base64": base64.b64encode(b"test-image").decode("ascii"),
                        "mime_type": "image/jpeg",
                    },
                )
        finally:
            main.supabase = original_supabase

        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["data"]["missing_items"], [])
        self.assertEqual(body["data"]["error_code"], "timeout")
        self.assertEqual(calls, [])
        self.assertEqual(vision.await_args.kwargs["timeout_seconds"], 25.0)

    def test_emergency_kit_tea_cannot_count_as_drinking_water(self):
        result = main.normalize_emergency_kit_water_result({
            "detected_items": ["飲用水", "茉莉蜜茶", "手電筒"],
            "extra_items": [],
            "notes": "辨識到一瓶茶飲。",
        })
        self.assertNotIn("飲用水", result["detected_items"])
        self.assertNotIn("茉莉蜜茶", result["detected_items"])
        self.assertIn("茉莉蜜茶", result["extra_items"])
        self.assertIn("飲料不能取代飲用水", result["notes"])

    def test_emergency_kit_keeps_real_water_when_beverage_is_also_present(self):
        result = main.normalize_emergency_kit_water_result({
            "detected_items": ["瓶裝礦泉水", "運動飲料"],
            "extra_items": [],
            "notes": "",
        })
        self.assertIn("飲用水", result["detected_items"])
        self.assertIn("瓶裝礦泉水", result["detected_items"])
        self.assertNotIn("運動飲料", result["detected_items"])
        self.assertIn("運動飲料", result["extra_items"])
        self.assertIn("飲料不能取代飲用水", result["notes"])

    def test_gemini_vision_missing_key_returns_diagnostics(self):
        original_key = gemini_service.GEMINI_API_KEY
        try:
            gemini_service.GEMINI_API_KEY = ""
            result = asyncio.run(
                gemini_service.call_gemini_vision(b"image", "image/jpeg", "return JSON")
            )
        finally:
            gemini_service.GEMINI_API_KEY = original_key
        self.assertEqual(result["_vision_status"], "error")
        self.assertEqual(result["_vision_error_code"], "missing_api_key")

    def test_gemini_vision_retries_transient_503_once(self):
        calls = []

        class FakeResponse:
            def __init__(self, status_code, payload=None, text=""):
                self.status_code = status_code
                self._payload = payload or {}
                self.text = text

            def json(self):
                return self._payload

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def post(self, url, **_kwargs):
                calls.append(url)
                if len(calls) == 1:
                    return FakeResponse(503, text="temporarily unavailable")
                return FakeResponse(200, {
                    "candidates": [{"content": {"parts": [{"text": '{"score": 88}'}]}}]
                })

        with patch.object(gemini_service, "GEMINI_API_KEY", "test-key"), \
                patch("gemini_service.httpx.AsyncClient", return_value=FakeClient()), \
                patch("gemini_service.asyncio.sleep", new=AsyncMock()) as sleep_mock:
            result = asyncio.run(
                gemini_service.call_gemini_vision(b"image", "image/jpeg", "return JSON", 25)
            )

        self.assertEqual(result["_vision_status"], "success")
        self.assertEqual(result["score"], 88)
        self.assertEqual(len(result["_vision_attempts"]), 2)
        self.assertEqual(result["_vision_attempts"][0]["error_code"], "http_503")
        sleep_mock.assert_awaited_once()

    def test_gemini_vision_timeout_switches_to_fallback_model(self):
        calls = []

        class FakeResponse:
            status_code = 200
            text = ""

            def json(self):
                return {"candidates": [{"content": {"parts": [{"text": '{"score": 77}'}]}}]}

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def post(self, url, **_kwargs):
                calls.append(url)
                if len(calls) == 1:
                    raise gemini_service.httpx.ReadTimeout("timed out")
                return FakeResponse()

        with patch.dict(
            "os.environ",
            {
                "GEMINI_VISION_MODEL": "gemini-3.5-flash-lite",
                "GEMINI_VISION_FALLBACK_MODEL": "gemini-3.5-flash",
            },
        ), patch.object(gemini_service, "GEMINI_API_KEY", "test-key"), \
                patch("gemini_service.httpx.AsyncClient", return_value=FakeClient()):
            result = asyncio.run(
                gemini_service.call_gemini_vision(b"image", "image/jpeg", "return JSON", 25)
            )

        self.assertEqual(result["_vision_status"], "success")
        self.assertEqual(result["_vision_model"], "gemini-3.5-flash")
        self.assertIn("gemini-3.5-flash-lite", calls[0])
        self.assertIn("gemini-3.5-flash", calls[1])

    def test_emergency_kit_scan_history_never_lists_all_users(self):
        client = TestClient(main.app)
        response = client.get("/api/emergency-kit/scans")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "error")
        self.assertEqual(response.json()["errors"][0]["code"], "missing_user_id")

    def test_emergency_kit_scan_delete_requires_user(self):
        client = TestClient(main.app)
        response = client.delete("/api/emergency-kit/scans/1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "error")
        self.assertEqual(response.json()["errors"][0]["code"], "missing_user_id")

    def test_guidelines_unknown_activity_returns_not_found(self):
        client = TestClient(main.app)
        response = client.get("/api/guidelines?activity=indoor&disaster=earthquake")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "not_found")
        self.assertIsNone(body["data"])
        self.assertEqual(body["message"], "查無資料")

    def test_nearby_shelters_uses_database_rpc(self):
        calls = []

        class FakeResult:
            data = [{
                "id": 1,
                "name": "測試收容所",
                "city": "臺南市",
                "district": "東區",
                "address": "測試路 1 號",
                "lat": 22.99,
                "lng": 120.22,
                "capacity": 100,
                "shelter_type": "school",
                "distance_km": 1.2,
            }]

        class FakeRpc:
            def execute(self):
                return FakeResult()

        class FakeSupabase:
            def rpc(self, name, params):
                calls.append((name, params))
                return FakeRpc()

        original_supabase = main.supabase
        try:
            main.supabase = FakeSupabase()
            client = TestClient(main.app)
            response = client.get("/api/shelters/nearby?lat=22.99&lng=120.22&limit=3&max_km=20")
        finally:
            main.supabase = original_supabase

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["source"], "supabase_rpc")
        self.assertEqual(calls[0][0], "shelters_nearby")
        self.assertEqual(calls[0][1]["p_limit"], 3)
        self.assertEqual(calls[0][1]["p_max_km"], 20.0)

    def test_api_smoke_area_status(self):
        client = TestClient(main.app)
        response = client.get("/api/area/status?city=臺南市&district=東區")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "error"])
        self.assertIn("data", body)
        if body["status"] == "success":
            self.assertIn("traffic_risk", body["data"])
            self.assertIn("booking_links", body["data"])

    def test_api_smoke_watch_areas(self):
        client = TestClient(main.app)
        response = client.get("/api/watch-areas?user_id=test-user&limit=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "error"])
        self.assertIn("errors", body)

    def test_api_smoke_watch_area_statuses(self):
        client = TestClient(main.app)
        response = client.get("/api/watch-areas/status?user_id=test-user&limit=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "partial_success", "error"])
        self.assertIn("errors", body)

    def test_api_smoke_area_alert_notifications(self):
        client = TestClient(main.app)
        response = client.get("/api/area-alert-notifications?user_id=test-user&limit=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "error"])
        self.assertIn("errors", body)

    def test_api_smoke_notifications_summary(self):
        client = TestClient(main.app)
        response = client.get("/api/notifications/summary?user_id=test-user")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "partial_success"])
        self.assertIn("data", body)
        self.assertIn("latest", body["data"])

    def test_api_smoke_cleanup_disaster_alerts(self):
        client = TestClient(main.app)
        response = client.post("/api/cron/cleanup-disaster-alerts")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "error"])
        self.assertIn("errors", body)

    def test_api_smoke_monitor_watch_areas(self):
        client = TestClient(main.app)
        response = client.post("/api/cron/monitor-watch-areas?limit=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "partial_success", "error", "processing"])
        self.assertIn("errors", body)

    def test_api_smoke_disaster_pipeline(self):
        client = TestClient(main.app)
        response = client.post("/api/cron/disaster-pipeline?watch_area_limit=1&hours_ahead=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(body["status"], ["success", "partial_success", "error", "processing"])
        self.assertIn("errors", body)

    def test_api_smoke_events_query(self):
        client = TestClient(main.app)
        response = client.get("/api/events?limit=1")
        self.assertEqual(response.status_code, 200)
        self.assertIn(response.json()["status"], ["success", "error"])

    def test_api_smoke_vision_invalid_base64(self):
        client = TestClient(main.app)
        response = client.post(
            "/api/emergency-kit/vision-check",
            json={"image_base64": "not-base64", "mime_type": "image/jpeg"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["source"], "validation")

    def test_auth_contract_endpoint(self):
        client = TestClient(main.app)
        response = client.get("/api/auth/contract")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["data"]["unauthorized_response"]["http_status"], 401)
        self.assertIn("POST /api/chat", body["data"]["always_protected"])
        self.assertIn("POST /api/events", body["data"]["always_protected"])
        self.assertIn("POST /api/chat", body["data"]["protected_when_auth_required"])
        self.assertIn("POST /api/chat/memory/reset", body["data"]["protected_when_auth_required"])
        self.assertIn("PATCH /api/events/{event_id}", body["data"]["protected_when_auth_required"])
        self.assertIn("POST /api/home-safety/vision-check", body["data"]["protected_when_auth_required"])
        self.assertIn("DELETE /api/emergency-kit/scans/{scan_id}", body["data"]["protected_when_auth_required"])

    def test_supabase_jwt_uses_sub_as_user_id(self):
        original_secret = auth.SUPABASE_JWT_SECRET
        try:
            auth.SUPABASE_JWT_SECRET = "test-secret"
            claims = auth.verify_supabase_jwt(make_test_jwt("jwt-user"))
            context = auth.AuthContext(user_id=claims["sub"], claims=claims, authenticated=True)
            self.assertEqual(auth.resolve_user_id(context, "body-user"), "jwt-user")
        finally:
            auth.SUPABASE_JWT_SECRET = original_secret

    def test_anonymous_supabase_claims_require_only_sub(self):
        claims = {
            "sub": "anonymous-user-id",
            "is_anonymous": True,
            "role": "authenticated",
            "exp": int(time.time()) + 300,
        }
        validated = auth.validate_claims(claims)
        context = auth.AuthContext(user_id=validated["sub"], claims=validated, authenticated=True)
        self.assertEqual(auth.resolve_user_id(context, "untrusted-body-user"), "anonymous-user-id")
        self.assertNotIn("email", validated)

    def test_supabase_es256_jwt_uses_jwks(self):
        original_cache = dict(auth.JWKS_CACHE)
        try:
            private_key = ec.generate_private_key(ec.SECP256R1())
            auth.JWKS_CACHE["keys"] = [public_key_to_jwk(private_key, kid="es-test")]
            auth.JWKS_CACHE["fetched_at"] = int(time.time())
            claims = auth.verify_supabase_jwt(make_test_es256_jwt("es-user", private_key, kid="es-test"))
            context = auth.AuthContext(user_id=claims["sub"], claims=claims, authenticated=True)
            self.assertEqual(auth.resolve_user_id(context, "body-user"), "es-user")
        finally:
            auth.JWKS_CACHE.clear()
            auth.JWKS_CACHE.update(original_cache)

    def test_auth_required_rejects_missing_token(self):
        original_required = auth.AUTH_REQUIRED
        try:
            auth.AUTH_REQUIRED = True
            client = TestClient(main.app)
            response = client.get("/api/chat/history?user_id=test-user&limit=1")
            self.assertEqual(response.status_code, 401)
            body = response.json()
            self.assertEqual(body["detail"]["status"], "error")
            self.assertEqual(body["detail"]["errors"][0]["code"], "missing_token")
        finally:
            auth.AUTH_REQUIRED = original_required

    def test_core_write_routes_require_auth_even_when_global_flag_is_off(self):
        original_required = auth.AUTH_REQUIRED
        try:
            auth.AUTH_REQUIRED = False
            required_auth = auth.get_required_auth_context(None)
            with self.assertRaises(HTTPException) as raised:
                required_auth.send(None)
            required_auth.close()
            self.assertEqual(raised.exception.status_code, 401)
            self.assertEqual(raised.exception.detail["errors"][0]["code"], "missing_token")

            protected = {
                ("/api/chat", "POST"),
                ("/api/chat/memory/reset", "POST"),
                ("/api/events", "POST"),
                ("/api/events/{event_id}", "PATCH"),
                ("/api/events/{event_id}", "PUT"),
                ("/api/events/{event_id}", "DELETE"),
                ("/api/events/weather-alerts/{alert_id}/read", "PATCH"),
            }
            for path, method in protected:
                route = next(
                    item for item in main.app.routes
                    if getattr(item, "path", None) == path and method in getattr(item, "methods", set())
                )
                dependencies = {dependency.call for dependency in route.dependant.dependencies}
                self.assertIn(main.get_required_auth_context, dependencies, f"{method} {path}")
        finally:
            auth.AUTH_REQUIRED = original_required

    def test_invalid_bearer_token_returns_401(self):
        original_secret = auth.SUPABASE_JWT_SECRET
        try:
            auth.SUPABASE_JWT_SECRET = "test-secret"
            client = TestClient(main.app)
            response = client.get("/api/chat/history?user_id=test-user&limit=1", headers={"Authorization": "Bearer invalid"})
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["detail"]["source"], "auth")
        finally:
            auth.SUPABASE_JWT_SECRET = original_secret

    def test_chat_memory_reset_requires_auth_when_enabled(self):
        original_required = auth.AUTH_REQUIRED
        try:
            auth.AUTH_REQUIRED = True
            client = TestClient(main.app)
            response = client.post("/api/chat/memory/reset?user_id=test-user")
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["detail"]["errors"][0]["code"], "missing_token")
        finally:
            auth.AUTH_REQUIRED = original_required

    def test_gemini_cached_fallback_reports_missing_key(self):
        original_key = gemini_service.GEMINI_API_KEY
        try:
            gemini_service.GEMINI_API_KEY = ""
            response = asyncio.run(
                gemini_service.call_gemini_json_cached(
                    "請回 JSON",
                    {"risk_summary": "fallback", "recommended_action": "fallback"},
                    "unit_test",
                    "missing-key",
                    {"case": "missing-key"},
                )
            )
            self.assertEqual(response["suggestion_source"], "local_rules")
            self.assertFalse(response["gemini_configured"])
            self.assertFalse(response["gemini_attempted"])
            self.assertFalse(response["gemini_response_valid"])
            self.assertEqual(response["gemini_error"], "missing_api_key")
        finally:
            gemini_service.GEMINI_API_KEY = original_key

    def test_event_risk_uses_current_weather_not_full_json_keywords(self):
        class FakeResult:
            def __init__(self, data):
                self.data = data

        class FakeQuery:
            def __init__(self, table_name):
                self.table_name = table_name

            def select(self, *_args, **_kwargs):
                return self

            def eq(self, *_args, **_kwargs):
                return self

            def execute(self):
                if self.table_name == "weather_cache":
                    return FakeResult([
                        {
                            "weather_data": {
                                "current": {"description": "晴", "pop": 0, "wind_ms": 1, "app_temp": 28, "wbgt": 0},
                                "forecast": [{"description": "大雨強風", "pop": 90}],
                            }
                        }
                    ])
                return FakeResult([])

        class FakeSupabase:
            def table(self, table_name):
                return FakeQuery(table_name)

        async def fake_ai(prompt, fallback, prompt_type, cache_subject, context):
            return {**fallback, "suggestion_source": "local_rules", "cache_hit": False}

        async def fake_traffic(_weather, _transport):
            return {"tdx_status": "not_configured", "tdx_message": ""}

        original_supabase = event_service.supabase
        original_alerts = event_service.get_active_disaster_alerts
        original_ai = event_service.call_gemini_json_cached
        original_traffic = event_service.build_traffic_risk_async
        try:
            event_service.supabase = FakeSupabase()
            event_service.get_active_disaster_alerts = lambda *_args, **_kwargs: {"status": "success", "data": []}
            event_service.call_gemini_json_cached = fake_ai
            event_service.build_traffic_risk_async = fake_traffic
            result = asyncio.run(
                event_service.build_event_risk(
                    main.EventRiskCheckRequest(
                        title="臺東室內會議",
                        city="臺東縣",
                        district="臺東市",
                        location="臺東縣臺東市",
                        activity="開會",
                    )
                )
            )
            self.assertEqual(result["risk_level"], "low")
            self.assertNotIn("heavy_rain", result["risk_tags"])
            self.assertNotIn("strong_wind", result["risk_tags"])
        finally:
            event_service.supabase = original_supabase
            event_service.get_active_disaster_alerts = original_alerts
            event_service.call_gemini_json_cached = original_ai
            event_service.build_traffic_risk_async = original_traffic

    def test_weather_suggestion_uses_gemini_when_available(self):
        async def fake_ai(prompt, fallback, prompt_type, cache_subject, context):
            return {
                "suggestion": "Gemini 建議改成室內備案。",
                "suggestion_source": "gemini",
                "gemini_configured": True,
                "gemini_attempted": True,
                "gemini_response_valid": True,
                "gemini_error": "",
                "cache_hit": False,
            }

        original_ai = main.call_gemini_json_cached
        try:
            main.call_gemini_json_cached = fake_ai
            client = TestClient(main.app)
            response = client.post(
                "/api/weather/suggestion",
                json={
                    "city": "臺南市",
                    "district": "東區",
                    "message": "下午要打球",
                    "weather_data": {"current": {"description": "晴", "pop": 0, "app_temp": 31}},
                },
            )
            self.assertEqual(response.status_code, 200)
            data = response.json()["data"]
            self.assertEqual(data["suggestion_source"], "gemini")
            self.assertTrue(data["gemini_used"])
            self.assertEqual(data["suggestion"], "Gemini 建議改成室內備案。")
        finally:
            main.call_gemini_json_cached = original_ai

    def test_update_event_writes_user_fields_before_background_risk_refresh(self):
        series_id = "f0bda093-41c6-43b9-b88a-d5966cf17f77"
        stored_event = {
            "id": "215",
            "user_id": "jwt-user",
            "title": "原標題",
            "start_time": "2026-09-18T10:00:00+08:00",
            "end_time": "2026-09-18T11:00:00+08:00",
            "city": "臺北市",
            "district": "大安區",
            "location": "臺北市大安區",
            "has_weather_risk": False,
            "ai_suggestion": "",
            "series_id": series_id,
            "series_rule": "WEEKLY;I=1;D=3",
        }
        attempted_updates = []

        class FakeResult:
            def __init__(self, data):
                self.data = data

        class FakeQuery:
            def __init__(self, action, payload=None):
                self.action = action
                self.payload = payload or {}

            def select(self, *_args, **_kwargs):
                return self

            def update(self, payload):
                return FakeQuery("update", payload)

            def eq(self, *_args, **_kwargs):
                return self

            def limit(self, *_args, **_kwargs):
                return self

            def execute(self):
                if self.action == "select":
                    return FakeResult([stored_event])
                attempted_updates.append(dict(self.payload))
                if "risk_level" in self.payload:
                    raise Exception("{'message': 'column \"risk_level\" does not exist', 'code': '42703'}")
                stored_event.update(self.payload)
                return FakeResult([stored_event])

        class FakeSupabase:
            def table(self, _table_name):
                return FakeQuery("select")

        original_supabase = main.supabase
        try:
            main.supabase = FakeSupabase()
            background_tasks = main.BackgroundTasks()
            request = main.EventUpdate.model_validate({
                "title": "新標題", "city": "高雄市", "district": "鹽埕區", "location": "高雄市鹽埕區",
                "series_id": None, "series_rule": "",
            })
            call = main.patch_event(
                "215", request, background_tasks, auth.AuthContext(user_id="jwt-user", authenticated=True),
            )
            with self.assertRaises(StopIteration) as completed:
                call.send(None)
            response = completed.exception.value
            self.assertEqual(response["status"], "success")
            self.assertEqual(len(attempted_updates), 1)
            self.assertNotIn("risk_level", attempted_updates[0])
            for key, value in {"series_id": series_id, "series_rule": "WEEKLY;I=1;D=3"}.items():
                self.assertNotIn(key, attempted_updates[0])
                self.assertEqual(stored_event[key], value)
                self.assertEqual(response["data"][key], value)
            self.assertEqual(stored_event["title"], "新標題")
            self.assertEqual(stored_event["city"], "高雄市")
            self.assertEqual(stored_event["district"], "鹽埕區")
            self.assertNotEqual(stored_event["district"], "中正區")
            self.assertEqual(len(background_tasks.tasks), 1)
        finally:
            main.supabase = original_supabase

    def test_update_event_failure_does_not_partially_mutate_event(self):
        stored_event = {
            "id": "atomic-test",
            "user_id": "jwt-user",
            "title": "原標題",
            "city": "臺北市",
            "district": "大安區",
            "location": "臺北市大安區",
        }

        class FakeResult:
            def __init__(self, data):
                self.data = data

        class FakeQuery:
            def __init__(self, action="select", payload=None):
                self.action = action
                self.payload = payload or {}

            def select(self, *_args, **_kwargs):
                return self

            def update(self, payload):
                return FakeQuery("update", payload)

            def eq(self, *_args, **_kwargs):
                return self

            def limit(self, *_args, **_kwargs):
                return self

            def execute(self):
                if self.action == "select":
                    return FakeResult([dict(stored_event)])
                raise Exception("simulated atomic database failure")

        class FakeSupabase:
            def table(self, _table_name):
                return FakeQuery()

        original_supabase = main.supabase
        try:
            main.supabase = FakeSupabase()
            response = asyncio.run(
                main.update_event_by_id(
                    "atomic-test",
                    main.EventUpdate(title="新標題", city="高雄市", district="鹽埕區"),
                    auth.AuthContext(user_id="jwt-user", authenticated=True),
                )
            )
            self.assertEqual(response["status"], "error")
            self.assertEqual(stored_event["title"], "原標題")
            self.assertEqual(stored_event["city"], "臺北市")
            self.assertEqual(stored_event["district"], "大安區")
        finally:
            main.supabase = original_supabase

    def test_update_event_empty_city_and_district_clear_location(self):
        stored_event = {
            "id": "clear-location",
            "user_id": "jwt-user",
            "title": "辦護照",
            "start_time": "2026-11-03T00:00:01+08:00",
            "end_time": "2026-11-03T23:59:01+08:00",
            "city": "臺南市",
            "district": "東區",
            "location": "臺南市東區",
            "description": "[提醒:300][時間:無]攜帶證件",
        }

        class FakeResult:
            def __init__(self, data):
                self.data = data

        class FakeQuery:
            def __init__(self, action="select", payload=None):
                self.action = action
                self.payload = payload or {}

            def select(self, *_args, **_kwargs):
                return self

            def update(self, payload):
                return FakeQuery("update", payload)

            def eq(self, *_args, **_kwargs):
                return self

            def limit(self, *_args, **_kwargs):
                return self

            def execute(self):
                if self.action == "select":
                    return FakeResult([dict(stored_event)])
                stored_event.update(self.payload)
                return FakeResult([dict(stored_event)])

        class FakeSupabase:
            def table(self, _table_name):
                return FakeQuery()

        original_supabase = main.supabase
        try:
            main.supabase = FakeSupabase()
            background_tasks = main.BackgroundTasks()
            coroutine = main.update_event_by_id(
                "clear-location",
                main.EventUpdate(city="", district=""),
                auth.AuthContext(user_id="jwt-user", authenticated=True),
                background_tasks,
            )
            with self.assertRaises(StopIteration) as completed:
                coroutine.send(None)
            response = completed.exception.value
            self.assertEqual(response["status"], "success")
            self.assertEqual(stored_event["city"], "")
            self.assertEqual(stored_event["district"], "")
            self.assertEqual(stored_event["location"], "")
            self.assertEqual(stored_event["start_time"], "2026-11-03T00:00:01+08:00")
            self.assertEqual(stored_event["description"], "[提醒:300][時間:無]攜帶證件")
            self.assertEqual(len(background_tasks.tasks), 0)

            stored_event.update({"city": "臺南市", "district": "東區", "location": "臺南市東區"})
            explicit_background_tasks = main.BackgroundTasks()
            explicit_coroutine = main.update_event_by_id(
                "clear-location",
                main.EventUpdate(city="", district="", location=""),
                auth.AuthContext(user_id="jwt-user", authenticated=True),
                explicit_background_tasks,
            )
            with self.assertRaises(StopIteration) as explicit_completed:
                explicit_coroutine.send(None)
            explicit_response = explicit_completed.exception.value
            self.assertEqual(explicit_response["status"], "success")
            self.assertEqual((stored_event["city"], stored_event["district"], stored_event["location"]), ("", "", ""))
            self.assertEqual(len(explicit_background_tasks.tasks), 0)
        finally:
            main.supabase = original_supabase

    def test_all_day_chat_draft_converts_to_full_day_event(self):
        event = main.draft_event_to_event_create(
            "00000000-0000-0000-0000-000000000001",
            "draft-all-day",
            {
                "title": "辦護照",
                "date": "2026-11-03",
                "start_time": None,
                "end_time": None,
                "all_day": True,
                "city": "臺南市",
                "district": "中西區",
                "location": "臺南市中西區",
            },
        )

        self.assertEqual(event.start_time, "2026-11-03T00:00:00+08:00")
        self.assertEqual(event.end_time, "2026-11-03T23:59:00+08:00")

    def test_reminder_chat_draft_can_be_confirmed_without_location(self):
        event = main.draft_event_to_event_create(
            "00000000-0000-0000-0000-000000000001",
            "draft-reminder",
            {
                "title": "準備期中考",
                "date": "2026-11-03",
                "start_time": "13:00",
                "end_time": None,
                "all_day": False,
                "is_reminder": True,
                "city": None,
                "district": None,
                "location": None,
            },
        )

        self.assertEqual(event.start_time, "2026-11-03T13:00:00+08:00")
        self.assertEqual(event.end_time, "2026-11-03T14:00:00+08:00")
        self.assertIsNone(event.location)


if __name__ == "__main__":
    unittest.main()
