import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "vo_pull.py"
_spec = importlib.util.spec_from_file_location("vo_pull", _SCRIPT)
vp = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["vo_pull"] = vp
_spec.loader.exec_module(vp)

ROOT = "vos://cadc.nrc.ca~arc/projects/demo"
T_OLD = "2024-02-11T19:09:44.946"
T_NEW = "2026-10-22T18:43:23.493"


def _node(uri, node_type, props=None, children=None, target=None):
    return SimpleNamespace(
        uri=uri,
        name=os.path.basename(uri),
        type=node_type,
        props=props or {},
        node_list=children or [],
        target=target,
    )


def _dir(uri, children, date=T_OLD):
    return _node(uri, "vos:ContainerNode", {"date": date}, children)


def _file(uri, content: bytes, date=T_OLD, **props):
    node = _node(uri, "vos:DataNode", {"date": date, "length": str(len(content)), **props})
    node.content = content
    return node


def _link(uri, target):
    return _node(uri, "vos:LinkNode", {"date": T_OLD}, target=target)


class FakeVOSpace:
    def __init__(self, nodes):
        self.nodes = {n.uri: n for n in nodes}
        self.downloads = []
        self.fail_once = set()

    def fetch_node(self, uri):
        return self.nodes[uri]

    def download(self, uri, local_path):
        self.downloads.append(uri)
        if uri in self.fail_once:
            self.fail_once.discard(uri)
            Path(local_path).write_bytes(b"trunc")
            raise OSError("connection reset")
        Path(local_path).write_bytes(self.nodes[uri].content)


def _tree():
    a = _file(f"{ROOT}/a.txt", b"hello", date=T_NEW)
    b = _file(f"{ROOT}/sub/b.bin", b"\x00" * 10)
    sub = _dir(f"{ROOT}/sub", [b])
    inner = _link(f"{ROOT}/to_sub", f"{ROOT}/sub")
    outer = _link(f"{ROOT}/LSST", "file:///arc/projects/LSST")
    root = _dir(ROOT, [a, sub, inner, outer], date=T_NEW)
    return FakeVOSpace([root, sub, a, b, inner, outer])


def _puller(fake, dest, **kwargs):
    kwargs.setdefault("retries", 0)
    return vp.Puller(
        ROOT, dest, fetch_node=fake.fetch_node, download=fake.download,
        workers=4, **kwargs,
    )


def test_parse_vospace_date_is_utc():
    assert vp.parse_vospace_date("1970-01-01T00:00:01.500") == pytest.approx(1.5)
    assert vp.parse_vospace_date(None) is None
    assert vp.parse_vospace_date("garbage") is None


def test_pull_copies_tree_and_sets_mtimes(tmp_path):
    fake = _tree()
    summary = _puller(fake, tmp_path).run()

    assert summary.copied == 2
    assert summary.failures == []
    assert (tmp_path / "a.txt").read_bytes() == b"hello"
    assert (tmp_path / "sub" / "b.bin").read_bytes() == b"\x00" * 10
    assert os.stat(tmp_path / "a.txt").st_mtime == pytest.approx(vp.parse_vospace_date(T_NEW))
    assert os.stat(tmp_path / "sub").st_mtime == pytest.approx(vp.parse_vospace_date(T_OLD))
    assert sorted(rel for rel, _ in summary.skipped_links) == ["LSST", "to_sub"]
    assert not list(tmp_path.rglob(f"*{vp.TEMP_SUFFIX}"))


def test_rerun_skips_up_to_date_files(tmp_path):
    fake = _tree()
    _puller(fake, tmp_path).run()
    fake.downloads.clear()

    summary = _puller(fake, tmp_path).run()

    assert fake.downloads == []
    assert summary.copied == 0
    assert summary.up_to_date == 2


def test_changed_remote_file_is_recopied(tmp_path):
    fake = _tree()
    _puller(fake, tmp_path).run()
    os.utime(tmp_path / "a.txt", (0, 0))
    fake.downloads.clear()

    summary = _puller(fake, tmp_path).run()

    assert fake.downloads == [f"{ROOT}/a.txt"]
    assert summary.copied == 1


def test_failed_download_leaves_no_partial_file_and_rerun_recovers(tmp_path):
    fake = _tree()
    fake.fail_once.add(f"{ROOT}/a.txt")

    first = _puller(fake, tmp_path).run()
    assert [uri for uri, _ in first.failures] == [f"{ROOT}/a.txt"]
    assert not (tmp_path / "a.txt").exists()

    second = _puller(fake, tmp_path).run()
    assert second.failures == []
    assert second.copied == 1
    assert (tmp_path / "a.txt").read_bytes() == b"hello"


def test_retries_within_a_run(tmp_path, monkeypatch):
    monkeypatch.setattr(vp.time, "sleep", lambda _s: None)
    fake = _tree()
    fake.fail_once.add(f"{ROOT}/a.txt")

    summary = _puller(fake, tmp_path, retries=1).run()

    assert summary.failures == []
    assert (tmp_path / "a.txt").read_bytes() == b"hello"


def test_permanent_http_errors_are_not_retried(monkeypatch):
    monkeypatch.setattr(vp.time, "sleep", lambda _s: None)
    calls = []

    def action():
        calls.append(1)
        raise OSError(400, "OptionNotSupported")

    with pytest.raises(OSError):
        vp.with_retries(action, retries=3, what="list")
    assert len(calls) == 1


def test_symlink_mode_recreates_internal_links_only(tmp_path):
    fake = _tree()
    summary = _puller(fake, tmp_path, links="symlink").run()

    assert os.readlink(tmp_path / "to_sub") == "sub"
    assert [rel for rel, _ in summary.skipped_links] == ["LSST"]
    assert not (tmp_path / "LSST").exists()


def test_creation_time_used_when_present(tmp_path):
    created = "2020-01-01T00:00:00.000"
    node = _file(f"{ROOT}/c.txt", b"x", date=T_NEW, btime=created)
    entry = vp.entry_from_node(node, "c.txt")
    assert entry.ctime == pytest.approx(vp.parse_vospace_date(created))

    path = tmp_path / "c.txt"
    path.write_bytes(b"x")
    vp.apply_times(path, entry)
    st = os.stat(path)
    assert st.st_mtime == pytest.approx(entry.mtime)
    if sys.platform == "darwin":
        assert st.st_birthtime == pytest.approx(entry.ctime)


def test_dry_run_writes_nothing(tmp_path):
    fake = _tree()
    dest = tmp_path / "out"
    summary = _puller(fake, dest, dry_run=True).run()

    assert summary.would_copy == 2
    assert fake.downloads == []
    assert not dest.exists()


def test_vospace_path_normalises_file_and_vos_uris():
    assert vp.vospace_path("file:///arc/projects/LSST") == "/projects/LSST"
    assert vp.vospace_path(f"{ROOT}/sub") == "/projects/demo/sub"
    assert vp.link_target_uri("file:///arc/home/x", ROOT) == "vos://cadc.nrc.ca~arc/home/x"
