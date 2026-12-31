"""A fake `av` for test_calls.py: just the frame and resampler shapes callpeer.py uses."""


class _Plane:
    def __init__(self):
        self.data = b""

    def update(self, data):
        self.data = bytes(data)

    def __bytes__(self):
        return self.data


class AudioFrame:
    def __init__(self, format, layout, samples):
        self.samples, self.planes = samples, [_Plane()]


class AudioResampler:
    def __init__(self, format, layout, rate):
        pass

    def resample(self, frame):
        return [frame]
