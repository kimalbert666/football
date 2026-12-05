"""Index already archived InferSports first-seen prices for offline research."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

from f4_ah import instant, load_observations, paired_rows, probability_1x2, read, stamp, validate_quote, write
from f4_ah_source import _valid_line, _valid_price


COVERAGE_PATH = 'data/f4/ah/infersports-opening-coverage.json'
HOST = 'api.infersports.dev'


def source_response(record, event, endpoint):
    url = urlsplit(record['url'])
    return (url.scheme == 'https' and url.netloc == HOST and not url.fragment
            and url.path == f'/v1/events/{event}/{endpoint}'
            and re.fullmatch(r'[a-f0-9]{64}', record['content_sha256']) is not None)


def source_openings(row, config):
    """Check frozen inputs and keep first-seen prices scoped to each line."""
    decision, kickoff = instant(row['observed_at']), instant(row['kickoff_at'])
    if (row.get('horizon') != 'T-15m' or row.get('provider') != 'espn'
            or row.get('league') != 'england-premier'
            or abs((kickoff - decision).total_seconds() / 60 - 15) > config['windows']['15']):
        raise ValueError('not an eligible T15 observation')
    quote = row['quote']
    book, event = quote['bookmaker'], quote['provider_event_id']
    source = f'infersports-{book}'
    if quote.get('source') != source:
        raise ValueError('T15 provider has no InferSports opening')
    validate_quote(quote, row, decision, config['max_capture_age_minutes'], config['bookmaker_priority'])
    if quote.get('opening_warning'):
        raise ValueError('reported opening unavailable')
    market = row['quote_1x2']
    probabilities = probability_1x2(market, decision, config['max_capture_age_minutes'], book)
    saved = row['p_1x2']
    if (market.get('source') != source or market.get('provider_event_id') != event
            or market.get('content_sha256') != quote['content_sha256']
            or not source_response(quote, event, 'odds') or not source_response(market, event, 'odds')
            or abs((kickoff - instant(quote['provider_kickoff_at'])).total_seconds()) > 60
            or quote['provider_kickoff_at'] != market.get('provider_kickoff_at')
            or probabilities is None or not isinstance(saved, list) or len(saved) != 3
            or any(not math.isclose(p, q, rel_tol=0, abs_tol=1e-12) for p, q in zip(probabilities, saved))):
        raise ValueError('current Asian handicap and 1X2 source pairing invalid')
    records = quote.get('opening_lines')
    if not isinstance(records, list) or not records:
        raise ValueError('no archived opening lines')
    lineage = quote.get('opening_source')
    captured = instant(quote['captured_at'])
    lines = set()
    for record in records:
        line = _valid_line(record['home_handicap'])
        opened, saved_at = instant(record['published_at']), instant(record['captured_at'])
        if line in lines or not opened <= min(saved_at, captured) or not saved_at <= decision < kickoff:
            raise ValueError('opening line duplicated or outside original decision time')
        if not isinstance(record['odds'], list) or len(record['odds']) != 2:
            raise ValueError('opening requires two decimal odds')
        for price in record['odds']:
            _valid_price(price)
        if lineage is not None and (lineage.get('provider_event_id') != event or lineage.get('bookmaker') != book
                                    or instant(lineage['captured_at']) != saved_at
                                    or not source_response(lineage, event, 'opening')):
            raise ValueError('opening response provenance invalid')
        lines.add(line)
    return {
        'bookmaker': book,
        'provider_event_id': event,
        'opening_line_count': len(lines),
        'same_handicap_as_t15': quote['home_handicap'] in lines,
        'opening_response_sha256': lineage['content_sha256'] if lineage else None,
    }


def run(root, now=None):
    now = now or datetime.now(timezone.utc)
    config = read(root / 'data/f4/config.json')['asian_handicap']
    experiment = config['experiment_id']
    observations = [row for row in load_observations(root) if row.get('experiment_id') == experiment]
    paired, pairing_issues = paired_rows(root, observations, now)
    records, rejected = [], Counter()
    for row in paired:
        try:
            opening = source_openings(row, config)
            observation_id = row['observation_id']
            if re.fullmatch(r'[a-f0-9]{64}', observation_id) is None:
                raise ValueError('missing archived observation identity')
        except ValueError as exc:
            rejected[str(exc)] += 1
            continue
        except (AttributeError, KeyError, TypeError, OverflowError):
            rejected['invalid archived observation fields'] += 1
            continue
        path = f"data/f4/ah/observations/{row['kickoff_at'][:10]}/{observation_id}.json"
        records.append({'match_id': row['match_id'], 'observation_path': path, **opening})
    report = {
        'version': 'f4-infersports-first-seen-v1',
        'evaluated_at': stamp(now),
        'experiment_id': experiment,
        'scope': 'provider_first_seen_prices_per_bookmaker_and_handicap_line',
        'paired_t15_matches': len(paired),
        'matches_with_opening': len(records),
        'same_handicap_matches': sum(row['same_handicap_as_t15'] for row in records),
        'opening_response_digest_matches': sum(bool(row['opening_response_sha256']) for row in records),
        'pairing_issues': pairing_issues,
        'rejected': dict(rejected),
        'records': records,
    }
    write(root / COVERAGE_PATH, report)
    print(json.dumps({k: report[k] for k in ('paired_t15_matches', 'matches_with_opening',
                                             'same_handicap_matches', 'opening_response_digest_matches')}))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[2])
    run(parser.parse_args().root)
