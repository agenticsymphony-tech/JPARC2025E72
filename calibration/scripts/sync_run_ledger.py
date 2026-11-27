#!/usr/bin/env python3
"""Manually sync source run summaries and read-only calibration status to a private sheet."""
import argparse
import hashlib
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import yaml

from common.lib import run_ledger
from common.lib.calib_state_io import locked_path, write_json
from common.lib.google_sheets_ledger import SheetsClient, plan_updates, read_table


SYNC_DEBOUNCE_SECONDS = 1.5
SYNC_COOLDOWN_SECONDS = 2.0
SYNC_RETRY_WAIT_LIMIT_SECONDS = 8.0


#_____________________________________________________________________________
def _queue_target_key(destination, title):
    value = str(destination) + "\0" + str(title)
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:24]


#_____________________________________________________________________________
def _read_queue(path):
    path = Path(path)
    if not path.exists():
        return {'version': 1, 'targets': {}}
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict) or payload.get('version') != 1 or not isinstance(payload.get('targets'), dict):
        raise ValueError(f'Invalid Sheets sync queue: {path}')
    return payload


#_____________________________________________________________________________
def enqueue_sync_runs(queue_path, destination, title, runs):
    queue_path = Path(queue_path)
    target_key = _queue_target_key(destination, title)
    run_numbers = sorted({int(run) for run in runs})
    if not run_numbers or any(run <= 0 for run in run_numbers):
        raise ValueError('Queued Sheets sync requires positive run numbers')
    with locked_path(queue_path):
        payload = _read_queue(queue_path)
        destination_hash = hashlib.sha256(str(destination).encode()).hexdigest()
        target = payload['targets'].setdefault(target_key, {
            'destination_sha256': destination_hash,
            'tab': str(title), 'generation': 0, 'pending': {},
            'last_attempt_at': 0.0, 'last_success_at': 0.0,
            'failed_through_generation': 0, 'failure_count': 0, 'retry_after': 0.0,
        })
        if (target.get('destination_sha256') != destination_hash
                or target.get('tab') != str(title)
                or not isinstance(target.get('pending'), dict)):
            raise ValueError('Sheets sync queue target does not match its key')
        target['generation'] = int(target.get('generation', 0)) + 1
        generation = target['generation']
        for run in run_numbers:
            target['pending'][str(run)] = generation
        write_json(queue_path, payload)
    return target_key, generation


#_____________________________________________________________________________
def _queue_target_snapshot(queue_path, target_key):
    with locked_path(queue_path):
        payload = _read_queue(queue_path)
        target = payload['targets'].get(target_key, {})
        return dict(target)


#_____________________________________________________________________________
def drain_sync_queue(queue_path, destination, title, syncer, *, request_generation,
                     sleep_fn=time.sleep, clock_fn=time.time,
                     debounce_seconds=SYNC_DEBOUNCE_SECONDS,
                     cooldown_seconds=SYNC_COOLDOWN_SECONDS,
                     max_retry_wait_seconds=SYNC_RETRY_WAIT_LIMIT_SECONDS):
    """Publish pending run keys once per burst, retaining requests that arrived mid-write."""
    queue_path = Path(queue_path)
    target_key = _queue_target_key(destination, title)
    publisher_lock = queue_path.with_name(f'{queue_path.stem}-{target_key}.publisher')
    with locked_path(publisher_lock):
        target = _queue_target_snapshot(queue_path, target_key)
        pending = target.get('pending', {})
        if not pending:
            return False
        if int(request_generation) <= int(target.get('failed_through_generation', 0)):
            raise RuntimeError('A previous Sheets sync failed; pending runs were retained for a later sync')
        now = clock_fn()
        last_attempt = float(target.get('last_attempt_at', 0.0))
        retry_after = float(target.get('retry_after', 0.0))
        wait_seconds = max(
            float(debounce_seconds),
            float(cooldown_seconds) - max(0.0, now-last_attempt),
            retry_after-now,
        )
        if wait_seconds > max_retry_wait_seconds:
            raise RuntimeError('Sheets sync cooldown exceeds the bounded worker wait; pending runs were retained')
        if wait_seconds > 0:
            sleep_fn(wait_seconds)

        target = _queue_target_snapshot(queue_path, target_key)
        snapshot = dict(target.get('pending', {}))
        if not snapshot:
            return False
        snapshot_generation = max(int(value) for value in snapshot.values())
        with locked_path(queue_path):
            payload = _read_queue(queue_path)
            current = payload['targets'].get(target_key)
            if current is None:
                return False
            current['last_attempt_at'] = clock_fn()
            write_json(queue_path, payload)

        run_numbers = sorted(int(run) for run in snapshot)
        result = syncer(run_numbers)
        if result != 0:
            with locked_path(queue_path):
                payload = _read_queue(queue_path)
                current = payload['targets'].get(target_key)
                if current is not None:
                    current['failed_through_generation'] = max(
                        int(current.get('failed_through_generation', 0)), snapshot_generation,
                    )
                    current['failure_count'] = int(current.get('failure_count', 0)) + 1
                    backoff = min(2 ** min(current['failure_count'], 5), 32) + random.uniform(0.0, 1.0)
                    current['retry_after'] = clock_fn() + backoff
                    write_json(queue_path, payload)
            raise RuntimeError('Sheets sync failed; pending runs were retained')

        with locked_path(queue_path):
            payload = _read_queue(queue_path)
            current = payload['targets'].get(target_key)
            if current is not None:
                current_pending = current.get('pending', {})
                for run, generation in snapshot.items():
                    if current_pending.get(run) == generation:
                        del current_pending[run]
                current['last_success_at'] = clock_fn()
                current['failure_count'] = 0
                current['retry_after'] = 0.0
                current['failed_through_generation'] = 0
                write_json(queue_path, payload)
        return True


#_____________________________________________________________________________
def main(argv=None, *, _skip_queue=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path.home()/'.config/e72/run-ledger.yml')
    parser.add_argument('--write', action='store_true', help='Write machine-owned cells, then read back by run key')
    parser.add_argument('--local-only', action='store_true', help='Fetch sources and export locally, without Google authentication')
    parser.add_argument('--tab', help='Override destination tab; use a test tab for the first write')
    parser.add_argument('--runs', help='Comma-separated runs or ranges, e.g. 2489,2977-2978')
    parser.add_argument('--layout-only', action='store_true', help='Remove the separate date column and arrange run datetimes and Hodo group columns')
    args = parser.parse_args(argv)
    if args.write and args.local_only:
        parser.error('--write and --local-only are mutually exclusive')
    if args.layout_only and args.local_only:
        parser.error('--layout-only cannot be combined with --local-only')
    if args.layout_only and args.runs:
        parser.error('--layout-only does not take --runs')
    settings = yaml.safe_load(args.config.expanduser().read_text())
    if not isinstance(settings, dict):
        raise ValueError('Config must be a mapping')
    unknown = set(settings)-{'destination', 'credential_file', 'tab', 'cache_dir', 'sources', 'junk_runs'}
    if unknown:
        raise ValueError('Unknown config keys: '+', '.join(sorted(unknown)))
    sources = settings.get('sources')
    if not isinstance(sources, list) or not sources:
        raise ValueError('Configure read-only sources in the private YAML; source IDs are not stored in Git')
    junk_runs = settings.get('junk_runs') or []
    if not isinstance(junk_runs, list) or any(type(run) is not int or run <= 0 for run in junk_runs):
        raise ValueError('junk_runs must be a list of positive run numbers')
    if len({row['name'] for row in sources}) != len(sources):
        raise ValueError('Source names must be unique')
    destination = settings.get('destination') or ''
    title = args.tab or settings.get('tab') or 'E72_Test'
    if not title or len(title) > 100:
        raise ValueError('Invalid destination tab')
    cache = Path(settings.get('cache_dir') or '~/.cache/e72/run-ledger').expanduser()
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    runs = None
    if args.runs:
        runs = sorted({run for value in args.runs.split(',') for run in run_ledger.parse_run_cell(value)})
    client = None
    destination_id = run_ledger.spreadsheet_id(destination) if destination else 'local-only'
    if args.write and runs is not None and not _skip_queue:
        queue_path = cache/'sheets-sync-pending.json'
        _target_key, request_generation = enqueue_sync_runs(queue_path, destination_id, title, runs)

        def publish_batch(batch_runs):
            batch_args = ['--config', str(args.config.expanduser()), '--write', '--runs',
                          ','.join(str(run) for run in batch_runs)]
            if args.tab:
                batch_args.extend(['--tab', args.tab])
            return main(batch_args, _skip_queue=True)

        sent = drain_sync_queue(
            queue_path, destination_id, title, publish_batch,
            request_generation=request_generation,
        )
        if not sent:
            print(f'Sheets sync request for {", ".join(map(str, runs))} was coalesced by another writer')
        return 0
    # Every config for this user/destination serializes through the same shared-home lock.
    lock_key = hashlib.sha256(destination_id.encode()).hexdigest()[:24]
    lock = Path.home()/'.config/e72/ledger-locks'/lock_key
    with locked_path(cache/'transaction'), locked_path(lock):
        if args.layout_only:
            credential_file = Path(settings['credential_file']).expanduser()
            client = SheetsClient(destination, credential_file, sources=sources)
            metadata = client.metadata()
            tabs = [row['properties'] for row in metadata.get('sheets', [])
                    if row['properties']['title'] == title]
            if not tabs:
                raise ValueError(f'layout-only target tab does not exist: {title}')
            grid = client.read(title)
            plan = plan_updates(grid, [], title)
            write_json(cache/'plan.json', {key: value for key, value in plan.items() if key != 'records'})
            layout = ', '.join(f"{move['name']} after {move['after']}"
                               for move in plan.get('column_moves', []))
            removals = ', '.join(plan.get('delete_columns', [])) or 'none'
            print(f"{'WRITE' if args.write else 'DRY RUN'} tab={title}: row updates=0; remove columns: {removals}; layout move: {layout or 'none'}")
            if not args.write:
                return 0
            properties = tabs[0]
            client.grow(properties, plan)
            receipt = client.publish(title, plan)
            from common.lib.run_ledger_style import apply_style
            receipt['style_changed'] = apply_style(client, title)
            receipt['requests'] = client.requests
            receipt.update(ok=True, at=run_ledger.utc_now(), tab=title, layout_only=True)
            write_json(cache/'last_publish.json', receipt)
            write_json(cache/'last_publish_success.json', receipt)
            print(f"Verified layout for {title}; row updates=0; API calls: {client.requests}")
            return 0
        old_path = cache/'ledger.json'
        previous = json.loads(old_path.read_text()) if old_path.exists() else None
        refreshed = run_ledger.refresh_sources(sources, cache)
        ledger = run_ledger.build_ledger(refreshed, previous, runs=runs, junk_runs=junk_runs)
        # Source/snapshot progress remains usable even when Google authentication or publication fails.
        write_json(old_path, ledger)
        records = [run_ledger.sheet_row(row) for number, row in sorted(ledger['runs'].items(), key=lambda item: int(item[0]))
                   if runs is None or int(number) in runs]
        write_json(cache/'export.json', {'rows': records, 'source_errors': ledger['source_errors'], 'generated_at': ledger['updated_at']})
        print(f"Sources: {len(refreshed)-len(ledger['source_errors'])}/{len(refreshed)} successful; runs: {len(records)}")
        for result in refreshed:
            print(f"  {result['source']['name']}: {'OK' if result['ok'] else result['error']}; last success {result['last_success'] or '?'}")
        if args.local_only:
            print(f'Local export: {cache/"export.json"}')
            return 2 if ledger['source_errors'] else 0
        try:
            credential_file = Path(settings['credential_file']).expanduser()
            client = SheetsClient(destination, credential_file, sources=sources)
            metadata = client.metadata()
            tabs = [row['properties'] for row in metadata.get('sheets', []) if row['properties']['title'] == title]
            grid = client.read(title) if tabs else []
            observed = read_table(grid)
            if runs is None:
                extra_runs = {int(key[3:]) for key in observed['rows']}-{int(number) for number in ledger['runs']}
                if extra_runs:
                    extra = run_ledger.build_ledger(refreshed, ledger, runs=extra_runs, now=ledger['updated_at'], junk_runs=junk_runs)
                    ledger = extra
                    records = [run_ledger.sheet_row(row) for _, row in sorted(ledger['runs'].items(), key=lambda item: int(item[0]))]
                    write_json(old_path, ledger)
                    write_json(cache/'export.json', {'rows': records, 'source_errors': ledger['source_errors'], 'generated_at': ledger['updated_at']})
            plan = plan_updates(grid, records, title)
            write_json(cache/'plan.json', {key: value for key, value in plan.items() if key != 'records'})
            layout = ', '.join(f"{move['name']} after {move['after']}" for move in plan.get('column_moves', []))
            removals = ', '.join(plan.get('delete_columns', []))
            layout_note = (f'; remove columns: {removals}' if removals else '')
            layout_note += f'; layout move: {layout}' if layout else ''
            print(f"{'WRITE' if args.write else 'DRY RUN'} tab={title}: new {plan['inserted']}, changed {plan['changed']}; human columns preserved{layout_note}")
            if not args.write:
                return 2 if ledger['source_errors'] else 0
            properties = tabs[0] if tabs else client.ensure_tab(title)
            client.grow(properties, plan)
            receipt = client.publish(title, plan)
            from common.lib.run_ledger_style import apply_style
            receipt['style_changed'] = apply_style(client, title)
            receipt['requests'] = client.requests
            receipt.update(ok=True, at=run_ledger.utc_now(), tab=title)
            write_json(cache/'last_publish.json', receipt)
            write_json(cache/'last_publish_success.json', receipt)
            print(f"Verified {len(records)} runs by key; API calls: {client.requests}")
            return 2 if ledger['source_errors'] else 0
        except Exception as error:
            if args.write:
                write_json(cache/'last_publish.json', {'ok': False, 'at': run_ledger.utc_now(),
                           'error': type(error).__name__, 'message': str(error)[:300] if isinstance(error, RuntimeError) else '', 'tab': title})
            raise


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f'[Error] {error}', file=sys.stderr)
        raise SystemExit(1)
