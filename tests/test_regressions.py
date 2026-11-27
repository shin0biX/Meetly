import os
import secrets
import tempfile
import unittest
from pathlib import Path

# Keep tests completely separate from backend/meetly.db.
_TEST_DIR = tempfile.TemporaryDirectory(prefix="meetly-tests-")
os.environ["MEETLY_DB_PATH"] = str(Path(_TEST_DIR.name) / "tests.db")
os.environ["MEETLY_SECRET_KEY"] = "unit-test-secret-key-0123456789abcdef"
os.environ["MEETLY_ACCESS_TOKEN_EXPIRE_MINUTES"] = "20"

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.main import app
from database import SessionLocal
from models import ChatMessage, Room, User, UserSession
from routes import realtime


class MeetlyRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app, raise_server_exceptions=False)

    def setUp(self):
        from routes import auth
        auth._rate_store.clear()
        self.username = f"u_{secrets.token_hex(6)}"
        self.client.post(
            "/auth/register",
            json={
                "username": self.username,
                "email": f"{self.username}@example.com",
                "password": "password123",
            },
        )
        self.tokens = self.client.post(
            "/auth/token",
            data={"username": self.username, "password": "password123"},
        ).json()
        self.headers = {"Authorization": f"Bearer {self.tokens['access_token']}"}

    def _create_room(self, code="testroom"):
        response = self.client.post("/rooms/", json={"code": code}, headers=self.headers)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["code"]

    def test_logout_revokes_access_and_refresh_immediately(self):
        self.assertEqual(self.client.get("/auth/me", headers=self.headers).status_code, 200)
        rotated = self.client.post(
            "/auth/refresh", json={"refresh_token": self.tokens["refresh_token"]}
        ).json()
        self.assertEqual(
            self.client.post(
                "/auth/logout", json={"refresh_token": self.tokens["refresh_token"]}
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get("/auth/me", headers=self.headers).status_code, 401)
        self.assertEqual(
            self.client.get(
                "/auth/me", headers={"Authorization": f"Bearer {rotated['access_token']}"}
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/auth/refresh", json={"refresh_token": rotated["refresh_token"]}
            ).status_code,
            401,
        )
        with SessionLocal() as db:
            user = db.query(User).filter(User.username == self.username).one()
            session = db.query(UserSession).filter(UserSession.user_id == user.id).first()
            self.assertIsNotNone(session)
            self.assertIsNotNone(session.revoked_at)

    def test_malformed_auth_is_a_clean_protocol_error(self):
        code = self._create_room("malformedroom")
        for payload in ([], "text", 42, None):
            with self.client.websocket_connect(
                f"/ws/{code}", headers={"origin": "http://localhost:5173"}
            ) as ws:
                ws.send_json(payload)
                with self.assertRaises(WebSocketDisconnect) as raised:
                    ws.receive_json()
                self.assertEqual(raised.exception.code, 4401)

    def test_chat_ack_history_and_owner_purge(self):
        code = self._create_room("chatroom")
        with self.client.websocket_connect(
            f"/ws/{code}", headers={"origin": "http://localhost:5173"}
        ) as ws:
            ws.send_json(
                {
                    "type": "auth",
                    "token": self.tokens["access_token"],
                    "connection_id": "chat-test",
                }
            )
            self.assertEqual(ws.receive_json()["type"], "joined")
            ws.send_json(
                {"type": "chat", "text": "persisted", "client_msg_id": "client-1"}
            )
            while True:
                message = ws.receive_json()
                if message.get("type") == "chat-ack":
                    break
            self.assertEqual(message["client_msg_id"], "client-1")
            self.assertTrue(message["persisted"])

            history = self.client.get(f"/rooms/{code}/messages", headers=self.headers)
            self.assertEqual(history.status_code, 200)
            self.assertEqual([m["text"] for m in history.json()], ["persisted"])
            self.assertEqual(
                self.client.delete(f"/rooms/{code}/messages", headers=self.headers).status_code,
                204,
            )
            self.assertEqual(self.client.get(f"/rooms/{code}/messages", headers=self.headers).json(), [])

    def test_owner_can_delete_room_and_history(self):
        code = self._create_room("deleteroom")
        with SessionLocal() as db:
            room = db.query(Room).filter(Room.code == code).one()
            user = db.query(User).filter(User.username == self.username).one()
            db.add(ChatMessage(room_id=room.id, user_id=user.id, sender_name=self.username, text="bye"))
            db.commit()
        response = self.client.delete(f"/rooms/{code}", headers=self.headers)
        self.assertEqual(response.status_code, 204, response.text)
        with SessionLocal() as db:
            self.assertIsNone(db.query(Room).filter(Room.code == code).first())
            self.assertEqual(db.query(ChatMessage).filter(ChatMessage.text == "bye").count(), 0)

    def test_logout_all_closes_established_socket(self):
        code = self._create_room("reauthroom")
        old_interval = realtime.WS_AUTH_RECHECK_SECONDS
        realtime.WS_AUTH_RECHECK_SECONDS = 0.01
        try:
            with self.client.websocket_connect(
                f"/ws/{code}", headers={"origin": "http://localhost:5173"}
            ) as ws:
                ws.send_json(
                    {
                        "type": "auth",
                        "token": self.tokens["access_token"],
                        "connection_id": "reauth-test",
                    }
                )
                self.assertEqual(ws.receive_json()["type"], "joined")
                self.assertEqual(
                    self.client.post("/auth/logout-all", headers=self.headers).status_code,
                    200,
                )
                with self.assertRaises(WebSocketDisconnect) as raised:
                    while True:
                        ws.receive_json()
                self.assertEqual(raised.exception.code, 4401)
        finally:
            realtime.WS_AUTH_RECHECK_SECONDS = old_interval

    def test_custom_room_code_minimum(self):
        self.assertEqual(
            self.client.post("/rooms/", json={"code": "abc"}, headers=self.headers).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/rooms/", json={"code": "abcdef"}, headers=self.headers).status_code,
            201,
        )

    def test_livekit_revocation_is_durably_queued(self):
        import asyncio
        from models import LiveKitRevocation
        from routes.livekit import remove_livekit_participant

        asyncio.run(remove_livekit_participant("lkroom", "identity"))
        with SessionLocal() as db:
            self.assertIsNotNone(db.query(LiveKitRevocation).filter(
                LiveKitRevocation.room_code == "lkroom",
                LiveKitRevocation.identity == "identity",
            ).first())
            db.query(LiveKitRevocation).filter(
                LiveKitRevocation.room_code == "lkroom",
                LiveKitRevocation.identity == "identity",
            ).delete()
            db.commit()

    def test_chat_retention_cap(self):
        code = self._create_room("retentionroom")
        old_cap = realtime.MAX_CHAT_MESSAGES_PER_ROOM
        realtime.MAX_CHAT_MESSAGES_PER_ROOM = 2
        try:
            with SessionLocal() as db:
                room = db.query(Room).filter(Room.code == code).one()
                user = db.query(User).filter(User.username == self.username).one()
                room_id, user_id = room.id, user.id
            for text in ("one", "two", "three"):
                realtime.persist_chat_in_thread(room_id, user_id, self.username, text)
            with SessionLocal() as db:
                texts = [m.text for m in db.query(ChatMessage).filter(ChatMessage.room_id == room_id).order_by(ChatMessage.id).all()]
                self.assertEqual(texts, ["two", "three"])
        finally:
            realtime.MAX_CHAT_MESSAGES_PER_ROOM = old_cap

    def test_turn_ticket_is_single_use(self):
        from routes.turn import issue_turn_ticket

        ticket = issue_turn_ticket("turnroom")
        first = self.client.get(
            "/turn/credentials",
            params={"room": "turnroom"},
            headers={"X-Meetly-Turn-Ticket": ticket},
        )
        self.assertEqual(first.status_code, 200, first.text)
        second = self.client.get(
            "/turn/credentials",
            params={"room": "turnroom"},
            headers={"X-Meetly-Turn-Ticket": ticket},
        )
        self.assertEqual(second.status_code, 403, second.text)


class WebSocketAdmissionTests(unittest.TestCase):
    def test_global_limit_rejects_during_handshake(self):
        import asyncio
        import ws_limits

        old_total = ws_limits._active_connections
        old_max = ws_limits.MAX_WS_CONNECTIONS
        ws_limits._active_connections = 0
        ws_limits.MAX_WS_CONNECTIONS = 1

        async def app(scope, receive, send):
            started.set()
            await release.wait()

        middleware = ws_limits.WebSocketAdmissionMiddleware(app)
        scope = {"type": "websocket", "path": "/ws/room", "client": ("127.0.0.1", 1)}
        started = asyncio.Event()
        release = asyncio.Event()

        async def run():
            sent = []
            async def send(message):
                sent.append(message)
            first = asyncio.create_task(middleware(scope, None, send))
            await started.wait()
            await middleware(scope, None, send)
            release.set()
            await first
            return sent

        try:
            sent = asyncio.run(run())
            self.assertEqual(sent, [{"type": "websocket.close", "code": 1013, "reason": "Server busy"}])
        finally:
            ws_limits._active_connections = old_total
            ws_limits.MAX_WS_CONNECTIONS = old_max


if __name__ == "__main__":
    unittest.main()
