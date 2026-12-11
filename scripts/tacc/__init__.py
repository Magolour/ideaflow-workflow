"""T-ACC internal modules: case loading, execution, coverage and baseline."""

from .baseline import compare, create_baseline, load_baseline, save_baseline
from .cases import CaseError, load_cases
from .coverage import evaluate, is_complete
from .runner import run_case, run_cases

__all__ = [
    "CaseError", "load_cases", "run_case", "run_cases",
    "evaluate", "is_complete", "create_baseline", "save_baseline",
    "load_baseline", "compare",
]
