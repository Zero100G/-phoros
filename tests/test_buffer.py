import numpy as np

from phoros.buffer import RingBuffer


def test_wraps_and_keeps_order():
    rb = RingBuffer(5, 2)
    for i in range(12):
        rb.append(float(i), np.array([i, -i]))
    t, v = rb.snapshot()
    assert t.tolist() == [7, 8, 9, 10, 11]
    assert v[:, 1].tolist() == [-7, -8, -9, -10, -11]
    assert rb.total_appended == 12
    assert rb.latest()[0] == 11


def test_window_and_duration_sizing():
    rb = RingBuffer.for_duration(30, 10, 5)
    assert rb.capacity == 300
    for i in range(100):
        rb.append(i * 0.1, np.zeros(5))
    t, _ = rb.snapshot(seconds=2)
    assert len(t) == 21  # 9.9 - 2.0 .. 9.9 inclusive


def test_empty():
    rb = RingBuffer(3, 1)
    assert rb.latest() is None
    t, v = rb.snapshot(5)
    assert len(t) == 0 and v.shape == (0, 1)
