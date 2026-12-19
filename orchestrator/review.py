"""Per-assignment review clock and findings, independent of the worker's normal role."""
import re
import time

from .budget import REVIEW_RESERVE_S, GoalPolicy
from .contracts import ToolResult

REVIEW_TOOLS = {'list_dir', 'read_file', 'run_python', 'run_tests', 'web_search', 'web_fetch'}
REVIEW_PROMPT = """Independently check the named work against the original request and replies.
Before reading it, work out from them what each deliverable must convey: material requirements, dates,
figures, qualifications and requester answers. Then look for omissions as well as errors, beyond the
assigned checks too. Side notes don't count toward the main deliverable. Ignore immaterial detail.
Recompute from inputs, trace costs through totals and test claims against actual figures.
Read and test only. Never edit deliverables or write a report. Keep probes in .validation/ or .scratch/
and batch them in one script when possible. If more checks remain after you find a material problem,
save it with record_finding first. When done, go straight to finish alone. Rank up to 5 review_findings,
violated requirements first, one problem per finding with location and fix. Summarize checks without
repeating findings. Put gaps in open_issues and use [] for artifacts."""
MAX_FINDINGS = 5
RECORD_FINDING = {
    'type': 'function',
    'function': {
        'name': 'record_finding',
        'description': 'Save one material problem before further checks. If done, call finish directly.',
        'parameters': {'type': 'object', 'properties': {'finding': {'type': 'string'}},
                       'required': ['finding']},
    },
}


# A teammate's own label on an issue ("R1: ...", "[R2a] ...", "R3 (blocker): ..."), dropped before this
# side numbers the issue. Left alone: ranges ("R1–R5 remain"), versions ("R2.5") and names ("R2 bucket").
_LOCAL_ISSUE_LABEL = re.compile(
    r"^(?:[\[(]R\d+[a-z]?[\])](?:\s*[:：、]|\.(?=\s)|\s*[–—-](?=\s))?"
    r"|R\d+[a-z]?(?:\s*[:：、)]|\.(?=\s)|\s+[–—-](?=\s+(?!R\d))"
    r"|(?=\s*\((?:blocker|critical|major|high|medium|moderate|should[- ]fix|minor|low|nit|reported by)\b[^()]*\)\s*[:：])))"
    r"\s*", re.I)


def _finding(text):
    text = text.strip()
    return _LOCAL_ISSUE_LABEL.sub('', text) or text


class Review:
    """One clock from dispatch through queueing and retries. Goal time excludes human waits."""

    def __init__(self, budget, parent=None):
        self.findings = []
        self.ranked = 0  # how many leading findings the final list ranked; the rest are only notes
        self.observations = {}
        if budget:
            left = budget.seconds_left()
            self.duration = min(budget.policy.review_seconds, left - REVIEW_RESERVE_S)
            if parent:
                self.duration = min(self.duration, parent.seconds_left())
            reserve = left - self.duration
            self._remaining = lambda: budget.seconds_left() - reserve
        else:
            self.duration = GoalPolicy.review_seconds
            deadline = time.monotonic() + self.duration
            self._remaining = lambda: deadline - time.monotonic()

    def seconds_left(self):
        return max(0, self._remaining())

    def wrapping_up(self):
        return self.seconds_left() <= min(45, max(25, self.duration / 4))

    def control(self, *, wrap=None):
        left = self.seconds_left()
        note = f'Review time left: {left:.1f}s. Findings recorded: {len(self.findings)}.'
        if left <= self.duration / 3:
            note += ' At most one third remains. Finish promptly and state any unchecked items.'
        if wrap is None:
            wrap = self.wrapping_up()
        if wrap:
            note += ' Only record_finding and finish are available. Submit the ranked list now.'
        # Repeated here because long reviews drop older turns, including the recording calls.
        return note + ''.join(f'\n- {text[:160]}' for text in self.findings)

    def record(self, ctx, args):
        text = args.get('finding')
        if not isinstance(text, str) or not text.strip():
            return ToolResult(False, 'Supply one non-empty finding.', 'invalid_args', 0)
        text = _finding(text)
        if text not in self.findings:
            self.findings.insert(self.ranked or len(self.findings), text)
            self.ranked += bool(self.ranked)  # found after a rejected finish: number it as well
        return ToolResult(True, 'Finding recorded.', None, 0)

    def merge(self, ranked):
        # A final list usually rewords what was recorded. It alone is numbered, so one problem never
        # gets two IDs; recorded texts it does not repeat follow as notes. No final list: number them all.
        ranked = list(dict.fromkeys(map(_finding, ranked)))
        if ranked:
            self.findings = list(dict.fromkeys([*ranked, *self.findings]))
            self.ranked = len(ranked)
        return list(self.findings)

    def split(self, findings):
        """Numbered findings and un-numbered notes."""
        limit = min(MAX_FINDINGS, self.ranked or MAX_FINDINGS)
        return findings[:limit], findings[limit:]

    def observe(self, item):
        if item.name not in REVIEW_TOOLS or item.error_type in {'deadline', 'goal_deadline'}:
            return
        path = item.args.get('path') or item.args.get('url') or item.args.get('query') or ''
        detail = f'{item.name} {str(path)[:120]}'.strip()
        self.observations[f"{detail} ({'ok' if item.ok else 'failed'})"] = None

    def interrupted(self, reason, partial_reads):
        observed = ', '.join(self.observations) or 'none'
        partial = ', '.join(f'{path} through line {end}/{total}' for path, (end, total) in partial_reads.items())
        return (f'Review stopped early ({reason}). Observed tool results: {observed}. '
                + (f'Partial reads: {partial}. ' if partial else '')
                + 'Coverage beyond these observations is unknown. Do not assume remaining checks passed.')
