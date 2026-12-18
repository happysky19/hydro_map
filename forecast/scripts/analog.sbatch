#!/usr/bin/env bash
# The analog fit on the extended-range and seasonal hindcasts when FIT is not there yet, then the forecasts F1 to F7
# to day 180 (catchment_forecast.analog) of each day from FIRST to LAST that has a product in OPS.
#
#   sbatch --export=ALL [-A ACCOUNT -p PARTITION] forecast/scripts/analog.sbatch HISTORY HINDCAST FIT OPS [FIRST [LAST]]
#
# Submit from the repository root with the Python to use as PYTHON. HINDCAST holds the adjusted hindcasts of
# extended_hindcast.sbatch and hindcast_tables.sbatch (ec46_adjusted, gefs35_adjusted, cfs_adjusted,
# seas5_adjusted); FIT is the fit to read, or to write when it is not there (CSV). Each day reads
# OPS/product/DAY00.parquet and OPS/extended/DAY.parquet and writes OPS/analog/DAY.parquet with
# DAY_blocks.csv beside it. Without FIRST the job only fits; LAST defaults to FIRST. SFS_DIR (default OPS/sfs)
# holds the SFS tables of catchment_forecast.sfs: when it has reforecasts, their fit is made as sfs_fit.csv
# beside FIT when that is not there, and F6 and F7 are shifted by SFS. With RAW=yes the job makes the raw
# forecasts instead (analog make --raw, beta 1 with no fit, so FIT is neither read nor made) into OPS/analog_raw;
# with MEMBERS=yes F1 to F5 from the systems' own members (analog members, which reads neither HISTORY nor FIT)
# into OPS/members.
# The job ends with status 1 when a day with a product got no forecasts.
#SBATCH --job-name=fc-analog
#SBATCH --cpus-per-task=2
#SBATCH --mem=16G
#SBATCH --time=04:00:00
#SBATCH --output=fc-analog_%j.out
set -euo pipefail

if (( $# < 4 )); then
    echo 'Usage: sbatch analog.sbatch HISTORY HINDCAST FIT OPS [FIRST [LAST]]' >&2
    exit 2
fi
history=$1 hindcast=$2 fit=$3 ops=$4 first=${5:-} last=${6:-${5:-}}
export PYTHONPATH=$PWD/forecast/src:$PWD/history/src
python=${PYTHON:-python}
sfs=${SFS_DIR:-$ops/sfs}
sfs_fit=$(dirname "$fit")/sfs_fit.csv
extra=()
[[ -d $sfs/reforecast ]] && extra=(--sfs "$sfs")
if [[ ${MEMBERS:-} == yes ]]; then
    folder=members
elif [[ ${RAW:-} == yes ]]; then
    shape=(--raw) folder=analog_raw
else
    if [[ ! -f $fit ]]; then
        "$python" -m catchment_forecast.analog fit --history "$history" --hindcast "$hindcast" --output "$fit"
    fi
    shape=(--fit "$fit") folder=analog
    if [[ -d $sfs/reforecast ]]; then
        if [[ ! -f $sfs_fit ]]; then
            "$python" -m catchment_forecast.analog fit --history "$history" --systems sfs --sfs "$sfs" \
                --output "$sfs_fit" || echo "SFS fit: not made, so F6 and F7 are not shifted after the weekly part"
        fi
        [[ -f $sfs_fit ]] && shape+=("$sfs_fit")
    fi
fi
[[ -n $first ]] || exit 0
status=0
day=$first
while [[ ! $day > $last ]]; do
    stem=${day//-/}
    if [[ -f $ops/product/${stem}00.parquet && $folder == members ]]; then
        "$python" -m catchment_forecast.analog members --date "$day" --product "$ops/product/${stem}00.parquet" \
            --extended "$ops/extended/$stem.parquet" --output "$ops/members/$stem.parquet" \
            || { echo "$day: no forecasts"; status=1; }
    elif [[ -f $ops/product/${stem}00.parquet ]]; then
        "$python" -m catchment_forecast.analog make --date "$day" --product "$ops/product/${stem}00.parquet" \
            --extended "$ops/extended/$stem.parquet" --history "$history" "${shape[@]}" ${extra[@]+"${extra[@]}"} \
            --output "$ops/$folder/$stem.parquet" || { echo "$day: no forecasts"; status=1; }
    else
        echo "$day: no product in $ops/product"
    fi
    day=$("$python" -c 'import sys; from datetime import date, timedelta
print(date.fromisoformat(sys.argv[1]) + timedelta(days=1))' "$day")
done
exit $status
