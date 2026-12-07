import math, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from sizing import Account, Market, size_for, full_risk_min_stop, risk_from_room, max_size, room_warnings, floor_step

acc = Account(1017.50, 30.0, 47.50)
mkt = Market("NAS100", 26970.0, 12.0, 0.0001, 0.0001, 10.0)

def test_max_size():
    assert abs(max_size(acc, mkt) - 0.4527) < 1e-9

def test_wide_stop_gets_full_risk():
    r = size_for(acc, mkt, 30, 11.87)
    assert not r.capped_by_leverage
    assert r.risk <= 11.87 + 1e-9 and r.risk > 11.86

def test_tight_stop_capped():
    r = size_for(acc, mkt, 12, 11.87)
    assert r.capped_by_leverage and abs(r.size - 0.4527) < 1e-9
    assert abs(r.risk - 0.4527 * 12) < 1e-6

def test_full_risk_threshold():
    s = full_risk_min_stop(acc, mkt, 11.87)
    assert abs(s - 11.87 / 0.4527) < 1e-6
    assert not size_for(acc, mkt, s + 0.01, 11.87).capped_by_leverage

def test_slip_and_fees_count():
    r = size_for(acc, mkt, 40, 10, slip_pts=1.5, fee_rate=0.00003)
    assert r.risk <= 10 + 1e-9 and r.fees_round_trip > 0

def test_min_notional():
    tiny = Market("X", 100.0, 1.0, 0.01, 0.01, 10.0)
    r = size_for(Account(5.0), tiny, 1, 1)
    assert r.size == 0 and "minimum" in r.note

def test_room_pct():
    assert abs(risk_from_room(acc, 25) - 7.5) < 1e-9     # 25% of the smaller room ($30 daily)
    assert risk_from_room(Account(1000), 25) is None

def test_warnings():
    assert any("daily loss" in w for w in room_warnings(acc, 31))
    assert room_warnings(acc, 5) == []

def test_floor_step():
    assert floor_step(0.45279, 0.0001) == 0.4527

if __name__ == "__main__":
    n = 0
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); n += 1
    print(f"{n} tests passed")
