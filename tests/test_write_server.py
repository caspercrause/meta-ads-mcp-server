"""Offline write-server tests: a fake Graph API with GET + POST stands in for Meta.

Covers the full human-in-the-loop contract: preview diffs, unit conversion
(cents vs no-cent currencies), factor and cap guards, budget-type and CBO
blocks, end-date validation, token integrity and expiry, the password gate,
optimistic locking (stale rows), and post-write verification.
"""
import asyncio
import copy
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import pyotp
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import write_server  # noqa: E402
from facebook_client import FacebookAdsClient, FacebookAPIError  # noqa: E402
from fastmcp import Client  # noqa: E402

NOW = datetime.now(timezone.utc)
FUT = (NOW + timedelta(days=20)).strftime('%Y-%m-%dT23:00:00+0100')
FUT2 = (NOW + timedelta(days=40)).strftime('%Y-%m-%d')
PAST = (NOW - timedelta(days=5)).strftime('%Y-%m-%d')

ACCOUNTS = {
    '42': {'currency': 'CHF', 'timezone_name': 'Europe/Zurich'},
    '43': {'currency': 'JPY', 'timezone_name': 'Asia/Tokyo'},
}

ENTITIES = {
    # CBO campaign: lifetime budget + stop_time, one ad set without budget.
    '901': {'id': '901', 'name': 'CBO Lifetime', 'effective_status': 'ACTIVE',
            'lifetime_budget': '51500', 'stop_time': FUT,
            'start_time': '2026-10-01T00:00:00+0200', 'account_id': '42'},
    # Daily-budget campaign, no end date.
    '902': {'id': '902', 'name': 'Daily Camp', 'effective_status': 'ACTIVE',
            'daily_budget': '5000', 'account_id': '42'},
    # ABO campaign: no campaign-level budget, has an end date.
    '903': {'id': '903', 'name': 'ABO Camp', 'effective_status': 'ACTIVE',
            'stop_time': FUT, 'account_id': '42'},
    # Archived campaign.
    '904': {'id': '904', 'name': 'Old Camp', 'effective_status': 'ARCHIVED',
            'daily_budget': '1000', 'account_id': '42'},
    # JPY daily campaign (offset-1 currency).
    '921': {'id': '921', 'name': 'JP Camp', 'effective_status': 'ACTIVE',
            'daily_budget': '5000', 'account_id': '43'},
    # Ad set with its own daily budget (under ABO campaign 903).
    '911': {'id': '911', 'name': 'AS Daily', 'effective_status': 'ACTIVE',
            'daily_budget': '2500', 'account_id': '42', 'campaign_id': '903'},
    # Ad set under the CBO campaign: no own budget.
    '912': {'id': '912', 'name': 'AS CBO', 'effective_status': 'ACTIVE',
            'account_id': '42', 'campaign_id': '901'},
    # Ad set with lifetime budget and own end_time.
    '913': {'id': '913', 'name': 'AS Lifetime', 'effective_status': 'ACTIVE',
            'lifetime_budget': '80000', 'end_time': FUT,
            'start_time': '2026-10-01T00:00:00+0200',
            'account_id': '42', 'campaign_id': '903'},
    # ABO campaign holding the catalog (Dynamic Ads) ad sets below.
    '905': {'id': '905', 'name': 'Catalog Camp', 'effective_status': 'ACTIVE',
            'stop_time': FUT, 'account_id': '42'},
    # Catalog ad set promoting a product set the token CANNOT read.
    '914': {'id': '914', 'name': 'AS Catalog', 'effective_status': 'ACTIVE',
            'lifetime_budget': '60000', 'end_time': FUT,
            'start_time': '2026-10-01T00:00:00+0200',
            'account_id': '42', 'campaign_id': '905',
            'promoted_object': {'product_set_id': 'ps-missing',
                                'custom_event_type': 'PURCHASE'}},
    # Catalog ad set whose product set IS readable (entity exists below).
    '915': {'id': '915', 'name': 'AS Catalog OK', 'effective_status': 'ACTIVE',
            'daily_budget': '2500', 'end_time': FUT,
            'account_id': '42', 'campaign_id': '905',
            'promoted_object': {'product_set_id': 'ps-ok'}},
    'ps-ok': {'id': 'ps-ok', 'name': 'Readable product set'},
    # ---------------- enhancement opt-out fixtures (ads + creatives) ----
    # Flexible creative: several features ON including the legacy bundle.
    'cr-afs': {
        'id': 'cr-afs', 'name': 'AFS creative', 'account_id': '42',
        'object_story_spec': {'page_id': 'p1', 'instagram_user_id': 'ig1'},
        'asset_feed_spec': {
            'bodies': [{'text': 'b', 'adlabels': [{'id': 'L1', 'name': 'lab'}]}],
            'videos': [{'video_id': 'v1', 'thumbnail_url': 'https://t/1'}]},
        'url_tags': 'utm_source=Meta',
        'degrees_of_freedom_spec': {'creative_features_spec': {
            'inline_comment': {'enroll_status': 'OPT_IN'},
            'standard_enhancements': {'enroll_status': 'OPT_IN'},
            'video_uncrop': {'enroll_status': 'OPT_IN'},
            'enhance_cta': {'enroll_status': 'OPT_OUT'},
            'product_extensions': {
                'enroll_status': 'OPT_OUT',
                'customizations': {'pe_carousel': {'enroll_status': 'OPT_OUT'}}}}}},
    '801': {'id': '801', 'name': 'Ad AFS', 'effective_status': 'ACTIVE',
            'account_id': '42', 'adset_id': '911', 'campaign_id': '903',
            'creative_id': 'cr-afs'},
    # UI-created creative with NO spec at all (Meta defaults apply).
    'cr-plain': {
        'id': 'cr-plain', 'name': 'Plain creative', 'account_id': '42',
        'object_story_spec': {'page_id': 'p1',
                              'link_data': {'message': 'hi', 'link': 'https://x'}}},
    '802': {'id': '802', 'name': 'Ad Plain', 'effective_status': 'ACTIVE',
            'account_id': '42', 'adset_id': '911', 'campaign_id': '903',
            'creative_id': 'cr-plain'},
    # Catalog creative (refused).
    'cr-cat': {
        'id': 'cr-cat', 'name': 'Catalog creative', 'account_id': '42',
        'object_story_spec': {'page_id': 'p1'}, 'product_set_id': 'ps-ok',
        'degrees_of_freedom_spec': {'creative_features_spec': {
            'standard_enhancements_catalog': {'enroll_status': 'OPT_IN'}}}},
    '803': {'id': '803', 'name': 'Ad Catalog', 'effective_status': 'ACTIVE',
            'account_id': '42', 'adset_id': '915', 'campaign_id': '905',
            'creative_id': 'cr-cat'},
    # Creative with the legacy bundle explicitly OPT_OUT (hand-unticked
    # pre-v22) and empty-string url_tags; one feature still ON.
    'cr-legoff': {
        'id': 'cr-legoff', 'name': 'Legacy off creative', 'account_id': '42',
        'object_story_spec': {'page_id': 'p1',
                              'link_data': {'message': 'm', 'link': 'https://x'}},
        'url_tags': '',
        'degrees_of_freedom_spec': {'creative_features_spec': {
            'standard_enhancements': {'enroll_status': 'OPT_OUT'},
            'image_animation': {'enroll_status': 'OPT_IN'},
            'video_auto_crop': {'enroll_status': 'OPT_OUT'}}}},
    '805': {'id': '805', 'name': 'Ad LegacyOff', 'effective_status': 'ACTIVE',
            'account_id': '42', 'adset_id': '911', 'campaign_id': '903',
            'creative_id': 'cr-legoff'},
    # Existing-post creative (explicit object_story_id), no legacy bundle.
    'cr-post': {
        'id': 'cr-post', 'name': 'Post creative', 'account_id': '42',
        'object_story_id': 'p1_777', 'url_tags': 'utm_source=Meta',
        'degrees_of_freedom_spec': {'creative_features_spec': {
            'image_animation': {'enroll_status': 'OPT_IN'},
            'enhance_cta': {'enroll_status': 'OPT_OUT'}}}},
    '804': {'id': '804', 'name': 'Ad Post', 'effective_status': 'ACTIVE',
            'account_id': '42', 'adset_id': '911', 'campaign_id': '903',
            'creative_id': 'cr-post'},
    # ------------- targeting expansion fixtures (ad sets + campaigns) ----
    # Rich spec: AA on, mixed individual settings, an undocumented flag,
    # detailed targeting on, lookalike on / custom audience off, age_range.
    '908': {'id': '908', 'name': 'Expansion Camp', 'effective_status': 'ACTIVE',
            'account_id': '42'},
    '916': {'id': '916', 'name': 'AS Expansions', 'effective_status': 'ACTIVE',
            'daily_budget': '2500', 'account_id': '42', 'campaign_id': '908',
            'targeting': {
                'age_min': 18, 'age_max': 65, 'age_range': [25, 35],
                'geo_locations': {'countries': ['CH']},
                'locales': [6],
                'publisher_platforms': ['facebook', 'instagram'],
                'brand_safety_content_filter_levels': ['FEED_STANDARD'],
                'targeting_automation': {
                    'advantage_audience': 1,
                    'creative_audience_pairing': 0,
                    'individual_setting': {'age': 0, 'gender': 1, 'geo': 1}},
                'targeting_optimization': 'expansion_all',
                'targeting_relaxation_types': {'lookalike': 1,
                                               'custom_audience': 0}}},
    # Old ad set: no targeting_automation at all (advantage_audience UNSET).
    '917': {'id': '917', 'name': 'AS Unset', 'effective_status': 'ACTIVE',
            'daily_budget': '1000', 'account_id': '42', 'campaign_id': '908',
            'targeting': {'age_min': 25, 'age_max': 44,
                          'geo_locations': {'countries': ['CH']}}},
    # Reservation (reach & frequency) campaign and its ad set.
    '906': {'id': '906', 'name': 'RF Camp', 'effective_status': 'ACTIVE',
            'account_id': '42', 'buying_type': 'RESERVED'},
    '918': {'id': '918', 'name': 'AS Reserved', 'effective_status': 'ACTIVE',
            'daily_budget': '1000', 'account_id': '42', 'campaign_id': '906',
            'targeting': {'geo_locations': {'countries': ['CH']},
                          'targeting_automation': {'advantage_audience': 1}}},
    # HEF (special ad category) campaign and its ad set.
    '907': {'id': '907', 'name': 'Housing Camp', 'effective_status': 'ACTIVE',
            'account_id': '42', 'special_ad_categories': ['HOUSING']},
    '919': {'id': '919', 'name': 'AS Housing', 'effective_status': 'ACTIVE',
            'daily_budget': '1000', 'account_id': '42', 'campaign_id': '907',
            'targeting': {'geo_locations': {'countries': ['CH']},
                          'targeting_automation': {'advantage_audience': 1}}},
    # ------------- carousel (multi_share_optimized) fixtures -------------
    # link_data carousel, flag ABSENT (= ON, Meta default), enhancements
    # already partly opted out (must carry over to the copy).
    'cr-car': {
        'id': 'cr-car', 'name': 'Carousel creative', 'account_id': '42',
        'object_story_spec': {'page_id': 'p1', 'link_data': {
            'message': 'm', 'link': 'https://x',
            'child_attachments': [{'name': 's1', 'link': 'https://x/1'},
                                  {'name': 's2', 'link': 'https://x/2'},
                                  {'name': 's3', 'link': 'https://x/3'}]}},
        'url_tags': 'utm_source=Meta',
        'degrees_of_freedom_spec': {'creative_features_spec': {
            'inline_comment': {'enroll_status': 'OPT_OUT'},
            'image_animation': {'enroll_status': 'OPT_IN'}}}},
    '806': {'id': '806', 'name': 'Ad Carousel', 'effective_status': 'ACTIVE',
            'account_id': '42', 'adset_id': '911', 'campaign_id': '903',
            'creative_id': 'cr-car'},
    # 6-card carousel with the flag explicitly true (needs trimming first).
    'cr-car6': {
        'id': 'cr-car6', 'name': 'Six cards', 'account_id': '42',
        'object_story_spec': {'page_id': 'p1', 'link_data': {
            'message': 'm', 'link': 'https://x', 'multi_share_optimized': True,
            'child_attachments': [{'name': f's{i}', 'link': f'https://x/{i}'}
                                  for i in range(6)]}}},
    '807': {'id': '807', 'name': 'Ad SixCards', 'effective_status': 'ACTIVE',
            'account_id': '42', 'adset_id': '911', 'campaign_id': '903',
            'creative_id': 'cr-car6'},
    # Carousel already explicitly off.
    'cr-caroff': {
        'id': 'cr-caroff', 'name': 'Carousel off', 'account_id': '42',
        'object_story_spec': {'page_id': 'p1', 'link_data': {
            'message': 'm', 'link': 'https://x', 'multi_share_optimized': False,
            'child_attachments': [{'name': 's1', 'link': 'https://x/1'},
                                  {'name': 's2', 'link': 'https://x/2'}]}}},
    '808': {'id': '808', 'name': 'Ad CarouselOff', 'effective_status': 'ACTIVE',
            'account_id': '42', 'adset_id': '911', 'campaign_id': '903',
            'creative_id': 'cr-caroff'},
    # Carousel whose legacy enhancement bundle is still OPT_IN (blocked).
    'cr-carleg': {
        'id': 'cr-carleg', 'name': 'Carousel legacy', 'account_id': '42',
        'object_story_spec': {'page_id': 'p1', 'link_data': {
            'message': 'm', 'link': 'https://x',
            'child_attachments': [{'name': 's1', 'link': 'https://x/1'},
                                  {'name': 's2', 'link': 'https://x/2'}]}},
        'degrees_of_freedom_spec': {'creative_features_spec': {
            'standard_enhancements': {'enroll_status': 'OPT_IN'}}}},
    '809': {'id': '809', 'name': 'Ad CarouselLegacy', 'effective_status': 'ACTIVE',
            'account_id': '42', 'adset_id': '911', 'campaign_id': '903',
            'creative_id': 'cr-carleg'},
}


class FakeGraph:
    """Stands in for FacebookAdsClient._make_request with GET + POST support."""

    def __init__(self):
        self.entities = copy.deepcopy(ENTITIES)
        self.posts = []
        self.calls = []
        self.fail_post = None
        self.fail_get = {}  # object id -> error raised once on its next GET
        self.created_counter = 0
        self.assigned_pages = ['p1']   # pages the write system user can list
        self.strip_on_create = set()   # feature keys Meta "drops" on create
        self.flip_on_create = set()    # feature keys Meta flips to OPT_IN on create
        self.corrupt_create = False    # created copy comes back with wrong content
        self.ignore_ad_repoint = False  # POST succeeds but the ad keeps its creative
        self.strip_targeting_keys = set()  # keys Meta drops on a targeting write
        self.revert_aa_on_write = False    # Meta silently keeps advantage_audience on
        self.drift_targeting = None        # dict merged into targeting after a write

    def __call__(self, endpoint, params=None, method='GET', data=None, retries=True):
        params = dict(params or {})
        self.calls.append((endpoint, params, method))
        obj_id = endpoint.strip('/')
        if method == 'POST':
            if self.fail_post:
                err, self.fail_post = self.fail_post, None
                raise err
            self.posts.append((obj_id, dict(data or {})))
            if obj_id.endswith('/adcreatives'):
                self.created_counter += 1
                new_id = f'new{self.created_counter}'
                creative = {'id': new_id, 'account_id': obj_id.split('/')[0].removeprefix('act_')}
                for k, v in (data or {}).items():
                    if k in ('object_story_spec', 'asset_feed_spec',
                             'degrees_of_freedom_spec') and isinstance(v, str):
                        v = json.loads(v)
                    creative[k] = v
                spec = creative.get('degrees_of_freedom_spec') or {}
                feats = spec.get('creative_features_spec') or {}
                for k in self.strip_on_create:
                    feats.pop(k, None)
                for k in self.flip_on_create:
                    if k in feats:
                        feats[k] = {'enroll_status': 'OPT_IN'}
                if self.corrupt_create:
                    if creative.get('object_story_id'):
                        creative['object_story_id'] = 'CORRUPTED'
                    else:
                        creative['object_story_spec'] = {'page_id': 'CORRUPTED'}
                self.entities[new_id] = creative
                return {'id': new_id}
            entity = self.entities[obj_id]
            if 'creative' in (data or {}) and 'creative_id' in entity:
                # ad creative swap: {"creative": "{\"creative_id\": ...}"}
                if not self.ignore_ad_repoint:
                    entity['creative_id'] = json.loads(data['creative'])['creative_id']
                return {'success': True}
            for k, v in (data or {}).items():
                if k == 'targeting' and isinstance(v, str):
                    v = json.loads(v)
                entity[k] = v
            if 'targeting' in (data or {}):
                t = entity['targeting']
                for key in self.strip_targeting_keys:
                    t.pop(key, None)
                if self.revert_aa_on_write:
                    t.setdefault('targeting_automation', {})['advantage_audience'] = 1
                if self.drift_targeting:
                    t.update(self.drift_targeting)
            return {'success': True}
        if obj_id in self.fail_get:
            raise self.fail_get.pop(obj_id)
        if obj_id == 'me/assigned_pages':
            return {'data': [{'id': p} for p in self.assigned_pages]}
        if obj_id.startswith('act_'):
            return dict(ACCOUNTS[obj_id.removeprefix('act_')])
        if obj_id.endswith('/adsets'):
            cid = obj_id.split('/')[0]
            return {'data': [copy.deepcopy(e) for e in self.entities.values()
                             if e.get('campaign_id') == cid
                             and 'creative_id' not in e]}  # ads are not ad sets
        if obj_id not in self.entities:
            raise FacebookAPIError('Unsupported get request', code=803)
        entity = copy.deepcopy(self.entities[obj_id])
        fields = params.get('fields', '')
        if 'campaign{' in fields and entity.get('campaign_id'):
            parent = self.entities[entity['campaign_id']]
            entity['campaign'] = {k: parent[k] for k in
                                  ('id', 'daily_budget', 'lifetime_budget',
                                   'buying_type', 'special_ad_categories')
                                  if k in parent}
        if 'creative{' in fields and entity.get('creative_id'):
            entity['creative'] = copy.deepcopy(self.entities[entity['creative_id']])
        return entity


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv('FACEBOOK_ACCESS_TOKEN_W', 'test-token')
    monkeypatch.setenv('META_WRITE_PASSWORD', 'hunter2')
    monkeypatch.delenv('META_WRITE_TOTP_SECRET', raising=False)
    monkeypatch.delenv('META_WRITE_TOTP_SECRETS', raising=False)
    monkeypatch.setattr(write_server, 'AUTH_FAILURE_DELAY_SECONDS', 0)
    write_server._used_codes.clear()
    f = FakeGraph()
    c = FacebookAdsClient(access_token='test-token')
    c._make_request = f
    monkeypatch.setattr(write_server, '_client', c)
    return f


@pytest.fixture
def totp(fake, monkeypatch):
    """Switch the fake server to TOTP mode; returns the shared secret."""
    secret = pyotp.random_base32()
    monkeypatch.setenv('META_WRITE_TOTP_SECRET', secret)
    monkeypatch.delenv('META_WRITE_PASSWORD')
    return secret


def call(tool, **args):
    async def go():
        async with Client(write_server.mcp) as cl:
            return await cl.call_tool(tool, args, raise_on_error=False)
    return asyncio.run(go())


def text(res):
    return res.content[0].text


def preview(*changes, format='compact'):
    return text(call('meta_ads_preview_changes', changes=list(changes), format=format))


def tokens_of(out):
    """Pull change_token values out of compact preview output."""
    import csv as csv_mod
    import io
    lines = out.splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith('entity,'))
    rows = list(csv_mod.DictReader(io.StringIO('\n'.join(lines[start:]))))
    return {r['id'] + ':' + r['field']: r['change_token'] for r in rows}, rows


# ---------------------------------------------------------------- units

def test_to_minor_conversions():
    assert write_server._to_minor(515.5, 'CHF') == 51550
    assert write_server._to_minor(600, 'EUR') == 60000
    assert write_server._to_minor(1500, 'JPY') == 1500
    with pytest.raises(ValueError):
        write_server._to_minor(50.555, 'CHF')   # sub-cent
    with pytest.raises(ValueError):
        write_server._to_minor(1500.5, 'JPY')   # JPY has no decimals
    with pytest.raises(ValueError):
        write_server._to_minor(-5, 'CHF')
    with pytest.raises(ValueError):
        write_server._to_minor(0, 'CHF')
    with pytest.raises(ValueError):
        write_server._to_minor(float('inf'), 'CHF')


def test_write_client_requires_w_token(monkeypatch):
    """The write server never falls back to the read/generic token names."""
    monkeypatch.delenv('FACEBOOK_ACCESS_TOKEN_W', raising=False)
    monkeypatch.setenv('FACEBOOK_ACCESS_TOKEN', 'read-token')
    with pytest.raises(ValueError, match='FACEBOOK_ACCESS_TOKEN_W'):
        FacebookAdsClient(token_env_vars=('FACEBOOK_ACCESS_TOKEN_W',))


def test_api_error_surfaces_meta_user_message(monkeypatch):
    """Meta's error_user_title/_msg (e.g. the exact minimum budget) must
    reach the operator instead of a bare 'Invalid parameter'."""
    class FakeResp:
        ok = False
        status_code = 400
        text = 'x'
        def json(self):
            return {'error': {'message': 'Invalid parameter', 'code': 100,
                              'error_subcode': 1885650,
                              'error_user_title': 'Budget too low',
                              'error_user_msg': 'Your budget must be at least CHF189.70.'}}
    monkeypatch.setattr('facebook_client.requests.post', lambda *a, **k: FakeResp())
    c = FacebookAdsClient(access_token='t')
    with pytest.raises(FacebookAPIError) as ei:
        c.update_object('123', {'lifetime_budget': '10100'})
    assert 'Budget too low' in ei.value.message
    assert 'CHF189.70' in ei.value.message
    assert ei.value.code == 100


def test_env_num_validation(monkeypatch):
    assert write_server._env_num('X_UNSET_VAR', 5.0, 1.0) == 5.0
    for junk in ('0', '-3', 'abc', 'inf'):
        monkeypatch.setenv('X_VAR', junk)
        assert write_server._env_num('X_VAR', 5.0, 1.0) == 5.0
    monkeypatch.setenv('X_VAR', '2.5')
    assert write_server._env_num('X_VAR', 5.0, 1.0) == 2.5


# ---------------------------------------------------------------- preview

def test_preview_budget_ready_and_conversion(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '901',
                   'field': 'lifetime_budget', 'new_value': 600})
    toks, rows = tokens_of(out)
    assert 'ready=1' in out
    r = rows[0]
    assert r['current'] == '515.00' and r['proposed'] == '600.00'
    assert r['api_value'] == '60000' and r['currency'] == 'CHF'
    assert r['result'] == 'ready' and toks['901:lifetime_budget']
    assert fake.posts == []  # preview never writes


def test_preview_blocks_tenfold_then_override(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '902',
                   'field': 'daily_budget', 'new_value': 500})  # 50 -> 500
    assert 'blocked=1' in out and 'override=true' in out
    _, rows = tokens_of(out)
    assert rows[0]['change_token'] == ''
    out = preview({'entity_type': 'campaign', 'entity_id': '902',
                   'field': 'daily_budget', 'new_value': 500, 'override': True})
    assert 'ready=1' in out and 'override accepted' in out


def test_preview_budget_type_mismatch_blocked(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '901',
                   'field': 'daily_budget', 'new_value': 100})
    assert 'blocked=1' in out
    assert 'lifetime budget' in out and 'pacing model' in out


def test_preview_cbo_adset_points_to_campaign(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '912',
                   'field': 'daily_budget', 'new_value': 100})
    assert 'blocked=1' in out
    assert '901' in out and 'campaign' in out


def test_preview_abo_campaign_points_to_adsets(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '903',
                   'field': 'daily_budget', 'new_value': 100})
    assert 'blocked=1' in out and 'ad sets' in out


def test_preview_jpy_offset_one(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '921',
                   'field': 'daily_budget', 'new_value': 6000})
    _, rows = tokens_of(out)
    assert rows[0]['api_value'] == '6000'  # NOT multiplied by 100
    assert rows[0]['current'] == '5000'
    out = preview({'entity_type': 'campaign', 'entity_id': '921',
                   'field': 'daily_budget', 'new_value': 1500.5})
    assert 'blocked=1' in out and 'decimal' in out


def test_preview_end_date_never_added_where_none_exists(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '902',
                   'field': 'end_date', 'new_value': FUT2})
    assert 'blocked=1' in out and 'does not add one' in out


def test_preview_end_date_past_blocked(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '901',
                   'field': 'end_date', 'new_value': PAST})
    assert 'blocked=1' in out and 'past' in out


def test_preview_end_date_extends_with_warnings(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '913',
                   'field': 'end_date', 'new_value': FUT2})
    toks, rows = tokens_of(out)
    r = rows[0]
    assert r['result'] == 'ready' and toks['913:end_date']
    assert 're-paces' in r['warnings']          # lifetime budget warning
    assert r['api_value'].startswith(FUT2)      # account-tz ISO value
    assert '+' in r['api_value']                # carries a UTC offset


def test_preview_campaign_end_date_warns_adset_end_times(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '903',
                   'field': 'end_date', 'new_value': FUT2})
    _, rows = tokens_of(out)
    assert 'own end_time' in rows[0]['warnings']


def test_preview_archived_blocked(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '904',
                   'field': 'daily_budget', 'new_value': 20})
    assert 'blocked=1' in out and 'ARCHIVED' in out


def test_preview_no_change(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '901',
                   'field': 'lifetime_budget', 'new_value': 515})
    assert 'no_change=1' in out and 'ready=0' in out


def test_preview_unknown_entity_blocked(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '999',
                   'field': 'daily_budget', 'new_value': 20})
    assert 'blocked=1' in out


def test_preview_duplicate_rejected(fake):
    res = call('meta_ads_preview_changes', changes=[
        {'entity_type': 'campaign', 'entity_id': '902',
         'field': 'daily_budget', 'new_value': 60},
        {'entity_type': 'campaign', 'entity_id': '902',
         'field': 'daily_budget', 'new_value': 70},
    ])
    assert res.is_error and 'duplicate' in text(res)


def test_preview_batch_cap(fake):
    changes = [{'entity_type': 'campaign', 'entity_id': str(i),
                'field': 'daily_budget', 'new_value': 10} for i in range(51)]
    res = call('meta_ads_preview_changes', changes=changes)
    assert res.is_error and 'capped at 50' in text(res)


def test_preview_guard_scale_for_offset_one_currency(fake):
    """JPY 2,000,000/day is a normal budget, not a typo: unit guards scale
    x100 for offset-1 currencies, so with override this must pass."""
    out = preview({'entity_type': 'campaign', 'entity_id': '921',
                   'field': 'daily_budget', 'new_value': 2_000_000,
                   'override': True})
    assert 'ready=1' in out
    _, rows = tokens_of(out)
    assert rows[0]['api_value'] == '2000000'


def test_preview_without_password_is_dry_run(fake, monkeypatch):
    monkeypatch.delenv('META_WRITE_PASSWORD')
    out = preview({'entity_type': 'campaign', 'entity_id': '901',
                   'field': 'lifetime_budget', 'new_value': 600})
    assert 'ready=1' in out and 'dry run' in out
    _, rows = tokens_of(out)
    assert rows[0]['change_token'] == ''


def test_preview_campaign_end_blocked_when_all_adsets_have_ends(fake):
    """With EVERY ad set carrying its own end_time the campaign's stop_time
    is derived and a direct write is a verified no-op, so the preview blocks
    and redirects to the ad set ids. The earliest end is computed by instant,
    not string order: +0200 02:30 is earlier than +0100 02:00."""
    fake.entities['911']['end_time'] = '2026-12-20T02:30:00+0200'
    fake.entities['913']['end_time'] = '2026-12-20T02:00:00+0100'
    out = preview({'entity_type': 'campaign', 'entity_id': '903',
                   'field': 'end_date', 'new_value': FUT2})
    _, rows = tokens_of(out)
    assert 'blocked=1' in out
    result = rows[0]['result']
    assert 'earliest 2026-12-20T02:30' in result
    assert '911' in result and '913' in result    # redirect names the ad sets
    assert rows[0]['change_token'] == ''


def test_preview_advisory_adset_check_never_blocks(fake):
    """A broken ad set end_time (naive vs aware mix breaks sorting) degrades
    to a warning; the campaign end-date change itself stays ready."""
    fake.entities['911']['end_time'] = '2026-12-20T02:00:00'       # naive
    fake.entities['913']['end_time'] = '2026-12-20T02:00:00+0100'  # aware
    out = preview({'entity_type': 'campaign', 'entity_id': '903',
                   'field': 'end_date', 'new_value': FUT2})
    assert 'ready=1' in out


def test_preview_unparseable_existing_end_blocked(fake):
    fake.entities['901']['stop_time'] = 'not-a-date'
    out = preview({'entity_type': 'campaign', 'entity_id': '901',
                   'field': 'end_date', 'new_value': FUT2})
    assert 'blocked=1' in out and 'could not parse' in out


def test_preview_hard_ceiling_even_with_override(fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '902',
                   'field': 'daily_budget', 'new_value': 2_000_000,
                   'override': True})
    assert 'blocked=1' in out and 'hard ceiling' in out


# ---------------------------------------------------------------- apply

def apply(tokens, approval='hunter2'):
    return call('meta_ads_apply_changes', change_tokens=tokens,
                approval_code=approval)


def test_apply_without_configured_secret(fake, monkeypatch):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    monkeypatch.delenv('META_WRITE_PASSWORD')
    res = apply(list(toks.values()), approval='anything')
    assert res.is_error and 'disabled' in text(res)
    assert fake.posts == []


def test_apply_wrong_password(fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    res = apply(list(toks.values()), approval='wrong')
    assert res.is_error and 'incorrect write password' in text(res)
    assert fake.posts == []


# ---------------------------------------------------------------- TOTP

def test_totp_apply_happy_path(totp, fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    out = text(apply(list(toks.values()), approval=pyotp.TOTP(totp).now()))
    assert 'applied=1' in out
    assert fake.entities['901']['lifetime_budget'] == '60000'


def test_totp_code_is_single_use(totp, fake):
    code = pyotp.TOTP(totp).now()
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    assert 'applied=1' in text(apply(list(toks.values()), approval=code))
    toks2, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '902',
                                  'field': 'daily_budget', 'new_value': 60}))
    res = apply(list(toks2.values()), approval=code)
    assert res.is_error and 'already used' in text(res)
    assert fake.entities['902']['daily_budget'] == '5000'  # untouched


def test_totp_invalid_code(totp, fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    res = apply(list(toks.values()), approval='12345')
    assert res.is_error and 'invalid one-time code' in text(res)
    assert fake.posts == []


def test_totp_multi_operator_attribution(fake, monkeypatch):
    s1, s2 = pyotp.random_base32(), pyotp.random_base32()
    monkeypatch.delenv('META_WRITE_PASSWORD')
    monkeypatch.setenv('META_WRITE_TOTP_SECRETS', f'alice:{s1}, bob:{s2}')
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    out = text(apply(list(toks.values()), approval=pyotp.TOTP(s2).now()))
    assert 'applied=1' in out and 'approved_by=bob' in out


def test_totp_multi_operator_replay_rejected(fake, monkeypatch):
    s1 = pyotp.random_base32()
    monkeypatch.delenv('META_WRITE_PASSWORD')
    monkeypatch.setenv('META_WRITE_TOTP_SECRETS', f'alice:{s1}')
    code = pyotp.TOTP(s1).now()
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    assert 'approved_by=alice' in text(apply(list(toks.values()), approval=code))
    toks2, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '902',
                                  'field': 'daily_budget', 'new_value': 60}))
    res = apply(list(toks2.values()), approval=code)
    assert res.is_error and 'already used' in text(res)


def test_totp_code_survives_rejected_batch(totp, fake):
    """Batch validation happens before auth, so a bad call never burns the
    operator's single-use code."""
    code = pyotp.TOTP(totp).now()
    res = apply([], approval=code)
    assert res.is_error and 'at least one token' in text(res)
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    assert 'applied=1' in text(apply(list(toks.values()), approval=code))


def test_preview_note_names_code_in_totp_mode(totp, fake):
    out = preview({'entity_type': 'campaign', 'entity_id': '901',
                   'field': 'lifetime_budget', 'new_value': 600})
    assert 'one-time code' in out and 'write password' not in out


def test_audit_logger_emits_info():
    import logging
    assert write_server.logger.handlers
    assert write_server.logger.level <= logging.INFO


def test_totp_misconfigured_secret_names_the_problem(fake, monkeypatch):
    """Pairs pasted into the SINGLE-secret var (the real-world mistake) must
    say 'misconfigured', not 'invalid one-time code'."""
    monkeypatch.delenv('META_WRITE_PASSWORD')
    monkeypatch.setenv('META_WRITE_TOTP_SECRET', 'alice:LOWER,bob:case')
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    res = apply(list(toks.values()), approval='123456')
    assert res.is_error and 'misconfigured' in text(res)
    assert 'META_WRITE_TOTP_SECRETS' in text(res)


def test_totp_rejects_static_password(totp, fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    res = apply(list(toks.values()), approval='hunter2')
    assert res.is_error and 'invalid one-time code' in text(res)
    assert fake.posts == []


def test_apply_happy_path_budget(fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    out = text(apply(list(toks.values())))
    assert 'applied=1' in out
    assert fake.posts == [('901', {'lifetime_budget': '60000'})]
    assert fake.entities['901']['lifetime_budget'] == '60000'
    lines = out.splitlines()
    assert any('515.00' in l and '600.00' in l for l in lines)


def test_apply_end_date_params(fake):
    toks, _ = tokens_of(preview(
        {'entity_type': 'adset', 'entity_id': '913',
         'field': 'end_date', 'new_value': FUT2},
        {'entity_type': 'campaign', 'entity_id': '901',
         'field': 'end_date', 'new_value': FUT2},
    ))
    out = text(apply([toks['913:end_date'], toks['901:end_date']]))
    assert 'applied=2' in out
    posted = dict(fake.posts)
    assert 'end_time' in posted['913'] and 'stop_time' in posted['901']
    assert posted['913']['end_time'].startswith(FUT2)


def test_apply_stale_row_refused(fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    fake.entities['901']['lifetime_budget'] = '52000'  # someone changed it
    out = text(apply(list(toks.values())))
    assert 'stale=1' in out and 're-run' in out
    assert fake.posts == []


def test_apply_already_applied_noop(fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    fake.entities['901']['lifetime_budget'] = '60000'
    out = text(apply(list(toks.values())))
    assert 'already_applied=1' in out
    assert fake.posts == []


def test_apply_idempotent_double_run(fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    assert 'applied=1' in text(apply(list(toks.values())))
    out = text(apply(list(toks.values())))
    assert 'already_applied=1' in out
    assert len(fake.posts) == 1  # only the first run wrote


def test_apply_tampered_token(fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    tok = list(toks.values())[0]
    bad = ('A' if tok[0] != 'A' else 'B') + tok[1:]
    out = text(apply([bad]))
    assert 'invalid=1' in out and fake.posts == []


def test_apply_expired_token(fake, monkeypatch):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    monkeypatch.setattr(write_server, 'TOKEN_TTL_SECONDS', -1)
    out = text(apply(list(toks.values())))
    assert 'invalid=1' in out and 'expired' in out and fake.posts == []


def test_apply_partial_failure_is_independent(fake):
    toks, _ = tokens_of(preview(
        {'entity_type': 'campaign', 'entity_id': '901',
         'field': 'lifetime_budget', 'new_value': 600},
        {'entity_type': 'campaign', 'entity_id': '902',
         'field': 'daily_budget', 'new_value': 60},
    ))
    fake.entities['901']['lifetime_budget'] = '52000'  # first goes stale
    out = text(apply([toks['901:lifetime_budget'], toks['902:daily_budget']]))
    assert 'stale=1' in out and 'applied=1' in out
    assert fake.entities['902']['daily_budget'] == '6000'


def test_apply_meta_error_mapped(fake):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '902',
                                 'field': 'daily_budget', 'new_value': 60}))
    fake.fail_post = FacebookAPIError('Invalid parameter', code=100)
    out = text(apply(list(toks.values())))
    assert 'error=1' in out and 'code 100' in out
    assert fake.entities['902']['daily_budget'] == '5000'  # unchanged


def test_apply_row_isolation_on_malformed_payload(fake):
    """A validly signed token with a broken payload becomes an error row and
    never aborts the rest of the batch."""
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '902',
                                 'field': 'daily_budget', 'new_value': 60}))
    bad = write_server._make_token({'v': 1, 't': 'campaign', 'id': '902',
                                    'f': 'daily_budget', 'old': '5000',
                                    'cur': 'CHF', 'iat': int(time.time())})
    out = text(apply([bad] + list(toks.values())))
    assert 'error=1' in out and 'applied=1' in out
    assert fake.entities['902']['daily_budget'] == '6000'


def test_apply_adset_reread_is_lean(fake):
    """Apply re-reads never carry the nested campaign expansion."""
    toks, _ = tokens_of(preview({'entity_type': 'adset', 'entity_id': '911',
                                 'field': 'daily_budget', 'new_value': 30}))
    fake.calls.clear()
    out = text(apply(list(toks.values())))
    assert 'applied=1' in out
    adset_gets = [p for ep, p, m in fake.calls if ep == '/911' and m == 'GET']
    assert adset_gets
    assert all('campaign{' not in p.get('fields', '') for p in adset_gets)


def test_apply_verification_reads_back(fake):
    """Every applied row is re-read: 2 GETs + 1 POST per entity minimum."""
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '902',
                                 'field': 'daily_budget', 'new_value': 60}))
    fake.posts.clear()
    out = text(apply(list(toks.values())))
    assert 'applied=1' in out and len(fake.posts) == 1

# ------------------------------------------------------- catalog product sets

def test_preview_warns_on_unreadable_product_set(fake):
    """Meta revalidates promoted_object on every ad set update, so an
    unreadable product set means apply will fail; preview must say so."""
    out = preview({'entity_type': 'adset', 'entity_id': '914',
                   'field': 'end_date', 'new_value': FUT2})
    toks, rows = tokens_of(out)
    assert toks.get('914:end_date')  # warning only - a token is still issued
    warn = rows[0]['warnings'] or ''
    assert 'product set ps-missing' in warn and 'Business Settings' in warn
    # The note must shout before the operator burns a one-time code.
    assert 'CAUTION: 1 ready row(s)' in out and 'FAIL at apply' in out
    # The check depends on the expanded field list actually requesting
    # promoted_object (the fake returns every field regardless).
    gets = [p for ep, p, m in fake.calls if ep == '/914' and m == 'GET']
    assert any('promoted_object' in p.get('fields', '') for p in gets)


def test_preview_transient_product_set_error_stays_advisory(fake):
    """A rate-limited probe must not claim a catalog-access problem."""
    fake.fail_get['ps-missing'] = FacebookAPIError('too many calls', code=17)
    out = preview({'entity_type': 'adset', 'entity_id': '914',
                   'field': 'end_date', 'new_value': FUT2})
    _, rows = tokens_of(out)
    warn = rows[0]['warnings'] or ''
    assert 'could not check product set ps-missing' in warn
    assert 'Business Settings' not in warn and 'CAUTION' not in out


def test_preview_product_set_check_cached_per_batch(fake):
    out = preview(
        {'entity_type': 'adset', 'entity_id': '914',
         'field': 'end_date', 'new_value': FUT2},
        {'entity_type': 'adset', 'entity_id': '914',
         'field': 'lifetime_budget', 'new_value': 700})
    _, rows = tokens_of(out)
    assert all('product set ps-missing' in (r['warnings'] or '') for r in rows)
    assert len([c for c in fake.calls if c[0] == '/ps-missing']) == 1


def test_preview_quiet_when_product_set_readable(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '915',
                   'field': 'end_date', 'new_value': FUT2})
    _, rows = tokens_of(out)
    assert 'product set' not in (rows[0]['warnings'] or '')
    assert 'CAUTION' not in out


def test_preview_skips_product_set_lookup_without_promoted_object(fake):
    preview({'entity_type': 'adset', 'entity_id': '911',
             'field': 'daily_budget', 'new_value': 30})
    assert all(not c[0].lstrip('/').startswith('ps-') for c in fake.calls)


def test_apply_product_set_error_maps_to_catalog_guidance(fake):
    toks, _ = tokens_of(preview({'entity_type': 'adset', 'entity_id': '914',
                                 'field': 'end_date', 'new_value': FUT2}))
    fake.fail_post = FacebookAPIError(
        'Invalid parameter - Your product set is invalid: Your product set '
        'cannot be loaded.', code=100)
    out = text(apply(list(toks.values())))
    assert 'error=1' in out
    assert 'catalog' in out and 'Business Settings' in out
    assert 'filter operator' not in out

# ---------------------------------------------------------------- audit logs

class _LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def _capture():
    handler = _LogCapture()
    write_server.logger.addHandler(handler)
    return handler


def test_apply_logs_carry_audit_context(fake):
    """Applied rows log entity name, account, human-readable values and a
    batch id that the output header echoes, so a conversation and the
    deployment logs can always be tied together."""
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '901',
                                 'field': 'lifetime_budget', 'new_value': 600}))
    handler = _capture()
    try:
        out = text(apply(list(toks.values())))
    finally:
        write_server.logger.removeHandler(handler)
    joined = '\n'.join(handler.lines)
    assert '"CBO Lifetime"' in joined and 'act=42' in joined
    assert 'CHF 515.00 -> 600.00 (raw 51500 -> 60000)' in joined
    assert 'approved_by=password' in joined
    batch_id = re.search(r'batch=([0-9a-f]{8})', out).group(1)
    assert f'batch={batch_id}' in joined
    assert any(line.startswith(f'batch={batch_id} done') for line in handler.lines)


def test_preview_logs_summary_line(fake):
    handler = _capture()
    try:
        preview({'entity_type': 'campaign', 'entity_id': '901',
                 'field': 'lifetime_budget', 'new_value': 600})
    finally:
        write_server.logger.removeHandler(handler)
    assert any(line.startswith('preview n=1 ready=1 blocked=0 no_change=0')
               and 'accounts=42' in line for line in handler.lines)


def test_mcp_library_loggers_quieted():
    """The MCP plumbing must not bury the audit trail at INFO."""
    assert logging.getLogger('mcp').level >= logging.WARNING


# ---------------------------------------------------------------- totp window

def test_totp_leeway_accepts_previous_step_code(fake, totp):
    """A code stays valid ~60-90s after it appears: slow claude.ai round
    trips (human types, model composes, client confirms) must not expire it."""
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '902',
                                 'field': 'daily_budget', 'new_value': 60}))
    aged = pyotp.TOTP(totp).at(time.time() - 60)     # two 30s steps old
    assert 'applied=1' in text(apply(list(toks.values()), approval=aged))


def test_totp_rejects_three_step_old_code(fake, totp):
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '902',
                                 'field': 'daily_budget', 'new_value': 60}))
    ancient = pyotp.TOTP(totp).at(time.time() - 90)  # three steps: too old
    res = apply(list(toks.values()), approval=ancient)
    assert res.is_error and 'invalid one-time code' in text(res)


# ------------------------------------------- Advantage+ enhancement opt-outs

def _created_creatives(fake):
    return [(ep, data) for ep, data in fake.posts if ep.endswith('/adcreatives')]


def test_preview_enh_all_on_expands_legacy_bundle(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '801',
                   'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    toks, rows = tokens_of(out)
    r = rows[0]
    assert r['result'] == 'ready' and toks['801:enhancements_off']
    assert 'inline_comment' in r['current'] and 'standard_enhancements' in r['current']
    # The legacy bundle is never written; its sub-features are flipped instead.
    assert 'standard_enhancements' not in r['proposed']
    for sub in ('image_templates', 'image_touchups', 'text_optimizations',
                'video_auto_crop'):
        assert sub in r['proposed']
    assert 'inline_comment' in r['proposed'] and 'video_uncrop' in r['proposed']
    assert '"enroll_status":"OPT_OUT"' in r['api_value'].replace(' ', '')
    assert 're-review' in r['warnings'] and 'learning' in r['warnings']
    assert fake.posts == []  # preview never writes


def test_preview_enh_explicit_keys_including_unset(fake):
    """Naming a feature that is absent from the spec adds an explicit OPT_OUT
    (absence means Meta defaults apply, which can be ON)."""
    out = preview({'entity_type': 'ad', 'entity_id': '804',
                   'field': 'enhancements_off',
                   'new_value': ['image_animation', 'cv_transformation']})
    _, rows = tokens_of(out)
    r = rows[0]
    assert r['result'] == 'ready'
    assert 'image_animation' in r['proposed']
    assert 'cv_transformation' in r['proposed']


def test_preview_enh_legacy_on_but_not_targeted_blocked(fake):
    """Partial opt-outs on a creative with the legacy bundle ON are refused:
    the bundle cannot be carried onto a copy, so the swap would silently
    change more than the operator asked for."""
    out = preview({'entity_type': 'ad', 'entity_id': '801',
                   'field': 'enhancements_off', 'new_value': ['video_uncrop']})
    assert 'blocked=1' in out and 'standard_enhancements' in out
    _, rows = tokens_of(out)
    assert rows[0]['change_token'] == ''


def test_preview_enh_already_off_no_change(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '804',
                   'field': 'enhancements_off', 'new_value': ['enhance_cta']})
    assert 'no_change=1' in out and 'ready=0' in out


def test_preview_enh_unset_spec(fake):
    """ALL_ON has nothing explicit to flip on a spec-less creative and is
    blocked with guidance; an explicit list still works (adds OPT_OUTs)."""
    out = preview({'entity_type': 'ad', 'entity_id': '802',
                   'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out and 'no enhancement spec' in out
    out = preview({'entity_type': 'ad', 'entity_id': '802',
                   'field': 'enhancements_off',
                   'new_value': ['inline_comment', 'enhance_cta']})
    toks, rows = tokens_of(out)
    assert rows[0]['result'] == 'ready'
    assert rows[0]['current'] == '(spec unset)'
    assert toks['802:enhancements_off']


def test_preview_enh_catalog_creative_blocked(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '803',
                   'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out and 'catalog' in out


def test_preview_enh_field_entity_pairing(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '801',
                   'field': 'daily_budget', 'new_value': 50})
    assert 'blocked=1' in out and 'pairs only' in out
    out = preview({'entity_type': 'adset', 'entity_id': '911',
                   'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out and 'pairs only' in out
    assert fake.posts == []


def test_preview_enh_invalid_keys_blocked(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '804',
                   'field': 'enhancements_off', 'new_value': ['Bad-Key!']})
    assert 'blocked=1' in out and 'not valid feature names' in out
    out = preview({'entity_type': 'ad', 'entity_id': '804',
                   'field': 'enhancements_off', 'new_value': 42})
    assert 'blocked=1' in out


def test_preview_enh_archived_ad_blocked(fake):
    fake.entities['804']['effective_status'] = 'ARCHIVED'
    out = preview({'entity_type': 'ad', 'entity_id': '804',
                   'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out and 'ARCHIVED' in out


def test_apply_enh_post_creative_happy_path(fake):
    """object_story_id creatives: the copy references the SAME post, carries
    url_tags, drops nothing else, and the ad is switched and verified."""
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    out = text(apply(list(toks.values())))
    assert 'applied=1' in out
    (ep, data), = _created_creatives(fake)
    assert ep == 'act_42/adcreatives'
    assert data['object_story_id'] == 'p1_777'
    assert 'object_story_spec' not in data
    assert data['url_tags'] == 'utm_source=Meta'
    spec = json.loads(data['degrees_of_freedom_spec'])['creative_features_spec']
    assert spec['image_animation'] == {'enroll_status': 'OPT_OUT'}
    assert spec['enhance_cta'] == {'enroll_status': 'OPT_OUT'}  # untouched, carried
    assert 'standard_enhancements' not in spec
    assert fake.entities['804']['creative_id'] == 'new1'
    assert 'creative cr-post -> new1' in out


def test_apply_enh_afs_happy_path_carries_specs_verbatim(fake):
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '801',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    out = text(apply(list(toks.values())))
    assert 'applied=1' in out
    (_, data), = _created_creatives(fake)
    assert json.loads(data['object_story_spec']) == \
        ENTITIES['cr-afs']['object_story_spec']
    assert json.loads(data['asset_feed_spec']) == ENTITIES['cr-afs']['asset_feed_spec']
    assert data['url_tags'] == 'utm_source=Meta'
    spec = json.loads(data['degrees_of_freedom_spec'])['creative_features_spec']
    assert 'standard_enhancements' not in spec  # unsendable since v22
    assert spec['inline_comment'] == {'enroll_status': 'OPT_OUT'}
    assert spec['video_uncrop'] == {'enroll_status': 'OPT_OUT'}
    # untouched explicit OPT_OUT entries are preserved byte-for-byte
    assert spec['product_extensions'] == \
        ENTITIES['cr-afs']['degrees_of_freedom_spec']['creative_features_spec']['product_extensions']
    assert fake.entities['801']['creative_id'] == 'new1'


def test_apply_enh_copy_mismatch_leaves_ad_untouched(fake):
    """If the created copy does not read back identical to the original,
    the ad must NOT be switched and the orphan copy must be discarded."""
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '801',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    fake.corrupt_create = True
    out = text(apply(list(toks.values())))
    assert 'copy_mismatch=1' in out and 'NOT switched' in out
    assert fake.entities['801']['creative_id'] == 'cr-afs'  # untouched
    assert fake.entities['new1'].get('status') == 'DELETED'  # orphan discarded
    repoints = [(ep, d) for ep, d in fake.posts if ep == '801']
    assert repoints == []


def test_apply_enh_stale_on_spec_drift(fake):
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    fake.entities['cr-post']['degrees_of_freedom_spec'][
        'creative_features_spec']['video_uncrop'] = {'enroll_status': 'OPT_IN'}
    out = text(apply(list(toks.values())))
    assert 'stale=1' in out
    assert _created_creatives(fake) == []
    assert fake.entities['804']['creative_id'] == 'cr-post'


def test_apply_enh_stale_on_creative_swap(fake):
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    fake.entities['804']['creative_id'] = 'cr-plain'  # someone swapped it
    out = text(apply(list(toks.values())))
    assert 'stale=1' in out
    assert _created_creatives(fake) == []


def test_apply_enh_already_applied(fake):
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    fake.entities['cr-post']['degrees_of_freedom_spec'][
        'creative_features_spec']['image_animation'] = {'enroll_status': 'OPT_OUT'}
    out = text(apply(list(toks.values())))
    assert 'already_applied=1' in out
    assert _created_creatives(fake) == []


def test_apply_enh_idempotent_double_run(fake):
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    assert 'applied=1' in text(apply(list(toks.values())))
    out = text(apply(list(toks.values())))
    assert 'already_applied=1' in out
    assert len(_created_creatives(fake)) == 1  # only the first run created a copy


def test_apply_enh_verify_failed_when_meta_ignores_swap(fake):
    """Mirrors the stop_time lesson: Meta can answer success:true and change
    nothing, so only the post-write read decides."""
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    fake.ignore_ad_repoint = True
    out = text(apply(list(toks.values())))
    assert 'verify_failed=1' in out
    assert fake.entities['804']['creative_id'] == 'cr-post'


def test_apply_enh_silently_dropped_feature_is_reported(fake):
    """Meta drops OPT_OUT entries it deems inapplicable; the row still
    applies but the output must say which features came back unset."""
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': ['image_animation', 'cv_transformation']}))
    fake.strip_on_create = {'cv_transformation'}
    out = text(apply(list(toks.values())))
    assert 'applied=1' in out
    assert 'cv_transformation' in out and 'came back unset' in out
    assert fake.entities['804']['creative_id'] == 'new1'


def test_apply_enh_mixed_batch_with_budget(fake):
    toks, _ = tokens_of(preview(
        {'entity_type': 'campaign', 'entity_id': '901',
         'field': 'lifetime_budget', 'new_value': 600},
        {'entity_type': 'ad', 'entity_id': '804',
         'field': 'enhancements_off', 'new_value': 'ALL_ON'},
    ))
    out = text(apply(list(toks.values())))
    assert 'applied=2' in out
    assert fake.entities['901']['lifetime_budget'] == '60000'
    assert fake.entities['804']['creative_id'] == 'new1'


def test_apply_enh_log_carries_audit_context(fake):
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    handler = _capture()
    try:
        out = text(apply(list(toks.values())))
    finally:
        write_server.logger.removeHandler(handler)
    joined = '\n'.join(handler.lines)
    assert '"Ad Post"' in joined and 'act=42' in joined
    assert 'enhancements_off: image_animation OPT_OUT' in joined
    assert 'creative cr-post -> new1' in joined
    assert 'approved_by=password' in joined
    batch_id = re.search(r'batch=([0-9a-f]{8})', out).group(1)
    assert f'batch={batch_id}' in joined


def test_apply_enh_preserves_legacy_bundle_opt_out(fake):
    """An explicit standard_enhancements OPT_OUT cannot ride onto the copy
    (the key is unsendable), so it must be preserved as explicit sub-feature
    opt-outs - otherwise the swap would silently re-enable enhancements."""
    out = preview({'entity_type': 'ad', 'entity_id': '805',
                   'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    toks, rows = tokens_of(out)
    assert rows[0]['result'] == 'ready'
    assert 'preserves that as explicit sub-feature opt-outs' in rows[0]['warnings']
    out = text(apply(list(toks.values())))
    assert 'applied=1' in out
    (_, data), = _created_creatives(fake)
    spec = json.loads(data['degrees_of_freedom_spec'])['creative_features_spec']
    assert 'standard_enhancements' not in spec
    for sub in write_server.LEGACY_BUNDLE_SUBFEATURES:
        assert spec[sub] == {'enroll_status': 'OPT_OUT'}
    assert spec['image_animation'] == {'enroll_status': 'OPT_OUT'}  # the flip
    # empty-string url_tags on the original must not fail the content diff
    assert 'url_tags' not in data
    assert fake.entities['805']['creative_id'] == 'new1'


def test_apply_enh_nontarget_flip_back_refused(fake):
    """A carried (non-target) OPT_OUT that Meta returns as OPT_IN on the
    copy would re-enable a feature the operator had off: refuse the swap."""
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': ['image_animation']}))
    fake.flip_on_create = {'enhance_cta'}  # carried entry, not a target
    out = text(apply(list(toks.values())))
    assert 'error=1' in out and 'enhance_cta' in out and 'NOT switched' in out
    assert fake.entities['804']['creative_id'] == 'cr-post'
    assert fake.entities['new1'].get('status') == 'DELETED'


def test_apply_enh_verify_failed_keeps_copy(fake):
    """On verify_failed the copy is kept: the swap may have landed with
    delayed propagation, and deleting an in-use creative breaks the ad."""
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    fake.ignore_ad_repoint = True
    out = text(apply(list(toks.values())))
    assert 'verify_failed=1' in out and 'was kept' in out
    assert fake.entities['new1'].get('status') != 'DELETED'


def test_create_ad_creative_never_retries(monkeypatch):
    """Creative creation is not idempotent: a retried timeout could create a
    duplicate orphan, so the client must give it a single attempt."""
    calls = []

    class FakeResp:
        ok = False
        status_code = 500
        text = 'boom'
        def json(self):
            return {'error': {'message': 'server boom', 'code': 1}}
    monkeypatch.setattr('facebook_client.requests.post',
                        lambda *a, **k: (calls.append(1), FakeResp())[1])
    monkeypatch.setattr('facebook_client.RETRY_WAITS', (0, 0, 0))
    c = FacebookAdsClient(access_token='t')
    with pytest.raises(FacebookAPIError):
        c.create_ad_creative('42', {'name': 'x'})
    assert len(calls) == 1  # no retry despite a retryable status
    calls.clear()
    with pytest.raises(FacebookAPIError):
        c.update_object('123', {'daily_budget': '100'})
    assert len(calls) == 4  # idempotent updates still retry


def test_preview_enh_warns_when_page_visibly_unassigned(fake):
    """A non-empty page listing that lacks the creative's page is evidence:
    warn and shout CAUTION before a code gets burned (the live code-10 lesson)."""
    fake.assigned_pages = ['some-other-page']
    out = preview({'entity_type': 'ad', 'entity_id': '801',
                   'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    toks, rows = tokens_of(out)
    assert toks.get('801:enhancements_off')  # warning only, token still issued
    assert 'page: the creative posts under Page p1' in (rows[0]['warnings'] or '')
    assert 'CAUTION' in out and 'FAIL at apply' in out


def test_preview_enh_empty_page_listing_stays_quiet(fake):
    """VERIFIED LIVE 2026-11-30: /me/assigned_pages returned [] for a system
    user whose page grant worked, so an empty listing is unknown, not proof
    of missing access - it must never false-alarm."""
    fake.assigned_pages = []
    out = preview({'entity_type': 'ad', 'entity_id': '801',
                   'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    _, rows = tokens_of(out)
    assert 'page:' not in (rows[0]['warnings'] or '')
    assert 'CAUTION' not in out


def test_preview_enh_page_listing_error_stays_quiet(fake):
    fake.fail_get['me/assigned_pages'] = FacebookAPIError('nope', code=10)
    out = preview({'entity_type': 'ad', 'entity_id': '801',
                   'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    _, rows = tokens_of(out)
    assert 'page:' not in (rows[0]['warnings'] or '')


def test_preview_enh_page_listing_fetched_once_per_batch(fake):
    preview({'entity_type': 'ad', 'entity_id': '801',
             'field': 'enhancements_off', 'new_value': 'ALL_ON'},
            {'entity_type': 'ad', 'entity_id': '804',
             'field': 'enhancements_off', 'new_value': 'ALL_ON'})
    assert len([c for c in fake.calls if c[0] == '/me/assigned_pages']) == 1


def test_error_mapping_dev_mode_and_page_permission():
    """The two live-discovered apply blockers must map to their exact fixes."""
    from rendering import _error_message
    msg = _error_message(FacebookAPIError(
        'Ads creative post was created by an app that is in development mode. '
        'It must be in public to create this ad.', code=100))
    assert 'Live mode' in msg and 'developers.facebook.com' in msg
    msg = _error_message(FacebookAPIError(
        'Application does not have permission for this action - Missing Page '
        'permission: To create posts for Page 123, contact an admin.', code=10))
    assert 'Page' in msg and 'System users' in msg and 'Advertiser' in msg


def test_apply_enh_creative_create_error_is_isolated(fake):
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '804',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    fake.fail_post = FacebookAPIError(
        'Invalid parameter', code=100, subcode=1815573)
    out = text(apply(list(toks.values())))
    assert 'error=1' in out and 'immutable' in out
    assert fake.entities['804']['creative_id'] == 'cr-post'


def test_apply_error_rows_are_logged(fake):
    """A row that fails against Meta must reach the audit trail with its
    reason, not just bump the error count in the output."""
    toks, _ = tokens_of(preview({'entity_type': 'campaign', 'entity_id': '902',
                                 'field': 'daily_budget', 'new_value': 60}))
    fake.fail_post = FacebookAPIError('Budget too low', code=100)
    handler = _capture()
    try:
        out = text(apply(list(toks.values())))
    finally:
        write_server.logger.removeHandler(handler)
    assert 'error=1' in out
    assert any(line.startswith('error campaign 902 daily_budget:')
               and 'batch=' in line for line in handler.lines)


# ------------------------------------------- targeting expansion previews

def test_preview_expansion_all_on(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '916',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    toks, rows = tokens_of(out)
    assert 'ready=1' in out
    r = rows[0]
    assert r['current'] == ('advantage_audience individual_setting.gender '
                            'individual_setting.geo detailed_targeting lookalike')
    assert r['proposed'] == r['current']  # everything ON gets flipped
    assert '"advantage_audience": 0'.replace(' ', '') in r['api_value'].replace(' ', '')
    assert '"lookalike":0' in r['api_value'].replace(' ', '')
    assert '"creative_audience_pairing":0' in r['api_value'].replace(' ', '')
    assert 'significant edit' in r['warnings']
    assert 'age suggestion' in r['warnings'] and '[25, 35]' in r['warnings']
    assert toks['916:targeting_expansion_off']


def test_preview_expansion_named_single(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '916',
                   'field': 'targeting_expansion_off',
                   'new_value': ['individual_setting.gender']})
    _, rows = tokens_of(out)
    assert 'ready=1' in out
    assert rows[0]['proposed'] == 'individual_setting.gender'
    # No advantage_audience flip, so no age warning.
    assert 'age suggestion' not in (rows[0]['warnings'] or '')


def test_preview_expansion_string_list_parses(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '916',
                   'field': 'targeting_expansion_off',
                   'new_value': 'individual_setting.gender, lookalike'})
    _, rows = tokens_of(out)
    assert rows[0]['proposed'] == 'individual_setting.gender lookalike'


def test_preview_expansion_already_off_is_no_change(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '916',
                   'field': 'targeting_expansion_off',
                   'new_value': ['custom_audience']})
    assert 'no_change=1' in out and 'already OFF' in out


def test_preview_expansion_unset_default_on_allowed_with_warning(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '917',
                   'field': 'targeting_expansion_off',
                   'new_value': ['advantage_audience']})
    _, rows = tokens_of(out)
    assert 'ready=1' in out
    assert 'UNSET' in rows[0]['warnings']
    out = preview({'entity_type': 'adset', 'entity_id': '917',
                   'field': 'targeting_expansion_off', 'new_value': ['lookalike']})
    assert 'ready=1' in out and 'UNSET' in out


def test_preview_expansion_all_on_blocked_when_unset(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '917',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out and 'UNSET' in out and 'advantage_audience' in out


def test_preview_expansion_absent_individual_setting_blocked(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '916',
                   'field': 'targeting_expansion_off',
                   'new_value': ['individual_setting.device']})
    assert 'blocked=1' in out and 'individual_setting.device' in out


def test_preview_expansion_unknown_name_lists_known(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '916',
                   'field': 'targeting_expansion_off', 'new_value': ['bogus_flag']})
    assert 'blocked=1' in out and 'cannot opt out' in out
    assert 'detailed_targeting' in out  # the accepted names are listed


def test_preview_expansion_reserved_buying_blocked(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '918',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out and 'reservation' in out


def test_preview_expansion_pairing_enforced(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '801',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out and "'adset'" in out
    out = preview({'entity_type': 'campaign', 'entity_id': '903',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out


def test_preview_expansion_hef_warning(fake):
    out = preview({'entity_type': 'adset', 'entity_id': '919',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    _, rows = tokens_of(out)
    assert 'ready=1' in out
    assert 'special ad category HOUSING' in rows[0]['warnings']


def test_preview_expansion_catalog_warning_counts_in_caution(fake):
    fake.entities['914']['targeting'] = {
        'geo_locations': {'countries': ['CH']},
        'targeting_automation': {'advantage_audience': 1}}
    out = preview({'entity_type': 'adset', 'entity_id': '914',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    assert 'ready=1' in out and 'catalog:' in out and 'CAUTION' in out


def test_preview_expansion_no_targeting_blocked(fake):
    fake.entities['912'].pop('targeting', None)
    out = preview({'entity_type': 'adset', 'entity_id': '912',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out and 'no targeting spec' in out


# ------------------------------------------- targeting expansion applies

def _expansion_token(entity_id='916', new_value='ALL_ON'):
    toks, _ = tokens_of(preview({'entity_type': 'adset', 'entity_id': entity_id,
                                 'field': 'targeting_expansion_off',
                                 'new_value': new_value}))
    return toks[f'{entity_id}:targeting_expansion_off']


def test_apply_expansion_happy_path(fake):
    tok = _expansion_token()
    before = copy.deepcopy(fake.entities['916']['targeting'])
    out = text(apply([tok]))
    assert 'applied=1' in out
    t = fake.entities['916']['targeting']
    ta = t['targeting_automation']
    assert ta['advantage_audience'] == 0
    assert ta['individual_setting'] == {'age': 0, 'gender': 0, 'geo': 0}
    assert ta['creative_audience_pairing'] == 0  # untouched (was already 0)
    assert t['targeting_optimization'] == 'none'
    assert t['targeting_relaxation_types'] == {'lookalike': 0, 'custom_audience': 0}
    for key in ('age_min', 'age_max', 'age_range', 'geo_locations', 'locales',
                'publisher_platforms', 'brand_safety_content_filter_levels'):
        assert t[key] == before[key], key
    # Exactly one write, to the ad set, carrying the whole spec as JSON.
    writes = [(oid, d) for oid, d in fake.posts if 'targeting' in d]
    assert len(writes) == 1 and writes[0][0] == '916'


def test_apply_expansion_unset_write(fake):
    tok = _expansion_token('917', ['advantage_audience'])
    out = text(apply([tok]))
    assert 'applied=1' in out
    assert fake.entities['917']['targeting']['targeting_automation'] == {
        'advantage_audience': 0}


def test_apply_expansion_verify_failed_when_meta_keeps_flag(fake):
    tok = _expansion_token()
    fake.revert_aa_on_write = True
    out = text(apply([tok]))
    assert 'verify_failed=1' in out and 'advantage_audience' in out


def test_apply_expansion_drift_detected(fake):
    tok = _expansion_token()
    fake.drift_targeting = {'locales': [24]}
    out = text(apply([tok]))
    assert 'applied_drift=1' in out and 'locales' in out


def test_apply_expansion_tolerates_age_range_drop_with_aa_flip(fake):
    tok = _expansion_token()
    fake.strip_targeting_keys = {'age_range'}
    out = text(apply([tok]))
    assert 'applied=1' in out and 'applied_drift' not in out


def test_apply_expansion_age_range_drop_without_aa_flip_is_drift(fake):
    tok = _expansion_token('916', ['individual_setting.gender'])
    fake.strip_targeting_keys = {'age_range'}
    out = text(apply([tok]))
    assert 'applied_drift=1' in out and 'age_range' in out


def test_apply_expansion_stale_on_spec_change(fake):
    tok = _expansion_token()
    fake.entities['916']['targeting']['geo_locations']['countries'] = ['CH', 'LI']
    out = text(apply([tok]))
    assert 'stale=1' in out
    # Nothing was written.
    assert not any('targeting' in d for _, d in fake.posts)


def test_apply_expansion_already_applied_second_run(fake):
    tok = _expansion_token()
    assert 'applied=1' in text(apply([tok]))
    out = text(apply([tok]))
    assert 'already_applied=1' in out


# ------------------------------------------- carousel auto-order previews

def test_preview_multi_share_ready(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '806',
                   'field': 'multi_share_optimized_off', 'new_value': 'off'})
    toks, rows = tokens_of(out)
    assert 'ready=1' in out
    r = rows[0]
    assert r['current'] == 'ON(default)'
    assert r['proposed'] == 'OFF'
    assert r['api_value'] == 'multi_share_optimized=false'
    assert 'carried over' in r['warnings'] and 'significant edit' in r['warnings']
    assert toks['806:multi_share_optimized_off']


def test_preview_multi_share_requires_off_value(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '806',
                   'field': 'multi_share_optimized_off', 'new_value': 'on'})
    assert 'blocked=1' in out and "must be 'off'" in out


def test_preview_multi_share_blocks(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '807',
                   'field': 'multi_share_optimized_off', 'new_value': 'off'})
    assert 'blocked=1' in out and 'at most 5' in out
    out = preview({'entity_type': 'ad', 'entity_id': '801',
                   'field': 'multi_share_optimized_off', 'new_value': 'off'})
    assert 'blocked=1' in out and 'not a link_data carousel' in out
    out = preview({'entity_type': 'ad', 'entity_id': '804',
                   'field': 'multi_share_optimized_off', 'new_value': 'off'})
    assert 'blocked=1' in out and 'republish' in out
    out = preview({'entity_type': 'ad', 'entity_id': '809',
                   'field': 'multi_share_optimized_off', 'new_value': 'off'})
    assert 'blocked=1' in out and 'standard_enhancements' in out
    out = preview({'entity_type': 'ad', 'entity_id': '803',
                   'field': 'multi_share_optimized_off', 'new_value': 'off'})
    assert 'blocked=1' in out and 'catalog' in out
    out = preview({'entity_type': 'adset', 'entity_id': '911',
                   'field': 'multi_share_optimized_off', 'new_value': 'off'})
    assert 'blocked=1' in out and "'ad'" in out


def test_preview_multi_share_already_off(fake):
    out = preview({'entity_type': 'ad', 'entity_id': '808',
                   'field': 'multi_share_optimized_off', 'new_value': 'off'})
    assert 'no_change=1' in out and 'already OFF' in out


# ------------------------------------------- carousel auto-order applies

def _mso_token(entity_id='806'):
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': entity_id,
                                 'field': 'multi_share_optimized_off',
                                 'new_value': 'off'}))
    return toks[f'{entity_id}:multi_share_optimized_off']


def test_apply_multi_share_happy_path(fake):
    tok = _mso_token()
    out = text(apply([tok]))
    assert 'applied=1' in out
    new_id = fake.entities['806']['creative_id']
    assert new_id.startswith('new')
    created = fake.entities[new_id]
    link = created['object_story_spec']['link_data']
    assert link['multi_share_optimized'] is False
    assert link['child_attachments'] == \
        fake.entities['cr-car']['object_story_spec']['link_data']['child_attachments']
    # Enhancement opt-outs carried over, OPT_INs preserved verbatim.
    feats = created['degrees_of_freedom_spec']['creative_features_spec']
    assert feats['inline_comment'] == {'enroll_status': 'OPT_OUT'}
    assert feats['image_animation'] == {'enroll_status': 'OPT_IN'}
    assert created['url_tags'] == 'utm_source=Meta'


def test_apply_multi_share_copy_mismatch_leaves_ad(fake):
    tok = _mso_token()
    fake.corrupt_create = True
    out = text(apply([tok]))
    assert 'copy_mismatch=1' in out
    assert fake.entities['806']['creative_id'] == 'cr-car'
    assert any(d.get('status') == 'DELETED' for _, d in fake.posts)


def test_apply_multi_share_flip_on_create_blocks_swap(fake):
    tok = _mso_token()
    fake.flip_on_create = {'inline_comment'}
    out = text(apply([tok]))
    assert 'error=1' in out and 'OPT_IN although OPT_OUT was sent' in out
    assert fake.entities['806']['creative_id'] == 'cr-car'


def test_apply_multi_share_stale_on_dof_change(fake):
    tok = _mso_token()
    fake.entities['cr-car']['degrees_of_freedom_spec'][
        'creative_features_spec']['text_generation'] = {'enroll_status': 'OPT_IN'}
    out = text(apply([tok]))
    assert 'stale=1' in out
    assert fake.entities['806']['creative_id'] == 'cr-car'


def test_apply_multi_share_already_applied(fake):
    tok = _mso_token()
    fake.entities['cr-car']['object_story_spec']['link_data'][
        'multi_share_optimized'] = False
    out = text(apply([tok]))
    assert 'already_applied=1' in out
    assert fake.entities['806']['creative_id'] == 'cr-car'


# --------------------------- review fixes (adversarial round, 2026-12-01)

def test_apply_expansion_dropped_container_is_verify_failed(fake):
    """Finding 1: a flag Meta silently drops (back to UNSET) is NOT off.
    The apply must report verify_failed, never applied."""
    tok = _expansion_token()
    fake.strip_targeting_keys = {'targeting_automation'}
    out = text(apply([tok]))
    assert 'verify_failed=1' in out
    assert 'came back UNSET' in out and 'applied=1' not in out


def test_apply_expansion_dropped_optimization_is_verify_failed(fake):
    tok = _expansion_token('916', ['detailed_targeting'])
    fake.strip_targeting_keys = {'targeting_optimization'}
    out = text(apply([tok]))
    assert 'verify_failed=1' in out and 'detailed_targeting' in out


def test_expansion_dynamic_relaxation_key_flips(fake):
    """Finding 2: relaxation keys are NOT allowlisted; a future key that
    reads 1 must flip via ALL_ON like any other flag."""
    fake.entities['916']['targeting']['targeting_relaxation_types']['future_relax'] = 1
    out = preview({'entity_type': 'adset', 'entity_id': '916',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    toks, rows = tokens_of(out)
    assert 'future_relax' in rows[0]['proposed']
    out = text(apply([toks['916:targeting_expansion_off']]))
    assert 'applied=1' in out
    relax = fake.entities['916']['targeting']['targeting_relaxation_types']
    assert relax['future_relax'] == 0


def test_expansion_ambiguous_name_blocked(fake):
    """Finding 4: a name present in BOTH containers is refused outright -
    nothing may be written on a guess."""
    fake.entities['916']['targeting']['targeting_automation']['lookalike'] = 1
    out = preview({'entity_type': 'adset', 'entity_id': '916',
                   'field': 'targeting_expansion_off', 'new_value': 'ALL_ON'})
    assert 'blocked=1' in out and 'cannot opt out' in out and 'ready=0' in out


def test_expansion_dynamic_ta_key_flips_in_place(fake):
    fake.entities['917']['targeting']['targeting_automation'] = {'future_flag': 1}
    out = preview({'entity_type': 'adset', 'entity_id': '917',
                   'field': 'targeting_expansion_off', 'new_value': ['future_flag']})
    toks, _ = tokens_of(out)
    out = text(apply([toks['917:targeting_expansion_off']]))
    assert 'applied=1' in out
    ta = fake.entities['917']['targeting']['targeting_automation']
    assert ta == {'future_flag': 0}
    assert 'targeting_relaxation_types' not in fake.entities['917']['targeting']


def test_expansion_non_scalar_value_refused(fake):
    """Finding 7: a value that is not a 0/1 flag is never clobbered."""
    fake.entities['916']['targeting']['targeting_automation'][
        'individual_setting']['age'] = 'auto'
    out = preview({'entity_type': 'adset', 'entity_id': '916',
                   'field': 'targeting_expansion_off',
                   'new_value': ['individual_setting.age']})
    assert 'blocked=1' in out and 'cannot opt out' in out


def test_apply_enh_carries_unknown_dof_subkeys(fake):
    """Finding 5: dof sub-keys beside creative_features_spec ride along."""
    fake.entities['cr-afs']['degrees_of_freedom_spec']['future_dof_section'] = \
        {'mode': 'x'}
    toks, _ = tokens_of(preview({'entity_type': 'ad', 'entity_id': '801',
                                 'field': 'enhancements_off',
                                 'new_value': 'ALL_ON'}))
    out = text(apply(list(toks.values())))
    assert 'applied=1' in out
    new_id = fake.entities['801']['creative_id']
    dof = fake.entities[new_id]['degrees_of_freedom_spec']
    assert dof['future_dof_section'] == {'mode': 'x'}
    assert 'creative_features_spec' in dof


def test_apply_multi_share_carries_unknown_dof_subkeys(fake):
    fake.entities['cr-car']['degrees_of_freedom_spec']['future_dof_section'] = \
        {'mode': 'x'}
    tok = _mso_token()
    out = text(apply([tok]))
    assert 'applied=1' in out
    new_id = fake.entities['806']['creative_id']
    dof = fake.entities[new_id]['degrees_of_freedom_spec']
    assert dof['future_dof_section'] == {'mode': 'x'}
    feats = dof['creative_features_spec']
    assert feats['inline_comment'] == {'enroll_status': 'OPT_OUT'}
