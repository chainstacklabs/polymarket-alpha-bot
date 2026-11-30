"""Encrypted wallet file storage."""

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import NotRequired, TypedDict

from core.wallet.encryption import encrypt_private_key, decrypt_private_key


class WalletData(TypedDict):
    address: str
    encrypted_key: str
    salt: str
    created_at: str
    # Deposit-wallet (sigtype-3) fields. Absent in legacy wallet.enc files —
    # the EOA stays the signer; the deposit wallet is the trading account.
    relayer_address: NotRequired[str]
    deposit_wallet_address: NotRequired[str]
    encrypted_relayer_key: NotRequired[str]
    relayer_salt: NotRequired[str]


# Every change to the wallet file holds this: the deploy worker thread's
# check-then-write must not interleave with replace/generate on the event
# loop. Held only for file I/O, never across relayer waits.
_file_lock = threading.Lock()


class WalletStorage:
    """Manages encrypted wallet storage on disk."""

    def __init__(self, path: Path):
        self.path = path

    def exists(self) -> bool:
        """Check if wallet file exists."""
        return self.path.exists()

    def archive(self) -> Path:
        """Move the wallet file aside (never deleted); returns the backup path."""
        from datetime import datetime, timezone

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = self.path.with_name(f"{self.path.name}.replaced-{stamp}")
        with _file_lock:
            self.path.rename(backup)
        return backup

    def load(self) -> WalletData | None:
        """Load wallet data (without decrypting)."""
        if not self.exists():
            return None
        return json.loads(self.path.read_text())

    def _write(self, data: WalletData) -> WalletData:
        """Write via a temp file and an atomic rename: `load()` doesn't take
        the lock, so it must never see a half-written file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(data, indent=2))
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return data

    def save(
        self,
        address: str,
        private_key: str,
        password: str,
        *,
        relayer_api_key: str | None = None,
        relayer_address: str | None = None,
    ) -> WalletData:
        """Encrypt and save wallet, optionally with relayer credentials."""
        encrypted_key, salt = encrypt_private_key(private_key, password)

        data: WalletData = {
            "address": address,
            "encrypted_key": encrypted_key,
            "salt": salt,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        if relayer_api_key and relayer_address:
            enc_relayer, relayer_salt = encrypt_private_key(relayer_api_key, password)
            data["encrypted_relayer_key"] = enc_relayer
            data["relayer_salt"] = relayer_salt
            data["relayer_address"] = relayer_address

        with _file_lock:
            return self._write(data)

    def set_relayer(
        self, relayer_api_key: str, relayer_address: str, password: str
    ) -> WalletData:
        """Attach/replace relayer credentials on an existing wallet (key encrypted)."""
        enc_relayer, relayer_salt = encrypt_private_key(relayer_api_key, password)
        with _file_lock:
            data = self.load()
            if not data:
                raise ValueError("No wallet found")
            data["encrypted_relayer_key"] = enc_relayer
            data["relayer_salt"] = relayer_salt
            data["relayer_address"] = relayer_address
            return self._write(data)

    def set_deposit_wallet(self, deposit_wallet_address: str, owner: str) -> WalletData:
        """Persist the (public) derived deposit-wallet address of `owner`'s key.

        Refuses if the stored wallet is no longer `owner` (replaced while a
        deploy waited on the relayer): its key wouldn't control that address.
        """
        with _file_lock:
            data = self.load()
            if not data:
                raise ValueError("No wallet found")
            if data["address"].lower() != str(owner).lower():
                raise ValueError(
                    "The wallet changed while its deposit wallet was being set "
                    "up; nothing was saved. Unlock the current wallet and "
                    "deploy again."
                )
            data["deposit_wallet_address"] = deposit_wallet_address
            return self._write(data)

    def decrypt(self, password: str) -> str:
        """Decrypt and return the EOA private key."""
        data = self.load()
        if not data:
            raise ValueError("No wallet found")
        return decrypt_private_key(data["encrypted_key"], data["salt"], password)

    def decrypt_relayer_key(self, password: str) -> str | None:
        """Decrypt and return the relayer API key, or None if not set."""
        data = self.load()
        if not data:
            raise ValueError("No wallet found")
        enc = data.get("encrypted_relayer_key")
        salt = data.get("relayer_salt")
        if not enc or not salt:
            return None
        return decrypt_private_key(enc, salt, password)

