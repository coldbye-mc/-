"""正版账号存储。

refresh token 用 Windows DPAPI 加密后以 base64 写入 accounts.json；
这里的文件位于 F 盘应用数据目录。访问令牌不落盘。
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .crypto import CryptoError, protect, unprotect
from .paths import AppPaths
from .util import atomic_write_text

ACCOUNTS_VERSION = 1


class AccountError(RuntimeError):
    pass


@dataclass
class AccountRecord:
    uuid: str
    name: str
    client_id: str
    refresh_token_encrypted: str
    xuid: str | None = None
    added_at: str = ""


class AccountStore:
    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths
        self.path = paths.data_dir / "accounts.json"

    def _empty(self) -> dict[str, Any]:
        return {"version": ACCOUNTS_VERSION, "active_uuid": None, "accounts": []}

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return self._empty()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AccountError(f"账号文件无法读取: {self.path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise AccountError(f"账号文件格式不正确: {self.path}")
        accounts = raw.get("accounts")
        if not isinstance(accounts, list):
            raise AccountError(f"账号文件的 accounts 字段不正确: {self.path}")
        cleaned: list[dict[str, Any]] = []
        for item in accounts:
            if not isinstance(item, dict):
                continue
            required = ("uuid", "name", "client_id", "refresh_token_encrypted")
            if not all(isinstance(item.get(key), str) and item.get(key) for key in required):
                continue
            cleaned.append(
                {
                    "uuid": item["uuid"],
                    "name": item["name"],
                    "client_id": item["client_id"],
                    "refresh_token_encrypted": item["refresh_token_encrypted"],
                    "xuid": item.get("xuid") if isinstance(item.get("xuid"), str) else None,
                    "added_at": item.get("added_at") if isinstance(item.get("added_at"), str) else "",
                }
            )
        active = raw.get("active_uuid")
        if not isinstance(active, str) or not any(item["uuid"] == active for item in cleaned):
            active = cleaned[0]["uuid"] if cleaned else None
        return {"version": ACCOUNTS_VERSION, "active_uuid": active, "accounts": cleaned}

    def _write(self, data: dict[str, Any]) -> None:
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.path, payload)

    @staticmethod
    def _to_record(item: dict[str, Any]) -> AccountRecord:
        return AccountRecord(
            uuid=item["uuid"],
            name=item["name"],
            client_id=item["client_id"],
            refresh_token_encrypted=item["refresh_token_encrypted"],
            xuid=item.get("xuid"),
            added_at=item.get("added_at", ""),
        )

    def list_accounts(self) -> list[AccountRecord]:
        return [self._to_record(item) for item in self._read()["accounts"]]

    def active_account(self) -> AccountRecord | None:
        data = self._read()
        active = data.get("active_uuid")
        for item in data["accounts"]:
            if item["uuid"] == active:
                return self._to_record(item)
        return self._to_record(data["accounts"][0]) if data["accounts"] else None

    def set_active(self, uuid: str) -> None:
        data = self._read()
        if not any(item["uuid"] == uuid for item in data["accounts"]):
            raise AccountError(f"找不到账号: {uuid}")
        data["active_uuid"] = uuid
        self._write(data)

    def add_account(
        self,
        *,
        uuid: str,
        name: str,
        client_id: str,
        refresh_token: str,
        xuid: str | None = None,
    ) -> AccountRecord:
        if not refresh_token:
            raise AccountError("缺少微软刷新令牌")
        try:
            encrypted = base64.b64encode(protect(refresh_token.encode("utf-8"))).decode("ascii")
        except CryptoError as exc:
            raise AccountError(str(exc)) from exc
        data = self._read()
        now = datetime.now(timezone.utc).isoformat()
        entry = {
            "uuid": uuid,
            "name": name,
            "client_id": client_id,
            "refresh_token_encrypted": encrypted,
            "xuid": xuid,
            "added_at": now,
        }
        for index, item in enumerate(data["accounts"]):
            if item["uuid"] == uuid:
                entry["added_at"] = item.get("added_at") or now
                data["accounts"][index] = entry
                break
        else:
            data["accounts"].append(entry)
        data["active_uuid"] = uuid
        self._write(data)
        return self._to_record(entry)

    def update_tokens(self, uuid: str, refresh_token: str, xuid: str | None = None, name: str | None = None) -> None:
        if not refresh_token:
            raise AccountError("缺少微软刷新令牌")
        try:
            encrypted = base64.b64encode(protect(refresh_token.encode("utf-8"))).decode("ascii")
        except CryptoError as exc:
            raise AccountError(str(exc)) from exc
        data = self._read()
        for item in data["accounts"]:
            if item["uuid"] == uuid:
                item["refresh_token_encrypted"] = encrypted
                if xuid is not None:
                    item["xuid"] = xuid
                if name:
                    item["name"] = name
                self._write(data)
                return
        raise AccountError(f"找不到账号: {uuid}")

    def remove_account(self, uuid: str) -> None:
        data = self._read()
        before = len(data["accounts"])
        data["accounts"] = [item for item in data["accounts"] if item["uuid"] != uuid]
        if len(data["accounts"]) == before:
            raise AccountError(f"找不到账号: {uuid}")
        if data.get("active_uuid") == uuid:
            data["active_uuid"] = data["accounts"][0]["uuid"] if data["accounts"] else None
        self._write(data)

    def decrypt_refresh_token(self, record: AccountRecord) -> str:
        try:
            blob = base64.b64decode(record.refresh_token_encrypted.encode("ascii"), validate=True)
            return unprotect(blob).decode("utf-8")
        except (ValueError, UnicodeDecodeError, CryptoError) as exc:
            raise AccountError(f"无法解密账号凭据，请重新登录: {exc}") from exc
