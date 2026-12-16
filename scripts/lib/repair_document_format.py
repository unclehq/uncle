#!/usr/bin/env python3
"""Repair a stage document's shape when the deviation is unambiguous.

A run has been lost more than once to a document that was correct in substance
and wrong in shape: an `**Overall assessment:**` written as a bold label inside
another section instead of as its own heading; a reviewer's think-aloud left
above the first heading; a verdict with a trailing sign-off line after it. In
each case the finding text, the evidence and the verdict were all intact and
the stage still failed.

This repairs exactly those cases and nothing else. Every rule here is a shape
change with one possible reading:

  - drop a preamble above the document's first heading (leaked reasoning)
  - promote a bold `**Overall assessment:**` label to a `## Overall assessment`
    heading, keeping its text
  - move a final-audit verdict back to the last line when prose follows it
  - fence a plan's Verification commands written as shell prompt lines
    (`$ cmd`), dropping the `$ ` prompt markers

It does not invent a section, reword a finding, change a status, add a row, or
decide anything. If a document is wrong in a way that needs judgment, it is
left alone and the stage fails as before -- a repair that guessed would be
worse than the failure, because the guess would be approved as the reviewer's
own words.

Usage: repair_document_format.py <file>
Exit 0 and print what changed, or exit 1 having changed nothing.
"""
from pathlib import Path
import re
import sys

# A heading that starts the document proper. Anything above the first one is
# not part of the artifact.
_FIRST_HEADING = re.compile(r'^#{1,6}[ \t]+\S', re.M)

# `**Overall assessment:** text` as a bold label rather than a heading. The
# validator wants `## Overall assessment` followed by body text.
# The colon may sit inside or outside the bold markers; both spellings are
# common and both are what the validator refuses.
_BOLD_ASSESSMENT = re.compile(
    r'^[ \t]*(?:[-*+][ \t]+)?(?:\*\*|__)Overall assessment[ \t]*:?[ \t]*(?:\*\*|__)'
    r'[ \t]*:?[ \t]*(?P<body>.*?)[ \t]*$',
    re.M | re.I)

_HAS_ASSESSMENT_HEADING = re.compile(
    r'^##[ \t]+(?:\d+[.)][ \t]+)?(?:\*\*)?Overall assessment', re.M | re.I)

_VERDICTS = ('READY WITH NON-BLOCKING ISSUES', 'NOT READY', 'READY')
_TEST_REVIEW = re.compile(r'^# Test review[ \t]*$', re.M | re.I)
_ACCEPTANCE_GATE = re.compile(r'^## Acceptance gate[ \t]*$', re.M | re.I)


def _has_parseable_acceptance_gate(text):
    """True only for the unambiguous table shape, not for its verdict."""
    gates = list(_ACCEPTANCE_GATE.finditer(text))
    if len(gates) != 1:
        return False
    lines = text[gates[0].end():].splitlines()
    lines = [line for line in lines if line.strip()]
    if len(lines) < 3:
        return False
    header = [part.strip() for part in lines[0].split('|')]
    separator = [part.strip() for part in lines[1].split('|')]
    if header != ['', 'ID', 'Required', 'Status', 'Evidence', '']:
        return False
    if len(separator) != 6 or separator[0] or separator[-1] or any(
            not re.fullmatch(r':?-{3,}:?', cell) for cell in separator[1:-1]):
        return False
    rows = 0
    prose = False
    for line in lines[2:]:
        if not line.lstrip().startswith('|'):
            prose = True
            continue
        if prose:
            return False
        cells = [part.strip() for part in line.split('|')]
        if len(cells) != 6 or cells[0] or cells[-1]:
            return False
        rows += 1
    return rows > 0


def _acceptance_signature(text):
    """The decision-bearing cells; evidence prose may legitimately differ."""
    gate = _ACCEPTANCE_GATE.search(text)
    if not gate:
        return ()
    signature = []
    for line in text[gate.end():].splitlines():
        if not line.lstrip().startswith('|'):
            continue
        cells = [part.strip() for part in line.split('|')]
        if len(cells) == 6 and cells[1] not in ('ID', '---') and not re.fullmatch(r':?-{3,}:?', cells[1]):
            signature.append(tuple(cells[1:4]))
    return tuple(signature)


def _extract_complete_test_review(text):
    """Discard leaked draft transcripts only when one complete review is clear."""
    starts = list(_TEST_REVIEW.finditer(text))
    if len(starts) < 2:
        return text, None
    candidates = []
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        candidate = text[start.start():end].strip() + '\n'
        if _has_parseable_acceptance_gate(candidate):
            candidates.append(candidate)
    if len(candidates) == 1:
        return candidates[0], 'discarded leaked draft transcript and retained the one parseable Test review'
    # Some transports append the final answer after a complete draft. The last
    # answer is safe to retain only when every candidate carries the exact same
    # decision-bearing rows; different evidence wording is not a verdict.
    if len(candidates) > 1 and len({_acceptance_signature(item) for item in candidates}) == 1:
        return candidates[-1], 'discarded equivalent earlier Test review drafts and retained the final delivery'
    if len(candidates) != 1:
        return text, None
    return text, None


def _strip_preamble(text):
    """Drop anything above the first heading. Reviewer think-aloud lands here."""
    match = _FIRST_HEADING.search(text)
    if not match or match.start() == 0:
        return text, None
    preamble = text[:match.start()].strip()
    if not preamble or preamble.startswith('|') or preamble.startswith('---'):
        return text, None          # a table or front matter, not a leak
    first = preamble.splitlines()[0][:60]
    return text[match.start():], 'dropped %d characters above the first heading (%r...)' % (
        len(preamble), first)


def _promote_assessment(text):
    """A bold Overall assessment label becomes its own section."""
    if _HAS_ASSESSMENT_HEADING.search(text):
        return text, None
    match = _BOLD_ASSESSMENT.search(text)
    if not match:
        return text, None
    body = match.group('body').strip()
    if not body:
        # The text may be on following lines; take until the next blank line.
        rest = text[match.end():].lstrip('\n')
        body = rest.split('\n\n', 1)[0].strip()
        if not body:
            return text, None
        end = match.end() + text[match.end():].index(body) + len(body)
    else:
        end = match.end()
    section = '\n## Overall assessment\n\n%s\n' % body
    return text[:match.start()].rstrip() + '\n' + section + text[end:], \
        'promoted a bold Overall assessment label to a heading'


def _verdict_last(text):
    """The final audit's verdict must be the last line."""
    lines = [l for l in text.rstrip().splitlines()]
    if not lines:
        return text, None
    def verdict_of(line):
        bare = re.sub(r'^Conclusion:[ \t]*', '', line.strip().strip('#*_ ')).strip('*_ ')
        return bare if bare.upper() in _VERDICTS else None
    if verdict_of(lines[-1]):
        return text, None
    for index in range(len(lines) - 1, -1, -1):
        found = verdict_of(lines[index])
        if not found:
            continue
        trailing = [l for l in lines[index + 1:] if l.strip()]
        if len(trailing) > 3:
            return text, None      # too much follows; not a stray sign-off
        kept = lines[:index] + lines[index + 1:]
        return '\n'.join(kept).rstrip() + '\n' + found + '\n', \
            'moved the verdict %r to the last line, past %d trailing line(s)' % (found, len(trailing))
    return text, None


_VERIFICATION_HEADING = re.compile(r'^(#{1,6})[ \t]+(?:(?:\d+[.)][ \t]+)?(?:(?:Exact|Automated)[ \t]+)?Verification commands?(?:[ \t]+block)?)[ \t]*$', re.M | re.I)
_CANONICAL_VERIFICATION = re.compile(r'^##[ \t]+Verification commands[ \t]*$', re.M | re.I)


_SEC1_HEADING = re.compile(r'^##[ \t]+1[.)][ \t]+\S', re.M)


def _trim_repeated_plan_restart(text):
    """If a plan restarts from `## 1.` after already completing a Verification commands section, keep only the first complete plan."""
    first = _SEC1_HEADING.search(text)
    if not first:
        return text, None
    verif = _VERIFICATION_HEADING.search(text, first.end())
    if not verif:
        return text, None
    second = _SEC1_HEADING.search(text, verif.end())
    if not second:
        return text, None
    return text[:second.start()].rstrip() + '\n', 'trimmed repeated plan restart after Verification commands'


def _dedupe_verification_sections(text):
    """Drop duplicate Verification commands sections, keeping the first fenced one."""
    matches = list(_VERIFICATION_HEADING.finditer(text))
    if len(matches) <= 1:
        return text, None
    spans = []
    for m in matches:
        level = len(m.group(1))
        following = re.compile(r'^#{1,%d}[ \t]+\S' % level, re.M).search(text, m.end())
        end = following.start() if following else len(text)
        spans.append((m.start(), end, '```' in text[m.end():end]))
    keep = next((i for i, (_, _, fenced) in enumerate(spans) if fenced), 0)
    out = []
    cursor = 0
    for i, (start, end, _) in enumerate(spans):
        if i == keep:
            continue
        out.append(text[cursor:start])
        cursor = end
    out.append(text[cursor:])
    cleaned = re.sub(r'\n{3,}', '\n\n', ''.join(out))
    return cleaned, 'removed %d duplicate Verification commands section(s)' % (len(spans) - 1)


def _normalize_verification_heading(text):
    """Normalize `## 14. Verification commands` or `### Verification command block` to `## Verification commands`."""
    if _CANONICAL_VERIFICATION.search(text):
        return text, None
    match = _VERIFICATION_HEADING.search(text)
    if not match:
        return text, None
    return text[:match.start()] + '## Verification commands' + text[match.end():], \
        'normalized Verification commands heading'


def _fence_verification_commands(text):
    """A Verification commands section written as `$ command` lines gets its fence.

    Only the one unambiguous shape: the section has no fence at all and its first
    line is a shell prompt line. The commands are not reworded; the fence is added
    and the `$ ` prompt marker, which a shell would run as a command named `$`,
    is dropped.
    """
    heading = _VERIFICATION_HEADING.search(text)
    if not heading:
        return text, None
    level = len(heading.group(1))
    following = re.compile(r'^#{1,%d}[ \t]+\S' % level, re.M).search(text, heading.end())
    end = following.start() if following else len(text)
    body = text[heading.end():end]
    if '```' in body:
        return text, None
    lines = body.strip('\n').splitlines()
    if not lines or not lines[0].startswith('$ '):
        return text, None
    commands = '\n'.join(line[2:] if line.startswith('$ ') else line for line in lines).rstrip()
    fenced = '\n\n```sh\n%s\n```\n\n' % commands
    return text[:heading.end()] + fenced + text[end:].lstrip('\n'), \
        'fenced the Verification commands written as shell prompt lines'


_IMPL_HEADING = re.compile(
    r'^(#{1,6})[ \t]+(?:\d+[.)][ \t]+)?Implementation[ \t]+(?:order|sequence|steps|plan)[ \t]*$',
    re.M | re.I)


def _normalize_implementation_table(text):
    """Convert a Markdown table (`| Step | Owns | Depends on |`) under Implementation order
    into canonical numbered `N. Title — Owns: ... — Depends on: ...` lines that plan_steps parses."""
    import plan_steps
    if any(step.get('owns') for step in plan_steps.extract(text)):
        return text, None
    match = _IMPL_HEADING.search(text)
    if not match:
        return text, None
    level = len(match.group(1))
    following = re.compile(r'^#{1,%d}[ \t]+\S' % level, re.M).search(text, match.end())
    end = following.start() if following else len(text)
    body = text[match.end():end]
    lines = body.splitlines()
    for idx in range(len(lines) - 2):
        hdr = lines[idx].strip()
        sep = lines[idx + 1].strip()
        if not (hdr.startswith('|') and sep.startswith('|') and re.fullmatch(r'\|?[\s:|-]+\|?', sep) and '-' in sep):
            continue
        cols = [c.strip().lower() for c in hdr.strip('|').split('|')]
        owns_col = next((i for i, c in enumerate(cols) if 'own' in c), None)
        step_col = next((i for i, c in enumerate(cols) if 'step' in c or 'task' in c or 'phase' in c), 0)
        dep_col = next((i for i, c in enumerate(cols) if 'depend' in c), None)
        if owns_col is None or owns_col == step_col:
            continue
        table_end = idx + 2
        items = []
        while table_end < len(lines) and lines[table_end].strip().startswith('|'):
            cells = [c.strip() for c in lines[table_end].strip().strip('|').split('|')]
            table_end += 1
            if len(cells) <= max(step_col, owns_col):
                continue
            step_raw = cells[step_col]
            owns_raw = cells[owns_col]
            dep_raw = cells[dep_col] if dep_col is not None and dep_col < len(cells) else ''
            num_m = re.match(r'^(?:Step\s+)?(\d+)[.):\s-]*(.*)$', step_raw, re.I)
            if num_m:
                num, title = num_m.group(1), num_m.group(2).strip() or ('Step ' + num_m.group(1))
            else:
                num, title = str(len(items) + 1), step_raw or ('Step %d' % (len(items) + 1))
            line_out = '%s. %s' % (num, title)
            if owns_raw and owns_raw not in ('—', '-', 'none', 'None', 'N/A'):
                line_out += ' — Owns: ' + owns_raw
            if dep_raw and dep_raw not in ('—', '-', 'none', 'None', 'N/A'):
                line_out += ' — Depends on: ' + dep_raw
            items.append(line_out)
        if not items:
            continue
        new_body = '\n'.join(lines[:idx] + items + lines[table_end:])
        if body.endswith('\n') and not new_body.endswith('\n'):
            new_body += '\n'
        return text[:match.end()] + new_body + text[end:], \
            'converted Implementation order table (%d steps) to canonical Owns list' % len(items)
    return text, None


# file -> the repairs that are safe for it.
_RULES = {
    'ADVERSARIAL_REVIEW.md': (_strip_preamble, _promote_assessment),
    'FINAL_AUDIT.md': (_strip_preamble, _verdict_last),
    'TEST_REVIEW.md': (_strip_preamble, _extract_complete_test_review),
    'MANUAL_CHECKLIST.md': (_strip_preamble,),
    'VERIFICATION_REPORT.md': (_strip_preamble,),
    'PREFLIGHT_REPORT.md': (_strip_preamble,),
    'PROJECT_PLAN.md': (_trim_repeated_plan_restart, _dedupe_verification_sections, _normalize_verification_heading, _fence_verification_commands, _normalize_implementation_table),
    'UPDATED_PROJECT_PLAN.md': (_trim_repeated_plan_restart, _dedupe_verification_sections, _normalize_verification_heading, _fence_verification_commands, _normalize_implementation_table),
    'project-plan-investigation.md': (_trim_repeated_plan_restart, _dedupe_verification_sections, _normalize_verification_heading, _fence_verification_commands, _normalize_implementation_table),
    'updated-plan-investigation.md': (_trim_repeated_plan_restart, _dedupe_verification_sections, _normalize_verification_heading, _fence_verification_commands, _normalize_implementation_table),
}


def repair_text(name, text):
    rules = _RULES.get(name)
    if not rules:
        return text, []
    applied = []
    for rule in rules:
        text, note = rule(text)
        if note:
            applied.append(note)
    return text, applied


def repair(path):
    path = Path(path)
    if path.name not in _RULES:
        return []
    original = path.read_text(encoding='utf-8')
    text, applied = repair_text(path.name, original)
    if not applied or text == original:
        return []
    path.write_text(text, encoding='utf-8')
    return applied


if __name__ == '__main__':
    try:
        changes = repair(sys.argv[1])
    except (OSError, IndexError, ValueError) as error:
        print('Format repair failed: %s' % error, file=sys.stderr)
        raise SystemExit(1)
    if not changes:
        raise SystemExit(1)
    for change in changes:
        print('Format repair: %s' % change)
