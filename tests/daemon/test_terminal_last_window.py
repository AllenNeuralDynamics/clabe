"""The terminal host tells the run when its last window leaves, so closing the window at the closing screen ends it.

Runs anywhere: the host is built without a pseudo console, and its windows are socket pairs.
"""

import socket
import threading
import time

from clabe.daemon import _terminal


def _host(on_last_leave, grace: float = 0.2) -> _terminal._Host:
    host = object.__new__(_terminal._Host)  # no pseudo console: only the windows are exercised
    host.token = "t0k"
    host._lock = threading.Lock()
    host._windows = []
    host._on_last_leave = on_last_leave
    host._leave_grace = grace
    return host


def _window(host: _terminal._Host) -> socket.socket:
    """Connects a window to ``host``; returns the window's end."""
    ours, theirs = socket.socketpair()
    threading.Thread(target=host._serve_window, args=(theirs,), daemon=True).start()
    ours.sendall(b"t0k\n")
    deadline = time.monotonic() + 5
    while theirs not in host._windows and time.monotonic() < deadline:
        time.sleep(0.01)
    return ours


def test_the_run_is_told_once_its_last_window_leaves():
    left = threading.Event()
    host = _host(left.set)
    first, second = _window(host), _window(host)
    first.close()
    assert not left.wait(0.5)  # a window is still there
    second.close()
    assert left.wait(5)


def test_a_window_that_comes_back_within_the_grace_keeps_the_run():
    left = threading.Event()
    host = _host(left.set, grace=0.5)
    _window(host).close()
    again = _window(host)
    assert not left.wait(1.0)
    again.close()
    assert left.wait(5)


def test_a_failing_callback_does_not_break_the_host():
    def boom():
        raise RuntimeError("no run")

    host = _host(boom, grace=0.0)
    _window(host).close()
    time.sleep(0.2)
    assert host._windows == []


def test_close_session_posts_to_the_run(monkeypatch):
    calls = []

    class _Answer:
        status_code = 200

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return _Answer()

    monkeypatch.setattr("httpx.post", post)
    _terminal.close_session("http://127.0.0.1:1/api/close", "tok")()
    url, kwargs = calls[0]
    assert url == "http://127.0.0.1:1/api/close"
    assert kwargs["headers"] == {"Authorization": "Bearer tok"}
    assert kwargs["json"] == {"client": "window"}
