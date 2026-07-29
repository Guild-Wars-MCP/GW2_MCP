import os
import stat
import sys

import pytest

from gw2mcp.agent.tracelog import write_json_line
from gw2mcp.agent.types import RunTrace


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_jsonl_created_owner_only(tmp_path):
    path = tmp_path / "runs.jsonl"
    write_json_line(RunTrace(question="q", model_id="m"), str(path))
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600
