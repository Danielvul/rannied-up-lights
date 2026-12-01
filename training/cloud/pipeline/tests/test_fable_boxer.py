"""FableBoxer: Claude models go to the Messages API, with autobox's picture, prompt and parsing."""
import asyncio
from types import SimpleNamespace as NS

import numpy as np
import pytest

from opencorn_pipeline import labelling


class FakeMessages:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    async def create(self, **kw):
        self.calls.append(kw)
        text, stop = self.replies.pop(0)
        return NS(stop_reason=stop, content=[NS(type="text", text=text)])


def boxer(*replies):
    fake = FakeMessages(replies)
    return labelling.FableBoxer("claude-fable-5-2", client=NS(messages=fake)), fake


def frame():
    return np.zeros((240, 320, 3), np.uint8)


def test_boxes_in_pixels_and_request_shape():
    b, fake = boxer(('{"bags": [{"x1": 100, "y1": 250, "x2": 300, "y2": 500}]}', "end_turn"))
    assert asyncio.run(b.box_frame(frame(), "find bags")) == [[32, 60, 96, 120]]
    call = fake.calls[0]
    assert call["model"] == "claude-fable-5-2" and call["max_tokens"] == 4096
    image, text = call["messages"][0]["content"]
    assert image["type"] == "image" and image["source"]["media_type"] == "image/jpeg"
    assert text["text"].startswith("find bags") and text["text"] != "find bags"   # JSON_HINT added


def test_no_bags():
    b, _ = boxer(('{"bags": []}', "end_turn"))
    assert asyncio.run(b.box_frame(frame(), "p")) == []


def test_unreadable_reply_is_asked_once_more():
    b, fake = boxer(("not json", "end_turn"), ('{"bags": []}', "end_turn"))
    assert asyncio.run(b.box_frame(frame(), "p")) == [] and len(fake.calls) == 2


def test_cut_off_reply_is_an_error():
    b, _ = boxer(("{", "max_tokens"))
    with pytest.raises(RuntimeError):
        asyncio.run(b.box_frame(frame(), "p"))


def test_make_boxer_picks_by_model(monkeypatch):
    made = []
    monkeypatch.setattr(labelling, "FableBoxer", lambda m: made.append(("fable", m)) or "F")
    assert labelling.make_boxer("claude-fable-5-2") == "F" and made == [("fable", "claude-fable-5-2")]
