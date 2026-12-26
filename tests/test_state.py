import json

from viewfinder import state


def test_kind(tmp_path):
    assert state.kind(tmp_path / "x.PNG") == "image"
    assert state.kind(tmp_path / "x.mov") == "video"
    assert state.kind(tmp_path / "x.flac") == "audio"
    assert state.kind(tmp_path / "x.txt") == ""


def test_push_filters_and_records(media):
    accepted = state.push([str(media["a"]), str(media["notes"]), "/nope/missing.png"],
                          cwd="/work/projA", session="abcdef123", agent="claude")
    assert accepted == [media["a"]]
    assert state.read_queue() == media["a"]
    (entry,) = state.history_entries()
    assert entry.project == "projA" and entry.agent == "claude" and entry.session_tag == "abcdef"


def test_push_resolves_relative_to_agent_cwd(media):
    accepted = state.push(["a.png"], cwd=str(media["dir"]))
    assert accepted == [media["a"]]


def test_history_skips_bad_lines(media):
    state.ensure_dirs()
    state.HISTORY.write_text("garbage\n\n" + json.dumps({"path": str(media["a"]), "ts": 1}) + "\n{\"nopath\": 1}\n")
    assert state.history() == [media["a"]]


def test_signature_changes_on_push(media):
    before = state.signature()
    state.push([str(media["a"])])
    assert state.signature() != before


def test_current_scope_prefers_tmux_and_sanitizes(monkeypatch):
    assert state.current_scope() == ""
    monkeypatch.setenv("WT_SESSION", "82fae3d5-76a6")
    assert state.current_scope() == "82fae3d5-76a6"
    monkeypatch.setenv("TMUX_PANE", "%3")  # tmux inside Windows Terminal: the tmux pane is the instance
    assert state.current_scope() == "_3"
    monkeypatch.setenv("VIEWFINDER_SCOPE", "../../etc")
    assert state.current_scope() == "______etc"


def test_push_routes_to_own_scope_and_always_to_global(media):
    state.claim_pane("one")
    state.claim_pane("two")
    state.push([str(media["a"])], scope="one")
    assert state.read_queue("one") == media["a"]
    assert state.read_queue("two") is None
    assert state.read_queue() == media["a"]


def test_push_without_a_pane_leaves_no_scope_dir(media):
    state.push([str(media["a"])], scope="nobody")
    assert not state.pane_dir("nobody").exists()
    assert [e.scope for e in state.history_entries()] == ["nobody"]


def test_history_filters_by_scope_empty_means_everything(media):
    state.push([str(media["a"])], scope="one")
    state.push([str(media["b"])], scope="two")
    state.push([str(media["alpha"])])
    assert state.history("one") == [media["a"]]
    assert state.history("two") == [media["b"]]
    assert state.history() == [media["a"], media["b"], media["alpha"]]


def test_old_history_lines_belong_to_no_scope(media):
    state.ensure_dirs()
    state.HISTORY.write_text(json.dumps({"path": str(media["a"]), "ts": 1}) + "\n")
    assert state.history("one") == []
    assert state.history() == [media["a"]]


def test_prune_removes_only_dead_panes(media):
    state.claim_pane("alive")
    state.claim_pane("dead")
    state.pidfile("dead").write_text("999999999")
    state.prune_panes()
    assert state.pane_dir("alive").exists()
    assert not state.pane_dir("dead").exists()
