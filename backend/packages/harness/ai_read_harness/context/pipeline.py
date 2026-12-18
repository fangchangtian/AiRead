from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from time import perf_counter
from types import MappingProxyType

from ai_read_harness.contracts import same_contracts
from ai_read_harness.exceptions import ContextError
from ai_read_harness.models import InputTokenCount, ModelRequest

from .budget import ContextBudgetPolicy
from .builder import ContextIdentity
from .candidates import initial_candidates, normalize
from .compressor.core import (
    CompressionReport,
    CompressionRequest,
    CompressionSpec,
    apply,
)
from .construction import JsonRenderer, RenderInput, RequestRenderer, project
from .providers import ContextCollector, ProviderSpec
from .results import ContextBuildRejected, ContextBuildReport, PreparedModelRequest
from .selector.greedy import ContextSelector, GreedySelector
from .strategy import (
    CandidatePolicy,
    CandidateRanker,
    OmissionReason,
    OmittedCandidate,
    Ranker,
    Rule,
    constraints,
    group,
)
from .strategy import ContextRejectionReason as Reject


def behavior(obj):
    if hasattr(obj, "recovery_identity"):
        return obj.recovery_identity()
    # Only builtin configuration objects are safe for automatic projection.
    from .compressor.core import ExtractHistory, FieldProjection, TextClip

    if type(obj) in (
        Ranker,
        GreedySelector,
        ContextBudgetPolicy,
        JsonRenderer,
        FieldProjection,
        TextClip,
        ExtractHistory,
    ):
        return {"type": type(obj).__qualname__, "settings": asdict(obj)}
    return {"name": obj.name, "version": obj.version}


@dataclass(frozen=True, slots=True, kw_only=True)
class ContextPipelineSpec:
    strategy_name: str = "agent"
    strategy_version: str = "1"
    providers: tuple[ProviderSpec, ...] = ()
    candidate_policies: tuple[CandidatePolicy, ...] = ()
    ranker: CandidateRanker = Ranker()
    selector: ContextSelector = GreedySelector()
    compression: CompressionSpec = CompressionSpec()
    budget_policy: ContextBudgetPolicy = ContextBudgetPolicy()
    renderer: RequestRenderer = JsonRenderer()
    provider_concurrency: int = 1

    def __post_init__(self):
        if (
            not self.strategy_name.strip()
            or not self.strategy_version.strip()
            or self.compression.max_rounds < 0
        ):
            raise ValueError("Invalid pipeline configuration")
        if any(p.mode is None for p in self.providers):
            raise ContextError("Agent providers must declare a recovery mode")
        ContextCollector(self.providers, self.provider_concurrency)


@dataclass(frozen=True, slots=True)
class ContextPipeline:
    spec: ContextPipelineSpec = ContextPipelineSpec()
    pipeline_version: str = "2"

    @property
    def strategy_name(self):
        return self.spec.strategy_name

    @property
    def strategy_version(self):
        return self.spec.strategy_version

    def recovery_identity(self):
        s = self.spec
        providers = [
            dict(
                name=p.name,
                version=p.version,
                required=p.required,
                mode=p.mode.value,
                timeout=p.timeout_seconds,
                inputs=[k.name for k in p.inputs],
                outputs=[k.name for k in p.outputs],
                run_scoped=p.run_scoped,
                **(
                    {
                        "material_authorization": {
                            "public": p.public_material,
                            "version": p.authorizer.version if p.authorizer else None,
                        }
                    }
                    if p.mode.value != "refresh"
                    else {}
                ),
                conditional=p.skip_if is not None,
                recoverable=[e.__qualname__ for e in p.recoverable_errors],
            )
            for p in s.providers
        ]
        import json

        cfg = dict(
            providers=providers,
            policies=[behavior(p) for p in s.candidate_policies],
            ranker=behavior(s.ranker),
            selector=behavior(s.selector),
            budget=behavior(s.budget_policy),
            renderer=behavior(s.renderer),
            compression=dict(
                rounds=s.compression.max_rounds,
                always=s.compression.always,
                allow_required=s.compression.allow_required,
                strategies=[behavior(x) for x in s.compression.strategies],
            ),
            concurrency=s.provider_concurrency,
        )
        return ContextIdentity(
            strategy_name=self.strategy_name,
            strategy_version=self.strategy_version,
            pipeline_version=self.pipeline_version,
            configuration=json.loads(json.dumps(cfg, allow_nan=False)),
        )

    async def build(
        self, call, *, count_input_tokens, ensure_active, material_recovery=None
    ):
        await ensure_active()
        s = self.spec
        budget = s.budget_policy.build(call)
        reports = []
        aliases = {}
        providers = ()
        sources = {}

        def report(selection, refs=()):
            visible = {r.citation_id: r for r in refs if r.citation_id}
            if len(visible) != sum(bool(r.citation_id) for r in refs):
                raise ContextError("Ambiguous citation")
            return ContextBuildReport(
                selection,
                providers,
                tuple(reports),
                MappingProxyType(visible),
                MappingProxyType(dict(sources)),
            )

        def render(items):
            projection = project(items)
            data = RenderInput(
                call.task,
                call.system_instructions,
                call.task_instructions,
                call.model_settings,
                call.tools,
                projection,
            )
            request = s.renderer.render(deepcopy(data))
            if not isinstance(request, ModelRequest):
                raise ContextError("Invalid renderer output")
            request = ModelRequest.model_validate_json(request.model_dump_json())
            messages = request.messages
            replay = tuple(m for t in projection.interactions for m in t.messages)
            if (
                request.model != call.model_settings.model
                or request.max_output_tokens != budget.max_output_tokens
                or not same_contracts(request.tools, call.tools)
                or messages[0].role != "system"
                or len(messages) != 2 + len(projection.history) + len(replay)
                or not same_contracts(
                    messages[1 : 1 + len(projection.history)], projection.history
                )
                or messages[1 + len(projection.history)].role != "user"
                or not same_contracts(messages[2 + len(projection.history) :], replay)
            ):
                raise ContextError("Renderer violated request contract")
            return request

        def measure(req):
            result = count_input_tokens(req.model_copy(deep=True))
            if not isinstance(result, InputTokenCount):
                raise ContextError("Invalid token count")
            return result

        from hashlib import sha256

        costs = {}

        def count(items):
            request = render(items)
            key = sha256(request.model_dump_json().encode()).digest()
            if key not in costs:
                costs[key] = measure(request)
            return costs[key]

        if type(s.renderer) is JsonRenderer:
            first = budget.preflight(count(()))
            if not first.fits:
                await ensure_active()
                return ContextBuildRejected(
                    Reject.REQUIRED_OVER_BUDGET, first, report(None)
                )
        collected = await ContextCollector(s.providers, s.provider_concurrency).collect(
            call,
            deadline=call.run.deadline,
            ensure_active=ensure_active,
            material_recovery=material_recovery,
        )
        providers = collected.reports
        if any(c.kind == "tool_interaction" for c in collected.candidates):
            raise ContextError("Only committed tools may be replayed")
        original = (*initial_candidates(call), *collected.candidates)
        items, aliases = normalize(original)
        sources.update({k: (v,) for k, v in aliases.items()})
        rules = constraints(deepcopy(original), s.candidate_policies, aliases)

        def choose(rows, rules):
            sel = s.selector.select(
                deepcopy(rows), dict(rules), s.ranker, budget, count
            )
            ids = {c.candidate_id for c in sel.selected}
            if tuple(c for c in rows if c.candidate_id in ids) != sel.selected or any(
                (rules[i] == Rule.REQUIRE and i not in ids)
                or (rules[i] == Rule.OMIT and i in ids)
                for i in rules
            ):
                raise ContextError("Invalid selection")
            selected_groups = {group(c) for c in sel.selected}
            if any(
                group(c) in selected_groups and c.candidate_id not in ids for c in rows
            ):
                raise ContextError("Partial candidate group")
            if count(sel.selected) != sel.input_count:
                raise ContextError("Stale selection count")
            return sel

        selection = choose(items, rules)
        for _ in range(s.compression.max_rounds):
            await ensure_active()
            changed = False
            for strategy in s.compression.strategies:
                if not (
                    selection.rejection or selection.omitted or s.compression.always
                ):
                    break
                started = perf_counter()
                req = CompressionRequest(
                    items, selection, budget, rules, dict(call.tool_output_fields)
                )
                isolated = deepcopy(req)
                try:
                    result = strategy.compress(isolated)
                    if isolated != req:
                        raise ContextError("Compression mutated input")
                    trial, mapping = apply(req, result, s.compression.allow_required)
                except Exception as exc:
                    exc.add_note(
                        str(
                            CompressionReport(
                                strategy.name,
                                strategy.version,
                                "failed",
                                (),
                                (),
                                (perf_counter() - started) * 1000,
                                selection.input_count.tokens,
                                selection.input_count.tokens,
                                type(exc).__name__,
                            )
                        )
                    )
                    raise
                trial_rules = constraints(deepcopy(trial), s.candidate_policies)
                for key in rules.keys() & trial_rules.keys():
                    if rules[key] == Rule.OMIT and trial_rules[key] == Rule.REQUIRE:
                        raise ContextError("Reintroduced omitted material")
                    if (
                        rules[key] in (Rule.REQUIRE, Rule.OMIT)
                        or trial_rules[key] is None
                    ):
                        trial_rules[key] = rules[key]
                for target, parents in mapping.items():
                    for r in (Rule.REQUIRE, Rule.PREFER):
                        if any(rules[i] == r for i in parents):
                            if trial_rules[target] == Rule.OMIT:
                                raise ContextError("Conflicting replacement policy")
                            trial_rules[target] = r
                            break
                other = choose(trial, trial_rules)

                def score(sel, parents):
                    covered = {
                        i
                        for c in sel.selected
                        for i in parents.get(c.candidate_id, (c.candidate_id,))
                    }
                    return (
                        sel.rejection is None,
                        sum(rules[i] == Rule.PREFER for i in covered),
                        len(covered),
                        -sel.input_count.tokens,
                    )

                better = bool(mapping) and score(other, mapping) > score(selection, {})
                reports.append(
                    CompressionReport(
                        strategy.name,
                        strategy.version,
                        "applied" if better else "no_benefit" if mapping else "skipped",
                        tuple(i for ids in mapping.values() for i in ids),
                        tuple(mapping),
                        (perf_counter() - started) * 1000,
                        selection.input_count.tokens,
                        other.input_count.tokens,
                        same_material_savings=count(items).tokens - count(trial).tokens,
                    )
                )
                if better:
                    items, rules, selection = trial, trial_rules, other
                    sources.update(mapping)
                    changed = True
            if not changed:
                break
        selection = replace(
            selection,
            omitted=(
                *selection.omitted,
                *(OmittedCandidate(i, OmissionReason.DUPLICATE) for i in aliases),
            ),
        )
        await ensure_active()
        if selection.rejection:
            check = (
                None
                if selection.rejection == Reject.MISSING_REQUIRED_MATERIAL
                else budget.preflight(selection.input_count)
            )
            return ContextBuildRejected(selection.rejection, check, report(selection))
        request = render(selection.selected)
        actual = measure(request)
        if actual != selection.input_count or not budget.preflight(actual).fits:
            raise ContextError("Invalid final request budget")
        await ensure_active()
        return PreparedModelRequest(
            request,
            actual,
            budget,
            report(selection, project(selection.selected).references),
        )
