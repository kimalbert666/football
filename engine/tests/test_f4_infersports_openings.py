from copy import deepcopy

import pytest

from f4_ah import instant, probability_1x2
from f4_infersports_openings import source_openings


@pytest.fixture
def archived():
    decision = '2026-11-21T14:45:00Z'
    kickoff = '2026-11-21T15:00:00Z'
    capture = '2026-11-21T14:44:01Z'
    url = 'https://api.infersports.dev/v1/events/evt_example/'
    metadata = {'bookmaker': 'crown', 'provider_event_id': 'evt_example',
                'provider_kickoff_at': kickoff, 'source': 'infersports-crown',
                'published_at': capture, 'captured_at': capture, 'url': url + 'odds',
                'content_sha256': '1' * 64}
    market = {**metadata, 'market': '90min_1x2', 'odds': [1.72, 3.4, 4.55]}
    opening = {'home_handicap': -0.5, 'odds': [1.93, 1.95],
               'published_at': '2026-11-19T12:05:20Z', 'captured_at': '2026-11-21T14:44:05Z'}
    lineage = {'bookmaker': 'crown', 'provider_event_id': 'evt_example', 'url': url + 'opening',
               'captured_at': opening['captured_at'], 'content_sha256': '2' * 64}
    quote = {**metadata, 'market': '90min_asian_handicap', 'home_handicap': -0.5, 'odds': [1.98, 1.90],
             'opening_lines': [opening], 'opening_source': lineage}
    row = {'horizon': 'T-15m', 'provider': 'espn', 'league': 'england-premier',
           'observed_at': decision, 'kickoff_at': kickoff, 'quote': quote, 'quote_1x2': market,
           'p_1x2': probability_1x2(market, instant(decision), 5)}
    return row, {'bookmaker_priority': ['crown'], 'max_capture_age_minutes': 5, 'windows': {'15': 5}}


def test_opening_reuses_frozen_same_handicap_with_its_own_response_digest(archived):
    row, config = archived
    assert source_openings(row, config) == {
        'bookmaker': 'crown', 'provider_event_id': 'evt_example', 'opening_line_count': 1,
        'same_handicap_as_t15': True, 'opening_response_sha256': '2' * 64}


def test_other_opening_line_remains_visible_without_comparing_water(archived):
    row, config = archived
    row['quote']['opening_lines'][0]['home_handicap'] = -0.75
    del row['quote']['opening_source']
    report = source_openings(row, config)
    assert report['opening_line_count'] == 1
    assert report['same_handicap_as_t15'] is False
    assert report['opening_response_sha256'] is None


def test_rejects_opening_captured_after_decision(archived):
    row, config = archived
    row['quote']['opening_lines'][0]['captured_at'] = '2026-11-21T14:46:00Z'
    with pytest.raises(ValueError, match='outside original decision time'):
        source_openings(row, config)


def test_rejects_wrong_event_or_wrong_endpoint_provenance(archived):
    row, config = archived
    wrong_market = deepcopy(row)
    wrong_market['quote_1x2']['provider_event_id'] = 'evt_other'
    with pytest.raises(ValueError, match='source pairing invalid'):
        source_openings(wrong_market, config)
    row['quote']['opening_source']['url'] = row['quote']['url']
    with pytest.raises(ValueError, match='response provenance invalid'):
        source_openings(row, config)


def test_rejects_duplicate_line_even_when_prices_match(archived):
    row, config = archived
    opening = row['quote']['opening_lines'][0]
    row['quote']['opening_lines'].append(opening.copy())
    with pytest.raises(ValueError, match='opening line duplicated'):
        source_openings(row, config)
