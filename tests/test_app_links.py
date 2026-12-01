"""What a run copies or reads comes only from the project its request names, or from the app's own folders and files
reached from the app folder without following a link (kirodotdev/KiroCrew#41059, the maintainers' third ask).

A role session can write the app's folder, so each test builds an app folder of its own, puts a link where a session
could, and checks that the text of the folder or file outside the app is nowhere in the run or in what the setup wrote."""

import asyncio
import json
import logging
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from teamkit import FakeManager, FakeTests, default_tests, make_deps, mod, sh

constants, team_mod, service_mod, setup_mod = mod("constants"), mod("team"), mod("service"), mod("setup")
routing, standards_mod, httpkit = mod("routing"), mod("standards"), mod("httpkit")

SECRET = "outside-the-app-7f3a"


def outside_folder(tmp_path: Path, name: str = "stuff") -> Path:
    """A folder outside the app shaped like a template, a starter, a spec pack, the rules and the members."""
    d = tmp_path / "elsewhere" / name
    for rel, text in {"README.md": f"# {SECRET}\n\n## Requirement\n\n(the requirement)\n", "index.html": SECRET,
                      "aidlc/official/a.md": SECRET, "tests/enterprise/e.test.js": f"// {SECRET}\n", "01-rules.md": f"# {SECRET}\n",
                      "x-agent.json": json.dumps({"name": "x-agent", "description": f"{SECRET} · x", "prompt": SECRET})}.items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(text, encoding="utf-8")
    return d


def outside_file(tmp_path: Path, name: str, text: str) -> Path:
    f = tmp_path / "elsewhere" / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")
    return f


def link(at: Path, target: Path) -> None:
    if at.is_dir() and not at.is_symlink():
        shutil.rmtree(at)
    elif at.is_symlink() or at.exists():
        at.unlink()
    at.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, at)


def fake_app(tmp_path: Path) -> Path:
    app = tmp_path / "app"
    shutil.copytree(constants.APP_ROOT / "team", app / "team")
    shutil.copytree(constants.TARGET_TEMPLATE, app / "demo" / "target-template")
    (app / "starters").mkdir()
    (app / "packs").mkdir()
    return app


def found(tmp_path: Path, *tops: str) -> list[str]:
    """The files under *tops* (no link followed) and the run branches' history that hold SECRET."""
    out = []
    for top in tops:
        for dirpath, _dirs, files in os.walk(tmp_path / top):
            for f in files:
                p = Path(dirpath) / f
                if not p.is_symlink() and SECRET.encode() in p.read_bytes():
                    out.append(str(p.relative_to(tmp_path)))
    for repo in (tmp_path / "work" / "runs").glob("*/repo"):
        if (repo / ".git").is_dir() and SECRET in sh(repo, "log", "-p", "--all"):
            out.append(f"{repo.relative_to(tmp_path)} history")
    return out


@pytest.fixture
def app_svc(tmp_path, monkeypatch):
    """A service that reads the app's folders from an app folder of the test's own."""
    app = fake_app(tmp_path)
    for name, value in {"APP_ROOT": app, "TEAM_DIR": app / "team", "TEAM_FILE": app / "team" / "team.json",
                        "TASK_TEMPLATE_FILE": app / "team" / "task_template.md"}.items():
        monkeypatch.setattr(service_mod, name, value)
    mgr = FakeManager()
    ctx = SimpleNamespace(name="agent-rd-team", logger=logging.getLogger("kcteam-test"), data_dir=str(tmp_path / "data"))
    svc = service_mod.Service(ctx, manager=mgr, work_root=tmp_path / "work", run_tests=default_tests(),
                              template=app / "demo" / "target-template", tick_s=60)
    svc._deps.app_root = app
    return SimpleNamespace(app=app, svc=svc, mgr=mgr)


def start(svc, *args, **kw):
    async def go():
        await svc.start()
        try:
            return await svc.create_run(*args, **kw)
        finally:
            await svc.stop()
    return asyncio.run(go())


def team_file(app: Path, name: str, **extra) -> None:
    t = json.loads((app / "team" / "team.json").read_text(encoding="utf-8"))
    t.update(extra)
    (app / "team" / name).write_text(json.dumps(t), encoding="utf-8")


# ---- the project a run copies is the one its request names -------------------------------------------- #

def test_a_team_file_that_names_a_source_is_refused_and_brings_nothing_into_a_run(tmp_path, app_svc):
    team_file(app_svc.app, "team-src.json", source=str(outside_folder(tmp_path)))
    with pytest.raises(httpkit.AppError) as err:
        start(app_svc.svc, "Sell gift cards", team_name="team-src.json")
    assert err.value.code == "bad_team" and "needs_source" in str(err.value)
    assert not app_svc.svc.runs and not found(tmp_path, "work", "data") and not app_svc.mgr.spawned
    with pytest.raises(ValueError, match="source is not read from a team file"):
        team_mod.check_team({**team_mod.load_team(constants.TEAM_FILE), "source": "/anywhere"})
    assert all(t["source"] is None for t in routing.teams())  # the start form is offered none


def test_the_project_a_run_s_request_names_is_still_taken_over(tmp_path, app_svc):
    project = tmp_path / "project"
    (project / "web").mkdir(parents=True)
    (project / "README.md").write_text("# Shop\n", encoding="utf-8")
    (project / "web" / "index.html").write_text("<h1>Shop</h1>\n", encoding="utf-8")
    rid = start(app_svc.svc, "Add gift cards", source=str(project))
    run = app_svc.svc.runs[rid]
    assert run.s["status"] == "running" and run.s["source"] == str(project)
    assert "web/index.html" in sh(Path(run.s["repo"]), "ls-files").split()


# ---- the app's folders a run copies ---------------------------------------------------------------------- #

def _layout(tmp_path: Path, app: Path, where: str) -> dict:
    """The team (and the demo template) for *where*, with a link put in place as a role session could."""
    team = team_mod.load_team(constants.TEAM_FILE)
    if where == "demo template":
        link(app / "demo" / "target-template", outside_folder(tmp_path))
    elif where == "demo/ on the way":
        outside_folder(tmp_path, "target-template")
        link(app / "demo", tmp_path / "elsewhere")
    elif where == "starter":
        link(app / "starters" / "s", outside_folder(tmp_path))
        team["starter"] = "starters/s"
    elif where == "starters/ on the way":
        outside_folder(tmp_path, "s")
        link(app / "starters", tmp_path / "elsewhere")
        team["starter"] = "starters/s"
    elif where == "spec pack":
        link(app / "packs" / "p", outside_folder(tmp_path))
        team["spec_pack"] = "packs/p"
    elif where == "packs/ on the way":
        outside_folder(tmp_path, "p")
        link(app / "packs", tmp_path / "elsewhere")
        team["spec_pack"] = "packs/p"
    elif where == "inside the app":  # the same layout with real folders: they are copied as before
        shutil.copytree(outside_folder(tmp_path), app / "starters" / "s")
        shutil.copytree(outside_folder(tmp_path, "p"), app / "packs" / "p")
        team.update(starter="starters/s", spec_pack="packs/p")
    return team


@pytest.mark.parametrize("where", ["demo template", "demo/ on the way", "starter", "starters/ on the way", "spec pack",
                                   "packs/ on the way", "inside the app"])
def test_a_run_whose_template_starter_or_spec_pack_folder_is_a_link_outside_the_app_carries_none_of_its_files(tmp_path, where):
    app = fake_app(tmp_path)
    team = _layout(tmp_path, app, where)

    async def go():
        deps = make_deps(tmp_path, FakeManager(), FakeTests([]))
        deps.template, deps.app_root = app / "demo" / "target-template", app
        state = team_mod.new_state("r1202link", "", team, "{role}", tmp_path / "work", deps.template, time.time(), app_root=app)
        run = team_mod.TeamRun(state, deps)
        await run.tick()
        return run

    run = asyncio.run(go())
    if where == "inside the app":
        assert run.s["status"] == "running" and run.s["title"] != "Untitled run"  # the demo template's README title is read too
        files = sh(Path(run.s["repo"]), "ls-files").split()
        assert {"index.html", "aidlc/official/a.md", "tests/enterprise/e.test.js"} <= set(files)
        return
    assert run.s["status"] == "failed" and "is a link or not a folder" in run.events[-1]["text"], run.events[-1]["text"]
    assert not found(tmp_path, "work", "data")


# ---- what the setup copies and writes ------------------------------------------------------------------- #

class Gw:
    async def knowledge_sources(self):
        return []

    async def add_knowledge_source(self, *a, **k):
        return {"id": "k1", "name": "Larkspur Outfitters"}

    async def confirm_knowledge_source(self, *a, **k):
        return {}

    async def sync_knowledge_source(self, *a, **k):
        return {}


@pytest.mark.parametrize("where", ["knowledge/larkspur", "knowledge/ on the way", "agents/"])
def test_the_setup_takes_nothing_from_a_rules_or_members_folder_that_is_a_link_outside_the_app(tmp_path, where):
    app = fake_app(tmp_path)
    if where == "agents/":
        shutil.copytree(constants.APP_ROOT / "knowledge" / "larkspur", app / "knowledge" / "larkspur")
        link(app / "agents", outside_folder(tmp_path))
    else:
        shutil.copytree(constants.APP_ROOT / "agents", app / "agents")
        if where == "knowledge/larkspur":
            link(app / "knowledge" / "larkspur", outside_folder(tmp_path))
        else:
            outside_folder(tmp_path, "larkspur")
            link(app / "knowledge", tmp_path / "elsewhere")
    s = setup_mod.Setup(SimpleNamespace(sessions=SimpleNamespace(gw=Gw())), home=tmp_path / "home", agents_dir=app / "agents",
                        knowledge_dir=app / "knowledge" / "larkspur", kirocrew_bin=lambda: "/usr/bin/true", app_root=app)
    kept = asyncio.run(s.add_knowledge()) if where == "agents/" else None
    with pytest.raises(httpkit.AppError) as err:
        asyncio.run(s.install_templates() if where == "agents/" else s.add_knowledge())
    assert err.value.code == ("no_members" if where == "agents/" else "no_documents")
    if where == "agents/":
        assert kept["copied"] > 0  # the rules folder inside the app is copied as before
    else:
        assert len(asyncio.run(s.install_templates())["written"]) == 14
    assert not found(tmp_path, "home")


# ---- the files a run reads into its record and its tasks ---------------------------------------------- #

@pytest.mark.parametrize("which", ["the default task template", "a team's task template"])
def test_a_task_template_that_is_a_link_outside_the_app_puts_none_of_its_text_in_the_run(tmp_path, app_svc, which):
    text = outside_file(tmp_path, "tt.md", f"{SECRET} {{role}}\n")
    if which == "the default task template":
        link(app_svc.app / "team" / "task_template.md", text)
        team = None
    else:
        link(app_svc.app / "team" / "task_template-x.md", text)
        team_file(app_svc.app, "team-tt.json", task_template="task_template-x.md")
        team = "team-tt.json"
    with pytest.raises(httpkit.AppError) as err:
        start(app_svc.svc, "Sell gift cards", team_name=team)
    assert err.value.code == "bad_team"
    assert not found(tmp_path, "work", "data") and not app_svc.mgr.spawned


def test_the_team_file_standards_roster_and_title_are_read_from_the_app_folder_without_following_a_link(tmp_path, app_svc):
    app = app_svc.app
    team = team_mod.load_team(app / "team" / "team.json", app)  # a real file in the app folder reads as before
    t = json.loads((app / "team" / "team.json").read_text(encoding="utf-8"))
    t["roles"][0]["title"] = SECRET
    link(app / "team" / "team-ln.json", outside_file(tmp_path, "team.json", json.dumps(t)))
    with pytest.raises(OSError):
        team_mod.load_team(app / "team" / "team-ln.json", app)
    with pytest.raises(httpkit.AppError):
        start(app_svc.svc, "Sell gift cards", team_name="team-ln.json")
    # the standards file
    rows = [{"id": "S-1", "title": SECRET, "rules": [SECRET], "keywords": ["gift"]}]
    (app / "packs" / "std.json").write_text(json.dumps(rows), encoding="utf-8")
    with_std = {**team, "standards": "packs/std.json", "standards_always": ["S-1"]}
    assert [s["id"] for s in standards_mod.load(with_std, app)] == ["S-1"]
    os.unlink(app / "packs" / "std.json")
    link(app / "packs" / "std.json", outside_file(tmp_path, "std.json", json.dumps(rows)))
    assert standards_mod.load(with_std, app) == [] and standards_mod.match("gift cards", with_std, app) == []
    link(app / "packs", tmp_path / "elsewhere")  # a link on the way
    assert standards_mod.load(with_std, app) == []
    # the roster
    people = json.dumps({"people": [{"key": "pm", "title": SECRET}]})
    (app / "team" / "roster-a.json").write_text(people, encoding="utf-8")
    assert routing.roster_of({"roster": "roster-a.json"}, app / "team")[0]["title"] == SECRET
    link(app / "team" / "roster-b.json", outside_file(tmp_path, "roster.json", people))
    assert routing.roster_of({"roster": "roster-b.json"}, app / "team") is None
    # the README title of the demo template, when the requirement gives none
    assert team_mod.title_of("", app / "demo" / "target-template", app) != "Untitled run"
    link(app / "demo" / "target-template", outside_folder(tmp_path, "tmpl"))
    assert team_mod.title_of("", app / "demo" / "target-template", app) == "Untitled run"
    assert not found(tmp_path, "work", "data")


def test_the_ownership_file_a_role_wrote_is_read_from_its_worktree_without_following_a_link(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    own = outside_file(tmp_path, "plan/ownership.json", json.dumps({"roles": {"backend": ["backend/**"]}}))
    link(wt / "plan", own.parent)  # a folder on the way is a link
    assert team_mod.ownership_problem(wt / "plan" / "ownership.json", ["backend"], base=wt).startswith("Cannot read it")


def test_a_deploy_reads_its_config_from_the_run_worktree_without_following_a_link(tmp_path):
    wt = tmp_path / "wt"
    (wt / "deploy").mkdir(parents=True)
    link(wt / "deploy" / "local.json", outside_file(tmp_path, "local.json", json.dumps({"port": 80, "health": "/"})))
    ctx = SimpleNamespace(name="agent-rd-team", logger=logging.getLogger("kcteam-test"), data_dir=str(tmp_path / "data"))
    svc = service_mod.Service(ctx, manager=FakeManager(), work_root=tmp_path / "work")
    res = asyncio.run(svc._deploy("r1202dep", wt, {}))
    assert not res["ok"] and "cannot be read" in res["error"] and "port" not in res["error"]
    os.unlink(wt / "deploy" / "local.json")
    (wt / "deploy" / "local.json").write_text(json.dumps({"port": 80, "health": "/"}), encoding="utf-8")
    res = asyncio.run(svc._deploy("r1202dep", wt, {}))  # the role's own file is read as before
    assert not res["ok"] and "port in deploy/local.json" in res["error"]
