"""Verify the shared local checks before executing them, including cached copies."""
import hashlib
from pathlib import Path
import tempfile
import urllib.request

REV = "62146f3707df6cf9a90b2d5199f3697af33c1414"
SHA256 = "c9d3c33eedee0c62b34990a7cd9dd2c37f4ec03eaa8d18c5bd23e3cf4ea1b51e"
url = f"https://raw.githubusercontent.com/rckt-corp/.github/{REV}/quality/check.py"
cache = Path.home() / ".cache/rckt-quality" / SHA256
if not cache.exists():
    with urllib.request.urlopen(url, timeout=30) as response:
        source = response.read()
    if hashlib.sha256(source).hexdigest() != SHA256:
        raise SystemExit("Unexpected quality script digest")
    cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=cache.parent, delete=False) as tmp:
        tmp.write(source)
    Path(tmp.name).replace(cache)
source = cache.read_bytes()
if hashlib.sha256(source).hexdigest() != SHA256:
    raise SystemExit("Invalid cached quality script")
exec(compile(source, url, "exec"))
