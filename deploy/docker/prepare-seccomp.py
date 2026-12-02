"""Extend Docker's default filter for the syscalls Bubblewrap uses."""
import hashlib
import json
import sys
from pathlib import Path
from urllib.request import urlopen


REVISION = "a0fa70805f742f7da15b367770d802ea2a86c68b"
SHA256 = "3320527d4568265ac97a077609b1bfd4cfd0d789eeb9239b7e094b1526675406"
URL = f"https://raw.githubusercontent.com/moby/profiles/{REVISION}/seccomp/default.json"
ALLOW = "SCMP_ACT_ALLOW"
USER_NS = 0x10000000


def main(output):
    with urlopen(URL, timeout=30) as response:
        raw = response.read()
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError("Unexpected checksum for the Moby seccomp profile")
    profile = json.loads(raw)
    profile["syscalls"].extend([
        {"names": ["mount", "pivot_root", "umount2"], "action": ALLOW},
        {"names": ["clone"], "action": ALLOW,
         "args": [{"index": 0, "value": USER_NS, "valueTwo": USER_NS, "op": "SCMP_CMP_MASKED_EQ"}]},
        {"names": ["unshare"], "action": ALLOW,
         "args": [{"index": 0, "value": USER_NS, "op": "SCMP_CMP_EQ"}]},
    ])
    output.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
