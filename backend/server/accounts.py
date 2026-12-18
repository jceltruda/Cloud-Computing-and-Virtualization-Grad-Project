"""Whose data a request works on: one Account (store, answer bank, agent worker) per user."""
import logging
import re
import threading
from dataclasses import dataclass
from typing import Callable

from starlette.requests import HTTPConnection

from server import jobs
from server.answer_bank import AnswerBank
from server.clerk import ClerkUsers, TokenVerifier, bearer_token, unauthenticated
from server.config import Config
from server.storage import FileStorage
from server.store import Store
from server.store_docs import default_profile

log = logging.getLogger(__name__)

# Clerk user ids look like `user_2abcDEF...`. Anything else never becomes a folder name.
USER_ID = re.compile(r"^[A-Za-z0-9_]{1,80}$")


@dataclass
class Account:
    """One user's services."""

    user_id: str
    store: Store
    bank: AnswerBank
    worker: object  # AgentWorker


class Accounts:  # pylint: disable=too-many-instance-attributes  # injected services + guarded state
    """The accounts by user id. Thread-safe.

    The Clerk session token's user id picks the account, whose data `storage` keeps. With
    in-process workers every account is loaded at startup so its queue keeps going after a
    restart; with queued runs (AUTOAPPLY_ROLE=api) accounts load on their first request.
    """

    def __init__(self, config: Config, make_worker: Callable[[str, Store, AnswerBank], object],  # pylint: disable=too-many-arguments
                 verifier: TokenVerifier, clerk_users: ClerkUsers | None = None, storage=None):
        self.config = config
        self.verifier = verifier
        self.clerk_users = clerk_users or ClerkUsers()
        self.storage = storage or FileStorage(config.data_dir)
        self._make_worker = make_worker
        self._lock = threading.RLock()
        self._accounts: dict[str, Account] = {}
        self._running = False
        if not config.cloud.queued:
            for user_id in self.storage.ids():
                if USER_ID.match(user_id):
                    self._open(user_id)

    def all(self) -> list[Account]:
        """Return every open account."""
        with self._lock:
            return list(self._accounts.values())

    # ----- opening and closing -----

    def _open(self, user_id: str) -> Account:
        """Load (or create) the account's data and build its worker."""
        store = self.storage.store(user_id)
        bank = AnswerBank(store)
        if not self.config.cloud.queued:  # jobs a previous process left mid-run
            with store.tx() as db:
                jobs.recover_after_restart(db, store.now())
        account = Account(user_id, store, bank, self._make_worker(user_id, store, bank))
        self._accounts[user_id] = account
        if self._running:
            account.worker.start()
        return account

    def get(self, user_id: str) -> Account:
        """Return the account for `user_id`, created (with Clerk's name and email) if new."""
        if not USER_ID.match(user_id or ""):
            raise unauthenticated()
        with self._lock:
            if self.storage.is_deleted(user_id):  # its Clerk token stays valid for a minute
                self._accounts.pop(user_id, None)
                raise unauthenticated()
            account = self._accounts.get(user_id)
            if account is not None:
                return account
            is_new = not self.storage.exists(user_id)
            account = self._open(user_id)
        if is_new:
            self._greet(account)
        return account

    def _greet(self, account: Account) -> None:
        """Start a new account with the person's name and email from Clerk."""
        who = self.clerk_users.identity(account.user_id)
        with account.store.tx() as db:
            db.state["user"] = {"name": " ".join(filter(None, (who["firstName"], who["lastName"]))),
                                "email": who["email"]}
            if db.profile == default_profile():
                db.profile.update(firstName=who["firstName"], middleName="",
                                  lastName=who["lastName"], email=who["email"])
        log.info("New account %s", account.user_id)

    def forget(self, user_id: str) -> None:
        """Remove an account for DELETE /account.

        Stops the worker, closes its browsers (nobody else can reach them), removes the data
        and the Clerk user, and refuses the user from then on.
        """
        with self._lock:
            account = self._accounts.pop(user_id, None)
        if account is None:
            return
        account.worker.cancel_current()
        account.worker.stop()
        account.worker.close_forms()
        self.storage.forget(user_id, account.store)
        self.clerk_users.delete(user_id)

    def start(self) -> None:
        """Start every account's worker, and each new account's from now on."""
        with self._lock:
            self._running = True
            for account in self._accounts.values():
                account.worker.start()

    def stop(self) -> None:
        """Stop every account's worker."""
        with self._lock:
            self._running = False
            accounts = list(self._accounts.values())
        for account in accounts:
            account.worker.stop()

    # ----- who is asking -----

    def of(self, connection: HTTPConnection, token: str | None = None) -> Account:
        """Return the account a request (or WebSocket) is for; raise ApiError 401 if signed out.

        `token` is for sockets, which can't send an Authorization header.
        """
        cached = getattr(connection.state, "account", None)
        if cached is not None:
            return cached
        claims = self.verifier.verify(token or bearer_token(
            connection.headers.get("authorization")))
        account = self.get(str(claims.get("sub") or ""))
        connection.state.account = account
        return account


def get_account(request: HTTPConnection) -> Account:
    """Return the signed-in user's Account (a FastAPI dependency)."""
    return request.app.state.accounts.of(request)


def get_worker(request: HTTPConnection):
    """Return the signed-in user's AgentWorker (a FastAPI dependency)."""
    return get_account(request).worker


def get_bank(request: HTTPConnection) -> AnswerBank:
    """Return the signed-in user's AnswerBank (a FastAPI dependency)."""
    return get_account(request).bank
