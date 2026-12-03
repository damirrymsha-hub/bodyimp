"""Проверки анализа: реальные форматы HTTP, квоты, отмена и JPEG-нормализация."""
import asyncio
import base64
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx
from PIL import Image
from fastapi import FastAPI
from fastapi.testclient import TestClient
from services import nutrition_ai as ai
from services.ai_errors import AnalysisError
from services.openrouter_service import compress_image_base64
from routes.analyze import router

RECOGNITION = {"dish": "Яйца", "items": [{"name": "яйцо варёное", "grams": 100,
    "kcal_100": 155, "protein_100": 13, "fat_100": 11, "carbs_100": 1}], "confidence": "high"}


class AnalysisTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ai._model_cooldown.clear()
        ai._account_cooldown = None
        self.patches = [patch.object(ai, "OPENROUTER_API_KEY", "test"),
                        patch.object(ai, "OPENAI_API_KEY", ""),
                        patch.object(ai, "_openai_retry_at", 0.0),
                        patch.object(ai, "VISION_MODELS", ["first:free", "second:free"]),
                        patch.object(ai, "ENSEMBLE_ENABLED", False)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def http(self, responses):
        calls = []
        def handler(request):
            calls.append(request)
            return responses.pop(0)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        return patch.object(ai, "_http_client", return_value=client), calls

    async def test_success_uses_database_and_one_request(self):
        import json
        mock, calls = self.http([httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(RECOGNITION)}}]})])
        with mock:
            result = await ai.analyze_text_v2("2 варёных яйца 100 г")
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["portion_g"], 100)
        self.assertTrue(result["method"].startswith("rag:"))
        self.assertGreater(result["calories"], 100)
        sent = json.loads(calls[0].content)
        self.assertEqual(sent["response_format"]["type"], "json_schema")
        self.assertTrue(sent["response_format"]["json_schema"]["strict"])
        self.assertFalse(sent["reasoning"]["enabled"])

    async def test_numeric_strings_and_content_blocks(self):
        import json
        data = json.loads(json.dumps(RECOGNITION))
        data["items"][0]["grams"] = "100"
        data["items"][0]["fat_100"] = "11,0"
        mock, _ = self.http([httpx.Response(200, json={"choices": [{"message": {
            "content": [{"type": "text", "text": json.dumps(data)}]}}]})])
        with mock:
            result = await ai.analyze_text_v2("яйца 100 г")
        self.assertEqual(result["portion_g"], 100)

    async def test_empty_and_truncated_output_have_distinct_reasons(self):
        import json
        for choice, reason in [
            ({"message": {"content": ""}, "finish_reason": "stop"}, "empty_content"),
            ({"message": {"content": json.dumps(RECOGNITION)}, "finish_reason": "length"}, "truncated_output"),
        ]:
            mock, _ = self.http([httpx.Response(200, json={"choices": [choice]})])
            with mock, self.assertRaisesRegex(ai.RecognitionFormatError, reason):
                await ai._recognize("first", "яйца")

    async def test_missing_numbers_are_not_invented(self):
        import json
        data = json.loads(json.dumps(RECOGNITION))
        del data["items"][0]["grams"]
        mock, _ = self.http([httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data)}}]})])
        with mock, self.assertRaisesRegex(ai.RecognitionFormatError, "invalid_number_grams"):
            await ai._recognize("first", "яйца")

    def test_partial_json_is_not_silently_repaired(self):
        with self.assertRaises(ValueError):
            ai._extract_json('{"dish":"Еда","items":[{"name":"яйцо","grams":100},')

    async def test_auth_fails_without_second_model(self):
        mock, calls = self.http([httpx.Response(401, json={"error": {"message": "User not found"}})])
        with mock, self.assertRaises(AnalysisError) as caught:
            await ai.analyze_text_v2("яйца")
        self.assertTrue(caught.exception.terminal)
        self.assertEqual(len(calls), 1)

    async def test_daily_quota_is_not_retried(self):
        mock, calls = self.http([httpx.Response(429, headers={"Retry-After": "90"}, json={"error": {"message": "Rate limit exceeded: free-models-per-day"}})])
        with mock:
            for _ in range(2):
                with self.assertRaises(AnalysisError) as caught:
                    await ai.analyze_text_v2("яйца")
                self.assertEqual(caught.exception.status, 429)
        self.assertEqual(len(calls), 1)

    async def test_missing_model_falls_back_once(self):
        recognize = AsyncMock(side_effect=[AnalysisError("unavailable"), RECOGNITION])
        with patch.object(ai, "_recognize", recognize):
            result = await ai.analyze_text_v2("яйца")
        self.assertEqual(recognize.await_count, 2)
        self.assertEqual(result["model"], "second:free")

    async def test_openai_alone_handles_text_and_images(self):
        body = {"choices": [{"message": {"content": json.dumps(RECOGNITION)}}]}
        mock, calls = self.http([httpx.Response(200, json=body) for _ in range(2)])
        image = io.BytesIO()
        Image.new("RGB", (40, 40)).save(image, "PNG")
        with patch.object(ai, "OPENAI_API_KEY", "primary"), mock:
            await ai.analyze_text_v2("омлет с сыром")
            await ai.analyze_photo_v2(base64.b64encode(image.getvalue()).decode(), "image/png")
        self.assertEqual([r.url.host for r in calls], ["api.openai.com"] * 2)
        for req in calls:
            sent = json.loads(req.content)
            self.assertEqual(req.headers["Authorization"], "Bearer primary")
            self.assertNotIn("provider", sent)
            self.assertNotIn("reasoning", sent)
            self.assertTrue(sent["response_format"]["json_schema"]["strict"])
        self.assertIn("image_url", json.loads(calls[1].content)["messages"][1]["content"][0])

    async def test_primary_quota_then_free_only_with_independent_keys(self):
        ok = {"choices": [{"message": {"content": json.dumps(RECOGNITION)}}]}
        mock, calls = self.http([httpx.Response(429, json={"error": {"code": "insufficient_quota"}}),
                                 httpx.Response(200, json=ok), httpx.Response(200, json=ok)])
        with patch.object(ai, "OPENAI_API_KEY", "primary"), patch.object(ai, "VISION_MODELS", ["paid/model"]), mock:
            for _ in range(2):
                result = await ai.analyze_text_v2("омлет с сыром")
                self.assertEqual(result["model"], "openrouter/free")
        self.assertEqual([r.url.host for r in calls], ["api.openai.com", "openrouter.ai", "openrouter.ai"])
        self.assertEqual([r.headers["Authorization"] for r in calls], ["Bearer primary", "Bearer test", "Bearer test"])

    async def test_primary_timeout_reserves_time_for_free_model(self):
        async def recognize(model, content, *, direct=False):
            if direct:
                await asyncio.sleep(10)
            return RECOGNITION
        with patch.object(ai, "OPENAI_API_KEY", "primary"), patch.object(ai, "PRIMARY_TIMEOUT", .005), \
                patch.object(ai, "_recognize", side_effect=recognize) as mock:
            self.assertEqual((await ai.analyze_text_v2("омлет"))["model"], "first:free")
            self.assertEqual(mock.await_count, 2)

    async def test_no_food_and_refusal_are_final(self):
        mock, calls = self.http([httpx.Response(200, json={"choices": [{"message": {"content": '{"error":"no_food"}'}}]}),
                                 httpx.Response(200, json={"choices": [{"message": {"refusal": "refused"}}]})])
        with patch.object(ai, "OPENAI_API_KEY", "primary"), mock:
            self.assertEqual(await ai.analyze_text_v2("карандаш"), {"error": "no_food"})
            with self.assertRaises(ai.RecognitionRefused):
                await ai.analyze_text_v2("пример")
        self.assertEqual([r.url.host for r in calls], ["api.openai.com"] * 2)

    async def test_malformed_primary_output_uses_free_reserve(self):
        mock, calls = self.http([httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]}),
                                 httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(RECOGNITION)}}]})])
        with patch.object(ai, "OPENAI_API_KEY", "primary"), mock:
            result = await ai.analyze_text_v2("омлет")
        self.assertEqual(result["model"], "first:free")
        self.assertEqual(len(calls), 2)

    async def test_weighed_meal_uses_catalog_even_without_keys(self):
        with patch.object(ai, "OPENROUTER_API_KEY", ""), patch.object(ai, "_recognize") as recognize:
            result = await ai.analyze_text_v2("Банан 120 г + 0,2 кг творог 5%")
            self.assertEqual(result["method"], "catalog")
            self.assertEqual((result["portion_g"], result["calories"], result["protein_g"]), (320, 349, 35.3))
            self.assertEqual((await ai.analyze_text_v2("Сметана 15% 100 г"))["calories"], 158)
            recognize.assert_not_called()

    def test_partial_meals_units_and_ambiguous_names_defer(self):
        for text in ("банан 120 г и йогурт", "банан 120–150 г", "тарелка борща", "рис 200 г",
                     "банан 120 мл", "масло 5 г", "банан 0 г", "банан 120 г без кожуры"):
            self.assertIsNone(ai.weighed_food(text), text)

    async def test_http_200_error_is_not_food(self):
        mock, _ = self.http([httpx.Response(200, json={"error": {"code": 402, "message": "budget"}})])
        with mock, self.assertRaises(AnalysisError) as caught:
            await ai.analyze_text_v2("яйца")
        self.assertTrue(caught.exception.terminal)

    async def test_timeout_cancels_request(self):
        cancelled = asyncio.Event()
        async def slow(*args):
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.set()
        with patch.object(ai, "_recognize", slow), patch.object(ai, "ANALYSIS_TIMEOUT", .01):
            with self.assertRaises(AnalysisError) as caught:
                await ai.analyze_text_v2("яйца")
        self.assertEqual(caught.exception.status, 504)
        self.assertTrue(cancelled.is_set())

    async def test_no_food_does_not_override_valid_ensemble(self):
        with patch.object(ai, "ENSEMBLE_ENABLED", True), patch.object(ai, "_recognize", AsyncMock(side_effect=[{"error": "no_food"}, RECOGNITION])):
            self.assertIn("calories", await ai.analyze_text_v2("яйца"))

    async def test_photo_mime_matches_encoded_bytes(self):
        buf = io.BytesIO()
        Image.new("RGBA", (50, 50), (255, 0, 0, 128)).save(buf, "PNG")
        encoded = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
        recognize = AsyncMock(return_value=RECOGNITION)
        with patch.object(ai, "_recognize", recognize):
            await ai.analyze_photo_v2(encoded, "image/png")
        url = recognize.call_args.args[1][0]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        self.assertEqual(Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))).format, "JPEG")

    async def test_invalid_photo_never_calls_provider(self):
        mock = AsyncMock()
        with patch.object(ai, "_recognize", mock), self.assertRaises(AnalysisError) as caught:
            await ai.analyze_photo_v2("broken" * 300)
        self.assertEqual(caught.exception.status, 400)
        mock.assert_not_called()


class RouteTests(unittest.TestCase):
    def test_both_routes_preserve_quota_and_do_not_restart_pipeline(self):
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        for route, func, payload in [("text", "analyze_text_v2", {"description": "варёные яйца"}),
                ("photo", "analyze_photo_v2", {"image_base64": "a" * 1200, "mime_type": "image/jpeg"})]:
            mock = AsyncMock(side_effect=AnalysisError("Лимит ИИ", 429, 90))
            with patch("routes.analyze." + func, mock):
                response = client.post("/api/analyze/" + route, json=payload)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.headers["retry-after"], "90")
            self.assertEqual(response.json()["detail"], "Лимит ИИ")
            self.assertEqual(mock.await_count, 1)


if __name__ == "__main__":
    unittest.main()
