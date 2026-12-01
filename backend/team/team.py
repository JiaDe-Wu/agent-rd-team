"""The sequencer: one TeamRun per run. ``tick()`` moves a run forward; it is idempotent and restart-safe: all state
is in run.json, live agents are found again by id (a start whose id never reached run.json by the tag on its task's
first line), and every git step checks what is already done. Every role's agent is a Kiro Crew chat session
(``sessions.py``), started through the manager the deps hand out.

A role: waiting → (its dependencies merged) worktree from the run branch head, handoffs, spawn → queued / running /
stalled / awaiting_approval → done → the app commits its leftovers and merges it into the run branch → merged (or a
conflict, sent back) → the app runs the tests; failing cases go back to their owner, whose conversation is continued
(fixing), until green or out of fix rounds → the read-only reviewer → the run is done (failed if it still says "changes needed" when
its rounds are used up; a reviewer behind a person's gate hands that to the person instead).

A role marked ``"optional": true`` may sit a run out: its Crew member is not on the team's Agents page when the run is
handed over (not on Crew), or the planner's assignment proposal leaves it out and the person approves (not needed this time).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import checks, gitwork, safefs
from . import delivery as delivery_mod
from . import lessons as lessons_mod
from . import standards as standards_mod
from .constants import APP_NAME, APP_ROOT, EVENTS_KEPT, TAG_PREFIX
from .store import Store
from .sessions import agent_fields, cancel, cancel_parent, find_agent, find_by_tag, first_line
from .toollog import short

ACTIVE = ("queued", "running", "stalled", "awaiting_approval", "fixing")
DONE_OK = ("merged", "skipped")  # a dependency that is done: merged, or not needed in this project
PENDING_GLOB = "(pending assignment)"  # what a role whose directories come from the ownership file may write until then: nothing
ENDED = ("done", "failed", "stopped")
LOST_GRACE_S = 60.0  # an agent KiroCrew no longer knows is given up on after this
TOOL_EVENT_GAP_S = 3.0  # at most one ``tool`` event per role this often
STATS_GAP_S, STATS_EVERY_S = 6.0, 30.0  # a running worktree's git stats: at most / at least this often
HUMAN_MARK = "[Sent back by the owner]"  # marks a review-kind fix task that a person, not the reviewer, sent back
HUMAN_MARKS = (HUMAN_MARK, "【负责人退回】")  # the second is what runs of earlier versions stored: both are read
# a turn the model backend could not finish (an HTTP 5xx, a runtime that died): worth one more go in a new session
TRANSIENT_ERROR = re.compile(r"transient|HTTP 5\d\d|5xx|runtime failed|timed? ?out|overloaded|rate.?limit|throttl", re.I)
ERRORS_TO_FAIL = 30  # this many failing ticks in a row (about a minute) end the run
REPLY_KEEP = 20_000  # characters of an agent's last reply kept for the Outputs view
_DONE_RE = re.compile(r"(?<![A-Za-z])DONE\s*[:：]\s*(.*)$", re.M)  # also mid-line: KiroCrew joins messages with no break
REVIEW_KEEP = 12_000  # characters of a "changes needed" review a bounced role is given
TALK_KEEP = 2_000  # characters of a role's answer in a discussion at its gate, kept for the gate card
DECISIONS_FILE = "docs/aidlc/decisions.md"  # what people decided at the gates, written into the run branch by the app
KNOWLEDGE_FILE = "docs/aidlc/knowledge.md"  # what the person chose to keep at the last gate (lessons), written by the app
MULTI_OPTIONS = 10  # options of a multiple-choice question: a person ticks any of them
# A review names who fixes what: its own `Send back: <role>` line (role keys or titles), else every `owner: <role>` it writes.
# What the reviewing agent writes is matched here; the words runs of earlier versions used (`打回：`, `归X`) still count.
_BOUNCE_LINE_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)、]\s*)?[*_`]*(?:send[ -]?back|打回)[*_`]*\s*[:：]\s*(.+)$", re.M | re.I)  # a list item too
_OWNER_RE = re.compile(r"(?:归|\bowner\s*[:：]\s*)([^）)，,；;。\n]{1,40})", re.I)
_ROLE_SPLIT_RE = re.compile(r"[、,，/;；和及与]|\s+and\s+", re.I)
_ROLE_ALIASES = {"后端": "backend", "服务端": "backend", "前端": "frontend", "网页": "frontend", "网页前端": "frontend",
                 "移动端": "mobile", "安卓": "mobile", "Android": "mobile", "运维": "ops", "合规": "compliance",
                 "安全": "compliance", "合规与安全": "compliance", "测试": "tester", "体验设计": "designer",
                 "设计": "designer", "UI 设计": "designer", "产品经理": "pm", "产品": "pm", "架构师": "architect",
                 "架构": "architect",
                 "server": "backend", "back end": "backend", "web": "frontend", "front end": "frontend", "web frontend": "frontend",
                 "mobile": "mobile", "android": "mobile", "operations": "ops", "deploy": "ops", "compliance": "compliance",
                 "security": "compliance", "compliance & security": "compliance", "testing": "tester", "qa": "tester",
                 "designer": "designer", "ui design": "designer", "product manager": "pm", "product": "pm",
                 "architecture": "architect"}
# The reviewer's verdict, the first words after ``DONE:``. New runs write English; the Chinese words are what earlier runs stored.
_CHANGES_WORDS = ("changes needed", "要改")
_READY_WORDS = ("ready to deliver", "可以交付")


def verdict_is(summary: str | None, words: tuple[str, ...]) -> bool:
    text = (summary or "").lstrip().lower()
    return any(text.startswith(w) for w in words)


def changes_needed(summary: str | None) -> bool:
    """The review's verdict is "changes needed" (or, in a run of an earlier version, 要改)."""
    return verdict_is(summary, _CHANGES_WORDS)


def ready_to_deliver(summary: str | None) -> bool:
    return verdict_is(summary, _READY_WORDS)


def human_mark_of(review: str) -> str:
    """The marker a person's send-back starts with ("" when it is the reviewer's own review)."""
    return next((m for m in HUMAN_MARKS if (review or "").startswith(m)), "")


@dataclass
class Deps:
    """What a run needs from outside; tests pass fakes."""

    store: Store
    manager: Callable[[], Any]
    run_tests: Callable[[Path, dict[str, Any]], Awaitable[dict[str, Any]]]
    template: Path
    scrub: Callable[[str], str] = lambda s: s
    # deploy execution: (run id, run worktree, the role's "deploy" spec) → {"ok", "url" | "error"}; None: no deployment here
    deploy: Callable[[str, Path, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    # the members on Crew's Agents page of a workspace (None: not read yet, or not readable: nothing is held then)
    members: Callable[[str | None], set[str] | None] | None = None
    now: Callable[[], float] = time.time
    log: Any = field(default_factory=lambda: logging.getLogger(APP_NAME))
    # the app folder: a starter, the spec packs and the demo template (``template``) are reached from it without following a link
    app_root: Path = APP_ROOT


def load_team(path: Path, base: Path = APP_ROOT) -> dict[str, Any]:
    """A team file, read from the app folder (*base*) without following a link, validated."""
    return check_team(json.loads(safefs.read_text(Path(base), Path(path))))


def check_team(team: Any) -> dict[str, Any]:
    """team.json, validated (every dependency listed before its dependant, so no cycles) and filled in."""
    roles = team.get("roles") if isinstance(team, dict) else None
    if not isinstance(roles, list) or not roles:
        raise ValueError("team.json has no roles")
    if "source" in team:  # a team file is in the app's folder, which a role session can write: it never names what a run copies
        raise ValueError("team.json: source is not read from a team file; set needs_source and give the project folder when the run starts")
    keys = [r.get("key") for r in roles]
    if len(set(keys)) != len(keys) or not all(isinstance(k, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,23}", k) for k in keys):
        raise ValueError("A role key in team.json is invalid")
    for r in roles:
        for dep in r.setdefault("depends_on", []):
            if dep not in keys or keys.index(dep) >= keys.index(r["key"]):
                raise ValueError(f"team.json: {dep}, which {r['key']} depends on, must come before it")
        r.setdefault("writable", [])
        r.setdefault("outputs", [])
        r.setdefault("title", r["key"])
        r.setdefault("emoji", "")
        r.setdefault("phase", "")
        r.setdefault("stage", "")
        if r.get("gate") not in (None, "human"):
            raise ValueError(f"team.json: gate of {r['key']} can only be human")
        if r.get("gate_revise_risk") is not None and clean_risk(r["gate_revise_risk"]) is None:
            raise ValueError(f"team.json: gate_revise_risk of {r['key']} must be {{what, amount}} (amount in yuan)")
        if r.get("questions") is not None and not (r.get("gate") == "human" and isinstance(r["questions"], str) and _app_rel(r["questions"])):
            raise ValueError(f"team.json: questions of {r['key']} must be a relative path in the repository, and it needs a human gate")
        if not isinstance(r.get("optional", False), bool):
            raise ValueError(f"team.json: optional of {r['key']} must be true or false")
        if r.get("remember") is not None and not (r["remember"] is True and r.get("gate") == "human" and r.get("questions")):
            raise ValueError(f"team.json: remember of {r['key']} can only be true, and it needs a human gate and questions")
        if r.get("writable_from") and not r["writable"]:
            r["writable"] = [PENDING_GLOB]
        if r.get("member") is not None and not (isinstance(r["member"], str) and re.fullmatch(r"[A-Za-z0-9][\w.-]{0,63}", r["member"])):
            raise ValueError(f"team.json: member of {r['key']} must be the name of a Crew member")
    own = team.get("ownership")
    if own is not None and (not isinstance(own, dict) or own.get("from") not in keys or not isinstance(own.get("file"), str)):
        raise ValueError("team.json: ownership must give the assignment file (file) and who writes it (from)")
    if any(r.get("writable_from") for r in roles) and own is None:
        raise ValueError("team.json: a role's directories come from the assignment (writable_from), but there is no ownership")
    for name in [team.get("starter")] * ("starter" in team) + spec_packs(team) + [team.get("standards")] * ("standards" in team):
        if not _app_folder(name):
            raise ValueError(f"team.json: starter, spec_pack and standards must be relative paths in the app: {name}")
    delivery_mod.check(team)
    return team


def _app_rel(path: str) -> bool:
    """A path inside the target repo (no absolute path, no ``..``)."""
    return bool(path) and not path.startswith("/") and ".." not in Path(path).parts


def spec_packs(team: dict[str, Any]) -> list[str]:
    """The team's spec packs (folders of the app), in order: one name or a list."""
    pack = team.get("spec_pack")
    return [p for p in ([pack] if isinstance(pack, str) else pack if isinstance(pack, list) else []) if p]


def _app_folder(name: Any) -> bool:
    return isinstance(name, str) and bool(name) and not name.startswith(("/", "~")) and ".." not in name.split("/")


def ok_glob(g: Any) -> bool:
    """A directory a role may be given by the ownership file: a relative pattern, never the tests or everything."""
    return (isinstance(g, str) and 0 < len(g) <= 120 and not g.startswith(("/", ".git", "tests/", "~")) and ".." not in g
            and g.strip("*/") != "")


def ownership_problem(path: Path, dynamic: list[str], base: Path | None = None) -> str | None:
    """What is wrong with the ownership file the team reads its directories from (None: it can be used). It is read
    without following a link below *base* (the run's worktree; by default the file's own folder)."""
    try:
        data = json.loads(safefs.read_text(Path(base) if base is not None else Path(path).parent, Path(path)))
    except FileNotFoundError:
        return "The file does not exist"
    except (OSError, ValueError) as exc:
        return f"Cannot read it, or it is not JSON: {exc}"[:200]
    roles = data.get("roles") if isinstance(data, dict) else None
    if not isinstance(roles, dict):
        return "roles is missing (role key → list of writable directories)"
    bad = [f"{k}: {g}" for k, gs in roles.items() for g in (gs if isinstance(gs, list) else [gs]) if not ok_glob(g)]
    if bad:
        return "These directories cannot go to a development role (not tests/, not the whole repository, no ..): " + "; ".join(bad[:6])
    unknown = [k for k in roles if k not in dynamic]
    if unknown:
        return f"These roles are not governed by the assignment file: {', '.join(unknown)} (roles it can assign: {', '.join(dynamic)})"
    if not any(roles.get(k) for k in dynamic):
        return "No role was given a directory"
    areas = data.get("test_areas", {})
    if not isinstance(areas, dict) or any(not re.fullmatch(r"[a-z0-9]{2,16}", str(a)) or r not in roles or not roles.get(r)
                                          for a, r in areas.items()):
        return "test_areas must map an area name → the key of a role that has directories (area names use lowercase letters and digits only)"
    return None


def clean_risk(raw: Any) -> dict[str, Any] | None:
    """Risk held back: what a person sent back at a gate kept from going live, as they write it: ``{what, amount}`` with the
    amount in yuan (or none). Nothing usable (no words and no amount): None."""
    if not isinstance(raw, dict):
        return None
    what = " ".join(str(raw.get("what") or "").split())[:60]
    amount = raw.get("amount")
    try:
        amount = round(float(amount), 2) if amount not in (None, "") else None
    except (TypeError, ValueError):
        amount = None
    if amount is not None and not (0 < amount < 1e12):
        amount = None
    if not what and amount is None:
        return None
    return {"what": what or "Not stated", "amount": amount}


def money(amount: float | None) -> str:
    """$206.0k · $8,000 · '' (no amount)."""
    if amount is None:
        return ""
    return f"${amount / 1e3:,.1f}k" if amount >= 1e4 else f"${amount:,.0f}"


def review_targets(text: str, roles: list[dict[str, Any]]) -> list[str]:
    """The writing roles a "changes needed" review sends back, in team order: its ``Send back: <role>`` lines (one per role is fine),
    else every ``owner: <role>`` it names (the older ``打回：`` and ``归X`` read the same)."""
    writers = [r["key"] for r in roles if r.get("writable")]
    # a role's title is what the reviewer is told to write; a team file may also carry a second name (``name_zh``, older teams)
    names = {**{k.lower(): v for k, v in _ROLE_ALIASES.items()}, **{r["title"].lower(): r["key"] for r in roles},
             **{r["name_zh"]: r["key"] for r in roles if r.get("name_zh")}, **{k.lower(): k for k in writers}}
    lines = _BOUNCE_LINE_RE.findall(text or "")
    chunks = lines or _OWNER_RE.findall(text or "")
    # a token is a whole title ("Web developer #2") or a key or a single word; a word list ("backend frontend") also counts word by word
    found = {names.get(t.strip(" `*_（）()").lower()) for chunk in chunks for tok in _ROLE_SPLIT_RE.split(chunk) for t in (tok, *tok.split())}
    found |= {r["key"] for r in roles if r.get("writable") and any(r["title"].lower() in chunk.lower() or (r.get("name_zh") and r["name_zh"] in chunk) for chunk in chunks)}
    # a review written in Chinese (an earlier version): the Chinese role words may sit anywhere in the chunk, as in "后端（删掉…）"
    found |= {k for chunk in chunks for word, k in _ROLE_ALIASES.items() if not word.isascii() and word in chunk and k in writers}
    return [k for k in writers if k in found]




def parse_done(text: str) -> str | None:
    """The agent's last ``DONE: …`` line."""
    found = _DONE_RE.findall(text or "")
    summary = found[-1].strip().strip("*_`").strip() if found else ""
    return summary[:200] or None


def gist(text: str) -> str | None:
    """No ``DONE:`` line: the first line of its last message that reads like a sentence (markdown stripped)."""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith(("```", "|", "---")):
            continue
        line = line.lstrip("#>*-+ ").replace("**", "").replace("`", "").strip()
        if len(line) >= 4:
            return line[:120] + ("…" if len(line) > 120 else "")
    return None






def title_of(requirement: str, template: Path, base: Path | None = None) -> str:
    """The first line of the requirement, else the template README's title, read from *base* without following a link
    (by default *template* itself)."""
    for line in (requirement or "").splitlines():
        if line.strip().lstrip("#").strip():
            return line.strip().lstrip("#").strip()[:40]
    try:
        heads = [ln[2:].strip() for ln in safefs.read_text(Path(base) if base is not None else template, template / "README.md").splitlines()
                 if ln.startswith("# ")]
    except (OSError, ValueError):
        heads = []
    return (heads[0] if heads else "Untitled run")[:40]


def new_rid(taken: Any) -> str:
    while True:
        rid = "r" + time.strftime("%m%d") + secrets.token_hex(2)
        if rid not in taken:
            return rid


def _lane() -> dict[str, Any]:
    return {"status": "waiting", "attempt": 0, "attempts": [], "conv": None, "worktree": None, "branch": None,
            "fork": None, "files": [], "file_count": 0, "lines": {"added": 0, "removed": 0}, "commits": [],
            "violations": [], "started_at": None, "done_at": None, "summary": None, "seen_commits": [],
            "tool_seen": "", "tool_at": 0.0}


def new_state(rid: str, requirement: str, team: dict[str, Any], task_template: str, work_root: Path, template: Path,
              now: float, source: Path | None = None, app_root: Path = APP_ROOT) -> dict[str, Any]:
    """*source*: the project the run's request names; *template*: a folder of the app (*app_root*)."""
    root = Path(work_root) / "runs" / rid
    title = title_of(requirement, Path(source)) if source else title_of(requirement, template, app_root)
    return {
        "version": 1, "id": rid, "title": title,
        "requirement": requirement or "", "source": str(source) if source else None,
        "status": "starting", "started_at": now, "ended_at": None, "repo": str(root / "repo"), "base": None,
        "branch": f"team/{rid}/run", "run_wt": str(root / "wt" / "_run"), "team": team, "task_template": task_template,
        "seq": 0, "needs_test": False, "lanes": {r["key"]: _lane() for r in team["roles"]}, "merges": [], "standards": [],
        "tests": {"at": None, "head": None, "command": " ".join(team.get("test_command") or []), "cases": [],
                  "passed": 0, "failed": 0, "total": 0, "history": []},
    }


def live_status(kind: str, f: dict[str, Any]) -> str:
    """A live attempt's lane status from KiroCrew's view of its agent."""
    if f["queued"]:
        return "queued"
    if f["awaiting"]:
        return "awaiting_approval"
    if f["stalled"]:
        return "stalled"
    return "running" if kind in ("work", "discuss") else "fixing"


def _name(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1] + ("/" if path.endswith("/") else "")


def paused_from(events: Any) -> float:
    """Seconds a run spent ended before a retry picked it up again, from its ``run`` events (runs from before
    ``paused_s`` was kept)."""
    paused, ended = 0.0, None
    for e in events:
        if e.get("kind") != "run":
            continue
        text = str(e.get("text") or "")
        if text.startswith(("Retry", "重试")):  # also the older Chinese event text
            if ended is not None:
                paused += max(0.0, float(e.get("at") or 0) - ended)
                ended = None
        elif not text.startswith(("Run started", "运行开始")):
            ended = float(e.get("at") or 0)
    return round(paused, 1)


class _Keep(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


class TeamRun:
    def __init__(self, state: dict[str, Any], deps: Deps, events: Any = ()) -> None:
        self.s, self.d = state, deps
        self.rid, self.parent = state["id"], f"{APP_NAME}:{state['id']}"  # the parent session key of its agents
        self.team = state["team"]
        self.roles = {r["key"]: r for r in self.team["roles"]}
        self.order = [r["key"] for r in self.team["roles"]]
        self.events: deque[dict[str, Any]] = deque(events, maxlen=EVENTS_KEPT)
        if "paused_s" not in state:
            state["paused_s"] = paused_from(self.events)
        self._unsaved: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._head: str | None = None  # the run branch head, known within one tick
        self.errors = 0

    @property
    def impl(self) -> list[str]:
        """The roles that make the tests pass (they get bounced); the ownership file may name them during the run."""
        owners = {o.get("role") for o in self.team.get("test_owners", [])}
        return [k for k in self.order if k in owners and self.lane(k)["status"] != "skipped"]

    @property
    def test_writers(self) -> list[str]:
        return [k for k in self.order if any(g.startswith("tests/") for g in self.roles[k]["writable"])]

    @property
    def ended(self) -> bool:
        return self.s["status"] in ENDED

    def files_base(self) -> Path:
        """The folder the run's files belong to: the one that holds the app's work folder (``~/workplace``; the repo is
        ``<work folder>/runs/<rid>/repo``). The backend writes, copies and removes below it without following a link
        (``safefs``), so the work folder itself, ``runs/<rid>``, ``wt/`` and each worktree must be real folders."""
        return Path(self.s["repo"]).parents[3]

    def _read_json(self, rel: str) -> Any:
        """A JSON file a role left in the run's worktree, read without following a link (OSError or ValueError)."""
        run_wt = Path(self.s["run_wt"])
        return json.loads(safefs.read_text(run_wt, run_wt / rel, limit=2_000_000))

    def lane(self, key: str) -> dict[str, Any]:
        return self.s["lanes"][key]

    def title(self, key: str) -> str:
        return self.roles[key]["title"]

    def max_attempts(self, key: str | None = None) -> int:
        """Rounds a role may take; every manual retry of it allows one more."""
        extra = int(self.lane(key).get("extra") or 0) if key else 0
        if key:  # a discussion at its gate is not a fix: it does not count against them
            extra += sum(a.get("kind") == "discuss" for a in self.lane(key)["attempts"])
        return 1 + int(self.team.get("defaults", {}).get("max_fix_rounds", 2)) + extra

    def emit(self, kind: str, text: str, role: str | None = None, frm: str | None = None, to: str | None = None,
             data: dict[str, Any] | None = None) -> None:
        self.s["seq"] = int(self.s.get("seq") or 0) + 1
        ev = {"seq": self.s["seq"], "at": self.d.now(), "kind": kind, "role": role, "text": " ".join(text.split())[:200],
              "from": frm, "to": to, "data": data or None}
        self.events.append(ev)
        self._unsaved.append(ev)

    async def save(self) -> None:
        async with self._save_lock:
            text = json.dumps(self.s, ensure_ascii=False)
            events, self._unsaved = self._unsaved, []
            try:
                await asyncio.to_thread(self.d.store.write, self.rid, text, [json.dumps(e, ensure_ascii=False) + "\n" for e in events])
            except BaseException:
                self._unsaved[:0] = events
                raise

    # --- the tick ------------------------------------------------------------------------------------------- #

    async def tick(self) -> None:
        if self.ended or self._lock.locked():
            return
        async with self._lock:
            try:
                await self._advance()
                self.errors = 0
            except Exception as exc:
                self.errors += 1
                if self.errors >= ERRORS_TO_FAIL:
                    await self.stop(status="failed", text=f"Run stopped on an error: {exc}")
                raise
            finally:
                await self.save()

    async def run_head(self) -> str:
        if self._head is None:
            self._head = await gitwork.head(Path(self.s["run_wt"]))
        return self._head

    def _check_folders(self) -> None:
        """The run's repo and worktrees are still real folders below the work folder: a link a role put in place of
        one (or of ``wt/``) is refused here, before git or a write reaches its target."""
        lanes = self.s.get("lanes") or {}
        for p in [self.s["repo"], self.s["run_wt"], *(lane.get("worktree") for lane in lanes.values())]:
            if p:
                safefs.check_dirs(self.files_base(), Path(p))

    async def _advance(self) -> None:
        self._head = None
        await asyncio.to_thread(self._check_folders)
        if self.s["base"] is None:
            await self._setup()
        mgr = self.d.manager()
        await self._resolve_ownership()
        for key in self.order:
            if self.ended:
                return
            await self._step(key, mgr)
        if self.s["needs_test"] and not self.ended:
            await self._test_and_bounce(mgr)
        if not self.ended:
            self._settle()

    async def _setup(self) -> None:
        s = self.s
        try:
            source = s.get("source")
            starter = self.team.get("starter")  # a folder of the app (starters/<name>/): the company template
            app = self.d.app_root  # the starter, the spec packs and the demo template are reached from it without following a link
            template = Path(source) if source else app / starter if starter else self.d.template
            packs = [app / p for p in spec_packs(self.team)]  # laid into the repo where missing
            base = await gitwork.create_repo(template, Path(s["repo"]), s["requirement"], s["title"],
                                             existing=bool(source), overlay=packs or None,
                                             keep_title=bool(starter and not source), base=self.files_base(), app_root=app)
            await gitwork.add_worktree(Path(s["repo"]), Path(s["run_wt"]), s["branch"], base, base=self.files_base())
        except Exception as exc:  # noqa: BLE001
            self._end("failed", f"Run failed: could not set up the repository: {exc}")
            return
        s["base"], s["status"] = base, "running"

    async def _step(self, key: str, mgr: Any) -> None:
        lane = self.lane(key)
        if lane["status"] == "waiting":
            if self._ready(key):
                missing = self._member_missing(key)
                if missing:  # held until a person adds the member: once, not every tick
                    if lane.get("awaiting_member") != missing:
                        lane["awaiting_member"] = missing
                        self.emit("member", f"{self.title(key)} has not started: the Crew Agents page has no member {missing}; it starts automatically once added", role=key)
                    return
                if lane.get("awaiting_member"):
                    self.emit("member", f"Member {lane['awaiting_member']} was added; {self.title(key)} starts", role=key)
                    lane["awaiting_member"] = None
                await self._start(key, "work", mgr)
            return
        if lane["status"] not in ACTIVE or not lane["attempts"] or mgr is None:
            return
        att = lane["attempts"][-1]
        if not att.get("agent"):
            await self._dispatch(key, att, mgr)
            return
        info = find_agent(mgr, att["agent"])
        if info is None:
            now = self.d.now()
            if now - att.setdefault("missing_since", now) >= LOST_GRACE_S:
                self._fail_lane(key, "The sub-agent is gone from KiroCrew (did KiroCrew restart?)")
            return
        att.pop("missing_since", None)
        f = agent_fields(info)
        if f["done"]:
            await self._finish(key, att, f)
        else:
            await self._refresh(key, att, f)

    def _settled(self, key: str) -> bool:
        """Done as a dependency: merged (and, behind a person's gate, approved) or skipped."""
        lane = self.lane(key)
        if not self.roles[key]["writable"]:  # a reviewer: done, it let the work through, and a person did (its gate)
            return lane["status"] == "skipped" or (lane["status"] == "done" and bool(lane.get("passed")) and (
                self.roles[key].get("gate") != "human" or lane.get("gate") == "approved"))
        return lane["status"] == "skipped" or (lane["status"] == "merged" and (
            self.roles[key].get("gate") != "human" or lane.get("gate") == "approved"))

    def _after(self, key: str) -> set[str]:
        """The roles that wait for *key*, directly or further down (a deployment after the review)."""
        out: set[str] = set()
        for k in self.order:
            if any(d == key or d in out for d in self.roles[k]["depends_on"]):
                out.add(k)
        return out

    def _before(self, key: str) -> set[str]:
        """The roles *key* waits for, directly or further up."""
        out: set[str] = set()
        todo = list(self.roles[key]["depends_on"])
        while todo:
            k = todo.pop()
            if k not in out:
                out.add(k)
                todo.extend(self.roles[k]["depends_on"])
        return out

    def _ready(self, key: str) -> bool:
        role = self.roles[key]
        if not all(self._settled(d) for d in role["depends_on"]):
            return False
        if role.get("writable_from") and not (self.s.get("ownership") or {}).get("roles"):
            return False  # its directories are not known yet
        if role.get("deploy") and (self.s["needs_test"] or int(self.s["tests"].get("failed") or 0)):
            return False  # nothing red or untested goes out: a red run ends saying why
        if role["writable"]:
            return True
        # Read-only (the reviewer): every writing role it depends on (directly or further up) is in, no gate waits for
        # a person, and the latest test run has settled: green, or nothing left to send back (a bounced role is fixing,
        # not merged). A role beside it (the tester, when the team says the review does not wait for it) goes on.
        before = self._before(key)
        return not self.s["needs_test"] and all(self._settled(k) for k in self.order
                                                if self.roles[k]["writable"] and k in before)

    async def _start(self, key: str, kind: str, mgr: Any, *, failing: list[dict[str, Any]] | None = None,
                     conflicts: list[str] | None = None, review: str = "") -> None:
        """A new attempt: ``work`` (the role's first, or a retry of it), ``fix`` (failing tests), ``conflict`` (its
        merge) or ``review`` (what a "changes needed" review found in its area)."""
        s, lane, role, now = self.s, self.lane(key), self.roles[key], self.d.now()
        again = kind == "work" and bool(lane["attempts"]) and bool(lane.get("worktree"))  # a retry: its worktree stays
        if again and not role["writable"]:  # read-only: it looks at what is merged now, in its own snapshot
            run_head = await self.run_head()
            await gitwork.reset_clean(Path(lane["worktree"]))
            await gitwork.git(Path(lane["worktree"]), "reset", "-q", "--hard", run_head)
            lane["fork"] = run_head
        if kind == "work" and not again:
            run_wt = Path(s["run_wt"])
            run_head = await self.run_head()
            if role["writable"]:
                wt, branch = Path(s["repo"]).parent / "wt" / key, f"team/{self.rid}/{key}"
                if await gitwork.add_worktree(Path(s["repo"]), wt, branch, run_head, base=self.files_base()):
                    fork = run_head
                else:  # made before a restart: where it branched off
                    fork = await gitwork.merge_base(run_wt, branch, "HEAD")
                lane.update(worktree=str(wt), branch=branch, fork=fork, base_fork=fork)
            else:  # read-only (a reviewer): a snapshot of the run branch of its own, so merges that go on meanwhile (a
                # tester beside it) neither change what it reads nor count as its writes
                await gitwork.reset_clean(run_wt)
                wt, branch = Path(s["repo"]).parent / "wt" / key, f"team/{self.rid}/{key}"
                if not await gitwork.add_worktree(Path(s["repo"]), wt, branch, run_head, base=self.files_base()):
                    await gitwork.git(wt, "reset", "-q", "--hard", run_head)
                lane.update(worktree=str(wt), branch=branch, fork=run_head, base_fork=run_head)
            lane["started_at"] = now
            for dep in role["depends_on"]:
                outs = ", ".join(_name(p) for p in self.roles[dep]["outputs"]) or "outputs"
                self.emit("handoff", f"{self.title(dep)} handed {outs} to {self.title(key)}", role=key, frm=dep, to=key,
                          data={"carry": outs})
        n = len(lane["attempts"]) + 1
        if kind == "fix":
            names = ", ".join(c["ac"] or c["name"] for c in failing[:6]) + (" and more" if len(failing) > 6 else "")
            caught_up = await self._catch_up(key)
            task, label = self._fix_task(key, n, failing, caught_up, said=review), f"Fix {names}"
        elif kind == "conflict":
            task, label = self._conflict_task(key, n, conflicts or []), "Resolve merge conflict"
        elif kind == "review":
            caught_up = await self._catch_up(key)
            task, label = self._review_task(key, n, review, caught_up), "Change as the review says"
        elif kind == "revise":  # never merged yet (a wrong ownership file): it redoes its own branch as it is
            caught_up = await self._catch_up(key) if lane.get("merged_sha") else False
            task, label = self._revise_task(key, n, review, caught_up), "Rewrite as asked"
        elif kind == "discuss":  # a person at its gate talks with it: it answers, and changes its documents if it has to
            caught_up = await self._catch_up(key) if role["writable"] and lane.get("merged_sha") else False
            task, label = self._discuss_task(key, n, review, caught_up), "Discuss"
        else:
            task, label = self._work_task(key, n), ("Start again" if n > 1 else "")
        lane["attempts"].append({"n": n, "kind": kind, "label": label, "agent": None, "conv": None, "task": task,
                                 "requested_at": now, "started": None, "ended": None, "error": None, "summary": None,
                                 "credits": None, "tries": 0})
        lane.update(attempt=n, status="queued" if kind in ("work", "discuss") else "fixing", done_at=None)
        await self.save()  # the intent is on disk before anything starts
        await self._dispatch(key, lane["attempts"][-1], mgr)

    async def _dispatch(self, key: str, att: dict[str, Any], mgr: Any) -> None:
        if self.ended:
            return
        known = {i for k in self.order for a in self.lane(k)["attempts"] for i in [a.get("agent"), *a.get("dead", [])]} - {None}
        info = find_by_tag(mgr, self.parent, self._matcher(key, att["n"]))
        if info is None or getattr(info, "id", None) in known:
            try:
                info = await self._launch(key, att, mgr)
            except Exception as exc:  # noqa: BLE001
                info = find_by_tag(mgr, self.parent, self._matcher(key, att["n"]))  # it may have started anyway
                if info is None or getattr(info, "id", None) in known:
                    self._fail_lane(key, f"Dispatch error: {type(exc).__name__}: {exc}")
                    return
            if self.ended:  # stopped while a continuation was being started
                if info is not None and not getattr(info, "done", False):
                    await cancel(mgr, info.id)
                return
            if info is None:
                self._fail_lane(key, "Kiro Crew did not open a session for this role")
                return
        f = agent_fields(info)
        if f["done"] and f["outcome"] != "completed":
            att["agent"] = f["id"] or None
            self._fail_lane(key, f"KiroCrew did not take the job: {f['error'] or 'stopped'}")
            return
        conv = f["id"]  # the session a fix round continues
        att.update(agent=f["id"], conv=conv, error=None, queued_reason=f["queued_reason"])
        self.lane(key).update(conv=conv, status=live_status(att["kind"], f))
        task = self.assignment(key) if self.roles[key].get("assignment") or self.s.get("plan") else ""
        label = ((f"Orchestrator assigned: {self.title(key)} · {task}" if task else f"{self.title(key)} started") if att["kind"] == "work" and att["n"] == 1
                 else f"{self.title(key)}, round {att['n']}: {att['label']}")
        if att.get("again"):
            label += f" ({att.pop('again')})"
        self.emit("spawned", label, role=key)
        await self.save()

    async def _launch(self, key: str, att: dict[str, Any], mgr: Any) -> Any | None:
        """A fix round continues the role's own session (it keeps its context); else a new session in the run's folder,
        booted as the role's Crew member: a person can open it, read every step, type into it."""
        lane, role, defaults = self.lane(key), self.roles[key], self.team.get("defaults", {})
        model = role.get("model") or defaults.get("model")
        att["via"] = "fresh"
        if att["kind"] != "work" and lane.get("conv"):
            att["via"] = "continue"
            try:
                info = await mgr.continue_conversation_async(lane["conv"], att["task"], parent_session_key=self.parent,
                                                             cwd=lane["worktree"], model=model or None)
                why = str(getattr(info, "error", "") or "") if info is not None else "not supported"
            except Exception as exc:  # noqa: BLE001
                info, why = None, f"{type(exc).__name__}: {exc}"
            if info is not None and not (getattr(info, "done", False) and why):
                return info
            self.d.log.info("agent-rd-team: %s/%s cannot continue its session (%s): a new one takes over",
                            self.rid, key, why[:160])
            att["via"] = "fresh"
            if self.ended:
                return None
        task = att["task"] if att["kind"] == "work" else self._with_context(key, att["task"])
        return mgr.spawn_session(task, parent_session_key=self.parent, cwd=lane["worktree"], model=model,
                                 title=f"{self.title(key)} agent", folder=f"{self.s['title'][:24]} · {self.rid}",
                                 agent=role.get("member") or "")

    async def _refresh(self, key: str, att: dict[str, Any], f: dict[str, Any]) -> None:
        lane, now = self.lane(key), self.d.now()
        lane["status"] = live_status(att["kind"], f)
        if f["queued"]:
            return
        if att.get("started") is None:
            att["started"] = f["started"] or now
        tool = short(self.d.scrub(f["last_tool"]))
        if tool and tool != lane.get("tool_seen") and now - float(lane.get("tool_at") or 0) >= TOOL_EVENT_GAP_S:
            lane["tool_seen"], lane["tool_at"] = tool, now
            self.emit("tool", f"{self.title(key)}: {tool}", role=key)
        # The worktree only changes through the agent's tool calls: look again after new ones (or now and then).
        since = now - float(lane.get("stats_at") or 0)
        if since >= STATS_EVERY_S or (since >= STATS_GAP_S and f["tool_count"] != lane.get("stats_tools")):
            lane["stats_tools"], lane["stats_at"] = f["tool_count"], now
            await self._stats(key)

    async def _catch_up(self, key: str) -> bool:
        """Before a fix round: its branch (merged already) fast-forwards to the run branch, so the failing tests and
        everyone else's code are in its worktree. What it changed so far is kept for the board; this round counts
        from here."""
        lane = self.lane(key)
        wt = Path(lane["worktree"])
        if not await gitwork.fast_forward(wt, self.s["branch"]):
            self.d.log.info("agent-rd-team: %s/%s cannot fast-forward to the run branch", self.rid, key)
            return False
        head = await gitwork.head(wt)
        lane["prior"] = {"files": lane["files"], "lines": lane["lines"], "commits": lane["commits"],
                         "file_count": lane.get("file_count", len(lane["files"]))}
        lane.update(fork=head, merged_sha=head)
        return True

    async def _stats(self, key: str) -> None:
        lane = self.lane(key)
        if not lane.get("worktree") or not lane.get("fork"):
            return
        st = await gitwork.stats(Path(lane["worktree"]), lane["fork"])
        files, count, lines, commits = st["files"], st["count"], st["lines"], st["commits"]
        prior = lane.get("prior")
        if prior:  # earlier rounds, already merged, plus this one
            by = {f["path"]: dict(f) for f in prior["files"]}
            for f in st["files"]:
                old = by.get(f["path"])
                if old is None:
                    by[f["path"]] = dict(f)
                else:
                    old.update(added=old["added"] + f["added"], removed=old["removed"] + f["removed"],
                               status="A" if old["status"] == "A" else f["status"])
            files = sorted(by.values(), key=lambda f: (-(f["added"] + f["removed"]), f["path"]))[:12]
            count = prior["file_count"] + sum(f["path"] not in {p["path"] for p in prior["files"]} for f in st["files"])
            lines = {k: prior["lines"][k] + st["lines"][k] for k in ("added", "removed")}
            shas = {c["sha"] for c in prior["commits"]}
            commits = (prior["commits"] + [c for c in st["commits"] if c["sha"] not in shas])[-8:]
        lane.update(files=files, file_count=count, lines=lines, commits=commits)
        seen = lane.setdefault("seen_commits", [])
        for c in commits:
            if c["sha"] not in seen:
                seen.append(c["sha"])
                self.emit("committed", f"{self.title(key)} committed: {c['subject']}", role=key)
        del seen[:-50]
        self._violations(key, st["paths"])

    def _violations(self, key: str, paths: list[str]) -> None:
        lane, globs = self.lane(key), self.roles[key]["writable"]
        for p in paths:
            if gitwork.is_host_path(p) or p in lane["violations"] or gitwork.matches(p, globs) or len(lane["violations"]) >= 50:
                continue
            lane["violations"].append(p)
            if len(lane["violations"]) <= 12:
                self.emit("violation", f"{self.title(key)} changed {p}, which is outside its area", role=key)

    async def _finish(self, key: str, att: dict[str, Any], f: dict[str, Any]) -> None:
        lane, now = self.lane(key), self.d.now()
        att["ended"] = now
        att["started"] = att.get("started") or f["started"] or att["requested_at"]
        att["summary"] = parse_done(f["result"]) or parse_done(f["text"]) or gist(f["result"] or f["text"])
        mgr = self.d.manager()
        recent = list(mgr.recent(f["id"])) if mgr is not None else []
        tail = (f["text"] or f["result"]).strip()
        att["snap"] = {"turns": f["turns"], "tool_count": f["tool_count"], "last_tool": short(self.d.scrub(f["last_tool"])),
                       "last_activity": f["last_activity"], "recent_tools": recent, "text_tail": tail[-300:] or None}
        att["reply"] = self.d.scrub(f["result"] or f["text"])[:REPLY_KEEP]
        att["calls"] = list(mgr.history(f["id"])) if mgr is not None else []
        att["credits"] = await self._credits(att)
        if (f["outcome"] == "failed" and not self.ended and not att.get("fresh_retry")
                and TRANSIENT_ERROR.search(str(f["error"] or ""))):
            # the model backend kept failing in that session (it was told to carry on already): once more in a new one,
            # with the worktree as it was left
            att["fresh_retry"] = True
            await self._again(key, att, "Model backend error, carrying on in a new session")
            return
        if f["outcome"] != "completed" and att["kind"] == "discuss" and not self.ended:
            # the answer did not come: the gate is open again as it was, the person can ask once more or decide
            self.lane(key).update(status="merged" if self.roles[key]["writable"] else "done", done_at=now)
            self._discussed(key, att, failed=f["error"] or "stopped")
            return
        if f["outcome"] != "completed":
            # A failed fix round leaves the role's merged work in place, and the run goes on without it.
            self._fail_lane(key, f["error"] or "stopped", keep_merged=att["kind"] == "fix")
            return
        if att["summary"]:
            lane["summary"] = att["summary"]
        self.emit("done", f"{self.title(key)} done" + (f": {att['summary']}" if att["summary"] else ""), role=key)
        if self.roles[key]["writable"]:
            await self._integrate(key)
        elif att["kind"] == "discuss":  # a reviewer answered the person: its verdict stands, the gate is open again
            lane.update(status="done", done_at=now)
            self._discussed(key, att)
        else:
            await self._review_done(key, att)

    async def _again(self, key: str, att: dict[str, Any], why: str) -> None:
        """The same attempt once more, in a new agent (the old one is remembered, so it is never adopted again)."""
        att.setdefault("dead", []).append(att["agent"])
        att.update(agent=None, conv=None, started=None, ended=None, error=None, tries=0, snap=None, reply=None, calls=None,
                   again=why)
        self.lane(key)["status"] = "queued" if att["kind"] in ("work", "discuss") else "fixing"
        await self.save()
        await self._dispatch(key, att, self.d.manager())

    def _resume(self) -> None:
        """An ended run carries on; the time it spent ended is not working time: the wall clock leaves it out."""
        gap = max(0.0, self.d.now() - float(self.s.get("ended_at") or self.d.now()))
        self.s.update(status="running", ended_at=None, paused_s=round(float(self.s.get("paused_s") or 0) + gap, 1))
        self.errors = 0

    async def retry(self, keys: list[str] | None = None, note: str = "") -> list[str]:
        """The person's retry: every failed role (or the given ones) gets one more round, and an ended run carries on.
        A role whose work never got merged starts over in its own worktree (what it left there stays); a role that
        failed later is sent back with what is failing now, or its merge is tried again."""
        async with self._lock:
            failed = [k for k in self.order if self.lane(k)["status"] == "failed"]
            if not keys and not failed and self.ended:  # it ended on a "changes needed" review: the person sends that back
                rev = next((k for k in self.order if not self.roles[k]["writable"] and self.lane(k)["status"] == "done"), None)
                last = self.lane(rev)["attempts"][-1] if rev and self.lane(rev)["attempts"] else {}
                review = last.get("reply") or ""
                if changes_needed(last.get("summary")) and review_targets(review, self.team["roles"]):
                    self._resume()
                    if note:  # the person's decisions on what the review left to them
                        self.s["review_note"] = note
                    self.emit("run", "Retry: change as the review says" + (", with the person's decision" if note else ""))
                    picked = await self._review_bounce(rev, review)
                    self._settle()
                    await self.save()
                    return picked
            picked = [k for k in self.order if k in set(keys)] if keys else failed
            if not picked or any(k not in failed for k in picked):
                return []
            if self.ended:
                self._resume()
            self.emit("run", f"Retry: {', '.join(self.title(k) for k in picked)}")
            mgr = self.d.manager()
            for key in picked:
                lane = self.lane(key)
                lane["extra"] = int(lane.get("extra") or 0) + 1
                last = lane["attempts"][-1] if lane["attempts"] else None
                if last is not None and last["kind"] == "conflict":
                    await self._integrate(key)  # merge again: a conflict goes back to it, with the round it was given
                elif lane.get("merged_sha"):
                    t = self.s["tests"]
                    failing = [c for c in t["cases"] if c.get("owner") == key and c["status"] == "fail"]
                    lane.update(status="merged", stuck=False)
                    if failing:
                        await self._start(key, "fix", mgr, failing=failing)
                else:
                    lane.update(status="waiting" if not self._ready(key) else lane["status"])
                    if self._ready(key):
                        await self._start(key, "work", mgr)
            self._settle()
            await self.save()
            return picked

    async def _integrate(self, key: str) -> None:
        """Commit its leftovers, record what it changed, merge it into the run branch."""
        s, lane, role = self.s, self.lane(key), self.roles[key]
        wt = Path(lane["worktree"])
        paths, sha = await gitwork.commit_leftovers(wt, role["writable"], key)
        if paths:
            lane.setdefault("seen_commits", []).append(sha)
            self.emit("committed", f"The app committed {len(paths)} files for {self.title(key)}", role=key)
        _, committed = await asyncio.gather(self._stats(key), gitwork.committed_paths(wt, lane["fork"]))
        self._violations(key, committed)
        # what it changed outside its area and then put back (a stub to try its tests, a checkout that only touched line
        # endings) was seen live but is not part of its work: the badge keeps what it merges, and what earlier rounds did
        kept = set(committed) | set(lane.get("merged_violations") or [])
        lane["violations"] = [v for v in lane["violations"] if v in kept]
        lane["merged_violations"] = list(lane["violations"])
        head, att = await gitwork.head(wt), lane["attempts"][-1]
        if att["kind"] == "discuss" and head == lane.get("merged_sha"):  # it only answered: the gate is open again
            lane.update(status="merged", done_at=self.d.now())
            self._discussed(key, att)
            return
        if att["kind"] != "work" and head == lane.get("merged_sha"):
            # Nothing new since its last merge: sending the same failures back again would only spend credits.
            lane.update(status="merged", done_at=self.d.now(), stuck=True)
            self.emit("failed", f"{self.title(key)}, round {lane['attempt']}, changed nothing: {att.get('summary') or 'no reason given'}", role=key)
            self.s["needs_test"] = True  # same head, so no new test run: only who to send the failures to is looked at again
            return
        own = self.team.get("ownership")
        if own and own.get("from") == key and lane["attempt"] < self.max_attempts(key):
            err = ownership_problem(wt / own["file"], [k for k in self.order if self.roles[k].get("writable_from")], base=wt)
            if err:  # the team cannot be dispatched from a wrong ownership file: it goes back before it is merged
                self.emit("bounce", f"The assignment file is wrong, sent back to {self.title(key)}: {err}", role=key, frm="run", to=key)
                await self._start(key, "revise", self.d.manager(), review=f"The assignment file `{own['file']}` you wrote cannot be used: {err}. "
                                  "Fix it in the format the task describes (changing only this file is fine), then commit.")
                return
        res = await gitwork.merge(Path(s["run_wt"]), lane["branch"], f"[run] Merge {self.title(key)} (round {lane['attempt']})")
        self._head = None
        now = self.d.now()
        sha = lane["commits"][-1]["sha"] if lane["commits"] else lane["fork"][:7]
        s["merges"].append({"role": key, "sha": sha, "at": now, "status": "merged" if res["ok"] else "conflict",
                            "files": lane.get("file_count", 0), "note": res["note"]})
        if res["ok"]:
            lane.update(status="merged", done_at=now, merged_sha=head)
            if key in self.test_writers and att["kind"] == "fix":
                for k in self.impl:  # the tests changed: an implementer that gave up on the old ones may be sent back
                    self.lane(k)["stuck"] = False
            self.emit("merged", f"{self.title(key)}'s branch merged into the run branch", role=key, frm=key, to="run")
            if own and own.get("from") == key:
                await self._resolve_ownership()  # before any role it dispatches is looked at in this same tick
            if role.get("deploy") and self.d.deploy is not None:
                await self._deploy(key, role["deploy"])
                if lane["status"] != "merged":
                    return  # sent back or failed
            if role.get("gate") == "human" and lane.get("gate") != "approved":
                if role.get("plan"):
                    self._read_plan(key, role["plan"])
                if role.get("delivery"):
                    self._read_delivery(key, role["delivery"])
                if role.get("questions"):
                    self._read_questions(key, role["questions"])
                if att["kind"] == "discuss":  # it answered and changed its documents: the person looks again
                    self._discussed(key, att, changed=True)
                else:
                    lane["gate"] = "pending"
                    self.emit("gate", f"Waiting for approval: {role.get('gate_label') or self.title(key)}", role=key, frm=key, to="person")
            if key in self.impl or key in self.test_writers or any(self.lane(k)["status"] == "merged" for k in self.impl):
                s["needs_test"] = True
            return
        self.emit("conflict", f"{self.title(key)} merge conflict: {res['note']}", role=key, frm=key, to="run",
                  data={"paths": [p for p in str(res.get("note") or "").replace("、", ",").split(",") if p.strip()][:12]})
        if lane["attempt"] >= self.max_attempts(key):
            self._fail_lane(key, f"Merge conflict, out of fix rounds: {res['note']}")
            return
        self.emit("bounce", f"Merge conflict, sent back to {self.title(key)}", role=key, frm="run", to=key)
        await self._start(key, "conflict", self.d.manager(), conflicts=res["conflicts"] or [res["note"]])

    async def _test_and_bounce(self, mgr: Any) -> None:
        """The app's own test run on the run branch; failing cases go back to the role that owns them."""
        s, t = self.s, self.s["tests"]
        run_wt = Path(s["run_wt"])
        head = await self.run_head()
        if head != t.get("head"):  # this exact head was tested before a restart: its result stands
            try:
                wall = await self.d.run_tests(run_wt, self._tested_team())
            except checks.TestsUnavailable as exc:  # without tests nothing can be checked: stop spending credits
                await self.stop(status="failed", text=f"Run failed: the app cannot run the tests: {exc}")
                return
            finally:
                await gitwork.reset_clean(run_wt)  # what the tests left behind must not get in a merge's way
            t.update({k: wall[k] for k in ("at", "cases", "passed", "failed", "total")}, head=head,
                     command=wall.get("command") or t.get("command", ""))
            t["history"] = (t.get("history", []) + [{"at": wall["at"], "passed": wall["passed"], "failed": wall["failed"]}])[-60:]
            note = ""
            if t["total"] and not t["failed"]:
                note = ": all green"
            elif t["total"] and not t["passed"] and not any(self.lane(k)["status"] == "merged" for k in self.impl):
                note = ": nothing implemented yet, all red"
            # every case's status rides along: a replay of the run turns the test wall cell by cell
            self.emit("tests", f"Tests {t['passed']}/{t['total']}{note}", data={"passed": t["passed"], "total": t["total"],
                      "cases": [[c["id"], c["status"]] for c in t["cases"]][:400]})
        s["needs_test"] = False
        # A test of one role often needs another's work: nobody is sent back until every implementing role is in.
        if not all(self.lane(k).get("merged_sha") or self.lane(k)["status"] == "failed" for k in self.impl):
            return
        for key in self.impl:
            lane = self.lane(key)
            failing = [c for c in t["cases"] if c.get("owner") == key and c["status"] == "fail"]
            if (lane["status"] != "merged" or lane.get("stuck") or not failing or lane["attempt"] >= self.max_attempts(key)
                    or self.ended):
                continue
            names = ", ".join(c["ac"] or c["name"] for c in failing[:6]) + (" and more" if len(failing) > 6 else "")
            self.emit("bounce", f"{names} failed, sent back to {self.title(key)}", role=key, frm="tests", to=key,
                      data={"cases": [c["ac"] or c["name"] for c in failing][:24]})
            await self._start(key, "fix", mgr, failing=failing)
        await self._test_writer_bounce(mgr)

    async def _deploy(self, key: str, spec: dict[str, Any]) -> None:
        """Deploy execution: the deploy role wrote the configuration and checked it itself; the app starts the service the way it
        says and calls it healthy only when it answers. A failure goes back to the role, like a red test."""
        lane = self.lane(key)
        try:
            res = await self.d.deploy(self.rid, Path(self.s["run_wt"]), spec)  # type: ignore[misc]
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if res.get("ok"):
            lane["deployed"] = {"url": res["url"], "at": self.d.now()}
            note = f"; {res['note']}" if res.get("note") else ""
            text = f"Deployed locally: {res['url']} (the orchestrator started the service from the configuration {self.title(key)} wrote; health check passed{note})"
            self.emit("deployed", text, role=key, data={"url": res["url"]})
            return
        why = str(res.get("error") or "did not start")[:300]
        if lane["attempt"] < self.max_attempts(key):
            self.emit("bounce", f"Deploy failed, sent back to {self.title(key)}: {why}", role=key, frm="run", to=key)
            await self._start(key, "fix", self.d.manager(), failing=[{"name": "health check after deployment", "file": "deploy/local.json",
                                                                       "message": why, "ac": None}])
        else:
            self._fail_lane(key, f"Deploy failed: {why}")

    def _gave_up(self, key: str) -> bool:
        """The implementing role will not fix more: its last round changed nothing, or it has no rounds left."""
        lane = self.lane(key)
        return lane["status"] == "merged" and (bool(lane.get("stuck")) or lane["attempt"] >= self.max_attempts(key))

    async def _test_writer_bounce(self, mgr: Any) -> None:
        """A failing test whose implementer gave up on it ("the test itself is wrong", or out of rounds) goes back to the role that
        wrote that test file, with what the implementer said: a wrong test is not the implementer's to fix."""
        t = self.s["tests"]
        for writer in self.test_writers:
            lane = self.lane(writer)
            if lane["status"] != "merged" or lane.get("stuck") or lane["attempt"] >= self.max_attempts(writer) or self.ended:
                continue
            globs = self.roles[writer]["writable"]
            failing = [c for c in t["cases"] if c["status"] == "fail" and gitwork.matches(c["file"], globs)
                       and c.get("owner") in self.impl and self._gave_up(c["owner"])]
            if not failing:
                continue
            owners = sorted({c["owner"] for c in failing}, key=self.order.index)
            said = "\n".join(f"- {self.title(o)}: {self.lane(o).get('summary') or self.lane(o)['attempts'][-1].get('summary') or 'gave no reason'}"
                              for o in owners)
            names = ", ".join(c["ac"] or c["name"] for c in failing[:6]) + (" and more" if len(failing) > 6 else "")
            self.emit("bounce", f"{names} failed; {', '.join(self.title(o) for o in owners)} say the tests themselves are wrong, sent back to {self.title(writer)}",
                      role=writer, frm="tests", to=writer, data={"cases": [c["ac"] or c["name"] for c in failing][:24]})
            await self._start(writer, "fix", mgr, failing=failing, review=said)

    async def _review_done(self, key: str, att: dict[str, Any]) -> None:
        s, lane = self.s, self.lane(key)
        # whatever the reviewer wrote in its snapshot is a violation
        _, committed = await asyncio.gather(self._stats(key), gitwork.committed_paths(Path(lane["worktree"]), lane["fork"]))
        self._violations(key, committed)
        lane.update(status="done", done_at=self.d.now())
        summary = att.get("summary") or ""
        self.emit("review", f"Review: {summary or 'no verdict given'}", role=key)
        if changes_needed(summary):  # the reviewer's verdict
            rounds = int(s.get("review_rounds") or 0)
            limit = int(self.team.get("defaults", {}).get("max_review_rounds", 0) or 0)
            if rounds < limit and not self.ended and await self._review_bounce(key, att.get("reply") or ""):
                return
            if self.roles[key].get("gate") == "human" and not self.ended:
                # its rounds are used up (or it names nobody): the person at its gate decides, the run does not end here
                lane.update(gate="pending", overrule=True, passed=False)
                label = self.roles[key].get("gate_label") or self.title(key)
                s["verdict"] = f"Review sent back {rounds} rounds and still asks for changes" if rounds else "Review asks for changes"
                self.emit("gate", f"Waiting for a person to decide {label}: {s['verdict']}; the person can send it back for another round, or give a reason, overrule the review and release", role=key,
                          frm=key, to="person")
                return
            self._end("failed", f"Run ended: the review sent it back {rounds} rounds and still asks for changes, left to a person" if rounds else "Run ended: the review asks for changes")
        else:
            lane["passed"] = True
            if self.roles[key].get("gate") == "human" and lane.get("gate") != "approved":
                lane["gate"] = "pending"  # a person signs this review off before anything after it starts
                label = self.roles[key].get("gate_label") or self.title(key)
                self.emit("gate", f"Waiting for approval: {label}", role=key, frm=key, to="person")
            first = re.split(r"[。；;\n]|\.\s", summary, maxsplit=1)[0].strip() if summary else ""
            s["verdict"] = f"Review says {first[:30]}" if first else "The review gave no verdict"
            if lane.get("gate") == "pending" or any(self.lane(k)["status"] not in ("merged", "done", "skipped") for k in self._after(key)):
                return  # a person's gate, or a deployment after the review: _settle ends the run once they are done
            red = int(s["tests"].get("failed") or 0)
            if red:  # done, but not green: said as it is, the person decides
                self._end("done", f"Run ended: the review says {summary[:20] or 'nothing'}, but {red} test(s) still fail, left to a person")
            else:
                self._end("done", "Run complete: the review says it can be delivered" if ready_to_deliver(summary) else "Run complete")

    async def _resolve_ownership(self) -> None:
        """Once the role that writes the ownership file is merged: every role whose directories come from it gets
        them, or is skipped (this project does not need it), and the test areas say whom a failure goes back to."""
        own, s = self.team.get("ownership"), self.s
        if not own or s.get("ownership") is not None or self.lane(own["from"])["status"] != "merged":
            return
        dynamic = [k for k in self.order if self.roles[k].get("writable_from")]
        path = Path(s["run_wt"]) / own["file"]
        err = ownership_problem(path, dynamic, base=Path(s["run_wt"]))
        if err:
            s["ownership"] = {"error": err}
            await self.stop(status="failed", text=f"Run failed: the assignment file {own['file']} cannot be used: {err}")
            return
        data = self._read_json(own["file"])
        now, assigned = self.d.now(), {}
        for k in dynamic:
            globs = [g for g in (data["roles"].get(k) or []) if ok_glob(g)]
            if globs:
                self.roles[k]["writable"] = assigned[k] = globs
            else:
                self.lane(k).update(status="skipped", done_at=now)
                self.emit("skipped", f"{self.title(k)}: not needed in this project, skipped", role=k)
        areas = {str(a): r for a, r in (data.get("test_areas") or {}).items() if r in assigned}
        if areas:
            self.team["test_owners"] = [{"glob": f"tests/**/*-{a}-*", "role": r} for a, r in areas.items()]
        s["ownership"] = {"roles": assigned, "test_areas": areas}
        self.emit("ownership", f"The orchestrator assigns work as {self.title(own['from'])} divided it: " + "; ".join(
            f"{self.title(k)} {', '.join(g)}" for k, g in assigned.items()), data={"roles": assigned})

    async def gate(self, key: str, decision: str, note: str = "", delivery: Any = None, answers: Any = None,
                   risk: Any = None) -> bool:
        """A person's answer at a gate: approve (the roles after it start), send it back with what to change, or discuss
        (it answers, and changes its documents if it has to; the gate stays). *delivery*: the delivery tag as the person
        confirms them when approving the gate of the role that proposes them (fields left out keep the proposal's).
        *answers*: the person's choice for each question the role put to them (``{id: {"choice": "A", "text": ""}}``;
        a question left out takes the role's recommendation). *risk*: with a send-back, what the send-back kept from going live
        (``{what, amount}``, amount in yuan): kept on the run for the "safer" figure in the CTO view and on the sign-off sheet."""
        async with self._lock:
            lane, role = self.lane(key), self.roles.get(key) or {}
            if self.ended or role.get("gate") != "human" or lane.get("gate") != "pending":
                return False
            label = role.get("gate_label") or self.title(key)
            if decision == "discuss":
                if not note.strip() or not self.discuss_allowed(key):
                    return False
                lane["gate"] = "discussing"
                self.s.setdefault("talks", {}).setdefault(key, []).append({"who": "person", "text": note.strip(), "at": self.d.now()})
                self.emit("talk", f"A person discusses with {self.title(key)} at the {label} gate: {note}", role=key, frm="person", to=key)
                await self._start(key, "discuss", self.d.manager(), review=note.strip())
                self._settle()
                await self.save()
                return True
            if decision == "approve":
                if lane.get("overrule") and not note.strip():
                    return False  # overruling a review that still says "changes needed" takes a reason
                lane.update(gate="approved", gate_note=note or None)
                if note:
                    self.s.setdefault("gate_notes", {})[key] = note
                picked = self._answers_for(key, answers)
                if picked:
                    self.s.setdefault("answers", {})[key] = picked
                    note_text = note
                    note = (note + "; " if note else "") + "Decisions: " + "; ".join(
                        (f"{a['id']} chose {'+'.join(a['choices']) or 'nothing'}" if a.get("multi") else
                         f"{a['id']} chose {a['choice'] if a['choice'] != 'other' else 'other'}" + (" (differs from the recommendation)" if a["differs"] else ""))
                        for a in picked)
                    lane["gate_note"] = note_text or None
                if lane.pop("overrule", None):
                    lane["passed"] = True
                    last = lane["attempts"][-1] if lane["attempts"] else {}
                    self.s["overruled"] = {"role": key, "note": note, "review": str(last.get("summary") or "")}
                    self.s["verdict"] = "A person overruled the review and released"
                    self.emit("approved", f"A person overruled the review and approved {label}: {note}", role=key, frm="person", to=key)
                else:
                    self.emit("approved", f"A person approved {label}" + (f": {note}" if note else ""), role=key, frm="person", to=key)
                if role.get("delivery"):  # the person confirms the delivery tag the role proposed (or changes them)
                    self.s["delivery"] = delivery_mod.clean(delivery, self.delivery())
                    self.emit("plan", f"A person confirmed the delivery tag: {delivery_mod.label(self.s['delivery'])}", role=key,
                              data={"delivery": self.s["delivery"]})
                if role.get("plan"):  # the roles the approved proposal leaves out sit this run out
                    for k, why in (self.s.get("plan_skip") or {}).items():
                        if k in self.roles and self.lane(k)["status"] == "waiting":
                            self._sit_out(k, f"Not needed this time: {why}", f"Not needed this time (proposed by {self.title(key)}, approved by a person at the {label} gate): {why}")
                if self.s.get("gate_notes") or self.s.get("answers"):
                    await self._record_decisions()
                if role.get("remember"):  # the last gate: what the person ticked is kept for the next runs
                    await self._remember(key)
            elif not role["writable"] and lane.get("overrule") and (review_targets(note, self.team["roles"])
                                                                     or review_targets(self.overrule_review(key), self.team["roles"])):
                # the review still says "changes needed": one more round as it says, with what the person adds (the person's note wins)
                review = self.overrule_review(key)
                lane.update(gate=None, overrule=False)
                if note:
                    self.s["review_note"] = note
                caught = self._keep_risk(key, label, clean_risk(risk), note)
                self.emit("bounce", f"A person sent it back at the {label} gate: change once more as the review says" + (f": {note}" if note else ""), role=key,
                          frm="person", to=key, data=caught)
                await self._review_bounce(key, review, only=review_targets(note, self.team["roles"]) or None)
            elif not role["writable"]:  # a review gate: the person sends work back to the members the note names
                targets = review_targets(note, self.team["roles"])
                if not targets:
                    return False  # a send-back has to say to whom (Send back: Web #2 ...)
                lane.update(gate=None, passed=False)
                self.s["human_review"] = note
                caught = self._keep_risk(key, label, clean_risk(risk), note)
                self.emit("bounce", f"A person sent it back at the {label} gate: {note}", role=key, frm="person", to=key, data=caught)
                lane["status"] = "waiting"
                mgr = self.d.manager()
                for t in targets:
                    self.emit("bounce", f"As the person said, sent back to {self.title(t)}", role=t, frm=key, to=t)
                    await self._start(t, "review", mgr, review=HUMAN_MARK + note)
            else:
                lane["gate"] = None
                caught = self._keep_risk(key, label, clean_risk(risk), note)
                self.emit("bounce", f"A person sent back {label}: {note or 'no reason given'}", role=key, frm="person", to=key, data=caught)
                await self._start(key, "revise", self.d.manager(), review=f"The person did not approve at the gate. Their words: {note or 'no reason given'}")
            self._settle()
            await self.save()
            return True

    def _keep_risk(self, key: str, label: str, risk: dict[str, Any] | None, note: str) -> dict[str, Any] | None:
        """A send-back's held-back risk on the run (``risks``), with the gate and the moment; the event carries it too."""
        if risk is None:
            return None
        rec = {**risk, "role": key, "gate": str(label), "at": self.d.now(), "note": " ".join(note.split())[:200]}
        self.s.setdefault("risks", []).append(rec)
        return {"risk": {k: rec[k] for k in ("what", "amount", "gate")}}

    def _read_plan(self, key: str, rel: str) -> None:
        """Assignment proposal: the gated role proposed who does what this time (``{member key: one line}``, a JSON file in the run
        branch). Lines for the team's own members are kept (40 characters at most) and become their assignments on
        the board and in their tasks once a person approves the gate; anything else is ignored. No file, or a wrong
        one: the team file's assignments stand."""
        try:
            data = self._read_json(rel)
        except (OSError, ValueError):
            self.emit("plan", f"{self.title(key)} proposed no assignment ({rel}); work goes out as the team configuration says", role=key)
            return
        skip = data.get("skip") if isinstance(data, dict) else None
        drop = {k: " ".join(str(v).split())[:60] or "no reason given" for k, v in (skip.items() if isinstance(skip, dict) else [])
                if k in self.roles and self.roles[k].get("optional") and self.lane(k)["status"] == "waiting"}
        plan = {k: " ".join(str(v).split())[:40] for k, v in (data.items() if isinstance(data, dict) else [])
                if k in self.roles and k != key and k not in drop and isinstance(v, str) and v.strip()}
        self.s["plan"], self.s["plan_skip"] = plan, drop
        if plan or drop:
            self.emit("plan", f"{self.title(key)} proposed the assignment: " + "; ".join(f"{self.title(k)} · {v}" for k, v in plan.items())
                      + ("; not needed this time: " + ", ".join(f"{self.title(k)} ({v})" for k, v in drop.items()) if drop else ""),
                      role=key, data={"plan": plan, "skip": drop})

    def _read_delivery(self, key: str, rel: str) -> None:
        """Delivery tag: the gated role's proposal (``{name, kind, size, line, why}``, a JSON file in the run branch), shown at
        its gate for the person to confirm. No file, or a wrong one: the team file's defaults stand."""
        try:
            data = self._read_json(rel)
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            self.emit("plan", f"{self.title(key)} proposed no delivery tag ({rel}); using the team configuration: {delivery_mod.label(self.delivery())}", role=key)
            return
        self.s["delivery_proposed"] = delivery_mod.clean(data, self._delivery_defaults())
        self.emit("plan", f"{self.title(key)} proposed the delivery tag: {delivery_mod.label(self.s['delivery_proposed'])}", role=key,
                  data={"delivery": self.s["delivery_proposed"]})

    def _read_questions(self, key: str, rel: str) -> None:
        """Questions for a person: the gated role's questions for the person (``{"questions": [{id, q, options: [{key, text}], recommend,
        why}]}``, a JSON file in the run branch), each answered at its gate by picking an option (or writing another).
        No file, or a wrong one: none, the person writes what they decide in the note."""
        try:
            data = self._read_json(rel)
        except (OSError, ValueError):
            data = None
        rows = data.get("questions") if isinstance(data, dict) else data
        out: list[dict[str, Any]] = []
        for i, q in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(q, dict) or not str(q.get("q") or "").strip():
                continue
            multi = q.get("multi") is True  # tick any number of the options, none included
            cap = MULTI_OPTIONS if multi else 4
            opts = [{"key": str(o.get("key") or "").strip()[:2] or "ABCDEFGHIJ"[j], "text": " ".join(str(o.get("text") or "").split())[:200]}
                    for j, o in enumerate(q.get("options") if isinstance(q.get("options"), list) else []) if isinstance(o, dict) and j < cap]
            opts = [o for o in opts if o["text"]]
            if multi:  # a tick names its option by key, so two options never share one
                used: set[str] = set()
                for j, o in enumerate(opts):
                    if o["key"] in used:
                        o["key"] = "ABCDEFGHIJ"[j]
                    used.add(o["key"])
            if len(opts) < (1 if multi else 2):
                continue
            keys = [o["key"] for o in opts]
            rec = "" if multi else str(q.get("recommend") or "").strip()[:2]
            out.append({"id": " ".join(str(q.get("id") or i + 1).split())[:8], "q": " ".join(str(q["q"]).split())[:160],
                        "options": opts, "recommend": rec if rec in keys else "", "why": " ".join(str(q.get("why") or "").split())[:200],
                        "multi": multi})
            if len(out) >= 10:
                break
        self.s.setdefault("questions", {})[key] = out
        if out:
            self.emit("plan", f"{self.title(key)} listed {len(out)} questions for a person to decide", role=key, data={"questions": len(out)})

    def _answers_for(self, key: str, answers: Any) -> list[dict[str, Any]]:
        """The person's choices for the questions *key* put to them; one left out (or not one of its options) takes the
        recommendation, else the first option. ``other`` with words is the person's own answer."""
        given = answers if isinstance(answers, dict) else {}
        out = []
        for q in (self.s.get("questions") or {}).get(key) or []:
            a = given.get(q["id"]) if isinstance(given.get(q["id"]), dict) else {}
            keys = {o["key"]: o["text"] for o in q["options"]}
            if q.get("multi"):  # ticked options, in the order the role listed them; one left out is not ticked
                ticked = a.get("choices") if isinstance(a.get("choices"), list) else []
                picked = [k for k in keys if k in {str(t) for t in ticked}]
                out.append({"id": q["id"], "q": q["q"], "multi": True, "choice": "", "option": "", "text": "",
                            "choices": picked, "options": [keys[k] for k in picked], "recommend": "", "differs": False})
                continue
            choice, text = str(a.get("choice") or ""), " ".join(str(a.get("text") or "").split())[:300]
            if choice == "other" and not text:
                choice = ""
            if choice != "other" and choice not in keys:
                choice = q["recommend"] or q["options"][0]["key"]
            out.append({"id": q["id"], "q": q["q"], "choice": choice, "option": keys.get(choice, ""), "text": text,
                        "recommend": q["recommend"], "differs": bool(q["recommend"]) and choice != q["recommend"]})
        return out

    def discuss_allowed(self, key: str) -> bool:
        """Discussion at this role's gate: the team allows it, and the rounds for this gate are not used up."""
        d = self.team.get("defaults", {})
        if not d.get("gate_discuss"):
            return False
        said = sum(t["who"] == "person" for t in (self.s.get("talks") or {}).get(key) or [])
        return said < int(d.get("max_discuss_rounds", 5) or 5)

    def _discussed(self, key: str, att: dict[str, Any], failed: str = "", changed: bool = False) -> None:
        """The role answered the person (or could not): the answer is kept for the gate card, the gate is open again."""
        lane, role = self.lane(key), self.roles[key]
        label = role.get("gate_label") or self.title(key)
        said = (att.get("reply") or "").strip()  # its answer, without the DONE: line (that is the summary)
        reply = "\n".join(ln for ln in said.splitlines() if not ln.strip().startswith("DONE:")).strip() or att.get("summary") or ""
        text = f"(No answer this round: {failed})" if failed else (reply[:TALK_KEEP] or "(No answer written)")
        self.s.setdefault("talks", {}).setdefault(key, []).append(
            {"who": "agent", "text": text, "summary": att.get("summary") or "", "at": self.d.now(), "changed": changed})
        lane["gate"] = "pending"
        self.emit("talk", f"{self.title(key)}" + (f" gave no answer: {failed}" if failed else f" answered: {att.get('summary') or text[:80]}"),
                  role=key, frm=key, to="person")
        self.emit("gate", f"Waiting for approval: {label} (after the discussion)", role=key, frm=key, to="person")

    async def _record_decisions(self) -> None:
        """What people said and decided at the gates so far, as a document in the run branch: the roles after them read
        it with the rest of the documents (their tasks say it too), and it stays with the delivered code."""
        lines = ["# Decisions made by people at the gates", "", "Recorded by the app: the notes and the item-by-item decisions the owner made when approving each gate. This file is authoritative.", ""]
        notes, answers = self.s.get("gate_notes") or {}, self.s.get("answers") or {}
        for k in self.order:
            if k not in notes and k not in answers:
                continue
            lines += [f"## {self.roles[k].get('gate_label') or self.title(k)} gate ({self.title(k)})", ""]
            if notes.get(k):
                lines += ["Note: " + notes[k].strip(), ""]
            for a in answers.get(k) or []:
                if a.get("multi"):
                    pick = "; ".join(f"{c}. {t}" for c, t in zip(a["choices"], a["options"])) or "none chosen"
                    lines.append(f"- Decision {a['id']} \"{a['q']}\" (multiple choice): {pick}")
                    continue
                pick = f"Other: {a['text']}" if a["choice"] == "other" else f"{a['choice']}. {a['option']}" + (f" (added: {a['text']})" if a["text"] else "")
                lines.append(f"- Decision {a['id']} \"{a['q']}\": {pick}" + (" (differs from the recommendation)" if a["differs"] else ""))
            lines.append("")
        run_wt = Path(self.s["run_wt"])
        try:  # a role may have committed a link here: it is replaced by the file, and its target is left alone
            await asyncio.to_thread(safefs.write_text, self.files_base(), run_wt / DECISIONS_FILE, "\n".join(lines).rstrip() + "\n")
            await gitwork.git(run_wt, "add", "--", DECISIONS_FILE)
            await gitwork.git(run_wt, "commit", "-q", "-m", "[run] Decisions made by people at the gates", "--", DECISIONS_FILE, ok=(0, 1))
            self._head = None
        except Exception as exc:  # noqa: BLE001  (the tasks say the same: the run goes on without the file)
            self.d.log.info("agent-rd-team: %s cannot write %s: %s", self.rid, DECISIONS_FILE, exc)

    async def _remember(self, key: str) -> None:
        """Lessons: the options the person ticked at *key*'s gate are written, word for word, to the lessons file (what a
        later run reads), and a record of it goes into the run branch. Nothing ticked: nothing is written. A file that
        cannot be read is left alone: the person is told, and the run goes on."""
        picked = [t for a in (self.s.get("answers") or {}).get(key) or [] if a.get("multi") for t in a["options"]]
        path = self.s.get("lessons_file")
        added: list[dict[str, Any]] = []
        dup = 0
        problem = ""
        if picked and path:
            try:
                added, dup = lessons_mod.add(path, picked, f"{self.rid} · {self.s.get('title') or ''}".strip(" ·"),
                                             time.strftime("%Y-%m-%d", time.localtime(self.d.now())))
            except (lessons_mod.Unreadable, OSError) as exc:
                problem = f"The lessons file cannot be read or written, so nothing was kept this time: {exc}"
        self.s["lessons_kept"] = {"picked": len(picked), "added": len(added), "dup": dup, "problem": problem}
        if problem:
            self.emit("lessons", problem, role=key)
        elif picked:
            self.emit("lessons", f"Kept {len(added)} lessons" + (f", {dup} already in the file" if dup else ""), role=key,
                      data={"added": len(added), "dup": dup})
        lines = ["# Lessons", "", "Recorded by the app: the lessons the owner ticked at the last gate, written word for word to the lessons file; later runs read them.", ""]
        lines += ([f"- {c['id']}: {c['text']}" for c in added] or ["- No new lessons were kept this time."])
        if dup:
            lines.append(f"- {dup} more were already in the file and were not written again.")
        if problem:
            lines.append(f"- {problem}")
        run_wt = Path(self.s["run_wt"])
        try:  # as the decisions file: never through a link
            await asyncio.to_thread(safefs.write_text, self.files_base(), run_wt / KNOWLEDGE_FILE, "\n".join(lines) + "\n")
            await gitwork.git(run_wt, "add", "--", KNOWLEDGE_FILE)
            await gitwork.git(run_wt, "commit", "-q", "-m", "[run] Lessons", "--", KNOWLEDGE_FILE, ok=(0, 1))
            self._head = None
        except Exception as exc:  # noqa: BLE001  (the lessons are already kept: the record is a courtesy)
            self.d.log.info("agent-rd-team: %s cannot write %s: %s", self.rid, KNOWLEDGE_FILE, exc)

    def _delivery_defaults(self) -> dict[str, Any]:
        return delivery_mod.defaults(self.team, self.s.get("title") or "", on_source=bool(self.s.get("source")),
                                     team_dir=APP_ROOT / "team")

    def delivery(self) -> dict[str, Any]:
        """The run's delivery tag: as a person confirmed them, else as proposed, else the team file's defaults."""
        got = self.s.get("delivery") or self.s.get("delivery_proposed")
        return delivery_mod.clean(got, self._delivery_defaults()) if isinstance(got, dict) else self._delivery_defaults()

    def issue(self) -> dict[str, Any]:
        """The run's Issue: the requirement as the organisation tracks it — its number, requirement or defect, who raised it and
        when. A run's record may carry its own (``issue``: an imported run brings its reporter); else they follow from
        its id and its delivery tag."""
        got = self.s.get("issue") if isinstance(self.s.get("issue"), dict) else {}
        d = self.delivery()
        return {"id": str(got.get("id") or delivery_mod.issue_id(self.rid)),
                # protocol token: kept in Chinese (UI type of the Issue kind)
                "kind": str(delivery_mod.issue_kind(got.get("kind") or delivery_mod.issue_kind_of(d))),
                "reporter": str(got.get("reporter") or delivery_mod.REPORTERS[d["line"]]),
                "created_at": float(got.get("created_at") or self.s.get("started_at") or 0)}

    def pr(self) -> dict[str, Any] | None:
        """The run's pull request: its run branch into main. Open once the run delivered (finished, and deployed where its
        team deploys); merged when a person signs it off (sign-off) and main moved here; ``signed`` when they signed but it
        was not merged on this computer (an imported run: its repository is on the other one). None before it delivered."""
        s = self.s
        sig = s.get("signoff") if isinstance(s.get("signoff"), dict) else None
        if not sig and (not self.ended or s["status"] != "done" or self.sign_block()):
            return None
        lanes = [self.lane(k) for k in self.order]
        t = s["tests"]
        return {"number": delivery_mod.pr_number(self.rid), "head": str(s.get("branch") or f"team/{self.rid}/run"), "base": "main",
                "state": ("merged" if sig.get("merged") else "signed") if sig else "open", "opened_at": float(s.get("ended_at") or 0),
                "merged_at": float(sig["at"]) if sig else None, "merged_by": str(sig.get("by") or "") if sig else None,
                "sha": str(sig.get("merged") or "") if sig else "",
                "files": sum(int(ln.get("file_count") or len(ln.get("files") or [])) for ln in lanes),
                "added": sum(int((ln.get("lines") or {}).get("added") or 0) for ln in lanes),
                "removed": sum(int((ln.get("lines") or {}).get("removed") or 0) for ln in lanes),
                "checks": f"{t['passed']}/{t['total']}", "review": str(s.get("verdict") or "")}

    async def merge_pr(self) -> str:
        """Sign-off merge of the PR: the run branch goes into main of the run's repository (a fast-forward: main has not moved
        since the run branched off). Returns main's new commit, or "" when there is no repository here (a run imported
        from another computer) or main cannot move."""
        repo = Path(self.s["repo"])
        if not (repo / ".git").exists():
            return ""
        try:
            if (await gitwork.git(repo, "merge", "--ff-only", "-q", self.s["branch"], ok=None))[0] != 0:
                return ""
            return await gitwork.short_head(repo)
        except Exception:  # noqa: BLE001 - the signature stands; the PR then says it was not merged here
            self.d.log.warning("agent-rd-team: %s cannot merge its PR into main", self.rid, exc_info=True)
            return ""

    def overrule_review(self, key: str) -> str:
        """The review a person is deciding over at its gate (it still says "changes needed" with its rounds used up), else ""."""
        lane = self.lane(key)
        return str(lane["attempts"][-1].get("reply") or "") if lane.get("overrule") and lane["attempts"] else ""

    def leave_out_unhired(self, members: set[str] | None) -> list[str]:
        """On Crew: an optional role whose Crew member is not on the team's Agents page (*members*) when the run is handed
        over sits it out, like a post the company has not filled. *members* None (Crew not read) leaves everyone in;
        the other roles boot the template of their member's name when the member is not there (sessions.py)."""
        if members is None:
            return []
        out = [k for k in self.order if self.roles[k].get("optional") and self.roles[k].get("member")
               and self.roles[k]["member"] not in members and self.lane(k)["status"] == "waiting"]
        for k in out:
            self._sit_out(k, "not on Crew", f"The Crew Agents page does not have {self.roles[k]['member']} (not on Crew); it sits this run out")
        return out

    def _member_missing(self, key: str) -> str | None:
        """The Crew member a required role runs as, when the team's Agents page does not have it: the role holds (its
        session would boot the template of that name instead, and nobody would know). None while the members are not
        read; an optional role is ``leave_out_unhired``'s, decided when the run is handed over."""
        role = self.roles[key]
        member = role.get("member")
        if not member or role.get("optional") or self.d.members is None:
            return None
        names = self.d.members(self.team.get("workspace"))
        return member if names is not None and member not in names else None

    def _sit_out(self, key: str, summary: str, why: str) -> None:
        """*key* takes no part in this run: skipped (a dependency that is done), and the checks only it owns are not run."""
        self.lane(key).update(status="skipped", done_at=self.d.now(), summary=summary)
        globs = [str(o["glob"]) for o in self.team.get("test_owners", []) if o.get("role") == key]
        self.emit("skipped", f"{self.title(key)}: {why}" + (f"; the checks it owns ({', '.join(globs)}) are not run this time" if globs else ""), role=key)

    def _tested_team(self) -> dict[str, Any]:
        """The team as the test run sees it: the test files owned by a role that sits this run out are left out."""
        out = [k for k in self.order if self.lane(k)["status"] == "skipped"]
        return {**self.team, "skip_owners": out} if out else self.team

    def sign_block(self) -> str:
        """Why this run cannot be signed off ("" when it can): sign-off is a person taking responsibility for what the
        team delivered, so a run that failed, was stopped, or has a deployment that never went out has nothing to sign."""
        s = self.s
        if not self.ended:
            return "A run can be signed off only after it has ended"
        if s["status"] == "failed":
            return "The run failed and delivered nothing, so it cannot be signed off (the failed roles can be retried)"
        if s["status"] == "stopped":
            return "The run was stopped and delivered nothing, so it cannot be signed off"
        deployers = [k for k in self.order if self.roles[k].get("deploy") and self.lane(k)["status"] != "skipped"]
        if deployers and not any(self.lane(k).get("deployed") for k in deployers):
            red = int(s["tests"].get("failed") or 0)
            return "Not deployed, so it cannot be signed off" + (f" ({red} test(s) still fail)" if red else "")
        return ""

    def _planner(self) -> str:
        return next((self.title(k) for k in self.order if self.roles[k].get("plan")), "upstream")

    def assignment(self, key: str) -> str:
        """What this member is assigned this run: the approved proposal's line, else the team file's."""
        role = self.roles[key]
        return str((self.s.get("plan") or {}).get(key) or role.get("assignment") or role.get("mission") or "")

    # The task builders from here to the end of the class (_revise_task ... _conflict_task, _writable, _tag) write the agent-facing
    # prompt layer, in English. The agents' replies (DONE:, Send back:, changes needed, F-n, AC-n) are parsed.
    def _revise_task(self, key: str, n: int, why: str, caught_up: bool) -> str:
        lane = self.lane(key)
        lines = [self._tag(key, n), "", f"You are the \"{self.title(key)}\" on a development team. Your output from the last round needs changes:", "",
                 why.strip()[:REVIEW_KEEP]]
        if caught_up:
            lines += ["", "The app has fast-forwarded your branch to the latest commit of the run branch."]
        lines += ["", f"Work in your working directory {lane['worktree']} (branch {lane['branch']}). You may change only: {self._writable(key)}."]
        return "\n".join(lines + self._closing(key))

    async def _review_bounce(self, key: str, review: str, only: list[str] | None = None) -> list[str]:
        """A "changes needed" review goes back to the roles it names (or *only*, those a person named); the reviewer looks again
        once their fixes are in."""
        targets = [k for k in (only or review_targets(review, self.team["roles"])) if self.lane(k).get("worktree")]
        if not targets:
            return []
        self.s["review_rounds"] = rnd = int(self.s.get("review_rounds") or 0) + 1
        self.lane(key)["status"] = "waiting"
        mgr = self.d.manager()
        for t in targets:
            self.emit("bounce", f"The review asks for changes, sent back to {self.title(t)} (review round {rnd})", role=t, frm=key, to=t,
                      data={"review_round": rnd})
            await self._start(t, "review", mgr, review=review)
        return targets

    def _discuss_task(self, key: str, n: int, said: str, caught_up: bool) -> str:
        lane, role = self.lane(key), self.roles[key]
        label = role.get("gate_label") or self.title(key)
        lines = [self._tag(key, n), "", f"You are the \"{self.title(key)}\" on a development team. Your output is stopped at the \"{label}\" gate, "
                 "waiting for the owner's approval, and the owner wants to discuss it with you first:",
                 "", said.strip()[:REVIEW_KEEP], "",
                 "Answer the owner first: be clear and brief, and give your evidence where you have it (a file, a standard's ID). "
                 "The owner has not approved yet, so do not start any other role's work."]
        if role["writable"]:
            if caught_up:
                lines += ["", "The app has fast-forwarded your branch to the latest commit of the run branch."]
            lines += ["", f"Change files only if the discussion changes your output: work in your working directory {lane['worktree']} "
                      f"(branch {lane['branch']}); you may change only: {self._writable(key)}. If what a person has to decide has changed, "
                      "update the questions file too. If you are only answering, change no files.",
                      "", "When you are done:", f"1. If you changed files, `git add` and commit to {lane['branch']}; start the commit message with `[{key}]`. "
                      "If you changed nothing, do not commit.",
                      "2. Write `DONE: ` and a one-sentence summary on the first line of your last reply, and your answer to the owner below it.",
                      "3. Do not push, do not touch other branches, do not change git config."]
        else:
            lines += ["", "You are read-only: change no files and commit nothing.", "",
                      "Write `DONE: ` and a one-sentence summary on the first line of your last reply, and your answer to the owner below it."]
        return "\n".join(lines)

    def _review_task(self, key: str, n: int, review: str, caught_up: bool) -> str:
        s, lane, title = self.s, self.lane(key), self.title(key)
        mark = human_mark_of(review)
        if mark:
            lines = [self._tag(key, n), "", f"You are the \"{title}\" on a development team. All checks passed and the independent review let it through, "
                     f"but the owner sent it back at the gate. The owner's words follow: the parts that send it back to you ({title}) are yours to change; "
                     "just glance at the rest.", "", "---", review[len(mark):].strip()[:REVIEW_KEEP], "---"]
            if caught_up:
                lines += ["", "The app has fast-forwarded your branch to the latest commit of the run branch: the other roles' code is in your working directory now."]
            lines += ["", f"Work in your working directory {lane['worktree']} (branch {lane['branch']}) and change only what needs changing. "
                      f"You may change only: {self._writable(key)}. When you are done, run `node tests/enterprise/_run.cjs` yourself "
                      "and confirm the checks are still all green."]
            return "\n".join(lines + self._closing(key))
        lines = [self._tag(key, n), "", f"You are the \"{title}\" on a development team. All checks passed, but the independent review, after reading every change, "
                 f"said \"changes needed\" (review round {s.get('review_rounds') or 1}). The review's own words follow: fix the items that send it back "
                 f"to you ({title}); glance at the ones that name others, you need not change them.", "", "---", review.strip()[:REVIEW_KEEP], "---"]
        if s.get("review_note"):
            lines += ["", "The owner has already decided what the review left to a person; follow this (where it conflicts with the review, this wins):", "",
                      s["review_note"]]
        if caught_up:
            lines += ["", "The app has fast-forwarded your branch to the latest commit of the run branch: the other roles' code is in your working directory now."]
        lines += ["", f"Work in your working directory {lane['worktree']} (branch {lane['branch']}). You may change only: {self._writable(key)}; "
                  "other directories are not yours: you may read them, not change them. When you are done, run `node tests/enterprise/_run.cjs` "
                  "yourself and confirm the checks are still all green.",
                  "If you think an item should not be changed, or cannot be, do not force it: say why in your summary and leave it to the person."]
        return "\n".join(lines + self._closing(key))

    def _settle(self) -> None:
        """End a run nothing can move any more; else name what it is doing."""
        lanes = [self.lane(k) for k in self.order]
        busy = self.s["needs_test"] or any(lane["status"] in ACTIVE for lane in lanes)
        gating = any(lane.get("gate") == "pending" for lane in lanes)
        if not busy and not gating and not any(self.lane(k)["status"] == "waiting" and self._ready(k) for k in self.order):
            failed = [self.title(k) for k in self.order if self.lane(k)["status"] == "failed"]
            if failed:
                self._end("failed", f"Run failed: {', '.join(failed)} did not finish, so the roles after it cannot start")
                return
            if all(lane["status"] in ("merged", "done", "skipped") for lane in lanes):
                dk = next((k for k in self.order if self.lane(k).get("deployed")), None)
                url = self.lane(dk)["deployed"]["url"] if dk else None
                parts = [p for p in (self.s.get("verdict"), f"deployed locally at {url}" if url else None) if p]
                self._end("done", "Run complete" + (f": {', '.join(parts)}" if parts else ""))
                return
            held = [k for k in self.order if self.lane(k)["status"] == "waiting" and self.roles[k].get("deploy")]
            red = int(self.s["tests"].get("failed") or 0)
            if held and red:
                self._end("done", f"Run ended: {self.s.get('verdict') or 'the review gave no verdict'}, but {red} test(s) still fail, "
                                  f"not deployed, left to a person")
                return
        if gating and not busy:
            self.s["status"] = "gating"
        elif any(self.lane(k)["status"] in ACTIVE and not self.roles[k]["writable"]
                 and self.lane(k)["attempts"][-1]["kind"] != "discuss" for k in self.order if self.lane(k)["attempts"]):
            self.s["status"] = "reviewing"
        elif any(lane["status"] in ACTIVE and lane["attempts"][-1]["kind"] not in ("work", "discuss") for lane in lanes if lane["attempts"]):
            self.s["status"] = "fixing"
        else:
            self.s["status"] = "running"

    def _end(self, status: str, text: str) -> None:
        if not self.ended:
            self.s.update(status=status, ended_at=self.d.now())
            self.emit("run", text)

    def _fail_lane(self, key: str, why: str, *, keep_merged: bool = False) -> None:
        lane, now = self.lane(key), self.d.now()
        why = " ".join(str(why).split())[:200]
        if lane["attempts"]:
            att = lane["attempts"][-1]
            att["error"], att["ended"] = why, att.get("ended") or now
        lane.update(status="merged" if keep_merged else "failed", done_at=now)
        text = f"{self.title(key)}, round {lane['attempt']}, did not get it fixed: {why}" if keep_merged else f"{self.title(key)} failed: {why}"
        self.emit("failed", text, role=key)

    async def stop(self, *, status: str = "stopped", text: str = "Run stopped") -> bool:
        """Cancel every live agent of the run; it ends as *status*."""
        if self.ended:
            return False
        now, mgr, ids = self.d.now(), self.d.manager(), []
        for key in self.order:
            lane = self.lane(key)
            if lane["status"] not in ACTIVE:
                continue
            if lane["attempts"]:
                att = lane["attempts"][-1]
                if att.get("agent") and not att.get("ended"):
                    ids.append(att["agent"])
                att["error"], att["ended"] = att.get("error") or "The run was stopped", att.get("ended") or now
            lane.update(status="failed", done_at=now)
        self._end(status, text)
        await self.save()  # the end is on disk before anything is cancelled
        if mgr is not None:
            await asyncio.gather(*(cancel(mgr, aid) for aid in ids))
            await cancel_parent(mgr, self.parent)
        return True

    async def _credits(self, att: dict[str, Any]) -> float | None:
        """This attempt's credits: the turn stats Kiro Crew put on the session's replies."""
        mgr = self.d.manager()
        val = mgr.credits_of(att["agent"]) if mgr is not None and att.get("agent") else None
        return round(float(val), 3) if val is not None else None

    # --- what each agent is told ------------------------------------------------------------------------------- #

    def _tag(self, key: str, n: int) -> str:
        lane = self.lane(key)
        head = f"{TAG_PREFIX}run={self.rid} role={key} branch={lane['branch']} worktree={lane['worktree']}"
        return head + ("]" if n == 1 else f" attempt={n}]")

    def _matcher(self, key: str, n: int) -> Callable[[str], bool]:
        needle, mark = f"run={self.rid} role={key} ", f" attempt={n}]"
        return lambda line: line.startswith(TAG_PREFIX) and needle in line and (
            line.endswith(mark) if n > 1 else " attempt=" not in line)

    def _inputs(self, key: str) -> list[str]:
        """Every upstream role's outputs, in team order."""
        seen, todo = set(), list(self.roles[key]["depends_on"])
        while todo:
            k = todo.pop()
            if k not in seen:
                seen.add(k)
                todo.extend(self.roles[k]["depends_on"])
        return list(dict.fromkeys(p for k in self.order if k in seen for p in self.roles[k]["outputs"]))

    def _writable(self, key: str) -> str:
        return ", ".join(f"`{g}`" for g in self.roles[key]["writable"]) or "none (read-only: change no files)"

    def _work_task(self, key: str, n: int = 1) -> str:
        s, lane, role = self.s, self.lane(key), self.roles[key]
        brief = role.get("brief", "")
        if (s.get("plan") or {}).get(key):  # the split a person approved at the gate
            brief = f"Your assignment this run (the split {self._planner()} proposed and a person approved at the gate): {s['plan'][key]}.\n\n" + brief
        if not role["writable"] and s.get("base"):
            brief += f" (The requirement commit is {s['base'][:12]}; `git diff {s['base'][:12]} HEAD` is the whole change.)"
            t = s.get("tests") or {}
            if t.get("total"):
                red = [c["name"] for c in t.get("cases", []) if c.get("status") == "fail"]
                brief += (f" The tests the app just ran: {t.get('passed')}/{t.get('total')} passed" +
                          (f"; failing: {'; '.join(red[:8])}. Count the failing tests in your verdict." if red else ", all green."))
        values = {"run": self.rid, "role": key, "title": role["title"], "branch": lane["branch"],
                  "worktree": lane["worktree"], "writable": self._writable(key), "brief": brief,
                  "inputs": ", ".join(f"`{p}`" for p in self._inputs(key)) or "none", "repo": s["repo"],
                  "standards": standards_mod.task_lines(s.get("standards") or [], (self.team.get("knowledge") or {}).get("source") or "",
                                                        s.get("knowledge_source_id") or ""),
                  "lessons": lessons_mod.task_lines(s.get("lessons_in") or [])}
        text = s["task_template"].format_map(_Keep(values))
        notes = s.get("gate_notes") or {}
        if notes:  # what a person said when approving an earlier stage holds for everyone after it
            text += "\n\nWhat the owner said when approving earlier gates (this holds):\n" + "\n".join(
                f"- {self.roles[k].get('gate_label') or self.title(k)}: {v}" for k, v in notes.items() if k in self.roles)
        answers = s.get("answers") or {}
        if answers:  # …and what they decided, question by question
            text += f"\n\nWhat the owner decided at the gates, question by question (this holds; also recorded in `{DECISIONS_FILE}` on the run branch):\n" + "\n".join(
                f"- {self.roles[k].get('gate_label') or self.title(k)} · decision {a['id']} \"{a['q']}\": "
                + ("; ".join(a["options"]) or "none picked" if a.get("multi") else
                   f"other: {a['text']}" if a["choice"] == "other" else f"{a['choice']} ({a['option']})" + (f", added: {a['text']}" if a["text"] else ""))
                for k, rows in answers.items() if k in self.roles for a in rows)
        out = [k for k in self.order if k != key and self.lane(k)["status"] == "skipped" and self.lane(k).get("summary")]
        if out:  # an optional member that sits this run out: nobody writes its part or plans work for it
            text += ("\n\nMembers sitting this run out: " + "; ".join(f"{self.title(k)} ({self.lane(k)['summary']})" for k in out)
                     + ". Their parts stay as in the template: do not write them and do not assign work to them.")
        if not role["writable"]:
            text = "\n".join("1. You are read-only: change no files and commit nothing." if "git add" in ln else ln for ln in text.splitlines())
        tag = self._tag(key, n)
        prev = self.lane(key)["attempts"][-1] if n > 1 and self.lane(key)["attempts"] else {}
        if n > 1 and not role["writable"] and changes_needed(prev.get("summary")) and s.get("review_rounds"):
            text += (f"\n\nThis is review round {int(s['review_rounds']) + 1}. The last review said \"changes needed\"; the roles it named have changed their work "
                     "as it said and merged again; the test results are on the test wall. First go through the last review's issue numbers (F-1, F-2, ...) "
                     "one by one and check each is fixed (for one that was not, see whether the reason given in the commit message or the summary holds); "
                     "keep the numbers unchanged; then check whether this round's new changes introduced new problems. The last review:\n\n---\n"
                     + (prev.get("reply") or prev.get("summary") or "").strip()[:REVIEW_KEEP] + "\n---")
            if s.get("review_note"):
                text += f"\n\nSince the last round the owner has decided what the review left to a person (this holds; it is not an issue):\n\n{s['review_note']}"
        elif n > 1 and not role["writable"] and s.get("human_review"):
            text += ("\n\nLast round you let it through, but the owner sent it back at the gate. The owner's words:\n\n---\n" + s["human_review"].strip()[:REVIEW_KEEP] +
                     "\n---\n\nThe members concerned have changed their work as said and merged again. First check that this is fixed, then check whether "
                     "the new changes introduced new problems; keep the last round's issue numbers unchanged.")
        elif n > 1:  # a retry: say what happened to the round before
            text += (f"\n\nThis is attempt {n}: the last one did not finish ({prev.get('error') or 'no result'}). There may be half-finished work from last time "
                     "in your working directory: run `git status` and `git log` first, and carry on from whatever is usable.")
        return text if first_line(text) == tag else f"{tag}\n\n{text}"

    def _closing(self, key: str) -> list[str]:
        lane = self.lane(key)
        return ["", "When you are done:", f"1. In {lane['worktree']}, `git add` the files you changed and commit to {lane['branch']}; start the commit message with `[{key}]`.",
                "2. Write `DONE: ` and a one-sentence summary on the first line of your last reply.", "3. Do not push, do not touch other branches, do not change git config."]

    def _fix_task(self, key: str, n: int, failing: list[dict[str, Any]], caught_up: bool = False, said: str = "") -> str:
        s, lane = self.s, self.lane(key)
        files = " ".join(sorted({c["file"] for c in failing}))
        if said:  # the test writer: the implementers say these tests are wrong themselves
            lines = [self._tag(key, n), "", f"You are the \"{self.title(key)}\" on a development team, and you wrote these tests. The app ran the tests on "
                     f"the run branch `{s['branch']}` and the ones below failed; the roles that implement cannot make them pass, and this is what they say:",
                     said, "", "Failing tests:"]
            lines += [f"- {c['name']} ({c['file']}): {c.get('message') or 'failed'}" for c in failing[:15]]
            lines += ["", "Check them against the requirement and the contract. If a test is wrong (for example several cases share one server, an earlier "
                      "order changed the stock, or an assertion disagrees with the contract), change the test. If the test is right, do not change it, "
                      "and say in your reply what is wrong in the implementation."]
            if caught_up:
                lines += ["", "The app has fast-forwarded your branch to the latest commit of the run branch: the implementation's code is in your working directory now."]
            lines += ["", f"Work in your working directory {lane['worktree']} (branch {lane['branch']}). You may change only: {self._writable(key)}.",
                      f"You can run `node --test {files}` yourself to see the result."]
            return "\n".join(lines + self._closing(key))
        lines = [self._tag(key, n), "", f"You are the \"{self.title(key)}\" on a development team. The app ran the tests on the run branch `{s['branch']}` "
                 f"(`{s['tests'].get('command') or 'npm test'}`), and these, which are yours, failed:"]
        lines += [f"- {c['name']} ({c['file']}): {c.get('message') or 'failed'}" for c in failing[:15]]
        if caught_up:
            lines += ["", "The app has fast-forwarded your branch to the latest commit of the run branch: the tests and the other roles' code are in your working directory now."]
        lines += ["", f"Work in your working directory {lane['worktree']} (branch {lane['branch']}) and fix them. You may change only: {self._writable(key)}; "
                  "the tests and other directories are not yours: you may read them, not change them.", f"You can run `node --test {files}` yourself to see the result."]
        return "\n".join(lines + self._closing(key))

    def _with_context(self, key: str, task: str) -> str:
        """A fix or conflict task for a fresh agent: it has not seen the role's earlier rounds, so they are summed up."""
        lane = self.lane(key)
        files = ", ".join(f["path"] for f in lane.get("files", [])[:12]) or "none yet"
        story = ["", f"Background: the earlier rounds of this role's conversation can no longer be reached, so you carry on from them. The last round's summary: "
                 f"{lane.get('summary') or 'none'}; files changed since the start: {files}. Start with `git log --oneline {lane['fork'][:12]}..HEAD` "
                 "to see what was done."]
        head, _, rest = task.partition("\n")
        return "\n".join([head, *story, rest.lstrip("\n")]) if rest else "\n".join([head, *story])

    def _conflict_task(self, key: str, n: int, conflicts: list[str]) -> str:
        s, lane = self.s, self.lane(key)
        lines = [self._tag(key, n), "", f"You are the \"{self.title(key)}\" on a development team. Merging your branch `{lane['branch']}` into the run branch "
                 f"`{s['branch']}` conflicted. Conflicting files: {', '.join(conflicts[:12])}. Other roles have changed them on the run branch.",
                 f"- Files outside your writable scope ({self._writable(key)}): you should not have changed them. Restore them to how they were when you started: "
                 f"`git checkout {lane['fork'][:12]} -- <file>`; for files that did not exist when you started, `git rm` them.",
                 f"- Files inside your writable scope: first `git checkout {s['branch']} -- <file>` to take the run branch's version, then redo your change on top of it."]
        return "\n".join(lines + self._closing(key))
