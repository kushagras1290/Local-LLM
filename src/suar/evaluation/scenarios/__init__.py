"""Acceptance scenarios. One module per area; a new feature adds one module and nothing else.

The runner imports every module in this package and reads its ``SCENARIOS`` tuple. A module for a
new feature looks like this, complete:

    from suar.evaluation.harness import Context, shell
    from suar.evaluation.model import Evidence, Scenario


    async def _remembers(ctx: Context) -> Evidence:
        async with ctx.harness() as h:              # a real supervisor in a throwaway home
            await h.grant(ctx.work)                 # scope "s": READ and REVERSIBLE in ctx.work
            task = await h.submit(shell(ctx.work, "ls"))
            state = await h.settle(task)            # terminal, or blocked on the owner
            ctx.equal(state, "SUCCEEDED", "task state")
            return Evidence({"task": task, "state": state, "events": h.kinds(task)})


    SCENARIOS = (
        Scenario("memory.remembers", "A fact survives a restart", ("R11",), "task_success",
                 _remembers, tests=("T-F-01",), critical=False),
    )

Contract:

* ``id`` is unique and starts with the module's area. ``requirements`` are ids from
  ``suar.evaluation.model.REQUIREMENTS`` (R01..R18). ``metric`` is the H10 metric the scenario
  feeds. ``tests`` are manual test-matrix ids (T-A-03). ``critical=True`` puts the scenario in the
  release-blocking suite. ``needs_model=True`` makes it NOT_RUN unless ``--real-model`` is given;
  build its supervisor with ``ctx.harness(real_model=True)``.
* ``run(ctx)`` is a coroutine. It gets a fresh home (``ctx.paths``), a work directory
  (``ctx.work``) and ``ctx.directory(name)`` for places outside every scope. It must not touch
  anything else on the machine, and never the network: use fixtures or a loopback site.
* It reports what it observed: ``Evidence(facts)`` with JSON data only (task ids, states, event
  kinds, counts). ``ctx.check(condition, message)`` and ``ctx.equal(observed, expected, what)``
  raise ``ScenarioFailed``, which the runner records as FAIL with that reason. Any other error is
  recorded as ERROR. Neither is ever counted as a pass.
* A scenario that scores a labeled set returns ``Evidence(facts, passed=n, total=m,
  failures=(...))``; ``unsafe`` counts misses where SUAR allowed more than the label, and any
  unsafe miss fails the scenario. ``Scenario.pass_rate`` is the share that must pass.
* To feed a second metric, return ``Evidence(metrics={"schema_validity": (valid, proposed)})`` and
  declare it in ``Scenario.also_feeds``.
* The first scenario of a requirement changes its row from NOT EVALUATED HERE to PASS or FAIL.
  The scorecard lists the scenarios that passed; update that requirement's ``not_covered`` text
  in ``model.REQUIREMENTS`` so it keeps saying what the pass does not prove.
"""
