"""Published JSON identities and their caller-specific byte limits."""

import pytest

from ergora import identity
from ergora.evidence import agent_sources
from ergora.storage import assets


def test_native_and_storage_json_preserve_original_utf8_and_manifest_digests(monkeypatch):
    value = {'é': True, 'a': [1, '雪']}
    raw = '{"a":[1,"雪"],"é":true}'.encode()
    digest = '9faedc9a43c3d93da7b99abd312f5168c54cf6d8b2ecdedd31fc0291c627adc3'
    monkeypatch.setattr(agent_sources, 'PACKET_BYTES', len(raw))
    assert assets.observation_bytes(value, len(raw)) == agent_sources.encode(value) == identity.canonical_json_bytes(value) == raw
    assert agent_sources.sha(value) == identity.canonical_sha256(value) == digest
    assert assets.manifest_digest(value) == '3637d635bc60a5987ce6b75f42bf4f7f4c6447afa03ece4f966b304e0764a6c0'

    monkeypatch.setattr(agent_sources, 'PACKET_BYTES', len(raw) - 1)
    for operation in (agent_sources.encode, agent_sources.sha):
        with pytest.raises(ValueError, match='exceeds .* bytes'):
            operation(value)
    with pytest.raises(ValueError, match='exceeds its complete read capacity'):
        assets.observation_bytes(value, len(raw) - 1)


@pytest.mark.parametrize('number', [float('nan'), float('inf'), -float('inf')])
def test_nonfinite_values_cannot_acquire_a_canonical_identity(number):
    for operation in (identity.canonical_json_bytes, identity.canonical_sha256, agent_sources.encode,
                      agent_sources.sha, assets.observation_bytes):
        with pytest.raises(ValueError):
            operation({'nested': [number]})
