import base64

import pytest

from gw2mcp.mcpserver.gamelink import MAP_LINK_TYPE, encode_map_link


def test_known_waypoint_code():
    # Mabon Waypoint: wiki {{map objective|waypoint|Mabon Waypoint|id=314}},
    # verified against the wiki's own gamelink widget rendering.
    assert encode_map_link(314) == "[&BDoBAAA=]"


def test_known_landmark_code():
    # POI id 554 -> [&BCoCAAA=], the wiki API docs' own example.
    assert encode_map_link(554) == "[&BCoCAAA=]"


def test_round_trip_decodes_to_type_and_id():
    code = encode_map_link(123456)
    raw = base64.b64decode(code[2:-1])
    assert raw[0] == MAP_LINK_TYPE
    assert int.from_bytes(raw[1:], "little") == 123456


@pytest.mark.parametrize("bad_id", [-1, 2**32])
def test_out_of_range_id_rejected(bad_id):
    with pytest.raises(ValueError):
        encode_map_link(bad_id)
