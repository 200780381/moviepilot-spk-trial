# NAS package-feed synchronization

`sync.py` is the deployed standard-library Python synchronizer; `test_sync.py` contains isolated fixtures with no network or NAS access.

The service polls public published releases, validates the explicit package allowlist and manifest, downloads SPKs with bounded HTTP Range concurrency and resumable chunks, verifies complete file/payload hashes and metadata, then refreshes the SSPKS index through its authenticated internal API.

It never installs, stops, upgrades or deletes an application package. Packages declaring silent_upgrade are rejected by this policy. Adding packages requires an explicit policy/recipe update.

Runtime settings select the repository, NAS architecture/DSM version, local app/state directories, internal index URL and dedicated token file. Credentials and the actual LAN deployment configuration are not stored in this public repository.

Normal polling interval: 900 seconds. Failed cycles retry after at most 120 seconds. Download concurrency: default 8, maximum 16. A complete file is published only after integrity and compatibility checks pass; failed/partial downloads preserve the previous package files.

Run the local tests with `python3 -m unittest discover -s deploy -p test_sync.py`.
