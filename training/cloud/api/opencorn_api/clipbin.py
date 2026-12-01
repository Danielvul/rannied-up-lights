"""clip.bin: the camera's upload. A run of frames, each:

  u32 LE jpeg_length, u32 LE t_ms, u8 score (0-100), then jpeg_length bytes of JPEG.
"""
import struct

MAX_CLIP_BYTES = 512 * 1024
MAX_FRAMES = 300
HEADER = struct.Struct("<IIB")


class BadClip(ValueError):
    pass


def unpack(data):
    """[(t_ms, score, jpeg_bytes), ...]. Raises BadClip on anything off."""
    if len(data) > MAX_CLIP_BYTES:
        raise BadClip(f"clip is {len(data)} bytes, max {MAX_CLIP_BYTES}")
    frames, pos = [], 0
    while pos < len(data):
        if len(data) - pos < HEADER.size:
            raise BadClip(f"cut off in a frame header at byte {pos}")
        length, t_ms, score = HEADER.unpack_from(data, pos)
        pos += HEADER.size
        if length < 4 or length > len(data) - pos:
            raise BadClip(f"frame {len(frames)} says {length} bytes, {len(data) - pos} left")
        jpeg = data[pos:pos + length]
        if jpeg[:2] != b"\xff\xd8":
            raise BadClip(f"frame {len(frames)} is not a JPEG")
        if score > 100:
            raise BadClip(f"frame {len(frames)} score {score} is over 100")
        frames.append((t_ms, score, jpeg))
        pos += length
        if len(frames) > MAX_FRAMES:
            raise BadClip(f"more than {MAX_FRAMES} frames")
    if not frames:
        raise BadClip("no frames")
    return frames


def pack(frames):
    """The reverse, for tests and tools: frames is [(t_ms, score, jpeg_bytes), ...]."""
    return b"".join(HEADER.pack(len(j), t, s) + j for t, s, j in frames)
