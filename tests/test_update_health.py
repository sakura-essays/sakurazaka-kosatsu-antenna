from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import collect
import update_health as health

UTC = timezone.utc


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 9, 2, 57, tzinfo=UTC)
        self.saved = {'run_id': '42', 'run_attempt': '1'}
        self.recent = {
            'attempted_at': '2026-12-09T02:20:00+00:00',
            'last_successful_at': '2026-12-09T02:32:00+00:00',
            'successful_feeds': 100,
            'new_public_articles': 0,
        }

    def mode(self, report, live, schedule=health.RECOVERY, **kwargs):
        return health.scheduled_mode(self.now, schedule, report, self.saved, live, **kwargs)

    def test_fallback_collects_when_primary_never_started(self):
        old = self.recent | {'attempted_at': '2026-12-09T00:20:00+00:00',
                             'last_successful_at': '2026-12-09T00:32:00+00:00'}
        self.assertEqual(self.mode(old, self.saved), 'collect')

    def test_delayed_primary_does_not_duplicate_recent_recovery(self):
        self.assertEqual(self.mode(self.recent, self.saved, health.PRIMARY), 'skip')
        self.now = datetime(2026, 12, 9, 4, 20, tzinfo=UTC)
        recent_recovery = self.recent | {'attempted_at': '2026-12-09T03:15:00+00:00',
                                         'last_successful_at': '2026-12-09T03:30:00+00:00'}
        self.assertEqual(self.mode(recent_recovery, self.saved), 'skip')

    def test_recent_saved_rss_can_be_republished_without_requests(self):
        live = self.saved | {'run_attempt': '2'}
        self.assertEqual(self.mode(self.recent, live), 'publish')
        self.assertEqual(self.mode(self.recent, {}), 'publish')

    def test_normal_recovery_checks_are_quiet_and_keep_maintenance_separate(self):
        self.assertEqual(self.mode(self.recent, self.saved), 'maintenance')
        self.assertEqual(self.mode(self.recent, self.saved, publisher_cooldown=True), 'skip')
        self.saved['last_maintenance_at'] = self.now.isoformat()
        self.assertEqual(self.mode(self.recent, self.saved), 'skip')
        self.assertEqual(self.mode(self.recent, None), 'skip')

    def test_slot_calculation_spans_utc_midnight(self):
        self.assertEqual(health.slot_at(datetime(2026, 12, 9, 0, 12, tzinfo=UTC)),
                         datetime(2026, 12, 8, 22, 17, tzinfo=UTC))

    def test_external_recovery_checks_staleness_again_after_waiting(self):
        choose = health.recovery_mode
        now = self.now + timedelta(hours=6)
        self.assertEqual(choose(now, now, self.recent, self.saved, self.saved, 'verified'), 'collect')
        self.assertEqual(choose(self.now, self.now, self.recent, self.saved, self.saved, 'verified'), 'skip')
        self.assertEqual(choose(now, self.now, self.recent, self.saved, self.saved, 'verified'), 'skip')

    def test_external_recovery_republishes_recent_saved_rss(self):
        choose = health.recovery_mode
        self.assertEqual(choose(self.now, self.now, self.recent, self.saved, {}, 'unknown'), 'publish')
        self.assertEqual(choose(self.now, self.now, self.recent, self.saved, self.saved, 'failed'), 'publish')
        self.assertEqual(choose(self.now, self.now, self.recent, self.saved, None, 'unknown'), 'skip')


class PublicationEvidenceTests(unittest.TestCase):
    def test_live_verification_is_distinct_from_generation_and_failed_collection(self):
        verified = '2026-12-10T06:42:19Z'
        failure = '2026-12-10T08:27:08Z'
        runs = {'workflow_runs': [
            {'id': 43, 'run_attempt': 1, 'conclusion': 'failure', 'updated_at': failure},
            {'id': 42, 'run_attempt': 2, 'conclusion': 'success', 'updated_at': verified},
        ]}

        def report(path):
            if path.startswith('workflows/'):
                return runs
            name = health.RSS_STEP if '/43/' in path else health.VERIFY_STEP
            step = {'name': name, 'completed_at': failure if '/43/' in path else verified,
                    'conclusion': 'failure' if '/43/' in path else 'success'}
            return {'jobs': [{'steps': [{'name': 'Check update freshness and choose work'}, step]}]}

        with patch.object(health, 'actions_api', side_effect=report):
            receipt, state = health.evidence({}, {'run_id': '42', 'run_attempt': '2'})
        self.assertEqual(state, 'verified')
        self.assertEqual(receipt['last_site_publication_success_at'], verified)
        self.assertEqual(receipt['last_rss_failure_at'], failure)
        self.assertEqual(receipt['previous_consecutive_failed_runs'], 1)

    def test_a_served_marker_does_not_certify_a_failed_deployment(self):
        previous = {'last_site_publication_success_at': '2026-12-10T06:42:19Z'}
        report = {'jobs': [{'steps': [{'name': health.VERIFY_STEP, 'conclusion': 'failure'}]}]}
        with patch.object(health, 'actions_api', side_effect=[report, None]):
            receipt, state = health.evidence(previous, {'run_id': '44', 'run_attempt': '1'})
        self.assertEqual(state, 'failed')
        self.assertEqual(receipt['last_site_publication_success_at'], previous['last_site_publication_success_at'])
        self.assertIsNone(receipt['previous_consecutive_failed_runs'])


class CoverageTests(unittest.TestCase):
    def test_partial_and_mass_failures_are_distinguished(self):
        self.assertTrue(collect.acceptable_coverage(504, 509))
        self.assertTrue(collect.acceptable_coverage(5, 10))
        self.assertFalse(collect.acceptable_coverage(4, 10))
        self.assertFalse(collect.acceptable_coverage(0, 0))


class FeedBudgetTests(unittest.TestCase):
    def test_deferred_feed_keeps_its_checkpoint_and_is_resumed_first(self):
        feeds = [(None, name, f'https://note.com/{name}/rss', None, None)
                 for name in ('a', 'b')]
        state = {'b': {'etag': 'v1', 'last_success': '2026-12-08T18:43:27+00:00',
                       'budget_deferred_since': '2026-12-08T18:45:00+00:00'}}
        seen = []

        def probe(url, old, robots, now, **options):
            seen.append(url)
            return (), old.copy(), {'status': 'unchanged'}

        with patch.object(collect.time, 'monotonic', side_effect=[10, 21]), \
                patch.object(collect, 'timed_probe', side_effect=probe):
            result = collect.probe_recent_feeds(feeds, state, {}, deadline=20)
        self.assertEqual(seen, ['https://note.com/b/rss'])
        self.assertEqual(result[0][2]['status'], 'deferred_budget')
        self.assertEqual(result[1][1]['etag'], 'v1')
        self.assertNotIn('budget_deferred_since', result[1][1])
        self.assertIn('budget_deferred_since', state['b'])
