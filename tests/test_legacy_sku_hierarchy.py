import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_lingxing_catalog import (  # noqa: E402
    parse_business_sku,
    parse_legacy_business_sku,
)


KNOWN_SIZES = {"S", "M", "L", "XL", "100", "110", "120", "130", "140", "150"}


def test_new_sku_rule_stays_strict() -> None:
    assert parse_business_sku("KY041S26-01-03T") == {
        "style_code": "KY041S26",
        "brand_code": "KY",
        "serial": "041",
        "season": "S",
        "year": "26",
        "colorway_code": "KY041S26-01",
        "color_code": "01",
        "size_code": "03T",
    }
    assert parse_legacy_business_sku("KY041S26-01-03T") is None


def test_legacy_sku_uses_product_name_style_and_business_sku_color() -> None:
    assert parse_legacy_business_sku(
        "BL634-Orange-140",
        product_name="BL634橘色140",
        sku_identifier="BL634-2-140",
        known_size_codes=KNOWN_SIZES,
    ) == {
        "style_code": "BL634",
        "colorway_code": "BL634-Orange",
        "color_code": "Orange",
        "size_code": "140",
    }


def test_legacy_sku_ignores_old_channel_prefix() -> None:
    assert parse_legacy_business_sku(
        "90-YD107-Black-M",
        product_name="YD107黑色M",
        sku_identifier="YD107-1-M",
        known_size_codes=KNOWN_SIZES,
    ) == {
        "style_code": "YD107",
        "colorway_code": "YD107-Black",
        "color_code": "Black",
        "size_code": "M",
    }


def test_legacy_sku_keeps_compound_color() -> None:
    assert parse_legacy_business_sku(
        "DX067-Ob-Org-gr-130",
        product_name="DX067斜橘加绿130",
        sku_identifier="DX067-1-130",
        known_size_codes=KNOWN_SIZES,
    ) == {
        "style_code": "DX067",
        "colorway_code": "DX067-Ob-Org-gr",
        "color_code": "Ob-Org-gr",
        "size_code": "130",
    }


def test_legacy_single_hyphen_distinguishes_size_and_color() -> None:
    assert parse_legacy_business_sku(
        "DX008-100",
        product_name="DX008绿色100",
        sku_identifier="DX008-1-100",
        known_size_codes=KNOWN_SIZES,
    ) == {
        "style_code": "DX008",
        "colorway_code": "DX008-1",
        "color_code": "1",
        "size_code": "100",
    }
    assert parse_legacy_business_sku(
        "DX007-Elk",
        product_name="DX007鹿耳朵",
        known_size_codes=KNOWN_SIZES,
    ) == {
        "style_code": "DX007",
        "colorway_code": "DX007-Elk",
        "color_code": "Elk",
        "size_code": None,
    }


def test_legacy_identifier_locates_size_before_suffix() -> None:
    assert parse_legacy_business_sku(
        "AL403-Blue-100-N",
        product_name="AL403蓝色100",
        sku_identifier="YZ50-100",
        known_size_codes=KNOWN_SIZES,
    ) == {
        "style_code": "AL403",
        "colorway_code": "AL403-Blue",
        "color_code": "Blue",
        "size_code": "100",
    }


def test_legacy_product_name_prefix_matches_style_segment() -> None:
    assert parse_legacy_business_sku(
        "90-YD124A-BlackWhitePlaid-L",
        product_name="YD124黑白格子L",
        sku_identifier="YD124-10-L",
        known_size_codes=KNOWN_SIZES,
    ) == {
        "style_code": "YD124A",
        "colorway_code": "YD124A-BlackWhitePlaid",
        "color_code": "BlackWhitePlaid",
        "size_code": "L",
    }


def test_legacy_hyphenated_size_range_is_not_color() -> None:
    assert parse_legacy_business_sku(
        "BL817-Blue-104-110",
        product_name="BL817蓝色104-110",
        sku_identifier="BL817-1-104-110",
        known_size_codes=KNOWN_SIZES,
    ) == {
        "style_code": "BL817",
        "colorway_code": "BL817-Blue",
        "color_code": "Blue",
        "size_code": "104-110",
    }
    assert parse_legacy_business_sku(
        "DX075-Green-1-100",
        product_name="DX075绿色平角100",
        sku_identifier="DX075-2-100",
        known_size_codes=KNOWN_SIZES,
    ) == {
        "style_code": "DX075",
        "colorway_code": "DX075-Green-1",
        "color_code": "Green-1",
        "size_code": "100",
    }
