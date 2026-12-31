import json
from pathlib import Path

import pytest

from tests.gateway.fixtures.config_policy_recovery_probe import _check_persisted_keys


def test_config_policy_recovery_on_ordinary_daemon(tmp_path):
    from tests.gateway.fixtures.config_policy_recovery_probe import probe
    print(json.dumps(probe(tmp_path)))


@pytest.mark.parametrize('late_data', [b'clean', b'second-marker'])
def test_policy_scan_rechecks_the_tree_after_uv_cleanup(tmp_path, monkeypatch, late_data):
    scratch = tmp_path / 'cache/uv/builds-v0/.tmp-test/module.py'
    scratch.parent.mkdir(parents=True)
    scratch.write_bytes(b'building')
    original = Path.read_bytes

    def cleanup(path):
        if path == scratch:
            scratch.unlink()
            (tmp_path / 'late.log').write_bytes(late_data)
        return original(path)

    monkeypatch.setattr(Path, 'read_bytes', cleanup)
    args = tmp_path, tmp_path / 'config.yaml', {'a': 'first-marker', 'b': 'second-marker'}
    if late_data == b'clean':
        _check_persisted_keys(*args)
    else:
        with pytest.raises(AssertionError, match=r'late\.log'):
            _check_persisted_keys(*args)
    assert not scratch.exists()


@pytest.mark.parametrize('error', [PermissionError, FileNotFoundError])
def test_policy_scan_fails_on_persistent_read_errors(tmp_path, monkeypatch, error):
    scratch = tmp_path / 'cache/uv/builds-v0/.tmp-test/module.py'
    scratch.parent.mkdir(parents=True)
    scratch.touch()
    original = Path.read_bytes

    def unreadable(path):
        if path == scratch:
            raise error(path)
        return original(path)

    monkeypatch.setattr(Path, 'read_bytes', unreadable)
    with pytest.raises(error):
        _check_persisted_keys(tmp_path, tmp_path / 'config.yaml', {'a': 'first-marker'})
