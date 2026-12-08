"""Tests for flagging fault experiment and control days."""

import pandas as pd

from hvac_fdd_dataset.control_days import flag_days


def _day(date: str, fan: float = 30.0, zone_offset: float = 0.0) -> pd.DataFrame:
    """Builds one day of 30-second AHU 9 data, with an optional zone offset added to the BMS average from 11am to noon."""
    index = pd.date_range(f"{date} 09:00", f"{date} 17:00", freq="30s")
    avg = pd.Series(22.0, index=index)
    avg[f"{date} 11:00":f"{date} 12:00"] += zone_offset
    return pd.DataFrame({"AHU9ahuZoneTemp": 22.0, "AHU9ahuZoneTemp.1": 22.0, "AHU9ahuZoneTemp.2": 22.0,
                         "AHU9ahuAvgZoneTemp": avg, "AHU9ahuSaFanSpeed": fan}, index=index)


def test_flag_days_marks_only_unremarkable_operating_days_as_controls():
    """Days with labelled faults, generator writes, zone anomalies, proxy deviations or the fan off are not controls."""
    dates = ["2014-02-03", "2014-02-04", "2014-02-05", "2014-02-06", "2014-02-07", "2014-02-10"]
    data = pd.concat([_day(dates[0]), _day(dates[1]), _day(dates[2]), _day(dates[3], zone_offset=2.0), _day(dates[4], fan=0.0),
                      _day(dates[5])])
    experiments = pd.DataFrame({"AHU": [9, 10], "Start Datetime": pd.to_datetime([f"{dates[1]} 10:00", f"{dates[0]} 10:00"]),
                                "End Datetime": pd.to_datetime([f"{dates[1]} 11:00", f"{dates[0]} 11:00"])})
    events = pd.DataFrame({"AHU": [9], "Datetime": pd.to_datetime([f"{dates[2]} 10:00"])})
    proxy_deviation = pd.Series([0.0, 5.0], index=pd.to_datetime([dates[0], dates[5]]))

    flags = flag_days(data, 9, experiments, events, [(pd.Timestamp(dates[0]), pd.Timestamp(dates[5]))], proxy_deviation=proxy_deviation)

    assert flags.control.tolist() == [True, False, False, False, False, False]
    assert flags.zone_anomaly.tolist() == [False, False, False, True, False, False]
    assert flags.in_generator_log.all()
