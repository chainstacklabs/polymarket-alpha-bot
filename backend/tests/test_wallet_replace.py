"""Replacing a wallet whose password is lost.

Live 2026-11-23: wallet.enc's password was lost, and import/generate both
refuse with "Wallet already exists", so the dashboard was stuck. Replace moves
the encrypted file aside (never deletes it) so a new wallet can be set up.
"""

import pytest

from core.wallet.manager import WalletManager
from core.wallet.storage import WalletStorage


def _manager(tmp_path) -> WalletManager:
    return WalletManager(WalletStorage(tmp_path / "wallet.enc"), rpc_url="")


def test_replace_moves_the_wallet_aside_and_locks(tmp_path):
    wm = _manager(tmp_path)
    wm.generate("old-password")
    wm.unlock("old-password")
    original = (tmp_path / "wallet.enc").read_bytes()

    backup = wm.replace()

    assert not wm.is_unlocked
    assert not wm.storage.exists()
    assert backup.parent == tmp_path
    assert backup.name.startswith("wallet.enc.replaced-")
    assert backup.read_bytes() == original  # kept, byte for byte
    # A new wallet can now be set up.
    wm.generate("new-password")
    assert wm.storage.exists()


def test_replace_twice_keeps_both_backups(tmp_path):
    wm = _manager(tmp_path)
    wm.generate("one-password")
    first = wm.replace()
    wm.generate("two-password")
    second = wm.replace()
    assert first != second
    assert first.exists() and second.exists()


def test_replace_without_a_wallet_is_refused(tmp_path):
    with pytest.raises(ValueError, match="No wallet"):
        _manager(tmp_path).replace()


# ── HTTP route: needs an explicit confirm, refused while unlocked ─────────


def _client(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.routers import wallet as wallet_router

    wm = _manager(tmp_path)
    monkeypatch.setattr(wallet_router, "get_wallet_manager", lambda: wm)
    app = FastAPI()
    app.include_router(wallet_router.router, prefix="/wallet")
    return TestClient(app), wm


def test_route_needs_confirm(tmp_path, monkeypatch):
    client, wm = _client(tmp_path, monkeypatch)
    wm.generate("pw-123456")
    assert client.post("/wallet/replace").status_code == 422
    assert client.post("/wallet/replace", json={"confirm": False}).status_code == 400
    assert wm.storage.exists()
    assert client.post("/wallet/replace", json={"confirm": True}).status_code == 200
    assert not wm.storage.exists()


def test_route_refused_while_unlocked(tmp_path, monkeypatch):
    # Replacing mid-trade would lock the key between the legs of an exit.
    client, wm = _client(tmp_path, monkeypatch)
    wm.generate("pw-123456")
    wm.unlock("pw-123456")
    r = client.post("/wallet/replace", json={"confirm": True})
    assert r.status_code == 409
    assert wm.storage.exists() and wm.is_unlocked


def test_route_without_a_wallet_is_400(tmp_path, monkeypatch):
    client, _ = _client(tmp_path, monkeypatch)
    assert client.post("/wallet/replace", json={"confirm": True}).status_code == 400


def test_replace_clears_the_relayer_key(tmp_path):
    wm = _manager(tmp_path)
    wm.generate("pw-123456")
    wm._relayer_key = "rk"  # as after unlock with relayer creds
    wm.replace()
    assert wm._relayer_key is None


# ── a deploy still in flight must not write into a replacement wallet ─────


def test_deploy_does_not_persist_into_a_replacement_wallet(tmp_path):
    """Lock + replace + generate can run while a deploy waits on the relayer
    (it runs in a worker thread). The deploy's client still acts for wallet
    A; writing A's deposit address into wallet B's file would show B a
    funding address its key doesn't control."""
    from unittest.mock import MagicMock, patch

    wm = _manager(tmp_path)
    old = wm.generate("pw-old-123")
    wm.unlock("pw-old-123")
    wm._relayer_key = "rk"
    client = MagicMock()
    client.signer = old
    client.wallet = "0xDepositOfA"

    def create_client(_wallet):
        # What the other routes do during the relayer wait.
        wm.lock()
        wm.replace()
        wm.generate("pw-new-123")
        return client

    with patch("core.trading.secure_client.get_secure_client", create_client):
        with pytest.raises(ValueError, match="changed"):
            wm.deploy_deposit_wallet()

    assert "deposit_wallet_address" not in wm.storage.load()
    client.close.assert_called_once()


def test_deploy_persists_for_its_own_wallet(tmp_path):
    from unittest.mock import MagicMock, patch

    wm = _manager(tmp_path)
    address = wm.generate("pw-123456")
    wm.unlock("pw-123456")
    client = MagicMock()
    client.signer = address.lower()  # checksum case doesn't matter
    client.wallet = "0xDeposit"
    client.get_trading_approvals_state.return_value.missing.erc20 = ()
    client.get_trading_approvals_state.return_value.missing.erc1155 = ()
    with (
        patch("core.trading.secure_client.get_secure_client", return_value=client),
        patch("core.wallet.manager.neg_risk_adapter_approved", return_value=True),
    ):
        assert wm.deploy_deposit_wallet() == "0xDeposit"
    assert wm.storage.load()["deposit_wallet_address"] == "0xDeposit"


def test_replace_waits_for_a_deposit_address_write_in_progress(tmp_path):
    """The deploy worker checks the owner and then writes the file. If
    replace + generate ran between the two, A's stale record overwrote B's
    file, and B's encrypted key with it."""
    import threading

    wm = _manager(tmp_path)
    old = wm.generate("pw-old-123")
    storage = wm.storage
    in_write, release, archived = threading.Event(), threading.Event(), threading.Event()
    real_write, real_archive = storage._write, storage.archive

    def archive_and_signal():
        backup = real_archive()
        archived.set()
        return backup

    def paused_write(data):
        if threading.current_thread().name == "deploy":
            in_write.set()  # owner check passed, write not done yet
            release.wait(2)
        return real_write(data)

    storage._write = paused_write
    storage.archive = archive_and_signal
    deploy = threading.Thread(
        target=storage.set_deposit_wallet, args=("0xDepositOfA", old), name="deploy"
    )
    deploy.start()
    assert in_write.wait(2)

    replacer = threading.Thread(
        target=lambda: (wm.replace(), wm.generate("pw-new-123")), name="replace"
    )
    replacer.start()
    replacer.join(0.3)
    try:
        assert not archived.is_set()  # it waits for the write in progress
    finally:
        release.set()
    deploy.join(2)
    replacer.join(5)
    assert archived.is_set()
    assert not deploy.is_alive() and not replacer.is_alive()

    new = storage.load()
    assert new["address"] != old  # B's file survived
    assert "deposit_wallet_address" not in new
    wm.unlock("pw-new-123")  # B's key is intact
