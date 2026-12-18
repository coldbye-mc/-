from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mclauncher.core.accounts import AccountStore
from mclauncher.core.crypto import CryptoError, protect, unprotect
from mclauncher.core.microsoft import (
    AccountNotOwnedError,
    AppRegistrationError,
    DEVICE_CODE_URL,
    MINECRAFT_LOGIN_URL,
    MINECRAFT_PROFILE_URL,
    MicrosoftAuthenticator,
    TOKEN_URL,
    XBOX_USER_AUTH_URL,
    XSTS_AUTH_URL,
    XboxAuthError,
    _AuthHttpError,
)
from mclauncher.core.paths import AppPaths

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TMP_BASE = PROJECT_ROOT / "tmp" / "unittest"
TMP_BASE.mkdir(parents=True, exist_ok=True)


class _TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(dir=str(TMP_BASE))
        self.tmp = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()


class DpapiTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "DPAPI 只在 Windows 上可用")
    def test_roundtrip(self) -> None:
        secret = b"a refresh token that must stay secret"
        encrypted = protect(secret)
        self.assertNotEqual(encrypted, secret)
        self.assertEqual(unprotect(encrypted), secret)
        tampered = bytearray(encrypted)
        tampered[len(tampered) // 2] ^= 0xFF
        with self.assertRaises(CryptoError):
            unprotect(bytes(tampered))


class AccountStoreTests(_TempDirTestCase):
    @unittest.skipUnless(sys.platform == "win32", "账号存储依赖 Windows DPAPI")
    def test_add_update_remove(self) -> None:
        paths = AppPaths(self.tmp)
        store = AccountStore(paths)
        record = store.add_account(
            uuid="0123456789abcdef0123456789abcdef",
            name="TestPlayer",
            client_id="client-id",
            refresh_token="secret-refresh-token",
            xuid="123456789",
        )
        self.assertEqual(record.name, "TestPlayer")
        self.assertEqual(store.active_account().uuid, record.uuid)  # type: ignore[union-attr]
        self.assertEqual(store.decrypt_refresh_token(record), "secret-refresh-token")
        raw_text = paths.data_dir.joinpath("accounts.json").read_text(encoding="utf-8")
        self.assertNotIn("secret-refresh-token", raw_text)
        self.assertNotIn("Bearer", raw_text)

        store.update_tokens(record.uuid, "new-refresh-token", xuid="987654321")
        self.assertEqual(store.decrypt_refresh_token(store.active_account()), "new-refresh-token")  # type: ignore[arg-type]

        store.add_account(
            uuid="fedcba9876543210fedcba9876543210",
            name="Second",
            client_id="client-id",
            refresh_token="another-secret",
        )
        self.assertEqual(len(store.list_accounts()), 2)
        store.remove_account("fedcba9876543210fedcba9876543210")
        self.assertEqual(len(store.list_accounts()), 1)
        store.remove_account(record.uuid)
        self.assertEqual(store.list_accounts(), [])
        self.assertIsNone(store.active_account())


class _FakeMicrosoft:
    def __init__(self) -> None:
        self.responses = {
            DEVICE_CODE_URL: {
                "device_code": "device-123",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://www.microsoft.com/link",
                "expires_in": 900,
                "interval": 1,
            },
            TOKEN_URL: {
                "access_token": "ms-access",
                "refresh_token": "ms-refresh",
                "expires_in": 3600,
            },
            XBOX_USER_AUTH_URL: {
                "Token": "xbl-token",
                "DisplayClaims": {"xui": [{"uhs": "user-hash"}]},
            },
            XSTS_AUTH_URL: {
                "Token": "xsts-token",
                "DisplayClaims": {"xui": [{"uhs": "user-hash", "xid": "123456789"}]},
            },
            MINECRAFT_LOGIN_URL: {"access_token": "mc-access", "expires_in": 86400},
            MINECRAFT_PROFILE_URL: {
                "id": "0123456789abcdef0123456789abcdef",
                "name": "TestPlayer",
                "skins": [],
            },
        }
        self.calls: list[tuple[str, str]] = []
        self.login_error: Exception | None = None

    def request(self, authenticator, method: str, url: str, **kwargs):
        self.calls.append((method, url))
        if url == MINECRAFT_LOGIN_URL and self.login_error is not None:
            raise self.login_error
        return copy.deepcopy(self.responses[url])


class MicrosoftAuthTests(_TempDirTestCase):
    def test_device_code_full_chain(self) -> None:
        fake = _FakeMicrosoft()
        auth = MicrosoftAuthenticator("fake-client-id")

        def request(authenticator_self, method, url, **kwargs):
            return fake.request(authenticator_self, method, url, **kwargs)

        with mock.patch.object(MicrosoftAuthenticator, "_request_json", new=request):
            device = auth.request_device_code()
            self.assertEqual(device.user_code, "ABCD-EFGH")
            session = auth.complete_device_login(device)
        self.assertEqual(session.profile.uuid, "0123456789abcdef0123456789abcdef")
        self.assertEqual(session.profile.name, "TestPlayer")
        self.assertEqual(session.minecraft_access_token, "mc-access")
        self.assertEqual(session.microsoft_refresh_token, "ms-refresh")
        self.assertEqual(session.xuid, "123456789")
        self.assertEqual(session.client_id, "fake-client-id")
        self.assertEqual(fake.calls[0], ("POST", DEVICE_CODE_URL))
        self.assertEqual(fake.calls[1], ("POST", TOKEN_URL))
        self.assertEqual(fake.calls[2], ("POST", XBOX_USER_AUTH_URL))
        self.assertEqual(fake.calls[3], ("POST", XSTS_AUTH_URL))
        self.assertEqual(fake.calls[4], ("POST", MINECRAFT_LOGIN_URL))
        self.assertEqual(fake.calls[5], ("GET", MINECRAFT_PROFILE_URL))

    def test_invalid_app_registration_is_reported(self) -> None:
        fake = _FakeMicrosoft()
        fake.login_error = _AuthHttpError(403, {"error": "InvalidAppRegistration"}, "Invalid app registration")
        auth = MicrosoftAuthenticator("fake-client-id")

        def request(authenticator_self, method, url, **kwargs):
            return fake.request(authenticator_self, method, url, **kwargs)

        with mock.patch.object(MicrosoftAuthenticator, "_request_json", new=request):
            device = auth.request_device_code()
            with self.assertRaises(AppRegistrationError):
                auth.complete_device_login(device)

    def test_xbox_error_is_reported(self) -> None:
        fake = _FakeMicrosoft()
        auth = MicrosoftAuthenticator("fake-client-id")

        def request(authenticator_self, method, url, **kwargs):
            if url == XSTS_AUTH_URL:
                raise _AuthHttpError(401, {"XErr": 2148916233}, "XErr")
            return fake.request(authenticator_self, method, url, **kwargs)

        with mock.patch.object(MicrosoftAuthenticator, "_request_json", new=request):
            device = auth.request_device_code()
            with self.assertRaises(XboxAuthError) as context:
                auth.complete_device_login(device)
        self.assertIn("Xbox 档案", str(context.exception))

    def test_profile_404_means_not_owned(self) -> None:
        fake = _FakeMicrosoft()
        auth = MicrosoftAuthenticator("fake-client-id")

        def request(authenticator_self, method, url, **kwargs):
            if url == MINECRAFT_PROFILE_URL:
                raise _AuthHttpError(404, {}, "")
            return fake.request(authenticator_self, method, url, **kwargs)

        with mock.patch.object(MicrosoftAuthenticator, "_request_json", new=request):
            device = auth.request_device_code()
            with self.assertRaises(AccountNotOwnedError):
                auth.complete_device_login(device)

    def test_requires_client_id(self) -> None:
        with self.assertRaises(Exception):
            MicrosoftAuthenticator("")

    def test_no_tokens_in_stored_file(self) -> None:
        # 这是账号存储测试的补充：确保文件里没有明文访问令牌。
        paths = AppPaths(self.tmp)
        store = AccountStore(paths)
        if sys.platform != "win32":
            self.skipTest("账号存储依赖 Windows DPAPI")
        store.add_account(
            uuid="0123456789abcdef0123456789abcdef",
            name="TestPlayer",
            client_id="client",
            refresh_token="refresh-secret-value",
        )
        text = paths.data_dir.joinpath("accounts.json").read_text(encoding="utf-8")
        self.assertNotIn("mc-access", text)
        self.assertNotIn("ms-access", text)
        self.assertNotIn("refresh-secret-value", text)
        data = json.loads(text)
        self.assertEqual(data["accounts"][0]["name"], "TestPlayer")


if __name__ == "__main__":
    unittest.main()
