# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - the signed commands switch is obeyed
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hydra_umc_bridge_uav import coordinator as module
from hydra_umc_sdk.signed_commands import CommandSigningError, sign_command

JOB = {"job_id": "j", "idempotency_key": "k", "source": "s", "phase": "ABORT", "machine_state": "IDLE", "parameters": {}}


def build():
    return module.UavCoordinator()


def refusal():
    result = build().handle_message(JOB, module.CellState.READY)
    assert not result.accepted
    return result.reason


class SignedJobSwitchTests(unittest.TestCase):
    def test_an_unsigned_job_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "key"
            key.write_text("k" * 64, encoding="ascii")
            os.chmod(key, 0o600)
            switch = {"HYDRA_UMC_UAV_SIGNED_COMMANDS": "yes", "HYDRA_UMC_UAV_COMMAND_KEY_FILE": str(key)}
            with mock.patch.dict(os.environ, switch):
                self.assertIn("not signed", refusal())

    def test_an_expired_abort_with_a_good_signature_is_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "key"
            key.write_text("k" * 64, encoding="ascii")
            os.chmod(key, 0o600)
            switch = {"HYDRA_UMC_UAV_SIGNED_COMMANDS": "yes", "HYDRA_UMC_UAV_COMMAND_KEY_FILE": str(key)}
            signed = sign_command("hydra/bridges/uav/cmd/job", JOB, b"k" * 64, now_ms=1_000_000, expires_in_ms=1_000)
            with mock.patch.dict(os.environ, switch), self.assertLogs("hydra_umc_sdk.signed_commands", level="WARNING") as logs:
                result = build().handle_message(signed, module.CellState.READY)
        self.assertIn("AUDIT accepted an expired ABORT", logs.output[0])
        self.assertTrue(result.accepted, result.reason)

    def test_without_a_key_the_bridge_does_not_start(self):
        with mock.patch.dict(os.environ, {"HYDRA_UMC_UAV_SIGNED_COMMANDS": "yes"}):
            with self.assertRaises(CommandSigningError):
                build()


if __name__ == "__main__":
    unittest.main()
