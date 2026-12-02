"""New episodes that RSS missed are searched for, even after the show's request is finished."""

import tempfile
import unittest
from unittest import mock

from usher.clients import ApiError
from usher.missing import MissingSearcher, list_missing

NOW = 1_800_000_000.0
HOUR = 3600


def iso(ts):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def episode(eid, aged_hours, series=4, season=1, **kw):
    rec = {
        "id": eid,
        "seriesId": series,
        "seasonNumber": season,
        "monitored": True,
        "airDateUtc": iso(NOW - aged_hours * HOUR),
        "series": {"title": "Trash Truck"},
    }
    rec.update(kw)
    return rec


class MissingSearchTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sonarr = mock.Mock()
        self.clock = [NOW]
        self.m = MissingSearcher(self.sonarr, self.dir.name, clock=lambda: self.clock[0])

    def run_pass(self, missing, queue=()):
        self.m.tick({"missing_tv": list(missing), "queue_tv": list(queue)}, force=True)

    def searches(self):
        return [c.args[2] for c in self.sonarr.send.call_args_list]

    def test_searches_after_grace_then_backs_off(self):
        ep = episode(10, 4)
        self.run_pass([episode(10, 2)])
        self.assertEqual(self.searches(), [])  # RSS gets the first chance
        self.run_pass([ep])
        self.assertEqual(self.searches(), [{"name": "EpisodeSearch", "episodeIds": [10]}])
        self.clock[0] += 5 * HOUR
        self.run_pass([ep])
        self.assertEqual(len(self.searches()), 1)  # back-off not due yet
        self.clock[0] += 2 * HOUR
        self.run_pass([ep])
        self.assertEqual(len(self.searches()), 2)  # 6 hours on

    def test_back_off_survives_a_restart(self):
        self.run_pass([episode(10, 4)])
        again = MissingSearcher(self.sonarr, self.dir.name, clock=lambda: NOW + HOUR)
        again.tick({"missing_tv": [episode(10, 5)], "queue_tv": []}, force=True)
        self.assertEqual(len(self.searches()), 1)

    def test_never_unmonitored_unaired_or_queued(self):
        self.run_pass([episode(1, 4, monitored=False), episode(2, -5), episode(3, 9), episode(4, 9, airDateUtc=None)], queue=[{"episodeId": 3}])
        self.assertEqual(self.searches(), [])

    def test_one_search_per_season(self):
        self.run_pass([episode(1, 5), episode(2, 6), episode(3, 7, season=2)])
        self.assertEqual(self.searches(), [{"name": "EpisodeSearch", "episodeIds": [1, 2]}, {"name": "EpisodeSearch", "episodeIds": [3]}])

    def test_caps_searches_per_pass(self):
        self.run_pass([episode(i, 5, series=i) for i in range(1, 9)])
        self.assertEqual(len(self.searches()), 5)
        self.run_pass([episode(i, 5, series=i) for i in range(1, 9)])
        self.assertEqual(len(self.searches()), 8)  # the rest on the next pass, none twice

    def test_failed_search_is_tried_again_next_pass(self):
        self.sonarr.send.side_effect = ApiError("sonarr: down")
        self.run_pass([episode(10, 5)])
        self.sonarr.send.side_effect = None
        self.run_pass([episode(10, 5)])
        self.assertEqual(len(self.searches()), 2)


def pages_of(records, with_total=True):
    """A Sonarr that serves `records` 100 at a time, as its missing-episode list does."""

    def get(path, page, pageSize, **params):
        data = {"records": records[(page - 1) * pageSize : page * pageSize]}
        if with_total:
            data["totalRecords"] = len(records)
        return data

    sonarr = mock.Mock()
    sonarr.get.side_effect = get
    return sonarr


class MissingListTests(unittest.TestCase):
    def test_reads_every_page_so_the_oldest_episode_is_listed(self):
        records = [episode(i, 5 + i) for i in range(1, 251)]  # newest first, as Sonarr sorts them
        sonarr = pages_of(records)
        self.assertEqual(list_missing(sonarr), records)
        self.assertEqual(sonarr.get.call_count, 3)

    def test_oldest_episode_beyond_the_first_hundred_is_searched_for(self):
        records = [episode(i, 5 + i, series=i) for i in range(1, 121)]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        searcher = MissingSearcher(mock.Mock(), tmp.name, clock=lambda: NOW)
        searcher.tick({"missing_tv": list_missing(pages_of(records)), "queue_tv": []}, force=True)
        ids = [i for c in searcher.sonarr.send.call_args_list for i in c.args[2]["episodeIds"]]
        self.assertIn(1, ids)

    def test_stops_after_a_short_page_without_a_total(self):
        records = [episode(i, 5) for i in range(1, 131)]
        sonarr = pages_of(records, with_total=False)
        self.assertEqual(list_missing(sonarr), records)
        self.assertEqual(sonarr.get.call_count, 2)

    def test_stops_at_the_total_when_the_last_page_is_full(self):
        records = [episode(i, 5) for i in range(1, 201)]
        sonarr = pages_of(records)
        self.assertEqual(len(list_missing(sonarr)), 200)
        self.assertEqual(sonarr.get.call_count, 2)

    def test_a_server_that_ignores_the_page_number_does_not_loop_for_ever(self):
        sonarr = mock.Mock()
        sonarr.get.return_value = {"records": [episode(i, 5) for i in range(100)]}
        list_missing(sonarr)
        self.assertLessEqual(sonarr.get.call_count, 50)


class PollerReadsEveryMissingEpisode(unittest.TestCase):
    def test_the_poller_keeps_episodes_beyond_the_first_page(self):
        from tests.test_title_sync import Rig

        rig = Rig(self)
        records = [episode(i, 5 + i) for i in range(1, 151)]
        real_get = rig.sonarr.get
        served = pages_of(records)

        def get(path, **params):
            return served.get(path, **params) if path == "wanted/missing" else real_get(path, **params)

        with mock.patch.object(rig.sonarr, "get", side_effect=get):
            rig.state._poll_slow()
        self.assertEqual(len(rig.state._raw["missing_tv"]), 150)


if __name__ == "__main__":
    unittest.main()
