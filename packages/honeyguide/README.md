# Honeyguide

Build reliable AI agents for real-world systems. Honeyguide is an open-source Python
framework for durable agent workflows, safe actions, memory, evaluation and model
routing, on one runtime and one execution journal.

Version 0.1.0 is an early release. The
[status page](https://agncrow.github.io/honeyguide/status/) says what is available, what
is not, and the known limits.

## Install

```bash
pip install honeyguide               # every package and the honeyguide command
pip install "honeyguide[postgres]"   # with the Postgres driver
pip install "honeyguide[anthropic]"  # with the Claude SDK
pip install "honeyguide[all]"        # with Postgres, Cedar and the Claude SDK
```

Honeyguide needs Python 3.11 or newer. This package installs all of it. Each area is
also a package of its own: `honeyguide-core`, `honeyguide-runtime`,
`honeyguide-actions`, `honeyguide-context`, `honeyguide-routing` and `honeyguide-evals`.

## A quick look

An agent with a tool and a validated, structured answer, run with one call:

```python
from typing import Literal

from pydantic import BaseModel

from honeyguide.core import Agent

model = "anthropic:claude-opus-5-5"  # reads ANTHROPIC_API_KEY


class Triage(BaseModel):
    category: Literal["billing", "bug", "question"]
    refund: bool


def order_status(order_id: str) -> dict:
    """Look up an order."""
    return {"order_id": order_id, "status": "charged twice"}


triager = Agent(
    "triage",
    instructions="Triage the support ticket. Look up the order first.",
    tools=[order_status],
    output_type=Triage,  # the model's answer is validated against this
    output_key="triage",  # where a workflow keeps the answer
)

result = triager.run_sync("Order A-100 was charged twice.", model=model)
print(result.output)  # category='billing' refund=True
```

The [first agent](https://agncrow.github.io/honeyguide/getting-started/first-agent/)
page shows the same agent with a scripted model that needs no key, and with OpenAI or a
model on your own machine.

## Learn more

- [Documentation](https://agncrow.github.io/honeyguide/)
- [Five-minute quickstart](https://agncrow.github.io/honeyguide/getting-started/quickstart/)
- [Examples](https://agncrow.github.io/honeyguide/examples/)
- [Source code](https://github.com/agncrow/honeyguide)
- [Changelog](https://agncrow.github.io/honeyguide/project/changelog/)

## License

Licensed under either of the MIT licence
([LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT)) or the Apache
licence, version 2.0
([LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE)), at your
option.
