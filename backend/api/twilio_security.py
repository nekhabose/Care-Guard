"""
Twilio request authentication.

Twilio signs every webhook, and the ConversationRelay WebSocket handshake, with
an X-Twilio-Signature header computed from our auth token, the exact URL it was
given, and any form parameters.

The URL is rebuilt from our public settings because the host and scheme on the
incoming request are not reliable behind a proxy. Rejections log only the
reason: the form carries the patient's phone number.
"""
import logging

from fastapi import HTTPException, Request, WebSocket, WebSocketException, status
from starlette.datastructures import FormData
from twilio.request_validator import RequestValidator

from config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


def conversation_url(session_id: str) -> str:
    """Public WebSocket URL for a session. Twilio signs exactly this string."""
    return f"wss://{settings.domain}/twilio/ws/{session_id}"


def _is_authentic(url: str, params: FormData | dict, signature: str | None) -> bool:
    if not settings.twilio_auth_token:
        # An empty token is a key anyone can sign with, so never accept it.
        logger.error("Rejected Twilio request: TWILIO_AUTH_TOKEN is not configured")
        return False
    if not signature:
        logger.warning("Rejected Twilio request: signature missing")
        return False
    if not RequestValidator(settings.twilio_auth_token).validate(url, params, signature):
        logger.warning("Rejected Twilio request: signature invalid")
        return False
    return True


async def verified_twilio_form(request: Request) -> FormData:
    """Return the webhook's form parameters, or respond 403 if not from Twilio."""
    url = f"{settings.base_url}{request.url.path}"
    if request.url.query:
        url += f"?{request.url.query}"
    form = await request.form()
    if not _is_authentic(url, form, request.headers.get("X-Twilio-Signature")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Invalid Twilio signature")
    return form


async def verify_twilio_handshake(websocket: WebSocket, session_id: str) -> None:
    """Refuse the WebSocket before it is accepted if not opened by Twilio."""
    if not _is_authentic(
        conversation_url(session_id), {}, websocket.headers.get("X-Twilio-Signature")
    ):
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION)
