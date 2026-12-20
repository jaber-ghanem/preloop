"""Committed test data for the contract suite.

The gateway under test is another process, so it only sees committed rows:
the savepoint-wrapped ``db_session`` the rest of the suite uses is invisible
to it. Each test gets a fresh account (a ``Tenant``) and builds what it
needs through ``preloop.models.crud``. Names are synthetic and addresses use
example.com. Isolation comes from the fresh account, not from a rollback,
so rows stay in the test database after the test.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, TypeVar

from sqlalchemy.orm import Session, sessionmaker

from preloop.models.crud import (
    crud_account,
    crud_ai_model,
    crud_api_key,
    crud_role,
    crud_user,
    crud_user_role,
)
from preloop.models.models.account import Account
from preloop.models.models.ai_model import AIModel
from preloop.models.models.api_key import ApiKey
from preloop.models.models.api_usage import ApiUsage
from preloop.models.models.secret_reference import SecretReference
from preloop.models.models.user import User

T = TypeVar("T")


class Tenant:
    """One account with an owner, and helpers to add keys and models.

    Attributes:
        account_id: The account's id.
        user_id: The owner's id.
        upstream: The fake provider's base URL, used for new models.
    """

    def __init__(self, factory: sessionmaker[Session], upstream: str) -> None:
        self._factory = factory
        self.upstream = upstream
        tag = uuid.uuid4().hex[:12]
        self.tag = tag
        with factory() as db:
            account = crud_account.create(
                db,
                obj_in={"organization_name": f"Contract {tag}", "is_active": True},
            )
            user = crud_user.create(
                db,
                obj_in={
                    "account_id": account.id,
                    "email": f"contract-{tag}@example.com",
                    "username": f"contract-{tag}",
                    "full_name": "Jane Doe",
                    "is_active": True,
                    "email_verified": True,
                    "hashed_password": "not-a-real-hash",
                    "user_source": "local",
                },
            )
            owner = crud_role.get_by_name(db, name="owner")
            if owner is not None:
                crud_user_role.create(
                    db, obj_in={"user_id": user.id, "role_id": owner.id}
                )
            db.commit()
            self.account_id = account.id
            self.user_id = user.id

    def db(self) -> Session:
        """A new session; the caller closes it."""
        return self._factory()

    def key(
        self,
        *,
        expires_at: Optional[datetime] = None,
        context_data: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Create an API key for the owner and return its token."""
        with self.db() as db:
            _, token = crud_api_key.create_runtime_key(
                db,
                name=f"Contract key {uuid.uuid4().hex[:8]}",
                account_id=self.account_id,
                user_id=self.user_id,
                expires_at=expires_at,
                context_data=context_data or {},
            )
            return token

    def expired_key(self) -> str:
        """A key that expired an hour ago."""
        return self.key(
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None)
            - timedelta(hours=1)
        )

    def key_row(self, token: str) -> ApiKey:
        """The key row for a token, detached from its session."""
        with self.db() as db:
            row = (
                db.query(ApiKey)
                .filter(ApiKey.key_hash == crud_api_key.build_key_hash(token))
                .one()
            )
            db.expunge(row)
            return row

    def allow_models_for_key(self, token: str, allowed: List[Any]) -> None:
        """Set the key's ``allowed_models`` governance on the account."""
        key_id = str(self.key_row(token).id)
        with self.db() as db:
            account = db.get(Account, self.account_id)
            assert account is not None
            meta = dict(account.meta_data or {})
            store = dict(meta.get("subject_governance") or {})
            keys = dict(store.get("api_keys") or {})
            keys[key_id] = {"allowed_models": allowed}
            store["api_keys"] = keys
            meta["subject_governance"] = store
            account.meta_data = meta
            db.commit()

    def deactivate_owner(self) -> None:
        """Mark the account's owner inactive."""
        with self.db() as db:
            user = db.get(User, self.user_id)
            assert user is not None
            user.is_active = False
            db.commit()

    def bind_to_subscription(self, model_id: uuid.UUID) -> None:
        """Make a model's credential a Claude Code subscription credential,
        which only its bound managed agent may use."""
        with self.db() as db:
            model = db.get(AIModel, model_id)
            assert model is not None and model.credentials_secret_id is not None
            secret = db.get(SecretReference, model.credentials_secret_id)
            assert secret is not None
            secret.secret_kind = "ai_model_credentials"
            secret.meta_data = {
                **(secret.meta_data or {}),
                "credential_type": "oauth_anthropic_claude_code",
            }
            db.commit()

    def revoke(self, token: str) -> None:
        """Deactivate the key with this token."""
        with self.db() as db:
            row = (
                db.query(ApiKey)
                .filter(ApiKey.key_hash == crud_api_key.build_key_hash(token))
                .one()
            )
            crud_api_key.deactivate(db, key_id=row.id)

    def model(
        self,
        *,
        alias: str,
        provider: str = "openai",
        identifier: str = "fixture-model",
        meta: Optional[Dict[str, Any]] = None,
        enabled: bool = True,
        endpoint: Optional[str] = None,
        pricing: Optional[Dict[str, Any]] = None,
    ) -> uuid.UUID:
        """Register a gateway model that calls the fake provider.

        ``meta`` goes into the model's ``gateway`` settings; ``pricing`` is
        the model's own price (``meta_data.pricing``).
        """
        gateway = {"enabled": enabled, "model_alias": alias, **(meta or {})}
        meta_data: Dict[str, Any] = {"gateway": gateway}
        if pricing is not None:
            meta_data["pricing"] = pricing
        with self.db() as db:
            row: AIModel = crud_ai_model.create_with_account(
                db,
                obj_in={
                    "name": f"Contract model {alias}",
                    "provider_name": provider,
                    "model_identifier": identifier,
                    "api_endpoint": endpoint or self.upstream + "/v1",
                    "api_key": "example-provider-key",
                    "is_default": False,
                    "meta_data": meta_data,
                },
                account_id=str(self.account_id),
            )
            return row.id

    def usage(self, endpoint: str) -> List[ApiUsage]:
        """The account's usage rows for an endpoint, oldest first."""
        with self.db() as db:
            rows = (
                db.query(ApiUsage)
                .filter(
                    ApiUsage.account_id == self.account_id,
                    ApiUsage.endpoint == endpoint,
                )
                .order_by(ApiUsage.timestamp)
                .all()
            )
            db.expunge_all()
            return rows


def eventually(
    read: Callable[[], T],
    done: Callable[[T], bool],
    timeout: float = 10.0,
) -> T:
    """Poll ``read`` until ``done`` holds, for writes made in the background.

    Returns the last value read, whether or not ``done`` held, so the
    caller's assertion reports what was there.
    """
    deadline = time.monotonic() + timeout
    value = read()
    while not done(value) and time.monotonic() < deadline:
        time.sleep(0.1)
        value = read()
    return value
