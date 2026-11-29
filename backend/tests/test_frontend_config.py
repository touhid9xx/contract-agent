"""The tool configs the two Next.js apps each keep a private copy of (D10-169, D10-170).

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

``D10-170`` finished the enumeration. Five files are copied between the apps and this
file compared three of them. ``tsconfig.json`` decides what ``tsc --noEmit`` even looks
at -- which files are read and under which rules -- and ``postcss.config.mjs`` decides
how Tailwind compiles. Both were compared nowhere, and the demo's ``tsconfig.json`` had
already drifted by the time this file grew to cover it: the app sets
``noUncheckedIndexedAccess`` and the demo did not, so the same shape of source typechecked
under two different rule sets, with both gates green and the stricter one never named.
The demo satisfied the stricter flag when it was measured, so it was aligned rather than
documented as a difference.

A config file is also only half of what a gate means. The same ``.prettierrc`` read by two
different Prettier majors formats two ways, and an identical ``eslint.config.mjs`` run by
eslint 8 and eslint 9 does not describe the same rules at all. So the packages that *read*
the copies are compared too, at the ranges each app declares. The counterpart of that
choice is the exclusion: ``next.config.ts`` genuinely differs -- the demo proxies to the
mocked backend's port, the app to ``API_PROXY_URL`` -- and holding it equal would mean
holding the two apps' deployment shapes equal, which they are not.

What this file cannot say: that either app obeys its config. That is the gates' job, and
they are proved by the pre-commit hooks and the CI steps, not here. Nor can it say that
two equal ranges resolve to equal versions: each app has its own lockfile, and two carets
can land on different patches, which only running the tool in each tree would show. This
is only the comparison neither gate can make, because neither may look at the other tree.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "frontend"
DEMO = ROOT / "demo" / "frontend"

PRETTIER_CONFIG = ".prettierrc"
PRETTIER_IGNORE = ".prettierignore"
ESLINT_CONFIG = "eslint.config.mjs"
POSTCSS_CONFIG = "postcss.config.mjs"
TSCONFIG = "tsconfig.json"
PACKAGE_JSON = "package.json"

#: The packages that decide what the duplicated config files *mean*. Not the apps'
#: libraries: `react` drifting between the two trees changes the apps, not the reading of
#: a config, and the demo is not required to run the same release as the application. These
#: six are the readers -- the typechecker, the linter and its two presets, the formatter and
#: the Tailwind PostCSS plugin -- and a version skew in any of them is the same drift as an
#: edited config, one layer down.
TOOLCHAIN = (
    "eslint",
    "typescript-eslint",
    "@next/eslint-plugin-next",
    "prettier",
    "typescript",
    "@tailwindcss/postcss",
)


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


def _flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    """A JSON document as ``{"compilerOptions.strict": True}``-style dotted paths.

    Only used to *report* a difference: comparing two parsed documents directly is
    correct but a failure would print both whole, and a reader scanning two dicts of
    twenty keys to find the one that moved is how a guard gets pasted over instead of
    fixed. The comparison stays on the parsed documents; this names what disagreed.
    """

    flat: dict[str, Any] = {}
    if isinstance(node, dict):
        for key, value in node.items():
            flat.update(_flatten(value, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            flat.update(_flatten(value, f"{prefix}[{index}]"))
    else:
        flat[prefix] = node
    return flat


def _difference(app: Any, demo: Any, app_path: Path, demo_path: Path) -> str:
    """One clause per dotted path whose value differs, or whose side is absent."""

    left, right = _flatten(app), _flatten(demo)
    clauses = [
        f"{key}: {left.get(key, '<absent>')!r} vs {right.get(key, '<absent>')!r}"
        for key in sorted(set(left) | set(right))
        if left.get(key, ...) != right.get(key, ...)
    ]
    return f"{app_path.name} vs {demo_path.name} -- " + "; ".join(clauses)


def _declared_versions(path: Path) -> dict[str, str]:
    """Every dependency range a ``package.json`` declares, runtime and dev together.

    The two sections are merged deliberately: which one a package sits in is a statement
    about who needs it, and this compares what version each app would install. `eslint`
    moving from `devDependencies` to `dependencies` in one tree is not the drift under
    test here.
    """

    data = json.loads(path.read_text(encoding="utf-8"))
    declared: dict[str, str] = {}
    for section in ("dependencies", "devDependencies"):
        declared.update(data.get(section, {}))
    return declared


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
    reachable by running ESLint in both trees, which the hooks already do. What narrowed
    that gap is `test_both_apps_run_their_configs_under_the_same_toolchain`: equal text
    read by unequal readers is not the same rules either.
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


def test_both_apps_typecheck_under_the_same_compiler_options() -> None:
    """`tsc --noEmit` is a gate only if both trees run it under the same rules.

    The demo's copy had already drifted when this test was written: the app sets
    `noUncheckedIndexedAccess` and the demo did not, so a whole class of unchecked index
    access was a type error in one tree and clean in the other. Nothing failed, because
    each app typechecks only its own copy, and no document said the difference was
    intended. It cost nothing to align -- the demo passed the stricter flag as it stood --
    which is exactly what makes silent drift of this kind survive: it never has to be
    paid for until someone explains it.

    Parsed rather than compared as text, so the demo's expanded `plugins` array (the same
    JSON, written over five lines instead of one) is not reported as a difference. What is
    compared is every key, `include` and `exclude` included: a tree that is not included is
    not typechecked, so dropping a glob is a gate quietly narrowing.
    """

    app = json.loads((APP / TSCONFIG).read_text(encoding="utf-8"))
    demo = json.loads((DEMO / TSCONFIG).read_text(encoding="utf-8"))

    assert app.get("compilerOptions"), f"{APP / TSCONFIG} declares no compiler options"
    assert app == demo, (
        "the two apps typecheck under different rules, so `tsc --noEmit` is a different "
        "gate in each tree: "
        + _difference(app, demo, APP / TSCONFIG, DEMO / TSCONFIG)
        + ". Align the demo, or write down why the difference is intended -- but a "
        "difference nobody wrote down is the one that is not intended"
    )


def test_both_apps_compile_tailwind_by_the_same_rules() -> None:
    """`postcss.config.mjs` is a code module, so it is compared as text, like ESLint's."""

    app = (APP / POSTCSS_CONFIG).read_text(encoding="utf-8")
    demo = (DEMO / POSTCSS_CONFIG).read_text(encoding="utf-8")

    assert app.strip(), f"{APP / POSTCSS_CONFIG} is empty, so Tailwind compiles nothing"
    assert app == demo, (
        f"{DEMO / POSTCSS_CONFIG} has drifted from {APP / POSTCSS_CONFIG}. Both apps "
        f"compile Tailwind in their own build, so a plugin enabled in one tree is a build "
        f"difference neither app's gate can see"
    )


def test_both_apps_run_their_configs_under_the_same_toolchain() -> None:
    """Equal config files read by unequal tools are not equal rules.

    Each app carries its own `package.json` and its own lockfile, so the ranges below are
    the only place the two toolchains are still stated in one comparison. A demo pinned to
    eslint 8 would run the same `eslint.config.mjs` to a different verdict -- flat config
    is not the same object in both majors -- and a Prettier major skew changes defaults the
    `.prettierrc` deliberately leaves alone.

    The absence branch is not decoration: a package deleted from one app would otherwise
    drop out of a set-intersection comparison and pass. `TOOLCHAIN` names the six readers
    explicitly so removal fails here, and the message says which.
    """

    app = _declared_versions(APP / PACKAGE_JSON)
    demo = _declared_versions(DEMO / PACKAGE_JSON)

    missing = [name for name in TOOLCHAIN if name not in app or name not in demo]
    assert not missing, (
        f"{', '.join(missing)} is declared in only one of the two apps, so the copy that "
        f"lacks it runs its config with a different reader or none at all. Declare it in "
        f"both, or drop it from TOOLCHAIN here and say what replaced it"
    )

    drifted = [
        f"{name}: {app[name]} vs {demo[name]}" for name in TOOLCHAIN if app[name] != demo[name]
    ]
    assert not drifted, (
        "the two apps read their config copies with different tool versions -- "
        + "; ".join(drifted)
        + f". {APP / PACKAGE_JSON} and {DEMO / PACKAGE_JSON} are compared here because "
        "nothing else compares them: each app's gate installs its own tree"
    )
