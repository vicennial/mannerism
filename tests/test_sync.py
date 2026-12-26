import fcntl
import os
import sqlite3
import time
from datetime import timedelta, timezone

import pytest
from conftest import ingest, unit

from mannerism import adapters, api, capture, cards, config, packets, store, sync


def enable(*names, tier=None):
    cfg = config.load_config()
    for n in names:
        cfg.sources[n] = {"enabled": True, "paths": []}
    config.save_config(cfg)


def units_in(con=None):
    con = con or store.connect()
    return con.execute("SELECT count(*) FROM units").fetchone()[0]


def test_second_sync_reads_nothing_new(fakes):
    enable("fakechat")
    first = sync.sync()
    assert first["status"] == "ok" and first["new_units"] == 195 and first["sources"]["fakechat"]["locations"] == 1
    assert units_in() == 195
    second = sync.sync()
    assert second["new_units"] == 0 and units_in() == 195
    con = store.connect()
    assert store.get_cursor(con, "fakechat", "fakechat-loc") == {"i": 195}
    assert store.get_meta(con, "last_sync")


def test_source_since_skips_history_but_advances_cursor(fakes):
    enable("fakechat")
    cfg = config.load_config()
    cfg.sources["fakechat"]["since"] = "2099-01-01T00:00:00Z"
    config.save_config(cfg)
    result = sync.sync()
    assert result["new_units"] == 0
    assert store.get_cursor(store.connect(), "fakechat", "fakechat-loc") == {"i": 195}


def test_source_since_requires_timezone_before_read(fakes):
    enable("fakechat")
    cfg = config.load_config()
    cfg.sources["fakechat"]["since"] = "2026-01-01"
    config.save_config(cfg)
    result = sync.sync()
    assert result["sources"]["fakechat"]["status"] == "error"
    assert store.get_cursor(store.connect(), "fakechat", "fakechat-loc") is None


def test_source_since_is_exclusive_with_mixed_units_and_offset(fakes):
    enable("fakechat")
    rows = fakes["fakechat"].units
    boundary = sorted(u.ts for u in rows)[len(rows) // 2]
    cfg = config.load_config()
    cfg.sources["fakechat"]["since"] = boundary.astimezone(timezone(timedelta(hours=5))).isoformat()
    config.save_config(cfg)
    expected = {u.unit_id for u in rows if u.ts > boundary}
    sync.sync()
    con = store.connect()
    assert {r[0] for r in con.execute("SELECT unit_id FROM units")} == expected
    assert store.get_cursor(con, "fakechat", "fakechat-loc") == {"i": len(rows)}


def test_crash_mid_location_does_not_advance_the_cursor(fakes):
    enable("fakechat", "fakepub")
    fakes["fakechat"].crash_after = 50
    res = sync.sync()
    assert res["sources"]["fakechat"]["status"] == "error" and "boom" in res["sources"]["fakechat"]["errors"][0]
    con = store.connect()
    assert store.get_cursor(con, "fakechat", "fakechat-loc") is None
    assert con.execute("SELECT count(*) FROM units WHERE source='fakechat'").fetchone()[0] == 0
    assert res["sources"]["fakepub"]["new_units"] == 14  # other sources are unaffected
    assert con.execute("SELECT error FROM ingest_runs WHERE error IS NOT NULL").fetchone()
    fakes["fakechat"].crash_after = None
    assert sync.sync(sources=["fakechat"])["new_units"] == 195  # the retry re-reads everything: nothing was skipped


def test_missing_and_broken_adapters_are_reported_not_fatal(fakes, monkeypatch):
    enable("fakechat", "ghost", "fakepub")
    real = adapters.load

    def load(name):
        if name == "ghost":
            raise ImportError("no module")
        return real(name)

    monkeypatch.setattr(adapters, "load", load)
    fakes["fakepub"].discover = lambda me, cfg: 1 / 0
    res = sync.sync()
    assert res["sources"]["ghost"]["status"] == "adapter_missing"
    assert res["sources"]["fakepub"]["status"] == "error"
    assert res["sources"]["fakechat"]["new_units"] == 195


def test_quick_only_runs_auto_sources_within_budget(fakes):
    enable("fakechat", "fakepub")
    fakes["fakepub"].tier = "export"
    res = sync.sync(quick=True)
    assert res["sources"]["fakepub"]["status"] == "skipped_not_auto" and res["sources"]["fakechat"]["new_units"] == 195
    res = sync.sync(quick=False, sources=["fakepub"], budget_s=0.0)  # budget spent before the first location starts
    assert res["sources"]["fakepub"]["skipped_locations"] == 1 and res["budget_exhausted"]
    assert sync.sync(sources=["fakepub"])["sources"]["fakepub"]["new_units"] == 14


def test_lock_second_sync_returns_busy(fakes):
    enable("fakechat")
    config.ensure_home()
    fd = os.open(sync.lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        res = sync.sync()
        assert res["status"] == "busy" and units_in() == 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert sync.sync()["status"] == "ok"


def test_lock_blocks_a_parallel_thread(fakes):
    import threading
    enable("fakechat")
    inside, release, results = threading.Event(), threading.Event(), []
    real_read = fakes["fakechat"].read

    def slow_read(loc, cursor, me):
        inside.set()
        release.wait(5)
        return real_read(loc, cursor, me)

    fakes["fakechat"].read = slow_read
    t = threading.Thread(target=lambda: results.append(sync.sync()))
    t.start()
    assert inside.wait(5)
    assert sync.sync()["status"] == "busy"
    release.set()
    t.join(10)
    assert results[0]["status"] == "ok"


def test_background_sync_returns_at_once_and_finishes(home):
    started = time.monotonic()
    res = sync.sync_in_background(quick=True)
    assert res["started"] and time.monotonic() - started < 2
    con = store.connect()
    for _ in range(100):
        if store.get_meta(con, "last_sync"):
            break
        time.sleep(0.1)
    assert store.get_meta(con, "last_sync")  # the detached worker ran and recorded itself
    assert sync.sync_if_stale() == {"started": False, "reason": "recent"}


def test_setup_does_not_auto_enable_opt_in_sources(fakes, monkeypatch):
    gh = type(fakes["fakechat"])("gh", fakes["fakechat"].units[:3])
    monkeypatch.setattr(adapters, "REGISTRY", {**adapters.REGISTRY, "gh": "x:gh"})
    real = adapters.load
    monkeypatch.setattr(adapters, "load", lambda n: gh if n == "gh" else real(n))
    res = api.setup()
    assert next(s for s in res["sources"] if s["name"] == "gh")["enabled"] is False
    assert api.setup(sources=["gh"])["sources"][-1]["enabled"] is True


def test_invalidate_after_delete_only_drops_affected_registers(home):
    con = store.connect()
    try:
        card_text = " ".join(["plain"] * 30)
        for reg in ("close", "work", "formal"):
            cards.save_agent_card(reg, card_text)
            store.set_meta_json(con, f"card_sources:{reg}", ["whatsapp_db"])
            store.set_meta(con, f"card_needed:{reg}", None)

        dropped = sync._invalidate_after_delete(con, {"whatsapp_db"}, registers={"close"})
        assert dropped == ["close"]
        assert cards.card_source("close") != "agent"
        assert store.get_meta(con, "card_needed:close") == "1"
        assert cards.card_source("work") == "agent"
        assert cards.card_source("formal") == "agent"
        assert store.get_meta(con, "card_needed:work") is None
        assert store.get_meta(con, "card_needed:formal") is None

        # Deleting only unlabelled units (empty registers set) keeps every agent card intact
        dropped_none = sync._invalidate_after_delete(con, {"whatsapp_db"}, registers=set())
        assert dropped_none == []
        assert cards.card_source("work") == "agent"
        assert cards.card_source("formal") == "agent"
    finally:
        con.close()


CARD = "Writes short plain messages. " * 8


def submit_sampled_card(con, monkeypatch):
    rows = [unit(f"please review item number {i} before the next meeting", ref=f"row{i}",
                 source="fakechat", project=f"item{i}", thread_id=f"thread{i}") for i in range(40)]
    ingest(con, rows)
    monkeypatch.setattr(cards, "PACKET_EXAMPLES", 2)
    pk = packets.next_packet("card", con=con)
    assert packets.next_packet("card", con=con) == pk
    assert all(u.unit_id not in str(pk) for u in rows)
    packets.submit("card", pk["packet_id"], {"register": "close", "card": CARD}, con=con)
    examples = {ex["text"] for ex in pk["payload"]["examples"]}
    assert len(examples) == 2
    return next(u for u in rows if u.text in examples), next(u for u in rows if u.text not in examples)


@pytest.mark.parametrize("files", [None, ["fakechat-loc"]])
def test_card_sample_survives_only_unrelated_deletes(fakes, monkeypatch, files):
    enable("fakechat")
    con = store.connect()
    sampled, unrelated = submit_sampled_card(con, monkeypatch)
    for removed, expected in [(unrelated, "agent"), (sampled, "stats")]:
        monkeypatch.setattr(fakes["fakechat"], "read",
                            lambda *args, ref=removed.source_ref: ([], {"_delete_refs": [ref]}))
        out = sync.sync(files=files)
        assert out["status"] == "ok" and out["deleted_units"] == 1
        assert not con.execute("SELECT 1 FROM units WHERE unit_id=?", (removed.unit_id,)).fetchone()
        assert cards.card_source("close") == expected
        if expected == "agent":
            assert sampled.unit_id in store.get_meta_json(con, "card_unit_ids:close")
    assert store.get_meta(con, "card_unit_ids:close") is None
    assert store.get_meta(con, "card_digest:close") is None
    con.close()


@pytest.mark.parametrize("case", ["legacy", "no-metadata", "malformed", "exclude"])
def test_card_sample_never_overrides_exclusions_or_missing_provenance(fakes, monkeypatch, case):
    enable("fakechat")
    con = store.connect()
    kept, gone = submit_sampled_card(con, monkeypatch)
    if case == "exclude":
        cfg = config.load_config()
        cfg.exclude = [{"project": gone.project}]
        config.save_config(cfg)
    elif case == "malformed":
        store.set_meta_json(con, "card_unit_ids:close", [kept.unit_id, "bad"])
    else:
        store.set_meta(con, "card_unit_ids:close", None)
        store.set_meta(con, "card_digest:close", None)
        if case == "no-metadata":
            store.set_meta(con, "card_sources:close", None)
    monkeypatch.setattr(fakes["fakechat"], "read", lambda *_: ([], {"_delete_refs": [gone.source_ref]}))
    assert sync.sync()["deleted_units"] == 1
    assert cards.card_source("close") != "agent"
    assert store.get_meta(con, "card_unit_ids:close") is None
    con.close()


def test_card_sample_still_matters_after_relabelling_in_a_sync_with_exclusions(fakes, monkeypatch):
    enable("fakechat")
    con = store.connect()
    moved, _ = submit_sampled_card(con, monkeypatch)
    moved.register = "work"
    ingest(con, [moved, unit("check the schedule", register="work", source="fakechat", project="retired")])
    cfg = config.load_config()
    cfg.exclude = [{"project": "retired"}]
    config.save_config(cfg)
    monkeypatch.setattr(fakes["fakechat"], "read", lambda *_: ([], {"_delete_refs": [moved.source_ref]}))
    assert sync.sync()["deleted_units"] == 2
    assert cards.card_source("close") != "agent"
    assert store.get_meta(con, "card_unit_ids:close") is None
    con.close()


@pytest.mark.parametrize("remove", [api.exclude_add, api.forget_where])
@pytest.mark.parametrize("moved", [False, True])
def test_card_sample_explicit_removal_checks_moved_and_unsampled_units(home, monkeypatch, remove, moved):
    con = store.connect()
    sampled, unrelated = submit_sampled_card(con, monkeypatch)
    removed = sampled if moved else unrelated
    if moved:
        removed.register = "work"
        ingest(con, [removed])
    out = remove(project=removed.project)
    assert out["removed"] == 1 and out["stale_cards"] == ["close"]
    assert cards.card_source("close") != "agent"
    con.close()


@pytest.mark.parametrize("failure", ["write", "sql", "rollback", "rejected"])
def test_card_sample_cannot_outlive_the_text_it_described(fakes, monkeypatch, failure):
    enable("fakechat")
    con = store.connect()
    _, removed = submit_sampled_card(con, monkeypatch)
    store.set_meta(con, "card_needed:close", "1")
    monkeypatch.setattr(cards, "PACKET_EXAMPLES", 40)
    pk = packets.next_packet("card", con=con)
    assert removed.text in {ex["text"] for ex in pk["payload"]["examples"]}
    replacement = "Often writes in short sentences. " * 6

    def submit(text):
        packets.submit("card", pk["packet_id"], {"register": "close", "card": text}, con=con)

    if failure == "write":
        write = cards._write

        def fail_second_write(path, text):
            if path.name == "close.md":
                raise OSError("simulated write failure")
            write(path, text)

        with monkeypatch.context() as m, pytest.raises(OSError, match="simulated"):
            m.setattr(cards, "_write", fail_second_write)
            submit(replacement)
    elif failure == "sql":
        con.execute("""CREATE TEMP TRIGGER fail BEFORE INSERT ON meta WHEN NEW.key='card_sources:close'
                       BEGIN SELECT RAISE(ABORT, 'simulated metadata failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="simulated"):
            submit(replacement)
    elif failure == "rollback":
        with pytest.raises(RuntimeError, match="simulated"), store.tx(con):
            submit(replacement)
            raise RuntimeError("simulated rollback")
    else:
        with pytest.raises(packets.PacketError, match="rejected"):
            submit("This card is too short to submit.")
    assert cards.load_card("close") == (CARD if failure == "rejected" else replacement).strip()
    monkeypatch.setattr(fakes["fakechat"], "read", lambda *_: ([], {"_delete_refs": [removed.source_ref]}))
    assert sync.sync()["deleted_units"] == 1
    assert cards.card_source("close") == ("agent" if failure == "rejected" else "stats")
    con.close()


@pytest.mark.parametrize("remove", ["sync", "exclude", "forget", "drafts"])
def test_card_sample_loses_a_feedback_example_linked_to_a_later_unit(fakes, monkeypatch, remove):
    enable("fakechat")
    con = store.connect()
    pairs = {f"please review part {i} at the next meeting": f"kindly check document {i} at your convenience"
             for i in range(35)}
    for final, draft in pairs.items():
        capture.add_edit(con, "close", draft, final, "feedback")
    ingest(con, [])  # refresh the bank of unlinked edits
    pk = packets.next_packet("card", con=con)
    packets.submit("card", pk["packet_id"], {"register": "close", "card": CARD}, con=con)
    final = pk["payload"]["examples"][0]["text"]
    linked = unit(final, register="work", source="fakechat", ref="linked")
    ingest(con, [linked, unit("keep this separate reminder for tomorrow", source="other")])
    eid, _, created = capture.add_edit(con, "close", pairs[final], final, "ingest", unit_id=linked.unit_id)
    assert not created
    if remove == "sync":
        monkeypatch.setattr(fakes["fakechat"], "read", lambda *_: ([], {"_delete_refs": ["linked"]}))
        assert sync.sync()["deleted_units"] == 1
    elif remove == "exclude":
        assert api.exclude_add(source="fakechat")["removed"] == 1
    elif remove == "drafts":
        assert api.forget(drafts=True)["ok"]
    else:
        assert api.forget(source="fakechat")["ok"]
    assert not con.execute("SELECT 1 FROM edits WHERE edit_id=?", (eid,)).fetchone()
    assert cards.card_source("close") != "agent"
    con.close()
