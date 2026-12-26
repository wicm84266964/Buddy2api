"""TraeWork provider. Isolated TraeWork CN adapter."""

from __future__ import annotations

import logging
from typing import Optional

import auth_manager
import database as db
from providers.protocol import ChannelId, QuotaSnapshot
from providers.traework import chat, quota, store
from providers.traework.constants import CHANNEL_ID, DISPLAY_NAME, STATIC_MODELS
from providers.traework.token import TraeWorkAuthError, is_token_expired, refresh_account


logger = logging.getLogger(__name__)


async def _try_renew_account(account: dict) -> dict | None:
    try:
        return await chat.renew_account(account)
    except TraeWorkAuthError as exc:
        # The picker returns None on failure; keep the sanitized wire diagnostic
        # without exposing the internal status used for expiry and backoff.
        logger.warning("TraeWork account %s renewal failed: %s", account["id"], exc)
        return None


class TraeWorkProvider:
    id: ChannelId = CHANNEL_ID
    display_name = DISPLAY_NAME
    checkin_supported = True

    def list_models(self) -> list[dict]:
        import catalog

        return catalog.models_for(self.id, [{"id": item} for item in STATIC_MODELS])

    def alias_map(self) -> dict[str, str]:
        import aliases

        return aliases.merged_map(self.id)

    def accepts_model(self, inner: str) -> bool:
        return chat.accepts_model(inner)

    def translate_model(self, model: str) -> str:
        return chat.translate_model(model)

    def pick_account(self, exclude_ids: set[int] | None = None) -> Optional[dict]:
        return auth_manager.pick_account(exclude_ids, provider=self.id)

    async def pick_account_with_fallback(
        self, exclude_ids: set[int] | None = None
    ) -> Optional[dict]:
        if auth_manager.pinned_for(self.id) is not None:
            # A pinned hop owns exactly one account: never drift to a sibling.
            return self.pick_account(exclude_ids)
        exclude = set(exclude_ids or ())
        account = self.pick_account(exclude)
        if account:
            if not is_token_expired(account):
                return account
            renewed = await _try_renew_account(account)
            if renewed is not None:
                return renewed
            # A failed renewal may have moved the active row to expired.
            exclude.add(account["id"])
        for row in db.list_accounts(provider=self.id):
            account_id = row["id"]
            if (
                row.get("status") != "expired"
                or account_id in exclude
                or auth_manager.account_is_cooling_down(account_id)
            ):
                continue
            renewed = await _try_renew_account(row)
            if renewed is not None:
                return renewed
        return None

    async def has_usable_account(self) -> bool:
        return await self.pick_account_with_fallback() is not None

    async def chat_completions(self, payload: dict, api_key_info: dict | None) -> tuple:
        return await chat.chat_completions(payload, api_key_info)

    def parse_credentials(self, body: dict) -> dict:
        return store.parse_credentials(body)

    def discover(self) -> dict:
        return store.discover()

    def import_path(self, path: str) -> dict:
        return store.import_discovered(path)

    def upsert_account(self, parsed: dict) -> dict:
        return store.upsert_account(parsed)

    async def fetch_quota(self, account: dict) -> QuotaSnapshot:
        return await quota.fetch_quota(account)

    async def fetch_checkin(self, account: dict, force: bool = False) -> dict:
        return await quota.fetch_checkin(account, force=force)

    async def claim_checkin(self, account: dict) -> dict:
        return await quota.claim_checkin(account)

    async def test_chat(self, account: dict, model: str = "qwen-3.7-plus", prompt: str = "ping") -> dict:
        return await chat.test_chat(account, model, prompt)

    async def refresh(self, account: dict) -> dict:
        return await refresh_account(account)


PROVIDER = TraeWorkProvider()
