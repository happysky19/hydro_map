from datetime import date
import itertools
import json
import math

import numpy as np
import pytest

from catchment_forecast import sfs

numcodecs = pytest.importorskip('numcodecs')
pq = pytest.importorskip('pyarrow.parquet')
pytest.importorskip('shapely')

LAT, LON = np.arange(-90, 90.5, .5), np.arange(0, 360, .5)
BOXES = {'A': (-121.2, 46.1, -120.1, 47.3), 'B': (-115.9, 43.2, -114.4, 44.1)}


def store(folder, fields, dims, chunks, axes):
    """A consolidated Zarr store like the archive's: fields {name: values} and axes {name: (values, attrs)}."""
    codec = numcodecs.Blosc(cname='lz4', clevel=5, shuffle=1)
    meta = {'.zgroup': {'zarr_format': 2}}

    def array(name, values, names, size, attrs=None):
        meta[f'{name}/.zarray'] = dict(shape=list(values.shape), chunks=list(size), dtype=values.dtype.str,
                                       fill_value=9.999e20 if values.dtype.kind == 'f' else None, order='C',
                                       filters=None, dimension_separator='.', compressor=codec.get_config(),
                                       zarr_format=2)
        meta[f'{name}/.zattrs'] = {'_ARRAY_DIMENSIONS': names, **(attrs or {})}
        (folder / name).mkdir(parents=True)
        for index in itertools.product(*(range(math.ceil(n / c)) for n, c in zip(values.shape, size))):
            part = values[tuple(slice(i * c, (i + 1) * c) for i, c in zip(index, size))]
            # As Zarr does, a chunk at the end of an axis is stored whole, padded with the fill value.
            fill = 9.999e20 if values.dtype.kind == 'f' else 0
            part = np.pad(part, [(0, c - n) for c, n in zip(size, part.shape)], constant_values=fill)
            (folder / name / '.'.join(map(str, index))).write_bytes(codec.encode(np.ascontiguousarray(part)))

    for name, (values, attrs) in axes.items():
        array(name, values, [name], values.shape, attrs)
    for name, values in fields.items():
        array(name, values.astype('<f4'), dims, chunks)
    (folder / '.zmetadata').write_text(json.dumps({'metadata': meta, 'zarr_consolidated_format': 1}))


def grid_axes(members, leads):
    return {'lat': (LAT, {'units': 'degrees_north'}), 'lon': (LON, {'units': 'degrees_east'}),
            'member': (np.arange(members), {}), 'lead': (np.arange(leads), {'units': 'months'})}


def forecast_store(archive, version, month, offset=0., members=3, leads=4, chunk=None):
    m, k = np.meshgrid(np.arange(members), np.arange(leads), indexing='ij')
    shape = (members, leads, len(LAT), len(LON))
    fields = {'tmp2m': np.broadcast_to((273.15 + offset + 10 * m + k)[..., None, None], shape),
              'pratesfc': np.broadcast_to(((m + 1 + k) / 86400.)[..., None, None], shape)}
    folder = archive / 'experiments' / version / 'forecast' / month / sfs.STORE
    store(folder, fields, ['member', 'lead', 'lat', 'lon'], (chunk or members, 1, len(LAT), len(LON)),
          grid_axes(members, leads))
    return folder


def reforecast_store(archive, version, number, years=range(1991, 1996), members=2, leads=4):
    base = date(1991, number, 1)
    y, m, k = np.meshgrid(np.array(list(years)), np.arange(members), np.arange(leads), indexing='ij')
    shape = (len(years), members, leads, len(LAT), len(LON))
    fields = {'tmp2m': np.broadcast_to((273.15 + (y - 1990) + m / 10 + k / 100)[..., None, None], shape),
              'pratesfc': np.broadcast_to(((y - 1990) / 86400.)[..., None, None], shape)}
    axes = {'init': (np.array([(date(year, number, 1) - base).days for year in years]),
                     {'units': f'days since {base} 00:00:00'}), **grid_axes(members, leads)}
    folder = archive / 'experiments' / version / 'reforecast' / f'{number:02d}' / sfs.STORE
    store(folder, fields, ['init', 'member', 'lead', 'lat', 'lon'], (1, members, 1, len(LAT), len(LON)), axes)


@pytest.fixture
def geojson(tmp_path):
    path = tmp_path / 'catchments.geojson'
    path.write_text(json.dumps(dict(type='FeatureCollection', features=[
        dict(type='Feature', properties=dict(id=key, part='local'),
             geometry=dict(type='Polygon', coordinates=[[(w, s), (e, s), (e, n), (w, n), (w, s)]]))
        for key, (w, s, e, n) in BOXES.items()])))
    return path


def test_run_month_uses_a_month_from_its_ninth_day():
    assert sfs.run_month(date(2026, 12, 8)) == date(2026, 11, 1)
    assert sfs.run_month(date(2026, 12, 9)) == date(2026, 12, 1)
    assert sfs.run_month(date(2027, 1, 3)) == date(2026, 12, 1)
    assert sfs.add_months(date(2026, 11, 1), 3) == date(2027, 2, 1)


def test_versions_are_the_beta_folders_in_number_order(tmp_path):
    for name in ('beta2', 'beta10', 'phase_1', 'beta1'):
        (tmp_path / 'experiments' / name).mkdir(parents=True)
    assert sfs.versions(str(tmp_path)) == ['beta1', 'beta2', 'beta10']


def test_forecast_takes_the_newest_version_and_means_per_catchment(tmp_path, geojson):
    archive = tmp_path / 'archive'
    forecast_store(archive, 'beta1', '202611')
    forecast_store(archive, 'beta2', '202611', offset=100)
    out = tmp_path / 'sfs'
    assert sfs.main(['forecast', '--month', '2026-11', '--geojson', str(geojson), '--output', str(out),
                     '--source', str(archive)]) == 0
    table = pq.read_table(out / 'forecast' / '202611.parquet').to_pandas()
    assert len(table) == 3 * 4 * 2 and set(table['version']) == {'beta2'} and set(table['system']) == {'sfs'}
    assert set(table['project_id']) == set(BOXES) and set(table['member']) == {'0', '1', '2'}
    assert (table['init_time'].dt.date == date(2026, 11, 1)).all()
    m, k = table['member'].astype(int), table['lead_month']
    assert table['tmean_degC'].to_numpy() == pytest.approx(100 + 10 * m + k, abs=1e-3)
    assert table['precipitation_mm'].to_numpy() == pytest.approx(m + 1 + k, rel=1e-5)
    assert set(table[k == 3]['valid_month']) == {date(2027, 2, 1)}


def test_a_chunk_at_the_end_of_an_axis_counts_only_inside_the_array(tmp_path, geojson):
    archive = tmp_path / 'archive'
    forecast_store(archive, 'beta1', '202611', chunk=2)
    out = tmp_path / 'sfs'
    assert sfs.main(['forecast', '--month', '2026-11', '--geojson', str(geojson), '--output', str(out),
                     '--source', str(archive)]) == 0
    table = pq.read_table(out / 'forecast' / '202611.parquet').to_pandas()
    assert set(table['member']) == {'0', '1', '2'}
    m, k = table['member'].astype(int), table['lead_month']
    assert table['tmean_degC'].to_numpy() == pytest.approx(10 * m + k, abs=1e-3)


def test_latest_fetches_the_run_and_its_reforecast(tmp_path, geojson):
    archive = tmp_path / 'archive'
    forecast_store(archive, 'beta1', '202611')
    reforecast_store(archive, 'beta1', 11)
    out = tmp_path / 'sfs'
    common = ['--geojson', str(geojson), '--output', str(out), '--source', str(archive)]
    assert sfs.main(['latest', '--date', '2026-11-05', *common]) == 1
    assert sfs.main(['latest', '--date', '2026-11-10', *common]) == 0
    assert (out / 'forecast' / '202611.parquet').exists()
    table = pq.read_table(out / 'reforecast' / 'beta1_11.parquet').to_pandas()
    assert sorted(set(table['init_time'].dt.year)) == list(range(1991, 1996))
    assert len(table) == 5 * 2 * 4 * 2 and set(table['member']) == {'0', '1'}
    year, m, k = table['init_time'].dt.year, table['member'].astype(int), table['lead_month']
    assert table['tmean_degC'].to_numpy() == pytest.approx(year - 1990 + m / 10 + k / 100, abs=1e-3)
    assert table['precipitation_mm'].to_numpy() == pytest.approx(year - 1990, rel=1e-5)
    assert sfs.main(['latest', '--date', '2026-12-03', *common]) == 0   # still November's, already there
    forecast_store(archive, 'beta1', '202612')
    reforecast_store(archive, 'beta1', 12)
    assert sfs.main(['latest', '--date', '2026-12-07', *common]) == 0   # December's fetched before it is used
    assert (out / 'forecast' / '202612.parquet').exists() and (out / 'reforecast' / 'beta1_12.parquet').exists()


def test_a_table_made_before_a_catchment_was_added_is_made_again(tmp_path, geojson):
    archive = tmp_path / 'archive'
    forecast_store(archive, 'beta1', '202611')
    one = tmp_path / 'one.geojson'
    features = json.loads(geojson.read_text())
    features['features'] = features['features'][:1]
    one.write_text(json.dumps(features))
    out = tmp_path / 'sfs'
    for path in (one, geojson):
        assert sfs.main(['forecast', '--month', '2026-11', '--geojson', str(path), '--output', str(out),
                         '--source', str(archive)]) == 0
    assert set(pq.read_table(out / 'forecast' / '202611.parquet')['project_id'].to_pylist()) == set(BOXES)


def test_every_reforecast_of_every_version(tmp_path, geojson):
    archive = tmp_path / 'archive'
    reforecast_store(archive, 'beta1', 11)
    reforecast_store(archive, 'beta2', 9)
    out = tmp_path / 'sfs'
    assert sfs.main(['every', '--geojson', str(geojson), '--output', str(out), '--source', str(archive)]) == 0
    assert sorted(path.name for path in (out / 'reforecast').iterdir()) == ['beta1_11.parquet', 'beta2_09.parquet']


def test_every_goes_on_past_a_broken_reforecast(tmp_path, geojson):
    archive = tmp_path / 'archive'
    reforecast_store(archive, 'beta1', 11)
    reforecast_store(archive, 'beta2', 9)
    (archive / 'experiments' / 'beta1' / 'reforecast' / '11' / sfs.STORE / 'pratesfc' / '0.0.1.0.0').unlink()
    out = tmp_path / 'sfs'
    assert sfs.main(['every', '--geojson', str(geojson), '--output', str(out), '--source', str(archive)]) == 1
    assert sorted(path.name for path in (out / 'reforecast').iterdir()) == ['beta2_09.parquet']


def test_a_run_with_a_missing_chunk_is_not_written(tmp_path, geojson):
    archive = tmp_path / 'archive'
    folder = forecast_store(archive, 'beta1', '202611')
    (folder / 'tmp2m' / '0.2.0.0').unlink()
    with pytest.raises(ValueError, match='missing'):
        sfs.main(['forecast', '--month', '2026-11', '--geojson', str(geojson), '--output', str(tmp_path / 'sfs'),
                  '--source', str(archive)])
    assert not (tmp_path / 'sfs' / 'forecast' / '202611.parquet').exists()
