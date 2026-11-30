"""HR payroll (lane C, PPTX P2.3) on the ported kernel in app.hrm.payroll_engine.
Importing the package registers the workflow hooks for p23_payroll and p23a_advance."""
from . import advances, runs  # noqa: F401  (hook registration)
