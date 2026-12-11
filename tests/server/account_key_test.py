import json
from unittest.mock import AsyncMock

from eth_account import Account

from crynux_server.server.v1 import account


async def test_created_key_can_be_entered_as_a_prefixed_private_key(monkeypatch):
    set_privkey = AsyncMock()
    monkeypatch.setattr(account, "set_privkey", set_privkey)

    created = await account.create_account()

    assert created.key.startswith("0x")
    assert Account.from_key(created.key).address == created.address
    set_privkey.assert_awaited_once_with(privkey=created.key)


async def test_keystore_import_preserves_prefixed_private_key(monkeypatch):
    set_privkey = AsyncMock()
    monkeypatch.setattr(account, "set_privkey", set_privkey)
    key = Account.create().key
    passphrase = "test-passphrase"
    keystore = Account.encrypt(key, passphrase, kdf="pbkdf2", iterations=1000)

    await account.set_account(
        account.PrivkeyInput(
            type="keystore", keystore=json.dumps(keystore), passphrase=passphrase
        )
    )

    set_privkey.assert_awaited_once_with(key.to_0x_hex())
