#!/usr/bin/env bash
# Write the BIDS iEEG dataset that the tests of dandi-cli read, whose recording is an NWB file
# stored as Zarr v2, and upload it to DANDI:000027, the Dandiset of such test data.
#
# Needs only bash, curl and git. uv, Python and all they install go into a scratch directory,
# which is removed when this script ends, however it ends:
# - Python 3.11 with hdmf-zarr < 0.14, which writes the NWB file as Zarr v2 (run.py beside it),
#   as hdmf-zarr >= 0.14 writes only Zarr v3;
# - Python 3.13 with the dandi-cli this script is part of, which validates the dataset and
#   uploads it.
#
# The dataset goes into the folder $FOLDER (default: ieeg-nwb-zarr) of the Dandiset $DANDISET
# (default: 000027) on the DANDI instance $DANDI_INSTANCE (default: dandi), e.g.
#   DANDI_INSTANCE=dandi-sandbox DANDISET=000123 bash run.sh
# to try it on the sandbox first. Its assets already there are left as they are. dandi asks
# for a DANDI API key unless DANDI_API_KEY is set. Publishing the new version is left to the
# web interface. README.md beside it says how to clone, run and clean up.

set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repository="$(cd "$here/../.." && pwd)"
dandiset="${DANDISET:-000027}"
folder="${FOLDER:-ieeg-nwb-zarr}"
export DANDI_INSTANCE="${DANDI_INSTANCE:-dandi}"
sandbox="$(mktemp -d -t nwb-zarr-test-data-XXXXXX)"
cleanup() {
    # uv leaves some of its cache read-only.
    chmod -R u+w "$sandbox" 2> /dev/null || true
    rm -rf "$sandbox"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

export UV_CACHE_DIR="$sandbox/uv-cache"
export UV_PYTHON_INSTALL_DIR="$sandbox/python"

echo "Installing uv, Python, hdmf-zarr < 0.14 and dandi-cli into $sandbox"
curl -LsSf https://astral.sh/uv/install.sh | env UV_UNMANAGED_INSTALL="$sandbox/bin" sh > /dev/null
uv="$sandbox/bin/uv"
"$uv" venv --quiet --python 3.11 "$sandbox/writer"
"$uv" pip install --quiet --python "$sandbox/writer/bin/python" "hdmf-zarr >= 0.13, < 0.14"
"$uv" venv --quiet --python 3.13 "$sandbox/uploader"
"$uv" pip install --quiet --python "$sandbox/uploader/bin/python" "${repository}[zarr]"
# dandi runs the BIDS validator installed beside it
export PATH="$sandbox/uploader/bin:$PATH"

version="$(python -c 'import dandi; print(dandi.__version__)')"
if [[ "$version" == 0+* ]]; then
    echo "dandi-cli has no version ($version), which DANDI refuses: clone it with its history (README.md)" >&2
    exit 1
fi
echo "Writing the dataset into $dandiset/$folder, to upload it with dandi-cli $version"
cd "$sandbox"
dandi download --download dandiset.yaml "dandi://$DANDI_INSTANCE/$dandiset"
"$sandbox/writer/bin/python" "$here/run.py" "$dandiset/$folder"

cd "$dandiset"
# BIDS does not know NWB files stored as Zarr (*.nwb.zarr) yet, so the BIDS validator may report
# every file in one as not part of BIDS (NOT_INCLUDED), hdmf-zarr does not read NWB files storing
# data with the pickle codec, as hdmf-zarr < 0.14 did, and pynwb.validate() finds no IO for
# Zarr v2: the dataset must have no other error, and is then uploaded regardless of those.
dandi validate --format json_lines "$folder" > "$sandbox/validation.jsonl" || true
python - "$sandbox/validation.jsonl" << 'PYTHON'
import json
import sys

with open(sys.argv[1]) as results:
    errors = [
        result
        for result in map(json.loads, results)
        if result["severity"] in ("ERROR", "CRITICAL")
        and not (result["id"] == "BIDS.NOT_INCLUDED" and ".nwb.zarr/" in (result["path"] or ""))
        and not (result["id"].startswith("NWBI.") and "pickle" in result["message"])
        and not (result["id"] == "pynwb.GENERIC" and "Could not find an IO" in result["message"])
    ]
for error in errors:
    print(f"{error['id']}: {error['path']}: {error['message']}", file=sys.stderr)
sys.exit(bool(errors))
PYTHON
dandi upload --existing skip --validation ignore "$folder"
echo "Uploaded. Publish a new version of the Dandiset in its web page."
