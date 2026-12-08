"""Keep stdio MCP stdout intact and capture errors before Alumnium's logger starts."""
import json
import os
import sys
from pathlib import Path

descriptor = os.open(os.environ["OMW_MCP_STDERR_PATH"], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
os.dup2(descriptor, 2)
os.close(descriptor)
# Keep Chrome alive while MCP flushes evidence after the controller deadline.
if os.getpgrp() != os.getpid():
    os.setsid()
target = Path(os.environ["OMW_MCP_PROCESS_PATH"])
temporary = target.with_suffix(".tmp")
with temporary.open("x") as stream:
    json.dump({"pid": os.getpid(), "pgid": os.getpgrp()}, stream)
    stream.flush()
    os.fsync(stream.fileno())
os.replace(temporary, target)
os.execv(sys.argv[1], sys.argv[1:])
