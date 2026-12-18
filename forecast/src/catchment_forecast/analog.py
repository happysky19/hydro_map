"""The forecasts F1 to F7 of a day, each to day 180: a daily system's members for the first weeks, then the
history's years shifted by what an extended-range and then a seasonal system say (analog).

    python -m catchment_forecast.analog fit --history HISTORY --hindcast HINDCAST --output FIT.csv
    python -m catchment_forecast.analog fit --history HISTORY --systems sfs --sfs SFS --output SFS_FIT.csv
    python -m catchment_forecast.analog make --date 2026-12-01 --product OPS/product/2026120100.parquet \\
        --extended OPS/extended/20261201.parquet --history HISTORY --fit FIT.csv [SFS_FIT.csv] [--sfs SFS] \\
        --output OPS/analog/20261201.parquet
    python -m catchment_forecast.analog make --raw --date 2026-12-01 --product ... --extended ... --history HISTORY \\
        [--sfs SFS] --output OPS/analog_raw/20261201.parquet
    python -m catchment_forecast.analog members --date 2026-12-01 --product ... --extended ... \\
        --output OPS/members/20261201.parquet

F1 to F5 are the five planned forecasts; F6 and F7 are F4 and F5 with NOAA's SFS Beta (the coming
successor of CFSv2) in place of CFSv2 after the weekly part, to compare the two.

Each forecast of FORECASTS takes the members of its daily system from the product (lead days -4 on) up to the
last day that system reaches, at most day 22: AIFS and WN2 to 22, IFS to 15, GEFS to 16. From the next day to
day LAST its members are the years of the history, named by the year: each year's weather on the same dates,
from the issue's month and day of that year on (the 28th for 29 February). Only the history up to ANCHOR days
before the date is used, as on the day of issue, and only the years it covers to day LAST. Each year is shifted:

1. Its temperatures are moved to the issue's year along the catchment's linear trend of the annual mean.
2. Blocks: weeks from the first day of the years while the weekly system reaches them (a last part of at least
   MIN_WEEK days counts as a week), then blocks of MONTH days to day LAST from the seasonal system (a last part
   shorter than MIN_MONTH days joins the block before). A block that its system reaches for less than half of
   its days shifts nothing.
3. In each block, catchment and column (tmean and precipitation): F, the mean over the system's members of
   their block means, against C, the mean of the years' block means. The members are mapped onto the history
   (adjust), so F and C share a climate. Temperature anomaly A = F - C; precipitation a = ln((F + EPS) /
   (C + EPS)). SFS (catchment_forecast.sfs) has monthly means only and is not mapped: its F is the mean over the
   members of the run of run_month (or the month before, see sfs_run), C the model's climate from the reforecast
   of the same version and start month (temperature along its linear trend at the start's year), each day of the
   block taking its month's values.
4. Shrinkage from the system's hindcast (fit): shift = beta A, factor = exp(beta a). With --raw beta is 1 in
   every block and no fit is read: the years take the system's whole anomaly, so their mean over a block is
   near the system's own mean (step 5 smooths it between blocks).
5. From day to day the shift and the logarithm of the factor run linearly between the middles of the blocks,
   level before the first middle and after the last.
6. Each year: tmean, tmax and tmin plus the trend and the shift; precipitation times the factor, its snow
   fraction moved by the change of the catchment's snow-fraction curve between the old and the new tmean (rain
   is the rest); vapour pressure deficit times e_s(new tmean) / e_s(old tmean), so relative humidity stays. The
   other columns stay as in the history.

fit computes beta from the adjusted hindcast starts of each system in HINDCAST/SYSTEM_adjusted (each year
mapped with a fit on the others, as adjust hindcast writes them), and for sfs from each reforecast in
SFS/reforecast (each year's model climate from the other years). For every start, window of the system's block
length (WEEK or MONTH) and catchment, the forecast anomaly is taken as above and the observed one from the
history, against the years other than the start's, moved to its year. beta is the slope through the origin of
the observed anomaly on the forecast one over all catchments, per column, first lead day of the window in the
run and month of its middle with the months either side (all months together when those hold fewer than
MIN_YEARS years), limited to [0, 1], so a forecast without skill moves nothing. For sfs the rows are per version
(system sfs-VERSION), start month (month) and first lead day of the window in the run, windows to SFS_HORIZON
days, and beta is 0 with fewer than MIN_YEARS years. FIT.csv also gives the cases and years behind each beta,
the correlation of the anomalies and the skill of the shift out of sample: one minus its mean squared error
over that of the unshifted years, each year shifted with a beta fitted on the other years.

make writes one table with forecast, part (member or analog), system (the daily system, or the system that
shifts that day), init_time, member, lead_day, valid_date, project_id, source_date (the history's date of an
analog row) and COLUMNS, and beside it OUTPUT with _blocks.csv in place of .parquet: every block's F, C,
anomaly, beta and shift per catchment, system being the key of the fit (sfs-VERSION for SFS).

members makes F1 to F5 from the systems' own members alone, joined member by member as GloFAS joins its medium
and extended ranges: the daily system's members to the same day as above, then the weekly system's to the last
day all of them reach, then the seasonal system's to day LAST, or as far as they reach. A forecast has as many
members as the last system it takes; its member k (named 01 on) is the k-th member of each system in natural
order (the control first), cycling through a system with fewer and leaving out the rest of one with more (EC46
has 101). They are mapped onto the history as in the product and the extended table, with no other change. F6
and F7 are left out, as SFS has monthly means only. The table has forecast, system, init_time, member,
source_member (the system's own member), lead_day, valid_date, project_id and COLUMNS; after the daily part
init_time is the day of issue and lead_day counts from it, as for the years in make.
"""

import argparse
import csv
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
import sys
import warnings

import numpy as np

from .adjust import START, phase_curves
from .complete import ANCHOR
from .extended import COLUMNS
from .sfs import add_months, previous, run_month


# Forecast: (daily system of the product, weekly system, seasonal system of the extended table).
FORECASTS = {'F1': ('aifs', 'ec46', 'seas5'), 'F2': ('wn2', 'ec46', 'seas5'), 'F3': ('ifs', 'ec46', 'seas5'),
             'F4': ('gefs', 'gefs', 'cfs'), 'F5': ('wn2', 'gefs', 'cfs'),
             'F6': ('gefs', 'gefs', 'sfs'), 'F7': ('wn2', 'gefs', 'sfs')}
# System of the extended table: the folder of its hindcast (SYSTEM_adjusted) and the length of its blocks.
WEEK, MONTH = 7, 30
HINDCASTS = {'ec46': ('ec46', WEEK), 'gefs': ('gefs35', WEEK), 'cfs': ('cfs', MONTH), 'seas5': ('seas5', MONTH)}
# The monthly seasonal system, not in the extended table (catchment_forecast.sfs), and the days of its runs fitted.
SFS = 'sfs'
SFS_HORIZON = 280
MEMBER_DAYS = 22
LAST = 180
MIN_WEEK, MIN_MONTH = 4, 10
EPS = .1
MIN_YEARS = 10
SHIFTED = ('tmean_degC', 'precipitation_mm')
TEMPERATURES = ('tmean_degC', 'tmax_degC', 'tmin_degC')
FIT = ['system', 'column', 'first_lead_day', 'month', 'beta', 'cases', 'years', 'all_months', 'correlation',
       'skill']
BLOCKS = ['forecast', 'system', 'first_day', 'last_day', 'first_lead_day', 'month', 'project_id', 'column',
          'forecast_mean', 'climate_mean', 'anomaly', 'beta', 'shift']


def read_history(path, projects, last=None):
    """(first date, {column: projects x days}) of the history's COLUMNS, up to the date last."""
    import pyarrow.parquet as pq
    table = pq.read_table(path, columns=['date', 'project_id', *COLUMNS])
    days = table['date'].to_numpy(zero_copy_only=False).astype('datetime64[D]')
    ids = table['project_id'].to_numpy(zero_copy_only=False)
    position = {project: i for i, project in enumerate(projects)}
    code = np.array([position.get(project, -1) for project in ids])
    keep = code >= 0
    if last is not None:
        keep &= days <= np.datetime64(last)
    missing = set(projects) - set(ids[keep])
    if missing:
        raise ValueError(f'{path} has no history for {", ".join(sorted(missing))}')
    first = days[keep].min()
    index = (days[keep] - first).astype(int)
    grid = {}
    for column in COLUMNS:
        values = np.full((len(projects), index.max() + 1), np.nan)
        values[code[keep], index] = table[column].to_numpy(zero_copy_only=False).astype(float)[keep]
        grid[column] = values
    return first, grid


def trends(first, grid):
    """Per catchment, the linear trend (degC a year) of the annual mean tmean over the years with every day."""
    t = grid['tmean_degC']
    year = (first + np.arange(t.shape[1])).astype('datetime64[Y]').astype(int) + 1970
    years = np.unique(year)
    means = np.full((len(t), len(years)), np.nan)
    for i, y in enumerate(years):
        part = t[:, year == y]
        full = np.isfinite(part).sum(axis=1) >= 365
        means[full, i] = np.nanmean(part[full], axis=1)
    out = np.zeros(len(t))
    for p in range(len(t)):
        ok = np.isfinite(means[p])
        if ok.sum() >= 10:
            out[p] = np.polyfit(years[ok], means[p, ok], 1)[0]
    return out


def anniversary(day, year):
    return day.replace(year=year, day=28 if (day.month, day.day) == (2, 29) else day.day)


def traces(first, grid, day, offsets, columns, exclude=None):
    """(years, start dates, {column: years x offsets x projects}): each year's history from day's month and day
    of that year at these day offsets, for the years with every value; exclude leaves out one year."""
    count = next(iter(grid.values())).shape[1]
    years, starts, parts = [], [], {column: [] for column in columns}
    last_year = (first + count).astype('datetime64[Y]').astype(int) + 1970
    for year in range(first.astype('datetime64[Y]').astype(int) + 1970, last_year + 1):
        if year == exclude:
            continue
        start = anniversary(day, year)
        index = (np.datetime64(start) - first).astype(int) + offsets
        if index.min() < 0 or index.max() >= count:
            continue
        values = {column: grid[column][:, index].T for column in columns}
        if all(np.isfinite(v).all() for v in values.values()):
            years.append(year)
            starts.append(start)
            for column in columns:
                parts[column].append(values[column])
    if not years:
        return [], [], {}
    return years, starts, {column: np.array(parts[column]) for column in columns}


def window_means(values, length, axis):
    """Means over every run of length consecutive entries along axis."""
    moved = np.moveaxis(values, axis, 0)
    total = np.concatenate([np.zeros((1, *moved.shape[1:])), np.cumsum(moved, axis=0)])
    return np.moveaxis((total[length:] - total[:-length]) / length, 0, axis)


def anomaly(column, forecast, climate):
    if column == 'precipitation_mm':
        return np.log((forecast + EPS) / (climate + EPS))
    return forecast - climate


def hindcast_cases(paths, projects, first, grid, slope, length):
    """Cases of one system's hindcast: first lead day, month of the middle and year of each window and
    catchment, and per column of SHIFTED its forecast and observed anomaly."""
    import pyarrow.parquet as pq
    position = {project: i for i, project in enumerate(projects)}
    cases = {key: [] for key in ('lead', 'month', 'year', *[f'{c}_{k}' for c in SHIFTED for k in ('fc', 'ob')])}
    count = next(iter(grid.values())).shape[1]
    for path in paths:
        table = pq.read_table(path, columns=['member', 'lead_day', 'valid_date', 'project_id', *SHIFTED])
        member = np.unique(table['member'].to_numpy(zero_copy_only=False).astype(str), return_inverse=True)[1]
        lead = table['lead_day'].to_numpy(zero_copy_only=False).astype(int)
        valid = table['valid_date'].to_numpy(zero_copy_only=False).astype('datetime64[D]')
        project = np.array([position.get(p, -1) for p in table['project_id'].to_numpy(zero_copy_only=False)])
        ok = project >= 0
        leads = np.arange(lead.min(), lead.max() + 1)
        if len(leads) < length:
            continue
        days = np.full(len(leads), np.datetime64('NaT'), 'datetime64[D]')
        days[lead - leads[0]] = valid
        if np.isnat(days).any():
            continue
        # Lead day 1 is the start's own day; the start comes from the valid dates, as reforecasts carry two dates.
        start = (days[0] - (leads[0] - 1)).astype(object)
        offsets = (days - np.datetime64(start)).astype(int)
        index = (np.datetime64(start) - first).astype(int) + offsets
        if index.min() < 0 or index.max() >= count:
            continue
        years, _, trace = traces(first, grid, start, offsets, SHIFTED, exclude=start.year)
        if len(years) < 2:
            continue
        trace['tmean_degC'] = trace['tmean_degC'] + (slope * (start.year - np.array(years))[:, None])[:, None, :]
        windows = len(leads) - length + 1
        middle = days[(length - 1) // 2:][:windows].astype('datetime64[M]').astype(int) % 12 + 1
        for column in SHIFTED:
            forecast = np.full((member.max() + 1, len(leads), len(projects)), np.nan)
            forecast[member[ok], lead[ok] - leads[0], project[ok]] = \
                table[column].to_numpy(zero_copy_only=False).astype(float)[ok]
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', RuntimeWarning)
                mean = np.nanmean(window_means(forecast, length, 1), axis=0)
            climate = window_means(trace[column], length, 1).mean(axis=0)
            observed = window_means(grid[column][:, index].T, length, 0)
            cases[f'{column}_fc'].append(anomaly(column, mean, climate).ravel())
            cases[f'{column}_ob'].append(anomaly(column, observed, climate).ravel())
        cases['lead'].append(np.repeat(leads[:windows], len(projects)))
        cases['month'].append(np.repeat(middle, len(projects)))
        cases['year'].append(np.full(windows * len(projects), start.year))
    return {key: np.concatenate(value) if value else np.array([]) for key, value in cases.items()}


def regress(forecast, observed, years):
    """(beta, correlation, skill out of sample) of observed on forecast through the origin, beta in [0, 1]."""
    aa, ao = (forecast * forecast).sum(), (forecast * observed).sum()
    beta = float(np.clip(ao / aa, 0, 1)) if aa > 0 else 0.
    codes, inverse = np.unique(years, return_inverse=True)
    skill = np.nan
    plain = (observed * observed).mean()
    if len(codes) > 1 and plain > 0:
        rest_aa = aa - np.bincount(inverse, forecast * forecast)
        rest_ao = ao - np.bincount(inverse, forecast * observed)
        loyo = np.clip(np.divide(rest_ao, rest_aa, out=np.zeros(len(codes)), where=rest_aa > 0), 0, 1)
        skill = 1 - ((observed - loyo[inverse] * forecast) ** 2).mean() / plain
    correlation = np.nan
    if len(forecast) > 2 and forecast.std() > 0 and observed.std() > 0:
        correlation = float(np.corrcoef(forecast, observed)[0, 1])
    return beta, correlation, float(skill)


def estimate(system, cases):
    """The rows of FIT for one system's cases."""
    rows = []
    for column in SHIFTED:
        fc, ob = cases[f'{column}_fc'], cases[f'{column}_ob']
        ok = np.isfinite(fc) & np.isfinite(ob)
        lead, month, year, fc, ob = (array[ok] for array in (cases['lead'], cases['month'], cases['year'], fc, ob))
        order = np.argsort(lead, kind='stable')
        lead, month, year, fc, ob = (array[order] for array in (lead, month, year, fc, ob))
        firsts, bounds = np.unique(lead, return_index=True)
        bounds = np.r_[bounds, len(lead)]
        for i, first_lead in enumerate(firsts):
            part = slice(bounds[i], bounds[i + 1])
            for m in range(1, 13):
                near = np.isin((month[part] - m) % 12, (0, 1, 11))
                every = len(np.unique(year[part][near])) < MIN_YEARS
                use = np.ones(near.shape, bool) if every else near
                beta, correlation, skill = regress(fc[part][use], ob[part][use], year[part][use])
                rows.append([system, column, int(first_lead), m, round(beta, 4), int(use.sum()),
                             len(np.unique(year[part][use])), int(every), round(correlation, 4), round(skill, 4)])
    return rows


def read_monthly(path, projects):
    """(version, start dates, {column: starts x months x projects}) of an SFS table, the means over its members."""
    import pyarrow.parquet as pq
    table = pq.read_table(path, columns=['version', 'init_time', 'member', 'lead_month', 'project_id', *SHIFTED])
    starts, start = np.unique(table['init_time'].to_numpy(zero_copy_only=False).astype('datetime64[D]'),
                              return_inverse=True)
    member = np.unique(table['member'].to_numpy(zero_copy_only=False).astype(str), return_inverse=True)[1]
    lead = table['lead_month'].to_numpy(zero_copy_only=False).astype(int)
    ids = table['project_id'].to_numpy(zero_copy_only=False)
    missing = set(projects) - set(ids)
    if missing:
        raise ValueError(f'{path} has no {", ".join(sorted(missing))}')
    position = {project: i for i, project in enumerate(projects)}
    project = np.array([position.get(p, -1) for p in ids])
    ok = project >= 0
    means = {}
    for column in SHIFTED:
        values = np.full((len(starts), member.max() + 1, lead.max() + 1, len(projects)), np.nan)
        values[start[ok], member[ok], lead[ok], project[ok]] = \
            table[column].to_numpy(zero_copy_only=False).astype(float)[ok]
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', RuntimeWarning)
            means[column] = np.nanmean(values, axis=1)
    return str(table['version'][0]), [day.astype(object) for day in starts], means


def climate(years, means, column, year, leave_out=None):
    """The model's climate (months x projects) from a reforecast's yearly means (years x months x projects): for
    temperature their linear trend over the years at year, as the history's years are moved; for precipitation
    their mean. leave_out drops one year."""
    keep = np.asarray(years) != leave_out
    x, y = np.asarray(years, float)[keep], means[keep]
    if column != 'tmean_degC':
        return y.mean(axis=0)
    dx = x - x.mean()
    slope = np.tensordot(dx, y - y.mean(axis=0), axes=(0, 0)) / (dx * dx).sum()
    return y.mean(axis=0) + slope * (year - x.mean())


class Monthly:
    """A run of the monthly system seen from the day of issue: per month from its start, the mean over its members
    and the model's climate (months x projects per column), and its rows in the fit (key, start month)."""

    def __init__(self, key, start, forecast, climate_, day):
        months = min(min(v.shape[0] for v in forecast.values()), min(v.shape[0] for v in climate_.values()))
        self.key, self.start = key, start
        self.forecast = {column: values[:months] for column, values in forecast.items()}
        self.climate = {column: values[:months] for column, values in climate_.items()}
        self.offset = (day - start).days
        self.reach = (add_months(start, months) - day).days

    def lead(self, number):
        """The run's lead day (its 1st day is 1) of day number of the issue (the day itself is 1)."""
        return self.offset + number

    def means(self, column, day, numbers):
        """(forecast, climate) means per project over the days numbers from day, each day taking its month."""
        month = ((np.datetime64(day) + numbers - 1).astype('datetime64[M]') - np.datetime64(self.start, 'M'))
        index = month.astype(int)
        return self.forecast[column][index].mean(axis=0), self.climate[column][index].mean(axis=0)


def sfs_run(folder, day, projects):
    """The Monthly of the SFS run used on day: that of run_month, or of the month before when it or its
    reforecast is not in folder; None without either."""
    for start in (run_month(day), previous(run_month(day))):
        path = folder / 'forecast' / f'{start:%Y%m}.parquet'
        if not path.exists():
            continue
        version, _, means = read_monthly(path, projects)
        reference = folder / 'reforecast' / f'{version}_{start:%m}.parquet'
        if not reference.exists():
            print(f'{SFS}: no {reference.name} for the run of {start:%Y-%m}', flush=True)
            continue
        _, starts, past = read_monthly(reference, projects)
        years = [s.year for s in starts]
        return Monthly(f'{SFS}-{version}', start, {column: means[column][0] for column in SHIFTED},
                       {column: climate(years, past[column], column, start.year) for column in SHIFTED}, day)
    print(f'{SFS}: no run in {folder} for {day}', flush=True)
    return None


def sfs_cases(path, projects, first, grid, slope):
    """(key, start month, cases) of an SFS reforecast table: for each of its years inside the history, every
    window of MONTH days from the run's lead days 1 on to SFS_HORIZON and every catchment, the forecast anomaly
    against the model's climate of the other years, each day taking its month, and the observed one against the
    other years of the history moved to that year."""
    version, starts, means = read_monthly(path, projects)
    years = [start.year for start in starts]
    count = next(iter(grid.values())).shape[1]
    months = means['tmean_degC'].shape[1]
    cases = {key: [] for key in ('lead', 'month', 'year', *[f'{c}_{k}' for c in SHIFTED for k in ('fc', 'ob')])}
    for i, start in enumerate(starts):
        length = min(SFS_HORIZON, (add_months(start, months) - start).days)
        offsets = np.arange(length)
        index = (np.datetime64(start) - first).astype(int) + offsets
        if length < MONTH or index.min() < 0 or index.max() >= count:
            continue
        others, _, trace = traces(first, grid, start, offsets, SHIFTED, exclude=start.year)
        if len(others) < 2:
            continue
        trace['tmean_degC'] = trace['tmean_degC'] + (slope * (start.year - np.array(others))[:, None])[:, None, :]
        month = ((np.datetime64(start) + offsets).astype('datetime64[M]') - np.datetime64(start, 'M')).astype(int)
        windows = length - MONTH + 1
        for column in SHIFTED:
            model = climate(years, means[column], column, start.year, leave_out=start.year)
            forecast = window_means(means[column][i][month], MONTH, 0)
            expected = window_means(model[month], MONTH, 0)
            history = window_means(trace[column], MONTH, 1).mean(axis=0)
            observed = window_means(grid[column][:, index].T, MONTH, 0)
            cases[f'{column}_fc'].append(anomaly(column, forecast, expected).ravel())
            cases[f'{column}_ob'].append(anomaly(column, observed, history).ravel())
        cases['lead'].append(np.repeat(np.arange(1, windows + 1), len(projects)))
        cases['month'].append(np.full(windows * len(projects), start.month))
        cases['year'].append(np.full(windows * len(projects), start.year))
    return (f'{SFS}-{version}', starts[0].month,
            {key: np.concatenate(value) if value else np.array([]) for key, value in cases.items()})


def estimate_monthly(key, month, cases):
    """The rows of FIT for one SFS reforecast: per column and first lead day of the run, month being its start
    month; beta is 0 where fewer than MIN_YEARS years are behind it."""
    rows = []
    for column in SHIFTED:
        fc, ob = cases[f'{column}_fc'], cases[f'{column}_ob']
        ok = np.isfinite(fc) & np.isfinite(ob)
        lead, year, fc, ob = (array[ok] for array in (cases['lead'], cases['year'], fc, ob))
        order = np.argsort(lead, kind='stable')
        lead, year, fc, ob = (array[order] for array in (lead, year, fc, ob))
        firsts, bounds = np.unique(lead, return_index=True)
        bounds = np.r_[bounds, len(lead)]
        for i, first_lead in enumerate(firsts):
            part = slice(bounds[i], bounds[i + 1])
            beta, correlation, skill = regress(fc[part], ob[part], year[part])
            count = len(np.unique(year[part]))
            rows.append([key, column, int(first_lead), month, round(beta if count >= MIN_YEARS else 0., 4),
                         bounds[i + 1] - bounds[i], count, 0, round(correlation, 4), round(skill, 4)])
    return rows


def fit(history_path, hindcast, output, systems=tuple(HINDCASTS), sfs=None):
    import pyarrow.parquet as pq
    projects = sorted(set(pq.read_table(history_path, columns=['project_id'])['project_id']
                          .to_numpy(zero_copy_only=False)))
    first, grid = read_history(history_path, projects)
    slope = trends(first, grid)
    rows = []
    if SFS in systems:
        paths = sorted((Path(sfs) / 'reforecast').glob('*.parquet')) if sfs else []
        if not paths:
            print(f'{SFS}: no reforecast in {sfs}', flush=True)
        for path in paths:
            try:
                key, month, cases = sfs_cases(path, projects, first, grid, slope)
            except Exception as error:
                print(f'{path.name}: not fitted ({error})', flush=True)
                continue
            if not len(cases['lead']):
                print(f'{path.name}: no year inside the history', flush=True)
                continue
            part = estimate_monthly(key, month, cases)
            rows += part
            print(f'{path.name}: {key}, start month {month}, {len(np.unique(cases["year"]))} years, windows of '
                  f'{MONTH} days from lead day 1 to {cases["lead"].max()}, beta '
                  f'{np.median([row[4] for row in part]):.2f} median', flush=True)
    for system in systems:
        if system == SFS:
            continue
        folder, length = HINDCASTS[system]
        paths = sorted((hindcast / f'{folder}_adjusted').glob(START))
        if not paths:
            print(f'{system}: no adjusted hindcast in {hindcast / f"{folder}_adjusted"}', flush=True)
            continue
        cases = hindcast_cases(paths, projects, first, grid, slope, length)
        if not len(cases['lead']):
            print(f'{system}: no hindcast start inside the history', flush=True)
            continue
        part = estimate(system, cases)
        rows += part
        beta = np.array([row[4] for row in part])
        print(f'{system}: {len(paths)} starts, {len(cases["lead"]):,} cases, windows of {length} days from lead '
              f'day {cases["lead"].min()} to {cases["lead"].max()}, beta {np.median(beta):.2f} median', flush=True)
    if not rows:
        raise ValueError(f'No hindcast in {hindcast or sfs}')
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_suffix('.part')
    with open(partial, 'w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(FIT)
        writer.writerows(rows)
    partial.replace(output)
    print(f'Wrote {output}', flush=True)


def load_fit(paths):
    """{(system, column): (first lead days, months x first lead days of beta, months that have rows)} of one fit
    or several."""
    rows = []
    for path in [paths] if isinstance(paths, (str, Path)) else paths:
        with open(path, newline='') as stream:
            rows += list(csv.DictReader(stream))
    out = {}
    for key in sorted({(row['system'], row['column']) for row in rows}):
        part = [row for row in rows if (row['system'], row['column']) == key]
        leads = np.array(sorted({int(row['first_lead_day']) for row in part}))
        beta = np.zeros((12, len(leads)))
        for row in part:
            beta[int(row['month']) - 1, np.searchsorted(leads, int(row['first_lead_day']))] = float(row['beta'])
        out[key] = leads, beta, {int(row['month']) for row in part}
    return out


def lookup(fitted, system, column, first_lead, month):
    """beta of a block whose run starts it at first_lead, in month (for sfs the run's start month); 0 for a
    system without a fit, 1 for every block when fitted is None (raw)."""
    if fitted is None:
        return 1.
    if (system, column) not in fitted:
        return 0.
    leads, beta, _ = fitted[system, column]
    return float(beta[month - 1, np.clip(np.searchsorted(leads, first_lead, side='right') - 1, 0, len(leads) - 1)])


def blocks_of(first, weekly_reach, last=LAST):
    """[(first day, last day, 'weekly' or 'seasonal')] from first to last."""
    blocks, day = [], first
    while day + WEEK - 1 <= weekly_reach:
        blocks.append((day, day + WEEK - 1, 'weekly'))
        day += WEEK
    if weekly_reach - day + 1 >= MIN_WEEK:
        blocks.append((day, weekly_reach, 'weekly'))
        day = weekly_reach + 1
    while day <= last:
        blocks.append((day, min(day + MONTH - 1, last), 'seasonal'))
        day += MONTH
    if len(blocks) > 1 and blocks[-2][2] == 'seasonal' and blocks[-1][1] - blocks[-1][0] + 1 < MIN_MONTH:
        blocks[-2:] = [(blocks[-2][0], blocks[-1][1], 'seasonal')]
    return blocks


def extended_systems(path, day, projects, columns=SHIFTED):
    """{system: (values {column: members x days x projects}, mean lead day of the runs per day, reach, member
    names)} of the extended table's columns, days counted from day as day 1; reach is the last day every member
    has."""
    import pyarrow.parquet as pq
    if path is None or not Path(path).exists():
        return {}
    table = pq.read_table(path, columns=['system', 'member', 'lead_day', 'valid_date', 'project_id',
                                         *dict.fromkeys([*SHIFTED, *columns])])
    system = table['system'].to_numpy(zero_copy_only=False).astype(str)
    member = table['member'].to_numpy(zero_copy_only=False).astype(str)
    lead = table['lead_day'].to_numpy(zero_copy_only=False).astype(float)
    number = (table['valid_date'].to_numpy(zero_copy_only=False).astype('datetime64[D]')
              - np.datetime64(day)).astype(int) + 1
    position = {project: i for i, project in enumerate(projects)}
    project = np.array([position.get(p, -1) for p in table['project_id'].to_numpy(zero_copy_only=False)])
    out = {}
    for name in np.unique(system):
        rows = np.flatnonzero((system == name) & (project >= 0) & (number >= 1))
        names, code = np.unique(member[rows], return_inverse=True)
        size = number[rows].max() + 1
        values = {}
        for column in dict.fromkeys([*SHIFTED, *columns]):
            values[column] = np.full((len(names), size, len(projects)), np.nan)
            values[column][code, number[rows], project[rows]] = \
                table[column].to_numpy(zero_copy_only=False).astype(float)[rows]
        leads = np.full((len(names), size), np.nan)
        leads[code, number[rows]] = lead[rows]
        have = np.isfinite(values['tmean_degC']).all(axis=2) & np.isfinite(values['precipitation_mm']).all(axis=2)
        reach = 0
        while reach + 1 < size and have[:, reach + 1].all():
            reach += 1
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', RuntimeWarning)
            out[str(name)] = values, np.nanmean(leads, axis=0), reach, [str(n) for n in names]
    return out


def shifts(name, blocks, systems, trace, day, start_day, projects, fitted, report):
    """Per day from start_day to LAST and catchment: the temperature shift and the log precipitation factor,
    and the system shifting each day (None where none does); report collects the BLOCKS rows."""
    centres, shift, factor, owner = [], [], [], np.full(LAST - start_day + 1, None, object)
    for first, last, system in blocks:
        days = np.arange(first, last + 1)
        entry = systems.get(system)
        monthly = isinstance(entry, Monthly)
        reach = 0 if entry is None else entry.reach if monthly else entry[2]
        covered = days[days <= reach]
        centres.append((first + last) / 2)
        if len(covered) < len(days) / 2:
            shift.append(np.zeros(len(projects)))
            factor.append(np.zeros(len(projects)))
            continue
        owner[first - start_day:last - start_day + 1] = system
        month = (np.datetime64(day) + int(round((first + last) / 2)) - 1).astype('datetime64[M]').astype(int) % 12 + 1
        if monthly:
            key, first_lead, fit_month = entry.key, entry.lead(int(covered[0])), entry.start.month
        else:
            values, leads = entry[:2]
            key, first_lead, fit_month = system, int(round(leads[covered[0]])), month
        moved = {}
        for column, out in (('tmean_degC', shift), ('precipitation_mm', factor)):
            if monthly:
                forecast, expected = entry.means(column, day, covered)
            else:
                forecast = values[column][:, covered].mean(axis=1).mean(axis=0)
                expected = trace[column][:, covered - start_day].mean(axis=1).mean(axis=0)
            beta = lookup(fitted, key, column, first_lead, fit_month)
            moved[column] = beta * anomaly(column, forecast, expected)
            out.append(moved[column])
            for p, project in enumerate(projects):
                report.append([name, key, first, last, first_lead, month, project, column,
                               round(float(forecast[p]), 4), round(float(expected[p]), 4),
                               round(float(anomaly(column, forecast[p], expected[p])), 4), beta,
                               round(float(moved[column][p] if column == 'tmean_degC'
                                           else np.exp(moved[column][p])), 4)])
    every = np.arange(start_day, LAST + 1)
    shift, factor = np.array(shift), np.array(factor)
    interpolate = lambda values: np.stack([np.interp(every, centres, values[:, p]) for p in range(len(projects))],
                                          axis=1)
    return interpolate(shift), interpolate(factor), owner


def make(day, product_path, extended_path, history_path, fit_path, output, sfs=None, raw=False):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from catchment_history.debias import snow_fraction
    from catchment_history.meteorology import saturation_vapor_pressure_kpa as saturation
    keys = ['init_time', 'system', 'member', 'lead_day', 'valid_date', 'project_id']
    product = pq.read_table(product_path, columns=[*keys, *COLUMNS])
    system = product['system'].to_numpy(zero_copy_only=False).astype(str)
    lead = product['lead_day'].to_numpy(zero_copy_only=False).astype(int)
    projects = sorted(set(product['project_id'].to_numpy(zero_copy_only=False)))
    first, grid = read_history(history_path, projects, day - timedelta(days=ANCHOR))
    slope = trends(first, grid)
    curves = phase_curves(history_path)
    centre, width = np.array([curves[project] for project in projects]).T
    systems = extended_systems(extended_path, day, projects)
    if sfs is not None:
        try:
            run = sfs_run(Path(sfs), day, projects)
        except Exception as error:   # SFS must not stop F1 to F5
            print(f'{SFS}: not used ({error})', flush=True)
            run = None
        if run is not None:
            systems[SFS] = run
            print(f'{SFS}: the run of {run.start:%Y-%m} ({run.key}), to day {run.reach}', flush=True)
    fitted = None if raw else load_fit(fit_path)
    for name in [] if raw else sorted({s for _, weekly, seasonal in FORECASTS.values() for s in (weekly, seasonal)}):
        entry = systems.get(name)
        if isinstance(entry, Monthly):
            if entry.start.month not in fitted.get((entry.key, 'tmean_degC'), (0, 0, set()))[2]:
                print(f'{entry.key}: no fit for start month {entry.start.month}, so its blocks shift nothing',
                      flush=True)
        elif entry is not None and (name, 'tmean_degC') not in fitted:
            print(f'{name}: not in the fit, so its blocks shift nothing', flush=True)
    issued = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    schema = pa.schema([('forecast', pa.string()), ('part', pa.string()), ('system', pa.string()),
                        ('init_time', pa.timestamp('s', tz='UTC')), ('member', pa.string()),
                        ('lead_day', pa.int16()), ('valid_date', pa.date32()), ('project_id', pa.string()),
                        ('source_date', pa.date32()), *[(column, pa.float64()) for column in COLUMNS]])
    tables, report = [], []
    for name, (daily, weekly, seasonal) in FORECASTS.items():
        rows = system == daily
        if not rows.any():
            print(f'{name}: no {daily} in the product', flush=True)
            continue
        last_member = min(MEMBER_DAYS, int(lead[rows].max()))
        take = np.flatnonzero(rows & (lead <= last_member))
        members = product.take(take)
        columns = {'forecast': pa.array([name] * len(take)), 'part': pa.array(['member'] * len(take)),
                   'system': members['system'], 'init_time': members['init_time'].cast(pa.timestamp('s', tz='UTC')),
                   'member': members['member'].cast(pa.string()), 'lead_day': members['lead_day'].cast(pa.int16()),
                   'valid_date': members['valid_date'], 'project_id': members['project_id'],
                   'source_date': pa.nulls(len(take), pa.date32()),
                   **{column: members[column].cast(pa.float64()) for column in COLUMNS}}
        tables.append(pa.table(columns, schema=schema))
        start_day = last_member + 1
        offsets = np.arange(start_day - 1, LAST)
        years, starts, trace = traces(first, grid, day, offsets, COLUMNS)
        if not years:
            print(f'{name}: no year of the history reaches day {LAST}', flush=True)
            continue
        trend = (slope * (day.year - np.array(years))[:, None])[:, None, :]
        moved = dict(trace)
        for column in TEMPERATURES:
            moved[column] = trace[column] + trend
        here = {key: systems[key] for key in (weekly, seasonal) if key in systems}
        blocks = [(a, b, weekly if kind == 'weekly' else seasonal)
                  for a, b, kind in blocks_of(start_day, here[weekly][2] if weekly in here else 0)]
        shift, factor, owner = shifts(name, blocks, here, moved, day, start_day, projects, fitted, report)
        old = trace['tmean_degC']
        for column in TEMPERATURES:
            moved[column] = moved[column] + shift
        new = moved['tmean_degC']
        precipitation = trace['precipitation_mm'] * np.exp(factor)
        with np.errstate(invalid='ignore', divide='ignore'):
            fraction = np.where(trace['precipitation_mm'] > 0,
                                np.clip(trace['snowfall_mm'] / trace['precipitation_mm'], 0, 1), 0.)
        fraction = np.clip(fraction + snow_fraction(new, centre, width) - snow_fraction(old, centre, width), 0, 1)
        moved['precipitation_mm'] = precipitation
        moved['snowfall_mm'] = precipitation * fraction
        moved['rainfall_mm'] = precipitation - moved['snowfall_mm']
        moved['vapor_pressure_deficit_kPa'] = trace['vapor_pressure_deficit_kPa'] * saturation(new) / saturation(old)
        count = len(years) * len(offsets) * len(projects)
        source = (np.array(starts, 'datetime64[D]')[:, None] + offsets[None, :]).astype('datetime64[D]')
        columns = {'forecast': pa.array([name] * count), 'part': pa.array(['analog'] * count),
                   'system': pa.array(np.tile(np.repeat(owner, len(projects)), len(years)), pa.string()),
                   'init_time': pa.array([issued] * count, pa.timestamp('s', tz='UTC')),
                   'member': pa.array(np.repeat(np.array(years).astype(str), len(offsets) * len(projects))),
                   'lead_day': pa.array(np.tile(np.repeat(offsets + 1, len(projects)), len(years)), pa.int16()),
                   'valid_date': pa.array(np.tile(np.repeat(np.datetime64(day) + offsets, len(projects)), len(years)),
                                          pa.date32()),
                   'project_id': pa.array(np.tile(np.array(projects, object), len(years) * len(offsets))),
                   'source_date': pa.array(np.repeat(source.ravel(), len(projects)), pa.date32()),
                   **{column: pa.array(moved[column].ravel()) for column in COLUMNS}}
        tables.append(pa.table(columns, schema=schema))
        used = [(a, b, s) for a, b, s in blocks if owner[a - start_day] == s]
        print(f'{name}: {daily} {len(set(members["member"].to_pylist()))} members to day {last_member}, then '
              f'{len(years)} years ({years[0]}-{years[-1]}) to day {LAST}; blocks '
              + ', '.join(f'{a}-{b} {s}' for a, b, s in used), flush=True)
    if not tables:
        raise ValueError(f'No forecast for {day}')
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_suffix('.part')
    pq.write_table(pa.concat_tables(tables), partial, compression='zstd')
    partial.replace(output)
    blocks_path = output.with_name(output.stem + '_blocks.csv')
    with open(blocks_path.with_suffix('.part'), 'w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(BLOCKS)
        writer.writerows(report)
    blocks_path.with_suffix('.part').replace(blocks_path)
    print(f'Wrote {output} and {blocks_path.name}', flush=True)


def ordered(names):
    """names in natural order (2 before 10), so the control and the first members come first."""
    return sorted(names, key=lambda name: [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', name)])


def members(day, product_path, extended_path, output):
    """F1 to F5 of day from the systems' own members, joined member by member (see the module's docstring),
    written to output."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    keys = ['init_time', 'system', 'member', 'lead_day', 'valid_date', 'project_id']
    product = pq.read_table(product_path, columns=[*keys, *COLUMNS])
    system = product['system'].to_numpy(zero_copy_only=False).astype(str)
    member = product['member'].to_numpy(zero_copy_only=False).astype(str)
    lead = product['lead_day'].to_numpy(zero_copy_only=False).astype(int)
    projects = sorted(set(product['project_id'].to_numpy(zero_copy_only=False)))
    systems = extended_systems(extended_path, day, projects, COLUMNS)
    issued = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    schema = pa.schema([('forecast', pa.string()), ('system', pa.string()), ('init_time', pa.timestamp('s', tz='UTC')),
                        ('member', pa.string()), ('source_member', pa.string()), ('lead_day', pa.int16()),
                        ('valid_date', pa.date32()), ('project_id', pa.string()),
                        *[(column, pa.float64()) for column in COLUMNS]])
    tables = []
    for name, (daily, weekly, seasonal) in FORECASTS.items():
        if seasonal == SFS:
            continue
        rows = system == daily
        if not rows.any():
            print(f'{name}: no {daily} in the product', flush=True)
            continue
        last_member = min(MEMBER_DAYS, int(lead[rows].max()))
        numbers = np.arange(last_member + 1, LAST + 1)
        source = np.full(len(numbers), None, object)
        for key in (seasonal, weekly):   # the weekly system before the seasonal one where both reach
            if key in systems:
                source[numbers <= systems[key][2]] = key
        used = [key for key in (weekly, seasonal) if (source == key).any()]
        names = ordered(set(member[rows]))
        count = len(systems[used[-1]][3]) if used else len(names)
        traces_ = [f'{k + 1:02d}' for k in range(count)]
        parts = []
        for k, trace in enumerate(traces_):
            take = product.take(np.flatnonzero(rows & (lead <= last_member) & (member == names[k % len(names)])))
            parts.append(pa.table({
                'forecast': pa.array([name] * len(take)), 'system': take['system'],
                'init_time': take['init_time'].cast(pa.timestamp('s', tz='UTC')),
                'member': pa.array([trace] * len(take)), 'source_member': take['member'].cast(pa.string()),
                'lead_day': take['lead_day'].cast(pa.int16()), 'valid_date': take['valid_date'],
                'project_id': take['project_id'], **{column: take[column].cast(pa.float64()) for column in COLUMNS}},
                schema=schema))
        for key in used:
            values, _, _, own = systems[key]
            order = ordered(own)
            chosen = [order[k % len(order)] for k in range(count)]
            index = [own.index(n) for n in chosen]
            days = numbers[source == key]
            size = len(days) * len(projects)
            parts.append(pa.table({
                'forecast': pa.array([name] * count * size), 'system': pa.array([key] * count * size),
                'init_time': pa.array([issued] * count * size, pa.timestamp('s', tz='UTC')),
                'member': pa.array(np.repeat(traces_, size)), 'source_member': pa.array(np.repeat(chosen, size)),
                'lead_day': pa.array(np.tile(np.repeat(days, len(projects)), count), pa.int16()),
                'valid_date': pa.array(np.tile(np.repeat(np.datetime64(day) + days - 1, len(projects)), count),
                                       pa.date32()),
                'project_id': pa.array(np.tile(np.array(projects, object), count * len(days))),
                **{column: pa.array(values[column][index][:, days].ravel()) for column in COLUMNS}}, schema=schema))
        tables.append(pa.concat_tables(parts).sort_by([('member', 'ascending'), ('lead_day', 'ascending'),
                                                       ('project_id', 'ascending')]))
        reach = last_member + sum(key is not None for key in source)
        print(f'{name}: {count} members: {daily} ({len(names)}) to day {last_member}'
              + ''.join(f', {key} ({len(systems[key][3])}) to day {int(numbers[source == key].max())}' for key in used)
              + ('' if reach == LAST else f'; nothing after day {reach}'), flush=True)
    if not tables:
        raise ValueError(f'No forecast for {day}')
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_suffix('.part')
    pq.write_table(pa.concat_tables(tables), partial, compression='zstd')
    partial.replace(output)
    print(f'Wrote {output}', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    fit_parser = commands.add_parser('fit', help='Fit beta on the extended-range and seasonal hindcasts')
    fit_parser.add_argument('--history', required=True, type=Path, help='Delivered history table (Parquet)')
    fit_parser.add_argument('--hindcast', type=Path, help='Folder with the SYSTEM_adjusted folders of ' + ', '.join(
                                folder for folder, _ in HINDCASTS.values()) + ' (not needed for sfs alone)')
    fit_parser.add_argument('--sfs', type=Path, help='Folder of the SFS tables (catchment_forecast.sfs), for sfs')
    fit_parser.add_argument('--output', required=True, type=Path, help='The fit to write (CSV)')
    fit_parser.add_argument('--systems', nargs='+', choices=[*HINDCASTS, SFS], default=list(HINDCASTS),
                            help=f'Default: {" ".join(HINDCASTS)}')
    make_parser = commands.add_parser('make', help='The forecasts of one day')
    make_parser.add_argument('--date', required=True, type=date.fromisoformat, help='The day of issue')
    make_parser.add_argument('--product', required=True, type=Path, help='The product of the day (Parquet)')
    make_parser.add_argument('--extended', type=Path, help='The extended-range table of the day; without it '
                                                           'the years are not shifted')
    make_parser.add_argument('--history', required=True, type=Path, help='Delivered history table (Parquet)')
    make_parser.add_argument('--fit', type=Path, nargs='+', help='The fit (CSV), or several; not read with --raw')
    make_parser.add_argument('--raw', action='store_true', help='Shift by the whole anomaly of each block (beta '
                                                                '1) instead of the fitted beta')
    make_parser.add_argument('--sfs', type=Path, help='Folder of the SFS tables; without it F6 and F7 are not '
                                                      'shifted after the weekly part')
    make_parser.add_argument('--output', required=True, type=Path, help='The table to write (Parquet)')
    members_parser = commands.add_parser('members', help="F1 to F5 of one day from the systems' own members")
    members_parser.add_argument('--date', required=True, type=date.fromisoformat, help='The day of issue')
    members_parser.add_argument('--product', required=True, type=Path, help='The product of the day (Parquet)')
    members_parser.add_argument('--extended', required=True, type=Path, help='The extended-range table of the day')
    members_parser.add_argument('--output', required=True, type=Path, help='The table to write (Parquet)')
    args = parser.parse_args(argv)
    if args.command == 'members':
        members(args.date, args.product, args.extended, args.output)
    elif args.command == 'fit':
        if any(system != SFS for system in args.systems) and args.hindcast is None:
            parser.error('--hindcast is needed for ' + ' '.join(s for s in args.systems if s != SFS))
        if SFS in args.systems and args.sfs is None:
            parser.error('--sfs is needed for sfs')
        fit(args.history, args.hindcast, args.output, tuple(args.systems), args.sfs)
    else:
        if not args.raw and not args.fit:
            parser.error('--fit is needed without --raw')
        make(args.date, args.product, args.extended, args.history, args.fit, args.output, args.sfs, args.raw)
    return 0


if __name__ == '__main__':
    sys.exit(main())
