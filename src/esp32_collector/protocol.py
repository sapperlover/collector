"""Collector WebSocket media packets and text input messages."""

from dataclasses import dataclass
import json
import struct


HEADER_LENGTH = struct.Struct("!I")
VERSION = 1
MAX_HEADER_BYTES = 16 * 1024
MAX_INPUT_BYTES = 8192
MAX_INPUT_CHARS = 4096
AUDIO_RATE = 16000
OUTPUT_AUDIO_RATE = 24000
AUDIO_QUEUE_SIZE = 50


def encode_packet(header: dict, body: bytes) -> bytes:
    encoded = json.dumps({"version": VERSION, **header}, separators=(",", ":")).encode("utf-8")
    return HEADER_LENGTH.pack(len(encoded)) + encoded + body


def encode_frame(
    stream_id: str,
    frame_id: int,
    timestamp_ns: int,
    camera_timestamp: str | None,
    jpeg: bytes,
) -> bytes:
    return encode_packet(
        {
            "stream_id": stream_id,
            "frame_id": frame_id,
            "timestamp_ns": timestamp_ns,
            "camera_timestamp": camera_timestamp,
        },
        jpeg,
    )


def decode_packet(packet: bytes) -> tuple[dict, memoryview]:
    if len(packet) < HEADER_LENGTH.size:
        raise ValueError("Missing frame header length")
    (header_size,) = HEADER_LENGTH.unpack_from(packet)
    start = HEADER_LENGTH.size
    end = start + header_size
    if not 0 < header_size <= MAX_HEADER_BYTES or end >= len(packet):
        raise ValueError("Invalid media header length or empty body")
    header = json.loads(packet[start:end])
    if not isinstance(header, dict) or type(header.get("version")) is not int or header["version"] != VERSION:
        raise ValueError("Unsupported frame format")
    return header, memoryview(packet)[end:]


def decode_frame(packet: bytes) -> tuple[dict, memoryview]:
    header, body = decode_packet(packet)
    if header.get("kind", "image") != "image":
        raise ValueError("Expected an image frame")
    return header, body


def stream_identity(header: dict) -> str:
    value = header.get("stream_id")
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("Invalid stream_id")
    return value


@dataclass(frozen=True)
class AudioFrame:
    stream_id: str
    audio_seq: int
    timestamp_ns: int
    pcm: memoryview

    @classmethod
    def from_media(cls, header: dict, body: memoryview, *, output: bool = False):
        rate, encoding, size = (OUTPUT_AUDIO_RATE, "f32le", 4) if output else (AUDIO_RATE, "s16le", 2)
        if (header.get("kind") != "audio" or header.get("encoding") != encoding
                or type(header.get("sample_rate")) is not int or header["sample_rate"] != rate
                or type(header.get("channels")) is not int or header["channels"] != 1
                or not 0 < len(body) <= rate * size or len(body) % size):
            raise ValueError("Unsupported PCM format or length")
        sequence, timestamp = header.get("audio_seq"), header.get("timestamp_ns")
        if type(sequence) is not int or not 1 <= sequence < 2**63:
            raise ValueError("Invalid audio_seq")
        if type(timestamp) is not int or not 0 <= timestamp < 2**63:
            raise ValueError("Invalid audio timestamp")
        return cls(stream_identity(header), sequence, timestamp, body)


def encode_audio(stream_id: str, sequence: int, timestamp_ns: int, pcm: bytes, *, output: bool = False) -> bytes:
    return encode_packet({
        "kind": "audio", "stream_id": stream_id, "audio_seq": sequence, "timestamp_ns": timestamp_ns,
        "sample_rate": OUTPUT_AUDIO_RATE if output else AUDIO_RATE, "channels": 1,
        "encoding": "f32le" if output else "s16le",
    }, pcm)


def encode_stream_end(stream_id: str) -> str:
    return json.dumps({"version": VERSION, "type": "input.end", "stream_id": stream_id})


def decode_input(raw: str) -> dict:
    if len(raw.encode("utf-8")) > MAX_INPUT_BYTES:
        raise ValueError("Text input exceeds message size limit")
    event = json.loads(raw)
    if not isinstance(event, dict) or type(event.get("version")) is not int or event["version"] != VERSION:
        raise ValueError("Unsupported input format")
    return event


@dataclass(frozen=True)
class TextInput:
    stream_id: str
    request_id: str
    text: str

    def encode(self) -> str:
        return json.dumps({
            "version": VERSION, "type": "input.text", "stream_id": self.stream_id,
            "request_id": self.request_id, "payload": {"text": self.text},
        }, separators=(",", ":"), ensure_ascii=False)

    @classmethod
    def from_message(cls, raw: str):
        return cls.from_event(decode_input(raw))

    @classmethod
    def from_event(cls, event: dict):
        if event.get("type") != "input.text":
            raise ValueError("Unsupported text input")
        payload, request_id = event.get("payload"), event.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
            raise ValueError("Invalid request_id")
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str) or not 0 < len(text.strip()) <= MAX_INPUT_CHARS:
            raise ValueError(f"Expected 1–{MAX_INPUT_CHARS} characters in payload.text")
        return cls(stream_identity(event), request_id, text.strip())
