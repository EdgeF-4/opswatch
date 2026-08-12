# Dependency policy

OpsWatch 2.0.0 has no third-party Python runtime packages.

The supported runtime is Python 3.10 or newer.

The container uses a minimal Python 3.14 runtime by exact image digest. The
readable tag documents the runtime family. The digest makes review and rebuilds
deterministic.

Why 3.14 is held here:

- it is supported upstream;
- it matches the tested production image;
- moving to another minor line changes SQLite and standard-library behavior and
  requires the full test, demo, image, and vulnerability scan again.

Verification commands:

```bash
python3 -m unittest discover -s tests
docker build --pull -t opswatch:2.0.0 .
docker run --rm opswatch:2.0.0 --version
```

Before updating the digest, review the upstream image release, rebuild with
`--pull`, run all tests and the demo, and scan both operating-system and Python
packages. Record any deliberate hold in this file.
