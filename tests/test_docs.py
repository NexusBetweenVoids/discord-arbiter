"""The docs can't drift from the code: README tables are checked against the real settings,
slash-command tree, exit codes, admin CLI and deploy files; relative links must resolve."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import discord
import pytest
from pydantic.fields import FieldInfo

from arbiter import __main__ as entry
from arbiter.config import Settings

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
DOCS = [
    README,
    ROOT / "CONTRIBUTING.md",
    ROOT / "SECURITY.md",
    ROOT / "CHANGELOG.md",
    *sorted((ROOT / "docs").glob("*.md")),
]
# Pre-build design notes kept for history: they discuss settings that were never built.
HISTORICAL = {"PERSONA_REVIEW.md"}
CURRENT_DOCS = [d for d in DOCS if d.name not in HISTORICAL]


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def section(text: str, heading: str) -> str:
    """Body of the markdown section ``heading`` (exact heading line), up to the next heading
    of the same or a higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    lines = text.splitlines()
    start = lines.index(heading) + 1
    out: list[str] = []
    for line in lines[start:]:
        m = re.match(r"^(#+) ", line)
        if m and len(m.group(1)) <= level:
            break
        out.append(line)
    return "\n".join(out)


def table_rows(text: str, header_prefix: str) -> list[list[str]]:
    """Cells of every table whose header row starts with ``header_prefix``."""
    rows: list[list[str]] = []
    in_table = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(header_prefix):
            in_table = True
            continue
        if in_table and line.startswith("|"):
            if set(line) <= set("|-: "):
                continue
            cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip())[1:-1]]
            rows.append(cells)
        else:
            in_table = False
    return rows


def ticked(cell: str) -> list[str]:
    return re.findall(r"`([^`]+)`", cell)


# ---------------------------------------------------------------- configuration
CONFIG = section(read(README), "## Configuration")
SETTINGS_ROWS = table_rows(CONFIG, "| Variable | Default | Meaning |")
FIELDS: dict[str, FieldInfo] = {n.upper(): f for n, f in Settings.model_fields.items()}


def expected_default(field: FieldInfo) -> str:
    if field.is_required():
        return "required"
    d: Any = field.default
    if d is None or d == "":
        return "empty"
    if isinstance(d, bool):
        return f"`{str(d).lower()}`"
    if isinstance(d, float) and d.is_integer():
        return f"`{int(d)}`"
    return f"`{d}`"


def test_readme_lists_every_setting_exactly_once():
    names = [ticked(r[0])[0] for r in SETTINGS_ROWS]
    assert len(names) == len(set(names)), "duplicate rows"
    assert set(names) == set(FIELDS), (
        f"missing from README: {sorted(set(FIELDS) - set(names))}; "
        f"not a setting: {sorted(set(names) - set(FIELDS))}"
    )


@pytest.mark.parametrize("row", SETTINGS_ROWS, ids=lambda r: r[0].strip("`"))
def test_readme_setting_default_matches_code(row: list[str]):
    name, default, meaning = ticked(row[0])[0], row[1], row[2]
    assert default.startswith(expected_default(FIELDS[name])), (name, default)
    assert meaning


def test_env_example_and_compose_pass_every_setting():
    env_example = read(ROOT / ".env.example")
    compose = read(ROOT / "deploy" / "compose.yaml")
    for name in FIELDS:
        assert re.search(rf"^{name}=", env_example, re.MULTILINE), f"{name} missing in .env.example"
        assert re.search(rf"^\s+{name}: ", compose, re.MULTILINE), f"{name} missing in compose.yaml"


def test_deployment_variables_exist():
    rows = table_rows(CONFIG, "| Compose variable |")
    assert rows
    compose = read(ROOT / "deploy" / "compose.yaml")
    dockerfile = read(ROOT / "Dockerfile")
    for row in rows:
        name = ticked(row[0])[0]
        assert f"${{{name}" in compose or f"ARG {name}" in dockerfile, name


def known_env_names() -> set[str]:
    names = set(FIELDS)
    names |= {ticked(r[0])[0] for r in table_rows(CONFIG, "| Compose variable |")}
    for path in (ROOT / "tests" / "integration").glob("*.py"):
        names |= set(re.findall(r"\bARBITER_TEST_[A-Z_]+", read(path)))
    # Tooling variables mentioned in development/runbook instructions.
    names |= {"UV_CACHE_DIR", "UV_PROJECT_ENVIRONMENT", "HYPOTHESIS_PROFILE"}
    return names


@pytest.mark.parametrize("doc", CURRENT_DOCS, ids=lambda p: p.name)
def test_every_env_var_mentioned_exists(doc: Path):
    known = known_env_names()
    # `LLM_FALLBACK_*`-style wildcards are skipped by the trailing lookahead.
    pattern = r"`\$?([A-Z][A-Z0-9]*_[A-Z0-9_]*[A-Z0-9])(?![A-Z0-9_*])"
    mentioned = set(re.findall(pattern, read(doc)))
    unknown = {m for m in mentioned if m not in known}
    assert not unknown, f"{doc.name} mentions unknown variables: {sorted(unknown)}"


# ---------------------------------------------------------------- commands
COMMANDS = section(read(README), "## Commands")
COMMAND_ROWS = table_rows(COMMANDS, "| Command | Options |")


@pytest.fixture
def tree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from arbiter.bot import ArbiterBot

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    monkeypatch.setenv("LLM_API_KEY", "test-placeholder")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "arbiter.sqlite3"))
    bot = ArbiterBot(Settings(), db=None)  # type: ignore[call-arg,arg-type]
    return bot.tree


def leaf_commands(tree: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for c in tree.walk_commands():
        if isinstance(c, discord.app_commands.Command):
            out[c.qualified_name] = c
    return out


def test_readme_lists_every_command(tree: Any):
    documented = [ticked(r[0])[0].lstrip("/") for r in COMMAND_ROWS]
    assert len(documented) == len(set(documented))
    registered = leaf_commands(tree)
    assert set(documented) == set(registered), (
        f"undocumented: {sorted(set(registered) - set(documented))}; "
        f"not registered: {sorted(set(documented) - set(registered))}"
    )
    # No context menus exist, and the README says so.
    assert not tree.get_commands(type=discord.AppCommandType.message)
    assert not tree.get_commands(type=discord.AppCommandType.user)
    assert "no context-menu commands" in COMMANDS


def test_readme_command_options_match(tree: Any):
    registered = leaf_commands(tree)
    for row in COMMAND_ROWS:
        name = ticked(row[0])[0].lstrip("/")
        params = {p.name for p in registered[name].parameters}
        assert set(ticked(row[1])) == params, name


def test_readme_required_options_match(tree: Any):
    required = {p.name for c in leaf_commands(tree).values() for p in c.parameters if p.required}
    m = re.search(r"Options are optional except (.+?)\.", COMMANDS.replace("\n", " "))
    assert m is not None
    assert set(ticked(m.group(1))) == required


def test_help_text_mentions_only_real_commands(tree: Any):
    from arbiter import messages

    top = {c.name for c in tree.get_commands()}
    for cmd in re.findall(r"`/([a-z-]+)", messages.HELP):
        assert cmd in top, cmd


# ---------------------------------------------------------------- operations
def test_exit_code_table_matches_entrypoint():
    rows = table_rows(section(read(README), "### Exit codes"), "| Code |")
    codes = {int(r[0]) for r in rows}
    constants = {v for k, v in vars(entry).items() if k.startswith("EXIT_")}
    assert codes == {0, 1} | constants
    names = {
        entry.EXIT_CONFIG: "configuration",
        entry.EXIT_AUTH: "DISCORD_TOKEN",
        entry.EXIT_INTENTS: "intents",
        entry.EXIT_STORAGE: "Storage",
        entry.EXIT_CORRUPT: "damaged",
    }
    by_code = {int(r[0]): r[1] for r in rows}
    for code, word in names.items():
        assert word in by_code[code], (code, by_code[code])


def admin_subcommands() -> set[str]:
    return set(re.findall(r'add_parser\(\s*"([a-z-]+)"', read(ROOT / "src/arbiter/admin.py")))


def test_admin_table_matches_cli():
    rows = table_rows(read(README), "| Subcommand | Does |")
    documented = {ticked(r[0])[0].split()[0] for r in rows}
    assert documented == admin_subcommands()


@pytest.mark.parametrize("doc", CURRENT_DOCS, ids=lambda p: p.name)
def test_admin_invocations_use_real_subcommands(doc: Path):
    for sub in re.findall(r"arbiter\.admin\s+([a-z][a-z-]+)", read(doc)):
        assert sub in admin_subcommands(), f"{doc.name}: arbiter.admin {sub}"


def test_permissions_integers():
    base = discord.Permissions(
        view_channel=True,
        send_messages=True,
        send_messages_in_threads=True,
        embed_links=True,
        read_message_history=True,
    )
    with_threads = discord.Permissions(base.value)
    with_threads.manage_threads = True
    text = read(README)
    assert f"permissions={base.value}" in text
    assert f"**{base.value}**" in text and f"**{with_threads.value}**" in text


# ---------------------------------------------------------------- links
def slug(heading: str) -> str:
    h = heading.strip().lower()
    h = re.sub(r"[^\w\- ]", "", h)
    return h.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    text = re.sub(r"```.*?```", "", read(path), flags=re.DOTALL)
    return {slug(m) for m in re.findall(r"^#+ (.+)$", text, re.MULTILINE)}


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_relative_links_resolve(doc: Path):
    text = re.sub(r"```.*?```", "", read(doc), flags=re.DOTALL)
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if re.match(r"^[a-z]+:", target):
            continue
        file_part, _, anchor = target.partition("#")
        dest = (doc.parent / file_part).resolve() if file_part else doc
        assert dest.exists(), f"{doc.name}: broken link {target}"
        if anchor and dest.suffix == ".md":
            assert anchor in anchors(dest), f"{doc.name}: missing anchor {target}"


def test_docs_exist():
    for doc in DOCS:
        assert doc.exists(), doc
    assert len(DOCS) >= 7
