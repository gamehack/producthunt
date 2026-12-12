"""Research citations are verified before checkpointing or producing READY."""
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from qjai_producthunt.pipeline import DailyPipeline
from qjai_producthunt.runtimes import DemoRuntime, OpenAIAgentRuntime
from qjai_producthunt.schemas import Evidence, Product, ResearchReport
from qjai_producthunt.settings import Settings
from qjai_producthunt.storage import StepStore


DAY = date(2026, 10, 25)
RUN_ID = "producthunt:v1:openai:2026-10-25"
PRODUCT_ID = "fixture-a"
ALLOWED_URL = "https://fixture.invalid/first-party"
OTHER_URL = "https://fixture.invalid/not-collected"
LEGACY = f"research:api_fallback_v3:{PRODUCT_ID}"
VERIFIED = f"research:api_fallback_v3:verified_citations_v1:{PRODUCT_ID}"


class LocalProductSource:
    async def top20(self, day):
        return [Product(external_id=PRODUCT_ID, rank=1, name="Offline AI example")]


class LocalEvidenceCollector:
    async def collect(self, product):
        return [Evidence(url=ALLOWED_URL, title="Synthetic", excerpt="Test fixture")]


class ScriptedRuntime(OpenAIAgentRuntime):
    """Exercise the production branch with no credentials, network or SDK calls."""

    def __init__(self, research_responses):
        self.research_responses = list(research_responses)
        self.calls = []

    async def generate(self, task, output_type):
        self.calls.append(task)
        if output_type is ResearchReport:
            update = self.research_responses.pop(0)
            if isinstance(update, Exception):
                raise update
            return ResearchReport.model_validate({**_report(), **update})
        return await DemoRuntime().generate(task, output_type)


def _report(**overrides):
    return {
        "product_id": PRODUCT_ID, "summary": "Offline AI example",
        "audience": "unknown", "pain_point": "unknown", "pricing": "unknown",
        "business_model": "unknown", "competitive_advantage": "unknown",
        "opportunity": "fixture", "risks": "fixture", "source_urls": [ALLOWED_URL],
        **overrides,
    }


def _pipeline(tmp_path: Path, monkeypatch, responses):
    cfg = replace(
        Settings.load(tmp_path / "missing.env"), source="producthunt",
        database_path=tmp_path / "steps.sqlite", output_dir=tmp_path / "out",
    )
    ready = []
    monkeypatch.setattr("qjai_producthunt.pipeline.autosync_enabled", lambda: True)
    monkeypatch.setattr(
        "qjai_producthunt.pipeline.sync_article",
        lambda **payload: (ready.append(payload) or {"result": "fixture"}),
    )
    return DailyPipeline(
        cfg, ScriptedRuntime(responses), LocalProductSource(),
        LocalEvidenceCollector(), StepStore(cfg.database_path),
    ), ready


def _research(pipeline):
    return [t for t in pipeline.runtime.calls if t.name == "product-research"]


@pytest.mark.asyncio
async def test_valid_response_is_checkpointed_and_resume_needs_no_model_calls(tmp_path, monkeypatch):
    pipeline, ready = _pipeline(tmp_path, monkeypatch, [{}])
    assert (await pipeline.run(DAY)).researched_products == 1
    assert len(_research(pipeline)) == 1
    assert pipeline.store.read(RUN_ID, VERIFIED)["source_urls"] == [ALLOWED_URL]
    assert pipeline.store.read(RUN_ID, LEGACY) is None
    assert ready[0]["source_key"] == "producthunt:2026-10-25"
    calls = len(pipeline.runtime.calls)
    await pipeline.run(DAY)
    assert len(pipeline.runtime.calls) == calls


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"source_urls": [ALLOWED_URL, OTHER_URL]},
    {"product_id": "unexpected-id"},
])
async def test_invalid_first_response_is_repaired_once_using_same_input(tmp_path, monkeypatch, bad):
    pipeline, ready = _pipeline(tmp_path, monkeypatch, [bad, {}])
    await pipeline.run(DAY)
    first, retry = _research(pipeline)
    assert first.payload == retry.payload
    assert retry.payload["evidence"][0]["url"] == ALLOWED_URL
    assert OTHER_URL not in repr(retry.payload) and "unexpected-id" not in retry.instructions
    assert first.instructions != retry.instructions
    assert pipeline.store.read(RUN_ID, VERIFIED)["product_id"] == PRODUCT_ID
    assert pipeline.store.read(RUN_ID, VERIFIED)["source_urls"] == [ALLOWED_URL]
    assert len(ready) == 1


@pytest.mark.asyncio
async def test_still_invalid_never_checkpoints_or_writes_article_and_ready(tmp_path, monkeypatch):
    bad_url = {"source_urls": [OTHER_URL]}
    pipeline, ready = _pipeline(tmp_path, monkeypatch, [bad_url, {"product_id": "still-bad"}])
    with pytest.raises(ValueError, match="Research report.*after two attempts"):
        await pipeline.run(DAY)
    assert len(_research(pipeline)) == 2
    assert pipeline.store.read(RUN_ID, VERIFIED) is None
    assert pipeline.store.read(RUN_ID, LEGACY) is None
    assert pipeline.store.read(RUN_ID, "article:cutoff60_v4") is None
    assert ready == [] and not pipeline.settings.output_dir.exists()


@pytest.mark.asyncio
async def test_unverified_legacy_checkpoint_does_not_trap_next_run(tmp_path, monkeypatch):
    pipeline, ready = _pipeline(tmp_path, monkeypatch, [{}])
    bad = _report(source_urls=[OTHER_URL])
    pipeline.store.save(RUN_ID, LEGACY, bad)
    await pipeline.run(DAY)
    assert len(_research(pipeline)) == 1
    assert pipeline.store.read(RUN_ID, LEGACY) == bad
    assert pipeline.store.read(RUN_ID, VERIFIED)["source_urls"] == [ALLOWED_URL]
    assert len(ready) == 1


@pytest.mark.asyncio
async def test_valid_legacy_research_reuses_verified_same_evidence(tmp_path, monkeypatch):
    pipeline, ready = _pipeline(tmp_path, monkeypatch, [])
    pipeline.store.save(RUN_ID, LEGACY, _report())
    await pipeline.run(DAY)
    assert not _research(pipeline)
    assert pipeline.store.read(RUN_ID, VERIFIED)["source_urls"] == [ALLOWED_URL]
    assert len(ready) == 1


@pytest.mark.asyncio
async def test_verified_checkpoint_is_revalidated_and_never_published_if_invalid(tmp_path, monkeypatch):
    pipeline, ready = _pipeline(tmp_path, monkeypatch, [])
    pipeline.store.save(RUN_ID, VERIFIED, _report(source_urls=[OTHER_URL]))
    with pytest.raises(ValueError, match="URL absent from collected evidence"):
        await pipeline.run(DAY)
    assert not _research(pipeline)
    assert ready == [] and not pipeline.settings.output_dir.exists()


@pytest.mark.asyncio
async def test_runtime_failure_does_not_trigger_citation_repair(tmp_path, monkeypatch):
    pipeline, ready = _pipeline(tmp_path, monkeypatch, [RuntimeError("provider unavailable")])
    with pytest.raises(RuntimeError, match="provider unavailable"):
        await pipeline.run(DAY)
    assert len(_research(pipeline)) == 1
    assert pipeline.store.read(RUN_ID, VERIFIED) is None and ready == []
