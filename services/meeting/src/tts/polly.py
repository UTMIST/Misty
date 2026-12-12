"""Amazon Polly adapter for the dev speech spike (measurement, #334).

boto3 is imported lazily so tests and every other code path stay free of it.
"""

from src.tts.spike import SpeechProviderError

_CHUNK_BYTES = 4096


def create_polly_synthesizer(region: str):
    """Returns ``synthesize(text=, voice=, engine=)``, yielding Ogg Opus chunks
    at 48 kHz -- the only rate Polly offers for that format, and Discord's own."""
    client = None

    def synthesize(*, text: str, voice: str, engine: str):
        nonlocal client
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            if client is None:
                client = boto3.client("polly", region_name=region)
            response = client.synthesize_speech(
                Engine=engine,
                OutputFormat="ogg_opus",
                SampleRate="48000",
                Text=text,
                TextType="text",
                VoiceId=voice,
            )
            yield from response["AudioStream"].iter_chunks(_CHUNK_BYTES)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code") or "ClientError"
            raise SpeechProviderError(str(code)) from None
        except BotoCoreError as exc:
            raise SpeechProviderError(type(exc).__name__) from None

    return synthesize
