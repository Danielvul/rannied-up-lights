import struct

import pytest

from conftest import jpeg
from opencorn_api import clipbin


def test_round_trip():
    frames = [(0, 0, jpeg(seed=1)), (33, 71, jpeg(500, 2)), (66, 100, jpeg(10, 3))]
    data = clipbin.pack(frames)
    assert data[:9] == struct.pack("<IIB", len(frames[0][2]), 0, 0)
    assert clipbin.unpack(data) == frames


@pytest.mark.parametrize("data, why", [
    (b"", "no frames"),
    (struct.pack("<II", 10, 0), "header"),
    (struct.pack("<IIB", 1000, 0, 0) + jpeg(10), "says 1000 bytes"),
    (struct.pack("<IIB", 6, 0, 0) + b"GIF89a", "not a JPEG"),
    (struct.pack("<IIB", 14, 0, 101) + jpeg(10), "over 100"),
    (clipbin.pack([(0, 0, jpeg())]) + b"\x01\x02", "header"),
])
def test_bad(data, why):
    with pytest.raises(clipbin.BadClip, match=why):
        clipbin.unpack(data)


def test_too_big():
    with pytest.raises(clipbin.BadClip, match="max"):
        clipbin.unpack(clipbin.pack([(0, 0, jpeg(clipbin.MAX_CLIP_BYTES))]))


def test_too_many_frames():
    with pytest.raises(clipbin.BadClip, match="frames"):
        clipbin.unpack(clipbin.pack([(i, 0, jpeg(4)) for i in range(clipbin.MAX_FRAMES + 1)]))
