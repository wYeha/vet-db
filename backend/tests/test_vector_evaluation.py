"""The offline report must never overwrite input data through an alias."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize('target', ['queries', 'index', 'vectors'])
def test_evaluation_rejects_output_hardlink(tmp_path, target):
    inputs = {name: tmp_path / (name + '.input') for name in ('queries', 'index', 'vectors')}
    for name, path in inputs.items():
        path.write_bytes(('unchanged-' + name).encode())
    before = {name: path.read_bytes() for name, path in inputs.items()}
    output = tmp_path / 'report.json'
    try:
        os.link(inputs[target], output)
    except OSError:
        pytest.skip('hardlinks unavailable on this filesystem')
    script = Path(__file__).resolve().parents[2] / 'ingest' / 'evaluate_vectors.py'
    result = subprocess.run([sys.executable, str(script), '--queries', str(inputs['queries']),
                             '--index', str(inputs['index']), '--vectors', str(inputs['vectors']),
                             '--output', str(output)], capture_output=True, timeout=15)
    assert result.returncode == 2
    assert b'output must not overwrite' in result.stderr
    assert {name: path.read_bytes() for name, path in inputs.items()} == before
    assert output.read_bytes() == before[target]
