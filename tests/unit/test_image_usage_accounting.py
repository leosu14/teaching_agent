"""Image generations settled from the usage the vendor reports (GPT image models): IMAGE_PRICE_PER_IMAGE is only the
pre-call reservation of one image's output, and the attempt is charged the greater of that reservation and its
reported tokens at IMAGE_OUTPUT_PRICE_PER_MTOK and IMAGE_INPUT_PRICE_PER_MTOK (app/providers/managed.py).

What is proven here, on both spend stores: the reservation is still made before anything is sent and refuses what
does not fit (the USD cap and the run-wide image count); normal usage is charged once (the reservation is replaced,
never added to); usage that is missing or malformed is charged the whole reservation, never $0, and flagged; usage
that costs more than the reservation is charged in full, flagged, and stops further work once it takes the run past
its cap; the ledger never records less than the reported usage costs. Test prices, not vendor rates."""

from __future__ import annotations

import pytest

from app.config.billing import billing_problems
from app.observability.budget import BudgetExceededError
from app.observability.events import EventBus
from app.observability.scope import ExecutionScope, UsageLedger, active_scope
from app.observability.spend import TOTAL_SCOPE, task_account
from app.providers.core.errors import ProviderInvalidRequest
from app.providers.image.base import ProviderImageRequest
from app.providers.image.mock import MockImageGenerationProvider
from app.providers.managed import TOKENS_PER_REQUEST, ManagedImageGenerationProvider, reported_tokens
from app.schemas.events import Event, EventType
from app.schemas.spend import SpendState
from app.schemas.usage import BudgetDefaults, TaskBudget
from tests.unit.test_spend_run_cap import invoker, production, store  # noqa: F401 - the two spend stores

PRICE_PER_IMAGE = 0.06  # the reservation of one image's output
INPUT_PER_MTOK = 5.0
OUTPUT_PER_MTOK = 30.0
PROMPT = "A friendly market stall in Madrid, two people greeting each other"
BOUND = len(PROMPT.encode("utf-8")) + TOKENS_PER_REQUEST
RESERVED = round(PRICE_PER_IMAGE + BOUND * INPUT_PER_MTOK / 1_000_000, 6)


def micro(usd: float) -> int:
    return int(round(usd * 1_000_000))


class Reporting(MockImageGenerationProvider):
    """The mock image provider answering with a vendor usage object (or none), as the OpenAI adapter keeps it; it
    counts what was sent and can refuse the request as the vendor would (a 400: never billed)."""

    def __init__(self, usage: object = None, *, refuse: bool = False) -> None:
        super().__init__()
        self.usage, self.refuse, self.sent = usage, refuse, 0

    async def generate(self, request):
        self.sent += 1
        if self.refuse:
            raise ProviderInvalidRequest("quality not supported", provider=self.name, status=400)
        image = await super().generate(request)
        if self.usage is None:
            return image
        return image.model_copy(update={"metadata": {**image.metadata, "vendor_usage": self.usage}})


class Run:
    """One task account under a run-wide cap (USD and, optionally, an image count), and its events."""

    def __init__(self, store, *, usd: float = 1.0, images: int | None = None) -> None:  # noqa: F811
        self.store = store
        defaults = BudgetDefaults(total=TaskBudget(max_cost_usd=usd, max_generated_images=images))
        account = task_account(store, defaults, task_id="t1", learner_id=None, budget=None, fence=None)
        self.events: list[Event] = []
        bus = EventBus()
        bus.subscribe(self.events.append)
        self.scope = ExecutionScope(events=bus, usage=UsageLedger(account=account), task_id="t1")
        self.invoker = invoker()

    def provider(self, vendor: Reporting, *, output: float | None = OUTPUT_PER_MTOK) -> ManagedImageGenerationProvider:
        return ManagedImageGenerationProvider([vendor], self.invoker, price_per_image=PRICE_PER_IMAGE,
                                              input_price_per_mtok=INPUT_PER_MTOK, output_price_per_mtok=output)

    async def generate(self, provider: ManagedImageGenerationProvider):
        with active_scope(self.scope):
            return await provider.generate(ProviderImageRequest(prompt=PROMPT, width=512, height=512))

    def entries(self, state: SpendState = SpendState.SETTLED) -> list:
        return [e for e in self.store.entries(task_id="t1") if e.capability == "image" and e.state == state]

    def total(self, metric: str = "cost_microusd") -> tuple[int, int]:
        t = self.store.totals([TOTAL_SCOPE]).get(TOTAL_SCOPE, {}).get(metric)
        return (t.reserved, t.settled) if t else (0, 0)

    def of(self, kind: str) -> list[Event]:
        return [e for e in self.events if e.type == kind]


# --- normal usage ------------------------------------------------------------------------------------------------------


async def test_normal_usage_is_charged_once_at_the_reservation_with_its_tokens_recorded(store) -> None:  # noqa: F811
    run = Run(store)
    vendor = Reporting({"input_tokens": 40, "output_tokens": 1_000, "total_tokens": 1_040,
                        "input_tokens_details": {"text_tokens": 40, "image_tokens": 0}})
    await run.generate(run.provider(vendor))
    [entry] = run.entries()
    measured = 1_000 * OUTPUT_PER_MTOK / 1e6 + 40 * INPUT_PER_MTOK / 1e6  # 0.0302 < the reservation
    assert entry.estimated_cost_microusd == micro(RESERVED)  # what was reserved before sending
    assert entry.final_cost_microusd == micro(max(RESERVED, measured)) == micro(RESERVED)
    assert entry.cost_source == "priced" and entry.reported["output_tokens"] == 1_000
    assert entry.reported["input_tokens"] == 40 and entry.reported["image_count"] == 1
    assert run.total() == (0, micro(RESERVED))  # the reservation was replaced, not added to
    assert run.of(EventType.SPEND_OVERRUN) == [] and run.of(EventType.SPEND_USAGE_MISSING) == []


# --- missing or malformed usage --------------------------------------------------------------------------------------


@pytest.mark.parametrize("usage", [
    None,                                              # no usage object at all
    "1000 tokens",                                     # not an object
    {},                                                # no fields
    {"input_tokens": 40},                              # no output tokens
    {"input_tokens": 40, "output_tokens": "1000"},     # a string
    {"input_tokens": 40, "output_tokens": 1000.0},     # a float
    {"input_tokens": 40, "output_tokens": True},       # a bool is not a count
    {"input_tokens": 40, "output_tokens": -5},         # negative
    {"input_tokens": 40, "output_tokens": 0},          # a generated image is never free
    {"input_tokens": 40, "output_tokens": None},
])
async def test_missing_or_malformed_usage_is_charged_the_whole_reservation_and_flagged(store, usage) -> None:  # noqa: F811
    run = Run(store)
    await run.generate(run.provider(Reporting(usage)))
    [entry] = run.entries()
    assert entry.final_cost_microusd == micro(RESERVED) > 0  # never $0
    assert entry.cost_source == "estimate"  # the ledger's own flag: no usable usage came back
    assert "output_tokens" not in (entry.reported or {})
    assert run.total() == (0, micro(RESERVED))
    [flag] = run.of(EventType.SPEND_USAGE_MISSING)
    assert flag.data["entry_id"] == entry.entry_id and flag.data["reserved_usd"] == pytest.approx(RESERVED)
    assert run.of(EventType.SPEND_OVERRUN) == []


def test_only_a_non_negative_integer_is_a_reported_count() -> None:
    assert reported_tokens({"output_tokens": 7}, "output_tokens") == 7
    assert reported_tokens({"output_tokens": 0}, "output_tokens") == 0
    for bad in ({"output_tokens": "7"}, {"output_tokens": 7.0}, {"output_tokens": False}, {"output_tokens": -1},
                {}, None, [7], "7"):
        assert reported_tokens(bad, "output_tokens") is None


async def test_a_malformed_input_count_is_priced_at_the_prompt_bound(store) -> None:  # noqa: F811
    run = Run(store)
    await run.generate(run.provider(Reporting({"input_tokens": "lots", "output_tokens": 3_000})))
    [entry] = run.entries()
    measured = round(3_000 * OUTPUT_PER_MTOK / 1e6 + BOUND * INPUT_PER_MTOK / 1e6, 6)  # the bound, never less
    assert entry.final_cost_microusd == micro(max(RESERVED, measured)) and "input_tokens" not in entry.reported


# --- unexpectedly high usage, and the overshoot after the call ------------------------------------------------------


async def test_usage_above_the_reservation_is_charged_in_full_and_flagged(store) -> None:  # noqa: F811
    run = Run(store)
    await run.generate(run.provider(Reporting({"input_tokens": 40, "output_tokens": 5_000})))
    [entry] = run.entries()
    measured = round(5_000 * OUTPUT_PER_MTOK / 1e6 + 40 * INPUT_PER_MTOK / 1e6, 6)  # 0.1502 > 0.06 reserved
    assert entry.final_cost_microusd == micro(measured) > entry.estimated_cost_microusd == micro(RESERVED)
    assert entry.cost_source == "priced" and run.total() == (0, micro(measured))
    [flag] = run.of(EventType.SPEND_OVERRUN)
    assert flag.data["charged_usd"] == pytest.approx(measured) and flag.data["reserved_usd"] == pytest.approx(RESERVED)


async def test_an_overrun_past_the_cap_is_recorded_then_stops_all_further_paid_work(store) -> None:  # noqa: F811
    """The application cap cannot un-send a call: the one image that overran is recorded at its real cost (the total
    ends above the cap by that overrun), the work stops at that response, and nothing more is sent."""
    run = Run(store, usd=0.10)  # the 0.06 reservation fits; the image then reports 0.15
    vendor = Reporting({"input_tokens": 40, "output_tokens": 5_000})
    provider = run.provider(vendor)
    with pytest.raises(BudgetExceededError) as stopped:
        await run.generate(provider)
    assert stopped.value.scope == "total" and vendor.sent == 1
    measured = round(5_000 * OUTPUT_PER_MTOK / 1e6 + 40 * INPUT_PER_MTOK / 1e6, 6)
    [entry] = run.entries()
    assert entry.final_cost_microusd == micro(measured) and run.total() == (0, micro(measured))  # above the cap
    assert len(run.of(EventType.SPEND_OVERRUN)) == 1
    with pytest.raises(BudgetExceededError):  # the next image is refused before it is sent
        await run.generate(provider)
    assert vendor.sent == 1 and run.total() == (0, micro(measured))


# --- reservation and image-count exhaustion, before anything is sent ------------------------------------------------


async def test_a_reservation_that_does_not_fit_the_cap_is_refused_before_sending(store) -> None:  # noqa: F811
    run = Run(store, usd=0.05)  # below one image's 0.06 reservation
    vendor = Reporting({"input_tokens": 40, "output_tokens": 10})
    with pytest.raises(BudgetExceededError) as refused:
        await run.generate(run.provider(vendor))
    assert vendor.sent == 0 and refused.value.scope == "total" and run.total() == (0, 0)
    assert [e.data["budget"] for e in run.of(EventType.BUDGET_EXHAUSTED)] == ["total"]


async def test_the_run_wide_image_count_refuses_the_next_attempt_failed_ones_included(store) -> None:  # noqa: F811
    run = Run(store, images=2)
    refused_by_vendor = Reporting(refuse=True)
    with pytest.raises(ProviderInvalidRequest):  # sent, never billed ($0), but it is an image attempt
        await run.generate(run.provider(refused_by_vendor))
    good = Reporting({"input_tokens": 40, "output_tokens": 1_000})
    await run.generate(run.provider(good))
    with pytest.raises(BudgetExceededError) as refused:
        await run.generate(run.provider(good))
    assert refused.value.scope == "total" and (refused_by_vendor.sent, good.sent) == (1, 1)
    assert run.total("generated_images") == (0, 2)
    assert run.total() == (0, micro(RESERVED))  # the refused request cost nothing; the good one its reservation
    assert len(run.entries(SpendState.FAILED)) == 1


# --- reconciliation ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("input_tokens", "output_tokens"), [
    (0, 1), (40, 1_000), (40, 1_999), (BOUND, 2_000), (40, 2_001), (500, 4_160), (40, 30_000)])
async def test_the_charge_is_the_greater_of_the_reservation_and_the_reported_cost(
        store, input_tokens: int, output_tokens: int) -> None:  # noqa: F811
    run = Run(store, usd=5.0)
    await run.generate(run.provider(Reporting({"input_tokens": input_tokens, "output_tokens": output_tokens})))
    [entry] = run.entries()
    measured = round(output_tokens * OUTPUT_PER_MTOK / 1e6 + input_tokens * INPUT_PER_MTOK / 1e6, 6)
    assert entry.final_cost_microusd == micro(max(RESERVED, measured))
    assert entry.final_cost_microusd >= micro(measured)  # never less than the reported usage costs
    assert entry.final_cost_microusd >= entry.estimated_cost_microusd  # nor less than was reserved
    assert run.total() == (0, entry.final_cost_microusd)  # charged once
    assert bool(run.of(EventType.SPEND_OVERRUN)) == (micro(measured) > micro(RESERVED))


async def test_several_images_add_up_to_exactly_their_charges(store) -> None:  # noqa: F811
    run = Run(store, usd=5.0, images=6)
    for usage in ({"input_tokens": 40, "output_tokens": 800}, None, {"input_tokens": 40, "output_tokens": 4_000}):
        await run.generate(run.provider(Reporting(usage)))
    entries = run.entries()
    assert len(entries) == 3 and run.total() == (0, sum(e.final_cost_microusd for e in entries))
    assert run.total("generated_images") == (0, 3)
    assert sorted(e.cost_source for e in entries) == ["estimate", "priced", "priced"]


async def test_without_an_output_price_an_image_is_priced_per_image_as_before(store) -> None:  # noqa: F811
    """DALL·E and the mock providers: billed per image, so no output tokens are read, and a missing usage object is
    not a problem (the configured price is the bill)."""
    run = Run(store)
    await run.generate(run.provider(Reporting({"input_tokens": 40, "output_tokens": 99_999}), output=None))
    await run.generate(run.provider(Reporting(None), output=None))
    first, second = run.entries()
    assert first.final_cost_microusd == micro(PRICE_PER_IMAGE + 40 * INPUT_PER_MTOK / 1e6)
    assert second.final_cost_microusd == micro(RESERVED) and {first.cost_source, second.cost_source} == {"priced"}
    assert run.of(EventType.SPEND_USAGE_MISSING) == [] and run.of(EventType.SPEND_OVERRUN) == []


# --- startup -------------------------------------------------------------------------------------------------------


def test_a_gpt_image_model_under_the_cap_needs_an_output_price() -> None:
    def problems(model: str, output: float | None) -> list[str]:
        return billing_problems(tts_chain=["mock"], tts_model=None, image_chain=["openai"], image_model=model,
                                image_quality="low" if model.startswith("gpt") else "standard",
                                image_size="1024x1024", image_input_price_per_mtok=5.0,
                                image_output_price_per_mtok=output)

    assert any("IMAGE_OUTPUT_PRICE_PER_MTOK is not set" in p for p in problems("gpt-image-2.6-sunburst", None))
    assert problems("gpt-image-2.6-sunburst", 30.0) == []
    assert problems("dall-e-3", None) == []  # billed per image: no output tokens to price
    zero = billing_problems(tts_chain=["mock"], tts_model=None, image_chain=["openai"],
                            image_model="gpt-image-2.6-sunburst", image_quality="low", image_size="1024x1024",
                            image_input_price_per_mtok=5.0, image_output_price_per_mtok=30.0, image_price_per_image=0.0)
    assert any("IMAGE_PRICE_PER_IMAGE must be above 0" in p for p in zero)  # a $0 reservation: free on missing usage
    with pytest.raises(Exception, match="IMAGE_PRICE_PER_IMAGE must be above 0"):
        production(image_price_per_image=0.0).validate_runtime()
    with pytest.raises(Exception, match="IMAGE_OUTPUT_PRICE_PER_MTOK is not set"):
        production(image_output_price_per_mtok=None).validate_runtime()
    unc = production(image_output_price_per_mtok=None).model_copy(update={"budget_total_max_cost_usd": None})
    assert unc.cost_cap_problems() == []  # only under the cap


def test_the_run_wide_image_count_is_part_of_the_total_budget() -> None:
    capped = production().model_copy(update={"budget_total_max_generated_images": 6})
    assert capped.budget_defaults().total == TaskBudget(max_cost_usd=1.0, max_generated_images=6)
    count_only = production().model_copy(update={"budget_total_max_cost_usd": None,
                                                 "budget_total_max_generated_images": 6})
    assert count_only.budget_defaults().total == TaskBudget(max_generated_images=6)
    assert production().budget_defaults().total == TaskBudget(max_cost_usd=1.0)
