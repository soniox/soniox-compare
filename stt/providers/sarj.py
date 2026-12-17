import asyncio
import json
import re
from typing import Any

import websockets

from config import get_language_mapping
from providers.base import (
    BaseProvider,
    ProviderError,
)
from providers.config import (
    FeatureStatus,
    ProviderConfig,
    SupportedFeatures,
)
from utils import make_part

# The native stream accepts at most 50 distinct keywords, each up to 50
# characters, and rejects brackets, braces, angle brackets and backslashes.
MAX_KEYWORDS = 50
MAX_KEYWORD_CHARS = 50
_KEYWORD_FORBIDDEN = re.compile(r"[\[\]{}<>\\]")

# The handshake is acknowledged with a JSON object before any audio is sent.
HANDSHAKE_TIMEOUT_SEC = 10


class SarjProvider(BaseProvider):
    """Sarj STT v2 over its native streaming WebSocket.

    Protocol (https://platform-docs.sarj.ai/speech-to-text): send a JSON
    handshake, wait for its acknowledgement, then stream binary PCM16. Results
    arrive as `{"Transcript": {"Results": [...]}}`; a partial is replaced by the
    next message with the same `ResultId`, and `IsPartial: false` closes it.
    """

    name = "sarj"

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        self.websocket: websockets.ClientConnection | None = None
        self.client_queue: asyncio.Queue[bytes | str] = asyncio.Queue(maxsize=100)
        self._sender: asyncio.Task[Any] | None = None
        self._receiver: asyncio.Task[Any] | None = None

    def get_lang_cfg(self) -> str | None:
        """The `language` handshake field, or None for automatic decoding.

        Without a language the model decodes Arabic, English and mixed
        Arabic-English automatically. Urdu must be requested explicitly, and
        `en` restricts decoding to English. Arabic is the automatic default,
        so an `ar` hint sends no field at all.
        """
        hints = self.config.params.language_hints
        if len(hints) == 0:
            return None
        lang_mapping = get_language_mapping("sarj")
        lang_hint = hints[0]
        if lang_hint not in lang_mapping:
            raise ProviderError(f"Language {lang_hint} not supported by Sarj.")
        language = lang_mapping[lang_hint]
        return None if language == "ar" else language

    def _keywords(self) -> list[str]:
        """Keyword terms from the shared free-text context field, split on the
        same separators `providers/google.py` uses for custom vocabulary."""
        raw = self.config.params.context
        if not raw:
            return []
        terms: list[str] = []
        for chunk in re.split(r"[\n,;]+", raw):
            term = chunk.strip()
            if (
                term
                and term not in terms
                and len(term) <= MAX_KEYWORD_CHARS
                and not _KEYWORD_FORBIDDEN.search(term)
            ):
                terms.append(term)
        return terms[:MAX_KEYWORDS]

    async def connect(self) -> None:
        if self._is_connected:
            return

        warnings = self.validate_provider_capabilities("Sarj")
        for warning in warnings:
            await self.host_queue.put(warning)

        try:
            self.error = None
            handshake: dict[str, Any] = {
                "sample_rate": self.config.common.sample_rate,
            }
            language = self.get_lang_cfg()
            if language:
                handshake["language"] = language
            keywords = self._keywords()
            if keywords:
                handshake["keywords"] = keywords
            if self.config.params.enable_endpoint_detection:
                # End-of-turn scoring replaces the fixed VAD silence window;
                # the two cannot be combined in one handshake.
                handshake["eou"] = True

            headers = {"Authorization": f"Bearer {self.config.service.api_key}"}
            self.websocket = await websockets.connect(
                self.config.service.websocket_url, additional_headers=headers
            )
            await self.websocket.send(json.dumps(handshake))
            ack = await asyncio.wait_for(self.websocket.recv(), HANDSHAKE_TIMEOUT_SEC)
            self.emit_raw(ack)
            ack_data = json.loads(ack)
            if not isinstance(ack_data, dict) or "session_id" not in ack_data:
                raise ProviderError(f"Unexpected handshake reply: {ack}")

            self._is_connected = True
            self._sender = asyncio.create_task(self._send_loop())
            self._receiver = asyncio.create_task(self._recv_loop())
        except Exception as ex:
            self.error = ex
            if self.websocket:
                await self.websocket.close()
            raise ProviderError(f"{ex}")

    async def disconnect(self) -> None:
        self._is_connected = False
        self.host_queue.put_nowait(None)
        if self._sender:
            self._sender.cancel()
        if self._receiver:
            self._receiver.cancel()
        if self.websocket:
            await self.websocket.close()

    async def send(self, data: bytes | str) -> None:
        if self.error is not None:
            raise self.error
        if not self._is_connected:
            raise ProviderError("Not connected.")
        try:
            self.client_queue.put_nowait(data)
        except asyncio.QueueFull:
            self.error = ProviderError("Queue full: disconnecting.")
            await self.disconnect()
            raise self.error

    async def send_end(self) -> None:
        # `end_stream` finalizes the open utterance; the server then closes
        # the socket with code 1000.
        if self.websocket:
            self.client_queue.put_nowait(json.dumps({"action": "end_stream"}))

    async def _send_loop(self):
        while self._is_connected:
            msg = await self.client_queue.get()
            if not self.websocket:
                break
            try:
                await self.websocket.send(msg)
            except Exception as ex:
                self.error = ex
                await self._handle_error(f"Sender error: {ex}")
                break

    async def _recv_loop(self):
        try:
            async for resp in self.websocket:
                self.emit_raw(resp)
                data = json.loads(resp)
                if not isinstance(data, dict):
                    continue
                if "Transcript" in data and isinstance(data["Transcript"], dict):
                    await self._handle_transcript(data["Transcript"])
                elif "error" in data:
                    error = data["error"]
                    message = (
                        error.get("message", str(error))
                        if isinstance(error, dict)
                        else str(error)
                    )
                    await self._handle_error(message)
                    break
                # Other events (EagerEndOfTurn drafts, VAD events) carry no
                # text the comparison needs: only finals and partials render.
            # Normal closure after end_stream: nothing left to say.
            await self.disconnect()
        except websockets.ConnectionClosedOK:
            await self.disconnect()
        except Exception as ex:
            self.error = ex
            await self._handle_error(f"Receiver error: {ex}")

    async def _handle_transcript(self, transcript: dict) -> None:
        parts: list[dict[str, Any]] = []
        for result in transcript.get("Results") or []:
            alternatives = result.get("Alternatives") or []
            text = alternatives[0].get("Transcript", "") if alternatives else ""
            is_final = not result.get("IsPartial", True)
            if not text:
                continue
            parts.append(make_part(text=text + (" " if is_final else ""), is_final=is_final))
            if (
                is_final
                and self.config.params.enable_endpoint_detection
                and result.get("EndOfTurn") is True
            ):
                parts.append(make_part(text=" <end>", is_final=True))
        if not parts:
            return
        await self.host_queue.put(
            {
                "type": "data",
                "provider": self.name,
                "parts": parts,
            }
        )

    async def _handle_error(self, ex):
        await self.host_queue.put(
            {
                "type": "error",
                "provider": self.name,
                "error_message": str(ex),
            }
        )
        await self.disconnect()

    @staticmethod
    def get_available_features():
        supported = FeatureStatus.supported()
        unsupported = FeatureStatus.unsupported()
        return SupportedFeatures(
            name="Sarj",
            model="sarj-stt-v2",
            single_multilingual_model=FeatureStatus.supported(
                comment="With no language set, one model decodes Arabic, "
                "English and mixed Arabic-English. Urdu needs an explicit "
                "language.",
            ),
            language_hints=FeatureStatus.partial(
                comment="`en` restricts decoding to English and `ur` selects "
                "Urdu; an Arabic hint keeps automatic Arabic/English decoding.",
            ),
            # Automatic decoding covers Arabic and English, not Urdu.
            auto_detect_covers_all_languages=False,
            language_identification=unsupported,
            speaker_diarization=unsupported,
            customization=FeatureStatus.supported(
                comment="The context is sent as `keywords`, split on line "
                f"breaks, commas and semicolons (first {MAX_KEYWORDS} terms "
                f"of up to {MAX_KEYWORD_CHARS} characters).",
            ),
            timestamps=unsupported,
            confidence_scores=unsupported,
            real_time_latency_config=unsupported,
            endpoint_detection=FeatureStatus.supported(
                comment="Sends `eou: true`; a final with `EndOfTurn: true` "
                "marks the endpoint.",
            ),
            manual_finalization=supported,
        )
