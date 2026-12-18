from pathlib import Path


def test_listener_uses_dedicated_channel_and_incremental_sync() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "watch_company_bots_shipments.py"
    ).read_text(encoding="utf-8")
    assert 'CHANNEL = "company_bots_supplier_shipments"' in source
    assert "sync_supplier_shipments(overlap_minutes=10" in source


def test_bot_trigger_notifies_only_shipment_changes() -> None:
    source = (
        Path(__file__).resolve().parents[2]
        / "飞书机器人"
        / "供应商机器人"
        / "migrations"
        / "0010_supplier_shipment_notify.sql"
    ).read_text(encoding="utf-8")
    assert "NEW.kind = 'shipment'" in source
    assert "pg_notify('company_bots_supplier_shipments'" in source
