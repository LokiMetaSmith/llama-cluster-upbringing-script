"""Unit tests for the hardware-agnostic Hybrid Async Rolling Compaction Proxy."""

from fastapi.testclient import TestClient
import pytest

from pipecatapp.services.hybrid_compaction_proxy import context_store as cs_mod
from pipecatapp.services.hybrid_compaction_proxy import main as proxy_mod


def test_safe_fold_end_does_not_split_tool_call_from_tool_result():
    convo = [
        {"role": "user", "content": "step 1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "content": "result 1"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "step 2"},
        {"role": "assistant", "content": "ok"},
    ]
    # len(convo)=6, tail_turns=4 -> index 2 is role="tool", so it backs up to index 1
    assert proxy_mod._safe_fold_end(convo, tail_turns=4) == 1


def test_rewrite_messages_double_buffers_until_swap_watermark():
    st = proxy_mod.SessionState(
        active_summary="old summary",
        pending_summary="new summary",
        folded_count=3,
        active_folded_count=1,
    )
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "a" * 50},
        {"role": "assistant", "content": "b" * 50},
        {"role": "user", "content": "c" * 50},
        {"role": "assistant", "content": "tail"},
    ]
    # Below watermark (100 < 500): keeps old active_summary & active_folded_count=1
    rewritten = proxy_mod._rewrite_messages(msgs, st, swap_watermark_chars=500)
    assert st.active_folded_count == 1
    assert "old summary" in rewritten[1]["content"]
    assert len(rewritten) == 5  # sys + summary + 3 remaining

    # Above watermark (100 >= 80): promotes pending_summary & drops folded middle
    rewritten_swapped = proxy_mod._rewrite_messages(msgs, st, swap_watermark_chars=80)
    assert st.active_folded_count == 3
    assert "new summary" in rewritten_swapped[1]["content"]
    assert len(rewritten_swapped) == 3  # sys + summary + 1 remaining


def test_health_endpoint():
    client = TestClient(proxy_mod.app)
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert "primary" in data
    assert "compactor" in data
    assert "context_store" in data


@pytest.mark.asyncio
async def test_context_store_fts_recall_and_inject_recalls(tmp_path):
    store = cs_mod.ContextStore(db_path=str(tmp_path / "ctx.db"), embed_base_url="")
    await store.index_chunk("s1", 0, 2, "USER: Check pp_dpm_fclk hang in amdxdna")
    await store.index_chunk("s1", 2, 4, "USER: Unrelated weather chatter")
    await store.index_chunk("s1", 4, 6, "USER: Active tail mentioning pp_dpm_fclk")

    # Only chunks with end_msg <= 4 should be searched (excludes active tail 4..6)
    recalled = await store.recall("s1", "How do we fix pp_dpm_fclk?", max_end_msg=4)
    assert len(recalled) == 1
    assert "amdxdna" in recalled[0]

    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "How do we fix pp_dpm_fclk?"},
    ]
    injected = cs_mod.inject_recalls(msgs, recalled)
    assert len(injected) == 3
    assert injected[0]["content"] == "sys"
    assert "RECALLED EARLIER CONTEXT" in injected[1]["content"]
    assert injected[2]["content"] == "How do we fix pp_dpm_fclk?"
