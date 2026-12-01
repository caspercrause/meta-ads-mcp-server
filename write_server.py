"""
Meta (Facebook) Ads WRITE MCP server - budgets, end dates, and Advantage+
opt-outs (creative enhancements, targeting expansions, carousel
auto-ordering). Nothing else.

Deliberately a separate server from the read-only reporting MCP, so the
ability to change client accounts exists only where this server is
explicitly connected (two-server architecture). Scope is intentionally
tiny: change an EXISTING daily budget, lifetime budget or end date on a
campaign or ad set, turn Advantage+ creative enhancement features OFF on
an ad (never on), turn Advantage+ targeting expansion flags OFF on an ad
set (never on; the targeting spec is read, only the automation flags are
flipped, and the whole spec is written back and diffed afterwards), or
turn carousel auto-ordering (multi_share_optimized) OFF on an ad. It
never changes statuses and never switches an entity between daily and
lifetime budgeting. Advantage+ placements has no API off-switch (off =
choosing explicit placements, a human decision), so it is read-only.

Enhancement opt-outs are the one place a creation happens, because Meta
ad creatives are immutable (POST /{creative-id} accepts only
name/status/adlabels; anything else fails with code 100 subcode 1815573):
turning a feature off means creating an exact copy of the creative with
that feature OPT_OUT and switching the ad to it - which is what Ads
Manager itself does under the hood. The copy is read back and diffed
field-by-field against the original BEFORE the ad is switched; on any
difference beyond the enhancement spec the copy is discarded and the ad
stays untouched, so the swap can never silently change content, tracking
or placement customization.

Human-in-the-loop contract (enforced server-side):
1. meta_ads_preview_changes (read-only) diffs every proposed change
   against the live entity and returns a signed change_token per
   acceptable row. Tokens are bound to the exact old and new values and
   expire after 15 minutes.
2. A human reviews the diff and types the write password
   (META_WRITE_PASSWORD, configured only in the server environment).
3. meta_ads_apply_changes accepts tokens only with the correct password,
   re-reads each entity first and refuses any row whose live value
   changed after the preview, then re-reads again to verify the result.

Units: budgets are entered in account currency units (CHF 515.50 ->
515.5). Meta's raw API values are minor units: x100 for most currencies,
x1 for the eleven no-cent currencies (JPY, KRW, TWD, HUF, ...). The raw
value that will be sent is echoed in every preview row, so the
conversion is always visible before anything is applied.
"""
import base64
import copy
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple, Union
from zoneinfo import ZoneInfo

import pyotp
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel

from facebook_client import FacebookAdsClient, FacebookAPIError
from rendering import SEP, Format, Id, _csv, _error_message, _json, _kv, _lines

INSTRUCTIONS = """Meta (Facebook) Marketing API WRITE server - budget and end-date changes only.
Every change is two-step: meta_ads_preview_changes returns a diff for the human to review
plus a signed change_token per row (valid 15 minutes); meta_ads_apply_changes applies
tokens only together with an approval_code typed by the human operator: a one-time code
from their authenticator app (single-use; a typed code stays valid for roughly 90
seconds), or the static write password on servers without TOTP. ALWAYS ask the human for
a fresh code per batch; never guess one or reuse one from earlier context. Budgets are
entered in ACCOUNT CURRENCY UNITS (515.50 means CHF 515.50 on a CHF account); the server
converts to Meta's minor units itself and shows the raw api_value in the preview.
end_date values are 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM' in the account timezone (defaults
to 23:59). END DATES BELONG ON AD SETS: a campaign's stop_time is DERIVED from its ad
sets' end_times, and when every ad set carries its own end date Meta silently ignores
campaign-level writes, so the preview blocks them and lists the ad set ids to change
instead. To extend a campaign, list its ad sets on the read MCP server and preview an
end_date change per ad set; only target the campaign itself when its ad sets have no own
end dates. The server only
changes values that already exist (never daily<->lifetime switches, never adding a budget
or a first end date), and blocks changes bigger than a configured factor or cap unless
re-previewed with override=true. Apply re-reads every entity and refuses rows whose live
value changed since the preview. Get entity ids from the read-only Meta MCP server.
ADVANTAGE+ CREATIVE ENHANCEMENTS: field='enhancements_off' with entity_type='ad' turns
AI enhancement features OFF on an ad (never on). new_value is a list of feature keys
(as shown by the read server's include_enhancements / get_creatives output) or 'ALL_ON'
(= every feature currently OPT_IN on that creative). Meta creatives are immutable, so
applying creates an exact copy of the creative with the features opted out, verifies the
copy field-by-field against the original, and only then switches the ad to it; on any
mismatch the ad is untouched. Warn the human: Meta typically re-reviews the ad and the
swap can reset the learning phase. Catalog/template creatives are refused. Ads sharing
one creative each need their own row - ads left out of the batch keep the old creative.
ADVANTAGE+ TARGETING EXPANSIONS: field='targeting_expansion_off' with
entity_type='adset' turns audience expansion flags OFF on an ad set (never on).
new_value is a list of names as the read server's expansions_on / advantage_audience
columns show them (advantage_audience, individual_setting.age / .gender / .geo,
detailed_targeting, lookalike, custom_audience, ...) or 'ALL_ON' (= every flag
currently explicitly ON). The server reads the full targeting spec, flips ONLY those
flags, writes the spec back, verifies every flag reads back with its explicit off
value, and diffs the rest of the spec as the API returns it (a field Meta stores but
never serializes on reads cannot be diffed). Warn the human: Meta counts this as a
significant edit, so the learning phase can reset.
CAROUSEL AUTO-ORDERING: field='multi_share_optimized_off' with entity_type='ad' and
new_value='off' turns 'automatically show the best performing cards first' OFF on a
link_data carousel ad (absent flag = ON, Meta's default). Applies via the same
creative copy-and-swap as enhancements, carrying all enhancement opt-outs over.
Advantage+ placements cannot be turned off via the API (no flag exists); choosing
explicit placements is done in Ads Manager."""

mcp = FastMCP("meta_ads_write", instructions=INSTRUCTIONS, include_fastmcp_meta=False)

# The audit trail must exist regardless of root logging config: give this
# logger its own stderr handler at INFO (Python's last-resort handler would
# silently drop INFO lines, and the approved_by trail is a design promise).
logger = logging.getLogger("meta_ads_write")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(
        logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

# The MCP plumbing (mcp.server.*) logs every request and session teardown at
# INFO, burying the audit trail in deployment logs; keep the library at WARNING.
logging.getLogger("mcp").setLevel(logging.WARNING)

TOKEN_TTL_SECONDS = 900        # preview tokens die after 15 minutes
MAX_CHANGES_PER_CALL = 50      # keeps every batch humanly reviewable
HARD_CEILING_UNITS = 1_000_000  # absolute refusal, override or not
AUTH_FAILURE_DELAY_SECONDS = 1.0  # slows brute-force guessing of codes/passwords
# TOTP steps accepted around "now" (30s each). 2 keeps a typed code valid for
# 60-90s after it appears on the phone: the human-in-the-loop round trip
# (human types the code, the model composes the call, the client shows an
# approval dialog) regularly outlives the 30-60s a 1-step window allows.
# The single-use replay cache and the failure throttle keep this safe.
TOTP_VALID_WINDOW = 2


def _env_num(name: str, default: float, minimum: float) -> float:
    """Env override that falls back to the default on junk or unsafe values."""
    try:
        value = float(os.getenv(name, '') or default)
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= minimum else default


MAX_CHANGE_FACTOR = _env_num('META_WRITE_MAX_FACTOR', 5.0, 1.0)
MAX_DAILY_UNITS = _env_num('META_WRITE_MAX_DAILY_BUDGET', 10_000.0, 1.0)
MAX_LIFETIME_UNITS = _env_num('META_WRITE_MAX_LIFETIME_BUDGET', 100_000.0, 1.0)

# Meta's offset-1 currencies: raw API budget values are whole units, not
# hundredths (developers.facebook.com/docs/marketing-api/currencies).
# Every other supported currency (CHF, EUR, USD, GBP, CAD, HKD, ...) is
# offset 100: raw values are cents. Verified live: raw 51500 on a CHF
# account renders as 515.00 in Ads Manager.
OFFSET_ONE = frozenset({'CLP', 'COP', 'CRC', 'HUF', 'ISK', 'IDR',
                        'JPY', 'KRW', 'PYG', 'TWD', 'VND'})

BudgetField = Literal['daily_budget', 'lifetime_budget']
ChangeField = Literal['daily_budget', 'lifetime_budget', 'end_date', 'enhancements_off',
                      'targeting_expansion_off', 'multi_share_optimized_off']

# Which entity_type each field may pair with; everything else is blocked.
_FIELD_ENTITIES: Dict[str, Tuple[str, ...]] = {
    'daily_budget': ('campaign', 'adset'),
    'lifetime_budget': ('campaign', 'adset'),
    'end_date': ('campaign', 'adset'),
    'enhancements_off': ('ad',),
    'multi_share_optimized_off': ('ad',),
    'targeting_expansion_off': ('adset',),
}

_CAMPAIGN_FIELDS = ['id', 'name', 'effective_status', 'daily_budget',
                    'lifetime_budget', 'stop_time', 'start_time', 'account_id']
_ADSET_FIELDS = ['id', 'name', 'effective_status', 'daily_budget',
                 'lifetime_budget', 'end_time', 'start_time', 'account_id',
                 'campaign_id']
# The nested campaign expansion and promoted_object are needed only by
# preview's CBO redirect and catalog checks; apply's re-reads stay lean so a
# field the token cannot expand can never fail an otherwise applicable write.
_ADSET_FIELDS_EXPANDED = _ADSET_FIELDS + ['campaign{id,daily_budget,lifetime_budget}',
                                          'promoted_object']
# Targeting-expansion previews additionally need the spec itself plus the
# campaign's buying_type (reservation flows reject automation changes) and
# special ad categories (HEF restrictions); promoted_object stays because
# Meta revalidates it on EVERY ad set update, catalog check included.
_ADSET_FIELDS_TARGETING = _ADSET_FIELDS + [
    'targeting', 'optimization_goal', 'promoted_object',
    'campaign{id,buying_type,special_ad_categories}']

# Advantage+ creative enhancement opt-out (ads). The creative fields cover
# every content container seen in the live fleet census (2026-11-30, 153
# active creatives across 17 accounts): asset_feed_spec (flexible),
# object_story_spec, and explicit object_story_id existing-post references.
# product_set_id / template_url identify catalog creatives, which are refused.
_CREATIVE_FIELDS = ('id,name,object_story_id,object_story_spec,asset_feed_spec,'
                    'url_tags,product_set_id,template_url,degrees_of_freedom_spec')
_AD_FIELDS = ['id', 'name', 'effective_status', 'account_id', 'adset_id',
              'campaign_id', 'creative{' + _CREATIVE_FIELDS + '}']
# v22.0 removed the standard_enhancements bundle for writes (code 100 subcode
# 3858504); reads still show it. When it reads OPT_IN, opting out means
# opting out of its documented sub-features individually (same effect per
# Meta's deprecation note). Union of the image and video bundles.
LEGACY_BUNDLE = 'standard_enhancements'
LEGACY_BUNDLE_SUBFEATURES = ('image_templates', 'image_touchups',
                             'text_optimizations', 'inline_comment',
                             'video_auto_crop')
_FEATURE_KEY_RE = re.compile(r'[a-z0-9_]{2,64}')

_DEAD_STATUSES = {'ARCHIVED', 'DELETED'}

_client: Optional[FacebookAdsClient] = None


def _get_client() -> FacebookAdsClient:
    global _client
    if _client is None:
        # Deliberately no fallback to the generic/read token names: a write
        # deployment without its own ads_management token must fail fast.
        _client = FacebookAdsClient(token_env_vars=('FACEBOOK_ACCESS_TOKEN_W',))
    return _client


class Change(BaseModel):
    """One proposed change for meta_ads_preview_changes."""
    entity_type: Literal['campaign', 'adset', 'ad']
    entity_id: Id
    field: ChangeField
    new_value: Union[float, str, List[str]]
    override: bool = False


# ============================================================ units

def _offset(currency: Optional[str]) -> int:
    return 1 if (currency or '').upper() in OFFSET_ONE else 100


def _to_minor(units: float, currency: str) -> int:
    """Convert account-currency units to Meta's raw minor-unit integer."""
    if not math.isfinite(units) or units <= 0:
        raise ValueError(f"budget must be a positive number, got {units!r}")
    offset = _offset(currency)
    exact = units * offset
    rounded = round(exact)
    if abs(exact - rounded) > 1e-6:
        places = 2 if offset == 100 else 0
        raise ValueError(
            f"{currency} budgets support at most {places} decimal places, got {units!r}")
    return int(rounded)


def _units_str(minor: Any, currency: str) -> str:
    """Render a raw minor-unit value as account-currency units."""
    try:
        n = int(minor)
    except (TypeError, ValueError):
        return str(minor)
    if _offset(currency) == 100:
        return f"{n / 100:.2f}"
    return str(n)


# ============================================================ dates

def _account_tz(tzname: Optional[str]) -> Tuple[Any, Optional[str]]:
    try:
        return ZoneInfo(tzname), None
    except Exception:
        return timezone.utc, f"unknown account timezone {tzname!r}; interpreting the date as UTC"


def _parse_end_date(value: str, tz: Any) -> datetime:
    s = str(value).strip().replace('T', ' ')
    has_time = len(s) > 10
    try:
        dt = datetime.strptime(s, '%Y-%m-%d %H:%M' if has_time else '%Y-%m-%d')
    except ValueError:
        raise ValueError(
            f"end_date must be 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM', got {value!r}")
    if not has_time:
        dt = dt.replace(hour=23, minute=59)
    return dt.replace(tzinfo=tz)


def _parse_meta_time(s: Optional[str]) -> Optional[datetime]:
    """Parse Meta's ISO timestamps ('2026-11-22T23:00:00+0100')."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        try:
            return datetime.strptime(s, '%Y-%m-%dT%H:%M:%S%z')
        except ValueError:
            return None


def _same_instant(a: Optional[str], b: Optional[str]) -> bool:
    da, db = _parse_meta_time(a), _parse_meta_time(b)
    if da is None or db is None:
        return (a or None) == (b or None)
    return da == db


# ============================================================ tokens

def _signing_key() -> bytes:
    material = (os.getenv('FACEBOOK_ACCESS_TOKEN_W', '') + '|'
                + os.getenv('META_WRITE_PASSWORD', '') + '|'
                + os.getenv('META_WRITE_TOTP_SECRET', '') + '|'
                + os.getenv('META_WRITE_TOTP_SECRETS', ''))
    return hashlib.sha256(b'meta-write-v1|' + material.encode()).digest()


def _make_token(payload: Dict[str, Any]) -> str:
    body = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(',', ':')).encode()).decode().rstrip('=')
    sig = hmac.new(_signing_key(), body.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{sig}"


def _read_token(token: str) -> Dict[str, Any]:
    try:
        body, sig = token.rsplit('.', 1)
        expect = hmac.new(_signing_key(), body.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expect):
            raise ValueError
        payload = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
    except (ValueError, TypeError, json.JSONDecodeError):
        raise ValueError("invalid change_token (not produced by meta_ads_preview_changes)")
    if payload.get('v') != 1:
        raise ValueError("change_token has an unknown schema version; "
                         "re-run meta_ads_preview_changes")
    if time.time() - float(payload.get('iat', 0)) > TOKEN_TTL_SECONDS:
        raise ValueError("change_token expired (older than 15 minutes); "
                         "re-run meta_ads_preview_changes")
    return payload


# ============================================================ enhancements

def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _spec_hash(dof: Optional[Dict[str, Any]]) -> str:
    """Short digest of a degrees_of_freedom_spec for optimistic locking."""
    return hashlib.sha256(_canonical(dof).encode()).hexdigest()[:16]


def _features_of(dof: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return dict((dof or {}).get('creative_features_spec') or {})


def _enrolled_on(features: Dict[str, Any]) -> List[str]:
    return sorted(k for k, v in features.items()
                  if isinstance(v, dict) and v.get('enroll_status') == 'OPT_IN')


def _opt_out_entry(old: Any) -> Dict[str, Any]:
    """OPT_OUT replacement that also opts out any nested customizations."""
    entry: Dict[str, Any] = {'enroll_status': 'OPT_OUT'}
    if isinstance(old, dict) and isinstance(old.get('customizations'), dict):
        entry['customizations'] = {k: _opt_out_entry(v)
                                   for k, v in old['customizations'].items()}
    return entry


def _build_opt_out_features(dof: Optional[Dict[str, Any]],
                            targets: List[str]) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """New creative_features_spec with targets OPT_OUT, everything else
    byte-identical. The legacy bundle key is always dropped (unsendable
    since v22.0); when it read OPT_OUT its effect is preserved as explicit
    sub-feature opt-outs, so a copy can never silently re-enable it.
    Returns (features, flipped, already_off)."""
    features = copy.deepcopy(_features_of(dof))
    legacy = features.pop(LEGACY_BUNDLE, None)
    if isinstance(legacy, dict) and legacy.get('enroll_status') == 'OPT_OUT':
        for sub in LEGACY_BUNDLE_SUBFEATURES:
            features.setdefault(sub, {'enroll_status': 'OPT_OUT'})
    flipped, already = [], []
    for key in targets:
        cur = features.get(key)
        if isinstance(cur, dict) and cur.get('enroll_status') == 'OPT_OUT':
            already.append(key)
            continue
        features[key] = _opt_out_entry(cur)
        flipped.append(key)
    return features, flipped, already


def _dof_carry(dof: Optional[Dict[str, Any]],
               features: Dict[str, Any]) -> Dict[str, Any]:
    """degrees_of_freedom_spec for a copy: the given features plus every
    OTHER dof sub-key carried verbatim (the live census only ever saw
    creative_features_spec, but unknown sub-keys must never be dropped
    silently)."""
    out = {k: copy.deepcopy(v) for k, v in (dof or {}).items()
           if k != 'creative_features_spec'}
    out['creative_features_spec'] = features
    return out


def _all_off(dof: Optional[Dict[str, Any]], targets: List[str]) -> bool:
    """True when every target is already explicitly OPT_OUT."""
    _, flipped, _ = _build_opt_out_features(dof, targets)
    return not flipped


def _parse_targets(new_value: Any, key_re: 're.Pattern[str]',
                   field: str, what: str) -> Union[str, List[str]]:
    """'ALL_ON' sentinel, or a deduplicated list of explicit target names."""
    if isinstance(new_value, (int, float)) and not isinstance(new_value, bool):
        raise ValueError(f"{field} takes {what} or 'ALL_ON', not a number")
    if isinstance(new_value, str):
        parts = [p for p in re.split(r'[,\s¦|]+', new_value.strip()) if p]
    else:
        parts = [str(p).strip() for p in list(new_value) if str(p).strip()]
    if not parts:
        raise ValueError(f"{field} needs {what} or 'ALL_ON'")
    if any(p.upper() in ('ALL_ON', 'ALL') for p in parts):
        if len(parts) > 1:
            raise ValueError(f"'ALL_ON' must be passed alone, not mixed with {what}")
        return 'ALL_ON'
    bad = [p for p in parts if not key_re.fullmatch(p)]
    if bad:
        raise ValueError(
            f"not valid {what}: {' '.join(bad)}; names are lowercase snake_case "
            "exactly as the read server's columns show them")
    return list(dict.fromkeys(parts))


def _parse_feature_targets(new_value: Any) -> Union[str, List[str]]:
    return _parse_targets(new_value, _FEATURE_KEY_RE,
                          'enhancements_off', 'feature names')


def _creative_copy_payload(creative: Dict[str, Any]) -> Dict[str, Any]:
    """Verbatim copy of the creative's authored content for re-creation.

    An explicit object_story_id (existing-post reference) wins and keeps the
    very same post; otherwise the authored object_story_spec and
    asset_feed_spec are carried as-is (JSON-encoded for the form POST).
    Anything else is refused rather than guessed at.
    """
    data: Dict[str, Any] = {}
    if creative.get('object_story_id'):
        data['object_story_id'] = creative['object_story_id']
    else:
        if creative.get('object_story_spec'):
            data['object_story_spec'] = json.dumps(creative['object_story_spec'])
        if creative.get('asset_feed_spec'):
            data['asset_feed_spec'] = json.dumps(creative['asset_feed_spec'])
        if not data:
            raise ValueError('unsupported creative shape: no object_story_spec, '
                             'asset_feed_spec or object_story_id to copy')
    if creative.get('url_tags'):
        data['url_tags'] = creative['url_tags']
    name = (creative.get('name') or 'creative')[:78]
    data['name'] = f"{name} [AIoff {datetime.now(timezone.utc):%Y-%m-%d}]"
    return data


def _strip_volatile(obj: Any) -> Any:
    """Drop server-assigned bits (ids, derived thumbnails) so authored
    content compares equal between the original and its copy."""
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items()
                if k not in ('id', 'thumbnail_url')}
    if isinstance(obj, list):
        return [_strip_volatile(v) for v in obj]
    return obj


def _content_mismatch(old: Dict[str, Any], new: Dict[str, Any]) -> Optional[str]:
    """Name the first content field where the copy differs from the original,
    or None when the copy is faithful. The enhancement spec is deliberately
    not compared (it is the one thing meant to change)."""
    for key in ('object_story_id', 'object_story_spec', 'asset_feed_spec', 'url_tags'):
        if key == 'object_story_id' and not old.get('object_story_id'):
            continue  # spec-built copies legitimately get their own new post
        # Falsy values ('' url_tags, {} specs) normalize to None: the copy
        # payload never carries them, so absent-on-copy is not a difference.
        a, b = old.get(key) or None, new.get(key) or None
        if _canonical(_strip_volatile(a)) != _canonical(_strip_volatile(b)):
            return key
    return None


def _discard_creative(client: FacebookAdsClient, creative_id: str) -> None:
    """Best-effort: mark an unused copy DELETED so it never lingers."""
    try:
        client.update_object(creative_id, {'status': 'DELETED'})
    except Exception as e:
        logger.warning('could not discard creative %s: %s', creative_id, e)


def _page_id_of(creative: Dict[str, Any]) -> str:
    """The Facebook Page a creative posts under (empty when undetectable)."""
    page = (creative.get('object_story_spec') or {}).get('page_id')
    if page:
        return str(page)
    osi = str(creative.get('object_story_id') or '')
    return osi.split('_')[0] if '_' in osi else ''


def _check_page_access(client: FacebookAdsClient, creative: Dict[str, Any],
                       cache: Dict[str, Any], warnings: List[str]) -> None:
    """Warn when the write system user has no role on the creative's Page.

    Creating the creative copy posts under the Page, and Meta refuses that
    with code 10 ('Missing Page permission ... Advertiser role or higher')
    when the Page is not assigned to the system user - VERIFIED LIVE
    2026-11-30: the apply failed exactly so while /me/assigned_pages
    returned no pages. One paginated GET per batch; a failed fetch keeps
    this advisory (no warning rather than a false alarm).
    """
    page_id = _page_id_of(creative)
    if not page_id:
        return
    if 'pages' not in cache:
        try:
            resp = client._make_paginated_request(
                '/me/assigned_pages', params={'fields': 'id', 'limit': 100})
            cache['pages'] = {str(p.get('id')) for p in resp.get('data', [])}
        except Exception:
            cache['pages'] = None  # unknown: stay quiet, never false-alarm
    # An EMPTY listing is also unknown, not proof of no access: VERIFIED
    # LIVE 2026-11-30, /me/assigned_pages returned [] for a system user
    # whose page grant demonstrably worked (the token scope hides the
    # listing). Only a non-empty listing that lacks the page is evidence.
    if cache['pages'] and page_id not in cache['pages']:
        warnings.append(
            f"page: the creative posts under Page {page_id}, which is not "
            "assigned to the write system user, so creating the copy will "
            "FAIL with code 10. Grant the Page first (Business Settings > "
            "Users > System users > Add assets > Pages, Advertiser role or "
            "higher)")


def _preview_enhancements(change: Change, entity: Dict[str, Any],
                          row: Dict[str, Any],
                          warnings: List[str]) -> Optional[Dict[str, Any]]:
    """Validate an enhancement opt-out; fill row; return a token payload or None."""
    creative = entity.get('creative') or {}
    cid = str(creative.get('id') or '')
    if not cid:
        row['result'] = 'blocked: ad has no creative'
        return None
    if creative.get('product_set_id') or creative.get('template_url'):
        row['result'] = ('blocked: catalog/dynamic creative (product set or '
                         'template); duplicating template creatives is not '
                         'supported - change this ad in Ads Manager')
        return None
    if not (creative.get('object_story_id') or creative.get('object_story_spec')
            or creative.get('asset_feed_spec')):
        row['result'] = ('blocked: unsupported creative shape (no '
                         'object_story_spec, asset_feed_spec or object_story_id '
                         'to copy); change this ad in Ads Manager')
        return None

    dof = creative.get('degrees_of_freedom_spec')
    features = _features_of(dof)
    on = _enrolled_on(features)
    row['current'] = ' '.join(on) if on else \
        ('(spec unset)' if dof is None else '(none on)')

    try:
        targets = _parse_feature_targets(change.new_value)
    except ValueError as e:
        row['result'] = f'blocked: {e}'
        return None
    if targets == 'ALL_ON':
        if dof is None:
            row['result'] = (
                'blocked: this creative carries no enhancement spec, so nothing '
                'is explicitly ON (Meta defaults apply invisibly) and ALL_ON has '
                'nothing to flip. Name the features to opt out explicitly; '
                'meta_ads_get_creatives on a configured ad shows real names')
            return None
        targets = list(on)

    # The legacy bundle cannot be written since v22.0. When the operator
    # targets it (directly or via ALL_ON) it expands to its sub-features
    # (same effect per Meta's deprecation note). When it is OPT_IN but NOT
    # targeted, no copy can preserve it, so refuse rather than silently
    # changing more (or less) than the operator asked for.
    legacy_on = (features.get(LEGACY_BUNDLE) or {}).get('enroll_status') == 'OPT_IN'
    if LEGACY_BUNDLE in targets:
        targets = [t for t in targets if t != LEGACY_BUNDLE]
        targets.extend(k for k in LEGACY_BUNDLE_SUBFEATURES if k not in targets)
        warnings.append(
            'legacy standard_enhancements bundle cannot be written since v22.0; '
            'opting out of its sub-features individually instead: '
            + ' '.join(LEGACY_BUNDLE_SUBFEATURES))
    elif legacy_on:
        row['result'] = (
            'blocked: the legacy standard_enhancements bundle is OPT_IN on this '
            'creative and cannot be carried onto a copy (Meta refuses the key '
            'since v22.0), so a partial opt-out would silently change it. '
            'Include standard_enhancements in the list (it becomes explicit '
            'sub-feature opt-outs: ' + ' '.join(LEGACY_BUNDLE_SUBFEATURES)
            + ') or use ALL_ON')
        return None
    if (features.get(LEGACY_BUNDLE) or {}).get('enroll_status') == 'OPT_OUT':
        warnings.append(
            'legacy standard_enhancements is explicitly OPT_OUT; the copy '
            'preserves that as explicit sub-feature opt-outs')
    if not targets:
        row['result'] = 'no_change: nothing is explicitly ON to flip'
        return None

    new_features, flipped, already = _build_opt_out_features(dof, targets)
    if already:
        warnings.append(f"already OPT_OUT: {' '.join(already)}")
    if not flipped:
        row['result'] = 'no_change: every requested feature is already OPT_OUT'
        return None
    row['proposed'] = ' '.join(flipped)
    row['api_value'] = _canonical({k: new_features[k] for k in flipped})
    row['change'] = f'{len(flipped)} features -> OPT_OUT'
    warnings.append(
        'applies by creating an exact copy of the creative with these features '
        'opted out and switching the ad to it (Meta creatives are immutable); '
        'Meta typically re-reviews the ad and this counts as a significant '
        'edit, so the learning phase can reset')
    if creative.get('object_story_spec') and not creative.get('object_story_id'):
        warnings.append('the copy posts the same content as a new post: '
                        'likes/comments on the current post do not carry over')
    if creative.get('asset_feed_spec'):
        warnings.append('flexible creative (asset_feed_spec): the copy is '
                        'diffed field-by-field against the original before the '
                        'ad is switched; on any mismatch nothing changes')
    row['result'] = 'ready'
    return {'cid': cid, 'old_h': _spec_hash(dof), 'feats': flipped}


# ============================================================ targeting expansions

# Expansion names that may be opted out even when absent from the spec:
# Meta documents each with an explicit opt-out value AND a default-on
# behavior for supported setups, so writing the opt-out is meaningful.
# Everything else (individual_setting.* and dynamic targeting_automation
# flags like creative_audience_pairing) must already be present.
_EXPANSION_DEFAULT_ON = ('advantage_audience', 'detailed_targeting',
                         'lookalike', 'custom_audience')
_RELAXATION_KEYS = ('lookalike', 'custom_audience')
# The three containers this tool may touch; the post-write drift diff
# compares everything OUTSIDE them before vs after.
_AUTOMATION_PATHS = ('targeting_automation', 'targeting_optimization',
                     'targeting_relaxation_types')
_EXPANSION_KEY_RE = re.compile(r'(?:individual_setting\.)?[a-z0-9_]{2,64}')


def _parse_expansion_targets(new_value: Any) -> Union[str, List[str]]:
    return _parse_targets(new_value, _EXPANSION_KEY_RE,
                          'targeting_expansion_off', 'expansion names')


def _expansions_on(t: Dict[str, Any]) -> List[str]:
    """Expansion flag names explicitly ON in a targeting spec (dynamic:
    unknown automation flags are included, never allowlisted away)."""
    names: List[str] = []
    ta = t.get('targeting_automation') or {}
    if ta.get('advantage_audience') == 1:
        names.append('advantage_audience')
    for k, v in sorted(ta.items()):
        if k not in ('advantage_audience', 'individual_setting') and v == 1:
            names.append(k)
    for k, v in sorted((ta.get('individual_setting') or {}).items()):
        if v == 1:
            names.append(f'individual_setting.{k}')
    if t.get('targeting_optimization') == 'expansion_all':
        names.append('detailed_targeting')
    for k, v in sorted((t.get('targeting_relaxation_types') or {}).items()):
        if v == 1:
            names.append(k)
    return list(dict.fromkeys(names))


def _flip_expansion_off(t: Dict[str, Any], name: str) -> str:
    """Set one expansion flag OFF in-place in a targeting spec copy.

    Returns 'flipped' (was explicitly on), 'already' (explicitly off),
    'absent' (no explicit value existed; an explicit opt-out was written),
    or 'unknown' (nothing was changed: unknown name, a name present in two
    containers at once, or a value that is not a 0/1 flag - never guess,
    never clobber a shape Meta owns).
    """
    ta = t.get('targeting_automation')
    if name == 'advantage_audience':
        cur = (ta or {}).get('advantage_audience')
        if cur == 0:
            return 'already'
        if cur not in (1, None):
            return 'unknown'
        t.setdefault('targeting_automation', {})['advantage_audience'] = 0
        return 'flipped' if cur == 1 else 'absent'
    if name == 'detailed_targeting':
        cur = t.get('targeting_optimization')
        if cur == 'none':
            return 'already'
        if cur not in ('expansion_all', None):
            return 'unknown'
        t['targeting_optimization'] = 'none'
        return 'flipped' if cur == 'expansion_all' else 'absent'
    if name.startswith('individual_setting.'):
        key = name.split('.', 1)[1]
        ind = (ta or {}).get('individual_setting') or {}
        if key not in ind or ind[key] not in (0, 1):
            return 'unknown'
        if ind[key] == 0:
            return 'already'
        t['targeting_automation']['individual_setting'][key] = 0
        return 'flipped'
    # Dynamic names resolve by where they actually exist; the relaxation
    # container is NOT allowlisted (the fleet grows undocumented keys).
    relax = t.get('targeting_relaxation_types') or {}
    in_relax = name in relax
    in_ta = isinstance(ta, dict) and name in ta and name != 'individual_setting'
    if in_relax and in_ta:
        return 'unknown'  # ambiguous across containers - refuse, never guess
    if in_relax:
        if relax[name] not in (0, 1):
            return 'unknown'
        if relax[name] == 0:
            return 'already'
        t['targeting_relaxation_types'][name] = 0
        return 'flipped'
    if in_ta:
        if ta[name] not in (0, 1):
            return 'unknown'
        if ta[name] == 0:
            return 'already'
        ta[name] = 0
        return 'flipped'
    if name in _RELAXATION_KEYS:
        # Documented default-on opt-outs may be written even when absent.
        t.setdefault('targeting_relaxation_types', {})[name] = 0
        return 'absent'
    return 'unknown'


def _expansion_value(t: Dict[str, Any], name: str) -> Any:
    """Current explicit value of an expansion flag (None = absent/ambiguous)."""
    ta = t.get('targeting_automation') or {}
    relax = t.get('targeting_relaxation_types') or {}
    if name == 'advantage_audience':
        return ta.get('advantage_audience')
    if name == 'detailed_targeting':
        return t.get('targeting_optimization')
    if name.startswith('individual_setting.'):
        return (ta.get('individual_setting') or {}).get(name.split('.', 1)[1])
    in_relax = name in relax
    in_ta = name in ta and name != 'individual_setting'
    if in_relax and in_ta:
        return None
    if in_relax:
        return relax.get(name)
    return ta.get(name) if in_ta else None


def _is_off_value(name: str, value: Any) -> bool:
    return value == 'none' if name == 'detailed_targeting' else value == 0


def _automation_view(t: Dict[str, Any]) -> Dict[str, Any]:
    """Just the automation containers of a spec (for the api_value column)."""
    return {k: t[k] for k in _AUTOMATION_PATHS if k in t}


def _strip_automation(t: Dict[str, Any], drop_age_range: bool) -> Dict[str, Any]:
    """Everything the tool must NOT change: the spec minus the automation
    containers (and minus age_range when advantage_audience was flipped -
    the one documented coupling, warned about at preview)."""
    out = {k: v for k, v in t.items() if k not in _AUTOMATION_PATHS}
    if drop_age_range:
        out.pop('age_range', None)
    return out


def _preview_targeting_expansion(change: Change, entity: Dict[str, Any],
                                 row: Dict[str, Any],
                                 warnings: List[str]) -> Optional[Dict[str, Any]]:
    """Validate a targeting expansion opt-out; fill row; return a token payload."""
    t = entity.get('targeting')
    if not isinstance(t, dict) or not t:
        row['result'] = ('blocked: the ad set returned no targeting spec; '
                         'refusing to write one blindly')
        return None
    campaign = entity.get('campaign') or {}
    if str(campaign.get('buying_type') or '').upper() == 'RESERVED':
        row['result'] = ('blocked: reservation (reach & frequency) buying; Meta '
                         'does not support targeting automation in reservation '
                         'flows - change this ad set in Ads Manager if at all')
        return None

    on = _expansions_on(t)
    ta = t.get('targeting_automation') or {}
    aa = ta.get('advantage_audience')
    row['current'] = ' '.join(on) if on else \
        ('(automation unset)' if 'targeting_automation' not in t else '(none on)')

    try:
        targets = _parse_expansion_targets(change.new_value)
    except ValueError as e:
        row['result'] = f'blocked: {e}'
        return None
    if targets == 'ALL_ON':
        if not on:
            if aa is None:
                row['result'] = (
                    'blocked: no expansion flag is explicitly ON and '
                    'advantage_audience is UNSET (Meta defaults apply '
                    'invisibly), so ALL_ON has nothing to flip. Name '
                    "'advantage_audience' (or other flags) explicitly to "
                    'write explicit opt-outs')
            else:
                row['result'] = 'no_change: nothing is explicitly ON to flip'
            return None
        targets = list(on)

    new_t = copy.deepcopy(t)
    flipped: List[str] = []
    already: List[str] = []
    unset: List[str] = []
    for name in targets:
        state = _flip_expansion_off(new_t, name)
        if state == 'flipped':
            flipped.append(name)
        elif state == 'already':
            already.append(name)
        elif state == 'absent':
            if name not in _EXPANSION_DEFAULT_ON:
                row['result'] = f'blocked: {name} is not present on this ad set'
                return None
            unset.append(name)
        else:
            known = list(dict.fromkeys(
                on + [f'individual_setting.{k}'
                      for k in (ta.get('individual_setting') or {})]
                + list(_EXPANSION_DEFAULT_ON)))
            row['result'] = (f"blocked: cannot opt out '{name}' (unknown name, "
                             "present in two containers at once, or not a 0/1 "
                             f"flag); this ad set accepts: {' '.join(known)}")
            return None
    if already:
        warnings.append(f"already OFF: {' '.join(already)}")
    if unset:
        warnings.append(
            f"currently UNSET (Meta defaults may apply): {' '.join(unset)}; "
            'this writes an explicit opt-out. Meta refuses some flags on '
            'unsupported objectives - the apply error will say so')
    changed = flipped + unset
    if not changed:
        row['result'] = 'no_change: every requested flag is already OFF'
        return None

    row['proposed'] = ' '.join(changed)
    row['api_value'] = _canonical(_automation_view(new_t))
    row['change'] = f'{len(changed)} expansion flags -> OFF'
    warnings.append(
        'applies by re-writing the full targeting spec with ONLY these flags '
        'changed, then verifying the flags read back off and nothing else '
        'visible to the API moved; Meta counts targeting changes as a '
        'significant edit, so the learning phase can reset')
    if 'advantage_audience' in changed and t.get('age_range'):
        warnings.append(
            f"age: the Advantage+ age suggestion {t['age_range']} stops "
            f"applying; the hard range stays {t.get('age_min')}-{t.get('age_max')} "
            '- adjust ages in Ads Manager if the client wants the narrow range')
    cats = [c for c in (campaign.get('special_ad_categories') or []) if c != 'NONE']
    if cats:
        warnings.append(f"special ad category {' '.join(cats)}: Meta restricts "
                        'targeting options for this campaign; explicit opt-outs '
                        'are still accepted per v26 but delivery stays constrained')
    row['result'] = 'ready'
    return {'th': _spec_hash(t), 'tg': changed}


def _preview_multi_share(change: Change, entity: Dict[str, Any],
                         row: Dict[str, Any],
                         warnings: List[str]) -> Optional[Dict[str, Any]]:
    """Validate a carousel auto-ordering opt-out; fill row; return a payload."""
    creative = entity.get('creative') or {}
    cid = str(creative.get('id') or '')
    if not cid:
        row['result'] = 'blocked: ad has no creative'
        return None
    if creative.get('product_set_id') or creative.get('template_url'):
        row['result'] = ('blocked: catalog/dynamic creative (product set or '
                         'template); change this ad in Ads Manager')
        return None
    if creative.get('object_story_id'):
        row['result'] = ('blocked: the creative references an existing post '
                         '(object_story_id); the carousel flag lives on the '
                         'post itself and cannot be changed by copying the '
                         'creative - republish the ad in Ads Manager')
        return None
    link = (creative.get('object_story_spec') or {}).get('link_data') or {}
    children = link.get('child_attachments') or []
    if not children:
        row['result'] = ('blocked: not a link_data carousel (no '
                         'child_attachments); multi_share_optimized does not '
                         'apply to this creative')
        return None

    mso = link.get('multi_share_optimized')
    row['current'] = 'ON(default)' if mso is None else ('ON' if mso else 'OFF')
    if str(change.new_value).strip().lower() != 'off':
        row['result'] = ("blocked: new_value must be 'off' "
                         '(this tool only turns auto-ordering off, never on)')
        return None
    if mso is False:
        row['result'] = 'no_change: carousel auto-ordering is already OFF'
        return None
    if len(children) > 5:
        row['result'] = (f'blocked: the carousel has {len(children)} cards; '
                         'with auto-ordering off Meta allows at most 5 - trim '
                         'the cards in Ads Manager first')
        return None
    dof = creative.get('degrees_of_freedom_spec')
    if (_features_of(dof).get(LEGACY_BUNDLE) or {}).get('enroll_status') == 'OPT_IN':
        row['result'] = ('blocked: the legacy standard_enhancements bundle is '
                         'OPT_IN on this creative and cannot be carried onto a '
                         'copy; opt the enhancements out first '
                         "(enhancements_off with 'standard_enhancements' or "
                         "'ALL_ON'), then re-preview this change")
        return None

    row['proposed'] = 'OFF'
    row['api_value'] = 'multi_share_optimized=false'
    row['change'] = 'carousel auto-order -> OFF'
    warnings.append(
        'applies by creating an exact copy of the creative with '
        'multi_share_optimized=false and switching the ad to it (Meta '
        'creatives are immutable); every enhancement opt-out on the creative '
        'is carried over unchanged. Meta typically re-reviews the ad and this '
        'counts as a significant edit, so the learning phase can reset')
    warnings.append('the copy posts the same content as a new post: '
                    'likes/comments on the current post do not carry over')
    row['result'] = 'ready'
    return {'cid': cid, 'osh': _spec_hash(creative.get('object_story_spec')),
            'dh': _spec_hash(dof)}


# ============================================================ preview

def _date_param(entity_type: str) -> str:
    return 'stop_time' if entity_type == 'campaign' else 'end_time'


def _fetch_entity(client: FacebookAdsClient, change_type: str, entity_id: str,
                  expand: bool = False, field: str = '') -> Dict[str, Any]:
    if change_type == 'campaign':
        fields = _CAMPAIGN_FIELDS
    elif change_type == 'ad':
        fields = _AD_FIELDS
    elif field == 'targeting_expansion_off':
        fields = _ADSET_FIELDS_TARGETING if expand else _ADSET_FIELDS + ['targeting']
    else:
        fields = _ADSET_FIELDS_EXPANDED if expand else _ADSET_FIELDS
    return client.get_object(entity_id, fields)


def _account_info(client: FacebookAdsClient, account_id: str,
                  cache: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    key = account_id.removeprefix('act_')
    if key not in cache:
        cache[key] = client.get_object(f"act_{key}", ['currency', 'timezone_name'])
    return cache[key]


def _check_product_set(client: FacebookAdsClient, entity: Dict[str, Any],
                       cache: Dict[str, Optional[str]],
                       warnings: List[str]) -> None:
    """Warn when the token cannot read the ad set's catalog product set.

    Meta revalidates promoted_object on EVERY ad set update (an
    end_time-only POST fails with 'product set invalid' when the system
    user lacks catalog access), so without this check the failure only
    surfaces at apply time and burns the operator's code. VERIFIED LIVE
    2026-11-27: this exact GET fails (code 100 subcode 33) while the
    catalog is unassigned and flips to success the moment the catalog
    asset is granted to the write system user, with no other change.
    Transient failures (rate limit, network) warn WITHOUT the access
    guidance so the operator is never sent to Business Settings for a
    problem that is not there.
    """
    ps_id = str((entity.get('promoted_object') or {}).get('product_set_id') or '')
    if not ps_id:
        return
    if ps_id not in cache:
        try:
            client.get_object(ps_id, ['id'])
            cache[ps_id] = None
        except FacebookAPIError as e:
            if e.code is None or e.code in (4, 17, 613, 80004):
                cache[ps_id] = (f"could not check product set {ps_id} "
                                f"(transient error {e.code}); re-preview to recheck")
            else:
                cache[ps_id] = (
                    f"catalog: promotes product set {ps_id}, which the write "
                    f"token cannot read (error {e.code}); Meta revalidates it "
                    "on every update, so applying will fail until the write "
                    "system user is granted access to the catalog in Business "
                    "Settings > Users > System users > Add assets > Catalogs")
        except Exception as e:
            cache[ps_id] = (f"could not check product set {ps_id} "
                            f"({type(e).__name__}); re-preview to recheck")
    if cache[ps_id]:
        warnings.append(cache[ps_id])


def _preview_budget(change: Change, entity: Dict[str, Any], currency: str,
                    row: Dict[str, Any], warnings: List[str]) -> Optional[Dict[str, Any]]:
    """Validate a budget change; fill row; return a token payload or None."""
    field = change.field
    other = 'lifetime_budget' if field == 'daily_budget' else 'daily_budget'
    raw_old = entity.get(field)
    row['current'] = _units_str(raw_old, currency) if raw_old is not None else ''

    if raw_old is None:
        if entity.get(other) is not None:
            row['result'] = (f"blocked: uses a {other.replace('_', ' ')} "
                             f"({currency} {_units_str(entity[other], currency)}); refusing to "
                             f"set {field} - that would switch the pacing model. "
                             f"Change {other} instead.")
        elif change.entity_type == 'adset' and any(
                (entity.get('campaign') or {}).get(k) is not None
                for k in ('daily_budget', 'lifetime_budget')):
            cid = (entity.get('campaign') or {}).get('id')
            row['result'] = (f"blocked: budget is managed by its campaign {cid} "
                             "(Advantage campaign budget); change the campaign instead")
        elif change.entity_type == 'campaign':
            row['result'] = ("blocked: no campaign-level budget - budgets sit on its "
                             "ad sets; list them with the read MCP and change those")
        else:
            row['result'] = f"blocked: ad set has no {field} set; this tool never adds one"
        return None

    try:
        units_new = float(change.new_value)
        minor_new = _to_minor(units_new, currency)
    except (TypeError, ValueError) as e:
        row['result'] = f"blocked: {e}"
        return None

    minor_old = int(raw_old)
    if minor_old <= 0:
        row['result'] = f"blocked: current {field} is {raw_old!r}; refusing to change it"
        return None
    row['proposed'] = _units_str(minor_new, currency)
    row['api_value'] = str(minor_new)
    if minor_new == minor_old:
        row['result'] = 'no_change: already at this value'
        return None

    factor = minor_new / minor_old
    row['change'] = f"{(factor - 1) * 100:+.0f}%"
    units_val = minor_new / _offset(currency)
    # Offset-1 currencies carry roughly 100x denominations (KRW, JPY, CLP...),
    # so unit-denominated guards scale up by 100 to stay meaningful there.
    guard_scale = 100 if _offset(currency) == 1 else 1
    cap = (MAX_DAILY_UNITS if field == 'daily_budget' else MAX_LIFETIME_UNITS) * guard_scale
    ceiling = HARD_CEILING_UNITS * guard_scale

    if units_val >= ceiling:
        row['result'] = (f"blocked: {currency} {units_val:,.0f} is at or above the hard "
                         f"ceiling of {ceiling:,.0f} and is never applied (typo guard)")
        return None
    if factor > MAX_CHANGE_FACTOR or factor < 1 / MAX_CHANGE_FACTOR:
        if not change.override:
            row['result'] = (f"blocked: x{factor:.2f} the current budget, outside the "
                             f"x{MAX_CHANGE_FACTOR:g} safety guard. If the human really "
                             "wants this, re-run preview with override=true")
            return None
        warnings.append(f"override accepted: x{factor:.2f} the current budget")
    if units_val > cap:
        if not change.override:
            row['result'] = (f"blocked: above the {cap:g} {currency} cap for {field}; "
                             "re-run preview with override=true after the human confirms")
            return None
        warnings.append(f"override accepted: above the {cap:g} {currency} cap")
    if 2 <= factor or factor <= 0.5:
        warnings.append(f"large change: x{factor:.2f}")

    row['result'] = 'ready'
    return {'old': str(raw_old), 'new': str(minor_new)}


def _preview_end_date(change: Change, entity: Dict[str, Any], currency: str,
                      tzname: Optional[str], client: FacebookAdsClient,
                      row: Dict[str, Any], warnings: List[str]) -> Optional[Dict[str, Any]]:
    """Validate an end-date change; fill row; return a token payload or None."""
    param = _date_param(change.entity_type)
    raw_old = entity.get(param)
    old_dt = _parse_meta_time(raw_old)
    row['current'] = old_dt.isoformat() if old_dt else '(none)'

    if old_dt is None:
        if raw_old:
            row['current'] = str(raw_old)
            row['result'] = (f"blocked: could not parse the existing {param} "
                             f"{raw_old!r}; refusing to change it blindly")
        else:
            row['result'] = (f"blocked: no existing {param} on this "
                             f"{change.entity_type}; this tool only changes existing "
                             "end dates, it does not add one (that would silently "
                             "give an evergreen run a stop)")
        return None

    tz, tz_warning = _account_tz(tzname)
    if tz_warning:
        warnings.append(tz_warning)
    try:
        new_dt = _parse_end_date(str(change.new_value), tz)
    except ValueError as e:
        row['result'] = f"blocked: {e}"
        return None

    new_iso = new_dt.isoformat()
    row['proposed'] = new_iso
    row['api_value'] = new_iso
    now = datetime.now(timezone.utc)

    if new_dt <= now:
        row['result'] = "blocked: end date is in the past"
        return None
    start_dt = _parse_meta_time(entity.get('start_time'))
    if start_dt and new_dt <= start_dt:
        row['result'] = f"blocked: end date is before the start time ({start_dt.isoformat()})"
        return None
    if abs((new_dt - old_dt).total_seconds()) < 60:
        row['result'] = 'no_change: already ends at this time'
        return None

    delta_days = (new_dt - old_dt).total_seconds() / 86400
    row['change'] = f"{delta_days:+.1f}d"
    if new_dt < old_dt:
        warnings.append(f"shortens the run by {-delta_days:.1f} days")
    if (new_dt - now).days > 730:
        warnings.append("end date is more than 2 years out - check the year")
    if entity.get('lifetime_budget') is not None:
        warnings.append(
            f"lifetime budget {currency} {_units_str(entity['lifetime_budget'], currency)} "
            "re-paces across the new window")
    if change.entity_type == 'campaign':
        try:
            # All statuses: paused ad sets schedule-drive the campaign too.
            adsets = client.get_ad_sets(
                entity.get('account_id', ''), campaign_id=str(entity['id']),
                extra_fields=['end_time'],
            ).get('data', [])
            own_ends = sorted(
                ((str(a.get('id')), dt) for a in adsets
                 if (dt := _parse_meta_time(a.get('end_time')))),
                key=lambda pair: pair[1])
            if own_ends and len(own_ends) == len(adsets):
                # Verified live: in this shape Meta accepts the stop_time
                # write with success:true and changes nothing, so redirect
                # instead of letting an apply end in verify_failed.
                shown = ' '.join(i for i, _ in own_ends[:10])
                more = f" (+{len(own_ends) - 10} more)" if len(own_ends) > 10 else ''
                row['result'] = (
                    f"blocked: all {len(own_ends)} ad sets carry their own "
                    f"end_time (earliest {own_ends[0][1].isoformat()[:16]}), so "
                    "this campaign's stop_time is derived from them and Meta "
                    "silently ignores direct writes to it. Change end_date on "
                    f"the ad sets instead: {shown}{more}")
                return None
            if own_ends:
                warnings.append(
                    f"{len(own_ends)} of {len(adsets)} ad sets have their own "
                    f"end_time (earliest {own_ends[0][1].isoformat()[:16]}); "
                    "campaign stop_time does not move those - change their "
                    "end_date too if they should follow")
        except Exception as e:  # advisory only - never block on a failed check
            warnings.append(f"could not check ad set end times: {_error_message(e)}")

    row['result'] = 'ready'
    return {'old': raw_old or None, 'new': new_iso}


@mcp.tool(name="meta_ads_preview_changes",
          annotations={"title": "Preview Meta Budget / End-Date / Advantage+ Changes (read-only)",
                       "readOnlyHint": True, "destructiveHint": False,
                       "idempotentHint": True, "openWorldHint": True},
          output_schema=None)
def meta_ads_preview_changes(
    changes: List[Change],
    format: Format = "compact",
) -> str:
    """Diff proposed budget / end-date / Advantage+ opt-out changes against live values. Step 1 of 2.

    Args:
        changes: Up to 50 of {entity_type: 'campaign'|'adset'|'ad', entity_id,
            field: 'daily_budget'|'lifetime_budget'|'end_date'|
            'enhancements_off'|'targeting_expansion_off'|
            'multi_share_optimized_off', new_value, override}. Budgets in
            ACCOUNT CURRENCY UNITS (515.5 = CHF 515.50), never cents;
            end_date 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM' in the account
            timezone (defaults to 23:59) and belongs on AD SETS (campaign
            stop_time is derived). enhancements_off pairs with 'ad'
            (new_value: feature keys or 'ALL_ON'); targeting_expansion_off
            pairs with 'adset' (new_value: expansion names or 'ALL_ON');
            multi_share_optimized_off pairs with 'ad' (new_value: 'off').
            Semantics in the server instructions.
        format: 'compact' (CSV, default) or 'json'.

    Returns:
        Summary counts, then one row per change: current, proposed,
        api_value (the raw value that would be sent), change, result
        (ready / blocked / no_change), warnings, change_token (valid 15
        minutes, bound to the exact old->new values).
    """
    try:
        if not changes:
            raise ValueError("changes must contain at least one item")
        if len(changes) > MAX_CHANGES_PER_CALL:
            raise ValueError(f"changes is capped at {MAX_CHANGES_PER_CALL} per call; "
                             "split the batch")
        seen = set()
        for c in changes:
            key = (c.entity_id, c.field)
            if key in seen:
                raise ValueError(f"duplicate change for {c.entity_type} {c.entity_id} "
                                 f"field {c.field}; one change per entity+field per batch")
            seen.add(key)

        client = _get_client()
        accounts: Dict[str, Dict[str, Any]] = {}
        product_sets: Dict[str, Optional[str]] = {}
        pages_cache: Dict[str, Any] = {}
        rows: List[Dict[str, Any]] = []
        counts = {'ready': 0, 'blocked': 0, 'no_change': 0}
        catalog_warned = 0  # ready rows whose apply is expected to fail
        # Without a configured password nothing can ever be applied, and
        # configuring it later changes the signing key (invalidating any
        # token minted now), so the preview degrades to a dry run.
        can_apply = bool(_totp_secrets() or os.getenv('META_WRITE_PASSWORD'))

        for change in changes:
            row: Dict[str, Any] = {
                'entity': change.entity_type, 'id': str(change.entity_id),
                'name': None, 'status': None, 'field': change.field,
                'currency': None, 'current': None, 'proposed': None,
                'api_value': None, 'change': None, 'result': None,
                'warnings': None, 'change_token': None,
            }
            warnings: List[str] = []
            payload_core: Optional[Dict[str, Any]] = None
            try:
                allowed = _FIELD_ENTITIES[change.field]
                if change.entity_type not in allowed:
                    row['result'] = (
                        f"blocked: field '{change.field}' pairs only with "
                        f"entity_type {' / '.join(repr(a) for a in allowed)}")
                else:
                    entity = _fetch_entity(client, change.entity_type,
                                           str(change.entity_id), expand=True,
                                           field=change.field)
                    row['name'] = entity.get('name')
                    status = entity.get('effective_status')
                    row['status'] = status
                    account = _account_info(client, str(entity.get('account_id', '')), accounts)
                    currency = account.get('currency') or ''
                    row['currency'] = currency

                    if status in _DEAD_STATUSES:
                        row['result'] = f"blocked: entity is {status} and cannot be changed"
                    else:
                        if status and status != 'ACTIVE':
                            warnings.append(f"entity is {status}")
                        if change.entity_type == 'adset':
                            _check_product_set(client, entity, product_sets, warnings)
                        if change.entity_type == 'ad':
                            _check_page_access(client, entity.get('creative') or {},
                                               pages_cache, warnings)
                        if change.field == 'end_date':
                            payload_core = _preview_end_date(
                                change, entity, currency, account.get('timezone_name'),
                                client, row, warnings)
                        elif change.field == 'enhancements_off':
                            payload_core = _preview_enhancements(
                                change, entity, row, warnings)
                        elif change.field == 'targeting_expansion_off':
                            payload_core = _preview_targeting_expansion(
                                change, entity, row, warnings)
                        elif change.field == 'multi_share_optimized_off':
                            payload_core = _preview_multi_share(
                                change, entity, row, warnings)
                        else:
                            payload_core = _preview_budget(
                                change, entity, currency, row, warnings)
            except FacebookAPIError as e:
                row['result'] = f"blocked: {_error_message(e)}"
            except Exception as e:  # one bad row must never kill the batch
                row['result'] = f"blocked: unexpected error: {e}"

            if payload_core is not None:
                if can_apply:
                    payload = {'v': 1, 't': change.entity_type,
                               'id': str(change.entity_id), 'f': change.field,
                               'cur': row['currency'], 'iat': int(time.time()),
                               **payload_core}
                    row['change_token'] = _make_token(payload)
                counts['ready'] += 1
                if any(w.startswith(('catalog:', 'page:')) for w in warnings):
                    catalog_warned += 1
            elif str(row['result'] or '').startswith('no_change'):
                counts['no_change'] += 1
            else:
                counts['blocked'] += 1
            row['warnings'] = SEP.join(warnings) if warnings else None
            rows.append(row)

        header = dict(counts)
        header['token_ttl'] = f"{TOKEN_TTL_SECONDS // 60}min"
        if not can_apply:
            note = ("apply disabled: no approval secret (META_WRITE_TOTP_SECRET(S) "
                    "or META_WRITE_PASSWORD) is configured in the server environment, "
                    "so no change_tokens were issued; this preview is a dry run only")
        elif counts['ready']:
            ask = ("the current one-time code from the human's authenticator app"
                   if _totp_secrets() else "the write password typed by the human")
            note = ("apply: show this diff to the human, then call "
                    f"meta_ads_apply_changes with the change_token values and {ask}")
            if catalog_warned:
                note += (f". CAUTION: {catalog_warned} ready row(s) carry a "
                         "catalog or page access warning and are expected to "
                         "FAIL at apply; fix the asset access first so the "
                         "one-time code is not burned on a doomed batch")
        else:
            note = None
        logger.info("preview n=%d ready=%d blocked=%d no_change=%d accounts=%s",
                    len(changes), counts['ready'], counts['blocked'],
                    counts['no_change'], ','.join(sorted(accounts)) or '-')
        if format == "json":
            out: Dict[str, Any] = {**header}
            if note:
                out['note'] = note
            out['rows'] = rows
            return _json(out)
        keep = ['entity', 'id', 'name', 'status', 'field', 'currency', 'current',
                'proposed', 'api_value', 'change', 'result', 'warnings', 'change_token']
        return _lines(_kv(header), note, _csv(rows, keep=keep))
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(_error_message(e)) from e


# ============================================================ apply

# One-time codes already used, kept briefly so a code can never approve two
# batches even inside its validity window (per-process; a multi-instance
# deployment should keep instances at 1 or accept the residual window).
_used_codes: Dict[str, float] = {}
USED_CODE_TTL_SECONDS = 300


def _totp_secrets() -> List[Tuple[str, str]]:
    """(operator_name, base32_secret) pairs from the environment.

    META_WRITE_TOTP_SECRET holds a single unnamed secret ('operator');
    META_WRITE_TOTP_SECRETS holds per-operator pairs 'name:SECRET,name:SECRET'
    so each approval is attributed and operators can be revoked individually.
    """
    pairs: List[Tuple[str, str]] = []
    single = os.getenv('META_WRITE_TOTP_SECRET')
    if single:
        pairs.append(('operator', single.strip()))
    for entry in (os.getenv('META_WRITE_TOTP_SECRETS') or '').split(','):
        name, _, secret = entry.strip().partition(':')
        if name and secret:
            pairs.append((name.strip(), secret.strip()))
    return pairs


def _auth_failure(message: str) -> ToolError:
    """Log, throttle, and build the error for a rejected approval attempt."""
    logger.warning("approval rejected: %s", message.split(' - ')[0])
    time.sleep(AUTH_FAILURE_DELAY_SECONDS)
    return ToolError(message)


def _check_auth(approval_code: str) -> Optional[str]:
    """Validate the human's approval: TOTP when configured, else password.

    Returns the approving operator's name for TOTP, None for password.
    """
    secrets_list = _totp_secrets()
    password = os.getenv('META_WRITE_PASSWORD') or ''
    if secrets_list:
        code = (approval_code or '').strip().replace(' ', '')
        now = time.time()
        for used, t in list(_used_codes.items()):
            if now - t > USED_CODE_TTL_SECONDS:
                del _used_codes[used]
        matched: Optional[str] = None
        usable = 0
        for name, secret in secrets_list:
            try:
                totp = pyotp.TOTP(secret)
                usable += 1
                if totp.verify(code, valid_window=TOTP_VALID_WINDOW):
                    matched = name
                    break
            except Exception:
                continue  # one malformed secret entry must not break the others
        if usable == 0:
            raise ToolError(
                "TOTP misconfigured: no configured secret is valid base32. "
                "Check META_WRITE_TOTP_SECRET / META_WRITE_TOTP_SECRETS in the "
                "server environment (pairs belong in the plural variable as "
                "'name:SECRET,name:SECRET'). Nothing was applied.")
        if matched is None:
            raise _auth_failure("invalid one-time code - ask the human operator for "
                                "the current code from their authenticator app. "
                                "Nothing was applied.")
        replay_key = f"{matched}:{code}"
        if replay_key in _used_codes:
            raise _auth_failure("this one-time code was already used - ask the human "
                                "for a fresh code. Nothing was applied.")
        _used_codes[replay_key] = now
        return matched
    if not password:
        raise ToolError("applying changes is disabled: neither META_WRITE_TOTP_SECRET(S) "
                        "nor META_WRITE_PASSWORD is configured in the server environment")
    if not approval_code or not hmac.compare_digest(approval_code.encode(),
                                                    password.encode()):
        raise _auth_failure("incorrect write password - ask the human operator to "
                            "type it. Nothing was applied.")
    return None


def _swap_to_copy(client: FacebookAdsClient, eid: str, ad: Dict[str, Any],
                  expected_creative: Dict[str, Any], create_data: Dict[str, Any],
                  intended_features: Dict[str, Any], field: str,
                  row: Dict[str, Any], batch_id: str) -> Optional[Tuple[str, List[str]]]:
    """Create a creative copy, verify it, swap the ad to it, verify the swap.

    Shared by every field that changes something on an immutable creative.
    expected_creative is what the copy MUST read back as (content-wise);
    intended_features is the full enhancement spec the copy must carry.
    Returns (new creative id, features absent on read-back) on success,
    None otherwise with row filled; the ad is untouched on every pre-swap
    failure (the copy is discarded).
    """
    live_cid = str((ad.get('creative') or {}).get('id') or '')
    created = client.create_ad_creative(str(ad.get('account_id') or ''), create_data)
    new_id = str(created.get('id') or '')
    if not new_id:
        row['status'] = 'error'
        row['detail'] = f'creative creation returned no id: {created!r}'
        return None

    try:
        new_creative = client.get_object(new_id, _CREATIVE_FIELDS.split(','))
        mismatch = _content_mismatch(expected_creative, new_creative)
        read_back = _features_of(new_creative.get('degrees_of_freedom_spec'))
        # Verify the WHOLE intended spec, not just the targets: a carried
        # entry that comes back OPT_IN would re-enable a feature the
        # operator already had off.
        still_on = [k for k, v in intended_features.items()
                    if v.get('enroll_status') == 'OPT_OUT'
                    and (read_back.get(k) or {}).get('enroll_status') == 'OPT_IN']
        absent = [k for k in intended_features if k not in read_back]
    except Exception:
        # Nothing was switched yet, so discarding the copy is always safe here.
        _discard_creative(client, new_id)
        raise
    if mismatch:
        _discard_creative(client, new_id)
        row['status'] = 'copy_mismatch'
        row['detail'] = (f'copy verification failed on {mismatch}: the new '
                         f'creative does not match the intended result, so the '
                         f'ad was NOT switched (copy {new_id} marked deleted)')
        logger.warning('copy_mismatch ad %s creative %s copy %s field %s batch=%s',
                       eid, live_cid, new_id, mismatch, batch_id)
        return None
    if still_on:
        _discard_creative(client, new_id)
        row['status'] = 'error'
        row['detail'] = (f"Meta returned the copy with {' '.join(still_on)} "
                         'OPT_IN although OPT_OUT was sent; the ad was NOT switched')
        return None

    client.update_object(eid, {'creative': json.dumps({'creative_id': new_id})})
    verify = client.get_object(eid, ['id', 'creative{id}'])
    verify_cid = str((verify.get('creative') or {}).get('id') or '')
    if verify_cid != new_id:
        # The copy is deliberately NOT discarded here: Meta may have accepted
        # the swap with delayed propagation, and deleting a creative an ad
        # might now be using would break the ad. The orphan is named in the
        # log and output so it can be cleaned up manually if the swap truly
        # failed.
        row['status'] = 'verify_failed'
        row['detail'] = (f'post-write read shows creative {verify_cid or "?"}, '
                         f'expected {new_id}; Meta may have silently refused the '
                         f'swap (copy {new_id} was kept in case the swap lands late)')
        logger.warning('verify_failed ad %s "%s" act=%s %s: '
                       'post-write creative %r, expected %r batch=%s',
                       eid, ad.get('name') or '?', ad.get('account_id') or '?',
                       field, verify_cid, new_id, batch_id)
        return None
    return new_id, absent


def _apply_enhancements(client: FacebookAdsClient, payload: Dict[str, Any],
                        row: Dict[str, Any], approver: Optional[str],
                        batch_id: str) -> None:
    """Apply one previewed enhancement opt-out: copy, verify, swap, verify.

    Order of safety checks (each one leaves the ad untouched on failure):
    already-applied -> optimistic lock (creative id + spec hash) -> create
    copy -> content diff old vs new -> enrollment check on the copy -> swap
    the ad -> post-write verification that the ad points at the copy.
    """
    eid = payload['id']
    cid, old_h = str(payload['cid']), str(payload['old_h'])
    feats = [str(f) for f in payload['feats']]
    ad = _fetch_entity(client, 'ad', eid)
    row['name'] = ad.get('name')
    creative = ad.get('creative') or {}
    live_cid = str(creative.get('id') or '')
    live_dof = creative.get('degrees_of_freedom_spec')
    on_now = _enrolled_on(_features_of(live_dof))
    row['previous'] = ' '.join(on_now) if on_now else '(none on)'

    if _all_off(live_dof, feats):
        row['applied'] = ' '.join(feats)
        row['status'] = 'already_applied'
        row['detail'] = f'creative {live_cid} already has every target OPT_OUT'
        return
    if live_cid != cid or _spec_hash(live_dof) != old_h:
        row['status'] = 'stale'
        row['detail'] = ('the ad creative or its enhancement spec changed since '
                         'the preview; re-run meta_ads_preview_changes')
        return

    new_features, flipped, _ = _build_opt_out_features(live_dof, feats)
    create_data = _creative_copy_payload(creative)
    create_data['degrees_of_freedom_spec'] = json.dumps(
        _dof_carry(live_dof, new_features))
    result = _swap_to_copy(client, eid, ad, creative, create_data, new_features,
                           'enhancements_off', row, batch_id)
    if result is None:
        return
    new_id, absent = result

    row['applied'] = ' '.join(flipped)
    row['status'] = 'applied'
    detail = f'creative {live_cid} -> {new_id}'
    if absent:
        detail += (f"; note: {' '.join(absent)} came back unset on the copy "
                   '(Meta drops entries it deems inapplicable)')
    row['detail'] = detail
    logger.info('applied ad %s "%s" act=%s enhancements_off: %s OPT_OUT '
                'creative %s -> %s approved_by=%s batch=%s',
                eid, ad.get('name') or '?', ad.get('account_id') or '?',
                ' '.join(flipped), live_cid, new_id,
                approver or 'password', batch_id)


def _apply_multi_share(client: FacebookAdsClient, payload: Dict[str, Any],
                       row: Dict[str, Any], approver: Optional[str],
                       batch_id: str) -> None:
    """Apply one previewed carousel auto-ordering opt-out via copy and swap.

    The copy is the original creative with ONLY link_data.multi_share_optimized
    forced to false; the full enhancement spec is carried over (normalized the
    same way enhancement copies are), so this can never undo an earlier
    enhancements_off.
    """
    eid = payload['id']
    cid = str(payload['cid'])
    osh, dh = str(payload['osh']), str(payload['dh'])
    ad = _fetch_entity(client, 'ad', eid)
    row['name'] = ad.get('name')
    creative = ad.get('creative') or {}
    live_cid = str(creative.get('id') or '')
    oss = creative.get('object_story_spec') or {}
    link = oss.get('link_data') or {}
    mso = link.get('multi_share_optimized')
    row['previous'] = 'ON(default)' if mso is None else ('ON' if mso else 'OFF')

    if mso is False:
        row['applied'] = 'multi_share_optimized'
        row['status'] = 'already_applied'
        row['detail'] = f'creative {live_cid} already has carousel auto-ordering OFF'
        return
    live_dof = creative.get('degrees_of_freedom_spec')
    if (live_cid != cid or _spec_hash(creative.get('object_story_spec')) != osh
            or _spec_hash(live_dof) != dh):
        row['status'] = 'stale'
        row['detail'] = ('the ad creative or its specs changed since the '
                         'preview; re-run meta_ads_preview_changes')
        return
    if not link.get('child_attachments'):
        row['status'] = 'error'
        row['detail'] = 'creative is no longer a link_data carousel; re-preview'
        return

    expected = copy.deepcopy(creative)
    expected['object_story_spec']['link_data']['multi_share_optimized'] = False
    create_data = _creative_copy_payload(expected)
    intended_features: Dict[str, Any] = {}
    if live_dof is not None:
        # Same normalization as enhancement copies: the unsendable legacy
        # bundle key is dropped, an OPT_OUT bundle becomes explicit
        # sub-feature opt-outs (an OPT_IN bundle was blocked at preview).
        intended_features, _, _ = _build_opt_out_features(live_dof, [])
        create_data['degrees_of_freedom_spec'] = json.dumps(
            _dof_carry(live_dof, intended_features))
    result = _swap_to_copy(client, eid, ad, expected, create_data,
                           intended_features, 'multi_share_optimized_off',
                           row, batch_id)
    if result is None:
        return
    new_id, absent = result

    row['applied'] = 'multi_share_optimized'
    row['status'] = 'applied'
    detail = f'creative {live_cid} -> {new_id} (carousel auto-ordering OFF)'
    if absent:
        detail += (f"; note: {' '.join(absent)} came back unset on the copy "
                   '(Meta drops entries it deems inapplicable)')
    row['detail'] = detail
    logger.info('applied ad %s "%s" act=%s multi_share_optimized_off: '
                'creative %s -> %s approved_by=%s batch=%s',
                eid, ad.get('name') or '?', ad.get('account_id') or '?',
                live_cid, new_id, approver or 'password', batch_id)


def _apply_targeting_expansion(client: FacebookAdsClient, payload: Dict[str, Any],
                               row: Dict[str, Any], approver: Optional[str],
                               batch_id: str) -> None:
    """Apply one previewed targeting expansion opt-out.

    Order of safety checks: already-applied -> optimistic lock (hash of the
    full live targeting spec) -> flip ONLY the targeted flags on a deep copy
    -> write the spec back -> verify the flags are off AND diff everything
    outside the automation containers before vs after (any drift is
    reported loudly as applied_drift).
    """
    eid = payload['id']
    old_h = str(payload['th'])
    targets = [str(t) for t in payload['tg']]
    adset = _fetch_entity(client, 'adset', eid, field='targeting_expansion_off')
    row['name'] = adset.get('name')
    live_t = adset.get('targeting')
    if not isinstance(live_t, dict) or not live_t:
        row['status'] = 'error'
        row['detail'] = 'the ad set returned no targeting spec; nothing was written'
        return
    on_now = _expansions_on(live_t)
    row['previous'] = ' '.join(on_now) if on_now else '(none on)'

    new_t = copy.deepcopy(live_t)
    states = {name: _flip_expansion_off(new_t, name) for name in targets}
    if all(s == 'already' for s in states.values()):
        row['applied'] = ' '.join(targets)
        row['status'] = 'already_applied'
        row['detail'] = 'every targeted flag is already explicitly OFF'
        return
    if _spec_hash(live_t) != old_h:
        row['status'] = 'stale'
        row['detail'] = ('the targeting spec changed since the preview; '
                         're-run meta_ads_preview_changes')
        return
    unknown = [n for n, s in states.items() if s == 'unknown']
    if unknown:
        row['status'] = 'stale'
        row['detail'] = (f"{' '.join(unknown)} no longer present on the spec; "
                         're-run meta_ads_preview_changes')
        return

    client.update_object(eid, {'targeting': json.dumps(new_t)})
    read_t = (_fetch_entity(client, 'adset', eid,
                            field='targeting_expansion_off').get('targeting')
              or {})
    # Every target must read back with its EXPLICIT off value. A flag that
    # merely disappeared is NOT off: absent means Meta defaults (often ON),
    # and Meta is live-verified to sometimes answer success while silently
    # swallowing parts of a write.
    still_on = [n for n in targets if n in _expansions_on(read_t)]
    dropped = [n for n in targets if n not in still_on
               and not _is_off_value(n, _expansion_value(read_t, n))]
    if still_on or dropped:
        bits = []
        if still_on:
            bits.append(f"still ON: {' '.join(still_on)}")
        if dropped:
            bits.append('came back UNSET - Meta dropped the explicit '
                        f"opt-out: {' '.join(dropped)}")
        row['status'] = 'verify_failed'
        row['detail'] = ('post-write read shows ' + '; '.join(bits)
                         + '; the write did not stick as sent - check the '
                           'ad set in Ads Manager')
        logger.warning('verify_failed adset %s "%s" act=%s targeting_expansion_off: '
                       '%s batch=%s', eid, adset.get('name') or '?',
                       adset.get('account_id') or '?', '; '.join(bits), batch_id)
        return
    aa_flipped = 'advantage_audience' in targets
    pre = _strip_automation(live_t, aa_flipped)
    post = _strip_automation(read_t, aa_flipped)
    if _canonical(pre) != _canonical(post):
        drifted = sorted(k for k in set(pre) | set(post)
                         if _canonical(pre.get(k)) != _canonical(post.get(k)))
        row['applied'] = ' '.join(targets)
        row['status'] = 'applied_drift'
        row['detail'] = ('the flags are OFF, but these targeting keys read '
                         f"back changed: {' '.join(drifted)}; inspect the ad "
                         'set in Ads Manager before touching anything else')
        logger.warning('applied_drift adset %s "%s" act=%s '
                       'targeting_expansion_off: %s OFF, drift on %s '
                       'approved_by=%s batch=%s',
                       eid, adset.get('name') or '?', adset.get('account_id') or '?',
                       ' '.join(targets), ' '.join(drifted),
                       approver or 'password', batch_id)
        return

    row['applied'] = ' '.join(targets)
    row['status'] = 'applied'
    already = sorted(n for n, s in states.items() if s == 'already')
    row['detail'] = ('targeting spec rewritten with only these flags changed'
                     + (f" (already off: {' '.join(already)})" if already else ''))
    logger.info('applied adset %s "%s" act=%s targeting_expansion_off: %s OFF '
                'approved_by=%s batch=%s',
                eid, adset.get('name') or '?', adset.get('account_id') or '?',
                ' '.join(targets), approver or 'password', batch_id)


@mcp.tool(name="meta_ads_apply_changes",
          annotations={"title": "Apply Meta Budget / End-Date / Advantage+ Changes (writes!)",
                       "readOnlyHint": False, "destructiveHint": True,
                       "idempotentHint": True, "openWorldHint": True},
          output_schema=None)
def meta_ads_apply_changes(
    change_tokens: List[str],
    approval_code: str,
    format: Format = "compact",
) -> str:
    """Apply previously previewed changes - this WRITES to Meta. Step 2 of 2.

    Args:
        change_tokens: change_token values from meta_ads_preview_changes.
        approval_code: The one-time code from the human operator's
            authenticator app (or the static write password where TOTP is
            not configured), typed by the human for this batch - ask them;
            never guess or reuse one.
        format: 'compact' (CSV, default) or 'json'.

    Returns:
        Summary counts, then one row per token: previous, applied, status
        (applied / already_applied / stale / invalid / error /
        verify_failed / copy_mismatch / applied_drift), detail. Rows are
        independent; stale rows (live value changed since preview) need a
        fresh preview. copy_mismatch means a creative copy did not match
        the intended result, so the ad was left untouched. applied_drift
        means a targeting write landed but other targeting keys read back
        changed - inspect in Ads Manager.
    """
    try:
        # Cheap batch validation runs BEFORE auth so a rejected call never
        # burns the operator's single-use code.
        if not change_tokens:
            raise ValueError("change_tokens must contain at least one token")
        if len(change_tokens) > MAX_CHANGES_PER_CALL:
            raise ValueError(f"change_tokens is capped at {MAX_CHANGES_PER_CALL} per call")
        approver = _check_auth(approval_code)
        tokens = list(dict.fromkeys(change_tokens))
        # One short id per approved batch: every log line of this call carries
        # it, and it is echoed in the output header so a batch can be found in
        # the deployment logs from the conversation (and vice versa).
        batch_id = uuid.uuid4().hex[:8]
        logger.info("apply batch=%s tokens=%d approved_by=%s",
                    batch_id, len(tokens), approver or 'password')

        client = _get_client()
        rows: List[Dict[str, Any]] = []
        counts: Dict[str, int] = {}

        for token in tokens:
            row: Dict[str, Any] = {'entity': None, 'id': None, 'name': None,
                                   'field': None, 'previous': None, 'applied': None,
                                   'status': None, 'detail': None}
            try:
                payload = _read_token(token)
            except ValueError as e:
                row['status'] = 'invalid'
                row['detail'] = str(e)
                rows.append(row)
                counts['invalid'] = counts.get('invalid', 0) + 1
                continue

            try:
                etype, eid, field = payload['t'], payload['id'], payload['f']
                row.update({'entity': etype, 'id': eid, 'field': field})
                handler = {'enhancements_off': _apply_enhancements,
                           'targeting_expansion_off': _apply_targeting_expansion,
                           'multi_share_optimized_off': _apply_multi_share}.get(field)
                if handler:
                    handler(client, payload, row, approver, batch_id)
                    if row['status'] == 'error':
                        logger.warning("error %s %s %s: %s batch=%s",
                                       row.get('entity'), row.get('id'),
                                       row.get('field'), row.get('detail'), batch_id)
                    counts[row['status']] = counts.get(row['status'], 0) + 1
                    rows.append(row)
                    continue
                currency = payload.get('cur') or ''
                old, new = payload.get('old'), payload['new']
                param = field if field != 'end_date' else _date_param(etype)

                def _fmt(raw: Optional[str]) -> Optional[str]:
                    if raw is None:
                        return '(none)'
                    return raw if field == 'end_date' else _units_str(raw, currency)

                entity = _fetch_entity(client, etype, eid)
                row['name'] = entity.get('name')
                live = entity.get(param)
                same = _same_instant if field == 'end_date' else \
                    (lambda a, b: (None if a is None else str(a)) == (None if b is None else str(b)))

                if same(live, new):
                    row['previous'], row['applied'] = _fmt(old), _fmt(new)
                    row['status'] = 'already_applied'
                elif not same(live, old):
                    row['previous'] = _fmt(None if live is None else str(live))
                    row['status'] = 'stale'
                    row['detail'] = ("live value no longer matches the preview; "
                                     "re-run meta_ads_preview_changes")
                else:
                    client.update_object(eid, {param: new})
                    verify = _fetch_entity(client, etype, eid).get(param)
                    if same(verify, new):
                        row['previous'], row['applied'] = _fmt(old), _fmt(new)
                        row['status'] = 'applied'
                        if field == 'end_date':
                            values = f"{old} -> {new}"
                        else:
                            values = (f"{currency} {_units_str(old, currency)} -> "
                                      f"{_units_str(new, currency)} (raw {old} -> {new})")
                        logger.info('applied %s %s "%s" act=%s %s: %s '
                                    'approved_by=%s batch=%s',
                                    etype, eid, entity.get('name') or '?',
                                    entity.get('account_id') or '?', field, values,
                                    approver or 'password', batch_id)
                    else:
                        row['status'] = 'verify_failed'
                        row['detail'] = f"post-write read returned {verify!r}, expected {new!r}"
                        logger.warning('verify_failed %s %s "%s" act=%s %s: post-write '
                                       'read %r, expected %r batch=%s',
                                       etype, eid, entity.get('name') or '?',
                                       entity.get('account_id') or '?', field,
                                       verify, new, batch_id)
            except FacebookAPIError as e:
                row['status'] = 'error'
                row['detail'] = _error_message(e)
            except Exception as e:  # one bad row must never hide the batch report
                row['status'] = 'error'
                row['detail'] = f"unexpected error: {e}"

            if row['status'] == 'error':
                logger.warning("error %s %s %s: %s batch=%s",
                               row.get('entity'), row.get('id'),
                               row.get('field'), row.get('detail'), batch_id)
            counts[row['status']] = counts.get(row['status'], 0) + 1
            rows.append(row)

        note = ("some rows were not applied; re-run meta_ads_preview_changes for them"
                if any(r['status'] not in ('applied', 'already_applied') for r in rows)
                else None)
        logger.info("batch=%s done %s approved_by=%s", batch_id,
                    ' '.join(f"{k}={v}" for k, v in sorted(counts.items())),
                    approver or 'password')
        header: Dict[str, Any] = {'batch': batch_id, **counts}
        if approver:
            header['approved_by'] = approver
        if format == "json":
            out: Dict[str, Any] = {**header}
            if note:
                out['note'] = note
            out['rows'] = rows
            return _json(out)
        keep = ['entity', 'id', 'name', 'field', 'previous', 'applied', 'status', 'detail']
        return _lines(_kv(header), note, _csv(rows, keep=keep))
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(_error_message(e)) from e


if __name__ == "__main__":
    mcp.run(transport="stdio")
