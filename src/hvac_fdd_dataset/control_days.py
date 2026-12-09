"""
Flags each day of an AHU's data as holding a known fault experiment, as a control day with no known injected fault, or as neither.
A control day is not confirmed fault-free: faults set by hand in the BMS, or real equipment faults, would not be recorded.
"""

from typing import Iterable, Optional, Tuple

import pandas as pd

#: The AHU data covers 9am to 5pm only.
DAY_HOURS = 8

#: A complete day holds at least this share of its expected samples.
MIN_COMPLETE_SHARE = 0.8

#: An operating day has the supply fan running for at least this share of its samples.
MIN_RUNNING_SHARE = 0.5

#: A shift this large (degrees C) between the BMS average zone temperature and the mean of the zone sensors marks a zone fault.
ZONE_ANOMALY_C = 1.0

#: Averaging window for zone temperature shifts and proxy deviations, long enough to ignore single-sample noise and fan ramps.
SUSTAINED_WINDOW = "10min"

#: Largest sustained difference between a proxy point and its unfaulted value that still counts as no fault.
PROXY_TOLERANCE = 2.0


def flag_days(
    data: pd.DataFrame,
    ahu: int,
    experiments: pd.DataFrame,
    events: pd.DataFrame,
    log_spans: Iterable[Tuple[pd.Timestamp, pd.Timestamp]],
    listed_fault_days: Iterable[pd.Timestamp] = (),
    proxy_deviation: Optional[pd.Series] = None,
) -> pd.DataFrame:
    """
    Flags each day of one AHU's data.

    :param data: the AHU's time series, as in ``data/AHU9.parquet``.
    :param ahu: the AHU number.
    :param experiments: ground truth, as in ``data/fault-experiments.parquet``.
    :param events: fault generator set and reset events, as from :func:`fault_generator.read_log_events`.
    :param log_spans: (first, last) days covered by the fault generator logs.
    :param listed_fault_days: other days recorded as having faults, without details.
    :param proxy_deviation: largest daily difference between a proxy point and its unfaulted value, indexed by day.
    :return: one row per day with the checks applied and a ``control`` flag.
    """
    zones = data.filter(regex=rf"^AHU{ahu}ahuZoneTemp").mean(axis=1)
    gap = data[f"AHU{ahu}ahuAvgZoneTemp"] - zones
    running = data[f"AHU{ahu}ahuSaFanSpeed"] > 0
    days = pd.DataFrame({"gap": gap, "running": running}).groupby(data.index.normalize())
    flags = pd.DataFrame({
        "samples": days.size(),
        "expected_samples": days.apply(lambda d: DAY_HOURS * 3600 / d.index.to_series().diff().median().total_seconds() + 1),
        "running_share": days.running.mean(),
        "zone_step": days.gap.apply(lambda g: (g.rolling(SUSTAINED_WINDOW).mean() - g.median()).abs().max()),
        "zone_level": days.gap.median(),
    })
    flags.index.name = "date"
    flags["zone_level_shift"] = (flags.zone_level - flags.zone_level.median()).abs()
    flags["complete"] = flags.samples >= MIN_COMPLETE_SHARE * flags.expected_samples
    flags["operating"] = flags.running_share >= MIN_RUNNING_SHARE
    flags["labelled_fault"] = flags.index.isin(_fault_days(experiments[experiments.AHU == ahu]))
    flags["listed_fault_day"] = flags.index.isin(pd.DatetimeIndex(list(listed_fault_days)))
    flags["generator_write"] = flags.index.isin(events[events.AHU == ahu].Datetime.dt.normalize())
    flags["in_generator_log"] = pd.Series(False, index=flags.index)
    for first, last in log_spans:
        flags.loc[first:last, "in_generator_log"] = True
    flags["zone_anomaly"] = (flags.zone_step >= ZONE_ANOMALY_C) | (flags.zone_level_shift >= ZONE_ANOMALY_C)
    flags["proxy_max_deviation"] = proxy_deviation.reindex(flags.index) if proxy_deviation is not None else float("nan")
    known_fault = flags.labelled_fault | flags.listed_fault_day | flags.generator_write | (flags.proxy_max_deviation > PROXY_TOLERANCE)
    flags["control"] = flags.complete & flags.operating & ~known_fault & ~flags.zone_anomaly
    flags = flags.drop(columns="zone_level").reset_index()
    flags.insert(0, "ahu", ahu)
    return flags


def _fault_days(experiments: pd.DataFrame) -> pd.DatetimeIndex:
    """Returns every day touched by any of the given fault experiments."""
    spans = [pd.date_range(s.normalize(), e.normalize()) for s, e in zip(experiments["Start Datetime"], experiments["End Datetime"])]
    return pd.DatetimeIndex([d for span in spans for d in span])
