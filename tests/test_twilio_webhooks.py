"""
Twilio webhook authentication and call-status recording.

Hermetic: signatures are computed locally with a fake auth token, the session
store is in memory, and nothing contacts Twilio.
"""
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator

import api.routes.twilio_voice as twilio_voice
import tasks.outreach as outreach_task
from config import get_settings
from database import get_db
from main import app

AUTH_TOKEN = "test-auth-token"
BASE_URL = "https://calls.example.test"
DOMAIN = "calls.example.test"
CALL_SID = "CA00000000000000000000000000000001"
PATIENT_PHONE = "+15550001111"


def sign(url: str, params: dict | None = None, token: str = AUTH_TOKEN) -> str:
    return RequestValidator(token).compute_signature(url, params or {})


@pytest.fixture(autouse=True)
def twilio_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "twilio_auth_token", AUTH_TOKEN)
    monkeypatch.setattr(settings, "base_url", BASE_URL)
    monkeypatch.setattr(settings, "domain", DOMAIN)
    return settings


@pytest.fixture
def call_session():
    return SimpleNamespace(
        id=uuid.uuid4(),
        patient_id=uuid.uuid4(),
        discharge_id=uuid.uuid4(),
        status="scheduled",
        twilio_call_sid=None,
    )


@pytest.fixture
def store(monkeypatch, call_session):
    """In-memory stand-in for SessionRepository; records every update."""
    updates: list[dict] = []

    class FakeSessionRepository:
        def __init__(self, db):
            pass

        async def get(self, id):
            return call_session if id == call_session.id else None

        async def get_by_twilio_sid(self, call_sid):
            return call_session if call_sid == call_session.twilio_call_sid else None

        async def update(self, session, **kwargs):
            updates.append(kwargs)
            for key, value in kwargs.items():
                setattr(session, key, value)
            return session

    monkeypatch.setattr(twilio_voice, "SessionRepository", FakeSessionRepository)

    async def fake_db():
        yield None

    app.dependency_overrides[get_db] = fake_db
    yield updates
    app.dependency_overrides.pop(get_db, None)


def status_form(call_status: str) -> dict:
    # CallerName is blank on purpose: Twilio signs empty parameters too.
    return {
        "CallSid": CALL_SID,
        "CallStatus": call_status,
        "To": PATIENT_PHONE,
        "CallerName": "",
    }


async def post_status(client, session_id, form, signature="valid"):
    path = f"/twilio/status?session_id={session_id}"
    headers = {}
    if signature == "valid":
        headers["X-Twilio-Signature"] = sign(BASE_URL + path, form)
    elif signature is not None:
        headers["X-Twilio-Signature"] = signature
    return await client.post(path, data=form, headers=headers)


# -------------------- /twilio/twiml --------------------

@pytest.mark.asyncio
async def test_twiml_accepts_valid_signature(client):
    path = f"/twilio/twiml?session_id={uuid.uuid4()}"
    form = {"CallSid": CALL_SID, "To": PATIENT_PHONE}
    res = await client.post(
        path, data=form, headers={"X-Twilio-Signature": sign(BASE_URL + path, form)}
    )
    assert res.status_code == 200
    assert f"wss://{DOMAIN}/twilio/ws/" in res.text


@pytest.mark.parametrize("headers", [{}, {"X-Twilio-Signature": "bogus"}])
@pytest.mark.asyncio
async def test_twiml_rejects_missing_or_invalid_signature(client, headers):
    res = await client.post(
        f"/twilio/twiml?session_id={uuid.uuid4()}", data={"CallSid": CALL_SID}, headers=headers
    )
    assert res.status_code == 403


@pytest.mark.asyncio
async def test_twiml_rejects_signature_for_another_session(client):
    signed = f"/twilio/twiml?session_id={uuid.uuid4()}"
    res = await client.post(
        f"/twilio/twiml?session_id={uuid.uuid4()}",
        headers={"X-Twilio-Signature": sign(BASE_URL + signed)},
    )
    assert res.status_code == 403


# -------------------- /twilio/status: authentication --------------------

@pytest.mark.parametrize("signature", [None, "", "bogus"])
@pytest.mark.asyncio
async def test_status_rejects_missing_or_invalid_signature(client, store, call_session, signature):
    res = await post_status(client, call_session.id, status_form("completed"), signature)
    assert res.status_code == 403
    assert store == []


@pytest.mark.asyncio
async def test_status_rejects_tampered_form(client, store, call_session):
    path = f"/twilio/status?session_id={call_session.id}"
    signature = sign(BASE_URL + path, status_form("failed"))
    res = await post_status(client, call_session.id, status_form("completed"), signature)
    assert res.status_code == 403
    assert store == []


@pytest.mark.asyncio
async def test_status_rejects_signature_made_with_another_token(client, store, call_session):
    path = f"/twilio/status?session_id={call_session.id}"
    form = status_form("completed")
    signature = sign(BASE_URL + path, form, token="someone-elses-token")
    res = await post_status(client, call_session.id, form, signature)
    assert res.status_code == 403
    assert store == []


@pytest.mark.asyncio
async def test_status_fails_closed_without_auth_token(client, store, call_session, twilio_settings, monkeypatch):
    monkeypatch.setattr(twilio_settings, "twilio_auth_token", "")
    path = f"/twilio/status?session_id={call_session.id}"
    form = status_form("completed")
    # Signed with the empty key, which anyone could do.
    res = await post_status(client, call_session.id, form, sign(BASE_URL + path, form, token=""))
    assert res.status_code == 403
    assert store == []


# -------------------- /twilio/status: recording --------------------

@pytest.mark.parametrize(
    ("call_status", "expected"),
    [
        ("completed", "completed"),
        ("busy", "no_answer"),
        ("no-answer", "no_answer"),
        ("failed", "failed"),
        ("canceled", "failed"),
    ],
)
@pytest.mark.asyncio
async def test_final_status_is_recorded(client, store, call_session, call_status, expected):
    res = await post_status(client, call_session.id, status_form(call_status))
    assert res.status_code == 200
    assert call_session.status == expected
    assert call_session.twilio_call_sid == CALL_SID


@pytest.mark.parametrize(
    "call_status", ["queued", "initiated", "ringing", "in-progress", "something-new", ""]
)
@pytest.mark.parametrize("current", ["scheduled", "in_progress", "completed", "no_answer"])
@pytest.mark.asyncio
async def test_non_final_or_unknown_status_changes_nothing(
    client, store, call_session, call_status, current
):
    call_session.status = current
    res = await post_status(client, call_session.id, status_form(call_status))
    assert res.status_code == 200
    assert call_session.status == current
    assert store == []


@pytest.mark.asyncio
async def test_status_falls_back_to_call_sid(client, store, call_session):
    """Calls placed before the callback URL carried session_id still resolve."""
    call_session.twilio_call_sid = CALL_SID
    form = status_form("completed")
    res = await client.post(
        "/twilio/status",
        data=form,
        headers={"X-Twilio-Signature": sign(f"{BASE_URL}/twilio/status", form)},
    )
    assert res.status_code == 200
    assert call_session.status == "completed"


@pytest.mark.asyncio
async def test_status_for_unknown_session_is_acknowledged(client, store):
    res = await post_status(client, uuid.uuid4(), status_form("completed"))
    assert res.status_code == 200
    assert store == []


@pytest.mark.parametrize("signature", ["valid", "bogus"])
@pytest.mark.parametrize("call_status", ["completed", "ringing", "something-new"])
@pytest.mark.asyncio
async def test_phone_number_is_never_logged(client, store, call_session, caplog, signature, call_status):
    caplog.set_level(logging.DEBUG)
    await post_status(client, call_session.id, status_form(call_status), signature)
    assert PATIENT_PHONE not in caplog.text
    assert PATIENT_PHONE.lstrip("+") not in caplog.text


# -------------------- WebSocket handshake --------------------

@pytest.fixture
def started_calls(monkeypatch, store):
    """Replace the agent pipeline so a socket can open without an LLM."""
    calls: list[dict] = []
    agent = SimpleNamespace(
        run=AsyncMock(), end_call=AsyncMock(), inject_patient_input=AsyncMock()
    )

    class FakeOutreachService:
        def __init__(self, **kwargs):
            pass

        async def start_call(self, **kwargs):
            calls.append(kwargs)
            return agent

        async def complete_call(self, session_id):
            pass

    monkeypatch.setattr(twilio_voice, "OutreachService", FakeOutreachService)
    for name in ("PatientRepository", "DischargeRepository"):
        monkeypatch.setattr(
            twilio_voice, name, lambda db: SimpleNamespace(get=AsyncMock(return_value=None))
        )
    return calls


def ws_path(session_id) -> str:
    return f"/twilio/ws/{session_id}"


def test_websocket_accepts_valid_signature_and_records_call_sid(started_calls, call_session):
    path = ws_path(call_session.id)
    # Twilio signs the wss:// URL from the TwiML, with no parameters.
    headers = {"X-Twilio-Signature": sign(f"wss://{DOMAIN}{path}")}
    with TestClient(app).websocket_connect(path, headers=headers) as ws:
        ws.send_json({"type": "setup", "sessionId": "VX1", "callSid": CALL_SID})
        ws.send_json({"type": "disconnect"})
    assert [c["twilio_call_sid"] for c in started_calls] == [CALL_SID]


def _connect_and_expect_rejection(path, headers):
    with (
        pytest.raises(WebSocketDisconnect) as exc,
        TestClient(app).websocket_connect(path, headers=headers),
    ):
        pytest.fail("handshake was accepted")
    assert exc.value.code == 1008


@pytest.mark.parametrize("headers", [{}, {"X-Twilio-Signature": "bogus"}])
def test_websocket_rejects_missing_or_invalid_signature(started_calls, call_session, headers):
    _connect_and_expect_rejection(ws_path(call_session.id), headers)
    assert started_calls == []


def test_websocket_rejects_signature_for_another_session(started_calls, call_session):
    signature = sign(f"wss://{DOMAIN}{ws_path(uuid.uuid4())}")
    _connect_and_expect_rejection(
        ws_path(call_session.id), {"X-Twilio-Signature": signature}
    )
    assert started_calls == []


def test_websocket_fails_closed_without_auth_token(started_calls, call_session, twilio_settings, monkeypatch):
    monkeypatch.setattr(twilio_settings, "twilio_auth_token", "")
    path = ws_path(call_session.id)
    _connect_and_expect_rejection(
        path, {"X-Twilio-Signature": sign(f"wss://{DOMAIN}{path}", token="")}
    )
    assert started_calls == []


# -------------------- Outbound call --------------------

@pytest.mark.asyncio
async def test_outbound_call_status_callback_carries_session_id(monkeypatch):
    """An unanswered call never opens the WebSocket, so the callback URL is the
    only thing that ties its status to a session."""
    client = MagicMock()
    client.calls.create.return_value = SimpleNamespace(sid=CALL_SID)
    monkeypatch.setattr(outreach_task, "Client", MagicMock(return_value=client))
    monkeypatch.setattr(outreach_task, "AsyncSessionLocal", MagicMock(return_value=AsyncMock()))
    patient = SimpleNamespace(phone_enc=PATIENT_PHONE)
    monkeypatch.setattr(
        outreach_task,
        "PatientRepository",
        lambda db: SimpleNamespace(get=AsyncMock(return_value=patient)),
    )
    session_id = str(uuid.uuid4())
    await outreach_task._initiate(session_id, str(uuid.uuid4()))
    kwargs = client.calls.create.call_args.kwargs
    assert kwargs["status_callback"] == f"{BASE_URL}/twilio/status?session_id={session_id}"
