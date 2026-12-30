"""从独立目录运行 pytest，避免 pytest 在隔离夹具之前导入宿主插件包。"""
import os
import shutil
import tempfile
from pathlib import Path
import pytest

root = Path(__file__).resolve().parents[3] / 'plugins.v3' / 'doubanwatchsync'
os.environ['WATCHSYNC_TEST_ROOT'] = str(root)
with tempfile.TemporaryDirectory(prefix='watchsync-tests-') as folder:
    for test in Path(__file__).parent.glob('test_*.py'):
        shutil.copyfile(test, Path(folder) / test.name)
    raise SystemExit(pytest.main([folder, '-q', '--tb=short']))
