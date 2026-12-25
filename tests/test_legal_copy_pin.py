"""The canonical legal copy cannot change without a deliberate hash update."""

from hashlib import sha256
from pathlib import Path

import pytest

COPY_DIR = Path(__file__).resolve().parent.parent / "assets" / "legal"
# Independent baselines of the canonical legal copy. The frontend regenerates its
# prerendered legal sources from these fragments, so regenerating cannot bless a
# legal-text change: an intended edit updates the hash in the same change.
LEGAL_COPY_SHA256 = {
    "terms": "d5c3d927b1534546943c1aa23c0a0563d5119b15e79229a1e4dbddf5068e82b1",
    "privacy": "8f965b2b5e65ea83e61b4973f419f98fbf3aa1e035785bccee14dd81ee81a7f7",
}


@pytest.mark.parametrize("name", LEGAL_COPY_SHA256)
def test_legal_copy_remains_byte_for_byte_identical(name):
    source = (COPY_DIR / f"{name}.html").read_bytes()
    assert sha256(source).hexdigest() == LEGAL_COPY_SHA256[name]
