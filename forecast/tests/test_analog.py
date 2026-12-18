import csv
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from catchment_forecast import analog
from catchment_forecast.extended import COLUMNS

pa = pytest.importorskip('pyarrow')
pytest.importorskip('pyarrow.compute')
pq = pytest.importorskip('pyarrow.parquet')
pytest.importorskip('pandas')

PROJECTS = ['ALPHA', 'BETA', 'GAMMA']


def history_table(path, first='1996-01-01', last='2026-12-31'):
    rng = np.random.default_rng(5)
    days = np.arange(np.datetime64(first), np.datetime64(last) + 1)
    year = days.astype('datetime64[Y]').astype(int) + 1970
    doy = (days - days.astype('datetime64[Y]')).astype(int)
    parts = []
    for i, project in enumerate(PROJECTS):
        tmean = -3 + 12 * np.sin(2 * np.pi * (doy - 110) / 365) + rng.normal(0, 3, len(days)) \
            + .03 * (year - 2010) + i
        precipitation = rng.gamma(.6, 4, len(days))
        snow = precipitation / (1 + np.exp((tmean - 1) / 1.5))
        parts.append({'date': days, 'project_id': np.full(len(days), project, object),
                      'precipitation_mm': precipitation, 'rainfall_mm': precipitation - snow, 'snowfall_mm': snow,
                      'tmean_degC': tmean, 'tmax_degC': tmean + 5, 'tmin_degC': tmean - 4,
                      'shortwave_down_mean_W_m2': rng.uniform(20, 300, len(days)),
                      'relative_humidity_pct': rng.uniform(40, 95, len(days)),
                      'net_radiation_mean_W_m2': rng.normal(50, 30, len(days)),
                      'wind_speed_m_s': rng.uniform(1, 6, len(days)),
                      'vapor_pressure_deficit_kPa': rng.uniform(.05, 1.5, len(days)),
                      'soil_temperature_layer1_degC': tmean / 2})
    table = {key: np.concatenate([part[key] for part in parts]) for key in parts[0]}
    table['date'] = pa.array(table['date'], pa.date32())
    pq.write_table(pa.table(table), path)
    return table


def test_blocks_follow_how_far_each_system_reaches():
    assert analog.blocks_of(23, 44) == [(23, 29, 'weekly'), (30, 36, 'weekly'), (37, 43, 'weekly'),
                                        (44, 73, 'seasonal'), (74, 103, 'seasonal'), (104, 133, 'seasonal'),
                                        (134, 163, 'seasonal'), (164, 180, 'seasonal')]
    assert analog.blocks_of(17, 34)[:4] == [(17, 23, 'weekly'), (24, 30, 'weekly'), (31, 34, 'weekly'),
                                            (35, 64, 'seasonal')]
    assert analog.blocks_of(23, 34)[-1] == (155, 180, 'seasonal')
    assert analog.blocks_of(23, 0)[0] == (23, 52, 'seasonal')
    assert analog.blocks_of(23, 0)[-1] == (143, 180, 'seasonal')
    assert analog.blocks_of(27, 31)[0] == (27, 31, 'weekly') and analog.blocks_of(27, 31)[-1] == (152, 180, 'seasonal')


def test_regress_is_the_slope_through_the_origin_in_zero_to_one():
    rng = np.random.default_rng(1)
    forecast, years = rng.normal(0, 1, 2000), rng.integers(1, 21, 2000)
    beta, correlation, skill = analog.regress(forecast, .5 * forecast, years)
    assert beta == pytest.approx(.5) and correlation == pytest.approx(1) and skill == pytest.approx(1)
    assert analog.regress(forecast, -forecast, years)[0] == 0
    assert analog.regress(forecast, 3 * forecast, years)[0] == 1
    noise = rng.normal(0, 1, 2000)
    beta, _, skill = analog.regress(forecast, noise, years)
    assert beta < .1 and skill < .01


def test_fit_gives_one_for_a_hindcast_that_saw_the_weather(tmp_path):
    table = history_table(tmp_path / 'history.parquet')
    days = table['date'].to_numpy(zero_copy_only=False).astype('datetime64[D]')
    folder = tmp_path / 'hindcast' / 'ec46_adjusted'
    folder.mkdir(parents=True)
    for year in range(2008, 2020):
        for month in range(1, 13):
            start = date(year, month, 1)
            valid = np.datetime64(start) + np.arange(12)
            rows = np.flatnonzero(np.isin(days, valid))
            count = 2 * len(rows)
            pq.write_table(pa.table({
                'init_time': pa.array([datetime(year, month, 1, tzinfo=timezone.utc)] * count,
                                      pa.timestamp('s', tz='UTC')),
                'member': np.repeat(['c00', 'p01'], len(rows)),
                'lead_day': np.tile((days[rows] - np.datetime64(start)).astype(int) + 1, 2),
                'valid_date': pa.array(np.tile(days[rows], 2), pa.date32()),
                'project_id': np.tile(table['project_id'][rows], 2),
                'tmean_degC': np.tile(table['tmean_degC'][rows], 2),
                'precipitation_mm': np.tile(table['precipitation_mm'][rows], 2)}), folder / f'{start:%Y%m%d}00.parquet')
    out = tmp_path / 'fit.csv'
    analog.fit(tmp_path / 'history.parquet', tmp_path / 'hindcast', out, ('ec46',))
    rows = list(csv.DictReader(open(out)))
    assert {row['column'] for row in rows} == set(analog.SHIFTED)
    assert sorted({int(row['first_lead_day']) for row in rows}) == list(range(1, 7))
    assert all(float(row['beta']) == 1 and float(row['skill']) == pytest.approx(1) for row in rows)
    assert all(row['all_months'] == '0' and int(row['years']) >= analog.MIN_YEARS for row in rows)


def frame(columns):
    return pa.table(columns)


def sfs_table(path, version, starts, months, members, values):
    """An SFS table (catchment_forecast.sfs) with values(start, month, project index) for every member."""
    rows = [(start, member, k, p) for start in starts for member in members for k in range(months)
            for p in range(len(PROJECTS))]
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({
        'system': ['sfs'] * len(rows), 'version': [version] * len(rows),
        'init_time': pa.array([datetime(s.year, s.month, 1, tzinfo=timezone.utc) for s, *_ in rows],
                              pa.timestamp('s', tz='UTC')),
        'member': [m for _, m, _, _ in rows], 'lead_month': pa.array([k for *_, k, _ in rows], pa.int8()),
        'valid_month': pa.array([analog.add_months(s, k) for s, _, k, _ in rows], pa.date32()),
        'project_id': [PROJECTS[p] for *_, p in rows],
        'tmean_degC': [values(s, k, p)[0] for s, _, k, p in rows],
        'precipitation_mm': [values(s, k, p)[1] for s, _, k, p in rows]}), path)


def test_sfs_fit_gives_high_beta_for_a_reforecast_that_saw_the_months(tmp_path):
    table = history_table(tmp_path / 'history.parquet')
    days = table['date'].to_numpy(zero_copy_only=False).astype('datetime64[D]')
    months = days.astype('datetime64[M]')
    project = np.asarray(table['project_id'])
    monthly = {}
    for column in analog.SHIFTED:
        values = np.asarray(table[column])
        for p, name in enumerate(PROJECTS):
            rows = project == name
            for month in np.unique(months[rows]):
                monthly[column, month, p] = values[rows][months[rows] == month].mean()
    starts = [date(year, 1, 1) for year in range(1996, 2026)]
    seen = lambda start, k, p: tuple(monthly[c, np.datetime64(analog.add_months(start, k), 'M'), p]
                                     for c in analog.SHIFTED)
    sfs_table(tmp_path / 'sfs' / 'reforecast' / 'beta1_01.parquet', 'beta1', starts, 12, ['0', '1'], seen)
    out = tmp_path / 'sfs_fit.csv'
    analog.fit(tmp_path / 'history.parquet', None, out, ('sfs',), tmp_path / 'sfs')
    rows = list(csv.DictReader(open(out)))
    assert {(row['system'], row['month']) for row in rows} == {('sfs-beta1', '1')}
    leads = sorted({int(row['first_lead_day']) for row in rows})
    assert leads == list(range(1, analog.SFS_HORIZON - analog.MONTH + 2))
    assert all(int(row['years']) == 30 and 0 <= float(row['beta']) <= 1 for row in rows)
    for row in rows:
        if row['first_lead_day'] == '1':
            assert float(row['beta']) > .8 and float(row['skill']) > .6 and float(row['correlation']) > .9


def product_table(path, day):
    """A product of day with two members of aifs to day 22, ifs to 15 and gefs to 16, from lead day -4."""
    rng = np.random.default_rng(2)
    init = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    parts = []
    for system, last in (('aifs', 22), ('ifs', 15), ('gefs', 16)):
        leads = np.arange(-4, last + 1)
        count = 2 * len(leads) * len(PROJECTS)
        parts.append({'init_time': pa.array([init] * count, pa.timestamp('s', tz='UTC')),
                      'system': [system] * count, 'member': np.repeat(['c00', 'p01'], count // 2),
                      'lead_day': pa.array(np.tile(np.repeat(leads, len(PROJECTS)), 2), pa.int16()),
                      'valid_date': pa.array(np.tile(np.repeat(np.datetime64(day) + leads - 1, len(PROJECTS)), 2),
                                             pa.date32()),
                      'project_id': np.tile(PROJECTS, 2 * len(leads)),
                      **{column: rng.uniform(0, 5, count) for column in COLUMNS}})
    pq.write_table(pa.concat_tables([frame(part) for part in parts]), path)


def extended_table(path, day, members, value=lambda system, member: 2.):
    """An extended table of day: ec46 to day 44, gefs to 34, cfs to 180 and seas5 to 185, with the members of
    members (system: names) and every column value(system, member)."""
    init = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    parts = []
    for system, offset, reach in (('ec46', 2, 44), ('gefs', 1, 34), ('cfs', 4, 180), ('seas5', 30, 185)):
        numbers = np.arange(1, reach + 1)
        names = members[system]
        count = len(names) * len(numbers) * len(PROJECTS)
        parts.append({'init_time': pa.array([init - timedelta(days=offset)] * count, pa.timestamp('s', tz='UTC')),
                      'system': [system] * count, 'member': np.repeat(names, count // len(names)),
                      'lead_day': pa.array(np.tile(np.repeat(numbers + offset, len(PROJECTS)), len(names)),
                                           pa.int16()),
                      'valid_date': pa.array(np.tile(np.repeat(np.datetime64(day) + numbers - 1, len(PROJECTS)),
                                                     len(names)), pa.date32()),
                      'project_id': np.tile(PROJECTS, len(names) * len(numbers)),
                      **{column: np.repeat([value(system, name) for name in names], count // len(names))
                         for column in COLUMNS}})
    pq.write_table(pa.concat_tables([frame(part) for part in parts]), path)


def test_make_takes_the_members_then_the_shifted_years(tmp_path):
    history = history_table(tmp_path / 'history.parquet')
    day = date(2026, 12, 1)
    product_table(tmp_path / 'product.parquet', day)
    extended_table(tmp_path / 'extended.parquet', day, {system: ['a', 'b'] for system in analog.HINDCASTS})
    with open(tmp_path / 'fit.csv', 'w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(analog.FIT)
        for system in analog.HINDCASTS:
            for column in analog.SHIFTED:
                for month in range(1, 13):
                    writer.writerow([system, column, 1, month, 1, 100, 20, 0, .5, .2])
    # SFS: on 12-01 the run of November (version beta1), 5 degC and 4 mm a day against a model climate of 2 and 2.
    sfs = tmp_path / 'sfs'
    sfs_table(sfs / 'forecast' / '202611.parquet', 'beta1', [date(2026, 11, 1)], 12, ['0', '1', '2'],
              lambda start, k, p: (5., 4.))
    sfs_table(sfs / 'reforecast' / 'beta1_11.parquet', 'beta1', [date(y, 11, 1) for y in range(1991, 2026)], 12,
              ['0', '1'], lambda start, k, p: (2., 2.))
    with open(tmp_path / 'sfs_fit.csv', 'w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(analog.FIT)
        for column in analog.SHIFTED:
            writer.writerow(['sfs-beta1', column, 1, 11, 1, 100, 30, 0, .5, .2])
    out = tmp_path / 'analog' / '20261201.parquet'
    analog.make(day, tmp_path / 'product.parquet', tmp_path / 'extended.parquet', tmp_path / 'history.parquet',
                [tmp_path / 'fit.csv', tmp_path / 'sfs_fit.csv'], out, sfs)
    table = pq.read_table(out).to_pandas()
    blocks = list(csv.DictReader(open(out.with_name('20261201_blocks.csv'))))
    assert sorted(table['forecast'].unique()) == ['F1', 'F3', 'F4', 'F6']
    members = table[table['part'] == 'member']
    for name, system, last in (('F1', 'aifs', 22), ('F3', 'ifs', 15), ('F4', 'gefs', 16)):
        rows = members[members['forecast'] == name]
        assert set(rows['system']) == {system} and rows['lead_day'].min() == -4 and rows['lead_day'].max() == last
        years = table[(table['forecast'] == name) & (table['part'] == 'analog')]
        assert sorted(years['member'].unique()) == [str(y) for y in range(1996, 2026)]
        assert years['lead_day'].min() == last + 1 and years['lead_day'].max() == analog.LAST
    years = table[table['part'] == 'analog']
    assert pd_date(years['source_date']).max() <= np.datetime64('2026-11-25')
    lead = years['lead_day'].to_numpy()
    start = np.array([np.datetime64(f'{y}-12-01') for y in years['member'].astype(int)])
    assert (pd_date(years['source_date']) == start + lead - 1).all()
    assert (pd_date(years['valid_date']) == np.datetime64('2026-12-01') + lead - 1).all()
    f1 = years[years['forecast'] == 'F1']
    assert set(f1[f1['lead_day'] == 23]['system']) == {'ec46'} and set(f1[f1['lead_day'] == 50]['system']) == {'seas5'}
    f4 = years[years['forecast'] == 'F4']
    assert set(f4[f4['lead_day'] == 17]['system']) == {'gefs'} and set(f4[f4['lead_day'] == 40]['system']) == {'cfs'}
    f6 = years[years['forecast'] == 'F6']
    assert set(f6[f6['lead_day'] == 17]['system']) == {'gefs'} and set(f6[f6['lead_day'] == 40]['system']) == {'sfs'}
    assert f6['lead_day'].max() == analog.LAST
    seasonal = [b for b in blocks if b['forecast'] == 'F6' and int(b['first_day']) >= 35]
    assert {b['system'] for b in seasonal} == {'sfs-beta1'}
    assert {(b['first_day'], b['first_lead_day']) for b in seasonal if b['project_id'] == 'ALPHA'
            and b['column'] == 'tmean_degC'} == {('35', '65'), ('65', '95'), ('95', '125'), ('125', '155'),
                                                ('155', '185')}
    for b in seasonal:
        if b['column'] == 'tmean_degC':
            assert (float(b['forecast_mean']), float(b['climate_mean']), float(b['shift'])) == (5, 2, 3)
        else:
            assert float(b['shift']) == pytest.approx((4 + analog.EPS) / (2 + analog.EPS), rel=1e-3)

    first, grid = analog.read_history(tmp_path / 'history.parquet', PROJECTS, date(2026, 11, 25))
    slope = analog.trends(first, grid)
    source = {key: history_value(history, key) for key in ('tmean_degC', 'tmax_degC', 'tmin_degC',
                                                           'precipitation_mm')}
    centre = f1[f1['lead_day'] == 26]
    for project, p in zip(PROJECTS, range(len(PROJECTS))):
        rows = centre[centre['project_id'] == project]
        when = pd_date(rows['source_date'])
        trend = slope[p] * (2026 - rows['member'].astype(int).to_numpy())
        shift = [b for b in blocks if b['forecast'] == 'F1' and b['first_day'] == '23' and
                 b['project_id'] == project and b['column'] == 'tmean_degC'][0]
        assert float(shift['forecast_mean']) == 2 and float(shift['beta']) == 1
        assert float(shift['shift']) == pytest.approx(2 - float(shift['climate_mean']), abs=1e-3)
        old = source['tmean_degC'](project, when)
        assert rows['tmean_degC'].to_numpy() == pytest.approx(old + trend + float(shift['shift']), abs=1e-3)
        assert (rows['tmax_degC'] - rows['tmin_degC']).to_numpy() == pytest.approx(
            source['tmax_degC'](project, when) - source['tmin_degC'](project, when))
        factor = [b for b in blocks if b['forecast'] == 'F1' and b['first_day'] == '23' and
                  b['project_id'] == project and b['column'] == 'precipitation_mm'][0]
        expected = (2 + analog.EPS) / (float(factor['climate_mean']) + analog.EPS)
        assert float(factor['shift']) == pytest.approx(expected, rel=1e-3)
        assert rows['precipitation_mm'].to_numpy() == pytest.approx(
            source['precipitation_mm'](project, when) * float(factor['shift']), rel=1e-3)
    first, grid = analog.read_history(tmp_path / 'history.parquet', PROJECTS, date(2026, 11, 25))
    late = f6[f6['lead_day'] == 80]
    for project, p in zip(PROJECTS, range(len(PROJECTS))):
        rows = late[late['project_id'] == project]
        when = pd_date(rows['source_date'])
        trend = slope[p] * (2026 - rows['member'].astype(int).to_numpy())
        assert rows['tmean_degC'].to_numpy() == pytest.approx(source['tmean_degC'](project, when) + trend + 3,
                                                              abs=1e-3)
    assert (years['rainfall_mm'] + years['snowfall_mm']).to_numpy() == pytest.approx(years['precipitation_mm'])

    # Raw: beta 1 everywhere without a fit, so the same as with the fit above, whose beta is 1 throughout.
    raw = tmp_path / 'analog_raw' / '20261201.parquet'
    assert analog.main(['make', '--raw', '--date', '2026-12-01', '--product', str(tmp_path / 'product.parquet'),
                        '--extended', str(tmp_path / 'extended.parquet'), '--history',
                        str(tmp_path / 'history.parquet'), '--sfs', str(sfs), '--output', str(raw)]) == 0
    assert pq.read_table(raw).to_pandas().equals(table)
    assert list(csv.DictReader(open(raw.with_name('20261201_blocks.csv')))) == blocks
    with pytest.raises(SystemExit):
        analog.main(['make', '--date', '2026-12-01', '--product', str(tmp_path / 'product.parquet'),
                     '--history', str(tmp_path / 'history.parquet'), '--output', str(raw)])

    # An SFS table that lacks a catchment leaves F6 and F7 unshifted after the weekly part, the rest as before.
    broken = tmp_path / 'broken'
    sfs_table(broken / 'forecast' / '202611.parquet', 'beta1', [date(2026, 11, 1)], 12, ['0'],
              lambda start, k, p: (5., 4.))
    pq.write_table(pq.read_table(broken / 'forecast' / '202611.parquet').filter(
        pa.compute.not_equal(pq.read_table(broken / 'forecast' / '202611.parquet')['project_id'], 'GAMMA')),
        broken / 'forecast' / '202611.parquet')
    (broken / 'reforecast').mkdir()
    again = tmp_path / 'again' / '20261201.parquet'
    analog.make(day, tmp_path / 'product.parquet', tmp_path / 'extended.parquet', tmp_path / 'history.parquet',
                [tmp_path / 'fit.csv', tmp_path / 'sfs_fit.csv'], again, broken)
    redo = pq.read_table(again).to_pandas()
    same = lambda frame: frame[frame['forecast'] != 'F6'].reset_index(drop=True)
    assert same(redo).equals(same(table))
    f6 = redo[(redo['forecast'] == 'F6') & (redo['part'] == 'analog')]
    assert f6[f6['lead_day'] == 80]['system'].isna().all()
    assert (years['snowfall_mm'] >= 0).all() and (years['rainfall_mm'] >= -1e-12).all()


def pd_date(series):
    return series.to_numpy().astype('datetime64[D]')


def history_value(history, column):
    days = history['date'].to_numpy(zero_copy_only=False).astype('datetime64[D]')
    index = {(p, d): i for i, (p, d) in enumerate(zip(history['project_id'], days))}
    return lambda project, when: np.array([history[column][index[project, d]] for d in when])


def test_members_joins_the_systems_member_by_member(tmp_path):
    day = date(2026, 12, 1)
    product_table(tmp_path / 'product.parquet', day)
    names = {'ec46': ['0', '1', '2'], 'seas5': ['0', '1'], 'gefs': ['10', '2', '0', '1'],
             'cfs': ['2026112600_01', '2026112606_01', '2026112612_01']}
    code = lambda system, member: 100 * list(names).index(system) + names[system].index(member)
    extended_table(tmp_path / 'extended.parquet', day, names, code)
    out = tmp_path / 'members' / '20261201.parquet'
    assert analog.main(['members', '--date', '2026-12-01', '--product', str(tmp_path / 'product.parquet'),
                        '--extended', str(tmp_path / 'extended.parquet'), '--output', str(out)]) == 0
    table = pq.read_table(out).to_pandas()
    product = pq.read_table(tmp_path / 'product.parquet').to_pandas()
    assert sorted(table['forecast'].unique()) == ['F1', 'F3', 'F4']
    # Each member runs from lead day -4 to LAST once per catchment, on the dates of its lead days.
    for (name, trace), rows in table.groupby(['forecast', 'member']):
        assert len(rows) == (analog.LAST + 5) * len(PROJECTS)
        assert sorted(rows['lead_day'].unique()) == list(range(-4, analog.LAST + 1))
        assert (pd_date(rows['valid_date']) == np.datetime64('2026-12-01') + rows['lead_day'].to_numpy() - 1).all()
    # F1 and F3: as many members as SEAS5 (2), EC46's third left out; F4: as many as CFSv2 (3), GEFS cycled.
    expect = {('F1', '01'): ('aifs', 'c00', 22, '0', '0'), ('F1', '02'): ('aifs', 'p01', 22, '1', '1'),
              ('F3', '02'): ('ifs', 'p01', 15, '1', '1'),
              ('F4', '01'): ('gefs', 'c00', 16, '0', '2026112600_01'),
              ('F4', '03'): ('gefs', 'c00', 16, '2', '2026112612_01')}
    assert sorted(table[table['forecast'] == 'F1']['member'].unique()) == ['01', '02']
    assert sorted(table[table['forecast'] == 'F4']['member'].unique()) == ['01', '02', '03']
    for (name, trace), (daily, source, last, weekly, seasonal) in expect.items():
        rows = table[(table['forecast'] == name) & (table['member'] == trace)].sort_values(['lead_day', 'project_id'])
        first = rows[rows['lead_day'] <= last]
        assert set(first['system']) == {daily} and set(first['source_member']) == {source}
        own = product[(product['system'] == daily) & (product['member'] == source)].sort_values(
            ['lead_day', 'project_id'])
        for column in COLUMNS:
            assert first[column].to_numpy() == pytest.approx(own[column].to_numpy())
        later = {'F1': ('ec46', 44, 'seas5'), 'F3': ('ec46', 44, 'seas5'), 'F4': ('gefs', 34, 'cfs')}[name]
        middle = rows[(rows['lead_day'] > last) & (rows['lead_day'] <= later[1])]
        end = rows[rows['lead_day'] > later[1]]
        assert set(middle['system']) == {later[0]} and set(middle['source_member']) == {weekly}
        assert set(end['system']) == {later[2]} and set(end['source_member']) == {seasonal}
        for column in COLUMNS:
            assert (middle[column] == code(later[0], weekly)).all() and (end[column] == code(later[2], seasonal)).all()
