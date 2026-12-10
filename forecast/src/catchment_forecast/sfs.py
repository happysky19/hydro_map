"""Monthly means per catchment of NOAA's SFS Beta, the prototype of the Seasonal Forecast System that is to follow
CFSv2, from its open archive on AWS: the run of a month and the reforecast of the same version and start month.

    python -m catchment_forecast.sfs forecast --month 2026-12 --geojson CATCHMENTS --output SFS [--version beta3]
    python -m catchment_forecast.sfs reforecast --month 12 --version beta3 --geojson CATCHMENTS --output SFS
    python -m catchment_forecast.sfs latest --date 2026-12-10 --geojson CATCHMENTS --output SFS
    python -m catchment_forecast.sfs every --geojson CATCHMENTS --output SFS

The archive keeps each version of the Beta in its own folder (experiments/beta1, beta2, ...). A month's run starts
on the 1st with 31 members to 12 months and is out about the 7th; the reforecast of its start month, run with the
same version from 1991 on with 11 members, comes out a few days before it. Only monthly means cover the whole run
(atm_monthly.zarr, 0.5 degrees, lead 0 the start's own month), so those are used: 2 m temperature and the
precipitation rate, as tmean_degC and precipitation_mm (mm a day), each the area-weighted mean of the cells a
catchment covers, as in the other tables.

forecast writes SFS/forecast/YYYYMM.parquet from the newest version that has the month (or --version);
reforecast writes SFS/reforecast/VERSION_MM.parquet. latest takes the month whose run the analog uses on --date
(run_month: that month from its SFS_DAY on, the month before until then, or the month before that when the run
or its reforecast is not out) and fetches its run and reforecast unless they are there; before SFS_DAY it also
fetches the date's own month once it is out, so that it is there by SFS_DAY. It ends with status 1 when neither
month used has both. every fetches every reforecast of every version that is not there yet, going on past a
failure and ending with status 1 after one. A table is written only when every value is there, and made again
when it lacks a catchment of --geojson. Columns: system, version, init_time, member, lead_month, valid_month,
project_id, tmean_degC, precipitation_mm.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import itertools
import json
import math
from pathlib import Path
import re
import sys
import urllib.parse

import numpy as np

from .gefs import fetch


BUCKET = 'https://noaa-oar-sfsdev-pds.s3.amazonaws.com'
ROOT = 'experiments'
STORE = 'atm_monthly.zarr'
# Variable of the archive: (column, conversion from its units, K and kg m-2 s-1).
VARIABLES = {'tmp2m': ('tmean_degC', lambda v: v - 273.15), 'pratesfc': ('precipitation_mm', lambda v: v * 86400.)}
SFS_DAY = 9
THREADS = 8


def run_month(day):
    """The 1st of the month whose run the analog uses on day: its own month from SFS_DAY on, the one before
    until then."""
    first = day.replace(day=1)
    return first if day.day >= SFS_DAY else previous(first)


def previous(first):
    return (first - timedelta(days=1)).replace(day=1)


def add_months(first, months):
    count = first.year * 12 + first.month - 1 + months
    return date(count // 12, count % 12 + 1, 1)


def local(source):
    return not source.startswith(('http://', 'https://'))


def prefixes(source, prefix):
    """The names of the folders under prefix (ending in /) in the archive."""
    if local(source):
        folder = Path(source) / prefix
        return sorted(path.name for path in folder.iterdir() if path.is_dir()) if folder.is_dir() else []
    names, token = [], None
    while True:
        address = f'{source}/?list-type=2&delimiter=/&prefix={prefix}'
        if token:
            address += '&continuation-token=' + urllib.parse.quote(token, safe='')
        text = fetch(address).decode()
        names += [name[len(prefix):].rstrip('/') for name in re.findall(r'<Prefix>([^<]*)</Prefix>', text)
                  if name != prefix]
        token = (re.findall(r'<NextContinuationToken>([^<]*)</NextContinuationToken>', text) or [None])[0]
        if not token:
            return sorted(names)


def versions(source=BUCKET):
    """The versions of the archive, oldest first."""
    names = [name for name in prefixes(source, f'{ROOT}/') if re.fullmatch(r'beta\d+', name)]
    return sorted(names, key=lambda name: int(name[4:]))


def address(source, version, kind, part):
    return f'{source}/{ROOT}/{version}/{kind}/{part}/{STORE}'


def has(store):
    try:
        fetch(f'{store}/.zmetadata')
        return True
    except FileNotFoundError:
        return False


class Store:
    """A consolidated Zarr (version 2) store read over HTTP or from disk."""

    def __init__(self, location):
        self.location = location
        self.meta = json.loads(fetch(f'{location}/.zmetadata'))['metadata']

    def info(self, name):
        return self.meta[f'{name}/.zarray'], self.meta.get(f'{name}/.zattrs', {})

    def chunk(self, name, index):
        import numcodecs
        array, _ = self.info(name)
        if array.get('filters') or array.get('order', 'C') != 'C':
            raise ValueError(f'{self.location}/{name}: only plain C-ordered chunks are read')
        try:
            raw = fetch(f'{self.location}/{name}/' + array.get('dimension_separator', '.').join(map(str, index)))
        except FileNotFoundError:
            return np.full(array['chunks'], np.nan)
        data = numcodecs.get_codec(dict(array['compressor'])).decode(raw) if array['compressor'] else raw
        values = np.frombuffer(data, dtype=array['dtype']).reshape(array['chunks'])
        fill = array.get('fill_value')
        if values.dtype.kind == 'f':
            values = values.astype(float)
            if isinstance(fill, (int, float)) and np.isfinite(fill):
                values[values == fill] = np.nan
            values[np.abs(values) > 1e20] = np.nan
        return values

    def axis(self, name):
        array, _ = self.info(name)
        if array['chunks'] != array['shape']:
            raise ValueError(f'{self.location}/{name}: an axis must be one chunk')
        return self.chunk(name, [0] * len(array['shape']))


def read_run(location, catchments):
    """(start dates, member names, lead months, {column: starts x members x leads x catchments}) of a run or a
    reforecast store."""
    from .grids import area_mean, regular_cells
    store = Store(location)
    lat, lon = store.axis('lat'), store.axis('lon')
    points, matrix = catchments.on(('sfs', len(lat), lat[0], lat[-1], len(lon), lon[0], lon[-1]),
                                   lambda: regular_cells(lat, lon))
    members = [str(int(m)) for m in store.axis('member')]
    leads = [int(k) for k in store.axis('lead')]
    if 'init' in store.info(next(iter(VARIABLES)))[1]['_ARRAY_DIMENSIONS']:
        units = store.info('init')[1]['units']
        base = date.fromisoformat(re.search(r'since (\d{4}-\d{2}-\d{2})', units).group(1))
        starts = [base + timedelta(days=int(n)) for n in store.axis('init')]
    else:
        starts = None
    out, tasks = {}, []
    for name in VARIABLES:
        array, attrs = store.info(name)
        dims = attrs['_ARRAY_DIMENSIONS']
        if dims[-2:] != ['lat', 'lon'] or array['chunks'][-2:] != array['shape'][-2:]:
            raise ValueError(f'{location}/{name}: each chunk must hold the whole grid')
        order = [dims.index(axis) for axis in ('init', 'member', 'lead') if axis in dims]
        shape = [array['shape'][i] for i in order]
        out[name] = np.full((*([1] if starts is None else []), *shape, len(catchments.ids)), np.nan)
        counts = [math.ceil(s / c) for s, c in zip(array['shape'][:-2], array['chunks'][:-2])]
        tasks += [(name, dims, order, index) for index in itertools.product(*map(range, counts))]

    def work(task):
        name, dims, order, index = task
        array, _ = store.info(name)
        values = store.chunk(name, [*index, 0, 0])
        flat = values.reshape(-1, values.shape[-2] * values.shape[-1])[:, points]
        means = area_mean(matrix, flat).reshape(*values.shape[:-2], -1)
        # A chunk at the end of an axis is stored whole; only its part inside the array counts.
        ends = [min((i + 1) * c, n) for i, c, n in zip(index, array['chunks'], array['shape'])]
        where = [slice(i * c, end) for i, c, end in zip(index, array['chunks'], ends)]
        means = means[tuple(slice(0, part.stop - part.start) for part in where)]
        return name, order, where, means

    with ThreadPoolExecutor(THREADS) as pool:
        for name, order, where, means in pool.map(work, tasks):
            target = out[name] if starts is not None else out[name][0]
            target[tuple(where[i] for i in order)] = np.transpose(means, (*order, len(order)))
    return starts, members, leads, {VARIABLES[name][0]: VARIABLES[name][1](values) for name, values in out.items()}


def write_table(path, version, starts, members, leads, values, ids):
    import pyarrow as pa
    import pyarrow.parquet as pq
    for column, array in values.items():
        if not np.isfinite(array).all():
            raise ValueError(f'{path.name}: {int((~np.isfinite(array)).sum())} values of {column} are missing')
    s, m, k, p = (index.ravel() for index in np.meshgrid(*(np.arange(n) for n in values['tmean_degC'].shape),
                                                         indexing='ij'))
    valid = [[add_months(start, lead) for lead in leads] for start in starts]
    table = pa.table({
        'system': pa.array(['sfs'] * len(s)), 'version': pa.array([version] * len(s)),
        'init_time': pa.array([datetime(start.year, start.month, start.day, tzinfo=timezone.utc) for start in starts],
                              pa.timestamp('s', tz='UTC')).take(pa.array(s)),
        'member': pa.array(members).take(pa.array(m)),
        'lead_month': pa.array(np.array(leads)[k], pa.int8()),
        'valid_month': pa.array([valid[i][j] for i, j in zip(s, k)], pa.date32()),
        'project_id': pa.array(ids).take(pa.array(p)),
        **{column: pa.array(array.ravel()) for column, array in values.items()}})
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix('.part')
    pq.write_table(table, partial, compression='zstd')
    partial.replace(path)
    print(f'Wrote {path}: {len(starts)} starts from {starts[0]} to {starts[-1]}, {len(members)} members, '
          f'{len(leads)} months', flush=True)
    return path


def table_version(path):
    import pyarrow.parquet as pq
    return str(pq.read_table(path, columns=['version'])['version'][0])


def kept(path, catchments):
    """Whether a table written before can be used: it is there and has every catchment (a table made before
    catchments were added is made again)."""
    import pyarrow.parquet as pq
    if not path.exists():
        return False
    missing = set(catchments.ids) - set(pq.read_table(path, columns=['project_id'])['project_id'].to_pylist())
    if missing:
        print(f'{path.name}: no {", ".join(sorted(missing))}, so it is made again', flush=True)
    return not missing


def forecast(month, catchments, output, source=BUCKET, version=None):
    """SFS/forecast/YYYYMM.parquet of the run of month (its 1st), or None when it is not out."""
    path = output / 'forecast' / f'{month:%Y%m}.parquet'
    if kept(path, catchments) and (version is None or table_version(path) == version):
        return path
    for name in ([version] if version else reversed(versions(source))):
        location = address(source, name, 'forecast', f'{month:%Y%m}')
        if has(location):
            _, members, leads, values = read_run(location, catchments)
            return write_table(path, name, [month], members, leads, values, catchments.ids)
    print(f'sfs: no run of {month:%Y-%m} out yet', flush=True)
    return None


def reforecast(number, version, catchments, output, source=BUCKET):
    """SFS/reforecast/VERSION_MM.parquet of start month number, or None when version has none."""
    path = output / 'reforecast' / f'{version}_{number:02d}.parquet'
    if kept(path, catchments):
        return path
    location = address(source, version, 'reforecast', f'{number:02d}')
    if not has(location):
        print(f'sfs: {version} has no reforecast of month {number:02d} yet', flush=True)
        return None
    starts, members, leads, values = read_run(location, catchments)
    return write_table(path, version, starts, members, leads, values, catchments.ids)


def fetch_month(month, catchments, output, source):
    """Whether the run of month and its reforecast are there, fetched if need be; a failure is reported."""
    try:
        path = forecast(month, catchments, output, source)
        return bool(path and reforecast(month.month, table_version(path), catchments, output, source))
    except Exception as error:   # one month's failure must not stop the others
        print(f'sfs: the run of {month:%Y-%m} or its reforecast failed: {error}', flush=True)
        return False


def latest(day, catchments, output, source=BUCKET):
    """True when the run the analog uses on day (run_month, or the month before) and its reforecast are there,
    fetched if need be. Before SFS_DAY the day's own month is fetched too as soon as it is out, so that its
    tables are there by SFS_DAY."""
    if day.day < SFS_DAY:
        fetch_month(day.replace(day=1), catchments, output, source)
    return any(fetch_month(month, catchments, output, source) for month in (run_month(day), previous(run_month(day))))


def every(catchments, output, source=BUCKET):
    """True when every reforecast of every version is there; a failure is reported and the rest go on."""
    complete = True
    for version in versions(source):
        for part in prefixes(source, f'{ROOT}/{version}/reforecast/'):
            if re.fullmatch(r'\d\d', part):
                try:
                    complete &= reforecast(int(part), version, catchments, output, source) is not None
                except Exception as error:
                    print(f'sfs: the reforecast of {version} month {part} failed: {error}', flush=True)
                    complete = False
    return complete


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    parsers = {name: commands.add_parser(name, help=text) for name, text in (
        ('forecast', 'The run of one month'), ('reforecast', 'The reforecast of one start month and version'),
        ('latest', 'The run the analog uses on a date, with its reforecast'),
        ('every', 'Every reforecast of every version'))}
    for name, sub in parsers.items():
        sub.add_argument('--geojson', required=True, type=Path, help='Catchment polygons (GeoJSON)')
        sub.add_argument('--output', required=True, type=Path, help='Folder of the forecast and reforecast tables')
        sub.add_argument('--source', default=BUCKET, help=f'Address or folder holding {ROOT}/ (default {BUCKET})')
    parsers['forecast'].add_argument('--month', required=True, type=lambda text: date.fromisoformat(text + '-01'),
                                     help='YYYY-MM')
    parsers['forecast'].add_argument('--version', help='Default: the newest version that has the month')
    parsers['reforecast'].add_argument('--month', required=True, type=int, choices=range(1, 13), help='MM')
    parsers['reforecast'].add_argument('--version', required=True)
    parsers['latest'].add_argument('--date', required=True, type=date.fromisoformat)
    args = parser.parse_args(argv)
    from .aggregate import Catchments
    catchments = Catchments(args.geojson)
    if args.command == 'forecast':
        return 0 if forecast(args.month, catchments, args.output, args.source, args.version) else 1
    if args.command == 'reforecast':
        return 0 if reforecast(args.month, args.version, catchments, args.output, args.source) else 1
    if args.command == 'latest':
        return 0 if latest(args.date, catchments, args.output, args.source) else 1
    return 0 if every(catchments, args.output, args.source) else 1


if __name__ == '__main__':
    sys.exit(main())
