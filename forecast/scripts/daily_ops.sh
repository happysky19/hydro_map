#!/usr/bin/env bash
# The daily run: the history table to six days before today, the forecast product of today's 00 UTC runs, then the
# extended-range and seasonal table of today (daily_extended.sbatch), when the hindcast has its mappings, and the
# forecasts F1 to F7 to day 180 (catchment_forecast.analog), when the analog fit is there, their raw version
# (shifted by the whole anomaly, with no fit) and F1 to F5 from the systems' own members alone. The history update
# and the run of each system (fetched, aggregated and mapped: daily_product.sbatch and daily_extended.sbatch with
# ONLY) go side by side, each in its own process with its own log, printed here once it ends; the product, the
# table and the forecasts are then made from the tables already there (FETCH=no), so the slowest source alone sets
# the time and no download is tried twice.
#
#   sbatch [-A ACCOUNT -p PARTITION] forecast/scripts/daily_ops.sh CONFIG
#
# Also runs from scrontab or as a plain script. CONFIG is a shell file of settings kept outside the repository:
#   REPO              the repository; the job runs from it
#   PYTHON            the Python of the forecast package (eccodes), with LD_LIBRARY_PATH if it needs one
#   HISTORY_PYTHON    the Python of the history package (cdsapi)
#   HISTORY           the delivered history table, updated in place, with its _catchments.geojson beside it
#   AORC_FULL, WORK   as history/scripts/daily_update.sh takes them
#   HINDCAST          the folder of product_hindcast.sbatch, with the mappings and completion_ops.json
#   AIFS_ROOT         the operational AIFS runs, start folders YYYYMMDDHH
#   WN2_ROOT          the same for WN2; a folder that does not exist leaves WN2 out
#   OPS               the operational folder; the product is OPS/product/YYYYMMDD00.parquet
#   GEFS_MEMBERS, GEFS_HOURS, GEFS_SOURCE, IFS_MEMBERS, IFS_SOURCE, CFS_DAYS   optional, see daily_product.sbatch
#                     and daily_extended.sbatch
#   ANALOG_FIT        optional, the fit of analog fit (default HINDCAST/analog_fit.csv); the forecasts go to
#                     OPS/analog/YYYYMMDD.parquet, the raw ones (analog make --raw) to OPS/analog_raw and F1 to F5
#                     from the systems' own members (analog members) to OPS/members
#   SFS_DIR           optional, the SFS tables (default OPS/sfs); once it has reforecasts (sfs.sbatch), F6 and F7
#                     are shifted by SFS with sfs_fit.csv beside ANALOG_FIT, and after the forecasts each run
#                     fetches the SFS runs and reforecasts out by then and refits sfs_fit.csv when one is new
# Run it once the runs are in (GEFS to day 16 about 06:30 UTC, AIFS about 06:50 UTC). A later run finds the
# history up to date and remakes the product with what has arrived since; a run while another is going stops.
# The runs of the day are aggregated even when the history update fails, since the AIFS runs leave their archive
# within days; the product then waits for the history. Each run also tries again the product of any of the
# CATCH_UP days before today (default 3) that an earlier run took up and left without one. The job ends with
# status 1 when the history update failed or today's product is missing, after everything else, so that
# --mail-type=FAIL reports it.
#SBATCH --job-name=daily-ops
#SBATCH --cpus-per-task=4
#SBATCH --mem=48G
#SBATCH --time=04:00:00
#SBATCH --output=daily-ops_%j.out
set -euo pipefail

if (( $# != 1 )); then
    echo 'Usage: daily_ops.sh CONFIG' >&2
    exit 2
fi
set -a
# shellcheck disable=SC1090
source "$1"
set +a
for name in REPO PYTHON HISTORY_PYTHON HISTORY AORC_FULL WORK HINDCAST AIFS_ROOT WN2_ROOT OPS; do
    [[ -n ${!name:-} ]] || { echo "$1 does not set $name" >&2; exit 2; }
done
unset ONLY FETCH   # set below for each job, never taken from the environment
cd "$REPO"
mkdir -p "$OPS"
exec 9>"$OPS/.daily_ops.lock"
if ! flock -n 9; then
    echo 'Another daily run is going; stopping'
    exit 0
fi
today=$(date -u +%F)
stamp() { echo "$(date -u '+%F %T') UTC: $*"; }
geojson=${HISTORY%.*}_catchments.geojson

# Each part runs in the background with its output in its own log; await waits for parts and prints their logs.
parts=$(mktemp -d)
trap 'rm -rf "$parts"' EXIT
part() {
    local name=$1
    shift
    ( set +e; stamp "$name"; "$@"; status=$?; stamp "$name: ended with status $status"; exit "$status" ) \
        > "$parts/$name.log" 2>&1 &
    echo $! > "$parts/$name.pid"
}
await() {
    local name status=0
    for name; do
        wait "$(< "$parts/$name.pid")" || status=1
        cat "$parts/$name.log"
    done
    return "$status"
}

problems=()
part history env DELIVERY="$HISTORY" PYTHON="$HISTORY_PYTHON" PYTHONPATH="$REPO/history/src" \
    history/scripts/daily_update.sh
daily=(gefs_day1 aifs wn2 gefs ifs) extended=()
for system in "${daily[@]}"; do
    part "$system" env ONLY="$system" bash forecast/scripts/daily_product.sbatch "$HISTORY" "$geojson" "$HINDCAST" \
        "$AIFS_ROOT" "$WN2_ROOT" "$OPS" "$today"
done
for system in ec46 gefs35 cfs seas5; do
    if [[ -f $HINDCAST/${system}_adjusted/mapping.parquet ]]; then
        part "$system" env ONLY="$system" bash forecast/scripts/daily_extended.sbatch "$geojson" "$HINDCAST" "$OPS" \
            "$today"
        extended+=("$system")
    fi
done
stamp "history to $(date -u -d '6 days ago' +%F) and the runs of ${today}, side by side"
await history || problems+=('the history update failed')
# A run that is not in yet is left out of the product, as before; its log says so.
await "${daily[@]}" || true

# The product of a day; with no as second argument, from the tables already there.
product_of() {
    env FETCH="${2:-yes}" bash forecast/scripts/daily_product.sbatch "$HISTORY" "$geojson" "$HINDCAST" \
        "$AIFS_ROOT" "$WN2_ROOT" "$OPS" "$1" || echo "product of $1: not made"
}
# A day this job took up but left without a product (OPS/attempted/DATE) is tried again for CATCH_UP days.
mkdir -p "$OPS/attempted"
for back in $(seq "${CATCH_UP:-3}" -1 1); do
    past=$(date -u -d "$back days ago" +%F)
    if [[ -f $OPS/attempted/$past && ! -f $OPS/product/${past//-/}00.parquet ]]; then
        stamp "product of ${past}, missing so far"
        product_of "$past"
    fi
done
stamp "product of ${today}"
touch "$OPS/attempted/$today"
product_of "$today" no

product=$OPS/product/${today//-/}00.parquet
[[ -f $product ]] || problems+=("no product of $today")
[[ -f $product ]] && "$PYTHON" -c 'import sys
import numpy as np, pyarrow.parquet as pq
table = pq.read_table(sys.argv[1])
keys = {"init_time", "system", "member", "lead_day", "valid_date", "project_id"}
column = lambda name: table[name].to_numpy(zero_copy_only=False)
system, member, lead = column("system").astype(str), column("member").astype(str), column("lead_day")
blank = sum(np.isnan(column(name).astype(float)) for name in table.column_names if name not in keys)
for name in sorted(set(system)):
    rows = system == name
    print(f"{name}: {len(set(member[rows]))} members, lead days {lead[rows].min()} to {lead[rows].max()}, "
          f"{rows.sum():,} rows, {int(blank[rows].sum())} blank values")' "$product"
if (( ${#extended[@]} )); then
    await "${extended[@]}" || true
    stamp "extended-range table of ${today}"
    env FETCH=no bash forecast/scripts/daily_extended.sbatch "$geojson" "$HINDCAST" "$OPS" "$today" \
        || echo "extended-range table: not made"
fi
fit=${ANALOG_FIT:-$HINDCAST/analog_fit.csv}
sfs=${SFS_DIR:-$OPS/sfs}
sfs_fit=$(dirname "$fit")/sfs_fit.csv
fits=("$fit") extra=()
if [[ -d $sfs/reforecast ]]; then
    [[ -f $sfs_fit ]] && fits+=("$sfs_fit")
    extra=(--sfs "$sfs")
fi
if [[ -f $fit && -f $product ]]; then
    stamp "forecasts F1 to F7 of ${today}"
    PYTHONPATH=$REPO/forecast/src:$REPO/history/src "$PYTHON" -m catchment_forecast.analog make --date "$today" \
        --product "$product" --extended "$OPS/extended/${today//-/}.parquet" --history "$HISTORY" \
        --fit "${fits[@]}" ${extra[@]+"${extra[@]}"} --output "$OPS/analog/${today//-/}.parquet" \
        || echo "forecasts F1 to F7: not made"
fi
if [[ -f $product ]]; then
    stamp "raw forecasts F1 to F7 of ${today}"
    PYTHONPATH=$REPO/forecast/src:$REPO/history/src "$PYTHON" -m catchment_forecast.analog make --raw --date "$today" \
        --product "$product" --extended "$OPS/extended/${today//-/}.parquet" --history "$HISTORY" \
        ${extra[@]+"${extra[@]}"} --output "$OPS/analog_raw/${today//-/}.parquet" \
        || echo "raw forecasts F1 to F7: not made"
    stamp "forecasts F1 to F5 from the members of ${today}"
    PYTHONPATH=$REPO/forecast/src:$REPO/history/src "$PYTHON" -m catchment_forecast.analog members --date "$today" \
        --product "$product" --extended "$OPS/extended/${today//-/}.parquet" \
        --output "$OPS/members/${today//-/}.parquet" || echo "forecasts F1 to F5 from the members: not made"
fi
# After the forecasts, so that a download does not hold them up: the SFS runs and reforecasts out by today (the
# next month's as soon as it is out, before it is used), and the SFS fit again when a reforecast is newer.
if [[ -d $sfs/reforecast ]]; then
    stamp "SFS runs and reforecasts out by ${today}"
    PYTHONPATH=$REPO/forecast/src:$REPO/history/src "$PYTHON" -m catchment_forecast.sfs latest --date "$today" \
        --geojson "$geojson" --output "$sfs" || echo "SFS: no run with its reforecast"
    if [[ ! -f $sfs_fit || -n $(find "$sfs/reforecast" -name '*.parquet' -newer "$sfs_fit" -print -quit) ]]; then
        stamp "SFS fit"
        PYTHONPATH=$REPO/forecast/src:$REPO/history/src "$PYTHON" -m catchment_forecast.analog fit \
            --history "$HISTORY" --systems sfs --sfs "$sfs" --output "$sfs_fit" || echo "SFS fit: not made"
    fi
fi
if (( ${#problems[@]} )); then
    message=$(printf '%s; ' "${problems[@]}")
    stamp "done, but: ${message%; }"
    exit 1
fi
stamp "done: $product"
