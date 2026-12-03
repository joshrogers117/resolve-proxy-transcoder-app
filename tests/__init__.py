"""
Synthetic-fixture test harness for the Proxy Transcoder engine.

These tests NEVER touch real camera media. Every test builds a fake card
directory tree of tiny stub files in a tempfile.mkdtemp() tree and tears it
down afterward. The engine modules (detectors.py, resolve_proxy_transcode.py)
are imported by putting the PythonBridge directory on sys.path; only PURE
functions are exercised (classify_media_file, build_reorganize_plan,
execute_reorganize, undo_reorganize, sanitize_label, scan_input_folder).
Nothing here requires a live DaVinci Resolve connection.
"""

import os
import sys

# Put the PythonBridge directory on sys.path so `import detectors` and
# `import resolve_proxy_transcode` resolve the same way bridge.py does.
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_THIS_DIR)
_BRIDGE_DIR = os.path.join(
    _REPO_ROOT, "ProxyTranscoder", "Resources", "PythonBridge"
)
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)

BRIDGE_DIR = _BRIDGE_DIR

# Hermetic Resolve LUT root: LUT staging (resolve_backend._resolve_lut_root)
# must never write into the real /Library/.../DaVinci Resolve/LUT folder.
if not os.environ.get("PROXY_TRANSCODER_LUT_DIR"):
    import tempfile as _tempfile
    os.environ["PROXY_TRANSCODER_LUT_DIR"] = _tempfile.mkdtemp(prefix="ptx_test_lutroot_")
