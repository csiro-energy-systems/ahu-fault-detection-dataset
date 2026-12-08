import os
import re
from pathlib import Path
from typing import List, Optional

import pandas as pd
from loguru import logger
from scipy.io import loadmat
from tqdm import tqdm

from config import config
from hvac_fdd_dataset.control_days import SUSTAINED_WINDOW, flag_days
from hvac_fdd_dataset.fault_generator import (LOCAL_TZ,
                                              experiments_missing_from,
                                              read_fault_log, read_log_events,
                                              read_proxy_runs)

logger.configure(**config.logging)
while len(list(Path(".").glob("pyproject.toml"))) == 0:
    os.chdir("..")
print(f"Changed working dir to {os.getcwd()}")


def wrangle_data():
    """
    Reads in original Matlab .mat files and converts to Pandas DataFrames and saves to parquet files.
    For internal CSIRO use only.
    """

    data_dir = Path("//fs1-cbr.nexus.csiro.au/{en-energy-sys}/source/OD-202088 HVAC FDD Trials/Newcastle_HVAC_Fault_Generation/NewcastleSiteDatasets/")

    # Read Ground-Truth Data
    gt: pd.DataFrame = pd.read_excel(f"{data_dir}/ground truth files/Fault Experiments 2013 2014.xlsx").iloc[:, 0:10]

    # Add Date and time columns together
    gt = gt.dropna(subset=['Start Date', 'Start Time', 'End Date', 'End Time'])
    gt['Start Datetime'] = pd.to_datetime(gt['Start Date'].astype(str) + ' ' + gt['Start Time'].astype(str), format='%Y-%m-%d %H:%M:%S')
    gt['End Datetime'] = pd.to_datetime(gt['End Date'].astype(str) + ' ' + gt['End Time'].astype(str), format='%Y-%m-%d %H:%M:%S')
    gt = gt.drop(columns=['Start Date', 'Start Time', 'End Date', 'End Time'])
    gt.to_parquet("data/fault-experiments.parquet")

    # Read AHU time-series data
    ahus = list(data_dir.glob("2013_2015_AHU/AHU*/Daily"))
    for ahu_dir in ahus:
        name = ahu_dir.parent.name
        mat_files = list(ahu_dir.glob("*.mat"))
        ahu_dfs = []

        for mat_file in tqdm(mat_files, f"Reading {name} .mat files."):
            m = loadmat(mat_file)
            if 'sensorName' in m and 'sensorData' in m:
                df = pd.DataFrame(data=m['sensorData'].T,
                                  columns=[c[0] for c in m['sensorName'][0]],
                                  index=pd.to_datetime(m['Time'].ravel() - 719529, unit='D'))  # 719529 is the datenum value of the Unix epoch start (1970-01-01)
                ahu_dfs.append(df)

        df = pd.concat(ahu_dfs, axis='rows').sort_index()
        df.index = df.index.round('1s')
        df.columns = pd.io.parsers.base_parser.ParserBase({'names': df.columns, 'usecols': None})._maybe_dedup_names(df.columns)
        df.to_parquet(f"data/{name}.parquet")


def wrangle_proxy_points(xyc_dir: Path):
    """
    Saves the proxy-point values recorded in the fault generator's chart files to ``data/proxy_points.parquet``.
    For internal CSIRO use only.

    :param xyc_dir: folder of the fault generator's ``FaultGen *.xyc`` chart files.
    """
    read_proxy_runs(xyc_dir).to_parquet("data/proxy_points.parquet", index=False)


def add_logged_experiments(log_files: List[Path], start_year: int):
    """
    Appends fault experiments recorded in fault-generator logs but missing from ``data/fault-experiments.parquet``.
    Run after ``wrangle_data()``, which rewrites that file from the spreadsheet. For internal CSIRO use only.

    :param log_files: the fault generator's ``log4jOutput.txt`` files.
    :param start_year: year in which the logs start, for events logged before their first full date.
    """
    gt = pd.read_parquet("data/fault-experiments.parquet")
    logged = pd.concat([read_fault_log(f, start_year) for f in log_files], ignore_index=True)
    missing = experiments_missing_from(gt, logged.drop_duplicates(["AHU", "Fault Type", "Start Datetime"]))
    missing.index = range(gt.index.max() + 1, gt.index.max() + 1 + len(missing))
    logger.info(f"Appending {len(missing)} logged experiments missing from the ground truth")
    pd.concat([gt, missing]).to_parquet("data/fault-experiments.parquet", coerce_timestamps="us", allow_truncated_timestamps=True)


#: Hand-entered fan belt slip experiments dated 17 Sep 2013 ran on 16 Sep 2013, according to the fault generator's log.
MISDATED_FAN_SLIP = (pd.Timestamp("2013-09-17"), pd.Timestamp("2013-09-16"))

#: The fault generator set AHU 9's RA damper proxy to 100% at this time, then a hand-entered override of the same proxy replaced it.
AHU9_RA_DAMPER_SET = pd.Timestamp("2013-09-18 09:04:35")


def correct_hand_entered_experiments():
    """
    Corrects hand-entered rows of ``data/fault-experiments.parquet`` that the fault generator's log contradicts or leaves incomplete.
    Run after ``add_logged_experiments()``. For internal CSIRO use only.
    """
    gt = pd.read_parquet("data/fault-experiments.parquet")
    recovered = "(recovered from fault-generator log)"
    slip = gt[gt["Fault Type"] == "SA Fan Belt Slip"]
    is_logged = slip["Fault Description"].str.endswith(recovered, na=False)
    hand = slip[~is_logged & (slip["Start Datetime"].dt.normalize() == MISDATED_FAN_SLIP[0])]
    logged = slip[is_logged & (slip["Start Datetime"].dt.normalize() == MISDATED_FAN_SLIP[1])]
    for i, row in hand.iterrows():
        match = logged[(logged.AHU == row.AHU) & (logged.Magnitude.abs() == abs(row.Magnitude))]
        if match.empty:  # set by hand in the BMS rather than by the fault generator, so the log can't date it
            continue
        if len(match) > 1:
            raise ValueError(f"Several logged fan belt slips match hand-entered row {i}")
        times = ["Start Datetime", "End Datetime", "Duration (h:mm)"]
        gt.loc[i, times] = match[times].iloc[0].values
        gt.loc[i, "Fault Description"] = match["Fault Description"].iloc[0].replace(recovered, "(times from fault-generator log)")
        gt = gt.drop(match.index)

    if not (gt["Start Datetime"] == AHU9_RA_DAMPER_SET).any():
        same_proxy = gt[(gt.AHU == 9) & (gt["Fault Type"] == "RA Damper Stuck Open")]
        end = same_proxy.loc[same_proxy["Start Datetime"] > AHU9_RA_DAMPER_SET, "Start Datetime"].min()
        if pd.isna(end) or end.normalize() != AHU9_RA_DAMPER_SET.normalize():
            raise ValueError(f"No hand-entered AHU 9 RA damper fault follows {AHU9_RA_DAMPER_SET} on the same day")
        description = f"{AHU9_RA_DAMPER_SET:%a %b %d %H:%M:%S EST %Y} - set - 100.0, ended by the next hand-entered fault {recovered}"
        gt.loc[gt.index.max() + 1] = [9, (pd.Timestamp(0) + (end - AHU9_RA_DAMPER_SET)).time(), 100.0, "RA Damper Stuck Open",
                                      "RA Damper Stuck Open 100.0", description, AHU9_RA_DAMPER_SET, end]
    gt.to_parquet("data/fault-experiments.parquet", coerce_timestamps="us", allow_truncated_timestamps=True)


#: Days the 2015 FDD project recorded as fault days for AHU 9 and 10 (its configFiles/AHU*_FaultDays.xls), without fault details.
LISTED_FAULT_DAYS = [pd.Timestamp("2015-02-25")]

#: Proxy point histories surviving in the partial BMS database dump, per AHU: (dump file name, AHU column holding the proxy's unfaulted value).
#: AHU 9's fan speed proxy equals the commanded fan speed unless faulted; AHU 10's zone temperature offset is 0 unless faulted.
PROXY_HISTORIES = {9: ("bmcs_dsessupervisor_csecoffahu09safanspdprx", "ahuSaFanSpeed"), 10: ("bmcs_dsessupervisor_csecoffahu10zonetempofs", None)}


def wrangle_control_days(log_files: List[Path], start_year: int, bmcs_dir: Path):
    """
    Saves per-day fault experiment and control flags for AHU 9 and 10 to ``data/control-days.parquet``.
    Run after ``correct_hand_entered_experiments()``. For internal CSIRO use only.

    :param log_files: the fault generator's ``log4jOutput.txt`` files covering the AHU data period.
    :param start_year: year in which the logs start, for events logged before their first full date.
    :param bmcs_dir: folder of BMS database dump files converted to parquet, named as the dump files.
    """
    gt = pd.read_parquet("data/fault-experiments.parquet")
    logs = [read_log_events(f, start_year) for f in log_files]
    spans = [(log.Datetime.min().normalize(), log.Datetime.max().normalize()) for log in logs]
    events = pd.concat(logs, ignore_index=True)
    days = []
    for ahu, (dump_name, unfaulted_column) in PROXY_HISTORIES.items():
        data = pd.read_parquet(f"data/AHU{ahu}.parquet")
        deviation = _proxy_deviation(data, ahu, bmcs_dir / f"{dump_name}.parquet", unfaulted_column)
        days.append(flag_days(data, ahu, gt, events, spans, LISTED_FAULT_DAYS, deviation))
    pd.concat(days, ignore_index=True).to_parquet("data/control-days.parquet", index=False)


def _proxy_deviation(data: pd.DataFrame, ahu: int, history_file: Path, unfaulted_column: Optional[str]) -> pd.Series:
    """
    Returns, per day, the largest sustained difference between a proxy point's BMS history and its unfaulted value.
    Days where the history covers under half of the AHU data are left out, as are history samples the BMS flagged stale or disabled.
    """
    history = pd.read_parquet(history_file, columns=["TIMESTAMP", "VALUE", "STATUS_TAG"])
    history = history[~history.STATUS_TAG.str.contains("stale|disabled")]
    history.index = pd.to_datetime(history.TIMESTAMP, unit="ms", utc=True).dt.tz_convert(LOCAL_TZ).dt.tz_localize(None)
    aligned = pd.merge_asof(data.sort_index(), history.VALUE.sort_index(), left_index=True, right_index=True,
                            tolerance=pd.Timedelta("1min"), direction="nearest")
    unfaulted = aligned[f"AHU{ahu}{unfaulted_column}"] if unfaulted_column else 0.0
    sustained = (aligned.VALUE - unfaulted).abs().rolling(SUSTAINED_WINDOW).median()  # ignores brief mismatches while the fan ramps
    days = aligned.index.normalize()
    coverage = aligned.VALUE.notna().groupby(days).mean()
    return sustained.groupby(days).max()[coverage >= 0.5]


def join_ground_truth():
    """
    Joins the ground truth data with the AHU time-series data.
    """
    gt = pd.read_parquet("data/fault-experiments.parquet")
    gt.rename(columns={'Start Datetime': 'start', 'End Datetime': 'end'}, inplace=True)

    ahus = ["AHU9", "AHU10"]

    for ahu_name in ahus:
        ahu_num = int(re.search(r'\d+', ahu_name).group())
        df = pd.read_parquet(f"data/{ahu_name}.parquet").reset_index()
        df.rename(columns={'index': 'Datetime'}, inplace=True)
        df["AHU"] = ahu_num

        # Join ground truth intervals to sensor data from the same intervals, see https://stackoverflow.com/a/45510620/4771628
        import pandasql as ps
        sqlcode = '''
            select *
            from df
            inner join gt on df.AHU=gt.AHU
            where df.Datetime >= gt.start and df.Datetime < gt.end
        '''
        joined = ps.sqldf(sqlcode, locals())
        joined.columns = pd.io.parsers.base_parser.ParserBase({'names': joined.columns, 'usecols': None})._maybe_dedup_names(joined.columns)
        joined.to_parquet(f"data/{ahu_name}+ground_truth.parquet")


if __name__ == "__main__":
    # wrangle_data()
    join_ground_truth()
