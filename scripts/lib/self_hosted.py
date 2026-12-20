"""OpenCode-backed self-hosted runner and private endpoint configuration."""
import importlib.util
import json
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import signal
import sys
import tempfile
import shutil
from urllib.parse import urlsplit
import re
import time



@contextmanager
def runner_directory(prefix):
    from process_tree import cleanup_directory
    directory = tempfile.TemporaryDirectory(prefix=prefix)
    try:
        yield directory.name
    finally:
        cleanup_directory(directory)


BEDROCK = 'aws-bedrock'
ANTHROPIC = 'anthropic-api'
SELF_HOSTED = 'self-hosted'
# Profiles of the Self Hosted runner class that speak a vendor's own API: each has its own key file and model source.
PROFILES = (BEDROCK, ANTHROPIC)
LABELS = {BEDROCK: 'AWS Bedrock', ANTHROPIC: 'Anthropic API'}


def key_file(config, profile=SELF_HOSTED):
    return Path(config).parent / (profile + '-keys.json' if profile in PROFILES else 'self-hosted-keys.json')


def stage_names(stage):
    """The stage's own name then its parents, mirroring stage_names in stage-config.sh."""
    names = [stage]
    for suffix in ('-investigate',):
        if stage.endswith(suffix):
            names.append(stage[:-len(suffix)])
    for marker in ('-review-worker-', '-worker-'):
        if marker in stage:
            names.append(stage.split(marker, 1)[0])
    if stage.startswith('implementation-step-') or stage == 'implementation-report':
        names.append('implementation')
    return [name for name in names if name]


def resolve_profile(values, stage=''):
    """Profile from config runner values only; never from shell-normalized values or CMD overrides."""
    names = stage_names(stage) if stage else []
    if stage:
        names += [name for name in stage_names(config_stage(stage, values)) if name not in names]
    for name in names:
        runner = (values.get(name + '.runner') or '').strip().lower()
        if runner:
            return runner if runner in PROFILES else SELF_HOSTED
    default = (values.get('runner') or '').strip().lower()
    return default if default in PROFILES else SELF_HOSTED


def redact_token(text, token):
    """The single Bedrock redactor: scrub the token (and its Bearer form) from any text or bytes."""
    if not token:
        return text
    if isinstance(text, bytes):
        return text.replace(token.encode('utf-8'), b'[redacted]')
    return str(text).replace(token, '[redacted]')


def _bedrock_url_ok(url):
    parts = urlsplit(url)
    return parts.scheme in ('http', 'https') and bool(parts.netloc) and not (parts.username or parts.password or parts.query or parts.fragment)


def _bedrock_model(name):
    return name.removeprefix('openai/').removeprefix('local/')


def local_model(name):
    name = name.removeprefix('openai/')
    return name if name.startswith('local/') else 'local/' + name


def read_keys(config, profile=SELF_HOSTED):
    path = key_file(config, profile)
    # Bedrock model IDs are used as-is; only self-hosted catalogs carry the local/ provider prefix.
    local_model = _bedrock_model if profile in PROFILES else globals()['local_model']
    keys = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    # Read old credentials without rewriting them until the user saves config.
    if '__opencode_models__' not in keys and '__aider_models__' in keys:
        keys['__opencode_models__'] = {
            local_model(name): dict(profile, model=profile.get('model', name).removeprefix('openai/').removeprefix('local/'))
            for name, profile in keys.pop('__aider_models__').items()}
    if '__opencode_connection__' not in keys and '__aider_connection__' in keys:
        keys['__opencode_connection__'] = keys.pop('__aider_connection__')
    if '__opencode_models__' in keys:
        keys['__opencode_models__'] = {
            local_model(name): dict(profile, model=profile.get('model', name).removeprefix('openai/').removeprefix('local/'))
            for name, profile in keys['__opencode_models__'].items()}
    return keys


def save_keys(config, keys, profile=SELF_HOSTED):
    path = key_file(config, profile)
    if not keys and not path.exists():
        return
    bedrock = profile == BEDROCK
    if bedrock:
        connection = keys.get('__opencode_connection__') or {}
        urls = [connection.get('base_url', '')] + [m.get('base_url', '') for m in (keys.get('__opencode_models__') or {}).values()]
        if any(url and not _bedrock_url_ok(url) for url in urls):
            raise ValueError('AWS Bedrock requires an http(s) Bedrock URL without credentials, query, or fragment')
    entry = '/' + path.name
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent / '.gitignore'
    try:
        existing = ignore.read_text(encoding='utf-8') if ignore.exists() else ''
        if entry not in existing.splitlines():
            with ignore.open('a', encoding='utf-8', newline='\n') as stream:
                stream.write(('\n' if existing and not existing.endswith('\n') else '') + entry + '\n')
    except OSError:
        if profile in PROFILES:
            raise ValueError('%s %s not saved: could not add %s to .uncle/.gitignore'
                             % (LABELS[profile], 'key' if profile == ANTHROPIC else 'token', entry.lstrip('/'))) from None
        raise
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.%s-' % profile if profile in PROFILES else '.self-hosted-')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(keys, stream)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def discover_models(base_url, api_key):
    """Query the configured OpenAI-compatible endpoint without redirecting secrets."""
    from urllib.request import Request, build_opener, HTTPRedirectHandler
    from urllib.error import HTTPError, URLError
    url = urlsplit(base_url)
    if url.scheme not in ('http', 'https') or not url.netloc or url.username or url.password or url.query or url.fragment:
        raise ValueError('Enter an http(s) Base URL without credentials, query, or fragment')
    if not api_key or any(c in api_key for c in ('\r', '\n')):
        raise ValueError('Enter an API key; use local for an unauthenticated endpoint')
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    request = Request(base_url.rstrip('/') + '/models', headers={'Authorization': 'Bearer ' + api_key, 'Accept': 'application/json'})
    try:
        with build_opener(NoRedirect).open(request, timeout=10) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError('Model response is too large')
        data = json.loads(raw)
        entries = data['data']
        if not isinstance(entries, list):
            raise ValueError('Invalid models list')
        names = sorted({item['id'] for item in entries if isinstance(item, dict) and isinstance(item.get('id'), str)
                        and item['id'] and not any(c.isspace() for c in item['id']) and '#' not in item['id']})
        if not names:
            raise ValueError('The endpoint returned no usable models')
        return sorted({local_model(name) for name in names if name.removeprefix('openai/')})
    except HTTPError as exc:
        raise ValueError(f'Model discovery failed (HTTP {exc.code}); check the Base URL and API key') from None
    except (URLError, OSError):
        raise ValueError('Could not reach the models endpoint; check the Base URL and server') from None
    except (KeyError, TypeError, json.JSONDecodeError, UnicodeError):
        raise ValueError('Expected an OpenAI-compatible models response with data and model IDs') from None


_MODEL_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]*$')


def _discovery_get(url, headers):
    """The one discovery GET seam (tests patch it): no redirects, at most 2 MB + 1 byte read."""
    from urllib.request import Request, build_opener, HTTPRedirectHandler

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    with build_opener(NoRedirect).open(Request(url, headers=headers), timeout=10) as response:
        return response.read(2_000_001)


def discover_bedrock_models(region, api_key):
    """List foundation models and inference profiles for `region` (no redirects, paginated, bearer auth).

    Errors are actionable ValueErrors that never include the token or a response body."""
    from urllib.parse import quote
    from urllib.error import HTTPError, URLError
    import bedrock_protocols as bp
    region = bp.validate_region(region)
    validate_bedrock_token(api_key)
    control = bp.control_url(region)

    def pages(path, query):
        found, seen, token = [], set(), None
        for _ in range(101):
            parts = list(query) + (['nextToken=' + quote(token, safe='')] if token else [])
            try:
                raw = _discovery_get(control + path + ('?' + '&'.join(parts) if parts else ''),
                                     {'Authorization': 'Bearer ' + api_key, 'Accept': 'application/json'})
            except HTTPError as exc:
                if 300 <= exc.code < 400:
                    raise ValueError(f'AWS Bedrock model discovery for region {region} was redirected (HTTP {exc.code}); not followed') from None
                raise ValueError(f'AWS Bedrock model discovery failed (HTTP {exc.code}); check the Region and token') from None
            except (URLError, OSError):
                raise ValueError(f'Could not reach AWS Bedrock in region {region}; check the Region and network') from None
            if len(raw) > 2_000_000:
                raise ValueError('AWS Bedrock model response is too large')
            try:
                page = json.loads(raw)
            except (json.JSONDecodeError, UnicodeError):
                raise ValueError('AWS Bedrock returned a malformed model list') from None
            if not isinstance(page, dict):
                raise ValueError('AWS Bedrock returned a malformed model list')
            found.append(page)
            token = page.get('nextToken')
            if not token:
                return found
            if not isinstance(token, str) or token in seen:
                raise ValueError('AWS Bedrock model list pagination did not terminate')
            seen.add(token)
        raise ValueError('AWS Bedrock model list has too many pages')

    foundation = pages('/foundation-models', [])
    profiles = pages('/inference-profiles', ['maxResults=100'])
    names = [n for n in bp.parse_models(foundation, profiles) if _MODEL_ID.match(n)]
    if not names:
        raise ValueError(f'AWS Bedrock returned no usable models for region {region}')
    return names


def discover_anthropic_models(api_key):
    """List the models the key may use (GET /v1/models; no redirects, paginated, x-api-key auth).

    Errors are actionable ValueErrors that never include the key or a response body."""
    from urllib.error import HTTPError, URLError
    import anthropic_protocols as ap
    ap.validate_key(api_key)
    pages, seen, after = [], set(), None
    for _ in range(101):
        try:
            raw = _discovery_get(ap.models_url(after), dict(ap.build_headers(api_key), Accept='application/json'))
        except HTTPError as exc:
            if 300 <= exc.code < 400:
                raise ValueError(f'Anthropic API model discovery was redirected (HTTP {exc.code}); not followed') from None
            raise ValueError(f'Anthropic API model discovery failed (HTTP {exc.code}); check the API key') from None
        except (URLError, OSError):
            raise ValueError('Could not reach the Anthropic API; check the network') from None
        if len(raw) > 2_000_000:
            raise ValueError('Anthropic API model response is too large')
        try:
            page = json.loads(raw)
        except (json.JSONDecodeError, UnicodeError):
            raise ValueError('Anthropic API returned a malformed model list') from None
        if not isinstance(page, dict):
            raise ValueError('Anthropic API returned a malformed model list')
        pages.append(page)
        after = page.get('last_id')
        if not page.get('has_more'):
            break
        if not isinstance(after, str) or not after or after in seen:
            raise ValueError('Anthropic API model list pagination did not terminate')
        seen.add(after)
    else:
        raise ValueError('Anthropic API model list has too many pages')
    names = ap.parse_models(pages)
    if not names:
        raise ValueError('Anthropic API returned no usable models for this key')
    return names


def connection_settings(keys):
    return dict(keys.get('__opencode_connection__') or next(iter(keys.get('__opencode_models__', {}).values()), {}))


def refresh_models(keys, base_url, api_key):
    names = discover_models(base_url, api_key)
    connection = dict(base_url=base_url.rstrip('/'), api_key=api_key)
    # Commit only after a successful discovery; failures retain the old catalog.
    keys['__opencode_connection__'] = connection
    keys['__opencode_models__'] = {name: dict(connection, model=name.removeprefix('local/')) for name in names}
    return names


def refresh_bedrock_models(keys, region, api_key):
    names = discover_bedrock_models(region, api_key)
    connection = dict(region=region, api_key=api_key)
    # Commit only after a successful discovery; failures retain the old catalog and connection.
    keys['__opencode_connection__'] = connection
    keys['__opencode_models__'] = {name: dict(connection, model=name) for name in names}
    return names



def refresh_anthropic_models(keys, api_key):
    names = discover_anthropic_models(api_key)
    connection = dict(api_key=api_key)
    # Commit only after a successful discovery; failures retain the old catalog and connection.
    keys['__opencode_connection__'] = connection
    keys['__opencode_models__'] = {name: dict(connection, model=name) for name in names}
    return names


def config_stage(stage, values):
    """The stage whose config lines apply, mirroring uncle_config_stage in stage-config.sh.

    The preview build is not a Configure row; the shell resolver hands it the
    first configured model stage's runner and model. Reading its own key here
    instead found nothing and refused the very model the driver had chosen.
    """
    if stage in ('manual-checklist-base', 'manual-checklist-delta'):
        return 'manual-checklist'
    if stage == 'test-review-investigate':
        return 'test-review'
    if stage in ('updated-plan-investigate', 'plan-check-repair-updated-plan'):
        return 'updated-plan'
    if stage == 'adversarial-review-investigate':
        return 'adversarial-review'
    if stage == 'manual-checklist-investigate':
        return 'manual-checklist'
    if stage == 'final-audit-investigate':
        return 'final-audit'
    if stage in ('project-plan-investigate', 'project-plan-stage-duties', 'plan-check-repair-project-plan') or stage.startswith('project-plan-section-'):
        return 'project-plan'
    if stage == 'change-plan-stage-duties':
        return 'change-plan'     # the change-request counterpart resolves the planner's own profile
    if stage in ('requirements', 'requirements-investigate'):
        # New-app requirements inherit the project-plan picker unless the
        # requirements row sets a runner, model or effort of its own.  The
        # driver resolves runner/model/effort that way (uncle_requirements_config_stage);
        # the adapter must use the same profile lookup or it rejects a configured
        # local model before making any request.
        if any(values.get('requirements.' + key) for key in ('runner', 'model', 'effort')):
            return 'requirements'
        return 'project-plan'
    if stage == 'preflight-investigate':
        return 'preflight'
    if stage in ('implementation-investigate', 'module-interfaces'):
        return 'implementation'
    if stage == 'repair-investigate':
        return 'repair'
    if stage.startswith('adversarial-review-worker-'):
        return 'adversarial-review'
    if stage.startswith('test-review-worker-'):
        return 'test-review'
    # Review-panel names contain both "-review-" and "-worker-".  Strip the
    # complete review-worker suffix before the generic worker case so, for
    # example, updated-plan-review-worker-scope inherits updated-plan rather
    # than looking for a nonexistent updated-plan-review config row.
    if stage.startswith('adversarial-review-worker-'):
        stage = 'adversarial-review'
    elif stage.startswith('test-review-worker-'):
        stage = 'test-review'
    elif '-review-worker-' in stage:
        return stage.split('-review-worker-', 1)[0]
    if '-worker-' in stage:
        return stage.split('-worker-', 1)[0]
    if stage.startswith('implementation-step-') or stage == 'tests' or stage.startswith('tests-'):
        return 'implementation'     # the tests authors are one stage run under the implementation row (stage_model in stagegate.sh)
    if stage.startswith('preview-build-part-'):
        stage = 'preview-build'     # a part is the preview stage as far as its model goes
    if stage == 'preview-build' and not values.get('preview-build.model'):
        for key, value in values.items():
            if key.endswith('.model') and value and key != 'self-hosted.model':
                return key[:-len('.model')]
    return stage


def _text_or_empty(value):
    return value.strip() if isinstance(value, str) else ('' if value is None else str(value))


def validate_bedrock_token(token):
    """Non-empty printable ASCII, no whitespace/control characters. Never echoes the token."""
    if not isinstance(token, str) or not token:
        raise ValueError('AWS Bedrock requires a token (set it in Configure → AWS Bedrock Token)')
    if any(not 0x21 <= ord(c) <= 0x7E for c in token):
        raise ValueError('AWS Bedrock token must be a single line of printable ASCII without spaces')
    return token


def _bedrock_result(values, stage, stored):
    """Bedrock connection: region + token from env/connection; entries supply only the model ID (D1, D4, D9)."""
    import bedrock_protocols as bp
    profiles = stored.get('__opencode_models__', {})
    connection = stored.get('__opencode_connection__')
    selected = values.get(stage + '.model', '')
    if selected and selected not in profiles:
        selected = _bedrock_model(selected)
    entry = profiles.get(selected) if selected in profiles else None
    if not isinstance(entry, dict):
        entry = None
    # A cleared connection must not revive stale per-model values.
    stale = entry if connection is None else None
    conn = connection if isinstance(connection, dict) else {}
    region = ''
    for source in (os.environ.get('UNCLE_AWS_BEDROCK_REGION'), values.get(stage + '.region'), values.get(BEDROCK + '.region'),
                   conn.get('region'), (stale or {}).get('region')):
        text = _text_or_empty(source)
        if text:
            region = bp.validate_region(text)  # an invalid value never falls through
            break
    if not region:
        for url in (conn.get('base_url'), (stale or {}).get('base_url'), values.get(stage + '.base_url'), values.get(BEDROCK + '.base_url')):
            region = bp.region_from_url(url) if isinstance(url, str) else None
            if region:
                break
    if not region:  # shell fallbacks come last: anything configured wins
        for source in (os.environ.get('AWS_REGION'), os.environ.get('AWS_DEFAULT_REGION'), os.environ.get('REGION')):
            text = _text_or_empty(source)
            if text:
                region = bp.validate_region(text)
                break
    if not region:
        raise ValueError('AWS Bedrock Region is not set; set Region in Configure → AWS Bedrock')
    token = (os.environ.get('UNCLE_AWS_BEDROCK_API_KEY') or conn.get('api_key') or stored.get(stage) or (stale or {}).get('api_key')
             or os.environ.get('AWS_BEARER_TOKEN_BEDROCK') or '')
    model = (os.environ.get('UNCLE_AWS_BEDROCK_MODEL') or (entry or {}).get('model', selected if entry else '')
             or values.get(stage + '.model') or values.get(BEDROCK + '.model', ''))
    if not model and profiles:
        raise ValueError('No aws bedrock model is selected for stage %s; choose one in Configure → Stages, or add %s.model to .uncle/config' % (stage, stage))
    model = model.removeprefix('openai/').removeprefix('local/')
    if not model:
        raise ValueError('AWS Bedrock requires a model name')
    validate_bedrock_token(token)
    return dict(model=model, base_url=bp.runtime_url(region), api_key=token, region=region)


def _anthropic_result(values, stage, stored):
    """Anthropic API connection: the key from env/connection; entries supply only the model ID. The endpoint is fixed."""
    import anthropic_protocols as ap
    profiles = stored.get('__opencode_models__', {})
    connection = stored.get('__opencode_connection__')
    selected = values.get(stage + '.model', '')
    if selected and selected not in profiles:
        selected = _bedrock_model(selected)
    entry = profiles.get(selected) if selected in profiles else None
    if not isinstance(entry, dict):
        entry = None
    # A cleared connection must not revive stale per-model values.
    stale = entry if connection is None else None
    conn = connection if isinstance(connection, dict) else {}
    key = (os.environ.get('UNCLE_ANTHROPIC_API_KEY') or conn.get('api_key') or stored.get(stage) or (stale or {}).get('api_key')
           or os.environ.get('ANTHROPIC_API_KEY') or '')
    model = (os.environ.get('UNCLE_ANTHROPIC_API_MODEL') or (entry or {}).get('model', selected if entry else '')
             or values.get(stage + '.model') or values.get(ANTHROPIC + '.model', ''))
    if not model and profiles:
        raise ValueError('No anthropic api model is selected for stage %s; choose one in Configure → Stages, or add %s.model to .uncle/config' % (stage, stage))
    model = model.removeprefix('openai/').removeprefix('local/')
    if not model:
        raise ValueError('Anthropic API requires a model name')
    ap.validate_key(key)
    return dict(model=model, base_url=ap.API_URL, api_key=key)


def settings(config, stage):
    from self_hosted_http import _config_values, request_options
    values = _config_values(config)
    options = request_options(stage, values)  # validate before credential lookup
    requested_stage = stage
    profile = resolve_profile(values, requested_stage)
    bedrock = profile in PROFILES
    env = 'UNCLE_SELF_HOSTED_'
    stage = config_stage(stage, values)
    stored = read_keys(config, profile)
    if profile == ANTHROPIC:
        result = _anthropic_result(values, stage, stored)
    elif bedrock:
        result = _bedrock_result(values, stage, stored)
    else:
        result = {}
        for field in ('base_url', 'model'):
            result[field] = os.environ.get(env + field.upper()) or values.get(stage + '.' + field) or values.get('self-hosted.' + field, '')
        result['api_key'] = os.environ.get(env + 'API_KEY') or stored.get(stage, '')
        profiles = stored.get('__opencode_models__', {})
        selected = values.get(stage + '.model', '')
        if selected and selected not in profiles:
            selected = local_model(selected)
        if selected in profiles:
            profile_entry = profiles[selected]
            result = dict(model=profile_entry.get('model', selected), base_url=profile_entry.get('base_url', ''), api_key=profile_entry.get('api_key', ''))
        elif profiles and not values.get(stage + '.base_url'):
            raise ValueError('No self hosted model is selected for stage %s; choose one in Configure → Stages, or add %s.model to .uncle/config' % (stage, stage))
        for field in ('model', 'base_url', 'api_key'):
            result[field] = os.environ.get(env + field.upper()) or result[field]
        import hosted
        hosted_mode = hosted.is_hosted(os.environ)
        from_standard = set()
        if hosted_mode:  # after profile + env resolution, so a non-empty value is never overridden
            standard = hosted.standard_model_settings(os.environ)
            for field in ('base_url', 'model', 'api_key'):
                if not result[field] and standard[field]:
                    result[field] = standard[field]
                    from_standard.add(field)
        hint = ('. ' + hosted.HINT) if hosted_mode else ''
        result['model'] = result['model'].removeprefix('openai/').removeprefix('local/')
        url = urlsplit(result['base_url'])
        if url.scheme not in ('http', 'https') or not url.netloc or url.username or url.password or url.query or url.fragment:
            if 'base_url' in from_standard:  # never echo the rejected value
                raise ValueError('OPENAI_BASE_URL must be an http(s) Base URL without credentials, query, or fragment')
            raise ValueError('Self hosted requires an http(s) Base URL without credentials, query, or fragment' + hint)
        if not result['model']:
            raise ValueError('Self hosted requires a model name' + hint)
        if '\n' in result['api_key'] or '\r' in result['api_key']:
            raise ValueError('API key must be a single line')
        if not result['api_key']:
            raise ValueError('Self hosted requires an API key (use a placeholder for a server without authentication)' + hint)
    # Callers such as home chat can pass a config path without exporting it.
    # Carry even an explicit {} with that connection, so it cannot accidentally
    # be replaced by options from a different config when the loop starts.
    if (any(key.endswith('.request-options') for key in values) or
            any(key.startswith('WORKFLOW_SELF_HOSTED_REQUEST_OPTIONS') for key in os.environ)):
        result.update(_request_options=options, _request_options_stage=requested_stage)
    if bedrock:
        result['_profile'] = profile
    return result


def parse_arguments(side, args):
    output, prompt = '', ''
    effort = ''
    # UNCLE_WORKER_MAX_TURNS: a driver-set budget for small packet workers.
    turns = int(os.environ.get('UNCLE_WORKER_MAX_TURNS') or os.environ.get('UNCLE_STATUS_STAGE_TURNS') or 80)
    # Reviewer status uses zero to mean no explicit stage turn limit.
    # Explicit --max-turns values below still require a positive number.
    if turns == 0:
        turns = 80
    iterator = iter(args)
    prompt_file = None
    valued = {'--model','-m','--sandbox','--allowedTools','--output-format',
              '--max-budget-usd','--resume','--mcp-config'}
    for arg in iterator:
        if arg == '--prompt-file':
            if prompt_file is not None:
                raise ValueError('--prompt-file may be given only once')
            try:
                prompt_file = next(iterator)
            except StopIteration:
                raise ValueError('--prompt-file requires a path')
        elif arg == '--output-last-message':
            output = next(iterator)
        elif arg == '--max-turns':
            turns = int(next(iterator))
        elif arg == '--effort':
            effort = next(iterator)
        elif arg == '-c':
            override = next(iterator)
            if override.startswith('model_reasoning_effort='):
                effort = override.split('=', 1)[1]
        elif arg in valued:
            next(iterator)
        elif arg in ('exec','-p','--ephemeral','--json','--skip-git-repo-check','--verbose',
                     '--strict-mcp-config','--exclude-dynamic-system-prompt-sections','--fork-session'):
            pass
        elif arg.startswith('-'):
            raise ValueError('Unsupported self-hosted runner option: ' + arg)
        else:
            prompt = arg
    if prompt_file is not None:
        root = Path(os.environ.get('UNCLE_PROMPT_FILE_ROOT') or os.getcwd()).resolve()
        try:
            real = Path(prompt_file).resolve(strict=True)
            if not (real == root or root in real.parents) or not real.is_file():
                raise ValueError('--prompt-file must be a regular file inside %s: %s' % (root, prompt_file))
            prompt = real.read_bytes().decode('utf-8')
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError('--prompt-file unreadable: %s (%s)' % (prompt_file, exc))
        if not prompt.strip():
            raise ValueError('--prompt-file is empty: %s' % prompt_file)
    elif side == 'agent':
        prompt = sys.stdin.read() or prompt
    if not prompt.strip() or turns < 1:
        raise ValueError('Self hosted requires a prompt and a positive turn limit')
    return output, prompt, turns, effort



def parse_budget(args):
    """The --max-budget-usd cap: a finite float > 0, else None when the flag is absent.

    The last occurrence wins and only it is validated; 0, negative, nan, inf, empty
    and a missing value are refused so a positive cap always admits the first request."""
    import math
    args = list(args)
    positions = [i for i, arg in enumerate(args) if arg == '--max-budget-usd']
    if not positions:
        return None
    index = positions[-1]
    raw = args[index + 1] if index + 1 < len(args) else ''
    try:
        cap = float(raw)
    except (TypeError, ValueError):
        cap = None
    if cap is None or not math.isfinite(cap) or cap <= 0:
        raise ValueError('--max-budget-usd requires a finite number greater than 0 (got %r)' % raw)
    return cap


def warn_if_unpriced(cap, model):
    """With a cap set, warn once per build when the model has no known rate."""
    if cap is None:
        return
    import budget
    probe = {'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2}
    if budget.turn_cost(probe, model) is None:
        budget.warn_once('Self hosted: no price known for model %s; --max-budget-usd %s cannot be enforced '
                         'for this stage (set a rate in WORKFLOW_PRICING_FILE).' % (model, cap))


def opencode_events(path):
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


OUTPUT_TOKENS_ENV = 'WORKFLOW_SELF_HOSTED_OUTPUT_TOKENS'
CONTEXT_TOKENS_ENV = 'WORKFLOW_SELF_HOSTED_CONTEXT_TOKENS'


# The sibling modules are imported by name; make that work when this file is loaded
# by path (tests and tools do), not only when scripts/lib is already on sys.path.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from self_hosted_http import OutputTruncated, strip_reasoning  # noqa: E402  (shared with the direct HTTP transport)


def output_token_limit(stage=''):
    """Configured output cap, reserving only protocol headroom by default.

    OpenCode counts reasoning inside its output limit. An implementation or
    checklist-execution agent can complete edits/tests and reports yet overflow
    an 8K/16K final stream, which incorrectly turns completed on-disk work into
    a failed stage. The same is true of manual-checklist synthesis: it reads
    every specialist packet from the review panel and writes the whole
    canonical checklist in one response. An updated plan is the same shape
    again: it must address or explicitly reject every adversarial finding
    while preserving the full plan. An 8K cap for "short" stages merely
    causes a whole failed request when the provider includes reasoning in the
    output total. Start every stage with the largest safe output budget; an
    explicit operator setting still wins.
    """
    # Dynamic workers inherit the parent stage's size class as well as its
    # configured model. This keeps every self-hosted worker consistent with
    # Claude, Codex, and Kimi through stage-config.sh.
    if '-review-worker-' in stage:
        stage = stage.split('-review-worker-', 1)[0]
    elif '-worker-' in stage:
        stage = stage.split('-worker-', 1)[0]
    configured = os.environ.get(OUTPUT_TOKENS_ENV)
    if configured:
        return int(configured)
    return max(1, min(64512, context_token_limit() - 1024))


def context_token_limit():
    return int(os.environ.get(CONTEXT_TOKENS_ENV, '65536'))


def ensure_output_complete(usage, limit):
    """A response that used every output token it was allowed is cut off, not
    finished -- one review came back as three lines after 8,342 tokens of
    think-aloud, and was reported as success. output_tokens here includes
    reasoning tokens, which is what the limit governs."""
    produced = (usage or {}).get('output_tokens')
    if isinstance(produced, (int, float)) and not isinstance(produced, bool) and limit > 0 and produced >= limit:
        raise OutputTruncated('OpenCode output reached the configured limit of %d tokens (%d produced), '
                              'so the response is incomplete' % (limit, produced))


def canonical_response_from_texts(texts, kind):
    """Return the last complete canonical artifact emitted before narration.

    A weak model can emit the requested JSON plan, then receive a compaction
    nudge and end with a prose recap.  For an artifact-producing stage that
    recap must not erase the earlier complete, schema-valid delivery.  This is
    deliberately limited to an expected artifact kind; ordinary agent stages
    still return their final text exactly as before.
    """
    artifact_json = _artifact_json_module()
    decoder = json.JSONDecoder()
    for text in reversed(texts):
        text = strip_reasoning(text)
        candidates = [text]
        for match in re.finditer(r'\{', text):
            try:
                value, _ = decoder.raw_decode(text[match.start():])
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                candidates.append(json.dumps(value))
        for candidate in reversed(candidates):
            try:
                payload = artifact_json.loads_response_json(candidate)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if (isinstance(payload, dict) and payload.get('schema') == 'uncle.artifact/v1'
                    and payload.get('kind') == kind):
                return json.dumps(payload, ensure_ascii=False)
    return None


def response_from_events(path, artifact_kind=None):
    events = opencode_events(path)
    if any(event.get('type') == 'error' for event in events):
        raise ValueError('OpenCode reported a model or session error')
    texts = [strip_reasoning(event.get('part', {}).get('text', '')) for event in events if event.get('type') == 'text']
    finished = [event for event in events if event.get('type') == 'step_finish']
    if not texts or not texts[-1].strip() or not finished:
        raise ValueError('OpenCode returned no complete final response')
    reason = finished[-1].get('part', {}).get('reason')
    if reason in ('length', 'max_tokens', 'max_output_tokens'):
        raise OutputTruncated('OpenCode stopped at the output token limit (finish reason %s); the response is incomplete' % reason)
    if reason not in ('stop', 'end_turn'):
        raise ValueError('OpenCode stopped before completing the response')
    if artifact_kind:
        artifact = canonical_response_from_texts(texts, artifact_kind)
        if artifact is not None:
            return artifact, len(finished)
    return texts[-1].strip(), len(finished)


def opencode_invocation(side, values, prompt, root, directory, allow_shell=True):
    work = Path(directory)
    (work/'prompt.txt').write_text(prompt, encoding='utf-8', newline='\n')
    model = values['model'].removeprefix('openai/').removeprefix('local/')
    request_seconds = int(os.environ.get('WORKFLOW_SELF_HOSTED_REQUEST_SECONDS') or os.environ.get('WORKFLOW_SELF_HOSTED_SECONDS', '3600'))
    if request_seconds < 1:
        raise ValueError('WORKFLOW_SELF_HOSTED_REQUEST_SECONDS must be positive')
    context = context_token_limit()
    output = output_token_limit(os.environ.get('UNCLE_STATUS_STAGE', ''))
    if not 0 < output < context:
        raise ValueError('Model limits require 0 < output tokens < context tokens')
    # JSON reviewer packets are file-backed.  Grant the reviewer Write only
    # for that delivery mode; ordinary reviews remain read-only.
    delivery = os.environ.get('UNCLE_ARTIFACT_DELIVERY', '')
    may_write = side == 'agent' or bool(delivery)
    permission = {'*': 'deny', 'read': {'*': 'allow', '*.env': 'deny', '*.env.*': 'deny',
                  '*self-hosted-keys.json': 'deny'}, 'glob': 'allow', 'grep': 'allow',
                  'list': 'allow', 'edit': 'allow' if may_write else 'deny',
                  'bash': 'allow' if side == 'agent' and allow_shell else 'deny',
                  'external_directory': 'deny'}
    if side == 'reviewer' and os.environ.get('UNCLE_INLINE_INPUTS') == '1':
        # The driver inlined every input into the prompt; reading only lets a
        # weak model loop.  Writing the one delivery packet is all that is left.
        permission.update(read='deny', glob='deny', grep='deny', list='deny')
    # Self-hosted stages intentionally default to no reasoning. Keep that
    # value in both places OpenCode understands it: the model option is sent
    # to the OpenAI-compatible endpoint and the selector makes it explicit to
    # the OpenCode CLI.
    effort = values.get('effort') or 'none'
    entry = {'name': model, 'tool_call': True, 'limit': {'context': context, 'output': output},
             'options': {'reasoningEffort': effort}}
    config = {
        '$schema': 'https://opencode.ai/config.json',
        'enabled_providers': ['local'], 'model': 'local/' + model,
        'small_model': 'local/' + model, 'share': 'disabled', 'autoupdate': False,
        'snapshot': False, 'permission': permission,
        'agent': {'uncle': {'mode': 'primary', 'description': 'Uncle workflow stage',
                            'steps': values.get('max_turns', 80),
                            'permission': permission}},
        'provider': {'local': {'npm': '@ai-sdk/openai-compatible', 'name': 'Uncle self hosted',
                     'options': {'baseURL': values['base_url'].rstrip('/'),
                                 'apiKey': '{env:UNCLE_OPENCODE_API_KEY}', 'timeout': request_seconds * 1000},
                     'models': {model: entry}}},
    }
    env = {k: v for k, v in os.environ.items() if not k.startswith(('OPENCODE_', 'AIDER_'))}
    # The adapter owns the live channel; tools/tests launched by the client
    # must not inherit the outer workflow's project or issue identity.
    for key in ('UNCLE_STATUS_FILE', 'UNCLE_PROJECT_ROOT', 'UNCLE_CONFIG',
                'STAGEGATE_RUN_ID', 'STAGEGATE_ORIGIN_REPO', 'STAGEGATE_ORIGIN_ISSUE',
                'DOCUMENT_BUDGET_SOURCE'):
        env.pop(key, None)
    import hosted
    if hosted.is_hosted(os.environ):  # the key reaches the client only through UNCLE_OPENCODE_API_KEY, not tools/shell
        env.pop('OPENAI_API_KEY', None)
    env.update(OPENCODE_CONFIG_CONTENT=json.dumps(config), UNCLE_OPENCODE_API_KEY=values['api_key'],
               OPENCODE_DISABLE_PROJECT_CONFIG='true', OPENCODE_DISABLE_CLAUDE_CODE='true',
               OPENCODE_DISABLE_DEFAULT_PLUGINS='true', OPENCODE_DISABLE_MODELS_FETCH='true',
               PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    # Isolate session history and global providers/plugins from the user's CLI.
    for key, leaf in (('XDG_CONFIG_HOME', 'config'), ('XDG_DATA_HOME', 'data'), ('XDG_STATE_HOME', 'state')):
        folder = work/leaf
        folder.mkdir()
        env[key] = str(folder)
    # OpenCode 1.x selects an effort variant with its dedicated flag. A
    # `provider/model#variant` selector is parsed as a literal model id by
    # that CLI (for example, `local/foo#none`) and therefore fails lookup.
    # Keep the model id plain and make the variant explicit.
    model_ref = 'local/' + model
    command = [os.environ.get('WORKFLOW_OPENCODE_CMD', 'opencode'), 'run', '--format', 'json',
               '--dir', str(root), '--model', model_ref, '--variant', effort, '--agent', 'uncle',
               '--file', str(work/'prompt.txt'), '--', 'Follow the attached workflow instructions.']
    return command, env


def opencode_usage(path):
    totals = dict(input_tokens=0, output_tokens=0, total_tokens=0)
    found = False
    for event in opencode_events(path):
        if event.get('type') != 'step_finish':
            continue
        tokens = event.get('part', {}).get('tokens', {})
        inp, out = tokens.get('input'), tokens.get('output')
        cache = tokens.get('cache') or {}
        counts = (inp, out, cache.get('read', 0), cache.get('write', 0), tokens.get('reasoning', 0))
        if any(type(n) not in (int, float) or n < 0 or int(n) != n for n in counts):
            return {}  # Never publish a partial or invalid total.
        # OpenCode reports cache and reasoning separately from input/output.
        inp += cache.get('read', 0) + cache.get('write', 0)
        out += tokens.get('reasoning', 0)
        totals['input_tokens'] += inp
        totals['output_tokens'] += out
        totals['total_tokens'] += inp + out
        found = True
    return totals if found else {}


PLAN_ARTIFACTS = {
    'requirements': '.uncle/docs/REQUIREMENTS_INTERPRETATION.md',
    'project-plan': '.uncle/docs/PROJECT_PLAN.md',
    # Initial change planning is also a canonical change-plan artifact.  Keep
    # it in the isolated staging tree until its JSON has passed validation;
    # otherwise weaker local models frequently leave prose in the chat stream
    # and the live workflow has no trustworthy handoff.
    'change-plan': '.uncle/docs/CHANGE_PLAN.md',
    'updated-plan': '.uncle/docs/UPDATED_PROJECT_PLAN.md',
    # The change workflow revises CHANGE_PLAN in place.  It has a distinct
    # JSON schema, but follows the same source-JSON then rendered-view rule.
    'updated-change-plan': '.uncle/docs/CHANGE_PLAN.md',
}


def _str(max_length=None):
    schema = {'type': 'string', 'minLength': 1}
    if max_length:
        schema['maxLength'] = max_length
    return schema


def _obj(properties, required=None, closed=False):
    schema = {'type': 'object', 'properties': properties, 'required': list(properties if required is None else required)}
    if closed:
        schema['additionalProperties'] = False
    return schema


def _rows(properties, required, closed=False, max_items=None):
    schema = {'type': 'array', 'items': _obj(properties, required, closed)}
    if max_items:
        schema['maxItems'] = max_items
    return schema


def _envelope(kind, properties, required=None, closed=True):
    properties = dict({'schema': {'const': 'uncle.artifact/v1'}, 'kind': {'const': kind}}, **properties)
    return _obj(properties, ['schema', 'kind'] + list(required if required is not None else
                [key for key in properties if key not in ('schema', 'kind')]), closed)


DISPOSITIONS = _rows({'finding': _str(), 'disposition': {'enum': ['Accepted', 'Partially accepted', 'Rejected', 'Deferred']},
                      'reason': _str(300), 'plan_change': _str(300)}, ['finding', 'disposition', 'reason', 'plan_change'], True)
ACCEPTANCE_ROW_STATUS = {'enum': ['PASS', 'FAIL', 'BLOCKED-SETUP', 'BLOCKED-HUMAN', 'BLOCKED-IMPOSSIBLE', 'NOT RUN', 'N/A']}
REQUIREMENTS_KEYS = ('required_functionality', 'optional_functionality', 'constraints', 'user_visible_behaviors',
                     'system_behaviors', 'failure_behaviors', 'ambiguities', 'assumptions', 'explicit_non_goals',
                     'definition_of_done')
# Contracts of the document kinds a reviewer may be asked for.  Only fields
# the canonical validators require are required here; the rest is permitted.
REVIEWER_SCHEMAS = {
    'adversarial-review': _envelope('adversarial-review', {
        'findings': _rows({k: _str() for k in ('id', 'title', 'severity', 'references', 'failure', 'fix', 'verify')},
                          ['id', 'title', 'severity', 'references', 'failure', 'fix', 'verify'], max_items=40),
        'overall_assessment': _str()}, closed=False),
    'final-audit': _envelope('final-audit', {
        'findings': _rows({k: _str() for k in ('id', 'severity', 'evidence', 'affected_requirement', 'required_correction', 'blocks')},
                          ['id', 'severity', 'evidence', 'required_correction', 'blocks']),
        'verdict': {'enum': ['READY', 'READY WITH NON-BLOCKING ISSUES', 'NOT READY']}}, closed=False),
    'acceptance-report': _envelope('acceptance-report', {
        'narrative': {'type': 'string'},
        'rows': _rows({'id': _str(), 'required': {'type': 'boolean'}, 'status': ACCEPTANCE_ROW_STATUS, 'evidence': _str()},
                      ['id', 'required', 'status', 'evidence'])}, ['rows'], closed=False),
    'manual-checklist': _envelope('manual-checklist', {
        'checks': _rows({'id': _str(), 'required': {'type': 'boolean'}, 'exact_action': _str(), 'expected_result': _str(),
                         'exclusive_resources': {'type': 'array', 'items': {'type': 'string'}},
                         'depends_on': {'type': 'array', 'items': {'type': 'string'}}},
                        ['id', 'exact_action', 'expected_result']),
        'traceability': {'type': 'string'}}, ['checks'], closed=False),
    # A lens owns one ID range (100 IDs) and real lenses use about 15 checks; the largest real
    # action, expected result and capture note are 682, 611 and 632 characters.
    'manual-checklist-worker-packet': _envelope('manual-checklist-worker-packet', {
        'checks': _rows({'id': _str(60), 'exact_action': _str(700), 'expected_result': _str(700),
                         'exclusive_resources': {'type': 'array', 'items': {'type': 'string', 'maxLength': 120}, 'maxItems': 6},
                         'depends_on': {'type': 'array', 'items': {'type': 'string', 'maxLength': 60}, 'maxItems': 10}},
                        ['id', 'exact_action', 'expected_result'], max_items=24)}, closed=False),
    # The reconciler's edits to the independent checklist draft (checklist_reconcile.py): every edit carries a reason, an edit to a check
    # names only fields a reconciler may change, and an added check is numbered by the driver.
    'manual-checklist-reconcile-packet': _envelope('manual-checklist-reconcile-packet', {
        'drop': _rows({'id': _str(60), 'reason': _str(400)}, ['id', 'reason'], max_items=40),
        'modify': _rows({'id': _str(60), 'reason': _str(400),
                         'fields': _obj({'section': _str(120), 'exact_action': _str(700), 'expected_result': _str(700),
                                         'evidence_to_capture': _str(500), 'required': {'type': 'boolean'},
                                         'exclusive_resources': {'type': 'array', 'items': {'type': 'string', 'maxLength': 120}, 'maxItems': 6},
                                         'depends_on': {'type': 'array', 'items': {'type': 'string', 'maxLength': 60}, 'maxItems': 10}},
                                        [], closed=True)}, ['id', 'reason', 'fields'], max_items=40),
        'add': _rows({'section': _str(120), 'exact_action': _str(700), 'expected_result': _str(700), 'evidence_to_capture': _str(500),
                      'required': {'type': 'boolean'}, 'reason': _str(400),
                      'exclusive_resources': {'type': 'array', 'items': {'type': 'string', 'maxLength': 120}, 'maxItems': 6},
                      'depends_on': {'type': 'array', 'items': {'type': 'string', 'maxLength': 60}, 'maxItems': 10}},
                     ['exact_action', 'expected_result', 'evidence_to_capture', 'required', 'reason'], max_items=20)}, closed=False),
    # A lens owns one to three rows (ORACLE and NEGATIVE share one); evidence is a short paragraph.
    'test-review-worker-packet': _envelope('test-review-worker-packet', {
        'rows': _rows({'id': _str(60), 'status': ACCEPTANCE_ROW_STATUS, 'evidence': _str(800)},
                      ['id', 'status', 'evidence'], max_items=4)}, closed=False),
    'preflight-worker-packet': _envelope('preflight-worker-packet', {
        'rows': _rows({'id': _str(), 'required': {'type': 'boolean'}, 'status': ACCEPTANCE_ROW_STATUS, 'evidence': _str()},
                      ['id', 'status', 'evidence'])}, closed=False),
    # A panel lens reports a handful of findings, each a sentence or two.  Tight
    # bounds are what stop a repetition loop: a lens that wrote 32k tokens of
    # one finding could not do so inside 20 findings of 800 and 1500 characters.
    # A lens reports its few most serious findings, a sentence or two each.
    'adversarial-review-worker-packet': _envelope('adversarial-review-worker-packet', {
        'findings': _rows({'id': _str(60), 'severity': {'enum': ['Critical', 'High', 'Medium', 'Low']},
                           'summary': _str(400), 'evidence': {'type': 'string', 'maxLength': 700}},
                          ['id', 'summary'], max_items=8)}, closed=False),
    'final-audit-worker-packet': _envelope('final-audit-worker-packet', {
        'findings': _rows({'id': _str(60), 'severity': {'enum': ['Critical', 'High', 'Medium', 'Low']},
                           'summary': _str(400), 'evidence': {'type': 'string', 'maxLength': 700}},
                          ['id', 'summary'], max_items=8)}, closed=False),
    # A lens reports only the findings it has a correction for, one sentence per field.
    'updated-plan-worker-packet': _envelope('updated-plan-worker-packet', {
        'findings': _rows({'id': _str(60), 'gap': _str(300), 'evidence': _str(400), 'risk': _str(300),
                           'required_correction': _str(500)},
                          ['id', 'gap', 'evidence', 'risk', 'required_correction'], max_items=24)}, closed=False),
    'checklist-execution-worker-packet': _envelope('checklist-execution-worker-packet', {
        'results': _rows({'id': _str(), 'action': _str(), 'expected_result': _str(), 'actual_result': _str(),
                          'evidence': _str(), 'status': ACCEPTANCE_ROW_STATUS, 'defect_reference': {'type': 'string'}},
                         ['id', 'status', 'evidence'])}, closed=False),
}


def _test_report(kind):
    return _envelope(kind, {
        'commands': _rows({'command': _str(), 'status': {'enum': ['PASS', 'FAIL', 'BLOCKED', 'NOT RUN', 'DRIVER PENDING', 'N/A']},
                           'output': _str(), 'requirements': {'type': 'array', 'items': {'type': 'string'}}},
                          ['command', 'status', 'output']),
        'coverage_gaps': {'type': 'array', 'items': {'type': 'string'}}, 'next_action': {'type': 'string'}},
        ['commands'], closed=False)


def _register_worker_packets():
    """The plan-stage worker packets (worker_schemas.py): the grammar a local model is held to for them."""
    spec = importlib.util.spec_from_file_location('worker_schemas', Path(__file__).with_name('worker_schemas.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    REVIEWER_SCHEMAS.update(module.STATIC)
    WORKER_PACKET_KINDS.update(module.STATIC)


WORKER_PACKET_KINDS = set()
_register_worker_packets()
REVIEWER_SCHEMAS['automated-test-report'] = _test_report('automated-test-report')
REVIEWER_SCHEMAS['change-test-report'] = _test_report('change-test-report')
REVIEWER_SCHEMAS['implementation-notes'] = dict(_envelope('implementation-notes', {
    'changed_files': _rows({'path': _str(), 'purpose': {'type': 'string'}, 'plan_step': {'type': 'string'},
                            'behavior_or_invariant': {'type': 'string'}}, ['path']),
    'deviations': {'type': 'array', 'items': {}}, 'unresolved_concerns': {'type': 'array', 'items': {}},
    'plan_blockers': {'type': 'array', 'items': {}}}, [], closed=False))
REVIEWER_SCHEMAS['implementation-notes']['properties']['kind'] = {'enum': ['implementation-notes', 'implementation-notes-fragment']}
# Workflow documents a model may write itself; a wrong shape is refused at the write.
DOCUMENT_KINDS = {'IMPLEMENTATION_NOTES.json': 'implementation-notes', 'AUTOMATED_TEST_REPORT.json': 'automated-test-report',
                  'CHANGE_TEST_REPORT.json': 'change-test-report', 'ADVERSARIAL_REVIEW.json': 'adversarial-review',
                  'MANUAL_CHECKLIST.json': 'manual-checklist'}


def document_schema_for(delivery, prompt):
    """Resolver for http_agent.Policy: schema a written file must satisfy, else None."""
    delivery_kind = reviewer_artifact_kind(prompt)
    def resolve(relative):
        if delivery and delivery_kind and Path(relative).name == Path(delivery).name:
            return artifact_schema(delivery_kind)
        if relative.startswith('.uncle/workflow/documents/') and Path(relative).name in DOCUMENT_KINDS:
            return artifact_schema(DOCUMENT_KINDS[Path(relative).name])
        return None
    return resolve


# Size bounds.  A grammar-constrained model that falls into a repetition loop
# (greedy decoding makes it likely) cannot close a string or an array that the
# schema leaves open, and writes until the token limit: one adversarial-review
# worker produced 64,512 tokens of one finding.  Bounding every string and array
# lets the grammar force the close.  Fields that legitimately hold a document are
# given room for one; everything else is a sentence or a paragraph.
DEFAULT_MAX_LENGTH, DEFAULT_MAX_ITEMS = 1500, 60
LONG_FIELDS = {'narrative': 60000, 'verification_commands': 20000, 'protected_verification_paths': 4000,
               'traceability': 20000, 'output': 20000, 'parallel_groups': 4000}
# Limits by field name, set from the largest value each field has held in real runs (164
# artifacts) with room above it: a sentence or a paragraph, never a page.  A bound that sits
# far above real use only lets a repetition loop run until the output cap.  The requirements
# sections are the exception: definition_of_done reached 2,677 characters, over the old 2,500.
FIELD_LIMITS = {
    'id': 80, 'severity': 40, 'blocks': 40, 'title': 400, 'affected_requirement': 400,
    'criterion': 800, 'verification': 800, 'finding': 80,
    'evidence': 2000, 'references': 2000, 'failure': 2000, 'actual_result': 2000,
    'fix': 1200, 'verify': 1200, 'reason': 1200, 'plan_change': 1200, 'summary': 1200,
    'gap': 1200, 'risk': 1200, 'gaps': 1200, 'risks': 1200,
    'required_correction': 1200, 'required_corrections': 1200,
    'exact_action': 1200, 'expected_result': 1200, 'evidence_to_capture': 1200, 'action': 1200,
    'purpose': 1200, 'behavior_or_invariant': 1200, 'command': 1000,
    **{key: 4000 for key in ('required_functionality', 'optional_functionality', 'constraints',
                              'user_visible_behaviors', 'system_behaviors', 'failure_behaviors',
                              'ambiguities', 'assumptions', 'explicit_non_goals', 'definition_of_done')},
}
# The largest real list of each kind, with room above it.
LIST_LIMITS = {'findings': 40, 'dispositions': 40, 'rows': 80, 'checks': 80, 'results': 80, 'commands': 40,
               'deliveries': 30, 'acceptance_criteria': 30, 'changed_files': 80, 'edit_sections': 40,
               'insert_sections': 20}
SECTION_MAX_LENGTH = 12000


def _bounded(schema, name=None):
    if not isinstance(schema, dict):
        return schema
    result = dict(schema)
    if result.get('type') == 'string' and 'maxLength' not in result:
        result['maxLength'] = LONG_FIELDS.get(name, FIELD_LIMITS.get(name, DEFAULT_MAX_LENGTH))
    if result.get('type') == 'array' and 'maxItems' not in result:
        result['maxItems'] = LIST_LIMITS.get(name, DEFAULT_MAX_ITEMS)
    if 'properties' in result:
        in_sections = name == 'sections'
        result['properties'] = {key: (_bounded(value, key) if not in_sections else
                                      dict(_bounded(value, key), maxLength=SECTION_MAX_LENGTH))
                                for key, value in result['properties'].items()}
    if 'items' in result:
        result['items'] = _bounded(result['items'], name)
    return result


SYNTHESIS_MARKER = 'This is a sealed synthesis task.'


def patch_schema(kind, protected=False):
    """The artifact a sealed synthesis stage delivers: dispositions and a patch, never a narrative.

    updated_plan_synthesis_prompt.py tells the model to answer with `dispositions` and a
    `patch` of the sections it changes, and the driver rebuilds the full text from the base
    plan.  The server was nonetheless enforcing the full-plan schema, which requires a
    `narrative` and admits no `patch`: the grammar made the model write the entire plan
    (20k tokens, then rejected) while its prompt said not to.  The enforced shape has to be
    the one the prompt asks for.
    """
    edit = _obj({'heading': _str(300), 'content': _str(SECTION_MAX_LENGTH)}, closed=True)
    insert = _obj({'content': _str(SECTION_MAX_LENGTH), 'after': {'type': 'string', 'maxLength': 300},
                   'before': {'type': 'string', 'maxLength': 300}, 'position': {'enum': ['start', 'end']}},
                  required=['content'], closed=True)
    replace = _obj({'heading': _str(300), 'old': _str(SECTION_MAX_LENGTH), 'new': _str(SECTION_MAX_LENGTH),
                    'all': {'type': 'boolean'}}, required=['heading', 'old', 'new'], closed=True)
    item = _obj({'heading': _str(300), 'item': _str(40), 'new': _str(SECTION_MAX_LENGTH)},
                required=['heading', 'item', 'new'], closed=True)
    patch = _obj({'replace_item': {'type': 'array', 'items': item, 'maxItems': 80},
                  'edit_sections': {'type': 'array', 'items': edit, 'maxItems': 40},
                  'replace_text': {'type': 'array', 'items': replace, 'maxItems': 80},
                  'insert_sections': {'type': 'array', 'items': insert, 'maxItems': 20}}, required=[], closed=True)
    properties = {'dispositions': DISPOSITIONS, 'patch': patch}
    required = ['dispositions', 'patch']
    # A synthesis reply is a patch, not a second copy of the execution
    # contract.  The driver carries verification commands and protected paths
    # forward from the approved plan (deriving legacy paths when necessary).
    # Keeping those large, unchanged strings out of the schema cuts decoding
    # time and removes a common source of malformed compact deliveries.
    return _envelope(kind, properties, required)


def artifact_schema(kind, protected=False, require_dispositions=False, synthesis=False):
    """JSON Schema of the artifact a document stage must deliver, with bounded sizes."""
    if synthesis and kind in ('plan', 'change-plan'):
        return _bounded(patch_schema(kind, protected))
    schema = _artifact_schema(kind, protected, require_dispositions)
    return _bounded(schema) if schema is not None else None


def _artifact_schema(kind, protected=False, require_dispositions=False):
    """JSON Schema of the artifact a document stage must deliver."""
    if kind == 'requirements-interpretation':
        return _envelope(kind, {'sections': _obj({key: _str() for key in REQUIREMENTS_KEYS}, closed=True)})
    if kind == 'plan':
        properties = {'narrative': _str(), 'verification_commands': _str()}
        if protected:
            properties['protected_verification_paths'] = _str()
        # An updated plan carries its review dispositions in the same object.
        if protected or require_dispositions:
            properties['dispositions'] = DISPOSITIONS
        return _envelope(kind, properties, ['narrative', 'verification_commands'] + (['protected_verification_paths'] if protected else []))
    if kind == 'change-plan':
        properties = {'narrative': _str(), 'dispositions': DISPOSITIONS}
        return _envelope(kind, properties, ['narrative'] + (['dispositions'] if require_dispositions else []))
    if kind == 'change-planning-bundle':
        return _envelope(kind, {
            'baseline_report': _envelope('baseline-report', {'narrative': _str(), 'verification_commands': _str(),
                                                             'parallel_groups': {'type': 'string'}}, ['narrative', 'verification_commands']),
            'change_spec': _envelope('change-spec', {'narrative': _str(), 'acceptance_criteria': {
                'type': 'array', 'items': _obj({'id': _str(), 'criterion': _str(), 'verification': _str()}, closed=True)}}),
            'change_plan': _envelope('change-plan', {'narrative': _str()})})
    return REVIEWER_SCHEMAS.get(kind)


def reviewer_artifact_kind(prompt):
    """The one artifact kind a reviewer prompt's contract names, else None."""
    kinds = set(re.findall(r'"kind"\s*:\s*"([a-z-]+)"', prompt))
    if len(kinds) > 1:
        # A worker prompt quotes the base document it edits (`"kind": "plan"`) beside its own packet contract.  The
        # packet is what the worker owes, so when exactly one named kind is a worker packet, that is the one.
        packets = kinds & set(WORKER_PACKET_KINDS)
        kinds = packets if len(packets) == 1 else kinds
    return next(iter(kinds)) if len(kinds) == 1 and next(iter(kinds)) in REVIEWER_SCHEMAS else None


def http_transport():
    """Document stages use direct HTTP unless the operator opts back into OpenCode."""
    return os.environ.get('WORKFLOW_SELF_HOSTED_TRANSPORT', 'http') != 'opencode'


def _http_setup(side, values, prompt, root, allow_shell, schema_kind, protected=False, require_dispositions=False):
    from http_agent import Policy
    stage_name = os.environ.get('UNCLE_STATUS_STAGE', '')
    delivery = os.environ.get('UNCLE_ARTIFACT_DELIVERY', '')
    synthesis = SYNTHESIS_MARKER in prompt and (protected or require_dispositions)
    schema = artifact_schema(schema_kind, protected, require_dispositions, synthesis) if schema_kind else None
    worker_schema = os.environ.get('UNCLE_WORKER_SCHEMA_FILE') or os.environ.get('UNCLE_OUTPUT_SCHEMA_FILE')
    if schema_kind in ('updated-plan-edit-ops-packet', 'updated-plan-resolution-ops-packet') and worker_schema:
        schema = json.loads(Path(worker_schema).read_text(encoding='utf-8'))
        if schema.get('properties', {}).get('kind', {}).get('const') != schema_kind:
            raise ValueError('worker output schema does not match the requested packet kind')
    request = prompt
    if schema_kind:
        request += ('\nYour final message must be exactly one JSON object matching the required schema; the server '
                    'enforces it. Do not return Markdown.')
    req_bytes = 0
    for _rp in (Path(root) / '.uncle/docs/REQUIREMENTS.md', Path(root) / 'REQUIREMENTS.md'):
        try:
            if _rp.is_file():
                req_bytes = _rp.stat().st_size
                break
        except OSError:
            pass
    if req_bytes < 4000:
        _scale = max(1.0, req_bytes / 1200.0)
        _checks = max(4, min(12, int(round(4 * _scale))))
        _draft_tok = max(500, min(2000, int(round(500 * _scale))))
        _audit_tok = max(320, min(1500, int(round(320 * _scale))))
        if stage_name.startswith('manual-checklist-review-worker-draft-'):
            request += (f'\nScale checklist depth to the brief size: emit ~{_checks} crisp, high-signal checks '
                        f'(~{_draft_tok} tokens total, 1 short phrase per field, zero filler). Match exact '
                        f'expected intermediate and final states from the approved plan.')
        elif stage_name.startswith('test-review-worker-') and stage_name.endswith('-investigate'):
            request += (f'\nRead only the relevant test/source files in AT MOST 1 parallel batch of read_file calls '
                        f'(no bash), then immediately output a concise findings note (~{_audit_tok} tokens total, '
                        f'terse bullets, zero filler).')
        elif stage_name.startswith('final-audit-review-worker-'):
            request += (f'\nKeep findings concise and proportional to the build (~{_audit_tok} tokens total, '
                        f'1 terse sentence per field, zero filler).')
    # A reviewer's one authoritative output is its document: writable only at the delivery path.
    policy = Policy(root, write=side == 'agent' or bool(delivery), shell=side == 'agent' and allow_shell,
                    writable=([delivery] if delivery else []) if side == 'reviewer' else None,
                    schema_for=document_schema_for(delivery, prompt))
    if stage_name in INVESTIGATION_DOCUMENTS:
        relative, document = INVESTIGATION_DOCUMENTS[stage_name]
        policy.draft_checks[policy.root / relative] = lambda text: validate_investigation(document, text)
        if side == 'reviewer':
            policy.write = True
            policy.writable.add(policy.root / relative)
    if schema_kind in ('project-plan-section-worker-packet', 'project-plan-section-model-packet', 'project-plan-outline-packet',
                       'updated-plan-edit-ops-packet', 'updated-plan-resolution-ops-packet',
                       'plan', 'change-plan', 'change-planning-bundle') or (
            schema_kind == 'adversarial-review-worker-packet' and os.environ.get('UNCLE_ADVERSARIAL_SLICE') == '1'):
        # Plans and packets are final answers. Whole-stage writes have one owner;
        # offering Write/Bash here invites drafting the packet through tools and
        # then generating it again as the final answer. Reads remain available.
        policy = Policy(root)
        request += ('\n\nHTTP delivery contract (overrides file-delivery instructions above): '
                    'Return the packet exactly once as your final JSON answer. The adapter validates and writes '
                    'that answer to the driver delivery path. Do not call write_file, edit_file or bash, '
                    'and do not draft the packet in a tool call or commentary. '
                    'For edit ops, return only the assigned dispositions and changed fields/insertions; '
                    'unchanged plan content is carried forward mechanically.')
    if stage_name.startswith('preflight-worker-') or stage_name == 'preflight-investigate' or os.environ.get('UNCLE_PREFLIGHT_READONLY') == '1':
        policy = Policy(root, shell=allow_shell)
        policy.preflight_worker = stage_name
        if stage_name == 'preflight-investigate':
            relative, document = INVESTIGATION_DOCUMENTS[stage_name]
            policy.write = True
            policy.writable = {policy.root / relative}
            policy.preflight_delivery = policy.root / relative
            policy.draft_checks[policy.root / relative] = lambda text: validate_investigation(document, text)
        request += ('\nRead-only preflight: never edit project inputs. Shell probes run in a private scratch copy; '
                    'use relative paths.')
        if stage_name == 'preflight-investigate':
            request += '\nWrite only the required investigation document; the driver publishes it after validation.'
        else:
            request += '\nReturn the worker packet as final JSON; the driver writes it.'
    from writer_deadline import seconds
    return (request, policy, schema, (schema_kind or 'artifact').replace('-', '_'), output_token_limit(stage_name),
            seconds(int(os.environ.get('WORKFLOW_SELF_HOSTED_SECONDS', '3600'))))


def run_http_stage(stage, directory, values, root, allow_shell=True):
    """Drive a native Stage (live steering) over direct HTTP; the stage's prompt is complete."""
    from http_agent import run_agent
    request, policy, schema, name, limit, seconds = _http_setup(stage.side, values, stage.prompt, root, allow_shell,
                                                          reviewer_artifact_kind(stage.prompt))
    stage.model = values['model']
    stage.ready(directory)
    from contextlib import nullcontext
    from writer_deadline import deadline
    writer = '-worker-edits-' in stage.stage or '-worker-resolve-' in stage.stage
    with deadline(seconds) if writer else nullcontext():
        run_agent(values, request, policy, limit, turns=int(values.get('max_turns') or 80), usage={}, final_schema=schema,
                  final_name=name, stage=stage, seconds=seconds)


def run_http_agent(side, values, prompt, root, allow_shell=True, usage=None, schema_kind=None, read_cache=None,
                   protected=False, require_dispositions=False, turns=None):
    from writer_deadline import deadline, seconds
    stage_name = os.environ.get('UNCLE_STATUS_STAGE', '')
    if '-worker-edits-' in stage_name or '-worker-resolve-' in stage_name:
        with deadline(seconds(int(os.environ.get('WORKFLOW_SELF_HOSTED_SECONDS', '3600')))):
            return _run_http_agent(side, values, prompt, root, allow_shell, usage, schema_kind, read_cache,
                                   protected, require_dispositions, turns)
    return _run_http_agent(side, values, prompt, root, allow_shell, usage, schema_kind, read_cache,
                           protected, require_dispositions, turns)


def _run_http_agent(side, values, prompt, root, allow_shell=True, usage=None, schema_kind=None, read_cache=None,
                   protected=False, require_dispositions=False, turns=None):
    """One self-hosted stage over direct HTTP; returns (final text, requests made).

    The model works through tools at the configured temperature.  When the stage
    owes a known JSON artifact, its final answer is a request carrying that
    artifact's schema (see self_hosted_http for how servers are asked to enforce it).
    """
    from http_agent import run_agent
    request, policy, schema, name, limit, seconds = _http_setup(side, values, prompt, root, allow_shell, schema_kind,
                                                                protected, require_dispositions)
    turns = int(turns or values.get('max_turns') or 80)
    stage_name = os.environ.get('UNCLE_STATUS_STAGE', '')
    if side == 'reviewer' and stage_name.startswith('test-review-worker-') and stage_name.endswith('-investigate'):
        turns = min(turns, 6)
    elif side == 'reviewer' and stage_name == 'manual-checklist-review-worker-reconcile':
        turns = min(turns, 10)
    elif stage_name.startswith('execute-checklist-worker-'):
        turns = min(turns, 2)
    if os.environ.get('UNCLE_STEERING') != '1' or side == 'reviewer':
        return run_agent(values, request, policy, limit, turns=turns, usage=usage, final_schema=schema, final_name=name,
                         read_cache=read_cache, seconds=seconds, side=side)
    # Live steering: the same loop, observed by a native Stage that relays operator messages.
    from native_stage import Stage
    from process_tree import kill_tree, finish_check
    adapter = Stage('self-hosted', side, os.environ.get('UNCLE_STATUS_STAGE', ''), [], prompt=request)
    adapter.model = values['model']
    adapter.usage_baseline = {}
    with runner_directory(prefix='uncle-http-live-') as directory:
        try:
            adapter.watch_parent()
            adapter.ready(directory)
            return run_agent(values, adapter.prompt, policy, limit, turns=turns, usage=usage if usage is not None else {},
                             final_schema=schema, final_name=name, stage=adapter, read_cache=read_cache, seconds=seconds)
        finally:
            adapter.parent_watch_stop.set()
            if adapter.channel:
                adapter.status('steering_closed', channel=str(adapter.channel))
            if adapter.child is not None and adapter.child.poll() is None:
                kill_tree(adapter.child)
                adapter.child.wait()
                finish_check(adapter.child)


def copy_generated_documents(root, staged):
    """Make workflow documents visible inside OpenCode's isolated project.

    The staging copy deliberately excludes all of `.uncle` because it contains
    state, logs, and credentials. Generated Markdown lives in `.uncle/docs`,
    though, and is legitimate stage input. Copy only regular top-level files:
    no workflow state, credentials, directories, or symlink targets cross the
    isolation boundary.
    """
    source_docs = root / '.uncle' / 'docs'
    if not source_docs.is_dir() or source_docs.is_symlink():
        return
    destination = staged / '.uncle' / 'docs'
    destination.mkdir(parents=True, exist_ok=True)
    for source in source_docs.iterdir():
        if source.suffix == '.md' and source.is_file() and not source.is_symlink():
            shutil.copy2(source, destination / source.name)
    # Canonical packets are the actual inter-stage input.  They are copied
    # separately from workflow state/logs so an isolated model can read an
    # approved baseline without treating its rendered Markdown view as data.
    source_packets = root / '.uncle' / 'workflow' / 'documents'
    if not source_packets.is_dir() or source_packets.is_symlink():
        return
    packet_destination = staged / '.uncle' / 'workflow' / 'documents'
    packet_destination.mkdir(parents=True, exist_ok=True)
    for source in source_packets.iterdir():
        if source.suffix == '.json' and source.is_file() and not source.is_symlink():
            shutil.copy2(source, packet_destination / source.name)


def validate_plan(text, protected=True):
    """Reject incomplete machine-readable plans before publishing them."""
    blocks = {}
    heading, fence, body = '', None, []
    for line in text.splitlines():
        match = re.match(r'^\s*(`{3,}|~{3,})(.*)$', line)
        if fence:
            if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
                if fence.startswith('```'):
                    blocks.setdefault(heading, []).append(body)
                fence, body = None, []
            else:
                body.append(line)
        elif match:
            fence, body = match[1], []
        elif re.match(r'^#{1,6}\s+', line):
            heading = re.sub(r'^#{1,6}\s+(?:\d+[.)]\s*)?', '', line).strip().lower()
    if fence:
        raise ValueError('Plan has an unclosed Markdown code fence')
    required_blocks = ['verification commands'] + (['protected verification paths'] if protected else [])
    for required in required_blocks:
        candidates = blocks.get(required, [])
        if len(candidates) != 1 or not any(line.strip() and not line.lstrip().startswith('#') for line in candidates[0]):
            raise ValueError('Plan requires one complete, nonempty fenced block under ' + required)


REVIEW_VALIDATORS = {
    'REQUIREMENTS_INTERPRETATION.md': 'requirements-context.py',
    'ADVERSARIAL_REVIEW.md': 'adversarial-context.py',
    'FINAL_AUDIT.md': 'final-audit-context.py',
    'MANUAL_CHECKLIST.md': 'checklist_document.py',
}


INVESTIGATION_DOCUMENTS = {
    'project-plan-investigate': ('.uncle/workflow/project-plan-investigation.md', 'PROJECT_PLAN.md'),
    'updated-plan-investigate': ('.uncle/workflow/updated-plan-investigation.md', 'UPDATED_PROJECT_PLAN.md'),
    'requirements-investigate': ('.uncle/workflow/requirements-investigation.md', 'REQUIREMENTS_INTERPRETATION.md'),
    'adversarial-review-investigate': ('.uncle/workflow/adversarial-review-investigation.md', 'ADVERSARIAL_REVIEW.md'),
    'final-audit-investigate': ('.uncle/workflow/final-audit-investigation.md', 'FINAL_AUDIT.md'),
    'manual-checklist-investigate': ('.uncle/workflow/manual-checklist-investigation.md', 'MANUAL_CHECKLIST.md'),
    'preflight-investigate': ('.uncle/workflow/preflight-investigation.md', 'PREFLIGHT_REPORT.md'),
    'implementation-investigate': ('.uncle/workflow/implementation-notes-investigation.md', 'IMPLEMENTATION_NOTES.md'),
    'repair-investigate': ('.uncle/workflow/repair-notes-investigation.md', 'REPAIR_NOTES.md'),
}


def validate_investigation(document, text):
    """Use the destination's checks, isolating validators' canonical exports.

    Probing a candidate must not publish any side effects. The driver still
    exports and validates the adopted file through its ordinary handoff.
    """
    if document in ('PROJECT_PLAN.md', 'UPDATED_PROJECT_PLAN.md'):
        import repair_document_format
        import plan_steps
        repaired, _ = repair_document_format.repair_text(document, text)
        validate_plan(repaired, protected=document == 'UPDATED_PROJECT_PLAN.md')
        if re.search(r'^#{1,6}\s+(?:\d+[.)]\s+)?Implementation\s+(?:order|sequence|steps|plan)\b', repaired, re.M | re.I):
            steps = plan_steps.extract(repaired)
            if not steps or not any(step.get('owns') for step in steps):
                raise ValueError('Plan requires numbered implementation steps with explicit `Owns: ...` file lists '
                                 '(for example: 1. Scaffold — Owns: `package.json`, `vite.config.js`) '
                                 'under `## Implementation order` covering every planned and protected file')
        return repaired
    if document in ('IMPLEMENTATION_NOTES.md', 'REPAIR_NOTES.md'):
        # These handoffs are preserved as Markdown fragments by the driver.
        # Use their explicit section contract for both tool writes and capture;
        # a heading-only status message is not complete notes.
        from reviewer_output import check
        check(text, 'self-hosted investigation')
        headings = ('Changed files', 'Deviations', 'Unresolved concerns', 'Plan blockers')
        if document == 'REPAIR_NOTES.md':
            headings += ('Findings not fixed',)
        for heading in headings:
            if not re.search(r'^##[ \t]+' + re.escape(heading) + r'[ \t]*\n(?:[ \t]*\n)*(?!#)\S', text, re.M):
                raise ValueError('Missing or empty investigation section: ' + heading)
        return
    with tempfile.TemporaryDirectory(prefix='uncle-capture-check-') as directory:
        candidate = Path(directory) / document
        candidate.write_text(text, encoding='utf-8')
        if document == 'PREFLIGHT_REPORT.md':
            import acceptance_context
            acceptance_context.export_json(candidate, directory)
            acceptance_context.validate_canonical(Path(directory) / '.uncle/workflow/documents/PREFLIGHT_REPORT.json')
            return
        from process_tree import python3_executable
        result = subprocess.run([python3_executable(), '-B', str(Path(__file__).parent / REVIEW_VALIDATORS[document]),
                                 '--validate', str(candidate)], cwd=directory, capture_output=True, text=True, timeout=60)
        if result.returncode:
            reason = (result.stderr or result.stdout).strip().splitlines()
            raise ValueError(reason[0] if reason else 'Invalid ' + document)


class InvalidReviewerDocument(ValueError):
    """The reviewer's final message is not the document the stage owns."""


# Text that can only come from the driver's own terminal/log narration, never
# from a reviewer's document, whatever its schema. A verbose self-hosted model
# has echoed a prior turn's tool-log/driver output back inside its own
# response before, and the fenced-document extraction in reviewer_document()
# does not defend against garbage placed outside any fence at all. Catching
# it here, generically, means every reviewer artifact gets this guard, not
# only the ones with a dedicated per-document format validator below.
DRIVER_NARRATION_MARKERS = (
    '{"type": "result"',
    'Current workflow state:',
    'System: Workflow stopped',
    'Recovery: ask about the failure',
)
PLACEHOLDER_PACKET_ID = re.compile(r'^\s*(?:no\s+finding|none|n/?a|tbd)(?:\s|$|[-_:])', re.I)


def validate_reviewer_document(output, document):
    """Run the artifact's own format validator on the candidate text.

    A reviewer's artifact is its last message, and its last message is not
    always the review: after OpenCode compacts a full context the model
    answers the compaction prompt -- "what did we do so far" -- and that
    summary was written as .uncle/docs/ADVERSARIAL_REVIEW.md. The agent path already
    validates a plan before publishing it; the reviewer path published
    whatever came back.
    """
    marker = next((m for m in DRIVER_NARRATION_MARKERS if m in document), None)
    if marker:
        raise InvalidReviewerDocument(
            'Reviewer response is not a valid %s: contains driver narration (%r), not the document itself'
            % (Path(output).name, marker))
    validator = REVIEW_VALIDATORS.get(Path(output).name)
    if not validator:
        return
    with tempfile.NamedTemporaryFile('w', suffix='.md', prefix='reviewer-candidate-', delete=False, encoding='utf-8') as handle:
        handle.write(document)
        candidate = handle.name
    try:
        from process_tree import python3_executable
        result = subprocess.run([python3_executable(), '-B', str(Path(__file__).parent / validator), '--validate', candidate],
                                capture_output=True, text=True, timeout=60)
    finally:
        os.unlink(candidate)
    if result.returncode:
        reason = (result.stderr or result.stdout).strip().splitlines()
        reason = reason[0] if reason else 'validator rejected the document'
        reason = reason.split('. Correct the saved')[0]
        raise InvalidReviewerDocument('Reviewer response is not a valid %s: %s' % (Path(output).name, reason))


def reviewer_packet(response, output):
    """Return a strict JSON worker packet without Markdown document extraction."""
    text = strip_reasoning(response).strip()
    artifact_json = _artifact_json_module()
    payload_text = artifact_json.unfence_json(text)
    try:
        payload = artifact_json.loads_response_json(text)
    except json.JSONDecodeError as error:
        raise InvalidReviewerDocument('Reviewer response is not valid JSON for %s: %s' % (Path(output).name, error))
    if (not isinstance(payload, dict) or payload.get('schema') != 'uncle.artifact/v1'
            or not str(payload.get('kind', '')).endswith(('-worker-packet', '-reconcile-packet'))):
        raise InvalidReviewerDocument('Reviewer response is not a worker packet for %s' % Path(output).name)
    if payload.get('kind') == 'manual-checklist-reconcile-packet':
        if any(not isinstance(payload.get(k), list) for k in ('drop', 'modify', 'add')):
            raise InvalidReviewerDocument('Reviewer manual-checklist reconcile packet requires drop/modify/add arrays for %s' % Path(output).name)
        return json.dumps(payload, indent=2, sort_keys=True) + '\n'
    if payload.get('kind') == 'test-review-worker-packet':
        rows = payload.get('rows')
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get('id'), str) or not isinstance(row.get('status'), str) or not isinstance(row.get('evidence'), str) for row in rows):
            raise InvalidReviewerDocument('Reviewer test-review packet rows must be an array for %s' % Path(output).name)
        for index, row in enumerate(rows, 1):
            if PLACEHOLDER_PACKET_ID.match(row['id'].strip()):
                raise InvalidReviewerDocument('Reviewer test-review row %d needs a stable finding ID, not placeholder %r for %s'
                                              % (index, row['id'].strip(), Path(output).name))
        return json.dumps(payload, indent=2, sort_keys=True) + '\n'
    if payload.get('kind') == 'manual-checklist-worker-packet':
        checks = payload.get('checks')
        if not isinstance(checks, list) or any(not isinstance(check, dict) or not isinstance(check.get('id'), str) or not isinstance(check.get('exact_action'), str) or not isinstance(check.get('expected_result'), str) for check in checks):
            raise InvalidReviewerDocument('Reviewer manual-checklist packet checks must be an array for %s' % Path(output).name)
        return json.dumps(payload, indent=2, sort_keys=True) + '\n'
    findings = payload.get('findings')
    if not isinstance(findings, list):
        raise InvalidReviewerDocument('Reviewer packet findings must be an array for %s' % Path(output).name)
    required = ('id', 'gap', 'evidence', 'risk', 'required_correction') if payload.get('kind') == 'updated-plan-worker-packet' else ('id', 'summary')
    for index, finding in enumerate(findings, 1):
        if not isinstance(finding, dict) or any(not isinstance(finding.get(key), str) or not finding[key].strip() for key in required):
            raise InvalidReviewerDocument('Reviewer packet finding %d is missing a required nonempty field for %s' % (index, Path(output).name))
        identifier = finding['id'].strip()
        if PLACEHOLDER_PACKET_ID.match(identifier):
            raise InvalidReviewerDocument('Reviewer packet finding %d needs a stable finding ID, not placeholder %r for %s'
                                          % (index, identifier, Path(output).name))
        # The shared panel collator merges duplicate observations by stable
        # ID, retaining every evidence and correction value.  Do not reject a
        # valid packet solely because a self-hosted model reused an ID.
    return json.dumps(payload, indent=2, sort_keys=True) + '\n'


def reviewer_json_artifact(response, output):
    """Return a canonical parent-review JSON artifact without worker coercion.

    Both worker packets and parent artifacts now use ``.json`` paths.  A
    filename suffix therefore cannot decide their schema: adversarial-review
    emits ``kind: adversarial-review``, while only panel specialists emit a
    ``*-worker-packet`` kind.  The stage driver owns kind-specific validation
    after this boundary; here we only reject prose or an invalid envelope.
    """
    text = strip_reasoning(response).strip()
    artifact_json = _artifact_json_module()
    payload_text = artifact_json.unfence_json(text)
    try:
        payload = artifact_json.loads_response_json(text)
    except json.JSONDecodeError as error:
        raise InvalidReviewerDocument('Reviewer response is not valid JSON for %s: %s' % (Path(output).name, error))
    if (not isinstance(payload, dict) or payload.get('schema') != 'uncle.artifact/v1'
            or not isinstance(payload.get('kind'), str) or payload['kind'].endswith('-worker-packet')):
        raise InvalidReviewerDocument('Reviewer response is not a canonical JSON artifact for %s' % Path(output).name)
    return json.dumps(payload, indent=2, sort_keys=True) + '\n'


def reviewer_expects_worker_packet(stage, output):
    """Whether this reviewer invocation owns a specialist panel packet."""
    return '-worker-' in (stage or '') or '-panel' in Path(output).parent.name


def reviewer_document(response):
    """A reviewer's response with any leading think-aloud removed.

    No title synthesis, no rejection: the reviewer owns this artifact and the
    validators downstream judge its content. This only drops text that cannot
    be part of the document. A response with no heading at all is returned
    unchanged so the stage's own validator reports the real problem.

    A fenced block elsewhere in the response is stronger evidence of "the
    actual document" than an early line that merely matches the heading regex:
    a stray fragment of prior analysis ("### ~~MC-005~~ [DELETED: ...]") can
    look exactly like a heading while being nowhere near the real content,
    which the model then produced, correctly, inside its own fence further
    down. Once, a corrupted .uncle/docs/MANUAL_CHECKLIST.md was exactly this: 37 lines of
    leftover think-aloud starting with a heading-shaped fragment, then the
    real checklist fenced in full below it -- and the naive first-heading scan
    published the whole thing, fence markers included, as the document.
    """
    text = strip_reasoning(response).strip()
    lines = text.splitlines()

    def first_heading(candidate):
        return next((i for i, line in enumerate(candidate) if re.match(r'^#{1,6}\s+\S', line)), None)

    # Check every closed fence, not just the first: a verbose response can
    # wrap throwaway commentary, a stub outline, or tool-call narration in an
    # earlier bare fence before the real document's own fence further down.
    # Stopping at the first fence that doesn't qualify abandoned fence-scanning
    # entirely and fell through to the naive whole-response scan below, which
    # is exactly how a real .uncle/docs/MANUAL_CHECKLIST.md landed on disk as a stub
    # table of contents followed by narration and JSON tool-log blobs: the
    # real, complete, fenced checklist further down was never even looked at.
    fence_open = re.compile(r'^(`{3,}|~{3,})(?:markdown|md)?\s*$')
    for index, line in enumerate(lines):
        match = fence_open.match(line)
        if not match:
            continue
        fence = match[1]
        closing = next((j for j in range(index + 1, len(lines)) if lines[j].strip() == fence), None)
        if closing is None:
            continue
        inner = lines[index + 1:closing]
        inner_start = first_heading(inner)
        if inner_start is not None:
            return '\n'.join(inner[inner_start:]).strip() + '\n'

    start = first_heading(lines)
    if start is None:
        # No heading anywhere. One definition of "is this a document" for every
        # runner lives in reviewer_output; see it for why this check exists.
        from reviewer_output import check as _check_document
        _check_document(text, 'self-hosted reviewer')
        return text.rstrip() + '\n'
    if start == 0:
        return text.rstrip() + '\n'
    return '\n'.join(lines[start:]).strip() + '\n'


def _artifact_json_module():
    _spec = importlib.util.spec_from_file_location('artifact_json', Path(__file__).with_name('artifact_json.py'))
    _module = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(_module)
    return _module


def _plan_patch_module():
    _spec = importlib.util.spec_from_file_location('plan_patch', Path(__file__).with_name('plan_patch.py'))
    _module = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(_module)
    return _module


# The base document a patch-shaped synthesis response (see
# updated_plan_synthesis_prompt.py) applies against. Mirrors
# publish_agent_artifact.py's PATCH_BASE for the same reason:
# 'updated-change-plan' revises CHANGE_PLAN.md in place, so its base and its
# own target share a name.
PATCH_BASE = {
    'updated-plan': 'PROJECT_PLAN.md',
    'updated-change-plan': 'CHANGE_PLAN.md',
}


def expand_patch_response(text, root, stage_name):
    """Reconstruct `narrative` from `patch` in a self-hosted response's JSON.

    self_hosted.py validates and renders a plan/change-plan response itself
    (document_response(), publish_plan_json()) before the shell driver's own
    publish_agent_artifact.py ever sees it. Those still require `narrative`
    directly, so a correct patch-only response -- exactly what
    updated_plan_synthesis_prompt.py now asks for -- failed here first with
    "change-plan has no narrative", regardless of whether it arrived by file
    or by chat recovery. Any response that isn't a patch-shaped JSON object
    for one of these stages is returned unchanged."""
    if stage_name not in PATCH_BASE:
        return text
    artifact_json = _artifact_json_module()
    unfenced = artifact_json.unfence_json(text)
    try:
        payload = json.loads(unfenced)
    except (ValueError, TypeError):
        return text
    if not isinstance(payload, dict) or 'patch' not in payload:
        return text
    try:
        base = artifact_json.read(root, PATCH_BASE[stage_name])
    except (OSError, ValueError) as error:
        raise ValueError('patch: base document %s is missing or invalid: %s'
                         % (PATCH_BASE[stage_name], error)) from error
    payload['narrative'] = _plan_patch_module().apply_patch(base.get('narrative') or '', payload['patch'])
    return json.dumps(payload)


def is_json_response(text):
    """True when TEXT (a chat response or a file the model wrote directly)
    is our JSON contract rather than already-rendered Markdown. A model that
    writes the file itself, ignoring the 'no file tools' instruction, still
    writes the same JSON contract into it -- this lets a caller detect that
    and route it through document_response()'s render step regardless of
    which of the two the content came from."""
    return _artifact_json_module().unfence_json(text).startswith('{')


def document_response(response, artifact, expected_kind='plan', require_dispositions=False, root=None):
    text = strip_reasoning(response).strip()
    _artifact_json = _artifact_json_module()
    unfenced = _artifact_json.unfence_json(text)
    if expected_kind == 'change-planning-bundle' and unfenced.startswith('{'):
        try:
            payload = _artifact_json.loads_response_json(text)
        except ValueError as error:
            raise ValueError('Invalid change-planning-bundle JSON response') from error
        if payload.get('schema') != 'uncle.artifact/v1' or payload.get('kind') != 'change-planning-bundle':
            raise ValueError('wrong change-planning-bundle JSON schema')
        return json.dumps(payload, ensure_ascii=False) + '\n'
    if Path(artifact).name == 'REQUIREMENTS_INTERPRETATION.md' and unfenced.startswith('{'):
        try:
            payload = json.loads(unfenced)
        except json.JSONDecodeError as error:
            raise ValueError('Invalid requirements-interpretation JSON response; original preserved') from error
        if payload.get('schema') != 'uncle.artifact/v1' or payload.get('kind') != 'requirements-interpretation':
            raise ValueError('wrong requirements-interpretation JSON schema')
        try:
            return _artifact_json.render_requirements(payload, strict=True) + '\n'
        except KeyError as error:
            raise ValueError('Requirements-interpretation JSON missing a required section: %s' % error) from error
    if Path(artifact).name in ('PROJECT_PLAN.md', 'UPDATED_PROJECT_PLAN.md', 'CHANGE_PLAN.md') and unfenced.startswith('{'):
        try:
            payload = json.loads(unfenced)
        except json.JSONDecodeError as error:
            raise ValueError('Invalid plan JSON response; original preserved') from error
        if payload.get('schema') != 'uncle.artifact/v1' or payload.get('kind') != expected_kind:
            raise ValueError('wrong plan JSON schema')
        try:
            from plan_model import plan_stage, publish_records, renumber_enabled
            stage = plan_stage(payload, artifact)
            if renumber_enabled(payload, root or Path.cwd(), stage):
                payload = publish_records(payload, root or Path.cwd(), stage=stage)
            if expected_kind == 'change-plan':
                return _artifact_json.render_change_plan(payload, require_dispositions=require_dispositions) + '\n'
            protected = Path(artifact).name == 'UPDATED_PROJECT_PLAN.md'
            return _artifact_json.render_plan(payload, protected=protected) + '\n'
        except ValueError as error:
            raise ValueError('Plan JSON response: %s; original preserved' % error) from error
    if any(marker in text for marker in ('<<<<<<< SEARCH', '>>>>>>> REPLACE')):
        raise ValueError('Expected Markdown, received edit instructions; original preserved')
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(r'^#{1,6}\s+\S', line)), None)
    if start is None:
        raise ValueError('Expected a complete Markdown document; original preserved')
    # Models may precede the document with a filename or a short explanation.
    wrappers = [re.match(r'^(`{3,}|~{3,})(?:markdown|md)?\s*$', line) for line in lines[:start]]
    wrappers = [match[1] for match in wrappers if match]
    end = len(lines)
    if wrappers:
        fence = wrappers[-1]
        closing = [i for i in range(start, len(lines)) if lines[i].strip() == fence]
        if not closing:
            raise ValueError('Incomplete document response; original preserved')
        end = closing[-1]
    text = '\n'.join(lines[start:end]).strip()
    if not text.startswith('# '):
        text = '# ' + artifact + '\n\n' + text
    return text + '\n'


def preserve_updated_plan_contract(response, root):
    """Preserve an omitted protected path list from the approved plan.

    Omission is not a requested plan change.  Avoid a second model turn when
    a self-hosted model returns an otherwise valid updated plan without this
    long, unchanged required field.
    """
    text = _artifact_json_module().unfence_json(response)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return response
    if not isinstance(payload, dict) or payload.get('schema') != 'uncle.artifact/v1' or payload.get('kind') != 'plan':
        return response
    paths = payload.get('protected_verification_paths')
    if isinstance(paths, str) and paths.strip():
        return response
    if isinstance(paths, list) and paths and all(isinstance(path, str) and path.strip() for path in paths):
        # The prompt uses a string because the Markdown renderer consumes a
        # newline-delimited block, but models naturally emit a JSON list.
        # This is an unambiguous representation, so canonicalize it here.
        payload['protected_verification_paths'] = '\n'.join(paths)
        return json.dumps(payload, ensure_ascii=False)
    base = Path(root) / '.uncle/workflow/documents/PROJECT_PLAN.json'
    try:
        approved = json.loads(base.read_text(encoding='utf-8'))
        paths = approved['protected_verification_paths']
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return response
    if not isinstance(paths, str) or not paths.strip():
        return response
    payload['protected_verification_paths'] = paths
    return json.dumps(payload, ensure_ascii=False)


def publish_plan_json(response, artifact, root, expected_kind='plan', require_dispositions=False):
    """Publish the validated JSON source alongside its rendered Markdown view.

    The adapter renders plans for human approval, but the workflow consumes
    only canonical JSON.  Never reconstruct that packet from the rendered
    view: publish the already-validated response while it is still available.
    """
    module = _artifact_json_module()
    try:
        payload = module.loads_response_json(response)
    except ValueError:
        return False
    if (not isinstance(payload, dict) or payload.get('schema') != 'uncle.artifact/v1'
            or payload.get('kind') != expected_kind):
        return False
    if expected_kind == 'change-plan':
        module.render_change_plan(payload, require_dispositions=require_dispositions)
    else:
        module.render_plan(payload, protected=Path(artifact).name == 'UPDATED_PROJECT_PLAN.md')
    module.write(root, Path(artifact).name, payload)
    return True


def validate_requirements(text):
    if not re.search(r'^##\s+(?:10[.)]\s*)?(?:\*\*)?Definition of done(?:\*\*)?\s*#*\s*$', text, re.M | re.I):
        raise ValueError('Requirements interpretation lacks Definition of done; original preserved')


def publish_file_delivery(root, raw, expected_kind):
    """Publish a validated isolated agent artifact to the driver's handoff.

    Self-hosted agents run in a disposable copy of the project.  The model must
    write there so no planning attempt can touch the live tree; the driver,
    however, consumes ``UNCLE_ARTIFACT_DELIVERY`` in the live workflow tree.
    Previously we validated the isolated file and rendered its Markdown view,
    but omitted this one transfer.  Parent stages then reported a missing
    delivery even after a successful self-hosted run.
    """
    delivery = os.environ.get('UNCLE_ARTIFACT_DELIVERY', '')
    if not delivery:
        return
    # The driver passes an absolute "$STATE_DIR/..." path; shim callers pass
    # one relative to the live root.  Either is safe only inside the live
    # workflow tree.
    path = Path(delivery)
    workflow = (Path(root) / '.uncle/workflow').resolve()
    if '..' in path.parts or not (Path(root) / path).resolve().is_relative_to(workflow):
        raise ValueError('Refusing unsafe canonical artifact delivery path: ' + delivery)
    payload = _artifact_json_module().loads_response_json(raw)
    if (not isinstance(payload, dict) or payload.get('schema') != 'uncle.artifact/v1'
            or payload.get('kind') != expected_kind):
        raise ValueError('Refusing invalid canonical %s delivery' % expected_kind)
    target = root / path
    if target.is_symlink():
        raise ValueError('Refusing symlinked canonical artifact delivery: ' + str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, pending = tempfile.mkstemp(prefix='.' + target.name + '.', dir=target.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(raw.rstrip() + '\n')
        os.replace(pending, target)
    finally:
        if os.path.exists(pending):
            os.unlink(pending)



def repair_http_plan(values, prompt, root, raw, error, artifact, kind, usage,
                     protected=False, require_dispositions=False):
    """Keep the rejected JSON and ask only for anchored corrections, once.

    This is still the existing bounded retry. Both the repair tool and the
    caller run the normal validators; no repaired draft is trusted implicitly.
    """
    from http_agent import Policy, run_agent
    from self_hosted_http import conforms
    relative = '.uncle/workflow/plan-repair.json'
    schema = artifact_schema(kind, protected, require_dispositions)

    def validate(text):
        conforms(json.loads(text), schema)
        document = document_response(text, artifact, kind, require_dispositions, root=root)
        if kind == 'plan':
            validate_plan(document, protected=protected)

    policy = Policy(root, write=True, writable=[relative], drafts={relative: validate})
    path = policy.root / relative
    policy.drafts[path] = raw
    policy.draft_errors[path] = str(error)
    request = (prompt + '\n\nTargeted validation repair (overrides delivery instructions above):\n'
               'The existing JSON draft is retained at ' + relative + '. Validation failed: ' + str(error) +
               '\nUse read_file to inspect only the needed lines, then edit_file with a unique old_string and '
               'the minimal replacement. Keep all unaffected content. Do not write or return the full JSON '
               'again. The tools validate every edit. Finish with a brief status only after the error is fixed.')
    _, turns = run_agent(values, request, policy, output_token_limit(os.environ.get('UNCLE_STATUS_STAGE', '')),
                         turns=int(values.get('max_turns') or 80), usage=usage,
                         seconds=int(os.environ.get('WORKFLOW_SELF_HOSTED_SECONDS', '3600')))
    return path.read_text(encoding='utf-8'), turns


def run_opencode(side, values, prompt, root, stage=None, usage=None):
    from writer_deadline import deadline, seconds
    stage_name = stage or os.environ.get('UNCLE_STATUS_STAGE', '')
    if '-worker-edits-' in stage_name or '-worker-resolve-' in stage_name:
        with deadline(seconds(int(os.environ.get('WORKFLOW_SELF_HOSTED_SECONDS', '3600')))):
            return _run_stage(side, values, prompt, root, stage, usage)
    return _run_stage(side, values, prompt, root, stage, usage)


def _run_stage(side, values, prompt, root, stage=None, usage=None):
    # The normal OpenCode CLI has no observer attached while it runs.  Supply
    # validated reads from earlier stages up front, then ingest its canonical
    # JSON tool events below for the next stage.  Live sessions already do
    # this through native_stage, so never append the packet twice.
    if (stage or os.environ.get('UNCLE_STATUS_STAGE', '')) == 'preflight-investigate':
        from preflight_readonly import copy_project, temp_parent
        relative, document = INVESTIGATION_DOCUMENTS['preflight-investigate']
        with tempfile.TemporaryDirectory(prefix='uncle-preflight-investigation-', dir=temp_parent(root)) as temporary:
            staged = Path(temporary).resolve() / 'project'
            copy_project(root, staged)
            response, turns = run_http_agent(side, values, prompt, staged, usage=usage)
            candidate = staged / relative
            text = candidate.read_text(encoding='utf-8')
            validate_investigation(document, text)
            target = root / relative
            if target.is_symlink():
                raise ValueError('Refusing symlinked preflight investigation')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding='utf-8')
            return response, turns
    from read_cache import ReadCache
    read_cache = ReadCache(root)
    if os.environ.get('UNCLE_STEERING') != '1':
        prompt += read_cache.context(prompt)
    stage_name = stage or os.environ.get('UNCLE_STATUS_STAGE', '')
    artifact = PLAN_ARTIFACTS.get(stage_name) if side == 'agent' else None
    require_file_delivery = bool(os.environ.get('UNCLE_ARTIFACT_DELIVERY'))
    expected_kind = 'change-plan' if stage_name in ('change-plan', 'updated-change-plan') else 'plan'
    require_dispositions = stage_name == 'updated-change-plan'
    if side == 'agent' and os.environ.get('UNCLE_COMBINED_CHANGE_PLAN') == '1':
        # The driver publishes this one bundle into its three canonical
        # documents after validating every child packet. Keeping it outside
        # docs prevents a staged Markdown view from becoming a handoff.
        artifact = '.uncle/workflow/artifact-delivery/change-planning-bundle.json'
        expected_kind = 'change-planning-bundle'
    # `requirements-plan.md` deliberately shares the project-plan invocation
    # to avoid a second cold model context.  Its first required artifact is
    # the interpretation, however.  The isolated OpenCode adapter can safely
    # publish one artifact per invocation; publish that prerequisite and let
    # the normal PROJECT_PLAN state create the plan when necessary.  Without
    # this distinction the interpretation remained in the disposable staged
    # tree and VALIDATE_REQUIREMENTS inevitably failed.
    if stage_name == 'project-plan' and 'You perform two consecutive roles in a single pass' in prompt:
        artifact = PLAN_ARTIFACTS['requirements']
    if not artifact:
        if (http_transport() or stage_name.startswith('preflight-worker-')
                or os.environ.get('UNCLE_UPDATED_PLAN_CHEAP_RETRY') == '1'):
            kind = reviewer_artifact_kind(prompt)
            text, turns = run_http_agent(side, values, prompt, root, usage=usage, schema_kind=kind, read_cache=read_cache)
            delivery = os.environ.get('UNCLE_ARTIFACT_DELIVERY', '')
            if delivery and kind:
                # The schema-constrained answer is the delivery; nothing else may be.
                target_path = Path(delivery)
                if not target_path.is_absolute():
                    target_path = root / target_path
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_text(text, encoding='utf-8', newline='\n')
            return text, turns
        return _run_opencode(side, values, prompt, root, usage=usage, read_cache=read_cache)
    target = root / artifact
    if target.is_symlink():
        raise ValueError('Refusing to replace a symlinked plan')
    original = target.read_bytes() if target.exists() else None
    # OpenCode never edits the live project during planning. Publish only the
    # required document after validation; incidental model edits stay isolated.
    with tempfile.TemporaryDirectory(prefix='uncle-plan-') as directory:
        # macOS returns /var/folders/... here, a symlink to /private/var/folders/....
        # OpenCode resolves its own worktree root internally; handing it the
        # unresolved path makes every write inside `staged` look external to
        # that resolved root, so `external_directory: deny` blocks it -- the
        # model can edit nothing in its own sandbox and every delivery fails.
        staged = Path(directory).resolve() / 'project'
        excluded = shutil.ignore_patterns('.git', '.uncle', '.opencode*', 'node_modules', '.venv', 'venv', '__pycache__')
        def ignore(directory, names):
            return set(excluded(directory, names)) | {name for name in names if (Path(directory)/name).is_symlink()}
        shutil.copytree(root, staged, ignore=ignore)
        copy_generated_documents(root, staged)
        candidate = staged / artifact
        candidate.parent.mkdir(parents=True, exist_ok=True)
        if candidate.exists():
            candidate.unlink()
        use_http = http_transport()
        # Over HTTP the final message is the delivery; there is no Write tool.
        delivery_notice = '' if use_http else (
            '\nUse your Write tool to create the complete JSON object at ' + str(candidate) +
            '. This isolated delivery file is the only authoritative handoff. Do not write '
            'any other file. Your final chat response is diagnostics only and is ignored.')
        if artifact == '.uncle/docs/REQUIREMENTS_INTERPRETATION.md':
            request = (prompt + '\nReturn only one JSON object matching this contract as your final message; '
                       'do not return Markdown:\n'
                       '`{"schema":"uncle.artifact/v1","kind":"requirements-interpretation","sections":'
                       '{"required_functionality":"...","optional_functionality":"...","constraints":"...",'
                       '"user_visible_behaviors":"...","system_behaviors":"...","failure_behaviors":"...",'
                       '"ambiguities":"...","assumptions":"...","explicit_non_goals":"...","definition_of_done":"..."}}`.\n'
                       'Every section is a required, nonempty string; use the exact keys above.'
                       + delivery_notice)
            turns = 0
            for attempt in range(2):
                attempt_usage = {}
                canonical_response = None
                try:
                    if use_http:
                        response, count = run_http_agent('agent', values, request, staged, allow_shell=False, usage=attempt_usage,
                                                         schema_kind='requirements-interpretation', read_cache=read_cache)
                    else:
                        response, count = _run_opencode('agent', values, request, staged, allow_shell=False, usage=attempt_usage, diagnostic_root=root, usage_baseline=usage, read_cache=read_cache,
                                                         artifact_kind='requirements-interpretation')
                    turns += count
                finally:
                    if usage is not None:
                        for key, value in attempt_usage.items():
                            usage[key] = usage.get(key, 0) + value if isinstance(value, (int, float)) else value
                try:
                    if candidate.is_symlink():
                        raise ValueError('Refusing a symlinked requirements document')
                    if candidate.is_file():
                        file_text = candidate.read_text(encoding='utf-8')
                        canonical_response = file_text
                        document = document_response(file_text, artifact) if is_json_response(file_text) else file_text
                    elif not require_file_delivery or is_json_response(response):
                        # Either compatibility mode, or a complete, schema-shaped
                        # response that never reached the Write tool -- seen live,
                        # twice in a row, even after the retry's own "Use Write"
                        # correction. A real result should not be discarded for
                        # landing in chat instead of the delivery file; every
                        # check below still applies unchanged. Unfence it first:
                        # publish_file_delivery() below writes this text verbatim,
                        # and the delivery file must be bare JSON, not a fence.
                        canonical_response = _artifact_json_module().unfence_json(response) if is_json_response(response) else response
                        document = document_response(response, artifact)
                    else:
                        raise ValueError('requirements agent did not write canonical JSON delivery: ' + str(candidate))
                    validate_requirements(document)
                except ValueError as error:
                    logs = root/'.uncle/workflow/logs'
                    logs.mkdir(parents=True, exist_ok=True)
                    fd, rejected = tempfile.mkstemp(prefix='requirements-rejected-', suffix='.md', dir=logs)
                    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                        stream.write(response)
                        if candidate.is_file() and not candidate.is_symlink():
                            stream.write('\n\n--- Candidate file ---\n' + candidate.read_text(encoding='utf-8'))
                    if candidate.exists() or candidate.is_symlink():
                        candidate.unlink()
                    if attempt:
                        raise ValueError(str(error) + '; rejected response saved to ' + rejected) from None
                    print('Requirements response format rejected; retrying once. Response saved to ' + rejected, file=sys.stderr)
                    request += '\nThe previous response was rejected: ' + str(error) + '\nReturn only the full document, with no introductory text or edit instructions.'
                    continue
                candidate.write_text(document, encoding='utf-8', newline='\n')
                if is_json_response(canonical_response):
                    raw = canonical_response
                    payload = _artifact_json_module().loads_response_json(raw)
                    _artifact_json_module().write(root, Path(artifact).name, payload)
                    publish_file_delivery(root, raw, 'requirements-interpretation')
                break
        else:
            protected_fields = (', "protected_verification_paths":"..."' if Path(artifact).name == 'UPDATED_PROJECT_PLAN.md' else '')
            # A sealed synthesis prompt asks for dispositions and a patch against the base
            # plan.  Appending the full-plan contract below as well told the model to write
            # the entire plan, against its own instructions and the enforced schema.
            synthesis = SYNTHESIS_MARKER in prompt and expected_kind in ('plan', 'change-plan')
            if synthesis:
                patch_fields = ('"dispositions":[{"finding":"AR-001","disposition":"Accepted","reason":"...","plan_change":"..."}],'
                                '"patch":{"replace_text":[{"heading":"...","old":"...","new":"..."}],"edit_sections":[],"insert_sections":[]}')
                kind_fields = '"kind":"%s",%s' % (expected_kind, patch_fields)
            elif expected_kind == 'change-planning-bundle':
                kind_fields = ('"kind":"change-planning-bundle","baseline_report":{"schema":"uncle.artifact/v1","kind":"baseline-report","narrative":"...","verification_commands":"..."},'
                               '"change_spec":{"schema":"uncle.artifact/v1","kind":"change-spec","narrative":"...","acceptance_criteria":[{"id":"AC-1","criterion":"...","verification":"..."}]},'
                               '"change_plan":{"schema":"uncle.artifact/v1","kind":"change-plan","narrative":"..."}')
            else:
                kind_fields = ('"kind":"change-plan","narrative":"...","dispositions":[{"finding":"AR-001","disposition":"Accepted","reason":"...","plan_change":"..."}]'
                               if expected_kind == 'change-plan' else '"kind":"plan","narrative":"...","verification_commands":"..."' + protected_fields)
            if synthesis:
                tail = ('Name only the sections you change in `patch`; every other section carries over from the base plan. '
                        'Do not write a `narrative`, verification commands, or protected paths; the driver carries them forward.')
            else:
                tail = ('`verification_commands` is the exact shell commands block, as plain text (no fence markers). '
                        '`narrative` is everything else the plan needs to say, as one Markdown block.')
            request = (prompt + '\nCreate one JSON object matching this contract; do not return Markdown:\n'
                       '`{"schema":"uncle.artifact/v1",' + kind_fields + '}`.\n' + tail + delivery_notice)
            turns = 0
            repair = None
            for attempt in range(2):
                attempt_usage = {}
                canonical_response = None
                try:
                    if use_http and repair is not None:
                        response, count = repair_http_plan(values, request, staged, *repair, artifact, expected_kind,
                                                           attempt_usage, protected=Path(artifact).name == 'UPDATED_PROJECT_PLAN.md',
                                                           require_dispositions=require_dispositions)
                    elif use_http:
                        response, count = run_http_agent(side, values, request, staged, allow_shell=False, usage=attempt_usage,
                                                         schema_kind=expected_kind, read_cache=read_cache,
                                                         protected=Path(artifact).name == 'UPDATED_PROJECT_PLAN.md',
                                                         require_dispositions=require_dispositions)
                    else:
                        response, count = _run_opencode(side, values, request, staged, allow_shell=False, usage=attempt_usage, diagnostic_root=root, usage_baseline=usage, read_cache=read_cache,
                                                         artifact_kind=expected_kind)
                    turns += count
                finally:
                    if usage is not None:
                        for key, value in attempt_usage.items():
                            usage[key] = usage.get(key, 0) + value if isinstance(value, (int, float)) else value
                if candidate.is_symlink():
                    raise ValueError('Refusing a symlinked plan; original preserved')
                response = expand_patch_response(response, root, stage_name)
                try:
                    if candidate.exists():
                        file_text = expand_patch_response(candidate.read_text(encoding='utf-8'), root, stage_name)
                        if is_json_response(file_text):
                            if Path(artifact).name == 'UPDATED_PROJECT_PLAN.md':
                                file_text = preserve_updated_plan_contract(file_text, root)
                            canonical_response = file_text
                            candidate.write_text(document_response(file_text, artifact, expected_kind, require_dispositions, root=root), encoding='utf-8', newline='\n')
                    elif not require_file_delivery or is_json_response(response):
                        # Either compatibility mode, or a complete, schema-shaped
                        # response that never reached the Write tool -- seen live,
                        # twice in a row, even after the retry's own "Use Write"
                        # correction, discarding a real plan revision that had
                        # cost several minutes of generation. Every check below
                        # (validate_plan, publish_plan_json, publish_file_delivery)
                        # still applies unchanged; only the source is widened.
                        if Path(artifact).name == 'UPDATED_PROJECT_PLAN.md':
                            response = preserve_updated_plan_contract(response, root)
                        # Unfence it first: publish_file_delivery() below writes
                        # this text verbatim, and the delivery file must be bare
                        # JSON, not a fence -- candidate.exists() always held bare
                        # text because a model that used Write never fenced it.
                        canonical_response = _artifact_json_module().unfence_json(response) if is_json_response(response) else response
                        candidate.write_text(document_response(response, artifact, expected_kind, require_dispositions, root=root), encoding='utf-8', newline='\n')
                    else:
                        raise ValueError('plan agent did not write canonical JSON delivery: ' + str(candidate))
                    if expected_kind == 'plan':
                        validate_plan(candidate.read_text(encoding='utf-8'), protected=artifact == '.uncle/docs/UPDATED_PROJECT_PLAN.md')
                    if (canonical_response is not None and is_json_response(canonical_response)
                            and expected_kind != 'change-planning-bundle'
                            and not publish_plan_json(canonical_response, artifact, root, expected_kind, require_dispositions)):
                        raise ValueError('Plan JSON response could not be published canonically; original preserved')
                    if canonical_response is not None and is_json_response(canonical_response):
                        publish_file_delivery(root, canonical_response, expected_kind)
                except ValueError as error:
                    logs = root/'.uncle/workflow/logs'
                    logs.mkdir(parents=True, exist_ok=True)
                    fd, rejected = tempfile.mkstemp(prefix=Path(artifact).name.removesuffix('.md').lower() + '-rejected-', suffix='.md', dir=logs)
                    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                        stream.write(response)
                        if candidate.is_file():
                            stream.write('\n\n--- Candidate file ---\n' + candidate.read_text(encoding='utf-8'))
                    if attempt:
                        raise ValueError(str(error) + '; rejected response saved to ' + rejected) from None
                    if candidate.exists():
                        candidate.unlink()
                    print('Plan response format rejected; retrying once. Response saved to ' + rejected, file=sys.stderr)
                    if use_http:
                        repair = (canonical_response or response, str(error))
                    else:
                        request += ('\nThe previous response was rejected: ' + str(error) +
                                    '\nUse Write to replace the required isolated delivery file with the complete JSON object again, exactly matching the contract above. Do not write Markdown or any other file.')
                    continue
                break
        if not candidate.is_file() or candidate.is_symlink():
            raise ValueError('OpenCode did not produce a regular ' + artifact + '; original plan preserved')
        contents = candidate.read_bytes()
        if artifact == '.uncle/docs/REQUIREMENTS_INTERPRETATION.md':
            validate_requirements(contents.decode('utf-8'))
        elif expected_kind == 'plan':
            validate_plan(contents.decode('utf-8'), protected=artifact == '.uncle/docs/UPDATED_PROJECT_PLAN.md')
        if target.is_symlink():
            raise ValueError('Plan changed during generation; refusing to overwrite it')
        if (target.read_bytes() if target.exists() else None) != original:
            # In combined change-planning mode the artifact is the driver's delivery file, and
            # publish_file_delivery() above has already written the canonical result there.
            delivery = os.environ.get('UNCLE_ARTIFACT_DELIVERY', '')
            if delivery and (Path(root) / delivery).resolve() == target.resolve():
                return response, turns
            raise ValueError('Plan changed during generation; refusing to overwrite it')
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, pending = tempfile.mkstemp(prefix='.' + Path(artifact).name + '.', dir=target.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(contents)
            os.replace(pending, target)
        finally:
            if os.path.exists(pending): os.unlink(pending)
        return response, turns


def _run_opencode(side, values, prompt, root, allow_shell=True, usage=None, diagnostic_root=None, usage_baseline=None, read_cache=None, artifact_kind=None):
    from process_tree import start_check, launch_command, kill_tree, finish_check
    seconds = int(os.environ.get('WORKFLOW_SELF_HOSTED_SECONDS', '3600'))
    if seconds < 1:
        raise ValueError('WORKFLOW_SELF_HOSTED_SECONDS must be positive')
    # A reviewer has one authoritative output: its document.  In a live
    # steering session, a conversational question can arrive after the review
    # request and its answer becomes the adapter's final message, replacing
    # the requested checklist/audit/plan artifact.  Keep live steering for
    # agents, where conversation is part of their work, but run reviewers as
    # one isolated document request.
    if os.environ.get('UNCLE_STEERING') == '1' and side != 'reviewer':
        from native_stage import Stage
        from native_opencode import run as native_run
        adapter = Stage('self-hosted', side, os.environ.get('UNCLE_STATUS_STAGE', ''), [], prompt=prompt)
        adapter.model = values['model']
        adapter.usage_baseline = dict(usage_baseline or {})
        with runner_directory(prefix='uncle-opencode-live-') as directory:
            try:
                adapter.watch_parent()
                native_run(adapter, directory, values=values, root=root, allow_shell=allow_shell)
                if not adapter.answer.strip():
                    raise ValueError('OpenCode returned no response')
                ensure_output_complete({'output_tokens': adapter.usage.get('output_tokens')},
                                       output_token_limit(os.environ.get('UNCLE_STATUS_STAGE', '')))
                if artifact_kind:
                    artifact = canonical_response_from_texts([adapter.answer, adapter.final_answer], artifact_kind)
                    if artifact is not None:
                        return artifact, 1
                return adapter.final_answer or adapter.answer, 1
            finally:
                adapter.parent_watch_stop.set()
                if adapter.channel:
                    adapter.status('steering_closed', channel=str(adapter.channel))
                if usage is not None:
                    usage['input_tokens'] = adapter.usage['input_tokens'] + adapter.usage['cache_read_input_tokens'] + adapter.usage['cache_creation_input_tokens']
                    usage['output_tokens'] = adapter.usage['output_tokens']
                    if adapter.cost is not None:
                        usage['_total_cost_usd'] = adapter.cost
                    usage['total_tokens'] = usage['input_tokens'] + usage['output_tokens']
                if adapter.child is not None:
                    if adapter.child.poll() is None:
                        kill_tree(adapter.child)
                        adapter.child.wait()
                    finish_check(adapter.child)
    with runner_directory(prefix='uncle-opencode-') as directory:
        command, env = opencode_invocation(side, values, prompt, root, directory, allow_shell=allow_shell)
        try:
            with (Path(directory)/'output.log').open('wb') as log:
                child = start_check(launch_command(command), cwd=root, env=env,
                                    stdout=log, stderr=subprocess.STDOUT)
                deadline = time.monotonic() + seconds
                output_size = 0
                try:
                    while True:
                        try:
                            status = child.wait(timeout=.1)
                            break
                        except subprocess.TimeoutExpired:
                            size = os.fstat(log.fileno()).st_size
                            if size > output_size:
                                from writer_deadline import progress
                                progress()
                                output_size = size
                            if time.monotonic() >= deadline:
                                raise ValueError(f'OpenCode exceeded its {seconds}-second time limit')
                finally:
                    try:
                        if child.poll() is None:
                            kill_tree(child)
                            child.wait()
                    finally:
                        finish_check(child)
                    if usage is not None:
                        usage.update(opencode_usage(Path(directory)/'output.log'))
            if status:
                # Do not expose CLI diagnostics that may contain inherited secrets.
                raise ValueError(f'OpenCode exited with status {status}; check its installation and endpoint configuration')
            try:
                if read_cache is not None:
                    for runner_event in opencode_events(Path(directory)/'output.log'):
                        read_cache.observe(runner_event)
                response, turns = response_from_events(Path(directory)/'output.log', artifact_kind=artifact_kind)
            except ValueError:
                diagnostic = (Path(directory)/'output.log').read_text(encoding='utf-8', errors='replace')
                if re.search(r'APITimeoutError|litellm\.Timeout|provider timed out', diagnostic, re.I):
                    raise ValueError('Model API requests timed out without a response; check model-server logs, capacity, and proxy timeouts') from None
                raise
            ensure_output_complete(opencode_usage(Path(directory)/'output.log'), output_token_limit())
            return response, turns
        except (ValueError, OSError) as error:
            try:
                logs = (diagnostic_root or root)/'.uncle/workflow/logs'
                logs.mkdir(parents=True, exist_ok=True)
                output = Path(directory)/'output.log'
                detail = output.read_text(encoding='utf-8', errors='replace')[-262144:] if output.exists() else ''
                key = values.get('api_key', '')
                if key:
                    detail = detail.replace(key, '[REDACTED]')
                detail = re.sub(r'(?i)(bearer\s+)[^\s"\']+', r'\1[REDACTED]', detail)
                fd, saved = tempfile.mkstemp(prefix='opencode-failure-', suffix='.log', dir=logs)
                with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                    stream.write(str(error) + '\n\n' + (detail or 'OpenCode produced no console output.\n'))
            except OSError:
                raise error
            # Keep the type: a truncation must still read as one to the retry in
            # main(), and an OSError as an OSError to its callers.
            wrapped = type(error)(str(error) + '; diagnostic log: ' + saved) if isinstance(error, ValueError) \
                else ValueError(str(error) + '; diagnostic log: ' + saved)
            raise wrapped from None


APPLY_ALL_STAGES = ('requirements change-spec project-plan change-plan adversarial-review updated-plan '
                    'updated-change-plan preflight implementation repair test-review manual-checklist '
                    'execute-checklist final-audit').split()


def validate_profile(value=None):
    """The one profile check for models, choose-model, set-key and apply-all: absent, aws-bedrock or anthropic-api only."""
    if value is None or value == '':
        return SELF_HOSTED if value is None else None
    return value if value in PROFILES else None


def profile_menu(config, choose=False, profile=SELF_HOSTED):
    import getpass
    bedrock = profile in PROFILES
    label = LABELS.get(profile, '')
    keys = read_keys(config, profile)
    profiles = keys.setdefault('__opencode_models__', {})
    if choose and bedrock:
        names = sorted(profiles)
        if not names:
            print('No %s models are configured; add models in Configure → %s' % (label, label), file=sys.stderr)
            return 1
        for name in names:
            print('  ' + name, file=sys.stderr)
        print('%s model name: ' % label, end='', file=sys.stderr, flush=True)
        try:
            name = input().strip()
        except EOFError:
            name = ''
        key = name if name in profiles else _bedrock_model(name) if name else ''
        if key not in profiles:
            print('Choose a configured %s model; add models in Configure → %s' % (label, label), file=sys.stderr)
            return 1
        print(profiles[key].get('model') or key.removeprefix('local/'))
        return 0
    if choose:
        for name in sorted(profiles):
            print('  ' + name, file=sys.stderr)
        print('OpenCode model name: ', end='', file=sys.stderr, flush=True)
        name = local_model(input().strip())
        if name not in profiles:
            raise ValueError('Choose a configured OpenCode model; add models in Configure → OpenCode self-hosted models')
        print(name)
        return 0
    old = connection_settings(keys)
    if profile == ANTHROPIC:
        return _anthropic_configure(config, keys, old, profile)
    if bedrock:
        return _bedrock_configure(config, keys, old, profile)
    url = input('Base URL [' + old.get('base_url', '') + ']: ').strip() or old.get('base_url', '')
    key = getpass.getpass('API key (hidden; blank keeps existing): ').strip() or old.get('api_key', '')
    print('Discovering OpenCode models…', flush=True)
    names = refresh_models(keys, url, key)
    save_keys(config, keys, profile)
    print(f'Loaded {len(names)} OpenCode models: ' + ', '.join(names))
    return 0


def _bedrock_configure(config, keys, old, profile):
    """Shell Configure → AWS Bedrock: Region + token only. Nothing is saved unless discovery succeeds."""
    import getpass
    import bedrock_protocols as bp
    current = _text_or_empty(old.get('region')) or bp.region_from_url(old.get('base_url')) or ''
    try:
        region = bp.validate_region(input('Region [' + current + ']: ').strip() or current)
        token = getpass.getpass('AWS Bedrock Token (hidden; blank keeps existing): ').strip() or old.get('api_key', '')
        validate_bedrock_token(token)
        print('Discovering AWS Bedrock models…', flush=True)
        names = refresh_bedrock_models(keys, region, token)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    save_keys(config, keys, profile)
    print(f'Loaded {len(names)} AWS Bedrock models: ' + ', '.join(names))
    return 0


def _anthropic_configure(config, keys, old, profile):
    """Shell Configure → Anthropic API: the key only (the endpoint is fixed). Nothing is saved unless discovery succeeds."""
    import getpass
    import anthropic_protocols as ap
    try:
        key = getpass.getpass('Anthropic API Key (hidden; blank keeps existing): ').strip() or old.get('api_key', '')
        ap.validate_key(key)
        print('Discovering Anthropic API models…', flush=True)
        names = refresh_anthropic_models(keys, key)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    save_keys(config, keys, profile)
    print(f'Loaded {len(names)} Anthropic API models: ' + ', '.join(names))
    return 0


def _spent(usage, values):
    """Stage-wide spend (the single Ledger total, nested runs included), or None when no cap is set."""
    if values.get('max_budget_usd') is None:
        return None
    spent = usage.get('_spent_usd', usage.get('_total_cost_usd'))
    return float(spent) if isinstance(spent, (int, float)) and not isinstance(spent, bool) else 0.0


def _usd(atomic):
    """Atomic units (1e-6 USD) as dollars rounded up to cents; `unknown` for a missing figure."""
    if atomic is None:
        return 'unknown'
    cents = -(-int(atomic) // 10000)
    return '$%d.%02d' % divmod(cents, 100)


def spending_stop_line(stop):
    """One-line Stopped message; clauses whose figure is missing are omitted, never rendered as None or $0."""
    scope = ' (%s)' % stop.scope if stop.scope else ''
    clauses = []
    if stop.code == 'balance_exhausted':
        head = 'Stopped: account balance exhausted' + scope
        if stop.balance_atomic is not None:
            clauses.append('balance %s' % _usd(stop.balance_atomic))
    else:
        head = 'Stopped: spending limit reached' + scope
        if stop.limit_atomic is not None:
            clauses.append('limit %s' % _usd(stop.limit_atomic))
        if stop.used_atomic is not None:
            clauses.append('used %s' % _usd(stop.used_atomic))
        if stop.suggested_increase_atomic is not None:
            clauses.append('suggested increase %s' % _usd(stop.suggested_increase_atomic))
    return head + (': ' + ', '.join(clauses) if clauses else '') + '.'


def write_spending_marker(stop):
    """Write the JSON marker atomically to the path stagegate gave us; never create its directory."""
    path = os.environ.get('UNCLE_SPENDING_STOP_FILE')
    if not path:
        return
    temporary = '%s.tmp.%d' % (path, os.getpid())
    try:
        with open(temporary, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(stop.as_marker(), stream)
        os.replace(temporary, path)
    except OSError as error:
        print('Self hosted: could not write spending-stop marker (%s)' % error, file=sys.stderr)
        try:
            os.unlink(temporary)
        except OSError:
            pass


SPENDING_STOP_EXIT = 75


def main(side, args):
    """Runner entry: a typed spending stop prints one line, records its marker and exits 75."""
    from self_hosted_http import SpendingStop
    try:
        return _main(side, args)
    except SpendingStop as stop:
        print(spending_stop_line(stop), file=sys.stderr, flush=True)
        write_spending_marker(stop)
        return SPENDING_STOP_EXIT


def _main(side, args):
    started = time.monotonic()
    if side in ('models', 'choose-model', 'set-key', 'apply-all'):
        position = 2 if side == 'set-key' else 1
        raw = args[position] if len(args) > position else None
        profile = validate_profile(raw)
        if profile is None:
            print('Unsupported profile %r; only aws-bedrock and anthropic-api are accepted' % raw, file=sys.stderr)
            return 2
        if side == 'apply-all' and raw is None:
            print('apply-all requires the aws-bedrock or anthropic-api profile', file=sys.stderr)
            return 2
    if side in ('models', 'choose-model'):
        return profile_menu(args[0], side == 'choose-model', profile)
    if side == 'apply-all':
        if len(args) < 3:
            print('apply-all requires a source stage', file=sys.stderr)
            return 2
        keys = read_keys(args[0], profile)
        token = keys.get(args[2])
        if not isinstance(token, str) or not token:
            print('%s %s for the source stage is not set' % (LABELS[profile], 'key' if profile == ANTHROPIC else 'token'), file=sys.stderr)
            return 1
        targets = args[3:] or APPLY_ALL_STAGES
        for target in targets:
            keys[target] = token
        save_keys(args[0], keys, profile)
        return 0
    if side == 'set-key':
        keys = read_keys(args[0], profile)
        key = sys.stdin.read().strip()
        if key:
            keys[args[1]] = key
        elif args[1] in keys:
            keys.pop(args[1])
        else:
            return 0  # nothing stored: leave the file byte-identical
        save_keys(args[0], keys, profile)
        return 0
    if side not in ('agent','reviewer'):
        raise ValueError('Invalid runner side')
    output, prompt, _turns, effort = parse_arguments(side, args)
    stage = os.environ.get('UNCLE_STATUS_STAGE', '')
    if not stage and side == 'reviewer' and output:
        stage = Path(output).stem.lower().replace('_','-')
    config = os.environ.get('UNCLE_CONFIG', str(Path.cwd()/'.uncle/config'))
    values = settings(config, stage)
    from self_hosted_http import configure_request_options, _config_values
    values = configure_request_options(values, stage, _config_values(config))
    values['max_turns'] = _turns
    values['max_budget_usd'] = parse_budget(args)
    warn_if_unpriced(values['max_budget_usd'], values['model'])
    if effort:
        values['effort'] = effort
    def interrupt(*_): raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    if hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, interrupt)
    status_file = os.environ.get('UNCLE_STATUS_FILE')
    if status_file:
        with open(status_file,'a',encoding='utf-8',newline='\n') as stream:
            stream.write(json.dumps({'event':'start','stage':stage,'model':local_model(values['model']),
                                     'mode':'act' if side=='agent' else 'review'})+'\n')
    usage = {}
    def add_usage(attempt_usage):
        for key, value in attempt_usage.items():
            if isinstance(value, (int, float)) and isinstance(usage.get(key, 0), (int, float)):
                usage[key] = usage.get(key, 0) + value
            else:
                usage[key] = value
    format_retried = False
    document = None
    delivery = os.environ.get('UNCLE_ARTIFACT_DELIVERY', '')
    while True:
        attempt_usage = {}
        try:
            text, turns = run_opencode(side, values, prompt, Path.cwd().resolve(), stage=stage, usage=attempt_usage)
            add_usage(attempt_usage)
            if side == 'reviewer' and output:
                if delivery:
                    path = Path(delivery)
                    if not path.is_file() or path.is_symlink():
                        if Path(output).suffix == '.json' and is_json_response(text):
                            document = (reviewer_packet(text, output)
                                        if reviewer_expects_worker_packet(stage, output)
                                        else reviewer_json_artifact(text, output))
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_text(document, encoding='utf-8')
                        else:
                            raise InvalidReviewerDocument(
                                'Reviewer did not write required canonical JSON delivery: ' + delivery)
                    else:
                        document = path.read_text(encoding='utf-8')
                        if Path(output).suffix == '.json':
                            document = (reviewer_packet(document, output)
                                        if reviewer_expects_worker_packet(stage, output)
                                        else reviewer_json_artifact(document, output))
                        else:
                            raise InvalidReviewerDocument('file-backed reviewer delivery requires a JSON output path')
                elif Path(output).suffix == '.json':
                    document = (reviewer_packet(text, output)
                                if reviewer_expects_worker_packet(stage, output)
                                else reviewer_json_artifact(text, output))
                else:
                    document = reviewer_document(text)
                    validate_reviewer_document(output, document)
        except OutputTruncated as error:
            add_usage(attempt_usage)
            # Retrying repeats the entire request and its tool work.  The
            # default already reserves nearly all available output space, so a
            # truncation is a useful failure rather than a reason to silently
            # spend another full model call.  Retain the old escalation only
            # as an explicit compatibility escape hatch.
            if os.environ.get('WORKFLOW_SELF_HOSTED_RETRY_ON_TRUNCATION') != '1':
                error.opencode_usage = usage
                raise
            limit = output_token_limit(stage)
            larger = min(limit * 2, context_token_limit() - 1024)
            if larger <= limit:
                error.opencode_usage = usage
                raise
            print('Self hosted: %s. Retrying with an output limit of %d tokens.' % (error, larger), file=sys.stderr)
            os.environ[OUTPUT_TOKENS_ENV] = str(larger)
            continue
        except InvalidReviewerDocument as error:
            # Not the document: a compaction summary, a findings table with a
            # "next step" of writing the review, a fragment. Keep it in the
            # logs as evidence, and ask once more in a fresh session; never
            # publish it as the reviewer-owned artifact.
            logs = Path.cwd() / '.uncle/workflow/logs'
            logs.mkdir(parents=True, exist_ok=True)
            fd, rejected = tempfile.mkstemp(prefix=Path(output).stem.lower() + '-rejected-', suffix=Path(output).suffix or '.md', dir=logs)
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                stream.write(text)
            # A malformed document needs judgment/content the driver cannot
            # safely synthesize. Repeating the entire reviewer request merely
            # repeats its reads and failed tool attempts, so leave recovery to
            # an explicit resume unless an operator opts into legacy behavior.
            # A file-backed packet has a precise, cheap retry: only the
            # worker that omitted or malformed its delivery runs again, with
            # the exact validator error. This is not the old speculative
            # Markdown-format retry.
            if not delivery and os.environ.get('WORKFLOW_SELF_HOSTED_RETRY_ON_INVALID_DOCUMENT') != '1':
                error.opencode_usage = usage
                raise InvalidReviewerDocument(str(error) + '; rejected response saved to ' + rejected) from None
            if format_retried:
                error.opencode_usage = usage
                raise InvalidReviewerDocument(str(error) + '; rejected response saved to ' + rejected) from None
            format_retried = True
            print('Self hosted: %s. Rejected response saved to %s; retrying once.' % (error, rejected), file=sys.stderr)
            # Generic on purpose: this path serves every reviewer document
            # (adversarial review, test review, manual checklist, final audit,
            # ...), each with its own heading/table schema from the original
            # prompt. Hardcoding one document's shape here previously sent a
            # checklist or audit retry the adversarial-review finding format,
            # steering an already-struggling model further off course.
            prompt += ('\n\nThe previous delivery was rejected: ' + str(error) +
                       ('\nUse Write to replace ' + delivery + ' with exactly one valid JSON worker packet.' if delivery and reviewer_expects_worker_packet(stage, output) else
                        '\nUse Write to replace ' + delivery + ' with exactly one valid canonical JSON artifact.' if delivery else
                        '\nReturn only one valid JSON worker packet as your final message.' if reviewer_expects_worker_packet(stage, output) else
                        '\nReturn only one valid canonical JSON artifact as your final message.' if Path(output).suffix == '.json' else
                        '\nReturn only the complete ' + Path(output).name + ' as your final message, in the exact layout already specified above. Do not summarize your work, describe a plan to write it, or promise to produce it later. You have no write or shell tools in this role; the document text you return is the only artifact.'))
            continue
        except (ValueError, OSError) as error:
            error.opencode_usage = attempt_usage
            raise
        break
    if side == 'reviewer':
        if output:
            # A reviewer's document is its final message, so any think-aloud the
            # model emitted before the document lands in the artifact. The agent
            # path already strips that; reviewers reached the file untouched,
            # and a reviewer-owned artifact is the one thing no later stage may
            # edit. Strip here, and only when a document is actually present --
            # a response with no heading is a real failure, not a preamble.
            # Keep this fallback on the same routing rule as the normal
            # reviewer path above.  Parent artifacts and worker packets both
            # use .json paths; choosing by suffix would turn a valid parent
            # artifact (for example ADVERSARIAL_REVIEW.json) into a rejected
            # worker packet when a caller reaches this defensive path.
            if document is None:
                document = (
                    reviewer_packet(text, output)
                    if reviewer_expects_worker_packet(stage, output)
                    else reviewer_json_artifact(text, output)
                    if Path(output).suffix == '.json'
                    else reviewer_document(text)
                )
            # The driver copies this delivery into its worker packet path
            # after this process exits. Never make chat/output-last-message
            # authoritative when a delivery path was supplied.
            Path(delivery or output).write_bytes(document.encode('utf-8'))
        print(text)
        if usage:
            print(json.dumps({'type':'result', 'subtype':'success', 'is_error':False,
                              'model':local_model(values['model']), 'usage':usage, 'total_cost_usd':usage.get('_total_cost_usd'),
                              'max_budget_usd':values['max_budget_usd'], 'spent_usd':_spent(usage, values),
                              'usage_source':'Model API usage' if http_transport() else 'OpenCode step_finish events', 'usage_scope':'stage'}))
            print('tokens used\n' + str(usage['total_tokens']))
    else:
        print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':text}]}}))
        print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':text,
                          'model':local_model(values['model']),'num_turns':turns,'duration_ms':int((time.monotonic()-started)*1000),'usage':usage,'total_cost_usd':usage.get('_total_cost_usd'),
                          'max_budget_usd':values['max_budget_usd'],'spent_usd':_spent(usage, values),
                          'usage_source':'Model API usage' if http_transport() else 'OpenCode step_finish events','usage_scope':'stage'}))
    return 0


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', newline='\n')
    sys.stderr.reconfigure(encoding='utf-8', newline='\n')
    cli_started = time.monotonic()
    try:
        # One process is one stage (panel workers and candidates are processes of
        # their own): its requests share a persistent connection no other stage uses.
        from self_hosted_http import connection_scope
        with connection_scope():
            sys.exit(main(sys.argv[1], sys.argv[2:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, OSError, KeyError, TypeError, StopIteration) as error:
        print('Self hosted: ' + str(error), file=sys.stderr)
        if sys.argv[1:2] in (['agent'], ['reviewer']):
            print(json.dumps({'type':'result','subtype':'error','is_error':True,
                              'usage':getattr(error, 'opencode_usage', {}), 'total_cost_usd':getattr(error, 'opencode_usage', {}).get('_total_cost_usd'),
                              'error_detail':str(error), 'duration_ms':int((time.monotonic()-cli_started)*1000),
                              'usage_source':'Model API usage' if http_transport() else 'OpenCode step_finish events','usage_scope':'stage'}))
        sys.exit(2)
