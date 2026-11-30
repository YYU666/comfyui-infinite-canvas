"""Transient, pairing-scoped delivery of a mask to the project's single writer."""
import hashlib
import time


class MaskHandoff:
    def __init__(self):
        self.session = None
        self.pending = None
        self.receipts = {}

    def reset(self, session):
        self.session = session
        self.pending = None
        self.receipts.clear()

    def submit(self, source, mask, payload, error):
        key = hashlib.sha256(hashlib.sha256(source).digest() + hashlib.sha256(mask).digest()).hexdigest()
        if key in self.receipts and self.receipts[key]["status"] == "done":
            return self.receipts[key]
        if self.pending and time.monotonic() - self.pending["created"] > 120:
            self.pending = None
        if self.pending and self.pending["id"] != key:
            raise error("请等待上一个选区导出。", 409)
        if not self.pending:
            self.receipts.pop(key, None)
            self.pending = {"id": key, "created": time.monotonic(), "payload": payload}
        return {"id": key, "status": "pending"}

    def read(self, key):
        if self.pending and self.pending["id"] == key:
            return {"id": key, "status": "pending"}
        return self.receipts.get(key) or {"status": "expired"}

    def finish(self, key, ok):
        if self.pending and self.pending["id"] == key:
            self.pending = None
            self.receipts[key] = {"id": key, "status": "done" if ok else "failed"}
            if len(self.receipts) > 32:
                self.receipts.pop(next(iter(self.receipts)))
        return self.read(key)
