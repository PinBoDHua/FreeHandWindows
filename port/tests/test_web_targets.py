"""Hold requests while navigating. Check the actual network targets without running commands or a model."""
import json

import pytest

from fakes import FakeResponses, say
from freehand import session, workbench, workbench_state
from repl_driver import wait_until
from test_web_workbench import start
import test_web_e2e as e2e
import test_workbench as wb

client = wb.client
chrome_page = e2e.chrome_page


def test_worktree_setup_stays_in_the_created_session_during_navigation(client, chrome_page):
    cwd = client.hub.cwd
    wb.git(cwd, "init", "-b", "main")
    wb.git(cwd, "commit", "--allow-empty", "-m", "initial")
    workbench.save_scripts(str(cwd), [
        {"name": name, "command": name, "setup": True} for name in ("first", "second")
    ])
    other = wb.create(client, True)
    page = chrome_page
    start(page, client, wb.create(client))
    page.eval("""(async () => {
      clearSession();
      await freehandPanels.refresh();
      view.nextWorktree = { branch: "setup-test", base: "main" };
      const real = window.fetch;
      window.sent = [];
      window.fetch = async (path, opts) => {
        if (path === "/api/workbench/terminal") {
          window.sent.push(JSON.parse(opts.body));
          if (sent.length === 1) await new Promise(resolve => { window.release = resolve; });
          return Response.json({id: "held"});
        }
        return real(path, opts);
      };
      window.made = await createSession();
    })()""")
    made = page.eval("made")
    assert client.hub.controller(made).cwd != cwd
    page.eval(f"openSession({json.dumps(other)})")
    page.wait_for("window.release !== undefined")
    assert page.eval("sent[0].session") == made
    page.eval("release()")
    page.wait_for("sent.length === 2")
    assert page.eval("sent.map(t => [t.session, t.command])") == [[made, "first"], [made, "second"]]
    assert page.eval("sent.map(t => t.setup_project)") == [str(cwd), str(cwd)]
    assert wb.post(client, "terminal", other, action="start", setup_project=str(cwd))[0] == 409
    assert wb.post(client, "terminal", made, action="start", setup_project="different")[0] == 409


@pytest.mark.parametrize("replace", [False, True])
def test_failed_or_superseded_project_selection_never_sends_to_previous_folder(client, chrome_page, replace):
    page = chrome_page
    start(page, client, wb.create(client))
    page.eval("""(() => {
      const real = window.fetch;
      window.posted = [];
      window.fetch = async (path, opts) => {
        if (path.startsWith("/api/state?cwd=missing")) {
          await new Promise(resolve => { window.releaseProject = resolve; });
          return Response.json({error: "missing project"}, {status: 404});
        }
        if (path === "/api/sessions" || path.endsWith("/message")) {
          posted.push([path, JSON.parse(opts.body)]);
          return Response.json({error: "wrong destination"}, {status: 409});
        }
        return real(path, opts);
      };
      void openFolder("missing");
      view.overview.ready = true;
      setInput("keep me");
      window.attempt = send();
      void loadOverview().catch(() => {});
    })()""")
    if replace:
        page.eval('openFolder(null)')
        page.eval('setInput("other draft")')
    page.eval("releaseProject(); attempt")
    assert page.eval("posted") == []
    # a page back at the place it was shows that place's draft; what was written for the folder that did not open is
    # kept as that folder's draft, with a toast to go back to it
    assert page.eval("input.value") == ("other draft" if replace else "")
    assert page.eval("drafts['new:missing']") == "keep me"


def test_subscription_replays_a_whole_turn_between_history_and_first_connection(client, chrome_page):
    fake = FakeResponses([[say("only reply")]])
    try:
        session.save_setting("api_base", fake.url)
        sid = wb.create(client)
        page = chrome_page
        start(page, client, wb.create(client))
        page.eval("""(() => {
          const real = fetch;
          window.fetch = async (path, opts) => {
            const res = await real(path, opts);
            if (path.includes("?history=recent")) await new Promise(resolve => { window.release = resolve; });
            return res;
          };
        })()""")
        page.eval(f"void openSession({json.dumps(sid)})")
        page.wait_for("Boolean(window.release)")
        assert client.request(f"/api/sessions/{sid}/message", {"text": "only question"})[0] == 200
        wait_until(lambda: not client.hub.controller(sid).busy, what="a complete turn")
        page.eval("release()")
        page.wait_for("log.textContent.includes('only reply') && !view.state.busy")
        assert page.eval("view.sent") == ["only question"]
        assert page.eval("log.textContent.split('only reply').length") == 2
    finally:
        fake.close()


@pytest.mark.parametrize("switch", [False, True])
def test_failed_send_returns_text_and_files_only_to_its_original_draft(client, chrome_page, switch):
    sid, other = wb.create(client), wb.create(client)
    page = chrome_page
    start(page, client, sid)
    page.eval("""(() => {
      const real = fetch;
      window.fetch = async (path, opts) => {
        if (!path.endsWith("/message")) return real(path, opts);
        await new Promise(resolve => { window.finish = resolve; });
        return Response.json({error:"send failed"}, {status:409});
      };
      setInput("first");
      view.files = [{name:"notes", text:"abc"}];
      view.images = [{name:"a.png", data:"YQ=="}, {name:"b.png", data:"Yg=="}];
      window.attempt = send();
    })()""")
    page.wait_for("Boolean(window.finish)")
    if switch:
        page.eval(f"openSession({json.dumps(other)})")
    page.eval('setInput("latest"); finish(); attempt')
    if switch:
        assert page.eval("[input.value, view.files.length, view.images.length]") == ["latest", 0, 0]
        page.eval(f"openSession({json.dumps(sid)})")
    assert page.eval("input.value") == ("first" if switch else "first\n\nlatest")
    assert page.eval("view.images.map(i => i.name)") == ["a.png", "b.png"]
    assert page.eval("view.files.map(i => i.name)") == ["notes"]


def test_an_older_window_cannot_delete_another_windows_attachments_on_close(client, chrome_page):
    sid = wb.create(client)
    page = chrome_page
    start(page, client, sid)
    page.call("Runtime.evaluate", {"expression": "window.old = window.open(location.href)", "userGesture": True})
    page.wait_for("old?.freehandStorage && old?.saveDrafts !== undefined")
    page.eval("""(async () => {
      view.files = [{name:"notes", text:"abc"}];
      view.images = [{name:"picture.png", data:"YQ==", url:"data:image/png;base64,YQ=="}];
      keepDraft(); saveDrafts();
      await freehandStorage.flush();
    })()""")
    page.wait_for("old.localStorage.getItem('freehand.draftImages')?.includes('picture.png')")
    page.eval("old.keepDraft(); old.saveDrafts(); old.freehandStorage.flush()")
    page.eval("old.close()")
    stored = workbench_state.read()
    assert json.loads(stored["freehand.draftFiles"])[sid][0]["name"] == "notes"
    assert json.loads(stored["freehand.draftImages"])[sid] == [{"name": "picture.png", "data": "YQ=="}]
    for _ in range(2):
        start(page, client, sid)
        page.wait_for("view.images[0]?.url?.startsWith('data:image/png')")
        page.eval("keepDraft(); saveDrafts(); freehandStorage.flush()")
        assert workbench_state.read()["freehand.draftImages"] == stored["freehand.draftImages"]
    page.eval("view.images = []; keepDraft(); saveDrafts(); freehandStorage.flush()")
    assert sid not in json.loads(workbench_state.read()["freehand.draftImages"])


def test_five_full_size_image_drafts_stay_below_the_storage_limit_after_two_reloads(client, chrome_page):
    page, sid = chrome_page, wb.create(client)
    start(page, client, sid)
    assert page.eval("""(async () => {
      const data = btoa("x".repeat(4_000_000));
      view.images = Array.from({ length: 5 }, (_, i) => ({ name: i + ".png", data }));
      keepDraft(); saveDrafts();
      return freehandStorage.flush();
    })()""")
    initial = workbench_state.read_value("freehand.draftImages")
    assert 26_000_000 < len(initial) < 27_000_000
    for i in range(2):
        page.eval("window.beforeReload = true; location.reload()")
        page.wait_for("!window.beforeReload && window.freehandWorkbench && view.images.length === 5 "
                      "&& view.images.every(i => i.url)")
        assert page.eval(f"""(async () => {{
          view.images = view.images.map(image => ({{ ...image }}));
          setInput("saved {i}"); keepDraft(); saveDrafts();
          return freehandStorage.flush();
        }})()""")
        assert workbench_state.read_value("freehand.draftImages") == initial
        assert json.loads(workbench_state.read_value("freehand.drafts"))[sid] == f"saved {i}"


def test_renaming_an_edited_skill_to_an_existing_name_requires_confirmation(client, chrome_page):
    for name in ("alpha", "beta"):
        assert wb.post(client, "skill", name=name, text=name)[0] == 200
    page = chrome_page
    start(page, client, wb.create(client))
    page.eval("freehandWorkbench.open('skills')")
    page.wait_for("Boolean(document.querySelector('.skill-editor'))")
    page.eval("""(() => {
      const first = [...dialog.querySelectorAll("button")].find(b => b.textContent === "Edit");
      first.click();
      const name = dialog.querySelector(".skill-editor input");
      name.value = name.value === "alpha" ? "beta" : "alpha";
      dialog.querySelector(".skill-editor button.ink").click();
    })()""")
    page.wait_for("document.querySelector('dialog.stacked[open]')?.textContent.includes('Replace skill')")
    page.eval("document.querySelector('dialog.stacked .btn').click()")
    assert sorted(s["text"] for s in wb.get(client, "skills")[1]["items"]) == ["alpha", "beta"]
