"""Comprehensive tests for FermiLink's Pi-style interactive scientific agent harness."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import sys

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
    estimate_cost_usd,
    format_compact_tokens,
)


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
        assert body["thinking"]["type"] == "enabled"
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
            assert (workspace / "projects" / "memory.md").is_file()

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
