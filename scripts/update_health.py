"""Track scheduled RSS work separately from generation and live verification."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from collect import ROOT, read, write

UTC = timezone.utc
INTERVAL = timedelta(hours=2)
MIN_FEED_GAP = timedelta(minutes=100)
STALE_AFTER = timedelta(hours=4)
MAINTENANCE_INTERVAL = timedelta(hours=6)
PRIMARY = '17 */2 * * *'
RECOVERY = '57 */2 * * *'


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
    if not saved or live == {} or (live is not None and any(
            saved.get(key) != live.get(key) for key in ('run_id', 'run_attempt'))):
        return 'publish'
    ran_maintenance = moment(saved.get('last_maintenance_at'))
    if (schedule == RECOVERY and attempted >= slot and live is not None and not publisher_cooldown and
            slot + INTERVAL - now >= timedelta(minutes=35) and
            (not ran_maintenance or now - ran_maintenance >= MAINTENANCE_INTERVAL)):
        return 'maintenance'
    return 'skip'


def live_health():
    settings = read(ROOT / 'config/settings.json', {})
    url = settings['base_url'].rstrip('/') + '/data/update-health.json'
    run = os.environ['GITHUB_RUN_ID']
    request = Request(f'{url}?check={run}', headers={'Cache-Control': 'no-cache'})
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
    live = live_health() if args.schedule else None
    cooldowns = read(ROOT / 'state/rss_cooldowns.json', {})
    mode = scheduled_mode(now, args.schedule, status, previous, live,
                          publisher_cooldown=any(moment(value) > now for value in cooldowns.values())
                          ) if args.schedule else 'normal'
    created = moment(args.created_at) or now
    planned = slot_at(created) if args.schedule else None
    next_slot = slot_at(now) + INTERVAL
    state = {
        'run_id': os.environ['GITHUB_RUN_ID'],
        'run_attempt': os.environ['GITHUB_RUN_ATTEMPT'],
        'trigger': os.environ['GITHUB_EVENT_NAME'],
        'mode': mode,
        'planned_rss_at_estimate': planned.isoformat() if planned else None,
        'workflow_created_at': created.isoformat(),
        'processing_started_at': now.isoformat(),
        'next_scheduled_rss_at': next_slot.isoformat(),
        'last_maintenance_at': previous.get('last_maintenance_at'),
        'phase_seconds': {},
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
    state.update({
        'last_rss_success_at': last.isoformat() if last else None,
        'last_rss_started_at': status.get('attempted_at'),
        'last_site_generation_success_at': generation.isoformat(),
        'next_scheduled_rss_at': (slot_at(generation) + INTERVAL).isoformat(),
        'feed_counts': status.get('feed_counts', {}),
        'new_public_articles_from_rss': status.get('new_public_articles'),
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
