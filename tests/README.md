# Synthetic-Fixture Test Harness

This is the Phase 0.1 safety harness for the Proxy Transcoder engine. Every test builds a fake camera-card directory tree of tiny stub files (containing only the minimal bytes/sidecars each detector keys on) inside a `tempfile.mkdtemp()` tree and removes it in `tearDown` — **no real media is ever touched, and no path outside the temp dir is referenced.** It uses only the Python standard-library `unittest` (no pytest, no third-party deps), and puts the bundled `ProxyTranscoder/Resources/PythonBridge` directory on `sys.path` so the engine imports without DaVinci Resolve. `tests/fixtures.py` is the builder library; `tests/test_detection.py` characterizes correct detection behavior (locks in current correct results); `tests/test_safety.py` encodes the desired safe behavior for Phase 0 (some tests are intentionally red until the matching fixes land — each such test names the finding it documents in its docstring).

Run from the repo root:

```bash
python3 -m unittest discover -s tests -v
```
