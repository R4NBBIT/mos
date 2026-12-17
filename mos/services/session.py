"""기기 세션·계정 잠금·OAuth 연결 흐름(기술 설계서 10장).

- 기기 = 브라우저 1개. 쿠키에는 원문 토큰, DB에는 해시만. 잠금 해제에 성공할 때마다 토큰을 바꾼다.
- 한 기기에 계정 최대 5개. 활성 계정은 하나.
- 잠금: 마지막 요청 후 AUTO_LOCK_SEC가 지나면 잠김. '로그인 유지'면 30일 동안 비밀번호 없이 열림.
- 비밀번호: 처음 연결했거나 재설정 목적이면 5분 동안만 설정할 수 있다.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from mos.db.auth_repo import AuthRepo
from mos.services import crypto
from mos.services.discord_oauth import OAuthClient, OAuthError

log = logging.getLogger(__name__)

MAX_ACCOUNTS_PER_DEVICE = 5
STATE_TTL_SEC = 10 * 60
PASSWORD_SETUP_SEC = 5 * 60
AUTO_LOCK_SEC = 30 * 60
KEEP_SIGNED_IN_SEC = 30 * 24 * 3600
MAX_PASSWORD_FAILURES = 5
PASSWORD_LOCK_SEC = 5 * 60
EMPTY_DEVICE_TTL_SEC = 24 * 3600
SLIDE_MIN_STEP_SEC = 60
NITRO_PROOF_SEC = (
    7 * 24 * 3600
)  # 니트로 확인은 마지막 증거부터 7일  # 잠금 시간 연장은 1분에 한 번만 DB에 쓴다

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
COMMON_PASSWORDS = frozenset(
    {
        "12345678", "123456789", "1234567890", "password", "password1", "qwerty123",
        "qwertyuiop", "11111111", "00000000", "88888888", "abcd1234", "1q2w3e4r",
        "1q2w3e4r5t", "asdf1234", "iloveyou", "sunshine", "princess", "football",
        "baseball", "welcome1", "zxcvbnm1", "qwer1234", "a1234567", "aa123456",
        "q1w2e3r4", "letmein1", "admin123", "passw0rd", "p@ssw0rd", "12341234",
        "asdfasdf", "qwerqwer", "discord1", "discord123",
    }
)  # fmt: skip


class SessionError(Exception):
    """사용자에게 보여 줄 수 있는 실패. code는 웹이 구분하는 짧은 문자열."""

    def __init__(self, code: str, status: int = 400, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = retry_after


async def _default_lock_seconds(_account_id: int, _device_id: int) -> int:
    return AUTO_LOCK_SEC


@dataclass(frozen=True)
class Device:
    id: int
    active_account_id: int | None


@dataclass(frozen=True)
class ActiveAccount:
    device_id: int
    account_id: int
    discord_user_id: int
    premium: bool = False  # 니트로(다른 서버·움직이는 이모지)


def password_problem(password: str, account_name: str = "") -> str | None:
    if len(password) < MIN_PASSWORD_LENGTH:
        return "password_too_short"
    if len(password) > MAX_PASSWORD_LENGTH:
        return "password_too_long"
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS or len(set(password)) <= 2:
        return "password_too_common"
    if account_name and lowered == account_name.lower():
        return "password_too_common"
    return None


class SessionService:
    def __init__(
        self,
        repo: AuthRepo,
        cipher: crypto.TokenCipher,
        oauth: OAuthClient,
        bot_guild_ids: Callable[[], set[int]],
        clock: Callable[[], float] = time.time,
        lock_seconds: Callable[[int, int], Awaitable[int]] | None = None,
    ) -> None:
        self.repo = repo
        # 기기와 계정마다 정한 자동 잠금 시간(설정). 없으면 기본 30분
        self.lock_seconds = lock_seconds or _default_lock_seconds
        self.cipher = cipher
        self.oauth = oauth
        self.bot_guild_ids = bot_guild_ids
        self.clock = clock

    def now(self) -> int:
        return int(self.clock())

    # ------------------------------------------------------------ 기기

    async def device_from_token(self, token: str | None) -> Device | None:
        if not token or len(token) > 128:
            return None
        row = await self.repo.device_by_token_hash(crypto.token_hash(token))
        if row is None:
            return None
        return Device(id=int(row["id"]), active_account_id=row["active_account_id"])

    async def device_by_id(self, device_id: int) -> Device | None:
        row = await self.repo.device_by_id(device_id)
        if row is None:
            return None
        return Device(id=int(row["id"]), active_account_id=row["active_account_id"])

    async def create_device(self) -> tuple[Device, str]:
        token = crypto.new_token()
        device_id = await self.repo.create_device(crypto.token_hash(token), self.now())
        return Device(id=device_id, active_account_id=None), token

    async def rotate_token(self, device: Device) -> str:
        token = crypto.new_token()
        await self.repo.rotate_device_token(device.id, crypto.token_hash(token), self.now())
        return token

    # ------------------------------------------------------------ 상태

    def _is_unlocked(self, link: dict[str, Any], now: int) -> bool:
        if not link.get("password_set"):
            return False
        unlocked_until = link.get("unlocked_until") or 0
        keep_until = link.get("keep_until") or 0
        return unlocked_until > now or keep_until > now

    async def describe(self, device: Device | None) -> dict[str, Any]:
        """웹에 주는 기기 상태. 비밀 값·디스코드 토큰은 넣지 않는다."""
        if device is None:
            return {
                "accounts": [],
                "active_account_id": None,
                "max_accounts": MAX_ACCOUNTS_PER_DEVICE,
            }
        now = self.now()
        links = await self.repo.device_accounts(device.id)
        accounts = []
        for link in links:
            setup_until = link.get("password_setup_until") or 0
            accounts.append(
                {
                    "id": str(link["account_id"]),
                    # 디스코드 사용자 ID: 화면이 '내가 웹에서 보낸 메시지'를 알아보는 데 쓴다
                    "user_id": str(link["discord_user_id"]),
                    "name": link["name"],
                    "avatar_url": link["avatar_url"],
                    "password_set": bool(link["password_set"]),
                    "can_set_password": setup_until > now,
                    "locked": not self._is_unlocked(link, now),
                    "kept": (link.get("keep_until") or 0) > now,
                    "nitro": self._nitro_state(link, now),
                    "nitro_until": link.get("nitro_verified_until")
                    if self._nitro_state(link, now) == "verified"
                    else None,
                    "disconnected": link["status"] != "active",
                }
            )
        active = device.active_account_id
        if active is not None and not any(item["id"] == str(active) for item in accounts):
            active = None
        return {
            "accounts": accounts,
            "active_account_id": str(active) if active is not None else None,
            "max_accounts": MAX_ACCOUNTS_PER_DEVICE,
        }

    @staticmethod
    def _nitro_state(link: dict[str, Any], now: int) -> str:
        """none: 안 켬, pending: 켰지만 확인 전·만료, verified: 7일 안에 확인됨"""
        if not link.get("nitro_claimed"):
            return "none"
        return "verified" if (link.get("nitro_verified_until") or 0) > now else "pending"

    async def set_nitro_claim(self, account: ActiveAccount, claimed: bool) -> None:
        await self.repo.set_nitro_claim(account.account_id, claimed)

    async def nitro_seen(self, discord_user_id: int) -> bool:
        return await self.repo.mark_nitro_seen(discord_user_id, self.now() + NITRO_PROOF_SEC)

    async def require_active(self, device: Device | None, touch: bool = True) -> ActiveAccount:
        """잠금이 풀린 활성 계정. touch면 자동 잠금 시간을 늦춘다(실시간 확인은 늦추지 않음)."""
        if device is None or device.active_account_id is None:
            raise SessionError("login_required", status=401)
        now = self.now()
        links = {link["account_id"]: link for link in await self.repo.device_accounts(device.id)}
        link = links.get(device.active_account_id)
        if link is None:
            raise SessionError("login_required", status=401)
        if link["status"] != "active":
            raise SessionError("account_disconnected", status=401)
        if not self._is_unlocked(link, now):
            raise SessionError("locked", status=401)
        new_until = now + await self.lock_seconds(device.active_account_id, device.id)
        old_until = link.get("unlocked_until") or 0
        # 늦추는 건 1분에 한 번만 쓰고, 잠금 시간을 줄였으면 바로 줄인다
        if touch and (new_until - old_until >= SLIDE_MIN_STEP_SEC or old_until > new_until):
            await self.repo.update_device_account(
                device.id, device.active_account_id, unlocked_until=new_until
            )
            await self.repo.touch_device(device.id, now)
        return ActiveAccount(
            device_id=device.id,
            account_id=device.active_account_id,
            discord_user_id=int(link["discord_user_id"]),
            premium=self._nitro_state(link, now) == "verified",
        )

    # ------------------------------------------------------------ OAuth 연결

    async def start_connect(self, device: Device, purpose: str) -> str:
        if purpose not in ("connect", "add", "reset"):
            raise SessionError("bad_purpose")
        now = self.now()
        await self.repo.delete_stale(now, now - EMPTY_DEVICE_TTL_SEC)
        state = crypto.new_token()
        verifier, challenge = crypto.pkce_pair()
        # 비밀번호 다시 정하기는 잠금 화면에 떠 있던 계정(활성 계정)으로만 하게 기억해 둔다
        await self.repo.save_state(
            crypto.token_hash(state),
            device.id,
            verifier,
            purpose,
            now + STATE_TTL_SEC,
            expect_account_id=device.active_account_id if purpose == "reset" else None,
        )
        return self.oauth.authorize_url(state, challenge)

    async def finish_connect(self, device: Device | None, state: str, code: str) -> int:
        """성공하면 계정 ID. 실패는 SessionError(code)로 알린다."""
        if device is None or not state or not code or len(state) > 128 or len(code) > 256:
            raise SessionError("bad_request")
        saved = await self.repo.take_state(crypto.token_hash(state))
        now = self.now()
        if saved is None or saved["device_id"] != device.id or saved["expires_at"] <= now:
            raise SessionError("expired")
        try:
            tokens = await self.oauth.exchange_code(code, saved["code_verifier"])
            user = await self.oauth.fetch_user(tokens.access_token)
            guild_ids = await self.oauth.fetch_guild_ids(tokens.access_token)
        except OAuthError as error:
            log.warning("계정 연결 실패: %s", error)
            raise SessionError("connect_failed", status=502) from error

        if saved["purpose"] == "reset" and saved.get("expect_account_id"):
            # 승인 화면은 브라우저에 로그인된 계정으로 열린다. 잠금 화면의 계정과 다르면
            # 그 다른 계정의 비밀번호를 다시 정하지 않고 알려 준다(아무것도 바꾸지 않음)
            expected = await self.repo.account(int(saved["expect_account_id"]))
            if expected is not None and int(expected["discord_user_id"]) != user.id:
                raise SessionError("other_account", status=409)

        shared = guild_ids & self.bot_guild_ids()
        if not shared:
            raise SessionError("no_server", status=403)

        links = await self.repo.device_accounts(device.id)
        known = {int(link["discord_user_id"]): link["account_id"] for link in links}
        already_added = saved["purpose"] == "add" and user.id in known
        if user.id not in known and len(links) >= MAX_ACCOUNTS_PER_DEVICE:
            raise SessionError("too_many_accounts", status=409)

        # 같은 사용자는 계정 ID가 그대로이므로 토큰 암호화 문맥에 디스코드 ID를 쓴다
        context = f"discord-user:{user.id}"
        account_id = await self.repo.upsert_account(
            discord_user_id=user.id,
            name=user.name,
            username=user.username,
            avatar_url=user.avatar_url,
            premium_type=user.premium_type,
            access_enc=self.cipher.encrypt(tokens.access_token, context + ":access"),
            refresh_enc=self.cipher.encrypt(tokens.refresh_token, context + ":refresh")
            if tokens.refresh_token
            else None,
            token_expires_at=tokens.expires_at,
            guild_ids=shared,
            now=now,
        )
        if already_added:
            # 디스코드 승인 화면은 브라우저에 로그인된 계정으로 열린다. 같은 계정이면 서버 목록만
            # 새로 받아 두고(나중에 들어간 서버 반영), 잠금·활성 계정은 그대로 둔 채 알려 준다
            raise SessionError("already_added", status=409)
        await self.repo.add_device_account(device.id, account_id, now)
        await self.repo.set_active_account(device.id, account_id)

        account = await self.repo.account(account_id)
        needs_password = account is None or account["password_hash"] is None
        if needs_password or saved["purpose"] == "reset":
            # 비밀번호를 정할 5분짜리 권한만 준다. 정하기 전까지는 잠긴 상태
            await self.repo.update_device_account(
                device.id,
                account_id,
                password_setup_until=now + PASSWORD_SETUP_SEC,
                unlocked_until=None,
                keep_until=None,
            )
        else:
            # 디스코드 로그인으로 본인 확인을 마쳤으므로 잠금을 푼다
            await self.repo.update_device_account(
                device.id,
                account_id,
                unlocked_until=now + await self.lock_seconds(account_id, device.id),
            )
        return account_id

    # ------------------------------------------------------------ 비밀번호·잠금

    async def set_password(self, device: Device | None, password: str) -> None:
        if device is None or device.active_account_id is None:
            raise SessionError("login_required", status=401)
        account_id = device.active_account_id
        link = await self.repo.device_account(device.id, account_id)
        now = self.now()
        if link is None or (link.get("password_setup_until") or 0) <= now:
            raise SessionError("setup_expired", status=403)
        account = await self.repo.account(account_id)
        if account is None:
            raise SessionError("login_required", status=401)
        problem = password_problem(password, account["name"])
        if problem:
            raise SessionError(problem)
        password_hash = await asyncio.to_thread(crypto.hash_password, password)
        await self.repo.set_password_hash(account_id, password_hash, now)
        # 다시 정했으면 다른 기기의 이 계정은 잠그고 로그인 유지도 끝낸다(비밀번호 바꾸기와 같게)
        await self.repo.lock_other_devices(account_id, device.id)
        await self.repo.update_device_account(
            device.id,
            account_id,
            password_setup_until=None,
            unlocked_until=now + await self.lock_seconds(account_id, device.id),
        )

    async def change_password(self, device: Device | None, current: str, new: str) -> None:
        """설정 › 비밀번호 바꾸기: 지금 비밀번호를 확인하고 새 비밀번호로.

        틀리면 잠금 해제와 같은 실패 횟수에 들어간다(5번 틀리면 5분 막힘).
        바꾸면 다른 기기의 이 계정은 잠기고 로그인 유지도 끝난다(이 기기는 그대로).
        """
        active = await self.require_active(device)
        account = await self.repo.account(active.account_id)
        if account is None:
            raise SessionError("login_required", status=401)
        if account["password_hash"] is None:
            raise SessionError("password_not_set", status=409)
        now = self.now()
        attempt = await self.repo.login_attempt(active.account_id)
        if attempt and (attempt["locked_until"] or 0) > now:
            raise SessionError(
                "too_many_attempts", status=429, retry_after=attempt["locked_until"] - now
            )
        ok = len(current) <= MAX_PASSWORD_LENGTH and await asyncio.to_thread(
            crypto.verify_password, account["password_hash"], current
        )
        if not ok:
            await self.repo.record_failure(
                active.account_id, MAX_PASSWORD_FAILURES, now + PASSWORD_LOCK_SEC
            )
            log.info("비밀번호 바꾸기 실패(지금 비밀번호 틀림): 계정 %d", active.account_id)
            raise SessionError("wrong_password", status=401)
        await self.repo.clear_failures(active.account_id)
        problem = password_problem(new, account["name"])
        if problem:
            raise SessionError(problem)
        if new == current:
            raise SessionError("password_same")
        password_hash = await asyncio.to_thread(crypto.hash_password, new)
        await self.repo.set_password_hash(active.account_id, password_hash, now)
        await self.repo.lock_other_devices(active.account_id, active.device_id)
        log.info("비밀번호 바꿈: 계정 %d", active.account_id)

    async def unlock(
        self, device: Device | None, account_id: int, password: str, keep: bool
    ) -> None:
        if device is None:
            raise SessionError("login_required", status=401)
        link = await self.repo.device_account(device.id, account_id)
        account = await self.repo.account(account_id) if link else None
        if link is None or account is None:
            raise SessionError("not_found", status=404)
        if account["status"] != "active":
            raise SessionError("account_disconnected", status=401)
        if account["password_hash"] is None:
            raise SessionError("password_not_set", status=409)
        now = self.now()
        attempt = await self.repo.login_attempt(account_id)
        if attempt and (attempt["locked_until"] or 0) > now:
            raise SessionError(
                "too_many_attempts", status=429, retry_after=attempt["locked_until"] - now
            )
        ok = len(password) <= MAX_PASSWORD_LENGTH and await asyncio.to_thread(
            crypto.verify_password, account["password_hash"], password
        )
        if not ok:
            await self.repo.record_failure(
                account_id, MAX_PASSWORD_FAILURES, now + PASSWORD_LOCK_SEC
            )
            log.info("잠금 해제 실패: 계정 %d", account_id)
            raise SessionError("wrong_password", status=401)
        await self.repo.clear_failures(account_id)
        await self.repo.update_device_account(
            device.id,
            account_id,
            unlocked_until=now + await self.lock_seconds(account_id, device.id),
            keep_until=now + KEEP_SIGNED_IN_SEC if keep else None,
        )
        await self.repo.set_active_account(device.id, account_id)

    async def lock(self, device: Device | None) -> None:
        if device is None or device.active_account_id is None:
            return
        await self.repo.update_device_account(
            device.id, device.active_account_id, unlocked_until=None, keep_until=None
        )

    async def switch(self, device: Device | None, account_id: int) -> None:
        if device is None:
            raise SessionError("login_required", status=401)
        if await self.repo.device_account(device.id, account_id) is None:
            raise SessionError("not_found", status=404)
        await self.repo.set_active_account(device.id, account_id)

    async def logout(self, device: Device | None) -> None:
        """로그아웃: 이 브라우저(기기)에 넣어 둔 계정을 모두 빼고 기기를 지운다."""
        if device is not None:
            await self.repo.delete_device(device.id)

    async def remove_account(self, device: Device | None, account_id: int) -> bool:
        """기기에서 계정을 뺀다. 남은 계정이 없으면 기기를 지우고 True."""
        if device is None:
            return True
        await self.repo.remove_device_account(device.id, account_id)
        remaining = await self.repo.device_accounts(device.id)
        if not remaining:
            await self.repo.delete_device(device.id)
            return True
        if device.active_account_id == account_id:
            await self.repo.set_active_account(device.id, remaining[0]["account_id"])
        return False
