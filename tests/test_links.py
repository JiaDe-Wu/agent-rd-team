"""Nothing the backend writes, copies or removes follows a link a role session put there (safefs), and the file a
deploy reads to stop an old site is out of a session's reach (app.json's agentReadOnlyDirs).

The first five tests are the five checks the Kiro Crew maintainers named for this change (kirodotdev/KiroCrew#41059)."""

import asyncio
import json
import logging
import os
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from teamkit import ROOT, FakeManager, FakeTests, act, finish, make_deps, make_run, mod, sh

constants, gitwork, team_mod, store_mod = mod("constants"), mod("gitwork"), mod("team"), mod("store")
safefs, site_mod, service_mod, lessons_mod, setup_mod = mod("safefs"), mod("site"), mod("service"), mod("lessons"), mod("setup")

SECRET = "the contents of a file outside the run\n"


def outside(tmp_path: Path, name: str = "outside.txt") -> Path:
    """A file outside the run and the app, with contents a link must never bring in or change."""
    f = tmp_path / "elsewhere" / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(SECRET, encoding="utf-8")
    return f


def tree(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): p.read_text(encoding="utf-8") for p in sorted(root.rglob("*")) if p.is_file()}


# ---- the five checks ------------------------------------------------------------------------------------- #

def test_a_decisions_file_committed_as_a_link_leaves_its_target_unchanged(tmp_path):
    target = outside(tmp_path)

    async def go():
        run = make_run(tmp_path, FakeManager(), team=team_mod.load_team(constants.TEAM_FILE), requirement="Raffle page")
        await run.tick()
        run_wt = Path(run.s["run_wt"])
        for rel in (team_mod.DECISIONS_FILE, team_mod.KNOWLEDGE_FILE):  # as a role's merged branch would leave them
            (run_wt / rel).parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, run_wt / rel)
        sh(run_wt, "add", "-A")
        sh(run_wt, "commit", "-q", "-m", "[role] decisions and lessons as links")
        assert sh(run_wt, "ls-files", "-s", team_mod.DECISIONS_FILE).startswith("120000")  # committed as a link
        first = run.order[0]
        run.s["gate_notes"] = {first: "Keep the raffle to one entry per person."}
        await run._record_decisions()
        await run._remember(first)
        assert target.read_text(encoding="utf-8") == SECRET
        for rel, words in ((team_mod.DECISIONS_FILE, "one entry per person"), (team_mod.KNOWLEDGE_FILE, "# Lessons")):
            assert not (run_wt / rel).is_symlink() and words in (run_wt / rel).read_text(encoding="utf-8")
            assert sh(run_wt, "ls-files", "-s", rel).startswith("100644")  # the file, not the link, is in the run branch

    asyncio.run(go())


def test_a_new_run_from_a_starter_with_a_link_to_a_file_outside_the_app_does_not_carry_its_contents(tmp_path):
    target = outside(tmp_path)
    starter = tmp_path / "starter"
    (starter / "web").mkdir(parents=True)
    (starter / "README.md").write_text("# Shop\n\n## Requirement\n\n(the requirement)\n", encoding="utf-8")
    (starter / "web" / "index.html").write_text("<h1>Shop</h1>\n", encoding="utf-8")
    os.symlink(target, starter / "web" / "notes.txt")                # a file link
    os.symlink(target.parent, starter / "vendor")                   # a folder link
    os.symlink(target, starter / "package.json")                    # a link where the run reads JSON back

    async def go():
        mgr = FakeManager()
        deps = make_deps(tmp_path, mgr, FakeTests([]))
        deps.template, deps.app_root = starter, tmp_path  # the starter is a folder of this test's app folder
        state = team_mod.new_state("r1006link", "Sell gift cards", team_mod.load_team(constants.TEAM_FILE),
                                   constants.TASK_TEMPLATE_FILE.read_text(encoding="utf-8"), tmp_path / "work", starter, time.time())
        run = team_mod.TeamRun(state, deps)
        await run.tick()
        assert run.s["status"] == "running", run.events[-1]["text"]
        repo = Path(run.s["repo"])
        files = sh(repo, "ls-files").split()
        assert "web/index.html" in files and "README.md" in files
        assert not {"web/notes.txt", "vendor", "package.json"} & set(files) and not any(f.startswith("vendor/") for f in files)
        assert not any(p.is_symlink() for p in repo.rglob("*"))
        assert SECRET.strip() not in sh(repo, "log", "-p", "--all")
        assert "Sell gift cards" in (repo / "README.md").read_text(encoding="utf-8")
        assert target.read_text(encoding="utf-8") == SECRET

    asyncio.run(go())


def test_a_link_in_place_of_events_jsonl_leaves_its_target_unchanged(tmp_path):
    target = outside(tmp_path, "events.txt")

    async def go():
        run = make_run(tmp_path, FakeManager(), team=team_mod.load_team(constants.TEAM_FILE))
        await run.tick()
        folder = tmp_path / "data" / "runs" / run.rid
        (folder / "events.jsonl").unlink()
        os.symlink(target, folder / "events.jsonl")
        run.emit("run", "one more event")
        with pytest.raises(safefs.UnsafePath):
            await run.save()  # refused, not written through the link
        assert target.read_text(encoding="utf-8") == SECRET
        # run.json: a link there is replaced by the file; its target is not written either
        run_json_target = outside(tmp_path, "run.txt")
        (folder / "events.jsonl").unlink()
        (folder / "run.json").unlink()
        os.symlink(run_json_target, folder / "run.json")
        await run.save()
        assert run_json_target.read_text(encoding="utf-8") == SECRET
        assert not (folder / "run.json").is_symlink() and json.loads((folder / "run.json").read_text())["id"] == run.rid
        # a run imported again drops its events.jsonl first: a link there goes, its target stays
        (folder / "events.jsonl").unlink()
        os.symlink(target, folder / "events.jsonl")
        run.d.store.drop_events(run.rid)
        assert not os.path.lexists(folder / "events.jsonl") and target.read_text(encoding="utf-8") == SECRET

    asyncio.run(go())


@pytest.mark.parametrize("when", ["before the run sets up", "after the run set up"])
def test_a_link_in_place_of_the_wt_folder_leaves_its_target_unchanged(tmp_path, when):
    team = team_mod.load_team(constants.TEAM_FILE)
    target = tmp_path / "elsewhere" / "wt"
    for name in ["_run", *[r["key"] for r in team["roles"]]]:  # folders named like the run's worktree and every role
        (target / name).mkdir(parents=True)
        (target / name / "keep.txt").write_text(SECRET, encoding="utf-8")
    before = tree(target)

    async def go():
        mgr = FakeManager()
        run = make_run(tmp_path, mgr, team=team)
        wt = Path(run.s["repo"]).parent / "wt"
        if when == "before the run sets up":
            wt.parent.mkdir(parents=True)
        else:
            await run.tick()
            assert run.s["status"] == "running" and (wt / "_run" / ".git").exists()
            os.rename(wt, tmp_path / "moved-away")  # the run's own worktrees are moved aside
        os.symlink(target, wt)  # and a link is put in their place
        refused = []
        for _ in range(team_mod.ERRORS_TO_FAIL + 1):
            try:
                await run.tick()
            except safefs.UnsafePath as exc:  # the tick stops before git or a write reaches the link
                refused.append(str(exc))
            for a in mgr.live():  # (a session writing its own folder is the session's write, not the backend's)
                finish(a)
            if run.ended:
                break
        assert refused and all("is a link or not a folder" in r for r in refused)
        assert run.s["status"] == "failed"
        assert tree(target) == before
        assert not any((target / name / ".git").exists() for name in os.listdir(target))

    asyncio.run(go())


def test_a_site_json_a_role_rewrote_leaves_the_process_it_names_running(tmp_path):
    """The other process runs in a session of its own, as the app starts the site, in a working folder of its own; a
    site.json names it and that folder. The file a session could write (the data dir itself, where 0.12.0 kept it) is
    never read again; the one the app reads is in state/, which app.json declares read-only to every agent and
    sandboxed process (checked against a real sandbox in test_the_read_only_folders_hold_in_the_real_sandbox)."""
    folder = tmp_path / "other"
    folder.mkdir()
    other = subprocess.Popen(["sleep", "120"], cwd=folder, start_new_session=True)
    try:
        data = tmp_path / "data"
        data.mkdir()
        rec = {"pid": other.pid, "port": 1, "run": "r1006test", "cwd": str(folder.resolve()), "at": 0}
        (data / "site.json").write_text(json.dumps(rec), encoding="utf-8")

        async def go():
            svc = service_mod.Service(SimpleNamespace(data_dir=str(data), name="agent-rd-team", logger=logging.getLogger("t")),
                                      manager=FakeManager(), work_root=tmp_path / "work")
            await asyncio.to_thread(service_mod.move_state, data)
            assert svc.site.state_file == data / "state" / "site.json"
            wt = tmp_path / "work" / "runs" / "r1006test" / "wt" / "_run"
            wt.mkdir(parents=True)
            await svc.site.start("r1006test", wt)  # a deploy, or opening the site: it stops what site.json names first
            await svc.site.stop()

        asyncio.run(go())
        time.sleep(0.3)
        assert other.poll() is None, "the process site.json named was stopped"
        assert not (data / "site.json").exists()
    finally:
        os.killpg(other.pid, signal.SIGKILL)
        other.wait()


def test_the_data_folders_the_backend_reads_back_are_declared_read_only_to_agents():
    manifest = json.loads((ROOT / "app.json").read_text(encoding="utf-8"))
    assert set(manifest["agentReadOnlyDirs"]) == {service_mod.RUNS_DIR, service_mod.STATE_DIR}
    src = (ROOT / "backend" / "team" / "service.py").read_text(encoding="utf-8")
    assert 'STATE_DIR / "site.json"' in src and 'STATE_DIR / "sessions.json"' in src and "Store(self.data_dir / RUNS_DIR)" in src


@pytest.mark.skipif(not (os.environ.get("AGENT_RD_TEAM_REAL_SANDBOX") == "1" and os.environ.get("KIROCREW_HOME")
                         and (Path(os.environ.get("KIROCREW_HOME", "/nonexistent")) / "apps" / "agent-rd-team" / "data").is_dir()),
                    reason="needs AGENT_RD_TEAM_REAL_SANDBOX=1 and KIROCREW_HOME: a Kiro Crew data home with this app installed")
def test_the_read_only_folders_hold_in_the_real_sandbox():
    """With the app installed in a real Kiro Crew data home, a sandboxed process (as a role session's shell is) can
    neither write state/ (site.json) and runs/ nor remove, move or replace them; the backend itself still writes them."""
    data = Path(os.environ["KIROCREW_HOME"]) / "apps" / "agent-rd-team" / "data"
    for d in ("state", "runs"):
        (data / d).mkdir(exist_ok=True)
    script = ("cd \"$1\"; for f in state/site.json state/new.json runs/new.json; do (echo '{}' > $f) 2>/dev/null && echo WROTE $f; done; "
              "ln -sf /tmp/x state/site.json 2>/dev/null && echo LINKED; rm -rf state 2>/dev/null && echo REMOVED; "
              "mv runs runs.old 2>/dev/null && echo MOVED; echo '{}' > beside.json && echo data-dir-itself-writable; rm -f beside.json; exit 0")

    async def go():
        return await mod("sandbox")._sdk().run_sandboxed_async(
            ["/bin/sh", "-c", script, "sh", str(data)], mode="standard",
            env={"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")}, timeout=30)

    done = asyncio.run(go())
    out = done.stdout.decode() + done.stderr.decode()
    print(out)
    assert not any(w in out for w in ("WROTE", "LINKED", "REMOVED", "MOVED")), out
    assert (data / "state").is_dir() and (data / "runs").is_dir() and not (data / "runs.old").exists()
    safefs.write_text(data / "state", data / "state" / "probe.json", "{}")  # the backend, outside the sandbox, can
    safefs.unlink(data / "state", data / "state" / "probe.json")


# ---- the helper ------------------------------------------------------------------------------------------ #

def test_a_write_replaces_a_link_and_never_writes_its_target(tmp_path):
    target = outside(tmp_path)
    base = tmp_path / "base"
    base.mkdir()
    os.symlink(target, base / "f.txt")
    safefs.write_text(base, base / "f.txt", "new\n")
    assert target.read_text() == SECRET and (base / "f.txt").read_text() == "new\n" and not (base / "f.txt").is_symlink()
    assert [p.name for p in base.iterdir()] == ["f.txt"]  # no temporary file is left


def test_a_link_on_the_way_is_refused_for_every_step(tmp_path):
    target_dir = tmp_path / "elsewhere"
    target_dir.mkdir()
    (target_dir / "f.txt").write_text(SECRET)
    (target_dir / "sub").mkdir()
    (target_dir / "sub" / "g.txt").write_text(SECRET)
    base = tmp_path / "base"
    base.mkdir()
    os.symlink(target_dir, base / "link")
    before = tree(target_dir)
    steps = [lambda: safefs.write_text(base, base / "link" / "f.txt", "x"),
             lambda: safefs.append_text(base, base / "link" / "f.txt", "x"),
             lambda: safefs.create_new(base, base / "link" / "new.txt", "x"),
             lambda: safefs.read_text(base, base / "link" / "f.txt"),
             lambda: safefs.remove_tree(base, base / "link" / "sub"),
             lambda: safefs.remove_tree(base, base / "link"),
             lambda: safefs.make_dirs(base, base / "link" / "made"),
             lambda: safefs.lexists(base, base / "link" / "f.txt"),
             lambda: safefs.copy_tree(tmp_path / "base", base, base / "link" / "copy")]
    for step in steps:
        with pytest.raises(safefs.UnsafePath):
            step()
    assert tree(target_dir) == before
    for bad in (tmp_path / "f.txt", base / ".." / "f.txt", base):
        with pytest.raises(safefs.UnsafePath):
            safefs.write_text(base, bad, "x")


def test_an_append_or_a_read_through_a_link_or_a_fifo_is_refused(tmp_path):
    target = outside(tmp_path)
    base = tmp_path / "base"
    base.mkdir()
    os.symlink(target, base / "l")
    os.mkfifo(base / "fifo")
    for name in ("l", "fifo"):
        with pytest.raises(safefs.UnsafePath):
            safefs.append_text(base, base / name, "x")
        with pytest.raises(safefs.UnsafePath):
            safefs.read_text(base, base / name)
    assert target.read_text() == SECRET


def test_a_removal_takes_links_inside_as_links(tmp_path):
    target_dir = tmp_path / "elsewhere"
    target_dir.mkdir()
    (target_dir / "keep.txt").write_text(SECRET)
    base = tmp_path / "base"
    (base / "gone" / "deep").mkdir(parents=True)
    (base / "gone" / "deep" / "a.txt").write_text("a")
    os.symlink(target_dir, base / "gone" / "deep" / "to-dir")
    os.symlink(target_dir / "keep.txt", base / "gone" / "to-file")
    safefs.remove_tree(base, base / "gone")
    assert not (base / "gone").exists() and (target_dir / "keep.txt").read_text() == SECRET
    safefs.remove_tree(base, base / "gone")  # nothing there: nothing to do


def test_create_new_never_replaces_what_is_there_a_dangling_link_included(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    os.symlink(tmp_path / "nowhere.txt", base / "dangling.json")
    assert safefs.create_new(base, base / "dangling.json", "x") is False
    assert not (tmp_path / "nowhere.txt").exists()
    assert safefs.create_new(base, base / "a" / "b.json", "x") is True and (base / "a" / "b.json").read_text() == "x"
    assert safefs.create_new(base, base / "a" / "b.json", "y") is False and (base / "a" / "b.json").read_text() == "x"


def test_a_copy_keeps_file_modes_and_leaves_links_out(tmp_path):
    src = tmp_path / "src"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "run.sh").write_text("#!/bin/sh\n")
    (src / "bin" / "run.sh").chmod(0o755)
    (src / ".git").mkdir()
    (src / ".git" / "config").write_text("[core]\n")
    os.symlink(outside(tmp_path), src / "bin" / "secret")
    base = tmp_path / "work"
    assert safefs.copy_tree(src, base, base / "copy", skip=(".git",)) == 1
    assert sorted(str(p.relative_to(base / "copy")) for p in (base / "copy").rglob("*")) == ["bin", "bin/run.sh"]
    assert os.access(base / "copy" / "bin" / "run.sh", os.X_OK)


# ---- the other places of the same kind ------------------------------------------------------------------- #

def test_lessons_json_is_written_beside_itself_under_an_unguessable_name_and_never_through_a_link(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    target = outside(tmp_path)
    os.symlink(target, work / "lessons.json")
    with pytest.raises(lessons_mod.Unreadable):  # a link is not read: its values never reach a task
        lessons_mod.load(work / "lessons.json")
    with pytest.raises(lessons_mod.Unreadable):  # and a writer does not replace a file it could not read
        lessons_mod.add(work / "lessons.json", ["A lesson"], "r1", "2026-12-01")
    assert target.read_text() == SECRET
    os.unlink(work / "lessons.json")
    pid_name = work / f".lessons.json.{os.getpid()}.tmp"  # the name the 0.12.0 writer used
    os.symlink(target, pid_name)
    added, _ = lessons_mod.add(work / "lessons.json", ["A lesson"], "r1", "2026-12-01")
    assert len(added) == 1 and target.read_text() == SECRET
    assert sorted(p.name for p in work.iterdir()) == sorted(["lessons.json", pid_name.name])


def test_the_json_a_run_reads_back_from_its_worktree_is_never_read_through_a_link(tmp_path):
    async def go():
        run = make_run(tmp_path, FakeManager(), team=team_mod.load_team(constants.TEAM_FILE))
        await run.tick()
        run_wt = Path(run.s["run_wt"])
        values = tmp_path / "elsewhere" / "values.json"
        values.parent.mkdir(parents=True)
        values.write_text(json.dumps({"questions": [{"id": "1", "q": "From another file?", "options": [{"key": "A", "text": "yes"}]}],
                                      "name": "From another file"}))
        os.symlink(values, run_wt / "q.json")
        with pytest.raises(OSError):
            run._read_json("q.json")
        assert team_mod.ownership_problem(run_wt / "q.json", [], base=run_wt).startswith("Cannot read it")

    asyncio.run(go())


def test_the_setup_copies_no_link_from_the_apps_folder_and_writes_nothing_through_one(tmp_path):
    target = outside(tmp_path)
    kb = tmp_path / "app" / "knowledge"
    (kb / "data").mkdir(parents=True)
    (kb / "01-pricing.md").write_text("# Pricing\n")
    os.symlink(target, kb / "02-leak.md")
    os.symlink(target.parent, kb / "linked-dir")
    agents = tmp_path / "app" / "agents"
    agents.mkdir()
    (agents / "aidlc-a.json").write_text(json.dumps({"name": "aidlc-a", "description": "A · does a", "prompt": "p"}))
    os.symlink(target, agents / "aidlc-b.json")
    home = tmp_path / "home"
    (home / "workplace" / "knowledge").mkdir(parents=True)
    os.symlink(tmp_path / "elsewhere", home / "workplace" / "knowledge" / "larkspur")  # a session made the rules folder a link

    class Gw:
        async def knowledge_sources(self):
            return []

        async def add_knowledge_source(self, *a, **k):
            return {"id": "k1", "name": "Larkspur Outfitters"}

        async def confirm_knowledge_source(self, *a, **k):
            return {}

        async def sync_knowledge_source(self, *a, **k):
            return {}

    svc = SimpleNamespace(sessions=SimpleNamespace(gw=Gw()))
    s = setup_mod.Setup(svc, home=home, agents_dir=agents, knowledge_dir=kb, kirocrew_bin=lambda: "/usr/bin/true", app_root=tmp_path / "app")
    assert [m["name"] for m in setup_mod.member_specs(agents, tmp_path / "app")] == ["aidlc-a"]
    before = tree(tmp_path / "elsewhere")
    with pytest.raises(OSError):
        asyncio.run(s.add_knowledge())
    assert tree(tmp_path / "elsewhere") == before
    os.unlink(home / "workplace" / "knowledge" / "larkspur")
    try:
        asyncio.run(s.add_knowledge())
    except Exception:  # noqa: BLE001  (the stand-in gateway is not the point here)
        pass
    rules = home / "workplace" / "knowledge" / "larkspur"
    assert sorted(str(p.relative_to(rules)) for p in rules.rglob("*")) == ["01-pricing.md"]
