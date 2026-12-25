import sys
import unittest
from datetime import date, datetime
from unittest.mock import Mock, patch

import pandas as pd

from backend.config import SHANGHAI_TZ
from backend.ratio_history import trading_day_for
from backend.ratio_store import RatioHistoryStore
from backend.store import QuoteStore
from backend.tqsdk_worker import AppState, CalendarLoader, TqSdkWorker
from tests.test_ratio_store import OLD, bars_for


class YearEndApi:
    """Model the inclusive limit of a TqSdk process started before the update."""

    def get_trading_calendar(self, start_dt, end_dt):
        if end_dt > date(2026, 12, 31):
            raise Exception("交易日历可以处理的范围为 2003-01-01 ～ 2026-12-31，请修改参数")
        dates = pd.date_range(start_dt, end_dt)
        return pd.DataFrame({"date": dates, "trading": dates.dayofweek < 5})


class CalendarTests(unittest.TestCase):
    def test_december_25_keeps_both_charts_and_friday_night_session(self):
        loader = CalendarLoader()
        day = date(2026, 12, 25)
        loader._load(YearEndApi(), day)
        ready, dates, error = loader.snapshot()
        self.assertIsNone(error)
        self.assertEqual(day, ready)
        now = datetime(2026, 12, 25, 11, tzinfo=SHANGHAI_TZ)
        self.assertEqual(date(2026, 12, 28), trading_day_for(now.replace(hour=21), dates))
        history = RatioHistoryStore()
        history.set_history(OLD, dates, bars_for([d for d in dates if d <= day]), now)
        payload = history.snapshot()
        for key in ("m_plus_1", "m_plus_2"):
            self.assertEqual(20, len(payload[key]))
            self.assertEqual("2026-11-30", payload[key][0]["time"][:10])
            self.assertEqual("2026-12-25", payload[key][-1]["time"][:10])

    def test_last_day_does_not_invent_an_unknown_trading_day(self):
        loader = CalendarLoader()
        loader._load(YearEndApi(), date(2026, 12, 31))
        _, dates, error = loader.snapshot()
        self.assertIsNone(error)
        self.assertEqual(date(2026, 12, 31), dates[-1])
        night = datetime(2026, 12, 31, 21, tzinfo=SHANGHAI_TZ)
        self.assertIsNone(trading_day_for(night, dates))

    @patch("requests.get")
    def test_new_year_refreshes_the_same_holiday_source_if_sdk_cache_is_stale(self, get):
        get.return_value.json.return_value = ["2026-10-01", "2027-01-01", "2027-02-05"]
        loader = CalendarLoader()
        api = YearEndApi()
        loader._load(api, date(2027, 1, 4))
        ready, dates, error = loader.snapshot()
        self.assertIsNone(error)
        self.assertEqual(date(2027, 1, 4), ready)
        self.assertIn(date(2026, 12, 31), dates)
        self.assertNotIn(date(2027, 1, 1), dates)
        self.assertNotIn(date(2027, 1, 2), dates)
        self.assertNotIn(date(2027, 1, 3), dates)
        self.assertIn(date(2027, 1, 4), dates)
        self.assertIn(date(2027, 1, 5), dates)
        get.side_effect = TimeoutError("offline")
        loader._load(api, date(2027, 2, 4))
        ready, dates, error = loader.snapshot()
        self.assertEqual(date(2027, 2, 4), ready)
        self.assertIsNone(error)
        self.assertNotIn(date(2027, 2, 5), dates)

    @patch("requests.get")
    def test_unpublished_year_is_not_treated_as_a_weekday_calendar(self, get):
        loader = CalendarLoader()
        api = YearEndApi()
        loader._load(api, date(2026, 12, 31))
        get.return_value.json.return_value = ["2026-10-01"]
        loader._load(api, date(2027, 1, 4))
        ready, dates, error = loader.snapshot()
        self.assertEqual(date(2026, 12, 31), ready)
        self.assertEqual(date(2026, 12, 31), dates[-1])
        self.assertTrue(error)
        get.return_value.json.return_value = ["2026-10-01", "2027-01-01"]
        loader._load(api, date(2027, 1, 4))
        self.assertEqual(date(2027, 1, 4), loader.snapshot()[0])

    def test_empty_response_is_retryable(self):
        class EmptyApi:
            def get_trading_calendar(self, start_dt, end_dt):
                return pd.DataFrame({"date": [], "trading": pd.Series(dtype=bool)})

        loader = CalendarLoader()
        loader._load(EmptyApi(), date(2026, 12, 25))
        ready, dates, error = loader.snapshot()
        self.assertIsNone(ready)
        self.assertEqual([], dates)
        self.assertTrue(error)

    @patch("requests.get", side_effect=TimeoutError("internal data source timeout"))
    def test_initial_failure_explains_retry_without_exposing_raw_error(self, get):
        loader = CalendarLoader()
        loader._load(YearEndApi(), date(2027, 1, 4))
        ready, dates, error = loader.snapshot()
        self.assertIsNone(ready)
        self.assertFalse(dates)
        self.assertIn("重试", error)
        self.assertNotIn("internal", error)

    def test_worker_keeps_confirmed_history_until_refresh_succeeds(self):
        today, yesterday = date(2027, 1, 4), date(2026, 12, 31)
        bars = bars_for([yesterday, today])
        history = RatioHistoryStore()
        worker = TqSdkWorker(QuoteStore(), AppState(), ratio_store=history)
        sdk = Mock()
        api = sdk.TqApi.return_value
        api.get_quote.return_value = Mock(last_price=float("nan"), datetime="", expired=False)
        api.get_kline_serial.side_effect = lambda symbol, *a, **kw: pd.DataFrame(bars[symbol])
        api.is_changing.return_value = False
        loader = Mock()
        loader.snapshot.side_effect = [(yesterday, [yesterday], "timeout"),
                                       (today, [yesterday, today], None)]
        snapshots = []

        def subscribe(task):
            with self.assertRaises(StopIteration):
                task.send(None)

        def wait(deadline):
            if snapshots:
                worker.stop()
            snapshots.append(history.snapshot())

        api.create_task.side_effect = subscribe
        api.wait_update.side_effect = wait
        with patch.dict(sys.modules, {"tqsdk": sdk}), patch(
            "backend.tqsdk_worker.CalendarLoader", return_value=loader
        ), patch("backend.tqsdk_worker.get_contracts", return_value=OLD), patch(
            "backend.tqsdk_worker.datetime"
        ) as clock:
            clock.now.return_value = datetime(2027, 1, 4, 11, tzinfo=SHANGHAI_TZ)
            worker._run()
        previous = snapshots[-1]
        self.assertEqual("ready", previous["status"])
        self.assertEqual(1, len(previous["m_plus_1"]))
        self.assertIn(yesterday.isoformat(), previous["series_messages"]["m_plus_1"])
        refreshed = history.snapshot()
        self.assertEqual(2, len(refreshed["m_plus_1"]))
        self.assertNotIn(yesterday.isoformat(), refreshed["series_messages"]["m_plus_1"])


if __name__ == "__main__":
    unittest.main()
