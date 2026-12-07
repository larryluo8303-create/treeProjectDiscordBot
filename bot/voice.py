"""Discord voice-note helpers shared by the listener and the gap-lesson flow."""

from __future__ import annotations

import os
import tempfile

import discord
import openai


def get_voice_attachment(message: discord.Message) -> discord.Attachment | None:
    """Return a Discord voice-note attachment only (not arbitrary audio files)."""
    for att in message.attachments:
        # Preferred: discord.py marks voice messages via duration + waveform.
        is_voice = getattr(att, "is_voice_message", None)
        if callable(is_voice) and is_voice():
            return att
        # Fallback for partial/cached payloads: Discord names them voice-message.*
        name = (att.filename or "").lower()
        ct = (att.content_type or "").lower()
        if name.startswith("voice-message") and (
            ct.startswith("audio/") or name.endswith((".ogg", ".mp3", ".m4a", ".wav", ".webm"))
        ):
            return att
    return None


async def transcribe_voice_attachment(
    openai_client: openai.AsyncOpenAI,
    voice_att: discord.Attachment,
    *,
    language: str | None = "zh",
) -> str:
    """Transcribe a voice note with Whisper. Returns the stripped text ('' if none)."""
    audio_bytes = await voice_att.read()
    suffix = ".ogg"
    if voice_att.filename:
        ext = os.path.splitext(voice_att.filename)[1]
        if ext:
            suffix = ext

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(audio_bytes)
        tmp_path = tmp.name

    try:
        with open(tmp_path, "rb") as f:
            kwargs: dict = {"model": "whisper-1", "file": f}
            if language:
                kwargs["language"] = language
            transcript = await openai_client.audio.transcriptions.create(**kwargs)
        return (transcript.text or "").strip()
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
