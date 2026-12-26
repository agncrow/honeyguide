"""Procedural memory: playbooks loaded from files."""

from __future__ import annotations

from pathlib import Path

import pytest

from honeyguide.context import Playbook, Playbooks
from honeyguide.core.errors import ConfigurationError, NotFoundError
from honeyguide.core.provenance import TrustLevel


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_a_playbook_gets_a_version_from_its_text_and_system_trust() -> None:
    first = Playbook(name="routing", text="Enterprise leads go to the enterprise team.")
    same = Playbook(name="routing", text="Enterprise leads go to the enterprise team.")
    changed = Playbook(name="routing", text="Enterprise leads go to the strategic team.")
    assert first.version == same.version != changed.version
    assert len(first.version) == 8
    assert first.id == f"playbook:routing@{first.version}"
    assert first.provenance.min_trust is TrustLevel.SYSTEM
    assert first.provenance.sources == (first.id,)
    assert Playbook(name="routing", text="x", version="7").id == "playbook:routing@7"


@pytest.mark.parametrize("name", ["", " spaced", "-leading", "bad name", "semi;colon"])
def test_playbook_names_are_restricted(name: str) -> None:
    with pytest.raises(ValueError, match=r"playbook name|at least 1"):
        Playbook(name=name, text="x")


def test_loading_a_directory(tmp_path: Path) -> None:
    write(
        tmp_path / "routing.md",
        "---\ntitle: Lead routing\nversion: 3\ntags: leads, routing\n---\n\n# Routing\n\nEnterprise leads go to the enterprise team.\n",
    )
    write(tmp_path / "emea" / "holidays.md", "Offices in EMEA close on local public holidays.\n")
    write(tmp_path / "notes.txt", "not a playbook")
    playbooks = Playbooks.from_directory(tmp_path)
    assert playbooks.names() == ["emea/holidays", "routing"]
    routing = playbooks.get("routing")
    assert (routing.title, routing.version, routing.tags) == ("Lead routing", "3", ("leads", "routing"))
    assert routing.text == "# Routing\n\nEnterprise leads go to the enterprise team."
    assert len(playbooks) == 2
    assert [playbook.name for playbook in playbooks] == ["emea/holidays", "routing"]


@pytest.mark.parametrize(
    "tenants",
    ['["acme", "globex"]', "['acme', 'globex']", '"acme", "globex"', '"acme, globex"', "acme,globex"],
)
def test_the_values_of_a_list_may_be_quoted(tmp_path: Path, tenants: str) -> None:
    write(tmp_path / "a.md", f"---\ntenants: {tenants}\n---\nMax discount is 20%.")
    playbook = Playbooks.from_directory(tmp_path).get("a", tenant_id="globex")
    assert playbook.tenants == ("acme", "globex")


def test_a_file_that_starts_with_a_byte_order_mark_keeps_its_header(tmp_path: Path) -> None:
    """Some editors on Windows put the mark first. The header went into the text, and with it the tenants."""
    text = "---\ntitle: Discounts\ntenants: acme\n---\nMax discount is 20%."
    (tmp_path / "a.md").write_text(text, encoding="utf-8-sig", newline="\r\n")
    playbooks = Playbooks.from_directory(tmp_path)
    playbook = playbooks.get("a", tenant_id="acme")
    assert (playbook.title, playbook.text) == ("Discounts", "Max discount is 20%.")
    with pytest.raises(NotFoundError):
        playbooks.get("a", tenant_id="initech")


def test_a_file_in_another_encoding_is_named(tmp_path: Path) -> None:
    (tmp_path / "prices.md").write_bytes("Preis: 20 €".encode("cp1252"))
    with pytest.raises(ConfigurationError, match="playbook 'prices' is not UTF-8 text"):
        Playbooks.from_directory(tmp_path)


def test_the_header_can_rename_and_restrict_a_playbook(tmp_path: Path) -> None:
    write(
        tmp_path / "a.md",
        "---\nname: pricing/discounts\ntenants: [acme, globex]\n# a comment\n---\nMax discount is 20%.",
    )
    playbooks = Playbooks.from_directory(tmp_path)
    playbook = playbooks.get("pricing/discounts")
    assert playbook.tenants == ("acme", "globex")
    assert playbooks.get("pricing/discounts", tenant_id="acme") is playbook
    with pytest.raises(NotFoundError):
        playbooks.get("pricing/discounts", tenant_id="initech")
    with pytest.raises(NotFoundError):
        playbooks.get("missing")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("---\nowner: me\n---\ntext", "unknown header fields"),
        ("---\njust a line\n---\ntext", "not 'key: value'"),
        ("---\ntitle: Empty\n---\n\n", "is empty"),
    ],
)
def test_bad_playbook_files_are_refused(tmp_path: Path, content: str, message: str) -> None:
    write(tmp_path / "bad.md", content)
    with pytest.raises(ConfigurationError, match=message):
        Playbooks.from_directory(tmp_path)


def test_duplicate_names_and_missing_directories_are_errors(tmp_path: Path) -> None:
    write(tmp_path / "a.md", "---\nname: same\n---\none")
    write(tmp_path / "b.md", "---\nname: same\n---\ntwo")
    with pytest.raises(ConfigurationError, match="defined twice"):
        Playbooks.from_directory(tmp_path)
    with pytest.raises(ConfigurationError, match="does not exist"):
        Playbooks.from_directory(tmp_path / "nowhere")


def test_search_ranks_by_keyword_and_respects_tenants() -> None:
    playbooks = Playbooks(
        [
            Playbook(
                name="routing", text="Enterprise leads from EMEA go to the enterprise team.", tags=("leads",)
            ),
            Playbook(name="refunds", text="Refunds are issued within 14 days."),
            Playbook(
                name="acme-only", text="Enterprise leads at Acme need a second reviewer.", tenants=("acme",)
            ),
        ]
    )
    for_acme = playbooks.search("who gets enterprise leads", tenant_id="acme")
    assert {playbook.name for playbook, _ in for_acme} == {"routing", "acme-only"}
    assert all(score > 0 for _, score in for_acme)
    for_globex = playbooks.search("who gets enterprise leads", tenant_id="globex")
    assert [playbook.name for playbook, _ in for_globex] == ["routing"]
    assert playbooks.search("quantum physics", tenant_id="acme") == []


def test_search_without_text_lists_visible_playbooks_and_can_filter() -> None:
    playbooks = Playbooks(
        [
            Playbook(name="b", text="two", tags=("x",)),
            Playbook(name="a", text="one"),
            Playbook(name="c", text="three"),
        ]
    )
    assert [playbook.name for playbook, _ in playbooks.search("", tenant_id="t")] == ["a", "b", "c"]
    assert [playbook.name for playbook, _ in playbooks.search("", tenant_id="t", limit=2)] == ["a", "b"]
    assert [playbook.name for playbook, _ in playbooks.search("", tenant_id="t", name="c")] == ["c"]
    assert [playbook.name for playbook, _ in playbooks.search("", tenant_id="t", tag="x")] == ["b"]
