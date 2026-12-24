"""Tests for the checks on the clients that the image downloads."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from staker.node import (
    ATTESTATION_COUNTED,
    DOPPELGANGER_FAILURE,
    RELOADED_DOPPELGANGER,
    RUNNER_FAILURE,
)

ROOT = Path(__file__).parents[1]

# The image's test stage has neither the scripts nor the Dockerfile
pytestmark = pytest.mark.skipif(not (ROOT / "scripts").is_dir(), reason="no scripts folder")

# A throwaway key, the same key after its owner revoked it, and its signature of "client\n"
SIGNER = "06B70FAF57244C647E65F09CC8F9D40740166087"
KEY = """\
-----BEGIN PGP PUBLIC KEY BLOCK-----

mDMEayoPvBYJKwYBBAHaRw8BAQdAC9QfGFOhjiphmHPpdhoRMq6lb7jfPSa6YoD1
xk6sU0C0CFRlc3QgS2V5iJMEExYKADsWIQQGtw+vVyRMZH5l8JzI+dQHQBZghwUC
ayoPvAIbAwULCQgHAgIiAgYVCgkICwIEFgIDAQIeBwIXgAAKCRDI+dQHQBZgh4Z5
AQCfZGcyWZb5VU3DHCTldYTPYsg+xytkfEg67qrqWVwIuwD+LzN31iak87Obe075
o/xKuPRgGtjMJ7cUk5TAq6whsgg=
=RLfH
-----END PGP PUBLIC KEY BLOCK-----
"""
REVOKED_KEY = """\
-----BEGIN PGP PUBLIC KEY BLOCK-----

mDMEayoPvBYJKwYBBAHaRw8BAQdAC9QfGFOhjiphmHPpdhoRMq6lb7jfPSa6YoD1
xk6sU0CIeAQgFgoAIBYhBAa3D69XJExkfmXwnMj51AdAFmCHBQJrKg+9Ah0AAAoJ
EMj51AdAFmCH4gAA/3jI/ZLF15YIZT8WP/aeN3RUnc+Of9o+J/wN/2A+JeooAQDt
6IR/gkXsvsxDqP7dzF+4R5t5u260IRgH/hVdMzzeC7QIVGVzdCBLZXmIkwQTFgoA
OxYhBAa3D69XJExkfmXwnMj51AdAFmCHBQJrKg+8AhsDBQsJCAcCAiICBhUKCQgL
AgQWAgMBAh4HAheAAAoJEMj51AdAFmCHhnkBAJ9kZzJZlvlVTcMcJOV1hM9iyD7H
K2R8SDruqupZXAi7AP4vM3fWJqTzs5t7Tvmj/Eq49GAa2MwntxSTlMCrrCGyCA==
=HtZK
-----END PGP PUBLIC KEY BLOCK-----
"""
SIGNATURE = """\
-----BEGIN PGP SIGNATURE-----

iHUEABYKAB0WIQQGtw+vVyRMZH5l8JzI+dQHQBZghwUCayoPvQAKCRDI+dQHQBZg
hzx3AQC/g/zfewgV6KPaEAaF2bcQZdDPzfkKfG1pqpVNK9MxiQD/RRADVp6ktxJj
trLOyBPMGBBjh4astvpiAcWL0wC12wg=
=h/Ah
-----END PGP SIGNATURE-----
"""


def verify(
    tmp_path: Path, content: str = "client\n", signer: str = SIGNER, key: str = KEY
) -> subprocess.CompletedProcess[str]:
    """Run verify.sh on a signed file, with a keyserver that sends key for any fingerprint."""
    (tmp_path / "key.asc").write_text(key)
    curl = tmp_path / "curl"
    curl.write_text(f'#!/bin/sh\ncat "{tmp_path}/key.asc"\n')
    curl.chmod(0o755)
    (tmp_path / "client").write_text(content)
    (tmp_path / "client.sig").write_text(SIGNATURE)
    return subprocess.run(
        [str(ROOT / "scripts" / "verify.sh"), signer, "client"],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )


@pytest.mark.skipif(shutil.which("gpgv") is None, reason="no gpgv")
class TestVerify:
    """verify.sh passes only a file that the pinned key signed."""

    def test_accepts_the_publishers_signature(self, tmp_path):
        result = verify(tmp_path)

        assert result.returncode == 0, result.stderr

    def test_refuses_a_changed_file(self, tmp_path):
        assert verify(tmp_path, content="changed\n").returncode != 0

    def test_refuses_another_signer(self, tmp_path):
        """A keyserver can send another key, and gpgv then accepts what that one signed."""
        result = verify(tmp_path, signer="0" * 40)

        assert result.returncode != 0
        assert "client has no good signature of 0000" in result.stderr

    def test_refuses_a_revoked_key(self, tmp_path):
        """gpgv still calls the signature valid, and ends with 0."""
        assert verify(tmp_path, key=REVOKED_KEY).returncode != 0


def test_the_image_checks_the_messages_that_the_node_reads():
    """The node would never halt a validator that words them in another way."""
    dockerfile = (ROOT / "Dockerfile").read_text()

    [messages] = re.findall(r"(?s)for MESSAGE in (.+?); do", dockerfile)
    for message in (
        RUNNER_FAILURE,
        DOPPELGANGER_FAILURE,
        RELOADED_DOPPELGANGER,
        ATTESTATION_COUNTED,
    ):
        assert message in messages


def test_the_image_checks_every_client():
    dockerfile = (ROOT / "Dockerfile").read_text()
    downloads = [
        run
        for run in re.split(r"\n(?=[A-Z]+ )", dockerfile)
        if run.startswith("RUN") and re.search(r"gethstore|releases/download", run)
    ]

    assert len(downloads) == 3
    for run in downloads:
        assert re.search(r"verify \"|sha256sum --check", run), run
