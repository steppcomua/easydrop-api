from secrets import token_urlsafe
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import Field, field_validator, model_validator

from .config import settings
from .contracts import Contract, Slug, Text
from .database import audit, digest


class ConnectionInput(Contract):
    store_id: Slug
    name: Text
    crm_username: str | None = Field(default=None, max_length=256)
    crm_password: str = Field(default="", max_length=512)
    webhook_url: str = Field(default="", max_length=2000)
    webhook_secret: str = Field(default="", max_length=256)
    proxy_url: str = Field(default="", max_length=512)
    proxy_username: str = Field(default="", max_length=256)
    proxy_password: str = Field(default="", max_length=512)

    @field_validator("crm_username")
    @classmethod
    def normalize_crm_username(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(not ch.isprintable() for ch in value):
            raise ValueError("Проверьте логин для входа в CRM.")
        return value.strip()

    @field_validator("webhook_url", "proxy_url")
    @classmethod
    def validate_url(cls, value: str, info) -> str:
        value = value.strip()
        if not value:
            return value
        message = "Укажите полный URL вебхука с http:// или https://." if info.field_name == "webhook_url" else "Укажите прокси с протоколом http://, https:// или socks5://, адресом и портом."
        try:
            url = urlsplit(value)
            port = url.port
        except ValueError as exc:
            raise ValueError(message) from exc
        if not url.hostname or url.username is not None or url.password is not None or url.fragment or any(c.isspace() for c in value):
            raise ValueError(message)
        if info.field_name == "webhook_url" and url.scheme not in {"http", "https"}:
            raise ValueError(message)
        if info.field_name == "proxy_url" and (url.scheme not in {"http", "https", "socks5"} or not port or url.path not in {"", "/"} or url.query):
            raise ValueError(message)
        return value

    @model_validator(mode="after")
    def validate_credentials(self):
        if self.webhook_secret and not self.webhook_url:
            raise ValueError("Укажите URL для секрета вебхука.")
        if self.proxy_url and self.proxy_password and not self.proxy_username.strip():
            raise ValueError("Укажите логин для пароля прокси.")
        return self


class EncryptionUnavailable(Exception):
    pass


class CRMCredentialsError(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def encrypt(secret: str | None) -> bytes | None:
    if not secret:
        return None
    return settings_cipher().encrypt(secret.encode("utf-8"))


def settings_cipher() -> Fernet:
    key = settings().config_encryption_key
    if not key:
        raise EncryptionUnavailable
    try:
        return Fernet(key.get_secret_value())
    except ValueError as exc:
        raise EncryptionUnavailable from exc


async def load_connection(conn, store_id: str) -> dict | None:
    return await (await conn.execute("""
        SELECT s.id AS store_id, s.name, s.webhook_url, s.webhook_secret IS NOT NULL AS has_webhook_secret,
               c.crm_account_id, a.crm_username, a.crm_password IS NOT NULL AS has_crm_password,
               a.proxy_url, a.proxy_username, a.proxy_password IS NOT NULL AS has_proxy_password,
               (SELECT count(*) FROM store_accounts other WHERE other.crm_account_id = a.id) AS linked_stores
        FROM stores s JOIN store_accounts c ON c.store_id = s.id AND c.is_default
        JOIN crm_accounts a ON a.id = c.crm_account_id WHERE s.id = %s
    """, (store_id,))).fetchone()


async def save_connection(conn, draft: ConnectionInput, actor: str, *, creating: bool = False) -> dict | None:
    previous = None
    if not creating:
        locked = await (await conn.execute("SELECT id FROM stores WHERE id = %s FOR UPDATE", (draft.store_id,))).fetchone()
        if locked is None:
            return None
        previous = await load_connection(conn, draft.store_id)
        if previous is None:
            return None
        await conn.execute("SELECT id FROM crm_accounts WHERE id = %s FOR UPDATE", (previous["crm_account_id"],))
        previous = await load_connection(conn, draft.store_id)

    crm_username = draft.crm_username
    if crm_username is None and previous:
        crm_username = previous["crm_username"]
    keep_crm_password = bool(previous and previous["has_crm_password"]
                             and crm_username == previous["crm_username"] and not draft.crm_password)
    if draft.crm_password and not crm_username:
        raise CRMCredentialsError("crm_username", "Введите логин для входа в CRM.")
    if crm_username and not (draft.crm_password or keep_crm_password):
        raise CRMCredentialsError("crm_password", "Введите пароль для этого логина.")
    crm_password = encrypt(draft.crm_password)

    generated_secret = None
    if draft.webhook_url and not draft.webhook_secret and not (previous and previous["has_webhook_secret"]):
        generated_secret = token_urlsafe(32)
    webhook_secret = encrypt(draft.webhook_secret or generated_secret)
    proxy_password = encrypt(draft.proxy_password) if draft.proxy_url else None
    proxy_username = draft.proxy_username.strip() if draft.proxy_url else ""
    api_key = None

    if creating:
        api_key = "ed_" + token_urlsafe(32)
        await conn.execute("""
            INSERT INTO crm_accounts (id, name, crm_username, crm_password, proxy_url, proxy_username, proxy_password)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (draft.store_id, draft.name, crm_username or None, crm_password,
              draft.proxy_url or None, proxy_username or None, proxy_password))
        await conn.execute("""
            INSERT INTO stores (id, name, api_key_hash, webhook_url, webhook_secret) VALUES (%s, %s, %s, %s, %s)
        """, (draft.store_id, draft.name, digest(api_key), draft.webhook_url or None, webhook_secret))
        await conn.execute("INSERT INTO store_accounts VALUES (%s, %s, true)", (draft.store_id, draft.store_id))
        await audit(conn, actor, "create_connection", draft.store_id)
    else:
        keep_webhook_secret = bool(draft.webhook_url and webhook_secret is None)
        await conn.execute("""
            UPDATE stores SET name = %s, webhook_url = %s,
                webhook_secret = CASE WHEN %s THEN webhook_secret ELSE %s END WHERE id = %s
        """, (draft.name, draft.webhook_url or None, keep_webhook_secret, webhook_secret, draft.store_id))
        keep_proxy_password = bool(draft.proxy_url and proxy_password is None and draft.proxy_url == previous["proxy_url"]
                                   and (proxy_username or None) == previous["proxy_username"])
        await conn.execute("""
            UPDATE crm_accounts SET crm_username = %s,
                crm_password = CASE WHEN %s THEN crm_password ELSE %s END,
                proxy_url = %s, proxy_username = %s,
                proxy_password = CASE WHEN %s THEN proxy_password ELSE %s END WHERE id = %s
        """, (crm_username or None, keep_crm_password, crm_password,
              draft.proxy_url or None, proxy_username or None, keep_proxy_password, proxy_password,
              previous["crm_account_id"]))
        await audit(conn, actor, "update_connection", draft.store_id)
    return {"api_key": api_key, "webhook_secret": generated_secret}
