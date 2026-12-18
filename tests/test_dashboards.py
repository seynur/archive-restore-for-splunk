"""Safety invariants of the Restore and Restored data dashboards' Simple XML.

Both use one flow: an Action radio (preview by default) and Submit. A run router search turns
the submitted inputs into one consistent set of run_* tokens; the one changing search reads
only those. No Splunk is needed to check the structure; its run-time behaviour is in the
manual test list (README).
"""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

VIEWS = (
    Path(__file__).resolve().parents[1] / "archive_restore" / "default" / "data" / "ui" / "views"
)
TOKEN_RE = re.compile(r"\$([^$|]+)(?:\|[^$]*)?\$")

# view: changing command, its mode mapping in the router, radio values, run tokens it reads
DASHBOARDS = {
    "restore": (
        "archiverestore",
        'dry_run=if($action|s$=="restore", "f", "t")',
        ["preview", "restore"],
        {"run_index", "run_dry", "run_earliest", "run_latest"},
    ),
    "restored": (
        "archivedelete",
        'confirm=if($action|s$=="delete", "t", "f")',
        ["preview", "delete"],
        {"run_index", "run_bucket", "run_confirm", "run_earliest", "run_latest"},
    ),
}


def load(view):
    return ET.parse(str(VIEWS / ("%s.xml" % view))).getroot()  # noqa: S314 (the app's own file)


@pytest.fixture(params=sorted(DASHBOARDS))
def dash(request):
    command, mapping, choices, run_tokens = DASHBOARDS[request.param]
    form = load(request.param)
    [changing] = [s for s in form.iter("search") if command in (s.findtext("query") or "")]
    [router] = [s for s in form.iter("search") if s.get("id") == "run"]
    return {
        "form": form,
        "changing": changing,
        "router": router,
        "mapping": mapping,
        "choices": choices,
        "run_tokens": run_tokens,
    }


def tokens_of(search):
    text = " ".join(search.findtext(t) or "" for t in ("query", "earliest", "latest"))
    return set(TOKEN_RE.findall(text.replace("$$", "")))  # $$ is a literal $ in Simple XML


@pytest.mark.parametrize("view", sorted(DASHBOARDS))
def test_every_dollar_is_a_token_or_escaped(view):
    # A lone $ (e.g. a regex anchor) makes Simple XML wait for a token that never comes.
    for search in load(view).iter("search"):
        for tag in ("query", "earliest", "latest"):
            text = (search.findtext(tag) or "").replace("$$", "")
            assert text.count("$") % 2 == 0, (tag, text)
            for name in TOKEN_RE.findall(text):
                assert re.match(r"^[A-Za-z_][\w.]*$", name), (tag, name)


def actions(handler):
    return [(el.tag, el.get("token"), (el.text or "").strip()) for el in handler]


def test_inputs_and_no_javascript(dash):
    form = dash["form"]
    # The Action radio is the only mode choice; no other input can switch a run to a change
    # (the Restore overview's read-only Sizes radio aside).
    inputs = [i for i in form.iter("input") if i.get("token") != "sizes"]
    assert {i.get("type") for i in inputs} <= {"multiselect", "dropdown", "time", "text", "radio"}
    assert [i.get("token") for i in inputs if i.get("type") == "radio"] == ["action"]
    assert form.get("script") is None and not list(form.iter("script"))


def test_action_radio_defaults_to_preview_and_needs_submit(dash):
    form = dash["form"]
    [radio] = [i for i in form.iter("input") if i.get("token") == "action"]
    assert radio.get("type") == "radio" and radio.get("searchWhenChanged") == "false"
    assert [c.get("value") for c in radio.findall("choice")] == dash["choices"]
    assert radio.findtext("default") == "preview"
    fieldset = form.find("fieldset")
    assert fieldset.get("submitButton") == "true" and fieldset.get("autoRun") == "false"


def test_page_load_never_carries_a_change(dash):
    assert actions(dash["form"].find("init"))[:2] == [
        ("unset", "action", ""),
        ("set", "form.action", "preview"),
    ]


def test_the_changing_search_reads_only_run_tokens(dash):
    search = dash["changing"]
    # index, tr, bucket or action read directly could start a run in the previous mode.
    assert tokens_of(search) == dash["run_tokens"]
    assert search.get("depends") == "$run_go$"


def test_router_maps_only_the_exact_action_to_a_real_run(dash):
    router = dash["router"]
    query = router.findtext("query")
    assert dash["mapping"] in query
    assert {"index", "action", "tr.earliest", "tr.latest"} <= tokens_of(router)
    # Times resolved once, to epoch seconds: every dispatched copy is the same request.
    assert "| addinfo" in query and "e=floor(info_min_time)" in query
    done = actions(router.find("done"))
    # run_go unset first and set last: the changing search starts with this Submit's tokens.
    assert done[0] == ("unset", "run_go", "")
    assert done[-1] == ("set", "run_go", "1")
    middle = {token: value for _, token, value in done[1:-1]}
    assert middle["run_earliest"] == "$result.e$" and middle["run_latest"] == "$result.l$"
    assert set(middle) == dash["run_tokens"] | {"run_title"}
    assert all(v.startswith("$result.") for v in middle.values())


@pytest.mark.parametrize("event", ["done", "error", "fail", "cancelled"])
def test_after_any_run_the_radio_returns_to_preview_and_results_stay(dash, event):
    handler = actions(dash["changing"].find(event))
    assert handler[0] == ("set", "form.action", "preview")
    # Never the submitted action, run_go or run_*: that would rerun or hide this run's table.
    touched = {token for _, token, _ in handler}
    assert not touched & ({"action", "run_go", "run_title"} | dash["run_tokens"])


def test_results_panel_stays_visible_and_titles_the_mode(dash):
    form, changing = dash["form"], dash["changing"]
    rows = [r for r in form.iter("row") if changing in list(r.iter("search"))]
    assert [r.get("depends") for r in rows] == ["$run_go$"]
    assert rows[0].find("panel").findtext("title") == "$run_title$"
    query = dash["router"].findtext("query")
    assert "real run" in query and "dry run" in query


def test_restore_keeps_selection_and_archived_panels_and_counts_invalid():
    form = load("restore")
    titles = [p.findtext("title") for p in form.iter("panel")]
    assert "Selection" in titles and "Archived buckets in range" in titles
    [selection] = [p for p in form.iter("panel") if p.findtext("title") == "Selection"]
    query = selection.find("table/search").findtext("query")
    assert 'count(eval(state="invalid")) AS invalid' in query
    assert 'count(eval(state!="invalid")) AS buckets' in query


def test_restored_lists_every_thawed_bucket_and_reads_it_again_after_a_delete():
    form = load("restored")
    [panel] = [p for p in form.iter("panel") if (p.findtext("title") or "").startswith("Thawed")]
    search = panel.find("table/search")
    # Not tied to the time picker: a bucket thawed in August shows with "last 7 days".
    assert search.findtext("earliest") == "0" and search.find("latest") is None
    assert "tr.earliest" not in tokens_of(search) and "thawed_rev" in tokens_of(search)
    [delete] = [s for s in form.iter("search") if "archivedelete" in (s.findtext("query") or "")]
    for event in ("done", "error", "fail", "cancelled"):
        assert ("set", "thawed_rev", "$job.sid$") in actions(delete.find(event))
    assert ("set", "thawed_rev", "0") in actions(form.find("init"))


def _history_panel(title):
    [panel] = [p for p in load("history").iter("panel") if p.findtext("title") == title]
    return panel.find("table/search").findtext("query")


def test_history_warnings_panel_lists_exactly_the_warning_statuses():
    from archive_restore import ops

    query = _history_panel("Warnings")
    statuses = re.search(r"status IN \(([^)]*)\)", query).group(1)
    # The two statuses the app logs at WARNING (SPEC-001, Status values).
    assert {s.strip(' "') for s in statuses.split(",")} == {ops.RESTORED_UNVERIFIED, ops.INVALID}
    assert "| table _time user action index bucket status reason" in query


def test_history_failures_panel_is_unchanged():
    query = _history_panel("Failures and rejections")
    assert 'status IN ("failed", "rejected")' in query
    assert "| table _time user action index bucket status reason" in query
