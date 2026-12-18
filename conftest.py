"""Root pytest configuration: shared fixtures come from the packages' own test plugins."""

pytest_plugins = [
    "honeyguide.core.testing",
    "honeyguide.runtime.testing",
    "honeyguide.actions.testing",
    "honeyguide.context.testing",
    "honeyguide.routing.testing",
    "honeyguide.evals.testing",
]
