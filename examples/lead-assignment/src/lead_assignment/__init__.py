"""Reference application: assign inbound leads in a simulated CRM.

Two agents and the code between them qualify a lead and give it an owner. The
application uses every part of Honeyguide once: the durable runtime, governed writes to
a system of record, memory, the model router and evals.

Start at :func:`lead_assignment.app.build_app`.
"""

from .app import App, build_app
from .workflow import WORKFLOW, LeadState, QualifiedLead, build_graph

__all__ = ["WORKFLOW", "App", "LeadState", "QualifiedLead", "build_app", "build_graph"]
