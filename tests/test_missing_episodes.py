"""New episodes that RSS missed are searched for, even after the show's request is finished."""

import tempfile
import unittest
from unittest import mock

from usher.clients import ApiError
from usher.missing import MissingSearcher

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

    def test_reads_every_page_so_episodes_past_the_first_100_are_searched(self):
        from usher.state import State

        all_missing = [episode(i, 5) for i in range(1, 105)]

        def get(path, **params):
            if path == "wanted/missing":
                page, size = params["page"], params["pageSize"]
                return {"totalRecords": len(all_missing), "records": all_missing[(page - 1) * size : page * size]}
            return {"records": []} if path == "queue" else []

        self.sonarr.get.side_effect = get
        radarr, prowlarr, tr, jf = mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock()
        radarr.get.side_effect = lambda p, **kw: {"records": []} if p == "queue" else []
        prowlarr.get.return_value = []
        jf.unplayed.return_value = []
        jf.views.return_value = []
        jf.resume.return_value = []
        jf.next_up.return_value = []
        jf.healthy.return_value = True
        settings = mock.Mock(media_path="/srv/media", low_space_gb=30, recycle_dir="/nonexistent", family_tv_folder="", family_movie_folder="")
        state = State(settings, self.sonarr, radarr, prowlarr, tr, jf, None)
        state._poll_slow()
        self.assertEqual(len(state._raw["missing_tv"]), 104)
        self.m.tick(state._raw, force=True)
        self.assertEqual(self.searches(), [{"name": "EpisodeSearch", "episodeIds": list(range(1, 105))}])


if __name__ == "__main__":
    unittest.main()
