import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main
from chat_contract_v2 import build_chat_v2_response, extract_location_entities, validate_chat_v2_response
from gemini_service import _sanitize_general_chat_reply


ROOT = Path(__file__).resolve().parents[1]
SUITE = json.loads((ROOT / "docs" / "intent_test_cases.json").read_text(encoding="utf-8"))


def run_immediate(coroutine):
    try:
        coroutine.send(None)
    except StopIteration as completed:
        return completed.value
    raise AssertionError("chat coroutine unexpectedly suspended; mock external I/O in this test")


def partial_diff(expected, actual, path=""):
    errors = []
    for key, wanted in expected.items():
        if key.startswith("_"):
            continue
        if key == "missing_fields_include":
            missing = [item for item in wanted if item not in (actual.get("missing_fields") or [])]
            if missing:
                errors.append(f"missing_fields lacks {missing}")
            continue
        if key == "intent_in":
            if actual.get("intent") not in wanted:
                errors.append(f"intent {actual.get('intent')!r} not in {wanted!r}")
            continue
        if key == "draft_event_absent":
            draft = actual.get("draft_event") or {}
            filled = {field: draft.get(field) for field in wanted if draft.get(field) not in (None, "")}
            if filled:
                errors.append(f"draft_event unexpectedly filled {filled}")
            continue
        got = actual.get(key)
        here = f"{path}.{key}" if path else key
        if isinstance(wanted, dict):
            if not isinstance(got, dict):
                errors.append(f"{here} is not an object")
            else:
                errors.extend(partial_diff(wanted, got, here))
        elif isinstance(wanted, str) and isinstance(got, str):
            if wanted.replace("台", "臺") != got.replace("台", "臺"):
                errors.append(f"{here}: expected {wanted!r}, got {got!r}")
        elif wanted != got:
            errors.append(f"{here}: expected {wanted!r}, got {got!r}")
    return errors


class ChatContractV2Tests(unittest.TestCase):
    def setUp(self):
        main.app.dependency_overrides[main.get_required_auth_context] = lambda: main.AuthContext(
            user_id="test-user",
            claims={"sub": "test-user"},
            authenticated=True,
        )

    def tearDown(self):
        main.app.dependency_overrides.pop(main.get_required_auth_context, None)

    def payload_for(self, case):
        return {
            "user_id": "test-user",
            "contract_version": 2,
            "message": case["input"],
            "client_now": case.get("client_now", SUITE["client_now"]),
            "current_location": SUITE["current_location"],
            "intent_hint": case.get("intent_hint"),
            "draft_id": "draft-test",
            "draft_event": case.get("draft_event"),
        }

    def process_chat(self, payload):
        request = main.ChatRequest(**payload)
        response = main.Response()
        background_tasks = main.BackgroundTasks()
        auth = main.AuthContext(
            user_id="test-user",
            claims={"sub": "test-user"},
            authenticated=True,
        )
        result = run_immediate(main._process_chat_command(request, background_tasks, response, auth, "app"))
        return main.ChatCommandResponse(**result).model_dump()

    def test_all_golden_intent_cases(self):
        failures = []
        for case in SUITE["cases"]:
            result = build_chat_v2_response(self.payload_for(case))
            errors = partial_diff(case["expect"], result)
            if not result.get("reply") and result.get("intent") not in {"QUERY_EVENT", "QUERY_WEATHER", "EVENT_WEATHER"}:
                errors.append("reply is empty")
            if bool(result.get("needs_clarification")) != bool(result.get("missing_fields")):
                errors.append("clarification fields are inconsistent")
            if errors:
                failures.append(f"{case['id']}: {errors}")
        self.assertFalse(failures, "\n".join(failures))

    def test_v2_endpoint_bypasses_legacy_mutating_flow(self):
        with patch.object(main, "persist_chat_turn", return_value=None):
            body = self.process_chat(self.payload_for(SUITE["cases"][0]))
        self.assertEqual(body["intent"], "CREATE_EVENT")
        self.assertIsNone(body["event_id"])
        self.assertIsNone(body["event_created"])

    def test_p0_draft_mode_does_not_call_legacy_create_flow(self):
        payload = self.payload_for(SUITE["cases"][0])
        payload.pop("contract_version")
        payload["draft_mode"] = True
        with patch.object(main, "persist_chat_turn", return_value=None):
            body = self.process_chat(payload)
        self.assertEqual(body["action_type"], "CREATE_EVENT")
        self.assertIsNone(body["event_id"])
        self.assertIsNone(body["event_created"])
        self.assertIn("確認後", body["reply"])

    def test_v2_requires_client_now_instead_of_using_server_clock(self):
        payload = self.payload_for(SUITE["cases"][0])
        payload.pop("client_now")
        body = self.process_chat(payload)
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["contract_version"], 2)
        self.assertNotIn("client_now", body["reply"])

    def test_v2_keeps_original_location_and_handles_unlisted_activity(self):
        payload = self.payload_for({"input": "明天下午三點台南看電影"})
        result = build_chat_v2_response(payload)
        self.assertEqual(result["intent"], "CREATE_EVENT")
        self.assertEqual(result["draft_event"]["title"], "看電影")
        self.assertEqual(result["draft_event"]["city"], "臺南市")
        self.assertEqual(result["draft_event"]["location"], "台南")

    def test_typhoon_knowledge_explains_warning_thresholds(self):
        payload = self.payload_for({"input": "颱風警報怎麼分？"})
        result = build_chat_v2_response(payload)
        self.assertEqual(result["intent"], "DISASTER_INFO")
        self.assertIn("24 小時", result["reply"])
        self.assertIn("18 小時", result["reply"])
        self.assertIn("七級風暴風", result["reply"])

    def test_p0_delete_only_reads_target_and_never_calls_legacy_flow(self):
        payload = {
            "user_id": "test-user",
            "message": "刪掉明天的開會",
            "draft_mode": True,
            "client_now": SUITE["client_now"],
        }
        matched = {"id": 123, "title": "開會", "start_time": "2026-09-24T15:00:00+08:00"}
        with patch.object(main, "find_event_for_draft", return_value=matched), patch.object(
            main, "persist_chat_turn", return_value=None
        ):
            body = self.process_chat(payload)
        self.assertEqual(body["action_type"], "DELETE_EVENT")
        self.assertEqual(body["event_id_to_delete"], "123")
        self.assertIn("確認後", body["reply"])

    def test_p0_update_returns_requested_change_without_writing(self):
        payload = {
            "user_id": "test-user",
            "message": "把明天開會改成下午四點",
            "draft_mode": True,
            "client_now": SUITE["client_now"],
        }
        matched = {"id": 456, "title": "開會", "start_time": "2026-09-24T15:00:00+08:00"}
        with patch.object(main, "find_event_for_draft", return_value=matched), patch.object(
            main, "persist_chat_turn", return_value=None
        ):
            body = self.process_chat(payload)
        self.assertEqual(body["action_type"], "UPDATE_EVENT")
        self.assertEqual(body["event_id"], "456")
        self.assertIn("16:00:00+08:00", body["event_start"])
        self.assertIn("確認後", body["reply"])

    def test_unversioned_chat_contract_is_retired(self):
        body = self.process_chat({"user_id": "test-user", "message": "明天下午三點去台南開會"})
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["action_type"], "NONE")
        self.assertIsNone(body["event_id"])
        self.assertIn("contract_version: 2", body["reply"])

    def test_general_chat_uses_gemini_and_custom_assistant_name(self):
        payload = {
            "user_id": "test-user",
            "message": "我今天心情有點累",
            "assistant_name": "晴晴",
            "contract_version": 2,
            "client_now": SUITE["client_now"],
        }
        async def successful_reply(*_args, **_kwargs):
            main.set_timing("gemini_status", "ok")
            return "我是晴晴。辛苦了，今天可以先讓自己喘口氣。"

        with patch.object(main, "get_chat_history", return_value={"status": "success", "data": []}), patch.object(
            main,
            "generate_general_chat_reply",
            new=AsyncMock(side_effect=successful_reply),
        ) as generate_reply, patch.object(main, "persist_chat_turn", return_value=None):
            body = self.process_chat(payload)

        self.assertEqual(body["intent"], "GENERAL_CHAT")
        self.assertEqual(body["assistant_name"], "晴晴")
        self.assertIn("晴晴", body["reply"])
        self.assertFalse(body["ai_failed"])
        generate_reply.assert_awaited_once()

    def test_general_chat_ai_failure_is_explicit_and_has_no_fake_reply(self):
        body = main.apply_general_chat_result(
            {"intent": "GENERAL_CHAT", "reply": "原始回覆"},
            "我是小藍。AI 暫時忙不過來。",
            "timeout",
        )
        self.assertEqual(body["gemini_status"], "timeout")
        self.assertTrue(body["ai_failed"])
        self.assertEqual(body["reply"], "AI 暫時忙不過來，請稍後再試。")

    def test_cancel_general_chat_stays_deterministic_without_gemini(self):
        payload = {
            "user_id": "test-user",
            "message": "不用了",
            "assistant_name": "阿晴",
            "contract_version": 2,
            "client_now": SUITE["client_now"],
        }
        with patch.object(main, "generate_general_chat_reply", new=AsyncMock()) as generate_reply, patch.object(
            main, "persist_chat_turn", return_value=None
        ):
            body = self.process_chat(payload)

        self.assertEqual(body["reply"], "好的，這次不建立草稿。")
        self.assertEqual(body["assistant_name"], "阿晴")
        generate_reply.assert_not_awaited()

    def test_date_only_follow_up_completes_existing_create_draft(self):
        first = self.payload_for({"input": "我下午兩點要去台北吃冰"})
        first_result = build_chat_v2_response(first)
        self.assertEqual(first_result["intent"], "CREATE_EVENT")
        self.assertEqual(first_result["draft_event"]["date"], "2026-09-23")
        self.assertTrue(first_result["draft_id"].startswith("draft-"))
        self.assertEqual(first_result["draft_event"]["title"], "吃冰")

        follow_up = self.payload_for({"input": "10/4"})
        follow_up.update({
            "intent_hint": "CREATE_EVENT",
            "draft_id": first_result["draft_id"],
            "draft_event": first_result["draft_event"],
        })
        second_result = build_chat_v2_response(follow_up)
        self.assertEqual(second_result["intent"], "CREATE_EVENT")
        self.assertEqual(second_result["draft_id"], first_result["draft_id"])
        self.assertEqual(second_result["draft_event"]["date"], "2026-10-04")
        self.assertEqual(second_result["draft_event"]["title"], "吃冰")
        self.assertFalse(second_result["needs_clarification"])

    def test_create_without_time_becomes_all_day_and_defaults_to_today(self):
        payload = self.payload_for({"input": "幫我新增台南辦護照的行程"})
        result = build_chat_v2_response(payload)

        self.assertEqual(result["intent"], "CREATE_EVENT")
        self.assertFalse(result["needs_clarification"])
        self.assertEqual(result["missing_fields"], [])
        self.assertEqual(result["draft_event"]["date"], "2026-09-23")
        self.assertTrue(result["draft_event"]["all_day"])
        self.assertIsNone(result["draft_event"]["start_time"])
        self.assertIsNone(result["draft_event"]["end_time"])

    def test_ambiguous_clock_time_uses_line_convention(self):
        payload = self.payload_for({"input": "明天三點去台南辦護照"})
        result = build_chat_v2_response(payload)

        self.assertFalse(result["needs_clarification"])
        self.assertEqual(result["draft_event"]["start_time"], "15:00")
        self.assertFalse(result["draft_event"]["all_day"])
        self.assertTrue(result["time_guessed"])

        today = build_chat_v2_response({
            "message": "兩點四十五分開會", "contract_version": 2,
            "client_now": "2026-11-23T14:41:00+08:00",
        })
        self.assertEqual(today["draft_event"]["start_time"], "14:45")
        self.assertTrue(today["time_guessed"])

        passed = build_chat_v2_response({
            "message": "三點開會", "contract_version": 2,
            "client_now": "2026-11-23T18:10:00+08:00",
        })
        self.assertIn("start_time", passed["missing_fields"])
        self.assertIn("已經過了", passed["reply"])
        self.assertFalse(passed["time_guessed"])

        explicit = build_chat_v2_response({
            "message": "明天下午三點開會", "contract_version": 2,
            "client_now": "2026-11-23T14:41:00+08:00",
        })
        self.assertFalse(explicit["time_guessed"])

    def test_existing_event_location_statement_is_update(self):
        messages = [
            "幫我記錄一下明天吃飯的行程是在台南市中西區",
            "把明天吃飯改在台南市中西區",
            "明天吃飯地點是台南市中西區",
        ]
        for message in messages:
            with self.subTest(message=message):
                result = build_chat_v2_response({
                    "message": message,
                    "contract_version": 2,
                    "client_now": "2026-11-24T10:00:00+08:00",
                })
                self.assertEqual(result["intent"], "UPDATE_EVENT")
                self.assertEqual(result["event_filter"]["date"], "2026-11-25")
                self.assertEqual(result["event_filter"]["title_keyword"], "吃飯")
                self.assertEqual(result["changes"]["city"], "臺南市")
                self.assertEqual(result["changes"]["district"], "中西區")
                self.assertEqual(result["changes"]["location"], "台南市中西區")

    def test_location_update_resolves_unique_persisted_event_id(self):
        result = build_chat_v2_response({
            "message": "明天吃飯地點是台南市中西區",
            "contract_version": 2,
            "client_now": "2026-11-24T10:00:00+08:00",
        })
        events = [{
            "id": 77,
            "title": "吃飯",
            "start_time": "2026-11-25T17:00:00+08:00",
            "city": "",
            "district": "",
            "location": "",
            "chat_editable": True,
        }]
        with patch.object(main.asyncio, "to_thread", new=AsyncMock(return_value=events)):
            enriched = run_immediate(main.enrich_chat_event_mutation_result(result, "user-1", "明天吃飯地點是台南市中西區"))
        self.assertEqual(enriched["event_id"], "77")
        self.assertEqual(enriched["changes"]["city"], "臺南市")
        self.assertEqual(enriched["changes"]["district"], "中西區")

    def test_compound_day_period_words_set_both_date_and_clock_period(self):
        result = build_chat_v2_response({
            "message": "明晚七點開會", "contract_version": 2,
            "client_now": "2026-11-23T10:00:00+08:00",
        })
        self.assertEqual(result["draft_event"]["date"], "2026-11-24")
        self.assertEqual(result["draft_event"]["start_time"], "19:00")

    def test_complete_station_names_are_preserved(self):
        cases = {
            "明天下午3點臺南火車站開會": "臺南火車站",
            "明天09:05到高鐵臺中站搭車": "高鐵臺中站",
            "後天晚上七點在捷運西門站集合": "捷運西門站",
            "12/15下午三點板橋站搭車": "板橋站",
            "明天在臺北車站開會": "臺北車站",
            "明天到新左營站搭車": "新左營站",
            "明天到臺北101/世貿站集合": "臺北101/世貿站",
            "明天到高鐵左營站搭車": "高鐵左營站",
            "明天到左營高鐵站搭車": "左營高鐵站",
            "明天在捷運西門站集合": "捷運西門站",
            "明天在西門捷運站集合": "西門捷運站",
            "明天跟朋友在南港火車站吃飯": "南港火車站",
            "明天和同學約在西門捷運站集合": "西門捷運站",
        }
        for message, station in cases.items():
            with self.subTest(message=message):
                self.assertEqual(extract_location_entities(message)["location"], station)
        self.assertIsNone(extract_location_entities("明天在網站開會")["location"])

    def test_location_parser_prefers_complete_district_station_and_venue_names(self):
        cases = [
            ("後天下午三點在桃園市中壢區打球", "桃園市", "中壢區", "桃園市中壢區"),
            ("明天去臺南市安南區爬山", "臺南市", "安南區", "臺南市安南區"),
            ("明天晚上七點到九點在南港火車站打球", None, None, "南港火車站"),
            ("明天晚上七點到九點在西門捷運站值班", None, None, "西門捷運站"),
            ("明天晚上七點到九點在南港高鐵站看電影", None, None, "南港高鐵站"),
            ("明天晚上七點到九點在臺南新光三越西門店開會", "臺南市", None, "臺南新光三越西門店"),
        ]
        for message, city, district, location in cases:
            with self.subTest(message=message):
                result = build_chat_v2_response({
                    "message": message,
                    "contract_version": 2,
                    "client_now": "2026-11-25T14:00:00+08:00",
                })
                self.assertEqual(result["intent"], "CREATE_EVENT")
                self.assertEqual(result["draft_event"]["city"], city)
                self.assertEqual(result["draft_event"]["district"], district)
                self.assertEqual(result["draft_event"]["location"], location)

    def test_activity_name_is_not_a_place_and_device_location_is_not_copied(self):
        result = build_chat_v2_response({
            "message": "後天下午兩點看牙醫",
            "contract_version": 2,
            "client_now": "2026-11-25T14:00:00+08:00",
            "current_location": "臺南市東區",
        })
        self.assertEqual(result["intent"], "CREATE_EVENT")
        self.assertEqual(result["draft_event"]["title"], "看牙醫")
        self.assertIsNone(result["draft_event"]["city"])
        self.assertIsNone(result["draft_event"]["district"])
        self.assertIsNone(result["draft_event"]["location"])
        self.assertIsNone(result["draft_event"]["location_source"])

    def test_medical_activities_create_stable_drafts(self):
        for activity in ["看醫生", "看中醫", "做手術", "吃藥", "健檢", "復健", "打針"]:
            with self.subTest(activity=activity):
                result = build_chat_v2_response({
                    "message": f"提醒我明天下午三點{activity}",
                    "contract_version": 2,
                    "client_now": "2026-11-25T14:00:00+08:00",
                    "current_location": "臺南市東區",
                })
                self.assertEqual(result["intent"], "CREATE_EVENT")
                self.assertEqual(result["draft_event"]["title"], activity)
                self.assertEqual(result["draft_event"]["date"], "2026-11-26")
                self.assertEqual(result["draft_event"]["start_time"], "15:00")
                self.assertTrue(result["draft_event"]["is_reminder"])
                self.assertIsNone(result["draft_event"]["city"])
                self.assertIsNone(result["draft_event"]["district"])
                self.assertIsNone(result["draft_event"]["location"])

        placed_cases = [
            ("明天下午三點在臺北市中正區臺大醫院看醫生", "看醫生", "臺北市", "中正區", "臺北市中正區臺大醫院"),
            ("明天下午三點在臺南市東區中醫診所看中醫", "看中醫", "臺南市", "東區", "臺南市東區中醫診所"),
            ("明天早上八點在高雄市左營區醫院做手術", "做手術", "高雄市", "左營區", "高雄市左營區醫院"),
        ]
        for message, title, city, district, location in placed_cases:
            with self.subTest(message=message):
                result = build_chat_v2_response({
                    "message": message,
                    "contract_version": 2,
                    "client_now": "2026-11-25T14:00:00+08:00",
                })
                self.assertEqual(result["draft_event"]["title"], title)
                self.assertEqual(result["draft_event"]["city"], city)
                self.assertEqual(result["draft_event"]["district"], district)
                self.assertEqual(result["draft_event"]["location"], location)

    def test_family_pickup_performance_competition_and_practice_intents(self):
        create_cases = [
            ("明天接小孩", "接小孩", "2026-11-26", None),
            ("明天下午三點表演", "表演", "2026-11-26", "15:00"),
            ("提醒我明天晚上七點比賽", "比賽", "2026-11-26", "19:00"),
            ("後天早上九點練習", "練習", "2026-11-27", "09:00"),
        ]
        for message, title, date, start_time in create_cases:
            with self.subTest(message=message):
                result = build_chat_v2_response({
                    "message": message,
                    "contract_version": 2,
                    "client_now": "2026-11-25T14:00:00+08:00",
                    "current_location": "臺南市東區",
                })
                self.assertEqual(result["intent"], "CREATE_EVENT")
                self.assertEqual(result["draft_event"]["title"], title)
                self.assertEqual(result["draft_event"]["date"], date)
                self.assertEqual(result["draft_event"]["start_time"], start_time)

        deletion = build_chat_v2_response({
            "message": "取消明天的比賽",
            "contract_version": 2,
            "client_now": "2026-11-25T14:00:00+08:00",
        })
        self.assertEqual(deletion["intent"], "DELETE_EVENT")
        self.assertEqual(deletion["event_filter"]["title_keyword"], "比賽")

        update = build_chat_v2_response({
            "message": "把明天的練習改到下午四點",
            "contract_version": 2,
            "client_now": "2026-11-25T14:00:00+08:00",
        })
        self.assertEqual(update["intent"], "UPDATE_EVENT")
        self.assertEqual(update["event_filter"]["title_keyword"], "練習")
        self.assertEqual(update["changes"]["start_time"], "16:00")

        weather = build_chat_v2_response({
            "message": "明天去臺南比賽會下雨嗎",
            "contract_version": 2,
            "client_now": "2026-11-25T14:00:00+08:00",
        })
        self.assertEqual(weather["intent"], "EVENT_WEATHER")
        self.assertEqual(weather["entities"]["activity"], "比賽")

    def test_dot_clock_notation_is_supported(self):
        cases = [
            ("明天下午3.接小孩", "15:00", None, False),
            ("明天下午3.15表演", "15:15", None, False),
            ("明天下午３．１５表演", "15:15", None, False),
            ("明天3.15練習", "15:15", None, True),
            ("明天15.30看醫生", "15:30", None, False),
            ("明天15.00到17.30比賽", "15:00", "17:30", False),
            ("明天下午3:15到5:45比賽", "15:15", "17:45", False),
            ("明天下午3.15到5.45比賽", "15:15", "17:45", False),
        ]
        for message, start_time, end_time, guessed in cases:
            with self.subTest(message=message):
                result = build_chat_v2_response({
                    "message": message,
                    "contract_version": 2,
                    "client_now": "2026-11-25T14:00:00+08:00",
                    "current_location": "臺南市東區",
                })
                self.assertEqual(result["intent"], "CREATE_EVENT")
                self.assertEqual(result["draft_event"]["start_time"], start_time)
                self.assertEqual(result["draft_event"]["end_time"], end_time)
                self.assertEqual(result["time_guessed"], guessed)

    def test_invalid_dates_and_times_require_correction(self):
        invalid_dates = [
            ("2/30下午3點開會", "15:00"),
            ("12/32下午3點比賽", "15:00"),
            ("13/15早上9點看醫生", "09:00"),
        ]
        for message, expected_time in invalid_dates:
            with self.subTest(message=message):
                result = build_chat_v2_response({
                    "message": message,
                    "contract_version": 2,
                    "client_now": "2026-11-25T14:00:00+08:00",
                    "current_location": "臺南市東區",
                })
                self.assertEqual(result["intent"], "CREATE_EVENT")
                self.assertIsNone(result["draft_event"]["date"])
                self.assertEqual(result["draft_event"]["start_time"], expected_time)
                self.assertIn("date", result["missing_fields"])
                self.assertNotIn("start_time", result["missing_fields"])
                self.assertIn("日期好像不正確", result["reply"])

        for message in ["明天25:00開會", "明天下午3:60開會"]:
            with self.subTest(message=message):
                result = build_chat_v2_response({
                    "message": message,
                    "contract_version": 2,
                    "client_now": "2026-11-25T14:00:00+08:00",
                    "current_location": "臺南市東區",
                })
                self.assertEqual(result["intent"], "CREATE_EVENT")
                self.assertIsNone(result["draft_event"]["start_time"])
                self.assertFalse(result["draft_event"]["all_day"])
                self.assertIn("start_time", result["missing_fields"])
                self.assertIn("時間好像不正確", result["reply"])

    def test_event_operation_questions_return_help_without_creating_drafts(self):
        cases = {
            "怎麼新增行程": ["整理成草稿", "確認後才加入"],
            "如何建立行程？": ["臺南火車站", "全天草稿"],
            "新增行程要怎麼說": ["明天下午三點", "確認後才加入"],
            "怎麼修改行程": ["修改草稿", "確認後才更新"],
            "怎麼刪除行程": ["找出符合的行程", "確認後才刪除"],
            "怎麼查行程": ["明天有什麼行程", "後天下午"],
            "小藍有什麼功能？": ["建立、查詢、修改與刪除行程", "查天氣"],
            "怎麼查天氣？": ["明天臺南會下雨嗎", "日期、地點與活動"],
            "怎麼問防災問題？": ["地震時怎麼辦", "官方資訊"],
            "怎麼確認草稿？": ["確認卡", "按下確認才會寫入"],
            "怎麼取消草稿？": ["按取消", "不用了"],
            "如何修改行程時間？": ["改到四點", "確認後才更新"],
            "如何修改行程地點？": ["換到臺北車站", "確認後才更新"],
            "如何清除行程地點？": ["行程編輯頁", "不會自行猜測"],
            "怎麼改助理名稱？": ["助理設定", "設定的名稱"],
            "怎麼設定提醒？": ["整理成草稿", "確認後才加入"],
            "如何新增全天行程？": ["沒說時間", "全天草稿"],
        }
        for message, fragments in cases.items():
            with self.subTest(message=message):
                result = build_chat_v2_response({
                    "message": message,
                    "contract_version": 2,
                    "client_now": "2026-11-23T10:00:00+08:00",
                })
                self.assertEqual(result["intent"], "GENERAL_CHAT")
                self.assertIsNone(result["draft_event"])
                self.assertEqual(result["missing_fields"], [])
                self.assertTrue(result.get("_skip_gemini"))
                for fragment in fragments:
                    self.assertIn(fragment, result["reply"])

    def test_cancel_prefix_station_title_and_typhoon_safety_regressions(self):
        now = "2026-11-23T10:00:00+08:00"
        for message in ["取消明天的開會", "取消明天的行程", "取消明天的提醒"]:
            with self.subTest(message=message):
                result = build_chat_v2_response({"message": message, "contract_version": 2, "client_now": now})
                self.assertEqual(result["intent"], "DELETE_EVENT")

        meeting = build_chat_v2_response({
            "message": "明天下午三點在臺北車站跟朋友見面",
            "contract_version": 2,
            "client_now": now,
        })
        self.assertEqual(meeting["intent"], "CREATE_EVENT")
        self.assertEqual(meeting["draft_event"]["location"], "臺北車站")
        self.assertEqual(meeting["draft_event"]["title"], "跟朋友見面")

        typhoon = build_chat_v2_response({
            "message": "颱風天可以去海邊看浪嗎？",
            "contract_version": 2,
            "client_now": now,
        })
        self.assertEqual(typhoon["intent"], "DISASTER_INFO")
        self.assertIn("不要前往海邊", typhoon["reply"])
        self.assertIn("長浪", typhoon["reply"])

    def test_period_without_clock_time_still_requires_clarification(self):
        payload = self.payload_for({"input": "明天晚上去台南辦護照"})
        result = build_chat_v2_response(payload)

        self.assertTrue(result["needs_clarification"])
        self.assertIn("start_time", result["missing_fields"])
        self.assertFalse(result["draft_event"]["all_day"])

    def test_remind_me_creates_location_optional_event_draft(self):
        payload = self.payload_for({"input": "下午一點提醒我準備期中考"})
        payload["client_now"] = "2026-09-23T10:00:00+08:00"
        result = build_chat_v2_response(payload)

        self.assertEqual(result["intent"], "CREATE_EVENT")
        self.assertFalse(result["needs_clarification"])
        self.assertEqual(result["draft_event"]["title"], "準備期中考")
        self.assertEqual(result["draft_event"]["start_time"], "13:00")
        self.assertTrue(result["draft_event"]["is_reminder"])
        self.assertIsNone(result["draft_event"]["city"])
        self.assertIsNone(result["draft_event"]["district"])
        self.assertIsNone(result["draft_event"]["location"])
        self.assertIsNone(result["draft_event"]["location_source"])

    def test_chain_landmark_keeps_location_without_requiring_city(self):
        payload = self.payload_for({"input": "明天下午三點開會，地點在新光三越"})
        result = build_chat_v2_response(payload)

        self.assertEqual(result["intent"], "CREATE_EVENT")
        self.assertNotIn("city", result["missing_fields"])
        self.assertFalse(result["needs_clarification"])
        self.assertEqual(result["draft_event"]["location"], "新光三越")

    def test_passport_phrase_without_hint_creates_all_day_draft(self):
        payload = self.payload_for({"input": "明天辦護照"})
        payload["intent_hint"] = None
        result = build_chat_v2_response(payload)

        self.assertEqual(result["intent"], "CREATE_EVENT")
        self.assertFalse(result["needs_clarification"])
        self.assertEqual(result["draft_event"]["title"], "辦護照")
        self.assertTrue(result["draft_event"]["all_day"])
        self.assertIsNone(result["draft_event"]["start_time"])

    def test_time_only_follow_up_preserves_title_and_still_asks_period(self):
        first = self.payload_for({"input": "等一下2點45分提醒我去國防期中考"})
        first_result = build_chat_v2_response(first)
        self.assertEqual(first_result["intent"], "CREATE_EVENT")
        self.assertEqual(first_result["draft_event"]["title"], "國防期中考")
        self.assertIn("start_time", first_result["missing_fields"])

        follow_up = self.payload_for({"input": "2點45分"})
        follow_up.update({
            "intent_hint": "CREATE_EVENT",
            "draft_id": first_result["draft_id"],
            "draft_event": first_result["draft_event"],
        })
        second_result = build_chat_v2_response(follow_up)
        self.assertEqual(second_result["draft_event"]["title"], "國防期中考")
        self.assertNotEqual(second_result["draft_event"]["title"], "分")
        self.assertIn("start_time", second_result["missing_fields"])
        self.assertIsNone(second_result["draft_event"]["start_time"])
        self.assertIn("已經過了", second_result["reply"])

    def test_weather_queries_extract_alias_and_week_range(self):
        alias = self.payload_for({"input": "阿里山現在氣溫多少"})
        alias_result = build_chat_v2_response(alias)
        self.assertEqual(alias_result["intent"], "QUERY_WEATHER")
        self.assertEqual(alias_result["entities"]["city"], "嘉義縣")
        self.assertEqual(alias_result["entities"]["district"], "阿里山鄉")
        self.assertEqual(alias_result["entities"]["start_date"], "2026-09-23")
        self.assertTrue(alias_result["reply"])

        week = self.payload_for({"input": "未來一週天氣"})
        week_result = build_chat_v2_response(week)
        self.assertEqual(week_result["intent"], "QUERY_WEATHER")
        self.assertEqual(week_result["entities"]["start_date"], "2026-09-23")
        self.assertEqual(week_result["entities"]["end_date"], "2026-09-29")

        city_only = build_chat_v2_response(self.payload_for({"input": "嘉義市天氣如何"}))
        self.assertEqual(city_only["entities"]["city"], "嘉義市")
        self.assertIsNone(city_only["entities"]["district"])

    def test_weather_question_variants_do_not_fall_into_general_chat(self):
        for message in [
            "什麼時候會回溫", "下次變冷是什麼時候", "適合曬衣服嗎", "空氣品質好嗎",
            "現在濕度多少", "明天日出幾點", "今天日落時間",
        ]:
            with self.subTest(message=message):
                result = build_chat_v2_response(self.payload_for({"input": message}))
                self.assertEqual(result["intent"], "QUERY_WEATHER")
                expected_start = "2026-09-24" if "明天" in message else "2026-09-23"
                self.assertEqual(result["entities"]["start_date"], expected_start)
                if "什麼時候" in message or "下次" in message:
                    self.assertEqual(result["entities"]["end_date"], "2026-09-29")

    def test_current_location_is_never_copied_into_event_drafts(self):
        for message in ["今天晚上八點要倒垃圾", "明天下午三點開會"]:
            with self.subTest(message=message):
                result = build_chat_v2_response(self.payload_for({"input": message}))
                self.assertEqual(result["intent"], "CREATE_EVENT")
                self.assertIsNone(result["draft_event"]["city"])
                self.assertIsNone(result["draft_event"]["district"])
                self.assertIsNone(result["draft_event"]["location"])
                self.assertIsNone(result["draft_event"]["location_source"])
                self.assertNotIn("city", result["missing_fields"])
                if "倒垃圾" in message:
                    self.assertEqual(result["draft_event"]["title"], "倒垃圾")

        generic_place = build_chat_v2_response(self.payload_for({"input": "明天早上九點去銀行"}))
        self.assertIsNone(generic_place["draft_event"]["city"])
        self.assertEqual(generic_place["draft_event"]["location"], "銀行")

        explicit = build_chat_v2_response(self.payload_for({"input": "明天下午三點在新光三越開會"}))
        self.assertIsNone(explicit["draft_event"]["city"])
        self.assertEqual(explicit["draft_event"]["location"], "新光三越")
        self.assertEqual(explicit["draft_event"]["location_source"], "message")

    def test_future_three_days_weather_range_is_not_reduced_to_today(self):
        result = build_chat_v2_response(self.payload_for({"input": "未來三天的降雨機率如何？"}))
        self.assertEqual(result["intent"], "QUERY_WEATHER")
        self.assertEqual(result["entities"]["start_date"], "2026-09-23")
        self.assertEqual(result["entities"]["end_date"], "2026-09-25")

    def test_unrelated_message_does_not_continue_existing_draft(self):
        payload = self.payload_for({"input": "我今天心情不錯"})
        payload.update({
            "intent_hint": "CREATE_EVENT",
            "draft_event": {"title": "開會", "date": "2026-09-24", "start_time": "15:00"},
        })
        result = build_chat_v2_response(payload)
        self.assertEqual(result["intent"], "GENERAL_CHAT")
        self.assertIsNone(result["draft_event"])

    def test_location_only_follow_up_preserves_draft_title(self):
        payload = self.payload_for({"input": "地點在臺南大學"})
        payload.update({
            "intent_hint": "CREATE_EVENT",
            "draft_event": {"title": "開會", "date": "2026-09-24", "start_time": "15:00"},
        })
        result = build_chat_v2_response(payload)
        self.assertEqual(result["intent"], "CREATE_EVENT")
        self.assertEqual(result["draft_event"]["title"], "開會")
        self.assertEqual(result["draft_event"]["location"], "臺南大學")

    def test_report_as_a_preface_does_not_split_the_activity_title(self):
        for message, title in [
            ("12/18報告13:30分上研究所的課", "上研究所的課"),
            ("報告，12月18日 13:30 分上研究所的課", "上研究所的課"),
            ("12/18 13:30分上研究所的課", "上研究所的課"),
            ("12/18報告13:30分", "報告"),
            ("12/18報告13:30分在臺南火車站", "報告"),
        ]:
            with self.subTest(message=message):
                result = build_chat_v2_response({"message": message, "client_now": "2026-12-04T10:00:00+08:00"})
                self.assertEqual(result["intent"], "CREATE_EVENT")
                self.assertEqual(result["draft_event"]["title"], title)
                self.assertEqual(result["draft_event"]["date"], "2026-12-18")
                self.assertEqual(result["draft_event"]["start_time"], "13:30")

    def test_draft_city_uses_only_unambiguous_location_names(self):
        now = "2026-12-04T10:00:00+08:00"
        cases = [
            ("台南晶英酒店", "臺南市", None),
            ("花蓮文化中心", "花蓮縣", None),
            ("台南東區", "臺南市", "東區"),
            ("中西區", "臺南市", "中西區"),
            ("板橋區", "新北市", "板橋區"),
            ("東區", None, None),
            ("大安區", None, None),
            ("新竹", None, None),
            ("新竹竹北市", "新竹縣", "竹北市"),
            ("晶英酒店", None, None),
        ]
        for place, city, district in cases:
            for message, existing in [
                (f"明天開會，地點在{place}", None),
                ("改到四點", {"title": "開會", "date": "2026-12-05", "location": place}),
            ]:
                with self.subTest(message=message, place=place):
                    result = build_chat_v2_response({
                        "message": message, "client_now": now, "draft_event": existing,
                        "current_location": "高雄市左營區",
                    })
                    draft = result["draft_event"]
                    self.assertEqual((draft["location"], draft["city"], draft["district"]), (place, city, district))

        existing = {"title": "開會", "date": "2026-12-05", "location": "臺北市大安區", "city": "臺北市", "district": "大安區"}
        for place, city, district in [("東區", None, None), ("中西區", "臺南市", "中西區")]:
            with self.subTest(place=place):
                result = build_chat_v2_response({"message": place, "client_now": now, "draft_event": existing})
                draft = result["draft_event"]
                self.assertEqual(draft["title"], "開會")
                self.assertEqual((draft["location"], draft["city"], draft["district"]), (place, city, district))

    def test_pending_card_location_follow_up_is_merged_without_fake_success(self):
        result = build_chat_v2_response({
            "message": "臺南東區",
            "client_now": "2026-11-23T18:10:00+08:00",
            "draft_id": "card-1",
            "pending_card": {
                "title": "開會",
                "date": "2026-11-24",
                "start_time": "15:00",
                "all_day": False,
            },
        })
        self.assertEqual(result["intent"], "CREATE_EVENT")
        self.assertEqual(result["draft_id"], "card-1")
        self.assertEqual(result["draft_event"]["title"], "開會")
        self.assertEqual(result["draft_event"]["city"], "臺南市")
        self.assertEqual(result["draft_event"]["district"], "東區")
        self.assertIn("確認後", result["reply"])

        changed_time = build_chat_v2_response({
            "message": "改到四點",
            "client_now": "2026-11-23T18:10:00+08:00",
            "draft_id": "card-1",
            "pending_card": result["draft_event"],
        })
        self.assertEqual(changed_time["intent"], "CREATE_EVENT")
        self.assertEqual(changed_time["draft_event"]["title"], "開會")
        self.assertEqual(changed_time["draft_event"]["start_time"], "16:00")

    def test_create_event_supports_at_location_and_duration(self):
        result = build_chat_v2_response(self.payload_for({"input": "週六下午兩點開會兩小時＠信義區"}))
        self.assertEqual(result["intent"], "CREATE_EVENT")
        self.assertEqual(result["draft_event"]["title"], "開會")
        self.assertEqual(result["draft_event"]["start_time"], "14:00")
        self.assertEqual(result["draft_event"]["end_time"], "16:00")
        self.assertEqual(result["draft_event"]["location"], "信義區")

    def test_20261123_acceptance_examples(self):
        now = "2026-11-23T10:00:00+08:00"
        cases = [
            ("12/15下午三點到三點十五拍🎓學士團體照", "CREATE_EVENT", {"date": "2026-12-15", "start_time": "15:00", "end_time": "15:15"}, []),
            ("明天下午三點到五點去成大開會", "CREATE_EVENT", {"title": "開會", "date": "2026-11-24", "start_time": "15:00", "end_time": "17:00", "city": None, "location": "成大"}, []),
            ("2點到晚上10點半上班", "CREATE_EVENT", {"title": "上班", "start_time": "14:00", "end_time": "22:30"}, []),
            ("上午十一點到下午一點吃飯", "CREATE_EVENT", {"title": "吃飯", "start_time": "11:00", "end_time": "13:00"}, []),
            ("晚上十一點到凌晨一點值班", "CREATE_EVENT", {"title": "值班", "start_time": "23:00", "end_time": "01:00"}, []),
            ("明天三點開會", "CREATE_EVENT", {"title": "開會", "date": "2026-11-24", "start_time": "15:00"}, []),
            ("下午三點十五看牙醫", "CREATE_EVENT", {"title": "看牙醫", "start_time": "15:15"}, []),
            ("明天早上九點零五分交報告", "CREATE_EVENT", {"title": "交報告", "date": "2026-11-24", "start_time": "09:05"}, []),
            ("提醒我繳電費", "CREATE_EVENT", {"title": "繳電費", "date": "2026-11-23", "all_day": True, "is_reminder": True}, []),
            ("明天下午開會", "CREATE_EVENT", {"title": "開會", "date": "2026-11-24", "start_time": None}, ["start_time"]),
            ("明天下午3點 臺南火車站 開會", "CREATE_EVENT", {"title": "開會", "city": "臺南市", "location": "臺南火車站"}, []),
            ("週五晚上去全聯", "CREATE_EVENT", {"title": "去全聯", "date": "2026-11-27", "location": "全聯"}, ["start_time"]),
            ("下週五早上八點去我公司", "CREATE_EVENT", {"title": "去公司", "date": "2026-12-04", "start_time": "08:00", "location": "我公司"}, []),
        ]
        for message, intent, expected_draft, expected_missing in cases:
            with self.subTest(message=message):
                result = build_chat_v2_response({"message": message, "contract_version": 2, "client_now": now})
                self.assertEqual(result["intent"], intent)
                for key, value in expected_draft.items():
                    self.assertEqual(result["draft_event"].get(key), value, key)
                self.assertEqual(result["missing_fields"], expected_missing)

        query_event = build_chat_v2_response({"message": "後天有行程嗎", "contract_version": 2, "client_now": now})
        self.assertEqual(query_event["intent"], "QUERY_EVENT")
        self.assertEqual(query_event["entities"]["start_date"], "2026-11-25")
        query_weather = build_chat_v2_response({"message": "明天台南會下雨嗎", "contract_version": 2, "client_now": now})
        self.assertEqual(query_weather["intent"], "QUERY_WEATHER")
        self.assertEqual(query_weather["entities"]["city"], "臺南市")
        event_weather = build_chat_v2_response({"message": "明天去台南開會會下雨嗎", "contract_version": 2, "client_now": now})
        self.assertEqual(event_weather["intent"], "EVENT_WEATHER")
        self.assertEqual(event_weather["entities"]["activity"], "開會")
        self.assertEqual(build_chat_v2_response({"message": "我昨天去看牙醫了", "client_now": now})["intent"], "GENERAL_CHAT")

        titled_delete = build_chat_v2_response({"message": "新增【測試】請刪除 明天下午三點", "client_now": now})
        self.assertEqual(titled_delete["intent"], "CREATE_EVENT")
        self.assertEqual(titled_delete["draft_event"]["title"], "【測試】請刪除")
        update = build_chat_v2_response({"message": "把明天開會改到下午四點", "client_now": now})
        self.assertEqual(update["intent"], "UPDATE_EVENT")
        self.assertEqual(update["changes"]["start_time"], "16:00")
        delete = build_chat_v2_response({"message": "把那個取消", "client_now": now})
        self.assertEqual(delete["intent"], "DELETE_EVENT")
        self.assertEqual(delete["missing_fields"], ["target"])

        follow = build_chat_v2_response({
            "message": "小西門", "client_now": now, "intent_hint": "CREATE_EVENT", "draft_id": "draft-1",
            "draft_event": {"title": "上班", "date": "2026-11-24", "start_time": "14:00", "all_day": False},
        })
        self.assertEqual(follow["draft_event"]["title"], "上班")
        self.assertEqual(follow["draft_event"]["location"], "小西門")
        date_follow = build_chat_v2_response({
            "message": "12/15", "client_now": now, "intent_hint": "CREATE_EVENT", "draft_id": "draft-2",
            "draft_event": {"title": "上班", "date": None, "start_time": "14:00", "city": "臺南市", "location": "成大"},
        })
        self.assertEqual(date_follow["draft_event"]["date"], "2026-12-15")
        self.assertEqual(date_follow["draft_event"]["title"], "上班")
        weekend = build_chat_v2_response({"message": "這週末去爬山", "client_now": now})
        self.assertEqual(weekend["intent"], "CREATE_EVENT")
        self.assertEqual(weekend["draft_event"]["date"], "2026-11-28")

    def test_line_v38_time_and_operation_rules(self):
        now = "2026-11-23T18:10:00+08:00"
        future = build_chat_v2_response({"message": "明天三點開會", "client_now": now})
        self.assertEqual(future["draft_event"]["start_time"], "15:00")
        self.assertFalse(future["needs_clarification"])

        past = build_chat_v2_response({"message": "三點開會", "client_now": now})
        self.assertIn("start_time", past["missing_fields"])
        self.assertIn("已經過了", past["reply"])

        cross_midnight = build_chat_v2_response({"message": "晚上十一點到一點值班", "client_now": now})
        self.assertEqual(cross_midnight["draft_event"]["start_time"], "23:00")
        self.assertEqual(cross_midnight["draft_event"]["end_time"], "01:00")

        update = build_chat_v2_response({"message": "把明天開會改到四點", "client_now": now})
        self.assertEqual(update["changes"]["start_time"], "16:00")
        renamed = build_chat_v2_response({"message": "幫我修改下午的行程名稱改成拿撲克牌跟充電器", "client_now": now})
        self.assertEqual(renamed["changes"]["title"], "拿撲克牌跟充電器")

        for message in ["我要怎麼新增行程", "你可以幫我排行程嗎", "行程可以分享給家人嗎"]:
            with self.subTest(message=message):
                result = build_chat_v2_response({"message": message, "client_now": now})
                self.assertEqual(result["intent"], "GENERAL_CHAT")
                self.assertTrue(result.get("_skip_gemini"))

        recurring = build_chat_v2_response({"message": "每天早上七點提醒我吃藥", "client_now": now})
        self.assertEqual(recurring["intent"], "CREATE_EVENT")
        self.assertEqual(recurring["repeat"], "daily")
        self.assertEqual(recurring["draft_event"]["date"], "2026-11-24")
        self.assertEqual(recurring["draft_event"]["start_time"], "07:00")
        return_trip = build_chat_v2_response({"message": "回台南", "client_now": now})
        self.assertEqual(return_trip["draft_event"]["title"], "回台南")

        consecutive = build_chat_v2_response({"message": "明後天要回高雄", "client_now": now})
        self.assertEqual(consecutive["draft_event"]["title"], "回高雄")
        self.assertEqual(consecutive["draft_event"]["date"], "2026-11-24")
        self.assertEqual(consecutive["draft_event"]["end_date"], "2026-11-25")

        multiple = build_chat_v2_response({"message": "這個月25號26號27號下午兩點上班", "client_now": now})
        self.assertEqual(multiple["draft_event"]["dates"], ["2026-11-25", "2026-11-26", "2026-11-27"])

        split_required = build_chat_v2_response({"message": "後天早上看醫生然後下午上課", "client_now": now})
        self.assertEqual(split_required["intent"], "CREATE_EVENT")
        self.assertTrue(split_required["needs_clarification"])
        self.assertEqual(split_required["events"], [])
        self.assertIn("一次", split_required["reply"])

        conditional = build_chat_v2_response({"message": "如果明天沒下雨就去爬山", "client_now": now})
        self.assertEqual(conditional["intent"], "EVENT_WEATHER")
        self.assertEqual(conditional["entities"]["activity"], "爬山")

    def test_event_tag_notes_do_not_change_title_location_or_intent(self):
        now = "2026-12-03T10:00:00+08:00"
        for message, suffix in [
            ("12月4號中午9:30到晚上六點在台南晶英酒店救生", "標籤為打工"),
            ("下禮拜六去杉林溪", "，標籤是旅遊"),
            ("明天下午三點在臺南火車站開會", "，標籤：『取消提醒』"),
            ("明天下午三點開會，地點在新光三越", "，標籤為打工"),
        ]:
            with self.subTest(message=message, suffix=suffix):
                baseline = build_chat_v2_response({"message": message, "client_now": now})
                result = build_chat_v2_response({"message": message + suffix, "client_now": now})
                self.assertEqual(result["intent"], "CREATE_EVENT")
                self.assertEqual(result["draft_event"], baseline["draft_event"])
                self.assertNotIn("標籤", result["draft_event"]["title"])

        bulk_update = build_chat_v2_response({"message": "所有上班的標籤都改成打工", "client_now": now})
        self.assertEqual(bulk_update["intent"], "UPDATE_EVENT")
        tag_only = build_chat_v2_response({"message": "標籤是旅遊", "client_now": now})
        self.assertEqual(tag_only["intent"], "GENERAL_CHAT")
        self.assertIsNone(tag_only["draft_event"])

    def test_tonight_clock_and_overnight_end_date(self):
        for message, start, end, end_date in [
            ("今晚11點值班", "23:00", None, None),
            ("今晚11點到凌晨1點值班", "23:00", "01:00", "2027-01-01"),
            ("今晚9點到11點值班", "21:00", "23:00", None),
        ]:
            with self.subTest(message=message):
                result = build_chat_v2_response({"message": message, "client_now": "2026-12-31T18:00:00+08:00"})
                draft = result["draft_event"]
                self.assertEqual(draft["date"], "2026-12-31")
                self.assertEqual(draft["start_time"], start)
                self.assertEqual(draft["end_time"], end)
                self.assertEqual(draft.get("end_date"), end_date)
                self.assertFalse(result["time_guessed"])

        follow_up = build_chat_v2_response({
            "message": "今晚11點",
            "client_now": "2026-12-31T18:00:00+08:00",
            "draft_event": {"title": "值班", "date": "2026-12-31"},
        })
        self.assertEqual(follow_up["draft_event"]["start_time"], "23:00")
        self.assertEqual(follow_up["draft_event"]["title"], "值班")

    def test_mutation_target_filter_selects_only_editable_matching_event(self):
        events = [
            {"id": 501, "title": "開會", "start_time": "2026-11-24T15:00:00+08:00", "chat_editable": True},
            {"id": 502, "title": "看牙醫", "start_time": "2026-11-24T10:00:00+08:00", "chat_editable": True},
            {"id": 503, "title": "開會", "start_time": "2026-11-24T16:00:00+08:00", "chat_editable": False},
        ]
        selected = main.filter_chat_mutation_candidates(
            events,
            {"date": "2026-11-24", "title_keyword": "開會", "time": None},
            "取消明天的開會",
        )
        self.assertEqual([event["id"] for event in selected], [501])

    def test_general_reply_sanitizer_blocks_context_leaks_and_false_success(self):
        self.assertEqual(
            _sanitize_general_chat_reply("我是小藍。今天辛苦了。", "我好累喔", "小藍", None),
            "今天辛苦了。",
        )
        self.assertEqual(
            _sanitize_general_chat_reply("收到，明天開會記得準時。", "臺南東區", "小藍", None),
            "",
        )
        self.assertEqual(
            _sanitize_general_chat_reply(
                "明天的牙醫看起來很重要。",
                "你猜",
                "小藍",
                {"events": [{"title": "牙醫"}]},
            ),
            "",
        )

    def test_contract_validator_blocks_invalid_mobile_payload(self):
        invalid = {
            "status": "success",
            "contract_version": 2,
            "intent": "NOT_A_REAL_INTENT",
            "reply": "",
            "missing_fields": ["unknown"],
            "draft_event": {"date": "2026-99-99", "start_time": "35:88", "city": "不存在市"},
        }
        result = validate_chat_v2_response(invalid, "小藍")

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["intent"], "GENERAL_CHAT")
        self.assertFalse(result["needs_clarification"])
        self.assertTrue(result["reply"])
        self.assertTrue(result["_skip_gemini"])
        self.assertIn("invalid_intent", result["validation_errors"])


if __name__ == "__main__":
    unittest.main()
