"""Persistent JSON state for the voucher settlement service.

The whole ledger is small and append-auditable: every mutation goes through the
``VoucherService`` which mutates ``State.data`` and then calls ``State.save()``.
Writes are atomic (temp file + os.replace). A ``None`` data directory gives an
in-memory store used by the test-suite.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def fresh_state() -> dict[str, Any]:
    return {
        "meta": {"created_at": now_iso(), "seq": {}},
        "accounts": [],
        "markets": [],
        "stores": [],
        "contracts": [],
        "vouchers": [],
        "holdings": [],
        "sources": [],
        "reservations": [],
        "receipts": [],
        "charges": [],
        "payments": [],
        "recoveries": [],
        "splits": [],
        "migrations": [],
        "investigations": [],
        "mandates": [],
        "matches": [],
        "ledger": [],
        # 应收补贴垫款（advance lending）——金额一律整数分
        "lenders": [],
        "lender_fundings": [],
        "advances": [],
        "advance_receipts": [],
        "store_dues": [],
        "store_repayments": [],
        "payment_receipts": [],
        "payment_receipt_ops": [],
        # 移动工具箱调度（toolbox scheduling）——按营业日盘点
        "toolbox_inventory": [],   # {id, date, box_id, type, start_store_id, earliest_departure}
        "travel_times": [],         # {id, date, from_store_id, to_store_id, minutes} 有向
        "toolbox_borrows": [],      # 不用券的独立借用，锁定具体箱号与时段
    }


class State:
    def __init__(self, data_dir: str | os.PathLike | None = None):
        self.data_dir = Path(data_dir) if data_dir else None
        self.lock = threading.RLock()
        self.path = self.data_dir / "state.json" if self.data_dir else None
        if self.path and self.path.exists():
            with open(self.path, "r", encoding="utf-8") as fh:
                self.data = json.load(fh)
            # Backfill any collections added in later versions.
            base = fresh_state()
            for key, value in base.items():
                self.data.setdefault(key, value)
        else:
            self.data = fresh_state()
            if self.data_dir:
                self.data_dir.mkdir(parents=True, exist_ok=True)
                self.save()

    def next_id(self, prefix: str) -> str:
        seq = self.data["meta"].setdefault("seq", {})
        n = seq.get(prefix, 0) + 1
        seq[prefix] = n
        return f"{prefix}-{n:04d}"

    def save(self) -> None:
        if not self.path:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="state-", suffix=".json.tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ---- generic collection helpers -------------------------------------
    def find(self, collection: str, key: str, value: Any) -> dict | None:
        for row in self.data[collection]:
            if row.get(key) == value:
                return row
        return None

    def get(self, collection: str, row_id: str) -> dict:
        row = self.find(collection, "id", row_id)
        if row is None:
            from .errors import NotFound

            raise NotFound(collection[:-1] if collection.endswith("s") else collection, row_id)
        return row

    def where(self, collection: str, **kwargs) -> list[dict]:
        out = []
        for row in self.data[collection]:
            if all(row.get(k) == v for k, v in kwargs.items()):
                out.append(row)
        return out

    def reset(self) -> None:
        self.data = fresh_state()
        self.save()
