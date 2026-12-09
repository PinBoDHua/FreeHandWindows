"""Saving a session in one thread must not break a page's read of it in another (Windows sharing errors)."""
import json
import threading
import time

from freehand import session


def test_reading_session_metadata_while_it_is_replaced_never_raises(tmp_path):
    d = tmp_path / "session"
    (d / ".state").mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({"id": d.name, "title": "start", "cwd": str(tmp_path),
                                               "created": time.time()}))
    (d / ".state" / "meta.json").write_text(json.dumps({"turn": 0}))
    (d / "messages.json").write_text(json.dumps([{"items": 0, "commit": None, "text": "hi",
                                                 "time": time.time()}]))
    stop, errors = threading.Event(), []

    def writer():
        number = 0
        while not stop.is_set():
            number += 1
            session._atomic_write_json(d / "session.json", {
                "id": d.name, "title": f"t{number}", "cwd": str(tmp_path), "created": time.time()})
            session._atomic_write_json(d / ".state" / "meta.json", {"turn": number})

    def reader():
        try:
            while not stop.is_set():
                session.info(d)
        except BaseException as exc:       # noqa: BLE001 - the assertion reports it
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(2)]
    threads += [threading.Thread(target=reader) for _ in range(6)]
    for thread in threads:
        thread.start()
    time.sleep(2.0)
    stop.set()
    for thread in threads:
        thread.join(10)
    assert not errors, errors[:3]
    assert session.info(d)["title"].startswith("t")
