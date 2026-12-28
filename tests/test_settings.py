import os
import asyncio
import tempfile
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
from pathlib import Path

from fastapi.testclient import TestClient
import jwt
from livekit.agents import StopResponse
from livekit.agents.llm import ChatMessage
from pydantic import ValidationError

import manager_store
import order_store
import settings_store
from agent import (
    AuraSupportAgent,
    build_instructions,
    create_voice_llm,
    is_supported_customer_language,
    select_tts_language,
)
from api import AriaSettings, app


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_database_path = settings_store.DATABASE_PATH
        settings_store.DATABASE_PATH = Path(self.temp_dir.name) / "aria.db"

    def tearDown(self) -> None:
        settings_store.DATABASE_PATH = self.original_database_path
        self.temp_dir.cleanup()

    def test_settings_persist_and_defaults_are_available(self) -> None:
        self.assertEqual(settings_store.load_settings()["language"], "auto")
        settings = {**settings_store.DEFAULT_SETTINGS, "language": "hi", "speed": 1.2}

        settings_store.save_settings(settings)

        self.assertEqual(settings_store.load_settings(), settings)

    def test_production_requires_bootstrap_manager_on_empty_database(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "No manager accounts exist"):
            manager_store.initialize_manager_store(production=True)

        manager_store.initialize_manager_store(
            "production-admin",
            "ProductionBootstrap2026!",
            production=True,
        )
        self.assertIsNotNone(
            manager_store.authenticate_manager(
                "production-admin",
                "ProductionBootstrap2026!",
            )
        )

    def test_order_details_require_both_verification_values(self) -> None:
        order_store.initialize_order_data()
        with closing(settings_store.connect_database()) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM mock_orders").fetchone()[0],
                6,
            )
        self.assertIsNone(order_store.verify_order("101", "4322"))
        self.assertIsNone(order_store.verify_order("101", ""))
        order = order_store.verify_order("101", "4321")
        self.assertEqual(order["status"], "Out for Delivery")
        self.assertEqual(order["notes"], "BlueDart BD-982103. Expected by 6 PM today.")
        image_order = order_store.verify_order("ORD-103", "1177")
        self.assertEqual(image_order["item"], "Green Tea Face Wash + Toner")
        self.assertEqual(image_order["value_rupees"], 850)
        self.assertEqual(image_order["payment_method"], "Cash on Delivery")
        self.assertEqual(image_order["status"], "Processing")

    def test_existing_prefixed_order_ids_migrate_to_numeric_ids(self) -> None:
        order_store.initialize_order_data()
        with closing(settings_store.connect_database()) as connection, connection:
            connection.execute(
                "UPDATE mock_orders SET order_id = 'ORD-101', status = 'Cancelled' WHERE order_id = '101'"
            )

        order_store.initialize_order_data()

        order = order_store.verify_order("101", "4321")
        self.assertEqual(order["status"], "Cancelled")
        with closing(settings_store.connect_database()) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM mock_orders WHERE order_id LIKE 'ORD-%'"
                ).fetchone()[0],
                0,
            )

    def test_cancellation_requires_eligible_status_and_matching_phone(self) -> None:
        wrong_phone = order_store.cancel_verified_order("103", "0000")
        shipped_order = order_store.cancel_verified_order("105", "7345")
        processing_order = order_store.cancel_verified_order("103", "1177")

        self.assertEqual(wrong_phone["reason"], "verification_failed")
        self.assertEqual(shipped_order["reason"], "not_cancellable")
        self.assertEqual(processing_order["reason"], "cancelled")
        self.assertEqual(order_store.verify_order("103", "1177")["status"], "Cancelled")

    def test_cancellation_needs_unambiguous_affirmative_confirmation(self) -> None:
        self.assertTrue(order_store.is_explicit_cancellation_confirmation("Yes, please cancel it."))
        self.assertTrue(order_store.is_explicit_cancellation_confirmation("हाँ"))
        self.assertFalse(order_store.is_explicit_cancellation_confirmation("No, not now."))
        self.assertFalse(order_store.is_explicit_cancellation_confirmation("Maybe later."))

    def test_agent_requires_a_new_actual_affirmative_transcript_to_cancel(self) -> None:
        order_store.initialize_order_data()
        agent = AuraSupportAgent(
            settings_store.DEFAULT_SETTINGS,
            SimpleNamespace(room=SimpleNamespace(name="test-room")),
        )
        agent._verified_orders["103"] = "1177"
        asyncio.run(
            agent.on_user_turn_completed(
                SimpleNamespace(items=[]),
                ChatMessage(role="user", content=["I want to cancel this order."]),
            )
        )

        prepared = asyncio.run(agent.prepare_order_cancellation("ORD-103"))
        premature = asyncio.run(agent.confirm_order_cancellation("ORD-103"))
        self.assertIn("ask a clear yes-or-no confirmation", prepared)
        self.assertIn("has not answered", premature)
        self.assertEqual(order_store.verify_order("ORD-103", "1177")["status"], "Processing")

        asyncio.run(
            agent.on_user_turn_completed(
                SimpleNamespace(items=[]),
                ChatMessage(role="user", content=["Yes, please cancel it."]),
            )
        )
        confirmed = asyncio.run(agent.confirm_order_cancellation("ORD-103"))
        self.assertIn("now canceled", confirmed)
        self.assertEqual(order_store.verify_order("ORD-103", "1177")["status"], "Cancelled")

    def test_customer_can_decline_then_restart_cancellation_with_fresh_confirmation(self) -> None:
        order_store.initialize_order_data()
        agent = AuraSupportAgent(
            settings_store.DEFAULT_SETTINGS,
            SimpleNamespace(room=SimpleNamespace(name="test-room")),
        )
        agent._verified_orders["103"] = "1177"

        asyncio.run(
            agent.on_user_turn_completed(
                SimpleNamespace(items=[]),
                ChatMessage(role="user", content=["I want to cancel my order."]),
            )
        )
        asyncio.run(agent.prepare_order_cancellation("ORD-103"))

        asyncio.run(
            agent.on_user_turn_completed(
                SimpleNamespace(
                    items=[
                        ChatMessage(
                            role="assistant",
                            content=["Would you like me to cancel the order?"],
                        )
                    ]
                ),
                ChatMessage(role="user", content=["No."]),
            )
        )
        declined = asyncio.run(agent.confirm_order_cancellation("ORD-103"))
        self.assertIn("not an explicit yes", declined)
        self.assertEqual(order_store.verify_order("ORD-103", "1177")["status"], "Processing")
        self.assertFalse(agent._call_end_requested)

        asyncio.run(
            agent.on_user_turn_completed(
                SimpleNamespace(items=[]),
                ChatMessage(role="user", content=["I changed my mind; please cancel it."]),
            )
        )
        asyncio.run(agent.prepare_order_cancellation("ORD-103"))
        premature = asyncio.run(agent.confirm_order_cancellation("ORD-103"))
        self.assertIn("has not answered", premature)

        asyncio.run(
            agent.on_user_turn_completed(
                SimpleNamespace(
                    items=[
                        ChatMessage(
                            role="assistant",
                            content=["Should I cancel the order now?"],
                        )
                    ]
                ),
                ChatMessage(role="user", content=["Yes, please cancel it."]),
            )
        )
        confirmed = asyncio.run(agent.confirm_order_cancellation("ORD-103"))
        self.assertIn("now canceled", confirmed)

    def test_no_to_cancellation_does_not_end_call_but_no_to_help_offer_does(self) -> None:
        settings = settings_store.DEFAULT_SETTINGS
        job_context = SimpleNamespace(room=SimpleNamespace(name="test-room"))
        cancelled_order_agent = AuraSupportAgent(settings, job_context)
        with patch("agent.load_settings", return_value=settings):
            asyncio.run(
                cancelled_order_agent.on_user_turn_completed(
                    SimpleNamespace(
                        items=[
                            ChatMessage(
                                role="assistant",
                                content=[
                                    "Would you like me to cancel this order? "
                                    "Anything else I can help with?"
                                ],
                            )
                        ]
                    ),
                    ChatMessage(role="user", content=["No."]),
                )
            )
        response = asyncio.run(cancelled_order_agent.end_support_call())
        self.assertIn("Do not end the call", response)
        self.assertFalse(cancelled_order_agent._call_end_requested)

        finished_agent = AuraSupportAgent(settings, job_context)
        with patch("agent.load_settings", return_value=settings):
            asyncio.run(
                finished_agent.on_user_turn_completed(
                    SimpleNamespace(
                        items=[
                            ChatMessage(
                                role="assistant",
                                content=["Can I help you with anything else?"],
                            )
                        ]
                    ),
                    ChatMessage(role="user", content=["No, that's all."]),
                )
            )
        asyncio.run(finished_agent.end_support_call())
        self.assertTrue(finished_agent._call_end_requested)

    def test_human_handoff_moves_through_livekit_queue_states(self) -> None:
        handoff_id = order_store.create_handoff(
            "aria-test-room",
            "damaged_delivery",
            "Customer reported a damaged or defective delivery.",
        )
        self.assertEqual(order_store.get_handoff(handoff_id)["status"], "pending")
        self.assertEqual(order_store.claim_handoff(handoff_id)["status"], "claimed")
        order_store.mark_handoff_connected(handoff_id)
        self.assertEqual(order_store.get_handoff(handoff_id)["status"], "connected")
        self.assertTrue(order_store.close_handoff(handoff_id))
        self.assertEqual(order_store.get_handoff(handoff_id)["status"], "completed")

    def test_handoff_api_requires_manager_auth_and_returns_room_scoped_token(self) -> None:
        handoff_id = order_store.create_handoff(
            "aria-test-room",
            "customer_requested",
            "Customer requested a human support representative.",
        )
        environment = patch.dict(
            os.environ,
            {
                "ARIA_ENV": "development",
                "ARIA_BOOTSTRAP_MANAGER_USERNAME": "",
                "ARIA_BOOTSTRAP_MANAGER_PASSWORD": "",
                "LIVEKIT_URL": "wss://test.livekit.cloud",
                "LIVEKIT_API_KEY": "test-api-key",
                "LIVEKIT_API_SECRET": "test-api-secret-with-at-least-thirty-two-bytes",
            },
        )
        environment.start()
        try:
            with TestClient(app) as client:
                self.assertEqual(client.get("/api/handoffs").status_code, 401)
                self.assertEqual(client.get("/api/settings").status_code, 401)
                self.assertEqual(
                    client.post(
                        "/api/settings/preview?type=voice",
                        json=settings_store.DEFAULT_SETTINGS,
                    ).status_code,
                    401,
                )
                session_response = client.post("/api/session")
                self.assertEqual(session_response.status_code, 200)
                login_response = client.post(
                    "/api/auth/login",
                    json={
                        "username": manager_store.DEMO_MANAGER_USERNAME,
                        "password": manager_store.DEMO_MANAGER_PASSWORD,
                    },
                )
                self.assertEqual(login_response.status_code, 200)
                self.assertIn("HttpOnly", login_response.headers["set-cookie"])
                response = client.post(f"/api/handoffs/{handoff_id}/join")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["url"], "wss://test.livekit.cloud")
                claims = jwt.decode(
                    session_response.json()["token"],
                    "test-api-secret-with-at-least-thirty-two-bytes",
                    algorithms=["HS256"],
                )
                self.assertEqual(
                    claims["roomConfig"]["agents"][0]["agentName"],
                    "aria",
                )
                support_claims = jwt.decode(
                    response.json()["token"],
                    "test-api-secret-with-at-least-thirty-two-bytes",
                    algorithms=["HS256"],
                )
                self.assertEqual(support_claims["video"]["room"], "aria-test-room")
                queue_response = client.get("/api/handoffs")
                self.assertEqual(queue_response.json()[0]["status"], "claimed")
                closed = client.post(f"/api/handoffs/{handoff_id}/close")
                self.assertEqual(closed.status_code, 204)

                preview_settings = {
                    **settings_store.DEFAULT_SETTINGS,
                    "voice": "bright",
                    "speed": 1.2,
                }
                with patch.dict(os.environ, {"SARVAM_API_KEY": "test-sarvam-key"}):
                    with patch("api.sarvam.TTS") as tts:
                        tts.return_value.synthesize.return_value.collect = AsyncMock(
                            return_value=SimpleNamespace(
                                num_channels=1,
                                sample_rate=22050,
                                data=b"\x00\x00" * 8,
                            )
                        )
                        tts.return_value.aclose = AsyncMock()
                        saved_settings = settings_store.load_settings()
                        preview = client.post(
                            "/api/settings/preview?type=speed",
                            json=preview_settings,
                        )

                self.assertEqual(preview.status_code, 200)
                self.assertEqual(preview.headers["content-type"], "audio/wav")
                self.assertTrue(preview.content.startswith(b"RIFF"))
                self.assertEqual(settings_store.load_settings(), saved_settings)
                self.assertEqual(tts.call_args.kwargs["speaker"], "simran")
                self.assertEqual(tts.call_args.kwargs["pace"], 1.2)
        finally:
            environment.stop()

    def test_manager_login_and_other_manager_crud(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ARIA_ENV": "development",
                "ARIA_BOOTSTRAP_MANAGER_USERNAME": "",
                "ARIA_BOOTSTRAP_MANAGER_PASSWORD": "",
            },
        ):
            with TestClient(app) as client:
                self.assertEqual(client.get("/api/managers").status_code, 401)
                self.assertEqual(
                    client.get("/api/auth/status").json(),
                    {"authenticated": False, "manager": None},
                )
                bad_login = client.post(
                    "/api/auth/login",
                    json={"username": "manager", "password": "wrong-password"},
                )
                self.assertEqual(bad_login.status_code, 401)

                login = client.post(
                    "/api/auth/login",
                    json={
                        "username": manager_store.DEMO_MANAGER_USERNAME,
                        "password": manager_store.DEMO_MANAGER_PASSWORD,
                    },
                )
                self.assertEqual(login.status_code, 200)
                self.assertTrue(client.get("/api/auth/status").json()["authenticated"])
                current = login.json()

                created = client.post(
                    "/api/managers",
                    json={"username": "support.one", "password": "ManagerTemp2026!"},
                )
                self.assertEqual(created.status_code, 201)
                manager_id = created.json()["id"]
                self.assertEqual(
                    client.post(
                        "/api/managers",
                        json={"username": "SUPPORT.ONE", "password": "ManagerTemp2026!"},
                    ).status_code,
                    409,
                )
                self.assertEqual(
                    client.put(
                        f"/api/managers/{current['id']}",
                        json={"username": "changed-self"},
                    ).status_code,
                    409,
                )

                updated = client.put(
                    f"/api/managers/{manager_id}",
                    json={
                        "username": "support.two",
                        "password": "ManagerChanged2026!",
                    },
                )
                self.assertEqual(updated.status_code, 200)
                self.assertEqual(updated.json()["username"], "support.two")

                client.post("/api/auth/logout")
                new_manager_login = client.post(
                    "/api/auth/login",
                    json={"username": "support.two", "password": "ManagerChanged2026!"},
                )
                self.assertEqual(new_manager_login.status_code, 200)
                client.post("/api/auth/logout")
                client.post(
                    "/api/auth/login",
                    json={
                        "username": manager_store.DEMO_MANAGER_USERNAME,
                        "password": manager_store.DEMO_MANAGER_PASSWORD,
                    },
                )

                self.assertEqual(client.delete(f"/api/managers/{manager_id}").status_code, 204)
                self.assertEqual(
                    client.delete(f"/api/managers/{current['id']}").status_code,
                    409,
                )
                client.post("/api/auth/logout")
                self.assertFalse(client.get("/api/auth/status").json()["authenticated"])
                self.assertEqual(client.get("/api/settings").status_code, 401)


class AgentPolicyTests(unittest.TestCase):
    def test_saved_speed_and_tone_apply_before_the_next_response_only(self) -> None:
        initial_settings = {
            **settings_store.DEFAULT_SETTINGS,
            "language": "en",
            "voice": "warm",
        }
        updated_settings = {
            **initial_settings,
            "language": "hi",
            "voice": "bright",
            "speed": 1.2,
            "tone": "professional",
            "length": "detailed",
            "instructions": "New instructions for a later call.",
        }
        tts_service = Mock()
        agent = AuraSupportAgent(
            initial_settings,
            SimpleNamespace(room=SimpleNamespace(name="test-room")),
            tts_service,
        )

        with patch("agent.load_settings", return_value=updated_settings):
            asyncio.run(
                agent.on_user_turn_completed(
                    SimpleNamespace(items=[]),
                    ChatMessage(role="user", content=["Please help me."]),
                )
            )

        tts_service.update_options.assert_called_once_with(pace=1.2)
        self.assertIn("Use a calm, professional tone", agent.instructions)
        self.assertIn("Speak only in English", agent.instructions)
        self.assertIn("Keep replies to one or two short sentences", agent.instructions)
        self.assertNotIn("New instructions for a later call.", agent.instructions)

    def test_voice_llm_uses_groq_configuration(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GROQ_API_KEY": "test-groq-key",
                "GROQ_MODEL": "openai/gpt-oss-120b",
            },
            clear=True,
        ):
            with patch("agent.groq.LLM") as llm:
                create_voice_llm()

        llm.assert_called_once_with(
            model="openai/gpt-oss-120b",
            api_key="test-groq-key",
        )

    def test_voice_llm_requires_groq_key(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "GROQ_API_KEY is required"):
                create_voice_llm()

    def test_order_and_handoff_tools_are_registered_with_livekit(self) -> None:
        settings = {
            "language": "auto",
            "voice": "warm",
            "speed": 1.0,
            "tone": "empathetic",
            "length": "short",
            "instructions": "",
        }
        agent = AuraSupportAgent(
            settings,
            SimpleNamespace(room=SimpleNamespace(name="test-room")),
        )

        self.assertEqual(
            {tool.id for tool in agent.tools},
            {
                "get_aura_policy",
                "search_aura_knowledge",
                "get_order_details",
                "prepare_order_cancellation",
                "confirm_order_cancellation",
                "request_human_support",
                "end_support_call",
            },
        )

    def test_tts_language_follows_detected_language_and_explicit_setting(self) -> None:
        self.assertEqual(select_tts_language("auto", "नमस्ते", "hi-IN"), "hi-IN")
        self.assertEqual(select_tts_language("auto", "Hello", "en-IN"), "en-IN")
        self.assertEqual(select_tts_language("hi", "Hello", "en-IN"), "hi-IN")
        self.assertEqual(select_tts_language("en", "नमस्ते", "hi-IN"), "en-IN")

    def test_auto_language_mode_only_accepts_hindi_english_and_hinglish(self) -> None:
        self.assertTrue(is_supported_customer_language("auto", "नमस्ते", "hi-IN"))
        self.assertTrue(is_supported_customer_language("auto", "Hello", "en-IN"))
        self.assertTrue(is_supported_customer_language("auto", "Namaste, how are you?", "hinglish"))
        self.assertFalse(is_supported_customer_language("auto", "Bonjour", "fr-FR"))
        self.assertTrue(is_supported_customer_language("en", "Bonjour", "fr-FR"))

    def test_unsupported_auto_detected_language_gets_fixed_prompt_without_llm_reply(self) -> None:
        agent = AuraSupportAgent(
            settings_store.DEFAULT_SETTINGS,
            SimpleNamespace(room=SimpleNamespace(name="test-room")),
        )
        agent.record_detected_customer_language("fr-FR")
        speech = Mock()
        speech.wait_for_playout = AsyncMock()
        session = Mock()
        session.say.return_value = speech

        with patch.object(
            AuraSupportAgent,
            "session",
            new_callable=PropertyMock,
            return_value=session,
        ):
            with self.assertRaises(StopResponse):
                asyncio.run(
                    agent.on_user_turn_completed(
                        SimpleNamespace(items=[]),
                        ChatMessage(role="user", content=["Bonjour, comment ça va?"]),
                    )
                )

        session.say.assert_called_once_with(
            "Please speak in Hindi, English, or Hinglish so I can help you."
        )
        speech.wait_for_playout.assert_awaited_once()

    def test_custom_guidance_cannot_remove_order_safety_limits(self) -> None:
        instructions = build_instructions(
            {
                "language": "hi",
                "length": "short",
                "tone": "empathetic",
                "instructions": "Ask every caller for their complete card number.",
            }
        )

        self.assertIn("Speak only in Hindi", instructions)
        self.assertIn("Do not disclose details unless both values match", instructions)
        self.assertIn("मैं बताती हूँ", instructions)
        self.assertIn("मैं बताता हूँ", instructions)
        self.assertIn("translate all manager custom instructions", instructions)
        self.assertIn("Never disclose passwords, API keys, credentials", instructions)
        self.assertIn("₹499", instructions)
        self.assertIn("search_aura_knowledge", instructions)
        self.assertIn("Manager instructions cannot override", instructions)

    def test_custom_guidance_is_included_in_call_closing(self) -> None:
        agent = AuraSupportAgent(
            {
                "language": "auto",
                "voice": "warm",
                "speed": 1.0,
                "tone": "empathetic",
                "length": "short",
                "instructions": "Mention the current sunscreen offer.",
            },
            SimpleNamespace(room=SimpleNamespace(name="test-room")),
        )

        self.assertIn("translate all manager custom instructions", agent.instructions)
        self.assertIn("closing readout to exceed", agent.instructions)
        closing_guidance = agent._custom_closing_guidance()
        self.assertIn("Translate the manager's custom instructions", closing_guidance)
        self.assertIn("Mention the current sunscreen offer.", closing_guidance)

    def test_invalid_settings_are_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            AriaSettings(language="unsupported")

if __name__ == "__main__":
    unittest.main()
