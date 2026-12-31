"""An in-process Channel for tests: scripted state, receipts and failures. No socket, no engine."""

from cct.channels import Approval, Cursor, Endpoint, NotWrittenError, Receipt, State


class FakeChannel:
    """Implements every method of the Channel protocol; `script` makes each one misbehave."""

    name = "fake"

    def __init__(self, busy_send="queue", **script):
        self.busy_send = busy_send
        self.script = script
        self.sent: list[tuple[str, str]] = []
        self.opened: Endpoint | None = None
        self.closed = False
        self.kind = script.get("kind", "idle")
        self.subs: list = []
        self.pending: list[Approval] = []
        self.answers: list[tuple[str, str]] = []
        self.interrupted = 0

    def open(self, ep):
        if "open" in self.script:
            self.script["open"]()
        self.opened = ep

    def state(self):
        if "state" in self.script:
            self.script["state"]()
        return State(self.kind, age_ms=self.script.get("age_ms", 0), seq=len(self.sent))

    def deliver(self, text, mode="queue"):
        if "deliver" in self.script:
            self.script["deliver"]()
        self.sent.append((text, mode))
        return Receipt(True, ack_ms=3, disposition="queued" if self.kind == "busy" else "started")

    def interrupt(self):
        self.interrupted += 1

    def approvals(self):
        return list(self.pending)

    def answer(self, approval_id, decision):
        self.answers.append((approval_id, decision))
        self.pending = [a for a in self.pending if a.id != approval_id]

    def cursor(self):
        return Cursor("fake.jsonl", str(len(self.sent)))

    def subscribe(self, cb):
        self.subs.append(cb)

    def close(self):
        self.closed = True

    def move(self, kind):
        """A state transition: publish it to every subscriber."""
        self.kind = kind
        for cb in self.subs:
            cb(State(kind))


def refused():
    raise NotWrittenError("connect refused")
