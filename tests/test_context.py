"""会话图片上下文存储的隔离、容量、过期与淘汰行为。"""

import importlib

import pytest

CONTEXT = "data.plugins.astrbot_plugin_imgsearch.imgsearch.context"
IMAGES = "data.plugins.astrbot_plugin_imgsearch.imgsearch.images"


@pytest.fixture
def store(runtime):
    context = importlib.import_module(CONTEXT)
    images = importlib.import_module(IMAGES)
    return context.ImageContext(), images.Attachment


def _record(store, Attachment, origin, name, *, sender="100", now=0.0, **limits):
    merged = {"max_images": 20, "ttl_seconds": 0, "max_sessions": 200, **limits}
    store.record(origin, sender, Attachment(f"https://img.invalid/{name}", f"https://img.invalid/{name}"), now=now, **merged)


def test_latest_is_per_session_and_most_recent(store):
    context, Attachment = store
    _record(context, Attachment, "group-a", "1.png", now=1)
    _record(context, Attachment, "group-a", "2.png", now=2)
    _record(context, Attachment, "group-b", "3.png", now=3)
    latest = context.latest("group-a", "100", ttl_seconds=0, now=4)
    assert latest.attachment.reference.endswith("2.png") and latest.sender_id == "100"
    assert context.latest("group-b", "100", ttl_seconds=0, now=4).attachment.reference.endswith("3.png")
    assert context.latest("group-c", "100", ttl_seconds=0, now=4) is None


def test_max_images_drops_oldest(store):
    context, Attachment = store
    for index in range(4):
        _record(context, Attachment, "s", f"{index}.png", now=index, max_images=2)
    assert context.latest("s", "100", ttl_seconds=0, now=9).attachment.reference.endswith("3.png")
    assert len(context._sessions["s"]) == 2


def test_ttl_expires_old_images(store):
    context, Attachment = store
    _record(context, Attachment, "s", "a.png", now=100)
    assert context.latest("s", "100", ttl_seconds=10, now=109) is not None
    assert context.latest("s", "100", ttl_seconds=10, now=111) is None
    _record(context, Attachment, "s", "b.png", now=100)
    assert context.latest("s", "100", ttl_seconds=0, now=10**9) is not None


def test_max_sessions_evicts_least_recently_used(store):
    context, Attachment = store
    _record(context, Attachment, "s1", "a.png", now=1, max_sessions=2)
    _record(context, Attachment, "s2", "b.png", now=2, max_sessions=2)
    assert context.latest("s1", "100", ttl_seconds=0, now=3) is not None
    _record(context, Attachment, "s3", "c.png", now=4, max_sessions=2)
    assert context.latest("s2", "100", ttl_seconds=0, now=5) is None
    assert context.latest("s1", "100", ttl_seconds=0, now=5) is not None
    assert context.latest("s3", "100", ttl_seconds=0, now=5) is not None


def test_same_image_recorded_twice_keeps_one_entry(store):
    context, Attachment = store
    _record(context, Attachment, "s", "a.png", now=1)
    _record(context, Attachment, "s", "a.png", now=2)
    assert len(context._sessions["s"]) == 1
    assert context.latest("s", "100", ttl_seconds=0, now=3).captured_at == 2

def test_same_attachment_keeps_both_senders(store):
    context, attachment = store
    _record(context, attachment, "group", "same.png", now=1)
    _record(context, attachment, "group", "same.png", sender="101", now=2)
    assert context.latest("group", "100", ttl_seconds=0, now=3).captured_at == 1
    assert context.latest("group", "101", ttl_seconds=0, now=3).captured_at == 2
    assert context.latest("group", "102", ttl_seconds=0, now=3) is None
