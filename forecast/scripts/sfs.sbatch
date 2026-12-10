#!/usr/bin/env bash
# SFS Beta tables (catchment_forecast.sfs): every reforecast of every version not fetched yet, then the runs of the
# months given.
#
#   sbatch --export=ALL [-A ACCOUNT -p PARTITION] forecast/scripts/sfs.sbatch GEOJSON SFS [YYYY-MM ...]
#
# Submit from the repository root with the Python to use as PYTHON (it needs numcodecs for the Zarr chunks); the
# compute nodes must reach AWS. A reforecast is about 5 GB to download and a run about 0.5 GB; only the catchment
# means are kept, in SFS/reforecast/VERSION_MM.parquet and SFS/forecast/YYYYMM.parquet. Tables already there are
# skipped, so the job can be resubmitted. It ends with status 1 when a reforecast failed or a month given has no
# run out.
#SBATCH --job-name=fc-sfs
#SBATCH --cpus-per-task=8
#SBATCH --mem=8G
#SBATCH --time=08:00:00
#SBATCH --output=fc-sfs_%j.out
set -euo pipefail

if (( $# < 2 )); then
    echo 'Usage: sbatch sfs.sbatch GEOJSON SFS [YYYY-MM ...]' >&2
    exit 2
fi
geojson=$1 out=$2
shift 2
export PYTHONPATH=$PWD/forecast/src:$PWD/history/src
python=${PYTHON:-python}
status=0
"$python" -m catchment_forecast.sfs every --geojson "$geojson" --output "$out" || status=1
for month in "$@"; do
    "$python" -m catchment_forecast.sfs forecast --month "$month" --geojson "$geojson" --output "$out" || status=1
done
exit $status
