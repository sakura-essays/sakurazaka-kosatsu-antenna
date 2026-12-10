"""Track scheduled RSS work separately from generation and live verification."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from collect import ROOT, read, write

UTC = timezone.utc
INTERVAL = timedelta(hours=2)
MIN_FEED_GAP = timedelta(minutes=100)
STALE_AFTER = timedelta(hours=4)
RECOVERY_MAX_AGE = timedelta(hours=2)
MAINTENANCE_INTERVAL = timedelta(hours=6)
PRIMARY = '17 */2 * * *'
RECOVERY = '57 */2 * * *'
RECOVERY_REQUEST = Path('ops/rss-recovery.json')
VERIFY_STEP = 'Verify live site matches the release'
RSS_STEP = 'Collect feeds and check collection health'


def moment(value):
    return datetime.fromisoformat(value).astimezone(UTC) if value else None


def slot_at(now):
    slot = now.replace(hour=now.hour // 2 * 2, minute=17, second=0, microsecond=0)
    return slot if slot <= now else slot - INTERVAL


def rss_success(report):
    if report.get('last_successful_at'):
        return moment(report['last_successful_at'])
    if report.get('successful_feeds'):
        return max((moment(feed['last_success']) for feed in report.get('feeds', [])
                    if feed.get('last_success')), default=moment(report.get('attempted_at')))
    return None


def scheduled_mode(now, schedule, status, saved, live, *, publisher_cooldown=False):
    """Use saved RSS freshness and verify which content actually reached Pages."""
    last = rss_success(status)
    attempted = moment(status.get('attempted_at'))
    slot = slot_at(now)
    fresh = last and attempted and now - last < STALE_AFTER and (
        attempted >= slot or now - attempted < MIN_FEED_GAP
    )
    if not fresh:
        return 'collect'
    if not saved or live == {} or (live is not None and not same_release(saved, live)):
        return 'publish'
    ran_maintenance = moment(saved.get('last_maintenance_at'))
    if (schedule == RECOVERY and attempted >= slot and live is not None and not publisher_cooldown and
            slot + INTERVAL - now >= timedelta(minutes=35) and
            (not ran_maintenance or now - ran_maintenance >= MAINTENANCE_INTERVAL)):
        return 'maintenance'
    return 'skip'


def same_release(first, second):
    return bool(first.get('run_id')) and all(
        str(first.get(key)) == str(second.get(key)) for key in ('run_id', 'run_attempt')
    )


def recovery_mode(now, requested_at, status, saved, live, publication):
    """A request is only a wake-up. Recheck the state after acquiring the workflow lock."""
    if not requested_at or not timedelta() <= now - requested_at <= RECOVERY_MAX_AGE:
        return 'skip'
    last = rss_success(status)
    if not last or now - last >= STALE_AFTER:
        return 'collect'
    if not saved or (live is not None and not same_release(saved, live)):
        return 'publish'
    if publication == 'failed':
        return 'publish'
    return 'skip'


def live_health():
    settings = read(ROOT / 'config/settings.json', {})
    url = settings['base_url'].rstrip('/') + '/data/update-health.json'
    nonce = f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}-{monotonic()}"
    request = Request(f'{url}?check={nonce}', headers={'Cache-Control': 'no-cache'})
    try:
        with urlopen(request, timeout=10) as response:
            marker = json.loads(response.read(100_000))
            if not isinstance(marker, dict):
                raise ValueError('Expected a JSON object for the public update marker')
            return marker
    except HTTPError as error:
        if error.code == 404:
            return {}
        print(f'::warning::Could not check the public update marker (HTTP {error.code}).')
    except (OSError, ValueError) as error:
        print(f'::warning::Could not check the public update marker ({type(error).__name__}).')
    return None


def actions_api(path):
    token = os.environ.get('GH_TOKEN')
    if not token:
        return None
    request = Request(f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}",
                      headers={'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json'})
    try:
        with urlopen(request, timeout=6) as response:
            return json.load(response)
    except (OSError, ValueError) as error:
        print(f'::warning::Could not read Actions evidence ({type(error).__name__}).')
        return None


def evidence(previous, live):
    """Use Actions step completion timestamps as the evidence of public HTTP verification."""
    jobs_by_attempt = {}

    def steps_for(run_id, attempt):
        if not str(run_id).isdecimal() or not str(attempt).isdecimal():
            return None
        key = (str(run_id), str(attempt))
        if key not in jobs_by_attempt:
            report = actions_api(f'runs/{key[0]}/attempts/{key[1]}/jobs')
            jobs_by_attempt[key] = {
                step['name']: step for job in report.get('jobs', []) for step in job.get('steps', [])
            } if report else None
        return jobs_by_attempt[key]

    last_publication = previous.get('last_site_publication_success_at')
    verified_run = previous.get('last_site_publication_verified_run')
    last_rss_failure = previous.get('last_rss_failure_at')
    last_error = previous.get('last_major_error')
    streak = None
    publication = 'unknown'
    if live:
        steps = steps_for(live.get('run_id'), live.get('run_attempt'))
        step = (steps or {}).get(VERIFY_STEP, {})
        if step.get('conclusion') == 'success' and step.get('completed_at'):
            publication = 'verified'
            last_publication = step['completed_at']
            verified_run = {key: live[key] for key in ('run_id', 'run_attempt')}
        elif step.get('conclusion') in ('failure', 'timed_out', 'cancelled'):
            publication = 'failed'

    query = urlencode({'branch': 'main', 'status': 'completed', 'per_page': 12})
    history = actions_api(f'workflows/update.yml/runs?{query}')
    if history is not None:
        streak = 0
        for run in history.get('workflow_runs', []):
            steps = steps_for(run['id'], run['run_attempt'])
            if steps is None:
                streak = None
                break
            if not steps.get('Check update freshness and choose work'):
                continue
            failed = run['conclusion'] in ('failure', 'timed_out', 'cancelled')
            verified = steps.get(VERIFY_STEP, {}).get('conclusion') == 'success'
            if verified:
                break
            if not failed:
                continue  # A skipped run did not repair the previous failure.
            streak += 1
            failure = next((name for name, step in steps.items()
                            if step.get('conclusion') in ('failure', 'timed_out', 'cancelled')
                            and name != 'Deploy GitHub Pages'), run['conclusion'])
            if streak == 1:
                last_error = {'stage': failure, 'run_id': str(run['id']),
                              'at': run['updated_at'], 'result': run['conclusion']}
            rss_step = steps.get(RSS_STEP, {})
            end = rss_step.get('completed_at')
            if rss_step.get('conclusion') in ('failure', 'timed_out', 'cancelled') and end:
                if not last_rss_failure or moment(end) > moment(last_rss_failure):
                    last_rss_failure = end
    return {
        'last_site_publication_success_at': last_publication,
        'last_site_publication_verified_run': verified_run,
        'last_rss_failure_at': last_rss_failure,
        'previous_consecutive_failed_runs': streak,
        'last_major_error': last_error,
    }, publication


def report_lines(title, fields):
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path:
        with open(path, 'a', encoding='utf-8') as summary:
            summary.write(f'### {title}\n\n')
            for key, value in fields.items():
                summary.write(f'- {key}: {value}\n')
            summary.write('\n')


def work_path():
    return Path(os.environ['RUNNER_TEMP']) / 'antenna-update.json'


def plan(args):
    now = datetime.now(UTC)
    status = read(ROOT / 'state/status.json', {})
    previous = read(ROOT / 'state/update-health.json', {})
    live = live_health()
    receipt, publication = evidence(previous, live)
    cooldowns = read(ROOT / 'state/rss_cooldowns.json', {})
    if args.external_recovery:
        request = read(ROOT / RECOVERY_REQUEST, {})
        mode = recovery_mode(now, moment(request.get('requested_at')), status, previous, live, publication)
    elif args.schedule:
        mode = scheduled_mode(now, args.schedule, status, previous, live,
                              publisher_cooldown=any(moment(value) > now for value in cooldowns.values()))
        if mode in ('skip', 'maintenance') and publication == 'failed':
            mode = 'publish'
    else:
        mode = 'publish' if args.republish else 'normal'
    created = moment(args.created_at) or now
    planned = slot_at(created) if args.schedule else None
    scheduled_at = slot_at(created - timedelta(minutes=40)) + timedelta(minutes=40) if args.schedule == RECOVERY else planned
    next_slot = slot_at(now) + INTERVAL
    state = {
        'run_id': os.environ['GITHUB_RUN_ID'],
        'run_attempt': os.environ['GITHUB_RUN_ATTEMPT'],
        'trigger': 'external_recovery' if args.external_recovery else os.environ['GITHUB_EVENT_NAME'],
        'mode': mode,
        'planned_rss_at_estimate': planned.isoformat() if planned else None,
        'scheduled_trigger_at_estimate': scheduled_at.isoformat() if scheduled_at else None,
        'schedule_expression': args.schedule or None,
        'workflow_created_at': created.isoformat(),
        'processing_started_at': now.isoformat(),
        'next_scheduled_rss_at': next_slot.isoformat(),
        'last_maintenance_at': previous.get('last_maintenance_at'),
        'phase_seconds': {},
        **receipt,
    }
    write(work_path(), state)
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        print(f'mode={mode}', file=output)
    last = rss_success(status)
    if args.schedule and (not last or now - last >= STALE_AFTER):
        print('::warning::The saved RSS index has had no successful collection for at least 4 hours.')
    live_success = moment(live.get('last_rss_success_at')) if live else None
    if args.schedule and live_success and now - live_success >= STALE_AFTER:
        print('::warning::The public RSS index has not advanced for at least 4 hours.')
    report_lines('Update check (UTC)', {
        'Mode': mode,
        'Schedule': args.schedule or 'manual or push',
        'RSS slot estimated from Actions run creation': state['planned_rss_at_estimate'] or '—',
        'Processing started': now.isoformat(),
        'Last saved RSS success': last.isoformat() if last else '—',
        'Live marker run ID': live.get('run_id', '—') if live is not None else 'unavailable',
        'Next regular RSS slot': next_slot.isoformat(),
    })


def phase(args):
    started = monotonic()
    result = subprocess.run(args.command, check=False)
    elapsed = round(monotonic() - started, 2)
    state = read(work_path(), {})
    state['phase_seconds'][args.phase] = elapsed
    write(work_path(), state)
    report_lines('Phase duration', {args.phase: f'{elapsed}s (exit {result.returncode})'})
    return result.returncode


def finish():
    state = read(work_path(), {})
    status = read(ROOT / 'state/status.json', {})
    generation = datetime.now(UTC)
    if state['mode'] == 'maintenance':
        state['last_maintenance_at'] = generation.isoformat()
    last = rss_success(status)
    counts = status.get('feed_counts', {})
    run_id, attempt = state['run_id'], state['run_attempt']
    repository = os.environ.get('GITHUB_REPOSITORY')
    fully_healthy = bool(last and generation - last < STALE_AFTER)
    state.update({
        'schema_version': 2,
        'last_rss_success_at': last.isoformat() if last else None,
        'last_rss_started_at': status.get('attempted_at'),
        'last_site_generation_success_at': generation.isoformat(),
        'publication_verification_jobs_url':
            f'https://api.github.com/repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs',
        'next_scheduled_rss_at': (slot_at(generation) + INTERVAL).isoformat(),
        'feed_counts': counts,
        'target_feeds': status.get('total_feeds'),
        'successful_feeds': status.get('successful_feeds'),
        'failed_feeds': counts.get('error', 0) + counts.get('missing', 0),
        'unavailable_feeds': counts.get('paused', 0),
        'deferred_feeds': counts.get('deferred', 0) + counts.get('deferred_budget', 0),
        'new_rss_articles': status.get('new_rss_articles'),
        'new_public_articles_from_rss': status.get('new_public_articles'),
        'rss_duration_seconds': status.get('duration_seconds'),
        'generation_elapsed_seconds': round((generation - moment(state['processing_started_at'])).total_seconds(), 2),
        'rss_status': ('stale' if not fully_healthy else 'degraded'
                       if any(counts.get(key) for key in ('error', 'missing', 'deferred', 'deferred_budget'))
                       else 'healthy'),
    })
    write(ROOT / 'state/update-health.json', state)
    write(ROOT / 'dist/data/update-health.json', state)
    report_lines('Generated release (UTC)', {
        'RSS success': state['last_rss_success_at'],
        'Site generation success': state['last_site_generation_success_at'],
        'Next regular RSS slot': state['next_scheduled_rss_at'],
    })


def maintenance():
    from collect import archive_due, canonical
    from publisher_feeds import collect_publisher_candidates
    from search_backfill import run as search_backfill

    now = datetime.now(UTC)
    if (ROOT / 'config/archive_sources.json').exists() and archive_due(ROOT, now):
        subprocess.run(['python', 'scripts/backfill.py', '--requests', '28', '--seconds', '75'], check=True)
    manual = read(ROOT / 'config/manual_articles.json', [])
    collect_publisher_candidates(ROOT, (canonical(article['url']) for article in manual))
    search_backfill(ROOT, 12, 18)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    check = commands.add_parser('plan')
    check.add_argument('--schedule', default='')
    check.add_argument('--created-at')
    check.add_argument('--external-recovery', action='store_true')
    check.add_argument('--republish', action='store_true')
    run = commands.add_parser('phase')
    run.add_argument('phase')
    run.add_argument('command', nargs=argparse.REMAINDER)
    commands.add_parser('finish')
    commands.add_parser('maintenance')
    args = parser.parse_args()
    if args.action == 'plan':
        plan(args)
    elif args.action == 'phase':
        raise SystemExit(phase(args))
    elif args.action == 'finish':
        finish()
    elif args.action == 'maintenance':
        maintenance()
