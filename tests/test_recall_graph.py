"""Tests for topic aliases, supersedes damping, alias bridge to FTS5, and bidirectional 2-hop PPR recall."""
from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path

from fake_providers import FakeChat
from freehand import server, session
from freehand.assistant import episodes, lifecycle, recall, reflection, rolling
from freehand.assistant import home as assistant_home
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore


def _write_topic(root: Path, slug: str, content: str) -> Path:
    topics_dir = root / "topics"
    topics_dir.mkdir(parents=True, exist_ok=True)
    path = topics_dir / f"{slug}.md"
    path.write_text(content, encoding="utf-8")
    return path


def test_topic_metadata_parsing_formats_and_backwards_compat(tmp_path):
    root = tmp_path / "ray-home"

    p_yaml_list = _write_topic(
        root,
        "yaml-list",
        (
            "---\n"
            "aliases:\n"
            "  - \"deploy rollback\"\n"
            "  - 发布回退\n"
            "  - 发布回退\n"
            "supersedes:\n"
            "  - [[old-a]]\n"
            "  - old-b\n"
            "  - yaml-list\n"
            "---\n"
            "# YAML List Topic\n"
            "Clean summary referencing [[peer-link]] and [[old-a]].\n"
        ),
    )
    parsed_list = recall._parse_topic_file(p_yaml_list)
    assert parsed_list["title"] == "YAML List Topic"
    assert parsed_list["aliases"] == ["deploy rollback", "发布回退"]
    assert parsed_list["supersedes"] == ["old-a", "old-b"]
    assert parsed_list["links"] == ["peer-link"]
    assert parsed_list["summary"].startswith("Clean summary")
    assert "---" not in parsed_list["summary"] and "aliases:" not in parsed_list["summary"]

    p_yaml_inline = _write_topic(
        root,
        "yaml-inline",
        (
            "---\n"
            "aliases: [foo, \"bar baz\"]\n"
            "supersedes: [old-x, [[old-y|Old Y]]]\n"
            "---\n"
            "# Inline Topic\n"
            "Inline body text.\n"
        ),
    )
    parsed_inline = recall._parse_topic_file(p_yaml_inline)
    assert parsed_inline["aliases"] == ["foo", "bar baz"]
    assert parsed_inline["supersedes"] == ["old-x", "old-y"]

    p_yaml_brackets = _write_topic(
        root,
        "yaml-brackets",
        (
            "---\n"
            "aliases: 发布回退，上线撤回, rollback\n"
            "supersedes: [[[old-c]], [[old-d]]]\n"
            "---\n"
            "# Mixed Comma Topic\n"
            "Mixed comma summary.\n"
        ),
    )
    parsed_brackets = recall._parse_topic_file(p_yaml_brackets)
    assert parsed_brackets["aliases"] == ["发布回退", "上线撤回", "rollback"]
    assert parsed_brackets["supersedes"] == ["old-c", "old-d"]

    p_plain_before = _write_topic(
        root,
        "plain-before",
        (
            "Aliases: 故障回退，emergency revert\n"
            "Supersedes: [[legacy-flow]]\n"
            "# Plain Before Title\n"
            "Summary after plain metadata before heading.\n"
        ),
    )
    parsed_before = recall._parse_topic_file(p_plain_before)
    assert parsed_before["title"] == "Plain Before Title"
    assert parsed_before["aliases"] == ["故障回退", "emergency revert"]
    assert parsed_before["supersedes"] == ["legacy-flow"]
    assert parsed_before["summary"] == "Summary after plain metadata before heading."

    p_plain_after = _write_topic(
        root,
        "plain-after",
        (
            "# Plain After Title\n"
            "Aliases:\n"
            "  - canary abort\n"
            "  - 灰度撤回\n"
            "Supersedes: [[old-canary]]\n"
            "Summary right after heading metadata.\n"
        ),
    )
    parsed_after = recall._parse_topic_file(p_plain_after)
    assert parsed_after["title"] == "Plain After Title"
    assert parsed_after["aliases"] == ["canary abort", "灰度撤回"]
    assert parsed_after["supersedes"] == ["old-canary"]
    assert parsed_after["summary"] == "Summary right after heading metadata."
    assert "Aliases:" not in parsed_after["body"] and "Supersedes:" not in parsed_after["body"]

    p_plain_md = _write_topic(
        root,
        "plain-md",
        "# Simple Note\nJust plain markdown referencing [[other-note]].\n",
    )
    parsed_plain = recall._parse_topic_file(p_plain_md)
    assert parsed_plain["title"] == "Simple Note"
    assert parsed_plain["aliases"] == []
    assert parsed_plain["supersedes"] == []
    assert parsed_plain["links"] == ["other-note"]
    assert parsed_plain["summary"] == "Just plain markdown referencing [[other-note]]."


def test_zero_overlap_alias_bridge_to_episodes_and_direct_priority(tmp_path):
    root = tmp_path / "ray-home"
    now = time.time()
    assert not (set(recall.extract_query_tokens("上线炸了怎么撤回")) & set(recall._tokenize_text("发版回滚")))

    _write_topic(
        root,
        "deploy-rollback",
        (
            "---\n"
            "aliases: [发版回滚, 上线炸了撤回]\n"
            "---\n"
            "# Production Recovery\n"
            "Drain traffic first, then revert the container image tag to the previous stable release.\n"
        ),
    )
    store = episodes.EpisodeStore(root / "episodes.sqlite")
    store.record_episode(
        session_id="s1",
        epoch_id=1,
        turn_index=1,
        user_text="记录上次发版回滚流程",
        assistant_text="上次发版回滚步骤：先切走流量，再把镜像回退到稳定版本。",
        timestamp=now - 3600,
    )

    block = recall.build_recall_context("上线炸了怎么撤回", home_root=root, now_ts=now)
    assert "[[deploy-rollback]]" in block
    assert "先切走流量" in block

    # Direct-query episode hits must rank ahead of alias-expanded episode hits.
    store.record_episode(
        session_id="s1",
        epoch_id=1,
        turn_index=2,
        user_text="如果上线炸了要立刻撤回怎么办",
        assistant_text="直连命中：立即触发紧急撤回脚本。",
        timestamp=now - 7200,
    )
    both = recall.build_recall_context("上线炸了怎么撤回", home_root=root, now_ts=now)
    assert "直连命中" in both and "先切走流量" in both
    assert both.index("直连命中") < both.index("先切走流量")

    # Paraphrased fuzzy alias match still surfaces topic and bridges historical episode.
    fuzzy = recall.build_recall_context("线上炸了要撤回", home_root=root, now_ts=now)
    assert "[[deploy-rollback]]" in fuzzy
    assert "先切走流量" in fuzzy


def test_bidirectional_reverse_link_and_forward_weight(tmp_path):
    root = tmp_path / "ray-home"
    _write_topic(root, "alpha-core", "# Alpha Core\nPrimary gateway dispatcher entrypoint.\n")
    _write_topic(root, "delta-caller", "# Delta Caller\nInvokes [[alpha-core]] during startup.\n")

    # Query terms match only alpha-core (not delta-caller's text), so delta-caller arrives purely via reverse link.
    rev_block = recall.build_recall_context("How does gateway dispatcher work?", home_root=root)
    assert "- Topic [[alpha-core]]" in rev_block
    assert "-> linked [[delta-caller]]" in rev_block

    # Adding a forward link from alpha-core to beta-target ranks beta-target ahead of reverse-linked delta-caller.
    _write_topic(root, "alpha-core", "# Alpha Core\nPrimary gateway dispatcher.\nCalls [[beta-target]].\n")
    _write_topic(root, "beta-target", "# Beta Target\nDirect downstream dependency.\n")
    both_block = recall.build_recall_context("How does gateway dispatcher work?", home_root=root)
    assert "-> linked [[beta-target]]" in both_block and "-> linked [[delta-caller]]" in both_block
    assert both_block.index("[[beta-target]]") < both_block.index("[[delta-caller]]")


def test_multipath_convergence_two_hop_cycles_and_no_three_hop_leak(tmp_path):
    root = tmp_path / "ray-home"
    _write_topic(root, "seed-one", "# Seed One\nConnects to [[shared-node]] and [[single-side]].\n")
    _write_topic(root, "seed-two", "# Seed Two\nConnects to [[shared-node]].\n")
    _write_topic(root, "shared-node", "# Shared Node\nConvergent node reached by both seeds.\n")
    _write_topic(root, "single-side", "# Single Side\nOnly reached by seed one.\n")

    conv = recall.build_recall_context("Compare seed one and seed two", home_root=root)
    assert "[[seed-one]]" in conv and "[[seed-two]]" in conv
    assert "[[shared-node]]" in conv and "[[single-side]]" in conv
    assert conv.index("[[shared-node]]") < conv.index("[[single-side]]")

    # 2-hop chain reaches mid & leaf but never leaks 3-hop node.
    chain_root = tmp_path / "chain-home"
    _write_topic(chain_root, "origin-svc", "# Origin Svc\nIngress router.\nStarts at [[relay-box]].\n")
    _write_topic(chain_root, "relay-box", "# Relay Box\nIntermediate stage.\nContinues to [[leaf-sink]].\n")
    _write_topic(chain_root, "leaf-sink", "# Leaf Sink\nSecond hop target.\nMentions [[far-vault]].\n")
    _write_topic(chain_root, "far-vault", "# Far Vault\nThree hops out.\n")

    chain = recall.build_recall_context("Explain origin ingress router", home_root=chain_root)
    assert "- Topic [[origin-svc]]" in chain
    assert "-> linked [[relay-box]]" in chain
    assert "-> linked [[leaf-sink]]" in chain
    assert "far-vault" not in chain

    # Cycles converge cleanly with finite bounded scores.
    topics_map = {
        "cyc-a": {"slug": "cyc-a", "title": "A", "summary": "A", "body": "", "links": ["cyc-b"],
                  "aliases": [], "supersedes": []},
        "cyc-b": {"slug": "cyc-b", "title": "B", "summary": "B", "body": "", "links": ["cyc-c"],
                  "aliases": [], "supersedes": []},
        "cyc-c": {"slug": "cyc-c", "title": "C", "summary": "C", "body": "", "links": ["cyc-a"],
                  "aliases": [], "supersedes": []},
    }
    ranked = recall._spread_activation(topics_map, {"cyc-a": 1.0}, {})
    assert {slug for _sc, slug in ranked} == {"cyc-b", "cyc-c"}
    assert all(math.isfinite(sc) and 0.0 < sc < 1.0 for sc, _slug in ranked)


def test_supersedes_contradiction_suppression_direct_and_associated(tmp_path):
    root = tmp_path / "ray-home"
    _write_topic(
        root,
        "old-policy",
        "# Old Auth Policy\nUse static long-lived API keys stored in config files.\n",
    )
    _write_topic(
        root,
        "new-policy",
        (
            "---\n"
            "supersedes: [[old-policy]]\n"
            "---\n"
            "# New Auth Policy\n"
            "Use short-lived OAuth tokens rotated automatically.\n"
        ),
    )

    direct = recall.build_recall_context("static long-lived API keys policy", home_root=root)
    assert "[[new-policy]]" in direct
    assert "[[old-policy]] (superseded by [[new-policy]])" in direct
    assert direct.index("[[new-policy]]") < direct.index("[[old-policy]]")

    # Superseded associated topic is damped and displaced by 3 active peers.
    assoc_root = tmp_path / "assoc-home"
    _write_topic(
        assoc_root,
        "hub-topic",
        "# Hub Topic\nReferences [[old-policy]], [[alpha-opt]], [[beta-opt]], and [[gamma-opt]].\n",
    )
    _write_topic(assoc_root, "old-policy", "# Old Policy\nLegacy static key rule.\n")
    _write_topic(
        assoc_root,
        "new-policy",
        "Supersedes: [[old-policy]]\n# New Policy\nOAuth token rule.\n",
    )
    _write_topic(assoc_root, "alpha-opt", "# Alpha Opt\nActive option A.\n")
    _write_topic(assoc_root, "beta-opt", "# Beta Opt\nActive option B.\n")
    _write_topic(assoc_root, "gamma-opt", "# Gamma Opt\nActive option C.\n")

    displaced = recall.build_recall_context("Review hub topic references", home_root=assoc_root)
    assert "-> linked [[alpha-opt]]" in displaced
    assert "-> linked [[beta-opt]]" in displaced
    assert "-> linked [[gamma-opt]]" in displaced
    assert "-> linked [[old-policy]]" not in displaced
    assert "- Topic [[old-policy]]" not in displaced

    # When hub links only to old-policy, the emitted line is clearly tagged.
    solo_root = tmp_path / "solo-home"
    _write_topic(solo_root, "hub-only-old", "# Hub Only Old\nPoints to [[old-policy]].\n")
    _write_topic(solo_root, "old-policy", "# Old Policy\nLegacy static key rule.\n")
    _write_topic(solo_root, "new-policy", "Supersedes: [[old-policy]]\n# New Policy\nModern OAuth rule.\n")

    tagged = recall.build_recall_context("Check hub only old details", home_root=solo_root)
    assert "-> linked [[old-policy]] (superseded by [[new-policy]])" in tagged


def test_200_topic_graph_spreading_activation_speed(tmp_path):
    root = tmp_path / "perf-home"
    topics_map: dict[str, dict[str, object]] = {}
    for i in range(200):
        slug = f"topic-{i:03d}"
        links = [f"topic-{(i + step) % 200:03d}" for step in (1, 3, 7, 13)]
        link_text = " ".join(f"[[{lk}]]" for lk in links)
        _write_topic(root, slug, f"# Topic {i:03d}\nNotes connecting {link_text}.\n")
        topics_map[slug] = {
            "slug": slug,
            "title": f"Topic {i:03d}",
            "summary": f"Notes connecting {link_text}.",
            "body": link_text,
            "links": links,
            "aliases": [],
            "supersedes": [],
        }

    t0 = time.perf_counter()
    ranked = recall._spread_activation(topics_map, {"topic-000": 4.0, "topic-010": 2.0}, {})
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.05, f"spreading activation too slow: {elapsed:.4f}s"
    assert ranked

    block = recall.build_recall_context("Summarize topic-000 notes", home_root=root)
    assert "[[topic-000]]" in block
    assert len(block) <= recall.DEFAULT_MAX_CHARS


def test_prompt_cache_safety_budget_and_reflection_prompts(tmp_path):
    root = tmp_path / "ray-home"
    _write_topic(
        root,
        "deploy-rollback",
        (
            "---\n"
            "aliases: [发版回滚, 上线炸了撤回]\n"
            "---\n"
            "# Production Recovery\n"
            + ("Very detailed deployment rollback instructions. " * 20)
            + "\n"
        ),
    )
    store = episodes.EpisodeStore(root / "episodes.sqlite")
    store.record_episode(
        session_id="s1",
        epoch_id=1,
        turn_index=1,
        user_text="发版回滚方案",
        assistant_text="上次发版回滚采用蓝绿切流回退。" * 10,
        timestamp=time.time() - 3600,
    )
    block_default = recall.build_recall_context("上线炸了怎么撤回", home_root=root)
    assert block_default and len(block_default) <= recall.DEFAULT_MAX_CHARS
    block_tight = recall.build_recall_context("上线炸了怎么撤回", home_root=root, max_chars=120)
    assert block_tight and len(block_tight) <= 120

    wrapped = (
        "<recalled-memory>\nprior note\n</recalled-memory>\n\n"
        "User asks <recalled-memory>literal</recalled-memory>"
    )
    assert recall.strip_recalled_memory(wrapped) == "User asks <recalled-memory>literal</recalled-memory>"
    extracted = episodes.extract_turn_fields([{"role": "user", "content": wrapped}])
    assert extracted["user_text"] == "User asks <recalled-memory>literal</recalled-memory>"

    # Reflection prompts guide light and daily passes to emit aliases and supersedes.
    home = assistant_home.AssistantHome(root)
    ctx = {"date": "2026-12-21", "week": "2026-W52", "episodes": [], "workers": [], "journals": [], "ideas": []}
    for tier in ("light", "daily"):
        prompt = reflection.build_reflection_prompt(tier, home, ctx)
        assert "aliases:" in prompt
        assert "supersedes: [[old-slug]]" in prompt

    # End-to-end canonical turn preserves prompt-cache prefix and strips recalled block before saving episode.
    srv = FakeChat([
        {"content": "已记录上次发版回滚方案：先切走流量。"},
        {"content": "好的，无关话题已收到。"},
        {"content": "请先切走流量再回退镜像。"},
    ])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    ch_store = ChannelStore()
    ch_store.allow_owner("local", "owner-1")
    gw = GatewayManager(hub, store=ch_store, adapters={"local": local})
    hub.gateway = gw
    gw.start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        live_home = assistant_home.AssistantHome()
        live_home.bootstrap()
        _write_topic(
            live_home.root,
            "deploy-rollback",
            (
                "---\n"
                "aliases: [发版回滚, 上线炸了撤回]\n"
                "---\n"
                "# Recovery\n"
                "Drain traffic and revert image.\n"
            ),
        )

        r1 = local.submit(
            {"text": "上次发版回滚步骤是先切走流量。", "chat_id": "dm-1", "sender_id": "owner-1"},
            wait=True,
            timeout=20,
        )
        assert r1["result"]["status"] == "started"
        canon = hub.ensure_assistant_session()
        deadline = time.time() + 10.0
        while (canon.busy or len(srv.requests) < 1) and time.time() < deadline:
            time.sleep(0.02)

        prefix_after_t1 = json.loads(json.dumps(srv.requests[0]["messages"]))
        r2 = local.submit(
            {"text": "Unrelated rainy afternoon weather note.", "chat_id": "dm-1", "sender_id": "owner-1"},
            wait=True,
            timeout=20,
        )
        assert r2["result"]["status"] == "started"
        deadline = time.time() + 10.0
        while (canon.busy or len(srv.requests) < 2) and time.time() < deadline:
            time.sleep(0.02)
        assert srv.requests[1]["messages"][:len(prefix_after_t1)] == prefix_after_t1

        rolling.rollover_controller(canon, force=True, keep_turns=0, reason="test")
        r3 = local.submit(
            {"text": "上线炸了怎么撤回", "chat_id": "dm-1", "sender_id": "owner-1"},
            wait=True,
            timeout=20,
        )
        assert r3["result"]["status"] == "started"
        deadline = time.time() + 10.0
        while (canon.busy or len(srv.requests) < 3) and time.time() < deadline:
            time.sleep(0.02)

        last_user = srv.requests[2]["messages"][-1]["content"]
        assert "<recalled-memory>" in last_user
        assert "[[deploy-rollback]]" in last_user
        assert "先切走流量" in last_user

        ep_store = episodes.EpisodeStore(assistant_home.episodes_db_path())
        latest = ep_store.recent(limit=1, session_id=canon.dir.name)[0]
        assert "<recalled-memory>" not in latest["user_text"]
        assert "上线炸了怎么撤回" in latest["user_text"]
    finally:
        lifecycle.reset_savoring_state()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_topic_summary_explicit_yaml_and_plain_metadata(tmp_path):
    root = tmp_path / "ray-home"

    p_yaml_single = _write_topic(
        root,
        "yaml-summary",
        (
            "---\n"
            "summary: \"Concise YAML summary: links [[target-peer]] for rollout.\"\n"
            "aliases: [rollout-guide]\n"
            "---\n"
            "# Rollout Guide\n"
            "（关联 [[other-peer]]）\n"
            "Detailed body instructions that should not override explicit YAML summary.\n"
        ),
    )
    parsed_single = recall._parse_topic_file(p_yaml_single)
    assert parsed_single["summary"] == "Concise YAML summary: links [[target-peer]] for rollout."
    assert parsed_single["links"] == ["target-peer", "other-peer"]

    p_yaml_block = _write_topic(
        root,
        "yaml-block-summary",
        (
            "---\n"
            "summary: >\n"
            "  Multi-line folded overview\n"
            "  for cluster failover.\n"
            "aliases:\n"
            "  - failover\n"
            "---\n"
            "# Cluster Failover\n"
            "Body text.\n"
        ),
    )
    parsed_block = recall._parse_topic_file(p_yaml_block)
    assert parsed_block["summary"] == "Multi-line folded overview for cluster failover."
    assert parsed_block["aliases"] == ["failover"]

    p_yaml_empty = _write_topic(
        root,
        "yaml-empty-summary",
        (
            "---\n"
            "summary:\n"
            "aliases: [empty-sum]\n"
            "---\n"
            "# Empty Summary Fallback\n"
            "（关联 [[peer-a]]）\n"
            "Substantive fallback line after empty YAML summary.\n"
        ),
    )
    parsed_empty = recall._parse_topic_file(p_yaml_empty)
    assert parsed_empty["summary"] == "Substantive fallback line after empty YAML summary."
    assert parsed_empty["links"] == ["peer-a"]

    p_plain_summary = _write_topic(
        root,
        "plain-summary",
        (
            "# Incident Postmortem\n"
            "Summary: Failover hit [[dns-cache]] due to stale TTL.\n"
            "Aliases: dns-incident\n"
            "Full timeline below.\n"
        ),
    )
    parsed_plain = recall._parse_topic_file(p_plain_summary)
    assert parsed_plain["summary"] == "Failover hit [[dns-cache]] due to stale TTL."
    assert parsed_plain["links"] == ["dns-cache"]
    assert "Summary:" not in parsed_plain["body"]

    # Explicit YAML summary keywords are still discoverable by recall.
    _write_topic(root, "target-peer", "# Target Peer\nPeer service documentation.\n")
    _write_topic(root, "other-peer", "# Other Peer\nSecondary service documentation.\n")
    recalled = recall.build_recall_context("Check Concise YAML rollout guide", home_root=root)
    assert "- Topic [[yaml-summary]] — Concise YAML summary: links [[target-peer]] for rollout." in recalled

    # Mid-body Summary: line after substantive text is not treated as header metadata.
    p_mid_body = _write_topic(
        root,
        "mid-body",
        (
            "# Mid Body Test\n"
            "First substantive paragraph here.\n"
            "\n"
            "Summary: Later note inside body.\n"
        ),
    )
    parsed_mid = recall._parse_topic_file(p_mid_body)
    assert parsed_mid["summary"] == "First substantive paragraph here."
    assert "Summary: Later note inside body." in parsed_mid["body"]


def test_topic_summary_skips_metadata_links_dates_and_parentheticals(tmp_path):
    root = tmp_path / "ray-home"

    # Episode #26 exact shape: parenthetical cross-link line right under heading + subheading before prose.
    p_ep26 = _write_topic(
        root,
        "feishu-collab",
        (
            "---\n"
            "aliases: [飞书协作, bot mention]\n"
            "---\n"
            "# Feishu Multi-Agent Collaboration\n"
            "（关联 [[owner-norms]]、[[host-env]]）\n"
            "\n"
            "## 一、核心协作群\n"
            "- **「智能体们」群**：`chat_id = oc_test` 用于多智能体协同。\n"
        ),
    )
    parsed_ep26 = recall._parse_topic_file(p_ep26)
    assert parsed_ep26["summary"] == "**「智能体们」群**：`chat_id = oc_test` 用于多智能体协同。"
    assert parsed_ep26["links"] == ["owner-norms", "host-env"]

    # Stack of diverse metadata, structural lines, comments, and fenced code before real prose.
    p_noisy = _write_topic(
        root,
        "noisy-header",
        (
            "# Noisy Header Topic\n"
            "<!--\n"
            "auto-generated metadata block\n"
            "-->\n"
            "---\n"
            "2026-12-22\n"
            "Last updated: 2026-12-22 17:30 UTC\n"
            "最后更新：2026-12-22；关联：[[alpha]]、[[beta]]\n"
            "**Related**: [[alpha|Alpha]], [[gamma]]\n"
            "Updated: 2026-12-22 | Status: active | Tags: #memory #recall\n"
            "#memory #recall\n"
            "[[alpha]] [[beta]]\n"
            "> *(See also [[gamma]])*\n"
            "```bash\n"
            "echo ignored-code-block\n"
            "```\n"
            "## Details\n"
            "> Substantive architecture rule: keep recall read-only and cache-safe.\n"
        ),
    )
    parsed_noisy = recall._parse_topic_file(p_noisy)
    assert parsed_noisy["title"] == "Noisy Header Topic"
    assert parsed_noisy["summary"] == "Substantive architecture rule: keep recall read-only and cache-safe."
    assert parsed_noisy["links"] == ["alpha", "beta", "gamma"]

    # Stub file containing only metadata/parenthetical lines falls back cleanly to title while keeping links.
    p_stub = _write_topic(
        root,
        "stub-links-only",
        (
            "# Stub Topic Title\n"
            "（2026-12-22 实测验证；关联 [[owner-norms]]）\n"
            "Updated: 2026-12-22\n"
        ),
    )
    parsed_stub = recall._parse_topic_file(p_stub)
    assert parsed_stub["summary"] == "Stub Topic Title"
    assert parsed_stub["links"] == ["owner-norms"]

    # Substantive prose starting with parentheticals, dates, Related, Status, or negative numbers is preserved.
    substantive_cases = [
        ("paren-prefix", "(Optional) Run pytest with --all-extras before pushing.", "(Optional) Run pytest with --all-extras before pushing."),
        ("date-fact", "- 2026-12-22: Fixed bare underscore URL bug in Feishu cards.", "2026-12-22: Fixed bare underscore URL bug in Feishu cards."),
        ("related-prose", "Related services must drain connections before restarting [[gateway]].", "Related services must drain connections before restarting [[gateway]]."),
        ("status-prose", "Status: migration blocked on Redis 7 upgrade in eu-west.", "Status: migration blocked on Redis 7 upgrade in eu-west."),
        ("negative-num", "-10% tail latency after enabling connection pooling.", "-10% tail latency after enabling connection pooling."),
    ]
    for slug, line, expected in substantive_cases:
        p = _write_topic(root, slug, f"# {slug}\n{line}\n")
        assert recall._parse_topic_file(p)["summary"] == expected

    # End-to-end recall renders substantive summaries for both direct and linked topics.
    _write_topic(
        root,
        "owner-norms",
        (
            "# Owner Working Norms\n"
            "（已与暖树 2026-12-22 核对对齐；关联 [[feishu-collab]]）\n"
            "核心业务与表达红线：坚持官方一手源与双轨评测口径。\n"
        ),
    )
    _write_topic(
        root,
        "host-env",
        (
            "# Host Environment\n"
            "（关联 [[feishu-collab]]）\n"
            "宿主机运行环境与 CLIProxy 本地模型路由说明。\n"
        ),
    )
    recalled = recall.build_recall_context("查看飞书协作多智能体群配置", home_root=root)
    assert "（关联" not in recalled
    assert "（已与暖树" not in recalled
    assert "「智能体们」群" in recalled
    assert "核心业务与表达红线" in recalled
    assert "宿主机运行环境" in recalled


def test_topic_summary_yaml_inline_comments(tmp_path):
    root = tmp_path / "ray-home"

    p_folded = _write_topic(
        root,
        "folded-comment",
        (
            "---\n"
            "summary: > # folded\n"
            "  First folded line # keep hash\n"
            "  Second folded line.\n"
            "aliases: [folded]\n"
            "---\n"
            "# Folded Comment\n"
            "Body text.\n"
        ),
    )
    assert recall._parse_topic_file(p_folded)["summary"] == "First folded line # keep hash Second folded line."

    p_literal = _write_topic(
        root,
        "literal-comment",
        (
            "---\n"
            "summary: | # literal\n"
            "  Literal line one.\n"
            "  Literal line two # kept.\n"
            "---\n"
            "# Literal Comment\n"
            "Body text.\n"
        ),
    )
    assert recall._parse_topic_file(p_literal)["summary"] == "Literal line one. Literal line two # kept."

    p_dquoted = _write_topic(
        root,
        "dquoted-comment",
        '---\nsummary: "Useful summary" # note\n---\n# Double Quoted\nBody.\n',
    )
    assert recall._parse_topic_file(p_dquoted)["summary"] == "Useful summary"

    p_squoted = _write_topic(
        root,
        "squoted-comment",
        "---\nsummary: 'Useful summary' # note\n---\n# Single Quoted\nBody.\n",
    )
    assert recall._parse_topic_file(p_squoted)["summary"] == "Useful summary"

    p_hash_in_dquote = _write_topic(
        root,
        "hash-dquote",
        '---\nsummary: "Keep # hash" # trailing comment\n---\n# Hash Double Quote\nBody.\n',
    )
    assert recall._parse_topic_file(p_hash_in_dquote)["summary"] == "Keep # hash"
    assert recall._strip_yaml_inline_comment('"Say \\"hi\\" # inside\\\\" # comment') == '"Say \\"hi\\" # inside\\\\"'

    p_hash_in_squote = _write_topic(
        root,
        "hash-squote",
        "---\nsummary: 'It''s #1' # trailing comment\n---\n# Hash Single Quote\nBody.\n",
    )
    assert recall._strip_yaml_inline_comment("'It''s #1' # trailing comment") == "'It''s #1'"
    assert recall._parse_topic_file(p_hash_in_squote)["summary"] == "It''s #1"

    p_plain_hash = _write_topic(
        root,
        "plain-hash",
        "---\nsummary: plain foo#bar # trailing comment\n---\n# Plain Hash\nBody.\n",
    )
    assert recall._parse_topic_file(p_plain_hash)["summary"] == "plain foo#bar"

    p_apostrophe = _write_topic(
        root,
        "unquoted-apostrophe",
        "---\nsummary: don't break # note\n---\n# Unquoted Apostrophe\nBody.\n",
    )
    assert recall._parse_topic_file(p_apostrophe)["summary"] == "don't break"

    p_deferred = _write_topic(
        root,
        "deferred-comment",
        (
            "---\n"
            "summary: # deferred\n"
            "  Deferred indented summary line.\n"
            "  Continuation # intact.\n"
            "---\n"
            "# Deferred Comment\n"
            "Body.\n"
        ),
    )
    assert recall._parse_topic_file(p_deferred)["summary"] == "Deferred indented summary line. Continuation # intact."

    p_md_header = _write_topic(
        root,
        "md-header-hash",
        "# Markdown Header Summary\nSummary: Keep # tag in markdown\nBody.\n",
    )
    assert recall._parse_topic_file(p_md_header)["summary"] == "Keep # tag in markdown"
