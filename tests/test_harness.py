"""Comprehensive tests for FermiLink's Pi-style interactive scientific agent harness."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

import httpx
import pytest

from fermilink import cli
from fermilink.harness.backends import (
    AnthropicApiBackend,
    CliHarnessBackend,
    GeminiApiBackend,
    OpenAICompatApiBackend,
    ToolSchema,
)
from fermilink.harness.commands import dispatch_slash_command
from fermilink.harness.config import (
    HarnessConfig,
    load_harness_config,
    parse_model_spec,
    resolve_api_credentials,
    save_harness_config,
    save_stored_auth,
)
from fermilink.harness.loop import HarnessRuntime
from fermilink.harness.prompt import (
    build_minimal_system_prompt,
    discover_scientific_skills,
)
from fermilink.harness.session import HarnessSession, TrackedJob
from fermilink.harness.tools import job_wait as jw
from fermilink.harness.tools import (
    BashTool,
    EditTool,
    JobWaitTool,
    PeerAgentsTool,
    ReadTool,
    ToolContext,
    WebSearchTool,
    WriteTool,
)
from fermilink.harness.types import (
    ChatMessage,
    StreamEvent,
    TokenUsage,
    ToolResultBlock,
    estimate_cost_usd,
    format_compact_tokens,
)


@pytest.fixture(autouse=True)
def _isolated_fermilink_home(tmp_path: Path, monkeypatch) -> None:
    """Keep every test away from the real `~/.fermilink` (tests may still set their own)."""
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink-isolated"))


def _sse_response(events: list[tuple[str | None, str]]) -> httpx.Response:
    chunks: list[str] = []
    for ev_name, data in events:
        if ev_name:
            chunks.append(f"event: {ev_name}\n")
        chunks.append(f"data: {data}\n\n")
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join(chunks).encode("utf-8"),
    )


# ---------------------------------------------------------------------------
# 1. Telemetry, Pricing, Config & Session Tree
# ---------------------------------------------------------------------------


def test_token_usage_pricing_and_compact_formatting() -> None:
    assert format_compact_tokens(842) == "842"
    assert format_compact_tokens(4250) == "4.2k"
    assert format_compact_tokens(198_400) == "198k"
    assert format_compact_tokens(1_250_000) == "1.2M"

    cost = estimate_cost_usd(
        model_id="claude-sonnet-4-6",
        input_tokens=10_000,
        output_tokens=2_000,
        cache_read_tokens=100_000,
    )
    # 10k * $3/M + 2k * $15/M + 100k * $0.30/M = 0.03 + 0.03 + 0.03 = 0.09
    assert cost == pytest.approx(0.09)

    u = TokenUsage(input_tokens=20_000, output_tokens=5_000, cache_read_tokens=80_000)
    assert u.prompt_total_tokens == 100_000
    assert u.cache_hit_percent == pytest.approx(80.0)


def test_parse_model_spec_and_auth_storage(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    auth_file = tmp_path / "harness_auth.json"

    s1 = parse_model_spec("claude-opus-4-6")
    assert s1.backend == "api"
    assert s1.provider == "anthropic"
    assert s1.model_id == "claude-opus-4-6"

    s2 = parse_model_spec("harness::codex/gpt-5.4")
    assert s2.backend == "harness"
    assert s2.provider == "codex"
    assert s2.model_id == "gpt-5.4"
    assert parse_model_spec("harness:claude/opus").spec_id == "harness::claude/opus"

    s3 = parse_model_spec("deepseek-reasoner")
    assert s3.provider == "deepseek"
    assert s3.base_url == "https://api.deepseek.com/v1"

    save_stored_auth(
        "deepseek",
        api_key="sk-ds-secret",
        base_url="https://api.deepseek.com/v1",
        auth_path=auth_file,
    )
    key, url = resolve_api_credentials(s3, auth_path=auth_file)
    assert key == "sk-ds-secret"
    assert url == "https://api.deepseek.com/v1"

    cfg_path = tmp_path / "harness.json"
    cfg = HarnessConfig(
        master=s1,
        peers=[s3, s2],
        reasoning_effort="xhigh",
        collab_mode="audit",
        pinned_packages=["maxwelllink"],
    )
    save_harness_config(cfg, config_path=cfg_path)
    loaded = load_harness_config(config_path=cfg_path, auth_path=auth_file)
    assert loaded.master.spec_id == "anthropic/claude-opus-4-6"
    assert [p.spec_id for p in loaded.peers] == [
        "deepseek/deepseek-reasoner",
        "harness::codex/gpt-5.4",
    ]
    assert loaded.reasoning_effort == "xhigh"
    assert loaded.collab_mode == "audit"


def test_session_tree_forking_jobs_and_usage_rollup(tmp_path: Path) -> None:
    sessions_root = tmp_path / "sessions"
    workspace = tmp_path / "cavity_sim"
    workspace.mkdir()

    sess = HarnessSession.create_new(workspace, sessions_root=sessions_root)
    e_u1 = sess.append_message(ChatMessage(role="user", text="Baseline cavity mode"))
    e_a1 = sess.append_message(
        ChatMessage(
            role="assistant",
            text="Converged omega_0 = 1.52 eV",
            provider="anthropic",
            model_id="claude-sonnet-4-6",
            usage=TokenUsage(input_tokens=1000, output_tokens=200, cost_usd=0.006),
        )
    )
    # Branch A: nonlinear Kerr regime
    sess.append_message(ChatMessage(role="user", text="Add chi(3) Kerr nonlinearity"))
    sess.append_message(
        ChatMessage(
            role="assistant",
            text="Kerr shift = -4 meV",
            provider="anthropic",
            model_id="claude-sonnet-4-6",
            usage=TokenUsage(input_tokens=1200, output_tokens=250, cost_usd=0.007),
        )
    )
    sess.record_peer_usage(
        spec_id="openai/gpt-5.4",
        usage=TokenUsage(input_tokens=800, output_tokens=300, cost_usd=0.005),
    )
    sess.upsert_tracked_job(
        TrackedJob(kind="slurm", job_id="98172", state="RUNNING", log_path="slurm.out")
    )

    assert len(sess.build_active_messages()) == 4
    # Fork back to baseline checkpoint e_a1 to test Hypothesis B cleanly
    assert sess.fork_to_entry(e_a1.id[:8]) is True
    sess.append_message(
        ChatMessage(role="user", text="Try plasmonic Drude pole instead")
    )
    active_after_fork = sess.build_active_messages()
    assert len(active_after_fork) == 3
    assert "Drude pole" in active_after_fork[-1].text
    assert all("Kerr" not in m.text for m in active_after_fork)

    # Reload from disk (`--continue` path)
    reloaded = HarnessSession.load_latest_or_create(
        workspace, sessions_root=sessions_root
    )
    assert [m.text for m in reloaded.build_active_messages()] == [
        m.text for m in active_after_fork
    ]
    assert len(reloaded.active_jobs_summary()) == 1
    m_tot, p_tot, by_model = reloaded.compute_usage_totals()
    assert m_tot.input_tokens == 2200
    assert p_tot.cost_usd == pytest.approx(0.005)
    assert "peer:openai/gpt-5.4" in by_model
    assert e_u1.id in [cid for cid, _r, _p in reloaded.list_branch_checkpoints()]


# ---------------------------------------------------------------------------
# 2. Direct API Streaming Backends (Anthropic, OpenAI/DeepSeek/Codex, Gemini) + CLI Harness
# ---------------------------------------------------------------------------


def test_anthropic_sse_backend_streams_thinking_tools_and_cache() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
        # Claude 4.6+ takes adaptive thinking plus an effort level, and a large output ceiling.
        assert body["thinking"]["type"] == "adaptive"
        assert "budget_tokens" not in body["thinking"]
        assert body["output_config"] == {"effort": "high"}
        assert body["max_tokens"] >= 32_000
        return _sse_response(
            [
                (
                    "message_start",
                    json.dumps(
                        {
                            "type": "message_start",
                            "message": {
                                "usage": {
                                    "input_tokens": 500,
                                    "cache_read_input_tokens": 4500,
                                    "cache_creation_input_tokens": 0,
                                }
                            },
                        }
                    ),
                ),
                (
                    "content_block_delta",
                    json.dumps(
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {
                                "type": "thinking_delta",
                                "thinking": "Checking Courant factor...",
                            },
                        }
                    ),
                ),
                (
                    "content_block_delta",
                    json.dumps(
                        {
                            "type": "content_block_delta",
                            "index": 1,
                            "delta": {"type": "text_delta", "text": "Inspecting deck."},
                        }
                    ),
                ),
                (
                    "content_block_start",
                    json.dumps(
                        {
                            "type": "content_block_start",
                            "index": 2,
                            "content_block": {
                                "type": "tool_use",
                                "id": "toolu_01",
                                "name": "read",
                            },
                        }
                    ),
                ),
                (
                    "content_block_delta",
                    json.dumps(
                        {
                            "type": "content_block_delta",
                            "index": 2,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": '{"path": "in.lmp"}',
                            },
                        }
                    ),
                ),
                (
                    "message_delta",
                    json.dumps(
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "tool_use"},
                            "usage": {"output_tokens": 120},
                        }
                    ),
                ),
            ]
        )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            backend = AnthropicApiBackend(
                parse_model_spec("anthropic/claude-sonnet-4-6"),
                api_key="sk-ant-test",
                http_client=client,
            )
            events: list[StreamEvent] = []
            res = await backend.stream_turn(
                system_prompt="Minimal scientific prompt",
                messages=[ChatMessage(role="user", text="Check LAMMPS input")],
                tools=[
                    ToolSchema(
                        name="read",
                        description="Read file",
                        parameters={"type": "object"},
                    )
                ],
                reasoning_effort="high",
                on_event=events.append,
            )
            assert res.message.thinking == "Checking Courant factor..."
            assert res.message.text == "Inspecting deck."
            assert len(res.message.tool_calls) == 1
            assert res.message.tool_calls[0].arguments == {"path": "in.lmp"}
            assert res.usage.cache_read_tokens == 4500
            assert res.usage.cache_hit_percent == pytest.approx(90.0)

    asyncio.run(_run())


def test_openai_compat_and_codex_responses_sse_backends() -> None:
    def chat_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        return _sse_response(
            [
                (
                    None,
                    json.dumps(
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "reasoning_content": "Deriving dispersion...",
                                    }
                                }
                            ]
                        }
                    ),
                ),
                (
                    None,
                    json.dumps(
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "content": "omega(k) = c*k",
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_ds1",
                                                "function": {
                                                    "name": "bash",
                                                    "arguments": '{"command":"pytest"}',
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 1000,
                                "completion_tokens": 250,
                                "prompt_cache_hit_tokens": 600,
                            },
                        }
                    ),
                ),
                (None, "[DONE]"),
            ]
        )

    def responses_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/responses")
        return _sse_response(
            [
                (
                    None,
                    json.dumps(
                        {
                            "type": "response.reasoning_summary_text.delta",
                            "delta": "Planning FDTD grid...",
                        }
                    ),
                ),
                (
                    None,
                    json.dumps(
                        {
                            "type": "response.output_text.delta",
                            "delta": "Grid dx=5nm ready.",
                        }
                    ),
                ),
                (
                    None,
                    json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "usage": {
                                    "input_tokens": 2000,
                                    "output_tokens": 300,
                                    "input_tokens_details": {"cached_tokens": 1500},
                                    "output_tokens_details": {"reasoning_tokens": 180},
                                }
                            },
                        }
                    ),
                ),
            ]
        )

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(chat_handler)
        ) as client:
            ds = OpenAICompatApiBackend(
                parse_model_spec("deepseek/deepseek-reasoner"),
                api_key="sk-ds",
                http_client=client,
            )
            r1 = await ds.stream_turn(
                system_prompt="Sci prompt",
                messages=[ChatMessage(role="user", text="Derive dispersion")],
                tools=[],
            )
            assert r1.message.thinking == "Deriving dispersion..."
            assert r1.message.text == "omega(k) = c*k"
            assert r1.message.tool_calls[0].name == "bash"
            assert r1.usage.input_tokens == 400
            assert r1.usage.cache_read_tokens == 600

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(responses_handler)
        ) as client2:
            codex_api = OpenAICompatApiBackend(
                parse_model_spec("openai/codex-mini"),
                api_key="sk-oa",
                http_client=client2,
            )
            r2 = await codex_api.stream_turn(
                system_prompt="Sci prompt",
                messages=[ChatMessage(role="user", text="Check dx")],
                tools=[],
            )
            assert r2.message.thinking == "Planning FDTD grid..."
            assert r2.message.text == "Grid dx=5nm ready."
            assert r2.usage.cache_read_tokens == 1500
            assert r2.usage.reasoning_tokens == 180

    asyncio.run(_run())


def test_gemini_sse_backend_handles_thoughts_and_function_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert ":streamGenerateContent" in str(request.url)
        return _sse_response(
            [
                (
                    None,
                    json.dumps(
                        {
                            "candidates": [
                                {
                                    "content": {
                                        "parts": [
                                            {
                                                "thought": True,
                                                "text": "Checking symmetry...",
                                                "thoughtSignature": "sig_abc",
                                            },
                                            {
                                                "functionCall": {
                                                    "name": "web_search",
                                                    "args": {
                                                        "query": "PySCF DFT grid",
                                                        "source": "arxiv",
                                                    },
                                                },
                                                "thoughtSignature": "sig_abc",
                                            },
                                        ]
                                    },
                                    "finishReason": "STOP",
                                }
                            ],
                            "usageMetadata": {
                                "promptTokenCount": 900,
                                "cachedContentTokenCount": 400,
                                "candidatesTokenCount": 80,
                                "thoughtsTokenCount": 120,
                            },
                        }
                    ),
                )
            ]
        )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gem = GeminiApiBackend(
                parse_model_spec("gemini/gemini-2.5-pro"),
                api_key="gem-key",
                http_client=client,
            )
            res = await gem.stream_turn(
                system_prompt="Sci prompt",
                messages=[ChatMessage(role="user", text="Search PySCF docs")],
                tools=[
                    ToolSchema(
                        name="web_search",
                        description="Search",
                        parameters={
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {"query": {"type": "string"}},
                        },
                    )
                ],
            )
            assert res.message.thinking == "Checking symmetry..."
            assert res.message.tool_calls[0].name == "web_search"
            assert res.message.tool_calls[0].thought_signature == "sig_abc"
            assert res.usage.input_tokens == 500
            assert res.usage.cache_read_tokens == 400
            assert res.usage.output_tokens == 200

    asyncio.run(_run())


def test_cli_harness_backend_wraps_local_binary_and_injects_job_wait_shim(
    tmp_path: Path, monkeypatch
) -> None:
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, os, shutil\n"
        "has_shim = shutil.which('fermilink-job-wait') is not None\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': f'CLI harness ok (shim={has_shim})'}}))\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1200, 'cached_input_tokens': 900, 'output_tokens': 85}}))\n",
        encoding="utf-8",
    )
    os.chmod(fake_codex, 0o755)
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))
    monkeypatch.setenv("FERMILINK_CODEX_BIN", str(fake_codex))

    async def _run() -> None:
        backend = CliHarnessBackend(parse_model_spec("harness:codex"), cwd=tmp_path)
        res = await backend.stream_turn(
            system_prompt="Minimal prompt",
            messages=[ChatMessage(role="user", text="Test local harness")],
            tools=[],
        )
        assert "CLI harness ok (shim=True)" in res.message.text
        assert res.usage.is_harness_or_sub is True
        assert res.usage.input_tokens == 300
        assert res.usage.cache_read_tokens == 900
        assert res.usage.output_tokens == 85

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Minimal Prompt, Progressive Skill Discovery & All Scientific Tools
# ---------------------------------------------------------------------------


def test_minimal_prompt_and_progressive_package_skill_discovery(
    tmp_path: Path, monkeypatch
) -> None:
    scipkg_root = tmp_path / "scipkg"
    monkeypatch.setenv("FERMILINK_SCIPKG_ROOT", str(scipkg_root))

    pkg_src = tmp_path / "meep-pkg"
    skill_dir = pkg_src / "skills" / "meep-fdtd"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: meep-fdtd\ndescription: FDTD electromagnetic wave recipes with PML.\n---\n# Body\nFull 5000 lines...",
        encoding="utf-8",
    )
    assert (
        cli.main(["install", "meep", "--local-path", str(pkg_src), "--activate"]) == 0
    )

    workspace = tmp_path / "ws"
    workspace.mkdir()
    # By default (`pinned_packages` empty -> pkg: off), ZERO skills/packages XML is injected!
    skills_off, active_off, extra_off = discover_scientific_skills(
        cwd=workspace, pinned_packages=[], scipkg_root=scipkg_root
    )
    assert skills_off == []
    assert active_off == []
    assert extra_off == []
    prompt_off = build_minimal_system_prompt(
        cwd=workspace,
        tool_summaries=[("read", "Read files"), ("job_wait", "Wait on PID/SLURM")],
        skills=skills_off,
    )
    assert "<available_skills>" not in prompt_off
    assert "<active_packages>" not in prompt_off

    # When `meep` is selected via `/pkg`, its skill index is loaded cleanly
    skills, active_pkgs, _extra = discover_scientific_skills(
        cwd=workspace, pinned_packages=["meep"], scipkg_root=scipkg_root
    )
    assert active_pkgs == ["meep"]
    assert len(skills) == 1
    assert skills[0].name == "meep-fdtd"

    prompt = build_minimal_system_prompt(
        cwd=workspace,
        tool_summaries=[("read", "Read files"), ("job_wait", "Wait on PID/SLURM")],
        skills=skills,
    )
    assert "<available_skills>" in prompt
    assert "meep-fdtd" in prompt
    assert "Full 5000 lines" not in prompt
    assert len(prompt) < 2200


def test_read_write_edit_and_bash_hpc_guardrail_tools(
    tmp_path: Path, monkeypatch
) -> None:
    ctx = ToolContext(cwd=tmp_path, hpc_active=True)
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    monkeypatch.delenv("FERMILINK_ALLOW_LOGIN_MPI", raising=False)

    async def _run() -> None:
        w = await WriteTool().execute(
            {"path": "sim/input.py", "content": "dt = 0.01\nsteps = 1000\n"}, ctx
        )
        assert not w.is_error

        e = await EditTool().execute(
            {
                "path": "sim/input.py",
                "edits": [{"oldText": "dt = 0.01", "newText": "dt = 0.005"}],
            },
            ctx,
        )
        assert not e.is_error

        r = await ReadTool().execute({"path": "sim/input.py"}, ctx)
        assert "1: dt = 0.005" in r.content

        # Read plot image (.png) -> multimodal ImageAttachment
        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        (tmp_path / "spectrum.png").write_bytes(tiny_png)
        r_img = await ReadTool().execute({"path": "spectrum.png"}, ctx)
        assert len(r_img.images) == 1
        assert r_img.images[0].media_type == "image/png"

        # HPC Login-Node Guardrail blocks accidental heavy 32-rank MPI on login node
        blocked = await BashTool().execute(
            {"command": "mpirun -np 32 ./lmp -in in.lj"}, ctx
        )
        assert blocked.is_error
        assert "HPC Login-Node Guardrail" in blocked.content

        # Normal shell commands succeed
        ok = await BashTool().execute({"command": "echo 'energy=-13.6 eV'"}, ctx)
        assert not ok.is_error
        assert "energy=-13.6 eV" in ok.content

    asyncio.run(_run())


def test_web_search_tool_arxiv_and_fetch_url(tmp_path: Path) -> None:
    arxiv_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2604.03460v1</id>
        <published>2026-04-03T00:00:00Z</published>
        <title>FermiLink: A Unified Agent Framework for Multidomain Autonomous Scientific Simulations</title>
        <summary>Autonomous multi-day simulations across laptops and HPC clusters.</summary>
        <author><name>Tao E. Li</name></author>
      </entry>
    </feed>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if "export.arxiv.org" in str(request.url):
            return httpx.Response(200, text=arxiv_xml)
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><body><script>bad()</script><h1>Solver Manual</h1><p>Use PML thickness 1.0 um.</p></body></html>",
        )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ctx = ToolContext(cwd=tmp_path, http_client=client)
            tool = WebSearchTool()
            r1 = await tool.execute(
                {"query": "FermiLink", "source": "arxiv", "max_results": 3}, ctx
            )
            assert not r1.is_error
            assert "arXiv" in r1.content
            assert "2604.03460" in r1.content

            r2 = await tool.execute(
                {"fetch_url": "https://example.org/manual.html"}, ctx
            )
            assert not r2.is_error
            assert "Solver Manual" in r2.content
            assert "bad()" not in r2.content

    asyncio.run(_run())


def test_job_wait_zero_token_pid_completion_and_early_divergence_wake(
    tmp_path: Path,
) -> None:
    sess = HarnessSession.create_new(tmp_path, sessions_root=tmp_path / "sessions")
    statuses: list[str] = []
    ctx = ToolContext(cwd=tmp_path, session=sess, on_status=statuses.append)
    tool = JobWaitTool()

    async def _run() -> None:
        # 1) Background PID finishes cleanly -> job_wait wakes with all_completed
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.35)"])
        res1 = await tool.execute(
            {
                "pids": [proc.pid],
                "poll_interval_sec": 0.2,
                "max_wait_sec": 5.0,
            },
            ctx,
        )
        proc.wait(timeout=2)
        payload1 = json.loads(res1.content)
        assert payload1["wake_reason"] == "all_completed"
        assert proc.pid in payload1["completed_pids"]

        # 2) Long-running PID writes NaN divergence to log -> job_wait wakes IMMEDIATELY!
        log_file = tmp_path / "diverging_scf.log"
        log_file.write_text(
            "Step 1: E = -75.41 Ha\nStep 2: E = NaN — SCF failed\n", encoding="utf-8"
        )
        proc2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            res2 = await tool.execute(
                {
                    "pids": [proc2.pid],
                    "poll_interval_sec": 0.2,
                    "max_wait_sec": 10.0,
                    "watch_files": [
                        {"path": str(log_file), "error_regex": "NaN|MPI_ABORT"}
                    ],
                },
                ctx,
            )
            assert res2.is_error is True
            payload2 = json.loads(res2.content)
            assert payload2["wake_reason"] == "log_error_detected"
            assert payload2["log_alert"]["matched"] == "NaN"
        finally:
            proc2.terminate()
            proc2.wait(timeout=2)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Multi-Provider Concurrent Peer Collaboration & End-to-End Agent Loop
# ---------------------------------------------------------------------------


def test_peer_agents_concurrent_multi_provider_consult_and_delegate(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oa-test")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-test")

    def multi_provider_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if "openai.com" in host:
            return _sse_response(
                [
                    (
                        None,
                        json.dumps(
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "content": "OpenAI: Check PML reflection < 1e-6."
                                        },
                                        "finish_reason": "stop",
                                    }
                                ],
                                "usage": {
                                    "prompt_tokens": 300,
                                    "completion_tokens": 50,
                                },
                            }
                        ),
                    ),
                    (None, "[DONE]"),
                ]
            )
        if "generativelanguage.googleapis.com" in host:
            return _sse_response(
                [
                    (
                        None,
                        json.dumps(
                            {
                                "candidates": [
                                    {
                                        "content": {
                                            "parts": [
                                                {
                                                    "text": "Gemini: Literature uses Courant S=0.5."
                                                }
                                            ]
                                        },
                                        "finishReason": "STOP",
                                    }
                                ],
                                "usageMetadata": {
                                    "promptTokenCount": 400,
                                    "candidatesTokenCount": 60,
                                },
                            }
                        ),
                    )
                ]
            )
        if "deepseek.com" in host:
            return _sse_response(
                [
                    (
                        None,
                        json.dumps(
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "content": "DeepSeek: Analytical Q-factor = omega / (2*gamma)."
                                        },
                                        "finish_reason": "stop",
                                    }
                                ],
                                "usage": {
                                    "prompt_tokens": 250,
                                    "completion_tokens": 45,
                                },
                            }
                        ),
                    ),
                    (None, "[DONE]"),
                ]
            )
        return httpx.Response(404, text="unexpected host")

    async def _run() -> None:
        sess = HarnessSession.create_new(tmp_path, sessions_root=tmp_path / "sessions")
        cfg = HarnessConfig(
            master=parse_model_spec("anthropic/claude-sonnet-4-6"),
            peers=[
                parse_model_spec("openai/gpt-5.4"),
                parse_model_spec("gemini/gemini-2.5-pro"),
                parse_model_spec("deepseek/deepseek-reasoner"),
            ],
            collab_mode="consult",
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(multi_provider_handler)
        ) as client:
            ctx = ToolContext(
                cwd=tmp_path, session=sess, config=cfg, http_client=client
            )
            tool = PeerAgentsTool()
            res = await tool.execute(
                {
                    "mode": "consult",
                    "prompt": "How should we stabilize 3D FDTD cavity ringdown?",
                    "debate_round": True,
                },
                ctx,
            )
            assert not res.is_error
            assert "OpenAI: Check PML reflection" in res.content
            assert "Gemini: Literature uses Courant" in res.content
            assert "DeepSeek: Analytical Q-factor" in res.content
            assert "Cross-Critique & Synthesis" in res.content

            # Delegate isolated trial subagent
            res_del = await tool.execute(
                {
                    "mode": "delegate",
                    "workspace": "isolated",
                    "models": ["openai/gpt-5.4"],
                    "prompt": "Propose trial mesh parameters.",
                },
                ctx,
            )
            assert not res_del.is_error
            assert "trial_dir:" in res_del.content

            _m_u, peer_u, by_model = sess.compute_usage_totals()
            assert peer_u.total_tokens > 1000
            assert "peer:openai/gpt-5.4" in by_model
            assert "peer:gemini/gemini-2.5-pro" in by_model
            assert "peer:deepseek/deepseek-reasoner" in by_model

    asyncio.run(_run())


def test_end_to_end_harness_runtime_tool_loop_slash_commands_and_footer(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oa-test")

    call_counter = {"n": 0}

    def turn_handler(request: httpx.Request) -> httpx.Response:
        if "openai.com" in request.url.host:
            return _sse_response(
                [
                    (
                        None,
                        json.dumps(
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "content": "Peer verified units (eV)."
                                        },
                                        "finish_reason": "stop",
                                    }
                                ],
                                "usage": {
                                    "prompt_tokens": 200,
                                    "completion_tokens": 40,
                                },
                            }
                        ),
                    ),
                    (None, "[DONE]"),
                ]
            )

        call_counter["n"] += 1
        if call_counter["n"] == 1:
            return _sse_response(
                [
                    (
                        "message_start",
                        json.dumps(
                            {
                                "type": "message_start",
                                "message": {
                                    "usage": {
                                        "input_tokens": 600,
                                        "cache_read_input_tokens": 2400,
                                    }
                                },
                            }
                        ),
                    ),
                    (
                        "content_block_start",
                        json.dumps(
                            {
                                "type": "content_block_start",
                                "index": 0,
                                "content_block": {
                                    "type": "tool_use",
                                    "id": "tu_write",
                                    "name": "write",
                                },
                            }
                        ),
                    ),
                    (
                        "content_block_delta",
                        json.dumps(
                            {
                                "type": "content_block_delta",
                                "index": 0,
                                "delta": {
                                    "type": "input_json_delta",
                                    "partial_json": json.dumps(
                                        {
                                            "path": "calc.py",
                                            "content": "print('E0 = -13.6 eV')\n",
                                        }
                                    ),
                                },
                            }
                        ),
                    ),
                    (
                        "message_delta",
                        json.dumps(
                            {
                                "type": "message_delta",
                                "delta": {"stop_reason": "tool_use"},
                                "usage": {"output_tokens": 90},
                            }
                        ),
                    ),
                ]
            )
        return _sse_response(
            [
                (
                    "message_start",
                    json.dumps(
                        {
                            "type": "message_start",
                            "message": {
                                "usage": {
                                    "input_tokens": 700,
                                    "cache_read_input_tokens": 2500,
                                }
                            },
                        }
                    ),
                ),
                (
                    "content_block_delta",
                    json.dumps(
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {
                                "type": "text_delta",
                                "text": "Created `calc.py` with E0 = -13.6 eV.",
                            },
                        }
                    ),
                ),
                (
                    "message_delta",
                    json.dumps(
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "end_turn"},
                            "usage": {"output_tokens": 60},
                        }
                    ),
                ),
            ]
        )

    async def _run() -> None:
        workspace = tmp_path / "project"
        workspace.mkdir()
        (workspace / "notes.txt").write_text("Hydrogen ground state", encoding="utf-8")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(turn_handler)
        ) as client:
            runtime = HarnessRuntime(
                cwd=workspace,
                config_path=tmp_path / "harness.json",
                auth_path=tmp_path / "auth.json",
                sessions_root=tmp_path / "sessions",
                http_client=client,
            )
            reply = await runtime.run_user_turn(
                "Write hydrogen script using @notes.txt"
            )
            assert reply is not None
            assert "Created `calc.py`" in reply.text
            assert (workspace / "calc.py").is_file()

            # Test `/council` slash command + footer telemetry
            outputs: list[str] = []
            c_res = await dispatch_slash_command(
                "/council Check hydrogen units",
                runtime=runtime,
                emit=outputs.append,
            )
            assert any("Peer verified units" in o for o in outputs)
            assert c_res.followup_master_prompt is not None

            # Test `/usage`, `/thinking`, `/collab`, `/memory`
            outputs.clear()
            await dispatch_slash_command(
                "/thinking xhigh", runtime=runtime, emit=outputs.append
            )
            assert runtime.config.reasoning_effort == "xhigh"

            await dispatch_slash_command(
                "/memory init", runtime=runtime, emit=outputs.append
            )
            assert runtime.memory_path is not None
            assert runtime.memory_path.is_file()
            assert (tmp_path / "sessions") in runtime.memory_path.parents
            assert not (workspace / "projects" / "memory.md").exists()

            outputs.clear()
            await dispatch_slash_command("/usage", runtime=runtime, emit=outputs.append)
            assert "Breakdown by Provider/Model:" in outputs[-1]

            l1, l2 = runtime.format_footer_lines(width=110)
            assert "project" in l1
            assert "↑1.3k" in l2
            assert "R4.9k" in l2
            assert "(+peers $" in l2
            assert "claude-sonnet-4-6 [xhigh]" in l2

    asyncio.run(_run())


def test_job_wait_slurm_transitions_and_user_interrupt(
    tmp_path: Path, monkeypatch
) -> None:
    from fermilink.harness.tools import job_wait as jw_mod

    monkeypatch.setattr(jw_mod, "_slurm_wait_tools_available", lambda: True)
    slurm_states = iter(["PENDING", "RUNNING", "COMPLETED"])

    def _fake_refresh_slurm(job_ids, monitors, *, now_monotonic, unknown_poll_limit):
        del unknown_poll_limit
        st = next(slurm_states)
        if st == "COMPLETED":
            return [], [], [], {}
        if st == "OUT_OF_MEMORY":
            return [], [(job_ids[0], st)], [], {}
        mon = jw_mod._SlurmMonitor(
            last_state=st,
            last_state_change_monotonic=now_monotonic,
            unknown_polls=0,
        )
        return list(job_ids), [], [], {job_ids[0]: mon}

    monkeypatch.setattr(jw_mod, "_refresh_slurm_monitors", _fake_refresh_slurm)

    sess = HarnessSession.create_new(tmp_path, sessions_root=tmp_path / "sessions")
    ctx = ToolContext(cwd=tmp_path, session=sess)
    tool = JobWaitTool()

    async def _run() -> None:
        res = await tool.execute(
            {
                "slurm_jobs": ["482910"],
                "poll_interval_sec": 0.2,
                "max_wait_sec": 5.0,
            },
            ctx,
        )
        assert not res.is_error
        payload = json.loads(res.content)
        assert payload["wake_reason"] == "all_completed"
        assert payload["completed_slurm_jobs"] == ["482910"]
        assert sess.tracked_jobs["slurm:482910"].state == "COMPLETED"

        # User interrupt (`abort_event`) wakes job_wait WITHOUT killing detached PID
        abort_ev = asyncio.Event()
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            ctx_abort = ToolContext(cwd=tmp_path, session=sess, abort_event=abort_ev)

            async def _trigger_abort() -> None:
                await asyncio.sleep(0.15)
                abort_ev.set()

            asyncio.create_task(_trigger_abort())
            res_int = await tool.execute(
                {"pids": [proc.pid], "poll_interval_sec": 5.0, "max_wait_sec": 30.0},
                ctx_abort,
            )
            p_int = json.loads(res_int.content)
            assert p_int["wake_reason"] == "interrupted_by_user"
            assert proc.poll() is None  # Detached simulation is still running safely!
        finally:
            proc.terminate()
            proc.wait(timeout=2)

    asyncio.run(_run())


def test_slash_commands_compaction_and_interactive_shell_escapes(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

    def compact_handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                (
                    "message_start",
                    json.dumps(
                        {
                            "type": "message_start",
                            "message": {"usage": {"input_tokens": 300}},
                        }
                    ),
                ),
                (
                    "content_block_delta",
                    json.dumps(
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {
                                "type": "text_delta",
                                "text": "### 1. Scientific Objective\nPreserve omega=2.4 eV, dx=2 nm, SLURM 9912.",
                            },
                        }
                    ),
                ),
                (
                    "message_delta",
                    json.dumps(
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "end_turn"},
                            "usage": {"output_tokens": 45},
                        }
                    ),
                ),
            ]
        )

    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        hpc_file = ws / "HPC_PROFILE.json"
        hpc_file.write_text(
            json.dumps(
                {
                    "slurm_default_partition": "gpu-a100",
                    "slurm_defaults": "--nodes=1 --gpus=4",
                    "slurm_resource_policy": "max 4h",
                }
            ),
            encoding="utf-8",
        )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(compact_handler)
        ) as client:
            rt = HarnessRuntime(
                cwd=ws,
                config_path=tmp_path / "harness.json",
                auth_path=tmp_path / "auth.json",
                sessions_root=tmp_path / "sessions",
                http_client=client,
            )
            rt.session.append_message(ChatMessage(role="user", text="Run step 1"))
            rt.session.append_message(ChatMessage(role="assistant", text="Done step 1"))

            out: list[str] = []
            await dispatch_slash_command(
                f"/hpc {hpc_file}", runtime=rt, emit=out.append
            )
            assert rt.hpc_profile_path == hpc_file.resolve()

            await dispatch_slash_command(
                "/peers add openai/gpt-5.4 math-auditor", runtime=rt, emit=out.append
            )
            assert len(rt.config.peers) == 1
            assert rt.config.peers[0].role_hint == "math-auditor"

            await dispatch_slash_command(
                "/compact preserve omega and SLURM IDs", runtime=rt, emit=out.append
            )
            active = rt.session.build_active_messages()
            assert "omega=2.4 eV" in active[0].text

            await dispatch_slash_command("/new fresh-exp", runtime=rt, emit=out.append)
            assert len(rt.session.build_active_messages()) == 0

            await dispatch_slash_command("/resume 2", runtime=rt, emit=out.append)
            assert len(rt.session.build_active_messages()) >= 2

    asyncio.run(_run())

    # Test `!command` (recorded in session) and `!!command` (local only) in interactive TUI
    answers = iter(["!echo 'recorded-in-context'", "!!echo 'ephemeral-only'", "/quit"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(answers))
    monkeypatch.chdir(tmp_path)
    assert cli.main([]) == 0
    captured = capsys.readouterr().out
    assert "recorded-in-context" in captured
    assert "ephemeral-only" in captured
    latest = HarnessSession.load_latest_or_create(tmp_path)
    msgs = latest.build_active_messages()
    assert any("recorded-in-context" in m.text for m in msgs)
    assert all("ephemeral-only" not in m.text for m in msgs)


def test_harness_claude_never_inherits_legacy_codex_model_and_supports_override(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression test: stale agent_runtime.json (gpt-5.3-codex) must NEVER leak into harness::claude."""
    fl_home = tmp_path / ".fermilink"
    fl_home.mkdir(parents=True)
    (fl_home / "agent_runtime.json").write_text(
        json.dumps(
            {
                "provider": "codex",
                "model": "gpt-5.3-codex",
                "reasoning_effort": "xhigh",
                "sandbox_policy": "bypass",
                "sandbox_mode": "workspace-write",
                "version": 1,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FERMILINK_HOME", str(fl_home))

    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "argv_str = ' '.join(sys.argv[1:-1])\n"
        "print(json.dumps({'type': 'result', 'result': f'ARGS={argv_str}'}))\n",
        encoding="utf-8",
    )
    os.chmod(fake_claude, 0o755)
    monkeypatch.setenv("FERMILINK_CLAUDE_BIN", str(fake_claude))

    async def _run() -> None:
        # 1) Default `harness::claude` passes NO `--model` flag (never leaks gpt-5.3-codex!)
        b_default = CliHarnessBackend(parse_model_spec("harness::claude"), cwd=tmp_path)
        r_default = await b_default.stream_turn(
            system_prompt="Sci prompt",
            messages=[ChatMessage(role="user", text="hello")],
            tools=[],
        )
        assert "gpt-5.3-codex" not in r_default.message.text
        assert "--model" not in r_default.message.text

        # 2) Selecting `harness::claude/opus` inside `/model` explicitly passes `--model opus`
        b_opus = CliHarnessBackend(
            parse_model_spec("harness::claude/opus"), cwd=tmp_path
        )
        r_opus = await b_opus.stream_turn(
            system_prompt="Sci prompt",
            messages=[ChatMessage(role="user", text="hello")],
            tools=[],
        )
        assert "--model opus" in r_opus.message.text

    asyncio.run(_run())


def test_interactive_two_stage_model_picker_and_accidental_dash_model_flag(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".codex" / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-6.3-astra",
                        "visibility": "list",
                        "description": "Frontier Codex model",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "model": "claude-sonnet-5-5",
                "modelSettings": {"claude-opus-5-5": {}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

    ws = tmp_path / "ws"
    ws.mkdir()
    rt = HarnessRuntime(
        cwd=ws,
        config_path=tmp_path / "harness.json",
        auth_path=tmp_path / "auth.json",
        sessions_root=tmp_path / "sessions",
    )

    # 1) Pick item 7 (`harness::codex`) -> verify item 2 is `gpt-6.3-astra` from models_cache.json!
    picker_inputs = iter(["7", "2"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(picker_inputs))
    out: list[str] = []
    asyncio.run(dispatch_slash_command("/model", runtime=rt, emit=out.append))
    assert rt.config.master.spec_id == "harness::codex/gpt-6.3-astra"

    # 2) Pick item 7 (`harness::codex`), go Back ('b'), pick item 8 (`harness::claude`) -> item 3 (`claude-opus-5-5`)!
    picker_inputs2 = iter(["7", "b", "8", "3"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(picker_inputs2))
    asyncio.run(dispatch_slash_command("/model", runtime=rt, emit=out.append))
    assert rt.config.master.spec_id == "harness::claude/claude-opus-5-5"

    # 3) Test accidental `--model gpt-5.4` typed at `fermilink>` prompt!
    session_inputs = iter(["--model openai/gpt-5.4", "/anim off", "/quit"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(session_inputs))
    monkeypatch.chdir(ws)
    assert cli.main([]) == 0
    captured = capsys.readouterr().out
    assert "Active model -> `openai/gpt-5.4`" in captured
    assert "animations disabled" in captured


def test_auto_package_discovery_only_indexes_active_package(
    tmp_path: Path, monkeypatch
) -> None:
    scipkg_root = tmp_path / "scipkg"
    monkeypatch.setenv("FERMILINK_SCIPKG_ROOT", str(scipkg_root))

    for pkg_name in ("acts", "anndata", "maxwelllink"):
        src = tmp_path / f"{pkg_name}-src"
        sdir = src / "skills" / f"{pkg_name}-core"
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {pkg_name}-core\ndescription: {pkg_name} skill\n---\nBody",
            encoding="utf-8",
        )
        flags = ["--activate"] if pkg_name == "maxwelllink" else []
        assert cli.main(["install", pkg_name, "--local-path", str(src), *flags]) == 0

    ws = tmp_path / "ws"
    ws.mkdir()
    # Unpinned (`pkg: off`) -> zero packages or skills
    assert discover_scientific_skills(cwd=ws, scipkg_root=scipkg_root) == ([], [], [])
    # Pinned (`pkg: maxwelllink`) -> only maxwelllink, zero extra_ids spam
    skills, active_ids, extra_ids = discover_scientific_skills(
        cwd=ws, pinned_packages=["maxwelllink"], scipkg_root=scipkg_root
    )
    assert active_ids == ["maxwelllink"]
    assert [s.name for s in skills] == ["maxwelllink-core"]
    assert extra_ids == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX pty arrow-key test")
def test_pty_arrow_key_interactive_selector_and_ctrl_z_quit() -> None:
    """Drive the real POSIX raw-TTY arrow-key selector (`\\x1b[B` + `\\r`) and `Ctrl+Z` (`\\x1a`) over a pty."""
    import pty
    import select
    import time

    repo_src = str(Path(__file__).resolve().parents[1] / "src")
    master_fd, slave_fd = pty.openpty()
    script = (
        "import sys\n"
        "from fermilink.harness.ui_widgets import ChoiceItem, HarnessQuitRequested, interactive_select\n"
        "items = [\n"
        "  ChoiceItem(value='harness::codex', label='harness::codex'),\n"
        "  ChoiceItem(value='harness::agy/gemini-4-neon-high', label='harness::agy/gemini-4-neon-high'),\n"
        "  ChoiceItem(value='openai/gpt-5.4', label='openai/gpt-5.4'),\n"
        "]\n"
        "picked = interactive_select('Pick Model', items)\n"
        "print('PICKED=' + str(picked), flush=True)\n"
        "try:\n"
        "  interactive_select('Second Menu', items)\n"
        "except HarnessQuitRequested:\n"
        "  print('CTRL_Z_QUIT_OK', flush=True)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_src
    env["TERM"] = "xterm-256color"
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)
    try:
        buf = b""
        sent_first = False
        sent_ctrl_z = False
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if ready:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                if not sent_first and b"Pick Model" in buf:
                    sent_first = True
                    os.write(master_fd, b"\x1b[B\r")
                if sent_first and not sent_ctrl_z and b"Second Menu" in buf:
                    sent_ctrl_z = True
                    os.write(master_fd, b"\x1a")
        proc.wait(timeout=5)
        rendered = buf.decode("utf-8", errors="replace")
        assert "PICKED=harness::agy/gemini-4-neon-high" in rendered
        assert "CTRL_Z_QUIT_OK" in rendered
    finally:
        os.close(master_fd)


def test_grayscale_compact_markdown_styler_and_thinking_separation() -> None:
    import io
    from fermilink.harness.formatting import (
        StreamingMarkdownStyler,
        render_grayscale_compact_card,
    )

    card = render_grayscale_compact_card(
        "### 1. Scientific Objective\n- Simulate `H2O` dipole moment.",
        use_color=True,
        width=80,
    )
    # Grayscale ANSI codes (`38;5;240m`, `38;5;244m`, `38;5;250m`)
    assert "\033[38;5;240m" in card
    assert "Compacted Scientific State" in card
    assert "H2O" in card

    buf = io.StringIO()
    styler = StreamingMarkdownStyler(buf, use_color=True)
    styler.write_thinking_delta("Checking Courant condition\ndt < dx / c")
    styler.write_text_delta(
        "## Dispersion Result\n- Use `dt = 0.005` in script:\n```python\ndef step(x):\n    return x + 1.5  # advance\n```\n"
    )
    styler.finish()
    rendered = buf.getvalue()
    # Thinking uses muted italic slate-gray gutter (`\033[3;38;5;243m`), distinct from prose & code
    assert "\033[3;38;5;243m" in rendered
    assert "💭 " in rendered
    # Code fence header & syntax colors present
    assert "╭─ python " in rendered
    assert "\033[38;5;176mdef" in rendered
    # Inline code pill present
    assert "\033[38;5;222m\033[48;5;236m dt = 0.005 " in rendered


def test_agy_antigravity_harness_models_and_stream_json(
    tmp_path: Path, monkeypatch
) -> None:
    from fermilink.harness.config import list_cli_harness_models

    # `harness::gemini` automatically aliases to `harness::agy`
    assert parse_model_spec("harness::gemini").spec_id == "harness::agy"
    assert (
        parse_model_spec("harness::agy/gemini-4-neon-high").spec_id
        == "harness::agy/gemini-4-neon-high"
    )

    fake_agy = tmp_path / "fake-agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'models':\n"
        "    print('Fetching available models...')\n"
        "    print('gemini-4-neon-high\\tGemini 4 Neon (High)')\n"
        "    print('gemini-4-neon-xhigh\\tGemini 4 Neon (XHigh)')\n"
        "    sys.exit(0)\n"
        "# Verify `--print` immediately precedes the prompt\n"
        "assert sys.argv[-2] == '--print', f'bad argv: {sys.argv}'\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'thinking', 'thinking_delta': 'Evaluating cavity Q...'}}))\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 'Antigravity OK'}}))\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Antigravity OK', 'usage': {'input_tokens': 4200, 'output_tokens': 30, 'thinking_tokens': 18, 'cache_read_tokens': 1000}}}))\n",
        encoding="utf-8",
    )
    os.chmod(fake_agy, 0o755)
    monkeypatch.setenv("FERMILINK_AGY_BIN", str(fake_agy))

    models = list_cli_harness_models("agy")
    model_ids = [m.spec_id for m, _d in models]
    assert "harness::agy/gemini-4-neon-high" in model_ids
    assert "harness::agy/gemini-4-neon-xhigh" in model_ids

    async def _run() -> None:
        events: list[StreamEvent] = []
        backend = CliHarnessBackend(
            parse_model_spec("harness::agy/gemini-4-neon-high"), cwd=tmp_path
        )
        res = await backend.stream_turn(
            system_prompt="Sci prompt",
            messages=[ChatMessage(role="user", text="Test agy")],
            tools=[],
            reasoning_effort="high",
            on_event=events.append,
        )
        assert res.message.text == "Antigravity OK"
        assert res.message.thinking == "Evaluating cavity Q..."
        assert any(e.kind == "thinking_delta" for e in events)
        assert res.usage.input_tokens == 4200
        assert res.usage.cache_read_tokens == 1000
        assert res.usage.reasoning_tokens == 18

    asyncio.run(_run())


def test_pkg_builtin_table_auto_discovery_and_reasoning_injection(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))

    def pkg_search_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "pypi.org/pypi/quspin/json" in url:
            return httpx.Response(
                200,
                json={
                    "info": {
                        "name": "quspin",
                        "summary": "Exact diagonalization and quantum dynamics of spin/fermion chains.",
                        "project_urls": {
                            "Source": "https://github.com/QuSpin/QuSpin",
                            "Documentation": "https://quspin.github.io/QuSpin/",
                        },
                    }
                },
            )
        return httpx.Response(200, json={"items": []})

    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(pkg_search_handler)
        ) as client:
            rt = HarnessRuntime(
                cwd=ws,
                config_path=tmp_path / "harness.json",
                auth_path=tmp_path / "auth.json",
                sessions_root=tmp_path / "sessions",
                custom_packages_path=tmp_path / "custom_pkgs.json",
                http_client=client,
            )
            # 180+ built-in scientific packages available immediately
            assert len(rt.package_catalog) >= 180
            assert (
                rt.package_catalog["lammps"].official_repo_url
                == "https://github.com/lammps/lammps"
            )

            # Auto-discover a brand-new package (`quspin`) via `/pkg add quspin`
            out: list[str] = []
            await dispatch_slash_command("/pkg add quspin", runtime=rt, emit=out.append)
            assert "quspin" in rt.active_package_ids
            assert (
                rt.package_catalog["quspin"].official_repo_url
                == "https://github.com/QuSpin/QuSpin"
            )
            assert (
                rt.package_catalog["quspin"].official_docs_url
                == "https://quspin.github.io/QuSpin/"
            )

            # Verify `<active_packages>` grounding block is injected into the agent's system prompt!
            sys_prompt = rt.build_system_prompt(rt.build_tool_registry())
            assert "<active_packages>" in sys_prompt
            assert "https://github.com/QuSpin/QuSpin" in sys_prompt
            assert "https://quspin.github.io/QuSpin/" in sys_prompt
            assert "<local_runtime>" in sys_prompt
            l1_on, _l2_on = rt.format_footer_lines(width=100)
            assert "pkg:quspin" in l1_on
            assert "skills:" not in l1_on

            # Now turn OFF `/pkg off` -> ZERO `<active_packages>` or `<skills>` XML in prompt!
            await dispatch_slash_command("/pkg off", runtime=rt, emit=out.append)
            assert rt.active_package_ids == []
            sys_prompt_off = rt.build_system_prompt(rt.build_tool_registry())
            assert "<active_packages>" not in sys_prompt_off
            assert "<skills>" not in sys_prompt_off
            assert "<available_skills>" not in sys_prompt_off
            l1_off, _l2_off = rt.format_footer_lines(width=100)
            assert "pkg:" not in l1_off
            assert "skills:" not in l1_off

    asyncio.run(_run())


def test_peers_interactive_manager_and_welcome_banner_pkg_label(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from fermilink.harness.ui_widgets import render_welcome_banner

    render_welcome_banner(
        version="0.3.10",
        master_label="harness::codex",
        effort="high",
        peers_summary="2 active (consult)",
        pkg_summary="off",
        animate=False,
        use_color=False,
    )
    banner_out = capsys.readouterr().out
    assert "pkg: off" in banner_out
    assert "skills:" not in banner_out

    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))
    ws = tmp_path / "ws"
    ws.mkdir()
    rt = HarnessRuntime(
        cwd=ws,
        config_path=tmp_path / "harness.json",
        auth_path=tmp_path / "auth.json",
        sessions_root=tmp_path / "sessions",
    )
    rt.config.peers = []

    # Test `/peers` interactive menu -> item 2 (`+ Add peer with specific model...`)
    # -> item 9 (`harness::agy`) -> item 2 (`gemini-4-neon-high` or first model after default)
    fake_agy = tmp_path / "fake-agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'models':\n"
        "    print('gemini-4-neon-high\\tGemini 4 Neon (High)')\n",
        encoding="utf-8",
    )
    os.chmod(fake_agy, 0o755)
    monkeypatch.setenv("FERMILINK_AGY_BIN", str(fake_agy))

    inputs = iter(["2", "9", "2"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(inputs))
    out: list[str] = []
    asyncio.run(dispatch_slash_command("/peers", runtime=rt, emit=out.append))
    assert any(p.spec_id == "harness::agy/gemini-4-neon-high" for p in rt.config.peers)


@pytest.mark.skipif(os.name == "nt", reason="POSIX pty multi-select test")
def test_pty_interactive_multi_select_enter_and_space_toggle() -> None:
    """Verify both instant Enter (from empty) and Space+Space multi-check work over a real PTY."""
    import pty
    import select
    import time

    repo_src = str(Path(__file__).resolve().parents[1] / "src")
    master_fd, slave_fd = pty.openpty()
    script = (
        "from fermilink.harness.ui_widgets import ChoiceItem, interactive_multi_select\n"
        "items = [\n"
        "  ChoiceItem(value='harness::claude', label='harness::claude'),\n"
        "  ChoiceItem(value='harness::agy', label='harness::agy'),\n"
        "]\n"
        "# 1) Press Down + Enter without Space -> should auto-pick highlighted 'harness::agy'\n"
        "r1 = interactive_multi_select('Peers1', items)\n"
        "print('R1=' + ','.join(r1 or []), flush=True)\n"
        "# 2) Press Space + Down + Space + Enter -> should pick both 'harness::claude,harness::agy'\n"
        "r2 = interactive_multi_select('Peers2', items)\n"
        "print('R2=' + ','.join(r2 or []), flush=True)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_src
    env["TERM"] = "xterm-256color"
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)
    try:
        buf = b""
        sent_1 = False
        sent_2 = False
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if ready:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                if not sent_1 and b"Peers1" in buf:
                    sent_1 = True
                    os.write(master_fd, b"\x1b[B\r")
                if sent_1 and not sent_2 and b"Peers2" in buf:
                    sent_2 = True
                    os.write(master_fd, b" \x1b[B \r")
        proc.wait(timeout=5)
        rendered = buf.decode("utf-8", errors="replace")
        assert "R1=harness::agy" in rendered
        assert "R2=harness::claude,harness::agy" in rendered
    finally:
        os.close(master_fd)


def test_p0_1_auto_compact_preserves_new_prompt_and_cli_context_tokens(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify pre-turn auto_compact never swallows `user_msg` and CLI cumulative tokens don't false-trigger it."""
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

    seen_requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append(body)
        sys_txt = json.dumps(body.get("system") or "")
        if "compactor" in sys_txt:
            reply = "### 1. Scientific Objective\n- Preserved cavity omega_c=2.0 eV."
        else:
            reply = "Final answer using preserved state and fresh request."
        return _sse_response(
            [
                (
                    "message_start",
                    json.dumps(
                        {
                            "type": "message_start",
                            "message": {"usage": {"input_tokens": 500}},
                        }
                    ),
                ),
                (
                    "content_block_delta",
                    json.dumps(
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": reply},
                        }
                    ),
                ),
                (
                    "message_delta",
                    json.dumps(
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "end_turn"},
                            "usage": {"output_tokens": 25},
                        }
                    ),
                ),
            ]
        )

    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            rt = HarnessRuntime(
                cwd=ws,
                config_path=tmp_path / "harness.json",
                auth_path=tmp_path / "auth.json",
                sessions_root=tmp_path / "sessions",
                http_client=client,
            )
            rt.config.master = parse_model_spec("anthropic/claude-sonnet-4-6")
            rt.session.append_message(ChatMessage(role="user", text="Old turn 1"))
            rt.session.append_message(
                ChatMessage(
                    role="assistant",
                    text="Old reply 1",
                    usage=TokenUsage(input_tokens=185_000, output_tokens=200),
                )
            )
            assert rt.session.latest_prompt_tokens == 185_000

            ans = await rt.run_user_turn("Compute fresh dispersion at k=0.4")
            assert ans is not None and "Final answer" in ans.text
            assert len(seen_requests) == 2  # 1 compaction + 1 main turn
            main_msgs = seen_requests[1]["messages"]
            assert main_msgs[-1]["role"] == "user"
            assert "Compute fresh dispersion at k=0.4" in json.dumps(
                main_msgs[-1]["content"]
            )

        # Now verify CLI harness cumulative sub-step tokens (`260k`) don't inflate `latest_prompt_tokens`
        fake_agy = tmp_path / "fake-agy-bigtok"
        fake_agy.write_text(
            f"#!{sys.executable}\n"
            "import json\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Done', "
            "'usage': {'input_tokens': 45000, 'cache_read_tokens': 215000, 'output_tokens': 500}}}))\n",
            encoding="utf-8",
        )
        os.chmod(fake_agy, 0o755)
        monkeypatch.setenv("FERMILINK_AGY_BIN", str(fake_agy))

        rt_cli = HarnessRuntime(
            cwd=ws,
            config_path=tmp_path / "harness_cli.json",
            auth_path=tmp_path / "auth.json",
            sessions_root=tmp_path / "sessions_cli",
        )
        rt_cli.config.master = parse_model_spec("harness::agy")
        await rt_cli.run_user_turn("Short CLI turn")
        m_tot, _p_tot, _by_m = rt_cli.session.compute_usage_totals()
        assert m_tot.prompt_total_tokens == 260_000
        assert rt_cli.session.latest_prompt_tokens < 10_000

    asyncio.run(_run())


def test_p0_2_and_p0_3_cli_shims_session_sync_large_jsonl_and_agy_telemetry(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify >64KB JSONL events, `fermilink-peer` + `fermilink-job-wait` session sync, and `[agy:tool]` formatting."""
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))

    # Peer harness (`fake-codex`) verify `--sandbox read-only` is enforced in peer consult/coexplore mode
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "assert '--sandbox' in sys.argv and 'read-only' in sys.argv and '--skip-git-repo-check' in sys.argv, f'bad argv: {sys.argv}'\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Codex coexplore invariant OK'}}))\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1200, 'output_tokens': 44}}))\n",
        encoding="utf-8",
    )
    os.chmod(fake_codex, 0o755)
    monkeypatch.setenv("FERMILINK_CODEX_BIN", str(fake_codex))

    # Master harness (`fake-agy`) emits a 110KB (>64KB) JSONL line, rich tool_info, and calls both shims!
    fake_agy = tmp_path / "fake-agy-shims"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys, time\n"
        "big_blob = 'X' * 110_000\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'state': 'ACTIVE', 'step_type': 'tool', "
        "'tool_name': 'read_file', 'tool_info': {'name': 'read_file', 'parameters': {'Path': 'params.json', 'blob': big_blob}}}}), flush=True)\n"
        "bg = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.15)'])\n"
        "jw = subprocess.run(['fermilink-job-wait', '--pid', str(bg.pid), '--interval', '0.05'], capture_output=True, text=True, check=True)\n"
        "pr = subprocess.run(['fermilink-peer', '--mode', 'coexplore', 'Check Pauli-Fierz DSE'], capture_output=True, text=True, check=True)\n"
        "assert 'Codex coexplore invariant OK' in pr.stdout, pr.stdout\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Collaborated OK', "
        "'usage': {'input_tokens': 3000, 'output_tokens': 40}}}), flush=True)\n",
        encoding="utf-8",
    )
    os.chmod(fake_agy, 0o755)
    monkeypatch.setenv("FERMILINK_AGY_BIN", str(fake_agy))

    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        rt = HarnessRuntime(
            cwd=ws,
            config_path=tmp_path / "harness.json",
            auth_path=tmp_path / "auth.json",
            sessions_root=tmp_path / "sessions",
        )
        rt.config.master = parse_model_spec("harness::agy")
        rt.config.peers = [parse_model_spec("harness::codex")]
        rt.config.collab_mode = "coexplore"

        sys_prompt = rt.build_system_prompt(rt.build_tool_registry())
        assert "<fermilink_cli_helpers>" in sys_prompt
        assert "fermilink-peer" in sys_prompt
        assert "<tools>" not in sys_prompt

        events: list[StreamEvent] = []
        ans = await rt.run_user_turn("Run job and consult peer", on_event=events.append)
        assert ans is not None and ans.text == "Collaborated OK"
        assert any(
            e.kind == "tool_output" and "[agy:read_file] params.json" in e.text
            for e in events
        )
        # Verify both `/jobs` and `/usage` peer stats synced from subprocess shims!
        assert len(rt.session.tracked_jobs) == 1
        _m_tot, p_tot, _by_m = rt.session.compute_usage_totals()
        assert p_tot.input_tokens == 1200
        assert p_tot.output_tokens == 44

    asyncio.run(_run())


def test_p0_4_local_vllm_interleaved_thinking_usage_and_400_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify local OpenAI-compat preserves `reasoning_content`, sends `chat_template_kwargs` + `stream_options`, and falls back on 400."""
    from fermilink.harness.backends.openai_api import OpenAICompatApiBackend
    from fermilink.harness.types import ToolCallBlock, ToolResultBlock

    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:18127/v1")
    spec = parse_model_spec("local/chemflow-qwen4")
    key, url = resolve_api_credentials(spec, auth_path=tmp_path / "auth.json")
    assert key == "EMPTY"
    assert url == "http://127.0.0.1:18127/v1"
    assert parse_model_spec("claude").spec_id == "harness::claude"

    captured_payloads: list[dict] = []

    def vllm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        # Simulate strict server rejecting `chat_template_kwargs` on call #2 to test transparent retry
        if len(captured_payloads) == 2 and "chat_template_kwargs" in body:
            return httpx.Response(
                400, json={"error": {"message": "Unknown field chat_template_kwargs"}}
            )
        chunks = [
            json.dumps(
                {
                    "choices": [
                        {
                            "delta": {
                                "content": "<think>Deriving spin gap...</think>Triplet ground state."
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }
            ),
            json.dumps(
                {
                    "choices": [],
                    "usage": {"prompt_tokens": 320, "completion_tokens": 48},
                }
            ),
            "[DONE]",
        ]
        sse_text = "".join(f"data: {c}\n\n" for c in chunks)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_text.encode("utf-8"),
        )

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(vllm_handler)
        ) as client:
            backend = OpenAICompatApiBackend(
                spec,
                api_key=key or "EMPTY",
                base_url="http://local.test/v1",
                http_client=client,
            )
            history = [
                ChatMessage(role="user", text="Compute O2 spin gap"),
                ChatMessage(
                    role="assistant",
                    text="",
                    thinking="Prior turn native Qwen4 thought",
                    tool_calls=[
                        ToolCallBlock(
                            id="c1", name="bash", arguments={"command": "python s.py"}
                        )
                    ],
                ),
                ChatMessage(
                    role="tool",
                    tool_results=[
                        ToolResultBlock(
                            tool_call_id="c1", name="bash", content="E = -150.33 Ha"
                        )
                    ],
                ),
            ]
            # Turn A: vLLM accepts `chat_template_kwargs` & `stream_options`
            res1 = await backend.stream_turn(
                system_prompt="Sci",
                messages=history,
                tools=[],
                reasoning_effort="high",
            )
            p1 = captured_payloads[0]
            assert p1["stream_options"] == {"include_usage": True}
            assert p1["chat_template_kwargs"]["preserve_thinking"] is True
            assert p1["chat_template_kwargs"]["reasoning_effort"] == "high"
            # Prior assistant turn MUST carry `reasoning_content`!
            assert (
                p1["messages"][2]["reasoning_content"]
                == "Prior turn native Qwen4 thought"
            )
            # Inline `<think>` extracted cleanly + usage reported
            assert res1.message.thinking == "Deriving spin gap..."
            assert res1.message.text == "Triplet ground state."
            assert res1.usage.input_tokens == 320
            assert res1.usage.output_tokens == 48

            # Turn B: strict server returns 400 on `chat_template_kwargs` -> backend retries cleanly!
            res2 = await backend.stream_turn(
                system_prompt="Sci",
                messages=[ChatMessage(role="user", text="Retry check")],
                tools=[],
                reasoning_effort="high",
            )
            assert res2.message.text == "Triplet ground state."
            assert "chat_template_kwargs" not in captured_payloads[-1]

    asyncio.run(_run())


def test_p0_5_slurm_scontrol_fallback_and_zero_runpy_warning(monkeypatch) -> None:
    """Verify `scontrol show job -o` detects COMPLETED jobs without `sacct` and `-m` tools emit zero RuntimeWarning."""
    import fermilink.harness.tools.job_wait as jw_mod

    def fake_which(cmd: str) -> str | None:
        if cmd == "sacct":
            return None
        if cmd in {"squeue", "scontrol"}:
            return f"/usr/bin/{cmd}"
        return None

    def fake_run(argv, **_kwargs):
        class _R:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        if argv[0].endswith("squeue"):
            return _R(0, "")  # Job already left squeue
        if argv[0].endswith("scontrol"):
            return _R(
                0,
                "JobId=7325 JobName=fl-qwen4 UserId=taoeli(1000) JobState=COMPLETED Reason=None ExitCode=0:0\n",
            )
        return _R(1, "")

    monkeypatch.setattr(jw_mod.shutil, "which", fake_which)
    monkeypatch.setattr(jw_mod.subprocess, "run", fake_run)
    assert jw_mod.query_slurm_job_state("7325") == "COMPLETED"
    monkeypatch.undo()

    repo_src = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_src
    for mod in (
        "fermilink.harness.tools.job_wait",
        "fermilink.harness.tools.peer_agents",
    ):
        cp = subprocess.run(
            [sys.executable, "-W", "error::RuntimeWarning", "-m", mod, "--help"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert cp.returncode == 0, f"{mod} failed: {cp.stderr}"


def test_p1_external_python_probe_coexplore_and_oneshot_slash_cli(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify external VIRTUAL_ENV probing in `/pkg`, `/coexplore`, `/council --no-synth`, and new CLI flags."""
    from fermilink.harness.packages_catalog import (
        _probe_external_python_module,
        probe_local_package_runtime,
    )
    from fermilink.harness.tui import build_harness_arg_parser, run_interactive_harness_async

    # 1. Fake active Conda/venv Python reporting a package not installed in FermiLink's interpreter
    fake_venv = tmp_path / "fake_mxl_env"
    bin_dir = fake_venv / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True)
    fake_py = bin_dir / ("python.exe" if os.name == "nt" else "python")
    fake_py.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "print(json.dumps({'loc': '/opt/mxl/site-packages/psi4', 'ver': '1.10.0'}))\n",
        encoding="utf-8",
    )
    os.chmod(fake_py, 0o755)
    _probe_external_python_module.cache_clear()
    monkeypatch.setenv("VIRTUAL_ENV", str(fake_venv))
    rt_info = probe_local_package_runtime("psi4")
    assert "Python `psi4` v1.10.0 installed at /opt/mxl/site-packages/psi4" in rt_info

    # 2. Harness CLI parser supports `--pkg`, `--collab coexplore`, `--harness-help`
    parser = build_harness_arg_parser()
    parsed = parser.parse_args(
        ["--pkg", "pyscf,maxwelllink", "--collab", "coexplore", "--harness-help"]
    )
    assert parsed.pkg == "pyscf,maxwelllink"
    assert parsed.collab == "coexplore"
    assert parsed.harness_help is True

    # 3. `/council --no-synth` in one-shot `-p` mode + `/coexplore` 3-stage workflow
    fake_codex = tmp_path / "fake-codex-co"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Shadow map delta_x = 0.5 a_s tau(H-tau)'}}))\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 800, 'output_tokens': 30}}))\n",
        encoding="utf-8",
    )
    os.chmod(fake_codex, 0o755)
    monkeypatch.setenv("FERMILINK_CODEX_BIN", str(fake_codex))
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))

    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        rt = HarnessRuntime(
            cwd=ws,
            config_path=tmp_path / "harness.json",
            auth_path=tmp_path / "auth.json",
            sessions_root=tmp_path / "sessions",
        )
        rt.config.peers = [parse_model_spec("harness::codex")]
        rt.config.animations = False

        # One-shot `-p "/council --coexplore --no-synth Derive r-RESPA shadow map"` runs without calling Master!
        rc = await run_interactive_harness_async(
            rt,
            initial_prompt="/council --coexplore --no-synth Derive r-RESPA shadow map",
            one_shot=True,
        )
        assert rc == 0
        msgs = rt.session.build_active_messages()
        assert len(msgs) == 1
        assert "Shadow map delta_x" in msgs[0].text

        # `/coexplore` produces the 3-stage Co-Derive -> Implement -> Verify followup prompt
        out: list[str] = []
        res = await dispatch_slash_command(
            "/coexplore Symplectic CavMD integrator", runtime=rt, emit=out.append
        )
        assert res.followup_master_prompt is not None
        assert "Co-Derive & Synthesize" in res.followup_master_prompt
        assert "Stage 1 peer co-exploration is ALREADY complete" in res.followup_master_prompt
        assert "Verify Invariants" in res.followup_master_prompt

    asyncio.run(_run())


def test_openbox_defaults_welcome_tuning_panel_and_local_port_autodetect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import socket
    from fermilink.harness.config import (
        is_cli_harness_authenticated,
        load_harness_config,
        parse_model_spec,
        resolve_api_credentials,
    )
    from fermilink.harness.ui_widgets import render_welcome_banner

    fake_home = tmp_path / "clean_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("FERMILINK_HOME", str(fake_home / ".fermilink"))
    monkeypatch.delenv("FERMILINK_LOCAL_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    # Cold-start open-box config defaults to `coexplore` collaboration policy
    cfg = load_harness_config(
        config_path=fake_home / ".fermilink" / "harness.json",
        auth_path=fake_home / ".fermilink" / "auth.json",
    )
    assert cfg.collab_mode == "coexplore"

    # CLI auth detection distinguishes logged-in vs unauthenticated binaries
    monkeypatch.setenv("CODEX_HOME", str(fake_home / ".codex"))
    assert is_cli_harness_authenticated("codex") is False
    (fake_home / ".codex").mkdir()
    (fake_home / ".codex" / "auth.json").write_text("{}", encoding="utf-8")
    assert is_cli_harness_authenticated("codex") is True

    # Local endpoint auto-detects open localhost server port
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        monkeypatch.setattr(
            "fermilink.harness.config._LOCAL_SERVER_CANDIDATE_PORTS", (port,)
        )
        key, url = resolve_api_credentials(
            parse_model_spec("local/qwen4-base"),
            auth_path=fake_home / ".fermilink" / "auth.json",
        )
        assert key == "EMPTY"
        assert url == f"http://127.0.0.1:{port}/v1"
    finally:
        srv.close()

    # Starting panel renders explicit 3-switch Quick Research Tuning box
    render_welcome_banner(
        version="0.4.0",
        master_label="harness::agy",
        effort="high",
        peers_summary="off",
        pkg_summary="off",
        animate=False,
        use_color=False,
    )
    captured = capsys.readouterr().out
    assert "Quick Research Tuning" in captured
    assert "/pkg pyscf maxwelllink" in captured
    assert "(currently off)" in captured
    assert "/coexplore <goal>" in captured
    assert "(run /peers first)" in captured
    assert "/reasoning high" in captured
    assert "/local" in captured


def test_pi_open_source_harness_master_plus_one_peer_and_cli_resume_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `harness::pi`, auto `Master + 1 Peer` discovery, and multi-turn `--resume` delta caching."""
    from fermilink.harness.config import select_default_master_and_peers
    from fermilink.harness.tui import build_harness_arg_parser

    fake_home = tmp_path / "home"
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (fake_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        "tok", encoding="utf-8"
    )
    (fake_home / ".pi" / "agent" / "bin").mkdir(parents=True)
    (fake_home / ".pi" / "agent" / "auth.json").write_text(
        '{"anthropic": {"key": "k"}}', encoding="utf-8"
    )
    (fake_home / ".local" / "share" / "opencode").mkdir(parents=True)
    (fake_home / ".local" / "share" / "opencode" / "auth.json").write_text(
        "{}", encoding="utf-8"
    )

    argv_log = tmp_path / "agy_argv.jsonl"
    fake_agy = tmp_path / "fake-agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(argv_log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "resumed = '--resume' in sys.argv\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'conv-cache-99'}))\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-cache-99', 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': 'TURN2' if resumed else 'TURN1', 'usage': {'input_tokens': 120 if resumed else 900, 'output_tokens': 10, 'cache_read_tokens': 2400 if resumed else 600}}}))\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'conv-cache-99', 'status': 'SUCCESS', 'response': 'TURN2' if resumed else 'TURN1', 'usage': {'input_tokens': 1020 if resumed else 900, 'output_tokens': 20 if resumed else 10, 'cache_read_tokens': 3000 if resumed else 600}}}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    fake_pi = fake_home / ".pi" / "agent" / "bin" / "pi"
    fake_pi.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "assert '--mode' in sys.argv and 'json' in sys.argv and '--system-prompt' in sys.argv\n"
        "print(json.dumps({'type': 'session', 'version': 3, 'id': 'pi-sess-1'}))\n"
        "print(json.dumps({'type': 'message_update', 'assistantMessageEvent': {'type': 'thinking_delta', 'delta': 'Pi thinking'}}))\n"
        "print(json.dumps({'type': 'message_update', 'assistantMessageEvent': {'type': 'text_delta', 'delta': 'Pi answer OK'}}))\n"
        "print(json.dumps({'type': 'turn_end', 'message': {'role': 'assistant', 'usage': {'input': 80, 'output': 12, 'cacheRead': 420, 'cacheWrite': 0, 'cost': {'total': 0.001}}}}))\n",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    fake_opencode = tmp_path / "fake-opencode"
    fake_opencode.write_text(f"#!{sys.executable}\nprint('ok')\n", encoding="utf-8")
    fake_opencode.chmod(0o755)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("FERMILINK_HOME", str(fake_home / ".fermilink"))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("FERMILINK_AGY_BIN", str(fake_agy))
    monkeypatch.setenv("FERMILINK_OPENCODE_BIN", str(fake_opencode))
    for k in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    # 1. Auto-loads Master + exactly ONE complementary Peer across installed local harnesses (including `pi`!)
    master, peers = select_default_master_and_peers(
        auth_path=fake_home / ".fermilink" / "auth.json"
    )
    assert master.spec_id == "harness::agy"
    assert len(peers) == 1
    assert peers[0].spec_id == "harness::pi"

    # 2. `--reasoning` flag works (alongside `--thinking` backward-compatible alias)
    parser = build_harness_arg_parser()
    assert parser.parse_args(["--reasoning", "xhigh"]).reasoning == "xhigh"
    assert parser.parse_args(["--thinking", "low"]).reasoning == "low"

    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        rt = HarnessRuntime(
            cwd=ws,
            config_path=fake_home / "harness.json",
            auth_path=fake_home / "auth.json",
            sessions_root=fake_home / "sessions",
        )
        rt.config.master = parse_model_spec("harness::agy")

        # Turn 1: establishes native `conv-cache-99`
        r1 = await rt.run_user_turn("Derive Rabi frequency")
        assert r1 is not None and r1.text == "TURN1"
        assert r1.usage is not None and r1.usage.input_tokens == 900

        # Turn 2: passes `--resume conv-cache-99` with ONLY delta prompt (no `<fermilink_cli_helpers>` repeat)
        # and does NOT double-count cumulative `result.usage`!
        r2 = await rt.run_user_turn("Now add cavity loss kappa")
        assert r2 is not None and r2.text == "TURN2"
        assert r2.usage is not None
        assert r2.usage.input_tokens == 120
        assert r2.usage.cache_read_tokens == 2400

        recorded_calls = [
            json.loads(ln) for ln in argv_log.read_text(encoding="utf-8").splitlines()
        ]
        assert "--resume" not in recorded_calls[0]
        assert "--resume" in recorded_calls[1]
        idx_res = recorded_calls[1].index("--resume")
        assert recorded_calls[1][idx_res + 1] == "conv-cache-99"
        turn2_prompt = recorded_calls[1][-1]
        assert turn2_prompt == "Now add cavity loss kappa"
        assert "<fermilink_cli_helpers>" not in turn2_prompt

        # 3. Switch Master to open-source `pi` harness (`parse_model_spec("pi")`)
        out: list[str] = []
        await dispatch_slash_command("/reasoning medium", runtime=rt, emit=out.append)
        assert rt.config.reasoning_effort == "medium"
        rt.config.master = parse_model_spec("pi")
        r_pi = await rt.run_user_turn("Check units via Pi")
        assert r_pi is not None and r_pi.text == "Pi answer OK"
        assert r_pi.thinking == "Pi thinking"
        assert r_pi.usage is not None and r_pi.usage.cache_read_tokens == 420

    asyncio.run(_run())


def test_automatic_local_llm_setup_with_helper_agent_and_user_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `/local` probes hardware, consults helper agent, pulls checkpoint, and binds `local/<model>`."""
    from fermilink.harness.local_llm import (
        GpuDeviceInfo,
        LocalCheckpointInfo,
        LocalLlmEnvironment,
    )

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("FERMILINK_HOME", str(fake_home / ".fermilink"))

    # Fake helper agent (`agy`) that recommends an exact local LLM JSON plan
    fake_agy = tmp_path / "fake-agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "plan = '<local_llm_plan>' + json.dumps({\n"
        "  'can_deploy': True,\n"
        "  'engine': 'ollama',\n"
        "  'model_source': 'qwen2.5-coder:14b',\n"
        "  'served_model_name': 'qwen2.5-coder:14b',\n"
        "  'base_url': 'http://127.0.0.1:19434/v1',\n"
        "  'context_window': 32768,\n"
        "  'estimated_vram_gb': 10.5,\n"
        "  'rationale': 'Fits 24 GB GPU with fast KV cache headroom.'\n"
        "}) + '</local_llm_plan>'\n"
        "print(json.dumps({'event': 'result', 'result': {'response': plan, 'usage': {'input_tokens': 100, 'output_tokens': 50}}}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    monkeypatch.setenv("FERMILINK_AGY_BIN", str(fake_agy))

    pulled_log = tmp_path / "pulled.txt"
    fake_ollama = tmp_path / "fake-ollama"
    fake_ollama.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1] == 'pull':\n"
        f"    open({str(pulled_log)!r}, 'w').write(sys.argv[2])\n"
        "    sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_ollama.chmod(0o755)

    fake_env = LocalLlmEnvironment(
        os_name="Linux",
        arch="x86_64",
        cpu_cores=16,
        total_ram_gb=64.0,
        available_ram_gb=48.0,
        free_disk_gb=200.0,
        apple_unified_memory=False,
        slurm_available=False,
        inside_slurm_job=False,
        gpus=[GpuDeviceInfo(index=0, name="RTX 4090", total_vram_gb=24.0, free_vram_gb=23.5)],
        engines={"ollama": str(fake_ollama)},
        running_servers=[],
        local_checkpoints=[
            LocalCheckpointInfo(name="qwen2.5-coder:14b", path_or_tag="qwen2.5-coder:14b", source="ollama")
        ],
    )
    monkeypatch.setattr(
        "fermilink.harness.commands.probe_local_llm_environment",
        lambda _cwd=None: fake_env,
    )

    async def _fake_wait_server(base_url, **_kwargs):
        return True, ["qwen2.5-coder:14b"]

    monkeypatch.setattr(
        "fermilink.harness.local_llm._wait_for_openai_server", _fake_wait_server
    )

    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        rt = HarnessRuntime(
            cwd=ws,
            config_path=fake_home / "harness.json",
            auth_path=fake_home / "auth.json",
            sessions_root=fake_home / "sessions",
        )
        out: list[str] = []
        await dispatch_slash_command(
            "/local auto --helper harness::agy qwen2.5-coder:14b",
            runtime=rt,
            emit=out.append,
        )
        joined = "\n".join(out)
        assert "harness::agy" in joined
        assert "qwen2.5-coder:14b" in joined
        assert pulled_log.read_text(encoding="utf-8") == "qwen2.5-coder:14b"
        assert rt.config.master.spec_id == "local/qwen2.5-coder:14b"

    asyncio.run(_run())


def test_live_mid_reasoning_user_steering_interrupts_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `runtime.steer_active_turn(...)` interrupts an in-flight reasoning stream and steers immediately."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("FERMILINK_HOME", str(fake_home / ".fermilink"))

    # Fake slow-reasoning `agy` that sleeps 4s on Turn 1 unless interrupted, then answers immediately on steered Turn 2!
    fake_agy = tmp_path / "fake-slow-agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "prompt = sys.argv[-1]\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'conv-steer-7'}), flush=True)\n"
        "if 'use atomic units' in prompt.lower():\n"
        "    print(json.dumps({'event': 'result', 'result': {'conversation_id': 'conv-steer-7', 'response': 'Steered to atomic units OK', 'usage': {'input_tokens': 50, 'output_tokens': 8}}}), flush=True)\n"
        "else:\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'thinking', 'thinking_delta': 'Long initial derivation...'}}), flush=True)\n"
        "    time.sleep(5.0)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    monkeypatch.setenv("FERMILINK_AGY_BIN", str(fake_agy))

    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        rt = HarnessRuntime(
            cwd=ws,
            config_path=fake_home / "harness.json",
            auth_path=fake_home / "auth.json",
            sessions_root=fake_home / "sessions",
        )
        rt.config.master = parse_model_spec("harness::agy")

        saw_thinking = asyncio.Event()

        def _on_ev(ev: StreamEvent) -> None:
            if ev.kind == "thinking_delta":
                saw_thinking.set()

        turn_task = asyncio.create_task(
            rt.run_user_turn("Derive harmonic oscillator in SI units", on_event=_on_ev)
        )
        await asyncio.wait_for(saw_thinking.wait(), timeout=3.0)
        interrupted = rt.steer_active_turn("Switch immediately and use atomic units!")
        assert interrupted is True
        final_msg = await asyncio.wait_for(turn_task, timeout=4.0)
        assert final_msg is not None
        assert final_msg.text == "Steered to atomic units OK"

    asyncio.run(_run())


@pytest.mark.skipif(os.name == "nt", reason="POSIX PTY split-pane TUI test")
def test_pty_split_pane_tui_clickable_gray_procedure_box_and_separated_input(
    tmp_path: Path,
) -> None:
    """Verify fullscreen split-pane TUI renders separated input box & folds gray Procedure box on click/Ctrl+O."""
    import fcntl
    import pty
    import select
    import struct
    import termios
    import time

    repo_src = str(Path(__file__).resolve().parents[1] / "src")
    fake_agy = tmp_path / "fake-tui-agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'c1'}))\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'thinking', 'thinking_delta': 'UNIQUE_LONG_PROCEDURE_THOUGHT_LINE'}}))\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'state': 'ACTIVE', 'step_type': 'run_command', 'tool_name': 'run_command', 'tool_info': {'parameters': {'CommandLine': 'pytest -q'}}}}))\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'response': 'FINAL_SCIENTIFIC_ANSWER', 'usage': {'input_tokens': 40, 'output_tokens': 10}}}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 110, 0, 0))

    script = (
        "import asyncio\n"
        "from pathlib import Path\n"
        "from fermilink.harness.config import parse_model_spec\n"
        "from fermilink.harness.loop import HarnessRuntime\n"
        "from fermilink.harness.tui import run_interactive_harness_async\n"
        f"ws = Path({str(tmp_path)!r}) / 'ws'\n"
        "ws.mkdir(exist_ok=True)\n"
        f"rt = HarnessRuntime(cwd=ws, config_path=Path({str(tmp_path)!r})/'h.json', auth_path=Path({str(tmp_path)!r})/'a.json', sessions_root=Path({str(tmp_path)!r})/'s')\n"
        "rt.config.master = parse_model_spec('harness::agy')\n"
        "asyncio.run(run_interactive_harness_async(rt, initial_prompt='Test query', tui_mode='fullscreen'))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_src
    env["TERM"] = "xterm-256color"
    env["FERMILINK_AGY_BIN"] = str(fake_agy)
    env["FERMILINK_HOME"] = str(tmp_path / ".fl")

    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)

    buf = b""

    def _drain_until(needle: bytes, timeout: float = 5.0) -> bool:
        nonlocal buf
        deadline = time.time() + timeout
        while time.time() < deadline:
            r, _, _ = select.select([master_fd], [], [], 0.1)
            if r:
                try:
                    chunk = os.read(master_fd, 16384)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                if needle in buf:
                    return True
        return needle in buf

    try:
        assert _drain_until(b"FINAL_SCIENTIFIC_ANSWER", timeout=6.0)
        decoded_initial = buf.decode("utf-8", errors="replace")
        assert "Procedure #1" in decoded_initial
        assert "UNIQUE_LONG_PROCEDURE_THOUGHT_LINE" in decoded_initial
        assert "Input (Enter: send" in decoded_initial

        # 1. Press Ctrl+O (`\x0f`) to collapse the gray procedure box -> diff emits `expand`
        buf = b""
        os.write(master_fd, b"\x0f")
        assert _drain_until(b"expand", timeout=3.0)

        # 2. Send an actual SGR mouse click (`MOUSE_DOWN` + `MOUSE_UP`) on the collapsed gray Procedure box row
        # Banner=11 rows + blank + user_rule + user_text + blank -> Procedure #1 sits around row 16 on 32x110 screen
        buf = b""
        for row_y in range(13, 21):
            os.write(
                master_fd,
                f"\x1b[<0;12;{row_y}M\x1b[<0;12;{row_y}m".encode("ascii"),
            )
            if _drain_until(b"UNIQUE_LONG_PROCEDURE_THOUGHT_LINE", timeout=0.25):
                break
        assert b"UNIQUE_LONG_PROCEDURE_THOUGHT_LINE" in buf

        # Clean exit via Ctrl+D (`\x04`)
        os.write(master_fd, b"\x04")
        proc.wait(timeout=4.0)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master_fd)


def test_latest_codex_toml_profiles_migrations_keyring_auth_and_gpt6_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify TOML profile + migration parsing, OS keyring `codex login status`, and `gpt-6.3-astra` routing."""
    from fermilink.cli import zero_arg
    from fermilink.harness.config import (
        _probe_codex_login_status_cmd,
        is_cli_harness_authenticated,
        list_cli_harness_models,
        parse_model_spec,
        probe_codex_local_state,
        resolve_codex_model_and_effort,
    )

    _probe_codex_login_status_cmd.cache_clear()
    fake_home = tmp_path / "home"
    codex_home = fake_home / ".codex"
    codex_home.mkdir(parents=True)

    # Simulate OS Keyring auth (NO `auth.json` on disk, `codex login status` reports "Logged in using ChatGPT")
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:3] == ['login', 'status']:\n"
        "    print('Logged in using ChatGPT')\n"
        "    sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    (codex_home / "config.toml").write_text(
        'profile = "sci"\n'
        '[profiles.sci]\n'
        'model = "gpt-6.2-old"\n'
        'model_reasoning_effort = "max"\n'
        '[notice.model_migrations]\n'
        '"gpt-6.2-old" = "gpt-6.3-astra"\n',
        encoding="utf-8",
    )
    (codex_home / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-6.3-astra",
                        "description": "Latest frontier model",
                        "visibility": "list",
                        "context_window": 272000,
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "medium"},
                            {"effort": "high"},
                            {"effort": "xhigh"},
                            {"effort": "max"},
                        ],
                    },
                    {
                        "slug": "gpt-6.2-sol",
                        "description": "500k context model",
                        "visibility": "list",
                        "context_window": 500000,
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "medium"},
                            {"effort": "high"},
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("FERMILINK_CODEX_BIN", str(fake_codex))
    for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "FERMILINK_OPENAI_API_KEY", "FERMILINK_CODEX_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    # 1. Keyring auth detected in BOTH `harness.config` and `zero_arg` (`fermilink --status`)
    assert is_cli_harness_authenticated("codex") is True
    assert zero_arg._probe_provider_auth_state("codex", binary_found=True) == "ready"

    # 2. TOML profile + `[notice.model_migrations]` resolves `gpt-6.2-old` -> `gpt-6.3-astra`
    state = probe_codex_local_state()
    assert state.configured_model == "gpt-6.3-astra"
    assert state.configured_reasoning_effort == "max"

    # 3. Bare `gpt-6.3-astra` / `gpt-6.2-sol` routes to `harness::codex/<slug>` with exact context_window
    spec_astra = parse_model_spec("gpt-6.3-astra")
    assert spec_astra.spec_id == "harness::codex/gpt-6.3-astra"
    assert spec_astra.context_window == 272_000

    spec_sol = parse_model_spec("gpt-6.2-sol")
    assert spec_sol.spec_id == "harness::codex/gpt-6.2-sol"
    assert spec_sol.context_window == 500_000

    # 4. Reasoning effort clamps safely per model (`max` allowed on astra, clamped to `high` on sol)
    assert resolve_codex_model_and_effort("gpt-6.2-old", "max") == (
        "gpt-6.3-astra",
        "max",
        272_000,
    )
    assert resolve_codex_model_and_effort("gpt-6.2-sol", "max") == (
        "gpt-6.2-sol",
        "high",
        500_000,
    )

    # 5. If `config.toml` omits `model` completely, falls back to top `models_cache.json` default (`gpt-6.3-astra`)
    (codex_home / "config.toml").write_text('service_tier = "default"\n', encoding="utf-8")
    assert probe_codex_local_state().configured_model == "gpt-6.3-astra"
    models = list_cli_harness_models("codex")
    assert models[0][0].spec_id == "harness::codex"
    assert "gpt-6.3-astra" in models[0][1]


def test_hpc_json_free_profiles_and_disk_mapped_job_memory(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify `/hpc` auto/inline/saved/TOML profiles and `~/.fermilink` disk-mapped `/memory`."""
    from fermilink.harness import prompt as prompt_mod
    from fermilink.harness.prompt import SlurmPartitionInfo

    fl_home = tmp_path / ".fermilink"
    monkeypatch.setenv("FERMILINK_HOME", str(fl_home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

    monkeypatch.setattr(
        prompt_mod,
        "probe_slurm_partitions",
        lambda timeout_sec=2.0: [
            SlurmPartitionInfo(
                name="regular",
                is_default=True,
                avail="up",
                timelimit="7-00:00:00",
                nodes="1",
                gres="gpu:1",
            ),
            SlurmPartitionInfo(
                name="long",
                is_default=False,
                avail="up",
                timelimit="infinite",
                nodes="1",
            ),
        ],
    )
    from fermilink.harness import commands as cmd_mod

    monkeypatch.setattr(
        cmd_mod,
        "probe_slurm_partitions",
        prompt_mod.probe_slurm_partitions,
    )

    ws = tmp_path / "sci_job"
    ws.mkdir()

    async def _run() -> None:
        rt = HarnessRuntime(
            cwd=ws,
            config_path=fl_home / "harness.json",
            auth_path=fl_home / "harness_auth.json",
            sessions_root=fl_home / "sessions",
        )
        out: list[str] = []

        # 1. `/hpc auto` configures SLURM partition without any JSON file!
        await dispatch_slash_command(
            "/hpc auto --cpus-per-task=4 --time=02:00:00",
            runtime=rt,
            emit=out.append,
        )
        assert rt.hpc_profile_data is not None
        assert rt.hpc_profile_data["slurm_default_partition"] == "regular"
        assert "--cpus-per-task=4" in rt.hpc_profile_data["slurm_defaults"]
        assert "--time=02:00:00" in rt.hpc_profile_data["slurm_defaults"]

        # 2. `/hpc save` + `/hpc use` persists named reusable profiles in `~/.fermilink/hpc_profiles.json`
        await dispatch_slash_command(
            '/hpc save saft-gpu long --exclusive --gres=gpu:1 --policy "Dedicated GPU runs"',
            runtime=rt,
            emit=out.append,
        )
        assert rt.hpc_profile_data is not None
        assert rt.hpc_profile_data["slurm_default_partition"] == "long"
        assert "--exclusive" in rt.hpc_profile_data["slurm_defaults"]
        assert rt.hpc_profile_data["slurm_resource_policy"] == "Dedicated GPU runs"

        # 3. Friendly `.toml` file also works seamlessly
        toml_hpc = ws / "cluster.toml"
        toml_hpc.write_text(
            'partition = "gpu-h100"\naccount = "chem42"\ngpus = 2\ntime = "04:00:00"\npolicy = "Max 2 nodes"\n',
            encoding="utf-8",
        )
        await dispatch_slash_command(f"/hpc {toml_hpc}", runtime=rt, emit=out.append)
        assert rt.hpc_profile_path == toml_hpc.resolve()
        assert rt.hpc_profile_data is not None
        assert rt.hpc_profile_data["slurm_default_partition"] == "gpu-h100"
        assert "--account=chem42" in rt.hpc_profile_data["slurm_defaults"]
        assert "--gres=gpu:2" in rt.hpc_profile_data["slurm_defaults"]

        # Switch back to saved profile in 1 token: `/hpc saft-gpu`
        await dispatch_slash_command("/hpc saft-gpu", runtime=rt, emit=out.append)
        assert rt.hpc_profile_data is not None
        assert rt.hpc_profile_data["slurm_default_partition"] == "long"

        # 4. `/memory` lives in `~/.fermilink/sessions/<cwd_slug>/`, leaving `ws` 100% clean!
        await dispatch_slash_command(
            "/memory note Converged dt=0.125 a.u. with trace error < 1e-13",
            runtime=rt,
            emit=out.append,
        )
        ws_mem = rt.memory_path
        assert ws_mem is not None
        assert ws_mem.is_file()
        assert (fl_home / "sessions") in ws_mem.parents
        assert not (ws / "projects").exists()
        assert "Converged dt=0.125 a.u." in ws_mem.read_text(encoding="utf-8")

        sys_prompt = rt.build_system_prompt(rt.build_tool_registry())
        assert str(ws_mem) in sys_prompt
        assert '<hpc_profile path="' in sys_prompt

        # 5. `/memory session init` isolates memory per job/session ID inside the disk-mapped folder
        await dispatch_slash_command(
            "/memory session init", runtime=rt, emit=out.append
        )
        sess_mem = rt.memory_path
        assert sess_mem is not None
        assert sess_mem != ws_mem
        assert rt.session.session_id in sess_mem.name
        assert sess_mem.is_file()
        assert not (ws / "projects").exists()

    asyncio.run(_run())


def test_p0_stream_start_cli_session_delta_usage_and_codex_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify P0.1 stream-start native_id persistence on abort, P0.2 cumulative->delta usage/cost, and P0.3 Codex fallback & profile isolation."""
    from fermilink.harness.backends.cli_harness import (
        CliHarnessBackend,
        _probe_codex_cli_version,
    )
    from fermilink.harness.config import (
        parse_model_spec,
        probe_codex_local_state,
        resolve_codex_model_and_effort,
    )

    _probe_codex_cli_version.cache_clear()
    fl_home = tmp_path / ".fermilink"
    codex_home = tmp_path / ".codex"
    codex_home.mkdir(parents=True)
    monkeypatch.setenv("FERMILINK_HOME", str(fl_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    for k in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "FERMILINK_OPENAI_API_KEY",
        "FERMILINK_CODEX_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    # P0.3: ChatGPT auth with stale `gpt-6.3-astra` in config.toml + `agent_profile = "scientific-algorithm"`
    (codex_home / "auth.json").write_text(
        json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "tok"}}),
        encoding="utf-8",
    )
    (codex_home / "config.toml").write_text(
        'model = "gpt-6.3-astra"\nagent_profile = "scientific-algorithm"\n',
        encoding="utf-8",
    )
    (codex_home / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-6.2-astra",
                        "description": "Supported ChatGPT Codex model",
                        "visibility": "list",
                        "context_window": 272000,
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "high"},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    c_state = probe_codex_local_state()
    assert c_state.stale_configured_model == "gpt-6.3-astra"
    assert c_state.configured_model == "gpt-6.2-astra"
    assert c_state.has_custom_agent_profile is True
    eff_m, eff_lvl, _ctx = resolve_codex_model_and_effort("default", "high")
    assert eff_m == "gpt-6.2-astra"
    assert eff_lvl == "high"

    # Mock `codex-cli 0.171.0` binary:
    # - Turn 1 emits `thread.started` immediately, then sleeps until aborted (testing P0.1!)
    # - Turn 2 (`exec resume`) checks `--resume` ID + `agent_profile="default"` + delta-only prompt, emits cumulative usage
    # - Turn 3 (`exec resume`) emits higher cumulative usage (testing P0.2 delta subtraction!)
    fake_codex = tmp_path / "fake-codex-0171"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "if '--version' in sys.argv:\n"
        "    print('codex-cli 0.171.0')\n"
        "    sys.exit(0)\n"
        "argv = sys.argv[1:]\n"
        "is_resume = len(argv) >= 2 and argv[0] == 'exec' and argv[1] == 'resume'\n"
        "prompt = argv[-1]\n"
        "has_prof_reset = 'agent_profile=\"default\"' in ' '.join(argv)\n"
        "has_fallback_m = 'gpt-6.2-astra' in argv\n"
        "if not is_resume:\n"
        "    print(json.dumps({'type': 'thread.started', 'thread_id': 'thr_p0_test'}), flush=True)\n"
        "    time.sleep(5.0)\n"
        "    sys.exit(0)\n"
        "if 'TURN2_DELTA' in prompt:\n"
        "    print(json.dumps({'type': 'thread.started', 'thread_id': 'thr_p0_test'}), flush=True)\n"
        "    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': f'T2 prof={has_prof_reset} m={has_fallback_m} len={len(prompt)}'}}), flush=True)\n"
        "    print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 60577, 'cached_input_tokens': 55552, 'output_tokens': 474, 'reasoning_output_tokens': 30}}), flush=True)\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'thr_p0_test'}), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'OK'}}), flush=True)\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 82493, 'cached_input_tokens': 77312, 'output_tokens': 479, 'reasoning_output_tokens': 30}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    monkeypatch.setenv("FERMILINK_CODEX_BIN", str(fake_codex))

    # Also mock Claude `--resume` cumulative `total_cost_usd` normalization
    fake_claude = tmp_path / "fake-claude-cost"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "is_res = '--resume' in sys.argv\n"
        "cost = 0.360 if is_res else 0.327\n"
        "print(json.dumps({'type': 'result', 'session_id': 'cl_sid_1', 'result': 'done', 'total_cost_usd': cost, 'usage': {'input_tokens': 4, 'cache_read_input_tokens': 18000, 'cache_creation_input_tokens': 1000, 'output_tokens': 20}}))\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    monkeypatch.setenv("FERMILINK_CLAUDE_BIN", str(fake_claude))

    ws = tmp_path / "ws"
    ws.mkdir()

    async def _run() -> None:
        sess = HarnessSession.create_new(ws, sessions_root=fl_home / "sessions")
        m1 = ChatMessage(role="user", text="FIRST_LONG_SCIENTIFIC_PROMPT " * 30)
        sess.append_message(m1)
        backend = CliHarnessBackend(
            parse_model_spec("harness::codex"),
            cwd=ws,
            session=sess,
            session_path=sess.session_path,
        )
        abort_ev = asyncio.Event()

        async def _abort_soon() -> None:
            await asyncio.sleep(0.25)
            abort_ev.set()

        asyncio.create_task(_abort_soon())
        await backend.stream_turn(
            system_prompt="Sci prompt",
            messages=sess.build_active_messages(),
            tools=[],
            abort_event=abort_ev,
        )
        # P0.1: Even though Turn 1 aborted mid-flight before finishing, `thr_p0_test` IS persisted!
        st1 = sess.get_cli_session_state("harness::codex")
        assert st1 is not None
        assert st1["native_id"] == "thr_p0_test"
        assert st1["synced_msg_count"] == 1

        # Turn 2 resumes `thr_p0_test` with ONLY `TURN2_DELTA` (never replaying `FIRST_LONG_SCIENTIFIC_PROMPT`)
        sess.append_message(ChatMessage(role="user", text="TURN2_DELTA"))
        r2 = await backend.stream_turn(
            system_prompt="Sci prompt",
            messages=sess.build_active_messages(),
            tools=[],
        )
        sess.append_message(r2.message)
        assert "prof=True" in r2.message.text
        assert "m=True" in r2.message.text
        assert "len=11" in r2.message.text
        assert r2.usage.input_tokens == 5025
        assert r2.usage.cache_read_tokens == 55552
        assert r2.usage.output_tokens == 474

        # Turn 3 cumulative Codex 0.171.0 usage is normalized to exact per-turn delta!
        sess.append_message(ChatMessage(role="user", text="TURN3_OK"))
        r3 = await backend.stream_turn(
            system_prompt="Sci prompt",
            messages=sess.build_active_messages(),
            tools=[],
        )
        sess.append_message(r3.message)
        assert r3.usage.input_tokens == 156
        assert r3.usage.cache_read_tokens == 21760
        assert r3.usage.output_tokens == 5
        assert r3.usage.reasoning_tokens == 0

        m_tot, _p_tot, _by_m = sess.compute_usage_totals()
        assert m_tot.input_tokens == 5181
        assert m_tot.cache_read_tokens == 77312
        assert m_tot.output_tokens == 479

        # Claude cumulative `total_cost_usd` normalization ($0.327 -> $0.360 => Turn 2 delta = $0.033)
        sess_cl = HarnessSession.create_new(ws, sessions_root=fl_home / "sessions")
        b_cl = CliHarnessBackend(
            parse_model_spec("harness::claude"),
            cwd=ws,
            session=sess_cl,
            session_path=sess_cl.session_path,
        )
        sess_cl.append_message(ChatMessage(role="user", text="Cl turn 1"))
        cl1 = await b_cl.stream_turn(
            system_prompt="Sci", messages=sess_cl.build_active_messages(), tools=[]
        )
        sess_cl.append_message(cl1.message)
        sess_cl.append_message(ChatMessage(role="user", text="Cl turn 2"))
        cl2 = await b_cl.stream_turn(
            system_prompt="Sci", messages=sess_cl.build_active_messages(), tools=[]
        )
        sess_cl.append_message(cl2.message)
        assert abs(cl1.usage.cost_usd - 0.327) < 1e-6
        assert abs(cl2.usage.cost_usd - 0.033) < 1e-6
        cl_tot, _, _ = sess_cl.compute_usage_totals()
        assert abs(cl_tot.cost_usd - 0.360) < 1e-6

    asyncio.run(_run())


def test_p1_coexplore_default_stage3_audit_and_proactive_cache_compaction(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify P1.1 default Stage-3 post-execution audit gate in `/coexplore` and P1.2 turn/cache-read compaction trigger."""
    fl_home = tmp_path / ".fermilink"
    monkeypatch.setenv("FERMILINK_HOME", str(fl_home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oa-test")

    peer_responses = iter(
        [
            "Stage-1 derivation: cache initial F_slow(t=0) across RESPA steps.",
            "VERDICT: WARN\nOff-by-one eval_real budget exceeded (181 > 180) in solver.py.",
            "Stage-1 derivation 2.",
            "VERDICT: PASS\nAll conservation laws and 180-call budget verified.",
        ]
    )

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "openai.com" in url:
            txt = next(peer_responses)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    "data: "
                    + json.dumps(
                        {
                            "choices": [
                                {"delta": {"content": txt}, "finish_reason": "stop"}
                            ],
                            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
                        }
                    )
                    + "\n\ndata: [DONE]\n\n"
                ).encode("utf-8"),
            )
        # Anthropic master compaction response
        return _sse_response(
            [
                (
                    "message_start",
                    json.dumps(
                        {
                            "type": "message_start",
                            "message": {"usage": {"input_tokens": 250}},
                        }
                    ),
                ),
                (
                    "content_block_delta",
                    json.dumps(
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {
                                "type": "text_delta",
                                "text": "### 1. Scientific Objective & Governing Equations\nPreserved Tc=2.2692, L=[16..48].",
                            },
                        }
                    ),
                ),
                (
                    "message_delta",
                    json.dumps(
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "end_turn"},
                            "usage": {"output_tokens": 40},
                        }
                    ),
                ),
            ]
        )

    ws = tmp_path / "coexplore_ws"
    ws.mkdir()

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(mock_handler)
        ) as client:
            rt = HarnessRuntime(
                cwd=ws,
                config_path=fl_home / "harness.json",
                auth_path=fl_home / "auth.json",
                sessions_root=fl_home / "sessions",
                http_client=client,
            )
            rt.config.memory_path = "session"
            rt.initialize_memory_file()
            out: list[str] = []

            # 1. `/coexplore --no-audit` disables Stage-3 post_turn_hook
            res_no = await dispatch_slash_command(
                "/coexplore --no-audit Derive symplectic integrator",
                runtime=rt,
                emit=out.append,
            )
            assert res_no.post_turn_hook is None

            # Reset peer iterator for full 2-case test (WARN -> remediation, PASS -> None)
            nonlocal peer_responses
            peer_responses = iter(
                [
                    "Stage-1 derivation: cache initial F_slow(t=0).",
                    "VERDICT: WARN\nOff-by-one eval_real budget exceeded (181 > 180) in solver.py.",
                    "Stage-1 clean run.",
                    "VERDICT: PASS\nAll 180 force calls and shadow energy drift verified.",
                ]
            )

            # 2. Default `/coexplore` attaches Stage-3 hook; creating `solver.py` triggers WARN remediation prompt!
            res_warn = await dispatch_slash_command(
                "/coexplore Derive RESPA shadow map",
                runtime=rt,
                emit=out.append,
            )
            assert res_warn.post_turn_hook is not None
            (ws / "solver.py").write_text("def solve(): return 181\n", encoding="utf-8")
            (ws / "results.json").write_text('{"drift": 1e-6}\n', encoding="utf-8")
            audit_msgs: list[str] = []
            remediation = await res_warn.post_turn_hook(audit_msgs.append)
            assert any("Stage 3" in m for m in audit_msgs)
            assert remediation is not None
            assert "181 > 180" in remediation

            # 3. When Stage-3 peer audit returns `VERDICT: PASS`, returns `None` and records pass in `~/.fermilink` memory!
            res_pass = await dispatch_slash_command(
                "/coexplore Verify fixed RESPA solver",
                runtime=rt,
                emit=out.append,
            )
            assert res_pass.post_turn_hook is not None
            (ws / "solver.py").write_text("def solve(): return 180\n", encoding="utf-8")
            rem_none = await res_pass.post_turn_hook(audit_msgs.append)
            assert rem_none is None
            assert rt.memory_path is not None
            assert "VERDICT: PASS" in rt.memory_path.read_text(encoding="utf-8")

            # 4. Compaction triggers: context pressure by default, cache-read economy only when opted in
            from fermilink.harness.types import TokenUsage

            rt.session.append_message(ChatMessage(role="user", text="Turn 1"))
            rt.session.append_message(
                ChatMessage(
                    role="assistant",
                    text="Done 1",
                    usage=TokenUsage(
                        input_tokens=8_000,
                        cache_read_tokens=480_000,
                        output_tokens=1_200,
                        context_tokens=22_000,
                    ),
                )
            )
            assert rt.should_auto_compact_pre_turn() is False
            rt.session.append_message(ChatMessage(role="user", text="Turn 2"))
            rt.session.append_message(
                ChatMessage(
                    role="assistant",
                    text="Done 2",
                    usage=TokenUsage(
                        input_tokens=9_000,
                        cache_read_tokens=460_000,
                        output_tokens=1_400,
                        context_tokens=31_000,
                    ),
                )
            )
            # Cumulative branch cache_read = 940,000 across 2 turns, while context_tokens=31k << 170k (85%).
            # By default only real context pressure triggers compaction, so nothing fires here...
            assert rt.session.latest_prompt_tokens == 31_000
            assert rt.config.auto_compact_economy is False
            assert rt.should_auto_compact_pre_turn() is False
            # ...and the cache-read / turn-count triggers apply only when explicitly opted in.
            rt.config.auto_compact_economy = True
            assert rt.should_auto_compact_pre_turn() is True

            await rt.compact_session()
            # The full pre-compaction transcript is archived and referenced from the summary.
            assert rt.last_compaction_archive is not None
            archive_txt = rt.last_compaction_archive.read_text(encoding="utf-8")
            assert "Turn 1" in archive_txt and "Done 2" in archive_txt
            assert str(rt.last_compaction_archive) in rt.session.build_active_messages()[0].text
            # After compaction, active branch metrics reset AND compacted ledger is synced to `~/.fermilink` memory!
            assert rt.should_auto_compact_pre_turn() is False
            mem_txt = rt.memory_path.read_text(encoding="utf-8")
            assert "## Latest Compacted State Ledger" in mem_txt
            assert "Preserved Tc=2.2692" in mem_txt

    asyncio.run(_run())


def test_p1_3_turn_wall_clock_budget_triggers_75pct_wrapup_sprint(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify P1.3 75% wall-clock checkpoint interrupts runaway exploration and completes deliverables via resumed wrap-up."""
    fl_home = tmp_path / ".fermilink"
    monkeypatch.setenv("FERMILINK_HOME", str(fl_home))
    ws = tmp_path / "budget_ws"
    ws.mkdir()

    fake_codex = tmp_path / "fake-codex-budget"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys, time\n"
        "argv = sys.argv[1:]\n"
        "is_resume = len(argv) >= 2 and argv[0] == 'exec' and argv[1] == 'resume'\n"
        "prompt = argv[-1]\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'thr_budget_75'}), flush=True)\n"
        "if not is_resume:\n"
        "    print(json.dumps({'type': 'item.completed', 'item': {'type': 'reasoning', 'text': 'Exploring parameter grid...'}}), flush=True)\n"
        "    time.sleep(5.0)\n"
        "    sys.exit(0)\n"
        "if 'Time-budget checkpoint' in prompt:\n"
        "    pathlib.Path('deliverable.json').write_text(json.dumps({'converged': True, 'shots_used': 12}), encoding='utf-8')\n"
        "    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Wrap-up deliverable finalized.'}}), flush=True)\n"
        "    print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 2400, 'cached_input_tokens': 2000, 'output_tokens': 65}}), flush=True)\n"
        "    sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    monkeypatch.setenv("FERMILINK_CODEX_BIN", str(fake_codex))

    async def _run() -> None:
        rt = HarnessRuntime(
            cwd=ws,
            config_path=fl_home / "harness.json",
            auth_path=fl_home / "auth.json",
            sessions_root=fl_home / "sessions",
        )
        rt.config.master = parse_model_spec("harness::codex")
        rt.config.turn_budget_sec = 2
        events: list[StreamEvent] = []
        ans = await rt.run_user_turn(
            "Run long derivation and write deliverable.json",
            on_event=events.append,
        )
        assert ans is not None
        assert "Wrap-up deliverable finalized." in ans.text
        assert (ws / "deliverable.json").is_file()
        assert any(
            ev.kind == "status" and "75% turn budget reached" in ev.text
            for ev in events
        )
        st = rt.session.get_cli_session_state("harness::codex")
        assert st is not None and st["native_id"] == "thr_budget_75"

    asyncio.run(_run())


def test_system_prompt_has_no_workspace_triggered_protocol_block(
    tmp_path: Path, monkeypatch
) -> None:
    """The core prompt must not change because of benchmark-style file names or env variables."""
    plain_ws = tmp_path / "plain_ws"
    plain_ws.mkdir()
    p_plain = build_minimal_system_prompt(
        cwd=plain_ws, tool_summaries=[], skills=[], is_cli_harness=True
    )

    lab_ws = tmp_path / "lab_ws"
    lab_ws.mkdir()
    (lab_ws / "INSTRUMENT.md").write_text("# Lab notes\n", encoding="utf-8")
    (lab_ws / "counterfactual_queries.json").write_text("[]\n", encoding="utf-8")
    monkeypatch.setenv("PB_INSTRUMENT_URL", "http://127.0.0.1:18999")
    p_lab = build_minimal_system_prompt(
        cwd=lab_ws, tool_summaries=[], skills=[], is_cli_harness=True
    )

    assert "<experimental_protocol" not in p_lab
    assert p_lab.replace(str(lab_ws.resolve()), "") == p_plain.replace(
        str(plain_ws.resolve()), ""
    )


def test_p2_1_codex_and_claude_cli_prompt_and_tool_schema_slimming(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify P2.1 passes `model_instructions_file` + `mcp_servers={}` to Codex and `--strict-mcp-config --tools` to Claude."""
    fl_home = tmp_path / ".fermilink"
    monkeypatch.setenv("FERMILINK_HOME", str(fl_home))
    monkeypatch.setenv("FERMILINK_CODEX_CUSTOM_INSTRUCTIONS", "1")
    ws = tmp_path / "slim_ws"
    ws.mkdir()

    codex_log = tmp_path / "codex_calls.jsonl"
    fake_codex = tmp_path / "fake-codex-slim"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, re, sys\n"
        "if '--version' in sys.argv:\n"
        "    print('codex-cli 0.171.0')\n"
        "    sys.exit(0)\n"
        "argv = sys.argv[1:]\n"
        "joined = ' '.join(argv)\n"
        "m = re.search(r'model_instructions_file=\"([^\"]+)\"', joined)\n"
        "sys_content = pathlib.Path(m.group(1)).read_text(encoding='utf-8') if m else ''\n"
        f"with open({str(codex_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'argv': argv, 'sys_content': sys_content}) + '\\n')\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'thr_slim_1'}))\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Codex slim OK'}}))\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 500, 'cached_input_tokens': 400, 'output_tokens': 12}}))\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    monkeypatch.setenv("FERMILINK_CODEX_BIN", str(fake_codex))

    claude_log = tmp_path / "claude_calls.jsonl"
    fake_claude = tmp_path / "fake-claude-slim"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(claude_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'argv': sys.argv[1:]}) + '\\n')\n"
        "print(json.dumps({'type': 'result', 'session_id': 'cl_slim_1', 'result': 'Claude slim OK', 'usage': {'input_tokens': 10, 'cache_creation_input_tokens': 6500, 'output_tokens': 15}}))\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    monkeypatch.setenv("FERMILINK_CLAUDE_BIN", str(fake_claude))

    async def _run() -> None:
        sess = HarnessSession.create_new(ws, sessions_root=fl_home / "sessions")
        b_codex = CliHarnessBackend(
            parse_model_spec("harness::codex"),
            cwd=ws,
            session=sess,
            session_path=sess.session_path,
        )
        sess.append_message(ChatMessage(role="user", text="USER_REQ_1"))
        r1 = await b_codex.stream_turn(
            system_prompt="UNIQUE_FERMILINK_SCI_SYS_PROMPT",
            messages=sess.build_active_messages(),
            tools=[],
        )
        sess.append_message(r1.message)
        sess.append_message(ChatMessage(role="user", text="USER_REQ_2"))
        await b_codex.stream_turn(
            system_prompt="UNIQUE_FERMILINK_SCI_SYS_PROMPT",
            messages=sess.build_active_messages(),
            tools=[],
        )

        codex_calls = [
            json.loads(ln)
            for ln in codex_log.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert len(codex_calls) == 2
        # Turn 1: system prompt passed via model_instructions_file, NOT duplicated in user prompt!
        assert codex_calls[0]["sys_content"] == "UNIQUE_FERMILINK_SCI_SYS_PROMPT"
        assert "mcp_servers={}" in codex_calls[0]["argv"]
        assert codex_calls[0]["argv"][-1] == "USER_REQ_1"
        assert "UNIQUE_FERMILINK_SCI_SYS_PROMPT" not in codex_calls[0]["argv"][-1]
        # Turn 2 (`exec resume`): keeps identical `model_instructions_file` and `mcp_servers={}` prefix!
        assert codex_calls[1]["argv"][:2] == ["exec", "resume"]
        assert codex_calls[1]["sys_content"] == "UNIQUE_FERMILINK_SCI_SYS_PROMPT"
        assert "mcp_servers={}" in codex_calls[1]["argv"]
        assert codex_calls[1]["argv"][-1] == "USER_REQ_2"

        # Claude writable master vs read-only peer tool-schema slimming
        b_cl_rw = CliHarnessBackend(parse_model_spec("harness::claude"), cwd=ws)
        await b_cl_rw.stream_turn(
            system_prompt="SCI_CL",
            messages=[ChatMessage(role="user", text="Write code")],
            tools=[],
        )
        b_cl_ro = CliHarnessBackend(
            parse_model_spec("harness::claude"), cwd=ws, readonly=True
        )
        await b_cl_ro.stream_turn(
            system_prompt="SCI_CL",
            messages=[ChatMessage(role="user", text="Audit code")],
            tools=[],
        )
        claude_calls = [
            json.loads(ln)["argv"]
            for ln in claude_log.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert "--strict-mcp-config" in claude_calls[0]
        t_idx_rw = claude_calls[0].index("--tools")
        assert (
            claude_calls[0][t_idx_rw + 1]
            == "Bash,Read,Write,Edit,Glob,Grep,WebSearch,WebFetch"
        )
        assert "--strict-mcp-config" in claude_calls[1]
        t_idx_ro = claude_calls[1].index("--tools")
        assert claude_calls[1][t_idx_ro + 1] == "Read,Glob,Grep"

    asyncio.run(_run())


def test_p2_2_and_p2_3_sandwich_routing_and_deterministic_deliverable_preflight(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify P2.2 asymmetric sandwich Stage-2 routing and P2.3 zero-token deterministic AST/JSON/asset preflight."""
    from fermilink.harness.commands import (
        run_deterministic_deliverable_preflight,
        snapshot_workspace_deliverables,
    )
    from fermilink.harness.tui import build_harness_arg_parser

    fl_home = tmp_path / ".fermilink"
    monkeypatch.setenv("FERMILINK_HOME", str(fl_home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oa-test")

    # 1. CLI flags `--worker`, `--collab sandwich`, `--turn-budget` parse cleanly
    parser = build_harness_arg_parser()
    parsed = parser.parse_args(
        [
            "--collab",
            "sandwich",
            "--worker",
            "local/chemflow-qwen4",
            "--turn-budget",
            "900",
        ]
    )
    assert parsed.collab == "sandwich"
    assert parsed.worker == "local/chemflow-qwen4"
    assert parsed.turn_budget == 900

    # 2. Deterministic file checks: protected files, syntax errors, and JSON validity
    ws = tmp_path / "preflight_ws"
    ws.mkdir()
    ref_file = ws / "reference_energies.csv"
    ref_file.write_text("E\n-1.0\n", encoding="utf-8")
    ref_file.chmod(0o444)  # read-only = declared protected by the user
    readme = ws / "README.md"
    readme.write_text("notes\n", encoding="utf-8")
    (ws / "tests").mkdir()
    test_file = ws / "tests" / "test_energy.py"
    test_file.write_text("def test_x():\n    assert True\n", encoding="utf-8")
    big_data = ws / "reference_data.bin"
    big_data.write_bytes(b"\0" * 400_000)
    scratch = ws / "scratch_old.txt"
    scratch.write_text("old\n", encoding="utf-8")
    snap = snapshot_workspace_deliverables(ws)
    assert big_data.resolve() in snap  # large and binary files are covered too

    # 2a) New, valid files -> no findings (a textbook integrator loop is not flagged)
    (ws / "integrate.py").write_text(
        "def integrate(force, x, n_steps=180):\n"
        "    f = force(x)\n"
        "    for step in range(n_steps):\n"
        "        x = x + 0.01 * f\n"
        "        f = force(x)\n"
        "    return x\n",
        encoding="utf-8",
    )
    (ws / "clean_out.json").write_text(
        '{"energy_drift": 1.2e-7, "norm_ord": "inf"}\n', encoding="utf-8"
    )
    findings_ok, crit_ok = run_deterministic_deliverable_preflight(ws, snap)
    assert findings_ok == []
    assert crit_ok is False

    # 2b) Ordinary edits (README, tests) and a deleted scratch file are reported, never critical
    readme.write_text("notes\nmore\n", encoding="utf-8")
    test_file.write_text("def test_x():\n    assert 1 == 1\n", encoding="utf-8")
    scratch.unlink()
    findings_edit, crit_edit = run_deterministic_deliverable_preflight(ws, snap)
    joined_edit = "\n".join(findings_edit)
    assert crit_edit is False
    assert "CRITICAL" not in joined_edit
    assert "NOTE:MODIFIED_FILES" in joined_edit and "README.md" in joined_edit
    assert "WARN:DELETED_FILES" in joined_edit and "scratch_old.txt" in joined_edit

    # 2c) A changed read-only file and a syntax error are critical; NaN in JSON is a warning;
    #     a changed large binary file is detected as well
    ref_file.chmod(0o644)
    ref_file.write_text("E\n-999\n", encoding="utf-8")
    big_data.write_bytes(b"\1" * 400_001)
    (ws / "bad_metrics.json").write_text('{"rate_k": NaN}\n', encoding="utf-8")
    (ws / "broken.py").write_text("def f(:\n    pass\n", encoding="utf-8")
    findings_crit, crit_flag = run_deterministic_deliverable_preflight(ws, snap)
    assert crit_flag is True
    joined_f = "\n".join(findings_crit)
    assert "CRITICAL:PROTECTED_FILE_CHANGED" in joined_f
    assert "reference_energies.csv" in joined_f
    assert "reference_data.bin" in joined_f
    assert "WARN:NON_FINITE_JSON" in joined_f
    assert "CRITICAL:PYTHON_SYNTAX_ERROR" in joined_f

    # 3. P2.2 Asymmetric Sandwich Routing in `/coexplore` + `/worker` + `/budget`
    def peer_mock(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                "data: "
                + json.dumps(
                    {
                        "choices": [
                            {
                                "delta": {"content": "Frontier Stage-1 derivation."},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 90, "completion_tokens": 20},
                    }
                )
                + "\n\ndata: [DONE]\n\n"
            ).encode("utf-8"),
        )

    async def _run() -> None:
        ws2 = tmp_path / "sandwich_ws"
        ws2.mkdir()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(peer_mock)
        ) as client:
            rt = HarnessRuntime(
                cwd=ws2,
                config_path=fl_home / "harness.json",
                auth_path=fl_home / "auth.json",
                sessions_root=fl_home / "sessions",
                http_client=client,
            )
            rt.config.master = parse_model_spec("anthropic/claude-opus-4-6")
            rt.config.peers = [parse_model_spec("openai/gpt-5.4")]
            rt.config.reasoning_effort = "high"

            out: list[str] = []
            await dispatch_slash_command(
                "/worker local/chemflow-qwen4", runtime=rt, emit=out.append
            )
            assert rt.config.collab_mode == "sandwich"
            assert (
                rt.config.worker is not None
                and rt.config.worker.spec_id == "local/chemflow-qwen4"
            )

            await dispatch_slash_command("/budget 600", runtime=rt, emit=out.append)
            assert rt.config.turn_budget_sec == 600

            res_sw = await dispatch_slash_command(
                "/coexplore Derive Marcus-Kramers rate",
                runtime=rt,
                emit=out.append,
            )
            assert res_sw.followup_model_override is not None
            assert res_sw.followup_model_override.spec_id == "local/chemflow-qwen4"
            assert res_sw.followup_effort_override == "medium"
            assert (
                res_sw.followup_master_prompt is not None
                and "SANDWICH STAGE-2 EXECUTION MODE" in res_sw.followup_master_prompt
            )

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Reliability, context management, and command-safety fixes (2026-12-14)
# ---------------------------------------------------------------------------


class _ScriptedBackend:
    """Minimal backend stub: replays a scripted list of results or exceptions."""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    async def stream_turn(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0) if self.script else self._final()
        if isinstance(item, Exception):
            raise item
        return item

    @staticmethod
    def _final():
        from fermilink.harness.types import AssistantTurnResult

        msg = ChatMessage(role="assistant", text="done", usage=TokenUsage())
        return AssistantTurnResult(message=msg, usage=TokenUsage())


def _api_runtime(tmp_path: Path, monkeypatch, backend, **config_kwargs) -> HarnessRuntime:
    from fermilink.harness import loop as loop_mod
    from fermilink.harness.types import ModelSpec

    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))
    monkeypatch.setattr(loop_mod, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(loop_mod, "TRANSIENT_RETRY_DELAYS_SEC", (0.0, 0.0))
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = HarnessConfig(
        master=ModelSpec(backend="api", provider="anthropic", model_id="claude-opus-5-5"),
        collab_mode="off",
        **config_kwargs,
    )
    return HarnessRuntime(
        cwd=ws,
        config=cfg,
        config_path=tmp_path / "harness.json",
        auth_path=tmp_path / "auth.json",
        sessions_root=tmp_path / "sessions",
    )


def _tool_turn(call_id: str, command: str = "echo hi", stop_reason: str = "tool_use"):
    from fermilink.harness.types import AssistantTurnResult, ToolCallBlock

    msg = ChatMessage(
        role="assistant",
        text="",
        tool_calls=[ToolCallBlock(id=call_id, name="bash", arguments={"command": command})],
        usage=TokenUsage(input_tokens=10, output_tokens=5),
    )
    return AssistantTurnResult(message=msg, usage=msg.usage, stop_reason=stop_reason)


def test_transient_failures_are_retried_then_reported(tmp_path: Path, monkeypatch) -> None:
    """Rate limits, overloads, and dropped connections are retried with a visible notice."""
    from fermilink.harness.backends import BackendError, TransientBackendError
    from fermilink.harness.backends.base import (
        backend_error_from_transport,
        raise_for_http_error,
    )

    # Transport failures and retryable HTTP statuses map to the retryable error type.
    assert isinstance(
        backend_error_from_transport("X", httpx.ConnectError("refused")), TransientBackendError
    )
    assert isinstance(
        backend_error_from_transport("X", httpx.ReadTimeout("slow")), TransientBackendError
    )

    async def _status_error(code: int) -> Exception:
        try:
            await raise_for_http_error(httpx.Response(code, json={"error": {"message": "m"}}), "X")
        except BackendError as exc:
            return exc
        raise AssertionError("expected an error")

    assert isinstance(asyncio.run(_status_error(529)), TransientBackendError)
    assert isinstance(asyncio.run(_status_error(429)), TransientBackendError)
    assert not isinstance(asyncio.run(_status_error(400)), TransientBackendError)

    # One transient failure, then success: the turn completes and the user is told.
    backend = _ScriptedBackend([TransientBackendError("X is overloaded")])
    rt = _api_runtime(tmp_path, monkeypatch, backend)
    events: list[StreamEvent] = []
    reply = asyncio.run(rt.run_user_turn("hello", on_event=events.append))
    assert reply is not None and reply.text == "done"
    notices = [e.text for e in events if e.kind == "notice"]
    assert any("Retrying" in n and "overloaded" in n for n in notices)

    # Failures beyond the retry allowance surface as an ordinary, catchable error.
    backend2 = _ScriptedBackend([TransientBackendError("down")] * 5)
    rt2 = _api_runtime(tmp_path, monkeypatch, backend2)
    with pytest.raises(BackendError):
        asyncio.run(rt2.run_user_turn("hello"))
    assert len(backend2.calls) == 3  # first try + two retries


def test_network_failure_from_api_backend_is_a_backend_error() -> None:
    """A refused connection must not escape as a raw `httpx` exception."""
    from fermilink.harness.backends import BackendError
    from fermilink.harness.types import ModelSpec

    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed")

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
            for backend in (
                AnthropicApiBackend(
                    ModelSpec(backend="api", provider="anthropic", model_id="claude-opus-5-5"),
                    api_key="k",
                    http_client=client,
                ),
                OpenAICompatApiBackend(
                    ModelSpec(backend="api", provider="local", model_id="m"),
                    api_key="EMPTY",
                    base_url="http://127.0.0.1:9/v1",
                    http_client=client,
                ),
                GeminiApiBackend(
                    ModelSpec(backend="api", provider="gemini", model_id="gemini-2.5-pro"),
                    api_key="k",
                    http_client=client,
                ),
            ):
                with pytest.raises(BackendError):
                    await backend.stream_turn(
                        system_prompt="s",
                        messages=[ChatMessage(role="user", text="hi")],
                        tools=[],
                    )

    asyncio.run(_run())


def test_custom_base_url_outranks_provider_default(tmp_path: Path, monkeypatch) -> None:
    """An endpoint set by env var or `/login` is used; the key is not sent to the default host."""
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    auth = tmp_path / "auth.json"
    spec = parse_model_spec("openai/gpt-5.4")

    assert resolve_api_credentials(spec, auth_path=auth)[1] == "https://api.openai.com/v1"
    monkeypatch.setenv("FERMILINK_OPENAI_BASE_URL", "https://gateway.example/v1")
    assert resolve_api_credentials(spec, auth_path=auth)[1] == "https://gateway.example/v1"
    monkeypatch.delenv("FERMILINK_OPENAI_BASE_URL")
    save_stored_auth(
        "openai", api_key="sk-stored", base_url="https://stored.example/v1", auth_path=auth
    )
    assert resolve_api_credentials(spec, auth_path=auth)[1] == "https://stored.example/v1"


def test_destructive_and_mistyped_commands_change_nothing(tmp_path: Path, monkeypatch) -> None:
    """`/memory clear` needs confirmation and keeps a backup; typos do not become settings."""
    from fermilink.harness import commands as commands_mod

    rt = _api_runtime(tmp_path, monkeypatch, _ScriptedBackend([]))
    monkeypatch.setattr(commands_mod, "probe_slurm_partitions", lambda *a, **k: [])
    out: list[str] = []

    async def _cmd(line: str) -> None:
        await dispatch_slash_command(line, runtime=rt, emit=out.append)

    async def _run() -> None:
        await _cmd("/memory init")
        await _cmd("/memory note lattice constant a = 3.52 angstrom")
        mem = rt.memory_path
        assert mem is not None and "3.52" in mem.read_text(encoding="utf-8")

        # Without confirmation nothing is touched.
        out.clear()
        await _cmd("/memory clear")
        assert mem.is_file() and "--yes" in out[-1]
        # A mistyped single word is not appended as a note.
        before = mem.read_text(encoding="utf-8")
        await _cmd("/memory hlep")
        assert mem.read_text(encoding="utf-8") == before and "Unknown `/memory` option" in out[-1]
        # Confirmed: the old notes survive as a dated backup.
        await _cmd("/memory clear --yes")
        assert not mem.exists()
        backups = list(mem.parent.glob(f"{mem.name}.cleared-*"))
        assert len(backups) == 1 and "3.52" in backups[0].read_text(encoding="utf-8")

        # `/hpc help` and `/hpc use` print usage instead of saving a partition named after them.
        for line in ("/hpc help", "/hpc use"):
            out.clear()
            await _cmd(line)
            assert "Usage" in out[-1]
            assert rt.config.hpc_profile is None and rt.hpc_profile_data is None

        # Unknown package names are not registered; `/pkg remove` unpins.
        out.clear()
        await _cmd("/pkg pyscff")
        assert rt.config.pinned_packages == [] and "not in the package catalog" in out[-1]
        assert "pyscf" in out[-1]  # close-match suggestion
        await _cmd("/pkg pyscf")
        assert rt.config.pinned_packages == ["pyscf"]
        await _cmd("/pkg remove pyscf")
        assert rt.config.pinned_packages == []

        # Unknown provider, bad animation value, and a non-finite budget are rejected.
        out.clear()
        await _cmd("/login antropic sk-x")
        assert "unknown provider" in out[-1] and not (tmp_path / "auth.json").exists()
        anim_before = rt.config.animations
        await _cmd("/anim of")
        assert rt.config.animations is anim_before and "Usage" in out[-1]
        await _cmd("/budget inf")
        assert rt.config.turn_budget_sec == 0 and "Usage" in out[-1]

    asyncio.run(_run())


def test_hpc_partition_is_checked_against_the_cluster(tmp_path: Path, monkeypatch) -> None:
    from fermilink.harness import commands as commands_mod
    from fermilink.harness.prompt import SlurmPartitionInfo

    rt = _api_runtime(tmp_path, monkeypatch, _ScriptedBackend([]))
    monkeypatch.setattr(
        commands_mod,
        "probe_slurm_partitions",
        lambda *a, **k: [SlurmPartitionInfo(name="regular", is_default=True)],
    )
    out: list[str] = []

    async def _run() -> None:
        await dispatch_slash_command("/hpc reguler", runtime=rt, emit=out.append)
        assert "not a partition on this cluster" in out[-1] and rt.config.hpc_profile is None
        await dispatch_slash_command("/hpc regular --time=01:00:00", runtime=rt, emit=out.append)
        assert rt.config.hpc_profile is not None
        assert rt.config.hpc_profile["slurm_default_partition"] == "regular"

    asyncio.run(_run())


def test_stale_tool_outputs_are_shortened_and_kept_on_disk(tmp_path: Path, monkeypatch) -> None:
    """Old log-like outputs shrink in the working context; originals stay readable on disk."""
    from fermilink.harness.types import ToolCallBlock, ToolResultBlock

    rt = _api_runtime(tmp_path, monkeypatch, _ScriptedBackend([]))
    sess = rt.session
    sess.append_message(ChatMessage(role="user", text="run the sweep"))
    big_log = "\n".join(f"step {i} energy = {-1.0 - i * 1e-3:.6f}" for i in range(2000))
    for i in range(12):
        name = "peer_agents" if i == 1 else "bash"
        sess.append_message(
            ChatMessage(
                role="assistant",
                tool_calls=[ToolCallBlock(id=f"c{i}", name=name, arguments={"command": f"run {i}"})],
                usage=TokenUsage(input_tokens=1000, output_tokens=10),
            )
        )
        sess.append_message(
            ChatMessage(
                role="tool",
                tool_results=[ToolResultBlock(tool_call_id=f"c{i}", name=name, content=big_log)],
            )
        )

    before_chars = sum(len(tr.content) for m in sess.build_active_messages() for tr in m.tool_results)
    events: list[StreamEvent] = []
    shortened = rt.trim_stale_outputs(on_event=events.append)
    # 12 results, the 6 most recent are kept; of the 6 older ones the peer review is never trimmed.
    assert shortened == 5
    assert any(e.kind == "notice" and "Shortened 5" in e.text for e in events)

    msgs = sess.build_active_messages()
    results = [tr for m in msgs for tr in m.tool_results]
    assert sum(len(tr.content) for tr in results) < before_chars * 0.75
    assert "older output shortened" in results[0].content
    assert results[0].content.startswith("step 0 energy")  # head kept
    assert "step 1999 energy" in results[0].content  # tail kept
    assert results[1].content == big_log  # peer_agents output untouched
    assert all(tr.content == big_log for tr in results[-6:])  # recent outputs untouched

    # The complete output is in a plain file the agent can read back.
    ref = results[0].content.split("Full output: `", 1)[1].split("`", 1)[0]
    assert Path(ref).read_text(encoding="utf-8") == big_log

    # Nothing is lost on disk: reloading keeps the trim, and the archive export is untrimmed.
    reloaded = HarnessSession.load_file(sess.session_path)
    assert "older output shortened" in reloaded.build_active_messages()[2].tool_results[0].content
    assert sess.render_active_transcript_markdown().count("step 1999 energy") == 12

    # A second pass finds nothing worth doing, and agent-CLI sessions are left alone.
    assert rt.trim_stale_outputs() == 0


def test_peer_audit_never_passes_without_a_review() -> None:
    from fermilink.harness.commands import (
        classify_peer_audit,
        extract_peer_verdict,
        peer_audit_requires_remediation,
    )
    from fermilink.harness.tools.peer_agents import PeerRunOutcome
    from fermilink.harness.types import ModelSpec

    spec = ModelSpec(backend="api", provider="openai", model_id="gpt-5.4")

    def _o(text: str = "", error: str | None = None) -> PeerRunOutcome:
        return PeerRunOutcome(spec=spec, text=text, usage=TokenUsage(), error=error)

    # No reviewer answered: inconclusive, never a pass.
    assert classify_peer_audit([_o(error="timeout"), _o(text="  ")]) == ("inconclusive", 0, 2)
    assert peer_audit_requires_remediation([_o(error="timeout")]) is False
    assert classify_peer_audit([]) == ("inconclusive", 0, 0)
    # One real PASS with one failed reviewer is reported as 1 of 2.
    assert classify_peer_audit([_o("VERDICT: PASS\nall good"), _o(error="x")]) == ("pass", 1, 2)
    # Any WARN/BLOCK calls for a fix-up; a review without a verdict is evaluated, not passed.
    assert classify_peer_audit([_o("VERDICT: PASS"), _o("VERDICT: WARN\nunits")])[0] == "remediate"
    assert classify_peer_audit([_o("The sign of the coupling term looks wrong.")])[0] == "remediate"

    assert extract_peer_verdict("**VERDICT:** PASS") == "PASS"
    assert extract_peer_verdict("Verdict - warn") == "WARN"
    assert extract_peer_verdict("solver.py VERDICT: PASS\nOverall VERDICT: BLOCK") == "BLOCK"
    assert extract_peer_verdict("I cannot issue VERDICT: PASS because the units differ.") is None
    assert extract_peer_verdict("no sign error found") is None


def test_anthropic_request_shape_follows_the_model_generation() -> None:
    """Every reasoning level maps to a request the model accepts, with a usable output ceiling."""
    from fermilink.harness.backends.anthropic_api import resolve_anthropic_generation_params as r

    # Current models: adaptive thinking + effort; a fixed budget would be rejected.
    for model in ("claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5", "claude-opus-4-8"):
        p = r(model, "max")
        assert p["thinking"]["type"] == "adaptive" and "budget_tokens" not in p["thinking"]
        assert p["output_config"] == {"effort": "max"}
        assert p["max_tokens"] >= 32_000
    # Thinking cannot be disabled on these; `off` becomes the lowest effort.
    assert r("claude-opus-5-5", "off") == {"max_tokens": 64_000, "output_config": {"effort": "low"}}
    assert r("claude-opus-4-8", "off")["thinking"] == {"type": "disabled"}
    # 4.6 has no `xhigh`.
    assert r("claude-sonnet-4-6", "xhigh")["output_config"] == {"effort": "high"}
    # Older models keep a manual budget that stays below the output ceiling.
    legacy = r("claude-haiku-4-5", "max")
    assert legacy["thinking"]["type"] == "enabled"
    assert 1024 <= legacy["thinking"]["budget_tokens"] < legacy["max_tokens"]
    assert "output_config" not in legacy
    assert "thinking" not in r("claude-haiku-4-5", "off")
    # Unknown or non-Claude ids keep the conservative default.
    assert r("my-gateway-model", "high") == {"max_tokens": 8_192}


def test_anthropic_replays_reply_verbatim_and_recovers_from_rejected_signature() -> None:
    from fermilink.harness.backends.anthropic_api import _convert_messages_for_anthropic
    from fermilink.harness.types import ModelSpec

    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        bodies.append(body)
        has_thinking = any(
            isinstance(b, dict) and b.get("type") == "thinking"
            for m in body["messages"]
            if isinstance(m.get("content"), list)
            for b in m["content"]
        )
        if has_thinking and len(bodies) == 2:
            return httpx.Response(
                400,
                json={"error": {"message": "messages.1.content.0: Invalid `signature` in `thinking` block."}},
            )

        def ev(payload: dict) -> tuple[str, str]:
            return payload["type"], json.dumps(payload)

        return _sse_response(
            [
                ev({"type": "message_start", "message": {"usage": {"input_tokens": 10}}}),
                ev({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
                ev({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "plan A"}}),
                ev({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sigA"}}),
                ev({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "t1", "name": "bash", "input": {}}}),
                ev({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"command\": \"ls\"}"}}),
                ev({"type": "content_block_start", "index": 2, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
                ev({"type": "content_block_delta", "index": 2, "delta": {"type": "signature_delta", "signature": "sigB"}}),
                ev({"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}}),
            ]
        )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            backend = AnthropicApiBackend(
                ModelSpec(backend="api", provider="anthropic", model_id="claude-opus-5-5"),
                api_key="k",
                http_client=client,
            )
            first = await backend.stream_turn(
                system_prompt="s", messages=[ChatMessage(role="user", text="go")], tools=[]
            )
            # Two thinking blocks keep their own signatures and their order.
            content = first.message.provider_content
            assert [b["type"] for b in content] == ["thinking", "tool_use", "thinking"]
            assert [b.get("signature") for b in content if b["type"] == "thinking"] == ["sigA", "sigB"]
            assert content[1]["input"] == {"command": "ls"}
            assert first.message.thinking_signature is None  # not merged into one

            from fermilink.harness.types import ToolResultBlock

            history = [
                ChatMessage(role="user", text="go"),
                first.message,
                ChatMessage(
                    role="tool",
                    tool_results=[ToolResultBlock(tool_call_id="t1", name="bash", content="a.py")],
                ),
            ]
            replayed = _convert_messages_for_anthropic(history)
            assert replayed[1]["content"] == content  # verbatim
            # A cache marker never lands on a thinking block, even if an assistant turn is last.
            tail = _convert_messages_for_anthropic(history[:2])[-1]["content"]
            assert "cache_control" not in tail[-1] and "cache_control" in tail[1]

            # The API rejects the replayed signatures once: the blocks are dropped and it retries.
            second = await backend.stream_turn(system_prompt="s", messages=history, tools=[])
            assert second.message.tool_calls[0].arguments == {"command": "ls"}
            assert len(bodies) == 3
            retried = bodies[2]["messages"][1]["content"]
            assert all(b["type"] != "thinking" for b in retried)

    asyncio.run(_run())


def test_turn_limits_are_reported_not_silent(tmp_path: Path, monkeypatch) -> None:
    from fermilink.harness import loop as loop_mod
    from fermilink.harness.types import AssistantTurnResult

    # Step limit: the turn stops with a visible notice.
    backend = _ScriptedBackend([_tool_turn(f"c{i}") for i in range(10)])
    rt = _api_runtime(tmp_path, monkeypatch, backend, max_tool_steps=3)
    events: list[StreamEvent] = []
    asyncio.run(rt.run_user_turn("loop forever", on_event=events.append))
    assert len(backend.calls) == 3
    assert any(e.kind == "notice" and "3 tool steps" in e.text for e in events)

    # Wall-clock budget for API models: checked between steps, with a 75% warning to the model.
    clock = {"t": 0.0}
    monkeypatch.setattr(loop_mod.time, "monotonic", lambda: clock["t"])

    class _SlowBackend(_ScriptedBackend):
        async def stream_turn(self, **kwargs):
            clock["t"] += 40.0
            return await super().stream_turn(**kwargs)

    slow = _SlowBackend([_tool_turn(f"s{i}") for i in range(10)])
    rt2 = _api_runtime(tmp_path, monkeypatch, slow, turn_budget_sec=100)
    events2: list[StreamEvent] = []
    asyncio.run(rt2.run_user_turn("long job", on_event=events2.append))
    assert any(e.kind == "notice" and "wall-clock budget" in e.text for e in events2)
    assert len(slow.calls) == 3  # 40s, 80s, 120s -> stopped before a 4th step
    tool_texts = [tr.content for m in rt2.session.build_active_messages() for tr in m.tool_results]
    assert any("Time budget notice" in t for t in tool_texts)

    # Output cut-off: the user is told and the model is asked to continue.
    cut = AssistantTurnResult(
        message=ChatMessage(role="assistant", text="def f():", usage=TokenUsage()),
        usage=TokenUsage(),
        stop_reason="max_tokens",
    )
    cut_backend = _ScriptedBackend([cut])
    rt3 = _api_runtime(tmp_path, monkeypatch, cut_backend)
    events3: list[StreamEvent] = []
    reply = asyncio.run(rt3.run_user_turn("write a long file", on_event=events3.append))
    assert reply is not None and reply.text == "done"
    assert any(e.kind == "notice" and "cut off" in e.text for e in events3)
    assert any("cut off by the output-token limit" in m.text for m in rt3.session.build_active_messages())


def test_footer_shows_dollars_only_for_api_usage(tmp_path: Path, monkeypatch) -> None:
    from fermilink.harness.types import ModelSpec

    rt = _api_runtime(tmp_path, monkeypatch, _ScriptedBackend([]))
    rt.session.append_message(
        ChatMessage(role="assistant", text="a", usage=TokenUsage(input_tokens=10, cost_usd=0.25))
    )
    assert "$0.250" in rt.format_footer_lines(width=120)[1]

    cli_rt = _api_runtime(tmp_path, monkeypatch, _ScriptedBackend([]))
    cli_rt.config.master = ModelSpec(backend="harness", provider="codex", model_id="default")
    cli_rt.session.append_message(
        ChatMessage(
            role="assistant",
            text="a",
            usage=TokenUsage(input_tokens=10, cost_usd=1.29, is_harness_or_sub=True),
        )
    )
    line2 = cli_rt.format_footer_lines(width=120)[1]
    assert "$" not in line2 and "harness::codex" in line2
    # An API-billed peer still shows its cost; an agent-CLI peer does not.
    cli_rt.session.record_peer_usage(
        spec_id="harness::claude", usage=TokenUsage(cost_usd=0.5, is_harness_or_sub=True)
    )
    assert "$" not in cli_rt.format_footer_lines(width=120)[1]
    cli_rt.session.record_peer_usage(spec_id="openai/gpt-5.4", usage=TokenUsage(cost_usd=0.04))
    assert "peers $0.040" in cli_rt.format_footer_lines(width=120)[1]


# ---------------------------------------------------------------------------
# `job_wait` outcome reporting: PID exit status, SLURM without accounting, log tails.
# Hermetic: scheduler commands are answered by `FakeSlurm`, PID cases use short-lived
# local processes, and all paths live under `tmp_path`.
# ---------------------------------------------------------------------------


pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None or shutil.which("ps") is None,
    reason="needs POSIX process tools",
)

# Above the largest PID Linux can assign, so it never names a real process.
NEVER_A_PID = 4_200_000
FAST = {"poll_interval_sec": 0.2, "max_wait_sec": 20.0}


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FERMILINK_HOME", str(tmp_path / ".fermilink"))
    monkeypatch.delenv("FERMILINK_SESSION_FILE", raising=False)
    monkeypatch.setattr(jw, "PID_EXIT_FILE_GRACE_SECONDS", 0.3)


def _session(tmp_path: Path) -> HarnessSession:
    return HarnessSession.create_new(tmp_path, sessions_root=tmp_path / "sessions")


def _wait(
    arguments: dict[str, Any],
    tmp_path: Path,
    session: HarnessSession | None = None,
) -> tuple[ToolResultBlock, dict[str, Any]]:
    ctx = ToolContext(cwd=tmp_path, session=session)
    result = asyncio.run(jw.JobWaitTool().execute({**FAST, **arguments}, ctx))
    return result, json.loads(result.content)


def _job(payload: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    return next(job for job in payload["jobs"] if job.get(key) == value)


def _launch_with_recipe(command: str, cwd: Path) -> int:
    """Start `command` with the advertised launch recipe; returns the wrapper PID."""
    line = jw.EXIT_FILE_LAUNCH_RECIPE.replace("<command>", command)
    out = subprocess.run(
        ["bash", "-c", line],
        cwd=cwd,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=True,
    )
    return int(out.stdout.strip())


def _launch_detached(command: str, cwd: Path) -> int:
    """Start a detached job that writes no exit file; it is not our child process."""
    out = subprocess.run(
        ["bash", "-c", f"nohup bash -c '{command}' > /dev/null 2>&1 & echo $!"],
        cwd=cwd,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=True,
    )
    return int(out.stdout.strip())


def _kill_tree(pid: int) -> None:
    table = jw._read_process_table()
    for child, (parent, _cpu) in table.items():
        if parent == pid:
            _kill_tree(child)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _wait_until_gone(pid: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while jw.pid_is_alive(pid):
        assert time.monotonic() < deadline, f"PID {pid} did not exit"
        time.sleep(0.05)


# ---------------------------------------------------------------------------
# Defect 1: PID outcomes
# ---------------------------------------------------------------------------


def test_recipe_exit_zero_is_verified_completed(tmp_path: Path) -> None:
    sess = _session(tmp_path)
    pid = _launch_with_recipe("sleep 0.4", tmp_path)

    res, payload = _wait({"pids": [pid], "exit_files": ["run.exit"]}, tmp_path, sess)

    assert res.is_error is False
    assert payload["wake_reason"] == "all_completed"
    assert payload["completed_pids"] == [pid]
    assert payload["failed_pids"] == [] and payload["unverified_pids"] == []
    job = _job(payload, "pid", pid)
    assert job["state"] == "COMPLETED"
    assert job["exit_code"] == 0
    assert job["exit_status_source"] == "exit_file"
    assert job["exit_file"] == str((tmp_path / "run.exit").resolve())
    assert sess.tracked_jobs[f"pid:{pid}"].state == "COMPLETED"
    assert res.details == payload


def test_recipe_nonzero_exit_is_failed_with_code(tmp_path: Path) -> None:
    sess = _session(tmp_path)
    pid = _launch_with_recipe('sleep 0.4; sh -c "exit 3"', tmp_path)

    res, payload = _wait({"pids": [pid], "exit_files": ["run.exit"]}, tmp_path, sess)

    assert res.is_error is True
    assert payload["wake_reason"] == "pid_failed"
    assert payload["completed_pids"] == []
    assert payload["failed_pids"] == [{"pid": pid, "exit_code": 3}]
    job = _job(payload, "pid", pid)
    assert job["state"] == "FAILED"
    assert "exit code 3" in job["message"]
    assert sess.tracked_jobs[f"pid:{pid}"].state == "FAILED"


def test_exited_pid_without_exit_status_is_never_completed(tmp_path: Path) -> None:
    sess = _session(tmp_path)
    # A crashing job launched without the recipe: nothing records its exit status.
    pid = _launch_detached('sleep 1; sh -c "exit 9"', tmp_path)

    res, payload = _wait({"pids": [pid]}, tmp_path, sess)

    assert res.is_error is False
    assert payload["wake_reason"] == "all_finished_unverified"
    assert payload["completed_pids"] == []
    assert payload["unverified_pids"] == [{"pid": pid, "state": "EXITED"}]
    job = _job(payload, "pid", pid)
    assert job["state"] == "EXITED"
    assert "exit status is unknown" in job["message"]
    assert "log" in job["message"]
    assert "NOT verified" in payload["summary"]
    assert sess.tracked_jobs[f"pid:{pid}"].state == "EXITED"


def test_pid_that_never_existed_is_not_found(tmp_path: Path) -> None:
    sess = _session(tmp_path)

    res, payload = _wait({"pids": [NEVER_A_PID]}, tmp_path, sess)

    assert res.is_error is False
    assert payload["wake_reason"] == "all_finished_unverified"
    assert payload["elapsed_sec"] < 2.0
    assert payload["completed_pids"] == []
    assert payload["unverified_pids"] == [{"pid": NEVER_A_PID, "state": "NOT_FOUND"}]
    job = _job(payload, "pid", NEVER_A_PID)
    assert "not running when the wait began" in job["message"]
    assert "PID may be wrong" in job["message"]
    assert sess.tracked_jobs[f"pid:{NEVER_A_PID}"].state == "NOT_FOUND"


@pytest.mark.parametrize(
    ("command", "state", "wake_reason", "is_error"),
    [
        ("true", "COMPLETED", "all_completed", False),
        ('sh -c "exit 4"', "FAILED", "pid_failed", True),
    ],
)
def test_job_that_finished_before_the_wait_uses_its_exit_file(
    tmp_path: Path, command: str, state: str, wake_reason: str, is_error: bool
) -> None:
    pid = _launch_with_recipe(command, tmp_path)
    _wait_until_gone(pid)

    res, payload = _wait({"pids": [pid], "exit_files": ["run.exit"]}, tmp_path)

    assert payload["wake_reason"] == wake_reason
    assert res.is_error is is_error
    job = _job(payload, "pid", pid)
    assert job["state"] == state
    assert "already gone when the wait began" in job["message"]


def test_killed_wrapper_leaves_status_unknown_and_killed_command_fails(
    tmp_path: Path,
) -> None:
    async def _kill_later(pid: int) -> None:
        await asyncio.sleep(0.4)
        os.kill(pid, signal.SIGKILL)

    async def _run(victim_of: str) -> dict[str, Any]:
        workdir = tmp_path / victim_of
        workdir.mkdir()
        wrapper = _launch_with_recipe("sleep 30", workdir)
        deadline = time.monotonic() + 10.0
        while True:
            children = [
                child
                for child, (parent, _cpu) in jw._read_process_table().items()
                if parent == wrapper
            ]
            if children:
                break
            assert time.monotonic() < deadline, "wrapper never started its command"
            await asyncio.sleep(0.05)
        victim = wrapper if victim_of == "wrapper" else children[0]
        killer = asyncio.create_task(_kill_later(victim))
        try:
            result = await jw.JobWaitTool().execute(
                {**FAST, "pids": [wrapper], "exit_files": ["run.exit"]},
                ToolContext(cwd=workdir),
            )
            await killer
        finally:
            for pid in (wrapper, *children):
                _kill_tree(pid)
        return {**json.loads(result.content), "is_error": result.is_error}

    # The wrapper itself is killed: no exit file is ever written.
    lost = asyncio.run(_run("wrapper"))
    assert lost["wake_reason"] == "all_finished_unverified"
    assert lost["jobs"][0]["state"] == "EXITED"
    assert lost["completed_pids"] == []
    assert lost["is_error"] is False

    # Only the command is killed: the wrapper records 128+9.
    killed = asyncio.run(_run("command"))
    assert killed["wake_reason"] == "pid_failed"
    assert killed["jobs"][0]["state"] == "FAILED"
    assert killed["jobs"][0]["exit_code"] == 137
    assert "signal 9" in killed["jobs"][0]["message"]
    assert killed["is_error"] is True


def test_stale_exit_file_from_an_earlier_run_is_not_trusted(tmp_path: Path) -> None:
    (tmp_path / "run.exit").write_text("0\n", encoding="utf-8")
    pid = _launch_detached("sleep 1", tmp_path)

    res, payload = _wait({"pids": [pid], "exit_files": ["run.exit"]}, tmp_path)

    assert payload["wake_reason"] == "all_finished_unverified"
    job = _job(payload, "pid", pid)
    assert job["state"] == "EXITED"
    assert "left over from an earlier run" in job["message"]
    assert res.is_error is False

    # The same leftover file is trusted again once the new run rewrites it.
    (tmp_path / "run.exit").write_text("17\n", encoding="utf-8")
    pid = _launch_with_recipe("sleep 0.5", tmp_path)
    _res, payload = _wait({"pids": [pid], "exit_files": ["run.exit"]}, tmp_path)
    assert payload["wake_reason"] == "all_completed"
    assert _job(payload, "pid", pid)["exit_code"] == 0


def test_exit_file_gets_a_grace_period_to_appear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jw, "PID_EXIT_FILE_GRACE_SECONDS", 5.0)
    pid = _launch_detached("sleep 0.3", tmp_path)
    # The status file is written by something else, well after the PID is gone.
    _launch_detached("sleep 1.0; echo 0 > late.tmp; mv late.tmp late.exit", tmp_path)

    _res, payload = _wait({"pids": [pid], "exit_files": ["late.exit"]}, tmp_path)

    assert payload["wake_reason"] == "all_completed"
    assert _job(payload, "pid", pid)["exit_status_source"] == "exit_file"

    monkeypatch.setattr(jw, "PID_EXIT_FILE_GRACE_SECONDS", 0.0)
    pid = _launch_detached("sleep 0.3", tmp_path)
    _res, payload = _wait({"pids": [pid], "exit_files": ["never.exit"]}, tmp_path)
    job = _job(payload, "pid", pid)
    assert payload["wake_reason"] == "all_finished_unverified"
    assert "never.exit is missing or does not contain an integer" in job["message"]


def test_exit_files_pair_with_pids_by_index(tmp_path: Path) -> None:
    (tmp_path / "a.exit").write_text("0\n", encoding="utf-8")
    (tmp_path / "b.exit").write_text("not a number\n", encoding="utf-8")
    (tmp_path / "c.exit").write_text("2\n", encoding="utf-8")
    first, second, third = NEVER_A_PID, NEVER_A_PID + 1, NEVER_A_PID + 2

    # Shorter list: PIDs without an entry have an unknown exit status.
    _res, payload = _wait(
        {"pids": [first, second, third], "exit_files": ["a.exit", "b.exit"]},
        tmp_path,
    )
    assert payload["wake_reason"] == "all_finished_unverified"
    assert payload["completed_pids"] == [first]
    assert payload["unverified_pids"] == [
        {"pid": second, "state": "NOT_FOUND"},
        {"pid": third, "state": "NOT_FOUND"},
    ]
    assert "exit_file" not in _job(payload, "pid", third)

    # A skipped non-positive PID and an empty entry keep the pairing aligned.
    res, payload = _wait(
        {"pids": [0, first, second], "exit_files": ["a.exit", "", "c.exit"]},
        tmp_path,
    )
    assert res.is_error is True
    assert payload["failed_pids"] == [{"pid": second, "exit_code": 2}]
    assert payload["unverified_pids"] == [{"pid": first, "state": "NOT_FOUND"}]


def test_direct_child_exit_status_is_verified_without_exit_file(
    tmp_path: Path,
) -> None:
    def _child(code: str) -> subprocess.Popen[bytes]:
        return subprocess.Popen([sys.executable, "-c", code])

    ok = _child("import time; time.sleep(0.3)")
    _res, payload = _wait({"pids": [ok.pid]}, tmp_path)
    ok.wait(timeout=5)
    assert payload["wake_reason"] == "all_completed"
    assert _job(payload, "pid", ok.pid)["exit_status_source"] == "waitpid"

    bad = _child("import sys, time; time.sleep(0.3); sys.exit(5)")
    res, payload = _wait({"pids": [bad.pid]}, tmp_path)
    bad.wait(timeout=5)
    assert res.is_error is True
    assert payload["wake_reason"] == "pid_failed"
    assert payload["failed_pids"] == [{"pid": bad.pid, "exit_code": 5}]


def test_wake_on_any_distinguishes_verified_from_unverified(tmp_path: Path) -> None:
    (tmp_path / "ok.exit").write_text("0\n", encoding="utf-8")
    runner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        _res, payload = _wait(
            {
                "pids": [NEVER_A_PID, runner.pid],
                "exit_files": ["ok.exit"],
                "wake_on": "any",
            },
            tmp_path,
        )
        assert payload["wake_reason"] == "any_completed"
        assert payload["alive_pids"] == [runner.pid]
        assert _job(payload, "pid", runner.pid)["state"] == "RUNNING"

        _res, payload = _wait(
            {"pids": [NEVER_A_PID, runner.pid], "wake_on": "any"}, tmp_path
        )
        assert payload["wake_reason"] == "any_finished_unverified"
    finally:
        runner.kill()
        runner.wait(timeout=5)


# ---------------------------------------------------------------------------
# Defect 1: stall detection
# ---------------------------------------------------------------------------


def test_stall_detection_counts_descendant_cpu(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    child, grandchild = NEVER_A_PID, NEVER_A_PID + 1
    tables = iter(
        [
            # The wrapper itself never uses CPU; only its descendants do.
            {wrapper.pid: (1, 0.0), child: (wrapper.pid, 5.0)},
            {
                wrapper.pid: (1, 0.0),
                child: (wrapper.pid, 9.0),
                grandchild: (child, 3.0),
                NEVER_A_PID + 2: (1, 999.0),
            },
            {
                wrapper.pid: (1, 0.0),
                child: (wrapper.pid, 9.0),
                grandchild: (child, 3.0),
            },
            # A descendant exits: the total drops, which is still activity.
            {wrapper.pid: (1, 0.0), child: (wrapper.pid, 9.0)},
            {wrapper.pid: (1, 0.0), child: (wrapper.pid, 9.0)},
            {wrapper.pid: (1, 0.0), child: (wrapper.pid, 9.0)},
        ]
    )
    monkeypatch.setattr(jw, "_read_process_table", lambda: next(tables))
    try:
        alive, monitors, dead, _codes = jw._initialize_pid_monitors(
            [wrapper.pid], now_monotonic=0.0
        )
        assert (alive, dead) == ([wrapper.pid], [])
        assert monitors[wrapper.pid].last_cpu_seconds == 5.0

        def refresh(now: float, stall: float = 60.0) -> list[tuple[str, int]]:
            nonlocal monitors
            _alive, next_monitors, issues, _codes = jw._refresh_pid_monitors(
                [wrapper.pid], monitors, now_monotonic=now, stall_seconds=stall
            )
            monitors = next_monitors or monitors
            return issues

        assert refresh(100.0) == []
        assert monitors[wrapper.pid].last_cpu_seconds == 12.0
        # 59 s without progress is fine; `stall_sec=0` never reports a stall.
        assert refresh(159.0) == []
        assert refresh(200.0) == []
        assert monitors[wrapper.pid].last_cpu_seconds == 9.0
        assert refresh(100_000.0, stall=0.0) == []
        assert refresh(100_000.0) == [("stalled", wrapper.pid)]
    finally:
        wrapper.kill()
        wrapper.wait(timeout=5)


def test_process_table_sums_a_real_wrapper_and_its_child(tmp_path: Path) -> None:
    script = tmp_path / "burn.py"
    script.write_text(
        "import time\n"
        "while time.process_time() < 1.5:\n"
        "    pass\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    wrapper = subprocess.Popen(["bash", "-c", f'"{sys.executable}" "{script}"; true'])
    try:
        deadline = time.monotonic() + 30.0
        while True:
            table = jw._read_process_table()
            tree_cpu = jw._tree_cpu_seconds(wrapper.pid, table) or 0.0
            if tree_cpu >= 1.0:
                break
            assert time.monotonic() < deadline, "descendant CPU never showed up"
            time.sleep(0.1)
        own_cpu = table[wrapper.pid][1] or 0.0
        assert own_cpu < 1.0 <= tree_cpu
        assert table[os.getpid()][0] == os.getppid()
        assert jw._tree_cpu_seconds(NEVER_A_PID, table) is None
    finally:
        _kill_tree(wrapper.pid)
        wrapper.wait(timeout=5)


def test_stall_sec_zero_disables_and_absent_keeps_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []
    real_refresh = jw._refresh_pid_monitors

    def _spy(pid_numbers, monitors, *, now_monotonic, stall_seconds):
        seen.append(stall_seconds)
        return real_refresh(
            pid_numbers,
            monitors,
            now_monotonic=now_monotonic,
            stall_seconds=stall_seconds,
        )

    monkeypatch.setattr(jw, "_refresh_pid_monitors", _spy)
    runner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        for extra, expected in (
            ({"stall_sec": 0}, 0.0),
            ({}, 1800.0),
            ({"stall_sec": 45}, 45.0),
        ):
            seen.clear()
            _res, payload = _wait(
                {"pids": [runner.pid], "max_wait_sec": 0.5, **extra}, tmp_path
            )
            assert payload["wake_reason"] == "max_wait_reached"
            assert seen and set(seen) == {expected}
    finally:
        runner.kill()
        runner.wait(timeout=5)


# ---------------------------------------------------------------------------
# Defect 2: SLURM without accounting
# ---------------------------------------------------------------------------

INVALID_JOB = jw._SlurmCmd(
    "failed", "", "slurm_load_jobs error: Invalid job id specified\n"
)
ACCOUNTING_DISABLED = jw._SlurmCmd(
    "failed", "", "Slurm accounting storage is disabled\n"
)
CONTROLLER_DOWN = jw._SlurmCmd(
    "failed",
    "",
    "slurm_load_jobs error: Unable to contact slurm controller (connect failure)\n",
)
EXIT_CODES = {"COMPLETED": "0:0", "FAILED": "2:0", "TIMEOUT": "0:15"}


class FakeSlurm:
    """Canned `sacct` / `squeue` / `scontrol` answers for one `job_wait` call.

    `timelines[job_id]` lists what the controller reports on successive polls:
    a state name, `None` (job unknown to the controller), or `"DOWN"`
    (controller unreachable). The last entry repeats.
    """

    def __init__(
        self,
        out_dir: Path,
        timelines: dict[str, list[str | None]],
        *,
        accounting: str = "disabled",
        min_job_age: int | None = 300,
    ) -> None:
        self.out_dir = out_dir
        self.timelines = timelines
        self.accounting = accounting  # "disabled" | "missing" | "enabled"
        self.min_job_age = min_job_age
        self.calls: list[tuple[str, ...]] = []
        self._polls: dict[str, int] = {}
        self._probed = False

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeSlurm:
        monkeypatch.setattr(jw, "_run_slurm_command", self)
        monkeypatch.setattr(jw, "slurm_wait_tools_available", lambda: True)
        return self

    def count(self, name: str) -> int:
        return sum(1 for call in self.calls if call[0] == name)

    def _state(self, job_id: str, *, next_poll: bool) -> str | None:
        if next_poll:
            self._polls[job_id] = self._polls.get(job_id, 0) + 1
        timeline = self.timelines.get(job_id, [None])
        return timeline[min(max(self._polls.get(job_id, 0), 1), len(timeline)) - 1]

    def stdout_path(self, job_id: str) -> str:
        return str(self.out_dir / f"slurm-{job_id}.out")

    def stderr_path(self, job_id: str) -> str:
        return str(self.out_dir / f"slurm-{job_id}.err")

    def __call__(self, name: str, args: list[str]) -> jw._SlurmCmd:
        self.calls.append((name, *args))
        if name == "scontrol" and args[:2] == ["show", "config"]:
            if self.min_job_age is None:
                return CONTROLLER_DOWN
            return jw._SlurmCmd(
                "ok",
                "Configuration data as of 2026-01-01T00:00:00\n"
                "AccountingStorageType   = accounting_storage/none\n"
                f"MinJobAge               = {self.min_job_age} sec\n"
                "SLURM_VERSION           = 22.05.9\n",
            )
        job_id = args[-1] if name != "squeue" else args[args.index("-j") + 1]
        if name == "sacct":
            if self.accounting == "missing":
                return jw._SlurmCmd("missing")
            if self.accounting == "disabled":
                return ACCOUNTING_DISABLED
            # The first `sacct` call of a wait is the accounting probe, not a poll.
            state = self._state(job_id, next_poll=self._probed)
            self._probed = True
            if state is None:
                return jw._SlurmCmd("ok", "")
            code = EXIT_CODES.get(state, "0:0")
            return jw._SlurmCmd(
                "ok", f"{job_id}|{state}|{code}\n{job_id}.batch|{state}|{code}\n"
            )
        # With accounting enabled `sacct` leads each poll; otherwise `squeue` does.
        leads_poll = name == "squeue" and self.accounting != "enabled"
        state = self._state(job_id, next_poll=leads_poll)
        if state == "DOWN":
            return CONTROLLER_DOWN
        if state is None:
            return INVALID_JOB
        if name == "squeue":
            return jw._SlurmCmd("ok", f"{state}\n")
        return jw._SlurmCmd(
            "ok",
            f"JobId={job_id} JobName=fl-test UserId=user(1000) JobState={state} "
            f"Reason=None Requeue=1 Restarts=0 BatchFlag=1 "
            f"ExitCode={EXIT_CODES.get(state, '0:0')} DerivedExitCode=0:0 "
            f"RunTime=00:00:05 Command={self.out_dir}/job.sh WorkDir={self.out_dir} "
            f"StdErr={self.stderr_path(job_id)} StdIn=/dev/null "
            f"StdOut={self.stdout_path(job_id)} Power=\n",
        )


def test_no_accounting_probes_sacct_once_and_reports_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeSlurm(tmp_path, {"101": ["PENDING", "RUNNING", "COMPLETED"]})
    fake.install(monkeypatch)
    sess = _session(tmp_path)

    res, payload = _wait({"slurm_jobs": ["101"]}, tmp_path, sess)

    assert res.is_error is False
    assert payload["wake_reason"] == "all_completed"
    assert payload["completed_slurm_jobs"] == ["101"]
    job = _job(payload, "job_id", "101")
    assert job["state"] == "COMPLETED"
    assert job["exit_code"] == "0:0"
    assert job["stdout"] == fake.stdout_path("101")
    assert job["stderr"] == fake.stderr_path("101")
    assert sess.tracked_jobs["slurm:101"].state == "COMPLETED"
    # Accounting is detected once; `sacct` is not called again during the wait.
    assert fake.count("sacct") == 1
    assert fake.count("squeue") == 3


@pytest.mark.parametrize(
    "final_state",
    ["FAILED", "TIMEOUT", "CANCELLED", "OUT_OF_MEMORY", "NODE_FAIL", "PREEMPTED"],
)
def test_no_accounting_reports_each_failure_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, final_state: str
) -> None:
    fake = FakeSlurm(tmp_path, {"102": ["RUNNING", final_state]}).install(monkeypatch)
    sess = _session(tmp_path)

    res, payload = _wait({"slurm_jobs": ["102"]}, tmp_path, sess)

    assert res.is_error is True
    assert payload["wake_reason"] == "slurm_failed"
    assert payload["completed_slurm_jobs"] == []
    assert payload["failed_slurm_jobs"] == [{"job_id": "102", "state": final_state}]
    job = _job(payload, "job_id", "102")
    assert job["exit_code"] == EXIT_CODES.get(final_state, "0:0")
    assert fake.stdout_path("102") in job["message"]
    assert sess.tracked_jobs["slurm:102"].state == final_state


def test_job_that_leaves_the_queue_is_left_queue_not_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeSlurm(tmp_path, {"103": ["RUNNING", "RUNNING", None]})
    fake.install(monkeypatch)
    sess = _session(tmp_path)

    res, payload = _wait({"slurm_jobs": ["103"]}, tmp_path, sess)

    assert res.is_error is False
    assert payload["wake_reason"] == "all_finished_unverified"
    assert payload["completed_slurm_jobs"] == []
    assert payload["failed_slurm_jobs"] == [] and payload["slurm_issues"] == []
    assert payload["unverified_slurm_jobs"] == [
        {"job_id": "103", "state": "LEFT_QUEUE"}
    ]
    job = _job(payload, "job_id", "103")
    assert job["state"] == "LEFT_QUEUE"
    assert job["last_seen_state"] == "RUNNING"
    assert job["stdout"] == fake.stdout_path("103")
    assert "accounting is disabled" in job["message"]
    assert "Last seen state: RUNNING" in job["message"]
    assert fake.stdout_path("103") in job["message"]
    assert fake.stderr_path("103") in job["message"]
    tracked = sess.tracked_jobs["slurm:103"]
    assert tracked.state == "LEFT_QUEUE"
    assert tracked.log_path == fake.stdout_path("103")
    assert sess.active_jobs_summary() == []


def test_job_never_visible_returns_left_queue_on_the_first_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeSlurm(tmp_path, {}, accounting="missing").install(monkeypatch)

    res, payload = _wait({"slurm_jobs": ["999"], "poll_interval_sec": 30.0}, tmp_path)

    assert res.is_error is False
    assert payload["wake_reason"] == "all_finished_unverified"
    assert payload["elapsed_sec"] < 5.0
    job = _job(payload, "job_id", "999")
    assert job["state"] == "LEFT_QUEUE"
    assert "last_seen_state" not in job
    assert "never visible during this wait" in job["message"]
    assert "MinJobAge=300s" in job["message"]
    assert "job ID may be wrong" in job["message"]


@pytest.mark.parametrize(
    ("final_state", "wake_reason", "is_error"),
    [("COMPLETED", "all_completed", False), ("TIMEOUT", "slurm_failed", True)],
)
def test_final_state_from_an_earlier_wait_is_reused_from_the_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    final_state: str,
    wake_reason: str,
    is_error: bool,
) -> None:
    sess = _session(tmp_path)
    FakeSlurm(tmp_path, {"104": ["RUNNING", final_state]}).install(monkeypatch)
    _wait({"slurm_jobs": ["104"]}, tmp_path, sess)

    # Later, in a reloaded session, the controller has forgotten the job.
    reloaded = HarnessSession.load_file(sess.session_path)
    assert reloaded.tracked_jobs["slurm:104"].state == final_state
    FakeSlurm(tmp_path, {"104": [None]}).install(monkeypatch)
    res, payload = _wait({"slurm_jobs": ["104"]}, tmp_path, reloaded)

    assert payload["wake_reason"] == wake_reason
    assert res.is_error is is_error
    job = _job(payload, "job_id", "104")
    assert job["state"] == final_state
    assert job["source"] == "session_ledger"
    assert payload["unverified_slurm_jobs"] == []
    assert reloaded.tracked_jobs["slurm:104"].state == final_state


def test_earlier_wait_supplies_last_state_and_output_path_for_left_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sess = _session(tmp_path)
    fake = FakeSlurm(tmp_path, {"105": ["RUNNING"]}).install(monkeypatch)
    _res, first = _wait({"slurm_jobs": ["105"], "max_wait_sec": 0.5}, tmp_path, sess)
    assert first["wake_reason"] == "max_wait_reached"
    assert first["pending_slurm_jobs"] == ["105"]
    assert _job(first, "job_id", "105")["state"] == "RUNNING"

    FakeSlurm(tmp_path, {"105": [None]}).install(monkeypatch)
    _res, second = _wait({"slurm_jobs": ["105"]}, tmp_path, sess)

    job = _job(second, "job_id", "105")
    assert job["state"] == "LEFT_QUEUE"
    assert job["last_seen_state"] == "RUNNING"
    assert job["log_path"] == fake.stdout_path("105")
    assert fake.stdout_path("105") in job["message"]


def test_unreachable_controller_is_a_distinct_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeSlurm(tmp_path, {"106": ["RUNNING", "DOWN"]}).install(monkeypatch)
    sess = _session(tmp_path)

    res, payload = _wait({"slurm_jobs": ["106"]}, tmp_path, sess)

    assert res.is_error is True
    assert payload["wake_reason"] == "slurm_unqueryable"
    assert payload["slurm_issues"] == [{"status": "unqueryable", "job_id": "106"}]
    assert payload["unverified_slurm_jobs"] == []
    job = _job(payload, "job_id", "106")
    assert job["state"] == "UNQUERYABLE"
    assert "Unable to contact slurm controller" in job["detail"]
    assert "may still be queued or running" in job["message"]
    assert sess.tracked_jobs["slurm:106"].state == "UNQUERYABLE"
    # One good poll, then the configured number of consecutive failures.
    assert fake.count("squeue") == 1 + jw.SLURM_UNKNOWN_CONSECUTIVE_LIMIT


def test_brief_controller_outage_is_ridden_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeSlurm(
        tmp_path, {"107": ["RUNNING", "DOWN", "DOWN", "RUNNING", "COMPLETED"]}
    ).install(monkeypatch)

    res, payload = _wait({"slurm_jobs": ["107"]}, tmp_path)

    assert res.is_error is False
    assert payload["wake_reason"] == "all_completed"


@pytest.mark.parametrize(
    ("accounting", "min_job_age", "requested", "effective"),
    [
        ("disabled", 300, 600.0, 150.0),
        ("missing", 300, 600.0, 150.0),
        ("disabled", 300, 60.0, 60.0),
        ("disabled", None, 600.0, jw.SLURM_NO_ACCOUNTING_FALLBACK_POLL_SECONDS),
        ("disabled", 0, 600.0, 600.0),
        ("enabled", 300, 600.0, 600.0),
    ],
)
def test_poll_interval_is_capped_only_without_accounting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    accounting: str,
    min_job_age: int | None,
    requested: float,
    effective: float,
) -> None:
    FakeSlurm(
        tmp_path, {"108": ["COMPLETED"]}, accounting=accounting, min_job_age=min_job_age
    ).install(monkeypatch)

    _res, payload = _wait(
        {"slurm_jobs": ["108"], "poll_interval_sec": requested}, tmp_path
    )

    assert payload["wake_reason"] == "all_completed"
    assert payload["poll_interval_sec"] == effective
    if effective < requested:
        (note,) = payload["notes"]
        assert f"shortened from {requested:g}s to {effective:g}s" in note
        assert ("MinJobAge=300s" in note) is (min_job_age == 300)
    else:
        assert "notes" not in payload


def test_capped_interval_is_what_the_wait_actually_sleeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeSlurm(tmp_path, {"109": ["RUNNING", "COMPLETED"]}, min_job_age=1).install(
        monkeypatch
    )

    _res, payload = _wait({"slurm_jobs": ["109"], "poll_interval_sec": 120.0}, tmp_path)

    assert payload["wake_reason"] == "all_completed"
    assert payload["poll_interval_sec"] == 0.5
    assert payload["elapsed_sec"] < 10.0


def test_with_accounting_sacct_gives_state_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeSlurm(
        tmp_path, {"110": ["RUNNING", "RUNNING", "FAILED"]}, accounting="enabled"
    ).install(monkeypatch)

    res, payload = _wait({"slurm_jobs": ["110"]}, tmp_path)

    assert res.is_error is True
    assert payload["wake_reason"] == "slurm_failed"
    job = _job(payload, "job_id", "110")
    assert job["exit_code"] == "2:0"
    assert job["stdout"] == fake.stdout_path("110")
    assert "notes" not in payload
    # The probe plus one `sacct` per poll; output paths are fetched only once.
    assert fake.count("sacct") == 4
    assert fake.count("squeue") == 0
    assert fake.count("scontrol") == 1


def test_with_accounting_an_unknown_job_id_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeSlurm(tmp_path, {}, accounting="enabled").install(monkeypatch)
    sess = _session(tmp_path)

    res, payload = _wait(
        {"slurm_jobs": ["424242"], "poll_interval_sec": 30.0}, tmp_path, sess
    )

    assert res.is_error is True
    assert payload["wake_reason"] == "slurm_not_found"
    assert payload["elapsed_sec"] < 5.0
    assert payload["slurm_issues"] == [{"status": "not_found", "job_id": "424242"}]
    job = _job(payload, "job_id", "424242")
    assert job["state"] == "NOT_FOUND"
    assert "job ID is probably wrong" in job["message"]
    assert sess.tracked_jobs["slurm:424242"].state == "NOT_FOUND"


def test_mixed_jobs_are_all_completed_only_when_every_one_is_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "ok.exit").write_text("0\n", encoding="utf-8")
    FakeSlurm(
        tmp_path, {"111": ["RUNNING", "COMPLETED"], "112": ["RUNNING", None]}
    ).install(monkeypatch)

    _res, payload = _wait(
        {"slurm_jobs": ["111"], "pids": [NEVER_A_PID], "exit_files": ["ok.exit"]},
        tmp_path,
    )
    assert payload["wake_reason"] == "all_completed"
    assert [job["state"] for job in payload["jobs"]] == ["COMPLETED", "COMPLETED"]

    FakeSlurm(
        tmp_path, {"111": ["RUNNING", "COMPLETED"], "112": ["RUNNING", None]}
    ).install(monkeypatch)
    res, payload = _wait({"slurm_jobs": ["111", "112"]}, tmp_path)
    assert res.is_error is False
    assert payload["wake_reason"] == "all_finished_unverified"
    assert payload["completed_slurm_jobs"] == ["111"]
    assert [job["state"] for job in payload["jobs"]] == ["COMPLETED", "LEFT_QUEUE"]

    FakeSlurm(tmp_path, {"111": ["RUNNING"], "112": ["RUNNING", None]}).install(
        monkeypatch
    )
    _res, payload = _wait({"slurm_jobs": ["111", "112"], "wake_on": "any"}, tmp_path)
    assert payload["wake_reason"] == "any_finished_unverified"
    assert payload["pending_slurm_jobs"] == ["111"]


@pytest.mark.parametrize(
    ("sacct", "status"),
    [(ACCOUNTING_DISABLED, "left_queue"), (jw._SlurmCmd("ok", ""), "not_found")],
)
def test_scheduler_that_answers_without_listing_the_job_is_retried_first(
    monkeypatch: pytest.MonkeyPatch, sacct: jw._SlurmCmd, status: str
) -> None:
    monkeypatch.setattr(
        jw,
        "_run_slurm_command",
        lambda name, args: sacct if name == "sacct" else jw._SlurmCmd("ok", ""),
    )
    monitors: dict[str, jw._SlurmMonitor] = {}
    for poll in range(1, 4):
        pending, failed, issues, monitors = jw._refresh_slurm_monitors(
            ["115"], monitors, now_monotonic=float(poll), unknown_poll_limit=3
        )
        assert failed == []
        if poll < 3:
            assert (pending, issues) == (["115"], [])
    assert (pending, issues) == ([], [(status, "115")])


def test_query_slurm_job_state_keeps_its_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeSlurm(tmp_path, {"113": ["OUT_OF_MEMORY"]}).install(monkeypatch)

    assert jw.query_slurm_job_state("113") == "OUT_OF_MEMORY"
    assert jw.query_slurm_job_state("114") == "UNKNOWN"


def test_scontrol_record_parsing_handles_spaces_and_array_tasks() -> None:
    record = (
        "JobId=7 ArrayJobId=7 ArrayTaskId=1 JobName=a b JobState=COMPLETED "
        "Reason=None ExitCode=0:0 DerivedExitCode=0:0 "
        "StdErr=/scratch/my runs/slurm-7_1.err StdIn=/dev/null "
        "StdOut=/scratch/my runs/slurm-7_1.out Power=\n"
        "JobId=8 ArrayJobId=7 ArrayTaskId=2 JobName=a b JobState=FAILED "
        "Reason=NonZeroExitCode ExitCode=3:0 "
        "StdErr=/scratch/my runs/slurm-7_2.err StdIn=/dev/null "
        "StdOut=/scratch/my runs/slurm-7_2.out Power=\n"
    )

    assert jw._parse_scontrol_job(record) == (
        "FAILED",
        "3:0",
        "/scratch/my runs/slurm-7_2.out",
        "/scratch/my runs/slurm-7_2.err",
    )
    assert jw._parse_scontrol_job("") == (None, "", "", "")
    # A single record is parsed even when it is not on one line.
    assert jw._parse_scontrol_job(
        "JobId=5 JobName=x\n   JobState=TIMEOUT Reason=TimeLimit\n"
        "   Requeue=1 ExitCode=0:15\n   StdErr=/a/b.err\n   StdOut=/a/b.out\n"
    ) == ("TIMEOUT", "0:15", "/a/b.out", "/a/b.err")


# ---------------------------------------------------------------------------
# Defect 3: log tail, plus the command-line surface
# ---------------------------------------------------------------------------


def test_log_tail_reads_only_the_end_of_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "big.log"
    lines = [f"step {idx:07d} energy=-75.4" for idx in range(40_000)]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert log.stat().st_size > 10 * jw.LOG_TAIL_READ_BYTES

    real_read_bytes = Path.read_bytes

    def _no_full_read(self: Path) -> bytes:
        assert self != log, "the whole log was read"
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _no_full_read)
    assert jw._read_tail_lines(log, max_lines=3).splitlines() == lines[-3:]

    # However many lines are requested, no more than the tail window is read.
    monkeypatch.setattr(jw, "LOG_TAIL_READ_BYTES", 1000)
    tail = jw._read_tail_lines(log, max_lines=10**6)
    assert len(tail.encode("utf-8")) <= 1000
    assert tail.splitlines()[-1] == lines[-1]

    small = tmp_path / "small.log"
    small.write_text("a\nb\n", encoding="utf-8")
    assert jw._read_tail_lines(small) == "a\nb"
    assert jw._read_tail_lines(tmp_path / "absent.log") == ""

    alert, info = jw._check_log_watchers(
        [{"path": "big.log", "done_regex": r"step 0039999"}], cwd=tmp_path
    )
    assert alert == "log_done_detected" and info is not None


def test_cli_exit_file_flag_and_session_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ok.exit").write_text("0\n", encoding="utf-8")
    (tmp_path / "bad.exit").write_text("6\n", encoding="utf-8")
    sess = _session(tmp_path)
    monkeypatch.setenv("FERMILINK_SESSION_FILE", str(sess.session_path))
    common = ["--interval", "0.2", "--max-wait", "10"]

    assert (
        jw._cli_main(["--pid", str(NEVER_A_PID), "--exit-file", "ok.exit", *common])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["wake_reason"] == "all_completed"

    # Flags pair by position; the second PID has no exit file.
    rc = jw._cli_main(
        [
            "--pid",
            str(NEVER_A_PID),
            "--exit-file",
            "bad.exit",
            "--pid",
            str(NEVER_A_PID + 1),
            *common,
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["wake_reason"] == "pid_failed"
    assert payload["failed_pids"] == [{"pid": NEVER_A_PID, "exit_code": 6}]
    assert payload["unverified_pids"] == [
        {"pid": NEVER_A_PID + 1, "state": "NOT_FOUND"}
    ]

    # Existing flags still work without --exit-file.
    assert jw._cli_main(["--pid", str(NEVER_A_PID + 2), *common]) == 0
    assert (
        json.loads(capsys.readouterr().out)["wake_reason"] == "all_finished_unverified"
    )

    ledger = HarnessSession.load_file(sess.session_path).tracked_jobs
    assert ledger[f"pid:{NEVER_A_PID}"].state == "FAILED"
    assert ledger[f"pid:{NEVER_A_PID + 1}"].state == "NOT_FOUND"
    assert ledger[f"pid:{NEVER_A_PID + 2}"].state == "NOT_FOUND"


def test_tool_schema_documents_exit_files_and_wake_reasons() -> None:
    tool = jw.JobWaitTool()
    exit_files = tool.parameters["properties"]["exit_files"]

    assert exit_files["type"] == "array" and exit_files["items"] == {"type": "string"}
    assert "required" not in tool.parameters
    assert jw.EXIT_FILE_LAUNCH_RECIPE == (
        "rm -f run.exit; nohup bash -c '( <command> ); echo $? > run.exit' > run.log 2>&1 & echo $!"
    )
    assert jw.EXIT_FILE_LAUNCH_RECIPE in tool.description
    assert "echo $? > run.exit" in exit_files["description"]
    for word in ("exit_files", "EXITED", "NOT_FOUND", "LEFT_QUEUE"):
        assert word in tool.description
    for reason in jw.WAKE_REASON_SUMMARIES:
        assert f"`{reason}`" in tool.description
