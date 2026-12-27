---
hide:
  - navigation
---

<div class="clabe-hero" markdown>

# clabe<span class="clabe-slash">/</span>

<p class="lead">Write a behavior session as Python steps. The rig runs it, anyone can answer its prompts from the terminal, a browser or an agent, and everything is recorded.</p>

[Get started](get-started.md){ .md-button .md-button--primary }
[Set up a rig](rigs/set-up.md){ .md-button }
[GitHub](https://github.com/AllenNeuralDynamics/clabe){ .md-button }

</div>

<div class="clabe-map" role="group" aria-label="How clabe fits together" markdown>
<div class="clabe-map__rig" markdown>
<p class="clabe-map__place">On each rig</p>
<p class="clabe-map__box clabe-map__source" markdown="span">[main.py](learn/workflows.md)<small>your steps</small></p>
<p class="clabe-map__link clabe-map__start">clabe run</p>
<div class="clabe-map__run" markdown>
<p class="clabe-map__title" markdown="span">[Run](learn/workflows.md)</p>
<ol>
<li class="done">session</li>
<li class="now">trials<small>waiting for an answer</small></li>
<li>review</li>
<li>register</li>
</ol>
</div>
<p class="clabe-map__link clabe-map__link--back clabe-map__save">records</p>
<p class="clabe-map__box clabe-map__records" markdown="span">[Records](learn/records.md)<small>every step and answer</small></p>
<p class="clabe-map__box clabe-map__daemon" markdown="span">[Daemon](rigs/set-up.md)<small>starts runs and serves them to the network</small></p>
</div>
<p class="clabe-map__link clabe-map__link--both clabe-map__ask">prompts<span>answers</span></p>
<div class="clabe-map__clients" markdown>
<p class="clabe-map__box" markdown="span">[Terminal](learn/prompts.md)</p>
<p class="clabe-map__box" markdown="span">[Browser](learn/prompts.md)</p>
<p class="clabe-map__box" markdown="span">[Agent](rigs/agents.md)</p>
</div>
<p class="clabe-map__link clabe-map__link--back clabe-map__follow">follows</p>
<p class="clabe-map__box clabe-map__hub" markdown="span">[Hub](rigs/hub.md)<small>all rigs, optional</small></p>
</div>

```python
# main.py
from clabe import steps, ui
from clabe.workflow import Workflow

wf = Workflow("vr-foraging")
wf.step(steps.session())  # who is running, on which animal


@wf.step
def trials() -> float:
    return ui.number("Trials", minimum=1, maximum=500)  # validated by the run, whoever answers


wf.step(steps.review("session", "trials"))
wf.step(steps.register())  # creates the session folder
```

```bash
uv add "aind-clabe[frontend]"
uv run clabe run            # the terminal UI here; the same prompts at the printed address
```

<div class="grid cards" markdown>

-   **[Get started](get-started.md)**: a workflow, run and answered, in ten minutes.
-   **[Workflows](learn/workflows.md)**: steps, going back, branches, variants.
-   **[Prompts & frontends](learn/prompts.md)**: asking the user, from any client.
-   **[Rigs](rigs/set-up.md)**: the daemon on each PC, two-PC sessions, the hub.

</div>
