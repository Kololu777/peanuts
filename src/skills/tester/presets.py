"""Built-in test and coverage presets (Python / TypeScript / Rust) for peanuts-tester."""

from __future__ import annotations

from skills._common.cli_utils import normalize_lang as _normalize_lang

from .models import SuiteSpec, TaskSpec, TesterConfig

LANG_ALIASES: dict[str, str] = {
    "python": "py",
    "py3": "py",
    "typescript": "ts",
    "tsx": "ts",
    "javascript": "js",
    "jsx": "js",
    "rust": "rs",
}


def normalize_lang(lang: str) -> str:
    """Normalize a language / tag string using lowercase + canonical aliases."""
    return _normalize_lang(lang, LANG_ALIASES)


def get_builtin_config() -> TesterConfig:
    """Return the built-in zero-config TesterConfig (6 suites, 2 tasks)."""
    suites: dict[str, SuiteSpec] = {
        # --- Python ---
        "pytest": SuiteSpec(
            id="pytest",
            tool="pytest",
            kind="test",
            langs=("py",),
            cmd=("pytest", "-o", "junit_family=xunit2", "--junitxml={junit_file}", "{extra_args}"),
            test_converter="junit-xml",
            coverage_converter=None,
            when_exists=("pyproject.toml", "pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg", "tests"),
            ok_exit_codes=(0, 1),
            no_tests_exit_codes=(5,),
            collection_error_exit_codes=(2,),
            timeout_s=300,
            optional=False,
            source="builtin",
        ),
        "pytest-cov": SuiteSpec(
            id="pytest-cov",
            tool="pytest",
            kind="both",
            langs=("py",),
            cmd=(
                "pytest",
                "-o",
                "junit_family=xunit2",
                "--junitxml={junit_file}",
                "--cov",
                "--cov-report=xml:{cov_file}",
                "{extra_args}",
            ),
            test_converter="junit-xml",
            coverage_converter="cobertura-xml",
            when_exists=("pyproject.toml", "pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg", "tests"),
            ok_exit_codes=(0, 1),
            no_tests_exit_codes=(5,),
            collection_error_exit_codes=(2,),
            timeout_s=600,
            optional=False,
            source="builtin",
        ),
        # --- TypeScript / JavaScript ---
        "vitest": SuiteSpec(
            id="vitest",
            tool="vitest",
            kind="test",
            langs=("ts", "js"),
            cmd=("vitest", "run", "--reporter=json", "--outputFile={output_file}", "{extra_args}"),
            test_converter="vitest-json",
            coverage_converter=None,
            when_exists=(
                "vitest.config.ts",
                "vitest.config.mts",
                "vitest.config.js",
                "vitest.config.mjs",
                "vite.config.ts",
                "package.json",
            ),
            ok_exit_codes=(0, 1),
            timeout_s=300,
            optional=True,
            source="builtin",
        ),
        "vitest-cov": SuiteSpec(
            id="vitest-cov",
            tool="vitest",
            kind="both",
            langs=("ts", "js"),
            cmd=(
                "vitest",
                "run",
                "--reporter=json",
                "--outputFile={output_file}",
                "--coverage.enabled=true",
                "--coverage.reporter=cobertura",
                "--coverage.reportsDirectory={cov_dir}",
                "{extra_args}",
            ),
            test_converter="vitest-json",
            coverage_converter="cobertura-xml",
            when_exists=(
                "vitest.config.ts",
                "vitest.config.mts",
                "vitest.config.js",
                "vitest.config.mjs",
                "vite.config.ts",
                "package.json",
            ),
            ok_exit_codes=(0, 1),
            timeout_s=600,
            optional=True,
            source="builtin",
        ),
        # --- Rust ---
        "cargo-test": SuiteSpec(
            id="cargo-test",
            tool="cargo",
            kind="test",
            langs=("rs",),
            cmd=("cargo", "test", "--no-fail-fast", "{extra_args}"),
            test_converter="cargo-test-text",
            coverage_converter=None,
            when_exists=("Cargo.toml",),
            ok_exit_codes=(0, 101),
            timeout_s=600,
            optional=True,
            source="builtin",
        ),
        "cargo-llvm-cov": SuiteSpec(
            id="cargo-llvm-cov",
            tool="cargo-llvm-cov",
            kind="both",
            langs=("rs",),
            cmd=("cargo-llvm-cov", "--lcov", "--output-path", "{cov_file}", "{extra_args}"),
            test_converter="cargo-test-text",
            coverage_converter="lcov",
            when_exists=("Cargo.toml",),
            ok_exit_codes=(0, 101),
            timeout_s=600,
            optional=True,
            source="builtin",
        ),
    }

    tasks: dict[str, TaskSpec] = {
        "test": TaskSpec(
            name="test",
            suites=("pytest", "vitest", "cargo-test"),
            source="builtin",
        ),
        "coverage": TaskSpec(
            name="coverage",
            suites=("pytest-cov", "vitest-cov", "cargo-llvm-cov"),
            source="builtin",
        ),
    }

    return TesterConfig(tasks=tasks, suites=suites, sources=("builtin",))
