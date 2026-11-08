"""按交易 ID 持久保存批量上传记录，供风险总览读取。"""

from __future__ import annotations

import json
import sqlite3
import math
from contextlib import closing
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any
from .input_contract import field_errors, normalize_fields


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    raise TypeError(f"无法保存字段类型：{type(value).__name__}")


def _safe_stored_value(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _safe_stored_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe_stored_value(item) for item in value]
    return value


class ImportedTransactionStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def load_fields(self) -> dict[str, dict[str, Any]]:
        """总览读取不建库、不建表、不写入反馈或判定缓存。"""
        if not self.db_path.exists():
            return {}
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='imported_transactions'"
            ).fetchone()
            if not exists:
                return {}
            return {
                txn_id: _safe_stored_value(json.loads(fields))
                for txn_id, fields in conn.execute(
                    "SELECT txn_id, fields_json FROM imported_transactions ORDER BY rowid"
                )
            }

    def upsert(self, records: list[dict[str, Any]], sample_ids: set[str]) -> dict[str, int]:
        """整批原子保存；同 ID 以最后一行覆盖，新增/更新按唯一交易计数。"""
        records = [normalize_fields(fields) for fields in records]
        for fields in records:
            errors = field_errors(fields)
            if errors:
                raise ValueError("上传字段无效：" + "、".join(errors))
        payload = {
            str(fields["交易ID"]): json.dumps(fields, ensure_ascii=False, default=_json_default, allow_nan=False)
            for fields in records
        }
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS imported_transactions (
                    txn_id TEXT PRIMARY KEY,
                    fields_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            existing = sample_ids | {row[0] for row in conn.execute("SELECT txn_id FROM imported_transactions")}
            now = datetime.now(timezone.utc).isoformat()
            conn.executemany("""
                INSERT INTO imported_transactions (txn_id, fields_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(txn_id) DO UPDATE SET
                    fields_json=excluded.fields_json, updated_at=excluded.updated_at
            """, [(txn_id, fields, now) for txn_id, fields in payload.items()])
        added = len(payload.keys() - existing)
        return {"新增": added, "更新": len(payload) - added, "监测交易总数": len(existing | payload.keys())}
