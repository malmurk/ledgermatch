"""The command line on the sample files, and the migrations against the table definitions."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from ledgermatch.cli import main
from ledgermatch.database import Database
from ledgermatch.domain.errors import InvalidRequest
from ledgermatch.settings import load_settings
from ledgermatch.tables import metadata

ROOT = Path(__file__).parent.parent
SAMPLES = ROOT / "samples"


def test_a_whole_month_on_the_command_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    url = f"sqlite:///{tmp_path / 'cli.db'}"

    def run(*words: object, user: str = "Ana", expect: int = 0) -> str:
        code = main(["--database", url, "--as", user, *map(str, words)])
        said = capsys.readouterr()
        assert code == expect, said.err
        return said.out + said.err

    run("init", "Ana")
    run("add-user", "Vic", "viewer")
    run("add-account", "Main", "DE00 1234 0000 5678", "EUR")
    assert "4 new invoices" in run("import-invoices", SAMPLES / "invoices.csv")
    assert "4 new lines" in run("import-statement", "Main", SAMPLES / "statement.xml")
    assert "0 new lines, 4 were" in run("import-statement", "Main", SAMPLES / "statement.xml")
    run("save-profile", "bank", SAMPLES / "profile.json")
    assert "2 new lines" in run(
        "import-statement", "Main", SAMPLES / "statement.csv", "--profile", "bank"
    )
    assert "4 lines matched automatically" in run("match", "Main")
    assert "Unknown Person is not a customer" in run("exceptions", "Main")
    assert "balances" in run("check")
    pdf, xlsx = tmp_path / "r.pdf", tmp_path / "r.xlsx"
    said = run("report", "Main", "2026-11", "--pdf", pdf, "--xlsx", xlsx, user="Vic")
    assert "1,285.00 EUR" in said and "The report balances" in said
    assert pdf.read_bytes()[:4] == b"%PDF" and xlsx.read_bytes()[:2] == b"PK"
    assert "Refused: A viewer may not" in run("match", "Main", user="Vic", expect=1)
    assert "no user" in run("match", "Main", user="Eve", expect=1)
    run("lock", "2026-11")
    assert "locked" in run("undo", "1", "mistake", expect=1)


def test_migrations_and_table_definitions_agree(database: Database) -> None:
    with database.reading() as conn:
        assert compare_metadata(MigrationContext.configure(conn), metadata) == []


def test_settings_file(tmp_path: Path) -> None:
    settings = load_settings(ROOT / "ledgermatch.example.toml")
    assert settings.matching.fee_schedules[0].company == "Paylane"
    assert load_settings(tmp_path / "none.toml").approval_limit == 1000
    wrong = tmp_path / "wrong.toml"
    wrong.write_text("aproval_limit = 5")
    with pytest.raises(InvalidRequest, match="aproval_limit"):
        load_settings(wrong)
