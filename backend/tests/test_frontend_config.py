"""The tool configs the two Next.js apps each keep a private copy of (D10-169).

The repository holds two npm packages, ``frontend/`` and ``demo/frontend/``, and each one
carries its own copy of the settings its gates run under. The copies are deliberate: a
hidden ancestor ``.prettierrc`` would govern whichever tree happened to sit under it, so
neither app may inherit from a parent (D10-168). The cost of that choice is this: the
copies are written twice and validated once.

Each gate only ever reads its own tree. ``npm run format:check`` inside ``frontend/``
formats to ``frontend/.prettierrc``; the same command inside ``demo/frontend/`` formats to
``demo/frontend/.prettierrc``. If one copy changes, both gates stay green, and the two
halves of the repository are then formatted to different rules -- a component copied
between the apps reformats under the other's gate, and the "these should look the same"
diff stops being an accident. ``eslint.config.mjs`` is the same defect a layer out: the
demo's copy was added as a literal copy of the app's, and nothing notices when only one
side is edited.

The silent direction is the ignore file. A pattern *removed* from ``.prettierignore``
makes the gate fail loudly on the next run, which is what the falsification in D10-168
demonstrated. A pattern *added* to one copy -- ``src/**``, say -- turns that gate off for
a whole tree and leaves every other check green and satisfied. So the two files are
compared as rule sets rather than byte for byte: the demo's carries extra comment
paragraphs explaining why it exists, and those are not rules.

What this file cannot say: that either app obeys its config. That is the gates' job, and
they are proved by the pre-commit hooks and the CI steps, not here. This is only the
comparison neither gate can make, because neither may look at the other tree.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "frontend"
DEMO = ROOT / "demo" / "frontend"

PRETTIER_CONFIG = ".prettierrc"
PRETTIER_IGNORE = ".prettierignore"
ESLINT_CONFIG = "eslint.config.mjs"


def _rules(path: Path) -> list[str]:
    """The effective patterns in a ``.prettierignore``, as Prettier reads them.

    Comments and blank lines are not rules; ``!`` negations are, so they survive intact.
    Order is kept: it cannot change what the file means, but a reordering is still an
    edit someone should see in the diff rather than one that hides behind a set compare.
    """

    rules: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            rules.append(stripped)
    return rules


def test_both_apps_format_by_the_same_rules() -> None:
    """A style decision taken in one app is a style decision taken in both, or in neither."""

    app = json.loads((APP / PRETTIER_CONFIG).read_text(encoding="utf-8"))
    demo = json.loads((DEMO / PRETTIER_CONFIG).read_text(encoding="utf-8"))

    # Equality alone would be satisfied by two empty objects, which format nothing.
    assert app, f"{APP / PRETTIER_CONFIG} declares no formatting rules at all"
    assert app == demo, (
        f"the two apps format by different rules: {APP / PRETTIER_CONFIG} says {app}, "
        f"{DEMO / PRETTIER_CONFIG} says {demo}. Each gate only reads its own tree, so "
        f"both stay green while the repository is formatted two ways at once"
    )


def test_both_apps_lint_by_the_same_rules() -> None:
    """The demo's config is a copy, not a fork, so the two files must read the same.

    Compared as text rather than as a parsed rule list: ``eslint.config.mjs`` is a module
    that spreads exported presets, so parsing it here would mean re-deciding what ESLint's
    resolver decides. Text equality is the weaker claim -- it can refuse a harmless
    reordering -- and the stronger one, that both files enable the same rule set, is only
    reachable by running ESLint in both trees, which the hooks already do.
    """

    app = (APP / ESLINT_CONFIG).read_text(encoding="utf-8")
    demo = (DEMO / ESLINT_CONFIG).read_text(encoding="utf-8")

    assert app.strip(), f"{APP / ESLINT_CONFIG} is empty, so `eslint .` lints nothing"
    assert app == demo, (
        f"{DEMO / ESLINT_CONFIG} has drifted from {APP / ESLINT_CONFIG}. The demo's copy "
        f"was added as a literal copy of the app's; a rule enabled in one tree and not "
        f"the other is invisible to both jobs, because each lints only its own directory"
    )


def test_both_apps_ignore_the_same_paths() -> None:
    """The one drift that turns a gate off instead of making it fail.

    Adding a pattern to either file excuses files from that app's format check, and
    nothing else in the repository would notice: the gate still exits 0, CI is still
    green, and the tree is simply no longer checked.
    """

    app = _rules(APP / PRETTIER_IGNORE)
    demo = _rules(DEMO / PRETTIER_IGNORE)

    assert app, f"{APP / PRETTIER_IGNORE} excuses no paths, or has been emptied"
    assert app == demo, (
        f"the two apps excuse different paths from `prettier --check .`: "
        f"{APP / PRETTIER_IGNORE} has {app}, {DEMO / PRETTIER_IGNORE} has {demo}. A "
        f"pattern present in only one copy switches that app's format gate off for those "
        f"paths and leaves every other check satisfied"
    )
