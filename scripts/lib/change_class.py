#!/usr/bin/env python3
"""Classify a plan so the build can spend review effort where it matters.

A small change does not need four review lenses and nineteen one-finding edit writers; a change that touches signing,
publication or approval does. The driver computes cheap deterministic *features* of the plan (owned files, step and
criterion counts, risk keywords), a model proposes a class and a review profile from them, and the driver *clamps* that
proposal to a safety floor before anything uses it:

  * the class can only be raised above what the features say, never lowered;
  * `requirements` and `regression` always run, `security` runs when any risk keyword matched, and `testability` runs
    whenever there are acceptance criteria, test files or an application build;
  * standard, large and risky plans always get every lens -- the model may only trim the lenses of docs, test-only and small
    changes, and never below the floor;
  * the edit-writer slice (findings per writer) is bounded, and is at most 2 for anything standard or larger.

The model is optional. A runner that fails, answers badly or is disabled gets the deterministic profile, so this stage can
never stop a build. It works for any runner because the answer is read from a delivery file *or* from the runner's final
text; nothing here depends on one runner's output protocol.

    change_class.py features FAMILY PROJECT PLAN
    change_class.py prompt   FAMILY PROJECT PLAN OUT TEMPLATE
    change_class.py finish   FAMILY PROJECT PLAN DELIVERY [LOG]     # validate, clamp, write change-class.json
    change_class.py fallback FAMILY PROJECT PLAN                    # deterministic profile only
    change_class.py owned    FAMILY PROJECT PLAN                    # the files the plan says it will change
    change_class.py force    FAMILY PROJECT PLAN CLASS               # WORKFLOW_CHANGE_CLASS
    change_class.py current  FAMILY PROJECT PLAN                    # exit 0 when change-class.json matches this plan
    change_class.py get      PROJECT KEY [DEFAULT]                  # class | lenses | edit_slice | source
    change_class.py recheck  FAMILY PROJECT PLAN                    # after planning: raise the class if the plan outgrew it
    change_class.py skip-review FAMILY PROJECT PLAN                 # write the stub review if skipping is still justified (exit 1 if not)
    change_class.py budget   PROJECT                                # the planner's size paragraph for a small application
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

LENSES = ('requirements', 'regression', 'security', 'testability')
CLASSES = ('docs', 'test-only', 'small', 'standard', 'large', 'risky')
REDUCIBLE = ('docs', 'test-only', 'small')          # the only classes whose lens set the model may trim
SLICE_BY_CLASS = {'docs': 8, 'test-only': 6, 'small': 4, 'standard': 2, 'large': 2, 'risky': 2}
# How much of the test suite the final check runs (scripts/lib/test_scope.py): impacted tests only, the full suite, or ask the
# operator. Never the model's call: it follows from the class, and only a change request has an existing suite to scope.
TEST_SCOPE = {'docs': 'impacted', 'test-only': 'impacted', 'small': 'impacted', 'standard': 'ask', 'large': 'full', 'risky': 'full'}
# The review panels after implementation, sized by class. A class not listed here (standard, large, risky) runs every lens, and
# so does any change whose request or owned paths hit a risk keyword: the last independent checks are the wrong place to economise
# on a change that touches secrets, deletion or publication. Fewer lenses means fewer model sessions, never a weaker row: every
# acceptance row is still required of the synthesis stage.
PANELS = {
    # Never narrowed: each lens is the only source of its acceptance rows (the oracle lens alone writes ORACLE and NEGATIVE), so
    # dropping one deletes required rows and the report fails validation. The key exists so the driver reads one source of truth.
    'test_review': {},
    'checklist': {'docs': ('coverage',), 'test-only': ('coverage', 'regressions'),
                  'small': ('coverage', 'invariants', 'regressions')},
    'final_audit': {'docs': ('verification', 'waivers'), 'test-only': ('verification', 'regression', 'waivers')},
}
PANEL_FULL = {'test_review': ('coverage', 'assertions', 'oracle'),
              'checklist': ('coverage', 'invariants', 'resources', 'regressions'),
              'final_audit': ('verification', 'scope', 'regression', 'waivers')}
# Checklist rows executed at once. Only the smallest classes are narrowed: a wide fan-out buys nothing for a handful of rows.
EXECUTE_WORKERS = {'docs': 2, 'test-only': 2, 'small': 4}
EXECUTE_WORKERS_FULL = 8
# How the change is implemented. A change this small gains nothing from sandbox copies, per-step sessions and a merge: one session
# is faster and cheaper. Only the classes that cannot touch much, and only when no risk keyword was hit; everything else stays on
# the plan-driven path (stepwise, with parallel groups where the plan's file ownership allows them).
SINGLE_SESSION = ('docs', 'test-only', 'small')
OUTPUT = Path('.uncle/workflow/change-class.json')

# Matched against what the *request* says and which files the plan touches, never against the plan's own prose: a plan carries
# boilerplate (test strategy, concurrency notes, CSS design "tokens", Uncle's own "waiver" vocabulary) that mentions these words
# in a calculator as much as in a signing service, and counting them made every plan "risky" and the classifier a no-op.
RISK = re.compile(
    r'(?i)\b(secur\w*|auth(?:entication|orization|orize)?|password\w*|secret\w*|(?:api|access|auth|bearer|csrf|session|oauth|'
    r'personal access)[ -]?tokens?|credential\w*|encrypt\w*|crypto\w*|signing|signature\w*|gpg|permission\w*|privilege\w*|'
    r'sandbox\w*|sql injection|command injection|code injection|prompt injection|sanitiz\w*|redact\w*|payment\w*|billing|'
    r'delet\w+|destroy\w*|migrat\w+|race condition|deadlock|publish\w*|approval gate|attest\w*|force[- ]push)\b')

# A keyword is a signal about what a change *does*. These keep it from firing on prose that only mentions it:
#  * a sentence that says the thing is out of scope ("Payment processing is out of scope"; "backspace/delete ... not required");
#  * `delete` beside a UI-key word (a calculator's delete key, "delete the last digit"), which is not data deletion.
# Everything else still counts, including optional features: an optional payment flow is still a payment flow.
EXCLUDED_CLAUSE = re.compile(r'(?i)\b(not required|out of scope|not in scope|non-?goals?|excluded from)\b')
UI_KEY_NEAR_DELETE = re.compile(r'(?i)\b(backspace|keys?|button|buttons|keystroke|characters?|digits?|clear entry|cursor)\b')
# Uncle's own planning/requirements prompts state "No commits, hooks, network, or signing" as a workflow rule.
# Models occasionally echo that constraint into REQUIREMENTS_INTERPRETATION.md, which would otherwise trip the
# non-waivable `signing`/`gpg` risk hit on an ordinary app. Real signing/GPG requirements (positive statements) still match.
WORKFLOW_NO_SIGNING = re.compile(
    r'(?i)(?:\b(?:no|without|do not|never|avoid)\b[^.\n;|]{0,60}\b(?:git\s+)?(?:signing|gpg)\b|\bworkflow rule\b)')
SENTENCE_BREAK = re.compile(r'[.\n;|]')


def risk_hits_in(text):
    """The risk keywords this text means (lowercased), after dropping out-of-scope mentions and a delete key."""
    found = set()
    for match in RISK.finditer(text):
        start, end = match.span()
        left = max((m.end() for m in SENTENCE_BREAK.finditer(text, 0, start)), default=0)
        right = SENTENCE_BREAK.search(text, end)
        clause = text[left:right.start() if right else len(text)]
        if EXCLUDED_CLAUSE.search(clause):
            continue
        word = match.group(1).lower()
        if word.startswith('delet') and UI_KEY_NEAR_DELETE.search(text[max(0, start - 30):end + 30]):
            continue
        if word in ('signing', 'gpg') and WORKFLOW_NO_SIGNING.search(clause):
            continue
        found.add(word)
    return found


# What the model may and may not waive. A keyword the driver matched is only a hint about meaning, so the model can say a hit
# is benign and why. But the security-critical words stand whatever the model says: only the context rules above and the
# driver's own checks can lower scrutiny for those.
NEVER_WAIVE = re.compile(
    r'(?i)^(secur\w*|auth(?:entication|orization|orize)?|password\w*|secret\w*|.*tokens?|credential\w*|encrypt\w*|crypto\w*|'
    r'signing|signature\w*|gpg|privilege\w*|sql injection|command injection|code injection|prompt injection|payment\w*|billing|'
    r'approval gate|attest\w*|force[- ]push)$')


def apply_waivers(f, source):
    """(features with the waived hits removed, the waivers that were honoured). `source` is the model's proposal or a stored
    class record: {'waived_risk_hits': [{'hit': ..., 'reason': ...}]}. A waiver needs a real reason, a hit that was actually
    found, and a word that is not security-critical."""
    waived, seen = [], set()
    entries = (source or {}).get('waived_risk_hits')
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        hit, reason = str(entry.get('hit', '')).strip().lower(), str(entry.get('reason', '')).strip()
        if hit in f['risk_hits'] and hit not in seen and len(reason) >= 10 and not NEVER_WAIVE.match(hit):
            waived.append({'hit': hit, 'reason': reason[:200]})
            seen.add(hit)
    return dict(f, risk_hits=[h for h in f['risk_hits'] if h not in seen]), waived


TEST_PATH = re.compile(r'(^|/)(tests?|e2e|specs?|__tests__|cypress)(/|$)|\.(test|spec)\.[A-Za-z]+$|[-_]test\.[A-Za-z]+$', re.I)
DOC_PATH = re.compile(r'(^|/)(docs?|documentation)/|\.(md|markdown|txt|rst)$|(^|/)(README|CHANGELOG|LICENSE)[^/]*$', re.I)
SCAFFOLD_PATH = re.compile(r'(^|/)(package(-lock)?\.json|pyproject\.toml|requirements\.txt|\.gitignore|\.github/.*|'
                           r'[^/]*\.config\.[cm]?[jt]s|tsconfig[^/]*\.json|\.env[^/]*)$', re.I)


def digest(text):
    return hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()


def _read(path):
    try:
        return Path(path).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''


def request_text(family, project):
    project = Path(project)
    names = (['CHANGE_REQUEST.md', '.uncle/docs/CHANGE_REQUEST.md'] if family == 'change'
             else ['.uncle/docs/REQUIREMENTS.md', 'REQUIREMENTS.md'])
    for name in names:
        text = _read(project / name)
        if text.strip():
            return text
    return ''


def plan_steps_and_owns(plan):
    """Steps and owned paths, from the driver's own plan parser (the same one implementation grouping uses)."""
    lib = Path(__file__).resolve().parent
    if not Path(plan).is_file():
        return 0, []

    def run(function):
        done = subprocess.run(['bash', '-c', '. "%s/plan-scope.sh"; %s "%s"' % (lib, function, plan)],
                              capture_output=True, text=True)
        return [line for line in done.stdout.splitlines() if line.strip()]

    steps = run('plan_steps')
    owned = set()
    for row in run('plan_step_owns'):
        _, _, path = row.partition('\t')
        path = path.strip().strip('`')
        if path and path != '*':
            owned.add(path)
    return len(steps), sorted(owned)


def kind_of(path):
    if TEST_PATH.search(path):
        return 'test'
    if DOC_PATH.search(path):
        return 'docs'
    if SCAFFOLD_PATH.search(path):
        return 'scaffold'
    return 'app'


def criteria_count(project):
    try:
        spec = json.loads(_read(Path(project) / '.uncle/workflow/documents/CHANGE_SPEC.json'))
        return len(spec.get('acceptance_criteria') or [])
    except ValueError:
        return 0


INTERPRETATION = '.uncle/workflow/documents/REQUIREMENTS_INTERPRETATION.json'
# What the approved reading of the brief says the application must do, and the places a risk keyword means something. The
# non-goals are deliberately absent from the second list: "no backend, accounts or persistence" names what is excluded, and
# counting it as risk would class the safest apps as the riskiest.
RISK_SECTIONS = ('required_functionality', 'definition_of_done', 'failure_behaviors', 'constraints', 'user_visible_behaviors',
                 'system_behaviors')
# An application is small when the approved interpretation is: this many requirements and done-criteria, no risk keyword, and a
# plan that did not balloon (a sparse brief can still be planned into dozens of files, and that is not small).
APP_SMALL = {'requirements': 6, 'criteria': 8, 'steps': 12, 'files': 30}
# What a small application's plan should actually look like (the limits above are only where it stops being small): a handful of
# steps over a handful of files, and every section a fraction of its usual length. All thirteen plan headings are still written;
# they are just terse.
PLAN_TARGET = {'steps': 8, 'files': 15}
PLAN_WORD_SCALE = 0.4
PLAN_WORD_FLOOR = 80


def interpretation(project):
    """The sections of REQUIREMENTS_INTERPRETATION.json as text, or {} when there is none (then the plan's size decides alone)."""
    try:
        sections = json.loads(_read(Path(project) / INTERPRETATION)).get('sections')
    except (ValueError, AttributeError):
        return {}
    if not isinstance(sections, dict):
        return {}
    return {name: value if isinstance(value, str) else json.dumps(value) for name, value in sections.items()}


def _structural_count(text):
    """Items in an id-less section: table data rows (not the header or separator) plus top-level bullets/numbered items."""
    rows = [line.strip() for line in text.splitlines() if line.strip().startswith('|')]
    separators = [i for i, row in enumerate(rows) if re.fullmatch(r'\|?[\s:|-]+\|?', row) and '-' in row]
    table = max(0, len(rows) - len(separators) - len(separators)) if separators else 0
    bullets = len(re.findall(r'(?m)^(?:[-*+]|\d+[.)])\s+\S', text))
    return table + bullets


def _section_count(text, id_pattern):
    ids = set(re.findall(id_pattern, text))
    return len(ids) if ids else _structural_count(text)


def interpretation_counts(project):
    """(required functionality items, definition-of-done rows) in the approved interpretation. Pure: no logging. A section
    with R-n/D-n (or AR-n/AC-n) ids counts the ids; a section without any counts its structure. Each section is decided on its own."""
    sections = interpretation(project)
    req = _section_count(sections.get('required_functionality', ''), r'\b(?:R|RF|FR)-\d+')
    crit = _section_count(sections.get('definition_of_done', ''), r'\b(?:D|AR|AC)-\d+')
    if crit == 0 and sections.get('user_visible_behaviors'):
        crit = _section_count(sections.get('user_visible_behaviors', ''), r'\b(?:UB|UVB|B)-\d+')
    return (req, crit)


def criteria_text(family, project):
    if family != 'change':
        sections = interpretation(project)
        return '\n'.join(sections.get(name, '') for name in RISK_SECTIONS)
    try:
        spec = json.loads(_read(Path(project) / '.uncle/workflow/documents/CHANGE_SPEC.json'))
    except ValueError:
        return ''
    return '\n'.join('%s %s' % (row.get('criterion', ''), row.get('verification', ''))
                     for row in spec.get('acceptance_criteria') or [] if isinstance(row, dict))


def features(family, project, plan):
    request = request_text(family, project)
    plan_text = _read(plan)
    steps, owned = plan_steps_and_owns(plan)
    kinds = {'test': 0, 'docs': 0, 'scaffold': 0, 'app': 0}
    for path in owned:
        kinds[kind_of(path)] += 1
    hits = sorted(risk_hits_in(request + '\n' + criteria_text(family, project) + '\n' + '\n'.join(owned)))
    requirements, criteria = 0, 0
    if family != 'change':
        requirements, criteria = interpretation_counts(project)
        if interpretation(project) and (requirements == 0 or criteria == 0):
            print('change_class: interpretation counts unknown (requirements=%d, criteria=%d); no R-n/D-n ids or list/table '
                  'rows found' % (requirements, criteria), file=sys.stderr)
    directories = {path.rsplit('/', 1)[0] if '/' in path else '' for path in owned}
    return {
        'family': family, 'request_chars': len(request), 'plan_chars': len(plan_text), 'steps': steps,
        'owned_files': len(owned), 'directories': len(directories), 'file_kinds': kinds,
        'criteria': criteria_count(project) if family == 'change' else criteria,
        'requirements': requirements, 'risk_hits': hits[:12],
        'owned_sample': owned[:12], 'plan_sha': digest(plan_text),
    }


def app_is_small(f):
    """A new application whose approved interpretation is small, taken from what it must do rather than how many files the plan
    scaffolds. Needs an interpretation to read: with none, the plan's size decides alone, as before."""
    limits = APP_SMALL
    return (f['family'] != 'change' and 0 < f.get('requirements', 0) <= limits['requirements']
            and 0 < f['criteria'] <= limits['criteria'] and f['steps'] <= limits['steps']
            and f['owned_files'] <= limits['files'] and not f['risk_hits'])


def deterministic_class(f):
    if f['risk_hits']:
        return 'risky'
    kinds, files = f['file_kinds'], f['owned_files']
    if f['family'] == 'change' and files and kinds['docs'] == files:
        return 'docs'
    if f['family'] == 'change' and files and kinds['test'] == files:
        return 'test-only'
    if app_is_small(f):
        return 'small'
    if f['steps'] >= 7 or files >= 15 or f['directories'] >= 6:
        return 'large'
    if f['steps'] <= 2 and files <= 4 and f['criteria'] <= 4 and f['family'] == 'change':
        return 'small'
    return 'standard'


def required_lenses(f):
    need = {'requirements', 'regression'}
    if f['risk_hits']:
        need.add('security')
    if f['criteria'] or f['file_kinds']['test'] or f['family'] == 'app':
        need.add('testability')
    return need


def ordered(lenses):
    return [lens for lens in LENSES if lens in lenses]


def profile(cls, f, proposed=None):
    """The clamped profile for a class: the model's proposal can only add scrutiny or trim within the floor."""
    need = required_lenses(f)
    if cls in REDUCIBLE:
        chosen = set(need)
        if proposed:
            chosen |= {lens for lens in proposed.get('adversarial_lenses', []) if lens in LENSES}
        elif cls != 'docs':
            chosen.add('testability')
    else:
        chosen = set(LENSES)
    bound = SLICE_BY_CLASS[cls]
    wanted = (proposed or {}).get('edit_slice')
    size = bound if not isinstance(wanted, int) or isinstance(wanted, bool) else max(1, min(wanted, bound))
    if cls not in REDUCIBLE:
        size = min(size, 2)
    panels = {}
    for name, full in PANEL_FULL.items():
        reduced = None if f['risk_hits'] else PANELS[name].get(cls)
        panels[name + '_lenses'] = list(reduced or full)
    workers = EXECUTE_WORKERS_FULL if f['risk_hits'] else EXECUTE_WORKERS.get(cls, EXECUTE_WORKERS_FULL)
    mode = 'single' if cls in SINGLE_SESSION and not f['risk_hits'] and f['family'] == 'change' else 'auto'
    return dict({'adversarial_lenses': ordered(chosen), 'edit_slice': size, 'execute_workers': workers, 'implement_mode': mode,
                 'test_scope': TEST_SCOPE[cls] if f['family'] == 'change' else 'full'}, **panels)


def merge(cls_floor, cls_model):
    if cls_model not in CLASSES:
        return cls_floor
    return CLASSES[max(CLASSES.index(cls_floor), CLASSES.index(cls_model))]


# Paths a "small" change may not touch if its adversarial review is to be skipped: auth, secrets, shell, the driver and its gates.
SENSITIVE_PATH = re.compile(r'(?i)(auth|secret|credential|token|password|crypt|sign|approv|gate|driver|workflow|permission)|\.(sh|bash|zsh)$')
SKIP_CLASSES = ('docs', 'test-only', 'small')
REVIEW_STUB_PREFIX = 'skipped: class '


def skip_enabled():
    """Skipping is on only when WORKFLOW_SKIP_REVIEW is unset or exactly "1"; any other value forces a full review."""
    return os.environ.get('WORKFLOW_SKIP_REVIEW', '1') == '1'


def review_decision(cls, raw_hits, owned, skip_requested, model_cls=None):
    """('skip'|'full', reason). Fails closed: skip needs a model's exact "skip", a docs/test-only/small class, no raw (pre-waiver)
    risk hit, declared owned files, and owned paths that fit the class. Plan text never enters this decision."""
    if not skip_enabled():
        return 'full', 'WORKFLOW_SKIP_REVIEW disables review skipping'
    if not skip_requested:
        return 'full', 'the classifier did not ask to skip review'
    if model_cls != cls:
        return 'full', 'the floor raised the class from %s to %s' % (model_cls, cls)
    if cls not in SKIP_CLASSES:
        return 'full', 'class %s is always reviewed' % cls
    if raw_hits:
        return 'full', 'risk keywords matched: %s' % ', '.join(raw_hits[:5])
    if not owned:
        return 'full', 'the plan declares no owned files'
    kinds = [kind_of(path) for path in owned]
    if cls == 'docs' and any(kind != 'docs' for kind in kinds):
        return 'full', 'a docs change owns a non-documentation file'
    if cls == 'test-only' and any(kind != 'test' for kind in kinds):
        return 'full', 'a test-only change owns a non-test file'
    if cls == 'small' and any(SENSITIVE_PATH.search(path) for path in owned if kind_of(path) != 'test'):
        return 'full', 'an owned path touches auth, secrets, shell, the driver or a gate'
    return 'skip', 'class %s, no risk hits' % cls


def build(family, project, plan, proposal, source, note=''):
    features_found = features(family, project, plan)
    proposal = proposal if isinstance(proposal, dict) else None
    f, waived = apply_waivers(features_found, proposal)     # what the class is judged on; `features` keeps what was matched
    floor = deterministic_class(f)
    cls = merge(floor, proposal.get('class') if proposal else None)
    # A model's answer that omits `review` takes the class default (small/docs/test-only skip); any other value but "skip" is full.
    requested = source == 'model' and proposal is not None and proposal.get('review', 'skip') == 'skip'
    review, review_reason = review_decision(cls, features_found['risk_hits'], plan_steps_and_owns(plan)[1], requested,
                                          proposal.get('class') if proposal else None)
    result = {
        'schema': 'uncle.artifact/v1', 'kind': 'change-class', 'family': family, 'class': cls, 'source': source,
        'floor_class': floor, **profile(cls, f, proposal),
        'rationale': str((proposal or {}).get('rationale') or note)[:300], 'waived_risk_hits': waived,
        'review': review, 'review_reason': review_reason[:300],
        'features': features_found,
    }
    return result


def skip_review(family, project, plan):
    """Write the stub adversarial review when, and only when, the decision recomputed now against this plan is still skip.
    Returns True when the stub was written. The stored `review` is advisory; the sha, source and floor are re-verified here."""
    project = Path(project)
    json_path = project / '.uncle/workflow/documents/ADVERSARIAL_REVIEW.json'
    marker = project / '.uncle/workflow/review-skipped'
    try:
        existing = json.loads(_read(json_path)) if json_path.is_file() else None
    except ValueError:
        existing = {}
    is_stub = isinstance(existing, dict) and not existing.get('findings') \
        and str(existing.get('overall_assessment', '')).startswith(REVIEW_STUB_PREFIX)

    def discard():
        if is_stub:
            for stale in (json_path, project / '.uncle/docs/ADVERSARIAL_REVIEW.md'):
                stale.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)

    try:
        stored = json.loads(_read(project / OUTPUT))
    except ValueError:
        stored = None
    plan_sha = ((stored or {}).get('features') or {}).get('plan_sha') if isinstance(stored, dict) else None
    ok = (isinstance(stored, dict) and stored.get('review') == 'skip' and stored.get('source') == 'model'
          and isinstance(plan_sha, str) and plan_sha and plan_sha == digest(_read(plan)))
    decision = ('full', '')
    if ok:
        fresh = features(family, project, plan)
        cls = merge(deterministic_class(apply_waivers(fresh, stored)[0]), stored.get('class'))
        decision = review_decision(cls, fresh['risk_hits'], plan_steps_and_owns(plan)[1], True, stored.get('class'))
    if decision[0] != 'skip' or (existing is not None and not is_stub):
        if decision[0] != 'skip':
            discard()
        return False
    text = REVIEW_STUB_PREFIX + '%s, no risk hits' % cls
    payload = {'schema': 'uncle.artifact/v1', 'kind': 'adversarial-review', 'findings': [], 'overall_assessment': text}
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import artifact_json
    artifact_json.write(project, 'ADVERSARIAL_REVIEW.json', payload)
    markdown = project / '.uncle/docs/ADVERSARIAL_REVIEW.md'
    markdown.parent.mkdir(parents=True, exist_ok=True)
    markdown.write_text(artifact_json.render_adversarial(payload), encoding='utf-8')
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(text + '\n', encoding='utf-8')
    stored['review_reason'] = decision[1]
    write(project, stored)
    print('Adversarial review ' + text)
    return True


def write(project, result):
    target = Path(project) / OUTPUT
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    temporary.replace(target)


def _no_duplicate_review(pairs):
    """A duplicate `review` key is ambiguous, so it counts as absent (full review); the rest of the answer is kept."""
    result = dict(pairs)
    if sum(1 for key, _ in pairs if key == 'review') > 1:
        result['review'] = 'full'
    return result


def proposal_from(delivery, log=None):
    """The model's packet, from the delivery file or else the last JSON object in the runner's final text."""
    candidates = [_read(delivery)] if delivery else []
    if log:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            from runner_events import texts
            for line in reversed(_read(log).splitlines()):
                try:
                    candidates.extend(reversed(list(texts(json.loads(line)))))
                except (ValueError, TypeError):
                    continue
        except ImportError:
            pass
    for text in candidates:
        for chunk in [text] + re.findall(r'\{.*\}', text, re.S):
            try:
                payload = json.loads(chunk.strip().strip('`'), object_pairs_hook=_no_duplicate_review)
            except ValueError:
                continue
            if isinstance(payload, dict) and payload.get('kind') == 'change-class':
                return payload
    return None


PROMPT_FOOTER = '''

## Features computed by the driver

```json
%s
```

## Your answer

Reply with one JSON object and nothing else. If you can write files, also write the same object to the delivery path.

`{"schema":"uncle.artifact/v1","kind":"change-class","class":"docs|test-only|small|standard|large|risky","adversarial_lenses":["requirements","regression","security","testability"],"edit_slice":2,"waived_risk_hits":[{"hit":"delete","reason":"why this match is benign"}],"rationale":"one sentence"}`

`risk_hits` in the features are words the driver matched, not findings. If a hit is plainly benign in this request (a "delete" key
on a calculator, not deleting data), list it in `waived_risk_hits` with a concrete reason and the class is judged without it.
Hits for security-critical words (secrets, credentials, tokens, authentication, encryption, signing, payments, approval gates,
attestation, force-push, injection) cannot be waived; do not list them. Leave `waived_risk_hits` empty when unsure.

The driver clamps your answer: it can raise the class but never lower it below the features, it always keeps the lenses the
features require, and it gives every standard, large or risky plan all four lenses. Trim lenses and raise `edit_slice` only
for a genuinely small, low-risk change.
'''


def prompt(family, project, plan, out, template):
    f = features(family, project, plan)
    request = request_text(family, project)[:3500]
    body = _read(template) + '\n\n## The request\n\n' + request
    if family != 'change':
        # Classified before the plan exists: the approved reading of the brief is what there is to judge, and the plan size
        # in the features below is unknown (0 steps, 0 files), not small.
        sections = interpretation(project)
        shown = ['### %s\n%s' % (name, sections[name][:1500]) for name in
                 ('required_functionality', 'definition_of_done', 'constraints', 'explicit_non_goals') if sections.get(name)]
        if shown:
            body += '\n\n## The approved requirements interpretation (the plan does not exist yet)\n\n' + '\n\n'.join(shown)
    body += PROMPT_FOOTER % json.dumps(f, indent=2)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(body, encoding='utf-8')


def recheck(family, project, plan):
    """Run once the plan exists: raise the class if the plan is bigger than the class it was planned under. Never lowers it, and
    never calls a model. Returns the new class when it changed, else ''."""
    try:
        current = json.loads(_read(Path(project) / OUTPUT)).get('class')
    except ValueError:
        return ''
    if current not in CLASSES:
        return ''
    try:
        stored = json.loads(_read(Path(project) / OUTPUT))
    except ValueError:
        stored = {}
    f, _ = apply_waivers(features(family, project, plan), stored)    # a waiver the model gave stands for the plan too
    floor = deterministic_class(f)
    if CLASSES.index(floor) <= CLASSES.index(current):
        if stored.get('source') == 'model':
            # Re-decide against the plan as it is now: it may have outgrown the skip, or (owned files are only known
            # once the plan exists) may now qualify for one. A small/docs/test-only class skips unless a guard says otherwise.
            raw = features(family, project, plan)
            cls = merge(floor, current)
            review, reason = review_decision(cls, raw['risk_hits'], plan_steps_and_owns(plan)[1], True, current)
            if (review != stored.get('review')
                    or reason[:300] != stored.get('review_reason')
                    or raw.get('plan_sha') != (stored.get('features') or {}).get('plan_sha')):
                write(project, dict(stored, review=review, review_reason=reason[:300], features=raw))
        return ''
    result = build(family, project, plan, {'class': current}, 'plan-recheck',
                   'Raised from %s to %s: the plan (%d steps, %d files) is larger than the %s class allows.'
                   % (current, floor, f['steps'], f['owned_files'], current))
    write(project, result)
    return result['class']


def plan_budget(project):
    """The sizing paragraph the planner is given for the class it is planning under; '' for classes it does not constrain."""
    try:
        data = json.loads(_read(Path(project) / OUTPUT))
    except ValueError:
        return ''
    if data.get('class') != 'small' or data.get('family') == 'change':
        return ''
    return ('\n\n## Build class (binding)\n\nThis application was classified **small** from its approved requirements: few '
            'requirements and done-criteria, nothing security-sensitive. Plan it as a small build, and keep the plan small: aim for '
            'at most %d implementation steps and %d owned files, sharing files between related work rather than scaffolding one '
            'file per idea, and write every section tersely. For a small web app, keep the layout minimal (aim for 4-5 steps and '
            '~9-11 files total: config files, 1 entry HTML, 1 core logic file, 1 main UI component file, 1 CSS file, 1 unit test '
            'file, 1 browser spec file, and `.uncle/launch.json` — keep the architecture direct to the stated requirements '
            '(standard `createRoot` mount without `flushSync`, single root UI component + one pure logic module, identical '
            'minimal non-redundant state — 3-5 non-overlapping fields with no derived or duplicate operand fields stored '
            'separately — across sections 2 and 3, '
            '5-6 concise unambiguous rows in sections 6 and 7, do NOT invent '
            'unrequested extra features or split into extra helper/hook/probe files, and NEVER '
            'plan `.sh`/shell scripts such as `scripts/inject-defects.sh` unless explicitly required, since shell scripts trigger '
            'full adversarial review and slow the build) so the plan stays concise and implementation passes on the first run. '
            'A plan beyond %d steps or %d files is reclassified and reviewed in '
            'full, so it costs more than the budget saves.\n'
            % (PLAN_TARGET['steps'], PLAN_TARGET['files'], APP_SMALL['steps'], APP_SMALL['files']))


def plan_word_scale(project='.'):
    """How much to scale each plan section's word cap: PLAN_WORD_SCALE for a small application, else 1."""
    try:
        data = json.loads(_read(Path(project) / OUTPUT))
    except ValueError:
        return 1.0
    return PLAN_WORD_SCALE if data.get('class') == 'small' and data.get('family') != 'change' else 1.0


def get(project, key, default=''):
    try:
        data = json.loads(_read(Path(project) / OUTPUT))
    except ValueError:
        data = {}
    value = data.get({'lenses': 'adversarial_lenses'}.get(key, key))
    if value in (None, '', []):
        return default
    return ' '.join(value) if isinstance(value, list) else str(value)


def main(argv):
    command = argv[1] if len(argv) > 1 else ''
    if command == 'features' and len(argv) == 5:
        print(json.dumps(features(*argv[2:5]), indent=2))
    elif command == 'prompt' and len(argv) == 7:
        prompt(*argv[2:7])
    elif command == 'finish' and len(argv) in (6, 7):
        family, project, plan, delivery = argv[2:6]
        proposal = proposal_from(delivery, argv[6] if len(argv) == 7 else None)
        result = build(family, project, plan, proposal, 'model' if proposal else 'fallback',
                       '' if proposal else 'the classifier gave no usable answer; deterministic profile')
        write(project, result)
        print('%s (%s): lenses=%s edit_slice=%s' % (result['class'], result['source'],
                                                  ','.join(result['adversarial_lenses']), result['edit_slice']))
    elif command == 'fallback' and len(argv) == 5:
        family, project, plan = argv[2:5]
        result = build(family, project, plan, None, 'fallback', 'deterministic profile')
        write(project, result)
        print('%s (fallback): lenses=%s edit_slice=%s' % (result['class'], ','.join(result['adversarial_lenses']),
                                                        result['edit_slice']))
    elif command == 'owned' and len(argv) == 5:
        for path in plan_steps_and_owns(argv[4])[1]:
            print(path)
    elif command == 'force' and len(argv) == 6:
        family, project, plan, cls = argv[2:6]
        if cls not in CLASSES:
            print('unknown class %r; expected one of %s' % (cls, ', '.join(CLASSES)), file=sys.stderr)
            return 2
        result = build(family, project, plan, {'class': cls, 'rationale': 'forced by WORKFLOW_CHANGE_CLASS'}, 'forced')
        write(project, result)
        print('%s (forced): lenses=%s edit_slice=%s' % (result['class'], ','.join(result['adversarial_lenses']),
                                                      result['edit_slice']))
    elif command == 'current' and len(argv) == 5:
        family, project, plan = argv[2:5]
        try:
            stored = json.loads(_read(Path(project) / OUTPUT))
        except ValueError:
            return 1
        return 0 if stored.get('features', {}).get('plan_sha') == digest(_read(plan)) else 1
    elif command == 'recheck' and len(argv) == 5:
        raised = recheck(*argv[2:5])
        if raised:
            print('Build class raised to %s: the plan is larger than the class it was planned under.' % raised)
    elif command == 'skip-review' and len(argv) == 5:
        return 0 if skip_review(*argv[2:5]) else 1
    elif command == 'budget' and len(argv) == 3:
        sys.stdout.write(plan_budget(argv[2]))
    elif command == 'get' and len(argv) in (4, 5):
        print(get(argv[2], argv[3], argv[4] if len(argv) == 5 else ''))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
