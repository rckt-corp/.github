"""Verify the shared local checks before executing them, including cached copies."""
import hashlib
from pathlib import Path
import tempfile
import urllib.request

REV = "25f3e5ec12c62a7398c9ed4ce174a755c23b6246"
SHA256 = "850dbdd7c14023e8fdefccfc5d8f6c8606e070d2646ba32f5101610048357a7f"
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
