import os
import tempfile

# DMM reads its config and opens its database at import time, so set both first.
_tmp = tempfile.mkdtemp(prefix="dmm-tests-")
_cfg = os.path.join(_tmp, "dmm.cfg")
with open(_cfg, "w") as f:
    f.write(
        "[db]\ndb_type=sqlite\ndb_file=%s\n"
        "[fts]\nfts_host=https://fts.test:8446\ncert=/nonexistent/cert.pem\nkey=/nonexistent/key.pem\n"
        % os.path.join(_tmp, "dmm.db")
    )
os.environ["DMM_CONFIG"] = _cfg
os.environ["DMM_LOG_FILE"] = os.path.join(_tmp, "dmm.log")
